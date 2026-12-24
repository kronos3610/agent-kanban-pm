"""Turn a CLI's last words into a failure reason a person can act on.

A launched agent that exits non-zero used to be recorded as just
"CLI exited with status 1", which hides the one line that matters, for example
"Not logged in · Please run /login". The runner already captures the terminal
tail, so read it, recognise the common causes, and keep the CLI's own words.
"""

from __future__ import annotations

import re

from agent_kanban_pm.runtime.pty_manager import strip_ansi
from agent_kanban_pm.runtime.transcripts import read_tail, redact

_MAX_EVIDENCE = 300
_TAIL_LINES = 3

_NOT_SIGNED_IN = re.compile(
    r"not\s+(?:logged|signed)\s+in|log\s*in\s+required|sign\s*in\s+required|please\s+(?:run\s+)?/?log\s*in|"
    r"run\s+/login|\bauth\s+login\b|\blogin\s+to\b|invalid\s+api\s+key|(?:missing|no)\s+api\s+key|"
    r"api\s+key\s+(?:is\s+)?(?:not\s+(?:found|set)|missing|required)|oauth\s+token\s+(?:has\s+)?expired|"
    r"token\s+(?:has\s+)?expired|session\s+expired|authentication\s+(?:failed|required|error)|"
    r"\bunauthori[sz]ed\b|\b401\b|credentials\s+(?:not\s+found|missing|invalid)",
    re.IGNORECASE,
)
_OUT_OF_QUOTA = re.compile(
    r"rate\s+limit|usage\s+limit|quota|insufficient\s+(?:credit|funds)|credit\s+balance|billing|\b429\b",
    re.IGNORECASE,
)


def _raw_tail(pane: str, lines: int = _TAIL_LINES) -> str:
    cleaned = [line.strip() for line in strip_ansi(pane or "").splitlines()]
    tail = [line for line in cleaned if line and not set(line) <= set("─━═-_=|│ ")][-lines:]
    return " / ".join(tail)[-_MAX_EVIDENCE:]


def last_output(pane: str, *, lines: int = _TAIL_LINES) -> str:
    """The last few meaningful lines of a terminal capture, redacted and bounded."""
    return redact(_raw_tail(pane, lines))


def explain_exit(pane: str, exit_code: int | None, *, agent: str | None = None, session_id: int | None = None) -> str:
    """Describe why a CLI stopped, quoting the CLI's last output when there is any."""
    raw = _raw_tail(pane)
    if not raw and session_id is not None:
        raw = _raw_tail(read_tail(session_id))
    # Classify what the CLI actually said; only the text shown to a person is masked, because the
    # redactor also hides harmless phrases such as "token has expired".
    evidence = redact(raw)
    who = agent or "The agent CLI"
    status = f"exited with status {exit_code}" if exit_code is not None else "stopped"
    if raw and _NOT_SIGNED_IN.search(raw):
        return (
            f"{who} is not signed in. Its last output: “{evidence}”. "
            f"Sign in to it once in a terminal, then retry the launch."
        )
    if raw and _OUT_OF_QUOTA.search(raw):
        return f"{who} hit a usage or billing limit. Its last output: “{evidence}”. Retry once the limit resets."
    if evidence:
        return f"{who} {status}. Its last output: “{evidence}”."
    return f"{who} {status} without printing anything. Run `kanban doctor` to check that it can start."
