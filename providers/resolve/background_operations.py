"""Fixed SDK-only project utilities; no desktop, dialogs or focus APIs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from bridges.resolve import ResolveBridge as bridge
from providers.resolve.xml_timeline import audio_mapping, fail

WRITES = {"save_project", "export_project_backup", "prepare_timeline_review"}
RECOVERIES = {"recover_xml_timeline_import", "recover_subtitles_from_audio"}
READS = {"get_audio_channel_mapping", *RECOVERIES}


def validate(action: str, args: dict[str, Any]) -> None:
    required = {"expected_project_id"}
    if action in {"prepare_timeline_review", "get_audio_channel_mapping"}:
        required.add("timeline_id")
    if action in RECOVERIES:
        required = {"original_key", "reconcile"}
    if set(args) != required:
        raise ValueError("Background operation requires exact identity fields.")
    for name in required - {"reconcile"}:
        value = args[name]
        if (
            not isinstance(value, str)
            or not 1 <= len(value) <= 128
            or value != value.strip()
            or any(ord(c) < 32 for c in value)
        ):
            raise ValueError("Background operation requires a clean bounded identity.")
    if "reconcile" in args and type(args["reconcile"]) is not bool:
        raise ValueError("reconcile must be a boolean.")


def read(native: Any, args: dict[str, Any]) -> dict[str, Any]:
    _, project, _ = bridge._require_project(native)
    if project.GetUniqueId() != args["expected_project_id"]:
        fail("PROJECT_CONTEXT_CHANGED", "The exact reviewed project is not current.")
    timeline = bridge._find_timeline(project, args["timeline_id"])
    tracks = []
    for index in range(1, timeline.GetTrackCount("audio") + 1):
        clips = []
        for item in timeline.GetItemListInTrack("audio", index) or []:
            clips.append(
                dict(
                    clip_id=item.GetUniqueId(),
                    mapping=audio_mapping(item, "GetSourceAudioChannelMapping"),
                )
            )
        tracks.append(
            dict(
                index=index,
                subtype=timeline.GetTrackSubType("audio", index),
                clips=clips,
            )
        )
    return dict(
        project_id=project.GetUniqueId(),
        timeline_id=timeline.GetUniqueId(),
        tracks=tracks,
        native_writes_sent=0,
    )


def execute(
    native: Any, command: dict[str, Any], directories: dict[str, Path]
) -> dict[str, Any]:
    pm, project, _ = bridge._require_project(native)
    action, args = command["action"], command["arguments"]
    if project.GetUniqueId() != args["expected_project_id"]:
        fail("PROJECT_CONTEXT_CHANGED", "The exact reviewed project is not current.")
    if project.IsRenderingInProgress():
        fail("RENDER_ALREADY_IN_PROGRESS", "Wait for rendering before project writes.")
    timeline = (
        bridge._find_timeline(project, args["timeline_id"])
        if action == "prepare_timeline_review"
        else None
    )
    timecode = ""
    if action == "prepare_timeline_review":
        assert timeline is not None
        fps = float(timeline.GetSetting("timelineFrameRate"))
        if not fps.is_integer() or not 1 <= fps <= 120:
            fail("UNSUPPORTED_CAPABILITY", "Review positioning requires integer FPS.")
        if str(timeline.GetSetting("timelineDropFrameTimecode")) == "1":
            fail("UNSUPPORTED_CAPABILITY", "Drop-frame positioning is not supported.")
        start = int(timeline.GetStartFrame())
        rate = int(fps)
        timecode = (
            f"{start // (rate * 3600):02}:{start // (rate * 60) % 60:02}:"
            f"{start // rate % 60:02}:{start % rate:02}"
        )
        if not all(
            callable(getattr(timeline, method, None))
            for method in ("SetCurrentTimecode", "GetCurrentTimecode")
        ):
            fail("UNSUPPORTED_CAPABILITY", "Native review positioning is unavailable.")
    backup = bridge._create_project_backup(
        pm, project, directories["backups"], command["command_id"]
    )
    result = dict(project_id=project.GetUniqueId(), backup_path=backup)
    if action == "prepare_timeline_review":
        assert timeline is not None
        if (
            project.SetCurrentTimeline(timeline) is not True
            or timeline.SetCurrentTimecode(timecode) is not True
            or project.GetCurrentTimeline().GetUniqueId() != args["timeline_id"]
            or timeline.GetCurrentTimecode() != timecode
        ):
            fail(
                "REVIEW_POSITION_UNVERIFIED",
                "Timeline selection or first-frame readback differs.",
            )
        result.update(
            timeline_id=args["timeline_id"], timecode=timecode, playback_started=False
        )
    if action == "prepare_timeline_review" and pm.SaveProject() is not True:
        fail("PROJECT_SAVE_FAILED", "Native project save was not acknowledged.")
    result.update(saved=True, desktop_control_used=False)
    bridge._write_receipt(command, directories["state"], result)
    return result
