"""The kanban_complete metadata schema must stay open (free-form dict).

A bare ``{"type": "object"}`` metadata schema is closed by strict-schema
providers: every key the worker does not declare in ``properties`` is stripped,
so a completion with ``metadata={"report": "ready", "branch": ...}`` reaches the
tool as ``{}`` and the structured handoff is lost (reviewer cannot close the
card — the metadata-guard rejects the empty handoff).

Two layers of regression:

* schema — ``kanban_complete.metadata`` advertises ``additionalProperties: True``
  (same contract as ``kanban_request_review.metadata``);
* end-to-end — a completion with nested metadata (nested dicts and lists) keeps
  every key when read back from ``task_runs`` through the tool handler the model
  actually calls (``tools.kanban_tools._handle_complete``).
"""

from __future__ import annotations

import json

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from tools import kanban_tools_schemas as kts

NESTED_HANDOFF = {
    "report": "ready",
    "branch": "card-t_da72fefd-complete-metadata-schema",
    "nested": {
        "diff_summary": "additionalProperties: true in complete.metadata",
        "verification": {
            "command": "pytest tests/hermes_cli",
            "counts": {"passed": 8, "assertions": 0},
        },
    },
    "changed_files": ["tools/kanban_tools_schemas.py"],
}


def test_complete_metadata_schema_is_open():
    """kanban_complete.metadata must be a free-form object (additionalProperties: true)."""
    metadata = kts.KANBAN_COMPLETE_SCHEMA["parameters"]["properties"]["metadata"]
    assert metadata["type"] == "object"
    assert metadata["additionalProperties"] is True

    # The two handoff-carrying schemas must agree on the open-object contract.
    review_metadata = kts.KANBAN_REQUEST_REVIEW_SCHEMA["parameters"]["properties"]["metadata"]
    assert review_metadata["additionalProperties"] is True


@pytest.fixture
def board(tmp_path, monkeypatch):
    """Isolated board: its own kanban.db, no production paths touched."""
    home = tmp_path / "kanban-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(home / "kanban.db"))
    monkeypatch.setenv("HERMES_SESSION_ID", "local-test-session")
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)
    conn = kbc.connect(home / "kanban.db")
    try:
        yield _Board(conn, monkeypatch)
    finally:
        conn.close()


class _Board:
    def __init__(self, conn, monkeypatch):
        self.conn = conn
        self.mp = monkeypatch

    def claimed_task(self, title: str) -> tuple[str, int]:
        tid = kb.create_task(self.conn, title=title, body="handoff", assignee="developer",
                             workspace_kind="scratch")
        kb.claim_task(self.conn, tid, claimer="dispatcher-claim")
        return tid, kb.get_task(self.conn, tid).current_run_id

    def complete(self, tid: str, run_id: int | None, **kwargs) -> dict:
        """Call the tool handler the model actually calls; returns the payload."""
        from tools import kanban_tools as kt

        self.mp.setenv("HERMES_KANBAN_TASK", tid)
        if run_id is None:
            self.mp.delenv("HERMES_KANBAN_RUN_ID", raising=False)
        else:
            self.mp.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
        try:
            return json.loads(kt._handle_complete(kwargs))
        finally:
            self.mp.delenv("HERMES_KANBAN_TASK", raising=False)
            self.mp.delenv("HERMES_KANBAN_RUN_ID", raising=False)


def test_complete_preserves_nested_metadata_through_the_tool_path(board):
    """Nested metadata keys survive the kanban_complete tool path end-to-end."""
    tid, run_id = board.claimed_task("nested metadata complete")

    resp = board.complete(tid, run_id, summary="handoff: nested metadata",
                          metadata=json.loads(json.dumps(NESTED_HANDOFF)))

    assert resp["ok"] is True
    closing = kb.latest_run(board.conn, tid)
    assert isinstance(closing.metadata, dict)

    # The handoff values (including nested dicts) are intact on the closing run,
    # modulo the worker_session_id the tool stamps on every completion.
    for key, value in NESTED_HANDOFF.items():
        assert closing.metadata[key] == value, key
    assert "worker_session_id" in closing.metadata
