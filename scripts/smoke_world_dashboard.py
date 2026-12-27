"""Exercise the dashboard source and tracked plugin bundle with a disposable Chronicle."""
from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile

from benchmark_world_dashboard import ROOT, module, populate


def main() -> None:
    plugin = ROOT / "obsidian" / "world-historian-dashboard"
    with tempfile.TemporaryDirectory(prefix="pap-dashboard-") as directory:
        root = Path(directory)
        path = root / "chronicle.sqlite"
        populate(path, threads=6, events=600, claims=3000, entities=300, relations=6000)
        db = module("db")
        conn = db.connect(path)
        try:
            db.store_bundle(conn, {"questions": [
                {"id": f"q{i}", "thread_ref": f"t{i}", "question": f"Question {i}?"}
                for i in range(6)
            ]})
        finally:
            conn.close()
        dashboard = root / "dashboard"
        module("dashboard_projector").publish(path, dashboard)
        for test in ("smoke.mjs", "bundle-smoke.mjs"):
            subprocess.run(["node", test, str(dashboard)], cwd=plugin, check=True)


if __name__ == "__main__":
    main()
