import base64
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from test_bitbucket import FakeResponse
from scout.jira import (
    MAX_ARTIFACT_BYTES,
    MAX_COMMENTS,
    MAX_FIELD_BYTES,
    MAX_LINKED_ISSUES,
    TRUNCATION_MARKER,
    JiraClient,
    JiraCredentials,
    JiraError,
    find_issue_key,
    format_ticket_artifact,
)


class FakeJira:
    def __init__(self, issues):
        self.issues = issues
        self.requests = []

    def urlopen(self, request, timeout):
        parts = urlsplit(request.full_url)
        key = parts.path.rsplit("/", 1)[-1]
        self.requests.append((key, parse_qs(parts.query)["fields"][0].split(","), request))
        issue = self.issues.get(key)
        if isinstance(issue, Exception):
            raise issue
        if issue is None:
            raise HTTPError(request.full_url, 404, "Not Found", {}, None)
        return FakeResponse(issue)


def _client():
    return JiraClient("https://example.atlassian.net/", JiraCredentials("bot@example.com", "secret-token"))


def _issue(key, **fields):
    return {"key": key, "fields": fields}


class IssueKeyTests(unittest.TestCase):
    def test_branch_name_wins_over_title_and_first_match_is_used(self):
        self.assertEqual(find_issue_key("feature/ABC-12-fix", "XYZ-9: other"), "ABC-12")
        self.assertEqual(find_issue_key("feature/fix", "XYZ-9 and ABC-12"), "XYZ-9")
        self.assertIsNone(find_issue_key("feature/fix", "Fix the parser"))

    def test_key_must_be_an_upper_case_separate_word(self):
        cases = {
            "ABC-123_fix": "ABC-123",
            "bugfix/ABC-123": "ABC-123",
            "abc-123": None,
            "Abc-123": None,
            "xABC-123": None,
            "ABC-123x": None,
            "A-123": None,
            "A1B-7": "A1B-7",
        }
        for branch, expected in cases.items():
            with self.subTest(branch=branch):
                self.assertEqual(find_issue_key(branch, ""), expected)

    def test_encoding_and_hash_names_are_not_keys(self):
        self.assertEqual(find_issue_key("main", "Use UTF-8 and SHA-256 for ABC-12"), "ABC-12")
        self.assertIsNone(find_issue_key("utf8", "Handle UTF-16 input"))


class FetchTicketTests(unittest.TestCase):
    def test_ticket_artifact_contains_bounded_issue_context(self):
        comments = [
            {"author": {"displayName": "User {}".format(i)}, "created": "2026-01-{:02d}".format(i), "body": "c{}".format(i)}
            for i in range(1, MAX_COMMENTS + 3)
        ]
        links = [
            {"type": {"name": "Blocks", "inward": "is blocked by", "outward": "blocks"},
             "outwardIssue": {"key": "OUT-{}".format(i), "fields": {"summary": "Out {}".format(i)}}}
            for i in range(1, MAX_LINKED_ISSUES + 2)
        ]
        links.insert(0, {
            "type": {"name": "Blocks", "inward": "is blocked by", "outward": "blocks"},
            "inwardIssue": {"key": "IN-1", "fields": {"summary": "In 1"}},
        })
        issues = {
            "OUT-{}".format(i): _issue("OUT-{}".format(i), summary="Out {}".format(i), description="d")
            for i in range(2, MAX_LINKED_ISSUES + 2)
        }
        issues.update({
            "ABC-1": _issue(
                "ABC-1",
                summary="Add export",
                description="é" * MAX_FIELD_BYTES,
                issuetype={"name": "Story"},
                status={"name": "In Progress"},
                parent={"key": "ABC-0", "fields": {"summary": "Epic"}},
                issuelinks=links,
                comment={"comments": comments, "total": len(comments) + 5},
            ),
            "ABC-0": _issue("ABC-0", summary="Epic", description="Epic goal"),
            "IN-1": _issue("IN-1", summary="In 1", description="Inward detail"),
        })
        jira = FakeJira(issues)
        with patch("scout.jira.urlopen", side_effect=jira.urlopen), self.assertLogs("scout.jira", "WARNING") as logs:
            ticket = _client().fetch_ticket("ABC-1")

        main_key, main_fields, main_request = jira.requests[0]
        self.assertEqual(main_key, "ABC-1")
        self.assertIn("/rest/api/2/issue/", main_request.full_url)
        self.assertEqual(
            set(main_fields),
            {"summary", "description", "issuetype", "status", "parent", "issuelinks", "comment"},
        )
        self.assertEqual(
            main_request.get_header("Authorization"),
            "Basic " + base64.b64encode(b"bot@example.com:secret-token").decode("ascii"),
        )
        self.assertEqual(ticket["key"], "ABC-1")
        self.assertEqual(ticket["url"], "https://example.atlassian.net/browse/ABC-1")
        self.assertEqual((ticket["issue_type"], ticket["status"]), ("Story", "In Progress"))
        self.assertTrue(ticket["description"].endswith(TRUNCATION_MARKER))
        self.assertLessEqual(len(ticket["description"].encode("utf-8")), MAX_FIELD_BYTES + len(TRUNCATION_MARKER))
        self.assertEqual(ticket["parent"], {"key": "ABC-0", "summary": "Epic", "description": "Epic goal"})
        self.assertEqual(len(ticket["linked_issues"]), MAX_LINKED_ISSUES)
        self.assertEqual(
            ticket["linked_issues"][0],
            {"key": "IN-1", "relation": "is blocked by", "summary": "In 1", "description": "Inward detail"},
        )
        # OUT-1 does not exist in Jira: the summary from the link stays, the description is unknown.
        self.assertEqual(
            ticket["linked_issues"][1],
            {"key": "OUT-1", "relation": "blocks", "summary": "Out 1", "description": None},
        )
        self.assertEqual([c["body"] for c in ticket["comments"]], [c["body"] for c in comments[-MAX_COMMENTS:]])
        self.assertEqual(len(logs.records), 1)
        self.assertIn("related=OUT-1", logs.output[0])
        self.assertEqual(ticket["comments"][-1]["author"], "User {}".format(MAX_COMMENTS + 2))
        self.assertEqual(ticket["omitted"], {"linked_issues": 2, "comments": 7})
        related_keys = [key for key, _, _ in jira.requests[1:]]
        self.assertEqual(related_keys, ["ABC-0", "IN-1"] + ["OUT-{}".format(i) for i in range(1, MAX_LINKED_ISSUES)])
        self.assertTrue(all(fields == ["summary", "description"] for _, fields, _ in jira.requests[1:]))

    def test_large_ticket_drops_oldest_comments_to_fit_the_artifact_limit(self):
        comments = [
            {"author": {"displayName": "U"}, "created": "2026-01-{:02d}".format(i), "body": str(i) * MAX_FIELD_BYTES}
            for i in range(1, MAX_COMMENTS + 1)
        ]
        jira = FakeJira({"ABC-1": _issue("ABC-1", summary="S", comment={"comments": comments, "total": len(comments)})})
        with patch("scout.jira.urlopen", side_effect=jira.urlopen):
            ticket = _client().fetch_ticket("ABC-1")

        self.assertLessEqual(len(format_ticket_artifact(ticket).encode("utf-8")), MAX_ARTIFACT_BYTES)
        kept = len(ticket["comments"])
        self.assertGreater(kept, 0)
        self.assertEqual(ticket["comments"][-1]["created"], "2026-01-{:02d}".format(MAX_COMMENTS))
        self.assertEqual(ticket["omitted"]["comments"], MAX_COMMENTS - kept)

    def test_main_issue_failure_raises_without_credentials_in_message(self):
        failures = {
            "not found": HTTPError("u", 404, "Not Found", {}, None),
            "denied": HTTPError("u", 403, "Forbidden", {}, None),
            "unreachable": OSError("connection refused"),
        }
        for name, failure in failures.items():
            with self.subTest(name=name):
                jira = FakeJira({"ABC-1": failure})
                with patch("scout.jira.urlopen", side_effect=jira.urlopen):
                    with self.assertRaises(JiraError) as raised:
                        _client().fetch_ticket("ABC-1")
                self.assertEqual(len(jira.requests), 1)
                self.assertNotIn("secret-token", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
