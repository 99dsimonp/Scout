"""Read-only diagnostic tools of the MCP server.

Each tool call opens one short read-only SQLite connection. No tool writes to
the state database or to the state directory.
"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional

from .config import AppConfig
from .council_state import CouncilState
from .inline_state import InlineState
from .state import utcnow
from .usage import summarize_usage_log

TEXT_LIMIT = 2000
LIST_LIMIT = 50
MAX_LIST_LIMIT = 200
PR_ROW_LIMIT = 20
DIRECTORY_LIMIT = 100
LOG_FILE_LIMIT = 8
DEFAULT_TAIL_BYTES = 16384
MAX_TAIL_BYTES = 65536
USAGE_ROW_LIMIT = 100
MAX_RESULT_CHARS = 1000000

JOB_COLUMNS = """id,workspace,repo_slug,pr_id,provider,output_mode,status,superseded,attempts,
    error_message,leased_until,lease_token is not null as leased,target_source_commit_hash,
    running_source_commit_hash,target_review_run_id,running_review_run_id,created_at,updated_at"""


class ToolError(Exception):
    pass


class _ReadOnlyStore:
    """Gives InlineState and CouncilState the open read-only connection of one tool call."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        yield self.conn


@contextmanager
def read_only_connection(db_path: str) -> Iterator[sqlite3.Connection]:
    path = Path(db_path)
    if not path.is_file():
        raise ToolError("The state database does not exist: {}. The daemon creates it at its first start.".format(path))
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    except sqlite3.Error as exc:
        raise ToolError("Cannot open the state database read-only: {}".format(exc)) from exc
    conn.row_factory = sqlite3.Row
    try:
        # One read transaction gives all queries of a tool call the same snapshot.
        conn.execute("begin")
        yield conn
    except sqlite3.Error as exc:
        message = "State database query failed: {}".format(exc)
        if "no such" in str(exc):
            message += ". The database schema can be older than this Scout version."
        raise ToolError(message) from exc
    finally:
        conn.close()


def runtime_lock_held(state_dir: str) -> Optional[bool]:
    """Find a flock on state_dir/scout.lock in /proc/locks.

    A lock attempt, also a shared one, can make the daemon fail to get its
    exclusive lock at startup. This read never touches the lock.
    """
    try:
        info = os.stat(str(Path(state_dir) / "scout.lock"))
    except FileNotFoundError:
        return False
    except OSError:
        return None
    try:
        lines = Path("/proc/locks").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    key = "{:02x}:{:02x}:{}".format(os.major(info.st_dev), os.minor(info.st_dev), info.st_ino)
    return any("FLOCK" in fields and "->" not in fields and key in fields for fields in (line.split() for line in lines))


def _clip(value: Any, cut: List[bool]) -> Any:
    if isinstance(value, str) and len(value) > TEXT_LIMIT:
        cut.append(True)
        return value[:TEXT_LIMIT] + "...[cut]"
    if isinstance(value, list):
        if len(value) > LIST_LIMIT:
            cut.append(True)
        return [_clip(item, cut) for item in value[:LIST_LIMIT]]
    if isinstance(value, dict):
        return {key: _clip(item, cut) for key, item in value.items()}
    return value


def _rows(conn: sqlite3.Connection, sql: str, params=()) -> List[Dict[str, Any]]:
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def _job(row: Dict[str, Any]) -> Dict[str, Any]:
    row["superseded"] = bool(row["superseded"])
    row["leased"] = bool(row["leased"])
    row["run_output_path"] = str(row["id"])
    return row


def _limit(schema_default: int = LIST_LIMIT) -> Dict[str, Any]:
    return {
        "type": "integer", "minimum": 1, "maximum": MAX_LIST_LIMIT, "default": schema_default,
        "description": "Maximum number of rows to return.",
    }


REPO_SLUG = {"type": "string", "minLength": 1, "description": "Bitbucket repository slug."}
PR_ID = {"type": "integer", "minimum": 1, "description": "Bitbucket pull request ID."}


class DiagnosticTools:
    def __init__(self, config: AppConfig):
        self.config = config
        self._tools: Dict[str, Dict[str, Any]] = {
            "service_overview": {
                "description": (
                    "Show the health of the Scout service: the number of review jobs for each status, the provider "
                    "cooldowns that are active now, the number of unresolved publications, whether a Scout process "
                    "holds the runtime lock (runtime_lock_held is null when the server cannot find out), and the "
                    "configured repositories as the MCP server read them at its start."
                ),
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
                "handler": self._overview,
            },
            "list_jobs": {
                "description": (
                    "List review jobs, most recently updated first. Each job has its status, attempts, last error, "
                    "lease, commit, run IDs, and timestamps. Use the filters to find stuck or failed jobs. "
                    "run_output_path is the path for provider_run_output."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "repo_slug": REPO_SLUG,
                        "pr_id": PR_ID,
                        "status": {
                            "type": "string", "minLength": 1,
                            "description": "Job status, for example pending, running, publishing, reviewed, succeeded, failed_retryable, or cancelled.",
                        },
                        "provider": {"type": "string", "minLength": 1, "description": "Provider name, for example codex or claude."},
                        "limit": _limit(),
                    },
                    "additionalProperties": False,
                },
                "handler": self._list_jobs,
            },
            "pull_request_detail": {
                "description": (
                    "Show all Scout state of one pull request: the pull request state row, the repository state, its "
                    "review jobs, its inline rounds with the status of each provider and the publication intents, and "
                    "its council runs with their turns. Use this tool to find why a pull request has no review or no "
                    "comment. Model output and comment text are not included."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {"repo_slug": REPO_SLUG, "pr_id": PR_ID},
                    "required": ["repo_slug", "pr_id"],
                    "additionalProperties": False,
                },
                "handler": self._pull_request_detail,
            },
            "unresolved_publications": {
                "description": (
                    "List inline publication intents with an uncertain delivery (status unknown or sending), inline "
                    "rounds in publication_failed, and council runs in publication_failed. This is the same data as "
                    "scout --list-unresolved-publications. An operator resolves them with the scout CLI on the host."
                ),
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
                "handler": self._unresolved_publications,
            },
            "provider_run_output": {
                "description": (
                    "Show the end of the raw provider stdout and stderr logs in one run directory below "
                    "state_dir/runs. Paths: '<job_id>' for a review job, '<job_id>/risk' for its risk assessment, "
                    "'selection/<round_id>' for inline selection, 'council/<run_id>/r<round>-<provider>' for a council "
                    "turn, 'council/<run_id>/chair' for the council chair, and 'comment-requests/<repo>/<pr_id>' for "
                    "review request comments. Use '.' to list the newest run directories. The result also lists the "
                    "subdirectories. Scout deletes run directories after service.retention_days."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "minLength": 1, "description": "Directory path relative to state_dir/runs."},
                        "max_bytes": {
                            "type": "integer", "minimum": 1, "maximum": MAX_TAIL_BYTES, "default": DEFAULT_TAIL_BYTES,
                            "description": "Maximum number of bytes to return from the end of each log file.",
                        },
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
                "handler": self._provider_run_output,
            },
            "usage_summary": {
                "description": (
                    "Summarize provider token usage and cost from state_dir/provider-usage.jsonl, grouped by "
                    "repository, pull request, provider, and kind, with the largest total first. This is the same "
                    "data as scout --usage-summary. The data covers service.retention_days."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {"repo_slug": REPO_SLUG, "pr_id": PR_ID},
                    "additionalProperties": False,
                },
                "handler": self._usage_summary,
            },
        }

    def definitions(self) -> List[Dict[str, Any]]:
        return [
            {
                "name": name,
                "description": tool["description"],
                "inputSchema": tool["inputSchema"],
                "annotations": {"readOnlyHint": True, "openWorldHint": False},
            }
            for name, tool in self._tools.items()
        ]

    def has(self, name: str) -> bool:
        return name in self._tools

    def call(self, name: str, arguments: Dict[str, Any]) -> str:
        tool = self._tools[name]
        _validate(tool["inputSchema"], arguments)
        handler: Callable[[Dict[str, Any]], Dict[str, Any]] = tool["handler"]
        text = json.dumps(handler(arguments), indent=1, sort_keys=True, default=str)
        if len(text) > MAX_RESULT_CHARS:
            raise ToolError("The result is larger than {} characters. Use filters or a smaller max_bytes.".format(MAX_RESULT_CHARS))
        return text

    def _overview(self, args: Dict[str, Any]) -> Dict[str, Any]:
        with read_only_connection(self.config.service.state_db) as conn:
            jobs = {row["status"]: row["count"] for row in conn.execute(
                "select status,count(*) as count from review_jobs group by status order by status")}
            cooldowns = _rows(conn, """select provider,status,cooldown_until,last_error from provider_state
                where status in ('rate_limited','quota_exhausted') and cooldown_until>? order by provider""", (utcnow(),))
            unresolved = {
                "inline_intents": conn.execute(
                    "select count(*) from inline_publication_intents where status in ('unknown','sending')").fetchone()[0],
                "inline_rounds": conn.execute(
                    "select count(*) from inline_rounds where status='publication_failed'").fetchone()[0],
                "council_runs": conn.execute(
                    "select count(*) from council_runs where status='publication_failed'").fetchone()[0],
            }
        cut: List[bool] = []
        return {
            "job_counts_by_status": jobs,
            "active_provider_cooldowns": _clip(cooldowns, cut),
            "unresolved_publications": unresolved,
            "runtime_lock_held": runtime_lock_held(self.config.service.state_dir),
            "repositories": [
                {"slug": repo.slug, "review_enabled": repo.review_enabled}
                for repo in self.config.bitbucket.repositories
            ],
            "text_cut": bool(cut),
        }

    def _list_jobs(self, args: Dict[str, Any]) -> Dict[str, Any]:
        clauses, params = [], []
        for column, key in (("repo_slug", "repo_slug"), ("pr_id", "pr_id"), ("status", "status"), ("provider", "provider")):
            if key in args:
                clauses.append(column + "=?")
                params.append(args[key])
        limit = args.get("limit", LIST_LIMIT)
        sql = "select " + JOB_COLUMNS + " from review_jobs"
        if clauses:
            sql += " where " + " and ".join(clauses)
        sql += " order by updated_at desc,id desc limit ?"
        with read_only_connection(self.config.service.state_db) as conn:
            jobs = [_job(row) for row in _rows(conn, sql, (*params, limit + 1))]
        cut: List[bool] = []
        return {"jobs": _clip(jobs[:limit], cut), "more_jobs_exist": len(jobs) > limit, "text_cut": bool(cut)}

    def _pull_request_detail(self, args: Dict[str, Any]) -> Dict[str, Any]:
        scope = (args["repo_slug"], args["pr_id"])
        configured = [repo for repo in self.config.bitbucket.repositories if repo.slug == args["repo_slug"]]
        with read_only_connection(self.config.service.state_db) as conn:
            result: Dict[str, Any] = {
                "configured_repository": (
                    {"slug": configured[0].slug, "review_enabled": configured[0].review_enabled} if configured else None
                ),
                "repository_state": _rows(conn, "select workspace,repo_slug,enabled from repositories where repo_slug=?", scope[:1]),
                "pull_request_state": _rows(conn, """select workspace,repo_slug,pr_id,title,source_branch,
                    destination_branch,source_commit_hash,destination_commit_hash,merge_base_hash,
                    last_reviewed_commit_hash,last_review_key,last_seen_updated_on,review_status,last_report_id,updated_at
                    from pull_request_state where repo_slug=? and pr_id=?""", scope),
                "review_jobs": [_job(row) for row in _rows(conn, "select " + JOB_COLUMNS + """ from review_jobs
                    where repo_slug=? and pr_id=? order by updated_at desc,id desc""", scope)],
            }
            rounds = _rows(conn, """select id,workspace,status,trigger,providers,version,attempts,selection_attempts,error,
                retry_after,leased_until,selection_ready_at,selection_recovery_deadline_at,created_at,updated_at
                from inline_rounds where repo_slug=? and pr_id=? order by created_at desc,id desc limit ?""",
                (*scope, PR_ROW_LIMIT + 1))
            for round_ in rounds[:PR_ROW_LIMIT]:
                round_["providers"] = json.loads(round_["providers"])
                round_["provider_status"] = _rows(conn, """select provider,run_id,status,error,recovery_deadline_at,
                    completed_at from inline_round_providers where round_id=? order by provider""", (round_["id"],))
                round_["selection_plan"] = _rows(conn, "select kind,created_at from inline_selection_plans where round_id=?",
                                                 (round_["id"],))
                intents = _rows(conn, """select id,intent_key,kind,status,version,attempts,last_attempt_at,comment_ids,
                    error,uncertain,created_at,updated_at from inline_publication_intents where round_id=?
                    order by created_at,id""", (round_["id"],))
                for intent in intents:
                    intent["comment_ids"] = json.loads(intent["comment_ids"])
                    intent["uncertain"] = bool(intent["uncertain"])
                round_["publication_intents"] = intents
                round_["selection_run_output_path"] = "selection/" + round_["id"]
            runs = _rows(conn, """select id,workspace,status,trigger,members,chair,current_round,max_rounds,jira_keys,
                omitted_keys,version,attempts,error,final_kind,post_status,post_attempts,last_post_at,comment_id,
                retry_after,leased_until,created_at,updated_at from council_runs where repo_slug=? and pr_id=?
                order by created_at desc,id desc limit ?""", (*scope, PR_ROW_LIMIT + 1))
            for run in runs[:PR_ROW_LIMIT]:
                for key in ("members", "jira_keys", "omitted_keys"):
                    run[key] = json.loads(run[key])
                turns = _rows(conn, """select round,provider,status,error,attempts,retry_after,recovery_deadline_at,
                    leased_until,completed_at,verdict is not null as has_verdict from council_turns where run_id=?
                    order by round,provider""", (run["id"],))
                for turn in turns:
                    turn["has_verdict"] = bool(turn["has_verdict"])
                    turn["run_output_path"] = "council/{}/r{}-{}".format(run["id"], turn["round"], turn["provider"])
                run["turns"] = turns
                run["chair_run_output_path"] = "council/{}/chair".format(run["id"])
        result["inline_rounds"] = rounds[:PR_ROW_LIMIT]
        result["more_inline_rounds_exist"] = len(rounds) > PR_ROW_LIMIT
        result["council_runs"] = runs[:PR_ROW_LIMIT]
        result["more_council_runs_exist"] = len(runs) > PR_ROW_LIMIT
        cut: List[bool] = []
        result = _clip(result, cut)
        result["text_or_list_cut"] = bool(cut)
        return result

    def _unresolved_publications(self, args: Dict[str, Any]) -> Dict[str, Any]:
        with read_only_connection(self.config.service.state_db) as conn:
            store = _ReadOnlyStore(conn)
            unresolved = InlineState(store).list_unresolved_publications()
            unresolved["council_runs"] = CouncilState(store).list_publication_failed()
        cut: List[bool] = []
        unresolved = _clip(unresolved, cut)
        unresolved["text_or_list_cut"] = bool(cut)
        return unresolved

    def _provider_run_output(self, args: Dict[str, Any]) -> Dict[str, Any]:
        runs = Path(self.config.service.state_dir) / "runs"
        if not runs.is_dir():
            raise ToolError("The directory state_dir/runs does not exist.")
        root = runs.resolve()
        relative = args["path"]
        if "\x00" in relative or os.path.isabs(relative):
            raise ToolError("The path must be relative to state_dir/runs.")
        target = (root / relative).resolve()
        if target != root and root not in target.parents:
            raise ToolError("The path is outside state_dir/runs.")
        if not target.is_dir():
            raise ToolError("No run directory exists at {}.".format(relative))
        max_bytes = args.get("max_bytes", DEFAULT_TAIL_BYTES)
        directories, logs = [], []
        for entry in target.iterdir():
            if entry.is_symlink():
                continue
            if entry.is_dir():
                directories.append(entry)
            elif entry.is_file() and entry.name.endswith(("-stdout.log", "-stderr.log")):
                logs.append(entry)
        directories.sort(key=lambda item: item.stat().st_mtime, reverse=True)
        logs.sort(key=lambda item: item.name)
        return {
            "path": str(target.relative_to(root)),
            "subdirectories": [item.name for item in directories[:DIRECTORY_LIMIT]],
            "more_subdirectories_exist": len(directories) > DIRECTORY_LIMIT,
            "logs": [_tail(item, max_bytes) for item in logs[:LOG_FILE_LIMIT]],
            "more_logs_exist": len(logs) > LOG_FILE_LIMIT,
        }

    def _usage_summary(self, args: Dict[str, Any]) -> Dict[str, Any]:
        rows = summarize_usage_log(
            Path(self.config.service.state_dir) / "provider-usage.jsonl",
            repo=args.get("repo_slug"),
            pr=args.get("pr_id"),
        )
        return {"rows": rows[:USAGE_ROW_LIMIT], "more_rows_exist": len(rows) > USAGE_ROW_LIMIT}


def _tail(path: Path, max_bytes: int) -> Dict[str, Any]:
    fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ToolError("{} is not a regular file.".format(path.name))
        handle.seek(max(0, info.st_size - max_bytes))
        data = handle.read(max_bytes)
    return {
        "name": path.name,
        "size_bytes": info.st_size,
        "cut": info.st_size > max_bytes,
        "tail": data.decode("utf-8", errors="replace"),
    }


def _validate(schema: Dict[str, Any], arguments: Any) -> None:
    if not isinstance(arguments, dict):
        raise ToolError("The arguments must be a JSON object.")
    properties = schema["properties"]
    for name in schema.get("required", ()):
        if name not in arguments:
            raise ToolError("The argument {} is necessary.".format(name))
    for name, value in arguments.items():
        rule = properties.get(name)
        if rule is None:
            raise ToolError("The argument {} is not known.".format(name))
        if rule["type"] == "integer":
            if isinstance(value, bool) or not isinstance(value, int):
                raise ToolError("The argument {} must be an integer.".format(name))
            if not rule.get("minimum", value) <= value <= rule.get("maximum", value):
                raise ToolError("The argument {} must be from {} to {}.".format(
                    name, rule.get("minimum"), rule.get("maximum", "any")))
        elif not isinstance(value, str) or len(value) < rule.get("minLength", 0):
            raise ToolError("The argument {} must be a non-empty string.".format(name))
