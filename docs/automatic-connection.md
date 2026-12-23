# Automatic Resolve connection

The standard `davinci-agent-mcp` command defaults to `--backend auto`. It exposes
the union of the main workflow and managed Free tool catalogues: 168 distinct
tools. Discovery and offline workflows do not launch Resolve.

Automatic-backend capability verification and render queue observation use a
bounded read of an existing session. They do not bootstrap or open a project
during a render. A deadline leaves native liveness unknown and reports waiting;
see [render observation](render-observation.md) for commands and deployment
boundaries. Ordinary native workflows retain automatic connection readiness.

For a native operation, the agent starts its hidden per-user watcher, launches
the official Resolve executable when needed, and connects the fixed managed
bridge. It can reopen an exact saved project from a previously verified project
open receipt, including its UUID, database and folder. It does not guess a
project when that history is absent. An already open project is preserved.

`resolve_free_connection_status` only attaches to the current project. It never
launches Resolve or reopens a project from history. When no project is available,
it returns a structured error with `connected=false`,
`native_roundtrip_verified=false` and `liveness_source=local_connection_diagnostics`.
A successful bootstrap still delegates to a new correlated native status request;
host state and cached project identity cannot establish live connection.
Diagnostic dispatch and uncertainty fields remain `null` when the failed layer
cannot establish them; a status error never resolves an earlier mutation.

Project-open refusals retain `cause_code` in the original receipt and its replay.
For example, a catalogue refusal is reported with its specific library-layout
code instead of being reduced to `UI_OPEN_REJECTED`. The catalogue accepts
Resolve's auxiliary `Batch Renders/<job-uuid>.xml` directory after a render;
its XML is never opened or used as project identity. Unknown or nested layouts,
linked paths, live database sidecars and ambiguous project identities remain
blocked. An uncertain Open is never repeated with a new key.

No manual console, script launch, protocol selection or per-operation MCP
reconnection is needed. Existing clients of the canonical filesystem queue can
use the worker without replacing their cached tool catalogue. Client discovery
is still necessary to learn newly registered tool names.

When the bound editor is minimized, the enabled automatic Windows bootstrap
restores it once with `SW_SHOWNOACTIVATE`, without a separate restore approval.
It does not send mouse/keyboard input or call a foreground/focus API. The driver
checks the original PID, process start time, executable, HWND, window caption,
modal state and managed script hash again before dispatch. Every background
attempt, including normal and maximized windows, captures the foreground HWND
and subscribes to foreground events. A transient focus change remains a failure
even if focus returns before the final snapshot. The observer is disposed on
success and failure; it never restores focus or blocks the user's input.

The background path does **not** expand or show Workspace, Scripts or Utility
menus. On Windows x64 with Qt 5.15.2, the bundled native adapter prepares the hidden leaf
on the existing GUI thread: it emits only the fixed menus' `aboutToShow` signals
and lays out the hidden menu. A thread-scoped Windows hook delivers a fixed,
nonce-bound request to the original HWND, PID and process creation time. The
helper accepts no source text, method selectors or user-supplied coordinates.
Both native DLLs have pinned SHA-256 hashes and a binding to their bundled source.
The host holds their files against replacement while using them; the host shim
has no Qt imports and loads its fixed worker only inside the target process.

A local CBT guard denies activation/focus requests on that GUI thread only
during synchronous hidden-menu preparation. It consumes no mouse or keyboard
input and does not lock input globally or correct foreground focus afterward.
Preparation never invokes a script or a project API. A second request with a new
nonce rechecks the original window, foreground and fixed script on the GUI thread,
then queues only the zero-argument `QAction::trigger` Qt slot. The queued event is
owned by Resolve's already loaded Qt modules; it retains no callback or lambda
from the helper DLL. The hook and activation guard finish before the resident
script executes. No script source or object/method selector comes from MCP.

This path does not require external MSAA: a live PR40 check found the correct Qt
script, but its hidden native menu's external MSAA object had zero children.
The adapter refused before dispatch with `SCRIPT_ACCESSIBILITY_UNAVAILABLE`.
Only `BACKGROUND_QT_UNAVAILABLE` permits the existing exposed MSAA leaf fallback;
focus, identity, source-pin and menu refusals never try another dispatch API.
Ambiguous/disabled leaves and unexpected popups refuse without activating menus.

Foreground, observer and script-action refusals leave the generation in
`recovery_required`. Focus failures and uncertain script dispatch remain fenced.
An old `BACKGROUND_SCRIPT_ACTION_UNAVAILABLE` or `SCRIPT_ACCESSIBILITY_UNAVAILABLE`
refusal with definite
`dispatch_started=false` and no native startup evidence permits one audited
bridge-start retry per verified adapter revision. It preserves the generation,
session, runtime, original project operation key and receipts; a bounded audit
records each attempt; a separate optional field retains the latest prior refusal
code. The existing audit entry shape stays readable by connected older clients.
All SDK owners, runtime history and native receipts are
audited under the existing operation lock before retry. Unknown writes still
block recovery. A second missing-leaf refusal under the same revision does not
dispatch again. Project creation uses this same recovery without resubmitting
its native Create operation. No other editing operation is retried by bootstrap.

Qt may report the generic UIA name `Resolve` for a minimized editor. Inspection
reads the native caption on the same process-owned HWND to recover its project
name hint; conflicting specific UIA/native titles are rejected. Neither caption
is proof of the native project UUID. Inspection itself never restores a window.
Normal and maximized placement after restoration are both accepted.

The restore primitive follows Microsoft's
[`SW_SHOWNOACTIVATE` contract](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-showwindow).
Offline regression tests cover the dispatch guards, and a private owned Win32
fixture on a private, never switched desktop verifies restoration without
foreground change. PR39's integrated live check subsequently restored the editor
but observed focus loss during bootstrap. The revised adapter has native proof
in an owned Qt 5.15.2 process on a private, never switched Windows desktop:
initially empty lazy menus, generic Qt title with a specific Win32 caption,
150% scaling, blocked activation during preparation, one queued dispatch,
no popup display and rejection of a second invocation. Regression fixtures also
disable the external MSAA client provider and run a resident script body: neither
blocks the queued path or keeps the native guard active. Missing, duplicate and
disabled leaves refuse before dispatch. The child checks its actual desktop
before importing Qt or creating a window. These tests do not establish native
acceptance in Resolve; that remains pending after merged-main deployment.
They do not restore or modify the working Resolve. A fresh correlated Lua/native
project response is still required before MCP reports a live connection.

## Configuration

Use the installed `davinci-agent-mcp` executable as the stdio command, with no
backend arguments. An existing managed profile can be supplied with
`--managed-profile <absolute-profile.json>`. The default profile lives at
`<data-root>/config/managed-free/profile.json`; its runtime matches the configured
agent runtime. Initial media scope comes from existing local media configuration.
An explicitly disabled profile stays disabled.

`--enable-windows-recording-ui` enables the existing fixed Windows audio-control
adapters. It does not start recording. Those adapters retain their own preflight,
confirmation and live-acceptance restrictions. Legacy `--backend python` and
`--backend free-marker` remain available for compatibility and diagnostics.

## Native transport

The worker probes Resolve's bundled external Python SDK once per OS process
identity. If it returns a Resolve object, the canonical command runs through
that SDK after matching its project UUID to fresh Lua evidence from the owned
native session. A mismatched binding never claims or executes the command.
Otherwise, the same `ResolveBridge.py` command handlers run on the host
against opaque SDK object proxies in the native Lua bridge. This gives the main
workflows their original command, receipt, backup and readback semantics on Free.

The Lua channel accepts only tagged JSON values, object references and an explicit
SDK method allowlist. It cannot evaluate incoming source or run arbitrary methods.
Input uses bounded marker packets; output uses the versioned name header of
temporary exported UI presets. No layout preset is loaded or applied. Owned
temporary preset names are removed after export. Opaque layout bytes are never
interpreted. Files remain local to the owned runtime.

## Write and recovery guarantees

- One coordinator lock covers each complete native operation.
- Queued commands run in arrival order. Background discovery waits until recent
  client work is idle and any project-open verification has completed.
- A durable key belongs to its original request, transport and native generation.
  SDK ownership uses a versioned record rejected by older marker clients too;
  switching tool families cannot bypass the original receipt, even in one session.
- Native Lua verifies a successful project backup before content mutations and
  rechecks observed SDK values immediately before mutation.
- A completed operation returns its stored result without another SDK call.
  Optional state/discovery refresh failures preserve a known canonical result.
- A failed guard publication before SDK dispatch stores a terminal rejection and
  releases its owned guard; unrelated subsequent commands remain usable.
- A timeout or failure after write dispatch retains its evidence and gate.
  It never retries the write through another transport or a new key.
- A proven native rejection before ImportMedia permits one new attempt under
  the original key, project, session and Lua SDK transport. Exact evidence is
  archived first; uncertainty and successful imports never authorize a retry.
  See [Import retry](import-retry.md) for the proof and interruption boundaries.
- Rotation refuses occupied SDK slots and uncertain write records. Lock files
  are persistent OS advisory-lock files; their presence is not a stale-lock signal.

Known clean native exits can create a fresh managed session automatically.
Ambiguous writes and uncertain script dispatch remain blocked for inspection;
automatic connection does not turn an unknown outcome into permission to repeat.

The automatic facade validates tool names and arguments before bootstrap. Its
media policy is loaded lazily from existing approved local roots and published
to the selected profile's runtime, including custom runtime locations.

## Explicit project closure

`resolve_close_project` uses the same canonical handler on both SDK transports.
Its exact project ID, confirmation, save, backup, rendering and native readback
checks are documented in [Close project](close-project.md). Its retries bypass
readiness and resolve their original terminal receipt before any connection work.
A durable pending close blocks recovery after uncertainty. A completed close
suppresses automatic project reopening and idle SDK discovery. A freshly verified
explicit project open releases this hold; replaying an old open receipt does not.
An already open project can still be connected without reopening it.

## Capability evidence and validation

Historical native receipts are inspected up to the same 1024-entry hard bound
used by the strict project-open audit. Accumulating more than 128 completed or
definitely rejected operations does not by itself require recovery. Every
receipt still passes the coordinator's terminal-outcome validation; pending,
unknown, malformed, linked or oversized evidence remains blocked. Exceeding the
hard bound also refuses further work. The audit does not delete or rewrite
receipts, dispatch native work or establish a live connection.

`video_agent_capabilities(verify_connection=true)` reports fresh native
availability across both catalogues. SDK bindings are observed from actual
objects, cached by product/version, and combined with the existing per-operation
preflights. Registration and a cached heartbeat alone do not prove availability.
Resolve edition restrictions and missing SDK methods remain restrictions.

Live acceptance on Windows / Resolve Free 21.1.2.10 covered the complete hybrid
bundle: project identity, timeline/media/item reads, creation of an isolated test
project with a real backup, timeline creation and replay without another SDK
call. The real worker also imported a generated PNG, appended it to the scratch
timeline and changed its position/zoom/opacity with native readback. The automatic
MCP facade confirmed its connection and reported 33 available workflows in that
test project; UI adapters and legacy media roots were deliberately unconfigured.
The original project was restored and the installed upstream-main bridge
reconnected. Studio external-SDK routing is covered with API doubles; it has not
been exercised against a Studio installation. This is not a claim that every
editing workflow has been visually reviewed or every Resolve version validated.

## XML timelines

The canonical SDK workflow now includes [reviewed XML import](xml-timeline-import.md).
Preview and retained-state inspection are local; apply requires explicit confirmation,
backup, an exact project UUID and the original operation key. Native verification
of the new XML importer is pending.
