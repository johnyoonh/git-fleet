import hashlib
import hmac
import sys
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "git_fleet"))
from orca_dispatch import canonical, dispatch, verify

class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.key = b"k"*32
        self.p = dict(version=1, repository="example/repo", issue=1, base_sha="a"*40, task_class="audit", target="local", expires_at=1100, job_id="job-1", route=dict(id="one", agent="codex", model="configured", effort="low"))
        self.policy = dict(target="local", orca_executable="/usr/local/bin/orca", jobs={"job-1": dict(self.p, task_id="task_1", checkout="/tmp/repo")})

    def envelope(self):
        return dict(payload=self.p, signature=hmac.new(self.key, b"orca-job/v1\n"+canonical(self.p), hashlib.sha256).hexdigest())

    def test_plan_no_execution(self):
        with tempfile.TemporaryDirectory() as d:
            result = dispatch(self.envelope(), self.policy, self.key, d, runner=lambda *a, **k: self.fail("no execution"), now=1000)
            self.assertEqual(result["state"], "planned")
            self.assertEqual(list(Path(d).iterdir()), [])

    def test_reject_tamper_and_expiry(self):
        e = self.envelope()
        self.p["issue"] = 2
        with self.assertRaises(ValueError):
            verify(e, self.policy, self.key, 1000)
        with self.assertRaises(ValueError):
            verify(self.envelope(), self.policy, self.key, 1200)
        with self.assertRaises(ValueError):
            verify(self.envelope(), self.policy, self.key, 1000)
