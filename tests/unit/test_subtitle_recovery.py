"""Managed auto-caption recovery with a simulated SDK and real durable records."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from mcp import Client
from test_import_retry import preset
from test_sdk_command_client import Channel, queued, setup_worker

from agent.client import CommandTimeoutError
from bridges.resolve import ResolveBridge as bridge
from mcp_server.automatic import AutomaticServer
from mcp_server.server import create_server
from providers.resolve import subtitle_recovery as module
from providers.resolve.lua_editing import atomic_json
from providers.resolve.marker_transport import MarkerSlot
from providers.resolve.render_process_recovery import _archive
from providers.resolve.sdk_api import SDK_CONSTANTS
from providers.resolve.windows_bootstrap import _official_executable

KEY = "caption-key"
ACTION = "create_subtitles_from_audio"
RECOVER = "recover_subtitles_from_audio"


def fixture(tmp_path: Path, mp: pytest.MonkeyPatch, mode: str = "timeout") -> Any:
    worker, native, active = setup_worker(tmp_path, mp)
    timeline = native.project.media_pool.CreateEmptyTimeline("Caption test")
    native.project.current_timeline = timeline
    root = Path(active["runtime"])
    active.update(
        schema=1,
        dispatch_started=True,
        process=dict(
            pid=123,
            creation_time="638999000000000000",
            executable_path=_official_executable(),
            window_handle=456,
            window_title="DaVinci Resolve - Original",
            window_state="normal",
            project_name_hint="Original",
        ),
    )
    generations = worker.profile.state_directory / "generations"
    generations.mkdir()
    atomic_json(generations / (active["generation"] + ".json"), active)
    mp.setattr(module, "read_active", lambda profile: active)
    mp.setattr(module, "process_alive", lambda p: mode == "declined")

    def exited(process: Any) -> dict[str, Any]:
        assert process == active["process"]
        return {"state": "original_pid_absent", "original_process": process}

    mp.setattr(module, "_process_exit_proof", exited)
    import providers.resolve.sdk_worker as worker_module
    from providers.resolve.sdk_command_client import SDKCommandClient

    calls = []
    traces = {}
    args = {"timeline_id": timeline.GetUniqueId(), "confirm_create": True}

    class TracingChannel(Channel):
        def exchange(self, payload: dict[str, Any]) -> dict[str, Any]:
            name = payload.get("method", "root")
            calls.append(name)
            if name == "CreateSubtitlesFromAudio" and mode == "declined":
                reply: dict[str, Any] = {"result": False, "objects": {}}
            else:
                reply = super().exchange(payload)
            if name == "root":
                defs = reply["objects"]

                def cache(obj: Any, method: str, target: Any) -> None:
                    defs[str(id(obj))]["cache"] = [
                        dict(
                            method=method, arguments={"a": []}, result=self.pack(target)
                        )
                    ]

                defs[str(id(native))]["properties"] = {
                    k: getattr(native, k) for k in SDK_CONSTANTS
                }
                cache(native, "GetProjectManager", native.project_manager)
                cache(native.project_manager, "GetCurrentProject", native.project)
                cache(native.project, "GetUniqueId", native.project.GetUniqueId())
                defs[str(id(native.project))]["cache"].extend(
                    [
                        dict(method="GetTimelineCount", arguments={"a": []}, result=1),
                        dict(
                            method="GetTimelineByIndex",
                            arguments={"a": [1]},
                            result=self.pack(timeline),
                        ),
                    ]
                )
                cache(timeline, "GetUniqueId", timeline.GetUniqueId())
            uid = uuid4().hex
            message = uuid4().hex
            wire = json.dumps(
                dict(operation=self.op, call=payload), separators=(",", ":")
            )
            packet = dict(
                action="ping",
                id=message,
                session=active["session"],
                expires=int(time.time()) + 300,
                arguments={"sdk": dict(id=uid, seq=1, count=1, data=wire)},
            )
            trace: dict[str, Any] = dict(
                session=active["session"],
                id=uid,
                message_id=message,
                part=1,
                phase="completed",
                operation=self.op,
                call=payload,
                packet=packet,
                request_sha256=hashlib.sha256(wire.encode()).hexdigest(),
            )
            trace_path = root / "sdk-trace" / (uid + ".json")
            trace_path.parent.mkdir(exist_ok=True)
            traces[name] = trace_path
            reply["request_hex"] = wire.encode().hex()
            if name == "CreateSubtitlesFromAudio" and mode != "declined":
                trace["phase"] = "uncertain"
                atomic_json(trace_path, trace)
                rpc = root / "sdk-rpc"
                rpc.mkdir(exist_ok=True)
                MarkerSlot(rpc, packet, 4096).publish(time.monotonic() + 60)
                if mode == "late":
                    for suffix in (".preset", ".ready.preset"):
                        preset(
                            root / ("sdk-" + uid + suffix),
                            active["session"],
                            uid,
                            reply,
                        )
                raise TimeoutError("lost native response after creating caption")
            atomic_json(trace_path, {**trace, "response": reply})
            return reply

        op: dict[str, Any]

    def factory(op: dict[str, Any], timeout: float) -> TracingChannel:
        channel = TracingChannel(native)
        channel.op = op
        return channel

    mp.setattr(
        worker_module,
        "SDKCommandClient",
        lambda root, session, **kw: SDKCommandClient(
            root, session, **kw, channel_factory=factory
        ),
    )
    path = queued(worker, ACTION, args, KEY)
    with pytest.raises(RuntimeError, match="failed after dispatch"):
        worker.process(path)
    assert calls.count("CreateSubtitlesFromAudio") == 1
    if mode != "declined":
        assert (root / "sdk-rpc/inbox/.owner.json").exists()
    assert native.project_manager.export_count == 1
    assert len(timeline.items) == (0 if mode == "declined" else 1)
    owner = (
        worker.profile.state_directory
        / "sdk-write-owners"
        / (hashlib.sha256(KEY.encode()).hexdigest() + ".json")
    )
    assert json.loads(owner.read_bytes())["phase"] == "uncertain"
    mp.setattr(worker.connection, "ensure", lambda **kw: pytest.fail("bootstrap"))
    mp.setattr(worker, "_select_route", lambda *a: pytest.fail("fallback"))
    mp.setattr(worker, "_recovery_native", lambda *a: pytest.fail("native read"))
    return worker, native, root, owner, args, traces, calls


def recover(worker: Any, reconcile: bool = False, key: str = KEY) -> Any:
    path = queued(
        worker, RECOVER, {"original_key": key, "reconcile": reconcile}, "read"
    )
    worker.process(path)
    return json.loads((worker.directories["responses"] / path.name).read_bytes())[
        "result"
    ]


def test_exited_timeout_inspect_settle_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, native, root, owner, args, traces, calls = fixture(tmp_path, monkeypatch)
    from providers.resolve.marker_supervisor import Supervisor, SupervisorError

    supervisor = Supervisor(worker.profile, adapter=object())
    with pytest.raises(SupervisorError, match="PREVIOUS_SDK_WRITE_REQUIRES_RECOVERY"):
        supervisor._audit_rotation()
    before = owner.read_bytes()
    proof = recover(worker)
    assert proof["outcome"] == "unknown_after_exit" and not proof["creation_verified"]
    assert owner.read_bytes() == before and (root / "sdk-rpc/inbox").exists()
    original = json.loads(before)
    assert recover(worker, True)["reconciled"]
    for path in (root / "inbox", root / "sdk-rpc/inbox"):
        assert not path.exists()
    worker._observation_fence()
    assert root in supervisor._audit_rotation()
    assert recover(worker, True)["historical"]
    record = json.loads(
        Path(json.loads(owner.read_bytes())["terminal_recovery"]["record"]).read_bytes()
    )
    assert record["owner"] == original
    assert Path(proof["backup_path"]).is_file()
    cmd = queued(worker, ACTION, args, KEY)
    worker.process(cmd)
    error = json.loads((worker.directories["responses"] / cmd.name).read_bytes())[
        "error"
    ]
    assert error["code"] == "AUTO_CAPTION_ATTEMPT_RETIRED" and not error["retryable"]
    with pytest.raises(RuntimeError, match="CONFLICT"):
        worker.process(queued(worker, ACTION, {**args, "timeline_id": "changed"}, KEY))
    assert (
        calls.count("CreateSubtitlesFromAudio")
        == native.project_manager.export_count
        == 1
    )


def test_late_ack_never_claims_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, *_ = fixture(tmp_path, monkeypatch, "late")
    monkeypatch.setattr(
        module, "_process_exit_proof", lambda p: pytest.fail("late ACK")
    )
    result = recover(worker, True)
    assert result["caption_accepted"] is True
    assert not result["creation_verified"]


def test_live_refusal_readback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worker, native, root, owner, args, traces, calls = fixture(
        tmp_path, monkeypatch, "declined"
    )
    monkeypatch.setattr(worker, "_recovery_native", lambda *a: native)
    result = recover(worker, True)
    assert result["native_verified"] and result["subtitle_item_count"] == 0
    assert result["outcome"] == "declined"
    assert (
        native.project_manager.export_count == 1
        and calls.count("CreateSubtitlesFromAudio") == 1
    )


@pytest.mark.parametrize(
    "problem",
    [
        "alive",
        "ledger",
        "backup",
        "trace",
        "packet",
        "wrong-key",
        "ack",
        "generation",
        "receipt",
    ],
)
def test_incomplete_proof_stays_fenced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    worker, native, root, owner, args, traces, calls = fixture(tmp_path, monkeypatch)
    before = owner.read_bytes()
    trace = traces["CreateSubtitlesFromAudio"]
    if problem == "alive":

        def refuse(p: Any) -> None:
            raise RuntimeError("STILL_RUNNING")

        monkeypatch.setattr(module, "_process_exit_proof", refuse)
    if problem == "ledger":
        atomic_json(worker.root / "state/sdk-operations" / owner.name, {})
    if problem == "backup":
        next((worker.root / "backups").glob("*.drp")).write_bytes(b"")
    if problem == "trace":
        atomic_json(
            trace, {**json.loads(trace.read_bytes()), "request_sha256": "0" * 64}
        )
    if problem == "packet":
        (root / "sdk-rpc/inbox/.owner.json").write_bytes(b"{}")
    if problem == "ack":
        (root / ("sdk-" + trace.stem + ".preset")).write_bytes(b"incomplete")
    if problem == "generation":
        next(
            (worker.profile.state_directory / "generations").glob("*.json")
        ).write_bytes(b"{}")
    if problem == "receipt":
        path = bridge._receipt_path(worker.root / "state", KEY)
        path.parent.mkdir(exist_ok=True)
        atomic_json(path, {})
    with pytest.raises(bridge.BridgeOperationError) as caught:
        recover(worker, True, "other" if problem == "wrong-key" else KEY)
    assert caught.value.code == "SUBTITLE_RECOVERY_REQUIRED"
    assert owner.read_bytes() == before and (root / "inbox").exists()
    assert (root / "sdk-rpc/inbox").exists()
    assert calls.count("CreateSubtitlesFromAudio") == 1


def test_mcp_inspects_before_readiness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, native, *_ = fixture(tmp_path, monkeypatch)
    server = AutomaticServer(worker.profile, start_worker=False)
    monkeypatch.setattr(server, "_ready", lambda: pytest.fail("no readiness"))

    def once() -> None:
        end = time.monotonic() + 20
        while time.monotonic() < end:
            for path in worker.directories["commands"].glob("*.json"):
                worker.process(path)
                return
            time.sleep(0.02)
        pytest.fail("No inspection request")

    async def exercise() -> None:
        async with Client(server) as client:
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(once)
                result = await client.call_tool(
                    "resolve_recover_subtitles_from_audio",
                    {"original_key": KEY, "timeout_seconds": 25},
                )
                future.result(timeout=10)
                assert not result.is_error, result.content
                assert result.structured_content["state"] == "inspection"

    asyncio.run(exercise())
    assert native.project_manager.export_count == 1


@pytest.mark.parametrize(
    "stage", ["after_rpc", "after_guard", "after_ledger", "corrupt"]
)
def test_interrupted_recovery_reuses_original_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    worker, native, root, owner, args, traces, calls = fixture(tmp_path, monkeypatch)

    def move(slot: MarkerSlot, target: Path) -> None:
        _archive(slot, target)
        if (target.name == "rpc" and stage in {"after_rpc", "corrupt"}) or (
            target.name == "operation" and stage == "after_guard"
        ):
            raise OSError("interrupted")

    def write(path: Path, value: dict[str, Any]) -> None:
        atomic_json(path, value)
        if stage == "after_ledger" and path.parent.name == "sdk-operations":
            raise OSError("interrupted")

    with monkeypatch.context() as mp:
        mp.setattr(module, "_archive", move)
        mp.setattr(module, "atomic_json", write)
        with pytest.raises(bridge.BridgeOperationError, match="Cannot verify"):
            recover(worker, True)
    assert json.loads(owner.read_bytes())["phase"] == "uncertain"
    if stage == "corrupt":
        journal = worker.profile.state_directory / "subtitle-recovery" / owner.name
        data = json.loads(journal.read_bytes())
        data["response"]["status"] = "success"
        atomic_json(journal, data)
        with pytest.raises(RuntimeError, match="record differs"):
            recover(worker, True)
        assert json.loads(owner.read_bytes())["phase"] == "uncertain"
        return
    assert recover(worker, True)["reconciled"]
    assert calls.count("CreateSubtitlesFromAudio") == 1
    worker._observation_fence()


def test_timeout_mcp_returns_original_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.application import AgentApplication

    app = AgentApplication()

    def fail(*a: Any, **kw: Any) -> None:
        error = CommandTimeoutError("original-id", 10)
        error.idempotency_key = "original-id"
        raise error

    monkeypatch.setattr(app, "resolve_create_subtitles_from_audio", fail)

    async def exercise() -> None:
        async with Client(create_server(app)) as client:
            response = await client.call_tool(
                "resolve_create_subtitles_from_audio",
                {"timeline_id": "fixture", "confirm_create": True},
            )
            assert response.is_error
            assert response.structured_content["original_key"] == "original-id"
            assert response.structured_content["retryable"] is False

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("method", "budget"), [("CreateSubtitlesFromAudio", 240), ("GetName", 10)]
)
def test_only_generation_gets_extended_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str, budget: int
) -> None:
    from providers.resolve.preset_channel import PresetSDKChannel

    channel = object.__new__(PresetSDKChannel)
    channel.root = channel.trace = channel.packets = tmp_path
    channel.session = uuid4().hex
    channel.operation = dict(
        action=ACTION, id=uuid4().hex, expires=int(time.time()) + 240
    )
    channel.timeout_seconds = 10
    started = time.monotonic()

    def capture(slot: MarkerSlot, deadline: float) -> None:
        assert deadline - started == pytest.approx(budget, abs=3)
        assert slot.request["expires"] - time.time() == pytest.approx(budget + 2, abs=3)
        raise RuntimeError("no dispatch")

    monkeypatch.setattr(MarkerSlot, "publish", capture)
    with pytest.raises(RuntimeError, match="no dispatch"):
        channel.exchange({"kind": "call", "method": method})
