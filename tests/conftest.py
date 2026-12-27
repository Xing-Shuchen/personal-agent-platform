"""Shared test fixtures.

``agents/world-historian/`` contains a hyphen, so its runtime modules cannot
be imported as a regular package. Load ``db.py`` directly by file path.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]


def load_runtime_module(module_name: str):
    """Load a runtime module by stem from agents/world-historian/runtime/."""
    spec = importlib.util.spec_from_file_location(
        f"world_historian_runtime_{module_name}",
        REPO / f"agents/world-historian/runtime/{module_name}.py",
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load World Historian runtime module {module_name}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_runtime_db():
    return load_runtime_module("db")


@pytest.fixture
def chronicle_db():
    module = load_runtime_db()
    return module


@pytest.fixture(autouse=True)
def offline_librarian_bookscan(request):
    if request.node.path.name.startswith("test_librarian"):
        from agents.librarian.runtime import bookscan_adapter

        monkeypatch = request.getfixturevalue("monkeypatch")
        config = request.getfixturevalue("tmp_path") / "offline-bookscan.yaml"
        monkeypatch.setattr(bookscan_adapter, "LOCAL_CONFIG", config)


_historian_selection = pytest.StashKey[tuple[int, int]]()


def pytest_collection_modifyitems(config, items):
    """An adjacent checkout or production runtime config never changes test selection."""
    root = os.environ.get("PAP_TEST_HISTORIAN_ROOT")
    journal = os.environ.get("PAP_TEST_HISTORIAN_JOURNAL")
    integration, private = [], []
    for item in items:
        if item.get_closest_marker("historian_journal"):
            private.append(item)
        elif item.get_closest_marker("historian_handoff"):
            integration.append(item)
    if not (integration or private):
        return
    if journal and not root:
        raise pytest.UsageError("PAP_TEST_HISTORIAN_JOURNAL requires PAP_TEST_HISTORIAN_ROOT")
    if root:
        required = ("historian/summarization/__init__.py", "historian/revisions/store.py",
                    "config/historical-summary-policy.yaml", "schemas/event-card.v1.schema.json",
                    "schemas/period-summary.v1.schema.json", "schemas/thread-card.v1.schema.json",
                    "examples/events/parser-morning.revision-2.event.json")
        missing = [name for name in required if not (Path(root) / name).is_file()]
        if missing:
            raise pytest.UsageError("PAP_TEST_HISTORIAN_ROOT is missing " + ", ".join(missing))
    if journal and not Path(journal).is_file():
        raise pytest.UsageError("PAP_TEST_HISTORIAN_JOURNAL must name an existing JSONL file")
    omitted = ([] if root else integration) + ([] if journal else private)
    config.stash[_historian_selection] = (0 if root else len(integration), 0 if journal else len(private))
    if omitted:
        config.hook.pytest_deselected(items=omitted)
        excluded = set(omitted)
        items[:] = [item for item in items if item not in excluded]


def pytest_terminal_summary(terminalreporter, config):
    integration, private = config.stash.get(_historian_selection, (0, 0))
    if integration:
        terminalreporter.write_line(
            f"Historian handoff integration not selected ({integration}). Set PAP_TEST_HISTORIAN_ROOT to opt in.")
    if private:
        terminalreporter.write_line(
            f"Historian external journal not selected ({private}). Set PAP_TEST_HISTORIAN_JOURNAL to opt in.")
