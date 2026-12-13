"""ALSA capture + playback wrappers for the IC-705 USB audio device.

Only loadable on the Pi (or any system with ``libasound2``); the
``pyalsaaudio`` import lives behind a try/except so dev workstations
without ALSA headers can still import the rest of the audio package.

The capture side runs in a dedicated thread (ALSA reads are blocking)
and feeds :class:`SlotBuffer.feed` via a thread-safe handoff. The
playback side is also blocking — the orchestrator schedules it via
``loop.run_in_executor`` for TX.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

log = logging.getLogger(__name__)

try:
    import alsaaudio  # pyalsaaudio
    _ALSA_AVAILABLE = True
except ImportError:
    alsaaudio = None  # type: ignore[assignment]
    _ALSA_AVAILABLE = False


SAMPLE_RATE_HZ = 12_000
CHANNELS = 1
PERIOD_FRAMES = 1024  # ~85 ms per period @ 12 kHz — comfortable for asyncio handoff


def alsa_available() -> bool:
    """Return True if the ALSA bindings are importable on this host."""
    return _ALSA_AVAILABLE


def _geraet(device: "str | Callable[[], str | None]") -> str:
    """Den ALSA-Namen jetzt bestimmen. *device* ist ein fester Name oder eine
    Funktion, die ihn sucht — die Soundkarte des Rigs gibt es nur, solange
    das Rig eingeschaltet ist."""
    name = device() if callable(device) else device
    if not name:
        raise RuntimeError("keine Soundkarte gefunden (Rig aus?)")
    return name


# ---------------------------------------------------------------------------
class AlsaCapture:
    """Blocking ALSA capture from the IC-705 USB sound card.

    The sink receives PCM, the estimated time of its first sample, and
    whether it continues the last block without a capture interruption.

    On error or device disconnect, the thread restarts after a short
    cool-off — typical of USB hot-unplug scenarios in the field.
    """

    def __init__(
        self,
        sink: Callable[[bytes, float, bool], None],
        *,
        device: "str | Callable[[], str | None]" = "default",
        sample_rate: int = SAMPLE_RATE_HZ,
        period_frames: int = PERIOD_FRAMES,
    ) -> None:
        if not _ALSA_AVAILABLE:
            raise RuntimeError("pyalsaaudio is not installed on this system")
        self.sink = sink
        self.device = device
        self.sample_rate = sample_rate
        self.period_frames = period_frames
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="alsa-capture")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    # ------------------------------------------------------------------ inner
    def _run(self) -> None:
        backoff = 1.0
        # Wird das Rig abends ausgeschaltet, ist die Soundkarte stundenlang
        # weg. Dann genuegt eine Zeile am Anfang und alle zehn Minuten eine —
        # nicht eine alle zehn Sekunden (02.–10.10.2026: rund 70 000 Zeilen).
        fehler_seit = 0.0
        gemeldet_at = 0.0
        while not self._stop.is_set():
            try:
                geraet = _geraet(self.device)
                pcm = alsaaudio.PCM(  # type: ignore[union-attr]
                    type=alsaaudio.PCM_CAPTURE,  # type: ignore[union-attr]
                    mode=alsaaudio.PCM_NORMAL,  # type: ignore[union-attr]
                    device=geraet,
                    channels=CHANNELS,
                    rate=self.sample_rate,
                    format=alsaaudio.PCM_FORMAT_S16_LE,  # type: ignore[union-attr]
                    periodsize=self.period_frames,
                )
                if fehler_seit:
                    log.info("ALSA capture wieder da nach %.0f s: device=%s",
                             time.monotonic() - fehler_seit, geraet)
                else:
                    log.info("ALSA capture open device=%s rate=%d", geraet, self.sample_rate)
                fehler_seit = 0.0
                backoff = 1.0
                previous_end: float | None = None
                while not self._stop.is_set():
                    length, data = pcm.read()
                    if length <= 0:
                        if length < 0:  # ALSA xrun, even if the clock barely moved
                            previous_end = None
                        continue
                    # Completion times jitter with scheduling. Keep the UTC
                    # estimate for each slot anchor, but break continuity on
                    # a clock jump of more than half a nominal ALSA period.
                    now = time.time()
                    chunk_start = now - length / self.sample_rate
                    continuous = (
                        previous_end is not None
                        and abs(chunk_start - previous_end) <= self.period_frames / (2 * self.sample_rate)
                    )
                    try:
                        self.sink(data, chunk_start, continuous)
                        previous_end = now
                    except Exception:
                        previous_end = None
                        log.exception("capture sink raised")
                pcm.close()
            except Exception as exc:
                jetzt = time.monotonic()
                if not fehler_seit:
                    fehler_seit = jetzt
                if jetzt - gemeldet_at >= 600.0 or gemeldet_at == 0.0:
                    gemeldet_at = jetzt
                    log.warning("ALSA capture failed: %s — warte auf das Geraet "
                                "(neuer Versuch spaetestens alle 10 s)", exc)
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 10.0)


# ---------------------------------------------------------------------------
class AlsaPlayback:
    """Blocking ALSA playback for TX.

    Use :meth:`play` from a thread-pool executor — it blocks until the
    last sample has been handed to the kernel. The PTT toggle is the
    caller's job (the orchestrator wraps this with rig.set_ptt true/false).
    """

    def __init__(
        self,
        *,
        device: "str | Callable[[], str | None]" = "default",
        sample_rate: int = SAMPLE_RATE_HZ,
        period_frames: int = PERIOD_FRAMES,
    ) -> None:
        if not _ALSA_AVAILABLE:
            raise RuntimeError("pyalsaaudio is not installed on this system")
        self.device = device
        self.sample_rate = sample_rate
        self.period_frames = period_frames

    def play(self, pcm_s16le: bytes) -> None:
        out = alsaaudio.PCM(  # type: ignore[union-attr]
            type=alsaaudio.PCM_PLAYBACK,  # type: ignore[union-attr]
            mode=alsaaudio.PCM_NORMAL,  # type: ignore[union-attr]
            device=_geraet(self.device),
            channels=CHANNELS,
            rate=self.sample_rate,
            format=alsaaudio.PCM_FORMAT_S16_LE,  # type: ignore[union-attr]
            periodsize=self.period_frames,
        )
        # Write in chunks of period_frames * 2 bytes
        chunk_size = self.period_frames * 2
        try:
            for i in range(0, len(pcm_s16le), chunk_size):
                out.write(pcm_s16le[i : i + chunk_size])
        finally:
            out.close()
