"""Automatic connection selection never replays an uncertain native operation."""

from __future__ import annotations

import asyncio
import json
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest

import mcp_server.automatic as facade
import providers.resolve.automatic_connection as module
from agent.client import FilesystemCommandClient
from agent.contracts import validate_contract
from mcp_server.automatic import AutomaticServer
from providers.resolve.automatic_connection import (
    AutomaticConnection,
    AutomaticConnectionError,
    wait_operation,
)
from providers.resolve.marker_supervisor import (
    OperationBusy,
    Profile,
    Supervisor,
    operation_lock,
)


def profile_at(tmp_path: Path, *, enabled: bool = True) -> Profile:
    root = tmp_path / "runtime"
    root.mkdir()
    return Profile(tmp_path / "profile.json", root, (), enabled=enabled)


def test_disabled_profile_never_inspects_or_launches_resolve(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = AutomaticConnection(profile_at(tmp_path, enabled=False))
    monkeypatch.setattr(
        type(connection.adapter), "inspect", lambda self: pytest.fail("inspected")
    )
    with pytest.raises(AutomaticConnectionError, match="DISABLED"):
        connection.ensure()


def test_live_process_and_sdk_session_need_no_foreground_or_ui(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = profile_at(tmp_path)
    native = profile.runtime_base / "native"
    native.mkdir()
    (native / "sdk-template.preset").touch()
    active = {"runtime": str(native), "phase": "connected", "process": {}}
    monkeypatch.setattr(module, "read_active", lambda profile: active)
    monkeypatch.setattr(module, "process_alive", lambda process: True)
    connection = AutomaticConnection(profile)
    monkeypatch.setattr(
        type(connection.adapter), "inspect", lambda self: pytest.fail("UI used")
    )
    assert connection.ensure() is active


@pytest.mark.parametrize("code", [
    "BACKGROUND_FOCUS_CHANGED", "BACKGROUND_SCRIPT_ACTION_UNAVAILABLE",
])
def test_background_refusal_never_rotates_or_reinspects_ui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str,
) -> None:
    active = {"phase": "recovery_required", "last_error": code, "process": {}}
    monkeypatch.setattr(module, "read_active", lambda profile: active)
    monkeypatch.setattr(module, "process_alive", lambda process: True)
    connection = AutomaticConnection(profile_at(tmp_path))
    monkeypatch.setattr(
        type(connection.adapter), "inspect", lambda self: pytest.fail("UI retried")
    )
    with pytest.raises(AutomaticConnectionError, match=code):
        connection.ensure()
    assert active == {"phase": "recovery_required", "last_error": code, "process": {}}


@pytest.mark.parametrize("refusal", [None, "PREVIOUS_SDK_WRITE_REQUIRES_RECOVERY"])
def test_new_hidden_bootstrap_revision_reaches_supervisor_without_open_or_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: str | None,
) -> None:
    profile = profile_at(tmp_path)
    native = profile.runtime_base / "native"
    native.mkdir()
    process = {"pid": 123, "creation_time": "456", "executable_path": "Resolve.exe"}
    active = {
        "phase": "recovery_required",
        "last_error": "BACKGROUND_SCRIPT_ACTION_UNAVAILABLE",
        "dispatch_started": False, "last_native_project": None,
        "last_native_verified_at": None, "process": process, "runtime": str(native),
    }
    monkeypatch.setattr(module, "read_active", lambda profile: active)
    monkeypatch.setattr(module, "process_alive", lambda process: True)
    connection = AutomaticConnection(profile)
    monkeypatch.setattr(
        type(connection.adapter), "hidden_script_revision", lambda self: "a" * 64,
    )
    monkeypatch.setattr(
        type(connection.adapter), "inspect",
        lambda self: {"state": "project_window", "eligible": True, "process": process},
    )
    monkeypatch.setattr(
        type(connection), "_open", lambda *args: pytest.fail("Project reopened"),
    )
    monkeypatch.setattr(
        subprocess, "Popen", lambda *args, **kw: pytest.fail("Resolve launched"),
    )
    calls = 0

    def tick(self: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if refusal:
            return {"phase": "recovery_required", "reason": refusal}
        (native / "sdk-template.preset").touch()
        active["phase"] = "connected"
        return {"phase": "connected"}

    monkeypatch.setattr(Supervisor, "tick", tick)
    if refusal:
        with pytest.raises(AutomaticConnectionError, match=refusal):
            connection.ensure(timeout=2, allow_project_open=False)
    else:
        assert connection.ensure(timeout=2, allow_project_open=False) is active
    assert calls == 1


def test_background_refusal_of_exited_process_reaches_normal_inspection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from providers.resolve.windows_bootstrap import WindowsBootstrapError

    active = {"phase": "recovery_required", "last_error": "BACKGROUND_FOCUS_CHANGED",
              "process": {}}
    monkeypatch.setattr(module, "read_active", lambda profile: active)
    monkeypatch.setattr(module, "process_alive", lambda process: False)
    connection = AutomaticConnection(profile_at(tmp_path))

    def inspect(self: Any) -> dict[str, Any]:
        raise WindowsBootstrapError("WRONG_PROCESS")

    monkeypatch.setattr(type(connection.adapter), "inspect", inspect)
    with pytest.raises(WindowsBootstrapError, match="WRONG_PROCESS"):
        connection.ensure()


@pytest.mark.parametrize("code,uncertain,retry", [
    ("DRIVER_FAILURE", False, True), ("TIMEOUT", False, True),
    ("DRIVER_FAILURE", True, False), ("WRONG_PROCESS", False, False),
])
def test_only_transient_read_only_inspection_is_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    code: str, uncertain: bool, retry: bool,
) -> None:
    from providers.resolve.windows_bootstrap import WindowsBootstrapError

    profile = profile_at(tmp_path)
    native = profile.runtime_base / "native"
    native.mkdir()
    (native / "sdk-template.preset").touch()
    active = {"runtime": str(native), "phase": "connected", "process": {}}
    selected: dict[str, Any] = {"active": None}
    monkeypatch.setattr(module, "read_active", lambda profile: selected["active"])
    monkeypatch.setattr(module, "process_alive", lambda process: True)
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    connection = AutomaticConnection(profile)
    calls = 0

    def inspect(self: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise WindowsBootstrapError(code, uncertain=uncertain)
        selected["active"] = active
        return {"state": "window_unavailable"}

    monkeypatch.setattr(type(connection.adapter), "inspect", inspect)
    if retry:
        assert connection.ensure() is active
        assert calls == 2
    else:
        with pytest.raises(WindowsBootstrapError):
            connection.ensure()
        assert calls == 1


def test_wait_retries_lock_acquisition_but_never_its_body(tmp_path: Path) -> None:
    profile = profile_at(tmp_path)
    release = threading.Event()
    held = threading.Event()

    def holder() -> None:
        with operation_lock(profile):
            held.set()
            release.wait(2)

    thread = threading.Thread(target=holder)
    thread.start()
    assert held.wait(2)
    timer = threading.Timer(0.05, release.set)
    timer.start()
    count = 0
    try:
        with pytest.raises(OperationBusy, match="body"), wait_operation(profile, 1):
            count += 1
            raise OperationBusy("body")
    finally:
        release.set()
        thread.join()
        timer.join()
    assert count == 1


def test_catalogue_and_unverified_capabilities_do_not_bootstrap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = AutomaticServer(profile_at(tmp_path, enabled=False), start_worker=False)

    async def forbidden() -> None:
        pytest.fail("Native bootstrap during discovery")

    monkeypatch.setattr(server, "_ready", forbidden)

    async def scenario() -> None:
        tools = await server.list_tools()
        assert len(tools) == len({tool.name for tool in tools}) == 160
        opener = next(
            tool for tool in tools if tool.name == "resolve_free_open_project"
        )
        assert "confirm_reconcile_export_preflight" in opener.input_schema["properties"]
        for tool in tools:
            if tool.name in {
                "resolve_prepare_render_job", "resolve_lua_prepare_render",
                "resolve_verify_render_output",
            }:
                assert "output_directory" in tool.input_schema["properties"]
        assert {
            "resolve_create_project",
            "sync_screen_and_webcam",
            "resolve_lua_native_audio",
        } <= {tool.name for tool in tools}
        result = await server.call_tool("video_agent_capabilities", {})
        report = result.structured_content
        validate_contract("workflow-capabilities", report)
        assert report["backend"] == "auto"
        assert not any(
            row["available"] for row in report["workflows"] if row["scope"] == "resolve"
        )

    asyncio.run(scenario())


@pytest.mark.parametrize("name", [
    "resolve_prepare_render_job", "resolve_lua_prepare_render",
    "resolve_verify_render_output",
])
def test_invalid_export_parent_does_not_bootstrap_resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str,
) -> None:
    server = AutomaticServer(profile_at(tmp_path, enabled=False), start_worker=False)

    async def forbidden() -> None:
        pytest.fail("Invalid export parent started native connection")

    monkeypatch.setattr(server, "_ready", forbidden)
    monkeypatch.setattr(
        type(server.connection), "ensure",
        lambda *args, **kwargs: pytest.fail("Invalid export parent started Resolve"),
    )
    args: dict[str, Any] = {"output_directory": "relative"}
    if name == "resolve_prepare_render_job":
        args["custom_name"] = "Review"
    elif name == "resolve_verify_render_output":
        args["job_id"] = "job-1"
    else:
        args.update(timeline_name="Review", expected_project_id="project",
                    idempotency_key="invalid", confirm=True)
    result = asyncio.run(server.call_tool(name, args))
    assert result.is_error
    assert "INVALID_ARGUMENTS" in result.content[0].text


def test_disabled_connection_still_returns_truthful_capability_report(
    tmp_path: Path,
) -> None:
    server = AutomaticServer(profile_at(tmp_path, enabled=False), start_worker=False)
    result = asyncio.run(
        server.call_tool(
            "video_agent_capabilities",
            {
                "verify_connection": True,
            },
        )
    )
    report = result.structured_content
    assert report["connected"] is False
    assert report["evidence"] == "AUTOMATIC_CONNECTION_DISABLED"
    assert any(
        row["available"] for row in report["workflows"] if row["scope"] == "local"
    )


def test_native_call_bootstraps_before_creating_command_and_runs_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = AutomaticServer(profile_at(tmp_path, enabled=False), start_worker=False)
    events: list[Any] = []

    async def ready() -> None:
        events.append("connected")

    async def call(name: str, args: dict[str, Any], context: Any = None) -> Any:
        events.append((name, args))
        return "native response"

    monkeypatch.setattr(server, "_ready", ready)
    monkeypatch.setattr(server.primary, "call_tool", call)
    args = {"name": "New timeline", "confirm_create": True}
    assert (
        asyncio.run(server.call_tool("resolve_create_timeline", args))
        == "native response"
    )
    assert events == ["connected", ("resolve_create_timeline", args)]


def test_existing_opt_out_profile_is_not_overwritten(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = profile_at(tmp_path, enabled=False)
    data = {
        "schema": 1,
        "enabled": False,
        "runtime_base": str(profile.runtime_base),
        "media_roots": [],
    }
    profile.path.write_text(json.dumps(data))
    monkeypatch.setattr(facade, "runtime_directory", lambda: profile.runtime_base)
    before = profile.path.read_bytes()
    assert facade.default_profile(profile.path).enabled is False
    assert profile.path.read_bytes() == before


def test_automatic_facade_preserves_workflow_audit_in_its_runtime(
    tmp_path: Path,
) -> None:
    profile = profile_at(tmp_path, enabled=False)
    server = AutomaticServer(profile, start_worker=False)
    result = asyncio.run(server.call_tool("list_editing_recipes", {}))
    assert not result.is_error
    records = list((profile.runtime_base / "logs/workflow").glob("*.json"))
    assert len(records) == 1
    record = json.loads(records[0].read_text())
    assert record["operation"] == "list_editing_recipes"
    assert record["status"] == "success"


def test_external_sdk_can_connect_without_the_optional_lua_sdk_channel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = profile_at(tmp_path)
    native = profile.runtime_base / "native"
    native.mkdir()
    (native / "session.json").write_text(json.dumps({"sdk_proxy": {"version": 1}}))
    active = {"runtime": str(native), "phase": "connected", "process": {}}
    monkeypatch.setattr(module, "read_active", lambda profile: active)
    monkeypatch.setattr(module, "process_alive", lambda process: True)
    connection = AutomaticConnection(profile)
    assert connection.ensure(require_sdk_channel=False) is active
    with pytest.raises(AutomaticConnectionError, match="SDK_CHANNEL_UNAVAILABLE"):
        connection.ensure()


def test_legacy_native_tools_do_not_depend_on_the_primary_sdk_queue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = AutomaticServer(profile_at(tmp_path, enabled=False), start_worker=False)
    monkeypatch.setattr(server.connection, "ensure", lambda **kwargs: {})

    async def forbidden() -> None:
        pytest.fail("Primary SDK was required for a legacy marker tool")

    async def native(*args: Any) -> Any:
        return "native marker result"

    monkeypatch.setattr(server, "_ready", forbidden)
    monkeypatch.setattr(server.marker, "call_tool", native)
    assert (
        asyncio.run(server.call_tool("resolve_lua_get_project", {}))
        == "native marker result"
    )


def test_media_policy_is_published_to_the_selected_profile_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent.media as media

    profile = profile_at(tmp_path, enabled=False)
    clip = tmp_path / "clip.wav"
    clip.write_bytes(b"test media")
    monkeypatch.setattr(media, "load_config", lambda path: {
        "media": {"allowed_roots": [str(tmp_path)]},
    })
    monkeypatch.setattr(media, "runtime_directory", lambda: tmp_path / "wrong-runtime")
    server = AutomaticServer(profile, start_worker=False)

    async def ready() -> None:
        pass

    def request(self: Any, **kwargs: Any) -> dict[str, Any]:
        assert kwargs["action"] == "import_media"
        policy = json.loads(
            (profile.runtime_base / "state/media-policy.json").read_text()
        )
        assert str(tmp_path.resolve()) in policy["allowed_roots"]
        return {"imported_count": 1}

    monkeypatch.setattr(server, "_ready", ready)
    monkeypatch.setattr(FilesystemCommandClient, "request", request)
    result = asyncio.run(
        server.call_tool("resolve_import_media", {"paths": [str(clip)]})
    )
    assert not result.is_error
    assert not (tmp_path / "wrong-runtime/state/media-policy.json").exists()


@pytest.mark.parametrize("name,arguments", [
    ("resolve_nonexistent", {}),
    ("resolve_create_timeline", {}),
    ("video_agent_capabilities", {"verify_connection": "true"}),
])
def test_invalid_calls_do_not_bootstrap_resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    name: str, arguments: dict[str, Any],
) -> None:
    server = AutomaticServer(profile_at(tmp_path, enabled=False), start_worker=False)

    async def forbidden() -> None:
        pytest.fail("Invalid request launched native connection")

    monkeypatch.setattr(server, "_ready", forbidden)
    result = asyncio.run(server.call_tool(name, arguments))
    assert result.is_error
