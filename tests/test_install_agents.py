"""End-to-end upgrades in a temporary OpenClaw workspace."""

import hashlib
import json
import shutil

import pytest

from pap import skill_install
from scripts.install_agents import main


@pytest.fixture
def installation(tmp_path):
    agent = tmp_path / "agents/sample"
    source = agent / "profile/skills/example"
    source.mkdir(parents=True)
    (agent / "agent.yaml").write_text("""\
apiVersion: pap/v1
kind: Agent
metadata:
  name: sample
  description: Test.
spec:
  enabled: true
  profile:
    name: sample
    source: profile
""")
    (source / "SKILL.md").write_text("first")
    script = source / "scripts/run"
    script.parent.mkdir()
    script.write_text("script")
    script.chmod(0o755)
    workspace = tmp_path / "openclaw/workspace-sample"
    workspace.mkdir(parents=True)
    (workspace / "AGENTS.md").write_text("managed elsewhere")

    def install(*args):
        return main(["--root", str(tmp_path), "--openclaw-home", str(workspace.parent), *args])

    return source, workspace / "skills/example", workspace / skill_install.RECEIPT, install


def test_two_upgrades_preview_and_retire_only_tracked_files(installation, capsys):
    source, target, receipt, install = installation
    (source / "__pycache__").mkdir()
    (source / "__pycache__/cached.pyc").write_bytes(b"ignore")
    for args in ([], ["--list-only"]):
        assert install(*args) == 0
        assert "add skills/example/scripts/run" in capsys.readouterr().out
        assert not target.exists() and not receipt.exists()
    assert install("--apply") == 0
    assert (target / "scripts/run").stat().st_mode & 0o777 == 0o755
    files = json.loads(receipt.read_text())["files"]
    assert set(files) == {"example/SKILL.md", "example/scripts/run"}
    assert files["example/SKILL.md"]["sha256"] == hashlib.sha256(b"first").hexdigest()
    assert not (target / "__pycache__").exists()
    (target / "keep").write_text("local")
    (source / "SKILL.md").write_text("second")
    (source / "scripts/run").rename(source / "scripts/next")
    capsys.readouterr()
    assert install() == 0
    plan = capsys.readouterr().out
    for action in ("update skills/example/SKILL.md", "remove skills/example/scripts/run",
                   "add skills/example/scripts/next"):
        assert action in plan
    assert (target / "scripts/run").exists() and (target / "SKILL.md").read_text() == "first"
    assert install("--apply") == 0
    assert not (target / "scripts/run").exists()
    assert (target / "scripts/next").read_text() == "script"
    assert (target / "SKILL.md").read_text() == "second"
    shutil.rmtree(source)
    assert install("--apply") == 0
    assert not (target / "SKILL.md").exists()
    assert not (target / "scripts/next").exists()
    assert (target / "keep").read_text() == "local"
    assert (receipt.parent / "AGENTS.md").read_text() == "managed elsewhere"
    assert json.loads(receipt.read_text())["files"] == {}
    assert install("--apply") == 0
    assert "up to date" in capsys.readouterr().out


@pytest.mark.parametrize("edit", ["changed", "deleted", "mode", "retired", "unmanaged"])
def test_local_conflict_blocks_whole_workspace(installation, capsys, edit):
    source, target, receipt, install = installation
    if edit == "unmanaged":
        target.mkdir(parents=True)
    else:
        assert install("--apply") == 0
    old = receipt.read_bytes() if receipt.exists() else None
    file = target / "SKILL.md"
    if edit == "deleted":
        file.unlink()
    elif edit == "mode":
        file.chmod(0o700)
    else:
        file.write_text("local work")
    if edit == "retired":
        (source / "SKILL.md").unlink()
    else:
        (source / "SKILL.md").write_text("new")
    (source / "scripts/run").write_text("change unrelated file")
    assert install("--list-only") == 0
    assert "conflict skills/example/SKILL.md" in capsys.readouterr().out
    assert install("--apply") == 1
    assert "workspace left unchanged" in capsys.readouterr().err
    assert (receipt.read_bytes() if receipt.exists() else None) == old
    if edit == "deleted":
        assert not file.exists()
    elif edit == "mode":
        assert file.stat().st_mode & 0o777 == 0o700
    else:
        assert file.read_text() == "local work"
    if edit == "unmanaged":
        assert not (target / "scripts/run").exists()
    else:
        assert (target / "scripts/run").read_text() == "script"


def test_migrate_identical_legacy_install_and_resume_after_receipt_failure(installation, monkeypatch, capsys):
    source, target, receipt, install = installation
    shutil.copytree(source, target)
    assert install("--apply") == 0
    assert "adopt skills/example/SKILL.md" in capsys.readouterr().out
    (source / "SKILL.md").write_text("new")
    (source / "scripts/run").unlink()

    def fail_write(*args, **kwargs):
        raise OSError("interrupted before writing receipt")

    with monkeypatch.context() as patch:
        patch.setattr(skill_install, "save_json", fail_write)
        assert install("--apply") == 1
    assert install("--apply") == 0
    assert (target / "SKILL.md").read_text() == "new"
    assert list(json.loads(receipt.read_text())["files"]) == ["example/SKILL.md"]


@pytest.mark.parametrize("link", ["source", "parent", "target", "receipt", "invalid-record"])
def test_only_regular_files_within_managed_tree(installation, link):
    source, target, receipt, install = installation
    outside = receipt.parent / "AGENTS.md"
    target.mkdir(parents=True)
    if link == "source":
        (source / "extra").symlink_to(outside)
    elif link == "parent":
        (target / "scripts").symlink_to(receipt.parent)
    elif link == "target":
        (target / "SKILL.md").symlink_to(outside)
    elif link == "receipt":
        receipt.symlink_to(outside)
    else:
        receipt.write_text(json.dumps({"version": 1, "files": {
            "../AGENTS.md": {"sha256": hashlib.sha256(outside.read_bytes()).hexdigest(), "mode": 0o644},
        }}))
    assert install("--apply") == 1
    assert outside.read_text() == "managed elsewhere"
    assert not (receipt.parent / "run").exists()
    assert not (target / "scripts/run").exists()
