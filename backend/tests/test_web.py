"""HTTP-level tests for the FastAPI app.

Uses FastAPI's TestClient so no port-binding / event-loop dance needed.
A fake orchestrator is attached so the status/control endpoints have
something concrete to talk to without the full async machinery.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest
from fastapi.testclient import TestClient

from ft8_appliance.gps import GpsSnapshot
from ft8_appliance.rig import RigSnapshot
from ft8_appliance.runtime import OrchestratorStatus
from ft8_appliance.statemachine import HardwareState
from ft8_appliance.web import create_app


class _FakeGps:
    snapshot = GpsSnapshot(mode=3, lat=49.5, lon=11.0, sats_seen=10, sats_used=8)


class _FakeStateMachine:
    class _State:
        name = "IDLE"
    class _Ctx:
        my_grid = "JN58td"
        last_lock_reason = None
        cq_count = 0
        pile_up_calls: set = set()
        active_continent_hours: set = set()
    state = _State()
    ctx = _Ctx()


class _FakeIntegrations:
    cty = None


class _FakeOperator:
    callsign = "DK9XR"


class _FakeConfig:
    operator = _FakeOperator()


class _FakeAudioMetrics:
    slots_decoded = 10
    decodes_total = 30
    last_decode_count = 5
    late_slot_count = 0
    last_drift_samples = -8000

    @property
    def decodes_per_min(self) -> int:
        return 20


class _FakeDecodeSource:
    metrics = _FakeAudioMetrics()


@dataclass
class FakeOrchestrator:
    """Minimal stand-in implementing only what the routes call."""

    state: str = "IDLE"
    cq_count: int = 0
    actions: list[str] = field(default_factory=list)
    # attrs the healthcheck route inspects
    gps: _FakeGps = field(default_factory=_FakeGps)
    _last_rig: RigSnapshot = field(
        default_factory=lambda: RigSnapshot(freq_hz=14_074_000, mode="USB", ptt=False)
    )
    state_machine: _FakeStateMachine = field(default_factory=_FakeStateMachine)
    integrations: _FakeIntegrations = field(default_factory=_FakeIntegrations)
    config: _FakeConfig = field(default_factory=_FakeConfig)

    def status(self) -> OrchestratorStatus:
        return OrchestratorStatus(
            callsign="DK9XR",
            state=self.state,
            last_lock_reason=None,
            cq_count=self.cq_count,
            current_qso_call=None,
            last_slot_index=0,
            last_decodes=0,
            auto_answer=False,
            tx_power_w=10,
            active_antenna="endfed_2040",
            worked_count=0,
            blacklist_count=0,
            rig=RigSnapshot(freq_hz=14_074_000, mode="USB", ptt=False),
            gps=GpsSnapshot(mode=3, lat=49.5, lon=11.0, sats_seen=10, sats_used=8),
        )

    def is_worked_before(self, _call):
        return False

    def is_blacklisted(self, _call):
        return False

    async def handle_skip_qso(self):
        self.actions.append("skip")
        self.state = "IDLE"

    async def handle_blacklist_add(self, call, reason=None):
        self.actions.append(f"bl_add:{call}")

    async def handle_blacklist_remove(self, call):
        self.actions.append(f"bl_del:{call}")

    async def handle_tx_power(self, watts):
        self.actions.append(f"power:{watts}")

    async def handle_set_antenna(self, name):
        self.actions.append(f"ant:{name}")

    def hardware_state(self) -> HardwareState:
        return HardwareState()

    async def handle_start_cq(self) -> None:
        self.actions.append("cq")
        self.state = "CQ_CALLING"
        self.cq_count += 1

    async def handle_stop(self) -> None:
        self.actions.append("stop")
        self.state = "IDLE"

    async def handle_panic(self) -> None:
        self.actions.append("panic")
        self.state = "IDLE"

    async def handle_reset_lock(self) -> None:
        self.actions.append("reset")

    async def handle_shutdown(self) -> None:
        self.actions.append("shutdown")

    async def handle_reboot(self) -> None:
        self.actions.append("reboot")

    async def handle_reply_to(self, decoded) -> None:  # type: ignore[no-untyped-def]
        self.actions.append(f"reply:{decoded.call_from}")


@pytest.fixture
def fake_orch() -> FakeOrchestrator:
    return FakeOrchestrator()


@pytest.fixture
def client(fake_orch: FakeOrchestrator) -> TestClient:
    app = create_app()
    app.state.orchestrator = fake_orch
    return TestClient(app, client=("127.0.0.1", 50000), base_url="http://localhost")


# ------------------------------------------------------------------ basics
def test_root_responds(client: TestClient) -> None:
    r = client.get("/")
    assert r.status_code == 200
    assert "FT8" in r.text


def test_favicon_204(client: TestClient) -> None:
    assert client.get("/favicon.ico").status_code == 204


def test_openapi_visible(client: TestClient) -> None:
    r = client.get("/api/docs")
    assert r.status_code == 200


# ------------------------------------------------------------------ status / control / health
def test_status_endpoint_shape(client: TestClient) -> None:
    r = client.get("/api/status")
    assert r.status_code == 200
    data = r.json()
    assert data["state"] == "IDLE"
    assert data["callsign"] == "DK9XR"
    assert data["rig"]["freq_hz"] == 14_074_000
    assert data["gps"]["mode"] == 3


def test_status_503_without_orchestrator() -> None:
    """If no orchestrator is attached, /api/status should return 503."""
    app = create_app()  # no state.orchestrator set
    client = TestClient(app, client=("127.0.0.1", 50000), base_url="http://localhost")
    assert client.get("/api/status").status_code == 503


def test_healthcheck_shape(client: TestClient) -> None:
    r = client.get("/api/healthcheck")
    assert r.status_code == 200
    data = r.json()
    assert data["overall"] in {"green", "yellow", "red"}
    assert "system" in data["sections"]
    assert data["sections"]["system"]["status"] == "ok"


def test_healthcheck_audio_ok_when_decodes_flow_despite_tail_drift(
    client: TestClient,
    fake_orch: FakeOrchestrator,
) -> None:
    fake_orch.decode_source = _FakeDecodeSource()  # type: ignore[attr-defined]

    r = client.get("/api/healthcheck")

    assert r.status_code == 200
    audio = r.json()["sections"]["audio"]
    assert audio["status"] == "ok"
    assert audio["details"]["last_drift_samples"] == -8000
    assert audio["details"]["late_slot_count"] == 0
    assert audio["details"]["drift_status"] == "ok"


def test_control_endpoints(client: TestClient, fake_orch) -> None:
    assert client.post("/api/control/cq").json()["state"] == "CQ_CALLING"
    assert "cq" in fake_orch.actions
    assert client.post("/api/control/stop").json()["state"] == "IDLE"
    assert client.post("/api/control/panic").json()["ok"] is True
    assert client.post("/api/control/reset-lock").json()["ok"] is True
    assert client.post("/api/control/shutdown").json()["detail"] == "shutdown"
    assert client.post("/api/control/reboot").json()["detail"] == "reboot"
    assert fake_orch.actions == ["cq", "stop", "panic", "reset", "shutdown", "reboot"]


def test_control_reply_endpoint(client: TestClient, fake_orch) -> None:
    r = client.post(
        "/api/control/reply",
        json={"call_from": "W1AW", "message": "CQ W1AW FN31", "grid": "FN31"},
    )
    assert r.status_code == 200
    assert fake_orch.actions == ["reply:W1AW"]


# ------------------------------------------------------------------ captive portal
@pytest.mark.parametrize(
    "path",
    [
        "/generate_204",
        "/gen_204",
    ],
)
def test_captive_generate_204_paths(client: TestClient, path: str) -> None:
    r = client.get(path)
    assert r.status_code == 204
    assert r.content == b""


def test_captive_apple_hotspot(client: TestClient) -> None:
    r = client.get("/hotspot-detect.html")
    assert r.status_code == 200
    assert "Success" in r.text


def test_captive_windows_ncsi(client: TestClient) -> None:
    r = client.get("/ncsi.txt")
    assert r.status_code == 200
    assert r.text == "Microsoft NCSI"


def test_captive_host_based_match(client: TestClient) -> None:
    """Probe with captive Host header but a path our app doesn't know
    should still get a sane response (204 fallback by middleware)."""
    r = client.get(
        "/something/we/dont/serve",
        headers={"Host": "connectivitycheck.gstatic.com"},
    )
    assert r.status_code == 204


# ------------------------------------------------------------------ v0.20.2 read-only debug endpoints
def test_pile_up_endpoint_empty(client: TestClient) -> None:
    """Leeres Set → leere Liste, count=0."""
    r = client.get("/api/pile-up")
    assert r.status_code == 200
    data = r.json()
    assert data["calls"] == []
    assert data["count"] == 0


def test_pile_up_endpoint_with_calls(client: TestClient, fake_orch) -> None:
    """Calls aus ctx werden sortiert geliefert."""
    fake_orch.state_machine.ctx.pile_up_calls = {"ZL9HR", "P5RYL", "BS7H"}
    r = client.get("/api/pile-up")
    assert r.status_code == 200
    data = r.json()
    assert data["count"] == 3
    assert data["calls"] == ["BS7H", "P5RYL", "ZL9HR"]  # sortiert


def test_active_hours_endpoint_empty(client: TestClient) -> None:
    r = client.get("/api/active-hours")
    assert r.status_code == 200
    data = r.json()
    assert data["by_continent"] == {}
    assert data["total_active_buckets"] == 0
    assert 0 <= data["current_utc_hour"] < 24


def test_active_hours_endpoint_grouped_by_continent(client: TestClient, fake_orch) -> None:
    """Tuples aus ctx werden nach Continent gruppiert + sortiert."""
    fake_orch.state_machine.ctx.active_continent_hours = {
        ("EU", 8), ("EU", 19), ("EU", 14),
        ("AS", 6), ("AS", 22),
    }
    r = client.get("/api/active-hours")
    assert r.status_code == 200
    data = r.json()
    assert data["total_active_buckets"] == 5
    assert data["by_continent"]["EU"] == [8, 14, 19]
    assert data["by_continent"]["AS"] == [6, 22]


@pytest.fixture
def db_initialized():
    """Initialisiert eine In-Memory-DB + Tables fuer Endpoint-Tests
    die session_scope() nutzen."""
    import asyncio
    from ft8_appliance.db.session import init_engine, create_all
    init_engine(":memory:")
    asyncio.run(create_all())
    yield


def test_freq_reputation_endpoint_empty(
    client: TestClient, db_initialized
) -> None:
    """Endpoint antwortet 200 auch wenn DB leer ist."""
    r = client.get("/api/freq-reputation")
    assert r.status_code == 200
    data = r.json()
    assert "entries" in data
    assert isinstance(data["entries"], list)
    assert data["entries"] == []


def test_freq_reputation_endpoint_band_filter(
    client: TestClient, db_initialized
) -> None:
    """Band-Filter wird akzeptiert (kein 422)."""
    r = client.get("/api/freq-reputation?band=15m&min_attempts=5")
    assert r.status_code == 200


def test_freq_reputation_endpoint_sorts_by_success_rate(
    client: TestClient, db_initialized
) -> None:
    """Bins werden nach success_rate absteigend sortiert geliefert."""
    import asyncio
    from datetime import UTC, datetime
    from ft8_appliance.db import session_scope
    from ft8_appliance.db.models import FreqReputation

    async def seed():
        async with session_scope() as s:
            s.add(FreqReputation(
                band="15m", audio_bin_hz=1500,
                attempts=10, successes=5, last_used_at=datetime.now(UTC),
            ))
            s.add(FreqReputation(
                band="15m", audio_bin_hz=2000,
                attempts=10, successes=8, last_used_at=datetime.now(UTC),
            ))
            s.add(FreqReputation(
                band="20m", audio_bin_hz=1500,
                attempts=10, successes=2, last_used_at=datetime.now(UTC),
            ))
    asyncio.run(seed())

    r = client.get("/api/freq-reputation")
    assert r.status_code == 200
    entries = r.json()["entries"]
    assert len(entries) == 3
    # bestes Bin (success_rate 0.8) zuerst
    assert entries[0]["audio_bin_hz"] == 2000
    assert entries[0]["band"] == "15m"
    assert entries[0]["success_rate"] == 0.8
    assert entries[-1]["success_rate"] == 0.2


def test_clublog_manual_export_batch_flow(
    client: TestClient,
    db_initialized,
) -> None:
    import asyncio
    from datetime import UTC, datetime, timedelta

    from ft8_appliance.db import session_scope
    from ft8_appliance.db.models import Qso

    async def seed():
        now = datetime.now(UTC)
        async with session_scope() as s:
            s.add(Qso(
                call="EA5KB", band="15m", freq_hz=21_074_000, mode="FT8",
                rst_sent=-10, rst_rcvd=-12, grid_rcvd="IM99",
                qso_start=now - timedelta(minutes=20), qso_end=now - timedelta(minutes=19),
                my_grid="JN58", my_power_w=50, swr_avg=1.1,
                notes=None, my_lat=None, my_lon=None, user_callsign="DK9XR",
                clublog_uploaded=False,
            ))
            s.add(Qso(
                call="JA1XYZ", band="15m", freq_hz=21_140_000, mode="FT4",
                rst_sent=-6, rst_rcvd=-8, grid_rcvd="PM95",
                qso_start=now - timedelta(minutes=10), qso_end=now - timedelta(minutes=9),
                my_grid="JN58", my_power_w=50, swr_avg=1.0,
                notes=None, my_lat=None, my_lon=None, user_callsign="DK9XR",
                clublog_uploaded=False,
            ))
            s.add(Qso(
                call="W1AW", band="20m", freq_hz=14_074_000, mode="FT8",
                rst_sent=-4, rst_rcvd=-7, grid_rcvd="FN31",
                qso_start=now - timedelta(minutes=5), qso_end=now - timedelta(minutes=4),
                my_grid="JN58", my_power_w=50, swr_avg=1.0,
                notes=None, my_lat=None, my_lon=None, user_callsign="DO3XR",
                clublog_uploaded=False,
            ))

    asyncio.run(seed())

    status = client.get("/api/log/clublog-manual/status?operator=DK9XR").json()
    assert status["unexported_count"] == 2
    assert status["exported_unconfirmed_count"] == 0

    created = client.post(
        "/api/log/clublog-manual/export",
        json={"operator": "DK9XR"},
    ).json()
    assert created["qso_count"] == 2
    assert created["batch_id"]
    assert created["filename"].startswith("dk9xr_clublog_manual_")

    repeated = client.post(
        "/api/log/clublog-manual/export",
        json={"operator": "DK9XR"},
    ).json()
    assert repeated["batch_id"] == created["batch_id"]
    assert repeated["qso_count"] == 2

    adif = client.get(created["download_url"]).text
    assert "<CALL:5>EA5KB" in adif
    assert "<CALL:6>JA1XYZ" in adif
    assert "W1AW" not in adif
    assert "<STATION_CALLSIGN:5>DK9XR" in adif

    status = client.get("/api/log/clublog-manual/status?operator=DK9XR").json()
    assert status["unexported_count"] == 0
    assert status["exported_unconfirmed_count"] == 2
    assert status["last_batch_id"] == created["batch_id"]

    confirmed = client.post(
        f"/api/log/clublog-manual/{created['batch_id']}/confirm",
        json={"operator": "DK9XR"},
    ).json()
    assert confirmed["confirmed_count"] == 2
    assert confirmed["already_uploaded_count"] == 0

    status = client.get("/api/log/clublog-manual/status?operator=DK9XR").json()
    assert status["unexported_count"] == 0
    assert status["exported_unconfirmed_count"] == 0


def test_stats_endpoint_reports_decode_modes(client: TestClient, db_initialized) -> None:
    import asyncio
    from datetime import UTC, datetime

    from ft8_appliance.db import repository, session_scope

    async def seed():
        now = datetime.now(UTC)
        async with session_scope() as s:
            await repository.insert_decode(
                s,
                ts=now,
                call_from="W1AW",
                call_to=None,
                grid="FN31",
                message="CQ W1AW FN31",
                snr_db=-8,
                dt_s=0.2,
                freq_offset_hz=1500,
                band="15m",
                mode="FT8",
            )
            await repository.insert_decode(
                s,
                ts=now,
                call_from="K1ABC",
                call_to=None,
                grid="FN42",
                message="CQ K1ABC FN42",
                snr_db=-10,
                dt_s=0.1,
                freq_offset_hz=1600,
                band="15m",
                mode="FT8",
            )
            await repository.insert_decode(
                s,
                ts=now,
                call_from="DL3QR",
                call_to=None,
                grid="JO62",
                message="CQ DL3QR JO62",
                snr_db=-5,
                dt_s=0.0,
                freq_offset_hz=1400,
                band="15m",
                mode="FT4",
            )

    asyncio.run(seed())

    r = client.get("/api/stats")
    assert r.status_code == 200
    data = r.json()
    assert data["decodes_last_hour"] == 3
    assert data["decodes_last_hour_by_mode"] == {"FT4": 1, "FT8": 2}
