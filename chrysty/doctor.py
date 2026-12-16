"""chrysty doctor: what is wrong on this computer, and what went wrong lately. Read only.

    chrysty doctor                    the device in this folder's chrysty.toml
    chrysty doctor --name Rover       a device by its name (its key and its log in ~/.chrysty)
    chrysty doctor --lines 40         more of its log

It looks at Python and this library, chrysty.toml here and what its bridge needs (Bluetooth's bleak, pyserial, ROS 2's
rclpy, a Home Assistant token, Pillow for photos), whether the device has its key, whether this computer reaches its
line, and the last lines of the device's own log (~/.chrysty/<name>.log, written as it runs). Each line is `ok`, `fix`
or `tip`; it exits 1 when something needs fixing. It changes nothing, and never prints a key, a code or a token.
"""

import argparse
import glob
import importlib.util
import os
import shutil
import sys
import urllib.error
import urllib.request

from . import config as cfg
from .check import Report
from .device import DEFAULT_LINE, __version__, _slug, home, journal_path, line_headers, read_journal

# What each bridge needs beyond Python: (module, what to do when it is missing, fix or tip).
NEEDS = {
    "ble": [("bleak", "pip install bleak (Bluetooth)", "fix")],
    "usb": [("serial", "pip install pyserial (the USB port)", "fix")],
    "ros": [("rclpy", "rclpy isn't here: run chrysty in your ROS 2 setup (source /opt/ros/<distro>/setup.bash)", "fix")],
    "camera": [("PIL", "pip install Pillow: big photos are made smaller before they go (without it they're skipped)", "tip")],
    "folder": [("PIL", "pip install Pillow: big photos are made smaller before they go (without it they're skipped)", "tip")],
}


def _has(module):
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def _flag(args, name, default=None):
    """A flag's value in the bridge's args (`--token-env HA_TOKEN`), else `default`."""
    for index, item in enumerate(args):
        if item == name and index + 1 < len(args):
            return args[index + 1]
        if item.startswith(name + "="):
            return item.split("=", 1)[1]
    return default


def _reach(line, timeout):
    """None when this computer reaches the line's address, else why not (in words)."""
    try:
        with urllib.request.urlopen(urllib.request.Request(line + "/", method="GET", headers=line_headers()), timeout=timeout) as answer:
            return None if answer.status < 500 else f"it answered {answer.status}"
    except urllib.error.HTTPError as error:
        refused = _cloudflare_refused(error)
        if refused:
            return refused
        return None if error.code < 500 else f"it answered {error.code}"
    except (urllib.error.URLError, OSError, ValueError) as error:
        reason = getattr(error, "reason", error)
        return str(reason) or type(error).__name__


CLOUDFLARE = "Cloudflare refused this computer"


def _cloudflare_refused(error):
    """Cloudflare, in front of the line, answers a call it refuses with a plain `error code: 1010` (its browser check:
    on 2026-12-16 it refused Python's own User-Agent, so every pairing failed while the line itself was up)."""
    if error.code != 403:
        return None
    try:
        said = error.read(200).decode("utf-8", "replace").strip()
    except Exception:
        return None
    return f"{CLOUDFLARE}, {said}" if said.startswith("error code:") else None


def run_doctor(args, out=None):
    report = Report(out)
    say = report.out

    say(f"chrysty doctor: Python {sys.version.split()[0]}, chrysty {__version__}")
    if sys.version_info < (3, 8):
        report.fix("Python 3.8 or newer is needed")
    else:
        report.ok(f"Python {sys.version_info[0]}.{sys.version_info[1]}")

    settings = {}
    try:
        settings = cfg.load(args.config)
    except ValueError as error:
        report.fix(str(error))
    bridge = settings.get("bridge") or ("program" if settings.get("program") else None)
    bridge_args = list(settings.get("args") or [])
    if settings:
        report.ok(f"{args.config}: {settings.get('name') or 'Device'}, through {'its own program' if bridge == 'program' else f'the {bridge} bridge'}")
    elif not args.name and not os.path.exists(args.config):
        report.tip(f"no {args.config} here: `chrysty start` writes one (or name the device: chrysty doctor --name Rover)")

    for module, words, level in NEEDS.get(bridge, []):
        if _has(module):
            report.ok(f"{module} is here")
        else:
            getattr(report, level)(words)
    if bridge == "ros" and os.environ.get("ROS_DISTRO"):
        report.ok(f"ROS 2 {os.environ['ROS_DISTRO']}")
    if bridge == "ha":
        token_env = _flag(bridge_args, "--token-env", "HA_TOKEN")
        if os.environ.get(token_env):
            report.ok(f"{token_env} is set (not shown)")
        else:
            report.fix(f"{token_env} isn't set here: a long-lived token from your Home Assistant profile, in {token_env}")
    if bridge == "program":
        try:
            program = cfg.command(settings)
        except ValueError:
            program = []
        if not program or not shutil.which(program[0]):
            report.fix(f"its program can't be started here: {settings.get('program') or '(none)'}")
        else:
            report.ok(f"its program: {program[0]}")

    # Which devices: the one named, the simulated home's (each its own key, sim-<name>), or chrysty.toml's.
    folder = home()
    if args.name:
        names = [args.name]
    elif bridge == "sim":
        names = sorted(os.path.basename(path)[:-4] for path in glob.glob(os.path.join(folder, "sim-*.key")))
        if not names:
            report.tip("the simulated home has no keys yet: its first run asks a code for each device")
    else:
        names = [settings["name"]] if settings.get("name") else []
        if not names:
            keys = sorted(entry[:-4] for entry in (os.listdir(folder) if os.path.isdir(folder) else []) if entry.endswith(".key"))
            if keys:
                report.tip(f"keys here: {', '.join(keys)} (chrysty doctor --name <one of them>)")
    for name in names:
        key = os.path.join(folder, f"{_slug(name)}.key")
        if os.path.exists(key):
            report.ok(f"{name} has its key ({key})")
        else:
            report.tip(f"{name} has no key here yet: its first run needs the code from chrysty (Settings → Devices → Add a device)")

    if bridge == "sim" and "--local" in bridge_args and not args.line:
        report.ok("sim --local: a line on this computer, nothing to reach")
    else:
        line = (args.line or os.environ.get("CHRYSTY_LINE") or DEFAULT_LINE).rstrip("/")
        why = _reach(line, args.timeout)
        if why is None:
            report.ok(f"this computer reaches its line ({line})")
        elif why.startswith(CLOUDFLARE):
            report.fix(f"its line at {line} refused this computer ({why}): update chrysty (`pip install -U chrysty`)")
        else:
            report.fix(f"can't reach its line at {line} ({why}): check this computer's internet, or CHRYSTY_LINE")

    for name in names:
        path = journal_path(os.path.join(folder, f"{_slug(name)}.key"))
        lately = read_journal(path, args.lines)
        if lately:
            say(f"Lately, {name} ({path}):")
            for entry in lately:
                say(f"    {entry}")
        else:
            report.tip(f"no log yet for {name}: it is written as it runs ({path})")
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(prog="chrysty doctor", description="What is wrong on this computer, and what went "
                                     "wrong lately (read only).")
    parser.add_argument("--config", default=cfg.FILE, help=f"the device's file (default: {cfg.FILE} here)")
    parser.add_argument("--name", help="the device, by its name (default: chrysty.toml's)")
    parser.add_argument("--line", help="the line's address (default: CHRYSTY_LINE, else chrysty's own)")
    parser.add_argument("--lines", type=int, default=15, help="how many lines of its log (default 15)")
    parser.add_argument("--timeout", type=float, default=6.0, help="seconds to wait for its line (default 6)")
    args = parser.parse_args(argv)
    args.lines = max(1, min(args.lines, 200))
    report = run_doctor(args)
    if report.fixes:
        print(f"{report.fixes} to fix, {report.tips} tip{'s' if report.tips != 1 else ''}.", flush=True)
        return 1
    print(f"Nothing to fix{f', {report.tips} tip' + ('s' if report.tips != 1 else '') if report.tips else ''}.", flush=True)
    return 0
