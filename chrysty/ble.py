"""Bluetooth health devices, kitchen and home sensors, with no code (2026-12-15, the device link's step 4).

    python -m chrysty ble --list                                            what this computer hears (15 seconds)
    python -m chrysty ble --scale --cuff --name Health --code K7Q-29F        the first scale and cuff it hears
    python -m chrysty ble --sensor A4:C1:38:0B:5E:1D=fridge --sensor A4:C1:38:77:20:9F=freezer --name Kitchen --code …

Two kinds of Bluetooth devices speak a language anyone may read, so they join with no code:

- Health devices that follow Bluetooth's own health standards (its Heart Rate, Blood Pressure, Weight Scale, Body
  Composition, Health Thermometer and Pulse Oximeter services): heart rate straps, and many blood pressure cuffs,
  scales, thermometers and pulse oximeters. --heart, --cuff, --scale, --thermometer, --oximeter, each with the device's
  address from --list, or none (the first one heard). Their readings are health readings: the line keeps none of them
  until an owner of the device says yes in the app (Devices → the device → Health readings). A cuff or a scale that
  also sends its older measurements sends only its newest. --user N keeps only that person's measurements on a scale or
  cuff that knows several people; --units us gives pounds and °F; --pair pairs first (some cuffs need it).
- Sensors that send BTHome (bthome.io): Shelly's Bluetooth buttons, door, motion and leak sensors, Xiaomi thermometers
  with the pvvx or ATC firmware (a cheap fridge thermometer), and any ESP32 or nRF52 sensor someone makes:
  temperature, humidity, a door, motion, a leak, CO2, power, a kitchen scale's weight… read as the sensor announces
  them, without connecting. --sensor ADDRESS=name for each (fridge → fridge_temperature, fridge_door_open); a button's
  press is an event (fridge_button: "tell me when someone presses the button"). Encrypted BTHome can't be read yet.

Needs bleak: pip install bleak (Windows 10 and later, macOS, Linux with BlueZ). The computer stays within Bluetooth's
reach of the devices: a Raspberry Pi in the kitchen serves the kitchen. Without a device at hand, --pretend plays a
fridge thermometer, a door sensor, a button, a scale and a cuff.
"""

import argparse
import asyncio
import datetime
import sys
import threading
import time

from . import protocol as p
from .device import Device

BASE_UUID = "-0000-1000-8000-00805f9b34fb"
BTHOME = 0xFCD2
SENSOR_NAME_CHARS = 20  # a sensor's own name; with its longest reading (_carbon_monoxide_2) it stays within 40
SPOT_SETTLE = 2.0  # seconds a cuff or scale has to send its stored measurements before the newest is sent
FOLLOW_AGAIN = 5.0  # seconds before a health device that went away is followed again
LEARN_SECONDS = 20.0  # how long the bridge listens for the named sensors before it joins the line


class RadioError(Exception):
    """Bluetooth can't do what was asked: no adapter, bleak missing, a device that won't connect or pair."""


def short_uuid(uuid):
    """0x2A37 for '00002a37-0000-1000-8000-00805f9b34fb' (Bluetooth's base UUID) or '2a37'; None for any other."""
    text = str(uuid).strip().lower()
    try:
        if len(text) == 36 and text.endswith(BASE_UUID) and text.startswith("0000"):
            return int(text[4:8], 16)
        if len(text) in (4, 6) and text.replace("0x", "", 1).isalnum():
            return int(text, 16)
    except ValueError:
        return None
    return None


def long_uuid(short):
    return f"0000{short:04x}{BASE_UUID}"


# ── BTHome (bthome.io/format, version 2) ────────────────────────────────────────────────────────────────────────────

# object id: (reading, bytes, signed, factor, unit, what it is). Little-endian; ids come in ascending order.
_SENSORS = {
    0x00: ("packet", 1, False, 1, "", ""),
    0x01: ("battery", 1, False, 1, "%", "Battery"),
    0x02: ("temperature", 2, True, 0.01, "°C", "Temperature"),
    0x03: ("humidity", 2, False, 0.01, "%", "Humidity"),
    0x04: ("pressure", 3, False, 0.01, "hPa", "Air pressure"),
    0x05: ("illuminance", 3, False, 0.01, "lx", "Light"),
    0x06: ("weight", 2, False, 0.01, "kg", "Weight"),
    0x07: ("weight", 2, False, 0.01, "lb", "Weight"),
    0x08: ("dewpoint", 2, True, 0.01, "°C", "Dew point"),
    0x09: ("count", 1, False, 1, "", "Count"),
    0x0A: ("energy", 3, False, 0.001, "kWh", "Energy used"),
    0x0B: ("power", 3, False, 0.01, "W", "Power"),
    0x0C: ("voltage", 2, False, 0.001, "V", "Voltage"),
    0x0D: ("pm25", 2, False, 1, "µg/m³", "Fine dust (PM2.5)"),
    0x0E: ("pm10", 2, False, 1, "µg/m³", "Dust (PM10)"),
    0x12: ("co2", 2, False, 1, "ppm", "CO2"),
    0x13: ("tvoc", 2, False, 1, "µg/m³", "Volatile organic compounds"),
    0x14: ("moisture", 2, False, 0.01, "%", "Moisture"),
    0x2E: ("humidity", 1, False, 1, "%", "Humidity"),
    0x2F: ("moisture", 1, False, 1, "%", "Moisture"),
    0x3D: ("count", 2, False, 1, "", "Count"),
    0x3E: ("count", 4, False, 1, "", "Count"),
    0x3F: ("rotation", 2, True, 0.1, "°", "Rotation"),
    0x40: ("distance", 2, False, 1, "mm", "Distance"),
    0x41: ("distance", 2, False, 0.1, "m", "Distance"),
    0x42: ("duration", 3, False, 0.001, "s", "Duration"),
    0x43: ("current", 2, False, 0.001, "A", "Current"),
    0x44: ("speed", 2, False, 0.01, "m/s", "Speed"),
    0x45: ("temperature", 2, True, 0.1, "°C", "Temperature"),
    0x46: ("uv_index", 1, False, 0.1, "", "UV index"),
    0x47: ("volume", 2, False, 0.1, "L", "Volume"),
    0x48: ("volume", 2, False, 1, "mL", "Volume"),
    0x49: ("flow", 2, False, 0.001, "m³/h", "Flow"),
    0x4A: ("voltage", 2, False, 0.1, "V", "Voltage"),
    0x4B: ("gas", 3, False, 0.001, "m³", "Gas used"),
    0x4C: ("gas", 4, False, 0.001, "m³", "Gas used"),
    0x4D: ("energy", 4, False, 0.001, "kWh", "Energy used"),
    0x4E: ("volume", 4, False, 0.001, "L", "Volume"),
    0x4F: ("water", 4, False, 0.001, "L", "Water used"),
    0x50: ("timestamp", 4, False, 1, "", ""),
    0x51: ("acceleration", 2, False, 0.001, "m/s²", "Acceleration"),
    0x52: ("gyroscope", 2, False, 0.001, "°/s", "Turning speed"),
    0x55: ("volume_stored", 4, False, 0.001, "L", "Volume stored"),
    0x56: ("conductivity", 2, False, 1, "µS/cm", "Conductivity"),
    0x57: ("temperature", 1, True, 1, "°C", "Temperature"),
    0x58: ("temperature", 1, True, 0.35, "°C", "Temperature"),
    0x59: ("count", 1, True, 1, "", "Count"),
    0x5A: ("count", 2, True, 1, "", "Count"),
    0x5B: ("count", 4, True, 1, "", "Count"),
    0x5C: ("power", 4, True, 0.01, "W", "Power"),
    0x5D: ("current", 2, True, 0.001, "A", "Current"),
    0x5E: ("direction", 2, False, 0.01, "°", "Direction"),
    0x5F: ("precipitation", 2, False, 0.1, "mm", "Rain"),
    0x60: ("channel", 1, False, 1, "", "Channel"),
    0x61: ("rpm", 2, False, 1, "rpm", "Turns a minute"),
    0x62: ("speed", 4, True, 0.000001, "m/s", "Speed"),
    0x63: ("acceleration", 4, True, 0.000001, "m/s²", "Acceleration"),
    0x64: ("light_level", 1, False, 1, "", "Light: 0 dark, 1 twilight, 2 bright"),
    0x65: ("settings", 1, False, 1, "", ""),
    0x66: ("frequency", 2, False, 0.01, "Hz", "Frequency"),
    0x67: ("progress", 1, False, 1, "%", "Progress"),
    0xF0: ("device_type", 2, False, 1, "", ""),
    0xF1: ("firmware", 4, False, 1, "", ""),
    0xF2: ("firmware", 3, False, 1, "", ""),
}
# Kept for the bridge's own use, never sent as readings.
_NOT_READINGS = {"packet", "timestamp", "settings", "device_type", "firmware"}

# Binary sensors (one byte, 1 = true): the reading's name says what true means.
_BINARY = {
    0x0F: ("on", "On (true) or off"),
    0x10: ("power_on", "Power on (true) or off"),
    0x11: ("open", "Open (true) or closed"),
    0x15: ("battery_low", "Its battery is low (true)"),
    0x16: ("charging", "Charging (true)"),
    0x17: ("carbon_monoxide", "Carbon monoxide detected (true)"),
    0x18: ("cold", "Cold (true)"),
    0x19: ("connected", "Connected (true)"),
    0x1A: ("door_open", "The door is open (true) or closed"),
    0x1B: ("garage_open", "The garage door is open (true) or closed"),
    0x1C: ("gas", "Gas detected (true)"),
    0x1D: ("hot", "Hot (true)"),
    0x1E: ("light", "Light detected (true)"),
    0x1F: ("unlocked", "Unlocked (true) or locked"),
    0x20: ("wet", "Wet: a leak (true)"),
    0x21: ("motion", "Motion detected (true)"),
    0x22: ("moving", "Moving (true)"),
    0x23: ("occupied", "Someone is there (true)"),
    0x24: ("plugged_in", "Plugged in (true)"),
    0x25: ("present", "Someone is home (true)"),
    0x26: ("problem", "A problem (true)"),
    0x27: ("running", "Running (true)"),
    0x28: ("unsafe", "Unsafe (true)"),
    0x29: ("smoke", "Smoke detected (true)"),
    0x2A: ("sound", "Sound detected (true)"),
    0x2B: ("tamper", "Tampered with (true)"),
    0x2C: ("vibration", "Vibration detected (true)"),
    0x2D: ("window_open", "The window is open (true) or closed"),
}

PRESSES = {
    0x01: "press", 0x02: "double_press", 0x03: "triple_press", 0x04: "long_press", 0x05: "long_double_press",
    0x06: "long_triple_press", 0x80: "hold_press", 0x81: "hold_release",
}
TURNS = {0x01: "left", 0x02: "right"}
COMMAND_OPS = {0x00: "off", 0x01: "on", 0x02: "toggle", 0x03: "step_up", 0x04: "step_down"}
# What each event the bridge sends means, for the device's agent ("tell me when …").
EVENT_ABOUT = {
    "button": "A button was pressed (press, double_press, long_press…)",
    "dimmer": "A dimmer was turned (left or right, and how many steps)",
    "command": "A remote sent a command (on, off, toggle, step_up, step_down)",
}


def _scaled(raw, factor):
    if factor == 1:
        return raw
    places = len(repr(factor).split(".")[1]) if "." in repr(factor) else 0
    if "e-" in repr(factor):
        places = int(repr(factor).split("e-")[1])
    return round(raw * factor, places)


def bthome(data):
    """One BTHome v2 advertisement (the service data after its UUID) as a dict: `encrypted`, `trigger` (a device that
    speaks only when something happens: a button), `packet` (its number: the same advertisement is heard several times),
    `values` [(reading, value, unit, about)], `events` [(event, details)], `kinds` (the events it can send: button,
    dimmer, command, even when nothing was pressed), `firmware`, and `stopped` (an object id this
    parser doesn't know, or a cut-short advertisement: what came before it is kept, as the format asks). Raises
    ValueError for anything that isn't BTHome version 2."""
    data = bytes(data)
    if not data:
        raise ValueError("empty")
    info = data[0]
    version = (info >> 5) & 0x07
    if version != 2:
        raise ValueError(f"BTHome version {version}")
    out = {"encrypted": bool(info & 0x01), "trigger": bool(info & 0x04), "packet": None, "values": [], "events": [],
           "kinds": set(), "firmware": None, "stopped": None}
    if out["encrypted"]:
        return out
    i = 1
    buttons = dimmers = 0

    def has(count):
        return i + count <= len(data)

    while i < len(data):
        oid = data[i]
        i += 1
        if oid in _BINARY:
            if not has(1):
                out["stopped"] = "cut short"
                break
            name, about = _BINARY[oid]
            out["values"].append((name, data[i] != 0, "", about))
            i += 1
        elif oid == 0x3A:
            if not has(1):
                out["stopped"] = "cut short"
                break
            buttons += 1
            out["kinds"].add("button")
            if data[i]:
                out["events"].append(("button", {"press": PRESSES.get(data[i], f"0x{data[i]:02x}"), "button": buttons}))
            i += 1
        elif oid == 0x3C:
            if not has(2):
                out["stopped"] = "cut short"
                break
            dimmers += 1
            out["kinds"].add("dimmer")
            if data[i]:
                out["events"].append(("dimmer", {"turn": TURNS.get(data[i], f"0x{data[i]:02x}"), "steps": data[i + 1], "dimmer": dimmers}))
            i += 2
        elif oid == 0x3B:
            if not has(2):
                out["stopped"] = "cut short"
                break
            count = data[i] & 0x1F
            if not has(2 + count):
                out["stopped"] = "cut short"
                break
            op = data[i + 1]
            out["kinds"].add("command")
            details = {"command": COMMAND_OPS.get(op, f"0x{op:02x}")}
            if count:
                details["args"] = list(data[i + 2:i + 2 + count])
            out["events"].append(("command", details))
            i += 2 + count
        elif oid in (0x53, 0x54):
            if not has(1) or not has(1 + data[i]):
                out["stopped"] = "cut short"
                break
            payload = data[i + 1:i + 1 + data[i]]
            i += 1 + data[i]
            if oid == 0x53:
                out["values"].append(("text", payload.decode("utf-8", "replace")[:p.READING_STRING], "", "Text"))
        elif oid in _SENSORS:
            name, size, signed, factor, unit, about = _SENSORS[oid]
            if not has(size):
                out["stopped"] = "cut short"
                break
            chunk = data[i:i + size]
            i += size
            raw = int.from_bytes(chunk, "little", signed=signed)
            if name == "packet":
                out["packet"] = raw
            elif name == "firmware":
                out["firmware"] = ".".join(str(b) for b in reversed(chunk))
            elif name not in _NOT_READINGS:
                out["values"].append((name, _scaled(raw, factor), unit, about))
        else:
            out["stopped"] = f"object 0x{oid:02x}"
            break
    return out


# ── Bluetooth's health standards (GATT) ─────────────────────────────────────────────────────────────────────────────

def sfloat(raw):
    """IEEE 11073 16-bit SFLOAT (4-bit exponent, 12-bit mantissa) → a number, None for NaN, NRes, ±INF."""
    if raw in (0x07FF, 0x0800, 0x07FE, 0x0802, 0x0801):
        return None
    exponent = raw >> 12
    mantissa = raw & 0x0FFF
    if exponent >= 8:
        exponent -= 16
    if mantissa >= 0x0800:
        mantissa -= 0x1000
    return round(mantissa * 10 ** exponent, max(0, -exponent))


def float32(raw):
    """IEEE 11073 32-bit FLOAT (8-bit exponent, 24-bit mantissa) → a number, None for NaN, NRes, ±INF."""
    if raw in (0x007FFFFF, 0x00800000, 0x007FFFFE, 0x00800002, 0x00800001):
        return None
    exponent = raw >> 24
    mantissa = raw & 0x00FFFFFF
    if exponent >= 128:
        exponent -= 256
    if mantissa >= 0x00800000:
        mantissa -= 0x01000000
    return round(mantissa * 10 ** exponent, max(0, -exponent))


class _Bytes:
    """Reads a characteristic's value left to right; a value cut short raises ValueError."""

    def __init__(self, data):
        self.data = bytes(data)
        self.i = 0

    def take(self, count):
        if self.i + count > len(self.data):
            raise ValueError("cut short")
        chunk = self.data[self.i:self.i + count]
        self.i += count
        return chunk

    def u8(self):
        return self.take(1)[0]

    def u16(self):
        return int.from_bytes(self.take(2), "little")

    def s16f(self):
        return sfloat(self.u16())

    def f32(self):
        return float32(int.from_bytes(self.take(4), "little"))

    def when(self):
        """A Date Time (year, month, day, hours, minutes, seconds): the device's own clock, without a time zone."""
        year = self.u16()
        month, day, hour, minute, second = self.take(5)
        try:
            return datetime.datetime(year, month, day, hour, minute, second) if year and month and day else None
        except ValueError:
            return None


def heart_rate(data):
    """Heart Rate Measurement (0x2A37): {} while the strap doesn't touch the skin."""
    b = _Bytes(data)
    flags = b.u8()
    bpm = b.u16() if flags & 0x01 else b.u8()
    if flags & 0x04 and not flags & 0x02:
        return {}
    return {"heart_rate": bpm} if bpm else {}


def blood_pressure(data):
    """Blood Pressure Measurement (0x2A35): systolic, diastolic (and the mean pressure) in mmHg or kPa, the pulse."""
    b = _Bytes(data)
    flags = b.u8()
    out = {"unit": "kPa" if flags & 0x01 else "mmHg"}
    out["systolic"], out["diastolic"], out["mean_pressure"] = b.s16f(), b.s16f(), b.s16f()
    out["when"] = b.when() if flags & 0x02 else None
    if flags & 0x04:
        out["pulse"] = b.s16f()
    out["user"] = b.u8() if flags & 0x08 else None
    return out


def weight(data):
    """Weight Measurement (0x2A9D): kg (0.005) or lb (0.01); {} for an unsuccessful weighing."""
    b = _Bytes(data)
    flags = b.u8()
    imperial = bool(flags & 0x01)
    raw = b.u16()
    if raw == 0xFFFF:
        return {}
    out = {"unit": "lb" if imperial else "kg", "weight": round(raw * (0.01 if imperial else 0.005), 3)}
    out["when"] = b.when() if flags & 0x02 else None
    out["user"] = b.u8() if flags & 0x04 else None
    if flags & 0x08:
        out["bmi"] = round(b.u16() * 0.1, 1)
        b.u16()  # height
    return out


def body_composition(data):
    """Body Composition Measurement (0x2A9C): body fat %, and what the scale adds (muscle, water, weight)."""
    b = _Bytes(data)
    flags = b.u16()
    imperial = bool(flags & 0x0001)
    mass = 0.01 if imperial else 0.005
    fat = b.u16()
    if fat == 0xFFFF:
        return {}
    out = {"unit": "lb" if imperial else "kg", "body_fat": round(fat * 0.1, 1)}
    out["when"] = b.when() if flags & 0x0002 else None
    out["user"] = b.u8() if flags & 0x0004 else None
    if flags & 0x0008:
        b.u16()  # basal metabolism, kJ
    if flags & 0x0010:
        b.u16()  # muscle percentage
    if flags & 0x0020:
        out["muscle_mass"] = round(b.u16() * mass, 3)
    if flags & 0x0040:
        b.u16()  # fat free mass
    if flags & 0x0080:
        b.u16()  # soft lean mass
    if flags & 0x0100:
        out["body_water"] = round(b.u16() * mass, 3)
    if flags & 0x0200:
        b.u16()  # impedance
    if flags & 0x0400:
        out["weight"] = round(b.u16() * mass, 3)
    return out


def body_temperature(data):
    """Temperature Measurement (0x2A1C) of a health thermometer, in °C or °F."""
    b = _Bytes(data)
    flags = b.u8()
    out = {"unit": "°F" if flags & 0x01 else "°C", "body_temperature": b.f32()}
    out["when"] = b.when() if flags & 0x02 else None
    return out


def oximeter_spot(data):
    """PLX Spot-check Measurement (0x2A5E): SpO2 (%) and pulse."""
    b = _Bytes(data)
    flags = b.u8()
    out = {"spo2": b.s16f(), "pulse": b.s16f()}
    out["when"] = b.when() if flags & 0x01 else None
    return out


def oximeter_continuous(data):
    """PLX Continuous Measurement (0x2A5F): SpO2 (%) and pulse, as they go."""
    b = _Bytes(data)
    b.u8()
    return {"spo2": b.s16f(), "pulse": b.s16f()}


def battery_level(data):
    """Battery Level (0x2A19), %."""
    return {"battery": _Bytes(data).u8()}


# kind: its service, its measurements (characteristic → (parse, spot: sent once settled)), what it may send (reading,
# its unit, what it is, its kind of quantity for --units), what it is called on --list.
HEALTH = {
    "heart": {
        "services": (0x180D,), "label": "heart rate strap",
        "chars": {0x2A37: (heart_rate, False)},
        "readings": (("heart_rate", "bpm", "Heart rate", None),),
    },
    "cuff": {
        "services": (0x1810,), "label": "blood pressure cuff",
        "chars": {0x2A35: (blood_pressure, True)},
        "readings": (("systolic", "mmHg", "Blood pressure: the top number", "pressure"),
                     ("diastolic", "mmHg", "Blood pressure: the bottom number", "pressure"),
                     ("pulse", "bpm", "Pulse", None)),
    },
    "scale": {
        "services": (0x181D, 0x181B), "label": "scale",
        "chars": {0x2A9D: (weight, True), 0x2A9C: (body_composition, True)},
        "readings": (("weight", "kg", "Body weight", "mass"), ("bmi", "", "Body mass index", None),
                     ("body_fat", "%", "Body fat", None), ("muscle_mass", "kg", "Muscle mass", "mass"),
                     ("body_water", "kg", "Body water", "mass")),
    },
    "thermometer": {
        "services": (0x1809,), "label": "thermometer",
        "chars": {0x2A1C: (body_temperature, True)},
        "readings": (("body_temperature", "°C", "Body temperature", "temperature"),),
    },
    "oximeter": {
        "services": (0x1822,), "label": "pulse oximeter",
        "chars": {0x2A5E: (oximeter_spot, True), 0x2A5F: (oximeter_continuous, False)},
        "readings": (("spo2", "%", "Blood oxygen (SpO2)", None), ("pulse", "bpm", "Pulse", None)),
    },
}
BATTERY = 0x2A19
UNITS = {"metric": {"mass": "kg", "temperature": "°C", "pressure": "mmHg"},
         "us": {"mass": "lb", "temperature": "°F", "pressure": "mmHg"}}
_QUANTITY = {"kg": "mass", "lb": "mass", "°C": "temperature", "°F": "temperature", "mmHg": "pressure", "kPa": "pressure"}


def convert(value, unit, wanted):
    """A measurement in the unit asked for (--units): kg/lb, °C/°F, kPa → mmHg."""
    if value is None or unit == wanted:
        return value
    if (unit, wanted) == ("lb", "kg"):
        return round(value * 0.45359237, 2)
    if (unit, wanted) == ("kg", "lb"):
        return round(value / 0.45359237, 1)
    if (unit, wanted) == ("°F", "°C"):
        return round((value - 32) * 5 / 9, 1)
    if (unit, wanted) == ("°C", "°F"):
        return round(value * 9 / 5 + 32, 1)
    if (unit, wanted) == ("kPa", "mmHg"):
        return round(value * 7.500617)
    return value


# ── What the bridge hears ───────────────────────────────────────────────────────────────────────────────────────────

class Heard:
    """One advertisement: who (`address`, `name`), how loud (`rssi`), its service data and services by 16-bit UUID, and
    the radio's own handle on the device (bleak's BLEDevice), to connect to it."""

    def __init__(self, address, name="", rssi=None, service_data=None, services=(), handle=None):
        self.address = str(address)
        self.name = name or ""
        self.rssi = rssi
        self.service_data = dict(service_data or {})
        self.services = tuple(services)
        self.handle = handle


class BleakRadio:
    """Bluetooth through bleak (pip install bleak)."""

    def __init__(self, pair=False):
        try:
            import bleak  # noqa: F401
        except ImportError:
            raise RadioError("Bluetooth needs the bleak package: pip install bleak") from None
        self.pair = pair

    async def hear(self, on_heard, stop):
        from bleak import BleakScanner

        def heard(device, adv):
            data = {}
            for uuid, value in (adv.service_data or {}).items():
                short = short_uuid(uuid)
                if short is not None:
                    data[short] = bytes(value)
            services = tuple(s for s in (short_uuid(u) for u in (adv.service_uuids or ())) if s is not None)
            on_heard(Heard(device.address, adv.local_name or device.name or "", adv.rssi, data, services, device))

        try:
            async with BleakScanner(detection_callback=heard):
                await stop.wait()
        except Exception as error:  # bleak's errors differ by system: no adapter, Bluetooth off, no permission
            raise RadioError(f"Bluetooth: {error}") from None

    async def follow(self, target, wanted, on_value, stop):
        from bleak import BleakClient

        gone = asyncio.Event()
        try:
            async with BleakClient(target, disconnected_callback=lambda _client: gone.set(), timeout=20.0) as client:
                if self.pair:
                    try:
                        await client.pair()
                    except NotImplementedError:
                        pass
                present = {}
                for service in client.services:
                    for char in service.characteristics:
                        short = short_uuid(char.uuid)
                        if short is not None:
                            present[short] = char
                followed = 0
                for short in wanted:
                    char = present.get(short)
                    if char is None:
                        continue
                    if short == BATTERY and "read" in char.properties:
                        on_value(short, bytes(await client.read_gatt_char(char)))
                    if "notify" in char.properties or "indicate" in char.properties:
                        await client.start_notify(char, lambda _char, data, short=short: on_value(short, bytes(data)))
                        followed += 1
                if not followed:
                    raise RadioError("it has none of the measurements chrysty reads")
                stop_waiting = asyncio.ensure_future(stop.wait())
                gone_waiting = asyncio.ensure_future(gone.wait())
                await asyncio.wait({stop_waiting, gone_waiting}, return_when=asyncio.FIRST_COMPLETED)
                for task in (stop_waiting, gone_waiting):
                    task.cancel()
        except RadioError:
            raise
        except Exception as error:
            raise RadioError(str(error) or type(error).__name__) from None


# ── The bridge ──────────────────────────────────────────────────────────────────────────────────────────────────────

class Bridge:
    """Turns what Bluetooth devices say into one chrysty device's readings and events.

    sensors: {address: name} of BTHome sensors ("" = no name: one sensor, plain reading names).
    health: {kind: address or None} (None: the first one heard).
    """

    def __init__(self, device, radio, sensors=None, health=None, units="metric", user=None, say=None):
        self.device = device
        self.radio = radio
        self.sensors = {address.upper(): name for address, name in (sensors or {}).items()}
        self.health = dict(health or {})
        for kind in self.health:
            if kind not in HEALTH:
                raise ValueError(f"no health kind {kind!r}")
            if self.health[kind]:
                self.health[kind] = self.health[kind].upper()
        self.units = UNITS[units]
        self.user = user
        self.say = say or device._log
        self.learned = {}  # address → set of reading names it sent (BTHome)
        self._packets = {}  # address → last packet number
        self._recent = {}  # (address, event, details) → when it was last sent (sensors without packet numbers)
        self._told = set()
        self._following = set()
        self._left_at = {}
        self._spots = {}  # (kind, characteristic) → [(arrival order, parsed)]: a scale's weight and body fat both go
        self._spot_due = {}
        self._tasks = []
        self._battery_names = {}

    # Names ------------------------------------------------------------------------------------------------------

    def _prefix(self, address):
        name = self.sensors.get(address.upper(), "")
        return f"{name}_" if name else ""

    def _tell_once(self, key, text):
        if key not in self._told:
            self._told.add(key)
            self.say(text)

    # What is declared before the line opens -----------------------------------------------------------------------

    def declare_health(self):
        declared = set()
        for kind in self.health:
            for name, unit, about, quantity in HEALTH[kind]["readings"]:
                if name in declared:
                    continue
                declared.add(name)
                self.device.declare_reading(name, unit=self.units[quantity] if quantity else unit, about=about, health=True)
        many = len(self.health) > 1 or bool(self.sensors)
        for kind in self.health:
            name = f"{kind}_battery" if many else "battery"
            self._battery_names[kind] = name
            self.device.declare_reading(name, unit="%", about=f"Battery of the {HEALTH[kind]['label']}")

    def declare_sensor(self, address, heard):
        """What a sensor announced, declared with its units (before the line opens)."""
        prefix = self._prefix(address)
        label = self.sensors.get(address.upper(), "")
        for name, unit, about in self._sensor_readings(heard):
            self.device.declare_reading(f"{prefix}{name}", unit=unit, about=f"{about} ({label})" if label else about)
        for event in sorted(heard["kinds"]):
            self.device.declare_event(f"{prefix}{event}", about=EVENT_ABOUT[event] + (f" ({label})" if label else ""))

    def declare_silent(self, address):
        """A named sensor not heard before the line opened speaks only when something happens: most often a button."""
        prefix = self._prefix(address)
        label = self.sensors.get(address.upper(), "")
        self.device.declare_event(f"{prefix}button", about=EVENT_ABOUT["button"] + (f" ({label})" if label else ""))

    def _sensor_readings(self, heard):
        """(reading, unit, about) for each value, a repeat of a name numbered (temperature, temperature_2), weights in
        the units asked for."""
        seen = {}
        out = []
        for name, value, unit, about in heard["values"]:
            seen[name] = seen.get(name, 0) + 1
            numbered = name if seen[name] == 1 else f"{name}_{seen[name]}"
            quantity = _QUANTITY.get(unit)
            if quantity and unit != self.units[quantity]:
                unit = self.units[quantity]
            out.append((numbered, unit, about))
        return out

    # What is heard --------------------------------------------------------------------------------------------------

    def heard(self, h):
        """One advertisement (from the radio, in its event loop)."""
        address = h.address.upper()
        if BTHOME in h.service_data and address in self.sensors:
            self._bthome(address, h.service_data[BTHOME])
        for kind, wanted in self.health.items():
            if wanted == address or (wanted is None and set(HEALTH[kind]["services"]) & set(h.services)):
                if wanted is None:
                    self.health[kind] = address
                    self.say(f"{HEALTH[kind]['label']}: {address} ({h.name or 'no name'}); pin it with --{kind} {address}")
                self._follow_soon(kind, address, h.handle)

    def _bthome(self, address, data):
        try:
            heard = bthome(data)
        except ValueError as error:
            self._tell_once(("bthome", address), f"{address}: not BTHome version 2 ({error})")
            return
        if heard["encrypted"]:
            self._tell_once(("encrypted", address), f"{address} sends encrypted BTHome: chrysty can't read it yet "
                                                    "(turn encryption off in the sensor's settings)")
            return
        if heard["stopped"]:
            self._tell_once(("stopped", address), f"{address}: read up to {heard['stopped']} (the rest isn't known yet)")
        fresh = heard["packet"] is None or self._packets.get(address) != heard["packet"]
        if heard["packet"] is not None:
            self._packets[address] = heard["packet"]
        prefix = self._prefix(address)
        sent = self.learned.setdefault(address, set())
        for (name, _unit, _about), (_n, value, unit, _a) in zip(self._sensor_readings(heard), heard["values"]):
            quantity = _QUANTITY.get(unit)
            if quantity:
                value = convert(value, unit, self.units[quantity])
            try:
                self.device.reading(f"{prefix}{name}", value)
                sent.add(f"{prefix}{name}")
            except ValueError as error:
                self._tell_once(("reading", address, name), f"{address}: {name} not sent ({error})")
        if not fresh:
            return
        now = time.monotonic()
        for event, details in heard["events"]:
            key = (address, event, tuple(sorted(details.items())) if heard["packet"] is None else heard["packet"])
            if heard["packet"] is None and now - self._recent.get(key, -99.0) < 2.0:
                continue
            if len(self._recent) > 500:
                self._recent = {k: t for k, t in self._recent.items() if now - t < 10.0}
            self._recent[key] = now
            try:
                self.device.event(f"{prefix}{event}", **details)
            except ValueError as error:
                self._tell_once(("event", address, event), f"{address}: {event} not sent ({error})")

    # Health devices --------------------------------------------------------------------------------------------------

    def _follow_soon(self, kind, address, handle):
        if address in self._following or time.monotonic() - self._left_at.get(address, -99.0) < FOLLOW_AGAIN:
            return
        self._following.add(address)
        self._tasks.append(asyncio.ensure_future(self._follow(kind, address, handle)))

    async def _follow(self, kind, address, handle):
        wanted = list(HEALTH[kind]["chars"]) + [BATTERY]
        self.say(f"{HEALTH[kind]['label']} {address}: connecting")
        try:
            await self.radio.follow(handle or address, wanted, lambda short, data: self.value(kind, short, data), self._stop)
            self.say(f"{HEALTH[kind]['label']} {address}: gone (it connects again when it has news)")
        except RadioError as error:
            self.say(f"{HEALTH[kind]['label']} {address}: {error}")
        finally:
            self._following.discard(address)
            self._left_at[address] = time.monotonic()

    def value(self, kind, short, data):
        """A measurement from a health device (from the radio, in its event loop)."""
        if short == BATTERY:
            try:
                self.device.reading(self._battery_names.get(kind, "battery"), battery_level(data)["battery"])
            except ValueError:
                pass
            return
        parse, spot = HEALTH[kind]["chars"].get(short, (None, False))
        if parse is None:
            return
        try:
            measured = parse(data)
        except ValueError as error:
            self._tell_once(("parse", kind, short), f"{HEALTH[kind]['label']}: a measurement it couldn't read ({error})")
            return
        if not measured:
            return
        if self.user is not None and measured.get("user") not in (None, 0xFF, self.user):
            return
        if not spot:
            self._send(kind, measured)
            return
        waiting = self._spots.setdefault((kind, short), [])
        waiting.append((len(waiting), measured))
        self._spot_due[(kind, short)] = time.monotonic() + SPOT_SETTLE

    def settle(self, force=False):
        """Sends each health kind's newest measurement once its device has stopped sending (SPOT_SETTLE)."""
        now = time.monotonic()
        for spot in list(self._spots):
            if not force and now < self._spot_due.get(spot, 0):
                continue
            kind = spot[0]
            waiting = self._spots.pop(spot)
            self._spot_due.pop(spot, None)
            if all(m.get("when") for _order, m in waiting):
                newest = max(waiting, key=lambda item: (item[1]["when"], item[0]))[1]
            else:
                newest = waiting[-1][1]
            if len(waiting) > 1:
                self.say(f"{HEALTH[kind]['label']}: {len(waiting)} measurements, the newest sent")
            self._send(kind, newest)

    def _send(self, kind, measured):
        names = {name: quantity for name, _unit, _about, quantity in HEALTH[kind]["readings"]}
        for name, value in measured.items():
            if name not in names or value is None:
                continue
            quantity = names[name]
            if quantity:
                value = convert(value, measured.get("unit"), self.units[quantity])
            try:
                self.device.reading(name, value)
            except ValueError as error:
                self._tell_once(("reading", kind, name), f"{HEALTH[kind]['label']}: {name} not sent ({error})")

    # Running --------------------------------------------------------------------------------------------------------

    async def learn(self, seconds=LEARN_SECONDS):
        """Before the line opens: hears each named sensor once, to declare what it sends with its units."""
        if not self.sensors:
            return
        stop = asyncio.Event()
        first = {}

        def heard(h):
            address = h.address.upper()
            if address in self.sensors and address not in first and BTHOME in h.service_data:
                try:
                    first[address] = bthome(h.service_data[BTHOME])
                except ValueError:
                    return
                if len(first) == len(self.sensors):
                    stop.set()

        listening = asyncio.ensure_future(self.radio.hear(heard, stop))
        waiting = asyncio.ensure_future(stop.wait())
        await asyncio.wait({listening, waiting}, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
        stop.set()
        waiting.cancel()
        await listening
        for address in self.sensors:
            if address in first and not first[address]["encrypted"]:
                self.declare_sensor(address, first[address])
                self.say(f"sensor {address}: " + (", ".join(n for n, _u, _a in self._sensor_readings(first[address])) or "events only"))
            else:
                self.declare_silent(address)
                self.say(f"sensor {address}: not heard yet (a button speaks only when pressed)")

    async def run(self, closed):
        """Listens until `closed` (a threading.Event: the device closed) is set."""
        self._stop = asyncio.Event()
        listening = asyncio.ensure_future(self.radio.hear(self.heard, self._stop))
        try:
            while not closed.is_set() and not listening.done():
                self.settle()
                await asyncio.sleep(0.2)
        finally:
            self._stop.set()
            self.settle(force=True)
            for task in self._tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(listening, *self._tasks, return_exceptions=True)
        if listening.done() and not listening.cancelled() and listening.exception():
            raise listening.exception()


def _what(h):
    """What a heard device is, for --list: its BTHome values, or the health device it is; None for anything else."""
    if BTHOME in h.service_data:
        try:
            heard = bthome(h.service_data[BTHOME])
        except ValueError:
            return None
        if heard["encrypted"]:
            return "BTHome, encrypted (turn encryption off to use it)"
        values = ", ".join(f"{n} {'yes' if v is True else 'no' if v is False else v}{(' ' + u) if u else ''}" for n, v, u, _a in heard["values"])
        events = ", ".join(e for e, _d in heard["events"]) or ("button" if heard["trigger"] else "")
        return "BTHome: " + ", ".join(part for part in (values, events) if part)
    for kind, info in HEALTH.items():
        if set(info["services"]) & set(h.services):
            return f"{info['label']} (--{kind})"
    return None


async def list_devices(radio, seconds, out=print):
    found = {}
    stop = asyncio.Event()

    def heard(h):
        address = h.address.upper()
        what = _what(h)
        if what and found.get(address, (None,))[0] != what:
            if address not in found:
                out(f"{address}  {h.name or '(no name)'}  {what}")
            found[address] = (what, h)

    listening = asyncio.ensure_future(radio.hear(heard, stop))
    try:
        await asyncio.wait_for(asyncio.shield(listening), timeout=seconds)
    except asyncio.TimeoutError:
        pass
    stop.set()
    await asyncio.gather(listening, return_exceptions=True)
    if not found:
        out("Nothing chrysty can read was heard. Wake the device (step on the scale, start a measurement, press its "
            "button) and try again.")
        return found
    sensors = [a for a, (w, _h) in found.items() if w.startswith("BTHome:")]
    health = [(a, w) for a, (w, _h) in found.items() if "(--" in w]
    out("")
    if sensors:
        out("python -m chrysty ble " + " ".join(f"--sensor {a}=name{i + 1}" for i, a in enumerate(sensors))
            + " --name Home --code <the code from the app>")
    for address, what in health:
        kind = what.split("(--")[1].rstrip(")")
        out(f"python -m chrysty ble --{kind} {address} --name Health --code <the code from the app>")
    return found


# ── A pretend radio: a fridge thermometer, a door, a button, a scale and a cuff ────────────────────────────────────

class PretendRadio:
    """Plays Bluetooth devices on a schedule, for tests and for --pretend: adverts [(seconds, Heard)] (repeated every
    `every` seconds when set), gatt {address: [(seconds after connecting, uuid16, bytes)]}, then the device goes."""

    def __init__(self, adverts=(), gatt=None, every=None):
        self.adverts = list(adverts)
        self.gatt = dict(gatt or {})
        self.every = every
        self.connections = []

    async def hear(self, on_heard, stop):
        start = time.monotonic()
        rounds = 0
        while not stop.is_set():
            for at, heard in self.adverts:
                wait = start + rounds * (self.every or 0) + at - time.monotonic()
                if wait > 0:
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=wait)
                        return
                    except asyncio.TimeoutError:
                        pass
                if stop.is_set():
                    return
                on_heard(heard)
            if not self.every:
                await stop.wait()
                return
            rounds += 1

    async def follow(self, target, wanted, on_value, stop):
        address = target.address if isinstance(target, Heard) else str(target)
        self.connections.append(address.upper())
        script = self.gatt.get(address.upper())
        if script is None:
            raise RadioError("it doesn't answer")
        start = time.monotonic()
        for at, short, data in script:
            if short not in wanted:
                continue
            wait = start + at - time.monotonic()
            if wait > 0:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=wait)
                    return
                except asyncio.TimeoutError:
                    pass
            on_value(short, data)


def _le16(value):
    return int(value).to_bytes(2, "little")


def pretend_radio():
    """A fridge thermometer (BTHome, 4.5 °C, rising past 8 °C), a door sensor, a kitchen button, a scale and a cuff."""
    fridge = "A4:C1:38:0B:5E:1D"
    door = "3C:2E:F5:00:10:20"
    button = "7C:C6:B6:61:00:01"
    scale = "D0:30:9C:12:44:01"
    cuff = "E8:21:7A:00:33:02"

    def temp(c, packet):
        return Heard(fridge, "ATC_0B5E1D", -60, {BTHOME: bytes([0x40, 0x00, packet, 0x01, 87, 0x02]) + int(round(c * 100)).to_bytes(2, "little", signed=True) + bytes([0x03]) + _le16(6100)})

    def stamp(year, month, day, hour, minute):
        return _le16(year) + bytes([month, day, hour, minute, 0])

    adverts = [
        (0.0, temp(4.5, 1)),
        (0.3, Heard(door, "SBDW-002C", -70, {BTHOME: bytes([0x44, 0x00, 7, 0x01, 95, 0x1A, 0])})),
        (0.6, Heard(scale, "Scale", -55, {}, (0x181D,))),
        (0.9, Heard(cuff, "BP Monitor", -58, {}, (0x1810,))),
        (1.5, Heard(button, "SBBT-002C", -65, {BTHOME: bytes([0x44, 0x00, 21, 0x01, 100, 0x3A, 0x02])})),
        (1.6, Heard(button, "SBBT-002C", -65, {BTHOME: bytes([0x44, 0x00, 21, 0x01, 100, 0x3A, 0x02])})),
        (2.5, temp(9.2, 2)),
        (3.0, Heard(door, "SBDW-002C", -70, {BTHOME: bytes([0x44, 0x00, 8, 0x01, 95, 0x1A, 1])})),
    ]
    gatt = {
        scale: [
            (0.2, 0x2A9D, bytes([0x02]) + _le16(14460) + stamp(2026, 12, 15, 7, 41)),
            (0.25, 0x2A9C, _le16(0x0000) + _le16(214)),  # its body fat, 21.4 %, right after
        ],
        cuff: [
            (0.1, 0x2A19, bytes([76])),
            (0.2, 0x2A35, bytes([0x06]) + _le16(131) + _le16(85) + _le16(100) + stamp(2026, 12, 14, 8, 2) + _le16(70)),
            (0.3, 0x2A35, bytes([0x06]) + _le16(122) + _le16(79) + _le16(93) + stamp(2026, 12, 15, 7, 45) + _le16(64)),
        ],
    }
    sensors = {fridge: "fridge", door: "back", button: "kitchen"}
    return PretendRadio(adverts, gatt, every=None), sensors, {"scale": scale, "cuff": cuff}


# ── The command ─────────────────────────────────────────────────────────────────────────────────────────────────────

def _sensor_arg(text):
    address, _, name = text.partition("=")
    address = address.strip().upper()
    name = name.strip().lower()
    if not address:
        raise argparse.ArgumentTypeError("--sensor ADDRESS=name")
    if name and not (p.is_reading_name(name) and len(name) <= SENSOR_NAME_CHARS):
        raise argparse.ArgumentTypeError(f"a sensor's name: small letters, digits and _, {SENSOR_NAME_CHARS} at most ({name!r})")
    return address, name


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m chrysty ble", description="Bluetooth health devices and sensors in chrysty.")
    parser.add_argument("--list", action="store_true", help="say what this computer hears, then stop")
    parser.add_argument("--seconds", type=float, default=15.0, help="how long --list listens")
    parser.add_argument("--sensor", action="append", type=_sensor_arg, default=[], metavar="ADDRESS=name",
                        help="a BTHome sensor and its name in chrysty (fridge → fridge_temperature); again for each")
    for kind, info in HEALTH.items():
        parser.add_argument(f"--{kind}", nargs="?", const="", default=None, metavar="ADDRESS",
                            help=f"a {info['label']} (its address from --list; none: the first one heard)")
    parser.add_argument("--units", choices=sorted(UNITS), default="metric", help="metric (kg, °C) or us (lb, °F)")
    parser.add_argument("--user", type=int, help="on a scale or cuff that knows several people: only this person's")
    parser.add_argument("--pair", action="store_true", help="pair with health devices first (some cuffs need it)")
    parser.add_argument("--pretend", action="store_true", help="pretend devices: a fridge thermometer, a door, a button, a scale, a cuff")
    parser.add_argument("--code", help="the code from the app (Settings → Devices → Add a device); needed on the first run only")
    parser.add_argument("--name", default="Home")
    parser.add_argument("--about", default="")
    parser.add_argument("--line", help="the line's address (default: chrysty's)")
    parser.add_argument("--key-file", help="where the device's key is kept (default: ~/.chrysty/<name>.key)")
    parser.add_argument("--machine", action="store_true", help="lines start with @<milliseconds since 1970> (for tests)")
    args = parser.parse_args(argv)
    log = (lambda text: print(f"@{int(time.time() * 1000)} {text}", flush=True)) if args.machine else None

    health = {kind: (getattr(args, kind) or None) for kind in HEALTH if getattr(args, kind) is not None}
    sensors = dict(args.sensor)
    try:
        if args.pretend:
            radio, pretend_sensors, pretend_health = pretend_radio()
            sensors = sensors or pretend_sensors
            health = health or pretend_health
        else:
            radio = BleakRadio(pair=args.pair)
    except RadioError as error:
        print(error, file=sys.stderr)
        return 2
    if args.list:
        try:
            asyncio.run(list_devices(radio, max(1.0, args.seconds)))
        except RadioError as error:
            print(error, file=sys.stderr)
            return 2
        return 0
    if not sensors and not health:
        parser.error("say which devices: --sensor ADDRESS=name, --scale, --cuff… (python -m chrysty ble --list shows them)")
    if len(sensors) > 1 and any(not name for name in sensors.values()):
        parser.error("several sensors: give each a name (--sensor ADDRESS=fridge)")
    about = args.about or ", ".join([HEALTH[kind]["label"] for kind in health] + (["sensors"] if sensors else []))
    device = Device(code=args.code, name=args.name, line=args.line, key_file=args.key_file, about=about[:200], log=log)
    bridge = Bridge(device, radio, sensors=sensors, health=health, units=args.units, user=args.user)
    say = device._log

    async def everything():
        bridge.declare_health()
        await bridge.learn()
        device.start()
        await bridge.run(device._closed)

    try:
        asyncio.run(everything())
    except RadioError as error:
        say(str(error))
        device.close()
        return 2
    except KeyboardInterrupt:
        device.close()
    if device.failure:
        say(f"stopped for good: {device.failure}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
