"""Local CLI telemetry. Never export prompt, response or terminal content."""

import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote, urlparse

from agent_kanban_pm.runtime.model_selection import model_id
from agent_kanban_pm.runtime.pricing import estimate


def _varint(data, pos):
    n = 0
    for shift in range(0, 70, 7):
        if pos >= len(data):
            break
        byte = data[pos]
        pos += 1
        n |= (byte & 127) << shift
        if byte < 128:
            return n, pos
    raise ValueError("bad varint")


def _fields(data):
    """Read one protobuf level only. Skip large unrelated fields without copying."""
    pos = 0
    while pos < len(data):
        key, pos = _varint(data, pos)
        tag, wire = divmod(key, 8)
        if not tag:
            raise ValueError("missing tag")
        if wire == 0:
            value, pos = _varint(data, pos)
            yield tag, value
            continue
        if wire == 2:
            size, pos = _varint(data, pos)
        elif wire in (1, 5):
            size = 8 if wire == 1 else 4
        else:
            raise ValueError("unsupported wire format")
        if pos + size > len(data):
            raise ValueError("truncated field")
        if wire == 2:
            yield tag, data[pos : pos + size]
        pos += size


def agy_generation(blob):
    # https://docs.rs/reckon-readers/latest/reckon_readers/agy/index.html
    try:
        generation = dict(_fields(dict(_fields(memoryview(blob)))[1]))
        usage = dict(_fields(generation[4]))
        model = bytes(generation[19]).decode("ascii") if isinstance(generation.get(19), memoryview) else None
        if model and not re.fullmatch(r"[a-zA-Z0-9_.:/-]{1,160}", model):
            model = None
        inputs, outputs, reads, thinking = (usage.get(i, 0) for i in (2, 3, 5, 9))
        if not all(isinstance(n, int) and n < 2**40 for n in (inputs, outputs, reads, thinking)):
            return None
        if not (inputs + outputs + reads) or thinking > outputs or (10 in usage and usage[10] + thinking != outputs):
            return None
        return model, inputs + reads, outputs, reads, thinking
    except (KeyError, TypeError, ValueError):
        return None


def _db(path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.4))


def _window(start, end):
    return start.replace(tzinfo=UTC).timestamp() - 1, end.replace(tzinfo=UTC).timestamp() + 5


def antigravity(workspace, start, end):
    root = Path.home() / ".gemini" / "antigravity-cli"
    lo, hi = _window(start, end)
    with _db(root / "conversation_summaries.db") as db:
        rows = db.execute(
            "SELECT conversation_id,workspace_uris FROM conversation_summaries WHERE parent_conversation_id IS NULL OR parent_conversation_id=''"
        ).fetchall()
    for cid, uris in rows:
        if not uris or not re.fullmatch(r"[a-zA-Z0-9_-]+", cid):
            continue
        try:
            if not any(unquote(urlparse(uri).path) == workspace for uri in json.loads(uris) if isinstance(uri, str)):
                continue
            path = root / "conversations" / f"{cid}.db"
            if path.stat().st_mtime < lo:
                continue
            with _db(path) as db:
                step = db.execute("SELECT metadata FROM steps ORDER BY idx LIMIT 1").fetchone()
                if not step:
                    continue
                created = dict(_fields(dict(_fields(memoryview(step[0])))[1]))[1]
                if not lo <= created <= hi:
                    continue
                models = set()
                price = 0.0
                totals = [0, 0, 0, 0]
                for (blob,) in db.execute("SELECT data FROM gen_metadata WHERE length(data) <= 16777216"):
                    item = agy_generation(blob)
                    if item:
                        models.add(item[0])
                        cost = estimate(*item[:4], request_input=item[1], observed=datetime.fromtimestamp(created, UTC))
                        price = price + cost if cost is not None and price is not None else None
                        for i, n in enumerate(item[1:]):
                            totals[i] += n
                if sum(totals):
                    yield (
                        cid,
                        {
                            "model": next(iter(models)) if len(models) == 1 else None,
                            "observed_models": sorted(m for m in models if m),
                            "cost_usd": price,
                            "cost_source": "priced" if price is not None else None,
                            "input_tokens": totals[0],
                            "output_tokens": totals[1],
                            "cache_read_tokens": totals[2],
                            "reasoning_tokens": totals[3],
                        },
                    )
        except (sqlite3.Error, OSError, TypeError, ValueError, KeyError):
            continue


def _opencode_models(db, cid, session_model):
    # The session default may be null or overridden mid-run. Use assistant events first.
    try:
        rows = db.execute(
            """SELECT DISTINCT json_extract(data,'$.modelID') FROM message
            WHERE session_id=? AND json_valid(data) AND json_extract(data,'$.role')='assistant'""",
            (cid,),
        )
        names = {name for row in rows if (name := model_id(row[0]))}
        if names:
            return sorted(names)
    except sqlite3.Error:
        pass
    if isinstance(session_model, str) and session_model.startswith("{"):
        try:
            session_model = json.loads(session_model).get("modelID")
        except ValueError:
            return []
    name = model_id(session_model)
    return [name] if name else []


def opencode(workspace, start, end):
    root = Path(os.getenv("XDG_DATA_HOME", Path.home() / ".local/share"))
    lo, hi = _window(start, end)
    with _db(root / "opencode/opencode.db") as db:
        for cid, model, cost, inp, out, reason, read, write in db.execute(
            "SELECT id,model,cost,tokens_input,tokens_output,tokens_reasoning,tokens_cache_read,tokens_cache_write "
            "FROM session WHERE directory=? AND parent_id IS NULL AND time_created BETWEEN ? AND ?",
            (workspace, lo * 1000, hi * 1000),
        ):
            if not all(isinstance(n, int) and n >= 0 for n in (inp, out, reason, read, write)) or not (
                inp + out + reason + read + write
            ):
                continue
            names = _opencode_models(db, cid, model)
            yield (
                cid,
                {
                    "model": names[0] if len(names) == 1 else None,
                    "observed_models": names,
                    "input_tokens": inp + read + write,
                    "output_tokens": out + reason,
                    "reasoning_tokens": reason,
                    "cache_read_tokens": read,
                    "cache_write_tokens": write,
                    "cost_usd": cost if isinstance(cost, (int, float)) and math.isfinite(cost) and cost >= 0 else None,
                },
            )


def agy_quota():
    if os.environ.get("KANBAN_TESTING"):
        return []
    exe = shutil.which("agy")
    if not exe:
        return []
    result = subprocess.run(
        [exe, "usage", "--json"], capture_output=True, check=True, timeout=10, stdin=subprocess.DEVNULL
    )
    return parse_quota(json.loads(result.stdout))


def parse_quota(payload):
    from agent_kanban_pm.runtime.usage_collectors import _parse_reset

    rows = []
    for group in payload["command"]["data"]["groups"]:
        for bucket in group["buckets"]:
            left = bucket.get("remaining_fraction")
            name = bucket.get("id")
            if type(left) not in (int, float) or not 0 <= left <= 1 or not isinstance(name, str):
                continue
            rows.append(
                {
                    "window": name,
                    "used_percent": round(100 * (1 - left), 6),
                    "resets_at": _parse_reset(bucket.get("reset_time")),
                    "window_minutes": {"weekly": 10080, "5h": 300}.get(bucket.get("window")),
                }
            )
    if rows:
        # Routing has only one CLI-wide budget. Use the tightest group conservatively.
        rows.append(dict(max(rows, key=lambda r: r["used_percent"]), window="primary"))
    return rows


def goose(workspace, start, end):
    root = Path(os.getenv("XDG_DATA_HOME", Path.home() / ".local/share"))
    with _db(root / "goose/sessions/sessions.db") as db:
        for cid, inp, out in db.execute(
            "SELECT id,accumulated_input_tokens,accumulated_output_tokens FROM sessions "
            "WHERE working_dir=? AND unixepoch(created_at) BETWEEN ? AND ?",
            (workspace, *_window(start, end)),
        ):
            if all(isinstance(n, int) and n >= 0 for n in (inp, out)) and inp + out:
                yield cid, {"input_tokens": inp, "output_tokens": out}


def crush(workspace, start, end):
    # Prompt and completion counts represent only the last context. Only cost accumulates.
    path = Path(workspace) / ".crush/crush.db"
    if path.is_symlink() or path.parent.is_symlink():
        return
    with _db(path) as db:
        for cid, cost in db.execute(
            "SELECT id,cost FROM sessions WHERE parent_session_id IS NULL AND created_at BETWEEN ? AND ?",
            _window(start, end),
        ):
            if isinstance(cost, (float, int)) and math.isfinite(cost) and cost > 0:
                yield cid, {"cost_usd": cost}


def copilot(workspace, start, end):
    from agent_kanban_pm.runtime.usage_collectors import _in_window, _recent_files

    for path in _recent_files(Path.home() / ".copilot/session-state", "*/events.jsonl", start, end):
        cid = None
        summary = None
        with path.open(encoding="utf-8", errors="replace") as stream:
            for raw in stream:
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                data = event.get("data") or {}
                if event.get("type") == "session.start":
                    if (data.get("context") or {}).get("cwd") != workspace or not _in_window(event, start, end):
                        break
                    cid = data.get("sessionId") or path.parent.name
                elif cid and event.get("type") == "session.shutdown":
                    summary = data.get("modelMetrics")
        if summary:
            rows = [m.get("usage", {}) for m in summary.values()]
            if not all(isinstance(r.get(k), int) and r[k] >= 0 for r in rows for k in ("inputTokens", "outputTokens")):
                continue
            values = [
                sum(r.get(k, 0) for r in rows)
                for k in ("inputTokens", "outputTokens", "cacheReadTokens", "cacheWriteTokens", "reasoningTokens")
            ]
            yield (
                cid,
                {
                    "model": next(iter(summary)) if len(summary) == 1 else None,
                    "observed_models": sorted(summary),
                    "input_tokens": values[0],
                    "output_tokens": values[1],
                    "cache_read_tokens": values[2],
                    "cache_write_tokens": values[3],
                    "reasoning_tokens": values[4],
                },
            )


def pane_usage(cli, lines):
    """Only cumulative session totals. Never sum a redrawn terminal."""
    for line in lines:
        if cli == "aider":
            match = re.search(r"Cost:.*?\$([\d.]+) session\b", line)
            if match:
                return {"cost_usd": float(match[1])}
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if obj.get("type") != "result" or not isinstance(obj.get("usage"), dict):
            continue
        usage = obj["usage"]
        inp = usage.get("input_tokens", usage.get("inputTokens"))
        out = usage.get("output_tokens", usage.get("outputTokens"))
        if not all(type(v) is int and 0 <= v < 2**60 for v in (inp, out)):
            continue
        return {"input_tokens": inp, "output_tokens": out, "model": model_id(obj.get("model") or usage.get("model"))}
    return None
