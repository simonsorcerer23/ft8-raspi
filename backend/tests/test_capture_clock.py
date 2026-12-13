"""ALSA read completion jitters even when the sample stream is continuous."""

from types import SimpleNamespace

import pytest

from ft8_appliance.audio import alsa_io
from ft8_appliance.audio.slot_sync import SAMPLE_RATE_HZ, SlotBuffer

START = 1_797_190_350.0
BLOCK = alsa_io.PERIOD_FRAMES


def _capture(monkeypatch, reads):
    """Pairs of frame count and observed end time in frames since START."""
    buf = SlotBuffer()
    stream = iter(enumerate(reads, 1))
    source = bytearray()

    def read():
        event = next(stream, None)
        if event is None:
            capture._stop.set()
            return 0, b""
        i, (length, end) = event
        clock.time = lambda: START + end / SAMPLE_RATE_HZ
        pcm = i.to_bytes(2, "little") * length
        source.extend(pcm)
        return length, pcm

    clock = SimpleNamespace(monotonic=lambda: 1.0)
    device = SimpleNamespace(read=read, close=lambda: None)
    monkeypatch.setattr(alsa_io, "time", clock)
    monkeypatch.setattr(alsa_io, "_ALSA_AVAILABLE", True)
    monkeypatch.setattr(alsa_io, "alsaaudio", SimpleNamespace(
        PCM=lambda **kw: device, PCM_CAPTURE=0, PCM_NORMAL=0, PCM_FORMAT_S16_LE=0))
    capture = alsa_io.AlsaCapture(buf.feed)
    monkeypatch.setattr(capture._stop, "wait", lambda _: pytest.fail("unexpected reopen"))
    capture._run()
    return buf, bytes(source)


@pytest.mark.parametrize("seconds", [15, 7.5])
def test_read_jitter_does_not_remove_samples(monkeypatch, seconds):
    reads = [(BLOCK, i * BLOCK + (6 if i % 2 == 0 else 0)) for i in range(1, 183)]
    buf, src = _capture(monkeypatch, reads)
    slot = buf.extract_slot(START, slot_seconds=seconds)
    n = int(seconds * SAMPLE_RATE_HZ)
    assert slot.actual_samples == n
    assert slot.pcm_s16le == src[:2 * n]


@pytest.mark.parametrize("gap,xrun", [(12, True), (BLOCK, False)])
def test_overrun_or_clock_jump_preserves_gap(monkeypatch, gap, xrun):
    reads = [(BLOCK, BLOCK)]
    if xrun:
        reads.append((-32, BLOCK))
    reads.append((BLOCK, 2 * BLOCK + gap))
    buf, src = _capture(monkeypatch, reads)
    slot = buf.extract_slot(START, slot_seconds=(2 * BLOCK + gap) / SAMPLE_RATE_HZ)
    assert slot.pcm_s16le == src[:2 * BLOCK] + bytes(2 * gap) + src[2 * BLOCK:]


def test_short_read_and_empty_poll_preserve_continuity(monkeypatch):
    buf, src = _capture(monkeypatch, [(BLOCK, BLOCK), (0, BLOCK), (80, BLOCK + 86)])
    assert buf.extract_slot(START, slot_seconds=(BLOCK + 80) / SAMPLE_RATE_HZ).pcm_s16le == src


def test_backwards_time_jump_keeps_overlap_out(monkeypatch):
    buf, src = _capture(monkeypatch, [(BLOCK, BLOCK), (BLOCK, BLOCK), (BLOCK, 2 * BLOCK)])
    slot = buf.extract_slot(START, slot_seconds=2 * BLOCK / SAMPLE_RATE_HZ)
    assert slot.pcm_s16le == src[:2 * BLOCK] + src[4 * BLOCK:]


@pytest.mark.parametrize("offset", [-9, 9])
def test_new_slot_anchors_against_system_time(monkeypatch, offset):
    # At t=15 the device clock differs by nine samples (50 ppm).
    rate = 1 + offset / (15 * SAMPLE_RATE_HZ)
    reads = [(BLOCK, i * BLOCK * rate) for i in range(1, 358)]
    buf, src = _capture(monkeypatch, reads)
    slot = buf.extract_slot(START + 15)
    first = 15 * SAMPLE_RATE_HZ - offset
    assert slot.pcm_s16le == src[2 * first:2 * (first + 15 * SAMPLE_RATE_HZ)]
