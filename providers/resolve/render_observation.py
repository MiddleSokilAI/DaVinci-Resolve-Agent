"""Read the current project's native render queue, including Deliver jobs."""

from __future__ import annotations

from typing import Any

from bridges.resolve import ResolveBridge as bridge

OBSERVATIONS = {"probe_connection", "get_render_queue", "get_current_project"}


def validate(args: dict[str, Any]) -> None:
    if set(args) - {"expected_project_id", "timeline_id", "job_id"} or (
        "expected_project_id" not in args
    ):
        raise ValueError("Render queue requires an exact project identity.")
    for key, value in args.items():
        if (
            not isinstance(value, str)
            or not 1 <= len(value) <= 128
            or value != value.strip()
            or any(ord(c) < 32 for c in value)
        ):
            raise ValueError("Render identities must be clean bounded strings.")
        if key == "job_id":
            bridge._validate_render_job_arguments("get_render_job_status", {key: value})


def read(native: Any, args: dict[str, Any]) -> dict[str, Any]:
    """No timeline selection or ownership inference from the current timeline."""
    validate(args)
    manager = native.GetProjectManager()
    project = None if manager is None else manager.GetCurrentProject()
    if project is None or project.GetUniqueId() != args["expected_project_id"]:
        raise bridge.BridgeOperationError(
            "PROJECT_CONTEXT_CHANGED", "The requested project is not current."
        )
    count = project.GetTimelineCount()
    if type(count) is not int or not 0 <= count <= 4096:
        raise ValueError("Native timeline inventory exceeds the observation bound.")
    timelines: dict[str, list[str]] = {}
    ids = set()
    for index in range(1, count + 1):
        timeline = project.GetTimelineByIndex(index)
        identity, name = timeline.GetUniqueId(), timeline.GetName()
        if not isinstance(identity, str) or not identity or identity in ids:
            raise ValueError("Invalid native timeline identity.")
        ids.add(identity)
        timelines.setdefault(str(name), []).append(identity)
    target = args.get("timeline_id")
    if target is not None and target not in ids:
        raise bridge.BridgeOperationError(
            "TIMELINE_NOT_FOUND", "Exact timeline missing."
        )
    jobs = project.GetRenderJobList()
    if not isinstance(jobs, list) or len(jobs) > 128:
        raise ValueError("Native render queue exceeds the 128-job observation bound.")
    seen = set()
    results, unresolved = [], []
    for job in jobs:
        if not isinstance(job, dict):
            raise ValueError("Native render job must be an object.")
        identity = job.get("JobId")
        bridge._validate_render_job_arguments(
            "get_render_job_status", {"job_id": identity}
        )
        if identity in seen:
            raise ValueError("Duplicate native render job identity.")
        seen.add(identity)
        if args.get("job_id") is not None and identity != args["job_id"]:
            continue
        # Resolve commonly supplies TimelineName, not a timeline UUID. Bind
        # only an unambiguous inventory match; never assume current timeline.
        name = job.get("TimelineName")
        if name is not None and not isinstance(name, str):
            raise ValueError("Native timeline name must be text.")
        matches = timelines.get(name or "", [])
        timeline_id = matches[0] if len(matches) == 1 else None
        if "TimelineId" in job:
            declared = job["TimelineId"]
            if declared not in ids or (matches and declared not in matches):
                raise ValueError("Native render job timeline identity conflicts.")
            timeline_id = declared
        row = dict(job_id=identity, timeline_id=timeline_id, job=dict(job))
        if target is not None and timeline_id is None:
            unresolved.append(row)
            continue
        if target is not None and timeline_id != target:
            continue
        status = project.GetRenderJobStatus(identity)
        if not isinstance(status, dict):
            raise ValueError("Native render status must be an object.")
        row.update(
            status=dict(status), timeline_binding_verified=timeline_id is not None
        )
        results.append(row)
    if args.get("job_id") is not None and not results:
        raise bridge.BridgeOperationError(
            "RENDER_JOB_CONTEXT_UNVERIFIED",
            "Job is absent or its timeline is unverified.",
            details={"unresolved_jobs": unresolved},
        )
    current = manager.GetCurrentProject()
    if current is None or current.GetUniqueId() != args["expected_project_id"]:
        raise bridge.BridgeOperationError("PROJECT_CONTEXT_CHANGED", "Project changed.")
    return dict(
        project_id=args["expected_project_id"],
        timeline_id=target,
        rendering_in_progress=project.IsRenderingInProgress(),
        jobs=results,
        unresolved_jobs=unresolved,
        native_writes_sent=0,
        ownership="native_queue_only_not_agent_preparation",
    )
