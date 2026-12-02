"""Tests for kanban goal_mode — per-card Ralph-style goal loop.

Covers three layers:

1. DB: goal_mode / goal_max_turns persist through create_task + from_row,
   and a legacy DB (without the columns) migrates cleanly.
2. Spawn: _default_spawn sets the HERMES_KANBAN_GOAL_MODE env vars only
   when the card opts in.
3. Loop: goals.run_kanban_goal_loop continuation / completion / budget
   behaviour, driven entirely through injected callbacks (no live model).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import goals


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


# ---------------------------------------------------------------------------
# DB layer
# ---------------------------------------------------------------------------





def test_legacy_db_migrates_goal_columns(tmp_path, monkeypatch):
    """A tasks table created without goal columns must gain them on init."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    db_path = kb.kanban_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # Minimal legacy schema: tasks table missing goal_mode / goal_max_turns.
    legacy = sqlite3.connect(db_path)
    legacy.execute(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            body TEXT,
            assignee TEXT,
            status TEXT NOT NULL DEFAULT 'ready',
            priority INTEGER NOT NULL DEFAULT 0,
            created_by TEXT,
            created_at INTEGER NOT NULL,
            started_at INTEGER,
            completed_at INTEGER,
            workspace_kind TEXT NOT NULL DEFAULT 'scratch',
            workspace_path TEXT,
            claim_lock TEXT,
            claim_expires INTEGER
        )
        """
    )
    legacy.execute(
        "INSERT INTO tasks (id, title, status, priority, created_at, workspace_kind) "
        "VALUES ('legacy1', 'old', 'ready', 0, 1, 'scratch')"
    )
    legacy.commit()
    legacy.close()

    # init_db runs the additive migration.
    kb.init_db()
    with kbc.connect() as conn:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)")}
        assert "goal_mode" in cols
        assert "goal_max_turns" in cols
        task = kb.get_task(conn, "legacy1")
    # Existing row keeps the safe default.
    assert task.goal_mode is False
    assert task.goal_max_turns is None


# ---------------------------------------------------------------------------
# Spawn env
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# Goal loop logic (callback-injected, no live model)
# ---------------------------------------------------------------------------

def _patch_judge(monkeypatch, verdicts):
    """Make judge_goal return a scripted sequence of verdicts."""
    seq = list(verdicts)

    def _fake_judge(goal, response, subgoals=None, background_processes=None, **_kw):
        v = seq.pop(0) if seq else "done"
        # 5-tuple contract: verdict, reason, parse failure, wait, transport failure.
        return v, f"scripted:{v}", False, None, False

    monkeypatch.setattr(goals, "judge_goal", _fake_judge)


def test_loop_stops_when_worker_already_completed(monkeypatch):
    # Worker called kanban_complete on its first turn — no judging needed.
    _patch_judge(monkeypatch, ["continue"])  # should never be consulted
    turns = []

    res = goals.run_kanban_goal_loop(
        task_id="t1",
        goal_text="do the thing",
        run_turn=lambda p: turns.append(p) or "x",
        task_status_fn=lambda: "done",
        block_fn=lambda r: pytest.fail("should not block"),
        first_response="done already",
    )
    assert res["outcome"] == "completed_by_worker"
    assert turns == []  # no extra turns


def test_loop_stops_on_judge_transport_failure(monkeypatch):
    """Regression #91264: judge transport failure must stop the loop instead of
    being coerced to continue via WAIT."""
    def _failing_judge(*args, **kwargs):
        # 5-tuple: verdict, reason, parse_failed, wait, transport_failed
        return "wait", "judge transport unreachable", False, None, True

    monkeypatch.setattr(goals, "judge_goal", _failing_judge)
    turns = []

    res = goals.run_kanban_goal_loop(
        task_id="t1",
        goal_text="do the thing",
        run_turn=lambda p: turns.append(p) or "x",
        task_status_fn=lambda: "running",
        block_fn=lambda r: pytest.fail("should not block"),
        first_response="first attempt",
    )
    assert res["outcome"] == "stopped"
    assert "judge transport failure" in res["reason"]
    assert turns == []


def test_loop_stops_on_worker_failed_flag(monkeypatch):
    """Regression #91264: worker returning {'failed': True} stops the loop
    immediately with the failure reason."""
    _patch_judge(monkeypatch, ["continue", "continue"])

    res = goals.run_kanban_goal_loop(
        task_id="t1",
        goal_text="do the thing",
        run_turn=lambda p: {
            "response": "crashed mid-execution",
            "failed": True,
            "failure_reason": "context_window_exceeded",
        },
        task_status_fn=lambda: "running",
        block_fn=lambda r: pytest.fail("should not block"),
        first_response="first attempt",
    )
    assert res["outcome"] == "stopped"
    assert res["reason"] == "worker failed: context_window_exceeded"


def test_loop_stops_on_worker_failed_flag_default_reason(monkeypatch):
    """Regression #91264: worker returning {'failed': True} without failure_reason
    uses 'unknown' as fallback."""
    _patch_judge(monkeypatch, ["continue", "continue"])

    res = goals.run_kanban_goal_loop(
        task_id="t1",
        goal_text="do the thing",
        run_turn=lambda p: {
            "response": "crashed without reason",
            "failed": True,
        },
        task_status_fn=lambda: "running",
        block_fn=lambda r: pytest.fail("should not block"),
        first_response="first attempt",
    )
    assert res["outcome"] == "stopped"
    assert res["reason"] == "worker failed: unknown"







# ---------------------------------------------------------------------------
# Kanban handoff judge: the card's own Done clause is the only criterion
# ---------------------------------------------------------------------------

# A real card: the Done clause sits past the 2000-char window the generic judge
# truncated its goal text at, which is why the live judge never saw it.
CARD_BODY = (
    "Implement UPX-9999 until it passes Jude. " + ("Scope and process text. " * 120) + "\n"
    "Done when the ticket reads `Done in Dev` with its `linear-gate:v1` production record, "
    "and any closeout obligations written in UPX-9999's own description are complete."
)


def test_kanban_done_clause_extracts_the_cards_own_clause():
    clause = goals.kanban_done_clause(CARD_BODY)
    assert clause.startswith("Done when the ticket reads `Done in Dev`")
    assert "closeout obligations" in clause
    assert goals.kanban_done_clause("no completion clause in this body") == ""


def test_kanban_done_clause_ignores_quoted_and_code_markers():
    """A quoted anti-pattern, a code span, a fence or a `done=` token is not the card's clause."""
    body = (
        'The anti-pattern "Done means X" must not count as a clause.\n'
        "A run may log `Done when` in a code span.\n\n"
        "```\nDone when a fenced example\n```\n\n"
        "Done when the ticket reads `Done in Dev`.\n")
    assert goals.kanban_done_clause(body).startswith("Done when the ticket reads")
    assert goals.kanban_done_clause('capture done=true in the log') == ""
    assert goals.kanban_done_clause("DONE: shipped") == ""
    assert goals.kanban_done_clause('The card said "Done: not yet" in its preamble.') == ""


def test_kanban_judge_prompt_carries_the_done_clause_past_the_generic_truncation(monkeypatch):
    """The judge must receive the card's Done clause as its own authoritative block.

    The live refusal (UPX-3143/UPX-3242 cards) came from ``judge_goal`` truncating the
    card text at 2000 chars: every UPX Done clause starts past 2000, so the judge
    graded the preamble and demanded production proof the card never asked for.
    """
    seen = {}

    def _fake_call(call_llm, system_prompt, user_prompt, timeout):
        seen["system"], seen["user"] = system_prompt, user_prompt
        return '{"verdict": "done", "reason": "the named state is documented"}'

    monkeypatch.setattr(goals, "_call_goal_judge_llm", _fake_call)
    assert CARD_BODY.index("Done when") > 2000

    verdict, _reason, parse_failed, _wait, transport_failed = goals.judge_goal(
        goal=f"UPX-9999 todo\n\n{CARD_BODY}",
        last_response=(
            "linear-ls read-back: UPX-9999 reads `Done in Dev`; `linear-gate:v1` record "
            "PROD-9999 names the production proof as pending."),
        kanban_card=True,
    )
    assert (verdict, parse_failed, transport_failed) == ("done", False, False)
    assert "Done when the ticket reads `Done in Dev`" in seen["user"]
    assert "only acceptance criterion" in seen["system"].lower()
    assert "do not require a later stage" in seen["system"].lower()


def test_kanban_judge_keeps_the_handoff_refusal(monkeypatch):
    """A card that hands its own question to the human is refused, never DONE."""
    seen = {}

    def _fake_call(call_llm, system_prompt, user_prompt, timeout):
        seen["system"] = system_prompt
        return '{"verdict": "blocked", "reason": "the remaining step needs the owner"}'

    monkeypatch.setattr(goals, "_call_goal_judge_llm", _fake_call)
    verdict, _reason, _parse, _wait, transport_failed = goals.judge_goal(
        goal="UPX-9999 todo\n\nDone when the ticket reads `Done in Dev`.",
        last_response="Dev work is done; the owner must now approve the production promotion.",
        kanban_card=True,
    )
    assert (verdict, transport_failed) == ("blocked", False)
    assert "handed to the human" in seen["system"]


def test_kanban_goal_loop_judges_the_card_done_clause(monkeypatch):
    """The in-turn loop judge must read the card the same way the handoff gate does."""
    calls = []

    def _fake_judge(goal, response, **kw):
        calls.append(kw)
        return "done", "the named state is documented", False, None, False

    monkeypatch.setattr(goals, "judge_goal", _fake_judge)
    statuses = iter(["running", "done"])
    res = goals.run_kanban_goal_loop(
        task_id="t_card",
        goal_text=f"UPX-9999 todo\n\n{CARD_BODY}",
        run_turn=lambda prompt: "called kanban_complete",
        task_status_fn=lambda: next(statuses),
        block_fn=lambda r: pytest.fail("should not block"),
        first_response="first turn",
    )
    assert res["outcome"] == "completed_by_worker"
    assert calls and calls[0].get("kanban_card") is True


# ---------------------------------------------------------------------------
# CLI judge gate tests (hermes kanban complete bypass fix)
# ---------------------------------------------------------------------------

class TestCLIJudgeGate:
    """hermes kanban complete must apply the same goal_mode judge gate as the
    kanban_complete tool (Issue #38367 sibling gap).

    Uses mocks for kb.get_task and kb.complete_task to avoid depending on the
    full kanban_db schema; the gate logic is the unit under test.
    """

    def _run(self, monkeypatch, *, goal_mode=True, judge_available=True,
             verdict="done", reason="", complete_ok=True, summary="done"):
        import argparse
        import types
        from unittest.mock import MagicMock
        from hermes_cli.kanban import _cmd_complete

        fake_task = types.SimpleNamespace(
            id="t_goal",
            goal_mode=goal_mode,
            title="Finish report",
            body="acceptance: criteria",
        )
        fake_conn = MagicMock()
        complete_calls: list = []

        def fake_connect_closing():
            from contextlib import contextmanager
            @contextmanager
            def _cm():
                yield fake_conn
            return _cm()

        def fake_complete_task(conn, tid, **kw):
            complete_calls.append(tid)
            return complete_ok

        monkeypatch.setattr("hermes_cli.kanban.kb.get_task", lambda conn, tid: fake_task)
        monkeypatch.setattr("hermes_cli.kanban.kb.complete_task", fake_complete_task)
        monkeypatch.setattr("hermes_cli.kanban.kbc.connect_closing", fake_connect_closing)
        monkeypatch.setattr("hermes_cli.kanban._worker_run_id_for", lambda _: None)

        _aux_client = (object(), "judge-model") if judge_available else (None, None)
        monkeypatch.setattr(
            "agent.auxiliary_client.get_text_auxiliary_client",
            lambda name: _aux_client,
        )
        # Match the real judge_goal contract:
        # (verdict, reason, parse_failed, wait_directive, transport_failed)
        monkeypatch.setattr(
            "hermes_cli.goals.judge_goal",
            lambda **kw: (verdict, reason, False, None, False),
        )

        args = argparse.Namespace(task_ids=["t1"], summary=summary, result=None, metadata=None)
        return _cmd_complete(args), complete_calls

    def test_judge_rejects_premature_completion(self, monkeypatch):
        rc, complete_calls = self._run(
            monkeypatch, verdict="continue", reason="criteria not met"
        )
        assert rc != 0, "judge rejection must produce non-zero exit code"
        assert complete_calls == [], (
            "complete_task must NOT be invoked when the judge rejects"
        )


    def test_non_goal_mode_task_skips_gate(self, monkeypatch):
        """Plain (non-goal_mode) tasks are never sent to the judge."""
        rc, complete_calls = self._run(monkeypatch, goal_mode=False)
        assert rc == 0
        assert complete_calls == ["t1"]

    def test_judge_blocked_verdict_rejects_completion(self, monkeypatch):
        """#100954: an unachievable goal must not complete silently.

        The judge's ``blocked`` verdict is a refusal, not a completion —
        ``complete_task`` must never run.
        """
        rc, complete_calls = self._run(
            monkeypatch,
            verdict="blocked",
            reason="the target repository does not exist",
        )
        assert rc != 0, "blocked verdict must reject the completion"
        assert complete_calls == [], "an unachievable goal must never reach complete_task"
