import tempfile
import unittest
from pathlib import Path

from scout.models import PullRequest
from scout.state import StateStore
from test_council import verdict


class CouncilStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = StateStore(str(Path(self.tmp.name, "state.db")))
        self.store.initialize()
        self.council = self.store.council
        self.pr = PullRequest("ws", "repo", 7, "ABC-1 Retry", "", "feature/ABC-1", "a" * 40, "main")

    def run_for(self, max_rounds=1, members=("codex", "claude")):
        return self.council.create_run(self.pr, members, members[0], max_rounds, "initial",
                                       jira_keys=["ABC-1"], tickets=[{"key": "ABC-1"}])

    def answer(self, run, provider, value):
        round_ = self.council.get_run(run["id"])["current_round"]
        token = self.council.claim_turn(run["id"], round_, provider, 600, max_attempts=3)
        self.assertIsNotNone(token)
        self.assertTrue(self.council.save_verdict(run["id"], round_, provider, token, value))

    def test_agreement_in_round_zero_closes_the_debate(self):
        run = self.run_for()
        self.answer(run, "codex", verdict())
        self.assertEqual(self.council.get_run(run["id"])["status"], "debating")
        self.answer(run, "claude", verdict())
        run = self.council.get_run(run["id"])
        self.assertEqual((run["status"], run["current_round"]), ("ready_to_publish", 0))

    def test_disagreement_opens_a_rebuttal_round_up_to_the_cap(self):
        run = self.run_for(max_rounds=1)
        self.answer(run, "codex", verdict())
        self.answer(run, "claude", verdict(way="no"))
        current = self.council.get_run(run["id"])
        self.assertEqual((current["status"], current["current_round"]), ("debating", 1))
        self.assertEqual(sorted(t["provider"] for t in current["turns"] if t["round"] == 1), ["claude", "codex"])
        self.answer(run, "codex", verdict())
        self.answer(run, "claude", verdict(way="no"))
        self.assertEqual(self.council.get_run(run["id"])["status"], "ready_to_publish")

    def test_turn_that_crashes_every_attempt_fails_at_claim(self):
        run = self.run_for(members=("codex",))
        for _ in range(3):
            self.assertIsNotNone(self.council.claim_turn(run["id"], 0, "codex", 600, max_attempts=3))
            self.store.recover_abandoned_jobs()
        self.assertIsNone(self.council.claim_turn(run["id"], 0, "codex", 600, max_attempts=3))
        run = self.council.get_run(run["id"])
        self.assertEqual((run["turns"][0]["status"], run["status"]), ("failed", "failed"))

    def test_round_zero_without_any_verdict_fails_the_run(self):
        run = self.run_for()
        self.assertTrue(self.council.fail_turn(run["id"], 0, "codex", "broken"))
        self.assertTrue(self.council.fail_turn(run["id"], 0, "claude", "broken"))
        self.assertEqual(self.council.get_run(run["id"])["status"], "failed")

    def test_cooldown_fails_member_when_other_succeeded_and_waits_when_last(self):
        run = self.run_for()
        self.answer(run, "codex", verdict())
        self.store.mark_provider_cooldown("claude", "limit", 3600)
        self.assertTrue(self.council.fail_or_wait_for_cooldown(run["id"], 0, "claude", "cooldown", 3600))
        self.assertEqual(self.council.get_run(run["id"])["status"], "ready_to_publish")

        other_pr = PullRequest("ws", "repo", 8, "ABC-2", "", "feature/ABC-2", "b" * 40, "main")
        last = self.council.create_run(other_pr, ["codex", "claude"], "codex", 1, "request",
                                       jira_keys=["ABC-1"], tickets=[{"key": "ABC-1"}])
        self.assertTrue(self.council.fail_turn(last["id"], 0, "codex", "broken"))
        self.assertFalse(self.council.fail_or_wait_for_cooldown(last["id"], 0, "claude", "cooldown", 3600))
        turn = next(t for t in self.council.get_run(last["id"])["turns"] if t["provider"] == "claude")
        self.assertEqual(turn["status"], "pending")
        self.assertIsNotNone(turn["recovery_deadline_at"])

    def test_one_initial_run_and_ignored_request_while_active(self):
        self.assertIsNotNone(self.run_for())
        self.assertIsNone(self.run_for())
        self.assertIsNone(self.council.create_run(self.pr, ["codex"], "codex", 1, "request",
                                                  jira_keys=["ABC-1"], request_comment=("5", "now")))
        self.assertIsNotNone(self.store.processed_pull_request_comment_review_requested("ws", "repo", 7, "5", "now"))
        self.assertEqual(len(self.council.list_runs()), 1)

    def test_enabled_timestamp_is_recorded_once(self):
        first = self.council.record_enabled_at()
        with self.store.connect() as conn:
            conn.execute("update council_settings set value='2020-01-01T00:00:00+00:00'")
        self.assertNotEqual(first, "2020-01-01T00:00:00+00:00")
        self.assertEqual(self.council.record_enabled_at(), "2020-01-01T00:00:00+00:00")

    def test_restart_turns_sending_into_unknown(self):
        run = self.council.create_run(self.pr, ["codex"], "codex", 1, "initial", no_ticket=True)
        claimed = self.council.claim_publication(run["id"], 600)
        self.assertTrue(self.council.save_final(run["id"], claimed["lease_token"], "no_ticket", "body"))
        self.assertTrue(self.council.mark_sending(run["id"], claimed["lease_token"]))
        self.store.recover_abandoned_jobs()
        run = self.council.get_run(run["id"])
        self.assertEqual((run["post_status"], run["lease_token"], run["final_body"]), ("unknown", None, "body"))

    def test_closed_pr_prune_removes_council_rows_and_draft_prune_keeps_them(self):
        run = self.run_for()
        self.store.prune_ignored_pull_requests("ws", "repo", [7], "PR is draft")
        self.assertIsNotNone(self.council.get_run(run["id"]))
        self.store.prune_closed_pull_requests("ws", "repo", [8])
        self.assertIsNone(self.council.get_run(run["id"]))
        with self.store.connect() as conn:
            self.assertEqual(conn.execute("select count(*) from council_turns").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
