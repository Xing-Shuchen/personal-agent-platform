# Follow bundle fields

Persist with:

```bash
"$PAP_ROOT/.venv/bin/python" \
  "$PAP_ROOT/agents/world-historian/runtime/cli.py" store-bundle --json <path>
```

Use `search` and `thread` first, then identify existing objects by ID. A follow
bundle normally contains `sources`, `events`, and `claims`; an event attaches to
one or more existing threads through `thread_refs`.

To revise a report, upsert the old claim ID with `status: superseded` or
`disputed` and, when known, `superseded_by`; insert the new claim separately.
A claim ID retains its original statement, event and source. Replaying the
same evidence preserves omitted review fields. Set `superseded_by` to JSON
`null` to clear the link explicitly. Required fields such as `confidence`
and `status` cannot be cleared.

To close an investigation question, include a
top-level `questions` item with `thread_ref`, the same `question`,
`status: answered`, and `answer_event_ref`.

Potential expansions belong in `discovery_candidates` with `candidate_type`,
`title`, `relation_score`, `payload`, and `status: candidate`. Promote them to
threads only within the expansion budget.

When a committed bundle modifies an existing thread (attached events, claim
changes, answered questions, watch queries), the runtime automatically
re-renders that thread's Obsidian file — no extra step is needed. Bundles
that touch no thread write nothing.
