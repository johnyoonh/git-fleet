import hashlib
import hmac
import http.server
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "git_fleet"))
from orca_dispatch import (  # noqa: E402
    AmbiguousLaunchError,
    BrokerError,
    PreLaunchBlockedError,
    canonical,
    dispatch,
    list_tracked_jobs,
    monitor_job,
    poll_once,
    verify,
)


class _Proc:
    def __init__(self, stdout="", returncode=0):
        self.stdout = stdout
        self.stderr = ""
        self.returncode = returncode


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.key = b"k" * 32
        self.p = dict(
            version=1,
            repository="example/repo",
            issue=1,
            base_sha="a" * 40,
            task_class="audit",
            target="local",
            expires_at=1100,
            job_id="job-1",
            route=dict(id="one", agent="codex", model="configured", effort="low"),
        )
        self.policy = dict(
            target="local",
            orca_executable="/usr/local/bin/orca",
            jobs={"job-1": dict(self.p, task_id="task_1", checkout="/tmp/repo")},
        )

    def envelope(self, payload=None):
        p = self.p if payload is None else payload
        return dict(
            payload=p,
            signature=hmac.new(self.key, b"orca-job/v1\n" + canonical(p), hashlib.sha256).hexdigest(),
        )

    def _make_fake_runner(self, *, fail_worker_start=False, runtime_state="ready", model_available=True):
        calls = []

        def runner(args, **kwargs):
            calls.append((list(args), kwargs.get("input")))
            if args[:3] == ["git", "remote", "get-url"]:
                return _Proc("git@github.com:example/repo.git\n")
            if args[:3] == ["git", "ls-remote", "--exit-code"]:
                return _Proc(f"{'a' * 40}\trefs/heads/main\n")
            if args[:2] == ["git", "rev-parse"]:
                return _Proc(f"{'a' * 40}\n")
            if args[:2] == ["git", "status"]:
                return _Proc("")
            if args[1:] == ["status", "--json"]:
                return _Proc(
                    json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "runtime": {"state": runtime_state, "reachable": runtime_state == "ready"}
                            },
                        }
                    )
                )
            if args[1:] == ["agent", "installed", "--json"]:
                return _Proc(json.dumps({"ok": True, "result": {"agents": [{"id": "codex"}]}}))
            if args[1:4] == ["agent", "models", "--agent"]:
                models = (
                    [{"id": "configured", "efforts": [{"value": "low"}, {"value": "high"}]}]
                    if model_available
                    else []
                )
                return _Proc(json.dumps({"ok": True, "result": {"agent": "codex", "models": models}}))
            if args[1:3] == ["orchestration", "run-create"]:
                return _Proc(json.dumps({"ok": True, "result": {"run": {"id": "run_auto_1"}}}))
            if args[1:3] == ["orchestration", "task-create"]:
                return _Proc(json.dumps({"ok": True, "result": {"task": {"id": "task_auto_1"}}}))
            if args[1:3] == ["orchestration", "worker-start"]:
                if fail_worker_start:
                    return _Proc(json.dumps({"ok": False, "error": {"code": "timeout"}}), returncode=1)
                return _Proc(
                    json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "dispatchId": "ctx_live_1",
                                "taskId": "task_auto_1",
                                "runId": "run_auto_1",
                                "agent": "codex",
                                "model": "configured",
                                "effort": "low",
                                "state": "ready",
                            },
                        }
                    )
                )
            if args[1:3] == ["orchestration", "worker-show"]:
                return _Proc(
                    json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "dispatch": {"id": "ctx_live_1", "status": "completed"},
                                "worker": {"state": "succeeded"},
                                "projection": {"outcome": "succeeded", "stage": {"worker": "succeeded", "dispatch": "completed"}},
                                "observation": {"status": "live", "exactWorker": True},
                            },
                        }
                    )
                )
            if args[1:3] == ["orchestration", "inbox"]:
                return _Proc(
                    json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "messages": [
                                    {
                                        "type": "worker_done",
                                        "from_handle": "structworker_abc",
                                        "payload": json.dumps({"outcome": "succeeded", "dispatchId": "ctx_live_1"}),
                                    }
                                ]
                            },
                        }
                    )
                )
            if args[1:3] == ["orchestration", "worker-read"]:
                return _Proc(json.dumps({"ok": True, "result": {"rows": ["Audit complete"]}}))
            raise AssertionError(f"unexpected command: {args}")

        return runner, calls

    def test_plan_no_execution(self):
        with tempfile.TemporaryDirectory() as d:
            result = dispatch(
                self.envelope(),
                self.policy,
                self.key,
                d,
                runner=lambda *a, **k: self.fail("no execution"),
                now=1000,
            )
            self.assertEqual(result["state"], "planned")
            self.assertEqual(result["mode"], "preapproved_task")
            self.assertEqual(list(Path(d).iterdir()), [])

    def test_reject_tamper_and_expiry(self):
        e = self.envelope()
        self.p["issue"] = 2
        with self.assertRaises(PreLaunchBlockedError):
            verify(e, self.policy, self.key, 1000)
        with self.assertRaises(PreLaunchBlockedError):
            verify(self.envelope(), self.policy, self.key, 1200)
        with self.assertRaises(PreLaunchBlockedError):
            verify(self.envelope(), self.policy, self.key, 1000)

    def test_auto_task_creation_launch_duplicate_block_and_monitor(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "repo"
            repo_dir.mkdir()
            state_dir = Path(tmp) / "state"
            policy = {
                "target": "local",
                "orca_executable": "/usr/local/bin/orca",
                "repos": {
                    "example/repo": {
                        "checkout": str(repo_dir),
                        "allowed_task_classes": ["audit", "docs"],
                        "allowed_agents": ["codex"],
                        "spec_templates": {
                            "audit": "Read-only audit for {repository}#{issue} at {base_sha} ({job_id})."
                        },
                    }
                },
            }
            runner, calls = self._make_fake_runner()
            launched = dispatch(
                self.envelope(),
                policy,
                self.key,
                state_dir,
                execute=True,
                runner=runner,
                now=1000,
            )
            self.assertEqual(launched["state"], "launch_reported")
            self.assertEqual(launched["run_id"], "run_auto_1")
            self.assertEqual(launched["task_id"], "task_auto_1")
            self.assertEqual(launched["dispatch_id"], "ctx_live_1")
            self.assertEqual(launched["effective_preferences"], {"agent": "codex", "model": "configured", "effort": "low"})
            self.assertEqual(launched["verification_status"], "pending_git_fleet_verify_pr")

            # Verify setup=skip was passed and spec came from trusted local template.
            task_calls = [c for c in calls if c[0][1:3] == ["orchestration", "task-create"]]
            self.assertEqual(len(task_calls), 1)
            self.assertIn("Read-only audit for example/repo#1", task_calls[0][1])
            start_calls = [c for c in calls if c[0][1:3] == ["orchestration", "worker-start"]]
            self.assertEqual(len(start_calls), 1)
            self.assertIn("--setup", start_calls[0][0])
            self.assertIn("skip", start_calls[0][0])

            # Duplicate execution is blocked before touching Orca again.
            with self.assertRaises(PreLaunchBlockedError):
                dispatch(
                    self.envelope(),
                    policy,
                    self.key,
                    state_dir,
                    execute=True,
                    runner=runner,
                    now=1001,
                )

            # Monitor inspects worker-show + inbox + worker-read and records sanitized receipt.
            monitored = monitor_job("job-1", policy, state_dir, runner=runner, now=1020)
            self.assertEqual(monitored["state"], "completed")
            self.assertEqual(monitored["outcome"], "succeeded")
            self.assertEqual(len(monitored["receipt_sha256"]), 64)
            self.assertEqual(monitored["verification_status"], "pending_git_fleet_verify_pr")
            tracked = list_tracked_jobs(state_dir)
            self.assertEqual(len(tracked), 1)
            self.assertEqual(tracked[0]["state"], "completed")

    def test_runtime_not_running_and_unavailable_model_block_before_reservation(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "repo"
            repo_dir.mkdir()
            state_dir = Path(tmp) / "state"
            policy = dict(
                target="local",
                orca_executable="/usr/local/bin/orca",
                jobs={"job-1": dict(self.p, task_id="task_1", checkout=str(repo_dir))},
            )
            runner_down, _ = self._make_fake_runner(runtime_state="not_running")
            with self.assertRaises(PreLaunchBlockedError):
                dispatch(self.envelope(), policy, self.key, state_dir, execute=True, runner=runner_down, now=1000)
            self.assertFalse(state_dir.exists())

            runner_nomodel, _ = self._make_fake_runner(model_available=False)
            with self.assertRaises(PreLaunchBlockedError):
                dispatch(self.envelope(), policy, self.key, state_dir, execute=True, runner=runner_nomodel, now=1000)
            self.assertFalse(state_dir.exists())

    def test_ambiguous_launch_preserves_reservation_and_blocks_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "repo"
            repo_dir.mkdir()
            state_dir = Path(tmp) / "state"
            policy = dict(
                target="local",
                orca_executable="/usr/local/bin/orca",
                jobs={"job-1": dict(self.p, task_id="task_1", checkout=str(repo_dir))},
            )
            runner_fail, _ = self._make_fake_runner(fail_worker_start=True)
            with self.assertRaises(AmbiguousLaunchError):
                dispatch(self.envelope(), policy, self.key, state_dir, execute=True, runner=runner_fail, now=1000)
            tracked = list_tracked_jobs(state_dir)
            self.assertEqual(tracked[0]["state"], "ambiguous")

    def test_poll_once_and_monitor_report_to_broker(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "repo"
            repo_dir.mkdir()
            state_dir = Path(tmp) / "state"
            policy = {
                "target": "local",
                "orca_executable": "/usr/local/bin/orca",
                "repos": {
                    "example/repo": {
                        "checkout": str(repo_dir),
                        "allowed_task_classes": ["audit"],
                        "spec_templates": {"audit": "Audit {repository}#{issue} at {base_sha}."},
                    }
                },
            }
            env_job = self.envelope()
            claim_uuid = "11111111-1111-4111-8111-111111111111"
            token = "t" * 40
            events = []
            queue = [{"envelope": env_job, "claim_id": claim_uuid}]

            class BrokerHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, fmt, *args):
                    return

                def do_POST(self):
                    length = int(self.headers.get("Content-Length", "0"))
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    events.append((self.path, body, self.headers.get("User-Agent")))
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    if self.path == "/v1/claim":
                        item = queue.pop(0) if queue else {"job": None}
                        self.wfile.write(json.dumps(item).encode())
                    elif self.path == "/v1/report":
                        self.wfile.write(json.dumps({"state": body["state"]}).encode())
                    elif self.path == "/v1/complete":
                        self.wfile.write(json.dumps({"state": body["state"], "outcome": body["outcome"]}).encode())

            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), BrokerHandler)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}"
                runner, _ = self._make_fake_runner()
                polled = poll_once(
                    base,
                    token,
                    policy,
                    self.key,
                    state_dir,
                    execute=True,
                    runner=runner,
                    allow_insecure_localhost=True,
                    now=1000,
                )
                self.assertEqual(polled["state"], "launch_reported")
                self.assertEqual(polled["dispatch_id"], "ctx_live_1")

                idle = poll_once(
                    base,
                    token,
                    policy,
                    self.key,
                    state_dir,
                    execute=True,
                    runner=runner,
                    allow_insecure_localhost=True,
                    now=1001,
                )
                self.assertEqual(idle["state"], "idle")

                completed = monitor_job(
                    "job-1",
                    policy,
                    state_dir,
                    broker_url=base,
                    target_token=token,
                    runner=runner,
                    allow_insecure_localhost=True,
                    now=1010,
                )
                self.assertEqual(completed["state"], "completed")
                self.assertEqual(completed["broker"], {"state": "completed", "outcome": "succeeded"})
                self.assertEqual([e[0] for e in events], ["/v1/claim", "/v1/report", "/v1/claim", "/v1/complete"])
                self.assertTrue(all(e[2] == "git-fleet-orca/1.0" for e in events))

                # Non-localhost HTTP must fail closed even with allow_insecure_localhost=True.
                with self.assertRaises(ValueError):
                    poll_once(
                        "http://broker.example",
                        token,
                        policy,
                        self.key,
                        state_dir,
                        allow_insecure_localhost=True,
                    )
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
