# XML timeline import through MCP

The automatic MCP catalogue includes four XML tools (165 tools in total):

- `resolve_preview_xml_timeline`: local, bounded xmeml parsing and media search;
- `resolve_import_xml_timeline`: confirmed, backed-up assembly of one new timeline;
- `resolve_inspect_xml_timeline_import`: local original-key evidence inspection.
- `resolve_recover_xml_timeline_import`: fresh readback of an acknowledged partial
  import, with optional terminal-failure reconciliation and no native writes.

The implementation uses the canonical SDK command queue. Both the Python SDK and
managed Lua SDK run the same assembly code. It does not invoke a native import
dialog, simulate input, evaluate scripts supplied in XML or change project settings.
The managed session must expose the new SDK policy methods; a cached old session
is not proof of support. `video_agent_capabilities` reports `xml_timeline_import`.

## Review and apply

```json
{
  "tool": "resolve_preview_xml_timeline",
  "arguments": {
    "xml_path": "G:/Videos/Example/review.xml",
    "name": "Example - review 4K 24",
    "media_roots": ["G:/Videos/Example"]
  }
}
```

Review the returned resolution, FPS, start frame, clips, gain, resolved media and
`plan_hash`. The hash binds the XML bytes, resolved paths and source size/mtime
metadata. It is not a content hash of every video file. No native call occurs.

```json
{
  "tool": "resolve_import_xml_timeline",
  "arguments": {
    "xml_path": "G:/Videos/Example/review.xml",
    "name": "Example - review 4K 24",
    "media_roots": ["G:/Videos/Example"],
    "plan_hash": "<hash returned by preview>",
    "expected_project_id": "<freshly verified disposable project UUID>",
    "idempotency_key": "example-xml-review-001",
    "confirm_import": true,
    "timeout_seconds": 300
  }
}
```

The worker verifies the exact current project and rejects an existing timeline
name before import. It saves/exports a DRP backup, imports only missing sources,
creates a new empty timeline, applies its own FPS/resolution before clips, replaces
its empty default tracks with the reviewed video layout and Stereo audio, then
appends explicit source ranges. Static audio gain uses `AudioVolume` in dB, not a
linear volume property. Original Media Pool audio mapping is left unchanged.
Each new audio item is explicitly routed as Stereo, physical channel 1 to L and
2 to R, using `SetSourceAudioChannelMapping`. The native getter must confirm both
routes and an unmuted Stereo track. At least two embedded source channels and no
linked audio are required. Missing SDK mapping methods return an explicit error;
the agent does not open Clip Attributes or fall back to desktop input.

The retained Resolve 21.2.0.6 native ACK reports start=36, end=535 as duration=499.
The XML adapter now follows the same exclusive-out convention as canonical clip
insertion: it sends out=536 for a 500-frame clip starting at 36, and verifies the
exclusive source end. The XML-only inclusive-end test double has been corrected.
Every append still requires exact native range/duration readback;
there is no calibration append, automatic corrective append or retry on mismatch.

The readback includes track format, frame bounds, media paths, source ranges,
enable state, properties, static gain and markers. Every prior timeline snapshot
and global project settings must still match. The previous timeline selection is
restored before a successful receipt is committed. Repeated path separators from
native `MediaFilePath` are normalized only for comparison.

## Supported XML and failures

This is a deliberately bounded xmeml assembly import, rather than a general
`ImportTimelineFromFile` wrapper. That API has no documented option for enforcing
Stereo or custom timeline settings. This implementation makes those requirements
explicit and checks the result.

- One UTF-8 progressive integer-FPS video sequence, 1-120 fps, dimensions 16-8192 pixels.
- Up to 8 tracks of each type, 1000 clips and a 4 MB XML file.
- Local `file:` media URLs. Search is limited to 8 allowlisted roots / 20000
  entries. Exact paths are preferred; a relocated filename must resolve uniquely.
- Missing or ambiguous sources return `XML_MEDIA_UNRESOLVED` with a structured
  `details.unresolved_media` list before native writes. No relink dialog is opened.
- Static audiolevels gain, enabled flags and chapter markers are preserved.
  Multiple markers at the same frame are combined without losing their text.
- Nested timelines, unbaked transitions/generators, retiming, mixed frame rates,
  source-channel remapping, links and other effects are refused. They are never
  silently dropped. Bake those operations into media before using this importer.
- External DTDs, entities, processing instructions, network URLs and linked paths
  are rejected. Native media metadata is never rewritten to normalize separators.

The live SDK itself can reject settings, media or source ranges. That leaves a
retained partial timeline and a recovery fence; no automatic deletion or new-key
retry is performed. The operation has a 300-second command budget. A timeout is
not proof that the native write failed.

## Same-key replay and recovery

The original key owns the full operation, not one append call. Terminal replay
returns its original result before connection/bootstrap. Concurrent commands use
the canonical operation lock. An uncertain command fences both its original key
and attempts to bypass it with a new key.

Inspect without launching Resolve or dispatching native work:

```json
{"tool":"resolve_inspect_xml_timeline_import","arguments":{"idempotency_key":"example-xml-review-001"}}
```

The result labels retained host evidence as `native_verified: false`; it is not a
fresh liveness check. Journals retain the plan, backup, command UUID, target UUID
when known, previous timelines and verification state under `state/xml-imports`.
If all native writes/readback finished and the canonical receipt + terminal SDK
ledger agree, same-key replay can recover a lost host result without native calls.
A partial/unknown native outcome remains blocked for acknowledgement/readback;
its journal is never reset and another key must not be used.

For a partial import whose original host command has failed, request fresh native
readback without readiness, bootstrap, timeline selection or native writes:

```json
{"tool":"resolve_recover_xml_timeline_import","arguments":{"original_key":"example-xml-review-001","reconcile":false,"timeout_seconds":120}}
```

This requires the original live generation, exact current project, matching
host failure/journal/ledger and a durable verified native ACK trace for **every**
original RPC. The channel writes `phase:completed` only after both exports match
the exact request, then deletes those temporary exports. Recovery validates the
retained response/request binding; any remaining exports must also agree.
An occupied SDK packet, nonterminal call, unrelated owner or changed evidence is
refused. The result includes actual clips, ranges, media, tracks, audio routes and
the plan mismatch; it explicitly prohibits resuming the import.
When the target UUID was never journalled or the target was removed, the result
reports the native timeline inventory and `XML_TARGET_NOT_OBSERVED`; it does not
guess a replacement identity by name. A resident SDK without audio-route getters
can return ranges and clips with `audio_mapping_available:false`; missing mapping
is never reported as verified Stereo. New imports still require that readback.
The recovery workflow is reported separately from XML assembly, so lack of the
new write/mapping methods does not hide the recovery entry points.
Its `timeline.xml_recovery` capability is limited to the managed Lua transport,
which retains per-RPC native ACK exports. An uncertain external Python SDK write
returns `UNSUPPORTED_CAPABILITY` and remains owned; process traces alone are not
used to release that fence or switch transport. Save, DRP backup, review positioning,
channel inspection and XML assembly use the shared SDK implementation on both routes.

`reconcile:true` retains that fresh readback as a separate terminal partial-failure
record under `config/managed-free/xml-reconciled`. It archives only the acknowledged
SDK guard. Original command, response, journal, SDK ledger and owner bytes are
preserved. Subsequent ordinary calls can run; replay of the original import key
returns its original failure, never a new timeline or an invented success. Evidence
hashes and the archived guard are validated whenever this record is consulted.
Missing native ACKs remain fenced even when a timeline or finished media exists.

## Background project utilities

All tools below use the same canonical SDK/Lua data channel and exact project ID.
They have no mouse, keyboard, clipboard, window activation or Computer Use path.

| Tool | Behaviour |
| --- | --- |
| `resolve_get_audio_channel_mapping(expected_project_id, timeline_id)` | Read track formats and each clip's physical source channel routes without selecting it. |
| `resolve_save_project(expected_project_id, idempotency_key)` | Save the current project and retain a local DRP backup; replay returns the receipt. |
| `resolve_export_project_backup(expected_project_id, idempotency_key)` | Save/export a unique DRP into managed local backups; return its path without a file dialog. |
| `resolve_prepare_timeline_review(expected_project_id, timeline_id, idempotency_key)` | Back up, select the exact timeline, position its first frame, read back and save; no playback or activation. Integer, non-drop-frame FPS only. |

Timeline selection was already available as `resolve_set_current_timeline`.
`video_agent_capabilities` now also reports project save/backup, timeline review
and audio-channel inspection. An old resident session may lack new SDK policy
methods even if the native application supports them; runtime discovery must
confirm them. Unavailability never authorizes desktop takeover.

Render-start recovery separately accepts only the two exact matching late native
StartRendering acknowledgement exports bound to the original request. This can
retire its fence while Resolve stays running, without resending StartRendering.
It reports whether native start was accepted, and explicitly does not claim the
render completed. Without those acknowledgements, a finished MP4 is insufficient
to resolve an uncertain write in the still-running original process.

## Verification boundary

Unit tests use SDK doubles and the actual MCP facade/queue/worker. The supplied
v007 XML was parsed offline and compared with its assembly: V1=56, V2=2, A1=3,
3840x2160/24, 11556 frames, start 86400, exclusive end 97956, audio gain
-2.8/+0.4/-2.8 dB. This is not native proof of the new importer. Existing DRP files
prove a previous UI import and manual corrections, not this MCP implementation.

Native smoke is pending. Do not install an unmerged branch or switch away from a
project being reviewed to run it. After merged-main deployment, use
`scripts/smoke_xml_timeline.py --help`: it requires an already open disposable
project named `MCP XML Smoke ...`, its exact UUID, an explicit opt-in and a stable
key. It tests import + replay via MCP and retains its output report. It never
creates/opens a project, launches a render, deletes a timeline or controls the UI.

The 4K/60 regression fixture imports 22 V1 clips and Stereo A1, 10 markers and
10980 frames, including the 500-frame first clip at source in=36. Tests exercise
the actual MCP facade and the Lua 5.1 method guard, including refusal of save,
export and audio remapping from recovery read scopes. These are automated tests,
not new native Resolve proof. The retained production trace establishes the
off-by-one cause; the existing v002 DRP establishes a prior UI/manual result only.
Parallel work in another application has not been re-tested against live Resolve
for these changes. That check remains part of the isolated native acceptance run.
