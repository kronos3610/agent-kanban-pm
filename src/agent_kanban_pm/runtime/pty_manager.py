import contextlib
import logging
import os
import re
import select
import signal
import subprocess
import threading
import time
from collections.abc import Mapping
from pathlib import Path

logger = logging.getLogger(__name__)

try:
    import pty

    HAS_PTY = True
except ImportError:
    HAS_PTY = False

ANSI_ESCAPE = re.compile(r'(?:\x1B[@-_]|[\x80-\x9F])[0-9:;<=>?]*[!"#$%&\'()*+,\-./]*[@@-~]')


def strip_ansi(text: str) -> str:
    return ANSI_ESCAPE.sub("", text)


class PtySession:
    def __init__(self, session_name: str, process: subprocess.Popen, master_fd: int | None, is_pty: bool):
        self.session_name = session_name
        self.process = process
        self.master_fd = master_fd
        self.is_pty = is_pty
        self.buffer: list[str] = []
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None

    def append_output(self, text: str):
        with self.lock:
            self.buffer.append(text)
            total_len = sum(len(x) for x in self.buffer)
            if total_len > 250000:
                merged = "".join(self.buffer)
                self.buffer = [merged[-200000:]]

    def get_output(self) -> str:
        with self.lock:
            return "".join(self.buffer)

    def _write(self, data):
        if self.is_pty:
            with self.lock:
                if self.master_fd is None:
                    raise OSError("Session input unavailable")
                fd = os.dup(self.master_fd)
            try:
                return os.write(fd, data)
            finally:
                os.close(fd)
        if not self.is_pty and self.process.stdin:
            written = self.process.stdin.write(data)
            self.process.stdin.flush()
            return written
        raise OSError("Session input unavailable")

    def write_input(self, text: str, *, strict: bool = False):
        data = text.encode("utf-8")
        try:
            written = self._write(data)
        except (OSError, ValueError):
            if strict:
                raise
            logger.warning("Failed writing to session %s", self.session_name)
            return
        if strict and written != len(data):
            raise OSError("Incomplete session input")

    def close_master_fd(self) -> None:
        with self.lock:
            fd = self.master_fd
            self.master_fd = None
        if fd is not None:
            with contextlib.suppress(Exception):
                os.close(fd)


class PtySessionManager:
    def __init__(self):
        self.sessions: dict[str, PtySession] = {}
        self.lock = threading.Lock()

    def exists(self, session_name: str) -> bool:
        with self.lock:
            session = self.sessions.get(session_name)
            return bool(session and session.process.poll() is None)

    def exit_code(self, session_name: str) -> int | None:
        """Return a finished process's exit code, retaining its buffered output."""
        with self.lock:
            session = self.sessions.get(session_name)
            if not session:
                return None
            return session.process.poll()

    def start_pty_session(
        self,
        session_name: str,
        cwd: str | Path,
        args: list[str],
        env: Mapping[str, str] | None = None,
    ) -> None:
        old_session = None
        with self.lock:
            if session_name in self.sessions:
                old_session = self.sessions.pop(session_name, None)
        if old_session is not None:
            self._cleanup_session(old_session)

        with self.lock:
            cwd_str = str(cwd)
            env_dict = dict(env) if env is not None else dict(os.environ)
            env_dict["PYTHONUNBUFFERED"] = "1"
            env_dict["FORCE_COLOR"] = "0"

            if HAS_PTY:
                master_fd, slave_fd = pty.openpty()
                try:
                    process = subprocess.Popen(
                        args,
                        stdin=slave_fd,
                        stdout=slave_fd,
                        stderr=slave_fd,
                        cwd=cwd_str,
                        env=env_dict,
                        start_new_session=True,
                        close_fds=True,
                    )
                except Exception:
                    os.close(master_fd)
                    os.close(slave_fd)
                    raise
                os.close(slave_fd)
                session = PtySession(session_name, process, master_fd, is_pty=True)
            else:
                process = subprocess.Popen(
                    args,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    cwd=cwd_str,
                    env=env_dict,
                    close_fds=True,
                )
                session = PtySession(session_name, process, None, is_pty=False)

            self.sessions[session_name] = session

        from agent_kanban_pm.runtime.transcripts import BufferedTranscript, archive_path

        archive = BufferedTranscript(archive_path(env))

        def receive(data):
            session.append_output(data.decode("utf-8", errors="replace"))
            archive.write(data)

        def read_loop():
            if session.is_pty:
                with session.lock:
                    m_fd = session.master_fd
                if m_fd is None:
                    return
                proc = session.process
                while proc.poll() is None:
                    try:
                        r, _, _ = select.select([m_fd], [], [], 0.1)
                        if r:
                            data = os.read(m_fd, 8192)
                            if not data:
                                break
                            receive(data)
                    except Exception:
                        break
                try:
                    while True:
                        r, _, _ = select.select([m_fd], [], [], 0.05)
                        if not r:
                            break
                        data = os.read(m_fd, 8192)
                        if not data:
                            break
                        receive(data)
                except Exception:
                    pass
                session.close_master_fd()
            else:
                proc = session.process
                if proc.stdout:
                    while proc.poll() is None:
                        try:
                            r, _, _ = select.select([proc.stdout], [], [], 0.1)
                            if r:
                                data = proc.stdout.read(4096)
                                if not data:
                                    break
                                receive(data)
                        except Exception:
                            break
                    try:
                        data = proc.stdout.read()
                        if data:
                            receive(data)
                    except Exception:
                        pass
                for pipe in (proc.stdin, proc.stdout):
                    if pipe is not None:
                        with contextlib.suppress(Exception):
                            pipe.close()

        def capture():
            try:
                read_loop()
            finally:
                archive.finish()

        session.thread = threading.Thread(target=capture, name=f"pty-reader-{session_name}", daemon=True)
        session.thread.start()
        logger.info(f"Started PTY session '{session_name}' (pid={process.pid}, pty={session.is_pty})")

    def get_session_process(self, session_name: str) -> subprocess.Popen | None:
        with self.lock:
            session = self.sessions.get(session_name)
            return session.process if session else None

    def kill_session(self, session_name: str) -> bool:
        with self.lock:
            session = self.sessions.pop(session_name, None)
        if not session:
            return False
        return self._cleanup_session(session)

    def capture_pane(self, session_name: str, lines: int = 50) -> str:
        session = None
        with self.lock:
            session = self.sessions.get(session_name)
        if not session:
            return ""

        raw_text = session.get_output()
        cleaned = strip_ansi(raw_text)

        text_lines = cleaned.splitlines()
        if len(text_lines) <= lines:
            return cleaned
        return "\n".join(text_lines[-lines:])

    def send_text(self, session_name: str, text: str, press_enter: bool = True, *, strict: bool = False) -> None:
        session = None
        with self.lock:
            session = self.sessions.get(session_name)
        if not session:
            if strict:
                raise OSError("Missing PTY session")
            logger.warning(f"Cannot send text: session '{session_name}' not found")
            return

        to_send = text + "\n" if press_enter else text
        session.write_input(to_send, strict=strict)

    def _kill_session_by_name(self, session_name: str) -> bool:
        session = self.sessions.pop(session_name, None)
        if not session:
            return False
        return self._cleanup_session(session)

    def _cleanup_session(self, session: PtySession) -> bool:
        pid = session.process.pid
        logger.info(f"Cleaning up PTY session '{session.session_name}' (pid={pid})")

        if session.process.poll() is None:
            try:
                if session.is_pty:
                    os.killpg(os.getpgid(pid), signal.SIGTERM)
                else:
                    session.process.terminate()
            except Exception:
                pass

            for _ in range(10):
                if session.process.poll() is not None:
                    break
                time.sleep(0.05)

            if session.process.poll() is None:
                try:
                    if session.is_pty:
                        os.killpg(os.getpgid(pid), signal.SIGKILL)
                    else:
                        session.process.kill()
                except Exception:
                    pass
                with contextlib.suppress(Exception):
                    session.process.wait(timeout=2)

        session.close_master_fd()
        if session.thread is not None and session.thread.is_alive():
            session.thread.join(timeout=1)

        if not session.is_pty:
            for pipe in (session.process.stdin, session.process.stdout):
                if pipe is not None:
                    with contextlib.suppress(Exception):
                        pipe.close()

        return True


pty_manager = PtySessionManager()
