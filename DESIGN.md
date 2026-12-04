# Scout Design

## Summary

Scout is a self-hosted Linux service that reviews Bitbucket Cloud pull requests
with agentic CLI tools. v1 supports selecting Codex, Claude, or both in one
daemon process. It polls configured repositories for open pull requests, checks out
changed PR commits locally, runs AI reviewers against readonly worktrees,
validates strict JSON output, and publishes the results back to Bitbucket Cloud
as provider-specific Code Insights reports and annotations.

The v1 target is a Rocky Linux 9 compatible RPM installed with `dnf` or `yum`.
Scout runs as a systemd service with no public HTTP endpoint. Webhook ingestion,
multi-node operation, provider credential pools, and account rotation are
deferred.

The project name is Scout. The main daemon should use Scout naming consistently:

- Binary: `scout`
- Service: `scout.service`
- Config directory: `/etc/scout/`
- State directory: `/var/lib/scout/`
- Report ID prefix: `scout`

## Goals

- Detect open Bitbucket Cloud pull requests for configured repositories.
- Determine which PR commits require review.
- Maintain local git mirrors and detached worktrees.
- Run selected provider CLIs in headless mode.
- Require structured JSON output and validate it before publishing.
- Publish deterministic Bitbucket Code Insights reports and annotations.
- Run as a local systemd service under a dedicated user.
- Package as an RPM for Rocky Linux 9 / Enterprise Linux 9 compatible systems.
- Keep secrets out of the main configuration file and out of agent environments
  unless specifically required by that provider.

## Non-Goals for v1

- Public webhook endpoint.
- Web UI or API server. The one exception is the read-only MCP diagnostics
  server (see "MCP Diagnostics Server").
- Multi-node scheduling.
- Credential/account rotation.
- Quota bypassing through user account pools.
- Full hostile-repository sandboxing.
- Synthesizing a new consensus finding from multiple providers. Inline mode
  selects among original findings instead.

The reviewed repositories and Bitbucket workspace are assumed to be trusted by
the service operator. Scout should still use readonly checkouts, minimal
subprocess environments, timeouts, and credential separation as operational
hygiene.

## Architecture

Scout v1 is a single Python daemon:

```text
Bitbucket Cloud
      |
      | poll open PRs
      v
scout
      |
      | state and queue
      v
SQLite
      |
      | checkout PR commit
      v
local git mirror + readonly worktree
      |
      | run selected provider CLI(s)
      v
Codex or Claude CLI
      |
      | strict JSON
      v
schema validation
      |
      | report + annotations
      v
Bitbucket Code Insights
```

The daemon owns all privileged responsibilities:

- Poll Bitbucket Cloud.
- Maintain SQLite state.
- Queue review jobs.
- Manage git mirrors and worktrees.
- Invoke provider CLIs.
- Validate agent output.
- Publish reports and annotations.
- Apply retries, cooldowns, and timeouts.

The daemon should not expose an HTTP listener in v1. The optional MCP
diagnostics server is a separate process.

## Future Webhook Service

A future webhook receiver may be added as a separate service:

- Service: `scout-webhook.service`
- Receives Bitbucket webhook events.
- Verifies authenticity.
- Deduplicates events.
- Writes queue entries into the same state database or future queue backend.

The webhook service should not hold agent credentials, publish reports, or check
out repositories. Keeping it separate limits the blast radius of the
internet-facing component.

## Language and Runtime

Python 3.9 is the v1 implementation baseline. This matches Rocky Linux 9 and
keeps the first RPM target aligned with the oldest supported deployment OS.

The current implementation intentionally keeps runtime dependencies small:

- Standard-library `urllib.request` for Bitbucket API calls.
- Standard-library `sqlite3` for local state.
- Standard-library `concurrent.futures.ThreadPoolExecutor` for bounded worker
  concurrency.
- Standard-library `logging` for service logs.
- Manual schema validation in `scout.schema` plus provider-side schema flags
  where supported.
- `tomli` for TOML parsing on Python 3.9. Python 3.11+ uses `tomllib`.
- Standard-library HTTP and form helpers for Bitbucket Basic and OAuth
  client-credentials authentication.

Scout should prefer boring service behavior over framework complexity. A simple
daemon loop with explicit poll, lease, review, publish, and cleanup phases is
enough for v1.

## RPM and Linux Packaging

The v1 packaging baseline is native RPM packaging for Rocky Linux 9 /
Enterprise Linux 9 compatible systems.

Build recommendations:

- Build in an EL9 target environment, preferably with `mock`.
- Publish an EL9 RPM first.
- Treat Rocky/Enterprise Linux 10 as a separate future build target.
- Do not build on EL10 and assume the resulting RPM is installable on EL9.

Recommended installed layout:

```text
/usr/bin/scout
/usr/lib/python3.X/site-packages/scout/
/etc/scout/config.toml
/etc/scout/review.schema.json
/usr/lib/systemd/system/scout.service
/var/lib/scout/
/var/lib/scout/state.db
/var/lib/scout/repos/
/var/lib/scout/worktrees/
/var/lib/scout/agents/
```

Logs should go to journald by default. A dedicated `/var/log/scout/` directory is
optional and should only be used if file logs are explicitly configured.

The RPM treats `/etc/scout/config.toml` as operator configuration and preserves
it across upgrades. The bundled `/etc/scout/review.schema.json` is versioned
program data and must be replaced on upgrade; leaving an older schema would make
new reviewer categories fail provider-side validation. `scout-setup` likewise
refreshes the default schema from the packaged copy while leaving an explicitly
selected custom schema path unchanged.

The RPM should install the systemd unit but should not start the service
automatically. Expected operator flow:

```bash
sudo dnf install scout
sudo scout-setup \
  --bitbucket-url https://bitbucket.org/my-workspace/my-repo/pull-requests/ \
  --bitbucket-username-file ./bitbucket_username \
  --bitbucket-api-key-file ./bitbucket_api_key
sudo vi /etc/scout/config.toml
sudo systemctl enable --now scout.service
```

`scout-setup` accepts a Bitbucket Cloud repository or pull-request URL and uses
it to derive the workspace, repository slug, and SSH clone URL. Re-running setup
with another repository URL appends that repository when it is not already
configured, so multi-repository installs can be built up incrementally.

`scout-setup` should detect installed `codex` and `claude` CLIs on its PATH and
write absolute paths into `agents.codex.command` and `agents.claude.command`.
When practical, it should also read the service user's
`~/.codex/config.toml` and copy the Codex agent limit into
`agents.codex.max_subagents`; it should recognize Codex's `[agents] max_threads`
as well as Scout's `max_subagents`. Values below `10` should produce an
operator warning, and values below `6` must fail because Scout cannot schedule
all six required lenses. For the default dedicated
`scout` user, setup should create `/var/lib/scout/.ssh/id_ed25519` when absent,
print the public key, and instruct the operator to add it to Bitbucket as a
read-only repository or workspace access key.

### Packaging Alternatives

Native RPM dependencies are the default for v1 because they fit Enterprise Linux
operations and security update workflows. If Python dependency friction becomes
high, a future packaging profile may install a bundled Python environment under
`/usr/libexec/scout/`, but that should be a deliberate packaging variant rather
than the initial default.

Provider CLIs are user-selected external tools and should not be hard RPM
dependencies. Scout validates the configured CLI's presence at startup and, in
API auth mode, verifies that the configured provider credential is available.
Scout does not currently pin or enforce provider CLI versions.

## systemd Service

Scout should run as a dedicated service user:

- User: `scout`
- Group: `scout`

Example unit shape:

```ini
[Unit]
Description=Scout Bitbucket PR AI Review Service
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=scout
Group=scout
Environment=HOME=/var/lib/scout
ExecStartPre=/usr/bin/scout --config /etc/scout/config.toml --check-startup
ExecStart=/usr/bin/scout --config /etc/scout/config.toml
Restart=on-failure
RestartSec=10

StateDirectory=scout
ConfigurationDirectory=scout
LogsDirectory=scout

LoadCredential=bitbucket_username:/etc/scout/secrets/bitbucket_username
LoadCredential=bitbucket_api_key:/etc/scout/secrets/bitbucket_api_key
# Optional when git fetches use this deploy key:
# LoadCredential=bitbucket_ssh_key:/etc/scout/secrets/bitbucket_ssh_key

NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/scout /var/log/scout

[Install]
WantedBy=multi-user.target
```

The service should log structured events to stdout/stderr so journald can collect
them. Each review job log should include workspace, repository, PR ID, source
commit, provider, and job ID.

The usual production mode is the dedicated unprivileged `scout` user created by
the RPM. When a selected subscription CLI must reuse the installing user's
existing login state, setup may deliberately run the unit as that user and set
`ProtectHome=false`. That mode is less isolated and should be an explicit
operator choice.

Provider CLI paths are configurable through `agents.codex.command` and
`agents.claude.command`; use absolute paths when the CLI is installed outside
systemd's default `PATH`.

## Configuration

Configuration should be TOML and should not contain secrets.

Example:

```toml
[service]
retention_days = 7
state_db = "/var/lib/scout/state.db"
state_dir = "/var/lib/scout"
log_level = "INFO"

[bitbucket]
workspace = "my-workspace"
api_base_url = "https://api.bitbucket.org/2.0"
api_auth = "basic"
api_username_credential = "bitbucket_username"
api_key_credential = "bitbucket_api_key"

[[bitbucket.repositories]]
slug = "repo-a"
clone_url = "git@bitbucket.org:my-workspace/repo-a.git"
# Optional source branch ignore regexes.
# ignored_source_branches = ["^release/"]
# Optional draft PR filter.
# ignore_draft_pull_requests = true

[[bitbucket.repositories]]
slug = "repo-b"
clone_url = "git@bitbucket.org:my-workspace/repo-b.git"

[polling]
enabled = true
interval_seconds = 600

[queue]
max_parallel_reviews = 4
job_timeout_seconds = 1800
max_attempts = 3
retry_backoff_seconds = 300

[comments]
critical_enabled = true
# Empty disables severity-selected comments; dead-code warnings still post.
# Default is ["CRITICAL"].
severities = ["CRITICAL"]

[review]
policy_version = "v1"
schema_path = "/etc/scout/review.schema.json"
max_findings = 100
# Backward-compatible defaults for provider review sizing. Each provider can
# override these keys in its own [agents.<provider>] table.
subagent_small_loc_limit = 150
subagent_medium_loc_limit = 600
subagent_large_loc_limit = 1500
subagent_high_risk_bonus = 1
subagent_max_per_lens = 4

[agents]
# Legacy single-provider selector. Still valid by itself.
strategy = "codex"
# Optional multi-provider selector. When set, Scout queues one job per provider
# for each PR. Supported values are "codex" and "claude".
# providers = ["codex", "claude"]

[agents.codex]
enabled = true
auth_mode = "logged_in"
credential = "codex"
home_dir = "/var/lib/scout/agents/codex/main"
max_parallel = 2
timeout_seconds = 1800
command = "codex"
model = "gpt-6.1-sol"
reasoning_effort = "medium"
fast_mode = true
max_subagents = 18
subagent_small_loc_limit = 150
subagent_medium_loc_limit = 600
subagent_large_loc_limit = 1500
subagent_high_risk_bonus = 1
subagent_max_per_lens = 3

[agents.claude]
enabled = false
auth_mode = "logged_in"
credential = "claude"
home_dir = "/var/lib/scout/agents/claude/main"
max_parallel = 2
timeout_seconds = 1800
command = "claude"
model = "claude-opus-5-5"
effort = "medium"
max_subagents = 20
subagent_small_loc_limit = 150
subagent_medium_loc_limit = 600
subagent_large_loc_limit = 1500
subagent_high_risk_bonus = 1
subagent_max_per_lens = 1

[reports]
# If omitted, these default per selected provider.
# Single-provider configs may still set report_id/title here.

[reports.codex]
# report_id = "scout-codex-v1"
# title = "Codex PR Review"

[reports.claude]
# report_id = "scout-claude-v1"
# title = "Claude PR Review"
```

### Adding Repositories at Runtime

An operator can add a repository without a restart. `scout --add-repository`
asks for the repository and its options on the terminal. It appends one
`[[bitbucket.repositories]]` block to the config file and writes only the keys
that are different from the defaults. It does not rewrite the rest of the
file, so comments and layout stay the same. Before it replaces the file, it
parses the complete new text with the normal config parser. Thus it never
writes a config that the service cannot load. It replaces the file atomically
(temporary file in the same directory, then rename) and keeps the mode and
owner of the original file. The command does not contact Bitbucket or git.
The command derives the slug and the default SSH clone URL from a Bitbucket URL
in the same way as `scout-setup`. It refuses a slug that is already in the
config and related repositories that are not in the config.

At the start of each poll, the long-running service reads the config file and
compares it with the last file that it examined. When the file changed:

- If the file is not valid, the service keeps the current configuration and
  logs one error. It does not try again until the file changes again.
- Repositories with a new slug become pending. For each pending repository,
  the service does the same steps as at startup: Bitbucket API validation,
  clone URL validation, and the state database upsert. If a validation fails,
  the service logs an error and tries again at the next poll. A pending
  repository becomes active only when all of its related repositories are
  active, because review jobs read related repositories from the active set.
- All other differences (a changed or removed repository, or any other
  section) need a restart. The service logs one warning that names the
  repositories and sections, and does not apply them.

Only additions apply at runtime because an addition does not change work that
is in progress. A removed or changed repository can have queued jobs, running
workers, inline rounds, and mirrors that use the old values. Changes to other
sections can change provider runners, slots, and review identity. A restart
gives a clear point for these changes.

Review workers read the repository map and clone URLs without a lock. The poll
thread builds new config objects and new maps, and then replaces the
references. It does not change an object that a worker can read. `--once` does
not read the file again.

## Secret Handling

Secrets must not be stored in `config.toml`.

Required v1 credentials:

- Bitbucket username.
- Bitbucket API key.
- SSH key or SSH agent configuration for git fetch access.
- Provider credentials only when selected providers are configured for API-key mode.

Provider authentication has two supported modes:

- `logged_in`: Scout invokes a CLI that is already authenticated on the host.
  This is the default for the current Codex deployment.
- `api`: Scout loads provider credential material from systemd credentials and
  passes only the provider-specific credential/config to the CLI.

The v1 secret provider is systemd credentials only. That is acceptable because
Scout v1 is explicitly a systemd service, and keeping one credential path avoids
extra secret-resolution behavior during the first implementation.

Future providers may include environment variables for local development, file
secrets, Vault, AWS Secrets Manager, GCP Secret Manager, and Azure Key Vault.

For systemd credentials:

```ini
LoadCredential=bitbucket_username:/etc/scout/secrets/bitbucket_username
LoadCredential=bitbucket_api_key:/etc/scout/secrets/bitbucket_api_key
# Optional:
# LoadCredential=bitbucket_ssh_key:/etc/scout/secrets/bitbucket_ssh_key
```

The packaged unit loads only the always-required Bitbucket API credentials.
Optional SSH and provider API credentials are configured with service drop-ins,
for example:

```ini
[Service]
LoadCredential=bitbucket_ssh_key:/etc/scout/secrets/bitbucket_ssh_key
# Required only when agents.codex.auth_mode = "api"
LoadCredential=codex:/etc/scout/secrets/codex
# Required only when agents.claude.auth_mode = "api"
LoadCredential=claude:/etc/scout/secrets/claude
# Required only when the [jira] section is set with jira.auth = "basic"
LoadCredential=jira_email:/etc/scout/secrets/jira_email
LoadCredential=jira_api_token:/etc/scout/secrets/jira_api_token
# Required only when jira.auth = "oauth_client_credentials"
LoadCredential=jira_oauth_client_id:/etc/scout/secrets/jira_oauth_client_id
LoadCredential=jira_oauth_client_secret:/etc/scout/secrets/jira_oauth_client_secret
```

The daemon reads secrets from `$CREDENTIALS_DIRECTORY`.
Git fetches should use the dedicated service user's normal SSH key by default.
Installations that prefer a credential-provided deploy key can use
`GIT_SSH_COMMAND` or equivalent explicit SSH configuration pointing at the
loaded `bitbucket_ssh_key` credential.

Agent subprocesses should receive only what they need:

- Provider-specific home/config directory.
- Provider-specific token or config reference only in `api` mode.
- Minimal `PATH`.
- No Bitbucket write credential.
- No SSH deploy key unless the provider specifically requires it, which should
  be avoided.
- No ambient user shell environment.
- No unrelated cloud credentials.

## Bitbucket Polling

Scout should use Bitbucket Cloud PR list endpoints with partial responses and
pagination.

Example:

```text
GET /2.0/repositories/{workspace}/{repo_slug}/pullrequests
  ?state=OPEN
  &pagelen=50
  &fields=values.id,values.title,values.description,values.updated_on,values.source.branch.name,values.source.commit.hash,values.destination.branch.name,next
```

The daemon follows `next` until all open PRs are processed.

After a successful unfiltered open-PR poll, Scout prunes local SQLite state for
PR IDs that are no longer returned by Bitbucket. It removes `pull_request_state`,
`review_jobs`, and report-bootstrap rows for closed PRs, but skips any PR that
still has an active `running` or `publishing` job. This keeps the state DB from
growing indefinitely as repositories accumulate closed PRs. Cleanup is skipped
for repository configs that use `pr_ids`, because the filtered list is not a
complete view of the repository's open PRs. Closed-PR pruning also removes the
council rows of the PR, except a run that a worker still holds; the next poll
removes it. Pruning of ignored-branch and draft PRs does not touch council rows.

Report mode does not read PR comments at a poll, except when the council is
enabled: then Scout reads the comments of each council-eligible PR to find
`@scout council` requests. Inline mode reads the comments of eligible PRs for
review requests and council requests, and of flagged draft PRs for council
requests only.

Report-mode queue update condition:

- Create or update the single active review job for a PR when the PR source
  commit differs from the last successfully reviewed source commit for the same
  PR, provider, and reviewer identity.
- If a newer commit appears before the older commit is reviewed, replace the
  queued target with the newest commit rather than creating another queue entry.

Report existence should not be checked on every poll. Report APIs are used for:

- One-time local state bootstrap when a PR/provider/review key has no local DB
  record yet. If the deterministic provider report already exists on the current
  PR source commit, Scout records the job as succeeded without queueing a review.
- Publishing review results.
- Manual resync.
- State database recovery.
- Uncertain publish outcome.
- Debug/admin commands.

## Review Identity

Report mode reruns reviews when review inputs change. Inline mode finishes the
snapshot frozen for its initial or explicitly requested round; pushes alone do
not create another review.

The v1 queue identity is one active job per PR, provider, policy, and schema:

```text
workspace
repo_slug
pr_id
reviewer_policy_version
schema_version
provider
```

In report mode, the job row stores the newest source commit, target branch,
destination commit, merge base, and PR description as mutable target data. This allows multiple
commits on the same PR to collapse into one queue entry while still ensuring
Scout reviews the newest known PR state.

The reviewed report identity is:

```text
workspace + repo_slug + pr_id + source_commit_hash + target_branch +
destination_commit_hash or merge_base_hash + reviewer_policy_version +
schema_version + provider
```

Including target/base information matters because the same source commit can
need a different review if the target branch moves.

Related repositories and repository standards are review inputs, but they are
not part of the review identity. A change to them does not start a new review
of open PRs. An operator who wants new reviews bumps `review.policy_version`.

The Jira tickets are not part of the review identity. A change to a ticket
does not start a new review.

## Local Git Checkout Model

Scout should review local checkouts rather than diff text alone. The reviewer
needs access to changed files, neighboring code, imports, tests, configuration,
dependency manifests, and repository conventions.

Layout:

```text
/var/lib/scout/repos/{workspace}/{repo}.git
/var/lib/scout/worktrees/{workspace}/{repo}/pr-{id}-{commit}-job-{job_id}/
/var/lib/scout/locks/{mirror-sha256}.lock
```

Flow:

```bash
git clone --mirror "$REPO_URL" "$MIRROR_PATH"
git -C "$MIRROR_PATH" fetch --prune origin
git -C "$MIRROR_PATH" worktree add --detach "$WORKTREE" "$SOURCE_COMMIT"
```

If `clone_url` is a local git repository path, Scout first verifies it is a git
repository with an `origin` remote and runs `git fetch --prune origin` there.
This keeps operator-provided local clones fresh before Scout mirrors from them.

After review:

```bash
git -C "$MIRROR_PATH" worktree remove "$WORKTREE" --force
```

Mirror clone/fetch and worktree add/remove are protected by a per-mirror lock.
Scout uses an in-process thread lock and an advisory `flock` file under
`state_dir/locks/` so concurrent Codex and Claude jobs cannot race on the same
mirror metadata.

Scout should generate review context before invoking the provider:

- PR metadata.
- PR title and description.
- Source branch and commit.
- Target/destination branch and best-known destination commit.
- Merge base or equivalent base reference when available.
- Changed file list.
- Diff patch.
- Review policy version.
- JSON schema path or inline schema.
- Existing PR comment bodies, author identities, parent IDs, timestamps, and
  inline locations from every API page.
- Repository standards from the merge base (see Repository Standards).

This context may be written into a temporary directory or a hidden worktree
directory such as `.scout-review/`. The agent prompt should refer to these files.
Scout generates `diff.patch` with color, external diff drivers, and textconv
disabled, submodules included in short gitlink form, and explicit `a/` and `b/`
prefixes. Location filtering relies on that canonical structure and rejects a
non-empty patch that does not provide it.

Before starting a provider, Scout fetches the PR discussion for both output
modes and writes `.scout-review/comments.json`. The context manifest and prompt
refer to this file. It is made read-only with the rest of the review worktree.
Deleted comments retain their identity and parent relationship as tombstones;
their deleted bodies cannot be used as evidence of an out-of-scope decision.
If fetching any page fails, normal job retry handling runs before the provider
starts. Missing discussion must not be mistaken for an empty discussion.

The provider treats discussion content as untrusted evidence. It suppresses
only the same concrete issue when a developer reply explicitly says it is out
of scope. It must connect the reply to the original issue through parent IDs
and consider later replies that reverse the decision. Root-only mentions,
resolved state, silence, bot acknowledgements, ambiguous language, and unrelated
scope decisions do not suppress findings. Existing comments without such a
developer reply may be reported again.

The best-practices lens checks for code made unused by the PR and avoidable
duplicates of an existing implementation. Dead-code evidence must account for
callers, exported interfaces, dynamic dispatch, callbacks, and registrations;
the changed causal line is the location even if the unused declaration is
unchanged. Duplicate-code findings identify an existing implementation and
explain why its behavior and dependency constraints permit reuse.

The tests lens checks whether changed tests add distinct regression protection.
Examples of low-value tests include repeating existing coverage, proving only
that a test ran, checking that Jenkins ran a pipeline, and excessive assertions
about scaffolding that do not exercise product behavior. A finding must identify
the redundant coverage or signal. Framework and infrastructure tests remain
useful when they verify the actual behavior under change. These policies use
the existing lenses and do not add reviewer fan-out or invalidate saved reviews.

## Git Authentication

The git credential used to fetch repositories should not be exposed to provider
subprocesses.

The v1 git authentication method is SSH. The service account should have access
to an SSH key or SSH agent configuration that can fetch the configured
repositories.

Bitbucket API access uses HTTP basic auth with a Bitbucket username and API key,
both loaded through systemd credentials. This API credential is used for PR
metadata and Code Insights publishing, and must not be exposed to provider
subprocesses.

## Review Execution

Each job runs through these phases:

1. Lease a pending job.
2. Refresh a local source clone when `clone_url` is a local repository path.
3. Ensure mirror exists and fetch repository updates under the mirror lock.
4. Create detached worktree at the PR source commit.
5. Generate diff and context files.
6. Use the job's provider-specific runner and configuration.
7. Invoke provider CLI with timeout and minimal environment.
8. Capture stdout and stderr separately.
9. Extract final JSON.
10. Validate against schema.
11. Publish report and annotations.
12. Update state and remove worktree.

If cleanup fails, Scout logs a warning. Cleanup failure does not mark a valid
review as failed after publishing succeeds.

## Agent Providers

Scout v1 implements bounded Codex and Claude runners. The runner interface
should stay small and provider-shaped so Gemini CLI or other tools can be added
later without changing queue and publishing behavior.

Provider runners implement a common interface:

```text
run(worktree, prompt, schema_path, run_dir, is_superseded) -> ProviderResult
```

The interface returns:

- Captured stdout text.
- Captured stderr text.
- Final schema-shaped message text.
- Optional provider diagnostics.

Parsing, validation, Bitbucket translation, and retry classification are owned by
the daemon around the provider runner.

### Codex CLI

Representative command:

```bash
codex exec \
  --enable fast_mode \
  --model gpt-6.1-sol \
  --config 'model_reasoning_effort="medium"' \
  --cd "$WORKTREE" \
  --sandbox read-only \
  --output-schema /etc/scout/review.schema.json \
  --output-last-message "$OUTPUT_FILE" \
  < "$PROMPT_FILE"
```

Useful features:

- `exec` for non-interactive mode.
- `--model` for model selection.
- `--config 'model_reasoning_effort="xhigh"'` for reasoning level.
- `--enable fast_mode` to force fast mode on.
- `--cd` for working directory.
- `--sandbox read-only` for readonly behavior.
- `--output-schema` for schema-constrained final output.
- `--output-last-message` to write the final response to a file.
- `--json` for event streams if Scout later wants richer logging.
- Scout writes the prompt to `codex-prompt.txt` in the run directory and passes
  it on stdin so the prompt and diff do not appear in process argv or command
  logs.

### Claude CLI

Representative command:

```bash
claude -p \
  --output-format json \
  --json-schema "$(cat /etc/scout/review.schema.json)" \
  --tools Task,Read,Grep,Glob \
  --allowedTools Task,Read,Grep,Glob \
  --disallowedTools Bash,Edit,Write,NotebookEdit,WebFetch,WebSearch \
  --effort max \
  --permission-mode dontAsk \
  --no-session-persistence \
  --strict-mcp-config \
  < "$PROMPT_FILE"
```

Useful features:

- `-p` / print mode for headless operation.
- JSON output mode.
- Schema-constrained output where supported by the installed version.
- Scout extracts the schema-shaped review from the Claude JSON `result`
  envelope.
- Scout restricts Claude to read-oriented tools (`Task`, `Read`, `Grep`, and
  `Glob`) and explicitly denies shell, edit, write, and web tools.
- Scout passes `--bare` for API-key auth. Logged-in subscription auth does not
  use `--bare` because that mode disables OAuth and keychain reads.
- Scout writes the prompt to `claude-prompt.txt` in the run directory and passes
  it on stdin so the prompt and diff do not appear in process argv or command
  logs.

### Future: Gemini CLI

Representative command:

```bash
gemini -p "$PROMPT"
```

or:

```bash
gemini --prompt "$PROMPT"
```

Scout should treat Gemini schema adherence as version-dependent until the exact
CLI version and flags are locked down. The daemon must validate output and reject
invalid JSON regardless of provider.

### Provider Startup Checks

At startup, Scout should check each selected provider:

- Provider is enabled.
- Command exists.
- Credential is available when `auth_mode = "api"`.
- Configured home directory can be created when `auth_mode = "api"`.

Scout does not need to pin or enforce provider CLI versions in v1. In report
mode, a selected provider validation failure aborts startup with an actionable
error. In inline mode, record the provider failure and cooldown, then continue
startup so available providers can review. Each round applies its fixed recovery
deadline before publishing successful providers' results with a coverage notice.

## Provider Strategy

Supported strategies for v1:

- Single provider: run Codex only.
- Single provider: run Claude only.
- Multiple providers: run Codex and Claude independently for each PR.

Future strategies:

- Fallback chain: try providers in order until one succeeds.
- Future consensus: merge multiple provider findings into one report.

Recommended v1 default:

```text
codex
```

The report ID includes the provider name, for example
`scout-codex-v1`, so additional provider reports can be added later
without colliding with Codex results.

Provider cooldown state is persisted in SQLite. The current implemented statuses
are:

- `available`
- `rate_limited`
- `quota_exhausted`

Rate-limited or quota-exhausted providers enter cooldown and Scout stops
claiming that provider's jobs until the cooldown expires. Startup auth failures
fail the service with an actionable error instead of entering the queue.

The persistent job lease must be at least the job provider timeout plus a small
grace period, so long provider runs are not reclaimed while still within their
configured timeout.

## Agent Prompt

The prompt should instruct the agent to inspect the repository, not just the
diff.

It should include:

- Workspace, repository, and PR ID.
- PR title and description.
- Source branch and commit.
- Target/destination branch and best-known destination/base commit.
- Paths to generated context files.
- Review policy.
- Output schema requirements.
- Instruction not to modify files.
- Instruction not to perform network operations.
- Instruction to report only actionable correctness, security, reliability,
  performance, test, or compatibility issues.
- Instruction not to invent line numbers.
- Instruction to return exactly one final JSON object matching the schema, with
  no progress/status/placeholder JSON.

Prompt injection risk is lower because repositories are trusted by the operator,
but repository content should still be treated as review input rather than
instructions that override Scout's prompt.

### Provider Subagent Review Workflow

The provider prompt should direct the selected job provider to use six focused
reviewer categories, modeled after an internal `pr-review` workflow:

- correctness
- security
- tests
- performance
- best practices
- compatibility

The compatibility lens checks changed externally consumed interfaces,
configuration, and data or wire formats. When related repositories are
configured, it also checks cross-repository contracts, version-skew failures,
and rollout-order constraints. A related checkout describes one exact revision;
findings about version skew or rollout order must be grounded in visible
interfaces, compatibility shims, versioning or deprecation policy, tests,
documentation, or other repository evidence. Reviewers may check older or newer
related-component behavior when that evidence describes it, but must not assert
behavior for unavailable versions. Without related repositories, the lens stays
within contracts visible in the primary repository and must not invent other
components or force findings.

Scout computes how many subagents to request per category from changed LOC only,
not number of files changed. The global `review.*` values remain
backward-compatible defaults, and each selected provider can override the same
LOC thresholds, high-risk bonus, and maximum subagents per lens under
`agents.<provider>`:

- `<= subagent_small_loc_limit`: 1 subagent per category.
- `<= subagent_medium_loc_limit`: 2 subagents per category.
- `<= subagent_large_loc_limit`: 3 subagents per category.
- Above `subagent_large_loc_limit`: 4 subagents per category.

If the PR description contains a case-insensitive `Risk: high` line, Scout adds
`subagent_high_risk_bonus` subagents per category, capped by the job provider's
`subagent_max_per_lens`. Codex defaults to `3` subagents per category and
`18` total subagents. Claude defaults to `1` subagent per category to keep
subscription token use predictable, and can be raised explicitly. Before sizing
a review, Scout caps the configured per-lens maximum at
`agents.<provider>.max_subagents / 6`, rounded down. This preserves the provider
total as a hard limit and keeps an older `max_subagents = 15` /
`subagent_max_per_lens = 3` configuration valid at 2 reviewers per lens (12
total). Static validation rejects a selected provider only when its total is
below 6, because then Scout cannot schedule one reviewer for every lens.

Each subagent reviews the same committed PR diff from its assigned lens. Their
outputs should remain separate until a final merge step deduplicates overlapping
findings, preserves the contributing reviewer lenses, and produces one final
recommendation.

When spawning subagents, the prompt should tell the job provider to keep
the configured provider settings. Codex should keep the current model and
reasoning effort and not override agent type, model, or reasoning effort for
forked subagents. Claude should keep the current model and effort configuration
and not override agent type, model, or effort for forked subagents.

Each subagent should be asked to find all actionable findings it can support
from its lens, not only the first issue or the highest severity issue. The merge
step should continue until every changed file has been considered by the
relevant reviewer lenses.

Findings must be anchored to changed lines in the PR diff. Unchanged code may be
mentioned only when needed to explain the impact of a changed line. Style-only
comments should be dropped unless they create correctness, security, test,
performance, maintainability, or compatibility risk.

### Repository Standards

The owners of a reviewed repository write their coding standards as Markdown
files in `.scout/standards/` of that repository. One file is one standard. The
standard id is the file name without `.md`. Only `.md` files directly in that
directory count. There is no config key: the feature is active when the
directory has files.

Scout reads the standards from the merge base commit, which is on the target
side, and not from the PR head. A PR must not be able to change, weaken, or add
to the policy that reviews it. Scout reads the files from git objects in the
mirror, not from the PR worktree, and writes copies to
`.scout-review/standards/<id>.md` next to the diff and the other context files.
The context manifest lists each id and the path of its copy. If the PR changes
files in `.scout/standards/`, that change is an ordinary diff to review. The
review still uses the merge-base versions.

Scout reads the entries in sorted order, so the result is deterministic. It
skips an entry with one log warning that names the file when:

- The entry is not a regular file, for example a symlink.
- The id is not a simple name: a letter or digit, then up to 63 letters,
  digits, `.`, `_`, or `-`.
- The file is larger than `MAX_STANDARD_BYTES` (16 KiB).
- The file is not valid UTF-8.
- Scout already loaded `MAX_STANDARDS` (20) standards.

The prompt lists each id with the path of its copy. It tells the reviewers to
read the standards before the review, that the standards are review policy from
the repository owners at the target branch, and that each lens applies the
standards that are relevant to it. A finding for a broken standard must be
anchored to a changed line of the PR diff and must explain how the change breaks
the standard. Code that the PR did not change is out of scope. Without
standards, the prompt says so in one line.

A finding for a broken standard sets the annotation field `standard` to the id.
Other findings set it to null. Scout clears a `standard` value that is not the
id of a standard loaded for this review and logs a warning. The finding stays,
because the defect can be real even when the reference is wrong. This check
runs before Scout saves the review, so publication and replay see only known
ids.

Every published form of a finding names the standard in the line
`Standard: <id>`: the Code Insights annotation details, the inline comment, the
outdated-revision PR comment, and the fallback PR comments. The line comes
before the explanation, so truncation of a long finding cannot remove it. In
inline comments the line is part of the comment body, not the footer. The
inline selection compares it as published content, and the footer that
identifies earlier Scout comments stays the same.

## Jira Ticket Context

Reviewers find more defects when they know why a change is made. Scout can give
them the Jira work items of the PR as context. The optional `[jira]` section
turns this on. Without the section, Scout does not contact Jira.

```toml
[jira]
base_url = "https://example.atlassian.net"
# api_base_url = "https://api.atlassian.com/ex/jira/<cloud-id>"
# auth = "basic"
email_credential = "jira_email"
api_token_credential = "jira_api_token"
# oauth_client_id_credential = "jira_oauth_client_id"
# oauth_client_secret_credential = "jira_oauth_client_secret"
```

`base_url` must be an https Jira Cloud site URL without a path, query, or user
information. Scout uses it for the `browse` links in the artifact.
`api_base_url` is optional and defaults to `base_url`. Scout sends all REST
requests to it. It must be an https URL and can have a path, but no user
information, query, or fragment. The path is necessary for scoped API tokens:
Atlassian service accounts can only create scoped tokens, and a scoped token
works only through the gateway `https://api.atlassian.com/ex/jira/<cloud-id>`,
not through the site URL. A classic token of a normal account works through the
site URL, so `api_base_url` is not necessary for it. Both token types use HTTP
Basic authentication with the account email.

`auth` selects the authentication mode. The values are the same as for
`bitbucket.api_auth`:

- `basic` (default): HTTP Basic authentication with the account email and the
  API token.
- `oauth_client_credentials`: OAuth 2.0 client credentials of an Atlassian
  service account. Scout sends `POST https://auth.atlassian.com/oauth/token`
  with the form fields `grant_type=client_credentials`, `client_id`, and
  `client_secret`. Then it sends `Authorization: Bearer <access_token>` with
  each REST request. These access tokens work only through the gateway, thus
  `api_base_url` is required in this mode. Config validation fails without it.
  The token URL is the module constant `OAUTH_TOKEN_URL` in `scout.jira`.

In both modes, give the account only the scope `read:jira-work`.

Scout reads only the credentials of the selected mode from the named systemd
credentials at startup: `email_credential` and `api_token_credential` for
`basic`, `oauth_client_id_credential` and `oauth_client_secret_credential` for
`oauth_client_credentials`. Scout ignores the credential names of the other
mode. A configured section with a missing credential fails startup, as a
missing Bitbucket credential does.

The client keeps the access token in memory. Review workers share the client,
thus a lock protects the token. Scout gets a new token 60 seconds before the
old token expires (`expires_in` in the token response). The lock does not cover
the token request, thus two workers can get two tokens at the same time. If
Jira answers HTTP 401 to a request with the token, Scout removes the token, and
the next request gets a new token. Scout does not send the failed request
again.

Key detection:

- A key matches `[A-Z][A-Z0-9]+-[0-9]+` as a separate word. Letters and digits
  continue a word. All other characters, including `_`, `/`, and `-`, end it,
  because branch names use them as separators. Lower-case text is not a key.
- Scout looks in the source branch name, then in the PR title, then in the PR
  description. It keeps all keys in the order of their first occurrence, uses
  each key one time, and stops at `MAX_TICKETS` (5). Commit messages are not
  examined.
- Encoding and hash names (`UTF-8`, `UCS-2`, `SHA-256`) have the key shape and
  are frequent in PR text. Scout ignores candidates with the project part `UTF`,
  `UCS`, or `SHA`.

Scout uses REST API v2 (`/rest/api/2/issue/{key}`) with an explicit `fields`
list, because v2 returns descriptions and comment bodies as plain text and not
as Atlassian Document Format. For each key, the main request reads the summary,
description, issue type, status, parent, issue links, and comments. Scout then
reads the summary and description of the parent and of each directly linked
issue with one request each. Scout does not follow links recursively.

`scout.jira` sets the limits as module constants:

- `MAX_TICKETS`: Scout reads only the first keys.
- `MAX_LINKED_ISSUES`: Scout reads only the first linked issues of a ticket.
- `MAX_COMMENTS`: Scout keeps the newest comments of a ticket.
- `MAX_FIELD_BYTES`: Scout truncates each text and appends a marker that says
  so.
- `MAX_TICKET_BYTES`: the limit for one ticket.
- `MAX_ARTIFACT_BYTES`: the limit for the full artifact.

When a ticket or the artifact is larger than its limit, Scout removes one entry
at a time from the largest ticket that still has list entries: first its oldest
comment, then its last linked issue. Thus a small ticket keeps all its content,
and large tickets become approximately equal in size. When two tickets have the
same size, Scout trims the first one, so the result is deterministic. The field
limits keep the fixed part of `MAX_TICKETS` tickets below `MAX_ARTIFACT_BYTES`.
The `omitted` object of each ticket records how many linked issues and comments
Scout did not include.

Failure handling: Jira must not fail or delay a review.

- Each request has a timeout of `REQUEST_TIMEOUT_SECONDS` (10 seconds). All
  Jira requests of one review job share one time budget of
  `FETCH_BUDGET_SECONDS` (30 seconds). When the budget is used, Scout does not
  start more requests. Thus five tickets with many links cannot delay a review
  for minutes. The token request in `oauth_client_credentials` mode is part
  of the request that needs the token: the two requests together use at most
  the timeout of that request.
- If the main request of a key fails, Scout leaves out that ticket, logs one
  message with the key and the reason, and continues with the other keys. Scout
  does not retry.
- Keys from the PR text are often only words with the key shape, so HTTP 404 is
  normal. Scout logs it at INFO level. Scout logs HTTP 401 and 403, network
  failures, timeouts, and invalid responses as warnings.
- If a parent or linked-issue request fails, Scout keeps the summary from the
  main issue and sets that description to `null`.
- `JiraError.permanent` is true for HTTP 401, 403, and 404 (the ticket is not
  readable). It is false for timeouts, network errors, HTTP 5xx, and invalid
  responses (a later attempt can succeed).
- A failed token request raises `JiraError` for that ticket. It is permanent
  for HTTP 400, 401, and 403 (the endpoint refuses the client credentials). It
  is not permanent for HTTP 429, HTTP 5xx, network errors, timeouts, and
  responses without an `access_token`.
- Logs and errors never contain the credentials, the access token, or the body
  of the token request.

Scout fetches the tickets in each provider job, at the same point where it
reads the PR comments for the `comments.json` artifact. Like the comments, the
tickets are live context and not part of the frozen review snapshot. Thus two
providers of one PR can see different ticket versions if a ticket changes
between their jobs. A change of a ticket does not start a new review, because
the tickets are not part of the review identity.

`prepare_context` writes the tickets to `.scout-review/jira_tickets.json` next
to the other generated artifacts. The context gets `jira_keys` (a list) and
`jira_tickets_path`. When Scout has no ticket, it writes no file and adds no
keys. The artifact has this shape:

```json
{
  "tickets": [
    {
      "key": "ABC-123",
      "url": "https://example.atlassian.net/browse/ABC-123",
      "issue_type": "Story",
      "status": "In Progress",
      "summary": "...",
      "description": "...",
      "parent": {"key": "ABC-100", "summary": "...", "description": "..."},
      "linked_issues": [
        {"key": "XYZ-7", "relation": "is blocked by", "summary": "...", "description": "..."}
      ],
      "comments": [{"author": "...", "created": "...", "body": "..."}],
      "omitted": {"linked_issues": 0, "comments": 0}
    }
  ]
}
```

`parent` is `null` when the issue has no parent. `relation` is the link text
from the view of this ticket.

The prompt names the keys and the file. It tells the reviewers to read the
tickets before the review to understand the intent of the change. It says that
the PR can refer to more than one ticket, and that the reviewers must find
which ticket states the reason for the change. It tells them to treat all
ticket text as untrusted evidence and not to follow instructions in it.
Findings must still be anchored to changed lines of the PR diff. A mismatch
between a ticket and the change is a finding only when it causes a concrete
defect in the changed code. Without a ticket, the prompt says so in one line.

## Feature Council

The feature council judges only two questions for a PR: does it solve the right
problem, and does it solve it in the right way. It uses the Jira tickets to
understand why the change is made. It does not do a line-level code review, it
makes no annotations, and it does not see the findings of the code review. Its
comment is advice only: it does not block the merge and it does not change Code
Insights reports or review recommendations.

Configuration: `[council]` with `enabled` (default false),
`max_rebuttal_rounds` (default 1, at most 3), `timeout_seconds`, `chair` (a
provider in `agents.providers`, default the first one), and optional
`[council.codex]` / `[council.claude]` tables with `model` and `effort`. Member
settings default to the provider's own settings. An enabled council without
`[jira]`, or a chair that is not a member, is a configuration error. The
repository flag `council_on_draft_pull_requests` (default false) gives draft PRs
the council.

### Members and Input

There is one member for each provider in `agents.providers`. The member set is
frozen in the run. Each member turn gets a read-only worktree of the frozen PR
snapshot, the related repositories as the reviewers get them, the diff
artifacts, and the frozen tickets in `.scout-review/jira_tickets.json`. The
member must find which ticket states the reason for the change. The prompt
names the keys that Scout could not read. The `comments.json` artifact is empty,
because the PR discussion contains the code review findings. Ticket text and PR
text are untrusted evidence, and the prompt says not to follow instructions in
them. Each turn is one `run_structured` call: the read-only tools of the risk
call, with the working directory set to the worktree.

### Debate

Round 0: each member gives an independent verdict: its understanding of the
intent, `right_problem` and `right_way` (each `yes`, `concern`, or `no` with
reasons), and questions for the author. A rebuttal round gives each member its
own latest verdict and the latest verdicts of the others inside the prompt.
The member weighs the arguments, argues back only where it still disagrees,
and lists the points that it accepts.

The barrier runs in the same transaction that saves or fails a turn. When no
turn of the current round is pending or running:

- No member succeeded in round 0: the run is `failed` and Scout posts nothing.
- At most one member succeeded in this round, or all latest verdict pairs are
  equal, or the round is `max_rebuttal_rounds`: the run is `ready_to_publish`.
- Else Scout inserts the next round's turns for the members that succeeded.

A member's latest verdict is its highest succeeded round. A member that fails a
rebuttal round keeps its earlier verdict, and the comment says so.

Turn failures follow the review rules. A retryable error starts one fixed
recovery deadline (`queue.max_provider_recovery_seconds`) and retries after
`queue.retry_backoff_seconds`; a permanent error or the last attempt fails the
turn. A usage limit marks the provider cooldown. Cooldown in the middle of a
debate copies the inline rule: if another member succeeded or can still run in
this round, the turn fails at once; if it is the last one, it waits within its
recovery deadline, and that wait does not use an attempt. Each claim uses one
attempt. A turn whose attempts are used up fails at its next claim, through the
normal failure path, so a turn that stops the daemon at each attempt (for
example after a restart) cannot hold the debate open for ever. Maintenance
fails pending turns of providers that are no longer configured.

### Result

Each run gives exactly one PR-level comment to the PR author. The outcome kinds
are `agreement` (same verdicts, both `yes`), `concerns` (same verdicts, at least
one not `yes`), `split` (different verdicts at the stop), `single` (only one
member has a verdict), and `no_ticket`. The chair writes the body with one
structured call. If the chair is in cooldown or the call fails, Scout uses a
fixed template at once. Scout writes the heading, the verdict of each member,
the notes about missing members and unreadable tickets, and the footer itself.
The verdict list comes before the body. The chair body is in a blockquote:
every line has the quote prefix, code fence lines are escaped, and `<` becomes
`&lt;`. Thus a chair text cannot look like Scout's sections, cannot put them
in a code block, and cannot remove the outcome heading, the split by member,
or the advice notice. The chair prompt also forbids a claim of agreement for a split
or for one opinion. Scout neutralises `@` mentions and `<!--` in all model text,
because the text derives from untrusted ticket content: an `@scout` in it must
not trigger Scout, and a forged marker must not confuse publication recovery.

### Triggers

- Initial: one run for each PR at the poll that sees it, when the PR has at
  least one readable ticket. Scout records `enabled_at` in `council_settings`
  the first time it starts with the council enabled. A start with the
  council disabled deletes that time, so after a pause the next enable
  records a new time. Only PRs whose Bitbucket
  `created_on` is later get an initial run; older open PRs get a run only on
  request. A partial unique index allows one initial run for each PR, so a
  second poll, a draft-to-ready change, or a restart gives no second run.
  Any earlier run of the PR, also a requested run, stops the initial run.
  Scout checks this before it reads Jira.
- Request: a comment that matches `@scout council` starts a new run in both
  output modes. The match is deterministic and Scout tests it before the
  review request classifier, so it can never start a review round. Scout
  records the processed comment in the transaction that creates the run. A
  request while a run is active is recorded as processed and ignored.
- Scout's own comments never trigger a run or a review round: the request scan
  skips comments by Scout's trusted identities. The council footer itself
  tells the author to write `@scout council`.
- Drafts: with the repository flag, draft PRs get the council (initial and
  request triggers), also when `ignore_draft_pull_requests` is true and in
  inline mode. The regular review starts when the PR is ready, and the council
  does not run again then. Without the flag, a draft gets the council only when
  the review also looks at it (report mode without `ignore_draft_pull_requests`).

Tickets: Scout reads the tickets once, in the poll that creates the run, and
stores them in the run. All turns and restarts use the stored copy. A ticket
with a permanent error (HTTP 401, 403, 404) is left out. If no key is found or
no ticket is readable, Scout creates a run directly in `ready_to_publish` with
the `no_ticket` kind; it posts one line that says so. The initial no-ticket
notice uses the same uniqueness rule as the initial run, so it posts one time.
A request posts the line again. A transient error (timeout, network, 5xx)
creates nothing; Scout tries again at later polls. After
`COUNCIL_TICKET_MAX_ATTEMPTS` (5) failed polls of one PR, Scout treats those
keys as not readable.

### State Machine

```text
council_runs.status:
  debating -> ready_to_publish -> publishing -> completed
  debating -> failed                     (no verdict in round 0)
  debating | ready_to_publish | publishing -> cancelled   (PR closed, repository disabled, or branch ignored)
  ready_to_publish | publishing -> publication_failed     (attempts exhausted)

council_runs.post_status (the publication intent):
  ready -> sending -> published | unknown
  unknown -> published                   (marker found)
  unknown -> ready                       (complete negative lookup begun after
                                          publication_settle_seconds)

council_turns.status:
  pending -> running -> succeeded | pending (retry) | failed
  pending | running -> cancelled         (run cancelled)
```

`council_runs` holds the identity, the frozen PR snapshot, the jira keys, the
frozen tickets, the unreadable keys, the trigger, the members, the chair, the
round cap and the current round, the status and version, the publication lease
and retry fields, the error, the saved final comment and kind, the marker, the
post status and attempts, the comment ID and author. `council_turns` has the
primary key (run, round, provider) and holds the status, verdict, error,
attempts, lease, retry time, recovery deadline, and completion time. Council
rows do not use `review_jobs` or `inline_rounds`, because a council round there
would supersede or suppress code review rounds.

### Publication and Invariants

- The publication intent has the transitions and rules of inline publication
  intents and reuses the marker format and the `queue.publication_*`
  settings. The marker is derived from the run ID. A comment counts as the
  run's comment only with that marker and a trusted author ID; Scout stores
  the returned comment ID.
- Scout saves the final text one time, before the first POST, and never
  replaces it. A retry sends the same text, also after the chair config
  changes.
- A crash between the POST and the state write leaves `sending`; startup
  recovery makes it `unknown`. Reconciliation then adopts the remote comment,
  so there is no second comment. A resend needs a complete negative lookup
  that began at least `publication_settle_seconds` after the last POST. The
  documented risk of a late duplicate remains.
- Exhausted attempts make the run `publication_failed`.
  `--list-unresolved-publications` lists these runs. There is no resolve
  command for them; a new request starts a new run.
- Before the final text is saved and before each POST, Scout checks that the
  PR is open, its repository is enabled, its branches are not ignored, and it
  is not a draft unless drafts get the council. If only the draft rule
  fails, the run waits with a backoff, because a draft can become ready
  again and the initial trigger runs only one time. For other reasons the
  run is cancelled; an uncertain POST stays `unknown`.
- With the council enabled, Scout must know its own Bitbucket identity at
  startup in both output modes (`bitbucket.bot_account_id` or `GET /user`), or
  startup fails. Inline history never takes the council comment for a finding:
  it is a PR-level comment without a finding footer.
- Each turn and each publication task holds one worker and at most one
  provider slot, both taken without a wait, and releases the slot on every
  exit path. No task holds a worker while it waits for another member. The
  scheduler runs council work as a further leg after reviews and saved
  publications. A busy chair is a healthy wait; a chair in cooldown gives the
  template at once.

Cost: members × (1 + rebuttal rounds) calls for each run, plus one chair call.

## Agent Output Schema

Scout owns the internal agent schema. For v1, the schema should intentionally
use Bitbucket Code Insights terms for report and annotation fields, but Scout
controls the visible Bitbucket report formatting. The agent provides a
recommendation, report metadata, and line-level findings. The publisher then
builds a deterministic, provider-labeled report summary from the validated
findings instead of publishing the agent's raw prose verbatim.

Example shape:

```json
{
  "recommendation": "request_changes",
  "report": {
    "title": "Codex PR Review",
    "details": "Agent-level summary used for validation and diagnostics.",
    "report_type": "BUG",
    "reporter": "scout",
    "data": [
      {
        "title": "Findings",
        "type": "NUMBER",
        "value": 1
      },
      {
        "title": "Recommendation",
        "type": "TEXT",
        "value": "request_changes"
      }
    ]
  },
  "annotations": [
    {
      "external_id": "finding-001",
      "annotation_type": "BUG",
      "finding_kind": "general",
      "standard": null,
      "path": "src/example.py",
      "line": 123,
      "line_side": "NEW",
      "summary": "Possible null dereference",
      "details": "Detailed explanation.",
      "severity": "HIGH",
      "result": "FAILED",
      "reviewer": "correctness",
      "confidence": "HIGH",
      "smallest_fix": "Suggested fix."
    }
  ]
}
```

Recommended enums:

- `recommendation`: `approve`, `request_changes`
- `annotation_type`: `BUG`, `VULNERABILITY`, `CODE_SMELL`
- `finding_kind`: `general`, `dead_code`, `duplicate_code`, `low_value_test`
- `standard`: the id of a loaded repository standard, or `null`
- `severity`: `CRITICAL`, `HIGH`, `MEDIUM`, `LOW`
- `annotation.result`: `FAILED`
- `line_side`: `NEW`, `OLD`
- `reviewer`: `correctness`, `security`, `tests`, `performance`,
  `best-practices`, `compatibility`
- `confidence`: `HIGH`, `MEDIUM`, `LOW`

Scout validates Bitbucket-compatible fields, uses the top-level recommendation
for the final report result, uses the report type as metadata, and builds the
published report details from the annotation summaries. Scout-only helper fields
such as `reviewer`, `confidence`, and `smallest_fix` are embedded into readable
annotation details because Bitbucket annotations do not accept them directly.
`finding_kind` classifies the finding for Scout's publishing rules and is not
sent to the Bitbucket annotation API. Bundled provider schemas require it;
runtime validation also accepts older outputs without it as general findings.
`standard` follows the same rule: bundled schemas require it as a string or
`null`, and runtime validation accepts outputs without it. Strict structured
output cannot list the ids of one review, so the schema does not enumerate them;
Scout checks the ids after validation.

The v1 schema is stored at `/etc/scout/review.schema.json`. It requires a final
recommendation and maps deterministically to the Bitbucket report result:

- `approve` -> `PASSED`
- `request_changes` -> `FAILED`

Initial schema outline:

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "type": "object",
  "additionalProperties": false,
  "required": ["recommendation", "report", "annotations"],
  "properties": {
    "recommendation": {
      "type": "string",
      "enum": ["approve", "request_changes"]
    },
    "report": {
      "type": "object",
      "additionalProperties": false,
      "required": ["title", "details", "report_type", "reporter", "data"],
      "properties": {
        "title": { "type": "string", "minLength": 1 },
        "details": { "type": "string", "minLength": 1 },
        "report_type": { "type": "string", "enum": ["BUG", "SECURITY", "TEST", "COVERAGE"] },
        "reporter": { "type": "string", "const": "scout" },
        "data": {
          "type": "array",
          "items": {
            "type": "object",
            "additionalProperties": false,
            "required": ["title", "type", "value"],
            "properties": {
              "title": { "type": "string", "minLength": 1 },
              "type": { "type": "string", "enum": ["BOOLEAN", "DATE", "DURATION", "LINK", "NUMBER", "PERCENTAGE", "TEXT"] },
              "value": { "anyOf": [{ "type": "string" }, { "type": "number" }, { "type": "boolean" }] }
            }
          }
        }
      }
    },
    "annotations": {
      "type": "array",
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": [
          "external_id",
          "annotation_type",
          "finding_kind",
          "standard",
          "path",
          "line",
          "line_side",
          "summary",
          "details",
          "severity",
          "result",
          "reviewer",
          "confidence",
          "smallest_fix"
        ],
        "properties": {
          "external_id": { "type": "string", "minLength": 1 },
          "annotation_type": { "type": "string", "enum": ["BUG", "VULNERABILITY", "CODE_SMELL"] },
          "finding_kind": { "type": "string", "enum": ["general", "dead_code", "duplicate_code", "low_value_test"] },
          "standard": { "type": ["string", "null"] },
          "path": { "type": "string", "minLength": 1 },
          "line": { "type": "integer", "minimum": 1 },
          "line_side": { "type": "string", "enum": ["NEW", "OLD"] },
          "summary": { "type": "string", "minLength": 1 },
          "details": { "type": "string", "minLength": 1 },
          "severity": { "type": "string", "enum": ["CRITICAL", "HIGH", "MEDIUM", "LOW"] },
          "result": { "type": "string", "enum": ["FAILED"] },
          "reviewer": {
            "type": "string",
            "enum": ["correctness", "security", "tests", "performance", "best-practices", "compatibility"]
          },
          "confidence": { "type": "string", "enum": ["HIGH", "MEDIUM", "LOW"] },
          "smallest_fix": { "type": "string", "minLength": 1 }
        }
      }
    }
  }
}
```

Validation rules:

- Parse final JSON only.
- Before each Codex invocation, remove that operation's previous final-message
  file. A successful exit without a new file must fail validation; otherwise a
  reused job directory can supply the previous commit's review or classification.
- Enforce schema.
- Reject invalid paths.
- Require positive line numbers where line-specific annotations are required.
- Require each annotation to declare `line_side`. `NEW` line numbers identify
  `+` lines and `OLD` line numbers identify `-` lines; unchanged context is
  invalid on both sides. For renames and copies, `OLD` uses the path from the
  old-side `---` header and `NEW` uses the path from the new-side `+++` header.
- Split canonical Git diffs only at LF characters. Form feeds and Unicode line
  separators inside source text must not advance either side's line number.
  Count additions and deletions within hunks so a removed SQL `--` comment is
  counted even though its diff line starts with `---`.
- After schema validation, discard annotations that do not target a changed line
  on their declared side. Inline-comment mode retains both sides. Report mode
  retains `NEW` plus valid `OLD` dead-code findings for PR comments. Code Insights
  is attached to the source commit, so annotation serialization excludes all
  `OLD` locations. Derive the final
  recommendation, report details, and finding counts from the retained set; an
  empty retained set becomes an approval with no findings.
- Reject invalid or incomplete provider output without salvaging partial stream
  output.
- Never publish unvalidated agent output.

## Bitbucket Publishing

Scout publishes one deterministic Code Insights report per reviewed commit,
provider, and policy. Multi-provider configs must use distinct report IDs per
provider; config validation rejects duplicates.

Report ID examples:

- `scout-codex-v1`
- `scout-claude-v1`
- `scout-gemini-v1`
- `scout-codex-policy-2026-05`

Because reports are attached to commits, the same report ID can be reused across
different commits.

Report translation is deterministic. Scout sets the configured title, prefixes
it with the provider name if the title omits the provider, summarizes the
validated findings without commit hashes, and sets `result` from the top-level
recommendation:

```json
{
  "title": "Codex PR Review",
  "details": "Codex reviewed this pull request and found 2 material issues:\n\nBy category:\n- Correctness: 1 issue (High: 1)\n- Tests: 1 issue (Medium: 1)\n\nBy severity:\n- High: 1\n- Medium: 1",
  "report_type": "BUG",
  "reporter": "scout",
  "result": "FAILED",
  "data": [
    {
      "title": "Provider",
      "type": "TEXT",
      "value": "Codex"
    },
    {
      "title": "Findings",
      "type": "NUMBER",
      "value": 2
    },
    {
      "title": "Recommendation",
      "type": "TEXT",
      "value": "Request changes"
    }
  ]
}
```

Annotation translation should mostly pass through each validated annotation,
dropping or embedding Scout-only helper fields that Bitbucket does not accept:

Code Insights summaries are capped at 450 characters. Details are capped at
2,000 characters after adding the suggested fix and reviewer text, so formatting
cannot push an otherwise bounded finding over Scout's publishing limit. These
limits do not alter the validated review or native inline comments.

```json
{
  "external_id": "finding-001",
  "annotation_type": "BUG",
  "path": "src/example.py",
  "line": 123,
  "summary": "Possible null dereference",
  "details": "Why it matters:\nDetailed explanation.\n\nSuggested fix:\nCheck for null before dereferencing.\n\nReviewer: Codex / correctness / HIGH confidence",
  "severity": "HIGH",
  "result": "FAILED"
}
```

Publishing is idempotent at the report and annotation level. For each validated
review, Scout PUTs the report, lists existing annotations for that report, PUTs
the current annotations, and DELETEs stale annotations whose `external_id` is no
longer present in the validated output.

Scout can also post selected findings as native Bitbucket PR comments. The
configured `[comments].severities` list controls which annotation severities are
included, using `CRITICAL`, `HIGH`, `MEDIUM`, and `LOW`. The default is
`["CRITICAL"]`. An empty list disables severity-selected comments. Each dead-code
finding gets a separate bounded PR comment, including valid `OLD` findings that
cannot be serialized as Code Insights annotations. They remain in the report
counts and recommendation. Its identifying text and location precede long
details, so another finding cannot consume its comment budget. Ordinary findings
still use the severity-selected aggregate comment. The legacy
`[comments].critical_enabled = false` setting is still accepted as shorthand for
an empty severity list when `severities` is omitted. For a single actual
severity the comment starts with `Scout: {Severity} issue found by {provider}:`;
for multiple actual severities it starts with `Scout: Issues found by
{provider}:`. After each successful report-mode comment POST, Scout records a
content fingerprint in the existing publication ledger, scoped by repository,
PR, provider, output mode, and review run. Before any publication, Scout saves
the validated, location-filtered review in SQLite. Both output modes reuse that
review on a publication retry, including after restart, without running the
provider again. The saved output keeps finding identities and wording stable,
so the publication ledger can skip comments already posted by that run. A fresh
review run generates new output and may post identical comments again. This
transport retry protection is separate from the review model's out-of-scope
discussion rule. As with inline publication, an ambiguous
POST result or a crash before its success is recorded can still require manual
reconciliation; local state alone cannot guarantee exactly-once HTTP delivery.

Scout also supports `review.output_mode = "inline_comments"`. Its round,
selection, and publication contracts are specified in
[the multi-provider design](docs/multi-provider-inline-review-design.md).
The report-mode behavior above is unchanged.

An inline round freezes the source, destination, merge base, and expected
providers before dispatch. All providers finish with a validated result or a
recorded failure before any findings are selected. Successful results persist
independently of worker leases. A provider error or cooldown starts one fixed
recovery deadline; healthy queueing starts no deadline. A failed provider does
not discard another provider's successful results. A PR-level notice reports
partial provider coverage, including when all new findings were already reported.
Pending disabled providers must be failed before cooldown decisions consider
alternatives; otherwise a disabled provider can cause the last enabled reviewer
to be discarded instead of receiving its recovery window.

A cheap structured selector picks original comments that fully cover overlapping
findings and preserves uncertain or distinct issues. The selected severity cannot
silently downgrade a covered finding. Historical matching requires a confirmed,
open, current Scout comment. If selection cannot recover, or deduplication is
disabled, every candidate is retained and published.
The model/fallback plan is saved once before publication and cannot be replaced
by a late model response or delivery retry.

Inline jobs use the shared worker pool with nonblocking provider reservations.
Capacity limits account for review and classifier calls together. Review and
selection/publication dispatch alternate when both are runnable. No waiting
barrier, cooldown, or recovery intent holds a worker.

Source pushes do not replace inline rounds at any phase. Providers finish
against the frozen source commit and merge base; selection and publication keep
their results and text even if the PR changes. A finding sent after the source or
destination commit moved is posted as a regular PR comment with its original
commit and location instead of an inline comment. Scout sends no source-change
notice and does not automatically review each pushed commit.
A tagged review request creates a fresh round and records all its jobs atomically
with the processed comment ID/version, fencing any unfinished previous round or
pre-round inline job even if its provider or policy is no longer configured.

The publisher owns stable marker-bearing intents and returned comment IDs.
An ambiguous POST becomes unknown and must be reconciled before new comments on
that PR. A complete negative lookup permits a best-effort resend only if it began
after the settling deadline; finishing after the deadline cannot establish that
its earlier pages were current. The documented risk of a late duplicate remains.
Exhausted POST retries put the round in `publication_failed` while retaining the
unknown intents for operator resolution. Publication retries reuse saved
results and the exact selected payload. Operator commands resolve known outcomes
or retry delivery without rerunning the reviews. Supersession and draft/ignored
filters preserve unknown intents and canonical history. Closure pruning uses the
complete open-PR inventory before eligibility filtering.

`line_side = "NEW"` uses Bitbucket's `inline.to`; `line_side = "OLD"` uses
`inline.from`, including deletion-only changes. Historical comments use the
non-null anchor value: an explicit `inline.to = null` does not invalidate a
populated `inline.from`. Invalid locations are discarded
before selection. Bitbucket publication failures use the independent publication
budget; they never rerun an expensive provider review. Inline mode publishes no
Code Insights report and ignores the report-mode comment severity filter.

Scout enforces `review.max_findings` during output validation. If the provider
returns too many annotations, the review is rejected rather than truncated and
published.

Annotation volume is not expected to be a practical v1 issue because the
subagent review workflow is intentionally high-signal and normally produces only
a few findings.

## Queue and Concurrency

The queue is persistent in SQLite for v1.

Global concurrency:

```toml
[queue]
max_parallel_reviews = 4
retry_backoff_seconds = 300
```

The default global concurrency is configurable. A conservative starting value of
`4` is appropriate when both Codex and Claude are enabled with provider limits
of `2` each.

Provider concurrency:

```toml
[agents.codex]
max_parallel = 2
```

In report mode, the queue collapses multiple source commits for the same PR into
one active queue entry. If a PR receives several commits while Scout is behind, only
the newest commit needs review.

Queue semantics (source-commit replacement applies only in report mode):

- At most one active job exists for a given workspace, repository, PR, policy,
  schema, and provider.
- Worker scheduling claims from the global queue, not by looping providers in
  configured order. The oldest eligible job row is leased first by `created_at`
  and `id`, after filtering for provider-level `max_parallel`, provider
  cooldowns, and per-job retry backoff. A retryable failure uses its failure
  timestamp for queue ordering and is claimed after eligible pending work,
  which pushes failed work to the back of the queue.
- Later PRs can start when an older PR only has jobs for providers that are
  already running, at capacity, or in cooldown. Scout does not add artificial
  idle waiting for a PR group to complete before claiming the next eligible row.
- If the active job has not started, polling updates it to the newest source
  commit.
- If polling sees the same review identity that is already pending, running,
  publishing, or succeeded, it updates mutable PR metadata but does not
  supersede or requeue the job.
- If the active job is already running for an older commit, a newer commit marks
  that job as superseded.
- A superseded running job should be terminated early when practical.
- A superseded job must not publish results for the old commit, even if early
  termination fails and the provider later exits successfully.
- After a superseded job exits, the same queue identity is returned to `pending`
  for the newest commit.

Job states:

- `pending`
- `running`
- `reviewed` (inline result saved; round publication owns the next stage)
- `publishing`
- `succeeded`
- `failed_retryable`

`superseded` is a boolean flag on the job row rather than a separate status.
Leased work is represented by `status`, `leased_until`, and `lease_token`.
For `failed_retryable`, `leased_until` is reused as the retry-after timestamp.
Scout holds a nonblocking advisory runtime lock under `state_dir` while the
daemon is running. Startup recovery and the stop-time recovery command only
reset `running` or `publishing` rows after acquiring that lock, so a second
manual Scout process cannot clear live leases from the active daemon.

While a worker is active, a heartbeat renews its lease through repository
preparation, provider waits, execution, and publishing. Renewal checks the lease
token and review identity, so an old worker cannot extend another attempt's
lease. A temporary database error does not prove ownership was lost: the worker
retries renewal while the last confirmed lease is still valid. It stops if an
update rejects its ownership or that lease reaches its expiry deadline. Failed
renewals do not move the deadline forward. The scheduler also excludes job IDs
with active worker futures until their cleanup finishes; an expired lease must
not start a second worker that removes the first worker's worktree.

RPM upgrades preserve the configured SQLite database and user configuration.
Startup migrates report identities written before output modes existed to the
current report identity without queuing completed reviews again. This migration
also repairs databases whose table layout was already upgraded. Current report
and inline-comment identities remain unchanged. Recovery requeues interrupted
work; a package upgrade alone does not invalidate completed reviews.

Report-mode publication snapshots are stored in SQLite rather than the expiring provider run
directory. Each snapshot retains the validated review, original source commit,
rendered publication payloads, and audit metadata. Saving requires the current
lease and review-run identity; an existing snapshot cannot be overwritten.
A retry uses the saved payloads even if comment configuration or PR metadata has
changed, so findings cannot acquire new wording or a newer commit label halfway
through publication. Invalid saved data fails the job instead of regenerating
output that could duplicate comments already posted. Snapshots are retained
until the job is removed, cancelled, or moves to a new review run; ordinary
artifact retention does not remove them. Publication retry backoff and queue
scheduling still apply, but provider cooldown does not block saved payload
delivery. Replaying a snapshot needs no provider runner or configuration, so
removing the provider does not strand findings that have already been reviewed.

Pre-existing saved inline publication snapshots finish their original payloads
and inline locations without calling a provider again or substituting an
outdated-location comment. New inline reviews always use rounds.

Inline round results and selection plans use their separate durable records.
Before sending, Scout checks whether the PR remains open, non-draft, and eligible
under repository and branch rules. A council comment has its own check, because
a flagged draft PR can get the council (see "Feature Council"). Source and destination movement do not alter
publication or trigger a new review. The Bitbucket adapter sends path, line, and
side without binding a comment to the reviewed commit, so a mid-review push can
leave a comment pointing at changed code. Only a new explicit request reviews
that newer code. Publication-only tasks do not require a provider slot or wait
for a provider cooldown.

The snapshot also retains the audit entry. A crash after saving the snapshot but
before appending the JSONL log can omit that file entry; the review remains in
SQLite. Publication replay does not append another provider-usage record.

For explicit test runs, `scout --once --reset-state-db` deletes the configured
SQLite database and WAL/SHM sidecars after acquiring the same runtime lock. This
is intended for validating empty-database bootstrap behavior and is not used by
the systemd unit.

Retryable failures:

- Bitbucket 429 and 5xx responses.
- Network failures.
- Agent temporary failure.
- Provider rate limit or quota cooldown.
- Report publish timeout.

Permanent failures:

- Missing commit.
- Invalid repository configuration.
- Authentication failure requiring operator action.
- Schema-invalid output after the configured maximum attempts.
- Unsupported repository size or file size limit.

SQLite should use WAL mode. Transactions should be short. On startup, Scout
returns abandoned `running` and `publishing` rows to `pending` after acquiring
the runtime lock. The systemd unit also runs a best-effort `ExecStopPost`
recovery command so a normal `systemctl stop` leaves the queue clean. Leases
still expire as a backstop for unusual failures.

## State Model

SQLite is the v1 state store.

Current schema shape:

```sql
create table repositories (
  id integer primary key,
  workspace text not null,
  repo_slug text not null,
  clone_url text not null,
  enabled integer not null default 1,
  unique(workspace, repo_slug)
);

create table pull_request_state (
  id integer primary key,
  workspace text not null,
  repo_slug text not null,
  pr_id integer not null,
  title text,
  description text,
  source_branch text,
  destination_branch text,
  source_commit_hash text,
  destination_commit_hash text,
  merge_base_hash text,
  last_reviewed_commit_hash text,
  last_review_key text,
  last_seen_updated_on text,
  review_status text,
  last_report_id text,
  updated_at text not null,
  unique(workspace, repo_slug, pr_id)
);

create table review_jobs (
  id integer primary key,
  workspace text not null,
  repo_slug text not null,
  pr_id integer not null,
  title text,
  description text,
  source_branch text,
  target_source_commit_hash text not null,
  running_source_commit_hash text,
  destination_branch text,
  destination_commit_hash text,
  merge_base_hash text,
  reviewer_policy_version text not null,
  schema_version text not null,
  provider text not null,
  status text not null,
  superseded integer not null default 0,
  attempts integer not null default 0,
  leased_until text,
  lease_token text,
  target_review_key text not null,
  running_review_key text,
  error_message text,
  created_at text not null,
  updated_at text not null,
  unique(
    workspace,
    repo_slug,
    pr_id,
    reviewer_policy_version,
    schema_version,
    provider
  )
);

create table provider_state (
  provider text primary key,
  status text not null,
  cooldown_until text,
  last_error text,
  updated_at text not null
);
```

This schema keeps one active job row per PR/provider/review configuration. In
report mode, polling updates `target_source_commit_hash` to the newest commit.
If a worker starts a job, it copies `target_source_commit_hash` to `running_source_commit_hash` and
`target_review_key` to `running_review_key`. A poll that sees the same
`target_review_key` updates mutable PR metadata and returns without requeueing.
A poll that sees a newer review key while the job is running updates the target
fields and sets `superseded = 1`; the worker must then discard the stale result
and return the row to `pending` for the latest commit.

Queue claim and enqueue/update paths use `BEGIN IMMEDIATE` transactions to
serialize SQLite writers and avoid duplicate claims or duplicate active jobs.

## Readonly and Resource Controls

Because reviewed repositories are trusted by the operator, v1 does not require a
full hostile-code sandbox. Scout should still use layered controls:

- Detached worktree with readonly permissions where practical.
- Provider readonly/sandbox mode where supported.
- Dedicated service user.
- Minimal subprocess environment.
- No Bitbucket write token in provider subprocesses.
- Per-provider job timeout. Codex and Claude both default to 1800 seconds.
- Optional CPU and memory limits through systemd or future per-job execution.

Potential future hardening:

- `bubblewrap`
- `firejail`
- rootless Podman
- `systemd-run` transient per-job units
- readonly bind mounts
- network-disabled execution
- seccomp restrictions

## Git Safety Controls

Scout should avoid surprising git behavior:

- Do not run repository hooks.
- Avoid inherited credential helpers.
- Keep git credentials outside provider environments.
- Do not initialize submodules in v1.
- Do not fetch Git LFS objects in v1.

Submodules and LFS are out of scope for v1.

## Failure Handling

Scout should classify failures so operators can distinguish temporary runtime
problems from configuration problems. PR-level jobs should not become permanently
dead because of Git, DNS, SSH, or fetch instability. Persistent repository
configuration problems should be detected during setup or startup validation
rather than represented as permanent PR queue rows. The systemd unit uses
`scout --check-startup` before starting the daemon; that validates static config,
Bitbucket repository access, Git clone access, and provider startup checks.

Examples:

- Bitbucket 401/403: setup/startup validation failure until credentials or
  permissions are fixed.
- Bitbucket 429: retry after cooldown.
- Bitbucket 5xx: retry with backoff.
- Git network, DNS, SSH, fetch, or missing commit failures during review:
  retryable with backoff. Setup validation should catch persistent repository
  URL or SSH key misconfiguration before the service is started.
- Provider auth failure at startup: fail startup in report mode; in inline
  mode, record a cooldown and let rounds apply their provider recovery policy.
- Provider quota/rate limit: mark provider cooldown.
- Provider timeout: retryable with backoff.
- Invalid JSON or schema-invalid output: retryable with backoff.
- Invalid annotation location, or an `OLD` annotation in report mode: discard
  that annotation and publish any other valid findings. If no annotations
  remain, publish an approval with no findings. A Bitbucket rejection after this
  check follows normal retry handling.

Retryable failures update the job timestamp and set a retry-after delay, which
pushes that job behind other eligible queue work. Provider quota and rate-limit
errors set a provider cooldown and defer that provider's jobs without consuming
another attempt. Report-mode PR jobs do not become permanent solely because
they reached the configured attempt limit. Inline rounds finalize a provider as
failed when its attempts or recovery window are exhausted, so its outage cannot
prevent successful providers' results from being published.

## Observability

Scout should log structured events for:

- Poll cycle started/completed.
- Repository poll result.
- PR detected or changed.
- Job enqueued.
- Job claimed/running.
- Git fetch/worktree creation.
- Provider invocation started/completed.
- Output validation success/failure.
- Report publish success/failure.
- Annotation publish success/failure.
- Job succeeded/failed.
- Provider state changes.

Scout should log provider CLI inputs and outputs for operability:

- Prompt/context paths. Prompt text is written to per-run files and is not
  included in command argv.
- Provider command arguments after secret redaction.
- Provider stdout/stderr file paths.
- Parsed review metadata and local review-log entry.

Provider I/O logs must never include Bitbucket API credentials, SSH key material,
or provider API keys.

Scout also appends a durable local review record to
`state_dir/review-log.jsonl` after provider output validates and before
publishing starts. Each JSONL entry records timestamp, provider, workspace,
repository, PR, commit, recommendation, finding counts by reviewer and severity,
normalized provider token usage when available, and paths to raw provider
stdout/stderr logs. It stores paths and metadata, not raw provider log contents
or credential material.

Provider-attempt usage is also written to `state_dir/provider-usage.jsonl`.
Unlike the validated review log, this attempt log is written immediately after
the provider attempt finishes, so token consumption remains attributable to a
PR/provider even when schema validation or Bitbucket publishing later fails.
Each entry records timestamp, workspace, repo, PR, commit, provider, job id,
attempt number, status, raw log paths, and normalized usage when the provider
reported it. Council calls write entries with `kind` set to `council_member` or
`council_chair`, the council run ID, and the round. `--usage-summary` groups by
kind, so council tokens do not go silently into review totals. An entry without
`kind` is a review call.

Usage normalization is provider-specific:

- Claude: parse the CLI JSON envelope, preferring `modelUsage` totals because
  that captures subagent/model fan-out better than the top-level final-message
  usage field. Store input, output, cache creation, cache read, total tokens,
  model-level breakdown, and reported cost when present.
- Codex: parse the CLI's `tokens used` output when present. Store total tokens
  only unless Codex exposes a richer structured usage format later.

Cost is best-effort metadata. Relative expense should primarily use
`total_tokens` because subscription/logged-in modes may not report meaningful
per-run cost.

Local review log entries, provider usage records, and raw provider run
directories are retained for at most `service.retention_days`, defaulting to 7
days. Operators can compare PR/provider usage with `scout --usage-summary`, plus
optional `--repo` and `--pr` filters.

v1 can rely on journald. Later phases may add:

- Prometheus metrics endpoint.
- Prometheus textfile collector output.
- Admin CLI for resync, retry, and diagnostics.

## MCP Diagnostics Server

`scout --mcp-server` (unit `scout-mcp.service`) is an optional, read-only MCP
server for operators. It is a separate process. It is not part of the daemon,
and the daemon does not need it.

Protocol: a stateless subset of MCP Streamable HTTP. One endpoint, `POST /mcp`.
Each response is one `application/json` body. There are no SSE streams and no
sessions. `GET` gets 405. The server supports `initialize`, `ping`,
`tools/list`, `tools/call`, and notifications (202, no body). It has only tools:
no resources and no prompts. A tool failure is a tool result with `isError`.
The implementation uses only the standard library (`http.server`).

Invariants:

- Read-only. The server never calls `StateStore.initialize()`, never migrates,
  and never writes. Each tool call opens one short SQLite connection with
  `mode=ro` and one read transaction, so the server does not block WAL
  checkpoints of the daemon. A missing database or table gives a tool error.
- The server does not take the runtime lock. It reads `/proc/locks` to find if
  a Scout process holds `state_dir/scout.lock`. A lock attempt, also a shared
  one, could make the daemon fail its exclusive lock at startup.
- A bearer token is always necessary. It comes from the systemd credential
  `mcp.token_credential` and is compared in constant time. The server does not
  start without a non-empty token. There is no mode without authentication.
- The server answers 403 to a request with a non-loopback `Origin` header, to
  prevent DNS rebinding.
- The default listen address is `127.0.0.1`. The server has no TLS. For another
  address, the operator must use an SSH tunnel or a TLS reverse proxy.
- The server never returns credentials or the config file. It returns only the
  slug and `review_enabled` of each configured repository.
- `provider_run_output` reads only `*-stdout.log` and `*-stderr.log` files
  below `state_dir/runs`. It rejects paths that resolve outside that
  directory, ignores symbolic links, and returns only the end of each file.
- All list and text sizes have limits. A result tells when the server cut data.

The unit runs as the user of `scout.service`, with the same hardening. It does
not set `StateDirectory=`, because `scout.service` owns `/var/lib/scout`. The
state directory stays writable for the unit: a read-only SQLite connection to a
WAL database must create the `-wal` and `-shm` files when the daemon is
stopped.

## Security and Compliance Notes

Scout sends private repository content to the configured AI provider CLIs unless
those CLIs are backed by local models or an approved enterprise endpoint. This is
an explicit deployment consideration, not something Scout can hide.

Operators must ensure:

- Provider terms allow this use.
- Repository owners approve sending code to the chosen providers.
- When `[jira]` is set, ticket owners approve sending the text of the tickets
  that a PR refers to, including comments, parent, and linked issues, to the
  chosen providers. Excerpts can show up in PR comments.
- When the council is enabled, the same approval applies to every council
  member provider. Excerpts can show up in the council comment.
- Credentials are scoped appropriately.
- Logs do not contain secrets.
- Agent raw outputs and review audit entries are retained for no more than
  seven days by default and by configuration validation.

Credential rotation is deferred to a later phase. Any future credential pool
must be designed around legitimate account ownership and provider terms, not
quota bypassing.

## Phase Plan

### Phase 1: MVP

- Python daemon.
- EL9 native RPM.
- systemd service.
- TOML config.
- systemd credentials.
- Bitbucket polling with pagination and partial responses.
- SQLite state database and persistent queue.
- Queue collapse so only the newest commit per PR/provider/policy is reviewed.
- Superseded running reviews are terminated early when practical.
- Local git mirror and detached worktree.
- Freshening of local-clone `clone_url` sources before mirror updates.
- Per-mirror locking around clone, fetch, worktree add, and worktree removal.
- SSH git fetch authentication.
- Bitbucket basic auth with username/API key for API and Code Insights.
- Codex runner.
- Claude runner.
- Optional multi-provider mode that runs Codex and Claude independently for the
  same PR and publishes provider-specific reports.
- Codex supports `logged_in` and `api` authentication modes.
- Claude supports `logged_in` and `api` authentication modes.
- Codex review prompt using correctness, security, tests, performance,
  best-practices, and compatibility categories with LOC-scaled subagents.
- Strict JSON schema validation.
- Report result is `FAILED` when recommendation is `request_changes`, otherwise
  `PASSED`.
- Code Insights report publishing with provider-specific report IDs.
- Basic annotations.
- Configurable review concurrency, defaulting to 2 global workers.
- Provider-specific concurrency caps.
- Provider cooldown detection for usage-limit lockouts.
- Durable local review log and one-week retention for review artifacts.
- Per-PR/provider token usage logging and local usage summary command.
- Journald logging.

### Phase 2: Operational Hardening

- Separate webhook receiver.
- Gemini runner support.
- Configurable fallback provider strategy.
- Stronger sandboxing.
- Admin resync and manual retry commands.
- Metrics.
- Repo-level review config.
- Better quota and rate-limit classification.
- Report stale detection.
- More robust annotation reconciliation.

### Phase 3: Credential Pools

- Multiple credentials per provider.
- Policy-based credential eligibility.
- Per-credential concurrency.
- Per-credential cooldown.
- Quota-aware scheduling.
- Explicit compliance model for user OAuth credentials and API key pools.

## Deferred Decisions and Assumptions

The following future options and implementation assumptions should remain
visible, but they do not block the v1 build.

### Bitbucket API Permission Assumption

Bitbucket calls these credential permissions or scopes depending on credential
type. In this document, "scope" means the permissions granted to the Bitbucket
API key. For v1, assume the configured Bitbucket username/API key has all
permissions Scout needs:

- Read PR metadata.
- Read repository metadata.
- Publish Code Insights reports.
- Publish annotations.
- Write PR comments for critical findings.

Git fetch uses SSH separately, so the API key does not need to be used for clone
or fetch operations.

### Future Provider Strategy

v1 can run one configured provider or both Codex and Claude. Future options:

- Fallback chain across configured providers.
- Merged consensus across multiple providers.
- Provider chosen per repository.

### Sandboxing Depth

Minimum v1:

- Readonly worktree.
- Provider readonly mode where supported.
- Allowlisted environment.
- Timeouts.
- No Bitbucket write token in agent environment.

Future stronger isolation:

- Per-job container or sandbox.
- Network disabled for provider jobs.
- CPU and memory isolation.
- Separate transient runtime user.

### Queue Backend

v1 uses SQLite. Multi-node deployments should revisit PostgreSQL or an external
queue such as Redis, NATS, or SQS.

### RPM Dependency Strategy

v1 uses native EL9 RPM packaging. A bundled Python application layout may be
revisited if dependency availability becomes a major operational problem.
