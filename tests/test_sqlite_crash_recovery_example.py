from __future__ import annotations

import json
import subprocess
import sys
from importlib import util
from pathlib import Path

import pytest

pytest.importorskip("onestep_sql.sqlite")

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "example" / "sqlite_crash_recovery" / "demo.py"


def _run_demo() -> dict:
    completed = subprocess.run(
        [sys.executable, str(DEMO)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert completed.returncode == 0, (
        f"demo failed with {completed.returncode}\n"
        f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
    )
    return json.loads(completed.stdout.strip().splitlines()[-1])


def test_sqlite_crash_recovery_example_is_deterministic() -> None:
    first = _run_demo()
    second = _run_demo()
    assert first == second
    assert first["status"] == "ok"
    assert first["after_crash"] == {
        "target_rows": 42,
        "target_max_id": 42,
        "cursor": [41],
        "attempts": 42,
    }
    assert first["replay"] == {"first_replayed_order": 42, "order_42_attempts": 2}
    assert first["final"]["target_rows"] == 100
    assert first["final"]["unique_ids"] == 100
    assert first["final"]["cursor"] == [100]
    assert first["final"]["write_attempts"] == first["final"]["expected_write_attempts"] == 101
    assert first["workdir_removed"] is True


def test_demo_fails_when_crash_is_not_triggered(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = util.spec_from_file_location("sqlite_crash_recovery_demo", DEMO)
    assert spec is not None and spec.loader is not None
    demo = util.module_from_spec(spec)
    spec.loader.exec_module(demo)

    monkeypatch.setattr(demo, "CRASH_AFTER_EVENT_ID", 101)
    assert demo.main([]) == 1
