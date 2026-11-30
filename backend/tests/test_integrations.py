"""Tests for the integration clients.

HTTP-driven clients are tested with respx (httpx mocking). cty.dat is
tested against a small embedded snippet. Blitzortung is tested via
direct ingest of synthetic strikes — no network involved.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta

import pytest
import respx
from httpx import Response

from ft8_appliance.integrations import (
    AsyncTTLCache,
    BlitzortungClient,
    CircuitBreaker,
    CircuitOpenError,
    CtyDat,
    HamQslClient,
    HamQthClient,
    NtfyClient,
    PskReporterClient,
    QrzClient,
    Strike,
    haversine_km,
)


# ============================================================================
# base — cache + circuit breaker
# ============================================================================
async def test_ttl_cache_get_set() -> None:
    c: AsyncTTLCache[str] = AsyncTTLCache(ttl_s=60.0)
    assert await c.get("k") is None
    await c.set("k", "v")
    assert await c.get("k") == "v"


async def test_ttl_cache_expires_but_stale_still_available() -> None:
    c: AsyncTTLCache[str] = AsyncTTLCache(ttl_s=0.01)
    await c.set("k", "v")
    await asyncio.sleep(0.05)
    # fresh get returns None
    assert await c.get("k") is None
    # but stale still readable for graceful-degrade
    stale, is_stale = await c.get_stale_ok("k")
    assert stale == "v" and is_stale is True


async def test_circuit_breaker_trips_then_recovers() -> None:
    cb = CircuitBreaker(failure_threshold=2, cool_off_s=0.05)

    async def boom() -> str:
        raise RuntimeError("nope")

    async def fine() -> str:
        return "ok"

    for _ in range(2):
        with pytest.raises(RuntimeError):
            await cb.run(boom)
    # circuit now open
    with pytest.raises(CircuitOpenError):
        await cb.run(fine)
    # wait for cool-off, half-open allows trial
    await asyncio.sleep(0.07)
    assert await cb.run(fine) == "ok"
    assert cb.state == "closed"


# ============================================================================
# cty.dat
# ============================================================================
CTY_DAT_FIXTURE = """\
Fed. Rep. of Germany:           14:  28:  EU:   51.00:   -10.00:    -1.0:  DL:
    DA,DB,DC,DD,DE,DF,DG,DH,DI,DJ,DK,DL,DM,DN,DO,DP,DQ,DR,Y2,Y3,Y4,Y5,Y6,Y7,Y8,Y9;
United States:                   5:   8:  NA:   37.53:    91.66:     5.0:  K:
    AA,AB,AC,AD,AE,AF,AG,AI,AJ,AK,K,KA,KB,KC,KD,KE,KF,KG,KH,KI,KJ,KK,KL,KM,KN,KO,KP,
    KQ,KR,KS,KT,KU,KV,KW,KX,KY,KZ,N,NA,NB,NC,ND,NE,NF,NG,NH,NI,NJ,NK,NL,NM,NN,NO,NP,
    NQ,NR,NS,NT,NU,NV,NW,NX,NY,NZ,W,WA,WB,WC,WD,WE,WF,WG,WH,WI,WJ,WK,WL,WM,WN,WO,WP,
    WQ,WR,WS,WT,WU,WV,WW,WX,WY,WZ;
"""


def test_cty_dat_lookup_dl_call() -> None:
    cty = CtyDat.from_string(CTY_DAT_FIXTURE)
    r = cty.lookup("DK9XR")
    assert r is not None
    assert r.entity.continent == "EU"
    assert r.entity.name.startswith("Fed")
    assert r.matched_prefix == "DK"
    assert r.exact_match is False


def test_cty_dat_lookup_us_call() -> None:
    cty = CtyDat.from_string(CTY_DAT_FIXTURE)
    r = cty.lookup("W1AW")
    assert r is not None
    assert r.entity.continent == "NA"


def test_cty_dat_exact_call_overrides_prefix_only_for_that_call() -> None:
    cty = CtyDat.from_string(
        CTY_DAT_FIXTURE + "Hawaii:31:61:OC:21:157:10:KH6: KH6,=W1AW(31)[61];"
    )
    exact = cty.lookup("w1aw")
    assert exact is not None and exact.exact_match
    assert exact.entity.primary_prefix == "KH6"
    prefix = cty.lookup("W1AWX")
    assert prefix is not None and not prefix.exact_match
    assert prefix.entity.primary_prefix == "K"


def test_cty_dat_lookup_unknown() -> None:
    cty = CtyDat.from_string(CTY_DAT_FIXTURE)
    assert cty.lookup("ZZZZZ") is None


# ============================================================================
# QRZ
# ============================================================================
@respx.mock
async def test_qrz_session_login_and_callsign_lookup() -> None:
    respx.get("https://xmldata.qrz.com/xml/current/").mock(
        side_effect=[
            Response(
                200,
                text=(
                    '<?xml version="1.0"?>'
                    '<QRZDatabase xmlns="http://xmldata.qrz.com">'
                    "<Session><Key>ABCD1234</Key></Session>"
                    "</QRZDatabase>"
                ),
            ),
            Response(
                200,
                text=(
                    '<?xml version="1.0"?>'
                    '<QRZDatabase xmlns="http://xmldata.qrz.com">'
                    "<Callsign>"
                    "<call>W1AW</call>"
                    "<fname>HIRAM</fname><name>MAXIM</name>"
                    "<grid>FN31</grid><country>United States</country>"
                    "</Callsign>"
                    "</QRZDatabase>"
                ),
            ),
        ]
    )

    async with QrzClient(user="dk9xr", password="x"):
        client = QrzClient(user="dk9xr", password="x")
        rec = await client.callsign("W1AW")
        assert rec is not None
        assert rec.first_name == "HIRAM"
        assert rec.grid == "FN31"


# ============================================================================
# HamQTH
# ============================================================================
@respx.mock
async def test_hamqth_callsign_lookup() -> None:
    respx.get("https://www.hamqth.com/xml.php").mock(
        side_effect=[
            Response(
                200,
                text=(
                    '<?xml version="1.0"?>'
                    '<HamQTH xmlns="https://www.hamqth.com">'
                    "<session><session_id>SID-XYZ</session_id></session>"
                    "</HamQTH>"
                ),
            ),
            Response(
                200,
                text=(
                    '<?xml version="1.0"?>'
                    '<HamQTH xmlns="https://www.hamqth.com">'
                    "<search>"
                    "<callsign>DK9XR</callsign>"
                    "<nick>Seb</nick>"
                    "<grid>JN58td</grid>"
                    "<country>Germany</country>"
                    "</search>"
                    "</HamQTH>"
                ),
            ),
        ]
    )

    client = HamQthClient(user="x", password="y")
    rec = await client.callsign("DK9XR")
    assert rec is not None
    assert rec.name == "Seb"
    assert rec.grid == "JN58td"


# ============================================================================
# HamQSL solar
# ============================================================================
@respx.mock
async def test_hamqsl_solar_parses_n0nbh_format() -> None:
    respx.get("https://www.hamqsl.com/solarxml.php").mock(
        return_value=Response(
            200,
            text=(
                "<solar><solardata>"
                "<solarflux>150</solarflux>"
                "<aindex>12</aindex>"
                "<kindex>3</kindex>"
                "<sunspots>140</sunspots>"
                "<xray>C1.2</xray>"
                "<aurora>4</aurora>"
                "<updated>2026-05-15 12:00 GMT</updated>"
                "</solardata></solar>"
            ),
        )
    )
    client = HamQslClient()
    sd = await client.solar()
    assert sd is not None
    assert sd.sfi == 150
    assert sd.k_index == 3
    assert sd.x_ray == "C1.2"


@respx.mock
async def test_hamqsl_returns_stale_on_error() -> None:
    # First call succeeds, populates cache; second call fails — should
    # return stale instead of None.
    respx.get("https://www.hamqsl.com/solarxml.php").mock(
        side_effect=[
            Response(
                200,
                text=(
                    "<solar><solardata>"
                    "<solarflux>100</solarflux></solardata></solar>"
                ),
            ),
            Response(500),
        ]
    )
    client = HamQslClient(cache_ttl_s=0.01)
    first = await client.solar()
    assert first is not None and first.sfi == 100
    await asyncio.sleep(0.05)  # let cache go stale
    second = await client.solar()
    assert second is not None and second.sfi == 100  # fell back to stale


# ============================================================================
# PSK Reporter download
# ============================================================================
@respx.mock
async def test_psk_reporter_who_heard_me() -> None:
    route = respx.get("https://pskreporter.info/cgi-bin/pskquery5.pl").mock(
        return_value=Response(
            200,
            text=(
                "<receptionReports>"
                '<receptionReport receiverCallsign="JA1ABC" receiverLocator="PM95"'
                ' sNR="-10" frequency="14076000" mode="FT8" flowStartSeconds="1700000000"/>'
                '<receptionReport receiverCallsign="VK6XYZ" receiverLocator="OF87"'
                ' sNR="-22" frequency="14076000" mode="FT8" flowStartSeconds="1700001000"/>'
                "</receptionReports>"
            ),
        )
    )
    client = PskReporterClient()
    rs = await client.who_heard_me("DK9XR", hours=6, mode="FT4")
    assert len(rs) == 2
    assert rs[0].rx_call == "JA1ABC"
    assert rs[0].band == "20m"
    assert route.calls.last.request.url.params["mode"] == "FT4"


async def test_psk_reporter_upload_deduplicates_per_call_band_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = PskReporterClient(my_call="DK9XR", my_grid="JN58TD")
    client._next_flush_at = time.time() + 3600
    built: list[list[object]] = []

    def fake_build(spots: list[object]) -> bytes:
        built.append(spots)
        return b"packet"

    monkeypatch.setattr(client, "_build_ipfix_packet", fake_build)
    monkeypatch.setattr(client, "_send_udp", lambda packet: None)

    decoded_at = datetime(2026, 6, 14, 12, 0, tzinfo=UTC)
    await client.upload_decode(
        sender_call="ja1abc",
        sender_grid=None,
        rx_callsign="DK9XR",
        snr_db=-18,
        band_hz=21_140_000,
        mode="FT4",
        decoded_at=decoded_at,
    )
    await client.upload_decode(
        sender_call="JA1ABC",
        sender_grid="PM95",
        rx_callsign="DK9XR",
        snr_db=-8,
        band_hz=21_140_850,
        mode="FT4",
        decoded_at=decoded_at + timedelta(seconds=15),
    )
    await client.upload_decode(
        sender_call="JA1ABC",
        sender_grid="PM95",
        rx_callsign="DK9XR",
        snr_db=-10,
        band_hz=21_074_000,
        mode="FT8",
        decoded_at=decoded_at + timedelta(seconds=30),
    )

    await client._flush()

    assert len(built) == 1
    spots = built[0]
    assert len(spots) == 2
    ft4 = [s for s in spots if s.mode == "FT4"][0]
    assert ft4.sender_call == "JA1ABC"
    assert ft4.sender_grid == "PM95"
    assert ft4.snr_db == -8


async def test_psk_reporter_upload_splits_large_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = PskReporterClient(my_call="DK9XR", my_grid="JN58TD")
    client._next_flush_at = time.time() + 3600
    chunk_sizes: list[int] = []

    def fake_build(spots: list[object]) -> bytes:
        chunk_sizes.append(len(spots))
        return b"packet"

    monkeypatch.setattr(client, "_build_ipfix_packet", fake_build)
    monkeypatch.setattr(client, "_send_udp", lambda packet: None)

    for idx in range(170):
        await client.upload_decode(
            sender_call=f"K{idx:03d}AA",
            sender_grid="FN31",
            rx_callsign="DK9XR",
            snr_db=-12,
            band_hz=14_074_000,
            mode="FT8",
            decoded_at=datetime(2026, 6, 14, 12, 0, tzinfo=UTC),
        )

    await client._flush()

    assert chunk_sizes == [80, 80, 10]


async def test_psk_reporter_upload_is_noop_when_disabled() -> None:
    client = PskReporterClient(enabled=False)
    await client.upload_decode(
        sender_call="DK9XR",
        sender_grid="JN58td",
        rx_callsign="W1AW",
        snr_db=-10,
        band_hz=14_076_000,
    )
    # no exception = pass


# ============================================================================
# ntfy
# ============================================================================
@respx.mock
async def test_ntfy_post_sends_json_body() -> None:
    # notify() postet einen JSON-Body an den Server-Root "/", nicht an
    # /<topic> mit Header-Feldern. Mock + Asserts an der echten Form.
    import json as _json

    route = respx.post("https://ntfy.sh/").mock(return_value=Response(200))
    client = NtfyClient(topic="my-topic")
    ok = await client.notify("hello", title="FT8", priority="high", tags=["radio"])
    assert ok is True
    assert route.called
    body = _json.loads(route.calls.last.request.content)
    assert body["topic"] == "my-topic"
    assert body["message"] == "hello"
    assert body["title"] == "FT8"
    assert body["tags"] == ["radio"]
    assert "priority" in body  # auf int gemappt


async def test_ntfy_disabled_when_no_topic() -> None:
    client = NtfyClient(topic=None)
    assert await client.notify("ignored") is False


def test_mf_lookup_all_members_importable() -> None:
    """Regression (v0.42.0): der Orchestrator importierte
    ``from ...mf_lookup import all_members`` — die Funktion existierte aber
    nie → ImportError, vom try/except verschluckt → die Marine-Tiers
    (Prio #4/#5) waren still tot. Gefunden im mypy-attr-defined-Audit."""
    from ft8_appliance.integrations.mf_lookup import MfMember, all_members

    members = all_members()
    assert isinstance(members, list)
    for m in members[:3]:
        assert isinstance(m, MfMember)
        assert m.call


def test_dxspot_has_band() -> None:
    """Regression (v0.42.0): Orchestrator griff auf ``spot.band`` zu, das
    DxSpot nie hatte → Crash bei DX-Cluster-Spots."""
    from datetime import UTC, datetime

    from ft8_appliance.integrations.dx_cluster import DxSpot

    spot = DxSpot(ts=datetime.now(UTC), spotter="X", freq_hz=14_074_000,
                  spotted="Y", comment="")
    assert spot.band == "20m"


def test_orchestrator_only_calls_real_ntfy_methods() -> None:
    """Regression-Guard (v0.41.0): der Orchestrator rief 4x ``ntfy.push(...)``
    auf — eine Methode die es NIE gab (heisst ``notify``). In den Tests ist
    ntfy gemockt, daher schluckte ein Mock den AttributeError und ALLE Pushes
    (Watchlist, Sturmwarnung, DXpedition, Country-Mismatch) scheiterten still
    erst zur Laufzeit. Aufgeflogen waehrend eines Gewitters 1 km vom QTH.

    Dieser Test scannt die Orchestrator-Quelle nach ``ntfy.<methode>(`` und
    stellt sicher, dass jede aufgerufene Methode real auf NtfyClient existiert.
    """
    import re
    from pathlib import Path

    from ft8_appliance.integrations.ntfy import NtfyClient

    src = (Path(__file__).resolve().parent.parent
           / "ft8_appliance" / "runtime" / "orchestrator.py").read_text()
    # Immediate '(' (kein Whitespace) → echte Aufrufe, nicht der Domain-String
    # "ntfy.sh (...)" in Kommentaren/URLs.
    called = set(re.findall(r"\bntfy\.([a-z_]+)\(", src))
    assert called, "kein ntfy-Aufruf gefunden — Test-Annahme kaputt?"
    missing = [m for m in called if not hasattr(NtfyClient, m)]
    assert not missing, f"Orchestrator ruft nicht-existente NtfyClient-Methoden: {missing}"


# ============================================================================
# Pre-Flight setup check — QRZ STATUS + ClubLog watch.php (v0.28.0)
# ============================================================================
@respx.mock
async def test_qrz_status_ok_parses_book_info() -> None:
    from ft8_appliance.integrations import qrz_logbook
    route = respx.post("https://logbook.qrz.com/api").mock(
        return_value=Response(
            200,
            text="RESULT=OK&CALLSIGN=DO3XR/AM&BOOK_NAME=DO3XR%20AM&COUNT=42&DXCC_COUNT=7",
        )
    )
    st = await qrz_logbook.status("KEY123")
    assert st.ok is True
    assert st.callsign == "DO3XR/AM"
    assert st.book_name == "DO3XR AM"
    assert st.qso_count == 42
    assert st.dxcc_count == 7
    assert route.call_count == 1  # single-shot


@respx.mock
async def test_qrz_status_bad_key() -> None:
    from ft8_appliance.integrations import qrz_logbook
    respx.post("https://logbook.qrz.com/api").mock(
        return_value=Response(200, text="RESULT=AUTH&REASON=invalid+api+key")
    )
    st = await qrz_logbook.status("WRONG")
    assert st.ok is False
    assert "invalid" in (st.reason or "")


@respx.mock
async def test_clublog_check_registered_true() -> None:
    from ft8_appliance.integrations import clublog
    route = respx.get("https://clublog.org/watch.php").mock(
        return_value=Response(200, json={"clublog_user": True, "call": "DO3XR/AM"})
    )
    reg = await clublog.check_callsign_registered("DO3XR/AM", "APIKEY")
    assert reg.ok is True
    assert reg.registered is True
    assert route.call_count == 1  # single-shot — ClubLog firewall


@respx.mock
async def test_clublog_check_registered_false() -> None:
    from ft8_appliance.integrations import clublog
    respx.get("https://clublog.org/watch.php").mock(
        return_value=Response(200, json={"clublog_user": False})
    )
    reg = await clublog.check_callsign_registered("VK/DO3XR", "APIKEY")
    assert reg.ok is True
    assert reg.registered is False


# ============================================================================
# Blitzortung
# ============================================================================
def test_haversine_known_distance() -> None:
    # Nuremberg to Munich is ~150 km
    nbg = (49.45, 11.08)
    muc = (48.14, 11.58)
    d = haversine_km(nbg, muc)
    assert 140 < d < 160


def test_blitzortung_alarm_within_radius() -> None:
    bz = BlitzortungClient(alarm_radius_km=30)
    here = (49.45, 11.08)
    far = Strike(ts=datetime.now(UTC), lat=48.14, lon=11.58)  # 150km
    near = Strike(ts=datetime.now(UTC), lat=49.50, lon=11.10)  # ~6km
    bz.ingest(far)
    assert bz.is_storm_nearby(here) is False
    bz.ingest(near)
    assert bz.is_storm_nearby(here) is True


def test_blitzortung_prunes_old_strikes() -> None:
    bz = BlitzortungClient(alarm_radius_km=30, retention_minutes=10)
    old = Strike(
        ts=datetime.now(UTC) - timedelta(minutes=20),
        lat=49.50,
        lon=11.10,
    )
    bz.ingest(old)
    assert bz.nearest_strike_km((49.45, 11.08)) is None
