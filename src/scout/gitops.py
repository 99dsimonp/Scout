from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import threading
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

from .jira import format_ticket_artifact
from .models import PullRequest
from .review_plan import count_changed_lines

LOG = logging.getLogger(__name__)
DEFAULT_GIT_TIMEOUT_SECONDS = 600
STANDARDS_DIR = ".scout/standards"
MAX_STANDARDS = 20
MAX_STANDARD_BYTES = 16384
_STANDARD_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def _review_comments(comments: List[Dict[str, object]]) -> List[Dict[str, object]]:
    records = []
    for comment in comments:
        record = {
            field: comment[field]
            for field in ("id", "created_on", "updated_on", "deleted")
            if field in comment
        }
        for field, keys in (
            ("parent", ("id",)),
            ("user", ("account_id", "uuid", "nickname", "username", "display_name")),
            ("inline", ("path", "from", "to")),
        ):
            value = comment.get(field)
            if isinstance(value, dict):
                record[field] = {key: value[key] for key in keys if key in value}
        # Keep deleted roots as tombstones so live replies retain their parent,
        # but deleted text cannot be evidence for suppressing a finding.
        if comment.get("deleted") is not True:
            content = comment.get("content")
            if isinstance(content, dict) and isinstance(content.get("raw"), str):
                record["content"] = {"raw": content["raw"]}
        records.append(record)
    return sorted(records, key=lambda record: (str(record.get("created_on", "")), str(record.get("id", ""))))


class GitError(RuntimeError):
    pass


class GitManager:
    def __init__(
        self,
        state_dir: str,
        ssh_key_path: Optional[str] = None,
        git_timeout_seconds: int = DEFAULT_GIT_TIMEOUT_SECONDS,
    ):
        self.state_dir = Path(state_dir)
        self.repos_dir = self.state_dir / "repos"
        self.worktrees_dir = self.state_dir / "worktrees"
        self.ssh_key_path = ssh_key_path
        self.git_timeout_seconds = git_timeout_seconds
        self._mirror_locks: Dict[Path, threading.Lock] = {}
        self._mirror_locks_guard = threading.Lock()

    def ensure_mirror(self, workspace: str, repo_slug: str, clone_url: str) -> Path:
        mirror = self.repos_dir / workspace / "{}.git".format(repo_slug)
        mirror.parent.mkdir(parents=True, exist_ok=True)
        with self._mirror_lock(mirror):
            self._refresh_local_clone(clone_url)
            if mirror.exists():
                self._git(["-C", str(mirror), "fetch", "--prune", "origin"])
            else:
                self._git(["clone", "--mirror", clone_url, str(mirror)])
        return mirror

    def validate_clone_url(self, clone_url: str) -> None:
        self._git(["ls-remote", "--heads", clone_url])

    def create_worktree(self, mirror: Path, pr: PullRequest, suffix: Optional[str] = None) -> Path:
        short_commit = pr.source_commit_hash[:12]
        worktree_name = "pr-{}-{}".format(pr.pr_id, short_commit)
        if suffix:
            worktree_name = "{}-{}".format(worktree_name, suffix)
        worktree = self.worktrees_dir / pr.workspace / pr.repo_slug / worktree_name
        with self._mirror_lock(mirror):
            if worktree.exists():
                self._remove_worktree_unlocked(mirror, worktree)
            worktree.parent.mkdir(parents=True, exist_ok=True)
            try:
                self._git(["-C", str(mirror), "worktree", "add", "--detach", str(worktree), pr.source_commit_hash])
            except Exception:
                self._remove_worktree_unlocked(mirror, worktree)
                raise
        return worktree

    def resolve_context_revision(self, mirror: Path, context_ref: Optional[str] = None) -> Tuple[str, str]:
        if context_ref:
            candidates = [context_ref]
            if not context_ref.startswith("refs/"):
                candidates = ["refs/heads/{}".format(context_ref), context_ref]
            for candidate in candidates:
                result = self._run_git(
                    ["-C", str(mirror), "rev-parse", "--verify", "{}^{{commit}}".format(candidate)]
                )
                if result.returncode == 0:
                    return context_ref, result.stdout.strip()
            raise GitError("related repository ref not found: {}".format(context_ref))

        remote_head = self._git_capture(
            ["-C", str(mirror), "ls-remote", "--symref", "origin", "HEAD"]
        )
        default_ref = None
        for line in remote_head.splitlines():
            if line.startswith("ref: ") and line.endswith("\tHEAD"):
                default_ref = line[5:].split("\t", 1)[0]
                break
        if default_ref is None:
            raise GitError("could not resolve related repository remote default branch")
        commit = self._git_capture(
            ["-C", str(mirror), "rev-parse", "--verify", "{}^{{commit}}".format(default_ref)]
        ).strip()
        return default_ref, commit

    def create_context_worktree(
        self,
        mirror: Path,
        workspace: str,
        primary_repo_slug: str,
        repo_slug: str,
        commit: str,
        job_id: int,
    ) -> Path:
        worktree = (
            self.worktrees_dir
            / workspace
            / primary_repo_slug
            / "context-job-{}".format(job_id)
            / "{}-{}".format(repo_slug, commit[:12])
        )
        with self._mirror_lock(mirror):
            if worktree.exists():
                self._remove_worktree_unlocked(mirror, worktree)
            worktree.parent.mkdir(parents=True, exist_ok=True)
            try:
                self._git(["-C", str(mirror), "worktree", "add", "--detach", str(worktree), commit])
                self._make_readonly(worktree)
            except Exception:
                self._remove_worktree_unlocked(mirror, worktree)
                raise
        return worktree

    def resolve_review_snapshot(self, mirror: Path, pr: PullRequest) -> PullRequest:
        destination = self._git_capture([
            "-C", str(mirror), "rev-parse", "--verify",
            "{}^{{commit}}".format(pr.destination_commit_hash or pr.destination_branch),
        ]).strip()
        merge_base = self._git_capture([
            "-C", str(mirror), "merge-base", pr.source_commit_hash, destination,
        ]).strip()
        return replace(pr, destination_commit_hash=destination, merge_base_hash=merge_base)

    def line_unchanged(self, workspace: str, repo_slug: str, path: str, line: int,
                       old_commit: str, new_commit: str) -> bool:
        """Whether line `line` of `path` at `old_commit` survives unedited at `new_commit`.

        Reads the existing mirror without fetching; a missing commit or path raises GitError.
        """
        mirror = self.repos_dir / workspace / "{}.git".format(repo_slug)
        lines = self._git_capture(["-C", str(mirror), "cat-file", "blob", "{}:{}".format(old_commit, path)])
        if not 1 <= line <= len(lines.splitlines()):
            return False
        diff = self._git_capture([
            "-C", str(mirror), "diff", "--no-ext-diff", "--no-color", "--no-renames", "-U0",
            old_commit, new_commit, "--", path,
        ])
        for header in re.finditer(r"(?m)^@@ -(\d+)(?:,(\d+))? ", diff):
            start, count = int(header.group(1)), int(header.group(2) or 1)
            if start <= line < start + count:
                return False
        return True

    def prepare_context(
        self,
        mirror: Path,
        worktree: Path,
        pr: PullRequest,
        related_repositories: Optional[List[Dict[str, str]]] = None,
        pull_request_comments: Optional[List[Dict[str, object]]] = None,
        jira_tickets: Optional[List[Dict[str, object]]] = None,
    ) -> Dict[str, object]:
        base_ref = pr.destination_commit_hash or pr.destination_branch
        merge_base = getattr(pr, "merge_base_hash", None) or self._git_capture(["-C", str(worktree), "merge-base", "HEAD", base_ref]).strip()
        diff = self._git_capture(
            [
                "-C",
                str(worktree),
                "diff",
                "--no-color",
                "--no-ext-diff",
                "--no-textconv",
                "--submodule=short",
                "--ignore-submodules=none",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                "{}..HEAD".format(merge_base),
            ]
        )
        files = self._git_capture(["-C", str(worktree), "diff", "--name-only", "{}..HEAD".format(merge_base)])
        changed_lines = count_changed_lines(diff)
        context_dir = worktree / ".scout-review"
        context_dir.mkdir(parents=True, exist_ok=True)
        context: Dict[str, object] = {
            "workspace": pr.workspace,
            "repo_slug": pr.repo_slug,
            "pr_id": str(pr.pr_id),
            "title": pr.title,
            "description": pr.description,
            "source_branch": pr.source_branch,
            "source_commit": pr.source_commit_hash,
            "target_branch": pr.destination_branch,
            "target_commit": pr.destination_commit_hash or "",
            "merge_base": merge_base,
            "changed_lines": str(changed_lines),
            "diff_path": str(context_dir / "diff.patch"),
            "files_path": str(context_dir / "files.txt"),
            "comments_path": str(context_dir / "comments.json"),
            "related_repositories": list(related_repositories or []),
            "standards": self._write_standards(mirror, pr, merge_base, context_dir / "standards"),
        }
        if jira_tickets:
            context["jira_keys"] = [ticket["key"] for ticket in jira_tickets]
            context["jira_tickets_path"] = str(context_dir / "jira_tickets.json")
            (context_dir / "jira_tickets.json").write_text(format_ticket_artifact(jira_tickets), encoding="utf-8")
        context["context_path"] = str(context_dir / "context.json")
        (context_dir / "context.json").write_text(json.dumps(context, indent=2, sort_keys=True), encoding="utf-8")
        (context_dir / "diff.patch").write_text(diff, encoding="utf-8")
        (context_dir / "files.txt").write_text(files, encoding="utf-8")
        (context_dir / "comments.json").write_text(
            json.dumps(_review_comments(pull_request_comments or []), indent=2, sort_keys=True),
            encoding="utf-8",
        )
        self._make_readonly(worktree)
        return context

    def _write_standards(
        self, mirror: Path, pr: PullRequest, merge_base: str, standards_dir: Path,
    ) -> List[Dict[str, str]]:
        # Read the merge base, not the PR head: a PR must not change the policy that reviews it.
        listing = self._git_capture(
            ["-C", str(mirror), "ls-tree", "-l", "-z", merge_base, "--", STANDARDS_DIR + "/"]
        )
        entries = []
        for entry in listing.split("\0"):
            if entry:
                meta, path = entry.split("\t", 1)
                entries.append((path, meta.split()))
        standards: List[Dict[str, str]] = []
        for path, (mode, object_type, object_id, size) in sorted(entries):
            name = path[len(STANDARDS_DIR) + 1:]
            if object_type == "tree" or not name.endswith(".md"):
                continue
            standard_id = name[: -len(".md")]
            if mode not in ("100644", "100755"):
                reason = "not a regular file"
            elif not _STANDARD_ID.fullmatch(standard_id):
                reason = "name is not a simple name"
            elif int(size) > MAX_STANDARD_BYTES:
                reason = "larger than {} bytes".format(MAX_STANDARD_BYTES)
            elif len(standards) >= MAX_STANDARDS:
                reason = "more than {} standards".format(MAX_STANDARDS)
            else:
                blob = self._git_capture_bytes(["-C", str(mirror), "cat-file", "blob", object_id])
                try:
                    blob.decode("utf-8")
                except UnicodeDecodeError:
                    reason = "not UTF-8"
                else:
                    standards_dir.mkdir(parents=True, exist_ok=True)
                    copy = standards_dir / name
                    copy.write_bytes(blob)
                    standards.append({"id": standard_id, "path": str(copy)})
                    continue
            LOG.warning(
                "skipped repository standard repo=%s pr=%s commit=%s path=%s reason=%s",
                pr.repo_slug, pr.pr_id, merge_base, path, reason,
            )
        return standards

    def remove_worktree(self, mirror: Path, worktree: Path) -> None:
        with self._mirror_lock(mirror):
            self._remove_worktree_unlocked(mirror, worktree)

    def _remove_worktree_unlocked(self, mirror: Path, worktree: Path) -> None:
        try:
            if worktree.exists():
                self._make_writable(worktree)
            self._git(["-C", str(mirror), "worktree", "remove", "--force", str(worktree)])
        except Exception:
            shutil.rmtree(worktree, ignore_errors=True)
            try:
                self._git(["-C", str(mirror), "worktree", "prune"])
            except GitError:
                pass
        if worktree.parent.name.startswith("context-job-"):
            try:
                worktree.parent.rmdir()
            except OSError:
                pass

    def _git(self, args: list) -> None:
        result = self._run_git(args)
        if result.returncode != 0:
            raise GitError(result.stderr.strip() or "git command failed")

    def _git_capture(self, args: list) -> str:
        result = self._run_git(args)
        if result.returncode != 0:
            raise GitError(result.stderr.strip() or "git command failed")
        return result.stdout

    def _git_capture_bytes(self, args: list) -> bytes:
        result = self._run_git(args, binary=True)
        if result.returncode != 0:
            raise GitError(result.stderr.decode("utf-8", errors="replace").strip() or "git command failed")
        return result.stdout

    def _refresh_local_clone(self, clone_url: str) -> None:
        source = Path(clone_url)
        if not source.exists():
            return
        result = self._run_git(["-C", str(source), "rev-parse", "--git-dir"])
        if result.returncode != 0:
            return
        origin = self._run_git(["-C", str(source), "config", "--get", "remote.origin.url"])
        if origin.returncode == 0 and origin.stdout.strip():
            self._git(["-C", str(source), "fetch", "--prune", "origin"])

    @contextmanager
    def _mirror_lock(self, mirror: Path) -> Iterator[None]:
        lock_path = self._mirror_lock_path(mirror)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        thread_lock = self._mirror_thread_lock(lock_path)
        with thread_lock:
            with lock_path.open("w", encoding="utf-8") as lock_file:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def _mirror_lock_path(self, mirror: Path) -> Path:
        digest = hashlib.sha256(str(Path(mirror).resolve()).encode("utf-8")).hexdigest()
        return self.state_dir / "locks" / "{}.lock".format(digest)

    def _mirror_thread_lock(self, lock_path: Path) -> threading.Lock:
        with self._mirror_locks_guard:
            lock = self._mirror_locks.get(lock_path)
            if lock is None:
                lock = threading.Lock()
                self._mirror_locks[lock_path] = lock
            return lock

    def _run_git(self, args: list, binary: bool = False) -> subprocess.CompletedProcess:
        decoding = {} if binary else {"text": True, "errors": "replace"}
        try:
            return subprocess.run(
                ["git", "-c", "filter.lfs.smudge=", "-c", "filter.lfs.required=false"] + args,
                env=self._env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=self.git_timeout_seconds,
                **decoding,
            )
        except subprocess.TimeoutExpired as exc:
            raise GitError(
                "git command timed out after {} seconds".format(self.git_timeout_seconds)
            ) from exc

    def _env(self) -> Dict[str, str]:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/local/bin"),
            "GIT_LFS_SKIP_SMUDGE": "1",
        }
        if self.ssh_key_path:
            env["GIT_SSH_COMMAND"] = (
                "ssh -i {} -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new".format(self.ssh_key_path)
            )
        else:
            env["GIT_SSH_COMMAND"] = "ssh -o StrictHostKeyChecking=accept-new"
        return env

    def _make_readonly(self, path: Path) -> None:
        for root, dirs, files in os.walk(path):
            for dirname in dirs:
                self._chmod_if_regular(Path(root) / dirname, stat.S_IREAD | stat.S_IEXEC)
            for filename in files:
                self._chmod_if_regular(Path(root) / filename, stat.S_IREAD)
        self._chmod_if_regular(path, stat.S_IREAD | stat.S_IEXEC)

    def _make_writable(self, path: Path) -> None:
        for root, dirs, files in os.walk(path):
            for dirname in dirs:
                self._chmod_if_regular(Path(root) / dirname, stat.S_IREAD | stat.S_IWRITE | stat.S_IEXEC)
            for filename in files:
                self._chmod_if_regular(Path(root) / filename, stat.S_IREAD | stat.S_IWRITE)
        self._chmod_if_regular(path, stat.S_IREAD | stat.S_IWRITE | stat.S_IEXEC)

    def _chmod_if_regular(self, path: Path, mode: int) -> None:
        try:
            if path.is_symlink():
                return
            os.chmod(path, mode)
        except FileNotFoundError:
            return
