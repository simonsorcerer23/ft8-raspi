"""SQLAlchemy ORM models for the appliance's local SQLite database.

Schema follows ``architecture.md`` §7.2. We deliberately stay close to
the SQL there — no fancy ORM features, just plain tables — so the
schema can also be queried from ``sqlite3`` on the Pi during pi-check.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import Boolean, DateTime, Float, Index, Integer, String, func, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


# ---------------------------------------------------------------------------
class Qso(Base):
    __tablename__ = "qso"

    id: Mapped[int] = mapped_column(primary_key=True)
    call: Mapped[str] = mapped_column(String, index=True)
    band: Mapped[str] = mapped_column(String, index=True)
    freq_hz: Mapped[int] = mapped_column(Integer)
    mode: Mapped[str] = mapped_column(String, default="FT8")
    rst_sent: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rst_rcvd: Mapped[int | None] = mapped_column(Integer, nullable=True)
    grid_rcvd: Mapped[str | None] = mapped_column(String, nullable=True)
    qso_start: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    qso_end: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    my_grid: Mapped[str] = mapped_column(String)
    my_power_w: Mapped[int | None] = mapped_column(Integer, nullable=True)
    swr_avg: Mapped[float | None] = mapped_column(Float, nullable=True)
    notes: Mapped[str | None] = mapped_column(String, nullable=True)
    # Operator location at the moment of QSO — drives the "trip map"
    # (Bonus 12). Null when no GPS fix was available.
    my_lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    my_lon: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Multi-Operator-Tracking (Sebastian 2026-05-23). Speichert welcher
    # Operator den QSO gemacht hat — bei mehreren Profilen am gleichen
    # Pi (DK9XR, DL2XYZ, …) bleibt das Log sauber getrennt. Nullable
    # fuer Backward-Compat mit alten QSOs aus der Pre-Multi-User-Aera;
    # die Migration weist denen den damaligen Single-Operator zu.
    user_callsign: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    # QRZ.com Logbook upload tracking. The appliance must work offline
    # (vacation, intermittent hotspot) — every QSO is persisted locally
    # immediately, then a background task drains the unuploaded ones
    # whenever connectivity returns. qrz_logbook_id is what QRZ returns
    # on successful insert; we keep it to support future delete/update.
    qrz_uploaded: Mapped[bool] = mapped_column(default=False, index=True)
    qrz_logbook_id: Mapped[str | None] = mapped_column(String, nullable=True)
    qrz_upload_attempts: Mapped[int] = mapped_column(Integer, default=0)
    qrz_last_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # v0.21.0 — ClubLog Logbook upload tracking. Analog QRZ: jedes QSO
    # wird lokal sofort persistiert, der Drain-Loop schiebt es im
    # Hintergrund nach ClubLog hoch. ClubLog liefert kein eigenes
    # logbook_id zurueck (nur OK/FAIL), daher reicht das bool + attempts.
    clublog_uploaded: Mapped[bool] = mapped_column(default=False, index=True)
    clublog_upload_attempts: Mapped[int] = mapped_column(Integer, default=0)
    clublog_last_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Manual ClubLog fallback for operators without API key. Exporting an
    # ADIF batch is tracked separately from "uploaded"; only explicit
    # confirmation marks clublog_uploaded=True.
    clublog_manual_export_batch: Mapped[str | None] = mapped_column(
        String, nullable=True, index=True
    )
    clublog_manual_exported_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 2026-09-14 — eQSL.cc. Wie ClubLog nur uploaded/attempts/last_attempt:
    # eQSL meldet je Charge nur Zahlen ("195 out of 200"), keine Kennung je
    # Datensatz, an der sich mehr festmachen liesse.
    eqsl_uploaded: Mapped[bool] = mapped_column(default=False, index=True)
    eqsl_upload_attempts: Mapped[int] = mapped_column(Integer, default=0)
    # 2026-09-14 — LoTW. Eigene Flags, obwohl TQSL selbst Duplikate kennt:
    # dessen Gedaechtnis haengt am Rechner und waere nach einem Wechsel der
    # Systemplatte leer, unseres nicht.
    lotw_uploaded: Mapped[bool] = mapped_column(default=False, index=True)
    lotw_upload_attempts: Mapped[int] = mapped_column(Integer, default=0)
    lotw_last_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    eqsl_last_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    clublog_manual_confirmed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # v0.22.0 — TX-Callsign zum QSO-Zeitpunkt (mit DX-Prefix wenn
    # Auslandsbetrieb). user_callsign bleibt der Heimat-Call (Multi-Op-
    # Filter), station_callsign ist was wir tatsaechlich gesendet
    # haben. ADIF-Upload nutzt station_callsign damit QRZ + ClubLog
    # den DX-Prefix erkennen. Null = wie user_callsign (Heimat).
    station_callsign: Mapped[str | None] = mapped_column(String, nullable=True)
    # Marinefunker-Snapshot (Sebastian 2026-05-26 v0.9.0).
    # mf_mfnr ist die Mitgliedsnummer aus der MF-Dipl.Such-Abhakliste
    # ZUM ZEITPUNKT DES QSO eingefroren — bleibt korrekt auch wenn die
    # PDF/JSON spaeter aktualisiert wird (Mitglied tritt aus / stirbt).
    # Null = Partner war zum QSO-Zeitpunkt kein aktiver Marinefunker.
    mf_mfnr: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)


# ---------------------------------------------------------------------------
class Decode(Base):
    __tablename__ = "decode"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    call_from: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    call_to: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    grid: Mapped[str | None] = mapped_column(String, nullable=True)
    message: Mapped[str] = mapped_column(String)
    snr_db: Mapped[int | None] = mapped_column(Integer, nullable=True)
    dt_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    freq_offset_hz: Mapped[int | None] = mapped_column(Integer, nullable=True)
    band: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    mode: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    # 2026-09-17 — Decoder-Stufe (1 schnell, 2 spaeter Durchgang, 3 jt9) und
    # Eingang in Sekunden nach Slotbeginn. ``ts`` ist der Slotbeginn, nicht
    # der Eingang — ohne diese Spalten sind jt9-Funde nicht zu erkennen.
    stufe: Mapped[int | None] = mapped_column(Integer, nullable=True)
    eingang_s: Mapped[float | None] = mapped_column(Float, nullable=True)


# ---------------------------------------------------------------------------
class Heard(Base):
    __tablename__ = "heard"

    # PK bleibt single-column (SQLite kann composite-PK nicht in-place
    # migrieren). Multi-Operator-Trennung via user_callsign-Column +
    # WHERE-Filter in der Repository-Schicht — Application garantiert
    # Eindeutigkeit per upsert-Logik.
    call: Mapped[str] = mapped_column(String, primary_key=True)
    user_callsign: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    count: Mapped[int] = mapped_column(Integer, default=1)
    grid: Mapped[str | None] = mapped_column(String, nullable=True)
    best_snr: Mapped[int | None] = mapped_column(Integer, nullable=True)


# ---------------------------------------------------------------------------
class PskReporterIn(Base):
    """'Wer hat mich gehört' inbound reports from pskreporter.info."""

    __tablename__ = "psk_reporter_in"

    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    rx_call: Mapped[str] = mapped_column(String, primary_key=True)
    rx_grid: Mapped[str | None] = mapped_column(String, nullable=True)
    snr_db: Mapped[int | None] = mapped_column(Integer, nullable=True)
    band: Mapped[str | None] = mapped_column(String, nullable=True)


# ---------------------------------------------------------------------------
class SolarLog(Base):
    """Ausbreitungsbedingungen, wie sie hamqsl.com meldet.

    Wurde seit jeher abgerufen und nur angezeigt — weder gespeichert noch
    von der Zielauswahl gelesen. Der K-Index misst geomagnetische
    Stoerungen, die besonders Nordpolarpfade treffen: also genau die
    Nordamerika-Verbindungen, deren Abschlussquote bei 3,7 % liegt. Ohne
    Historie bleibt der Zusammenhang Spekulation.
    """

    __tablename__ = "solar_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    sfi: Mapped[int | None] = mapped_column(Integer, nullable=True)
    a_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    k_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sunspots: Mapped[int | None] = mapped_column(Integer, nullable=True)
    aurora: Mapped[int | None] = mapped_column(Integer, nullable=True)
    x_ray: Mapped[str | None] = mapped_column(String, nullable=True)


# ---------------------------------------------------------------------------
class FilterDropDaily(Base):
    """Wie viele Kandidaten jede Filterstufe an einem Tag verworfen hat.

    Die laufenden Zaehler leben in einer JSON-Datei und gelten nur fuer den
    aktuellen Tag — beim Datumswechsel fangen sie bei null an. Das ist fuer
    die Anzeige richtig (ein ueber Wochen hochlaufender Zaehler zeigt keine
    Veraenderung mehr), macht aber jede Aussage ueber mehrere Tage
    unmoeglich. Genau die braucht es, um zu beurteilen, ob eine Stufe
    ueberhaupt je greift: Am 2026-09-12 hatten sechs von dreizehn Stufen
    keinen einzigen Treffer, und ob das an dem Tag lag oder grundsaetzlich
    so ist, liess sich nicht sagen.

    Hier landet derselbe Stand einmal je Minute als Tageszeile. Dadurch
    ueberlebt er den Datumswechsel auch dann, wenn der Dienst genau dabei
    neu startet.
    """

    __tablename__ = "filter_drop_daily"

    tag: Mapped[str] = mapped_column(String, primary_key=True)
    stufe: Mapped[str] = mapped_column(String, primary_key=True)
    anzahl: Mapped[int] = mapped_column(Integer, default=0)


class StateTimeDaily(Base):
    """Wie viele Sekunden die Maschine an einem Tag in jedem Zustand war.

    Seit 2026-09-14. Bis dahin liess sich "QSOs je Stunde" nicht messen,
    nur "QSOs je Anruf" — und das ist die falsche Groesse: Ein Filter, der
    die Haelfte der Anrufe verhindert, hebt die Quote je Anruf und senkt
    trotzdem die Ausbeute je Stunde, wenn die gesparte Zeit ungenutzt
    verstreicht. Ob sie das tut, steht hier: Sekunden in IDLE, im CQ-Ruf,
    in den QSO-Zustaenden, gesperrt.

    Gemessen je Slot-Tick: Die seit dem letzten Tick verstrichene Zeit
    wird dem Zustand gutgeschrieben, in dem die Maschine bei diesem Tick
    steht. Ein Wechsel innerhalb eines Slots verschiebt also bis zu einen
    Slot (15 s) — fuer Stundensummen ohne Belang, fuer Einzel-QSOs nicht
    gedacht. Einmal je Minute als Tageszeile, wie ``FilterDropDaily``.
    """

    __tablename__ = "state_time_daily"

    tag: Mapped[str] = mapped_column(String, primary_key=True)
    zustand: Mapped[str] = mapped_column(String, primary_key=True)
    sekunden: Mapped[float] = mapped_column(Float, default=0.0)


class BandNoise(Base):
    """Rauschpegel im Empfang, gemessen zwischen den Aussendungen.

    Die fehlende Groesse fuer "wie gut ist das Band gerade wirklich". Die
    Zahl der Decodes misst die Aktivitaet, nicht die Stoerung; bei hohem
    Rauschen sind schwache Signale chancenlos, und genau die machen den
    Grossteil unserer Anrufe aus.

    ``s_meter_db`` ist an dieser Station unbrauchbar: Der Rohwert des
    S-Meters (RAWSTR, 0..255) steht konstant auf 0, was umgerechnet -54 dB
    ergibt — S0. Nachgemessen am 2026-09-12 (275 Messungen, alle -54 dB)
    und am 2026-09-13 nochmal direkt am Geraet: 45 Abfragen ueber 90
    Sekunden bei vollem Band, alle 0.

    Das Geraet selbst meldet die Null. Am 2026-09-13 wurde der CI-V-Verkehr
    des laufenden rigctld mitgeschnitten::

        Frage:   fe fe 94 e0 15 02 fd
        Antwort: fe fe e0 94 15 02 00 00 fd

    Der Befehl ist der richtige (15 02 = S-Meter), die Adresse stimmt, das
    Geraet antwortet — mit 00 00. Im selben Mitschnitt kommen Frequenz und
    Betriebsart korrekt zurueck. Es liegt also weder an dieser Software noch
    an hamlib: Deren Fehlerbericht zum IC-7300 (Issue 373) listet mehrere
    falsche Befehlscodes, haelt aber ausdruecklich fest, dass RAWSTR
    funktioniert, und ist geschlossen. Softwareseitig ist hier nichts zu
    holen; bliebe die Firmware des Geraets. Der
    Orchestrator wusste das laengst und zog den RX-Pegel an anderer Stelle
    schon aus dem ALSA-Strom; diese Tabelle schrieb trotzdem das S-Meter
    mit. Deshalb ``rx_audio_dbfs`` daneben: derselbe Zeitpunkt, aber der
    Wert, der sich tatsaechlich bewegt (gemessen -5,8 bis -8,4 dBFS). Die
    Spalte bleibt optional, weil andere Rigs ein brauchbares S-Meter
    liefern koennen und die alten Zeilen keinen Wert dafuer haben.
    """

    __tablename__ = "band_noise"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    band: Mapped[str] = mapped_column(String, index=True)
    freq_hz: Mapped[int] = mapped_column(Integer)
    # NULL, sobald der Orchestrator die Quelle als tot erkannt hat: Ein
    # Wert, der ueber zwanzig Messungen exakt gleich bleibt, ist keine
    # Messung. Bis 2026-09-13 stand hier bei jeder der 1284 Zeilen -54 —
    # eine gefuellte Spalte, die aussah wie ein Messwert und keiner war.
    s_meter_db: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Der belastbare Wert (s. Klassendoku). NULL in Zeilen vor v0.131.0.
    rx_audio_dbfs: Mapped[float | None] = mapped_column(Float, nullable=True)


# ---------------------------------------------------------------------------
class PathPrediction(Base):
    """Vorhergesagte MUF/LUF fuer eine Zielrichtung (prop.kc2g.com).

    Bewusst nur fuer eine Handvoll Referenzrichtungen und alle fuenfzehn
    Minuten, nicht je Anruf: Der Dienst wird kostenlos betrieben, und
    hunderte Abfragen am Tag waeren unangemessen.

    Die klassische MUF ist fuer FT8 zu konservativ — sie ist fuer
    SSB-taugliche Signalstaerken definiert, FT8 arbeitet rund 20 dB
    darunter. Ein direktes Gate taugt sie deshalb nicht. Gespeichert wird
    sie, um genau das zu pruefen: Bei welchem Verhaeltnis von Frequenz zu
    MUF lag unsere Erfolgsquote wo?
    """

    __tablename__ = "path_prediction"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    ziel_grid: Mapped[str] = mapped_column(String, index=True)
    muf_sp: Mapped[float | None] = mapped_column(Float, nullable=True)
    muf_lp: Mapped[float | None] = mapped_column(Float, nullable=True)
    luf_sp: Mapped[float | None] = mapped_column(Float, nullable=True)
    luf_lp: Mapped[float | None] = mapped_column(Float, nullable=True)


# ---------------------------------------------------------------------------
class SwrLog(Base):
    __tablename__ = "swr_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    band: Mapped[str] = mapped_column(String, index=True)
    freq_hz: Mapped[int] = mapped_column(Integer)
    swr: Mapped[float] = mapped_column(Float)


# ---------------------------------------------------------------------------
class VersorgungLog(Base):
    """Versorgungsspannung und Endstufenstrom des Rigs, getrennt nach RX/TX."""
    __tablename__ = "versorgung_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    senden: Mapped[bool] = mapped_column(Boolean, default=False)
    vd_v: Mapped[float] = mapped_column(Float)
    id_a: Mapped[float | None] = mapped_column(Float, nullable=True)


# ---------------------------------------------------------------------------
class PiWaermeLog(Base):
    """Temperatur, Luefter, Takt und Throttle-Fahnen des Pi, einmal je Minute."""
    __tablename__ = "pi_waerme_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    temp_c: Mapped[float | None] = mapped_column(Float, nullable=True)
    luefter_upm: Mapped[int | None] = mapped_column(Integer, nullable=True)
    takt_mhz: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Rohwert von vcgencmd get_throttled; Bits 0-3 jetzt, 16-19 seit dem Start
    throttled: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_1min: Mapped[float | None] = mapped_column(Float, nullable=True)


# ---------------------------------------------------------------------------
class BandwechselLog(Base):
    """Jeder Bandwechsel des Autopiloten, mit der PSK-Aktivitaet beider Baender.

    Seit 2026-11-12 (Messplan "autopilot_psk"): Ob ein Wechsel etwas brachte,
    zeigen die QSOs davor und danach; dafuer muss der Zeitpunkt feststehen.
    """
    __tablename__ = "bandwechsel_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    von_band: Mapped[str | None] = mapped_column(String(8), nullable=True)
    nach_band: Mapped[str] = mapped_column(String(8))
    nach_modus: Mapped[str] = mapped_column(String(4))
    # Meldungen im eigenen Feld (letzte 5 min); None ohne PSK-Daten
    psk_von: Mapped[int | None] = mapped_column(Integer, nullable=True)
    psk_nach: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # True, wenn die PSK-Schaetzung die Entscheidung getragen hat: Ohne sie
    # waere der Autopilot nicht auf dieses Band gegangen. (Bis 2026-11-14
    # hiess das nur "die Schaetzung lag vor"; Zeilen gab es bis dahin keine.)
    psk_genutzt: Mapped[bool] = mapped_column(Boolean, default=False)
    grund: Mapped[str] = mapped_column(String(400))
    # False = zur Kontrolle NICHT gewechselt (Vergleichsgruppe, seit
    # 2026-11-14). Ohne sie misst "QSOs danach gegen davor" nur, dass ein
    # Band, das gerade schwach war, sich wieder erholt.
    ausgefuehrt: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")

# ---------------------------------------------------------------------------
class RotorLog(Base):
    """Jede Entscheidung der Rotor-Nachfuehrung (seit 2026-11-15).

    Messplan "rotor_nachfuehrung": Bringt das Nachdrehen mehr QSOs je
    Stunde als das Stehenlassen? In Kontrollstunden wird entschieden und
    protokolliert, aber nicht gedreht (``ausgefuehrt`` False).
    """
    __tablename__ = "rotor_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    band: Mapped[str | None] = mapped_column(String(8), nullable=True)
    ist_grad: Mapped[float | None] = mapped_column(Float, nullable=True)
    ziel_grad: Mapped[float] = mapped_column(Float)
    # Verschiedene Sender im Oeffnungswinkel, laut PSK Reporter im eigenen Feld
    punkte_ist: Mapped[int] = mapped_column(Integer)
    punkte_ziel: Mapped[int] = mapped_column(Integer)
    sender_gesamt: Mapped[int] = mapped_column(Integer)
    # Grad, die der Rotor tatsaechlich faehrt (Endanschlag beachtet)
    drehweg_grad: Mapped[float] = mapped_column(Float)
    ausgefuehrt: Mapped[bool] = mapped_column(Boolean, default=True)
    grund: Mapped[str] = mapped_column(String(40))


# ---------------------------------------------------------------------------
class Ft4ProbeLog(Base):
    """Jeder FT4-Versuch des Autopiloten mit der PSK-Lage davor.

    Seit 2026-11-14 (Messplan "ft4_probe_psk"): Der Autopilot wechselte auf
    FT4, sobald FT8 dicht war, ohne zu wissen, ob auf FT4 jemand ist. Am 14.11.
    gingen drei von sieben Versuchen ins Leere. Was der Versuch brachte, steht
    in decode und qso; hier steht, was vorher bekannt war.
    """
    __tablename__ = "ft4_probe_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    band: Mapped[str] = mapped_column(String(8))
    # "versuch" = auf FT4 gewechselt, "gesperrt" = wegen fehlender Meldungen nicht
    ereignis: Mapped[str] = mapped_column(String(10))
    # eigene FT8-Decodes im Autopilot-Fenster
    ft8_decodes: Mapped[int] = mapped_column(Integer)
    # Meldungen im Grossfeld (letzte 5 min); None ohne PSK-Daten
    psk_ft8: Mapped[int | None] = mapped_column(Integer, nullable=True)
    psk_ft4: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # ft8_decodes mal psk_ft4 / psk_ft8: erwartete FT4-Decodes im selben Fenster
    geschaetzt: Mapped[int | None] = mapped_column(Integer, nullable=True)


# ---------------------------------------------------------------------------
class Blacklist(Base):
    __tablename__ = "blacklist"
    __table_args__ = (
        Index("uq_blacklist_operator_call", "user_callsign", "call", unique=True),
        Index("uq_blacklist_shared_call", "call", unique=True,
              sqlite_where=text("user_callsign IS NULL")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    call: Mapped[str] = mapped_column(String)
    user_callsign: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    added: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    reason: Mapped[str | None] = mapped_column(String, nullable=True)


# ---------------------------------------------------------------------------
class FreqReputation(Base):
    """v0.18.0 — Erfolgsrate pro (Band, 100Hz-Audio-Bin) tracken.

    Beim CQ wechseln wir die Audio-Freq laut Smart-Picker. Ueber die
    Zeit lernen wir welche Bins erfolgreicher sind (mehr LOG_QSOs nach
    CQ in dem Bin). Picker biased dann zu den erfolgreichen Bins
    (Bayesian-Bandit-style, mit kleinem Exploration-Anteil).

    KEINE Operator-Isolation: die Antenne/Rig/Standort-Eigenschaften
    sind pro Pi, nicht pro Op. Wenn DK9XR und DO3XR sich denselben
    Pi teilen, profitieren beide vom selben Reputation-Set.
    """
    __tablename__ = "freq_reputation"

    band: Mapped[str] = mapped_column(String, primary_key=True)
    audio_bin_hz: Mapped[int] = mapped_column(Integer, primary_key=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    successes: Mapped[int] = mapped_column(Integer, default=0)
    last_used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


# ---------------------------------------------------------------------------
class CallReputation(Base):
    """v0.15.0 — Bail-Reason-aware Soft-Blacklist-Tracking.

    Pro Call ein Score-Bucket. Bail-Reasons werden mit Gewichten
    verbucht:

    * ``picked_another`` → +0  (Pech — er hat staerkeren Caller gepickt)
    * ``max_resends``    → +2  (er hoert uns systematisch nicht)
    * ``went_silent``    → +1  (ambivalent — QSB / abgehauen)
    * ``report_never_closed`` → +1 (ambivalent — Decode-Fehler)
    * Erfolgreiches QSO   → −5 (Vergebung, Reset Richtung 0)

    Score >= ``SOFT_BLACKLIST_THRESHOLD`` (Default 5) UND
    ``attempts >= MIN_ATTEMPTS`` (Default 3) → Soft-Blacklist.

    v0.27.0: GLOBAL, nicht pro Operator. Das Funkverhalten einer Station
    (bricht ab, hoert uns nie, schliesst nie) haengt am Menschen hinter
    dem Call, nicht am anrufenden Operator — analog FreqReputation teilen
    sich beide Ops auf einem Pi das Set. PK ``call`` ist der Basis-Call
    (Suffixe wie /P /MM /AM gestrippt, siehe util.callsign.base_call).
    Die Spalte ``user_callsign`` bleibt aus Migrations-Gruenden erhalten,
    wird aber nicht mehr gelesen oder geschrieben (vestigial).
    """
    __tablename__ = "call_reputation"

    call: Mapped[str] = mapped_column(String, primary_key=True)
    # vestigial seit v0.27.0 — Reputation ist global (siehe Docstring)
    user_callsign: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    score: Mapped[int] = mapped_column(Integer, default=0)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    successes: Mapped[int] = mapped_column(Integer, default=0)
    last_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_reason: Mapped[str | None] = mapped_column(String, nullable=True)


# ---------------------------------------------------------------------------
class Watchlist(Base):
    """v0.14.0 — Calls die wir aktiv beobachten. Bei jedem Decode eines
    Watchlist-Calls feuert der Orchestrator eine ntfy-Push mit Action-
    Buttons "Anrufen / Ignorieren". Throttle 1× pro Call pro 1h damit
    DXpedition-Calls die im selben Slot 30× decoden nicht in Push-Spam
    ausarten.

    Multi-Operator: pro user_callsign isoliert (DK9XR's Watchlist ist
    nicht DO3XR's).
    """
    __tablename__ = "watchlist"
    __table_args__ = (
        Index("uq_watchlist_operator_call", "user_callsign", "call", unique=True),
        Index("uq_watchlist_shared_call", "call", unique=True,
              sqlite_where=text("user_callsign IS NULL")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    call: Mapped[str] = mapped_column(String)
    user_callsign: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    added: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None] = mapped_column(String, nullable=True)
    last_alert_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # v0.19.2 — Herkunft: 'manual' (User-Eingabe) oder 'ng3k_auto'
    # (DXpedition-Schedule-Loop hat den Call automatisch eingetragen).
    # Push-Verhalten differenziert: manual = 1h-Throttle (User
    # wollte's), ng3k_auto = 24h-Throttle + rarity-gated.
    source: Mapped[str] = mapped_column(String, default="manual")


# ---------------------------------------------------------------------------
class DxpeditionSchedule(Base):
    """v0.19.0 — Geplante DXpeditions die wir nicht verpassen wollen.

    Manueller Eintrag pro Op (User kennt seine DXpeditions besser als
    irgendeine Scraper-API). Background-Loop pflegt automatisch die
    Watchlist:

    * 24h vor ``start_date`` → ntfy-Reminder "morgen QRV"
    * ``start_date`` erreicht → Call kommt in Watchlist (auto_added=True)
    * nach ``end_date`` → Call wieder aus Watchlist raus

    So vergisst der Op nie ne Aktivierungszeit; und die Watchlist bleibt
    schlank ohne abgelaufene DXpeditions.
    """
    __tablename__ = "dxpedition_schedule"

    call: Mapped[str] = mapped_column(String, primary_key=True)
    user_callsign: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    start_date: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    end_date: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None] = mapped_column(String, nullable=True)
    added: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    auto_added_to_watchlist: Mapped[bool] = mapped_column(
        Boolean, default=False
    )
    reminder_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    # v0.19.1 — Herkunft: 'manual' (User-Eingabe) oder 'ng3k' (Auto-Import).
    # Manuelle Eintraege werden vom Auto-Import NICHT ueberschrieben.
    source: Mapped[str] = mapped_column(String, default="manual")


# ---------------------------------------------------------------------------
class ConfigHistory(Base):
    __tablename__ = "config_history"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    yaml_snapshot: Mapped[str] = mapped_column(String)


# ---------------------------------------------------------------------------
class PickCandidate(Base):
    """Jeder Kandidat eines Slots, mit Schicksal — nicht nur der Gewinner.

    Seit 2026-09-14. Vorher stand ueber die Verworfenen nur ein Zaehler je
    Filterstufe ("schwach ohne Beleg: +1"). Wer das war, wie stark, aus
    welchem Land, ob mit Empfangsbeleg: nirgends. Damit liess sich keine
    Regel im Nachhinein pruefen — eine Regel, die wirkt, verhindert ihre
    eigene Ueberpruefung, weil die Verworfenen nie angerufen werden.

    Diese Tabelle ist die Datengrundlage fuer den dauerhaften Kontrollarm:
    Was haette eine Regel im Kontrollarm angerufen, und wie ging es dort
    aus. ``verworfen_von`` ist NULL fuer die, die alle Filter passierten;
    genau einer davon traegt ``gewaehlt``.

    Umfang: etwa so viele Zeilen wie CQ-Decodes, also einige tausend am
    Tag. Bei 180.000 Decodes in neun Tagen ist das die kleinere Tabelle.
    """

    __tablename__ = "pick_candidate"

    id: Mapped[int] = mapped_column(primary_key=True)
    slot_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    call: Mapped[str] = mapped_column(String, index=True)
    call_raw: Mapped[str | None] = mapped_column(String, nullable=True)
    snr_db: Mapped[int | None] = mapped_column(Integer, nullable=True)
    dt_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    freq_offset_hz: Mapped[int | None] = mapped_column(Integer, nullable=True)
    grid: Mapped[str | None] = mapped_column(String, nullable=True)
    continent: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    psk_heard: Mapped[bool] = mapped_column(Boolean, default=False)
    new_dxcc: Mapped[bool] = mapped_column(Boolean, default=False)
    rarity: Mapped[int] = mapped_column(Integer, default=0)
    verworfen_von: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    # v0.162.0 — Schattenprotokoll des Kontrollarms: Welche Stufe HAETTE
    # diesen Kandidaten verworfen? Im Kontrollarm laufen die Lohnt-sich-
    # Gates weiter, ihr Ergebnis wird aber nur hier notiert statt
    # angewandt. Damit laesst sich je Stufe messen, was aus genau den
    # Zielen wurde, die sie sonst verhindert haette — ohne die
    # Filterlogik in der Auswertung nachzubauen. Im Regelarm NULL.
    haette_verworfen: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    gewaehlt: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    n_grundmenge: Mapped[int] = mapped_column(Integer)
    # Welche Arme galten in diesem Slot — fuer den Vergleich Regel/Kontrolle.
    schwach_arm: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    kontroll_arm: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # 2026-09-14 — Erwartungswert-Arm: was das Modell fuer diesen Kandidaten
    # vorhergesagt hat. Gegen den Ausgang gehalten ergibt das die Kalibrierung
    # der Tabelle (Vorhersage 10 % → treffen 10 % ein?).
    ew_arm: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    p_erfolg: Mapped[float | None] = mapped_column(Float, nullable=True)
    wert: Mapped[float | None] = mapped_column(Float, nullable=True)
    ew: Mapped[float | None] = mapped_column(Float, nullable=True)


# ---------------------------------------------------------------------------
class PickAttempt(Base):
    """v0.30.0 — Forward-A/B-Messpunkt fuer den psk_heard_us-Tier.

    Eine Zeile pro Hunt-Pick: ob das Ziel uns laut PSK-Reciprocity gehoert
    hat (``psk_heard_us``), plus SNR/DT/Band zum Pick-Zeitpunkt und der
    Ausgang. Erlaubt sauberes A/B: Completion-Rate von Anrufen MIT vs OHNE
    ``psk_heard_us``, kontrolliert nach SNR — die einzige rigorose Basis fuer
    eine etwaige Tier-Umsortierung (retrospektiv nicht ableitbar, weil
    Anrufversuche bisher nicht geloggt wurden)."""

    __tablename__ = "pick_attempt"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    target_call: Mapped[str] = mapped_column(String, index=True)
    user_callsign: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    psk_heard_us: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    snr_db: Mapped[int | None] = mapped_column(Integer, nullable=True)
    dt_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    band: Mapped[str | None] = mapped_column(String, nullable=True)
    outcome: Mapped[str] = mapped_column(String, index=True)  # completed | bailed
    # v0.31.0 — weitere Mess-Dimensionen (alle nullable fuer Back-Compat
    # mit v0.30-Zeilen, reine Telemetrie ohne Logik-Einfluss):
    #  * was_worked   — Ziel war schon mal gearbeitet (Dupe). Beantwortet
    #    die skip_worked-Frage: bringen Dupe-Anrufe ueberhaupt Completions?
    #  * was_new_dxcc — Ziel war ein Neu-DXCC (Award-Wert des Picks).
    #  * n_decodes    — Decodes im Slot zum Pick-Zeitpunkt (Band-Belegung;
    #    Confound-Kontrolle: ruhiges vs volles Band).
    #  * bail_reason  — warum gescheitert (went_silent/max_resends/…); NULL
    #    bei completed. Schluesselt die Fehlermodi auf.
    was_worked: Mapped[bool | None] = mapped_column(Boolean, nullable=True, index=True)
    was_new_dxcc: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    n_decodes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    bail_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    # v0.62.0 — pick_age_s: Sekunden zwischen dem Decode, auf den wir
    # gepickt haben, und dem Pick-Zeitpunkt. Instrumentiert die went_silent-
    # Ursache: pickt der Hunter veraltete Decodes (Station laengst weg), oder
    # frische? Steigt die went_silent-Rate mit pick_age, sind stale Picks
    # schuld; ist sie flach, liegt's an der Gegenstation (nicht an uns).
    pick_age_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    # v0.62.0 — weitere Dimensionen, jetzt gesammelt statt in einer Woche
    # nachgeruestet (alle nullable, reine Telemetrie):
    #  * pick_kind  — war der gepickte Decode ein CQ (verfuegbar), ein Anruf
    #    AN UNS (to_us, Bestfall) oder an JEMAND ANDEREN (to_other → Station
    #    busy → quasi garantiert went_silent)? Direkt erklaerend fuer went_silent.
    #  * freq_offset_hz / target_grid — Audio-QRG (Pile-up vs frei) + Grid
    #    (Distanz spaeter via my_grid berechenbar, lautere Nahe-DX-Korrelation).
    #  * mode / tx_power_w — FT8 vs FT4, und ob wir laut genug fuer Antwort sind.
    #  * n_resends / stale_slots — am Ausgang gestempelt: wie oft wir gerufen +
    #    wie lange wir gewartet haben. Trennt "nie geantwortet" (Geist) von
    #    "engagiert, dann verloren" innerhalb der went_silent-Faelle.
    pick_kind: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    freq_offset_hz: Mapped[int | None] = mapped_column(Integer, nullable=True)
    target_grid: Mapped[str | None] = mapped_column(String, nullable=True)
    mode: Mapped[str | None] = mapped_column(String, nullable=True)
    tx_power_w: Mapped[int | None] = mapped_column(Integer, nullable=True)
    n_resends: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 2026-09-15 — n_resends addiert CQ- und Report-Wiederholungen. Damit war
    # qso_max_cq_resends nicht auswertbar: Zeilen mit n_resends >= 2 sind bei
    # qso_max_cq_resends=1 zwangslaeufig QSOs mit Report-Wiederholung, also
    # bereits laufende QSOs — ihre hohe Vollendungsquote sagt ueber den
    # zweiten CQ-Ruf nichts. n_cq_resends traegt nur die CQ-Wiederholungen.
    n_cq_resends: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 2026-09-17 — aus welcher Decoder-Stufe der Decode stammt, der diesen
    # Versuch ausloeste (3 = jt9, kam erst Sekunden nach der Slotgrenze).
    ziel_stufe: Mapped[int | None] = mapped_column(Integer, nullable=True)
    stale_slots: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # v0.64.0 — "ALLES analysieren": die letzte Tranche (alle nullable):
    #  * winning_tier   — WELCHE hunt_priority-Regel den Pick entschied (erster
    #    Tier, an dem der Gewinner den Zweitplatzierten schlaegt). Misst
    #    Tier-Wirksamkeit DIREKT statt sie zu inferieren — die Kernfrage.
    #  * n_candidates   — wie viele CQs zur Auswahl standen (Selektionsdruck).
    #  * was_tailend    — kam der Pick ueber den Tail-End-Hunter (anderes Profil).
    #  * hunt_priority  — Snapshot der Prioritaetsliste (A/B ueber Config-Aenderungen).
    #  * psk_snr        — wie laut PSK uns bei der Gegenstation hoerte (leise →
    #    erklaert went_silent). NULL wenn kein PSK-Report.
    #  * qso_duration_s — Dauer des Versuchs (started→Ausgang).
    #  * our_snr_received — RST den der Partner uns gab (nur completed).
    #  * distance_km    — Grosskreis my_grid↔target_grid (Distanz-Korrelation).
    #  * continent      — Kontinent des Ziels (cty), fuer Kontinent-Schnitte.
    winning_tier: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    n_candidates: Mapped[int | None] = mapped_column(Integer, nullable=True)
    was_tailend: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    hunt_priority: Mapped[str | None] = mapped_column(String, nullable=True)
    psk_snr: Mapped[int | None] = mapped_column(Integer, nullable=True)
    qso_duration_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    our_snr_received: Mapped[int | None] = mapped_column(Integer, nullable=True)
    distance_km: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #  * fern_gate — galt in diesem Slot der Arm, der aussichtslose
    #    Fernziele im Alleingang dem CQ-Fallback ueberlaesst? (A/B)
    fern_gate: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    continent: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    # 2026-09-12 A/B Stunden-Quelle: galt in diesem Slot die Zellen-Quote
    # aus der Anruf-Telemetrie (True) oder die alte Stundenliste aus der
    # QSO-Tabelle (False)? Ohne die Spalte waere der Test nicht auswertbar.
    zellen_arm: Mapped[bool | None] = mapped_column(Boolean, nullable=True, index=True)
    # 2026-09-13: das Rufzeichen so, wie es auf dem Band stand. target_call
    # traegt den Basis-Call (LA/DM2RM -> DM2RM), weil Sperrfristen und
    # Dupe-Erkennung ihn brauchen; das Logbuch speichert dagegen das volle.
    # Wer beide Tabellen ueber das Rufzeichen verbindet, verlor deshalb
    # stillschweigend jede portable Station. Jetzt steht beides da.
    target_call_raw: Mapped[str | None] = mapped_column(String, nullable=True)
    # 2026-09-13: Der Versuch stand auf "bailed", das QSO kam trotzdem
    # zustande — die Telemetrie-Zeile war beim Abbruch schon geschrieben
    # und niemand kam darauf zurueck. Wird sie nachtraeglich korrigiert,
    # steht das hier: sonst ersetzt eine unsichtbare Korrektur den
    # unsichtbaren Fehler, und die Quote laesst sich nicht mehr pruefen.
    nachgestempelt: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # 2026-09-14 A/B: Galt in diesem Slot der Filter, der schwache Ziele
    # ohne Empfangsbeleg verwirft? Auswertung ueber die QSO-ZAHL je Arm,
    # nicht ueber die Quote — die steigt zwangslaeufig, wenn weniger
    # angerufen wird, und genau das tut der Filter.
    schwach_arm: Mapped[bool | None] = mapped_column(Boolean, nullable=True, index=True)
    kontroll_arm: Mapped[bool | None] = mapped_column(Boolean, nullable=True, index=True)
    ew_arm: Mapped[bool | None] = mapped_column(Boolean, nullable=True, index=True)
    # 2026-09-07 A/B Antwortfrequenz: quiet | on_freq
    reply_kind: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    # Kam die Sendeentscheidung aus dem Vorab-Decode (vor der Slot-Grenze)
    # oder aus dem regulaeren Durchgang danach? Traegt das A/B.
    pre_decode: Mapped[bool | None] = mapped_column(Boolean, nullable=True, index=True)
    # Sekunden nach der Slot-Grenze, zu denen die erste Aussendung dieses
    # Versuchs begann. Die Zielgroesse des Vorab-Decodes: Ohne ihn liegt der
    # Wert bei rund 0,9 s, mit ihm sollte er gegen null gehen.
    tx_offset_s: Mapped[float | None] = mapped_column(Float, nullable=True)


class QslKarte(Base):
    """Eine eingegangene eQSL-Bestaetigung — Metadaten hier, Bild auf Platte.

    Getrennt gehalten, weil beides in ganz unterschiedlichem Takt kommt:
    Die Liste holt ein einziger Abruf, auch fuer tausende Eintraege. Die
    Bilder kosten eQSL Rechenzeit und duerfen laut deren Spezifikation nur
    einzeln und langsamer als sechs je Minute abgerufen werden — sie
    tropfen also ueber Tage herein.

    ``datei`` ist der Pfad relativ zum Kartenverzeichnis; ``None`` heisst
    "noch nicht geholt". ``fehler`` haelt fest, warum eine Karte dauerhaft
    nicht kommt (zurueckgewiesen, kein Motiv hinterlegt), damit der
    Abrufer sie nicht endlos erneut versucht.
    """

    __tablename__ = "qsl_karte"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Rufzeichen des Absenders + QSO-Koordinaten. Zusammen eindeutig, und
    # genau diese fuenf Angaben verlangt eQSL zum Abruf des Bildes.
    schluessel: Mapped[str] = mapped_column(String, unique=True, index=True)
    call: Mapped[str] = mapped_column(String, index=True)
    qso_date: Mapped[str] = mapped_column(String, index=True)
    time_on: Mapped[str] = mapped_column(String)
    band: Mapped[str] = mapped_column(String, index=True)
    mode: Mapped[str] = mapped_column(String)
    user_callsign: Mapped[str] = mapped_column(String, index=True)
    # Wann eQSL die Bestaetigung verbucht hat (EQSL_QSLRDATE), nicht das
    # QSO-Datum. Das ist die Sortierung fuer "neu eingetroffen".
    empfangen_am: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    gridsquare: Mapped[str | None] = mapped_column(String, nullable=True)
    nachricht: Mapped[str | None] = mapped_column(String, nullable=True)
    # Bild
    datei: Mapped[str | None] = mapped_column(String, nullable=True)
    medientyp: Mapped[str | None] = mapped_column(String, nullable=True)
    bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    geholt_am: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    versuche: Mapped[int] = mapped_column(Integer, default=0)
    letzter_versuch: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    fehler: Mapped[str | None] = mapped_column(String, nullable=True)
    entdeckt_am: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), index=True)
