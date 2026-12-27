# Personal Agent Platform (PAP)

PAP provides declarative agents, a single scheduler, run records, an artifact log, and isolated state. It is a code template: no personal files, credentials, delivery targets, or model routes are required to inspect and validate it.

## Set up with Codex

Clone the repository, open it in Codex, and ask:

> Read AGENTS.md and help me configure this PAP checkout. Show me the available agents, let me choose which ones to enable, then validate the local setup. Keep my paths, accounts, and private data out of Git.

Codex should complete the local setup interactively. The tracked manifests ship with every agent disabled. Configuration goes in ignored `var/config/agents.yaml`; the example is [config/agents.example.yaml](config/agents.example.yaml). Do not enable every agent unless you want all of their scheduled jobs.

## Agents

| Agent | Capability |
| --- | --- |
| `cadre-tracker` | Temporal cadre tenure graph, overlap inference, and shockwave alerts |
| `compiler-news` | AI compiler and HPC news brief |
| `intelligence` | High value changes tied to selected context |
| `investment-specialist` | Cross-market research de-hydration, deterministic quant scans, and falsifiable thesis tracking |
| `librarian` | Reading capture and provenance search |
| `personal-data-sync` | Personal Data Full Sync (PDFS): local-first Medallion store, L4/L5 security sanitization, panorama snapshot compiler, and read-only MCP tools |
| `personal-historian` | Personal event cards and period summaries |
| `red-team` | Adversarial review on request |
| `serendipity` | Cross-context connections |
| `wechat-archivist` | Local incremental WeChat archive, when explicitly configured |
| `world-historian` | Sourced public events, claims, threads, and reports |

Agent definitions and reusable skills live under `agents/<name>/`. Set `agents.<name>.enabled: true` in `var/config/agents.yaml` to activate one. Enabling an agent makes its manifest jobs eligible for `pap tick`; a job with `enabled: false` stays off. Existing model selection is delegated to the user's OpenClaw configuration. Job-specific models may be set later in a local deployment, but provider names from this project's author are not shipped as defaults.

## Local commands

```bash
make setup
.venv/bin/pap validate
.venv/bin/pap agents
.venv/bin/pap jobs
.venv/bin/pap tick --dry-run
make test
```

`make setup` creates `.venv` and installs the package. `pap validate` checks manifests. `pap tick --dry-run` previews due jobs without executing or delivering them. For scheduled use, run `.venv/bin/pap tick` once per minute from the repository root through your own cron or service after selecting agents and configuring any delivery channel. PAP is the only scheduler for manifest jobs; do not duplicate them as OpenClaw automations.

Install skills into already created OpenClaw agent workspaces:

```bash
python3 scripts/install_agents.py --list-only
python3 scripts/install_agents.py --apply --openclaw-home "$HOME/.openclaw"
```

The installer only manages skills for enabled agents. It does not create OpenClaw agents, credentials, automations, or scheduled jobs. Both `--list-only` and the default dry run show per-file changes. On `--apply`, each workspace records the installed paths, SHA-256 digests and modes in `.pap-skills.json`. Identical files from an earlier installation can be adopted. Only unchanged managed files are updated or retired.

A conflict blocks that workspace and makes `--apply` return a nonzero status. Back up local edits, then restore the previous installed version or merge the edits and put the desired version in place. Move unrelated conflicting files out of the managed path. Preview again before applying. Files absent from both the receipt and the new release are left alone.

## Local configuration

All runtime state and local activation settings belong under ignored `var/`. `.env` files are ignored too. `var/config/agents.yaml` accepts per-agent `enabled`, `provider_rejection_fallback`, and per-job `jobs.<job-name>.model` overrides — this is where a deployment pins job-specific model routes, since tracked manifests ship without them. Set `PAP_ROOT` to the absolute checkout path when skills or services run outside the repository. Set `PAP_VAULT` only if you opt into Obsidian context. The personal history lookup reads only files named in the path-separated `PAP_PERSONAL_INPUTS`. The WeChat archivist requires `WECHAT_DBROOT` and `WECHAT_KEYS`. Outbound delivery requires `PAP_OPENCLAW_CHANNEL`, `PAP_OPENCLAW_ACCOUNT`, and `PAP_OPENCLAW_DELIVERY_TARGET` in the local environment. Never commit these values.

Set per-job `delivery_target`, `delivery_channel`, and `delivery_account` in ignored `var/config/agents.yaml` under `agents.<agent>.jobs.<job-name>` for deployment-local routing. Each is an optional non-empty string overriding its global delivery default for immediate and deferred delivery. Tracked manifests must not carry account IDs.

OpenClaw uses one isolated session per run, including a retry of that run. Omit `attach_to_session` or set it to `false`. Scheduled jobs have no originating conversation, so validation rejects `attach_to_session: true` and `delivery: origin`. Use `delivery: local` to keep normal output local or `user-home` for scheduled delivery. A separate `notify` route only handles readiness reminders. Manual invocations print their results locally.

`pap jobs`, the installer and the task page show the scheduled route without the recipient. Job overrides take precedence over `pap tick --delivery-target` and the environment. Deferred messages keep their target and explicit overrides, and resolve missing channel/account defaults when claimed. The task page now follows these settings and ignores the former display-only top-level `delivery` block.

The World Historian database defaults to `var/world-historian/chronicle.sqlite`. The disabled snapshot job creates a local SQLite backup; it does not push to a remote destination. The Obsidian dashboard in `obsidian/world-historian-dashboard/` is optional.

The Investment Specialist ledger defaults to `var/investment-specialist/ledger.sqlite` (or `${PAP_DATA_DIR}/investment-specialist/` when set); its watchlist, feeds, inbox, and snapshots all stay under that ignored directory. The optional online ingest stack (pdfplumber, pypdf, pypdfium2, feedparser, httpx — permissive licenses only) installs with `pip install -e '.[invest]'`; market quote backends (baostock/akshare/yfinance) are imported at runtime only when configured.

### Job prerequisites

Use `pap jobs` or `python3 scripts/install_agents.py --list-only` to inspect local prerequisites before enabling jobs. `pap validate` lists missing prerequisites for active jobs. Its `--json` output includes each job's `readiness` and `missing` fields. `pap tick --dry-run` includes the same checks for due jobs. Validation does not run commands, open the input files, contact services or verify logins.

A command job checks its literal executable. Jobs can also declare lists of `requires_commands`, `requires_files`, `requires_dirs` and `requires_env`. Relative paths start at the repository root. In requirement paths, use `${HOME}`, `${PAP_ROOT}` or `${NAME:-relative/default}`. The actual command arguments are passed literally. Missing prerequisites yield `skipped` with failure kind `config` on both manual job runs and scheduled runs. A later slot checks again.

For example, the Weibo job needs a separate global skill script, `opencli` and a configured browser bridge. To opt out on this machine, set `agents.world-historian.jobs.weibo-archive-daily.enabled: false` in `var/config/agents.yaml`. Remove that override to restore the manifest setting. A local override cannot activate a manifest-disabled job. This setting applies to new runs and leaves previously queued deliveries intact.

### Delivery recovery

Immediate and scheduled sends share the same queue. A definite failure retries only the affected branch after five minutes. Readiness reminders are retired if a newer run supersedes them. `pap tick` exits nonzero for failed jobs, failed deliveries, retries, exhausted attempts, unknown outcomes or audit errors, including ticks that only process the queue. `pap runs RUN_ID` shows the model status and the latest delivery status of each branch separately.

Each queued branch has a stable message ID. PAP records each attempt before calling OpenClaw, retains up to 1,024 recent receipts without message text or recipient, and preserves damaged queues beside the original as `delivery-queue.json.corrupt-*`. The queue contains private content. Keep it and any recovery files under ignored `var/state/`.

Use `pap delivery list` to see outstanding message IDs and statuses. A timeout or an interrupted send can leave an `unknown` outcome. PAP will not retry it automatically. Check the channel history first. Run `pap delivery resolve ID --outcome sent` to acknowledge delivery, or `pap delivery resolve ID --outcome not-sent` to allow the next eligible retry within the three-attempt budget. Neither command sends a message.

For `intelligence` and `serendipity`, a gate allowance must match the run and a candidate in its prepared context. Each attempt, including a queued retry, rechecks that allowance before sending. A missing or conflicting decision retires the pending message as `superseded`. This includes older queued briefs without a candidate ID. Only a successful delivery counts toward future evidence-pair deduplication.

### Weekly note conflicts

Personal Historian replaces a weekly Obsidian note only when its path and content match the previous publication receipt. A first-time collision, a legacy note without a receipt, or a manual edit leaves the note intact. On `projection_conflict`, compare the private draft at `metadata.pending_path` with the vault note. To resume automatic updates, move the annotated copy to a separate filename, rerun the renderer for that week, and keep manual notes in the separate file.

## Sharing this project

Share a fresh checkout or an archive of the current files without `.git/`, `var/`, `.venv/`, `.env*`, local media, or OpenClaw trajectories. Previous Git history may contain earlier personal paths or data; a new repository should start from a clean snapshot rather than pushing this history. Run `python3 scripts/check_release.py` before sharing.

Architecture and protocol details are in `docs/`. This repository's `AGENTS.md` is the setup contract for Codex; users may customize their local installation without changing tracked defaults.

### Maintaining the optional GitHub mirror

[Sync Mirror from GitCode](.github/workflows/sync-gitcode.yml) runs every three hours when the repository variable `GITCODE_REPO_URL` is set. GitCode owns all branches and tags. The mirror copies rewrites and deletions, so changes made only on GitHub can be lost.

Under **Settings → Secrets and variables → Actions**, set `GITCODE_REPO_URL` to the GitCode HTTPS clone URL without credentials. Store a read token for the source in `GITCODE_TOKEN`. For `GH_MIRROR_TOKEN`, use a fine-grained personal access token limited to the destination repository with [Contents and Workflows set to Read and write](https://docs.github.com/en/rest/git/refs#update-a-reference).

After rotating the secret, open **Actions → Sync Mirror from GitCode → Run workflow** on the default branch. Check the summary for `GH_MIRROR_TOKEN`, the verified branch and tag count, and the expected commit. If the token is missing or invalid, the built-in `GITHUB_TOKEN` can sync ordinary changes but cannot update workflow files. [Pushes using the built-in token](https://docs.github.com/en/actions/concepts/security/github_token) also skip push-triggered CI.
