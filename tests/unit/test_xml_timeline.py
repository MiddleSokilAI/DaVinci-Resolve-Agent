"""XML semantics, native assembly doubles and canonical uncertainty fences."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from test_resolve_bridge_writes import (
    FakeMediaPool,
    FakeResolve,
    FakeTimeline,
    FakeTimelineItem,
)
from test_sdk_command_client import Channel

from bridges.resolve import ResolveBridge as bridge
from providers.resolve.sdk_command_client import SDKCommandClient
from providers.resolve.xml_timeline import normalized_path, preview, snapshot


def xml_file(tmp_path: Path, *, gain: float = 0.7244359600749901) -> Path:
    media = tmp_path / "voice.wav"
    media.write_bytes(b"fixture")
    path = tmp_path / "review.xml"
    clip = f"""<clipitem><name>source</name>
    <enabled>TRUE</enabled><duration>48</duration>
    <rate><timebase>24</timebase></rate><start>0</start><end>48</end><in>7</in><out>55</out>
    <file id="source"><pathurl>{media.as_uri()}</pathurl></file>"""
    path.write_text(
        f"""<?xml version="1.0"?><!DOCTYPE xmeml><xmeml><sequence>
    <duration>48</duration><rate><timebase>24</timebase><ntsc>FALSE</ntsc></rate>
    <timecode><frame>86400</frame></timecode><media><video><format><samplecharacteristics>
    <width>3840</width><height>2160</height></samplecharacteristics></format>
    <track>{clip}</clipitem></track></video><audio><track>{clip}<sourcetrack>
    <mediatype>audio</mediatype><trackindex>1</trackindex></sourcetrack>
    <filter><effect>
    <effectid>audiolevels</effectid><parameter><parameterid>level</parameterid><value>{gain}</value>
    </parameter></effect></filter></clipitem></track></audio></media>
    <marker><name>Chapter</name><in>0</in></marker><marker><name>Review</name><in>0</in></marker>
    </sequence></xmeml>""",
        encoding="utf-8",
    )
    return path


class Media:
    def __init__(self, path: str) -> None:
        self.path = path

    def GetName(self) -> Any:
        return Path(self.path).name

    def GetMediaId(self) -> Any:
        return self.path

    def GetClipProperty(self, key: Any) -> Any:
        return self.path if key == "File Path" else "1000"

    def GetAudioMapping(self) -> str:
        return json.dumps(
            dict(embedded_audio_channels=2, linked_audio={}, track_mapping={})
        )


class Timeline(FakeTimeline):
    def __init__(self, identity: str, name: str) -> None:
        super().__init__(identity, name)
        self.cfg = {
            "useCustomSettings": "0",
            "timelineFrameRate": "30",
            "timelineResolutionWidth": "1920",
            "timelineResolutionHeight": "1080",
            "timelineDropFrameTimecode": "0",
        }
        self.subtypes = ["mono"]
        self.start = 86400

    def GetSettings(self) -> Any:
        return dict(self.cfg)

    def GetSetting(self, key: Any = None) -> Any:
        return self.cfg if key is None else self.cfg[key]

    def SetSettings(self, values: Any) -> Any:
        self.cfg.update(values)
        return True

    def GetTrackSubType(self, kind: Any, index: Any) -> Any:
        return self.subtypes[index - 1]

    def DeleteTrack(self, kind: Any, index: Any) -> Any:
        assert not self.GetItemListInTrack(kind, index)
        assert self.track_counts[kind] > 1, "Never delete the last default track"
        self.track_counts[kind] -= 1
        if kind == "audio":
            self.subtypes.pop(index - 1)
        return True

    def AddTrack(self, kind: Any, subtype: Any = None) -> Any:
        self.track_counts[kind] += 1
        if kind == "audio":
            self.subtypes.append(subtype)
        return True

    def SetStartTimecode(self, tc: Any) -> Any:
        h, m, s, f = map(int, tc.split(":"))
        self.start = ((h * 60 + m) * 60 + s) * int(self.cfg["timelineFrameRate"]) + f
        return True

    def GetStartFrame(self) -> Any:
        return self.start

    def GetEndFrame(self) -> Any:
        return max([self.start] + [i.GetEnd(False) for i in self.items])

    def GetMarkers(self) -> Any:
        return self.markers


class Item(FakeTimelineItem):
    source: Any

    def GetSourceAudioChannelMapping(self) -> str:
        return getattr(
            self,
            "mapping",
            json.dumps(
                {
                    "track_mapping": {
                        "1": {"type": "Mono", "channel_idx": [1], "mute": False}
                    }
                }
            ),
        )

    def SetSourceAudioChannelMapping(self, mapping: str) -> bool:
        self.mapping = mapping
        return True

    def GetMediaPoolItem(self) -> Any:
        return self.source

    def GetProperty(self, key: Any = None) -> Any:
        return self.GetProperties() if key is None else self._properties.get(key)

    def GetProperties(self) -> dict[str, Any]:
        return dict(self._properties)

    def SetProperties(self, values: dict[str, Any]) -> bool:
        self._properties.update(values)
        return True


class Pool(FakeMediaPool):
    def __init__(self, project: Any) -> None:
        super().__init__(project)
        self.project = project
        self.sources: list[Any] = []
        self.append_calls = 0
        self.imports = 0
        self.creates = 0
        self.lost = False

    def GetClipList(self) -> Any:
        return self.sources

    def GetSubFolderList(self) -> Any:
        return []

    def GetRootFolder(self) -> Any:
        return self

    def ImportMedia(self, paths: Any) -> Any:
        self.imports += 1
        result = [Media(p) for p in paths]
        self.sources.extend(result)
        return result

    def CreateEmptyTimeline(self, name: Any) -> Any:
        self.creates += 1
        t = Timeline("new-" + str(self.creates), name)
        self.project.timelines.append(t)
        return t

    def AppendToTimeline(self, infos: Any) -> Any:
        self.append_calls += 1
        result = []
        for r in infos:
            n = r["endFrame"] - r["startFrame"]
            item = Item(
                "item-" + str(len(self.appended)),
                r["mediaPoolItem"].GetName(),
                timeline_start=r["recordFrame"],
                timeline_end=r["recordFrame"] + n,
                source_start=r["startFrame"],
                source_end=r["endFrame"],
                track_type="video" if r["mediaType"] == 1 else "audio",
                track_index=r["trackIndex"],
            )
            item.source = r["mediaPoolItem"]
            self.project.current_timeline.items.append(item)
            self.appended.append(r["mediaPoolItem"])
            result.append(item)
        if self.lost:
            raise RuntimeError("Lost native reply after append")
        return result


def native_fixture(tmp_path: Path) -> Any:
    native = FakeResolve()
    p: Any = native.project
    p.media_pool = Pool(p)
    p.GetSettings = lambda: {
        "timelineFrameRate": "30",
        "timelineResolutionWidth": "1920",
        "timelineResolutionHeight": "1080",
    }
    p.GetSetting = lambda key=None: (
        p.GetSettings() if key is None else p.GetSettings()[key]
    )
    old = Timeline("old", "Existing")
    p.timelines.append(old)
    p.current_timeline = old
    path = xml_file(tmp_path)
    plan = preview(str(path), "New 4K", [str(tmp_path)], (tmp_path,))
    args = dict(
        xml_path=str(path),
        name="New 4K",
        media_roots=[str(tmp_path)],
        plan_hash=plan["plan_hash"],
        expected_project_id=p.GetUniqueId(),
    )
    return native, args


def client_fixture(tmp_path: Path) -> Any:
    native, args = native_fixture(tmp_path)
    root = tmp_path / "runtime"
    directories = bridge.ensure_runtime_directories(root)
    bridge.atomic_write_json(
        directories["state"] / "media-policy.json",
        {"policy_version": "1.0", "allowed_roots": [str(tmp_path)]},
    )
    client = SDKCommandClient(
        root,
        "a" * 32,
        runtime_root=root,
        channel_factory=lambda op, timeout: Channel(native),
    )
    return native, args, client


def test_preview_source_ranges_gain_and_merged_markers(tmp_path: Path) -> None:
    path = xml_file(tmp_path)
    p = preview(str(path), "Explicit name", [str(tmp_path)], (tmp_path,))
    assert (p["fps"], p["width"], p["height"], p["start_frame"], p["frames"]) == (
        24,
        3840,
        2160,
        86400,
        48,
    )
    assert p["clips"][1]["gain_db"] == -2.8
    assert p["clips"][0]["source_in"] == 7 and p["clips"][0]["duration"] == 48
    assert p["markers"][0]["name"] == "Chapter\nReview"
    assert p == preview(str(path), "Explicit name", [str(tmp_path)], (tmp_path,))


@pytest.mark.parametrize(
    "old,new",
    [
        ("<ntsc>FALSE</ntsc>", "<ntsc>TRUE</ntsc>"),
        ("<out>55</out>", "<out>56</out>"),
        ("<start>0</start>", "<start>-1</start>"),
        ("<effectid>audiolevels</effectid>", "<effectid>speed</effectid>"),
        ("<clipitem>", "<clipitem><link/>"),
        ("<!DOCTYPE xmeml>", '<!DOCTYPE xmeml SYSTEM "file:///secret">'),
        ("<!DOCTYPE xmeml>", '<!DOCTYPE xmeml [<!ENTITY x "value">]>'),
        ("<sequence>", "<sequence><transitionitem/>"),
    ],
)
def test_unsupported_semantics_rejected_before_native_write(
    tmp_path: Path, old: Any, new: Any
) -> None:
    path = xml_file(tmp_path)
    path.write_text(path.read_text().replace(old, new))
    with pytest.raises(bridge.BridgeOperationError):
        preview(str(path), "New", [str(tmp_path)], (tmp_path,))


def test_unresolved_and_ambiguous_sources_are_structured(tmp_path: Path) -> None:
    path = xml_file(tmp_path)
    (tmp_path / "voice.wav").unlink()
    for number in range(3):
        if number:
            folder = tmp_path / str(number)
            folder.mkdir()
            (folder / "voice.wav").touch()
        if number == 1:
            assert preview(str(path), "New", [str(tmp_path)], (tmp_path,))["clips"][0][
                "path"
            ] == str(folder / "voice.wav")
        else:
            with pytest.raises(bridge.BridgeOperationError) as error:
                preview(str(path), "New", [str(tmp_path)], (tmp_path,))
            assert error.value.code == "XML_MEDIA_UNRESOLVED"
            assert (
                len(error.value.details["unresolved_media"][0]["candidates"]) == number
            )


def test_native_paths_with_repeated_backslashes_compare_without_rewriting() -> None:
    assert normalized_path(r"G:\\Videos\\clip.mp4") == normalized_path(
        "G:/Videos/clip.mp4"
    )


def test_canonical_sdk_assembly_and_replay_protect_old_timeline(tmp_path: Path) -> None:
    native, args, client = client_fixture(tmp_path)
    previous = native.project.current_timeline
    for kind, index in [("video", 1), ("audio", 1)]:
        item = Item(
            "protected-" + kind,
            "Original",
            timeline_start=86400,
            timeline_end=86496,
            source_start=9,
            source_end=104,
            track_type=kind,
            track_index=index,
        )
        item.source = Media(str(tmp_path / "original-source.mp4"))
        item.SetProperties(
            {"Pan": 17.0, "AudioVolume": -6.0, "AudioVolumeEnabled": True}
        )
        previous.items.append(item)
    previous.markers[12] = {"name": "Preserve original", "note": "Unchanged"}
    old = copy.deepcopy(snapshot(native.project.current_timeline))
    first = client.request(
        provider="resolve",
        action="import_xml_timeline",
        arguments=args,
        idempotency_key="original-key",
        create_backup=True,
    )
    second = client.request(
        provider="resolve",
        action="import_xml_timeline",
        arguments=args,
        idempotency_key="original-key",
        create_backup=True,
    )
    assert first == second
    assert first["timeline"]["settings"]["timelineResolutionWidth"] == "3840"
    assert first["timeline"]["tracks"][1]["subtype"] == "stereo"
    assert first["timeline"]["clips"][1]["gain_db"] == pytest.approx(-2.8)
    assert snapshot(native.project.current_timeline) == old
    assert (
        native.project.media_pool.imports == 1
        and native.project.media_pool.creates == 1
    )
    assert (
        native.project_manager.export_count == 1 and len(native.project.timelines) == 2
    )


@pytest.mark.parametrize("changed", ["project", "xml", "name"])
def test_changed_intent_refuses_before_creation(tmp_path: Path, changed: Any) -> None:
    native, args, client = client_fixture(tmp_path)
    if changed == "project":
        args["expected_project_id"] = "another-project"
    elif changed == "xml":
        Path(args["xml_path"]).write_text(
            Path(args["xml_path"]).read_text().replace("3840", "1920")
        )
    else:
        native.project.timelines[0]._name = "New 4K"
    with pytest.raises((RuntimeError, ValueError)):
        client.request(
            provider="resolve",
            action="import_xml_timeline",
            arguments=args,
            idempotency_key="key",
            create_backup=True,
        )
    assert (
        native.project.media_pool.creates == 0
        and native.project.media_pool.imports == 0
    )
    assert native.project_manager.export_count == 0


def test_unknown_native_write_never_creates_a_second_timeline(tmp_path: Path) -> None:
    native, args, client = client_fixture(tmp_path)
    native.project.media_pool.lost = True
    for _ in range(2):
        with pytest.raises((RuntimeError, ValueError)):
            client.request(
                provider="resolve",
                action="import_xml_timeline",
                arguments=args,
                idempotency_key="original-key",
                create_backup=True,
            )
    assert native.project.media_pool.creates == 1 and len(native.project.timelines) == 2
    journal = next((tmp_path / "runtime/state/xml-imports").glob("*.json"))
    assert json.loads(journal.read_text())["phase"] == "recovery_required"


@pytest.mark.parametrize("duration", [1, 500])
def test_resolve_212_exclusive_source_end(tmp_path: Path, duration: int) -> None:
    native, args, client = client_fixture(tmp_path)
    native.GetVersion = lambda: [21, 2, 0, 6, ""]
    path = Path(args["xml_path"])
    text = (
        path.read_text()
        .replace("48", str(duration))
        .replace("<out>55</out>", f"<out>{7 + duration}</out>")
    )
    path.write_text(text)
    args["plan_hash"] = preview(
        str(path), args["name"], args["media_roots"], (tmp_path,)
    )["plan_hash"]
    result = client.request(
        provider="resolve",
        action="import_xml_timeline",
        arguments=args,
        idempotency_key="one-original-key",
        create_backup=True,
    )
    for item in result["timeline"]["clips"]:
        assert item["source_in"] == 7
        assert item["source_end"] == 7 + duration
        assert item["duration"] == duration


def test_22_clip_4k60_stereo_import_crosses_batch_boundary(tmp_path: Path) -> None:
    import xml.etree.ElementTree as ET

    native, args, client = client_fixture(tmp_path)
    native.GetVersion = lambda: [21, 2, 0, 6, ""]
    path = Path(args["xml_path"])
    doc = ET.fromstring(path.read_bytes())
    seq = doc.find("sequence")
    assert seq is not None
    for rate in seq.findall(".//timebase"):
        rate.text = "60"

    def node(parent: ET.Element, tag: str) -> ET.Element:
        result = parent.find(tag)
        assert result is not None
        return result

    node(seq, "duration").text = "10980"
    node(seq, "timecode/frame").text = "216000"
    track = node(seq, "media/video/track")
    first = copy.deepcopy(track[0])
    track.clear()
    start = 0
    for duration in [500] + [480] * 20 + [880]:
        clip = copy.deepcopy(first)
        for key, value in dict(
            start=start, end=start + duration, **{"in": 36, "out": 36 + duration}
        ).items():
            node(clip, key).text = str(value)
        track.append(clip)
        start += duration
    audio = node(seq, "media/audio/track/clipitem")
    node(audio, "end").text = "10980"
    node(audio, "out").text = "10987"
    for marker in seq.findall("marker"):
        seq.remove(marker)
    for frame in range(10):
        marker = ET.SubElement(seq, "marker")
        ET.SubElement(marker, "in").text = str(frame * 500)
        ET.SubElement(marker, "name").text = str(frame)
    path.write_bytes(ET.tostring(doc, encoding="utf-8"))
    args["plan_hash"] = preview(
        str(path), args["name"], args["media_roots"], (tmp_path,)
    )["plan_hash"]
    previous = snapshot(native.project.current_timeline)
    result = client.request(
        provider="resolve",
        action="import_xml_timeline",
        arguments=args,
        idempotency_key="original-60fps-key",
        create_backup=True,
    )
    actual = result["timeline"]
    assert actual["start_frame"] == 216000 and actual["end_frame"] == 226980
    assert len(actual["clips"]) == 23 and len(actual["markers"]) == 10
    assert actual["clips"][0]["duration"] == 500
    assert actual["clips"][0]["source_end"] == 536
    assert actual["clips"][-1]["audio_mapping"]["track_mapping"]["1"] == {
        "type": "stereo",
        "channel_idx": [1, 2],
        "mute": False,
    }
    assert native.project.media_pool.append_calls == 3
    assert snapshot(native.project.current_timeline) == previous
    replay = client.request(
        provider="resolve",
        action="import_xml_timeline",
        arguments=args,
        idempotency_key="original-60fps-key",
        create_backup=True,
    )
    assert replay == result and native.project.media_pool.creates == 1


def test_mono_source_is_not_silently_treated_as_stereo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native, args, client = client_fixture(tmp_path)
    monkeypatch.setattr(
        Media,
        "GetAudioMapping",
        lambda self: json.dumps(
            {"embedded_audio_channels": 1, "track_mapping": {}, "linked_audio": {}}
        ),
    )
    with pytest.raises(RuntimeError, match="SDK write failed after dispatch"):
        client.request(
            provider="resolve",
            action="import_xml_timeline",
            arguments=args,
            idempotency_key="mono-refusal",
            create_backup=True,
        )
    assert native.project.media_pool.creates == 0


def test_ignored_stereo_route_is_not_reported_as_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native, args, client = client_fixture(tmp_path)
    monkeypatch.setattr(
        Item, "SetSourceAudioChannelMapping", lambda self, mapping: True
    )
    with pytest.raises(RuntimeError, match="SDK write failed after dispatch"):
        client.request(
            provider="resolve",
            action="import_xml_timeline",
            arguments=args,
            idempotency_key="ignored-stereo",
            create_backup=True,
        )
    journal = next((tmp_path / "runtime/state/xml-imports").glob("*.json"))
    assert (
        json.loads(journal.read_text())["error"]["code"]
        == "XML_AUDIO_MAPPING_UNVERIFIED"
    )


def test_recovery_snapshot_labels_audio_mapping_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native, _, _ = client_fixture(tmp_path)
    timeline = native.project.current_timeline
    item = Item("audio", "Old clip", track_type="audio", track_index=1)
    item.source = Media(str(tmp_path / "voice.wav"))
    timeline.items.append(item)
    monkeypatch.setattr(Item, "GetSourceAudioChannelMapping", None)
    assert (
        snapshot(timeline, require_audio_mapping=False)["clips"][0]["audio_mapping"]
        is None
    )
    with pytest.raises(RuntimeError, match="channel mapping is unavailable"):
        snapshot(timeline)


def test_no_backup_opt_out_in_contract(tmp_path: Path) -> None:
    native, args, client = client_fixture(tmp_path)
    with pytest.raises(Exception, match="create_backup"):
        client.request(
            provider="resolve",
            action="import_xml_timeline",
            arguments=args,
            idempotency_key="key",
            create_backup=False,
        )
    assert native.project.media_pool.creates == 0


def test_relocated_reference_does_not_stat_outside_roots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = xml_file(tmp_path)
    outside = tmp_path.parent / "outside-not-approved" / "voice.wav"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            (tmp_path / "voice.wav").as_uri(), outside.as_uri()
        ),
        encoding="utf-8",
    )
    original = Path.is_file

    def guarded(candidate: Path) -> bool:
        assert candidate != outside, "Do not stat unapproved stale XML references"
        return original(candidate)

    monkeypatch.setattr(Path, "is_file", guarded)
    result = preview(str(path), "New", [str(tmp_path)], (tmp_path,))
    assert result["clips"][0]["path"] == str(tmp_path / "voice.wav")


def test_unc_source_url_rejected_before_network_access(tmp_path: Path) -> None:
    path = xml_file(tmp_path)
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            (tmp_path / "voice.wav").as_uri(),
            "file://localhost//server/share/voice.wav",
        ),
        encoding="utf-8",
    )
    with pytest.raises(bridge.BridgeOperationError) as error:
        preview(str(path), "New", [str(tmp_path)], (tmp_path,))
    assert error.value.code == "XML_PATH_DENIED"


def test_conflicting_file_ids_are_not_silently_remapped(tmp_path: Path) -> None:
    path = xml_file(tmp_path)
    text = path.read_text(encoding="utf-8")
    position = text.rfind((tmp_path / "voice.wav").as_uri())
    text = text[:position] + text[position:].replace("voice.wav", "another.wav", 1)
    path.write_text(text, encoding="utf-8")
    with pytest.raises(bridge.BridgeOperationError) as error:
        preview(str(path), "New", [str(tmp_path)], (tmp_path,))
    assert error.value.code == "XML_FORMAT_UNSUPPORTED"


def test_ignored_native_gain_is_a_readback_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native, args, client = client_fixture(tmp_path)
    monkeypatch.setattr(Item, "SetProperties", lambda self, values: True)
    with pytest.raises(RuntimeError, match="SDK write failed after dispatch"):
        client.request(
            provider="resolve",
            action="import_xml_timeline",
            arguments=args,
            idempotency_key="key",
            create_backup=True,
        )
    assert native.project.media_pool.creates == 1
    assert native.project.current_timeline.GetUniqueId() == "old"
    journal = next((tmp_path / "runtime/state/xml-imports").glob("*.json"))
    assert (
        json.loads(journal.read_text(encoding="utf-8"))["error"]["code"]
        == "XML_READBACK_MISMATCH"
    )


def test_returned_existing_timeline_never_receives_new_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native, args, client = client_fixture(tmp_path)
    before = snapshot(native.project.current_timeline)
    monkeypatch.setattr(
        native.project.media_pool,
        "CreateEmptyTimeline",
        lambda name: native.project.current_timeline,
    )
    with pytest.raises(RuntimeError, match="SDK write failed after dispatch"):
        client.request(
            provider="resolve",
            action="import_xml_timeline",
            arguments=args,
            idempotency_key="key",
            create_backup=True,
        )
    assert snapshot(native.project.current_timeline) == before
    journal = next((tmp_path / "runtime/state/xml-imports").glob("*.json"))
    assert (
        json.loads(journal.read_text(encoding="utf-8"))["error"]["code"]
        == "XML_TARGET_NOT_NEW"
    )


def test_many_xml_clips_use_bounded_batches(tmp_path: Path) -> None:
    import xml.etree.ElementTree as ET

    native, args, client = client_fixture(tmp_path)
    path = Path(args["xml_path"])
    doc = ET.fromstring(path.read_bytes())
    sequence = doc.find("sequence")
    assert sequence is not None
    track = sequence.find("media/video/track")
    assert track is not None
    first = track.find("clipitem")
    assert first is not None
    track.remove(first)
    for index in range(61):
        clip = copy.deepcopy(first)
        start_node, end_node = clip.find("start"), clip.find("end")
        assert start_node is not None and end_node is not None
        start_node.text = str(index * 48)
        end_node.text = str((index + 1) * 48)
        track.append(clip)
    duration_node = sequence.find("duration")
    assert duration_node is not None
    duration_node.text = str(61 * 48)
    path.write_bytes(ET.tostring(doc, encoding="utf-8"))
    plan = preview(str(path), args["name"], args["media_roots"], (tmp_path,))
    args["plan_hash"] = plan["plan_hash"]
    result = client.request(
        provider="resolve",
        action="import_xml_timeline",
        arguments=args,
        idempotency_key="batch-key",
        create_backup=True,
    )
    assert len(result["timeline"]["clips"]) == 62
    assert native.project.media_pool.append_calls == 5
    assert native.project.media_pool.imports == 1


def test_utf16_cannot_bypass_entity_guard(tmp_path: Path) -> None:
    path = xml_file(tmp_path)
    value = path.read_text(encoding="utf-8").replace(
        "<!DOCTYPE xmeml>", '<!DOCTYPE xmeml [<!ENTITY hidden "payload">]>'
    )
    path.write_bytes(value.encode("utf-16"))
    with pytest.raises(bridge.BridgeOperationError) as error:
        preview(str(path), "New", [str(tmp_path)], (tmp_path,))
    assert error.value.code == "XML_FORMAT_UNSUPPORTED"


def test_ignored_selection_never_appends_to_existing_timeline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native, args, client = client_fixture(tmp_path)
    before = snapshot(native.project.current_timeline)
    monkeypatch.setattr(native.project, "SetCurrentTimeline", lambda timeline: True)
    with pytest.raises(RuntimeError, match="SDK write failed after dispatch"):
        client.request(
            provider="resolve",
            action="import_xml_timeline",
            arguments=args,
            idempotency_key="key",
            create_backup=True,
        )
    assert snapshot(native.project.current_timeline) == before
    assert native.project.media_pool.append_calls == 0
