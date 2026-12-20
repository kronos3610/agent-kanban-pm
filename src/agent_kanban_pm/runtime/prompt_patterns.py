"""Data-driven prompt pattern detection for headless CLI approval capture.

Prompt patterns identify when a CLI agent is blocked on an interactive
prompt (y/n, allow/deny, numbered menu) inside a tmux pane. The supervisor
and session streamer use these patterns to:

  1. Detect the prompt in captured pane text
  2. File an AgentApproval record so a human can approve/reject
  3. Resume the CLI by sending the appropriate keystroke

Patterns come from three sources (loaded in priority order):
  1. BUILTIN_PATTERNS — shipped with the codebase
  2. Adapter YAML prompt_patterns sections — per-CLI overrides
  3. ~/.kanban/prompt_patterns.yaml — user-defined overrides

No Python changes are needed to add patterns for a new CLI tool.
"""

from __future__ import annotations

import logging
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

USER_PATTERNS_PATH = Path.home() / ".kanban" / "prompt_patterns.yaml"


@dataclass(frozen=True)
class PromptPattern:
    """One prompt detection rule."""

    regex: re.Pattern
    approval_type: str
    approve_reply: str
    reject_reply: str
    source: str = "builtin"


# ---------------------------------------------------------------------------
# Builtin patterns (identical to the prior hardcoded PROMPT_PATTERNS list)
# ---------------------------------------------------------------------------

BUILTIN_PATTERNS: list[PromptPattern] = [
    # Claude in Chrome setup is an interactive menu, not a y/n permission prompt.
    # The default selection is "Not now"; only an explicit approval selects
    # "Install extension". Reply strings beginning with keys: are sent as keys.
    PromptPattern(
        regex=re.compile(
            r"Claude wants to use your browser.*Install extension.*Not now.*Don't ask again",
            re.IGNORECASE | re.DOTALL,
        ),
        approval_type="external_access",
        approve_reply="keys:Up,Enter",
        reject_reply="keys:Enter",
    ),
    # Claude Code security disclaimer (Bypass Permissions mode)
    PromptPattern(
        regex=re.compile(
            r"(WARNING: Claude Code running in Bypass Permissions mode|By proceeding, you accept all responsibility)",
            re.IGNORECASE | re.DOTALL,
        ),
        approval_type="system",
        approve_reply="2",
        reject_reply="1",
    ),
    # Claude Code numbered-menu prompts (edit / apply / plan confirmation)
    PromptPattern(
        regex=re.compile(
            r"(Do you want to make this edit"
            r"|Apply this change\?"
            r"|Do you want to apply"
            r"|Esc to cancel.*Tab to amend"
            r"|Tab to amend)",
            re.IGNORECASE | re.DOTALL,
        ),
        approval_type="tool_call",
        approve_reply="1",
        reject_reply="3",
    ),
    # Existing tool-call / plan-mode patterns
    PromptPattern(
        regex=re.compile(
            r"(Action Required|Answer Questions|Do you want to proceed\?|Which approach do you prefer\?|Allow once|Allow for this session|No, suggest changes|Enter to select)",
            re.IGNORECASE | re.DOTALL,
        ),
        approval_type="tool_call",
        approve_reply="1",
        reject_reply="3",
    ),
    PromptPattern(
        regex=re.compile(r"\b(allow|approve|run|execute)\b.*\?\s*\[?y/?N?\]?\s*$", re.IGNORECASE),
        approval_type="shell_command",
        approve_reply="y",
        reject_reply="n",
    ),
    # Fixed: removed broken \s*$ anchor so it matches multi-line terminal output
    PromptPattern(
        regex=re.compile(r"do you want to (apply|write|create|edit|push|commit).*\?", re.IGNORECASE),
        approval_type="file_write",
        approve_reply="y",
        reject_reply="n",
    ),
    PromptPattern(
        regex=re.compile(r"create (a )?(pull request|pr).*\?\s*\(?y/?n\)?", re.IGNORECASE),
        approval_type="pr_create",
        approve_reply="y",
        reject_reply="n",
    ),
    PromptPattern(
        regex=re.compile(r"push to remote.*\?\s*\(?y/?n\)?", re.IGNORECASE),
        approval_type="git_push",
        approve_reply="y",
        reject_reply="n",
    ),
    PromptPattern(
        regex=re.compile(r"\(y/n\)\s*[:?]?\s*$", re.IGNORECASE),
        approval_type="tool_call",
        approve_reply="y",
        reject_reply="n",
    ),
]


def _parse_yaml_pattern(entry: dict, source: str) -> PromptPattern | None:
    """Parse a single prompt pattern dict from YAML into a PromptPattern."""
    regex_str = entry.get("regex")
    if not regex_str:
        logger.warning("Prompt pattern from %s missing 'regex' field, skipping", source)
        return None
    try:
        compiled = re.compile(regex_str, re.IGNORECASE | re.DOTALL)
    except re.error as exc:
        logger.warning("Invalid regex in prompt pattern from %s: %s (%s)", source, regex_str, exc)
        return None
    return PromptPattern(
        regex=compiled,
        approval_type=entry.get("type", "tool_call"),
        approve_reply=entry.get("approve", "y"),
        reject_reply=entry.get("reject", "n"),
        source=source,
    )


def _load_user_patterns() -> list[PromptPattern]:
    """Load user-defined prompt patterns from ~/.kanban/prompt_patterns.yaml."""
    if not USER_PATTERNS_PATH.exists():
        return []
    try:
        data = yaml.safe_load(USER_PATTERNS_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            logger.warning("~/.kanban/prompt_patterns.yaml should be a YAML list")
            return []
        patterns = []
        for entry in data:
            if isinstance(entry, dict):
                pattern = _parse_yaml_pattern(entry, f"user:{USER_PATTERNS_PATH.name}")
                if pattern:
                    patterns.append(pattern)
        return patterns
    except Exception as exc:
        logger.warning("Failed to load user prompt patterns: %s", exc)
        return []


_PATTERNS_CACHE_KEY: tuple | None = None
_PATTERNS_CACHE: list[PromptPattern] = []


def _load_adapter_patterns() -> tuple[tuple, list[PromptPattern]]:
    """Load prompt patterns declared in adapter YAML files."""
    try:
        from agent_kanban_pm.runtime.adapter_loader import load_all_adapters

        adapters = load_all_adapters()
    except Exception:
        return (), []

    key_items = []
    patterns = []
    for adapter in adapters:
        if not adapter.prompt_patterns:
            continue
        for spec in adapter.prompt_patterns:
            key_items.append((adapter.name, spec.regex, spec.type, spec.approve, spec.reject))
            entry = {"regex": spec.regex, "type": spec.type, "approve": spec.approve, "reject": spec.reject}
            pattern = _parse_yaml_pattern(entry, f"adapter:{adapter.name}")
            if pattern:
                patterns.append(pattern)
    return tuple(key_items), patterns


def load_patterns() -> list[PromptPattern]:
    """Load all prompt patterns from builtin + adapters + user overrides.

    Order: builtin first, then adapter-specific, then user overrides.
    Later patterns take priority when multiple match (detect_prompt returns
    the first match, so user overrides should be prepended if they need to
    win — but for now, adapter and user patterns are appended so they
    catch prompts that builtins miss).
    """
    global _PATTERNS_CACHE_KEY, _PATTERNS_CACHE
    try:
        from agent_kanban_pm.runtime.adapter_loader import load_all_adapters

        adapters = load_all_adapters()
        adapter_sig = tuple(
            (a.name, tuple((p.regex, p.type, p.approve, p.reject) for p in a.prompt_patterns)) for a in adapters
        )
    except Exception:
        adapter_sig = ()
    try:
        st = USER_PATTERNS_PATH.stat()
        user_sig = (str(USER_PATTERNS_PATH), st.st_mtime_ns, st.st_size)
    except OSError:
        user_sig = (str(USER_PATTERNS_PATH), 0, 0)
    cache_key = (adapter_sig, user_sig)
    if cache_key == _PATTERNS_CACHE_KEY:
        return list(_PATTERNS_CACHE)

    patterns: list[PromptPattern] = list(BUILTIN_PATTERNS)
    _, adapter_patterns = _load_adapter_patterns()
    patterns.extend(adapter_patterns)
    patterns.extend(_load_user_patterns())
    _PATTERNS_CACHE_KEY = cache_key
    _PATTERNS_CACHE = patterns
    return list(patterns)


def prompt_identity(prompt_line: str) -> str:
    """Only the known browser menu maps cursor movement to equivalent actions."""
    if "Claude wants to use your browser" in prompt_line:
        return "\n".join(line.strip().removeprefix("❯").strip() for line in prompt_line.splitlines())
    return prompt_line


def deliver_if_current(name, observed, decision, capture, detector, send):
    """Recheck the selection and use only the configured action, never a human note."""
    if decision not in {"approved", "rejected"}:
        return "uncertain"
    try:
        fresh = detector(capture(name, lines=200))
        if not fresh or fresh[1] != observed[1] or prompt_identity(fresh[0]) != prompt_identity(observed[0]):
            return "uncertain"
        send(name, fresh[2] if decision == "approved" else fresh[3])
    except (OSError, ValueError, subprocess.SubprocessError):
        logger.exception("Could not confirm prompt delivery to %s", name)
        return "uncertain"
    return "sent"


def approval_label(prompt_line: str, approval_type: str) -> str:
    if approval_type == "external_access" and "Claude wants to use your browser" in prompt_line:
        return "browser access setup"
    if approval_type == "other" and "❯" in prompt_line:
        return "interactive CLI menu"
    return approval_type.replace("_", " ")


def approval_message(prompt_line: str, approval_type: str) -> str:
    """Explain menu decisions that cannot be inferred from Approve/Reject."""
    if approval_type == "external_access" and "Claude wants to use your browser" in prompt_line:
        return (
            "Approve opens the browser extension installation page; Reject "
            "continues without browser tools.\n\n" + prompt_line
        )
    if approval_type == "other" and "❯" in prompt_line:
        return (
            "Unrecognized interactive menu. Approve selects the highlighted "
            "choice; Reject sends Escape. Review the highlighted choice below.\n\n" + prompt_line
        )
    return prompt_line


def detect_prompt(pane_text: str) -> tuple[str, str, str, str] | None:
    """Return (matched_line, approval_type, approve_reply, reject_reply) or None.

    We only consider the last few non-empty lines so that an old prompt
    earlier in the scrollback doesn't keep firing.
    """
    if not pane_text:
        return None
    lines = [ln.rstrip() for ln in pane_text.splitlines() if ln.strip()]
    if not lines:
        return None
    # Completed menus can remain visible above new terminal output.
    for index in range(len(lines) - 2, max(-1, len(lines) - 81), -1):
        if lines[index].lstrip(" ❯").startswith("Don't ask again") and any(
            "Claude wants to use your browser" in text for text in lines[max(0, index - 80) : index]
        ):
            lines = lines[index + 1 :]
            break
    # Expanded menus may put their question well above the visible choices.
    # Keep ordinary pattern matching near the bottom to avoid stale scrollback.
    window = lines[-12:]
    if any(line.lstrip().startswith("❯ ") for line in window):
        for index in range(len(lines) - 1, max(-1, len(lines) - 81), -1):
            if "Claude wants to use your browser" in lines[index]:
                window = lines[index:]
                break
    tail = "\n".join(window)
    for pattern in load_patterns():
        match = pattern.regex.search(tail)
        if match:
            approve_reply, reject_reply = pattern.approve_reply, pattern.reject_reply
            if pattern.approval_type == "external_access" and "Claude wants to use your browser" in tail:
                selected = re.search(r"(?m)^\s*❯\s*(Install extension|Not now|Don't ask again)", tail)
                if not selected:
                    return None
                approve_reply, reject_reply = {
                    "install extension": ("keys:Enter", "keys:Down,Enter"),
                    "not now": ("keys:Up,Enter", "keys:Enter"),
                    "don't ask again": ("keys:Up,Up,Enter", "keys:Up,Enter"),
                }[selected.group(1).lower()]
            return tail, pattern.approval_type, approve_reply, reject_reply

    # Catch new CLI menus with a highlighted choice even if the wording is
    # unknown. An idle input box also shows "❯ text" (a placeholder or a draft),
    # so a menu must have other options directly above or below the highlighted
    # one, and the highlighted line must not sit inside the box's rule lines.
    window = lines[-12:]

    def is_rule(text: str) -> bool:
        return sum(text.count(ch) for ch in "─━═") >= 10

    def is_choice(text: str) -> bool:
        return bool(re.match(r"^\s{2,}[^\s─━═●⎿⏵❯]", text)) and len(text.strip()) < 140 and not is_rule(text)

    for index, line in enumerate(window):
        if not re.match(r"^\s*❯\s+\S", line):
            continue
        before = window[index - 1] if index > 0 else ""
        after = window[index + 1] if index + 1 < len(window) else ""
        if is_rule(before) or is_rule(after):
            continue
        if is_choice(before) or is_choice(after):
            return tail, "other", "keys:Enter", "keys:Escape"
    return None


# ---------------------------------------------------------------------------
# Legacy compatibility: PROMPT_PATTERNS as a list of tuples
# ---------------------------------------------------------------------------


def _as_legacy_tuple(p: PromptPattern) -> tuple[re.Pattern, str, str, str]:
    return (p.regex, p.approval_type, p.approve_reply, p.reject_reply)


# Exported for backward compatibility with any code that still references
# the old PROMPT_PATTERNS list directly.
PROMPT_PATTERNS: list[tuple[re.Pattern, str, str, str]] = [_as_legacy_tuple(p) for p in BUILTIN_PATTERNS]
"""Deprecated: use load_patterns() and detect_prompt() from this module."""
