---
name: news-feeds
description: Deterministic RSS/Atom ingestion into the Chronicle sources table; runs on a schedule before follow work.
---

# Ingest configured RSS feeds

This job is deterministic and runs through the manifest's `runner: command`:
there is no model turn and zero model tokens. The declared argv is exactly:

```text
.venv/bin/python agents/world-historian/runtime/cli.py feeds update
```

PAP executes that argv from the repository root. It fetches all `kind: rss`
sources from this profile's `config.yaml`; per-feed failures are reported by
the command and do not cause an in-run retry. Its JSON stdout stays local, so
ingestion is never interruption-worthy; `news-follow` decides what matters.

This skill file remains as the job's audit trail and is validated before the
command is launched; it is not supplied to a model.

Optional local file `var/config/world-historian-politics.yaml` accepts
`cadres: true` for senior personnel discovery and `committees` as rows such as
`[banking.senate.gov, Elizabeth Warren, 沃伦, A]`. The rows are monitoring seeds.
Four hourly batches use Google News RSS for committee domains and names,
sharing the ordinary fetch, error reporting and source deduplication path.
Use `feeds recent --politics` to include matching titles beyond the ordinary
result limit. No file means no extra network requests.

With `cadres: true`, one additional Google News search rotates among China
Economic Net, People's Daily personnel news, CCDI and the Supreme People's
Procuratorate. At 06, 12 and 18 local time, existing feed runs also check
https://ccporg.org/events.json for seven calendar days of senior personnel
leads. Set `ccporg: false` to disable the index. The RSS inbox stores the
original link and event date (midnight China time is a date placeholder).
The index's rank, identity and career fields require independent verification.
