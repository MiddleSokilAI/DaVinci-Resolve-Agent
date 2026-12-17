"""Read and reconcile an acknowledged partial XML import, never resume it.

The original command, journal, ledger and owner remain byte-for-byte intact.
A separate terminal-failure record binds all evidence and a fresh native read.
An unacknowledged packet, changed generation or unrelated owner stays fenced.
"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from bridges.resolve import ResolveBridge as bridge
from providers.resolve.automatic_connection import process_alive
from providers.resolve.import_retry import _bound_reply, _hash, _safe
from providers.resolve.lua_editing import atomic_json
from providers.resolve.marker_supervisor import Profile, read_active
from providers.resolve.marker_transport import MarkerSlot
from providers.resolve.preset_channel import PresetSDKChannel
from providers.resolve.preset_envelope import read_payload
from providers.resolve.sdk_api import SDK_METHODS
from providers.resolve.xml_timeline import _verify, snapshot


def _check(condition: bool, reason: str) -> None:
    if not condition:
        raise bridge.BridgeOperationError("XML_IMPORT_REQUIRES_RECOVERY", reason)


def _digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _read(path: Path) -> dict[str, Any]:
    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in items:
            _check(key not in result, "Duplicate XML recovery evidence field.")
            result[key] = value
        return result

    with _safe(path).open("rb") as stream:
        raw = stream.read(4 * 1024 * 1024 + 1)
    _check(len(raw) <= 4 * 1024 * 1024, "XML recovery evidence exceeds bound.")

    def constant(value: str) -> Any:
        raise ValueError("Nonfinite XML recovery evidence.")

    value = json.loads(raw, object_pairs_hook=pairs, parse_constant=constant)
    _check(isinstance(value, dict), "XML recovery evidence is not an object.")
    return dict(value)


def terminal_failure(profile: Profile, owner_path: Path) -> dict[str, Any] | None:
    """Validate a separate reconciliation without changing original evidence."""
    path = profile.state_directory / "xml-reconciled" / owner_path.name
    if not _safe(path).exists():
        return None
    value = _read(path)
    owner = _read(owner_path)
    _check(
        value.get("schema") == 1
        and value.get("state") == "terminal_partial_failure"
        and value.get("command_id") == owner.get("command_id")
        and value.get("fingerprint") == owner.get("fingerprint")
        and value.get("session") == owner.get("session")
        and value.get("owner_path") == str(owner_path),
        "Invalid XML reconciliation.",
    )
    evidence = value.get("evidence")
    _check(
        isinstance(evidence, dict) and 6 <= len(evidence) <= 12300,
        "Incomplete XML reconciliation evidence.",
    )
    assert isinstance(evidence, dict)
    state = profile.runtime_base / "state"
    required = {
        owner_path,
        state / "sdk-operations" / owner_path.name,
        state / "xml-imports" / owner_path.name,
        profile.runtime_base / "failed" / (owner["command_id"] + ".json"),
        profile.runtime_base / "responses" / (owner["command_id"] + ".json"),
    }
    _check(
        {str(p) for p in required} <= set(evidence), "Missing original XML evidence."
    )
    for filename, digest in evidence.items():
        p = _safe(Path(filename))
        _check(
            p.is_relative_to(profile.runtime_base)
            or p.is_relative_to(profile.state_directory),
            "XML reconciliation evidence lies outside the profile.",
        )
        _check(p.is_file() and _hash(p) == digest, "XML recovery evidence changed.")
    response = _read(
        profile.runtime_base / "responses" / (owner["command_id"] + ".json")
    )
    observation = value.get("observation", {})
    _check(
        value.get("response") == response
        and response.get("status") == "error"
        and observation.get("native_verified") is True
        and observation.get("native_writes_sent") == 0
        and observation.get("automatic_resume_allowed") is False,
        "XML reconciliation is not a terminal observed failure.",
    )
    archive = _safe(Path(value["archive"]))
    _check(
        archive.parent.parent == _safe(Path(owner["runtime"]))
        and archive.parent.name == "reconciled-xml-" + UUID(owner["command_id"]).hex,
        "Invalid XML owner archive.",
    )
    slot = MarkerSlot.occupied(archive.parent, owner["session"], 4096)
    _check(
        slot.identity == UUID(owner["command_id"]).hex
        and slot.request["action"] == "sdk_operation",
        "XML archive owner changed.",
    )
    return value


def proof(profile: Profile, key: str) -> dict[str, Any]:
    """Caller holds operation.lock. Validate host termination and native ACKs."""
    digest = _digest(key)
    state = profile.runtime_base / "state"
    owner_path = profile.state_directory / "sdk-write-owners" / (digest + ".json")
    journal_path = state / "xml-imports" / (digest + ".json")
    ledger_path = state / "sdk-operations" / (digest + ".json")
    owner, journal, ledger = map(_read, (owner_path, journal_path, ledger_path))
    if owner.get("transport") != "lua_marker_preset":
        raise bridge.BridgeOperationError(
            "UNSUPPORTED_CAPABILITY",
            "Partial XML recovery requires managed Lua native ACKs; the original "
            "SDK write stays owned. No transport fallback or retry was sent.",
        )
    old_id = owner["command_id"]
    _check(str(UUID(old_id)) == old_id, "Invalid original XML command UUID.")
    original_path = profile.runtime_base / "failed" / (old_id + ".json")
    response_path = profile.runtime_base / "responses" / (old_id + ".json")
    original = bridge.validate_command(_read(original_path), allow_expired=True)
    response = _read(response_path)
    fingerprint = bridge._request_fingerprint(original)
    _check(
        original["action"] == "import_xml_timeline"
        and original["idempotency_key"] == key
        and original["command_id"] == old_id
        and original["safety"] == {"create_backup": True, "allow_destructive": False}
        and response.get("command_id") == old_id
        and response.get("status") == "error"
        and journal.get("phase") == "recovery_required"
        and journal.get("project_id") == original["arguments"]["expected_project_id"]
        and response.get("error", {}).get("code")
        == journal.get("error", {}).get("code"),
        "XML import has no acknowledged host failure and exact target.",
    )
    _check(
        all(x.get("fingerprint") == fingerprint for x in (owner, journal, ledger))
        and all(x.get("command_id") == old_id for x in (journal, ledger))
        and owner.get("phase") == ledger.get("phase") == "uncertain"
        and owner.get("transport") == "lua_marker_preset"
        and ledger.get("session") == owner.get("session"),
        "XML import ownership/ledger mismatch.",
    )
    active = read_active(profile)
    _check(
        active is not None
        and active.get("phase") == "connected"
        and all(
            active.get(k) == owner.get(k) for k in ("runtime", "session", "generation")
        )
        and process_alive(active["process"]),
        "Original native generation is unavailable.",
    )
    root = _safe(Path(owner["runtime"]))
    _check(root.parent == profile.runtime_base.resolve(), "Invalid original runtime.")
    # A timed-out recovery getter must not deadlock the next recovery. The
    # existing channel proof retires only an exact expired read scope; a packet
    # from the original write (even a getter inside that write) stays occupied.
    try:
        PresetSDKChannel.recover_expired_read(root, owner["session"])
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        raise bridge.BridgeOperationError(
            "XML_IMPORT_REQUIRES_RECOVERY",
            f"Pending SDK packet cannot be safely retired: {error}",
        ) from error
    _check(
        not _safe(root / "sdk-rpc/inbox").exists(),
        "An original native packet is still pending; no new call was sent.",
    )
    _check(
        not list(_safe(profile.runtime_base / "processing").glob("*.json")),
        "A canonical command is still processing.",
    )
    _check(
        not (profile.runtime_base / "commands" / (old_id + ".json")).exists(),
        "The original command is queued.",
    )
    for path in _safe(profile.state_directory / "sdk-write-owners").glob("*.json"):
        if path != owner_path and _read(path).get("phase") != "completed":
            _check(
                terminal_failure(profile, path) is not None,
                "Another native write requires recovery.",
            )
    archive = root / ("reconciled-xml-" + UUID(old_id).hex)
    slot = MarkerSlot.occupied(
        root if (root / "inbox").exists() else _safe(archive), owner["session"], 4096
    )
    _check(
        slot.identity == UUID(old_id).hex and slot.request["action"] == "sdk_operation",
        "Original native owner changed.",
    )
    evidence = {
        str(p): _hash(p)
        for p in (owner_path, journal_path, ledger_path, original_path, response_path)
    }
    count = 0
    for index, path in enumerate(_safe(root / "sdk-trace").glob("*.json")):
        _check(index < 4096, "XML SDK audit exceeds its bound.")
        trace = _read(path)
        if trace.get("operation", {}).get("id") != UUID(old_id).hex:
            continue
        count += 1
        operation = trace["operation"]
        _check(
            trace.get("phase") == "completed"
            and trace.get("session") == owner["session"]
            and path.name == trace["id"] + ".json"
            and operation.get("action") == original["action"]
            and operation.get("fingerprint") == fingerprint
            and operation.get("create_backup") is True
            and operation.get("allow_destructive") is False
            and operation.get("expires")
            == int(
                datetime.fromisoformat(
                    original["expires_at"].replace("Z", "+00:00")
                ).timestamp()
            ),
            "A native XML call has no terminal acknowledgement.",
        )
        _check(
            trace["call"].get("kind") == "root"
            or trace["call"].get("method") in SDK_METHODS,
            "Unknown native XML call.",
        )
        # PresetSDKChannel durably records this only after BOTH native exports
        # matched the request, before it clears the packet and deletes exports.
        # Their normal deletion must not invalidate a completed native ACK.
        _bound_reply(trace, trace["response"])
        for suffix in (".preset", ".ready.preset"):
            output = _safe(root / ("sdk-" + trace["id"] + suffix))
            if not output.exists():
                continue
            _check(
                output.stat().st_size <= 16 * 1024 * 1024,
                "Native XML reply exceeds bound.",
            )
            reply = read_payload(
                output, session=owner["session"], command_id=trace["id"], direction="O"
            )
            _bound_reply(trace, reply)
            _check(reply == trace.get("response"), "Native XML reply changed.")
            evidence[str(output)] = _hash(output)
        evidence[str(path)] = _hash(path)
    _check(count > 0, "No original native XML calls were found.")
    backup = _safe(Path(journal["backup_path"]))
    _check(
        backup.parent == profile.runtime_base / "backups"
        and backup.is_file()
        and backup.stat().st_size > 0,
        "Original backup is missing.",
    )
    evidence[str(backup)] = _hash(backup)
    return dict(
        active=active,
        journal=journal,
        owner=owner,
        owner_path=owner_path,
        evidence=evidence,
        response=response,
    )


def observe(native: Any, journal: dict[str, Any]) -> dict[str, Any]:
    """Only SDK getters; never select a timeline, save, import or export."""
    _, project, _ = bridge._require_project(native)
    _check(
        project.GetUniqueId() == journal["project_id"],
        "The original project is not current.",
    )
    _check(project.GetTimelineCount() <= 256, "Project timeline bound exceeded.")
    timelines = [
        project.GetTimelineByIndex(i) for i in range(1, project.GetTimelineCount() + 1)
    ]
    inventory = [dict(id=t.GetUniqueId(), name=t.GetName()) for t in timelines]
    targets = [t for t in timelines if t.GetUniqueId() == journal.get("timeline_id")]
    _check(len(targets) <= 1, "The original partial timeline is ambiguous.")
    if not targets:
        # No identity is guessed from the name. A missing target never
        # authorizes another import, including a failure before UUID journalling.
        return dict(
            project_id=journal["project_id"],
            timeline=None,
            timeline_inventory=inventory,
            matches_plan=False,
            mismatch={"code": "XML_TARGET_NOT_OBSERVED"},
            verification_scope="project_and_timeline_inventory",
            native_verified=True,
            native_writes_sent=0,
            automatic_resume_allowed=False,
            duplicate_created=False,
        )
    actual = snapshot(targets[0], require_audio_mapping=False)
    mismatch = None
    try:
        _verify(journal["plan"], actual)
    except bridge.BridgeOperationError as error:
        mismatch = dict(code=error.code, message=str(error), details=error.details)
    return dict(
        project_id=journal["project_id"],
        timeline=actual,
        timeline_inventory=inventory,
        verification_scope="exact_target_snapshot",
        audio_mapping_available=all(
            c["audio_mapping"] is not None
            for c in actual["clips"]
            if c["kind"] == "audio"
        ),
        matches_plan=mismatch is None,
        mismatch=mismatch,
        native_verified=True,
        native_writes_sent=0,
        automatic_resume_allowed=False,
        duplicate_created=False,
    )


def settle(
    profile: Profile, bundle: dict[str, Any], observation: dict[str, Any]
) -> dict[str, Any]:
    """Retain the failed result forever, release only its acknowledged guard."""
    owner, owner_path = bundle["owner"], bundle["owner_path"]
    for filename, digest in bundle["evidence"].items():
        _check(_hash(Path(filename)) == digest, "XML evidence changed during readback.")
    active = read_active(profile)
    _check(
        active is not None
        and all(
            active.get(k) == owner.get(k) for k in ("session", "runtime", "generation")
        ),
        "Native generation changed during XML recovery.",
    )
    root = Path(owner["runtime"])
    _check(
        not _safe(root / "sdk-rpc/inbox").exists(), "Native readback is still pending."
    )
    archive = _safe(root / ("reconciled-xml-" + UUID(owner["command_id"]).hex))
    slot = MarkerSlot.occupied(
        root if (root / "inbox").exists() else archive, owner["session"], 4096
    )
    _check(
        slot.identity == UUID(owner["command_id"]).hex
        and slot.request["action"] == "sdk_operation",
        "XML owner changed during readback.",
    )
    result = dict(
        schema=1,
        state="terminal_partial_failure",
        command_id=owner["command_id"],
        fingerprint=owner["fingerprint"],
        session=owner["session"],
        owner_path=str(owner_path),
        evidence=bundle["evidence"],
        archive=str(archive / "inbox"),
        observation=observation,
        response=bundle["response"],
        reconciled_at=time.time(),
    )
    target = profile.state_directory / "xml-reconciled" / owner_path.name
    _check(
        len(json.dumps(result, allow_nan=False).encode()) <= 4 * 1024 * 1024,
        "XML reconciliation exceeds its storage bound.",
    )
    _safe(target.parent).mkdir(exist_ok=True)
    if slot.path.parent == root:
        _check(not archive.exists(), "XML owner archive already exists.")
        archive.mkdir()
        slot.path.rename(archive / "inbox")
    atomic_json(target, result)
    return result
