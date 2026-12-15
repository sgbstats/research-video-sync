import json
from pathlib import Path

import pytest

from rg2019.cli import parse_args
from rg2019.run_history import RunHistory, RunHistoryError


def test_restart_selects_latest_non_cancelled_run(tmp_path):
    history = RunHistory(tmp_path / "logs")
    completed = history.create({}, {})
    history.update(completed, "completed")
    cancelled = history.create({}, {})
    history.update(cancelled, "cancelled")
    latest = history.create({}, {})

    assert history.select()["run_id"] == latest["run_id"]
    assert history.select(cancelled["run_id"])["run_id"] == cancelled["run_id"]


def test_restart_preserves_configured_camera_order(tmp_path):
    history = RunHistory(tmp_path / "logs")
    cameras = {"mom": ["_mom"], "child": ["_child"], "side": ["_side"]}
    record = history.create({"pattern": cameras}, {})
    history.update(record, "completed")

    assert list(history.select(record["run_id"])["config"]["pattern"]) == list(cameras)


def test_restart_requires_run_id_when_only_saved_runs_are_cancelled(tmp_path):
    history = RunHistory(tmp_path / "logs")
    cancelled = history.create({}, {})
    history.update(cancelled, "cancelled")

    with pytest.raises(RunHistoryError, match="Only cancelled workflows"):
        history.select()


def test_restart_rejects_malformed_run_record(tmp_path):
    history = RunHistory(tmp_path / "logs")
    record = history.create({}, {})
    record_path = history.path(record["run_id"])
    data = json.loads(record_path.read_text(encoding="utf-8"))
    data["status"] = []
    record_path.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(RunHistoryError, match="is invalid"):
        history.select(record["run_id"])


def test_restart_argument_accepts_run_id_without_breaking_directory_form():
    run_id = "a" * 32

    selected = parse_args(["--restart", run_id])
    assert selected.restart and selected.restart_run_id == run_id

    bare = parse_args(["--restart"])
    assert bare.restart and bare.restart_run_id is None

    legacy = parse_args(["--restart", "followup-root"])
    assert legacy.restart and legacy.restart_run_id is None
    assert legacy.directory == Path("followup-root")
