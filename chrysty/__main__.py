"""chrysty <what>: connect a robot, camera, sensor or smart home to chrysty (also: python -m chrysty <what>)

Start here:
    chrysty start                  asks what you have, writes chrysty.toml, starts it (the code from the app, once)
    chrysty check                  before you ship: the device against a line on this computer
    chrysty recipe                 writes CHRYSTY.md: what a coding agent reads to connect this device for you
    chrysty find                   a ROS 2 robot or simulator: what it offers, drafted for you to tick (read only)
    chrysty sim                    no hardware: a home with a robot, a feeder, lights and a fridge, on this computer
    chrysty doctor                 what is wrong here, and what went wrong lately (read only)

Bridges (each with --help):
    chrysty pretend --code K7Q-29F                                          a pretend robot on this computer
    chrysty camera http://192.168.1.20/snapshot.jpg --name "Front door"     a network camera
    chrysty folder E:/DCIM --name SkyCheck                                  every new photo in a folder
    chrysty ble --scale --cuff --name Health                                Bluetooth health devices, sensors
    chrysty mqtt mqtt://192.168.1.10 --zigbee2mqtt                          a smart home's devices (MQTT)
    chrysty ha http://homeassistant.local:8123 --token-env HA_TOKEN         Home Assistant's lights, locks, sensors
    chrysty usb --port COM5                                                 a board plugged in by USB
    chrysty ros --name Rover --nav2 --place kitchen 2.5 1                   a ROS 2 robot (in its ROS 2 setup)
    chrysty microduck                                                       Pollen Robotics' Microduck (on the duck)
    chrysty mcp --url http://rover.local:8000/mcp --name Rover              a robot's own MCP server
    chrysty live --wav question.wav --record answer.wav --photo view.ppm    a pretend robot that talks live
    chrysty unit --factory ABCDE-FGHJK-LMNPQ-RSTUV --name Bolt              a unit people buy: its key, its claim code

A bridge's first run needs the code from the app (--code, or CHRYSTY_CODE); the key is kept in ~/.chrysty.
"""

import importlib
import sys

MODES = ("start", "check", "recipe", "find", "sim", "doctor",
         "pretend", "camera", "folder", "ble", "mqtt", "ha", "usb", "ros", "microduck", "mcp", "live", "unit")


def main(argv=None):
    # A terminal or a log file that can't show "•••" or "→" (Windows' cp1252) gets a "?" there, never a crash.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv and argv[0] in ("-V", "--version"):
        from .device import __version__
        print(f"chrysty {__version__}")
        return 0
    if not argv or argv[0] not in MODES:
        print(__doc__.strip())
        return 0 if argv and argv[0] in ("-h", "--help", "help") else 2
    return importlib.import_module(f".{argv[0]}", __package__ or "chrysty").main(argv[1:])


if __name__ == "__main__":
    sys.exit(main())
