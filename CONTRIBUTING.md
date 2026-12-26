# Contributing to OnTrack / Braiin

Start with the synthetic registry in the quickstart. When changing a timing rule, test the tick immediately before the boundary and the tick at the boundary. Share the synthetic timestamp and expected state without sharing a live registry.

From the repository root, run the following check in a POSIX shell.

```sh
python3 -B -m unittest test_inventory_fixture test_due_check test_goal_stall_check
```

## What to include in a change

For timing changes, include the evidence, clock value and expected decision for the first eligible tick. Check that replaying a receipt cannot create a second request.

Include the revision you tested and the first failing step. See [setup and troubleshooting](README.md) and [security guidance](SECURITY.md).
