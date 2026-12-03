"""Durable council runs, member turns, and the publication intent of each run.

Every ownership check and state change is one short SQLite transaction.
Callers do provider and HTTP calls after the transaction ends.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Tuple

from .council import round_decision
from .models import PullRequest

ACTIVE = ("debating", "ready_to_publish", "publishing")
PUBLISHABLE = ("ready_to_publish", "publishing")
# Bitbucket and inline intents share this marker format.
MARKER_TEMPLATE = "<!-- scout-publication:{} -->"


def utcnow() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _after(now: str, seconds: int) -> str:
    return (datetime.fromisoformat(now) + timedelta(seconds=seconds)).isoformat()


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def council_marker(run_id: str) -> str:
    return MARKER_TEMPLATE.format(hashlib.sha256(("council:" + run_id).encode("utf-8")).hexdigest())


class CouncilState:
    def __init__(self, store):
        self.store = store

    def initialize(self, conn) -> None:
        conn.executescript("""
            create table if not exists council_settings (key text primary key, value text not null);
            create table if not exists council_runs (
              id text primary key, workspace text not null, repo_slug text not null, pr_id integer not null,
              snapshot text not null, jira_keys text not null, tickets text not null, omitted_keys text not null,
              trigger text not null, members text not null, chair text not null,
              max_rounds integer not null, current_round integer not null default 0,
              status text not null, version integer not null default 0,
              lease_token text, leased_until text, retry_after text, attempts integer not null default 0,
              error text, final_kind text, final_body text, marker text not null,
              post_status text, post_attempts integer not null default 0, last_post_at text,
              comment_id text, author_id text, created_at text not null, updated_at text not null
            );
            create index if not exists council_runs_pr on council_runs(workspace,repo_slug,pr_id);
            create unique index if not exists council_runs_initial
              on council_runs(workspace,repo_slug,pr_id) where trigger='initial';
            create table if not exists council_turns (
              run_id text not null, round integer not null, provider text not null,
              status text not null default 'pending', verdict text, error text,
              attempts integer not null default 0, lease_token text, leased_until text,
              retry_after text, recovery_deadline_at text, completed_at text,
              primary key(run_id,round,provider)
            );
            create table if not exists council_ticket_failures (
              workspace text not null, repo_slug text not null, pr_id integer not null,
              attempts integer not null, updated_at text not null,
              primary key(workspace,repo_slug,pr_id)
            );
        """)

    def record_enabled_at(self) -> str:
        """Return when the council was first enabled; the first call records it."""
        with self.store.connect() as conn:
            conn.execute("insert or ignore into council_settings(key,value) values('enabled_at',?)", (utcnow(),))
            return conn.execute("select value from council_settings where key='enabled_at'").fetchone()[0]

    def clear_enabled_at(self) -> None:
        with self.store.connect() as conn:
            conn.execute("delete from council_settings where key='enabled_at'")

    def _run(self, conn, row) -> Optional[dict]:
        if row is None:
            return None
        run = dict(row)
        run["snapshot"] = json.loads(run["snapshot"])
        for key in ("jira_keys", "tickets", "omitted_keys", "members"):
            run[key] = json.loads(run[key])
        run["turns"] = [dict(item, verdict=json.loads(item["verdict"]) if item["verdict"] else None)
                        for item in conn.execute("select * from council_turns where run_id=? order by round,provider",
                                                 (run["id"],))]
        return run

    def get_run(self, run_id: str) -> Optional[dict]:
        with self.store.connect() as conn:
            return self._run(conn, conn.execute("select * from council_runs where id=?", (run_id,)).fetchone())

    def list_runs(self, statuses=None, workspace=None, repo_slug=None, pr_id=None) -> List[dict]:
        clauses, params = [], []
        for key, value in (("workspace", workspace), ("repo_slug", repo_slug), ("pr_id", pr_id)):
            if value is not None:
                clauses.append(key + "=?")
                params.append(value)
        if statuses is not None:
            clauses.append("status in ({})".format(",".join("?" for _ in statuses) or "null"))
            params.extend(statuses)
        sql = "select * from council_runs" + (" where " + " and ".join(clauses) if clauses else "")
        with self.store.connect() as conn:
            return [self._run(conn, row) for row in conn.execute(sql + " order by created_at,id", params).fetchall()]

    def has_run(self, pr: PullRequest) -> bool:
        with self.store.connect() as conn:
            return conn.execute("select 1 from council_runs where workspace=? and repo_slug=? and pr_id=?",
                                (pr.workspace, pr.repo_slug, pr.pr_id)).fetchone() is not None

    def has_active_run(self, pr: PullRequest) -> bool:
        with self.store.connect() as conn:
            return self._active(conn, (pr.workspace, pr.repo_slug, pr.pr_id))

    @staticmethod
    def _active(conn, scope) -> bool:
        return conn.execute("""select 1 from council_runs where workspace=? and repo_slug=? and pr_id=?
            and status in ('debating','ready_to_publish','publishing')""", scope).fetchone() is not None

    def create_run(self, pr: PullRequest, members: Sequence[str], chair: str, max_rounds: int, trigger: str,
                   jira_keys: Sequence[str] = (), tickets: Sequence[dict] = (), omitted_keys: Sequence[str] = (),
                   no_ticket: bool = False, request_comment: Optional[Tuple[str, str]] = None) -> Optional[dict]:
        """Create a run and its round-0 turns, or a no-ticket notice, in one transaction.

        A request comment is recorded as processed in the same transaction, also
        when an active run makes Scout ignore the request.
        """
        now, run_id = utcnow(), uuid.uuid4().hex
        scope = (pr.workspace, pr.repo_slug, pr.pr_id)
        with self.store.connect() as conn:
            conn.execute("begin immediate")
            if conn.execute("select 1 from repositories where workspace=? and repo_slug=? and enabled=0",
                            scope[:2]).fetchone():
                return None
            if request_comment is not None:
                if conn.execute("""select 1 from processed_pr_comments where workspace=? and repo_slug=?
                        and pr_id=? and comment_id=? and updated_on=?""",
                        (*scope, str(request_comment[0]), request_comment[1])).fetchone():
                    return None
                conn.execute("""insert into processed_pr_comments(workspace,repo_slug,pr_id,comment_id,updated_on,
                    review_requested,processed_at) values(?,?,?,?,?,0,?)""",
                    (*scope, str(request_comment[0]), request_comment[1], now))
            # Any earlier run, also a requested one, satisfies the one initial run of a PR.
            if trigger == "initial" and conn.execute("""select 1 from council_runs where workspace=? and repo_slug=?
                    and pr_id=?""", scope).fetchone():
                return None
            if self._active(conn, scope):
                return None
            conn.execute("delete from council_ticket_failures where workspace=? and repo_slug=? and pr_id=?", scope)
            conn.execute("""insert into council_runs(id,workspace,repo_slug,pr_id,snapshot,jira_keys,tickets,
                omitted_keys,trigger,members,chair,max_rounds,status,final_kind,marker,created_at,updated_at)
                values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (run_id, *scope, _json(asdict(pr)), _json(list(jira_keys)), _json(list(tickets)),
                 _json(list(omitted_keys)), trigger, _json(list(members)), chair, max_rounds,
                 "ready_to_publish" if no_ticket else "debating", "no_ticket" if no_ticket else None,
                 council_marker(run_id), now, now))
            if not no_ticket:
                for provider in members:
                    conn.execute("insert into council_turns(run_id,round,provider) values(?,0,?)", (run_id, provider))
            return self._run(conn, conn.execute("select * from council_runs where id=?", (run_id,)).fetchone())

    def record_ticket_failure(self, pr: PullRequest) -> int:
        """Count one transient Jira failure for the PR and return the total."""
        with self.store.connect() as conn:
            conn.execute("""insert into council_ticket_failures(workspace,repo_slug,pr_id,attempts,updated_at)
                values(?,?,?,1,?) on conflict(workspace,repo_slug,pr_id) do update set
                attempts=attempts+1,updated_at=excluded.updated_at""", (pr.workspace, pr.repo_slug, pr.pr_id, utcnow()))
            return conn.execute("""select attempts from council_ticket_failures where workspace=? and repo_slug=?
                and pr_id=?""", (pr.workspace, pr.repo_slug, pr.pr_id)).fetchone()[0]

    # Member turns.

    def runnable_turns(self) -> List[dict]:
        now = utcnow()
        with self.store.connect() as conn:
            return [dict(row) for row in conn.execute("""select t.run_id,t.round,t.provider from council_turns t
                join council_runs r on r.id=t.run_id where r.status='debating' and t.round=r.current_round
                and ((t.status='pending' and (t.retry_after is null or t.retry_after<=?))
                     or (t.status='running' and t.leased_until<=?))
                order by r.created_at,r.id,t.provider""", (now, now)).fetchall()]

    def claim_turn(self, run_id: str, round_: int, provider: str, lease_seconds: int,
                   max_attempts: int) -> Optional[str]:
        """Lease a turn. A turn whose attempts are used up fails instead, so a turn that
        crashed the daemon at each attempt cannot hold the debate open for ever."""
        now, token = utcnow(), uuid.uuid4().hex
        with self.store.connect() as conn:
            conn.execute("begin immediate")
            if conn.execute("""select 1 from council_turns where run_id=? and round=? and provider=?
                    and status in ('pending','running') and attempts>=?""",
                    (run_id, round_, provider, max_attempts)).fetchone():
                self._fail_turn(conn, run_id, round_, provider, "attempts exhausted", now)
                return None
            changed = conn.execute("""update council_turns set status='running',lease_token=?,leased_until=?,
                attempts=attempts+1 where run_id=? and round=? and provider=?
                and ((status='pending' and (retry_after is null or retry_after<=?)) or (status='running' and leased_until<=?))
                and exists(select 1 from council_runs r where r.id=run_id and r.status='debating' and r.current_round=?)""",
                (token, _after(now, lease_seconds), run_id, round_, provider, now, now, round_)).rowcount
            return token if changed else None

    def renew_turn(self, run_id: str, round_: int, provider: str, token: str, lease_seconds: int) -> bool:
        now = utcnow()
        with self.store.connect() as conn:
            return conn.execute("""update council_turns set leased_until=? where run_id=? and round=? and provider=?
                and status='running' and lease_token=? and leased_until>?""",
                (_after(now, lease_seconds), run_id, round_, provider, token, now)).rowcount == 1

    def release_turn(self, run_id: str, round_: int, provider: str, token: str) -> None:
        with self.store.connect() as conn:
            conn.execute("""update council_turns set status='pending',lease_token=null,leased_until=null
                where run_id=? and round=? and provider=? and status='running' and lease_token=?""",
                (run_id, round_, provider, token))

    def save_verdict(self, run_id: str, round_: int, provider: str, token: str, verdict: dict) -> bool:
        now = utcnow()
        with self.store.connect() as conn:
            conn.execute("begin immediate")
            turn = conn.execute("""select t.* from council_turns t join council_runs r on r.id=t.run_id
                where t.run_id=? and t.round=? and t.provider=? and t.status='running' and t.lease_token=?
                and t.leased_until>? and r.status='debating' and r.current_round=t.round""",
                (run_id, round_, provider, token, now)).fetchone()
            if turn is None:
                return False
            if turn["recovery_deadline_at"] is not None and turn["recovery_deadline_at"] <= now:
                self._fail_turn(conn, run_id, round_, provider, "provider_recovery_expired", now)
                return False
            conn.execute("""update council_turns set status='succeeded',verdict=?,error=null,lease_token=null,
                leased_until=null,completed_at=? where run_id=? and round=? and provider=?""",
                (_json(verdict), now, run_id, round_, provider))
            self._close_round(conn, run_id, now)
            return True

    def turn_failed(self, run_id: str, round_: int, provider: str, token: str, error: str, retryable: bool,
                    max_attempts: int, backoff_seconds: int, recovery_seconds: int) -> bool:
        """Retry the turn later, or fail it. Returns True when the turn failed for good."""
        now = utcnow()
        with self.store.connect() as conn:
            conn.execute("begin immediate")
            turn = conn.execute("""select * from council_turns where run_id=? and round=? and provider=?
                and status='running' and lease_token=?""", (run_id, round_, provider, token)).fetchone()
            if turn is None:
                return False
            if not retryable or turn["attempts"] >= max_attempts:
                return self._fail_turn(conn, run_id, round_, provider, error[:2000], now)
            conn.execute("""update council_turns set status='pending',lease_token=null,leased_until=null,error=?,
                retry_after=?,recovery_deadline_at=coalesce(recovery_deadline_at,?)
                where run_id=? and round=? and provider=?""",
                (error[:2000], _after(now, backoff_seconds), _after(now, recovery_seconds), run_id, round_, provider))
            return False

    def fail_or_wait_for_cooldown(self, run_id: str, round_: int, provider: str, reason: str,
                                  recovery_seconds: int, token: Optional[str] = None) -> bool:
        """Fail a cooled-down member when another member succeeded or can still run in this round.

        The last member that can give a verdict waits within its recovery
        deadline instead. Returns True when the turn failed.
        """
        now = utcnow()
        with self.store.connect() as conn:
            conn.execute("begin immediate")
            owner = "status='running' and lease_token=?" if token else "status='pending'"
            if conn.execute("select 1 from council_turns where run_id=? and round=? and provider=? and " + owner,
                            (run_id, round_, provider, *((token,) if token else ()))).fetchone() is None:
                return False
            other = conn.execute("""select 1 from council_turns t where t.run_id=? and t.round=? and t.provider!=?
                and (t.status='succeeded' or (t.status in ('pending','running') and not exists
                (select 1 from provider_state s where s.provider=t.provider and s.cooldown_until>?)))""",
                (run_id, round_, provider, now)).fetchone()
            if other:
                return self._fail_turn(conn, run_id, round_, provider, reason[:2000], now)
            # A cooldown wait gives back the attempt of this claim, as review cooldowns do.
            conn.execute("""update council_turns set status='pending',lease_token=null,leased_until=null,
                attempts=max(attempts-?,0),recovery_deadline_at=coalesce(recovery_deadline_at,?)
                where run_id=? and round=? and provider=?""",
                (1 if token else 0, _after(now, recovery_seconds), run_id, round_, provider))
            return False

    def fail_turn(self, run_id: str, round_: int, provider: str, reason: str) -> bool:
        with self.store.connect() as conn:
            conn.execute("begin immediate")
            return self._fail_turn(conn, run_id, round_, provider, reason, utcnow())

    def expire_recovery(self) -> int:
        now = utcnow()
        with self.store.connect() as conn:
            conn.execute("begin immediate")
            rows = conn.execute("""select t.run_id,t.round,t.provider from council_turns t join council_runs r
                on r.id=t.run_id where t.status='pending' and t.recovery_deadline_at<=? and r.status='debating'""",
                (now,)).fetchall()
            return sum(self._fail_turn(conn, row["run_id"], row["round"], row["provider"],
                                       "provider_recovery_expired", now) for row in rows)

    def _fail_turn(self, conn, run_id, round_, provider, reason, now) -> bool:
        changed = conn.execute("""update council_turns set status='failed',error=?,lease_token=null,leased_until=null,
            completed_at=? where run_id=? and round=? and provider=? and status in ('pending','running')
            and exists(select 1 from council_runs where id=? and status='debating')""",
            (reason, now, run_id, round_, provider, run_id)).rowcount
        if changed:
            self._close_round(conn, run_id, now)
        return bool(changed)

    @staticmethod
    def _latest(conn, run_id) -> Dict[str, Tuple[int, dict]]:
        latest = {}
        for row in conn.execute("""select provider,round,verdict from council_turns where run_id=?
                and status='succeeded' order by round""", (run_id,)):
            latest[row["provider"]] = (row["round"], json.loads(row["verdict"]))
        return latest

    def _close_round(self, conn, run_id, now) -> None:
        run = conn.execute("select * from council_runs where id=? and status='debating'", (run_id,)).fetchone()
        if run is None:
            return
        round_ = run["current_round"]
        turns = conn.execute("select provider,status from council_turns where run_id=? and round=?",
                             (run_id, round_)).fetchall()
        if any(turn["status"] in ("pending", "running") for turn in turns):
            return
        succeeded = sorted(turn["provider"] for turn in turns if turn["status"] == "succeeded")
        latest = {name: item[1] for name, item in self._latest(conn, run_id).items()}
        decision = round_decision(round_, run["max_rounds"], succeeded, latest)
        if decision == "failed":
            conn.execute("""update council_runs set status='failed',error='No member gave a verdict in round 0',
                version=version+1,updated_at=? where id=?""", (now, run_id))
        elif decision == "publish":
            conn.execute("update council_runs set status='ready_to_publish',version=version+1,updated_at=? where id=?",
                         (now, run_id))
        else:
            for provider in succeeded:
                conn.execute("insert into council_turns(run_id,round,provider) values(?,?,?)",
                             (run_id, round_ + 1, provider))
            conn.execute("""update council_runs set current_round=current_round+1,version=version+1,updated_at=?
                where id=?""", (now, run_id))

    def latest_verdicts(self, run_id: str) -> Dict[str, Tuple[int, dict]]:
        with self.store.connect() as conn:
            return self._latest(conn, run_id)

    # Publication. The intent fields follow the rules of inline publication
    # intents: ready -> sending -> published | unknown, and unknown -> ready
    # only after a complete negative lookup that began after the settle time.

    def publishable_runs(self) -> List[dict]:
        now = utcnow()
        with self.store.connect() as conn:
            return [self._run(conn, row) for row in conn.execute("""select * from council_runs
                where status in ('ready_to_publish','publishing') and (lease_token is null or leased_until<=?)
                and (retry_after is null or retry_after<=?) order by created_at,id""", (now, now)).fetchall()]

    def claim_publication(self, run_id: str, lease_seconds: int) -> Optional[dict]:
        now, token = utcnow(), uuid.uuid4().hex
        with self.store.connect() as conn:
            conn.execute("begin immediate")
            changed = conn.execute("""update council_runs set lease_token=?,leased_until=?,version=version+1,updated_at=?
                where id=? and status in ('ready_to_publish','publishing') and (lease_token is null or leased_until<=?)
                and (retry_after is null or retry_after<=?)""",
                (token, _after(now, lease_seconds), now, run_id, now, now)).rowcount
            if not changed:
                return None
            return self._run(conn, conn.execute("select * from council_runs where id=?", (run_id,)).fetchone())

    def renew_publication(self, run_id: str, token: str, lease_seconds: int) -> bool:
        now = utcnow()
        with self.store.connect() as conn:
            return conn.execute("""update council_runs set leased_until=? where id=? and lease_token=?
                and leased_until>? and status in ('ready_to_publish','publishing')""",
                (_after(now, lease_seconds), run_id, token, now)).rowcount == 1

    def release_publication(self, run_id: str, token: str, backoff_seconds: int = 0, error: Optional[str] = None) -> bool:
        now = utcnow()
        with self.store.connect() as conn:
            return conn.execute("""update council_runs set lease_token=null,leased_until=null,retry_after=?,
                error=coalesce(?,error),version=version+1,updated_at=? where id=? and lease_token=?""",
                (_after(now, backoff_seconds) if backoff_seconds else None, error, now, run_id, token)).rowcount == 1

    def save_final(self, run_id: str, token: str, kind: str, body: str) -> bool:
        """Save the final comment text once. A saved text is never replaced."""
        now = utcnow()
        with self.store.connect() as conn:
            return conn.execute("""update council_runs set final_kind=?,final_body=?,post_status='ready',
                status='publishing',version=version+1,updated_at=? where id=? and lease_token=? and leased_until>?
                and status='ready_to_publish' and final_body is null""",
                (kind, body, now, run_id, token, now)).rowcount == 1

    def mark_sending(self, run_id: str, token: str) -> bool:
        now = utcnow()
        with self.store.connect() as conn:
            return conn.execute("""update council_runs set post_status='sending',post_attempts=post_attempts+1,
                last_post_at=?,version=version+1,updated_at=? where id=? and lease_token=? and leased_until>?
                and status='publishing' and post_status='ready'""", (now, now, run_id, token, now)).rowcount == 1

    def mark_post_unknown(self, run_id: str, error: str) -> bool:
        with self.store.connect() as conn:
            return conn.execute("""update council_runs set post_status='unknown',error=?,version=version+1,updated_at=?
                where id=? and post_status='sending'""", (error[:2000], utcnow(), run_id)).rowcount == 1

    def mark_published(self, run_id: str, comment_id: str, author_id: Optional[str], error: Optional[str] = None) -> bool:
        now = utcnow()
        with self.store.connect() as conn:
            return conn.execute("""update council_runs set post_status='published',comment_id=?,author_id=?,error=?,
                status=case when status in ('publishing','publication_failed') then 'completed' else status end,
                lease_token=null,leased_until=null,version=version+1,updated_at=?
                where id=? and post_status in ('sending','unknown')""",
                (str(comment_id), author_id, error, now, run_id)).rowcount == 1

    def post_ready_after_lookup(self, run_id: str, token: str) -> bool:
        now = utcnow()
        with self.store.connect() as conn:
            return conn.execute("""update council_runs set post_status='ready',version=version+1,updated_at=?
                where id=? and lease_token=? and leased_until>? and status='publishing' and post_status='unknown'""",
                (now, run_id, token, now)).rowcount == 1

    def publication_failed(self, run_id: str, token: str, error: str) -> bool:
        now = utcnow()
        with self.store.connect() as conn:
            return conn.execute("""update council_runs set status='publication_failed',error=?,lease_token=null,
                leased_until=null,version=version+1,updated_at=? where id=? and lease_token=?
                and status in ('ready_to_publish','publishing')""", (error[:2000], now, run_id, token)).rowcount == 1

    def cancel_run(self, run_id: str, reason: str) -> bool:
        """Stop a run. An unsent comment is never sent; an uncertain POST stays unknown."""
        now = utcnow()
        with self.store.connect() as conn:
            conn.execute("begin immediate")
            changed = conn.execute("""update council_runs set status='cancelled',error=?,lease_token=null,
                leased_until=null,post_status=case when post_status='sending' then 'unknown' else post_status end,
                version=version+1,updated_at=? where id=? and status in ('debating','ready_to_publish','publishing')""",
                (reason, now, run_id)).rowcount
            if changed:
                conn.execute("""update council_turns set status='cancelled',lease_token=null,leased_until=null
                    where run_id=? and status in ('pending','running')""", (run_id,))
            return bool(changed)

    def list_publication_failed(self) -> List[dict]:
        with self.store.connect() as conn:
            return [dict(row) for row in conn.execute("""select id,workspace,repo_slug,pr_id,final_kind,marker,
                post_status,post_attempts,last_post_at,error from council_runs where status='publication_failed'
                order by created_at,id""").fetchall()]

    # Hooks into StateStore.

    @staticmethod
    def recover(conn, now: str) -> None:
        conn.execute("""update council_runs set lease_token=null,leased_until=null,updated_at=?
            where lease_token is not null""", (now,))
        conn.execute("""update council_runs set post_status='unknown',version=version+1,updated_at=?
            where post_status='sending'""", (now,))
        conn.execute("""update council_turns set status='pending',lease_token=null,leased_until=null
            where status='running'""")

    @staticmethod
    def prune_closed(conn, workspace: str, repo_slug: str, open_filter: str, params: tuple, now: str) -> None:
        """Delete council rows of closed PRs. A run that a worker still holds stays until the next poll."""
        busy = """exists(select 1 from council_runs b where b.workspace=council_runs.workspace
            and b.repo_slug=council_runs.repo_slug and b.pr_id=council_runs.pr_id and (b.leased_until>?
            or exists(select 1 from council_turns t where t.run_id=b.id and t.status='running' and t.leased_until>?)))"""
        conn.execute("""delete from council_turns where run_id in (select id from council_runs where workspace=?
            and repo_slug=? and {} and not {})""".format(open_filter, busy), (workspace, repo_slug, *params, now, now))
        conn.execute("delete from council_runs where workspace=? and repo_slug=? and {} and not {}".format(
            open_filter, busy), (workspace, repo_slug, *params, now, now))
        conn.execute("delete from council_ticket_failures where workspace=? and repo_slug=? and {}".format(open_filter),
                     (workspace, repo_slug, *params))
