"""The runtime orchestrator — the glue between hardware, decoder and state machine.

One :class:`Orchestrator` instance is the long-lived heart of the
appliance. It owns:

* the :class:`StateMachine` instance
* a :class:`RigctldClient` connected to (real or mock) ``rigctld``
* a :class:`GpsdClient` consuming the gpsd stream
* a :class:`SlotClock` driving the 15-second cycle
* a *decode source* — abstract callable that yields the current slot's
  decodes (real implementation uses ALSA + ft8_lib; tests use a list
  of canned decodes)
* an outgoing event bus for SSE consumers (web layer subscribes)

The orchestrator never touches HTTP — that lives in the web layer,
which holds a reference to the orchestrator and reads/writes through
the public methods.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import os
import re
import random
import socket
import typing

import sdnotify
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, overload

from sqlalchemy import func, select

from .. import i18n as _i18n
from .._version import __version__ as _app_version
from ..config.models import _RIG_TABLE, RIG_COMPUTED_FIELDS, RigProfil
from ..config import AppConfig, OperatorConfig


def _t(key: str, **params: object) -> str:
    """Localize a backend-generated push string in the configured default
    language (ntfy goes to the phone — no browser request to read ?lang=)."""
    return _i18n.translate(key, _i18n.default_lang(), **params)


@overload
def _as_utc(dt: datetime) -> datetime: ...
@overload
def _as_utc(dt: None) -> None: ...
def _as_utc(dt: "datetime | None") -> "datetime | None":
    """SQLite speichert ``DateTime(timezone=True)`` tz-NAIV zurueck. Subtrahiert
    man so einen Wert von ``datetime.now(UTC)`` (aware), wirft Python
    "can't subtract offset-naive and offset-aware datetimes". Naive Werte
    deshalb als UTC interpretieren. (Sebastian 2026-06-02: genau das hat die
    QRZ- + ClubLog-Drain-Loops jeden Zyklus crashen lassen → Uploads standen
    seit ~21. Mai still, Backlog lief auf.)"""
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt
from ..db import repository, session_scope
from ..db.models import Blacklist as DbBlacklist
from ..db.models import CallReputation as DbCallReputation
from ..db.models import Decode as DbDecode
from ..db.models import DxpeditionSchedule as DbDxpeditionSchedule
from ..db.models import FreqReputation as DbFreqReputation
from ..db.models import PickAttempt as DbPickAttempt
from ..db.models import Qso
from ..db.models import Watchlist as DbWatchlist
from ..gps import GpsdClient, GpsSnapshot
from ..rig import RigctldClient, RigSnapshot
from ..statemachine import (
    Action,
    DecodedMsg,
    GuardLimits,
    HardwareState,
    MachineContext,
    State,
    StateMachine,
)
from ..integrations import (
    BlitzortungClient,
    CtyDat,
    DxClusterClient,
    HamQslClient,
    HamQthClient,
    NtfyClient,
    PskReporterClient,
    QrzClient,
)
from ..integrations.mf_lookup import get_mf_lookup
from ..integrations.psk_bandaktivitaet import ModusMeldungen, modus_meldungen
from ..util.propagation import _BAND_TO_HAMQSL_BUCKET as HAMQSL_BANDGRUPPE


# Endstufenstrom, unter dem sicher empfangen und ueber dem sicher gesendet
# wird; dazwischen liegt der Uebergang.
VERSORGUNG_RX_MAX_A = 1.0
VERSORGUNG_TX_MIN_A = 3.0


def versorgung_passt(senden: bool, id_a: float | None) -> bool:
    """Passt der Endstufenstrom zum gemeldeten Zustand? Ohne Strom: ja."""
    if id_a is None:
        return True
    return id_a >= VERSORGUNG_TX_MIN_A if senden else id_a <= VERSORGUNG_RX_MAX_A


def _arm_aus_block(block: int, salz: str = "") -> bool:
    """Welcher A/B-Arm gilt in diesem Zeitblock?

    Bewusst deterministisch statt gewuerfelt. Mit ``random.random()`` war
    die Zuordnung nach einem Neustart verloren: Zu einem QSO von gestern
    liess sich nicht mehr sagen, in welchem Arm es entstanden ist. Aus dem
    Blockindex abgeleitet ist jeder Zeitpunkt nachtraeglich seinem Arm
    zuzuordnen — auch rueckwirkend fuer Daten von vor dem letzten Neustart.

    Nebenbei wird der A/B-Test davon reproduzierbar; an der globalen
    Zufallsquelle hing er davon ab, was sonst noch im Prozess wuerfelt.

    Das *salz* trennt mehrere gleichzeitig laufende A/B-Tests. Ohne es
    bekaemen zwei Tests in jedem Block denselben Arm; ihre Effekte waeren
    dann nicht mehr voneinander zu loesen. Der leere Default liefert
    weiter genau den Hash von vorher, damit der laufende Fernziel-Test
    seine Zuordnung behaelt.
    """
    ziffer = hashlib.sha256((salz + str(block)).encode("ascii")).digest()[0]
    return ziffer & 1 == 1


def _kontroll_block(block: int, anteil: float) -> bool:
    """Ist dieser Zeitblock ein Kontrollblock (ohne Lohnt-sich-Gates)?

    Wie ``_arm_aus_block`` deterministisch aus dem Blockindex, mit eigenem
    Salz — sonst liefe die Kontrolle im Gleichschritt mit einem der A/B-
    Tests und ihre Effekte waeren nicht zu trennen. Der *anteil* ist der
    Zeitanteil der Kontrolle (0.1 = jeder zehnte Block im Mittel); 0
    schaltet sie ab. Ein Byte des Hashes gegen anteil*256 verglichen ist
    auf 1/256 genau, das reicht.
    """
    if anteil <= 0.0:
        return False
    ziffer = hashlib.sha256(("kontrolle" + str(block)).encode("ascii")).digest()[0]
    return ziffer < anteil * 256.0


# Frontpanel-Einstellungen, die den FT8-Betrieb verderben (2026-09-28/29).
# Anlass: Am 28.09. drueckten NR und NB, am Geraet eingeschaltet, die Decodes
# auf ein Zehntel; wie sich danach zeigte, war der Empfang schon seit etwa
# 14.09. gedrosselt. Keine Anzeige schlug an, weil der Audiopegel gleich blieb.
#
# Je Zeile: Schluessel, Anzeige in der Meldung, Pruefung am Rig-Snapshot,
# Korrektur. Korrektur None = nur melden (dort kann ein Eingriff gewollt sein,
# oder Zurueckstellen waere heikel). Werte, die das Rig nicht liefert (None),
# loesen nie etwas aus.
_PBT_MITTE = 128 / 255


def _verschoben(v) -> bool:
    return v is not None and abs(v - _PBT_MITTE) > 0.03


_RIG_REGELN: tuple = (
    ("NR",    "Rauschunterdrueckung (NR)",   lambda s: getattr(s, "nr_on", None) is True,  ("func", "NR")),
    ("NB",    "Stoeraustaster (NB)",         lambda s: getattr(s, "nb_on", None) is True,  ("func", "NB")),
    ("ANF",   "Auto-Notch (ANF)",            lambda s: getattr(s, "anf_on", None) is True, ("func", "ANF")),
    ("MN",    "manuelle Notch",              lambda s: getattr(s, "mn_on", None) is True,  ("func", "MN")),
    ("RIT",   "RIT",                         lambda s: getattr(s, "rit_on", None) is True, ("func", "RIT")),
    ("XIT",   "Delta-TX (XIT)",              lambda s: getattr(s, "xit_on", None) is True, ("func", "XIT")),
    # Split: Die Aussendung ginge auf VFO B — im Zweifel auf ein Band, das die
    # Lizenzklasse nicht abdeckt.
    ("SPLIT", "Split",                       lambda s: getattr(s, "split_on", None) is True, ("split",)),
    ("RF",    "HF-Verstaerkung zurueckgedreht",
     lambda s: getattr(s, "rf_gain", None) is not None and s.rf_gain < 0.99,  ("level", "RF", 1.0)),
    ("PBT",   "Passband-Verschiebung (PBT)",
     lambda s: _verschoben(getattr(s, "pbt_in", None)) or _verschoben(getattr(s, "pbt_out", None)),
     ("pbt",)),
    ("ATT",   "Daempfungsglied (ATT)",
     lambda s: getattr(s, "att_db", None) is not None and s.att_db > 0,  ("level", "ATT", 0)),
    # Tuner: Soll kommt aus operating.rig_tuner_soll (an/aus/egal), s.
    # _rig_abweichungen und _empfang_aus; die Pruefung hier gilt fuer "an".
    # VOX wird seit 2026-10-10 abgeschaltet statt nur gemeldet.
    ("TUNER", "Antennentuner aus",           lambda s: getattr(s, "tuner_on", None) is False,
     ("func_an", "TUNER")),
    ("COMP",  "Kompressor",                  lambda s: getattr(s, "comp_on", None) is True,
     ("func", "COMP")),
    ("VOX",   "VOX",                         lambda s: getattr(s, "vox_on", None) is True,
     ("func", "VOX")),
    ("USB_AF", "USB-Audiopegel verstellt",
     lambda s: getattr(s, "usb_af", None) is not None and abs(s.usb_af - 0.5) > 0.1,
     ("level", "USB_AF", 0.5)),
    # Rauschsperre: Der Knopf am IC-7300 ist ab Werk mit der HF-Verstaerkung
    # gekoppelt (links RF, rechts SQL). Eine geschlossene Sperre nimmt dem
    # Decoder schwache Signale oder alles — wieder ohne dass ein Pegel anschlaegt.
    ("SQL",   "Rauschsperre (SQL)",
     lambda s: getattr(s, "sql", None) is not None and s.sql > 0.05, ("level", "SQL", 0.0)),
    # AGC langsam (2026-10-14, Messplan "agc_vergleich"): 891 Decodes je
    # Block gegen 722 bei schnell (z = +2,06) und 471 ohne AGC (z = -4,48).
    # Zaehlt nur, wo das Rig seine AGC meldet; "aus" heisst am IC-7300
    # Zeitkonstante 0 bei sonst beliebiger Stufe.
    ("AGC",   "AGC nicht langsam",
     lambda s: getattr(s, "agc_mode", None) is not None
     and (s.agc_mode != "SLOW" or getattr(s, "agc_zeit_s", None) == 0),
     ("agc",)),
)
# 2026-10-10 (Sebastian): Solange die Station laeuft, stellt sie ALLES in
# dieser Tabelle auf das FT8-Soll zurueck — auch Daempfungsglied, Kompressor
# und USB-Audiopegel, die bis dahin nur gemeldet wurden. Nach "Stop" und in
# einer fremden Betriebsart bleibt es bei der Meldung. Nicht in der Tabelle
# und nie angefasst: Leistung (uebernimmt die Station vom Geraet), Lautstaerke
# und Mithoerton.
_RIG_REGEL = {r[0]: r for r in _RIG_REGELN}


def _rig_abweichungen(snap, tuner_soll: str = "an", *, agc_frei: bool = False) -> list[str]:
    """Schluessel aller Frontpanel-Einstellungen, die gerade vom FT8-Soll abweichen.

    Der Tuner hat kein festes Soll: *tuner_soll* ist "an", "aus" oder "egal"
    (``operating.rig_tuner_soll``). *agc_frei*: ein AGC-Vergleich laeuft,
    die AGC wechselt dann absichtlich.
    """
    aus = []
    for schluessel, _anzeige, pruef, _korrektur in _RIG_REGELN:
        if schluessel == "AGC" and agc_frei:
            continue
        try:
            if schluessel == "TUNER":
                ist = getattr(snap, "tuner_on", None)
                if ist is None or tuner_soll == "egal" or ist is (tuner_soll == "an"):
                    continue
                aus.append(schluessel)
            elif pruef(snap):
                aus.append(schluessel)
        except Exception:
            continue
    return aus


def _rig_profil_von(config) -> "RigProfil":
    """Das Profil des konfigurierten Rigs (hamlib-ID, was setzbar ist).

    Modulfunktion statt Methode, damit Test-Attrappen ohne Rig-Konfig
    weiter laufen: ohne Profil gilt das Icom-Standardprofil (alles
    setzbar) — im Betrieb hat RigConfig immer eines.
    """
    pf = getattr(getattr(config, "rig", None), "profil", None)
    return pf if pf is not None else _RIG_TABLE["ic705"]


_ZELLEN_SHRINK_K = 20.0
"""Wie viele Pseudo-Anrufe das Kontinentmittel in jeder Zelle mitbringt.

Ohne Schrumpfung entscheidet eine Zelle mit drei Anrufen und null
Abschluessen genauso hart wie eine mit dreihundert. Mit k=20 braucht eine
Zelle rund zwanzig eigene Anrufe, bevor sie sich zur Haelfte vom
Kontinentmittel loest — bei den rund 600 Anrufen am Tag sind die
belegten Zellen nach zwei Wochen darueber, die leeren bleiben am Mittel.
"""


def _utc_stunde(ts: datetime | None) -> int | None:
    """UTC-Stunde eines Telemetrie-Zeitstempels.

    SQLite gibt DateTime-Spalten ohne tzinfo zurueck, obwohl sie als UTC
    geschrieben wurden. Ein naiver Wert wird deshalb als UTC gelesen —
    sonst verschoebe sich die Stunde im Sommer um zwei.
    """
    if ts is None:
        return None
    if ts.tzinfo is None:
        return ts.hour
    return ts.astimezone(UTC).hour


def _zellen_quoten(
    je_zelle: dict[tuple[str, int], list[int]],
    kontinent: dict[str, float],
    gesamt: float,
) -> dict[tuple[str, int], float]:
    """Abschlussquote je (Kontinent, UTC-Stunde), zum Kontinentmittel geschrumpft.

    Die rohe Zellenquote ist bei kleinem n wertlos: Eine Stunde mit zwei
    Anrufen und einem Abschluss stuende bei 50 %. Deshalb mischt jede
    Zelle _ZELLEN_SHRINK_K Pseudo-Anrufe mit der Quote ihres Kontinents
    bei (und, wo auch die fehlt, mit der Gesamtquote).
    """
    out: dict[tuple[str, int], float] = {}
    for (cont, stunde), werte in je_zelle.items():
        n = len(werte)
        prior = kontinent.get(cont, gesamt)
        out[(cont, stunde)] = (sum(werte) + _ZELLEN_SHRINK_K * prior) / (n + _ZELLEN_SHRINK_K)
    return out


def _mf_snapshot_mfnr(call: str | None) -> int | None:
    """Marinefunker-Snapshot-Helper (v0.9.0): liefert die aktuelle MFNr
    eines aktiven Mitglieds oder None. Verwendet im LOG_QSO-Insert um
    den MF-Status zum QSO-Zeitpunkt einzufrieren.
    """
    if not call:
        return None
    m = get_mf_lookup().lookup(call)
    return m.mfnr if m else None
from ..util.bandplan import (
    band_from_freq_hz as _band_from_freq_hz,
)
from ..util.callsign import base_call
from ..util.maidenhead import latlon_to_locator, locator_to_latlon
from ..util.redact import redact_secrets
from ..util.system_health import ChronyStatus, read_chrony_tracking
from .slot_clock import SlotClock, SlotTick


@dataclass(slots=True)
class IntegrationContainer:
    """Holds the configured online clients. Constructed in Orchestrator.start()
    from AppConfig; routes read from here via orch.integrations.
    """
    qrz: QrzClient | None = None
    hamqth: HamQthClient | None = None
    hamqsl: HamQslClient | None = None
    psk_reporter: PskReporterClient | None = None
    blitzortung: BlitzortungClient | None = None
    ntfy: NtfyClient | None = None
    cty: CtyDat | None = None  # offline DXCC lookup, loaded at boot
    dx_cluster: DxClusterClient | None = None

log = logging.getLogger(__name__)
# (regulaerer Slot, Grenze der spaeten Decode-Charge), pro Aufrufer.
_TX_URSPRUNG: ContextVar[tuple[bool, float | None] | None] = ContextVar("tx_ursprung", default=None)

# Programmierfehler, die in einem Background-Loop NICHT still sterben duerfen
# (genau die ntfy.push / DxSpot.band / mf_lookup.all_members-Klasse: Methode/
# Attribut/Name existiert nicht). Transiente Fehler (Netz, Rig busy, Parse)
# bleiben leise auf debug, damit 1-Hz-Loops nicht fluten.
_PROGRAMMING_ERRORS = (
    AttributeError, TypeError, NameError, KeyError, IndexError, ImportError,
)


def _log_loop_exc(where: str, exc: Exception) -> None:
    """Loop-Exception sichtbar machen: Programmierfehler laut (ERROR +
    Traceback), transiente leise (debug). Verhindert, dass ein Bug eine
    Background-Schleife dauerhaft still lahmlegt."""
    if isinstance(exc, _PROGRAMMING_ERRORS):
        log.error("%s: PROGRAMMIERFEHLER %r", where, exc, exc_info=True)
    else:
        log.debug("%s: %s", where, exc)


@dataclass(frozen=True, slots=True)
class LoggedAction:
    """Action plus the wall-clock time at which the orchestrator
    observed it. The state machine itself is timeless; this wrapper
    lets the conversation feed show TX entries with their real send
    time instead of the API-call time (sonst sahen alle TX-Eintraege
    im UI gleichzeitig aus weil der Endpoint ``now_iso`` benutzt hat).
    """
    ts: datetime
    action: Action

    @property
    def kind(self) -> str:
        return self.action.kind

    @property
    def payload(self) -> dict:
        return self.action.payload


@dataclass(frozen=True, slots=True)
class AutopilotStats:
    """Recent local evidence for one band/mode candidate."""

    band: str
    mode: str
    decodes: int = 0
    attempts: int = 0
    completed: int = 0

    @property
    def completion_pct(self) -> float:
        if self.attempts <= 0:
            return 0.0
        return 100.0 * self.completed / self.attempts


@dataclass(frozen=True, slots=True)
class AutopilotDecision:
    band: str
    mode: str
    reason: str
    score: float


# A decode source is "given a slot, produce its decodes". Real impl
# pulls audio frames, calls ft8_lib decode; tests inject a list.
DecodeSource = Callable[[SlotTick], Awaitable[list[DecodedMsg]]]


def _safe_get_pass_stats() -> dict | None:
    """v0.8.0 Build C: best-effort pass-stats fetch. None bei Dev-
    Maschine ohne ft8_lib oder bei build-mismatch."""
    try:
        from ..decode.ft8_native import get_pass_stats, lib
        stats = get_pass_stats()
        # 2026-09-06: Belegung der Known-Call-Tabelle (Gate fuer Hint/OSD).
        # Vorher kollabierten alle Python-Eintraege auf einen Slot (n22=0).
        stats["hint_table_calls"] = int(lib.ft8_shim_hash_table_count())
        # 2026-09-09 Multicore: Threads je Kandidatenschleife (1 = ohne OpenMP gebaut)
        stats["threads"] = int(lib.ft8_shim_omp_max_threads())
        return stats
    except Exception:
        return None



def detect_lonely_cqs(current: list, prev1: list | None, prev2: list | None) -> set[str]:
    """2026-09-06 — Rufer, die jetzt UND im gleichparitaetigen Slot davor
    (prev2) CQ gerufen haben, ohne dass im Slot dazwischen (prev1) jemand
    sie angerufen hat. Reine Funktion fuer den lonely_cq-Tier."""
    if prev1 is None or prev2 is None:
        return set()

    def cq_callers(decodes: list) -> set[str]:
        return {
            (d.call_from or "").upper()
            for d in decodes
            if d.call_from and d.call_to is None and (d.message or "").startswith("CQ")
        }

    answered = {(d.call_to or "").upper() for d in prev1 if d.call_to}
    return {c for c in cq_callers(current) & cq_callers(prev2) if c not in answered}

def qso_cooldown_minuten(cd_min: int, rarity: int) -> tuple[int, str]:
    """Wie lange bleibt eine gearbeitete Station auf diesem Band gesperrt?

    Der Schluessel ist (Call, Band) — andere Baender sind davon nie
    betroffen. Deshalb gibt es hier auch keine Verkuerzung mehr fuer
    Routine-Stationen: Die frueher dafuer genannte Begruendung ("andere
    Baender sollen schnell wieder pickbar sein") war seit der
    Band-Bewusstheit gegenstandslos, und auf demselben Band blieb nur die
    Nebenwirkung. Am 2026-09-10 wurde EA5QS dreimal in 30 Minuten auf 20 m
    gearbeitet, EA1FUB zweimal in 14 Minuten.

    Seltenes DX bleibt laenger gesperrt: Dort will man den anderen den
    Vortritt lassen, statt gleich noch einmal zu rufen.
    """
    if rarity >= 70:
        return cd_min * 4, "rare-DXCC"
    return cd_min, "default"


@dataclass(slots=True)
class OrchestratorStatus:
    """Snapshot for /api/status."""

    callsign: str
    state: str
    last_lock_reason: str | None
    cq_count: int
    current_qso_call: str | None
    last_slot_index: int
    last_decodes: int
    auto_answer: bool
    tx_power_w: int
    active_antenna: str | None
    worked_count: int
    blacklist_count: int
    rig: RigSnapshot
    gps: GpsSnapshot
    # ALC closed-loop telemetry — exposed so the operator can see the
    # current audio gain factor and the last ALC reading the loop saw.
    audio_gain: float = 0.9
    last_alc_pct: int | None = None
    # WSJT-Z-style: when True we re-CQ after each QSO until the user
    # explicitly hits Stop. Mirrors state_machine.ctx.auto_cq.
    auto_cq: bool = False
    # Active digital mode (FT8 or FT4). Driven by config.operating.mode.
    # Surfaced so the UI can show the slot length + tone-spacing the
    # appliance is using right now.
    mode: str = "FT8"
    # v0.29.2 — effektiver On-Air-Call (mit DX-Prefix + Modifier-Suffix,
    # z.B. 9A/DO3XR/AM). Damit das UI prominent zeigen kann WAS gerade
    # gesendet wird, nicht nur den Heimat-Call.
    tx_callsign: str = ""
    # RX-Audio-Pegel in dBFS (negativer Wert, 0 = Full-Scale int16).
    # Direkt aus dem ALSA-Capture-Stream berechnet als RMS der letzten
    # 250 ms — unabhängig vom Hamlib-STRENGTH (das beim IC-7300 in
    # PKTUSB als kaputt bekannt ist, liefert konstant 0/-54). Zappelt
    # mit echter Signal-Aktivität. None wenn ALSA-Capture noch nicht
    # läuft (z.B. Dev-Maschine ohne Audio-Hardware).
    rx_audio_dbfs: float | None = None
    # Lizenzklasse (A/E/N) — Frontend nutzt das um den Power-Slider
    # zu deckeln und die Band-Auswahl zu filtern.
    license_class: str = "A"
    # Effective max TX power für das aktuell gewählte Band (MIN aus
    # Lizenz-Cap, Rig-Hardware-Cap und operator.default_power_w).
    # None wenn das aktive Band nicht erkannt wurde (z.B. Pi gerade
    # auf einer Frequenz die zu keinem konfigurierten Band passt).
    effective_max_power_w: int | None = None
    # Name des aktuell erkannten Bandes (Hz → Band-Lookup über
    # ±50 kHz Toleranz). None wenn Frequenz zu nichts passt.
    active_band: str | None = None
    # v0.6.3: Decoder-Mode (standard|deep|multi) — was die Pipeline
    # tatsaechlich JETZT nutzt. Bei CPU-Adaptive-Fallback weicht das
    # ab vom config.operating.decoder_mode (User-gewollt) — beide
    # zeigen damit Monitor + Frontend sofort sehen wenn der Pi
    # automatisch zurueckgeschaltet hat.
    decoder_mode: str = "standard"  # was konfiguriert ist
    actual_decoder_mode: str = "standard"  # was die Pipeline gerade nutzt
    decoder_late_slot_count: int = 0  # zaehlt seit Service-Start
    # v0.8.0 Build C: Per-Pass-Decoder-Statistics (extreme mode only)
    decoder_pass_stats: dict | None = None
    # Audit 2026-09-06 B1: Sekunden nach der Slot-Grenze, zu denen der
    # letzte Burst begann (None = noch kein TX seit Start) + Mittel der
    # letzten 10. Ueber ~1,5 s sehen uns Partner-Decoder schlechter.
    tx_start_offset_s: float | None = None
    tx_start_offset_avg_s: float | None = None
    # 2026-09-07: Self-Update darf neu starten (IDLE, TX_LOCKED oder CQ-Fallback ohne QSO)
    update_safe: bool = False
    update_drain: bool = False
    cq_fallback_starts: int = 0
    cq_fallback_qsos: int = 0
    # Zweistufiger Decoder: was Stufe 2 zuletzt/insgesamt nachgereicht hat.
    decoder_late_pass: dict | None = None
    # i18n: the lock reason's message key + params so the web layer can
    # re-localize it into the browser's chosen language (last_lock_reason
    # itself stays in the config-default lang for non-UI consumers).
    last_lock_code: str | None = None
    last_lock_params: dict[str, object] | None = None
    # Wie viele Kandidaten jede Filterstufe des Pickers seit Dienststart
    # entfernt hat. Macht Gates sichtbar, die zu viel wegnehmen — oder gar
    # nichts mehr tun.
    filter_drops: dict[str, int] | None = None
    # Fuellstand der Datenquellen, aus denen der Picker seine Entscheidungen
    # ableitet. Eine Quelle, die leer ist, macht jedes darauf gebaute Gate
    # und jeden Tier wirkungslos — ohne dass es irgendwo auffaellt.
    context_health: dict[str, int] | None = None
    # Meldungen an die Zentrale: letzte_ok, letzter_fehler, Rueckstaende
    zentrale: dict | None = None
    # Zeitaufteilung im Slot bis zur Sendeentscheidung (Sekunden je Abschnitt)
    slot_phasen_s: dict[str, float] | None = None
    # Vorab-Decode: Laeufe, letzte Dauer, Ausbeute und wie viel Vorsprung vor
    # der Slot-Grenze blieb. Negativ = der Durchgang wurde erst danach fertig.
    vorab_stats: dict[str, float] | None = None
    rotor: dict | None = None




class _TrockenRotor:
    """Rotor fuer den Trockenlauf: steht sofort am Ziel, Start bei 0 Grad."""

    def __init__(self) -> None:
        self.az = 0.0

    async def position(self) -> float:
        return self.az

    async def drehe_auf(self, az: float) -> None:
        self.az = float(az) % 360.0

    async def stopp(self) -> None:
        return None

    async def close(self) -> None:
        return None
@dataclass
class Orchestrator:
    config: AppConfig
    rig: RigctldClient
    gps: GpsdClient
    decode_source: DecodeSource
    slot_clock: Any = field(default_factory=SlotClock)  # SlotClock | FakeSlotClock
    # Optional AlsaPlayback (real TX path on the Pi). Tests pass None;
    # _do_tx_message logs without transmitting in that case.
    playback: Any = None
    db_enabled: bool = True  # tests can disable to skip session_scope

    state_machine: StateMachine = field(init=False)
    _action_handlers: dict[str, Callable[[dict], Awaitable[None]]] = field(init=False)
    _decode_subscribers: list[asyncio.Queue[DecodedMsg]] = field(default_factory=list, init=False)
    _state_subscribers: list[asyncio.Queue[OrchestratorStatus]] = field(
        default_factory=list, init=False
    )
    _action_log: list[LoggedAction] = field(default_factory=list, init=False)
    _last_slot: SlotTick | None = field(default=None, init=False)
    _last_decodes: list[DecodedMsg] = field(default_factory=list, init=False)
    # Monotonic timestamp des letzten erfolgreichen Decode-Empfangs.
    # Sebastian sah 2026-05-23: der Funkstille-Watchdog las _last_decodes
    # (Slot-Snapshot) alle 60s. Bei CQ-Mode mit even-only-TX trifft das
    # 60s-Intervall immer auf TX-Slots (60/15=4, alle TX) → _last_decodes
    # ist da immer leer (Halbduplex) → Watchdog dachte 15 min Funkstille
    # obwohl in odd-Slots ständig dekodiert wurde. Persistenter Timestamp
    # statt Snapshot eliminiert den Phase-Lock-Bug.
    _last_decode_recv_at: float = field(default_factory=lambda: time.time(), init=False)
    # v0.23.1 — Audio-Liveness-Tracker fuer den Funkstille-Watchdog.
    # Timestamp wann zuletzt ein PLAUSIBLER RX-Audio-Pegel gemessen wurde
    # (rx_audio_dbfs nicht None und ueber dem digital-silence-Floor). Bei
    # totem Band kommt weiter Rauschen rein → frisch. Bei kaputter Audio-
    # Kette (Kabel ab, ALSA-device weg, Capture-Thread tot) → stale.
    # Erlaubt dem Watchdog "Band tot" (kein Alarm) von "Audio kaputt"
    # (Alarm) zu unterscheiden. Sebastian 2026-05-29.
    _last_audio_seen_at: float = field(default_factory=lambda: time.time(), init=False)
    # Digital-silence-Floor in dBFS: RX-Pegel darueber = lebende Audio-
    # Kette (Rauschen), darunter/None = Capture liefert nichts. Echter
    # RF-Rausch-Floor liegt typisch bei -30..-60 dBFS; ein abgezogenes
    # Kabel / totes ALSA-Device gibt < -80 dBFS oder None.
    AUDIO_SILENCE_FLOOR_DBFS: typing.ClassVar[float] = -75.0
    # v0.6.0 Anti-WSJT-X-Audit Phase A2: DT-Drift-Self-Diagnose.
    # Sammelt die DT-Werte (dt_s) der letzten Decodes — wenn der
    # Median systematisch um >0.5s offset ist, ist UNSERE Clock schuld
    # (nicht alle Stationen weltweit gleichzeitig). WSJT-X kann das
    # mehrmals pro Woche auf Windows-Default-7d-NTP-Sync passieren.
    # Wir alerten dann statt still falsche Decodes zu produzieren.
    _recent_dts: list[float] = field(default_factory=list, init=False)
    _last_dt_drift_alert_at: float = field(default=0.0, init=False)
    # v0.6.0 Phase A1: Decoder-Late-Slot-Watchdog-Push-Cooldown.
    _last_late_slot_alert_at: float = field(default=0.0, init=False)
    # v0.8.0 Build B: DT-Offset Auto-Kalibrierung. Rolling Median ueber
    # die letzten 200 dt-Werte. Wenn |median| > 0.3s wird der Wert als
    # negativ-Offset auf slot_start_posix appliziert — der Decoder sieht
    # dann zentrierte DTs (~0) und findet mehr Decodes weil das Time-
    # Window besser trifft. Update alle ~5 min.
    _dt_calibration_offset_s: float = field(default=0.0, init=False)
    _last_dt_calibration_at: float = field(default=0.0, init=False)
    # Sebastian v0.5.2: Single-Shot-Flag fuer Funkstille-Watchdog.
    # True = wir haben schon einen "Keine Decodes seit X min"-Push
    # rausgeschickt fuer diese Funkstille-Episode. Bleibt True bis der
    # naechste echte Decode reinkommt — dann False, und ein neuer Push
    # ist beim naechsten Stille-Event wieder erlaubt. Verhindert alle-
    # 15min-Spam wenn das Band nachts stundenlang tot ist.
    _funkstille_push_active: bool = field(default=False, init=False)
    # Sebastian v0.5.2: Timestamp des letzten Eigenstandig-gesetzten
    # rig.set_freq (via _ensure_dial_matches_mode). Tamper-Detector
    # darf in den ersten paar Sekunden danach KEINEN "extern verstellt"-
    # Push feuern — der Set selbst rast oft als false-positive ein
    # weil rig-poll die Aenderung sieht bevor das echo registered ist.
    _dial_set_at: float = field(default=0.0, init=False)
    # Spitzenwert des Empfangspegels fuer die Anzeige. Stand bis 2026-11-14
    # nur in start(); status() vor dem Start warf einen AttributeError.
    _rx_audio_dbfs_peak: float | None = field(default=None, init=False)
    _rx_audio_dbfs_peak_ts: float = field(default=0.0, init=False)
    _betriebsart_gerichtet_at: float = field(default=0.0, init=False)
    # Wann der laufende Rig-Schnappschuss begonnen hat (monotonic)
    _snapshot_begonnen_at: float = field(default=0.0, init=False)
    # Die zuletzt selbst gesetzte Frequenz. Der Rig-Poll laeuft ihr bis zu
    # ein paar Sekunden hinterher; wer in dieser Zeit entscheidet, muss mit
    # diesem Wert rechnen, nicht mit dem alten Schnappschuss.
    _dial_gesetzt_hz: int | None = field(default=None, init=False)
    # CQ-Idle-Watchdog (Sebastian 2026-05-24, Audit-Finding 1):
    # Wann hat der State_Machine zuletzt cq_count=0 gemeldet (= QSO
    # gerade erfolgreich abgeschlossen ODER frischer CQ-Start)? Wenn
    # cq_count seitdem nur hochgezaehlt wurde ohne Reset auf 0
    # → niemand antwortet, ntfy-Push faellig.
    _cq_count_zero_at: float = field(default=0.0, init=False)
    _cq_idle_alert_sent: bool = field(default=False, init=False)
    _bg_tasks: list[asyncio.Task] = field(default_factory=list, init=False)
    # (Operator, On-Air-Call) ohne LoTW Station Location. Nur damit die
    # Meldung einmal kommt und nicht alle 30 Minuten erneut.
    # v0.168.0 — schon gemeldete Rufzeichen-Varianten ohne Einrichtung,
    # je "Dienst|Operator|On-Air-Call". None = noch nicht von Platte geladen.
    _ohne_einrichtung_gemeldet: set[str] | None = field(default=None, init=False)
    # Locator aus dem letzten GPS-Fix, None ohne Fix. Siehe aktueller_locator().
    _gps_locator: str | None = field(default=None, init=False)
    # Set of callsigns we've already worked at least once. Loaded from
    # DB at start(); appended to on every LOG_QSO. Used by the worked-B4
    # annotation served via /api/decodes and the SSE stream.
    _worked_calls: set[str] = field(default_factory=set, init=False)
    _worked_dxccs: set[str] = field(default_factory=set, init=False)
    # Multi-color highlighting (WSJT-Z parity). Grids in canonical
    # 4-character form (e.g. "FN31"). Grid-band tuples track whether a
    # grid is new for *this* band specifically — DXers care because
    # working ZL on 40m is a different award point than ZL on 20m.
    _worked_grids: set[str] = field(default_factory=set, init=False)
    _worked_grid_band: set[tuple[str, str]] = field(default_factory=set, init=False)
    # v0.10.0: 5BWAS-Tracking (DXCC-Entity-Name, Band-Kuerzel) Tuples.
    # Aus DB beim Boot rekonstruiert, bei jedem LOG_QSO inkrementiert.
    _worked_dxcc_band: set[tuple[str, str]] = field(default_factory=set, init=False)
    # v0.10.0: Set normalisierter Calls die uns laut PSK Reporter recently
    # gehört haben. Vom Background-Refresh-Loop _psk_reciprocity_refresh
    # alle paar Minuten upgedated. Leer wenn psk_reciprocity_enabled=False.
    _psk_heard_us_cache: set[str] = field(default_factory=set, init=False)
    # v0.64.0 — paralleler {call: best_snr_db}-Cache fuer Telemetrie (wie laut
    # uns die Gegenstation laut PSK hoerte). Getrennt vom Set oben → kein
    # Einfluss auf die Tier-Logik.
    _psk_snr_cache: dict[str, int] = field(default_factory=dict, init=False)
    _psk_last_refresh_at: float = field(default=0.0, init=False)
    # v0.64.5 — Observability gegen "Upload-Loop crasht still wochenlang":
    # zählt aufeinanderfolgende Drain-Fehler je Service, eskaliert per ntfy.
    _drain_fail_counts: dict[str, int] = field(default_factory=dict, init=False)
    _drain_alerted: set[str] = field(default_factory=set, init=False)
    # v0.65.5 — Wall-clock-Deadline, bis zu der der Mode-Watchdog KEINEN
    # "Auto-Modus inaktiv"-Alarm schickt. Wird von handle_panic gesetzt: das
    # Self-Update ruft vor `systemctl restart` /control/panic (stoppt die SM,
    # lässt boot_mode aber auf "hunt"). Im Fenster zwischen Panic und Kill
    # tickte der Watchdog sonst und feuerte einen Fehlalarm "boot_mode=hunt
    # aber kein Modus aktiv" — obwohl gleich neu gestartet + Hunt resumed wird.
    _mode_watchdog_grace_until: float = field(default=0.0, init=False)
    # Band/Mode-Autopilot: bewertet lokale Hunt-Telemetrie plus schwachen
    # Propagations-Prior, schaltet aber nur innerhalb der Config-Policy.
    AUTOPILOT_EVAL_INTERVAL_S: typing.ClassVar[float] = 60.0
    AUTOPILOT_SWITCH_MARGIN: typing.ClassVar[float] = 12.0
    _autopilot_last_eval_at: float = field(default=0.0, init=False)
    _autopilot_last_switch_at: float = field(default=0.0, init=False)
    _autopilot_last_reason: str | None = field(default=None, init=False)
    # Wanduhr (time.time) des letzten Betriebsart- oder Bandwechsels. Decodes
    # aus Slots, die davor begannen, stammen von der alten Frequenz und
    # duerfen keine Anrufe mehr ausloesen (_decodes_vor_wechsel).
    _betrieb_gewechselt_at: float = field(default=0.0, init=False)
    # PSK-Reporter-Meldungen je Band im eigenen Feld (letzte 5 min) und wann geholt
    _psk_bandaktivitaet: dict[str, int] = field(default_factory=dict, init=False)
    _psk_bandaktivitaet_at: float = field(default=0.0, init=False)
    # dasselbe je 10-kHz-Zeile im Grossfeld, fuer die Trennung FT8/FT4
    _psk_grossfeld_zeilen: dict[int, int] = field(default_factory=dict, init=False)
    _psk_grossfeld_at: float = field(default=0.0, init=False)
    _ft4_sperre_gemerkt_at: float = field(default=0.0, init=False)
    _autopilot_ft4_null_probe_counts: dict[str, int] = field(
        default_factory=dict, init=False
    )
    _autopilot_ft4_null_block_counts: dict[str, int] = field(
        default_factory=dict, init=False
    )
    _autopilot_ft4_blocked_until: dict[str, float] = field(
        default_factory=dict, init=False
    )
    # Nach Controller-Restart kann Config noch FT4 sagen, waehrend das Rig
    # vom vorherigen Autopilot-Run bereits auf FT8-Dial steht. Erst nach der
    # ersten Mode/Dial-Reconciliation darf Frequenz-Tamper pushen.
    FREQ_TAMPER_BOOT_GRACE_S: typing.ClassVar[float] = 20.0
    _freq_tamper_reconciled: bool = field(default=False, init=False)
    _freq_tamper_reconcile_deadline: float = field(
        default_factory=lambda: time.monotonic() + 20.0,
        init=False,
    )
    _last_boot_freq_drift_log_hz: float | None = field(default=None, init=False)
    _boot_dial_reconcile_done: bool = field(default=False, init=False)
    _psk_last_refresh_ok: bool = field(default=False, init=False)
    # v0.14.0 — Watchlist + Band-Conditions + Solar-Refresh-Throttle.
    # _watchlist_calls: set normalisierter Calls die der User beobachtet
    # (DXpeditions etc.). Beim Boot aus DB rekonstruiert, dann via
    # handle_watchlist_add/remove aktualisiert. Wird pro Slot in den
    # state-machine-ctx gespiegelt.
    _watchlist_calls: set[str] = field(default_factory=set, init=False)
    # v0.19.2 — Source pro Watchlist-Call (manual|ng3k_auto). Bestimmt
    # das Push-Verhalten in _fire_watchlist_alert (Throttle + Rarity-
    # Gate). Beim Boot aus DB rekonstruiert.
    _watchlist_sources: dict[str, str] = field(default_factory=dict, init=False)
    # Throttle pro Watchlist-Call (POSIX-Zeit des letzten ntfy-Pushes).
    # Manual: 1h-Throttle. ng3k_auto: 24h-Throttle.
    _watchlist_last_alert: dict[str, float] = field(default_factory=dict, init=False)
    # Band-Conditions aus hamqsl-Solar — periodisch via _solar_refresh_loop
    # aktualisiert, pro Slot in den ctx kopiert.
    _band_conditions_day: dict[str, str] = field(default_factory=dict, init=False)
    _band_conditions_night: dict[str, str] = field(default_factory=dict, init=False)
    _solar_last_refresh_at: float = field(default=0.0, init=False)
    # v0.15.0 — Soft-Blacklist-Cache aus call_reputation-DB-Tabelle.
    # Set normalisierter Calls die ueber Threshold sind. Beim Boot
    # rekonstruiert, bei jedem QSO_BAIL/LOG_QSO inkrementell aktualisiert.
    _soft_blacklist: set[str] = field(default_factory=set, init=False)
    # v0.15.0 — Slot-Parity-Tracking pro Op (Call → "even"|"odd"|"").
    # Aus Decode-Beobachtungen: wenn wir mehrere Decodes von call X in
    # konsistenten Slot-Parities sehen, koennen wir seinen TX-Slot
    # raten und vermeiden im selben Slot zu antworten.
    _op_slot_parity_votes: dict[str, dict[str, int]] = field(
        default_factory=dict, init=False
    )
    _op_slot_parity: dict[str, str] = field(default_factory=dict, init=False)
    # v0.16.0 — Hour-of-Day-Aggregat aus DB. Set von (continent, hour)
    # die in den letzten 90 Tagen ueberdurchschnittlich aktiv waren.
    # Beim Boot rekonstruiert + alle 1h re-aggregiert.
    _active_continent_hours: set[tuple[str, int]] = field(
        default_factory=set, init=False
    )
    _hod_last_refresh_at: float = field(default=0.0, init=False)
    # v0.17.0 — Buddy-Seen-Tier: (call, band) Set fuer "schon auf dem
    # Band gearbeitet". Beim Boot aus DB rekonstruiert, bei jedem
    # LOG_QSO inkrementiert.
    _worked_call_band: set[tuple[str, str]] = field(
        default_factory=set, init=False
    )
    # v0.18.0 — Freq-Reputation: (band, bin) → (attempts, successes).
    # In-memory aus DB hydratisiert; Smart-CQ-Picker biast zu hoch-
    # erfolgreichen Bins. Updates fire-and-forget zu DB.
    _freq_reputation: dict[tuple[str, int], tuple[int, int]] = field(
        default_factory=dict, init=False
    )
    # Letzter CQ-Burst pro (band, bin) — wird beim LOG_QSO ausgewertet
    # um den Success dem richtigen Bin zuzuschreiben.
    _last_cq_band_bin: tuple[str, int] | None = field(default=None, init=False)
    # v0.13.0 — Blitzortung-Storm-Alert Throttle.
    # _last_storm_alert_at: monotonic-Zeit des letzten ntfy-Pushes
    # (egal welche Distanz). Verhindert Spam wenn ein Gewitter eine
    # Stunde lang in der Naehe hin- und herhuepft.
    # _last_storm_alert_km: Distanz die wir zuletzt gemeldet haben —
    # ermoeglicht "Storm kommt naeher"-Re-Push noch innerhalb des
    # Throttle-Fensters wenn er deutlich naeher gerueckt ist.
    _last_storm_alert_at: float = field(default=0.0, init=False)
    _last_storm_alert_km: float | None = field(default=None, init=False)
    # v0.10.0: Set normalisierter Marinefunker-Calls. Beim Boot aus
    # marinefunker.json geladen — statisch außer beim Refresh.
    _marine_calls_cache: set[str] = field(default_factory=set, init=False)
    # Currently active antenna profile name; drives the band-lockout guard.
    _active_antenna: str | None = field(default=None, init=False)
    # Currently configured TX power in watts (user-controllable via UI).
    _tx_power_w: int = field(default=10, init=False)
    # Letztes bekanntes Band — fuer Bandwechsel-Trigger des Safety-Floor
    # (Sebastian 2026-05-24, v0.2.3). Nur bei tatsaechlicher Aenderung
    # X→Y wird der Safety-Floor neu evaluiert, nicht bei jedem status-Poll.
    _last_active_band: str | None = field(default=None, init=False)
    # Letzte bekannte Rig-Identifikation (hamlib_id) — fuer Rig-Wechsel-
    # Detection in on_config_changed. None vor erstem Config-Load.
    _last_rig_hamlib_id: int | None = field(default=None, init=False)
    # Tamper-Detection: Tracking der zuletzt von uns (App) ausgeloesten
    # CAT-Befehle. Wenn der Rig-Poll nachher denselben Wert zurueckliest,
    # ist das unser Echo — keine Push-Benachrichtigung. Wenn der Wert
    # abweicht UND wir nichts gesendet haben, ist es eine externe
    # Aenderung (Frontpanel/andere Software) → ntfy-Push.
    # Key: "rfpower_norm"|"freq_hz"|"mode"|"bandwidth_hz", Value: (sollwert, monotonic_ts)
    _recent_app_commands: dict = field(default_factory=dict, init=False)
    # Throttle-Marker fuer Tamper-Pushes — wir wollen nicht spammen wenn
    # der OP gerade aktiv am Knopf dreht, sondern nur EINEN Push beim
    # ersten Erkennen eines neuen Werts. Wenn der Wert sich aendert,
    # neuer Push (z.B. erst auf 30W gedreht, dann auf 5W).
    _last_power_alert_w: int | None = field(default=None, init=False)
    _last_mode_alert: str | None = field(default=None, init=False)
    _last_bandwidth_alert_hz: int | None = field(default=None, init=False)
    _last_empfang_alert: tuple | None = field(default=None, init=False)
    _empfang_restore_last_at: float = field(default=0.0, init=False)
    # Versorgung: letzter gebuchter Wert und Zeitpunkt je Zustand (False=RX,
    # True=TX) und wann zuletzt gewarnt wurde — s. _buche_versorgung.
    _vd_log: dict = field(default_factory=dict, init=False)
    _vd_warn_at: float = field(default=0.0, init=False)
    _agc_gesetzt_at: float = field(default=0.0, init=False)
    # Rig vom USB verschwunden (2026-10-10): seit wann (Epoche, ueberlebt
    # Neustarts — sonst kaeme die Meldung nach jedem Update erneut), wann
    # zuletzt jemand am Geraet bedient hat, und wann welche Verstell-Meldung
    # zuletzt hinausging.
    _lock_log_at: float = field(default=-1e9, init=False)
    _tx_aufgeschoben_nr: int = field(default=0, init=False)
    # Letzter Fehler beim Schreiben der config.yaml (None = zuletzt gelungen)
    _config_persist_fehler: str | None = field(default=None, init=False)
    _config_persist_gemeldet_at: float = field(default=0.0, init=False)
    # "Dienst|Konto" -> bis wann der Upload dafuer ruht (Zugangsdaten abgelehnt)
    _konto_pause_bis: dict[str, float] = field(default_factory=dict, init=False)
    # Stop, Schutzabschaltungen und Betriebswechsel verwerfen auch TX-Auftraege,
    # die bereits aus der Warteschlange geholt wurden.
    _stop_nr: int = field(default=0, init=False)
    _tx_entscheidung_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)
    _operator_wechselt: bool = field(default=False, init=False)
    _tx_freigabe_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)
    _qso_spill_drain_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)
    _rig_poll_ausgefallen: bool = field(default=False, init=False)
    _gestartet_mono: float = field(default_factory=time.monotonic, init=False)
    _rig_weg_seit: float = field(default=0.0, init=False)
    _rig_bedient_at: float = field(default=0.0, init=False)
    _empfang_push_at: dict = field(default_factory=dict, init=False)
    # Boot-Gate: beim ersten Sync nach Service-Start wissen wir nicht
    # was am Rig steht (es koennte vom letzten Boot uebrig sein oder
    # gerade frisch verstellt worden sein). Erste Iteration syncen wir
    # nur silent — Tamper-Pushes ab dem zweiten Sync.
    _tamper_armed: bool = field(default=False, init=False)
    # ALC closed-loop runtime state. Seeded from
    # ``config.operating.audio_gain`` in ``start()`` and trimmed each
    # time the rig poll observes ALC during PTT.
    _audio_gain: float = field(default=0.9, init=False)
    # Last ALC reading observed *during PTT on*. Surfaced to the UI so
    # the operator sees what the closed-loop is reacting to. ``None``
    # when we haven't TX'd yet (or rig doesn't report ALC).
    _last_alc_pct: int | None = field(default=None, init=False)
    # Monotonic timestamp of the most recent _do_tx_message dispatch.
    # Sebastian sah am 2026-05-22: zwischen TX-Bursts gibt der IC-7300
    # ALC=0% zurueck, der Closed-Loop interpretierte das als "zu leise"
    # und kurbelte den Gain in 7 Sekunden von 0.48 → 1.00 hoch, dann
    # explodierte ALC beim naechsten echten Burst auf 94%, Loop drehte
    # in 12s zurueck auf 0.28, dann wieder hoch … Endlos-Ping-Pong.
    # Up-Adjustment darf nur greifen wenn wir kuerzlich (15s) wirklich
    # einen Burst losgelassen haben — sonst sind ALC=0%-Reads phantom.
    _last_tx_message_at: float = field(default=0.0, init=False)
    # Audit K4: user_callsigns ohne Profil, fuer die schon gewarnt wurde.
    _orphan_upload_warned: set[str] = field(default_factory=set, init=False)
    # Audit 2026-09-06 C6: drei Schreiber lesen die laufende Config, aendern
    # sie und schreiben zurueck (PUT /api/config, PUT /network/ap-fallback,
    # persist_config). Der Write-Lock in util/atomicfile serialisiert nur
    # das Schreiben; dieser hier den ganzen Zyklus. on_config_changed ruft
    # persist_config NICHT (geprueft), sonst waere das ein Deadlock.
    _config_rmw_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)
    # TX-Start-Versatz zur Slot-Grenze (Audit 2026-09-06 B1/B4). Fuer
    # slot-getriebene TX ist das die Latenz Tick -> Sendestart (chronyc +
    # extract_delay + Decode + State-Machine); fuer manuelle TX (CQ-Klick,
    # Reply-Klick) zeigt es, wie weit im Slot der Burst begann — nichts
    # wartet dort auf die Grenze. Beides gehoert gemessen, bevor jemand
    # daran baut.
    _tx_start_offsets_s: list[float] = field(default_factory=list, init=False)
    # 2026-09-11 — Wo im Slot die Zeit bis zum Sendestart hingeht. Der
    # Sendeversatz liegt konstant bei rund 1,07 s, waehrend die Stationen,
    # die wir hoeren, im Mittel bei +0,12 s liegen. Bevor daran etwas
    # umgebaut wird, muss klar sein, welcher Abschnitt sie verbraucht.
    _slot_phasen_s: dict[str, float] = field(default_factory=dict, init=False)
    # Vorab-Decode: welcher Slot zuletzt vorab entschieden wurde, und ob der
    # A/B-Wechsel diesen Slot vorab laufen laesst.
    _vorab_slot_index: int = field(default=-1, init=False)
    _vorab_aktiv_diesen_slot: bool = field(default=False, init=False)
    # Eigene Statistik: slot_phasen_s wird vom regulaeren Durchgang komplett
    # ersetzt, ein dort abgelegter Vorab-Wert waere beim Abfragen immer weg.
    _vorab_stats: dict[str, float] = field(default_factory=dict, init=False)
    # Rotor-Nachfuehrung (seit 2026-11-15). Zeiten in time.monotonic().
    _rotor_status: dict = field(default_factory=dict, init=False)
    # So lange darf eine beschlossene Drehung auf das QSO-Ende warten.
    _ROTOR_WARTEN_MAX_S: typing.ClassVar[float] = 300.0
    _rotor_soll: float | None = field(default=None, init=False)
    _rotor_befehl_at: float = field(default=0.0, init=False)
    _rotor_gedreht_at: float = field(default=-1e9, init=False)
    _rotor_entschieden_at: float = field(default=-1e9, init=False)
    _rotor_ruht_bis: float = field(default=0.0, init=False)
    _rotor_angehalten: bool = field(default=False, init=False)
    # Beschlossene Drehung, die auf das Ende des laufenden QSOs wartet:
    # (Ziel, seit, Band, Ist, Entscheidung, Sender gesamt, Drehweg)
    _rotor_wartend: tuple | None = field(default=None, init=False)
    # Drehweg des laufenden UTC-Tags (Verschleissgrenze); Tag als 'YYYY-MM-DD'
    _rotor_weg_tag: tuple[str, float] = field(default=("", 0.0), init=False)
    # Sperr-Waechter: seit wann steht TX_LOCKED, und wie oft wurde
    # zuletzt selbst geheilt (Pendelschutz) — s. _sperr_waechter_loop.
    _lock_seit: float | None = field(default=None, init=False)
    _lock_heilungen: list[float] = field(default_factory=list, init=False)
    _lock_push_at: float = field(default=0.0, init=False)
    # Bis zur ersten echten Hardware-Messung — s. _loese_startsperre.
    _erste_hw_messung_offen: bool = field(default=True, init=False)
    # Seit wann fehlt der SWR-Wert, obwohl gesendet wird? s. _buche_swr.
    _swr_fehlt_seit: float | None = field(default=None, init=False)
    _swr_fehlt_gemeldet: bool = field(default=False, init=False)
    # Gesammelte S-Meter-Werte der laufenden Minute — s. _buche_rauschen.
    _rausch_proben: list[int] = field(default_factory=list, init=False)
    _rausch_bis: float = field(default=0.0, init=False)
    # Letzter in swr_log geschriebener Wert — s. _buche_swr.
    # Zeitpunkt des letzten QRZ-Logbuchabgleichs (Unix-Zeit), ueber
    # runtime_state gesichert — s. _qrz_logbook_sync_loop.
    _qrz_sync_at: float = field(default=0.0, init=False)
    # Wann zuletzt ein Upload-Stau gemeldet wurde (Wandzeit, ueberlebt
    # den Neustart — s. _upload_stau_waechter_loop).
    _upload_stau_gemeldet_at: float = field(default=0.0, init=False)
    _rausch_pegel_proben: list[float] = field(default_factory=list, init=False)
    # -inf statt 0.0: time.monotonic() zaehlt ab Rechnerstart. Mit 0.0
    # schwieg der Regler nach jedem Neustart des Pi eine Stunde lang.
    _alc_sweetspot_gemeldet_at: float = field(default=float("-inf"), init=False)
    # Wann der Wartungslauf zuletzt durch war (Wandzeit, ueberlebt den
    # Neustart — s. _maintenance_loop).
    _maintenance_at: float = field(default=0.0, init=False)
    _swr_log_at: float = field(default=0.0, init=False)
    _swr_log_wert: float | None = field(default=None, init=False)
    # Gewuerfelter A/B-Arm des Fernziel-Gates, je Zeitblock einmal gezogen.
    _fern_arm_slot: int = field(default=-1, init=False)
    _fern_arm: bool = field(default=False, init=False)
    # Dasselbe fuer die Stunden-Quelle des Pickers (Zellen-Prior), aber mit
    # eigenem Salz — sonst faellt der Arm mit dem des Fernziel-Gates zusammen.
    _zellen_arm_slot: int = field(default=-1, init=False)
    _zellen_arm: bool = field(default=False, init=False)
    # Dasselbe fuer den Filter "schwach ohne Empfangsbeleg", wieder mit
    # eigenem Salz — drei gleichzeitige A/B-Tests duerfen nicht im
    # Gleichschritt laufen, sonst sind ihre Effekte nicht zu trennen.
    _schwach_arm_slot: int = field(default=-1, init=False)
    _schwach_arm: bool = field(default=True, init=False)
    _kontroll_arm_slot: int = field(default=-1, init=False)
    _kontroll_arm: bool = field(default=False, init=False)
    _ew_arm_slot: int = field(default=-1, init=False)
    _ew_arm: bool = field(default=False, init=False)
    _p_cq_gemessen: float | None = field(default=None, init=False)
    # Letzter in config_history geschriebener Stand (maskiert), damit nicht
    # jeder Knopfdruck eine identische Zeile erzeugt.
    _config_stand_zuletzt: str | None = field(default=None, init=False, repr=False)
    # Erkennung einer eingefrorenen S-Meter-Quelle, s. _s_meter_brauchbar.
    _s_meter_letzter: int | None = field(default=None, init=False)
    _s_meter_gleich: int = field(default=0, init=False)
    # (Slot-Index, Nachrichten) des letzten Vorab-Durchgangs — der
    # regulaere Durchgang ueberspringt sie, s. _vorab_neue_decodes.
    _vorab_verarbeitet: tuple[int, set[str]] | None = field(
        default=None, init=False, repr=False)
    # nur tatsaechlich gesendete Bursts — verworfene (B4) verfaelschen sonst den Mittelwert
    _tx_sent_offsets_s: list[float] = field(default_factory=list, init=False)
    # 2026-09-06 lonely_cq: Decodes der letzten Slots (aelteste zuerst)
    _slot_history: list[list] = field(default_factory=list, init=False)
    _in_slot_tick: bool = field(default=False, init=False)
    # 2026-09-06: Stufe-2-Ingest laeuft, waehrend der Slot-Handler noch den
    # Burst abwartet (_in_slot_tick bleibt 12 s lang True). Eigene Flags,
    # damit spaete Decodes nie als slot-getriebener TX zaehlen und nie in
    # einen laufenden Burst hineinsenden (live 17:35: "Device or resource
    # busy", danach PTT aus — mitten im Burst an OD5ZZ).
    _in_late_ingest: bool = field(default=False, init=False)
    # Slot-Grenze, an der die gerade eingespeiste spaete Charge haette
    # beantwortet werden muessen (Beginn UNSERES Sendeslots). None ausserhalb.
    _late_ingest_grenze: float | None = field(default=None, init=False)
    _tx_burst_active: bool = field(default=False, init=False)
    # Text des laufenden Bursts. Am MK2 loeste die spaete Decoder-Stufe
    # dieselbe Antwort eine Sekunde nach Burstbeginn ein zweites Mal aus
    # (27 von 207 Verwerfungen in 48 h, 25.–27.11.2026); die galt dann als
    # ausgefallen und wurde ein weiteres Mal gesendet.
    _tx_burst_text: str | None = field(default=None, init=False)
    _rig_restore_last_at: float = field(default=0.0, init=False)
    _consecutive_late_tx: int = field(default=0, init=False)
    _last_tx_late_alert_at: float = field(default=0.0, init=False)
    # 2026-09-09: Leistung stammt aus runtime_state (bewusst gesetzt) und
    # ueberlebt Boot + ersten Bandaufschlag ungeklemmt, s.
    # _apply_tx_power_safety_floor.
    _tx_power_from_state: bool = field(default=False, init=False)
    # Betriebsart des letzten Laufs aus runtime_state (None = unbekannt).
    _betriebsart_aus_state: str | None = field(default=None, init=False)
    # Burst-Peak-basiertes ALC-Adjustment: Samples werden waehrend
    # eines TX-Bursts gesammelt und am Burst-Ende (PTT-Abfallflanke)
    # ausgewertet — verhindert Per-Tick-Oszillation zwischen Bursts.
    # PI-Regler auf rfpower_meter (Sebastian + Claude 2026-05-22):
    # - alc-Samples bleiben fuer den Safety-Watchdog (alc_peak>threshold
    #   ⇒ Notabschaltung) und fuer die UI-Anzeige
    # - pwr_meter-Samples sind die Messgroesse des Hauptreglers
    # - pwr_integrator akkumuliert die Regelabweichung fuer den I-Anteil
    _tx_alc_samples: list[int] = field(default_factory=list, init=False)
    _tx_pwr_samples: list[float] = field(default_factory=list, init=False)
    _pwr_integrator: float = field(default=0.0, init=False)
    _ptt_was_on: bool = field(default=False, init=False)
    # Path for persistent runtime-state (audio_gain across restarts).
    # Sebastians Beobachtung: nach Service-Restart startete _audio_gain
    # auf 0.21 weil der letzte ALC-trim-Wert nicht persistiert war →
    # ALC-Loop musste 10+ min hochregeln. Mit Persistenz beginnt der
    # Cold-Start dort wo der letzte Service stehen blieb.
    # Wer uns laut PSK Reporter hoert. Eigene Datei statt runtime_state:
    # die Liste ist gross und wird nur alle 15 min geschrieben, waehrend
    # runtime_state im Minutentakt wegen audio_gain angefasst wird.
    _psk_cache_path: Path = field(
        default_factory=lambda: Path("/var/lib/ft8-appliance/psk_heard_cache.json"),
        init=False,
    )
    _zentrale: Any = field(default=None, init=False)
    _runtime_state_path: Path = field(
        default_factory=lambda: Path("/var/lib/ft8-appliance/runtime_state.json"),
        init=False,
    )
    # Kartenbilder aus dem eQSL-Posteingang. Eigenes Verzeichnis statt
    # Datenbank: es sind tausende JPEGs zu je rund 30 KB, und die gehoeren
    # nicht in eine SQLite-Datei, die im Sekundentakt geschrieben wird.
    _qsl_dir: Path = field(
        default_factory=lambda: Path("/var/lib/ft8-appliance/qsl"),
        init=False,
    )
    # Tageswerte der Picker-Filterstufen. Eigene Datei, weil sie einen
    # Tagesstempel traegt und nur beim Slot-Ende angefasst wird.
    _filter_drops_path: Path = field(
        default_factory=lambda: Path("/var/lib/ft8-appliance/filter_drops.json"),
        init=False,
    )
    _filter_drops_tag: str = field(default="", init=False)
    # Zeitprotokoll: Sekunden je Zustand des laufenden Tages (siehe
    # StateTimeDaily). Monotone Uhr, damit ein NTP-Sprung nichts verbucht.
    _zeit_je_zustand: dict[str, float] = field(default_factory=dict, init=False)
    _zeit_zuletzt: float = field(default=0.0, init=False)
    _zeit_tag: str = field(default="", init=False)
    _zeit_letzte_sicherung: float = field(default=0.0, init=False)
    _zeit_gesichert: dict[str, float] = field(default_factory=dict, init=False)
    _filter_drops_letzte_sicherung: float = field(default=0.0, init=False)
    # Throttle für Persist-Writes (sonst schreiben wir potenziell jede
    # Sekunde — unnötiger Flash-Wear auf der SSD). Wir persistieren nur
    # wenn der Gain sich um ≥0.02 verschoben hat ODER ≥60s seit dem
    # letzten Write vergangen sind.
    _last_persisted_gain: float = field(default=-1.0, init=False)
    _last_persisted_gain_at: float = field(default=0.0, init=False)
    # Audio-Clipping-Watchdog State. Trackt seit wann der RX-Pegel im
    # roten Bereich (≥-3 dBFS) hängt — wenn das 30 s anhält, ntfy.
    # _last_audio_clip_ntfy_at: Throttle damit nicht alle 30 s erneut.
    _audio_clip_since: float | None = field(default=None, init=False)
    _last_audio_clip_ntfy_at: float = field(default=0.0, init=False)
    # SWR-Vorwarn-Watchdog (Soft-Stufe vor dem Hard-Lock).
    # Trackt seit wann SWR > swr_warn aber < swr_max. Bei nachhaltigem
    # Überschreiten ntfy-Push mit dem aktuellen Wert; Throttle 10 min.
    # _swr_warn_since=None heißt aktuell unter Schwelle.
    _swr_warn_since: float | None = field(default=None, init=False)
    _last_swr_warn_ntfy_at: float = field(default=0.0, init=False)
    # SWR-Runaway-Handling (Sebastian 2026-05-24): Live-PTT-Cut bei
    # SWR >= swr_max waehrend laufendem TX. Pre-TX-Guard greift nicht
    # weil hw.swr zwischen Bursts auf den RX-Default 1.0 zurueckfaellt
    # und der naechste _check_guards den Overshoot nicht sieht.
    # Flag verhindert Push-Spam wenn der gleiche TX-Burst mehrfach
    # gepollt wird vor PTT auf False geht.
    _swr_runaway_active: bool = field(default=False, init=False)
    # (Zeit, SWR) aus den eigenen Bursts, fuer den Mittelwert je QSO
    _swr_burst_proben: list[tuple[float, float]] = field(default_factory=list, init=False)
    # Die Sperre stammt von einer SWR-Notabschaltung im Burst. Im Empfang
    # liest das Rig wieder 1,0; ohne dieses Merkmal hielt der Sperr-Waechter
    # die Lage fuer geheilt und gab nach zehn Minuten wieder frei, bis zu
    # dreimal je Stunde in dieselbe kaputte Antenne. Nur "Entsperren" von
    # Hand nimmt es zurueck.
    _swr_cut_gesperrt: bool = field(default=False, init=False)
    # SWR-Settling-Period (Sebastian 2026-05-24): nach jedem PTT-On
    # braucht das IC-7300-SWR-Meter ~1-2 s bis es den AKTUELLEN Wert
    # misst — vorher liefert es noch Peak-Hold vom letzten Burst
    # (z.B. 2.88 vom 20m-TX im Cache obwohl wir jetzt 15m senden mit
    # echtem SWR 1.0). Innerhalb der Settling-Period werden SWR-
    # Readings vom Live-Cut-Check ignoriert.
    _ptt_on_at: float = field(default=0.0, init=False)
    # ALC-Vorwarn-Watchdog. Analog zu SWR: erste Stufe ist Push, zweite
    # ist Hard-Cap. Throttle ebenfalls 10 min damit's nicht spammt wenn
    # der ALC-Loop noch nachjustiert.
    _alc_warn_since: float | None = field(default=None, init=False)
    _last_alc_warn_ntfy_at: float = field(default=0.0, init=False)
    # v0.22.0 — DX-Operating-Location GPS-Detection.
    # _gps_country_pending: aktuell detektiertes Land (kann von home_country
    # ODER aktuellem current_operating_country abweichen).
    # _gps_country_consistent_since: monotonic time ab wann dieses Land
    # erstmals erkannt wurde. Erst nach 30 min konsistenter Detection +
    # mismatch zu current setting wird eine ntfy-Push ausgeloest.
    # _gps_last_pushed_country: gegen welches Land wir zuletzt geponst
    # haben — Anti-Spam (kein wiederholter Push fuer dasselbe Land).
    _gps_country_pending: str | None = field(default=None, init=False)
    _gps_country_consistent_since: float = field(default=0.0, init=False)
    _gps_last_pushed_country: str | None = field(default=None, init=False)
    integrations: IntegrationContainer = field(default_factory=IntegrationContainer, init=False)
    # Failure-defaults: before the first _refresh_hardware_state() we want
    # every guard to FAIL, not pass. That way a control-button pressed
    # in the brief window between start() and the first slot can't TX on
    # made-up "no GPS yet, all good" defaults.
    _hardware_state: HardwareState = field(
        default_factory=lambda: HardwareState(
            gps_fix_mode=0,           # no fix until proven otherwise
            time_offset_s=99.0,       # out of bounds until chrony reports
            swr=9.9,                  # implausibly high
            alc_pct=100,              # implausibly high
            battery_v=0.0,            # critically low
            cpu_temp_c=999.0,         # critically hot
            audio_drift_samples=10_000,
        ),
        init=False,
    )

    # ------------------------------------------------------------------ init
    def __post_init__(self) -> None:
        self.state_machine = StateMachine(
            ctx=MachineContext(
                callsign=self.config.operator.callsign,
                my_grid=self.config.operator.default_locator or "AA00",
                cq_directed=(self.config.operating.cq_directed or "").upper(),
                home_country=self.config.operator.home_country,
                current_operating_country=self.config.operator.current_operating_country,
                current_operating_suffix=self.config.operator.current_operating_suffix,
            ),
            limits=GuardLimits(
                swr_max=self.config.operating.swr_max,
                alc_max=self.config.operating.alc_max,
                rig_link_max_age_s=self.config.operating.rig_link_max_age_s,
                battery_min_v=self.config.operating.battery_min_v,
                dial_tolerance_hz=self.config.operating.dial_tolerance_hz,
            ),
            qso_max_stale_slots=self.config.operating.qso_max_stale_slots,
            qso_max_cq_resends=self.config.operating.qso_max_cq_resends,
            qso_max_report_resends=self.config.operating.qso_max_report_resends,
            qso_failed_cooldown_s=float(
                self.config.operating.qso_failed_cooldown_min * 60
            ),
            qso_failed_cooldown_went_silent_multiplier=(
                self.config.operating.qso_failed_cooldown_went_silent_multiplier
            ),
            qso_failed_cooldown_repeat_multiplier=(
                self.config.operating.qso_failed_cooldown_repeat_multiplier
            ),
            qso_failed_cooldown_max_s=float(
                self.config.operating.qso_failed_cooldown_max_min * 60
            ),
            qso_report_extra_resends=self.config.operating.qso_report_extra_resends,
            qso_report_extra_resend_snr_db=(
                self.config.operating.qso_report_extra_resend_snr_db
            ),
            qso_report_extra_resend_psk_snr_db=(
                self.config.operating.qso_report_extra_resend_psk_snr_db
            ),
        )
        self._action_handlers = {
            "TX_MESSAGE": self._do_tx_message,
            "STOP_TX": self._do_stop_tx,
            "LOG_QSO": self._do_log_qso,
            "TX_LOCKED": self._do_tx_locked,
            "QSO_BAIL": self._do_qso_bail,  # v0.15.0
        }

    # ------------------------------------------------------------------ public API
    async def start(self) -> None:
        """Connect to hardware and launch the background tasks."""
        # Globale integrations.* aus dem aktiven Operator spiegeln,
        # BEVOR _init_integrations laeuft — sonst initialisiert sich
        # QRZ/ntfy mit den Default-/Alt-Werten der YAML statt mit den
        # Operator-Credentials.
        try:
            self._sync_global_integrations_from_operator(self.config.operator)
        except ValueError:
            # operators leer (Wizard-Mode) — Sync uebergangen
            pass
        self._init_integrations()
        await self._hydrate_from_db()
        self._qrz_historie_laden()
        # v0.36.0 — beim Start frueher gespillte (nicht-geloggte) QSOs
        # nachtragen, falls die DB beim letzten Lauf voll/locked war.
        try:
            await self._drain_spilled_qsos()
        except Exception as exc:  # noqa: BLE001
            log.warning("QSO-Spill-Drain beim Start fehlgeschlagen: %s", exc)
        if self._active_antenna is None and self.config.antennas:
            self._active_antenna = self.config.antennas[0].name
        self._tx_power_w = self.config.operator.default_power_w
        # Start mit Config-Default, dann ggf. persistierten Wert drüberlegen
        # damit Cold-Start dort weitermacht wo der letzte Service aufhörte.
        self._audio_gain = float(self.config.operating.audio_gain)
        # RX-Audio-Peak-Hold mit Decay — verhindert dass die UI-Anzeige
        # zwischen FT8-Burst (~-6 dBFS) und Pause (~-45 dBFS) wild flackert.
        # Peak springt instant nach oben, decayed dann 6 dB/sec runter
        # bis zum aktuellen RMS. Klassisches VU-Meter-Verhalten.
        self._rx_audio_dbfs_peak: float | None = None
        self._rx_audio_dbfs_peak_ts: float = 0.0
        self._load_runtime_state()
        # TX-Power Safety-Floor bei Boot (Sebastian 2026-05-24, v0.2.3):
        # Egal was die runtime_state.json oder operator.default_power_w
        # vorgeben — wenn der Wert oberhalb effective_max/2 liegt, runter
        # clampen. Variante B: QRP-Werte darunter bleiben unangetastet.
        # Active-Band ist hier noch unbekannt (rig poll noch nicht gelaufen),
        # daher faellt _compute_safe_default_power_w auf rig.effective_max
        # zurueck — sicher und konservativ.
        # _last_rig_hamlib_id setzen damit on_config_changed spaeter
        # Rig-Wechsel detecten kann.
        try:
            self._last_rig_hamlib_id = self.config.rig.hamlib_id
        except Exception:
            self._last_rig_hamlib_id = None
        await self._apply_tx_power_safety_floor("boot")
        # boot_mode wiederherstellen — auto_answer/auto_cq lebten bisher
        # nur in-memory und gingen bei jedem Service-Restart verloren.
        # Sebastians Beobachtung: "Hunting plötzlich aus".
        # Erfolgs-Cooldowns aus dem Logbuch zurueckholen, sonst ist nach
        # jedem Update jede gerade gearbeitete Station wieder freigegeben.
        await self._restore_qso_cooldowns()
        await self._restore_slot_parity()
        await self._restore_hunt_outcomes()
        await self._restore_fehlversuche()
        await self._restore_offene_qsos()
        self._restore_psk_cache()
        self._restore_filter_drops()
        bm = self.config.operating.boot_mode
        if bm in ("hunt", "cq+hunt"):
            self.state_machine.set_auto_answer(True)
        if bm in ("cq", "cq+hunt"):
            # Im CQ-Modus zünden wir den Run NICHT automatisch beim Boot
            # — der State-Machine braucht einen Hardware-Guard-Check, der
            # erst nach dem ersten Slot-Tick zuverlässig läuft. Wir
            # setzen nur das auto_cq-Flag; der nächste Slot kümmert
            # sich um den ersten TX.
            self.state_machine.ctx.auto_cq = True
        if bm != "off":
            log.info(
                "boot_mode=%s wiederhergestellt: auto_cq=%s, auto_answer=%s",
                bm, self.state_machine.ctx.auto_cq, self.state_machine.ctx.auto_answer,
            )
        await self._betriebsart_vom_letzten_lauf()
        # FT4 mode needs a 7.5-s slot clock. The default-constructed
        # SlotClock is 15-s (FT8); recreate it for FT4. Tests inject a
        # FakeSlotClock with its own slot_seconds, so only swap when
        # the caller left us the real-time SlotClock default.
        if isinstance(self.slot_clock, SlotClock) and self.config.operating.mode == "FT4":
            from .slot_clock import FT4_SLOT_SECONDS
            # set_slot_seconds statt Objekt-Austausch: identische Mechanik wie
            # der Live-Hot-Reload (on_config_changed), eine Quelle der Wahrheit.
            self.slot_clock.set_slot_seconds(FT4_SLOT_SECONDS)
            log.info(
                "FT4 mode active (Audit F6 v0.4.0): 7.5s slots, "
                "decode_slot_ft4 + synth_message_ft4 wired."
            )
        # rig.connect() can fail if rigctld isn't running yet (e.g. rig not
        # plugged in at boot). Don't crash the orchestrator over it — the
        # rig_poll_loop's _ensure_connected reconnects automatically when
        # rigctld comes online, and the rig snapshot stays at its disconnected
        # defaults in the meantime.
        try:
            await self.rig.connect()
        except Exception as exc:
            log.warning("rig.connect() failed at boot (rigctld down?): %s — will retry in poll loop", exc)
        else:
            # PTT beim Start raeumen (Audit 2026-09-06 B3). Der Panic vor dem
            # Self-Update-Restart deckt nur den geplanten Neustart; nach
            # Watchdog-Kill, OOM oder Crash mitten im Burst haelt rigctld
            # PTT, und bis hierher raeumte erst der PTT-Stuck-Watchdog nach
            # max_ptt_s + 2 s auf — mit Boot und RestartSec rund 30 s
            # Dauertraeger. self_update.md, Lesson 3: "Idle = state machine
            # AND physical state". Best-effort: rigctld kann hier noch
            # nicht bereit sein, dann faengt es der Rig-Poll beim ersten
            # brauchbaren Snapshot (_boot_ptt_checked).
            try:
                await self.rig.set_ptt(False)
            except Exception as exc:
                log.warning("boot PTT-off failed (rigctld not ready?): %s", exc)
        # Sebastian v0.4.2: nach erfolgreichem Connect Rig-Dial auf
        # die mode-passende Sub-Band-Freq setzen. FT4 hat eigene Sub-
        # Bänder (z.B. 14.080 vs 14.074 MHz auf 20m). Ohne diesen
        # Hook bliebe der Pi auf der FT8-Dial-Freq auch bei mode=FT4.
        try:
            await self._ensure_dial_matches_mode("boot")
        except Exception as exc:
            log.warning("boot ensure_dial_matches_mode failed: %s", exc)
        # Sebastian-Bugfix v0.5.1: DecodePipeline-Band-Resolver wireup.
        # Vorher war band_hint statisch auf config.bands[0].name gesetzt
        # → bei Sebastian's Config (bands=[20m,15m,...]) wurden alle
        # Decodes (und damit alle QSO-Log-Eintraege + ntfy-Pushes) als
        # "20m" geloggt obwohl der Pi auf 15m FT4 stand. Resolver
        # liefert live den aktiven Band-Namen aus rig.freq_hz.
        if hasattr(self.decode_source, "band_resolver"):
            self.decode_source.band_resolver = self._resolve_current_band_name
        # Zweistufiger Decoder (2026-09-06): Stufe 2 reicht ihre Funde hier
        # nach — UI, DB, PSK und State-Machine, siehe _ingest_late_decodes.
        if hasattr(self.decode_source, "late_pass_sink"):
            # setattr: decode_source ist als Callable typisiert, die echte
            # Pipeline hat die Attribute (gleiches Muster wie decoder_mode).
            setattr(self.decode_source, "late_pass_sink", self._ingest_late_decodes)
            setattr(self.decode_source, "two_stage",
                    bool(getattr(self.config.operating, "decoder_late_pass", True)))
            setattr(self.decode_source, "late_ldpc_pct",
                    int(getattr(self.config.operating, "decoder_late_ldpc_pct", 250)))
            setattr(self.decode_source, "jt9_enabled",
                    bool(getattr(self.config.operating, "decoder_jt9", True)))
            setattr(self.decode_source, "jt9_depth",
                    int(getattr(self.config.operating, "decoder_jt9_depth", 2)))
            setattr(self.decode_source, "jt9_ft4", bool(getattr(self.config.operating, "decoder_jt9_ft4", True)))
            setattr(self.decode_source, "jt9_ap", bool(getattr(self.config.operating, "decoder_jt9_ap", True)))
            setattr(self.decode_source, "jt9_ap_flags", int(getattr(self.config.operating, "decoder_jt9_ap_flags", 1)))
        self._spawn(self.gps.run_forever(), name="gpsd")
        self._spawn(self._slot_loop(), name="slot-loop")
        self._starte_vorab_decode_falls_noetig()
        self._rig_poll_ausgefallen = False
        self._spawn(self._rig_poll_mit_neustart(), name="rig-poll")
        if self.config.operating.mode_watchdog_min > 0:
            self._spawn(self._mode_watchdog_loop(), name="mode-watchdog")
            self._spawn(self._sperr_waechter_loop(), name="sperr-waechter")
            self._spawn(self._upload_stau_waechter_loop(), name="upload-stau-waechter")
        self._spawn(self._daily_summary_loop(), name="daily-summary")
        self._spawn(self._monats_pruefung_loop(), name="monats-pruefung")
        if self.db_enabled and Path("/sys/class/thermal/thermal_zone0/temp").exists():
            self._spawn(self._pi_waerme_loop(), name="pi-waerme")
        self._spawn(self._psk_bandaktivitaet_loop(), name="psk-bandaktivitaet")
        self._spawn(self._rotor_loop(), name="rotor-nachfuehrung")
        self._spawn(self._continent_prior_loop(), name="continent-prior")
        self._starte_zentrale_falls_konfiguriert()
        self._spawn(self._dx_cluster_hint_loop(), name="dx-cluster-hint")
        self._starte_logbuch_uploads_falls_noetig()
        if self.config.integrations.qrz.logbook_api_key:
            self._spawn(self._qrz_logbook_sync_loop(), name="qrz-logbook-sync")
        self.starte_eqsl_loop_falls_noetig("Start")
        self.starte_lotw_loop_falls_noetig("Start")
        self.starte_qsl_inbox_loop_falls_noetig("Start")
        # v0.22.0 — GPS-based DX-country detection loop
        self._spawn(self._gps_country_detect_loop(), name="gps-country-detect")
        # Audit 2026-09-06 A4: der AP-Fallback wurde von NICHTS ausgeloest —
        # die Unit sagte "started by ft8-controller", der Controller kannte
        # sie nicht. Sebastian stand am 06.09. vor dem Pi ohne WLAN und ohne AP.
        self._spawn(self._ap_fallback_loop(), name="ap-fallback")
        # v0.10.0: PSK-Reciprocity-Refresh — alle paar Minuten fetchen
        # wer uns recently gehört hat. Nur wenn explizit aktiviert (Default
        # aus) UND PSK-Client überhaupt enabled ist (kein Punkt zu fetchen
        # ohne Upload-Counterpart).
        if (
            self.config.operating.psk_reciprocity_enabled
            and self.integrations.psk_reporter is not None
            and self.integrations.psk_reporter.enabled
        ):
            self._spawn(self._psk_reciprocity_refresh_loop(), name="psk-reciprocity-refresh")

        # v0.13.0 — Blitzortung: WS-Reader + Storm-Watchdog. Beide nur
        # wenn der User die Integration aktiviert hat. WS-Reader feedet
        # das in-memory Strike-Ringbuffer im BlitzortungClient, der
        # Watchdog pollt periodisch is_storm_nearby(gps) und schickt
        # ntfy bei Treffer (mit Throttle).
        if (
            self.config.integrations.blitzortung.enabled
            and self.integrations.blitzortung is not None
        ):
            self._spawn(self._blitzortung_ws_loop(), name="blitzortung-ws")
            self._spawn(self._blitzortung_watchdog_loop(), name="blitzortung-watchdog")

        # v0.14.0 — Solar-Refresh-Loop. hamqsl-Cache hat 30 min TTL, wir
        # holen alle 30 min frisch und spiegeln in _band_conditions_*.
        # Wenn hamqsl-Integration aus → leere Conditions → Tier `band_open`
        # liefert 0 (no boost), kein Crash.
        if self.integrations.hamqsl is not None and self.integrations.hamqsl.enabled:
            self._spawn(self._solar_refresh_loop(), name="solar-refresh")
            # 2026-09-28: nur noch auf Wunsch (integrations.pfad_vorhersage).
            if getattr(self.config.integrations, "pfad_vorhersage", False):
                self._spawn(self._pfad_vorhersage_loop(), name="pfad-vorhersage")

        # v0.38.0 — taegliche Wartung: Telemetrie-Retention (DATA-M1) +
        # QSO-DB-Backup (DATA-C3). Schuetzt die unersetzlichen Logdaten
        # und verhindert das SD-voll→Korruption-Szenario.
        if self.db_enabled:
            self._spawn(self._maintenance_loop(), name="db-maintenance")

        # v0.19.0 — DXpedition-Schedule-Sync (Watchlist-Auto-Add + ntfy
        # 24h-Reminder). Laeuft immer, harmlos wenn Schedule leer.
        self._spawn(self._dxpedition_schedule_loop(), name="dxpedition-schedule")
        # v0.19.1 — NG3K Auto-Import (alle 6h). Manuelle Eintraege
        # werden NICHT ueberschrieben (source-Feld unterscheidet).
        self._spawn(self._dxped_ng3k_import_loop(), name="dxped-ng3k-import")

        # systemd liveness-watchdog: nur schedulen wenn unter systemd
        # mit NotifyAccess+WatchdogSec gestartet (NOTIFY_SOCKET env).
        # In Tests / Workstation-runs ist die env nicht da → wir sparen
        # uns den Task komplett. sdnotify.notify() wäre eh no-op,
        # aber wir wollen auch keinen idlen Task.
        if os.environ.get("NOTIFY_SOCKET"):
            self._sd = sdnotify.SystemdNotifier()
            self._spawn(self._sd_heartbeat_loop(), name="sd-heartbeat")
            # READY=1 signalisiert systemd: orchestrator ist fully
            # wired, bg tasks laufen, FastAPI gleich am yield. Type=
            # notify-unit wartet darauf bevor "active" gemeldet wird.
            self._sd.notify("READY=1")
            log.info("sd_notify: READY=1 (systemd liveness aktiv, WATCHDOG alle 10s)")

    _PI_WAERME_TAKT_S: typing.ClassVar[int] = 60

    async def _pi_waerme_loop(self) -> None:
        """Schreibt einmal je Minute Temperatur, Luefter, Takt und Throttle-Fahnen.

        Seit 31.10.2026: get_throttled zeigte 0xe0000 (Temperaturgrenze seit
        dem Start erreicht), aber wann und wobei, hielt nichts fest. Die
        Fahnen 16-19 bleiben bis zum Neustart stehen; die erste Zeile, in der
        sie auftauchen, datiert das Ereignis auf die Minute. Fail-soft.
        """
        from ..db.models import PiWaermeLog
        from ..util.system_health import (
            _read_cpu_temp, _read_throttled, read_arm_mhz, read_fan_rpm,
        )
        while True:
            try:
                hex_str, _ = await _read_throttled()
                async with session_scope() as s:
                    s.add(PiWaermeLog(
                        ts=datetime.now(UTC), temp_c=_read_cpu_temp(),
                        luefter_upm=read_fan_rpm(), takt_mhz=read_arm_mhz(),
                        throttled=int(hex_str, 16) if hex_str else None,
                        last_1min=os.getloadavg()[0]))
            except Exception as exc:
                log.debug("Pi-Waerme nicht gespeichert: %s", exc)
            await asyncio.sleep(self._PI_WAERME_TAKT_S)

    async def _sd_heartbeat_loop(self) -> None:
        """Pingt systemd alle 10 s damit WatchdogSec=30 nicht greift.

        1/3 des WatchdogSec-Werts ist die übliche Empfehlung — gibt 2
        verpasste heartbeats Spielraum.

        BEWUSST KEIN try/except außen rum. Wenn der event-loop hängt
        oder diese task selbst stirbt, MUSS systemd den Prozess killen
        — das ist genau der Sinn eines liveness-watchdogs. Defensive
        catch hier würde die Detektion blind machen.
        """
        while True:
            await asyncio.sleep(10)
            self._sd.notify("WATCHDOG=1")

    def _init_integrations(self) -> None:
        """Wire up online integration clients from AppConfig.

        Failures here are non-fatal: any client we can't construct stays
        ``None`` and the routes return empty payloads.
        """
        i = self.config.integrations
        c = IntegrationContainer()
        try:
            c.qrz = QrzClient(
                user=i.qrz.user, password=i.qrz.password, enabled=i.qrz.enabled
            )
        except Exception as exc:
            log.warning("qrz client init: %s", exc)
        try:
            c.hamqth = HamQthClient(
                user=i.hamqth.user, password=i.hamqth.password, enabled=i.hamqth.enabled
            )
        except Exception as exc:
            log.warning("hamqth client init: %s", exc)
        try:
            c.hamqsl = HamQslClient(enabled=i.hamqsl.enabled)
        except Exception as exc:
            log.warning("hamqsl client init: %s", exc)
        try:
            c.psk_reporter = PskReporterClient(
                enabled=i.psk_reporter.enabled,
                upload_decodes=i.psk_reporter.upload_decodes,
                my_call=self.config.operator.callsign,
                my_grid=self.config.operator.default_locator or "",
                contact_email=i.psk_reporter.contact_email,
                decoder_software=f"ft8-appliance {_app_version}",
            )
        except Exception as exc:
            log.warning("psk_reporter client init: %s", exc)
        try:
            # Sebastian 2026-06-02: beim Hot-Reload den BESTEHENDEN Client
            # weiterverwenden + nur Felder in-place updaten, NICHT neu bauen.
            # Der ws-Reader und der Watchdog halten eine Referenz auf genau
            # dieses Objekt (+ seinen Strike-Buffer) und lesen sie nur einmal
            # beim Loop-Start. Ein frischer Client wuerde verwaisen — die Loops
            # fuettern/pruefen weiter den alten → eine Radius-Aenderung (z.B.
            # 30→10 km) griffe nie, man bekaeme weiter 25-km-Alarme.
            prev_bz = getattr(getattr(self, "integrations", None), "blitzortung", None)
            if prev_bz is not None:
                prev_bz.enabled = i.blitzortung.enabled
                prev_bz.alarm_radius_km = i.blitzortung.alarm_radius_km
                c.blitzortung = prev_bz
            else:
                c.blitzortung = BlitzortungClient(
                    enabled=i.blitzortung.enabled,
                    alarm_radius_km=i.blitzortung.alarm_radius_km,
                )
        except Exception as exc:
            log.warning("blitzortung client init: %s", exc)
        try:
            c.ntfy = NtfyClient(
                topic=i.ntfy.topic, server=i.ntfy.server, enabled=i.ntfy.enabled
            )
        except Exception as exc:
            log.warning("ntfy client init: %s", exc)
        # DX cluster — opt-in via integrations.dx_cluster.enabled.
        # DxClusterClient.start() creates its own inner task, so we just
        # await it here (returns quickly after spawning the reader task).
        try:
            dxc = self.config.integrations.dx_cluster
            prev_dxc = getattr(getattr(self, "integrations", None), "dx_cluster", None)
            # Sebastian 2026-06-02: bei UNVERAENDERTEN Settings den laufenden
            # Client (+ Reader-Task + Telnet-Login + Spot-Buffer) WEITERVERWENDEN.
            # Sonst hatte jeder Config-Save einen neuen Reader gespawnt OHNE den
            # alten zu stoppen → Task-/Socket-Leak + mehrfache Cluster-Logins
            # mit demselben Call (Cluster kickt dann ggf. wegen Doppel-Login).
            unchanged = (
                prev_dxc is not None
                and prev_dxc.host == dxc.host
                and prev_dxc.port == dxc.port
                and prev_dxc.enabled == dxc.enabled
                and prev_dxc.callsign == self.config.operator.callsign
            )
            if unchanged:
                c.dx_cluster = prev_dxc
            else:
                if prev_dxc is not None:
                    # Alten Reader sauber abbauen (cancelt _task, schliesst Socket).
                    asyncio.create_task(prev_dxc.stop(), name="dx-cluster-stop")
                c.dx_cluster = DxClusterClient(
                    callsign=self.config.operator.callsign,
                    host=dxc.host,
                    port=dxc.port,
                    enabled=dxc.enabled,
                )
                if dxc.enabled:
                    log.warning("starting DX cluster reader: %s:%d", dxc.host, dxc.port)
                    asyncio.create_task(c.dx_cluster.start(), name="dx-cluster-init")
        except Exception as exc:
            log.warning("dx_cluster client init: %s", exc)
        # cty.dat — offline DXCC lookup. Looks for data/cty.dat next to
        # the repo root. Failure is silent (UI degrades to no country flag).
        try:
            cty_path = (
                __import__("pathlib").Path(__file__).resolve().parents[3]
                / "data" / "cty.dat"
            )
            if cty_path.is_file():
                c.cty = CtyDat.load(cty_path)
                log.info("cty.dat loaded (%d entries)", len(c.cty))
        except Exception as exc:
            log.warning("cty.dat load failed: %s", exc)
        self.integrations = c

    def _sync_global_integrations_from_operator(self, op: "OperatorConfig") -> None:
        """Globale integrations.qrz + integrations.ntfy aus dem aktiven
        Operator-Profil spiegeln. Das Frontend liest die globalen
        Felder fuer die "Online-Dienste"-Sektion in der Konfig, der
        QRZ-Logbook-Drain ebenfalls. Damit der Switch wirklich auf
        die Operator-spezifischen Credentials geht, syncen wir hier.

        ntfy-Topic wird per Convention auf ``ft8-{callsign.lower()}``
        gesetzt — pro Operator eigener ntfy-Stream, sonst mischen
        sich die Push-Notifications mehrerer User.

        Bei mehreren Operator-Profilen ist das Profil autoritativ und
        die drei QRZ-Felder werden HART gespiegelt — auch auf None.
        Sonst blieben beim Wechsel auf ein Profil ohne eigene QRZ-
        Credentials die des Vorgaengers stehen und dessen Logbuch bekaeme
        fremde QSOs (Sebastian 2026-07-30: DO3XR haette unter DK9XRs
        Abo hochgeladen). Bei genau einem Profil bleibt der weiche
        Merge: dort ist die globale "Online-Dienste"-Sektion der
        Konfig die einzige Pflegestelle und darf nicht geleert werden.
        """
        qrz = self.config.integrations.qrz
        if len(self.config.operators) > 1:
            qrz.user = op.qrz_user
            qrz.password = op.qrz_password
            qrz.logbook_api_key = op.qrz_logbook_api_key
        else:
            if op.qrz_user is not None:
                qrz.user = op.qrz_user
            if op.qrz_password is not None:
                qrz.password = op.qrz_password
            if op.qrz_logbook_api_key is not None:
                qrz.logbook_api_key = op.qrz_logbook_api_key
        # ntfy-Topic pro PERSON, nicht pro On-Air-Call (v0.28.1): base_call
        # strippt /AM, /MM, DX-Prefixe → DO3XR und DO3XR/AM teilen das Topic
        # "ft8-do3xr". Sonst haette /AM ein "ft8-do3xr/am"-Topic — Slash ist
        # in ntfy ungueltig UND niemand waere drauf subscribed.
        ntfy = self.config.integrations.ntfy
        ntfy.topic = f"ft8-{base_call(op.callsign).lower()}"

    def starte_eqsl_loop_falls_noetig(self, anlass: str) -> bool:
        """Den eQSL-Loop anwerfen, sobald irgendein Operator Zugangsdaten hat.

        Muss von JEDEM Weg gerufen werden, ueber den Zugangsdaten in die
        Konfiguration kommen. Der erste Anlauf haengte nur an
        ``on_config_changed`` — und genau den ruft der Hauptweg nicht auf:
        ``PATCH /operators/{call}`` speichert und laedt die Integrationen
        neu, mehr nicht. Die Zugangsdaten standen also in der Datei, der
        Upload lief trotzdem erst nach dem naechsten Neustart, ohne dass
        irgendwo etwas fehlschlug (2026-09-14, derselbe Fehler wie beim
        Konfig-Historienschreiber zwei Tage zuvor).
        """
        if not self.db_enabled:
            return False
        laeuft = any(
            t.get_name() == "eqsl-drain" and not t.done() for t in self._bg_tasks
        )
        if laeuft:
            return False
        if not any((o.eqsl_user and o.eqsl_password) or o.eqsl_konten
                   for o in self.config.operators):
            return False
        log.info("%s: eQSL-Drain-Loop wird gestartet", anlass)
        self._spawn(self._eqsl_drain_loop(), name="eqsl-drain")
        return True

    # ------------------------------------------------ eQSL-Posteingang

    # Abgleich der Liste: stuendlich. Bis 18.09. zweimal am Tag — dann hing
    # eine Karte, die die Gegenstation am QSO-Tag schickte (206 von 300),
    # bis zu zwoelf Stunden, ehe sie auf dk9xr.de erschien. Nach dem ersten
    # Lauf fragt der Abruf nur ``RcvdSince`` ab, das sind ein paar Zeilen.
    # eQSL nennt fuer DownloadInBox keine Grenze (DownloadInBox.txt, Stand
    # 12.10.2025); das Tempolimit gilt den Bildern (GeteQSL.txt).
    # Gemessen wird in Runden: alle zwei Runden, also etwa alle 70 Minuten.
    _QSL_LISTE_INTERVALL_S: typing.ClassVar[float] = 3600.0
    # Bilder tropfen einzeln herein. eQSL verlangt langsamer als sechs je
    # Minute; 12 s halten das ein. Mehr als _QSL_JE_RUNDE am Stueck holen
    # wir nicht — ganze Posteingaenge abzuraeumen ist dort ausdruecklich
    # unerwuenscht, und die Karten laufen ohnehin nicht weg.
    _QSL_JE_RUNDE: typing.ClassVar[int] = 25
    _QSL_RUNDE_PAUSE_S: typing.ClassVar[float] = 1800.0
    _QSL_MAX_VERSUCHE: typing.ClassVar[int] = 3
    # Wie weit zurueck eine Karte als "frisch eingetroffen" gilt und
    # damit Vorrang vor dem Altbestand behaelt. Deckt den Upload-Verzug
    # der Gegenstationen ab: 206 der letzten 300 Karten kamen am QSO-Tag,
    # 39 weitere binnen zwei Tagen.
    _QSL_FRISCH_TAGE: typing.ClassVar[int] = 3

    def qsl_verzeichnis(self) -> Path:
        """Wo die Kartenbilder liegen. Neben der Datenbank, nicht im Repo."""
        return self._qsl_dir

    def _starte_zentrale_falls_konfiguriert(self) -> None:
        """Meldungen an die Zentrale, nur mit ``zentrale.url`` und ``zentrale.token``."""
        z = self.config.zentrale
        if not (self.db_enabled and z.url and z.token):
            return
        from ..zentrale.sender import Zentrale

        self._zentrale = Zentrale(z.url, z.token, grid=z.grid,
                                  mit_rufzeichen=z.rufzeichen_zeigen,
                                  qsl_verzeichnis=self.qsl_verzeichnis)
        log.info("Zentrale: Station meldet an %s", z.url)
        self._spawn(self._zentrale.lauf(), name="zentrale")

    def starte_qsl_inbox_loop_falls_noetig(self, anlass: str) -> bool:
        """Wie bei eQSL und LoTW: von JEDEM Konfigurationsweg aufrufbar."""
        if not self.db_enabled:
            return False
        if any(t.get_name() == "qsl-inbox" and not t.done() for t in self._bg_tasks):
            return False
        if not any(o.eqsl_user and o.eqsl_password for o in self.config.operators):
            return False
        log.info("%s: eQSL-Posteingang wird abgeglichen", anlass)
        self._spawn(self._qsl_inbox_loop(), name="qsl-inbox")
        return True

    async def _qsl_inbox_loop(self) -> None:
        """Liste abgleichen und Bilder nachholen, beides gemaechlich."""
        await asyncio.sleep(20.0)
        # Erst nachsehen, ob vom letzten Lauf Bilder ohne Eintrag liegen.
        try:
            await self._qsl_waisen_einsammeln()
        except Exception as exc:                        # pragma: no cover
            log.debug("Waisensuche uebersprungen: %s", exc)
        letzter_abgleich = 0.0
        while True:
            try:
                jetzt = time.monotonic()
                if jetzt - letzter_abgleich >= self._QSL_LISTE_INTERVALL_S:
                    for op in self._qsl_operatoren():
                        await self._qsl_liste_abgleichen(op)
                    letzter_abgleich = jetzt
                await self._qsl_bilder_nachholen()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("eQSL-Posteingang: %s", exc)
            await asyncio.sleep(self._QSL_RUNDE_PAUSE_S)

    def _qsl_operatoren(self) -> list:
        """Wessen eQSL-Posteingang diese Station abholt: nur der aktive Operator.

        Bis 2026-11-14 lief der Abgleich fuer jeden Operator mit Zugangsdaten.
        Seit es zwei Stationen gibt, die beide Operatoren in der Konfiguration
        haben, holte jede beide Posteingaenge: doppelte Meldungen, und der
        MK2-Pi lud Raymonds 7857 Karten ein zweites Mal herunter, gegen das
        Tempolimit von eQSL.
        """
        op = self.config.operator
        return [op] if op is not None and op.eqsl_user and op.eqsl_password else []

    async def _qsl_liste_abgleichen(self, op) -> None:
        """Neue Bestaetigungen in die Datenbank uebernehmen.

        Beim ersten Lauf kommt der ganze Posteingang, danach nur noch,
        was seit dem juengsten bekannten Eingang dazukam — ``RcvdSince``
        filtert bei eQSL auf den Eingangszeitpunkt, nicht auf das
        QSO-Datum.
        """
        from sqlalchemy import func, select

        from ..db import session_scope
        from ..db.models import QslKarte
        from ..integrations.eqsl_inbox import EqslInboxError, hole_inbox

        async with session_scope() as s:
            bekannt = (await s.execute(
                select(func.count()).select_from(QslKarte)
                .where(QslKarte.user_callsign == op.callsign)
            )).scalar() or 0
            juengste = (await s.execute(
                select(func.max(QslKarte.empfangen_am))
                .where(QslKarte.user_callsign == op.callsign)
            )).scalar()

        seit = None
        if bekannt and juengste and len(juengste) == 8:
            # Einen Tag zurueck, damit nichts durchfaellt, was am selben
            # Tag spaeter noch eintraf.
            tag = datetime.strptime(juengste, "%Y%m%d").replace(tzinfo=UTC)
            seit = tag - timedelta(days=1)

        try:
            eintraege = await hole_inbox(
                op.eqsl_user, op.eqsl_password, seit=seit,
                qth_nickname=op.eqsl_qth_nickname,
            )
        except EqslInboxError as exc:
            log.warning("eQSL-Posteingang %s: %s", op.callsign, exc)
            return

        neu = 0
        async with session_scope() as s:
            vorhanden = {r[0] for r in (await s.execute(
                select(QslKarte.schluessel)
                .where(QslKarte.user_callsign == op.callsign)
            )).all()}
            # Der Schluessel (Call, Tag, Minute, Band, Modus) ist in der
            # Tabelle eindeutig, kennt aber den Operator nicht. Bestaetigt
            # eine Gegenstation beide Operatoren in derselben Minute, warf
            # der zweite Abgleich bis 2026-11-14 einen IntegrityError; die
            # ganze Charge fiel zurueck, und weil der Stand nie vorrueckte,
            # wiederholte sich das alle 30 Minuten. Der zweite Eintrag
            # bekommt jetzt den Operator angehaengt.
            fremd = {r[0] for r in (await s.execute(
                select(QslKarte.schluessel)
                .where(QslKarte.user_callsign != op.callsign)
            )).all()}
            for e in eintraege:
                schluessel = e.schluessel
                if schluessel in fremd:
                    schluessel = f"{schluessel}|{op.callsign}"
                if schluessel in vorhanden:
                    continue
                s.add(QslKarte(
                    schluessel=schluessel, call=e.call, qso_date=e.qso_date,
                    time_on=e.time_on, band=e.band, mode=e.mode,
                    user_callsign=op.callsign, empfangen_am=e.empfangen_am,
                    gridsquare=e.gridsquare, nachricht=e.nachricht,
                ))
                vorhanden.add(schluessel)
                neu += 1
        log.info("eQSL-Posteingang %s: %d Eintraege geprueft, %d neu (bekannt: %d)",
                 op.callsign, len(eintraege), neu, bekannt)
        if neu and bekannt:
            # Beim Erstabgleich nicht melden — sonst kaeme eine Nachricht
            # ueber mehrere tausend "neue" Karten.
            self._alert_qsl_neu(op.callsign, neu)

    def _alert_qsl_neu(self, callsign: str, anzahl: int) -> None:
        """Ein leiser Hinweis aufs Handy — genau dafuer ist das gebaut.

        Raymond soll nicht bei eQSL nachsehen muessen, ob etwas gekommen
        ist. Deshalb ``low``: eine Information, kein Alarm.
        """
        if not (self.integrations.ntfy and self.integrations.ntfy.enabled):
            return
        try:
            asyncio.create_task(self.integrations.ntfy.notify(
                _t("qsl.neu.body", anzahl=anzahl),
                title=_t("qsl.neu.title", callsign=callsign),
                priority="low",
                tags=["postbox"],
            ))
        except Exception as exc:                        # pragma: no cover
            log.debug("QSL-Hinweis nicht gesendet: %s", exc)

    async def _qsl_bilder_nachholen(self) -> None:
        """Fehlende Kartenbilder holen — einzeln, mit Abstand.

        Reihenfolge in zwei Stufen. **Frisch Eingetroffenes zuerst**: Wer
        den Posteingang aufschlaegt, will sehen, was gerade hereinkam,
        nicht eine Karte von 1976.

        **Im Altbestand dann Stationen, die noch gar nicht zu sehen sind.**
        Die Galerie zeigt je Station eine Kachel. Rein chronologisch holt
        der Lauf unterwegs staendig die zweite, achte, achtundzwanzigste
        Karte einer Station, deren Kachel laengst dasteht — jede davon ist
        eine eigene Bestaetigung mit eigener Uhrzeit und eigenem Rapport,
        aber am Bildschirm aendert sie nichts. Bei 4149 Stationen und 6260
        Karten sind das rund 2100 Abrufe, die die Galerie nicht voller
        machen. Sie kommen weiterhin, nur eben spaeter.

        **Je Karte eine eigene, kurze Transaktion.** Der erste Entwurf
        hielt eine Sitzung ueber die ganze Runde offen — bei 25 Karten mit
        je zwoelf Sekunden Abstand sind das fuenf Minuten. Das naechste
        Self-Update startete den Dienst mittendrin neu, die Transaktion
        verfiel, und auf der Platte lagen 23 Bilder, die in der Datenbank
        niemand kannte. Waisen, die beim naechsten Lauf erneut geholt
        worden waeren — auf Kosten des Tempolimits.
        """
        from sqlalchemy import case, func, select
        from sqlalchemy.orm import aliased

        from ..db import session_scope
        from ..db.models import QslKarte
        from ..integrations.eqsl_inbox import (
            MINDESTABSTAND_S, EqslInboxError, Karteneintrag, hole_karte,
        )

        opern = {o.callsign: o for o in self._qsl_operatoren()}
        if not opern:
            return

        # Stufe 1: was in den letzten Tagen hereinkam, hat immer Vorrang —
        # sonst landet eine heute eingetroffene Karte hinter 4000 alten.
        frisch_ab = (datetime.now(UTC)
                     - timedelta(days=self._QSL_FRISCH_TAGE)).strftime("%Y%m%d")
        frisch = QslKarte.empfangen_am >= frisch_ab

        # Stufe 2: Hat diese Station schon irgendein Bild? Dann ist ihre
        # Kachel da, und ein weiterer Abruf aendert die Galerie nicht.
        k2 = aliased(QslKarte)
        schon_sichtbar = (
            select(1)
            .where(k2.call == QslKarte.call)
            .where(k2.user_callsign == QslKarte.user_callsign)
            .where(k2.datei.is_not(None))
            .exists()
        )

        # Stufe 3: je Station hoechstens EINE Karte pro Runde. Ohne das
        # holt eine noch unsichtbare Station mit vier wartenden Karten alle
        # vier auf einmal — Stufe 2 bewertet sie ja alle als "neue Station",
        # weil sie einmal je Runde ausgewertet wird und nicht je Abruf.
        # Gemessen am 16.09.: 60 von 225 Abrufen gingen so an Stationen,
        # deren Kachel laengst stand.
        rang = func.row_number().over(
            partition_by=(QslKarte.user_callsign, QslKarte.call),
            order_by=(QslKarte.empfangen_am.desc(), QslKarte.qso_date.desc()),
        ).label("rang")
        eine_je_station = (
            select(QslKarte.id.label("kid"), rang)
            .where(QslKarte.datei.is_(None))
            .where(QslKarte.fehler.is_(None))
            .where(QslKarte.versuche < self._QSL_MAX_VERSUCHE)
            .where(QslKarte.user_callsign.in_(list(opern)))
            .subquery()
        )

        # Nur die Arbeitsliste ziehen, dann die Sitzung wieder schliessen.
        async with session_scope() as s:
            auftraege = [
                (k.id, k.user_callsign, Karteneintrag(
                    call=k.call, qso_date=k.qso_date, time_on=k.time_on,
                    band=k.band, mode=k.mode, empfangen_am=k.empfangen_am,
                    gridsquare=k.gridsquare, nachricht=k.nachricht,
                ))
                for k in (await s.execute(
                    select(QslKarte)
                    .join(eine_je_station, eine_je_station.c.kid == QslKarte.id)
                    .where(eine_je_station.c.rang == 1)
                    .order_by(
                        case((frisch, 0), else_=1),
                        case((schon_sichtbar, 1), else_=0),
                        QslKarte.empfangen_am.desc(),
                        QslKarte.qso_date.desc(),
                    )
                    .limit(self._QSL_JE_RUNDE)
                )).scalars()
            ]
        if not auftraege:
            return

        wurzel = self.qsl_verzeichnis()
        geholt = 0
        for karten_id, callsign, eintrag in auftraege:
            op = opern.get(callsign)
            if op is None or not (op.eqsl_user and op.eqsl_password):
                continue
            daten: bytes | None = None
            typ = "image/jpeg"
            harter_fehler: str | None = None
            try:
                daten, typ = await hole_karte(
                    op.eqsl_user, op.eqsl_password, eintrag,
                    qth_nickname=op.eqsl_qth_nickname,
                )
            except EqslInboxError as exc:
                if exc.hart:
                    harter_fehler = str(exc)[:200]
                elif "drosselt" in str(exc):
                    log.info("eQSL drosselt, Kartenabruf pausiert")
                    break
                elif getattr(exc, "netz", False):
                    # eQSL nicht erreicht: Die Runde endet, die Karte bekommt
                    # keinen Versuch angerechnet. Bis 2026-11-14 zaehlte jeder
                    # Netzfehler mit; nach drei Runden ohne Verbindung wurden
                    # die 25 frischesten Karten nie wieder angefragt, ohne
                    # Fehlertext und ohne Zeile im Log.
                    log.warning("eQSL nicht erreichbar, Kartenabruf pausiert: %s", exc)
                    break

            # Erst die Datei, dann der Eintrag — in dieser Reihenfolge gibt
            # es hoechstens eine Datei ohne Eintrag (die beim naechsten Lauf
            # ueberschrieben wird), nie einen Eintrag ohne Datei.
            ziel_rel: str | None = None
            if daten is not None:
                from ..util.atomicfile import atomic_write_with_backup

                endung = {"image/jpeg": ".jpg", "image/png": ".png",
                          "image/gif": ".gif", "image/webp": ".webp"}[typ]
                jahr = eintrag.qso_date[:4]
                if not jahr.isascii() or not jahr.isdigit():
                    jahr = "unbekannt"
                unter = wurzel / op.callsign / jahr
                ziel = unter / (str(karten_id) + endung)
                def schreibe_karte() -> None:
                    unter.mkdir(parents=True, exist_ok=True)
                    atomic_write_with_backup(ziel, daten, mode=0o644)

                await asyncio.to_thread(schreibe_karte)
                ziel_rel = str(ziel.relative_to(wurzel))

            async with session_scope() as s:
                k = (await s.execute(
                    select(QslKarte).where(QslKarte.id == karten_id)
                )).scalar_one_or_none()
                if k is None:
                    continue
                k.versuche += 1
                k.letzter_versuch = datetime.now(UTC)
                if harter_fehler:
                    k.fehler = harter_fehler
                elif ziel_rel:
                    k.datei = ziel_rel
                    k.medientyp = typ
                    k.bytes = len(daten) if daten else None
                    k.geholt_am = datetime.now(UTC)
                    geholt += 1
            await asyncio.sleep(MINDESTABSTAND_S)

        if geholt:
            log.info("eQSL-Karten: %d Bilder geholt", geholt)

    async def _qsl_waisen_einsammeln(self) -> int:
        """Bilder auf der Platte, die kein Eintrag kennt, nachtragen.

        Kann nur entstehen, wenn ein Neustart genau zwischen Dateischreiben
        und Datenbankeintrag faellt. Statt sie erneut von eQSL zu holen —
        was Tempo aus einem knappen Kontingent kostet — werden sie hier
        eingesammelt.
        """
        from sqlalchemy import select

        from ..db import session_scope
        from ..db.models import QslKarte

        wurzel = self.qsl_verzeichnis()
        typen = {".jpg": "image/jpeg", ".png": "image/png", ".gif": "image/gif",
                 ".webp": "image/webp"}

        def lese_bestand() -> dict[tuple[str | None, str], tuple[str, int]]:
            vorhanden: dict[tuple[str | None, str], tuple[str, int]] = {}
            for datei in wurzel.rglob("*"):
                rel = datei.relative_to(wurzel)
                if rel.suffix.lower() not in typen or len(rel.parts) not in (2, 3):
                    continue
                try:
                    if datei.is_file():
                        owner = rel.parts[0] if len(rel.parts) == 3 else None
                        vorhanden[(owner, datei.stem)] = (str(rel), datei.stat().st_size)
                except FileNotFoundError:
                    continue
            return vorhanden

        vorhanden = await asyncio.to_thread(lese_bestand)
        if not vorhanden:
            return 0
        n = 0
        async with session_scope() as s:
            karten = list((await s.execute(select(QslKarte))).scalars())
            legacy_anzahl: dict[str, int] = defaultdict(int)
            for k in karten:
                legacy_anzahl[k.schluessel.partition("|")[0].replace("/", "-")] += 1
            for k in karten:
                if k.datei is not None:
                    continue
                treffer = vorhanden.get((k.user_callsign, str(k.id)))
                legacy = k.schluessel.replace("/", "-")
                if treffer is None and "|" not in legacy and legacy_anzahl[legacy] == 1:
                    treffer = vorhanden.get((None, legacy))
                if not treffer:
                    continue
                pfad, groesse = treffer
                k.datei = pfad
                k.bytes = groesse
                k.medientyp = typen[Path(pfad).suffix.lower()]
                k.geholt_am = datetime.now(UTC)
                n += 1
        if n:
            log.info("eQSL-Karten: %d verwaiste Bilder nachgetragen", n)
        return n

    def reload_active_operator_integrations(self) -> None:
        """Globale Integrations aus dem aktiven Profil neu aufbauen.

        Fuer Aenderungen an den Zugangsdaten des *laufenden* Operators
        (PATCH /operators/{callsign}). Ohne das wuerde der QRZ-Client bis
        zum naechsten Operatorwechsel oder Neustart mit den alten
        Credentials weiterarbeiten — der User traegt neue Daten ein und
        der Upload geht trotzdem noch aufs alte Konto.
        """
        try:
            self._sync_global_integrations_from_operator(self.config.operator)
        except ValueError:
            return  # operators leer (Wizard-Mode)
        self._init_integrations()
        self._starte_logbuch_uploads_falls_noetig()
        # Neue eQSL-Zugangsdaten sollen sofort greifen, nicht erst nach
        # einem Neustart — hierher kommt der PATCH-Weg.
        self.starte_eqsl_loop_falls_noetig("Operator-Zugangsdaten geaendert")
        self.starte_lotw_loop_falls_noetig("Operator-Zugangsdaten geaendert")
        self.starte_qsl_inbox_loop_falls_noetig("Operator-Zugangsdaten geaendert")

    async def switch_operator(self, callsign: str) -> None:
        """Aktiven Operator wechseln (Hot-Swap, Sebastian 2026-05-23).

        Wirkung:
        - active_callsign in der Config wird gesetzt
        - laufender QSO wird abgebrochen (falls einer aktiv)
        - state_machine.ctx wird mit neuer Callsign + Locator + leerer
          Blacklist reinitialisiert
        - _worked_calls / _worked_grids werden neu aus DB geladen
          (gefiltert auf den neuen Operator)
        - QRZ-Client wird mit den neuen Credentials neu initialisiert
        - on_config_changed pflegt die State-Mirror-Felder nach

        Wenn der target callsign nicht in self.config.operators existiert
        → ValueError.
        """
        async with self._config_rmw_lock, self._tx_freigabe_lock:
            self._operator_wechselt = True
            try:
                await self._switch_operator_locked(callsign)
            finally:
                self._operator_wechselt = False

    async def _switch_operator_locked(self, callsign: str) -> None:
        target = callsign.upper().strip()
        cfg = self.config
        if target not in {op.callsign for op in cfg.operators}:
            raise ValueError(f"unknown operator {target!r}")
        if target == cfg.active_callsign:
            return  # no-op
        self._betrieb_gewechselt()
        if self._tx_burst_active or self.state_machine.qso is not None:
            # Den bisherigen Burst vor dem Rufzeichenwechsel beenden.
            await self.rig.set_ptt(False)
        async with self._tx_entscheidung_lock:
            self._uebernehme_operator(target, cfg)
        new_op = cfg.operator
        # Worked-Sets + Blacklist neu hydratisieren (auf neuen User filtern) (sonst inkonsistent in DB)
        await self._hydrate_from_db()
        self._qrz_historie_laden()
        # Integrations (QRZ, ntfy) neu mit den per-Operator-Credentials
        self._init_integrations()
        # Regel seit 2026-11-18 (Sebastian): nach dem Wechsel 50 % dessen, was
        # Rig und Lizenzklasse auf dem aktuellen Band zulassen (IC-7300 50 W,
        # FT-817 2 W) — nicht mehr der feste Profilwert. Mit dem DO3XR-Profil
        # (10 W) lief das MK2 nach einem Wechsel 45 Minuten mit 10 statt 50 W.
        # default_power_w gilt nur noch, wenn das Band fuer die Klasse gar
        # nicht freigegeben ist (dann sendet die Station ohnehin nicht).
        haelfte = self._compute_safe_default_power_w(self._last_active_band)
        self._tx_power_w = haelfte if haelfte is not None else new_op.default_power_w
        # Safety-Floor auch beim Operator-Wechsel: wenn default_power_w
        # des neuen Operators ueber effective_max/2 liegt, runter clampen.
        # Sebastian 2026-05-24 (v0.2.3).
        await self._apply_tx_power_safety_floor("operator_switch")
        await self._persist_config_locked()
        self._betrieb_gewechselt()
        log.info(
            "switch_operator done: active=%s worked=%d blacklist=%d",
            new_op.callsign, len(self._worked_calls),
            len(self.state_machine.ctx.blacklist),
        )
        # v0.28.0 — Pre-Flight im Hintergrund: warnt aufs Handy wenn der
        # neue On-Air-Call nicht sauber in QRZ/ClubLog angelegt ist. Non-
        # blocking (kein Switch-Delay) + single-shot (ClubLog-Firewall-safe).
        self._preflight_task = asyncio.create_task(
            self._preflight_warn(self.effective_tx_call(new_op)),
            name="preflight-warn",
        )

    def _uebernehme_operator(self, target: str, cfg: AppConfig) -> None:
        from ..statemachine.states import State

        sm = self.state_machine
        if sm.qso is not None:
            sm.qso = None
            if sm.state is not State.TX_LOCKED:
                sm.state = State.IDLE
        sm.ctx.recent_logged.clear()
        sm.ctx.recent_qso_ctx.clear()
        sm.ctx.recent_until.clear()
        sm.ctx.worked_until.clear()
        cfg.active_callsign = target
        new_op = cfg.operator
        sm.ctx.callsign = new_op.callsign
        sm.ctx.home_country = new_op.home_country
        sm.ctx.current_operating_country = new_op.current_operating_country
        sm.ctx.current_operating_suffix = new_op.current_operating_suffix
        sm.ctx.my_grid = self.aktueller_locator() or ""
        self._sync_global_integrations_from_operator(new_op)

    async def _preflight_warn(self, call: str) -> None:
        """Hintergrund-Check nach Operator-Wechsel → ntfy bei Setup-Luecke."""
        try:
            res = await self.check_call_setup(call)
        except Exception as exc:
            log.info("preflight-warn uebersprungen (%s)", exc)
            return
        # "info" loest KEINEN Alarm aus (z.B. ClubLog-noch-keine-Aktivitaet).
        probs = [
            f"{label}: {res[svc]['detail']}"
            for svc, label in (("qrz", "QRZ"), ("clublog", "ClubLog"))
            if res[svc]["status"] in ("not_set_up", "warn", "error")
        ]
        if not probs:
            return
        ntfy = getattr(self.integrations, "ntfy", None)
        if ntfy is None:
            return
        try:
            await ntfy.notify(
                "\n".join(probs),
                title=_t("push.preflight_title", call=call),
                priority="high",
                tags=["warning"],
            )
        except Exception as exc:
            log.info("preflight-warn ntfy fehlgeschlagen: %s", exc)

    def aktueller_locator(self) -> str | None:
        """Der Locator, von dem aus gerade gesendet wird.

        Daheim gilt der eingestellte ``default_locator`` (sonst GPS). Mit
        Praefix oder Suffix — EA8/DK9XR, /MM, /AM — ist die Station
        woanders: dann zaehlt allein das GPS. Bis v0.167 gewann auch dort
        der eingestellte Heimat-Locator, und GPS wurde nie gefragt; auf See
        waere JN58 geloggt und im CQ gesendet worden. Ohne GPS-Fix gibt es
        unterwegs lieber keinen Locator als den falschen.
        """
        op = self.config.operator
        if op.operating_call() == op.callsign:
            return op.default_locator or self._gps_locator
        return self._gps_locator

    def effective_tx_call(self, op=None) -> str:
        """Der tatsaechlich gesendete Call eines Operators (Prefix + Suffix)."""
        return (op or self.config.operator).operating_call()

    async def check_call_setup(self, call: str) -> dict:
        """Pre-Flight: ist ``call`` in QRZ + ClubLog sauber zum Upload bereit?

        Verifiziert genau EINMAL (kein Retry — ClubLog firewallt sonst):
          * QRZ: ist ein Logbook-Key fuer den On-Air-Call hinterlegt und
            live (ACTION=STATUS)?
          * ClubLog: sind Zugangsdaten da und ist der Call registriert
            (watch.php)?

        Returns ein dict mit {callsign, owner, qrz:{status,detail},
        clublog:{status,detail}} — status je 'ok'|'not_set_up'|'warn'|
        'error'. Genutzt vom /preflight-Endpoint und der Switch-Warnung.
        """
        from ..integrations import clublog as _clublog
        from ..integrations import qrz_logbook as _qrz

        call = (call or "").upper().strip()
        # Pre-Flight wird mit dem On-Air-Call eines vorhandenen Profils
        # aufgerufen; ohne Treffer bleibt der aktive Operator hier die
        # richtige Bezugsperson (es geht um SEIN Setup, nicht um Upload).
        owner = self._operator_for_call(call) or self.config.operator

        # --- QRZ ---
        key = owner.qrz_key_for(call)
        if not key:
            qrz = {"status": "not_set_up",
                   "detail": f"Kein QRZ-Logbook-Key fuer {call} hinterlegt — "
                             f"in QRZ ein Logbuch fuer {call} anlegen und den Key eintragen."}
        else:
            try:
                st = await _qrz.status(key)
                if st.ok:
                    book = st.book_name or st.callsign or "Logbuch"
                    n = st.qso_count
                    book_call = (st.callsign or "").upper().strip()
                    # QRZ STATUS liefert CALLSIGN = der Call dem das Logbuch
                    # gehoert. Stimmt der nicht mit dem On-Air-Call ueberein,
                    # zeigt der Key aufs falsche Logbuch (QRZ wuerde den
                    # Upload ablehnen). Das ist genau der DO3XR/AM-Fall, wo
                    # versehentlich der Heimat-Key hinterlegt war.
                    if book_call and book_call != call:
                        qrz = {"status": "warn",
                               "detail": f"QRZ-Key gehoert zum Logbuch '{book}' "
                                         f"(Call {st.callsign}), nicht zu {call} — "
                                         f"in QRZ ein eigenes Logbuch fuer {call} "
                                         f"anlegen und dessen Key hinterlegen."}
                    else:
                        qrz = {"status": "ok",
                               "detail": f"QRZ-Logbuch '{book}'"
                                         + (f" ({n} QSOs)" if n is not None else "")}
                else:
                    qrz = {"status": "error",
                           "detail": f"QRZ lehnt den Key ab: {st.reason}"}
            except Exception as exc:
                # redact_secrets: dieses detail geht per ntfy in ein
                # oeffentliches Topic — Fremdtext darf keine Credentials
                # aus einer URL mitschleppen.
                qrz = {"status": "error",
                       "detail": redact_secrets(f"QRZ nicht erreichbar: {exc}")}

        # --- ClubLog ---
        if not (owner.clublog_email and owner.clublog_app_password and owner.clublog_api_key):
            clublog = {"status": "not_set_up",
                       "detail": "ClubLog-Zugang unvollstaendig (Mail / App-Passwort / API-Key)."}
        elif not owner.clublog_log_for(call):
            clublog = {"status": "not_set_up",
                       "detail": f"{call} ist in der Operator-Verwaltung nicht als Club-Log-"
                                 f"Rufzeichen eingetragen — QSOs bleiben liegen. In Club Log "
                                 f"unter Settings → Callsigns anlegen und hier eintragen."}
        else:
            try:
                reg = await _clublog.check_callsign_registered(call, owner.clublog_api_key)
                if not reg.ok:
                    clublog = {"status": "error", "detail": reg.reason or "ClubLog-Check fehlgeschlagen"}
                elif reg.registered:
                    clublog = {"status": "ok", "detail": f"{call} ist bei ClubLog aktiv."}
                else:
                    # clublog_user=false heisst NICHT "nicht angelegt" — die
                    # ClubLog-API kann Account-Zugehoerigkeit read-only nicht
                    # bestaetigen; das Flag wird erst true mit Aktivitaet/QSOs.
                    # Deshalb nur ein neutraler Hinweis, kein Alarm.
                    clublog = {"status": "info",
                               "detail": f"ClubLog meldet fuer {call} noch keine Aktivitaet "
                                         f"(wird gruen nach dem ersten Upload). Falls neu: "
                                         f"unter Settings → Callsigns angelegt? Sonst ok."}
            except Exception as exc:
                clublog = {"status": "error",
                           "detail": redact_secrets(f"ClubLog nicht erreichbar: {exc}")}

        return {"callsign": call, "owner": owner.callsign, "qrz": qrz, "clublog": clublog}

    async def _sibling_callsigns(self, s, my_call: str) -> set[str]:
        """v0.28.0 — Alle On-Air-Calls die DERSELBEN Person gehoeren.

        DO3XR, DO3XR/AM, DO3XR/MM, 9A/DO3XR sind ein und derselbe
        Operator — nur unter wechselndem Hut. Sie teilen daher die
        Picker-Daten (worked-before, DXCC/Grids, Watchlist, Blacklist):
        was DO3XR schon gearbeitet hat, soll DO3XRs Picker auch als /AM
        meiden. Gruppierung ueber :func:`base_call` (Suffixe/Prefixe weg).

        Quelle: konfigurierte Operator-Profile PLUS historische
        user_callsigns im Log (DX-Prefixe wie 9A/DO3XR sind keine
        Profile). NUR fuer Picker-Heuristik — NIE fuer Award-Credit
        oder ADIF-Upload (siehe util/callsign.py:13).
        """
        base = base_call(my_call)
        sibs = {my_call}
        sibs |= {
            op.callsign for op in self.config.operators
            if base_call(op.callsign) == base
        }
        try:
            ucs = (await s.execute(select(Qso.user_callsign).distinct())).scalars()
            sibs |= {uc for uc in ucs if uc and base_call(uc) == base}
        except Exception as exc:
            log.warning("sibling-callsigns: distinct query failed: %s", exc)
        return sibs

    def _operator_for_call(self, call: str):
        """v0.28.0 — Das Operator-Profil zu einem On-Air-Call.

        Reihenfolge: erst EXAKTER Profil-Match (das DK9XR/AM-Profil mit
        eigenem Logbook-Key gewinnt vor DK9XR), sonst per Person
        (base_call), sonst None.

        Bis 2026-09-06 fiel das auf den AKTIVEN Operator zurueck (Audit
        K4): ein QSO eines geloeschten Profils — oder eine Zeile ohne
        user_callsign — waere damit mit den Credentials von wem auch immer
        gerade aktiv ist hochgeladen worden, ins falsche QRZ-Logbuch.
        """
        c = (call or "").upper().strip()
        if not c:
            return None
        for op in self.config.operators:
            if op.callsign == c:
                return op
        base = base_call(c)
        for op in self.config.operators:
            if base_call(op.callsign) == base:
                return op
        return None

    def _operator_for_qso(self, qso):
        """Owner-Profil eines QSO (ueber dessen user_callsign)."""
        return self._operator_for_call(getattr(qso, "user_callsign", None) or "")

    async def _hydrate_from_db(self) -> None:
        """Load persistent state (worked calls + blacklist) from DB on boot.

        Multi-Operator (Sebastian 2026-05-23): Queries werden auf den
        aktiven Operator gefiltert. v0.28.0: nicht mehr auf den exakten
        Callsign, sondern auf alle Calls derselben Person (base_call) —
        siehe :meth:`_sibling_callsigns`. So teilen DO3XR und DO3XR/AM
        ihre Picker-Daten, bleiben aber von DK9XR getrennt. Bei
        Hot-Switch ruft :meth:`switch_operator` den Hydrate erneut auf.
        """
        if not self.db_enabled:
            return
        # Vor dem Hydrate alle Sets leeren — wichtig fuer Hot-Switch
        self._worked_calls = set()
        self._worked_grids = set()
        self._worked_grid_band = set()
        self._worked_call_band = set()  # v0.17.0
        # _worked_dxccs wurde frueher nur in-Session aufgebaut → nach Restart
        # zeigte der DXCC-Only-Filter alles als "neu" bis ein Land in der
        # aktuellen Session geloggt wurde. Sebastian 2026-05-23: jetzt aus
        # der DB rehydratisiert, gefiltert auf den aktiven Operator.
        self._worked_dxccs = set()
        # v0.10.0 Hunt-Priority-Tier "new_dxcc_band" (5BWAS) — wird beim
        # Hydrate aus der DB rekonstruiert (siehe unten).
        self._worked_dxcc_band = set()
        my_call = self.config.operator.callsign
        try:
            async with session_scope() as s:
                # v0.28.0 — alle Calls derselben Person (DO3XR + DO3XR/AM …)
                sib = await self._sibling_callsigns(s, my_call)
                # worked calls — alle On-Air-Calls dieser Person
                rows = (await s.execute(
                    select(Qso.call).where(Qso.user_callsign.in_(sib)).distinct()
                )).scalars()
                self._worked_calls = {c.upper() for c in rows if c}
                # v0.7.0 Build 2: Hint-Decoder profitiert von known-calls
                # im C-Shim-Hash-Table. Pushe worked-Calls rein — dort
                # werden sie als "known" benutzt fuer marginal-decode-
                # validation. n22=0 weil wir nur als Validation-Set
                # nutzen, nicht fuer Hash-Resolution.
                try:
                    from ..decode.ft8_native import lib
                    for c in self._worked_calls:
                        if c and len(c) <= 13:
                            lib.ft8_shim_hash_table_save(c.encode("ascii"), 0)
                    # 2026-09-06: dazu die zuletzt gehoerten Calls (12 h) —
                    # wer gestern Abend auf dem Band war, ist heute meist
                    # wieder da. 128 juengste, damit die 256er Ringtabelle
                    # nicht nur aus Historie besteht.
                    n_heard = 0
                    try:
                        from ..db.models import Heard as _Heard
                        since = datetime.now(UTC) - timedelta(hours=12)
                        heard_rows = (await s.execute(
                            select(_Heard.call)
                            .where(_Heard.last_seen >= since)
                            .order_by(_Heard.last_seen.desc())
                            .limit(128)
                        )).scalars()
                        for c in heard_rows:
                            c = (c or "").upper()
                            if c and 3 <= len(c) <= 13 and not c.startswith("<"):
                                lib.ft8_shim_hash_table_save(c.encode("ascii"), 0)
                                n_heard += 1
                    except Exception as exc:
                        log.debug("Hint-Decoder heard-push skipped: %s", exc)
                    log.info(
                        "Hint-Decoder: %d worked-Calls + %d heard-Calls (12 h) in "
                        "C-Shim-Hash-Table gepusht",
                        len(self._worked_calls), n_heard,
                    )
                except Exception as exc:
                    log.warning("Hint-Decoder hash-push failed: %s", exc)
                # worked grids + grid-band combos
                grid_rows = (
                    await s.execute(
                        select(Qso.grid_rcvd, Qso.band).where(
                            Qso.user_callsign.in_(sib),
                            Qso.grid_rcvd.isnot(None),
                        )
                    )
                ).all()
                for grid_full, band in grid_rows:
                    g4 = (grid_full or "")[:4].upper()
                    if len(g4) == 4:
                        self._worked_grids.add(g4)
                        if band:
                            self._worked_grid_band.add((g4, band))
                # blacklist — alle On-Air-Calls dieser Person
                bl_rows = (await s.execute(
                    select(DbBlacklist.call).where(DbBlacklist.user_callsign.in_(sib))
                )).scalars()
                self.state_machine.ctx.blacklist = {c.upper() for c in bl_rows if c}
                # v0.14.0 Watchlist — pro Operator isoliert. Sets im
                # Orchestrator und in ctx; In-Memory-Sync, DB ist die
                # Wahrheit. Ausnahme seit v0.167.2: automatisch gefundene
                # DXpeditionen gelten fuer jeden Operator.
                from ..db.repository import wunschliste_sichtbar
                wl_rows = (await s.execute(
                    select(DbWatchlist.call, DbWatchlist.source).where(
                        wunschliste_sichtbar(sib)
                    )
                )).all()
                self._watchlist_calls = set()
                self._watchlist_sources = {}
                for c_, src_ in wl_rows:
                    if not c_:
                        continue
                    norm = c_.upper()
                    self._watchlist_calls.add(norm)
                    self._watchlist_sources[norm] = (src_ or "manual")
                # v0.17.0 — Watchlist-Calls in den Hint-Decoder-Hash-Table
                # pushen damit marginal-decodes (z.B. -22 dB SNR fuer
                # DXpeditions) eher mit-gefunden werden. Selbe Logik wie
                # fuer worked-Calls, nur fuer die wirklich-wichtigen.
                try:
                    from ..decode.ft8_native import lib as _ft8_lib
                    for c in self._watchlist_calls:
                        if c and len(c) <= 13:
                            _ft8_lib.ft8_shim_hash_table_save(
                                c.encode("ascii"), 0,
                            )
                    if self._watchlist_calls:
                        log.info(
                            "Hint-Decoder: %d Watchlist-Calls in Hash-Table gepusht",
                            len(self._watchlist_calls),
                        )
                except Exception as exc:
                    log.warning("watchlist hint-push failed: %s", exc)
                # v0.15.0 Soft-Blacklist aus call_reputation rekonstruieren.
                # v0.27.0 (Sebastian 2026-05-29): GLOBAL — kein
                # user_callsign-Filter mehr. Reputation beschreibt das
                # Funkverhalten der Gegenstation, nicht den Operator; beide
                # Ops auf demselben Pi teilen sie (wie FreqReputation).
                # Key ist der Basis-Call (Suffixe gestrippt).
                self._soft_blacklist = set()
                rep_rows = (await s.execute(
                    select(
                        DbCallReputation.call,
                        DbCallReputation.score,
                        DbCallReputation.attempts,
                    )
                )).all()
                for c_, score, attempts in rep_rows:
                    if (c_ and (score or 0) >= self._SOFT_BLACKLIST_THRESHOLD
                            and (attempts or 0) >= self._MIN_ATTEMPTS_FOR_BLACKLIST):
                        self._soft_blacklist.add(base_call(c_))
                if self._soft_blacklist:
                    log.info(
                        "Soft-Blacklist hydratisiert: %d Calls",
                        len(self._soft_blacklist),
                    )
                # v0.16.0 Hour-of-Day-Aggregat aus QSO-Historie. Geht
                # ueber alle eigenen QSOs, mapped call → continent ueber
                # cty.dat (sync-Lookup im selben Loop), zählt pro
                # (continent, hour) und nimmt die Top-50% Stunden je
                # Continent als "aktiv".
                self._active_continent_hours = await self._aggregate_active_hours(s, sib)
                # v0.18.0 — Freq-Reputation aus DB hydratisieren (kein
                # Operator-Filter, das Set ist Pi-global).
                self._freq_reputation = {}
                fr_rows = (await s.execute(
                    select(
                        DbFreqReputation.band,
                        DbFreqReputation.audio_bin_hz,
                        DbFreqReputation.attempts,
                        DbFreqReputation.successes,
                    )
                )).all()
                for band_, bin_, att, succ in fr_rows:
                    if band_ and bin_ is not None:
                        self._freq_reputation[(band_, int(bin_))] = (
                            int(att or 0), int(succ or 0),
                        )
                if self._freq_reputation:
                    log.info(
                        "Freq-Reputation hydratisiert: %d (band, bin) tracked",
                        len(self._freq_reputation),
                    )
            # DXCC-Set aus den geloggten Calls ableiten. Wir queryen die
            # DB *ausserhalb* des session_scope, weil der cty-Lookup
            # synchron + potenziell langsam (4500 Eintraege) ist und wir
            # die DB-Connection nicht so lang halten wollen.
            cty = getattr(self.integrations, "cty", None)
            if cty is not None:
                # v0.10.0: gleichzeitig 5BWAS-Set bauen (DXCC × Band).
                # Wir brauchen die call→band-Verknüpfung — dafür nochmal
                # die Qso-Rows mit (call, band) holen.
                try:
                    async with session_scope() as s2:
                        dxcc_band_rows = (await s2.execute(
                            select(Qso.call, Qso.band).where(
                                Qso.user_callsign.in_(sib),
                                Qso.call.isnot(None),
                                Qso.band.isnot(None),
                            )
                        )).all()
                except Exception:
                    dxcc_band_rows = []
                for call_, band_ in dxcc_band_rows:
                    if not (call_ and band_):
                        continue
                    # v0.17.0 Buddy-Seen-Tier: (call, band) Set unabhaengig
                    # vom cty-Lookup — direkt aus den QSO-Rows.
                    self._worked_call_band.add((call_.upper(), band_))
                    try:
                        rec = cty.lookup(call_)
                        if rec is not None and rec.entity is not None:
                            entity_name = rec.entity.name
                            self._worked_dxccs.add(entity_name)
                            self._worked_dxcc_band.add((entity_name, band_))
                    except Exception:
                        # cty.dat-Lookup-Fehler einzelner Calls darf den
                        # gesamten Hydrate nicht killen — skip silently
                        pass
                log.info(
                    "Worked-Sets: %d Calls, %d DXCC, %d DXCC-Band combos (5BWAS)",
                    len(self._worked_calls),
                    len(self._worked_dxccs),
                    len(self._worked_dxcc_band),
                )
            # v0.10.0: Marinefunker-Set laden für Tier "marine"/"marine_psk"
            try:
                from ..integrations.mf_lookup import all_members
                self._marine_calls_cache = {
                    m.call.upper() for m in all_members() if getattr(m, "active", True)
                }
                log.info("Marinefunker-Set: %d aktive Mitglieder geladen", len(self._marine_calls_cache))
            except Exception as exc:
                log.warning("mf_lookup load failed: %s — marine tier disabled", exc)
                self._marine_calls_cache = set()
            # In den State-Machine-Context spiegeln — der Picker liest's
            # pro Slot via _tier_marine.
            self.state_machine.ctx.marine_calls = self._marine_calls_cache
            self.state_machine.ctx.worked_dxcc_band = self._worked_dxcc_band
            # v0.10.2: VUCC-Tracking (worked grids) — Picker-Tiers new_grid +
            # new_grid_band lesen das. Direkte Set-Referenz; updates fließen
            # automatisch durch (worked_grids ist mutable shared).
            self.state_machine.ctx.worked_grids = self._worked_grids
            self.state_machine.ctx.worked_grid_band = self._worked_grid_band
        except Exception as exc:
            log.warning("hydrate_from_db failed: %s — starting with empty sets", exc)

    # ------------------------------------------------------------------ Background-Tasks
    def _spawn(self, coro: typing.Coroutine, *, name: str) -> asyncio.Task:
        """Langlebigen Hintergrund-Task starten UND seinen Tod bemerken.

        Ein asyncio.Task, der mit einer Exception endet, ist still: die
        Exception liegt im Task-Objekt und taucht bestenfalls beim
        Garbage-Collect als "Task exception was never retrieved" auf. Die
        Loops hier sind aber ganze Subsysteme — stirbt einer, faellt eine
        Funktion komplett aus, ohne dass irgendwo etwas fehlschlaegt.

        Der Praezedenzfall steht im Code (siehe _as_utc): ein tz-Bug hat
        beide Upload-Drains rund zwei Wochen lang totgelegt, bemerkt wurde
        es erst beim Nachzaehlen der QSOs. Genau dafuer ist der Callback
        hier da.
        """
        task = asyncio.create_task(coro, name=name)
        task.add_done_callback(self._on_bg_task_done)
        self._bg_tasks.append(task)
        return task

    def _on_bg_task_done(self, task: asyncio.Task) -> None:
        """done-Callback fuer alle via :meth:`_spawn` gestarteten Loops.

        Laeuft synchron im Event-Loop und darf darum nichts werfen — eine
        Exception hier landete im Loop-Exception-Handler und waere wieder
        genau das stille Verschlucken, das wir abstellen wollen.
        """
        with contextlib.suppress(ValueError):
            self._bg_tasks.remove(task)
        if task.cancelled():
            return  # regulaerer Shutdown ueber stop()
        try:
            exc = task.exception()
        except asyncio.CancelledError:
            # Muss explizit stehen: CancelledError ist seit 3.8 keine
            # Exception mehr, sondern BaseException — ein blankes
            # `except Exception` faengt sie NICHT. Sie liefe dann aus dem
            # Callback in den Loop-Exception-Handler und jeder Shutdown
            # produzierte einen Schwung Fehler-Tracebacks.
            return
        except asyncio.InvalidStateError:  # pragma: no cover - Task nicht fertig
            return
        name = task.get_name()
        if exc is None:
            # Manche Loops kehren bewusst frueh zurueck (z.B. demo_mode).
            # Das ist kein Fehler, aber sichtbar sein soll es trotzdem.
            log.info("Hintergrund-Task %s regulaer beendet", name)
            return
        log.error(
            "Hintergrund-Task %s ist gestorben: %r", name, exc, exc_info=exc,
        )
        self._alert_bg_task_death(name, exc)

    def _alert_bg_task_death(self, name: str, exc: BaseException) -> None:
        """ntfy-Push, wenn ein Subsystem weggestorben ist.

        Bewusst priority=high: ein toter Loop repariert sich nicht selbst
        und faellt im Normalbetrieb nicht auf — die Box laeuft weiter,
        nur ohne diese Funktion.
        """
        ntfy = self.integrations.ntfy if self.integrations else None
        if not (ntfy and ntfy.enabled):
            return
        try:
            asyncio.create_task(ntfy.notify(
                _t("push.bg_task_died_msg", name=name, err=repr(exc)[:140]),
                title=_t("push.bg_task_died_title", name=name),
                priority="high",
                tags=["warning"],
            ))
        except Exception:
            pass

    async def stop(self) -> None:
        self._stop_nr += 1
        self._tx_aufgeschoben_nr += 1
        if self._tx_burst_active:
            await self._do_stop_tx({})
        tasks = tuple(self._bg_tasks)
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._bg_tasks.clear()
        self._tx_burst_active = False
        await self.rig.close()
        await self.gps.close()

    def status(self) -> OrchestratorStatus:
        # Aktives Band aus rig.freq_hz ableiten. Sebastian-Bugfix v0.4.3:
        # mode-aware — matcht gegen FT8-Dial UND FT4-Subband (vorher nur
        # band.freq_khz, der FT4-Subband 14.080 wurde nicht als 20m
        # erkannt und active_band blieb None → Antennen-Guard locked).
        active_band: str | None = None
        effective_max: int | None = None
        if self._last_rig.freq_hz is not None:
            freq_khz = self._last_rig.freq_hz / 1000.0
            for band in self.config.bands:
                for candidate_khz in (band.freq_for_mode("FT8"),
                                       band.freq_for_mode("FT4")):
                    if abs(candidate_khz - freq_khz) <= 50:
                        active_band = band.name
                        effective_max = self.config.effective_max_power_w(band.name)
                        break
                if active_band is not None:
                    break
        # Bandwechsel-Detection (Sebastian 2026-05-24, v0.2.3): wenn das
        # Band wechselt, Safety-Floor neu anwenden — Per-Band-Cap kann
        # niedriger als rig-max sein. Wir feuern nur bei active_band !=
        # _last_active_band UND active_band is not None (Skip wenn rig
        # auf nicht-bekannter Frequenz parkt). Variante B clamp-down-only
        # ehrt QRP-Settings darunter weiterhin. status() ist sync, daher
        # Fire-and-Forget via create_task. Wenn kein Loop laeuft (Test-
        # Context ohne asyncio) skippen wir leise.
        if active_band is not None and active_band != self._last_active_band:
            prev_band = self._last_active_band
            # _last_active_band JETZT setzen, sonst spawnt jeder status-
            # Poll bis der Task abgearbeitet ist erneut einen Task.
            self._last_active_band = active_band
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(
                    self._apply_tx_power_safety_floor(
                        "band_change", band=active_band
                    ),
                    name=f"safety-floor-band-{active_band}",
                )
                log.info(
                    "band change detected %s -> %s, scheduled tx-power safety-floor",
                    prev_band or "?", active_band,
                )
            except RuntimeError:
                # Kein laufender Loop (z.B. sync Test-Aufruf von status()).
                # In dem Fall hat status() ohnehin nichts mit echtem Rig
                # zu tun, also kein Safety-Issue.
                pass
        rx_audio_dbfs = self._rx_audio_dbfs()
        # Peak-Hold mit 6 dB/sec Decay. Wenn der Burst kommt, springt die
        # Anzeige sofort hoch; danach fällt sie sanft auf den Rauschpegel.
        # So sieht der Operator den echten Spitzenpegel statt eine zappelnde
        # RMS-Anzeige.
        # Audio-Liveness fuer den Funkstille-Watchdog: ein plausibler
        # Pegel ueber dem digital-silence-Floor heisst die Audio-Kette
        # lebt (auch bei totem Band — Rauschen kommt rein). Unter dem
        # Floor / None = Capture liefert nichts → echtes Problem.
        if rx_audio_dbfs is not None and rx_audio_dbfs > self.AUDIO_SILENCE_FLOOR_DBFS:
            self._last_audio_seen_at = time.time()
        rx_audio_dbfs_peak: float | None = self._rx_audio_dbfs_peak
        if rx_audio_dbfs is not None:
            now_ts = time.time()
            if rx_audio_dbfs_peak is None:
                rx_audio_dbfs_peak = rx_audio_dbfs
            else:
                elapsed = max(0.0, now_ts - self._rx_audio_dbfs_peak_ts)
                # Decay um 6 dB pro Sekunde, aber nicht unter aktuelles RMS.
                decayed = rx_audio_dbfs_peak - 6.0 * elapsed
                rx_audio_dbfs_peak = max(decayed, rx_audio_dbfs)
            self._rx_audio_dbfs_peak = rx_audio_dbfs_peak
            self._rx_audio_dbfs_peak_ts = now_ts
        return OrchestratorStatus(
            callsign=self.state_machine.ctx.callsign,
            tx_callsign=self.state_machine.ctx.tx_callsign,
            state=self.state_machine.state.name,
            last_lock_reason=self.state_machine.ctx.last_lock_reason,
            last_lock_code=self.state_machine.ctx.last_lock_code,
            last_lock_params=self.state_machine.ctx.last_lock_params,
            filter_drops=(dict(self.state_machine.filter_drops)
                          if self.state_machine.filter_drops else None),
            context_health=self._context_health(),
            zentrale=(self._zentrale.status() if self._zentrale is not None else None),
            slot_phasen_s=(dict(self._slot_phasen_s) if self._slot_phasen_s else None),
            vorab_stats=(dict(self._vorab_stats) if self._vorab_stats else None),
            rotor=(dict(self._rotor_status) if self.config.rotor.enabled else None),
            cq_count=self.state_machine.ctx.cq_count,
            current_qso_call=(
                self.state_machine.qso.their_call if self.state_machine.qso else None
            ),
            last_slot_index=self._last_slot.index if self._last_slot else -1,
            last_decodes=len(self._last_decodes),
            auto_answer=self.state_machine.ctx.auto_answer,
            tx_power_w=self._tx_power_w,
            active_antenna=self._active_antenna,
            worked_count=len(self._worked_calls),
            blacklist_count=len(self.state_machine.ctx.blacklist),
            rig=self._last_rig,
            gps=self.gps.snapshot,
            audio_gain=self._audio_gain,
            last_alc_pct=self._last_alc_pct,
            auto_cq=self.state_machine.ctx.auto_cq,
            mode=self.config.operating.mode,
            # Peak-Hold-Wert anzeigen statt zappelnder RMS — der Operator
            # will den Spitzenpegel der Bursts sehen, nicht das Rauschtal
            # zwischen den Slots.
            rx_audio_dbfs=rx_audio_dbfs_peak if rx_audio_dbfs_peak is not None else rx_audio_dbfs,
            license_class=self.config.operator.license_class,
            effective_max_power_w=effective_max,
            active_band=active_band,
            # v0.6.3: Decoder-Mode sichtbar fuer Monitor + UI
            decoder_mode=getattr(self.config.operating, "decoder_mode", "standard"),
            actual_decoder_mode=getattr(self.decode_source, "decoder_mode", "standard"),
            decoder_late_slot_count=getattr(
                getattr(self.decode_source, "metrics", None),
                "late_slot_count", 0,
            ) if hasattr(self.decode_source, "metrics") else 0,
            decoder_pass_stats=_safe_get_pass_stats(),
            decoder_late_pass=self._late_pass_stats(),
            tx_start_offset_s=(
                self._tx_start_offsets_s[-1] if self._tx_start_offsets_s else None
            ),
            update_safe=(
                self.state_machine.state.name in ("IDLE", "TX_LOCKED", "QSO_GRACE")
                or (self.state_machine.state.name == "CQ_CALLING" and self.state_machine.ctx.cq_fallback_active)
                or (self.state_machine.ctx.drain_for_update
                    and self.state_machine.state.name not in ("QSO_RESPOND", "QSO_REPORT", "QSO_LOG"))
            ) and not self._tx_burst_active,
            update_drain=self.state_machine.ctx.drain_for_update,
            cq_fallback_starts=self.state_machine.ctx.cq_fallback_starts,
            cq_fallback_qsos=self.state_machine.ctx.cq_fallback_qsos,
            tx_start_offset_avg_s=(
                round(sum(self._tx_sent_offsets_s) / len(self._tx_sent_offsets_s), 3)
                if self._tx_sent_offsets_s else None
            ),
        )

    def _late_pass_stats(self) -> dict | None:
        m = getattr(self.decode_source, "metrics", None)
        if m is None or not hasattr(m, "late_pass_last_count"):
            return None
        avg1 = getattr(m, "avg_decode_duration_s", 0.0)
        if callable(avg1):
            avg1 = avg1()
        return {
            "last": m.late_pass_last_count,
            "total": m.late_decodes_total,
            "duration_s": round(m.late_pass_last_duration_s, 2),
            "skipped": m.late_pass_skipped,
            # 2026-09-09: Stufe 1 sichtbar machen — sie entscheidet ueber den
            # Sendestart (tx_latency_max_s). two_stage=False heisst: der
            # gewaehlte Modus laeuft komplett in Stufe 1, keine Stufe 2.
            "stage1_last_s": round(float(getattr(m, "last_decode_duration_s", 0.0)), 3),
            "stage1_avg_s": round(float(avg1 or 0.0), 3),
            "two_stage": bool(getattr(self.decode_source, "two_stage", True)),
            "jt9": {
                "last": getattr(m, "jt9_last_count", 0),
                "total": getattr(m, "jt9_total", 0),
                "duration_s": round(getattr(m, "jt9_last_duration_s", 0.0), 2),
                "skipped": getattr(m, "jt9_skipped", 0),
                "failed": getattr(m, "jt9_failed", 0),
                "depth": getattr(m, "jt9_last_depth", 0),
            },
        }

    def is_worked_before(self, call: str | None) -> bool:
        """Quick check used to annotate decodes with the worked-B4 badge."""
        return bool(call) and call.upper() in self._worked_calls

    def is_blacklisted(self, call: str | None) -> bool:
        return bool(call) and call.upper() in self.state_machine.ctx.blacklist

    def is_psk_heard_us(self, call: str | None) -> bool:
        """Quick check used to annotate decodes with the PSK-Reciprocity-Badge.

        Returns True if the given call appears in the PSK-Reporter cache —
        i.e. pskreporter.info has the station listed as having heard our
        callsign in the last refresh window. Used by the decode-list UI to
        show the 📡-badge (Sebastian v0.10.4).
        """
        return bool(call) and call.upper() in self._psk_heard_us_cache

    # ------------------------------------------------------------------ multi-color helpers
    def is_new_dxcc_for(self, call: str | None) -> bool:
        """Would working *call* count as a new DXCC entity?

        Returns False when we don't have cty.dat or can't classify the
        call — failing closed keeps the UI honest (no false "🆕" badge
        on calls we just can't look up).
        """
        if not call:
            return False
        if self.integrations.cty is None:
            return False
        rec = self.integrations.cty.lookup(call)
        if rec is None:
            return False
        return rec.entity.name not in self._worked_dxccs

    def is_new_grid(self, grid: str | None) -> bool:
        """Has this 4-char grid ever shown up in a logged QSO?"""
        if not grid:
            return False
        g4 = grid[:4].upper()
        if len(g4) != 4:
            return False
        return g4 not in self._worked_grids

    def is_new_grid_on_band(self, grid: str | None, band: str | None) -> bool:
        """Same grid as :meth:`is_new_grid` but qualified by the band.

        A "new" grid that *was* worked on a different band still counts
        as new on this band — used to flag band-fills for award chasers.
        """
        if not grid or not band:
            return False
        g4 = grid[:4].upper()
        if len(g4) != 4:
            return False
        return (g4, band) not in self._worked_grid_band

    def hardware_state(self) -> HardwareState:
        return self._hardware_state

    # ------------------------------------------------------------------ control API (called by web)
    async def _refresh_hw_for_control(self) -> None:
        """Refresh ``_hardware_state`` before any user-driven TX transition.

        Control-API calls can arrive *before* the first slot has fired
        (e.g. user hammers the CQ button two seconds after boot). The
        :attr:`_hardware_state` field starts in *failure-mode* defaults
        on purpose; this call replaces them with the current live
        snapshot so the guards judge reality, not the boot-stub values.
        """
        # Use a synthetic "now" tick — _refresh_hardware_state doesn't
        # actually use the tick parameter, only the live gps/rig state.
        synthetic_tick = SlotTick(
            index=-1,
            posix=__import__("time").time(),
            utc_start=__import__("datetime").datetime.now(
                __import__("datetime").timezone.utc
            ),
        )
        await self._refresh_hardware_state(synthetic_tick)

    async def handle_start_cq(self) -> None:
        stop_nr = self._stop_nr
        await self._refresh_hw_for_control()
        hw = await self._tx_entscheidungszustand(self._hardware_state)
        async with self._tx_entscheidung():
            if hw is None or not self._entscheidung_aktuell(stop_nr):
                return
            self.state_machine.on_user_start_cq(hw)
        # Aus dem Zustand ableiten: laeuft Hunting weiter, wird "cq+hunt"
        # gemerkt. Scheiterten die Guards in on_user_start_cq, steht auto_cq
        # gar nicht an — dann schreiben wir auch kein "cq" mehr.
        self._persist_boot_mode_from_state()

    async def handle_stop(self) -> None:
        async with self._tx_entscheidung():
            self._tx_aufgeschoben_nr += 1
            self._stop_nr += 1
            self.state_machine.on_user_stop()
            self._halte_swr_sperre()
        # Stop schaltet beide Schalter aus → ergibt "off"
        self._persist_boot_mode_from_state()

    async def handle_panic(self) -> None:
        self._tx_aufgeschoben_nr += 1      # Aufgeschobenes verfaellt
        self._stop_nr += 1
        # Panic = same as stop + force PTT off + lock to prevent retries
        # v0.65.5: Mode-Watchdog kurz stummschalten. Panic lässt boot_mode auf
        # "hunt" (resume nach Restart), stoppt aber auto_answer → der Watchdog
        # würde im Fenster bis zum systemctl-restart sonst "Auto-Modus inaktiv"
        # fehlfeuern. 120 s decken Panic→Kill→Boot locker ab; der neue Prozess
        # startet mit grace=0 + 60-s-Delay + boot_mode-Restore, also kein Fehlalarm.
        self._mode_watchdog_grace_until = time.time() + 120.0
        async with self._tx_entscheidung():
            self.state_machine.on_user_stop()
            self._halte_swr_sperre()
        try:
            await self.rig.set_ptt(False)
        except Exception as exc:
            log.warning("panic: PTT off failed: %s", exc)

    def _halte_swr_sperre(self) -> None:
        from ..statemachine.states import State

        if self._swr_cut_gesperrt:
            self.state_machine.state = State.TX_LOCKED

    async def handle_reset_lock(self) -> None:
        # Der ALC-Wert wird nur in eigenen Bursts gemessen. Nach einer
        # ALC-Sperre blieb der letzte, zu hohe Wert stehen, und der Guard
        # sperrte beim naechsten Sendeversuch sofort wieder: Bis 2026-11-14
        # half nur ein Neustart des Dienstes.
        self._last_alc_pct = None
        self._swr_cut_gesperrt = False
        self.state_machine.on_user_reset_lock()

    async def handle_reply_to(self, decoded: DecodedMsg) -> None:
        stop_nr = self._stop_nr
        await self._refresh_hw_for_control()
        hw = await self._tx_entscheidungszustand(self._hardware_state)
        async with self._tx_entscheidung():
            if hw is None or not self._entscheidung_aktuell(stop_nr):
                return
            self.state_machine.on_user_reply_to(hw, decoded)

    async def handle_tail_end(self, decoded: DecodedMsg) -> None:
        """v0.12.0 — manueller 🎯-Klick in der UI auf einen RR73/73-Decode."""
        stop_nr = self._stop_nr
        await self._refresh_hw_for_control()
        hw = await self._tx_entscheidungszustand(self._hardware_state)
        async with self._tx_entscheidung():
            if hw is None or not self._entscheidung_aktuell(stop_nr):
                return
            self.state_machine.on_user_tail_end(hw, decoded)

    async def handle_shutdown(self) -> None:
        """Sauberes System-Shutdown via systemd. Vorher: STOP_TX, PTT
        off, ntfy-Push, dann poweroff. sebastian-NOPASSWD-sudoers
        erlaubt /sbin/poweroff."""
        import subprocess
        self.state_machine.on_user_stop()
        await self._drain_actions()
        try:
            await self.rig.set_ptt(False)
        except Exception:
            pass
        if self.integrations.ntfy and self.integrations.ntfy.enabled:
            try:
                await self.integrations.ntfy.notify(
                    _t("push.shutdown_msg"),
                    title=_t("push.shutdown_title"),
                    priority="default",
                    tags=["sleeping"],
                )
            except Exception:
                pass
        # +5 s damit der HTTP-Response noch rauskommt bevor systemd uns killt
        subprocess.Popen(
            ["sudo", "/sbin/shutdown", "-h", "+0", "FT8-Appliance shutdown via UI"],
            close_fds=True,
        )

    async def handle_reboot(self) -> None:
        """Sauberer System-Reboot via systemd. Identisches Pre-Cleanup
        wie handle_shutdown (STOP_TX, PTT off, ntfy-Push), dann `shutdown -r`.

        Sebastian 2026-05-26 v0.8.2: UI-Button neben Shutdown, gleicher
        Sicherheitspfad, aber Pi kommt nach ~30 s automatisch wieder
        hoch (kein Vor-Ort-Eingriff noetig).
        """
        import subprocess
        self.state_machine.on_user_stop()
        await self._drain_actions()
        try:
            await self.rig.set_ptt(False)
        except Exception:
            pass
        if self.integrations.ntfy and self.integrations.ntfy.enabled:
            try:
                await self.integrations.ntfy.notify(
                    _t("push.reboot_msg"),
                    title=_t("push.reboot_title"),
                    priority="default",
                    tags=["arrows_counterclockwise"],
                )
            except Exception:
                pass
        subprocess.Popen(
            ["sudo", "/sbin/shutdown", "-r", "+0", "FT8-Appliance reboot via UI"],
            close_fds=True,
        )

    async def handle_set_auto_answer(self, enabled: bool) -> None:
        """Toggle hunting / auto-answer mode."""
        self.state_machine.set_auto_answer(enabled)
        # boot_mode aktualisieren damit der Modus einen Restart überlebt.
        # 2026-09-09: auch hier aus dem Zustand ableiten. Vorher schrieb
        # diese Stelle "hunt" bzw. "off" und loeschte damit ein laufendes
        # auto_cq aus der Erinnerung.
        self._persist_boot_mode_from_state()

    async def persist_config(self) -> None:
        """Schreibe self.config zurück nach YAML (atomic).

        Single-Choke-Point für alle UI-Toggles die Restart-fest sein
        sollen — TX-Power, Mode, Hunting-Filter etc. Filtert computed
        Felder raus (hamlib_id, effective_max_power_w, operator) die
        Pydantic sonst beim Re-Load mit extra_forbidden ablehnt ODER
        die das Multi-Operator-Schema kaputtschreiben.

        Sebastian 2026-05-24: ``operator`` ist ein ``@computed_field``
        das den aktiven Operator als Single-Op-Block zurueckliefert
        (Kompat fuer Frontend). Beim Persist landete es VERSEHENTLICH
        zusaetzlich neben ``operators: [...]`` im File. Wenn jemand
        die Datei dann ueber PUT /api/config liest+schreibt UND dabei
        den oben stehenden ``operator:``-Block als "Single-Op-Legacy"
        interpretiert, wird die ``operators``-Liste ueberschrieben →
        Multi-Op-Setup verloren. Daher hier exkludieren.
        """
        async with self._config_rmw_lock:
            await self._persist_config_locked()

    async def _persist_config_locked(self) -> None:
        try:
            from ..config import set_config_for_tests
            from ..config.loader import get_current_path
            set_config_for_tests(self.config)
            path = get_current_path()
            if path is None:
                return
            import yaml

            from ..util.atomicfile import async_atomic_write_with_backup
            d = self.config.model_dump(
                exclude_none=True,
                exclude={
                    "rig": set(RIG_COMPUTED_FIELDS),
                    "operator": True,  # computed_field, siehe Docstring
                },
            )
            # v0.34.0: atomar + .bak. Vorher plain write_text → ein Crash
            # mitten im Schreiben (haeufigster Write-Pfad: Operator-Edit,
            # boot_mode, DX-Standort, CQ-Start/Stop) konnte config.yaml
            # abschneiden, ohne Rollback-Punkt. v0.38.0: unter Write-Lock.
            await async_atomic_write_with_backup(
                path,
                yaml.safe_dump(d, default_flow_style=False, sort_keys=False),
            )
            await self._merke_config_stand(d)
            self._config_persist_fehler = None
        except Exception as exc:
            # Laut statt leise: Bis 2026-11-14 stand hier eine Warnzeile, und
            # die API meldete Erfolg. Die Aenderung (Operator angelegt, Token
            # gesetzt, Standort gewechselt) lebte dann nur im Arbeitsspeicher
            # und war nach dem naechsten Neustart weg.
            log.error("persist_config failed: %s", exc)
            self._config_persist_fehler = str(exc)[:200]
            if time.time() - self._config_persist_gemeldet_at >= 3600.0:
                self._config_persist_gemeldet_at = time.time()
                if self.integrations.ntfy and self.integrations.ntfy.enabled:
                    try:
                        asyncio.create_task(self.integrations.ntfy.notify(
                            _t("push.config_persist_msg", grund=str(exc)[:160]),
                            title=_t("push.config_persist_title"),
                            priority="high", tags=["warning"],
                        ))
                    except Exception:
                        pass

    async def merke_config_stand(self) -> None:
        """Den laufenden Stand in die Aenderungshistorie schreiben (PUT /api/config)."""
        await self._merke_config_stand(self.config.model_dump(
            exclude_none=True,
            exclude={"rig": set(RIG_COMPUTED_FIELDS), "operator": True},
        ))

    async def _merke_config_stand(self, roh: dict) -> None:
        """Eine Zeile in die Aenderungshistorie — aber ohne Geheimnisse.

        ``config_history`` war seit ihrer Anlage leer: definiert, nie
        beschrieben. Damit liess sich nachtraeglich nicht sagen, seit wann
        eine Einstellung gilt. Bei einem A/B ueber mehrere Tage verschiebt
        eine Aenderung die Grundlinie, und in den Daten sieht das niemand.

        Zwei Bedingungen, damit die Tabelle nutzbar bleibt:

        *Ohne Geheimnisse.* In der Konfiguration stehen QRZ- und
        ClubLog-Zugangsdaten, die API-Token der Oberflaeche und der
        Hotspot-Schluessel. Die Datenbank wird gesichert und ausgewertet;
        was einmal drin steht, ist aus alten Sicherungen nicht mehr zu
        entfernen. ``config_snapshot.maskiere`` ersetzt sie vorher.

        *Nur bei echter Aenderung.* Jeder Knopfdruck in der Oberflaeche
        laeuft durch persist_config — ohne Vergleich stuende hier nach
        einem Tag Bedienung eine vierstellige Zahl identischer Zeilen.
        """
        if not self.db_enabled:
            return
        try:
            import yaml

            from ..db.models import ConfigHistory
            from ..util.config_snapshot import maskiere
            text = yaml.safe_dump(maskiere(roh), default_flow_style=False, sort_keys=True)
            if text == self._config_stand_zuletzt:
                return
            self._config_stand_zuletzt = text
            async with session_scope() as s:
                s.add(ConfigHistory(ts=datetime.now(UTC), yaml_snapshot=text))
        except Exception as exc:
            log.warning("Konfigurationsstand nicht gespeichert: %s", exc)

    def _boot_mode_from_state(self) -> str:
        """boot_mode aus den beiden Schaltern ableiten, statt ihn zu raten.

        2026-09-09: Vorher schrieb jede Bedienhandlung einen festen Wert —
        CQ-Start "cq", der Hunting-Schalter "hunt", Stop "off". Zwei
        unabhaengige Schalter in einem Feld: die letzte Handlung loeschte
        die Erinnerung an die andere. Nach dem Multicore-Update kam die
        Station darum in CQ hoch, aber ohne Hunting — also ohne Picker,
        Tail-Ending und CQ-Fallback. Jetzt zaehlt, was tatsaechlich an ist.
        """
        ctx = self.state_machine.ctx
        cq = bool(getattr(ctx, "auto_cq", False))
        hunt = bool(getattr(ctx, "auto_answer", False))
        if cq and hunt:
            return "cq+hunt"
        if cq:
            return "cq"
        if hunt:
            return "hunt"
        return "off"

    def _persist_boot_mode_from_state(self) -> None:
        self._persist_boot_mode(self._boot_mode_from_state())

    def _persist_boot_mode(self, mode: str) -> None:
        """Wrapper über persist_config: setzt nur boot_mode + speichert."""
        if self.config.operating.boot_mode == mode:
            return
        self.config.operating.boot_mode = mode  # type: ignore[assignment]
        # Sync-Variante damit der Caller (handle_start_cq etc.) nicht
        # async werden muss; schedulet die persist_config-Async-Task.
        asyncio.create_task(self.persist_config(), name="persist-boot-mode")

    async def handle_skip_qso(self) -> None:
        """Drop the current QSO without logging it. Returns to IDLE."""
        self._stop_nr += 1
        self._tx_aufgeschoben_nr += 1
        self.state_machine.on_user_skip_qso()
        self._halte_swr_sperre()
        await self._drain_actions()
        try:
            await self.rig.set_ptt(False)
        except Exception as exc:
            log.warning("skip_qso PTT-off failed: %s", exc)

    async def handle_blacklist_add(self, call: str, reason: str | None = None) -> None:
        """Add a callsign to the blacklist (in-memory + DB persistence)."""
        call = call.upper().strip()
        if not call:
            return
        self.state_machine.ctx.blacklist.add(call)
        try:
            async with session_scope() as s:
                exists = await s.get(DbBlacklist, call)
                if exists is None:
                    s.add(DbBlacklist(
                        call=call, added=datetime.now(UTC), reason=reason,
                        user_callsign=self.config.operator.callsign
                    ))
        except Exception as exc:
            log.warning("blacklist DB persist failed: %s", exc)

    def _persist_psk_cache(self, calls: set[str], mode: str) -> None:
        """Die PSK-Liste auf Platte legen, damit sie einen Neustart uebersteht."""
        if not calls:
            return
        try:
            self._psk_cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._psk_cache_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({
                "ts": time.time(),
                "mode": mode,
                "calls": sorted(calls),
            }), encoding="utf-8")
            tmp.replace(self._psk_cache_path)
        except Exception as exc:
            log.debug("psk-cache nicht geschrieben: %s", exc)

    def _restore_filter_drops(self) -> None:
        """Die Filterzaehler des laufenden Tages zurueckholen.

        Sie lebten nur im Arbeitsspeicher — und der Dienst startet oft neu:
        am 2026-09-11 dreiundzwanzigmal, weil das Self-Update alle zehn
        Minuten prueft. Die Zaehler liefen dadurch im Mittel keine Stunde,
        bevor sie auf null gingen; im Status standen typisch drei Dutzend
        Verwerfungen.

        Das entwertete genau das Instrument, das zeigen soll, was der
        Picker wegwirft: Die eigene Merkregel dazu lautet, unter fuenfzig
        Faellen keine Schluesse zu ziehen — diese Schwelle wurde so gut wie
        nie erreicht.

        Tageswerte, nicht Gesamtwerte: Ein Zaehler, der ueber Wochen
        hochlaeuft, zeigt keine Veraenderung mehr. Beim Datumswechsel faengt
        er von vorn an.
        """
        heute = datetime.now(UTC).strftime("%Y-%m-%d")
        self._filter_drops_tag = heute
        try:
            daten = json.loads(self._filter_drops_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if (daten.get("tag") or "") != heute:
            return          # anderer Tag, bei null anfangen
        werte = daten.get("stufen") or {}
        if not isinstance(werte, dict):
            return
        self.state_machine.filter_drops.update(
            {str(k): int(v) for k, v in werte.items() if isinstance(v, (int, float))}
        )
        log.info("Filterzaehler des Tages zurueckgeholt: %d Verwerfungen",
                 sum(self.state_machine.filter_drops.values()))

    def _persist_filter_drops(self) -> None:
        """Die Filterzaehler wegschreiben — hoechstens einmal je Minute."""
        jetzt = time.monotonic()
        if jetzt - self._filter_drops_letzte_sicherung < 60.0:
            return
        self._filter_drops_letzte_sicherung = jetzt
        werte = self.state_machine.filter_drops
        if not werte:
            return
        heute = datetime.now(UTC).strftime("%Y-%m-%d")
        if heute != self._filter_drops_tag:
            # Datumswechsel: Der neue Tag faengt bei null an.
            self._filter_drops_tag = heute
            werte.clear()
            return
        try:
            self._filter_drops_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._filter_drops_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({"tag": heute, "stufen": dict(werte)}),
                           encoding="utf-8")
            tmp.replace(self._filter_drops_path)
        except Exception as exc:
            log.debug("Filterzaehler nicht geschrieben: %s", exc)
        # Zusaetzlich als Tageszeile in die Datenbank. Die JSON-Datei haelt
        # nur den laufenden Tag; ohne diese Historie laesst sich nicht
        # beurteilen, ob eine Stufe grundsaetzlich nie greift oder ob es an
        # diesem einen Tag lag. Einmal je Minute denselben Stand schreiben
        # heisst: der Wert ueberlebt den Datumswechsel auch dann, wenn der
        # Dienst genau dabei neu startet.
        if self.db_enabled:
            try:
                asyncio.create_task(
                    self._persist_filter_drops_tag(heute, dict(werte))
                )
            except Exception:
                pass

    def _protokolliere_kandidaten(self, slot_ts: datetime) -> None:
        """Kandidatenprotokoll des eben gelaufenen Picks in die DB.

        Holt die Liste per pop, damit ein Slot nicht doppelt geschrieben
        wird — on_decodes laeuft je nach Pfad mehrfach je Slot (Vorab-
        Durchgang, regulaerer Durchgang, spaeter Pass), aber der Picker
        legt die Liste nur ab, wenn er wirklich entschieden hat.
        """
        if not self.db_enabled:
            return
        diag = getattr(self.state_machine, "_last_pick_diag", None) or {}
        kandidaten = diag.pop("kandidaten", None)
        if not kandidaten:
            return
        ctx = self.state_machine.ctx
        asyncio.create_task(self._persist_kandidaten(
            slot_ts, kandidaten,
            bool(getattr(ctx, "schwach_arm", True)),
            getattr(ctx, "kontroll_arm", None),
            getattr(ctx, "ew_arm", None),
        ))

    async def _persist_kandidaten(
        self, slot_ts: datetime, kandidaten: list[dict],
        schwach_arm: bool, kontroll_arm: bool | None, ew_arm: bool | None = None,
    ) -> None:
        """Fail-soft — eine Messreihe darf den Betrieb nie kosten."""
        try:
            from ..db.models import PickCandidate
            n = len(kandidaten)
            async with session_scope() as s:
                for k in kandidaten:
                    s.add(PickCandidate(
                        slot_ts=slot_ts, n_grundmenge=n,
                        schwach_arm=schwach_arm, kontroll_arm=kontroll_arm, ew_arm=ew_arm,
                        **k,
                    ))
        except Exception as exc:
            log.debug("Kandidatenprotokoll nicht gespeichert: %s", exc)

    async def _persist_filter_drops_tag(
        self, tag: str, werte: dict[str, int],
    ) -> None:
        """Fail-soft — eine Messreihe darf den Betrieb nie kosten."""
        try:
            from sqlalchemy.dialects.sqlite import insert

            from ..db.models import FilterDropDaily
            async with session_scope() as s:
                for stufe, anzahl in werte.items():
                    stmt = insert(FilterDropDaily).values(
                        tag=tag, stufe=str(stufe), anzahl=int(anzahl),
                    )
                    await s.execute(stmt.on_conflict_do_update(
                        index_elements=["tag", "stufe"],
                        set_={"anzahl": int(anzahl)},
                    ))
        except Exception as exc:
            log.debug("Filterzaehler-Tageszeile nicht gespeichert: %s", exc)

    def _zeitprotokoll_tick(self) -> None:
        """Verstrichene Zeit dem aktuellen Zustand gutschreiben.

        Laeuft je Slot-Tick. Die Differenz zur letzten Buchung wird dem
        Zustand zugeschrieben, in dem die Maschine JETZT steht — ein
        Wechsel innerhalb des Slots verschiebt bis zu 15 s, mehr nicht.
        Mehrfachaufrufe je Slot sind harmlos: Jeder bucht nur die Zeit
        seit dem vorigen, nichts wird doppelt gezaehlt.
        """
        jetzt = time.monotonic()
        heute = datetime.now(UTC).strftime("%Y-%m-%d")
        if heute != self._zeit_tag:
            # Datumswechsel oder erster Tick: Der neue Tag faengt bei null
            # an. Den Restslot des alten Tages schreiben wir nicht mehr —
            # 15 s je Tag sind kein Verlust, ein Zwei-Tage-Puffer waere
            # Komplexitaet ohne Ertrag.
            self._zeit_tag = heute
            self._zeit_je_zustand = {}
            self._zeit_gesichert = {}
            self._zeit_zuletzt = jetzt
            return
        dauer = jetzt - self._zeit_zuletzt
        self._zeit_zuletzt = jetzt
        if dauer <= 0.0 or dauer > 300.0:
            # Nach einem Aussetzer (Decoder haengt, Neustart der Schleife)
            # nicht fuenf Minuten einem Zustand zuschreiben, der sie nicht
            # hatte. Lieber eine Luecke als eine Luege.
            return
        zustand = self.state_machine.state.name
        self._zeit_je_zustand[zustand] = self._zeit_je_zustand.get(zustand, 0.0) + dauer
        # Dieselbe Zeit noch einmal je Arm — der Nenner fuer "QSOs je
        # Stunde im Kontrollarm". Die Bilanz zaehlt ARM_-Zeilen nicht zur
        # Gesamtzeit.
        _ctx = self.state_machine.ctx
        arm = ("ARM_KONTROLLE" if getattr(_ctx, "kontroll_arm", False)
               else "ARM_EW" if getattr(_ctx, "ew_arm", False) else "ARM_REGEL")
        self._zeit_je_zustand[arm] = self._zeit_je_zustand.get(arm, 0.0) + dauer
        if self.db_enabled and jetzt - self._zeit_letzte_sicherung >= 60.0:
            self._zeit_letzte_sicherung = jetzt
            # Nur die Differenz seit der letzten Sicherung schreiben, und
            # die in der DB ADDIEREN. Wer den Stand schriebe, ueberschriebe
            # nach einem Neustart am selben Tag die Tageszeile mit einem
            # kleineren Wert — der Zaehler faengt ja bei null an. So kostet
            # ein Neustart hoechstens die letzte Minute, ein Schreibfehler
            # ebenso; nichts wird doppelt gebucht.
            delta = {
                z: sek - self._zeit_gesichert.get(z, 0.0)
                for z, sek in self._zeit_je_zustand.items()
                if sek - self._zeit_gesichert.get(z, 0.0) > 0.0
            }
            self._zeit_gesichert = dict(self._zeit_je_zustand)
            if delta:
                try:
                    asyncio.create_task(self._persist_zeitprotokoll(heute, delta))
                except Exception:
                    pass

    async def _persist_zeitprotokoll(self, tag: str, delta: dict[str, float]) -> None:
        """Fail-soft. ``delta`` wird je (tag, zustand) ADDIERT, nicht gesetzt."""
        try:
            from sqlalchemy.dialects.sqlite import insert

            from ..db.models import StateTimeDaily
            async with session_scope() as s:
                for zustand, sekunden in delta.items():
                    zuwachs = round(float(sekunden), 1)
                    stmt = insert(StateTimeDaily).values(
                        tag=tag, zustand=str(zustand), sekunden=zuwachs,
                    )
                    await s.execute(stmt.on_conflict_do_update(
                        index_elements=["tag", "zustand"],
                        set_={"sekunden": StateTimeDaily.sekunden + zuwachs},
                    ))
        except Exception as exc:
            log.debug("Zeitprotokoll-Tageszeile nicht gespeichert: %s", exc)

    def _restore_psk_cache(self) -> None:
        """Die zuletzt abgerufene PSK-Liste beim Start zurueckholen.

        Der Abruf laeuft alle 15 Minuten, der erste erst rund zwei Minuten
        nach dem Start — bis dahin war ``psk_heard_us`` leer. Das ist kein
        harmloser Zustand: Das Schwach-Gate verlangt fuer Ziele unter
        -13 dB einen Empfangsbeleg und verwirft ohne Liste *jedes* davon,
        und die Tiers psk_heard_us, psk_snr, marine_psk und new_dxcc_psk
        liefern null. Bei einem Update-Rhythmus von zehn Minuten faellt das
        regelmaessig an.

        Die Liste kostet PSK Reporter nichts und ueberbrueckt genau die
        Luecke bis zum ersten Abruf. Sie darf aber nicht beliebig alt sein:
        Der Abruf fragt ``who_heard_me(..., hours=1)`` — die frischeste
        Information darin ist also selbst schon bis zu eine Stunde alt.
        Aelter als zwei Stunden wird die Kopie daher verworfen.

        (Die Grenze stand zunaechst bei sechs Stunden, begruendet mit einem
        24-Stunden-Fenster des Abrufs. Das Fenster ist eine Stunde; die
        Begruendung war schlicht falsch.)
        """
        try:
            daten = json.loads(self._psk_cache_path.read_text(encoding="utf-8"))
        except Exception:
            return
        try:
            alter_s = time.time() - float(daten.get("ts") or 0)
            if alter_s > 2 * 3600:
                return
            if (daten.get("mode") or "") != self.config.operating.mode:
                return
            calls = {str(c).upper() for c in (daten.get("calls") or [])}
        except Exception:
            return
        if not calls:
            return
        self._psk_heard_us_cache = calls
        self.state_machine.ctx.psk_heard_us = set(calls)
        log.info("psk-reciprocity: %d Rufzeichen aus dem Zwischenspeicher "
                 "(%.0f min alt), bis der erste Abruf laeuft", len(calls), alter_s / 60)

    async def _restore_slot_parity(self) -> None:
        """Gelernte Sende-Paritaeten beim Start aus der decode-Tabelle holen.

        ``_op_slot_parity`` entsteht sonst nur im laufenden Betrieb und
        braucht drei Decodes je Station. Nach jedem Neustart begann es leer
        — und weil das Self-Update alle zehn Minuten prueft, war das Wissen
        regelmaessig weg. Das Slot-Paritaets-Gate, das Stationen im eigenen
        Sendedurchgang meiden soll, lief in dieser Zeit komplett leer.

        Rekonstruiert wird aus den Decodes der letzten zwei Stunden, mit
        denselben Schwellen wie das Live-Lernen (mindestens drei Decodes,
        mindestens 70 Prozent auf einer Seite). Das Fenster ist bewusst
        knapp: Eine Station, die vor Stunden in der einen Haelfte sendete,
        kann laengst in der anderen sitzen — nach einem QSO wechselt man
        regelmaessig die Seite.
        """
        fenster = timedelta(hours=2)
        grenze = datetime.now(UTC) - fenster
        modus = self._valid_digital_mode(self.config.operating.mode)
        stimmen: dict[str, dict[str, int]] = {}
        try:
            async with session_scope() as s:
                for d in await repository.latest_decodes(s, limit=4000):
                    ts = getattr(d, "ts", None)
                    call = (getattr(d, "call_from", "") or "").upper()
                    if not ts or not call:
                        continue
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=UTC)
                    if ts < grenze:
                        break          # nach ts absteigend sortiert
                    if call == (self.config.operator.callsign or "").upper():
                        continue
                    # Slotlaenge der Betriebsart des Decodes, und nur Decodes
                    # der laufenden Betriebsart: Bis 2026-11-14 stand hier
                    # fest 15 s. Nach einem Neustart im FT4-Betrieb bekamen
                    # alle Stationen der ungeraden 7,5-s-Slots "even".
                    d_modus = self._valid_digital_mode(getattr(d, "mode", None) or "FT8")
                    if d_modus != modus:
                        continue
                    slot_s = 7.5 if d_modus == "FT4" else 15.0
                    paritaet = "even" if round(ts.timestamp() / slot_s) % 2 == 0 else "odd"
                    eintrag = stimmen.setdefault(call, {"even": 0, "odd": 0})
                    eintrag[paritaet] += 1
        except Exception as exc:
            log.warning("Slot-Paritaeten nicht wiederherstellbar: %s", exc)
            return
        gelernt = 0
        for call, eintrag in stimmen.items():
            gesamt = eintrag["even"] + eintrag["odd"]
            if gesamt < 3:
                continue
            if eintrag["even"] / gesamt >= 0.7:
                self._op_slot_parity[call] = "even"
            elif eintrag["odd"] / gesamt >= 0.7:
                self._op_slot_parity[call] = "odd"
            else:
                continue
            # Stimmen mitnehmen, damit das Live-Lernen nahtlos weiterzaehlt
            self._op_slot_parity_votes[call] = dict(eintrag)
            gelernt += 1
        if gelernt:
            log.info("Slot-Paritaeten aus den Decodes wiederhergestellt: %d Rufzeichen "
                     "(aus %d beobachteten)", gelernt, len(stimmen))

    async def _restore_offene_qsos(self) -> None:
        """Abgebrochene QSOs fuer die Fortsetzung zurueckholen.

        Meldet sich ein Partner nach einem Abbruch doch noch — weil er
        unsere Bestaetigung nicht gehoert hat und seinen Rapport wiederholt
        —, nimmt die Station das QSO wieder auf. Der dafuer noetige Kontext
        lag nur im Arbeitsspeicher und galt zehn Minuten.

        Gemessen ueber drei Tage: 37 Abbrueche mit erhaltenem Rapport, und
        in **36 Faellen** meldete sich der Partner binnen zehn Minuten
        zurueck. Wieder aufgenommen wurden drei. Ein Teil der Luecke geht
        auf Neustarts: Die Station startet im Mittel alle gut siebzig
        Minuten neu, jeder Neustart im Zehn-Minuten-Fenster loescht die
        Erinnerung.

        Siebter Fall derselben Klasse. Rekonstruiert wird aus der
        Telemetrie; ``from_cq_fallback`` ist dort nicht hinterlegt und
        bleibt auf der Vorgabe — es steuert nur eine Zaehlstatistik.
        """
        try:
            ttl_min = int(self.state_machine.RECENT_QSO_TTL_S // 60) or 10
        except Exception:
            ttl_min = 10
        try:
            async with session_scope() as s:
                offen = await repository.offene_qsos(
                    s, minuten=ttl_min, user_callsign=self.config.operator.callsign,
                    include_unowned=len(self.config.operators) == 1,
                )
        except Exception as exc:
            log.warning("Offene QSOs nicht wiederherstellbar: %s", exc)
            return
        if not offen:
            return
        ctx = self.state_machine.ctx
        jetzt = datetime.now(UTC).timestamp()
        gesetzt = 0
        for daten in offen:
            abbruch = daten.pop("_abbruch")
            if abbruch.tzinfo is None:
                abbruch = abbruch.replace(tzinfo=UTC)
            ablauf = abbruch.timestamp() + self.state_machine.RECENT_QSO_TTL_S
            if ablauf <= jetzt:
                continue
            ctx.recent_qso_ctx[daten["their_call"]] = (ablauf, daten)
            gesetzt += 1
        if gesetzt:
            log.info("Offene QSOs wiederhergestellt: %d fortsetzbar", gesetzt)

    async def _restore_fehlversuche(self) -> None:
        """Fehlschlag-Cooldown und seine Eskalation zurueckholen.

        Nach einem erfolglosen Anruf bekommt die Station eine Sperrfrist —
        ``qso_failed_cooldown_min`` (15), bei Wiederholung mal
        ``qso_failed_cooldown_repeat_multiplier`` (1,7), gedeckelt auf
        ``qso_failed_cooldown_max_min`` (60). Sechs Versuche sollten sich
        damit ueber rund dreieinhalb Stunden verteilen.

        Beide Groessen — die laufende Sperre und der Zaehler, der sie
        eskaliert — lebten nur im Arbeitsspeicher. Bei einem Neustart alle
        gut siebzig Minuten kam die Eskalation nie ueber die zweite Stufe
        hinaus. Messbare Folge am 2026-09-12: UT7UJ sechsmal vergeblich
        angerufen **in zwei Stunden**, EH2PDA fuenfmal in zweieinhalb,
        VE3ARF viermal in weniger als zwei.

        Fuenfter Fall derselben Art nach Erfolgs-Cooldown, Slot-Paritaeten,
        PSK-Liste und den Anrufergebnissen des Strict-Modus.
        """
        op = self.config.operating
        try:
            basis_s = float(getattr(op, "qso_failed_cooldown_min", 15)) * 60.0
            faktor = float(getattr(op, "qso_failed_cooldown_repeat_multiplier", 1.7))
            deckel_s = float(getattr(op, "qso_failed_cooldown_max_min", 60)) * 60.0
        except Exception:
            return
        if basis_s <= 0:
            return
        try:
            async with session_scope() as s:
                stand = await repository.fehlversuche_je_call(
                    s, stunden=6, user_callsign=self.config.operator.callsign,
                    include_unowned=len(self.config.operators) == 1,
                )
        except Exception as exc:
            log.warning("Fehlversuche nicht wiederherstellbar: %s", exc)
            return
        if not stand:
            return
        ctx = self.state_machine.ctx
        jetzt = datetime.now(UTC).timestamp()
        gesetzt = 0
        for call, (anzahl, letzter) in stand.items():
            ctx.failed_attempt_counts[call] = anzahl
            dauer = min(basis_s * (faktor ** max(0, anzahl - 1)), deckel_s)
            if letzter.tzinfo is None:
                letzter = letzter.replace(tzinfo=UTC)
            bis = letzter.timestamp() + dauer
            if bis > jetzt:
                ctx.recent_until[call] = bis
                gesetzt += 1
        log.info("Fehlversuche wiederhergestellt: %d Rufzeichen, davon %d noch "
                 "in der Sperrfrist", len(stand), gesetzt)

    async def _restore_hunt_outcomes(self) -> None:
        """Die letzten Anrufergebnisse aus der Telemetrie zurueckholen.

        Der Strict-Modus soll nach einer schlechten Serie vorsichtiger
        werden: Bleiben in ``hunt_poor_run_window`` Versuchen weniger als
        ``hunt_poor_run_min_successes`` erfolgreich, verlangt er fuer einige
        Minuten mehr Evidenz. Die Liste der Ergebnisse lebte aber nur im
        Arbeitsspeicher, und der Code steigt vorher aus::

            if len(outcomes) < window:
                return

        Nach jedem Neustart faengt die Zaehlung also bei null an — und
        Neustarts sind Alltag. Gemessen ueber 48 Stunden: **40 Neustarts
        gegen 494 Anrufe, im Mittel 12,3 je Intervall.** Das Fenster von
        zwanzig wurde damit so gut wie nie voll, und der Strict-Modus hat in
        zwei Tagen kein einziges Mal gegriffen.

        Vierter Fall derselben Art nach Erfolgs-Cooldown, Slot-Paritaeten
        und PSK-Liste — beim Aufraeumen am 2026-09-11 uebersehen.
        """
        try:
            fenster = max(1, int(self.config.operating.hunt_poor_run_window))
        except Exception:
            return
        try:
            async with session_scope() as s:
                zeilen = await repository.letzte_anruf_ergebnisse(
                    s, limit=fenster, user_callsign=self.config.operator.callsign,
                    include_unowned=len(self.config.operators) == 1,
                )
        except Exception as exc:
            log.warning("Anrufergebnisse nicht wiederherstellbar: %s", exc)
            return
        if not zeilen:
            return
        # Aelteste zuerst — die Liste wird hinten angehaengt.
        self.state_machine.ctx.hunt_recent_outcomes = list(reversed(zeilen))
        erfolge = sum(1 for ok in zeilen if ok)
        log.info("Anrufergebnisse wiederhergestellt: %d Eintraege, %d erfolgreich",
                 len(zeilen), erfolge)

    async def _restore_qso_cooldowns(self) -> None:
        """``worked_until`` nach einem Neustart aus dem Logbuch fuellen.

        Der Erfolgs-Cooldown lebte nur im Arbeitsspeicher und war nach jedem
        Neustart weg — und Neustarts sind Alltag, das Self-Update prueft alle
        zehn Minuten. Am 2026-09-11 wurde RC6OD um 06:57 gearbeitet, um 07:22
        lief ein Update, und um 07:26 rief die Box ihn erneut an: 29 Minuten
        nach dem ersten QSO, mit einem 30-Minuten-Cooldown, der die Sperre
        gehalten haette.

        Die QSOs stehen in der Datenbank, also laesst sich der Zustand
        rekonstruieren. Betrachtet wird das laengstmoegliche Fenster (der
        Cooldown fuer seltenes DX), alles Aeltere ist ohnehin abgelaufen.
        """
        try:
            cd_min = int(getattr(self.config.operating, "qso_cooldown_min", 30) or 0)
        except Exception:
            cd_min = 30
        if cd_min <= 0:
            return
        fenster_min = qso_cooldown_minuten(cd_min, rarity=100)[0]
        grenze = datetime.now(UTC) - timedelta(minutes=fenster_min)
        try:
            from ..integrations.dxcc_rarity import rarity_for
        except Exception:
            def rarity_for(_call):  # type: ignore[misc]
                return 0
        wiederhergestellt = 0
        try:
            async with session_scope() as s:
                for qso in await repository.latest_qsos(s, limit=200):
                    start = getattr(qso, "qso_start", None)
                    call = (getattr(qso, "call", "") or "").upper()
                    if not start or not call:
                        continue
                    if start.tzinfo is None:
                        start = start.replace(tzinfo=UTC)
                    if start < grenze:
                        break          # nach qso_start absteigend sortiert
                    try:
                        rarity = rarity_for(call)
                    except Exception:
                        rarity = 0
                    minuten, _ = qso_cooldown_minuten(cd_min, rarity)
                    bis = start.timestamp() + minuten * 60
                    if bis <= time.time():
                        continue
                    schluessel = (call, getattr(qso, "band", "") or "")
                    if bis > self.state_machine.ctx.worked_until.get(schluessel, 0.0):
                        self.state_machine.ctx.worked_until[schluessel] = bis
                        wiederhergestellt += 1
        except Exception as exc:
            log.warning("QSO-Cooldowns nicht wiederherstellbar: %s", exc)
            return
        if wiederhergestellt:
            log.info("QSO-Cooldowns aus dem Logbuch wiederhergestellt: %d Eintraege",
                     wiederhergestellt)

    async def handle_blacklist_remove(self, call: str) -> None:
        call = call.upper().strip()
        self.state_machine.ctx.blacklist.discard(call)
        try:
            async with session_scope() as s:
                row = await s.get(DbBlacklist, call)
                if row is not None:
                    await s.delete(row)
        except Exception as exc:
            log.warning("blacklist DB delete failed: %s", exc)

    # ------------------------------------------------------------------ watchlist (v0.14.0)
    async def handle_watchlist_add(
        self, call: str, note: str | None = None,
        source: str = "manual",
    ) -> None:
        """Add a callsign to the watchlist (in-memory + DB persist).

        Operator-Isolation: row.user_callsign = aktiver Op. Bei Hot-Switch
        sieht ein anderer Op die nicht — ausser bei source="ng3k_auto",
        siehe ``wunschliste_sichtbar``.

        v0.19.2 — source-Parameter: "manual" (User-Eingabe ueber UI/API)
        oder "ng3k_auto" (vom DXpedition-Schedule-Loop). Source ist
        entscheidend fuer Push-Verhalten in _fire_watchlist_alert
        (manual = 1h, ng3k_auto = 24h + rarity-gated).
        """
        call = call.upper().strip()
        if not call:
            return
        my_call = self.config.operator.callsign
        self._watchlist_calls.add(call)
        self._watchlist_sources[call] = source
        # v0.17.0 — sofort in den Hint-Decoder-Hash-Table pushen damit
        # ab dem naechsten Slot marginal-Decodes des Calls funktionieren.
        try:
            from ..decode.ft8_native import lib as _ft8_lib
            if len(call) <= 13:
                _ft8_lib.ft8_shim_hash_table_save(call.encode("ascii"), 0)
        except Exception:
            pass
        try:
            async with session_scope() as s:
                exists = await s.get(DbWatchlist, call)
                if exists is None:
                    s.add(DbWatchlist(
                        call=call,
                        user_callsign=my_call,
                        added=datetime.now(UTC),
                        note=note,
                        source=source,
                    ))
                else:
                    # Note aktualisieren falls neuer Wert mitkam.
                    if note is not None:
                        exists.note = note
                    # Operator-Pflege falls Eintrag global verwaist war.
                    if exists.user_callsign is None:
                        exists.user_callsign = my_call
                    # Source NICHT downgraden: ein manueller Eintrag
                    # bleibt manuell auch wenn NG3K ihn spaeter sehen
                    # wuerde. Aber upgraden ist OK (manual schlaegt
                    # ng3k_auto).
                    if exists.source == "ng3k_auto" and source == "manual":
                        exists.source = "manual"
        except Exception as exc:
            log.warning("watchlist DB persist failed: %s", exc)

    async def handle_watchlist_remove(self, call: str) -> None:
        call = call.upper().strip()
        self._watchlist_calls.discard(call)
        self._watchlist_sources.pop(call, None)
        self._watchlist_last_alert.pop(call, None)
        try:
            async with session_scope() as s:
                row = await s.get(DbWatchlist, call)
                if row is not None:
                    await s.delete(row)
        except Exception as exc:
            log.warning("watchlist DB delete failed: %s", exc)

    async def _fire_watchlist_alert(self, call: str, decoded) -> None:
        """ntfy-Push wenn ein Watchlist-Call decoded wurde.

        v0.19.2 — source-aware throttle + rarity-filter:

        * **manual** (User-Eingabe): 1h-Throttle pro Call, **kein**
          Rarity-Filter (User wollte den Call explizit).
        * **ng3k_auto** (DXpedition-Schedule): 24h-Throttle pro Call,
          PLUS Rarity-Gate via OperatingConfig.dxped_ng3k_push_min_rarity.
          Plus globaler On/Off-Schalter dxped_ng3k_push_enabled.

        Wird aus dem Decode-Loop aufgerufen. Decoded ist eine DecodedMsg.
        """
        ntfy = self.integrations.ntfy
        if ntfy is None or not ntfy.enabled:
            return
        norm = call.upper()
        source = self._watchlist_sources.get(norm, "manual")

        # v0.19.2 NG3K-spezifische Gates
        if source == "ng3k_auto":
            if not self.config.operating.dxped_ng3k_push_enabled:
                return
            min_rarity = self.config.operating.dxped_ng3k_push_min_rarity
            try:
                from ..integrations.dxcc_rarity import rarity_for
                rarity = rarity_for(norm)
            except Exception:
                rarity = 0
            if rarity < min_rarity:
                log.debug(
                    "Watchlist (ng3k_auto): %s rarity=%d < %d — kein Push",
                    norm, rarity, min_rarity,
                )
                return
            throttle_s = 86400.0  # 24h
        else:
            throttle_s = 3600.0  # 1h fuer manual

        now = time.time()
        last = self._watchlist_last_alert.get(norm, 0.0)
        if now - last < throttle_s:
            return
        self._watchlist_last_alert[norm] = now
        try:
            band_tag = decoded.band or self.state_machine.ctx.band
            snr_str = f"{decoded.snr_db:+d} dB" if decoded.snr_db is not None else "?"
            msg_kind = "CQ" if decoded.call_to is None else f"→ {decoded.call_to}"
            badge = _t(
                "push.badge_dxpedition" if source == "ng3k_auto" else "push.badge_watchlist"
            )
            await ntfy.notify(
                title=f"{badge}: {norm}",
                message=_t("push.watchlist_msg", kind=msg_kind, band=band_tag, snr=snr_str),
                priority="default",
                tags=["eyes"],
            )
            log.info(
                "Watchlist-Alert: %s decoded on %s (%s) source=%s",
                norm, band_tag, snr_str, source,
            )
        except Exception as exc:
            log.warning("watchlist ntfy push failed for %s: %s", norm, exc)

    # ------------------------------------------------------------------ tamper detection helpers
    _ECHO_WINDOW_S = 3.0

    def _register_app_command(self, key: str, value) -> None:
        """Markiere dass wir gerade *value* via CAT gesendet haben.

        Wird vom rig-Poll-Sync benutzt um Echo (= eigener Befehl der jetzt
        am Rig sichtbar wird) von Tamper (= externe Aenderung am Frontpanel
        oder durch andere Software) zu unterscheiden. Sebastian 2026-05-24.
        """
        self._recent_app_commands[key] = (value, time.monotonic())

    def _befehl_nach_snapshot(self, key: str) -> bool:
        """Kam unser letzter Befehl zu *key* erst, nachdem der laufende
        Schnappschuss begonnen hatte? Dann kann dessen Wert noch der alte sein."""
        entry = self._recent_app_commands.get(key)
        return entry is not None and entry[1] >= self._snapshot_begonnen_at

    def _is_app_echo(self, key: str, rig_value, tolerance: float = 0) -> bool:
        """True wenn der jetzt vom Rig gemeldete Wert unserem letzten
        App-Befehl entspricht (innerhalb ``_ECHO_WINDOW_S`` Sekunden).
        """
        entry = self._recent_app_commands.get(key)
        if entry is None:
            return False
        expected, ts = entry
        if time.monotonic() - ts > self._ECHO_WINDOW_S:
            return False
        if tolerance and isinstance(expected, (int, float)) \
                and isinstance(rig_value, (int, float)):
            return abs(rig_value - expected) <= tolerance
        return rig_value == expected

    @staticmethod
    def _valid_digital_mode(mode: str | None) -> typing.Literal["FT8", "FT4"]:
        if mode in ("FT8", "FT4"):
            return typing.cast(typing.Literal["FT8", "FT4"], mode)
        return "FT8"

    def _band_config_by_name(self, name: str | None) -> Any | None:
        if not name:
            return None
        for band in self.config.bands:
            if band.name == name:
                return band
        return None

    async def _sync_digital_mode_runtime(
        self, old_mode: str | None, new_mode: str, reason: str
    ) -> bool:
        """Apply FT8/FT4 runtime side effects without persisting config."""

        new_mode = self._valid_digital_mode(new_mode)
        old_mode = self._valid_digital_mode(old_mode)
        changed = old_mode != new_mode

        if hasattr(self.decode_source, "mode") and self.decode_source.mode != new_mode:
            self.decode_source.mode = new_mode
            changed = True

        from .slot_clock import FT4_SLOT_SECONDS, SLOT_SECONDS, SlotClock

        target_slot = FT4_SLOT_SECONDS if new_mode == "FT4" else SLOT_SECONDS
        if isinstance(self.slot_clock, SlotClock):
            self.slot_clock.set_slot_seconds(target_slot)

        if changed:
            # Gerade und ungerade heissen in 7,5-s-Slots etwas anderes als
            # in 15-s-Slots. Bis 2026-11-14 blieben die gelernten Paritaeten
            # ueber den Wechsel stehen.
            self._op_slot_parity.clear()
            self._op_slot_parity_votes.clear()
            self._betrieb_gewechselt()
            log.info(
                "FT8/FT4 mode switch %s -> %s (%s): decoder + slot clock "
                "live-retuned to %.1fs slots.",
                old_mode, new_mode, reason, target_slot,
            )
        return changed

    def _betrieb_gewechselt(self) -> None:
        """Merkt den Wechsel von Betriebsart oder Band.

        Am 23.11.2026 schaltete der Autopilot am MK2 um 10:05:15 auf FT4.
        Eine Sekunde spaeter lieferte die zweite Decoder-Stufe noch zwei
        Funde aus dem letzten FT8-Slot; der Picker rief daraufhin EA4ZM —
        eine FT8-Station — und holte den Anruf 21 s spaeter auf 21,140 MHz
        im FT4-Takt nach. Der Picker darf nur sehen, was nach dem Wechsel
        empfangen wurde.
        """
        self._betrieb_gewechselt_at = time.time()
        self._stop_nr += 1
        self._tx_aufgeschoben_nr += 1
        self.state_machine.discard_pending_tx()
        self.state_machine.last_decodes = []

    def _decodes_vor_wechsel(self, slot_ende: float) -> bool:
        """Endete das Audio dieser Decodes vor dem letzten Betriebswechsel?

        *slot_ende* ist ``tick.posix``: Der Takt feuert an der Grenze und
        decodiert den Slot, der dort endet (auch der Vorab-Durchgang setzt
        ``posix`` auf die Grenze). Der erste Slot danach beginnt zwar
        Sekundenbruchteile vor dem Wechsel, wird aber schon mit dem neuen
        Decoder auf der neuen Frequenz gelesen und zaehlt.
        """
        return slot_ende <= self._betrieb_gewechselt_at

    async def _betriebsart_vom_letzten_lauf(self) -> None:
        """Mit Autopilot in der zuletzt gefahrenen Betriebsart starten.

        Der Autopilot wechselt FT8/FT4 nur im Speicher. Bis 2026-11-14
        begann deshalb jeder Neustart in der Betriebsart aus der Config: Am
        MK2 stand dort FT4, und nach dem Self-Update um 18:39 hoerte die
        Station fuenf Minuten auf einem leeren FT4-Kanal, waehrend auf FT8
        253 Decodes im Fenster lagen. Ohne Autopilot gilt weiter die Config
        — dann hat der Betreiber die Betriebsart selbst gewaehlt.
        """
        modus = getattr(self, "_betriebsart_aus_state", None)
        if modus is None or not self.config.operating.autopilot_enabled:
            return
        if modus not in self._autopilot_allowed_modes():
            return
        alt = self._valid_digital_mode(self.config.operating.mode)
        if modus == alt:
            return
        self.config.operating.mode = modus  # type: ignore[assignment]
        await self._sync_digital_mode_runtime(
            alt, modus, "Neustart: Betriebsart des letzten Laufs")

    async def _apply_autopilot_target(
        self, target_band: str, target_mode: str, reason: str
    ) -> None:
        """Switch to a band/mode pair selected by the Hunt autopilot."""

        band_cfg = self._band_config_by_name(target_band)
        if band_cfg is None:
            log.info("autopilot: target band %s not configured, skip", target_band)
            return
        target_mode = self._valid_digital_mode(target_mode)
        old_mode = self._valid_digital_mode(self.config.operating.mode)
        self.config.operating.mode = target_mode
        await self._sync_digital_mode_runtime(old_mode, target_mode, reason)
        if old_mode != target_mode:
            self._maybe_persist_runtime_state(force=True)

        target_hz = band_cfg.freq_for_mode(target_mode) * 1000
        current_hz = self._last_rig.freq_hz if self._last_rig else None
        # Bei einem Moduswechsel den Dial immer setzen, auch wenn der
        # Schnappschuss ihn schon dort sieht: Der kann aelter sein als der
        # letzte eigene Frequenzbefehl. Dieselbe Frequenz noch einmal zu
        # setzen kostet nichts.
        if current_hz != target_hz or old_mode != target_mode:
            self._betrieb_gewechselt()
            log.info(
                "autopilot: set dial %s/%s -> %d Hz (%s)",
                target_band, target_mode, target_hz, reason,
            )
            await self.handle_set_freq(target_hz)
            if hasattr(self.decode_source, "band_hint"):
                try:
                    self.decode_source.band_hint = target_band
                except Exception:
                    pass

    async def _ensure_dial_matches_mode(self, reason: str) -> None:
        """Stell Rig-Dial auf die mode-passende Sub-Band-Freq.

        Sebastian-Audit v0.4.2: FT4 hat eigene Sub-Bänder (z.B. 14.080
        statt 14.074 MHz auf 20m). Beim Mode-Switch im UI muessen wir
        das Rig auf die richtige Dial-Frequenz fuer den aktiven Mode
        bringen, sonst hoert der FT4-Decoder weiterhin auf der FT8-
        Frequenz und sieht nichts.

        Sebastian-Bugfix v0.4.3: Defensiv — ist die aktuelle Rig-Freq
        unbekannt (Boot-Race) oder zu keinem konfigurierten Band
        matchbar, machen wir NICHTS. Vorher fiel das auf bands[0]
        zurueck und schickte das Rig auf ein zufaelliges Band — bei
        Sebastians Pi (Antenne nur 15m, bands=[20m,15m]) hat das den
        Rig auf 14.080 MHz gesetzt → Antennen-Guard locked TX +
        Tamper-Push.
        """
        mode = self.config.operating.mode
        if not self.config.bands:
            return
        current_hz = self._last_rig.freq_hz if self._last_rig else None
        if current_hz is None:
            log.info(
                "ensure_dial_matches_mode (%s): rig-freq noch unbekannt "
                "(rigctld not ready?) — skip, wird beim naechsten Mode-Event retried",
                reason,
            )
            return
        # Welches Band sind wir gerade auf? Match per ±100 kHz Toleranz
        # gegen ALLE Sub-Band-Frequenzen (FT8 + FT4) jedes konfig-Bands.
        active_band = None
        current_khz = current_hz / 1000.0
        for band in self.config.bands:
            for candidate_khz in (band.freq_for_mode("FT8"),
                                   band.freq_for_mode("FT4")):
                if abs(candidate_khz - current_khz) <= 100:
                    active_band = band
                    break
            if active_band is not None:
                break
        if active_band is None:
            log.info(
                "ensure_dial_matches_mode (%s): rig auf %.4f MHz matched "
                "kein konfiguriertes Band — skip (User koennte auf eine "
                "andere Frequenz manuell gegangen sein)",
                reason, current_hz / 1e6,
            )
            return
        target_khz = active_band.freq_for_mode(mode)
        target_hz = target_khz * 1000
        if current_hz == target_hz:
            log.debug(
                "ensure_dial_matches_mode (%s): already on %d Hz",
                reason, target_hz,
            )
            return
        log.info(
            "ensure_dial_matches_mode (%s): %s mode → set dial %d -> %d Hz "
            "(band=%s)",
            reason, mode, current_hz, target_hz, active_band.name,
        )
        try:
            await self.handle_set_freq(target_hz)
        except Exception as exc:
            log.warning(
                "ensure_dial_matches_mode: set_freq(%d) failed: %s "
                "(rig disconnected?). Will retry on next mode-event.",
                target_hz, exc,
            )

    async def _reconcile_dial_once_after_rig_ready(self) -> None:
        """Retry boot dial/mode reconciliation once the first rig freq is known."""
        if self._boot_dial_reconcile_done:
            return
        if self._last_rig.freq_hz is None:
            return
        self._boot_dial_reconcile_done = True
        try:
            await self._ensure_dial_matches_mode("rig-ready")
        except Exception as exc:
            log.warning("rig-ready ensure_dial_matches_mode failed: %s", exc)

    async def handle_set_freq(self, hz: int) -> None:
        """Wrap rig.set_freq + Echo-Registration fuer Tamper-Detection."""
        # Nicht mitten in der eigenen Aussendung: Der Rest des Bursts ginge
        # auf der neuen Frequenz hinaus, an Lizenz- und Antennen-Guard
        # vorbei, die nur vor dem Tasten urteilen. Ein Burst dauert
        # hoechstens 12,6 s; so lange wird gewartet.
        for _ in range(150):
            async with self._tx_freigabe_lock:
                if not self._tx_burst_active:
                    await self._set_freq_in_sendepause(hz)
                    return
            await asyncio.sleep(0.1)
        raise RuntimeError("Frequenzwechsel abgelehnt: eigene Aussendung laeuft noch")

    async def _set_freq_in_sendepause(self, hz: int) -> None:
        if hz != self._last_rig.freq_hz:
            self._betrieb_gewechselt()
        await self.rig.set_freq(hz)
        self._register_app_command("freq_hz", int(hz))
        # Den Schnappschuss gleich mitziehen. Am 2026-11-14 stellte die Box
        # nach einem Neustart das Rig auf den FT8-Dial, der Autopilot
        # schaltete eine Sekunde spaeter auf FT4, las im alten Schnappschuss
        # noch den FT4-Dial und liess das Rig stehen: zwei Minuten FT4-CQ auf
        # 21,074 MHz.
        self._dial_gesetzt_hz = int(hz)
        if self._last_rig is not None:
            self._last_rig.freq_hz = int(hz)
        # Sofort, nicht erst beim naechsten Poll: Sonst liegt zwischen dem
        # Frequenzbefehl und der Leistungsgrenze ein Fenster, in dem ein
        # Burst mit der Leistung des alten Bands hinausgehen kann.
        neu = self._band_for_rig_freq(int(hz))
        await self._bandwechsel_pruefen(neu.name if neu is not None else None, "set_freq")
        # Sebastian v0.5.2: Race-Window markieren. Der naechste rig-poll
        # sieht ggf. das Rig noch auf der ALTEN Freq (oder gerade
        # mittendrin im Sprung) und wuerde sonst einen False-Positive-
        # "Frequenz wurde verstellt"-Push feuern. Tamper-Check ignoriert
        # die ersten paar Sekunden nach diesem Set.
        self._dial_set_at = time.time()
        # SWR-Cache invalidieren: nach Band-Switch ist der gecachte
        # SWR-Wert vom alten Band stale. Sebastian 2026-05-24: nach
        # 20m-Test-Burst (SWR 2.88) hat der erste 15m-CQ den Wert
        # im _last_rig.swr noch gesehen und Runaway-Cut ausgeloest.
        if self._last_rig is not None:
            self._last_rig.swr = None
        self._swr_runaway_active = False
        self._swr_warn_since = None

    async def handle_update_hold(self, enabled: bool = True) -> dict:
        """2026-09-07: self-update.sh kuendigt ein Update an. Das laufende QSO
        wird zu Ende gebracht, neue Picks/CQs unterbleiben; update_safe im
        Status wird true, sobald kein QSO mehr laeuft und kein Burst spielt."""
        self.state_machine.set_drain_for_update(enabled)
        if enabled:
            await self._drain_actions()
        return {"ok": True, "update_safe": self.status().update_safe}

    async def handle_restore_rig_settings(self, reason: str = "manual") -> dict:
        """2026-09-06: Rig auf FT8-Betrieb zuruecksetzen — PKTUSB, 2700 Hz,
        konfigurierter Dial des aktuellen Bands. Leistung bleibt, wie sie
        ist (da will vielleicht wirklich jemand am Rig arbeiten). Waehrend
        eines eigenen Bursts passiert nichts."""
        if self._tx_burst_active:
            return {"ok": False, "detail": "burst"}
        self._rig_restore_last_at = time.monotonic()
        _pf = _rig_profil_von(self.config)
        await self.handle_set_mode(_pf.digital_mode, _pf.mode_width_hz)
        await self._ensure_dial_matches_mode(f"restore:{reason}")
        self._last_mode_alert = None
        self._last_bandwidth_alert_hz = None
        log.info("Rig-Restore (%s): %s, %d Hz, Dial", reason, _pf.digital_mode, _pf.mode_width_hz)
        return {"ok": True, "detail": f"{_pf.digital_mode} {_pf.mode_width_hz} Hz"}

    async def _betriebsart_richten(self, anlass: str) -> None:
        """Das Rig zurueck in den Datenbetrieb stellen und Split abschalten.

        Sebastian, 14.11.2026: "sie soll auf den passenden Modus stellen und
        bis dahin nicht senden". Das Nicht-Senden besorgt der mode_guard;
        hier wird gestellt, und eine Sperre, die nur deswegen bestand, wird
        danach aufgehoben. Anders als ``rig_auto_restore`` fasst das weder
        Filter noch Dial an und gilt ohne Schalter, aber nur, solange die
        Station Betrieb faehrt: Nach "Stop" gehoert das Rig dem, der davor
        sitzt. Waehrend jemand am Geraet sendet (PTT an, kein eigener Burst)
        passiert nichts.
        """
        from ..statemachine.states import State

        rig = self._last_rig
        if self._tx_burst_active or rig is None or rig.ptt:
            return
        pf = _rig_profil_von(self.config)
        try:
            if rig.split_on:
                await self.rig.set_split_aus()
                rig.split_on = False
                log.info("Rig stand auf Split (%s) — abgeschaltet", anlass)
            if rig.mode is not None and rig.mode != pf.digital_mode:
                vorher = rig.mode
                await self.handle_set_mode(pf.digital_mode, pf.mode_width_hz)
                log.info("Rig stand auf %s (%s) — zurueck auf %s gestellt",
                         vorher, anlass, pf.digital_mode)
        except Exception as exc:
            log.warning("Betriebsart nicht zurueckstellbar (%s): %s", anlass, exc)
            return
        sm = self.state_machine
        if (sm.state is State.TX_LOCKED and not self._swr_cut_gesperrt
                and sm.ctx.last_lock_code in ("guard.mode", "guard.split")):
            log.info("Sperre wegen Betriebsart aufgehoben, das Rig steht wieder richtig")
            sm.on_user_reset_lock()
            self._push_status()

    def _betriebsart_richten_falls_noetig(self, anlass: str) -> None:
        """Vom Rig-Poll: hoechstens alle 5 s, nur im Betrieb."""
        rig = self._last_rig
        if rig is None or not self._station_aktiv():
            return
        soll = _rig_profil_von(self.config).digital_mode
        falsch = (rig.mode is not None and rig.mode != soll) or rig.split_on is True
        if not falsch or time.monotonic() - self._betriebsart_gerichtet_at < 5.0:
            return
        self._betriebsart_gerichtet_at = time.monotonic()
        self._spawn(self._betriebsart_richten(anlass), name="betriebsart-richten")

    def _starte_vorab_decode_falls_noetig(self) -> None:
        """Die Vorab-Schleife starten, wenn der Schalter an ist und sie nicht laeuft.

        Bis 2026-11-14 geschah das nur in start(): Wer ``decoder_pre_decode``
        ueber die Konfiguration einschaltete, bekam ihn erst nach dem
        naechsten Neustart.
        """
        if not getattr(self.config.operating, "decoder_pre_decode", False):
            return
        if any(t.get_name() == "vorab-decode" and not t.done() for t in self._bg_tasks):
            return
        self._spawn(self._vorab_decode_loop(), name="vorab-decode")

    def _schedule_rig_restore(self, reason: str) -> None:
        """Auto-Restore aus der Tamper-Erkennung, hoechstens alle 15 s."""
        if not getattr(self.config.operating, "rig_auto_restore", False):
            return
        if time.monotonic() - self._rig_restore_last_at < 15.0:
            return
        self._rig_restore_last_at = time.monotonic()
        self._spawn(self.handle_restore_rig_settings(reason), name="rig-restore")

    async def handle_set_mode(self, mode: str, bandwidth_hz: int = 2700) -> None:
        """Wrap rig.set_mode + Echo-Registration fuer Tamper-Detection."""
        async with self._tx_freigabe_lock:
            if self._tx_burst_active:
                raise RuntimeError(_t("lock.tx_busy"))
            if mode != self._last_rig.mode:
                self._betrieb_gewechselt()
            await self.rig.set_mode(mode, bandwidth_hz)
            # Den Schnappschuss mitziehen, sonst sperrt der mode_guard bis zum
            # naechsten Poll gegen die alte Betriebsart.
            if self._last_rig is not None:
                self._last_rig.mode = mode
            self._register_app_command("mode", mode)
            self._register_app_command("bandwidth_hz", int(bandwidth_hz))

    async def _notify_power_over_cap(self, rig_w: int, legal_w: int) -> None:
        """Push: Rig ohne setzbare Leistung steht ueber dem erlaubten Wert."""
        ntfy = self.integrations.ntfy
        if ntfy is None or not ntfy.enabled:
            return
        try:
            await ntfy.notify(
                _t("push.power_over_cap_msg", rig=rig_w, legal=legal_w, model=self.config.rig.model),
                title=_t("push.power_over_cap_title"), priority="high", tags=["warning"],
            )
        except Exception as exc:
            log.warning("power-over-cap push failed: %s", exc)

    async def _notify_power_tamper(self, rig_w: int, expected_w: int) -> None:
        """Push: TX-Power wurde am Rig (extern) verstellt."""
        ntfy = self.integrations.ntfy
        if ntfy is None or not ntfy.enabled:
            return
        await ntfy.notify(
            _t("push.power_tamper_msg", rig=rig_w, expected=expected_w),
            title=_t("push.tamper_settings_title"),
            priority="default",
            tags=["warning"],
        )

    async def _notify_mode_tamper(self, rig_mode: str, expected_mode: str) -> None:
        """Push: Mode wurde am Rig verstellt (z.B. PKTUSB → USB)."""
        ntfy = self.integrations.ntfy
        if ntfy is None or not ntfy.enabled:
            return
        await ntfy.notify(
            _t("push.mode_tamper_msg", rig=rig_mode, expected=expected_mode),
            title=_t("push.tamper_mode_title"),
            priority="high",
            tags=["warning"],
        )

    async def _notify_cq_idle_timeout(self, cq_count: int, elapsed_min: float) -> None:
        """Push: CQ ruft seit X min ohne Antwort. Pi macht NICHT von
        selbst aus — Sebastian entscheidet via Action-Button.
        """
        ntfy = self.integrations.ntfy
        if ntfy is None or not ntfy.enabled:
            return
        await ntfy.notify(
            _t("push.cq_idle_msg", min=f"{elapsed_min:.0f}", count=cq_count),
            title=_t("push.cq_idle_title"),
            priority="default",
            tags=["warning"],
        )

    def _tuner_soll(self) -> str:
        """Soll des Tuners: der Arm des laufenden Vergleichs, sonst die Einstellung."""
        op = self.config.operating
        if getattr(op, "rig_tuner_ab", False):
            from ..analyse import tuner_vergleich
            return tuner_vergleich.arm_zu(time.time())
        return getattr(op, "rig_tuner_soll", "an")

    def _pruefe_empfang(self, rig_mode: str | None, expected_mode: str) -> None:
        """NR/NB/ANF/ATT am Rig: einmal melden je neuem Zustand, NR/NB/ANF im
        Datenbetrieb abschalten. In anderen Betriebsarten hoert vielleicht
        jemand mit — dann bleibt es bei der Meldung."""
        tuner_soll = self._tuner_soll()
        stoerer = _rig_abweichungen(
            self._last_rig, tuner_soll,
            agc_frei=bool(getattr(self.config.operating, "rig_agc_ab", False)))
        # Nach "Stop" gehoert das Rig dem, der davor sitzt: nichts melden,
        # nichts zurueckstellen. Den Merker loeschen, damit nach dem naechsten
        # Start eine noch bestehende Abweichung wieder gemeldet und korrigiert wird.
        if not stoerer or not self._station_aktiv():
            self._last_empfang_alert = None
            return
        if not self._tamper_armed:
            return
        abschalten = [s for s in stoerer if _RIG_REGEL[s][3] is not None]
        aus = bool(abschalten) and rig_mode == expected_mode and \
            getattr(self.config.operating, "rig_empfang_schuetzen", True)
        # Zum Tuner wird nichts gemeldet (Sebastian 2026-10-11) — er wird
        # still auf sein Soll gestellt.
        zurueck = abschalten
        stoerer = [s for s in stoerer if s != "TUNER"]
        if not stoerer:
            self._last_empfang_alert = None
        elif self._last_empfang_alert != tuple(stoerer):
            self._last_empfang_alert = tuple(stoerer)
            self._rig_bedient_at = time.monotonic()
            # Anzeigenamen statt Schluessel: "TUNER ... eingeschaltet" stand
            # am 10.10. im Protokoll, als der Tuner AUS war.
            log.warning("Empfangs-Tamper: am Rig abweichend: %s (Betriebsart %s)",
                        ", ".join(_RIG_REGEL[s][1] for s in stoerer if s in _RIG_REGEL),
                        rig_mode)
            # Hoechstens eine Meldung je Einstellung in zehn Minuten. Am
            # 10.10.2026 drehte jemand fuenf Minuten lang am RF/SQL-Knopf, die
            # Station stellte jedes Mal zurueck — neun Meldungen.
            schluessel = tuple(sorted(stoerer))
            if time.monotonic() - self._empfang_push_at.get(schluessel, -1e9) >= 600.0:
                self._empfang_push_at[schluessel] = time.monotonic()
                asyncio.create_task(self._notify_empfang_tamper(stoerer, abgeschaltet=aus),
                                    name="empfang-tamper-push")
        if aus:
            self._schedule_empfang_restore(zurueck)

    async def _notify_empfang_tamper(self, stoerer: list[str], *, abgeschaltet: bool) -> None:
        """Push: NR/NB/ANF/ATT am Rig eingeschaltet."""
        ntfy = self.integrations.ntfy
        if ntfy is None or not ntfy.enabled:
            return
        was = ", ".join(_RIG_REGEL[s][1] for s in stoerer if s in _RIG_REGEL)
        await ntfy.notify(
            _t("push.rx_tamper_aus" if abgeschaltet else "push.rx_tamper_msg", was=was),
            title=_t("push.rx_tamper_title"),
            priority="default",
            tags=["warning"],
        )

    def _agc_vergleich(self, rig_mode: str | None, expected_mode: str) -> None:
        """A/B: die AGC auf den Arm des laufenden 15-Minuten-Blocks stellen.

        Nur solange die Station laeuft, im Datenbetrieb und nie waehrend
        einer Aussendung. Der Arm haengt allein an der Uhr
        (analyse/agc_vergleich.py) — die Auswertung ordnet jeden Decode
        ueber seinen Zeitstempel zu.
        """
        if not getattr(self.config.operating, "rig_agc_ab", False):
            return
        if not self._tamper_armed or not self._station_aktiv() or self._tx_burst_active:
            return
        if rig_mode != expected_mode:
            return
        from ..analyse import agc_vergleich as agc
        soll = agc.arm_zu(time.time())
        if getattr(self._last_rig, "agc_mode", None) is None:
            return                      # Rig meldet keine AGC
        ist = agc.arm_von_rig(self._last_rig.agc_mode,
                              getattr(self._last_rig, "agc_zeit_s", None))
        if ist == soll:
            return
        jetzt = time.monotonic()
        if jetzt - self._agc_gesetzt_at < 10.0:
            return
        self._agc_gesetzt_at = jetzt
        log.info("AGC-Vergleich: %s -> %s", ist, soll)
        asyncio.create_task(self._agc_setzen(*agc.EINSTELLUNG[soll]), name="agc-vergleich")

    async def _agc_setzen(self, stufe: int, zeit_s: float) -> None:
        try:
            await self.rig.set_agc(stufe)
            await self.rig.set_level("AGC_TIME", zeit_s)
        except Exception as exc:
            log.info("AGC nicht setzbar: %s", exc)

    _VD_SCHRITT_V = 0.2
    _VD_GRUNDLINIE_S = 600.0
    _VD_WARN_ABSTAND_S = 1800.0

    def _buche_versorgung(self) -> None:
        """Versorgungsspannung und Endstufenstrom mitschreiben und warnen.

        Am 02.10.2026 fiel das Rig am Ende einer Aussendung aus; ob das
        Netzteil die Ursache war, liess sich nicht belegen, weil die Spannung
        nirgends stand. Empfang und Senden werden getrennt gebucht: Der
        Einbruch unter Last ist die Groesse, an der ein alterndes Netzteil
        oder ein Uebergangswiderstand im Kabel sichtbar wird.

        Sparsam wie beim SWR: ein Eintrag bei merklicher Aenderung, sonst
        alle zehn Minuten einer je Zustand. Die Warnung gilt auch nach Stop —
        Ueberspannung schadet dem Geraet, gleich wer es bedient.
        """
        rig = self._last_rig
        vd = getattr(rig, "vd_v", None)
        if not isinstance(vd, (int, float)) or vd <= 0:
            return
        senden = bool(getattr(rig, "ptt", False))
        jetzt = time.monotonic()
        # Direkt nach dem Tasten steht noch der Wert davor im Messwerk.
        if senden and self._ptt_on_at > 0 and jetzt - self._ptt_on_at < 1.5:
            return
        op = self.config.operating
        if vd > op.rig_vd_max_v or vd < op.rig_vd_min_v:
            if jetzt - self._vd_warn_at >= self._VD_WARN_ABSTAND_S or self._vd_warn_at == 0.0:
                self._vd_warn_at = jetzt
                hoch = vd > op.rig_vd_max_v
                log.warning("Versorgungsspannung am Rig %.1f V ausserhalb %.1f–%.1f V",
                            vd, op.rig_vd_min_v, op.rig_vd_max_v)
                self._spawn(self._notify_versorgung(
                    float(vd), op.rig_vd_max_v if hoch else op.rig_vd_min_v, hoch=hoch),
                    name="versorgung-warnung")
        if not self.db_enabled:
            return
        # Am Uebergang passen PTT-Meldung und Messwerk kurz nicht zusammen:
        # Am 10.10.2026 standen 22 von 116 Zeilen im falschen Zustand (z. B.
        # "Empfang" mit 11,8 A). Der Endstufenstrom entscheidet; was nicht
        # dazu passt, wird nicht gebucht.
        id_roh = getattr(rig, "id_a", None)
        if isinstance(id_roh, (int, float)) and not versorgung_passt(senden, float(id_roh)):
            return
        vorher = self._vd_log.get(senden)
        if (vorher is not None and abs(vd - vorher[0]) < self._VD_SCHRITT_V
                and jetzt - vorher[1] < self._VD_GRUNDLINIE_S):
            return
        self._vd_log[senden] = (float(vd), jetzt)
        id_a = getattr(rig, "id_a", None)
        # Nicht ueber _spawn: der meldet jedes regulaere Ende im Protokoll,
        # und das waere hier eine Zeile je Messwert.
        asyncio.create_task(self._persist_versorgung(
            senden, float(vd), float(id_a) if isinstance(id_a, (int, float)) else None),
            name="versorgung-log")

    async def _persist_versorgung(self, senden: bool, vd_v: float, id_a: float | None) -> None:
        """Fail-soft — eine Messreihe darf den Sendebetrieb nie kosten."""
        try:
            from ..db.models import VersorgungLog
            async with session_scope() as s:
                s.add(VersorgungLog(ts=datetime.now(UTC), senden=senden,
                                    vd_v=vd_v, id_a=id_a))
        except Exception as exc:
            log.debug("Versorgung nicht gespeichert: %s", exc)

    async def _notify_versorgung(self, vd_v: float, grenze: float, *, hoch: bool) -> None:
        ntfy = self.integrations.ntfy
        if ntfy is None or not ntfy.enabled:
            return
        await ntfy.notify(
            _t("push.vd_hoch" if hoch else "push.vd_tief",
               v=f"{vd_v:.1f}", grenze=f"{grenze:.1f}"),
            title=_t("push.vd_title"),
            priority="high",
            tags=["warning", "zap"],
        )

    def _schedule_empfang_restore(self, namen: list[str]) -> None:
        """NR/NB/ANF abschalten, hoechstens alle 15 s, nie waehrend eines Bursts."""
        if self._tx_burst_active:
            return
        if time.monotonic() - self._empfang_restore_last_at < 15.0:
            return
        self._empfang_restore_last_at = time.monotonic()
        self._spawn(self._empfang_aus(list(namen)), name="empfang-restore")

    async def _empfang_aus(self, namen: list[str]) -> None:
        """Abweichende Einstellungen auf das FT8-Soll zurueckstellen."""
        for n in namen:
            korrektur = _RIG_REGEL.get(n, (None, None, None, None))[3]
            if korrektur is None:
                continue
            try:
                art = korrektur[0]
                if n == "TUNER":
                    await self.rig.set_func("TUNER", self._tuner_soll() == "an")
                elif art == "func":
                    await self.rig.set_func(korrektur[1], False)
                elif art == "func_an":
                    await self.rig.set_func(korrektur[1], True)
                elif art == "level":
                    await self.rig.set_level(korrektur[1], korrektur[2])
                elif art == "pbt":
                    await self.rig.set_level("PBT_IN", _PBT_MITTE)
                    await self.rig.set_level("PBT_OUT", _PBT_MITTE)
                elif art == "split":
                    await self.rig.set_split_aus()
                elif art == "agc":
                    from ..analyse import agc_vergleich as agc
                    await self._agc_setzen(*agc.EINSTELLUNG["SLOW"])
                log.info("Rig-Einstellung zurueckgestellt: %s", n)
            except Exception as exc:   # Rig kennt die Funktion nicht o. ae.
                log.info("Rig-Einstellung %s nicht zurueckstellbar: %s", n, exc)

    async def _notify_bandwidth_tamper(self, rig_bw: int, expected_bw: int) -> None:
        """Push: Filterbreite wurde am Rig verstellt."""
        ntfy = self.integrations.ntfy
        if ntfy is None or not ntfy.enabled:
            return
        await ntfy.notify(
            _t("push.bw_tamper_msg", rig=rig_bw, expected=expected_bw),
            title=_t("push.tamper_filter_title"),
            priority="default",
            tags=["warning"],
        )

    def _legal_max_power_w(self) -> int:
        """Obergrenze fuer die TX-Leistung auf dem aktuell aktiven Band.

        ``AppConfig.effective_max_power_w()`` ist das MIN aus Lizenz-Cap
        (Klasse A auf 60m z.B. 15 W), Rig-Hardware-Cap und CEPT-Power-Cap
        im Gastland. Der Slider clampte lange nur gegen den Rig-Cap und
        durfte damit ueber das legal Erlaubte hinaus.

        Faellt auf den reinen Rig-Cap zurueck, wenn das Band unbekannt ist
        (Boot vor dem ersten Rig-Poll) oder die Config es nicht kennt —
        mehr Information liegt dann nicht vor. Ist das Band fuer die Klasse
        gar nicht freigegeben (Cap 0), sperrt der license_guard das Senden
        ohnehin; wir lassen den Slider dann am Rig-Cap statt ihn auf 1 W zu
        kicken (dieselbe Ueberlegung wie in
        :meth:`_compute_safe_default_power_w`).
        """
        rig_max = self.config.rig.effective_max_power_w
        band = self._last_active_band
        if not band:
            return rig_max
        try:
            eff = self.config.effective_max_power_w(band)
        except Exception:
            return rig_max
        return eff if eff > 0 else rig_max

    async def handle_tx_power(self, watts: int) -> None:
        """Set the rig's TX power, clamped to 1..legal max for the band.

        Sebastian 2026-05-24: persistiert NUR ins runtime_state.json
        (zusammen mit audio_gain) — frueher haben wir den Wert in
        ``operator.default_power_w`` der YAML geschrieben, das aber
        wird auch als Slider-MAX-Cap benutzt und hat sich beim
        Runter-Schieben permanent eingebrannt. Jetzt ist die Trennung
        sauber: ``default_power_w`` = Boot-Default, runtime_state =
        aktueller Slider-Stand.
        """
        rig_max_w = self.config.rig.effective_max_power_w
        watts = max(1, min(self._legal_max_power_w(), int(watts)))
        if not _rig_profil_von(self.config).power_settable:
            # FT-817/818: Leistung wird am Geraet gewaehlt; der Poll liest
            # sie zurueck und setzt _tx_power_w. Ein Set-Befehl kaeme mit
            # RPRT-Fehler zurueck und der Slider wuerde luegen.
            log.info("TX-Power: Rig %s stellt Leistung nur am Geraet (%d W angefragt, "
                     "bleibt bei %d W)", self.config.rig.model, watts, self._tx_power_w)
            return
        # Normiert wird gegen den RIG-Vollausschlag, nicht gegen das legale
        # Limit: Hamlib RFPOWER ist 0.0..1.0 der Rig-Skala. Gegen den
        # legalen Cap zu teilen wuerde bei z.B. 15 W Limit volle 100 W
        # kommandieren — also genau das Gegenteil des Gewollten.
        norm = watts / rig_max_w
        try:
            await self.rig.set_rfpower(norm)
            # Echo-Registration: der naechste rig-Poll wird diesen Wert
            # zurueckmelden — markieren damit der Tamper-Detector nicht
            # ausloest.
            self._register_app_command("rfpower_norm", norm)
        except Exception as exc:
            log.warning("set_rfpower failed: %s", exc)
        self._tx_power_w = watts
        # Persistenz via runtime_state.json (selbe File wie audio_gain).
        # Throttle-Schutz steckt im _maybe_persist_runtime_state — der
        # wird ohnehin jedes Slot vom slot_loop aufgerufen, aber wir
        # forcen hier eine Persistenz weil der User explizit den
        # Slider bewegt hat.
        self._maybe_persist_runtime_state(force=True)

    def _compute_safe_default_power_w(self, band: str | None = None) -> int | None:
        """Effective-max / 2 als sicherer Default fuer das gegebene Band.

        Sebastian 2026-05-24 (v0.2.3): Safety-Floor-Default. Bei
        Reset-Events (Boot, Operator-Wechsel, Rig-Wechsel, Bandwechsel)
        nehmen wir max(1, effective_max // 2) als Obergrenze.

        v0.4.5 (Sebastian-Bug 1W-Clamp): wenn das Band fuer die Klasse
        gar nicht freigegeben ist (effective_max == 0), gibt es KEINEN
        sinnvollen Safety-Floor — Senden ist eh durch antenna_guard /
        license_guard blockiert. Wir returnen None damit der Caller
        skipt statt den User-Slider auf 1W zu kicken (war ein vergiftetes
        Geschenk: Pi wechselte spaeter aufs erlaubte Band zurueck und
        blieb bei 1W stehen).

        Wenn ``band`` None ist oder nicht in der Config existiert, fallen
        wir auf ``rig.effective_max_power_w`` zurueck (das ist der Hard-
        Cap des Rigs unabhaengig vom Band — niemals None).
        """
        eff_max = self._compute_band_max_power_w(band)
        if eff_max is None:
            # Band nicht erlaubt fuer die Klasse → kein Floor anwenden
            return None
        return max(1, eff_max // 2)

    def _compute_band_max_power_w(self, band: str | None = None) -> int | None:
        """Was Lizenzklasse und Rig auf diesem Band ueberhaupt zulassen.

        Die harte Obergrenze, nicht der halbierte Vorsichtswert. None, wenn
        das Band fuer die Klasse gar nicht freigegeben ist.
        """
        eff_max: int | None = None
        if band is not None:
            try:
                eff_max = self.config.effective_max_power_w(band)
            except Exception:
                eff_max = None
        if eff_max is None:
            eff_max = self.config.rig.effective_max_power_w
        return None if eff_max <= 0 else eff_max

    async def _apply_tx_power_safety_floor(
        self, reason: str, band: str | None = None
    ) -> None:
        """Clamp ``_tx_power_w`` auf safe-default WENN aktuell drueber.

        Variante B (Sebastian 2026-05-24, v0.2.3): wir greifen nur ein
        wenn die aktuelle Leistung ueber dem Safety-Floor liegt. QRP-
        Settings darunter bleiben unangetastet.

        v0.4.5: wenn das Band fuer die Klasse nicht freigegeben ist
        (safe == None), skippen wir die Floor-Anwendung komplett.

        Reasons (fuer Logs): "boot", "operator_switch", "rig_change",
        "band_change".
        """
        active_band = band if band is not None else self._last_active_band
        safe = self._compute_safe_default_power_w(active_band)
        if safe is None:
            log.info(
                "tx-power safety-floor (%s): band=%s nicht fuer Klasse "
                "freigegeben — skip (TX wird ohnehin von Guards blockiert)",
                reason, active_band or "?",
            )
            return
        # 2026-09-09 (Sebastian): Der aus runtime_state geladene Wert ist eine
        # bewusst gesetzte Leistung und soll einen Neustart ueberleben. Bisher
        # kam die Station nach jedem Self-Update mit der halbierten Leistung
        # hoch (70 -> 50 W), weil beim Boot das Band noch unbekannt ist und
        # gleich danach der erste Bandaufschlag denselben Floor nochmal warf.
        # Begrenzt wird der Wert weiterhin — aber auf das, was Lizenzklasse
        # und Rig auf diesem Band zulassen, statt auf die Haelfte davon.
        # Echte Bandwechsel danach, Operator- und Rig-Wechsel klemmen
        # unveraendert auf den Vorsichtswert; gesendet wird bis zum ersten
        # Rig-Kontakt ohnehin nicht (rig_link_guard).
        if self._tx_power_from_state and reason in ("boot", "band_change"):
            if reason == "band_change":
                self._tx_power_from_state = False
            hard = self._compute_band_max_power_w(active_band)
            if hard is None or self._tx_power_w <= hard:
                if self._tx_power_w > safe:
                    log.info(
                        "tx-power safety-floor (%s): %dW aus runtime_state bleiben stehen "
                        "(Grenze der Klasse auf %s: %sW); Vorsichtswert %dW greift ab dem "
                        "naechsten Bandwechsel",
                        reason, self._tx_power_w, active_band or "?",
                        hard if hard is not None else "?", safe,
                    )
                return
            log.info(
                "tx-power safety-floor (%s): %dW aus runtime_state ueber der Grenze "
                "der Klasse auf %s — klemme auf %dW",
                reason, self._tx_power_w, active_band or "?", hard,
            )
            safe = hard
        if self._tx_power_w <= safe:
            log.info(
                "tx-power safety-floor (%s): aktuell %dW <= safe %dW — keine Aenderung",
                reason, self._tx_power_w, safe,
            )
            # Beim Operator- und Rig-Wechsel wurde der interne Wert gerade
            # erst ueberschrieben; das Geraet steht noch, wo der Vorgaenger
            # es gelassen hat. Bis 2026-11-14 ging dann kein Befehl hinaus:
            # DO3XR sendete mit den 100 W von DK9XR weiter, und der naechste
            # Poll uebernahm sie als "extern verstellt".
            if reason in ("operator_switch", "rig_change"):
                await self._rig_auf_leistung(self._tx_power_w, reason)
            return
        old = self._tx_power_w
        log.info(
            "tx-power safety-floor (%s): clamp %dW -> %dW (band=%s)",
            reason, old, safe, active_band or "?",
        )
        # Best-effort: rig physisch auf den safe-Wert ziehen. Wenn das
        # Rig nicht erreichbar ist (z.B. beim Boot bevor rigctld up
        # ist), trotzdem den internen Wert setzen — der wird beim
        # naechsten erfolgreichen Set-Befehl ans Rig synchronisiert.
        max_w = self.config.rig.effective_max_power_w
        if not _rig_profil_von(self.config).power_settable:
            # Nicht setzbar: nur der Bediener kann am Geraet reduzieren.
            # Der Poll meldet den Ist-Wert; liegt er ueber dem Erlaubten,
            # kommt die Meldung aus dem Poll-Block (power_manual_over_cap).
            log.warning("tx-power safety-floor (%s): Rig %s nicht setzbar — bitte am Geraet "
                        "auf hoechstens %d W stellen", reason, self.config.rig.model, safe)
            return
        try:
            await self.rig.set_rfpower(safe / max_w)
            self._register_app_command("rfpower_norm", safe / max_w)
        except Exception as exc:
            log.warning(
                "tx-power safety-floor: set_rfpower failed: %s "
                "(internal value gesetzt, sync beim naechsten erfolgreichen Set)",
                exc,
            )
        self._tx_power_w = safe
        self._maybe_persist_runtime_state(force=True)

    async def _rig_auf_leistung(self, watt: int, anlass: str) -> None:
        """Den internen Leistungswert ans Geraet schicken, falls es setzbar ist."""
        if not _rig_profil_von(self.config).power_settable:
            return
        max_w = self.config.rig.effective_max_power_w
        try:
            await self.rig.set_rfpower(watt / max_w)
            self._register_app_command("rfpower_norm", watt / max_w)
        except Exception as exc:
            log.warning("tx-power (%s): set_rfpower failed: %s", anlass, exc)

    async def _bandwechsel_pruefen(self, band: str | None, anlass: str) -> None:
        """Die Leistungsgrenze des neuen Bands durchsetzen, bevor dort gesendet wird.

        Bis 2026-11-14 bemerkte nur ``status()`` einen Bandwechsel, und das
        erst nach den Aussendungen des Slots: Ohne offene Weboberflaeche ging
        der erste Burst auf dem neuen Band mit der alten Leistung hinaus,
        etwa 70 W auf 60 m, wo 15 W gelten.
        """
        if band is None or band == self._last_active_band:
            return
        vorher = self._last_active_band
        self._last_active_band = band
        log.info("band change detected %s -> %s (%s), tx-power safety-floor",
                 vorher or "?", band, anlass)
        await self._apply_tx_power_safety_floor("band_change", band=band)

    async def handle_set_antenna(self, name: str) -> None:
        """Select the active antenna profile (drives band-lockout guard)."""
        self._active_antenna = name

    async def on_config_changed(self, new_cfg: AppConfig) -> None:
        """Hot-reload: a new config came in via /api/config PUT.

        Refresh anything that's cached from the old config:
        * active antenna might no longer exist → fall back to first
        * the state-machine context's callsign / limits change
        * online-integration clients get rebuilt with new credentials
        """
        previous_mode = self._valid_digital_mode(self.config.operating.mode)
        vorige_default_power = self.config.operator.default_power_w
        self.config = new_cfg
        # Antenna validity
        antenna_names = {a.name for a in new_cfg.antennas}
        if self._active_antenna not in antenna_names:
            self._active_antenna = (
                new_cfg.antennas[0].name if new_cfg.antennas else None
            )
        # State-machine context: callsign + locator may have changed
        self.state_machine.ctx.callsign = new_cfg.operator.callsign
        self.state_machine.ctx.home_country = new_cfg.operator.home_country
        self.state_machine.ctx.current_operating_country = new_cfg.operator.current_operating_country
        self.state_machine.ctx.current_operating_suffix = new_cfg.operator.current_operating_suffix
        if new_cfg.operator.default_locator:
            self.state_machine.ctx.my_grid = new_cfg.operator.default_locator
        # Operating limits → guards
        self.state_machine.limits.swr_max = new_cfg.operating.swr_max
        self.state_machine.limits.alc_max = new_cfg.operating.alc_max
        # Jedes Guard-Limit mit Config-Gegenstueck gehoert hierher — sonst
        # wirkt eine Einstellung erst nach dem naechsten Service-Neustart
        # (Audit 2026-09-06 C3: rig_link_max_age_s lag genau so herum).
        self.state_machine.limits.rig_link_max_age_s = new_cfg.operating.rig_link_max_age_s
        self.state_machine.limits.battery_min_v = new_cfg.operating.battery_min_v
        self.state_machine.limits.dial_tolerance_hz = new_cfg.operating.dial_tolerance_hz
        self.state_machine.qso_max_stale_slots = new_cfg.operating.qso_max_stale_slots
        self.state_machine.qso_max_cq_resends = new_cfg.operating.qso_max_cq_resends
        self.state_machine.qso_max_report_resends = new_cfg.operating.qso_max_report_resends
        self.state_machine.qso_failed_cooldown_s = float(
            new_cfg.operating.qso_failed_cooldown_min * 60
        )
        self.state_machine.qso_failed_cooldown_went_silent_multiplier = (
            new_cfg.operating.qso_failed_cooldown_went_silent_multiplier
        )
        self.state_machine.qso_failed_cooldown_repeat_multiplier = (
            new_cfg.operating.qso_failed_cooldown_repeat_multiplier
        )
        self.state_machine.qso_failed_cooldown_max_s = float(
            new_cfg.operating.qso_failed_cooldown_max_min * 60
        )
        self.state_machine.qso_report_extra_resends = (
            new_cfg.operating.qso_report_extra_resends
        )
        self.state_machine.qso_report_extra_resend_snr_db = (
            new_cfg.operating.qso_report_extra_resend_snr_db
        )
        self.state_machine.qso_report_extra_resend_psk_snr_db = (
            new_cfg.operating.qso_report_extra_resend_psk_snr_db
        )
        # Directed-CQ aus Config in ctx (Audit F7 v0.3.4).
        self.state_machine.ctx.cq_directed = (new_cfg.operating.cq_directed or "").upper()
        # FT8 ↔ FT4 Mode-Switch (Audit F6 v0.4.0): decode_source.mode live
        # umstellen damit der naechste Slot mit dem richtigen Decoder +
        # Window-Groesse arbeitet. Sebastian 2026-06-11: zusaetzlich die
        # SlotClock-Kadenz LIVE auf 7.5 s (FT4) / 15 s (FT8) ziehen — der
        # laufende async-Iterator liest _slot_seconds pro Slot neu, also kein
        # Service-Restart mehr noetig (vorher lief FT4 am 15-s-Takt → der
        # Decoder erwartete 7.5-s-Fenster → "short by samples, zero-padded").
        new_mode = self._valid_digital_mode(new_cfg.operating.mode)
        mode_runtime_changed = await self._sync_digital_mode_runtime(
            previous_mode, new_mode, "config_hot_reload"
        )
        # v0.6.0 Phase C: decoder_mode (standard|deep|multi) live-switch
        # auf der Pipeline ohne Restart. Pi-Last-adaptive Fallback bleibt
        # aktiv — wenn deep zu hoch laufen sollte, faellt Pipeline-Watchdog
        # selbst zurueck.
        new_decoder_mode = getattr(new_cfg.operating, "decoder_mode", "standard")
        if (hasattr(self.decode_source, "decoder_mode")
                and self.decode_source.decoder_mode != new_decoder_mode):
            log.info(
                "decoder_mode switch: %s -> %s",
                self.decode_source.decoder_mode, new_decoder_mode,
            )
            self.decode_source.decoder_mode = new_decoder_mode
            self.decode_source._consecutive_late_slots = 0
        if hasattr(self.decode_source, "two_stage"):
            setattr(self.decode_source, "two_stage",
                    bool(getattr(new_cfg.operating, "decoder_late_pass", True)))
            setattr(self.decode_source, "late_ldpc_pct",
                    int(getattr(new_cfg.operating, "decoder_late_ldpc_pct", 250)))
            setattr(self.decode_source, "jt9_enabled",
                    bool(getattr(new_cfg.operating, "decoder_jt9", True)))
            setattr(self.decode_source, "jt9_depth",
                    int(getattr(new_cfg.operating, "decoder_jt9_depth", 2)))
            setattr(self.decode_source, "jt9_ft4", bool(getattr(new_cfg.operating, "decoder_jt9_ft4", True)))
            setattr(self.decode_source, "jt9_ap", bool(getattr(new_cfg.operating, "decoder_jt9_ap", True)))
            setattr(self.decode_source, "jt9_ap_flags", int(getattr(new_cfg.operating, "decoder_jt9_ap_flags", 1)))
        self._starte_vorab_decode_falls_noetig()
        # v0.7.0 Build 3: auto_notch_enabled live-toggle
        new_notch_enabled = getattr(new_cfg.operating, "auto_notch_enabled", True)
        has_notch_now = getattr(self.decode_source, "notch_detector", None) is not None
        if new_notch_enabled != has_notch_now:
            if new_notch_enabled:
                from ..audio.notch import NotchDetector
                self.decode_source.notch_detector = NotchDetector()
                log.info("auto-notch: ENABLED via config")
            else:
                self.decode_source.notch_detector = None
                log.info("auto-notch: DISABLED via config")
        # Sebastian v0.4.2: nach Mode-Switch Rig-Dial auf das richtige
        # Sub-Band setzen (FT4 hat eigene Frequenzen pro Band, sonst
        # hoert der FT4-Decoder weiter auf FT8-Freq).
        if previous_mode != new_mode or mode_runtime_changed:
            await self._ensure_dial_matches_mode(
                f"mode_switch:{previous_mode}->{new_mode}"
            )
        # Sendeleistung nur uebernehmen, wenn sie im Formular tatsaechlich
        # GEAENDERT wurde — verglichen mit der vorigen Konfiguration, nicht
        # mit dem Laufzeitwert.
        #
        # Der Vergleich lief frueher gegen self._tx_power_w und schlug
        # damit immer an, sobald Konfiguration und Laufzeitwert
        # auseinanderlagen. Genau das ist der Normalfall: Der Laufzeitwert
        # ueberlebt Updates ueber runtime_state, der Konfigurationswert
        # bleibt auf dem Stand der Ersteinrichtung. Am 2026-09-14 loeste
        # ein Speichern der Konfigseite (es ging um einen A/B-Schalter,
        # nicht um die Leistung) deshalb die Meldung "EXTERN verstellt"
        # samt Push aus: Die Station setzte sich auf den Konfigurationswert
        # 10 W, sah am Rig 70 W und schloss auf einen Eingriff am Geraet.
        if new_cfg.operator.default_power_w != vorige_default_power:
            self._tx_power_w = new_cfg.operator.default_power_w
        # Rig-Wechsel-Detection (Sebastian 2026-05-24, v0.2.3): wenn der
        # User in der Config einen anderen Rig-Typ (hamlib_id) gewaehlt
        # hat, triggert das den Safety-Floor — Power-Cap des neuen Rigs
        # koennte niedriger sein, und die User-Setting ist nicht mehr
        # garantiert sicher.
        try:
            new_hamlib_id = new_cfg.rig.hamlib_id
        except Exception:
            new_hamlib_id = None
        if (
            new_hamlib_id is not None
            and self._last_rig_hamlib_id is not None
            and new_hamlib_id != self._last_rig_hamlib_id
        ):
            log.info(
                "config hot-reload: rig change %s -> %s, applying tx-power safety-floor",
                self._last_rig_hamlib_id, new_hamlib_id,
            )
            # Audit C5: der Gain gehoert zur Audio-Kette des Rigs. Fuer das
            # neue Modell den gespeicherten Wert nehmen, sonst Config-Default
            # — nie den eingeregelten Wert des alten Rigs weiterfahren.
            # VOR dem Safety-Floor: der persistiert den Runtime-State, und
            # self.config zeigt hier schon auf das neue Rig — er wuerde den
            # alten Gain unter dem neuen Modell ablegen und wir laesen ihn
            # gleich wieder ein.
            new_gain: float | None = None
            try:
                data = json.loads(self._runtime_state_path.read_text(encoding="utf-8"))
                by_rig = data.get("audio_gain_by_rig")
                if isinstance(by_rig, dict) and new_cfg.rig.model in by_rig:
                    new_gain = self._persisted_gain_for_rig(data, new_cfg.rig.model)
            except Exception:
                new_gain = None
            if new_gain is None:
                new_gain = float(new_cfg.operating.audio_gain)
            log.info("rig change: audio_gain %.2f -> %.2f (%s)",
                     self._audio_gain, new_gain, new_cfg.rig.model)
            self._audio_gain = new_gain
            self._pwr_integrator = 0.0
            await self._apply_tx_power_safety_floor("rig_change")
        self._last_rig_hamlib_id = new_hamlib_id
        # Online-integrations: tear down + rebuild
        self._init_integrations()
        self._starte_logbuch_uploads_falls_noetig()
        self.starte_eqsl_loop_falls_noetig("config hot-reload")
        self.starte_lotw_loop_falls_noetig("config hot-reload")
        self.starte_qsl_inbox_loop_falls_noetig("config hot-reload")
        log.info(
            "config hot-reloaded: callsign=%s antenna=%s",
            self.state_machine.ctx.callsign, self._active_antenna,
        )

    # ------------------------------------------------------------------ event subscriptions (SSE)
    def subscribe_decodes(self) -> asyncio.Queue[DecodedMsg]:
        q: asyncio.Queue[DecodedMsg] = asyncio.Queue(maxsize=200)
        self._decode_subscribers.append(q)
        return q

    def unsubscribe_decodes(self, q: asyncio.Queue[DecodedMsg]) -> None:
        with contextlib.suppress(ValueError):
            self._decode_subscribers.remove(q)

    def subscribe_status(self) -> asyncio.Queue[OrchestratorStatus]:
        q: asyncio.Queue[OrchestratorStatus] = asyncio.Queue(maxsize=20)
        self._state_subscribers.append(q)
        return q

    def unsubscribe_status(self, q: asyncio.Queue[OrchestratorStatus]) -> None:
        with contextlib.suppress(ValueError):
            self._state_subscribers.remove(q)

    # ------------------------------------------------------------------ slot loop
    _last_rig: RigSnapshot = field(default_factory=RigSnapshot, init=False)
    # Monotonic-Zeitstempel des letzten BRAUCHBAREN Snapshots (siehe
    # rig_link_guard). None = seit dem Start noch keiner angekommen.
    _last_rig_at: float | None = field(default=None, init=False)
    # 2026-09-08: Zeitpunkt des Starts. Ohne ihn blieb rig_link_age_s fuer immer
    # None, wenn rigctld gar nicht erst hochkam — der Guard liess das durch und
    # die Box rief CQ ohne PTT-Steuerung (live erlebt: ft8-rigctld war disabled).
    _rig_watch_since: float = field(default_factory=time.monotonic, init=False)
    # Einmal pro Prozess: beim ersten brauchbaren Snapshot pruefen, ob PTT
    # noch von einem Vorgaenger-Prozess ansteht (siehe start()).
    _boot_ptt_checked: bool = field(default=False, init=False)

    def _vorab_gewuenscht(self) -> bool:
        """Soll der naechste Slot vorab dekodiert werden?

        Beim A/B wechselt das slotweise, damit sich beide Wege unter
        denselben Bandbedingungen vergleichen lassen — sonst misst man die
        Ausbreitung und nicht den Umbau.
        """
        op = self.config.operating
        if not getattr(op, "decoder_pre_decode", False):
            return False
        if getattr(op, "decoder_pre_decode_ab", False):
            # Bewusst gewuerfelt statt jeden zweiten Slot: Der Sende-Rhythmus
            # ist ebenfalls zwei Slots lang, und beide Takte synchronisierten
            # sich — dann fielen fast alle A/B-Slots auf Sende-Slots, in denen
            # der Vorab-Durchgang ohnehin uebersprungen wird. Gemessen:
            # 2 Laeufe in 20 Minuten statt der erwarteten 40.
            return random.random() < 0.5
        return True

    async def _vorab_decode_loop(self) -> None:
        """Decodiert kurz VOR der Slot-Grenze, damit die Sendung puenktlich ist.

        Der regulaere Weg beginnt erst an der Grenze und braucht 0,5-1,0 s;
        die Sendung geht dadurch rund eine Sekunde zu spaet raus. FT8-Signale
        enden nach 12,64 s — wer puenktlich sendet, ist also lange vor der
        Grenze vollstaendig im Ringpuffer.

        Der Durchgang laeuft im selben Pfad wie sonst (on_decodes), nur
        frueher. Findet er nichts, entscheidet der regulaere Durchgang wie
        bisher — es geht also nichts verloren, es kann nur frueher werden.
        """
        vorab = getattr(self.decode_source, "vorab_decode", None)
        if vorab is None:
            log.info("Vorab-Decode: Pipeline unterstuetzt ihn nicht — Schleife endet")
            return
        op0 = self.config.operating
        log.info("Vorab-Decode aktiv: %.2f s Vorlauf, A/B %s",
                 float(getattr(op0, "decoder_pre_decode_lead_s", 1.3)),
                 "an" if getattr(op0, "decoder_pre_decode_ab", False) else "aus")
        while True:
            try:
                op = self.config.operating
                slot_s = 7.5 if op.mode == "FT4" else 15.0
                lead = float(getattr(op, "decoder_pre_decode_lead_s", 1.3))
                jetzt = time.time()
                grenze = jetzt - (jetzt % slot_s) + slot_s
                schlaf = (grenze - lead) - jetzt
                if schlaf > 0:
                    await asyncio.sleep(schlaf)
                if not self._vorab_gewuenscht():
                    self._vorab_aktiv_diesen_slot = False
                    await asyncio.sleep(lead)      # bis hinter die Grenze
                    continue
                if self._in_slot_tick:
                    # Der regulaere Durchgang laeuft noch (voriger Slot) —
                    # dann nicht dazwischenfunken.
                    await asyncio.sleep(lead)
                    continue
                # Haben wir in diesem Slot selbst gesendet, ist das Audio
                # taub: Waehrend der eigenen Aussendung hoert die Station
                # nichts, der Durchgang fände per Konstruktion nichts und
                # kostete nur Rechenzeit. 38 % der Slots sind Sende-Slots.
                seit_tx = time.monotonic() - (self._last_tx_message_at or 0.0)
                if seit_tx < slot_s:
                    await asyncio.sleep(lead)
                    continue
                index = (self._last_slot.index + 1) if self._last_slot else 0
                if index == self._vorab_slot_index:
                    await asyncio.sleep(lead)
                    continue
                self._vorab_slot_index = index
                tick = SlotTick(
                    index=index, posix=grenze,
                    utc_start=datetime.fromtimestamp(grenze, tz=UTC),
                    slot_seconds=slot_s,
                )
                t0 = time.time()
                stop_nr = self._stop_nr
                decodes = await vorab(tick)
                dauer = time.time() - t0
                self._vorab_aktiv_diesen_slot = True
                st = self._vorab_stats
                st["laeufe"] = st.get("laeufe", 0) + 1
                st["letzte_dauer_s"] = round(dauer, 3)
                st["letzte_decodes"] = len(decodes)
                st["decodes_gesamt"] = st.get("decodes_gesamt", 0) + len(decodes)
                st["fertig_vor_grenze_s"] = round(
                    (tick.posix - time.time()), 3
                )
                if st["laeufe"] % 20 == 1:
                    log.info("Vorab-Decode: %d Laeufe, zuletzt %.2f s fuer %d Decodes, "
                             "%.2f s vor der Grenze fertig",
                             st["laeufe"], dauer, len(decodes),
                             st["fertig_vor_grenze_s"])
                if decodes and self._decodes_vor_wechsel(tick.posix):
                    # Audio von vor dem Betriebswechsel (_betrieb_gewechselt)
                    decodes = []
                if decodes:
                    # Was hier verarbeitet wird, darf der regulaere Durchgang
                    # nicht erneut verarbeiten: Er decodiert denselben Slot
                    # und liefert dieselben Nachrichten noch einmal. Die
                    # Versuchszaehler von RR73-Nachklang und Wiederaufnahme
                    # wuerden sonst zweimal je Slot verbraucht — beim zweiten
                    # Mal ohne Wirkung, weil _tx_burst_active die Aussendung
                    # verwirft.
                    #
                    # (Slot-Paritaeten und Frequenz-Reputation sind NICHT
                    # betroffen: Die Paritaets-Abstimmung laeuft allein im
                    # regulaeren Durchgang, die Reputation haengt an der
                    # Aussendung, nicht an den Decodes. Die Release-Notiz zu
                    # v0.107.0 nennt beide faelschlich mit.)
                    if (self._in_slot_tick or stop_nr != self._stop_nr
                            or (self._last_slot is not None and self._last_slot.index >= index)):
                        continue
                    hw = await self._tx_entscheidungszustand()
                    async with self._tx_entscheidung():
                        if (hw is None or self._in_slot_tick or not self._entscheidung_aktuell(stop_nr)
                                or (self._last_slot is not None and self._last_slot.index >= index)):
                            continue
                        await self._refresh_decode_context(decodes)
                        self._last_decodes = decodes
                        self._vorab_verarbeitet = (
                            index, {d.message for d in decodes if d.message}
                        )
                        self._hardware_state = hw
                        self._setze_fern_gate_arm(index)
                        self._setze_zellen_arm()
                        self._setze_schwach_arm()
                        self._setze_kontroll_arm()
                        self._setze_ew_arm()
                        # Die Paritaet des Slots, um dessen Decodes es geht. Bis
                        # 2026-11-14 setzte sie nur der regulaere Durchgang: Der
                        # Vorab-Durchgang rechnete mit der des vorigen Slots,
                        # und der Filter slot_paritaet warf genau die Rufer weg,
                        # die uns hoeren koennen. Die A/B-Messung vom 11./12.09.
                        # ("1,06 statt 1,28 Kandidaten") lief mit diesem Fehler.
                        self.state_machine.ctx.current_slot_parity = self._compute_slot_parity(tick)
                        self.state_machine.ctx.vorab_decode_aktiv = True
                        try:
                            self.state_machine.on_decodes(self._hardware_state, decodes)
                            self._protokolliere_kandidaten(datetime.now(UTC))
                        finally:
                            self.state_machine.ctx.vorab_decode_aktiv = False
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Vorab-Decode fehlgeschlagen: %s", exc)
                try:
                    await asyncio.sleep(1.0)
                except asyncio.CancelledError:
                    raise

    # Ein A/B-Block des Fernziel-Gates. Bewusst Minuten statt Slots, s.u.
    _FERN_ARM_BLOCK_S: typing.ClassVar[float] = 15 * 60.0

    def _setze_fern_gate_arm(self, index: int) -> None:
        """Den A/B-Arm des Fernziel-Gates festlegen.

        **In Zeitbloecken, nicht je Slot.** Die Wirkungskette des Gates ist
        laenger als ein Slot: Es greift in Slot N, der CQ-Fallback startet
        nach zwei Slots ohne Pick, die Antwort kommt noch spaeter. Wuerfelte
        der Arm je Slot, wuerde der eingehende Anruf dem Arm seines
        *Ankunfts*-Slots zugeschrieben statt dem, der den CQ-Ruf ueberhaupt
        veranlasst hat — und der Effekt verteilte sich bei 50/50 exakt
        gleichmaessig auf beide Arme, ob das Gate nun wirkt oder nicht. Der
        A/B waere wertlos.

        Fuenfzehn Minuten sind lang genug, dass Gate, CQ-Ruf und Antwort im
        selben Arm liegen, und kurz genug, dass sich die Ausbreitung
        zwischen den Armen nicht wesentlich unterscheidet.

        Innerhalb des Blocks liefern Vorab-Durchgang und regulaerer
        Durchgang denselben Arm — sie entscheiden im selben Slot und
        duerfen sich nicht widersprechen.
        """
        op = self.config.operating
        if not getattr(op, "hunt_sole_dx_gate", False):
            self.state_machine.ctx.hunt_sole_dx_arm = False
            return
        block = int(time.time() // self._FERN_ARM_BLOCK_S)
        if block != self._fern_arm_slot:
            self._fern_arm_slot = block
            self._fern_arm = (
                _arm_aus_block(block)
                if getattr(op, "hunt_sole_dx_ab", False) else True
            )
        self.state_machine.ctx.hunt_sole_dx_arm = self._fern_arm

    def _setze_zellen_arm(self) -> None:
        """A/B fuer die Stunden-Quelle des Pickers, im Takt des Fern-Gates.

        Arm A nimmt die alte Stundenliste aus der QSO-Tabelle, Arm B die
        Abschlussquote der Zelle (Kontinent, UTC-Stunde) aus der
        Anruf-Telemetrie. Die alte Liste ist zirkulaer: Sie zaehlt, wann
        wir QSOs *hatten*, also genau das, was der Tier vorhersagen soll.
        Ihr Nenner sind Erfolge, nicht Versuche. Am 12.09. blieb von ihrem
        Effekt nach Kontrolle der Zellen-Historie z=+2,43 uebrig, waehrend
        die Zelle selbst mit z=+5,25 der staerkste Praediktor war.

        Eigenes Salz, damit der Arm nicht mit dem des Fernziel-Gates
        zusammenfaellt — sonst liessen sich die beiden Effekte nicht
        trennen.
        """
        op = self.config.operating
        if not getattr(op, "hunt_zellen_prior", False):
            self.state_machine.ctx.zellen_arm = False
            return
        block = int(time.time() // self._FERN_ARM_BLOCK_S)
        if block != self._zellen_arm_slot:
            self._zellen_arm_slot = block
            self._zellen_arm = (
                _arm_aus_block(block, "zellen")
                if getattr(op, "hunt_zellen_prior_ab", True) else True
            )
        self.state_machine.ctx.zellen_arm = self._zellen_arm

    def _setze_schwach_arm(self) -> None:
        """A/B fuer den Filter, der schwache Ziele ohne Empfangsbeleg verwirft.

        Er wirft mehr Kandidaten weg als jede andere Stufe (1094 in drei
        Tagen) und ist damit der Hauptgrund, warum 78 % der Anrufe
        ueberhaupt keine Auswahl haben. Belegt ist bisher nur, dass
        schwache Ziele eine schlechtere Abschlussquote haben — das ist
        nicht dasselbe wie "sie anzurufen lohnt nicht".

        Zielgroesse ist deshalb ausdruecklich NICHT die Quote: Die steigt
        zwangslaeufig, wenn man weniger anruft, und genau das tut dieser
        Filter. Zu vergleichen ist die Zahl der QSOs je Arm. Weil beide
        Arme gleich viele Zeitbloecke bekommen, ist sie unmittelbar die
        Ausbeute pro Zeit.
        """
        op = self.config.operating
        if not getattr(op, "hunt_weak_requires_psk_ab", False):
            self.state_machine.ctx.schwach_arm = True
            return
        block = int(time.time() // self._FERN_ARM_BLOCK_S)
        if block != self._schwach_arm_slot:
            self._schwach_arm_slot = block
            self._schwach_arm = _arm_aus_block(block, "schwach")
        self.state_machine.ctx.schwach_arm = self._schwach_arm

    def _setze_kontroll_arm(self) -> None:
        """Permanenter Kontrollarm: ~10 % der Zeitbloecke ohne Lohnt-sich-Gates.

        Anders als die A/B-Tests hat er kein Ende. Er ist der Massstab,
        an dem sich jede Filterregel fortlaufend messen muss: QSOs je
        Stunde im Regelarm gegen QSOs je Stunde in der Kontrolle. Ohne
        ihn gilt fuer jede Regel, was fuer das Schwach-Gate galt — sie
        wirkt, und genau deshalb gibt es keine Daten mehr, die sie
        widerlegen koennten.

        Der Anteil ist klein, weil die Gates nach heutigem Wissen mehr
        nuetzen als schaden; die Kontrolle kostet also Ausbeute. Zehn
        Prozent liefern bei rund 45 QSOs am Tag etwa 30 Kontroll-QSOs im
        Monat — genug fuer eine grobe Aussage, zu wenig fuer eine feine.
        """
        anteil = float(getattr(self.config.operating, "hunt_kontrollarm_anteil", 0.0) or 0.0)
        block = int(time.time() // self._FERN_ARM_BLOCK_S)
        if block != self._kontroll_arm_slot:
            self._kontroll_arm_slot = block
            self._kontroll_arm = _kontroll_block(block, anteil)
        self.state_machine.ctx.kontroll_arm = self._kontroll_arm

    def _setze_ew_arm(self) -> None:
        """A/B: Erwartungswert-Modell gegen die Filterkette.

        Laeuft nur in Nicht-Kontroll-Bloecken (die Kontrolle hat Vorrang,
        damit sie fuer beide ein Massstab bleibt), dort in der Haelfte der
        Bloecke, eigenes Salz. Zielgroesse: QSOs je Stunde je Arm — die
        Zeit je Arm bucht das Zeitprotokoll (ARM_EW).
        """
        if not getattr(self.config.operating, "hunt_erwartungswert_ab", False) \
                or self.state_machine.ctx.kontroll_arm:
            self.state_machine.ctx.ew_arm = False
            return
        block = int(time.time() // self._FERN_ARM_BLOCK_S)
        if block != self._ew_arm_slot:
            self._ew_arm_slot = block
            self._ew_arm = _arm_aus_block(block, "erwartungswert")
        self.state_machine.ctx.ew_arm = self._ew_arm

    def _vorab_neue_decodes(self, tick: SlotTick, decodes: list) -> list:
        """Die Decodes dieses Slots, die der Vorab-Durchgang noch nicht hatte.

        Der Vorab-Durchgang decodiert denselben Slot und hat seine Funde
        bereits vollstaendig verarbeitet — inklusive Aussendung. Reicht der
        regulaere Durchgang sie erneut in die State-Machine, zaehlen
        Slot-Paritaeten und Reputation doppelt, und die Versuchszaehler von
        RR73-Nachklang und Wiederaufnahme werden zweimal je Slot verbraucht;
        beim zweiten Mal ohne Wirkung, weil ``_tx_burst_active`` die
        Aussendung ohnehin verwirft.

        Ein leeres Ergebnis ist kein Sonderfall: ``on_decodes`` laeuft auch
        in stillen Slots und treibt dort Zeitueberschreitungen weiter.
        """
        merker = self._vorab_verarbeitet
        if merker is None or merker[0] != tick.index:
            return decodes
        gesehen = merker[1]
        self._vorab_verarbeitet = None
        return [d for d in decodes if d.message not in gesehen]

    async def _slot_loop(self) -> None:
        try:
            async for tick in self.slot_clock:
                try:
                    await self.process_slot(tick)
                except Exception:
                    log.exception("slot %s failed", tick.index)
                    self._stop_nr += 1
                    self._tx_aufgeschoben_nr += 1
                    self.state_machine.discard_pending_tx()
                    if self._tx_burst_active:
                        await self._do_stop_tx({})
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("slot loop crashed")
            raise

    async def process_slot(self, tick: SlotTick) -> None:
        """Public for tests — production drives this via :meth:`_slot_loop`."""
        return await self._on_slot(tick)

    async def _on_slot(self, tick: SlotTick) -> None:
        self._last_slot = tick
        self._in_slot_tick = True
        try:
            await self._on_slot_inner(tick)
        finally:
            self._in_slot_tick = False

    async def _on_slot_inner(self, tick: SlotTick) -> None:
        _t = time.time()
        _phasen = {"eintritt": round(self._slot_phase_s(), 3)}
        # 1. refresh hardware state for guards
        await self._refresh_hardware_state(tick)
        _phasen["hardware"] = round(time.time() - _t, 3); _t = time.time()
        # 2026-09-08 jt9-Kontext fuer diesen Slot: Tiefe 3, wenn wir im naechsten
        # Slot senden (QSO oder CQ); eigener Call/Grid + Partner fuer AP.
        try:
            sm = self.state_machine
            in_tx_cycle = sm.state.name in ("QSO_RESPOND", "QSO_REPORT", "CQ_CALLING")
            setattr(self.decode_source, "jt9_depth_boost",
                    bool(in_tx_cycle and getattr(self.config.operating, "decoder_jt9_boost_in_qso", True)))
            setattr(self.decode_source, "jt9_my_call", sm.ctx.tx_callsign or sm.ctx.callsign)
            setattr(self.decode_source, "jt9_my_grid", sm.ctx.my_grid)
            setattr(self.decode_source, "jt9_his_call", getattr(sm.qso, "their_call", None) if sm.qso else None)
            setattr(self.decode_source, "jt9_his_grid", getattr(sm.qso, "their_grid", None) if sm.qso else None)
        except Exception:
            pass

        # 2. ask decoder for this slot's decodes
        stop_nr = self._stop_nr
        try:
            decodes = await self.decode_source(tick)
        except Exception as exc:
            log.warning("decode_source failed for slot %s: %s", tick.index, exc)
            decodes = []
        _phasen["decode"] = round(time.time() - _t, 3); _t = time.time()
        self._last_decodes = decodes
        # Kontext fuer den Picker aus genau diesen Decodes bauen —
        # nicht aus denen des vorigen Slots (siehe Methoden-Docstring).
        await self._refresh_decode_context(decodes)
        _phasen["kontext"] = round(time.time() - _t, 3); _t = time.time()
        self._slot_history.append(list(decodes))
        del self._slot_history[:-4]
        # v0.15.0 Slot-Parity-Tracking: aktuelle Parity dieses Slots
        # in ctx setzen, dann pro Decode mit call_from die Vote-Tally
        # erhoehen. Bei klarer Praeferenz (>=3 Votes, eine Seite >=70%)
        # in _op_slot_parity einsetzen.
        slot_parity = self._compute_slot_parity(tick)
        self.state_machine.ctx.current_slot_parity = slot_parity
        if decodes:
            for d in decodes:
                if not d.call_from or d.call_from == self.config.operator.callsign:
                    continue
                # Nur "TX-Decodes" zaehlen — also nur wenn der Op tatsaechlich
                # in diesem Slot gesendet hat. Standard FT8 = jeder Decode = TX
                # in diesem Slot (RX-Slots haben keine Decodes vom selben Op).
                norm = d.call_from.upper()
                votes = self._op_slot_parity_votes.setdefault(
                    norm, {"even": 0, "odd": 0}
                )
                votes[slot_parity] = votes.get(slot_parity, 0) + 1
                total = votes["even"] + votes["odd"]
                if total >= 3:
                    if votes["even"] / total >= 0.7:
                        self._op_slot_parity[norm] = "even"
                    elif votes["odd"] / total >= 0.7:
                        self._op_slot_parity[norm] = "odd"
            # Persistenter Timestamp gegen Watchdog-Phase-Lock-Bug.
            self._last_decode_recv_at = time.time()
            # v0.14.0 Watchlist-Check: feuere ntfy-Push wenn ein
            # beobachteter Call drin ist. Throttle 1h pro Call —
            # _fire_watchlist_alert ignoriert Wiederholungen.
            if self._watchlist_calls:
                seen_in_slot: set[str] = set()
                for d in decodes:
                    for c in (d.call_from, d.call_to):
                        if not c:
                            continue
                        norm = c.upper()
                        if norm in seen_in_slot:
                            continue
                        if norm in self._watchlist_calls:
                            seen_in_slot.add(norm)
                            asyncio.create_task(
                                self._fire_watchlist_alert(norm, d)
                            )
            # v0.8.0 Build A: Hint-Decoder Live-Queue. Pushe alle frisch
            # decodierten Calls (auch unworked) in den C-Shim-Hash-Table
            # damit der Hint-Pass im naechsten Slot diese als "recently
            # active" boostet. JTDX-Recent-Decode-Bias.
            try:
                from ..decode.ft8_native import lib as _ft8_lib
                for d in decodes:
                    for c in (d.call_from, d.call_to):
                        if c and len(c) >= 3 and len(c) <= 13 and not c.startswith("<"):
                            _ft8_lib.ft8_shim_hash_table_save(
                                c.upper().encode("ascii"), 0,
                            )
            except Exception:
                pass
            # Sebastian v0.5.2: Funkstille-Single-Shot zuruecksetzen,
            # sobald wieder echte Decodes reinkommen. Damit ist beim
            # naechsten Stille-Event wieder genau EIN Push erlaubt.
            self._funkstille_push_active = False
            # v0.6.0 Phase A2: DT-Drift-Sample-Collector. Rolling-Fenster
            # ueber die letzten ~200 dt-Werte. Wenn 90%+ der Decodes
            # systematisch um >0.5s offset sind, ist unsere Clock schuld.
            for d in decodes:
                if d.dt_s is not None:
                    self._recent_dts.append(d.dt_s)
            if len(self._recent_dts) > 200:
                del self._recent_dts[: len(self._recent_dts) - 200]

        # 3. SSE + DB + PSK-Reporter (gemeinsamer Pfad mit der zweiten
        #    Decoder-Stufe, siehe _publish_decodes)
        _phasen["zwischen"] = round(time.time() - _t, 3); _t = time.time()
        await self._publish_decodes(decodes)
        _phasen["veroeffentlichen"] = round(time.time() - _t, 3); _t = time.time()

        async with self._tx_entscheidung(slot_getrieben=True):
            if not self._entscheidung_aktuell(stop_nr):
                self._push_status()
                return
            self._hardware_state = self._hardware_snapshot(
                self._last_rig, self._hardware_state.cpu_temp_c)

            # 4. drive the state machine — ohne die, die der Vorab-Durchgang
            #    fuer diesen Slot bereits verarbeitet hat.
            self._setze_fern_gate_arm(tick.index)
            self._setze_zellen_arm()
            self._setze_schwach_arm()
            self._setze_kontroll_arm()
            self._setze_ew_arm()
            self._persist_filter_drops()
            self._zeitprotokoll_tick()
            self.state_machine.on_decodes(
                self._hardware_state, self._vorab_neue_decodes(tick, decodes),
            )
            self._protokolliere_kandidaten(datetime.now(UTC))
            # Der Picker soll den ganzen Slot sehen, nicht nur den Rest.
            self.state_machine.last_decodes = list(decodes)
            _phasen["zustandsmaschine"] = round(time.time() - _t, 3)
            _phasen["summe_bis_tx"] = round(self._slot_phase_s(), 3)
            self._slot_phasen_s = _phasen
            self.state_machine.on_slot_tick(self._hardware_state, tick)

        try:
            await self._maybe_run_autopilot()
        except Exception as exc:
            _log_loop_exc("autopilot", exc)

        # 6. notify status subscribers
        self._push_status()

    async def _publish_decodes(self, decodes: list[DecodedMsg]) -> None:
        """SSE-Fanout, DB (decode + heard) und PSK-Reporter fuer eine
        Decode-Charge — der Slot-Pfad und die zweite Decoder-Stufe teilen
        sich das. Vorher lief der PSK-Upload hier ZWEIMAL pro Decode
        (Block "Build H" und Block "3b", beide riefen upload_decode); der
        Client dedupliziert vor dem Flush, darum fiel es nie auf.

        Die eigene Aussendung faellt hier heraus. Zwischen 12. und 18.10.2026
        decodierte die Station siebenmal sich selbst — jedesmal genau 2000 Hz
        ueber der eigenen Sendefrequenz, mit -19 bis -24 dB — und meldete
        das an PSK Reporter: DK9XR hoert DK9XR auf einer falschen Frequenz.
        """
        eigen = {c.upper() for c in (
            self.config.operator.callsign,
            getattr(self.state_machine.ctx, "tx_callsign", None),
        ) if c}
        selbst = [d for d in decodes if (d.call_from or "").upper() in eigen]
        if selbst:
            log.info("eigene Aussendung decodiert und verworfen: %s @ %s Hz",
                     selbst[0].message, selbst[0].freq_offset_hz)
            decodes = [d for d in decodes if d not in selbst]
        for d in decodes:
            self._push_decode(d)
        if not decodes:
            return
        mode_str = self.config.operating.mode or "FT8"
        # PSK-Reporter: nur Calls, die wir GEHOERT haben, mit On-Air-Frequenz
        # aus Rig-Dial + Audio-Offset. Ohne Dial keine Meldung.
        psk = getattr(self.integrations, "psk_reporter", None)
        if psk is not None:
            try:
                rig_freq = self._last_rig.freq_hz if self._last_rig else None
                for d in decodes:
                    if not d.call_from or d.call_from.startswith("<"):
                        continue
                    band_hz = rig_freq if rig_freq else 0
                    if d.freq_offset_hz is not None and band_hz:
                        band_hz += int(d.freq_offset_hz)
                    if band_hz <= 0:
                        continue
                    await psk.upload_decode(
                        sender_call=d.call_from,
                        sender_grid=d.grid,
                        rx_callsign=self.config.operator.callsign,
                        snr_db=d.snr_db if d.snr_db is not None else -10,
                        band_hz=band_hz,
                        mode=mode_str,
                        decoded_at=d.ts,
                    )
            except Exception as exc:
                log.debug("psk_reporter upload skipped: %s", exc)
        if self.db_enabled:
            try:
                async with session_scope() as s:
                    for d in decodes:
                        await repository.insert_decode(
                            s,
                            ts=d.ts,
                            call_from=d.call_from,
                            call_to=d.call_to,
                            grid=d.grid,
                            message=d.message,
                            snr_db=d.snr_db,
                            dt_s=d.dt_s,
                            freq_offset_hz=d.freq_offset_hz,
                            band=d.band,
                            mode=mode_str,
                            stufe=getattr(d, "stufe", None),
                            eingang_s=getattr(d, "eingang_s", None),
                        )
                        # Heard-Tabelle fuer die Live-Karte — nur Decodes,
                        # die den Grid des Senders verraten.
                        if d.call_from and d.grid:
                            await repository.upsert_heard(
                                s,
                                call=d.call_from,
                                grid=d.grid,
                                snr_db=d.snr_db,
                                now=d.ts,
                                user_callsign=self.config.operator.callsign,
                            )
            except Exception as exc:
                log.warning("decode db-write failed: %s", exc)

    async def _ingest_late_decodes(self, decodes: list[DecodedMsg], tick: SlotTick) -> None:
        """Funde der zweiten Decoder-Stufe, nach der TX-Entscheidung des Slots.

        Sie bekommen denselben Weg wie die schnellen Decodes — UI, DB, PSK,
        Hint-Hashtabelle, Watchlist — und gehen an die State-Machine. Loest
        das dort einen TX aus (spaeter Pick, spaet erkannter Report), greift
        die B4-Regel in _do_tx_message: mitten im Slot wird nicht gesendet,
        die State-Machine schickt an der naechsten passenden Grenze. Was
        Stufe 2 findet, wirkt also einen Slot spaeter — statt gar nicht.
        """
        if not decodes:
            return
        stop_nr = self._stop_nr
        self._last_decodes = list(self._last_decodes) + list(decodes)
        if self._slot_history:
            self._slot_history[-1].extend(decodes)
        self._last_decode_recv_at = time.time()
        try:
            from ..decode.ft8_native import lib as _ft8_lib
            for d in decodes:
                for c in (d.call_from, d.call_to):
                    if c and 3 <= len(c) <= 13 and not c.startswith("<"):
                        _ft8_lib.ft8_shim_hash_table_save(c.upper().encode("ascii"), 0)
        except Exception:
            pass
        if self._watchlist_calls:
            seen_in_slot: set[str] = set()
            for d in decodes:
                for c in (d.call_from, d.call_to):
                    if not c:
                        continue
                    norm = c.upper()
                    if norm in seen_in_slot or norm not in self._watchlist_calls:
                        continue
                    seen_in_slot.add(norm)
                    asyncio.create_task(self._fire_watchlist_alert(norm, d))
        await self._publish_decodes(decodes)
        # Welche Stufe die Decodes gefunden hat, protokolliert die Pipeline —
        # hier kommen Stufe 2 und jt9 durch dieselbe Tuer.
        log.debug("spaeter Pass eingespeist: %d Decodes fuer Slot %d", len(decodes), tick.index)
        # Der State-Machine sagen, ob diese Charge zu spaet zum Senden kommt.
        # Nach der Uhr, nicht nach dem Weg: Stufe 2 laeuft durch dieselbe Tuer
        # und ist rund eine Sekunde nach Slotbeginn da — puenktlich genug.
        # v0.189.0 hielt sie pauschal fuer spaet und schob jede von ihr
        # ausgeloeste Wiederholung um 30 s auf.
        hw = await self._tx_entscheidungszustand()
        async with self._tx_entscheidung(spaete_grenze=tick.posix):
            if hw is None or not self._entscheidung_aktuell(stop_nr) or self._decodes_vor_wechsel(tick.posix):
                # Funde von der alten Frequenz oder im alten Takt: anzeigen und
                # speichern ja, anrufen nein (_betrieb_gewechselt).
                log.info("spaete Decodes aus Slot %d verworfen: vor dem Betriebswechsel",
                         tick.index)
                self._push_status()
                return
            self._hardware_state = hw
            self.state_machine.ctx.spaete_charge = (
                self._slot_phase_s() > self.config.operating.tx_latency_max_s)
            try:
                self.state_machine.on_decodes(self._hardware_state, decodes)
            finally:
                self.state_machine.ctx.spaete_charge = False
            self._protokolliere_kandidaten(datetime.now(UTC))
            # on_decodes ersetzt last_decodes durch die Charge — fuer den
            # CQ-Frequenz-Picker soll der ganze Slot sichtbar bleiben.
            self.state_machine.last_decodes = list(self._last_decodes)
        self._push_status()

    def _autopilot_allowed_modes(self) -> list[str]:
        modes: list[str] = []
        for mode in self.config.operating.autopilot_allowed_modes or []:
            if mode in ("FT8", "FT4") and mode not in modes:
                modes.append(mode)
        return modes

    def _autopilot_band_tx_allowed(self, band_name: str) -> bool:
        try:
            max_w = self.config.effective_max_power_w(band_name)
        except Exception:
            return False
        if max_w is None or max_w <= 0:
            return False
        if not self._active_antenna:
            return True
        antenna = next(
            (a for a in self.config.antennas if a.name == self._active_antenna),
            None,
        )
        if antenna is None:
            return True
        if band_name not in antenna.bands:
            return False
        # 2026-09-07: ohne "Bandwechsel ohne Abstimmung" bleibt der Autopilot
        # auf dem Band, auf dem das Rig steht (Dipol mit Tuner-Zwang).
        if not getattr(antenna, "auto_band_switch", False):
            cur = self._band_for_rig_freq(self._last_rig.freq_hz) if (self._last_rig and self._last_rig.freq_hz) else None
            return cur is not None and cur.name == band_name
        return True

    def _autopilot_allowed_bands(self) -> list[str]:
        configured = {b.name for b in self.config.bands}
        bands: list[str] = []
        for raw in self.config.operating.autopilot_allowed_bands or []:
            name = (raw or "").strip()
            if not name or name not in configured or name in bands:
                continue
            if self._autopilot_band_tx_allowed(name):
                bands.append(name)
        return bands

    _PSK_AKTIVITAET_TAKT_S: typing.ClassVar[float] = 300.0
    # Aelter als drei Abrufe: lieber gar nicht schaetzen als mit altem Stand
    _PSK_AKTIVITAET_MAX_ALTER_S: typing.ClassVar[float] = 900.0
    # Unter so vielen Meldungen auf dem eigenen Band ist das Verhaeltnis Zufall
    _PSK_AKTIVITAET_MIN_SPOTS: typing.ClassVar[int] = 5

    # ------------------------------------------------------------ Rotor
    @staticmethod
    def _rotor_kontrolle_haelt(jetzt_wall: float) -> bool:
        """Kontrollstunde? Dann wird entschieden und protokolliert, nicht gedreht.

        Stundenweise statt je Entscheidung: Verglichen werden QSOs je
        Stunde, und eine Stunde soll ganz zu einem Arm gehoeren. Aus der
        UTC-Stunde gehasht, damit es sich hinterher nachrechnen laesst.
        """
        stunde = int(jetzt_wall // 3600)
        return hashlib.sha256(f"rotor_kontrolle|{stunde}".encode()).digest()[0] < 128

    def _rotor_voraussetzung(self) -> str | None:
        """None, wenn ueberhaupt nachgefuehrt wird; sonst der Grund dagegen."""
        cfg = self.config.rotor
        sm = self.state_machine
        if cfg.antenne and self._active_antenna != cfg.antenne:
            return "andere_antenne"
        if not sm.ctx.auto_answer or sm.ctx.auto_cq:
            return "nicht_im_hunting"
        if sm.ctx.drain_for_update:
            return "update"
        return None

    def _rotor_beschaeftigt(self) -> str | None:
        """None, wenn die Station gerade frei ist (kein QSO, keine Aussendung)."""
        from ..statemachine.states import State
        if self.state_machine.state is not State.IDLE:
            return "qso_laeuft"
        if self._tx_burst_active or self._ptt_was_on:
            return "sendet"
        return None

    async def _rotor_merken(self, band: str | None, ist: float | None, ent, gesamt: int,
                            weg: float, ausgefuehrt: bool, grund: str) -> None:
        if not self.db_enabled:
            return
        from ..db.models import RotorLog
        try:
            async with session_scope() as s:
                s.add(RotorLog(
                    ts=datetime.now(UTC), band=band, ist_grad=ist,
                    ziel_grad=float(ent.ziel_grad), punkte_ist=ent.punkte_ist,
                    punkte_ziel=ent.punkte_ziel, sender_gesamt=gesamt,
                    drehweg_grad=round(weg, 1), ausgefuehrt=ausgefuehrt, grund=grund,
                ))
        except Exception as exc:
            log.warning("rotor_log: %s", exc)

    async def _rotor_ruhen(self, push_key: str, ist: float, soll: float, **extra) -> None:
        cfg = self.config.rotor
        self._rotor_ruht_bis = time.monotonic() + cfg.hand_pause_min * 60
        self._rotor_soll = None
        self.state_machine.ctx.rotor_dreht = False
        self._rotor_status["ruht_bis_min"] = cfg.hand_pause_min
        log.warning("Rotor: %s — Nachfuehrung ruht %d min (ist %.0f, soll %.0f)",
                    push_key, cfg.hand_pause_min, ist, soll)
        ntfy = self.integrations.ntfy
        if ntfy is not None and ntfy.enabled:
            try:
                await ntfy.notify(
                    _t(push_key, ist=f"{ist:.0f}", soll=f"{soll:.0f}",
                       min=cfg.hand_pause_min, **extra),
                    title=_t("push.rotor_title"), priority="default", tags=["compass"],
                )
            except Exception as exc:
                log.debug("rotor push: %s", exc)

    async def _rotor_schritt(self, client, psk) -> float:
        """Ein Durchgang der Nachfuehrung; liefert die Wartezeit bis zum naechsten.

        Reihenfolge: Position lesen → eine laufende Drehung begleiten (bei
        PTT anhalten, Ankunft oder Haenger erkennen) → Handbetrieb erkennen
        → wenn faellig, neu entscheiden.
        """
        from ..analyse import richtung as ri

        cfg = self.config.rotor
        sm = self.state_machine
        jetzt = time.monotonic()
        try:
            ist = await client.position()
        except Exception as exc:
            if sm.ctx.rotor_dreht:
                log.warning("Rotor: Position nicht lesbar waehrend der Drehung: %s", exc)
            self._rotor_status.update({"ist_grad": None, "fehler": str(exc)[:120]})
            if sm.ctx.rotor_dreht and self._rotor_wartend is None:
                try:
                    await client.stopp()
                except Exception:
                    return 2.0  # Eine unbestaetigte Drehung blockiert neue QSOs.
                self._rotor_soll = None
                self._rotor_angehalten = False
            sm.ctx.rotor_dreht = False
            if self._rotor_wartend is not None:
                weg = self._rotor_wartend[-1]
                self._rotor_weg_tag = (self._rotor_weg_tag[0], max(0.0, self._rotor_weg_tag[1] - weg))
                self._rotor_wartend = None
            return 30.0
        self._rotor_status.update({"ist_grad": round(ist, 1), "fehler": None})

        # --- beschlossene Drehung wartet auf das Ende des QSOs. Solange
        # steht ctx.rotor_dreht schon: kein neuer Anruf, kein CQ — das
        # laufende QSO laeuft zu Ende, dann ist die Station frei. Ohne das
        # traf die Pruefung auf einem vollen Band kaum je einen freien
        # Moment (Trockenlauf 15.11.: die erste Entscheidung kam nicht).
        if self._rotor_wartend is not None:
            ziel, seit, band, ist0, ent, gesamt, weg = self._rotor_wartend
            if self._rotor_voraussetzung() is not None or jetzt - seit > self._ROTOR_WARTEN_MAX_S:
                self._rotor_wartend = None
                sm.ctx.rotor_dreht = False
                self._rotor_weg_tag = (self._rotor_weg_tag[0], max(0.0, self._rotor_weg_tag[1] - weg))
                await self._rotor_merken(band, ist0, ent, gesamt, weg, False, "nicht_frei_geworden")
                return 30.0
            if self._rotor_beschaeftigt() is not None:
                return 2.0
            self._rotor_wartend = None
            try:
                await client.drehe_auf(ziel)
            except Exception as exc:
                sm.ctx.rotor_dreht = False
                log.warning("Rotor: Drehbefehl fehlgeschlagen: %s", exc)
                return 30.0
            self._rotor_soll = float(ziel)
            self._rotor_befehl_at = jetzt
            self._rotor_gedreht_at = jetzt
            await self._rotor_merken(band, ist0, ent, gesamt, weg, True, "besser")
            log.info("Rotor: %.0f → %d Grad (%d gegen %d Sender im Oeffnungswinkel, "
                     "%d gemeldet, Drehweg %.0f Grad, %.0f s auf das QSO-Ende gewartet)",
                     ist, ziel, ent.punkte_ziel, ent.punkte_ist, gesamt, weg, jetzt - seit)
            return 2.0

        # --- laufende Drehung begleiten
        if sm.ctx.rotor_dreht and self._rotor_soll is not None:
            soll = self._rotor_soll
            sendet = self._tx_burst_active or self._ptt_was_on
            if sendet and not self._rotor_angehalten:
                # Nie waehrend einer Aussendung drehen (etwa ein 73 auf ein
                # spaetes RR73, das auch in der Pause noch rausgeht).
                try:
                    await client.stopp()
                except Exception as exc:
                    log.warning("Rotor: Stopp bei PTT fehlgeschlagen: %s", exc)
                    return 1.0
                self._rotor_angehalten = True
                return 1.0
            if self._rotor_angehalten:
                if sendet:
                    return 1.0
                await client.drehe_auf(soll)
                self._rotor_angehalten = False
                self._rotor_befehl_at = jetzt
                return 2.0
            if ri.winkelabstand(ist, soll) <= cfg.toleranz_grad:
                sm.ctx.rotor_dreht = False
                log.info("Rotor: auf %.0f Grad angekommen (%.0f s)", ist, jetzt - self._rotor_befehl_at)
                return 30.0
            if jetzt - self._rotor_befehl_at > cfg.fahrzeit_max_s:
                try:
                    await client.stopp()
                except Exception:
                    pass
                await self._rotor_ruhen("push.rotor_haengt", ist, soll, s=cfg.fahrzeit_max_s)
                return 30.0
            return 2.0

        # --- Handbetrieb: Abweichung ohne eigenen Befehl
        if self._rotor_soll is None:
            self._rotor_soll = ist          # Start oder nach einer Pause: uebernehmen
        elif ri.winkelabstand(ist, self._rotor_soll) > cfg.toleranz_grad:
            await self._rotor_ruhen("push.rotor_hand", ist, self._rotor_soll)
            return 30.0
        if jetzt < self._rotor_ruht_bis:
            return 30.0
        self._rotor_status.pop("ruht_bis_min", None)

        # --- neu entscheiden
        if (jetzt - self._rotor_entschieden_at < cfg.takt_min * 60
                or jetzt - self._rotor_gedreht_at < cfg.halten_min * 60):
            return 30.0
        hindernis = self._rotor_voraussetzung()
        band = self._current_band()
        loc = self.config.operator.default_locator or ""
        if hindernis or not band or len(loc) < 4:
            self._rotor_status["grund"] = hindernis or "band_oder_locator_fehlt"
            return 30.0
        self._rotor_entschieden_at = jetzt
        sender = await psk.sender_im_feld(loc, band)
        if not sender:
            self._rotor_status["grund"] = "keine_psk_daten"
            return 30.0
        faecher = ri.zaehle_sender(sender, loc, min_km=cfg.min_km)
        ent = ri.entscheide(
            ist, faecher, oeffnung_grad=cfg.oeffnung_grad,
            min_schritt_grad=cfg.min_schritt_grad, min_sender=cfg.min_sender,
            min_vorteil=cfg.min_vorteil, bereich=cfg.bereich,
        )
        gesamt = sum(faecher.values())
        weg = ri.drehweg(ist, ent.ziel_grad, cfg.endanschlag_grad)
        self._rotor_status.update({
            "ziel_grad": ent.ziel_grad, "punkte_ist": ent.punkte_ist,
            "punkte_ziel": ent.punkte_ziel, "sender": gesamt, "grund": ent.grund,
        })
        if not ent.drehen:
            await self._rotor_merken(band, ist, ent, gesamt, 0.0, False, ent.grund)
            return 30.0
        heute = datetime.now(UTC).strftime("%Y-%m-%d")
        if self._rotor_weg_tag[0] != heute:
            self._rotor_weg_tag = (heute, 0.0)
        if self._rotor_weg_tag[1] + weg > cfg.max_drehweg_tag_grad:
            self._rotor_status["grund"] = "tageslimit"
            await self._rotor_merken(band, ist, ent, gesamt, weg, False, "tageslimit")
            return 30.0
        self._rotor_weg_tag = (heute, self._rotor_weg_tag[1] + weg)
        self._rotor_status["drehweg_heute_grad"] = round(self._rotor_weg_tag[1])
        self._rotor_gedreht_at = jetzt     # beide Arme halten danach gleich lange
        if cfg.trockenlauf:
            # Ohne Rotor: nicht pausieren, keine Kontrollstunden — gefragt
            # ist nur, wie oft und wie weit gedreht wuerde.
            await client.drehe_auf(ent.ziel_grad)
            self._rotor_soll = float(ent.ziel_grad)
            self._rotor_status["grund"] = "trockenlauf"
            await self._rotor_merken(band, ist, ent, gesamt, weg, False, "trockenlauf")
            log.info("Rotor (Trockenlauf): %.0f → %d Grad (%d gegen %d Sender, Drehweg %.0f Grad)",
                     ist, ent.ziel_grad, ent.punkte_ziel, ent.punkte_ist, weg)
            return 30.0
        kontrolle = self._rotor_kontrolle_haelt(time.time())
        if kontrolle:
            self._rotor_status["grund"] = "kontrolle"
            await self._rotor_merken(band, ist, ent, gesamt, weg, False, "kontrolle")
            log.info("Rotor: %.0f → %d Grad waere besser (%d gegen %d Sender), "
                     "Kontrollstunde — bleibt stehen", ist, ent.ziel_grad,
                     ent.punkte_ziel, ent.punkte_ist)
            return 30.0
        # Beschliessen: ab jetzt nichts Neues anfangen; gedreht wird, sobald
        # die Station frei ist (oben, im naechsten Durchgang).
        sm.ctx.rotor_dreht = True
        self._rotor_wartend = (ent.ziel_grad, jetzt, band, ist, ent, gesamt, weg)
        return 0.5

    async def _rotor_letztes_trockenziel(self) -> float | None:
        """Wo die gedachte Antenne des Trockenlaufs zuletzt stand.

        Ohne das stand sie nach jedem Neustart wieder auf 0 Grad, und die
        erste Entscheidung danach zaehlte als Drehung (15.11.2026, 12:10).
        """
        if not self.db_enabled:
            return None
        from sqlalchemy import select

        from ..db.models import RotorLog
        try:
            async with session_scope() as s:
                r = await s.execute(
                    select(RotorLog.ziel_grad).where(RotorLog.grund == "trockenlauf")
                    .order_by(RotorLog.id.desc()).limit(1))
                return r.scalar_one_or_none()
        except Exception as exc:
            log.debug("rotor_log lesen: %s", exc)
            return None

    async def _rotor_loop(self) -> None:
        """Rotor-Nachfuehrung; wartet, solange ``rotor.enabled`` aus ist."""
        from ..integrations.psk_richtung import PskRichtung
        from ..rig.rotctld_client import RotctldClient

        psk = PskRichtung()
        client: RotctldClient | _TrockenRotor | None = None
        await asyncio.sleep(30)  # Boot-grace
        while True:
            warte = 30.0
            try:
                cfg = self.config.rotor
                if not cfg.enabled:
                    self.state_machine.ctx.rotor_dreht = False
                    self._rotor_wartend = None
                    if client is not None:
                        await client.close()
                        client = None
                else:
                    if cfg.trockenlauf:
                        if not isinstance(client, _TrockenRotor):
                            client = _TrockenRotor()
                            letzte = await self._rotor_letztes_trockenziel()
                            if letzte is not None:
                                client.az = letzte
                    elif (not isinstance(client, RotctldClient)
                          or (client.host, client.port) != (cfg.host, cfg.port)):
                        client = RotctldClient(cfg.host, cfg.port)
                    warte = await self._rotor_schritt(client, psk)
            except asyncio.CancelledError:
                self.state_machine.ctx.rotor_dreht = False
                self._rotor_wartend = None
                raise
            except Exception as exc:
                self.state_machine.ctx.rotor_dreht = False
                self._rotor_wartend = None
                log.warning("rotor-nachfuehrung: %s", exc)
            await asyncio.sleep(warte)

    async def _psk_bandaktivitaet_loop(self) -> None:
        """Holt alle 5 Minuten die PSK-Aktivitaet je Band im eigenen Feld.

        Nur mit Autopilot und ``autopilot_psk_aktivitaet``; sonst wartet die
        Schleife. Fail-soft: Ohne Antwort bleibt der alte Stand, und der
        veraltet nach ``_PSK_AKTIVITAET_MAX_ALTER_S`` von selbst.
        """
        from ..integrations.psk_bandaktivitaet import PskBandaktivitaet

        client = PskBandaktivitaet()
        await asyncio.sleep(20)  # Boot-grace
        while True:
            try:
                op = self.config.operating
                loc = self.config.operator.default_locator or ""
                if op.autopilot_enabled and op.autopilot_psk_aktivitaet and loc:
                    spots = await client.spots_je_band(loc)
                    if spots:
                        self._psk_bandaktivitaet = spots
                        self._psk_bandaktivitaet_at = time.monotonic()
                    if "FT4" in self._autopilot_allowed_modes():
                        zeilen = await client.zeilen_im_grossfeld(loc)
                        if zeilen:
                            self._psk_grossfeld_zeilen = zeilen
                            self._psk_grossfeld_at = time.monotonic()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("psk-bandaktivitaet: %s", exc)
            await asyncio.sleep(self._PSK_AKTIVITAET_TAKT_S)

    def _autopilot_psk_schaetzung(
        self,
        stats: dict[tuple[str, str], AutopilotStats],
        active_band: str | None,
    ) -> tuple[dict[tuple[str, str], AutopilotStats], bool]:
        """Decodes fuer die Baender schaetzen, auf denen das Rig nicht steht.

        Die eigenen Decodes zaehlen nur auf dem aktiven Band. Fuer die anderen
        rechnet die PSK-Aktivitaet im eigenen Feld sie hoch: eigene Decodes
        mal (Meldungen dort / Meldungen hier). Anrufversuche und Vollendungen
        bleiben, was sie sind — die gibt es nur fuer das aktive Band, und
        damit behaelt ein Band, auf dem es laeuft, seinen Vorsprung.

        Liefert unveraendert zurueck, wenn der Schalter aus ist, die Daten zu
        alt sind oder auf dem aktiven Band zu wenig gemeldet wurde.
        """
        op = self.config.operating
        psk = self._psk_bandaktivitaet
        if (
            not op.autopilot_psk_aktivitaet
            or active_band is None
            or not psk
            or time.monotonic() - self._psk_bandaktivitaet_at > self._PSK_AKTIVITAET_MAX_ALTER_S
        ):
            return stats, False
        hier = psk.get(active_band, 0)
        if hier < self._PSK_AKTIVITAET_MIN_SPOTS:
            return stats, False
        neu = dict(stats)
        for (band, mode), st in stats.items():
            if band == active_band:
                continue
            eigene = stats.get((active_band, mode))
            if eigene is None:
                continue
            geschaetzt = round(eigene.decodes * psk.get(band, 0) / hier)
            neu[(band, mode)] = AutopilotStats(
                band=band, mode=mode, decodes=max(st.decodes, geschaetzt),
                attempts=st.attempts, completed=st.completed,
            )
        return neu, True

    def _autopilot_psk_modi(self, band: str) -> ModusMeldungen | None:
        """FT8- und FT4-Meldungen im Grossfeld fuer *band*.

        None, wenn der Schalter aus ist, die Daten zu alt sind, sich FT8 und
        FT4 auf dem Band eine 10-kHz-Zeile teilen oder so wenig FT8 gemeldet
        wird, dass auch null FT4-Meldungen nichts hiessen.
        """
        op = self.config.operating
        if (
            not op.autopilot_psk_aktivitaet
            or not self._psk_grossfeld_zeilen
            or time.monotonic() - self._psk_grossfeld_at > self._PSK_AKTIVITAET_MAX_ALTER_S
        ):
            return None
        cfg = next((b for b in self.config.bands if b.name == band), None)
        if cfg is None:
            return None
        lage = modus_meldungen(
            self._psk_grossfeld_zeilen, cfg.freq_for_mode("FT8"), cfg.freq_for_mode("FT4"),
        )
        if lage is None or lage.ft8 < self._PSK_AKTIVITAET_MIN_SPOTS:
            return None
        return lage

    def _autopilot_ft4_psk_sperre(
        self, band: str, ft4: AutopilotStats, ft8: AutopilotStats,
    ) -> ModusMeldungen | None:
        """Die PSK-Lage, wenn sie einen FT4-Versuch verbietet, sonst None.

        Gilt nur fuer den Versuch ins Blaue: Sobald es eigene FT4-Zahlen gibt
        (dichte Decodes oder genug Anrufe), zaehlen die. Gesperrt wird nur,
        wenn im ganzen Grossfeld praktisch kein FT4 gemeldet wird; die
        Schaetzung darueber wird bis zum Lesetermin nur mitgeschrieben.
        """
        op = self.config.operating
        ft4_probe_min_decodes = max(op.autopilot_min_decodes, op.autopilot_ft4_probe_min_decodes)
        if ft4.decodes >= ft4_probe_min_decodes or ft4.attempts >= op.autopilot_min_attempts:
            return None
        lage = self._autopilot_psk_modi(band)
        if lage is None or lage.ft4 >= self._PSK_AKTIVITAET_MIN_SPOTS:
            return None
        return lage

    async def _autopilot_ft4_versuch_merken(
        self, band: str, ereignis: str, ft8_decodes: int,
    ) -> None:
        """Schreibt nach ft4_probe_log (Messplan ft4_probe_psk)."""
        if not self.db_enabled:
            return
        from ..db.models import Ft4ProbeLog

        lage = self._autopilot_psk_modi(band)
        try:
            async with session_scope() as s:
                s.add(Ft4ProbeLog(
                    ts=datetime.now(UTC), band=band, ereignis=ereignis,
                    ft8_decodes=ft8_decodes,
                    psk_ft8=lage.ft8 if lage else None,
                    psk_ft4=lage.ft4 if lage else None,
                    geschaetzt=round(ft8_decodes * lage.ft4 / lage.ft8) if lage else None,
                ))
        except Exception as exc:
            log.debug("FT4-Versuch nicht gespeichert: %s", exc)

    @staticmethod
    def _autopilot_kontrolle_haelt(now: float) -> bool:
        """Gehoert diese Entscheidung zur Vergleichsgruppe? Die Haelfte, nachrechenbar.

        Aus der Minute der Entscheidung gehasht statt gewuerfelt: Ein
        Zufallswert im Arbeitsspeicher laesst sich hinterher nicht pruefen.
        """
        minute = int(now // 60)
        return hashlib.sha256(f"autopilot_psk_kontrolle|{minute}".encode()).digest()[0] < 128

    async def _autopilot_bandwechsel_merken(
        self, von_band: str | None, decision: AutopilotDecision,
        psk_genutzt: bool, grund: str, *, ausgefuehrt: bool = True,
    ) -> None:
        """Schreibt den Wechsel nach bandwechsel_log (Messplan autopilot_psk)."""
        if not self.db_enabled or decision.band == von_band:
            return
        from ..db.models import BandwechselLog

        psk = self._psk_bandaktivitaet if (
            time.monotonic() - self._psk_bandaktivitaet_at <= self._PSK_AKTIVITAET_MAX_ALTER_S
        ) else {}
        try:
            async with session_scope() as s:
                s.add(BandwechselLog(
                    ts=datetime.now(UTC), von_band=von_band, nach_band=decision.band,
                    nach_modus=decision.mode,
                    psk_von=psk.get(von_band) if (psk and von_band) else None,
                    psk_nach=psk.get(decision.band) if psk else None,
                    psk_genutzt=psk_genutzt, grund=grund[:400],
                    ausgefuehrt=ausgefuehrt,
                ))
        except Exception as exc:
            log.warning("Bandwechsel nicht gespeichert: %s", exc)

    async def _autopilot_collect_stats(
        self, bands: list[str], modes: list[str]
    ) -> dict[tuple[str, str], AutopilotStats]:
        stats = {
            (band, mode): AutopilotStats(band=band, mode=mode)
            for band in bands
            for mode in modes
        }
        if not bands or not modes:
            return stats

        if not self.db_enabled:
            active = self._band_for_rig_freq(self._last_rig.freq_hz or 0)
            if active is not None and active.name in bands:
                for mode in modes:
                    stats[(active.name, mode)] = AutopilotStats(
                        band=active.name,
                        mode=mode,
                        decodes=len(self._last_decodes),
                    )
            return stats

        window_min = self.config.operating.autopilot_window_min
        since = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=window_min)
        try:
            async with session_scope() as s:
                decode_rows = await s.execute(
                    select(DbDecode.band, DbDecode.mode, func.count(DbDecode.id))
                    .where(
                        DbDecode.ts >= since,
                        DbDecode.band.in_(bands),
                        DbDecode.mode.in_(modes),
                    )
                    .group_by(DbDecode.band, DbDecode.mode)
                )
                decodes_by_combo = {
                    (str(band), str(mode)): int(count)
                    for band, mode, count in decode_rows.all()
                    if band is not None and mode is not None
                }

                attempt_rows = await s.execute(
                    select(
                        DbPickAttempt.band,
                        DbPickAttempt.mode,
                        DbPickAttempt.outcome,
                        func.count(DbPickAttempt.id),
                    )
                    .where(
                        DbPickAttempt.ts >= since,
                        DbPickAttempt.band.in_(bands),
                        DbPickAttempt.mode.in_(modes),
                    )
                    .group_by(
                        DbPickAttempt.band,
                        DbPickAttempt.mode,
                        DbPickAttempt.outcome,
                    )
                )
                attempts: dict[tuple[str, str], int] = {}
                completed: dict[tuple[str, str], int] = {}
                for band, mode, outcome, count in attempt_rows.all():
                    if band is None or mode is None:
                        continue
                    key = (str(band), str(mode))
                    attempts[key] = attempts.get(key, 0) + int(count)
                    if outcome == "completed":
                        completed[key] = completed.get(key, 0) + int(count)

            for band in bands:
                for mode in modes:
                    key = (band, mode)
                    stats[key] = AutopilotStats(
                        band=band,
                        mode=mode,
                        decodes=decodes_by_combo.get(key, 0),
                        attempts=attempts.get(key, 0),
                        completed=completed.get(key, 0),
                    )
        except Exception as exc:
            log.debug("autopilot stats unavailable: %s", exc)
        return stats

    def _autopilot_propagation_prior(self, band_name: str) -> float:
        """Weak HF prior. Local telemetry can easily outvote this."""

        hour = datetime.now(UTC).hour
        if band_name in {"10m", "12m", "15m"}:
            prior = 12.0 if 7 <= hour <= 18 else 5.0 if 5 <= hour <= 21 else -8.0
        elif band_name == "17m":
            prior = 9.0 if 7 <= hour <= 20 else -4.0
        elif band_name == "20m":
            prior = 7.0 if 6 <= hour <= 22 else 0.0
        elif band_name == "30m":
            prior = 7.0 if hour >= 18 or hour <= 7 else 1.0
        elif band_name == "40m":
            prior = 10.0 if hour >= 17 or hour <= 8 else -2.0
        elif band_name in {"80m", "160m"}:
            prior = 8.0 if hour >= 18 or hour <= 7 else -8.0
        else:
            prior = 0.0

        conds = (
            self._band_conditions_day
            if 6 <= hour <= 18
            else self._band_conditions_night
        )
        # hamqsl meldet je Bandgruppe ("17m-15m"), nicht je Band. Bis
        # 2026-11-14 wurde mit "15m" gesucht und nie etwas gefunden.
        cond = (conds.get(HAMQSL_BANDGRUPPE.get(band_name, band_name)) or "").lower()
        if "good" in cond:
            prior += 10.0
        elif "fair" in cond:
            prior += 4.0
        elif "poor" in cond:
            prior -= 8.0
        return prior

    def _autopilot_combo_score(self, stats: AutopilotStats) -> float:
        op = self.config.operating
        ft4_probe_min_decodes = max(
            op.autopilot_min_decodes,
            op.autopilot_ft4_probe_min_decodes,
        )
        score = self._autopilot_propagation_prior(stats.band)
        score += min(stats.decodes, 400) * 0.20
        score += stats.attempts * 0.8
        score += stats.completed * 10.0
        if stats.attempts >= op.autopilot_min_attempts:
            score += stats.completion_pct * 0.25
        if stats.mode == "FT4":
            if stats.decodes >= ft4_probe_min_decodes:
                score += 8.0
            if (
                stats.attempts >= op.autopilot_min_attempts
                and stats.completion_pct < op.autopilot_ft4_fallback_completion_pct
            ):
                score -= 30.0
            elif (
                stats.attempts >= op.autopilot_min_attempts
                and stats.completion_pct >= op.autopilot_ft4_good_completion_pct
            ):
                score += 8.0
        else:
            if stats.decodes < op.autopilot_min_decodes:
                score += 6.0
        return score

    def _autopilot_ft4_block_remaining_s(self, band: str) -> float:
        until = self._autopilot_ft4_blocked_until.get(band, 0.0)
        return max(0.0, until - time.monotonic())

    @staticmethod
    def _autopilot_stats_label(stats: AutopilotStats) -> str:
        return (
            f"{stats.mode}: decodes={stats.decodes}, attempts={stats.attempts}, "
            f"completion={stats.completion_pct:.1f}%"
        )

    def _autopilot_band_stats_label(
        self,
        band: str,
        modes: list[str],
        stats_map: dict[tuple[str, str], AutopilotStats],
    ) -> str:
        labels: list[str] = []
        for mode in modes:
            stats = stats_map.get((band, mode), AutopilotStats(band=band, mode=mode))
            labels.append(self._autopilot_stats_label(stats))
        return "; ".join(labels)

    def _autopilot_mode_for_band(
        self,
        band: str,
        modes: list[str],
        stats_map: dict[tuple[str, str], AutopilotStats],
    ) -> tuple[str, str]:
        op = self.config.operating
        if len(modes) == 1:
            return modes[0], "only allowed mode"

        ft4 = stats_map.get((band, "FT4"), AutopilotStats(band=band, mode="FT4"))
        ft8 = stats_map.get((band, "FT8"), AutopilotStats(band=band, mode="FT8"))
        band_decodes = max(ft4.decodes, ft8.decodes)
        ft4_probe_min_decodes = max(
            op.autopilot_min_decodes,
            op.autopilot_ft4_probe_min_decodes,
        )

        ft4_block_remaining_s = self._autopilot_ft4_block_remaining_s(band)
        if "FT4" in modes and ft4_block_remaining_s > 0 and "FT8" in modes:
            remain_min = max(1, int(ft4_block_remaining_s // 60))
            return "FT8", f"FT4 paused after null probes ({remain_min} min left)"

        if "FT4" in modes and band_decodes >= ft4_probe_min_decodes:
            if (
                ft4.attempts >= op.autopilot_min_attempts
                and ft4.completion_pct < op.autopilot_ft4_fallback_completion_pct
                and "FT8" in modes
            ):
                return (
                    "FT8",
                    f"FT4 completion {ft4.completion_pct:.1f}% below fallback",
                )
            if (
                ft4.attempts >= op.autopilot_min_attempts
                and ft4.completion_pct >= op.autopilot_ft4_good_completion_pct
            ):
                return "FT4", f"FT4 completion {ft4.completion_pct:.1f}% is good"
            if "FT8" in modes and (lage := self._autopilot_ft4_psk_sperre(band, ft4, ft8)):
                return (
                    "FT8",
                    f"no FT4 reported in own field (psk FT4={lage.ft4}, FT8={lage.ft8})",
                )
            return "FT4", "decode density high enough for FT4 rate mode"

        if "FT8" in modes:
            return "FT8", "decode density low, prefer FT8 weak-signal mode"
        return modes[0], "FT8 not allowed"

    def _autopilot_record_ft4_probe_result(
        self,
        active_band: str | None,
        current_mode: str,
        decision: AutopilotDecision,
        stats_map: dict[tuple[str, str], AutopilotStats],
    ) -> None:
        if (
            active_band is None
            or current_mode != "FT4"
            or decision.band != active_band
            or decision.mode != "FT8"
        ):
            return

        op = self.config.operating
        ft4 = stats_map.get(
            (active_band, "FT4"),
            AutopilotStats(band=active_band, mode="FT4"),
        )
        if ft4.decodes > op.autopilot_ft4_null_decode_limit or ft4.completed > 0:
            self._autopilot_ft4_null_probe_counts[active_band] = 0
            self._autopilot_ft4_null_block_counts[active_band] = 0
            return

        count = self._autopilot_ft4_null_probe_counts.get(active_band, 0) + 1
        self._autopilot_ft4_null_probe_counts[active_band] = count
        if count < op.autopilot_ft4_null_probe_threshold:
            log.info(
                "autopilot: FT4 null probe %s/%s on %s "
                "(decodes=%s, completed=%s)",
                count,
                op.autopilot_ft4_null_probe_threshold,
                active_band,
                ft4.decodes,
                ft4.completed,
            )
            return

        previous_blocks = self._autopilot_ft4_null_block_counts.get(active_band, 0)
        block_min = min(
            op.autopilot_ft4_null_cooldown_max_min,
            op.autopilot_ft4_null_cooldown_min * (2 ** previous_blocks),
        )
        block_s = block_min * 60
        self._autopilot_ft4_blocked_until[active_band] = time.monotonic() + block_s
        self._autopilot_ft4_null_probe_counts[active_band] = 0
        self._autopilot_ft4_null_block_counts[active_band] = previous_blocks + 1
        log.info(
            "autopilot: pausing FT4 on %s for %s min after %s null probes "
            "(last decodes=%s, completed=%s, null-block #%s)",
            active_band,
            block_min,
            op.autopilot_ft4_null_probe_threshold,
            ft4.decodes,
            ft4.completed,
            previous_blocks + 1,
        )

    def _autopilot_ft4_probe_due(
        self,
        active_band: str | None,
        current_mode: str,
        modes: list[str],
        now: float,
    ) -> bool:
        if active_band is None or current_mode != "FT4" or "FT8" not in modes:
            return False
        if self._autopilot_last_switch_at <= 0:
            return False
        dwell_s = self.config.operating.autopilot_ft4_probe_dwell_min * 60
        return now - self._autopilot_last_switch_at >= dwell_s

    def _autopilot_ft4_probe_escape(
        self,
        active_band: str | None,
        modes: list[str],
        stats_map: dict[tuple[str, str], AutopilotStats],
    ) -> AutopilotDecision | None:
        if active_band is None or "FT8" not in modes:
            return None
        op = self.config.operating
        ft4 = stats_map.get(
            (active_band, "FT4"),
            AutopilotStats(band=active_band, mode="FT4"),
        )
        ft4_probe_min_decodes = max(
            op.autopilot_min_decodes,
            op.autopilot_ft4_probe_min_decodes,
        )
        if ft4.decodes >= ft4_probe_min_decodes or ft4.completed > 0:
            self._autopilot_ft4_null_probe_counts[active_band] = 0
            self._autopilot_ft4_null_block_counts[active_band] = 0
            return None
        result = (
            "null result"
            if ft4.decodes <= op.autopilot_ft4_null_decode_limit
            else "weak FT4 result"
        )

        return AutopilotDecision(
            band=active_band,
            mode="FT8",
            reason=(
                f"FT4 probe dwell {op.autopilot_ft4_probe_dwell_min} min expired "
                f"with {result}; band stats: "
                f"{self._autopilot_band_stats_label(active_band, modes, stats_map)}"
            ),
            score=0.0,
        )

    def _autopilot_decision(
        self,
        active_band: str | None,
        current_mode: str,
        stats_map: dict[tuple[str, str], AutopilotStats],
    ) -> AutopilotDecision | None:
        op = self.config.operating
        bands = self._autopilot_allowed_bands()
        modes = self._autopilot_allowed_modes()
        if not bands or not modes:
            return None

        candidates: list[AutopilotDecision] = []
        for band in bands:
            mode, reason = self._autopilot_mode_for_band(band, modes, stats_map)
            if band != active_band and "FT8" in modes and mode != "FT8":
                # Ein Band, auf dem das Rig nicht steht, wird auf der
                # FT8-Zeile bewertet und in FT8 angefahren. Nur dort steht die
                # PSK-Schaetzung; die FT4-Zeile ist fuer ein fremdes Band
                # leer. Bis 2026-11-14 waehlte die Modusregel bei hoher
                # Schaetzung "FT4", bewertet wurde dann die leere Zeile: Je
                # belebter das andere Band, desto sicherer blieb der
                # Autopilot, wo er war. Ob FT4 lohnt, klaert er dort.
                mode, reason = "FT8", "other band: start in FT8"
            stats = stats_map.get((band, mode), AutopilotStats(band=band, mode=mode))
            score = self._autopilot_combo_score(stats)
            band_stats = self._autopilot_band_stats_label(band, modes, stats_map)
            candidates.append(
                AutopilotDecision(
                    band=band,
                    mode=mode,
                    reason=f"{reason}; decodes={stats.decodes}, "
                    f"attempts={stats.attempts}, completion={stats.completion_pct:.1f}%; "
                    f"band stats: {band_stats}",
                    score=score,
                )
            )
        best = max(candidates, key=lambda c: c.score)
        current_mode = self._valid_digital_mode(current_mode)

        current_allowed = (
            active_band in bands
            and current_mode in modes
        )
        if not current_allowed:
            return best

        assert active_band is not None
        current_stats = stats_map.get(
            (active_band, current_mode),
            AutopilotStats(band=active_band, mode=current_mode),
        )
        current_score = self._autopilot_combo_score(current_stats)
        current_decodes = max(
            stats_map.get((active_band, mode), AutopilotStats(active_band, mode)).decodes
            for mode in modes
        )

        if best.band == active_band and best.mode == current_mode:
            return None
        if best.band == active_band:
            return best

        margin = self.AUTOPILOT_SWITCH_MARGIN
        if (
            current_decodes >= op.autopilot_min_decodes
            and best.score < current_score + margin
        ):
            return None
        if best.score >= current_score + margin or current_decodes < op.autopilot_min_decodes:
            return best
        return None

    async def _autopilot_ft4_sperre_melden(
        self,
        active_band: str | None,
        current_mode: str,
        stats: dict[tuple[str, str], AutopilotStats],
        now: float,
    ) -> None:
        """Haelt fest, dass ein FT4-Versuch an der PSK-Lage scheiterte.

        Hoechstens einmal je Cooldown: Die Sperre gilt jede Minute neu, im
        Protokoll soll sie so oft stehen, wie sonst ein Versuch gelaufen waere.
        """
        op = self.config.operating
        modes = self._autopilot_allowed_modes()
        if active_band is None or current_mode != "FT8" or "FT4" not in modes:
            return
        if self._autopilot_ft4_block_remaining_s(active_band) > 0:
            return
        ft8 = stats.get((active_band, "FT8"), AutopilotStats(active_band, "FT8"))
        ft4 = stats.get((active_band, "FT4"), AutopilotStats(active_band, "FT4"))
        if ft8.decodes < max(op.autopilot_min_decodes, op.autopilot_ft4_probe_min_decodes):
            return
        lage = self._autopilot_ft4_psk_sperre(active_band, ft4, ft8)
        if lage is None:
            return
        if (
            self._ft4_sperre_gemerkt_at > 0
            and now - self._ft4_sperre_gemerkt_at < op.autopilot_cooldown_min * 60
        ):
            return
        self._ft4_sperre_gemerkt_at = now
        log.info(
            "autopilot: kein FT4-Versuch auf %s — im Grossfeld %d FT4- gegen %d "
            "FT8-Meldungen, eigene FT8-Decodes %d",
            active_band, lage.ft4, lage.ft8, ft8.decodes,
        )
        await self._autopilot_ft4_versuch_merken(active_band, "gesperrt", ft8.decodes)

    async def _maybe_run_autopilot(self) -> None:
        op = self.config.operating
        if not op.autopilot_enabled:
            return
        now = time.monotonic()
        if now - self._autopilot_last_eval_at < self.AUTOPILOT_EVAL_INTERVAL_S:
            return
        self._autopilot_last_eval_at = now
        if self.state_machine.state is not State.IDLE:
            return
        if not self.state_machine.ctx.auto_answer or self.state_machine.ctx.auto_cq:
            return
        if self._last_rig.ptt:
            return
        if self._last_rig.freq_hz is None:
            return

        current_mode = self._valid_digital_mode(self.config.operating.mode)
        active_cfg = self._band_for_rig_freq(self._last_rig.freq_hz)
        active_band = active_cfg.name if active_cfg is not None else None
        bands = self._autopilot_allowed_bands()
        modes = self._autopilot_allowed_modes()
        if not bands or not modes:
            return
        if (
            active_band is not None
            and current_mode == "FT4"
            and "FT8" in modes
            and self._autopilot_last_switch_at <= 0
        ):
            self._autopilot_last_switch_at = now

        in_cooldown = (
            self._autopilot_last_switch_at > 0
            and now - self._autopilot_last_switch_at < op.autopilot_cooldown_min * 60
        )
        psk_genutzt = False
        if in_cooldown:
            if not self._autopilot_ft4_probe_due(active_band, current_mode, modes, now):
                return
            stats = await self._autopilot_collect_stats(bands, modes)
            decision = self._autopilot_ft4_probe_escape(active_band, modes, stats)
        else:
            roh = await self._autopilot_collect_stats(bands, modes)
            stats, psk_da = self._autopilot_psk_schaetzung(roh, active_band)
            decision = self._autopilot_decision(active_band, current_mode, stats)
            # Getragen hat die Schaetzung den Wechsel nur, wenn es ohne sie
            # nicht auf dieses Band gegangen waere.
            if psk_da and decision is not None and decision.band != active_band:
                ohne = self._autopilot_decision(active_band, current_mode, roh)
                psk_genutzt = ohne is None or ohne.band != decision.band
            await self._autopilot_ft4_sperre_melden(active_band, current_mode, stats, now)
        if decision is None:
            return
        if decision.band == active_band and decision.mode == current_mode:
            return

        reason = (
            f"autopilot:{active_band or 'unknown'}/"
            f"{current_mode}->{decision.band}/{decision.mode}: "
            f"{decision.reason}; score={decision.score:.1f}"
        )
        log.info(reason)
        self._autopilot_record_ft4_probe_result(
            active_band,
            current_mode,
            decision,
            stats,
        )
        if psk_genutzt and self._psk_bandaktivitaet:
            reason += "; psk " + ", ".join(
                f"{b}={self._psk_bandaktivitaet.get(b, 0)}" for b in bands)
        if psk_genutzt and decision.band != active_band and self._autopilot_kontrolle_haelt(time.time()):
            # Vergleichsgruppe (Messplan autopilot_psk): Jeder zweite Wechsel,
            # den die PSK-Schaetzung traegt, unterbleibt. Nur so laesst sich
            # sagen, ob die QSOs danach vom Wechsel kommen oder davon, dass
            # sich ein schwaches Band von selbst erholt. Der Cooldown gilt wie
            # nach einem Wechsel, sonst fiele die Entscheidung jede Minute neu.
            log.info("autopilot: Wechsel %s -> %s zur Kontrolle NICHT ausgefuehrt (%s)",
                     active_band, decision.band, reason)
            await self._autopilot_bandwechsel_merken(
                active_band, decision, True, reason, ausgefuehrt=False)
            self._autopilot_last_switch_at = now
            self._autopilot_last_reason = "kontrolle: " + reason
            return
        await self._apply_autopilot_target(decision.band, decision.mode, reason)
        await self._autopilot_bandwechsel_merken(active_band, decision, psk_genutzt, reason)
        if decision.band == active_band and current_mode == "FT8" and decision.mode == "FT4":
            await self._autopilot_ft4_versuch_merken(
                decision.band, "versuch",
                stats.get((decision.band, "FT8"), AutopilotStats(decision.band, "FT8")).decodes,
            )
        self._autopilot_last_switch_at = now
        self._autopilot_last_reason = reason
        self._push_status()

    # Wie lange TX_LOCKED stehen darf, bevor der Waechter eingreift.
    _LOCK_GEDULD_S: typing.ClassVar[float] = 600.0
    # Mehr Selbstheilungen je Stunde heissen: Es pendelt, also Finger weg.
    _LOCK_HEILUNG_MAX_PRO_H: typing.ClassVar[int] = 3

    async def _sperr_waechter_loop(self) -> None:
        """Aufpassen, dass die Station nicht dauerhaft gesperrt stehen bleibt.

        ``TX_LOCKED`` loest sich nicht von selbst. Das ist fuer einen
        echten Hardware-Fehler richtig — bei einem Stehwellen-Weglauf soll
        ein Mensch nachsehen, bevor weitergesendet wird. Es ist aber falsch,
        wenn der Grund laengst weg ist: Am 2026-09-11 sperrte der
        Zeit-Waechter gegen den Startwert von 99 s und die Station funkte
        zwanzig Minuten nicht mehr, bei tatsaechlich mikrosekundengenauer
        Uhr. Aufgefallen ist das nur zufaellig.

        Der Waechter prueft jede Minute und greift erst nach
        ``_LOCK_GEDULD_S`` ein — kurze Sperren im Normalbetrieb sind kein
        Fall fuer ihn.

        Zwei Ausgaenge:

        * **Alle Bedingungen wieder erfuellt** → Sperre aufheben und im Log
          vermerken. Damit daraus kein Dauerpendeln wird, zaehlt er die
          Selbstheilungen: Ab der vierten in einer Stunde greift er nicht
          mehr ein, sondern meldet. Wer viermal je Stunde heilt, hat kein
          haengendes Banner, sondern ein echtes Problem.
        * **Ein Grund besteht weiter** → Push aufs Handy, hoechstens
          stuendlich. Die Station steht ja still; das soll niemand erst
          Stunden spaeter merken.
        """
        from ..statemachine.guards import evaluate, first_failure
        from ..statemachine.states import State

        while True:
            await asyncio.sleep(60.0)
            try:
                sm = self.state_machine
                if sm.state is not State.TX_LOCKED:
                    self._lock_seit = None
                    continue
                jetzt = time.monotonic()
                if self._lock_seit is None:
                    self._lock_seit = jetzt
                    continue
                if jetzt - self._lock_seit < self._LOCK_GEDULD_S:
                    continue

                dauer_min = (jetzt - self._lock_seit) / 60.0
                grund = sm.ctx.last_lock_reason or "unbekannt"
                offen = first_failure(evaluate(self._hardware_state, sm.limits))

                if offen is None and not self._swr_cut_gesperrt:
                    self._lock_heilungen = [
                        t for t in self._lock_heilungen if jetzt - t < 3600.0
                    ]
                    if len(self._lock_heilungen) >= self._LOCK_HEILUNG_MAX_PRO_H:
                        log.warning(
                            "Station seit %.0f min gesperrt (%s). Alle Bedingungen "
                            "sind erfuellt, aber in der letzten Stunde wurde schon "
                            "%dmal geheilt — das pendelt, hier greift niemand mehr "
                            "automatisch ein.",
                            dauer_min, grund, len(self._lock_heilungen),
                        )
                        await self._melde_haengende_sperre(dauer_min, grund, pendelt=True)
                        continue
                    self._lock_heilungen.append(jetzt)
                    log.warning(
                        "Station stand %.0f min gesperrt (%s), obwohl alle "
                        "Bedingungen erfuellt sind — Sperre aufgehoben.",
                        dauer_min, grund,
                    )
                    sm.on_user_reset_lock()
                    self._lock_seit = None
                    continue

                # Rig aus: einmal je halbe Stunde reicht (Nacht zum 11.10.2026:
                # 638 Zeilen, eine je Minute).
                rig_aus = "rig_link_guard" in grund and self._rig_am_usb() is False
                if not rig_aus or jetzt - self._lock_log_at >= 1800.0:
                    self._lock_log_at = jetzt
                    log.warning("Station seit %.0f min gesperrt: %s", dauer_min, grund)
                await self._melde_haengende_sperre(dauer_min, grund, pendelt=False)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _log_loop_exc("sperr-waechter loop", exc)

    async def _melde_haengende_sperre(
        self, dauer_min: float, grund: str, *, pendelt: bool,
    ) -> None:
        """Push aufs Handy — hoechstens stuendlich, damit es nicht nervt."""
        if "rig_link_guard" in grund and self._rig_am_usb() is False:
            return      # Rig ist aus; das ist gemeldet (s. _melde_rig_weg)
        jetzt = time.monotonic()
        if jetzt - self._lock_push_at < 3600.0:
            return
        ntfy = self.integrations.ntfy
        if ntfy is None or not ntfy.enabled or self.config.demo_mode:
            return
        self._lock_push_at = jetzt
        zusatz = (" Mehrfach automatisch geheilt — das deutet auf ein "
                  "wiederkehrendes Problem." if pendelt else "")
        try:
            await ntfy.notify(
                f"Die Station sendet seit {dauer_min:.0f} Minuten nicht: {grund}.{zusatz}",
                title="Sendesperre haengt",
                priority="high",
                tags=["warning"],
            )
        except Exception as exc:
            log.debug("Sperr-Push nicht zugestellt: %s", exc)

    async def _mode_watchdog_loop(self) -> None:
        """Push eine ntfy-Notification wenn der Mode hängt.

        Sebastians Wunsch: "ne Benachrichtigung wenn z.B. kein Auto
        Modus aktiv wäre". Wir prüfen alle 60 s ob boot_mode != "off"
        UND auto_answer + auto_cq beide False sind (= jemand hat den
        Pi gestoppt aber nicht den boot_mode geändert) — dann pingen
        wir ntfy mit Action-Buttons zum Wieder-Aktivieren.

        Zweite Bedingung: wir sind im Hunt-Mode aber haben seit X min
        weder Decodes noch QSO-Aktivität. Klingt nach toter Antenne /
        kaputtem Audio.
        """
        import time as _time
        watchdog_min = self.config.operating.mode_watchdog_min
        check_interval_s = 60.0
        last_alert_at: float = 0.0
        # Wann hat der Pi ZULETZT in einem Modus gestanden? Wird genullt
        # sobald wir Modus aktiv haben. Wenn länger als watchdog_min off
        # → Push als Erinnerung (Sebastians Wunsch: "Notify wenn x Min
        # gar kein Auto Modus aktiv").
        last_active_at: float = _time.time()
        alert_cooldown_s = 900.0  # nur 1 Alert / 15 min damit's nicht spammt

        while True:
            await asyncio.sleep(check_interval_s)
            try:
                ntfy = self.integrations.ntfy
                if ntfy is None or not ntfy.enabled:
                    continue
                # Demo-Modus: der SimRig liefert eine Freq (≠ None) und
                # umgeht damit den Rig-Guard unten — eine Demo-Box soll aber
                # NIE „Pi steht still"-Alarme schicken. Explizit raus.
                if self.config.demo_mode:
                    continue
                # Kein Rig angeschlossen (Standby-Pi ohne IC-Anschluss)
                # → Mode-Watchdog macht keinen Sinn, der
                # Pi soll ja gar nicht senden. Sebastian-Feedback
                # 2026-05-24: "boot_mode=off"-Pi pingt sonst alle 15min
                # umsonst, reine Nuisance.
                if self._last_rig.freq_hz is None:
                    continue
                now_t = _time.time()
                if now_t - last_alert_at < alert_cooldown_s:
                    continue
                # v0.65.5 — Schonfrist nach Panic (Self-Update-Restart) — kein
                # Fehlalarm im Panic→Restart-Fenster (boot_mode bleibt hunt).
                if now_t < self._mode_watchdog_grace_until:
                    continue

                bm = self.config.operating.boot_mode
                ctx = self.state_machine.ctx
                is_active = ctx.auto_answer or ctx.auto_cq
                if is_active:
                    last_active_at = now_t

                # Fall 1: User wollte hunt/cq laut boot_mode, aber beide
                # Flags sind off (Mode wurde händisch deaktiviert ohne
                # boot_mode umzuschreiben — z.B. Sebastian-Off-Button-Bug).
                if bm != "off" and not is_active:
                    await self._send_mode_alert(
                        ntfy,
                        _t("push.mode_idle_bootmode", bm=bm),
                        bm,
                    )
                    last_alert_at = now_t
                    continue

                # Fall 2: NIEMAND ist aktiv und das schon länger als
                # watchdog_min — Erinnerung dass der Pi sinnlos da steht.
                # (Sebastian-Wunsch: ping wenn boot_mode=off vergessen)
                idle_min = (now_t - last_active_at) / 60
                if not is_active and idle_min > watchdog_min:
                    await self._send_mode_alert(
                        ntfy,
                        _t("push.mode_idle_long", min=f"{idle_min:.0f}"),
                        "off",
                    )
                    last_alert_at = now_t
                    last_active_at = now_t  # reset gegen Spam
                    continue

                # Fall 3: Wir sind aktiv, hatten aber lange keine Decodes
                # (Antennen-Bruch, Audio-Kabel los, Band tot).
                # Sebastian sah 2026-05-23: vorher las der Watchdog
                # _last_decodes (Slot-Snapshot). Bei CQ-Mode mit even-
                # only-TX trifft das 60s-Watchdog-Intervall genau die
                # TX-Slots (60/15=4), wo _last_decodes immer leer ist.
                # Phase-Lock → False-Positive-Funkstille. Fix: persistent
                # _last_decode_recv_at-Timestamp, der NUR beim Decode-
                # Empfang upgedated wird — nicht slot-bezogen.
                stale_min = (now_t - self._last_decode_recv_at) / 60
                if is_active and stale_min > watchdog_min and not self._funkstille_push_active:
                    # v0.23.1 — Audio-Liveness-Diskriminator (Sebastian
                    # 2026-05-29): "keine Decodes" alleine ist KEIN
                    # Problem — auf einem Tagband (15m/10m) ist nachts
                    # einfach das Band tot. Wir alarmieren nur wenn ZUSAETZLICH
                    # die Audio-Kette tot ist (kein RX-Pegel ueber dem
                    # silence-Floor seit X min) = echtes Hardware-Problem
                    # (Kabel ab, ALSA weg, Capture-Thread tot).
                    audio_stale_min = (now_t - self._last_audio_seen_at) / 60
                    audio_dead = audio_stale_min > watchdog_min
                    if audio_dead:
                        # Echtes Problem: keine Decodes UND kein RX-Audio.
                        await ntfy.notify(
                            _t(
                                "push.silence_msg",
                                stale=f"{stale_min:.0f}", audio=f"{audio_stale_min:.0f}",
                            ),
                            title=_t("push.silence_title"),
                            priority="high",
                            tags=["warning"],
                        )
                        last_alert_at = now_t
                        self._funkstille_push_active = True
                    else:
                        # Band tot, aber Audio-Kette lebt (Rauschen kommt
                        # rein) → erwartbar, KEIN Push. Single-Shot-Flag
                        # trotzdem setzen damit wir nicht jeden Tick neu
                        # pruefen; Reset beim naechsten echten Decode.
                        log.info(
                            "Funkstille seit %.0f min, aber RX-Audio lebt "
                            "(zuletzt vor %.0f min) → Band tot, kein Alarm",
                            stale_min, audio_stale_min,
                        )
                        self._funkstille_push_active = True
                    continue

                # Fall 4: CQ-Idle-Watchdog. Wir rufen seit
                # cq_idle_timeout_min Minuten CQ ohne dass jemand
                # antwortet (cq_count stieg, wurde aber nie auf 0
                # zurueckgesetzt = kein QSO durchgegangen). Sebastian
                # 2026-05-24 Audit-Finding 1: NIE State aendern, nur
                # ntfy-Push als „Hey, hier passiert nix mehr". Pi
                # ruft weiter, bis Sebastian per Action-Button
                # umschaltet oder stoppt.
                sm_state = self.state_machine.state.name
                cq_count = self.state_machine.ctx.cq_count
                cq_idle_timeout = self.config.operating.cq_idle_timeout_min
                # 2026-09-07: im CQ-Fallback des Huntings ist "CQ ohne Antwort"
                # der Normalfall, kein Alarm ("STOP oder auf Hunting wechseln?"
                # waere Unsinn — wir SIND im Hunting).
                if (sm_state == "CQ_CALLING" and cq_idle_timeout > 0
                        and not self.state_machine.ctx.cq_fallback_active):
                    if cq_count == 0:
                        # QSO grad fertig oder CQ_CALLING grad erst betreten
                        # → Timer reset, Throttle reset.
                        self._cq_count_zero_at = now_t
                        self._cq_idle_alert_sent = False
                    elapsed_min = (now_t - self._cq_count_zero_at) / 60
                    if (elapsed_min >= cq_idle_timeout
                            and not self._cq_idle_alert_sent):
                        await self._notify_cq_idle_timeout(cq_count, elapsed_min)
                        self._cq_idle_alert_sent = True
                        last_alert_at = now_t
                else:
                    # Nicht in CQ_CALLING — Timer + Throttle clearen
                    # damit beim naechsten CQ-Start frisch gemessen wird.
                    self._cq_count_zero_at = 0.0
                    self._cq_idle_alert_sent = False

                # Fall 5 (v0.6.0 Phase A2): DT-Drift-Self-Diagnose. Wenn
                # 90%+ der letzten ~200 Decodes systematisch >0.5s offset
                # sind, ist UNSERE Clock schuld. WSJT-X kann das schweigend
                # produzieren ("alle Stationen sind off bei mir" = du
                # bist's). Push einmal pro Stunde — Re-Sync via chrony
                # passiert hoffentlich automatisch.
                # v0.6.1: Schwelle 0.5→1.5s erhoeht wegen "systemisch ~0.5-0.8s
                # DT-Offset". 2026-09-06: das war KEINE ALSA-Latenz, sondern der
                # Decoder selbst (dt um +0,66 s / +0,86 s je Pass verschoben,
                # siehe ft8_shim.c _dt_window_corr_s). Seit der Kalibrierung
                # liegt der Median real nahe 0. Push nur bei wirklich
                # auffaelligen Werten (>1.5s) — FT8-Toleranz ist eh 2.5s.
                # Text neutralisiert: "DT-Offset auffaellig" statt "Clock-Drift".
                # v0.8.0 Build B: DT-Auto-Kalibrierung (vor Drift-Alert!).
                # Wenn Median-DT der letzten 100+ Decodes systematic >0.3s
                # ist, applizieren wir es als negativ-Offset im SlotClock.
                # Update alle 5 min damit das Filter stabil ist.
                if (len(self._recent_dts) >= 100
                        and (now_t - self._last_dt_calibration_at) > 300):
                    sorted_dts_cal = sorted(self._recent_dts)
                    median_cal = sorted_dts_cal[len(sorted_dts_cal) // 2]
                    if abs(median_cal) > 0.3:
                        new_offset = self._dt_calibration_offset_s + median_cal
                        # Clamp: max 2s offset insgesamt (sanity)
                        new_offset = max(-2.0, min(2.0, new_offset))
                        if abs(new_offset - self._dt_calibration_offset_s) > 0.05:
                            log.info(
                                "DT-Auto-Calibration: offset %+.3fs → %+.3fs "
                                "(median_dt=%+.3fs)",
                                self._dt_calibration_offset_s, new_offset, median_cal,
                            )
                            self._dt_calibration_offset_s = new_offset
                            # Pipeline picken den Offset im naechsten Slot
                            if hasattr(self.decode_source, "dt_calibration_s"):
                                self.decode_source.dt_calibration_s = new_offset
                    self._last_dt_calibration_at = now_t
                    # Reset DT-Sample-Pool damit das naechste Fenster
                    # die NEUE Position misst (sonst kreisst Kalibrierung)
                    self._recent_dts.clear()

                # v0.29.3: DT-Drift-ntfy entfernt. chrony haelt die Clock
                # sub-ms (verifiziert 0.2ms) — der gemessene DT-Offset ist
                # reine USB/ALSA-Audio-Capture-Latenz, KEIN Clock-Drift. Die
                # RX-Auto-Kalibrierung oben heilt das selbsttaetig; ein ntfy
                # waere fuer den Operator nicht handlungsrelevant (nichts zu
                # tun aus der Ferne). Nur noch Diagnose-Log, max 1x/h.
                if len(self._recent_dts) >= 100:
                    sorted_dts = sorted(self._recent_dts)
                    median_dt = sorted_dts[len(sorted_dts) // 2]
                    if abs(median_dt) > 1.5 and (now_t - self._last_dt_drift_alert_at) > 3600:
                        log.info(
                            "DT-Diagnose: Median-DT der letzten %d Decodes = %+.2fs "
                            "(nach RX-Kalibrierung %+.3fs) — Audio-Pipeline-Latenz, "
                            "innerhalb FT8-Toleranz.",
                            len(self._recent_dts), median_dt,
                            self._dt_calibration_offset_s,
                        )
                        self._last_dt_drift_alert_at = now_t

                # Fall 6 (v0.6.0 Phase A1): Decoder-Late-Slot-Watchdog.
                # Wenn die Pipeline 3+ konsekutive Slots >80% der Slot-
                # Laenge braucht, ist die CPU am Limit. WSJT-X verliert
                # in dem Fall stillschweigend Slots. Wir pushen.
                pipeline_metrics = getattr(self.decode_source, "metrics", None)
                if pipeline_metrics is not None and pipeline_metrics.late_slot_count >= 3:
                    if (now_t - self._last_late_slot_alert_at) > 3600:
                        await ntfy.notify(
                            _t(
                                "push.decoder_late_msg",
                                count=pipeline_metrics.late_slot_count,
                                dur=f"{pipeline_metrics.max_decode_duration_s:.1f}",
                            ),
                            title=_t("push.decoder_late_title"),
                            priority="default",
                            tags=["warning"],
                        )
                        self._last_late_slot_alert_at = now_t
                        last_alert_at = now_t
                        pipeline_metrics.late_slot_count = 0  # Reset

            except Exception as exc:
                _log_loop_exc("mode watchdog", exc)

    async def _notify_freq_tamper(self, actual_hz: int, expected_hz: int, band) -> None:
        """Push wenn jemand am VFO dreht, mit Button zum Zurückstellen."""
        ntfy = self.integrations.ntfy
        if ntfy is None or not ntfy.enabled:
            return
        delta = actual_hz - expected_hz
        await ntfy.notify(
            _t(
                "push.freq_tamper_msg",
                mhz=f"{actual_hz/1e6:.4f}", delta=f"{delta:+d}",
                band=band.name, khz=band.freq_khz,
            ),
            title=_t("push.freq_tamper_title"),
            priority="high",
            tags=["warning"],
        )

    def _station_aktiv(self) -> bool:
        """Faehrt die Station gerade Betrieb (Hunt, CQ oder ein laufendes QSO)?

        Nach "Stop" gehoert das Rig dem, der davor sitzt (2026-09-29, Sebastian:
        "wenn ich auf Stop druecke, kann Raymond mit dem Funkgeraet auch was
        anderes machen?"). Dann meldet die Station keine Verstellungen und
        stellt nichts zurueck; beim naechsten Start prueft sie alles neu.
        """
        from ..statemachine.states import State
        sm = self.state_machine
        return bool(sm.ctx.auto_answer or sm.ctx.auto_cq or sm.state is not State.IDLE)

    def _frequency_tamper_ready(
        self,
        actual_hz: int,
        expected_hz: int,
        band_name: str,
    ) -> bool:
        """Gate frequency-tamper pushes until boot mode/dial state settled."""
        if self._freq_tamper_reconciled:
            return True

        delta_hz = actual_hz - expected_hz
        if abs(delta_hz) <= 100:
            self._freq_tamper_reconciled = True
            self._last_boot_freq_drift_log_hz = None
            log.info(
                "Frequenz-Tamper scharf nach Dial-Reconciliation: "
                "%d Hz passt zu %s (Δ %+.0f)",
                actual_hz,
                band_name,
                delta_hz,
            )
            return True

        now = time.monotonic()
        if now < self._freq_tamper_reconcile_deadline:
            last = self._last_boot_freq_drift_log_hz
            if last is None or abs(delta_hz - last) > 50:
                remaining = self._freq_tamper_reconcile_deadline - now
                log.info(
                    "Frequenz-Drift beim Boot ignoriert bis "
                    "Mode/Dial-Reconciliation: %d Hz (%+.0f Hz von %s), "
                    "Grace %.1fs",
                    actual_hz,
                    delta_hz,
                    band_name,
                    remaining,
                )
                self._last_boot_freq_drift_log_hz = delta_hz
            return False

        self._freq_tamper_reconciled = True
        log.info(
            "Frequenz-Tamper scharf nach Boot-Grace; Drift bleibt: "
            "%d Hz (%+.0f Hz von %s)",
            actual_hz,
            delta_hz,
            band_name,
        )
        return True

    async def _send_mode_alert(self, ntfy, message: str, target_mode: str) -> None:
        """Meldet, dass der Auto-Modus nicht laeuft.

        Der Titel zeigt einheitlich „Auto-Modus inaktiv" — Sebastian-
        Feedback: „off-Modus inaktiv" liest sich widerspruechlich, der
        gedankliche Begriff ist „Auto-Modus".

        ``target_mode`` steuerte frueher, welche Aktionsknoepfe die Meldung
        bekam. Die Knoepfe sind seit v0.141.0 weg (s. web/auth); der
        Parameter bleibt, weil die Aufrufer ihn setzen und er den Anlass
        beschreibt.
        """
        host = self.config.operating.public_hostname or socket.gethostname() or "ft8"
        await ntfy.notify(
            message,
            title=_t("push.mode_alert_title", host=host),
            priority="high",
            tags=["warning"],
        )

    async def _daily_summary_loop(self) -> None:
        """Push einmal pro Tag um ~08:00 Lokalzeit eine Übersicht.

        Aggregiert die letzten 24 h aus der QSO-Tabelle und schickt eine
        Push: total QSOs, einzigartige DXCCs, beste DX, QRZ-Backlog.
        Wird auf "schon heute gesendet"-Cache gehalten damit Restart
        nicht erneut feuert.
        """
        from datetime import datetime, time as dtime
        last_pushed_date: str | None = None
        while True:
            # Zwischen 07:55 und 08:05 lokal — etwas Toleranz für
            # Schlafrhythmus + Service-Restarts.
            now = datetime.now().astimezone()
            today_str = now.strftime("%Y-%m-%d")
            send_window = (
                dtime(8, 0) <= now.time() <= dtime(8, 10)
                and last_pushed_date != today_str
            )
            if send_window:
                try:
                    ntfy = self.integrations.ntfy
                    if ntfy is not None and ntfy.enabled:
                        msg = await self._build_daily_summary()
                        await ntfy.notify(
                            msg,
                            title=_t("push.daily_title"),
                            priority="default",
                            tags=["sun_with_face"],
                        )
                        last_pushed_date = today_str
                        log.info("daily summary pushed: %s", msg[:80])
                except Exception as exc:
                    log.warning("daily summary failed: %s", exc)
            await asyncio.sleep(60.0)  # alle 60 s checken

    # ------------------------------------------------------ Monatspruefung
    _MONATSBERICHT_TAGE: typing.ClassVar[int] = 30

    def _monatsbericht_stempel(self) -> Path:
        """Welcher Monat zuletzt gemeldet wurde — auf Platte, nicht im RAM.

        Ein Neustart im Sendefenster wuerde sonst ein zweites Mal melden.
        Liegt neben den Filterzaehlern.
        """
        return self._filter_drops_path.with_name("monatsbericht.stamp")

    def _monatsbericht_faellig(self, jetzt: datetime) -> bool:
        """Am Ersten des Monats zwischen 08:15 und 08:25 Lokalzeit, einmal.

        Nach der Tageszusammenfassung (08:00), damit die beiden Pushes
        nicht zusammenfallen. Das Fenster ist zehn Minuten breit, damit
        ein Neustart um 08:15 die Meldung nicht kostet.
        """
        from datetime import time as dtime
        if jetzt.day != 1 or not (dtime(8, 15) <= jetzt.time() <= dtime(8, 25)):
            return False
        monat = jetzt.strftime("%Y-%m")
        # Nur Dateifehler bedeuten "kein Stempel". Ein breiteres except
        # verschluckte im Test einen AttributeError und meldete "faellig" —
        # im Betrieb waere das ein Doppelversand nach jedem Programmierfehler.
        try:
            if self._monatsbericht_stempel().read_text(encoding="utf-8").strip() == monat:
                return False
        except (OSError, ValueError):
            pass
        return True

    async def _monats_pruefung_loop(self) -> None:
        """Einmal im Monat die Auswahllogik gegen ihre eigenen Daten halten.

        Kontrollarm gegen Regel (QSOs je Stunde), ueberfaellige Regeln aus
        dem Register, Ausbeute je Stunde. Das ist die Antwort auf "wie
        pruefen wir in einem halben Jahr, ob die Filter richtig sind":
        gar nicht erst warten, sondern monatlich gemeldet bekommen, was
        die Daten hergeben — mit Mindestfallzahl, damit Rauschen nicht als
        Befund kommt.
        """
        while True:
            try:
                jetzt = datetime.now().astimezone()
                if self._monatsbericht_faellig(jetzt):
                    await self._sende_monatsbericht(jetzt)
            except Exception as exc:
                log.warning("Monatspruefung fehlgeschlagen: %s", exc)
            await asyncio.sleep(60.0)

    async def _sende_monatsbericht(self, jetzt: datetime) -> None:
        from ..analyse.monatsbericht import baue_monatsbericht
        zahlen = await self._hole_monatszahlen(self._MONATSBERICHT_TAGE)
        text = baue_monatsbericht(zahlen, jetzt.date(), _t)
        ntfy = self.integrations.ntfy
        if ntfy is not None and ntfy.enabled:
            await ntfy.notify(text, title=_t("push.monatspruefung_title"),
                              priority="default", tags=["bar_chart"])
        # Stempel erst nach dem Versuch — ein Fehler oben laesst ihn aus,
        # und die naechste Minute im Fenster versucht es erneut.
        try:
            p = self._monatsbericht_stempel()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(jetzt.strftime("%Y-%m"), encoding="utf-8")
        except Exception as exc:
            log.debug("Monatsbericht-Stempel nicht geschrieben: %s", exc)
        log.info("Monatspruefung gemeldet: %s", text.replace("\n", " | ")[:120])

    async def _hole_monatszahlen(self, tage: int):
        """Die Rohzahlen fuer den Bericht — Zeit je Arm, QSOs je Arm, Leerlauf."""
        from sqlalchemy import text as _sql

        from ..analyse.monatsbericht import Monatszahlen
        from ..db import session_scope
        seit_tag = f"-{tage} day"
        seit_ts = f"-{tage} days"
        async with session_scope() as s:
            std = {r[0]: r[1] for r in (await s.execute(_sql(
                "SELECT zustand, SUM(sekunden) / 3600.0 FROM state_time_daily "
                "WHERE tag >= date('now', :seit) GROUP BY zustand"), {"seit": seit_tag})).all()}
            qsos = {r[0]: r[1] for r in (await s.execute(_sql(
                "SELECT CASE WHEN kontroll_arm THEN 'K' WHEN ew_arm THEN 'E' ELSE 'R' END, "
                "SUM(outcome = 'completed') FROM pick_attempt "
                "WHERE ts > datetime('now', :seit) AND kontroll_arm IS NOT NULL GROUP BY 1"),
                {"seit": seit_ts})).all()}
            qsos_gesamt = (await s.execute(_sql(
                "SELECT COUNT(*) FROM qso WHERE qso_start > datetime('now', :seit)"),
                {"seit": seit_ts})).scalar() or 0
        std_gesamt = sum(v for k, v in std.items() if not str(k).startswith("ARM_"))
        return Monatszahlen(
            tage=tage,
            std_regel=float(std.get("ARM_REGEL", 0.0) or 0.0),
            qsos_regel=int(qsos.get("R", 0) or 0),
            std_kontrolle=float(std.get("ARM_KONTROLLE", 0.0) or 0.0),
            qsos_kontrolle=int(qsos.get("K", 0) or 0),
            std_ew=float(std.get("ARM_EW", 0.0) or 0.0),
            qsos_ew=int(qsos.get("E", 0) or 0),
            std_gesamt=float(std_gesamt),
            qsos_gesamt=int(qsos_gesamt),
            std_leerlauf=float(std.get("IDLE", 0.0) or 0.0),
        )

    async def _build_daily_summary(self) -> str:
        """Generate the multi-line summary text from DB + state."""
        from sqlalchemy import text
        from ..db import session_scope
        async with session_scope() as s:
            row_qsos = (await s.execute(text(
                "SELECT COUNT(*), COUNT(DISTINCT call) FROM qso "
                "WHERE qso_start > datetime('now', '-24 hours')"
            ))).first()
            n_qsos = row_qsos[0] if row_qsos else 0
            n_uniq = row_qsos[1] if row_qsos else 0
            row_pending = (await s.execute(text(
                "SELECT COUNT(*) FROM qso WHERE qrz_uploaded = 0"
            ))).first()
            qrz_pending = row_pending[0] if row_pending else 0
            # ClubLog-Pending NUR fuer Operatoren mit eigenem clublog_api_key
            # zaehlen. QSOs von Operatoren OHNE Key (z.B. DK9XR) sind nicht
            # "pending", sondern gar nicht ClubLog-eligible — sonst klebten sie
            # ewig in der Uebersicht und der Operator wundert sich. clublog_
            # uploaded bleibt 0 (ehrlich: nicht hochgeladen); bekommt der Op
            # spaeter einen Key, zaehlen sie automatisch wieder mit.
            clublog_calls = {
                op.callsign for op in (self.config.operators or [])
                if getattr(op, "clublog_api_key", None)
            }
            if getattr(self.config.operator, "clublog_api_key", None):
                clublog_calls.add(self.config.operator.callsign)
            cl_rows = (await s.execute(text(
                "SELECT user_callsign, COUNT(*) FROM qso WHERE clublog_uploaded = 0 "
                "GROUP BY user_callsign"
            ))).all()
            clublog_pending = sum(c for call, c in cl_rows if call in clublog_calls)
            best = (await s.execute(text(
                "SELECT call, grid_rcvd FROM qso "
                "WHERE qso_start > datetime('now', '-24 hours') "
                "  AND grid_rcvd IS NOT NULL "
                "ORDER BY length(grid_rcvd) DESC, id ASC LIMIT 1"
            ))).first()
        # DXCC count aus _worked_dxccs (laufender Set, RAM)
        n_dxccs = len(self._worked_dxccs)
        lines = [
            _t("push.daily_qsos", n=n_qsos, uniq=n_uniq),
            _t("push.daily_dxccs", n=n_dxccs),
        ]
        if best:
            lines.append(_t("push.daily_bestdx", call=best[0], grid=best[1]))
        if qrz_pending:
            lines.append(_t("push.daily_pending", n=qrz_pending))
        else:
            lines.append(_t("push.daily_all_uploaded"))
        if clublog_pending:
            lines.append(_t("push.daily_pending_clublog", n=clublog_pending))
        return "\n".join(lines)

    async def _dx_cluster_hint_loop(self) -> None:
        """Schickt ntfy-Push wenn ein neuer DXCC-spot in der Cluster-
        Feed auftaucht. Nur Text-Hinweis, kein Auto-Band-Switch
        (Sebastian explizit so gewollt).
        """
        import time as _time
        check_interval_s = 60.0
        seen_keys: set[str] = set()
        # Cooldown pro Spot damit derselbe rare Op nicht alle 5 min
        # die App klingelt — wenn er weiter spottet, max 1×/Stunde.
        spot_cooldown: dict[str, float] = {}
        while True:
            await asyncio.sleep(check_interval_s)
            try:
                cluster = self.integrations.dx_cluster
                if cluster is None or not cluster.enabled:
                    continue
                cty = self.integrations.cty
                if cty is None:
                    continue
                # Empty-Log-Guard: bei zu duennem Log saehe JEDES Land "neu"
                # aus (die worked-DXCC-Pruefung greift ins Leere) → Spam.
                # Ein frischer Pi ohne QSOs feuerte sogar fuer Belgien.
                # Erst ab genug gearbeiteten DXCC ist "neu" aussagekraeftig;
                # die Schwelle hebt sich selbst, sobald der Op loslegt.
                if len(self._worked_dxccs) < self._MIN_WORKED_DXCC_FOR_SPOTS:
                    continue
                spots = cluster.recent(ft8_only=True, minutes=10)
                now_t = _time.time()
                for spot in spots:
                    key = spot.spotted
                    if spot_cooldown.get(key, 0) > now_t:
                        continue
                    rec = cty.lookup(key)
                    if rec is None:
                        continue
                    if rec.entity.name in self._worked_dxccs:
                        continue  # Land schon im Sack — kein DXCC-Wert
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    spot_cooldown[key] = now_t + 3600  # 1h pro call
                    band = spot.band or f"{spot.freq_hz / 1e6:.3f} MHz"
                    # v0.44.0 — KEIN Push mehr. Eine Headless-Box soll nicht
                    # pingen, sondern selbst handeln: der Picker verfolgt neue
                    # DXCC ohnehin autonom (Tier new_dxcc), und seit v0.44.0
                    # kaempft er dafuer sogar im Pile-Up. Spot wird nur noch
                    # geloggt (Forensik), nicht aufs Handy geschickt.
                    log.info("DX-Cluster: neues DXCC %s (%s) auf %s aktiv — "
                             "Picker verfolgt autonom, kein Push",
                             key, rec.entity.name, band)
            except Exception as exc:
                _log_loop_exc("dx-cluster-hint loop", exc)

    async def _persist_heard_reports(self, reports: list) -> None:
        """Empfangsberichte in die Datenbank schreiben — wer hat uns gehoert.

        Der Abruf laeuft ohnehin alle fuenfzehn Minuten, bisher landete aber
        nur die Menge der Rufzeichen im Arbeitsspeicher und war nach dem
        naechsten Durchgang weg. Die Tabelle ``psk_reporter_in`` gab es seit
        jeher, beschrieben hat sie niemand: Die Empfaenger-Ansicht *liest*
        aus ihr, gefuellt wurde sie nur vom Demo-Seed.

        Wozu die Historie: Die groesste offene Frage im Betrieb ist, warum
        rund zwei Drittel der eigenen Anrufe nie eine Antwort bekommen. Wer
        uns tatsaechlich hoert, ist die einzige direkte Evidenz dazu — und
        erst mit einer Historie laesst sich fragen, ob wir die Richtigen
        angerufen haben. Nebenbei traegt sie die Empfaenger-Ansicht, wenn
        pskreporter.info gerade nicht erreichbar ist.

        Fail-soft: Ein Schreibfehler darf den Abruf nicht kosten.
        """
        if not self.db_enabled or not reports:
            return
        try:
            from ..db import repository, session_scope
            async with session_scope() as s:
                for r in reports:
                    rx = (getattr(r, "rx_call", "") or "").upper()
                    ts = getattr(r, "received_at", None)
                    if not rx or ts is None:
                        continue
                    await repository.merge_heard_report(
                        s, ts=ts, rx_call=rx,
                        rx_grid=getattr(r, "rx_grid", None),
                        snr_db=getattr(r, "snr_db", None),
                        band=getattr(r, "band", None),
                    )
        except Exception as exc:
            log.debug("Empfangsberichte nicht gespeichert: %s", exc)

    def _psk_reciprocity_pause_reason(self) -> str | None:
        if not self.state_machine.ctx.auto_answer:
            return "hunt inactive"
        # 2026-09-10: "auto_cq aktiv" war frueher ein Pausengrund, weil CQ
        # und Hunting sich ausschlossen — wer CQ ruft, pickt niemanden und
        # braucht die Empfangsdaten nicht. Seit boot_mode "cq+hunt" laufen
        # beide gleichzeitig (das ist der Normalbetrieb der Station), und
        # damit pausierte die Abfrage dauerhaft: der Picker sah nie, wer uns
        # hoert, und das Schwach-Gate liess schwache Ziele grundsaetzlich
        # durchfallen, weil ihm die Bestaetigung fehlte. Auch der Rueckfall
        # der Empfaenger-Ansicht bei 503 lief ins Leere, weil der Cache leer
        # blieb. Der Schutz vor zu haeufigen Abfragen steckt im Intervall
        # (900 s), nicht in dieser Bedingung.
        if self._last_rig.freq_hz is None:
            return "rig not ready"
        if getattr(getattr(self, "decode_source", None), "metrics", None) is None:
            return "rx audio not wired"
        return None

    async def _psk_reciprocity_refresh_loop(self) -> None:
        """v0.10.0: Periodisch pskreporter.info abfragen — wer hat uns gehört?

        Befüllt ``self._psk_heard_us_cache`` mit normalisierten Calls aus
        den letzten ~1h Reception-Reports. Der Hunting-Picker liest das
        pro Slot in den ctx (siehe Z. 3170-ish) und nutzt die Tiers
        "marine_psk", "new_dxcc_psk", "psk_heard_us".

        Schedule: erstmal 60-300s nach Boot (PSK-Server etwas warmlaufen
        lassen + nicht zur selben Sekunde wie andere Pis anfragen),
        danach im konfigurierten Intervall (Default 600s = 10 min).
        Fehler werden geloggt + alter Cache behalten — Picker arbeitet
        weiter mit den letzten bekannten Spots (fail-open).
        """
        first_delay = 60.0 + random.uniform(0.0, 240.0)
        log.info(
            "psk-reciprocity: refresh-loop started, first fetch in %.1fs",
            first_delay,
        )
        try:
            await asyncio.sleep(first_delay)
            psk_client = self.integrations.psk_reporter
            if psk_client is None:
                log.info("psk-reciprocity: client not configured, exiting refresh loop")
                return
            log.info("psk-reciprocity: abgefragt wird das Rufzeichen, unter dem "
                     "diese Station sendet (derzeit %s)", self.effective_tx_call())
        except Exception as exc:
            log.error("psk-reciprocity: setup failed, refresh-loop dead: %s",
                      exc, exc_info=True)
            return
        # v0.23.2 — Rate-Limit-Schonung (Sebastian 2026-05-29, pskreporter
        # .info-Policy "max 1 Query / 5 min, sonst Block"):
        #   - EIN Call pro Zyklus (Rotation) statt alle im Burst. Bei 2
        #     Calls + 600s-Refresh = 1 Request / 10 min = 6/h, klar unter
        #     dem 12/h-Limit. Pro-Call-Sets werden ueber Zyklen gemerged.
        #   - Backoff bei wiederholten Fehlern (503): Intervall verdoppeln
        #     bis max 30 min — wenn pskreporter ueberlastet ist hauen wir
        #     nicht stur weiter drauf.
        per_call_heard: dict[tuple[str, str], set[str]] = {}
        per_call_snr: dict[tuple[str, str], dict[str, int]] = {}  # v0.64.0 telemetry
        consecutive_fail = 0
        paused_reason: str | None = None
        configured_interval = float(self.config.operating.psk_reciprocity_refresh_s)
        base_interval = max(900.0, configured_interval)
        if base_interval != configured_interval:
            log.info(
                "psk-reciprocity: refresh interval clamped %.0fs -> %.0fs "
                "for PSK Reporter rate-limit safety",
                configured_interval, base_interval,
            )
        while True:
            try:
                # Sebastian 2026-06-02 — Client pro Zyklus frisch lesen, damit
                # ein Config-Save (neue PSK-Creds/Call/Upload-Settings → der
                # Orchestrator baut psk_reporter in _init_integrations neu)
                # ohne Service-Restart greift. Der Loop hielt sonst die alte
                # Referenz bis zum Neustart fest (gleiche Bugklasse wie
                # Blitzortung/DX-Cluster, hier nur Latenz statt Leak).
                psk_client = self.integrations.psk_reporter
                if psk_client is None:
                    await asyncio.sleep(base_interval)
                    continue
                pause_reason = self._psk_reciprocity_pause_reason()
                if pause_reason is not None:
                    if pause_reason != paused_reason:
                        log.info("psk-reciprocity: paused (%s)", pause_reason)
                        paused_reason = pause_reason
                    await asyncio.sleep(
                        base_interval + random.uniform(0.0, min(60.0, base_interval * 0.1))
                    )
                    continue
                if paused_reason is not None:
                    log.info("psk-reciprocity: resumed")
                    paused_reason = None
                # Nur das Rufzeichen, unter dem DIESE Station gerade sendet.
                # Bis 2026-11-14 wurde reihum jeder Operator abgefragt, der
                # QSOs in der lokalen Datenbank hat, und alle Hoerer wurden
                # vereinigt. Seit es zwei Stationen gibt, mischte das die
                # Hoerer der anderen Station (andere Antenne, anderer Ort) in
                # den PSK-Beleg, ins Hoerprofil und in die Messreihen, und das
                # eigene Rufzeichen kam nur noch halb so oft an die Reihe.
                call = self.effective_tx_call()
                if call:
                    mode = str(self.config.operating.mode or "FT8").upper()
                    cache_key = (call, mode)
                    try:
                        reports = await psk_client.who_heard_me(call, hours=1, mode=mode)
                        per_call_heard[cache_key] = {
                            r.rx_call.upper() for r in reports if r.rx_call
                        }
                        # v0.64.0 — bester (hoechster) SNR den ein RX uns gab.
                        snr_map: dict[str, int] = {}
                        for r in reports:
                            if r.rx_call and r.snr_db is not None:
                                k = r.rx_call.upper()
                                if k not in snr_map or r.snr_db > snr_map[k]:
                                    snr_map[k] = int(r.snr_db)
                        per_call_snr[cache_key] = snr_map
                        await self._persist_heard_reports(reports)
                        consecutive_fail = 0
                        self._psk_last_refresh_ok = True
                    except Exception as exc:
                        consecutive_fail += 1
                        self._psk_last_refresh_ok = False
                        log.warning(
                            "psk-reciprocity: fetch failed for %s/%s: %r (fail #%d)",
                            call, mode, exc, consecutive_fail,
                        )
                    # Merge aller pro-Call gecachten Sets → Picker liest atomar
                    merged: set[str] = set()
                    for (_call, cached_mode), s in per_call_heard.items():
                        if cached_mode == mode and _call == call:
                            merged |= s
                    self._psk_heard_us_cache = merged
                    self._persist_psk_cache(merged, mode)
                    # 2026-09-06: Wer uns hoert, ist ein Kandidat fuer den
                    # Hint-Pass des Decoders (marginale Decodes werden gegen
                    # bekannte Calls validiert). Kleine Zahl, kein Flooding
                    # der 256er Ringtabelle.
                    try:
                        from ..decode.ft8_native import lib as _ft8_lib
                        for c in list(merged)[:64]:
                            if c and 3 <= len(c) <= 13:
                                _ft8_lib.ft8_shim_hash_table_save(c.encode("ascii"), 0)
                    except Exception:
                        pass
                    # v0.64.0 — SNR-Merge (bester Wert ueber alle Op-Calls).
                    merged_snr: dict[str, int] = {}
                    for (_call, cached_mode), sm in per_call_snr.items():
                        if cached_mode != mode or _call != call:
                            continue
                        for k, v in sm.items():
                            if k not in merged_snr or v > merged_snr[k]:
                                merged_snr[k] = v
                    self._psk_snr_cache = merged_snr
                    self._psk_last_refresh_at = time.time()
                    log.info(
                        "psk-reciprocity: %s/%s → %d unique total "
                        "(über %d mode-matching Call-Set(s))",
                        call, mode, len(merged),
                        sum(1 for _, m in per_call_heard if m == mode),
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("psk-reciprocity refresh-loop hiccup: %s", exc)
                self._psk_last_refresh_ok = False
            # Backoff bei pskreporter-Fehlern (503/Rate-Limit/Netz)
            interval = base_interval
            if consecutive_fail > 0:
                interval = min(1800.0, base_interval * (2 ** min(consecutive_fail, 4)))
            await asyncio.sleep(interval + random.uniform(0.0, min(60.0, interval * 0.1)))

    async def _solar_refresh_loop(self) -> None:
        """v0.14.0 — Periodischer hamqsl-Refresh fuer Band-Conditions.

        hamqsl.com stempelt seine Daten stuendlich — nachgemessen am
        2026-09-12 (03:28 → 04:28 GMT). Der fruehere Halbstundentakt holte
        also zweimal je Stunde dieselben Zahlen; der Wert stand ohnehin nur
        im `band_open`-Tier und in der Anzeige.
        """
        await asyncio.sleep(5)  # Boot-grace
        while True:
            try:
                hamqsl = self.integrations.hamqsl
                if hamqsl is None or not hamqsl.enabled:
                    await asyncio.sleep(3600)
                    continue
                sd = await hamqsl.solar()
                if sd is not None:
                    self._band_conditions_day = dict(sd.band_conditions_day or {})
                    self._band_conditions_night = dict(sd.band_conditions_night or {})
                    self._solar_last_refresh_at = time.time()
                    await self._persist_solar(sd)
                    log.info(
                        "solar-refresh: %d day-conditions, %d night-conditions"
                        " (SFI %s, K %s, A %s)",
                        len(self._band_conditions_day),
                        len(self._band_conditions_night),
                        getattr(sd, "sfi", None), getattr(sd, "k_index", None),
                        getattr(sd, "a_index", None),
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("solar-refresh hiccup: %s", exc)
            await asyncio.sleep(3600)

    async def _persist_solar(self, sd) -> None:
        """Die Ausbreitungsbedingungen in die Historie schreiben.

        Sie wurden seit jeher abgerufen und nur angezeigt — weder
        gespeichert noch von der Zielauswahl gelesen. Der K-Index misst
        geomagnetische Stoerungen, die besonders Nordpolarpfade treffen,
        also genau die Nordamerika-Verbindungen mit ihren 3,7 %
        Abschlussquote. Ohne Historie bleibt der Zusammenhang Spekulation.

        Alle dreissig Minuten ein Eintrag; die Werte selbst aendern sich
        ohnehin nur stuendlich.
        """
        # Seit 2026-11-27 nicht mehr geschrieben: nach 46 Tagen ueber dem
        # Lesetermin kein Zusammenhang mit Empfangsberichten oder Decodes,
        # Frage verworfen (analyse/messplan.py "sonnenindizes").
        if self._MESSREIHE_SONNE_AUS or not self.db_enabled or sd is None:
            return
        try:
            from ..db.models import SolarLog
            async with session_scope() as s:
                s.add(SolarLog(
                    ts=datetime.now(UTC),
                    sfi=getattr(sd, "sfi", None),
                    a_index=getattr(sd, "a_index", None),
                    k_index=getattr(sd, "k_index", None),
                    sunspots=getattr(sd, "sunspots", None),
                    aurora=getattr(sd, "aurora", None),
                    x_ray=getattr(sd, "x_ray", None),
                ))
        except Exception as exc:
            log.debug("Sonnendaten nicht gespeichert: %s", exc)

    # Referenzrichtungen fuer die Ausbreitungsvorhersage. Bewusst eine
    # Handvoll statt je Anruf: Der Dienst wird kostenlos betrieben.
    #
    # Diese acht decken die Kontinente ab — gut fuer die Frage "wohin
    # kommen wir ueberhaupt durch". Fuer die andere Frage, wie weit FT8
    # ueber die vorhergesagte MUF traegt, taugen sie schlecht: Sie zeigen
    # dorthin, wo wir selten gehoert werden. Von 6026 Empfangsberichten
    # liessen sich am 2026-09-12 nur 636 einer Vorhersage zuordnen, weil
    # die restlichen aus Feldern kamen, die hier nicht vorkommen (JN, JO,
    # KP, KN, IM, IN, JP — zusammen ueber die Haelfte aller Berichte).
    # Deshalb kommen unten die tatsaechlichen Empfangsfelder dazu.
    _PFAD_REFERENZEN: typing.ClassVar[tuple[tuple[str, str], ...]] = (
        ("EU-West",   "IO91"),   # London
        ("EU-Ost",    "KO85"),   # Moskau
        ("NA-Ost",    "FN20"),   # Washington
        ("NA-West",   "DM12"),   # Los Angeles
        ("SA",        "GG66"),   # Sao Paulo
        ("AS-Ost",    "PM95"),   # Tokio
        ("AF",        "KG33"),   # Nairobi
        ("OC",        "QF56"),   # Sydney
    )

    # So viele der haeufigsten Empfangsfelder kommen zusaetzlich dran.
    # Zehn Felder deckten am 2026-09-12 achtzig Prozent aller Berichte ab.
    # Gemessen am 2026-09-21 reichte das nicht: nur 75 % der Berichte
    # liessen sich einer Vorhersage zuordnen, die Auswertung verlangt 80 %.
    # Sechzehn Felder decken 91 % ab (FN, KP, JO, JN, JP, EM, KM, JM …).
    # Mit den acht festen Richtungen sind das hoechstens 24 Abfragen je
    # Lauf, bei 5 s Abstand gut zwei Minuten. prop.kc2g.com nennt keine
    # Grenze fuer den Abruf (Stand 2026-09-21); die Karte selbst entsteht
    # alle 15 Minuten, oefter als ihr Takt zu fragen brachte nichts.
    _PFAD_EMPFANGSFELDER_MAX: typing.ClassVar[int] = 16

    async def _haeufigste_empfangsfelder(self) -> list[str]:
        """Die Grid-Felder, aus denen uns zuletzt am meisten gehoert haben.

        Gibt Mittelfelder wie "JN55" zurueck — der Vorhersagedienst braucht
        einen konkreten Locator, das Feld allein reicht ihm nicht. Genommen
        wird der jeweils haeufigste echte Locator aus dem Feld, damit der
        Punkt tatsaechlich dort liegt, wo jemand zuhoert, statt in der
        Feldmitte im Meer.
        """
        from sqlalchemy import func, select

        from ..db import session_scope
        from ..db.models import PskReporterIn
        try:
            async with session_scope() as s:
                rows = (await s.execute(
                    select(PskReporterIn.rx_grid, func.count().label("n"))
                    .where(PskReporterIn.rx_grid.isnot(None))
                    .group_by(PskReporterIn.rx_grid)
                    .order_by(func.count().desc())
                    # Hoch genug, dass die Feldsummen nicht an der Grenze
                    # abgeschnitten werden — es geht um die Summe je Feld,
                    # nicht um die Spitzenreiter.
                    .limit(5000)
                )).all()
        except Exception as exc:
            log.debug("Empfangsfelder nicht ermittelbar: %s", exc)
            return []
        # Erst die Felder nach ihrer GESAMTZAHL ordnen, dann je Feld den
        # haeufigsten Locator nehmen. Nach der Locator-Haeufigkeit allein zu
        # sortieren waere falsch: Ein Feld mit vielen verschiedenen Zuhoerern
        # faellt dann hinter eines mit einer einzelnen fleissigen Station
        # zurueck. Am 2026-09-12 rutschte so IP62 in die Liste, waehrend JP
        # herausfiel — obwohl JP fast doppelt so viele Berichte hatte.
        summe: dict[str, int] = {}
        beste: dict[str, tuple[int, str]] = {}
        for grid, n in rows:
            g = (grid or "").strip().upper()
            if len(g) < 4:
                continue
            feld, locator = g[:2], g[:4]
            summe[feld] = summe.get(feld, 0) + int(n)
            if int(n) > beste.get(feld, (0, ""))[0]:
                beste[feld] = (int(n), locator)
        reihenfolge = sorted(summe, key=lambda f: -summe[f])
        return [beste[f][1] for f in reihenfolge[:self._PFAD_EMPFANGSFELDER_MAX]]

    async def _pfad_vorhersage_loop(self) -> None:
        """MUF und LUF fuer ein paar Referenzrichtungen mitschreiben.

        Die Frage dahinter: Zwei Drittel unserer Anrufe bekommen nie eine
        Antwort. Ob das an der Ausbreitung liegt, laesst sich ohne
        Vorhersagedaten nicht pruefen — die Zahl der Decodes misst nur, wer
        *uns* erreicht, nicht ob *wir* ankommen.

        **Kein Gate, nur Beobachtung.** Die klassische MUF ist fuer FT8 zu
        konservativ: Sie ist fuer SSB-taugliche Signalstaerken definiert,
        FT8 arbeitet rund 20 dB darunter. Eine Stichprobe am 12.9. zeigte
        fuer *jede* Richtung "20 m geschlossen" — auch fuer Pfade, auf
        denen wir gerade QSOs fuhren. Gespeichert wird sie, um genau das zu
        kalibrieren: Bei welchem Verhaeltnis von Arbeitsfrequenz zu MUF lag
        unsere Erfolgsquote wo?

        **Abrufrhythmus am Dienst ausgerichtet, nicht geraten.** Die
        Vorhersage wird stuendlich gerechnet: ``latest_run.json`` nennt
        eine ``run_id``; eine neue Karte entsteht alle 15 Minuten
        (prop.kc2g.com/about, Stand 2026-09-21). Fuer die Auswertung
        genuegt ein Wert je Stunde und Richtung.

        Deshalb wird zuerst die ``run_id`` geholt (eine kleine Abfrage) und
        nur bei einem neuen Lauf werden die Richtungen abgefragt. Im
        Normalfall sind das acht Abfragen je Stunde statt zweiunddreissig.
        Faellt der Dienst aus, faellt nur diese Beobachtung aus.
        """
        mein_grid = (self.aktueller_locator()
                     or self.state_machine.ctx.my_grid or "")[:6]
        if not mein_grid:
            log.info("Pfad-Vorhersage: kein eigener Locator — Schleife endet")
            return
        await asyncio.sleep(120)          # Boot-Schonfrist
        letzter_lauf: int | None = None
        letzte_runde = 0.0
        while True:
            try:
                lauf = await asyncio.to_thread(self._hole_lauf_id)
                # Gemessen am 2026-09-21: Der Dienst rechnet alle 15 Minuten
                # eine neue Karte, nicht stuendlich wie der Kommentar oben
                # annahm. Mit 21 Richtungen waren das rund 1900 Abrufe am Tag
                # bei einem kostenlos betriebenen Dienst — fuer Zahlen, die
                # die Auswertung einmal in der Woche liest. Eine Runde je
                # Stunde genuegt dafuer und macht daraus rund 500.
                faellig = time.monotonic() - letzte_runde >= 3300
                if lauf is not None and lauf != letzter_lauf and faellig:
                    letzter_lauf = lauf
                    letzte_runde = time.monotonic()
                    ziele = [z for _n, z in self._PFAD_REFERENZEN]
                    # Dazu die Felder, aus denen uns wirklich jemand hoert —
                    # ohne sie bleibt der groesste Teil der Empfangsberichte
                    # ohne Vorhersage und damit fuer die Auswertung verloren.
                    for z in await self._haeufigste_empfangsfelder():
                        if z not in ziele:
                            ziele.append(z)
                    for ziel in ziele:
                        werte = await asyncio.to_thread(
                            self._hole_pfad_vorhersage, mein_grid, ziel
                        )
                        if werte:
                            await self._persist_pfad(ziel, werte)
                        await asyncio.sleep(5)
                    log.info("Pfad-Vorhersage: Lauf %d fuer %d Richtungen geholt",
                             lauf, len(ziele))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _log_loop_exc("pfad-vorhersage loop", exc)
            # Alle zehn Minuten nachsehen, ob ein neuer Lauf vorliegt —
            # die Abfrage selbst ist winzig, die acht Richtungen folgen
            # nur, wenn es wirklich etwas Neues gibt.
            await asyncio.sleep(600)

    @staticmethod
    def _hole_lauf_id() -> int | None:
        """Die Kennung des letzten Vorhersagelaufs — eine winzige Abfrage.

        Sie entscheidet, ob sich die acht Richtungsabfragen ueberhaupt
        lohnen: Die Vorhersage wird stuendlich gerechnet, und derselbe Lauf
        liefert immer dieselben Zahlen.
        """
        import json as _json
        import urllib.request
        try:
            req = urllib.request.Request(
                "https://prop.kc2g.com/api/latest_run.json",
                headers={"User-Agent": "ft8-raspi (Amateurfunk, DK9XR)"},
            )
            with urllib.request.urlopen(req, timeout=15) as r:
                return int(_json.loads(r.read()).get("run_id"))
        except Exception:
            return None

    @staticmethod
    def _hole_pfad_vorhersage(von_grid: str, nach_grid: str) -> dict | None:
        """Eine Abfrage bei prop.kc2g.com — blockierend, laeuft im Thread."""
        import json as _json
        import urllib.parse
        import urllib.request
        p = urllib.parse.urlencode(
            {"from_grid": von_grid, "to_grid": nach_grid, "path": "both"}
        )
        url = f"https://prop.kc2g.com/api/ptp.json?{p}"
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "ft8-raspi (Amateurfunk, DK9XR)"}
            )
            with urllib.request.urlopen(req, timeout=20) as r:
                daten = _json.loads(r.read())
            if isinstance(daten, list) and daten:
                return daten[0].get("metrics") or None
        except Exception:
            return None
        return None

    async def _persist_pfad(self, ziel_grid: str, metriken: dict) -> None:
        if not self.db_enabled:
            return
        try:
            from ..db.models import PathPrediction
            async with session_scope() as s:
                s.add(PathPrediction(
                    ts=datetime.now(UTC), ziel_grid=ziel_grid,
                    muf_sp=metriken.get("muf_sp"), muf_lp=metriken.get("muf_lp"),
                    luf_sp=metriken.get("luf_sp"), luf_lp=metriken.get("luf_lp"),
                ))
        except Exception as exc:
            log.debug("Pfad-Vorhersage nicht gespeichert: %s", exc)

    async def _blitzortung_ws_loop(self) -> None:
        """v0.13.0: Liest den Blitzortung.org Live-WS und ingestiert Strikes
        in den ``BlitzortungClient``-Ringbuffer.

        Bewusst KEIN try/except am aeusseren Rand — der Generator selbst
        haelt sich am Leben (Reconnect-Loop intern). Wenn dieser Task
        stirbt, ist der Storm-Watchdog blind — das wollen wir in den Logs
        sehen.
        """
        from ..integrations.blitzortung_ws import stream_strikes
        bz = self.integrations.blitzortung
        if bz is None:
            return
        log.info("blitzortung: ws-reader started")
        async for strike in stream_strikes():
            bz.ingest(strike)

    async def _blitzortung_watchdog_loop(self) -> None:
        """v0.13.0: pollt is_storm_nearby alle 60s und schickt ntfy-Push
        wenn ein Strike innerhalb von ``alarm_radius_km`` liegt.

        Throttle: maximal 1 Push pro 15 min — ausser das Gewitter ist
        deutlich naeher gerueckt (>= 5 km Annaeherung), dann darf re-pushed
        werden ("Sturm kommt naeher").

        Schedule: erst 30 s nach Boot starten damit der WS-Reader etwas
        Daten sammeln kann + GPS warm wird.
        """
        log.info("blitzortung: watchdog started, first check in 30s")
        await asyncio.sleep(30)
        bz = self.integrations.blitzortung
        if bz is None:
            return
        while True:
            try:
                self._blitzortung_check_and_alert(bz)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("blitzortung watchdog hiccup: %s", exc)
            await asyncio.sleep(60)

    # Push-Throttle: 15 min Fenster. Frueher re-push nur wenn Strike um
    # mindestens 5 km naeher gerueckt ist.
    _STORM_THROTTLE_S = 15 * 60   # (nicht mehr fuer Wiederholungen genutzt, s. _blitzortung_check_and_alert)
    _STORM_CLOSER_KM = 5.0
    _STORM_MIN_GAP_S = 5 * 60     # Mindestabstand zwischen zwei Pushes

    def _blitzortung_check_and_alert(self, bz) -> None:
        """Ein-Tick-Check des Storm-Watchdogs. Ausgelagert damit's testbar
        ist ohne den ganzen 60-s-Loop zu fahren.

        2026-09-07 (Sebastian: "geht mir auf den Sack"): Push nur, wenn das
        Gewitter in den Radius EINTRITT oder sich danach deutlich weiter
        naehert (>= _STORM_CLOSER_KM dichter als zuletzt gemeldet UND
        gegenueber dem letzten Tick naeher). Kein Wiederholungs-Push mehr
        fuer eine Front, die in derselben Entfernung steht oder abzieht.
        Verlaesst das Gewitter den Radius, meldet ein erneutes Eintreten
        wieder.
        """
        if not bz.enabled:
            return
        gps = self.gps.snapshot
        if gps.lat is None or gps.lon is None:
            # Ohne GPS kein Distance-Check moeglich. Auch nicht meckern —
            # GPS-Loss hat eigenen Pfad.
            return
        here = (gps.lat, gps.lon)
        nearest_km = bz.nearest_strike_km(here)
        prev_km = getattr(self, "_storm_prev_km", None)
        if nearest_km is None or nearest_km > bz.alarm_radius_km:
            # draussen: Episode beenden, naechstes Eintreten meldet wieder
            self._last_storm_alert_km = None
            self._storm_prev_km = nearest_km
            return
        last = self._last_storm_alert_km
        entering = last is None
        approaching = prev_km is None or prev_km > bz.alarm_radius_km or nearest_km < prev_km - 0.5
        closer_than_reported = last is not None and nearest_km <= last - self._STORM_CLOSER_KM
        self._storm_prev_km = nearest_km
        if not ((entering and approaching) or (closer_than_reported and approaching)):
            return
        now = time.time()
        if now - self._last_storm_alert_at < self._STORM_MIN_GAP_S:
            return
        ntfy = self.integrations.ntfy
        if ntfy is None or not ntfy.enabled:
            return
        km = int(round(nearest_km))
        msg = _t("push.storm_msg", km=km, radius=bz.alarm_radius_km) if entering else _t("push.storm_closer", km=km)
        log.warning("blitzortung: storm alert — %s", msg)
        # Fire-and-forget — Push darf nicht den Watchdog blockieren.
        asyncio.create_task(ntfy.notify(
            message=msg,
            title=_t("push.storm_title"),
            priority="high",
            tags=["thunder_cloud", "warning"],
        ))
        self._last_storm_alert_at = now
        self._last_storm_alert_km = nearest_km

    def _qrz_historie_anwenden(self, eintraege) -> tuple[int, set[str]]:
        """(Rufzeichen, Band, Feld) aus dem QRZ-Logbuch in die Worked-Sets uebernehmen."""
        added_calls = 0
        added_dxccs: set[str] = set()
        for call, band, grid in eintraege:
            if not call:
                continue
            if call not in self._worked_calls:
                self._worked_calls.add(call)
                added_calls += 1
            # DXCC immer selbst ueber cty.dat, damit es zur
            # Live-Klassifikation passt.
            if self.integrations.cty is not None:
                ctyrec = self.integrations.cty.lookup(call)
                if ctyrec is not None:
                    country = ctyrec.entity.name
                    if country not in self._worked_dxccs:
                        self._worked_dxccs.add(country)
                        added_dxccs.add(country)
                    # Die Band-Kombination auch dann, wenn das Land schon
                    # gearbeitet ist (jetzt vielleicht auf neuem Band).
                    if band:
                        self._worked_dxcc_band.add((country, band))
            if len(grid) >= 4:
                g4 = grid[:4]
                self._worked_grids.add(g4)
                if band:
                    self._worked_grid_band.add((g4, band))
        return added_calls, added_dxccs

    def _qrz_historie_pfad(self) -> Path:
        """Je Operator eine Datei neben runtime_state.json."""
        call = re.sub(r"[^A-Z0-9]", "_", self.config.operator.callsign.upper())
        return self._runtime_state_path.with_name(f"qrz_historie_{call}.json")

    def _qrz_historie_speichern(self, eintraege) -> None:
        """Das Ergebnis des Abgleichs auf die Platte legen.

        Bis 2026-11-14 lag es nur im Arbeitsspeicher. Der Zeitpunkt des
        letzten Abgleichs ueberlebte den Neustart, die Daten nicht: Nach
        jedem Self-Update fehlte der Station bis zu 24 Stunden lang alles,
        was nicht in ihrer eigenen Datenbank steht. Am 14.11. zaehlte die
        Station nach zwei Neustarts 1614 gearbeitete Rufzeichen statt 7349,
        rief laengst Gearbeitete als neu an und meldete alte Laender als
        neues DXCC.
        """
        if not self.db_enabled:
            return
        pfad = self._qrz_historie_pfad()
        try:
            tmp = pfad.with_name(pfad.name + ".tmp")
            tmp.write_text(json.dumps([list(e) for e in eintraege],
                                      separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, pfad)
        except OSError as exc:
            log.warning("QRZ-Historie nicht gespeichert (%s): %s", pfad, exc)

    def _qrz_historie_laden(self) -> None:
        """Den letzten Abgleich des aktiven Operators zurueckholen (Start, Operatorwechsel)."""
        if not self.db_enabled:
            return
        try:
            pfad = self._qrz_historie_pfad()
            if not pfad.is_file():
                return
            eintraege = [tuple(e) for e in json.loads(pfad.read_text(encoding="utf-8"))
                         if isinstance(e, list) and len(e) == 3]
        except (OSError, ValueError) as exc:
            log.warning("QRZ-Historie nicht lesbar: %s", exc)
            return
        added_calls, added_dxccs = self._qrz_historie_anwenden(eintraege)
        log.info("QRZ-Historie vom letzten Abgleich: %d Eintraege, +%d Rufzeichen, "
                 "+%d DXCC (gesamt %d Rufzeichen / %d DXCC)",
                 len(eintraege), added_calls, len(added_dxccs),
                 len(self._worked_calls), len(self._worked_dxccs))

    async def _qrz_logbook_sync_loop(self) -> None:
        """Holt Dads komplettes QRZ-Logbook und füllt die Worked-Sets.

        Wirkung: das "noch nie gearbeitet"-Filter im Hunting-Picker
        wird akkurat — wir wissen jetzt nicht nur was DIESER Pi seit
        Boot gemacht hat, sondern auch Dads Lifetime-Historie. Stand-
        Mai-2026 sind das vermutlich tausende QSOs.

        Schedule: alle 24 h, der Zeitpunkt des letzten Laufs ueberlebt
        einen Neustart.

        Das tat er bis 2026-09-12 nicht, und weil die Station im Mittel
        alle gut siebzig Minuten neu startet (Self-Update), lief der
        Abgleich **einundachtzigmal in 48 Stunden statt zweimal** — jedes
        Mal rund 8400 Datensaetze von qrz.com. Tatsaechlich geaendert
        hatten sich in zwei Stunden vier Eintraege. Das ist erhebliche
        Last fuer einen fremden Dienst, und sie war unbeabsichtigt.

        Bei Fehler 5-min-Backoff.
        """
        from ..integrations import qrz_logbook as _qrzlog
        # Erste Sync ein Minütchen nach Boot — gibt Netzwerk + chrony
        # Zeit sauber zu landen.
        await asyncio.sleep(60.0)
        rest = self._qrz_sync_abstand_s - (time.time() - self._qrz_sync_at)
        if self._qrz_sync_at > 0 and rest > 0:
            log.info("QRZ-Logbuchabgleich: letzter Lauf vor %.1f h, naechster "
                     "in %.1f h", (time.time() - self._qrz_sync_at) / 3600, rest / 3600)
            await asyncio.sleep(rest)
        auth_failures = 0
        while True:
            # Audit H2: Key PRO ZYKLUS lesen, nicht einmal vor der Schleife.
            # Der Wert spiegelt den aktiven Operator; nach einem Wechsel
            # zog der Loop sonst 24 h lang das Logbuch des falschen.
            api_key = self.config.integrations.qrz.logbook_api_key
            if not api_key:
                await asyncio.sleep(300.0)
                continue
            try:
                log.info("QRZ logbook sync starting…")
                # Mit hartem Timeout damit ein hängender QRZ-Server
                # uns nicht endlos im await-State festhält.
                records = await asyncio.wait_for(
                    _qrzlog.fetch_log_adif(api_key, timeout=90.0),
                    timeout=120.0,
                )
                if self.config.integrations.qrz.logbook_api_key != api_key:
                    # Operator-Wechsel waehrend des Fetches: die Daten
                    # gehoeren zum alten Konto und wuerden die frisch
                    # geleerten Worked-Sets des neuen kontaminieren.
                    log.info("QRZ logbook sync: Key hat sich waehrend des Fetches "
                             "geaendert — Ergebnis verworfen")
                    continue
                auth_failures = 0
                eintraege = sorted({
                    (rec.get("call", "").upper().strip(),
                     rec.get("band", "").lower().strip(),
                     rec.get("gridsquare", "").upper().strip()[:4])
                    for rec in records if rec.get("call", "").strip()
                })
                added_calls, added_dxccs = self._qrz_historie_anwenden(eintraege)
                self._qrz_historie_speichern(eintraege)
                log.info(
                    "QRZ logbook sync done: %d records, +%d new calls, "
                    "+%d new DXCCs (total worked: %d calls / %d DXCCs)",
                    len(records), added_calls, len(added_dxccs),
                    len(self._worked_calls), len(self._worked_dxccs),
                )
                self._qrz_sync_at = time.time()
                self._maybe_persist_runtime_state(force=True)
            except _qrzlog.QrzLogbookError as exc:
                # Audit H2: ein dauerhafter Auth-Fehler (falscher/abgelaufener
                # Key) aendert sich nicht durch Retry alle 5 min. Nach dem
                # dritten Mal 1 h Backoff + einmal ein Push, statt endlos
                # QRZ zu belaestigen und das Log zu fluten.
                auth_failures += 1
                if auth_failures >= 3:
                    log.error("QRZ logbook sync: %d× abgelehnt (%s) — 1 h Pause",
                              auth_failures, exc)
                    if auth_failures == 3:
                        await self._note_drain_outcome("QRZ-Sync", exc)
                    await asyncio.sleep(3600.0)
                else:
                    log.warning("QRZ logbook sync rejected: %s", exc)
                    await asyncio.sleep(300.0)
                continue
            except Exception as exc:
                log.warning("QRZ logbook sync hiccup: %s — retry 5 min",
                            exc)
                await asyncio.sleep(300.0)
                continue
            # Erfolgreicher Sync — 24 h warten bis zum nächsten
            await asyncio.sleep(86400.0)

    def _starte_logbuch_uploads_falls_noetig(self) -> None:
        """QRZ und Club Log laden die QSOs aller eingerichteten Profile."""
        if not self.db_enabled or self.config.demo_mode:
            return

        laufend = {t.get_name() for t in self._bg_tasks if not t.done()}
        qrz_eingerichtet = self.config.integrations.qrz.logbook_auto_upload and any(
            op.qrz_logbook_api_key or any(op.qrz_logbooks.values())
            for op in self.config.operators
        )
        if qrz_eingerichtet and "qrz-logbook-drain" not in laufend:
            self._spawn(self._qrz_logbook_drain_loop(), name="qrz-logbook-drain")

        clublog_eingerichtet = any(
            op.clublog_email and op.clublog_app_password and op.clublog_api_key
            for op in self.config.operators
        )
        if clublog_eingerichtet and "clublog-drain" not in laufend:
            self._spawn(self._clublog_drain_loop(), name="clublog-drain")

    async def _qrz_logbook_drain_loop(self) -> None:
        """Drain unuploaded QSOs to QRZ Logbook in the background.

        Designed for offline-tolerance: when Dad is on vacation with
        flaky 4G, the appliance just keeps logging locally; whenever
        connectivity returns we catch up the queue. Order-stable
        (oldest QSOs first), exponential backoff per row via
        qrz_upload_attempts.
        """
        if self.config.demo_mode:
            log.info("demo_mode — QRZ-Upload deaktiviert (kein echtes Logbuch anfassen)")
            return
        from datetime import UTC, datetime
        from httpx import HTTPStatusError, TransportError
        from sqlalchemy import select
        from ..db import session_scope
        from ..db.models import Qso
        from ..integrations.qrz_logbook import QrzLogbookError, upload_qso

        # (Key + Heimat-Call werden pro QSO aus dem Owner-Profil abgeleitet,
        # siehe Schleife unten — kein Loop-weiter Singleton mehr seit v0.28.0.)
        interval_s = 300.0  # 5 min between sweeps — chatty enough, gentle on QRZ
        log.info("QRZ logbook drain loop active (interval=%.0fs)", interval_s)

        while True:
            try:
                async with session_scope() as s:
                    # Pending = not yet uploaded AND either never tried,
                    # or last try is longer ago than the back-off (the
                    # back-off grows with attempts: 5min, 15min, 1h, ...).
                    now = datetime.now(UTC)
                    # Gedeckelt wird die Zahl der tatsaechlichen Upload-
                    # Versuche pro Sweep (siehe attempted), NICHT die Query.
                    # Vorher schnitt .limit(20) ab, bevor gefiltert wurde:
                    # QSOs ohne passenden Logbook-Key werden nur
                    # uebersprungen, ohne ihren Attempt-Zaehler zu erhoehen,
                    # und blieben damit dauerhaft in den ersten 20 Zeilen.
                    # 20 solcher Rows haben den QRZ-Upload aller
                    # nachfolgenden QSOs permanent blockiert — ohne Fehler,
                    # ohne Alarm. Der ClubLog-Drain laedt die Pending-Menge
                    # ebenfalls ungedeckelt.
                    rows = list(
                        (await s.execute(
                            select(Qso)
                            .where(Qso.qrz_uploaded == False)  # noqa: E712
                            .order_by(Qso.qso_start.asc())
                        )).scalars()
                    )
                    await s.commit()  # Close the read transaction before network I/O.
                    attempted = 0
                    ohne_qrz: dict[tuple[str, str], int] = {}
                    for qso in rows:
                        if attempted >= 20:
                            break
                        backoff_s = min(3600.0, 300.0 * (2 ** min(qso.qrz_upload_attempts, 8)))
                        last_qrz = _as_utc(qso.qrz_last_attempt_at)
                        if last_qrz is not None and (now - last_qrz).total_seconds() < backoff_s:
                            continue
                        # v0.28.0 — Key + Heimat-Call aus dem OWNER-Profil
                        # ableiten und den Logbook-Key am On-Air-Call
                        # (station_callsign) ausrichten: DO3XR/AM landet im
                        # /AM-Logbuch, 9A/DO3XR im 9A-Logbuch. Ohne passenden
                        # Key kein Upload-Versuch (bleibt pending; Pre-Flight
                        # warnt) statt ihn falsch ins Heimat-Logbuch zu kippen.
                        owner = self._operator_for_qso(qso)
                        if owner is not None and self._konto_ruht("QRZ", owner.callsign):
                            continue
                        if owner is None:
                            # Audit K4: kein Profil zu diesem user_callsign
                            # (geloescht oder leer). Liegen lassen statt
                            # unter dem aktiven Konto hochzuladen. Einmal
                            # pro Callsign loggen, sonst Log-Spam pro Sweep.
                            uc = getattr(qso, "user_callsign", None) or "<leer>"
                            if uc not in self._orphan_upload_warned:
                                self._orphan_upload_warned.add(uc)
                                log.warning(
                                    "QRZ: QSO %s gehoert zu %s — kein Operator-Profil, "
                                    "kein Upload (Profil neu anlegen, dann laeuft es nach)",
                                    qso.call, uc,
                                )
                            continue
                        qso_key = owner.qrz_key_for(qso.station_callsign)
                        if not qso_key:
                            # v0.168.0 — Variante ohne eigenes Logbuch:
                            # liegen lassen und melden. Bis v0.167 gab
                            # qrz_key_for hier den Heimat-Key zurueck, und
                            # das QSO landete im falschen Logbuch.
                            if (owner.qrz_logbook_api_key
                                    and not owner.ist_heimatruf(qso.station_callsign)):
                                schluessel = (owner.callsign,
                                              qso.station_callsign.upper().strip())
                                ohne_qrz[schluessel] = ohne_qrz.get(schluessel, 0) + 1
                            continue
                        attempted += 1
                        qso.qrz_upload_attempts += 1
                        qso.qrz_last_attempt_at = now
                        try:
                            result = await upload_qso(qso_key, owner.callsign, qso)
                        except (QrzLogbookError, HTTPStatusError) as exc:
                            if self._upload_reject_ist_dupe(str(exc)):
                                log.info("QRZ: %s liegt dort bereits — erledigt",
                                         qso.call)
                                qso.qrz_uploaded = True
                            elif self._upload_reject_ist_konto(str(exc)):
                                qso.qrz_upload_attempts -= 1      # kein Versuch
                                self._melde_konto_fehler("QRZ", owner.callsign, str(exc))
                            elif qso.qrz_upload_attempts == self._UPLOAD_MAX_ATTEMPTS:
                                log.error("QRZ: %s bleibt nach %d Versuchen offen (%s)",
                                          qso.call, qso.qrz_upload_attempts, exc)
                                self._alert_upload_giveup("QRZ", qso.call)
                            else:
                                log.info("QRZ deferred for %s: %s (Versuch %d)",
                                         qso.call, exc, qso.qrz_upload_attempts)
                        except TransportError as exc:
                            qso.qrz_upload_attempts -= 1
                            log.info("QRZ network unavailable for %s: %s", qso.call, exc)
                        except Exception as exc:
                            log.info("QRZ upload deferred for %s: %s", qso.call, exc)
                        else:
                            qso.qrz_uploaded = True
                            qso.qrz_logbook_id = result.logbook_id
                            log.info("QRZ uploaded QSO %s (logid=%s)",
                                     qso.call, result.logbook_id)
                        await s.commit()
                    for (op_call, on_air), anzahl in sorted(ohne_qrz.items()):
                        self._melde_ohne_einrichtung("QRZ", op_call, on_air, anzahl)
                await self._note_drain_outcome("QRZ", None)
            except Exception as exc:
                await self._note_drain_outcome("QRZ", exc)
            await asyncio.sleep(interval_s)

    # eQSL laedt eine ganze Charge in einem Request; ueber tausend
    # Datensaetze in einer Datei will man dem Dienst trotzdem nicht
    # zumuten, und ein Fehlschlag soll nicht alles auf einmal treffen.
    _EQSL_CHARGE_MAX: typing.ClassVar[int] = 200
    _EQSL_INTERVALL_S: typing.ClassVar[float] = 900.0

    async def _eqsl_drain_loop(self) -> None:
        """eQSL-Upload, je Operator mit dessen eigenen Zugangsdaten.

        Anders als bei ClubLog gibt es keinen Einzel- und keinen Bulk-Pfad:
        eQSL nimmt immer eine ADIF-Datei entgegen und antwortet mit einer
        Zahl ("195 out of 200 records added"), ohne zu sagen, WELCHE
        Datensaetze nicht durchkamen. Daraus folgt der Umgang damit:

        * Eine angenommene Charge gilt geschlossen als hochgeladen. Der
          haeufigste Ablehnungsgrund ist das Duplikat, und ein Duplikat
          heisst, der Datensatz liegt bereits dort. Ein Nachfahren wie bei
          ClubLog brauchte eine Kennung je Datensatz, die es hier nicht gibt.
        * Falsche Zugangsdaten sind hart: erneut zu versuchen bringt nichts,
          das muss der Betreiber richten. Wartung und Netzfehler sind weich.
        * Alle fuenfzehn Minuten reicht. Karten sind nichts Eiliges, und
          jeder Lauf ist genau ein Request.
        """
        if self.config.demo_mode:
            log.info("demo_mode — eQSL-Upload deaktiviert")
            return
        log.info("eQSL drain loop aktiv (Intervall %.0fs, Charge max %d)",
                 self._EQSL_INTERVALL_S, self._EQSL_CHARGE_MAX)
        while True:
            try:
                for op in self.config.operators:
                    if (op.eqsl_user and op.eqsl_password) or op.eqsl_konten:
                        await self._eqsl_sweep_fuer_operator(op)
                await self._note_drain_outcome("eQSL", None)
            except Exception as exc:
                await self._note_drain_outcome("eQSL", exc)
            await asyncio.sleep(self._EQSL_INTERVALL_S)

    async def _eqsl_sweep_fuer_operator(self, op) -> None:
        """Ein eQSL-Sweep fuer genau einen Operator.

        v0.168.0 — je On-Air-Call getrennt: eQSL verlangt fuer jede
        Rufzeichen-Variante ein eigenes Konto, und Karten werden nur an das
        Konto mit genau dem gesendeten Rufzeichen zugestellt. Eine Variante
        ohne eingetragenes Konto bleibt liegen und wird gemeldet.
        """
        from sqlalchemy import select

        from ..db import session_scope
        from ..db.models import Qso

        async with session_scope() as s:
            jetzt = datetime.now(UTC)
            offen = list((await s.execute(
                select(Qso)
                .where(Qso.eqsl_uploaded == False)  # noqa: E712
                .where(Qso.user_callsign == op.callsign)
                .order_by(Qso.qso_start.asc())
            )).scalars())
            await s.commit()
            nach_call: dict[str, list] = {}
            ohne_konto: dict[str, int] = {}
            for q in offen:
                on_air = (q.station_callsign or op.callsign).upper().strip()
                if op.eqsl_konto_for(on_air) is None:
                    if not op.ist_heimatruf(on_air):
                        ohne_konto[on_air] = ohne_konto.get(on_air, 0) + 1
                    continue
                backoff_s = min(3600.0, 900.0 * (2 ** min(q.eqsl_upload_attempts, 8)))
                zuletzt = _as_utc(q.eqsl_last_attempt_at)
                if zuletzt is not None and (jetzt - zuletzt).total_seconds() < backoff_s:
                    continue
                charge = nach_call.setdefault(on_air, [])
                if len(charge) < self._EQSL_CHARGE_MAX:
                    charge.append(q)
            for on_air, anzahl in sorted(ohne_konto.items()):
                self._melde_ohne_einrichtung("eQSL", op.callsign, on_air, anzahl)
            for on_air, faellig in sorted(nach_call.items()):
                await self._eqsl_lade_charge(op, on_air, faellig, jetzt)
                await s.commit()

    async def _eqsl_lade_charge(self, op, on_air: str, faellig: list, jetzt) -> None:
        """Eine Charge gleichen On-Air-Calls mit dem passenden Konto hochladen."""
        from ..integrations.eqsl import EqslError, upload

        user, passwort, nickname = op.eqsl_konto_for(on_air)
        for q in faellig:
            q.eqsl_upload_attempts += 1
            q.eqsl_last_attempt_at = jetzt
        try:
            ergebnis = await upload(user, passwort, faellig, qth_nickname=nickname)
        except EqslError as exc:
            if exc.netz:
                # eQSL nicht erreicht: kein Versuch. Bis 2026-11-14 zaehlte
                # jeder Netzausfall mit, und nach 15 Durchgaengen (13,5 h
                # ohne Internet am Standort) standen die QSOs als
                # hochgeladen im Log, ohne je uebertragen zu sein.
                for q in faellig:
                    q.eqsl_upload_attempts -= 1
                log.warning("eQSL nicht erreichbar (%s), %d QSOs bleiben offen",
                            exc, len(faellig))
                return
            if exc.hart:
                # Zugangsdaten stimmen nicht. Nicht als hochgeladen
                # verbuchen — sonst waeren die QSOs nach dem Richten
                # der Zugangsdaten unwiederbringlich uebersprungen.
                # Stattdessen einmal laut werden und es beim naechsten
                # Lauf erneut versuchen.
                log.error("eQSL lehnt %s ab: %s — Zugangsdaten pruefen",
                          on_air, exc)
                return
            aufgegeben = [q.call for q in faellig
                          if q.eqsl_upload_attempts >= self._UPLOAD_MAX_ATTEMPTS]
            for q in faellig:
                if q.eqsl_upload_attempts >= self._UPLOAD_MAX_ATTEMPTS:
                    q.eqsl_uploaded = True
            log.warning("eQSL-Upload fehlgeschlagen (%s), %d QSOs bleiben offen",
                        exc, len(faellig) - len(aufgegeben))
            if aufgegeben:
                log.error("eQSL: %d QSOs nach %d Versuchen aufgegeben: %s",
                          len(aufgegeben), self._UPLOAD_MAX_ATTEMPTS,
                          ", ".join(aufgegeben))
                self._alert_upload_giveup_many("eQSL", aufgegeben)
            return
        for q in faellig:
            q.eqsl_uploaded = True
        kurz = ergebnis.kurzfassung()
        log.info("eQSL %s: %d von %d Datensaetzen angenommen%s",
                 on_air, ergebnis.angenommen, ergebnis.gesamt,
                 f" ({kurz})" if kurz else "")
        # v0.168.0 — eQSL sagt nicht, WELCHE Datensaetze es abgelehnt hat.
        # Duplikate liegen dort schon; alles darueber hinaus ist verloren,
        # wenn es niemand erfaehrt. Die Charge bleibt trotzdem erledigt —
        # erneut schicken brachte dieselbe Ablehnung plus lauter Duplikate.
        abgelehnt = ergebnis.abgelehnt_ohne_duplikat
        if abgelehnt:
            log.error("eQSL %s: %d von %d Datensaetzen abgelehnt, keine Duplikate: %s",
                      on_air, abgelehnt, ergebnis.gesamt, kurz)
            ntfy = getattr(getattr(self, "integrations", None), "ntfy", None)
            if ntfy and ntfy.enabled:
                try:
                    asyncio.create_task(ntfy.notify(
                        _t("push.eqsl_abgelehnt_msg", n=abgelehnt,
                           gesamt=ergebnis.gesamt, call=on_air, meldungen=kurz),
                        title=_t("push.eqsl_abgelehnt_title"),
                        priority="default", tags=["warning"],
                    ))
                except Exception:
                    pass

    # TQSL signiert und laedt in einem Aufruf; der Prozessstart kostet
    # spuerbar mehr als ein HTTP-Request, deshalb groessere Chargen und
    # ein ruhigeres Intervall als bei eQSL.
    _LOTW_CHARGE_MAX: typing.ClassVar[int] = 500
    _LOTW_INTERVALL_S: typing.ClassVar[float] = 1800.0

    def starte_lotw_loop_falls_noetig(self, anlass: str) -> bool:
        """Wie beim eQSL-Loop: von JEDEM Konfigurationsweg aufrufbar."""
        if not self.db_enabled:
            return False
        if any(t.get_name() == "lotw-drain" and not t.done() for t in self._bg_tasks):
            return False
        if not any(o.lotw_station_location or o.lotw_station_locations
                   for o in self.config.operators):
            return False
        log.info("%s: LoTW-Drain-Loop wird gestartet", anlass)
        self._spawn(self._lotw_drain_loop(), name="lotw-drain")
        return True

    async def _lotw_drain_loop(self) -> None:
        """LoTW-Upload je Operator ueber die TQSL-Kommandozeile."""
        if self.config.demo_mode:
            log.info("demo_mode — LoTW-Upload deaktiviert")
            return
        log.info("LoTW drain loop aktiv (Intervall %.0fs, Charge max %d)",
                 self._LOTW_INTERVALL_S, self._LOTW_CHARGE_MAX)
        while True:
            try:
                for op in self.config.operators:
                    if op.lotw_station_location or op.lotw_station_locations:
                        await self._lotw_sweep_fuer_operator(op)
                await self._note_drain_outcome("LoTW", None)
            except Exception as exc:
                await self._note_drain_outcome("LoTW", exc)
            await asyncio.sleep(self._LOTW_INTERVALL_S)

    async def _lotw_sweep_fuer_operator(self, op) -> None:
        from sqlalchemy import select

        from ..db import session_scope
        from ..db.models import Qso

        async with session_scope() as s:
            jetzt = datetime.now(UTC)
            offen = list((await s.execute(
                select(Qso)
                .where(Qso.lotw_uploaded == False)  # noqa: E712
                .where(Qso.user_callsign == op.callsign)
                .order_by(Qso.qso_start.asc())
            )).scalars())
            await s.commit()
            # v0.161.0 — nach On-Air-Call gruppieren. Eine Station
            # Location traegt ein festes DXCC und einen festen Grid; ein
            # /MM-QSO damit zu signieren waere eine falsche Aussage
            # gegenueber LoTW und praktisch nicht zurueckzunehmen.
            #
            # Wer keine eigene Location hat, wird hier schon aussortiert
            # und zaehlt NICHT gegen die Chargengrenze. Sonst wuerden ein
            # paar hundert liegengebliebene /MM-QSOs — die keinen
            # Versuchszaehler bekommen und deshalb vorn in der nach Zeit
            # sortierten Liste stehen bleiben — jeden Sweep die Charge
            # fuellen, und nichts Neues kaeme je an die Reihe.
            nach_call: dict[str, list] = {}
            ohne_ort: dict[str, int] = {}
            for q in offen:
                on_air = q.station_callsign or op.callsign
                if not op.lotw_location_for(on_air):
                    ohne_ort[on_air] = ohne_ort.get(on_air, 0) + 1
                    continue
                backoff_s = min(7200.0, 1800.0 * (2 ** min(q.lotw_upload_attempts, 8)))
                zuletzt = _as_utc(q.lotw_last_attempt_at)
                if zuletzt is not None and (jetzt - zuletzt).total_seconds() < backoff_s:
                    continue
                charge = nach_call.setdefault(on_air, [])
                if len(charge) < self._LOTW_CHARGE_MAX:
                    charge.append(q)
            for on_air, anzahl in sorted(ohne_ort.items()):
                self._lotw_melde_fehlende_location(op, on_air, anzahl)
            for on_air, charge in sorted(nach_call.items()):
                ort = op.lotw_location_for(on_air)
                if not ort:  # pragma: no cover — oben schon gefiltert
                    continue
                await self._lotw_lade_charge(op, on_air, ort, charge, jetzt)
                await s.commit()

    def _lotw_melde_fehlende_location(self, op, on_air: str, anzahl: int) -> None:
        """Die QSOs bleiben offen — kein Versuchszaehler, kein Aufgeben:
        sie sind nicht fehlgeschlagen, es fehlt eine Einrichtung, die
        nur von Hand nachzuholen ist (`tqsl -s`)."""
        self._melde_ohne_einrichtung("LoTW", op.callsign, on_air, anzahl)

    # ------------------------------------ Rufzeichen-Varianten ohne Einrichtung
    def _ohne_einrichtung_pfad(self) -> Path | None:
        pfad = getattr(self, "_filter_drops_path", None)
        return pfad.with_name("ohne_einrichtung.json") if pfad else None

    def _ohne_einrichtung_menge(self) -> set[str]:
        if self._ohne_einrichtung_gemeldet is None:
            menge: set[str] = set()
            pfad = self._ohne_einrichtung_pfad()
            try:
                if pfad is not None and pfad.exists():
                    menge = set(json.loads(pfad.read_text(encoding="utf-8")))
            except Exception as exc:
                log.info("ohne_einrichtung.json nicht lesbar (%s) — beginne leer", exc)
            self._ohne_einrichtung_gemeldet = menge
        return self._ohne_einrichtung_gemeldet

    def _speichere_ohne_einrichtung(self) -> None:
        pfad = self._ohne_einrichtung_pfad()
        if pfad is None or self._ohne_einrichtung_gemeldet is None:
            return
        try:
            pfad.parent.mkdir(parents=True, exist_ok=True)
            tmp = pfad.with_suffix(".tmp")
            tmp.write_text(json.dumps(sorted(self._ohne_einrichtung_gemeldet)),
                           encoding="utf-8")
            tmp.replace(pfad)
        except Exception as exc:
            log.info("ohne_einrichtung.json nicht schreibbar: %s", exc)

    def _operator_fuer_station(self, station_callsign: str | None) -> str:
        """Zu welchem Operator-Profil ein gesendetes Rufzeichen gehoert.

        Passt der Basis-Call (DK9XR/MM -> DK9XR, EA8/DK9XR -> DK9XR) zu
        genau einem konfigurierten Operator, gehoert das QSO ihm — auch wenn
        inzwischen ein anderer aktiv ist. Sonst der aktive Operator.
        """
        from ..util.callsign import base_call

        basis = base_call(station_callsign)
        if basis:
            treffer = [op.callsign for op in self.config.operators
                       if op.callsign.upper() == basis]
            if len(treffer) == 1:
                return treffer[0]
        return self.config.operator.callsign

    def _melde_ohne_einrichtung(self, dienst: str, op_call: str, on_air: str,
                                anzahl: int) -> None:
        """Einmal je Dienst, Operator und On-Air-Call: Logzeile und Push.

        Alle vier Logbuch-Dienste fuehren jede gesendete Variante (/MM, /AM,
        EA8/…) als eigenes Rufzeichen. Ist sie dort nicht eingerichtet, bleibt
        das QSO liegen — ins Heimat-Log gehoert es nicht. Die Meldung
        ueberlebt Neustarts: die Station startet bei jedem Self-Update neu,
        und dieselbe Nachricht nach jedem Update waere Laerm.
        """
        on_air = on_air.upper().strip()
        schluessel = f"{dienst}|{op_call}|{on_air}"
        menge = self._ohne_einrichtung_menge()
        if schluessel in menge:
            return
        menge.add(schluessel)
        self._speichere_ohne_einrichtung()
        abhilfe = _t(f"push.ohne_einrichtung_{dienst.lower()}", call=on_air)
        log.error("%s: %d QSOs als %s bleiben liegen — dort nicht eingerichtet. %s",
                  dienst, anzahl, on_air, abhilfe)
        ntfy = getattr(getattr(self, "integrations", None), "ntfy", None)
        if ntfy and ntfy.enabled:
            try:
                asyncio.create_task(ntfy.notify(
                    _t("push.ohne_einrichtung_msg", dienst=dienst, n=anzahl,
                       call=on_air, abhilfe=abhilfe),
                    title=_t("push.ohne_einrichtung_title", dienst=dienst, call=on_air),
                    priority="default", tags=["warning"],
                ))
            except Exception:
                pass

    def vergiss_ohne_einrichtung(self, dienst: str, op_call: str, on_air: str) -> None:
        """Nach dem Eintragen: kommt es wieder, soll es wieder gemeldet werden."""
        menge = self._ohne_einrichtung_menge()
        schluessel = f"{dienst}|{op_call}|{on_air.upper().strip()}"
        if schluessel in menge:
            menge.discard(schluessel)
            self._speichere_ohne_einrichtung()

    async def _lotw_lade_charge(self, op, on_air: str, ort: str,
                                faellig: list, jetzt) -> None:
        """Eine Charge gleichen On-Air-Calls signieren und hochladen."""
        from ..integrations.lotw import LotwError, upload

        for q in faellig:
            q.lotw_upload_attempts += 1
            q.lotw_last_attempt_at = jetzt
        try:
            ergebnis = await upload(
                faellig, station_location=ort,
                cert_password=op.lotw_cert_password,
            )
        except LotwError as exc:
            if exc.netz:
                # Wie bei eQSL: LoTW nicht erreicht ist kein Versuch.
                for q in faellig:
                    q.lotw_upload_attempts -= 1
                log.warning("LoTW nicht erreichbar (%s), %d QSOs bleiben offen",
                            exc, len(faellig))
                return
            if exc.hart:
                # Fehlendes Zertifikat, unbekannte Station Location, von
                # LoTW zurueckgewiesen: nichts als hochgeladen verbuchen,
                # sonst waeren die QSOs nach dem Richten uebersprungen.
                # Einmal je Call und Code laut, danach leise: Am MK2 lag ein
                # einzelnes DK9XR-QSO ohne DK9XR-Zertifikat und erzeugte eine
                # Woche lang jede Stunde dieselbe Fehlerzeile.
                gemeldet = self.__dict__.setdefault("_lotw_hart_gemeldet", set())
                schluessel = (on_air, exc.code)
                (log.info if schluessel in gemeldet else log.error)(
                    "LoTW lehnt %s ab (Code %s): %s — Einrichtung pruefen",
                    on_air, exc.code, exc)
                gemeldet.add(schluessel)
                return
            aufgegeben = [q.call for q in faellig
                          if q.lotw_upload_attempts >= self._UPLOAD_MAX_ATTEMPTS]
            for q in faellig:
                if q.lotw_upload_attempts >= self._UPLOAD_MAX_ATTEMPTS:
                    q.lotw_uploaded = True
            log.warning("LoTW-Upload fehlgeschlagen (%s), %d QSOs bleiben offen",
                        exc, len(faellig) - len(aufgegeben))
            if aufgegeben:
                log.error("LoTW: %d QSOs nach %d Versuchen aufgegeben: %s",
                          len(aufgegeben), self._UPLOAD_MAX_ATTEMPTS,
                          ", ".join(aufgegeben))
                self._alert_upload_giveup_many("LoTW", aufgegeben)
            return
        for q in faellig:
            q.lotw_uploaded = True
        log.info("LoTW %s: %d QSOs, %s (Code %d)",
                 on_air, ergebnis.gesamt, ergebnis.meldung, ergebnis.code)

    async def _clublog_drain_loop(self) -> None:
        """v0.21.0 — ClubLog Real-Time-Upload-Drain (analog QRZ).

        Sweept jeden Sweep ueber ALLE Operatoren, jeweils mit dessen
        Credentials und nur dessen QSOs (Filter auf user_callsign) —
        DK9XR-QSOs gehen in Dad's ClubLog, DO3XR-QSOs in Sebastians.
        Wer gerade aktiv ist, spielt keine Rolle; sonst bleiben die
        offenen QSOs des inaktiven Operators fuer immer liegen.

        Backoff identisch zu QRZ: 5min, 10min, 20min, 40min, ..., gecappt
        bei 1h. Hard-Reject (auth/duplicate) → uploaded=True damit kein
        endloser Retry. Soft-Failure (Netz, 5xx) → leave for next round.
        """
        if self.config.demo_mode:
            log.info("demo_mode — ClubLog-Upload deaktiviert (kein echtes Logbuch anfassen)")
            return
        # (DB- und ClubLog-Imports leben in _clublog_sweep_for_operator —
        # der Loop selbst macht nur noch Scheduling.)

        # v0.21.4 — Gentler Schedule + bulk-Endpoint statt realtime spam.
        # ClubLog-Excessive-API-Usage-Article (Michael G7VJR):
        #   "realtime.php must NOT be used to serially upload a large
        #    number of QSOs ... use putlogs.php for batches."
        interval_s = 600.0  # 10 min — putlogs ist ein einzelner Request
        bulk_threshold = 5  # ab >=5 pending: putlogs.php (1 Request),
                             # darunter realtime.php (live-Eindruck bei
                             # einzelnen Live-QSOs zwischen den Sweeps)
        log.info("ClubLog drain loop active (interval=%.0fs, bulk_threshold=%d)",
                 interval_s, bulk_threshold)

        while True:
            try:
                # Ueber ALLE Operatoren sweepen, nicht nur den aktiven.
                # Vorher zog die Schleife die Credentials aus
                # self.config.operator und filterte zusaetzlich auf dessen
                # user_callsign — die offenen QSOs des jeweils inaktiven
                # Operators waren damit aus der Ergebnismenge heraus und
                # wurden nie hochgeladen. Ohne Alarm, weil gar kein Versuch
                # stattfand. Bei dauerhaftem Operatorwechsel blieben sie
                # fuer immer liegen. Der QRZ-Drain macht es ueber
                # _operator_for_qso() schon richtig.
                for op in self.config.operators:
                    email = op.clublog_email
                    app_pw = op.clublog_app_password
                    api_key = op.clublog_api_key
                    my_call = op.callsign
                    if not (email and app_pw and api_key):
                        continue
                    await self._clublog_sweep_for_operator(
                        email, app_pw, api_key, my_call, bulk_threshold, op=op,
                    )
                await self._note_drain_outcome("ClubLog", None)
            except Exception as exc:
                await self._note_drain_outcome("ClubLog", exc)
            await asyncio.sleep(interval_s)

    async def _clublog_sweep_for_operator(
        self,
        email: str,
        app_pw: str,
        api_key: str,
        my_call: str,
        bulk_threshold: int,
        *,
        op=None,
    ) -> None:
        """Ein ClubLog-Sweep fuer genau einen Operator.

        v0.168.0 — je Log getrennt: Club Log fuehrt jedes Rufzeichen als
        eigenes Log, Ziel ist allein der Parameter ``callsign``. Bis v0.167
        stand dort immer der Heimat-Call, ein /MM-QSO landete also im
        Heimat-Log. Varianten ohne Eintrag in ``clublog_rufzeichen`` bleiben
        liegen und werden gemeldet.

        Herausgezogen aus ``_clublog_drain_loop``, damit der Loop ueber alle
        Operatoren iterieren kann — jeder mit seinen eigenen Credentials und
        nur mit seinen eigenen QSOs.
        """
        from datetime import UTC, datetime

        from sqlalchemy import select

        from ..db import session_scope
        from ..db.models import Qso

        async with session_scope() as s:
            now = datetime.now(UTC)
            # Backoff-Filter: schon-versuchte Rows die noch im
            # Backoff-Fenster sitzen ueberspringen. Aus ETI-
            # quette wenden wir das auch fuer bulk an damit ein
            # einzelner Bad-ADIF nicht in Endlos-Retry läuft.
            rows = list(
                (await s.execute(
                    select(Qso)
                    .where(Qso.clublog_uploaded == False)  # noqa: E712
                    .where(Qso.user_callsign == my_call)
                    .order_by(Qso.qso_start.asc())
                )).scalars()
            )
            await s.commit()
            nach_log: dict[str, list] = {}
            ohne_log: dict[str, int] = {}
            for qso in rows:
                on_air = (qso.station_callsign or my_call).upper().strip()
                log_call = op.clublog_log_for(on_air) if op is not None else my_call
                if log_call is None:
                    ohne_log[on_air] = ohne_log.get(on_air, 0) + 1
                    continue
                backoff_s = min(3600.0, 600.0 * (2 ** min(qso.clublog_upload_attempts, 8)))
                last_cl = _as_utc(qso.clublog_last_attempt_at)
                if last_cl is not None and (now - last_cl).total_seconds() < backoff_s:
                    continue
                nach_log.setdefault(log_call, []).append(qso)
            for on_air, anzahl in sorted(ohne_log.items()):
                self._melde_ohne_einrichtung("ClubLog", my_call, on_air, anzahl)
            for log_call, eligible in sorted(nach_log.items()):
                if self._konto_ruht("ClubLog", my_call):
                    break
                await self._clublog_lade_log(
                    eligible, email, app_pw, api_key, my_call, log_call,
                    bulk_threshold, now, commit=s.commit,
                )

    async def _clublog_lade_log(
        self, eligible: list, email: str, app_pw: str, api_key: str,
        my_call: str, log_call: str, bulk_threshold: int, now,
        *, commit: Callable[[], Awaitable[None]],
    ) -> None:
        """Offene QSOs EINES Club-Log-Logs hochladen (Bulk oder einzeln)."""
        from httpx import TransportError
        from ..integrations.clublog import ClubLogError, bulk_upload

        if not eligible:
            pass  # nichts zu tun
        elif len(eligible) >= bulk_threshold:
            # Bulk-Pfad: 1 Request fuer alle. ClubLog-
            # empfohlener Pfad fuer >5 QSOs.
            for qso in eligible:
                qso.clublog_upload_attempts += 1
                qso.clublog_last_attempt_at = now
            try:
                await bulk_upload(email, app_pw, api_key, my_call, eligible,
                                  log_callsign=log_call)
            except ClubLogError as exc:
                # Ein Duplikat bestätigt nur ein einzelnes QSO.
                if self._upload_reject_ist_dupe(str(exc)):
                    nachfahren = eligible[:self._BULK_DUPE_NACHFAHREN_MAX]
                    log.info(
                        "ClubLog bulk: Dupe in der Charge (%s) — %d von %d "
                        "QSOs werden einzeln nachgefahren",
                        exc, len(nachfahren), len(eligible),
                    )
                    await self._clublog_einzelsweep(
                        nachfahren, email, app_pw, api_key, my_call, now,
                        zaehle_versuch=False, log_call=log_call, commit=commit,
                    )
                elif self._upload_reject_ist_konto(str(exc)):
                    for qso in eligible:
                        qso.clublog_upload_attempts -= 1          # kein Versuch
                    self._melde_konto_fehler("ClubLog", my_call, str(exc))
                else:
                    angewarnt = [qso.call for qso in eligible
                                 if qso.clublog_upload_attempts == self._UPLOAD_MAX_ATTEMPTS]
                    if angewarnt:
                        log.error("ClubLog bulk: %d QSOs bleiben nach %d Versuchen offen: %s",
                                  len(angewarnt), self._UPLOAD_MAX_ATTEMPTS,
                                  ", ".join(angewarnt))
                        self._alert_upload_giveup_many("ClubLog", angewarnt)
                    log.info("ClubLog bulk deferred (%d QSOs): %s", len(eligible), exc)
            except TransportError as exc:
                for qso in eligible:
                    qso.clublog_upload_attempts -= 1
                log.info("ClubLog bulk network unavailable (%d QSOs): %s", len(eligible), exc)
            except Exception as exc:
                log.info("ClubLog bulk upload deferred (%d QSOs): %s",
                         len(eligible), exc)
            else:
                for qso in eligible:
                    qso.clublog_uploaded = True
                log.info("ClubLog bulk: %d QSOs uploaded via putlogs.php",
                         len(eligible))
            await commit()
        else:
            # Realtime-Pfad: <5 pending → einzelne QSOs durch
            # realtime.php (Michael's Use-Case: "real-time,
            # single QSO submissions"). Max 4 pro Sweep =
            # max 4 req/10 min = sehr human.
            await self._clublog_einzelsweep(
                eligible, email, app_pw, api_key, my_call, now,
                zaehle_versuch=True, log_call=log_call, commit=commit,
            )

    _BULK_DUPE_NACHFAHREN_MAX: typing.ClassVar[int] = 10

    async def _clublog_einzelsweep(
        self,
        qsos: list,
        email: str,
        app_pw: str,
        api_key: str,
        my_call: str,
        now,
        *,
        zaehle_versuch: bool,
        commit: Callable[[], Awaitable[None]],
        log_call: str | None = None,
    ) -> None:
        """Laedt QSOs einzeln durch realtime.php hoch.

        Zwei Aufrufer: der regulaere Realtime-Pfad (wenige offene QSOs) und
        der Bulk-Pfad, wenn seine Charge an einem Dupe gescheitert ist —
        dann muss sich zeigen, WELCHES QSO der Dupe war, statt die ganze
        Charge abzuschreiben. Im zweiten Fall ist der Versuchszaehler schon
        gestellt, deshalb ``zaehle_versuch=False``.
        """
        from httpx import TransportError
        from ..integrations.clublog import ClubLogError, upload_qso

        for qso in qsos:
            if zaehle_versuch:
                qso.clublog_upload_attempts += 1
                qso.clublog_last_attempt_at = now
            try:
                await upload_qso(email, app_pw, api_key, my_call, qso,
                                 log_callsign=log_call)
            except ClubLogError as exc:
                if self._upload_reject_ist_dupe(str(exc)):
                    log.info("ClubLog: %s liegt dort bereits — erledigt",
                             qso.call)
                    qso.clublog_uploaded = True
                elif self._upload_reject_ist_konto(str(exc)):
                    if zaehle_versuch:
                        qso.clublog_upload_attempts -= 1          # kein Versuch
                    self._melde_konto_fehler("ClubLog", my_call, str(exc))
                    await commit()
                    return
                elif qso.clublog_upload_attempts == self._UPLOAD_MAX_ATTEMPTS:
                    log.error("ClubLog: %s bleibt nach %d Versuchen offen (%s)",
                              qso.call, qso.clublog_upload_attempts, exc)
                    self._alert_upload_giveup("ClubLog", qso.call)
                else:
                    log.info("ClubLog deferred for %s: %s (Versuch %d)",
                             qso.call, exc, qso.clublog_upload_attempts)
            except TransportError as exc:
                if zaehle_versuch:
                    qso.clublog_upload_attempts -= 1
                log.info("ClubLog network unavailable for %s: %s", qso.call, exc)
            except Exception as exc:
                log.info("ClubLog upload deferred for %s: %s",
                         qso.call, exc)
            else:
                qso.clublog_uploaded = True
                log.info("ClubLog uploaded QSO %s", qso.call)
            await commit()
            # Throttle zwischen realtime-Requests im Sweep:
            # 2 s Abstand damit wir auch bei 4 QSOs nicht
            # innerhalb einer Sekunde 4 Requests schiessen.
            await asyncio.sleep(2.0)

    async def _gps_country_detect_loop(self) -> None:
        """v0.22.0 — GPS-based DX-Operating-Country Suggestion + Mismatch-Warnung.

        Alle 5 min:
        - GPS-Position lookup gegen Country-Bounding-Boxes
        - Konsistente Detection ueber 30 min → ntfy-Push falls != current

        Sebastian-Pattern: "ich vergess umzustellen". Daher:
        - Wenn current_operating_country=None aber GPS=Ausland: Push
          "Vorschlag X/DK9XR aktivieren?"
        - Wenn current=Ausland-X aber GPS=Heimat: Push
          "Wieder daheim — zurueck auf DK9XR?"
        - Wenn current=X aber GPS=Y (anderes Ausland): Push
          "Mismatch — du sendest X aber bist in Y"

        Throttle: 6h pro (current, detected) Tupel. Reset bei
        Operator-Switch oder manueller Country-Aenderung.
        """
        from ..integrations.cept import detect_from_gps
        import time as _time

        CONSISTENCY_S = 30 * 60.0       # 30 min konsistent erkennen
        PUSH_THROTTLE_S = 6 * 3600.0    # 6h zwischen Pushes pro Mismatch
        INTERVAL_S = 300.0              # alle 5 min checken
        log.info("GPS country detect loop active (interval=%.0fs)", INTERVAL_S)

        # Per-(current, detected)-Tupel der letzte Push-Zeitpunkt
        last_pushed: dict[tuple[str | None, str | None], float] = {}

        while True:
            try:
                gps = self.gps.snapshot
                op = self.config.operator
                current = op.current_operating_country
                home = op.home_country

                # GPS-Lookup
                detected = None
                if gps.mode and gps.mode >= 2 and gps.lat is not None:
                    detected = detect_from_gps(gps.lat, gps.lon)

                if detected is None:
                    # Kein GPS-Fix oder keine Box matched — reset persistence
                    self._gps_country_pending = None
                    self._gps_country_consistent_since = 0.0
                else:
                    # GPS-Detection vorhanden — track Konsistenz
                    now_mono = _time.monotonic()
                    if self._gps_country_pending != detected:
                        self._gps_country_pending = detected
                        self._gps_country_consistent_since = now_mono
                    consistent_for = now_mono - self._gps_country_consistent_since

                    # Mismatch-Cases bestimmen
                    effective_current = current if current else home
                    mismatch = (effective_current != detected)

                    if mismatch and consistent_for >= CONSISTENCY_S:
                        key = (current, detected)
                        last = last_pushed.get(key, 0.0)
                        if now_mono - last >= PUSH_THROTTLE_S:
                            await self._push_country_mismatch(
                                op, current, home, detected, gps,
                            )
                            last_pushed[key] = now_mono
                            self._gps_last_pushed_country = detected
            except Exception as exc:
                log.warning("gps-country-detect loop hiccup: %s", exc)
            await asyncio.sleep(INTERVAL_S)

    async def _push_country_mismatch(
        self,
        op,
        current: str | None,
        home: str,
        detected: str,
        gps,
    ) -> None:
        """Sendet ntfy-Push wenn GPS != current Operating-Country.

        Drei Wortlaut-Varianten je nach Mismatch-Typ:
        - current=None (Heimat-Default), GPS=Ausland: "Vorschlag X aktivieren"
        - current=Ausland, GPS=Heimat: "Wieder daheim — zurueck auf Heimat?"
        - current=X, GPS=Y: "Mismatch — du sendest X aber bist in Y"
        """
        from ..integrations.cept import COUNTRIES
        info_detected = COUNTRIES.get(detected)
        det_name = info_detected.name if info_detected else detected
        if current is None or current == home:
            title = _t("push.country_dx_title")
            msg = _t(
                "push.country_dx_msg",
                name=det_name, code=detected, call=op.callsign,
            )
        elif detected == home:
            title = _t("push.country_home_title")
            msg = _t(
                "push.country_home_msg",
                current=current, call=op.callsign,
            )
        else:
            title = _t("push.country_mismatch_title")
            cur_info = COUNTRIES.get(current)
            cur_name = cur_info.name if cur_info else current
            msg = _t(
                "push.country_mismatch_msg",
                current=current, call=op.callsign, curname=cur_name,
                detname=det_name, detected=detected,
            )
        log.info("ntfy country-mismatch push: %s", msg)
        try:
            ntfy = self.integrations.ntfy
            if ntfy is None or not ntfy.enabled:
                return
            await ntfy.notify(title=title, message=msg, priority="default")
        except Exception as exc:
            log.warning("ntfy country-mismatch push failed: %s", exc)

    async def _continent_prior_loop(self) -> None:
        """2026-09-07: Vollendungsquote je Kontinent aus der eigenen
        pick_attempt-Telemetrie (letzte 14 Tage, mindestens 20 Picks je
        Kontinent) alle 30 min in den Picker spiegeln (Tier continent_prior)."""
        while True:
            try:
                await self._refresh_continent_prior()
            except Exception as exc:
                log.debug("continent prior: %s", exc)
            try:
                await self._refresh_p_tabelle()
            except Exception as exc:
                log.debug("p-tabelle: %s", exc)
            await asyncio.sleep(1800)

    async def _refresh_continent_prior(self) -> None:
        if not self.db_enabled:
            return
        from datetime import timedelta

        from ..db.models import PickAttempt
        from ..db.session import session_scope
        from sqlalchemy import select
        since = datetime.now(UTC) - timedelta(days=14)
        async with session_scope() as s:
            rows = list((await s.execute(
                select(PickAttempt.continent, PickAttempt.outcome, PickAttempt.ts)
                .where(PickAttempt.ts >= since)
                # Nur eigene Anrufe. Eingehende Anrufe schliessen viel oefter
                # ab und hoben bis 2026-11-14 die Quote eines Kontinents ueber
                # die Schwelle des Kontinent-Gates.
                .where(PickAttempt.pick_kind == "cq")
            )).all())
        by: dict[str, list[int]] = {}
        je_zelle: dict[tuple[str, int], list[int]] = {}
        total = 0; done = 0
        for cont, outcome, ts in rows:
            ok = 1 if outcome == "completed" else 0
            total += 1; done += ok
            if cont:
                by.setdefault(cont, []).append(ok)
                stunde = _utc_stunde(ts)
                if stunde is not None:
                    je_zelle.setdefault((cont, stunde), []).append(ok)
        rates = {c: sum(v) / len(v) for c, v in by.items() if len(v) >= 20}
        self.state_machine.ctx.continent_success = rates
        gesamt = (done / total) if total else 0.0
        self.state_machine.ctx.continent_success_overall = gesamt
        self.state_machine.ctx.zellen_success = _zellen_quoten(je_zelle, rates, gesamt)
        self.state_machine.ctx.zellen_success_overall = gesamt
        if rates:
            log.info("continent prior: %s (gesamt %.0f %%) — %d Zellen",
                     {c: f"{r*100:.0f} %" for c, r in sorted(rates.items())},
                     gesamt * 100, len(self.state_machine.ctx.zellen_success))

    async def _refresh_p_tabelle(self) -> None:
        """Wahrscheinlichkeitstabelle und CQ-Ertrag aus der eigenen Telemetrie.

        P je (Signalklasse, Kontinent, PSK-Beleg) aus den ausgehenden
        Anrufen der letzten 60 Tage; p_cq aus eingehenden Erfolgen je
        CQ-Ruf der letzten 30 Tage (CQ-Zeit aus dem Zeitprotokoll), erst
        ab 100 Rufen — vorher gilt der Konfig-Default.
        """
        if not self.db_enabled:
            return
        from datetime import timedelta

        from sqlalchemy import select, text as _sql

        from ..analyse.erwartungswert import PTabelle, p_cq_aus
        from ..db.models import PickAttempt
        from ..db.session import session_scope
        seit60 = datetime.now(UTC) - timedelta(days=60)
        async with session_scope() as s:
            rows = list((await s.execute(
                select(PickAttempt.snr_db, PickAttempt.continent,
                       PickAttempt.psk_heard_us, PickAttempt.outcome)
                .where(PickAttempt.ts >= seit60, PickAttempt.pick_kind == "cq")
            )).all())
            eingehend = (await s.execute(_sql(
                "SELECT COUNT(*) FROM pick_attempt WHERE ts > datetime('now', '-30 days') "
                "AND pick_kind LIKE 'inbound%' AND outcome = 'completed'"))).scalar() or 0
            cq_s = (await s.execute(_sql(
                "SELECT COALESCE(SUM(sekunden), 0) FROM state_time_daily "
                "WHERE tag >= date('now', '-30 day') AND zustand = 'CQ_CALLING'"))).scalar() or 0.0
        tab = PTabelle.aus_anrufen(
            (snr, kont, psk, outcome == "completed") for snr, kont, psk, outcome in rows
        )
        self.state_machine.ctx.p_tabelle = tab
        # p_cq_aus liefert seit 2026-09-14 immer None: Die Messung war
        # falsch (siehe dort). Der Konfigwert bleibt massgeblich; die
        # Rohzahlen stehen weiter im Log, damit eine spaetere, saubere
        # Messung sich daran messen lassen kann.
        self._p_cq_gemessen = p_cq_aus(int(eingehend), float(cq_s))
        if self._p_cq_gemessen is not None:
            self.state_machine.ctx.p_cq = self._p_cq_gemessen
        log.info("p-tabelle: %d Anrufe, %d Zellen; p_cq %.3f (Konfigwert; "
                 "roh waeren %d eingehend / %.0f CQ-s)",
                 tab.n_anrufe, len(tab.zellen), self.state_machine.ctx.p_cq,
                 int(eingehend), float(cq_s))

    async def _rig_poll_mit_neustart(self) -> None:
        while True:
            try:
                await self._rig_poll_beaufsichtigen()
            except Exception as exc:
                _log_loop_exc("rig poll stopped; retrying", exc)
            await asyncio.sleep(1.0)

    async def _rig_poll_beaufsichtigen(self) -> None:
        try:
            await self._rig_poll_loop()
        finally:
            self._rig_poll_ausgefallen = True
            self._stop_nr += 1
            self._tx_aufgeschoben_nr += 1
            if self._tx_burst_active:
                await self._do_stop_tx({})

    async def _rig_poll_loop(self) -> None:
        """Refresh the cached rig snapshot every second outside slot-time.

        Also runs the PTT-stuck watchdog: if PTT has been on for longer
        than ``operating.max_ptt_s`` (i.e. an FT8 transmission should
        have ended by now), drop PTT forcefully. Catches firmware glitches
        and orchestrator-side hangs that didn't clear PTT.
        """
        ptt_on_since: float | None = None
        while True:
            max_ptt_s = float(self.config.operating.max_ptt_s)
            try:
                self._snapshot_begonnen_at = time.monotonic()
                self._last_rig = await self.rig.snapshot()
            except Exception as exc:
                _log_loop_exc("rig snapshot", exc)
                await asyncio.sleep(1.0)
                continue

            # Frische-Stempel fuer den rig_link_guard. Die Bedingung ist
            # bewusst "Frequenz gelesen" und nicht "kein Fehler geflogen":
            # snapshot() faengt jedes Feld einzeln ab und wirft praktisch
            # nie — bei totem rigctld kommt ein Objekt mit lauter None
            # zurueck. Ohne diese Pruefung waere so ein Leer-Snapshot ein
            # Lebenszeichen, und die Sperre feuerte nie.
            if (self._last_rig.freq_hz is None and not self._rig_weg_seit
                    and self._rig_weg_faellig()):
                # Ohne Sendeversuch gibt es keine Sperre und damit bisher auch
                # keine Meldung: Am 11.10.2026 wurde das Rig um 22:49 bei
                # totem Band ausgeschaltet, und die Station sagte nichts.
                self._rig_weg_seit = time.time()    # sofort, sonst meldet jeder Poll
                self._spawn(self._melde_rig_weg(erkannt=True), name="rig-weg")
            if self._last_rig.freq_hz is not None:
                self._last_rig_at = time.monotonic()
                if self._rig_weg_seit:
                    self._spawn(self._melde_rig_da(), name="rig-wieder-da")
                if not self._boot_ptt_checked:
                    self._boot_ptt_checked = True
                    # Steht PTT an, obwohl dieser Prozess noch nie gesendet
                    # hat, stammt es von einem abgestuerzten Vorgaenger
                    # (rigctld haelt PTT ueber unseren Tod hinaus). Sofort
                    # aus statt max_ptt_s + 2 s zu warten.
                    if self._last_rig.ptt and self._last_tx_message_at == 0.0:
                        log.warning(
                            "PTT stand beim Start noch an (Vorgaenger-Prozess?) — "
                            "forciere aus"
                        )
                        try:
                            await self.rig.set_ptt(False)
                        except Exception as exc:
                            log.error("boot PTT-off im Poll fehlgeschlagen: %s", exc)
                        self.state_machine.ctx.last_lock_code = "lock.ptt_stuck"
                        self.state_machine.ctx.last_lock_params = None
                        self.state_machine.ctx.last_lock_reason = _i18n.translate(
                            "lock.ptt_stuck"
                        )

            await self._reconcile_dial_once_after_rig_ready()

            # TX-Power bidirektional syncen: wenn Dad am Front-Panel
            # an der Power-Pegelung drehte, ist die Rig-Anzeige die
            # echte Quelle der Wahrheit — die UI muss nachziehen,
            # sonst zeigen wir 100 W obwohl der Sender 50 W rausjagt.
            # Nur bei spürbarer Abweichung (>=5 %) updaten damit
            # Mess-Jitter nicht die Anzeige zappeln lässt.
            rfp = self._last_rig.rfpower_norm
            _profil = _rig_profil_von(self.config)
            if _profil.leistung_ist_messwert_w and not (
                    self._tx_burst_active and self._last_rig.ptt):
                # FT-817/818: Ausserhalb der eigenen Aussendung ist der Wert
                # keine Leistung (s. RigProfil.leistung_ist_messwert_w). Bis
                # 2026-11-14 wurde er trotzdem uebernommen: Im Empfang haette
                # die Station "50 W" angezeigt und ins Log geschrieben.
                rfp = None
            if rfp is not None:
                max_w = self.config.rig.effective_max_power_w
                if _profil.leistung_ist_messwert_w:
                    rig_watts = max(1, int(round(rfp)))          # schon Watt
                else:
                    rig_watts = max(1, int(round(rfp * max_w)))
                if not _profil.power_settable:
                    # Leistung wird am Geraet gewaehlt: kein "extern verstellt",
                    # der Ist-Wert IST der Sollwert. Nur ueber dem legalen Cap
                    # gibt es eine Meldung — einmal je neuem Wert.
                    if rig_watts != self._tx_power_w:
                        log.info("TX-Power vom Geraet: %d W", rig_watts)
                        self._tx_power_w = rig_watts
                    legal = self._legal_max_power_w()
                    if rig_watts > legal and self._last_power_alert_w != rig_watts:
                        self._last_power_alert_w = rig_watts
                        asyncio.create_task(
                            self._notify_power_over_cap(rig_watts, legal),
                            name="power-cap-push",
                        )
                elif self._befehl_nach_snapshot("rfpower_norm"):
                    # Ein Schnappschuss besteht aus rund 35 Einzelabfragen,
                    # die Leistung ist eine der ersten. Kam unser eigener
                    # Leistungsbefehl danach, vergleicht dieser Durchgang den
                    # alten Wert mit dem neuen Soll: Bis 2026-11-14 gab das
                    # die Meldung "extern verstellt", und der interne Wert
                    # sprang fuer einen Poll zurueck. Der naechste
                    # Schnappschuss ist massgeblich.
                    pass
                elif abs(rig_watts - self._tx_power_w) >= max(1, max_w // 20):
                    # Echo-Check: war das unser eigener set_rfpower-Befehl
                    # aus den letzten paar Sekunden, oder hat jemand am
                    # Frontpanel gedreht?
                    is_echo = self._is_app_echo("rfpower_norm", rfp, tolerance=0.02)
                    if is_echo:
                        log.info("TX-Power sync (echo): rig confirms %dW", rig_watts)
                    elif not self._tamper_armed:
                        log.info("TX-Power initial sync: %dW (vor Tamper-Arming)",
                                 rig_watts)
                    else:
                        log.info(
                            "TX-Power sync: rig reports %dW (was %dW) — EXTERN verstellt",
                            rig_watts, self._tx_power_w,
                        )
                        # Throttle: nur EIN Push pro neuem Wert. Wenn er
                        # weiter dreht (24 → 30 → 5), kriegt jeder Schritt
                        # einen Push. Wenn er auf 24 stehen bleibt, nicht.
                        if self._last_power_alert_w != rig_watts and self._station_aktiv():
                            self._last_power_alert_w = rig_watts
                            asyncio.create_task(
                                self._notify_power_tamper(rig_watts, self._tx_power_w),
                                name="power-tamper-push",
                            )
                    self._tx_power_w = rig_watts
                    # Am Geraet ueber das Erlaubte gedreht: zurueckstellen.
                    # Bis 2026-11-14 uebernahm die Station den Wert einfach
                    # (etwa 50 W auf 60 m, wo 15 W gelten); die Meldung dazu
                    # gab es nur fuer Geraete ohne setzbare Leistung.
                    legal = self._legal_max_power_w()
                    if not is_echo and rig_watts > legal:
                        log.warning("TX-Power am Geraet auf %dW gestellt, erlaubt sind "
                                    "%dW — stelle zurueck", rig_watts, legal)
                        asyncio.create_task(self.handle_tx_power(legal),
                                            name="power-zurueck-auf-limit")
                    # WICHTIG: hier NICHT operator.default_power_w mit
                    # ueberschreiben — das ist der persistente "max
                    # erlaubt"-Cap der Operator-Preference, nicht der
                    # Live-Wert. Frueher wurde es gemirrort und hat den
                    # Power-Slider-Max permanent runtergezogen wenn am
                    # Rig kurz auf weniger Watt gedreht wurde (Sebastian
                    # 2026-05-24: Slider klebte bei 24W trotz E-Klasse-
                    # 100W-Limit auf 15m).
                else:
                    # Wert ist wieder in der Naehe vom App-Stand — Throttle reset
                    self._last_power_alert_w = None

            # Mode-Tamper: wenn jemand am Rig von PKTUSB auf USB schaltet
            # (oder sonstwas), funkt FT8 nicht mehr — USB-Mod-Audio wird
            # vom Rig nicht zum Modulator geroutet. Catcht z.B. den
            # band-switch-Bug-Symptom retroaktiv.
            rig_mode = self._last_rig.mode
            expected_mode = _rig_profil_von(self.config).digital_mode
            self._betriebsart_richten_falls_noetig("rig-poll")
            if rig_mode is not None:
                if rig_mode != expected_mode:
                    if not self._is_app_echo("mode", rig_mode) and self._tamper_armed \
                            and self._station_aktiv():
                        if self._last_mode_alert != rig_mode:
                            log.info("Mode-Tamper: rig=%s (Soll %s) — EXTERN verstellt",
                                     rig_mode, expected_mode)
                            self._last_mode_alert = rig_mode
                            asyncio.create_task(
                                self._notify_mode_tamper(rig_mode, expected_mode),
                                name="mode-tamper-push",
                            )
                            self._schedule_rig_restore("mode-tamper")
                else:
                    self._last_mode_alert = None

            # Filter-Tamper: ICom-Rigs haben 3 Filter-Slots pro Mode
            # (FIL1/2/3), oft 3600/2700/500. Alle Werte >=2000 Hz sind
            # ok fuer FT8. Wirklich problematisch ist nur ein Schmal-
            # filter (z.B. CW-500-Hz-Filter) der die meisten Decodes
            # wegschneidet. Sebastian 2026-05-24.
            rig_bw = self._last_rig.bandwidth_hz
            # 2026-10-10 (Sebastian): immer der breiteste Filter. Das WSJT-X-
            # Handbuch ("Transceiver Setup") raet dazu, bis rund 5 kHz; mit
            # dem 2,4-kHz-Filter fehlen die Stationen an beiden Raendern (bei
            # uns 3–4 % der Decodes ausserhalb 300–2700 Hz). Alles unter der
            # Sollbreite des Profils wird zurueckgestellt; 150 Hz Spiel, weil
            # hamlib die Breite aus der Filterstufe errechnet.
            _soll_bw = _rig_profil_von(self.config).mode_width_hz or 2700
            BW_MIN_OK = _soll_bw - 150
            BW_MAX_OK = 6000   # alles drunter ist normal SSB-Breite
            bw_problematic = _rig_profil_von(self.config).bandwidth_settable and rig_bw is not None and (
                rig_bw < BW_MIN_OK or rig_bw > BW_MAX_OK
            )
            if bw_problematic:
                if not self._is_app_echo("bandwidth_hz", rig_bw, tolerance=200) \
                        and self._tamper_armed and self._station_aktiv():
                    if self._last_bandwidth_alert_hz != rig_bw:
                        log.info("Filter-Tamper: bandwidth=%d Hz (Schmal-Filter?) — EXTERN",
                                 rig_bw)
                        self._schedule_rig_restore("filter-tamper")
                        self._last_bandwidth_alert_hz = rig_bw
                        asyncio.create_task(
                            self._notify_bandwidth_tamper(rig_bw, _soll_bw),
                            name="bandwidth-tamper-push",
                        )
            elif rig_bw is not None:
                self._last_bandwidth_alert_hz = None

            # Empfaenger-Tamper (2026-09-28): NR/NB/ANF/ATT. Sieht keine
            # Pegelanzeige — der Audiopegel bleibt gleich, nur die Decodes
            # verschwinden.
            self._pruefe_empfang(rig_mode, expected_mode)
            self._buche_versorgung()
            self._agc_vergleich(rig_mode, expected_mode)

            # Boot-Gate: nach dem ersten kompletten Sync-Durchlauf
            # Tamper-Detection scharfschalten.
            if not self._tamper_armed and self._last_rig.freq_hz is not None:
                self._tamper_armed = True
                log.info("Tamper-Detection scharfgeschaltet (initial rig state geladen)")

            # Frequenz-Drift: wenn die Rig-Frequenz mehr als 100 Hz vom
            # konfigurierten Band abweicht, loggen + ntfy mit Rollback-
            # Button. Sebastian's Sicht: Dad pfuscht heimlich an der QRG,
            # Pi pingt → 1-Tap zurück.
            actual_hz = self._last_rig.freq_hz
            if actual_hz is not None and self.config.bands:
                band = self._band_for_rig_freq(actual_hz)
                if band is not None:
                    # Sebastian-Bugfix v0.4.3: Tamper-Check muss die
                    # mode-passende Sub-Band-Freq als expected nehmen,
                    # nicht starr freq_khz (FT8-Default). Sonst feuert
                    # nach unserem eigenen FT4-Mode-Switch der Push
                    # "Frequenz wurde verstellt".
                    expected_hz = band.freq_for_mode(self.config.operating.mode) * 1000
                    delta_hz = actual_hz - expected_hz
                    # Nach "Stop" keine Frequenzmeldung — erst NACH der
                    # Reconciliation pruefen, die soll auch gestoppt laufen.
                    if not self._frequency_tamper_ready(
                        actual_hz,
                        expected_hz,
                        band.name,
                    ) or not self._station_aktiv():
                        pass
                    elif abs(delta_hz) > 100:
                        last = getattr(self, "_last_logged_drift_hz", None)
                        if last is None or abs(delta_hz - last) > 50:
                            log.info(
                                "Frequenz-Drift: %d Hz (%+.0f Hz von %s/%.3f kHz)",
                                actual_hz, delta_hz, band.name, expected_hz / 1000,
                            )
                            # ntfy-Push beim ERSTEN Verlassen des
                            # Toleranzfensters — nicht bei jedem Drift-
                            # Sprung (sonst Spam beim Tunen).
                            # Sebastian v0.5.2: Skippe Push wenn wir
                            # selbst gerade per handle_set_freq die
                            # Frequenz gesetzt haben (< 5s zurueck).
                            # Der rig-poll sieht oft noch die ALTE
                            # Freq und feuert sonst False-Positive
                            # nach jedem Mode-Switch FT8<->FT4.
                            self_set_age = time.time() - self._dial_set_at
                            recently_self_set = self_set_age < 5.0
                            if last is None and not recently_self_set:
                                asyncio.create_task(self._notify_freq_tamper(
                                    actual_hz, expected_hz, band,
                                ), name="freq-tamper-push")
                            elif last is None and recently_self_set:
                                log.info(
                                    "freq-tamper-push skipped: self-set %.1fs ago",
                                    self_set_age,
                                )
                            self._last_logged_drift_hz = delta_hz
                    else:
                        if getattr(self, "_last_logged_drift_hz", None) is not None:
                            log.info(
                                "Frequenz-Drift wieder im Soll: %d Hz (Δ %+.0f)",
                                actual_hz, delta_hz,
                            )
                            self._last_logged_drift_hz = None

            # RX-Pegel-Watchdog: wenn das Audio dauerhaft (>=30 s) bei
            # ≥-3 dBFS hängt, sind wir nah am Clipping. ntfy-Push mit
            # Tipp zum USB-AF-Output-Setting am Rig. Throttle 30 min
            # damit's nicht spammt wenn Sebastian den Wert sieht aber
            # gerade nicht ans Rig kann.
            if not self._last_rig.ptt:
                # Nur während RX messen — TX-Halbduplex muted die Capture
                # eh und würde den Watchdog fälschlich resetten.
                self._check_audio_clipping()
            else:
                # SWR + ALC nur während TX sinnvoll — beide sind sonst 1.0/0.
                # Vorwarn-Stufe vor den Hard-Locks.
                self._check_swr_warn()
                self._check_alc_warn()

            now = __import__("time").monotonic()
            # ptt is None = "get_ptt hat nicht geantwortet", NICHT "PTT aus".
            # None ist falsy und lief darum frueher in den else-Zweig, der den
            # Timer zurueckstellt — ausgerechnet bei gestoerter CAT-Verbindung,
            # dem Fall fuer den dieser Watchdog da ist, schaltete er sich damit
            # selbst ab. Unbekannt setzt den Timer jetzt weder zurueck noch
            # startet es ihn: war PTT vor dem CAT-Abriss an, laeuft die Uhr
            # weiter und loest aus; war das Rig ohnehin idle, bleibt es ruhig
            # (sonst wuerde ein toter rigctld im Minutentakt Fehlalarme
            # erzeugen).
            if self._last_rig.ptt is None:
                pass
            elif self._last_rig.ptt:
                if ptt_on_since is None:
                    ptt_on_since = now
                elif now - ptt_on_since > max_ptt_s + 2.0:
                    log.warning(
                        "PTT stuck on for %.1fs > max %.1fs — forcing off",
                        now - ptt_on_since, max_ptt_s,
                    )
                    try:
                        await self.rig.set_ptt(False)
                    except Exception:
                        pass
                    self.state_machine.ctx.last_lock_code = "lock.ptt_stuck"
                    self.state_machine.ctx.last_lock_params = None
                    self.state_machine.ctx.last_lock_reason = _i18n.translate(
                        "lock.ptt_stuck"
                    )
                    ptt_on_since = None
            else:
                ptt_on_since = None
            # ALC closed-loop: muss jeden Tick laufen damit die PTT-
            # Abfallflanke erkannt wird (Burst-Ende = Decision-Point).
            self._apply_alc_closed_loop()
            if self._last_rig.freq_hz is not None and self._last_rig.ptt is not None:
                self._rig_poll_ausgefallen = False
            await asyncio.sleep(1.0)

    def _apply_alc_closed_loop(self) -> None:
        """Burst-Sampler fuer den PI-Regler auf rfpower_meter.

        Sammelt waehrend PTT=on Burst-Samples von ALC (fuer den Safety-
        Watchdog + UI) und rfpower_meter (fuer den Hauptregler). Bei
        der PTT-Abfallflanke wird _apply_burst_loop_update() aufgerufen,
        das einen klassischen PI-Schritt auf dem Power-Peak fahrt.

        Sebastian + Claude haben am 2026-05-22 den vorherigen Bang-Bang-
        Regler auf ALC durch dieses Design ersetzt, weil ALC als Haupt-
        messgroesse mehrdeutig ist (peak=0% kann Sweet-Spot ODER
        Underdrive heissen). rfpower_meter ist monoton in gain.
        """
        if self._last_rig is None:
            return
        # 2026-09-06: nur EIGENE Bursts messen. Live 20:53: jemand hat am
        # Rig von Hand getastet (Abstimmen, AM/USB, Leistungsknopf) — die
        # Regelung nahm das als unsere Bursts, schnitt den Gain 0,45 -> 0,05
        # und der Guard sperrte spaeter mit dem alten 92-%-Wert.
        ptt_on = bool(self._last_rig.ptt) and self._tx_burst_active
        alc = self._last_rig.alc
        pwr_m = self._last_rig.rfpower_meter
        if ptt_on and not self._ptt_was_on:
            # PTT-Anstiegsflanke — neuen Burst beginnen, Samples leeren
            self._tx_alc_samples = []
            self._tx_pwr_samples = []
        elif ptt_on:
            if alc is not None:
                pct = int(round(max(0.0, min(1.0, alc)) * 100))
                self._tx_alc_samples.append(pct)
                # Live-Update der UI-Anzeige + Warn-Watchdog-Input
                # damit _check_alc_warn nicht auf stale Werte triggert.
                self._last_alc_pct = pct
            if pwr_m is not None:
                self._tx_pwr_samples.append(max(0.0, min(1.0, pwr_m)))
        elif not ptt_on and self._ptt_was_on:
            # PTT-Abfallflanke — Burst auswerten, einmal justieren
            self._apply_burst_loop_update()
        self._ptt_was_on = ptt_on

    def _apply_burst_loop_update(self) -> None:
        """Burst-Loop-Update: PI auf ALC mit pwr-Underdrive-Fallback.

        Architektur (Sebastian + Claude, 2026-05-22 Abend):

        1. Safety-Watchdog (immer zuerst): alc_peak > alc_safety_threshold
           → gain ×= alc_safety_factor, Integrator reset, return.

        2. Sensor-Sync-Gate: alc_peak == 0 UND pwr_peak == 0 → Hamlib
           noch nicht synchron (typisch direkt nach Service-Start) → skip.

        3. Regime-Wahl basierend auf alc_peak:
           a) alc_peak > 0 → ALC-Regime
              w = alc_target_pct / 100, y = alc_peak / 100, e = w − y.
              ALC ist im Sweet-Spot-Bereich monoton in gain (gemessen
              2026-05-22: gain 0.25..0.35 → alc 3..35) und hat klare
              Empfindlichkeit ~3 (Δalc/Δgain) — perfekte Process Variable.
           b) alc_peak == 0 UND pwr_peak < pwr_target_ratio * pwr_norm
              → PWR-Underdrive-Regime
              w = pwr_target_ratio * pwr_norm, y = pwr_peak, e = w − y.
              Das ist der Cold-Start-Fall oder massiver Underdrive, wo
              ALC noch nichts sagt aber pwr_meter klare Information gibt.
           c) alc_peak == 0 UND pwr_peak >= pwr_target_ratio * pwr_norm
              → Sweet-Spot mit Limiter inaktiv → KEIN Update.

        4. PI-Update mit klassischer Anti-Windup + I-Deadband.

        Warum nicht direkt pwr_meter als PV im Sweet-Spot? Live-Messung
        2026-05-22 abends: bei gain 0.25..0.35 saturierte pwr_meter
        auf 0.43..0.45 (Streckenverstaerkung 0.5). Mit pwr_meter als PV
        wanderte der Loop ohne stationaeren Punkt, weil der Setpoint
        physikalisch unerreichbar war. ALC dagegen ist hier exzellent
        skaliert: alc 3..35 bei gleichem gain-Bereich, Verstaerkung ~3.
        """
        if not self._tx_alc_samples and not self._tx_pwr_samples:
            return
        op = self.config.operating

        # ---- 1. Safety-Watchdog (ALC) -----------------------------------
        alc_peak = max(self._tx_alc_samples) if self._tx_alc_samples else 0
        pwr_peak = max(self._tx_pwr_samples) if self._tx_pwr_samples else 0.0
        self._last_alc_pct = alc_peak
        if alc_peak > op.alc_safety_threshold:
            new_gain = max(0.05, self._audio_gain * op.alc_safety_factor)
            if new_gain < self._audio_gain:
                log.warning(
                    "ALC-Watchdog: peak %d%% > %d%% — gain %.2f → %.2f, integrator reset",
                    alc_peak, op.alc_safety_threshold, self._audio_gain, new_gain,
                )
                self._audio_gain = new_gain
                self._pwr_integrator = 0.0
                self._maybe_persist_runtime_state()
            self._tx_alc_samples = []
            self._tx_pwr_samples = []
            return

        # ---- 2. Sensor-Sync-Gate ----------------------------------------
        if alc_peak == 0 and pwr_peak == 0.0:
            log.debug("PI: Sensor-Sync-Glitch (alc=0, pwr=0) — kein Update")
            self._tx_alc_samples = []
            self._tx_pwr_samples = []
            return

        # ---- 3. Regime-Wahl ---------------------------------------------
        pwr_norm = self._last_rig.rfpower_norm if self._last_rig else None
        if pwr_norm is None or pwr_norm < 0.05:
            self._tx_alc_samples = []
            self._tx_pwr_samples = []
            return

        underdrive_threshold = op.pwr_target_ratio * pwr_norm
        target: float
        pv: float
        regime: str
        if alc_peak > 0:
            # ALC-Regime: monoton, eindeutig — die wuenschenswerte PV.
            target = op.alc_target_pct / 100.0
            pv = alc_peak / 100.0
            regime = "ALC"
            deadband = op.alc_deadband_pct / 100.0
        elif pwr_peak < underdrive_threshold:
            # PWR-Underdrive-Regime: Cold-Start oder echter Underdrive.
            # Hier ist ALC=0 weil Audio so leise dass Limiter nicht beisst,
            # UND Power liegt deutlich unter Setting — wir muessen hoch.
            target = underdrive_threshold
            pv = pwr_peak
            regime = "PWR"
            deadband = 0.005
        else:
            # Sweet-Spot mit Limiter inaktiv (alc=0 ist hier "perfekt"):
            # pwr_meter zeigt voll-rated Power, ALC zeigt keinen Limiter-
            # Eingriff. Loop bleibt stehen.
            # Einmal je Stunde ein Lebenszeichen auf INFO. Bis 2026-09-12 lief
            # dieser Pfad nur auf DEBUG — der Regler stand seit Tagen still
            # bei gain 0,29, und ob das "konvergiert" oder "tot" hiess, war
            # von aussen nicht zu unterscheiden. (Es war konvergiert: pwr
            # 0,60 >= 0,8 x 0,698, ALC nahe null — genau der Sweet-Spot.)
            _jetzt = time.monotonic()
            if _jetzt - self._alc_sweetspot_gemeldet_at > 3600.0:
                self._alc_sweetspot_gemeldet_at = _jetzt
                log.info(
                    "PI: Sweet-Spot gehalten — gain %.2f, alc %d %%, pwr %.2f >= %.2f",
                    self._audio_gain, alc_peak, pwr_peak, underdrive_threshold,
                )
            log.debug(
                "PI: Sweet-Spot (alc=0, pwr=%.2f >= %.2f) — kein Update",
                pwr_peak, underdrive_threshold,
            )
            self._tx_alc_samples = []
            self._tx_pwr_samples = []
            return

        error = target - pv

        # ---- 4. Deadband-Skip + PI-Update -------------------------------
        # Deadband ist absolutes Leave-Alone: kein P, kein I, kein gain-
        # Update. Sebastian sah 2026-05-22 abends dass der reine I-Deadband
        # nicht reichte — der P-Anteil triggerte bei e=+0.03 (in Deadband)
        # noch Δu=+0.006 Updates, die unter |Δu|≥0.005 fielen → langsamer
        # Drift Richtung Setpoint trotz "Deadband". Mit komplettem Skip
        # bleibt der Loop STILL im Soll-Bereich.
        if abs(error) < deadband:
            self._tx_alc_samples = []
            self._tx_pwr_samples = []
            return

        # Erweiterte Sweet-Spot-Erkennung im ALC-Regime: ein Up-Step
        # (error > 0 = alc zu niedrig) ist nur dann sinnvoll wenn der
        # Rig tatsaechlich Underdrive zeigt. Wenn pwr_meter schon nahe
        # am Setting liegt, ist niedriger ALC einfach "Limiter inaktiv"
        # = der gewuenschte FT8-Arbeitspunkt. Sebastian sah 2026-05-22
        # spaetabends das Loop-Pendeln zwischen gain 0.27..0.29: alc
        # sprang gelegentlich auf 3-5 % (Limiter ueberhaupt nicht aktiv)
        # bei gain=0.27, pwr=0.43 → unnoetiger Up-Step der dann beim
        # naechsten Burst mit alc=22 wieder zurueckgeholt wurde.
        # Down-Steps bleiben immer aktiv — Splatter-Schutz ist
        # unabhaengig vom Power-Status.
        if regime == "ALC" and error > 0 and pwr_peak >= underdrive_threshold:
            log.debug(
                "PI [ALC]: alc %d %% < target aber pwr %.2f >= %.2f → Sweet-Spot, kein Up-Step",
                alc_peak, pwr_peak, underdrive_threshold,
            )
            self._tx_alc_samples = []
            self._tx_pwr_samples = []
            return

        # Anti-Windup: Integrator nicht weiter aufbauen wenn die Stell-
        # groesse am Saturation-Limit klemmt und der Fehler in die gleiche
        # Richtung zeigt.
        at_upper = self._audio_gain >= 0.999 and error > 0
        at_lower = self._audio_gain <= 0.051 and error < 0
        if not (at_upper or at_lower):
            self._pwr_integrator += error
            self._pwr_integrator = max(-0.5, min(0.5, self._pwr_integrator))

        delta_u = op.gain_loop_kp * error + op.gain_loop_ki * self._pwr_integrator
        # PWR-Regime Rate-Limiter: maximaler Δu pro Burst beschneiden.
        # Sebastian sah 2026-05-22 wie der Loop bei einem QSO mit Audio-
        # Frequenz 262 Hz (unter dem IC-7300-Bandpass) dachte "Underdrive!"
        # und in 3 Bursts gain von 0.27 auf 0.44 hochkurbelte → ALC-Spike
        # auf 54 % im 4. Burst, Watchdog-Cut. Mit Rate-Limit bekommt der
        # Watchdog 5+ Slots Zeit zu greifen statt 3.
        if regime == "PWR":
            limit = op.pwr_regime_max_delta
            if delta_u > limit:
                delta_u = limit
            elif delta_u < -limit:
                delta_u = -limit
        new_gain = max(0.05, min(1.0, self._audio_gain + delta_u))

        # Output-Deadband 0.5 % damit Quantisierungs-Mikro-Drift ausserhalb
        # des Soll-Fensters trotzdem geschluckt wird (selten relevant, aber
        # symmetrisch sicher).
        if abs(new_gain - self._audio_gain) >= 0.005:
            log.info(
                "PI [%s]: pv %.3f, sp %.3f, e %+.3f, I %+.3f, gain %.3f → %.3f",
                regime, pv, target, error, self._pwr_integrator,
                self._audio_gain, new_gain,
            )
            self._audio_gain = new_gain
            self._maybe_persist_runtime_state()

        self._tx_alc_samples = []
        self._tx_pwr_samples = []

    def _check_audio_clipping(self) -> None:
        """RX-Audio-Pegel-Watchdog — ntfy wenn dauerhaft im roten Bereich.

        Schwellwert -3 dBFS = 3 dB Headroom bis Vollausschlag. Wenn der
        Wert ≥30 s am Stück darüber liegt, läuft das Risiko von Clipping
        in den FT8-Bursts (= unbrauchbare Symbole für den Decoder).

        Throttle: max alle 30 min eine Push, sonst spamt's wenn der
        Operator den Wert sieht aber gerade nicht ans Rig kann.
        """
        slot_buf = getattr(self.decode_source, "slot_buffer", None)
        if slot_buf is None:
            return
        try:
            dbfs = slot_buf.rms_dbfs_recent()
        except Exception:
            return
        if dbfs is None:
            return

        CLIP_THRESHOLD_DBFS = -3.0
        SUSTAIN_SECONDS = 30.0
        THROTTLE_SECONDS = 30 * 60.0

        now = time.monotonic()
        if dbfs >= CLIP_THRESHOLD_DBFS:
            if self._audio_clip_since is None:
                self._audio_clip_since = now
                return
            sustained = now - self._audio_clip_since
            if sustained < SUSTAIN_SECONDS:
                return
            # Throttle: nur alle 30 min erneut pingen.
            if now - self._last_audio_clip_ntfy_at < THROTTLE_SECONDS:
                return
            self._last_audio_clip_ntfy_at = now
            asyncio.create_task(
                self._notify_audio_clipping(dbfs, sustained),
                name="audio-clip-push",
            )
        else:
            # Pegel ist wieder unter Schwelle — Watchdog zurücksetzen.
            self._audio_clip_since = None

    # ------------------------------------------------------------------ SWR / ALC warnings
    # Abstand zwischen zwei QRZ-Logbuchabgleichen. Die Daten aendern
    # sich um wenige Eintraege am Tag; ein Abgleich holt ueber 8000.
    _qrz_sync_abstand_s: typing.ClassVar[float] = 86400.0
    _SWR_FEHLT_WARNUNG_S: typing.ClassVar[float] = 900.0

    def _melde_fehlenden_swr(self) -> None:
        """Einmal melden, wenn waehrend des Sendens dauerhaft kein SWR kommt.

        Nur waehrend eines eigenen Bursts: Zwischen den Aussendungen ist ein
        fehlender Wert normal. Bleibt er auch beim Senden ueber eine
        Viertelstunde aus, arbeitet der SWR-Schutz blind — das soll im Log
        stehen, statt unbemerkt zu bleiben.
        """
        if not self._tx_burst_active:
            return
        jetzt = time.monotonic()
        if self._swr_fehlt_seit is None:
            self._swr_fehlt_seit = jetzt
            return
        if self._swr_fehlt_gemeldet:
            return
        if jetzt - self._swr_fehlt_seit < self._SWR_FEHLT_WARNUNG_S:
            return
        self._swr_fehlt_gemeldet = True
        log.warning(
            "SWR-Schutz ohne Messwert: das Rig liefert seit %.0f Minuten "
            "kein SWR, obwohl gesendet wird — der Guard kann nicht greifen",
            (jetzt - self._swr_fehlt_seit) / 60.0,
        )

    def _swr_fuer_guard(self, rig) -> float | None:
        """Der Stehwellenwert, ueber den der swr_guard vor dem Senden urteilt.

        Icom liest im Empfang 1,0, dort gilt der Schnappschuss. Beim
        FT-817/818 ist der Wert ausserhalb der Aussendung keiner: hamlib
        gibt dann einen Zwischenspeicher zurueck, der nach dem Start auf 10
        steht und den die Leistungsabfrage mit Watt ueberschreibt
        (rigs/yaesu/ft817.c, ft817_get_tx_level). Mit dem Schnappschuss
        haette der Guard dort vor der ersten Aussendung gesperrt und nach
        jeder mit 5 W wieder. Fuer solche Geraete zaehlt der letzte Wert aus
        einem eigenen Burst, hoechstens zehn Minuten alt, sonst None.
        """
        if not _rig_profil_von(self.config).leistung_ist_messwert_w:
            return rig.swr
        if self._swr_burst_proben:
            t, wert = self._swr_burst_proben[-1]
            if time.monotonic() - t <= 600.0:
                return wert
        return None

    def _swr_mittel_der_bursts(self, fenster_s: float = 180.0) -> float | None:
        """Mittel der Stehwellenwerte aus den eigenen Bursts der letzten Minuten.

        ``qso.swr_avg`` trug bis 2026-11-14 den Momentanwert beim Loggen, und
        geloggt wird im Empfang: 2764 von 2918 QSOs standen mit exakt 1,00 im
        Log, das Trend-Diagramm zeigte eine Linie. None, wenn in den Bursts
        dieses QSOs kein Wert gelesen wurde.
        """
        ab = time.monotonic() - fenster_s
        werte = [w for t, w in self._swr_burst_proben if t >= ab]
        return round(sum(werte) / len(werte), 2) if werte else None

    def _buche_swr(self, swr: float) -> None:
        """Den Stehwellenwert in die Historie schreiben.

        Die Tabelle ``swr_log`` gab es seit jeher und war nie beschrieben
        worden. Ohne Verlauf faellt eine Verschlechterung der Antenne nicht
        auf: Ein Stecker, der ueber Wochen korrodiert, oder Wasser im Kabel
        aendern das Stehwellenverhaeltnis langsam. Der Schutz greift erst
        beim Grenzwert — bis dahin sieht jeder Einzelwert unauffaellig aus.

        Nur waehrend eines eigenen Bursts: Zwischen den Aussendungen faellt
        der gemessene Wert auf den Empfangs-Vorgabewert 1,0 zurueck und
        waere gelogen. Die Settling-Periode nach dem Tasten ist beim Aufruf
        bereits abgewartet.

        Sparsam: Ein Eintrag, wenn sich der Wert merklich aendert, sonst
        hoechstens alle zehn Minuten einer als Grundlinie. Der Rig-Poll
        laeuft jede Sekunde — ungefiltert waeren das Zehntausende Zeilen
        am Tag fuer eine Groesse, die sich kaum bewegt.
        """
        if not self._tx_burst_active:
            return
        jetzt = time.monotonic()
        self._swr_burst_proben.append((jetzt, swr))
        del self._swr_burst_proben[:-600]
        if not self.db_enabled:
            return
        vorher = self._swr_log_wert
        # 0,05 statt 0,15 (2026-10-11): Seit der Tuner aus ist, misst die
        # Reihe die Antenne, und kleine Bewegungen sind das, worauf es ankommt.
        # Das Messwerk loest rund 0,01 auf.
        merklich = vorher is None or abs(swr - vorher) >= 0.05
        faellig = (jetzt - self._swr_log_at) >= 600.0
        if not (merklich or faellig):
            return
        band = self._current_band() or self.state_machine.ctx.band
        freq = getattr(self._last_rig, "freq_hz", None)
        if not band or not freq:
            return
        self._swr_log_at = jetzt
        self._swr_log_wert = swr
        try:
            asyncio.create_task(self._persist_swr(band, int(freq), float(swr)))
        except Exception:
            pass

    async def _persist_swr(self, band: str, freq_hz: int, swr: float) -> None:
        """Fail-soft — eine Messreihe darf den Sendebetrieb nie kosten."""
        try:
            from ..db.models import SwrLog
            async with session_scope() as s:
                s.add(SwrLog(ts=datetime.now(UTC), band=band,
                             freq_hz=freq_hz, swr=swr))
        except Exception as exc:
            log.debug("SWR nicht gespeichert: %s", exc)

    def _check_swr_warn(self) -> None:
        """SWR-Live-Monitor während laufender TX (PTT=True).

        Drei Stufen:
        - ``swr >= swr_max``: SWR-Runaway → **sofortiger PTT-Cut**,
          TX_LOCKED + ntfy high-priority. Pre-TX-Guard kann den
          Overshoot nicht erkennen weil ``rig.swr`` zwischen Bursts
          auf den RX-Default 1.0 zurueckfaellt; nur waehrend PTT-On
          sehen wir den echten Wert. Sebastian 2026-05-24 Audit:
          9 TX-Slots mit SWR 2.9 durchgelaufen ohne jeden Schutz.
        - ``swr_warn <= swr < swr_max`` fuer >=3s: Vorwarn-ntfy
          (Throttle 10 min).
        - ``swr < swr_warn``: Watchdogs zurueckgesetzt.
        """
        if self._last_rig is None:
            return
        swr = self._last_rig.swr
        if swr is None:
            # Stillschweigend aussteigen hiesse: Der Schutz ist aus, und
            # niemand erfaehrt es. Ein Waechter, der nie anschlaegt, sieht
            # aus wie einer, der funktioniert.
            self._melde_fehlenden_swr()
            return
        self._swr_fehlt_seit = None
        self._swr_fehlt_gemeldet = False
        op = self.config.operating
        warn = op.swr_warn
        hard = op.swr_max
        now = time.monotonic()

        # SWR-Settling-Period: erste 1.5 s nach PTT-On ignorieren wir
        # SWR-Readings, weil das IC-7300-Meter den Peak-Hold-Wert vom
        # letzten Burst noch zeigt. Sebastian 2026-05-24: nach 20m-Test
        # (SWR 2.88) hat der erste 15m-CQ-Burst den Stale-Wert ge-
        # lesen und faelschlich Runaway-Cut ausgeloest.
        SWR_SETTLING_S = 1.5
        if self._ptt_on_at > 0 and now - self._ptt_on_at < SWR_SETTLING_S:
            return

        self._buche_swr(swr)

        # Stufe 1: Hard-Runaway → sofort cut
        # 2026-09-06: nur waehrend EIGENER Bursts eingreifen. Beim Abstimmen
        # von Hand (live 20:53: SWR 2,58 am Rig) hat der Runaway-Cut PTT
        # weggeschaltet und TX gesperrt — mitten in Dads Abstimmvorgang.
        if not self._tx_burst_active:
            if swr < hard:
                self._swr_runaway_active = False
            return
        if swr >= hard:
            if self._swr_runaway_active:
                return  # bereits in diesem Burst gehandled, nicht spammen
            self._swr_runaway_active = True
            self._swr_cut_gesperrt = True
            self._stop_nr += 1
            self._tx_aufgeschoben_nr += 1
            self.state_machine.discard_pending_tx()
            log.warning(
                "SWR-Runaway: %.2f >= hard %.2f — forcing PTT off + TX_LOCKED",
                swr, hard,
            )
            # State Machine in TX_LOCKED setzen mit Reason.
            # Layer-Verletzung ist akzeptabel — der Pre-TX-Guard kann
            # den Overshoot konstruktionsbedingt nicht sehen, daher
            # muss der Orchestrator hier eingreifen.
            from ..statemachine.states import State as _State
            self.state_machine.state = _State.TX_LOCKED
            self.state_machine.ctx.last_lock_reason = (
                f"swr_guard: SWR {swr:.2f} ueber Limit {hard:.2f} "
                "— Antenne pruefen (Live-Cut waehrend TX)"
            )
            # PTT direkt abdrehen — nicht auf naechsten Slot warten
            asyncio.create_task(self._handle_swr_runaway(swr, hard),
                                name="swr-runaway-cut")
            return

        # Reset Runaway-Flag wenn wir wieder unter hard sind
        if self._swr_runaway_active and swr < hard:
            self._swr_runaway_active = False

        # Stufe 2: Vorwarn-Range
        if warn <= swr < hard:
            if self._swr_warn_since is None:
                self._swr_warn_since = now
                return
            if now - self._swr_warn_since < 3.0:
                return
            if now - self._last_swr_warn_ntfy_at < 600.0:
                return
            self._last_swr_warn_ntfy_at = now
            asyncio.create_task(self._notify_swr_warn(swr, warn, hard),
                                name="swr-warn-push")
        else:
            self._swr_warn_since = None

    async def _handle_swr_runaway(self, swr: float, hard: float) -> None:
        """Sofortiger PTT-Cut + ntfy bei SWR-Runaway."""
        try:
            await self.rig.set_ptt(False)
        except Exception as exc:
            log.warning("SWR-Runaway: set_ptt(False) failed: %s", exc)
        ntfy = self.integrations.ntfy
        if ntfy is None or not ntfy.enabled:
            return
        await ntfy.notify(
            _t("push.swr_runaway_msg", swr=f"{swr:.2f}", hard=f"{hard:.2f}"),
            title=_t("push.swr_runaway_title"),
            priority="high",
            tags=["rotating_light"],
        )

    async def _notify_swr_warn(self, swr: float, warn: float, hard: float) -> None:
        ntfy = self.integrations.ntfy
        if not (ntfy and ntfy.enabled):
            return
        msg = _t(
            "push.swr_warn_msg",
            swr=f"{swr:.2f}", warn=f"{warn:.2f}", hard=f"{hard:.2f}",
        )
        try:
            await ntfy.notify(
                msg,
                title=_t("push.swr_warn_title"),
                priority="default",
                tags=["warning"],
            )
        except Exception as exc:
            log.warning("swr-warn ntfy push failed: %s", exc)

    def _check_alc_warn(self) -> None:
        """Vorwarn-Stufe für ALC. Analoge Logik zu _check_swr_warn."""
        if self._last_alc_pct is None:
            return
        alc = self._last_alc_pct
        op = self.config.operating
        warn = op.alc_warn
        # alc_max=0 ist der Default (ALC-Closed-Loop trimmt selbst).
        # Wenn alc_max=0 → Hard-Lock wäre quasi immer scharf. Wir
        # behandeln 0 als "Hard-Lock aus" → nur Warn aktiv.
        hard = op.alc_max if op.alc_max > 0 else 100
        now = time.monotonic()
        if warn <= alc < hard:
            if self._alc_warn_since is None:
                self._alc_warn_since = now
                return
            if now - self._alc_warn_since < 3.0:
                return
            if now - self._last_alc_warn_ntfy_at < 600.0:
                return
            self._last_alc_warn_ntfy_at = now
            asyncio.create_task(self._notify_alc_warn(alc, warn), name="alc-warn-push")
        else:
            self._alc_warn_since = None

    async def _notify_alc_warn(self, alc: int, warn: int) -> None:
        ntfy = self.integrations.ntfy
        if not (ntfy and ntfy.enabled):
            return
        msg = _t("push.alc_warn_msg", alc=alc, warn=warn)
        try:
            await ntfy.notify(
                msg,
                title=_t("push.alc_warn_title"),
                priority="default",
                tags=["warning"],
            )
        except Exception as exc:
            log.warning("alc-warn ntfy push failed: %s", exc)

    async def _notify_audio_clipping(self, dbfs: float, sustained_s: float) -> None:
        """ntfy-Push beim RX-Pegel-Clipping-Watchdog."""
        ntfy = self.integrations.ntfy
        if not (ntfy and ntfy.enabled):
            return
        msg = _t("push.clipping_msg", dbfs=f"{dbfs:.1f}", secs=int(sustained_s))
        try:
            await ntfy.notify(
                msg,
                title=_t(
                    "push.clipping_title",
                    host=self.config.operating.public_hostname or "Pi",
                ),
                priority="default",  # nicht urgent — Decoder funktioniert noch
                tags=["loud_sound"],
            )
        except Exception as exc:
            log.warning("audio-clipping ntfy push failed: %s", exc)

    # ------------------------------------------------------------------ runtime state
    def _load_runtime_state(self) -> None:
        """Read persisted runtime-state (audio_gain, tx_power_w) at start().

        Silent no-op if file missing or unreadable — we just keep
        the config-defaults already loaded.
        """
        try:
            raw = self._runtime_state_path.read_text(encoding="utf-8")
            data = json.loads(raw)
            persisted = self._persisted_gain_for_rig(data, self.config.rig.model)
            if persisted is not None:
                log.info("runtime_state: loaded audio_gain %.2f for %s (config-default was %.2f)",
                         persisted, self.config.rig.model, self._audio_gain)
                self._audio_gain = persisted
                self._last_persisted_gain = persisted
                self._last_persisted_gain_at = time.monotonic()
            # Zeitpunkt des letzten QRZ-Logbuchabgleichs. Ohne ihn lief der
            # 24-Stunden-Zyklus nach jedem Neustart neu — 81-mal in 48
            # Stunden statt zweimal, jedes Mal ueber 8000 Datensaetze.
            try:
                self._qrz_sync_at = float(data.get("qrz_sync_at") or 0.0)
                self._upload_stau_gemeldet_at = float(
                    data.get("upload_stau_gemeldet_at") or 0.0)
                self._maintenance_at = float(data.get("maintenance_at") or 0.0)
                self._rig_weg_seit = float(data.get("rig_weg_seit") or 0.0)
            except Exception:
                self._qrz_sync_at = 0.0
                self._upload_stau_gemeldet_at = 0.0
                self._maintenance_at = 0.0
            # Betriebsart, in der die Station zuletzt lief. start() nimmt
            # sie nur, wenn der Autopilot die Betriebsart fuehrt.
            modus = data.get("digital_mode")
            self._betriebsart_aus_state = modus if modus in ("FT8", "FT4") else None
            # tx_power_w: Sebastian 2026-05-24 — jetzt im runtime_state
            # statt in operator.default_power_w (siehe handle_tx_power).
            persisted_pwr = data.get("tx_power_w")
            if persisted_pwr is not None:
                try:
                    pw = int(persisted_pwr)
                    max_w = self.config.rig.effective_max_power_w
                    if 1 <= pw <= max_w:
                        log.info("runtime_state: loaded tx_power_w %dW "
                                 "(config-default was %dW)",
                                 pw, self._tx_power_w)
                        self._tx_power_w = pw
                        # 2026-09-09: merken, dass die Leistung vom Benutzer
                        # kommt — der Boot-Floor klemmt sie dann nicht auf die
                        # Haelfte, sondern hoechstens auf das Klassenlimit.
                        self._tx_power_from_state = True
                except (TypeError, ValueError):
                    pass
        except FileNotFoundError:
            pass
        except Exception as exc:
            log.warning("runtime_state load failed: %s", exc)

    @staticmethod
    def _persisted_gain_for_rig(data: dict, model: str) -> float | None:
        """Gain fuer DIESES Rig-Modell aus dem Runtime-State (Audit C5).

        Der Gain ist eine Eigenschaft der Audio-Kette (USB-CODEC-Pegel
        des Rigs), nicht der Box. Ein fuer den IC-7300 eingeregelter Wert
        kann den IC-705 uebersteuern. Reihenfolge: per-Rig-Eintrag, sonst
        der alte modell-lose Schluessel "audio_gain" (Bestandsdateien) —
        der wird beim naechsten Persist unter dem aktuellen Modell
        abgelegt.
        """
        by_rig = data.get("audio_gain_by_rig")
        if isinstance(by_rig, dict) and model in by_rig:
            try:
                g = float(by_rig[model])
            except (TypeError, ValueError):
                g = -1.0
            if 0.05 <= g <= 1.0:
                return g
            return None
        try:
            legacy = float(data.get("audio_gain", -1.0))
        except (TypeError, ValueError):
            return None
        return legacy if 0.05 <= legacy <= 1.0 else None

    def _maybe_persist_runtime_state(self, force: bool = False) -> None:
        """Write runtime-state (audio_gain, tx_power_w) to disk.

        Throttle-Regel: nur schreiben wenn |gain - last_persisted| ≥ 0.02
        ODER mindestens 60 s seit letztem Write — vermeidet Flash-Wear
        ohne den persistierten Wert zu sehr hinter dem live-Wert
        zurückbleiben zu lassen. ``force=True`` umgeht das Throttle
        (z.B. wenn der User explizit den TX-Power-Slider bewegt).
        """
        now = time.monotonic()
        if not force:
            delta = abs(self._audio_gain - self._last_persisted_gain)
            if delta < 0.02 and (now - self._last_persisted_gain_at) < 60.0:
                return
        try:
            self._runtime_state_path.parent.mkdir(parents=True, exist_ok=True)
            # Bestehende per-Rig-Eintraege anderer Modelle mitnehmen.
            by_rig: dict[str, float] = {}
            try:
                prev = json.loads(self._runtime_state_path.read_text(encoding="utf-8"))
                if isinstance(prev.get("audio_gain_by_rig"), dict):
                    by_rig = dict(prev["audio_gain_by_rig"])
            except Exception:
                pass
            by_rig[self.config.rig.model] = round(self._audio_gain, 3)
            tmp = self._runtime_state_path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps({
                    # Alter Schluessel bleibt fuer aeltere Versionen lesbar.
                    "audio_gain": round(self._audio_gain, 3),
                    "audio_gain_by_rig": by_rig,
                    "tx_power_w": int(self._tx_power_w),
                    # Wann zuletzt das QRZ-Logbuch geholt wurde. Ohne diesen
                    # Wert lief der 24-Stunden-Abgleich nach jedem Neustart
                    # neu — 81-mal in 48 Stunden statt zweimal.
                    "qrz_sync_at": round(self._qrz_sync_at, 0),
                    # Wann zuletzt ein Upload-Stau gemeldet wurde. Ohne
                    # diesen Wert begaenne die Meldefrist nach jedem
                    # Neustart von vorn.
                    "upload_stau_gemeldet_at": round(
                        self._upload_stau_gemeldet_at, 0),
                    # Ohne diesen Wert lief die "taegliche" Wartung fuenf
                    # Minuten nach jedem Neustart erneut.
                    "maintenance_at": round(self._maintenance_at, 0),
                    "rig_weg_seit": round(self._rig_weg_seit, 0),
                    # Die Betriebsart, in der die Station gerade laeuft. Der
                    # Autopilot aendert sie nur im Speicher; ohne diesen Wert
                    # begann jeder Neustart in der Betriebsart der Config.
                    "digital_mode": self._valid_digital_mode(
                        self.config.operating.mode),
                }),
                encoding="utf-8",
            )
            tmp.replace(self._runtime_state_path)
            self._last_persisted_gain = self._audio_gain
            self._last_persisted_gain_at = now
        except Exception as exc:
            log.warning("runtime_state persist failed: %s", exc)

    _chrony: ChronyStatus | None = field(default=None, init=False)

    def _detect_pile_ups(
        self, decodes: list, rarity_scores: dict[str, int]
    ) -> set[str]:
        """v0.19.0 — Pile-Up-Detection aus aktuellen Slot-Decodes.

        Zwei Indikatoren machen einen Pile-Up wahrscheinlich:

        1. **Rare-DXCC-Threshold**: rarity_score >= 70 → automatisch
           als Pile-Up-Verdacht markiert. Sebastian-Setup (Klasse E,
           50 W, fixed Antenne) hat bei Top-rare-DX <5% Erfolgsrate.

        2. **Anrufer im Slot davor**: vier oder mehr Stationen haben den
           CQ-Rufer im vorigen Slot adressiert.

        Output: set normalisierter Calls die "in Pile-Up" sind.
        """
        pile_ups: set[str] = set()
        # Pass 1: rare-DX-Auto-Flag
        for d in decodes:
            if not d.call_from or d.call_to is not None:
                continue
            if not (d.message or "").startswith("CQ"):
                continue
            norm = d.call_from.upper()
            if rarity_scores.get(norm, 0) >= 70:
                pile_ups.add(norm)
        # Pass 2: Wie viele haben ihn im Slot davor angerufen?
        # FT8-Stationen senden abwechselnd: Wer auf ein CQ antwortet, sendet
        # im Gegenslot. Bis 2026-11-14 wurden Rufzeichen in ±50 Hz um das CQ
        # im SELBEN Slot gezaehlt; dort senden die Anrufer nie, gemessen
        # wurde also nur Gedraenge unter gleichzeitig Sendenden. Jetzt zaehlt,
        # wer ihn im vorigen Slot adressiert hat, auf welcher Frequenz auch
        # immer.
        davor = self._slot_history[-1] if self._slot_history else []
        anrufer: dict[str, set[str]] = defaultdict(set)
        for d in davor:
            if d.call_from and d.call_to:
                anrufer[d.call_to.upper()].add(d.call_from.upper())
        eigener = (self.config.operator.callsign or "").upper()
        for d in decodes:
            if not d.call_from or d.call_to is not None:
                continue
            if not (d.message or "").startswith("CQ"):
                continue
            norm = d.call_from.upper()
            if len(anrufer.get(norm, set()) - {eigener}) >= 4:
                pile_ups.add(norm)
        return pile_ups

    def _compute_slot_parity(self, tick) -> str:
        """v0.15.0 — Slot-Parity ('even' oder 'odd') aus SlotTick ableiten.

        Robust gegen die +/-0.0005s-Boundary-Jitter der SlotClock (siehe
        state_machine.on_slot_tick fuer den round()-Workaround).
        """
        if tick is None:
            return "even"
        slot_seconds = getattr(tick, "slot_seconds", None) or 15.0
        try:
            n = round(tick.posix / slot_seconds)
        except Exception:
            return "even"
        return "even" if n % 2 == 0 else "odd"

    def _current_band(self) -> str | None:
        """Welches Band aus self.config.bands trifft auf rig.freq_hz zu?

        Sebastian 2026-05-23: QSO mit IS0YHV wurde als 20m geloggt obwohl
        wir auf 21074 (15m) standen. Ursache: DecodePipeline.band_hint
        wurde beim Boot auf config.bands[0]=20m fest verdrahtet und nicht
        beim Band-Switch nachgezogen. Wir leiten das Band jetzt zentral
        aus der Rig-Dial-Frequenz ab (±50 kHz Toleranz, FT8-Subband ist
        eng) — und nutzen das in _do_log_qso UND als band_hint-Override
        fuer die Decode-Pipeline.
        """
        if self._last_rig.freq_hz is None:
            return None
        band = self._band_for_rig_freq(self._last_rig.freq_hz)
        return band.name if band is not None else None

    def _context_health(self) -> dict[str, int]:
        """Fuellstand jeder Datenquelle, auf die sich der Picker stuetzt.

        Antwort auf eine berechtigte Frage: Entscheidet die Station auf
        Grundlage echter Daten — oder auf leeren Tabellen? Am 2026-09-11
        stellte sich heraus, dass das Kontinent-Verzeichnis fuer die
        aktuellen Kandidaten praktisch immer leer war, weil es aus den
        Decodes des vorigen Slots gebaut wurde. Ein scharfes Gate hat
        deshalb monatelang nichts getan.

        Die Werte sind absichtlich roh (Anzahl Eintraege). Was davon "zu
        wenig" ist, haengt vom Band und der Tageszeit ab.

        **Zur Lesart:** Die ersten fuenf Zeilen sind Momentwerte aus dem
        zuletzt verarbeiteten Slot. In einem Sende-Slot hoert die Station
        nichts, dort stehen sie zu Recht auf null — eine einzelne Messung
        sagt also nichts. Aussagekraeftig sind sie nur ueber mehrere Slots
        hinweg. Die Quellen aus der Datenbank dagegen muessen dauerhaft
        stehen; eine Null ist dort immer ein Befund. ``psk_hoert_uns``
        braucht nach einem Neustart rund zwei Minuten bis zum ersten Abruf,
        ``slot_paritaet_gelernt`` faengt bei null an und waechst erst mit
        drei Decodes je Station.
        """
        c = self.state_machine.ctx
        def _n(wert) -> int:
            try:
                return len(wert or ())
            except Exception:
                return 0
        return {
            # pro Slot aus den aktuellen Decodes (leer = Band still)
            # ACHTUNG beim Lesen: die naechsten vier Zahlen gelten fuer den
            # ZULETZT verarbeiteten Slot, nicht kumuliert. Sie werden aus den
            # CQ-Rufen dieses Slots neu aufgebaut, und ein Slot ohne CQ-Ruf
            # ist voellig normal — vormittags auf 20 m kommen die reihenweise
            # vor. Eine Null heisst hier also "gerade nichts zu tun gehabt",
            # nicht "Datenquelle kaputt". Am 2026-09-12 sah das beim Nachsehen
            # nach einem Totalausfall der DXCC-Zuordnung aus; drei Slots
            # spaeter standen wieder Werte drin.
            "kontinent_je_call": _n(getattr(c, "call_to_continent", None)),
            "dxcc_je_call": _n(getattr(c, "call_to_dxcc", None)),
            "standort_je_call": _n(getattr(c, "call_to_latlon", None)),
            "rarity_je_call": _n(getattr(c, "rarity_scores", None)),
            "pile_up_erkannt": _n(getattr(c, "pile_up_calls", None)),
            # aus der Datenbank beim Start (muessen dauerhaft stehen).
            # gearbeitete_calls startet mit dem lokalen Logbuch und springt
            # rund eine Minute spaeter auf den vollen Stand, wenn der
            # QRZ-Sync die Historie nachgezogen hat (110 -> 6153 am
            # 2026-09-11). In dieser Minute ist der Wert also klein, ohne
            # dass etwas fehlt.
            "gearbeitete_calls": _n(getattr(c, "worked", None)),
            "soft_blacklist": _n(getattr(c, "soft_blacklist", None)),
            # Restlaufzeit der strengen Auswahl in Minuten, 0 = aus.
            # Ohne diese Zahl war von aussen nicht zu sehen, ob sie je greift.
            "strenge_auswahl_min": max(0.0, round(
                (getattr(c, "hunt_strict_until", 0.0)
                 - datetime.now(UTC).timestamp()) / 60.0, 1)),
            "wunschliste": _n(getattr(c, "watchlist_calls", None)),
            "kontinent_quoten": _n(getattr(c, "continent_success", None)),
            # gelernt bzw. abgerufen, beginnt nach einem Neustart leer
            "slot_paritaet_gelernt": _n(getattr(c, "op_slot_parity", None)),
            "psk_hoert_uns": _n(getattr(c, "psk_heard_us", None)),
            "qso_cooldowns": _n(getattr(c, "worked_until", None)),
        }

    async def _refresh_decode_context(self, decodes: list) -> None:
        """Nachschlagetabellen fuer den Picker — aus den AKTUELLEN Decodes.

        Bis 2026-09-11 lief das in :meth:`_refresh_hardware_state`, also als
        erster Schritt des Slots — bevor der Decoder ueberhaupt gefragt war.
        Gearbeitet wurde daher mit ``self._last_decodes``, den Rufern des
        *vorigen* Slots. Weil FT8-Stationen abwechselnd senden, sind das
        groesstenteils andere Stationen: An diesem Tag waren nur **5,3 %**
        der CQ-Rufer eines Slots schon im Slot davor zu hoeren.

        Damit standen Kontinent, DXCC, Rarity und Standort fuer die
        tatsaechlichen Kandidaten fast nie zur Verfuegung. Das
        Kontinent-Gate hat deshalb nie gegriffen (14 Anrufe nach Nordamerika
        an einem Tag, bei 4 % Abschlussquote und scharfem Gate), und die
        Tiers new_dxcc, dxcc_rarity, grayline und active_hour liefen ins
        Leere. Auch die Pile-Up-Erkennung zaehlte die Anrufer des falschen
        Slots.
        """
        # lonely_cq: gleichparitaetiger Slot davor (h[-2]) und der Slot
        # dazwischen (h[-1]); der aktuelle haengt noch nicht in der Historie.
        # Bis 2026-11-14 stand das in _refresh_hardware_state, also vor dem
        # Decode: Gerechnet wurde mit dem vorigen Slot, im Kontext standen
        # immer die einsamen Rufer der Gegenparitaet, nie die aktuellen. Es
        # ist derselbe Fehler, der fuer den Rest dieser Methode am 11.09.
        # behoben wurde.
        h = self._slot_history
        self.state_machine.ctx.lonely_cq_calls = detect_lonely_cqs(
            decodes,
            h[-1] if len(h) >= 1 else None,
            h[-2] if len(h) >= 2 else None,
        )
        new_dxcc: set[str] = set()
        call_to_dxcc: dict[str, str] = {}
        call_to_latlon: dict[str, tuple[float, float]] = {}
        call_to_continent: dict[str, str] = {}  # v0.16.0
        rarity_scores: dict[str, int] = {}
        if self.integrations.cty is not None:
            # Lazy-Import damit Tests ohne dxcc_rarity-Daten nicht failen
            try:
                from ..integrations.dxcc_rarity import (
                    rarity_for,
                    rarity_for_entity,
                )
            except ImportError:
                rarity_for = lambda _c: 0  # type: ignore[assignment]
                rarity_for_entity = lambda _p: 0  # type: ignore[assignment]
            for d in decodes:
                call = d.call_from
                if not call or d.call_to is not None:
                    continue
                if not (d.message or "").startswith("CQ"):
                    continue
                norm = call.upper()
                # Grid aus dem Decode hat Vorrang vor der Landesmitte aus
                # cty.dat. Die liegt bei grossen Laendern weit daneben —
                # gemessen am 2026-09-12 ueber 1223 Ziele: Nordamerika im
                # Median 1130 km, Ozeanien bis 6265 km. Das Grayline-Fenster
                # ist +-6 Grad Sonnenhoehe, gut eine halbe Stunde; 1000 km
                # Ost-West sind eine Stunde Sonnenzeit. Der Grayline-Tier
                # traf ausserhalb Europas also zufaellig.
                if d.grid and len(d.grid) >= 4:
                    try:
                        call_to_latlon[norm] = locator_to_latlon(d.grid[:4])
                    except Exception:
                        pass
                rec = self.integrations.cty.lookup(call)
                if rec is not None:
                    call_to_dxcc[norm] = rec.entity.name
                    if rec.entity.name not in self._worked_dxccs:
                        new_dxcc.add(call)
                    # v0.14.0 Grayline-Tier: Lat/Lon der DXCC-Entity
                    # cachen damit der Tier ohne weiteren Lookup auskommt.
                    if (norm not in call_to_latlon
                            and rec.entity.lat is not None and rec.entity.lon is not None):
                        call_to_latlon[norm] = (rec.entity.lat, rec.entity.lon)
                    # v0.16.0 Hour-of-Day-Tier: Continent cachen
                    if rec.entity.continent:
                        call_to_continent[norm] = rec.entity.continent
                # Rarity-Score (0..100) per Call — basiert auf cty-prefix
                # fallback, daher unabhängig vom cty-Lookup verfügbar.
                # Zwei Wege, weil keiner allein reicht: ueber den
                # Rufzeichen-Praefix (findet BS7H, das cty.dat nicht als
                # eigene Entitaet fuehrt) und ueber das cty-Kuerzel (findet
                # FT/w = Crozet, das als FT8WW funkt und ueber keinen
                # Praefix erreichbar war). Das Maximum gewinnt.
                score = rarity_for(call)
                if rec is not None:
                    score = max(score, rarity_for_entity(
                        getattr(rec.entity, "primary_prefix", None)))
                if score > 0:
                    rarity_scores[norm] = score
        self.state_machine.ctx.new_dxcc_calls = new_dxcc
        self.state_machine.ctx.call_to_dxcc = call_to_dxcc
        self.state_machine.ctx.call_to_latlon = call_to_latlon
        self.state_machine.ctx.call_to_continent = call_to_continent
        self.state_machine.ctx.rarity_scores = rarity_scores
        # Pile-Up-Erkennung aus denselben, aktuellen Decodes.
        self.state_machine.ctx.pile_up_calls = self._detect_pile_ups(
            decodes, rarity_scores,
        )

    async def _refresh_hardware_state(self, tick: SlotTick) -> None:
        """Materialise the current :class:`HardwareState` for the guards."""
        from ..util.system_health import _read_cpu_temp  # local import: Pi-only path

        try:
            self._chrony = await read_chrony_tracking()
        except Exception:
            self._chrony = None

        await self._bandwechsel_pruefen(self._current_band(), "slot")

        gps = self.gps.snapshot
        rig = self._last_rig
        cpu_temp = _read_cpu_temp()

        # Decode-Pipeline-band_hint nachfuehren falls der User das Band
        # gewechselt hat. Wirkt sich auf neue Decodes/Heard/Qso-Rows aus.
        current_band = self._current_band()
        if current_band is not None:
            cur_hint = getattr(self.decode_source, "band_hint", None)
            if cur_hint != current_band:
                try:
                    self.decode_source.band_hint = current_band
                    log.info("band_hint sync: %s → %s (rig freq %s Hz)",
                             cur_hint, current_band, self._last_rig.freq_hz)
                except Exception:
                    # decode_source ist auf manchen Testpfaden ein
                    # Closure ohne settable Attribut — dann ignorieren
                    pass

        # Auto-QTH from GPS (architecture.md §6.4). Welcher Locator gilt,
        # entscheidet aktueller_locator(); hier nur den GPS-Stand nachfuehren.
        gps_grid = None
        if gps.lat is not None and gps.lon is not None:
            try:
                gps_grid = latlon_to_locator(gps.lat, gps.lon, precision=6)
            except Exception:
                gps_grid = None
        self._gps_locator = gps_grid
        standort = self.aktueller_locator()
        if standort:
            self.state_machine.ctx.my_grid = standort

        # Mirror the worked-set into the state machine for the hunting-picker
        self.state_machine.ctx.worked = self._worked_calls
        # Filter-Flags aus der Config in den State-Machine-Context
        # spiegeln — der Hunting-Picker liest sie pro Slot.
        self.state_machine.ctx.skip_worked = self.config.operating.hunt_skip_worked
        self.state_machine.ctx.dxcc_only_mode = self.config.operating.hunt_dxcc_only
        self.state_machine.ctx.hunt_snr_floor_db = self.config.operating.hunt_snr_floor_db
        self.state_machine.ctx.hunt_respect_directed_cq = bool(
            getattr(self.config.operating, "hunt_respect_directed_cq", True)
        )
        self.state_machine.ctx.hunt_reply_quiet_freq = bool(
            getattr(self.config.operating, "hunt_reply_quiet_freq", False)
        )
        self.state_machine.ctx.hunt_reply_edge_dodge = bool(
            getattr(self.config.operating, "hunt_reply_edge_dodge", True)
        )
        self.state_machine.ctx.hunt_skip_late_finds = bool(
            getattr(self.config.operating, "hunt_skip_late_finds", True)
        )
        # 2026-09-07 Hunting-Strategie
        _op = self.config.operating
        self.state_machine.ctx.hunt_weak_snr_db = int(getattr(_op, "hunt_weak_snr_db", -13))
        self.state_machine.ctx.hunt_weak_requires_psk = bool(getattr(_op, "hunt_weak_requires_psk", False))
        # Erwartungswert-Modell: Wertfaktoren und Zeitkosten aus der Config;
        # Tabelle und p_cq kommen aus _refresh_p_tabelle (alle 30 min).
        from ..analyse.erwartungswert import Wertfaktoren as _Wf
        self.state_machine.ctx.ew_faktoren = _Wf(
            new_dxcc=float(getattr(_op, "hunt_ew_wert_new_dxcc", 3.0)),
            new_dxcc_band=float(getattr(_op, "hunt_ew_wert_new_dxcc_band", 1.5)),
            new_grid=float(getattr(_op, "hunt_ew_wert_new_grid", 1.3)),
            watchlist=float(getattr(_op, "hunt_ew_wert_watchlist", 5.0)),
            rarity=float(getattr(_op, "hunt_ew_wert_rarity", 2.0)),
        )
        self.state_machine.ctx.ew_anruf_s = float(getattr(_op, "hunt_ew_anruf_s", 90.0))
        if self._p_cq_gemessen is None:
            self.state_machine.ctx.p_cq = float(getattr(_op, "hunt_ew_p_cq_default", 0.015))
        self.state_machine.ctx.hunt_cq_fallback = bool(getattr(_op, "hunt_cq_fallback", True))
        self.state_machine.ctx.hunt_cq_fallback_after_slots = int(getattr(_op, "hunt_cq_fallback_after_slots", 2))
        self.state_machine.ctx.hunt_cq_fallback_max_cqs = int(getattr(_op, "hunt_cq_fallback_max_cqs", 20))
        self.state_machine.ctx.hunt_cq_fallback_pause_min = int(getattr(_op, "hunt_cq_fallback_pause_min", 10))
        self.state_machine.ctx.hunt_cq_fallback_pause_max_min = int(getattr(_op, "hunt_cq_fallback_pause_max_min", 60))
        self.state_machine.ctx.hunt_continent_gate = bool(getattr(_op, "hunt_continent_gate", True))
        self.state_machine.ctx.hunt_continent_gate_pct = float(getattr(_op, "hunt_continent_gate_pct", 5.0))
        self.state_machine.ctx.hunt_reply_ab_test = bool(getattr(_op, "hunt_reply_ab_test", False))
        # Unser Kontinent fuer den Directed-CQ-Filter (aus cty.dat, per Slot
        # billig — Lookup ist ein Dict).
        try:
            cty = self.integrations.cty
            my_call = self.state_machine.ctx.tx_callsign or self.config.operator.callsign
            rec = cty.lookup(my_call) if cty else None
            self.state_machine.ctx.my_continent = rec.entity.continent if rec else None
        except Exception:
            self.state_machine.ctx.my_continent = None
        self.state_machine.ctx.hunt_profile = self.config.operating.hunt_profile
        self.state_machine.ctx.mode = (
            self.config.operating.mode
            if self.config.operating.mode in ("FT8", "FT4")
            else "FT8"
        )
        self.state_machine.ctx.hunt_sole_min_snr_db = (
            self.config.operating.hunt_sole_min_snr_db
        )
        self.state_machine.ctx.hunt_sole_min_psk_snr_db = (
            self.config.operating.hunt_sole_min_psk_snr_db
        )
        self.state_machine.ctx.hunt_sole_dx_gate = bool(
            getattr(self.config.operating, "hunt_sole_dx_gate", False)
        )
        self.state_machine.ctx.hunt_sole_dx_km = int(
            getattr(self.config.operating, "hunt_sole_dx_km", 4000)
        )
        self.state_machine.ctx.hunt_strict_min_snr_db = (
            self.config.operating.hunt_strict_min_snr_db
        )
        self.state_machine.ctx.hunt_strict_min_psk_snr_db = (
            self.config.operating.hunt_strict_min_psk_snr_db
        )
        self.state_machine.ctx.hunt_poor_run_window = self.config.operating.hunt_poor_run_window
        self.state_machine.ctx.hunt_poor_run_min_successes = (
            self.config.operating.hunt_poor_run_min_successes
        )
        self.state_machine.ctx.hunt_poor_run_strict_s = (
            self.config.operating.hunt_poor_run_strict_min * 60
        )
        self.state_machine.ctx.hunt_audio_freq_min_hz = self.config.operating.hunt_audio_freq_min_hz
        self.state_machine.ctx.hunt_audio_freq_max_hz = self.config.operating.hunt_audio_freq_max_hz
        self.state_machine.ctx.cq_tx_slot_parity = self.config.operating.cq_tx_slot_parity
        # v0.10.0 Hunt-Priority-Tiers: Reihenfolge aus Config in den ctx
        # spiegeln. User kann via UI permutieren — hier wird's pro Slot
        # frisch eingelesen damit Änderungen ohne Restart greifen.
        self.state_machine.ctx.hunt_priority = list(self.config.operating.hunt_priority)
        # v0.11.0 Tail-End-Hunter: Toggle pro Slot spiegeln. Detection
        # + Synth-Injection im State-Machine-Pfad sind no-op wenn aus.
        self.state_machine.ctx.tail_end_hunter_enabled = (
            self.config.operating.tail_end_hunter_enabled
        )
        # New-DXCC-Set für den Hunting-Picker bauen: alle aktuell
        # dekodierten CQ-Calls deren Country wir noch nicht gearbeitet
        # haben. Plus call_to_dxcc-Mapping für 5BWAS-Tier (jeden CQ-Call
        # auf seine DXCC-Entität mappen) und rarity_scores für den
        # DXCC-Rarity-Tier.
        # v0.16.0 active_continent_hours aus DB-Aggregat
        self.state_machine.ctx.active_continent_hours = set(self._active_continent_hours)
        # v0.14.0 Band-Conditions aus hamqsl-Cache spiegeln. Daten werden
        # vom HamQslClient mit 30-min-TTL gecached, hier ist's also ein
        # billiger Memory-Read. Wenn Client gerade keine Daten hat → leere
        # Dicts → Tier liefert 0.
        self.state_machine.ctx.band_conditions_day = dict(self._band_conditions_day)
        self.state_machine.ctx.band_conditions_night = dict(self._band_conditions_night)
        # Watchlist-Mirror
        self.state_machine.ctx.watchlist_calls = set(self._watchlist_calls)
        # v0.15.0 Soft-Blacklist + Slot-Parity in ctx spiegeln
        self.state_machine.ctx.soft_blacklist = set(self._soft_blacklist)
        self.state_machine.ctx.op_slot_parity = dict(self._op_slot_parity)
        # v0.17.0 Buddy-Seen: (call, band) Set in ctx spiegeln
        self.state_machine.ctx.worked_call_band = set(self._worked_call_band)
        # v0.18.0 Freq-Reputation in ctx spiegeln fuer Smart-CQ-Picker
        self.state_machine.ctx.freq_reputation = dict(self._freq_reputation)
        # 2026-09-06: eigener Call + aktueller QSO-Partner immer in der
        # Known-Call-Tabelle — sonst faellt eine schwache Antwort AN UNS,
        # die erst OSD/Feinsync liefert, am Known-Call-Gate durch, wenn
        # wir den Partner in dieser Session noch nie selbst decodiert
        # haben (z. B. nach einem Neustart mitten im QSO).
        try:
            from ..decode.ft8_native import lib as _hint_lib
            for _c in (self.state_machine.ctx.tx_callsign, self.state_machine.ctx.callsign,
                       getattr(self.state_machine.qso, "their_call", None)):
                if _c:
                    _hint_lib.ft8_shim_hash_table_save(str(_c).upper().encode("ascii", "ignore"), 0)
        except Exception:
            pass
        # Das Band, auf dem das Rig steht. Bis 2026-11-14 setzte niemand
        # ctx.band; es blieb beim Vorgabewert "20m". "Neues Land auf diesem
        # Band", "neues Feld auf diesem Band" und die Frequenz-Reputation
        # rechneten deshalb auf jedem Band mit der 20-m-Liste: Am MK2 auf
        # 15 m galt jede Station als neu.
        self.state_machine.ctx.band = self._current_band() or self.state_machine.ctx.band
        # PSK-Reciprocity: aktueller Set "wer hat uns recently gehört".
        # Wird vom _psk_reciprocity_refresh-Loop periodisch upgedated;
        # hier nur in den ctx kopieren damit der Picker O(1) lookup hat.
        self.state_machine.ctx.psk_heard_us = set(self._psk_heard_us_cache)
        self.state_machine.ctx.psk_snr = dict(self._psk_snr_cache)  # v0.64.0 telemetry
        # marine_calls + worked_dxcc_band werden beim Boot/Operator-Switch
        # gesetzt — siehe _refresh_worked_sets. Hier nicht jeden Slot
        # neu laden (statische Daten).

        self._hardware_state = self._hardware_snapshot(rig, cpu_temp)
        self._buche_rauschen(rig)
        if self._erste_hw_messung_offen:
            self._erste_hw_messung_offen = False
            self._loese_startsperre()

    def _hardware_snapshot(self, rig: RigSnapshot, cpu_temp: float | None) -> HardwareState:
        # Synchron heisst: chronyd hat eine Quelle (Stratum 1 bis 15, Leap
        # nicht "Not synchronised"), s. ChronyStatus.synchronisiert. Ohne
        # Quelle meldet chronyc Stratum 0 und Abweichung 0,000 s; das galt
        # hier bis 2026-11-14 als synchron. None = chronyc hat gar nicht
        # geantwortet, ebenfalls nicht synchron.
        chrony_synced = self._chrony is not None and self._chrony.synchronisiert

        return HardwareState(
            gps_fix_mode=self.gps.snapshot.mode,
            # None = chronyc hat nicht geantwortet: unbekannt, nicht 0,0.
            # Der time_guard sperrt dann — ein erfundener Idealwert liess
            # bis 2026-09-06 eine frei laufende Uhr als synchron durchgehen.
            time_offset_s=self._chrony.offset_s if self._chrony else None,
            # Kein Ersatzwert: 1,0 hiesse 'perfekt angepasst' und waere
            # eine Messung, die nie stattgefunden hat. Der swr_guard
            # behandelt None ausdruecklich, das Ausbleiben des Rigs
            # faengt der rig_link_guard ueber das Snapshot-Alter.
            swr=self._swr_fuer_guard(rig),
            # ALC aus dem letzten TX-Burst (Peak, gesetzt an der
            # PTT-Abfallflanke). Stand hier bis 2026-07-30 hartkodiert auf
            # 0 — der alc_guard konnte darum nie feuern. None = seit dem
            # Start noch nicht gesendet, also nichts zu beanstanden.
            alc_pct=self._last_alc_pct or 0,
            # None = kein Akku-Sensor (IC-7300 liefert kein VOLTSEN) und
            # bedeutet fuer den battery_guard "Netzbetrieb, kein Check".
            # Beim IC-705 im Akkubetrieb kommt hier ein echter Wert an;
            # vorher war er hartkodiert None und der Guard damit tot.
            battery_v=rig.battery_v,
            # None = Sensor nicht lesbar; der temp_guard laesst das passieren
            # statt ueber erfundene 50 Grad zu urteilen.
            cpu_temp_c=cpu_temp,
            # Ehrliche Luecke: eine Sample-Drift-Messung existiert nirgends
            # im Projekt, es gibt also keine Quelle fuer diesen Wert. Die 0
            # ist kein Messwert, sondern "unbekannt" — der audio_drift_guard
            # ist damit inert. Wer ihn scharf haben will, muss zuerst die
            # Messung in der Capture-Kette bauen.
            audio_drift_samples=0,
            antenna_covers_band=self._antenna_covers_current_band(rig),
            band_allowed_for_license=self._band_allowed_for_license(rig),
            chrony_synced=chrony_synced,
            # Steht das Rig auf einem konfigurierten FT8/FT4-Dial? None =
            # Frequenz unbekannt (Sache des rig_link_guard). Siehe dial_guard:
            # die grobe Banderkennung hat Region-2-Kanten und liess Off-Band-
            # Frequenzen als "80 m"/"40 m" durch.
            dial_on_configured_freq=self._dial_on_configured_freq(None if rig is self._last_rig else rig),
            rig_freq_hz=rig.freq_hz,
            rig_betriebsart=rig.mode,
            rig_betriebsart_soll=_rig_profil_von(self.config).digital_mode,
            rig_split=rig.split_on,
            # Alter des letzten brauchbaren Rig-Snapshots. Ohne das
            # urteilen swr/battery/antenna/license-Guard bei totem rigctld
            # ueber lauter None und gehen dabei alle auf gruen.
            rig_link_age_s=(
                # Nie ein Snapshot angekommen: Alter seit Start. In der Bootphase
                # ist das klein (Guard bleibt gruen), bei totem rigctld waechst es
                # ueber rig_link_max_age_s und sperrt — genau die Absicht.
                time.monotonic() - self._rig_watch_since
                if self._last_rig_at is None
                else time.monotonic() - self._last_rig_at
            ),
        )

    def _rx_audio_dbfs(self) -> float | None:
        """RX-Pegel aus dem ALSA-Capture-Strom.

        Workaround fuer den IC-7300/Hamlib-STRENGTH-Bug: das S-Meter des
        Rigs steht an dieser Station konstant auf S0 und taugt als
        Rauschmass nicht. ``decode_source`` ist auf dem Pi die
        DecodePipeline mit ``slot_buffer``; auf einer Entwicklungsmaschine
        ein Closure ohne Puffer, dann liefert ``getattr`` None.
        """
        slot_buf = getattr(self.decode_source, "slot_buffer", None)
        if slot_buf is None:
            return None
        try:
            return slot_buf.rms_dbfs_recent()
        except Exception:
            return None

    def _buche_rauschen(self, rig) -> None:
        """Den Rauschflur des Bandes aufzeichnen.

        Die fehlende Groesse fuer "wie gut ist das Band gerade wirklich":
        Die Zahl der Decodes misst die *Aktivitaet*, nicht die *Stoerung*.
        Bei hohem Rauschen sind schwache Signale chancenlos — und die
        machen den Grossteil unserer Anrufe aus.

        Gespeichert wird das **Minimum** je Minute, nicht ein Einzelwert:
        Das S-Meter steigt mit jedem einlaufenden Signal, der Rauschflur
        ist der untere Rand. Ein Momentwert misst den Zufall, ob gerade
        jemand sendet.

        Nur im Empfang — waehrend der eigenen Aussendung zeigt das S-Meter
        nichts Brauchbares.

        Gemessen wird beides: das S-Meter des Rigs und der RX-Pegel aus dem
        ALSA-Strom. Beim IC-7300 ist nur der zweite zu gebrauchen. Das
        S-Meter steht konstant auf S0 — 275 Messungen ueber sechs Stunden,
        jede exakt -54 dB (2026-09-12), und am 13.09. direkt am Geraet
        bestaetigt (45 Abfragen ueber 90 s bei vollem Band, alle 0). Nicht
        hamlib ist schuld: Alles andere kommt ueber dieselbe Anbindung
        korrekt an, s. Klassendoku von BandNoise. Dass der Wert nichts
        taugt, stand an anderer Stelle im Orchestrator laengst im
        Kommentar; diese Reihe schrieb ihn trotzdem eine Nacht lang mit und
        sah dabei wie eine Messung aus.
        """
        if not self.db_enabled or self._tx_burst_active:
            return
        wert = getattr(rig, "s_meter_db", None)
        if wert is None:
            return
        pegel = self._rx_audio_dbfs()
        if pegel is not None:
            self._rausch_pegel_proben.append(pegel)
        self._rausch_proben.append(int(wert))
        jetzt = time.monotonic()
        if self._rausch_bis == 0.0:
            self._rausch_bis = jetzt + 60.0
            return
        if jetzt < self._rausch_bis:
            return
        proben, self._rausch_proben = self._rausch_proben, []
        pegel_proben, self._rausch_pegel_proben = self._rausch_pegel_proben, []
        self._rausch_bis = jetzt + 60.0
        if not proben:
            return
        band = self._current_band() or self.state_machine.ctx.band
        freq = getattr(rig, "freq_hz", None)
        if not band or not freq:
            return
        try:
            asyncio.create_task(
                self._persist_rauschen(
                    band, int(freq), min(proben),
                    min(pegel_proben) if pegel_proben else None,
                )
            )
        except Exception:
            pass

    _MESSREIHE_SONNE_AUS: typing.ClassVar[bool] = True
    _MESSREIHE_RAUSCHEN_AUS: typing.ClassVar[bool] = True

    _S_METER_TOT_AB = 20
    """Nach so vielen gleichen Werten in Folge gilt die Quelle als tot."""

    def _s_meter_brauchbar(self, wert: int) -> int | None:
        """Bewegt sich das S-Meter ueberhaupt?

        Beim IC-7300 ueber hamlib nicht: Bis zum 2026-09-13 stand in jeder
        der 1284 Zeilen exakt -54 dB. Eine Spalte, die immer denselben Wert
        traegt, sieht aus wie eine Messung und ist keine — genau darauf ist
        diese Station am 12.09. schon einmal hereingefallen.

        Statt das Geraet fest zu verdrahten, merkt sich der Orchestrator,
        wie oft der Wert in Folge gleich blieb. Ab der Schwelle schreibt er
        NULL, sagt es einmal, und nimmt die Spalte wieder in Betrieb,
        sobald sich etwas ruehrt. Ein Rig mit brauchbarem S-Meter verliert
        dadurch nichts.
        """
        if wert == self._s_meter_letzter:
            self._s_meter_gleich += 1
        else:
            if self._s_meter_gleich >= self._S_METER_TOT_AB:
                log.info("S-Meter liefert wieder wechselnde Werte (%d dB) — "
                         "die Spalte wird erneut gefuellt", wert)
            self._s_meter_letzter = wert
            self._s_meter_gleich = 1
        if self._s_meter_gleich < self._S_METER_TOT_AB:
            return wert
        if self._s_meter_gleich == self._S_METER_TOT_AB:
            log.info("S-Meter steht seit %d Messungen auf %d dB — Quelle gilt als "
                     "tot, band_noise.s_meter_db bleibt ab jetzt leer",
                     self._s_meter_gleich, wert)
        return None

    async def _persist_rauschen(
        self, band: str, freq_hz: int, s_meter: int,
        rx_audio_dbfs: float | None = None,
    ) -> None:
        """Fail-soft — eine Messreihe darf den Betrieb nie kosten."""
        # Seit 2026-11-27 nicht mehr geschrieben: Rauschflur gegen Abschluss-
        # quote ohne Zusammenhang, Frage verworfen (messplan "rauschflur").
        if self._MESSREIHE_RAUSCHEN_AUS:
            return
        try:
            from ..db.models import BandNoise
            wert = self._s_meter_brauchbar(int(s_meter))
            async with session_scope() as s:
                s.add(BandNoise(ts=datetime.now(UTC), band=band,
                                freq_hz=freq_hz, s_meter_db=wert,
                                rx_audio_dbfs=rx_audio_dbfs))
        except Exception as exc:
            log.debug("Rauschflur nicht gespeichert: %s", exc)

    def _loese_startsperre(self) -> None:
        """Eine Sperre aus der Startphase aufheben, sobald echte Werte da sind.

        Vor der ersten Messung steht ``_hardware_state`` bewusst auf lauter
        unmoeglichen Werten — kein Guard soll auf erfundenen Vorgaben gruen
        sein. Faellt in dieses Fenster eine Sendeentscheidung, sperrt der
        Guard zu Recht. Nur: ``TX_LOCKED`` loest sich nicht von selbst, und
        die Station bleibt stumm, bis jemand von Hand entsperrt.

        Am 2026-09-11 traf das einen von siebenundzwanzig Neustarts: Die
        Zeit stand auf dem Startwert von 99 s, der time_guard sperrte, und
        die Station funkte zwanzig Minuten nicht mehr — bei tatsaechlich
        auf 150 Mikrosekunden genauer Uhr.

        Bewusst nur dieser eine Fall, und nur einmal je Start: Eine Sperre
        im laufenden Betrieb muss haengen bleiben. Ein SWR-Runaway etwa
        loest sich zwischen zwei Aussendungen von allein auf — der
        gemessene Wert faellt ohne Sendung zurueck —, und eine Automatik
        wuerde zwischen Sperre und Freigabe pendeln, statt den Fehler
        sichtbar zu lassen.
        """
        from ..statemachine.states import State
        sm = self.state_machine
        if sm.state is not State.TX_LOCKED or self._swr_cut_gesperrt:
            return
        from ..statemachine.guards import evaluate, first_failure
        offen = first_failure(evaluate(self._hardware_state, sm.limits))
        if offen is not None:
            return                      # echter Grund, bleibt gesperrt
        log.info("Sperre aus der Startphase aufgehoben — die erste echte "
                 "Messung zeigt alle Bedingungen erfuellt (vorher: %s)",
                 sm.ctx.last_lock_reason or "unbekannt")
        sm.on_user_reset_lock()

    def _resolve_current_band_name(self) -> str | None:
        """Live-Band-Name aus dem aktuellen Rig-Snapshot. Wird vom
        DecodePipeline-Band-Resolver aufgerufen damit Decodes (und
        downstream QSOs/ntfy) den korrekten Band-Tag bekommen.

        Sebastian-Bug v0.5.1: vorher war band_hint statisch auf
        config.bands[0].name -> "20m" obwohl Pi auf 15m FT4.
        """
        if self._last_rig.freq_hz is None:
            return None
        return _band_from_freq_hz(self._last_rig.freq_hz)

    def configured_dials_hz(self) -> set[int]:
        """Alle FT8- und FT4-Dials der konfigurierten Baender in Hz.

        Beide Modi, weil der Mode-Switch den Dial selbst umsetzt und ein
        Rig auf dem FT4-Dial im FT8-Modus kein Off-Band-Fall ist — den
        Mode-Mismatch meldet der Tamper-Watchdog.
        """
        dials: set[int] = set()
        for b in self.config.bands:
            for mode in ("FT8", "FT4"):
                dials.add(b.freq_for_mode(mode) * 1000)
        return dials

    def _dial_on_configured_freq(self, rig: RigSnapshot | None = None) -> bool | None:
        """Input fuer den dial_guard. None = Rig-Frequenz unbekannt.

        Verlangt wird der Dial der *eingestellten Betriebsart*. Bis
        2026-11-14 genuegte irgendein konfigurierter FT8- oder FT4-Dial; die
        Abweichung zwischen Betriebsart und Dial sollte nur der
        Tamper-Waechter melden. Damit durfte die Box FT4 auf dem FT8-Dial
        senden, und genau das hat sie an diesem Tag getan.
        """
        hz = (self._last_rig if rig is None else rig).freq_hz
        # Nur fuer den gepollten Status gilt kurz der befohlene Wert.
        # Eine direkte Abfrage vor PTT darf ihn nicht durch einen Sollwert ersetzen.
        if rig is None and self._dial_gesetzt_hz is not None and time.time() - self._dial_set_at < 5.0:
            hz = self._dial_gesetzt_hz
        if hz is None:
            return None
        tol = self.config.operating.dial_tolerance_hz
        mode = self._valid_digital_mode(self.config.operating.mode)
        soll = {b.freq_for_mode(mode) * 1000 for b in self.config.bands}
        return any(abs(hz - d) <= tol for d in soll)

    def _band_for_rig_freq(self, hz: int):
        """Welcher konfigurierte BandConfig deckt diese On-Air-Frequenz ab?

        Nutzt den bandplan-Util (verlässt sich auf IARU-Bandgrenzen, nicht
        auf die exakte FT8-Frequenz) und matcht den Namen gegen unsere
        konfigurierten Bänder. Liefert None wenn das Band nicht in der
        Config steht (z.B. Dad ist nach 40m gewechselt, hatten wir aber
        nie konfiguriert).
        """
        name = _band_from_freq_hz(hz)
        if name is None:
            return None
        for b in self.config.bands:
            if b.name == name:
                return b
        return None

    def _antenna_covers_current_band(self, rig: RigSnapshot | None = None) -> bool:
        """Resolve current rig freq to a band name, then check the
        active antenna profile. Returns True if mismatch can't be
        established (no rig freq known yet, no antenna chosen) — those
        are start-up states, not violations.
        """
        if not self._active_antenna:
            return True
        hz = (self._last_rig if rig is None else rig).freq_hz
        if hz is None:
            return True
        band = _band_from_freq_hz(hz)
        if band is None:
            return False
        antenna = next(
            (a for a in self.config.antennas if a.name == self._active_antenna),
            None,
        )
        if antenna is None:
            return True  # invalid name in state — don't lock TX over a config typo
        return band in antenna.bands

    def _band_allowed_for_license(self, rig: RigSnapshot | None = None) -> bool:
        """Darf der aktive Operator auf dem aktuellen Band ueberhaupt senden?

        Deckt Lizenzklasse und CEPT-Auslandsbetrieb ab (``can_tx_on()``).
        Wie beim Antennen-Check gilt: laesst sich das Band nicht bestimmen
        (noch keine Rig-Frequenz), ist das ein Startzustand und kein
        Verstoss — dann nicht sperren.

        Achtung: ``can_tx_on()`` prueft zusaetzlich die Antenne. Das ist
        hier bewusst egal, weil der antenna_guard das separat und mit
        eigener Begruendung macht; wir fragen nur die Lizenz-Anteile ab.
        """
        hz = (self._last_rig if rig is None else rig).freq_hz
        if hz is None:
            return True
        band = _band_from_freq_hz(hz)
        if band is None:
            return False
        from ..config.license import max_power_for
        from ..integrations.cept import cept_compliance

        op = self.config.operator
        if max_power_for(op.license_class, band, hz / 1000.0) is None:
            return False
        allowed, _reason = cept_compliance(
            op.current_operating_country, op.home_country, op.license_class,
        )
        return allowed

    # ------------------------------------------------------------------ action dispatch
    def _entscheidung_aktuell(self, stop_nr: int) -> bool:
        return stop_nr == self._stop_nr and not self._operator_wechselt

    async def _tx_entscheidungszustand(
        self, simuliert: HardwareState | None = None,
    ) -> HardwareState | None:
        if self.playback is None and simuliert is not None:
            return simuliert
        rig = self._last_rig if self.playback is None else await self._lies_rig_vor_tx()
        if rig is None:
            return None
        return self._hardware_snapshot(rig, self._hardware_state.cpu_temp_c)

    @contextlib.asynccontextmanager
    async def _tx_entscheidung(
        self, *, slot_getrieben: bool = False, spaete_grenze: float | None = None,
    ) -> typing.AsyncIterator[None]:
        async with self._tx_entscheidung_lock:
            yield
            stop_nr = self._stop_nr
            aktionen = self.state_machine.drain_actions()
        await self._drain_actions(
            slot_getrieben=slot_getrieben, spaete_grenze=spaete_grenze,
            stapel=(stop_nr, aktionen),
        )

    async def _drain_actions(
        self, *, slot_getrieben: bool = False, spaete_grenze: float | None = None,
        stapel: tuple[int, list[Action]] | None = None,
    ) -> None:
        ursprung = _TX_URSPRUNG.set((slot_getrieben, spaete_grenze))
        try:
            if stapel is None:
                stapel = (self._stop_nr, self.state_machine.drain_actions())
            stop_nr, aktionen = stapel
            for action in aktionen:
                if action.kind == "TX_MESSAGE" and self._stop_nr != stop_nr:
                    # Die Aktionen laufen der Reihe nach, ein Burst dauert 12,6 s.
                    # Kommt in dieser Zeit ein Stop, gilt er auch fuer das, was
                    # noch in dieser Liste steht (etwa das CQ nach dem RR73).
                    # Geloggt wird trotzdem, nur gesendet nicht mehr.
                    log.info("TX %r entfaellt: Sendeauftrag waehrend der vorigen Aktion verworfen",
                             action.payload.get("message", ""))
                    continue
                self._action_log.append(LoggedAction(ts=datetime.now(UTC), action=action))
                del self._action_log[:-200]
                handler = self._action_handlers.get(action.kind)
                if handler is None:
                    log.warning("no handler for action %s", action.kind)
                    continue
                try:
                    await handler(action.payload)
                except Exception as exc:
                    log.warning("action %s failed: %s", action.kind, exc)
        finally:
            _TX_URSPRUNG.reset(ursprung)

    async def _do_tx_message(self, payload: dict) -> None:
        """Real TX path: synth FT8 audio, key PTT, push samples, drop PTT.

        Stamps the current audio_gain into the payload so logs and the
        action-replay reflect what amplitude was actually used. When no
        playback adapter is attached (tests, dev workstation without ALSA)
        we skip the audio + PTT sequence and just log.
        """
        text = payload.get("message", "")
        # Jede neue Entscheidung der State-Machine ersetzt eine aufgeschobene
        # Aussendung; nur die aufgeschobene selbst laesst sie stehen, bis sie
        # wirklich hinausgeht oder erneut aufgeschoben wird.
        if not payload.get("_aufgeschoben"):
            self._tx_aufgeschoben_nr += 1
        stop_nr = self._stop_nr
        config = self.config
        operator = config.active_callsign
        mode = config.operating.mode
        erwartete_freq = self._last_rig.freq_hz

        def auftrag_gueltig() -> bool:
            from ..statemachine.states import State

            return (
                self._entscheidung_aktuell(stop_nr)
                and self.config is config
                and self.config.active_callsign == operator
                and self.config.operating.mode == mode
                and self.state_machine.state is not State.TX_LOCKED
                and not self._swr_cut_gesperrt
                and not self._rig_poll_ausgefallen
            )

        if not auftrag_gueltig():
            return
        audio_freq_hz = float(payload.get("freq_offset_hz", 1500))
        audio_gain = self._audio_gain
        payload["audio_gain"] = audio_gain
        # v0.18.0 Freq-Reputation: bei CQ-Bursts (kind="cq") UND bei der
        # ersten Hunt-Antwort (kind="respond_grid") den (band, bin) tracken.
        # Bei reinem Hunting (Sebastian's typischer Modus) waere die Tabelle
        # sonst dauerhaft leer weil "cq" nie feuert. Bei respond_grid messen
        # wir effektiv "auf welchen Audio-Bins haben wir am ehesten ein QSO
        # eingetuetet" — nuetzlich auch ohne CQ-Mode.
        # Mid-QSO-Kinds (respond_report, r_report, ack73, rr73) zaehlen
        # NICHT — die wuerden den attempt-Counter pro QSO mehrfach hochziehen.
        # Erfolge werden im LOG_QSO-Handler verbucht via _last_cq_band_bin.
        # Vor dem playback-Return, damit auch Tests und Dev-Betrieb messen.
        # Synth + PTT-Kommando kommen real noch dazu (Millisekunden).
        # 2026-09-11 — Kommt die Entscheidung aus dem Vorab-Decode, sind wir
        # noch VOR der Slot-Grenze. Die Sendung darf dann nicht sofort raus:
        # Sie wuerde in den laufenden Slot hineinragen und bei der
        # Gegenstation mit negativem Zeitversatz ankommen. Erst live
        # aufgefallen, weil der gemessene Sendeversatz auf 13,9 s sprang.
        #
        # Genau hier liegt der Gewinn des Vorab-Decodes: Die Entscheidung
        # steht frueh, und die letzten Zehntel bis zur Grenze werden
        # abgewartet — dadurch beginnt die Aussendung puenktlich statt eine
        # Sekunde zu spaet.
        slot_s = 7.5 if self.config.operating.mode == "FT4" else 15.0
        rest_bis_grenze = slot_s - self._slot_phase_s()
        # Die Obergrenze folgt dem Vorlauf des Vorab-Decodes. Sie ist
        # Absicherung, kein behobener Fehler: decoder_pre_decode_lead_s ist
        # auf 2,5 s begrenzt, und bis dahin haetten feste 2,5 s immer
        # gereicht. Der Zusammenhang soll aber im Code stehen und nicht nur
        # in einer Feldvalidierung — wird die Grenze dort je gelockert und
        # hier nicht gewartet, faellt die Aussendung in die B4-Regel
        # ("Burst mitten im Slot") und entfaellt ersatzlos.
        lead = float(getattr(
            self.config.operating, "decoder_pre_decode_lead_s", 1.3) or 0.0)
        max_warten = max(2.5, lead + 1.0)
        ursprung = _TX_URSPRUNG.get()
        spaet = ursprung[1] is not None if ursprung is not None else self._in_late_ingest
        if spaet and 0.0 < rest_bis_grenze <= max_warten:
            # Die Charge gehoert zum Slot DAVOR; wir stehen am Ende unseres
            # eigenen Sendeslots. Die naechste Grenze ist der Beginn SEINES
            # Slots: Bis 2026-11-14 wartete die Antwort sie ab und ging dann
            # zeitgleich mit dem Partner hinaus. Sie wird jetzt auf den
            # naechsten eigenen Slot gelegt.
            log.info("TX %r kommt zu spaet fuer diesen Slot und wuerde in den "
                     "des Partners fallen — aufgeschoben", text)
            self.state_machine.on_tx_ausgefallen(payload.get("kind"))
            self._schiebe_tx_auf(payload)
            return
        if 0.0 < rest_bis_grenze <= max_warten:
            # Ein kleiner Puffer ueber die Grenze hinaus: _slot_phase_s()
            # rechnet time.time() % slot_s, und wer exakt auf der Grenze
            # landet, misst 14,999 statt 0,001. Das sah wie ein verspaeteter
            # Sendestart aus — und drei solche Meldungen in Folge stufen den
            # Decoder zurueck.
            await asyncio.sleep(rest_bis_grenze + 0.02)
            if not auftrag_gueltig():
                return

        if self._tx_burst_active and text == self._tx_burst_text:
            log.info("TX %r laeuft bereits — doppelter Ausloeser ignoriert", text)
            return
        if self._tx_burst_active:
            # Vorgezogen: Frueher stand diese Pruefung erst hinter dem Synth,
            # und die Buchungen unten liefen auch dann, wenn die Aussendung
            # gleich darauf verworfen wurde. Der zweite Check hinter dem
            # Synth bleibt, weil dort ein await dazwischenliegt.
            log.warning("TX %r verworfen: ein Burst laeuft noch — die "
                        "State-Machine sendet an der naechsten Grenze", text)
            self.state_machine.on_tx_ausgefallen(payload.get("kind"))
            self._schiebe_tx_auf(payload)
            return
        playback = self.playback
        if playback is None:
            if self._record_tx_start_offset():
                self._buche_tx_start(payload, text, audio_freq_hz)
            else:
                self._schiebe_tx_auf(payload)
            return

        spaetestens = self._TX_HARTE_VERSPAETUNG_S
        if not self._tx_ist_slot_getrieben():
            spaetestens = min(spaetestens, config.operating.tx_latency_max_s)
        phase = self._slot_phase_s()
        if phase > spaetestens:
            self._record_tx_start_offset(phase)
            self._schiebe_tx_auf(payload)
            return

        from ..decode.ft8_native import synth_message, synth_message_ft4

        if not math.isfinite(audio_gain) or audio_gain <= 0.0:
            log.warning("TX entfaellt: ungueltiger Audiopegel")
            return
        amplitude = 0.9 * min(1.0, audio_gain)
        slot = int(time.time() // slot_s)
        try:
            synth = synth_message_ft4 if mode == "FT4" else synth_message
            pcm = synth(text, audio_freq_hz, amplitude)
        except Exception as exc:
            log.error("TX-Audio konnte nicht erzeugt werden: %s", exc)
            return

        async with self._tx_freigabe_lock:
            if not auftrag_gueltig():
                return
            if self._tx_burst_active:
                if text != self._tx_burst_text:
                    self.state_machine.on_tx_ausgefallen(payload.get("kind"))
                    self._schiebe_tx_auf(payload)
                return

            rig = await self._lies_rig_vor_tx()
            if not auftrag_gueltig() or rig is None or rig.ptt:
                return
            hw = self._hardware_snapshot(rig, self._hardware_state.cpu_temp_c)
            if not self.state_machine._check_guards(hw):
                await self._do_stop_tx({})
                return
            if rig.freq_hz != erwartete_freq:
                log.info("TX entfaellt: Rig-Frequenz hat sich seit der Entscheidung geaendert")
                return

            def freigabe() -> bool:
                return (
                    auftrag_gueltig()
                    and int(time.time() // slot_s) == slot
                    and self._slot_phase_s() <= spaetestens
                )

            if int(time.time() // slot_s) != slot:
                return
            phase = self._slot_phase_s()
            if not self._record_tx_start_offset(phase) or phase > spaetestens:
                self._schiebe_tx_auf(payload)
                return
            self._tx_burst_active = True
            self._tx_burst_text = text
            try:
                if not await self.rig.set_ptt(True, freigabe=freigabe):
                    self._tx_burst_active = False
                    return
                self._ptt_on_at = time.monotonic()
            except (asyncio.CancelledError, Exception) as exc:
                # Eine fehlende CAT-Antwort beweist nicht, dass PTT aus ist.
                await self._do_stop_tx({})
                self._tx_burst_active = False
                if isinstance(exc, asyncio.CancelledError):
                    raise
                log.error("PTT konnte nicht freigegeben werden: %s", exc)
                return

        if not auftrag_gueltig():
            await self._do_stop_tx({})
            self._tx_burst_active = False
            return

        try:
            self._buche_tx_start(payload, text, audio_freq_hz)
            self._spawn(self._spiele_tx_audio(playback.play, pcm), name="tx-audio")
        except BaseException:
            await self._do_stop_tx({})
            self._tx_burst_active = False
            raise

    async def _spiele_tx_audio(self, play: Callable[[bytes], None], pcm: bytes) -> None:
        # PTT-Stop und Rig-Poll laufen unabhaengig von der Audiowiedergabe.
        try:
            await asyncio.get_running_loop().run_in_executor(None, play, pcm)
        except Exception as exc:
            log.error("playback failed mid-burst: %s", exc)
        finally:
            await self._do_stop_tx({})
            self._tx_burst_active = False

    def _tx_ist_slot_getrieben(self) -> bool:
        ursprung = _TX_URSPRUNG.get()
        return ursprung[0] if ursprung is not None else self._in_slot_tick and not self._in_late_ingest

    async def _lies_rig_vor_tx(self) -> RigSnapshot | None:
        try:
            # Diese Werte sind sicherheitsrelevant und koennen sich auch am VFO
            # aendern. Der normale Status-Poll liest zusaetzlich viele CAT-Werte.
            ptt = await self.rig.get_ptt()
            mode, _ = await self.rig.get_mode()
            split = await self.rig.get_split()
            hz = await self.rig.get_freq()
        except Exception as exc:
            log.warning("TX entfaellt: Rig-Zustand vor PTT nicht lesbar: %s", exc)
            return None
        rig = self._last_rig
        return replace(rig, freq_hz=hz, mode=mode,
                       split_on=rig.split_on if split is None else split, ptt=ptt)

    def _buche_tx_start(self, payload: dict, text: str, audio_freq_hz: float) -> None:
        # Erst hier steht fest, dass wirklich gesendet wird. Vorher gebucht
        # zaehlte jede verworfene Aussendung als Frequenz-Versuch (der Nenner
        # der Reputation war zu gross), und _last_tx_message_at markierte die
        # Station als sendend — dieselbe Marke, an der der Vorab-Decode
        # erkennt, ob der Slot taub ist.
        kind = payload.get("kind") or ""
        if kind in ("cq", "respond_grid"):
            band_now = self._current_band() or self.state_machine.ctx.band
            bin_hz = int(audio_freq_hz // 100) * 100
            key = (band_now, bin_hz)
            self._last_cq_band_bin = key
            att, succ = self._freq_reputation.get(key, (0, 0))
            self._freq_reputation[key] = (att + 1, succ)
            try:
                asyncio.create_task(self._persist_freq_reputation_attempt(key))
            except Exception:
                pass
        # _observe_alc_during_tx gates upward gain adjustments by recency of
        # this timestamp — without it, ALC=0% during inter-burst gaps gets
        # misread as "too quiet" and the loop runs away.
        self._last_tx_message_at = time.monotonic()
        log.info("TX_MESSAGE: %s @ %.0fHz gain=%.2f alc_last=%s",
                 text, audio_freq_hz, self._audio_gain, self._last_alc_pct)
        # Den tatsaechlichen Versatz beim laufenden Anrufversuch hinterlegen.
        # Er ist die Zielgroesse des Vorab-Decodes und muss sich je Arm
        # vergleichen lassen; nur der erste Burst eines Versuchs zaehlt.
        try:
            ziel = base_call(getattr(self.state_machine.qso, "their_call", None) or "")
            meta = self.state_machine.ctx.hunt_attempt_meta.get(ziel) if ziel else None
            if meta is not None and meta.get("tx_offset_s") is None:
                meta["tx_offset_s"] = round(self._tx_start_offsets_s[-1], 3)
        except Exception:
            pass

    # Antworten im laufenden QSO, die nachgeholt werden, wenn sie zu spaet im
    # Slot faellig wurden. Der erste Anruf (respond_grid) gehoert nicht dazu —
    # den holt die State-Machine selbst nach (on_tx_ausgefallen), und ein CQ
    # sendet sie ohnehin an jeder Grenze neu.
    _AUFSCHIEBBAR = frozenset({"respond_report", "r_report", "rr73", "ack73"})

    def _schiebe_tx_auf(self, payload: dict) -> None:
        """Eine verworfene QSO-Antwort zur naechsten eigenen Slot-Grenze senden.

        Findet erst die jt9-Stufe den Rapport oder R-Rapport des Partners
        (5–11 s nach Slotbeginn), hat die State-Machine das QSO bereits
        weitergeschaltet und unsere Antwort ausgeloest — die entfiel dann als
        "mitten im Slot" und kam nie (28.09.–11.10.2026: 379 solche Verwuerfe,
        knapp die Haelfte davon Rapporte und Abschluesse). Gesendet wird jetzt
        zwei Slots spaeter puenktlich an der Grenze: dieser Slot ist unserer,
        der naechste seiner.
        """
        if payload.get("kind") not in self._AUFSCHIEBBAR or payload.get("_aufgeschoben"):
            return          # nur einmal aufschieben
        from .slot_clock import FT4_SLOT_SECONDS, SLOT_SECONDS
        slot_s = FT4_SLOT_SECONDS if self.config.operating.mode == "FT4" else SLOT_SECONDS
        jetzt = time.time()
        ursprung = _TX_URSPRUNG.get()
        grenze = ursprung[1] if ursprung is not None else self._late_ingest_grenze
        if grenze is not None and jetzt >= grenze:
            # Spaete Charge: Unsere Slots beginnen an ihrer Grenze und danach
            # alle zwei Slots. Der naechste, der noch nicht begonnen hat. Bis
            # 2026-11-14 wurde von der Ankunftszeit aus gezaehlt; kam die
            # Charge erst nach der naechsten Grenze, traf "+2 Slots" seinen.
            faellig = grenze + 2 * slot_s * max(1, math.ceil((jetzt - grenze) / (2 * slot_s)))
        else:
            faellig = (jetzt - jetzt % slot_s) + 2 * slot_s
        self._tx_aufgeschoben_nr += 1
        nr = self._tx_aufgeschoben_nr
        qso = self.state_machine.qso
        partner = getattr(qso, "their_call", None)
        log.info("TX %r aufgeschoben — geht zur naechsten eigenen Slot-Grenze hinaus",
                 payload.get("message", ""))
        self._spawn(self._sende_aufgeschoben(dict(payload), nr, faellig, partner),
                    name="tx-aufgeschoben")

    async def _sende_aufgeschoben(self, payload: dict, nr: int, faellig: float,
                                  partner: str | None) -> None:
        await asyncio.sleep(max(0.0, faellig - time.time() + 0.02))
        if nr != self._tx_aufgeschoben_nr:
            return          # inzwischen hat die State-Machine anders entschieden
        if not self._station_aktiv():
            return          # gestoppt
        from ..statemachine.states import State
        sm = self.state_machine
        if sm.state is State.TX_LOCKED:
            return
        if payload.get("kind") in ("respond_report", "r_report"):
            # Nur solange das QSO mit ihm noch laeuft.
            if sm.qso is None or sm.qso.their_call != partner:
                return
        # Seit der Entscheidung sind bis zu zwei Slots vergangen, und in
        # QSO-Zustaenden prueft kein Tick die Guards. Bis 2026-11-14 ging die
        # Aussendung ungeprueft hinaus, auch wenn inzwischen jemand den VFO
        # auf eine fremde Frequenz gedreht hatte.
        await self._refresh_hw_for_control()
        if nr != self._tx_aufgeschoben_nr or not sm._check_guards(self._hardware_state):
            return
        payload["_aufgeschoben"] = True
        ursprung = _TX_URSPRUNG.set((False, None))
        try:
            await self._do_tx_message(payload)
        finally:
            _TX_URSPRUNG.reset(ursprung)

    def _slot_phase_s(self) -> float:
        """Sekunden seit der letzten Slot-Grenze (Wanduhr, nicht Tick)."""
        from .slot_clock import FT4_SLOT_SECONDS, SLOT_SECONDS
        slot_s = FT4_SLOT_SECONDS if self.config.operating.mode == "FT4" else SLOT_SECONDS
        return time.time() % slot_s

    def _note_tx_sent_offset(self, phase: float) -> None:
        self._tx_sent_offsets_s.append(round(phase, 3))
        del self._tx_sent_offsets_s[:-10]

    # Spaeter als so viele Sekunden nach der Slot-Grenze beginnt keine
    # Aussendung mehr (FT8-Burst 12,64 s im 15-s-Slot, FT4 5,04 s in 7,5 s).
    _TX_HARTE_VERSPAETUNG_S: typing.ClassVar[float] = 2.4

    def _record_tx_start_offset(self, phase: float | None = None) -> bool:
        """TX-Start-Versatz messen; bei slot-getriebenem TX den Decoder
        zurueckschalten, wenn er den Sendestart zu spaet macht.

        Rueckgabe False = diesen Burst NICHT senden (B4, s.u.).

        Der Decoder laeuft im selben Slot VOR der TX-Entscheidung
        (architecture.md §8 beschreibt einen Pre-Decode bei t=13,5 s, der
        nie gebaut wurde). Partner-Decoder suchen ±2,5 s um die Grenze;
        der bestehende Late-Slot-Fallback greift erst bei 80 % Slot-Laenge
        und schuetzt vor Slot-Ueberlauf, nicht vor spaetem TX.

        Manuelle TX (CQ-/Reply-Klick, B4) zaehlen NICHT gegen den Decoder —
        und ab tx_latency_max_s Versatz entfallen sie ganz: ein Burst, der
        bei Sekunde 9 beginnt, kreuzt die Slot-Grenze und wird von keinem
        Partner-Decoder gesehen (live 2026-09-06: erster CQ-Klick bei
        +3,15 s, kein Effekt). Was ihn ersetzt, tut die State-Machine
        ohnehin: CQ_CALLING sendet an jeder paritaetspassenden Grenze
        neu, QSO_RESPOND wiederholt die Antwort beim naechsten CQ des
        Partners (qso_max_cq_resends). Der weggelassene Burst kostet also
        nichts, was er haette bringen koennen.
        """
        if phase is None:
            phase = self._slot_phase_s()
        self._tx_start_offsets_s.append(round(phase, 3))
        del self._tx_start_offsets_s[:-10]
        op = self.config.operating
        if not self._tx_ist_slot_getrieben():
            if phase > op.tx_latency_max_s:
                log.warning(
                    "manueller TX-Start %.1f s nach der Slot-Grenze — Burst entfaellt, "
                    "die State-Machine sendet an der naechsten Grenze (B4)", phase,
                )
                return False
            log.info("manueller TX-Start %.2f s nach der Slot-Grenze", phase)
            self._note_tx_sent_offset(phase)
            # Auch hier zuruecksetzen: Seit dem Vorab-Decode laeuft ein Teil
            # der regulaeren Aussendungen durch diesen Zweig. Ohne den Reset
            # bliebe ein alter Zaehlerstand stehen, und eine einzelne spaetere
            # Verspaetung wuerde die Decoder-Rueckstufung ausloesen.
            self._consecutive_late_tx = 0
            return True
        if phase <= self._TX_HARTE_VERSPAETUNG_S:
            self._note_tx_sent_offset(phase)
        if phase <= op.tx_latency_max_s:
            self._consecutive_late_tx = 0
            return True
        self._consecutive_late_tx += 1
        # Ab hier ragt der Burst in den Folgeslot: Er liefe in den
        # Sendeslot des Partners hinein und laege ausserhalb jedes
        # Decoder-Fensters (±2,5 s). Bis 2026-11-14 ging er trotzdem
        # hinaus, auch 6 oder 11 s nach der Grenze. Gezaehlt wird er
        # weiter, damit ein ueberlasteter Decoder zurueckgestuft wird.
        senden = phase <= self._TX_HARTE_VERSPAETUNG_S
        log.warning(
            "TX-Start %.2f s nach der Slot-Grenze (Limit %.1f s, %d× in Folge)%s",
            phase, op.tx_latency_max_s, self._consecutive_late_tx,
            "" if senden else " — Burst entfaellt, er ragte in den Folgeslot",
        )
        if self._consecutive_late_tx < 3:
            return senden
        # Fuer die Meldung festhalten, bevor ein Zweig den Zaehler nullt
        # (bis 2026-11-13 stand dort "0x in Folge").
        late_count = self._consecutive_late_tx
        mode = getattr(self.decode_source, "decoder_mode", "standard")
        aktion = "push.tx_late_action_none"
        if mode in ("deep", "multi", "extreme") and not getattr(self.decode_source, "two_stage", True):
            # 2026-09-09 Multicore: Laeuft der volle Modus in Stufe 1
            # (decoder_late_pass: false) und macht den Sendestart zu spaet,
            # ist der erste Rueckzug die Zweiteilung — Stufe 1 = standard,
            # der Modus wandert in Stufe 2 und geht nicht verloren. Erst
            # wenn auch das nicht reicht, faellt der Modus selbst.
            log.warning(
                "decoder auto-fallback (TX zu spaet): %s zurueck in Stufe 2, Stufe 1 = standard", mode,
            )
            try:
                setattr(self.decode_source, "two_stage", True)
                setattr(self.decode_source, "_consecutive_late_slots", 0)
            except Exception:
                pass
            self._consecutive_late_tx = 0
            aktion = "push.tx_late_action_two_stage"
        elif mode in ("deep", "multi", "extreme"):
            log.warning("decoder auto-fallback (TX zu spaet): %s -> standard", mode)
            # decode_source ist typisiert als Callable; die echte Pipeline
            # hat die Attribute, Test-Closures nicht — gleicher Schutz wie
            # im Hot-Reload.
            try:
                setattr(self.decode_source, "decoder_mode", "standard")
                setattr(self.decode_source, "_consecutive_late_slots", 0)
            except Exception:
                pass
            aktion = "push.tx_late_action_standard"
        now = time.monotonic()
        if now - self._last_tx_late_alert_at > 3600:
            self._last_tx_late_alert_at = now
            ntfy = self.integrations.ntfy if self.integrations else None
            if ntfy and ntfy.enabled:
                try:
                    asyncio.create_task(ntfy.notify(
                        _t("push.tx_late_msg", latency=f"{phase:.2f}",
                           max=f"{op.tx_latency_max_s:.1f}",
                           count=late_count,
                           action=_t(aktion, mode=mode)),
                        title=_t("push.tx_late_title"),
                        priority="default",
                        tags=["warning"],
                    ))
                except Exception:
                    pass
        self._consecutive_late_tx = 0
        return senden

    async def _do_stop_tx(self, _: dict) -> None:
        try:
            await self.rig.set_ptt(False)
        except Exception as exc:
            log.warning("STOP_TX failed: %s", exc)

    async def _do_log_qso(self, payload: dict) -> None:
        # Band aus der aktuellen Rig-Frequenz herleiten — Sicherheitsnetz
        # falls der DecodePipeline-band_hint nicht synchron war (Bug
        # 2026-05-23: erstes DO3XR-QSO mit IS0YHV wurde als 20m statt 15m
        # geloggt obwohl wir auf 21074 standen).
        current_band = self._current_band()
        if current_band is not None and payload.get("band") != current_band:
            log.info(
                "LOG_QSO band override: %s → %s (from rig freq)",
                payload.get("band"), current_band,
            )
            payload = {**payload, "band": current_band}
        log.info("LOG_QSO: %s", payload)
        call = (payload.get("call") or "").upper()
        is_new_dxcc = False
        if call:
            # Look up country/continent if cty.dat is loaded — used both
            # for the DXCC-new detection and for the ntfy push payload.
            if self.integrations.cty:
                rec = self.integrations.cty.lookup(call)
                if rec is not None:
                    country = rec.entity.name
                    if country not in self._worked_dxccs:
                        is_new_dxcc = True
                        self._worked_dxccs.add(country)
                    # v0.10.0: 5BWAS-Tracking. Auch wenn das DXCC schon
                    # gearbeitet ist, kann's auf diesem Band noch neu sein.
                    band_for_5bwas = payload.get("band")
                    if band_for_5bwas:
                        self._worked_dxcc_band.add((country, band_for_5bwas))
            self._worked_calls.add(call)
            # v0.17.0 Buddy-Seen: (call, band) inkremental pflegen
            band_for_buddy = payload.get("band")
            if band_for_buddy:
                self._worked_call_band.add((call, band_for_buddy))
            # v0.18.0 Freq-Reputation: wenn dieser QSO Resultat unseres
            # letzten CQ-Bursts ist (= jemand hat geantwortet, kein
            # Hunting-Pick), Success in den Bin verbuchen.
            if self._last_cq_band_bin is not None:
                key = self._last_cq_band_bin
                att, succ = self._freq_reputation.get(key, (0, 0))
                self._freq_reputation[key] = (att, succ + 1)
                try:
                    asyncio.create_task(self._persist_freq_reputation_success(key))
                except Exception:
                    pass
                # Verbraucht — nicht doppelt zaehlen
                self._last_cq_band_bin = None
            # v0.15.0 Reputation: erfolgreiches QSO vergibt Bail-Score.
            # Fire-and-forget — DB-Schreiben darf kein QSO blockieren.
            try:
                asyncio.create_task(self._record_qso_success(call))
            except Exception:
                pass
            # v0.30.0 — Pick-Attempt-Telemetrie: erfolgreiches QSO.
            #
            # Zwei Faelle: Sind die Metadaten noch da, schreibt
            # _log_pick_attempt die Zeile. Wurden sie beim Abbruch schon
            # verbraucht — die Station gab auf, die Gegenstation meldete
            # sich danach doch —, dann findet und korrigiert
            # _stemple_versuch_nach die vorhandene bailed-Zeile. Ohne das
            # bliebe sie auf "gescheitert" stehen, obwohl das QSO im Log
            # steht (vier Faelle in der ersten Woche).
            try:
                asyncio.create_task(self._telemetrie_erfolg(call))
            except Exception:
                pass
            # Cooldown registrieren — Hunting-Picker überspringt diesen
            # Call solange das Fenster läuft. 0 = aus.
            #
            # Adaptive Skalierung:
            #   * Neues DXCC → 1/4 Cooldown (war Award-Punkt, gleicher
            #     Op interessant für Confirm-Followup)
            #   * Neue Grid (kein neues DXCC) → 1/2 Cooldown
            #   * Sonst → voller Cooldown (Routine-QSO, lange Pause)
            cd_min = self.config.operating.qso_cooldown_min
            if cd_min > 0:
                import time as _time
                # v0.17.0 — Adaptive Cooldown basiert auf Rarity:
                #   * Rare DXCC (rarity_score >= 70: P5, 3Y, etc.) → 4× cd_min
                #     (= ~2h Default). Nach erstem QSO ist Award-Punkt
                #     im Sack, wir wollen nicht 30 min spaeter nochmal
                #     den selben rare Op picken — andere brauchen auch
                #     eine Chance, und wir picken andere wichtigere DX.
                #   * Sonst → cd_min Default.
                #
                # 2026-09-11: Die fruehere Verkuerzung auf 1/3 cd_min fuer
                # Routine-Ops ist entfallen. Ihre Begruendung ("andere Ops
                # auf anderem Band sollen schnell wieder pickbar sein")
                # stammt aus der Zeit, als der Cooldown call-weit galt —
                # seit v0.32.0 steht das Band im Schluessel, andere Baender
                # sind also ohnehin frei. Auf demselben Band erzeugte die
                # Verkuerzung nur Doppel-QSOs: EA5QS wurde am 2026-09-10
                # dreimal in 30 Minuten auf 20 m gearbeitet, EA1FUB zweimal
                # in 14 Minuten.
                try:
                    from ..integrations.dxcc_rarity import rarity_for
                    rarity = rarity_for(call)
                except Exception:
                    rarity = 0
                grid_full = payload.get("grid_rcvd")
                g4 = grid_full[:4].upper() if grid_full else None
                band = payload.get("band")
                is_new_grid = (
                    g4 is not None
                    and band is not None
                    and (g4, band) not in self._worked_grid_band
                )
                effective_min, cd_kind = qso_cooldown_minuten(cd_min, rarity)
                # v0.32.0 — Erfolgs-Cooldown band-bewusst: (Call, Band).
                # Band aus dem QSO-Payload; leeres Band → "" (greift dann
                # wie zuvor call-weit fuer diesen einen Eintrag).
                cd_band = payload.get("band") or ""
                self.state_machine.ctx.worked_until[(call, cd_band)] = (
                    _time.time() + effective_min * 60
                )
                log.debug(
                    "QSO-Cooldown %s@%s: %s = %d min (rarity=%d, new_dxcc=%s, new_grid=%s)",
                    call, cd_band, cd_kind, effective_min, rarity,
                    is_new_dxcc, is_new_grid,
                )
        # Also update the grid + grid-band sets so future decodes from
        # the same grid stop pulsing "new grid" in the UI.
        grid_full = payload.get("grid_rcvd")
        band = payload.get("band")
        if grid_full:
            g4 = grid_full[:4].upper()
            if len(g4) == 4:
                self._worked_grids.add(g4)
                if band:
                    self._worked_grid_band.add((g4, band))
        # Push to ntfy.sh (fire-and-forget, must not block)
        if self.integrations.ntfy and self.integrations.ntfy.enabled:
            from ..integrations.flags import flag_for_call
            from ..integrations.mf_lookup import get_mf_lookup
            band = payload.get("band", "?")
            grid = payload.get("grid_rcvd", "?")
            qso_flag = flag_for_call(call, self.integrations.cty)
            # Marinefunker-Lookup (Sebastian v0.9.0): wenn Partner aktives
            # MF-Mitglied → Badge ⚓ + MFNr in den Push einbauen
            mf_member = get_mf_lookup().lookup(call) if call else None
            mf_suffix = _t("push.mf_suffix", nr=mf_member.mfnr) if mf_member else ""
            prefix = _t("push.new_dxcc_prefix" if is_new_dxcc else "push.qso_complete_prefix")
            title = prefix + (call or "?") + mf_suffix
            # Action-Buttons damit Dad nach jedem QSO direkt vom
            # Lockscreen aus den Modus wechseln kann ohne in die
            # Web-UI rein zu müssen. Tap = HTTP POST gegen Pi-Tailnet.
            # Sebastian v0.4.6: Mode mit in den Push damit auf einen
            # Blick erkennbar ist ob FT8 oder FT4. Format: "DK9XR 15m
            # FT4 IO91" — Mode zwischen Band und Grid einsortiert.
            qso_mode = self.config.operating.mode
            asyncio.create_task(self.integrations.ntfy.notify(
                f"{call} {band} {qso_mode} {grid}",
                title=title,
                priority="high" if is_new_dxcc else "default",
                tags=["radio", "new"] if is_new_dxcc else ["radio"],
                flag=qso_flag,
            ))
        if not self.db_enabled:
            return
        # Leer statt Heimat-Locator, wenn unterwegs kein GPS-Fix da ist — ein
        # fehlender MY_GRIDSQUARE ist ehrlich, JN58 auf See waere falsch.
        my_grid = self.aktueller_locator() or ""
        # On-air frequency = rig dial + audio offset of the QSO. The state
        # machine carries the audio offset in the payload; if missing
        # (legacy producer), fall back to dial-only.
        dial_hz = self._last_rig.freq_hz or 0
        audio_offset_hz = payload.get("freq_offset_hz", 0)
        freq_hz = dial_hz + audio_offset_hz
        gps = self.gps.snapshot
        qso_kwargs = dict(
            call=payload["call"],
            band=payload.get("band", "20m"),
            freq_hz=freq_hz,
            # Sebastian-Bug v0.4.2: state_machine-Payload hat
            # kein mode-Feld -> default "FT8" hat alle QSOs
            # falsch als FT8 geloggt auch wenn wir FT4 fuhren.
            # Jetzt: live aus operating.mode lesen.
            mode=payload.get("mode") or self.config.operating.mode,
            rst_sent=payload.get("rst_sent"),
            rst_rcvd=payload.get("rst_rcvd"),
            grid_rcvd=payload.get("grid_rcvd"),
            qso_start=payload["qso_start"],
            qso_end=payload["qso_end"],
            my_grid=my_grid,
            my_power_w=self._tx_power_w,
            swr_avg=self._swr_mittel_der_bursts(),
            my_lat=gps.lat,
            my_lon=gps.lon,
            # Multi-Operator-Tracking: welcher Operator hat diesen QSO?
            # Aus dem gesendeten Rufzeichen, nicht aus dem aktiven Operator:
            # Am 18.11.2026 kam das Log-Ende eines QSOs als DK9XR zehn
            # Sekunden nach dem Wechsel auf DO3XR an und landete bei DO3XR —
            # dort gab es kein Logbuch fuer DK9XR, die Uploads blieben liegen.
            user_callsign=self._operator_fuer_station(payload.get("station_callsign")),
            # v0.22.0 — Was haben wir tatsaechlich gesendet (mit
            # DX-Prefix falls im Ausland). Null = wie user_callsign.
            station_callsign=payload.get("station_callsign"),
            # Marinefunker-Snapshot (Sebastian v0.9.0): MFNr zum
            # QSO-Zeitpunkt einfrieren — bleibt stabil ueber spaetere
            # PDF-Updates. Null wenn Partner kein aktives Mitglied.
            mf_mfnr=_mf_snapshot_mfnr(payload["call"]),
        )
        try:
            async with session_scope() as s:
                await repository.insert_qso(s, **qso_kwargs)
        except Exception as exc:
            # DATA-C1 (Audit 2026-05-30): ein abgeschlossenes QSO darf NIE
            # still verloren gehen. DB-Write gescheitert (volle SD, Lock,
            # Korruption) → QSO in eine append-only Spill-Datei sichern +
            # lauten ntfy-Alarm. Wird beim naechsten erfolgreichen Write
            # (und beim Start) automatisch nachgetragen.
            log.error("LOG_QSO db write failed: %s — sichere QSO %s in Spill-Datei",
                      exc, qso_kwargs.get("call"))
            await self._spill_qso(qso_kwargs)
            return

        if self._zentrale is not None:
            self._zentrale.neues_qso()
        try:
            await self._drain_spilled_qsos()
        except Exception:
            log.exception("QSO ist gespeichert; Nachtragen der Notdatei fehlgeschlagen")

    # ------------------------------------------------------------------ v0.39.0 Upload-Klassifizierung
    # DATA-H1/H2 (Audit 2026-05-30): QRZ/ClubLog markierten ein QSO bei
    # JEDEM Fehler als "hochgeladen" → transiente Fehler (Rate-Limit,
    # "could not reach login server") fuehrten zu stillem Upload-Verlust.
    # Bei QRZ und ClubLog bleibt eine Ablehnung offen. Nach 15 gewerteten
    # Versuchen melden die Dienste den Rueckstand einmalig.
    _UPLOAD_MAX_ATTEMPTS: typing.ClassVar[int] = 15
    # Nach so vielen AUFEINANDERFOLGENDEN Drain-Zyklus-Crashes (nicht
    # einzelne QSO-Rejects, sondern die ganze Schleife wirft) → ntfy-Alarm.
    # QRZ-Sweep alle 5 min, ClubLog alle 10 min → 4 = QRZ ~20 min / CL ~40 min.
    _DRAIN_FAIL_ALERT_THRESHOLD: typing.ClassVar[int] = 4

    # v0.123.0 — Dupe-Marker sind KEINE Fehler: das QSO liegt bereits
    # drueben, der Upload hat sein Ziel also erreicht. Frueher standen
    # "duplicate"/"already" in _HARD_REJECT_MARKERS; ClubLog antwortet
    # aber woertlich "Dupe", worauf kein einziger Marker passte — zwei
    # QSOs liefen so 12 Wiederholungen lang gegen die Wand (2026-09-12).
    # Getrennt auch deshalb, weil der Bulk-Pfad einen harten Reject auf
    # die GANZE Charge anwendet; ein Dupe gilt nie fuer die Charge.
    _DUPE_MARKERS: typing.ClassVar[tuple[str, ...]] = (
        "dupe", "duplicate", "already logged", "already uploaded",
        "already in the log",
    )
    # Harte Ablehnung = an DIESEM QSO ist etwas falsch; ein zweiter Versuch
    # bringt nichts.
    _HARD_REJECT_MARKERS: typing.ClassVar[tuple[str, ...]] = (
        "invalid adif", "invalid call", "invalid date",
    )
    # Konto-Fehler = am QSO ist nichts falsch, die Zugangsdaten stimmen
    # nicht. Bis 2026-11-14 standen diese Marker oben mit drin: Ein erneuerter
    # Schluessel, der nur in einer der beiden config.yaml nachgezogen war,
    # liess die andere Station alle offenen QSOs als hochgeladen verbuchen,
    # mit einer Warnzeile und ohne Push. Jetzt bleibt alles offen, es gibt
    # eine Meldung, und das Konto ruht sechs Stunden (Club Log sperrt nach
    # wiederholten Fehlanmeldungen die Adresse).
    _KONTO_MARKERS: typing.ClassVar[tuple[str, ...]] = (
        "401", "403", "authentication", "bad password", "invalid api",
        "invalid key", "not authorized", "forbidden",
    )
    _KONTO_PAUSE_S: typing.ClassVar[float] = 6 * 3600.0
    _TRANSIENT_MARKERS: typing.ClassVar[tuple[str, ...]] = (
        "rate", "limit", "busy", "try again", "temporar", "timeout",
        "timed out", "502", "503", "504", "unavailable", "overload",
        "too many", "could not reach", "connection", "reset", "network",
    )

    @classmethod
    def _upload_reject_ist_dupe(cls, msg: str) -> bool:
        """True wenn die Gegenstelle meldet, das QSO liege bereits vor.

        Das ist ein Erfolg, kein Fehler — nur eben einer, den wir nicht
        selbst verursacht haben. Transiente Marker gewinnen auch hier."""
        m = (msg or "").lower()
        if any(t in m for t in cls._TRANSIENT_MARKERS):
            return False
        return any(d in m for d in cls._DUPE_MARKERS)

    @classmethod
    def _upload_reject_ist_konto(cls, msg: str) -> bool:
        """True, wenn der Dienst die Zugangsdaten ablehnt (nicht das QSO)."""
        m = (msg or "").lower()
        if any(t in m for t in cls._TRANSIENT_MARKERS):
            return False
        return any(k in m for k in cls._KONTO_MARKERS)

    def _konto_ruht(self, dienst: str, konto: str) -> bool:
        return time.time() < self._konto_pause_bis.get(f"{dienst}|{konto}", 0.0)

    def _melde_konto_fehler(self, dienst: str, konto: str, text: str) -> None:
        """Zugangsdaten abgelehnt: nichts verbuchen, einmal melden, Konto ruhen lassen."""
        self._konto_pause_bis[f"{dienst}|{konto}"] = time.time() + self._KONTO_PAUSE_S
        log.error("%s lehnt die Zugangsdaten von %s ab (%s) — nichts verbucht, "
                  "naechster Versuch in %.0f h", dienst, konto, text[:160],
                  self._KONTO_PAUSE_S / 3600)
        if self.integrations.ntfy and self.integrations.ntfy.enabled:
            try:
                asyncio.create_task(self.integrations.ntfy.notify(
                    _t("push.upload_konto_msg", service=dienst, konto=konto,
                       hours=int(self._KONTO_PAUSE_S // 3600)),
                    title=_t("push.upload_konto_title", service=dienst),
                    priority="default", tags=["warning"],
                ))
            except Exception:
                pass

    @classmethod
    def _upload_reject_is_hard(cls, msg: str) -> bool:
        """True nur wenn der Reject KLAR hart ist (kein Retry sinnvoll).
        Transiente Marker gewinnen — "could not reach login server" enthaelt
        zwar 'login', ist aber durch 'could not reach' transient."""
        m = (msg or "").lower()
        if any(t in m for t in cls._TRANSIENT_MARKERS):
            return False
        return any(h in m for h in cls._HARD_REJECT_MARKERS)

    async def _note_drain_outcome(self, service: str, exc: Exception | None) -> None:
        """v0.64.5 — Observability gegen still crashende Upload-Loops.

        Jeder Drain-Sweep meldet hier sein Ergebnis. Erfolg → Zähler reset.
        Crash → hochzählen; ab _DRAIN_FAIL_ALERT_THRESHOLD aufeinanderfolgenden
        Crashes EINMALIG ein ntfy-Alarm + ERROR-Log. Vorher war ein Dauer-
        Crash von einem einmaligen Schluckauf nicht zu unterscheiden — der
        tz-Bug stand so ~2 Wochen still (Sebastian 2026-06-02)."""
        if exc is None:
            if self._drain_fail_counts.get(service):
                log.info("%s-Upload-Loop wieder ok nach %d Fehlern",
                         service, self._drain_fail_counts[service])
            self._drain_fail_counts[service] = 0
            self._drain_alerted.discard(service)
            return
        n = self._drain_fail_counts.get(service, 0) + 1
        self._drain_fail_counts[service] = n
        log.warning("%s drain loop hiccup (#%d): %s", service, n, exc)
        if n >= self._DRAIN_FAIL_ALERT_THRESHOLD and service not in self._drain_alerted:
            self._drain_alerted.add(service)
            log.error("%s-Upload-Loop haengt seit %d Zyklen — Uploads stehen: %s",
                      service, n, exc)
            ntfy = self.integrations.ntfy
            if ntfy and ntfy.enabled:
                try:
                    await ntfy.notify(
                        _t("push.upload_stuck_msg", service=service, n=n,
                           err=str(exc)[:140]),
                        title=_t("push.upload_stuck_title", service=service),
                        priority="high",
                        tags=["warning"],
                    )
                except Exception:
                    pass

    def _alert_upload_giveup_many(self, service: str, calls: list[str]) -> None:
        """Ein Push fuer eine ganze aufgegebene Charge (Audit H3)."""
        if not calls:
            return
        if len(calls) == 1:
            self._alert_upload_giveup(service, calls[0])
            return
        if self.integrations.ntfy and self.integrations.ntfy.enabled:
            shown = ", ".join(calls[:8]) + (" …" if len(calls) > 8 else "")
            try:
                asyncio.create_task(self.integrations.ntfy.notify(
                    _t(
                        "push.upload_giveup_many_msg",
                        service=service, n=len(calls), calls=shown,
                        attempts=self._UPLOAD_MAX_ATTEMPTS,
                    ),
                    title=_t("push.upload_giveup_title"),
                    priority="default",
                    tags=["warning"],
                ))
            except Exception:
                pass

    # ----------------------------------------------- Waechter: Upload-Stau
    # Sechs Stunden, nachgemessen an 219 hochgeladenen QSOs (2026-09-12):
    # Median 5,4 Minuten vom QSO-Ende bis zum gelungenen Upload, 90 % unter
    # zehn Minuten. Die einzigen Ueberschreitungen stammen vom 2026-09-08,
    # als der Pi 4B ausfiel und die QSOs bis zum Umzug auf den Pi 5 lagen —
    # da waere die Meldung richtig gewesen. Zwischen Normalbetrieb und
    # Schwelle liegt damit Faktor 66; naeher heranzugehen brächte nichts.
    _UPLOAD_STAU_STUNDEN: typing.ClassVar[float] = 6.0
    _UPLOAD_STAU_PRUEF_S: typing.ClassVar[float] = 1800.0
    _UPLOAD_STAU_MELDE_ABSTAND_S: typing.ClassVar[float] = 86400.0

    async def _upload_stau_waechter_loop(self) -> None:
        """Meldet QSOs, die es nicht ins Logbuch schaffen.

        Der bestehende Drain-Waechter zaehlt abgestuerzte Schleifen. Der
        zaehlt nur, was wirklich wirft — und laesst damit genau den Fall
        durch, der am 2026-09-12 auffiel: ClubLog lehnte zwei QSOs mit
        "Dupe" ab, die Schleife lief sauber weiter, zwoelf Versuche lang,
        dreizehn Stunden ohne ein Wort. Aufgefallen ist das beim Nachsehen,
        nicht durch eine Meldung.

        Dieser Waechter fragt deshalb nicht nach Abstuerzen, sondern nach
        dem Ergebnis: liegt ein QSO laenger als ``_UPLOAD_STAU_STUNDEN``
        unerledigt? Sein Gedaechtnis steht in runtime_state, sonst begaenne
        die Frist nach jedem Neustart von vorn. In der Woche vor dem
        2026-09-12 lagen zwischen zwei Starts im Median zwanzig Minuten —
        das waren sechzig saubere Deploys, kein einziger Absturz, aber die
        Frist haette es genauso oft zurueckgesetzt.

        QSOs ohne zustaendigen Operator oder ohne hinterlegte Zugangsdaten
        bleiben ausgenommen: die liegen absichtlich.
        """
        while True:
            try:
                await self._pruefe_upload_stau()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Upload-Stau-Waechter: %s", exc)
            await asyncio.sleep(self._UPLOAD_STAU_PRUEF_S)

    async def _pruefe_upload_stau(self) -> None:
        from datetime import UTC, datetime

        from sqlalchemy import or_, select

        from ..db import session_scope
        from ..db.models import Qso

        if self.config.demo_mode:
            return
        jetzt = datetime.now(UTC)
        grenze_s = self._UPLOAD_STAU_STUNDEN * 3600.0

        async with session_scope() as s:
            rows = list((await s.execute(
                select(Qso)
                .where(or_(Qso.qrz_uploaded == False,  # noqa: E712
                           Qso.clublog_uploaded == False))  # noqa: E712
                .order_by(Qso.qso_start.asc())
            )).scalars())

            stau: dict[str, list] = {"QRZ": [], "ClubLog": []}
            for qso in rows:
                start = _as_utc(qso.qso_start)
                if start is None or (jetzt - start).total_seconds() < grenze_s:
                    continue
                op = self._operator_for_qso(qso)
                if op is None:
                    continue  # verwaist — liegt absichtlich
                if not qso.qrz_uploaded and op.qrz_key_for(qso.station_callsign):
                    stau["QRZ"].append(qso)
                if not qso.clublog_uploaded and op.clublog_email \
                        and op.clublog_app_password and op.clublog_api_key \
                        and op.clublog_log_for(qso.station_callsign):
                    stau["ClubLog"].append(qso)

            betroffen = {k: v for k, v in stau.items() if v}
            if not betroffen:
                return

            for service, qsos in betroffen.items():
                log.warning(
                    "Upload-Stau: %d QSO(s) seit ueber %.0f h nicht bei %s "
                    "(aeltestes %s)",
                    len(qsos), self._UPLOAD_STAU_STUNDEN, service, qsos[0].call,
                )

            # Push nur einmal je Tag — der Stau loest sich nicht in Minuten.
            if (time.time() - self._upload_stau_gemeldet_at
                    < self._UPLOAD_STAU_MELDE_ABSTAND_S):
                return
            ntfy = self.integrations.ntfy
            if ntfy is None or not ntfy.enabled:
                return
            self._upload_stau_gemeldet_at = time.time()
            self._maybe_persist_runtime_state(force=True)
            service, qsos = next(iter(betroffen.items()))
            try:
                await ntfy.notify(
                    _t("push.upload_stau_msg",
                       n=len(qsos), stunden=int(self._UPLOAD_STAU_STUNDEN),
                       service=service, call=qsos[0].call),
                    title=_t("push.upload_stau_title"),
                    priority="default",
                    tags=["warning"],
                )
            except Exception as exc:
                log.warning("Upload-Stau-Push fehlgeschlagen: %s", exc)

    def _alert_upload_giveup(self, service: str, call: str | None) -> None:
        if self.integrations.ntfy and self.integrations.ntfy.enabled:
            try:
                asyncio.create_task(self.integrations.ntfy.notify(
                    _t(
                        "push.upload_giveup_msg",
                        service=service, call=call, attempts=self._UPLOAD_MAX_ATTEMPTS,
                    ),
                    title=_t("push.upload_giveup_title"),
                    priority="default",
                    tags=["warning"],
                ))
            except Exception:
                pass

    # ------------------------------------------------------------------ AP-Fallback-Watchdog
    _AP_FALLBACK_POLL_S: typing.ClassVar[float] = 15.0

    async def _has_upstream_connection(self) -> bool:
        """Irgendein Ethernet- oder WLAN-Device in NetworkManager verbunden?

        tun (Tailscale) und lo zaehlen nicht — die haengen an einem Upstream,
        sind aber keiner. Ein wlan0 im AP-Modus ist "unmanaged" und damit
        ebenfalls nicht verbunden; den Fall deckt ap_fallback_is_active().
        """
        from ..util import network as net
        rc, out, err = await net._run(
            ["nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "device", "status"],
        )
        if rc != 0:
            raise RuntimeError(f"nmcli device status rc={rc}: {err.strip()}")
        for line in out.splitlines():
            parts = line.split(":")
            if len(parts) < 3:
                continue
            _dev, typ, state = parts[0], parts[1], parts[2]
            if typ in ("ethernet", "wifi") and state.startswith("connected"):
                return True
        return False

    async def ap_fallback_is_active(self) -> bool:
        """Laeuft der AP wirklich? Massgeblich ist hostapd, nicht die
        oneshot-Unit: die bleibt "active" (RemainAfterExit), wenn jemand
        den AP am Unit-Manager vorbei stoppt — so beim Watchdog-Test am
        06.09., danach haette der Watchdog nie wieder einen AP gestartet."""
        from ..util import network as net
        _rc, out, _err = await net._run(
            ["systemctl", "is-active", "ft8-hostapd.service"],
        )
        return out.strip() == "active"

    async def set_ap_fallback(self, active: bool) -> None:
        """AP-Fallback starten/stoppen (sudoers erlaubt genau diese Units)."""
        from ..util import network as net
        action = "start" if active else "stop"
        rc, out, err = await net._run(
            ["systemctl", action, "ft8-ap-fallback.service"], sudo=True, timeout=45.0,
        )
        if rc != 0:
            raise RuntimeError((err or out).strip() or f"systemctl {action} rc={rc}")
        log.warning("AP-Fallback %s", "gestartet" if active else "gestoppt")

    async def _ap_fallback_loop(self) -> None:
        """Ohne Upstream fuer network.fallback_delay_s den eigenen AP oeffnen.

        Die Unit ft8-ap-fallback.service behauptete seit jeher "Started by
        ft8-controller when no upstream WiFi has been reachable" — im Code
        gab es diesen Aufruf nie (Audit 2026-09-06 A4). Der AP kommt nur
        hoch, wenn jemand ihn startet; das ist jetzt dieser Loop.

        Seit 2026-09-12 ist der AP-Modus keine Sackgasse mehr. Vorher blieb
        die Station dort, bis jemand von Hand stoppte oder neu startete —
        und das faellt niemandem auf: im AP-Betrieb gibt es kein Internet,
        also auch keine ntfy-Meldung, mit der sie sich beschweren koennte.
        Wer vom Feldeinsatz heimkommt und durchlaufen laesst, findet sie
        still im eigenen Hotspot wieder, ohne Uploads und ohne Updates.

        Stattdessen: nach ``_AP_RUECKKEHR_NACH_S`` im AP-Betrieb wird der
        Hotspot kurz abgeschaltet und geprueft, ob wieder ein Netz da ist.
        Scannen geht im AP-Modus naemlich nicht (wlan0 ist unmanaged) —
        also muss er dafuer weichen. Kommt binnen
        ``_AP_WLAN_GNADENFRIST_S`` keine Verbindung, geht er sofort wieder
        an, und die naechste Wartezeit verdoppelt sich (bis
        ``_AP_RUECKKEHR_MAX_S``). Damit flattert er nicht, wenn wirklich
        kein Netz in Reichweite ist.

        Wer den Hotspot laenger braucht: Station neu starten, dann laeuft
        die Frist wieder von vorn.
        """
        if self.config.demo_mode:
            return
        import shutil
        if shutil.which("nmcli") is None or shutil.which("systemctl") is None:
            log.info("ap-fallback watchdog: nmcli/systemctl fehlen (Dev-Rechner) — aus")
            return
        while True:
            try:
                await self._ap_fallback_tick()
            except Exception as exc:
                log.warning("ap-fallback watchdog hiccup: %s", exc)
            await asyncio.sleep(self._AP_FALLBACK_POLL_S)

    _ap_fallback_offline_since: float | None = field(default=None, init=False)
    # Seit wann der AP laeuft (monotonic). Beim Start des Controllers None —
    # laeuft der AP aus einer frueheren Sitzung weiter, beginnt die Frist mit
    # dem ersten Tick. "Nach Neustart 15 Minuten AP" ist genau das.
    _ap_aktiv_seit: float | None = field(default=None, init=False)
    # Erfolglose Rueckkehrversuche in Folge — verdoppeln die Wartezeit.
    _ap_rueckkehr_fehlversuche: int = field(default=0, init=False)

    # 15 Minuten reichen, um sich zu verbinden und zu tun, was noetig ist.
    _AP_RUECKKEHR_NACH_S: typing.ClassVar[float] = 900.0
    # So lange bekommt NetworkManager Zeit, ein bekanntes Netz zu greifen.
    # fallback_delay_s steht auf 60 s, der Poll laeuft alle 15 s — 90 s
    # decken beides ab, ohne dass die Station lange ganz ohne Zugang ist.
    _AP_WLAN_GNADENFRIST_S: typing.ClassVar[float] = 90.0
    _AP_RUECKKEHR_MAX_S: typing.ClassVar[float] = 4 * 3600.0
    # Hatte die Station in dieser Sitzung schon einmal Netz? Absichtlich nur
    # im Arbeitsspeicher: nach einem Neustart soll wieder die kurze Frist
    # gelten — ein Start ohne Netz ist der Feldeinsatz, da will man den
    # Hotspot sofort.
    _ap_hatte_upstream: bool = field(default=False, init=False)
    # Faellt das Netz im laufenden Betrieb aus, ist das meist voruebergehend
    # (Router-Neustart, Stoerung). fallback_delay_s steht auf 60 s — damit
    # waere der Hotspot nach gut einer Minute da und nach der neuen Regel
    # eine Viertelstunde geblieben, wegen eines Aussetzers, der sich von
    # selbst erledigt. In vierzehn Tagen hat das WLAN hier kein einziges Mal
    # ausgesetzt (2026-09-12), die kurze Frist ist also reine Vorsicht am
    # falschen Ende.
    _AP_BETRIEB_FRIST_S: typing.ClassVar[float] = 600.0
    # NetworkManager gibt ein WLAN-Profil nach einem einzigen misslungenen
    # Handshake auf ("no-secrets") und versucht es von selbst nicht wieder.
    # Am 13.10.2026 startete der Router nach einem Stromausfall neu, wies
    # die Station einmal ab — und sie blieb 26 Minuten ohne Netz, bis der
    # Umweg ueber den Hotspot das Profil wieder freigab. Deshalb stoesst der
    # Watchdog die gespeicherten Profile selbst an, solange kein Netz da ist.
    _WLAN_ANSTOSS_ABSTAND_S: typing.ClassVar[float] = 60.0
    _wlan_anstoss_at: float = field(default=0.0, init=False)

    async def _wlan_anstossen(self, now: float) -> None:
        if now - self._wlan_anstoss_at < self._WLAN_ANSTOSS_ABSTAND_S:
            return
        self._wlan_anstoss_at = now
        from ..util import network as net
        for profil in await net.list_connections():
            if not profil.autoconnect:
                continue
            ok, fehler = await net.activate(profil.name)
            if ok:
                log.warning("WLAN %s von Hand wieder verbunden — "
                            "NetworkManager hatte aufgegeben", profil.name)
                return
            log.info("WLAN %s nicht erreichbar: %s", profil.name, fehler)

    async def _ap_fallback_tick(self) -> None:
        now = time.monotonic()
        if await self.ap_fallback_is_active():
            self._ap_fallback_offline_since = None
            await self._pruefe_ap_rueckkehr(now)
            return
        if await self._has_upstream_connection():
            self._ap_fallback_offline_since = None
            self._ap_aktiv_seit = None
            self._ap_rueckkehr_fehlversuche = 0
            self._ap_hatte_upstream = True
            return
        # Start ohne Netz → kurze Frist (Feldeinsatz). Aussetzer im Betrieb
        # → abwarten, der kommt meist von selbst zurueck.
        delay = (self._AP_BETRIEB_FRIST_S if self._ap_hatte_upstream
                 else float(self.config.network.fallback_delay_s))
        if self._ap_fallback_offline_since is None:
            self._ap_fallback_offline_since = now
            log.info("ap-fallback watchdog: kein Upstream — AP in %.0f s, "
                     "falls das so bleibt (%s)", delay,
                     "Aussetzer im Betrieb" if self._ap_hatte_upstream
                     else "Start ohne Netz")
            return
        if now - self._ap_fallback_offline_since < delay:
            await self._wlan_anstossen(now)
            return
        log.warning(
            "ap-fallback watchdog: seit %.0f s weder WLAN noch Kabel — starte AP-Fallback",
            now - self._ap_fallback_offline_since,
        )
        await self.set_ap_fallback(True)
        self._ap_fallback_offline_since = None
        self._ap_aktiv_seit = time.monotonic()

    async def _pruefe_ap_rueckkehr(self, now: float) -> None:
        """Der Hotspot laeuft — ist das Netz vielleicht wieder da?

        Herausfinden laesst sich das nur, indem der AP weicht: solange er
        laeuft, ist wlan0 unmanaged und NetworkManager kann nicht suchen.
        Deshalb abschalten, kurz warten, und bei Misserfolg sofort wieder
        anwerfen.
        """
        if self._ap_aktiv_seit is None:
            self._ap_aktiv_seit = now
            return
        frist = min(
            self._AP_RUECKKEHR_NACH_S * (2 ** min(self._ap_rueckkehr_fehlversuche, 5)),
            self._AP_RUECKKEHR_MAX_S,
        )
        if now - self._ap_aktiv_seit < frist:
            return
        log.warning(
            "AP-Rueckkehr: Hotspot laeuft seit %.0f min — schalte ihn ab und "
            "sehe nach, ob wieder ein Netz da ist",
            (now - self._ap_aktiv_seit) / 60.0,
        )
        await self.set_ap_fallback(False)
        ende = time.monotonic() + self._AP_WLAN_GNADENFRIST_S
        while time.monotonic() < ende:
            await asyncio.sleep(10.0)
            if await self._has_upstream_connection():
                log.warning("AP-Rueckkehr: Netz wieder da — Hotspot bleibt aus")
                self._ap_aktiv_seit = None
                self._ap_rueckkehr_fehlversuche = 0
                self._ap_fallback_offline_since = None
                return
        self._ap_rueckkehr_fehlversuche += 1
        naechste = min(
            self._AP_RUECKKEHR_NACH_S * (2 ** min(self._ap_rueckkehr_fehlversuche, 5)),
            self._AP_RUECKKEHR_MAX_S,
        )
        log.warning(
            "AP-Rueckkehr: kein Netz in Reichweite (%d. Versuch) — Hotspot "
            "wieder an, naechster Blick in %.0f min",
            self._ap_rueckkehr_fehlversuche, naechste / 60.0,
        )
        await self.set_ap_fallback(True)
        self._ap_aktiv_seit = time.monotonic()

    # ------------------------------------------------------------------ v0.38.0 Wartung
    _TELEMETRY_RETENTION_DAYS: typing.ClassVar[int] = 90
    _DB_BACKUP_KEEP: typing.ClassVar[int] = 7
    _MAINTENANCE_INTERVAL_S: typing.ClassVar[int] = 86_400  # taeglich

    async def _maintenance_loop(self) -> None:
        """Taeglich: alte Telemetrie prunen (DATA-M1) + QSO-DB sichern
        (DATA-C3). Erster Lauf 5 min nach Start (nicht im Boot-Stress).

        Der Zeitpunkt des letzten Laufs steht seit 2026-09-12 in
        runtime_state. Vorher begann die Frist bei jedem Start neu, und
        "taeglich" hiess in Wahrheit "fuenf Minuten nach jedem Start": in
        sieben Tagen 49 Laeufe statt sieben. Das kostete nicht nur rund
        1,7 GB Schreiblast auf der NVMe statt 238 MB — es machte vor allem
        ``_DB_BACKUP_KEEP`` sinnlos. Die sieben aufbewahrten Sicherungen
        deckten am 12.09. zusammen zwei Stunden und 55 Minuten ab, alle vom
        selben Vormittag, statt der gemeinten Woche.
        """
        from datetime import timedelta

        from ..db import repository, session_scope
        from ..db.session import backup_database
        await asyncio.sleep(300)
        while True:
            rest = self._MAINTENANCE_INTERVAL_S - (time.time() - self._maintenance_at)
            if self._maintenance_at > 0 and rest > 0:
                log.info("Wartung: letzter Lauf vor %.1f h, naechster in %.1f h",
                         (time.time() - self._maintenance_at) / 3600, rest / 3600)
                await asyncio.sleep(min(rest, float(self._MAINTENANCE_INTERVAL_S)))
                continue
            try:
                cutoff = datetime.now(UTC) - timedelta(days=self._TELEMETRY_RETENTION_DAYS)
                async with session_scope() as s:
                    counts = await repository.prune_telemetry(s, cutoff)
                pruned = sum(counts.values())
                if pruned:
                    log.info("Wartung: %d alte Telemetrie-Zeilen geprunt (%s)",
                             pruned, counts)
                dest = await backup_database(keep=self._DB_BACKUP_KEEP)
                if dest is not None:
                    log.info("Wartung: QSO-DB gesichert → %s", dest)
                self._maintenance_at = time.time()
                self._maybe_persist_runtime_state(force=True)
            except Exception as exc:  # noqa: BLE001 — Wartung darf nie crashen
                log.warning("Wartungslauf fehlgeschlagen: %s", exc)
            await asyncio.sleep(self._MAINTENANCE_INTERVAL_S)

    # ------------------------------------------------------------------ v0.36.0 QSO-Spill
    @staticmethod
    def _spill_path() -> "Path | None":
        from ..db.session import get_db_path
        db = get_db_path()
        return (db.parent / "unlogged_qsos.jsonl") if db is not None else None

    @staticmethod
    def _qso_to_jsonable(kwargs: dict) -> dict:
        out: dict = {}
        for k, v in kwargs.items():
            out[k] = v.isoformat() if isinstance(v, datetime) else v
        return out

    @staticmethod
    def _qso_from_jsonable(rec: dict) -> dict:
        out = dict(rec)
        for k in ("qso_start", "qso_end"):
            if isinstance(out.get(k), str):
                try:
                    out[k] = datetime.fromisoformat(out[k])
                except ValueError:
                    pass
        return out

    async def _spill_qso(self, qso_kwargs: dict) -> None:
        """Append-only Sicherung eines nicht-loggbaren QSO + lauter Alarm."""
        path = self._spill_path()
        call = qso_kwargs.get("call")
        if path is not None:
            try:
                line = json.dumps(self._qso_to_jsonable(qso_kwargs)).encode("utf-8")
                fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(fd, "a+b") as fh:
                    os.fchmod(fh.fileno(), 0o600)
                    # Eine beim Stromausfall abgebrochene Zeile abtrennen.
                    if fh.seek(0, os.SEEK_END):
                        fh.seek(-1, os.SEEK_END)
                        if fh.read(1) != b"\n":
                            fh.write(b"\n")
                    fh.write(line + b"\n")
                    fh.flush()
                    os.fsync(fh.fileno())
            except Exception as exc:  # noqa: BLE001 — letzter Strohhalm
                log.error("QSO-SPILL fehlgeschlagen (%s) — QSO %s droht VERLOREN: %r",
                          exc, call, qso_kwargs)
        if self.integrations.ntfy and self.integrations.ntfy.enabled:
            try:
                asyncio.create_task(self.integrations.ntfy.notify(
                    _t("push.spill_msg", call=call),
                    title=_t("push.spill_title"),
                    priority="urgent",
                    tags=["warning"],
                ))
            except Exception:
                pass

    async def _drain_spilled_qsos(self) -> None:
        """Nachtragen, bis alle bestaetigten Zeilen sicher in SQLite stehen."""
        path = self._spill_path()
        if path is None or not self.db_enabled:
            return
        async with self._qso_spill_drain_lock:
            try:
                snapshot = path.read_bytes()
            except FileNotFoundError:
                return
            remaining: list[bytes] = []
            drained = 0
            for line in snapshot.splitlines(keepends=True):
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                    if not isinstance(rec, dict):
                        raise ValueError("QSO record must be an object")
                    kwargs = self._qso_from_jsonable(rec)
                    async with session_scope() as session:
                        inserted = await repository.replay_spilled_qso(session, **kwargs)
                    drained += int(inserted)
                except Exception:
                    # Auch eine beschaedigte Zeile behalten. Sie kann noch
                    # genug Informationen fuer eine manuelle Rettung enthalten.
                    remaining.append(line)

            # Zwischen Snapshot und letztem Commit darf _spill_qso weiter
            # anhaengen. Ab dem erneuten Lesen bis zur Ablage gibt es kein
            # await, daher ist der Vergleich mit dem anhaengenden Ende atomar
            # gegenueber den Schreibern dieses Prozesses.
            aktuell = path.read_bytes()
            if not aktuell.startswith(snapshot):
                log.warning("QSO-Notdatei wurde waehrend des Nachtrags von aussen geaendert")
                return
            offen = b"".join(remaining) + aktuell[len(snapshot):]
            if not offen.strip():
                path.unlink()
            elif offen != aktuell:
                from ..util.atomicfile import atomic_write_with_backup

                atomic_write_with_backup(path, offen)
            if drained:
                log.info("QSO-Spill: %d QSO(s) nachgetragen", drained)
                if self._zentrale is not None:
                    self._zentrale.neues_qso()

    # ------------------------------------------------------------------ v0.15.0 reputation
    # Bail-Reason → Score-Delta. picked_another zaehlt NICHT (das ist
    # Pech, nicht Verhalten der Station). ClassVar damit der dataclass
    # die nicht als Field interpretiert.
    _BAIL_SCORE_WEIGHTS: typing.ClassVar[dict[str, int]] = {
        "picked_another": 0,
        "max_resends": 2,
        "went_silent": 1,
        "report_never_closed": 1,
    }
    _SOFT_BLACKLIST_THRESHOLD: typing.ClassVar[int] = 5
    _MIN_ATTEMPTS_FOR_BLACKLIST: typing.ClassVar[int] = 3
    # DX-Cluster-DXCC-Spots erst pushen, wenn das Log genug gearbeitete
    # DXCC kennt — sonst saehe jede frische/rig-lose Station alles als "neu".
    _MIN_WORKED_DXCC_FOR_SPOTS: typing.ClassVar[int] = 20
    _SUCCESS_SCORE_DELTA: typing.ClassVar[int] = -5

    async def _do_qso_bail(self, payload: dict) -> None:
        """Reputation-Update bei jedem Bail aus dem State-Machine.

        Updated DB-Eintrag (attempts +1, score += weight, last_reason).
        Triggert ggf. Soft-Blacklist-Aufnahme.
        """
        call = base_call(payload.get("call"))
        reason = payload.get("reason") or "unknown"
        if not call:
            return
        weight = self._BAIL_SCORE_WEIGHTS.get(reason, 0)
        try:
            async with session_scope() as s:
                row = await s.get(DbCallReputation, call)
                now = datetime.now(UTC)
                if row is None:
                    row = DbCallReputation(
                        call=call,
                        score=weight,
                        attempts=1,
                        successes=0,
                        last_attempt_at=now,
                        last_reason=reason,
                    )
                    s.add(row)
                else:
                    row.score = (row.score or 0) + weight
                    row.attempts = (row.attempts or 0) + 1
                    row.last_attempt_at = now
                    row.last_reason = reason
                # In-Memory-Set updaten falls jetzt ueber Threshold
                if (row.score >= self._SOFT_BLACKLIST_THRESHOLD
                        and row.attempts >= self._MIN_ATTEMPTS_FOR_BLACKLIST):
                    self._soft_blacklist.add(call)
                    log.info(
                        "Soft-Blacklist: %s (score=%d, attempts=%d, reason=%s)",
                        call, row.score, row.attempts, reason,
                    )
        except Exception as exc:
            log.warning("reputation bail-update failed for %s: %s", call, exc)
        await self._log_pick_attempt(call, "bailed", bail_reason=reason)

    async def _telemetrie_erfolg(self, call: str | None) -> None:
        """Die beiden Telemetrie-Schritte eines erfolgreichen QSOs, NACHEINANDER.

        Als zwei getrennte Tasks gestartet lieferten sie sich ein Rennen:
        Lief _stemple_versuch_nach zuerst, sah es nur die alte bailed-Zeile,
        fand keinen gebuchten Erfolg und korrigierte sie — und gleich darauf
        schrieb _log_pick_attempt die eigentliche completed-Zeile dazu. Ein
        QSO stand dann mit zwei Erfolgen in der Telemetrie und trieb die
        Quote nach oben. Am 2026-09-13 in sechs Stunden dreimal passiert
        (YO6LM, CS7BMX, EA5D), schlimmer als der Fehler, den der Eingriff
        beheben sollte.

        Erst die regulaere Zeile, dann die Korrektur: Sie findet den frisch
        gebuchten Erfolg und laesst die Finger davon.
        """
        await self._log_pick_attempt(call, "completed")
        await self._stemple_versuch_nach(call, datetime.now(UTC))

    _NACHSTEMPEL_FENSTER_S = 900.0
    """Wie weit zurueck ein Versuch zu einem QSO gehoeren kann."""

    async def _stemple_versuch_nach(self, call: str | None, qso_start: datetime) -> None:
        """Einen als gescheitert gebuchten Versuch korrigieren, wenn das QSO doch kam.

        Der Ablauf, der das erzeugt: Die Station bricht ab (``went_silent``),
        schreibt die Telemetrie-Zeile und wirft die Metadaten weg. Meldet
        sich die Gegenstation danach doch noch und das QSO kommt zustande,
        gibt es keinen Weg zurueck zu der Zeile — sie bleibt auf "bailed"
        stehen. Ueber die erste Woche waren das vier von 1239 Abbruechen,
        also 0,3 %; die Quoten verschiebt das nicht messbar, aber es macht
        jede Einzelfallpruefung unzuverlaessig.

        Korrigiert wird nur, was eindeutig ist: die juengste bailed-Zeile
        VOR dem QSO, innerhalb des Fensters, und nur wenn fuer dasselbe
        Rufzeichen in diesem Fenster nicht schon ein Erfolg gebucht ist.
        Ein erneuter Anruf nach einem laengst gefahrenen QSO (Dupe) ist zu
        Recht gescheitert und bleibt unangetastet — er liegt NACH dem QSO.
        """
        if not self.db_enabled:
            return
        key = base_call(call)
        if not key:
            return
        try:
            from sqlalchemy import select

            from ..db.models import PickAttempt
            frueh = qso_start - timedelta(seconds=self._NACHSTEMPEL_FENSTER_S)
            async with session_scope() as s:
                zeilen = list((await s.execute(
                    select(PickAttempt)
                    .where(PickAttempt.target_call == key)
                    .where(PickAttempt.ts >= frueh)
                    .where(PickAttempt.ts <= qso_start)
                    .order_by(PickAttempt.ts.desc())
                )).scalars())
                if any(z.outcome == "completed" for z in zeilen):
                    return          # schon korrekt gebucht
                offen = next((z for z in zeilen if z.outcome != "completed"), None)
                if offen is None:
                    return
                grund = offen.bail_reason or "bailed"   # vor dem Ueberschreiben lesen
                # _as_utc, weil SQLite DateTime-Spalten tz-naiv zurueckgibt.
                # Ohne das wirft die Subtraktion, der except-Block schluckt
                # es, und das Nachstempeln greift nie — still. Genau so
                # standen im Mai drei Wochen lang die Uploads (s. _as_utc).
                _ts = _as_utc(offen.ts)
                versatz = (qso_start - _ts).total_seconds()
                offen.outcome = "completed"
                offen.bail_reason = None
                offen.nachgestempelt = True
                log.info(
                    "Versuch %s von %s stand auf '%s', das QSO kam %.0f s spaeter "
                    "doch zustande — Telemetrie korrigiert",
                    key, _ts.strftime("%H:%M:%S"), grund, versatz,
                )
        except Exception as exc:
            log.debug("Nachstempeln fehlgeschlagen: %s", exc)

    async def _log_pick_attempt(
        self, call: str | None, outcome: str, *, bail_reason: str | None = None
    ) -> None:
        """v0.30.0 — schreibt beim QSO-Ausgang eine pick_attempt-Telemetrie-
        Zeile, sofern der Pick Hunt-Metadaten hinterlegt hat. Pop nach
        base_call (passend zu LOG_QSO/QSO_BAIL). Reine Messung, fail-soft.

        2026-09-10: Bis v0.86.0 stand hier "Antworten auf unseren CQ haben
        keine Meta → werden NICHT gemessen". Genau das war die Luecke — die
        Sequenz-Fehler steckten in diesem Weg, und ohne Zahlen war weder zu
        sehen, wie oft er vorkommt, noch ob die Reparaturen wirken. Seit
        v0.87.0 legt die State-Machine auch fuer eingehende Anrufe Meta an
        (_note_inbound_attempt), erkennbar am pick_kind: inbound_grid,
        inbound_report, inbound_resume."""
        key = base_call(call)
        if not key:
            return
        meta = self.state_machine.ctx.hunt_attempt_meta.pop(key, None)
        if meta is None or not self.db_enabled:
            return
        # v0.64.0 — Distanz (Grosskreis my_grid↔target_grid) + Kontinent (cty),
        # beide fail-soft (None bei fehlendem Grid / Lookup-Fehler).
        distance_km: int | None = None
        try:
            my_grid = self.aktueller_locator()
            tgt_grid = meta.get("target_grid")
            if my_grid:
                from ..util.maidenhead import great_circle, locator_to_latlon
                la1, lo1 = locator_to_latlon(my_grid)
                if tgt_grid:
                    la2, lo2 = locator_to_latlon(tgt_grid)
                    _dist_km, _bearing = great_circle(la1, lo1, la2, lo2)
                    distance_km = int(round(_dist_km))
                elif self.integrations.cty is not None:
                    rec = self.integrations.cty.lookup(key)
                    if (
                        rec is not None
                        and rec.entity.lat is not None
                        and rec.entity.lon is not None
                    ):
                        _dist_km, _bearing = great_circle(
                            la1, lo1, rec.entity.lat, rec.entity.lon,
                        )
                        distance_km = int(round(_dist_km))
        except Exception:
            distance_km = None
        continent: str | None = None
        try:
            cty = self.integrations.cty
            if cty is not None:
                rec = cty.lookup(key)
                if rec is not None and rec.entity is not None:
                    continent = rec.entity.continent or None
        except Exception:
            continent = None
        try:
            async with session_scope() as s:
                await repository.insert_pick_attempt(
                    s,
                    ts=meta.get("ts") or datetime.now(UTC),
                    target_call=key,
                    target_call_raw=meta.get("target_call_raw"),
                    user_callsign=self.config.operator.callsign,
                    psk_heard_us=bool(meta.get("psk_heard_us")),
                    was_worked=meta.get("was_worked"),
                    was_new_dxcc=meta.get("was_new_dxcc"),
                    n_decodes=meta.get("n_decodes"),
                    snr_db=meta.get("snr_db"),
                    dt_s=meta.get("dt_s"),
                    band=meta.get("band"),
                    pick_age_s=meta.get("pick_age_s"),
                    pick_kind=meta.get("pick_kind"),
                    freq_offset_hz=meta.get("freq_offset_hz"),
                    target_grid=meta.get("target_grid"),
                    n_resends=meta.get("n_resends"),
                    n_cq_resends=meta.get("n_cq_resends"),
                    ziel_stufe=meta.get("ziel_stufe"),
                    stale_slots=meta.get("stale_slots"),
                    mode=self.config.operating.mode,
                    tx_power_w=self._tx_power_w,
                    winning_tier=meta.get("winning_tier"),
                    reply_kind=meta.get("reply_kind"),
                    pre_decode=meta.get("pre_decode"),
                    fern_gate=meta.get("fern_gate"),
                    zellen_arm=meta.get("zellen_arm"),
                    schwach_arm=meta.get("schwach_arm"),
                    kontroll_arm=meta.get("kontroll_arm"),
                    ew_arm=meta.get("ew_arm"),
                    tx_offset_s=meta.get("tx_offset_s"),
                    n_candidates=meta.get("n_candidates"),
                    was_tailend=meta.get("was_tailend"),
                    hunt_priority=meta.get("hunt_priority"),
                    psk_snr=meta.get("psk_snr"),
                    qso_duration_s=meta.get("qso_duration_s"),
                    our_snr_received=meta.get("our_snr_received"),
                    distance_km=distance_km,
                    continent=continent,
                    outcome=outcome,
                    bail_reason=bail_reason,
                )
        except Exception as exc:
            log.warning("pick_attempt write failed for %s: %s", key, exc)

    async def _aggregate_active_hours(self, s, siblings: set[str]) -> set[tuple[str, int]]:
        """v0.16.0 — Aggregate QSO-DB into (continent, hour) Top-50% pro
        Continent.

        Geht die letzten 90 Tage durch, mapped call → continent ueber
        cty.dat, zählt QSOs pro (continent, hour-of-day-UTC). Nimmt
        pro Continent die Stunden mit count >= Median als "aktiv".

        v0.28.0: ueber alle On-Air-Calls derselben Person (siblings).
        """
        from sqlalchemy import select as _select
        cty = self.integrations.cty
        if cty is None:
            return set()
        try:
            rows = (await s.execute(
                _select(Qso.call, Qso.qso_start).where(
                    Qso.user_callsign.in_(siblings),
                    Qso.qso_start.isnot(None),
                )
            )).all()
        except Exception as exc:
            log.warning("active-hours aggregation: db query failed: %s", exc)
            return set()
        # Count: continent → {hour: count}
        counts: dict[str, dict[int, int]] = {}
        for call, ts in rows:
            if not call or ts is None:
                continue
            try:
                rec = cty.lookup(call)
            except Exception:
                continue
            if rec is None or rec.entity is None:
                continue
            cont = rec.entity.continent
            if not cont:
                continue
            hour = ts.hour if hasattr(ts, "hour") else None
            if hour is None:
                continue
            counts.setdefault(cont, {}).setdefault(hour, 0)
            counts[cont][hour] += 1
        # Pro Continent: nimm Stunden mit count >= Median als aktiv.
        active: set[tuple[str, int]] = set()
        for cont, hour_counts in counts.items():
            if len(hour_counts) < 2:
                # Zu wenig Datenpunkte → alle Stunden aktiv (keine
                # falsche Negativ-Annahme).
                for h in hour_counts:
                    active.add((cont, h))
                continue
            sorted_counts = sorted(hour_counts.values())
            median = sorted_counts[len(sorted_counts) // 2]
            for hour, c in hour_counts.items():
                if c >= median:
                    active.add((cont, hour))
        if active:
            log.info(
                "active-hours: %d (continent, hour) Tuples aus %d QSOs",
                len(active), len(rows),
            )
        return active

    async def _persist_freq_reputation_attempt(self, key: tuple[str, int]) -> None:
        """v0.18.0 — Inkrementiere attempts-Counter im DB-Eintrag."""
        band, bin_hz = key
        try:
            async with session_scope() as s:
                row = await s.get(DbFreqReputation, (band, bin_hz))
                now = datetime.now(UTC)
                if row is None:
                    s.add(DbFreqReputation(
                        band=band, audio_bin_hz=bin_hz,
                        attempts=1, successes=0, last_used_at=now,
                    ))
                else:
                    row.attempts = (row.attempts or 0) + 1
                    row.last_used_at = now
        except Exception as exc:
            _log_loop_exc("freq-rep attempt persist", exc)

    async def _persist_freq_reputation_success(self, key: tuple[str, int]) -> None:
        """v0.18.0 — Inkrementiere successes-Counter im DB-Eintrag."""
        band, bin_hz = key
        try:
            async with session_scope() as s:
                row = await s.get(DbFreqReputation, (band, bin_hz))
                now = datetime.now(UTC)
                if row is None:
                    s.add(DbFreqReputation(
                        band=band, audio_bin_hz=bin_hz,
                        attempts=0, successes=1, last_used_at=now,
                    ))
                else:
                    row.successes = (row.successes or 0) + 1
                    row.last_used_at = now
        except Exception as exc:
            _log_loop_exc("freq-rep success persist", exc)

    async def handle_dxpedition_add(
        self, call: str, start_date: datetime, end_date: datetime,
        note: str | None = None,
    ) -> None:
        """v0.19.0 — DXpedition-Schedule-Eintrag hinzufuegen."""
        call = (call or "").upper().strip()
        if not call:
            return
        my_call = self.config.operator.callsign
        try:
            async with session_scope() as s:
                exists = await s.get(DbDxpeditionSchedule, call)
                if exists is None:
                    s.add(DbDxpeditionSchedule(
                        call=call, user_callsign=my_call,
                        start_date=start_date, end_date=end_date,
                        note=note, added=datetime.now(UTC),
                        auto_added_to_watchlist=False, reminder_sent=False,
                    ))
                else:
                    exists.start_date = start_date
                    exists.end_date = end_date
                    if note is not None:
                        exists.note = note
                    if exists.user_callsign is None:
                        exists.user_callsign = my_call
        except Exception as exc:
            log.warning("dxpedition add DB failed: %s", exc)

    async def handle_dxpedition_remove(self, call: str) -> None:
        call = (call or "").upper().strip()
        if not call:
            return
        try:
            async with session_scope() as s:
                row = await s.get(DbDxpeditionSchedule, call)
                if row is not None:
                    was_auto = row.auto_added_to_watchlist
                    await s.delete(row)
                    if was_auto:
                        # Watchlist-Eintrag auch entfernen
                        wl_row = await s.get(DbWatchlist, call)
                        if wl_row is not None:
                            await s.delete(wl_row)
                        self._watchlist_calls.discard(call)
        except Exception as exc:
            log.warning("dxpedition remove DB failed: %s", exc)

    async def _dxped_ng3k_import_loop(self) -> None:
        """v0.19.1 — Periodischer Auto-Import von ng3k.com/Misc/adxo.html.

        Alle 6h fetched + merged in dxpedition_schedule:
        - Neue Calls → einfuegen mit source='ng3k'
        - Existierende ng3k-Eintraege → Dates/Info aktualisieren
        - source='manual' Eintraege werden NIE ueberschrieben

        Boot-Grace 30s damit Service-Start nicht direkt mit Netz-Call
        blockiert wird.
        """
        from ..integrations.dxped_ng3k import fetch_ng3k
        await asyncio.sleep(30)
        while True:
            try:
                entries = await fetch_ng3k()
                added = 0
                updated = 0
                async with session_scope() as s:
                    for e in entries:
                        existing = await s.get(DbDxpeditionSchedule, e.call)
                        if existing is None:
                            s.add(DbDxpeditionSchedule(
                                call=e.call,
                                user_callsign=self.config.operator.callsign,
                                start_date=e.start,
                                end_date=e.end,
                                note=f"{e.dxcc_name}: {e.info}".strip(": "),
                                added=datetime.now(UTC),
                                auto_added_to_watchlist=False,
                                reminder_sent=False,
                                source="ng3k",
                            ))
                            added += 1
                        elif existing.source == "ng3k":
                            # Auto-Import: refresh dates + info, behalte
                            # auto_added_to_watchlist + reminder_sent.
                            existing.start_date = e.start
                            existing.end_date = e.end
                            new_note = f"{e.dxcc_name}: {e.info}".strip(": ")
                            if new_note and new_note != existing.note:
                                existing.note = new_note
                            updated += 1
                        # source='manual' → NICHT anfassen
                log.info(
                    "ng3k-import: %d entries fetched, %d added, %d updated",
                    len(entries), added, updated,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("ng3k-import hiccup: %s", exc)
            await asyncio.sleep(6 * 3600)

    async def _dxpedition_schedule_loop(self) -> None:
        """v0.19.0 — Background-Loop pflegt die Watchlist auf Basis
        des DXpedition-Schedule.

        Alle 30 min:
        - Innerhalb [start, end] UND nicht auto_added → in Watchlist + Mark
        - 24h vor start UND noch keine reminder_sent → ntfy-Push, Mark
        - Nach end + auto_added → aus Watchlist raus + Eintrag bleibt
          (User kann ihn manuell loeschen)
        """
        from datetime import timedelta
        await asyncio.sleep(10)  # boot grace
        while True:
            try:
                now = datetime.now(UTC)
                async with session_scope() as s:
                    rows = list(
                        (await s.execute(select(DbDxpeditionSchedule))).scalars()
                    )
                    await s.commit()
                    for row in rows:
                        # tz-Angleich: SQLite gibt start/end_date naiv zurueck,
                        # now ist aware → Vergleich crasht sonst (gleiche
                        # Bugklasse wie die Upload-Loops, Sebastian 2026-06-02).
                        sd = _as_utc(row.start_date)
                        ed = _as_utc(row.end_date)
                        # 24h-Reminder
                        if (not row.reminder_sent
                                and sd - timedelta(hours=24) <= now < sd):
                            ntfy = self.integrations.ntfy
                            if ntfy and ntfy.enabled:
                                try:
                                    await ntfy.notify(
                                        title=_t("push.dxped_reminder_title", call=row.call),
                                        message=(
                                            f"{row.note or ''} · "
                                            f"{row.start_date:%Y-%m-%d %H:%M}–"
                                            f"{row.end_date:%Y-%m-%d %H:%M} UTC"
                                        ),
                                        tags=["satellite_antenna"],
                                    )
                                except Exception:
                                    pass
                            row.reminder_sent = True
                        # Auto-add zur Watchlist wenn aktiv
                        active = sd <= now <= ed
                        if active and not row.auto_added_to_watchlist:
                            norm_call = row.call.upper()
                            self._watchlist_calls.add(norm_call)
                            self._watchlist_sources[norm_call] = "ng3k_auto"
                            wl_row = await s.get(DbWatchlist, row.call)
                            if wl_row is None:
                                s.add(DbWatchlist(
                                    call=row.call,
                                    user_callsign=row.user_callsign,
                                    added=now,
                                    note=f"DXpedition (auto): {row.note or ''}".strip(),
                                    source="ng3k_auto",
                                ))
                            row.auto_added_to_watchlist = True
                            log.info(
                                "DXpedition QRV: %s in Watchlist (%s–%s)",
                                row.call, row.start_date, row.end_date,
                            )
                        # Auto-remove wenn vorbei
                        if not active and row.auto_added_to_watchlist and now > ed:
                            self._watchlist_calls.discard(row.call.upper())
                            wl_row = await s.get(DbWatchlist, row.call)
                            if wl_row is not None:
                                await s.delete(wl_row)
                            row.auto_added_to_watchlist = False
                            log.info(
                                "DXpedition vorbei: %s aus Watchlist entfernt",
                                row.call,
                            )
                        await s.commit()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("dxpedition-schedule-loop hiccup: %s", exc)
            await asyncio.sleep(1800)  # 30 min

    async def handle_reputation_reset(self, call: str) -> None:
        """v0.15.0 — User-triggered Soft-Blacklist-Removal.

        Entfernt den DB-Eintrag UND das In-Memory-Set. Nach Reset
        ist der Call wieder neutral fuer den Picker.
        """
        call = base_call(call)
        if not call:
            return
        self._soft_blacklist.discard(call)
        try:
            async with session_scope() as s:
                row = await s.get(DbCallReputation, call)
                if row is not None:
                    await s.delete(row)
        except Exception as exc:
            log.warning("reputation reset DB-delete failed: %s", exc)

    async def _record_qso_success(self, call: str) -> None:
        """Erfolg vergibt — Score Richtung 0 ziehen, ggf. Soft-Blacklist
        verlassen."""
        call = base_call(call)
        if not call:
            return
        try:
            async with session_scope() as s:
                row = await s.get(DbCallReputation, call)
                now = datetime.now(UTC)
                if row is None:
                    row = DbCallReputation(
                        call=call,
                        score=self._SUCCESS_SCORE_DELTA,
                        attempts=0,
                        successes=1,
                        last_attempt_at=now,
                        last_reason="success",
                    )
                    s.add(row)
                else:
                    row.score = (row.score or 0) + self._SUCCESS_SCORE_DELTA
                    row.successes = (row.successes or 0) + 1
                    row.last_attempt_at = now
                    row.last_reason = "success"
                # Aus Soft-Blacklist raus wenn unter Threshold
                if row.score < self._SOFT_BLACKLIST_THRESHOLD:
                    self._soft_blacklist.discard(call)
        except Exception as exc:
            log.warning("reputation success-update failed for %s: %s", call, exc)

    def _rig_am_usb(self) -> bool | None:
        """Ist die serielle Schnittstelle des Rigs da? None = nicht zu sagen.

        Ein ausgeschaltetes IC-7300 verschwindet ganz vom USB (10.10.2026).
        Antwortet das Rig dagegen nicht, obwohl es am USB haengt, ist das
        eine Stoerung — die soll weiter laut gemeldet werden.
        """
        if getattr(self.config, "demo_mode", False):
            return None
        pfad = getattr(self.config.rig, "serial_device", None)
        if not pfad:
            return None
        try:
            return Path(pfad).exists()
        except OSError:
            return None

    def _rig_weg_faellig(self) -> bool:
        """Seit ueber einer Minute kein Kontakt UND das Rig ist nicht am USB."""
        if self._rig_am_usb() is not False:
            return False
        bezug = self._last_rig_at if self._last_rig_at is not None else self._gestartet_mono
        return time.monotonic() - bezug > 60.0

    def _rig_weg_indizien(self) -> tuple[list[str], bool]:
        """Was beim Verschwinden des Rigs zu sehen war — und ob es verdaechtig ist.

        Ausschalten und Ausfall sehen am USB gleich aus. Unterscheiden laesst
        es sich nur an den Umstaenden: Am 02.10.2026 fiel das Rig eine Sekunde
        nach dem Ende einer Aussendung aus; am 10.10. wurde es im Empfang
        ausgeschaltet, nachdem jemand minutenlang am Geraet bedient hatte.
        """
        jetzt = time.monotonic()
        letzter_kontakt = self._last_rig_at or jetzt
        gruende: list[str] = []
        verdacht = False
        if self._ptt_on_at > 0 and letzter_kontakt - self._ptt_on_at < 20.0:
            gruende.append(_t("push.rig_weg_g_tx"))
            verdacht = True
        else:
            gruende.append(_t("push.rig_weg_g_kein_tx"))
        werte = [w for w in self._vd_log.values() if w]
        if werte:
            vd = max(werte, key=lambda w: w[1])[0]
            op = self.config.operating
            if vd > op.rig_vd_max_v or vd < op.rig_vd_min_v:
                gruende.append(_t("push.rig_weg_g_spannung_schlecht", v=f"{vd:.1f}"))
                verdacht = True
            else:
                gruende.append(_t("push.rig_weg_g_spannung_ok", v=f"{vd:.1f}"))
        if self._rig_bedient_at > 0 and jetzt - self._rig_bedient_at < 900.0:
            gruende.append(_t("push.rig_weg_g_bedient"))
        return gruende, verdacht

    async def _melde_rig_weg(self, *, erkannt: bool = False) -> None:
        """EINE Meldung, wenn das Rig vom USB verschwindet — statt TX-Lock in
        hoechster Dringlichkeit bei jedem Neustart und stuendlich 'Sendesperre
        haengt'. Dringend nur, wenn es nicht nach Ausschalten aussieht."""
        if self._rig_weg_seit and not erkannt:
            return
        self._rig_weg_seit = self._rig_weg_seit or time.time()
        self._maybe_persist_runtime_state(force=True)
        gruende, verdacht = self._rig_weg_indizien()
        log.warning("Rig vom USB verschwunden (%s): %s",
                    "verdaechtig" if verdacht else "vermutlich ausgeschaltet",
                    "; ".join(gruende))
        ntfy = self.integrations.ntfy
        if ntfy is None or not ntfy.enabled:
            return
        try:
            await ntfy.notify(
                _t("push.rig_weg_verdacht" if verdacht else "push.rig_weg_aus",
                   gruende="; ".join(gruende)),
                title=_t("push.rig_weg_title"),
                priority="urgent" if verdacht else "default",
                tags=["warning"] if verdacht else ["electric_plug"],
            )
        except Exception as exc:
            log.debug("Rig-weg-Push nicht zugestellt: %s", exc)

    async def _melde_rig_da(self) -> None:
        seit = self._rig_weg_seit
        if not seit:
            return
        self._rig_weg_seit = 0.0
        self._maybe_persist_runtime_state(force=True)
        minuten = max(0.0, (time.time() - seit) / 60.0)
        dauer = f"{minuten:.0f} min" if minuten < 120 else f"{minuten / 60.0:.1f} h"
        log.info("Rig wieder da nach %s", dauer)
        ntfy = self.integrations.ntfy
        if ntfy is None or not ntfy.enabled:
            return
        try:
            await ntfy.notify(_t("push.rig_da_msg", dauer=dauer),
                              title=_t("push.rig_da_title"),
                              priority="default", tags=["white_check_mark"])
        except Exception as exc:
            log.debug("Rig-da-Push nicht zugestellt: %s", exc)

    async def _do_tx_locked(self, payload: dict) -> None:
        reason = payload.get("reason") or "unbekannt"
        log.warning("TX_LOCKED: %s", reason)
        if "rig_link_guard" in reason and self._rig_am_usb() is False:
            await self._melde_rig_weg()
            return
        # Vor der ersten echten Hardware-Messung stehen alle Werte bewusst auf
        # "unmoeglich" (Uhr +99 s ...). Eine Sperre aus diesem Fenster hebt
        # _loese_startsperre nach der ersten Messung selbst auf — der Push
        # dazu kam trotzdem nach jedem Hochfahren (Sebastian 2026-11-18:
        # "die nervige Zeitabweichungs-Warnung"). Bleibt ein echter Grund
        # bestehen, meldet ihn der Sperr-Waechter.
        if self._erste_hw_messung_offen:
            log.info("TX-Sperre in der Startphase (%s) — kein Push, wird nach der "
                     "ersten Messung geprueft", reason)
            return
        # ntfy-Push wenn aktiviert. Wichtig bei SWR/PA-Schutz-Locks
        # weil Dad sonst evtl. nicht merkt dass die Kiste still steht.
        # priority=urgent damit das Handy klingelt auch bei stumm-Modus.
        ntfy = self.integrations.ntfy
        if ntfy and ntfy.enabled:
            # Tags fürs Symbol — warning fürs Allgemeine, antenna-Symbol
            # wenn SWR der Auslöser war (häufigster Lock-Grund).
            tags = ["warning"]
            if "swr" in reason.lower():
                tags.append("antenna_bars")
            try:
                await ntfy.notify(
                    _t("lock.tx_locked_prefix", reason=reason),
                    title=_t(
                        "push.tx_lock_title",
                        host=self.config.operating.public_hostname or "Pi",
                    ),
                    priority="urgent",
                    tags=tags,
                )
            except Exception as exc:
                log.warning("tx_locked ntfy push failed: %s", exc)

    # ------------------------------------------------------------------ fan-out helpers
    def _push_decode(self, decode: DecodedMsg) -> None:
        for q in list(self._decode_subscribers):
            try:
                q.put_nowait(decode)
            except asyncio.QueueFull:
                # Slow consumer — drop oldest to make room
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
                with contextlib.suppress(asyncio.QueueFull):
                    q.put_nowait(decode)

    def _push_status(self) -> None:
        snap = self.status()
        for q in list(self._state_subscribers):
            try:
                q.put_nowait(snap)
            except asyncio.QueueFull:
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
                with contextlib.suppress(asyncio.QueueFull):
                    q.put_nowait(snap)
