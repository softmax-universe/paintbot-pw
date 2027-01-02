# CI repair evidence (replacement for PR 245)

## Dependency reproduction

Read Nimby 0.2.4 `src/nimby.nim`: worker exceptions can bypass the main-thread
`finally` that releases `NIMBY_HOME/nimbylock`. Locked installs clone with
`--no-checkout`, retry fetch internally three times, then checkout. An exhausted
fetch leaves tracked deletions; another sync reports `repo exists and has changes`.

Reproduced on CAOS Linux with Nim 2.2.10 compiling that version, a git shim and
real public vmath/mummy repositories (all scratch outside this source tree):

- Injected index clone failure: exit 1, lock remains; plain retry refuses lock.
- Injected three mummy fetch failures: exit 1, lock remains, `git status` shows
  tracked deletions; removing only lock results in `repo exists and has changes`.
- Actual helper: injected index failure once and exhausted mummy fetch retries;
  both subsequently succeed. Mummy is checked out at the hash in nimby.lock.

The helper uses an exclusive temporary NIMBY_HOME, not setup-nim's global home.
It removes only an empty lock after the child exits. It quarantines an incomplete
private index and only named failed fetch/checkout dependencies that did not
exist on entry. Preexisting directories, arbitrary modified work, unrecognized
errors and nonempty locks are not deleted. Quarantine is outside the checkout.
The third failure preserves its exit status; only dependency setup retries,
with the existing three-attempt limit and 10/20 second backoff. Tests never retry.

## Timing correction

The old estimate of 6.5–9 minutes plus one minute setup was optimistic, not a
measurement. At d5a9355a643e4101f0ea48cbec79467fe9e2a810, Windows run
https://github.com/softmax-universe/paintbot-pw/actions/runs/52428051038
has whole-job times 13m19, 12m43, 13m28, 10m12, 13m52, 8m17, 12m15, 13m39
for shards 0–7. These INCLUDE setup (one checkout took 103 seconds).
The test steps alone took 10m50, 11m47, 12m39, 9m30, 13m01, 7m29, 11m24,
12m46. Earlier review reported approximately 8.3–13.9 minutes, not headroom.

Windows now overlays 135 cold Windows command observations from that exact run
on the existing duration table. No Linux weights are presented as Windows
measurements. With reviewed PR 244 at 4fa977e9b76ddd4fcf75638530893344ba04f978
merged *locally for compatibility only*, list-scheduling simulation (two workers,
serial barrier, Windows exclusions) gives test-step estimates in seconds:
664, 635, 694, 675, 696, 695, 686, 694. Missing entries, including PR 244's new
commands, use the existing mixed-environment weights or 60-second default.
These are estimates, not new platform measurements or guarantees. With typical
observed setup (~50 seconds), the maximum estimate is ~12.4 minutes; even the
103-second checkout case plus other setup leaves some, but limited, headroom.

macOS increases from four to eight shards (still three workers per shard).
PR 244's measured 14.7-minute job is not evidence for a safe four-shard timeout.
More shards may queue longer; queueing is outside job execution timeout. Mixed
Linux duration simulation for the combined tree is 213–225 seconds of test time;
this is NOT a macOS speed prediction. Native PR checks must measure the result.
Linux remains eight shards/two workers. All jobs retain the org's maximum
15-minute timeout and matrices have at most eight shards. No tests are removed.

## Compatibility

Renamed cache tests to `test_ci_cache.py`, with manifest entries at the end,
separate from PR 244's inventory gate at the start. Merging the exact reviewed
PR 244 into the replacement in a scratch tree was clean, preserving the inventory
gate, its newly enabled tests and both Python test suites. Combined manifest:
160 commands, --check --of 8 succeeds. Neither PR 244 nor its branch is altered.

These checks do not build deployment images. No deploy workflow is dispatched.
