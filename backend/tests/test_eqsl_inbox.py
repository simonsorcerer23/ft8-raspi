"""eQSL-Posteingang: ADIF lesen, Bilder holen, Tempolimit einhalten.

Der Posteingang ist die Gegenrichtung zum Upload. Zwei Eigenheiten der
Schnittstelle bestimmen den Entwurf und werden hier festgehalten:

* Beide Aufrufe antworten mit **HTML**, nicht mit den Nutzdaten. Erfolg
  erkennt man an einem Satz bzw. am ``<img src=…>``; wer auf HTTP 200
  prueft, haelt eine Fehlerseite fuer eine Karte.
* Die Bildadresse ist **fluechtig** — sie wird nach Stunden abgeraeumt.
  Deshalb muessen die Bytes lokal landen, und deshalb darf kein Aufrufer
  die eQSL-Adresse weiterreichen.
"""
from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest

from ft8_appliance.integrations.eqsl_inbox import (
    MINDESTABSTAND_S,
    EqslInboxError,
    Karteneintrag,
    hole_inbox,
    hole_karte,
    lies_adif,
)

ADIF = (
    "eQSL.cc DownloadInBox\n<ADIF_Ver:5>3.1.6\n<eoh>\n"
    "<CALL:5>TA1CQ<QSO_DATE:8>20260916<TIME_ON:6>062000<BAND:3>20M"
    "<MODE:3>FT8<EQSL_QSL_RCVD:1>Y<EQSL_QSLRDATE:8>20260916"
    "<GRIDSQUARE:4>KN41<QSLMSG:13>73 und danke!<eor>\n"
    "<CALL:5>W3FOX<QSO_DATE:8>20260915<TIME_ON:4>1830<BAND:3>17M"
    "<MODE:3>FT8<EQSL_QSLRDATE:8>20260916<eor>\n"
)


# --------------------------------------------------------------- ADIF

def test_liest_die_eintraege() -> None:
    e = lies_adif(ADIF)
    assert [k.call for k in e] == ["TA1CQ", "W3FOX"]
    assert e[0].band == "20M" and e[0].mode == "FT8"
    assert e[0].gridsquare == "KN41"
    assert e[0].nachricht == "73 und danke!"


def test_zeit_wird_auf_vier_stellen_gekuerzt() -> None:
    """eQSL liefert TIME_ON mal mit, mal ohne Sekunden. Der Abruf des
    Bildes will HH und MM getrennt — eine sechsstellige Zeit haette
    dort die Sekunden als Minuten eingesetzt."""
    e = lies_adif(ADIF)
    assert e[0].time_on == "0620"
    assert e[1].time_on == "1830"


def test_satz_ohne_pflichtfelder_faellt_weg() -> None:
    """Ohne Rufzeichen, Datum und Zeit laesst sich das Bild spaeter gar
    nicht anfordern — so ein Satz darf gar nicht erst in die Liste."""
    kaputt = "<eoh>\n<BAND:3>20M<MODE:3>FT8<eor>\n" + ADIF.split("<eoh>", 1)[1]
    assert len(lies_adif(kaputt)) == 2


def test_falsche_laengenangabe_verwirft_das_feld() -> None:
    """Eine zu grosse Laenge zieht das naechste Tag in den Wert. Ohne
    Schutz stuende ein "<" im Rufzeichen — und damit im Dateinamen des
    gespeicherten Bildes. Aufgefallen an eigenen Testdaten, in denen
    CALL:6 fuer ein fuenfstelliges Rufzeichen stand."""
    kaputt = ("<eoh>\n<CALL:6>TA1CQ<QSO_DATE:8>20260916<TIME_ON:4>0620"
              "<BAND:3>20M<MODE:3>FT8<eor>\n")
    assert lies_adif(kaputt) == []


def test_schluessel_ist_eindeutig_je_verbindung() -> None:
    a, b = lies_adif(ADIF)
    assert a.schluessel != b.schluessel
    assert a.schluessel == "TA1CQ_20260916_0620_20M_FT8"


def test_adif_ohne_kopf_wird_auch_gelesen() -> None:
    ohne = ADIF.split("<eoh>", 1)[1]
    assert len(lies_adif(ohne)) == 2


# ------------------------------------------------------------ Inbox

def _client(monkeypatch, handler) -> None:
    transport = httpx.MockTransport(handler)
    echt = httpx.AsyncClient

    class Gemockt(echt):  # type: ignore[misc,valid-type]
        def __init__(self, *a, **kw):
            kw["transport"] = transport
            super().__init__(*a, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", Gemockt)


@pytest.mark.asyncio
async def test_inbox_folgt_dem_link_aus_der_antwort(monkeypatch) -> None:
    """Die Ordnerstruktur darf laut Spezifikation nicht gebaut werden —
    eQSL hat sie 2019 verschoben. Also dem Link folgen."""
    gesehen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        gesehen.append(str(req.url))
        if "DownloadInBox" in str(req.url):
            return httpx.Response(200, text=(
                "<html>Your ADIF log file has been built<br>"
                '<a href="../DownloadedFiles/abc123.adi">ADI</a></html>'))
        return httpx.Response(200, text=ADIF)

    _client(monkeypatch, handler)
    e = await hole_inbox("DK9XR", "geheim")
    assert len(e) == 2
    assert "DownloadedFiles/abc123.adi" in gesehen[1]


@pytest.mark.asyncio
async def test_inbox_ohne_erfolgsmeldung_ist_hart(monkeypatch) -> None:
    """HTTP 200 mit Fehlertext ist der Normalfall bei eQSL. Wer nur den
    Statuscode prueft, haelt eine Fehlerseite fuer einen Posteingang."""
    _client(monkeypatch, lambda r: httpx.Response(
        200, text="<html><body>Bad username or password</body></html>"))
    with pytest.raises(EqslInboxError) as exc:
        await hole_inbox("DK9XR", "falsch")
    assert exc.value.hart is True
    assert "Bad username" in str(exc.value)


@pytest.mark.asyncio
async def test_rcvdsince_filtert_auf_den_eingang(monkeypatch) -> None:
    """Nicht auf das QSO-Datum: eine Bestaetigung von heute kann eine
    Verbindung von 1976 betreffen — und genau solche stehen im Log."""
    gesehen: list[httpx.URL] = []

    def handler(req: httpx.Request) -> httpx.Response:
        gesehen.append(req.url)
        if "DownloadInBox" in str(req.url):
            return httpx.Response(200, text=(
                'Your ADIF log file has been built <a href="x.adi">a</a>'))
        return httpx.Response(200, text=ADIF)

    _client(monkeypatch, handler)
    await hole_inbox("DK9XR", "geheim",
                     seit=datetime(2026, 9, 15, 6, 30, tzinfo=UTC))
    assert gesehen[0].params["RcvdSince"] == "202609150630"


# ------------------------------------------------------------ Karte

EINTRAG = Karteneintrag("TA1CQ", "20260916", "0620", "20M", "FT8",
                        "20260916", "KN41", None)


@pytest.mark.asyncio
async def test_karte_laedt_die_bytes_statt_der_adresse(monkeypatch) -> None:
    """Die Adresse wird nach Stunden abgeraeumt — wer sie weiterreicht,
    zeigt bald ins Leere. Also die Bytes holen."""
    def handler(req: httpx.Request) -> httpx.Response:
        if "GeteQSL" in str(req.url):
            return httpx.Response(200, text='<html><IMG SRC="/tmp/x9.JPG"></html>')
        return httpx.Response(200, content=b"\xff\xd8JPEGDATA",
                              headers={"content-type": "image/jpeg"})

    _client(monkeypatch, handler)
    daten, typ = await hole_karte("DK9XR", "geheim", EINTRAG)
    assert daten == b"\xff\xd8JPEGDATA"
    assert typ == "image/jpeg"


@pytest.mark.asyncio
async def test_zurueckgewiesene_karte_ist_hart(monkeypatch) -> None:
    """Die kommt nie — ein zweiter Versuch waere verschwendetes Tempo
    aus einem Kontingent von sechs Karten je Minute."""
    _client(monkeypatch, lambda r: httpx.Response(
        200, text="<html>Error: That QSO has been Rejected by DK9XR</html>"))
    with pytest.raises(EqslInboxError) as exc:
        await hole_karte("DK9XR", "geheim", EINTRAG)
    assert exc.value.hart is True


@pytest.mark.asyncio
async def test_kein_eintrag_gefunden_ist_hart(monkeypatch) -> None:
    _client(monkeypatch, lambda r: httpx.Response(
        200, text="<html>Error: I cannot find that log entry</html>"))
    with pytest.raises(EqslInboxError) as exc:
        await hole_karte("DK9XR", "geheim", EINTRAG)
    assert exc.value.hart is True


@pytest.mark.asyncio
async def test_drosselung_ist_weich(monkeypatch) -> None:
    """eQSL drosselt bei Ueberlast selbst und sagt es im Kommentar. Das
    ist kein Fehler der Karte, sondern die Bitte, langsamer zu machen."""
    _client(monkeypatch, lambda r: httpx.Response(
        200, text="<!-- Warning: Processor Overload - Throttling invoked -->"))
    with pytest.raises(EqslInboxError) as exc:
        await hole_karte("DK9XR", "geheim", EINTRAG)
    assert exc.value.hart is False


@pytest.mark.asyncio
async def test_nichtbild_wird_abgelehnt(monkeypatch) -> None:
    """Wenn hinter der Adresse HTML steckt, waere es als Karte gespeichert
    worden und die Galerie zeigte ein kaputtes Bild."""
    def handler(req: httpx.Request) -> httpx.Response:
        if "GeteQSL" in str(req.url):
            return httpx.Response(200, text='<IMG SRC="/tmp/x.JPG">')
        return httpx.Response(200, text="<html>weg</html>",
                              headers={"content-type": "text/html"})

    _client(monkeypatch, handler)
    with pytest.raises(EqslInboxError) as exc:
        await hole_karte("DK9XR", "geheim", EINTRAG)
    assert exc.value.hart is True


@pytest.mark.asyncio
async def test_alle_pflichtparameter_gehen_mit(monkeypatch) -> None:
    """Fehlt einer, antwortet eQSL mit "Missing …" — und zwar erst nach
    dem Aufruf, also auf Kosten des Tempolimits."""
    gesehen: list[httpx.URL] = []

    def handler(req: httpx.Request) -> httpx.Response:
        gesehen.append(req.url)
        if "GeteQSL" in str(req.url):
            return httpx.Response(200, text='<IMG SRC="/tmp/x.JPG">')
        return httpx.Response(200, content=b"x", headers={"content-type": "image/jpeg"})

    _client(monkeypatch, handler)
    await hole_karte("DK9XR", "geheim", EINTRAG)
    p = gesehen[0].params
    for feld in ("Username", "Password", "CallsignFrom", "QSOYear", "QSOMonth",
                 "QSODay", "QSOHour", "QSOMinute", "QSOBand", "QSOMode"):
        assert p.get(feld), f"{feld} fehlt im Aufruf"
    assert p["QSOYear"] == "2026" and p["QSOHour"] == "06" and p["QSOMinute"] == "20"


def test_tempolimit_haelt_die_vorgabe_ein() -> None:
    """eQSL verlangt LANGSAMER als sechs je Minute — also mehr als zehn
    Sekunden Abstand, nicht genau zehn."""
    assert MINDESTABSTAND_S > 10.0


# ------------------------------------------- Persistenz (Regression)

def test_transaktion_haelt_nicht_die_ganze_runde() -> None:
    """Je Karte eine eigene Sitzung, sonst kostet ein Neustart alles.

    Der erste Entwurf hielt eine Sitzung ueber die ganze Runde offen —
    25 Karten zu je zwoelf Sekunden sind fuenf Minuten. Das naechste
    Self-Update fiel mitten hinein: 23 Bilder lagen auf der Platte, die
    Datenbank kannte keines davon. Der Schlaf zwischen zwei Karten darf
    deshalb nicht innerhalb von ``session_scope`` liegen.
    """
    from pathlib import Path
    quelle = (Path(__file__).resolve().parents[1]
              / "ft8_appliance" / "runtime" / "orchestrator.py").read_text()
    rumpf = quelle.split("async def _qsl_bilder_nachholen", 1)[1]
    rumpf = rumpf.split("async def _qsl_waisen_einsammeln", 1)[0]

    # Die Schleife ueber die Auftraege darf keine offene Sitzung umspannen:
    # zwischen "async with session_scope" und dem Schlaf darf kein
    # "for ... in auftraege" liegen.
    schleife = rumpf.index("for karten_id, callsign, eintrag in auftraege")
    schlaf = rumpf.index("await asyncio.sleep(MINDESTABSTAND_S)")
    offene = [i for i in range(len(rumpf))
              if rumpf.startswith("async with session_scope()", i)]
    dazwischen = [i for i in offene if schleife < i < schlaf]
    assert dazwischen, "keine Sitzung je Karte — wird ueberhaupt gespeichert?"
    # ... und die letzte davon muss VOR dem Schlaf wieder geschlossen sein,
    # was hier heisst: der Schlaf steht auf geringerer Einrueckung.
    zeile_schlaf = rumpf.rfind("\n", 0, schlaf)
    einzug_schlaf = schlaf - zeile_schlaf - 1
    zeile_sitzung = rumpf.rfind("\n", 0, dazwischen[-1])
    einzug_sitzung = dazwischen[-1] - zeile_sitzung - 1
    assert einzug_schlaf <= einzug_sitzung, (
        "der Schlaf liegt in der offenen Sitzung — "
        f"Einzug {einzug_schlaf} gegen {einzug_sitzung}")


def test_waisen_einsammeln_ist_verdrahtet() -> None:
    """Sonst holt der naechste Lauf dieselben Bilder erneut — auf Kosten
    eines Kontingents von sechs Karten je Minute."""
    from pathlib import Path
    quelle = (Path(__file__).resolve().parents[1]
              / "ft8_appliance" / "runtime" / "orchestrator.py").read_text()
    assert "async def _qsl_waisen_einsammeln" in quelle
    loop = quelle.split("async def _qsl_inbox_loop", 1)[1].split("async def", 1)[0]
    assert "_qsl_waisen_einsammeln" in loop, "wird im Loop nie gerufen"


# ------------------------------------------------ Gruppierung je Station

@pytest.mark.asyncio
async def test_gruppiert_zeigt_je_station_eine_karte(tmp_path) -> None:
    """Eine Station schickt je Verbindung eine Karte, aber immer dasselbe
    Motiv — ungruppiert stand EC3A achtundzwanzigmal in der Galerie.

    Und die Auswahl darf nicht beliebig sein: Hat eine der Karten schon
    ein Bild, muss genau die gezeigt werden. Sonst sieht der Betrachter
    'Bild folgt', obwohl eines dalaege.
    """
    from sqlalchemy import case, func, literal_column, select

    from ft8_appliance.db import models as m
    from ft8_appliance.db.session import init_engine, session_scope

    eng = init_engine(tmp_path / "q.sqlite")
    async with eng.begin() as c:
        await c.run_sync(m.Base.metadata.create_all)
    async with session_scope() as s:
        # EC3A dreimal: die juengste OHNE Bild, eine aeltere MIT.
        s.add(m.QslKarte(schluessel="EC3A_A", call="EC3A", qso_date="20260901",
                         time_on="1000", band="20M", mode="FT8",
                         user_callsign="DK9XR", empfangen_am="20260914"))
        s.add(m.QslKarte(schluessel="EC3A_B", call="EC3A", qso_date="20260902",
                         time_on="1100", band="20M", mode="FT8",
                         user_callsign="DK9XR", empfangen_am="20260913",
                         datei="2026/EC3A_B.jpg", medientyp="image/jpeg"))
        s.add(m.QslKarte(schluessel="EC3A_C", call="EC3A", qso_date="20260903",
                         time_on="1200", band="17M", mode="FT8",
                         user_callsign="DK9XR", empfangen_am="20260912"))
        s.add(m.QslKarte(schluessel="W3FOX_A", call="W3FOX", qso_date="20260905",
                         time_on="0900", band="17M", mode="FT8",
                         user_callsign="DK9XR", empfangen_am="20260915",
                         datei="2026/W3FOX_A.jpg"))

    async with session_scope() as s:
        rang = func.row_number().over(
            partition_by=m.QslKarte.call,
            order_by=[case((m.QslKarte.datei.is_(None), 1), else_=0),
                      m.QslKarte.empfangen_am.desc(), m.QslKarte.id.desc()],
        ).label("rang")
        wie_viele = func.count().over(partition_by=m.QslKarte.call).label("wie_viele")
        unter = select(m.QslKarte, rang, wie_viele).subquery()
        aussen = (select(unter).where(literal_column("rang") == 1)
                  .order_by(unter.c.empfangen_am.desc(), unter.c.id.desc()))
        zeilen = [z._mapping for z in (await s.execute(aussen)).all()]

    assert len(zeilen) == 2, "je Station genau eine Kachel"
    je_call = {z["call"]: z for z in zeilen}
    assert je_call["EC3A"]["wie_viele"] == 3
    # Die bebilderte gewinnt, obwohl eine juengere ohne Bild existiert.
    assert je_call["EC3A"]["schluessel"] == "EC3A_B"
    assert je_call["W3FOX"]["wie_viele"] == 1


@pytest.mark.asyncio
async def test_liste_wird_etwa_stuendlich_abgeglichen(monkeypatch) -> None:
    """Bis 18.09. zweimal am Tag: Eine Karte vom QSO-Tag erschien dann bis zu
    zwoelf Stunden spaeter auf dk9xr.de. Gezaehlt wird ueber einen simulierten
    Tag, mit einer Uhr, die nur beim Schlafen und beim Bilderholen laeuft."""
    import asyncio
    import types

    from ft8_appliance.runtime import orchestrator as orch_mod
    from ft8_appliance.runtime.orchestrator import Orchestrator

    uhr = [0.0]
    abgleiche: list[float] = []

    async def schlafen(s: float) -> None:
        uhr[0] += s
        if uhr[0] > 86400:
            raise asyncio.CancelledError

    async def abgleichen(op) -> None:
        abgleiche.append(uhr[0])

    async def bilder() -> None:
        uhr[0] += 25 * 12      # eine Runde Bilder mit Tempolimit

    async def nichts() -> None:
        return None

    monkeypatch.setattr(orch_mod.asyncio, "sleep", schlafen)
    monkeypatch.setattr(orch_mod.time, "monotonic", lambda: uhr[0])
    o = types.SimpleNamespace(
        config=types.SimpleNamespace(operators=[
            types.SimpleNamespace(eqsl_user="DK9XR", eqsl_password="x")]),
        _QSL_LISTE_INTERVALL_S=Orchestrator._QSL_LISTE_INTERVALL_S,
        _QSL_RUNDE_PAUSE_S=Orchestrator._QSL_RUNDE_PAUSE_S,
        _qsl_liste_abgleichen=abgleichen, _qsl_bilder_nachholen=bilder,
        _qsl_waisen_einsammeln=nichts,
    )
    o._qsl_operatoren = lambda: list(o.config.operators)
    with pytest.raises(asyncio.CancelledError):
        await Orchestrator._qsl_inbox_loop(o)
    abstaende = [b - a for a, b in zip(abgleiche, abgleiche[1:])]
    assert len(abgleiche) >= 18, abgleiche
    assert max(abstaende) <= 75 * 60


async def test_ambiguous_legacy_qsl_picture_is_not_assigned(tmp_path) -> None:
    from types import SimpleNamespace
    from sqlalchemy import select

    from ft8_appliance.db import session_scope
    from ft8_appliance.db.models import QslKarte
    from ft8_appliance.db.session import create_all, init_engine
    from ft8_appliance.runtime.orchestrator import Orchestrator

    init_engine(tmp_path / "qso.sqlite")
    await create_all(default_user_callsign="DK9XR")
    wurzel = tmp_path / "qsl"
    legacy = wurzel / "2026" / "EA5KB_20261130_1000_20M_FT8.jpg"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"nicht eindeutig")
    async with session_scope() as s:
        for index, owner in enumerate(("DK9XR", "DO3XR"), start=1):
            key = legacy.stem if index == 1 else f"{legacy.stem}|{owner}"
            s.add(QslKarte(id=index, schluessel=key, call="EA5KB", qso_date="20261130",
                          time_on="1000", band="20M", mode="FT8", user_callsign=owner))
    neu = wurzel / "DO3XR" / "2026" / "2.jpg"
    neu.parent.mkdir(parents=True)
    neu.write_bytes(b"eindeutig")
    o = SimpleNamespace(qsl_verzeichnis=lambda: wurzel)
    assert await Orchestrator._qsl_waisen_einsammeln(o) == 1
    async with session_scope() as s:
        bilder = list((await s.execute(select(QslKarte.datei).order_by(QslKarte.id))).scalars())
    assert bilder == [None, "DO3XR/2026/2.jpg"]
