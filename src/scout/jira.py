from __future__ import annotations

import base64
import copy
import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from http.client import HTTPException
from typing import Any, Dict, List, Optional, Sequence, Union
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

LOG = logging.getLogger(__name__)

OAUTH_TOKEN_URL = "https://auth.atlassian.com/oauth/token"
# Scout gets a new access token this number of seconds before the old one expires.
OAUTH_TOKEN_RENEWAL_SECONDS = 60
REQUEST_TIMEOUT_SECONDS = 10
# One budget for all Jira requests of one review job.
FETCH_BUDGET_SECONDS = 30
MAX_TICKETS = 5
MAX_LINKED_ISSUES = 10
MAX_COMMENTS = 20
MAX_FIELD_BYTES = 8000
MAX_TICKET_BYTES = 64000
MAX_ARTIFACT_BYTES = 200000
TRUNCATION_MARKER = "\n[Scout truncated this text to {} bytes]".format(MAX_FIELD_BYTES)

# A key is a separate word: letters and digits continue a word, all other
# characters (including "_", "/", and "-") end it. Branch names often use
# "_" and "/" as separators.
_ISSUE_KEY = re.compile(r"(?<![^\W_])([A-Z][A-Z0-9]+-[0-9]+)(?![^\W_])")
# Encoding and hash names such as UTF-8 or SHA-256 have the key shape but are
# frequent in PR titles. Scout ignores them.
_NON_KEY_PROJECTS = frozenset({"UTF", "UCS", "SHA"})
_ISSUE_FIELDS = ("summary", "description", "issuetype", "status", "parent", "issuelinks", "comment")
_RELATED_FIELDS = ("summary", "description")


class JiraError(RuntimeError):
    """`permanent` is True when the ticket is not readable (HTTP 401, 403, 404)
    or when the OAuth token endpoint refuses the credentials (HTTP 400, 401, 403).

    It is False when a later attempt can succeed (timeout, network error, HTTP
    5xx, invalid response).
    """

    def __init__(self, message: str, permanent: bool = False, status_code: Optional[int] = None):
        super().__init__(message)
        self.permanent = permanent
        self.status_code = status_code


@dataclass(frozen=True)
class JiraCredentials:
    email: str
    api_token: str


@dataclass(frozen=True)
class JiraOAuthCredentials:
    client_id: str
    client_secret: str


@dataclass(frozen=True)
class _OAuthToken:
    access_token: str
    expires_at: float


def find_issue_keys(source_branch: str, title: str, description: str) -> List[str]:
    keys: List[str] = []
    for text in (source_branch, title, description):
        for match in _ISSUE_KEY.finditer(text or ""):
            key = match.group(1)
            if key.split("-", 1)[0] in _NON_KEY_PROJECTS or key in keys:
                continue
            keys.append(key)
            if len(keys) == MAX_TICKETS:
                return keys
    return keys


class JiraClient:
    def __init__(
        self,
        base_url: str,
        credentials: Union[JiraCredentials, JiraOAuthCredentials],
        timeout: int = REQUEST_TIMEOUT_SECONDS,
        api_base_url: Optional[str] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_base_url = (api_base_url or base_url).rstrip("/")
        self.credentials = credentials
        self.timeout = timeout
        # Review workers share one client.
        self._oauth_lock = threading.Lock()
        self._oauth_token: Optional[_OAuthToken] = None

    def get_issue(self, key: str, fields: Sequence[str], timeout: Optional[float] = None) -> Dict[str, Any]:
        url = "{}/rest/api/2/issue/{}?{}".format(
            self.api_base_url,
            quote(key, safe=""),
            urlencode({"fields": ",".join(fields)}),
        )
        payload = self._request_json(url, self.timeout if timeout is None else timeout)
        if not isinstance(payload.get("fields"), dict):
            raise JiraError("Jira returned an issue without fields for {}".format(key))
        return payload

    def fetch_ticket(self, key: str, deadline: Optional[float] = None) -> Dict[str, Any]:
        """Return the bounded ticket for `key`.

        `deadline` is a time.monotonic() value. Callers that fetch several
        tickets give the same deadline to each call. A failure of the main issue
        raises JiraError. A failure of the parent or of a linked issue only sets
        its description to None.
        """
        if deadline is None:
            deadline = time.monotonic() + FETCH_BUDGET_SECONDS
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise JiraError("Jira time budget used before {}".format(key))
        issue = self.get_issue(key, _ISSUE_FIELDS, timeout=min(self.timeout, remaining))
        fields = issue["fields"]
        issue_key = _text(issue.get("key")) or key

        parent = None
        if _text(_dict(fields.get("parent")).get("key")):
            parent = self._related_issue(issue_key, fields["parent"], None, deadline)

        links = []
        for link in _dict_list(fields.get("issuelinks")):
            link_type = _dict(link.get("type"))
            if _text(_dict(link.get("outwardIssue")).get("key")):
                links.append((link["outwardIssue"], _text(link_type.get("outward"))))
            elif _text(_dict(link.get("inwardIssue")).get("key")):
                links.append((link["inwardIssue"], _text(link_type.get("inward"))))
        linked_issues = [
            self._related_issue(issue_key, related, relation, deadline)
            for related, relation in links[:MAX_LINKED_ISSUES]
        ]

        comment_field = _dict(fields.get("comment"))
        raw_comments = _dict_list(comment_field.get("comments"))
        total_comments = comment_field.get("total")
        if not isinstance(total_comments, int) or total_comments < len(raw_comments):
            total_comments = len(raw_comments)
        # Jira returns comments oldest first. Keep the newest.
        comments = [
            {
                "author": _text(_dict(comment.get("author")).get("displayName")),
                "created": _text(comment.get("created")),
                "body": _truncate(_text(comment.get("body"))),
            }
            for comment in raw_comments[-MAX_COMMENTS:]
        ]

        ticket: Dict[str, Any] = {
            "key": issue_key,
            "url": "{}/browse/{}".format(self.base_url, issue_key),
            "issue_type": _name(fields.get("issuetype")),
            "status": _name(fields.get("status")),
            "summary": _truncate(_text(fields.get("summary"))),
            "description": _truncate(_text(fields.get("description"))),
            "parent": parent,
            "linked_issues": linked_issues,
            "comments": comments,
            "omitted": {
                "linked_issues": len(links) - len(linked_issues),
                "comments": total_comments - len(comments),
            },
        }
        _fit([ticket], MAX_TICKET_BYTES)
        return ticket

    def _related_issue(
        self,
        issue_key: str,
        reference: Dict[str, Any],
        relation: Optional[str],
        deadline: float,
    ) -> Dict[str, Any]:
        key = _text(reference.get("key"))
        summary = _text(_dict(reference.get("fields")).get("summary"))
        description: Optional[str] = None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            LOG.warning("skipped related Jira issue key=%s related=%s reason=time budget used", issue_key, key)
        else:
            try:
                fields = self.get_issue(key, _RELATED_FIELDS, timeout=min(self.timeout, remaining))["fields"]
            except JiraError as exc:
                LOG.log(
                    logging.INFO if exc.status_code == 404 else logging.WARNING,
                    "cannot load related Jira issue key=%s related=%s reason=%s",
                    issue_key,
                    key,
                    exc,
                )
            else:
                summary = _text(fields.get("summary")) or summary
                description = _truncate(_text(fields.get("description")))
        related: Dict[str, Any] = {"key": key}
        if relation is not None:
            related["relation"] = relation
        related["summary"] = _truncate(summary)
        related["description"] = description
        return related

    def _request_json(self, url: str, timeout: float) -> Dict[str, Any]:
        oauth_token: Optional[_OAuthToken] = None
        if isinstance(self.credentials, JiraOAuthCredentials):
            # The token request and the API request share the timeout of this call.
            started = time.monotonic()
            oauth_token = self._oauth_access_token(timeout)
            timeout -= time.monotonic() - started
            if timeout <= 0:
                raise JiraError("Jira time budget used after the OAuth token request for {}".format(url))
            authorization = "Bearer {}".format(oauth_token.access_token)
        else:
            token = base64.b64encode(
                "{}:{}".format(self.credentials.email, self.credentials.api_token).encode("utf-8")
            ).decode("ascii")
            authorization = "Basic {}".format(token)
        request = Request(
            url,
            headers={
                "Accept": "application/json",
                "Authorization": authorization,
                "User-Agent": "scout",
            },
            method="GET",
        )
        try:
            with urlopen(request, timeout=timeout) as response:
                raw = response.read()
        except HTTPError as exc:
            exc.close()
            if exc.code == 401 and oauth_token is not None:
                self._drop_oauth_token(oauth_token)
            raise JiraError(
                "Jira HTTP {} for {}".format(exc.code, url),
                permanent=exc.code in (401, 403, 404),
                status_code=exc.code,
            ) from exc
        except (OSError, HTTPException) as exc:
            raise JiraError("Jira request failed for {}: {}".format(url, exc)) from exc
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise JiraError("Jira returned invalid JSON for {}".format(url)) from exc
        if not isinstance(parsed, dict):
            raise JiraError("Jira returned unexpected JSON for {}".format(url))
        return parsed

    def _oauth_access_token(self, timeout: float) -> _OAuthToken:
        with self._oauth_lock:
            cached = self._oauth_token
        if cached is not None and cached.expires_at - OAUTH_TOKEN_RENEWAL_SECONDS > time.monotonic():
            return cached

        # The lock does not cover the request, so a slow token request does not
        # use the time budget of other reviews. Two reviews can then get two
        # tokens at the same time. Both tokens are valid.
        data = urlencode({
            "grant_type": "client_credentials",
            "client_id": self.credentials.client_id,
            "client_secret": self.credentials.client_secret,
        }).encode("utf-8")
        request = Request(
            OAUTH_TOKEN_URL,
            data=data,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "scout",
            },
            method="POST",
        )
        requested = time.monotonic()
        try:
            with urlopen(request, timeout=timeout) as response:
                raw = response.read()
        except HTTPError as exc:
            exc.close()
            raise JiraError(
                "Jira OAuth token request failed with HTTP {}".format(exc.code),
                permanent=exc.code in (400, 401, 403),
            ) from exc
        except (OSError, HTTPException) as exc:
            raise JiraError("Jira OAuth token request failed: {}".format(exc)) from exc
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise JiraError("Jira OAuth token request returned invalid JSON") from exc
        access_token = parsed.get("access_token") if isinstance(parsed, dict) else None
        if not isinstance(access_token, str) or not access_token:
            raise JiraError("Jira OAuth token response did not include access_token")
        expires_in = parsed.get("expires_in")
        if not isinstance(expires_in, int) or isinstance(expires_in, bool):
            expires_in = 3600
        token = _OAuthToken(access_token=access_token, expires_at=requested + max(expires_in, 0))
        with self._oauth_lock:
            self._oauth_token = token
        return token

    def _drop_oauth_token(self, token: _OAuthToken) -> None:
        # Jira refused the token, thus the next request gets a new token. Do not
        # remove a newer token that a different review got.
        with self._oauth_lock:
            if self._oauth_token is token:
                self._oauth_token = None


def format_ticket_artifact(tickets: List[Dict[str, Any]]) -> str:
    """Serialize tickets as {"tickets": [...]} in at most MAX_ARTIFACT_BYTES."""
    fitted = copy.deepcopy(tickets)
    _fit(fitted, MAX_ARTIFACT_BYTES)
    return _serialize(fitted)


def _serialize(tickets: List[Dict[str, Any]]) -> str:
    return json.dumps({"tickets": tickets}, indent=2, sort_keys=True, ensure_ascii=False)


def _size(tickets: List[Dict[str, Any]]) -> int:
    return len(_serialize(tickets).encode("utf-8"))


def _fit(tickets: List[Dict[str, Any]], limit: int) -> None:
    # Remove one entry at a time from the largest ticket that still has list
    # entries: first its oldest comment, then its last linked issue. The first
    # ticket wins a tie, so the result is deterministic. The field limits keep
    # the fixed part of MAX_TICKETS tickets below MAX_ARTIFACT_BYTES.
    while _size(tickets) > limit:
        candidates = [ticket for ticket in tickets if ticket["comments"] or ticket["linked_issues"]]
        if not candidates:
            return
        largest = max(candidates, key=lambda ticket: _size([ticket]))
        if largest["comments"]:
            largest["comments"].pop(0)
            largest["omitted"]["comments"] += 1
        else:
            largest["linked_issues"].pop()
            largest["omitted"]["linked_issues"] += 1


def _truncate(text: str) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= MAX_FIELD_BYTES:
        return text
    return encoded[:MAX_FIELD_BYTES].decode("utf-8", errors="ignore") + TRUNCATION_MARKER


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _name(value: Any) -> str:
    return _text(_dict(value).get("name"))


def _dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _dict_list(value: Any) -> List[Dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []
