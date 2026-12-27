"""§31/§41: model token usage and cost, as reported by the runner.

Everything here is synthetic: the runner's session list is a stub, and its
trajectory store is a SQLite database built at test time with the observed
schema.  No test reads the developer's real OpenClaw state.
"""

import json
import shutil
import sqlite3
import subprocess
from pathlib import Path
import pytest

from pap.usage import (
    probe_model_usage,
    session_failure,
    session_key,
    trajectory_tools,
    session_usage,
    trajectory_usage,
)

RUN = "run_20260913_051333_e03ac3"
SESSION = f"agent:personal-historian:pap-{RUN}"


def completed(command, returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(command, returncode, stdout=stdout, stderr=stderr)


def session_payload(**overrides):
    record = {
        "key": SESSION,
        "sessionId": "cb77ac79-47c6-4817-9ced-61eaac8354d1",
        "inputTokens": 106795,
        "outputTokens": 28800,
        "model": "test-model",
        "modelProvider": "test-provider",
    }
    record.update(overrides)
    return json.dumps({"count": 1, "sessions": [record]})


def write_trajectory(state_dir: Path, events, *, agent="personal-historian") -> Path:
    """Build the runner's store with the columns the real one has."""

    path = state_dir / "agents" / agent / "agent" / "openclaw-agent.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute(
        """CREATE TABLE trajectory_runtime_events (
             session_id TEXT NOT NULL,
             seq INTEGER NOT NULL,
             run_id TEXT,
             event_json TEXT NOT NULL,
             created_at INTEGER NOT NULL,
             PRIMARY KEY (session_id, seq)
           )"""
    )
    for index, event in enumerate(events):
        connection.execute(
            "INSERT INTO trajectory_runtime_events VALUES (?, ?, ?, ?, ?)",
            (
                event.get("sessionId", "cb77ac79"),
                index,
                event.get("runId"),
                json.dumps(event),
                1789276609741 + index,
            ),
        )
    connection.commit()
    connection.close()
    return path


def model_completed(key=SESSION, *, total=0.085265796):
    return {
        "type": "model.completed",
        "sessionKey": key,
        "sessionId": "cb77ac79",
        "data": {
            "aborted": False,
            "usage": {
                "input": 106795,
                "output": 28800,
                "cacheRead": 2223232,
                "cost": {"total": total},
            },
        },
    }


# --- the session key is the only thing that attributes usage to a run ---------

def test_the_session_key_names_one_run():
    assert session_key("personal-historian", RUN) == SESSION
    assert session_key("personal-historian", RUN) != session_key("personal-historian", RUN + "x")


def test_a_usage_command_is_issued_for_the_declared_agent():
    seen = {}

    def runner(command, **kwargs):
        seen["command"] = command
        return completed(command, 0, session_payload())

    session_usage("personal-historian", RUN, command_runner=runner)
    assert seen["command"][:4] == ["openclaw", "sessions", "--agent", "personal-historian"]
    assert "--json" in seen["command"]


def test_the_matching_session_is_read():
    usage = session_usage(
        "personal-historian", RUN,
        command_runner=lambda command, **kw: completed(command, 0, session_payload()),
    )
    assert usage == {
        "session_id": "cb77ac79-47c6-4817-9ced-61eaac8354d1",
        "input_tokens": 106795,
        "output_tokens": 28800,
        "model": "test-model",
        "provider": "test-provider",
    }


def test_another_runs_session_is_never_mistaken_for_this_one():
    """The list holds every session the agent has; only one belongs to this run."""

    payload = json.dumps({"sessions": [
        {"key": "agent:personal-historian:pap-run_other", "inputTokens": 5, "outputTokens": 6},
        {"key": SESSION, "inputTokens": 106795, "outputTokens": 28800},
    ]})
    usage = session_usage(
        "personal-historian", RUN,
        command_runner=lambda command, **kw: completed(command, 0, payload),
    )
    assert usage["input_tokens"] == 106795


def test_unreadable_session_output_reads_as_no_usage():
    cases = [
        completed(["openclaw"], 1, ""),                       # the runner failed
        completed(["openclaw"], 0, "not json"),               # nothing to parse
        completed(["openclaw"], 0, '{"sessions": "nope"}'),   # unexpected shape
        completed(["openclaw"], 0, '{"sessions": []}'),       # the run is absent
    ]
    for case in cases:
        assert session_usage(
            "personal-historian", RUN,
            command_runner=lambda command, _case=case, **kw: _case,
        ) is None


def test_a_missing_or_failing_runner_is_not_an_error():
    def missing(command, **kwargs):
        raise FileNotFoundError("openclaw not found")

    def timing_out(command, **kwargs):
        raise subprocess.TimeoutExpired(command, 1)

    assert session_usage("personal-historian", RUN, command_runner=missing) is None
    assert session_usage("personal-historian", RUN, command_runner=timing_out) is None


def test_impossible_counts_are_not_reported_as_measurements():
    payload = json.dumps({"sessions": [
        {"key": SESSION, "inputTokens": -1, "outputTokens": "many", "model": 7},
    ]})
    usage = session_usage(
        "personal-historian", RUN,
        command_runner=lambda command, **kw: completed(command, 0, payload),
    )
    assert usage["input_tokens"] is None
    assert usage["output_tokens"] is None
    assert usage["model"] is None


# --- the trajectory store supplies the cost -----------------------------------

def test_the_trajectory_store_reports_the_runs_cost(tmp_path):
    write_trajectory(tmp_path, [
        {"type": "session.started", "sessionKey": SESSION},
        model_completed(),
        {"type": "session.ended", "sessionKey": SESSION},
    ])
    assert trajectory_usage("personal-historian", RUN, state_dir=tmp_path) == {
        "input_tokens": 106795,
        "output_tokens": 28800,
        "cache_read_tokens": 2223232,
        "cache_write_tokens": None,
        "reasoning_tokens": None,
        "cost": 0.085265796,
    }


def test_another_sessions_completed_call_is_ignored(tmp_path):
    write_trajectory(tmp_path, [
        model_completed("agent:personal-historian:pap-run_other", total=99.0),
        model_completed(),
    ])
    assert trajectory_usage("personal-historian", RUN, state_dir=tmp_path)["cost"] == 0.085265796


def test_a_store_without_this_run_reports_nothing(tmp_path):
    write_trajectory(tmp_path, [{"type": "session.started", "sessionKey": SESSION}])
    assert trajectory_usage("personal-historian", RUN, state_dir=tmp_path) is None


def test_trajectory_tools_keep_only_metadata_and_one_runs_lifecycle(tmp_path):
    write_trajectory(tmp_path, [
        {"type": "tool.call", "sessionKey": SESSION, "ts": "2026-09-20T10:00:00Z", "data": {
            "toolCallId": "call_good", "name": "web_search", "args": {"query": "private input"},
        }},
        {"type": "tool.result", "sessionKey": SESSION, "ts": "2026-09-20T10:00:01Z", "data": {
            "toolCallId": "call_good", "name": "web_search", "success": True,
            "result": {"content": [{"text": "private result"}]},
        }},
        {"type": "tool.call", "sessionKey": "agent:personal-historian:pap-other", "data": {
            "toolCallId": "call_other", "name": "exec", "args": {"command": "do not include"},
        }},
        {"type": "tool.call", "sessionKey": SESSION, "ts": "2026-09-20T10:01:00Z", "data": {
            "toolCallId": "call_incomplete", "name": "exec", "args": {"command": "still running"},
        }},
    ])

    tools = trajectory_tools("personal-historian", RUN, state_dir=tmp_path)
    assert [item["tool_call_id"] for item in tools] == ["call_good", "call_incomplete"]
    assert tools[0]["name"] == "web_search"
    assert tools[0]["success"] is True
    assert tools[0]["duration_ms"] == 1000
    assert tools[0]["arguments"]["bytes"] > 0
    assert "private input" not in json.dumps(tools)
    assert "private result" not in json.dumps(tools)
    assert tools[1]["started_at"] == "2026-09-20T10:01:00+00:00"
    assert "completed_at" not in tools[1]


def test_a_missing_store_is_not_an_error(tmp_path):
    assert trajectory_usage("personal-historian", RUN, state_dir=tmp_path / "absent") is None


def test_a_store_with_an_unfamiliar_schema_is_not_an_error(tmp_path):
    """The store belongs to the runner; if it moves on, PAP simply has no cost."""

    path = tmp_path / "agents" / "personal-historian" / "agent" / "openclaw-agent.sqlite"
    path.parent.mkdir(parents=True)
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE something_else (a TEXT)")
    connection.commit()
    connection.close()
    assert trajectory_usage("personal-historian", RUN, state_dir=tmp_path) is None


# --- the two surfaces cover each other ----------------------------------------

def test_both_surfaces_are_merged_into_one_record(tmp_path):
    write_trajectory(tmp_path, [model_completed()])
    probe = probe_model_usage(
        "personal-historian", RUN,
        command_runner=lambda command, **kw: completed(command, 0, session_payload()),
        state_dir=tmp_path,
    )
    assert probe["input_tokens"] == 106795
    assert probe["output_tokens"] == 28800
    assert probe["cost"] == 0.085265796
    assert probe["provider"] == "test-provider"
    assert probe["session_key"] == SESSION
    assert probe["source"] == "openclaw.sessions+openclaw.trajectory"


def test_the_store_still_answers_when_the_cli_does_not(tmp_path):
    write_trajectory(tmp_path, [model_completed()])

    def unavailable(command, **kwargs):
        raise FileNotFoundError("openclaw not found")

    probe = probe_model_usage("personal-historian", RUN, command_runner=unavailable, state_dir=tmp_path)
    assert probe["input_tokens"] == 106795
    assert probe["cost"] == 0.085265796
    assert probe["source"] == "openclaw.trajectory"


def test_the_cli_still_answers_when_the_store_does_not(tmp_path):
    probe = probe_model_usage(
        "personal-historian", RUN,
        command_runner=lambda command, **kw: completed(command, 0, session_payload()),
        state_dir=tmp_path,
    )
    assert probe["source"] == "openclaw.sessions"
    # Cost is unmeasurable here, and an unmeasurable cost is not zero.
    assert "cost" not in probe


def test_nothing_readable_is_no_usage_at_all(tmp_path):
    def unavailable(command, **kwargs):
        raise FileNotFoundError("openclaw not found")

    assert probe_model_usage(
        "personal-historian", RUN, command_runner=unavailable, state_dir=tmp_path,
    ) is None


# --- the run's terminal provider failure, read from its own transcript --------

WH_RUN = "run_20260918_000701_bc96f2"
WH_SESSION = session_key("world-historian", WH_RUN)


def write_transcript(state_dir: Path, events, *, agent="world-historian", session=WH_SESSION) -> Path:
    """Build the runner's session + transcript store with the observed schema."""

    path = state_dir / "agents" / agent / "agent" / "openclaw-agent.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE session_nodes (session_key TEXT PRIMARY KEY, current_session_id TEXT NOT NULL)"
    )
    connection.execute(
        """CREATE TABLE transcript_events (
             session_id TEXT NOT NULL,
             seq INTEGER NOT NULL,
             event_json TEXT NOT NULL,
             PRIMARY KEY (session_id, seq)
           )"""
    )
    connection.execute("INSERT INTO session_nodes VALUES (?, ?)", (session, "d6294eb2"))
    for index, event in enumerate(events):
        connection.execute(
            "INSERT INTO transcript_events VALUES (?, ?, ?)",
            ("d6294eb2", index, json.dumps(event)),
        )
    connection.commit()
    connection.close()
    return path


def test_a_provider_refusal_is_read_from_the_run_transcript(tmp_path):
    write_transcript(
        tmp_path,
        [
            {"type": "message", "message": {"role": "toolResult", "content": [{"type": "text", "text": "ok"}]}},
            {"type": "message", "message": {
                "role": "assistant", "stopReason": "error",
                "errorMessage": "Output data may contain inappropriate content.",
                "errorCode": "data_inspection_failed",
            }},
        ],
    )
    assert session_failure("world-historian", WH_RUN, state_dir=tmp_path) == (
        "data_inspection_failed: Output data may contain inappropriate content."
    )


def test_a_settled_turn_reports_no_failure(tmp_path):
    write_transcript(
        tmp_path,
        [{"type": "message", "message": {"role": "assistant", "stopReason": "stop"}}],
    )
    assert session_failure("world-historian", WH_RUN, state_dir=tmp_path) is None


def test_another_runs_session_key_is_not_this_runs_failure(tmp_path):
    write_transcript(tmp_path, [{"type": "message", "message": {
        "role": "assistant", "stopReason": "error", "errorMessage": "Output data may contain inappropriate content.",
    }}])
    assert session_failure("world-historian", "run_20260918_999999_zzzzzz", state_dir=tmp_path) is None


def test_an_unreadable_store_is_no_failure_reading_at_all(tmp_path):
    assert session_failure("world-historian", WH_RUN, state_dir=tmp_path / "absent") is None


# --- a ULID run id keeps one canonical key, the one the runner stores ----------

ULID_RUN = "01M2Y5GVCJM7722SW9X5Q2Z830"
ULID_SESSION = "agent:world-historian:pap-01m2y5gvcjm7722sw9x5q2z830"


def test_the_session_key_is_canonical_lower_case():
    """An upper-case ULID run id must not split PAP from the runner's record."""

    assert session_key("world-historian", ULID_RUN) == ULID_SESSION
    # The legacy lower-case scheme is unchanged by the canonicalisation.
    assert session_key("personal-historian", RUN) == SESSION


def test_a_ulid_run_reads_its_session_listed_under_the_lower_case_key():
    payload = json.dumps({"count": 1, "sessions": [
        {"key": ULID_SESSION, "sessionId": "3854982b", "inputTokens": 10, "outputTokens": 20},
    ]})
    usage = session_usage(
        "world-historian", ULID_RUN,
        command_runner=lambda command, **kw: completed(command, 0, payload),
    )
    assert usage["input_tokens"] == 10
    assert usage["output_tokens"] == 20


def test_a_ulid_run_reads_its_cost_from_the_store(tmp_path):
    write_trajectory(tmp_path, [model_completed(ULID_SESSION)], agent="world-historian")
    assert trajectory_usage("world-historian", ULID_RUN, state_dir=tmp_path)["cost"] == 0.085265796


def test_a_ulid_run_reads_its_provider_refusal(tmp_path):
    """The refusal must reach PAP so the run is not filed as plain transport trouble."""

    write_transcript(
        tmp_path,
        [{"type": "message", "message": {
            "role": "assistant", "stopReason": "error",
            "errorMessage": "Output data may contain inappropriate content.",
            "errorCode": "data_inspection_failed",
        }}],
        session=ULID_SESSION,
    )
    assert session_failure("world-historian", ULID_RUN, state_dir=tmp_path) == (
        "data_inspection_failed: Output data may contain inappropriate content."
    )


@pytest.mark.parametrize("empty_transcript", [False, True])
def test_session_failure_falls_back_to_latest_trajectory_error(tmp_path, empty_transcript):
    path = write_transcript(tmp_path, [{"message": {"stopReason": "stop"}}])
    with sqlite3.connect(path) as connection:
        if empty_transcript:
            connection.execute("ALTER TABLE transcript_events ADD COLUMN event_zstd BLOB")
            connection.execute("UPDATE transcript_events SET event_json = '', event_zstd = ?", (b"compressed",))
        connection.execute("CREATE TABLE trajectory_runtime_events (session_id TEXT, seq INTEGER, event_json TEXT)")
        events = [
            ("d6294eb2", {"type": "model.completed", "data": {"errorMessage": "older error"}}),
            ("d6294eb2", {"type": "model.completed", "data": {"stopReason": "error", "messagesSnapshot": [
                {"role": "assistant", "stopReason": "error", "errorMessage": "Output data may contain inappropriate content.",
                 "errorCode": "data_inspection_failed"},
            ]}}),
            ("d6294eb2", {"type": "model.completed", "data": {"stopReason": "stop"}}),
            ("d6294eb2", {"type": "tool.result", "data": {"errorMessage": "tool error"}}),
            ("another-session", {"type": "model.completed", "data": {"errorMessage": "unrelated"}}),
        ]
        for seq, (session, event) in enumerate(events):
            connection.execute("INSERT INTO trajectory_runtime_events VALUES (?, ?, ?)", (session, seq, json.dumps(event)))
    expected = "data_inspection_failed: Output data may contain inappropriate content."
    assert session_failure("world-historian", WH_RUN, state_dir=tmp_path) == expected
    # A transcript failure remains authoritative even when trajectory data exists.
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE transcript_events SET event_json = ?", (json.dumps({
            "message": {"stopReason": "error", "errorMessage": "transcript error"},
        }),))
    assert session_failure("world-historian", WH_RUN, state_dir=tmp_path) == "transcript error"


def test_session_failure_tolerates_unknown_trajectory_columns(tmp_path):
    path = write_transcript(tmp_path, [])
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE trajectory_runtime_events (unknown TEXT)")
    assert session_failure("world-historian", WH_RUN, state_dir=tmp_path) is None


@pytest.mark.parametrize("data", [
    {"stopReason": "error", "errorMessage": "provider refusal"},
    {"error": "provider refusal"},
    {"error": {"message": "provider refusal"}},
])
def test_session_failure_reads_trajectory_error_fields(tmp_path, data):
    path = write_transcript(tmp_path, [])
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE trajectory_runtime_events (session_id TEXT, seq INTEGER, event_json TEXT)")
        connection.execute("INSERT INTO trajectory_runtime_events VALUES (?, ?, ?)", (
            "d6294eb2", 1, json.dumps({"type": "model.completed", "data": data}),
        ))
    assert session_failure("world-historian", WH_RUN, state_dir=tmp_path) == "provider refusal"


@pytest.mark.skipif(shutil.which("zstd") is None, reason="system zstd unavailable")
def test_session_failure_reads_compressed_transcript(tmp_path):
    path = write_transcript(tmp_path, [])
    def compress(raw):
        return subprocess.run(["zstd", "--stdout"], input=raw,
                              capture_output=True, check=True).stdout

    refusal = {"type": "message", "message": {
        "role": "assistant", "stopReason": "error",
        "errorMessage": "Output data may contain inappropriate content.",
        "errorCode": "data_inspection_failed",
    }}
    with sqlite3.connect(path) as connection:
        connection.execute("ALTER TABLE transcript_events ADD COLUMN event_zstd BLOB")
        frames = [compress(json.dumps(refusal).encode()), compress(b"not JSON"), b"invalid frame"]
        for seq, frame in enumerate(frames):
            connection.execute("INSERT INTO transcript_events VALUES (?, ?, ?, ?)",
                               ("d6294eb2", seq, "", frame))
        connection.execute("INSERT INTO transcript_events VALUES (?, ?, ?, ?)", (
            "another-session", 10, "", compress(json.dumps({"message": {
                "stopReason": "error", "errorMessage": "unrelated refusal",
            }}).encode()),
        ))
        connection.execute("CREATE TABLE trajectory_runtime_events (session_id TEXT, seq INTEGER, event_json TEXT)")
        connection.execute("INSERT INTO trajectory_runtime_events VALUES (?, ?, ?)", (
            "d6294eb2", 1, json.dumps({"type": "model.completed", "data": {"errorMessage": "trajectory error"}}),
        ))
    assert session_failure("world-historian", WH_RUN, state_dir=tmp_path) == (
        "data_inspection_failed: Output data may contain inappropriate content."
    )
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE transcript_events SET event_json = ? WHERE session_id = ? AND seq = 0", (
            json.dumps({"message": {"stopReason": "error", "errorMessage": "uncompressed error"}}), "d6294eb2",
        ))
    assert session_failure("world-historian", WH_RUN, state_dir=tmp_path) == "uncompressed error"


@pytest.mark.parametrize("failure", [FileNotFoundError(), subprocess.TimeoutExpired("zstd", 5),
                                     subprocess.CalledProcessError(1, "zstd")])
def test_session_failure_skips_unavailable_decoder(tmp_path, monkeypatch, failure):
    path = write_transcript(tmp_path, [])
    with sqlite3.connect(path) as connection:
        connection.execute("ALTER TABLE transcript_events ADD COLUMN event_zstd BLOB")
        connection.execute("INSERT INTO transcript_events VALUES (?, ?, ?, ?)", ("d6294eb2", 0, "", b"frame"))
        connection.execute("CREATE TABLE trajectory_runtime_events (session_id TEXT, seq INTEGER, event_json TEXT)")
        connection.execute("INSERT INTO trajectory_runtime_events VALUES (?, ?, ?)", (
            "d6294eb2", 1, json.dumps({"type": "model.completed", "data": {"errorMessage": "trajectory error"}}),
        ))
    def unavailable(*args, **kwargs):
        assert args[0] == ["zstd", "-d", "--stdout"]
        assert kwargs == {"input": b"frame", "capture_output": True, "timeout": 5}
        raise failure
    monkeypatch.setattr("pap.usage.subprocess.run", unavailable)
    assert session_failure("world-historian", WH_RUN, state_dir=tmp_path) == "trajectory error"


@pytest.mark.parametrize(("start", "end", "duration"), [
    ("2026-01-01T10:00:00", "2026-01-01T10:00:02Z", None),
    ("2026-01-01T10:00:00Z", "2026-01-01T10:00:02", None),
    ("bad", "2026-01-01T10:00:02Z", None),
    ("2026-01-01T10:00:00+08:00", "2026-01-01T02:00:02Z", 2000),
    ("0001-01-01T00:00:00+01:00", "2026-01-01T10:00:02Z", None),
])
def test_trajectory_does_not_guess_duration_for_unknown_offsets(tmp_path, start, end, duration):
    write_trajectory(tmp_path, [
        {"type": kind, "sessionKey": SESSION, "ts": stamp,
         "data": {"toolCallId": "mixed", "name": "lookup", "success": True}}
        for kind, stamp in [("tool.call", start), ("tool.result", end)]
    ])
    tool, = trajectory_tools("personal-historian", RUN, state_dir=tmp_path)
    assert tool["success"] and tool["duration_ms"] == duration
    for key in ("started_at", "completed_at"):
        assert tool[key] is None or tool[key].endswith("+00:00")
