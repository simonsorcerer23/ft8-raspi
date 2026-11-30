"""Das WLAN-Hilfsskript deploy/scripts/ft8-wlan.

Der Dienstbenutzer darf per sudo nur dieses Skript, nicht nmcli. Bis
2026-11-28 durfte er "nmcli connection add|modify|delete|up *" (Audit vom
28.11.): Wer die Weboberflaeche uebernahm, konnte jede Verbindung umbauen,
auch die kabelgebundene. Die Tests laufen mit einem nachgebauten nmcli, das
seine Aufrufe mitschreibt.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

WURZEL = Path(__file__).resolve().parents[2]
SKRIPT = WURZEL / "deploy" / "scripts" / "ft8-wlan"

pytestmark = pytest.mark.skipif(os.geteuid() == 0, reason="Test-nmcli gilt nie fuer root")

WLAN_UUID = "27afa607-ee36-43f0-b8c3-9d245cdc4bb3"
KABEL_UUID = "2198d580-2011-41dc-8e78-78a046cc204e"

FALSCHES_NMCLI = f"""#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$PROTOKOLL"
if [ "$1" = "--terse" ]; then
    printf '%s\\n' \
        "{KABEL_UUID}:802-3-ethernet:Wired connection 1" \
        "{KABEL_UUID}:802-3-ethernet:Heim" \
        "{WLAN_UUID}:802-11-wireless:Heim"
elif [ "$1" = "-g" ]; then
    [ "$6" = "{WLAN_UUID}" ] || exit 10
    echo 802-11-wireless
elif [ "$2" = load ]; then
    if [ "${{NMCLI_LOAD_FEHLER:-}}" = 1 ]; then exit 10; fi
    [ "$(stat -c %a "$3")" = 600 ] || exit 11
fi
"""


@pytest.fixture
def lauf(tmp_path: Path):
    nmcli = tmp_path / "nmcli"
    nmcli.write_text(FALSCHES_NMCLI)
    nmcli.chmod(0o755)
    profile = tmp_path / "profile"
    profile.mkdir()
    protokoll = tmp_path / "aufrufe"
    protokoll.touch()

    def _lauf(*args: str, eingabe: str = "", load_fehler: bool = False) -> tuple[int, list[str], str]:
        r = subprocess.run(
            ["bash", str(SKRIPT), *args], input=eingabe, capture_output=True, text=True,
            env={"PATH": os.environ["PATH"], "FT8_WLAN_NMCLI": str(nmcli),
                 "PROTOKOLL": str(protokoll), "FT8_WLAN_PROFILE_DIR": str(profile),
                 "NMCLI_LOAD_FEHLER": "1" if load_fehler else "0"},
        )
        return r.returncode, protokoll.read_text().splitlines(), r.stderr
    return _lauf


def test_neues_wlan_mit_passwort(lauf, tmp_path) -> None:
    rc, aufrufe, _ = lauf("add", "Heim Netz", "50", "yes", eingabe="geheimgeheim\n")
    assert rc == 0
    assert len(aufrufe) == 1 and aufrufe[0].startswith("connection load ")
    assert "geheimgeheim" not in aufrufe[0]
    profil, = (tmp_path / "profile").glob("*.nmconnection")
    assert profil.stat().st_mode & 0o777 == 0o600
    assert "id=Heim\\sNetz" in profil.read_text()
    assert "ssid=72;101;105;109;32;78;101;116;122;" in profil.read_text()
    assert "psk=geheimgeheim" in profil.read_text()


def test_offenes_wlan_ohne_passwort(lauf, tmp_path) -> None:
    rc, _, _ = lauf("add", "Heim", "10", "no", eingabe="\n")
    assert rc == 0
    profil, = (tmp_path / "profile").glob("*.nmconnection")
    assert "[wifi-security]" not in profil.read_text()


def test_rollback_betrifft_nur_neue_uuid(lauf, tmp_path) -> None:
    rc, aufrufe, _ = lauf("add", "Heim", "50", "yes", load_fehler=True)
    assert rc != 0
    assert aufrufe[1].startswith("connection delete uuid ")
    assert KABEL_UUID not in aufrufe[1] and WLAN_UUID not in aufrufe[1]
    assert not list((tmp_path / "profile").iterdir())


def test_passwort_mit_zeilenumbruch_wird_abgelehnt(lauf) -> None:
    rc, aufrufe, _ = lauf("add", "Heim", "50", "yes", eingabe="testpasswort\nweitere Zeile")
    assert rc != 0 and aufrufe == []


@pytest.mark.parametrize("args", [
    ("add", "Zeile\nZwei", "50", "yes"),
    ("add", "-x", "50", "yes"),                       # Option statt Name
    ("add", "Heim", "50; reboot", "yes"),             # Prioritaet keine Zahl
    ("add", "Heim", "50", "vielleicht"),
    ("add", "A" * 33, "50", "yes"),                   # SSID zu lang
    ("add", "Heim", "50", "yes", "ipv4.dns", "1.2.3.4"),  # zusaetzliche Eigenschaften
    ("modify", "Heim", "ipv4.method", "manual"),      # keine freie Aenderung
    ("delete", "Wired connection 1"),                 # kein WLAN-Profil
    ("up", "Wired connection 1"),
    ("priority", "Wired connection 1", "100"),
    ("delete", "Unbekannt"),
    ("rescan", "extra"),
    (),
])
def test_abgelehnt_ohne_schreibenden_aufruf(lauf, args) -> None:
    rc, aufrufe, _ = lauf(*args, eingabe="geheimgeheim\n")
    assert rc != 0
    schreibend = [a for a in aufrufe if not a.startswith(("-g connection.type", "--terse"))]
    assert schreibend == [], schreibend


def test_zu_kurzes_passwort(lauf) -> None:
    rc, aufrufe, err = lauf("add", "Heim", "50", "yes", eingabe="kurz\n")
    assert rc != 0 and aufrufe == []
    assert "8 bis 63" in err


def test_wlan_profil_loeschen_starten_priorisieren(lauf) -> None:
    assert lauf("delete", "Heim")[0] == 0
    assert lauf("up", "Heim")[0] == 0
    rc, aufrufe, _ = lauf("priority", "Heim", "-5")
    assert rc == 0
    assert f"connection delete uuid {WLAN_UUID}" in aufrufe
    assert f"connection up uuid {WLAN_UUID}" in aufrufe
    assert aufrufe[-1] == f"connection modify uuid {WLAN_UUID} connection.autoconnect-priority -5"


def test_root_nimmt_immer_das_echte_nmcli() -> None:
    s = SKRIPT.read_text()
    assert 'NMCLI=/usr/bin/nmcli' in s
    assert '[ "$(id -u)" -ne 0 ] && [ -n "${FT8_WLAN_NMCLI:-}" ]' in s


def test_self_update_und_install_liefern_das_skript() -> None:
    assert os.access(SKRIPT, os.X_OK)
    su = (WURZEL / "scripts" / "self-update.sh").read_text()
    assert su.count('"deploy/scripts/ft8-wlan"') == 2      # beide Sync-Zweige
    # Erst das sudoers-Snippet, das die Installation erlaubt, dann das Skript.
    assert su.index('"/etc/sudoers.d/ft8-self-update"') < su.index('"/usr/local/sbin/ft8-wlan"')
    assert "/usr/local/sbin/ft8-wlan" in (WURZEL / "deploy" / "install.sh").read_text()
    for name in ("ft8-self-update.in", "ft8-self-update"):
        s = (WURZEL / "deploy" / "sudoers.d" / name).read_text()
        assert "deploy/scripts/ft8-wlan /usr/local/sbin/ft8-wlan" in s, name
        assert "/usr/bin/nmcli" not in s, name
