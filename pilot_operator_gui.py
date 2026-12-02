"""Local owner window for the exact prepared timing pilot."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from functools import partial
from math import ceil
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from pilot_timing_plan import TORONTO
from pilot_trial_review import draft_recovery_packet

SERVICE_LABELS = {
    "ready": "Ready for owner start",
    "registered": "Pilot registered",
    "removed": "Pilot registration is absent",
    "start_unverified": "Start result unverified. Refresh this exact service.",
    "stop_unverified": "Stop result unverified. Refresh this exact service.",
    "different_service": "Registered service does not match this prepared pilot",
    "service_unverified": "Registration could not be verified",
    "calendar_mismatch": "Mac calendar does not match Toronto for these slots",
    "calendar_occurrence_mismatch": "Choose dates for the first matching calendar times",
    "recorder_version_changed": "Prepared recorder needs a fresh review",
    "expired": "First slot has already opened",
    "receipt_already_present": "A timing receipt already exists for this run",
    "fixture": "Fixture workspace",
}
SLOT_LABELS = {
    "upcoming": "Upcoming",
    "awaiting_receipt": "Waiting for receipt",
    "receipt_missing": "Receipt missing",
    "invalid_receipt": "Invalid receipt",
    "timing_unverified": "Receipt saved · Invocation unverified",
    "timing_matched": "Receipt and invocation record match",
    "launchd_process_matched": "Launchd process matched · Trigger unverified",
}
REMOVAL_LABELS = {
    "fixture": "Fixture only",
    "removal_unverified": "Removal unverified",
    "owner_stop_due": "Pilot still registered · Owner Stop due",
    "absence_without_stop_readback": "Service absent · Earlier Stop readback unavailable",
    "removed_waiting_for_later_read": "Absent at removal · Later read pending",
    "absence_read_after_later_window": "Service absent after the later window",
}


def toronto_time(epoch):
    return datetime.fromtimestamp(epoch, TORONTO).strftime("%a %b %d · %H:%M:%S")


def describe_goal_scope(scope):
    if scope is None:
        return "Timing-only pilot"
    stamp = "%Y-%m-%d %H:%M:%S %Z"
    opened = datetime.fromtimestamp(scope["approved_from"], TORONTO).strftime(stamp)
    closed = datetime.fromtimestamp(scope["approved_until"], TORONTO).strftime(stamp)
    starts = len(scope["covered_starts"])
    pause = "\nOwner pause is active" if scope["owner_paused"] else ""
    return (f"Read-only Goal · {scope['target']['id']}\n"
            f"Approval reference · {scope['approval_ref']}\n"
            f"Objective SHA-256 · {scope['objective_sha256']}\n"
            f"Read window · {opened} to {closed} Toronto\n"
            f"{starts} of 3 slot starts inside the read window{pause}")


def next_view_refresh_at(report, after):
    if report["mode"] != "recorded":
        return None
    slots = report["slots"]
    actions = report["actions"]
    if report["state"] == "ready":
        boundaries = [slots[0]["slot"]]
    elif report["state"] == "registered" or ("start" in actions and "stop" not in actions):
        boundaries = [at for row in slots for at in (row["slot"], row["closes_at"] + 1)]
    elif report["trial_review"]["removal"] == "removed_waiting_for_later_read":
        boundaries = [report["trial_review"]["removal_evidence"]["comparison_due"]]
    else:
        return None
    return min((at for at in boundaries if at > after), default=None)


def open_setup(operator, goal_scope_path=None):
    root = tk.Tk()
    root.title("Braiin · Prepare timing pilot")
    root.minsize(530, 390)
    frame = ttk.Frame(root, padding=20)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text="Prepare three checks", font=("TkDefaultFont", 22, "bold")).pack(anchor="w")
    ttk.Label(frame, text=str(operator.directory), wraplength=470).pack(anchor="w", pady=(6, 14))
    ttk.Label(frame, text="First check in Toronto · YYYY-MM-DD HH:MM").pack(anchor="w")
    first = tk.StringVar(value=operator.suggested_start())
    entry = ttk.Entry(frame, textvariable=first, width=24)
    entry.pack(anchor="w", pady=(4, 10))
    scope_controls = ttk.Frame(frame)
    scope_controls.pack(fill="x")
    scope_name = ttk.Label(frame, wraplength=470)
    scope_name.pack(anchor="w", pady=(6, 10))
    details = ttk.Label(frame, wraplength=470, justify="left")
    details.pack(anchor="w", pady=(0, 14))
    actions = ttk.Frame(frame)
    actions.pack(fill="x")
    reviewed = None
    reviewed_scope = None
    prepared = False

    def reset(*_args):
        nonlocal reviewed, reviewed_scope
        reviewed = None
        reviewed_scope = None
        save.state(["disabled"])
        scope_name.config(text=f"Scope file · {goal_scope_path.name}" if goal_scope_path else "Timing only")
        details.config(text="Preview the three check times. Preparing saves the local files. Start is confirmed separately.")

    def preview():
        nonlocal reviewed, reviewed_scope
        reset()
        try:
            slots = operator.preview_setup(first.get())
            scope = operator.preview_goal_scope(goal_scope_path, slots)
            scope_text = describe_goal_scope(scope)
        except (OSError, OverflowError, ValueError) as error:
            details.config(text=str(error))
            return
        reviewed, reviewed_scope = slots, scope
        times = "\n".join(datetime.fromtimestamp(slot, TORONTO).strftime("%a %b %d, %Y · %H:%M %Z")
                          for slot in reviewed)
        details.config(text=f"{times}\n\n{scope_text}")
        save.state(["!disabled"])

    def save_plan():
        nonlocal prepared
        if reviewed is None:
            return
        try:
            operator.prepare_setup(first.get(), reviewed, goal_scope_path, reviewed_scope)
        except (OSError, OverflowError, ValueError) as error:
            reset()
            details.config(text=str(error))
            return
        prepared = True
        root.destroy()

    def choose_scope():
        nonlocal goal_scope_path
        selected = filedialog.askopenfilename(parent=root, title="Open approved read-only Goal scope",
                                              filetypes=[("Goal scope", "*.json")])
        if selected:
            goal_scope_path = Path(selected)
            reset()

    def timing_only():
        nonlocal goal_scope_path
        goal_scope_path = None
        reset()

    ttk.Button(scope_controls, text="Choose Goal scope…", command=choose_scope).pack(side="left", padx=(0, 8))
    ttk.Button(scope_controls, text="Timing only", command=timing_only).pack(side="left")
    ttk.Button(actions, text="Preview times", command=preview).pack(side="left", padx=(0, 8))
    save = ttk.Button(actions, text="Prepare pilot", command=save_plan)
    save.pack(side="left")
    first.trace_add("write", reset)
    entry.focus_set()
    reset()
    root.mainloop()
    return prepared


def open_gui(operator, invocations_path=None, recovery_path=None, recovery_packet_path=None):
    root = tk.Tk()
    root.title("Braiin · Timing pilot")
    root.minsize(680, 500)
    root.configure(background="#f7eef4")
    style = ttk.Style(root)
    style.configure("Workspace.TFrame", background="#f7eef4")
    style.configure("Workspace.TLabel", background="#f7eef4", foreground="#271f2a")
    style.configure("Heading.TLabel", background="#f7eef4", foreground="#271f2a",
                    font=("TkDefaultFont", 22, "bold"))
    frame = ttk.Frame(root, padding=20, style="Workspace.TFrame")
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text="Timing pilot", style="Heading.TLabel").pack(anchor="w")
    identity = ttk.Label(frame, style="Workspace.TLabel", wraplength=540)
    identity.pack(anchor="w", pady=(4, 8))
    summary = ttk.Label(frame, style="Workspace.TLabel", wraplength=540)
    summary.pack(anchor="w", pady=(0, 10))
    table = ttk.Treeview(frame, columns=("slot", "state"), show="headings", height=3)
    table.heading("slot", text="Scheduled check · Toronto")
    table.heading("state", text="Receipt state")
    table.column("slot", width=220)
    table.column("state", width=320)
    table.pack(fill="x")
    controls = ttk.Frame(frame, style="Workspace.TFrame")
    controls.pack(fill="x", pady=(10, 0))
    evidence_controls = ttk.Frame(frame, style="Workspace.TFrame")
    evidence_controls.pack(fill="x", pady=(6, 0))
    goal_controls = ttk.Frame(frame, style="Workspace.TFrame")
    goal_controls.pack(fill="x", pady=(6, 0))
    recovery_controls = ttk.Frame(frame, style="Workspace.TFrame")
    recovery_controls.pack(fill="x", pady=(6, 0))
    review = ttk.Label(frame, style="Workspace.TLabel", wraplength=540)
    review.pack(anchor="w", pady=(10, 2))
    detail = ttk.Label(frame, style="Workspace.TLabel", wraplength=540)
    detail.pack(anchor="w", pady=(8, 12))
    report = None
    pending = None
    diagnostic_job = None
    view_timer = None
    evidence_revision = 0

    def view_request(include_calendar=False, *, include_goal_source=False):
        return partial(operator.read, invocations_path, recovery_path, include_calendar,
                       recovery_packet_path=recovery_packet_path, include_goal_source=include_goal_source)

    def show(result):
        nonlocal report
        report = result
        target = result.get("goal_observer_target")
        identity.config(text=result["service"]["target"]
                        + (f"\nRead-only Goal: {target['id']}" if target else ""))
        summary.config(text=f"{SERVICE_LABELS[result['state']]}  ·  Checked {toronto_time(result['checked_at'])}")
        selected = table.selection()
        table.delete(*table.get_children())
        for index, row in enumerate(result["slots"]):
            table.insert("", "end", iid=str(index),
                         values=(toronto_time(row["slot"]), SLOT_LABELS[row["state"]]))
        trial = result["trial_review"]
        timing = f"Receipts matching supplied invocations  {trial['matched_slots']} / 3"
        if trial.get("timing_hold"):
            timing += f" · {trial['timing_hold']}"
        if invocations_path is not None:
            timing += f"\nInvocation file  {invocations_path.name}"
        overview = f"{timing}\nRemoval  {REMOVAL_LABELS[trial['removal']]}"
        if trial["removal"] == "owner_stop_due":
            overview += f"\nStop due since  {toronto_time(trial['stop_due_at'])}"
        if proof := trial.get("removal_evidence"):
            label = "First verified absence (later read)" if proof.get("origin") == "reconciled" else "After Stop"
            overview += f"\n{label}  {toronto_time(proof['after_stop'])}"
            if trial["removal"] == "absence_read_after_later_window":
                overview += f" · Later read  {toronto_time(proof['latest_read'])}"
        if source := result.get("goal_source_preflight"):
            overview += f"\nGoal source check  {source['reason']}"
        observation = trial.get("goal_observation")
        if observation is not None:
            overview += f"\nScheduled Goal read  {observation['reason']}"
            if "next_step" in observation:
                overview += f"\nNext step  {observation['next_step']}"
        goal = trial["goal"]
        overview += f"\nGoal recovery  {goal['reason']}"
        if native := goal.get("native_resume_evidence"):
            overview += f"\nNative resume evidence matches  {toronto_time(native['after_at'])}"
        if baseline := goal.get("refreshed_baseline"):
            overview += (f"\nScheduled Goal read  {toronto_time(baseline['scheduled_at'])}"
                         f" · Before action  {toronto_time(baseline['before_at'])}")
        if goal.get("artifact_sha256"):
            overview += "\nSuccessor file re-read and matched"
        elif goal.get("evidence_source") == "saved_review":
            overview += "\nHistorical review · Open the packet for a current check"
        if "reviewed_at" in goal:
            overview += f"\nRecovery evidence checked  {toronto_time(goal['reviewed_at'])}"
        review.config(text=overview)
        detail.config(text=result.get("calendar_log_hold")
                      or "Select a slot to inspect its receipt and any macOS log entries.")
        refresh.state(["!disabled"])
        save_review.state(["!disabled"] if diagnostic_job is None else ["disabled"])
        save_invocation.state(["!disabled"] if diagnostic_job is None else ["disabled"])
        open_invocations.state(["!disabled"] if diagnostic_job is None else ["disabled"])
        read_calendar.state(["!disabled"] if result["mode"] == "recorded" and diagnostic_job is None else ["disabled"])
        open_packet.state(["!disabled"] if target and diagnostic_job is None else ["disabled"])
        open_saved_recovery.state(["!disabled"] if target and diagnostic_job is None else ["disabled"])
        save_recovery.state(["!disabled"] if result.get("inspected_recovery_review") and diagnostic_job is None
                            else ["disabled"])
        goal_source.state(["!disabled"] if target and diagnostic_job is None else ["disabled"])
        view_events.state(["disabled"])
        start.state(["!disabled"] if result["state"] == "ready" else ["disabled"])
        stop.state(["!disabled"] if result["state"] == "registered" else ["disabled"])
        can_reconcile = (trial["removal"] == "absence_without_stop_readback"
                         and "absence_readback" not in result["actions"].get("stop", {}))
        reconcile.state(["!disabled"] if can_reconcile else ["disabled"])
        if not selected:
            selected = tuple(str(index) for index, row in enumerate(result["slots"])
                             if "calendar_log" in row)[:1]
        if selected:
            table.selection_set(selected[0])
        show_slot()
        if "recovery_draft_notice" in result:
            detail.config(text=result["recovery_draft_notice"])
        schedule_view_refresh(result, result["checked_at"])

    def show_slot(_event=None):
        if report is None or (_event is not None and pending is not None):
            return
        selected = table.selection()
        row = report["slots"][int(selected[0])] if selected else None
        draft.config(text="Save selected draft" if row else "Save recovery draft")
        draft.state(["disabled"])
        capture.state(["disabled"])
        if diagnostic_job is None:
            try:
                draft_recovery_packet(report, scheduled_slot=row["slot"] if row else None)
            except ValueError:
                pass
            else:
                draft.state(["!disabled"])
                if row and report["mode"] == "recorded":
                    capture.state(["!disabled"])
        if row is None:
            return
        description = row["reason"]
        if invocation := row.get("supplied_invocation"):
            description += (f"\nSupplied invocation · {invocation['source']} · {invocation['invocation_id']}"
                            f" · {toronto_time(invocation['started_at'])}"
                            f"\nSource reference · {invocation['ref']}")
            if "receipt_sha256" in row:
                description += f"\nReceipt SHA-256 · {row['receipt_sha256']}"
        if row.get("invocation_hold"):
            description += f"\nInvocation evidence held · {row['invocation_hold']}"
        if row.get("launchd_pid"):
            description += f" · PID {row['launchd_pid']}"
        if row.get("launchd_reason"):
            description += f" · OS reason shown: {row['launchd_reason']}"
        if row.get("launch_reason_debug"):
            at = toronto_time(row["launch_reason_at"])
            description += f"\nLaunch reason (debug readback, {at})\n{row['launch_reason_debug']}"
        elif row.get("launch_reason_hold"):
            description += f"\n{row['launch_reason_hold']}"
        calendar = row.get("calendar_log")
        if calendar is not None:
            description += f"\nmacOS log · {calendar['reason']}"
            if reference := calendar.get("invocation_reference"):
                message = ("Original event re-read" if reference["reread"] else "Original event unavailable")
                description += f"\n{message} · Trigger unverified"
        elif report.get("calendar_log_hold"):
            description += f"\n{report['calendar_log_hold']}"
        view_events.state(["!disabled"] if calendar and calendar.get("events") else ["disabled"])
        check = row.get("goal_check")
        if check:
            description += f"\nGoal check · {check.get('reason', 'Saved reason unavailable.')}"
            current = report["trial_review"].get("goal_observation", {})
            if current.get("slot") == row["slot"] and "turn" in current:
                description += f"\n{toronto_time(current['observed_at'])} · Turn {current['turn']}"
                if identity := current.get("native_identity"):
                    description += (f"\nGoal created {toronto_time(identity['created_at'])}"
                                    f" · {identity['tokens_used']} tokens · {identity['time_used_seconds']}s used")
        elif row.get("goal_check_hold"):
            description += f"\n{row['goal_check_hold']}"
        detail.config(text=description)

    table.bind("<<TreeviewSelect>>", show_slot)

    def open_events():
        selected = table.selection()
        if pending is not None or report is None or not selected:
            return
        row = report["slots"][int(selected[0])]
        events = row.get("calendar_log", {}).get("events", [])
        if not events:
            return
        window = tk.Toplevel(root)
        window.title("Braiin · macOS log entries")
        ttk.Label(window, text=f"{report['service']['target']} · {toronto_time(row['slot'])}").pack(padx=12, pady=8)
        log = ScrolledText(window, wrap="word", width=74, height=18, padx=8, pady=8)
        log.pack(fill="both", expand=True, padx=12)
        for event in events:
            reference = event.get("source_reference")
            identifier = f"{reference}\n" if reference else ""
            log.insert("end", f"{event['timestamp']}\n{identifier}{event['message']}\n\n")
        log.configure(state="disabled")
        ttk.Button(window, text="Close", command=window.destroy).pack(anchor="e", padx=12, pady=8)
        window.bind("<Escape>", lambda _event: window.destroy())
        log.focus_set()

    def receive():
        nonlocal pending, report
        if not pending.done():
            root.after(75, receive)
            return
        try:
            show(pending.result())
        except Exception as error:
            report = None
            summary.config(text="Pilot action or readback could not be verified")
            detail.config(text=str(error))
            refresh.state(["!disabled"])
        finally:
            pending = None

    def submit(function, *args):
        nonlocal pending
        if pending is not None:
            return
        for button in (start, stop, reconcile, refresh, save_review, save_invocation, open_invocations,
                       read_calendar, view_events, draft, capture, open_packet, open_saved_recovery,
                       save_recovery, goal_source):
            button.state(["disabled"])
        detail.config(text="Checking the exact pilot…")
        pending = executor.submit(function, *args)
        root.after(75, receive)

    def schedule_view_refresh(baseline, after):
        nonlocal view_timer
        if view_timer is not None:
            root.after_cancel(view_timer)
            view_timer = None
        at = next_view_refresh_at(baseline, after)
        if at is None:
            return

        def request():
            nonlocal view_timer
            view_timer = None
            if report is not baseline or pending is not None:
                return
            if operator.now() < at:
                schedule_view_refresh(baseline, after)
                return
            revision = evidence_revision
            read = executor.submit(view_request())

            def finish():
                if report is not baseline or pending is not None or evidence_revision != revision:
                    return
                if not read.done():
                    root.after(75, finish)
                    return
                try:
                    result = read.result()
                except Exception:
                    detail.config(text="The automatic readback is unavailable. Use Refresh to check this pilot.")
                    schedule_view_refresh(baseline, at)
                else:
                    show(result)

            root.after(75, finish)

        # Long waits re-arm without reading. Only the open window needs this timer.
        delay = min(2_000_000_000, max(1, ceil((at - operator.now()) * 1000)))
        view_timer = root.after(delay, request)

    def read_diagnostic(function, message):
        nonlocal diagnostic_job
        if pending is not None or diagnostic_job is not None or report is None:
            return
        baseline = report
        save_review.state(["disabled"])
        save_invocation.state(["disabled"])
        draft.state(["disabled"])
        capture.state(["disabled"])
        open_invocations.state(["disabled"])
        read_calendar.state(["disabled"])
        open_packet.state(["disabled"])
        open_saved_recovery.state(["disabled"])
        save_recovery.state(["disabled"])
        goal_source.state(["disabled"])
        detail.config(text=message)
        diagnostic_job = executor.submit(function)

        def receive_diagnostic():
            nonlocal diagnostic_job
            if not diagnostic_job.done():
                root.after(75, receive_diagnostic)
                return
            finished, diagnostic_job = diagnostic_job, None
            if pending is not None or report is None:
                return
            save_review.state(["!disabled"])
            save_invocation.state(["!disabled"])
            open_invocations.state(["!disabled"])
            if report["mode"] == "recorded":
                read_calendar.state(["!disabled"])
            if report.get("goal_observer_target"):
                open_packet.state(["!disabled"])
                open_saved_recovery.state(["!disabled"])
                goal_source.state(["!disabled"])
            if report.get("inspected_recovery_review"):
                save_recovery.state(["!disabled"])
            if report is not baseline:
                show_slot()
                return
            try:
                result = finished.result()
            except Exception as error:
                show_slot()
                detail.config(text=f"The readback could not be completed. {error}")
            else:
                show(result)

        root.after(75, receive_diagnostic)

    def choose_recovery(*, saved=False):
        nonlocal recovery_path, recovery_packet_path, evidence_revision
        label = "Saved recovery review" if saved else "Recovery packet"
        selected = filedialog.askopenfilename(parent=root, title=f"Open {label.lower()}",
                                              filetypes=[(label, "*.json")])
        if not selected or pending is not None or diagnostic_job is not None or report is None:
            return
        recovery_path = Path(selected) if saved else None
        recovery_packet_path = None if saved else Path(selected)
        evidence_revision += 1
        message = ("Checking the historical recovery review against the original slot…" if saved
                   else "Checking the recovery packet and re-reading its successor file…")
        read_diagnostic(view_request(), message)

    def choose_invocations():
        nonlocal invocations_path, evidence_revision
        if pending is not None or diagnostic_job is not None or report is None:
            return
        selected = filedialog.askopenfilename(parent=root, title="Open invocation records",
                                              filetypes=[("Invocation records", "*.json")])
        if not selected or pending is not None or diagnostic_job is not None or report is None:
            return
        invocations_path = Path(selected)
        evidence_revision += 1
        read_diagnostic(view_request(), "Checking the supplied invocation records…")

    def save_current(save, label):
        if pending is not None or diagnostic_job is not None or report is None:
            return
        try:
            destination = save(report)
        except FileExistsError:
            detail.config(text=f"{label} already exists in the private pilot workspace.")
        except (OSError, KeyError, TypeError, ValueError) as error:
            detail.config(text=f"{label} could not be saved. {error}")
        else:
            detail.config(text=f"{label} saved at {destination}")

    def confirm(action):
        reviewed = report
        if reviewed is None:
            return
        subject = reviewed["service"]["target"]
        target = reviewed.get("goal_observer_target")
        if action == "start":
            subject += "\n\nToronto check times\n" + "\n".join(toronto_time(row["slot"]) for row in reviewed["slots"])
            if "goal_scope_review" in reviewed:
                try:
                    subject += "\n\n" + describe_goal_scope(reviewed["goal_scope_review"])
                except (OverflowError, ValueError, OSError) as error:
                    detail.config(text=f"The Goal read window could not be displayed. {error}")
                    return
            elif target:
                subject += f"\nRead-only Goal: {target['id']}"
        explanation = ("Register these three future timing checks?" if action == "start"
                       else "Remove this exact timing service from launchd?")
        if messagebox.askyesno(f"{action.capitalize()} timing pilot",
                               f"{explanation}\n\n{subject}", parent=root):
            submit(apply, action, reviewed["confirmation"])

    def apply(action, confirmation):
        if action == "reconcile-stop":
            result = operator.reconcile_stop(confirmation)
        else:
            result = operator.act(action, confirmation)
        if invocations_path or recovery_path or recovery_packet_path:
            return operator.read(invocations_path, recovery_path, recovery_packet_path=recovery_packet_path)
        return result

    refresh = ttk.Button(controls, text="Refresh", command=lambda: submit(view_request()))
    def save_draft(*, capture_before=False):
        if report is None or pending is not None or diagnostic_job is not None:
            return
        selected = table.selection()
        if capture_before and not selected:
            return
        scheduled_slot = report["slots"][int(selected[0])]["slot"] if selected else None
        save = partial(operator.save_recovery_draft, report, invocations_path, recovery_path,
                       recovery_packet_path=recovery_packet_path, scheduled_slot=scheduled_slot,
                       capture_before=capture_before)
        message = ("Reading the same Goal and saving a private draft…" if capture_before
                   else "Checking the scheduled observation and saving a private draft…")
        read_diagnostic(save, message)

    draft = ttk.Button(goal_controls, text="Save recovery draft", command=save_draft)
    capture = ttk.Button(goal_controls, text="Capture before read", command=lambda: save_draft(capture_before=True))
    open_packet = ttk.Button(recovery_controls, text="Open recovery packet…", command=choose_recovery)
    open_saved_recovery = ttk.Button(recovery_controls, text="Open saved recovery…",
                                    command=lambda: choose_recovery(saved=True))
    save_recovery = ttk.Button(recovery_controls, text="Save recovery review",
                               command=lambda: save_current(operator.save_recovery_review, "Recovery review"))
    goal_source = ttk.Button(goal_controls, text="Check Goal source", command=lambda: read_diagnostic(
        view_request(include_goal_source=True), "Checking the staged read-only Goal source…"))
    for button in (goal_source, draft, capture, open_packet, open_saved_recovery, save_recovery):
        button.pack(side="left", padx=(0, 8))
    open_invocations = ttk.Button(evidence_controls, text="Open invocation records…", command=choose_invocations)
    read_calendar = ttk.Button(evidence_controls, text="Read macOS log", command=lambda: read_diagnostic(
        view_request(include_calendar=True), "Reading macOS log entries for closed slots…"))
    view_events = ttk.Button(evidence_controls, text="View entries…", command=open_events)
    save_invocation = ttk.Button(evidence_controls, text="Save invocation draft", command=lambda:
        save_current(operator.save_invocation_draft, "Invocation draft"))
    save_review = ttk.Button(controls, text="Save review", command=lambda: save_current(operator.save_review, "Review"))
    start = ttk.Button(controls, text="Start pilot…", command=lambda: confirm("start"))
    stop = ttk.Button(controls, text="Stop pilot…", command=lambda: confirm("stop"))
    reconcile = ttk.Button(controls, text="Record Stop readback", command=lambda: submit(
        apply, "reconcile-stop", report["confirmation"]))
    for button in (refresh, start, stop, reconcile, save_review, open_invocations, save_invocation,
                   read_calendar, view_events):
        button.pack(side="left", padx=(0, 8))
    with ThreadPoolExecutor(max_workers=3) as executor:
        submit(view_request())
        root.mainloop()
