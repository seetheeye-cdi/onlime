#!/usr/bin/env python3
"""Install the exact reviewed insane-search checkout without running setup.sh."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from onlime.wiki.safe_fetch import (  # noqa: E402
    PINNED_REPOSITORY,
    PINNED_TAG,
    configured_checkout,
    verify_checkout,
)


def _clone(destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = Path(tempfile.mkdtemp(prefix=".insane-search-", dir=destination.parent))
    try:
        result = subprocess.run(
            [
                "git",
                "clone",
                "--depth",
                "1",
                "--branch",
                PINNED_TAG,
                "--single-branch",
                PINNED_REPOSITORY,
                str(temporary),
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError("unable to clone the pinned insane-search tag")
        verify_checkout(temporary)
        temporary.replace(destination)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", type=Path)
    args = parser.parse_args()
    destination = configured_checkout(args.destination)
    try:
        if destination.exists():
            verify_checkout(destination)
            print(f"verified existing checkout: {destination}")
            return 0
        _clone(destination)
        verify_checkout(destination)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"insane-search setup failed: {exc}", file=sys.stderr)
        return 1
    print(f"installed verified checkout: {destination}")
    print("upstream setup/setup.sh was not executed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
