"""Standard text API-equivalent USD per million tokens, checked 2026-12-20.

https://developers.openai.com/api/docs/pricing/ and /api/docs/models/<model>
https://platform.claude.com/docs/en/about-claude/pricing
https://ai.google.dev/gemini-api/docs/pricing
https://cloud.google.com/model-garden/pricing
"""

import re
from typing import NamedTuple

AS_OF = "2026-12-20"


class Rate(NamedTuple):
    input: float
    output: float
    read: float
    write: float | None = None


RATES = {
    "gpt-6.3-astra": Rate(8, 40, 0.4),
    "gpt-6.2-sol": Rate(2, 10, 0.1),
    "gpt-6.1-terra": Rate(1, 5, 0.05),
    "gpt-6-luna": Rate(0.1, 0.5, 0.01),
    "gpt-5.5": Rate(5, 30, 0.5),
    "gpt-5.4": Rate(2.5, 15, 0.25),
    "gpt-5.4-mini": Rate(0.75, 4.5, 0.075),
    "gpt-5.4-nano": Rate(0.2, 1.25, 0.02),
    "gpt-5.3-codex": Rate(1.75, 14, 0.175),
    "gpt-5.2-codex": Rate(1.75, 14, 0.175),
    "gpt-5.2": Rate(1.75, 14, 0.175),
    "gpt-5.1-codex": Rate(1.25, 10, 0.125),
    "gpt-5-codex": Rate(1.25, 10, 0.125),
    "claude-fable-5-2": Rate(8, 40, 0.2, 10),
    "claude-fable-5-1": Rate(10, 50, 0.25, 12.5),
    "claude-fable-5": Rate(10, 50, 1, 12.5),
    "claude-mythos-5-2": Rate(8, 40, 0.2, 10),
    "claude-mythos-5-1": Rate(10, 50, 0.25, 12.5),
    "claude-mythos-5": Rate(10, 50, 1, 12.5),
    "claude-opus-5-5": Rate(4, 20, 0.2, 5),
    "claude-sonnet-5-5": Rate(2, 10, 0.1, 2.5),
    "claude-haiku-5-5": Rate(0.1, 0.5, 0.01, 0.125),
    "claude-opus-5": Rate(5, 25, 0.5, 6.25),
    **{f"claude-opus-4-{i}": Rate(5, 25, 0.5, 6.25) for i in (5, 6, 7, 8)},
    "claude-sonnet-5": Rate(2, 10, 0.2, 2.5),
    "claude-sonnet-4-6": Rate(3, 15, 0.3, 3.75),
    "claude-sonnet-4-5": Rate(3, 15, 0.3, 3.75),
    "claude-haiku-4-5": Rate(1, 5, 0.1, 1.25),
    "gemini-helium": Rate(1.5, 7.5, 0.075),
    "gemini-3.8-flash": Rate(0.75, 3.75, 0.075),
    "gemini-3.7-flash": Rate(0.75, 3.75, 0.075),
    "gemini-4-carbon": Rate(4, 20, 0.2),
    "gemini-4-neon": Rate(3, 15, 0.15),
    "gemini-4-hydrogen": Rate(1.5, 7.5, 0.075),
    "gemini-3.5-flash-lite": Rate(0.3, 2.5, 0.03),
    "gemini-3.1-pro-preview": Rate(2, 12, 0.2),
    "gemini-2.5-flash-lite": Rate(0.1, 0.4, 0.01),
}


def rate_for(model, *, observed=None, request_input=None):
    if not isinstance(model, str) or not model:
        return None
    key = re.sub(r"^(openai|anthropic|google|models)/", "", model.lower())
    key = re.sub(r"-20\d\d-?\d\d-?\d\d$", "", key)
    if key.startswith("gemini-4-"):
        key = re.sub(r"-(?:tiered-)?(?:low|medium|high|xhigh)$", "", key)
    rate = RATES.get(key)
    if key in {"gemini-3.8-flash", "gemini-3.7-flash"} and observed and observed.year >= 2027:
        rate = Rate(1.5, 7.5, 0.15)
    # A session can span many short turns. Only a single request can trigger long pricing.
    if rate and request_input is not None:
        if request_input > 272000 and (key.startswith("gpt-6") or key in {"gpt-5.4", "gpt-5.5"}):
            rate = Rate(2 * rate.input, 1.5 * rate.output, 2 * rate.read)
        if key == "gemini-3.1-pro-preview" and request_input > 200000:
            rate = Rate(4, 18, 0.4)
    return rate


def estimate(model, inputs, outputs, reads=0, writes=0, *, observed=None, request_input=None, hour_writes=0):
    """Inclusive input/output counters. Cache reads and writes are subsets of input."""
    if inputs is None or outputs is None:
        return None
    rate = rate_for(model, observed=observed, request_input=request_input)
    reads, writes = reads or 0, writes or 0
    if not rate or reads + writes > inputs or (writes and rate.write is None):
        return None
    if hour_writes > writes:
        return None
    return (
        (inputs - reads - writes) * rate.input
        + outputs * rate.output
        + reads * rate.read
        + (writes - hour_writes) * (rate.write or 0)
        + hour_writes * rate.input * 2
    ) / 1_000_000
