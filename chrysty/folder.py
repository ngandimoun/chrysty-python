"""The folder bridge: every new photo in a folder goes to the device (2026-12-15, the device link's step 4).

    python -m chrysty folder E:/DCIM --name SkyCheck --code K7Q-29F

A drone's memory card after landing, a trail camera's card, a microscope's or a scanner's folder: each photo in the
folder (and the folders in it) that wasn't sent before goes to chrysty, oldest first, one a second (the line's limit),
with its file's name and the time it was taken (from the photo, else the file's time). A photo still being written
waits until it stops changing. What was sent is remembered next to the device's key (`<name>.sent`), so each photo goes
once, across restarts and cards. --skip-existing on the first run sends only photos added from then on.

With Pillow (pip install pillow), big photos are made smaller (1600 px) and turned upright; without it, photos over
512 KB are skipped (most cameras' are). Only the picture leaves this computer: never its hidden details (where it was
taken, the camera's serial number).

Readings: `waiting` (photos still to send), `sent` (since it started), `last` (the newest one's name). The event
`photos_in` when all the new photos are in, with how many, the first and the last: "tell me when the flight's photos
are in", or an app's steps that start then.
"""

import argparse
import json
import os
import sys
import threading
import time

from . import photos as ph
from .device import Device

ENDINGS = (".jpg", ".jpeg", ".png", ".webp")
FILE_MAX_BYTES = 64_000_000  # bigger isn't a photo a camera makes


class Folder:
    """The folder's photos not sent yet, oldest first; what was sent, remembered in a file."""

    def __init__(self, root, remember_file):
        self.root = os.path.abspath(root)
        self.file = remember_file
        self.sent = set()
        self.on_the_way = set()
        self.skipped = set()
        self.seen = {}
        self.first_run = not os.path.exists(remember_file)
        if not self.first_run:
            with open(remember_file, encoding="utf-8") as handle:
                for line in handle:
                    try:
                        self.sent.add(json.loads(line)["key"])
                    except (ValueError, KeyError, TypeError):
                        continue

    @staticmethod
    def key(rel, stat):
        return f"{rel}|{stat.st_size}|{int(stat.st_mtime)}"

    def look(self):
        """[(path, its name in the folder, key, file time)] ready to send, oldest first; None when the folder isn't there.
        A photo is ready once it didn't change between two looks."""
        if not os.path.isdir(self.root):
            return None
        ready, here = [], set()
        for folder, folders, files in os.walk(self.root):
            folders[:] = sorted(name for name in folders if not name.startswith("."))
            for name in files:
                if name.startswith(".") or not name.lower().endswith(ENDINGS):
                    continue
                path = os.path.join(folder, name)
                try:
                    stat = os.stat(path)
                except OSError:
                    continue
                rel = os.path.relpath(path, self.root).replace(os.sep, "/")
                key = self.key(rel, stat)
                if key in self.sent or key in self.on_the_way or key in self.skipped:
                    continue
                here.add(rel)
                now = (stat.st_size, stat.st_mtime_ns)
                before, self.seen[rel] = self.seen.get(rel), now
                if before == now and stat.st_size > 0:
                    ready.append((stat.st_mtime, rel, path, key))
        for rel in list(self.seen):
            if rel not in here:
                del self.seen[rel]
        ready.sort()
        return [(path, rel, key, mtime) for mtime, rel, path, key in ready]

    def remember(self, key):
        self.on_the_way.discard(key)
        self.sent.add(key)
        os.makedirs(os.path.dirname(os.path.abspath(self.file)), exist_ok=True)
        with open(self.file, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"key": key, "at": int(time.time() * 1000)}) + "\n")

    def skip_all(self):
        """--skip-existing: every photo there now counts as sent."""
        count = 0
        for folder, folders, files in os.walk(self.root):
            folders[:] = [name for name in folders if not name.startswith(".")]
            for name in files:
                if name.startswith(".") or not name.lower().endswith(ENDINGS):
                    continue
                try:
                    stat = os.stat(os.path.join(folder, name))
                except OSError:
                    continue
                self.remember(self.key(os.path.relpath(os.path.join(folder, name), self.root).replace(os.sep, "/"), stat))
                count += 1
        if not count:  # the file says "first run done" all the same
            os.makedirs(os.path.dirname(os.path.abspath(self.file)), exist_ok=True)
            open(self.file, "a", encoding="utf-8").close()
        return count


def _has_pillow():
    try:
        import PIL  # noqa: F401
        return True
    except ImportError:
        return False


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m chrysty folder", description="Every new photo in a folder goes to chrysty.")
    parser.add_argument("folder", help="the folder to send from (a memory card's DCIM, a synced folder…)")
    parser.add_argument("--code", help="the code from the app (Settings → Devices → Add a device); needed on the first run only")
    parser.add_argument("--name", default="Photos")
    parser.add_argument("--about", default="New photos from a folder")
    parser.add_argument("--line", help="the line's address (default: chrysty's)")
    parser.add_argument("--key-file", help="where the device's key is kept (default: ~/.chrysty/<name>.key)")
    parser.add_argument("--every", type=float, default=2.0, help="seconds between looks at the folder")
    parser.add_argument("--skip-existing", action="store_true", help="on the first run, send only photos added later")
    parser.add_argument("--machine", action="store_true", help="lines start with @<milliseconds since 1970> (for tests)")
    args = parser.parse_args(argv)
    log = (lambda text: print(f"@{int(time.time() * 1000)} {text}", flush=True)) if args.machine else None
    device = Device(code=args.code, name=args.name, line=args.line, key_file=args.key_file, about=args.about, log=log)
    say = device._log
    folder = Folder(args.folder, os.path.splitext(device.key_file)[0] + ".sent")
    if args.skip_existing and folder.first_run and os.path.isdir(folder.root):
        say(f"skipping the {folder.skip_all()} photos already there: new ones from now on")
    if not _has_pillow():
        say("Pillow isn't installed: photos over 512 KB can't be sent (most cameras' are). Install it: pip install pillow")
    device.declare_event("photos_in", about="All the new photos are in chrysty: how many, the first and the last")
    device.start()
    say(f"folder {folder.root}: looking every {max(0.5, args.every):g} s")
    batch = {"count": 0, "first": None, "last": None}
    total = {"sent": 0}
    lock = threading.Lock()  # the library's thread hears each photo; this one tells when all are in
    told_missing = []
    told_unreadable = set()  # a file another program holds is tried again at each look, and said once

    def sent(key, rel):
        def heard(ok, why):
            if not ok:
                folder.on_the_way.discard(key)
                folder.skipped.add(key)
                say(f"not sent ({why}): {rel}")
                return
            with lock:
                folder.remember(key)
                total["sent"] += 1
                batch["count"] += 1
                batch["first"] = batch["first"] or rel
                batch["last"] = rel
                count = total["sent"]
            device.readings(sent=count, last=rel[-120:], waiting=device.photos_waiting())
        return heard

    try:
        while not device._closed.is_set():
            ready = folder.look()
            if ready is None:
                if not told_missing:
                    told_missing.append(True)
                    say("the folder isn't there (a card taken out?): waiting for it")
            else:
                told_missing.clear()
                device.reading("waiting", len(ready) + device.photos_waiting())
                if len(ready) > 1000:
                    say(f"{len(ready)} photos to send: about {len(ready) * 1.2 / 60:.0f} minutes")
                for index, (path, rel, key, mtime) in enumerate(ready):
                    if device._closed.is_set():
                        break
                    try:
                        if os.path.getsize(path) > FILE_MAX_BYTES:
                            folder.skipped.add(key)
                            say(f"skipped (over 64 MB): {rel}")
                            continue
                        with open(path, "rb") as handle:
                            data = handle.read()
                    except OSError as error:
                        if key not in told_unreadable:
                            told_unreadable.add(key)
                            say(f"can't read {rel} ({error}): trying again")
                        continue
                    taken = ph.taken_ms(data)
                    folder.on_the_way.add(key)
                    if not device.queue_photo(data, name=rel, taken=(taken / 1000 if taken else mtime), on_sent=sent(key, rel)):
                        folder.on_the_way.discard(key)
                        if device._closed.is_set():
                            break
                        folder.skipped.add(key)
                        say(f"skipped (not a JPEG, PNG or WebP, or too big without Pillow): {rel}")
                        continue
                    device.reading("waiting", len(ready) - index - 1 + device.photos_waiting())
            with lock:
                done = dict(batch) if batch["count"] and not device.photos_waiting() and not folder.on_the_way else None
                if done:
                    batch.update(count=0, first=None, last=None)
            if done:
                device.event("photos_in", count=done["count"], first=done["first"][-120:], last=done["last"][-120:])
                say(f"photos in: {done['count']} ({done['first']} … {done['last']})")
                device.reading("waiting", 0)
            if device._closed.wait(max(0.5, args.every)):
                break
    except KeyboardInterrupt:
        device.close()
    if device.failure:
        say(f"stopped for good: {device.failure}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
