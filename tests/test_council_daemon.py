import json
import tempfile
import unittest
from concurrent.futures import Future
from dataclasses import replace
from pathlib import Path

from scout.bitbucket import BitbucketError
from scout.config import ConfigError, parse_config
from scout.daemon import ScoutDaemon
from scout.daemon import COUNCIL_TICKET_MAX_ATTEMPTS
from scout.gitops import GitError
from scout.jira import JiraError
from scout.models import PullRequest
from scout.provider import ProviderError, ProviderResult
from scout.state import StateStore
from test_council import verdict
from test_daemon import _FakeProvider
from test_inline_daemon import InlineGit
from test_inline_publisher import FakeBitbucket


class CouncilGit(InlineGit):
    def __init__(self):
        self.fail = None
        self.removed = []

    def create_worktree(self, mirror, pr, suffix=None):
        if self.fail:
            raise self.fail
        return "/worktree/" + suffix

    def prepare_context(self, mirror, worktree, pr, related_repositories=None, pull_request_comments=None,
                        jira_tickets=None):
        context = super().prepare_context(mirror, worktree, pr, related_repositories, pull_request_comments)
        self.tickets = jira_tickets
        context.update(jira_keys=[t["key"] for t in jira_tickets], jira_tickets_path="/jira_tickets.json")
        return context

    def remove_worktree(self, mirror, worktree):
        self.removed.append(worktree)

    def validate_clone_url(self, clone):
        pass


class CouncilProvider(_FakeProvider):
    def __init__(self, verdicts=(), chair="The chair text."):
        super().__init__()
        self.verdicts = list(verdicts)
        self.chair = chair
        self.structured = []
        self.error = None

    def run_structured(self, worktree, prompt, schema_json, model, effort, timeout_seconds, run_dir,
                       is_superseded, file_prefix, additional_dirs=None):
        self.structured.append({"worktree": worktree, "prompt": prompt, "file_prefix": file_prefix})
        if self.error is not None:
            raise self.error
        if worktree is None:
            if isinstance(self.chair, Exception):
                raise self.chair
            output = {"comment": self.chair}
        else:
            output = self.verdicts.pop(0) if self.verdicts else verdict()
        return ProviderResult(stdout="{}", stderr="", final_message=json.dumps(output), usage={"total_tokens": 1})


class CouncilBitbucket(FakeBitbucket):
    def __init__(self):
        super().__init__()
        self.prs = [PullRequest("ws", "repo", 13, "ABC-1 Retry", "", "feature/ABC-1", "a" * 40, "main", "d" * 40,
                                created_on="2099-01-01T00:00:00+00:00")]

    def list_open_pull_requests(self, repo):
        return list(self.prs)

    def get_pull_request(self, repo, pr_id, before_request=None):
        return next(pr for pr in self.prs if pr.pr_id == pr_id)

    def validate_repository(self, repo):
        pass

    def report_exists(self, repo, commit, report_id):
        return False


class FakeJira:
    def __init__(self):
        self.errors = {}
        self.calls = []

    def fetch_ticket(self, key, deadline=None):
        self.calls.append(key)
        if key in self.errors:
            raise self.errors[key]
        return {"key": key, "summary": "Retry"}


class SyncPool:
    def submit(self, fn, *args):
        future = Future()
        fn(*args)
        future.set_result(None)
        return future


class CouncilDaemonCase(unittest.TestCase):
    output_mode = "reports"
    repository = {}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        config = parse_config({
            "service": {"state_db": str(Path(self.tmp.name, "state.db")), "state_dir": self.tmp.name},
            "bitbucket": {"workspace": "ws", "bot_account_id": "bot",
                          "repositories": [dict({"slug": "repo", "clone_url": "ssh://repo"}, **self.repository)]},
            "agents": {"providers": ["codex", "claude"], "claude": {"enabled": True}},
            "review": {"output_mode": self.output_mode, "risk": {"enabled": False},
                       "deduplication": {"enabled": False}},
            "jira": {"base_url": "https://example.atlassian.net"},
            "council": {"enabled": True, "max_rebuttal_rounds": 1},
        })
        daemon = ScoutDaemon.__new__(ScoutDaemon)
        daemon.config = config
        daemon.state = StateStore(config.service.state_db)
        daemon.state.initialize()
        daemon.provider_names = list(config.agents.providers)
        daemon.provider_configs = {name: getattr(config.agents, name) for name in daemon.provider_names}
        daemon.providers = {name: CouncilProvider() for name in daemon.provider_names}
        daemon.clone_urls = {"repo": "ssh://repo"}
        daemon.repository_configs = {"repo": config.bitbucket.repositories[0]}
        daemon.max_parallel_reviews = 2
        daemon.git = CouncilGit()
        daemon.bitbucket = CouncilBitbucket()
        daemon.jira = FakeJira()
        self.daemon = daemon
        daemon._initialize_identity()

    def drive(self):
        while self.daemon._council_dispatch().schedule(SyncPool(), {}):
            pass

    def age_last_post(self, run_id):
        with self.daemon.state.connect() as conn:
            conn.execute("update council_runs set last_post_at='2000-01-01T00:00:00+00:00',retry_after=null where id=?",
                         (run_id,))

    def create_run(self, members=("codex", "claude")):
        pr = self.daemon.bitbucket.prs[0]
        return self.daemon.state.council.create_run(pr, list(members), members[0], 1, "request",
                                                    jira_keys=["ABC-1"], tickets=[{"key": "ABC-1"}])

    def council_run(self, run_id=None):
        return self.daemon.state.council.get_run(run_id) if run_id else self.daemon.state.council.list_runs()[-1]

    def slots_free(self):
        for provider, config in self.daemon.provider_configs.items():
            taken = [self.daemon._acquire_provider_slot(provider, blocking=False) for _ in range(config.max_parallel)]
            for held in taken:
                if held:
                    self.daemon._release_provider_slot(provider)
            if not all(taken):
                return False
        return True


class CouncilDispatchTests(CouncilDaemonCase):
    def test_provider_slot_is_released_on_every_exit_path(self):
        daemon = self.daemon
        failures = {
            "provider error": lambda: setattr(daemon.providers["codex"], "error", ProviderError("down")),
            "invalid verdict": lambda: daemon.providers["codex"].verdicts.append({"intent": ""}),
            "git error": lambda: setattr(daemon.git, "fail", GitError("fetch failed")),
            "success": lambda: None,
        }
        for name, arrange in failures.items():
            with self.subTest(name=name):
                daemon.providers["codex"].error = None
                daemon.git.fail = None
                run = self.create_run(members=("codex",))
                arrange()
                self.assertTrue(daemon._council_dispatch().schedule(SyncPool(), {}))
                self.assertTrue(self.slots_free())
                daemon.state.council.cancel_run(run["id"], "test")

    def test_cooldown_error_fails_member_when_other_member_has_a_verdict(self):
        daemon = self.daemon
        run = self.create_run()
        dispatch = daemon._council_dispatch()
        daemon.providers["claude"].error = ProviderError("limit", cooldown_seconds=600, provider_status="quota_exhausted")
        while dispatch.schedule(SyncPool(), {}):
            pass
        run = self.council_run(run["id"])
        statuses = {t["provider"]: t["status"] for t in run["turns"]}
        self.assertEqual(statuses, {"codex": "succeeded", "claude": "failed"})
        self.assertEqual(run["final_kind"], "single")
        self.assertIsNotNone(daemon.state.get_active_provider_cooldown("claude"))



class LostPostBitbucket(CouncilBitbucket):
    """A POST that fails before Bitbucket creates the comment."""
    def __init__(self):
        super().__init__()
        self.refuse = False

    def publish_pull_request_comment(self, repo, pr, content, before_request=None):
        if self.refuse:
            raise BitbucketError("connection reset", retryable=True)
        return super().publish_pull_request_comment(repo, pr, content, before_request)


class CouncilPublicationTests(CouncilDaemonCase):
    def test_agreement_posts_one_confirmation_with_marker(self):
        run = self.create_run()
        self.drive()
        run = self.council_run(run["id"])
        self.assertEqual((run["status"], run["final_kind"]), ("completed", "agreement"))
        self.assertEqual(len(self.daemon.bitbucket.posts), 1)
        post = self.daemon.bitbucket.posts[0]
        self.assertIn("The council agrees", post)
        self.assertIn("The chair text.", post)
        self.assertTrue(post.endswith(run["marker"]))
        self.assertEqual(run["comment_id"], "1")

    def test_crash_between_post_and_state_write_gives_no_second_comment(self):
        run = self.create_run()
        self.daemon.bitbucket.fail = True  # Bitbucket creates the comment; the response is lost.
        self.drive()
        self.assertEqual(self.council_run(run["id"])["post_status"], "unknown")
        self.daemon.bitbucket.fail = False
        self.daemon.state.recover_abandoned_jobs()
        self.age_last_post(run["id"])
        self.drive()
        run = self.council_run(run["id"])
        self.assertEqual((run["status"], run["post_status"]), ("completed", "published"))
        self.assertEqual(len(self.daemon.bitbucket.posts), 1)

    def test_no_resend_before_the_settle_time(self):
        self.daemon.bitbucket = LostPostBitbucket()
        self.daemon.bitbucket.refuse = True
        run = self.create_run()
        self.drive()
        self.daemon.bitbucket.refuse = False
        with self.daemon.state.connect() as conn:
            conn.execute("update council_runs set retry_after=null where id=?", (run["id"],))
        self.drive()
        self.assertEqual(self.daemon.bitbucket.posts, [])
        self.assertEqual(self.council_run(run["id"])["post_status"], "unknown")
        self.age_last_post(run["id"])
        self.drive()
        self.assertEqual(len(self.daemon.bitbucket.posts), 1)
        self.assertEqual(self.council_run(run["id"])["status"], "completed")

    def test_chair_failure_uses_template_and_saved_text_survives_retry(self):
        self.daemon.bitbucket = LostPostBitbucket()
        self.daemon.bitbucket.refuse = True
        self.daemon.providers["codex"].chair = ProviderError("chair down")
        run = self.create_run()
        self.drive()
        saved = self.council_run(run["id"])["final_body"]
        self.assertIn("Intent, as Codex understands it", saved)
        self.daemon.providers["codex"].chair = "A different chair text."
        self.daemon.bitbucket.refuse = False
        self.age_last_post(run["id"])
        self.drive()
        self.assertEqual(self.daemon.bitbucket.posts, [saved])

    def test_split_after_cap_shows_each_member(self):
        self.daemon.providers["claude"].verdicts = [verdict(way="no"), verdict(way="no")]
        run = self.create_run()
        self.drive()
        run = self.council_run(run["id"])
        self.assertEqual((run["final_kind"], run["current_round"]), ("split", 1))
        self.assertIn("- Claude: right problem: yes, right way: no", self.daemon.bitbucket.posts[0])

    def test_round_zero_failure_names_missing_member(self):
        self.daemon.providers["claude"].error = ProviderError("broken", retryable=False)
        self.create_run()
        self.drive()
        post = self.daemon.bitbucket.posts[0]
        self.assertIn("one opinion from Codex", post)
        self.assertIn("Claude did not give a verdict", post)

    def test_draft_at_publication_waits_and_posts_when_ready(self):
        daemon = self.daemon
        daemon.repository_configs = {"repo": replace(daemon.repository_configs["repo"], ignore_draft_pull_requests=True)}
        run = self.create_run()
        daemon.bitbucket.prs[0] = replace(daemon.bitbucket.prs[0], is_draft=True)
        self.drive()
        self.assertEqual(daemon.bitbucket.posts, [])
        self.assertNotEqual(self.council_run(run["id"])["status"], "cancelled")
        daemon.bitbucket.prs[0] = replace(daemon.bitbucket.prs[0], is_draft=False)
        with daemon.state.connect() as conn:
            conn.execute("update council_runs set retry_after=null where id=?", (run["id"],))
        self.drive()
        self.assertEqual(self.council_run(run["id"])["status"], "completed")
        self.assertEqual(len(daemon.bitbucket.posts), 1)

    def test_closed_pr_at_publication_cancels_run(self):
        run = self.create_run()
        self.daemon.bitbucket.prs[0] = replace(self.daemon.bitbucket.prs[0], state="MERGED")
        self.drive()
        self.assertEqual(self.council_run(run["id"])["status"], "cancelled")

    def test_council_needs_own_identity_in_report_mode(self):
        daemon = self.daemon
        daemon.config = replace(daemon.config, bitbucket=replace(daemon.config.bitbucket, bot_account_id=None))
        daemon.bitbucket.current_user = lambda: (_ for _ in ()).throw(BitbucketError("forbidden"))
        with self.assertRaises(ConfigError):
            daemon._initialize_identity()



class CouncilTriggerTests(CouncilDaemonCase):
    def test_polls_and_restart_give_exactly_one_initial_run(self):
        self.daemon.poll_once()
        self.daemon.poll_once()
        self.drive()
        self.daemon._council_enabled_since = self.daemon.state.council.record_enabled_at()
        restarted = self.daemon
        del restarted._council_dispatcher
        restarted.state.recover_abandoned_jobs()
        restarted.poll_once()
        self.assertEqual(len(self.daemon.state.council.list_runs()), 1)
        self.assertEqual(self.daemon.jira.calls, ["ABC-1"])
        self.assertEqual(len(self.daemon.bitbucket.posts), 1)

    def test_pr_opened_before_the_council_was_enabled_gets_no_initial_run(self):
        self.daemon.bitbucket.prs[0] = replace(self.daemon.bitbucket.prs[0], created_on="2000-01-01T00:00:00Z")
        self.daemon.poll_once()
        self.assertEqual(self.daemon.state.council.list_runs(), [])
        self.daemon.bitbucket.comments.append({"id": 30, "updated_on": "t", "content": {"raw": "@scout council please"}})
        self.daemon.poll_once()
        self.assertEqual([run["trigger"] for run in self.daemon.state.council.list_runs()], ["request"])

    def test_enable_after_a_pause_records_a_new_timestamp(self):
        daemon = self.daemon
        with daemon.state.connect() as conn:
            conn.execute("insert into council_settings(key,value) values('enabled_at','2000-01-01T00:00:00+00:00')")
        daemon.config = replace(daemon.config, council=replace(daemon.config.council, enabled=False))
        daemon._record_council_start()
        daemon.config = replace(daemon.config, council=replace(daemon.config.council, enabled=True))
        daemon.__dict__.pop("_council_enabled_since", None)
        daemon._record_council_start()
        self.assertGreater(daemon._council_enabled_at(), "2026-01-01")

    def test_missing_key_posts_one_notice_and_transient_jira_error_waits(self):
        daemon = self.daemon
        daemon.bitbucket.prs[0] = replace(daemon.bitbucket.prs[0], title="Retry", source_branch="feature/retry")
        daemon.poll_once()
        daemon.poll_once()
        self.drive()
        self.assertEqual(len(daemon.bitbucket.posts), 1)
        self.assertIn("did not find a Jira key", daemon.bitbucket.posts[0])

        other = replace(daemon.bitbucket.prs[0], pr_id=14, title="ABC-2 Retry")
        daemon.bitbucket.prs = [other]
        daemon.jira.errors["ABC-2"] = JiraError("Jira unreachable")
        for _ in range(COUNCIL_TICKET_MAX_ATTEMPTS - 1):
            daemon.poll_once()
            self.assertEqual(daemon.state.council.list_runs(pr_id=14), [])
        daemon.poll_once()
        self.assertEqual([run["final_kind"] for run in daemon.state.council.list_runs(pr_id=14)], ["no_ticket"])

    def test_unreadable_ticket_is_left_out_and_named(self):
        daemon = self.daemon
        daemon.bitbucket.prs[0] = replace(daemon.bitbucket.prs[0], description="See also ABC-9.")
        daemon.jira.errors["ABC-9"] = JiraError("Jira HTTP 404", permanent=True, status_code=404)
        daemon.poll_once()
        run = daemon.state.council.list_runs()[0]
        self.assertEqual((run["jira_keys"], run["omitted_keys"]), (["ABC-1"], ["ABC-9"]))
        self.drive()
        self.assertIn("ABC-9", daemon.providers["codex"].structured[0]["prompt"])
        self.assertIn("Scout cannot read ABC-9", daemon.bitbucket.posts[0])

    def test_requested_run_satisfies_the_initial_trigger(self):
        daemon = self.daemon
        self.create_run()
        daemon.poll_once()
        self.assertEqual(daemon.jira.calls, [])
        self.drive()
        daemon.poll_once()
        self.assertEqual([run["trigger"] for run in daemon.state.council.list_runs()], ["request"])

    def test_request_while_run_is_active_is_ignored(self):
        daemon = self.daemon
        daemon.poll_once()
        daemon.bitbucket.comments.append({"id": 30, "updated_on": "t", "content": {"raw": "@scout council"}})
        daemon.poll_once()
        self.assertEqual(len(daemon.state.council.list_runs()), 1)
        self.assertIsNotNone(daemon.state.processed_pull_request_comment_review_requested("ws", "repo", 13, "30", "t"))


class InlineCouncilTests(CouncilDaemonCase):
    output_mode = "inline_comments"
    repository = {"council_on_draft_pull_requests": True}

    def test_flagged_draft_gets_council_only_and_review_starts_when_ready(self):
        daemon = self.daemon
        daemon.bitbucket.prs[0] = replace(daemon.bitbucket.prs[0], is_draft=True)
        daemon.poll_once()
        self.assertEqual(len(daemon.state.council.list_runs()), 1)
        self.assertEqual(daemon.state.inline.list_rounds(), [])
        with daemon.state.connect() as conn:
            self.assertEqual(conn.execute("select count(*) from review_jobs").fetchone()[0], 0)
        daemon.bitbucket.prs[0] = replace(daemon.bitbucket.prs[0], is_draft=False)
        daemon.poll_once()
        self.assertEqual(len(daemon.state.inline.list_rounds()), 1)
        self.assertEqual(len(daemon.state.council.list_runs()), 1)

    def test_council_request_creates_run_and_no_review_round(self):
        daemon = self.daemon
        daemon.bitbucket.prs[0] = replace(daemon.bitbucket.prs[0], created_on="2000-01-01T00:00:00+00:00")
        daemon.poll_once()
        daemon.bitbucket.comments.append({"id": 30, "updated_on": "t", "content": {"raw": "@scout council"}})
        daemon.bitbucket.comments.append({"id": 31, "updated_on": "t", "user": {"account_id": "bot"},
                                          "content": {"raw": "To ask for a new run, write @scout council."}})
        daemon.poll_once()
        self.assertEqual(len(daemon.state.inline.list_rounds()), 1)
        self.assertEqual([run["trigger"] for run in daemon.state.council.list_runs()], ["request"])
        self.assertEqual(daemon.providers["codex"].review_request_calls, [])

    def test_inline_history_does_not_take_council_comment_as_finding(self):
        daemon = self.daemon
        daemon.poll_once()
        self.drive()
        # The only comment on the PR is the council comment.
        self.assertEqual([c["content"]["raw"] for c in daemon.bitbucket.comments],
                         [daemon.state.council.list_runs()[0]["final_body"]])
        round_ = daemon.state.inline.list_rounds()[0]
        history = daemon._inline_dispatch().publisher.history(round_)
        self.assertEqual(history, [])


if __name__ == "__main__":
    unittest.main()
