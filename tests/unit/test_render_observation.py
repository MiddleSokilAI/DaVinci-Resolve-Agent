"""Native/manual render observations preserve context and bounded caller waiting."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from mcp.types import CallToolResult
from test_project_close_lua_sdk import LuaChannel
from test_sdk_command_client import Channel, queued, setup_worker

import providers.resolve.sdk_worker as worker_module
from agent.application import AgentApplication
from agent.client import FilesystemCommandClient
from agent.media import MediaPolicy
from bridges.resolve import ResolveBridge as bridge
from mcp_server.automatic import AutomaticServer
from mcp_server.server import create_server
from providers.resolve.client import ResolveProviderClient
from providers.resolve.marker_supervisor import Profile
from providers.resolve.render_observation import read
from providers.resolve.sdk_command_client import SDKCommandClient


class Timeline:
    def __init__(self, identity: str = "timeline-1", name: str = "Main") -> None:
        self.identity, self.name = identity, name

    def GetUniqueId(self) -> str:
        return self.identity

    def GetName(self) -> str:
        return self.name


class Project:
    def __init__(self) -> None:
        self.timelines = [Timeline()]
        self.jobs: list[dict[str, Any]] = [
            dict(
                JobId="manual-job",
                TimelineName="Main",
                TargetDir="",
                OutputFilename="x.mp4",
            )
        ]
        self.status = dict(JobStatus="Rendering", CompletionPercentage=42)
        self.queried: list[str] = []

    def GetUniqueId(self) -> str:
        return "project-1"

    def GetName(self) -> str:
        return "Test"

    def GetTimelineCount(self) -> int:
        return len(self.timelines)

    def GetTimelineByIndex(self, index: int) -> Timeline:
        return self.timelines[index - 1]

    def GetRenderJobList(self) -> list[dict[str, Any]]:
        return self.jobs

    def GetRenderJobStatus(self, job: str) -> dict[str, Any]:
        self.queried.append(job)
        return self.status

    def IsRenderingInProgress(self) -> bool:
        return self.status["JobStatus"] == "Rendering"


class Native:
    def __init__(self) -> None:
        self.project = Project()

    def GetProjectManager(self) -> Native:
        return self

    def GetCurrentProject(self) -> Project:
        return self.project


def test_manual_queue_progress_needs_no_preparation_selection_or_full_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native = Native()
    monkeypatch.setattr(
        bridge, "collect_bridge_state", lambda *_: pytest.fail("snapshot")
    )
    client = SDKCommandClient(
        tmp_path, "a" * 32, channel_factory=lambda *_: Channel(native)
    )
    result = client.request(
        provider="resolve",
        action="get_render_queue",
        arguments=dict(expected_project_id="project-1", timeline_id="timeline-1"),
    )
    assert result["jobs"][0]["job_id"] == "manual-job"
    assert result["jobs"][0]["status"]["CompletionPercentage"] == 42
    assert result["native_writes_sent"] == 0
    assert result["rendering_in_progress"] is True
    assert not list(tmp_path.rglob("*receipts/*.json"))


@pytest.mark.parametrize(
    "change", ["foreign_project", "duplicate_name", "missing_name"]
)
def test_job_binding_refuses_foreign_or_ambiguous_context(change: str) -> None:
    native = Native()
    args = dict(
        expected_project_id="project-1", timeline_id="timeline-1", job_id="manual-job"
    )
    if change == "foreign_project":
        args["expected_project_id"] = "other"
    elif change == "duplicate_name":
        native.project.timelines.append(Timeline("other", "Main"))
    else:
        native.project.jobs[0].pop("TimelineName")
    with pytest.raises(bridge.BridgeOperationError):
        read(native, args)
    assert native.project.queried == []


def test_all_jobs_can_be_observed_without_guessing_a_missing_timeline() -> None:
    native = Native()
    native.project.jobs[0].pop("TimelineName")
    result = read(native, dict(expected_project_id="project-1"))
    assert result["jobs"][0]["timeline_id"] is None
    assert result["jobs"][0]["timeline_binding_verified"] is False


@pytest.mark.parametrize("kind", ["duplicate_job", "queue_bound", "foreign_timeline"])
def test_invalid_queue_is_rejected(kind: str) -> None:
    native = Native()
    if kind == "duplicate_job":
        native.project.jobs *= 2
    elif kind == "queue_bound":
        native.project.jobs *= 129
    else:
        native.project.jobs[0]["TimelineId"] = "foreign"
    with pytest.raises(ValueError):
        read(native, dict(expected_project_id="project-1"))


@pytest.mark.parametrize("completed", [True, False])
def test_manual_output_is_bound_to_native_job_and_does_not_claim_decode_proof(
    tmp_path: Path,
    completed: bool,
) -> None:
    native = Native()
    native.project.jobs[0]["TargetDir"] = str(tmp_path)
    native.project.status = dict(
        JobStatus="Complete" if completed else "Rendering", CompletionPercentage=100
    )
    output = tmp_path / "x.mp4"
    output.write_bytes(b"file existence proof only")
    client = SDKCommandClient(
        tmp_path / "runtime", "a" * 32, channel_factory=lambda *_: Channel(native)
    )
    app = AgentApplication(
        resolve=ResolveProviderClient(client), media_policy=MediaPolicy([tmp_path])
    )
    result = app.resolve_verify_native_render_output(
        "project-1", "timeline-1", "manual-job", str(output)
    )
    assert result["validation"]["passed"] is completed
    assert result["validation"]["media_decoded"] is False
    other = tmp_path / "other.mp4"
    other.write_bytes(b"preserve")
    with pytest.raises(ValueError, match="differs"):
        app.resolve_verify_native_render_output(
            "project-1", "timeline-1", "manual-job", str(other)
        )
    assert other.read_bytes() == b"preserve"


def test_capability_deadline_bounds_total_wait_and_never_bootstraps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = AutomaticServer(
        Profile(tmp_path / "profile.json", tmp_path, (), enabled=True),
        start_worker=False,
    )
    release = threading.Event()
    requests: list[dict[str, Any]] = []

    def request(self: Any, **kwargs: Any) -> Any:
        requests.append(kwargs)
        release.wait(2)
        return dict(id="project-1", name="Test")

    monkeypatch.setattr(FilesystemCommandClient, "request", request)
    monkeypatch.setattr(server, "_ready", lambda **_: pytest.fail("bootstrap"))

    async def run() -> None:
        started = time.monotonic()
        try:
            result = await server.call_tool(
                "video_agent_capabilities",
                dict(verify_connection=True, timeout_seconds=0.1),
            )
            assert time.monotonic() - started < 0.65
            assert result.structured_content["connected"] is None
            assert result.structured_content["evidence"] == "NATIVE_OBSERVATION_TIMEOUT"
            assert (
                result.structured_content["mutation_blocker"]
                == "native_verification_pending"
            )
        finally:
            release.set()

    asyncio.run(run())
    assert len(requests) == 1 and requests[0]["action"] == "probe_connection"


def test_queue_mcp_deadline_returns_pending_without_launching_any_native_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()
    app = AgentApplication()

    def slow(*args: Any, **kwargs: Any) -> dict[str, Any]:
        release.wait(2)
        return {}

    monkeypatch.setattr(app, "resolve_get_render_queue", slow)
    server = create_server(app)

    async def run() -> None:
        try:
            result = await server.call_tool(
                "resolve_get_render_queue",
                dict(
                    expected_project_id="project-1",
                    timeout_seconds=0.05,
                ),
            )
            assert isinstance(result, CallToolResult)
            assert result.structured_content is not None
            assert result.structured_content["state"] == "pending"
            assert result.structured_content["connected"] is None
            assert result.structured_content["native_write_requested"] is False
        finally:
            release.set()

    asyncio.run(run())


def test_observation_preserves_unknown_write_fence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, native, active = setup_worker(tmp_path, monkeypatch)
    owners = worker.profile.state_directory / "sdk-write-owners"
    owners.mkdir(exist_ok=True)
    owner = owners / ("a" * 64 + ".json")
    owner.write_text(json.dumps(dict(phase="uncertain")))
    original = owner.read_bytes()
    monkeypatch.setattr(
        worker.connection, "ensure", lambda **_: pytest.fail("bootstrap")
    )
    path = queued(
        worker, "get_render_queue", dict(expected_project_id="project-1"), "read"
    )
    with pytest.raises(RuntimeError, match="ORIGINAL_SDK_OPERATION"):
        worker.process(path)
    assert owner.read_bytes() == original
    assert path.is_file()


def test_expired_observation_never_reaches_native(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, _, _ = setup_worker(tmp_path, monkeypatch)
    path = queued(worker, "probe_connection", {}, "read")
    command = json.loads(path.read_text())
    command["expires_at"] = "2020-01-01T00:00:00Z"
    path.write_text(json.dumps(command))
    monkeypatch.setattr(
        worker.connection, "ensure", lambda **_: pytest.fail("bootstrap")
    )
    with pytest.raises(ValueError, match="expired"):
        worker.process(path)


def test_live_observation_does_not_bootstrap_or_refresh_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, _, active = setup_worker(tmp_path, monkeypatch)
    active["process"] = {}
    monkeypatch.setattr(worker_module, "process_alive", lambda _: True)
    monkeypatch.setattr(
        worker.connection, "ensure", lambda **_: pytest.fail("bootstrap")
    )
    path = queued(worker, "probe_connection", {}, "read")
    worker.process(path)
    response = json.loads((worker.directories["responses"] / path.name).read_text())
    assert response["status"] == "success"
    assert response["result"]["id"]


def test_real_lua_observation_skips_timeline_and_media_prefetch(tmp_path: Path) -> None:
    channels: list[LuaChannel] = []

    def factory(operation: dict[str, Any], timeout: float) -> LuaChannel:
        channel = LuaChannel(tmp_path, operation)
        channel.lua.execute("""
            local p=api:GetProjectManager():GetCurrentProject()
            api.prefetched=0
            function p:GetMediaPool() api.prefetched=api.prefetched+1;return nil end
            function p:GetCurrentTimeline()
                api.prefetched=api.prefetched+1;return nil
            end
            function p:GetTimelineCount() return 1 end
            local t=setmetatable({}, {})
            function t:GetUniqueId() return 'timeline-1' end
            function t:GetName() return 'Main' end
            function t:GetTrackCount() error('No clip prefetch') end
            function p:GetTimelineByIndex(i) assert(i==1);return t end
            function p:GetRenderJobList()
                return {{JobId='manual',TimelineName='Main'}}
            end
            function p:GetRenderJobStatus(id)
                assert(id=='manual')
                return {JobStatus='Rendering',CompletionPercentage=17}
            end
        """)
        channels.append(channel)
        return channel

    client = SDKCommandClient(tmp_path, "a" * 32, channel_factory=factory)
    result = client.request(
        provider="resolve",
        action="get_render_queue",
        arguments=dict(expected_project_id="project-id", timeline_id="timeline-1"),
    )
    assert result["jobs"][0]["status"]["CompletionPercentage"] == 17
    assert channels[0].lua.globals().api.saves == 0
    assert channels[0].lua.globals().api.closed == 0
    assert channels[0].lua.globals().api.prefetched == 0


def test_project_change_during_observation_is_not_hidden_by_sdk_cache(
    tmp_path: Path,
) -> None:
    native = Native()
    count = 0

    def current() -> Project:
        nonlocal count
        count += 1
        if count > 1:
            other = Project()
            other.GetUniqueId = lambda: "foreign"  # type: ignore[method-assign]
            return other
        return native.project

    native.GetCurrentProject = current  # type: ignore[method-assign]
    client = SDKCommandClient(
        tmp_path, "a" * 32, channel_factory=lambda *_: Channel(native)
    )
    from agent.client import BridgeCommandError

    with pytest.raises(BridgeCommandError, match="PROJECT_CONTEXT_CHANGED"):
        client.request(
            provider="resolve",
            action="get_render_queue",
            arguments=dict(expected_project_id="project-1"),
        )


def test_get_project_deadline_never_enters_readiness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = AutomaticServer(
        Profile(tmp_path / "profile.json", tmp_path, ()), start_worker=False
    )

    async def slow(*args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(2)

    monkeypatch.setattr(server, "_ready", lambda **_: pytest.fail("No readiness"))
    monkeypatch.setattr(server.primary, "call_tool", slow)

    async def run() -> None:
        start = time.monotonic()
        result = await server.call_tool(
            "resolve_get_project", dict(timeout_seconds=0.05)
        )
        assert time.monotonic() - start < 0.65
        assert result.structured_content["code"] == "NATIVE_OBSERVATION_TIMEOUT"
        assert result.structured_content["connected"] is None

    asyncio.run(run())


def test_project_observation_preserves_partial_xml_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, _, _ = setup_worker(tmp_path, monkeypatch)
    owners = worker.profile.state_directory / "sdk-write-owners"
    owners.mkdir(exist_ok=True)
    guard = owners / ("a" * 64 + ".json")
    guard.write_text(json.dumps(dict(phase="uncertain")))
    before = guard.read_bytes()
    monkeypatch.setattr(
        worker.connection, "ensure", lambda **_: pytest.fail("bootstrap")
    )
    path = queued(worker, "get_current_project", {}, "project-read")
    with pytest.raises(RuntimeError, match="ORIGINAL_SDK_OPERATION_REQUIRES_RECOVERY"):
        worker.process(path)
    assert guard.read_bytes() == before and path.is_file()
