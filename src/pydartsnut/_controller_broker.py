"""Versioned shared-memory broker for normalized controller state."""
from __future__ import annotations

import hashlib
import struct
import time
from multiprocessing import shared_memory
from typing import Dict, Iterable, Optional

CONTROLLER_SHM_NAME = "dartsnut_controller_shm"
CONTROLLER_MAGIC = b"DCTL"
CONTROLLER_VERSION = 1
CONTROLLER_RECORD_SIZE = 256
MAX_CONTROLLERS = 4
APP_BUTTONS = (
    "btn_a",
    "btn_b",
    "btn_up",
    "btn_right",
    "btn_left",
    "btn_down",
    "btn_home",
    "btn_reserved",
)
BUTTON_BITS = {name: 1 << index for index, name in enumerate(APP_BUTTONS)}

_HEADER = struct.Struct("<4sHHII")
_SLOT = struct.Struct("<BBH16sB3xhh8I")


def opaque_controller_id(identity: str) -> str:
    """Return stable, non-sensitive controller identifier used by the broker."""
    return hashlib.sha256(str(identity).encode("utf-8", "replace")).digest()[:16].hex()


def axis_to_q15(value: float) -> int:
    value = max(-1.0, min(1.0, float(value)))
    return int(round(value * 32767.0))


def q15_to_axis(value: int) -> float:
    return max(-1.0, min(1.0, int(value) / 32767.0))


def _button_mask(buttons: Dict[str, bool]) -> int:
    return sum(mask for name, mask in BUTTON_BITS.items() if buttons.get(name, False))


class ControllerBrokerPublisher:
    """Publishes up to four controller slots for independent app readers."""

    def __init__(self, name: str = CONTROLLER_SHM_NAME) -> None:
        self.name = name
        self._generation = int(time.time_ns() & 0xFFFFFFFF)
        self._sequence = 0
        try:
            old = shared_memory.SharedMemory(name=name, create=False)
            old.close()
            old.unlink()
        except (FileNotFoundError, OSError):
            pass
        self.shm = shared_memory.SharedMemory(
            name=name, create=True, size=CONTROLLER_RECORD_SIZE
        )
        self._slots: Dict[str, dict] = {}
        self._write([None] * MAX_CONTROLLERS)

    def publish(self, states: Iterable[dict]) -> None:
        normalized = []
        for state in states:
            identity = str(state.get("identity") or state.get("id") or "")
            if not identity:
                continue
            normalized.append((identity, state))
        normalized.sort(key=lambda item: int(item[1].get("order", 0)))
        slots = [None] * MAX_CONTROLLERS
        overflow = []
        for item in normalized:
            requested = item[1].get("slot")
            if isinstance(requested, int) and 0 <= requested < MAX_CONTROLLERS and slots[requested] is None:
                slots[requested] = item
            else:
                overflow.append(item)
        for item in overflow:
            try:
                index = slots.index(None)
            except ValueError:
                break
            slots[index] = item
        self._write(slots)

    def _write(self, states: list[Optional[tuple[str, dict]]]) -> None:
        self._sequence += 1
        if not self._sequence & 1:
            self._sequence += 1
        buf = self.shm.buf
        _HEADER.pack_into(
            buf,
            0,
            CONTROLLER_MAGIC,
            CONTROLLER_VERSION,
            CONTROLLER_RECORD_SIZE,
            self._generation,
            self._sequence,
        )
        buf[_HEADER.size:CONTROLLER_RECORD_SIZE] = b"\0" * (
            CONTROLLER_RECORD_SIZE - _HEADER.size
        )
        offset = _HEADER.size
        for item in states:
            if item is None:
                offset += _SLOT.size
                continue
            identity, state = item
            opaque = bytes.fromhex(opaque_controller_id(identity))
            buttons = state.get("buttons") or {}
            axes = state.get("axes") or {}
            counters = state.get("press_counts") or {}
            values = [int(counters.get(name, 0)) & 0xFFFFFFFF for name in APP_BUTTONS]
            _SLOT.pack_into(
                buf,
                offset,
                1,
                0,
                0,
                opaque,
                _button_mask(buttons),
                axis_to_q15(axes.get("x", 0.0)),
                axis_to_q15(axes.get("y", 0.0)),
                *values,
            )
            offset += _SLOT.size
        self._sequence += 1
        _HEADER.pack_into(
            buf,
            0,
            CONTROLLER_MAGIC,
            CONTROLLER_VERSION,
            CONTROLLER_RECORD_SIZE,
            self._generation,
            self._sequence,
        )

    def close(self) -> None:
        try:
            self.shm.close()
        except Exception:
            pass

    def unlink(self) -> None:
        try:
            self.shm.unlink()
        except FileNotFoundError:
            pass


class ControllerBrokerReader:
    """Reads broker snapshots and exposes per-process press deltas."""

    def __init__(self, name: str = CONTROLLER_SHM_NAME) -> None:
        self.name = name
        self.shm: Optional[shared_memory.SharedMemory] = None
        self._generation: Optional[int] = None
        self._cursors: Dict[str, list[int]] = {}
        self._last_sequence: Optional[int] = None
        self._last_progress_at = time.monotonic()
        self.stale_after = 2.0
        self._connect()

    def _connect(self) -> None:
        try:
            self.shm = shared_memory.SharedMemory(name=self.name, create=False)
        except (FileNotFoundError, OSError):
            self.shm = None

    def read(self) -> Dict[str, dict]:
        if self.shm is None:
            self._connect()
        if self.shm is None:
            return {}
        buf = self.shm.buf
        for _ in range(3):
            try:
                magic, version, size, generation, seq1 = _HEADER.unpack_from(buf, 0)
                if magic != CONTROLLER_MAGIC or version != CONTROLLER_VERSION or size != CONTROLLER_RECORD_SIZE:
                    return {}
                if seq1 & 1:
                    continue
                raw_slots = bytes(buf[_HEADER.size : CONTROLLER_RECORD_SIZE])
                _magic, _version, _size, _generation, seq2 = _HEADER.unpack_from(buf, 0)
                if seq1 != seq2 or seq2 & 1:
                    continue
                break
            except (BufferError, ValueError):
                return {}
        else:
            return {}

        now = time.monotonic()
        if seq2 != self._last_sequence:
            self._last_sequence = seq2
            self._last_progress_at = now
        elif now - self._last_progress_at > self.stale_after:
            return {}

        if self._generation != generation:
            self._generation = generation
            self._cursors.clear()

        result: Dict[str, dict] = {}
        for index in range(MAX_CONTROLLERS):
            offset = index * _SLOT.size
            active, _flags, _reserved, opaque, mask, x, y, *counts = _SLOT.unpack_from(raw_slots, offset)
            if not active:
                continue
            controller_id = opaque.hex()
            previous = self._cursors.get(controller_id)
            if previous is None:
                pressed = {name: False for name in APP_BUTTONS}
            else:
                pressed = {
                    name: int(counts[pos]) > int(previous[pos])
                    for pos, name in enumerate(APP_BUTTONS)
                }
            self._cursors[controller_id] = list(counts)
            result[controller_id] = {
                "id": controller_id,
                "order": index,
                "buttons": {
                    name: bool(mask & BUTTON_BITS[name]) for name in APP_BUTTONS
                },
                "axes": {"x": q15_to_axis(x), "y": q15_to_axis(y)},
                "pressed": pressed,
                "press_counts": dict(zip(APP_BUTTONS, counts)),
                "generation": generation,
            }
        return result

    def close(self) -> None:
        if self.shm is not None:
            try:
                self.shm.close()
            except Exception:
                pass
            self.shm = None

    def __del__(self) -> None:
        self.close()
