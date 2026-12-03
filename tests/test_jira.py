import base64
import json
import socket
import time
import unittest
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from test_bitbucket import FakeResponse
from scout.jira import (
    MAX_ARTIFACT_BYTES,
    MAX_COMMENTS,
    MAX_FIELD_BYTES,
    MAX_LINKED_ISSUES,
    MAX_TICKETS,
    OAUTH_TOKEN_URL,
    TRUNCATION_MARKER,
    JiraClient,
    JiraCredentials,
    JiraError,
    JiraOAuthCredentials,
    find_issue_keys,
    format_ticket_artifact,
)

API_BASE_URL = "https://api.atlassian.com/ex/jira/0123-cloud-id"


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
            raise HTTPError(request.full_url, 404, "Not Found", {}, BytesIO(b""))
        return FakeResponse(issue)


def _client():
    return JiraClient(
        "https://example.atlassian.net/",
        JiraCredentials("bot@example.com", "secret-token"),
        api_base_url=API_BASE_URL + "/",
    )


class FakeAtlassian:
    """Answers the OAuth token endpoint from `tokens` and Jira from `issues`."""

    def __init__(self, tokens, issues):
        self.tokens = list(tokens)
        self.issues = issues
        self.token_requests = []
        self.jira_requests = []

    def urlopen(self, request, timeout):
        if request.full_url == OAUTH_TOKEN_URL:
            self.token_requests.append((request, timeout))
            token = self.tokens.pop(0)
            if isinstance(token, Exception):
                raise token
            return FakeResponse(token)
        self.jira_requests.append(request)
        issue = self.issues.pop(0)
        if isinstance(issue, Exception):
            raise issue
        return FakeResponse(issue)


def _oauth_client():
    return JiraClient(
        "https://example.atlassian.net",
        JiraOAuthCredentials("client-id", "client-secret"),
        api_base_url=API_BASE_URL,
    )


def _token(access_token, expires_in=3600):
    return {"access_token": access_token, "expires_in": expires_in, "token_type": "Bearer", "scope": "read:jira-work"}


def _issue(key, **fields):
    return {"key": key, "fields": fields}


class IssueKeyTests(unittest.TestCase):
    def test_keys_are_unique_in_order_of_branch_title_description_and_capped(self):
        self.assertEqual(
            find_issue_keys("feature/ABC-12-fix", "XYZ-9: ABC-12", "Also DEF-1, XYZ-9, and GHI-2."),
            ["ABC-12", "XYZ-9", "DEF-1", "GHI-2"],
        )
        many = " ".join("K{}-1".format(i) for i in range(MAX_TICKETS + 3))
        self.assertEqual(find_issue_keys("", "", many), ["K{}-1".format(i) for i in range(MAX_TICKETS)])
        self.assertEqual(find_issue_keys("feature/fix", "Fix the parser", ""), [])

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
                self.assertEqual(find_issue_keys(branch, "", ""), [expected] if expected else [])

    def test_encoding_and_hash_names_are_not_keys(self):
        self.assertEqual(find_issue_keys("main", "Use UTF-8 and SHA-256 for ABC-12", "UCS-2"), ["ABC-12"])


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
            "OUT-1": HTTPError("u", 403, "Forbidden", {}, BytesIO(b"")),
        }
        issues.update({
            "OUT-{}".format(i): _issue("OUT-{}".format(i), summary="Out {}".format(i), description="d")
            for i in range(2, MAX_LINKED_ISSUES + 2)
        })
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
        self.assertTrue(main_request.full_url.startswith(API_BASE_URL + "/rest/api/2/issue/ABC-1?"))
        self.assertTrue(all(request.full_url.startswith(API_BASE_URL + "/") for _, _, request in jira.requests))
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
        # OUT-1 is not readable: the summary from the link stays, the description is unknown.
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

    def test_artifact_limit_trims_the_largest_tickets_and_keeps_newest_comments(self):
        def ticket(key, comment_count):
            return {
                "key": key, "summary": "S", "description": "", "parent": None, "linked_issues": [],
                "comments": [
                    {"author": "U", "created": "2026-01-{:02d}".format(i), "body": "x" * (MAX_FIELD_BYTES // 2)}
                    for i in range(1, comment_count + 1)
                ],
                "omitted": {"linked_issues": 0, "comments": 0},
            }

        tickets = [ticket("ABC-{}".format(i), MAX_COMMENTS) for i in range(MAX_TICKETS - 1)] + [ticket("SMALL-1", 2)]
        artifact = format_ticket_artifact(tickets)

        self.assertLessEqual(len(artifact.encode("utf-8")), MAX_ARTIFACT_BYTES)
        fitted = json.loads(artifact)["tickets"]
        self.assertEqual(len(tickets[0]["comments"]), MAX_COMMENTS)
        self.assertEqual(fitted[-1]["comments"], tickets[-1]["comments"])
        kept = [len(item["comments"]) for item in fitted[:-1]]
        self.assertLessEqual(max(kept) - min(kept), 1)
        for item in fitted[:-1]:
            self.assertEqual(item["comments"][-1]["created"], "2026-01-{:02d}".format(MAX_COMMENTS))
            self.assertEqual(item["omitted"]["comments"], MAX_COMMENTS - len(item["comments"]))

    def test_main_issue_failure_says_if_it_is_permanent_without_credentials(self):
        failures = {
            "not found": (HTTPError("u", 404, "Not Found", {}, BytesIO(b"")), True),
            "denied": (HTTPError("u", 403, "Forbidden", {}, BytesIO(b"")), True),
            "unauthorized": (HTTPError("u", 401, "Unauthorized", {}, BytesIO(b"")), True),
            "server error": (HTTPError("u", 503, "Unavailable", {}, BytesIO(b"")), False),
            "timeout": (socket.timeout("timed out"), False),
            "unreachable": (OSError("connection refused"), False),
            "invalid response": ([], False),
        }
        for name, (failure, permanent) in failures.items():
            with self.subTest(name=name):
                jira = FakeJira({"ABC-1": failure})
                with patch("scout.jira.urlopen", side_effect=jira.urlopen):
                    with self.assertRaises(JiraError) as raised:
                        _client().fetch_ticket("ABC-1")
                self.assertEqual(len(jira.requests), 1)
                self.assertIs(raised.exception.permanent, permanent)
                self.assertNotIn("secret-token", str(raised.exception))


class OAuthTests(unittest.TestCase):
    def test_token_request_shape_and_bearer_ticket_request_in_the_time_budget(self):
        atlassian = FakeAtlassian([_token("access-1")], [_issue("ABC-1", summary="S")])
        with patch("scout.jira.urlopen", side_effect=atlassian.urlopen):
            ticket = _oauth_client().fetch_ticket("ABC-1", deadline=time.monotonic() + 3)

        self.assertEqual(ticket["url"], "https://example.atlassian.net/browse/ABC-1")
        (token_request, token_timeout), = atlassian.token_requests
        self.assertEqual(token_request.get_method(), "POST")
        self.assertEqual(token_request.get_header("Content-type"), "application/x-www-form-urlencoded")
        self.assertIsNone(token_request.get_header("Authorization"))
        self.assertEqual(
            parse_qs(token_request.data.decode("utf-8")),
            {"grant_type": ["client_credentials"], "client_id": ["client-id"], "client_secret": ["client-secret"]},
        )
        self.assertLessEqual(token_timeout, 3)
        jira_request, = atlassian.jira_requests
        self.assertTrue(jira_request.full_url.startswith(API_BASE_URL + "/rest/api/2/issue/ABC-1?"))
        self.assertEqual(jira_request.get_header("Authorization"), "Bearer access-1")

    def test_token_is_reused_and_renewed_before_it_expires(self):
        atlassian = FakeAtlassian(
            [_token("access-1", expires_in=600), _token("access-2")],
            [_issue("ABC-1"), _issue("ABC-1"), _issue("ABC-1")],
        )
        client = _oauth_client()
        with patch("scout.jira.urlopen", side_effect=atlassian.urlopen), \
                patch("scout.jira.time.monotonic", return_value=1000.0) as monotonic:
            client.get_issue("ABC-1", ["summary"])
            monotonic.return_value = 1000.0 + 600 - 61
            client.get_issue("ABC-1", ["summary"])
            monotonic.return_value = 1000.0 + 600 - 59
            client.get_issue("ABC-1", ["summary"])

        self.assertEqual(len(atlassian.token_requests), 2)
        self.assertEqual(
            [request.get_header("Authorization") for request in atlassian.jira_requests],
            ["Bearer access-1", "Bearer access-1", "Bearer access-2"],
        )

    def test_jira_401_drops_the_cached_token(self):
        atlassian = FakeAtlassian(
            [_token("access-1"), _token("access-2")],
            [HTTPError("u", 401, "Unauthorized", {}, BytesIO(b"")), _issue("ABC-1")],
        )
        client = _oauth_client()
        with patch("scout.jira.urlopen", side_effect=atlassian.urlopen):
            with self.assertRaises(JiraError):
                client.get_issue("ABC-1", ["summary"])
            client.get_issue("ABC-1", ["summary"])

        self.assertEqual(len(atlassian.token_requests), 2)
        self.assertEqual(atlassian.jira_requests[-1].get_header("Authorization"), "Bearer access-2")

    def test_token_failure_says_if_it_is_permanent_without_secrets(self):
        failures = {
            "bad request": (HTTPError(OAUTH_TOKEN_URL, 400, "Bad Request", {}, BytesIO(b"")), True),
            "unauthorized": (HTTPError(OAUTH_TOKEN_URL, 401, "Unauthorized", {}, BytesIO(b"")), True),
            "denied": (HTTPError(OAUTH_TOKEN_URL, 403, "Forbidden", {}, BytesIO(b"")), True),
            "rate limited": (HTTPError(OAUTH_TOKEN_URL, 429, "Too Many Requests", {}, BytesIO(b"")), False),
            "server error": (HTTPError(OAUTH_TOKEN_URL, 503, "Unavailable", {}, BytesIO(b"")), False),
            "unreachable": (OSError("connection refused"), False),
            "no access token": ({"token_type": "Bearer", "client_secret": "client-secret"}, False),
        }
        for name, (failure, permanent) in failures.items():
            with self.subTest(name=name):
                atlassian = FakeAtlassian([failure], [])
                with patch("scout.jira.urlopen", side_effect=atlassian.urlopen):
                    with self.assertRaises(JiraError) as raised:
                        _oauth_client().fetch_ticket("ABC-1")
                self.assertEqual(atlassian.jira_requests, [])
                self.assertIs(raised.exception.permanent, permanent)
                self.assertNotIn("client-secret", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
