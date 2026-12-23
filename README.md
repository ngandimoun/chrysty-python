# chrysty for devices (Python)

Connect a robot, a camera, a sensor or any board that runs Python to its app in chrysty:
readings and events go up, commands come down, photos go up when the picture changes, and the device stops by itself
within 2 seconds when its network goes. Standard library only; Pillow (optional) lets it skip photos that didn't change,
make big photos smaller and accept Pillow images. Python 3.8 or later.

From `pip install` to a device in chrysty with one command: see [From pip install](#from-pip-install-start-check-recipe-find).
No hardware yet: [a simulated home](#no-hardware-chrysty-sim). Something wrong: [chrysty doctor](#when-something-goes-wrong-chrysty-doctor).
No code at all for a network camera or a folder of photos: see [Bridges](#bridges-a-camera-or-a-folder-no-code). A robot
that talks with people, Pollen Robotics' Microduck, or a robot with its own MCP server: see
[Robots](#robots-live-talk-microduck-mcp). Devices you sell, each with its claim code: see
[Units](#units-devices-people-buy).

## From pip install: start, check, recipe, find

```bash
pip install chrysty
chrysty start
```

`chrysty start` looks around this computer (read only), asks what you have, asks the code from chrysty once (Settings →
Devices → Add a device: `K7Q-29F`, 10 minutes), writes `chrysty.toml` here and starts the right bridge. Next time,
`chrysty start` runs `chrysty.toml` without asking. It finds by itself a robot's MCP server in `.mcp.json`, a ROS 2
setup, Pollen's Microduck, an MQTT broker or Home Assistant on this computer, and boards on USB; it asks the rest.

| You say | It does |
| --- | --- |
| `chrysty start` on a Raspberry Pi with ROS 2 sourced | Drafts the robot's topics (`chrysty find`: the other candidates are listed to swap in), asks its places' names (`kitchen 2.5 1`), writes `chrysty.toml`, pairs and starts the ros bridge. |
| `chrysty check` before you ship | Runs your device against a line on this computer: its hello, `snap`, Stop, a message it doesn't know, a dropped line. `--moving go_to --args '{"place": "kitchen"}'` checks the 2-second stop too. Exits 1 when something must be fixed. |
| `chrysty recipe` | Writes `CHRYSTY.md`: what a coding agent (Claude Code, Cursor…) reads to connect this device for you, with the rules (names, risky, moves, the 2-second stop) and the shared names. |
| `chrysty find --write` in a ROS 2 setup | Lists what the robot offers (drive, odometry, camera, battery, Nav2, docking, its detector), read only, and writes the draft to `chrysty.toml`. |

The code from the app is never kept in `chrysty.toml` (nor `--line` or `--key-file`, and never used from it): only the
key, in `~/.chrysty/<name>.key`. An address's password stays out too (`http://admin@192.168.1.20/…`): the camera reads it
from `CAMERA_PASSWORD`, an MQTT broker from `MQTT_PASSWORD`. In Settings → Devices the app shows the two lines to type,
with the code in them.

## No hardware: chrysty sim

```bash
chrysty sim                 # a home: Rover (a robot), Feeder (a cat feeder), Home (lights, door, heating), Fridge
chrysty sim --local         # nothing reaches chrysty: a line on this computer for each
```

Each one is a real device in chrysty (its own code the first time, its key in `~/.chrysty/sim-<name>.key`): build an
agent or an app with them and see it work before the hardware exists. The view at http://127.0.0.1:8765 (this computer
only) shows the home and plays the story: the cat walks to the bowl, a sock on the floor stops Rover (`stuck`), the
doorbell rings, the fridge stays open. "Tell me when the cat comes" → a watch on `seen_cat`; "Rover, go to the kitchen
and take a photo" → `go_to` then `snap`. `--speed 20` plays the day twenty times faster.

For a big simulator (Gazebo, Isaac Sim, Webots, TurtleBot3 with Nav2), run `chrysty find` in its ROS 2 setup and the
ros bridge: the simulator is a robot like any other.

## When something goes wrong: chrysty doctor

```bash
chrysty doctor                  # the device in this folder's chrysty.toml
chrysty doctor --name Rover     # one by its name
```

Read only. It checks Python, `chrysty.toml`, what the bridge needs (bleak, pyserial, rclpy, Pillow, a Home Assistant
token in its variable: set or not, never shown), the device's key, whether this computer reaches its line, and shows the
last lines of the device's own log (`~/.chrysty/<name>.log`, written as it runs, the last 400 lines at most). That log
never holds a key or a code (masked), a reading, a photo or what it heard or said (a spoken reply is "said a reply"), so
you can send it with a question. It exits 1 when something must be fixed.

## Shared names

When your device can do one of these, use exactly this name, so agents and apps made for another device work with yours
too: `snap` (a photo now), `say` (`words`), `go_to` (`place`), `dock`
(back to its charger). Stop is never a command: every device has chrysty's Stop and stops by itself 2 seconds after its
line goes quiet. Its own detector: one event per label, `seen_<label>` (`seen_cat`), at most one every 30 seconds per
label; a watch on it wakes only when it sees it. `protocol.SHARED_COMMANDS` and `protocol.SEEN_PREFIX` keep the list.

## Pair it

In chrysty, open Settings → Devices → Add a device, or for one of your apps its ••• → Devices → Add a device, and copy
the starter code it shows (an app's names its commands), or take the code (`K7Q-29F`, valid for 10 minutes). The code works once: the device trades it
for its own key, kept in `~/.chrysty/<name>.key`. Keep that file private; delete it to pair again.

```python
from chrysty import Device

bolt = Device(code="K7Q-29F", name="Bolt", about="Robot vacuum, kitchen floor")

@bolt.command("go", about="Drive to a room by its name", risky=False, limit=60)
def go(room):
    drive_to(room)          # runs in the library's command thread
    return "arrived"        # people see it as the answer

@bolt.command("unlock", about="Open the front door", risky=True, moves=False)
def unlock():
    door.open()

@bolt.on_stop
def halt(why):              # "stop" (someone pressed Stop), "line_lost" (2 s without the line) or "limit" (past its time)
    motors.stop()

bolt.declare_event("stuck", about="Can't move any more")   # people can ask: "when you're stuck, tell me"

bolt.reading("battery", 81)                  # send when it changes
bolt.event("stuck", where="hallway")
bolt.photo(camera.capture())                 # JPEG/PNG/WebP bytes, a file, or a Pillow image; right after an event, the alert shows it
bolt.run()                                   # connects, reconnects, until Ctrl+C or bolt.close()
```

## What each part does

| Call | What |
| --- | --- |
| `Device(code, name, line, key_file, about, stop_after=2.0, log=print)` | `code` only on the first run. `line`: the line's address (the pairing gives it; the env `CHRYSTY_LINE` too). |
| `@device.command(name, about, risky, moves=True, limit=30, args=None)` | A command people can run. Its arguments are the function's own. `risky`: `True` asks the owner's OK each time and drivers can't run it; `False` runs at once; leave it out and chrysty's AI judges it from `about` (risky until judged). `moves=False` for commands that don't move anything. `limit`: seconds it may take (1–600): past it, it is answered `timeout`, and one that moves is stopped (`on_stop` gets `"limit"`). |
| `device.reading(name, value)` / `device.readings(**values)` | Numbers, `True`/`False`, short texts (120 characters) or `None`. Sent at once; written to chrysty's history in batches. |
| `device.declare_reading(name, unit="", about="", health=False)` | What a reading is: its unit ("kg", "°C"), what it means, and whether it is a health reading (kept only after an owner's yes in the app). Once a health reading, always one, even declared again without the mark (the database keeps the mark too, whatever a later version of your code says). |
| `device.declare_event(name, about="", health=False)` | An event this device sends and what it means (before `run()`; 30 at most, `about` 200 characters). Its agent offers it: people can ask to be told ("when you're stuck, tell me"). Send a photo right after the event when the camera can show it: the alert carries it. `health=True` for a pill box opened or a fall: like a health reading, kept only after an owner's yes, and marked for good. |
| `device.event(name, **data)` | Something that happened (2 KiB of data at most). |
| `device.photo(image, force=False, name=None, taken=None)` | Sent only when the picture changed (with Pillow: a 16×16 grey copy differs by 4 levels or more on average; without: any byte). 512 KiB at most, 1 second apart; only the newest waits. `name`: its file's; `taken`: when the camera took it (a `datetime` or seconds since 1970). |
| `device.queue_photo(image, name=None, taken=None, on_sent=None, timeout=None)` | Every photo of a batch, in order, none skipped (a card, a scan): one a second, across a dropped line; waits while 4 are queued. `on_sent(ok, why)` once the line has it, or its reason. `photos_waiting()`, `wait_photos(timeout)`. |
| `device.moving(True / False)` | The device moves by itself (not through a command): arms the 2-second stop. |
| `Device(..., talk=16000, speaker=True)` | Push to talk: hold a button, talk, let go, and its agent answers out loud (`speaker=False`: as words only). 8,000 or 16,000 samples a second. |
| `device.talk(samples)` / `device.talk_end(cancel=False)` | While the button is held: what the microphone heard (16-bit samples, one channel); when it is let go, `talk_end()`. It listens only then. 0.3 to 30 s a talk. |
| `@device.on_say` / `@device.on_said` / `@device.on_talk` | `on_say(samples, rate)`: a piece of the answer to play, as it comes (at most a second ahead). `on_said(words, spoken)`: its words, once over. `on_talk(state, why, ms)`: `heard`, or `failed` and why (`too_short`, `too_many`, `no_consent`, `offline`…). Stop, or holding the button again, stops the answer. |
| `Device(..., live=True)` / `device.live(mic, speaker, camera=None, on_change=None)` | Live talk: someone at the device talks with its agent as in a phone call ([Robots](#robots-live-talk-microduck-mcp)). |
| `@device.on_stop` | Called on Stop and when the line is lost while moving. `device.stopping` tells a running command to end. |
| `@device.on_unclaimed` / `device.unclaimed` / `device.claim` / `device.reset()` | A unit people buy ([Units](#units-devices-people-buy)): `on_unclaimed(code)` while nobody has it, its claim code, and its reset button. |
| `device.start()` / `device.run()` / `device.close(wait=0)` | Start in the background, or block; `close()` ends the line (`wait`: seconds to let the command running end first). |

A photo's hidden details (its place, the camera's make and serial number) never leave: only the picture and its
orientation. With Pillow, a photo over 512 KiB is made smaller (1,600 px at most) instead of being refused.

`PairError`: the code didn't work (get a new one). `LineRefused`: stopped for good (a wrong key, removed from its app,
or the same key running twice): pair it again.

## The 2-second stop

While a command that moves runs, or after `moving(True)`, the library pings the line every 0.5 s. With no answer for
2 seconds (`stop_after`) it stops by itself: every `on_stop(fn)` gets `"line_lost"`, `device.stopping` turns true, and
waiting commands are dropped. **It is a backstop, not the device's safety**: keep your own limits (bumpers, timeouts,
an emergency stop) on the device itself.

## Units: devices people buy

You make a device and sell it: each unit gets its own claim code, and whoever buys one adds it with that code. In
chrysty, in your device's app: ••• → Devices → New product ("Bolt") → Factory code. It is shown once: keep it for the
factory.

```bash
python -m chrysty unit --factory ABCDE-FGHJK-LMNPQ-RSTUV --name bolt     # on each unit, once: prints its claim code
python -m chrysty unit --name bolt                                       # its claim code again, for its screen
python -m chrysty unit --reset --name bolt                               # its reset button: back to nobody
```

The first trades the factory code for the unit's own key (`~/.chrysty/bolt.key`) and its claim code (`K7Q2-9FM4-X8PD`,
kept beside it in `bolt.key.claim`): print it on the unit's sticker. Made on the factory's computer, `--key-file` says
where, and both files go onto the unit. Then the unit's own program needs no code:

```python
bolt = Device(name="bolt", about="A desk robot")

@bolt.on_unclaimed
def show(code):             # nobody has it yet (new, or given back): show the code on its screen
    screen.show(f"Add me in chrysty: {code}")
```

| You do | It does |
| --- | --- |
| Start a unit nobody has claimed | `run()` waits on its line, `unclaimed` true, `on_unclaimed(code)` called; nothing is kept for it. |
| Lea types `k7q2 9fm4 x8pd` in chrysty (••• → Devices → Add your device) | It connects at once as Lea's Bolt: `unclaimed` turns false and `device.connected` (a `threading.Event`) is set. Then the line gives it a new key for Lea's time: kept beside the old one (`bolt.key.next`), its line opened with it at once, then it is the key (`its new key works`). |
| Lea removes it in chrysty | It logs `nobody's now`, keeps its key and waits again (`on_unclaimed` once more): the same sticker works for its next owner. |
| Its reset button, held (`bolt.reset()`) | Back to nobody, as a Remove: `True` if someone had it. Ask for a long press. |
| A code typed wrong 10 times in an hour | chrysty asks that person to try later. |

`device.claim`: its claim code (or `None` for a device paired the usual way). Each owner's time has its own key, so a
key someone saw before (yours at the factory, an earlier owner's) opens nothing and resets nothing once the next owner
has it; its key file and the new one are written whole or not at all, readable by their owner only. The claim code
stays from owner to owner. It stops for good (`LineRefused`) on a wrong key, or once your product is gone and its last
owner removes it. Deleting your chrysty account doesn't take your product away while your app has buyers. You see your
units' counts in chrysty (made, owned, online, errors: your own units don't count), never who owns one or what it
sends.

**The factory code is a secret:** whoever has it can make units of your product (up to 1,000). Run `unit --factory` on
the factory's computer and copy the key files onto the units, never ship the code inside a unit's program or image, and
make a new one in chrysty when a batch is done (units already made keep working).

## Bridges: a camera or a folder, no code

**A network camera** (anything with a picture address: `http://…/snapshot.jpg`, an MJPEG stream, or RTSP with ffmpeg):

```bash
python -m chrysty camera http://192.168.1.20/snapshot.jpg --code K7Q-29F --name "Front door"
python -m chrysty camera "http://maya:secret@192.168.1.20/cgi-bin/snapshot.cgi" --name "Front door"   # Basic or Digest
python -m chrysty camera rtsp://192.168.1.20:554/stream1 --with-ffmpeg --name "Front door"
```

It looks every 10 s (`--every`) and sends the picture only when it changed. Its command `snap` takes one now (an
agent's "what do you see?"). When the camera doesn't answer for 30 s (`--lost-after`): the event `camera_lost` and the
reading `camera` "not answering"; then `camera_back` and "ok". The password never shows in its log; with the user name
alone in the address (`http://admin@…`, as `chrysty.toml` keeps it), it comes from `CAMERA_PASSWORD`. `--insecure` for a
camera's own HTTPS certificate.

**A folder** (a drone's memory card, trail cameras, a microscope's or a scanner's output):

```bash
python -m chrysty folder "C:\Flights\Dec 15" --code K7Q-29F --name SkyCheck
python -m chrysty folder ~/scans --name Scans --skip-existing     # first run: only photos added from now
```

Every JPEG, PNG and WebP in it and in its folders goes, oldest first, one a second, with its path inside the folder
(`DCIM/100MEDIA/DJI_0042.JPG`) and when it was taken (the camera's own time, else the file's). Hidden folders and files
and anything else are never read. A photo still being copied waits until it holds still. Nothing goes twice: the key
file's `.sent` remembers each one (delete it to send them all again). When all are in, the event `photos_in` says how
many, the first and the last. Pillow is needed for photos over 512 KiB.

Both take `--code` (the first run), `--name`, `--about`, `--line` and `--key-file` like `Device`, and stop with Ctrl+C.

**Home Assistant** (lights, plugs, locks, blinds, heating, vacuums and sensors of thousands of brands):

```bash
export HA_TOKEN=…   # your Home Assistant profile → Security → Long-lived access tokens
chrysty ha http://homeassistant.local:8123 --token-env HA_TOKEN --only "light.*" lock.front_door "sensor.living_room_*"
chrysty ha http://homeassistant.local:8123 --token-env HA_TOKEN --list      # what it would offer, nothing changed
```

Sensors become readings, and so do the states of locks, doors, blinds, lights, heating and vacuums ("jammed", "open",
"on": locks and doors first, while there is room); doors, motion, smoke and doorbells become events, and each kind of
thing one command naming it (`turn_on light.kitchen`, `lock`, `set_temperature`, `clean`, `run` a scene). A thing is
offered only for what Home Assistant says it can do. A command answers what Home Assistant says happened: a lock, a
door or a blind is waited for until it is done, and one that jams or ends elsewhere is a failed command in Home
Assistant's own words, never a success. Unlocking and opening a garage door or a gate wait for an owner's tap; a plug's
switch is judged by chrysty's AI (a plug can power anything). Alarms and cars are left out. The token stays in its
variable, never on the command line or in a file.

**A ROS 2 robot's dock and its own detector:** `chrysty ros … --dock --dock-id home_dock` adds `dock` through Nav2's
docking server; `--detections /detections cat person` turns its vision_msgs detector into `seen_cat` and `seen_person`
events, with a photo after each when it has a camera.

## Robots: live talk, Microduck, MCP

**Live talk.** A device with a microphone and a speaker, and maybe a camera, talks with its agent as a phone does in a
call. It needs LiveKit's SDK on the device (`pip install livekit`), and its minutes are its owner's, as a call from
their phone.

```python
bolt = Device(name="Bolt", live=True)

def pressed():                     # someone at Bolt pressed its talk button
    talk = bolt.live(mic=mic, speaker=play, camera=camera, on_change=light)
    # "Bolt, what do you see?" -> its agent answers out loud, from what the camera shows
```

- `mic`: anything with `rate` and `read(samples)` (16-bit samples, one channel); `speaker(samples, rate)` plays the
  agent's voice (24 kHz); `camera()` returns `(width, height, RGBA bytes)` or JPEG/PNG bytes; `on_change(state, why)`
  says `on` when the microphone is live (**light the device's light**: people near it must know) and `ended` with why.
- **Echo**: when the microphone hears the robot's own speaker, its agent would take its own voice for a person's and stop
  in the middle of a sentence. `live()` finds that echo by itself and takes it out, and people can still speak over the
  agent. A microphone that already does this goes as it is; `live(..., remove_echo=False)` turns it off.
- `talk.end()` hangs up, `talk.wait()` waits for the end, `talk.privacy()` stops the microphone and the camera (the
  talk stays, silent) until `talk.privacy(False)`. 10 minutes a talk at most, 30 talks an hour.
- Why it ended (`talk.why`): `hangup`, `limit`, `agent_left`, `no_agent`, `busy` (its owner is in a call with its
  agent), `too_soon` (pressed again within 2 s, or soon after a refusal: wait a moment), `removed` (removed from its
  app: the talk ends at once), and a few rarer ones.
- **It listens only when your code calls `live()` for a person at the device**: never by itself, never a wake word.
- **What it may say there**: whatever is asked at the device (a live talk, push to talk) is answered without its
  owner's memories, notes or writing style, since anyone may be standing there. Ask on the phone for those.
- Checked against `livekit` 1.3.0 (2026-12-16, Windows): every name and call this library uses, mic and camera frames
  through its native library, and a room it can't reach, which ends the talk as `failed` after about 16 seconds. The
  echo: real talks with a pretend robot (2026-12-24), not with a real one yet.
- Try it without a robot: `python -m chrysty live --wav question.wav --record answer.wav --photo view.ppm --code …`
  asks the question in a WAV file and keeps the agent's answer.

**Pollen Robotics' Microduck** (on the duck, through its own `robotd`):

```bash
python -m chrysty microduck --code K7Q-29F
python -m chrysty microduck --robotd tcp://duck.local:7070 --frames http://duck.local:8080/frame --code K7Q-29F
```

"@Duck walk forward 50 cm", "turn around", "do a bow", "say hello", "look left", "what do you see?". Standing up and
resting ask its owner first each time. People can be told when it falls, is picked up, is petted, hears a bang or runs
low on battery. It never sends `robot.relax` (it drops the robot on the floor). Stop, 2 seconds without the line while it
moves, or closing the bridge: `robot.stop` at once, and it stays standing.

**A robot's own MCP server** (chrysty's MCP client; nothing here is an MCP server, so no other AI comes in through it):

```bash
python -m chrysty mcp --run "python rover_server.py" --name Rover --code K7Q-29F       # a server this computer starts
python -m chrysty mcp --url http://rover.local:8000/mcp --name Rover --code K7Q-29F    # a server on the robot
```

Its tools become the device's commands: "@Rover go to the kitchen" calls its `go_to` tool once. A tool its server
marks read only runs without a tap; one it marks destructive waits for its owner's tap; chrysty's AI judges the rest.
`--ask drop_box` makes a tool always wait for the tap, `--only go_to look` offers those alone, `--stop stop_robot` names
the tool Stop calls (Stop also cancels the call running), `--reading battery get_battery %` makes a tool a reading
(every 30 s), `--token-env ROVER_TOKEN` sends a token from that environment variable. A tool that answers with a picture
sends it as the device's photo. Restart the bridge to pick up tools the server added.

## Pretend mode: try it on a laptop

No robot needed. Pair a pretend Bolt with a code from the app:

```bash
python -m chrysty pretend --code K7Q-29F --name Bolt
```

Tap Go to kitchen in the app and the terminal prints `go: kitchen`, then `arrived: kitchen`. It sends made-up
battery and temperature readings every 5 seconds (`--every`), photos from a folder (`--photos ./pictures`), and you can
type `battery 42`, `event stuck where=hallway`, `photo`, `moving on`, `moving off` or `quit`. Pull the network cable
while it drives and it prints `stopped: line lost` within 2 seconds.

A pretend kitchen speaker, push to talk: `python -m chrysty pretend --code K7Q-29F --name "Kitchen speaker" --talk 16000
--answers ./answers`, then type `talk 1.5` (a tone, as if you held the button 1.5 seconds) or `talk question.wav` (a
16 kHz WAV of your own voice). It prints `talk: heard 1500 ms`, then `said: Milk and three eggs.`, and keeps the answer's
sound in `./answers` (`--no-speaker`: words only).

A pretend fridge or care hub, readings that talk: `--reading temperature=°C` says what a reading is
(`--reading weight=kg,health` for a health reading, kept only after an owner's yes in the app) and
`--health-event pills_taken` a health event; then type `temperature 9.2`, `weight 72.4` or `event pills_taken`.

## Tests

```bash
python -m unittest -v      # from this folder: a fake line on this computer, nothing leaves it
```

ESP32 boards that don't run Python have chrysty's Arduino library, `Chrysty`.

MIT licence (`LICENSE`). Questions: support@chrysty.dev.
