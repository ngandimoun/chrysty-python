"""chrysty recipe: writes CHRYSTY.md here, the recipe a coding agent reads to connect this device to chrysty.

    chrysty recipe                  writes CHRYSTY.md (never over one already there without --force)
    chrysty recipe --print          shows it instead

Then tell your coding agent (Claude Code, Cursor, Codex…): "Read CHRYSTY.md, then connect this device to chrysty".
"""

import argparse
import os

FILE = "CHRYSTY.md"


def text():
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "recipe.md"), encoding="utf-8") as handle:
        return handle.read()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="chrysty recipe", description="The recipe a coding agent reads.")
    parser.add_argument("--print", action="store_true", help="show it instead of writing it")
    parser.add_argument("--force", action="store_true", help=f"write over a {FILE} already here")
    args = parser.parse_args(argv)
    if args.print:
        print(text())
        return 0
    if os.path.exists(FILE) and not args.force:
        return f"chrysty recipe: {FILE} is already here (--force to write it again)"
    with open(FILE, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text())
    print(f"wrote {os.path.abspath(FILE)}. Tell your coding agent: \"Read CHRYSTY.md, then connect this device to "
          f"chrysty.\"")
    return 0
