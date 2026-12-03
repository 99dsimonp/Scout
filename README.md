# Scout

**Self-hosted AI code review for Bitbucket Cloud pull requests.**

Scout watches open PRs, checks out the exact commit under review, runs
[Codex](https://github.com/openai/codex) and/or [Claude Code](https://claude.com/claude-code)
headlessly, validates their findings against a strict JSON schema, and posts the
results back to Bitbucket.

- **Two output modes:** Code Insights reports with annotations, or native inline PR comments.
- **Multi-provider:** run Codex and Claude on the same PR; inline mode merges and deduplicates their findings.
- **Six review lenses:** correctness, security, tests, performance, best practices, and cross-repo compatibility.
- **Risk-aware fan-out:** reviewer count scales with PR risk and size.
- **Resilient:** retries, usage-limit cooldowns, and crash-safe publication backed by SQLite.
- **Locked down:** runs as a dedicated systemd user, with systemd credentials and read-only worktrees.

Behavior, invariants, and rationale live in [DESIGN.md](DESIGN.md).

---

## Contents

- [Install](#install)
- [Setup](#setup)
- [Configuration](#configuration)
- [Standards](#standards)
- [Output modes](#output-modes)
- [Operations](#operations)
- [Development](#development)

---

## Install

Scout ships as an RPM for Rocky Linux / Enterprise Linux 9 and 10.

```bash
# Build dependencies (CRB required; omit python3-tomli on EL10)
sudo dnf install -y dnf-plugins-core
sudo dnf config-manager --set-enabled crb
sudo dnf install -y rpm-build python3-devel pyproject-rpm-macros python3-wheel \
  python3-setuptools python3-tomli systemd-rpm-macros \
  git tar gzip openssh-clients shadow-utils systemd

# Build and install
mkdir -p ~/rpmbuild/SOURCES
git archive --format=tar.gz --prefix=scout-0.1.0/ \
  -o ~/rpmbuild/SOURCES/scout-0.1.0.tar.gz HEAD
rpmbuild -ba packaging/scout.spec
sudo dnf install -y ~/rpmbuild/RPMS/noarch/scout-0.1.0-4.el9.noarch.rpm
```

The package installs:

| Path | Purpose |
| --- | --- |
| `/usr/bin/scout` | The daemon and CLI |
| `/usr/bin/scout-setup` | First-time setup helper |
| `/etc/scout/config.toml` | Configuration (kept on upgrade) |
| `/etc/scout/review.schema.json` | Bundled review schema (replaced on upgrade) |
| `/usr/lib/systemd/system/scout.service` | systemd unit |

## Setup

`scout-setup` creates `/etc/scout`, `/var/lib/scout`, and `/var/log/scout`,
installs Bitbucket credentials as systemd credentials, and adds the repository
to the config. From a source checkout, use `scripts/setup.sh` with the same flags.

```bash
sudo scout-setup \
  --bitbucket-url https://bitbucket.org/my-workspace/my-repo/pull-requests/ \
  --bitbucket-username-file ./bitbucket_username \
  --bitbucket-api-key-file ./bitbucket_api_key
```

| Flag | Effect |
| --- | --- |
| `--bitbucket-url` | Repository or PR URL. Run setup again with another URL to add more repositories, or use `scout --add-repository` (see [Repositories](#repositories)). |
| `--bitbucket-oauth-client-id-file`<br>`--bitbucket-oauth-client-secret-file` | Use OAuth client credentials instead of username/API key. |
| `--bitbucket-ssh-key-file` | Install an existing SSH deploy key. Without one (dedicated-user mode), setup generates a key and prints the public key to add as a read-only access key. |
| `--logged-in-cli-current-user` | Run the service as your login user so it can reuse your existing Codex/Claude login. This is less isolated than the default dedicated `scout` user. |

Setup records absolute paths to the `codex` and `claude` binaries when it finds them.
If it doesn't, set `agents.<provider>.command` yourself, because systemd's `PATH` is minimal.

Then review the config and start the service:

```bash
sudo $EDITOR /etc/scout/config.toml
scout --config /etc/scout/config.toml --check-config
sudo systemctl enable --now scout
```

> [!NOTE]
> The packaged unit loads Basic Bitbucket credentials. If you configure OAuth or
> provider `auth_mode = "api"` by hand without `scout-setup`, add a drop-in:
>
> ```ini
> [Service]
> LoadCredential=
> LoadCredential=bitbucket_oauth_client_id:/etc/scout/secrets/bitbucket_oauth_client_id
> LoadCredential=bitbucket_oauth_client_secret:/etc/scout/secrets/bitbucket_oauth_client_secret
> LoadCredential=claude:/etc/scout/secrets/claude
> ```

## Configuration

See [`config/config.toml.example`](config/config.toml.example) for every option.

### Repositories

```toml
[[bitbucket.repositories]]
slug = "app"
clone_url = "git@bitbucket.org:my-workspace/app.git"
related_repositories = ["contracts"]       # read-only context for reviews
ignored_source_branches = ["^release/"]    # regexes
ignore_draft_pull_requests = true
# pr_ids = [123]                           # limit to specific PRs (testing)

[[bitbucket.repositories]]
slug = "contracts"
clone_url = "git@bitbucket.org:my-workspace/contracts.git"
review_enabled = false                     # context only, not polled
context_ref = "master"                     # defaults to the remote default branch
```

> [!WARNING]
> Scout sends the contents of related repositories to the AI provider, and
> excerpts can show up in PR comments. Only relate a repository if everyone who
> can read the primary repository's PRs may see its contents.
>
> Related repositories don't affect review identity. Bump
> `review.policy_version` after you change them if open PRs should be reviewed
> again.

To add a repository while the service runs, use the interactive command:

```bash
sudo scout --config /etc/scout/config.toml --add-repository
```

It asks for the repository URL or slug and the options above, then appends a
`[[bitbucket.repositories]]` block to the config. It does not change the
other text in the file. The running service finds the new repository at its
next poll, validates access, and starts to poll it. A restart is not
necessary. The Bitbucket credentials and the SSH key of the service must have
read access to the new repository. If the validation fails, the service logs
an error and tries again at the next poll.

The service applies only added repositories at runtime. Changes to existing
repositories or to other sections apply after a restart. The service logs a
warning when the file contains such changes.

### Jira ticket context

```toml
[jira]
base_url = "https://example.atlassian.net"   # Jira Cloud site, no path
# api_base_url = "https://api.atlassian.com/ex/jira/<cloud-id>"   # scoped tokens only
# auth = "basic"                             # or "oauth_client_credentials"
email_credential = "jira_email"              # systemd credential names
api_token_credential = "jira_api_token"
# oauth_client_id_credential = "jira_oauth_client_id"
# oauth_client_secret_credential = "jira_oauth_client_secret"
```

When this section is set, Scout finds Jira keys such as `ABC-123` in the PR
source branch name, the PR title, and the PR description, in this order. Scout
uses each key one time and uses at most 5 keys. A key is an upper-case word:
`abc-123` is not a key. Scout ignores encoding and hash names such as `UTF-8`
and `SHA-256`.

For each key, Scout reads the ticket summary, description, type, status, parent,
directly linked issues, and newest comments. It gives the tickets to the
reviewers as context about the intent of the change. The reviewers find which
ticket states the reason for the change. Scout limits the number of linked
issues and comments, the size of each text, and the total size. All Jira
requests of one review share a time limit of 30 seconds.

If Scout cannot read a ticket, it leaves out that ticket and continues with the
others. A key that Jira does not know (HTTP 404) is normal, because words in the
PR text can have the key shape. Scout logs it at INFO level. Scout logs other
failures (access denied, Jira not available) as warnings. A change to a ticket
does not start a new review. Without a `[jira]` section, Scout does not contact
Jira.

The account of Scout must be able to read the tickets. Give it only the scope
`read:jira-work` (read access to Jira work items). Three setups are possible:

- **Normal account with a classic API token:** set only `base_url`. Scout sends
  REST requests to the site.
- **Service account with a scoped API token:** Atlassian service accounts can
  only create scoped tokens, and a scoped token works only through the
  Atlassian API gateway. Set `api_base_url` to
  `https://api.atlassian.com/ex/jira/<cloud-id>`. The cloud ID is the `cloudId`
  value at `https://<site>.atlassian.net/_edge/tenant_info`. Keep `base_url` as
  the site URL, because Scout uses it for the ticket links.
- **Service account with OAuth 2.0 client credentials:** set
  `auth = "oauth_client_credentials"` and set `api_base_url` as for a scoped
  token. Scout gets an access token from `https://auth.atlassian.com/oauth/token`
  with the client ID and the client secret, and keeps it until 60 seconds
  before it expires.

The first two setups use HTTP Basic authentication with the account email and
the API token (`auth = "basic"`, the default). Scout reads only the credentials
of the selected `auth` mode. Add the credentials with a drop-in:

```ini
[Service]
LoadCredential=jira_email:/etc/scout/secrets/jira_email
LoadCredential=jira_api_token:/etc/scout/secrets/jira_api_token
```

For `auth = "oauth_client_credentials"`, use these credentials:

```ini
[Service]
LoadCredential=jira_oauth_client_id:/etc/scout/secrets/jira_oauth_client_id
LoadCredential=jira_oauth_client_secret:/etc/scout/secrets/jira_oauth_client_secret
```

> [!WARNING]
> Scout sends the ticket text to the AI provider. This includes comments,
> the parent, and linked issues. Excerpts can show up in PR comments. The PR
> author chooses the keys, so only configure Jira if everyone who can read the
> PRs may see every ticket that the Jira account can read.

### Providers

```toml
[agents]
providers = ["codex", "claude"]   # or the legacy single selector: strategy = "codex"

[agents.codex]
command = "codex"
model = "gpt-6.1-sol"
reasoning_effort = "medium"
fast_mode = true

[agents.claude]
enabled = true                    # Claude is disabled by default
auth_mode = "logged_in"           # or "api" (uses the `claude` systemd credential)
command = "claude"
model = "claude-opus-5-5"       # empty = CLI default
effort = "medium"
```

Each provider runs as its own job, and Scout never swaps one provider for
another. Claude is limited to read-only tools (`Task`, `Read`, `Grep`, `Glob`).
When a provider reports a usage-limit lockout, Scout pauses that provider for
five hours.

### Risk and reviewer sizing

Before each review, a small model rates the PR description's risk (failures
count as `medium`). Scout then picks the number of reviewers per lens:

| Risk | Reviewers per lens |
| --- | --- |
| `low` | 1 |
| `medium` | By changed LOC: 1 (≤150), 2 (≤600), 3 (≤1500), 4 (above) |
| `high` | Medium sizing plus `subagent_high_risk_bonus` |

The result is capped by `subagent_max_per_lens` and by `max_subagents / 6`. Each
provider needs `max_subagents` of at least 6. Codex allows 3 reviewers per lens
by default and Claude allows 1. You can override any sizing key under
`[agents.<provider>]`.

```toml
[review.risk]
provider = "codex"
model = "gpt-6.1-sol"
effort = "medium"
timeout_seconds = 120
```

## Standards

Put your coding standards in `.scout/standards/` of a reviewed repository, one
Markdown file for each standard. Only files directly in that directory count.
The file name without `.md` is the standard id. Scout gives the standards to the
reviewers, and each finding for a broken standard names it with a
`Standard: <id>` line.

```markdown
<!-- .scout/standards/error-handling.md -->
# Error handling

- Do not catch an exception and ignore it. Log it or raise it again.
- A function that changes state must roll back the change when it fails.
```

Scout reads the standards from the merge base, not from the PR. A PR that
changes a standard does not change the policy that reviews it. Scout skips a
file over 16 KiB, a file that is not UTF-8, a file with an id that is not a
simple name (letters, digits, `.`, `_`, `-`), and all files after the first 20.
It logs a warning for each skipped file.

> [!NOTE]
> Standards do not affect review identity. Bump `review.policy_version` after
> you change them if open PRs should be reviewed again.

## Output modes

### Code Insights reports (default)

Each provider publishes its own report (`scout-codex-v1`, `scout-claude-v1`) with
annotations on changed lines. Findings on removed (`OLD`) lines can't be shown
as annotations, so Scout drops them, except dead-code findings, which it posts
as PR comments instead.

```toml
[comments]
severities = ["CRITICAL"]   # also post these as native PR comments; [] disables
```

### Inline comments

```toml
[review]
output_mode = "inline_comments"

[review.request_comments]   # interprets "@scout" requests; also runs deduplication
provider = "codex"
model = "gpt-6.1-sol"
effort = "medium"

[review.deduplication]
enabled = true

[bitbucket]
bot_account_id = "{your-bot-account-uuid}"   # required for multi-provider
```

How inline mode works:

1. Every provider reviews the same frozen PR snapshot.
2. Once all providers finish, a selector merges overlapping findings. A finding
   that fully covers another replaces it, and partial overlaps are all kept.
3. Comments go out on changed `NEW` or `OLD` lines regardless of severity.
   Scout skips findings that an earlier Scout comment already reported.
4. If new commits arrive mid-review, findings are posted as regular PR comments
   that name the original commit.
5. Scout doesn't re-review on push. Mention `@scout` in a PR comment to request
   another round.

If a provider fails or stays in cooldown past
`queue.max_provider_recovery_seconds`, Scout publishes the results from the
providers that succeeded and lists the missing ones on the PR. If the selector
fails, Scout posts every finding without deduplication.

Scout feeds existing PR comments to reviewers as evidence. It suppresses a
repeated finding only when a developer's reply explicitly marks that issue out of
scope.

Matching and recovery rules are covered in
[docs/multi-provider-inline-review-design.md](docs/multi-provider-inline-review-design.md).

## Operations

### Upgrading

```bash
sudo systemctl stop scout
# Back up service.state_db (plus its -wal/-shm files) and /etc/scout/config.toml
sudo dnf upgrade -y /path/to/scout-<version>.rpm
sudo systemctl start scout
```

On startup, Scout migrates the database in place and puts interrupted jobs back
in the queue. Completed reviews stay completed, so an upgrade doesn't trigger new
reviews. You don't need to run `scout-setup` again.

> [!CAUTION]
> Never use `--reset-state-db` in production. It deletes all review history.

### CLI reference

| Command | Purpose |
| --- | --- |
| `scout --check-config` | Validate config without contacting Bitbucket or providers |
| `scout --once` | Run a single poll/review pass |
| `scout --add-repository` | Add a repository to the config interactively. The running service applies it at its next poll |
| `scout --usage-summary [--repo R] [--pr N]` | Summarize provider token and cost usage |
| `scout --list-unresolved-publications` | List inline comments whose delivery is uncertain |
| `scout --retry-publication ROUND_ID` | Retry delivery without rerunning providers |
| `scout --resolve-publication ID --expected-version V --outcome published --comment-id N` | Record that a comment did post |
| `scout --resolve-publication ID --expected-version V --outcome absent` | Record that a comment did not post |

Every command takes `--config /etc/scout/config.toml`.

### Logs and retention

| File | Contents |
| --- | --- |
| `state_dir/review-log.jsonl` | One audit record per validated review: provider, PR, commit, counts, and token usage |
| `state_dir/provider-usage.jsonl` | One record per provider attempt, written even if the review later fails |
| `state_dir/runs/` | Raw provider stdout and stderr |

These files are kept for `service.retention_days` (default 7, maximum 7). Saved
review snapshots stay in SQLite until their job is removed, which lets delayed
publication retries reuse the original review. Scout prunes state for closed PRs
on later polls.

## Development

```bash
PYTHONPATH=src python3 -m unittest discover -s tests
PYTHONPATH=src python3 -m scout --config config/config.toml.example --check-config
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for conventions.

## License

Apache License 2.0. See [LICENSE](LICENSE).
