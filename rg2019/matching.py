"""Conservative one-to-one audio matching of duplicate cameras within one folder."""
from __future__ import annotations

import logging
from pathlib import Path
from tempfile import TemporaryDirectory

from . import media, syncest
from .config import Config
from .discovery import Discovery

log = logging.getLogger("rg2019")


def split_by_audio(cfg: Config, job: Discovery) -> tuple[list[Discovery] | None, str]:
    roles = {role: paths for role, paths in job.roles.items() if paths}
    if (job.both or len(roles) < 2
            or (cfg.match_within_folder and len({p.parent for p in job.files}) != 1)):
        return None, "audio fallback requires unambiguous camera labels within the configured scope"
    if len({len(paths) for paths in roles.values()}) != 1:
        return None, "audio fallback requires equal recording counts for each present camera"
    if cfg.require_all and len(roles) != len(cfg.camera_patterns):
        return None, "audio fallback requires all configured cameras"
    reference = next(iter(roles))
    assignments = [{reference: path} for path in roles[reference]]
    arrays = {}
    try:
        with TemporaryDirectory(prefix="video-sync-match-") as temp:
            try:
                infos = {}
                for paths in roles.values():
                    for path in paths:
                        info = media.probe(cfg, path)
                        if not info.has_video or not info.has_audio or not info.duration or info.duration <= 0:
                            return None, f"audio fallback: {path.name} needs valid video and audio"
                        infos[path] = info
                        arrays[path] = media.extract_audio(
                            cfg, path, Path(temp) / f"{len(arrays)}.pcm", cfg.sync.sample_rate)
                for role, paths in roles.items():
                    if role == reference:
                        continue
                    supported = []
                    for anchor in roles[reference]:
                        matches = []
                        for index, candidate in enumerate(paths):
                            estimate = syncest.estimate_offset(
                                arrays[anchor], arrays[candidate], cfg.sync,
                                infos[anchor].audio_start, infos[candidate].audio_start)
                            if estimate.ok and estimate.offset_seconds is not None:
                                matches.append(index)
                        supported.append(matches)
                    if (any(len(matches) != 1 for matches in supported)
                            or len({matches[0] for matches in supported}) != len(paths)):
                        return None, "audio fallback found no unique one-to-one match; manual review required"
                    for assignment, matches in zip(assignments, supported):
                        assignment[role] = paths[matches[0]]
                return [Discovery(cameras={role: [paths[role]] if role in paths else []
                                           for role in cfg.camera_patterns},
                                  require_all=cfg.require_all, match_within_folder=cfg.match_within_folder)
                        for paths in assignments], ""
            finally:
                for array in arrays.values():
                    array._mmap.close()
    except (media.MediaError, OSError, ValueError) as exc:
        reason = f"audio fallback failed: {exc}"
        log.warning("%s", reason)
        return None, reason
