"""Open-children gate on ``complete_task`` (loop-gate-noop, t_ca1c4a33).

A parent may not complete with NO evidence while linked children that never
started (not done/archived, empty result, no substantive summary on ANY run) are
open — unless ``metadata.superseded_by`` or a non-empty string
``metadata.allow_open_children`` carries an explicit carve-out.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


ROOT = Path(__file__).parents[2]


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with an empty kanban DB (mirrors test_kanban_db.py)."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _make_parent_with_todo_child(conn) -> tuple[str, str]:
    """Parent (ready) with one linked child parked in todo, no evidence."""
    parent = kb.create_task(conn, title="parent task")
    child = kb.create_task(conn, title="child task", parents=[parent])
    return parent, child


def _make_parent_with_done_children(conn, n: int = 2) -> tuple[str, list[str]]:
    """Parent whose children were all completed before being linked.

    Children complete standalone (no children of their own -> no gate), then
    link to the parent; linking never demotes a done child.
    """
    parent = kb.create_task(conn, title="parent task")
    kids = [kb.create_task(conn, title=f"child task {i}") for i in range(n)]
    for kid in kids:
        assert kb.complete_task(conn, kid)
    for kid in kids:
        kb.link_tasks(conn, parent, kid)
    return parent, kids


def _make_parent_with_running_child(conn) -> tuple[str, str]:
    """Parent (ready) with one linked child running, no evidence yet.

    Raw status flip mirrors test_kanban_core_functionality.py: the gate only
    reads status/result/run-summary, so no claim machinery is needed.
    """
    parent = kb.create_task(conn, title="parent task")
    child = kb.create_task(conn, title="child task", parents=[parent])
    conn.execute("UPDATE tasks SET status = 'running' WHERE id = ?", (child,))
    conn.commit()
    return parent, child


# ---------------------------------------------------------------------------
# A: open child, empty evidence everywhere -> refuse, name the child
# ---------------------------------------------------------------------------


def test_open_child_with_empty_evidence_blocks_completion(kanban_home):
    with kbc.connect() as conn:
        parent, child = _make_parent_with_todo_child(conn)
        with pytest.raises(kb.OpenChildrenError) as exc_info:
            kb.complete_task(conn, parent)
        assert isinstance(exc_info.value, ValueError)
        msg = str(exc_info.value)
        assert f"{child} (todo)" in msg
        assert parent in msg
        # Refused before any write txn: nothing changed.
        assert kb.get_task(conn, parent).status == "ready"
        assert kb.get_task(conn, child).status == "todo"


def test_multiple_open_children_all_named_and_nothing_changes(kanban_home):
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="parent task")
        kids = [
            kb.create_task(conn, title=f"child task {i}", parents=[parent])
            for i in range(2)
        ]
        with pytest.raises(kb.OpenChildrenError) as exc_info:
            kb.complete_task(conn, parent)
        msg = str(exc_info.value)
        for kid in kids:
            assert f"{kid} (todo)" in msg
        assert "2 open child task(s)" in msg
        assert kb.get_task(conn, parent).status == "ready"
        assert all(kb.get_task(conn, kid).status == "todo" for kid in kids)


def test_terminal_parent_with_open_child_noops_instead_of_refusing(kanban_home):
    """Completing an already-done id is a plain noop (False) even when an open
    evidence-less child was linked after it closed — the CAS accepts only
    running/ready/blocked/review, so the gate must not fire for it."""
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="parent task")
        assert kb.complete_task(conn, parent)  # done before any child exists
        kid = kb.create_task(conn, title="late child task", parents=[parent])
        kid_status = kb.get_task(conn, kid).status  # ready: its parent is done
        assert kb.complete_task(conn, parent) is False
        assert kb.get_task(conn, parent).status == "done"
        assert kb.get_task(conn, kid).status == kid_status


def test_blank_allow_open_children_is_not_an_override(kanban_home):
    with kbc.connect() as conn:
        parent, _child = _make_parent_with_todo_child(conn)
        for value in ("", "   "):
            with pytest.raises(kb.OpenChildrenError):
                kb.complete_task(conn, parent, metadata={"allow_open_children": value})


def test_nonempty_evidence_with_open_child_completes(kanban_home):
    with kbc.connect() as conn:
        parent, child = _make_parent_with_todo_child(conn)
        assert kb.complete_task(conn, parent, result="evidence that stands alone")
        assert kb.get_task(conn, parent).status == "done"
        # Child untouched by the gate itself; recompute_ready promotes it
        # todo -> ready now that its parent is done.
        assert kb.get_task(conn, child).status == "ready"


def test_blank_summary_but_real_result_completes(kanban_home):
    """Regression (loop-gate-noop): the gate used ``not (summary or
    result or "").strip()``, and ``summary or result`` takes the FIRST
    truthy value — a whitespace-only ``summary`` shadowed a substantive
    ``result`` and refused an evidenced completion. Either field carrying
    evidence must pass; gate only when BOTH are substantively empty."""
    with kbc.connect() as conn:
        parent, _child = _make_parent_with_todo_child(conn)
        assert kb.complete_task(conn, parent, summary="  ", result="evidence")
        assert kb.get_task(conn, parent).status == "done"
        assert kb.get_task(conn, parent).result == "evidence"


def test_real_summary_but_blank_result_completes(kanban_home):
    """Mirror of the regression above: the evidence rides in ``summary``
    while ``result`` is whitespace-only — must complete, not gate."""
    with kbc.connect() as conn:
        parent, _child = _make_parent_with_todo_child(conn)
        assert kb.complete_task(conn, parent, summary="evidence", result="  ")
        assert kb.get_task(conn, parent).status == "done"


# ---------------------------------------------------------------------------
# B: explicit allow_open_children override
# ---------------------------------------------------------------------------


def test_allow_open_children_override_completes(kanban_home):
    with kbc.connect() as conn:
        parent, _child = _make_parent_with_todo_child(conn)
        assert kb.complete_task(
            conn, parent, metadata={"allow_open_children": "waiving for test"},
        )
        assert kb.get_task(conn, parent).status == "done"


# ---------------------------------------------------------------------------
# C: supersede carve-out
# ---------------------------------------------------------------------------


def test_superseded_by_override_completes(kanban_home):
    with kbc.connect() as conn:
        parent, _child = _make_parent_with_todo_child(conn)
        assert kb.complete_task(conn, parent, metadata={"superseded_by": "t_super"})
        assert kb.get_task(conn, parent).status == "done"


# ---------------------------------------------------------------------------
# D: all children done/archived + empty parent result -> legitimate empty close
# ---------------------------------------------------------------------------


def test_all_children_done_empty_parent_completes(kanban_home):
    with kbc.connect() as conn:
        parent, kids = _make_parent_with_done_children(conn)
        assert kb.complete_task(conn, parent)
        assert kb.get_task(conn, parent).status == "done"
        assert all(kb.get_task(conn, kid).status == "done" for kid in kids)


def test_all_children_archived_empty_parent_completes(kanban_home):
    """Archived is terminal like done: a linked child archived away — never
    run, no result, no run summary — is not an offending child, so the
    evidence-less parent closes normally. Raw status flip mirrors
    ``_make_parent_with_running_child``: the gate only reads
    status/result/run-summary, so no archive machinery is needed."""
    with kbc.connect() as conn:
        parent, child = _make_parent_with_todo_child(conn)
        conn.execute("UPDATE tasks SET status = 'archived' WHERE id = ?", (child,))
        conn.commit()
        assert kb.complete_task(conn, parent, result="", summary="")
        assert kb.get_task(conn, parent).status == "done"
        assert kb.get_task(conn, child).status == "archived"


# ---------------------------------------------------------------------------
# E: children done + non-empty evidence -> unchanged behavior, result persists
# ---------------------------------------------------------------------------


def test_all_children_done_with_evidence_persists_result(kanban_home):
    with kbc.connect() as conn:
        parent, _kids = _make_parent_with_done_children(conn)
        assert kb.complete_task(conn, parent, result="evidence")
        assert kb.get_task(conn, parent).status == "done"
        assert kb.get_task(conn, parent).result == "evidence"


# ---------------------------------------------------------------------------
# F: CLI integration on a scratch kanban.db
# ---------------------------------------------------------------------------


def _run_hermes(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["HERMES_HOME"] = str(home)
    env["HERMES_KANBAN_HOME"] = str(home)
    for name in (
        "HERMES_KANBAN_BOARD",
        "HERMES_KANBAN_DB",
        "HERMES_KANBAN_WORKSPACES_ROOT",
        "HERMES_DELEGATED_CHILD_CONTEXT",
    ):
        env.pop(name, None)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [sys.executable, "-m", "hermes_cli.main", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def test_cli_complete_open_child_nonzero_then_override_zero(kanban_home):
    with kbc.connect() as conn:
        parent, child = _make_parent_with_todo_child(conn)

    refused = _run_hermes(kanban_home, "kanban", "complete", parent)
    assert refused.returncode != 0
    assert child in refused.stderr
    assert "(todo)" in refused.stderr
    assert "status unchanged" in refused.stderr

    overridden = _run_hermes(
        kanban_home, "kanban", "complete", parent,
        "--metadata", '{"allow_open_children":"reason"}',
    )
    assert overridden.returncode == 0, overridden.stderr


# ---------------------------------------------------------------------------
# G: non-terminal child WITH evidence -> never an offending child
# ---------------------------------------------------------------------------


def test_child_with_result_evidence_does_not_block_parent_completion(kanban_home):
    """A still-running child whose ``tasks.result`` carries evidence is not
    offending: the parent closes empty-handed with no override needed."""
    with kbc.connect() as conn:
        parent, child = _make_parent_with_running_child(conn)
        conn.execute(
            "UPDATE tasks SET result = ? WHERE id = ?",
            ("child recorded evidence on its result", child),
        )
        conn.commit()
        assert kb.complete_task(conn, parent)
        assert kb.get_task(conn, parent).status == "done"
        # Child stays in-flight: evidence on it gates nothing.
        assert kb.get_task(conn, child).status == "running"


def test_child_with_run_summary_evidence_does_not_block_parent_completion(kanban_home):
    """Same, but the child's evidence is a non-empty summary on its latest
    ``task_runs`` row (the worker handoff path) while ``tasks.result`` stays
    empty. Insert mirrors the direct task_runs inserts used in tests/hermes_cli
    and tests/plugins."""
    with kbc.connect() as conn:
        parent, child = _make_parent_with_running_child(conn)
        started = int(time.time())
        conn.execute(
            "INSERT INTO task_runs "
            "(task_id, status, outcome, summary, started_at, ended_at) "
            "VALUES (?, 'done', 'completed', ?, ?, ?)",
            (child, "child handed off evidence via run summary",
             started, started + 60),
        )
        conn.commit()
        assert kb.complete_task(conn, parent)
        assert kb.get_task(conn, parent).status == "done"
        assert kb.get_task(conn, child).status == "running"


def test_child_with_evidence_in_older_run_does_not_block(kanban_home):
    """Evidence survives a later empty run: the child was claimed, its first
    run ended with a substantive summary (the ``block_task`` handoff path),
    then it was re-claimed and the NEWER run's summary is NULL while
    ``tasks.result`` stays NULL. Reading only the LATEST run's summary would
    judge the child evidence-less and refuse the empty-handed parent; the
    gate must count evidence from ANY run — the newest substantive run
    summary. Old behavior this pins out: ``ORDER BY r.id DESC LIMIT 1``
    without the substantive filter raises ``OpenChildrenError``."""
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="parent task")
        child = kb.create_task(conn, title="child task", parents=[parent])
        conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (child,))
        started = int(time.time())
        # Run #1: ends blocked with a substantive summary (evidence).
        conn.execute(
            "INSERT INTO task_runs "
            "(task_id, status, outcome, summary, started_at, ended_at) "
            "VALUES (?, 'blocked', 'blocked', ?, ?, ?)",
            (child, "blocked: waiting on X", started, started + 60),
        )
        # Run #2: re-claim; newer id, summary NULL, still running.
        conn.execute(
            "INSERT INTO task_runs (task_id, status, summary, started_at) "
            "VALUES (?, 'running', NULL, ?)",
            (child, started + 120),
        )
        conn.commit()
        assert kb.get_task(conn, child).result is None
        # Must COMPLETE (a raise here is the old latest-run-only defect).
        assert kb.complete_task(conn, parent)
        assert kb.get_task(conn, parent).status == "done"
        # Child stays non-terminal: its older-run evidence gates nothing.
        assert kb.get_task(conn, child).status == "ready"


def test_child_with_form_feed_newest_run_summary_does_not_block(kanban_home):
    """Regression (form feed): the child's OLDER run ended with a genuinely
    substantive summary while the NEWER run's summary is ``"\\x0c"`` —
    whitespace to Python's ``str.strip`` but not to the old SQL ``TRIM``
    prefilter (space/tab/LF/CR only), which selected that newest row, judged
    it empty in Python, and never saw the older run's real evidence — the
    gate wrongly refused. A substantive summary on ANY run counts, so the
    empty-handed parent must complete."""
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="parent task")
        child = kb.create_task(conn, title="child task", parents=[parent])
        conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (child,))
        started = int(time.time())
        # Run #1: ends with a substantive summary (evidence).
        conn.execute(
            "INSERT INTO task_runs "
            "(task_id, status, outcome, summary, started_at, ended_at) "
            "VALUES (?, 'done', 'completed', ?, ?, ?)",
            (child, "child handed off evidence via run summary",
             started, started + 60),
        )
        # Run #2: newer id, summary "\x0c" (form feed) — Python whitespace,
        # but NOT in the old SQL TRIM character set.
        conn.execute(
            "INSERT INTO task_runs "
            "(task_id, status, outcome, summary, started_at, ended_at) "
            "VALUES (?, 'done', 'completed', ?, ?, ?)",
            (child, "\x0c", started + 120, started + 180),
        )
        conn.commit()
        # Must COMPLETE (a raise here is the newest-row-pick defect).
        assert kb.complete_task(conn, parent)
        assert kb.get_task(conn, parent).status == "done"
        assert kb.get_task(conn, child).status == "ready"


# ---------------------------------------------------------------------------
# H: whitespace-only evidence is NOT evidence (SQL TRIM strips spaces only)
# ---------------------------------------------------------------------------


def test_whitespace_only_child_evidence_still_blocks(kanban_home):
    """Regression: a running child whose ``tasks.result`` is ``"\\n\\t "`` and
    whose latest ``task_runs.summary`` is ``"\\t\\n"`` carries no evidence —
    SQL ``TRIM`` used to read those as substantive, a fail-open asymmetry
    with the parent-side ``str.strip`` check. Gate must refuse and name the
    child with no state change."""
    with kbc.connect() as conn:
        parent, child = _make_parent_with_running_child(conn)
        started = int(time.time())
        conn.execute(
            "UPDATE tasks SET result = ? WHERE id = ?", ("\n\t ", child),
        )
        conn.execute(
            "INSERT INTO task_runs "
            "(task_id, status, outcome, summary, started_at, ended_at) "
            "VALUES (?, 'done', 'completed', ?, ?, ?)",
            (child, "\t\n", started, started + 60),
        )
        conn.commit()
        with pytest.raises(kb.OpenChildrenError) as exc_info:
            kb.complete_task(conn, parent)
        assert child in str(exc_info.value)
        # Refused before any write txn: nothing changed.
        assert kb.get_task(conn, parent).status == "ready"
        assert kb.get_task(conn, child).status == "running"


# ---------------------------------------------------------------------------
# I: kanban_complete tool maps the refusal to a recoverable tool_error
# ---------------------------------------------------------------------------


def test_tool_complete_open_child_returns_tool_error(kanban_home, monkeypatch):
    """The ``kanban_complete`` tool must map ``OpenChildrenError`` to a
    recoverable ``tool_error`` payload (structured JSON naming the child),
    not raise, not return ``ok`` — and the refusal mutates nothing.

    ``_handle_complete`` itself demands a non-empty summary-or-result
    (tools/kanban_tools.py ``_check(summary or result, ...)``), so a
    whitespace-only summary is the only call shape that reaches the kernel
    gate from the tool; the kernel's gate treats it as substantively empty
    and must still refuse. Worker env mirrors the ``worker_env`` fixture in
    tests/tools/test_kanban_tools.py."""
    from tools import kanban_tools as kt

    with kbc.connect() as conn:
        parent, child = _make_parent_with_todo_child(conn)

    for name in (
        "HERMES_SESSION_ID",
        "HERMES_KANBAN_RUN_ID",
        "HERMES_KANBAN_BOARD",
        "HERMES_KANBAN_DB",
        "HERMES_KANBAN_HOME",
        "HERMES_DELEGATED_CHILD_CONTEXT",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HERMES_KANBAN_TASK", parent)

    out = kt._handle_complete({"summary": " ", "result": ""})
    d = json.loads(out)
    assert "error" in d, out
    assert "ok" not in d, out
    msg = d["error"]
    # The dedicated mapping, not the decorator's generic exception fallback
    # (which would read "kanban_complete: ...").
    assert "kanban_complete blocked" in msg
    assert f"{child} (todo)" in msg
    assert parent in msg

    # Refusal mutated nothing: parent is still open, child still todo.
    with kbc.connect() as conn:
        assert kb.get_task(conn, parent).status == "ready"
        assert kb.get_task(conn, child).status == "todo"
