"""chrysty.toml: how a device joins chrysty, written by `chrysty start` (or by a coding agent) and read by `chrysty
start` and `chrysty check`. It holds the bridge and its flags, exactly as on the command line, never a code or a key:

    # chrysty: how this device joins. Change it, then run `chrysty start` again.
    name = "Saras"
    about = "Robot car with two cameras"
    bridge = "mcp"
    args = ["--run", "python3 servers/robot_server.py", "--stop", "stop"]

The pairing code is used once (`chrysty start --code K7Q-29F`, or asked); the key is kept in ~/.chrysty, never here.
An address's password stays out too (a camera's http://user@…: CAMERA_PASSWORD; a broker's mqtt://user@…: MQTT_PASSWORD).
"""

import json
import os
import re
import urllib.parse

FILE = "chrysty.toml"
BRIDGES = ("pretend", "camera", "folder", "ble", "mqtt", "usb", "ros", "microduck", "mcp", "ha", "sim", "program")
# Flags a check or a start gives itself: never kept in the file (a code works once; the line and the key are chosen
# where it runs).
PRIVATE_FLAGS = ("--code", "--line", "--key-file")
# An address's password (http://user:password@…) never goes in the file either (review 2026-12-16): these bridges read
# it from this environment variable when the address has a user name and no password.
PASSWORD_ENV = {"camera": "CAMERA_PASSWORD", "mqtt": "MQTT_PASSWORD"}
# Bridges whose device says its own name: a board in its hello (usb), each simulated device (sim), the maker's program.
NAMES_ITSELF = ("usb", "sim", "program")
_ADDRESS_PASSWORD = re.compile(r"\b([A-Za-z][A-Za-z0-9+.-]*://)([^\s/?#@:]*):([^\s/?#@]*)@")


def strip_private(args):
    """`args` without --code, --line and --key-file (each with its value)."""
    out, skip = [], False
    for item in args:
        if skip:
            skip = False
            continue
        if item in PRIVATE_FLAGS:
            skip = True
            continue
        if any(item.startswith(flag + "=") for flag in PRIVATE_FLAGS):
            continue
        out.append(item)
    return out


def private_flags(args):
    """Which of --code, --line and --key-file `args` holds (a file's are never used: see `command`)."""
    return sorted({flag for item in args for flag in PRIVATE_FLAGS if item == flag or str(item).startswith(flag + "=")})


def without_passwords(args, mask=""):
    """`args` with every address's password taken out (scheme://user:password@… → scheme://user@…, or user:<mask>@
    with a mask), and the passwords found, as written in the address (decoded)."""
    out, found = [], []

    def take(match):
        if not match.group(3):
            return match.group(0)
        found.append(urllib.parse.unquote(match.group(3)))
        return f"{match.group(1)}{match.group(2)}{':' + mask if mask else ''}@"

    for item in args:
        out.append(_ADDRESS_PASSWORD.sub(take, str(item)))
    return out, found


def shown(parts):
    """A command for the screen or a log: every address's password as •••."""
    return " ".join(without_passwords(parts, mask="•••")[0])


def with_password(address, password):
    """The address with this password, when it has a user name and no password of its own (CAMERA_PASSWORD)."""
    if not password or "://" not in str(address):
        return address
    try:
        parts = urllib.parse.urlsplit(address)
    except ValueError:
        return address
    if parts.username is None or parts.password is not None:
        return address
    user, _, host = parts.netloc.rpartition("@")
    return urllib.parse.urlunsplit(parts._replace(netloc=f"{user}:{urllib.parse.quote(password, safe='')}@{host}"))


def split_program(text, windows=None):
    """A program's command line as its parts. On Windows a quoted path keeps no quotes ("C:\\Program Files\\…" is one
    part, without them: the command gets them once)."""
    import shlex
    windows = os.name == "nt" if windows is None else windows
    parts = shlex.split(text, posix=not windows)
    if windows:
        parts = [part[1:-1] if len(part) >= 2 and part[0] == part[-1] and part[0] in "\"'" else part for part in parts]
    return parts


def _quote(text):
    return json.dumps(str(text), ensure_ascii=False)


def dump(config, notes=None):
    """The file's text. `notes`: comment lines for the top (a draft's choices to tick, what each flag does)."""
    lines = ["# chrysty: how this device joins. Change it, then run `chrysty start` again.",
             "# The pairing code is asked once; the key stays in ~/.chrysty, never in this file."]
    for note in notes or []:
        lines.append(("# " + note).rstrip())
    for field in ("name", "about", "bridge", "program"):
        if config.get(field):
            lines.append(f"{field} = {_quote(config[field])}")
    args = without_passwords(strip_private(config.get("args") or []))[0]
    if args:
        lines.append("args = [" + ", ".join(_quote(item) for item in args) + "]")
    return "\n".join(lines) + "\n"


def write(config, folder=".", notes=None, path=None):
    """Writes the file (`path`, else chrysty.toml in `folder`): never a code, a line, a key or a password."""
    path = path or os.path.join(folder, FILE)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(dump(config, notes))
    return path


_LINE = re.compile(r'^([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+?)\s*$')


def _value(text):
    """A TOML value of the kinds this file uses: a string, an array of strings, a number, true or false."""
    text = text.strip()
    if text.startswith("["):
        items, at, depth, current, quote = [], 1, 0, "", None
        body = text[1:text.rindex("]")]
        index = 0
        while index < len(body):
            char = body[index]
            if quote:
                current += char
                if char == "\\" and quote == '"' and index + 1 < len(body):
                    current += body[index + 1]
                    index += 1
                elif char == quote:
                    quote = None
            elif char in "\"'":
                quote = char
                current += char
            elif char == ",":
                if current.strip():
                    items.append(_value(current))
                current = ""
            elif char == "#":
                break
            else:
                current += char
            index += 1
        if current.strip():
            items.append(_value(current))
        return items
    if text.startswith('"'):
        end = 1
        while end < len(text):
            if text[end] == "\\":
                end += 2
                continue
            if text[end] == '"':
                break
            end += 1
        return json.loads(text[:end + 1])
    if text.startswith("'"):
        return text[1:text.index("'", 1)]
    text = text.split("#", 1)[0].strip()
    if text in ("true", "false"):
        return text == "true"
    try:
        return int(text)
    except ValueError:
        return float(text)


def load(path=FILE):
    """The file's settings ({} when there is none). A file that can't be read raises ValueError with its line."""
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as handle:
        text = handle.read()
    try:
        import tomllib  # Python 3.11 and later
        data = tomllib.loads(text)
    except ImportError:
        data = {}
        for number, line in enumerate(text.splitlines(), 1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            match = _LINE.match(stripped)
            if not match:
                raise ValueError(f"{path}, line {number}: can't read {stripped[:60]!r}")
            try:
                data[match.group(1)] = _value(match.group(2))
            except (ValueError, IndexError) as error:
                raise ValueError(f"{path}, line {number}: {error}") from None
    except Exception as error:  # tomllib.TOMLDecodeError
        raise ValueError(f"{path}: {error}") from None
    bridge = data.get("bridge")
    if bridge is not None and bridge not in BRIDGES:
        raise ValueError(f"{path}: bridge must be one of {', '.join(BRIDGES)}")
    args = data.get("args", [])
    if not isinstance(args, list) or not all(isinstance(item, (str, int, float)) for item in args):
        raise ValueError(f"{path}: args is a list of the bridge's flags, as on the command line")
    data["args"] = [str(item) for item in args]
    return data


def command(config):
    """The command that runs this device: a bridge of the library (`python -m chrysty <bridge> …`) or the maker's own
    program (`program = "python3 robot.py"`). ValueError when it says neither."""
    import sys
    if config.get("program") and not config.get("bridge") or config.get("bridge") == "program":
        if not str(config.get("program") or "").strip():
            raise ValueError(f'{FILE}: bridge "program" needs program = "…", the command that starts it')
        return split_program(config["program"])
    if not config.get("bridge"):
        raise ValueError(f"{FILE}: no bridge (or program) to run")
    # Never a code, a line or a key from the file (review 2026-12-16: `chrysty check` runs it against its own line on
    # this computer, and a --line or --key-file here would reach chrysty's real line): they are chosen where it runs.
    args = strip_private(list(config.get("args") or []))
    if config.get("bridge") == "sim":  # each simulated device has its own name: --name rover=Rex
        return [sys.executable, "-m", "chrysty", "sim", *args]
    if config.get("name") and "--name" not in args and config["bridge"] not in NAMES_ITSELF:
        args += ["--name", config["name"]]
    if config.get("about") and "--about" not in args and config.get("bridge") in ("ble", "camera", "folder", "mcp", "mqtt", "ros", "ha"):
        args += ["--about", config["about"]]
    return [sys.executable, "-m", "chrysty", config["bridge"], *args]
