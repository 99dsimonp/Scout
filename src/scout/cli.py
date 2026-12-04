from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from .add_repository import add_repository
from .config import ConfigError, CredentialStore, load_config
from .daemon import ScoutDaemon
from .mcp_server import serve
from .runtime_lock import RuntimeLock, RuntimeLockError
from .state import StateStore
from .usage import summarize_usage_log


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Scout Bitbucket PR review daemon")
    parser.add_argument("--config", default="/etc/scout/config.toml", help="Path to config.toml")
    parser.add_argument("--once", action="store_true", help="Run one poll/review pass and exit")
    parser.add_argument("--check-config", action="store_true", help="Validate static config and exit")
    parser.add_argument(
        "--check-startup",
        action="store_true",
        help="Validate config, credentials, repository access, and provider startup checks",
    )
    parser.add_argument(
        "--recover-abandoned-jobs",
        action="store_true",
        help="Return active jobs left by a stopped Scout process to the queue and exit",
    )
    parser.add_argument(
        "--reset-state-db",
        action="store_true",
        help="Delete the configured SQLite state database before an explicit --once test run.",
    )
    parser.add_argument(
        "--usage-summary",
        action="store_true",
        help="Print provider token usage grouped by PR and provider, sorted by total tokens.",
    )
    parser.add_argument(
        "--add-repository",
        action="store_true",
        help="Ask for a Bitbucket repository and add it to the config. The running service applies it at its next poll.",
    )
    parser.add_argument(
        "--mcp-server",
        action="store_true",
        help="Run the read-only MCP diagnostics server. The [mcp] config section must enable it.",
    )
    parser.add_argument("--repo", help="Limit --usage-summary to one repository slug")
    parser.add_argument("--pr", type=int, help="Limit --usage-summary to one pull request id")
    publication = parser.add_mutually_exclusive_group()
    publication.add_argument("--list-unresolved-publications", action="store_true", help="List blocked publication intents and failed rounds, with versions")
    publication.add_argument("--resolve-publication", metavar="ID", help="Record an operator decision about an unknown POST outcome")
    publication.add_argument("--retry-publication", metavar="ROUND_ID", help="Retry delivery of a saved selection plan")
    parser.add_argument("--expected-version", type=int)
    parser.add_argument("--outcome", choices=("published", "absent"))
    parser.add_argument("--comment-id", type=int)
    args = parser.parse_args(argv)
    publication_command = args.list_unresolved_publications or args.resolve_publication or args.retry_publication
    if publication_command and (args.once or args.check_config or args.check_startup or args.recover_abandoned_jobs or args.reset_state_db or args.usage_summary):
        parser.error("publication commands cannot be combined with daemon, check, or recovery commands")
    if args.add_repository and (
        publication_command or args.once or args.check_config or args.check_startup
        or args.recover_abandoned_jobs or args.reset_state_db or args.usage_summary
    ):
        parser.error("--add-repository cannot be combined with other commands")
    if args.mcp_server and (
        publication_command or args.add_repository or args.once or args.check_config or args.check_startup
        or args.recover_abandoned_jobs or args.reset_state_db or args.usage_summary
    ):
        parser.error("--mcp-server cannot be combined with other commands")
    if args.resolve_publication:
        if args.expected_version is None or args.outcome is None:
            parser.error("--resolve-publication requires --expected-version and --outcome")
        if args.outcome == "published" and args.comment_id is None:
            parser.error("--outcome published requires --comment-id")
        if args.outcome == "absent" and args.comment_id is not None:
            parser.error("--comment-id is only valid with --outcome published")
    elif args.expected_version is not None or args.outcome is not None or args.comment_id is not None:
        parser.error("--expected-version, --outcome, and --comment-id require --resolve-publication")
    if args.reset_state_db and not args.once:
        parser.error("--reset-state-db requires --once")
    if args.reset_state_db and (
        args.check_config or args.check_startup or args.recover_abandoned_jobs
    ):
        parser.error("--reset-state-db cannot be combined with check or recovery commands")
    if (args.repo or args.pr) and not args.usage_summary:
        parser.error("--repo and --pr are only valid with --usage-summary")

    if args.add_repository:
        return add_repository(args.config)
    config = load_config(args.config)
    if publication_command:
        state = StateStore(config.service.state_db)
        state.initialize()
        if args.list_unresolved_publications:
            unresolved = state.inline.list_unresolved_publications()
            unresolved["council_runs"] = state.council.list_publication_failed()
            print(json.dumps(unresolved, indent=2, sort_keys=True))
            return 0
        if args.resolve_publication:
            changed = state.inline.resolve_publication(args.resolve_publication, args.expected_version, args.outcome, comment_id=args.comment_id)
        else:
            changed = state.inline.retry_publication(args.retry_publication)
        if not changed:
            print("publication unchanged: version changed or publication is not eligible for this operation", file=sys.stderr)
            return 1
        print("publication updated")
        return 0
    if args.mcp_server:
        return _run_mcp_server(config)
    if args.check_config:
        print("configuration OK")
        return 0
    if args.usage_summary:
        _print_usage_summary(config.service.state_dir, repo=args.repo, pr=args.pr)
        return 0
    if args.check_startup:
        with RuntimeLock(config.service.state_dir):
            daemon = ScoutDaemon(config, CredentialStore())
            daemon.initialize()
        print("startup checks OK")
        return 0
    if args.recover_abandoned_jobs:
        try:
            with RuntimeLock(config.service.state_dir):
                state = StateStore(config.service.state_db)
                state.initialize()
                recovered = state.recover_abandoned_jobs(
                    "Scout service stopped while this job was active"
                )
        except RuntimeLockError as exc:
            print("recovery skipped: {}".format(exc))
            return 0
        print("recovered abandoned jobs: {}".format(recovered))
        return 0
    logging.basicConfig(
        level=getattr(logging, config.service.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    if args.reset_state_db:
        try:
            with RuntimeLock(config.service.state_dir):
                _reset_state_db(config.service.state_db)
                daemon = ScoutDaemon(config, CredentialStore())
                daemon.initialize()
                daemon.poll_once()
                daemon.run_pending_jobs()
                daemon.cleanup_old_artifacts()
        except RuntimeLockError as exc:
            print("reset-state-db refused: {}".format(exc), file=sys.stderr)
            return 1
    elif args.once:
        daemon = ScoutDaemon(config, CredentialStore())
        daemon.run_once()
    else:
        daemon = ScoutDaemon(config, CredentialStore(), config_path=args.config)
        daemon.run_forever()
    return 0


def _run_mcp_server(config) -> int:
    logging.basicConfig(
        level=getattr(logging, config.service.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        serve(config, CredentialStore())
    except (ConfigError, OSError) as exc:
        print("mcp-server refused: {}".format(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        pass
    return 0


def _reset_state_db(path: str) -> None:
    db_path = Path(path)
    for candidate in (
        db_path,
        Path(str(db_path) + "-wal"),
        Path(str(db_path) + "-shm"),
        Path(str(db_path) + "-journal"),
    ):
        try:
            candidate.unlink()
        except FileNotFoundError:
            pass


def _print_usage_summary(state_dir: str, repo=None, pr=None) -> None:
    rows = summarize_usage_log(Path(state_dir) / "provider-usage.jsonl", repo=repo, pr=pr)
    if not rows:
        print("No provider usage records found.")
        return
    header = (
        "repo",
        "pr",
        "provider",
        "kind",
        "runs",
        "total_tokens",
        "input",
        "output",
        "cache_create",
        "cache_read",
        "cost_usd",
    )
    print(
        "{:<18} {:>7} {:<8} {:<14} {:>4} {:>14} {:>10} {:>10} {:>13} {:>12} {:>10}".format(
            *header
        )
    )
    for row in rows:
        print(
            "{:<18} {:>7} {:<8} {:<14} {:>4} {:>14} {:>10} {:>10} {:>13} {:>12} {:>10.4f}".format(
                str(row["repo"]),
                str(row["pr"]),
                str(row["provider"]),
                str(row["kind"]),
                row["runs"],
                row["total_tokens"],
                row["input_tokens"],
                row["output_tokens"],
                row["cache_creation_input_tokens"],
                row["cache_read_input_tokens"],
                row["cost_usd"],
            )
        )


if __name__ == "__main__":
    sys.exit(main())
