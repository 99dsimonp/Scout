import json
import tempfile
import unittest
from concurrent.futures import Future
from pathlib import Path

from scout.config import parse_config
from scout.daemon import ScoutDaemon
from scout.gitops import GitError
from scout.models import PullRequest
from scout.provider import ProviderError, ProviderResult
from scout.state import StateStore
from test_council import verdict
from test_daemon import _FakeGit, _FakeProvider
from test_inline_publisher import FakeBitbucket


class CouncilGit(_FakeGit):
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
        self.prs = [PullRequest("ws", "repo", 13, "ABC-1 Retry", "", "feature/ABC-1", "a" * 40, "main", "d" * 40)]

    def list_open_pull_requests(self, repo):
        return list(self.prs)

    def get_pull_request(self, repo, pr_id, before_request=None):
        return next(pr for pr in self.prs if pr.pr_id == pr_id)

    def validate_repository(self, repo):
        pass


class FakeJira:
    def __init__(self):
        self.errors = {}
        self.calls = []

    def fetch_ticket(self, key):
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
        self.assertEqual(run["status"], "ready_to_publish")
        self.assertIsNotNone(daemon.state.get_active_provider_cooldown("claude"))


if __name__ == "__main__":
    unittest.main()
