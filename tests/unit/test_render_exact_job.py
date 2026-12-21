"""A selected export never starts an unrelated queued job or creates a duplicate."""

from pathlib import Path
from typing import Any

import pytest
from test_resolve_bridge_writes import FakeResolve, _command, _run_command

from bridges.resolve.ResolveBridge import collect_bridge_state


def test_two_jobs_start_only_selected_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "profile"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    native = FakeResolve()
    timeline = native.project.media_pool.CreateEmptyTimeline("Render")
    native.project.SetCurrentTimeline(timeline)
    state = collect_bridge_state(native)

    def prepare(name: str, identity: str) -> dict[str, Any]:
        result = _run_command(
            tmp_path,
            native,
            state,
            _command(
                identity,
                "prepare_render_job",
                {"custom_name": name},
                idempotency_key=name,
            ),
        )
        assert result["status"] == "success"
        prepared = result["result"]
        assert isinstance(prepared, dict)
        return prepared

    first = prepare("One", "prepare-1")
    second = prepare("Two", "prepare-2")
    assert prepare("Two", "prepare-replay") == second
    assert len(native.project.render_jobs) == 2
    calls: list[tuple[list[str], bool]] = []
    start = native.project.StartRendering

    def selected(job_ids: list[str], interactive: bool) -> bool:
        calls.append((job_ids, interactive))
        return start(job_ids, interactive)

    monkeypatch.setattr(native.project, "StartRendering", selected)
    outcomes = []
    for identity in ("start-1", "start-replay"):
        outcomes.append(
            _run_command(
                tmp_path,
                native,
                state,
                _command(
                    identity,
                    "start_render_job",
                    {"job_id": second["job_id"]},
                    idempotency_key="exact-start",
                ),
            )
        )
    assert outcomes[0]["status"] == "success"
    assert outcomes[0]["result"] == outcomes[1]["result"]
    assert calls == [([second["job_id"]], False)]
    assert native.project.render_statuses[first["job_id"]]["JobStatus"] == "Ready"
    assert len(native.project.render_jobs) == 2
