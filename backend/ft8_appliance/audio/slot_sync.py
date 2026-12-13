"""Phase-locked audio slot extractor.

Implements ``architecture.md`` §8.1: the system clock (GPS-disciplined
via chrony) is the master; ALSA's sample stream is the slave.

The public surface is :class:`SlotBuffer`:

* :meth:`feed` appends incoming PCM frames (S16LE mono 12 kHz) with the
  POSIX timestamp at which the *first* sample of the chunk was captured
* :meth:`extract_slot` returns *exactly* ``SAMPLES_PER_SLOT`` samples
  whose POSIX-timestamps span ``[slot_start, slot_start + 15)``, with
  the *actual* number of samples that fell inside the slot logged so
  the orchestrator can surface drift to the guards.

Drift accumulates *only inside one slot* — the next slot picks a fresh
anchor and we never let an old offset leak forward.

For the *ALSA-less* dev workflow there is also a sync-style helper that
takes a pre-aligned bytes blob and returns it unchanged; the
orchestrator on the dev machine uses that against WAV files. The Pi
gets the real :class:`SlotBuffer`.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass

from .alsa_io import PERIOD_FRAMES

SAMPLE_RATE_HZ = 12_000
SLOT_SECONDS = 15
SAMPLES_PER_SLOT = SAMPLE_RATE_HZ * SLOT_SECONDS  # 180 000 (FT8)
# FT4-Spec: 7.5s Slot, 90000 samples @ 12 kHz. Audit F6 v0.4.0 —
# SlotBuffer.extract_slot kann beide Window-Groessen ueber das
# slot_seconds-Argument liefern, die Konstanten hier sind Default
# (FT8) und Convenience.
FT4_SLOT_SECONDS = 7.5
FT4_SAMPLES_PER_SLOT = int(SAMPLE_RATE_HZ * FT4_SLOT_SECONDS)  # 90 000
BYTES_PER_SAMPLE = 2  # int16

# Tatsaechliche On-Air-TX-Dauer je Mode (liegt am Slot-ANFANG; der Rest des
# Slots ist stille Lücke). Wird an extract_slot als signal_seconds gegeben:
# ein Zero-Pad am Slot-ENDE ist nur dann ein echtes Problem, wenn es VOR
# signal_seconds reicht (= Signal abgeschnitten). FT8: 79 Sym × 0.16 s,
# FT4: 105 Sym × 0.048 s. (Sebastian 2026-06-11 — FT4-Log-Spam abstellen.)
FT8_TX_SECONDS = 12.64
FT4_TX_SECONDS = 5.04

log = logging.getLogger(__name__)


@dataclass(slots=True)
class SlotExtraction:
    """Result of one :meth:`SlotBuffer.extract_slot` call."""

    pcm_s16le: bytes              # exactly SAMPLES_PER_SLOT * 2 bytes
    requested_start_posix: float  # slot boundary we asked for
    anchor_posix: float           # POSIX timestamp of the first emitted sample
    actual_samples: int           # how many real samples we found (rest zero-padded)
    drift_samples: int            # actual − expected (can be negative)

    @property
    def drift_ms(self) -> float:
        return 1000.0 * self.drift_samples / SAMPLE_RATE_HZ


@dataclass(slots=True)
class _Chunk:
    posix_start: float
    pcm: bytes  # one or more samples, S16LE mono
    continuous: bool


def _catch_up(chunks: list[_Chunk], index: int, lag: int) -> int:
    """Last block of a short ALSA backlog, or -1 for an unconfirmed gap."""
    first = chunks[index]
    # MK2 buffers four periods. Require full blocks, a shrinking backlog
    # and a return within 1/8 period (~11 ms) of the pre-stall clock.
    if lag > 3 * PERIOD_FRAMES or len(first.pcm) != PERIOD_FRAMES * BYTES_PER_SAMPLE:
        return -1
    expected = first.posix_start - lag / SAMPLE_RATE_HZ
    for j in range(index + 1, min(index + 4, len(chunks))):
        block = chunks[j]
        if (not block.continuous or len(block.pcm) != len(first.pcm)
                or block.posix_start < chunks[j - 1].posix_start):
            break
        expected += PERIOD_FRAMES / SAMPLE_RATE_HZ
        remaining = round((block.posix_start - expected) * SAMPLE_RATE_HZ)
        if abs(remaining) <= PERIOD_FRAMES // 8:
            return j
        if remaining < 0 or remaining >= lag:
            break
        lag = remaining
    return -1


class SlotBuffer:
    """Append-only ring of timestamped PCM chunks.

    Memory is bounded by :attr:`max_age_s` — anything older than
    ``now - max_age_s`` is discarded on every feed. The default
    (35 s) keeps two slot's worth of history, plenty for retro-
    extraction or recovery.
    """

    def __init__(self, max_age_s: float = 35.0) -> None:
        self._chunks: deque[_Chunk] = deque()
        self.max_age_s = max_age_s
        # Der Aufnahme-Thread haengt an und kuerzt, die Ereignisschleife
        # liest. Ohne Sperre warf die Iteration bis 2026-11-14 gelegentlich
        # "deque mutated during iteration", und der Slot lieferte keine
        # Decodes (im Stresstest 13 von 116 886 Auszuegen).
        self._lock = threading.Lock()

    def _schnappschuss(self) -> list[_Chunk]:
        with self._lock:
            return list(self._chunks)

    # ------------------------------------------------------------------ ingest
    def feed(self, chunk_pcm: bytes, posix_start: float, continuous: bool = False) -> None:
        """Only ALSA can assert continuity. Other sources keep exact timestamps."""
        if len(chunk_pcm) % BYTES_PER_SAMPLE != 0:
            raise ValueError("chunk size must be a multiple of 2 (S16LE)")
        if not chunk_pcm:
            return
        with self._lock:
            self._chunks.append(_Chunk(posix_start, chunk_pcm, continuous))
            self._prune(posix_start)

    def _prune(self, now_posix: float) -> None:
        cutoff = now_posix - self.max_age_s
        while self._chunks:
            head = self._chunks[0]
            # chunk end timestamp
            end = head.posix_start + (len(head.pcm) // BYTES_PER_SAMPLE) / SAMPLE_RATE_HZ
            if end < cutoff:
                self._chunks.popleft()
            else:
                break

    # ------------------------------------------------------------------ extract
    def extract_slot(
        self,
        slot_start_posix: float,
        slot_seconds: float = SLOT_SECONDS,
        signal_seconds: float | None = None,
    ) -> SlotExtraction:
        """Cut a ``slot_seconds``-window starting at *slot_start_posix*.

        Anchor each slot and each new capture run to the system clock.
        Within a run, sample counts determine the spacing of ALSA blocks.
        Missing samples stay zero at the gap. Overlapping chunks contribute
        only the samples beyond those already copied.
        """
        target_samples = int(round(slot_seconds * SAMPLE_RATE_HZ))
        signal_samples = (round(signal_seconds * SAMPLE_RATE_HZ)
                          if signal_seconds is not None else target_samples)
        signal_samples = min(signal_samples, target_samples)
        out = bytearray(target_samples * BYTES_PER_SAMPLE)
        out_samples = 0
        signal_covered = 0
        cursor = 0
        anchor_posix = slot_start_posix

        chunks = self._schnappschuss()
        previous_end: int | None = None
        clock_end: int | None = None
        catch_up_end = -1
        for i, chunk in enumerate(chunks):
            position = round((chunk.posix_start - slot_start_posix) * SAMPLE_RATE_HZ)
            length = len(chunk.pcm) // BYTES_PER_SAMPLE
            continuous = chunk.continuous
            next_clock_end = position + length
            if continuous and clock_end is not None:
                delta = position - clock_end
                if i > catch_up_end and delta > PERIOD_FRAMES // 2:
                    catch_up_end = _catch_up(chunks, i, delta)
                if i <= catch_up_end:
                    # Correct the anchor too if the burst crosses a slot.
                    position = clock_end
                    if i < catch_up_end:
                        next_clock_end = position + length
                elif abs(delta) > PERIOD_FRAMES // 2:
                    continuous = False
            clock_end = next_clock_end
            # Use a fresh UTC estimate up to the slot boundary. Once a block
            # intersects the slot, read latency must not insert or drop PCM.
            if (continuous and previous_end is not None
                    and (previous_end >= 0 or position + length > 0)):
                position = previous_end
            previous_end = position + length
            start = max(position, cursor)
            end = min(previous_end, target_samples)
            if start >= target_samples:
                break
            if end <= start:
                continue
            begin_byte = (start - position) * BYTES_PER_SAMPLE
            out[start * BYTES_PER_SAMPLE:end * BYTES_PER_SAMPLE] = (
                chunk.pcm[begin_byte:(end - position) * BYTES_PER_SAMPLE]
            )
            if out_samples == 0:
                anchor_posix = slot_start_posix + start / SAMPLE_RATE_HZ
            out_samples += end - start
            signal_covered += max(0, min(end, signal_samples) - start)
            cursor = end

        missing = target_samples - out_samples
        if missing > 0:
            into_signal = signal_covered < signal_samples
            # Gar kein Ton im ganzen Slot heisst: keine Soundkarte, das Rig
            # ist aus. Dann genuegt eine Zeile alle zehn Minuten — in der
            # Nacht zum 11.10.2026 waren es 2553.
            melden = log.warning if into_signal else log.debug
            if out_samples == 0:
                jetzt = time.monotonic()
                if jetzt - getattr(self, "_leer_gemeldet_at", -1e9) < 600.0:
                    melden = log.debug
                else:
                    self._leer_gemeldet_at = jetzt
            melden(
                "slot %s: short by %d samples (%.1f ms), zero-padded%s",
                slot_start_posix,
                missing,
                1000.0 * missing / SAMPLE_RATE_HZ,
                "" if into_signal else " (stille Lücke — harmlos)",
            )

        drift = out_samples - target_samples
        return SlotExtraction(
            pcm_s16le=bytes(out),
            requested_start_posix=slot_start_posix,
            anchor_posix=anchor_posix,
            actual_samples=out_samples,
            drift_samples=drift,
        )

    # ------------------------------------------------------------------ introspection
    def __len__(self) -> int:
        return sum(len(c.pcm) // BYTES_PER_SAMPLE for c in self._schnappschuss())

    def samples_buffered(self) -> int:
        return len(self)

    def rms_dbfs_recent(self, samples: int = 3000) -> float | None:
        """RMS-Pegel der letzten *samples* aufgenommenen Audio-Samples.

        Hintergrund: Hamlib's STRENGTH ist beim IC-7300 in PKTUSB nicht
        zuverlässig (liefert konstant 0/-54). Stattdessen leiten wir
        einen "RX-Pegel" direkt aus dem Audio-Stream ab — das ist eh
        was wir hören und es zappelt mit echter Signal-Aktivität.

        Default 3000 Samples = 250 ms bei 12 kHz. Lang genug für ein
        FT8-Symbol (162 ms je 79-Symbol-Frame bei 6.25 baud), kurz
        genug für lebendige Bewegung im UI.

        Returns:
            dBFS-Wert (negativ, 0 = Full-Scale int16) oder None wenn
            weniger als 100 Samples im Buffer (Service gerade gebootet).
        """
        import math
        import struct

        # Sammle die letzten *samples* aus dem Chunk-Deque (rückwärts).
        needed = samples
        parts: list[bytes] = []
        for chunk in reversed(self._schnappschuss()):
            if needed <= 0:
                break
            chunk_samples = len(chunk.pcm) // BYTES_PER_SAMPLE
            if chunk_samples <= needed:
                parts.append(chunk.pcm)
                needed -= chunk_samples
            else:
                take_bytes = needed * BYTES_PER_SAMPLE
                parts.append(chunk.pcm[-take_bytes:])
                needed = 0

        if not parts:
            return None

        audio = b"".join(reversed(parts))
        n = len(audio) // BYTES_PER_SAMPLE
        if n < 100:
            return None

        # Decode int16 samples, accumulate sum-of-squares.
        samples_arr = struct.unpack(f"<{n}h", audio)
        sumsq = sum(s * s for s in samples_arr)
        rms = math.sqrt(sumsq / n)

        if rms < 1.0:
            # Effektive Stille — vermeide log10(0).
            return -120.0
        return 20.0 * math.log10(rms / 32767.0)
