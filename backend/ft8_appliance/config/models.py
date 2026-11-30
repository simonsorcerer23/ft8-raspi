"""Pydantic models for the YAML configuration file.

Schema mirrors ``architecture.md`` §7.1. Stays deliberately small — every
field that's optional defaults to a value sane for portable IC-705
operation, so a brand-new config.yaml with just a call sign would boot.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator, model_validator

# Compiled once
_CALLSIGN_RE = re.compile(r"^[A-Z0-9]{1,3}[0-9][A-Z0-9]*[A-Z](/[A-Z0-9]+)?$")
_GRID_RE = re.compile(r"^[A-R]{2}[0-9]{2}([a-x]{2})?$")


def _default_autopilot_modes() -> list[Literal["FT8", "FT4"]]:
    return ["FT8", "FT4"]


# ---------------------------------------------------------------------------
class EqslKonto(BaseModel):
    """Zugangsdaten eines angehaengten eQSL-Kontos (z.B. DK9XR/MM)."""
    user: str
    password: str


class OperatorConfig(BaseModel):
    """Operator-Profil. Mehrere koennen parallel angelegt sein
    (siehe AppConfig.operators) — der aktive wird ueber active_callsign
    bestimmt. QRZ-Credentials gehoeren ZUM Operator, nicht zur globalen
    Integrationen-Config: ein Pi soll von DK9XR und z.B. DL2XYZ benutzbar
    sein ohne dass beide das gleiche QRZ-Konto teilen muessen.
    """
    model_config = ConfigDict(extra="forbid")

    callsign: str
    default_locator: str | None = None  # if None: take from GPS
    default_power_w: int = Field(default=10, ge=1, le=750)
    # Deutsche Amateurfunk-Lizenzklasse. Default "A" weil das die
    # ursprüngliche Annahme war (DK9XR / Ray hat Klasse A). Für
    # Klasse-E-Operator (Sebastian D03XR) wird das Feld in seiner
    # config.yaml explizit auf "E" gesetzt → Band-Lockout + Power-Cap
    # greifen automatisch. Siehe config/license.py für die Tabellen.
    license_class: Literal["A", "E", "N"] = "A"
    # Per-Operator QRZ-Credentials. Optional — wenn None, faellt der
    # Code auf die globale integrations.qrz-Config zurueck (Backward-
    # Compat). Sebastian 2026-05-23: pro Operator eigenes QRZ-Konto.
    qrz_user: str | None = None
    qrz_password: str | None = None
    qrz_logbook_api_key: str | None = None
    # v0.21.0 — ClubLog Application Password (one-shot generated, single-use
    # für API-Integration). Pro Operator eigene Credentials damit DK9XR
    # und DO3XR in getrennte ClubLog-Accounts schreiben koennen.
    clublog_email: str | None = None
    clublog_app_password: str | None = None
    # v0.21.1 — ClubLog API-Key (40-char hex, separat vom Application
    # Password). Wird via clublog.org/requestapikey.php oder helpdesk
    # beantragt. Ohne diesen Key liefert realtime.php HTTP 403.
    clublog_api_key: str | None = None
    # eQSL.cc (seit 2026-09-14). Das Kartenmotiv liegt im eQSL-Profil, wir
    # liefern nur die QSOs; eQSL druckt die Daten beim Abruf selbst darauf.
    # Anders als ClubLog nimmt eQSL das normale Login-Passwort — ein
    # Anwendungspasswort gibt es dort nicht.
    #
    # eqsl_qth_nickname ist trotz des Namens KEIN Ort, sondern der bei eQSL
    # selbst vergebene Name eines von mehreren Konten desselben Rufzeichens.
    # Er laesst sich nicht aus GPS oder Locator ableiten und muss exakt so
    # lauten wie dort angelegt; ein erfundener Wert laesst den Upload ins
    # Leere laufen. Wer ein Konto hat, laesst das Feld leer.
    eqsl_user: str | None = None
    eqsl_password: str | None = None
    eqsl_qth_nickname: str | None = None
    # LoTW (seit 2026-09-14). Hier gibt es keine Zugangsdaten: LoTW nimmt
    # nur Logdateien an, die mit dem Callsign-Zertifikat signiert sind.
    # Das Zertifikat liegt in TQSLs eigenem Speicher auf dem Pi und wird
    # einmalig von Hand importiert; hier steht nur, unter welchem Namen
    # die Station Location dort angelegt ist. Ohne sie signiert TQSL nicht.
    lotw_station_location: str | None = None
    # Nur noetig, wenn das Zertifikat mit einer Passphrase importiert
    # wurde. TQSL kennt dafuer allein den Schalter -p, und der ist in der
    # Prozessliste sichtbar — ohne Passphrase zu importieren ist auf einer
    # Einzelplatz-Station sauberer. Siehe docs/lotw.md.
    lotw_cert_password: str | None = None
    # v0.161.0 — eine Station Location traegt genau EIN DXCC-Gebiet und
    # einen Grid. QSOs unter einem abweichenden On-Air-Call (/MM, /AM,
    # DX-Prefix) gehoeren nicht dazu: /MM und /AM haben ueberhaupt kein
    # DXCC. Diese Map ordnet einem konkreten On-Air-Call seine eigene
    # Station Location zu, angelegt mit `tqsl -s`.
    #
    # ANDERS ALS BEI qrz_logbooks gibt es hier bewusst KEINEN Rueckfall
    # auf die Heimat-Location: ein QSO im falschen QRZ-Logbuch laesst
    # sich verschieben, eine bei LoTW unter der falschen Location
    # bestaetigte Verbindung praktisch nicht. Fehlt der Eintrag, bleibt
    # das QSO offen und wird gemeldet. Siehe :meth:`lotw_location_for`.
    lotw_station_locations: dict[str, str] = Field(default_factory=dict)
    # v0.168.0 — Club Log fuehrt je Rufzeichen ein eigenes Log im selben
    # Konto (Settings → Callsigns); das Ziel bestimmt beim Upload allein der
    # Parameter "callsign", STATION_CALLSIGN wertet Club Log nicht aus.
    # Hier stehen die abweichenden On-Air-Calls, die dort angelegt sind.
    # Der Heimat-Call braucht keinen Eintrag.
    clublog_rufzeichen: list[str] = Field(default_factory=list)
    # v0.168.0 — eQSL verlangt je Rufzeichen-Variante ein eigenes
    # (angehaengtes) Konto. On-Air-Call → dessen Zugangsdaten. Der
    # Heimat-Call nutzt eqsl_user/eqsl_password oben.
    eqsl_konten: dict[str, EqslKonto] = Field(default_factory=dict)

    @field_validator("lotw_station_locations")
    @classmethod
    def _upper_lotw_location_keys(cls, v: dict[str, str]) -> dict[str, str]:
        return {k.upper().strip(): val for k, val in (v or {}).items()}

    @field_validator("clublog_rufzeichen")
    @classmethod
    def _upper_clublog_calls(cls, v: list[str]) -> list[str]:
        return sorted({c.upper().strip() for c in (v or []) if c and c.strip()})

    @field_validator("eqsl_konten")
    @classmethod
    def _upper_eqsl_keys(cls, v: dict) -> dict:
        return {k.upper().strip(): val for k, val in (v or {}).items()}
    # v0.22.0 — DX-Operating-Location.
    # home_country: ITU/CEPT-Country-Code des Heimat-DXCC (DL für DE).
    # current_operating_country: wenn gesetzt UND != home_country, dann
    # wird der TX-Callsign zu "<prefix>/<callsign>" (z.B. 9A/DO3XR in
    # Kroatien). Steuert auch CEPT-Power-Cap + Klasse-E-Lockout fuer
    # Lizenz-Compliance.
    home_country: str = "DL"
    current_operating_country: str | None = None
    # v0.29.0 — aktueller Sende-Modifier-Suffix (Aeronautical/Maritime
    # Mobile, Portable …). None = Heimat. Wird mit current_operating_country
    # kombiniert: 9A + AM → "9A/DO3XR/AM". Steuert station_callsign + welcher
    # QRZ-Logbook-Key gezogen wird.
    current_operating_suffix: str | None = None
    # v0.28.0 — QRZ verlangt pro On-Air-Call (jeder Prefix/Suffix) ein
    # EIGENES Logbuch mit eigenem API-Key (DO3XR, DO3XR/AM und 9A/DO3XR
    # sind fuer QRZ drei verschiedene Rufzeichen). Diese Map ordnet einem
    # konkreten On-Air-Call seinen Logbook-Key zu. Der Uploader waehlt den
    # Key anhand des QSO-station_callsign (siehe :meth:`qrz_key_for`).
    # Seit v0.168.0 OHNE Rueckfall aufs Heimat-Logbuch: fehlt der Eintrag,
    # bleibt das QSO liegen und wird gemeldet (QRZ: "XX1XX and XX1XX/M are
    # treated as separate callsigns, each requiring its own logbook").
    qrz_logbooks: dict[str, str] = Field(default_factory=dict)

    @field_validator("qrz_logbooks")
    @classmethod
    def _upper_logbook_keys(cls, v: dict[str, str]) -> dict[str, str]:
        return {k.upper().strip(): val for k, val in (v or {}).items()}

    @field_validator("current_operating_suffix")
    @classmethod
    def _validate_suffix(cls, v: str | None) -> str | None:
        if not v:
            return None
        v = v.upper().strip().lstrip("/")
        if not re.match(r"^[A-Z0-9]{1,4}$", v):
            raise ValueError(f"invalid operating suffix: {v!r}")
        return v

    def operating_call(self) -> str:
        """Der aktuell effektive On-Air-Call dieses Operators.

        Kombiniert DX-Prefix (current_operating_country) und Modifier-
        Suffix (current_operating_suffix) mit dem Heimat-Call:
        9A + AM → "9A/DO3XR/AM". Beide optional → Heimat-Call.
        Einzige Quelle der Wahrheit, gespiegelt nach MachineContext.
        """
        call = self.callsign
        c = self.current_operating_country
        if c and c != self.home_country:
            call = f"{c}/{call}"
        if self.current_operating_suffix:
            call = f"{call}/{self.current_operating_suffix}"
        return call

    def ist_heimatruf(self, station_callsign: str | None) -> bool:
        """Ist das der Heimat-Call — oder eine Variante mit Praefix/Suffix?

        Alle vier Logbuch-Dienste fuehren jede gesendete Variante als eigenes
        Rufzeichen (QRZ, Club Log, eQSL, LoTW; Quellen in docs/lotw.md und
        README "Logbuch-Uploads"). Ein QSO als DK9XR/MM gehoert deshalb nie
        ins Log von DK9XR.
        """
        call = (station_callsign or "").upper().strip()
        return not call or call == self.callsign

    def qrz_key_for(self, station_callsign: str | None) -> str | None:
        """QRZ-Logbook-API-Key fuer einen konkreten On-Air-Call.

        Der Heimat-Call bekommt den Heimat-Key, jede Variante nur ihren
        eigenen Eintrag aus ``qrz_logbooks``. **Kein Rueckfall** — bis
        v0.167 landete ein /MM-QSO ohne eigenes Logbuch im Heimat-Logbuch,
        obwohl der Kommentar im Drain das Gegenteil behauptete.
        """
        call = (station_callsign or "").upper().strip()
        treffer = self.qrz_logbooks.get(call) if call else None
        if treffer:
            return treffer
        return self.qrz_logbook_api_key if self.ist_heimatruf(call) else None

    def clublog_log_for(self, station_callsign: str | None) -> str | None:
        """In welches Club-Log-Log (Parameter ``callsign``) ein QSO gehoert.

        Heimat-Call → Heimat-Log; Variante nur, wenn sie in
        ``clublog_rufzeichen`` steht. Sonst None: liegen lassen.
        """
        call = (station_callsign or "").upper().strip()
        if self.ist_heimatruf(call):
            return self.callsign
        return call if call in self.clublog_rufzeichen else None

    def eqsl_konto_for(self, station_callsign: str | None) -> tuple[str, str, str | None] | None:
        """(Benutzer, Passwort, QTH-Nickname) fuer einen On-Air-Call, oder None."""
        if self.ist_heimatruf(station_callsign):
            if self.eqsl_user and self.eqsl_password:
                return (self.eqsl_user, self.eqsl_password, self.eqsl_qth_nickname)
            return None
        konto = self.eqsl_konten.get((station_callsign or "").upper().strip())
        if konto and konto.user and konto.password:
            return (konto.user, konto.password, None)
        return None

    def lotw_location_for(self, station_callsign: str | None) -> str | None:
        """LoTW Station Location fuer einen konkreten On-Air-Call.

        Der Heimat-Call bekommt ``lotw_station_location``, jeder andere
        On-Air-Call nur einen ausdruecklichen Eintrag aus
        ``lotw_station_locations``. **Kein Rueckfall auf die Heimat-
        Location** — sie traegt ein festes DXCC und einen festen Grid,
        und ein damit signiertes /MM-QSO waere eine falsche Aussage
        gegenueber LoTW. Ohne Eintrag: None, das QSO bleibt offen.
        """
        call = (station_callsign or "").upper().strip()
        if not call or call == self.callsign:
            return self.lotw_station_location
        treffer = self.lotw_station_locations.get(call)
        if treffer:
            return treffer
        return None

    @field_validator("callsign")
    @classmethod
    def _upper_and_valid(cls, v: str) -> str:
        v = v.upper().strip()
        if not _CALLSIGN_RE.match(v):
            raise ValueError(f"invalid callsign: {v!r}")
        return v

    @field_validator("default_locator")
    @classmethod
    def _validate_grid(cls, v: str | None) -> str | None:
        if v is None:
            return None
        if not _GRID_RE.match(v):
            raise ValueError(f"invalid Maidenhead locator: {v!r}")
        return v


# ---------------------------------------------------------------------------
class BandConfig(BaseModel):
    """Ein Funkband mit seiner FT8- + FT4-Dial-Frequenz.

    Bänder sind intrinsisch — die Frequenz hängt nicht von der Antenne
    ab, nur vom Bandplan. Welche Antenne aktuell für ein Band genutzt
    werden kann, wird umgekehrt in AntennaConfig.bands gepflegt.

    FT4 hat eigene Sub-Bänder pro Band (z.B. 14.080 MHz statt 14.074
    MHz auf 20m). Sebastian-Bug v0.4.2: ohne dedizierte FT4-Dial-Freq
    war der Mode-Switch im UI nur halb-wirksam — Pi blieb auf der
    FT8-Frequenz und der FT4-Decoder fand nichts.
    """
    model_config = ConfigDict(extra="forbid")

    name: str
    # FT8-Dial. Obergrenze deckt HF + 6m + 2m + 70cm ab (70cm-Bandende
    # 440 MHz), damit auch ein IC-9700 vollstaendig abbildbar ist.
    freq_khz: int = Field(ge=1_800, le=440_000)
    # FT4-Sub-Band-Dial. None = nicht konfiguriert → fallback auf freq_khz
    # (= FT8-Dial). Wenn der Pi auf FT4 geschaltet ist und das Band einen
    # ft4-Wert hat, springt das Rig automatisch auf diese Frequenz.
    freq_khz_ft4: int | None = Field(default=None, ge=1_800, le=440_000)
    ft4_enabled: bool = True
    # Alt-Feld (Migrations-Kompat): wurde in alten Configs gepflegt,
    # ist heute deprecated. Wird ignoriert, BandConfig braucht keine
    # Antennen-Zuordnung mehr. Lass null/auto-stripped damit alte
    # YAMLs nicht durchfallen.
    antenna: str | None = None

    def freq_for_mode(self, mode: str) -> int | None:
        """Liefert die korrekte Dial-Freq je nach Mode.

        Sebastian-Audit v0.4.2: FT4 hat pro Band eigene Sub-Bänder.
        Resolutions-Reihenfolge fuer Mode='FT4':
        1. ``freq_khz_ft4`` aus Config (User-Override)
        2. ``FT4_DEFAULT_DIALS[self.name]`` (Standard-Bandplan)
        3. ``freq_khz`` (FT8-Fallback, wenn Band unbekannt)
        Fuer Mode='FT8' immer ``freq_khz``.
        """
        if mode == "FT4":
            if not self.ft4_enabled:
                return None
            if self.freq_khz_ft4 is not None:
                return self.freq_khz_ft4
            default_ft4 = FT4_DEFAULT_DIALS.get(self.name)
            if default_ft4 is not None:
                return default_ft4
        return self.freq_khz


# Vollstaendiger Bandplan als (Band, FT8-Dial kHz, FT4-Dial kHz | None).
# Baender sind physikalisch fix und aendern sich nicht — eine frische
# Config bekommt sie deshalb komplett vorbelegt, statt dass sie auf jedem
# neu aufgesetzten Pi von Hand nachgetragen werden muessen. Was davon
# tatsaechlich nutzbar ist, entscheiden ohnehin Antennen-Abdeckung
# (AntennaConfig.bands) und Lizenzklasse (config/license.py) — ein hier
# gelistetes Band ist keine Sendefreigabe.
# Quelle: WSJT-X-Defaults / IARU-Bandplan; 2m/70cm decken sich mit den
# FT8-Segmenten in util/bandplan.py.
DEFAULT_BAND_DIALS: tuple[tuple[str, int, int | None], ...] = (
    ("160m",   1_840,   1_840),
    ("80m",    3_573,   3_575),
    ("60m",    5_357,   5_357),    # FT4 auf 60m selten benutzt, aber dokumentiert
    ("40m",    7_074,   7_047),    # FT4 7.0475 MHz (.5 kHz Offset zur Notation)
    ("30m",   10_136,  10_140),
    ("20m",   14_074,  14_080),
    ("17m",   18_100,  18_104),
    ("15m",   21_074,  21_140),
    ("12m",   24_915,  24_919),
    ("10m",   28_074,  28_180),
    ("6m",    50_313,  50_318),
    ("2m",   144_174, 144_170),
    # 70cm hat keinen etablierten FT4-Dial — bewusst None statt einem
    # geratenen Wert, sonst wuerde FT4 auf 70cm falsch abgestimmt.
    ("70cm", 432_174,    None),
)

# Standard-FT4-Sub-Band-Defaults pro Band (in kHz). Werden in der Config
# nicht zwingend gepflegt — wenn fehlt, faellt freq_for_mode() auf
# freq_khz (FT8-Dial) zurueck. Aus DEFAULT_BAND_DIALS abgeleitet, damit
# beide Tabellen nicht auseinanderlaufen koennen.
FT4_DEFAULT_DIALS: dict[str, int] = {
    name: ft4 for name, _ft8, ft4 in DEFAULT_BAND_DIALS if ft4 is not None
}


def _default_bands() -> list["BandConfig"]:
    """Kompletter Bandplan als Default fuer eine frische Config."""
    return [
        BandConfig(name=name, freq_khz=ft8, freq_khz_ft4=ft4)
        for name, ft8, ft4 in DEFAULT_BAND_DIALS
    ]


class AntennaConfig(BaseModel):
    """Antenne mit ihrer Liste abgedeckter Band-Namen.

    Die Bänder sind Strings, die auf BandConfig.name verweisen. Im UI
    wird eine Multi-Select-Dropdown daraus gerendert — keine Freitext-
    Eingabe (Tippfehler = Antenne wäre für ein nicht definiertes Band).
    """
    model_config = ConfigDict(extra="forbid")

    name: str
    bands: list[str] = Field(min_length=1)
    # 2026-09-07: Bandwechsel ohne Abstimmung moeglich (Multiband-Antenne).
    # Nur dann darf der Autopilot das Band von sich aus wechseln; ein Dipol
    # mit Tuner-Zwang (False) haelt den Autopilot auf dem aktuellen Band
    # (Moduswechsel FT8/FT4 bleibt erlaubt).
    auto_band_switch: bool = False


# ---------------------------------------------------------------------------
class OperatingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Digital-mode the appliance runs. FT8 is the 15-s slot default;
    # FT4 cuts slots to 7.5 s with a different tone count + spacing
    # (4-FSK, 105 symbols, ~20.83 Hz spacing). Switching this changes
    # the slot clock, decoder and TX synth in lock-step.
    mode: Literal["FT8", "FT4"] = "FT8"
    # Band/Mode-Autopilot fuer Hunt-Betrieb. Der Autopilot darf nur in
    # IDLE, mit auto_answer=True und PTT aus agieren; diese Felder sind
    # reine Policy-Grenzen. Default-Band bleibt absichtlich 15m, weil
    # Sebastians aktueller Aufbau hardwareseitig darauf begrenzt ist.
    # 2026-09-06: Betriebsart/Filter automatisch zuruecksetzen, wenn die
    # Tamper-Erkennung fremde Werte sieht (Dad am Rig: USB statt PKTUSB,
    # 350-Hz-Filter). Nur Mode + Filter + Dial, nie die Leistung.
    rig_auto_restore: bool = False
    # 2026-09-28: Rauschunterdrueckung, Stoeraustaster und Auto-Notch am Rig
    # abschalten, sobald sie im Datenbetrieb (PKTUSB) auftauchen. Alle drei
    # verformen die schwachen FT8-Toene: Am 28.09. drueckten NR+NB, am Geraet
    # eingeschaltet, die Decodes eine Stunde lang auf ein Zehntel — bei
    # unveraendertem Audiopegel, also ohne dass eine Anzeige anschlug.
    # Unabhaengig von rig_auto_restore; in anderen Betriebsarten (jemand hoert
    # auf SSB mit) bleibt es bei der Meldung. Das Daempfungsglied wird nur
    # gemeldet: Es kann bei starken Stoerern gewollt sein.
    rig_empfang_schuetzen: bool = True
    # AGC-Vergleich (2026-10-10): alle 15 Minuten wechselt die Station
    # zwischen schneller, langsamer und abgeschalteter AGC; gezaehlt werden
    # die Decodes je Block (analyse/agc_vergleich.py, Messplan "agc_vergleich").
    rig_agc_ab: bool = False
    # Eingebauter Antennentuner (2026-10-11): "an" = einschalten, wenn er
    # aus ist; "aus" = ausschalten, wenn er an ist; "egal" = nicht anfassen.
    # "aus" ist richtig, wo die Antenne ohne ihn passt: Dann sieht der
    # SWR-Schutz die Antenne selbst und nicht, was der Tuner daraus macht
    # (am Dipol auf 20 m gemessen: 39 W und SWR 1,0 mit wie ohne Tuner).
    # Gemeldet wird zum Tuner nichts — die Station stellt ihn still.
    rig_tuner_soll: Literal["an", "aus", "egal"] = "an"
    # Tuner-Vergleich (2026-10-12): alle 15 Minuten Tuner an/aus im Wechsel,
    # gezaehlt werden die Empfangsberichte ueber uns je Block
    # (analyse/tuner_vergleich.py, Messplan "tuner_vergleich"). Solange der
    # Schalter an ist, gilt der Arm statt rig_tuner_soll.
    rig_tuner_ab: bool = False
    # Versorgungsspannung am Rig (2026-10-06). Ausserhalb der Spanne geht eine
    # Meldung aufs Handy. Arbeitswerte um die ueblichen 13,8 V, KEINE
    # Herstellergrenze — die steht im Handbuch des Geraets. Abschalten kann
    # die Station nichts; die Anzeige des IC-7300 endet zudem bei rund 16 V.
    rig_vd_min_v: float = Field(default=12.0, ge=9.0, le=13.8)
    rig_vd_max_v: float = Field(default=15.0, ge=13.8, le=17.0)
    autopilot_enabled: bool = False
    autopilot_allowed_bands: list[str] = Field(default_factory=lambda: ["15m"])
    autopilot_allowed_modes: list[Literal["FT8", "FT4"]] = Field(
        default_factory=_default_autopilot_modes
    )
    autopilot_window_min: int = Field(default=15, ge=5, le=120)
    autopilot_cooldown_min: int = Field(default=20, ge=5, le=240)
    autopilot_min_decodes: int = Field(default=30, ge=0, le=2000)
    autopilot_min_attempts: int = Field(default=6, ge=1, le=200)
    autopilot_ft4_good_completion_pct: float = Field(default=12.0, ge=0.0, le=100.0)
    autopilot_ft4_fallback_completion_pct: float = Field(default=8.0, ge=0.0, le=100.0)
    autopilot_ft4_probe_min_decodes: int = Field(default=150, ge=0, le=4000)
    autopilot_ft4_probe_dwell_min: int = Field(default=5, ge=1, le=60)
    autopilot_ft4_null_decode_limit: int = Field(default=3, ge=0, le=200)
    autopilot_ft4_null_probe_threshold: int = Field(default=2, ge=1, le=20)
    autopilot_ft4_null_cooldown_min: int = Field(default=120, ge=5, le=1440)
    autopilot_ft4_null_cooldown_max_min: int = Field(default=360, ge=5, le=1440)
    # 2026-11-12: PSK-Reporter-Aktivitaet im eigenen Feld als Schaetzwert fuer
    # die Baender, auf denen das Rig gerade nicht steht. Messplan "autopilot_psk".
    autopilot_psk_aktivitaet: bool = False
    # Directed CQ (Sebastian Audit F7, v0.3.4): wenn gesetzt, sendet der
    # CQ-Loop "CQ <target> <call> <grid>" statt nur "CQ <call> <grid>".
    # Standard-Targets: DX (nur DX-Stationen), EU/NA/SA/AS/AF/OC (Kontinent),
    # POTA/SOTA (Park-Activator), TEST (Contest). Leer = klassischer CQ.
    # WSJT-X-Spec erlaubt 1-4 alphanumerische Zeichen.
    cq_directed: str = Field(default="", max_length=4, pattern=r"^[A-Z0-9]*$")

    @field_validator("autopilot_allowed_bands", mode="after")
    @classmethod
    def _normalize_autopilot_bands(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for raw in v or []:
            name = (raw or "").strip()
            if name and name not in out:
                out.append(name)
        return out

    @field_validator("autopilot_allowed_modes", mode="after")
    @classmethod
    def _dedupe_autopilot_modes(cls, v: list[Literal["FT8", "FT4"]]) -> list[Literal["FT8", "FT4"]]:
        out: list[Literal["FT8", "FT4"]] = []
        for mode in v or []:
            if mode not in out:
                out.append(mode)
        return out
    # v0.6.0 Anti-WSJT-X-Audit Phase B: Decoder-Mode-Wahl.
    #   "standard" = osr=2/2, LDPC=25 (schnellste)
    #   "deep"     = osr=4/4, LDPC=50 (JTDX-Deep-Aequivalent, mehr Schwach-
    #                 Signal-Decodes)
    #   "multi"    = Pass1 standard + Pass2 deep, dedupe
    #   "extreme"  = Subtract-and-Rerun + Hint-Pass, JTDX-Niveau
    # CPU-adaptive: bei 3+ Late-Slots in Folge faellt der Pipeline-
    # Watchdog automatisch auf "standard" zurueck (pipeline.py).
    #
    # Gemessen 2026-07-30 auf Raspberry Pi 4B Rev 1.5 (4 Kerne), 38 Slots
    # aus vendor/ft8_lib/test/wav/20m_busy (volles Band, 18-20 Decodes je
    # Slot), Controller lief nebenher:
    #   standard  p50 136 ms | max  174 ms  (1.2 % des 15-s-Slots)
    #   extreme   p50 1766 ms | max 1868 ms (12.5 % des 15-s-Slots)
    #   Faktor 13x CPU fuer +10.6 % Decodes; 0 Late-Slots; 42 C, kein Throttling.
    # Die frueher hier notierten "~3x" und "Pi 5 empfohlen" waren geschaetzt
    # und sind damit widerlegt: der Faktor ist deutlich groesser, der
    # Absolutwert aber so klein, dass auch ein Pi 4B ueber 13 s Reserve je
    # Slot behaelt. Default "extreme" ist daher auch auf Pi 4 tragfaehig.
    decoder_mode: Literal["standard", "deep", "multi", "extreme"] = "extreme"
    # Auto-Notch fuer lokale QRM-Linien (v0.7.0). Ab Werk AUS seit
    # 2026-11-14 (Sebastian): Die fruehere Begruendung fuer "an" ("bei
    # sauberer Umgebung findet der Detektor keine Peaks") stimmt nicht. Er
    # sieht sich nur die letzten 4 s des Slots an und haelt die Toene einer
    # Station, die zweimal auf derselben Frequenz ruft, fuer einen
    # Dauertraeger. Simulation ohne jeden Stoertraeger: Kerben in 113 von
    # 120 Slots, 345 von 367 auf FT8-Signalen, 4,4 % weniger Decodes und
    # zwar die lauten. Live am MK2: 875 Neuberechnungen in 24 h mit Kerben
    # bei 1200 bis 1260 Hz, der Breite eines FT8-Signals. Wer wirklich einen
    # Dauertraeger im Passband hat, schaltet ihn ein; ein brauchbarer
    # Detektor muesste ueber ganze Slots mitteln und nur Linien nehmen, die
    # auch in der Sendepause (13,5 bis 15 s) stehen.
    auto_notch_enabled: bool = False
    # VERALTET, wirkungslos: CQ_CALLING sendet an jeder paritaetspassenden
    # Slot-Grenze, das Intervall ergibt sich daraus (30 s bei FT8). Bleibt
    # wegen extra="forbid" im Modell, ist aber aus der Oberflaeche entfernt.
    auto_cq_interval_s: int = Field(default=30, ge=15, le=300)
    max_ptt_s: int = Field(default=18, ge=15, le=60)
    # 0 = aus. Sebastian 2026-09-09: "das nervt doch besonders wenns
    # Absicht ist" — wer CQ ruft, weiss dass er CQ ruft; dass niemand
    # antwortet ist Funkbetrieb, kein Defekt. Der echte Defektfall
    # (gar keine Decodes mehr) hat mit dem Funkstille-Watchdog einen
    # eigenen Alarm. Frueher ge=1 — dadurch liess sich der Wert gar
    # nicht auf 0 setzen, obwohl der Orchestrator 0 als "aus" prueft.
    cq_idle_timeout_min: int = Field(default=0, ge=0)
    swr_max: float = Field(default=2.0, ge=1.0, le=5.0)
    # Ab wann gilt die CAT-Verbindung als weg und TX wird gesperrt
    # (rig_link_guard). Der Poll laeuft jede Sekunde, 60 s sind also rund
    # 60 verpasste Runden — kurze Aussetzer beim rigctld-Neustart oder
    # USB-Re-Enumeration fallen bewusst nicht darunter, weil der Lock
    # sticky ist und quittiert werden muss.
    rig_link_max_age_s: float = Field(default=60.0, ge=15.0, le=600.0)
    # Akku-Guard (battery_guard). 0 = aus. Erst nach einer Live-Messung
    # am IC-705 setzen (rig.battery_v im Status): der frueher fest
    # verdrahtete Wert 12,0 V passte nicht zum 7,4-V-Akku und haette beim
    # ersten TX am Akku sticky gesperrt. Der IC-7300 liefert kein VOLTSEN,
    # dort ist der Guard ohnehin inert.
    battery_min_v: float = Field(default=0.0, ge=0.0, le=60.0)
    # Dial-Guard: wie weit die Rig-Frequenz von einem konfigurierten
    # FT8-/FT4-Dial abweichen darf, bevor TX gesperrt wird. 500 Hz
    # decken Anzeige-Rundung und CAT-Latenz; ein bewusster VFO-Dreh von
    # 1 kHz verlaesst das FT8-Segment bereits.
    dial_tolerance_hz: int = Field(default=500, ge=100, le=5000)
    # TX-Latenz-Watchdog (Audit 2026-09-06 B1): Zeit vom Slot-Tick bis zum
    # Sendestart. Der Decoder laeuft VOR der TX-Entscheidung im selben
    # Slot; im extreme-Modus auf einem Pi 4 kann das 2-3 s kosten, und die
    # Partner-Decoder suchen nur ±2,5 s um die Slot-Grenze. Drei TX in
    # Folge ueber diesem Wert -> Decoder auf "standard" + ntfy. Der
    # bestehende Late-Slot-Fallback greift erst bei 80 % Slot-Laenge (12 s)
    # und schuetzt vor Slot-Ueberlauf, nicht vor spaetem TX.
    tx_latency_max_s: float = Field(default=1.5, ge=0.5, le=5.0)
    # Zweistufiger Decoder (2026-09-06): Stufe 1 = schneller Standard-Pass,
    # entscheidet ueber TX (0,3-0,5 s auf dem Pi 4B); Stufe 2 = der teure
    # Rest des gewaehlten decoder_mode (deep/subtract/hint) laeuft nebenher
    # und liefert zusaetzliche Decodes nach. So passt "extreme" auch auf
    # den Pi 4B, ohne dass der Sendestart 2,8 s nach der Slot-Grenze liegt.
    decoder_late_pass: bool = True
    # LDPC-Iterationsfaktor (Prozent) NUR fuer Stufe 2. Sie hat auf dem Pi 4B
    # rund 12 s Budget und braucht ~2 s — mehr Iterationen holen marginale
    # Decodes, ohne den Sendestart zu beruehren. 100 = wie Stufe 1.
    decoder_late_ldpc_pct: int = Field(default=150, ge=100, le=500)
    # 2026-09-08 Stufe 3: WSJT-X' jt9 (Paket wsjtx) als Unterprozess neben
    # Stufe 2. Tiefe 2 = 6 s am Pi 4B, 97,5 % der WSJT-X-Decodes; Tiefe 3 waere
    # 11-17 s und passt nicht in den Slot. Auto-aus ohne installiertes jt9.
    # 2026-09-11 — Vorab-Decode. Der Decoder laeuft sonst erst an der
    # Slot-Grenze und braucht 0,5-1,0 s; die Sendung geht dadurch rund
    # eine Sekunde nach der Grenze raus, waehrend die Stationen, die wir
    # hoeren, im Mittel bei +0,12 s liegen. FT8-Signale sind nach 12,64 s
    # zu Ende — ab dann ist alles da, was ein puenktlicher Sender
    # geschickt hat. Faengt der Decode schon vor der Grenze an, steht die
    # Sendeentscheidung rechtzeitig.
    #
    # Preis: Stationen mit groesserem Zeitversatz als
    # (lead_s - 0,15 s Audio-Latenz) sind im Vorab-Durchgang noch nicht
    # vollstaendig und fallen dort heraus. Sie kommen weiterhin im
    # reguleren Durchgang ins Log, nur nicht mehr in die Sendeentscheidung.
    decoder_pre_decode: bool = False
    decoder_pre_decode_lead_s: float = Field(default=1.3, ge=0.3, le=2.5)
    # Slotweise abwechseln, um den Nutzen zu messen statt ihn zu glauben.
    decoder_pre_decode_ab: bool = False
    decoder_jt9: bool = True
    decoder_jt9_depth: int = Field(default=2, ge=1, le=3)
    # Tiefe 3, wenn wir im naechsten Slot senden (QSO/CQ): 30 s Zeitfenster
    decoder_jt9_boost_in_qso: bool = True
    # FT4 ueber jt9 (-5) — Freigabe nach Messung am Pi
    # FT4 ueber jt9 (-5): gemessen 2026-09-08 auf synthetischen 7,5-s-Slots, 5/5
    # Decodes in 0,1 s (x86); jt9 will genau 7,5 s Audio, nicht 15 s.
    decoder_jt9_ft4: bool = True
    # AP (a-priori: eigener Call/Grid, Partner) an jt9 durchreichen; -X-Flags
    # gemessen 2026-09-08 (synthetisch, x86): -X 1 mit -c/-x holt an der Grenze
    # Antworten an uns, die sonst keiner findet; -X 2/3/7 nichts. Unsichere
    # AP-Decodes ("?") werden verworfen. Nur mit Partner (-x) wirksam.
    decoder_jt9_ap: bool = True
    decoder_jt9_ap_flags: int = Field(default=1, ge=0, le=63)
    # Hard-Cap: darueber sperrt der alc_guard TX (sticky, Operator muss
    # quittieren). 50 liegt bewusst ueber alc_safety_threshold=40 — erst
    # wenn der automatische Gain-Watchdog es NICHT mehr einfaengt, greift
    # der harte Lock. 0 heisst "Guard aus" (siehe alc_guard); das war bis
    # 2026-07-30 der Default und steht so in Bestandsconfigs.
    alc_max: int = Field(default=50, ge=0, le=100)
    # Vorwarn-Stufen: ntfy-Push wenn überschritten, aber TX läuft weiter.
    # Erst beim Erreichen von swr_max/alc_max (Hard-Cap) lockt der Guard.
    # Zweck: dem Operator Zeit geben gegenzulenken bevor TX gesperrt wird.
    # swr_warn realistisch für Multibander-EFHW-Antennen: die sitzen
    # typisch bei 1.3-1.6 ohne dass irgendwas kaputt ist. Default 1.7
    # triggert erst wenn's wirklich ungewöhnlich wird (Antennen-Drift,
    # Vereisung, Steckerverbinder lose). Wer eine resonante Mono-Band-
    # Antenne hat darf das gerne auf 1.3 runterstellen.
    swr_warn: float = Field(default=1.7, ge=1.0, le=5.0)
    # alc_warn=30 liegt zwischen "alles ok" (=0 bis 25, ALC-Target-Window)
    # und "TX-Lock droht" (=50, alc_max). Der ALC-Closed-Loop dreht in
    # diesem Bereich schon selbst nach unten, der Warn-Push ist nur
    # zusätzliche Sichtbarkeit falls der Loop nicht schnell genug ist.
    alc_warn: int = Field(default=30, ge=0, le=100)
    # Veraltet: wurde nie irgendwo gelesen. Erbe einer früheren
    # Design-Iteration. Bleibt im Schema als Optional damit alte
    # YAMLs nicht durchfallen, neuer Code ignoriert ihn.
    # VERALTET, nie implementiert und nie in der Oberflaeche. Bleibt wegen
    # extra="forbid" im Modell.
    answer_only_my_call: bool | None = None
    # ALC closed-loop: starting audio amplitude (0.0..1.0) for TX synth.
    # The orchestrator continuously trims this based on observed ALC
    # readings during TX — kept in config so we boot near the same gain
    # we landed on at shutdown. Architecture §6.x ALC closed-loop.
    audio_gain: float = Field(default=0.9, ge=0.05, le=1.0)
    # VERALTET seit 2026-05-22, wirkungslos. Das Fenster [low, high] gehoerte
    # zum Bang-Bang-Regler, den der PI-Regler mit Sollwert *alc_target_pct*
    # abgeloest hat. Die Felder bleiben nur, weil bestehende config.yaml sie
    # gesetzt haben und AppConfig mit extra="forbid" laeuft — ein Entfernen
    # liesse die Station beim Start scheitern. Aus der Oberflaeche sind sie
    # am 2026-09-11 entfernt worden, damit niemand mehr daran dreht.
    alc_target_low: int = Field(default=5, ge=0, le=100)
    alc_target_high: int = Field(default=25, ge=0, le=100)
    # PI-Regler-Parameter (ALC → audio_gain, mit pwr_meter-Fallback).
    # Sebastian und Claude haben am 2026-05-22 den Bang-Bang-Regler
    # auf ALC durch einen PI ersetzt. Zuerst war pwr_meter als PV
    # gewaehlt, weil ALC mehrdeutig schien (peak=0% sweet-spot vs
    # underdrive). Live-Messung zeigte aber: bei diesem Rig/Antennen-
    # Setup bewegt sich pwr_meter im Sweet-Spot-Bereich (gain 0.25 ..
    # 0.35) nur 0.43..0.45 → Streckenverstaerkung ~0.5. ALC im selben
    # Bereich wandert von 3 % auf 35 % → Verstaerkung ~3.2, sechsmal
    # empfindlicher und monoton. ALC ist regelungstechnisch der bessere
    # Sensor — wir reglen jetzt auf alc_target_pct mit Setpoint mittig
    # im Soll-Fenster [low, high]. Bei alc_peak == 0 schaltet der
    # Regler in den PWR-Fallback (Underdrive-Erkennung via pwr_meter).
    #
    # alc_target_pct: Sollwert fuer den ALC-Hauptregler. Default 15
    # liegt mittig in [5, 25] und entspricht "leicht moduliert, gut
    # gehoerter Pegel, weit weg von Splatter".
    alc_target_pct: int = Field(default=15, ge=5, le=30)
    # alc_deadband_pct: ±-Fenster um den Sollwert in dem KEIN Update
    # ausgeloest wird. Default 5 → System bleibt still wenn ALC in
    # [10, 20] liegt, was bei FT8 voellig akzeptabel ist.
    alc_deadband_pct: int = Field(default=5, ge=1, le=20)
    # Wenn ALC == 0 ist die Frage: Sweet-Spot oder Underdrive? Wir
    # benutzen pwr_meter zur Disambiguation. Wenn pwr_meter >=
    # pwr_target_ratio * pwr_norm, dann ist's Sweet-Spot (kein Update);
    # wenn drunter, dann Underdrive (PWR-Regime, gain hoch).
    # Default 0.80 = 80 % rated power als Underdrive-Schwelle: drunter
    # sind wir definitiv noch nicht am Arbeitspunkt.
    pwr_target_ratio: float = Field(default=0.80, ge=0.5, le=0.95)
    # PI-Verstaerkungen (ALC-Regime: error ≈ alc_target/100 − alc_peak/100,
    # also Werte zwischen -0.4 und +0.15). Kp=0.2 ergibt bei error +0.15
    # einen Up-Step von Δu=0.03 (3 % gain). Ki=0.02 baut den I-Anteil
    # langsam auf damit stationaer keine groesseren Sprunge entstehen.
    gain_loop_kp: float = Field(default=0.2, ge=0.0, le=2.0)
    gain_loop_ki: float = Field(default=0.02, ge=0.0, le=1.0)
    # Safety-Overlay (unabhaengig vom PI): ALC-Watchdog. Wenn der
    # Burst-Peak diese Schwelle ueberschreitet, Notabschaltung:
    # gain ×= alc_safety_factor, Integrator reset. Tritt bei
    # Stoerungen (SWR-Spike, Setting-Sprung am Rig) ein und bringt
    # uns sofort aus der Splatter-Zone raus.
    alc_safety_threshold: int = Field(default=40, ge=10, le=80)
    alc_safety_factor: float = Field(default=0.7, ge=0.3, le=0.95)
    # Cooldown nach einem abgeschlossenen QSO. Der Hunting-Picker
    # überspringt Stationen innerhalb dieses Fensters — Beispiel:
    # 30 min Default heißt "selbe Station nicht im selben CQ-Run drei
    # mal anrufen, gleicher Op darf aber morgen wieder dran". 0 = aus.
    # 2026-09-11 von 30 auf 360 Minuten. Der Schluessel ist (Call, Band):
    # Ein anderes Band ist davon nie betroffen, auf demselben will man eine
    # Station im FT8-Betrieb aber nur einmal am Tag arbeiten. Mit 30 Minuten
    # entstanden Doppel-QSOs, sobald eine Station spaeter erneut auftauchte —
    # RC6OD dreimal an einem Vormittag (06:57, 07:26, 08:02), UT7UJ zweimal
    # (07:33, 08:04), jeweils gut eine halbe Stunde auseinander. Sechs Stunden
    # decken den ueblichen Bandverlauf ab und lassen abends bei anderer
    # Ausbreitung trotzdem ein zweites QSO zu.
    qso_cooldown_min: int = Field(default=360, ge=0, le=1440)
    # Wie viele Slots warten wir auf eine Reaktion vom Partner bevor
    # wir abbrechen? FT8 hat 15-s-Slots, also 6 Slots ≈ 90 s. Wir
    # senden in QSO_RESPOND re-tx wenn der Partner nochmal CQ ruft,
    # also entspricht das in der Praxis bis zu 3 Wiederholungen
    # unserer Grid-Antwort. Höher = geduldiger, niedriger = aggressiver
    # zum nächsten Op.
    qso_max_stale_slots: int = Field(default=6, ge=2, le=20)
    # Re-Send-Limit fuer "repeated CQ": wenn die Partnerstation N-mal
    # ihre CQ wiederholt waehrend wir antworten, ist sie uns offensicht-
    # lich nicht zu hoeren. Statt unendlich nachzusenden bailen wir nach
    # max_cq_resends und setzen den Call in den Failed-Cooldown.
    # Sebastian sah 2026-05-22: SV9TLU ignorierte uns 12x in 2h, jeder
    # Versuch verschwendete 15s Sendezeit (= 3 min Total).
    # 2026-09-08 aus der Pick-Telemetrie: 0 Wiederholungen 7 %, 1 -> 10 %, 2+ -> 5 %
    # Vollendung. Die zweite Wiederholung bringt nichts, kostet einen Burst.
    qso_max_cq_resends: int = Field(default=1, ge=0, le=10)
    # Wie oft duerfen wir unsere R-Report wiederholen wenn der Partner
    # statt RR73 nochmal seinen Report schickt (= er hat unsere R-Report
    # nicht decodiert). WSJT-X-Verhalten: 1× resend ist Default.
    # Sebastian 2026-05-24 nach UN7JO-QSO-Verlust auf 15m.
    qso_max_report_resends: int = Field(default=1, ge=0, le=3)
    # Failed-Attempt-Cooldown: wenn ein QSO-Versuch erfolglos endet
    # (timeout / picked-other / re-send-limit erreicht), wird der
    # Partnercall fuer diese Zeit (in Minuten) vom Hunting-Picker
    # uebersprungen. So vermeidet der Loop dass dieselbe Station im
    # naechsten Slot direkt wieder angerufen wird, wenn sie weiter CQ
    # ruft aber uns nicht hoert. 0 = aus.
    qso_failed_cooldown_min: int = Field(default=15, ge=0, le=120)
    qso_failed_cooldown_went_silent_multiplier: float = Field(
        default=2.0, ge=1.0, le=6.0,
    )
    qso_failed_cooldown_repeat_multiplier: float = Field(
        default=1.7, ge=1.0, le=4.0,
    )
    qso_failed_cooldown_max_min: int = Field(default=60, ge=1, le=240)
    # Zuschlag auf qso_max_report_resends, wenn das Signal stark genug ist
    # (Schwellen darunter). ACHTUNG: Die Summe aus beiden wird in
    # _effective_report_resend_limit hart auf 3 gedeckelt. Wer hier 2 setzt
    # und oben schon 3 stehen hat, bekommt trotzdem 3 — der Zuschlag ist
    # dann wirkungslos, ohne dass irgendetwas davon berichtet.
    qso_report_extra_resends: int = Field(default=1, ge=0, le=2)
    qso_report_extra_resend_snr_db: int = Field(default=-12, ge=-30, le=20)
    qso_report_extra_resend_psk_snr_db: int = Field(default=-10, ge=-30, le=20)
    # SNR-Floor fuer den Hunting-Picker: Stationen die mit einem Decode-
    # SNR unter diesem Schwellwert (in dB) ankommen werden uebersprungen.
    # Hintergrund (Sebastian 2026-05-22): die historische QSO-DB zeigt
    # rst_rcvd-Median -10 dB und 90%-Perzentil ~-18 dB — Stationen die
    # uns mit -22 dB oder schlechter empfangen, koennen wir wahrschein-
    # lich nicht erreichen (Reichweite ist asymmetrisch wenn das andere
    # Ende mit weniger Power oder schlechterer Antenne arbeitet, aber
    # selbst bei symmetrischer Reichweite ist -22 dB unser eigenes
    # Decode-Limit). Default -22 = nur die schwaechsten paar Prozent
    # filtern; -100 = Filter praktisch aus.
    hunt_snr_floor_db: int = Field(default=-22, ge=-30, le=0)
    hunt_profile: Literal["balanced", "rate", "dx"] = "balanced"
    hunt_sole_min_snr_db: int = Field(default=-16, ge=-30, le=0)
    # 2026-09-11 — Der Alleingang an ein weit entferntes Ziel ist der
    # teuerste Leerlauf im Betrieb. Gemessen ueber zwei Tage Hunting
    # (246 eigene Anrufe): Der Tier "sole" liefert unter 2000 km 27,3 %
    # Abschluss, ueber 4000 km noch 2,0 % — 49 Anrufe, ein QSO, 69 Minuten
    # Sendezeit. Bei vergleichbar ruhigem Band (hoechstens fuenf Decodes im
    # Slot) sind es 0 von 32; die Bandbedingung erklaert es also nicht.
    # Greift das Gate, uebernimmt der CQ-Fallback den Slot.
    hunt_sole_dx_gate: bool = False
    hunt_sole_dx_km: int = Field(default=4000, ge=1000, le=20000)
    # Slotweise gewuerfelt, um den Nutzen zu messen statt ihn zu glauben.
    hunt_sole_dx_ab: bool = False
    hunt_sole_min_psk_snr_db: int = Field(default=-10, ge=-30, le=20)
    hunt_strict_min_snr_db: int = Field(default=-14, ge=-30, le=0)
    hunt_strict_min_psk_snr_db: int = Field(default=-10, ge=-30, le=20)
    hunt_poor_run_window: int = Field(default=20, ge=5, le=100)
    hunt_poor_run_min_successes: int = Field(default=2, ge=0, le=20)
    hunt_poor_run_strict_min: int = Field(default=10, ge=0, le=120)
    # Audio-Frequenz-Filter: Stationen die mit Decode-Frequenz ausserhalb
    # des sicheren Rig-Bandpass-Bereichs ankommen werden uebersprungen.
    # Beim IC-7300 (PKTUSB) ist der Audio-Bandpass typisch 300..2700 Hz —
    # unterhalb 300 Hz und oberhalb 2700 Hz wird das Sendesignal stark
    # gedaempft. Sebastian sah 2026-05-22: ein Reply auf 262 Hz produzierte
    # so wenig Output (Audio im Sperrbereich) dass der PI im PWR-Regime
    # gain hochkurbelte → bei 0.44 kam genug durch dass ALC auf 54 %
    # einschlug, Watchdog cuttete. Mit Filter wird die Station gar nicht
    # erst angerufen.
    hunt_audio_freq_min_hz: int = Field(default=400, ge=100, le=1500)
    hunt_audio_freq_max_hz: int = Field(default=2600, ge=1500, le=3000)
    # CQ-TX-Slot-Parity: in welcher Slot-Haelfte (even=00/30s, odd=15/45s)
    # senden wir CQ — der andere Slot bleibt frei zum Empfang von Antworten.
    # Sebastian sah 2026-05-23 dass ohne diese Begrenzung CQ in JEDEM
    # Slot gesendet wurde → kein RX-Pfad → 34 min Funkstille mit
    # 0 Decodes obwohl der Decoder lief.
    # WSJT-X-Konvention: CQ-Rufer in "even" (00, 30), Antworter in "odd".
    # Default "even" passt fuer Deutschland und 99 % der Setups.
    cq_tx_slot_parity: Literal["even", "odd"] = "even"
    # PWR-Regime Rate-Limiter: maximale Stellgroessen-Aenderung pro Burst
    # im Underdrive-Regime. Verhindert dass eine Mini-Sequenz von Bursts
    # mit niedrigem pwr_meter (z.B. wegen Audio-Bandpass-Effekten oder
    # SWR-Spike) zu einem schnellen gain-Hochlauf fuehrt der dann beim
    # naechsten Burst in ALC-Overshoot resultiert. Default 0.03 = 3 %
    # Maximum-Gain-Bewegung pro Burst → Watchdog hat 5+ Slots Zeit zu
    # greifen bevor gain einen problematischen Wert erreicht.
    pwr_regime_max_delta: float = Field(default=0.03, ge=0.01, le=0.2)
    # Welcher Modus nach Service-Restart aktiv ist. "off" = beide aus,
    # "hunt" = Antworten/Hunting, "cq" = aktiv CQ rufen, "cq+hunt" = beides.
    # Wird vom Orchestrator beim toggle automatisch aktualisiert damit der Pi
    # nach einem Strom-Wackler weitermacht wo er aufgehört hat.
    #
    # 2026-09-09: "cq+hunt" ergaenzt. auto_cq und auto_answer sind zwei
    # unabhaengige Schalter, teilten sich aber dieses eine Feld — wer erst
    # CQ startete und dann Hunting einschaltete, hatte am Ende "hunt"
    # stehen und verlor das CQ beim naechsten Start (und umgekehrt).
    # Aufgefallen nach dem Multicore-Update: die Station kam in CQ hoch,
    # aber ohne Hunting, also ohne Picker, Tail-Ending und CQ-Fallback.
    # Der Wert wird jetzt aus dem tatsaechlichen Zustand beider Schalter
    # abgeleitet (Orchestrator._boot_mode_from_state).
    boot_mode: Literal["off", "cq", "hunt", "cq+hunt"] = "off"
    # Hunting-Filter (greifen wenn auto_answer aktiv ist):
    # * skip_worked: ignoriere alle Calls die schon je in der QSO-Tabelle stehen
    # * dxcc_only: ignoriere alle CQ-Rufer aus Ländern die wir schon haben
    # Beide sind exklusiv konfigurierbar; dxcc_only ist die strengere Variante
    # (Award-Hunter-Modus).
    hunt_skip_worked: bool = False
    hunt_dxcc_only: bool = False
    # 2026-09-06: gerichtete CQs respektieren ("CQ NA", "CQ JA", "CQ DX" von
    # Stationen des eigenen Kontinents) — die erwarten uns nicht, antworten
    # nicht, und wir verbrennen Slots bis zum Bail.
    hunt_respect_directed_cq: bool = True
    # 2026-09-06: Antwort auf der ruhigsten Audio-Frequenz statt exakt auf
    # der des CQ-Rufers (dort sammeln sich die anderen Anrufer).
    # 2026-09-17 ENTSCHIEDEN, Default jetzt False: Der A/B (seit 07.09.) zeigte
    # das Gegenteil der Annahme — ueber 14 Tage schloss die Rufer-Frequenz zu
    # 19,5 % ab (n = 1104), der ruhige Bin zu 15,4 % (n = 1057); nach SNR
    # geschichtet OR 1,31, p = 0,019. Siehe analyse/messplan.py.
    hunt_reply_quiet_freq: bool = False
    # 2026-09-17: Stationen am Rand des Audio-Fensters auf einem ruhigen Bin
    # anrufen, statt sie wegzufiltern. War bis dahin an hunt_reply_quiet_freq
    # und hunt_reply_ab_test gekoppelt — beide aus haette das Ausweichen
    # stillschweigend abgeschaltet (138 Anrufe in 14 Tagen, 18 % Abschluss).
    hunt_reply_edge_dodge: bool = True
    # 2026-09-18: Funde der jt9-Stufe nicht als neue Anrufziele nehmen.
    # Sie kommen rund 5 s nach Slotbeginn; 50 Anrufe an solche Ziele
    # brachten kein QSO (schnelle Ziele: 27 von 170, z = -3,0), und jeder
    # spaete Pick liess einen laufenden Burst ausfallen. In laufenden QSOs
    # bleibt jt9 wirksam — dort empfing es in 6 von 27 QSOs einen Schritt,
    # den die schnelle Stufe nicht hatte.
    hunt_skip_late_finds: bool = True
    # 2026-09-07 Hunting-Strategie aus der Pick-Telemetrie (381 Picks, 7 %):
    # Ziele unter -13 dB kamen zu 3 % zurueck, -13..-8 zu 12 %. Schwache
    # Ziele nur noch, wenn PSK Reporter sagt, dass sie uns hoeren; sonst
    # nach N leeren Slots selbst CQ rufen, bis wieder ein Rufer da ist.
    hunt_weak_snr_db: int = Field(default=-13, ge=-30, le=0)
    # 2026-09-21 WIDERLEGT, Default jetzt False: A/B ueber 14 Tage 165 QSOs
    # mit gegen 163 ohne Filter (z = -0,12), und die 83 Ziele, die er im
    # Schattenprotokoll verworfen haette, schlossen zu 16,9 % ab gegen 16,0 %
    # ohne Gate. Der alte Beleg war eine Quote je Anruf ohne Vergleichsgruppe
    # und mass mit, dass schwache Ziele meist alternativlos sind (813-mal gab
    # der Filter selbst nach). Siehe analyse/regelregister.py.
    hunt_weak_requires_psk: bool = False
    # A/B ab 2026-09-14, beendet am 2026-09-21: Der Filter lief nur in jedem
    # zweiten Zeitblock. Zielgroesse war NICHT die Abschlussquote — die steigt
    # zwangslaeufig, wenn man weniger anruft —, sondern die Zahl der QSOs je
    # Arm. Beide Arme bekamen gleich viele 15-Minuten-Bloecke.
    hunt_weak_requires_psk_ab: bool = False
    # Permanenter Kontrollarm (seit 2026-09-14): Zeitanteil der Bloecke,
    # in denen die "lohnt sich das?"-Gates nicht laufen. Der Massstab
    # fuer jede Filterregel — QSOs je Stunde Regel gegen Kontrolle.
    # 0 schaltet ab. Ueber 0.5 waere die Regel selbst die Ausnahme.
    # Kampagne 15.-21.09. auf 0,3: Regel 2,15 QSOs/Std (113 h) gegen Kontrolle
    # 2,22 (42 h), z = -0,2 — die Gates bringen zusammen nichts und kosten
    # nichts. Seit 21.09. wieder 0,1 im Dauerbetrieb; die Belege fuer die
    # einzelnen Gates kommen aus dem Schattenprotokoll.
    hunt_kontrollarm_anteil: float = Field(default=0.1, ge=0.0, le=0.5)
    # Erwartungswert-Modell (v0.150.0) als A/B gegen die Kette: P(Erfolg)
    # x Wert je Kandidat gegen den CQ-Ertrag statt der sieben Lohnt-sich-
    # Gates.
    #
    # ABGESCHALTET seit 2026-09-15 nach zwei Tagen Messung. Es verlor
    # deutlich: 1,82 QSOs je Stunde gegen 2,66 im Regelarm. Auch fair
    # gemessen, also mit dem Wert der Ziele gewichtet, liegt es hinten
    # (2,28 gegen 3,16 Wert je Stunde) — der Einwand, die Zielgroesse
    # benachteilige ein Modell, das absichtlich Wert ueber Anzahl stellt,
    # traegt also nicht.
    #
    # Der Grund steht im Kandidatenprotokoll: Es rief zwanzigmal Ziele mit
    # dreifachem Wert an, deren mittlere Erfolgschance bei 9,5 % lag. Ein
    # einziges QSO kam zustande. Der Wertfaktor hebt unwahrscheinliche
    # Ziele ueber wahrscheinliche, und das kostet mehr als es einbringt.
    #
    # Das Modell selbst bleibt im Code: Die Wahrscheinlichkeitstabelle ist
    # inzwischen sauber kalibriert (10-20 % vorhergesagt, 15 % eingetreten)
    # und damit auch fuer anderes brauchbar. Wer es erneut versuchen will,
    # sollte zuerst die Wertfaktoren deutlich senken.
    hunt_erwartungswert_ab: bool = False
    # Ertrag je CQ-Ruf (QSO je 30-s-Ruf), solange das Zeitprotokoll noch
    # keine 100 Rufe hat. Setzung, keine Messung: 1,5 % je Ruf entspricht
    # 4,5 % je 90-s-Anruf — die Groessenordnung, ab der die Kette heute
    # verwirft. Danach gilt der gemessene Wert.
    hunt_ew_p_cq_default: float = Field(default=0.015, ge=0.0, le=0.5)
    hunt_ew_anruf_s: float = Field(default=90.0, ge=15.0, le=600.0)
    # Wert eines Ziels gegenueber Routine (1,0) — Praeferenz, keine Messung.
    # Es zaehlt der hoechste zutreffende Faktor.
    hunt_ew_wert_new_dxcc: float = Field(default=3.0, ge=1.0, le=20.0)
    hunt_ew_wert_new_dxcc_band: float = Field(default=1.5, ge=1.0, le=20.0)
    hunt_ew_wert_new_grid: float = Field(default=1.3, ge=1.0, le=20.0)
    hunt_ew_wert_watchlist: float = Field(default=5.0, ge=1.0, le=20.0)
    hunt_ew_wert_rarity: float = Field(default=2.0, ge=1.0, le=20.0)
    hunt_cq_fallback: bool = True
    hunt_cq_fallback_after_slots: int = Field(default=2, ge=1, le=20)
    # Deckel: nach so vielen unbeantworteten Fallback-CQs Pause (Minuten),
    # damit ein totes Band nicht endlos angerufen wird.
    hunt_cq_fallback_max_cqs: int = Field(default=20, ge=2, le=200)
    hunt_cq_fallback_pause_min: int = Field(default=10, ge=1, le=120)
    # 2026-09-08: Pause verdoppelt sich je Runde ohne Antwort (nachts 83 Starts,
    # 0 QSOs), Deckel; jede Antwort setzt zurueck.
    hunt_cq_fallback_pause_max_min: int = Field(default=60, ge=1, le=600)
    # 2026-09-08: Kontinent-Gate — Ziele aus Kontinenten mit Vollendungsquote
    # unter hunt_continent_gate_pct (eigene Telemetrie, >= 20 Picks) nur mit
    # PSK-Bestaetigung. Am 8.9.: EU 18 %, AS 7 %, NA 3 %.
    hunt_continent_gate: bool = True
    hunt_continent_gate_pct: float = Field(default=5.0, ge=0.0, le=100.0)
    # 2026-09-12: Stunden-Tier aus der Anruf-Telemetrie statt aus der
    # QSO-Tabelle (Zelle Kontinent x UTC-Stunde).
    #
    # A/B beendet am 2026-09-14, Ergebnis unentschieden: nach Ausgleich
    # ueber die Stunden 19,6 % gegen 19,3 % bei 184 bzw. 218 Anrufen. Fuer
    # einen Nachweis dieses Abstands braeuchte es rund 67.000 Anrufe je
    # Arm. Grund fuer den Gleichstand steht in der Telemetrie: Von 607
    # Anrufen entschied der Stunden-Tier neun, in 488 Faellen gab es
    # ueberhaupt nur einen Kandidaten.
    #
    # Behalten wird trotzdem die neue Quelle — nicht weil sie besser
    # misst, sondern weil die alte zirkulaer ist: Sie zaehlt, wann wir
    # QSOs *hatten*, also genau das, was der Tier vorhersagen soll.
    hunt_zellen_prior: bool = True
    hunt_zellen_prior_ab: bool = False
    # A/B: Antwort abwechselnd auf ruhigem Bin / auf der Rufer-Frequenz;
    # pick_attempt.reply_kind haelt fest, was gewonnen hat.
    # 2026-09-17 entschieden (Rufer-Frequenz), Default aus.
    hunt_reply_ab_test: bool = False
    # v0.10.0 Hunt-Priority-Tiers (Sebastian-Wunsch):
    # Mehrstufige Priorisierung beim Picker statt nur "DXCC zuerst, dann SNR".
    # Reihenfolge der Liste = Reihenfolge der Tiers (top-priority zuerst).
    # Mögliche Tier-Namen siehe statemachine.machine.HUNT_TIERS — beliebige
    # Permutation erlaubt. Unbekannte Namen werden im Picker ignoriert
    # (defensiv — wenn jemand einen Tier-Namen tippt, kracht's nicht).
    # Default-Reihenfolge ist Sebastian's "was am meisten Sinn macht"-Vote.
    hunt_priority: list[str] = Field(
        default_factory=lambda: [
            "not_bad_reputation",  # v0.15.0 — Soft-Blacklist (filter)
            "not_his_tx_slot",     # v0.15.0 — Slot-Parity-Awareness (filter)
            "watchlist",           # 2026-11-18 — Watchlist vor allen Award-Tiers
            "not_in_pileup",       # v0.19.0 — Pile-Up-Avoidance (filter)
            "marine_psk",        # Marinefunker + PSK sagt "hört uns"
            "marine",            # Marinefunker (auch ohne PSK)
            "new_dxcc_psk",      # neues DXCC + PSK sagt "hört uns"
            "new_dxcc",          # neues DXCC, seit 27.11.2026 nur mit PSK-Beleg
            "grayline",          # v0.14.0 — CQ-Rufer in eigenem Grayline-Fenster
            "band_open",         # v0.14.0 — hamqsl: Band aktuell "Good"
            "active_hour",       # v0.16.0 — DB-History sagt: Continent jetzt aktiv
            "buddy_seen",        # v0.17.0 — Worked auf anderem Band (RX-Pfad bekannt)
            "new_dxcc_band",     # 5BWAS — neues Band für DXCC
            "new_grid",          # neues Maidenhead-Grid (VUCC-Award)
            "new_grid_band",     # neues Grid auf diesem Band (VUCC-Band)
            "not_worked",        # nie gearbeitet überhaupt
            "dxcc_rarity",       # rare DXCC-Bonus
            # v0.65.3 — psk_heard_us ZURÜCKGESTUFT (der v0.65.1-Uprank war
            # widerlegt: als Entscheider nur 2,6% Completion bei n=78, klar
            # unter der sole-Baseline 8% im selben Fenster). Das BINÄRE "hat uns
            # gehört"-Flag taugt als Picker-Signal wenig — der graduelle
            # psk_snr-Wert ist der echte Prädiktor (reine Telemetrie). Steht
            # jetzt unter allen Award-/Propagations-Tiers, knapp vor snr.
            "continent_prior",   # 2026-09-07 — eigene Telemetrie: Kontinent mit ueberdurchschnittlicher Quote
            "lonely_cq",         # 2026-09-06 — Rufer ruft unbeantwortet weiter (kein Pile-Up)
            "psk_heard_us",      # PSK sagt "hört uns" (schwaches Signal)
            "psk_snr",           # gradueller PSK-SNR-Wert (hoeher = besser)
            "snr",               # Haupt-Tie-Breaker — bestes Signal gewinnt
            # v0.65.2 — tail_end_target UNTER snr gezogen (Telemetrie 2026-06:
            # als Entscheider nur ~3% Completion, klar unter Baseline ~8%, und
            # gewann selbst nach dem ersten Runterstufen noch ~28×/18h). Steht
            # jetzt HINTER dem snr-Breaker → bricht faktisch nur Gleichstände
            # bei exakt gleichem SNR, also praktisch neutralisiert ohne das
            # Feature ganz zu killen.
            "tail_end_target",   # v0.11.0 — Station hat gerade QSO beendet
        ]
    )

    @field_validator("hunt_priority", mode="after")
    @classmethod
    def _migrate_missing_tiers(cls, v: list[str]) -> list[str]:
        """Auto-Migration: wenn neue Tier-Namen im Code dazukommen, ergänze
        sie zur User-Liste — sonst sieht Sebastian sie nach Update nicht.

        Sebastian-Feedback v0.10.2: "die Grids fehlen noch" — er hatte
        die alte 9er-Liste in seiner config.yaml, neue Tiers wurden bei
        Pydantic-Load nicht gemerged.

        Strategie: fehlende known-Tiers werden VOR 'snr' eingefügt damit
        der Tie-Breaker unten bleibt. Wenn 'snr' nicht in der Liste ist,
        werden sie ans Ende angehängt. Unbekannte Namen die der User hat
        bleiben drin (defensive forward-compat).
        """
        # Synchron mit statemachine.machine.HUNT_TIERS — der Test
        # test_hunt_tiers_registry_complete erzwingt das.
        known = [
            "not_bad_reputation", "not_his_tx_slot", "watchlist", "not_in_pileup",
            "marine_psk", "marine",
            "new_dxcc_psk", "new_dxcc",
            "grayline", "band_open", "active_hour", "buddy_seen",
            "new_dxcc_band", "new_grid", "new_grid_band", "not_worked",
            "dxcc_rarity", "continent_prior", "lonely_cq", "psk_heard_us", "psk_snr", "snr", "tail_end_target",
        ]
        if not v:
            return list(known)  # leere Liste → komplette Default rein
        existing = list(v)
        # Die Watchlist gehoert nach oben, nicht zu den uebrigen Nachzueglern
        # vor 'snr': direkt hinter die beiden Filter (2026-11-18).
        if "watchlist" not in existing:
            pos = 0
            for filt in ("not_bad_reputation", "not_his_tx_slot"):
                if filt in existing:
                    pos = max(pos, existing.index(filt) + 1)
            existing.insert(pos, "watchlist")
        missing = [t for t in known if t not in existing]
        if not missing:
            return existing
        # Vor 'snr' einfügen falls vorhanden, sonst hinten anhängen
        try:
            snr_idx = existing.index("snr")
            return existing[:snr_idx] + missing + existing[snr_idx:]
        except ValueError:
            return existing + missing

    # v0.19.2 — DXpedition-Push-Verhalten (NG3K-Auto-Import).
    # Manuelle Watchlist-Eintraege (vom User explizit hinzugefuegt)
    # behalten ihren 1h-Throttle. NG3K-Auto-Eintraege haben:
    # - eigenen On/Off-Schalter
    # - Throttle 24h pro Call (statt 1h) — kein Spam-Risiko
    # - Rarity-Gate: nur DXpeditions mit rarity_score >= Schwellwert
    #   pushen. So bleibt Routine-DX wie Galapagos (~30) still in der
    #   Watchlist (Decoder-Hint-Boost trotzdem aktiv), nur echte
    #   rare-Sachen (P5, 3Y, BS7H, ZL9 etc.) loesen Push aus.
    dxped_ng3k_push_enabled: bool = True
    dxped_ng3k_push_min_rarity: int = Field(default=50, ge=0, le=100)

    # v0.11.0 Tail-End-Hunter (Sebastian-Wunsch):
    # Wenn aktiv, markiert die State-Machine bei jedem RR73/RRR/73-Decode
    # den Sender als Tail-End-Candidate (= sein QSO ist beendet, er ist
    # gleich frei wie nach CQ). Picker injiziert dann synthetische CQ-
    # Decodes fuer diese Candidates, wodurch sie vom Tail-End-Tier
    # priorisiert werden koennen. WSJT-X kann das nicht automatisch —
    # etablierte FT8-Praxis von Hand.
    # Default False weil Latenz-sensitiv (Pi 5 empfohlen) und manche
    # Operator das nicht moegen (= "Kapern" eines fremden QSO-Endes).
    tail_end_hunter_enabled: bool = False

    # PSK-Reciprocity-Toggle: wenn aktiv, fetcht der Orchestrator periodisch
    # pskreporter.info um zu wissen welche Stationen uns gerade hören.
    # Die "marine_psk", "new_dxcc_psk" und "psk_heard_us" Tiers brauchen das.
    # Default False — User schaltet aktiv ein wenn er den Pfad nutzen will.
    psk_reciprocity_enabled: bool = False
    # Refresh-Intervall für PSK-Lookup (Sekunden). 10 min ist Server-freundlich.
    psk_reciprocity_refresh_s: int = Field(default=600, ge=120, le=3600)
    # Watchdog: wenn boot_mode != "off" aber state seit X min in IDLE
    # ohne Hunting-Aktivität hängt, schickt der Pi eine ntfy-Push mit
    # Action-Buttons zum Wieder-Aktivieren. 0 = aus.
    mode_watchdog_min: int = Field(default=15, ge=0, le=240)
    # Public-Hostname unter dem der Pi vom Handy via Tailnet erreichbar
    # ist. ntfy-Action-Buttons brauchen eine URL — der Pi muss sie
    # selbst kennen damit er sie ins Action-Header einsetzen kann.
    # Default: "ft8" (Tailnet-MagicDNS-Name). Falls anders einstellen.
    public_hostname: str = "ft8"


# ---------------------------------------------------------------------------
class WifiProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ssid: str
    psk: str | None = None  # None = open WiFi (rare)


class ApFallbackConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ssid: str = "ft8-hotspot"
    # Platzhalter, der nie benutzt wird: Beim Start ersetzt web/app.py ihn
    # durch eine zufaellige Passphrase und speichert sie, und
    # deploy/scripts/render-ap-conf.py lehnt ihn ab. Bis 2026-09-28 sendete
    # der Hotspot tatsaechlich mit dem Platzhalter aus deploy/hostapd/ap.conf.
    psk: str = "changeme-please"


class NetworkConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    wifi_priority: list[WifiProfile] = Field(default_factory=list)
    ap_fallback: ApFallbackConfig = Field(default_factory=ApFallbackConfig)
    fallback_delay_s: int = Field(default=60, ge=10)


# ---------------------------------------------------------------------------
class QrzConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    user: str | None = None
    password: str | None = None
    # Logbook API key — separate from user/password (those are for XML
    # lookup). Generated in QRZ logbook settings. Without it we still do
    # callsign lookups via XML, but can't auto-upload QSOs.
    logbook_api_key: str | None = None
    # When True, the orchestrator drains unuploaded QSOs in the
    # background once connectivity returns. False = local-only.
    logbook_auto_upload: bool = True


class HamQthConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    user: str | None = None
    password: str | None = None


class PskReporterConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    upload_decodes: bool = True
    # v0.23.2 — Kontakt-Email fuer den appcontact-Query-Parameter.
    # pskreporter.info-Policy: "add appcontact=email so I can contact
    # you" — damit der Betreiber bei Last-Problemen erst mailt statt
    # blind zu blocken. Optional; wenn None wird appcontact weggelassen.
    # Liegt nur in der Pi-config.yaml, NICHT im Repo.
    contact_email: str | None = None


class HamQslConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True


class BlitzortungConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    # 2026-09-07 Sebastian: 30 km nervte (alle 15 min ein Push bei einer
    # stehenden Front). Jetzt 10 km, und nur, wenn sich das Gewitter naehert.
    alarm_radius_km: int = Field(default=10, ge=1, le=500)


class DxClusterConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    host: str = "dxc.k1ttt.net"
    port: int = 7373


class NtfyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    topic: str | None = None  # ntfy.sh topic name
    server: str = "https://ntfy.sh"


class IntegrationsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    qrz: QrzConfig = Field(default_factory=QrzConfig)
    hamqth: HamQthConfig = Field(default_factory=HamQthConfig)
    psk_reporter: PskReporterConfig = Field(default_factory=PskReporterConfig)
    hamqsl: HamQslConfig = Field(default_factory=HamQslConfig)
    blitzortung: BlitzortungConfig = Field(default_factory=BlitzortungConfig)
    ntfy: NtfyConfig = Field(default_factory=NtfyConfig)
    dx_cluster: DxClusterConfig = Field(default_factory=DxClusterConfig)
    # Punkt-zu-Punkt-Vorhersagen von prop.kc2g.com (Tabelle path_prediction).
    # Seit 2026-09-28 aus: Ihr einziger Leser war die Messreihe ft8_muf, und
    # die ist entschieden (analyse/messplan.py). Die MUF-Ebene der Karte holt
    # ein eigenes Bild und braucht diese Abfragen nicht. Fuer den Vergleich mit
    # einem zweiten Band oder einer anderen Antenne wieder einschalten.
    pfad_vorhersage: bool = False


# ---------------------------------------------------------------------------
class UiConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    language: Literal["de", "en"] = "de"
    theme: Literal["auto", "light", "dark"] = "auto"


# ---------------------------------------------------------------------------
# Ein Profil je Rig, das wir ausdruecklich unterstuetzen. Das Literal in
# RigConfig entscheidet, was in der UI waehlbar ist; ein Test haelt beide
# und die Frontend-Listen deckungsgleich.
#
# Quellen (2026-09-14): hamlib 4.6.2 ``rigctl -l`` / ``--dump-caps`` auf dem
# Pi fuer IDs, Baudbereich, setzbare Levels und Leistung; Digirig-Doku
# (digirig.net) fuer PTT ueber RTS und den CP2102-Seriellchip.
from dataclasses import dataclass as _dataclass


@_dataclass(frozen=True, slots=True)
class RigProfil:
    hamlib_id: int
    max_power_w: int
    label: str
    cat_baud: int = 19200
    ptt_type: str = "cat"            # "cat" | "rts" | "dtr"
    # FT-817/818: ``Set level`` kennt nur BAND_SELECT — Leistung wird am
    # Geraet gewaehlt (0,5/1/2,5/5 W), die Appliance liest sie nur.
    power_settable: bool = True
    # FT-817/818: "l RFPOWER" ist die Anzeige des Leistungsmessers in Watt
    # (hamlib rigs/yaesu/ft817.c: ft817_get_tx_level mit FT817_PWR_CAL,
    # 0,5 bis 5,0), keine Einstellung zwischen 0 und 1. Im Empfang kommt
    # dort der zuletzt zwischengespeicherte SWR-Wert zurueck, nach dem Start
    # also 10. Der Wert zaehlt deshalb nur waehrend der eigenen Aussendung.
    leistung_ist_messwert_w: bool = False
    # Filterbreite per CAT: Icom ja; beim FT-817 nicht dokumentiert, also
    # Modus ohne Breite setzen (0 = Normalfilter) und keinen Filter-Alarm.
    bandwidth_settable: bool = True
    # Icom: 3600 Hz, der breiteste SSB-Filter (seit 2026-10-10). Das
    # WSJT-X-Handbuch raet zum breitesten Filter bis rund 5 kHz; die Station
    # stellt jeden schmaleren darauf zurueck.
    mode_width_hz: int = 2700
    # Datenmodus fuer die rueckwaertige Buchse: bei Icom PKTUSB (USB-D),
    # bei Yaesu ebenfalls PKTUSB laut hamlib-Modusliste ("DIG" am Geraet).
    digital_mode: str = "PKTUSB"
    # Braucht ein neueres hamlib als das der Distribution: rigctld kommt dann
    # aus /opt/hamlib (deploy/hamlib-bauen.sh), s. rig/rigctld_envfile.py.
    neues_hamlib: bool = False


_RIG_TABLE: dict[str, RigProfil] = {
    "ic705":    RigProfil(3085,  10, "Icom IC-705", mode_width_hz=3600),
    "ic7300":   RigProfil(3073, 100, "Icom IC-7300", mode_width_hz=3600),
    # IC-7300MK2 (2026-10-08): eigenes hamlib-Modell 3094 erst ab hamlib
    # 4.7.0 (riglist.h: RIG_MAKE_MODEL(RIG_ICOM, 94), Status Beta), CI-V-
    # Adresse ab Werk B6h statt 94h. Debian liefert 4.6.2 — daher
    # neues_hamlib. Seit 2026-11-12 am Geraet im Betrieb (ft8-mk2, hamlib
    # 4.7.2): Die USB-Schnittstelle heisst "…IC-7300MK2_<Seriennr>-if00"
    # (if02 ist der zweite CDC-Port), die Soundkarte "USB Audio Device".
    "ic7300mk2": RigProfil(3094, 100, "Icom IC-7300MK2", neues_hamlib=True, mode_width_hz=3600),
    "ic9700":   RigProfil(3081, 100, "Icom IC-9700", mode_width_hz=3600),
    "ic7610":   RigProfil(3079, 100, "Icom IC-7610", mode_width_hz=3600),
    # QRP Labs QMX/QMX+ — hamlib 2053 seit 4.5; aeltere hamlib: 2014
    # (Kenwood TS-480), dessen CAT die QMX-Firmware emuliert.
    "qmx_plus": RigProfil(2053,   5, "QRP Labs QMX/QMX+"),
    # Yaesu FT-817/818 am Digirig Mobile (2026-09-14): CAT ueber MiniDin8
    # an den CP2102 des Digirig, 4800..38400 Baud 8N2 (Werkseinstellung
    # 4800 — CAT RATE am Geraet muss zur Konfiguration passen), PTT ueber
    # die RTS-Leitung desselben Ports, Audio ueber die CM108-Soundkarte
    # des Digirig. Leistung laut hamlib 5 W, nur lesbar.
    "ft817":    RigProfil(1020, 5, "Yaesu FT-817 (Digirig)", cat_baud=4800, ptt_type="rts",
                          power_settable=False, bandwidth_settable=False, mode_width_hz=0,
                          leistung_ist_messwert_w=True),
    "ft818":    RigProfil(1041, 5, "Yaesu FT-818 (Digirig)", cat_baud=4800, ptt_type="rts",
                          power_settable=False, bandwidth_settable=False, mode_width_hz=0,
                          leistung_ist_messwert_w=True),
}

RIG_MODELS = tuple(_RIG_TABLE)
# Computed-Felder von RigConfig — beim Zurueckschreiben der YAML ausschliessen,
# sonst "Extra inputs not permitted" (extra=forbid). Eine Liste, drei Nutzer.
RIG_COMPUTED_FIELDS: frozenset[str] = frozenset(
    {"hamlib_id", "effective_max_power_w", "effective_cat_baud", "effective_ptt_type"}
)


class ZentraleConfig(BaseModel):
    """Meldungen an die Zentrale (seit 2026-11-25, ``zentrale/sender.py``).

    Ohne ``url`` und ``token`` schickt die Station nichts. ``grid`` ist der
    oeffentliche Locator auf der Stationsseite — bewusst nicht der genaue aus
    der Anlage.
    """
    model_config = ConfigDict(extra="forbid")
    url: str | None = None
    token: str | None = None
    grid: str = "JN58BH"
    rufzeichen_zeigen: bool = True


class RotorConfig(BaseModel):
    """Rotor-Nachfuehrung (seit 2026-11-15, standardmaessig aus).

    Die Station dreht die Richtantenne dorthin, wo das Band gerade offen
    ist — gemessen an den Sendern, die Empfaenger im eigenen 4-stelligen
    Feld laut PSK Reporter hoeren (analyse/richtung.py). Sie dreht nicht
    je QSO: Der Rotor ist langsamer als ein FT8-QSO.

    Am MK2 ist das Steuergeraet ein Create RC5B-3 mit Endanschlag im
    Sueden; angesteuert wird es ueber ein DF9GR-ERC-Interface und
    hamlib ``rotctld`` (Modell 404).
    """
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    # Trockenlauf: entscheiden und protokollieren, ohne Rotor. Die Antenne
    # gilt nach jeder Entscheidung als am Ziel; so zeigt rotor_log vorab,
    # wie oft und wie weit gedreht wuerde.
    trockenlauf: bool = False
    host: str = "127.0.0.1"
    port: int = Field(default=4533, ge=1, le=65535)
    # Nur drehen, wenn diese Antenne aktiv ist (AntennaConfig.name).
    antenne: str = ""
    # Wo der mechanische Anschlag liegt; der Rotor dreht nie darueber.
    endanschlag_grad: float = Field(default=180.0, ge=0.0, lt=360.0)
    # Erlaubter Bogen, im Uhrzeigersinn von ``bereich_von_grad`` bis
    # ``bereich_bis_grad`` — etwa wenn die Kabel am Mast keine volle Umdrehung
    # hergeben oder eine Richtung verbaut ist. Beide leer = der ganze Weg
    # zwischen den Endanschlaegen. Der Bogen darf den Endanschlag nicht
    # enthalten.
    bereich_von_grad: float | None = Field(default=None, ge=0.0, lt=360.0)
    bereich_bis_grad: float | None = Field(default=None, ge=0.0, lt=360.0)
    # Halber Oeffnungswinkel mal zwei: welche Sender "vorn" zaehlen.
    oeffnung_grad: float = Field(default=60.0, ge=20.0, le=180.0)
    # Kleinere Korrekturen bringen bei 60 Grad Oeffnung nichts.
    min_schritt_grad: float = Field(default=30.0, ge=10.0, le=180.0)
    # Erst ab so vielen verschiedenen Sendern ueberhaupt entscheiden.
    min_sender: int = Field(default=20, ge=5, le=500)
    # Im Ziel muessen so viel mehr Sender sein (0,25 = 25 %).
    min_vorteil: float = Field(default=0.25, ge=0.0, le=5.0)
    # Nahe Stationen zaehlen nicht mit (Richtung zweitrangig).
    min_km: float = Field(default=1000.0, ge=0.0, le=20000.0)
    # Nach einer Drehung so lange stehen bleiben.
    halten_min: int = Field(default=20, ge=5, le=240)
    # Wie oft neu entschieden wird (PSK Reporter: hoechstens alle 5 min).
    takt_min: int = Field(default=10, ge=5, le=60)
    # Laenger darf eine Drehung nicht dauern; sonst gilt der Rotor als
    # haengend, die Nachfuehrung ruht und es kommt eine Meldung.
    fahrzeit_max_s: int = Field(default=150, ge=20, le=600)
    # Weicht die Richtung ohne eigenen Befehl um mehr als toleranz_grad ab,
    # hat jemand am Steuergeraet gedreht: Handbetrieb hat Vorrang.
    toleranz_grad: float = Field(default=10.0, ge=2.0, le=45.0)
    hand_pause_min: int = Field(default=120, ge=10, le=1440)
    # Verschleissgrenze: so viel Drehweg je UTC-Tag, danach steht die
    # Antenne bis Mitternacht UTC (1440 Grad = vier volle Umdrehungen).
    max_drehweg_tag_grad: float = Field(default=1440.0, ge=90.0, le=36000.0)

    @model_validator(mode="after")
    def _bereich_pruefen(self) -> "RotorConfig":
        von, bis = self.bereich_von_grad, self.bereich_bis_grad
        if (von is None) != (bis is None):
            raise ValueError("rotor: bereich_von_grad und bereich_bis_grad nur zusammen setzen")
        if von is not None and bis is not None:
            if 0.0 < (self.endanschlag_grad - von) % 360.0 < (bis - von) % 360.0:
                raise ValueError(
                    f"rotor: der Bereich {von:.0f}–{bis:.0f} Grad (im Uhrzeigersinn) "
                    f"enthaelt den Endanschlag bei {self.endanschlag_grad:.0f} Grad")
        return self

    @property
    def bereich(self) -> tuple[float, float] | None:
        if self.bereich_von_grad is None or self.bereich_bis_grad is None:
            return None
        return (self.bereich_von_grad, self.bereich_bis_grad)


class RigConfig(BaseModel):
    """Per-rig glue config. Drives both rigctld launch and orchestrator clamps."""

    model_config = ConfigDict(extra="forbid")

    # Friendly identifier; the Hamlib ID and stock max-power are derived from it.
    model: Literal["ic705", "ic7300", "ic7300mk2", "ic9700", "ic7610", "qmx_plus", "ft817", "ft818"] = "ic705"

    # Stable serial device path. The IC-705 default works for a single rig
    # connected via its USB-C data port. IC-7300 default also works via USB-B.
    serial_device: str = "/dev/serial/by-id/usb-Icom_Inc._IC-705-if00"

    # CAT baud. None = Werkswert des Profils (Icom 19200, FT-817/818 4800).
    # Am Geraet muss dieselbe Rate eingestellt sein.
    cat_baud: int | None = Field(default=None, ge=4800, le=115200)

    # PTT-Weg. None = Profil: CAT bei Icom/QMX, RTS-Leitung am Digirig.
    # rigctld bekommt daraus --ptt-type/--ptt-file (siehe rigctld_envfile).
    ptt_type: Literal["cat", "rts", "dtr"] | None = None

    # Max TX power in watts. Defaults are derived from the model when unset
    # (10 for IC-705, 100 for the rest); set explicitly to clamp lower than
    # rig capability.
    max_power_w: int | None = Field(default=None, ge=1, le=200)

    # ALSA card name fragment to match against `arecord -L` output.
    # Empty string = auto-pick the first USB audio device that looks like an
    # Icom CODEC. Set explicitly when you have multiple rigs/USB sound cards.
    audio_card_hint: str = ""

    @property
    def profil(self) -> RigProfil:
        return _RIG_TABLE[self.model]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def hamlib_id(self) -> int:
        return self.profil.hamlib_id

    @computed_field  # type: ignore[prop-decorator]
    @property
    def effective_max_power_w(self) -> int:
        if self.max_power_w is not None:
            return self.max_power_w
        return self.profil.max_power_w

    @computed_field  # type: ignore[prop-decorator]
    @property
    def effective_cat_baud(self) -> int:
        return self.cat_baud if self.cat_baud is not None else self.profil.cat_baud

    @computed_field  # type: ignore[prop-decorator]
    @property
    def effective_ptt_type(self) -> str:
        return self.ptt_type if self.ptt_type is not None else self.profil.ptt_type


# ---------------------------------------------------------------------------
class AppConfig(BaseModel):
    """Top-level configuration.

    Multi-Operator-Modell (Sebastian 2026-05-23): ``operators`` ist die
    Liste aller bekannten Profile, ``active_callsign`` waehlt welches
    aktuell aktiv ist. Property ``operator`` liefert den aktiven —
    damit bleiben die ~24 bestehenden ``cfg.operator.*``-Zugriffe
    unveraendert (Backward-Compat).

    Alte single-operator-YAMLs werden im Loader transparent in
    ``operators=[op], active_callsign=op.callsign`` umgewandelt.
    """

    model_config = ConfigDict(extra="forbid")

    # Multi-Operator-Felder. Beim Load werden alte Configs (mit nur
    # `operator:`) automatisch in operators=[...] umgewandelt.
    operators: list[OperatorConfig] = Field(default_factory=list)
    active_callsign: str | None = None  # which operator is currently active
    # v0.47.0 — Demo-Modus: statt ALSA-Capture speist der FT8-Band-Simulator
    # rein FIKTIVE Decodes ein (kein Rig/keine Soundkarte noetig). Fuer
    # Onboarding + oeffentliche Doku-Screenshots ohne echte Dritt-Rufzeichen.
    demo_mode: bool = False
    # Auto-Login-Timeout: nach Service-Start wird nach diesen Sekunden
    # der is_default-Operator (falls keiner aktiv) geladen. Frontend-
    # Selector kann den Operator vorher manuell setzen. 0 = sofort.
    operator_auto_login_seconds: int = Field(default=30, ge=0, le=300)
    bands: list[BandConfig] = Field(default_factory=_default_bands)
    antennas: list[AntennaConfig] = Field(default_factory=list)
    operating: OperatingConfig = Field(default_factory=OperatingConfig)
    rig: RigConfig = Field(default_factory=RigConfig)
    rotor: RotorConfig = Field(default_factory=RotorConfig)
    zentrale: ZentraleConfig = Field(default_factory=ZentraleConfig)
    network: NetworkConfig = Field(default_factory=NetworkConfig)
    integrations: IntegrationsConfig = Field(default_factory=IntegrationsConfig)
    ui: UiConfig = Field(default_factory=UiConfig)
    # v0.37.0 API-Auth (Audit 2026-05-30 SEC-C1). Beim ersten Start
    # generiert + persistiert, falls leer.
    #  * api_token        — Master-Token, gated ALLES (Config/Operators/
    #    Secrets/Shutdown/...). Per Authorization: Bearer oder ?token=.
    #  * ntfy_action_token — eng begrenzter Token, NUR fuer operative
    #    Control-Toggles (stop/cq/hunt/reset-lock/set-mode/...), eingebettet
    #    in die ntfy-Lockscreen-Buttons. Leak ueber das ntfy-Topic erlaubt
    #    hoechstens Betriebs-Mischief (TX-guarded), keinen Secret-/Shutdown-
    #    Zugriff.
    # localhost (127.0.0.1/::1) umgeht die Auth komplett (wer auf dem Pi
    # ist, hat eh via SSH vollen Zugriff — und self-update lebt dort).
    api_token: str | None = None
    # 2026-09-28 — Lese-Token fuer den Spiegel auf dk9xr.de. Bis dahin lag
    # dort der Master-Token, der auch Konfiguration, Zugangsdaten und
    # Shutdown freigibt — auf einem Webserver, also dem exponiertesten
    # Rechner der ganzen Kette. Dieser Token oeffnet NUR die GET-Abrufe,
    # die der Spiegel braucht (web/auth.py: LESE_PFADE). Wird beim Start
    # erzeugt, wenn er fehlt.
    api_read_token: str | None = None
    # 2026-09-13 ausser Dienst: Das Feld bleibt, damit bestehende
    # config.yaml-Dateien weiter laden; gelesen wird es nirgends mehr, und
    # beim Start wird ein vorhandener Wert geloescht. Grund: Er steckte in
    # den Aktionsknoepfen der ntfy-Meldungen und lag damit im Klartext auf
    # einem oeffentlichen Topic, dessen Name sich aus dem Rufzeichen ergibt.
    ntfy_action_token: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_operator(cls, data: object) -> object:
        """Backward-Compat fuer alte single-operator-YAMLs UND Test-
        Kwargs der Form ``AppConfig(operator=OperatorConfig(...))``.

        Falls ``operator`` als Skalar/Dict/OperatorConfig uebergeben
        wird aber keine ``operators``-Liste existiert, wandeln wir
        transparent in das Multi-User-Schema um.
        """
        if not isinstance(data, dict):
            return data

        qrz_block = ((data.get("integrations") or {}).get("qrz") or {})

        def _mirror_global_qrz(op_dict: dict) -> None:
            """Globale integrations.qrz.{user,password,key} in den
            Operator spiegeln — aber nur wenn der Operator-Callsign
            zum qrz.user passt (intent-aware) UND der Operator selbst
            keine eigenen Credentials hat. Damit ueberschreiben wir
            nicht versehentlich bewusst null gesetzte Werte."""
            qrz_user = qrz_block.get("user")
            if not qrz_user:
                return
            op_call = (op_dict.get("callsign") or "").upper().strip()
            if op_call != qrz_user.upper().strip():
                return
            if qrz_block.get("user") and not op_dict.get("qrz_user"):
                op_dict["qrz_user"] = qrz_block["user"]
            if qrz_block.get("password") and not op_dict.get("qrz_password"):
                op_dict["qrz_password"] = qrz_block["password"]
            if (qrz_block.get("logbook_api_key")
                    and not op_dict.get("qrz_logbook_api_key")):
                op_dict["qrz_logbook_api_key"] = qrz_block["logbook_api_key"]

        if "operators" in data and data["operators"]:
            # Schon im neuen Schema — operator-Property-Setter koennte
            # in __init__ noch fehlschlagen, also pop falls vorhanden
            data.pop("operator", None)
            # Globale QRZ-Credentials trotzdem in den passenden Operator
            # spiegeln (Sebastian sah am 2026-05-23 dass DK9XR die qrz_user-
            # Credentials verlor, als die alte single-operator-YAML nach
            # einem Save-Cycle in operators[] migriert wurde aber die
            # integrations.qrz weiterhin global standen).
            for op in data["operators"]:
                if isinstance(op, dict):
                    _mirror_global_qrz(op)
            cls._fold_variant_operators(data)
            return data
        legacy_op = data.pop("operator", None) if "operator" in data else None
        if not legacy_op:
            return data
        # OperatorConfig-Objekt oder Dict — beides akzeptieren
        if hasattr(legacy_op, "model_dump"):
            legacy_op = legacy_op.model_dump()
        if not isinstance(legacy_op, dict):
            return data
        # Globale QRZ-Credentials in den (frueher single) Operator spiegeln
        _mirror_global_qrz(legacy_op)
        # … aber hier auch ohne Callsign-Match (legacy single-op-Migration)
        if qrz_block.get("user") and not legacy_op.get("qrz_user"):
            legacy_op["qrz_user"] = qrz_block["user"]
        if qrz_block.get("password") and not legacy_op.get("qrz_password"):
            legacy_op["qrz_password"] = qrz_block["password"]
        if qrz_block.get("logbook_api_key") and not legacy_op.get("qrz_logbook_api_key"):
            legacy_op["qrz_logbook_api_key"] = qrz_block["logbook_api_key"]
        data["operators"] = [legacy_op]
        if not data.get("active_callsign"):
            cs = legacy_op.get("callsign")
            if isinstance(cs, str):
                data["active_callsign"] = cs.upper().strip()
        return data

    @staticmethod
    def _fold_variant_operators(data: dict) -> None:
        """v0.29.0 — Falte Prefix/Suffix-Profile in ihren Person-Parent.

        Frueher waren DK9XR/AM, DO3XR/AM eigene Top-Level-Operatoren.
        Das saubere Modell hat oben nur die Personen (DK9XR, DO3XR);
        jede Variante wird zu einem Eintrag in qrz_logbooks des Parents
        (On-Air-Call → eigener QRZ-Key). Laeuft beim Load, idempotent.
        """
        from ..util.callsign import base_call

        ops = data.get("operators")
        if not isinstance(ops, list) or not ops:
            return
        dicts: list[dict] = []
        for o in ops:
            if isinstance(o, dict):
                dicts.append(o)
            elif hasattr(o, "model_dump"):
                dicts.append(o.model_dump())
            else:
                return  # unbekanntes Format → nicht anfassen
        # Parents = Operatoren deren Callsign == base_call (die Person selbst)
        parents: dict[str, dict] = {}
        for o in dicts:
            cs = (o.get("callsign") or "").upper().strip()
            if cs and cs == base_call(cs):
                parents[cs] = o
        survivors: list[dict] = []
        folded: dict[str, str] = {}  # Varianten-Call → Parent-Call
        for o in dicts:
            cs = (o.get("callsign") or "").upper().strip()
            b = base_call(cs)
            if cs and cs != b and b in parents:
                parent = parents[b]
                key = o.get("qrz_logbook_api_key")
                if key:
                    lb = parent.setdefault("qrz_logbooks", {}) or {}
                    lb.setdefault(cs, key)
                    parent["qrz_logbooks"] = lb
                folded[cs] = b
            else:
                survivors.append(o)
        if not folded:
            return
        data["operators"] = survivors
        # active_callsign auf eine gefaltete Variante → auf Person umbiegen
        active = (data.get("active_callsign") or "").upper().strip()
        if active in folded:
            data["active_callsign"] = folded[active]

    @field_validator("active_callsign")
    @classmethod
    def _normalise_active_callsign(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return v.upper().strip()

    @computed_field
    @property
    def operator(self) -> OperatorConfig:
        """Aktiver Operator. Kompatibilitaets-Property fuer alten Code-
        Pfad (cfg.operator.callsign etc.) UND fuer JSON-Serialisierung
        (Frontend erwartet cfg.operator weiterhin).

        Falls active_callsign nicht gesetzt oder unbekannt: erster
        Operator wird zurueckgegeben. Wenn operators leer ist, ValueError —
        das ist ein Boot-Konfigurationsfehler den der Wizard/Loader
        verhindern soll.
        """
        if not self.operators:
            raise ValueError(
                "AppConfig hat keine Operators — Konfiguration fehlt."
            )
        if self.active_callsign:
            for op in self.operators:
                if op.callsign == self.active_callsign:
                    return op
        # Fallback: erster (vorzugsweise is_default, sonst index 0)
        return self.operators[0]

    @operator.setter
    def operator(self, value: OperatorConfig) -> None:
        """Setter fuer Backward-Compat — alter Test/Code-Pfad der
        cfg.operator = OperatorConfig(...) macht. Ersetzt den aktiven
        Operator in der Liste."""
        if not self.operators:
            self.operators = [value]
        else:
            # Replace active or first
            for i, op in enumerate(self.operators):
                if op.callsign == self.active_callsign or (
                    self.active_callsign is None and i == 0
                ):
                    self.operators[i] = value
                    self.active_callsign = value.callsign
                    return
            self.operators[0] = value
        self.active_callsign = value.callsign

    @model_validator(mode="after")
    def _ensure_operators_consistent(self) -> "AppConfig":
        """Validierung: wenn operators leer, kein Boot moeglich.
        Wenn active_callsign gesetzt, muss er in operators sein."""
        if not self.operators:
            # Allow empty for tests that construct AppConfig(operator=...)
            # — der operator-Setter pflegt die Liste nach.
            return self
        # Eindeutige Callsigns
        seen: set[str] = set()
        for op in self.operators:
            if op.callsign in seen:
                raise ValueError(
                    f"duplicate callsign in operators: {op.callsign}"
                )
            seen.add(op.callsign)
        # Active-Pointer validieren
        if self.active_callsign and self.active_callsign not in seen:
            raise ValueError(
                f"active_callsign {self.active_callsign!r} not in operators "
                f"({sorted(seen)})"
            )
        if not self.active_callsign:
            # Fallback: erster Operator
            self.active_callsign = self.operators[0].callsign
        return self

    @model_validator(mode="after")
    def _validate_ab_budget(self) -> "AppConfig":
        from ..analyse.messplan import MAX_GLEICHZEITIGE_AB, laufende_ab

        tests = laufende_ab(self)
        if len(tests) > MAX_GLEICHZEITIGE_AB:
            raise ValueError("too many simultaneous A/B tests (" + ", ".join(tests) + ")")
        return self

    # ------------------------------------------------------------------ helpers
    def antenna_for(self, band_name: str) -> AntennaConfig | None:
        """Erste Antenne deren bands-Liste dieses Band enthält.

        Neue Semantik: Antennen sagen welche Bänder sie können, nicht
        umgekehrt. Wenn mehrere Antennen das Band abdecken, gewinnt
        die erste in der Liste (Operator-Reihenfolge zählt als Prio).
        """
        return next(
            (a for a in self.antennas if band_name in a.bands),
            None,
        )

    def can_tx_on(self, band_name: str) -> bool:
        """TX erlaubt? AND-Verknüpfung aus Antennen-Lockout, Lizenz-Allowlist
        und CEPT-Compliance im aktuellen Operating-Country.

        Vier Gates:

        1. *Lizenz*: ist das Band für ``operator.license_class`` freigegeben?
        2. *Antenne*: gibt es überhaupt eine Antenne die das Band kann?
        3. *CEPT* (v0.22.0): wenn current_operating_country gesetzt UND !=
           home_country: ist die Lizenz-Klasse dort als Gast erlaubt?
        4. (Power-Cap wird separat in ``effective_max_power_w()``
           erzwungen.)
        """
        from .license import is_band_allowed
        from ..integrations.cept import cept_compliance
        op = self.operator
        if not is_band_allowed(op.license_class, band_name):
            return False
        # CEPT-Auslandsbetrieb: harte Sperre wenn Klasse-E in nicht-CEPT-
        # Land oder unbekanntes Land
        allowed, _reason = cept_compliance(
            op.current_operating_country,
            op.home_country,
            op.license_class,
        )
        if not allowed:
            return False
        return self.antenna_for(band_name) is not None

    def cept_lock_reason(self) -> str | None:
        """Klartext-Begruendung wenn TX wegen CEPT-Compliance geblockt
        ist. None wenn ok. UI rendert das im Lock-Banner."""
        from ..integrations.cept import cept_compliance
        op = self.operator
        _allowed, reason = cept_compliance(
            op.current_operating_country,
            op.home_country,
            op.license_class,
        )
        return reason

    def effective_max_power_w(self, band_name: str) -> int:
        """Wirkliche TX-Leistungs-Obergrenze für *band_name*.

        MIN aus:

        * Lizenz-Cap (z.B. Klasse E: 100W HF, oder Klasse A auf 60m: 15W)
        * Rig-Hardware-Cap (z.B. QMX+ 5W, IC-7300 100W)
        * CEPT-Power-Cap im operating-country (v0.22.0): z.B. Frankreich
          500W statt 750W national.

        ``operator.default_power_w`` ist KEIN Cap mehr (Sebastian
        2026-05-24): das war die persistente Initial-Preference und
        wurde durch fruehe Slider-Writes herabgestaucht — Slider blieb
        dann unter dem Lizenz-Max kleben. Jetzt sind die Caps rein
        physisch/legal, der Slider darf bis dahin.

        Wenn das Band für die Klasse gar nicht freigegeben ist, geben
        wir 0 zurück — der Caller wird in ``can_tx_on()`` schon vorher
        abgewiesen, aber die 0 ist die saubere Antwort falls jemand
        das hier direkt aufruft.
        """
        from .license import max_power_for
        from ..integrations.cept import cept_power_cap
        op = self.operator
        # Dial mitgeben: auf 160m haengt der Cap vom Segment ab (Audit C1).
        band_cfg = next((b for b in self.bands if b.name == band_name), None)
        freq_khz = (
            (band_cfg.freq_for_mode(self.operating.mode) or band_cfg.freq_khz)
            if band_cfg else None
        )
        license_cap = max_power_for(op.license_class, band_name, freq_khz)
        if license_cap is None:
            return 0
        caps = [license_cap, self.rig.effective_max_power_w]
        cept_cap = cept_power_cap(op.current_operating_country, op.home_country)
        if cept_cap is not None:
            caps.append(cept_cap)
        return min(caps)
