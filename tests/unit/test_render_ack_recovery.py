"""A late StartRendering ACK frees its fence without replay or completion claims."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from test_import_retry import preset
from test_render_process_recovery import fixture

from providers.resolve import render_process_recovery as module


@pytest.mark.parametrize("accepted", [True, False])
def test_exact_late_ack_can_recover_while_original_process_lives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, accepted: Any
) -> None:
    worker, native, root, owner, ledger, command, trace = fixture(tmp_path, monkeypatch)
    t = json.loads(trace.read_text())
    wire = t["packet"]["arguments"]["sdk"]["data"]
    reply = {
        "result": accepted,
        "objects": {},
        "request_hex": wire.encode("ascii").hex(),
    }
    for suffix in (".preset", ".ready.preset"):
        preset(root / ("sdk-" + t["id"] + suffix), t["session"], t["id"], reply)
    monkeypatch.setattr(
        module,
        "_process_exit_proof",
        lambda p: pytest.fail(
            "Do not require process exit after an exact native acknowledgement"
        ),
    )
    module.recover_exited_render_starts(worker.profile)
    value = json.loads(owner.read_text())
    assert value["phase"] == "completed"
    assert value["response"]["error"]["code"] == "ORIGINAL_RENDER_START_ACKNOWLEDGED"
    assert value["response"]["error"]["details"]["native_start_accepted"] is accepted
    assert value["response"]["error"]["details"]["render_completion_verified"] is False
    result = module.replay_exited_render(worker.profile, command)
    assert result is not None
    assert result["error"] == value["response"]["error"]
    assert native.project.render_start_count == 0
    assert not (root / "inbox").exists() and not (root / "sdk-rpc/inbox").exists()
    assert len(list(root.glob("sdk-" + t["id"] + "*.preset"))) == 2


@pytest.mark.parametrize("changed", ["reply", "wire", "result", "missing_ready"])
def test_unbound_late_ack_remains_fenced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: Any
) -> None:
    worker, native, root, owner, ledger, command, trace = fixture(tmp_path, monkeypatch)
    t = json.loads(trace.read_text())
    wire = t["packet"]["arguments"]["sdk"]["data"]
    reply = {"result": True, "objects": {}, "request_hex": wire.encode("ascii").hex()}
    if changed == "wire":
        reply["request_hex"] = b"{}".hex()
    if changed == "result":
        reply["result"] = "true"
    for suffix in (".preset", ".ready.preset"):
        if changed == "missing_ready" and suffix == ".ready.preset":
            continue
        if changed == "reply" and suffix == ".ready.preset":
            reply = {**reply, "result": False}
        preset(root / ("sdk-" + t["id"] + suffix), t["session"], t["id"], reply)
    before = owner.read_bytes(), ledger.read_bytes()
    with pytest.raises((RuntimeError, ValueError)):
        module.recover_exited_render_starts(worker.profile)
    assert before == (owner.read_bytes(), ledger.read_bytes())
    assert (root / "inbox").exists() and (root / "sdk-rpc/inbox").exists()
    assert native.project.render_start_count == 0
