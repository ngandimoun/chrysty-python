"""chrysty start: one command, from pip install to a device in chrysty.

    pip install chrysty
    chrysty start

It looks around this computer (read only: nothing is changed or moved), asks what you have, asks the code from the app
once (chrysty: Settings → Devices → Add a device), writes chrysty.toml here and starts the right bridge. Next time,
`chrysty start` runs chrysty.toml without asking. `chrysty start --again` asks again.

What it finds by itself: a robot's MCP server in .mcp.json (the file Claude Code and other coding agents use), a ROS 2
setup (ROS_DISTRO: it drafts the topics with `chrysty find`), Pollen's Microduck (robotd's socket), an MQTT broker or
Home Assistant on this computer, boards on USB (with pyserial). The rest it asks: a network camera, a folder of photos,
Bluetooth devices, your own program, or chrysty's simulator when there is no hardware at all.

A coding agent (no one to answer): write chrysty.toml (`chrysty recipe` says how), run `chrysty check`, then
`chrysty start --code K7Q-29F`.
"""

import argparse
import importlib
import json
import os
import shlex
import socket
import subprocess
import sys

from . import config as cfg
from .device import _slug, home


def _write(text):
    """Writes to the terminal, any character: one it can't show (Windows' cp1252) becomes "?"."""
    try:
        sys.stdout.write(text)
    except UnicodeEncodeError:
        encoding = sys.stdout.encoding or "ascii"
        sys.stdout.write(text.encode(encoding, "replace").decode(encoding))
    sys.stdout.flush()


def _say(text=""):
    _write(text + "\n")


def _ask(question, default=None):
    _write(f"{question} [{default}] " if default else f"{question} ")
    answer = sys.stdin.readline()
    return answer.strip() or (default or "")


def _port_open(host, port, timeout=0.3):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _cmdline(parts):
    return subprocess.list2cmdline(parts) if os.name == "nt" else shlex.join(parts)


def mcp_servers(folder="."):
    """The MCP servers a coding agent's file names here: .mcp.json (Claude Code), mcp.json, .cursor/ and .vscode/."""
    found = []
    for name in (".mcp.json", "mcp.json", os.path.join(".cursor", "mcp.json"), os.path.join(".vscode", "mcp.json")):
        path = os.path.join(folder, name)
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            continue
        servers = data.get("mcpServers") or data.get("servers") or {}
        if not isinstance(servers, dict):
            continue
        for server, entry in servers.items():
            if not isinstance(entry, dict):
                continue
            if entry.get("command"):
                run = _cmdline([str(entry["command"]), *[str(item) for item in entry.get("args") or []]])
                found.append({"bridge": "mcp", "name": server, "label": f"The MCP server {server} in {name} ({cfg.shown([run])})",
                              "args": ["--run", run], "env": sorted((entry.get("env") or {}).keys())})
            elif entry.get("url"):
                found.append({"bridge": "mcp", "name": server, "label": f"The MCP server {server} in {name} ({cfg.shown([str(entry['url'])])})",
                              "args": ["--url", str(entry["url"])], "env": []})
    return found


def look_around(folder="."):
    """What this computer has that chrysty can join, read only, in about a second."""
    found = mcp_servers(folder)
    distro = os.environ.get("ROS_DISTRO")
    if distro:
        found.append({"bridge": "ros", "name": "Robot", "label": f"A ROS 2 robot or simulator ({distro}, this terminal's setup)",
                      "args": []})
    if os.path.exists("/run/robotd.sock"):
        found.append({"bridge": "microduck", "name": "Duck", "label": "Pollen Robotics' Microduck (robotd)", "args": []})
    if _port_open("127.0.0.1", 1883):
        found.append({"bridge": "mqtt", "name": "Home", "label": "An MQTT broker on this computer (Zigbee2MQTT, Tasmota, Shelly…)",
                      "args": ["mqtt://127.0.0.1", "--zigbee2mqtt"]})
    if _port_open("127.0.0.1", 8123):
        found.append({"bridge": "ha", "name": "Home", "label": "Home Assistant on this computer",
                      "args": ["http://127.0.0.1:8123", "--token-env", "HA_TOKEN"]})
    try:
        from serial.tools import list_ports  # pyserial, optional
        for port in list_ports.comports():
            found.append({"bridge": "usb", "name": "Board", "label": f"A board on {port.device} ({port.description})",
                          "args": ["--port", port.device]})
    except Exception:
        pass
    return found


OTHERS = [
    {"bridge": "camera", "name": "Camera", "label": "A camera on the network (its picture's or stream's address)"},
    {"bridge": "folder", "name": "Photos", "label": "A folder where photos land (a drone's card, a trail camera)"},
    {"bridge": "ble", "name": "Health", "label": "Bluetooth health devices or sensors"},
    {"bridge": "ha", "name": "Home", "label": "Home Assistant (lights, locks, plugs, sensors: thousands of brands)"},
    {"bridge": "mqtt", "name": "Home", "label": "MQTT or Zigbee2MQTT devices"},
    {"bridge": "ros", "name": "Robot", "label": "A ROS 2 robot or simulator (Nav2, Gazebo, Isaac Sim, Webots)"},
    {"bridge": "mcp", "name": "Robot", "label": "A robot with its own MCP server"},
    {"bridge": "usb", "name": "Board", "label": "A board on USB (the Arduino library)"},
    {"bridge": "program", "name": "Device", "label": "My own program (it uses the library: Device(...))"},
    {"bridge": "sim", "name": "Sim home", "label": "No hardware: chrysty's simulator (a home with a robot)"},
]


def _follow_up(choice):
    """The questions this choice needs: its flags (and a program for `program`)."""
    bridge, args = choice["bridge"], list(choice.get("args") or [])
    if bridge == "camera" and not args:
        args = [_ask("The picture's address (http://…/snapshot.jpg, http://…:81/stream, rtsp://…):")]
    elif bridge == "folder" and not args:
        args = [_ask("The folder:")]
    elif bridge == "ble":
        from .ble import HEALTH
        kinds = _ask(f"Which kinds ({', '.join(HEALTH)}), separated by spaces, or Enter to list what this computer hears:")
        args = [f"--{kind}" for kind in kinds.split() if kind in HEALTH] or ["--list"]
    elif bridge == "ha" and not args:
        args = [_ask("Home Assistant's address:", "http://homeassistant.local:8123"), "--token-env",
                _ask("The environment variable with its token (a long-lived token from your HA profile):", "HA_TOKEN")]
    elif bridge == "mqtt" and not args:
        args = [_ask("The broker:", "mqtt://127.0.0.1"), "--zigbee2mqtt"]
    elif bridge == "usb" and not args:
        args = ["--port", _ask("The board's port (COM5, /dev/ttyUSB0):")]
    elif bridge == "mcp" and not args:
        where = _ask("The server: a program to start here, or its address (http…):")
        args = ["--url", where] if where.startswith("http") else ["--run", where]
    if bridge == "mcp":
        stop = _ask("The tool that stops it, if it has one (Enter: none):")
        if stop:
            args += ["--stop", stop]
        for name in choice.get("env") or []:
            if not os.environ.get(name):
                _say(f"  its server wants {name} in the environment: set it before chrysty start")
    if bridge == "ros":
        try:
            from .find import draft_args
            args = draft_args(say=_say) or args
        except Exception as error:  # rclpy missing, no ROS graph yet
            _say(f"  couldn't look at the ROS 2 graph ({error}); using /cmd_vel and /odom")
            args = args or ["--cmd-vel", "/cmd_vel", "--odom", "/odom"]
        while True:
            place = _ask("A named place on its map, as `kitchen 2.5 1` (Enter when done):")
            if not place:
                break
            parts = place.split()
            if len(parts) in (3, 4):
                args += ["--place", *parts]
        if any(item == "--place" for item in args) and "--nav2" not in args:
            args.append("--nav2")
    if bridge == "sim" and not args:
        args = ["--only", "rover"]  # one code, one device; the whole home: chrysty sim --code rover=… --code feeder=…
        _say("  the rover now; the feeder, the home and the fridge too: chrysty sim --code rover=CODE --code feeder=CODE …")
    return args


def _key_exists(name):
    return os.path.exists(os.path.join(home(), f"{_slug(name)}.key"))


def run(settings, code=None):
    """Starts what chrysty.toml says, in this process (a bridge) or as the maker's own program."""
    name = settings.get("name") or "Device"
    if code:
        os.environ["CHRYSTY_CODE"] = code
    try:
        command = cfg.command(settings)
    except ValueError as error:
        return f"chrysty start: {error}"
    if settings.get("bridge") == "program" or (settings.get("program") and not settings.get("bridge")):
        _say(f"chrysty: {name}: {cfg.shown(command)}")
        try:
            return subprocess.call(command)
        except OSError as error:  # not found, or not a program this computer runs
            return f"chrysty start: couldn't start {command[0]!r}: {error.strerror or error}"
    argv = command[4:]  # after `python -m chrysty <bridge>`
    _say(f"chrysty: {name} through the {settings['bridge']} bridge. Stop with Ctrl+C.")
    return importlib.import_module(f".{settings['bridge']}", __package__ or "chrysty").main(argv)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="chrysty start", description="From pip install to a device in chrysty.")
    parser.add_argument("--again", action="store_true", help=f"ask again, even with {cfg.FILE} here")
    parser.add_argument("--code", help="the code from the app (Settings → Devices → Add a device): first run only")
    parser.add_argument("--config", default=cfg.FILE, help=f"the device's file (default: {cfg.FILE})")
    parser.add_argument("--line", help="the line's address, when the app's code says another one (never kept in the file)")
    parser.add_argument("--write-only", action="store_true", help=f"write {cfg.FILE}, don't start")
    args = parser.parse_args(argv)
    code = args.code or os.environ.get("CHRYSTY_CODE")
    if args.line:
        # As the bridges' own --line: for this run and what it starts (CHRYSTY_LINE), never written to chrysty.toml.
        os.environ["CHRYSTY_LINE"] = args.line.rstrip("/")
    settings = {}
    if not args.again:
        try:
            settings = cfg.load(args.config)
        except ValueError as error:
            return f"chrysty start: {error}"
    if settings:
        if args.write_only:
            return 0
        if not code and not _key_exists(settings.get("name") or "Device") and sys.stdin.isatty():
            code = _ask("The code from chrysty (Settings → Devices → Add a device):")
        return run(settings, code)
    if not sys.stdin.isatty():
        return (f"chrysty start: no {cfg.FILE} here and nobody to answer. Write one (`chrysty recipe` says how), check it "
                f"with `chrysty check`, then run `chrysty start --code <the app's code>`.")
    _say("chrysty start: looking around this computer (read only)…")
    found = look_around()
    choices = found + OTHERS
    for index, choice in enumerate(choices, 1):
        _say(f"  {index:>2}. {choice['label']}{'  ← found here' if choice in found else ''}")
    while True:
        picked = _ask("Which one?", "1")
        if picked.isdigit() and 1 <= int(picked) <= len(choices):
            choice = choices[int(picked) - 1]
            break
    if choice["bridge"] == "program":
        program = _ask("The command that starts it:", "python3 robot.py")
        settings = {"bridge": "program", "program": program}
        _say("  it uses the library: Device(name=..., ...) and never writes the line's address (chrysty check sets it).")
    else:
        settings = {"bridge": choice["bridge"], "args": _follow_up(choice)}
    settings["name"] = _ask("Its name in chrysty:", choice.get("name") or "Device")[:40]
    about = _ask("What it is, in a few words (Enter: skip):")
    if about:
        settings["about"] = about[:200]
    path = cfg.write(settings, path=os.path.abspath(args.config))
    _say(f"  wrote {path}: next time, just `chrysty start`. `chrysty check` tries it on this computer first.")
    if cfg.without_passwords(settings.get("args") or [])[1]:
        env = cfg.PASSWORD_ENV.get(settings.get("bridge"))
        _say(f"  its address's password isn't kept in {os.path.basename(path)}: "
             + (f"set {env} before the next `chrysty start`." if env else "give the address again next time (chrysty start --again)."))
    if args.write_only:
        return 0
    if not code and not _key_exists(settings["name"]) and choice["bridge"] != "sim":
        code = _ask("The code from chrysty (Settings → Devices → Add a device):")
    return run(settings, code)
