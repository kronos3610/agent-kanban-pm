"""Streaming, redacted terminal archives. Also runs as a standalone tmux pipe reader."""

import gzip
import logging
import os
import queue
import re
import sys
import threading
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-_])")
_FIELD = re.compile(
    r"""(?ix)(\b(?:[\w-]*[_-])?(?:token|password|passwd|secret|api[_-]?key|access[_-]?key|authorization|cookie|credentials?)["']?\s*(?:[:=]\s*|\s+))"""
    r"""(?:(?:bearer|basic)\s+)?(?:"[^"\n]*"|'[^'\n]*'|[^\s,;]+)"""
)
_KEY = re.compile(
    r"(?i)\b(?:sk-[a-z0-9_-]{10,}|gh[pousr]_[\w-]{10,}|github_pat_[\w-]+|AKIA[A-Z0-9]{16}|eyJ[\w-]+\.[\w-]+\.[\w-]+|(?:Bearer|Basic)\s+[\w./+=-]+)"
)
_URI = re.compile(r"([a-zA-Z][\w+.-]{1,24}://)[^/\s@]+@")
_MARKER = b"\x1ekanban-output\x1f"
FILE_NAME = re.compile(r"(?:session-\d+|role-[a-zA-Z0-9_-]+)-[a-f0-9]{32}\.txt\.gz")
_MASK = "[REDACTED]"


def redact(text: str) -> str:
    text = _ANSI.sub("", text).replace("\0", "")
    text = re.sub(r"(?s)-----BEGIN [^-\n]*PRIVATE KEY-----.*?(?:-----END [^-\n]*PRIVATE KEY-----|\Z)", _MASK, text)
    text = _URI.sub(r"\1[REDACTED]@", text)
    return _KEY.sub(_MASK, _FIELD.sub(lambda m: m[1] + _MASK, text))


def archive_dir():
    from agent_kanban_pm.runtime.instance import get_data_home

    return get_data_home() / "transcripts"


def read_tail(session_id, *, max_bytes=16384):
    """The end of a session's archived terminal output, or "" when none was kept.

    Used when a CLI dies before the live pane can be captured: the archive still
    holds what it printed, for example a "Please run /login" line.
    """
    try:
        newest = max(archive_dir().glob(f"session-{int(session_id)}-*.txt.gz"), key=lambda p: p.stat().st_mtime)
        with gzip.open(newest, "rb") as stream:
            return stream.read()[-max_bytes:].decode("utf-8", "replace")
    except (OSError, EOFError, ValueError):
        return ""


def archive_path(env):
    if not env or os.getenv("KANBAN_TRANSCRIPTS", "1") == "0":
        return None
    sid = env.get("KANBAN_SESSION_ID", "")
    role = env.get("KANBAN_AGENT_ROLE", "")
    if sid.isdecimal():
        prefix = "session-" + sid
    elif role and re.fullmatch(r"[a-zA-Z0-9_-]+", role):
        prefix = "role-" + role
    else:
        return None
    return archive_dir() / f"{prefix}-{uuid.uuid4().hex}.txt.gz"


class Transcript:
    """Keep incomplete lines in memory so split credentials never reach disk."""

    def __init__(self, path):
        self.path = path
        self.buf = b""
        self.private = False
        self.skipping = False

    def write(self, chunk, *, final=False):
        if not self.path:
            return
        self.buf += chunk
        lines = self.buf.split(b"\n")
        self.buf = b"" if final else lines.pop()
        output = []
        for line in lines:
            if self.skipping:
                self.skipping = False
                continue
            value = line.decode("utf-8", "replace")
            if "-----BEGIN " in value and "PRIVATE KEY-----" in value:
                self.private = True
                output.append(_MASK)
            if self.private:
                if "-----END " in value and "PRIVATE KEY-----" in value:
                    self.private = False
                continue
            output.append(redact(value))
        if len(self.buf) > 1024 * 1024:
            self.buf = b""
            self.skipping = True
            output.append("[oversized terminal line omitted]")
        if not output or (output == [""] and final):
            return
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "ab") as stream:
                stream.write(gzip.compress(("\n".join(output) + "\n").encode(), compresslevel=3))
        except OSError:
            logger.warning("Cannot write terminal archive")
            self.path = None

    def finish(self):
        if self.buf:
            self.write(b"", final=True)


class BufferedTranscript:
    """One FIFO writer per PTY. Apply backpressure instead of losing parts of a secret."""

    def __init__(self, path):
        self.queue = queue.Queue(maxsize=64)
        self.writer = Transcript(path)
        self.thread = None
        if path:
            self.thread = threading.Thread(target=self._drain, name="transcript-writer", daemon=True)
            self.thread.start()

    def write(self, chunk):
        if self.thread:
            if self.queue.full():
                from agent_kanban_pm.runtime.concurrency import stats

                stats["transcript_backpressure"] += 1
            self.queue.put(chunk)

    def finish(self):
        if self.thread:
            self.queue.put(None)
            self.thread.join()
            self.thread = None

    def _drain(self):
        while (chunk := self.queue.get()) is not None:
            try:
                self.writer.write(chunk)
            except Exception:
                # Keep draining to avoid stranding the reader after a writer failure.
                logger.exception("Terminal archive disabled")
                self.writer.path = None
        self.writer.finish()


def pipe_reader(path):
    # Ignore the bootstrap shell echo, which can contain runner credentials.
    writer = Transcript(path)
    prefix = b""
    started = False
    while chunk := sys.stdin.buffer.read1(65536):
        if not started:
            data = prefix + chunk
            if _MARKER not in data:
                prefix = data[-len(_MARKER) :]
                continue
            started = True
            chunk = data.split(_MARKER, 1)[1]
        writer.write(chunk)
    writer.finish()


if __name__ == "__main__":
    pipe_reader(Path(sys.argv[1]))
