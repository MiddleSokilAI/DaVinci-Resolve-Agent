"""SDK utility calls keep their exact target and never touch desktop input."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest
from mcp import Client
from test_project_close_lua_sdk import LuaChannel
from test_xml_timeline import Item, Media, Timeline, client_fixture

from agent.application import AgentApplication
from bridges.resolve import ResolveBridge as bridge
from bridges.resolve.SDKCapabilities import augment_sdk_state
from mcp_server.server import create_server
from providers.resolve.background_operations import validate
from providers.resolve.remote_sdk import NativeSDKError, RemoteSDK


@pytest.mark.parametrize(
    "action", ["save_project", "export_project_backup", "prepare_timeline_review"]
)
def test_background_utilities_are_backed_up_and_replay_without_native_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    native, _, client = client_fixture(tmp_path)
    old = native.project.current_timeline
    target = Timeline("exact-target", "Review")
    native.project.timelines.append(target)
    args = {"expected_project_id": native.project.GetUniqueId()}
    if action == "prepare_timeline_review":
        args["timeline_id"] = target.GetUniqueId()
    monkeypatch.setattr(
        native, "OpenPage", lambda *args: pytest.fail("No page/focus changes")
    )
    first = client.request(
        provider="resolve",
        action=action,
        arguments=args,
        idempotency_key="utility-key",
        create_backup=True,
    )
    assert first["desktop_control_used"] is False and first["saved"] is True
    assert Path(first["backup_path"]).is_file()
    if action == "prepare_timeline_review":
        assert native.project.current_timeline is target
        assert target.GetCurrentTimecode() == "00:48:00:00"  # start=86400 at 30 FPS
        assert first["playback_started"] is False
    else:
        assert native.project.current_timeline is old
    monkeypatch.setattr(
        native.project_manager, "SaveProject", lambda: pytest.fail("No replayed save")
    )
    assert (
        client.request(
            provider="resolve",
            action=action,
            arguments=args,
            idempotency_key="utility-key",
            create_backup=True,
        )
        == first
    )
    assert native.project_manager.export_count == 1


def test_channel_inspection_does_not_select_or_rewrite_media(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native, _, client = client_fixture(tmp_path)
    target = Timeline("exact-target", "Channels")
    native.project.timelines.append(target)
    item = Item(
        "audio-id",
        "Stereo source",
        timeline_start=86400,
        timeline_end=86448,
        source_start=0,
        source_end=47,
        track_type="audio",
        track_index=1,
    )
    item.source = Media(str(tmp_path / "source.wav"))
    item.SetSourceAudioChannelMapping(
        json.dumps(
            {
                "track_mapping": {
                    "1": {"type": "Stereo", "channel_idx": [1, 2], "mute": False}
                }
            }
        )
    )
    target.items.append(item)
    monkeypatch.setattr(
        native.project, "SetCurrentTimeline", lambda *a: pytest.fail("No selection")
    )
    monkeypatch.setattr(
        item,
        "SetSourceAudioChannelMapping",
        lambda *a: pytest.fail("No channel writes"),
    )
    result = client.request(
        provider="resolve",
        action="get_audio_channel_mapping",
        arguments={
            "expected_project_id": native.project.GetUniqueId(),
            "timeline_id": target.GetUniqueId(),
        },
    )
    assert result["native_writes_sent"] == 0
    assert result["tracks"][0]["clips"][0]["mapping"]["track_mapping"]["1"][
        "channel_idx"
    ] == [1, 2]
    assert native.project_manager.export_count == 0


@pytest.mark.parametrize(
    "action", ["save_project", "export_project_backup", "prepare_timeline_review"]
)
def test_wrong_project_refuses_before_save_or_backup(
    tmp_path: Path, action: str
) -> None:
    native, _, client = client_fixture(tmp_path)
    args = dict(expected_project_id="wrong-project")
    if action == "prepare_timeline_review":
        args["timeline_id"] = "old"
    with pytest.raises(RuntimeError, match="exact reviewed project"):
        client.request(
            provider="resolve",
            action=action,
            arguments=args,
            idempotency_key="wrong-context",
            create_backup=True,
        )
    assert native.project_manager.export_count == 0


@pytest.mark.parametrize(
    "arguments",
    [
        {"expected_project_id": "p", "focus": True},
        {"expected_project_id": " p "},
        {"expected_project_id": True},
        {"expected_project_id": "p", "script": "code"},
    ],
)
def test_no_focus_or_script_escape_in_background_contract(
    arguments: dict[str, Any],
) -> None:
    with pytest.raises(ValueError):
        validate("save_project", arguments)


def test_mcp_utilities_expose_fixed_arguments_and_structured_errors() -> None:
    class App(AgentApplication):
        def resolve_background_operation(
            self,
            action: str,
            arguments: dict[str, Any],
            *,
            idempotency_key: str | None = None,
            timeout_seconds: float = 60,
        ) -> dict[str, Any]:
            validate(action, arguments)
            return dict(action=action, arguments=arguments, key=idempotency_key)

    async def exercise() -> None:
        async with Client(create_server(App())) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            names = {
                "resolve_save_project",
                "resolve_export_project_backup",
                "resolve_prepare_timeline_review",
                "resolve_get_audio_channel_mapping",
                "resolve_recover_xml_timeline_import",
            }
            assert names <= tools.keys()
            annotations = tools["resolve_get_audio_channel_mapping"].annotations
            assert annotations is not None and annotations.read_only_hint is True
            response = await client.call_tool(
                "resolve_save_project",
                {"expected_project_id": "project", "idempotency_key": "same-key"},
            )
            assert not response.is_error
            assert response.structured_content["key"] == "same-key"
            recovery = await client.call_tool(
                "resolve_recover_xml_timeline_import",
                {"original_key": "original", "reconcile": False},
            )
            assert (
                recovery.structured_content["arguments"]["original_key"] == "original"
            )

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "action", ["recover_xml_timeline_import", "get_audio_channel_mapping",
               "recover_subtitles_from_audio"]
)
def test_actual_lua_read_scopes_cannot_save_export_or_remap_audio(
    tmp_path: Path,
    action: str,
) -> None:
    channel = LuaChannel(
        tmp_path,
        dict(
            id="a" * 32,
            fingerprint="b" * 64,
            action=action,
            create_backup=False,
            allow_destructive=False,
            expires=int(time.time()) + 60,
        ),
    )
    channel.lua.execute("""
        function api:GetSourceAudioChannelMapping() return '{"track_mapping":{}}' end
        function api:SetSourceAudioChannelMapping(value)
            error('MUST_NOT_REACH_NATIVE_WRITE')
        end
    """)
    native = RemoteSDK(channel).root()
    assert json.loads(native.GetSourceAudioChannelMapping()) == {"track_mapping": {}}
    with pytest.raises(NativeSDKError, match="SDK_WRITE_NOT_AUTHORIZED"):
        native.SetSourceAudioChannelMapping("{}")
    manager = native.GetProjectManager()
    with pytest.raises(NativeSDKError, match="SDK_WRITE_NOT_AUTHORIZED"):
        manager.SaveProject()
    with pytest.raises(NativeSDKError, match="SDK_BACKUP_NOT_AUTHORIZED"):
        manager.ExportProject("project", str(tmp_path / "backup.drp"), False)
    assert channel.lua.globals().api.saves == 0


@pytest.mark.parametrize(
    "transport,available", [("lua_marker_preset", True), ("python_sdk", False)]
)
def test_recovery_capability_reports_its_actual_proof_transport(
    tmp_path: Path,
    transport: str,
    available: bool,
) -> None:
    native, _, _ = client_fixture(tmp_path)
    state = bridge.collect_bridge_state(native)
    augment_sdk_state(state, native, tmp_path, transport=transport)
    assert state["capabilities"]["timeline.xml_recovery"] is available
