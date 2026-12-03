"""Dispatch council member turns and publication on the daemon's shared worker pool."""
from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .council import build_member_prompt, validate_verdict, verdict_schema_json
from .models import PullRequest
from .provider import PROVIDER_COOLDOWN_STATUS, ProviderError, ProviderSuperseded, read_text
from .state import utcnow
from .usage import parse_provider_usage

LOG = logging.getLogger(__name__)


class CouncilDispatch:
    def __init__(self, daemon):
        self.daemon = daemon
        self.state = daemon.state.council
        self.config = daemon.config

    def lease_seconds(self) -> int:
        return max(self.config.queue.job_timeout_seconds, self.config.council.timeout_seconds + 60)

    def maintain(self) -> None:
        for run in self.state.list_runs(statuses=["debating"]):
            for turn in run["turns"]:
                if turn["round"] != run["current_round"] or turn["status"] != "pending":
                    continue
                provider = turn["provider"]
                if provider not in self.daemon.providers or provider not in self.config.council.members:
                    self.state.fail_turn(run["id"], turn["round"], provider, "provider disabled")
                elif self.daemon.state.get_active_provider_cooldown(provider) is not None:
                    self.state.fail_or_wait_for_cooldown(run["id"], turn["round"], provider, "provider cooldown",
                                                         self.config.queue.max_provider_recovery_seconds)
        self.state.expire_recovery()

    def schedule(self, pool, futures) -> bool:
        active = {item.get("council_turn") for item in futures.values() if isinstance(item, dict)}
        for turn in self.state.runnable_turns():
            key = (turn["run_id"], turn["round"], turn["provider"])
            provider = turn["provider"]
            if key in active or provider not in self.daemon.providers:
                continue
            if self.daemon.state.get_active_provider_cooldown(provider) is not None:
                continue
            if not self.daemon._acquire_provider_slot(provider, blocking=False):
                continue
            dispatched = False
            try:
                token = self.state.claim_turn(*key, self.lease_seconds())
                if token is None:
                    continue
                run = self.state.get_run(turn["run_id"])
                future = pool.submit(self.run_turn, run, turn["round"], provider, token)
                futures[future] = {"id": None, "provider": provider, "council_turn": key,
                                   "pr": (run["workspace"], run["repo_slug"], run["pr_id"])}
                dispatched = True
                return True
            finally:
                if not dispatched:
                    self.daemon._release_provider_slot(provider)
        return False

    def run_turn(self, run: dict, round_: int, provider: str, token: str) -> None:
        """Run one member turn. The caller reserved the provider slot; this task releases it."""
        lease_seconds = self.lease_seconds()
        stop, lost = threading.Event(), threading.Event()

        def heartbeat():
            while not stop.wait(min(30, lease_seconds / 3)):
                if not self.state.renew_turn(run["id"], round_, provider, token, lease_seconds):
                    lost.set()
                    return

        heartbeat_thread = threading.Thread(target=heartbeat, name="council-turn-{}".format(run["id"][:12]), daemon=True)
        heartbeat_thread.start()
        git = self.daemon.git
        mirror = worktree = None
        related: List[Tuple[object, object]] = []
        run_dir = str(Path(self.config.service.state_dir) / "runs" / "council" / run["id"] / "r{}-{}".format(round_, provider))
        file_prefix = "{}-council".format(provider)
        pr = PullRequest(**run["snapshot"])
        usage_logged = False
        try:
            member = self.config.council.members.get(provider)
            if member is None:
                raise ProviderError("provider {} is not a configured council member".format(provider), retryable=False)
            mirror = git.ensure_mirror(pr.workspace, pr.repo_slug, self.daemon.clone_urls[pr.repo_slug])
            if lost.is_set():
                raise ProviderSuperseded("council turn lease lost during fetch")
            name = "council-{}-r{}-{}".format(run["id"][:12], round_, provider)
            worktree = git.create_worktree(mirror, pr, suffix=name)
            related_context = self._related_context(pr, name, related)
            context = git.prepare_context(mirror, worktree, pr, related_repositories=related_context,
                                          jira_tickets=run["tickets"])
            latest = self.state.latest_verdicts(run["id"])
            own = latest[provider][1] if round_ > 0 else None
            others = {name: item[1] for name, item in latest.items() if name != provider} if round_ > 0 else None
            prompt = build_member_prompt(provider, context, round_, run["omitted_keys"], own, others)
            if lost.is_set():
                raise ProviderSuperseded("council turn lease lost during context preparation")
            result = self.daemon.providers[provider].run_structured(
                worktree=str(worktree), prompt=prompt, schema_json=verdict_schema_json(),
                model=member.model, effort=member.effort, timeout_seconds=self.config.council.timeout_seconds,
                run_dir=run_dir, is_superseded=lost.is_set, file_prefix=file_prefix,
                additional_dirs=[entry["path"] for entry in related_context],
            )
            self.log_usage(run, provider, "council_member", run_dir, file_prefix, "provider_completed",
                           result.usage, round_=round_)
            usage_logged = True
            verdict = validate_verdict(result.final_message)
            if self.state.save_verdict(run["id"], round_, provider, token, verdict):
                LOG.info("council verdict saved run=%s round=%s provider=%s", run["id"], round_, provider)
            else:
                LOG.info("council turn no longer accepts a verdict run=%s round=%s provider=%s", run["id"], round_, provider)
        except ProviderSuperseded as exc:
            LOG.info("council turn stopped run=%s round=%s provider=%s reason=%s", run["id"], round_, provider, exc)
            self.state.release_turn(run["id"], round_, provider, token)
        except Exception as exc:
            if not usage_logged and Path(run_dir).exists():
                self.log_usage(run, provider, "council_member", run_dir, file_prefix, "failed", None,
                               round_=round_, error=str(exc))
            cooldown = getattr(exc, "cooldown_seconds", None) if isinstance(exc, ProviderError) else None
            LOG.warning("council turn failed run=%s round=%s provider=%s error=%s", run["id"], round_, provider, exc)
            if cooldown:
                self.daemon.state.mark_provider_cooldown(provider, str(exc), cooldown,
                                                         exc.provider_status or PROVIDER_COOLDOWN_STATUS)
                self.state.fail_or_wait_for_cooldown(run["id"], round_, provider, str(exc),
                                                     self.config.queue.max_provider_recovery_seconds, token=token)
            else:
                self.state.turn_failed(run["id"], round_, provider, token, str(exc),
                                       getattr(exc, "retryable", True), self.config.queue.max_attempts,
                                       self.config.queue.retry_backoff_seconds,
                                       self.config.queue.max_provider_recovery_seconds)
        finally:
            for related_mirror, related_worktree in reversed(related):
                try:
                    git.remove_worktree(related_mirror, related_worktree)
                except Exception as exc:
                    LOG.warning("failed to remove related repository worktree path=%s error=%s", related_worktree, exc)
            if mirror is not None and worktree is not None:
                try:
                    git.remove_worktree(mirror, worktree)
                except Exception as exc:
                    LOG.warning("failed to remove worktree path=%s error=%s", worktree, exc)
            self.daemon._release_provider_slot(provider)
            stop.set()
            heartbeat_thread.join()

    def _related_context(self, pr: PullRequest, name: str, related: list) -> List[Dict[str, str]]:
        git = self.daemon.git
        repository_configs = self.daemon.repository_configs
        context = []
        for slug in getattr(repository_configs.get(pr.repo_slug), "related_repositories", ()):
            related_config = repository_configs[slug]
            related_mirror = git.ensure_mirror(pr.workspace, slug, related_config.clone_url)
            ref, commit = git.resolve_context_revision(related_mirror, getattr(related_config, "context_ref", None))
            related_worktree = git.create_context_worktree(related_mirror, pr.workspace, pr.repo_slug, slug, commit, name)
            related.append((related_mirror, related_worktree))
            context.append({"slug": slug, "ref": ref, "commit": commit, "path": str(related_worktree)})
        return context

    def log_usage(self, run: dict, provider: str, kind: str, run_dir: str, file_prefix: str, status: str,
                  usage: Optional[dict], round_: Optional[int] = None, error: Optional[str] = None) -> None:
        from .daemon import _append_provider_usage_log_entry

        logs = {"stdout": str(Path(run_dir) / "{}-stdout.log".format(file_prefix)),
                "stderr": str(Path(run_dir) / "{}-stderr.log".format(file_prefix))}
        if usage is None:
            final = read_text(Path(run_dir) / "{}-final-message.json".format(file_prefix)) if provider == "codex" else ""
            usage = parse_provider_usage(provider, read_text(Path(logs["stdout"])), read_text(Path(logs["stderr"])), final)
        entry = {
            "timestamp": utcnow(), "kind": kind, "provider": provider, "workspace": run["workspace"],
            "repo": run["repo_slug"], "pr": run["pr_id"], "commit": run["snapshot"]["source_commit_hash"],
            "council_run": run["id"], "status": status, "raw_provider_logs": logs,
        }
        if round_ is not None:
            entry["round"] = round_
        if usage is not None:
            entry["usage"] = usage
        if error:
            entry["error"] = error[:1000]
        _append_provider_usage_log_entry(self.config.service.state_dir, entry)
