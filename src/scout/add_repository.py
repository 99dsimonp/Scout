from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path
from typing import Callable, Collection, List, Optional

from .config import parse_config_bytes

_BITBUCKET_URL_PREFIXES = ("https://bitbucket.org/", "http://bitbucket.org/", "git@bitbucket.org:")
_SLUG_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_TOML_ESCAPES = {'"': '\\"', "\\": "\\\\", "\b": "\\b", "\t": "\\t", "\n": "\\n", "\f": "\\f", "\r": "\\r"}


class _InvalidAnswer(ValueError):
    pass


def add_repository(
    config_path: str,
    ask: Callable[[str], str] = input,
    say: Callable[[str], None] = print,
) -> int:
    path = Path(os.path.realpath(config_path))
    original = path.read_bytes()
    config = parse_config_bytes(original)
    workspace = config.bitbucket.workspace
    configured = [repo.slug for repo in config.bitbucket.repositories]
    try:
        block = _ask_repository_block(ask, say, workspace, configured)
    except (EOFError, KeyboardInterrupt):
        say("")
        say("Stopped. The configuration did not change.")
        return 1
    separator = b"" if not original or original.endswith(b"\n") else b"\n"
    updated = original + separator + block.encode("utf-8")
    try:
        parse_config_bytes(updated)
    except ValueError as exc:
        say("The new configuration is not valid, so Scout did not write it: {}".format(exc))
        return 1
    _replace_file(path, updated)
    say("Added this repository to {}:".format(path))
    say(block.strip("\n"))
    say("")
    say("The running Scout service applies the new repository at its next poll. A restart is not necessary.")
    say("The Bitbucket credentials and the SSH key of the service must have read access to the new repository.")
    return 0


def _ask_repository_block(
    ask: Callable[[str], str],
    say: Callable[[str], None],
    workspace: str,
    configured: List[str],
) -> str:
    slug = _ask(ask, say, "Bitbucket repository URL or slug: ",
                lambda answer: _parse_repository(answer, workspace, configured))
    default_clone_url = "git@bitbucket.org:{}/{}.git".format(workspace, slug)
    clone_url = _ask(ask, say, "Clone URL [{}]: ".format(default_clone_url),
                     lambda answer: answer or default_clone_url)
    review_enabled = _ask(ask, say, "Review pull requests of this repository? [Y/n]: ",
                          lambda answer: _parse_bool(answer, True))
    related = _ask(ask, say, "Related repositories, comma-separated (Enter for none): ",
                   lambda answer: _parse_related(answer, configured))
    ignore_drafts = _ask(ask, say, "Ignore draft pull requests? [y/N]: ",
                         lambda answer: _parse_bool(answer, False))
    ignored_sources = _ask_patterns(ask, say, "Ignored source branch regex (Enter to finish): ")
    ignored_targets = _ask_patterns(ask, say, "Ignored target branch regex (Enter to finish): ")
    context_ref = _ask(ask, say, "Context ref when other repositories use this one (Enter for the remote default branch): ",
                       _parse_context_ref)

    lines = ["", "[[bitbucket.repositories]]", "slug = " + _toml_string(slug), "clone_url = " + _toml_string(clone_url)]
    if not review_enabled:
        lines.append("review_enabled = false")
    if related:
        lines.append("related_repositories = " + _toml_list(related))
    if ignore_drafts:
        lines.append("ignore_draft_pull_requests = true")
    if ignored_sources:
        lines.append("ignored_source_branches = " + _toml_list(ignored_sources))
    if ignored_targets:
        lines.append("ignored_target_branches = " + _toml_list(ignored_targets))
    if context_ref is not None:
        lines.append("context_ref = " + _toml_string(context_ref))
    return "\n".join(lines) + "\n"


def _ask(ask, say, prompt: str, parse: Callable[[str], object]):
    while True:
        try:
            return parse(ask(prompt).strip())
        except _InvalidAnswer as exc:
            say("Not valid: {}".format(exc))


def _ask_patterns(ask, say, prompt: str) -> List[str]:
    patterns: List[str] = []
    while True:
        pattern = _ask(ask, say, prompt, _parse_pattern)
        if pattern is None:
            return patterns
        patterns.append(pattern)


def _parse_repository(answer: str, workspace: str, configured: Collection[str]) -> str:
    if not answer:
        raise _InvalidAnswer("type a Bitbucket repository URL or a repository slug")
    for prefix in _BITBUCKET_URL_PREFIXES:
        if answer.startswith(prefix):
            path = answer[len(prefix):].split("?", 1)[0].split("#", 1)[0].lstrip("/")
            parts = path.split("/")
            if len(parts) < 2 or not parts[0] or not parts[1]:
                raise _InvalidAnswer("the URL does not contain a workspace and a repository")
            if parts[0] != workspace:
                raise _InvalidAnswer(
                    "the URL is in workspace {}, but the configuration uses workspace {}".format(parts[0], workspace)
                )
            slug = parts[1]
            if slug.endswith(".git"):
                slug = slug[: -len(".git")]
            break
    else:
        slug = answer
    if not _SLUG_PATTERN.fullmatch(slug):
        raise _InvalidAnswer("{} is not a bitbucket.org URL or a repository slug".format(answer))
    if slug in configured:
        raise _InvalidAnswer("repository {} is already in the configuration".format(slug))
    return slug


def _parse_bool(answer: str, default: bool) -> bool:
    value = answer.lower()
    if not value:
        return default
    if value in ("y", "yes"):
        return True
    if value in ("n", "no"):
        return False
    raise _InvalidAnswer("type y or n")


def _parse_related(answer: str, configured: Collection[str]) -> List[str]:
    related: List[str] = []
    for item in (part.strip() for part in answer.split(",")):
        if not item:
            continue
        if item not in configured:
            raise _InvalidAnswer("repository {} is not in the configuration".format(item))
        if item in related:
            raise _InvalidAnswer("repository {} occurs more than one time".format(item))
        related.append(item)
    return related


def _parse_pattern(answer: str) -> Optional[str]:
    if not answer:
        return None
    try:
        re.compile(answer)
    except re.error as exc:
        raise _InvalidAnswer("{} is not a valid regex: {}".format(answer, exc))
    return answer


def _parse_context_ref(answer: str) -> Optional[str]:
    if not answer:
        return None
    if answer.startswith("-"):
        raise _InvalidAnswer("a git ref cannot start with '-'")
    return answer


def _toml_string(value: str) -> str:
    escaped = []
    for char in value:
        if char in _TOML_ESCAPES:
            escaped.append(_TOML_ESCAPES[char])
        elif ord(char) < 0x20 or ord(char) == 0x7F:
            escaped.append("\\u{:04X}".format(ord(char)))
        else:
            escaped.append(char)
    return '"{}"'.format("".join(escaped))


def _toml_list(values: List[str]) -> str:
    return "[{}]".format(", ".join(_toml_string(value) for value in values))


def _replace_file(path: Path, data: bytes) -> None:
    original = path.stat()
    fd, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=".{}.".format(path.name), suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, original.st_mode & 0o7777)
        created = os.stat(temporary)
        if (created.st_uid, created.st_gid) != (original.st_uid, original.st_gid):
            os.chown(temporary, original.st_uid, original.st_gid)
        os.replace(temporary, str(path))
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
