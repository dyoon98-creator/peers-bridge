"""Unit tests for orca_hc.py, the `hc`-compatible Orca shim used with herdr_bridge.py."""

from __future__ import annotations

import json
from typing import Any

import pytest

import orca_hc as oh


def _term(handle: str, title: str = "", path: str = "/w/app", tab: str = "t", leaf: str = "l",
          last: int = 0) -> dict[str, Any]:
    return {"handle": handle, "title": title, "worktreePath": path, "tabId": tab, "leafId": leaf,
            "connected": True, "lastOutputAt": last}


TERMS = [
    _term("term_aaa", "app lead", "/w/app", "ta", "la", 10),
    _term("term_bbb", "docs lead", "/w/docs", "tb", "lb", 20),
    _term("term_ccc", "worker one", "/w/app", "tc", "lc", 5),
]


def _mapping(**terminals: Any) -> dict[str, Any]:
    return {"terminals": terminals, "workers": []}


def test_resolve_literal_handle() -> None:
    assert oh.resolve("term_bbb", TERMS, _mapping())["handle"] == "term_bbb"
    assert oh.resolve("term_missing", TERMS, _mapping()) is None


def test_resolve_by_pane_handle_and_title_rules() -> None:
    m = _mapping(
        byPane={"pane": "ta:la"},
        byHandle={"handle": "term_ccc"},
        byTitle={"title": "lead", "repo": "docs"},
    )
    assert oh.resolve("byPane", TERMS, m)["handle"] == "term_aaa"
    assert oh.resolve("byHandle", TERMS, m)["handle"] == "term_ccc"
    assert oh.resolve("byTitle", TERMS, m)["handle"] == "term_bbb"


def test_resolve_title_rule_prefers_most_recent_output() -> None:
    m = _mapping(anyLead={"title": "lead"})
    assert oh.resolve("anyLead", TERMS, m)["handle"] == "term_bbb"


def test_resolve_command_rule_uses_last_printed_handle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(oh, "_run_lines", lambda cmd: ["source=x", "term_aaa"])
    assert oh.resolve("lead", TERMS, _mapping(lead={"resolve": "finder"}))["handle"] == "term_aaa"
    monkeypatch.setattr(oh, "_run_lines", lambda cmd: [])
    assert oh.resolve("lead", TERMS, _mapping(lead={"resolve": "finder"})) is None


def test_resolve_falls_back_to_exact_tab_title() -> None:
    assert oh.resolve("worker one", TERMS, _mapping())["handle"] == "term_ccc"
    assert oh.resolve("unknown", TERMS, _mapping()) is None


def test_ls_reports_hc_shape_with_workers_and_closed_sessions(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mapping = {
        "terminals": {"app-lead": {"pane": "ta:la"}, "gone-lead": {"handle": "term_zzz"}},
        "workers": [{"list": "lanes", "parent": "app-lead"}],
    }
    monkeypatch.setattr(oh, "load_map", lambda path=None: mapping)
    monkeypatch.setattr(oh, "live_terminals", lambda: TERMS)
    monkeypatch.setattr(oh, "agent_states", lambda: {"ta:la": "working", "tc:lc": "done"})
    monkeypatch.setattr(oh, "_run_lines", lambda cmd: ["term_ccc w1", "bad-line", "w2 term_nope"])

    assert oh.cmd_ls() == 0
    rows = {r["address"]: r for r in json.loads(capsys.readouterr().out)["terminals"]}

    assert rows["app-lead"]["state"] == "live" and rows["app-lead"]["status"] == "working"
    assert rows["gone-lead"] == {"address": "gone-lead", "name": "gone-lead", "state": "closed", "status": "idle"}
    assert rows["w1"]["parent"] == "app-lead" and rows["w1"]["status"] == "idle"
    assert "w2" not in rows
    # Unmapped live terminals stay addressable by their raw handle.
    assert rows["term_bbb"]["state"] == "live"
    assert "term_aaa" not in rows and "term_ccc" not in rows


def test_clean_screen_drops_claude_input_box_and_timing() -> None:
    screen = [
        "⏺ 2 + 3은 5입니다.",
        "✻ Churned for 1s · done 11:00 AM",
        "─" * 40,
        "❯ ",
        "─" * 40,
        "  [statusline]",
        "  ⏵⏵ bypass permissions on (shift+tab to cycle)",
        "",
    ]
    assert oh.clean_screen(screen) == ["⏺ 2 + 3은 5입니다."]


def test_clean_screen_drops_codex_input_box() -> None:
    screen = [
        "• 완료했습니다.",
        "  Worked for 1m 57s • 10:00 PM",
        "› Ask Codex to do anything",
        "  GPT model · /repo · title · Main [default]",
        "  ← for agents · ? for shortcuts",
    ]
    assert oh.clean_screen(screen) == ["• 완료했습니다."]


def test_clean_screen_keeps_plain_output_untouched() -> None:
    assert oh.clean_screen(["line one", "> quoted text stays", "line three"]) == [
        "line one", "> quoted text stays", "line three"]


def test_read_send_wait_call_orca_with_resolved_handle(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[list[str]] = []

    def fake_orca_json(args: list[str], timeout: float = 0) -> dict[str, Any]:
        calls.append(args)
        if args[:2] == ["terminal", "read"]:
            return {"terminal": {"tail": ["hello", "› Ask Codex to do anything", "  footer"]}}
        return {}

    monkeypatch.setattr(oh, "load_map", lambda path=None: _mapping(lead={"pane": "tb:lb"}))
    monkeypatch.setattr(oh, "live_terminals", lambda: TERMS)
    monkeypatch.setattr(oh, "_orca_json", fake_orca_json)

    assert oh.main(["read", "lead", "--lines", "50"]) == 0
    assert capsys.readouterr().out == "hello\n"
    assert calls[-1] == ["terminal", "read", "--terminal", "term_bbb", "--limit", "50"]

    assert oh.main(["send", "lead", "do it"]) == 0
    assert calls[-1][:6] == ["terminal", "send", "--terminal", "term_bbb", "--text", "do it"]
    assert "--enter" in calls[-1]

    class Proc:
        returncode = 1
        stdout = ""
        stderr = "timed out"

    monkeypatch.setattr(oh.subprocess, "run", lambda *a, **k: Proc())
    assert oh.main(["wait", "lead", "--timeout", "3"]) == 1
    Proc.returncode = 0
    assert oh.main(["wait", "lead", "--timeout", "3"]) == 0


def test_missing_terminal_and_bad_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(oh, "load_map", lambda path=None: _mapping())
    monkeypatch.setattr(oh, "live_terminals", lambda: TERMS)
    assert oh.main(["read", "nobody"]) == 1
    assert oh.main([]) == 2
    assert oh.main(["frobnicate"]) == 2


def test_load_map_tolerates_missing_or_invalid_file(tmp_path: Any) -> None:
    assert oh.load_map(tmp_path / "missing.json") == {"terminals": {}, "workers": []}
    bad = tmp_path / "bad.json"
    bad.write_text("[1, 2]", encoding="utf-8")
    assert oh.load_map(bad) == {"terminals": {}, "workers": []}
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"terminals": {"a": {"handle": "term_x"}}}), encoding="utf-8")
    assert oh.load_map(good)["terminals"] == {"a": {"handle": "term_x"}}
