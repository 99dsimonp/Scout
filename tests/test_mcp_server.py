import http.client
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from scout.config import ConfigError, CredentialStore, parse_config
from scout.mcp_server import McpServer, create_server
from scout.mcp_tools import DiagnosticTools
from scout.models import PullRequest
from scout.runtime_lock import RuntimeLock
from scout.state import StateStore

TOKEN = "test-token"


def make_config(path: Path, mcp=None):
    return parse_config({
        "service": {"state_db": str(path / "state.db"), "state_dir": str(path)},
        "bitbucket": {"workspace": "ws", "repositories": [
            {"slug": "repo", "clone_url": "git@bitbucket.org:ws/repo.git"},
            {"slug": "context", "clone_url": "git@bitbucket.org:ws/context.git", "review_enabled": False},
        ]},
        "mcp": mcp or {"enabled": True},
    })


class McpServerTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.config = make_config(self.path)
        self.server = McpServer(("127.0.0.1", 0), TOKEN, DiagnosticTools(self.config))
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = "http://127.0.0.1:{}/mcp".format(self.server.server_address[1])

    def request(self, body=None, headers=None, method="POST", raw=None):
        data = raw if raw is not None else (json.dumps(body).encode("utf-8") if body is not None else None)
        all_headers = {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json",
                       "Accept": "application/json, text/event-stream"}
        all_headers.update(headers or {})
        request = urllib.request.Request(self.url, data=data, method=method,
                                         headers={k: v for k, v in all_headers.items() if v is not None})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def rpc(self, method, params=None, message_id=1):
        status, body = self.request({"jsonrpc": "2.0", "id": message_id, "method": method, "params": params or {}})
        self.assertEqual(status, 200)
        return json.loads(body)

    def call(self, name, arguments=None):
        result = self.rpc("tools/call", {"name": name, "arguments": arguments or {}})["result"]
        return result["isError"], result["content"][0]["text"]

    def call_ok(self, name, arguments=None):
        is_error, text = self.call(name, arguments)
        self.assertFalse(is_error, text)
        return json.loads(text)


class ProtocolTests(McpServerTestCase):
    def test_bearer_token_is_necessary(self):
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        for authorization in (None, "Bearer wrong", "Basic " + TOKEN, TOKEN):
            with self.subTest(authorization=authorization):
                status, body = self.request(ping, {"Authorization": authorization})
                self.assertEqual(status, 401)
                self.assertEqual(body, b"")
        self.assertEqual(self.request(ping), (200, b'{"jsonrpc": "2.0", "id": 1, "result": {}}'))

    def test_origin_must_be_loopback(self):
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        for origin in ("https://evil.example", "http://127.0.0.1.evil.example", "null"):
            with self.subTest(origin=origin):
                self.assertEqual(self.request(ping, {"Origin": origin})[0], 403)
        for origin in ("http://localhost:3000", "http://127.0.0.1", "http://[::1]:8080"):
            with self.subTest(origin=origin):
                self.assertEqual(self.request(ping, {"Origin": origin})[0], 200)

    def test_initialize_list_and_call_sequence(self):
        initialized = self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                              "clientInfo": {"name": "test", "version": "1"}})["result"]
        self.assertEqual(initialized["protocolVersion"], "2025-06-18")
        self.assertEqual(initialized["capabilities"], {"tools": {}})
        newest = self.rpc("initialize", {"protocolVersion": "1999-01-01"})["result"]["protocolVersion"]
        self.assertEqual(newest, "2025-11-25")
        self.assertEqual(self.request({"jsonrpc": "2.0", "method": "notifications/initialized"}), (202, b""))
        tools = self.rpc("tools/list")["result"]["tools"]
        self.assertEqual({tool["name"] for tool in tools}, {
            "service_overview", "list_jobs", "pull_request_detail", "unresolved_publications",
            "provider_run_output", "usage_summary",
        })
        for tool in tools:
            self.assertEqual(tool["inputSchema"]["type"], "object")
        StateStore(self.config.service.state_db).initialize()
        self.assertEqual(self.call_ok("list_jobs"), {"jobs": [], "more_jobs_exist": False, "text_cut": False})
        self.assertEqual(self.call("list_jobs", {"pr_id": "1"})[0], True)
        self.assertEqual(self.rpc("tools/call", {"name": "repair"})["error"]["code"], -32602)

    def test_protocol_errors(self):
        self.assertEqual(self.rpc("resources/list")["error"]["code"], -32601)
        status, body = self.request(raw=b"{not json")
        self.assertEqual((status, json.loads(body)["error"]["code"]), (400, -32700))
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        self.addCleanup(connection.close)
        connection.putrequest("POST", "/mcp")
        connection.putheader("Authorization", "Bearer " + TOKEN)
        connection.putheader("Content-Length", "70000")
        connection.endheaders()
        self.assertEqual(connection.getresponse().status, 413)
        self.assertEqual(self.request([{"jsonrpc": "2.0", "id": 1, "method": "ping"}])[0], 400)
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        self.assertEqual(self.request(ping, {"MCP-Protocol-Version": "2024-01-01"})[0], 400)
        self.assertEqual(self.request(ping, {"MCP-Protocol-Version": "2025-11-25"})[0], 200)
        self.assertEqual(self.request(method="GET")[0], 405)

    def test_create_server_refuses_missing_or_empty_token(self):
        credentials = self.path / "credentials"
        credentials.mkdir()
        with self.assertRaises(ConfigError):
            create_server(self.config, CredentialStore(str(credentials)))
        (credentials / "mcp_token").write_text("\n")
        with self.assertRaises(ConfigError):
            create_server(self.config, CredentialStore(str(credentials)))
        with self.assertRaisesRegex(ConfigError, "disabled"):
            create_server(make_config(self.path, {"enabled": False}), CredentialStore(str(credentials)))


class ToolTests(McpServerTestCase):
    def setUp(self):
        super().setUp()
        self.store = StateStore(self.config.service.state_db)
        self.store.initialize()
        inline_pr = PullRequest("ws", "repo", 1, "PR", "", "feature", "source", "main", "dest", "base")
        record = self.store.inline.create_round(inline_pr, ("codex",), "v1", "v1")
        job = self.store.claim_next_pending_job({"codex": 120})
        self.store.inline.save_result(job, {"annotations": []})
        record = self.store.inline.claim_round(record["id"], 120)
        self.store.inline.save_plan(record["id"], record["lease_token"], {"retained_ids": [], "decisions": []})
        intent = self.store.inline.reserve_intent(record["id"], "clean_review", {"content": "body"}, kind="clean_review")
        sending = self.store.inline.transition_intent(intent["id"], intent["version"], "sending", lease_token=record["lease_token"])
        self.intent = self.store.inline.transition_intent(sending["id"], sending["version"], "unknown")
        self.round_id = record["id"]
        self.council_run = self.store.council.create_run(inline_pr, ["codex"], "codex", 1, "initial", jira_keys=["ABC-1"])
        report_pr = PullRequest("ws", "repo", 2, "Other", "", "feature2", "source2", "main", "dest", "base")
        self.store.enqueue_or_update_pr(report_pr, "v1", "v1", "codex")
        report_job = self.store.claim_next_pending_job({"codex": 120})
        self.store.mark_retryable_failure(report_job.id, "provider failed", 3, lease_token=report_job.lease_token)
        self.report_job_id = report_job.id
        self.store.mark_provider_cooldown("claude", "usage limit", 600)

    def test_service_overview(self):
        overview = self.call_ok("service_overview")
        self.assertEqual(overview["job_counts_by_status"], {"failed_retryable": 1, "reviewed": 1})
        self.assertEqual([item["provider"] for item in overview["active_provider_cooldowns"]], ["claude"])
        self.assertEqual(overview["unresolved_publications"], {"inline_intents": 1, "inline_rounds": 0, "council_runs": 0})
        self.assertEqual(overview["repositories"], [
            {"slug": "repo", "review_enabled": True}, {"slug": "context", "review_enabled": False}])
        self.assertFalse(overview["runtime_lock_held"])
        with RuntimeLock(str(self.path)):
            self.assertTrue(self.call_ok("service_overview")["runtime_lock_held"])

    def test_list_jobs_filters(self):
        jobs = self.call_ok("list_jobs", {"repo_slug": "repo", "pr_id": 2, "provider": "codex"})["jobs"]
        self.assertEqual([(job["id"], job["status"], job["attempts"], job["error_message"]) for job in jobs],
                         [(self.report_job_id, "failed_retryable", 1, "provider failed")])
        self.assertEqual(jobs[0]["run_output_path"], str(self.report_job_id))
        self.assertEqual([job["pr_id"] for job in self.call_ok("list_jobs", {"status": "reviewed"})["jobs"]], [1])
        limited = self.call_ok("list_jobs", {"limit": 1})
        self.assertEqual((len(limited["jobs"]), limited["more_jobs_exist"]), (1, True))

    def test_pull_request_detail(self):
        detail = self.call_ok("pull_request_detail", {"repo_slug": "repo", "pr_id": 1})
        self.assertEqual(detail["configured_repository"], {"slug": "repo", "review_enabled": True})
        self.assertEqual(detail["pull_request_state"][0]["source_commit_hash"], "source")
        self.assertEqual([job["status"] for job in detail["review_jobs"]], ["reviewed"])
        round_ = detail["inline_rounds"][0]
        self.assertEqual((round_["id"], round_["status"]), (self.round_id, "publishing"))
        self.assertEqual([(item["provider"], item["status"]) for item in round_["provider_status"]], [("codex", "succeeded")])
        self.assertEqual([(item["id"], item["status"], item["uncertain"]) for item in round_["publication_intents"]],
                         [(self.intent["id"], "unknown", True)])
        run = detail["council_runs"][0]
        self.assertEqual((run["id"], run["status"], run["jira_keys"]), (self.council_run["id"], "debating", ["ABC-1"]))
        self.assertEqual([(turn["provider"], turn["status"], turn["run_output_path"]) for turn in run["turns"]],
                         [("codex", "pending", "council/{}/r0-codex".format(run["id"]))])

    def test_unresolved_publications(self):
        unresolved = self.call_ok("unresolved_publications")
        self.assertEqual([(item["id"], item["version"]) for item in unresolved["intents"]],
                         [(self.intent["id"], self.intent["version"])])
        self.assertEqual((unresolved["rounds"], unresolved["council_runs"]), ([], []))

    def test_usage_summary(self):
        lines = [
            {"workspace": "ws", "repo": "repo", "pr": 1, "provider": "codex", "usage": {"total_tokens": 10}},
            {"workspace": "ws", "repo": "repo", "pr": 2, "provider": "codex", "usage": {"total_tokens": 5}},
        ]
        (self.path / "provider-usage.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines))
        rows = self.call_ok("usage_summary", {"repo_slug": "repo", "pr_id": 2})["rows"]
        self.assertEqual([(row["pr"], row["total_tokens"]) for row in rows], [(2, 5)])

    def test_provider_run_output_tail_stays_inside_runs(self):
        run = self.path / "runs" / str(self.report_job_id)
        (run / "risk").mkdir(parents=True)
        (run / "codex-stdout.log").write_text("a" * 100 + "END")
        (run / "codex-prompt.txt").write_text("prompt")
        (self.path / "secret").mkdir()
        (self.path / "secret" / "x-stdout.log").write_text("secret")
        os.symlink(str(self.path / "secret" / "x-stdout.log"), str(run / "link-stdout.log"))
        os.symlink(str(self.path / "secret"), str(self.path / "runs" / "escape"))
        output = self.call_ok("provider_run_output", {"path": str(self.report_job_id), "max_bytes": 10})
        self.assertEqual(output["subdirectories"], ["risk"])
        self.assertEqual(output["logs"], [{"name": "codex-stdout.log", "size_bytes": 103, "cut": True, "tail": "aaaaaaaEND"}])
        self.assertIn(str(self.report_job_id), self.call_ok("provider_run_output", {"path": "."})["subdirectories"])
        for path in ("..", "../secret", str(self.path / "secret"), "escape", "{}/../../secret".format(self.report_job_id)):
            with self.subTest(path=path):
                self.assertTrue(self.call("provider_run_output", {"path": path})[0])

    def test_reads_while_daemon_writer_holds_wal_transaction(self):
        writer = sqlite3.connect(self.config.service.state_db)
        self.addCleanup(writer.close)
        self.assertEqual(writer.execute("pragma journal_mode").fetchone()[0], "wal")
        writer.execute("update review_jobs set error_message='committed' where id=?", (self.report_job_id,))
        writer.commit()
        writer.execute("begin immediate")
        writer.execute("update review_jobs set error_message='uncommitted' where id=?", (self.report_job_id,))
        jobs = self.call_ok("list_jobs", {"pr_id": 2})["jobs"]
        self.assertEqual(jobs[0]["error_message"], "committed")
        writer.commit()
        busy, _, _ = writer.execute("pragma wal_checkpoint(TRUNCATE)").fetchone()
        self.assertEqual(busy, 0)


class MissingStateTests(McpServerTestCase):
    def test_missing_database_is_an_error_result_and_is_not_created(self):
        is_error, text = self.call("service_overview")
        self.assertTrue(is_error)
        self.assertIn("does not exist", text)
        self.assertFalse(Path(self.config.service.state_db).exists())

    def test_older_schema_is_an_error_result(self):
        with sqlite3.connect(self.config.service.state_db) as conn:
            conn.execute("create table review_jobs (id integer primary key, status text)")
        is_error, text = self.call("unresolved_publications")
        self.assertTrue(is_error)
        self.assertIn("no such table", text)


if __name__ == "__main__":
    unittest.main()
