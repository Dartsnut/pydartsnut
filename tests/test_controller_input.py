import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from pydartsnut._controller_broker import APP_BUTTONS, opaque_controller_id
from pydartsnut._controller_input import AXIS_THRESHOLD, DirectControllerReader


def test_direct_reader_keeps_independent_states_and_digital_axis_edges(monkeypatch):
    reader = DirectControllerReader()
    reader._paths["/dev/input/js0"] = "pad-a"
    reader._paths["/dev/input/js1"] = "pad-b"
    reader.states["pad-a"] = reader._new_state()
    reader.states["pad-b"] = reader._new_state()

    reader._set("pad-a", "btn_a", True, True)
    reader._axis("pad-a", "x", (AXIS_THRESHOLD + 1) / 32767.0)
    reader._axis("pad-b", "y", -0.5)

    states = {key: reader._copy_state(key, value) for key, value in reader.states.items()}
    assert states["pad-a"]["buttons"]["btn_a"] is True
    assert states["pad-a"]["buttons"]["btn_right"] is True
    assert states["pad-a"]["buttons"]["btn_left"] is False
    assert states["pad-b"]["buttons"]["btn_up"] is True
    assert states["pad-b"]["buttons"]["btn_a"] is False
    assert states["pad-a"]["axes"]["x"] > 0
    assert states["pad-b"]["axes"]["y"] == -0.5
    assert states["pad-a"]["id"] == opaque_controller_id("pad-a")


def test_direct_reader_removes_controller_after_last_source_disconnects():
    class FakeFile:
        def close(self):
            pass

    reader = DirectControllerReader()
    reader.js_files["/dev/input/js0"] = FakeFile()
    reader.ev_files["/dev/input/event0"] = FakeFile()
    reader._paths["/dev/input/js0"] = "pad"
    reader._paths["/dev/input/event0"] = "pad"
    reader._identity_paths["pad"] = {"/dev/input/js0", "/dev/input/event0"}
    reader.states["pad"] = reader._new_state()

    reader._close("/dev/input/js0", reader.js_files)
    assert "pad" in reader.states
    reader._close("/dev/input/event0", reader.ev_files)
    assert "pad" not in reader.states


def test_direct_reader_state_shape_contains_all_buttons_and_neutral_axes():
    reader = DirectControllerReader()
    state = reader._copy_state("pad", reader._new_state())
    assert set(state["buttons"]) == set(APP_BUTTONS)
    assert state["axes"] == {"x": 0.0, "y": 0.0}
    assert state["press_counts"] == {name: 0 for name in APP_BUTTONS}


def test_direct_reader_limits_gameplay_to_first_four_connection_order():
    reader = DirectControllerReader()
    for index in range(5):
        path = f"/dev/input/js{index}"
        identity = f"pad-{index}"
        reader._paths[path] = identity
        reader._identity_paths[identity] = {path}
        reader._identity_order[identity] = index
        reader.states[identity] = reader._new_state(identity)
    states = reader.poll()
    assert list(states) == ["pad-0", "pad-1", "pad-2", "pad-3"]
