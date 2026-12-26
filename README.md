# OnTrack / Braiin

[Contributing](CONTRIBUTING.md) · [Security and privacy](SECURITY.md) · [Source history](https://github.com/fruscai/ontrack-braiin-public/commits/main/)

## Purpose

OnTrack classifies a reviewed goal from a scheduler-supplied wake and independent observations. It pins the registry, compares verified progress against the finish line, and identifies missing proof or an owner handoff. The default command is read-only. Simulated delivery uses disposable local SQLite state and fixture-only recipient IDs. This checkout includes a macOS timing-pilot planner and recorder. Live receiver, scheduler enrollment, model and account integrations are outside this source release.

## Start

Use Python 3.10+ with the standard library. Clone the public source, then run the included fictional inventory demo locally without setup or live dispatch.

```sh
git clone https://github.com/fruscai/ontrack-braiin-public.git
cd ontrack-braiin-public
```

```sh
demo=fixtures/inventory-demo
pin=$(cat "$demo/registry.sha256")
python3 -B ontrack.py --synthetic-registry --registry "$demo/registry.json" --registry-sha256 "$pin" validate
python3 -B ontrack.py --synthetic-registry --registry "$demo/registry.json" --registry-sha256 "$pin" tick --at 100 --evidence "$demo/gated.json"
python3 -B ontrack.py --synthetic-registry --registry "$demo/registry.json" --registry-sha256 "$pin" tick --at 120 --evidence "$demo/complete.json"
python3 -B -m unittest -v test_inventory_fixture test_due_check test_goal_stall_check
```

The three test modules above passed six fixture tests in an isolated checkout of source commit `78a4de1` with network denied. This does not establish live dispatch or recovery. The additional `test_goal_route_preflight` module includes host-specific inspection tests and is not part of that verified offline run. Run it on a reviewed host only when appropriate.

The two ticks report `gated` and `complete`, with `live_dispatch: false` in both
cases. The synthetic registry supports read-only evaluation. Use an explicit
`--registry` and its reviewed digest when evaluating your own local inputs.
Legacy fixture files and saved internal reviews are excluded from this checkout.

## Handoff

Check the exact goal, independent evidence and authenticated permission separately. Before considering any live connection, run read-only shadow checks and compare them with verified observations. Require real owning-thread identity, exact message and outcome readback, and explicit authorization for a scoped canary. The fixture does not establish any of those live capabilities.

## macOS timing-pilot review

Pick an isolated absolute directory ending in `scheduler-pilot/LABEL`, a
unique `local.ontrack.timing.*` label and three future UTC epochs on
Toronto ten-minute boundaries. Replace the placeholders in this command.

```sh
python3 -B pilot_timing_plan.py --label LABEL --directory ABSOLUTE_PILOT_DIR \
  --slots SLOT1 SLOT2 SLOT3
python3 -B pilot_timing_plan.py --status --label LABEL
python3 -B -W error::ResourceWarning -m unittest -v test_pilot_timing_plan test_pilot_timing_recorder
```

The planner prints a definition for review. The status command queries
the exact user-level macOS label. The recorder stages only complete
timing receipts in its isolated destination, accepts one receipt per
slot and enforces a 120-second window. Tests exercise a disposable
directory and mocked clock. They verify timing and duplicate protection,
while live launchd delivery still needs independent evidence.

Audit a saved three-slot bundle with `python3 -B pilot_audit.py BUNDLE.json`.
Timing-only mode reads the actual recorder files from the bundle's
isolated directory. It checks the nominal slot, invocation reference,
receipt identity and timing and returns the file digests. The full
bundle mode additionally checks supplied Watch seals and evidence
bindings. The auditor leaves invocation provenance for independent
review. See `test_pilot_audit.py` and `test_pilot_timing_recorder.py`
for complete synthetic bundle examples.

Prepare an owner-controlled workspace with an isolated canonical path,
a unique label and future slot epochs:

```sh
python3 -B pilot_workspace.py prepare --label LABEL --directory ABSOLUTE_PILOT_DIR --slots SLOT1 SLOT2 SLOT3
python3 -B pilot_workspace.py inspect --directory ABSOLUTE_PILOT_DIR > PILOT_VIEW.json
```

Open the saved JSON in Braiin to see the exact slots and whether a
receipt came in before its window closed. `inspect --invocations` takes
an array of the independently obtained invocation records described
above. The workspace stages the recorder, plist and manifest. It
does not register any service. Keep the workspace and view outside
Git and add `--fixture` to label disposable tests.

Open the owner window on macOS with Python/Tk:

```sh
python3 -B pilot_operator.py gui
```

The default writes pilot files outside the checkout under
`~/Library/Application Support/OnTrack/scheduler-pilot/`.
Pass `--directory ABSOLUTE_PILOT_DIR` to select a different run. A new
workspace opens the setup window. Choose the first Toronto check,
preview all three times, then select **Prepare pilot** to save the
manifest, plist and recorder. An existing workspace opens directly.
The separate **Start pilot…** confirmation shows the exact service
and reviewed Toronto times.

For an already approved read-only Goal observation, choose **Goal scope**
before previewing a new pilot, or pass `--goal-scope SCOPE.json` to the
GUI. The preview shows the exact thread, objective digest, owner pause
and the slot starts covered by the read window. Preparing seals the
reviewed scope. An edit requires a fresh preview. Select **Timing only**
to clear the selection.

For a prepared scope, **Check Goal source** runs the exact staged
read-only observer during its approved read window. From a terminal use
`python3 -B pilot_operator.py status --directory ABSOLUTE_PILOT_DIR --goal-source`.
This checks connectivity in the owner session. It records zero scheduled
receipts and grants zero recovery authority.

Launchd's calendar fields omit the year. The planner and Start require
the first possible calendar occurrence for each slot and hold repeated
local times at a clock change. Start checks the Mac's calendar again
immediately before registration. An already registered exact pilot keeps
its Stop control even if a later planning rule would hold that schedule.

For an approved timing trial, the window confirms the exact target
before calling start or stop. It reads back the same service and keeps a
per-run action record so a timeout cannot trigger a duplicate. The CLI
`status` provides the same check without a window. A registered service
still needs independent invocation and timing receipt evidence.
Supply `--invocations INVOCATIONS.json` to display those saved rows.

The owner window and its portable JSON status show timing, missing
receipts, service removal and Goal recovery in one overview. Use
`--recovery-review RECOVERY_REVIEW.json` to attach the saved review.
Include a `pilot` object in the original recovery packet with
`run_id`, `manifest_sha256` from the operator's confirmation field
and the exact nominal `slot`. Braiin checks that binding against the
recorded blocked-Goal observation. Open the operator's `status` JSON
in the static viewer to review the same evidence without a window.

In a newly prepared recorded workspace, the timing recorder also asks
launchd for its exact service while the process is running. If the
definition, executable and PID match, a private `invocation-EPOCH.json`
binds that OS response to the timing receipt and manifest. The viewer
shows the process match. If time remains, the recorder asks
`launchctl blame` for the proximate reason and checks the recorder PID
again. The separate `launch-reason-EPOCH.json` binds both process
observations to the timing receipt and manifest. The installed manual
classifies the reason as debugging output. Review it alongside the
invocation evidence; a process match alone leaves the trigger unverified.
Keep the raw readbacks outside Git.

After a slot closes, collect the independent macOS log diagnostics with
`python3 -B pilot_workspace.py calendar-evidence --directory ABSOLUTE_PILOT_DIR`.
The command uses the exact label and declared windows. It skips fixtures
and open windows, and emits no invocation claims. A retained event needs
review alongside the recorder and service readbacks. An empty or
incomplete log leaves the trigger unknown. Keep the output local.

In the owner window, **Read macOS log** reads closed slots without
delaying Start or Stop. Select a slot and use **View entries…** for
retained messages. Export the same view with
`python3 -B pilot_operator.py status --directory ABSOLUTE_PILOT_DIR --calendar-log`
and open the resulting JSON in Braiin. Receipt, trigger and recovery
status retain their own evidence requirements.

The overview shows the latest scoped **Scheduled Goal read** separately
from recovery verification. A newer missing or stale observation holds
guidance. The native read retains creation and usage fields when present.
Blocked and Active-idle Goals show different recovery prerequisites.

For a fresh Blocked observation, **Save recovery draft** creates one
private draft in the pilot directory. Preview it from
`python3 -B pilot_operator.py recovery-draft --directory ABSOLUTE_PILOT_DIR`.
The draft carries the exact prior evidence. Fill the objective from its
native source, separately sourced approval and action readback, and
fresh successor output. Use **Open recovery packet…** in the owner
window or run
`python3 -B pilot_operator.py status --directory ABSOLUTE_PILOT_DIR --recovery-packet PACKET.json`.
The operator checks the original binding and re-reads the successor
file. A saved `--recovery-review` shows its earlier verdict. Verify
the original native sources separately before confirming recovery.

While open, the owner window refreshes receipt readback at each
registered slot and just after its receipt window closes. It can also
refresh the later comparison after verified removal. A registered
pilot shows **Owner Stop due** after the last receipt window closes.
The window's automatic refreshes read status only. Launchd owns the invocations and Start/Stop require owner
confirmation. Stop preserves the exact missing-service readback.
If the first read was unavailable, **Record Stop readback** can attach
a later exact absence to the original Stop journal without sending
another Stop. Rollback needs a distinct second absence after the
comparison window.

Use **Save invocation draft** to prepare the exact run and three
slots as a private JSON list. Fill only independently reviewed rows.
Blank or unfinished rows remain unverified. Use **Open invocation
records…** to load or replace the JSON while the window is open. **Refresh** re-reads the selected file.
An unreadable file leaves the match unverified while the exact registered
service can still be stopped. Each matched slot shows the supplied
invocation ID, source reference, start time and recorder receipt digest.
Check the reference against the original evidence. A repeated source
reference holds every slot that uses it. A supplied match leaves live
scheduler proof unset. A missed receipt stays missed even when an
on-time invocation record is supplied. The slot shows that reference
for review. Re-reading the macOS log can match a saved event reference
within the exact run and slot. It leaves the trigger unverified. An early, late or missing start leaves the trigger unknown.
**Save review** archives the current view in
the private workspace without overwriting an existing snapshot.
The viewer shows the original check time, run and manifest when reopened.
Use the original sources to verify a live result.

Select a previously verified Blocked slot to save its scheduled
evidence as a separate draft. The selected draft requires a fresh
before-action read and separate approval. Keep its scheduled Goal binding. The later read must match the exact prior turn,
objective and native creation time, and usage must remain intact.
Only distinct, current evidence can support the recovery review.
**Capture before read** uses the staged read-only observer for the
selected Blocked slot and saves a separate draft with validated native
fields. The GUI and CLI hold an unavailable source, changed turn or
reset usage. Owning-server corroboration and action approval stay separate.
The review displays matching native resume evidence independently of
the exact successor and fresh output. A missing or altered output
leaves overall recovery unverified. Save a matched recovery review to
preserve its original timestamp. Reopen it as historical evidence
when verifying later rollback. It carries no current artifact read.

Run `python3 -B -m unittest -v test_pilot_owner_walkthrough` for the
disposable end-to-end operator rehearsal. It exercises one missed slot,
the same fixture Goal and its successor, and both exact absence reads.
When Node is installed, it opens the generated archive in the viewer.

For one approved local test Goal, prepare the timing workspace with
`--goal-scope SCOPE.json`. The scope pins the thread and objective and
records the approved read window, owner pause and stall threshold.
`test_goal_stall_check.py` shows the format. The recorder can collect
one read-only observation through the existing owning Desktop proxy
after a matched OS read and exact owner start. Braiin displays the
result separately from timing evidence. The observer performs no Goal
writes. Run `python3 -B goal_stall_check.py SCOPE.json` to check the route
before a live owner-approved timing trial.

This private work branch is a source-only snapshot. Keep live logs,
screenshots, state databases, settings, transcripts and account data
outside the checkout.

## Read-only Watch entry point

`watch.py` is the one-shot operator entry point. Supply a fresh sourced
checkpoint packet in the shape described by `checkpoint.schema.json`.
The existing watch owns the wake and any later dispatch.

```sh
python3 -B watch.py --preflight PACKET.json --ledger ISOLATED_LEDGER.sqlite
python3 -B watch.py --from-reads PACKET.json --ledger ISOLATED_LEDGER.sqlite
python3 -B watch.py --audit --ledger ISOLATED_LEDGER.sqlite
python3 -B watch.py --export-wake EXACT_WAKE_ID --ledger ISOLATED_LEDGER.sqlite
python3 -B -W error::ResourceWarning -m unittest -v test_watch test_wake_clock test_lane_batch test_recovery_readback
```

Use preflight during the wake to find missing evidence before recording
its durable result. Preflight previews the same checks against the
ledger snapshot and leaves the slot and recovery reservations untouched.
Collect any missing evidence that is available, then record the result
with `--from-reads`. Only use `dot_scheduled` with a supported scheduled
trigger. For a disposable rehearsal, see `test_timing_shadow_handoff.py`, which uses a
temporary ledger and marks the wake as replay. The runner writes a
sealed decision locally and can reserve one proposed recovery for review.
Its policy mode requires an operator-supplied reviewed `--policy-file`
with the matching digest. The private live policy, ledger, thread roster
and historical recovery evidence are not shipped. No runtime sends are
performed by the Watch entry point.

On a reachable owning Desktop App Server, read the native Goal for the
exact turn from the Desktop connector.

```sh
python3 -B watch.py --goal-preflight EXACT_THREAD_ID --expected-turn EXACT_TURN_ID
```

The adapter checks the newest turn before and after the Goal read. The
returned `observer_evidence` can populate the packet's
`goal_status_read.observer.native_goal` field. The existing connector
and producer evidence still need to match. A missing socket, changed
turn, or absent Goal yields no observer proof.

## Braiin viewer

Open `viewer/index.html` locally and choose a saved decision, sealed
Watch receipt, Watch preflight, Watch audit, timing audit, or pilot
status report. Preflight shows the five lane findings and the separate
Dot oversight card with a label indicating that no receipt was saved. Map
branches show text status, freshness at capture, and sourced detail.
The audit view shows held or missing checks and earlier verified
recovery evidence. The pilot form prepares three exact slots and prints
commands for review. Viewer actions stay local to the loaded file.

## Disposable Goal Console

Run the CLI rehearsal to inspect a fixture Goal, preview an exact
change, confirm it, and read it back.

```sh
python3 -B -W error::ResourceWarning -m unittest -v test_goal_console
```

The test creates and removes its own temporary SQLite fixture. A
status-only resume retains usage, while objective replacement resets
it. The CLI checks the exact thread and confirmation against the
current fixture before writing. Without a fixture it reports
`disconnected` and does not access Codex.

To rehearse a resume from a saved blocked fixture check with a native
owner confirmation window:

```sh
python3 -B goal_resume_rehearsal.py --thread FIXTURE_THREAD --fixture-db FIXTURE.sqlite gui CHECK.json
```

The same fixture path has `prepare`, `confirm` and `status` commands.
The incident is reserved before the status transaction. A repeat
or uncertain attempt stays held when the process restarts. Braiin
displays the saved Active readback separately from successor output.
The fixture and check format are in `test_goal_resume_rehearsal.py`.
Live guarded Goal mutation is outside this rehearsal.

## Same-Goal recovery evidence

```sh
python3 -B goal_recovery_review.py RECOVERY_PACKET.json > RECOVERY_REVIEW.json
```

Open the result in Braiin. The packet has the before and after native
Goal reads, scoped approval, applied action and an independent successor
work item. When a true Goal ID is available, the review requires the
same ID. Otherwise it corroborates continuity with the same owning
server, thread, creation time and objective, plus usage counters that
did not reset. The action must be status-only. The reviewer also checks
the output file's digest and write time. Missing proof exits 1 with a held report.
The tests contain a disposable version 1 packet. A matching recorded
packet still requires checking the original supported sources. Keep
real packet contents, output files and reviews outside the checkout.

## Reproducing a gated decision

[ontrack.py](ontrack.py) evaluates registry entries against evidence. [due_check.py](due_check.py) handles local recovery requests and receipt reconciliation. [The inventory fixture](fixtures/inventory-demo) exercises the evaluation path without a live receiver.

Use the two tick commands in the inventory demo in order. The fixture at time 100 returns `gated`. The fixture at 120 returns `complete`. Compare the evidence files before changing the clock. The decision depends on the evidence as well as the time.

**Troubleshooting.** If validation fails, confirm that the registry and its reviewed digest come from the same checkout. Do not replace a mismatched digest with a newly computed value merely to make the check pass.

## Source status

**December 26, 2026.** The six fixture tests passed. The inventory example returned gated at time 100 and complete at 120. No live receiver was contacted.

No GitHub release was published as of this check. Use the source history above to identify the revision you tested.
