# Local Orca dispatch (opt-in)

Run only on a trusted executor with the installed Orca runtime. This module consumes the signed job contract from `github-agent-router`, verifies exact repository/base SHA/signature/live Orca model availability, optionally auto-creates an Orca Run & Task from trusted local spec templates (or uses a preapproved local `task_id`), launches a supervised Orca worker, polls the authenticated broker, and monitors completion. It never changes the default branch or invokes the merge evaluator. See https://orca.dev/docs/cli/orchestration.

## Security boundaries

- Policy and state directories must be owner-controlled (`0700`/`0600`), not writable by workers.
- Provision `ORCA_JOB_KEY_HEX` and `BROKER_TARGET_TOKEN` via a local secret manager; never store them in Git or log them.
- Issue text and remote job envelopes never supply shell commands or prompts. Automatic task creation only interpolates validated scalar fields (`repository`, `issue`, `base_sha`, `task_class`, `job_id`, `target`) into trusted local `spec_templates`.
- New child worktrees default to `--setup skip` so unreviewed repo setup hooks do not execute automatically.
- Reservations are written atomically (`O_EXCL` + `fsync`) before calling Orca. Any failure after reservation transitions to `ambiguous` and is never auto-retried.
- Worker completion receipts carry `"verification_status": "pending_git_fleet_verify_pr"`. A launch or `worker_done` event is NOT merge or QA proof; use `git-fleet verify-pr` for exact-candidate verification.

## Trusted local policy shape

Supports two approval modes (either or both):
1. **Per-job preapproval (`jobs`)**: keyed by `job_id`, pinning `repository`, `issue`, `base_sha`, `task_class`, `route`, `checkout`, and optional preapproved `task_id`.
2. **Repository/task-class approval (`repos`)**: keyed by `owner/repo`, pinning `checkout`, `allowed_task_classes`, optional `allowed_agents`/`allowed_route_ids`, `setup_policy` (`"skip"` default), `worktree_mode` (`"new-child"` default), optional `orca_repo`, optional `coordinator_from`, and trusted `spec_templates` keyed by `task_class`.

## CLI usage

```sh
# Dry-run plan (default; no Orca calls or state writes)
git-fleet orca-dispatch plan --job path/to/job.json --policy path/to/policy.json --state-dir path/to/state

# Execute a single local signed job
ORCA_JOB_KEY_HEX="$KEY_HEX" git-fleet orca-dispatch execute \
  --job path/to/job.json --policy path/to/policy.json --state-dir path/to/state

# Poll authenticated broker once (HTTPS required; redirects rejected)
ORCA_JOB_KEY_HEX="$KEY_HEX" BROKER_TARGET_TOKEN="$TOKEN" git-fleet orca-dispatch poll \
  --broker-url https://broker.example --policy path/to/policy.json --state-dir path/to/state --once --execute

# Monitor launched workers and report terminal state back to the broker
BROKER_TARGET_TOKEN="$TOKEN" git-fleet orca-dispatch monitor \
  --policy path/to/policy.json --state-dir path/to/state --broker-url https://broker.example --wait

# Inspect local dispatch records
git-fleet orca-dispatch status --state-dir path/to/state
```

## Scheduled polling on macOS

If enabling periodic local polling via a macOS LaunchAgent, invoke `git-fleet orca-dispatch poll --once` through a signed application helper bundle (such as `~/Applications/Git Sync.app/Contents/MacOS/<Runner>`) rather than a raw `/bin/bash` or `/bin/zsh` entry point, and ensure a live Orca coordinator identity (`coordinator_from` or Orca terminal environment) is configured.

## Verification

```sh
python3 -m unittest discover -s tests -p 'test_orca_dispatch.py' -v
```
