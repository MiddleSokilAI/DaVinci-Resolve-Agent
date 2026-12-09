# XML timeline import through MCP

The automatic MCP catalogue includes three XML tools (160 tools in total):

- `resolve_preview_xml_timeline`: local, bounded xmeml parsing and media search;
- `resolve_import_xml_timeline`: confirmed, backed-up assembly of one new timeline;
- `resolve_inspect_xml_timeline_import`: local original-key evidence inspection.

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
