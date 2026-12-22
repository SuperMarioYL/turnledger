"""v0.5.0 tests — resume closes all pending suspensions, InMemory snapshot parity,
validated cursor copies.

Regression tests for three defects reproduced on the shipped v0.4.0 source:

1. ``Ledger.resume`` marked only the newest pending suspension resumed, leaving
   older pending suspends resumable: a second ``resume()`` replayed a stale
   cursor and ``is_resumable()`` stayed True after the resume.
2. ``InMemoryStore`` stored and returned live ``LedgerEntry`` objects, so
   history snapshots mutated retroactively and caller edits rewrote stored
   state, diverging from ``SQLiteStore``'s round-trip semantics.
3. ``TurnCursor.with_step`` / ``with_sub_step`` used ``model_copy(update=...)``,
   which skips pydantic validation, so negative indices bypassed the declared
   ``ge=0`` constraint and could be persisted through ``suspend()``.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from turnledger import InMemoryLedger, SQLiteLedger, TurnCursor


@pytest.fixture(params=["memory", "sqlite"])
def ledger(request, tmp_path):
    if request.param == "memory":
        return InMemoryLedger()
    return SQLiteLedger(str(tmp_path / "ledger.db"))


# ------------------------------------- resume closes every pending suspension


class TestResumeClosesAllPendingSuspends:
    def test_resume_closes_all_pending_suspends(self, ledger) -> None:
        ledger.suspend("t", cursor=TurnCursor(token_index=5))
        ledger.suspend("t", cursor=TurnCursor(token_index=9))

        resumed = ledger.resume("t")
        assert resumed is not None
        assert resumed.cursor.token_index == 9
        assert ledger.is_resumable("t") is False
        assert ledger.resume("t") is None

        history = ledger.history("t")
        assert [e.seq for e in history] == [1, 2, 3]
        assert [e.phase for e in history] == ["yielding", "yielding", "resuming"]
        # Both earlier suspensions were closed by the first resume.
        assert history[0].resumed_at is not None
        assert history[1].resumed_at is not None
        assert history[0].resumed_at == resumed.resumed_at
        assert history[1].resumed_at == resumed.resumed_at
        assert history[2].phase == "resuming"
        assert history[2].cursor.token_index == 9

    def test_single_suspend_control(self, ledger) -> None:
        ledger.suspend("t", cursor=TurnCursor(token_index=5))
        resumed = ledger.resume("t")
        assert resumed is not None
        assert resumed.cursor.token_index == 5
        assert ledger.is_resumable("t") is False
        assert ledger.resume("t") is None

    @pytest.mark.parametrize("phase", ["speaking", "tool_call"])
    def test_provenance_phase_suspends_still_resume(self, ledger, phase) -> None:
        ledger.suspend("t", cursor=TurnCursor(token_index=4), phase=phase)
        ledger.suspend("t", cursor=TurnCursor(token_index=7), phase=phase)
        resumed = ledger.resume("t")
        assert resumed is not None
        assert resumed.cursor.token_index == 7
        assert ledger.is_resumable("t") is False
        assert all(e.resumed_at is not None for e in ledger.history("t")[:2])


# --------------------------------------------- InMemory snapshot parity


class TestInMemorySnapshotSemantics:
    def test_history_snapshot_is_not_mutated_by_later_resume(self, ledger) -> None:
        ledger.suspend(
            "t1",
            cursor=TurnCursor(token_index=3),
            payload={"remaining": "CD"},
        )
        suspended = ledger.latest("t1")
        snapshot = ledger.history("t1")
        assert suspended is not None

        ledger.resume("t1")

        assert snapshot[0].resumed_at is None
        assert suspended.resumed_at is None
        assert ledger.history("t1")[0].resumed_at is not None

    def test_mutating_returned_entry_does_not_change_stored_state(self, ledger) -> None:
        ledger.suspend(
            "t2",
            cursor=TurnCursor(token_index=3),
            payload={"remaining": "CD"},
        )
        entry = ledger.latest("t2")
        assert entry is not None
        entry.payload["remaining"] = "XX"
        entry.cursor = entry.cursor.advance_token()

        resumed = ledger.resume("t2")
        assert resumed is not None
        assert resumed.cursor.token_index == 3
        assert resumed.payload == {"remaining": "CD"}


# --------------------------------------------- validated cursor copies


class TestCursorCopyValidation:
    def test_with_step_rejects_negative_index(self) -> None:
        with pytest.raises(ValidationError):
            TurnCursor().with_step(-1, "x")

    def test_with_sub_step_rejects_non_string(self) -> None:
        with pytest.raises(ValidationError):
            TurnCursor().with_sub_step(None)  # type: ignore[arg-type]

    def test_direct_negative_index_still_rejected(self) -> None:
        with pytest.raises(ValidationError):
            TurnCursor(step_index=-1)

    def test_invalid_cursor_cannot_be_persisted(self, ledger) -> None:
        with pytest.raises(ValidationError):
            ledger.suspend("t", cursor=TurnCursor().with_step(-1, "x"))
        assert ledger.history("t") == []

    def test_valid_with_step_persists_and_resumes(self, ledger) -> None:
        ledger.suspend("t", cursor=TurnCursor().with_step(2, "tool_call:args"))
        resumed = ledger.resume("t")
        assert resumed is not None
        assert resumed.cursor.step_index == 2
        assert resumed.cursor.sub_step == "tool_call:args"
        assert ledger.history("t")[0].cursor.step_index == 2
