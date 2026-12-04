"""命令行模块入口：支持 python -m customs_hs_bulletin 调用。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from customs_hs_bulletin.cli_runner import main as run_cli


def resolve_default_env() -> dict[str, str]:
    """填充未显式传入的默认运行环境变量。"""
    base_dir = Path.cwd()
    defaults = {
        "CUSTOMS_DB_PATH": str(base_dir / "runtime" / "tariff_bulletin.sqlite3"),
        "CUSTOMS_SNAPSHOT_DIR": str(base_dir / "runtime" / "snapshots"),
        "CUSTOMS_POLICY_PATH": str(base_dir / "configs" / "tariff_policy.json"),
        "CUSTOMS_WEIGHTS_PATH": str(base_dir / "configs" / "bm25_weights.json"),
    }
    applied: dict[str, str] = {}
    for key, fallback in defaults.items():
        if key not in os.environ:
            os.environ[key] = fallback
            applied[key] = fallback
        else:
            applied[key] = os.environ[key]
    return applied


def entrypoint(argv: list[str] | None = None) -> int:
    """初始化默认环境并转发参数给 CLI 主函数。"""
    resolve_default_env()
    return run_cli(argv)


if __name__ == "__main__":
    sys.exit(entrypoint(sys.argv[1:]))
