"""Async TCP client for Hamlib's ``rigctld``.

Wire-compatible with both:
* the production ``rigctld -m 3085 -r /dev/serial/by-id/usb-Icom_Inc._IC-705-…``
* the in-process :class:`tests.mocks.mock_rigctld.MockRigctld`

The protocol is line-oriented text. Each command is one line; responses
either start with the requested value (for getters) or ``RPRT N``
(error code, 0 = OK). We expose just the commands the state machine /
guards need today.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass

log = logging.getLogger(__name__)


class RigctldError(RuntimeError):
    pass


@dataclass(slots=True)
class RigSnapshot:
    """All the values we typically poll every status tick.

    Each field is optional — when Hamlib (or the rig) doesn't support
    the level we leave it ``None`` rather than crash the snapshot.
    """

    freq_hz: int | None = None
    mode: str | None = None
    bandwidth_hz: int | None = None
    ptt: bool | None = None
    swr: float | None = None
    rfpower_norm: float | None = None    # TX power *setting* (0..1)
    rfpower_meter: float | None = None   # actual output (TX only)
    s_meter_db: int | None = None        # S-meter, RX only, in dB rel
    alc: float | None = None             # 0..1 — should be 0 for FT8
    af_gain: float | None = None         # speaker/headphone (0..1)
    rf_gain: float | None = None         # RX RF gain (0..1)
    nr_level: float | None = None        # noise reduction strength (0..1)
    preamp_on: bool | None = None
    att_on: bool | None = None
    nb_on: bool | None = None            # noise blanker
    # 2026-09-28: Ob NR AN ist, stand nirgends — nr_level ist nur die Staerke
    # und steht auch bei ausgeschalteter Unterdrueckung auf einem Wert. So
    # blieb unbemerkt, dass NR und NB den Empfang auf ein Zehntel drueckten.
    nr_on: bool | None = None            # noise reduction
    anf_on: bool | None = None           # automatic notch
    att_db: int | None = None            # attenuator, 0 = aus
    # 2026-09-29: weitere Einstellungen, die am Frontpanel den FT8-Betrieb
    # verderben koennen (s. orchestrator._RIG_REGELN).
    mn_on: bool | None = None            # manuelle Notch
    rit_on: bool | None = None
    xit_on: bool | None = None           # Delta-TX
    tuner_on: bool | None = None
    comp_on: bool | None = None
    vox_on: bool | None = None
    pbt_in: float | None = None          # 0..1, Mitte ~0.502
    pbt_out: float | None = None
    usb_af: float | None = None          # USB-Audiopegel zum Decoder
    sql: float | None = None             # Rauschsperre, 0 = offen
    agc_zeit_s: float | None = None      # AGC-Zeitkonstante der Stufe, 0 = AGC aus
    # 2026-10-06: Versorgung. Am 02.10. fiel das Rig am Ende einer Aussendung
    # schlagartig aus (Netzteil), und nichts war aufgezeichnet. Hamlib liefert
    # beim IC-7300 Volt und Ampere (ic7300.c, Eichtabelle bis 16 V / 25 A).
    vd_v: float | None = None            # Versorgungsspannung am Geraet
    id_a: float | None = None            # Drainstrom der Endstufe (nur TX)
    agc_mode: str | None = None          # OFF | SLOW | MEDIUM | FAST | AUTO
    vfo: str | None = None               # VFOA | VFOB | MEM …
    split_on: bool | None = None
    battery_v: float | None = None
    internal_temp_c: float | None = None


class RigctldClient:
    """One client = one persistent TCP connection.

    Re-connects on demand if the socket drops. Safe to use from a single
    asyncio task; concurrent use needs its own lock.
    """

    def __init__(self, host: str = "127.0.0.1", port: int = 4532, timeout: float = 2.0) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ socket lifecycle
    async def connect(self) -> None:
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), timeout=self.timeout
        )

    async def close(self) -> None:
        writer = self._writer
        self._reader = self._writer = None
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def _ensure_connected(self) -> None:
        if self._writer is None or self._writer.is_closing():
            await self.connect()

    async def _send(self, line: str) -> str:
        if "\r" in line or "\n" in line:
            raise ValueError("rigctld command must be a single line")
        await self._ensure_connected()
        assert self._writer is not None and self._reader is not None
        try:
            self._writer.write((line + "\n").encode("ascii"))
            await self._writer.drain()
            resp = await asyncio.wait_for(self._reader.readline(), timeout=self.timeout)
        except (asyncio.CancelledError, TimeoutError, OSError):
            # Critical: if we time out mid-response, the rigctld reply may
            # arrive later and pollute the buffer — every subsequent _send
            # would then read the WRONG line (response misalignment).
            # Drop the socket so the next _send rebuilds a clean stream.
            await self.close()
            raise
        if not resp:
            # Leere Antwort = rigctld hat die Verbindung geschlossen. Bis
            # 2026-11-14 kam das als "" zurueck, und die Setter fuer Level,
            # Funktionen, AGC und Split werteten "" als Erfolg: Im Log stand
            # "zurueckgestellt", gesetzt war nichts.
            await self.close()
            raise ConnectionError("rigctld hat die Verbindung geschlossen")
        return resp.decode("ascii", errors="replace").rstrip("\r\n")

    @staticmethod
    def _ja_nein(line: str, was: str) -> bool:
        """"1"/"0" lesen. Eine Fehlerantwort ("RPRT -11") ist weder noch.

        Bis 2026-11-14 galt alles ausser "1" als aus. Ein rigctld, das die
        PTT-Abfrage mit einem Fehler beantwortete, sah damit aus wie "PTT
        aus", und der PTT-Stuck-Waechter stellte seinen Timer zurueck.
        """
        wert = line.strip()
        if wert in ("0", "1"):
            return wert == "1"
        raise RuntimeError(f"{was}: {wert or 'keine Antwort'}")

    # ------------------------------------------------------------------ getters
    async def get_freq(self) -> int:
        async with self._lock:
            line = await self._send("f")
        return int(line)

    async def get_mode(self) -> tuple[str, int]:
        async with self._lock:
            mode = await self._send("m")
            if mode.startswith("RPRT"):
                raise RigctldError(f"get mode failed: {mode}")
            assert self._reader is not None
            try:
                width = await asyncio.wait_for(self._reader.readline(), timeout=self.timeout)
            except (asyncio.CancelledError, TimeoutError, OSError):
                # Same hazard as in _send: a late width-line on the socket
                # would shift every subsequent read. Drop the socket.
                await self.close()
                raise
        return mode, int(width.decode().rstrip())

    async def get_ptt(self) -> bool:
        async with self._lock:
            line = await self._send("t")
        return self._ja_nein(line, "t")

    async def get_level(self, name: str) -> float:
        async with self._lock:
            line = await self._send(f"l {name}")
        return float(line)

    async def get_battery_v(self) -> float | None:
        """Versorgungsspannung des Rigs ueber das hamlib-Level VD_METER, in Volt.

        Bis 2026-11-14 fragte das "VOLTSEN" ab. Dieses Level kennt hamlib
        nicht (rigctld antwortet RPRT -1), der Wert war also immer None und
        der battery_guard konnte auf keinem Geraet ausloesen. VD_METER fuehren
        IC-705, IC-7300 und IC-7300MK2 (``rigctl --dump-caps``, hamlib 4.7.2);
        am MK2 gelesen: 13,87 V. Im Akkubetrieb des IC-705 ist das die
        Akkuspannung. FT-817/818 haben kein Spannungslevel, dort bleibt None.
        """
        try:
            return await self.get_level("VD_METER")
        except Exception:
            return None

    async def snapshot(self) -> RigSnapshot:
        """One round of all values we routinely care about.

        Each value is fetched individually but inside the same TCP session
        for cheaper latency. Errors are absorbed — the snapshot returns
        whatever it could collect, the rest stays ``None``.
        """
        snap = RigSnapshot()
        # freq
        try:
            snap.freq_hz = await self.get_freq()
        except Exception as exc:
            log.debug("get_freq failed: %s", exc)
        # mode + filter bandwidth
        try:
            mode, bw = await self.get_mode()
            snap.mode = mode
            snap.bandwidth_hz = bw
        except Exception as exc:
            log.debug("get_mode failed: %s", exc)
        # ptt
        try:
            snap.ptt = await self.get_ptt()
        except Exception as exc:
            log.debug("get_ptt failed: %s", exc)
        # swr — rig may not always report; only meaningful during TX
        try:
            snap.swr = await self.get_level("SWR")
        except Exception:
            pass
        # RFPOWER setting
        try:
            snap.rfpower_norm = await self.get_level("RFPOWER")
        except Exception:
            pass
        # Extra levels — wrapped individually so a single missing one
        # doesn't drop the whole snapshot
        for attr, level_name, cast in (
            ("rfpower_meter", "RFPOWER_METER", float),
            ("s_meter_db",    "STRENGTH",     int),
            ("alc",           "ALC",          float),
            ("af_gain",       "AF",           float),
            ("rf_gain",       "RF",           float),
            ("nr_level",      "NR",           float),
            ("att_db",        "ATT",          int),
            ("pbt_in",        "PBT_IN",       float),
            ("pbt_out",       "PBT_OUT",      float),
            ("usb_af",        "USB_AF",       float),
            ("sql",           "SQL",          float),
            ("agc_zeit_s",    "AGC_TIME",     float),
            ("vd_v",          "VD_METER",     float),
            ("id_a",          "ID_METER",     float),
        ):
            try:
                setattr(snap, attr, cast(await self.get_level(level_name)))
            except Exception:
                pass
        # Vorverstaerker und Abschwaecher sind in hamlib Level (dB), keine
        # Funktionen: ``u PREAMP`` und ``u ATT`` liefern RPRT -1, und bis
        # 2026-11-14 zeigte die Oberflaeche deshalb beide immer als "aus".
        for attr, level_name in (("preamp_on", "PREAMP"), ("att_on", "ATT")):
            try:
                setattr(snap, attr, (await self.get_level(level_name)) > 0)
            except Exception:
                pass
        # On/off functions (Hamlib: ``u <name>`` returns 0/1)
        for attr, func_name in (
            ("nb_on",     "NB"),
            ("nr_on",     "NR"),
            ("anf_on",    "ANF"),
            ("mn_on",     "MN"),
            ("rit_on",    "RIT"),
            ("xit_on",    "XIT"),
            ("tuner_on",  "TUNER"),
            ("comp_on",   "COMP"),
            ("vox_on",    "VOX"),
        ):
            try:
                setattr(snap, attr, await self.get_func(func_name))
            except Exception:
                pass
        # AGC mode + VFO + Split
        try:
            snap.agc_mode = await self.get_agc_mode()
        except Exception:
            pass
        try:
            snap.vfo = await self.get_vfo()
        except Exception:
            pass
        try:
            snap.split_on = await self.get_split()
        except Exception:
            pass
        try:
            snap.battery_v = await self.get_battery_v()
        except Exception:
            pass
        return snap

    # ------------------------------------------------------------------ extra getters
    async def get_func(self, name: str) -> bool:
        async with self._lock:
            line = await self._send(f"u {name}")
        return self._ja_nein(line, f"u {name}")

    async def set_level(self, name: str, value: float) -> None:
        async with self._lock:
            line = await self._send(f"L {name} {value:.6f}")
        if line.strip() not in ("RPRT 0", ""):
            raise RuntimeError(f"L {name}: {line.strip()}")

    async def set_split_aus(self) -> None:
        async with self._lock:
            line = await self._send("S 0 VFOA")
        if line.strip() not in ("RPRT 0", ""):
            raise RuntimeError(f"S 0: {line.strip()}")

    async def set_func(self, name: str, on: bool) -> None:
        async with self._lock:
            line = await self._send(f"U {name} {1 if on else 0}")
        if line.strip() not in ("RPRT 0", ""):
            raise RuntimeError(f"U {name}: {line.strip()}")

    async def get_agc_mode(self) -> str | None:
        # Hamlib 'l AGC' returns numeric — we map back to strings
        async with self._lock:
            line = await self._send("l AGC")
        try:
            v = int(float(line))
        except ValueError:
            return None
        # hamlib ``enum agc_level_e`` (rig.h). Bis 2026-10-10 standen hier
        # 3=MEDIUM und 4=SLOW — vertauscht gegenueber hamlib (3=SLOW,
        # 4=USER, 5=MEDIUM); aufgefallen ist es nie, weil niemand den Wert las.
        return {0: "OFF", 1: "SUPERFAST", 2: "FAST", 3: "SLOW",
                4: "USER", 5: "MEDIUM", 6: "AUTO"}.get(v)

    async def set_agc(self, hamlib_wert: int) -> None:
        async with self._lock:
            line = await self._send(f"L AGC {int(hamlib_wert)}")
        if line.strip() not in ("RPRT 0", ""):
            raise RuntimeError(f"L AGC: {line.strip()}")

    async def get_vfo(self) -> str | None:
        async with self._lock:
            line = await self._send("v")
        return line.strip() or None

    async def get_split(self) -> bool | None:
        # Split-Zustand und TX-VFO koennen auf einer oder zwei Zeilen stehen.
        # In beiden Faellen alles lesen, damit die naechste Antwort synchron bleibt.
        async with self._lock:
            line = await self._send("s")
            if line in ("RPRT -4", "RPRT -11"):  # Hamlib: fehlt im Backend
                return None
            state, *tx_vfo = line.split(maxsplit=1)
            split = self._ja_nein(state, "get split")
            if tx_vfo:
                return split
            assert self._reader is not None
            try:
                vfo = await asyncio.wait_for(self._reader.readline(), timeout=self.timeout)
                if not vfo:
                    raise ConnectionError("rigctld closed during get split")
            except (asyncio.CancelledError, TimeoutError, OSError):
                await self.close()
                raise
        return split

    # ------------------------------------------------------------------ setters
    async def set_freq(self, hz: int) -> None:
        async with self._lock:
            resp = await self._send(f"F {hz}")
        _check_rprt(resp)

    async def set_mode(self, mode: str, bandwidth_hz: int = 2700) -> None:
        async with self._lock:
            resp = await self._send(f"M {mode} {bandwidth_hz}")
        _check_rprt(resp)

    async def set_ptt(self, on: bool, *, freigabe: Callable[[], bool] | None = None) -> bool:
        async with self._lock:
            if on and freigabe is not None:
                # Stop kann waehrend des Wartens auf den CAT-Socket eingetroffen sein.
                await self._ensure_connected()
                if not freigabe():
                    return False
            resp = await self._send(f"T {1 if on else 0}")
        _check_rprt(resp)
        return True

    async def set_rfpower(self, norm: float) -> None:
        norm = max(0.0, min(1.0, norm))
        async with self._lock:
            resp = await self._send(f"L RFPOWER {norm:.3f}")
        _check_rprt(resp)


def _check_rprt(line: str) -> None:
    if not line.startswith("RPRT"):
        raise RigctldError(f"unexpected response: {line!r}")
    parts = line.split()
    if len(parts) >= 2 and parts[1] != "0":
        raise RigctldError(f"command failed: {line}")
