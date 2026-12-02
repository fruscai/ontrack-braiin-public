"""Local confirmation window for a blocked disposable Goal."""
import tkinter as tk
from tkinter import messagebox, ttk


def open_gui(prepared, apply):
    root = tk.Tk()
    root.title("Braiin · Goal resume rehearsal")
    root.minsize(560, 290)
    frame = ttk.Frame(root, padding=20)
    frame.pack(fill="both", expand=True)
    thread = prepared["target"]["id"]
    ttk.Label(frame, text="Resume the existing fixture Goal",
              font=("TkDefaultFont", 19, "bold")).pack(anchor="w", pady=(0, 8))
    ttk.Label(frame, text=f"Fixture thread  {thread}", wraplength=520).pack(anchor="w")
    ttk.Label(frame, text=f"Prior turn  {prepared['prior_turn']}", wraplength=520).pack(anchor="w")
    goal = prepared["preview"]["before"]
    ttk.Label(frame, text=goal["objective"], wraplength=520).pack(anchor="w", pady=10)
    status = ttk.Label(frame, text="Blocked → Active · Status only", wraplength=520)
    status.pack(anchor="w", pady=6)

    def choose():
        if not messagebox.askyesno("Confirm fixture resume",
                f"Change only the status for {thread}?", parent=root):
            return
        action.state(["disabled"])
        try:
            result = apply(prepared)
        except Exception as error:
            status.config(text=str(error))
            return
        if result["state"] == "fixture_status_readback":
            status.config(text="Fixture read back Active with its original objective and usage. "
                               "Fresh successor output is still pending.")
        else:
            status.config(text="Resume result unverified. Inspect the saved attempt before reconsidering it.")

    action = ttk.Button(frame, text="Confirm status-only resume…", command=choose)
    action.pack(anchor="w", pady=15)
    root.mainloop()
