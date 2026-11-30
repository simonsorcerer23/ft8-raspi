"""Operator-Profile-Management (Sebastian 2026-05-23).

Endpoints:
* GET  /api/operators                — Liste aller Operator-Profile + aktiver
* GET  /api/operators/active         — aktueller Operator
* POST /api/operators/select         — aktiven Operator wechseln (Hot-Switch)
* POST /api/operators                — neues Operator-Profil anlegen
* PATCH /api/operators/{callsign}    — Profil aendern (QRZ-/ClubLog-Zugang
                                       nachtragen oder entfernen)
* DELETE /api/operators/{callsign}   — Profil loeschen (nur wenn nicht aktiv
                                       und kein QSO-Verlauf in der DB)

Operator-Profile sind in der YAML-Config gepflegt. Der Hot-Switch ruft
:meth:`Orchestrator.switch_operator` auf, der die State-Machine zurueck-
setzt und worked/blacklist fuer den neuen User aus der DB neu laedt.
"""

from __future__ import annotations

import logging
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select

from ...config import OperatorConfig
from ...db import session_scope
from ...db.models import Qso
from ...runtime import Orchestrator
from ..deps import get_orchestrator

log = logging.getLogger(__name__)

router = APIRouter()


class OperatorOut(BaseModel):
    callsign: str
    default_locator: str | None
    default_power_w: int
    license_class: str
    qrz_user: str | None
    has_qrz_credentials: bool
    # v0.21.0 — ClubLog. App-Password wird NICHT exposed (analog
    # qrz_password). has_clublog_credentials zeigt nur ob beide gesetzt
    # sind damit das UI einen Status anzeigen kann.
    clublog_email: str | None = None
    has_clublog_credentials: bool = False
    # 2026-09-14 — eQSL.cc. Wie oben: Benutzername ja, Passwort nie.
    eqsl_user: str | None = None
    has_eqsl_credentials: bool = False
    # Der bei eQSL vergebene Name eines von mehreren Konten desselben
    # Rufzeichens — eine Bezeichnung, kein Geheimnis. Ohne das Feld startete
    # das Formular immer leer, und "leer" galt als "unveraendert": ein einmal
    # gesetzter Nickname war weder zu sehen noch zu loeschen (Audit
    # 14.11.2026, F9).
    eqsl_qth_nickname: str | None = None
    # 2026-09-14 — LoTW: nur der Name der Station Location, das
    # Zertifikat liegt ohnehin bei TQSL und nie hier.
    lotw_station_location: str | None = None
    has_lotw_setup: bool = False
    is_active: bool
    # v0.29.0 — zusaetzliche Sende-Calls (Prefix/Suffix) mit eigenem
    # QRZ-Logbook-Key. Nur die Calls, nicht die Keys.
    station_logbooks: list[str] = Field(default_factory=list)
    # v0.161.0 — Station Location je Sende-Call. Anders als bei den
    # QRZ-Keys ist hier nichts geheim: es sind Namen, die der Betreiber
    # selbst in TQSL vergeben hat.
    lotw_station_locations: dict[str, str] = Field(default_factory=dict)
    # v0.168.0 — abweichende Sende-Calls bei Club Log (nur die Calls) und
    # bei eQSL (nur die Calls, nie Benutzer oder Passwort).
    clublog_rufzeichen: list[str] = Field(default_factory=list)
    eqsl_konten: list[str] = Field(default_factory=list)


class OperatorsResponse(BaseModel):
    operators: list[OperatorOut]
    active_callsign: str
    auto_login_seconds: int


class SelectRequest(BaseModel):
    callsign: str


class SelectResponse(BaseModel):
    ok: bool
    active_callsign: str
    message: str | None = None


def _to_out(op: OperatorConfig, active: str) -> OperatorOut:
    return OperatorOut(
        callsign=op.callsign,
        default_locator=op.default_locator,
        default_power_w=op.default_power_w,
        license_class=op.license_class,
        qrz_user=op.qrz_user,
        has_qrz_credentials=bool(op.qrz_user and op.qrz_logbook_api_key),
        clublog_email=op.clublog_email,
        has_clublog_credentials=bool(
            op.clublog_email and op.clublog_app_password and op.clublog_api_key
        ),
        eqsl_user=op.eqsl_user,
        has_eqsl_credentials=bool(op.eqsl_user and op.eqsl_password),
        eqsl_qth_nickname=op.eqsl_qth_nickname,
        lotw_station_location=op.lotw_station_location,
        has_lotw_setup=bool(op.lotw_station_location or op.lotw_station_locations),
        is_active=(op.callsign == active),
        station_logbooks=sorted(op.qrz_logbooks.keys()),
        lotw_station_locations=dict(sorted(op.lotw_station_locations.items())),
        clublog_rufzeichen=list(op.clublog_rufzeichen),
        eqsl_konten=sorted(op.eqsl_konten.keys()),
    )


@router.get("/operators", response_model=OperatorsResponse)
async def list_operators(
    orch: Orchestrator = Depends(get_orchestrator),
) -> OperatorsResponse:
    cfg = orch.config
    active = cfg.active_callsign or (cfg.operators[0].callsign if cfg.operators else "")
    return OperatorsResponse(
        operators=[_to_out(op, active) for op in cfg.operators],
        active_callsign=active,
        auto_login_seconds=cfg.operator_auto_login_seconds,
    )


class PreflightSection(BaseModel):
    # "info" = neutraler Hinweis (kein Alarm), z.B. ClubLog meldet noch
    # keine Aktivitaet fuer einen frisch angelegten Call.
    status: Literal["ok", "not_set_up", "warn", "error", "info"]
    detail: str | None = None


class PreflightResponse(BaseModel):
    callsign: str          # geprueft: der On-Air-Call
    owner_callsign: str    # welches Profil ihn besitzt
    qrz: PreflightSection
    clublog: PreflightSection


@router.get("/operators/preflight", response_model=PreflightResponse)
async def preflight(
    callsign: str | None = None,
    orch: Orchestrator = Depends(get_orchestrator),
) -> PreflightResponse:
    """Pre-Flight-Setup-Check: ist ein On-Air-Call upload-bereit?

    Prueft QRZ (Key vorhanden + live) und ClubLog (Call registriert) fuer
    den angegebenen Call — default: der effektive TX-Call des aktiven
    Operators (inkl. DX-Prefix). Query-Param statt Pfad, weil DX-Calls
    einen Slash enthalten (9A/DO3XR). Macht je hoechstens EINE Netz-
    Anfrage pro Dienst (ClubLog-Firewall-safe).
    """
    call = (callsign or orch.effective_tx_call()).upper().strip()
    if not call:
        raise HTTPException(status_code=400, detail="kein Callsign")
    res = await orch.check_call_setup(call)
    return PreflightResponse(
        callsign=res["callsign"],
        owner_callsign=res["owner"],
        qrz=PreflightSection(**res["qrz"]),
        clublog=PreflightSection(**res["clublog"]),
    )


@router.get("/operators/active", response_model=OperatorOut)
async def get_active_operator(
    orch: Orchestrator = Depends(get_orchestrator),
) -> OperatorOut:
    op = orch.config.operator
    return _to_out(op, op.callsign)


@router.post("/operators/select", response_model=SelectResponse)
async def select_operator(
    payload: SelectRequest,
    orch: Orchestrator = Depends(get_orchestrator),
) -> SelectResponse:
    """Aktiven Operator wechseln. Loest Hot-Swap im Orchestrator aus:
    State-Machine wird zurueckgesetzt, worked-Set + Blacklist werden
    fuer den neuen User aus der DB neu hydratiert, QRZ-Client mit den
    neuen Credentials neu initialisiert.

    Wenn gerade ein QSO laeuft → bail vor Switch (Partner kriegt Timeout).
    """
    target = payload.callsign.upper().strip()
    cfg = orch.config
    valid = {op.callsign for op in cfg.operators}
    if target not in valid:
        raise HTTPException(
            status_code=404,
            detail=f"unknown callsign {target!r}; have {sorted(valid)}",
        )
    if target == cfg.active_callsign:
        return SelectResponse(ok=True, active_callsign=target, message="bereits aktiv")
    try:
        await orch.switch_operator(target)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return SelectResponse(ok=True, active_callsign=target, message="switched")


# ---------------------------------------------------------------------------
class CreateOperatorRequest(BaseModel):
    """Neues Operator-Profil anlegen.

    Validierung passiert ueber OperatorConfig — Callsign-Pattern und
    Locator-Pattern werden dort gegen Regexes geprueft. Die QRZ-Felder
    sind optional, brauchst sie aber wenn du Auto-Upload nutzen willst.
    """
    callsign: str
    default_locator: str | None = None
    default_power_w: int = Field(default=10, ge=1, le=750)
    license_class: Literal["A", "E", "N"] = "A"
    qrz_user: str | None = None
    qrz_password: str | None = None
    qrz_logbook_api_key: str | None = None
    clublog_email: str | None = None
    clublog_app_password: str | None = None
    clublog_api_key: str | None = None
    eqsl_user: str | None = None
    eqsl_password: str | None = None
    eqsl_qth_nickname: str | None = None
    lotw_station_location: str | None = None
    lotw_cert_password: str | None = None


class CreateOperatorResponse(BaseModel):
    ok: bool
    operator: OperatorOut


@router.post("/operators", response_model=CreateOperatorResponse, status_code=201)
async def create_operator(
    payload: CreateOperatorRequest,
    orch: Orchestrator = Depends(get_orchestrator),
) -> CreateOperatorResponse:
    """Neues Operator-Profil anlegen.

    Validiert das Profil ueber OperatorConfig (Callsign-Regex, Locator-
    Regex), checked dass kein Operator mit dem Callsign schon existiert,
    haengt es an cfg.operators an und persistiert die Config auf Disk.
    Der neue Operator wird *nicht* automatisch aktiv — dafuer ist
    /operators/select da. Trennung damit man Profile vorbereiten kann
    ohne den laufenden Betrieb zu stoeren.
    """
    async with orch._config_rmw_lock:
        try:
            new_op = OperatorConfig(
                callsign=payload.callsign,
                default_locator=payload.default_locator,
                default_power_w=payload.default_power_w,
                license_class=payload.license_class,
                qrz_user=payload.qrz_user,
                qrz_password=payload.qrz_password,
                qrz_logbook_api_key=payload.qrz_logbook_api_key,
                clublog_email=payload.clublog_email,
                clublog_app_password=payload.clublog_app_password,
                clublog_api_key=payload.clublog_api_key,
                eqsl_user=payload.eqsl_user,
                eqsl_password=payload.eqsl_password,
                eqsl_qth_nickname=payload.eqsl_qth_nickname,
                lotw_station_location=payload.lotw_station_location,
                lotw_cert_password=payload.lotw_cert_password,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"invalid operator: {exc}")
        existing = {op.callsign for op in orch.config.operators}
        if new_op.callsign in existing:
            raise HTTPException(
                status_code=409,
                detail=f"operator {new_op.callsign} existiert bereits",
            )
        orch.config.operators.append(new_op)
        await orch._persist_config_locked()
        orch._starte_logbuch_uploads_falls_noetig()
        return CreateOperatorResponse(
            ok=True,
            operator=_to_out(new_op, orch.config.active_callsign or ""),
        )


class DeleteOperatorResponse(BaseModel):
    ok: bool
    deleted: str
    # Audit 2026-09-06 M2: QSO-Zeilen, die unter diesem user_callsign in
    # der DB bleiben (nur bei force=true > 0). Sie gehen nicht verloren,
    # werden aber von den Upload-Drains uebersprungen, bis ein Profil mit
    # demselben Callsign wieder existiert.
    orphaned_qsos: int = 0


@router.delete("/operators/{callsign}", response_model=DeleteOperatorResponse)
async def delete_operator(
    callsign: str,
    force: bool = False,
    orch: Orchestrator = Depends(get_orchestrator),
) -> DeleteOperatorResponse:
    """Operator-Profil loeschen.

    Sicherheits-Gates:
    1. Aktiver Operator kann nicht geloescht werden — erst weg-switchen
    2. Operator mit QSO-Historie kann nicht geloescht werden ohne
       ``?force=true`` — sonst waeren die alten QSO-Rows in der DB
       waisenkinder (user_callsign zeigt auf einen Operator den's
       nicht mehr gibt). Mit force=true behalten wir die DB-Rows aber
       entfernen das Profil — bei Bedarf kann der Operator spaeter
       mit dem gleichen Callsign neu angelegt werden und sieht seine
       alten QSOs wieder.
    3. Der letzte Operator kann nicht geloescht werden — der Pi
       braucht mindestens einen.
    """
    async with orch._config_rmw_lock:
        target = callsign.upper().strip()
        cfg = orch.config
        if target == (cfg.active_callsign or ""):
            raise HTTPException(
                status_code=400,
                detail="Aktiver Operator kann nicht geloescht werden — vorher wechseln.",
            )
        matching = [op for op in cfg.operators if op.callsign == target]
        if not matching:
            raise HTTPException(status_code=404, detail=f"unknown callsign {target!r}")
        if len(cfg.operators) <= 1:
            raise HTTPException(
                status_code=400,
                detail="Letzter Operator kann nicht geloescht werden.",
            )
        async with session_scope() as s:
            qso_count = (await s.execute(
                select(func.count()).select_from(Qso)
                .where(Qso.user_callsign == target)
            )).scalar_one()
        if qso_count > 0 and not force:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"{target} hat {qso_count} QSOs in der DB. "
                    "Loeschen verwaist die Zeilen (sie bleiben erhalten, werden aber "
                    "nicht mehr hochgeladen) — sende force=true wenn das ok ist."
                ),
            )
        if qso_count > 0:
            log.warning(
                "Operator %s geloescht (force): %d QSO-Zeilen bleiben ohne Profil in der "
                "DB — Upload-Drains ueberspringen sie, bis das Profil wieder existiert",
                target, qso_count,
            )
        cfg.operators = [op for op in cfg.operators if op.callsign != target]
        await orch._persist_config_locked()
        return DeleteOperatorResponse(ok=True, deleted=target, orphaned_qsos=qso_count)


class UpdateOperatorRequest(BaseModel):
    """Aenderungen an einem bestehenden Operator-Profil.

    PATCH-Semantik: nur mitgesendete Felder werden angefasst, alles
    andere bleibt unberuehrt. Ein leerer String loescht das Feld — so
    laesst sich ein Zugang gezielt entfernen, ohne das ganze Profil
    loeschen und neu anlegen zu muessen.

    ``callsign`` fehlt hier bewusst: daran haengt die QSO-Zuordnung in
    der DB (``Qso.user_callsign``), ein Rename wuerde die Historie vom
    Profil abkoppeln.
    """
    model_config = ConfigDict(extra="forbid")

    default_locator: str | None = None
    default_power_w: int | None = Field(default=None, ge=1, le=750)
    license_class: Literal["A", "E", "N"] | None = None
    qrz_user: str | None = None
    qrz_password: str | None = None
    qrz_logbook_api_key: str | None = None
    clublog_email: str | None = None
    clublog_app_password: str | None = None
    clublog_api_key: str | None = None
    eqsl_user: str | None = None
    eqsl_password: str | None = None
    eqsl_qth_nickname: str | None = None
    lotw_station_location: str | None = None
    lotw_cert_password: str | None = None


# Felder, die auf None zurueckgesetzt werden duerfen. default_power_w und
# license_class haben in OperatorConfig keinen None-Zustand — ein
# explizites null darf sie deshalb nur nicht anfassen, nicht loeschen.
_NULLABLE_OPERATOR_FIELDS = frozenset({
    "default_locator", "qrz_user", "qrz_password", "qrz_logbook_api_key",
    "clublog_email", "clublog_app_password", "clublog_api_key",
    "eqsl_user", "eqsl_password", "eqsl_qth_nickname",
    "lotw_station_location", "lotw_cert_password",
})


@router.patch("/operators/{callsign}", response_model=OperatorOut)
async def update_operator(
    callsign: str,
    payload: UpdateOperatorRequest,
    orch: Orchestrator = Depends(get_orchestrator),
) -> OperatorOut:
    """Bestehendes Operator-Profil aendern (v0.67.0).

    Vorher konnten QRZ-/ClubLog-Zugangsdaten nur beim *Anlegen* gesetzt
    werden — wer sie nachtragen oder entfernen wollte, musste das Profil
    loeschen, was an der QSO-Historie scheitert. Betrifft den aktiven
    Operator, werden die globalen Integrations sofort neu aufgebaut,
    damit der Upload nicht bis zum Neustart aufs alte Konto laeuft.
    """
    async with orch._config_rmw_lock:
        op = _resolve_person(orch, callsign)
        changes = payload.model_dump(exclude_unset=True)
        if not changes:
            raise HTTPException(status_code=400, detail="keine Felder zum Aendern")

        patched = op.model_copy(deep=True)
        for name, value in changes.items():
            if isinstance(value, str):
                value = value.strip() or None
            if value is None and name not in _NULLABLE_OPERATOR_FIELDS:
                continue  # explizites null auf einem Pflichtfeld = "nicht anfassen"
            setattr(patched, name, value)
        try:
            # Ueber das Modell revalidieren, damit z.B. das Locator-Regex
            # greift — setattr allein validiert bei Pydantic v2 nicht.
            validated = OperatorConfig.model_validate(patched.model_dump())
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"invalid operator: {exc}")

        idx = orch.config.operators.index(op)
        orch.config.operators[idx] = validated
        await orch._persist_config_locked()
        orch._starte_logbuch_uploads_falls_noetig()
        if validated.callsign == (orch.config.active_callsign or ""):
            orch.reload_active_operator_integrations()
        return _to_out(validated, orch.config.active_callsign or "")


# ---------------------------------------------------------------------------
# v0.29.0 — Sende-Call-Logbuecher (Prefix/Suffix) eines Operators verwalten.
# QRZ braucht pro On-Air-Call (DO3XR/AM, 9A/DO3XR) ein eigenes Logbuch mit
# eigenem Key — die werden hier in OperatorConfig.qrz_logbooks gepflegt.
class StationLogbookRequest(BaseModel):
    on_air_call: str           # z.B. "DO3XR/AM" oder "9A/DO3XR"
    qrz_logbook_api_key: str


class LotwLocationRequest(BaseModel):
    on_air_call: str
    station_location: str


class ClublogRufzeichenRequest(BaseModel):
    on_air_call: str


class EqslKontoRequest(BaseModel):
    on_air_call: str
    eqsl_user: str
    eqsl_password: str


def _abweichender_call(op: OperatorConfig, roh: str) -> str:
    """Nur Varianten: der Heimat-Call hat seine eigenen Felder."""
    call = (roh or "").upper().strip()
    if not call:
        raise HTTPException(status_code=400, detail="on_air_call noetig")
    if op.ist_heimatruf(call):
        raise HTTPException(
            status_code=400,
            detail=f"{call} ist der Heimat-Call — dafuer gelten die normalen Zugangsdaten")
    return call


def _resolve_person(orch: Orchestrator, callsign: str) -> OperatorConfig:
    target = callsign.upper().strip()
    for op in orch.config.operators:
        if op.callsign == target:
            return op
    raise HTTPException(status_code=404, detail=f"unknown operator {target!r}")


@router.put("/operators/{callsign}/logbook", response_model=OperatorOut)
async def upsert_station_logbook(
    callsign: str,
    payload: StationLogbookRequest,
    orch: Orchestrator = Depends(get_orchestrator),
) -> OperatorOut:
    """QRZ-Logbook-Key fuer einen Sende-Call setzen/aktualisieren."""
    async with orch._config_rmw_lock:
        op = _resolve_person(orch, callsign)
        call = payload.on_air_call.upper().strip()
        key = payload.qrz_logbook_api_key.strip()
        if not call or not key:
            raise HTTPException(status_code=400, detail="on_air_call und Key noetig")
        op.qrz_logbooks = {**op.qrz_logbooks, call: key}
        orch.vergiss_ohne_einrichtung("QRZ", op.callsign, call)
        await orch._persist_config_locked()
        orch._starte_logbuch_uploads_falls_noetig()
        return _to_out(op, orch.config.active_callsign or "")


@router.put("/operators/{callsign}/lotw-location", response_model=OperatorOut)
async def upsert_lotw_location(
    callsign: str,
    payload: LotwLocationRequest,
    orch: Orchestrator = Depends(get_orchestrator),
) -> OperatorOut:
    """LoTW Station Location fuer einen Sende-Call setzen.

    Der Name muss in TQSL auf dem Pi existieren (`tqsl -s`); geprueft
    wird das hier nicht, TQSL meldet einen unbekannten Namen beim
    naechsten Upload als harten Fehler.
    """
    async with orch._config_rmw_lock:
        op = _resolve_person(orch, callsign)
        call = payload.on_air_call.upper().strip()
        ort = payload.station_location.strip()
        if not call or not ort:
            raise HTTPException(status_code=400,
                                detail="on_air_call und station_location noetig")
        if call == op.callsign:
            # Der Heimat-Call hat sein eigenes Feld; zwei Quellen fuer
            # dieselbe Angabe waeren eine Fehlerquelle.
            op.lotw_station_location = ort
        else:
            op.lotw_station_locations = {**op.lotw_station_locations, call: ort}
        orch.vergiss_ohne_einrichtung("LoTW", op.callsign, call)
        await orch._persist_config_locked()
        orch.starte_lotw_loop_falls_noetig("LoTW-Station-Location gesetzt")
        return _to_out(op, orch.config.active_callsign or "")


@router.delete("/operators/{callsign}/lotw-location", response_model=OperatorOut)
async def delete_lotw_location(
    callsign: str,
    on_air_call: str,
    orch: Orchestrator = Depends(get_orchestrator),
) -> OperatorOut:
    """Eine Station-Location-Zuordnung entfernen."""
    async with orch._config_rmw_lock:
        op = _resolve_person(orch, callsign)
        call = on_air_call.upper().strip()
        op.lotw_station_locations = {
            k: v for k, v in op.lotw_station_locations.items() if k != call
        }
        await orch._persist_config_locked()
        return _to_out(op, orch.config.active_callsign or "")


@router.delete("/operators/{callsign}/logbook", response_model=OperatorOut)
async def delete_station_logbook(
    callsign: str,
    on_air_call: str,
    orch: Orchestrator = Depends(get_orchestrator),
) -> OperatorOut:
    """Einen Sende-Call-Logbook-Eintrag entfernen."""
    async with orch._config_rmw_lock:
        op = _resolve_person(orch, callsign)
        call = on_air_call.upper().strip()
        op.qrz_logbooks = {k: v for k, v in op.qrz_logbooks.items() if k != call}
        await orch._persist_config_locked()
        return _to_out(op, orch.config.active_callsign or "")


# ---------------------------------------------------------------------------
# v0.168.0 — Club Log und eQSL je Sende-Call. Alle vier Logbuch-Dienste
# fuehren jede Rufzeichen-Variante getrennt; ohne Eintrag bleiben QSOs der
# Variante liegen, statt im Heimat-Log zu landen.
@router.put("/operators/{callsign}/clublog-rufzeichen", response_model=OperatorOut)
async def add_clublog_rufzeichen(
    callsign: str,
    payload: ClublogRufzeichenRequest,
    orch: Orchestrator = Depends(get_orchestrator),
) -> OperatorOut:
    """Einen Sende-Call eintragen, der in Club Log unter Settings → Callsigns angelegt ist."""
    async with orch._config_rmw_lock:
        op = _resolve_person(orch, callsign)
        call = _abweichender_call(op, payload.on_air_call)
        op.clublog_rufzeichen = sorted({*op.clublog_rufzeichen, call})
        orch.vergiss_ohne_einrichtung("ClubLog", op.callsign, call)
        await orch._persist_config_locked()
        return _to_out(op, orch.config.active_callsign or "")


@router.delete("/operators/{callsign}/clublog-rufzeichen", response_model=OperatorOut)
async def delete_clublog_rufzeichen(
    callsign: str,
    on_air_call: str,
    orch: Orchestrator = Depends(get_orchestrator),
) -> OperatorOut:
    async with orch._config_rmw_lock:
        op = _resolve_person(orch, callsign)
        call = on_air_call.upper().strip()
        op.clublog_rufzeichen = [c for c in op.clublog_rufzeichen if c != call]
        await orch._persist_config_locked()
        return _to_out(op, orch.config.active_callsign or "")


@router.put("/operators/{callsign}/eqsl-konto", response_model=OperatorOut)
async def upsert_eqsl_konto(
    callsign: str,
    payload: EqslKontoRequest,
    orch: Orchestrator = Depends(get_orchestrator),
) -> OperatorOut:
    """Zugangsdaten eines angehaengten eQSL-Kontos fuer einen Sende-Call."""
    async with orch._config_rmw_lock:
        from ...config.models import EqslKonto

        op = _resolve_person(orch, callsign)
        call = _abweichender_call(op, payload.on_air_call)
        user, passwort = payload.eqsl_user.strip(), payload.eqsl_password
        if not user or not passwort:
            raise HTTPException(status_code=400, detail="eQSL-Benutzer und Passwort noetig")
        op.eqsl_konten = {**op.eqsl_konten, call: EqslKonto(user=user, password=passwort)}
        orch.vergiss_ohne_einrichtung("eQSL", op.callsign, call)
        await orch._persist_config_locked()
        orch.starte_eqsl_loop_falls_noetig("eQSL-Konto fuer Sende-Call gesetzt")
        return _to_out(op, orch.config.active_callsign or "")


@router.delete("/operators/{callsign}/eqsl-konto", response_model=OperatorOut)
async def delete_eqsl_konto(
    callsign: str,
    on_air_call: str,
    orch: Orchestrator = Depends(get_orchestrator),
) -> OperatorOut:
    async with orch._config_rmw_lock:
        op = _resolve_person(orch, callsign)
        call = on_air_call.upper().strip()
        op.eqsl_konten = {k: v for k, v in op.eqsl_konten.items() if k != call}
        await orch._persist_config_locked()
        return _to_out(op, orch.config.active_callsign or "")
