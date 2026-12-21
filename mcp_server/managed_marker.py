"""Stable MCP endpoint routing whole operations to immutable marker sessions.

The supervisor owns marker startup. One explicit host operation opens an exact
saved project through the fixed Windows adapter and verifies fresh native context.
Durable caller keys retain their original generation; uncertain opens do not repeat.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path
from typing import Any, TypeVar

from jsonschema import validate
from mcp.server import MCPServer
from mcp.types import (
    CallToolResult,
    InputRequiredResult,
    TextContent,
    Tool,
    ToolAnnotations,
)

from agent.capabilities import workflow_capabilities
from mcp_server.free_marker import create_server as create_marker_server
from mcp_server.project_support import OPTIONAL_PROJECT_SUPPORT
from providers.resolve.lua_editing import atomic_json, bounded_text
from providers.resolve.managed_status import managed_status
from providers.resolve.marker_supervisor import (
    OperationBusy,
    Profile,
    catalogue_lock,
    operation_lock,
    read_active,
    runtime_history,
)
from providers.resolve.marker_transport import MarkerLeaseKeeper, prepare_marker
from providers.resolve.project_open_service import (
    ProjectOpenError,
    ProjectOpenService,
    pending_project_open,
)

_Result = TypeVar("_Result")


@asynccontextmanager
async def _wait_operation(profile: Profile, timeout: float) -> AsyncIterator[None]:
    deadline = time.monotonic() + timeout
    with ExitStack() as stack:
        while True:
            try:
                stack.enter_context(operation_lock(profile))
                break
            except OperationBusy:
                if time.monotonic() >= deadline:
                    raise
                await asyncio.sleep(0.05)
        yield


async def _complete_work(work: Coroutine[Any, Any, _Result]) -> _Result:
    """Drain a worker before propagating cancellation of its MCP request."""
    task = asyncio.create_task(work)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            task.exception()
        raise


class OriginalGenerationRequired(RuntimeError):
    """A caller key already belongs to another immutable native session."""


def _read_owner(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 8192:
        raise ValueError("Invalid managed write ownership record.")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("Invalid managed write ownership record.")
    fields = {"schema", "runtime", "session", "generation"}
    version = value.get("schema")
    if version == 2:
        fields.add("route")
    if set(value) != fields or type(version) is not int or version not in {1, 2} or (
        version == 2 and value.get("route") != "sdk"
    ) or any(
        not isinstance(value[field], str) or not value[field]
        for field in ("runtime", "session", "generation")
    ):
        raise ValueError("Invalid managed write ownership record.")
    return value


def claim_write_key(
    profile: Profile, active: dict[str, Any], key: str, *, route: str = "marker"
) -> None:
    """Reserve a key before dispatch; a rotation never resets its ownership.

    Must run inside operation_lock. Prior receipts are also inspected so an
    adopted static MCP client cannot evade ownership by writing outside us.
    """
    bounded_text(key, "Idempotency key")
    if route not in {"marker", "sdk"}:
        raise ValueError("Unknown managed write route.")
    digest = hashlib.sha256(key.encode()).hexdigest()
    host_receipt = profile.state_directory / "project-open-receipts" / f"{digest}.json"
    creation = profile.state_directory / "project-create-receipts" / f"{digest}.json"
    if creation.exists() or creation.is_symlink():
        raise OriginalGenerationRequired("Key belongs to a host project creation.")
    if host_receipt.exists() or host_receipt.is_symlink():
        raise OriginalGenerationRequired(
            "Idempotency key already belongs to a host project-open operation; "
            "no native mutation was dispatched."
        )
    folder = profile.state_directory / "write-owners"
    if folder.is_symlink():
        raise ValueError("Managed ownership directory cannot be a symbolic link.")
    folder.mkdir(exist_ok=True)
    path = folder / f"{digest}.json"
    current = Path(active["runtime"]).resolve()
    sdk_records = (
        profile.state_directory / "sdk-write-owners" / f"{digest}.json",
        profile.runtime_base / "state/sdk-operations" / f"{digest}.json",
    )
    sdk_evidence = any(item.exists() or item.is_symlink() for item in sdk_records)
    if path.exists() or path.is_symlink():
        previous = _read_owner(path)
        if (
            previous["runtime"] != str(current)
            or previous["session"] != active["session"]
            or previous["generation"] != active["generation"]
        ):
            raise OriginalGenerationRequired(
                "Idempotency key belongs to its original runtime "
                f"{previous['runtime']}. Inspect/reconcile that original receipt; "
                "no command was dispatched into the current generation."
            )
        previous_route = previous.get("route", "sdk" if sdk_evidence else "marker")
        if previous_route != route:
            raise OriginalGenerationRequired(
                "Idempotency key belongs to its original native route; "
                "inspect that route's receipt. No mutation was dispatched."
            )
        if route == "sdk" and previous["schema"] == 1:
            # Older cached marker clients accept only schema 1. Schema 2 makes
            # them fail closed rather than replay SDK keys into Lua receipts.
            atomic_json(path, {**previous, "schema": 2, "route": "sdk"})
        return
    if route == "marker" and sdk_evidence:
        raise OriginalGenerationRequired("Idempotency key belongs to the SDK route.")
    for previous_root in [current, *runtime_history(profile)]:
        if previous_root.resolve() == current and route == "marker":
            continue
        receipt = previous_root / "receipts" / f"{digest}.json"
        if receipt.exists() or receipt.is_symlink():
            raise OriginalGenerationRequired(
                f"Idempotency key has a prior receipt in {previous_root}. "
                "Recover the original operation; no new mutation was dispatched."
            )
    atomic_json(path, {
        "schema": 2 if route == "sdk" else 1,
        "runtime": str(current),
        "session": active["session"],
        "generation": active["generation"],
        **({"route": "sdk"} if route == "sdk" else {}),
    })


def _error(code: str, detail: str, *, cause_code: str | None = None,
           preflight_failure: dict[str, Any] | None = None) -> CallToolResult:
    evidence: dict[str, Any] = {"code": code, "detail": detail}
    if cause_code is not None:
        evidence["cause_code"] = cause_code
    if preflight_failure is not None:
        evidence["preflight_failure"] = preflight_failure
    return CallToolResult(
        content=[TextContent(type="text", text=f"{code}: {detail}")],
        structured_content=evidence,
        is_error=True,
    )


class ManagedMarkerServer(MCPServer[Any]):
    """Delegate via public MCP APIs, pinning one backend for each complete call."""

    def __init__(
        self,
        profile: Profile,
        *,
        enable_windows_recording_ui: bool = False,
        backend_factory: Callable[..., MCPServer[Any]] = create_marker_server,
        project_opener: ProjectOpenService | None = None,
    ) -> None:
        super().__init__(
            name="davinci-resolve-agent-free-marker",
            instructions=(
                "Managed Resolve Free marker connection. "
                "Call video_agent_capabilities before choosing a workflow; "
                "catalogue presence does not establish native availability. "
                "A separate opt-in Windows watcher starts the fixed menu bridge "
                "after a saved project opens. "
                "Use resolve_free_autostart_status to inspect waiting/error states. "
                "Every tool stays pinned to one native session for its full operation. "
                "Verify fresh native project identity before writes. Preserve stable "
                "idempotency keys: keys from older generations require original "
                "receipt recovery and are never dispatched again. No tool records."
            )
            + OPTIONAL_PROJECT_SUPPORT,
        )
        self.profile = profile
        self._factory = backend_factory
        self._ui_enabled = enable_windows_recording_ui
        self._backends: dict[str, MCPServer[Any]] = {}
        self._project_opener = project_opener or ProjectOpenService(profile)
        # Catalogue construction must work while Resolve is closed. Its private
        # session is never installed or used for native command dispatch.
        catalogue = profile.state_directory / "catalogue-runtime"
        deadline = time.monotonic() + 10
        while True:
            try:
                with catalogue_lock(profile):
                    if catalogue.is_symlink():
                        raise ValueError("Catalogue runtime cannot be a symbolic link.")
                    if not catalogue.exists():
                        prepare_marker(catalogue, list(profile.media_roots))
                    self._catalogue = self._backend(catalogue)
                break
            except OperationBusy:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)

    def _backend(self, root: Path) -> MCPServer[Any]:
        key = str(root.resolve())
        if key not in self._backends:
            self._backends[key] = self._factory(
                root, enable_windows_recording_ui=self._ui_enabled
            )
        return self._backends[key]

    def _capability_context(
        self, result: CallToolResult | InputRequiredResult,
        definitions: dict[str, Tool],
    ) -> CallToolResult | InputRequiredResult:
        """Keep pending project-open fences in cached and fresh capability reports."""
        if isinstance(result, CallToolResult) and result.structured_content is not None:
            report = result.structured_content
            report["registered_tools"] = sorted(definitions)
            if pending_project_open(self.profile)["pending"]:
                report["mutation_blocker"] = "project_open_verification_pending"
                for workflow in report["workflows"]:
                    if workflow["requires_confirmation"] and workflow["supported"]:
                        workflow.update(
                            available=False, status="blocked",
                            reason="project_open_verification_pending",
                        )
            result.content = [TextContent(type="text", text=json.dumps(report))]
        return result

    async def list_tools(self) -> list[Tool]:
        tools = await self._catalogue.list_tools()
        return [*tools, Tool(
            name="resolve_free_autostart_status",
            description=(
                "Read the managed watcher state and historical native proof. "
                "This does not invoke UI or establish fresh native liveness."
            ),
            input_schema={"type": "object", "properties": {},
                          "additionalProperties": False},
            annotations=ToolAnnotations(
                read_only_hint=True, destructive_hint=False,
                idempotent_hint=True, open_world_hint=False,
            ),
        ), Tool(
            name="resolve_free_open_project",
            description=(
                "Open one exact existing saved project from Project Manager via "
                "the fixed local Windows adapter, bootstrap its marker and verify "
                "fresh native library/root-folder/project identity. No Computer "
                "Use, project creation, import, database reset or recording. "
                "A prior uncertain key is reconciled without reopening."
                " Explicit confirm_recover_exited_process permits a new attempt "
                "only after the original process has exited; "
                "history and key stay owned."
                " No forced focus or key messages in this Open workflow."
                " Observable empty, foreign or changed selection refuses before"
                " Export. Missing selection patterns retain the DRP identity"
                " probe; filtering and Invoke do not prove project identity."
                " confirm_retry_preflight resumes a WINDOW_UNAVAILABLE rejection"
                " only in its same verified Manager process, preserving history."
                " Export preflight rejection additionally requires explicit"
                " confirm_reconcile_export_preflight and a fresh dialog-free"
                " Win32/UIA Manager check. No uncertain native Open is retried."
            ),
            input_schema={
                "type": "object", "additionalProperties": False,
                "properties": {
                    "project_name": {"type": "string", "minLength": 1,
                                     "maxLength": 128},
                    "expected_project_id": {"type": "string", "minLength": 1,
                                            "maxLength": 128},
                    "expected_database": {
                        "type": "object", "additionalProperties": False,
                        "properties": {
                            "DbType": {"type": "string", "enum": ["Disk"]},
                            "DbName": {"type": "string", "minLength": 1,
                                       "maxLength": 128},
                        }, "required": ["DbType", "DbName"],
                    },
                    "folder_path": {"type": "array", "items": {"type": "string"},
                                    "maxItems": 0, "default": []},
                    "idempotency_key": {"type": "string", "minLength": 1,
                                        "maxLength": 128},
                    "confirm": {"type": "boolean", "default": False},
                    "confirm_recover_exited_process": {
                        "type": "boolean", "default": False,
                        "description": (
                            "Explicit consent to recover this same key after "
                            "verified process exit, preserving prior attempts."
                        ),
                    },
                    "confirm_retry_preflight": {
                        "type": "boolean", "default": False,
                        "description": (
                            "Retry only a rejected WINDOW_UNAVAILABLE preflight "
                            "on this same key and live Manager process. Never "
                            "resubmit an uncertain or completed native Open."
                        ),
                    },
                    "confirm_reconcile_export_preflight": {
                        "type": "boolean", "default": False,
                        "description": (
                            "Explicitly reconcile an EXPORT_DIALOG_NOT_OBSERVED "
                            "preflight with proved no project Open; requires "
                            "confirm_retry_preflight and the same live Manager "
                            "with no visible native dialog. Retain all history."
                        ),
                    },
                    "timeout_seconds": {"type": "number", "minimum": 1,
                                        "maximum": 180, "default": 120},
                },
                "required": ["project_name", "expected_project_id",
                             "expected_database", "idempotency_key"],
            },
            annotations=ToolAnnotations(
                read_only_hint=False, destructive_hint=False,
                idempotent_hint=True, open_world_hint=False,
            ),
        )]

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        context: Any = None,
    ) -> CallToolResult | InputRequiredResult:
        definitions = {tool.name: tool for tool in await self.list_tools()}
        if name not in definitions:
            return _error("UNKNOWN_TOOL", name)
        validate(arguments, definitions[name].input_schema)
        if name == "resolve_free_autostart_status":
            status = await asyncio.to_thread(managed_status, self.profile)
            return CallToolResult(
                content=[TextContent(type="text", text=json.dumps(status))],
                structured_content=status,
            )
        if name == "resolve_free_open_project":
            try:
                result = await _complete_work(asyncio.to_thread(
                    self._project_opener.open_existing, **arguments
                ))
                return CallToolResult(
                    content=[TextContent(type="text", text=json.dumps(result))],
                    structured_content=result,
                )
            except ProjectOpenError as error:
                cause = error.cause_code or getattr(error.__cause__, "code", None)
                return _error(
                    error.code, str(error),
                    cause_code=cause if isinstance(cause, str) else None,
                    preflight_failure=error.preflight_failure,
                )
            except OperationBusy:
                return _error(
                    "OPERATION_BUSY",
                    "Another chat or watcher owns this project operation; retry later.",
                )
            except ValueError as error:
                return _error("INVALID_INPUT", str(error))
        if name == "video_agent_capabilities" and not arguments.get(
            "verify_connection"
        ):
            # Cached diagnostics require no native/operation gate. During a
            # render the owner can legitimately hold that gate for minutes.
            active = await asyncio.to_thread(read_active, self.profile)
            if active and active["phase"] == "connected":
                try:
                    cached_backend = self._backend(Path(active["runtime"]))
                    cached_result = await cached_backend.call_tool(
                        name, arguments, context
                    )
                    return self._capability_context(cached_result, definitions)
                except ProjectOpenError as error:
                    return _error(error.code, str(error))
            report = workflow_capabilities(
                backend="free_marker",
                tools=list(definitions),
                connected=None,
                evidence="managed_session_unavailable",
                mutation_blocker="bootstrap_waiting",
            )
            return CallToolResult(
                content=[TextContent(type="text", text=json.dumps(report))],
                structured_content=report,
            )
        # The nonblocking file gate serializes other chats and the supervisor.
        try:
            async with _wait_operation(
                self.profile, self.profile.native_timeout_seconds
            ):
                active = read_active(self.profile)
                if not active:
                    if name == "video_agent_capabilities":
                        report = workflow_capabilities(
                            backend="free_marker",
                            tools=list(definitions),
                            connected=False,
                            evidence="managed_session_unavailable",
                            mutation_blocker="bootstrap_waiting",
                        )
                        return CallToolResult(
                            content=[TextContent(type="text", text=json.dumps(report))],
                            structured_content=report,
                        )
                    return _error("BOOTSTRAP_WAITING", "Watcher has no active session.")
                root = Path(active["runtime"])
                local_diagnostics = name in {
                    "resolve_free_startup_status", "resolve_free_pending_requests",
                    "video_agent_capabilities",
                }
                if (name == "video_agent_capabilities"
                        and active["phase"] != "connected"):
                    report = workflow_capabilities(
                        backend="free_marker",
                        tools=list(definitions),
                        connected=False,
                        evidence="managed_bootstrap_waiting",
                        session=active["session"],
                        mutation_blocker="bootstrap_waiting",
                    )
                    return CallToolResult(
                        content=[TextContent(type="text", text=json.dumps(report))],
                        structured_content=report,
                    )
                if active["phase"] != "connected" and not local_diagnostics:
                    return _error(
                        "BOOTSTRAP_WAITING",
                        f"Watcher state is {active['phase']}; no native command sent.",
                    )
                key = arguments.get("idempotency_key")
                if (name == "resolve_lua_set_empty_timeline_fps"
                        and arguments.get("resolution") is not None):
                    from providers.resolve.lua_finishing import (
                        EMPTY_TIMELINE_FORMAT_CAPABILITY,
                    )
                    from providers.resolve.lua_transport import LuaSnapshotClient

                    if (EMPTY_TIMELINE_FORMAT_CAPABILITY
                            not in LuaSnapshotClient(root).capabilities):
                        return _error(
                            "NATIVE_SESSION_UPGRADE_REQUIRED",
                            "Resolution requires a freshly prepared "
                            "empty_timeline_format_v1 native session. "
                            "No write key claimed or native request dispatched.",
                        )
                annotations = definitions[name].annotations
                is_write = annotations is None or annotations.read_only_hint is not True
                if is_write:
                    host_open = pending_project_open(self.profile)
                    if host_open["pending"]:
                        return _error(
                            "PROJECT_OPEN_VERIFICATION_PENDING",
                            "An existing host project-open operation still needs "
                            "native context verification; no mutation dispatched.",
                        )
                if key is not None and is_write:
                    if not isinstance(key, str):
                        raise ValueError("Idempotency key must be text.")
                    claim_write_key(self.profile, active, key)
                backend = self._backend(root)
                with MarkerLeaseKeeper(root):
                    backend_result = await _complete_work(
                        backend.call_tool(name, arguments, context)
                    )
                    if name == "video_agent_capabilities":
                        return self._capability_context(backend_result, definitions)
                    return backend_result
        except OriginalGenerationRequired as error:
            return _error("ORIGINAL_GENERATION_REQUIRED", str(error))
        except ProjectOpenError as error:
            return _error(error.code, str(error), cause_code=error.cause_code,
                          preflight_failure=error.preflight_failure)
        except OperationBusy:
            return _error(
                "OPERATION_BUSY",
                "Another chat or watcher owns the operation; retry later.",
            )


def run(profile_path: Path, *, enable_windows_recording_ui: bool = False) -> None:
    """Serve one stable profile; native startup belongs to its hidden watcher."""
    profile = Profile.load(profile_path)
    ManagedMarkerServer(
        profile, enable_windows_recording_ui=enable_windows_recording_ui
    ).run()
