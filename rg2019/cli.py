#!/usr/bin/env python3
"""RG2019 follow-up video synchronisation pipeline (v2) - command-line entry point.

    research-video-sync --config config.json --dry-run
    research-video-sync --config config.json

Exit codes: 0 = finished, nothing needs a human;  2 = finished, but some participants need
manual review or failed;  3 = configuration / tooling / lock problem (nothing was processed).
"""
from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import threading
from dataclasses import asdict, fields
from functools import partial
from datetime import datetime
from pathlib import Path

from rg2019 import __version__, config as cfgmod, media
from rg2019.discovery import (
    discover_jobs,
    find_sources,
    is_ignored_dir,
    is_junk_file,
    is_transit_file,
    job_participant,
    valid_participant_id,
    video_id,
)
from rg2019.pipeline import Pipeline, Summary
from rg2019.run_history import RUN_ID_PATTERN, RunHistory, RunHistoryError
from rg2019.state import RunLock, StateStore
from rg2019.statuses import S

log = logging.getLogger("rg2019")


def _json_value(text: str, *, key: str):
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(f"invalid JSON: {exc.msg}") from exc
    if key == "pattern" and value is None:
        return value
    if key == "video_extensions":
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            raise argparse.ArgumentTypeError(f"{key} must be a JSON list of strings")
    elif not isinstance(value, dict):
        raise argparse.ArgumentTypeError(f"{key} must be a JSON object")
    return value


def _config_flags(ap: argparse.ArgumentParser) -> None:
    defaults = cfgmod.Config(followup_root=Path("."))
    for cls, instance, prefix in [
        (cfgmod.Config, defaults, ""),
        (cfgmod.SyncParams, defaults.sync, "sync."),
        (cfgmod.EncodeParams, defaults.encode, "encode."),
    ]:
        for field in fields(cls):
            key = prefix + field.name
            value = getattr(instance, field.name)
            flag = "--" + key.replace(".", "-").replace("_", "-")
            dest = "override_" + key.replace(".", "__")
            options = {"dest": dest, "default": argparse.SUPPRESS,
                       "help": f"override config {key} (saved with --setup)"}
            if isinstance(value, bool):
                options["action"] = argparse.BooleanOptionalAction
            elif field.name in {"pattern", "sync", "encode", "video_extensions"} and not prefix:
                options["type"] = partial(_json_value, key=field.name)
                options["metavar"] = "JSON"
            elif field.name == "video_description" and not prefix:
                options["type"] = lambda text: None if text == "null" else text
            else:
                options["type"] = Path if isinstance(value, Path) else type(value)
            aliases = [flag]
            if key == "max_parallel_pairs":
                aliases.append("--workers")
            ap.add_argument(*aliases, **options)


def config_overrides(args: argparse.Namespace) -> dict:
    overrides = {}
    # Whole nested objects are applied before individual nested settings.
    for name, value in sorted(vars(args).items(), key=lambda item: "__" in item[0]):
        if not name.startswith("override_"):
            continue
        keys = name.removeprefix("override_").split("__")
        if len(keys) == 1:
            overrides[keys[0]] = value
        else:
            group = overrides.setdefault(keys[0], {})
            if not isinstance(group, dict):
                raise cfgmod.ConfigError(f"{keys[0]} override must be a JSON object")
            group[keys[1]] = value
    return overrides


def _apply_overrides(data: dict, overrides: dict) -> dict:
    result = dict(data)
    for key, value in overrides.items():
        if key in {"sync", "encode"} and isinstance(value, dict):
            result[key] = {**result.get(key, {}), **value}
        else:
            result[key] = value
    return result


def parse_args(argv=None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="RG2019 INBOX -> RAW -> SYNCED pipeline")
    ap.add_argument("directory", nargs="?", type=Path, metavar="DIRECTORY",
                    help="run in this data directory (default: current directory)")
    ap.add_argument("--config", "--config-path", "--config_path", dest="config", type=Path,
                    help="source config for setup or config to load when running; overrides DIRECTORY (default: DIRECTORY/config.json)")
    ap.add_argument("--setup", type=Path, metavar="FOLLOWUP_ROOT",
                    help="create FOLLOWUP_ROOT/config.json and make its configured folders")
    ap.add_argument("--dry-run", action="store_true",
                    help="show what WOULD happen; moves nothing, writes no state, encodes nothing")
    ap.add_argument("--yolo", action="store_true",
                    help="run without approval and with stability_minutes=0 (other safety checks remain)")
    ap.add_argument("--participant", action="append", metavar="ID",
                    help="only handle this participant (repeatable)")
    ap.add_argument("--restart", nargs="?", const="", default=None, metavar="RUN_ID",
                    help="resume saved checkpoints, retry failed participants even at the retry limit; "
                         "select the latest non-cancelled run by default, or select RUN_ID")
    ap.add_argument("--reprocess", action="append", metavar="ID",
                    help="recompute this participant from RAW; previous outputs are archived, not deleted")
    ap.add_argument("--manual-offset", type=float, metavar="SECONDS",
                    help="with exactly one --participant and two cameras: reviewed offset "
                         "(>0 trims first camera, <0 trims second)")
    ap.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO"])
    _config_flags(ap)
    ap.add_argument("--version", action="version", version=f"pipeline_rg2019 {__version__}")
    args = ap.parse_args(argv)
    if args.setup is not None and args.directory is not None:
        ap.error("DIRECTORY cannot be combined with --setup; use --setup DIRECTORY")
    restart_requested = args.restart is not None
    restart_run_id = args.restart or None
    if restart_run_id and not RUN_ID_PATTERN.fullmatch(restart_run_id):
        if args.directory is None:
            args.directory = Path(restart_run_id)
            restart_run_id = None
        else:
            ap.error("--restart accepts a 32-character run ID")
    args.restart_requested = restart_requested
    args.restart_run_id = restart_run_id
    args.restart = restart_requested
    if args.restart and (args.setup is not None or args.reprocess):
        ap.error("--restart cannot be combined with --setup or --reprocess")
    args.workers = getattr(args, "override_max_parallel_pairs", None)
    args.require_all = getattr(args, "override_require_all", None)
    if args.workers is not None and args.workers < 1:
        ap.error("--workers must be a positive integer")
    return args


def setup_project(followup_root: Path, config_path: Path, overwrite: bool = False,
                  source_config: Path | None = None, require_all: bool | None = None,
                  overrides: dict | None = None) -> Path:
    """Write config settings in the current format and initialize the folder layout."""
    if config_path.exists() and not overwrite:
        raise FileExistsError(f"config already exists: {config_path}; refusing to overwrite it")

    template_path = (Path(__file__).resolve().parent / "config.example.json"
                     if source_config is None else source_config)
    data = json.loads(template_path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise cfgmod.ConfigError(f"Config must be a JSON object ({template_path})")
    data["followup_root"] = str(followup_root.expanduser().resolve())
    if require_all is not None:
        data["require_all"] = require_all
    data = _apply_overrides(data, overrides or {})
    cfg = cfgmod.from_dict(data)
    data["pattern"] = cfg.camera_patterns
    data["require_all"] = cfg.require_all
    data.pop("mom_pattern", None)
    data.pop("child_pattern", None)
    cfg = cfgmod.from_dict(data)

    cfg.followup_root.mkdir(parents=True, exist_ok=True)
    for folder in (cfg.inbox_dir, cfg.raw_dir, cfg.synced_dir, cfg.logs_dir,
                   cfg.log_file_dir, cfg.state_dir):
        folder.mkdir(parents=True, exist_ok=True)

    config_path.parent.mkdir(parents=True, exist_ok=True)
    mode = "w" if overwrite else "x"
    with config_path.open(mode, encoding="utf-8", newline="\n") as stream:
        json.dump(data, stream, indent=2, ensure_ascii=False)
        stream.write("\n")
    return config_path


def confirm_config_overwrite(config_path: Path) -> bool:
    """Confirm replacement of an existing config before setup makes any changes."""
    try:
        response = input(f"{config_path} already exists. Overwrite it and continue setup? Type 'yes': ")
    except (EOFError, OSError):
        return False
    return response.strip().lower() == "yes"


def setup_logging(level: str, log_dir: Path | None, run_id: str | None = None) -> None:
    root = logging.getLogger("rg2019")
    for handler in root.handlers[:]:
        root.removeHandler(handler)
        handler.close()
    root.setLevel(level)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    if sys.stdout is not None:                       # None under pythonw.exe / some schedulers
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        root.addHandler(sh)
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(log_dir / f"pipeline_{datetime.now():%Y-%m-%d}.log", encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
        if run_id is not None:
            run_dir = log_dir / "runs"
            run_dir.mkdir(parents=True, exist_ok=True)
            run_fh = logging.FileHandler(run_dir / f"{run_id}.log", encoding="utf-8")
            run_fh.setFormatter(fmt)
            root.addHandler(run_fh)


def run_record_config(cfg: cfgmod.Config) -> dict:
    config = asdict(cfg)
    config["followup_root"] = str(cfg.followup_root)
    return config


def run_record_options(args: argparse.Namespace) -> dict:
    return {
        "participant": args.participant,
        "manual_offset": args.manual_offset,
        "reprocess": args.reprocess,
        "yolo": args.yolo,
        "log_level": args.log_level,
        "restart": args.restart,
    }


def restore_run_record(cfg: cfgmod.Config, args: argparse.Namespace,
                       record: dict) -> cfgmod.Config:
    try:
        restored = cfgmod.from_dict(record["config"])
    except cfgmod.ConfigError as exc:
        raise RunHistoryError(f"Saved workflow config is invalid: {exc}") from exc
    if restored.followup_root.resolve() != cfg.followup_root.resolve():
        raise RunHistoryError("Saved workflow belongs to a different follow-up directory.")

    options = record["options"]
    participant = options.get("participant")
    reprocess = options.get("reprocess")
    manual_offset = options.get("manual_offset")
    log_level = options.get("log_level")
    if (participant is not None and
            (not isinstance(participant, list) or not all(isinstance(item, str) for item in participant))):
        raise RunHistoryError("Saved workflow participant selection is invalid.")
    if (reprocess is not None and
            (not isinstance(reprocess, list) or not all(isinstance(item, str) for item in reprocess))):
        raise RunHistoryError("Saved workflow reprocess selection is invalid.")
    if manual_offset is not None and type(manual_offset) not in (int, float):
        raise RunHistoryError("Saved workflow manual offset is invalid.")
    if (type(options.get("yolo")) is not bool or type(options.get("restart")) is not bool
            or not isinstance(log_level, str) or log_level not in {"INFO", "DEBUG"}):
        raise RunHistoryError("Saved workflow command options are invalid.")

    args.participant = participant
    args.manual_offset = manual_offset
    args.reprocess = reprocess
    args.yolo = options["yolo"]
    args.log_level = log_level
    args.restart = options["restart"] or (
        record["status"] != "cancelled" and not reprocess
    )
    return restored


def matching_video_files(cfg: cfgmod.Config) -> list[Path]:
    """Return ID-bearing video files under INBOX and RAW."""
    matches = []
    for root in (cfg.inbox_dir, cfg.raw_dir):
        for job in discover_jobs(cfg, root).values():
            matches.extend(job.files + job.both)
    return matches


def preflight_inventory(cfg: cfgmod.Config, only: list[str] | None = None,
                        reprocess: list[str] | None = None,
                        manual_offset: float | None = None,
                        restart: bool = False) -> tuple[str, bool, Summary]:
    """Build a read-only report and return eligibility and dry-run outcomes."""
    preview = Pipeline(cfg, dry_run=True, only=only, reprocess=reprocess,
                       manual_offset=manual_offset, restart=restart)
    pipeline_logger = logging.getLogger("rg2019")
    previous_level = pipeline_logger.level
    pipeline_logger.setLevel(logging.ERROR)
    try:
        summary = preview.run()
    finally:
        pipeline_logger.setLevel(previous_level)

    videos_by_pid: dict[str, list[Path]] = {}
    jobs_by_pid = {}
    selected = set(only or [])
    unmatched_videos: dict[Path, str] = {}
    for root, jobs in preview.discoveries().items():
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            if (not path.is_file() or path.suffix.lower() not in cfg.video_extensions
                    or is_junk_file(path.name) or is_transit_file(path.name)
                    or any(is_ignored_dir(parent.name)
                           and not valid_participant_id(cfg, parent.name)
                           for parent in path.relative_to(root).parents if parent != Path("."))):
                continue
            pid = video_id(cfg, path, root)
            if selected and pid not in selected:
                continue
            reasons = []
            if pid is None:
                reasons.append(f"no unique participant ID matching {cfg.participant_id_regex!r}")
            if not cfg.matching_roles(path.stem):
                reasons.append(
                    f"no camera pattern {cfg.pattern!r} matches" if cfg.pattern is not None else
                    f"neither mother pattern {cfg.mom_pattern!r} nor child pattern {cfg.child_pattern!r} matches")
            if reasons:
                unmatched_videos[path] = "; ".join(reasons)
        for pid, job in jobs.items():
            jobs_by_pid.setdefault(pid, []).append(job)
            videos_by_pid.setdefault(pid, []).extend(job.files + job.both)
        for participant_dir in root.iterdir():
            if participant_dir.is_dir():
                if valid_participant_id(cfg, participant_dir.name):
                    existing = videos_by_pid.setdefault(participant_dir.name, [])
                    existing.extend(path for path in participant_dir.iterdir()
                                    if path.is_file() and path.suffix.lower() in cfg.video_extensions
                                    and path not in existing)
    for paths in videos_by_pid.values():
        paths.sort(key=lambda path: str(path).lower())
    outcomes = {outcome.pid: outcome for outcome in summary.outcomes}
    participant_dirs: dict[str, list[Path]] = {}
    for root in (cfg.inbox_dir, cfg.raw_dir):
        if not root.is_dir():
            continue
        for folder in root.iterdir():
            if folder.is_dir() and (not selected or folder.name in selected):
                participant_dirs.setdefault(folder.name, []).append(folder)

    will_sync: dict[str, list[Path]] = {}
    already_synced: dict[str, list[Path]] = {}
    no_match: dict[str, tuple[str, list[Path]]] = {}
    no_suffix: dict[str, list[Path]] = {}
    blocked: dict[str, tuple[str, list[Path]]] = {}

    for pid, outcome in outcomes.items():
        if selected and job_participant(pid) not in selected:
            continue
        folders = participant_dirs.get(pid, [])
        files = videos_by_pid.get(pid, [])
        if not valid_participant_id(cfg, job_participant(pid)):
            no_match[pid] = (f"participant ID does not match {cfg.participant_id_regex!r}", files)
            continue
        candidate_folder = next((folder for folder in folders if folder.parent == cfg.inbox_dir), None)
        if candidate_folder is None:
            candidate_folder = next((folder for folder in folders if folder.parent == cfg.raw_dir), None)
        discovery = jobs_by_pid.get(pid, [None])[0]
        if discovery is None and candidate_folder:
            discovery = find_sources(cfg, candidate_folder)
        if discovery is None and outcome.status != S.SUCCESS:
            no_match[pid] = (outcome.message or "participant source folder is missing", files)
        if discovery is not None and discovery.problem is None:
            matched = sorted(discovery.files, key=lambda p: p.name.lower())
            if outcome.kind == "skipped" and outcome.status == S.SUCCESS:
                already_synced[pid] = matched
            elif outcome.kind == "dry":
                will_sync[pid] = matched
            unmatched = [path for path in videos_by_pid.get(pid, []) if path not in matched]
            if unmatched:
                no_match[pid] = ("video does not match a configured camera pattern", unmatched)
        elif discovery is not None:
            no_match[pid] = (outcome.message or "no unique required camera set", videos_by_pid.get(pid, []))

        unsupported = []
        source_dirs = {p.parent for p in files} | set(folders)
        for folder in source_dirs:
            for path in folder.iterdir():
                if (not path.is_file() or is_junk_file(path.name) or is_transit_file(path.name)):
                    continue
                stem = path.stem
                if (cfg.matching_roles(stem)
                        and path.suffix.lower() not in cfg.video_extensions):
                    unsupported.append(path)
        if unsupported:
            no_suffix[pid] = sorted(set(unsupported), key=lambda p: str(p).lower())

        if outcome.status != "WOULD_PROCESS" and outcome.status not in (
                S.SUCCESS, S.MISSING_FILES, S.AMBIGUOUS_FILES, S.INVALID_ID):
            blocked_files = (sorted(discovery.files, key=lambda p: p.name.lower())
                             if discovery is not None and discovery.problem is None else files)
            blocked[pid] = (f"{outcome.status}: {outcome.message}".rstrip(": "),
                            blocked_files)

    for pid, folders in participant_dirs.items():
        if any(job_participant(key) == pid for key in outcomes):
            continue
        videos = videos_by_pid.get(pid, [])
        if videos:
            no_match[pid] = ("participant ID does not match the configured regex", videos)
    for pid in selected - {job_participant(key) for key in outcomes}:
        no_match[pid] = ("requested participant folder does not exist", [])

    lines = ["", "=" * 64, "PRE-RUN APPROVAL REPORT", "=" * 64,
             f"Will sync: {sum(len(paths) for paths in will_sync.values())} source video(s) "
             f"across {len(will_sync)} participant(s)"]
    lines.append(f"Maximum parallel pairs: {cfg.max_parallel_pairs}")

    def add_group(title: str, groups: dict[str, list[Path]]) -> None:
        count = sum(len(paths) for paths in groups.values())
        lines.append(f"{title}: {count} video/file(s) across {len(groups)} participant(s)")
        for pid, paths in sorted(groups.items()):
            if not paths:
                lines.append(f"  {pid}: no matching source videos")
            for path in paths:
                display_path = (path.relative_to(cfg.followup_root)
                                if path.is_relative_to(cfg.followup_root) else path)
                lines.append(f"  {display_path} ({pid})")

    add_group("Already synced (will be skipped)", already_synced)
    lines.append(f"Videos not matching configured patterns: {len(unmatched_videos)} video(s)")
    for path, reason in sorted(unmatched_videos.items(), key=lambda item: str(item[0]).lower()):
        display_path = (path.relative_to(cfg.followup_root)
                        if path.is_relative_to(cfg.followup_root) else path)
        lines.append(f"  {display_path}: {reason}")
    lines.append(f"No match: {sum(len(paths) for _, paths in no_match.values())} video(s) "
                 f"across {len(no_match)} participant(s)")
    for pid, (reason, paths) in sorted(no_match.items()):
        lines.append(f"  {pid}: {reason}")
        for path in paths:
            display_path = (path.relative_to(cfg.followup_root)
                            if path.is_relative_to(cfg.followup_root) else path)
            lines.append(f"    {display_path}")
    add_group("No configured video suffix", no_suffix)
    lines.append(f"Blocked for another reason: {sum(len(paths) for _, paths in blocked.values())} video(s) "
                 f"across {len(blocked)} participant(s)")
    for pid, (reason, paths) in sorted(blocked.items()):
        lines.append(f"  {pid}: {reason or 'not eligible for processing'}")
        for path in paths:
            display_path = (path.relative_to(cfg.followup_root)
                            if path.is_relative_to(cfg.followup_root) else path)
            lines.append(f"    {display_path}")
    excluded_paths = {
        path
        for groups in (already_synced, no_suffix)
        for paths in groups.values()
        for path in paths
    }
    excluded_paths.update(path for _, paths in no_match.values() for path in paths)
    excluded_paths.update(path for _, paths in blocked.values() for path in paths)
    excluded_paths.update(unmatched_videos)
    lines.insert(5, f"Won't sync this run: {len(excluded_paths)} video/file(s) "
                     f"(see exclusion reasons below)")
    lines.append("=" * 64)
    return "\n".join(lines), bool(will_sync), summary


def preflight_report(cfg: cfgmod.Config, only: list[str] | None = None,
                     reprocess: list[str] | None = None,
                     manual_offset: float | None = None) -> str:
    """Build a read-only run inventory using the pipeline's dry-run decisions."""
    report, _, _ = preflight_inventory(cfg, only, reprocess, manual_offset)
    return report


def record_first_observations(cfg: cfgmod.Config, summary: Summary) -> None:
    """Persist first stable-file sightings without promoting or encoding videos."""
    if cfg.stability_minutes <= 0 or not cfg.stability_requires_prior_observation:
        return
    observer = Pipeline(cfg)
    jobs = observer.discoveries()
    for outcome in summary.outcomes:
        if (outcome.status != S.WAITING_FOR_STABILITY
                or not outcome.message.startswith("first observation of these files")):
            continue
        source = next(((root, found[outcome.pid]) for root, found in jobs.items()
                       if outcome.pid in found and not found[outcome.pid].problem
                       and found[outcome.pid].files), None)
        if source is None:
            continue
        root, job = source
        folder = observer._job_folder(job)
        files = observer._files_under(folder)
        if not files:
            continue
        try:
            st = observer.store.load(outcome.pid, observer._iso())
            # Repeat readiness checks under the lock: a transfer may have started since preflight.
            wait = observer._check_ready(st, folder, files, marker=root == cfg.inbox_dir)
        except OSError as exc:
            log.warning("%s: could not record stability observation: %s", outcome.pid, exc)
            continue
        if wait and wait[1].startswith("first observation of these files"):
            log.info("%s: recorded first stability observation for a later run", outcome.pid)


def request_approval() -> bool | None:
    """Require an explicit yes/no response before a real run."""
    while True:
        try:
            response = input("Approve workflow? Enter yes/y to start or no/n to cancel: ")
        except (EOFError, OSError) as exc:
            log.error("Cannot read workflow approval; workflow was not started: %s", exc)
            return None
        answer = response.strip().lower()
        if answer in {"yes", "y"}:
            return True
        if answer in {"no", "n"}:
            return False
        log.error("Invalid response. Enter yes/y to start or no/n to cancel.")


def main(argv=None) -> int:
    previous = {}
    interrupted_signal = None

    def interrupt(signum, frame):
        nonlocal interrupted_signal
        interrupted_signal = signum
        # Allow child cancellation and lock release to finish if Slurm signals again.
        for sig in previous:
            signal.signal(sig, signal.SIG_IGN)
        raise media.MediaCancelled()

    if threading.current_thread() is threading.main_thread():
        for name in ("SIGTERM", "SIGUSR1"):
            sig = getattr(signal, name, None)
            if sig is not None:
                previous[sig] = signal.signal(sig, interrupt)
    try:
        try:
            result = _main(argv)
        except (KeyboardInterrupt, media.MediaCancelled):
            log.warning("Run interrupted; completed checkpoints are retained. Rerun the normal command to resume.")
            result = 130
        except OSError as exc:
            log.error("Filesystem unavailable or not writable: %s. Restore storage access and "
                      "rerun the normal command to resume; do not use --reprocess.", exc)
            result = 3
        return 128 + interrupted_signal if interrupted_signal is not None else result
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _main(argv=None) -> int:
    args = parse_args(argv)
    try:
        overrides = config_overrides(args)
    except cfgmod.ConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return 3
    if args.setup is not None:
        followup_root = Path(overrides.get("followup_root", args.setup)).expanduser().resolve()
        overrides["followup_root"] = str(followup_root)
        config_path = followup_root / "config.json"
        overwrite = config_path.exists()
        if overwrite and not confirm_config_overwrite(config_path):
            print("Setup cancelled; config and folders were not changed.")
            return 1
        try:
            config_path = setup_project(
                followup_root, config_path, overwrite=overwrite, source_config=args.config,
                require_all=args.require_all,
                overrides=overrides,
            )
        except (OSError, ValueError, cfgmod.ConfigError) as exc:
            print(f"SETUP ERROR: {exc}", file=sys.stderr)
            return 3
        print(f"Created {config_path} and initialized followup folders under {followup_root}")
        print("Camera settings use ordered pattern alias lists; review their names and order before processing.")
        print("Review the generated config and edit tool paths if needed before running the pipeline.")
        return 0
    if args.config is not None:
        config_path = args.config.expanduser()
    else:
        run_directory = (args.directory or Path.cwd()).expanduser().resolve()
        if not run_directory.is_dir():
            print(f"CONFIG ERROR: Run directory does not exist or is not a directory: {run_directory}",
                  file=sys.stderr)
            return 3
        config_path = run_directory / "config.json"
    try:
        cfg = cfgmod.load(config_path)
    except cfgmod.ConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return 3
    if args.config is None:
        cfg.followup_root = run_directory
    try:
        cfg = cfgmod.from_dict(_apply_overrides(asdict(cfg), overrides))
    except cfgmod.ConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return 3
    run_history = RunHistory(cfg.log_file_dir)
    restarted_from = None
    if args.restart_requested:
        try:
            previous_run = run_history.select(args.restart_run_id)
            if previous_run is not None:
                cfg = restore_run_record(cfg, args, previous_run)
                restarted_from = previous_run["run_id"]
            elif args.restart_run_id is not None:
                raise RunHistoryError(f"No saved workflow run matches ID {args.restart_run_id}.")
        except (RunHistoryError, cfgmod.ConfigError) as exc:
            print(f"RESTART ERROR: {exc}", file=sys.stderr)
            return 3
    if args.manual_offset is not None and not (args.participant and len(args.participant) == 1):
        print("CONFIG ERROR: --manual-offset requires exactly one --participant", file=sys.stderr)
        return 3
    if args.yolo:
        cfg.stability_minutes = 0
    setup_logging(args.log_level, None)

    if not cfg.followup_root.is_dir():
        log.error("followup_root does not exist: %s", cfg.followup_root)
        return 3
    if not cfg.inbox_dir.is_dir():
        log.error("inbox folder does not exist: %s", cfg.inbox_dir)
        return 3
    run_record = None
    if not args.dry_run:
        run_record = run_history.create(run_record_config(cfg), run_record_options(args),
                                        restarted_from=restarted_from)
        setup_logging(args.log_level, cfg.log_file_dir, run_record["run_id"])
    log.info("pipeline_rg2019 %s | root=%s | dry_run=%s | restart=%s%s",
             __version__, cfg.followup_root, args.dry_run, args.restart,
             f" | run_id={run_record['run_id']}" if run_record else "")
    if run_record:
        log.info("Restart this workflow with --restart %s", run_record["run_id"])
        if restarted_from:
            log.info("Restarting saved workflow %s", restarted_from)

    def finish_run(status: str) -> None:
        if run_record is not None:
            run_history.update(run_record, status)

    if args.restart:
        log.info("Restart requested: resume saved checkpoints and skip completed participants; "
                 "participants without state start normally. Manual-review safeguards remain.")
    try:
        versions = media.check_tools(cfg)
    except media.MediaError as exc:
        log.error("%s", exc)
        finish_run("failed")
        return 3
    for exe, v in versions.items():
        log.info("%s: %s", exe, v)
    if args.dry_run:
        videos = matching_video_files(cfg)
        log.info("Videos matching participant_id_regex=%r and configured suffixes %s (%d):",
                 cfg.participant_id_regex, ", ".join(cfg.video_extensions), len(videos))
        for video in videos:
            display_path = video.relative_to(cfg.followup_root) if video.is_relative_to(cfg.followup_root) else video
            log.info("  %s", display_path.as_posix())
        if not videos:
            log.info("  (none)")
    else:
        report, has_work, preview = preflight_inventory(cfg, args.participant, args.reprocess,
                                                       args.manual_offset, args.restart)
        for line in report.splitlines():
            log.info("%s", line)
        if cfg.lock_file.exists():
            try:
                with RunLock(cfg.lock_file, cfg.lock_stale_hours):
                    pass
            except RuntimeError as exc:
                log.error("%s", exc)
                finish_run("failed")
                return 3
        if not has_work:
            needs_observation = cfg.stability_minutes > 0 and cfg.stability_requires_prior_observation
            has_state = cfg.state_dir.is_dir()
            if needs_observation or has_state:
                try:
                    with RunLock(cfg.lock_file, cfg.lock_stale_hours):
                        if needs_observation:
                            record_first_observations(cfg, preview)
                        if has_state:
                            StateStore(cfg).rewrite_csv()
                except RuntimeError as exc:
                    log.error("%s", exc)
                    finish_run("failed")
                    return 3
            log.info("No videos eligible for processing; no approval needed.")
            exit_code = preview.exit_code()
            finish_run("completed" if exit_code == 0 else "completed_with_issues")
            return exit_code
        if cfg.require_approval and not args.yolo:
            approval = request_approval()
            if approval is None:
                finish_run("input_error")
                return 3
            if not approval:
                log.info("Workflow cancelled; no processing was started.")
                finish_run("cancelled")
                return 1

    pipe = Pipeline(cfg, dry_run=args.dry_run, only=args.participant, reprocess=args.reprocess,
                    manual_offset=args.manual_offset, restart=args.restart)
    if args.dry_run:
        summary = pipe.run()
    else:
        for folder in (cfg.raw_dir, cfg.synced_dir, cfg.logs_dir):
            folder.mkdir(parents=True, exist_ok=True)
        try:
            with RunLock(cfg.lock_file, cfg.lock_stale_hours):
                summary = pipe.run()
        except (KeyboardInterrupt, media.MediaCancelled):
            log.warning("Run interrupted; completed checkpoints are retained. Rerun the normal command to resume.")
            finish_run("interrupted")
            return 130
        except RuntimeError as exc:
            log.error("%s", exc)
            finish_run("failed")
            return 3
    if args.dry_run:
        videos_by_participant: dict[str, list[Path]] = {}
        for jobs in pipe.discoveries().values():
            for pid, job in jobs.items():
                videos_by_participant.setdefault(pid, []).extend(job.files + job.both)
        unstable = [outcome for outcome in summary.outcomes if outcome.status == S.WAITING_FOR_STABILITY]
        log.info("Unstable videos (%d participant folder(s)):", len(unstable))
        for outcome in unstable:
            log.info("  %s: %s", outcome.pid, outcome.message)
            for video in videos_by_participant.get(outcome.pid, []):
                display_path = (video.relative_to(cfg.followup_root)
                                if video.is_relative_to(cfg.followup_root) else video)
                log.info("    %s", display_path.as_posix())
        if not unstable:
            log.info("  (none)")
    text = summary.render()
    for line in text.splitlines():
        log.info("%s", line)
    exit_code = summary.exit_code()
    finish_run("completed" if exit_code == 0 else "completed_with_issues")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
