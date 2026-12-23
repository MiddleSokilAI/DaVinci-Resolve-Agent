# Observe native render jobs without taking over the desktop

`resolve_get_render_queue` reads the current project's native queue, including
jobs created in Deliver. It does not prepare jobs, change the current timeline,
open projects, bootstrap a connection, invoke dialogs or start rendering.

```json
{
  "expected_project_id": "EXACT-PROJECT-UUID",
  "timeline_id": "EXACT-TIMELINE-UUID",
  "timeout_seconds": 7
}
```

Omit `timeline_id` to list the current project's whole queue. The result contains
native job IDs, descriptors, per-job status and project-wide rendering state.
Supply `job_id` to observe exactly one job. A native job that has only a timeline
name is bound to a UUID only when that name is unique in the project inventory.
Missing or ambiguous bindings are reported, never inferred from the selected
timeline. Observation is bounded to 128 jobs and 4096 timeline identities; an
oversized inventory is rejected rather than silently truncated.

`resolve_verify_native_render_output` checks an exact manual/native MP4:

```json
{
  "expected_project_id": "EXACT-PROJECT-UUID",
  "timeline_id": "EXACT-TIMELINE-UUID",
  "job_id": "EXACT-NATIVE-JOB-ID",
  "output_file": "G:/Videos/example.mp4",
  "timeout_seconds": 7
}
```

The file must be inside the configured media roots and match the native job's
directory and filename. A passing result requires native completion at 100%, a
non-empty file and unchanged file metadata across the check. The result reports
`media_decoded=false`; file and queue checks are not visual, audio or decoded
media QC. It never starts or recreates a job. The existing
`resolve_verify_render_output` retains its managed-export path policy.

## Deadlines and existing operations

For automatic-backend `video_agent_capabilities(verify_connection=true)` the
caller timeout covers the observation and report collection together. A timeout
returns `connected=null`, evidence `NATIVE_OBSERVATION_TIMEOUT`, and blocker
`native_verification_pending`. It means waiting for evidence, not a proven
disconnection. Exactly one read is requested; no automatic project opening,
bootstrap or duplicate verification through the marker backend is performed.
The default cached report sends no native request and does not wait for the
managed operation gate.

Queue/file tools return `state=pending` on their read deadline. Expired queued
observations cannot start later. An already executing getter may finish after
the caller returns; its transport ownership is retained. Native writes are not
cancelled, replayed or recovered by these tools.

`resolve_get_project` also uses a bounded observation of an existing session in
automatic mode. It reports the original uncertain-write fence before entering
any bootstrap. A timeout returns `NATIVE_OBSERVATION_TIMEOUT` with unknown
liveness. The read does not restart Resolve, open a project or rotate a session.

Unknown-write fences still apply. For an acknowledged partial XML import use
`resolve_inspect_xml_timeline_import(idempotency_key=ORIGINAL_KEY)` first, then
`resolve_recover_xml_timeline_import(original_key=ORIGINAL_KEY, reconcile=false)`.
Only after its exact original command, journal and RPC acknowledgements are
validated may `reconcile=true` record the terminal partial failure and release
that original guard. Recovery does not append clips, resume the import, generate
a new key, select a timeline or erase original evidence. An unknown write stays
fenced. See [XML import and recovery](xml-timeline-import.md).

An expired `sdk_operation` inbox with zero marker receipts is not proof that no
SDK write occurred: SDK ownership, per-RPC acknowledgements and the canonical
import journal are separate evidence. The original operation must be reconciled
through its original key. A client catalogue with only
`resolve_inspect_xml_timeline_import` can inspect that historical journal safely,
but cannot release the SDK guard. Do not substitute a marker retry, a new key,
manual inbox cleanup or a direct invocation of unmerged recovery code. Deploy a
merged main package and expose `resolve_recover_xml_timeline_import` in that
actual client first; live recovery still requires its strict native readback.

For an agent-prepared export, `resolve_start_render_job` starts exactly the
specified job using `StartRendering([job_id], false)`. Preparation and start keep
their existing backups, stable keys and duplicate/uncertain-write guards. These
new observation tools do not authorize starting manual Deliver jobs or Render
All.

## Deployment and client catalogue

The code and the client catalogue are separate verification boundaries:

1. Merge reviewed changes into upstream main. Fetch and record its full SHA;
   build and verify the package in an isolated checkout. Never install a PR
   branch into the working agent.
2. Wait until the current render and owned native operations have a known
   outcome. An authorized update must preserve the profile, original keys,
   receipts, backups and runtime history. Do not restart Resolve or clear an
   inbox to force an update.
3. Activate the verified main package through the managed installation workflow.
   The Lua session bundle is immutable: new Lua prefetch behavior needs a managed
   session upgrade at a safe idle boundary, not file replacement under the
   running native loop.
4. Reconnect only the affected MCP client using its supported reload mechanism.
   Do not restart a shared desktop client during another chat's render. If the
   client cannot reload safely, retain the catalogue mismatch as unresolved.
5. Inspect `tools/list` in the actual consuming chat. The automatic backend provides 168
   tools, including recovery and both render observation tools. A package
   provenance record or a separate stdio test alone is not current-chat proof.
6. Perform read-only native smoke checks with exact project/timeline IDs, then
   verify the resulting manual job file after completion. Do not restart or
   prepare a render just to test observations.

Automated SDK doubles, real Lua execution in fixtures and MCP protocol tests
do not establish live responsiveness, focus preservation or successful
verification of a production render. Record that evidence separately after an
authorized main deployment.
