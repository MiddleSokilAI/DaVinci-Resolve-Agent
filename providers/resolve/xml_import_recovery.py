"""Recover only a fully acknowledged, read-back XML result lost by its host."""

from __future__ import annotations

import hashlib
from typing import Any
from uuid import UUID

from bridges.resolve import ResolveBridge as bridge
from providers.resolve.lua_editing import atomic_json
from providers.resolve.marker_supervisor import Profile
from providers.resolve.marker_transport import MarkerSlot
from providers.resolve.render_process_recovery import _guard, _read


def recover_verified_xml_import(profile: Profile, command: dict[str, Any]) -> None:
    """Caller holds operation.lock. No native call or partial-write replay."""
    key = hashlib.sha256(command["idempotency_key"].encode()).hexdigest()
    owner_path = profile.state_directory / "sdk-write-owners" / (key + ".json")
    _guard(owner_path)
    if not owner_path.exists():
        return
    owner = _read(owner_path)
    if owner.get("phase") == "completed":
        return
    fingerprint = bridge._request_fingerprint(command)
    if owner.get("fingerprint") != fingerprint:
        raise RuntimeError("SDK_IDEMPOTENCY_CONFLICT")
    state = profile.runtime_base / "state"
    journal_path = state / "xml-imports" / (key + ".json")
    ledger_path = state / "sdk-operations" / (key + ".json")
    receipt_path = state / "receipts" / (key + ".json")
    for path in (journal_path, ledger_path, receipt_path):
        _guard(path)
        if not path.exists():
            return  # A partial/unknown native result stays owned and blocked.
    journal, ledger, receipt = map(_read, (journal_path, ledger_path, receipt_path))
    if journal.get("phase") != "verified" or ledger.get("phase") != "completed":
        return
    response = ledger.get("response", {})
    if (
        response.get("status") != "success"
        or response.get("command_id") != owner["command_id"]
        or any(x.get("fingerprint") != fingerprint for x in (journal, ledger, receipt))
        or journal.get("command_id") != owner["command_id"]
        or ledger.get("command_id") != owner["command_id"]
        or ledger.get("session") != owner["session"]
        or journal.get("project_id") != command["arguments"]["expected_project_id"]
        or not response.get("result")
        or response["result"] != journal.get("result")
        or response["result"] != receipt.get("result")
    ):
        raise RuntimeError("XML_IMPORT_RECOVERY_EVIDENCE_MISMATCH")
    from providers.resolve.marker_supervisor import _runtime

    root = _runtime(profile, owner["runtime"])
    _guard(root / "sdk-rpc/inbox")
    if (root / "sdk-rpc/inbox").exists():
        raise RuntimeError("XML_IMPORT_NATIVE_RPC_STILL_PENDING")
    archive = root / ("verified-xml-" + UUID(owner["command_id"]).hex)
    _guard(archive)
    base = root if (root / "inbox").exists() else archive
    slot = MarkerSlot.occupied(base, owner["session"], 4096)
    if (
        slot.identity != UUID(owner["command_id"]).hex
        or slot.request.get("action") != "sdk_operation"
    ):
        raise RuntimeError("XML_IMPORT_NATIVE_OWNER_CHANGED")
    if base == root:
        archive.mkdir(exist_ok=True)
        slot.path.rename(archive / "inbox")
    atomic_json(
        owner_path,
        {
            **owner,
            "phase": "completed",
            "response": response,
            "terminal_recovery": {
                "kind": "verified_xml_host_result",
                "journal": str(journal_path),
            },
        },
    )
