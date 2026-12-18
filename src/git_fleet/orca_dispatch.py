"""One-shot Orca dispatch for a preapproved local task. Never a merge or QA receipt."""
import argparse
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import subprocess
import time

FIELDS = {"version", "repository", "issue", "base_sha", "task_class", "target", "expires_at", "job_id", "route"}
SAFE = re.compile(r"^[A-Za-z0-9_.:/-]{1,160}$")

def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()

def verify(envelope, policy, key, now=None):
    now = int(time.time()) if now is None else now
    if not isinstance(key, bytes) or len(key) < 32 or set(envelope) != {"payload", "signature"}:
        raise ValueError("invalid envelope or key")
    p = envelope["payload"]
    expected = hmac.new(key, b"orca-job/v1\n" + canonical(p), hashlib.sha256).hexdigest()
    if not isinstance(envelope["signature"], str) or not hmac.compare_digest(expected, envelope["signature"]):
        raise ValueError("signature mismatch")
    if set(p) != FIELDS or p["version"] != 1 or p["target"] != policy["target"]:
        raise ValueError("scope mismatch")
    if type(p["expires_at"]) is not int or not now < p["expires_at"] <= now + 86400:
        raise ValueError("expired or invalid job")
    if p["task_class"] not in ("audit", "implementation", "security", "device"):
        raise ValueError("unsupported task class")
    if not re.fullmatch(r"[0-9a-f]{40}", p["base_sha"]) or type(p["issue"]) is not int or p["issue"] < 1:
        raise ValueError("invalid revision")
    if not isinstance(p["job_id"], str) or not SAFE.fullmatch(p["job_id"]):
        raise ValueError("invalid job identity")
    approved = policy["jobs"].get(p["job_id"])
    if not approved or any(p[k] != approved[k] for k in ("repository", "issue", "base_sha", "task_class", "route")):
        raise ValueError("job not locally approved")
    route = p["route"]
    if set(route) != {"id", "agent", "model", "effort"} or not all(isinstance(v,str) and SAFE.fullmatch(v) for v in route.values()):
        raise ValueError("invalid route")
    if not re.fullmatch(r"task_[A-Za-z0-9_-]+", approved["task_id"]):
        raise ValueError("invalid local Orca task")
    return p, approved

def dispatch(envelope, policy, key, state_dir, execute=False, runner=subprocess.run, now=None):
    p, approved = verify(envelope, policy, key, now)
    executable = policy["orca_executable"]
    if not Path(executable).is_absolute():
        raise ValueError("Orca executable must be locally pinned")
    route = p["route"]
    argv = [executable, "orchestration", "worker-start", "--task", approved["task_id"],
            "--worktree", "new-child", "--agent", route["agent"], "--model", route["model"],
            "--effort", route["effort"], "--full", "--json"]
    if not execute:
        return {"state": "planned", "job_id": p["job_id"], "route": route}
    cwd = Path(approved["checkout"]).resolve(strict=True)
    env = {k: v for k,v in os.environ.items() if k in ("PATH", "HOME", "USER", "TMPDIR", "LANG", "XDG_CONFIG_HOME", "XDG_STATE_HOME")}
    def checked(args):
        return runner(args, cwd=cwd, env=env, capture_output=True, text=True, timeout=30, check=True).stdout
    remote = checked(["git", "remote", "get-url", "origin"]).strip()
    if remote not in (f"https://github.com/{p['repository']}.git", f"https://github.com/{p['repository']}", f"git@github.com:{p['repository']}.git"):
        raise ValueError("checkout repository mismatch")
    actual = checked(["git", "ls-remote", "--exit-code", "origin", "refs/heads/main"]).split()
    if len(actual) != 2 or actual[0] != p["base_sha"]:
        raise ValueError("stale remote base")
    if checked(["git", "rev-parse", "HEAD"]).strip() != p["base_sha"] or checked(["git", "status", "--porcelain"]).strip():
        raise ValueError("checkout must be clean at approved base")
    status = json.loads(checked([executable, "status", "--json"]))
    if status.get("ok") is not True:
        raise ValueError("Orca unavailable")
    # Reserve before invoking the external process; any crash/timeout is ambiguous.
    state = Path(state_dir)
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    record = state / (hashlib.sha256(p["job_id"].encode()).hexdigest() + ".json")
    with record.open("x") as f:
        os.chmod(record, 0o600)
        json.dump({"state": "reserved", "job_id": p["job_id"], "signature": envelope["signature"]}, f)
        f.flush()
        os.fsync(f.fileno())
    result = json.loads(checked(argv))
    if result.get("ok") is not True:
        raise ValueError("unconfirmed launch; reconcile reservation")
    # The raw receipt stays local. A launch is not a completed job.
    receipt = {"state": "launch_reported", "job_id": p["job_id"], "orca_receipt": result}
    temp = record.with_suffix(".tmp")
    with temp.open("x") as f:
        os.chmod(temp, 0o600)
        json.dump(receipt, f)
        f.flush()
        os.fsync(f.fileno())
    temp.replace(record)
    return {"state": "launch_reported", "job_id": p["job_id"]}

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job", required=True)
    parser.add_argument("--policy", required=True)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    try:
        key = bytes.fromhex(os.environ.get("ORCA_JOB_KEY_HEX", ""))
        result = dispatch(json.loads(Path(args.job).read_text()), json.loads(Path(args.policy).read_text()),
                          key, args.state_dir, args.execute)
        print(json.dumps(result))
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
        # Never echo provider output, private task specs, paths, or secrets.
        parser.exit(2, "Orca dispatch blocked; inspect trusted local state and reconcile before retrying.\n")

if __name__ == "__main__":
    main()
