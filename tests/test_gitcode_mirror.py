"""Exercise the real mirror workflow against disposable, file-only Git remotes."""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml


WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/sync-gitcode.yml"
SOURCE = "https://gitcode.com/example/source.git"
TARGET = "https://github.com/example/target.git"


def _executable(path: Path, body: str):
    path.write_text("#!/bin/bash\nset -eu\n" + body, encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def mirror(tmp_path):
    source = tmp_path / "source"
    target = tmp_path / "target.git"
    runner = tmp_path / "runner"
    runner.mkdir()
    binaries = tmp_path / "bin"
    binaries.mkdir()
    env = {
        "HOME": str(tmp_path), "PATH": os.environ["PATH"], "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_ALLOW_PROTOCOL": "file",
        "GIT_AUTHOR_NAME": "Mirror", "GIT_AUTHOR_EMAIL": "mirror@example.invalid",
        "GIT_COMMITTER_NAME": "Mirror", "GIT_COMMITTER_EMAIL": "mirror@example.invalid",
    }

    def git(path, *args):
        return subprocess.run(
            ["git", "-C", str(path), *args], env=env, capture_output=True, text=True, check=True
        ).stdout.strip()

    git(tmp_path, "init", "--initial-branch=main", str(source))
    git(source, "commit", "--allow-empty", "-m", "base")
    git(source, "tag", "-a", "release", "-m", "annotated tag")
    git(tmp_path, "clone", "--bare", str(source), str(target))
    git(target, "branch", "retired")
    git(target, "tag", "old")
    git(target, "update-ref", "refs/notes/keep", "main")
    git(source, "commit", "--allow-empty", "-m", "change")
    git(source, "branch", "feature/next")
    git(source, "tag", "current")
    git(source, "update-ref", "refs/notes/private", "main")
    for path, url in ((source, SOURCE), (target, TARGET)):
        git(tmp_path, "config", "--global", f"url.{path.as_uri()}.insteadOf", url)

    # The Git wrapper injects transport failures but delegates the real
    # fetch, atomic push, server-side hooks and ref comparison to Git.
    _executable(binaries / "git", r"""
case " $* " in
  *" fetch "*)
    [[ -z "${GH_MIRROR_TOKEN+x}" && -z "${FALLBACK_GITHUB_TOKEN+x}" ]]
    [[ "$SOURCE_AUTH" == "Authorization: Basic $(printf 'oauth2:source-fixture' | base64 -w0)" ]]
    echo fetch >> "$RUNNER_TEMP/attempts"
    if (( $(wc -l < "$RUNNER_TEMP/attempts") <= ${FAIL_FETCHES:-0} )); then
        echo 'fatal: early EOF' >&2
        exit 128
    fi ;;
  *" push "*)
    [[ -z "${GITCODE_TOKEN+x}" && -z "${SOURCE_AUTH+x}" ]]
    expected=$(printf 'x-access-token:%s' "$EXPECTED_TOKEN" | base64 -w0)
    [[ "$MIRROR_AUTH" == "Authorization: Basic $expected" ]]
    if [[ -n "${DENY_PUSH:-}" ]]; then
        echo 'remote: Write access to repository not granted.' >&2
        exit 128
    fi ;;
  *" ls-remote "*)
    if [[ -n "${DIFFERENT_REFS:-}" ]]; then exit 0; fi ;;
esac
exec "$REAL_GIT" "$@"
""")
    _executable(binaries / "sleep", "exit 0\n")
    _executable(binaries / "curl", r"""
cat >/dev/null
if [[ "$API_RESULT" == "timeout" ]]; then exit 28; fi
printf '%s' "$API_RESULT"
""")
    job = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["sync"]
    steps = {step["id"]: step for step in job["steps"]}
    values = {"GITCODE_REPO_URL": SOURCE, "GITCODE_TOKEN": "source-fixture",
              "GH_MIRROR_TOKEN": "mirror-fixture", "FALLBACK_GITHUB_TOKEN": "builtin-fixture"}

    def run(phase, **overrides):
        step = steps[phase]
        options = {**env, "RUNNER_TEMP": str(runner), "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
                   "GITHUB_REPOSITORY": "example/target", "DEFAULT_BRANCH": "main",
                   "GIT_TERMINAL_PROMPT": "0", "REAL_GIT": shutil.which("git"),
                   "PATH": f"{binaries}{os.pathsep}{env['PATH']}", "API_RESULT": "200",
                   "EXPECTED_TOKEN": "mirror-fixture",
                   **{key: values[key] for key in step["env"]}, **overrides}
        return subprocess.run(["bash", "-c", step["run"]], env=options, cwd=tmp_path,
                              capture_output=True, text=True, timeout=15)

    return git, run, source, target, runner


def _refs(git, path):
    return git(path, "for-each-ref", "--format=%(objectname) %(refname)", "refs/heads/", "refs/tags/")


@pytest.mark.parametrize(("api", "expected"), [
    ("200", "mirror-fixture"), ("401", "builtin-fixture"),
    ("403", "mirror-fixture"), ("503", "mirror-fixture"), ("timeout", "mirror-fixture"),
])
def test_mirror_retries_then_publishes_exactly_heads_and_tags(mirror, api, expected):
    git, run, source, target, runner = mirror
    fetch = run("fetch", FAIL_FETCHES="2")
    assert fetch.returncode == 0, fetch.stderr
    assert (runner / "attempts").read_text().splitlines() == ["fetch"] * 3
    for replay in (False, True):
        # Each Actions invocation gets a fresh checkout.
        if replay:
            shutil.rmtree(runner / "upstream.git")
            assert run("fetch").returncode == 0
        result = run("publish", API_RESULT=api, EXPECTED_TOKEN=expected)
        assert result.returncode == 0, result.stderr
        assert ("expired or invalid" in result.stdout) == (api == "401")
        mode = "GITHUB_TOKEN" if api == "401" else "GH_MIRROR_TOKEN"
        assert f"GitHub push credential: {mode}" in result.stdout
        assert "Verified 4 refs" in result.stdout
        recorded = (runner.parent / "summary").read_text() + (runner / "upstream.git/config").read_text()
        assert "fixture" not in recorded
        for credential in ("oauth2:source-fixture", f"x-access-token:{expected}"):
            assert base64.b64encode(credential.encode()).decode() not in recorded
        assert _refs(git, source) == _refs(git, target)
        assert git(target, "for-each-ref", "--format=%(refname)", "refs/notes/") == "refs/notes/keep"


def test_no_pat_uses_builtin_for_ordinary_updates(mirror):
    git, run, source, target, _ = mirror
    assert run("fetch").returncode == 0
    result = run("publish", GH_MIRROR_TOKEN="", EXPECTED_TOKEN="builtin-fixture")
    assert result.returncode == 0 and "Using GITHUB_TOKEN" in result.stdout
    assert _refs(git, source) == _refs(git, target)


@pytest.mark.parametrize("failure", ["fetch", "default-branch", "invalid-url", "missing-token"])
def test_bad_source_never_reaches_pruning(mirror, failure):
    git, run, source, target, runner = mirror
    before = _refs(git, target)
    if failure == "default-branch":
        git(source, "branch", "-m", "other")
    args = {"fetch": {"FAIL_FETCHES": "3"}, "default-branch": {},
            "invalid-url": {"GITCODE_REPO_URL": "https://example.invalid/source.git"},
            "missing-token": {"GITCODE_TOKEN": ""}}
    result = run("fetch", **args[failure])
    assert result.returncode != 0 and "::error::" in result.stdout
    assert _refs(git, target) == before
    if failure == "fetch":
        assert len((runner / "attempts").read_text().splitlines()) == 3
    if failure in ("invalid-url", "missing-token"):
        assert not (runner / "attempts").exists()


@pytest.mark.parametrize(("api", "expected"), [("200", "mirror-fixture"), ("401", "builtin-fixture")])
def test_workflow_rejection_leaves_all_branches_and_tags_unchanged(mirror, api, expected):
    git, run, _, target, _ = mirror
    before = _refs(git, target)
    _executable(target / "hooks/update", """
if [[ "$1" == refs/heads/main ]]; then
  echo 'refusing to allow a GitHub App to update workflow without workflows permission' >&2
  exit 1
fi
""")
    assert run("fetch").returncode == 0
    result = run("publish", API_RESULT=api, EXPECTED_TOKEN=expected)
    assert result.returncode != 0
    assert "GH_MIRROR_TOKEN" in result.stdout and "Contents and Workflows" in result.stdout
    assert _refs(git, target) == before


def test_denied_push_names_the_active_token_and_missing_permission(mirror):
    git, run, _, target, _ = mirror
    before = _refs(git, target)
    assert run("fetch").returncode == 0
    result = run("publish", DENY_PUSH="1")
    assert result.returncode != 0
    assert "::error::Check GH_MIRROR_TOKEN" in result.stdout
    assert "Contents write" in result.stdout
    assert _refs(git, target) == before


def test_successful_push_must_be_verified(mirror):
    _, run, _, _, _ = mirror
    assert run("fetch").returncode == 0
    result = run("publish", DIFFERENT_REFS="1")
    assert result.returncode != 0
    assert "::error::GitHub refs differ" in result.stdout
