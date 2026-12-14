import json
import shutil

import numpy as np
import pytest

from helpers import make_video, recording, wall_signal
from rg2019 import cli, config, media, pipeline
from rg2019.discovery import discover_jobs
from rg2019.matching import split_by_audio
from rg2019.pipeline import Pipeline


@pytest.mark.parametrize("value", ["false", 0, None])
def test_folder_scope_requires_boolean(tmp_path, value):
    with pytest.raises(config.ConfigError, match="match_within_folder"):
        config.from_dict({"followup_root": str(tmp_path), "match_within_folder": value})


def test_folder_scope_cli_override():
    args = cli.parse_args(["--no-match-within-folder"])
    assert cli.config_overrides(args)["match_within_folder"] is False


def test_setup_saves_matching_scope(tmp_path):
    assert cli.main(["--setup", str(tmp_path), "--no-match-within-folder"]) == 0
    assert json.loads((tmp_path / "config.json").read_text())["match_within_folder"] is False


def test_manual_offset_does_not_apply_to_multiple_tasks(cfg):
    for task in ("task1", "task2"):
        folder = cfg.inbox_dir / "ID100392" / task
        folder.mkdir(parents=True)
        for role in ("mom", "child"):
            (folder / f"ID100392_{role}.mp4").touch()
    result = Pipeline(cfg, only=["ID100392"], manual_offset=5).run()
    assert len(result.failed) == 2
    assert all("single recording set" in outcome.message for outcome in result.outcomes)
    assert not list(cfg.raw_dir.rglob("*.mp4"))


def test_cross_folder_matching_is_explicitly_configurable(cfg, video_cache):
    cfg.match_within_folder = False
    sources = video_cache(0, 5)
    for role in ("mom", "child"):
        folder = cfg.inbox_dir / role
        folder.mkdir()
        shutil.copy2(sources / f"{role}.mp4", folder / f"ID100392_{role}.mp4")
    assert discover_jobs(cfg, cfg.inbox_dir)["ID100392"].problem is None
    assert Pipeline(cfg).run().newly_completed == ["ID100392"]
    assert (cfg.synced_dir / "ID100392_mom_synced.mp4").is_file()
    assert Pipeline(cfg).run().skipped_completed == ["ID100392"]


@pytest.mark.parametrize("ambiguous", [False, True])
def test_audio_fallback_requires_unique_matches(cfg, monkeypatch, ambiguous):
    cfg.sync.window_seconds = 2
    cfg.sync.max_lag_seconds = 6
    cfg.sync.fine_search_seconds = 0.5
    cfg.sync.min_overlap_seconds = 3
    folder = cfg.inbox_dir / "ID100392"
    folder.mkdir()
    signals = {}
    for task, seed in (("task1", 11), ("task2", 11 if ambiguous else 91)):
        wall = wall_signal(30, 8000, seed=seed)
        for role, start in (("mom", 0), ("child", 2)):
            path = folder / f"ID100392_{task}_{role}.mp4"
            path.write_bytes(b"fixture")
            signals[path] = recording(wall, 8000, start, 20)
    monkeypatch.setattr(media, "probe", lambda *args: media.MediaInfo(
        20, 7, "mp4", 0, video_codec="h264", audio_codec="aac"))

    def extract(cfg, source, destination, rate):
        np.asarray(signals[source] * 20000, dtype="<i2").tofile(destination)
        return np.memmap(destination, dtype="<i2", mode="r")

    monkeypatch.setattr(media, "extract_audio", extract)
    job = discover_jobs(cfg, cfg.inbox_dir)["ID100392"]
    groups, reason = split_by_audio(cfg, job)
    if ambiguous:
        assert groups is None
        assert "no unique one-to-one" in reason
        assert Pipeline(cfg, dry_run=True).run().manual_review == ["ID100392"]
    else:
        assert reason == ""
        assert len(groups) == 2
        for group in groups:
            assert len({path.stem.split("_")[1] for path in group.files}) == 1
        report, eligible, summary = cli.preflight_inventory(cfg)
        assert eligible
        assert "Will sync: 4 source video(s)" in report
        assert len(summary.would_process) == 2
    assert not list(cfg.raw_dir.rglob("*.mp4"))
    assert not cfg.state_dir.exists()


def test_audio_matched_sets_process_and_resume_without_rematching(cfg, monkeypatch):
    cfg.sync.window_seconds = 2
    cfg.sync.max_lag_seconds = 6
    cfg.sync.fine_search_seconds = 0.5
    cfg.sync.min_overlap_seconds = 3
    folder = cfg.inbox_dir / "ID100392"
    folder.mkdir()
    for task, seed in (("task1", 11), ("task2", 91)):
        wall = wall_signal(30, 8000, seed=seed)
        for role, start in (("mom", 0), ("child", 2)):
            make_video(folder / f"ID100392_{task}_{role}.mp4",
                       recording(wall, 8000, start, 20), 8000, 20)
    encode = media.encode

    def interrupt_one_set(cfg, source, *args, **kwargs):
        if source.name == "ID100392_task1_child.mp4":
            raise media.MediaError("interrupted one recording set")
        return encode(cfg, source, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(media, "encode", interrupt_one_set)
        result = Pipeline(cfg).run()
    assert len(result.newly_completed) == 1 and len(result.failed) == 1, result.render()
    states = [json.loads(path.read_text()) for path in cfg.state_dir.rglob("*.json")]
    assert len(states) == 2
    names = {state["outputs"]["files"]["mom"]["name"] for state in states}
    assert len(names) == 2
    assert all((cfg.synced_dir / "ID100392" / name).is_file() for name in names)

    def no_rematching(*args):
        pytest.fail("saved recording assignments must be reused")

    monkeypatch.setattr(pipeline, "split_by_audio", no_rematching)
    resumed = Pipeline(cfg).run()
    assert len(resumed.newly_completed) == 1 and len(resumed.skipped_completed) == 1
    assert len(Pipeline(cfg).run().skipped_completed) == 2
    assert len(Pipeline(cfg, reprocess=["ID100392"]).run().newly_completed) == 2
    archived = list((cfg.synced_dir / "ID100392").glob("_superseded_*/*.mp4"))
    assert len(archived) == 4
