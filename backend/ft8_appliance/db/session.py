"""Async SQLAlchemy session wiring.

A single global engine + sessionmaker. Created lazily so tests can spin
up their own in-memory DB without touching the real one.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from .models import Base, Blacklist, Watchlist

_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None
_db_path: Path | None = None  # None = in-memory (tests)


def get_db_path() -> Path | None:
    """Pfad der File-DB (oder None bei in-memory). Genutzt z.B. um die
    QSO-Spill-Datei daneben abzulegen."""
    return _db_path


async def backup_database(keep: int = 7) -> Path | None:
    """DATA-C3 (Audit 2026-05-30): konsistentes Online-Backup der QSO-DB
    via ``VACUUM INTO`` (funktioniert auch bei offener DB). Legt
    ``backups/qso-YYYYMMDD-HHMMSS.sqlite`` neben der DB an und rotiert auf
    die letzten *keep*. None bei in-memory."""
    from datetime import UTC, datetime

    db = get_db_path()
    if db is None:
        return None
    backup_dir = db.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f")
    dest = backup_dir / f"qso-{ts}.sqlite"
    # VACUUM INTO braucht einen String-Literal-Pfad; dest ist von uns
    # kontrolliert (Zeitstempel), kein User-Input → kein Injection-Risiko.
    async with get_engine().begin() as conn:
        await conn.exec_driver_sql(f"VACUUM INTO '{dest}'")
    # Rotation: aelteste ueber *keep* hinaus loeschen
    backups = sorted(backup_dir.glob("qso-*.sqlite"))
    for old in backups[:-keep] if keep > 0 else []:
        try:
            old.unlink()
        except OSError:
            pass
    return dest


_schliessende: set = set()


def _alte_engine_schliessen(alt: AsyncEngine | None) -> None:
    """Eine ersetzte Engine schliessen, statt sie liegen zu lassen.

    Im Betrieb wird die Engine einmal angelegt. In Tests wird sie laufend
    ersetzt; jede liegen gelassene Verbindung behaelt einen aiosqlite-
    Arbeits-Thread, der an einen Event-Loop gebunden ist, den es bald nicht
    mehr gibt (s. tests/conftest.py, Haenger vom 10.10.2026). Ohne laufenden
    Loop laesst sich nichts abwarten — dann bleibt es beim alten Verhalten.
    """
    if alt is None:
        return
    import asyncio
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    aufgabe = loop.create_task(alt.dispose(), name="db-engine-schliessen")
    _schliessende.add(aufgabe)
    aufgabe.add_done_callback(_schliessende.discard)


def init_engine(db_path: Path | str | None = None) -> AsyncEngine:
    """Create (or replace) the global engine.

    *db_path* of ``None`` or ``":memory:"`` creates an in-memory DB —
    used by tests. A real Path uses ``aiosqlite`` against that file.

    Auf einer File-DB (Pi) setzen wir WAL + synchronous=FULL +
    busy_timeout (v0.35.0, Audit 2026-05-30):
      * WAL: Leser blockieren Schreiber nicht → die QRZ/ClubLog-Drain-Loops
        konkurrieren nicht mehr toedlich mit dem QSO-Insert.
      * busy_timeout=30s: ein kurzzeitiger Lock wartet statt sofort
        "database is locked" zu werfen (das fuetterte den stillen
        QSO-Verlust in _do_log_qso).
      * synchronous=FULL (seit 2026-09-12; vorher NORMAL fuer SD-Karten).
    """
    global _engine, _sessionmaker, _db_path
    _alte_engine_schliessen(_engine)
    is_memory = db_path is None or str(db_path) == ":memory:"
    if is_memory:
        url = "sqlite+aiosqlite:///:memory:"
        connect_args: dict = {}
        _db_path = None
    else:
        _db_path = Path(db_path).absolute()
        url = f"sqlite+aiosqlite:///{_db_path}"
        connect_args = {"timeout": 30.0}  # sqlite busy timeout (Sekunden)
    _engine = create_async_engine(url, future=True, connect_args=connect_args)

    if not is_memory:
        @event.listens_for(_engine.sync_engine, "connect")
        def _set_sqlite_pragmas(dbapi_conn, _rec):  # noqa: ANN001
            cur = dbapi_conn.cursor()
            try:
                cur.execute("PRAGMA journal_mode=WAL")
                # FULL statt NORMAL seit 2026-09-12. NORMAL war "SD-karten-
                # freundlich"; der Pi bootet seit dem 09.09. von NVMe, wo der
                # Unterschied nicht messbar ist. Unter WAL heisst NORMAL: nach
                # einem Stromausfall koennen die letzten committeten
                # Transaktionen fehlen (DB bleibt konsistent). FULL schliesst
                # das aus. Nachgestellt mit kill -9: beide Modi halten, aber
                # nur FULL deckt auch den verlorenen OS-Cache ab.
                cur.execute("PRAGMA synchronous=FULL")
                cur.execute("PRAGMA busy_timeout=30000")
            finally:
                cur.close()

    _sessionmaker = async_sessionmaker(_engine, expire_on_commit=False)
    return _engine


def get_engine() -> AsyncEngine:
    if _engine is None:
        raise RuntimeError("db engine not initialised — call init_engine() first")
    return _engine


def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    if _sessionmaker is None:
        raise RuntimeError("db sessionmaker not initialised — call init_engine() first")
    return _sessionmaker


async def create_all(default_user_callsign: str | None = None) -> None:
    """Create all tables, then run lightweight in-place column migrations.

    No Alembic — the appliance ships with a single-file SQLite that lives
    its whole life on one Pi, and the migrations we need so far are pure
    additive (`ALTER TABLE ADD COLUMN`). We do them here so an existing
    DB picked up after a deploy gains the new fields without manual
    intervention.

    *default_user_callsign* wird beim Multi-Operator-Backfill verwendet
    (Sebastian 2026-05-23): alle bestehenden QSO/Blacklist/Heard-Rows
    ohne user_callsign bekommen den aktuellen Single-Operator zugewiesen,
    damit das Multi-User-Filtering nahtlos uebernehmen kann.
    """
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await _migrate_qrz_columns(conn)
        await _migrate_user_callsign_columns(conn, default_user_callsign)
        await _migrate_mf_columns(conn)
        await _migrate_dxped_source_column(conn)
        await _migrate_watchlist_source_column(conn)
        await _migrate_call_lists(conn)
        await _migrate_clublog_columns(conn)
        await _migrate_eqsl_columns(conn)
        await _migrate_pick_candidate_columns(conn)
        await _migrate_station_callsign_column(conn)
        await _migrate_decode_columns(conn)
        await _migrate_pick_attempt_columns(conn)
        await _migrate_band_noise_columns(conn)
        await _migrate_bandwechsel_columns(conn)


async def _migrate_bandwechsel_columns(conn) -> None:
    """v0.199.0 — Vergleichsgruppe fuer PSK-getragene Bandwechsel."""
    res = await conn.exec_driver_sql("PRAGMA table_info(bandwechsel_log)")
    existing = {row[1] for row in res.fetchall()}
    if existing and "ausgefuehrt" not in existing:
        await conn.exec_driver_sql(
            "ALTER TABLE bandwechsel_log ADD COLUMN ausgefuehrt BOOLEAN NOT NULL DEFAULT 1"
        )


async def _migrate_pick_candidate_columns(conn) -> None:
    """v0.150.0 — Vorhersage des Erwartungswert-Modells je Kandidat.

    Die Tabelle ist vom selben Tag wie das Modell; auf dem Pi wurde sie
    per create_all ohne diese Spalten angelegt. Alte Zeilen bleiben NULL.
    """
    res = await conn.exec_driver_sql("PRAGMA table_info(pick_candidate)")
    existing = {row[1] for row in res.fetchall()}
    if not existing:
        return          # Tabelle kommt gleich per create_all vollstaendig
    for name, ddl in (("ew_arm", "BOOLEAN"), ("p_erfolg", "FLOAT"),
                      ("wert", "FLOAT"), ("ew", "FLOAT"),
                      # v0.162.0 — welche Stufe im Kontrollarm gegriffen haette
                      ("haette_verworfen", "VARCHAR")):
        if name not in existing:
            await conn.exec_driver_sql(
                f"ALTER TABLE pick_candidate ADD COLUMN {name} {ddl}"
            )


async def _migrate_band_noise_columns(conn) -> None:
    """v0.131.0 — der belastbare Rauschwert neben dem S-Meter.

    ``s_meter_db`` liefert beim IC-7300 ueber hamlib einen festen Wert:
    275 Messungen ueber sechs Stunden, jede exakt -54 dB. Der RX-Pegel aus
    dem ALSA-Strom bewegt sich dagegen (gemessen -5,8 bis -8,4 dBFS). Alte
    Zeilen behalten NULL — sie enthalten ohnehin nur den konstanten Wert.
    """
    res = await conn.exec_driver_sql("PRAGMA table_info(band_noise)")
    rows = res.fetchall()
    existing = {row[1] for row in rows}
    if "rx_audio_dbfs" not in existing:
        await conn.exec_driver_sql(
            "ALTER TABLE band_noise ADD COLUMN rx_audio_dbfs FLOAT"
        )
    # 2026-09-13: s_meter_db darf NULL sein, sobald die Quelle als tot
    # erkannt ist. SQLite kann NOT NULL nicht per ALTER entfernen, also
    # bauen wir die Tabelle einmal um — nur wenn sie die alte Form hat.
    nicht_null = any(r[1] == "s_meter_db" and r[3] for r in rows)
    if nicht_null:
        await conn.exec_driver_sql("ALTER TABLE band_noise RENAME TO band_noise_alt")
        await conn.exec_driver_sql(
            "CREATE TABLE band_noise ("
            " id INTEGER NOT NULL PRIMARY KEY,"
            " ts DATETIME NOT NULL,"
            " band VARCHAR NOT NULL,"
            " freq_hz INTEGER NOT NULL,"
            " s_meter_db INTEGER,"
            " rx_audio_dbfs FLOAT)"
        )
        await conn.exec_driver_sql(
            "INSERT INTO band_noise (id, ts, band, freq_hz, s_meter_db, rx_audio_dbfs)"
            " SELECT id, ts, band, freq_hz, s_meter_db,"
            "        CASE WHEN 1=1 THEN rx_audio_dbfs END FROM band_noise_alt"
        )
        await conn.exec_driver_sql("DROP TABLE band_noise_alt")
        await conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_band_noise_ts ON band_noise (ts)"
        )
        await conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_band_noise_band ON band_noise (band)"
        )


async def _migrate_decode_columns(conn) -> None:
    """v0.66.3 — Decode-Mode fuer mode-aware Autopilot-Stats.

    Alte Zeilen behalten NULL. Der Autopilot nutzt nur neu gemessene,
    mode-getaggte Decodes; damit verfaelschen alte FT8/FT4-Mischfenster
    keine Nullproben.
    """
    res = await conn.exec_driver_sql("PRAGMA table_info(decode)")
    existing = {row[1] for row in res.fetchall()}
    if "mode" not in existing:
        await conn.exec_driver_sql("ALTER TABLE decode ADD COLUMN mode TEXT")
    # 2026-09-17 — Decoder-Stufe und Eingangszeit (alte Zeilen: NULL)
    for name, ddl in (("stufe", "INTEGER"), ("eingang_s", "FLOAT")):
        if existing and name not in existing:
            await conn.exec_driver_sql(f"ALTER TABLE decode ADD COLUMN {name} {ddl}")
    await conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_decode_mode ON decode (mode)"
    )
    await conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_decode_band_mode_ts ON decode (band, mode, ts)"
    )


async def _migrate_pick_attempt_columns(conn) -> None:
    """v0.31.0 — zusaetzliche Mess-Dimensionen fuer pick_attempt.

    Reine Telemetrie-Spalten (was_worked, was_new_dxcc, n_decodes,
    bail_reason). Tabelle existiert seit v0.30.0; hier additiv ergaenzt,
    damit eine v0.30-DB nach dem Deploy die neuen Felder bekommt ohne
    Datenverlust (alte Zeilen behalten NULL in den neuen Spalten).
    """
    res = await conn.exec_driver_sql("PRAGMA table_info(pick_attempt)")
    existing = {row[1] for row in res.fetchall()}
    cols = {
        "was_worked": "BOOLEAN",
        "was_new_dxcc": "BOOLEAN",
        "n_decodes": "INTEGER",
        "bail_reason": "TEXT",
        # v0.62.0 — Pick-Latenz + erweiterte Dimensionen (alle additiv).
        "pick_age_s": "FLOAT",
        "pick_kind": "TEXT",
        "freq_offset_hz": "INTEGER",
        "target_grid": "TEXT",
        "mode": "TEXT",
        "tx_power_w": "INTEGER",
        "n_resends": "INTEGER",
        "stale_slots": "INTEGER",
        # 2026-09-15 — CQ-Wiederholungen getrennt von den Report-
        # Wiederholungen (n_resends ist die Summe beider, siehe models.py).
        "n_cq_resends": "INTEGER",
        # v0.64.0 — letzte Tranche.
        "winning_tier": "TEXT",
        "n_candidates": "INTEGER",
        "was_tailend": "BOOLEAN",
        "hunt_priority": "TEXT",
        "psk_snr": "INTEGER",
        "qso_duration_s": "FLOAT",
        "our_snr_received": "INTEGER",
        "distance_km": "INTEGER",
        "continent": "TEXT",
        # 2026-09-07
        "reply_kind": "TEXT",
        # 2026-09-11 — kam die Entscheidung aus dem Vorab-Decode, und wie
        # spaet nach der Slot-Grenze ging die Aussendung tatsaechlich raus?
        "pre_decode": "BOOLEAN",
        "tx_offset_s": "FLOAT",
        # 2026-09-11 — galt in diesem Slot der Arm, der aussichtslose
        # Fernziele im Alleingang dem CQ-Fallback ueberlaesst?
        "fern_gate": "BOOLEAN",
        # 2026-09-12 — welche Quelle der Stunden-Tier in diesem Slot
        # benutzte: Zellen-Quote aus der Anruf-Telemetrie (1) oder die
        # alte Stundenliste aus der QSO-Tabelle (0).
        "zellen_arm": "BOOLEAN",
        # 2026-09-13 — das Rufzeichen wie auf dem Band, neben dem
        # normalisierten target_call. Ohne das verliert jede Verknuepfung
        # mit der QSO-Tabelle die portablen Stationen.
        "target_call_raw": "TEXT",
        # 2026-09-13 — nachtraeglich von "bailed" auf "completed" korrigiert.
        "nachgestempelt": "BOOLEAN",
        # 2026-09-14 — A/B des Filters "schwach ohne Empfangsbeleg".
        "schwach_arm": "BOOLEAN",
        # 2026-09-14 — permanenter Kontrollarm ohne Lohnt-sich-Gates.
        "kontroll_arm": "BOOLEAN",
        # 2026-09-14 — Erwartungswert-Arm (A/B gegen die Kette).
        "ew_arm": "BOOLEAN",
        # 2026-09-17 — Decoder-Stufe des ausloesenden Decodes.
        "ziel_stufe": "INTEGER",
    }
    for name, ddl in cols.items():
        if name not in existing:
            await conn.exec_driver_sql(
                f"ALTER TABLE pick_attempt ADD COLUMN {name} {ddl}"
            )


async def _migrate_station_callsign_column(conn) -> None:
    """v0.22.0 — station_callsign-Spalte fuer DX-Operating-Location.

    Wenn der Operator z.B. aus Kroatien als 9A/DK9XR sendet, wird das
    hier zum QSO-Zeitpunkt eingefroren. ADIF-Upload (QRZ + ClubLog)
    nutzt diesen Wert als station_callsign-Feld; user_callsign bleibt
    der Heimat-Call (DK9XR) fuer Multi-Op-Filter.
    """
    res = await conn.exec_driver_sql("PRAGMA table_info(qso)")
    existing = {row[1] for row in res.fetchall()}
    if "station_callsign" not in existing:
        await conn.exec_driver_sql(
            "ALTER TABLE qso ADD COLUMN station_callsign TEXT"
        )


async def _migrate_eqsl_columns(conn) -> None:
    """v0.152.0 — eQSL-Upload-Status je QSO, v0.154.0 LoTW dazu.

    Bestandszeilen starten mit uploaded=0. Das ist richtig so: Was vor dem
    ersten automatischen Lauf von Hand hochgeladen wurde, weist eQSL beim
    naechsten Versuch als Duplikat ab, und danach ist die Zeile sauber.
    Doppelte Karten kann es dabei nicht geben.
    """
    res = await conn.exec_driver_sql("PRAGMA table_info(qso)")
    existing = {row[1] for row in res.fetchall()}
    for name, ddl in (
        ("eqsl_uploaded", "BOOLEAN NOT NULL DEFAULT 0"),
        ("eqsl_upload_attempts", "INTEGER NOT NULL DEFAULT 0"),
        ("eqsl_last_attempt_at", "DATETIME"),
        # v0.154.0 — LoTW
        ("lotw_uploaded", "BOOLEAN NOT NULL DEFAULT 0"),
        ("lotw_upload_attempts", "INTEGER NOT NULL DEFAULT 0"),
        ("lotw_last_attempt_at", "DATETIME"),
    ):
        if name not in existing:
            await conn.exec_driver_sql(f"ALTER TABLE qso ADD COLUMN {name} {ddl}")


async def _migrate_clublog_columns(conn) -> None:
    """v0.21.0 — ClubLog-Logbook tracking columns (analog QRZ).

    ClubLog API liefert kein eigenes logbook_id zurueck — wir tracken
    nur uploaded/attempts/last_attempt damit der Drain-Loop weiss was
    noch offen ist und retry-throttling funktioniert.
    """
    res = await conn.exec_driver_sql("PRAGMA table_info(qso)")
    existing = {row[1] for row in res.fetchall()}
    additions = [
        ("clublog_uploaded",         "BOOLEAN NOT NULL DEFAULT 0"),
        ("clublog_upload_attempts",  "INTEGER NOT NULL DEFAULT 0"),
        ("clublog_last_attempt_at",  "DATETIME"),
        ("clublog_manual_export_batch", "TEXT"),
        ("clublog_manual_exported_at", "DATETIME"),
        ("clublog_manual_confirmed_at", "DATETIME"),
    ]
    for name, ddl in additions:
        if name not in existing:
            await conn.exec_driver_sql(f"ALTER TABLE qso ADD COLUMN {name} {ddl}")
    await conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_qso_clublog_manual_export_batch "
        "ON qso (clublog_manual_export_batch)"
    )


async def _migrate_qrz_columns(conn) -> None:
    """Add QRZ-logbook tracking columns to an existing qso table."""
    res = await conn.exec_driver_sql("PRAGMA table_info(qso)")
    existing = {row[1] for row in res.fetchall()}
    additions = [
        ("qrz_uploaded",         "BOOLEAN NOT NULL DEFAULT 0"),
        ("qrz_logbook_id",       "TEXT"),
        ("qrz_upload_attempts",  "INTEGER NOT NULL DEFAULT 0"),
        ("qrz_last_attempt_at",  "DATETIME"),
    ]
    for name, ddl in additions:
        if name not in existing:
            await conn.exec_driver_sql(f"ALTER TABLE qso ADD COLUMN {name} {ddl}")


async def _migrate_watchlist_source_column(conn) -> None:
    """v0.19.2 — Watchlist.source-Spalte ergaenzen.

    Bestehende Rows bekommen source='manual'. Auto-Adds vom
    DXpedition-Schedule-Loop setzen ab v0.19.2 source='ng3k_auto'.
    """
    res = await conn.exec_driver_sql("PRAGMA table_info(watchlist)")
    existing = {row[1] for row in res.fetchall()}
    if "source" not in existing:
        await conn.exec_driver_sql(
            "ALTER TABLE watchlist ADD COLUMN source TEXT DEFAULT 'manual'"
        )
        await conn.exec_driver_sql(
            "UPDATE watchlist SET source='manual' WHERE source IS NULL"
        )


async def _migrate_call_lists(conn) -> None:
    """Replace the old unique callsign with per-operator rows."""
    for model, columns in (
        (Blacklist, "call, user_callsign, added, reason"),
        (Watchlist, "call, user_callsign, added, note, last_alert_at, source"),
    ):
        table = model.__tablename__
        before = (await conn.exec_driver_sql(f"PRAGMA table_info({table})")).all()
        if any(column[1] == "id" for column in before):
            continue
        async with conn.begin_nested():
            old = f"{table}_old"
            await conn.exec_driver_sql(f"ALTER TABLE {table} RENAME TO {old}")
            # Index names are database-wide and the old table still holds them.
            await conn.exec_driver_sql(f"DROP INDEX IF EXISTS ix_{table}_user_callsign")
            await conn.run_sync(Base.metadata.tables[table].create)
            source = columns
            if model is Watchlist:
                source = ("call, CASE WHEN source = 'ng3k_auto' THEN NULL ELSE user_callsign END, "
                          "added, note, last_alert_at, COALESCE(source, 'manual')")
            await conn.exec_driver_sql(f"INSERT INTO {table} ({columns}) SELECT {source} FROM {old}")
            await conn.exec_driver_sql(f"DROP TABLE {old}")


async def _migrate_dxped_source_column(conn) -> None:
    """v0.19.1 — DxpeditionSchedule.source-Spalte ergaenzen.

    Bestehende Rows (alle vom User manuell eingegeben) bekommen
    source='manual'. Neue Auto-Importe vom NG3K-Loop werden mit
    source='ng3k' eingetragen.
    """
    res = await conn.exec_driver_sql("PRAGMA table_info(dxpedition_schedule)")
    existing = {row[1] for row in res.fetchall()}
    if "source" not in existing:
        await conn.exec_driver_sql(
            "ALTER TABLE dxpedition_schedule ADD COLUMN source TEXT DEFAULT 'manual'"
        )
        await conn.exec_driver_sql(
            "UPDATE dxpedition_schedule SET source='manual' WHERE source IS NULL"
        )


async def _migrate_mf_columns(conn) -> None:
    """Add Marinefunker mf_mfnr snapshot column + backfill existing rows.

    Sebastian 2026-05-26 v0.9.0: spiegelt qso.mf_mfnr Snapshot — beim
    Migrieren gehen wir durch alle existierenden QSOs, machen einen
    Live-Lookup gegen die aktuelle marinefunker.json und setzen mf_mfnr
    auf die aktuelle MFNr falls Match. Backfill ist einmalig pro DB —
    spaetere PDF-Updates aendern nichts mehr an den bereits gelogten
    Rows (Snapshot-Semantik).
    """
    res = await conn.exec_driver_sql("PRAGMA table_info(qso)")
    existing = {row[1] for row in res.fetchall()}
    if "mf_mfnr" in existing:
        return
    await conn.exec_driver_sql("ALTER TABLE qso ADD COLUMN mf_mfnr INTEGER")
    await conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_qso_mf_mfnr ON qso(mf_mfnr)"
    )
    # Backfill: alle existierenden QSOs gegen die aktuelle MF-Liste
    # matchen. Single-shot, idempotent.
    from ..integrations.mf_lookup import get_mf_lookup
    mf = get_mf_lookup()
    if len(mf) == 0:
        return
    res = await conn.exec_driver_sql("SELECT id, call FROM qso WHERE mf_mfnr IS NULL")
    matched = 0
    for row in res.fetchall():
        qso_id, call = row[0], row[1]
        if not call:
            continue
        member = mf.lookup(call)
        if member:
            await conn.exec_driver_sql(
                "UPDATE qso SET mf_mfnr = ? WHERE id = ?",
                (member.mfnr, qso_id),
            )
            matched += 1
    if matched > 0:
        print(f"[mf-backfill] markiert {matched} historische QSOs als Marinefunker")


async def _migrate_user_callsign_columns(conn, default_user_callsign: str | None) -> None:
    """Add user_callsign column to qso/blacklist/heard for Multi-Operator-
    Isolation (Sebastian 2026-05-23). Backfillt bestehende Rows mit dem
    default_user_callsign — bei single-operator-Bestand ist das genau
    der bisherige Operator, alle alten Daten bleiben sichtbar."""
    targets = ["qso", "blacklist", "heard"]
    for tbl in targets:
        res = await conn.exec_driver_sql(f"PRAGMA table_info({tbl})")
        existing = {row[1] for row in res.fetchall()}
        if "user_callsign" not in existing:
            await conn.exec_driver_sql(
                f"ALTER TABLE {tbl} ADD COLUMN user_callsign TEXT"
            )
            await conn.exec_driver_sql(
                f"CREATE INDEX IF NOT EXISTS ix_{tbl}_user_callsign "
                f"ON {tbl}(user_callsign)"
            )
        # Backfill: alle Rows ohne user_callsign bekommen den default
        if default_user_callsign:
            await conn.exec_driver_sql(
                f"UPDATE {tbl} SET user_callsign = ? WHERE user_callsign IS NULL",
                (default_user_callsign,),
            )


@contextlib.asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """Context manager yielding a new session, committed on success."""
    maker = get_sessionmaker()
    async with maker() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
