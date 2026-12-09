"""Actual MCP facade -> command queue -> SDK worker, with no native application."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from mcp import Client
from test_sdk_command_client import queued, setup_worker
from test_xml_timeline import native_fixture

from agent.application import AgentApplication
from agent.client import FilesystemCommandClient
from agent.media import MediaPolicy
from mcp_server.automatic import AutomaticServer
from mcp_server.server import create_server
from providers.resolve.lua_editing import atomic_json
from providers.resolve.marker_transport import MarkerSlot


def fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    worker, native, active = setup_worker(tmp_path, monkeypatch)
    model, args = native_fixture(tmp_path)
    native.__dict__.update(model.__dict__)
    atomic_json(
        worker.root / "state/media-policy.json",
        {"policy_version": "1.0", "allowed_roots": [str(tmp_path)]},
    )
    monkeypatch.setattr(
        "agent.resolve_watch.start_hidden",
        lambda p: pytest.fail("Never start a native watcher in tests"),
    )
    return worker, native, active, args


def test_worker_terminal_replay_before_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, native, active, args = fixture(tmp_path, monkeypatch)
    worker.process(queued(worker, "import_xml_timeline", args, "original"))
    monkeypatch.setattr(
        worker.connection,
        "ensure",
        lambda **kw: pytest.fail("No readiness after success"),
    )
    worker.process(queued(worker, "import_xml_timeline", args, "original"))
    assert native.project.media_pool.creates == 1
    assert native.project.media_pool.imports == 1


def test_fully_verified_lost_host_result_recovers_without_native_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, native, active, args = fixture(tmp_path, monkeypatch)
    worker.process(queued(worker, "import_xml_timeline", args, "original"))
    key = hashlib.sha256(b"original").hexdigest()
    path = worker.profile.state_directory / "sdk-write-owners" / (key + ".json")
    owner = json.loads(path.read_text())
    owner["phase"] = "uncertain"
    atomic_json(path, owner)
    slot = MarkerSlot(
        Path(active["runtime"]),
        {
            "session": active["session"],
            "id": owner["command_id"].replace("-", ""),
            "action": "sdk_operation",
            "expires": int(time.time()) + 60,
        },
        4096,
    )
    slot.publish(time.monotonic() + 10)
    monkeypatch.setattr(
        worker.connection,
        "ensure",
        lambda **kw: pytest.fail("Recovery must not reconnect"),
    )
    worker.process(queued(worker, "import_xml_timeline", args, "original"))
    assert json.loads(path.read_text())["phase"] == "completed"
    assert native.project.media_pool.creates == 1
    assert not (Path(active["runtime"]) / "inbox").exists()


def test_unknown_append_blocks_original_and_new_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, native, active, args = fixture(tmp_path, monkeypatch)
    native.project.media_pool.lost = True
    with pytest.raises(RuntimeError, match="Lost native reply"):
        worker.process(queued(worker, "import_xml_timeline", args, "original"))
    for key in ("original", "replacement-is-forbidden"):
        with pytest.raises(RuntimeError, match="REQUIRES_RECOVERY"):
            worker.process(queued(worker, "import_xml_timeline", args, key))
    assert native.project.media_pool.creates == 1


def test_full_mcp_preview_apply_replay_and_offline_inspection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, native, active, args = fixture(tmp_path, monkeypatch)
    from providers.resolve.client import ResolveProviderClient

    app = AgentApplication(
        resolve=ResolveProviderClient(FilesystemCommandClient(worker.root)),
        media_policy=MediaPolicy([tmp_path], worker.root),
    )
    server = AutomaticServer(worker.profile, start_worker=False)
    server.primary = create_server(app)

    async def no_bootstrap(**kw: Any) -> None:
        pytest.fail("Offline preview/inspection/replay must not bootstrap")

    monkeypatch.setattr(server, "_ready", no_bootstrap)

    def process_once() -> None:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            commands = list(worker.directories["commands"].glob("*.json"))
            if commands:
                try:
                    worker.process(commands[0])
                except Exception as error:
                    worker._error(commands[0], "TEST_NATIVE_FAILURE", str(error))
                    raise
                return
            time.sleep(0.01)
        raise AssertionError("No canonical command received")

    async def exercise() -> None:
        async with Client(server) as client:
            tools = (await client.list_tools()).tools
            names = {t.name for t in tools}
            assert {
                "resolve_preview_xml_timeline",
                "resolve_import_xml_timeline",
                "resolve_inspect_xml_timeline_import",
            } <= names
            result = await client.call_tool(
                "resolve_preview_xml_timeline",
                {k: args[k] for k in ["xml_path", "name", "media_roots"]},
            )
            assert (
                not result.is_error
                and result.structured_content["plan_hash"] == args["plan_hash"]
            )

            # Model only native readiness for the initial, unknown key.
            async def ready(**kw: Any) -> None:
                return None

            monkeypatch.setattr(server, "_ready", ready)
            with ThreadPoolExecutor(max_workers=1) as pool:
                for index in range(2):
                    if index:
                        monkeypatch.setattr(server, "_ready", no_bootstrap)
                    future = pool.submit(process_once)
                    imported = await client.call_tool(
                        "resolve_import_xml_timeline",
                        {
                            **args,
                            "idempotency_key": "original",
                            "confirm_import": True,
                            "timeout_seconds": 20,
                        },
                    )
                    assert not imported.is_error, imported.structured_content
                    future.result(timeout=10)
            inspection = await client.call_tool(
                "resolve_inspect_xml_timeline_import", {"idempotency_key": "original"}
            )
            assert inspection.structured_content["state"] == "verified"
            assert inspection.structured_content["native_verified"] is False
            Path(tmp_path / "voice.wav").unlink()
            error = await client.call_tool(
                "resolve_preview_xml_timeline",
                {k: args[k] for k in ["xml_path", "name", "media_roots"]},
            )
            assert error.is_error
            assert error.structured_content["code"] == "XML_MEDIA_UNRESOLVED"
            assert error.structured_content["details"]["unresolved_media"]

    asyncio.run(exercise())
    assert (
        native.project.media_pool.creates == 1
        and native.project.media_pool.imports == 1
    )
