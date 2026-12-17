#!/usr/bin/env python3
"""Synchronize canonical contracts from luma/contracts/ into observe/.

Standalone `docker build ./observe` contexts cannot import directly from
`luma/`, so `observe/<name>.py` holds generated copies with an auto-generated
banner. Edit only `luma/contracts/<name>.py` and run this script with `--write`.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS_DIR = ROOT / "luma" / "contracts"
OBSERVE_DIR = ROOT / "observe"
CONTRACT_FILES = (
    "alert_sources.py",
    "log_alert_rules.py",
    "task_results.py",
    "log_query_contract.py",
)


def generated_header(filename: str) -> str:
    return (
        f"# AUTO-GENERATED FROM luma/contracts/{filename} — DO NOT EDIT\n"
        f"# Run `python scripts/sync-contracts.py --write` to regenerate.\n"
    )


def render_contract(filename: str, source_text: str) -> str:
    return generated_header(filename) + source_text


def sync_contracts(*, write: bool, root: Path = ROOT) -> list[str]:
    """Check or write synchronized contract files; return list of drifted filenames."""
    contracts_dir = root / "luma" / "contracts"
    observe_dir = root / "observe"
    drifted: list[str] = []
    for filename in CONTRACT_FILES:
        source_path = contracts_dir / filename
        target_path = observe_dir / filename
        if not source_path.is_file():
            raise FileNotFoundError(f"missing canonical contract: {source_path}")
        expected = render_contract(filename, source_path.read_text(encoding="utf-8"))
        actual = target_path.read_text(encoding="utf-8") if target_path.is_file() else None
        if actual != expected:
            drifted.append(filename)
            if write:
                target_path.write_text(expected, encoding="utf-8")
    return drifted


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true", help="Regenerate observe/ contract copies from luma/contracts/")
    mode.add_argument("--check", action="store_true", help="Verify zero drift between luma/contracts/ and observe/")
    args = parser.parse_args(argv)

    write_mode = bool(args.write)
    drifted = sync_contracts(write=write_mode)
    if write_mode:
        for filename in drifted:
            print(f"updated observe/{filename}")
        if not drifted:
            print("contracts already in sync")
        return 0
    if drifted:
        for filename in drifted:
            print(
                f"DRIFT: observe/{filename} is out of sync with luma/contracts/{filename}",
                file=sys.stderr,
            )
        print("Run: python scripts/sync-contracts.py --write", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
