"""chrysty find: what a ROS 2 robot or simulator offers, drafted as chrysty.toml for you to tick.

    chrysty find                     in the robot's ROS 2 setup (a real robot, Nav2, Gazebo, Isaac Sim, Webots, TurtleSim)
    chrysty find --write             writes the draft to chrysty.toml (never over one already there without --force)

Read only: it lists the ROS 2 graph's topics and actions by their message types and who publishes or listens, and never
publishes, calls or changes anything on the robot. It picks, for each thing the bridge can use, the topic of the right
type (a drive topic someone listens to, odometry someone publishes, a camera, a battery, Nav2's navigate_to_pose, Nav2's
docking), shows every other candidate as a line to tick instead, and leaves the robot's places to you (`kitchen 2.5 1`).
"""

import argparse
import os
import time

from . import config as cfg

TWIST = ("geometry_msgs/msg/Twist", "geometry_msgs/msg/TwistStamped")
ODOM = ("nav_msgs/msg/Odometry",)
POSE = ("geometry_msgs/msg/PoseWithCovarianceStamped",)
BATTERY = ("sensor_msgs/msg/BatteryState",)
IMAGE = ("sensor_msgs/msg/CompressedImage", "sensor_msgs/msg/Image")
SCAN = ("sensor_msgs/msg/LaserScan",)
DETECTIONS = ("vision_msgs/msg/Detection2DArray", "vision_msgs/msg/Detection3DArray")
NAV2 = "nav2_msgs/action/NavigateToPose"
DOCK = "opennav_docking_msgs/action/DockRobot"


def graph(seconds=2.0):
    """The ROS 2 graph as {topic: (types, publishers, listeners)} and {action: types}, read for `seconds`."""
    import rclpy
    from rclpy.action import get_action_names_and_types

    own = not rclpy.ok()
    if own:
        rclpy.init()
    node = rclpy.create_node("chrysty_find")
    try:
        end = time.monotonic() + seconds
        while time.monotonic() < end:  # discovery takes a moment
            rclpy.spin_once(node, timeout_sec=0.1)
        topics = {}
        for name, types in node.get_topic_names_and_types():
            topics[name] = (tuple(types), node.count_publishers(name), node.count_subscribers(name))
        actions = {name: tuple(types) for name, types in get_action_names_and_types(node)}
        return topics, actions
    finally:
        node.destroy_node()
        if own:
            rclpy.shutdown()


def _rank(name, preferred):
    """The conventional names first (ROS's own conventions, not a guess at meaning), then shorter ones."""
    base = name.rsplit("/", 1)[-1]
    return (0 if name == preferred else 1 if base == preferred.rsplit("/", 1)[-1] else 2, len(name), name)


def draft(topics, actions):
    """(args, notes): the bridge's flags for the best candidates, and one note line per candidate, [x] or [ ]."""
    args, notes = [], []

    def pick(label, types, preferred, flag, need, use=True):
        found = [name for name, (kinds, pubs, subs) in topics.items()
                 if any(kind in types for kind in kinds) and (pubs if need == "pub" else subs if need == "sub" else True)]
        found.sort(key=lambda name: (0 if topics[name][0][0] == types[0] else 1,) + _rank(name, preferred))
        for index, name in enumerate(found):
            chosen = use and index == 0
            notes.append(f"[{'x' if chosen else ' '}] {name} ({topics[name][0][0]}): {label}"
                         + (f"   {flag} {name}" if flag else ""))
            if chosen and flag:
                args.extend([flag, name])
        return found

    if not pick("drives it", TWIST, "/cmd_vel", "--cmd-vel", "sub"):
        notes.append("[ ] no drive topic anyone listens to: moves are off (--cmd-vel \"\")")
        args.extend(["--cmd-vel", ""])
    if not pick("where it is (odometry)", ODOM, "/odom", "--odom", "pub"):
        args.extend(["--odom", ""])
    pick("its place on the map", POSE, "/amcl_pose", "--pose", "pub", use=False)
    if not pick("its battery", BATTERY, "/battery_state", "--battery", "pub"):
        args.extend(["--battery", ""])
    pick("a camera", IMAGE, "/camera/image_raw/compressed", "--camera", "pub")
    pick("a lidar (chrysty's bridge doesn't read it yet)", SCAN, "/scan", "", "pub", use=False)
    pick("its own detector's findings (add the labels to tell: --detections TOPIC cat person)", DETECTIONS,
         "/detections", "--detections", "pub", use=False)
    navs = sorted(name for name, kinds in actions.items() if NAV2 in kinds)
    for index, name in enumerate(navs):
        notes.append(f"[{'x' if index == 0 else ' '}] {name} ({NAV2}): Nav2 goes to places   --nav2 {name.lstrip('/')}")
    if navs:
        args.extend(["--nav2", navs[0].lstrip("/")])
        notes.append("[ ] your places: add `--place kitchen 2.5 1` to args for each (meters on Nav2's map)")
    docks = sorted(name for name, kinds in actions.items() if DOCK in kinds)
    for name in docks:  # its dock's id is the maker's: a line to tick, never taken by itself
        notes.append(f"[ ] {name} ({DOCK}): Nav2's docking   --dock {name.lstrip('/')} --dock-id <your dock's id>")
    return args, notes


def draft_args(say=print, seconds=2.0):
    """For `chrysty start`: the drafted flags, with the draft said line by line."""
    topics, actions = graph(seconds)
    args, notes = draft(topics, actions)
    say(f"  ROS 2 ({os.environ.get('ROS_DISTRO', '?')}): {len(topics)} topics, {len(actions)} actions")
    for note in notes:
        say("    " + note)
    return args


def main(argv=None):
    parser = argparse.ArgumentParser(prog="chrysty find", description="What a ROS 2 robot offers, as a draft to tick.")
    parser.add_argument("--seconds", type=float, default=2.0, help="how long to listen for the graph (default 2)")
    parser.add_argument("--name", default="Robot")
    parser.add_argument("--write", action="store_true", help=f"write the draft to {cfg.FILE}")
    parser.add_argument("--force", action="store_true", help=f"with --write: over a {cfg.FILE} already here")
    args = parser.parse_args(argv)
    try:
        topics, actions = graph(args.seconds)
    except ImportError as error:
        return (f"chrysty find: ROS 2 isn't set up in this terminal ({error}): source its setup file (or start its "
                "pixi or conda environment), then run this again")
    found, notes = draft(topics, actions)
    header = [f"chrysty find ({os.environ.get('ROS_DISTRO', 'ROS 2')}): what this robot offers. args uses the [x] lines;",
              "to use another, put its flag and topic in args instead. Read only: nothing was sent to the robot."]
    print("\n".join("# " + line for line in header + notes))
    settings = {"name": args.name, "bridge": "ros", "args": found}
    print(cfg.dump(settings))
    if args.write:
        if os.path.exists(cfg.FILE) and not args.force:
            return f"chrysty find: {cfg.FILE} is already here (--force to write over it)"
        path = cfg.write(settings, ".", header + notes)
        print(f"wrote {path}: tick it, then `chrysty check` and `chrysty start`")
    return 0
