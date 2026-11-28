"""Tests for the kanban CLI surface (hermes_cli.kanban)."""

from __future__ import annotations

import argparse
import json
import threading
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


# ---------------------------------------------------------------------------
# Workspace flag parsing
# ---------------------------------------------------------------------------







# ---------------------------------------------------------------------------
# run_slash smoke tests (end-to-end via the same entry both CLI and gateway use)
# ---------------------------------------------------------------------------



def test_kanban_list_json_includes_session_id(kanban_home):
    """JSON output exposes `session_id` so external clients (Scarf, web
    dashboards) don't need a side query to filter by chat session."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    with kbc.connect() as conn:
        kb.create_task(
            conn, title="acp task", assignee="alice", session_id="acp-x"
        )
    raw = kc.run_slash("list --json")
    payload = json.loads(raw)
    assert any(
        row.get("title") == "acp task"
        and row.get("session_id") == "acp-x"
        for row in payload
    )


def test_run_slash_stats_text_includes_review_lane(kanban_home):
    """``stats`` text output must surface the ``review`` lane: board_stats() counts
    every non-archived status, so the ``By status:`` block must list ``review`` too
    or its count silently disappears while ``--json`` still shows it."""
    import re

    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="needs review", assignee="alice")
        assert kb.request_review(conn, tid, summary="s", force=True)

    assert re.search(r"review\s+1", kc.run_slash("stats"))
    assert json.loads(kc.run_slash("stats --json"))["by_status"].get("review") == 1


def test_kanban_show_json_includes_runtime_limit(kanban_home):
    with kbc.connect() as conn:
        bounded_id = kb.create_task(
            conn, title="bounded task", max_runtime_seconds=2700
        )
        uncapped_id = kb.create_task(conn, title="uncapped task")

    bounded = json.loads(kc.run_slash(f"show {bounded_id} --json"))
    uncapped = json.loads(kc.run_slash(f"show {uncapped_id} --json"))

    assert bounded["task"]["max_runtime_seconds"] == 2700
    assert uncapped["task"]["max_runtime_seconds"] is None


def test_kanban_show_text_renders_graph_with_open_connection(kanban_home):
    with kbc.connect_closing() as conn:
        parent_id = kb.create_task(conn, title="parent task")
        child_id = kb.create_task(conn, title="child task")
        kb.link_tasks(conn, parent_id=parent_id, child_id=child_id)

    output = kc.run_slash(f"show {child_id}")

    assert "child task" in output
    assert parent_id in output
    assert "Cannot operate on a closed database" not in output


def test_kanban_show_text_renders_legacy_iso_completed_at(kanban_home):
    with kbc.connect_closing() as conn:
        task_id = kb.create_task(conn, title="legacy stamp")
        kb.complete_task(conn, task_id, result="ok", force=True)
        conn.execute("UPDATE tasks SET completed_at = '2026-09-30T14:22:11' WHERE id = ?", (task_id,))
        conn.commit()

    output = kc.run_slash(f"show {task_id}")

    assert "completed: 2026-09-30 14:22" in " ".join(output.split())


def test_show_survives_iso_strings_in_integer_timestamp_columns(kanban_home):
    """`kanban show` must not crash on ISO-8601 strings written into the
    INTEGER timestamp columns of tasks / task_runs / task_events by raw SQL
    outside the mutators (#97455): both output modes stay readable and serve
    epoch ints instead of raising ``invalid literal for int()``."""
    iso_utc = "2026-08-28T14:35:22+00:00"
    iso_z = "2026-08-28T16:58:56.613Z"
    with kbc.connect_closing() as conn:
        task_id = kb.create_task(conn, title="corrupted card", assignee="alice")
        assert kb.claim_task(conn, task_id)
        assert kb.complete_task(conn, task_id, summary="done")
        conn.execute("UPDATE task_runs SET ended_at = ? WHERE task_id = ?", (iso_utc, task_id))
        conn.execute("UPDATE tasks SET completed_at = ? WHERE id = ?", (iso_z, task_id))
        conn.execute("UPDATE task_events SET created_at = ? WHERE task_id = ?", (iso_z, task_id))
        conn.commit()

    output = kc.run_slash(f"show {task_id}")
    assert f"Task {task_id}: corrupted card" in output
    assert "invalid literal" not in output

    payload = json.loads(kc.run_slash(f"show {task_id} --json"))
    assert payload["task"]["id"] == task_id
    assert [r["ended_at"] for r in payload["runs"]] == [1787927722]  # iso_utc, not a 0 fallback
    assert payload["events"] and {e["created_at"] for e in payload["events"]} == {1787936336}  # iso_z


def test_kanban_edit_updates_documented_task_fields(kanban_home):
    with kbc.connect_closing() as conn:
        task_id = kb.create_task(conn, title="old title", body="old body", priority=2)

    kc.run_slash(
        f"edit {task_id} --title 'new title' --body 'new body' --priority 70"
    )

    with kbc.connect_closing() as conn:
        task = kb.get_task(conn, task_id)
        events = kb.list_events(conn, task_id)
    assert (task.title, task.body, task.priority) == ("new title", "new body", 70)
    assert any(event.kind == "reprioritized" for event in events)


def test_worker_link_preserves_foreign_child_rules(kanban_home, monkeypatch):
    with kbc.connect_closing() as conn:
        worker = kb.create_task(conn, title="worker")
        assert kb.claim_task(conn, worker, claimer="worker") is not None
        worker_run_id = kb.get_task(conn, worker).current_run_id
        parent = kb.create_task(conn, title="unfinished parent")
        ready_child = kb.create_task(conn, title="foreign ready child")
        running_child = kb.create_task(conn, title="foreign running child")
        assert kb.claim_task(conn, running_child, claimer="other") is not None

    monkeypatch.setenv("HERMES_KANBAN_TASK", worker)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(worker_run_id))

    assert kc._cmd_link(argparse.Namespace(
        parent_id=parent, child_id=ready_child,
    )) == 0
    with pytest.raises(ValueError, match="child is already running"):
        kc._cmd_link(argparse.Namespace(
            parent_id=parent, child_id=running_child,
        ))
    # Owner handoff: the worker links its own running card, proving ownership
    # with HERMES_KANBAN_RUN_ID — the one path _cmd_link forwards a run id for.
    assert kc._cmd_link(argparse.Namespace(
        parent_id=parent, child_id=worker,
    )) == 0

    with kbc.connect_closing() as conn:
        assert kb.parent_ids(conn, ready_child) == [parent]
        assert kb.parent_ids(conn, running_child) == []
        assert kb.parent_ids(conn, worker) == [parent]


def test_board_override_is_isolated_per_concurrent_call(kanban_home, monkeypatch):
    kb.create_board("alpha")
    kb.create_board("beta")

    parser = argparse.ArgumentParser(prog="hermes", add_help=False)
    sub = parser.add_subparsers(dest="command")
    kc.build_parser(sub)

    barrier = threading.Barrier(2)
    original_init_db = kb.init_db

    def slow_init_db(*args, **kwargs):
        try:
            barrier.wait(timeout=5)
        except threading.BrokenBarrierError:
            pass
        return original_init_db(*args, **kwargs)

    monkeypatch.setattr(kb, "init_db", slow_init_db)

    failures: list[str] = []

    def worker(board: str, title: str) -> None:
        args = parser.parse_args(["kanban", "--board", board, "create", title])
        rc = kc.kanban_command(args)
        if rc != 0:
            failures.append(f"{board}:{rc}")

    t1 = threading.Thread(target=worker, args=("alpha", "alpha-task"))
    t2 = threading.Thread(target=worker, args=("beta", "beta-task"))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert failures == []

    with kbc.connect_closing(board="alpha") as conn:
        alpha_titles = [row.title for row in kb.list_tasks(conn, limit=100)]
    with kbc.connect_closing(board="beta") as conn:
        beta_titles = [row.title for row in kb.list_tasks(conn, limit=100)]

    assert alpha_titles == ["alpha-task"]
    assert beta_titles == ["beta-task"]


# ---------------------------------------------------------------------------
# Integration with the COMMAND_REGISTRY
# ---------------------------------------------------------------------------






# ---------------------------------------------------------------------------
# reclaim + reassign CLI smoke tests
# ---------------------------------------------------------------------------

def test_run_slash_reclaim_running_task(kanban_home):
    import re
    import time
    import secrets
    from hermes_cli import kanban_db_connect as kbc

    out1 = kc.run_slash("create 'stuck worker task' --assignee broken-model")
    m = re.search(r"(t_[a-f0-9]+)", out1)
    assert m
    tid = m.group(1)

    # Simulate a running claim outside TTL.
    conn = kbc.connect()
    try:
        lock = secrets.token_hex(4)
        conn.execute(
            "UPDATE tasks SET status='running', claim_lock=?, claim_expires=?, "
            "worker_pid=? WHERE id=?",
            (lock, int(time.time()) + 3600, 4242, tid),
        )
        conn.execute(
            "INSERT INTO task_runs (task_id, status, claim_lock, claim_expires, "
            "worker_pid, started_at) VALUES (?, 'running', ?, ?, ?, ?)",
            (tid, lock, int(time.time()) + 3600, 4242, int(time.time())),
        )
        rid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute("UPDATE tasks SET current_run_id=? WHERE id=?", (rid, tid))
        conn.commit()
    finally:
        conn.close()

    out = kc.run_slash(f"reclaim {tid} --reason 'test'")
    assert "Reclaimed" in out, out
    # Status back to ready.
    out2 = kc.run_slash(f"show {tid}")
    assert "ready" in out2.lower()




# ---------------------------------------------------------------------------
# LS-4406 — voided completion from the operator CLI (R5)
# ---------------------------------------------------------------------------

OWNER_CARD = "ddcf36a3-a297-4b21-b799-87a2f205ee24"


def _ready_goal_card_with_history(reasons):
    """A goal-mode card back in ``ready`` (no live run) whose latest
    ``needs_input`` block already carries the owner citation and was unblocked."""
    with kbc.connect_closing() as conn:
        tid = kb.create_task(
            conn, title="goal voided by the owner", body="Must achieve X.", goal_mode=True)
        for reason in reasons:
            assert kb.claim_task(conn, tid)
            run = kb._current_run_id(conn, tid)
            assert kb.block_task(conn, tid, reason=reason, kind="needs_input",
                                 expected_run_id=run)
            assert kb.unblock_task(conn, tid)
        assert kb.get_task(conn, tid).status == "ready"
    return tid


def test_cli_complete_voided_closes_after_owner_answer(kanban_home, monkeypatch):
    """R5: the operator closes a goal-mode card as voided after the cited owner
    card was answered — same metadata/payload as the tool path, no archive."""
    monkeypatch.setenv("HERMES_PROFILE", "operator")
    # A rejecting judge that must never be consulted on the voided path.
    monkeypatch.setattr(
        kc, "_goal_mode_handoff_rejection",
        lambda task, evidence: ("blocked", "judge says no"))

    tid = _ready_goal_card_with_history([f"Owner decision live on Paraphe: request_id {OWNER_CARD}"])
    out = kc.run_slash(
        f"complete {tid} --outcome voided --authorized-by {OWNER_CARD} "
        "--disposition 'LS-3430 set Canceled, replacement LS-4405 filed' "
        "--summary 'executed the owner disposition'")
    assert "Completed" in out, out

    with kbc.connect_closing() as conn:
        task = kb.get_task(conn, tid)
        assert task.status == "done"
        run = kb.latest_run(conn, tid)
        meta = run.metadata if isinstance(run.metadata, dict) else json.loads(run.metadata or "{}")
        assert meta["outcome"] == "voided"
        assert meta["authorized_by"] == OWNER_CARD
        assert meta["disposition"].startswith("LS-3430 set Canceled")
        kinds = [e.kind for e in kb.list_events(conn, tid)]
        assert "archived" not in kinds
        closed = [e for e in kb.list_events(conn, tid) if e.kind == "completed"][-1].payload
        if isinstance(closed, str):
            closed = json.loads(closed)
        assert (closed["outcome"], closed["authorized_by"]) == ("voided", OWNER_CARD)


def test_cli_complete_voided_refuses_unproven_authority(kanban_home, monkeypatch):
    """R2/R5 refusal table: none of these rows closes the card, and none leaks a
    judge verdict as the reason."""
    monkeypatch.setenv("HERMES_PROFILE", "operator")
    monkeypatch.setattr(
        kc, "_goal_mode_handoff_rejection",
        lambda task, evidence: ("blocked", "judge says no"))

    with kbc.connect_closing() as conn:
        plain = kb.create_task(conn, title="not a goal card")
        no_history = kb.create_task(conn, title="goal, never blocked", goal_mode=True)
    open_parent = _ready_goal_card_with_history([f"request_id {OWNER_CARD}"])
    unlinked = _ready_goal_card_with_history([f"request_id {OWNER_CARD}"])
    with kbc.connect_closing() as conn:
        parent2 = kb.create_task(conn, title="open parent")
        kb.link_tasks(conn, parent_id=parent2, child_id=open_parent)

    cases = [
        (plain, f"--authorized-by {OWNER_CARD} --disposition 'x' --summary 'y'",
         "not goal_mode"),
        (no_history, f"--authorized-by {OWNER_CARD} --disposition 'x' --summary 'y'",
         "has no needs_input block"),
        (open_parent, f"--authorized-by {OWNER_CARD} --disposition 'x' --summary 'y'",
         parent2),
        (open_parent, f"--authorized-by {OWNER_CARD} --disposition '' --summary 'y'",
         "--disposition"),
        (unlinked, "--authorized-by not-a-uuid --disposition 'x' --summary 'y'",
         "canonical UUID"),
    ]
    for tid, flags, expected in cases:
        out = kc.run_slash(f"complete {tid} --outcome voided {flags}")
        assert expected in out, (tid, expected, out)
        assert "judge says no" not in out, (tid, out)
        with kbc.connect_closing() as conn:
            assert kb.get_task(conn, tid).status != "done", (tid, out)


def test_cli_goal_gate_hints_name_available_transitions(kanban_home, monkeypatch):
    """R3: both CLI gate hints — the blocked verdict and the continue verdict —
    name the voided path and an admitted block kind, and never point at Kanban
    edit (not a worker verb)."""
    monkeypatch.setenv("HERMES_PROFILE", "operator")
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="goal card", goal_mode=True, body="Must achieve X.")

    for verdict in ("blocked", "continue"):
        monkeypatch.setattr(
            kc, "_goal_mode_handoff_rejection",
            lambda task, evidence, v=verdict: (v, "judge says no"))
        for command in (f"complete {tid} --summary 'done, trust me'",
                        f"request-review {tid} --summary 'done, trust me'"):
            out = kc.run_slash(command)
            assert "judge says no" in out, (verdict, command, out)
            assert "kanban edit" not in out and "kanban_edit" not in out, (verdict, command, out)
            assert "outcome voided" in out, (verdict, command, out)
            assert "kanban block" in out, (verdict, command, out)
    with kbc.connect_closing() as conn:
        assert kb.get_task(conn, tid).status == "ready"



# ---------------------------------------------------------------------------
# /kanban help / no-args / unknown-action UX (issue #21794)
# ---------------------------------------------------------------------------


