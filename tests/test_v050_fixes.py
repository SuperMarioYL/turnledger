"""v0.5.0 tests — resume closes all pending suspensions, InMemory snapshot parity,
validated cursor copies, single demo stdin listener, sqlite contrast turn
isolation, clean history schema errors, and truthful release artifacts.

Regression tests for six defects reproduced on the shipped v0.4.0 source:

1. ``Ledger.resume`` marked only the newest pending suspension resumed, leaving
   older pending suspends resumable: a second ``resume()`` replayed a stale
   cursor and ``is_resumable()`` stayed True after the resume.
2. ``InMemoryStore`` stored and returned live ``LedgerEntry`` objects, so
   history snapshots mutated retroactively and caller edits rewrote stored
   state, diverging from ``SQLiteStore``'s round-trip semantics.
3. ``TurnCursor.with_step`` / ``with_sub_step`` used ``model_copy(update=...)``,
   which skips pydantic validation, so negative indices bypassed the declared
   ``ge=0`` constraint and could be persisted through ``suspend()``.
4. Each ``_run_mode`` started its own ``_KeyboardBargeIn`` whose thread stayed
   blocked in ``readline()``, swallowing the restart mode's barge-in.
5. The contrast restart run shared ``turn-demo`` and the durable SQLite db with
   the resume-continue run, leaving a false pending suspension and accumulated
   rows across invocations.
6. ``SQLiteStore.read_entries`` indexed fixed column names on a ``SELECT *`` row,
   so a foreign ``ledger_entries`` schema raised a raw ``IndexError`` instead of
   the documented clean exit-2 read error.
"""

from __future__ import annotations

import json
import os
import pty
import re
import select
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from turnledger import (
    InMemoryLedger,
    SQLiteLedger,
    SQLiteStore,
    TurnCursor,
)
from turnledger.cli import app

REPO_ROOT = Path(__file__).resolve().parents[1]
runner = CliRunner()
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    return _ANSI.sub("", text).replace("\r\n", "\n").replace("\r", "")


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


# -------------------------------------------- demo stdin listener lifecycle

_SHORT_UTTERANCE = "alpha beta gamma delta epsilon zeta eta theta iota kappa"


def _run_demo_pty(
    tmp_path: Path,
    args: list[str],
    interactions: list[tuple[str, bytes]],
    timeout: float = 20.0,
) -> tuple[int, str]:
    """Run the demo CLI in a pty, writing each payload once its marker shows."""
    master, slave = pty.openpty()
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT))
    proc = subprocess.Popen(
        [sys.executable, "-c", "from turnledger.cli import app; app()", *args],
        cwd=str(tmp_path),
        env=env,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        close_fds=True,
    )
    os.close(slave)
    buf = b""
    pending = list(interactions)
    deadline = time.time() + timeout
    try:
        while time.time() < deadline:
            ready, _, _ = select.select([master], [], [], 0.01)
            if ready:
                try:
                    chunk = os.read(master, 4096)
                except OSError:
                    chunk = b""
                if not chunk:
                    break
                buf += chunk
                text = _plain(buf.decode("utf-8", errors="replace"))
                while pending and pending[0][0] in text:
                    _marker, payload = pending.pop(0)
                    os.write(master, payload)
            if proc.poll() is not None:
                while select.select([master], [], [], 0)[0]:
                    try:
                        chunk = os.read(master, 4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    buf += chunk
                break
        proc.wait(timeout=5)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        os.close(master)
    return proc.returncode, _plain(buf.decode("utf-8", errors="replace"))


def _audit_entry_counts(output: str) -> list[int]:
    return [int(n) for n in re.findall(r"\[ledger\] turn=\S+ entries=(\d+)", _plain(output))]


class TestDemoStdinListenerLifecycle:
    def test_contrast_barge_in_reaches_restart_mode(self, tmp_path) -> None:
        code, out = _run_demo_pty(
            tmp_path,
            ["demo", "-d", "0.02", "--utterance", _SHORT_UTTERANCE],
            [
                ("TurnLedger (resume-continue)", b"\nhello\n"),
                ("Restart comparison (drop-and-restart)", b"\nworld\n"),
            ],
        )
        assert code == 0, out
        assert "agent yielded the floor" in out
        assert "user barge-in: hello" in out
        assert "user barge-in: world" in out
        assert "restart (drop-and-restart comparison)" in out
        assert "default" not in out.lower()
        assert "Traceback" not in out

    def test_contrast_input_only_in_restart_mode(self, tmp_path) -> None:
        code, out = _run_demo_pty(
            tmp_path,
            ["demo", "-d", "0.02", "--utterance", _SHORT_UTTERANCE],
            [("Restart comparison (drop-and-restart)", b"\nworld\n")],
        )
        assert code == 0, out
        assert "resume from token" not in out
        assert "user barge-in: world" in out
        assert "restart (drop-and-restart comparison)" in out

    def test_demo_owns_one_keyboard_listener(self, tmp_path, monkeypatch) -> None:
        monkeypatch.chdir(tmp_path)
        import turnledger.cli as cli_mod

        created: list[object] = []
        original = cli_mod._KeyboardBargeIn

        class Counting(original):  # type: ignore[misc, valid-type]
            def __init__(self) -> None:
                created.append(self)
                super().__init__()

        monkeypatch.setattr(cli_mod, "_KeyboardBargeIn", Counting)
        result = runner.invoke(app, ["demo", "-d", "0.001"], input="\nhello\n")
        assert result.exit_code == 0, result.output
        assert len(created) == 1
        deadline = time.time() + 2
        while time.time() < deadline and any(
            t.name == "turnledger-stdin-reader" for t in threading.enumerate()
        ):
            time.sleep(0.01)
        assert all(
            t.name != "turnledger-stdin-reader" for t in threading.enumerate()
        )

    def test_piped_contrast_barge_in_exits_clean(self, tmp_path, monkeypatch) -> None:
        monkeypatch.chdir(tmp_path)
        result = runner.invoke(app, ["demo", "-d", "0.001"], input="\nhello\n")
        assert result.exit_code == 0, result.output
        out = _plain(result.output)
        assert "agent yielded the floor" in out
        assert "user barge-in: hello" in out
        assert "resume from token" in out
        assert "Traceback" not in out


# ------------------------------------ demo sqlite contrast turn isolation


class TestDemoSqliteTurnIsolation:
    def test_sqlite_contrast_counts_match_memory(self, tmp_path, monkeypatch) -> None:
        monkeypatch.chdir(tmp_path)
        sqlite_res = runner.invoke(
            app, ["demo", "-d", "0.001", "--store", "sqlite"], input="\nhello\n"
        )
        assert sqlite_res.exit_code == 0, sqlite_res.output
        sqlite_counts = _audit_entry_counts(sqlite_res.output)
        assert sqlite_counts == [2, 0]

        mem_dir = tmp_path / "mem"
        mem_dir.mkdir()
        monkeypatch.chdir(mem_dir)
        mem_res = runner.invoke(
            app, ["demo", "-d", "0.001", "--store", "memory"], input="\nhello\n"
        )
        assert mem_res.exit_code == 0, mem_res.output
        assert _audit_entry_counts(mem_res.output) == sqlite_counts
        assert not (mem_dir / "turnledger.db").exists()

    def test_sqlite_demo_twice_keeps_last_run_and_other_turns(
        self, tmp_path, monkeypatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        db = tmp_path / "turnledger.db"
        ledger = SQLiteLedger(str(db))
        ledger.suspend("keep-me", cursor=TurnCursor(token_index=1))
        ledger.resume("keep-me")

        for _ in range(2):
            res = runner.invoke(
                app, ["demo", "-d", "0.001", "--store", "sqlite"], input="\nhello\n"
            )
            assert res.exit_code == 0, res.output

        entries = SQLiteStore.read_entries(str(db), "turn-demo")
        assert [e.phase for e in entries] == ["yielding", "resuming"]
        assert all(e.resumed_at is not None for e in entries)
        assert SQLiteLedger(str(db)).is_resumable("turn-demo") is False
        kept = SQLiteStore.read_entries(str(db), "keep-me")
        assert [e.phase for e in kept] == ["yielding", "resuming"]

    def test_restart_only_barge_in_leaves_no_durable_rows(self, tmp_path) -> None:
        code, out = _run_demo_pty(
            tmp_path,
            [
                "demo",
                "-d",
                "0.02",
                "--store",
                "sqlite",
                "--utterance",
                _SHORT_UTTERANCE,
            ],
            [("Restart comparison (drop-and-restart)", b"\nworld\n")],
        )
        assert code == 0, out
        assert "user barge-in: world" in out
        assert "restart (drop-and-restart comparison)" in out
        db = tmp_path / "turnledger.db"
        assert SQLiteStore.read_entries(str(db), "turn-demo") == []
        assert SQLiteLedger(str(db)).is_resumable("turn-demo") is False

    def test_restart_mode_barge_in_stays_out_of_durable_turn(self, tmp_path) -> None:
        code, out = _run_demo_pty(
            tmp_path,
            [
                "demo",
                "-d",
                "0.02",
                "--store",
                "sqlite",
                "--utterance",
                _SHORT_UTTERANCE,
            ],
            [
                ("TurnLedger (resume-continue)", b"\nhello\n"),
                ("Restart comparison (drop-and-restart)", b"\nworld\n"),
            ],
        )
        assert code == 0, out
        assert "user barge-in: world" in out
        db = tmp_path / "turnledger.db"
        entries = SQLiteStore.read_entries(str(db), "turn-demo")
        assert [e.phase for e in entries] == ["yielding", "resuming"]
        assert all(e.resumed_at is not None for e in entries)
        assert SQLiteLedger(str(db)).is_resumable("turn-demo") is False


# ------------------------------------------- history schema-mismatch error


class TestHistorySchemaMismatch:
    @pytest.mark.parametrize(
        "ddl, insert_sql",
        [
            (
                "CREATE TABLE ledger_entries ("
                "turn_id TEXT NOT NULL, seq INTEGER NOT NULL, phase TEXT NOT NULL)",
                "INSERT INTO ledger_entries VALUES ('t1', 1, 'yielding')",
            ),
            (
                "CREATE TABLE ledger_entries ("
                "turn_id TEXT NOT NULL, seq INTEGER NOT NULL)",
                "INSERT INTO ledger_entries VALUES ('t1', 1)",
            ),
        ],
    )
    def test_history_schema_mismatch_is_clean_error(
        self, tmp_path, ddl: str, insert_sql: str
    ) -> None:
        db = tmp_path / "foreign.db"
        conn = sqlite3.connect(str(db))
        conn.execute(ddl)
        conn.execute(insert_sql)
        conn.commit()
        conn.close()

        before = sqlite3.connect(str(db)).execute(
            "SELECT * FROM ledger_entries ORDER BY turn_id, seq"
        ).fetchall()

        result = runner.invoke(app, ["history", "t1", "--db", str(db)])
        assert result.exit_code == 2, result.output
        combined = result.output + getattr(result, "stderr", "")
        assert "error" in combined.lower()
        assert "cannot read ledger database" in combined
        assert "Traceback" not in combined

        conn = sqlite3.connect(str(db))
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            )
        ]
        rows = conn.execute(
            "SELECT * FROM ledger_entries ORDER BY turn_id, seq"
        ).fetchall()
        conn.close()
        assert tables == ["ledger_entries"]
        assert rows == before

    def test_valid_db_still_renders_and_json(self, tmp_path) -> None:
        db = tmp_path / "ledger.db"
        ledger = SQLiteLedger(str(db))
        ledger.suspend("t1", cursor=TurnCursor(token_index=4))
        ledger.resume("t1")

        text = runner.invoke(app, ["history", "t1", "--db", str(db)])
        assert text.exit_code == 0, text.output
        assert "yielding" in text.output
        assert "resuming" in text.output

        as_json = runner.invoke(app, ["history", "t1", "--db", str(db), "--json"])
        assert as_json.exit_code == 0, as_json.output
        assert [e["phase"] for e in json.loads(as_json.output)] == [
            "yielding",
            "resuming",
        ]


# ---------------------------------------------- truthful release artifacts


class TestReleaseArtifactTruthfulness:
    def test_demo_results_version_and_command_reproduce(self) -> None:
        import turnledger

        record = json.loads(
            (REPO_ROOT / "docs" / "demo-results.json").read_text(encoding="utf-8")
        )
        assert record["version"] == turnledger.__version__
        step = record["steps"][0]
        assert step["command"] == "python examples/presentation_demo.py"

        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(
            filter(None, [str(REPO_ROOT), env.get("PYTHONPATH")])
        )
        run = subprocess.run(
            [sys.executable, "examples/presentation_demo.py"],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert run.returncode == 0, run.stderr
        assert run.stdout == step["output"]

    @pytest.mark.parametrize(
        ("readme", "heading"),
        [
            ("README.md", "## 运行记录"),
            ("README.en.md", "## Recorded demo"),
        ],
    )
    def test_readme_recorded_demo_label_matches_release_version(
        self, readme: str, heading: str
    ) -> None:
        import turnledger

        text = (REPO_ROOT / readme).read_text(encoding="utf-8")
        section = text.split(heading, 1)[1].split("\n## ", 1)[0]
        assert f"v{turnledger.__version__}" in section
