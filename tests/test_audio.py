import os
import struct
import sys
import time
from queue import Queue

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from pydartsnut.audio import open_audio


@pytest.fixture
def sink(monkeypatch):
    monkeypatch.setenv("SDL_AUDIODRIVER", "dummy")
    audio = open_audio()
    assert audio is not None
    try:
        yield audio
    finally:
        audio.close()


def test_native_stream_finishes_and_stop_retires_voices(sink):
    pcm = struct.pack("<h", 8192) * 4800
    finished = sink.play(pcm, 48000, 1, volume=1, pitch=1, pan=0)
    long = sink.play(pcm, 48000, 1, volume=0, pitch=0.125, pan=0)
    assert finished is not None and long is not None
    assert sink.is_playing(long)

    deadline = time.monotonic() + 2
    while sink.is_playing(finished) and time.monotonic() < deadline:
        time.sleep(0.005)
    assert not sink.is_playing(finished)

    sink.stop_all()
    assert not sink.is_playing(long)
    replacement = sink.play(pcm, 48000, 1, volume=1, pitch=0.125, pan=0)
    assert replacement is not None and sink.is_playing(replacement)
    assert not sink.is_playing(finished)
    sink.close()
    assert not sink.is_playing(replacement)


def test_native_stream_receives_clamped_and_live_effects(monkeypatch):
    import miniaudio

    monkeypatch.setenv("SDL_AUDIODRIVER", "dummy")
    packets = Queue()
    start = miniaudio.PlaybackDevice.start

    def record_start(device, callback):
        def record():
            frames = yield
            while True:
                pcm = callback.send(frames)
                if pcm:
                    packets.put(bytes(pcm))
                frames = yield pcm
        recorder = record()
        next(recorder)
        start(device, recorder)

    monkeypatch.setattr(miniaudio.PlaybackDevice, "start", record_start)
    audio = open_audio()
    assert audio is not None
    try:
        # Ramp starts at 1,000 so the first two samples reveal the actual pitch step.
        ramp = struct.pack("<32h", *range(8192, 9216, 32))
        pcm = struct.pack("<32h", *range(1000, 4200, 100)) + ramp * 3000
        voice = audio.play(pcm, 48000, 1, volume=3, pitch=20, pan=-2)
        assert voice is not None
        assert struct.unpack_from("<4h", packets.get(timeout=2)) == (1000, 0, 1800, 0)

        audio.set_effects(voice, volume=0.5, pitch=0.125, pan=2)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            left, right, _, next_right = struct.unpack_from("<4h", packets.get(timeout=2))
            if left == 0 and 4096 <= right < 4608 and next_right - right == 2:
                break
        else:
            pytest.fail("updated volume, pitch, and pan never reached the native stream")
    finally:
        audio.close()
