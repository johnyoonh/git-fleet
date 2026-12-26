# Linux build worker

Use a dedicated Linux account and an explicitly configured repository registry.
This adds an optional systemd **user** timer, not a new daemon or GitHub Actions
runner. The timer fetches local registered repositories only; it never syncs,
publishes, merges, executes PR tests, or deploys. A fetch can update remote-tracking
refs and prune stale refs, not switch an active task branch.

## Setup

Install Git, Python 3.11+, Bash, SSH client and systemd on the worker. Review and
pin the Git Fleet revision before installing. Run as a non-root user:

```sh
bash install.sh
mkdir -p ~/.config/git-fleet
# Create repos.tsv from config/repos.example.tsv; replace the example with
# explicitly approved local checkouts. Do not copy a personal registry wholesale.
~/.local/bin/git-fleet status --registry-only --local-only
~/.local/bin/git-fleet fetch --registry-only --local-only
bash contrib/systemd/install-fetch-timer.sh --install
# Only after manual fetch succeeds:
bash contrib/systemd/install-fetch-timer.sh --enable
systemctl --user list-timers git-fleet-fetch.timer
journalctl --user -u git-fleet-fetch.service -n 50
```

Default install path is ~/.local/bin/git-fleet. The units use the systemd user
manager's XDG config directory and normal default fleet state. For a custom
XDG or install path, inspect and adapt a separate local unit; no global
configuration or credentials are copied. Noninteractive authentication must
be scoped to selected repositories (read-only deploy keys where appropriate);
test it in the actual user service. Never copy a personal SSH key or provider
session. A fetch failure is visible in the journal; do not mark it successful.

If needed, an administrator may explicitly enable lingering with
`sudo loginctl enable-linger WORKER_USER` after confirming the account and
hardware are suitable for unattended operation. Linger is not enabled by
this installer. Disable with `systemctl --user disable --now git-fleet-fetch.timer`;
stop the active service separately if needed. Review whether to disable linger
as well. No power or network settings are changed.

## Verification

Use the existing [verification contract](VERIFICATION.md) for exact PR revisions.
Keep authenticated orchestration and signing outside disposable execution.
A worktree, separate Unix user, or filtered environment alone is not a sandbox;
use a credential-free VM for untrusted code and local Docker (never mount a
host Docker socket into untrusted jobs). Follow the target repository's rules:
where a project has its own final validation receipt, run that gate rather than
duplicating equivalent checks through verify-pr. Do not automatically reuse
receipts across changed source, base, check plan, or relevant environment.

Run only one heavy validation per small worker initially. Retain sanitized
receipts and compare timings before increasing concurrency. macOS and physical
iOS device tests remain on an appropriate separate executor. No native merge
authority, production credentials, Actions registration, or release automation
is granted here.

## Acceptance

- Check unit syntax with systemd-analyze verify where a user manager is available.
- Test a registry-only manual fetch, then start the timer and inspect its journal.
- Confirm no branch checkout, push, PR merge, or test command is scheduled.
- Restart the worker; confirm availability/linger only if explicitly enabled.
- Run a reviewed target-repository validation in a disposable worker environment.
