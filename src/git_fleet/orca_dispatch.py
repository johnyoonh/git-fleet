"""Local Orca dispatch, automatic task creation, broker polling, and completion monitoring.

Never invokes the merge evaluator, changes the default branch, or produces a merge/QA receipt.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

FIELDS = {
    "version",
    "repository",
    "issue",
    "base_sha",
    "task_class",
    "target",
    "expires_at",
    "job_id",
    "route",
}
TASK_CLASSES = ("audit", "docs", "implementation", "security", "device")
SAFE = re.compile(r"^[A-Za-z0-9_.:/-]{1,160}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
TASK_ID_RE = re.compile(r"^task_[A-Za-z0-9_-]{1,120}$")
RUN_ID_RE = re.compile(r"^run_[A-Za-z0-9_-]{1,120}$")
DISPATCH_ID_RE = re.compile(r"^(?:dispatch|ctx)_[A-Za-z0-9_-]{1,120}$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9._~-]{32,256}$")
WORKTREE_MODES = ("new-child", "new-top-level", "current")
SETUP_POLICIES = ("skip", "run", "inherit")
ORCA_ENV_KEYS = (
    "PATH",
    "HOME",
    "USER",
    "TMPDIR",
    "LANG",
    "XDG_CONFIG_HOME",
    "XDG_STATE_HOME",
    "ORCA_USER_DATA_PATH",
    "ORCA_ENVIRONMENT",
    "ORCA_AGENT_SESSION_ID",
    "ORCA_TERMINAL_HANDLE",
    "ORCA_STRUCTURED_SESSION",
)


class DispatchError(ValueError):
    """Base error for local Orca dispatch failures."""


class PreLaunchBlockedError(DispatchError):
    """Job failed validation/preconditions BEFORE reserving or starting a worker."""


class AmbiguousLaunchError(DispatchError):
    """Launch failed or returned unconfirmed state AFTER reserving; never auto-retry."""

    def __init__(self, message: str, *, dispatch_id: str | None = None, details: dict | None = None):
        super().__init__(message)
        self.dispatch_id = dispatch_id
        self.details = details or {}


class BrokerError(RuntimeError):
    """Raised when an authenticated broker HTTP call fails."""

    def __init__(self, message: str, status: int | None = None, body: dict | None = None):
        super().__init__(message)
        self.status = status
        self.body = body


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise BrokerError(f"broker redirect rejected (HTTP {code})", status=code)


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def _record_path(state_dir: str | Path, job_id: str) -> Path:
    return Path(state_dir) / (hashlib.sha256(job_id.encode()).hexdigest() + ".json")


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}.{time.time_ns()}")
    try:
        with temp.open("x", encoding="utf-8") as handle:
            os.chmod(temp, 0o600)
            json.dump(data, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


def _sanitized_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k in ORCA_ENV_KEYS}


def _render_trusted_spec(template: str, payload: dict) -> str:
    if not isinstance(template, str) or not template.strip():
        raise PreLaunchBlockedError("missing trusted spec template")
    substitutions = {
        "repository": payload["repository"],
        "issue": str(payload["issue"]),
        "base_sha": payload["base_sha"],
        "task_class": payload["task_class"],
        "job_id": payload["job_id"],
        "target": payload["target"],
    }
    try:
        return template.format(**substitutions)
    except (KeyError, ValueError) as exc:
        raise PreLaunchBlockedError("invalid trusted spec template placeholders") from exc


def verify(envelope: dict, policy: dict, key: bytes, now: int | None = None):
    """Verify HMAC-SHA256 signature, envelope schema, expiry, and trusted local policy."""
    now = int(time.time()) if now is None else now
    if not isinstance(key, bytes) or len(key) < 32 or not isinstance(envelope, dict) or set(envelope) != {"payload", "signature"}:
        raise PreLaunchBlockedError("invalid envelope or key")
    p = envelope["payload"]
    if not isinstance(p, dict):
        raise PreLaunchBlockedError("invalid payload")
    expected = hmac.new(key, b"orca-job/v1\n" + canonical(p), hashlib.sha256).hexdigest()
    if not isinstance(envelope["signature"], str) or not hmac.compare_digest(expected, envelope["signature"]):
        raise PreLaunchBlockedError("signature mismatch")
    if set(p) != FIELDS or p["version"] != 1 or p["target"] != policy.get("target"):
        raise PreLaunchBlockedError("scope mismatch")
    if type(p["expires_at"]) is not int or not now < p["expires_at"] <= now + 86400:
        raise PreLaunchBlockedError("expired or invalid job")
    if p["task_class"] not in TASK_CLASSES:
        raise PreLaunchBlockedError("unsupported task class")
    if not isinstance(p["repository"], str) or not REPO_RE.fullmatch(p["repository"]):
        raise PreLaunchBlockedError("invalid repository")
    if not isinstance(p["base_sha"], str) or not SHA_RE.fullmatch(p["base_sha"]) or type(p["issue"]) is not int or p["issue"] < 1:
        raise PreLaunchBlockedError("invalid revision")
    if not isinstance(p["job_id"], str) or not SAFE.fullmatch(p["job_id"]):
        raise PreLaunchBlockedError("invalid job identity")
    route = p["route"]
    if not isinstance(route, dict) or set(route) != {"id", "agent", "model", "effort"} or not all(
        isinstance(v, str) and SAFE.fullmatch(v) for v in route.values()
    ):
        raise PreLaunchBlockedError("invalid route")

    # Resolve approval from either explicit per-job entry or repository/task-class policy.
    jobs_map = policy.get("jobs") or {}
    repos_map = policy.get("repos") or {}
    explicit = jobs_map.get(p["job_id"]) if isinstance(jobs_map, dict) else None
    repo_cfg = repos_map.get(p["repository"]) if isinstance(repos_map, dict) else None

    if explicit is not None:
        if not isinstance(explicit, dict) or any(
            p[k] != explicit.get(k) for k in ("repository", "issue", "base_sha", "task_class", "route")
        ):
            raise PreLaunchBlockedError("job not locally approved")
        task_id = explicit.get("task_id")
        if task_id is not None and (not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id)):
            raise PreLaunchBlockedError("invalid local Orca task")
        run_id = explicit.get("run_id")
        if run_id is not None and (not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id)):
            raise PreLaunchBlockedError("invalid local Orca run")
        checkout = explicit.get("checkout")
        if not isinstance(checkout, str) or not checkout:
            raise PreLaunchBlockedError("missing approved checkout")
        spec = None
        if task_id is None:
            if isinstance(explicit.get("spec"), str) and explicit["spec"].strip():
                spec = explicit["spec"]
            else:
                tmpl = explicit.get("spec_template") or (policy.get("spec_templates") or {}).get(p["task_class"])
                spec = _render_trusted_spec(tmpl, p)
        approval = {
            "mode": "preapproved_task" if task_id else "auto_create_task",
            "checkout": checkout,
            "task_id": task_id,
            "run_id": run_id,
            "spec": spec,
            "task_title": explicit.get("task_title") or f"{p['task_class']}: {p['repository']}#{p['issue']} ({p['job_id']})",
            "base_branch": explicit.get("base_branch", "main"),
            "worktree_mode": explicit.get("worktree_mode", "new-child"),
            "setup_policy": explicit.get("setup_policy", "skip"),
            "orca_repo": explicit.get("orca_repo"),
            "coordinator_from": explicit.get("coordinator_from") or policy.get("coordinator_from"),
            "verify_live_models": explicit.get("verify_live_models", policy.get("verify_live_models", True)),
            "allow_unprobed_agents": explicit.get("allow_unprobed_agents", policy.get("allow_unprobed_agents", False)),
            "use_base_branch_flag": explicit.get("use_base_branch_flag", policy.get("use_base_branch_flag", False)),
            "keep_open": bool(explicit.get("keep_open", False)),
        }
    elif isinstance(repo_cfg, dict):
        allowed_classes = repo_cfg.get("allowed_task_classes") or []
        if p["task_class"] not in allowed_classes:
            raise PreLaunchBlockedError("task class not locally approved for repository")
        allowed_agents = repo_cfg.get("allowed_agents", policy.get("allowed_agents"))
        if allowed_agents is not None and route["agent"] not in allowed_agents:
            raise PreLaunchBlockedError("agent not locally approved")
        allowed_route_ids = repo_cfg.get("allowed_route_ids", policy.get("allowed_route_ids"))
        if allowed_route_ids is not None and route["id"] not in allowed_route_ids:
            raise PreLaunchBlockedError("route not locally approved")
        checkout = repo_cfg.get("checkout")
        if not isinstance(checkout, str) or not checkout:
            raise PreLaunchBlockedError("missing approved repository checkout")
        templates = repo_cfg.get("spec_templates") or policy.get("spec_templates") or {}
        spec = _render_trusted_spec(templates.get(p["task_class"]), p)
        run_id = repo_cfg.get("run_id") or policy.get("run_id")
        if run_id is not None and (not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id)):
            raise PreLaunchBlockedError("invalid local Orca run")
        approval = {
            "mode": "auto_create_task",
            "checkout": checkout,
            "task_id": None,
            "run_id": run_id,
            "spec": spec,
            "task_title": f"{p['task_class']}: {p['repository']}#{p['issue']} ({p['job_id']})",
            "base_branch": repo_cfg.get("base_branch", "main"),
            "worktree_mode": repo_cfg.get("worktree_mode", "new-child"),
            "setup_policy": repo_cfg.get("setup_policy", "skip"),
            "orca_repo": repo_cfg.get("orca_repo"),
            "coordinator_from": repo_cfg.get("coordinator_from") or policy.get("coordinator_from"),
            "verify_live_models": repo_cfg.get("verify_live_models", policy.get("verify_live_models", True)),
            "allow_unprobed_agents": repo_cfg.get("allow_unprobed_agents", policy.get("allow_unprobed_agents", False)),
            "use_base_branch_flag": repo_cfg.get("use_base_branch_flag", policy.get("use_base_branch_flag", False)),
            "keep_open": bool(repo_cfg.get("keep_open", False)),
        }
    else:
        raise PreLaunchBlockedError("job not locally approved")

    if approval["worktree_mode"] not in WORKTREE_MODES:
        raise PreLaunchBlockedError("invalid worktree_mode")
    if approval["setup_policy"] not in SETUP_POLICIES:
        raise PreLaunchBlockedError("invalid setup_policy")
    if not isinstance(approval["base_branch"], str) or not SAFE.fullmatch(approval["base_branch"]):
        raise PreLaunchBlockedError("invalid base_branch")
    return p, approval


def _run_cmd(args: list[str], *, cwd: Path, env: dict[str, str], runner=subprocess.run, timeout: int = 30, input_text: str | None = None):
    kwargs = {
        "cwd": cwd,
        "env": env,
        "capture_output": True,
        "text": True,
        "timeout": timeout,
        "check": False,
    }
    if input_text is not None:
        kwargs["input"] = input_text
    return runner(args, **kwargs)


def _parse_json_stdout(proc, label: str) -> dict:
    raw = (getattr(proc, "stdout", None) or "").strip()
    if not raw:
        raise ValueError(f"{label} produced empty output")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{label} produced invalid JSON") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"{label} produced unexpected JSON shape")
    return parsed


def _is_orca_ready(status_doc: dict) -> bool:
    if status_doc.get("ok") is not True:
        return False
    runtime = (status_doc.get("result") or {}).get("runtime")
    if isinstance(runtime, dict):
        if runtime.get("state") is not None and runtime.get("state") != "ready":
            return False
        if runtime.get("reachable") is False:
            return False
    return True


def _verify_live_orca_route(
    executable: str,
    route: dict,
    *,
    cwd: Path,
    env: dict[str, str],
    runner=subprocess.run,
    allow_unprobed_agents: bool = False,
) -> dict:
    """Verify agent is installed and model/effort is supported by the live Orca host."""
    installed_proc = _run_cmd([executable, "agent", "installed", "--json"], cwd=cwd, env=env, runner=runner)
    installed_doc = _parse_json_stdout(installed_proc, "orca agent installed")
    if installed_doc.get("ok") is not True:
        raise PreLaunchBlockedError("Orca failed to report installed agents")
    installed_ids = {
        item.get("id")
        for item in ((installed_doc.get("result") or {}).get("agents") or [])
        if isinstance(item, dict)
    }
    if route["agent"] not in installed_ids:
        raise PreLaunchBlockedError(f"agent not installed in Orca: {route['agent']}")

    models_proc = _run_cmd(
        [executable, "agent", "models", "--agent", route["agent"], "--json"],
        cwd=cwd,
        env=env,
        runner=runner,
    )
    models_doc = _parse_json_stdout(models_proc, "orca agent models")
    if models_doc.get("ok") is True:
        models = (models_doc.get("result") or {}).get("models") or []
        by_id = {m.get("id"): m for m in models if isinstance(m, dict) and isinstance(m.get("id"), str)}
        if route["model"] not in by_id:
            raise PreLaunchBlockedError(f"model unavailable in Orca: {route['model']}")
        efforts = [
            e.get("value")
            for e in (by_id[route["model"]].get("efforts") or [])
            if isinstance(e, dict) and isinstance(e.get("value"), str)
        ]
        if efforts and route["effort"] not in efforts:
            raise PreLaunchBlockedError(f"effort unavailable for model: {route['effort']}")
        return {"verified": True, "origin": (models_doc.get("result") or {}).get("origin")}

    err_code = (models_doc.get("error") or {}).get("code")
    if err_code == "capability_unsupported" and allow_unprobed_agents:
        return {"verified": False, "reason": "capability_unsupported_allowed"}
    raise PreLaunchBlockedError(f"Orca model discovery failed for agent {route['agent']}")


def _extract_id(doc: dict, keys: tuple[str, ...], pattern: re.Pattern) -> str | None:
    """Recursively search dict for the first matching ID under any of `keys`."""
    queue = [doc]
    seen: set[int] = set()
    while queue:
        cur = queue.pop(0)
        if not isinstance(cur, dict) or id(cur) in seen:
            continue
        seen.add(id(cur))
        for k in keys:
            val = cur.get(k)
            if isinstance(val, str) and pattern.fullmatch(val):
                return val
        for val in cur.values():
            if isinstance(val, dict):
                queue.append(val)
    return None


def _extract_effective_preferences(doc: dict) -> dict | None:
    result = doc.get("result") if isinstance(doc, dict) else None
    if not isinstance(result, dict):
        return None
    if any(k in result for k in ("agent", "model", "effort")):
        return {k: result[k] for k in ("agent", "model", "effort") if k in result}
    worker_obj = result.get("worker")
    if isinstance(worker_obj, dict):
        start_opts = worker_obj.get("startOptions")
        if isinstance(start_opts, dict):
            launch = start_opts.get("launch")
            if isinstance(launch, dict) and isinstance(launch.get("effective"), dict):
                eff = launch["effective"]
                return {k: eff[k] for k in ("agent", "model", "effort") if k in eff}
    for key in ("effectivePreferences", "launch", "dispatch"):
        val = result.get(key)
        if isinstance(val, dict):
            if "agent" in val or "model" in val or "effort" in val:
                return {k: val[k] for k in ("agent", "model", "effort") if k in val}
            nested = val.get("effectivePreferences") or val.get("preferences")
            if isinstance(nested, dict):
                return nested
    return None


def dispatch(
    envelope: dict,
    policy: dict,
    key: bytes,
    state_dir: str | Path,
    execute: bool = False,
    runner=subprocess.run,
    now: int | None = None,
    claim_id: str | None = None,
) -> dict:
    """Verify, optionally reserve, create Orca Run/Task if needed, and launch a supervised worker."""
    p, approval = verify(envelope, policy, key, now)
    executable = policy.get("orca_executable")
    if not isinstance(executable, str) or not Path(executable).is_absolute():
        raise PreLaunchBlockedError("Orca executable must be locally pinned")
    route = p["route"]

    if not execute:
        return {
            "state": "planned",
            "job_id": p["job_id"],
            "mode": approval["mode"],
            "task_id": approval["task_id"],
            "route": route,
            "worktree_mode": approval["worktree_mode"],
            "setup_policy": approval["setup_policy"],
        }

    try:
        cwd = Path(approval["checkout"]).resolve(strict=True)
    except OSError as exc:
        raise PreLaunchBlockedError("approved checkout does not exist") from exc

    env = _sanitized_env()

    def checked_git(args: list[str]) -> str:
        proc = _run_cmd(args, cwd=cwd, env=env, runner=runner, timeout=30)
        if getattr(proc, "returncode", 0) != 0:
            raise PreLaunchBlockedError(f"git command failed: {args[1]}")
        return getattr(proc, "stdout", "")

    remote = checked_git(["git", "remote", "get-url", "origin"]).strip()
    allowed_remotes = (
        f"https://github.com/{p['repository']}.git",
        f"https://github.com/{p['repository']}",
        f"git@github.com:{p['repository']}.git",
    )
    if remote not in allowed_remotes:
        raise PreLaunchBlockedError("checkout repository mismatch")

    actual = checked_git(["git", "ls-remote", "--exit-code", "origin", f"refs/heads/{approval['base_branch']}"]).split()
    if len(actual) != 2 or actual[0] != p["base_sha"]:
        raise PreLaunchBlockedError("stale remote base")

    if checked_git(["git", "rev-parse", "HEAD"]).strip() != p["base_sha"] or checked_git(["git", "status", "--porcelain"]).strip():
        raise PreLaunchBlockedError("checkout must be clean at approved base")

    status_proc = _run_cmd([executable, "status", "--json"], cwd=cwd, env=env, runner=runner, timeout=30)
    try:
        status_doc = _parse_json_stdout(status_proc, "orca status")
    except ValueError as exc:
        raise PreLaunchBlockedError("Orca status unreadable") from exc
    if not _is_orca_ready(status_doc):
        raise PreLaunchBlockedError("Orca unavailable")

    model_check = {"verified": False, "reason": "skipped_by_policy"}
    if approval["verify_live_models"]:
        model_check = _verify_live_orca_route(
            executable,
            route,
            cwd=cwd,
            env=env,
            runner=runner,
            allow_unprobed_agents=approval["allow_unprobed_agents"],
        )

    # Atomic reservation BEFORE creating any Orca Run/Task or starting a worker.
    # Once reserved, any error/timeout is ambiguous and must be reconciled manually.
    state_root = Path(state_dir)
    state_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    record_file = _record_path(state_root, p["job_id"])
    now_ts = int(time.time()) if now is None else now
    reservation = {
        "state": "reserved",
        "job_id": p["job_id"],
        "claim_id": claim_id,
        "signature": envelope["signature"],
        "repository": p["repository"],
        "issue": p["issue"],
        "base_sha": p["base_sha"],
        "task_class": p["task_class"],
        "target": p["target"],
        "route": route,
        "checkout": str(cwd),
        "reserved_at": now_ts,
        "run_id": approval["run_id"],
        "task_id": approval["task_id"],
        "dispatch_id": None,
        "model_check": model_check,
        "verification_status": "pending_git_fleet_verify_pr",
    }
    try:
        with record_file.open("x", encoding="utf-8") as handle:
            os.chmod(record_file, 0o600)
            json.dump(reservation, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError as exc:
        raise PreLaunchBlockedError("duplicate job reservation blocked") from exc

    run_id = approval["run_id"]
    task_id = approval["task_id"]
    coordinator_from = approval["coordinator_from"]

    try:
        if task_id is None:
            if run_id is None:
                run_argv = [
                    executable,
                    "orchestration",
                    "run-create",
                    "--objective",
                    f"git-fleet {p['task_class']} {p['repository']}#{p['issue']} ({p['job_id']})",
                    "--json",
                    "--full",
                ]
                if coordinator_from:
                    run_argv.extend(["--from", coordinator_from])
                run_proc = _run_cmd(run_argv, cwd=cwd, env=env, runner=runner, timeout=30)
                run_doc = _parse_json_stdout(run_proc, "orca run-create")
                if run_doc.get("ok") is not True:
                    raise AmbiguousLaunchError("Orca run-create failed; reconcile reservation", details={"orca": run_doc})
                run_id = _extract_id(run_doc, ("runId", "run_id", "id"), RUN_ID_RE)
                if not run_id:
                    raise AmbiguousLaunchError("Orca run-create did not return a run_id", details={"orca": run_doc})
                reservation["run_id"] = run_id
                _atomic_write_json(record_file, reservation)

            task_argv = [
                executable,
                "orchestration",
                "task-create",
                "--run",
                run_id,
                "--task-title",
                approval["task_title"],
                "--spec-file",
                "-",
                "--json",
                "--full",
            ]
            if coordinator_from:
                task_argv.extend(["--from", coordinator_from])
            task_proc = _run_cmd(
                task_argv,
                cwd=cwd,
                env=env,
                runner=runner,
                timeout=30,
                input_text=approval["spec"],
            )
            task_doc = _parse_json_stdout(task_proc, "orca task-create")
            if task_doc.get("ok") is not True:
                raise AmbiguousLaunchError("Orca task-create failed; reconcile reservation", details={"orca": task_doc})
            task_id = _extract_id(task_doc, ("taskId", "task_id", "id"), TASK_ID_RE)
            if not task_id:
                raise AmbiguousLaunchError("Orca task-create did not return a task_id", details={"orca": task_doc})
            reservation["task_id"] = task_id
            _atomic_write_json(record_file, reservation)

        worker_argv = [
            executable,
            "orchestration",
            "worker-start",
            "--task",
            task_id,
            "--worktree",
            approval["worktree_mode"],
            "--agent",
            route["agent"],
            "--model",
            route["model"],
            "--effort",
            route["effort"],
        ]
        if run_id:
            worker_argv.extend(["--run", run_id])
        if coordinator_from:
            worker_argv.extend(["--from", coordinator_from])
        if approval["worktree_mode"] in ("new-child", "new-top-level"):
            worker_argv.extend(["--setup", approval["setup_policy"]])
            if approval["orca_repo"]:
                worker_argv.extend(["--repo", approval["orca_repo"]])
            if approval["use_base_branch_flag"]:
                worker_argv.extend(["--base-branch", approval["base_branch"]])
        if approval["keep_open"]:
            worker_argv.append("--keep-open")
        worker_argv.append("--json")

        worker_proc = _run_cmd(worker_argv, cwd=cwd, env=env, runner=runner, timeout=60)
        worker_doc = _parse_json_stdout(worker_proc, "orca worker-start")
        dispatch_id = _extract_id(worker_doc, ("dispatchId", "dispatch_id", "id"), DISPATCH_ID_RE)
        detected_run_id = run_id or _extract_id(worker_doc, ("runId", "run_id"), RUN_ID_RE)
        detected_task_id = task_id or _extract_id(worker_doc, ("taskId", "task_id"), TASK_ID_RE)

        if worker_doc.get("ok") is not True or not dispatch_id:
            reservation["state"] = "ambiguous"
            reservation["dispatch_id"] = dispatch_id
            reservation["run_id"] = detected_run_id
            reservation["task_id"] = detected_task_id
            reservation["orca_receipt"] = worker_doc
            _atomic_write_json(record_file, reservation)
            raise AmbiguousLaunchError(
                "unconfirmed launch; reconcile reservation",
                dispatch_id=dispatch_id,
                details={"orca": worker_doc},
            )

        reservation.update(
            {
                "state": "launch_reported",
                "launched_at": int(time.time()) if now is None else now,
                "run_id": detected_run_id,
                "task_id": detected_task_id,
                "dispatch_id": dispatch_id,
                "effective_preferences": _extract_effective_preferences(worker_doc),
                "orca_receipt": worker_doc,
            }
        )
        _atomic_write_json(record_file, reservation)
        return {
            "state": "launch_reported",
            "job_id": p["job_id"],
            "run_id": detected_run_id,
            "task_id": detected_task_id,
            "dispatch_id": dispatch_id,
            "route": route,
            "effective_preferences": reservation["effective_preferences"],
            "verification_status": "pending_git_fleet_verify_pr",
        }
    except AmbiguousLaunchError:
        raise
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
        reservation["state"] = "ambiguous"
        reservation["error"] = type(exc).__name__
        _atomic_write_json(record_file, reservation)
        raise AmbiguousLaunchError(
            "launch interrupted after reservation; reconcile before retrying",
            dispatch_id=reservation.get("dispatch_id"),
        ) from exc


def _validate_broker_url(base_url: str, path: str, *, allow_insecure_localhost: bool = False) -> str:
    parsed = urllib.parse.urlsplit(base_url)
    if parsed.scheme == "https":
        pass
    elif (
        allow_insecure_localhost
        and parsed.scheme == "http"
        and parsed.hostname in ("127.0.0.1", "localhost")
    ):
        pass
    else:
        raise ValueError("broker URL must use https://")
    if not parsed.netloc or parsed.query or parsed.fragment:
        raise ValueError("invalid broker URL")
    base_path = parsed.path.rstrip("/")
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, f"{base_path}{path}", "", ""))


def _broker_post(
    broker_url: str,
    path: str,
    token: str,
    payload: dict,
    *,
    timeout: float = 15.0,
    allow_insecure_localhost: bool = False,
    opener=None,
) -> dict:
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
        raise ValueError("invalid broker target token")
    if not (0 < timeout <= 60):
        raise ValueError("invalid timeout")
    url = _validate_broker_url(broker_url, path, allow_insecure_localhost=allow_insecure_localhost)
    req = urllib.request.Request(
        url,
        data=canonical(payload),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "git-fleet-orca/1.0",
        },
    )
    http_opener = opener or urllib.request.build_opener(_NoRedirectHandler())
    try:
        with http_opener.open(req, timeout=timeout) as resp:
            raw = resp.read(65536).decode("utf-8")
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise BrokerError("unexpected broker response shape", status=resp.status)
            return parsed
    except urllib.error.HTTPError as exc:
        body = None
        try:
            body = json.loads(exc.read(16384).decode("utf-8"))
        except Exception:
            body = None
        raise BrokerError(f"broker request failed (HTTP {exc.code})", status=exc.code, body=body) from exc
    except urllib.error.URLError as exc:
        raise BrokerError(f"broker transport error: {exc.reason}") from exc


def poll_once(
    broker_url: str,
    target_token: str,
    policy: dict,
    key: bytes,
    state_dir: str | Path,
    *,
    execute: bool = False,
    runner=subprocess.run,
    opener=None,
    timeout: float = 15.0,
    allow_insecure_localhost: bool = False,
    now: int | None = None,
) -> dict:
    """Claim at most one job from the broker, verify/dispatch it locally, and report status."""
    claimed = _broker_post(
        broker_url,
        "/v1/claim",
        target_token,
        {},
        timeout=timeout,
        allow_insecure_localhost=allow_insecure_localhost,
        opener=opener,
    )
    if not claimed.get("envelope"):
        return {"state": "idle"}

    envelope = claimed["envelope"]
    claim_id = claimed.get("claim_id")
    job_id = (envelope.get("payload") or {}).get("job_id")
    if not isinstance(job_id, str) or not SAFE.fullmatch(job_id) or not isinstance(claim_id, str):
        raise BrokerError("broker returned malformed claim")

    # Persist claim receipt durably before verifying or launching.
    claims_dir = Path(state_dir) / "claims"
    claims_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    claim_file = claims_dir / (hashlib.sha256(job_id.encode()).hexdigest() + ".json")
    _atomic_write_json(
        claim_file,
        {
            "job_id": job_id,
            "claim_id": claim_id,
            "claimed_at": int(time.time()) if now is None else now,
            "envelope": envelope,
        },
    )

    try:
        result = dispatch(
            envelope,
            policy,
            key,
            state_dir,
            execute=execute,
            runner=runner,
            now=now,
            claim_id=claim_id,
        )
    except PreLaunchBlockedError as exc:
        record_file = _record_path(state_dir, job_id)
        if not record_file.exists():
            _atomic_write_json(
                record_file,
                {
                    "state": "blocked",
                    "job_id": job_id,
                    "claim_id": claim_id,
                    "blocked_at": int(time.time()) if now is None else now,
                    "reason": str(exc),
                },
            )
        report_res = _broker_post(
            broker_url,
            "/v1/report",
            target_token,
            {"job_id": job_id, "claim_id": claim_id, "state": "blocked", "dispatch_id": None},
            timeout=timeout,
            allow_insecure_localhost=allow_insecure_localhost,
            opener=opener,
        )
        return {"state": "blocked", "job_id": job_id, "claim_id": claim_id, "broker": report_res}
    except AmbiguousLaunchError as exc:
        report_payload = {
            "job_id": job_id,
            "claim_id": claim_id,
            "state": "ambiguous",
            "dispatch_id": exc.dispatch_id,
        }
        report_res = _broker_post(
            broker_url,
            "/v1/report",
            target_token,
            report_payload,
            timeout=timeout,
            allow_insecure_localhost=allow_insecure_localhost,
            opener=opener,
        )
        return {
            "state": "ambiguous",
            "job_id": job_id,
            "claim_id": claim_id,
            "dispatch_id": exc.dispatch_id,
            "broker": report_res,
        }

    if not execute:
        return {**result, "claim_id": claim_id}

    report_payload = {
        "job_id": job_id,
        "claim_id": claim_id,
        "state": "launch_reported",
        "dispatch_id": result["dispatch_id"],
    }
    if result.get("run_id"):
        report_payload["run_id"] = result["run_id"]
    if result.get("task_id"):
        report_payload["task_id"] = result["task_id"]

    report_res = _broker_post(
        broker_url,
        "/v1/report",
        target_token,
        report_payload,
        timeout=timeout,
        allow_insecure_localhost=allow_insecure_localhost,
        opener=opener,
    )
    return {**result, "claim_id": claim_id, "broker": report_res}


def _parse_msg_payload(raw_payload) -> dict:
    if isinstance(raw_payload, dict):
        return raw_payload
    if isinstance(raw_payload, str) and raw_payload.strip().startswith("{"):
        try:
            parsed = json.loads(raw_payload)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            return {}
    return {}


def _classify_worker_state(dispatch_id: str, worker_show_doc: dict | None, inbox_doc: dict | None) -> tuple[str, str]:
    """Classify worker lifecycle from Orca inbox events and worker-show observation."""
    messages = []
    if isinstance(inbox_doc, dict) and inbox_doc.get("ok") is True:
        messages = (inbox_doc.get("result") or {}).get("messages") or []

    # First check authoritative inbox messages matching this dispatch.
    matching = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        from_h = msg.get("from_handle") or msg.get("from") or ""
        payload = _parse_msg_payload(msg.get("payload"))
        if (
            from_h == f"dispatch:{dispatch_id}"
            or from_h == dispatch_id
            or payload.get("dispatchId") == dispatch_id
            or payload.get("dispatch_id") == dispatch_id
        ):
            matching.append((msg, payload))

    for msg, payload in reversed(matching):
        mtype = msg.get("type")
        if mtype == "worker_done":
            outcome = str(payload.get("outcome") or payload.get("status") or "").lower()
            if outcome in ("succeeded", "success", "completed", "done", "ok"):
                return "completed", "succeeded"
            if outcome in ("failed", "failure", "error"):
                return "failed", "failed"
            if payload.get("failed") is True or payload.get("ok") is False:
                return "failed", "failed"
            return "completed", "succeeded"
        if mtype == "escalation":
            stop_reason = str(payload.get("stopReason") or payload.get("stop_reason") or "").lower()
            if stop_reason == "exited":
                return "failed", "exited"
            if stop_reason == "lost":
                return "ambiguous", "lost"

    if isinstance(worker_show_doc, dict) and worker_show_doc.get("ok") is True:
        res = worker_show_doc.get("result") or {}
        obs = res.get("observation") if isinstance(res.get("observation"), dict) else {}
        if obs.get("agentWait") is not None:
            return "waiting", "waiting"
        proj = res.get("projection") if isinstance(res.get("projection"), dict) else {}
        proj_stage = proj.get("stage") if isinstance(proj.get("stage"), dict) else {}
        proj_liveness = proj.get("liveness") if isinstance(proj.get("liveness"), dict) else {}
        liveness = str(obs.get("liveness") or proj_liveness.get("verdict") or "").lower()
        stop_reason = str(obs.get("stopReason") or res.get("stopReason") or "").lower()
        task_obj = res.get("task") if isinstance(res.get("task"), dict) else {}
        disp_obj = res.get("dispatch") if isinstance(res.get("dispatch"), dict) else {}
        worker_obj = res.get("worker") if isinstance(res.get("worker"), dict) else {}
        statuses = {
            str(res.get("status") or "").lower(),
            str(task_obj.get("status") or "").lower(),
            str(disp_obj.get("status") or "").lower(),
            str(worker_obj.get("state") or "").lower(),
            str(proj_stage.get("dispatch") or "").lower(),
            str(proj_stage.get("worker") or "").lower(),
        }
        outcome_val = str(
            proj.get("outcome")
            or res.get("outcome")
            or task_obj.get("outcome")
            or disp_obj.get("outcome")
            or ""
        ).lower()
        if "completed" in statuses or "done" in statuses or "succeeded" in statuses or outcome_val == "succeeded":
            if "failed" in statuses or outcome_val == "failed":
                return "failed", "failed"
            return "completed", "succeeded"
        if "failed" in statuses or stop_reason == "exited" or outcome_val == "failed":
            return "failed", "exited" if stop_reason == "exited" else "failed"
        if stop_reason == "lost" or liveness == "unverifiable":
            return "ambiguous", "lost" if stop_reason == "lost" else "unverifiable"

    return "running", "running"


def _completion_receipt_sha256(record: dict, state: str, outcome: str) -> str:
    summary = {
        "job_id": record["job_id"],
        "repository": record.get("repository"),
        "issue": record.get("issue"),
        "base_sha": record.get("base_sha"),
        "task_class": record.get("task_class"),
        "run_id": record.get("run_id"),
        "task_id": record.get("task_id"),
        "dispatch_id": record.get("dispatch_id"),
        "state": state,
        "outcome": outcome,
        "verification_status": "pending_git_fleet_verify_pr",
    }
    return hashlib.sha256(canonical(summary)).hexdigest()


def monitor_job(
    job_id: str,
    policy: dict,
    state_dir: str | Path,
    *,
    broker_url: str | None = None,
    target_token: str | None = None,
    runner=subprocess.run,
    opener=None,
    timeout: float = 15.0,
    allow_insecure_localhost: bool = False,
    now: int | None = None,
) -> dict:
    """Inspect a locally recorded Orca dispatch, persist terminal completion receipt, and report to broker."""
    record_file = _record_path(state_dir, job_id)
    if not record_file.exists():
        raise DispatchError(f"no local dispatch record for job: {job_id}")
    record = json.loads(record_file.read_text(encoding="utf-8"))
    current_state = record.get("state")
    if current_state in ("completed", "failed", "blocked"):
        return {
            "job_id": job_id,
            "state": current_state,
            "outcome": record.get("completion_outcome"),
            "dispatch_id": record.get("dispatch_id"),
            "receipt_sha256": record.get("receipt_sha256"),
            "verification_status": record.get("verification_status", "pending_git_fleet_verify_pr"),
        }
    if current_state != "launch_reported" or not record.get("dispatch_id"):
        return {
            "job_id": job_id,
            "state": current_state or "unknown",
            "dispatch_id": record.get("dispatch_id"),
        }

    executable = policy.get("orca_executable")
    if not isinstance(executable, str) or not Path(executable).is_absolute():
        raise DispatchError("Orca executable must be locally pinned")
    cwd = Path(record.get("checkout") or ".").resolve()
    env = _sanitized_env()
    dispatch_id = record["dispatch_id"]
    run_id = record.get("run_id")

    show_proc = _run_cmd(
        [executable, "orchestration", "worker-show", "--dispatch", dispatch_id, "--json", "--full"],
        cwd=cwd,
        env=env,
        runner=runner,
        timeout=30,
    )
    show_doc = None
    try:
        show_doc = _parse_json_stdout(show_proc, "orca worker-show")
    except ValueError:
        show_doc = None

    inbox_doc = None
    if run_id:
        inbox_proc = _run_cmd(
            [executable, "orchestration", "inbox", "--terminal", f"run:{run_id}", "--limit", "50", "--full", "--json"],
            cwd=cwd,
            env=env,
            runner=runner,
            timeout=30,
        )
        try:
            inbox_doc = _parse_json_stdout(inbox_proc, "orca inbox")
        except ValueError:
            inbox_doc = None

    new_state, outcome = _classify_worker_state(dispatch_id, show_doc, inbox_doc)
    if new_state in ("running", "waiting"):
        return {
            "job_id": job_id,
            "state": new_state,
            "outcome": outcome,
            "dispatch_id": dispatch_id,
            "run_id": run_id,
            "task_id": record.get("task_id"),
        }

    # Terminal state reached: capture bounded worker output and write sanitized local receipt.
    output_doc = None
    read_proc = _run_cmd(
        [executable, "orchestration", "worker-read", "--dispatch", dispatch_id, "--source", "auto", "--limit", "50", "--json"],
        cwd=cwd,
        env=env,
        runner=runner,
        timeout=30,
    )
    try:
        output_doc = _parse_json_stdout(read_proc, "orca worker-read")
    except ValueError:
        output_doc = None

    receipt_sha = _completion_receipt_sha256(record, new_state, outcome)
    now_ts = int(time.time()) if now is None else now
    record.update(
        {
            "state": new_state,
            "completed_at": now_ts,
            "completion_outcome": outcome,
            "receipt_sha256": receipt_sha,
            "worker_show": show_doc,
            "worker_read": output_doc,
            "verification_status": "pending_git_fleet_verify_pr",
        }
    )
    _atomic_write_json(record_file, record)

    broker_res = None
    if broker_url and target_token and record.get("claim_id"):
        broker_res = _broker_post(
            broker_url,
            "/v1/complete",
            target_token,
            {
                "job_id": job_id,
                "claim_id": record["claim_id"],
                "dispatch_id": dispatch_id,
                "state": new_state,
                "outcome": outcome,
                "receipt_sha256": receipt_sha,
            },
            timeout=timeout,
            allow_insecure_localhost=allow_insecure_localhost,
            opener=opener,
        )

    return {
        "job_id": job_id,
        "state": new_state,
        "outcome": outcome,
        "run_id": run_id,
        "task_id": record.get("task_id"),
        "dispatch_id": dispatch_id,
        "receipt_sha256": receipt_sha,
        "verification_status": "pending_git_fleet_verify_pr",
        "broker": broker_res,
    }


def list_tracked_jobs(state_dir: str | Path) -> list[dict]:
    root = Path(state_dir)
    if not root.exists():
        return []
    rows = []
    for path in sorted(root.glob("*.json")):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(doc, dict) and isinstance(doc.get("job_id"), str):
            rows.append(
                {
                    "job_id": doc["job_id"],
                    "state": doc.get("state"),
                    "repository": doc.get("repository"),
                    "issue": doc.get("issue"),
                    "task_class": doc.get("task_class"),
                    "run_id": doc.get("run_id"),
                    "task_id": doc.get("task_id"),
                    "dispatch_id": doc.get("dispatch_id"),
                    "completion_outcome": doc.get("completion_outcome"),
                    "receipt_sha256": doc.get("receipt_sha256"),
                    "verification_status": doc.get("verification_status"),
                }
            )
    return rows


def monitor_all(
    policy: dict,
    state_dir: str | Path,
    *,
    job_id: str | None = None,
    broker_url: str | None = None,
    target_token: str | None = None,
    wait: bool = False,
    timeout_s: float = 180.0,
    interval_s: float = 5.0,
    runner=subprocess.run,
    opener=None,
    http_timeout: float = 15.0,
    allow_insecure_localhost: bool = False,
) -> list[dict]:
    deadline = time.monotonic() + max(timeout_s, 0.0)
    while True:
        target_ids = [job_id] if job_id else [
            row["job_id"] for row in list_tracked_jobs(state_dir) if row.get("state") == "launch_reported"
        ]
        results = [
            monitor_job(
                jid,
                policy,
                state_dir,
                broker_url=broker_url,
                target_token=target_token,
                runner=runner,
                opener=opener,
                timeout=http_timeout,
                allow_insecure_localhost=allow_insecure_localhost,
            )
            for jid in target_ids
        ]
        pending = [r for r in results if r.get("state") in ("running", "waiting")]
        if not wait or not pending or time.monotonic() >= deadline:
            return results
        time.sleep(min(max(interval_s, 0.2), max(deadline - time.monotonic(), 0.1)))


def _run_legacy_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job", required=True)
    parser.add_argument("--policy", required=True)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args(argv)
    try:
        key = bytes.fromhex(os.environ.get("ORCA_JOB_KEY_HEX", ""))
        result = dispatch(
            json.loads(Path(args.job).read_text(encoding="utf-8")),
            json.loads(Path(args.policy).read_text(encoding="utf-8")),
            key,
            args.state_dir,
            args.execute,
        )
        print(json.dumps(result, sort_keys=True))
        return 0
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
        # Never echo provider output, private task specs, paths, or secrets.
        parser.exit(2, "Orca dispatch blocked; inspect trusted local state and reconcile before retrying.\n")


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0].startswith("--") and argv[0] not in ("-h", "--help"):
        return _run_legacy_cli(argv)

    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    for name in ("plan", "execute"):
        p = sub.add_parser(name, help=f"{name.title()} a local signed job envelope")
        p.add_argument("--job", required=True)
        p.add_argument("--policy", required=True)
        p.add_argument("--state-dir", required=True)

    p_poll = sub.add_parser("poll", help="Poll authenticated broker for queued jobs")
    p_poll.add_argument("--broker-url", required=True)
    p_poll.add_argument("--policy", required=True)
    p_poll.add_argument("--state-dir", required=True)
    p_poll.add_argument("--execute", action="store_true")
    p_poll.add_argument("--once", action="store_true")
    p_poll.add_argument("--interval", type=float, default=15.0)
    p_poll.add_argument("--max-iterations", type=int, default=1)
    p_poll.add_argument("--timeout", type=float, default=15.0)
    p_poll.add_argument("--allow-insecure-localhost", action="store_true")

    p_mon = sub.add_parser("monitor", help="Monitor launched Orca workers and report completion")
    p_mon.add_argument("--policy", required=True)
    p_mon.add_argument("--state-dir", required=True)
    p_mon.add_argument("--job-id")
    p_mon.add_argument("--broker-url")
    p_mon.add_argument("--wait", action="store_true")
    p_mon.add_argument("--timeout-s", type=float, default=180.0)
    p_mon.add_argument("--interval", type=float, default=5.0)
    p_mon.add_argument("--http-timeout", type=float, default=15.0)
    p_mon.add_argument("--allow-insecure-localhost", action="store_true")

    p_status = sub.add_parser("status", help="List locally recorded Orca dispatches")
    p_status.add_argument("--state-dir", required=True)

    args = parser.parse_args(argv)
    try:
        if args.command in ("plan", "execute"):
            key = bytes.fromhex(os.environ.get("ORCA_JOB_KEY_HEX", ""))
            result = dispatch(
                json.loads(Path(args.job).read_text(encoding="utf-8")),
                json.loads(Path(args.policy).read_text(encoding="utf-8")),
                key,
                args.state_dir,
                execute=(args.command == "execute"),
            )
            print(json.dumps(result, sort_keys=True))
            return 0
        if args.command == "poll":
            key = bytes.fromhex(os.environ.get("ORCA_JOB_KEY_HEX", ""))
            token = os.environ.get("BROKER_TARGET_TOKEN", "")
            policy = json.loads(Path(args.policy).read_text(encoding="utf-8"))
            iterations = 1 if args.once else max(args.max_iterations, 1)
            results = []
            for idx in range(iterations):
                res = poll_once(
                    args.broker_url,
                    token,
                    policy,
                    key,
                    args.state_dir,
                    execute=args.execute,
                    timeout=args.timeout,
                    allow_insecure_localhost=args.allow_insecure_localhost,
                )
                results.append(res)
                if idx + 1 < iterations:
                    time.sleep(max(args.interval, 0.2))
            print(json.dumps(results[0] if args.once else results, sort_keys=True))
            return 0
        if args.command == "monitor":
            policy = json.loads(Path(args.policy).read_text(encoding="utf-8"))
            token = os.environ.get("BROKER_TARGET_TOKEN") if args.broker_url else None
            results = monitor_all(
                policy,
                args.state_dir,
                job_id=args.job_id,
                broker_url=args.broker_url,
                target_token=token,
                wait=args.wait,
                timeout_s=args.timeout_s,
                interval_s=args.interval,
                http_timeout=args.http_timeout,
                allow_insecure_localhost=args.allow_insecure_localhost,
            )
            print(json.dumps(results, sort_keys=True))
            return 0
        if args.command == "status":
            print(json.dumps(list_tracked_jobs(args.state_dir), sort_keys=True))
            return 0
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError, BrokerError):
        parser.exit(2, "Orca dispatch blocked; inspect trusted local state and reconcile before retrying.\n")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
