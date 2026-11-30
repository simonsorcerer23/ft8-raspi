"""Control endpoints — POST-only, mutate orchestrator state."""

from __future__ import annotations

import asyncio

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ... import i18n as _i18n
from ...runtime import Orchestrator
from ..deps import get_orchestrator, ui_lang

router = APIRouter()


def _lock_detail(s: object, lang: str) -> str | None:
    """Localized TX-lock reason for a control response (or None)."""
    if getattr(s, "state", None) != "TX_LOCKED":
        return None
    code = getattr(s, "last_lock_code", None)
    if code:
        return _i18n.translate(code, lang, **(getattr(s, "last_lock_params", None) or {}))
    return getattr(s, "last_lock_reason", None)


class ControlResponse(BaseModel):
    ok: bool
    state: str
    detail: str | None = None


@router.post("/cq", response_model=ControlResponse)
async def start_cq(
    orch: Orchestrator = Depends(get_orchestrator),
    lang: str = Depends(ui_lang),
) -> ControlResponse:
    await orch.handle_start_cq()
    s = orch.status()
    return ControlResponse(ok=True, state=s.state, detail=_lock_detail(s, lang))


@router.post("/stop", response_model=ControlResponse)
async def stop(orch: Orchestrator = Depends(get_orchestrator)) -> ControlResponse:
    await orch.handle_stop()
    return ControlResponse(ok=True, state=orch.status().state)


@router.post("/panic", response_model=ControlResponse)
async def panic(orch: Orchestrator = Depends(get_orchestrator)) -> ControlResponse:
    await orch.handle_panic()
    return ControlResponse(ok=True, state=orch.status().state, detail="panic")


class HuntFilterRequest(BaseModel):
    skip_worked: bool | None = None
    dxcc_only: bool | None = None


@router.post("/hunt-filter", response_model=ControlResponse)
async def hunt_filter(
    req: HuntFilterRequest,
    orch: Orchestrator = Depends(get_orchestrator),
) -> ControlResponse:
    """Toggle der Hunting-Filter direkt vom Funk-Dashboard.

    Nicht-gesetzte Felder bleiben unverändert. Schreibt sowohl in
    den In-Memory-Config als auch auf Disk (Restart-fest).
    """
    if req.skip_worked is not None:
        orch.config.operating.hunt_skip_worked = req.skip_worked
    if req.dxcc_only is not None:
        orch.config.operating.hunt_dxcc_only = req.dxcc_only
    await orch.persist_config()
    return ControlResponse(
        ok=True, state=orch.status().state,
        detail=f"skip_worked={orch.config.operating.hunt_skip_worked} "
               f"dxcc_only={orch.config.operating.hunt_dxcc_only}",
    )


class CqDirectedRequest(BaseModel):
    value: str  # 0-4 chars [A-Z0-9], leer = klassischer CQ


@router.post("/cq-directed", response_model=ControlResponse)
async def set_cq_directed(
    req: CqDirectedRequest,
    orch: Orchestrator = Depends(get_orchestrator),
) -> ControlResponse:
    """v0.20.0 — Directed-CQ vom Funk-Dashboard setzen.

    Schreibt sowohl in den In-Memory-Config (sofort wirksam beim
    naechsten CQ-Burst) als auch persistent auf Disk.

    Input wird auf [A-Z0-9]{0,4} normalisiert. Leer-String = klassischer
    CQ (kein Directed).
    """
    import re
    value = re.sub(r"[^A-Z0-9]", "", (req.value or "").upper())[:4]
    orch.config.operating.cq_directed = value
    # In-Memory state-machine-ctx sofort spiegeln damit naechster
    # CQ-Burst den neuen Wert nutzt.
    orch.state_machine.ctx.cq_directed = value
    await orch.persist_config()
    return ControlResponse(
        ok=True, state=orch.status().state,
        detail=f"cq_directed={value!r}",
    )


class SetFreqRequest(BaseModel):
    freq_hz: int


@router.post("/set-freq", response_model=ControlResponse)
async def set_freq(
    req: SetFreqRequest,
    orch: Orchestrator = Depends(get_orchestrator),
) -> ControlResponse:
    """Setze die Rig-Frequenz direkt via CAT.

    Wird hauptsächlich von der ntfy-Action "Auf <Band> zurück" genutzt
    nachdem ein Frequenz-Tamper erkannt wurde — Tap aufs Handy schickt
    POST mit dem Soll-Wert, Pi schreibt's via Hamlib zurück ans Rig.

    Nur konfigurierte FT8-/FT4-Dials (Audit 2026-09-06 A3): dieser
    Endpoint ist ueber den engen ntfy-Action-Token erreichbar, und der
    Token steht in den Action-URLs jedes QSO-Pushes auf einem oeffentlich
    lesbaren ntfy-Topic. Ein beliebiger Frequenzwert waere damit ein
    beliebiger Sendeort. Der Rollback-Button schickt exakt den Soll-Dial,
    das Frontend nutzt den Endpoint nicht — die Einschraenkung kostet
    keinen legitimen Aufrufer etwas.
    """
    allowed = orch.configured_dials_hz()
    if req.freq_hz not in allowed:
        raise HTTPException(
            status_code=400,
            detail=(
                f"freq_hz={req.freq_hz} ist kein konfigurierter FT8/FT4-Dial; "
                f"erlaubt: {sorted(allowed)}"
            ),
        )
    try:
        await orch.handle_set_freq(req.freq_hz)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"set_freq failed: {exc}")
    return ControlResponse(ok=True, state=orch.status().state,
                           detail=f"freq_hz={req.freq_hz}")


class SetModeRequest(BaseModel):
    mode: str = Field(pattern=r"^[A-Z][A-Z0-9]*$")
    bandwidth_hz: int = 2700


@router.post("/set-mode", response_model=ControlResponse)
async def set_mode(
    req: SetModeRequest,
    orch: Orchestrator = Depends(get_orchestrator),
) -> ControlResponse:
    """Setze den Rig-Modus direkt via CAT.

    Wird vor allem vom ntfy-Tamper-Push "Auf PKTUSB zurueck"-Button genutzt
    wenn jemand am Frontpanel den Modus aus dem Daten-Mode rausgedreht
    hat (Sebastian 2026-05-24).
    """
    try:
        await orch.handle_set_mode(req.mode, req.bandwidth_hz)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"set_mode failed: {exc}")
    return ControlResponse(ok=True, state=orch.status().state,
                           detail=f"mode={req.mode} bw={req.bandwidth_hz}Hz")


@router.post("/shutdown", response_model=ControlResponse)
async def shutdown(orch: Orchestrator = Depends(get_orchestrator)) -> ControlResponse:
    """Sauberes System-Shutdown: STOP_TX, PTT off, ntfy-Push, dann poweroff.

    Dad kann den Pi danach gefahrlos vom Strom trennen (~30 s Wartezeit
    nach Response damit systemd Filesystem-Buffer flushen kann).
    """
    await orch.handle_shutdown()
    return ControlResponse(ok=True, state=orch.status().state, detail="shutdown")


@router.post("/reboot", response_model=ControlResponse)
async def reboot(orch: Orchestrator = Depends(get_orchestrator)) -> ControlResponse:
    """Sauberer System-Reboot: STOP_TX, PTT off, ntfy-Push, dann reboot.

    Sebastian 2026-05-26 v0.8.2: gleiche Sicherheitskette wie shutdown,
    aber Pi kommt nach ~30 s automatisch wieder hoch.
    """
    await orch.handle_reboot()
    return ControlResponse(ok=True, state=orch.status().state, detail="reboot")


class UpdateHoldRequest(BaseModel):
    enabled: bool = True


@router.post("/update-hold", response_model=ControlResponse)
async def update_hold(
    req: UpdateHoldRequest, orch: Orchestrator = Depends(get_orchestrator)
) -> ControlResponse:
    """2026-09-07: Self-Update angekuendigt — laufendes QSO beenden, nichts Neues anfangen."""
    r = await orch.handle_update_hold(req.enabled)
    return ControlResponse(ok=True, state=orch.status().state, detail=f"update_safe={r.get('update_safe')}")


@router.post("/restore-rig", response_model=ControlResponse)
async def restore_rig(orch: Orchestrator = Depends(get_orchestrator)) -> ControlResponse:
    """2026-09-06: Rig auf FT8-Betrieb zuruecksetzen (PKTUSB, 2700 Hz, Dial)."""
    r = await orch.handle_restore_rig_settings("button")
    return ControlResponse(ok=bool(r.get("ok")), state=orch.status().state, detail=r.get("detail"))


@router.post("/reset-lock", response_model=ControlResponse)
async def reset_lock(orch: Orchestrator = Depends(get_orchestrator)) -> ControlResponse:
    await orch.handle_reset_lock()
    return ControlResponse(ok=True, state=orch.status().state)


class ReplyRequest(BaseModel):
    call_from: str
    call_to: str | None = None
    grid: str | None = None
    message: str
    snr_db: int | None = None
    dt_s: float | None = None
    freq_offset_hz: int | None = None
    band: str = "20m"


@router.post("/reply", response_model=ControlResponse)
async def reply(
    req: ReplyRequest, orch: Orchestrator = Depends(get_orchestrator)
) -> ControlResponse:
    from datetime import UTC, datetime

    from ...statemachine import DecodedMsg

    decoded = DecodedMsg(
        ts=datetime.now(UTC),
        call_from=req.call_from,
        call_to=req.call_to,
        grid=req.grid,
        message=req.message,
        snr_db=req.snr_db,
        dt_s=req.dt_s,
        freq_offset_hz=req.freq_offset_hz,
        band=req.band,
    )
    await orch.handle_reply_to(decoded)
    return ControlResponse(ok=True, state=orch.status().state)


@router.post("/tail-end", response_model=ControlResponse)
async def tail_end(
    req: ReplyRequest, orch: Orchestrator = Depends(get_orchestrator)
) -> ControlResponse:
    """v0.12.0 — User klickt 🎯 auf einen RR73/RRR/73-Decode.

    Wir rufen den call_from (= den Closer) direkt an wie nach einem CQ.
    Manueller Override des automatischen Tail-End-Hunters; setzt 24h-
    Cooldown nach Pick damit der Auto-Picker nicht doppelt feuert.
    """
    from datetime import UTC, datetime

    from ...statemachine import DecodedMsg

    decoded = DecodedMsg(
        ts=datetime.now(UTC),
        call_from=req.call_from,
        call_to=req.call_to,
        grid=req.grid,
        message=req.message,
        snr_db=req.snr_db,
        dt_s=req.dt_s,
        freq_offset_hz=req.freq_offset_hz,
        band=req.band,
    )
    await orch.handle_tail_end(decoded)
    return ControlResponse(ok=True, state=orch.status().state)


class AutoAnswerRequest(BaseModel):
    enabled: bool


@router.post("/auto-answer", response_model=ControlResponse)
async def auto_answer(
    req: AutoAnswerRequest, orch: Orchestrator = Depends(get_orchestrator)
) -> ControlResponse:
    """Toggle hunting mode (auto-reply to any decoded CQ while idle)."""
    await orch.handle_set_auto_answer(req.enabled)
    return ControlResponse(
        ok=True,
        state=orch.status().state,
        detail=f"auto_answer={'on' if req.enabled else 'off'}",
    )


@router.post("/skip", response_model=ControlResponse)
async def skip_qso(orch: Orchestrator = Depends(get_orchestrator)) -> ControlResponse:
    """Drop the current QSO without logging."""
    await orch.handle_skip_qso()
    return ControlResponse(ok=True, state=orch.status().state, detail="QSO skipped")


class BlacklistAddRequest(BaseModel):
    call: str
    reason: str | None = None


@router.post("/blacklist", response_model=ControlResponse)
async def blacklist_add(
    req: BlacklistAddRequest, orch: Orchestrator = Depends(get_orchestrator)
) -> ControlResponse:
    await orch.handle_blacklist_add(req.call, req.reason)
    return ControlResponse(ok=True, state=orch.status().state, detail=f"added {req.call.upper()}")


@router.delete("/blacklist/{call}", response_model=ControlResponse)
async def blacklist_remove(
    call: str, orch: Orchestrator = Depends(get_orchestrator)
) -> ControlResponse:
    await orch.handle_blacklist_remove(call)
    return ControlResponse(ok=True, state=orch.status().state, detail=f"removed {call.upper()}")


# ---------------------------------------------------------------------------
# v0.14.0 Watchlist add/remove
class WatchlistAddRequest(BaseModel):
    call: str
    note: str | None = None


@router.post("/watchlist", response_model=ControlResponse)
async def watchlist_add(
    req: WatchlistAddRequest, orch: Orchestrator = Depends(get_orchestrator)
) -> ControlResponse:
    await orch.handle_watchlist_add(req.call, req.note)
    return ControlResponse(
        ok=True, state=orch.status().state,
        detail=f"watching {req.call.upper()}",
    )


@router.delete("/watchlist/{call}", response_model=ControlResponse)
async def watchlist_remove(
    call: str, orch: Orchestrator = Depends(get_orchestrator)
) -> ControlResponse:
    await orch.handle_watchlist_remove(call)
    return ControlResponse(
        ok=True, state=orch.status().state,
        detail=f"unwatched {call.upper()}",
    )


# ---------------------------------------------------------------------------
# v0.19.0 DXpedition-Schedule
class DxpeditionAddRequest(BaseModel):
    call: str
    start_date: datetime
    end_date: datetime
    note: str | None = None


@router.post("/dxpedition-schedule", response_model=ControlResponse)
async def dxpedition_add(
    req: DxpeditionAddRequest, orch: Orchestrator = Depends(get_orchestrator)
) -> ControlResponse:
    await orch.handle_dxpedition_add(req.call, req.start_date, req.end_date, req.note)
    return ControlResponse(
        ok=True, state=orch.status().state,
        detail=f"scheduled {req.call.upper()}",
    )


@router.delete("/dxpedition-schedule/{call}", response_model=ControlResponse)
async def dxpedition_remove(
    call: str, orch: Orchestrator = Depends(get_orchestrator)
) -> ControlResponse:
    await orch.handle_dxpedition_remove(call)
    return ControlResponse(
        ok=True, state=orch.status().state,
        detail=f"removed dxpedition {call.upper()}",
    )


# ---------------------------------------------------------------------------
# v0.15.0 Reputation-Reset — User darf einen Call rehabilitieren.
@router.delete("/reputation/{call}", response_model=ControlResponse)
async def reputation_reset(
    call: str, orch: Orchestrator = Depends(get_orchestrator)
) -> ControlResponse:
    await orch.handle_reputation_reset(call)
    return ControlResponse(
        ok=True, state=orch.status().state,
        detail=f"reputation reset for {call.upper()}",
    )


class TxPowerRequest(BaseModel):
    watts: int


@router.post("/tx-power", response_model=ControlResponse)
async def tx_power(
    req: TxPowerRequest, orch: Orchestrator = Depends(get_orchestrator)
) -> ControlResponse:
    await orch.handle_tx_power(req.watts)
    return ControlResponse(ok=True, state=orch.status().state,
                           detail=f"tx_power_w={orch.status().tx_power_w}")


class AntennaRequest(BaseModel):
    name: str


@router.post("/antenna", response_model=ControlResponse)
async def set_antenna(
    req: AntennaRequest, orch: Orchestrator = Depends(get_orchestrator)
) -> ControlResponse:
    await orch.handle_set_antenna(req.name)
    return ControlResponse(ok=True, state=orch.status().state,
                           detail=f"active_antenna={req.name}")


class BandSwitchRequest(BaseModel):
    band: str  # e.g. "20m"


@router.post("/band", response_model=ControlResponse)
async def switch_band(
    req: BandSwitchRequest, orch: Orchestrator = Depends(get_orchestrator)
) -> ControlResponse:
    """Switch the rig to the dial of the selected digital mode."""
    band_cfg = next((b for b in orch.config.bands if b.name == req.band), None)
    if band_cfg is None:
        return ControlResponse(
            ok=False, state=orch.status().state,
            detail=f"band {req.band} not configured",
        )
    mode = orch.config.operating.mode
    freq_khz = band_cfg.freq_for_mode(mode)
    if freq_khz is None:
        return ControlResponse(
            ok=False, state=orch.status().state, detail=f"{mode}: {req.band}",
        )
    freq_hz = freq_khz * 1000
    try:
        await orch.handle_set_freq(freq_hz)
        # PKTUSB (= IC-7300 "USB-D") statt Plain-USB — sonst routet das
        # Rig die USB-CODEC-Audio nicht auf den Modulator → 0 W trotz PTT.
        # Sebastian 2026-05-23: auf 15 m gewechselt, plötzlich keine TX-Power
        # mehr; Ursache war dieser Band-Switch-Handler der Plain-USB schrieb.
        # Sebastian 2026-05-24: ueber handle_set_mode statt direkt auf
        # rig.set_mode, damit die Echo-Registrierung den Tamper-Detector
        # nicht versehentlich triggert.
        # 2026-11-12: Betriebsart und Filterbreite aus dem Rig-Profil wie beim
        # Restore. Fest "2700" stellte die Icoms aufs schmalere Filter, und weil
        # es als eigener Befehl galt, stellte die Filterpruefung nie zurueck.
        from ...runtime.orchestrator import _rig_profil_von
        _pf = _rig_profil_von(orch.config)
        await orch.handle_set_mode(_pf.digital_mode, _pf.mode_width_hz)
        # Auto-switch antenna if active one doesn't cover the new band
        ant = next(
            (a for a in orch.config.antennas if req.band in a.bands),
            None,
        )
        if ant is not None and ant.name != orch._active_antenna:
            await orch.handle_set_antenna(ant.name)
    except Exception as exc:
        return ControlResponse(
            ok=False, state=orch.status().state,
            detail=f"rig error: {exc}",
        )
    return ControlResponse(
        ok=True, state=orch.status().state,
        detail=f"band={req.band} freq={freq_hz}Hz",
    )


class DemoModeRequest(BaseModel):
    enabled: bool


@router.post("/demo-mode", response_model=ControlResponse)
async def set_demo_mode(
    req: DemoModeRequest,
    orch: Orchestrator = Depends(get_orchestrator),
) -> ControlResponse:
    """Demo-Modus an/aus + Service-Neustart.

    demo_mode bestimmt die Decode-Quelle (Simulator vs. ALSA) und wird beim
    Start gewaehlt — daher persistieren wir das Flag und starten den Dienst
    neu (systemctl restart ist NOPASSWD-erlaubt, siehe sudoers). Ein Live-
    Swap waere auf echter Hardware riskant (ALSA-Geraet doppelt geoeffnet).
    """
    import subprocess

    orch.config.demo_mode = req.enabled
    await orch.persist_config()

    try:
        r = await asyncio.to_thread(subprocess.run,
            ["sudo", "-n", "/bin/systemctl", "restart", "--no-block",
             "ft8-controller.service"],
            capture_output=True, text=True, timeout=10,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        # Flag ist persistiert — beim naechsten manuellen Neustart greift es.
        raise HTTPException(
            status_code=500,
            detail=f"gespeichert, aber Neustart fehlgeschlagen: {e}",
        ) from e
    if r.returncode != 0:
        raise HTTPException(
            status_code=500,
            detail=("demo_mode gespeichert, aber `systemctl restart` "
                    f"fehlgeschlagen (rc={r.returncode}): "
                    f"{r.stderr.strip() or r.stdout.strip()}"),
        )
    return ControlResponse(
        ok=True, state=orch.status().state,
        detail=f"demo_mode={req.enabled} — Dienst startet neu",
    )
