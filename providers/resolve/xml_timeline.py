"""Bounded xmeml assembly: data only, local media, new timeline only."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import unquote, urlsplit

from bridges.resolve import ResolveBridge as bridge


def fail(code: str, message: str, **details: Any) -> NoReturn:
    raise bridge.BridgeOperationError(code, message, details=details)


def normalized_path(value: str) -> str:
    """Compare repeated native separators without changing native metadata."""
    return os.path.normcase(os.path.normpath(value.replace("\\", "/")))


def _integer(element: ET.Element, name: str) -> int:
    text = element.findtext(name)
    if text is None or not re.fullmatch(r"\d+", text) or int(text) > 2_147_483_647:
        fail("XML_FORMAT_UNSUPPORTED", "Expected a bounded frame integer.", field=name)
    return int(text)


def _file(path: Path, roots: tuple[Path, ...]) -> Path:
    if str(path).replace("\\", "/").startswith("//"):
        fail("XML_PATH_DENIED", "Network paths are not supported.")
    if not path.is_absolute() or path.is_symlink():
        fail("XML_PATH_DENIED", "Expected an absolute, unlinked local path.")
    from providers.resolve.render_process_recovery import _guard

    try:
        _guard(path)
    except RuntimeError:
        fail("XML_PATH_DENIED", "Linked or reparse paths are not accepted.")
    resolved = path.resolve()
    if not any(resolved.is_relative_to(root) for root in roots):
        fail(
            "XML_PATH_DENIED",
            "Path is outside the allowed media roots.",
            path=str(path),
        )
    if any(p.is_symlink() for p in (path, *path.parents)):
        fail("XML_PATH_DENIED", "Linked media paths are not accepted.")
    return resolved


def _existing_source(raw: str, roots: tuple[Path, ...]) -> Path | None:
    """Never stat arbitrary stale XML paths outside the allowed local scope."""
    if raw.replace("\\", "/").startswith("//") or not Path(raw).is_absolute():
        fail("XML_PATH_DENIED", "Expected a local absolute source path.")
    candidate = Path(os.path.abspath(raw))
    if not any(candidate.is_relative_to(root) for root in roots):
        return None
    resolved = _file(candidate, roots)
    return resolved if resolved.is_file() else None


def preview(
    xml_path: str, name: str, media_roots: list[str], allowed_roots: tuple[Path, ...]
) -> dict[str, Any]:
    """Parse one progressive integer-FPS xmeml sequence without native calls."""
    if (
        not isinstance(name, str)
        or not 1 <= len(name) <= 128
        or name.strip() != name
        or any(ord(c) < 32 for c in name)
    ):
        fail("INVALID_ARGUMENTS", "A clean explicit timeline name is required.")
    if not 1 <= len(media_roots) <= 8:
        fail(
            "INVALID_ARGUMENTS",
            "Supply 1-8 allowed media search roots.",
        )
    roots = tuple(_file(Path(p), allowed_roots) for p in media_roots)
    if not all(p.is_dir() for p in roots):
        fail("XML_PATH_DENIED", "Media search roots must be existing directories.")
    path = _file(Path(xml_path), allowed_roots)
    if (
        path.suffix.lower() != ".xml"
        or not path.is_file()
        or path.stat().st_size > 4_000_000
    ):
        fail("XML_FORMAT_UNSUPPORTED", "Expected a local XML file up to 4 MB.")
    with path.open("rb") as stream:
        raw = stream.read(4_000_001)
    if len(raw) > 4_000_000:
        fail("XML_FORMAT_UNSUPPORTED", "XML grew beyond its 4 MB bound.")
    try:
        raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        fail("XML_FORMAT_UNSUPPORTED", "Only UTF-8 XML is supported.")
    if b"\x00" in raw:
        fail("XML_FORMAT_UNSUPPORTED", "NUL-encoded XML is not supported.")
    encoding = re.search(rb"<\?xml[^>]*encoding\s*=\s*[\'\"]([^\'\"]+)", raw, re.I)
    if encoding and encoding[1].lower() not in {b"utf-8", b"utf8", b"us-ascii"}:
        fail("XML_FORMAT_UNSUPPORTED", "Only UTF-8 XML is supported.")
    # Permit the inert xmeml declaration, never entities, external DTDs or PIs.
    clean = re.sub(rb"<!DOCTYPE\s+xmeml\s*>", b"", raw, flags=re.I)
    if re.search(rb"<!\s*(ENTITY|DOCTYPE)|<\?(?!xml\s)", clean, re.I):
        fail(
            "XML_FORMAT_UNSUPPORTED",
            "XML entities, external DTDs and instructions are forbidden.",
        )
    try:
        doc = ET.fromstring(clean)
    except ET.ParseError as error:
        fail("XML_FORMAT_UNSUPPORTED", str(error))
    sequences = doc.findall("sequence")
    if doc.tag != "xmeml" or len(sequences) != 1:
        fail("XML_FORMAT_UNSUPPORTED", "Expected exactly one xmeml sequence.")
    seq = sequences[0]
    if any(
        e.tag not in {"name", "duration", "rate", "timecode", "media", "marker"}
        for e in seq
    ):
        fail("XML_FORMAT_UNSUPPORTED", "Unsupported sequence elements.")
    fps = _integer(seq, "rate/timebase")
    if not 1 <= fps <= 120 or seq.findtext("rate/ntsc", "FALSE") != "FALSE":
        fail(
            "XML_FORMAT_UNSUPPORTED",
            "Only progressive integer frame rates are supported.",
        )
    width = _integer(seq, "media/video/format/samplecharacteristics/width")
    height = _integer(seq, "media/video/format/samplecharacteristics/height")
    if not 16 <= width <= 8192 or not 16 <= height <= 8192:
        fail("XML_FORMAT_UNSUPPORTED", "Unsupported frame dimensions.")
    frames = _integer(seq, "duration")
    start = _integer(seq, "timecode/frame")
    if frames < 1 or start + frames > 2_147_483_647:
        fail("XML_FORMAT_UNSUPPORTED", "Invalid timeline bounds.")
    for field, supported in [
        ("fielddominance", "none"),
        ("pixelaspectratio", "square"),
        ("anamorphic", "FALSE"),
    ]:
        if (
            seq.findtext("media/video/format/samplecharacteristics/" + field, supported)
            != supported
        ):
            fail("XML_FORMAT_UNSUPPORTED", "Unsupported sequence format.", field=field)
    if any(
        seq.findall(".//" + tag)
        for tag in ("transitionitem", "generatoritem", "speed", "timeRemap", "sequence")
    ):
        fail(
            "XML_FORMAT_UNSUPPORTED",
            "Bake transitions, generators, retiming and nested sequences first.",
        )
    files = {
        e.attrib["id"]: e
        for e in seq.iter("file")
        if e.get("id") and e.find("pathurl") is not None
    }
    for definition in seq.iter("file"):
        if (
            definition.get("id") in files
            and definition.find("pathurl") is not None
            and definition.findtext("pathurl")
            != files[definition.get("id", "")].findtext("pathurl")
        ):
            fail("XML_FORMAT_UNSUPPORTED", "Conflicting media file IDs.")
    clips: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for kind in ("video", "audio"):
        tracks = seq.findall("media/" + kind + "/track")
        if len(tracks) > 8:
            fail(
                "XML_FORMAT_UNSUPPORTED", "At most eight tracks per type are supported."
            )
        counts[kind] = len(tracks)
        for index, track in enumerate(tracks, 1):
            if any(child.tag != "clipitem" for child in track):
                fail("XML_FORMAT_UNSUPPORTED", "Unsupported track elements.")
            previous_end = -1
            for clip in track.findall("clipitem"):
                if clip.findtext("enabled", "TRUE") not in {"TRUE", "FALSE"}:
                    fail("XML_FORMAT_UNSUPPORTED", "Invalid clip enable state.")
                if any(
                    c.tag
                    not in {
                        "name",
                        "enabled",
                        "duration",
                        "rate",
                        "start",
                        "end",
                        "in",
                        "out",
                        "file",
                        "sourcetrack",
                        "filter",
                    }
                    for c in clip
                ):
                    fail(
                        "XML_FORMAT_UNSUPPORTED",
                        "Unsupported clip elements; bake effects or links explicitly.",
                    )
                if len(clips) >= 1000:
                    fail("XML_FORMAT_UNSUPPORTED", "At most 1000 clips are supported.")
                a, b = _integer(clip, "start"), _integer(clip, "end")
                source, out = _integer(clip, "in"), _integer(clip, "out")
                if a < previous_end or b <= a or b > frames or out - source != b - a:
                    fail(
                        "XML_FORMAT_UNSUPPORTED",
                        "Overlapping or retimed clips are unsupported.",
                    )
                previous_end = b
                if (
                    _integer(clip, "rate/timebase") != fps
                    or clip.findtext("rate/ntsc", "FALSE") != "FALSE"
                ):
                    fail(
                        "XML_FORMAT_UNSUPPORTED",
                        "Mixed-rate timelines require an explicit conversion.",
                    )
                file_node = clip.find("file")
                if file_node is None:
                    fail("XML_FORMAT_UNSUPPORTED", "Clip has no media reference.")
                media = files.get(file_node.get("id", ""), file_node)
                url = urlsplit(media.findtext("pathurl", ""))
                if (
                    url.scheme != "file"
                    or url.netloc not in ("", "localhost")
                    or url.query
                    or url.fragment
                ):
                    fail("XML_PATH_DENIED", "Only local file URLs are supported.")
                local = unquote(url.path)
                if re.match(r"^/[A-Za-z]:/", local):
                    local = local[1:]
                gain = 0.0
                filters = clip.findall("filter")
                if len(filters) > 1:
                    fail(
                        "XML_FORMAT_UNSUPPORTED",
                        "Only one static audio gain filter is supported.",
                    )
                for effect in filters:
                    parameters = effect.findall("effect/parameter")
                    if (
                        kind != "audio"
                        or effect.findtext("effect/effectid") != "audiolevels"
                        or len(parameters) != 1
                        or parameters[0].findtext("parameterid") != "level"
                        or effect.findall(".//keyframe")
                    ):
                        fail(
                            "XML_FORMAT_UNSUPPORTED",
                            "Only static audiolevels is supported; bake other effects.",
                        )
                    try:
                        level = float(parameters[0].findtext("value", "nan"))
                        gain = 20 * math.log10(level)
                    except (ValueError, OverflowError):
                        fail("XML_FORMAT_UNSUPPORTED", "Invalid static audio gain.")
                    if not math.isfinite(gain) or not -100 <= gain <= 30:
                        fail(
                            "XML_FORMAT_UNSUPPORTED",
                            "Audio gain is outside the supported range.",
                        )
                if (
                    clip.findtext("sourcetrack/mediatype", kind) != kind
                    or clip.findtext("sourcetrack/trackindex", "1") != "1"
                ):
                    fail(
                        "XML_FORMAT_UNSUPPORTED",
                        "Source-channel remapping is unsupported.",
                    )
                clips.append(
                    dict(
                        kind=kind,
                        track=index,
                        start=a,
                        duration=b - a,
                        source_in=source,
                        path=local,
                        gain_db=round(gain, 6),
                        enabled=clip.findtext("enabled", "TRUE") == "TRUE",
                    )
                )
    if not clips:
        fail("XML_FORMAT_UNSUPPORTED", "The sequence contains no supported clips.")
    if not counts["video"]:
        fail(
            "XML_FORMAT_UNSUPPORTED", "A video sequence needs at least one video track."
        )
    # Search once, only within explicitly allowed roots, with a strict scan bound.
    originals = {p: _existing_source(p, roots) for p in {c["path"] for c in clips}}
    missing = [p for p, target in originals.items() if target is None]
    candidates: dict[str, list[Path]] = {}
    if missing:
        scanned = 0
        for root in roots:
            for folder, dirs, names in os.walk(root, followlinks=False):
                scanned += len(dirs) + len(names)
                if scanned > 20000:
                    fail(
                        "XML_MEDIA_SEARCH_BOUND", "Media search exceeds 20000 entries."
                    )
                dirs[:] = [d for d in dirs if not (Path(folder) / d).is_symlink()]
                for filename in names:
                    candidates.setdefault(filename.casefold(), []).append(
                        Path(folder) / filename
                    )
    unresolved = []
    for entry in clips:
        target = originals[entry["path"]]
        if target is None:
            filename = Path(entry["path"]).name
            matches = candidates.get(filename.casefold(), [])
            if len(matches) != 1:
                unresolved.append(
                    {"path": entry["path"], "candidates": [str(p) for p in matches]}
                )
                continue
            target = matches[0]
        entry["path"] = str(_file(target, roots))
    if unresolved:
        fail(
            "XML_MEDIA_UNRESOLVED",
            "Media is missing or ambiguous; no native write was sent.",
            unresolved_media=unresolved,
        )
    markers_by_frame: dict[int, dict[str, Any]] = {}
    for m in seq.findall("marker"):
        frame = _integer(m, "in")
        if frame >= frames:
            fail("XML_FORMAT_UNSUPPORTED", "Marker lies outside the sequence.")
        marker = markers_by_frame.setdefault(frame, dict(frame=frame, name="", note=""))
        marker["name"] = "\n".join(
            filter(None, (marker["name"], m.findtext("name", "")))
        )
        marker["note"] = "\n".join(
            filter(None, (marker["note"], m.findtext("comment", "")))
        )
    plan = dict(
        schema=1,
        xml_path=str(path),
        xml_sha256=hashlib.sha256(raw).hexdigest(),
        name=name,
        fps=fps,
        width=width,
        height=height,
        frames=frames,
        start_frame=start,
        tracks=counts,
        audio_format="stereo",
        clips=clips,
        markers=list(markers_by_frame.values()),
        media_files=[
            {
                "path": p,
                "size": Path(p).stat().st_size,
                "mtime_ns": Path(p).stat().st_mtime_ns,
            }
            for p in sorted({c["path"] for c in clips})
        ],
    )
    plan["plan_hash"] = hashlib.sha256(
        json.dumps(plan, sort_keys=True).encode()
    ).hexdigest()
    return plan


def settings(timeline: Any) -> dict[str, Any]:
    method = getattr(timeline, "GetSetting", None) or timeline.GetSettings
    return dict(method())


def audio_mapping(item: Any, method: str) -> dict[str, Any]:
    getter = getattr(item, method, None)
    if not callable(getter):
        fail(
            "UNSUPPORTED_CAPABILITY",
            "Native audio channel mapping is unavailable.",
            missing_method=method,
        )
    raw = getter()
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        value = None
    if not isinstance(value, dict) or not isinstance(value.get("track_mapping"), dict):
        fail("XML_AUDIO_MAPPING_UNVERIFIED", "Invalid native audio channel mapping.")
    return dict(value)


def stereo_mapping(value: dict[str, Any]) -> bool:
    tracks = value.get("track_mapping", {})
    track = tracks.get("1", {})
    return (
        set(tracks) == {"1"}
        and str(track.get("type", "")).lower() == "stereo"
        and track.get("channel_idx") == [1, 2]
        and track.get("mute") is False
    )


def snapshot(timeline: Any, *, require_audio_mapping: bool = True) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    tracks = []
    for kind in ("video", "audio"):
        count = timeline.GetTrackCount(kind)
        if type(count) is not int or not 0 <= count <= 64:
            fail("XML_READBACK_BOUND", "Native track count exceeds the readback bound.")
        for index in range(1, count + 1):
            tracks.append(
                dict(
                    kind=kind,
                    index=index,
                    subtype=timeline.GetTrackSubType(kind, index)
                    if kind == "audio"
                    else "",
                )
            )
            for item in timeline.GetItemListInTrack(kind, index) or []:
                if len(rows) >= 5000:
                    fail(
                        "XML_READBACK_BOUND", "Native clips exceed the readback bound."
                    )
                media = item.GetMediaPoolItem()
                getter = getattr(item, "GetProperty", None) or item.GetProperties
                props = getter()
                mapping = None
                if kind == "audio" and (
                    require_audio_mapping
                    or callable(getattr(item, "GetSourceAudioChannelMapping", None))
                ):
                    mapping = audio_mapping(item, "GetSourceAudioChannelMapping")
                rows.append(
                    dict(
                        kind=kind,
                        track=index,
                        start=item.GetStart(False),
                        duration=item.GetDuration(False),
                        source_in=item.GetSourceStartFrame(),
                        source_end=item.GetSourceEndFrame(),
                        properties=props,
                        path=normalized_path(media.GetClipProperty("File Path"))
                        if media
                        else None,
                        gain_db=float(props.get("AudioVolume", 0))
                        if kind == "audio" and props.get("AudioVolumeEnabled", True)
                        else 0.0,
                        enabled=item.GetClipEnabled(),
                        audio_mapping=mapping,
                        id=item.GetUniqueId(),
                    )
                )
    return dict(
        id=timeline.GetUniqueId(),
        name=timeline.GetName(),
        settings=settings(timeline),
        markers=timeline.GetMarkers(),
        start_frame=timeline.GetStartFrame(),
        end_frame=timeline.GetEndFrame(),
        tracks=tracks,
        clips=rows,
    )


def _verify(plan: dict[str, Any], actual: dict[str, Any]) -> None:
    cfg = actual["settings"]
    if (
        str(cfg.get("useCustomSettings")) != "1"
        or int(cfg.get("timelineResolutionWidth", 0)) != plan["width"]
        or int(cfg.get("timelineResolutionHeight", 0)) != plan["height"]
        or float(cfg.get("timelineFrameRate", 0)) != plan["fps"]
        or actual["start_frame"] != plan["start_frame"]
        or actual["end_frame"] != plan["start_frame"] + plan["frames"]
        or len(actual["clips"]) != len(plan["clips"])
    ):
        fail(
            "XML_READBACK_MISMATCH",
            "Timeline settings or bounds differ from the reviewed XML.",
        )
    expected_tracks = [
        (k, i) for k in ("video", "audio") for i in range(1, plan["tracks"][k] + 1)
    ]
    if [(t["kind"], t["index"]) for t in actual["tracks"]] != expected_tracks or any(
        t["subtype"].lower() != "stereo"
        for t in actual["tracks"]
        if t["kind"] == "audio"
    ):
        fail("XML_READBACK_MISMATCH", "Track count or Stereo readback differs.")
    for expected, got in zip(plan["clips"], actual["clips"], strict=True):
        if (
            any(got[k] != expected[k] for k in ("kind", "track", "duration", "enabled"))
            or got["start"] != plan["start_frame"] + expected["start"]
            or got["source_in"] != expected["source_in"]
            or got["source_end"] != expected["source_in"] + expected["duration"]
            or got["path"] != normalized_path(expected["path"])
            or abs(got["gain_db"] - expected["gain_db"]) > 0.01
            or (
                got["kind"] == "audio"
                and (
                    not isinstance(got["audio_mapping"], dict)
                    or not stereo_mapping(got["audio_mapping"])
                )
            )
        ):
            fail(
                "XML_READBACK_MISMATCH",
                "A clip range, media, enable state or gain differs.",
                expected=expected,
                actual=got,
            )
    for marker in plan["markers"]:
        read = actual["markers"].get(
            marker["frame"], actual["markers"].get(str(marker["frame"]))
        )
        if (
            not read
            or read.get("name") != marker["name"]
            or read.get("note") != marker["note"]
        ):
            fail("XML_READBACK_MISMATCH", "Imported marker readback differs.")


def execute(
    native: Any, command: dict[str, Any], directories: dict[str, Path]
) -> dict[str, Any]:
    """Caller owns the canonical operation lock and SDK write fence."""
    args = command["arguments"]
    pm, project, pool = bridge._require_project(native)
    if project.GetUniqueId() != args["expected_project_id"]:
        fail("XML_PROJECT_CHANGED", "The exact reviewed project is not current.")
    if project.IsRenderingInProgress():
        fail("RENDER_ALREADY_IN_PROGRESS", "Do not import while rendering.")
    plan = preview(
        args["xml_path"],
        args["name"],
        args["media_roots"],
        bridge._load_media_roots(directories["state"]),
    )
    if plan["plan_hash"] != args["plan_hash"]:
        fail(
            "XML_PLAN_CHANGED",
            "XML or media resolution changed; preview again with the same intent.",
        )
    old = [
        project.GetTimelineByIndex(i) for i in range(1, project.GetTimelineCount() + 1)
    ]
    if any(t.GetName().casefold() == plan["name"].casefold() for t in old):
        fail(
            "TIMELINE_NAME_CONFLICT",
            "An exact-name timeline already exists; inspect the original import key.",
        )
    if any(
        not callable(getattr(pool, m, None))
        for m in ("CreateEmptyTimeline", "ImportMedia", "AppendToTimeline")
    ):
        fail("UNSUPPORTED_CAPABILITY", "The SDK cannot build an XML timeline.")
    old_snapshots = [snapshot(t) for t in old]
    global_settings = settings(project)
    current = project.GetCurrentTimeline()
    # Resolve existing pool items by their full normalized path; never rewrite mapping.
    media: dict[str, Any] = {}

    def collect(folder: Any, depth: int = 0) -> None:
        if depth > 16 or len(media) > 20000:
            fail("XML_MEDIA_SEARCH_BOUND", "Media Pool traversal exceeds its bound.")
        for item in folder.GetClipList() or []:
            path = item.GetClipProperty("File Path")
            if path:
                key = normalized_path(path)
                if key in media:
                    fail(
                        "XML_MEDIA_AMBIGUOUS",
                        "Multiple Media Pool items have the same source path.",
                        path=path,
                    )
                media[key] = item
        for sub in folder.GetSubFolderList() or []:
            collect(sub, depth + 1)

    collect(pool.GetRootFolder())
    journal = (
        directories["state"]
        / "xml-imports"
        / (hashlib.sha256(command["idempotency_key"].encode()).hexdigest() + ".json")
    )
    from providers.resolve.render_process_recovery import _guard

    _guard(journal)
    if journal.exists():
        fail(
            "XML_IMPORT_REQUIRES_RECOVERY",
            "An earlier attempt owns this key; no new write was sent.",
        )
    backup = bridge._create_project_backup(
        pm, project, directories["backups"], command["command_id"]
    )
    record = dict(
        phase="dispatch_started",
        fingerprint=bridge._request_fingerprint(command),
        command_id=command["command_id"],
        project_id=project.GetUniqueId(),
        plan=plan,
        previous=old_snapshots,
        project_settings=global_settings,
        backup_path=backup,
    )
    journal.parent.mkdir(parents=True, exist_ok=True)
    bridge.atomic_write_json(journal, record)
    try:
        refreshed = preview(
            args["xml_path"],
            args["name"],
            args["media_roots"],
            bridge._load_media_roots(directories["state"]),
        )
        if refreshed["plan_hash"] != plan["plan_hash"]:
            fail("XML_PLAN_CHANGED", "XML or source metadata changed during backup.")
        needed = list(
            dict.fromkeys(
                c["path"]
                for c in plan["clips"]
                if normalized_path(c["path"]) not in media
            )
        )
        if needed:
            imported = pool.ImportMedia(needed)
            if not isinstance(imported, list) or len(imported) != len(needed):
                fail(
                    "XML_MEDIA_IMPORT_UNCERTAIN",
                    "ImportMedia did not acknowledge all sources.",
                )
            for item in imported:
                media[normalized_path(item.GetClipProperty("File Path"))] = item
        if any(normalized_path(c["path"]) not in media for c in plan["clips"]):
            fail("XML_MEDIA_IMPORT_UNCERTAIN", "Imported source paths do not match.")
        for path in {c["path"] for c in plan["clips"] if c["kind"] == "audio"}:
            mapping = audio_mapping(media[normalized_path(path)], "GetAudioMapping")
            if (
                type(mapping.get("embedded_audio_channels")) is not int
                or mapping["embedded_audio_channels"] < 2
                or mapping.get("linked_audio")
            ):
                fail(
                    "XML_AUDIO_MAPPING_UNVERIFIED",
                    "Stereo requires two embedded channels and no linked audio.",
                    path=path,
                    audio_mapping=mapping,
                )
        timeline = pool.CreateEmptyTimeline(plan["name"])
        if timeline is None:
            fail(
                "XML_TIMELINE_CREATE_UNCERTAIN",
                "CreateEmptyTimeline returned no timeline.",
            )
        if (
            timeline.GetUniqueId() in {t["id"] for t in old_snapshots}
            or timeline.GetName() != plan["name"]
            or project.GetTimelineCount() != len(old) + 1
        ):
            fail("XML_TARGET_NOT_NEW", "SDK did not return exactly one new timeline.")
        for kind in ("video", "audio", "subtitle"):
            for index in range(1, timeline.GetTrackCount(kind) + 1):
                if timeline.GetItemListInTrack(kind, index):
                    fail("XML_TIMELINE_NOT_EMPTY", "Returned timeline is not empty.")
        record.update(timeline_id=timeline.GetUniqueId(), phase="building")
        bridge.atomic_write_json(journal, record)
        setter = getattr(timeline, "SetSettings", None)
        custom = {"useCustomSettings": "1"}
        cfg = {
            "timelineResolutionWidth": str(plan["width"]),
            "timelineResolutionHeight": str(plan["height"]),
            "timelineFrameRate": str(plan["fps"]),
        }
        for part in (custom, cfg):
            ok = (
                setter(part)
                if setter
                else all(timeline.SetSetting(k, v) is True for k, v in part.items())
            )
            if ok is not True:
                fail(
                    "XML_SETTINGS_UNVERIFIED",
                    "Native timeline custom settings were rejected.",
                )
        start = plan["start_frame"]
        fps = plan["fps"]
        timecode = (
            f"{start // (fps * 3600):02}:{start // (fps * 60) % 60:02}:"
            f"{start // fps % 60:02}:{start % fps:02}"
        )
        if timeline.SetStartTimecode(timecode) is not True:
            fail("XML_SETTINGS_UNVERIFIED", "Timeline start timecode was rejected.")
        defaults = {kind: timeline.GetTrackCount(kind) for kind in ("audio", "video")}
        for kind in ("audio", "video"):
            for index in range(1, defaults[kind] + 1):
                if timeline.GetItemListInTrack(kind, index):
                    fail(
                        "XML_TIMELINE_NOT_EMPTY",
                        "New timeline unexpectedly contains clips.",
                    )
        # Keep the last video track. Append Stereo audio before deleting empty
        # default Mono tracks, so a one-track minimum cannot break the import.
        for _ in range(plan["tracks"]["audio"]):
            if timeline.AddTrack("audio", "stereo") is not True:
                fail("XML_SETTINGS_UNVERIFIED", "Could not append Stereo tracks.")
        for index in range(defaults["audio"], 0, -1):
            if timeline.DeleteTrack("audio", index) is not True:
                fail("XML_SETTINGS_UNVERIFIED", "Could not remove empty default audio.")
        for index in range(defaults["video"], plan["tracks"]["video"], -1):
            if timeline.DeleteTrack("video", index) is not True:
                fail(
                    "XML_SETTINGS_UNVERIFIED",
                    "Could not remove extra empty video tracks.",
                )
        for _ in range(defaults["video"], plan["tracks"]["video"]):
            if timeline.AddTrack("video") is not True:
                fail("XML_SETTINGS_UNVERIFIED", "Could not append video tracks.")
        if project.SetCurrentTimeline(timeline) is not True:
            fail(
                "XML_SETTINGS_UNVERIFIED",
                "Could not select the new timeline for assembly.",
            )
        protected_items = {
            c["id"] for old_state in old_snapshots for c in old_state["clips"]
        }
        appended_items: set[str] = set()
        for kind in ("video", "audio"):
            for track in range(1, plan["tracks"][kind] + 1):
                clips = [
                    c for c in plan["clips"] if (c["kind"], c["track"]) == (kind, track)
                ]
                for offset in range(0, len(clips), 20):
                    batch = clips[offset : offset + 20]
                    selected = project.GetCurrentTimeline()
                    if (
                        selected is None
                        or selected.GetUniqueId() != record["timeline_id"]
                    ):
                        fail(
                            "XML_SELECTION_UNVERIFIED",
                            "New timeline selection changed before append.",
                        )
                    inserted = pool.AppendToTimeline(
                        [
                            dict(
                                mediaPoolItem=media[normalized_path(c["path"])],
                                startFrame=c["source_in"],
                                endFrame=c["source_in"] + c["duration"],
                                recordFrame=start + c["start"],
                                trackIndex=c["track"],
                                mediaType=1 if kind == "video" else 2,
                            )
                            for c in batch
                        ]
                    )
                    if not isinstance(inserted, list) or len(inserted) != len(batch):
                        fail(
                            "XML_APPEND_UNCERTAIN",
                            "Append did not acknowledge the exact batch.",
                        )
                    for clip, item in zip(batch, inserted, strict=True):
                        item_id = item.GetUniqueId()
                        if (
                            item_id in protected_items
                            or item_id in appended_items
                            or list(item.GetTrackTypeAndIndex()) != [kind, track]
                            or item.GetStart(False) != start + clip["start"]
                            or item.GetDuration(False) != clip["duration"]
                            or normalized_path(
                                item.GetMediaPoolItem().GetClipProperty("File Path")
                            )
                            != normalized_path(clip["path"])
                        ):
                            fail(
                                "XML_APPEND_UNCERTAIN",
                                "Appended item order or source differs.",
                                expected=clip,
                                actual={
                                    "id": item_id,
                                    "start": item.GetStart(False),
                                    "duration": item.GetDuration(False),
                                    "source_in": item.GetSourceStartFrame(),
                                    "source_end": item.GetSourceEndFrame(),
                                    "track": item.GetTrackTypeAndIndex(),
                                },
                            )
                        appended_items.add(item_id)
                        if kind == "audio":
                            # Only the newly appended timeline item is remapped.
                            # Shared source attributes and old timelines stay intact.
                            mapping = {
                                "track_mapping": {
                                    "1": {
                                        "type": "stereo",
                                        "channel_idx": [1, 2],
                                        "mute": False,
                                    }
                                }
                            }
                            mapper = getattr(item, "SetSourceAudioChannelMapping", None)
                            if (
                                not callable(mapper)
                                or mapper(json.dumps(mapping)) is not True
                                or not stereo_mapping(
                                    audio_mapping(item, "GetSourceAudioChannelMapping")
                                )
                            ):
                                fail(
                                    "XML_AUDIO_MAPPING_UNVERIFIED",
                                    "Stereo routing did not read back as 1=L, 2=R.",
                                )
                            setter = getattr(item, "SetProperties", None)
                            gain = {
                                "AudioVolume": clip["gain_db"],
                                "AudioVolumeEnabled": True,
                            }
                            if (
                                setter(gain) if setter else item.SetProperty(gain)
                            ) is not True:
                                fail("XML_GAIN_UNVERIFIED", "Clip gain was rejected.")
                        if (
                            not clip["enabled"]
                            and item.SetClipEnabled(False) is not True
                        ):
                            fail("XML_READBACK_MISMATCH", "Clip disable was rejected.")
        for marker in plan["markers"]:
            if (
                timeline.AddMarker(
                    marker["frame"],
                    "Blue",
                    marker["name"],
                    marker["note"],
                    1,
                    "xml-import",
                )
                is not True
            ):
                fail("XML_MARKER_UNVERIFIED", "Marker was rejected.")
        actual = snapshot(timeline)
        _verify(plan, actual)
        refreshed_old = [project.GetTimelineByIndex(i) for i in range(1, len(old) + 1)]
        if (
            project.GetTimelineCount() != len(old) + 1
            or [snapshot(t) for t in refreshed_old] != old_snapshots
            or settings(project) != global_settings
        ):
            fail(
                "XML_PROTECTED_STATE_CHANGED",
                "An old timeline or global settings changed.",
            )
        if current is not None and project.SetCurrentTimeline(current) is not True:
            fail(
                "XML_SELECTION_RESTORE_FAILED",
                "Previous timeline selection could not be restored.",
            )
        current = None
        if pm.SaveProject() is not True:
            fail("PROJECT_SAVE_FAILED", "The imported timeline could not be saved.")
        result = dict(
            timeline=actual,
            backup_path=backup,
            plan_hash=plan["plan_hash"],
            previous_timelines_verified=len(old),
            project_settings_unchanged=True,
        )
        record.update(phase="verified", result=result)
        bridge.atomic_write_json(journal, record)
        bridge._write_receipt(command, directories["state"], result)
        return result
    except Exception as error:
        record["phase"] = "recovery_required"
        record["error"] = {
            "code": getattr(error, "code", "NATIVE_RESULT_UNVERIFIED"),
            "detail": str(error),
        }
        bridge.atomic_write_json(journal, record)
        raise
    finally:
        if current is not None and project.SetCurrentTimeline(current) is not True:
            fail(
                "XML_SELECTION_RESTORE_FAILED",
                "Could not restore the previous timeline selection.",
            )
