"""Read-only status endpoint backed by the orchestrator."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select

from ... import i18n as _i18n
from ...db import session_scope
from ...db.models import Decode
from ...runtime import Orchestrator
from ...util.timefmt import iso_utc
from ..deps import get_orchestrator, ui_lang

router = APIRouter()


class RigSnapshotOut(BaseModel):
    freq_hz: int | None = None
    mode: str | None = None
    bandwidth_hz: int | None = None
    ptt: bool | None = None
    swr: float | None = None
    rfpower_norm: float | None = None
    rfpower_meter: float | None = None
    s_meter_db: int | None = None
    alc: float | None = None
    af_gain: float | None = None
    rf_gain: float | None = None
    nr_level: float | None = None
    preamp_on: bool | None = None
    att_on: bool | None = None
    nb_on: bool | None = None
    nr_on: bool | None = None
    anf_on: bool | None = None
    att_db: int | None = None
    mn_on: bool | None = None
    rit_on: bool | None = None
    xit_on: bool | None = None
    tuner_on: bool | None = None
    comp_on: bool | None = None
    vox_on: bool | None = None
    pbt_in: float | None = None
    pbt_out: float | None = None
    usb_af: float | None = None
    sql: float | None = None
    agc_zeit_s: float | None = None
    vd_v: float | None = None
    id_a: float | None = None
    agc_mode: str | None = None
    vfo: str | None = None
    split_on: bool | None = None
    battery_v: float | None = None
    internal_temp_c: float | None = None


class GpsSnapshotOut(BaseModel):
    mode: int
    lat: float | None
    lon: float | None
    alt: float | None
    time_iso: str | None
    sats_seen: int
    sats_used: int


class StatusResponse(BaseModel):
    callsign: str | None
    tx_callsign: str | None = None  # v0.29.2 effektiver On-Air-Call (Prefix+Suffix)
    state: str
    last_lock_reason: str | None = None
    last_lock_code: str | None = None
    cq_count: int = 0
    current_qso_call: str | None = None
    # Flag-Emoji des current_qso_call (Sebastian v0.3.0). Leer wenn kein
    # QSO aktiv oder Call nicht in DXCC-Tabelle mapbar.
    current_qso_flag: str = ""
    last_slot_index: int = -1
    last_decodes: int = 0
    auto_answer: bool = False
    auto_cq: bool = False
    tx_power_w: int = 10
    active_antenna: str | None = None
    worked_count: int = 0
    blacklist_count: int = 0
    rig: RigSnapshotOut
    gps: GpsSnapshotOut
    # License-Framework: surface fürs Frontend damit der Slider den
    # richtigen Max-Wert pro Band setzen kann.
    license_class: str = "A"
    active_band: str | None = None
    effective_max_power_w: int | None = None
    # RX-Audio-Pegel in dBFS (-∞..0), aus ALSA-Capture-RMS berechnet.
    # Workaround für broken Hamlib-STRENGTH bei IC-7300/PKTUSB.
    rx_audio_dbfs: float | None = None
    # ALC-Closed-Loop-Telemetrie. audio_gain ist der live trimmend
    # geführte Pegel-Faktor (0.05..1.0); last_alc_pct ist die letzte
    # ALC-Lesung in % die der Loop sah. Frontend rendert beides im
    # RigPanel als kleine Status-Zelle.
    audio_gain: float | None = None
    last_alc_pct: int | None = None
    # Digital-Mode (FT8/FT4) — wird im RigPanel als Tag angezeigt damit
    # der Operator sieht in welchem Slot-Tempo der Pi laeuft.
    # Sebastian-Bug v0.4.1: das UI-Tag las statusStore.value.mode aber
    # das Feld war nie im API-Output -> fiel immer auf 'FT8' default.
    mode: str = "FT8"
    # CQ-Direction-Tag (Audit F7 v0.3.4) — leer = klassischer CQ, sonst
    # "DX"/"EU"/"POTA"/... fuer Anzeige im RigPanel.
    cq_directed: str = ""
    # v0.6.3: Decoder-Mode sichtbar. decoder_mode = was im Config
    # gewuenscht; actual_decoder_mode = was die Pipeline jetzt wirklich
    # benutzt (kann durch CPU-adaptive Fallback abweichen).
    decoder_mode: str = "standard"
    actual_decoder_mode: str = "standard"
    decoder_late_slot_count: int = 0
    # v0.8.0 Build C: Per-Pass-Decoder-Statistics (extreme mode only)
    decoder_pass_stats: dict | None = None
    # Wie viele Kandidaten jede Picker-Filterstufe seit Dienststart entfernt
    # hat — zum Aufspueren von Gates, die zu viel oder gar nichts tun.
    filter_drops: dict | None = None
    context_health: dict | None = None
    zentrale: dict | None = None
    slot_phasen_s: dict | None = None
    vorab_stats: dict | None = None
    # Rotor-Nachfuehrung (seit 2026-11-15); None, wenn aus
    rotor: dict | None = None
    # Audit 2026-09-06 B1: Sekunden nach der Slot-Grenze, zu denen der
    # letzte Burst begann, + Mittel der letzten 10.
    tx_start_offset_s: float | None = None
    tx_start_offset_avg_s: float | None = None
    update_safe: bool = False
    update_drain: bool = False
    cq_fallback_starts: int = 0
    cq_fallback_qsos: int = 0
    # Zweistufiger Decoder: {last, total, duration_s, skipped} von Stufe 2.
    decoder_late_pass: dict | None = None


@router.get("/status", response_model=StatusResponse)
async def get_status(
    orch: Orchestrator = Depends(get_orchestrator),
    lang: str = Depends(ui_lang),
) -> StatusResponse:
    from ...integrations.flags import flag_for_call as _flag_for_call
    s = orch.status()
    # getattr-Guard: FakeOrchestrator in den tests hat kein integrations-Feld
    cty = getattr(getattr(orch, "integrations", None), "cty", None)
    current_qso_flag = _flag_for_call(s.current_qso_call, cty)
    # Re-localize the lock reason into the browser's language (?lang=). The
    # snapshot carries a stable code + params; last_lock_reason is the
    # config-default-lang fallback for clients that don't pass a code.
    lock_code = getattr(s, "last_lock_code", None)
    lock_reason = (
        _i18n.translate(lock_code, lang, **(getattr(s, "last_lock_params", None) or {}))
        if lock_code else s.last_lock_reason
    )
    return StatusResponse(
        callsign=s.callsign,
        tx_callsign=getattr(s, "tx_callsign", None) or s.callsign,
        state=s.state,
        last_lock_reason=lock_reason,
        last_lock_code=lock_code,
        cq_count=s.cq_count,
        current_qso_call=s.current_qso_call,
        current_qso_flag=current_qso_flag,
        last_slot_index=s.last_slot_index,
        last_decodes=s.last_decodes,
        auto_answer=s.auto_answer,
        auto_cq=s.auto_cq,
        tx_power_w=s.tx_power_w,
        active_antenna=s.active_antenna,
        worked_count=s.worked_count,
        blacklist_count=s.blacklist_count,
        rig=RigSnapshotOut(
            freq_hz=s.rig.freq_hz, mode=s.rig.mode,
            bandwidth_hz=s.rig.bandwidth_hz, ptt=s.rig.ptt,
            swr=s.rig.swr, rfpower_norm=s.rig.rfpower_norm,
            rfpower_meter=s.rig.rfpower_meter,
            s_meter_db=s.rig.s_meter_db, alc=s.rig.alc,
            af_gain=s.rig.af_gain, rf_gain=s.rig.rf_gain,
            nr_level=s.rig.nr_level,
            preamp_on=s.rig.preamp_on, att_on=s.rig.att_on,
            nb_on=s.rig.nb_on, agc_mode=s.rig.agc_mode,
            nr_on=getattr(s.rig, "nr_on", None), anf_on=getattr(s.rig, "anf_on", None),
            att_db=getattr(s.rig, "att_db", None),
            **{k: getattr(s.rig, k, None) for k in (
                "mn_on", "rit_on", "xit_on", "tuner_on", "comp_on", "vox_on",
                "pbt_in", "pbt_out", "usb_af", "sql", "agc_zeit_s", "vd_v", "id_a")},
            vfo=s.rig.vfo, split_on=s.rig.split_on,
            battery_v=s.rig.battery_v,
            internal_temp_c=s.rig.internal_temp_c,
        ),
        gps=GpsSnapshotOut(
            mode=s.gps.mode,
            lat=s.gps.lat,
            lon=s.gps.lon,
            alt=s.gps.alt,
            time_iso=s.gps.time_iso,
            sats_seen=s.gps.sats_seen,
            sats_used=s.gps.sats_used,
        ),
        license_class=s.license_class,
        active_band=s.active_band,
        effective_max_power_w=s.effective_max_power_w,
        rx_audio_dbfs=s.rx_audio_dbfs,
        audio_gain=s.audio_gain,
        last_alc_pct=s.last_alc_pct,
        # getattr-Guard wie bei den Flag-Lookups: FakeOrchestrator
        # in den Tests hat kein config-Attribut.
        mode=getattr(getattr(orch, "config", None), "operating", None)
              and orch.config.operating.mode or "FT8",
        cq_directed=(getattr(getattr(orch, "config", None), "operating", None)
                     and (orch.config.operating.cq_directed or "").upper() or ""),
        # v0.6.3: Decoder-Mode (configured + actual)
        decoder_mode=getattr(s, "decoder_mode", "standard"),
        actual_decoder_mode=getattr(s, "actual_decoder_mode", "standard"),
        decoder_late_slot_count=getattr(s, "decoder_late_slot_count", 0),
        decoder_pass_stats=getattr(s, "decoder_pass_stats", None),
        filter_drops=getattr(s, "filter_drops", None),
        context_health=getattr(s, "context_health", None),
        zentrale=getattr(s, "zentrale", None),
        slot_phasen_s=getattr(s, "slot_phasen_s", None),
        vorab_stats=getattr(s, "vorab_stats", None),
        rotor=getattr(s, "rotor", None),
        decoder_late_pass=getattr(s, "decoder_late_pass", None),
        tx_start_offset_s=getattr(s, "tx_start_offset_s", None),
        tx_start_offset_avg_s=getattr(s, "tx_start_offset_avg_s", None),
        update_safe=bool(getattr(s, "update_safe", False)),
        update_drain=bool(getattr(s, "update_drain", False)),
        cq_fallback_starts=getattr(s, "cq_fallback_starts", 0),
        cq_fallback_qsos=getattr(s, "cq_fallback_qsos", 0),
    )


# ---------------------------------------------------------------------------
# QSO conversation — the running dialog the user is *part of* right now.
class ConvEntry(BaseModel):
    direction: str   # "tx" | "rx" | "next"
    ts: str | None   # ISO timestamp (None for "next" predictions)
    message: str
    kind: str | None = None  # cq | respond_grid | respond_report | r_report | rr73 | log | …
    # Marinefunker-MFNr falls in der Zeile ein aktives MF-Mitglied vorkommt
    # (Sebastian v0.9.0). UI rendert ⚓-Badge an der Zeile.
    mf_mfnr: int | None = None


class ConversationResponse(BaseModel):
    op_mode: str           # "cq" | "hunt" | "off"
    state: str
    partner_call: str | None
    partner_grid: str | None
    partner_snr_received: int | None  # SNR they reported to us
    our_snr_sent: int | None          # SNR we reported to them
    started_at: str | None
    entries: list[ConvEntry]
    next_action_hint: str | None      # what we'll do next slot
    # Flag-Emoji des Partner-Callsigns (Sebastian v0.3.0). Leer wenn
    # kein Partner aktiv oder Call nicht mapbar.
    partner_flag: str = ""


@router.get("/qso/conversation", response_model=ConversationResponse)
async def conversation(
    orch: Orchestrator = Depends(get_orchestrator),
    lang: str = Depends(ui_lang),
) -> ConversationResponse:
    sm = orch.state_machine
    qso = sm.qso
    state = sm.state.name

    op_mode = (
        "cq" if state in ("CQ_CALLING", "QSO_RESPOND", "QSO_REPORT")
        else "hunt" if sm.ctx.auto_answer
        else "off"
    )

    entries: list[ConvEntry] = []
    my_call = sm.ctx.callsign
    partner = qso.their_call if qso else None

    # Our recent TX_MESSAGEs from the action log. Dedupe identical
    # consecutive (message, kind) Paare — die State-Machine repeated
    # die gleiche Message wenn der Partner nicht antwortet, im Feed
    # sah das aus wie zwei identische Einträge übereinander.
    # Timestamp aus dem LoggedAction-Wrapper — vorher hatten alle TX-
    # Eintraege ``now_iso`` (API-Call-Zeit), wodurch im UI 7 verschiedene
    # TX-Slots alle die gleiche Uhrzeit zeigten und chronologisch falsch
    # neben den echten RX-Decode-Timestamps standen.
    # Marinefunker-Lookup (Sebastian v0.9.0). Wir parsen message-Strings
    # nach Calls, also brauchen wir einen kleinen Helper der einen
    # Message-String gegen die MF-Liste matcht. v0.9.2: eigene Operator-
    # Calls ausfiltern, sonst leuchtet das Badge auch bei TX-Zeilen
    # weil DK9XR selbst MF #1039 ist.
    from ...integrations.mf_lookup import get_mf_lookup
    _mf = get_mf_lookup()
    _my_calls = {
        op.callsign.upper()
        for op in orch.config.operators
        if op.callsign
    } if orch.config.operators else {orch.config.operator.callsign.upper()}

    def _mfnr_in_message(msg: str) -> int | None:
        if not msg:
            return None
        for tok in msg.replace("<", " ").replace(">", " ").split():
            if tok.upper() in _my_calls:
                continue
            m = _mf.lookup(tok)
            if m:
                return m.mfnr
        return None

    tx_actions = [a for a in orch._action_log[-30:] if a.kind == "TX_MESSAGE"]
    seen_last: tuple[str, str | None] | None = None
    for a in tx_actions:
        msg = a.payload.get("message", "")
        kind = a.payload.get("kind")
        if seen_last == (msg, kind):
            continue
        seen_last = (msg, kind)
        entries.append(ConvEntry(
            direction="tx", ts=iso_utc(a.ts), message=msg, kind=kind,
            mf_mfnr=_mfnr_in_message(msg),
        ))

    # RX-Decodes für die Konversation. Wechsel von In-Memory-Cache
    # (`_last_decodes`, limit 30) auf DB-Pull — der In-Memory-Buffer
    # ist nach ~1.5 Slots schon wieder voll mit anderen Stationen,
    # und ein QSO das 4-5 Slots dauert verliert seine eigene
    # Historie. DB hat alle Decodes seit Service-Start.
    if qso is not None and qso.started:
        # Laufendes QSO: ab QSO-Start, alles vom Partner + alles
        # an uns gerichtet.
        since = qso.started - timedelta(seconds=30)  # 2 slots Puffer
    else:
        # Kein QSO aktiv — letzte 5 Min Decodes an uns (für
        # "wer hat mich grade gerufen" Visibility)
        since = datetime.now(UTC) - timedelta(minutes=5)

    async with session_scope() as sess:
        stmt = (
            select(Decode.ts, Decode.call_from, Decode.call_to, Decode.message)
            .where(Decode.ts >= since)
            .order_by(Decode.ts.desc())
            .limit(50)
        )
        rows = (await sess.execute(stmt)).all()
    # v0.8.1 Bug-Fix: Filter strikt — nur Decodes die UNS direkt betreffen.
    # Vorherige v0.5.2-Logik bezog "recent_tx_targets" mit ein, was fremde
    # Konversationen zwischen DEINEM Hunt-Target und EINER ANDEREN Station
    # in die Live-Konversation einschleuste (z.B. "F1PBZ MM3RCR R+07" wo
    # MM3RCR unser TX-Target war aber F1PBZ uns nichts angeht).
    # Strikte Logik:
    #   1. call_to == my_call  (irgendjemand antwortet AN UNS)
    #   2. aktiver QSO-Partner: call_from == partner UND
    #                            (call_to == my_call ODER call_to is None)
    for row in rows:
        if row.call_to == my_call:
            entries.append(ConvEntry(
                direction="rx",
                ts=iso_utc(row.ts),
                message=row.message,
                mf_mfnr=_mfnr_in_message(row.message),
            ))
        elif partner and row.call_from == partner and (
            row.call_to == my_call or row.call_to is None
        ):
            entries.append(ConvEntry(
                direction="rx",
                ts=iso_utc(row.ts),
                message=row.message,
                mf_mfnr=_mfnr_in_message(row.message),
            ))

    # Sort newest-first so the operator sees the latest exchange at the top
    # of the panel without scrolling. Within a QSO this still reads "newer
    # turn above older turn" which matches the Telegram/Slack-style mental
    # model people have for live feeds.
    entries.sort(key=lambda e: e.ts or "", reverse=True)

    # Predict next action based on state
    # Sebastian v0.5.3: QSO_GRACE-Branch ergaenzt (vorher hint=None,
    # leer im UI) + IDLE differenziert auto_cq vs. komplett-off.
    hint = None
    if state == "CQ_CALLING":
        hint = _i18n.translate("hint.cq_calling", lang, call=my_call)
    elif state == "QSO_RESPOND" and qso:
        hint = _i18n.translate("hint.qso_respond", lang, call=qso.their_call)
    elif state == "QSO_REPORT" and qso:
        hint = _i18n.translate("hint.qso_report", lang, call=qso.their_call)
    elif state == "QSO_GRACE":
        grace_partner = getattr(sm, "_grace_partner_call", None) or "Partner"
        hint = _i18n.translate("hint.qso_grace", lang, call=grace_partner)
    elif state == "IDLE":
        if sm.ctx.auto_answer and sm.ctx.auto_cq:
            hint = _i18n.translate("hint.idle_hunt_cq", lang)
        elif sm.ctx.auto_answer:
            hint = _i18n.translate("hint.idle_hunt", lang)
        elif sm.ctx.auto_cq:
            hint = _i18n.translate("hint.idle_cq", lang)
        else:
            hint = _i18n.translate("hint.idle_wait", lang)
    elif state == "TX_LOCKED":
        lock_code = sm.ctx.last_lock_code
        reason = (
            _i18n.translate(lock_code, lang, **(sm.ctx.last_lock_params or {}))
            if lock_code else sm.ctx.last_lock_reason
        )
        hint = _i18n.translate("lock.tx_locked_prefix", lang, reason=reason)

    partner_call_val = qso.their_call if qso else None
    from ...integrations.flags import flag_for_call as _flag_for_call
    cty = getattr(getattr(orch, "integrations", None), "cty", None)
    partner_flag = _flag_for_call(partner_call_val, cty)
    return ConversationResponse(
        op_mode=op_mode,
        state=state,
        partner_call=partner_call_val,
        partner_grid=qso.their_grid if qso else None,
        partner_snr_received=qso.our_snr_received if qso else None,
        our_snr_sent=qso.their_snr if qso else None,
        started_at=iso_utc(qso.started) if qso else None,
        entries=entries[:20],
        next_action_hint=hint,
        partner_flag=partner_flag,
    )
