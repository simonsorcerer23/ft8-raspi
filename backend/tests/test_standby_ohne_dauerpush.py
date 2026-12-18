"""Bewusster Standby darf das Handy nicht im Takt anpiepsen (Befund 18.12.2026, ft8-mk2)."""
import asyncio

from ft8_appliance.runtime import orchestrator as orch_mod

O = orch_mod.Orchestrator


def _o(auto_answer=False, auto_cq=False):
    o = type("O", (), {})()
    o._leerlauf_erinnert = False
    o._lock_push_at = 0.0
    o.state_machine = type("S", (), {})()
    o.state_machine.ctx = type("C", (), {"auto_answer": auto_answer, "auto_cq": auto_cq})()
    o.config = type("C", (), {"demo_mode": False})()
    o.pushes = []

    class _Ntfy:
        enabled = True

        async def notify(self, msg, **kw):
            o.pushes.append(kw.get("title"))
    o.integrations = type("I", (), {"ntfy": _Ntfy()})()
    o._rig_am_usb = lambda: True
    return o


def test_leerlauf_erinnert_nur_einmal():
    o = _o()
    f = lambda aktiv, minuten: O._leerlauf_erinnerung_faellig(o, aktiv, minuten, 15)  # noqa: E731
    assert f(False, 10) is False                 # noch innerhalb der Wartezeit
    assert f(False, 16) is True                  # einmal erinnern
    assert [f(False, m) for m in (31, 46, 300)] == [False, False, False]
    assert f(True, 0) is False                   # Auto-Modus lief wieder
    assert f(False, 16) is True                  # neuer Leerlauf, neue Erinnerung


def test_sperre_meldet_im_standby_nicht():
    o = _o()
    asyncio.run(O._melde_haengende_sperre(o, 300, "swr_guard: SWR 4.85", pendelt=False))
    assert o.pushes == []


def test_sperre_meldet_wenn_hunting_laeuft():
    o = _o(auto_answer=True)
    asyncio.run(O._melde_haengende_sperre(o, 300, "swr_guard: SWR 4.85", pendelt=False))
    assert o.pushes == ["Sendesperre haengt"]
