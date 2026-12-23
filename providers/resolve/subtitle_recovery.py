"""Retire one managed auto-caption attempt. Never generate, select or save.

The SDK worker holds operation.lock. A failed command is not evidence of a
failed native call. Keep its backup, response, packets and original key.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from bridges.resolve import ResolveBridge as bridge
from providers.resolve.automatic_connection import process_alive
from providers.resolve.import_retry import _bound_reply, _hash, _safe, _Snapshot
from providers.resolve.lua_editing import atomic_json
from providers.resolve.marker_supervisor import (
    Profile,
    _runtime,
    _snapshot,
    read_active,
)
from providers.resolve.marker_transport import MarkerSlot
from providers.resolve.preset_channel import PresetSDKChannel
from providers.resolve.preset_envelope import read_payload
from providers.resolve.remote_sdk import RemoteSDK
from providers.resolve.render_process_recovery import (
    _archive,
    _packet,
    _process_exit_proof,
    _read,
)
from providers.resolve.sdk_api import SDK_METHODS, SDK_MUTATIONS
from providers.resolve.windows_bootstrap import _validate_process

_ACTION = "create_subtitles_from_audio"
_TAG = "subtitle_recovery_v1"


def _check(valid: bool, message: str) -> None:
    if not valid:
        raise bridge.BridgeOperationError("SUBTITLE_RECOVERY_REQUIRED", message)


def _traces(
    root: Path,
    session: str,
    operation: dict[str, Any],
    backup: Path,
    archive: Path,
    timeline_id: str,
) -> tuple[str, bool | None, MarkerSlot | None, dict[str, str]]:
    """Bind each ACK to this command. Only one final packet may be pending."""
    calls: dict[str, dict[str, Any]] = {}
    pending: MarkerSlot | None = None
    evidence = {str(backup): _hash(backup)}
    for index, path in enumerate(_safe(root / "sdk-trace").glob("*.json")):
        _check(index < 12000, "Caption trace scan exceeds its bound.")
        trace = _read(path)
        if trace.get("operation", {}).get("id") != operation["id"]:
            continue
        rpc_id = trace["id"]
        call = trace["call"]
        method = "root" if call == {"kind": "root"} else call.get("method")
        _check(
            trace["session"] == session
            and trace["operation"] == operation
            and path.stem == UUID(rpc_id).hex == rpc_id
            and (
                method == "root"
                or (call.get("kind") == "call" and method in SDK_METHODS)
            ),
            "Invalid caption trace identity.",
        )
        evidence[str(path)] = _hash(path)
        reply = trace.get("response")
        outputs = [
            _safe(root / f"sdk-{rpc_id}{suffix}")
            for suffix in (".preset", ".ready.preset")
        ]
        if trace["phase"] == "completed":
            _check(isinstance(reply, dict), "Missing original SDK acknowledgement.")
            assert isinstance(reply, dict)
            _bound_reply(trace, reply)
        else:
            _check(
                pending is None and trace["phase"] == "uncertain" and reply is None,
                "Ambiguous pending caption call.",
            )
            pending = _packet(root / "sdk-rpc", archive / "rpc", session)
            _check(
                pending.request == trace["packet"]
                and pending.request["action"] == "ping",
                "Pending SDK packet is unrelated.",
            )
            raw = pending.request["arguments"]["sdk"]["data"].encode("ascii")
            _bound_reply(trace, {"request_hex": raw.hex()})
            _check(
                outputs[0].exists() == outputs[1].exists(),
                "Incomplete late acknowledgement.",
            )
        for output in outputs:
            if output.exists():
                ack = read_payload(
                    output, session=session, command_id=rpc_id, direction="O"
                )
                _bound_reply(trace, ack)
                _check(reply is None or reply == ack, "SDK acknowledgements differ.")
                reply = ack
                evidence[str(output)] = _hash(output)
        if method in SDK_MUTATIONS or method in {"root", "ExportProject"}:
            _check(
                method
                in {
                    "root",
                    "SaveProject",
                    "ExportProject",
                    "SetCurrentTimeline",
                    "CreateSubtitlesFromAudio",
                }
                and method not in calls,
                "Unexpected or duplicate native write.",
            )
            calls[method] = {"call": call, "reply": reply}
    if pending is None:
        # A previous read-only observation can itself have timed out.
        # This helper cannot retire any RPC issued under a write scope.
        PresetSDKChannel.recover_expired_read(root, session)
        _check(
            not _safe(root / "sdk-rpc/inbox").exists()
            and not _safe(archive / "rpc/inbox").exists(),
            "Another SDK packet is pending.",
        )

    def acknowledged(name: str) -> dict[str, Any]:
        result = calls[name]["reply"]
        _check(
            isinstance(result, dict) and result.get("error") is None,
            f"Missing {name} acknowledgement.",
        )
        return dict(result)

    sdk = RemoteSDK(_Snapshot(acknowledged("root")))
    resolve = sdk.root()
    manager = resolve.GetProjectManager()
    project = manager.GetCurrentProject()
    project_id = project.GetUniqueId()
    export = calls["ExportProject"]["call"]["arguments"]["a"]
    _check(
        isinstance(project_id, str)
        and 0 < len(project_id) <= 128
        and acknowledged("SaveProject").get("result") is True
        and acknowledged("ExportProject").get("result") is True
        and len(export) == 3
        and Path(export[1]) == backup
        and export[2] is False,
        "Original project or backup was not confirmed.",
    )
    caption = calls["CreateSubtitlesFromAudio"]
    target = caption["call"]["object"]
    _check(0 < project.GetTimelineCount() <= 128, "Missing bounded timeline snapshot.")
    timeline = bridge._find_timeline(project, timeline_id)
    settings = {
        resolve.SUBTITLE_LANGUAGE: resolve.AUTO_CAPTION_AUTO,
        resolve.SUBTITLE_CAPTION_PRESET: resolve.AUTO_CAPTION_SUBTITLE_DEFAULT,
        resolve.SUBTITLE_CHARS_PER_LINE: 42,
        resolve.SUBTITLE_LINE_BREAK: resolve.AUTO_CAPTION_LINE_SINGLE,
        resolve.SUBTITLE_GAP: 0,
    }
    _check(
        timeline.identity == target
        and caption["call"]["arguments"] == sdk._encode([settings]),
        "Caption policy or original timeline changed.",
    )
    _check(
        isinstance(target, str)
        and bool(target)
        and acknowledged("SetCurrentTimeline").get("result") is True
        and calls["SetCurrentTimeline"]["call"]["arguments"] == {"a": [{"r": target}]},
        "Original subtitle target differs.",
    )
    if caption["reply"] is None:
        return project_id, None, pending, evidence
    answer = acknowledged("CreateSubtitlesFromAudio").get("result")
    _check(type(answer) is bool, "Invalid caption acknowledgement.")
    return project_id, answer, pending, evidence


def _terminal(failure: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    return {
        **failure,
        "error": dict(
            code="AUTO_CAPTION_ATTEMPT_RETIRED",
            message="Historical auto-caption failure. No generation was repeated.",
            retryable=False,
            details={**result, "native_verified": False, "historical": True},
        ),
    }


def _close(
    owner_path: Path,
    ledger_path: Path,
    record_path: Path,
    journal: dict[str, Any],
    archive: Path,
    guard: MarkerSlot,
    pending: MarkerSlot | None,
) -> None:
    """Resume an interrupted archive in place. Publish the owner last."""
    tag = {"kind": _TAG, "record": str(record_path)}
    terminal = dict(
        phase="completed", response=journal["response"], terminal_recovery=tag
    )
    final_ledger = {**journal["ledger"], **terminal}
    _check(
        _read(owner_path) == journal["owner"]
        and _read(ledger_path) in (journal["ledger"], final_ledger),
        "Original caption ownership changed.",
    )
    for name, digest in journal["evidence"].items():
        _check(_hash(_safe(Path(name))) == digest, "Caption evidence changed.")
    root = archive.parent
    session = journal["owner"]["session"]
    _check(
        _packet(root, archive / "operation", session).request == journal["guard"]
        and _read(record_path) == journal,
        "Caption recovery ownership changed before archival.",
    )
    if pending is not None:
        _check(
            _packet(root / "sdk-rpc", archive / "rpc", session).request
            == journal["rpc"],
            "Pending caption packet changed before archival.",
        )
        _archive(pending, archive / "rpc")
    else:
        _check(
            not _safe(root / "sdk-rpc/inbox").exists(), "Another SDK call is pending."
        )
    _archive(guard, archive / "operation")
    atomic_json(ledger_path, final_ledger)
    atomic_json(owner_path, {**journal["owner"], **terminal})


def recover(
    profile: Profile,
    request: dict[str, Any],
    native: Callable[[dict[str, Any]], Any],
) -> dict[str, Any]:
    """Inspect by default. Reconciliation never grants a new attempt."""
    args = request["arguments"]
    key = args["original_key"]
    filename = hashlib.sha256(key.encode()).hexdigest() + ".json"
    base = profile.runtime_base
    owner_path = profile.state_directory / "sdk-write-owners" / filename
    ledger_path = base / "state/sdk-operations" / filename
    record_path = _safe(profile.state_directory / "subtitle-recovery" / filename)
    owner = _read(owner_path)
    ledger = _read(ledger_path)
    command_id = str(UUID(owner["command_id"]))
    identity = UUID(command_id).hex
    original = bridge.validate_command(
        _read(base / "failed" / (command_id + ".json")), allow_expired=True
    )
    response = _read(base / "responses" / (command_id + ".json"))
    _check(
        original["action"] == _ACTION
        and original["idempotency_key"] == key
        and command_id == original["command_id"] == response["command_id"]
        and original["safety"] == {"create_backup": True, "allow_destructive": False}
        and owner["fingerprint"] == bridge._request_fingerprint(original)
        and response["status"] == "error"
        and response["result"] is None
        and response["protocol_version"] == bridge.PROTOCOL_VERSION
        and not _safe(bridge._receipt_path(base / "state", key)).exists(),
        "Expected one failed auto-caption attempt with no success receipt.",
    )
    _check(
        owner["transport"] == "lua_marker_preset",
        "Only managed Lua auto-caption evidence is supported.",
    )
    previous = _read(record_path) if record_path.exists() else None
    if previous is not None:
        _check(
            previous["kind"] == _TAG
            and previous["original"] == original
            and previous["failure"] == response
            and previous["result"]["command_id"] == command_id
            and previous["result"]["timeline_id"]
            == original["arguments"]["timeline_id"]
            and previous["result"]["state"] == "terminal_failure"
            and previous["result"]["reconciled"] is True
            and previous["result"]["creation_verified"] is False
            and previous["result"]["native_write_requested"] is False
            and previous["result"]["automatic_resume_allowed"] is False
            and previous["response"] == _terminal(response, previous["result"]),
            "Caption recovery record differs.",
        )
        tag = {"kind": _TAG, "record": str(record_path)}
        terminal = dict(
            phase="completed", response=previous["response"], terminal_recovery=tag
        )
        if owner["phase"] == "completed":
            _check(
                owner == {**previous["owner"], **terminal}
                and ledger == {**previous["ledger"], **terminal},
                "Terminal caption ownership changed.",
            )
            return {**previous["result"], "historical": True, "native_verified": False}
        _check(
            owner == previous["owner"]
            and ledger in (previous["ledger"], {**previous["ledger"], **terminal}),
            "Interrupted recovery ownership changed.",
        )
        ledger = previous["ledger"]
    _check(
        owner["phase"] == ledger["phase"] == "uncertain"
        and all(owner[k] == ledger[k] for k in ("command_id", "session", "fingerprint"))
        and not any(_safe(base / "processing").glob("*.json"))
        and not _safe(base / "commands" / (command_id + ".json")).exists(),
        "Caption command is not a settled host failure.",
    )
    generation = owner["generation"]
    session = owner["session"]
    _check(
        UUID(generation).hex == generation and UUID(session).hex == session,
        "Invalid caption session.",
    )
    root = _safe(_runtime(profile, owner["runtime"]))
    active = _snapshot(
        profile, _read(profile.state_directory / "generations" / (generation + ".json"))
    )
    _check(
        all(active[k] == owner[k] for k in ("generation", "session", "runtime")),
        "Caption generation changed.",
    )
    process = _validate_process(active["process"])
    archive = _safe(root / ("retired-caption-" + identity))
    guard = _packet(root, archive / "operation", session)
    _check(
        guard.identity == identity
        and guard.request["action"] == "sdk_operation"
        and set(guard.request) == {"session", "action", "id", "expires"},
        "Original caption guard changed.",
    )
    backup = _safe(Path(response["error"]["details"]["backup_path"]))
    _check(
        backup.parent == base / "backups"
        and backup.name.endswith(command_id + ".drp")
        and backup.is_file()
        and backup.stat().st_size > 0,
        "Missing project backup.",
    )
    op = dict(
        id=identity,
        action=_ACTION,
        fingerprint=owner["fingerprint"],
        create_backup=True,
        allow_destructive=False,
        expires=int(
            datetime.fromisoformat(
                original["expires_at"].replace("Z", "+00:00")
            ).timestamp()
        ),
    )
    timeline_id = original["arguments"]["timeline_id"]
    project_id, accepted, pending, evidence = _traces(
        root, session, op, backup, archive, timeline_id
    )
    packet = pending.request if pending else None
    result: dict[str, Any] = dict(
        command_id=command_id,
        project_id=project_id,
        timeline_id=timeline_id,
        backup_path=str(backup),
        native_write_requested=False,
        native_verified=False,
        automatic_resume_allowed=False,
        historical=False,
        caption_accepted=accepted,
        creation_verified=False,
        state="inspection",
        reconciled=False,
    )
    proofs = []
    if pending is not None:
        # A pending *readback* requires its own ACK or process-exit proof.
        pending_trace = _read(
            root / "sdk-trace" / (pending.request["arguments"]["sdk"]["id"] + ".json")
        )
        if (
            accepted is None
            or pending_trace["call"].get("method") != "CreateSubtitlesFromAudio"
        ):
            try:
                proofs = [_process_exit_proof(process), _process_exit_proof(process)]
            except (OSError, RuntimeError) as exc:
                raise bridge.BridgeOperationError(
                    "SUBTITLE_RECOVERY_REQUIRED",
                    "Unacknowledged call. Original process exit is unverified. "
                    "No packet was retired or repeated.",
                ) from exc
    result["outcome"] = (
        "unknown_after_exit"
        if accepted is None
        else "accepted_unverified"
        if accepted
        else "declined"
    )
    if previous is None and pending is None and process_alive(process):
        current = read_active(profile)
        _check(
            current == active and active["phase"] == "connected",
            "Original connected session required for subtitle observation.",
        )
        sdk = native(active)
        _, project, _ = bridge._require_project(sdk)
        _check(project.GetUniqueId() == project_id, "Current project changed.")
        snapshot = bridge._subtitle_environment(sdk, timeline_id)
        result.update(
            native_verified=True,
            subtitle_item_count=snapshot["subtitle_item_count"],
            subtitle_track_count=snapshot["subtitle_track_count"],
        )
        _check(
            read_active(profile) == active
            and process_alive(process)
            and not _safe(root / "sdk-rpc/inbox").exists(),
            "Session changed during subtitle observation.",
        )
    if not args["reconcile"]:
        return result
    bridge.validate_command(request)
    if previous is None:
        result.update(state="terminal_failure", reconciled=True)
        final = _terminal(response, result)
        previous = dict(
            kind=_TAG,
            owner=owner,
            ledger=ledger,
            original=original,
            failure=response,
            guard=guard.request,
            rpc=packet,
            process=process,
            exit_proofs=proofs,
            evidence=evidence,
            response=final,
            result=result,
        )
        _check(
            len(json.dumps(previous).encode()) <= 4 * 1024 * 1024,
            "Recovery record exceeds bound.",
        )
        record_path.parent.mkdir(exist_ok=True)
        atomic_json(record_path, previous)
    else:
        _check(
            previous["guard"] == guard.request
            and previous["rpc"] == packet
            and previous["process"] == process
            and previous["evidence"] == evidence
            and all(
                previous["result"][k] == result[k]
                for k in ("project_id", "backup_path", "caption_accepted", "outcome")
            ),
            "Interrupted recovery evidence changed.",
        )
        result = {**previous["result"], "native_verified": False, "historical": True}
    _close(owner_path, ledger_path, record_path, previous, archive, guard, pending)
    return result
