"""Direct Linux controller reader used when firmware broker is unavailable."""
from __future__ import annotations

import glob
import os
import re
import struct
import time
from typing import Dict, Optional

from ._controller_broker import (
    APP_BUTTONS,
    BUTTON_BITS,
    MAX_CONTROLLERS,
    opaque_controller_id,
)

AXIS_THRESHOLD = 16000
JS_EVENT_BUTTON = 0x01
JS_EVENT_AXIS = 0x02
EV_KEY = 0x01
EV_ABS = 0x03
BTN_SOUTH = 0x130
BTN_EAST = 0x131
BTN_SELECT = 0x13A
BTN_START = 0x13B
BTN_MODE = 0x13C
KEY_ESC = 1
KEY_BACKSPACE = 14
KEY_ENTER = 28
KEY_SPACE = 57
KEY_HOME = 102
KEY_UP = 103
KEY_LEFT = 105
KEY_RIGHT = 106
KEY_DOWN = 108
ABS_X = 0
ABS_Y = 1
ABS_HAT0X = 0x10
ABS_HAT0Y = 0x11

JS_BUTTON_TO_APP = {0: "btn_a", 1: "btn_b", 8: "btn_home", 9: "btn_home", 10: "btn_home"}
EV_KEY_TO_APP = {
    BTN_SOUTH: "btn_a", KEY_ENTER: "btn_a", KEY_SPACE: "btn_a",
    BTN_EAST: "btn_b", KEY_ESC: "btn_b", KEY_BACKSPACE: "btn_b",
    KEY_LEFT: "btn_left", KEY_UP: "btn_up", KEY_RIGHT: "btn_right", KEY_DOWN: "btn_down",
    BTN_MODE: "btn_home", BTN_START: "btn_home", BTN_SELECT: "btn_home", KEY_HOME: "btn_home",
}
_JS_EVENT = struct.Struct("Ihbb")
_EVDEV_EVENT = struct.Struct("@llHHi")
_BT_DEVICE_RE = re.compile(r"^hci\d+:([0-9A-Fa-f:]{17})$")
_MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}$")


def _read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as stream:
            return stream.read().strip()
    except OSError:
        return ""


def _has_gamepad_keys(device_path: str) -> bool:
    raw = _read_text(os.path.join(device_path, "capabilities", "key"))
    if not raw:
        return False
    try:
        words = [int(word, 16) for word in reversed(raw.split())]
    except ValueError:
        return False
    return any(
        code // 64 < len(words) and words[code // 64] & (1 << (code % 64))
        for code in (BTN_SOUTH, BTN_EAST, BTN_SELECT, BTN_START, BTN_MODE)
    )


def _identity(path: str) -> str:
    node = os.path.basename(path)
    sysfs = os.path.join("/sys/class/input", node, "device")
    try:
        real = os.path.realpath(sysfs)
    except Exception:
        real = sysfs
    if node.startswith("event") and not _has_gamepad_keys(real):
        return ""
    uniq = _read_text(os.path.join(sysfs, "uniq"))
    if _MAC_RE.fullmatch(uniq):
        return "bluetooth:" + uniq.upper()
    # Bluetooth input nodes carry adapter/peer address in one of their sysfs
    # ancestors. Check this before generic uniq/by-id/path fallbacks.
    for component in os.path.normpath(real).split(os.sep):
        match = _BT_DEVICE_RE.match(component)
        if match:
            return "bluetooth:" + match.group(1).upper()
    if uniq:
        return "uniq:" + uniq.upper()
    for by_id in glob.glob("/dev/input/by-id/*"):
        try:
            if os.path.realpath(by_id) == os.path.realpath(path):
                return "by-id:" + os.path.basename(by_id)
        except OSError:
            pass
    # jsN/eventN symlinks usually differ only by their final input child. Use
    # the physical input device directory so both nodes share one identity.
    physical = real
    if os.path.basename(physical).startswith(("js", "event")):
        physical = os.path.dirname(physical)
    return "sysfs:" + physical


class DirectControllerReader:
    """Read controller nodes and expose per-controller state/counters."""

    def __init__(self, js_glob: str = "/dev/input/js*", evdev_glob: str = "/dev/input/event*") -> None:
        self.js_glob = js_glob
        self.evdev_glob = evdev_glob
        self.js_files: Dict[str, object] = {}
        self.ev_files: Dict[str, object] = {}
        self.states: Dict[str, dict] = {}
        self._paths: Dict[str, str] = {}
        self._identity_paths: Dict[str, set[str]] = {}
        self._identity_order: Dict[str, int] = {}
        self._next_identity_order = 0
        self._counter_history: Dict[str, Dict[str, int]] = {}
        # Keep source-local levels so JS and evdev release events cannot clear
        # a button still held by the companion node for same physical pad.
        self._source_buttons: Dict[str, Dict[str, bool]] = {}
        self._source_axes: Dict[tuple[str, str], float] = {}
        self._last_press: Dict[tuple[str, str], float] = {}

    def poll(self) -> Dict[str, dict]:
        self._discover(self.js_glob, self.js_files)
        self._discover(self.evdev_glob, self.ev_files)
        for path in list(self.js_files):
            self._poll_js(path)
        for path in list(self.ev_files):
            self._poll_evdev(path)
        active = [key for key in self.states if key in self._paths.values()]
        active.sort(key=lambda key: self._identity_order.get(key, 0))
        return {
            key: self._copy_state(key, self.states[key])
            for key in active[:MAX_CONTROLLERS]
        }

    def _discover(self, pattern: str, files: Dict[str, object]) -> None:
        for path in glob.glob(pattern):
            if path in files:
                continue
            try:
                f = open(path, "rb")
                os.set_blocking(f.fileno(), False)
                files[path] = f
                identity = _identity(path)
                if not identity:
                    # Non-gamepad evdev nodes (keyboard, mouse, etc.) are not
                    # part of controller state and must not remain open.
                    files.pop(path, None)
                    f.close()
                    continue
                self._paths[path] = identity
                self._identity_paths.setdefault(identity, set()).add(path)
                if identity not in self._identity_order:
                    self._identity_order[identity] = self._next_identity_order
                    self._next_identity_order += 1
                self.states.setdefault(identity, self._new_state(identity))
            except OSError:
                continue

    def _new_state(self, identity: Optional[str] = None) -> dict:
        counts = self._counter_history.get(identity or "", {})
        return {
            "buttons": {name: False for name in APP_BUTTONS},
            "axes": {"x": 0.0, "y": 0.0},
            "press_counts": {name: int(counts.get(name, 0)) for name in APP_BUTTONS},
        }

    def _poll_js(self, path: str) -> None:
        f = self.js_files[path]
        while True:
            try:
                data = f.read(_JS_EVENT.size)
                if not data:
                    raise OSError("disconnected")
                if len(data) != _JS_EVENT.size:
                    continue
                _timestamp, value, kind, number = _JS_EVENT.unpack(data)
                identity = self._paths[path]
                if kind & 0x7F == JS_EVENT_BUTTON:
                    button = JS_BUTTON_TO_APP.get(number)
                    if button:
                        self._set(identity, button, value != 0, value != 0, source_path=path)
                elif kind & 0x7F == JS_EVENT_AXIS and number in (6, 7):
                    self._digital_axis(
                        identity, "x" if number == 6 else "y", value / 32767.0,
                        source_path=path,
                    )
                elif kind & 0x7F == JS_EVENT_AXIS and number in (0, 1):
                    self._axis(
                        identity, "x" if number == 0 else "y", value / 32767.0,
                        source_path=path,
                    )
            except (BlockingIOError, InterruptedError):
                break
            except Exception:
                self._close(path, self.js_files)
                break

    def _poll_evdev(self, path: str) -> None:
        f = self.ev_files[path]
        while True:
            try:
                data = f.read(_EVDEV_EVENT.size)
                if not data:
                    raise OSError("disconnected")
                if len(data) != _EVDEV_EVENT.size:
                    continue
                _sec, _usec, kind, code, value = _EVDEV_EVENT.unpack(data)
                identity = self._paths[path]
                if kind == EV_KEY:
                    button = EV_KEY_TO_APP.get(code)
                    if button and value != 2:
                        self._set(identity, button, value != 0, value != 0, source_path=path)
                elif kind == EV_ABS:
                    if code in (ABS_X, ABS_Y):
                        self._axis(
                            identity, "x" if code == ABS_X else "y", value / 32767.0,
                            source_path=path,
                        )
                    elif code in (ABS_HAT0X, ABS_HAT0Y):
                        self._digital_axis(
                            identity, "x" if code == ABS_HAT0X else "y", float(value),
                            source_path=path,
                        )
            except (BlockingIOError, InterruptedError):
                break
            except Exception:
                self._close(path, self.ev_files)
                break

    def _set(
        self,
        identity: str,
        button: str,
        state: bool,
        pressed: bool,
        *,
        source_path: Optional[str] = None,
    ) -> None:
        record = self.states.setdefault(identity, self._new_state(identity))
        source = source_path or ("identity:" + identity)
        source_state = self._source_buttons.setdefault(source, {})
        was_source_pressed = bool(source_state.get(button, False))
        source_state[button] = bool(state)
        record["buttons"][button] = any(
            source_buttons.get(button, False)
            for source, source_buttons in self._source_buttons.items()
            if source == "identity:" + identity or self._paths.get(source) == identity
        )
        if pressed and state and not was_source_pressed:
            now = time.monotonic()
            key = (identity, button)
            if now - self._last_press.get(key, -1e9) >= 0.08:
                record["press_counts"][button] += 1
                self._counter_history.setdefault(identity, {})[button] = (
                    record["press_counts"][button] & 0xFFFFFFFF
                )
                self._last_press[key] = now

    def _axis(
        self,
        identity: str,
        axis: str,
        value: float,
        *,
        source_path: Optional[str] = None,
    ) -> None:
        if abs(value) > 1.0:
            value = -1.0 if value < 0 else 1.0 if value > 0 else 0.0
        record = self.states.setdefault(identity, self._new_state(identity))
        normalized = max(-1.0, min(1.0, value))
        if source_path is not None:
            self._source_axes[(source_path, axis)] = normalized
            values = [
                current
                for (path, current_axis), current in self._source_axes.items()
                if current_axis == axis and self._paths.get(path) == identity
            ]
            record["axes"][axis] = max(values, key=abs) if values else 0.0
        else:
            record["axes"][axis] = normalized
        self._digital_axis(identity, axis, value, source_path=source_path)

    def _digital_axis(
        self,
        identity: str,
        axis: str,
        value: float,
        *,
        source_path: Optional[str] = None,
    ) -> None:
        for button, active in (("btn_left", value < -AXIS_THRESHOLD / 32767.0), ("btn_right", value > AXIS_THRESHOLD / 32767.0)) if axis == "x" else (("btn_up", value < -AXIS_THRESHOLD / 32767.0), ("btn_down", value > AXIS_THRESHOLD / 32767.0)):
            self._set(
                identity,
                button,
                active,
                active,
                source_path=source_path,
            )

    def _copy_state(self, identity: str, state: dict) -> dict:
        return {
            "id": opaque_controller_id(identity),
            "identity": identity,
            "buttons": dict(state["buttons"]),
            "axes": dict(state["axes"]),
            "press_counts": dict(state["press_counts"]),
        }

    def _close(self, path: str, files: Dict[str, object]) -> None:
        f = files.pop(path, None)
        identity = self._paths.pop(path, None)
        self._source_buttons.pop(path, None)
        self._source_axes.pop((path, "x"), None)
        self._source_axes.pop((path, "y"), None)
        if identity is not None:
            paths = self._identity_paths.get(identity)
            if paths is not None:
                paths.discard(path)
                if not paths:
                    self._identity_paths.pop(identity, None)
                    # A disconnected controller must disappear from snapshots.
                    # Keep no stale state that could make ``connected`` true.
                    self.states.pop(identity, None)
                else:
                    state = self.states.get(identity)
                    if state is not None:
                        for button in APP_BUTTONS:
                            state["buttons"][button] = any(
                                source_buttons.get(button, False)
                                for source, source_buttons in self._source_buttons.items()
                                if source == "identity:" + identity or self._paths.get(source) == identity
                            )
                        for axis in ("x", "y"):
                            values = [
                                current
                                for (source, current_axis), current in self._source_axes.items()
                                if current_axis == axis and self._paths.get(source) == identity
                            ]
                            state["axes"][axis] = max(values, key=abs) if values else 0.0
        if f is not None:
            try:
                f.close()
            except Exception:
                pass

    def close(self) -> None:
        for path in list(self.js_files):
            self._close(path, self.js_files)
        for path in list(self.ev_files):
            self._close(path, self.ev_files)
