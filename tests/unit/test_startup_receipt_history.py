"""Large terminal history is audited without dropping evidence or unknowns."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from test_project_open_service import Fixture

from providers.resolve import startup_diagnostics
from providers.resolve.project_open_service import ProjectOpenError
from providers.resolve.startup_diagnostics import MAX_RECEIPTS, inspect_startup


def history_receipts(root: Path, count: int = 167) -> list[Path]:
    folder = root / "receipts"
    folder.mkdir(exist_ok=True)
    paths = []
    for index in range(count):
        path = folder / f"{index:064x}.json"
        path.write_text(
            json.dumps(
                {
                    "status": "completed" if index % 2 == 0 else "rejected",
                    "fingerprint": f"{index:064x}",
                    "command_id": f"{index:032x}",
                    "result": {"action": "completed operation"},
                    "error": "DEFINITE_REJECTION",
                }
            ),
            encoding="utf-8",
        )
        paths.append(path)
    return paths


@pytest.mark.parametrize("count", [167, MAX_RECEIPTS])
def test_large_terminal_history_clears_preflight_without_native_work(
    tmp_path: Path,
    count: int,
) -> None:
    fixture = Fixture(tmp_path)
    paths = history_receipts(fixture.root, count)
    before = {p.name: p.read_bytes() for p in paths}
    evidence = inspect_startup(fixture.root)
    assert evidence["recovery"]["status"] == "inspected"
    assert evidence["recovery"]["receipt_count"] == count
    assert evidence["recovery"]["pending_receipt_count"] == 0
    fixture.service()._native_clear("f" * 64)
    assert {p.name: p.read_bytes() for p in paths} == before
    assert len(list((fixture.root / "receipts").iterdir())) == count
    assert fixture.opens == fixture.native_calls == []
    assert fixture.startups == []


@pytest.mark.parametrize(
    "defect",
    [
        "pending",
        "unknown",
        "fingerprint",
        "command_id",
        "result",
        "error",
        "invalid_json",
        "duplicate_key",
        "oversize",
        "linked",
        "filename",
    ],
)
def test_unverified_receipt_after_128_remains_fenced(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    defect: str,
) -> None:
    fixture = Fixture(tmp_path)
    paths = history_receipts(fixture.root)
    path = paths[-1]
    value: dict[str, Any] = json.loads(path.read_text())
    if defect in {"pending", "unknown"}:
        value["status"] = defect
    elif defect in {"fingerprint", "command_id"}:
        value[defect] = "invalid"
    elif defect == "result":
        value["result"] = []
    elif defect == "error":
        value.update(status="rejected", error=None)
    payload = json.dumps(value)
    if defect == "invalid_json":
        payload = "broken JSON"
    elif defect == "duplicate_key":
        payload = '{"status":"completed",' + payload[1:]
    elif defect == "oversize":
        payload = json.dumps({**value, "result": {"large": "x" * 65536}})
    elif defect == "linked":
        original = Path.is_symlink
        monkeypatch.setattr(Path, "is_symlink", lambda p: p == path or original(p))
    elif defect == "filename":
        renamed = path.with_name("not-a-receipt.json")
        path.rename(renamed)
        path = paths[-1] = renamed
    path.write_text(payload, encoding="utf-8")
    before = {p.name: p.read_bytes() for p in paths}
    with pytest.raises(ProjectOpenError, match="NATIVE_OPERATION_REQUIRES_RECOVERY"):
        fixture.service()._native_clear("f" * 64)
    assert {p.name: p.read_bytes() for p in paths} == before
    assert fixture.opens == fixture.native_calls == []
    assert fixture.startups == []


def test_history_beyond_hard_bound_does_not_clear(tmp_path: Path) -> None:
    fixture = Fixture(tmp_path)
    paths = history_receipts(fixture.root, MAX_RECEIPTS + 1)
    with pytest.raises(ProjectOpenError, match="NATIVE_OPERATION_REQUIRES_RECOVERY"):
        fixture.service()._native_clear("f" * 64)
    assert len(paths) == len(list((fixture.root / "receipts").iterdir()))
    assert fixture.opens == fixture.native_calls == []
    assert fixture.startups == []


def test_original_key_resumes_after_preownership_audit_failure_without_duplicate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = Fixture(tmp_path)
    paths = history_receipts(fixture.root)
    before = {p.name: p.read_bytes() for p in paths}
    with monkeypatch.context() as legacy:
        legacy.setattr(startup_diagnostics, "MAX_RECEIPTS", 128)
        with pytest.raises(
            ProjectOpenError, match="NATIVE_OPERATION_REQUIRES_RECOVERY"
        ):
            fixture.open()
    # This audit precedes ownership/dispatch; it must not invent an Open receipt.
    assert not fixture.receipt_path().exists()
    assert fixture.opens == fixture.native_calls == []
    fixture.open()
    assert fixture.open()["replayed"] is True
    assert len(fixture.opens) == 1
    saved = json.loads(fixture.receipt_path().read_text(encoding="utf-8"))
    assert saved["status"] == "completed"
    assert {p.name: p.read_bytes() for p in paths} == before
    assert fixture.startups == []
