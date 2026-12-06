#!/usr/bin/env python3
"""Zero-dependency `hc`-compatible shim that lets herdr_bridge.py drive Orca terminals.

herdr_bridge.py talks to terminals only through four `hc` commands. This shim
implements the same four commands on top of the Orca CLI (`orca terminal ...`),
so the unmodified bridge can connect Orca coding-agent panes to peers-bridge:

    python3 herdr_bridge.py --config orca-sessions.json --hc-bin /path/to/orca_hc.py

Supported commands (same shapes herdr_bridge.py parses):
- `ls --json`                      -> {"terminals": [{address, name, state, status, parent?}]}
- `read <terminal> [--lines N]`    -> plain screen text
- `send <terminal> <prompt>`       -> types the prompt and presses Enter
- `wait <terminal> [--timeout N]`  -> exit 0 once the agent TUI is idle, non-zero on timeout

Orca terminal handles change when Orca restarts, so a session's `terminal` value can be a
stable name resolved at every call:
- a literal Orca handle (`term_...`) is used as-is;
- a name defined in the map file (`$ORCA_HC_MAP`, default `~/.peers-bridge/orca-hc.json`);
- otherwise the live Orca terminal whose tab title equals the name.

Map file example:
    {
      "terminals": {
        "app-lead": {"resolve": "my-lead-finder.sh"},       # command printing a handle
        "docs-lead": {"title": "docs lead", "repo": "docs"},  # title substring (+ repo folder)
        "ops-lead": {"pane": "<tabId>:<leafId>"}             # Orca pane key
      },
      "workers": [
        {"list": "my-workers.sh", "parent": "app-lead"}      # lines of "<name> <handle>"
      ]
    }
Workers are reported with `parent`, which herdr_bridge.py shows as child workers of that session.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

ORCA_BIN = os.environ.get("ORCA_BIN", "orca")
DEFAULT_MAP = Path.home() / ".peers-bridge" / "orca-hc.json"
ORCA_TIMEOUT_SEC = 20.0
RESOLVE_TIMEOUT_SEC = 15.0
SEND_SUBMIT_WAIT_SEC = 10


def _orca_json(args: list[str], timeout: float = ORCA_TIMEOUT_SEC) -> dict[str, Any]:
    proc = subprocess.run(
        [ORCA_BIN, *args, "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "").strip()[:240] or f"orca exited {proc.returncode}")
    parsed = json.loads(proc.stdout or "{}")
    if isinstance(parsed, dict) and parsed.get("ok") is False:
        err = parsed.get("error") or {}
        raise RuntimeError(str(err.get("message") or err)[:240])
    return parsed.get("result", {}) if isinstance(parsed, dict) else {}


def _run_lines(command: str) -> list[str]:
    proc = subprocess.run(
        command,
        shell=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=RESOLVE_TIMEOUT_SEC,
    )
    if proc.returncode != 0:
        return []
    return [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]


def load_map(path: str | Path | None = None) -> dict[str, Any]:
    map_path = Path(path or os.environ.get("ORCA_HC_MAP") or DEFAULT_MAP).expanduser()
    try:
        raw = json.loads(map_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"terminals": {}, "workers": []}
    if not isinstance(raw, dict):
        return {"terminals": {}, "workers": []}
    terminals = raw.get("terminals") if isinstance(raw.get("terminals"), dict) else {}
    workers = raw.get("workers") if isinstance(raw.get("workers"), list) else []
    return {"terminals": terminals, "workers": workers}


def live_terminals() -> list[dict[str, Any]]:
    terms = _orca_json(["terminal", "list"]).get("terminals")
    return [t for t in terms if isinstance(t, dict) and t.get("connected")] if isinstance(terms, list) else []


def agent_states() -> dict[str, str]:
    """Map Orca pane key (`tabId:leafId`) -> agent state (`working`, `done`, ...)."""
    try:
        agents = _orca_json(["agent", "list"]).get("agents")
    except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired):
        return {}
    out: dict[str, str] = {}
    for a in agents if isinstance(agents, list) else []:
        if isinstance(a, dict) and a.get("paneKey"):
            out[str(a["paneKey"])] = str(a.get("state") or "")
    return out


def _pane_key(t: dict[str, Any]) -> str:
    return f"{t.get('tabId')}:{t.get('leafId')}"


def resolve(name: str, terms: list[dict[str, Any]], mapping: dict[str, Any]) -> dict[str, Any] | None:
    """Return the live Orca terminal currently behind `name`, or None."""
    want = name.strip()
    if want.startswith("term_"):
        return next((t for t in terms if t.get("handle") == want), None)
    rule = mapping["terminals"].get(want)
    if isinstance(rule, dict):
        if rule.get("handle"):
            return next((t for t in terms if t.get("handle") == rule["handle"]), None)
        if rule.get("pane"):
            return next((t for t in terms if _pane_key(t) == rule["pane"]), None)
        if rule.get("resolve"):
            lines = _run_lines(str(rule["resolve"]))
            handle = lines[-1] if lines else ""
            return next((t for t in terms if t.get("handle") == handle), None)
        if rule.get("title"):
            repo = str(rule.get("repo") or "").strip()
            hits = [
                t for t in terms
                if str(rule["title"]) in str(t.get("title") or "")
                and (not repo or str(t.get("worktreePath") or "").rstrip("/").endswith("/" + repo))
            ]
            hits.sort(key=lambda t: t.get("lastOutputAt") or 0, reverse=True)
            return hits[0] if hits else None
        return None
    return next((t for t in terms if str(t.get("title") or "").strip() == want), None)


def _entry(name: str, term: dict[str, Any] | None, states: dict[str, str], parent: str = "") -> dict[str, Any]:
    state = states.get(_pane_key(term), "") if term else ""
    entry: dict[str, Any] = {
        "address": name,
        "name": name,
        "state": "live" if term else "closed",
        "status": "working" if state == "working" else "idle",
    }
    if term:
        entry["handle"] = term.get("handle")
        entry["title"] = term.get("title") or ""
        entry["cwd"] = term.get("worktreePath") or ""
    if parent:
        entry["parent"] = parent
    return entry


def cmd_ls() -> int:
    mapping = load_map()
    terms = live_terminals()
    states = agent_states()
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for name in mapping["terminals"]:
        term = resolve(name, terms, mapping)
        out.append(_entry(name, term, states))
        if term:
            seen.add(str(term.get("handle")))
    for group in mapping["workers"]:
        if not isinstance(group, dict) or not group.get("list"):
            continue
        parent = str(group.get("parent") or "")
        by_handle = {t.get("handle"): t for t in terms}
        for line in _run_lines(str(group["list"])):
            parts = line.split()
            if len(parts) < 2:
                continue
            # Accept "<name> <handle>" or "<handle> <name>".
            handle, name = (parts[0], parts[1]) if parts[0].startswith("term_") else (parts[1], parts[0])
            term = by_handle.get(handle)
            if term:
                out.append(_entry(name, term, states, parent))
                seen.add(str(term.get("handle")))
    for t in terms:
        if t.get("handle") not in seen:
            out.append(_entry(str(t.get("handle")), t, states))
    print(json.dumps({"terminals": out}, ensure_ascii=False))
    return 0


def _require(name: str) -> dict[str, Any]:
    term = resolve(name, live_terminals(), load_map())
    if not term:
        raise RuntimeError(f"no live Orca terminal for {name!r}")
    return term


RULE_RE = re.compile(r"^\s*[─━═]{8,}\s*$")
INPUT_PROMPT_RE = re.compile(r"^\s*[❯›>]\s*(?:Ask Codex to do anything|Type a message|Ask anything)?\s*$")
TIMING_RE = re.compile(r"^\s*(?:[✻✽✢✶✳*·]\s+\S+ for \d|•?\s*Worked for \d|•\s*Working \(\d)")


def clean_screen(lines: list[str]) -> list[str]:
    """Drop the agent TUI's bottom input box/status bar and turn-timing lines.

    Claude Code and Codex draw an input box (rule, prompt, rule, status line) at the bottom
    of the screen. It changes on every turn, so leaving it in makes it leak into replies.
    """
    out = [str(x).rstrip() for x in lines]
    while out and not out[-1].strip():
        out.pop()
    window = range(len(out) - 1, max(-1, len(out) - 16), -1)
    prompt_at = next((i for i in window if INPUT_PROMPT_RE.match(out[i])), None)
    if prompt_at is not None:
        cut = prompt_at
        if cut > 0 and RULE_RE.match(out[cut - 1]):
            cut -= 1
        out = out[:cut]
    return [line for line in out if not TIMING_RE.match(line)]


def cmd_read(name: str, lines: int) -> int:
    term = _require(name)
    res = _orca_json(["terminal", "read", "--terminal", str(term["handle"]), "--limit", str(max(1, lines))])
    tail = (res.get("terminal") or {}).get("tail") or []
    sys.stdout.write("\n".join(clean_screen(tail)) + "\n")
    return 0


def cmd_send(name: str, prompt: str) -> int:
    term = _require(name)
    _orca_json([
        "terminal", "send", "--terminal", str(term["handle"]), "--text", prompt,
        "--enter", "--wait-submit", str(SEND_SUBMIT_WAIT_SEC),
    ], timeout=ORCA_TIMEOUT_SEC + SEND_SUBMIT_WAIT_SEC)
    return 0


def cmd_wait(name: str, timeout_sec: int) -> int:
    term = _require(name)
    proc = subprocess.run(
        [ORCA_BIN, "terminal", "wait", "--terminal", str(term["handle"]), "--for", "tui-idle",
         "--timeout-ms", str(max(1, timeout_sec) * 1000), "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=max(1, timeout_sec) + 15,
    )
    if proc.returncode != 0:
        sys.stderr.write((proc.stderr or proc.stdout or "orca terminal wait failed").strip()[:240] + "\n")
        return 1
    return 0


def _opt(args: list[str], flag: str, default: int) -> int:
    if flag in args:
        i = args.index(flag)
        try:
            return int(args[i + 1])
        except (IndexError, ValueError):
            return default
    return default


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        sys.stderr.write("usage: orca_hc.py ls --json | read <t> [--lines N] | send <t> <prompt> | wait <t> [--timeout N]\n")
        return 2
    cmd, rest = args[0], args[1:]
    try:
        if cmd == "ls":
            return cmd_ls()
        if cmd == "read" and rest:
            return cmd_read(rest[0], _opt(rest, "--lines", 200))
        if cmd == "send" and len(rest) >= 2:
            return cmd_send(rest[0], rest[1])
        if cmd == "wait" and rest:
            return cmd_wait(rest[0], _opt(rest, "--timeout", 300))
    except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
        sys.stderr.write(f"orca_hc {cmd} failed: {exc}\n")
        return 1
    sys.stderr.write(f"orca_hc: unsupported command {cmd!r}\n")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
