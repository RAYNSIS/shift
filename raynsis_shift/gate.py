"""Timed work orders for Claude Code.

You write "keep working until 17:30" or "don't stop for 3 hours". Without a gate the agent finishes one turn and
stops, and you type "continue" again and again. This module keeps the order per session and turns back every attempt
to end the turn until the deadline, with written release conditions so it can never loop forever.

Two hook modes (see `raynsis-shift install`):
  prompt (UserPromptSubmit): reads a timed order from the prompt, stores the deadline, reminds the model each turn.
  stop   (Stop): while an order is active, blocks the end of the turn and asks for the next item of work.

The order is released when any of these is true:
  - the deadline passed (or is under two minutes away)
  - the last answer contains "order-complete: <measured reason>"
  - two blocks in a row saw no tool call at all (nothing left to do, or stuck)
  - MAX_BLOCKS blocks were issued
  - the user says stop ("stop", "that's enough", "cancel the order"), or RAYNSIS_SHIFT=off is set

Standard library only. Every failure is silent and lets the turn end (fail open). Decisions are appended to
~/.raynsis-shift/log.jsonl.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

MAX_HOURS = 9.0
MAX_BLOCKS = 40
MAX_PROMPT = 1500
RELEASE = "order-complete:"

_VERB = r"(?:keep\s+(?:going|working|at\s+it)|don'?t\s+stop|do\s+not\s+stop|work|continue|carry\s+on|stay\s+on\s+it|run|go)"
_GAP = r"(?:\W+\w+){0,6}?\W+"
CLOCK = re.compile(r"(?:until|till|til)\s+(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?\b", re.I)
HOURS = re.compile(r"(?:for|another)\s+(?:the\s+next\s+)?(\d+(?:\.\d+)?)\s*(?:more\s+)?(?:h|hr|hrs|hours?)\b", re.I)
MINUTES = re.compile(r"(?:for|another)\s+(?:the\s+next\s+)?(\d+)\s*(?:more\s+)?(?:m|min|mins|minutes?)\b", re.I)
INTENT = re.compile(_VERB, re.I)
CANCEL = re.compile(r"^\s*(?:stop|that'?s\s+enough|you\s+can\s+stop|ok(?:ay)?\s+stop)\s*[.!]*\s*$|cancel\s+the\s+(?:order|deadline)", re.I)


def home() -> Path:
    return Path(os.environ.get("RAYNSIS_SHIFT_HOME") or Path.home() / ".raynsis-shift")


def _log(record: dict) -> None:
    try:
        home().mkdir(parents=True, exist_ok=True)
        with open(home() / "log.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), **record}, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _path(session: str) -> Path:
    return home() / "orders" / (re.sub(r"[^A-Za-z0-9_.-]", "_", session or "none")[:80] + ".json")


def _read(session: str):
    try:
        return json.loads(_path(session).read_text(encoding="utf-8"))
    except Exception:
        return None


def _write(session: str, order: dict) -> None:
    p = _path(session)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(order, ensure_ascii=False), encoding="utf-8")


def _drop(session: str) -> None:
    try:
        _path(session).unlink()
    except OSError:
        pass


def _hhmm(t: float) -> str:
    return time.strftime("%H:%M", time.localtime(t))


def parse(prompt: str, now: float = None):
    """Deadline (epoch seconds) if the prompt is a timed work order, else None. Needs both a time and a work verb,
    so "the meeting runs until 5pm" is not an order. Capped at MAX_HOURS."""
    now = now or time.time()
    text = " ".join((prompt or "").split())
    if not text or len(text) > MAX_PROMPT or text.startswith("<") or not INTENT.search(text):
        return None
    cap = now + MAX_HOURS * 3600
    m = HOURS.search(text)
    if m:
        return min(now + float(m.group(1)) * 3600, cap)
    m = MINUTES.search(text)
    if m:
        return min(now + int(m.group(1)) * 60, cap)
    m = CLOCK.search(text)
    if m:
        hour, minute, half = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
        if half == "pm" and hour < 12:
            hour += 12
        if half == "am" and hour == 12:
            hour = 0
        if hour > 23 or minute > 59:
            return None
        lt = time.localtime(now)
        target = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hour, minute, 0, 0, 0, -1))
        if target <= now:
            target += 86400            # "until 02:00" said at 23:00 means tomorrow
        return min(target, cap)
    return None


def on_prompt(event: dict, now: float = None) -> str:
    """Text to add to the context ('' for none)."""
    now = now or time.time()
    session = event.get("session_id")
    prompt = str(event.get("prompt") or "")
    if not session or os.environ.get("RAYNSIS_SHIFT") == "off":
        return ""
    if CANCEL.search(prompt.strip()):
        if _read(session):
            _drop(session)
            _log({"event": "cancelled", "session": session})
            return "Timed order cancelled by the user. You may end the turn normally."
        return ""
    deadline = parse(prompt, now)
    if deadline:
        _write(session, {"deadline": deadline, "start": now, "source": " ".join(prompt.split())[:200], "blocks": 0, "idle": 0, "offset": 0})
        _log({"event": "order", "session": session, "minutes": int((deadline - now) / 60)})
    order = _read(session)
    if not order or order["deadline"] - now < 120:
        return ""
    return (f"TIMED ORDER: do not stop before {_hhmm(order['deadline'])} ({int((order['deadline'] - now) / 60)} min left). When one item is done, "
            f"move to the next item in scope without asking. If nothing is left, write '{RELEASE} <what you measured>'.")


def _tool_calls(transcript: str, offset: int):
    try:
        size = os.path.getsize(transcript)
        if offset > size:
            offset = 0
        with open(transcript, "rb") as f:
            f.seek(offset)
            data = f.read()
        return data.count(b'"type":"tool_use"') + data.count(b'"type": "tool_use"'), size
    except OSError:
        return None, offset


def on_stop(event: dict, now: float = None) -> str:
    """Reason to block the end of the turn ('' to let it end)."""
    now = now or time.time()
    session = event.get("session_id")
    if not session or os.environ.get("RAYNSIS_SHIFT") == "off":
        return ""
    order = _read(session)
    if not order:
        return ""
    left = order.get("deadline", 0) - now
    if left < 120:
        _drop(session)
        _log({"event": "deadline_reached", "session": session, "blocks": order.get("blocks", 0)})
        return ""
    last = str(event.get("last_assistant_message") or "")
    if RELEASE in last:
        _drop(session)
        _log({"event": "order_complete", "session": session, "reason": last.split(RELEASE, 1)[1].strip()[:160]})
        return ""
    if order.get("blocks", 0) >= MAX_BLOCKS:
        _drop(session)
        _log({"event": "max_blocks", "session": session})
        return ""
    calls, size = _tool_calls(str(event.get("transcript_path") or ""), int(order.get("offset", 0)))
    if calls is None:
        return ""                      # cannot measure the work done: do not block blind
    order["idle"] = 0 if calls > 0 else int(order.get("idle", 0)) + 1
    order["offset"] = size
    if order["idle"] >= 2:             # two blocks, no tool call: nothing to do, or stuck
        order["idle"] = 0
        _write(session, order)
        _log({"event": "released_idle", "session": session})
        return ""
    order["blocks"] = int(order.get("blocks", 0)) + 1
    _write(session, order)
    _log({"event": "block", "session": session, "n": order["blocks"], "minutes_left": int(left / 60), "tool_calls": calls})
    return (f"TIMED ORDER (\"{order.get('source', '')[:140]}\"): deadline {_hhmm(order['deadline'])}, {int(left / 60)} min left. Do not end the turn. "
            f"Do the next item in scope now; do not ask questions, park decisions that need the user and move on. If nothing in scope is "
            f"really left, write '{RELEASE} <what you measured>'. [block {order['blocks']} of {MAX_BLOCKS}]")


def main(argv=None) -> int:
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to a legacy code page
        try:
            _s.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    argv = sys.argv[1:] if argv is None else argv
    mode = argv[0] if argv else ""
    try:
        if mode in ("prompt", "stop"):
            raw = sys.stdin.read()
            event = json.loads(raw) if raw.strip() else {}
            if mode == "prompt":
                text = on_prompt(event)
                if text:
                    print(text)
            else:
                reason = on_stop(event)
                if reason:
                    print(json.dumps({"decision": "block", "reason": reason}))
            return 0
        if mode in ("install", "undo"):
            return _settings(mode == "install")
        if mode == "status":
            d = home() / "orders"
            orders = sorted(d.glob("*.json")) if d.is_dir() else []
            for p in orders:
                o = json.loads(p.read_text(encoding="utf-8"))
                print(f"{p.stem}  until {_hhmm(o['deadline'])}  blocks {o.get('blocks', 0)}  \"{o.get('source', '')[:60]}\"")
            if not orders:
                print("no active order")
            return 0
    except Exception:
        return 0
    print("usage: raynsis-shift install | undo | status   (hook modes: prompt, stop)")
    return 1


MARK = "raynsis_shift.gate"


def _settings(install: bool) -> int:
    import shutil
    path = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json"
    try:
        settings = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except Exception:
        print(f"{path} is not valid JSON; nothing changed.")
        return 1
    if path.exists() and install:
        backup = path.with_name(f"settings.json.raynsis-shift-backup-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(path, backup)
        print(f"backup: {backup}")
    hooks = settings.get("hooks") or {}
    removed = 0
    for name in list(hooks):
        groups = []
        for group in hooks[name] or []:
            keep = [h for h in group.get("hooks") or [] if MARK not in str(h.get("command") or "")]
            removed += len(group.get("hooks") or []) - len(keep)
            if keep:
                groups.append({**group, "hooks": keep})
        if groups:
            hooks[name] = groups
        else:
            del hooks[name]
    if install:
        for name, mode in (("UserPromptSubmit", "prompt"), ("Stop", "stop")):
            hooks.setdefault(name, []).append({"hooks": [{"type": "command", "command": f'"{sys.executable}" -m {MARK} {mode}', "timeout": 10}]})
    if hooks:
        settings["hooks"] = hooks
    else:
        settings.pop("hooks", None)
    if install or removed:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(settings, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"installed 2 hooks into {path}" if install else f"removed {removed} hooks from {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
