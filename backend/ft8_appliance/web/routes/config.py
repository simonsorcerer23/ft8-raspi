"""Read + write the YAML configuration via the web UI."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ValidationError

from ...config.models import RIG_COMPUTED_FIELDS
from ...config import AppConfig, get_config
from ...rig import detect_rigs
from ...runtime import Orchestrator
from ..deps import get_orchestrator

router = APIRouter()


_GEHEIM_NAMENSTEILE = ("password", "passwort", "api_key", "token", "secret", "psk")
# Geheim, ohne dass der Name es verraet: Rufzeichen -> QRZ-API-Schluessel.
_GEHEIM_OHNE_NAMEN = ("qrz_logbooks",)


def _ist_geheim(name: str) -> bool:
    return name in _GEHEIM_OHNE_NAMEN or any(t in name for t in _GEHEIM_NAMENSTEILE)


def _schwaerze(modell) -> None:
    """Geheimfelder eines Pydantic-Modells leeren, rekursiv.

    Auf None bzw. "" — nicht auf eine Maske —, damit ein Speichern mit
    leerem Feld nicht die Maske als echtes Geheimnis ablegt.
    """
    from pydantic import BaseModel

    for name, feld in type(modell).model_fields.items():
        wert = getattr(modell, name)
        if isinstance(wert, BaseModel):
            _schwaerze(wert)
        elif isinstance(wert, dict) and any(isinstance(v, BaseModel) for v in wert.values()):
            for v in wert.values():
                if isinstance(v, BaseModel):
                    _schwaerze(v)
        elif _ist_geheim(name):
            if isinstance(wert, dict):
                setattr(modell, name, {k: "" for k in wert})
            elif wert is not None:
                setattr(modell, name, None if not feld.is_required() else "")


def _redact_secrets(cfg: AppConfig) -> AppConfig:
    """Maskiere Secrets fuer GET /api/config (SEC-C2, Audit 2026-05-30).

    Bisher lieferte der Endpoint QRZ/ClubLog-Passwoerter + WLAN-PSKs im
    Klartext an jeden Aufrufer. Wir nullen sie in einer Kopie. WICHTIG:
    auf None/"" — NICHT auf einen Masken-String — damit ein Speichern mit
    leerem Feld vom preserve_secrets-Guard als "weggelassen" behandelt und
    aus der laufenden Config wiederhergestellt wird (statt die Maske als
    echtes Secret zu speichern).
    """
    c = cfg.model_copy(deep=True)
    for op in c.operators:
        # Nach Feldnamen statt nach Liste: Die Liste vergass am 17.09. das
        # eQSL-Passwort (Feld seit 14.09.) und das LoTW-Zertifikatspasswort
        # — GET /api/config lieferte das eQSL-Passwort im Klartext aus.
        # Jedes neue Operator-Feld mit einem dieser Namensteile ist ab
        # jetzt automatisch geschwaerzt, auch verschachtelt (eqsl_konten).
        _schwaerze(op)
    c.integrations.qrz.password = None
    c.integrations.qrz.logbook_api_key = None
    c.integrations.hamqth.password = None
    for w in c.network.wifi_priority:
        w.psk = None
    c.network.ap_fallback.psk = ""  # required str → leer statt None
    c.api_token = None
    c.api_read_token = None
    c.ntfy_action_token = None
    c.zentrale.token = None
    return c


@router.get("/config", response_model=AppConfig)
async def read_config() -> AppConfig:
    try:
        return _redact_secrets(get_config())
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@router.get("/rig/detect")
async def detect_rig() -> dict:
    """Scan /dev/serial/by-id for USB rigs we know how to talk to.

    Returns a list of candidates, high-confidence Icom natives first.
    Empty list = no supported rig is plugged in right now.
    """
    return {"candidates": [d.as_dict() for d in detect_rigs()]}


class SaveConfigRequest(BaseModel):
    yaml_text: str


def _fill_missing_secrets(posted: dict, current: dict, keys: list[str]) -> None:
    """Fuelle in ``posted`` fehlende/leere Secret-Felder aus ``current``.

    NUR auffuellen, nie ueberschreiben: ein Wert den das Frontend bewusst
    mitschickt (User hat ihn editiert) bleibt; nur was das Frontend
    weglaesst (weil es ihn gar nicht im Formular hat) wird aus der
    laufenden Config wiederhergestellt.
    """
    for k in keys:
        if not posted.get(k) and current.get(k):
            posted[k] = current[k]


def preserve_secrets(raw: dict, current: AppConfig) -> dict:
    """DATENSCHUTZ-GUARD (Incident 2026-05-30, erweitert v0.34.0).

    Der Frontend-Config-Save serialisiert nur einen Teil der Felder. Wuerde
    das geposteten YAML 1:1 uebernommen, plaettet JEDES "Speichern" auf der
    Konfig-Seite Daten, die das Frontend nicht (vollstaendig) mitschickt:
    die Operator-Liste + alle QRZ/ClubLog-Keys, die WLAN-Liste
    (``network.wifi_priority``) und Integrations-Secrets (HamQTH-Login etc.).

    Strategie:
      * operators + active_callsign: AUTORITATIV aus der laufenden Config;
        aus dem geposteten ``operator:``-Block nur die editierbaren
        Basisfelder des aktiven Operators (Locator/Power/Lizenz/Callsign).
      * Sonstige Secrets (wifi_priority, integrations.qrz/hamqth/psk):
        fehlende Felder aus der laufenden Config auffuellen (nie ueber-
        schreiben — editierbare Werte aus dem Formular bleiben).

    Mutiert ``raw`` in-place und gibt es zurueck.
    """
    cur = current.model_dump(exclude={"operator"})

    # --- 1. Operatoren autoritativ aus der laufenden Config ---------------
    posted_op = raw.get("operator") or {}
    raw.pop("operator", None)
    raw.pop("operators", None)
    raw.pop("active_callsign", None)

    ops = [op.model_copy(deep=True) for op in current.operators]
    active = current.active_callsign or (ops[0].callsign if ops else None)
    for op in ops:
        if op.callsign == active:
            if "default_locator" in posted_op:
                op.default_locator = posted_op["default_locator"]
            if posted_op.get("default_power_w") is not None:
                op.default_power_w = posted_op["default_power_w"]
            if posted_op.get("license_class"):
                op.license_class = posted_op["license_class"]
            new_cs = (posted_op.get("callsign") or "").strip().upper()
            if new_cs and new_cs != op.callsign:
                op.callsign = new_cs
                active = new_cs
            break
    if ops:
        raw["operators"] = [op.model_dump() for op in ops]
        if active:
            raw["active_callsign"] = active
    elif posted_op:
        raw["operator"] = posted_op

    # --- 2. WLAN bewahren --------------------------------------------------
    cur_net = cur.get("network") or {}
    if cur_net.get("wifi_priority"):
        net = raw.setdefault("network", {})
        if not net.get("wifi_priority"):
            net["wifi_priority"] = cur_net["wifi_priority"]
        elif isinstance(net["wifi_priority"], list):
            bestehend = {profil.ssid: profil.psk for profil in current.network.wifi_priority}
            for profil in net["wifi_priority"]:
                if isinstance(profil, dict) and isinstance(profil.get("ssid"), str):
                    psk = bestehend.get(profil["ssid"])
                    if not profil.get("psk") and psk:
                        profil["psk"] = psk
    # ap_fallback.psk wird im GET maskiert ("") — leeres PSK aus dem Post
    # aus der laufenden Config wiederherstellen statt es zu plaetten.
    cur_ap = cur_net.get("ap_fallback") or {}
    posted_ap = (raw.get("network") or {}).get("ap_fallback")
    if posted_ap is not None and not posted_ap.get("psk") and cur_ap.get("psk"):
        raw.setdefault("network", {}).setdefault("ap_fallback", {})["psk"] = cur_ap["psk"]

    # --- 3. Integrations-Secrets auffuellen (nie ueberschreiben) ----------
    cur_int = cur.get("integrations") or {}
    secret_keys = {
        "qrz": ["user", "password", "logbook_api_key"],
        "hamqth": ["user", "password"],
        "psk_reporter": ["contact_email"],
        "ntfy": ["topic"],
    }
    for sub, keys in secret_keys.items():
        cur_sub = cur_int.get(sub) or {}
        if any(cur_sub.get(k) for k in keys):
            posted_sub = raw.setdefault("integrations", {}).setdefault(sub, {})
            _fill_missing_secrets(posted_sub, cur_sub, keys)

    # --- 4. API-Auth-Tokens bewahren (Frontend kennt sie nicht) -----------
    for k in ("api_token", "api_read_token", "ntfy_action_token"):
        if not raw.get(k) and cur.get(k):
            raw[k] = cur[k]

    zentrale = raw.get("zentrale")
    if isinstance(zentrale, dict):
        # Ein maskiertes Token gehoert weiter zur bisherigen Annahme.
        if zentrale.get("url", current.zentrale.url) == current.zentrale.url:
            _fill_missing_secrets(zentrale, cur["zentrale"], ["token"])
        else:
            # Der spaetere Merge soll das vorige Token nicht an eine neue URL geben.
            zentrale.setdefault("token", None)

    return raw


# Rueckwaerts-kompatibler Alias (frueherer Name).
preserve_operators = preserve_secrets


def _roh(wert):
    """Modellwert als das, was ``model_validate`` wieder annimmt (ohne computed fields)."""
    if isinstance(wert, BaseModel):
        return {n: _roh(getattr(wert, n)) for n in type(wert).model_fields}
    if isinstance(wert, dict):
        return {k: _roh(v) for k, v in wert.items()}
    if isinstance(wert, (list, tuple, set, frozenset)):
        return [_roh(v) for v in wert]
    return wert


def auf_laufende_legen(raw: dict, laufend: BaseModel) -> dict:
    """Was das gepostete YAML nicht nennt, behaelt seinen laufenden Wert.

    Die Konfigseite schreibt eine von Hand gepflegte Feldliste. Fehlte ein
    Feld darin, fuellte pydantic es bis 2026-11-14 mit dem Werkswert: Ein
    beliebiges "Speichern" setzte 72 von 124 Betriebseinstellungen zurueck,
    dazu ``demo_mode`` und ``rig.ptt_type``. Am MK2 haette das die
    zweistufige Dekodierung, den PSK-Schalter des Autopiloten und die
    Tuner-Vorgabe gekippt.

    Gemischt wird nur entlang der Modellstruktur. Listen und freie
    Abbildungen gelten als Ganzes: Wer eine Bandliste schickt, meint genau
    diese. Ein ausdruecklich geschicktes ``null`` bleibt ``null`` — so
    laesst sich ein Wert weiterhin leeren.
    """
    aus = dict(raw)
    for name in type(laufend).model_fields:
        wert = getattr(laufend, name)
        if name not in raw:
            aus[name] = _roh(wert)
        elif isinstance(wert, BaseModel) and isinstance(raw[name], dict):
            aus[name] = auf_laufende_legen(raw[name], wert)
    return aus


@router.put("/config", response_model=AppConfig)
async def save_config(
    req: SaveConfigRequest,
    orch: Orchestrator = Depends(get_orchestrator),
) -> AppConfig:
    """Validate + apply a new YAML config + persist to disk.

    Three steps because skipping any one breaks the UX:
      1. parse + Pydantic-validate so a bad YAML never reaches the
         in-memory singleton (it would crash later consumers)
      2. hot-swap the in-memory ``_current`` so /api/config reads the
         new values immediately AND notify the orchestrator
         (active antenna, integration clients, state-machine callsign
         / limits all need a refresh)
      3. write the YAML back to the file the loader read from so the
         settings survive a reboot — without this the user saw their
         changes "disappear" after every restart
    """
    import yaml

    from ...config import set_config_for_tests
    from ...config.loader import get_current_path

    # Audit 2026-09-06 C6: der ganze Lesen-Aendern-Schreiben-Zyklus unter
    # dem Orchestrator-Lock, sonst ueberschreiben sich zwei Saves.
    async with orch._config_rmw_lock:
        return await _save_config_locked(req, orch, yaml, set_config_for_tests,
                                         get_current_path)


@router.post("/config/preview", response_model=AppConfig)
async def preview_config(
    req: SaveConfigRequest,
    orch: Orchestrator = Depends(get_orchestrator),
) -> AppConfig:
    """Validate the editor draft without applying or persisting it."""
    return _redact_secrets(_parse_config(req.yaml_text, orch.config))


def _parse_config(yaml_text: str, running: AppConfig) -> AppConfig:
    import yaml

    try:
        raw = yaml.safe_load(yaml_text)
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise ValueError("configuration must be a mapping")
        # DATENSCHUTZ-GUARD: Operatoren, Credentials, WLAN-Liste + Integra-
        # tions-Secrets NIE aus dem geposteten YAML verlieren — sie kommen
        # autoritativ aus der laufenden Config (Incident 2026-05-30).
        raw = preserve_secrets(raw, running)
        raw = auf_laufende_legen(raw, running)
        return AppConfig.model_validate(raw)
    except ValidationError as exc:
        # Ohne die Eingabewerte: pydantic haengt sonst den beanstandeten
        # Wert an, und das war hier auch schon das Ende eines Tokens.
        fehler = "; ".join(
            f"{'.'.join(str(t) for t in e['loc'])}: {e['msg']}"
            for e in exc.errors(include_input=False, include_url=False)
        )
        raise HTTPException(status_code=400, detail=f"invalid config: {fehler}")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"invalid config: {type(exc).__name__}")

async def _save_config_locked(req, orch, yaml, set_config_for_tests, get_current_path):
    cfg = _parse_config(req.yaml_text, orch.config)

    # Persist before we swap the in-memory cache: if the disk write
    # fails we want to abort cleanly rather than leave the running
    # process disagreeing with the file on disk.
    # v0.6.2 Anti-Corruption: atomic write via tempfile + rename,
    # plus auto-backup der aktuellen Config nach ".bak" (single-slot,
    # ueberschreibt vorigen). Verhindert korrupte Config bei Crash
    # mid-write und gibt User immer einen Rollback-Punkt.
    path = get_current_path()
    if path is not None:
        try:
            # Atomar (tempfile + rename) + .bak via shared helper.
            # v0.33.0: NICHT mehr den rohen req.yaml_text schreiben — der
            # enthaelt den Stub-`operator:`-Block ohne Operatoren/Creds und
            # wuerde die Datei plaetten. Stattdessen die kanonische, merge-
            # korrigierte cfg serialisieren (analog persist_config: computed
            # `operator` + rig-Computed raus).
            from ...util.atomicfile import async_atomic_write_with_backup
            d = cfg.model_dump(
                exclude_none=True,
                exclude={
                    "rig": set(RIG_COMPUTED_FIELDS),
                    "operator": True,
                },
            )
            await async_atomic_write_with_backup(
                path,
                yaml.safe_dump(d, default_flow_style=False, sort_keys=False),
            )
            # Aenderungshistorie — dieser Endpunkt ist der Hauptweg, ueber
            # den Einstellungen geaendert werden (die ganze Konfigseite
            # speichert hierueber). Der Schreiber in persist_config greift
            # hier NICHT, weil dieser Pfad die Datei selbst schreibt; ohne
            # diese Zeile blieb die Historie bei Bedienung durch den
            # Benutzer leer — genau der Fall, fuer den es sie gibt.
            await orch._merke_config_stand(d)
        except OSError as exc:
            raise HTTPException(
                status_code=500,
                detail=f"config validated but writing {path} failed: {exc}",
            )

    set_config_for_tests(cfg)
    await orch.on_config_changed(cfg)
    # Auch dieser Weg gehoert in die Aenderungshistorie: Bis 2026-11-14
    # schrieb sie nur persist_config, die Konfigseite also nie. Die Schalter
    # des AGC- und des Tuner-Vergleichs im Oktober stehen deshalb nicht drin.
    await orch.merke_config_stand()
    # Geschwaerzt wie GET: Die Antwort trug bis 2026-11-14 alle Zugangsdaten
    # beider Operatoren, die WLAN-Schluessel und die Tokens in den Browser.
    return _redact_secrets(cfg)
