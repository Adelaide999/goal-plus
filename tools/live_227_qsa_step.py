"""Run an isolated Qwen4 QSA source snapshot on the shared A3 host.

The script is intended to be called by a PyPTO HL ``live_npu`` step. It copies
only the generated source snapshot into a fresh remote package, submits the
existing QSA probe through ``task-submit``, and writes the hardware receipt
locally. The baseline and candidate therefore use the same probe and runtime.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path


DEFAULT_HOST = "1.95.79.227"
DEFAULT_TEMPLATE = "/data/pyptouser/liufei/qwen4-e2e-20261209/live-qsa-baseline"
DEFAULT_REMOTE_ROOT = "/data/pyptouser/liufei/qwen4-e2e-20261209/hl-live-qsa"


def _run(command: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if completed.returncode:
        detail = (completed.stderr or completed.stdout).strip()
        raise RuntimeError(f"command failed ({completed.returncode}): {' '.join(command)}\n{detail}")
    return completed


def _remote(host: str, command: str, *, timeout: float) -> subprocess.CompletedProcess[str]:
    return _run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=30", host, command], timeout=timeout)


def _task_id(text: str) -> str | None:
    match = re.search(r"任务已提交:\s*(\S+)", text)
    return match.group(1) if match else None


def run(source_root: Path, result_path: Path, *, host: str, template: str, remote_root: str) -> dict:
    source = (source_root / "serving" / "model.py").resolve()
    if not source.is_file():
        raise FileNotFoundError(f"missing source file: {source}")
    role = os.environ.get("PYPTO_HL_LIVE_ROLE", "unknown")
    candidate = os.environ.get("PYPTO_HL_LIVE_CANDIDATE", "unknown")
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    suffix = hashlib.sha256(
        f"{time.time_ns()}:{role}:{candidate}:{source_hash}".encode("utf-8")
    ).hexdigest()[:16]
    remote_dir = f"{remote_root.rstrip('/')}/{role}-{suffix}"
    _remote(host, f"mkdir -p {remote_dir}", timeout=60)
    _remote(host, f"cp -a {template.rstrip('/')}/. {remote_dir}/", timeout=180)
    _run(["scp", "-q", str(source), f"{host}:{remote_dir}/serving/model.py"], timeout=60)
    remote_command = (
        f"cd {remote_dir} && "
        "task-submit --device auto --device-num 2 --max-time 900 "
        f"--run 'bash {remote_dir}/run_qwen4_qsa_live.sh'"
    )
    completed = _remote(host, remote_command, timeout=1800)
    result_path.parent.mkdir(parents=True, exist_ok=True)
    receipt = _run(
        ["scp", "-q", f"{host}:{remote_dir}/evidence/live.json", str(result_path)],
        timeout=60,
    )
    del receipt
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    payload.update({
        "hardware": "ascend-npu",
        "executed_on_npu": True,
        "source_hash": source_hash,
        "source_root": str(source_root),
        "role": role,
        "candidate": candidate,
        "remote_host": host,
        "remote_dir": remote_dir,
        "task_id": _task_id(completed.stdout + "\n" + completed.stderr),
    })
    result_path.parent.mkdir(parents=True, exist_ok=True)
    result_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-root", type=Path, default=Path(os.environ.get("PYPTO_HL_LIVE_SOURCE_ROOT", ".")))
    parser.add_argument("--result", type=Path, required=True)
    parser.add_argument("--host", default=os.environ.get("PYPTO_HL_LIVE_HOST", DEFAULT_HOST))
    parser.add_argument("--template", default=os.environ.get("PYPTO_HL_LIVE_TEMPLATE", DEFAULT_TEMPLATE))
    parser.add_argument("--remote-root", default=os.environ.get("PYPTO_HL_LIVE_REMOTE_ROOT", DEFAULT_REMOTE_ROOT))
    args = parser.parse_args()
    payload = run(args.source_root, args.result, host=args.host, template=args.template, remote_root=args.remote_root)
    print(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
