"""Explicit preparation commands, shared by Make, macOS and Windows.

Normal counting stays offline. The --figma flag also prepares missing tools
and public weights automatically before offline inference.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import venv
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENVIRONMENT = ROOT / ".venv"
PYTHON = ENVIRONMENT / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def run(*arguments: str) -> None:
    subprocess.run(list(arguments), cwd=ROOT, check=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["base", "figma", "native", "check"])
    parser.add_argument("--model-dir", type=Path)
    args = parser.parse_args()
    if args.command == "check":
        if not PYTHON.is_file() or not (ENVIRONMENT / ".installed").is_file():
            print("Run make setup (or python tools/setup.py base) before offline analysis.", file=sys.stderr)
            return 2
        return 0
    if args.command == "native":
        run(str(PYTHON if PYTHON.is_file() else Path(sys.executable)), "-c",
            "from token_counter.figma_setup import prepare_native; prepare_native(required=True)")
        return 0
    if not PYTHON.is_file():
        venv.create(ENVIRONMENT, with_pip=True)
    if args.command == "base":
        run(str(PYTHON), "-m", "pip", "install", "-r", str(ROOT / "requirements.txt"))
        run(str(PYTHON), "-c", "from token_counter.tokens import prepare_encoding; prepare_encoding()")
        (ENVIRONMENT / ".installed").touch()
        return 0
    run(str(PYTHON), "-c",
        "import sys; from pathlib import Path; from token_counter.figma_setup import prepare_figma; "
        "prepare_figma(Path(sys.argv[1]) if len(sys.argv)>1 else None, download=True)",
        *([str(args.model_dir.expanduser().resolve())] if args.model_dir else []))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except subprocess.CalledProcessError as error:
        raise SystemExit(error.returncode)
