import os
import sys
import time
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from pydartsnut._controller_broker import (
    APP_BUTTONS,
    CONTROLLER_MAGIC,
    CONTROLLER_RECORD_SIZE,
    CONTROLLER_VERSION,
    ControllerBrokerPublisher,
    ControllerBrokerReader,
    axis_to_q15,
    opaque_controller_id,
    q15_to_axis,
)
import pydartsnut._controller_broker as broker


class _FakeSharedMemory:
    _segments = {}

    def __init__(self, name=None, create=False, size=0):
        if create:
            if name in self._segments:
                raise FileExistsError(name)
            self._segments[name] = bytearray(size)
        if name not in self._segments:
            raise FileNotFoundError(name)
        self.name = name
        self.buf = self._segments[name]

    def close(self):
        pass

    def unlink(self):
        self._segments.pop(self.name, None)


def _patch_shm(monkeypatch):
    monkeypatch.setattr(broker.shared_memory, "SharedMemory", _FakeSharedMemory)


def _state(identity, order, **kwargs):
    buttons = {name: False for name in APP_BUTTONS}
    buttons.update(kwargs.pop("buttons", {}))
    axes = {"x": 0.0, "y": 0.0}
    axes.update(kwargs.pop("axes", {}))
    counts = {name: 0 for name in APP_BUTTONS}
    counts.update(kwargs.pop("press_counts", {}))
    return {
        "identity": identity,
        "order": order,
        "buttons": buttons,
        "axes": axes,
        "press_counts": counts,
    }


def test_q15_axis_conversion_clamps_and_round_trips():
    assert axis_to_q15(-2.0) == -32767
    assert axis_to_q15(2.0) == 32767
    assert q15_to_axis(-32767) == -1.0
    assert q15_to_axis(32767) == 1.0
    assert abs(q15_to_axis(axis_to_q15(0.25)) - 0.25) < 1 / 32767


def test_broker_publishes_four_slots_and_independent_reader_cursors(monkeypatch):
    _patch_shm(monkeypatch)
    name = "dctl_" + uuid.uuid4().hex[:8]
    publisher = ControllerBrokerPublisher(name=name)
    reader_a = ControllerBrokerReader(name=name)
    reader_b = ControllerBrokerReader(name=name)
    try:
        states = [
            _state(f"pad-{i}", i, axes={"x": i / 4, "y": -i / 4},
                   buttons={"btn_a": i == 0}, press_counts={"btn_a": i + 1})
            for i in range(4)
        ]
        publisher.publish(states)

        first_a = reader_a.read()
        first_b = reader_b.read()
        assert len(first_a) == 4
        assert list(first_a.values())[0]["buttons"]["btn_a"] is True
        assert first_a == first_b
        assert all(not row["pressed"]["btn_a"] for row in first_a.values())
        assert all(len(row["id"]) == 32 for row in first_a.values())
        assert set(first_a) == {
            opaque_controller_id(f"pad-{i}") for i in range(4)
        }

        publisher.publish([_state("pad-0", 0, press_counts={"btn_a": 2})])
        second_a = reader_a.read()
        second_b = reader_b.read()
        assert second_a[opaque_controller_id("pad-0")]["pressed"]["btn_a"]
        assert second_b[opaque_controller_id("pad-0")]["pressed"]["btn_a"]
        assert all(row["axes"] == {"x": 0.0, "y": 0.0} for key, row in second_a.items()
                   if key != opaque_controller_id("pad-0")) is True
    finally:
        reader_a.close()
        reader_b.close()
        publisher.close()
        publisher.unlink()


def test_broker_header_has_fixed_versioned_abi(monkeypatch):
    _patch_shm(monkeypatch)
    name = "dctl_" + uuid.uuid4().hex[:8]
    publisher = ControllerBrokerPublisher(name=name)
    try:
        assert len(publisher.shm.buf) == CONTROLLER_RECORD_SIZE
        assert bytes(publisher.shm.buf[:4]) == CONTROLLER_MAGIC
        assert int.from_bytes(publisher.shm.buf[4:6], "little") == CONTROLLER_VERSION
    finally:
        publisher.close()
        publisher.unlink()


def test_broker_reader_returns_empty_after_writer_stalls(monkeypatch):
    _patch_shm(monkeypatch)
    name = "dctl_" + uuid.uuid4().hex[:8]
    publisher = ControllerBrokerPublisher(name=name)
    reader = ControllerBrokerReader(name=name)
    try:
        reader.stale_after = 0.01
        publisher.publish([_state("pad", 0, buttons={"btn_b": True})])
        assert reader.read()
        time.sleep(0.02)
        assert reader.read() == {}
    finally:
        reader.close()
        publisher.close()
        publisher.unlink()
