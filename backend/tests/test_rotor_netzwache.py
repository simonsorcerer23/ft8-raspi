"""Rotor-Netzwache ohne Netz, echte Dienste oder schreibbare Systempfade."""

import subprocess
from pathlib import Path

import pytest

WACHE = Path(__file__).resolve().parents[2] / "deploy/rotor/ft8-rotor-netzwache.sh"
FEHLER = "wlan0: WPA: Failed to set GTK to the driver (alg=3 keylen=16 keyidx=1)"
ERFOLG = "wlan0: WPA: Group rekeying completed with AP [GTK=CCMP]"


def probe(ort, zeit, multicast, rx, gtk, ping=0):
    """Alle externen Befehle isolieren, aufgerufene Recovery protokollieren."""
    skript = WACHE.read_text().replace("/run/ft8-rotor-netzwache", "wache")
    skript = skript.replace("/sys/class/net/wlan0/statistics", ".").replace(
        "/proc/uptime", "uptime"
    )
    (ort / "uptime").write_text(f"{zeit}.00 0.00\n")
    (ort / "rx_packets").write_text(f"{rx}\n")
    if multicast is not None:
        (ort / "multicast").write_text(f"{multicast}\n")
    stub = """
ip() { echo 'default via 192.0.2.1 dev wlan0'; }
ping() { return "$PING"; }
timeout() { [[ $2 == journalctl ]] || return 1; [[ $GTK == fehlt ]] && return 1; echo "$GTK"; }
nmcli() { echo "nmcli $*"; }
modprobe() { echo "modprobe $*"; }
systemctl() { echo "systemctl $*"; }
sleep() { :; }
"""
    for cmd in ("awk", "rm", "cut", "cat"):
        if not (ort / cmd).exists():
            (ort / cmd).symlink_to("/usr/bin/" + cmd)
    return subprocess.run(
        ["/bin/bash", "-c", stub + skript],
        cwd=ort,
        check=True,
        text=True,
        env={"PATH": str(ort), "GTK": gtk, "PING": str(ping)},
        capture_output=True,
    ).stdout.strip()


@pytest.mark.parametrize(
    "m,rx,sek,plus", [(203506, 2162619, 297, 210), (205232, 2186944, 235, 298)]
)
def test_beide_ausfaelle_nur_hinweis(tmp_path, m, rx, sek, plus):
    assert probe(tmp_path, 4000, m, rx, FEHLER) == "ok (Router)"
    meldung = probe(tmp_path, 4000 + sek, m, rx + plus, FEHLER)
    assert meldung.splitlines() == [
        f"Router erreichbar, GTK-Fehler und Multicast unveraendert ({m}), RX +{plus}. ARP im LAN pruefen."
    ]
    assert not (tmp_path / "wache").exists()


@pytest.mark.parametrize(
    "sek,m,rx,gtk",
    [
        (300, 10, 160, ERFOLG),
        (300, 10, 160, ""),
        (300, 11, 160, FEHLER),
        (300, 10, 99, FEHLER),
        (300, 10, 100, FEHLER),
        (5, 10, 160, FEHLER),
        (900, 10, 160, FEHLER),
        (300, 9, 160, FEHLER),
    ],
)
def test_keine_warnung_ohne_kombination(tmp_path, sek, m, rx, gtk):
    probe(tmp_path, 4000, 10, 100, FEHLER)
    assert probe(tmp_path, 4000 + sek, m, rx, gtk) == "ok (Router)"


def test_recovery_nur_bei_routerverlust(tmp_path):
    probe(tmp_path, 4000, 10, 100, FEHLER)
    for i, aktion in enumerate(("nmcli radio wifi on", "modprobe brcmfmac", "systemctl reboot"), 1):
        assert probe(tmp_path, 4000 + i * 300, 10, 100 + i, FEHLER, ping=1).endswith(aktion)
        assert not (tmp_path / "wache.probe").exists()
    assert probe(tmp_path, 5200, 10, 105, FEHLER).endswith("ok (Router)")
    assert not (tmp_path / "wache").exists()


def test_fehlende_quellen_keine_entwarnung(tmp_path):
    assert "nicht lesbar" in probe(tmp_path, 4000, None, 100, FEHLER)
    probe(tmp_path, 4300, 10, 110, FEHLER)
    assert "kein aktueller GTK-Beleg" in probe(tmp_path, 4600, 10, 120, "fehlt")
    assert not (tmp_path / "wache").exists()
