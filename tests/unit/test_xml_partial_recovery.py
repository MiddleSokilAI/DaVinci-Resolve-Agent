"""Acknowledged partial failure is observable; unknown native writes stay owned."""

from __future__ import annotations

import asyncio
import hashlib
import json
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from mcp import Client
from test_import_retry import preset
from test_sdk_command_client import Channel, queued
from test_xml_import_mcp import fixture as xml_fixture

from agent.application import AgentApplication
from agent.client import FilesystemCommandClient
from agent.media import MediaPolicy
from mcp_server.automatic import AutomaticServer
from mcp_server.server import create_server
from providers.resolve import xml_partial_recovery as module
from providers.resolve.client import ResolveProviderClient
from providers.resolve.lua_editing import atomic_json
from providers.resolve.marker_transport import MarkerSlot
from providers.resolve.preset_channel import PresetSDKChannel
from providers.resolve.preset_envelope import HEADER
from providers.resolve.remote_sdk import RemoteSDK


def fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    worker, native, active, args = xml_fixture(tmp_path, monkeypatch)
    append = native.project.media_pool.AppendToTimeline

    def legacy_append(infos: list[dict[str, Any]]) -> Any:
        # Reproduce the old XML adapter's dispatched out-1, not a new retry.
        return append([{**item, "endFrame": item["endFrame"] - 1} for item in infos])

    monkeypatch.setattr(native.project.media_pool, "AppendToTimeline", legacy_append)
    path = queued(worker, "import_xml_timeline", args, "original-key")
    original = json.loads(path.read_text())
    with pytest.raises(RuntimeError, match="failed after dispatch"):
        worker.process(path)
    digest = hashlib.sha256(b"original-key").hexdigest()
    owner_path = (
        worker.profile.state_directory / "sdk-write-owners" / (digest + ".json")
    )
    owner = json.loads(owner_path.read_text())
    journal_path = worker.root / "state/xml-imports" / (digest + ".json")
    root = Path(active["runtime"])
    active["process"] = {"pid": 123, "creation_time": "test-token"}
    monkeypatch.setattr(module, "process_alive", lambda process: True)
    monkeypatch.setattr(module, "read_active", lambda profile: active)
    monkeypatch.setattr(
        worker.connection, "ensure", lambda **kw: pytest.fail("No bootstrap")
    )
    monkeypatch.setattr(
        worker, "_select_route", lambda active: pytest.fail("No route fallback")
    )
    operation = dict(
        id=UUID(owner["command_id"]).hex,
        action="import_xml_timeline",
        fingerprint=owner["fingerprint"],
        create_backup=True,
        allow_destructive=False,
        expires=int(
            datetime.fromisoformat(
                original["expires_at"].replace("Z", "+00:00")
            ).timestamp()
        ),
    )
    rpc_id, message_id = uuid4().hex, uuid4().hex
    call = {
        "kind": "call",
        "object": "pool",
        "method": "AppendToTimeline",
        "arguments": {"a": []},
    }
    raw = json.dumps(
        dict(operation=operation, call=call), ensure_ascii=True, separators=(",", ":")
    ).encode()
    reply: dict[str, Any] = dict(
        result=None, objects={}, error=None, request_hex=raw.hex()
    )
    trace = dict(
        session=active["session"],
        id=rpc_id,
        message_id=message_id,
        operation=operation,
        call=call,
        phase="completed",
        part=1,
        request_sha256=hashlib.sha256(raw).hexdigest(),
        response=reply,
        packet=dict(
            session=active["session"],
            id=message_id,
            action="ping",
            expires=operation["expires"],
            arguments={
                "sdk": {"id": rpc_id, "seq": 1, "count": 1, "data": raw.decode()}
            },
        ),
    )
    (root / "sdk-trace").mkdir()
    trace_path = root / "sdk-trace" / (rpc_id + ".json")
    atomic_json(trace_path, trace)
    for suffix in (".preset", ".ready.preset"):
        preset(root / ("sdk-" + rpc_id + suffix), active["session"], rpc_id, reply)

    class ReadOnlyChannel(Channel):
        def exchange(self, payload: dict[str, Any]) -> dict[str, Any]:
            assert payload["kind"] == "root" or payload["method"].startswith(
                ("Get", "Is")
            ), payload
            return super().exchange(payload)

    monkeypatch.setattr(
        worker,
        "_recovery_native",
        lambda active, command: RemoteSDK(ReadOnlyChannel(native)).root(),
    )
    return worker, native, active, owner_path, journal_path, trace_path


def recover(worker: Any, *, reconcile: bool = False) -> dict[str, Any]:
    path = queued(
        worker,
        "recover_xml_timeline_import",
        {"original_key": "original-key", "reconcile": reconcile},
        uuid4().hex,
    )
    worker.process(path)
    return dict(
        json.loads((worker.root / "responses" / path.name).read_text())["result"]
    )


def test_native_partial_read_then_terminal_failure_never_resumes_original(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, native, active, owner_path, journal_path, _ = fixture(tmp_path, monkeypatch)
    inputs = {
        p: p.read_bytes()
        for p in [
            owner_path,
            journal_path,
            worker.root / "state/sdk-operations" / owner_path.name,
        ]
    }
    partial = recover(worker)
    assert partial["native_verified"] is True and partial["native_writes_sent"] == 0
    assert partial["matches_plan"] is False and len(partial["timeline"]["clips"]) == 1
    assert (Path(active["runtime"]) / "inbox").exists()
    reconciled = recover(worker, reconcile=True)
    assert reconciled["state"] == "terminal_partial_failure"
    assert not (Path(active["runtime"]) / "inbox").exists()
    assert recover(worker, reconcile=True)["historical"] is True
    args = json.loads(journal_path.read_text())["plan"]
    original = json.loads(
        (worker.root / "failed" / (reconciled["command_id"] + ".json")).read_text()
    )
    replay_path = queued(
        worker, "import_xml_timeline", original["arguments"], "original-key"
    )
    worker.process(replay_path)
    response = json.loads((worker.root / "responses" / replay_path.name).read_text())
    assert (
        response["status"] == "error"
        and response["error"]["code"] == "XML_APPEND_UNCERTAIN"
    )
    assert native.project.media_pool.creates == 1
    assert native.project.media_pool.append_calls == 1
    assert native.project.current_timeline.GetUniqueId() == "old"
    assert args["name"] == "New 4K"
    for path, raw in inputs.items():
        assert path.read_bytes() == raw
    # Ordinary reads are released, while the original write stays historical.
    monkeypatch.setattr(worker.connection, "ensure", lambda **kwargs: active)
    monkeypatch.setattr(
        worker, "_select_route", lambda active: ("lua_marker_preset", active)
    )
    read_path = queued(
        worker, "list_timeline_items", {"timeline_id": "old"}, uuid4().hex
    )
    worker.process(read_path)
    response = json.loads((worker.root / "responses" / read_path.name).read_text())
    assert response["status"] == "success"
    assert native.project.media_pool.append_calls == 1


@pytest.mark.parametrize(
    "fault",
    [
        "unacknowledged",
        "bad-preset",
        "pending-packet",
        "wrong-generation",
        "other-owner",
        "changed-command",
        "duplicate-field",
        "wrong-project",
    ],
)
def test_missing_or_changed_evidence_never_releases_write_fence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    worker, native, active, owner_path, journal_path, trace_path = fixture(
        tmp_path, monkeypatch
    )
    trace = json.loads(trace_path.read_text())
    root = Path(active["runtime"])
    if fault == "unacknowledged":
        trace["phase"] = "uncertain"
        atomic_json(trace_path, trace)
    elif fault == "bad-preset":
        (root / ("sdk-" + trace["id"] + ".ready.preset")).write_bytes(b"wrong")
    elif fault == "pending-packet":
        (root / "sdk-rpc/inbox").mkdir(parents=True)
    elif fault == "wrong-generation":
        active["generation"] = uuid4().hex
    elif fault == "other-owner":
        atomic_json(owner_path.parent / ("a" * 64 + ".json"), {"phase": "uncertain"})
    elif fault == "changed-command":
        original = (
            worker.root
            / "failed"
            / (json.loads(owner_path.read_text())["command_id"] + ".json")
        )
        value = json.loads(original.read_text())
        value["arguments"]["name"] = "Not the original"
        atomic_json(original, value)
    elif fault == "duplicate-field":
        raw = journal_path.read_text()
        journal_path.write_text(raw[:-1] + ', "phase": "recovery_required"}')
    else:
        native.project._unique_id = "changed-project"
        monkeypatch.setattr(native.project, "GetUniqueId", lambda: "changed-project")
    with pytest.raises((RuntimeError, ValueError, KeyError)):
        recover(worker, reconcile=True)
    assert (root / "inbox").exists()
    assert not (
        worker.profile.state_directory / "xml-reconciled" / owner_path.name
    ).exists()
    assert native.project.media_pool.creates == 1


@pytest.mark.parametrize("missing_uuid", [True, False])
def test_acknowledged_failure_without_a_target_is_not_recreated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    missing_uuid: bool,
) -> None:
    worker, native, _, _, journal_path, _ = fixture(tmp_path, monkeypatch)
    if missing_uuid:
        journal = json.loads(journal_path.read_text())
        journal.pop("timeline_id")
        atomic_json(journal_path, journal)
    else:
        native.project.timelines = [native.project.timelines[0]]
    result = recover(worker, reconcile=True)
    assert result["observation"]["timeline"] is None
    assert result["observation"]["matches_plan"] is False
    assert (
        result["observation"]["verification_scope"] == "project_and_timeline_inventory"
    )
    assert result["state"] == "terminal_partial_failure"
    assert native.project.media_pool.creates == 1


def test_completed_ack_survives_normal_native_export_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, native, active, _, _, _ = fixture(tmp_path, monkeypatch)
    for path in Path(active["runtime"]).glob("sdk-*.preset"):
        path.unlink()
    assert recover(worker, reconcile=True)["state"] == "terminal_partial_failure"
    assert native.project.media_pool.append_calls == 1


def test_completed_trace_with_unbound_ack_remains_fenced(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, _, active, _, _, trace_path = fixture(tmp_path, monkeypatch)
    for path in Path(active["runtime"]).glob("sdk-*.preset"):
        path.unlink()
    trace = json.loads(trace_path.read_text())
    trace["response"]["request_hex"] = "00"
    atomic_json(trace_path, trace)
    with pytest.raises(RuntimeError, match="acknowledgement hash changed"):
        recover(worker, reconcile=True)
    assert (Path(active["runtime"]) / "inbox").exists()


def test_changed_evidence_invalidates_a_terminal_sidecar(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, _, _, owner_path, _, trace_path = fixture(tmp_path, monkeypatch)
    recover(worker, reconcile=True)
    trace_path.write_text(trace_path.read_text() + " ")
    with pytest.raises(RuntimeError, match="evidence changed"):
        module.terminal_failure(worker.profile, owner_path)


def test_archive_crash_recovers_without_replaying_native_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, native, _, owner_path, _, _ = fixture(tmp_path, monkeypatch)
    original = atomic_json

    def crash(path: Path, value: dict[str, Any]) -> None:
        raise OSError("lost host after archive")

    monkeypatch.setattr(module, "atomic_json", crash)
    with pytest.raises(OSError, match="lost host"):
        recover(worker, reconcile=True)
    monkeypatch.setattr(module, "atomic_json", original)
    assert recover(worker, reconcile=True)["state"] == "terminal_partial_failure"
    assert module.terminal_failure(worker.profile, owner_path) is not None
    assert native.project.media_pool.append_calls == 1


def test_actual_mcp_facade_reconciles_without_readiness_or_native_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, native, _, _, _, _ = fixture(tmp_path, monkeypatch)
    app = AgentApplication(
        resolve=ResolveProviderClient(FilesystemCommandClient(worker.root)),
        media_policy=MediaPolicy([tmp_path], worker.root),
    )
    server = AutomaticServer(worker.profile, start_worker=False)
    server.primary = create_server(app)

    async def no_bootstrap(**kwargs: Any) -> None:
        pytest.fail("Recovery must not activate readiness/bootstrap")

    monkeypatch.setattr(server, "_ready", no_bootstrap)

    def process_once() -> None:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            commands = list(worker.directories["commands"].glob("*.json"))
            if commands:
                worker.process(commands[0])
                return
            time.sleep(0.01)
        raise AssertionError("No queued recovery")

    async def exercise() -> None:
        async with Client(server) as client:
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(process_once)
                response = await client.call_tool(
                    "resolve_recover_xml_timeline_import",
                    {
                        "original_key": "original-key",
                        "reconcile": True,
                        "timeout_seconds": 20,
                    },
                )
                assert not response.is_error, response.structured_content
                assert (
                    response.structured_content["state"] == "terminal_partial_failure"
                )
                future.result(timeout=10)

    asyncio.run(exercise())
    assert native.project.media_pool.creates == 1
    assert native.project.media_pool.append_calls == 1


@pytest.mark.parametrize(
    "action,expired,allowed",
    [
        ("recover_xml_timeline_import", True, True),
        ("recover_subtitles_from_audio", True, True),
        ("create_subtitles_from_audio", True, False),
        ("recover_xml_timeline_import", False, False),
        ("import_xml_timeline", True, False),
        ("unknown", True, False),
    ],
)
def test_recovery_can_retire_only_its_expired_read_packet(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    expired: bool,
    allowed: bool,
) -> None:
    worker, _, active, _, _, _ = fixture(tmp_path, monkeypatch)
    root = Path(active["runtime"])
    name = ("DRA_TEMPLATE_" + active["session"]).encode("utf-16be")
    raw = struct.pack(">II", 2, len(name)) + name + b"fixture"
    (root / "sdk-template.preset").write_bytes(HEADER + b"\n" + raw.hex().encode())
    channel = PresetSDKChannel(root, active["session"], {})
    packet = dict(
        session=active["session"],
        id=uuid4().hex,
        action="ping",
        expires=int(time.time()) + (-30 if expired else 60),
    )
    MarkerSlot(channel.packets, packet, 4096).publish(time.monotonic() + 10)
    trace = root / "sdk-trace" / (uuid4().hex + ".json")
    record = dict(
        session=active["session"],
        message_id=packet["id"],
        packet=packet,
        operation={"action": action},
        phase="uncertain",
    )
    atomic_json(trace, record)
    if allowed:
        assert recover(worker)["native_verified"] is True
        assert not (channel.packets / "inbox").exists()
        assert json.loads(trace.read_text())["phase"] == "expired_read"
    else:
        with pytest.raises(RuntimeError, match="still pending"):
            recover(worker)
        assert (channel.packets / "inbox").exists()
        assert json.loads(trace.read_text()) == record
    assert (root / "inbox").exists()  # Original mutation remains owned.
