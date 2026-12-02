// Exercise the shipped inline script without opening a browser or using the desktop.
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import vm from "node:vm";

const html = readFileSync(new URL("./index.html", import.meta.url), "utf8");
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];

class Element {
  children = [];
  dataset = {};
  attributes = {};
  textContent = "";

  constructor(tag) {
    this.tag = tag;
  }

  append(child) {
    this.children.push(child);
  }

  replaceChildren(fragment) {
    this.children = fragment?.children ?? [];
  }

  addEventListener(name, callback) {
    this[name] = callback;
  }

  setAttribute(name, value) {
    this.attributes[name] = value;
  }

  text() {
    return [this.textContent, ...this.children.map(child => child.text())].join("\n");
  }
}

const elements = {
  "#file": new Element("input"),
  "#status": new Element("p"),
  "#decisions": new Element("section"),
  "#map": new Element("section"),
  "#view-controls": new Element("div"),
  "#list-mode": new Element("button"),
  "#map-mode": new Element("button"),
  "#pilot-plan": new Element("form"),
  "#pilot-label": new Element("input"),
  "#pilot-start": new Element("input"),
  "#pilot-status": new Element("p"),
  "#pilot-output": new Element("div")
};
vm.runInNewContext(script, { document: {
  querySelector: selector => elements[selector],
  createElement: tag => new Element(tag),
  createDocumentFragment: () => new Element("fragment"),
} });

const input = elements["#file"];
const cards = elements["#decisions"];
const status = elements["#status"];
const planForm = elements["#pilot-plan"];
const planName = elements["#pilot-label"];
const planStart = elements["#pilot-start"];
const planStatus = elements["#pilot-status"];
const planOutput = elements["#pilot-output"];
const submitPlan = () => planForm.submit({preventDefault() {}});
planName.value = "fixture-viewer";
const future = (Math.floor(Date.now() / 600000) + 20) * 600;
planStart.value = new Date(future * 1000).toISOString().slice(0, 16);
submitPlan();
assert.match(planStatus.textContent, /Plan ready for CLI validation/);
assert.equal(planOutput.children[0].children.length, 3);
const planCommand = planOutput.children[2].textContent;
assert.match(planCommand, new RegExp(`--slots ${future} ${future + 600} ${future + 1200}$`));
assert.doesNotMatch(planCommand, /launchctl|bootstrap|bootout/);
const plist = execFileSync("/bin/sh", ["-c", planCommand], {cwd: new URL("../", import.meta.url), encoding: "utf8"});
assert.match(plist, /local\.ontrack\.timing\.fixture-viewer/);
assert.match(plist, /<key>StartCalendarInterval<\/key>/);
assert.match(planOutput.children[4].textContent, /pilot_workspace\.py prepare --label local\.ontrack\.timing\.fixture-viewer/);
assert.match(planOutput.children[6].textContent, /pilot_workspace\.py inspect --directory/);
assert.match(planOutput.text(), /pilot_operator\.py gui --directory/);
assert.doesNotMatch(planOutput.text(), /bootstrap|bootout/);
planStart.value = "2020-01-01T12:00";
submitPlan();
assert.match(planStatus.textContent, /future UTC time/);
assert.equal(planOutput.children.length, 0);
planStart.value = new Date(future * 1000).toISOString().slice(0, 16);
planName.value = "invalid; command";
submitPlan();
assert.equal(planOutput.children.length, 0);
console.log("Pilot form: three slots accepted by the real plan CLI; stale and unsafe inputs held.");
const map = elements["#map"];

async function load(raw) {
  input.files = [{text: async () => raw}];
  await input.change();
}

const workspaceArgument = process.argv.find(value => value.startsWith("--pilot-workspace="));
const workspaceView = workspaceArgument
  ? JSON.parse(readFileSync(workspaceArgument.slice("--pilot-workspace=".length), "utf8"))
  : {kind: "pilot_workspace", mode: "fixture", scope: "timing_only", run_id: "fixture:workspace",
    job_label: "local.ontrack.timing.fixture-workspace", checked_at: 1810,
    live_scheduler_proven: false, goal_recovery_proven: false, slots: [
      {slot: 1200, closes_at: 1320, state: "receipt_missing", reason: "trigger delivery is unknown"},
      {slot: 1800, closes_at: 1920, state: "timing_unverified", reason: "independent evidence is missing",
        receipt_sha256: "a".repeat(64), started_at: 1803, finished_at: 1804},
      {slot: 2400, closes_at: 2520, state: "upcoming", reason: "slot has not opened"},
    ]};
await load(JSON.stringify(workspaceView));
assert.equal(cards.children.length, 3);
assert.match(status.textContent, /Fixture only .* Timing evidence only/);
assert.match(cards.children[0].text(), /Receipt missing.*\s+[\s\S]*trigger delivery is unknown/);
assert.match(cards.children[1].text(), /Receipt saved · Invocation unverified[\s\S]*Receipt SHA-256/);
assert.match(cards.children[2].text(), /Upcoming/);
await load(JSON.stringify({...workspaceView, live_scheduler_proven: true}));
assert.match(status.textContent, /Invalid pilot slot view/);
await load(JSON.stringify({...workspaceView, checked_at: workspaceView.slots[0].slot}));
assert.match(status.textContent, /Invalid pilot slot view/);
const matchedInvocationView = structuredClone(workspaceView);
const matchSlot = matchedInvocationView.slots[1];
matchSlot.state = "timing_matched";
await load(JSON.stringify(matchedInvocationView));
assert.match(cards.children[1].text(), /Receipt match · Source details unavailable/);
matchSlot.supplied_invocation = {source: "fixture_launchd", invocation_id: "fixture:invocation",
  ref: "fixture:independent-source", started_at: matchSlot.slot};
await load(JSON.stringify(matchedInvocationView));
assert.match(cards.children[1].text(), /matches? the supplied invocation record|Receipt and invocation record match/);
assert.match(cards.children[1].text(), /Supplied invocation[\s\S]*fixture:invocation[\s\S]*fixture:independent-source/);
matchSlot.supplied_invocation.started_at = matchSlot.started_at + 1;
await load(JSON.stringify(matchedInvocationView));
assert.match(status.textContent, /Invalid pilot slot view/);
const missedInvocationView = structuredClone(workspaceView);
const missedSlot = missedInvocationView.slots[0];
missedSlot.supplied_invocation = {...matchSlot.supplied_invocation, started_at: missedSlot.closes_at};
await load(JSON.stringify(missedInvocationView));
assert.match(cards.children[0].text(), /Receipt missing[\s\S]*fixture:independent-source/);
assert.doesNotMatch(cards.children[0].text(), /Receipt SHA-256/);
missedSlot.supplied_invocation.started_at += 1;
await load(JSON.stringify(missedInvocationView));
assert.match(status.textContent, /Invalid pilot slot view/);
delete missedSlot.supplied_invocation;
missedSlot.invocation_hold = "invocation start is outside the exact slot window";
await load(JSON.stringify(missedInvocationView));
assert.match(cards.children[0].text(), /Receipt missing[\s\S]*Invocation evidence held/);
const processView = structuredClone(workspaceView);
processView.mode = "recorded";
Object.assign(processView.slots[1], {state: "launchd_process_matched", launchd_pid: 321,
  launchd_reason: "fixture-reason", launchd_observed_at: processView.slots[1].started_at,
  launchd_evidence_sha256: "b".repeat(64), launch_reason_debug: "fixture debug reason",
  launch_reason_at: processView.slots[1].finished_at + 1, launch_reason_sha256: "c".repeat(64)});
await load(JSON.stringify(processView));
assert.match(cards.children[1].text(), /Launchd process matched · Trigger unverified[\s\S]*321[\s\S]*fixture-reason/);
assert.match(cards.children[1].text(), /Launch reason \(debug readback\)\s+fixture debug reason/);
processView.slots[1].launch_reason_at = processView.slots[1].finished_at - 1;
await load(JSON.stringify(processView));
assert.match(status.textContent, /Invalid pilot slot view/);
processView.slots[1].launch_reason_at = processView.slots[1].finished_at + 1;
processView.slots[1].launchd_observed_at = processView.slots[1].finished_at + 1;
await load(JSON.stringify(processView));
assert.match(status.textContent, /Invalid pilot slot view/);
const scopedView = structuredClone(workspaceView);
scopedView.goal_observer_target = {id: "fixture:thread", host: "local"};
scopedView.slots[1].goal_check = {kind: "goal_stall_check", target: scopedView.goal_observer_target,
  recovery_authorized: false, reason: "Fixture native source unavailable"};
await load(JSON.stringify(scopedView));
assert.match(status.textContent, /Timing and read-only Goal status/);
assert.match(cards.children[1].text(), /Goal check\s+Fixture native source unavailable/);
scopedView.slots[1].goal_check.recovery_authorized = true;
await load(JSON.stringify(scopedView));
assert.match(status.textContent, /Invalid pilot slot view/);
console.log("Pilot slot view: missing, receipt-only and upcoming states rendered; false live proof rejected.");

const operatorView = {...workspaceView, kind: "pilot_operator", state: "fixture",
  trial_review: {kind: "pilot_trial_review", mode: "fixture", run_id: workspaceView.run_id,
    checked_at: workspaceView.checked_at, matched_slots: 0, missing_slots: [workspaceView.slots[0].slot],
    removal: "fixture", goal: {state: "held", reason: "The original blocked Goal proof is missing."},
    live_pilot_proven: false}};
await load(JSON.stringify(operatorView));
assert.equal(cards.children.length, 4);
assert.match(cards.children[0].text(), /Pilot trial evidence[\s\S]*0 of 3[\s\S]*original blocked Goal proof is missing/);
await load(JSON.stringify({...operatorView, trial_review: {...operatorView.trial_review, matched_slots: 3}}));
assert.match(status.textContent, /Invalid pilot trial review/);
const savedPilotView = {...operatorView, saved_review: true, confirmation: "a".repeat(64)};
await load(JSON.stringify(savedPilotView));
assert.match(status.textContent, /Fixture only · Saved review[\s\S]*Checked/);
assert.match(cards.children[0].text(), /Run ID[\s\S]*Manifest SHA-256[\s\S]*Missing receipts/);
await load(JSON.stringify({...savedPilotView, confirmation: "wrong"}));
assert.match(status.textContent, /Invalid pilot slot view/);
await load(JSON.stringify({...savedPilotView, live_scheduler_proven: true}));
assert.match(status.textContent, /Invalid pilot slot view/);
const historicalRecovery = structuredClone(savedPilotView);
historicalRecovery.goal_observer_target = {id: "fixture:prior-goal", host: "local"};
historicalRecovery.slots[1].goal_check = {kind: "goal_stall_check", target: historicalRecovery.goal_observer_target,
  state: "native_blocked", observed_at: historicalRecovery.slots[1].slot + 5,
  reason: "Previously Blocked", recovery_authorized: false};
historicalRecovery.trial_review.goal = {state: "fixture", reason: "Both native reads match the fixture.",
  refreshed_baseline: {scheduled_at: historicalRecovery.slots[1].slot + 5, before_at: historicalRecovery.checked_at - 1}};
await load(JSON.stringify(historicalRecovery));
assert.match(cards.children[0].text(), /Original scheduled read[\s\S]*Fresh before-action read/);
historicalRecovery.trial_review.goal.refreshed_baseline.scheduled_at -= 1;
await load(JSON.stringify(historicalRecovery));
assert.match(status.textContent, /Invalid pilot trial review/);
console.log("Pilot trial overview: original findings reopened as a saved review; timing, removal and Goal proof remained distinct.");

const removalView = structuredClone(operatorView);
removalView.mode = removalView.trial_review.mode = "recorded";
removalView.state = "removed";
const due = removalView.slots.at(-1).closes_at + 601;
removalView.checked_at = removalView.trial_review.checked_at = due;
removalView.slots.forEach(row => { row.state = "receipt_missing"; });
removalView.trial_review.missing_slots = removalView.slots.map(row => row.slot);
removalView.trial_review.removal = "absence_read_after_later_window";
const removalTarget = `gui/4242/${removalView.job_label}`;
removalView.service = {kind: "pilot_service_readback", state: "absent", checked_at: due, exit_code: 113,
  target: removalTarget, label: removalView.job_label,
  diagnostic: `Could not find service "${removalView.job_label}" in domain for user gui: 4242`};
await load(JSON.stringify(removalView));
assert.match(cards.children[0].text(), /Earlier Stop readback unavailable/);
removalView.actions = {stop: {target: removalTarget, requested_at: due - 301,
  readback_at: due - 300, readback_state: "removed", absence_readback: {...removalView.service, checked_at: due - 300}}};
removalView.trial_review.removal_evidence = {after_stop: due - 300, latest_read: due, comparison_due: due};
await load(JSON.stringify(removalView));
assert.match(cards.children[0].text(), /absent at both checks[\s\S]*After Stop[\s\S]*Later read/);
removalView.actions.stop.absence_readback_origin = "reconciled";
await load(JSON.stringify(removalView));
assert.match(status.textContent, /Invalid pilot trial review/);
removalView.trial_review.removal_evidence.origin = "reconciled";
await load(JSON.stringify(removalView));
assert.match(cards.children[0].text(), /First verified absence \(later read\)[\s\S]*Later read/);
removalView.actions.stop.absence_readback.target = `gui/4243/${removalView.job_label}`;
await load(JSON.stringify(removalView));
assert.match(status.textContent, /Invalid pilot trial review/);
removalView.actions.stop.absence_readback.target = removalTarget;
removalView.actions.stop.absence_readback.diagnostic = "Operation denied.";
await load(JSON.stringify(removalView));
assert.match(status.textContent, /Invalid pilot trial review/);

const stopDueView = structuredClone(operatorView);
stopDueView.mode = stopDueView.trial_review.mode = "recorded";
stopDueView.state = "registered";
stopDueView.service = {state: "present"};
const finalClose = stopDueView.slots.at(-1).closes_at;
stopDueView.slots.forEach(row => { row.state = "receipt_missing"; });
stopDueView.trial_review.missing_slots = stopDueView.slots.map(row => row.slot);
stopDueView.checked_at = stopDueView.trial_review.checked_at = finalClose + 1;
stopDueView.trial_review.removal = "owner_stop_due";
stopDueView.trial_review.stop_due_at = finalClose + 1;
await load(JSON.stringify(stopDueView));
assert.match(cards.children[0].text(), /Pilot still registered · Owner Stop due[\s\S]*Stop due since/);
stopDueView.service.state = "unverified";
await load(JSON.stringify(stopDueView));
assert.match(status.textContent, /Invalid pilot trial review/);

const sourceView = structuredClone(operatorView);
sourceView.confirmation = "e".repeat(64);
sourceView.goal_source_preflight = {kind: "pilot_goal_source_preflight", state: "held", mode: sourceView.mode,
  run_id: sourceView.run_id, manifest_sha256: sourceView.confirmation, checked_at: sourceView.checked_at,
  target: null, recovery_authorized: false, live_scheduler_proven: false, reason: "Fixture source held."};
await load(JSON.stringify(sourceView));
assert.match(cards.children[0].text(), /Goal source check\s+Fixture source held\./);
sourceView.goal_source_preflight.live_scheduler_proven = true;
await load(JSON.stringify(sourceView));
assert.match(status.textContent, /Invalid pilot trial review/);
sourceView.goal_source_preflight.live_scheduler_proven = false;
sourceView.goal_source_preflight.manifest_sha256 = "d".repeat(64);
await load(JSON.stringify(sourceView));
assert.match(status.textContent, /Invalid pilot trial review/);

const evidenceView = structuredClone(operatorView);
Object.assign(evidenceView.trial_review.goal, {state: "fixture", evidence_source: "packet",
  reason: "Disposable packet linked.", artifact_sha256: "9".repeat(64)});
await load(JSON.stringify(evidenceView));
assert.match(cards.children[0].text(), /Successor file SHA-256/);
evidenceView.trial_review.goal.evidence_source = "saved_review";
await load(JSON.stringify(evidenceView));
assert.match(status.textContent, /Invalid pilot trial review/);
delete evidenceView.trial_review.goal.artifact_sha256;
await load(JSON.stringify(evidenceView));
assert.match(cards.children[0].text(), /Historical review · Open the packet/);

const observedGoal = structuredClone(operatorView);
observedGoal.goal_observer_target = {id: "fixture:goal-thread", host: "local"};
const observationSlot = observedGoal.slots[1];
observationSlot.goal_check = {kind: "goal_stall_check", target: observedGoal.goal_observer_target,
  recovery_authorized: false, state: "native_blocked", goal_status: "blocked", turn: "fixture:prior-turn",
  evidence_source: "codex_app_server.thread/goal/get", observed_at: observationSlot.slot + 1,
  evidence_ref: "fixture:read-ref", reason: "The native Goal reports Blocked."};
const observation = observedGoal.trial_review.goal_observation = {target: observedGoal.goal_observer_target,
  slot: observationSlot.slot, recovery_authorized: false, state: "blocked_review",
  reason: observationSlot.goal_check.reason, turn: observationSlot.goal_check.turn,
  observed_at: observationSlot.goal_check.observed_at, evidence_ref: observationSlot.goal_check.evidence_ref,
  next_step: "Corroborate the owning server and obtain approval."};
await load(JSON.stringify(observedGoal));
assert.match(cards.children[0].text(), /Scheduled Goal read[\s\S]*fixture:prior-turn[\s\S]*obtain approval[\s\S]*Same-Goal recovery/);
observation.recovery_authorized = true;
await load(JSON.stringify(observedGoal));
assert.match(status.textContent, /Invalid pilot trial review/);
observation.recovery_authorized = false;
observation.slot -= 600;
await load(JSON.stringify(observedGoal));
assert.match(status.textContent, /Invalid pilot trial review/);
console.log("Scheduled Goal observation: blocked proof and next step displayed. Copied and authorized claims rejected.");

const calendarView = structuredClone(operatorView);
calendarView.mode = calendarView.trial_review.mode = "recorded";
calendarView.state = "expired";
calendarView.trial_review.removal = "removal_unverified";
const calendarSlot = calendarView.slots[0];
calendarSlot.calendar_log = {slot: calendarSlot.slot, closes_at: calendarSlot.closes_at,
  state: "review_required", trigger_proven: false, reason: "Exact-label event needs review. Trigger unknown.",
  events: [{timestamp: new Date((calendarSlot.slot + 2) * 1000).toISOString(),
    message: "Fixture <script> remains text"}]};
await load(JSON.stringify(calendarView));
assert.match(cards.children[1].text(), /Receipt missing[\s\S]*Exact-label event needs review[\s\S]*Fixture <script> remains text/);
assert.equal(cards.children[1].children.at(-1).tag, "details");
const eventReference = "macos-log:" + "a".repeat(64);
calendarSlot.calendar_log.events[0].source_reference = eventReference;
calendarSlot.supplied_invocation = {source: "launchd", invocation_id: "fixture:calendar-reference",
  ref: eventReference, started_at: calendarSlot.slot + 2};
calendarSlot.calendar_log.invocation_reference = {ref: eventReference, reread: true};
await load(JSON.stringify(calendarView));
assert.match(cards.children[1].text(), /Original event re-read · Trigger unverified/);
assert.match(cards.children[1].text(), new RegExp(eventReference));
calendarSlot.calendar_log.events[0].source_reference = "macos-log:" + "b".repeat(64);
await load(JSON.stringify(calendarView));
assert.match(status.textContent, /Invalid pilot slot view/);
calendarSlot.calendar_log.invocation_reference.reread = false;
await load(JSON.stringify(calendarView));
assert.match(cards.children[1].text(), /Original event unavailable · Trigger unverified/);
calendarSlot.calendar_log.trigger_proven = true;
await load(JSON.stringify(calendarView));
assert.match(status.textContent, /Invalid pilot slot view/);
calendarSlot.calendar_log.trigger_proven = false;
calendarSlot.calendar_log.slot += 600;
await load(JSON.stringify(calendarView));
assert.match(status.textContent, /Invalid pilot slot view/);
console.log("Braiin macOS log: the same slot shows missed receipts and expandable diagnostics. Forged proof and copied slot held.");

const goalReviewArg = process.argv.find(value => value.startsWith("--goal-recovery="));
const goalReview = goalReviewArg
  ? JSON.parse(readFileSync(goalReviewArg.slice("--goal-recovery=".length), "utf8"))
  : {kind: "native_goal_recovery_review", mode: "recorded", checked_at: 1800, state: "held",
    target: {id: "fixture:thread", host: "local"}, live_recovery_proven: false, before_status: "active",
    before_goal_id: null, after_goal_id: null, review_sha256: "a".repeat(64),
    reason: "Need a distinct native Goal ID from the original thread's supported readback."};
await load(JSON.stringify(goalReview));
assert.equal(cards.children.length, 1);
assert.match(status.textContent, /Saved Goal recovery review/);
assert.match(cards.text(), /Recovery unverified[\s\S]*Goal ID before\s+Unavailable/);
assert.match(cards.text(), /Native status before\s+active/);
const matchedFixture = {...goalReview, mode: "fixture", state: "fixture_verified", identity_method: "native_id",
  before_goal_id: "fixture:goal", after_goal_id: "fixture:goal", before_status: "blocked", after_status: "active",
  before_target: goalReview.target, after_target: goalReview.target, before_turn: "fixture:prior",
  after_turn: "fixture:successor", before_at: goalReview.checked_at - 10, after_at: goalReview.checked_at - 3,
  before_objective_sha256: "b".repeat(64), after_objective_sha256: "b".repeat(64),
  output_sha256: "c".repeat(64), reason: "The disposable recovery evidence matched."};
await load(JSON.stringify(matchedFixture));
assert.match(status.textContent, /Fixture only/);
assert.match(cards.text(), /Fixture matched[\s\S]*Fresh output SHA-256/);
const continuityFixture = {...matchedFixture, identity_method: "native_continuity", before_goal_id: null,
  after_goal_id: null, owning_server_ref: "fixture:owning-server", usage_preserved: true,
  before_created_at: matchedFixture.before_at - 50, after_created_at: matchedFixture.before_at - 50};
await load(JSON.stringify(continuityFixture));
assert.match(cards.text(), /Owning-server continuity and preserved usage/);
const nativeOnly = {...matchedFixture, state: "held", output_sha256: undefined,
  after_turn: matchedFixture.before_turn, reason: "A distinct successor is missing.",
  native_resume_evidence: {action_ref: "fixture:action", action_at: matchedFixture.before_at + 1,
    after_ref: "fixture:after", after_at: matchedFixture.after_at}};
await load(JSON.stringify(nativeOnly));
assert.match(cards.text(), /Recovery unverified[\s\S]*Turn after action[\s\S]*Native resume evidence[\s\S]*Readbacks match/);
assert.doesNotMatch(cards.text(), /Fresh output SHA-256/);
assert.match(status.textContent, /Fixture only/);
await load(JSON.stringify({...nativeOnly, output_sha256: "c".repeat(64)}));
assert.doesNotMatch(cards.text(), /Fresh output SHA-256/);
assert.match(cards.text(), /Action evidence reference\s+fixture:action/);
for (const invalid of [
  {...nativeOnly, after_status: "blocked"},
  {...nativeOnly, native_resume_evidence: {...nativeOnly.native_resume_evidence, after_ref: "fixture:action"}},
  {...matchedFixture, live_recovery_proven: true},
  {...matchedFixture, after_goal_id: "fixture:replacement"},
  {...matchedFixture, mode: "recorded"},
  {...continuityFixture, usage_preserved: false},
  {...continuityFixture, after_created_at: continuityFixture.before_created_at + 1},
]) {
  await load(JSON.stringify(invalid));
  assert.match(status.textContent, /Invalid Goal recovery review/);
  assert.equal(cards.children.length, 0);
}
console.log("Goal recovery view: missing proof held; native ID and continuity fixtures remained fixture-only.");

const rehearsalFlag = process.argv.find(value => value.startsWith("--resume-rehearsal="));
const fixtureThread = "fixture:resume-rehearsal";
const beforeResume = {thread_id: fixtureThread, status: "blocked", objective: "Fixture objective",
  created_at: 1000, tokens_used: 73, time_used_seconds: 12};
const resumeReport = rehearsalFlag
  ? JSON.parse(readFileSync(rehearsalFlag.slice("--resume-rehearsal=".length), "utf8"))
  : {kind: "goal_resume_rehearsal", state: "fixture_status_readback", mode: "fixture",
    target: {id: fixtureThread, host: "local"}, prior_turn: "fixture:prior", live_recovery_proven: false,
    output_verified: false, before: beforeResume, after: {...beforeResume, status: "active"},
    native_action_preview: {method: "thread/goal/set", params: {threadId: fixtureThread, status: "active"}}};
await load(JSON.stringify(resumeReport));
assert.match(status.textContent, /Fixture only · Status-only rehearsal/);
assert.match(cards.text(), /Fixture status read back[\s\S]*Fresh output from the exact successor/);
await load(JSON.stringify({...resumeReport, after: {...resumeReport.after, tokens_used: 0}}));
assert.match(status.textContent, /Invalid Goal resume rehearsal/);
await load(JSON.stringify({...resumeReport, live_recovery_proven: true}));
assert.match(status.textContent, /Invalid Goal resume rehearsal/);
console.log("Resume rehearsal view: status-only readback kept separate from successor output.");

const decisionDir = process.argv.slice(2).find(value => !value.startsWith("--"));
if (decisionDir) {
  for (const [tick, expected] of [[600, "gated"], [1200, "unverified"], [1800, "complete"]]) {
    await load(readFileSync(join(decisionDir, `wake-${tick}.json`), "utf8"));
    assert.match(status.textContent, new RegExp(`Saved tick ${tick}`));
    assert.equal(cards.children[0].children[1].dataset.state, expected);
    assert.match(cards.text(), /Unknown in this saved decision/);
    if (tick === 600) {
      for (const text of [/"Enchanting": 130/, /"Enchanting": 140/, /"mute": "failed"/, /Player enters the world/]) {
        assert.match(cards.text(), text);
      }
    }
    if (tick === 1200) assert.match(cards.text(), /stale/);
    if (tick === 1800) assert.match(cards.text(), /end state verified/);
  }
}

const report = {
  mode: "fixture", tick: 1900, live_dispatch: false,
  decisions: [{thread: "fixture:receipt", state: "solvable", reason: "<img src=x>",
               permission_evidence: "fixture:owner", handoff: "Fixture preview",
               delivery: {status: "readback_mismatch"}}]
};
await load(JSON.stringify(report));
assert.match(cards.text(), /<img src=x>/);
assert.match(cards.text(), /readback_mismatch/);
assert.match(cards.text(), /fixture:owner/);
assert.match(cards.text(), /Fixture preview/);
for (const raw of ["{", JSON.stringify({...report, live_dispatch: true}),
                   JSON.stringify({...report, decisions: report.decisions.concat(report.decisions)})]) {
  await load(raw);
  assert.match(status.textContent, /Unable to display/);
  assert.equal(cards.children.length, 0);
}
assert.match(html, /connect-src 'none'/);
assert.match(html, /form-action 'none'/);

// An old file read can finish after the owner has chosen a newer file.
if (decisionDir) {
  let resolveEarlier;
  input.files = [{text: () => new Promise(resolve => { resolveEarlier = resolve; })}];
  const earlier = input.change();
  await load(readFileSync(join(decisionDir, "wake-1800.json"), "utf8"));
  resolveEarlier(readFileSync(join(decisionDir, "wake-600.json"), "utf8"));
  await earlier;
  assert.equal(cards.children[0].children[1].dataset.state, "complete");
  assert.match(status.textContent, /Saved tick 1800/);
}

console.log("Viewer logic passed: permission, receipt, safe text, malformed/duplicate/live-tagged input"
  + (decisionDir ? ", three wake files and out-of-order file reads." : "."));

if (process.argv[3] && !process.argv[3].startsWith("--")) {
  const batch = JSON.parse(readFileSync(process.argv[3], "utf8"));
  await load(JSON.stringify(batch));
  assert.equal(cards.children.length, 6);
  assert.match(status.textContent, /Replay fixture, not live/);
  assert.match(status.textContent, /did not qualify/);
  assert.match(cards.text(), /Ableton Bridge/);
  assert.match(cards.text(), /same-thread work verified in active turn/);
  assert.match(cards.text(), /Dot oversight/);
  assert.match(cards.text(), /separate Dot checklist is not verified/);
  const duplicate = structuredClone(batch);
  duplicate.lanes[1].target = duplicate.lanes[0].target;
  await load(JSON.stringify(duplicate));
  assert.match(status.textContent, /Repeated lane or exact target/);
  assert.equal(cards.children.length, 0);
  console.log("Watch viewer: actual five-lane replay output, independent lane state, unverified Dot oversight, duplicate-target rejection.");
}

const holdArgument = process.argv.find(value => value.startsWith("--scheduled-hold="));
if (holdArgument) {
  const source = JSON.parse(readFileSync(holdArgument.slice("--scheduled-hold=".length), "utf8"));
  const digest = "a".repeat(64);
  const hold = {
    state: "lane_batch", qualifies: false, receipt_sha256: digest,
    wake: {kind: "dot_scheduled", at: source.wake.at, id: "fixture:scheduled-wake"},
    lanes: source.lanes.map((lane, index) => ({
      lane: lane.lane, state: lane.state, reason: lane.reason, checklist_step: lane.checklist_step,
      target: {id: `fixture:lane-${index}`, host: "local"}, exact_read_verified: lane.exact_read_verified
    })),
    dot: {lane: "dot", state: source.dot.state, verified: source.dot.verified, reason: source.dot.reason}
  };
  await load(JSON.stringify(hold));
  assert.equal(cards.children.length, 6);
  assert.match(status.textContent, /Saved scheduled receipt.*did not qualify/);
  assert.match(cards.children[0].text(), /fresh matching Goal or reviewed written goal evidence required/);
  assert.match(cards.children[5].text(), /Held/);
  assert.match(cards.children[5].text(), /Dot current cursor ownership is unverified/);

  const old = {...hold};
  delete old.dot;
  await load(JSON.stringify(old));
  assert.match(cards.children[5].text(), /separate Dot checklist is not verified/);

  const verified = {...hold, wake: {...hold.wake, kind: "replay"}, dot: {
    lane: "dot", state: "verified", verified: true, receipt_sha256: "b".repeat(64),
    caffeine_pid: 321, cursor_state: "verified_free", report_disposition: "logged_for_quiet_hours",
    refs: {scope: "fixture:scope", caffeine: "fixture:caffeine"},
    action_refs: {ableton: "fixture:action"}
  }};
  await load(JSON.stringify(verified));
  assert.match(cards.children[5].text(), /Verified in saved receipt/);
  assert.match(cards.children[5].text(), /fixture:action/);
  assert.match(cards.children[5].text(), /logged_for_quiet_hours/);
  assert.match(status.textContent, /Replay fixture, not live.*did not qualify/);
  delete verified.dot.receipt_sha256;
  await load(JSON.stringify(verified));
  assert.match(cards.children[5].text(), /incomplete or invalid/);
  assert.equal(cards.children.length, 6);
  console.log("Dot card: sanitized scheduled hold, legacy fallback, sealed fixture, malformed seal.");
}

const mapArgument = process.argv.find(value => value.startsWith("--map-receipt="));
if (mapArgument) {
  const source = JSON.parse(readFileSync(mapArgument.slice("--map-receipt=".length), "utf8"));
  await load(JSON.stringify(source));
  assert.equal(cards.children.length, 6);
  assert.equal(map.hidden, true);
  elements["#map-mode"].click();
  assert.equal(cards.hidden, true);
  assert.equal(map.hidden, false);
  assert.equal(elements["#map-mode"].attributes["aria-pressed"], "true");
  const branches = map.children[1].children;
  assert.equal(branches.length, 5);
  for (const branch of branches) {
    assert.equal(branch.tag, "details");
    assert.equal(branch.children[0].tag, "summary");
  }
  assert.match(map.text(), /Last checked[\s\S]*On hold[\s\S]*Fresh when checked/);
  assert.match(map.text(), /Native Goal status\s+unknown/);
  assert.match(map.text(), /What we saw\s+read_thread:/);
  assert.match(map.text(), /What needs attention[\s\S]*Next step[\s\S]*Recorded state\s+held/);
  elements["#list-mode"].click();
  assert.equal(cards.hidden, false);
  assert.equal(map.hidden, true);
  const fixture = structuredClone(source);
  fixture.wake.kind = "replay";
  Object.assign(fixture.lanes[0], {state: "failed_checkpoint",
    reason: "stale command evidence", exact_read_verified: false});
  delete fixture.lanes[0].recovery;
  await load(JSON.stringify(fixture));
  assert.match(map.children[1].children[0].text(),
    /Needs attention[\s\S]*Fixture only · Evidence may be old or missing[\s\S]*stale command evidence[\s\S]*failed_checkpoint/);
  await load("{");
  assert.equal(map.children.length, 0);
  assert.equal(elements["#view-controls"].hidden, true);
  console.log("Map: actual normalized receipt, five branches, mode switch, source details, fixture labels and invalid-input reset.");
}

const missingReceiptAudit = {mode: "fixture", scope: "timing_only", run_id: "fixture:missing-receipt",
  audit_passed: false, live_scheduler_proven: false, observation: "not_collected", approval: "unknown",
  slots: [
    {slot: 600, accepted: false, reason: "missing timing receipt", receipt_sha256: null,
      supplied_invocation: {source: "fixture_launchd", invocation_id: "fixture:missing",
        ref: "fixture:original-invocation", started_at: 720}},
    {slot: 1200, accepted: false, reason: "missing invocation; trigger unknown", receipt_sha256: null},
    {slot: 1800, accepted: false, reason: "invocation start is outside the exact slot window", receipt_sha256: null},
  ]};
await load(JSON.stringify(missingReceiptAudit));
assert.match(cards.children[0].text(), /Receipt missing[\s\S]*fixture:original-invocation/);
assert.match(cards.children[1].text(), /Trigger unknown/);
assert.match(cards.children[2].text(), /Needs attention[\s\S]*outside the exact slot window/);
missingReceiptAudit.slots[0].supplied_invocation.started_at += 1;
await load(JSON.stringify(missingReceiptAudit));
assert.match(status.textContent, /Invalid timing-only audit/);

const timingArgument = process.argv.find(value => value.startsWith("--timing-audit="));
if (timingArgument) {
  const report = JSON.parse(readFileSync(timingArgument.slice("--timing-audit=".length), "utf8"));
  await load(JSON.stringify(report));
  assert.equal(cards.children.length, 3);
  assert.match(status.textContent, /Fixture only · 1 of 3 receipt checks passed · Goal and approval evidence unavailable/);
  assert.match(cards.children[0].text(), /Receipt matched[\s\S]*Receipt SHA-256/);
  assert.match(cards.children[1].text(), /Trigger unknown[\s\S]*trigger unknown[\s\S]*Next step/);
  assert.match(cards.children[2].text(), /Needs attention[\s\S]*late timing receipt/);
  await load(JSON.stringify({...report, audit_passed: true}));
  assert.match(status.textContent, /Invalid timing-only audit/);
  assert.equal(cards.children.length, 0);
  console.log("Timing audit: actual CLI output rendered as matched, missed/unverified and late; false pass rejected.");
}

const watchArgument = process.argv.find(value => value.startsWith("--watch-audit="));
if (watchArgument) {
  const report = JSON.parse(readFileSync(watchArgument.slice("--watch-audit=".length), "utf8"));
  await load(JSON.stringify(report));
  assert.equal(cards.children.length, 4);
  assert.match(status.textContent, /Three consecutive qualifying checkpoints still needed/);
  assert.match(cards.children[0].text(), /Earlier supervised recovery[\s\S]*Successor turn/);
  assert.ok(cards.children[0].text().includes(report.supervised_recovery.receipt_sha256));
  assert.match(cards.children[1].text(), /On hold[\s\S]*Dot actions evidence[\s\S]*Next step/);
  if (report.current_roster_matches) {
    assert.match(cards.children[1].text(), /Thread roster changed[\s\S]*current thread roster/);
    const invalid = structuredClone(report);
    invalid.current_roster_matches[0].wake_id = "fixture:wrong-wake";
    await load(JSON.stringify(invalid));
    assert.match(status.textContent, /Invalid Watch roster comparison/);
  }
  await load(JSON.stringify({...report, three_consecutive: true}));
  assert.match(status.textContent, /Invalid saved Watch audit/);
  console.log("Watch audit: actual read-only CLI export showed earlier verified output and three held wakes; false pass rejected.");
}

const preflightArgument = process.argv.find(value => value.startsWith("--watch-preflight="));
const preflight = preflightArgument
  ? JSON.parse(readFileSync(preflightArgument.slice("--watch-preflight=".length), "utf8"))
  : {mode: "read_only_preflight", state: "preview", would_qualify: false,
    receipt_recorded: false, recovery_reserved: false,
    wake: {kind: "manual_live", id: "fixture:preview", at: 1800},
    dot: {state: "held", verified: false, reason: "Dot scope evidence is missing or stale"},
    lanes: ["ableton", "parallel_browser", "local_meenu", "ontrack", "job_bot"].map(lane => ({
      lane, target: {id: `fixture:${lane}`, host: "local"}, turn: `fixture:${lane}-turn`,
      state: "held", reason: "missing, stale or mismatched exact native Goal read",
      exact_read_verified: true, goal_status: "unknown", collected_at: 1800,
      connector_ref: `fixture:${lane}-read`,
    }))};
await load(JSON.stringify(preflight));
assert.equal(cards.children.length, 6);
assert.match(status.textContent, /Manual Watch preview · No receipt saved · On hold/);
assert.match(cards.children[0].text(), /Preview · Held[\s\S]*Native Goal status\s+unknown/);
assert.match(cards.children[5].text(), /Dot oversight[\s\S]*On hold in preview[\s\S]*scope evidence/);
elements["#map-mode"].click();
assert.equal(map.hidden, false);
assert.equal(map.children[1].children.length, 5);
assert.match(map.text(), /No receipt saved[\s\S]*What we saw[\s\S]*Exact turn/);
for (const bad of [
  {...preflight, receipt_recorded: true},
  {...preflight, would_qualify: true},
  {...preflight, wake: {...preflight.wake, kind: "dot_scheduled"}, would_qualify: true,
    dot: {state: "verified", verified: true}},
  {...preflight, lanes: preflight.lanes.map(row => ({...row, recovery_request: {}}))},
  {...preflight, three_consecutive: true, receipt_sha256: "f".repeat(64)},
]) {
  await load(JSON.stringify(bad));
  assert.match(status.textContent, /Unable to display/);
  assert.equal(cards.children.length, 0);
}
const readyPreview = {...preflight, would_qualify: true,
  wake: {...preflight.wake, kind: "dot_scheduled"},
  dot: {state: "verified", verified: true},
  lanes: preflight.lanes.map(row => ({...row, state: "active_no_restart", goal_status: "Pursuing",
    reason: "same-thread work verified in active turn"}))};
await load(JSON.stringify(readyPreview));
assert.match(status.textContent, /Scheduled Watch preview · No receipt saved · Ready to record/);
assert.match(cards.children[5].text(), /Evidence present in preview/);
assert.doesNotMatch(cards.text(), /Verified in saved receipt/);
console.log(preflightArgument
  ? "Watch preflight: live manual connector capture rendered separately from a sealed receipt."
  : "Watch preflight: disposable preview rendered; false qualification and action envelope rejected.");

const windowArgument = process.argv.find(value => value.startsWith("--watch-window="));
if (windowArgument) {
  const report = JSON.parse(readFileSync(windowArgument.slice("--watch-window=".length), "utf8"));
  await load(JSON.stringify(report));
  assert.equal(cards.children.length, 4);
  for (const card of cards.children.slice(1)) assert.match(card.text(), /Watch receipt missing · Trigger delivery unknown/);
  assert.match(status.textContent, /Three consecutive qualifying checkpoints still needed/);
  console.log("Watch window: actual read-only export showed three missing receipts without claiming missed triggers.");
}

const serviceArgument = process.argv.find(value => value.startsWith("--pilot-service="));
if (serviceArgument) {
  const report = JSON.parse(readFileSync(serviceArgument.slice("--pilot-service=".length), "utf8"));
  await load(JSON.stringify(report));
  assert.match(status.textContent, /Status at the recorded time/);
  assert.match(cards.text(), /Absent when checked[\s\S]*Last checked[\s\S]*rollback/);
  await load(JSON.stringify({...report, state: "unverified", diagnostic: "Operation not permitted", exit_code: 1}));
  assert.match(cards.text(), /Registration unknown/);
  assert.doesNotMatch(cards.text(), /Absent when checked/);
  await load(JSON.stringify({...report, target: report.target.replace(/gui\/\d+/, "gui/99999")}));
  assert.match(status.textContent, /Invalid saved pilot service readback/);
  console.log("Pilot service view: real absence readback displayed; denial and wrong-domain absence never passed.");
}


const ownerWalkthrough = process.argv.find(value => value.startsWith("--owner-walkthrough="));
if (ownerWalkthrough) {
  const inputPath = ownerWalkthrough.slice("--owner-walkthrough=".length);
  await load(readFileSync(inputPath, "utf8"));
  assert.match(status.textContent, /Saved review.*Timing and read-only Goal status/);
  assert.equal(cards.children.length, 4);
  assert.match(cards.children[0].text(), /2 of 3[\s\S]*Service absent at both checks[\s\S]*Same-Goal recovery/);
  assert.match(cards.children[0].text(), /Native resume evidence[\s\S]*Readbacks match[\s\S]*Recovery evidence checked[\s\S]*Historical review/);
  assert.doesNotMatch(cards.children[0].text(), /Successor file SHA-256/);
  assert.match(cards.children[1].text(), /Receipt and invocation record match/);
  assert.match(cards.children[2].text(), /Receipt missing/);
  assert.match(cards.children[3].text(), /Receipt and invocation record match/);
  console.log("Owner walkthrough archive rendered with missed slot, historical recovery and current rollback evidence.");
}
