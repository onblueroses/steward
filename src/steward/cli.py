"""The offline example."""

import argparse
import asyncio
from pathlib import Path

from .demo import run_demo


def main() -> int:
    parser = argparse.ArgumentParser(prog="steward")
    commands = parser.add_subparsers(dest="command", required=True)
    demo = commands.add_parser("demo", help="Run the offline role chats in a new or empty directory")
    demo.add_argument("directory", type=Path)
    options = parser.parse_args()
    if options.directory.exists() and (
        not options.directory.is_dir() or any(options.directory.iterdir())
    ):
        demo.error("Choose a new or empty demo directory")
    print(asyncio.run(run_demo(options.directory)))
    return 0
