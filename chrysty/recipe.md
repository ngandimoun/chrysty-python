# Connect this device to chrysty

You are a coding agent (Claude Code, Cursor, Codex…) and the person wants this robot, camera, sensor or board in
chrysty, where their agents and apps can use it. This file is the whole recipe. Follow it in order and don't invent APIs:
everything you need is named here, and `chrysty <what> --help` shows every flag.

## 1. See what the device already has (read only)

Look before you write anything. Never send a command to the robot while you look.

| You find | Use | Notes |
| --- | --- | --- |
| An MCP server for the robot (`.mcp.json`, `mcp.json`, a `server.py` with FastMCP or `@mcp.tool`) | the **mcp** bridge | Its tools become the device's commands. `readOnlyHint` tools run at once, `destructiveHint` tools wait for the owner's tap, image results become photos. |
| ROS 2 (`ROS_DISTRO` set, `ros2 topic list` works), Nav2, Gazebo, Isaac Sim, Webots | the **ros** bridge | Run `chrysty find` first: it lists the topics and actions and drafts the flags. Places are `--place NAME X Y [YAW]` on Nav2's map. |
| Home Assistant | the **ha** bridge | A long-lived token in an environment variable (`--token-env HA_TOKEN`), never in a file. |
| An MQTT broker, Zigbee2MQTT, Tasmota, Shelly | the **mqtt** bridge | `--zigbee2mqtt` finds every Zigbee device by itself. |
| A board on USB running chrysty's Arduino library | the **usb** bridge | `--port COM5` or `/dev/ttyUSB0`. |
| A network camera (a snapshot URL, an MJPEG or RTSP stream) | the **camera** bridge | Only changed pictures are sent. |
| A folder where photos land | the **folder** bridge | |
| Bluetooth health devices or BTHome sensors | the **ble** bridge | `chrysty ble --list` says what this computer hears. |
| Python code that drives the device | the **library**, in its own program | See step 3. |
| Nothing yet | `chrysty sim` | A simulated home with a robot, to build and test agents first. |

## 2. Write chrysty.toml (no code)

One file, next to the device's code. It holds the bridge and its flags exactly as on the command line. Never a pairing
code, a key, a token, a password or the line's address: `chrysty start` and `chrysty check` set those where it runs. An
address keeps its user name, not its password (`http://admin@192.168.1.20/snapshot.jpg`): the camera reads it from
`CAMERA_PASSWORD`, an MQTT broker from `MQTT_PASSWORD`. `chrysty check` says so when the file holds one.

```toml
name = "Saras"
about = "Two-wheeled robot with a camera, in the living room"
bridge = "mcp"
args = ["--run", "python3 servers/robot_server.py", "--stop", "stop_motors", "--ask", "open_gripper"]
```

For the device's own program instead of a bridge:

```toml
name = "Feeder"
about = "Cat feeder with a bowl camera"
bridge = "program"
program = "python3 feeder.py"
```

## 3. Or write a small program with the library

```python
from chrysty import Device

feeder = Device(name="Feeder", about="Cat feeder with a bowl camera")   # no code, no line, no key here

@feeder.command("feed", about="Drop one portion of dry food", risky=False, moves=True, limit=20)
def feed(grams=20):    # its arguments are the function's own
    motor.dispense(grams)
    return f"{grams} g dropped"

@feeder.command("snap", about="Take a photo of the bowl now", risky=False, moves=False, limit=10)
def snap():
    feeder.photo(camera.capture(), force=True)

@feeder.on_stop
def halt(why):            # "stop" (someone pressed Stop), "line_lost" (2 s without the line), "limit" (past its time)
    motor.stop()

feeder.declare_reading("food_left", unit="%", about="Food left in the tank")
feeder.declare_event("cat_ate", about="The cat ate from the bowl")
feeder.reading("food_left", 64)
feeder.run()
```

The calls, all of them (always by keyword): `Device(name=…, about=…, stop_after=2.0, log=print)`,
`@device.command(name, about, risky, moves, limit, args)`, `@device.on_stop`, `device.declare_reading(name, unit,
about, health)`, `device.declare_event(name, about, health)`, `device.reading(name, value)`, `device.readings(**values)`,
`device.event(name, **data)`, `device.photo(image, force=False)`, `device.queue_photo(image)`, `device.moving(on)`,
`device.run()`, `device.close()`.

## 4. The rules chrysty's line enforces

- **Names.** A command is small letters, digits and `_`, starting with a letter, 32 characters at most; 50 commands, 8
  arguments each. Events and readings: the same, 40 characters, 30 events, 32 readings.
- **Shared names.** When the device can do one of these, use exactly this name, so any agent, app or game uses it the
  same way on every maker's device: `snap` (take a photo now; no arguments; `moves=False`), `say` (`words`; speak them;
  `moves=False`), `go_to` (`place`; go to a named place; `moves=True`), `dock` (go back to its charger; `moves=True`).
- **Stop is already there.** Every device has chrysty's Stop button and stops by itself 2 seconds after its line goes
  quiet. Don't add a command named `stop`: put what stopping does in `on_stop` (or the mcp bridge's `--stop TOOL`).
- **Its own detector.** When it already recognizes things (a cat, a person, a parcel), declare one event per label,
  `seen_<label>` (`seen_cat`), sent at most once every 30 seconds per label, with a photo right after when it has a
  camera. A watch on that event wakes only when it sees it (the ros bridge's `--detections` does this for you).
- **Risky.** `risky=True` for anything that unlocks, opens, heats, cuts, spends, sends or can hurt someone: it waits for
  the owner's tap every time. `risky=False` for what is safe to run at once. Left out, chrysty's AI judges it from
  `about`, and until then it waits for a tap.
- **Moves.** `moves=False` for commands that don't move anything (`snap`, `say`, reading a sensor).
- **Limit.** Seconds a command may take, 1 to 600; past it, it is stopped.
- **Readings** are numbers, `True`/`False`, short texts (120 characters) or `None`. Give each a unit and an `about`.
  `health=True` only for health readings (weight, blood pressure, a pill taken): they are kept only after the owner's yes.
- **Photos** are JPEG, PNG or WebP, 512 KB at most, one a second at most, and never carry where they were taken (no
  EXIF GPS: send the picture only).
- **Words people read** (`about`) are plain and short: what it does, not how.

## 5. Check it on this computer, then pair it

```sh
chrysty check                       # runs chrysty.toml against a line on this computer: nothing leaves this computer
chrysty check --moving go_to --args '{"place": "kitchen"}'     # also the 2-second stop (make room around the robot)
```

Fix every `fix` line and run it again until it says `Ready`. Then ask the person for the code from chrysty
(Settings → Devices → Add a device; it works once, for 10 minutes) and run:

```sh
chrysty start --code K7Q-29F
```

The key is kept in `~/.chrysty`, never in the project. `chrysty.toml` holds no secret (`chrysty start` writes none, and
leaves out a password given in an address); don't commit `~/.chrysty` or a code.

## 6. What the person does next, in chrysty

Their device has its own agent at once. They can let their other agents and apps use it, pick which agent it talks as,
ask to be told when something happens ("tell me when the cat ate"), and watch it from their phone. Say so in one line
when you are done, with the device's name.
