"""Units: devices people buy (step 5). The maker's product (in the app: More (•••) → Devices → a product) has a factory
code. At the factory, each unit trades it once for its own key and its claim code, which goes on its sticker or its
screen. The buyer types the claim code in the app, and the unit is theirs.

    python -m chrysty unit --factory ABCDE-FGHJK-LMNPQ-RSTUV --name Bolt     make this unit (its key and claim code)
    python -m chrysty unit --name Bolt                                       its claim code again (for its screen)
    python -m chrysty unit --reset --name Bolt                               give it back to nobody (its reset button)

Run it on the unit itself (a Raspberry Pi in the robot), or on the factory's computer with --key-file pointing at the
files you copy onto the unit: the key file and, beside it, <key file>.claim. Then the unit's own program
(Device(name="Bolt", key_file=…)) connects: while nobody has claimed it, it waits and shows its code (on_unclaimed).
"""

import argparse
import os
import sys

from .device import DEFAULT_LINE, LIB, LineRefused, PairError, _print_log, _slug, claim_code, home, load_or_pair, reset_unit


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m chrysty unit", description="A unit of a product people buy.")
    parser.add_argument("--factory", help="the product's factory code (in the app: More → Devices → your product)")
    parser.add_argument("--name", default="Bolt", help="names its key file (the product's name is the one people see)")
    parser.add_argument("--about", default="", help="what it is, in a sentence")
    parser.add_argument("--line", help="the line's address (default: chrysty's)")
    parser.add_argument("--key-file", help="where its key is kept (default: ~/.chrysty/<name>.key; its claim code beside it)")
    parser.add_argument("--reset", action="store_true", help="give it back to nobody: its owner loses it, it waits for the next")
    args = parser.parse_args(argv)

    line = (args.line or os.environ.get("CHRYSTY_LINE") or DEFAULT_LINE).rstrip("/")
    key_file = args.key_file or os.path.join(home(), f"{_slug(args.name)}.key")
    try:
        if args.reset:
            had = reset_unit(line, key_file)
            print("given back: nobody has it now" if had else "nobody had it: it is waiting for its owner")
            return 0
        if not os.path.exists(key_file):
            if not args.factory:
                print("no key yet: give the product's factory code (--factory)", file=sys.stderr)
                return 2
            load_or_pair(line, key_file, args.factory, args.name, args.about[:200], LIB, _print_log)
        code = claim_code(key_file)
        if not code:
            print("this device was paired the usual way: it has no claim code", file=sys.stderr)
            return 2
        print(f"claim code: {code}")
        return 0
    except FileNotFoundError:
        print(f"no key in {key_file}", file=sys.stderr)
        return 2
    except (PairError, LineRefused) as error:
        print(str(error), file=sys.stderr)
        return 2
    except (OSError, ConnectionError) as error:
        print(f"can't reach the line: {error}", file=sys.stderr)
        return 1
