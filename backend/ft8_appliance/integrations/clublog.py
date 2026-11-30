"""ClubLog real-time uploader — offline-tolerant, parallel zu QRZ-Logbook.

ClubLog (https://clublog.org) ist Michael G7VJR's DXCC-Tracker mit
DXpedition-Match-Engine + OQRS. API:

* Endpoint: ``https://clublog.org/realtime.php`` (one-QSO-per-call)
* Form-encoded POST mit ``email``, ``password`` (= Application Password),
  ``callsign`` (Logger-Call) und ``adif`` (Single-Record-ADIF).
* Response: ``200 OK`` + plain "OK" bei Erfolg, sonst Fehlertext im Body.

Wir bleiben bei dem dummen Network-Layer-Schema von qrz_logbook: ein POST
pro QSO, kurzes Timeout, return None bei OK oder raise. Drain-Logik (batch,
retry, queue depth) lebt im Orchestrator.

Note: ClubLog akzeptiert nur Application Passwords (generiert in
Settings → Application Passwords), NICHT das normale Login-Passwort.
Application Passwords sind 1× sichtbar bei Erstellung; danach weg.
Plus separater API-Key (40-char hex) via clublog.org/requestapikey.php.
"""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import urlencode

import httpx

from ..util.adif import adif_mode
from ..db.models import Qso

log = logging.getLogger(__name__)

CLUBLOG_URL = "https://clublog.org/realtime.php"
CLUBLOG_BULK_URL = "https://clublog.org/putlogs.php"
CLUBLOG_WATCH_URL = "https://clublog.org/watch.php"


class ClubLogError(RuntimeError):
    """Raised when ClubLog refuses an upload (bad credentials, duplicate, ...)."""


@dataclass(slots=True)
class ClubLogRegistration:
    """Ergebnis des Pre-Flight-Checks via watch.php."""
    ok: bool                 # Anfrage erfolgreich (API-Key gueltig etc.)
    registered: bool         # Call ist ClubLog bekannt (clublog_user)
    reason: str | None = None
    raw: dict = field(default_factory=dict)


def _qso_to_adif(qso: Qso, my_call: str) -> str:
    """Convert a :class:`Qso` row to a single-record ADIF string.

    ClubLog akzeptiert das ADI-Format (Tags <FIELD:LEN>VALUE) — selbe
    Convention wie QRZ. ClubLog ignoriert unbekannte Felder, also ist
    der Output identisch zu QRZ-Upload.
    """

    def fld(name: str, value: object) -> str:
        if value is None:
            return ""
        s = str(value)
        return f"<{name}:{len(s)}>{s}"

    start: datetime = qso.qso_start
    qso_date = start.strftime("%Y%m%d")
    qso_time = start.strftime("%H%M%S")

    # v0.22.0 — DX-Prefix-aware: station_callsign aus QSO-Row falls gesetzt
    # (z.B. "9A/DK9XR" wenn aus Kroatien gesendet), sonst Heimat-Call.
    station_call = qso.station_callsign or my_call
    parts = [
        fld("call", qso.call),
        fld("qso_date", qso_date),
        fld("time_on", qso_time),
        fld("band", qso.band),
        fld("freq", f"{qso.freq_hz / 1_000_000:.4f}"),  # MHz
        adif_mode(qso.mode, fld),
        fld("station_callsign", station_call),
        fld("operator", my_call),
    ]
    if qso.rst_sent is not None:
        parts.append(fld("rst_sent", qso.rst_sent))
    if qso.rst_rcvd is not None:
        parts.append(fld("rst_rcvd", qso.rst_rcvd))
    if qso.grid_rcvd:
        parts.append(fld("gridsquare", qso.grid_rcvd))
    if qso.my_grid:
        parts.append(fld("my_gridsquare", qso.my_grid))
    if qso.my_power_w is not None:
        parts.append(fld("tx_pwr", qso.my_power_w))
    if qso.notes:
        parts.append(fld("comment", qso.notes))
    parts.append("<eor>")
    return "".join(parts)


async def upload_qso(
    email: str,
    app_password: str,
    api_key: str,
    my_call: str,
    qso: Qso,
    *,
    log_callsign: str | None = None,
    timeout: float = 15.0,
) -> None:
    """POST one QSO to ClubLog realtime endpoint. Raises on any non-OK response.

    Erforderliche Credentials (alle 3):
      - email          → ClubLog-Account-Email
      - app_password   → Application Password aus Settings → App Passwords
      - api_key        → 40-char Hex-API-Key via clublog.org/requestapikey.php

    Response-Body-Erkennung (HTTP 200, beobachtete Varianten live 2026-05-28):
      - "OK"            → neu gespeichert (häufigste Antwort)
      - "QSO OK"        → ebenfalls Erfolg (Doku-Variante)
      - "Updated QSO"   → existierender QSO wurde aktualisiert (Erfolg)
      - "QSO Modified"  → ClubLog hat Korrekturen vorgenommen (Erfolg)
      - "Dupe"          → schon im Log (kein Fehler, idempotent). Das ist
        der Wortlaut, den ClubLog live schickt (beobachtet 2026-09-12);
        die Doku-Schreibweise "Duplicate" kam nie an. Bis dahin fehlte er
        hier, der Upload galt als Fehler und wurde stuendlich wiederholt —
        zwei QSOs kamen so auf 12 Versuche gegen eine Wand.
      - "Duplicate"     → Doku-Variante, weiter akzeptiert
      - "QSO Duplicate" → dito
      - Anderer Text    → Error (ClubLogError) — Drain-Loop entscheidet
        anhand des Wortlauts ob hard-reject (auth/login/bad adif) oder
        soft-defer (Netz/Throttle).
    """
    adif = _qso_to_adif(qso, my_call)
    body = urlencode({
        "email": email,
        "password": app_password,
        # Ziel-Log. Club Log fuehrt jedes Rufzeichen als eigenes Log und
        # wertet STATION_CALLSIGN nicht aus — nur dieser Parameter zaehlt.
        "callsign": log_callsign or my_call,
        "adif": adif,
        "api": api_key,
    })
    async with httpx.AsyncClient(timeout=timeout) as client:
        r = await client.post(
            CLUBLOG_URL,
            content=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
    if r.status_code != 200:
        raise ClubLogError(
            f"ClubLog HTTP {r.status_code}: {r.text[:200]}"
        )
    body_text = (r.text or "").strip()
    upper = body_text.upper()
    # Erfolgs-Marker — ClubLog antwortet in mehreren Varianten je nachdem
    # ob der QSO neu, updated oder duplicate ist. Alle sind aus unserer
    # Sicht Erfolg (Idempotenz inklusive).
    success_markers = (
        "OK",            # häufigste Antwort live
        "QSO OK",
        "UPDATED QSO",   # existierender Eintrag wurde geupdated
        "QSO MODIFIED",
        "DUPE",          # live 2026-09-12 woertlich beobachtet
        "QSO DUPE",
        "DUPLICATE",     # kein Praefix von "DUPE" — beide noetig
        "QSO DUPLICATE",
    )
    # Nur startswith, KEIN Substring-Match: "OK" steckt auch in "LOGBOOK",
    # "TOKEN", "BROKEN" und in jeder HTML-Wartungsseite mit "Logbook" im
    # Titel. Solche Seiten liefert ClubLog mit HTTP 200 aus. Mit
    # Substring-Match galt das als Erfolg, der Drain-Loop setzte
    # clublog_uploaded=True und das QSO war lautlos verloren.
    if any(upper.startswith(m) for m in success_markers):
        return
    # Leerer Body bleibt Erfolg: ClubLog antwortet bei angenommenem Upload
    # typischerweise mit HTTP 200 ohne Body (siehe test_upload_ok_empty_body).
    # Das als Fehler zu werten wuerde jeden erfolgreichen Upload in den
    # Retry-Pfad schicken — gegen einen Dienst, der IPs firewallt.
    if not body_text:
        return
    raise ClubLogError(f"ClubLog rejected: {body_text[:200]}")


def _qsos_to_adif(qsos: list[Qso], my_call: str) -> str:
    """Mehrere Qso-Rows zu einem ADIF-Stream (mit Header + EOR-trennern).

    ClubLog akzeptiert mit oder ohne Header — wir senden Minimal-Header
    fuer Erkennbarkeit beim Parser.
    """
    records = [_qso_to_adif(q, my_call) for q in qsos]
    header = (
        "FT8 Raspi Appliance - Bulk-Upload\n"
        "<adif_ver:5>3.1.4<programid:19>ft8-raspi-appliance<eoh>\n"
    )
    return header + "\n".join(records) + "\n"


async def bulk_upload(
    email: str,
    app_password: str,
    api_key: str,
    my_call: str,
    qsos: list[Qso],
    *,
    log_callsign: str | None = None,
    timeout: float = 90.0,
) -> None:
    """Bulk-Upload via clublog.org/putlogs.php — Michael's empfohlener Weg
    fuer mehr als ~5 QSOs in Folge.

    Aus Doku (clublog excessive-api-usage Article):
      > realtime.php must NOT be used to serially upload a large number
      > of QSOs as this results in hundreds of uploads in a matter of
      > seconds — it jams up Club Log for other users.
      > Use putlogs.php whenever more than about 150 QSOs are to be uploaded.

    Wir wenden das schon ab ~5 QSOs an: ein putlogs.php-Request belastet
    ClubLog weniger als 5 serielle realtime-Requests.

    multipart/form-data mit Feld `file` = ADIF-Bytes. Response 200 OK
    bei Erfolg, sonst HTTP-Fehler oder Klartext im Body.
    """
    if not qsos:
        return
    adif_text = _qsos_to_adif(qsos, my_call)
    files = {
        "file": ("upload.adi", adif_text.encode("utf-8"), "text/plain"),
    }
    data = {
        "email": email,
        "password": app_password,
        "callsign": log_callsign or my_call,  # Ziel-Log, siehe upload_qso
        "api": api_key,
    }
    async with httpx.AsyncClient(timeout=timeout) as client:
        r = await client.post(CLUBLOG_BULK_URL, data=data, files=files)
    if r.status_code != 200:
        raise ClubLogError(
            f"ClubLog bulk HTTP {r.status_code}: {r.text[:300]}"
        )
    # Club Log dokumentiert HTTP 200 und eine spaetere Verarbeitung.
    # Fehler- und Wartungsseiten koennen ebenfalls 200 liefern.
    meldung = " ".join(html.unescape(re.sub(r"<[^>]*>", " ", r.text)).split())
    text = meldung.lower()
    if text.startswith(("error", "failed", "dupe", "duplicate")) or any(
        marker in text for marker in (
            "under maintenance", "scheduled maintenance", "maintenance mode",
            "service unavailable", "bad gateway", "authentication failed",
            "invalid api key", "invalid password", "could not reach",
            "upload failed", "upload rejected", "internal server error",
        )
    ):
        raise ClubLogError(f"ClubLog bulk rejected: {meldung[:200]}")
    log.info("ClubLog bulk upload accepted: %d QSOs", len(qsos))


async def check_callsign_registered(
    callsign: str,
    api_key: str,
    *,
    timeout: float = 10.0,
) -> ClubLogRegistration:
    """Single-shot watch.php — ist ein Call bei ClubLog registriert?

    WICHTIG: genau EINE Anfrage, KEINE Retry-Schleife. ClubLog firewallt
    IPs bei wiederholten Fehl-Anfragen — daher nur auf bewusste
    User-Aktion (Pre-Flight-Klick / Operator-Wechsel) aufrufen.

    Liefert ``clublog_user`` (bool). Hinweis: das bedeutet 'der Call ist
    ClubLog bekannt', nicht zwingend 'unter DEINEM Account' — Letzteres
    laesst sich read-only nicht sicher pruefen ohne echten Upload-Versuch.
    Fuer eigene Calls (DO3XR/AM o.ae.) ist clublog_user=True praktisch
    gleichbedeutend mit 'angelegt'.
    """
    params = {"call": callsign.upper().strip(), "api": api_key}
    async with httpx.AsyncClient(timeout=timeout) as client:
        r = await client.get(CLUBLOG_WATCH_URL, params=params)
    # KEIN raise_for_status(): httpx schreibt die volle URL inklusive
    # "api=<key>" in die Exception-Message, und die wandert als Preflight-
    # detail in eine oeffentliche ntfy-Push. ClubLog antwortet bei falschem
    # Key mit 403 — der Key waere also genau im Fehlerfall geleakt.
    if r.status_code != 200:
        raise ClubLogError(f"ClubLog watch.php HTTP {r.status_code}")
    try:
        data = r.json()
    except ValueError:
        return ClubLogRegistration(
            ok=False, registered=False,
            reason="ClubLog watch.php lieferte kein JSON",
            raw={"body": r.text[:200]},
        )
    return ClubLogRegistration(
        ok=True,
        registered=bool(data.get("clublog_user")),
        raw=data if isinstance(data, dict) else {"data": data},
    )
