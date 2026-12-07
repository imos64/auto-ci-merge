import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from ci_merge_gate.__main__ import Blocked, check_candidate, execute, load_policy

BASE, HEAD, PROPOSED, TREE, SQUASH = (c * 40 for c in "abcde")
REPO = "demo-org/demo-service"

class TestGate(unittest.TestCase):
    def setUp(self):
        self.policy = load_policy({
            "repository": REPO, "target_branch": "integration",
            "required_checks": [{"name": "verify", "app_id": 90210}],
            "allowed_paths": ["src/", "README.md"], "execute_enabled": True,
        })
        self.pr = {"number": 7, "state": "open", "draft": False, "merged": False,
                   "mergeable": True, "merge_commit_sha": PROPOSED, "changed_files": 1,
                   "base": {"ref": "integration", "sha": BASE, "repo": {"full_name": REPO}},
                   "head": {"ref": "improve", "sha": HEAD, "repo": {"full_name": REPO}}}
        self.check = {"name": "verify", "head_sha": PROPOSED, "app": {"id": 90210},
                      "id": 11, "status": "completed", "conclusion": "success"}
        self.files = [{"status": "modified", "filename": "src/service.py"}]
        self.checks = [self.check]
        self.tip = BASE
        self.native = {"required_status_checks": {"strict": True,
                       "checks": [{"context": "verify", "app_id": 90210}]},
                       "enforce_admins": {"enabled": True}}
        self.api = Mock()
        self.api.request.side_effect = self.request

    def request(self, path, *, method="GET", **query):
        if method == "PUT":
            if not getattr(self, "merge_ok", False):
                return {"merged": False}
            self.tip = SQUASH
            self.pr.update(merged=True, merge_commit_sha=SQUASH)
            return {"merged": True, "sha": SQUASH}
        values = {
            "pulls/7": self.pr, "git/ref/heads/integration": {"object": {"sha": self.tip}},
            "git/ref/pull/7/merge": {"object": {"sha": PROPOSED}},
            "git/commits/" + PROPOSED: {"sha": PROPOSED, "parents": [{"sha": BASE}, {"sha": HEAD}], "tree": {"sha": TREE}},
            "git/commits/" + SQUASH: {"sha": SQUASH, "parents": [{"sha": BASE}], "tree": {"sha": TREE}},
            "pulls": [{"number": 7}] if "head" in query else [],
            "pulls/7/files": self.files,
            "commits/" + PROPOSED + "/check-runs": {"total_count": len(self.checks), "check_runs": self.checks},
            "branches/integration/protection": self.native,
        }
        return copy.deepcopy(values[path])

    def assert_no_write(self):
        self.assertFalse(any(row.kwargs.get("method") == "PUT" for row in self.api.request.call_args_list))

    def test_preview_is_read_only(self):
        self.assertEqual(check_candidate(self.api, self.policy, 7)["candidate"], PROPOSED)
        self.assert_no_write()

    def test_old_green_does_not_hide_new_failure_or_pending(self):
        for outcome in ("failure", "skipped", None):
            with self.subTest(outcome=outcome):
                self.checks = [self.check, {**self.check, "id": 12, "conclusion": outcome}]
                with self.assertRaisesRegex(Blocked, "not successful"):
                    check_candidate(self.api, self.policy, 7)
        self.assert_no_write()

    def test_wrong_app_or_commit_blocks(self):
        for update in ({"app": {"id": 1}}, {"head_sha": HEAD}):
            self.checks = [{**self.check, **update}]
            with self.assertRaisesRegex(Blocked, "missing or ambiguous"):
                check_candidate(self.api, self.policy, 7)

    def test_reject_stale_base(self):
        self.tip = "f" * 40
        with self.assertRaisesRegex(Blocked, "current target tip"):
            check_candidate(self.api, self.policy, 7)

    def test_reject_rename_out_of_ci_controls(self):
        self.files = [{"status": "renamed", "filename": "src/test.yml",
                       "previous_filename": ".github/workflows/test.yml"}]
        with self.assertRaisesRegex(Blocked, "allowlist"):
            check_candidate(self.api, self.policy, 7)

    def test_no_write_without_strict_native_checks(self):
        self.native["required_status_checks"]["strict"] = False
        with tempfile.TemporaryDirectory() as state:
            with self.assertRaisesRegex(Blocked, "strict native"):
                execute(self.api, self.policy, 7, Path(state))
        self.assert_no_write()

    def test_success_pins_head_and_checks_result(self):
        self.merge_ok = True
        with tempfile.TemporaryDirectory() as state:
            self.assertEqual(execute(self.api, self.policy, 7, Path(state)), SQUASH)
            self.assertFalse((Path(state) / "needs-review.json").exists())
        self.api.request.assert_any_call("pulls/7/merge", method="PUT",
                                         payload={"sha": HEAD, "merge_method": "squash"})

    def test_uncertain_result_stops_later_mutations(self):
        with tempfile.TemporaryDirectory() as state:
            state = Path(state)
            with self.assertRaisesRegex(Blocked, "uncertain"):
                execute(self.api, self.policy, 7, state)
            self.assertEqual(json.loads((state / "needs-review.json").read_text())["head"], HEAD)
            with self.assertRaisesRegex(Blocked, "Previous merge"):
                execute(self.api, self.policy, 7, state)
        self.assertEqual(sum(row.kwargs.get("method") == "PUT"
                             for row in self.api.request.call_args_list), 1)
