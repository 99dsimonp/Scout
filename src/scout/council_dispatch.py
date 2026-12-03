"""Dispatch council member turns and publication on the daemon's shared worker pool."""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .bitbucket import BitbucketError
from .council import (
    build_chair_prompt,
    build_member_prompt,
    chair_schema_json,
    outcome_kind,
    render_comment,
    render_no_ticket,
    validate_chair_comment,
    validate_verdict,
    verdict_schema_json,
)
from .inline_publisher import author_ids
from .models import PullRequest
from .provider import PROVIDER_COOLDOWN_STATUS, ProviderError, ProviderSuperseded, read_text
from .state import utcnow
from .usage import parse_provider_usage

LOG = logging.getLogger(__name__)


def _keep_lease(stop: threading.Event, lost: threading.Event, lease_seconds: int, renew) -> None:
    """Renew a lease until `stop`. Any failure sets `lost`, so the worker stops its call."""
    while not stop.wait(min(30, lease_seconds / 3)):
        try:
            renewed = renew()
        except Exception:
            LOG.exception("council lease renewal failed")
            renewed = False
        if not renewed:
            lost.set()
            return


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
        if self.schedule_publication(pool, futures):
            return True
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
                token = self.state.claim_turn(*key, self.lease_seconds(), self.config.queue.max_attempts)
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

    def schedule_publication(self, pool, futures) -> bool:
        active = {item.get("council_run") for item in futures.values() if isinstance(item, dict)}
        for run in self.state.publishable_runs():
            if run["id"] in active:
                continue
            chair = None
            if run["final_body"] is None and run["final_kind"] != "no_ticket" and self._chair_usable(run["chair"]):
                # A busy chair is a healthy wait; a chair in cooldown gets the template at once.
                if not self.daemon._acquire_provider_slot(run["chair"], blocking=False):
                    continue
                chair = run["chair"]
            dispatched = False
            try:
                claimed = self.state.claim_publication(run["id"], self.lease_seconds())
                if claimed is None:
                    continue
                future = pool.submit(self.run_publication, claimed, chair)
                futures[future] = {"id": None, "provider": chair or "", "council_run": run["id"],
                                   "pr": (run["workspace"], run["repo_slug"], run["pr_id"])}
                dispatched = True
                return True
            finally:
                if chair and not dispatched:
                    self.daemon._release_provider_slot(chair)
        return False

    def _chair_usable(self, chair: str) -> bool:
        return (chair in self.daemon.providers and chair in self.config.council.members
                and self.daemon.state.get_active_provider_cooldown(chair) is None)

    def run_publication(self, run: dict, chair: Optional[str]) -> None:
        """Save the final text once, then deliver it through the run's publication intent."""
        token = run["lease_token"]
        lease_seconds = self.lease_seconds()
        stop, lost = threading.Event(), threading.Event()

        def check():
            if lost.is_set() or not self.state.renew_publication(run["id"], token, lease_seconds):
                lost.set()
                raise ProviderSuperseded("council publication lease lost")

        def heartbeat():
            _keep_lease(stop, lost, lease_seconds, lambda: self.state.renew_publication(run["id"], token, lease_seconds))

        heartbeat_thread = threading.Thread(target=heartbeat, name="council-publication-{}".format(run["id"][:12]), daemon=True)
        heartbeat_thread.start()
        try:
            if run["final_body"] is None:
                if not self._eligible(run, token):
                    return
                try:
                    kind, body = self._compose(run, chair, lost)
                finally:
                    if chair:
                        self.daemon._release_provider_slot(chair)
                        chair = None
                check()
                if not self.state.save_final(run["id"], token, kind, body):
                    self.state.release_publication(run["id"], token)
                    return
                run = self.state.get_run(run["id"])
            self._deliver(run, token, check)
        except ProviderSuperseded as exc:
            LOG.info("council publication stopped run=%s reason=%s", run["id"], exc)
        except Exception as exc:
            LOG.warning("council publication failed run=%s error=%s", run["id"], exc)
            self.state.release_publication(run["id"], token, self.config.queue.publication_retry_backoff_seconds, str(exc))
        finally:
            if chair:
                self.daemon._release_provider_slot(chair)
            stop.set()
            heartbeat_thread.join()

    def _eligible(self, run: dict, token: str) -> bool:
        pr = self.daemon.bitbucket.get_pull_request(run["repo_slug"], run["pr_id"])
        if self.daemon._council_pr_eligible(pr):
            return True
        if pr.state == "OPEN" and self.daemon._council_pr_eligible(replace(pr, is_draft=False)):
            # A draft can become ready again, so the run waits and keeps its one-time trigger.
            LOG.info("council publication waits while the PR is a draft run=%s pr=%s", run["id"], run["pr_id"])
            self.state.release_publication(run["id"], token, self.config.queue.publication_retry_backoff_seconds)
            return False
        LOG.info("council run cancelled because the PR is not eligible run=%s pr=%s", run["id"], run["pr_id"])
        self.state.cancel_run(run["id"], "PR is no longer eligible")
        return False

    def _compose(self, run: dict, chair: Optional[str], lost: threading.Event) -> Tuple[str, str]:
        if run["final_kind"] == "no_ticket":
            return "no_ticket", render_no_ticket(run["members"], run["omitted_keys"], run["marker"])
        latest = self.state.latest_verdicts(run["id"])
        kind = outcome_kind({name: item[1] for name, item in latest.items()})
        chair_text = None
        if chair:
            try:
                chair_text = self._chair_text(run, chair, kind, latest, lost)
            except ProviderSuperseded:
                raise
            except Exception as exc:
                LOG.warning("council chair failed; Scout uses the template run=%s chair=%s error=%s", run["id"], chair, exc)
                cooldown = getattr(exc, "cooldown_seconds", None) if isinstance(exc, ProviderError) else None
                if cooldown:
                    self.daemon.state.mark_provider_cooldown(chair, str(exc), cooldown,
                                                             exc.provider_status or PROVIDER_COOLDOWN_STATUS)
        return kind, render_comment(kind, run["members"], latest, run["current_round"], run["jira_keys"],
                                    run["omitted_keys"], run["marker"], chair_text=chair_text)

    def _chair_text(self, run: dict, chair: str, kind: str, latest: dict, lost: threading.Event) -> str:
        member = self.config.council.members[chair]
        run_dir = str(Path(self.config.service.state_dir) / "runs" / "council" / run["id"] / "chair")
        file_prefix = "{}-chair".format(chair)
        try:
            result = self.daemon.providers[chair].run_structured(
                worktree=None, prompt=build_chair_prompt(kind, {name: item[1] for name, item in latest.items()}),
                schema_json=chair_schema_json(), model=member.model, effort=member.effort,
                timeout_seconds=self.config.council.timeout_seconds, run_dir=run_dir,
                is_superseded=lost.is_set, file_prefix=file_prefix,
            )
        except Exception as exc:
            if Path(run_dir).exists():
                self.log_usage(run, chair, "council_chair", run_dir, file_prefix, "failed", None, error=str(exc))
            raise
        self.log_usage(run, chair, "council_chair", run_dir, file_prefix, "provider_completed", result.usage)
        return validate_chair_comment(result.final_message)

    def _deliver(self, run: dict, token: str, check) -> None:
        queue = self.config.queue
        if run["post_status"] in ("sending", "unknown"):
            if run["post_status"] == "sending":
                # This worker holds the lease, so no local POST is in flight.
                self.state.mark_post_unknown(run["id"], "POST outcome unknown after an interruption")
            lookup_started_at = time.time()
            comments = self.daemon.bitbucket.list_pull_request_comments(run["repo_slug"], run["pr_id"], before_request=check)
            trusted = self.daemon._own_identities()
            matches = sorted((c for c in comments if run["marker"] in (c.get("content") or {}).get("raw", "")
                              and author_ids(c) & trusted), key=lambda c: c["id"])
            if matches:
                if len(matches) > 1:
                    LOG.error("council run %s has several remote comments %s", run["id"], [c["id"] for c in matches])
                ids = author_ids(matches[0])
                self.state.mark_published(run["id"], matches[0]["id"], sorted(ids)[0],
                                          "multiple_remote_comments" if len(matches) > 1 else None)
                return
            # Earlier pages can miss a POST even when the lookup ends after the
            # settle time; only a lookup that began after it permits a resend.
            last_post = datetime.fromisoformat(run["last_post_at"]).timestamp() if run["last_post_at"] else 0
            if lookup_started_at - last_post < queue.publication_settle_seconds:
                self.state.release_publication(run["id"], token, queue.publication_settle_seconds)
                return
            if run["post_attempts"] >= queue.publication_max_attempts:
                self.state.publication_failed(run["id"], token, "POST outcome unknown after the last attempt")
                return
            LOG.warning("best-effort resend of council run %s after a complete negative lookup; "
                        "a delayed original POST can give a duplicate", run["id"])
            if not self.state.post_ready_after_lookup(run["id"], token):
                return
            run = self.state.get_run(run["id"])
        if run["post_status"] != "ready":
            self.state.release_publication(run["id"], token)
            return
        if not self._eligible(run, token):
            return
        if run["post_attempts"] >= queue.publication_max_attempts:
            self.state.publication_failed(run["id"], token, "publication attempts exhausted")
            return
        check()
        if not self.state.mark_sending(run["id"], token):
            return
        try:
            response = self.daemon.bitbucket.publish_pull_request_comment(
                run["repo_slug"], run["pr_id"], run["final_body"], before_request=check)
            if not response or not isinstance(response.get("id"), int):
                raise BitbucketError("Comment POST response missing created comment ID", retryable=True)
        except Exception as exc:
            self.state.mark_post_unknown(run["id"], str(exc))
            LOG.warning("council run %s has an unknown POST outcome: %s", run["id"], exc)
            self.state.release_publication(run["id"], token, queue.publication_settle_seconds)
            return
        identities = author_ids(response)
        mismatch = not identities & self.daemon._current_identities()
        self.state.mark_published(run["id"], response["id"], sorted(identities)[0] if identities else None,
                                  "post_author_mismatch" if mismatch else None)
        if mismatch:
            LOG.error("council comment %s was created by an unexpected author", response["id"])
        LOG.info("council comment published run=%s pr=%s comment=%s", run["id"], run["pr_id"], response["id"])

    def run_turn(self, run: dict, round_: int, provider: str, token: str) -> None:
        """Run one member turn. The caller reserved the provider slot; this task releases it."""
        lease_seconds = self.lease_seconds()
        stop, lost = threading.Event(), threading.Event()

        def heartbeat():
            _keep_lease(stop, lost, lease_seconds,
                        lambda: self.state.renew_turn(run["id"], round_, provider, token, lease_seconds))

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
