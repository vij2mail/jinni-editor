# Accepted differences

One file per golden video (`<videoId>.json`, model `shree_jobs.acceptance.AcceptedDifferences`). Each
entry records a **verified** difference between a DEV run and the approved edit that the owner has
accepted: the exact check and item, **both exact values**, the cause, what was verified, the evidence
(with SHA-256s), the decision, who accepted it and when.

Rules (enforced in code, `shree_jobs/acceptance.py`):

- Only a change reviewed in a pull request may edit these files.
- An accepted item shows as **ACCEPTED**, its own status, never PASS. If the output changes at all, the
  values stop matching and the check fails again. No tolerance is widened.
- Only `keep ranges` (FAIL/WARN) and `info card width` (WARN, already within the M1-07 graphics
  standard) can be accepted. B-roll timing, effect-free sections, Shimmer, cards' anchoring and time on
  screen, and the rest can never be accepted.
- An entry that matches nothing is reported as stale (WARN).

The golden regression tests (`media/tests/test_plan_golden.py`) never read these files. On the
golden package's own (proxy) inputs they stay strict: every keep range within 1 frame.
