# Bookscan in Librarian

Librarian adapts Bookscan reports to `PageObservation`. Reports, crops,
source books and SQLite state live under ignored `var/librarian/`. The
OpenClaw plugin, review server and Feishu Bitable bridge run on the Librarian
host. A processor version change creates a pending observation for review
when a previous extraction already produced traces.

Copy `local-processing/config.yaml` to ignored
`local-processing/config.local.yaml` for machine-specific settings. Add
ignored `local-processing/manifest.json` and `inputs.sha256` to use
hand-reviewed regions for exact sample bytes. Other captures use the full
EXIF-oriented image with no preset annotation or bracket regions.

## Full remote processing over SSH

Set `runner.mode: ssh` and give `runner.command` as an argument list. For
example, when the compute host's Python environment can import `bookscan`:

```yaml
runner:
  mode: ssh
  command: [ssh, "-o", "BatchMode=yes", "<compute-host>", python, "-u", "-m",
            bookscan.remote_runner, "--config", "<worker-config>", "--cache-dir", "<private-cache>"]
  timeout: 900
```

Deploy the `bookscan/` package to the compute host and make it importable
from the configured interpreter. Install the image and EPUB dependencies,
PaddleOCR, PaddleX and the PaddlePaddle distribution for the selected device.
The worker config accepts JSON or YAML and supplies `models.detection_name`,
`models.detection_dir`, `models.recognition_name`, `models.recognition_dir`
and `models.device`. Relative model directories resolve from the worker
config file. Prepare the weights before starting a run. The worker requires
local weights and rejects `models.remote_command`. Remove that setting from
the Librarian config when switching to full remote mode.

The compute host receives original capture bytes, capture settings, any
matching reviewed manifest entry and the source EPUB on a cache miss. Its
private `epubs/` cache stores SHA-256-verified books and optional ISBN
bibliography. Protect that directory and manage its retention on the compute
host. EPUB lookups for chapter placement, printed-text verification and OPF
metadata use the same cache. The worker creates the oriented PNG, OCR and
alignment results, crops and review page in a temporary workspace. Librarian
validates the returned bundle and publishes it atomically to its local
`bookscan-runs/` tree.

`runner.timeout` sets the deadline for each SSH exchange in seconds (default
900). A complete report for one processed page remains usable when Bookscan
exits with status 1 and carries partial-failure warnings. A failed page,
exit status 2, transport failure, timeout or invalid bundle fails the
extraction. The processor fingerprint includes the remote processing code,
installed packages, OCR device and actual model weights.

## Local processing and optional remote OCR

Omit `runner` to run Bookscan in the host's processing interpreter, selected
by `bookscanPython` in the OpenClaw plugin or
`LIBRARIAN_BOOKSCAN_PYTHON` locally. To offload just OCR, set
`models.remote_command` to an argument list that starts
`python -u -m bookscan.remote_ocr --config <worker-config>` on the compute
host. The worker config selects its model paths and device.
`models.remote_timeout` sets the response deadline in seconds (default 120).
Only PNG images and OCR geometry and text cross that connection. EPUB
alignment, crops, reports and review stay on the Librarian host.
