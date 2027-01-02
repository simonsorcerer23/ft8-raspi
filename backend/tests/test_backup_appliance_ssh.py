"""Regressionstests für scripts/backup-appliance.sh im User-Namespace (InaccessiblePaths= + OpenSSH >= 10.2)."""

from __future__ import annotations

import os
import shlex
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SKRIPT = REPO / "scripts" / "backup-appliance.sh"
FEHLER_UNIT = REPO / "deploy" / "systemd-user" / "ft8-backup-fehler.service"


def _ausfuehrbar(pfad: Path, inhalt: str) -> None:
    pfad.write_text(inhalt, encoding="utf-8")
    pfad.chmod(pfad.stat().st_mode | stat.S_IXUSR)


def _frisches_ziel(tmp_path: Path) -> Path:
    ziel = tmp_path / "backups"
    stand = ziel / "2027-01-01_0015"
    stand.mkdir(parents=True)
    (stand / "ft8-backup.tgz").write_bytes(b"archiv")
    return ziel


def test_user_namespace_ueberspringt_etc_ssh_config_mit_f(tmp_path: Path) -> None:
    """Ist /etc/ssh/ssh_config im User-Namespace auf nobody (65534) abgebildet, nutzt ssh -F ~/.ssh/config."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "config").write_text("Host ft8-mk2\n", encoding="utf-8")
    log = tmp_path / "ssh.log"

    _ausfuehrbar(
        bin_dir / "stat",
        "#!/usr/bin/env bash\n"
        'if [ "${1:-}" = "-L" ] && [ "${4:-}" = "/etc/ssh/ssh_config" ]; then echo 65534; exit 0; fi\n'
        'exec /usr/bin/stat "$@"\n',
    )
    _ausfuehrbar(
        bin_dir / "ssh",
        f"#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> {str(log)!r}\n"
        "echo 'ssh: connect to host ft8-mk2 port 22: Connection timed out' >&2\n"
        "exit 255\n",
    )

    env = dict(os.environ, HOME=str(home), PATH=f"{bin_dir}:{os.environ['PATH']}", FT8_BACKUP_OFFLINE_FRIST_H="48")
    ziel = _frisches_ziel(tmp_path)
    res = subprocess.run(["bash", str(SKRIPT), "ft8-mk2", str(ziel)], env=env, capture_output=True, text=True, check=False)

    assert res.returncode == 75, res.stdout + res.stderr
    aufruf = log.read_text(encoding="utf-8")
    assert f"-F {home / '.ssh' / 'config'}" in aufruf


def test_lokaler_ssh_fehler_wird_nicht_als_offline_verdeckt(tmp_path: Path) -> None:
    """Bad owner or permissions darf nicht 48 h lang als Exit 75 (nicht erreichbar) verschwinden."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()

    _ausfuehrbar(
        bin_dir / "ssh",
        "#!/usr/bin/env bash\n"
        "echo 'Bad owner or permissions on /etc/ssh/ssh_config.d/20-systemd-ssh-proxy.conf' >&2\n"
        "exit 255\n",
    )

    env = dict(os.environ, HOME=str(home), PATH=f"{bin_dir}:{os.environ['PATH']}", FT8_BACKUP_OFFLINE_FRIST_H="999999")
    ziel = _frisches_ziel(tmp_path)
    res = subprocess.run(["bash", str(SKRIPT), "ft8-pi5", str(ziel)], env=env, capture_output=True, text=True, check=False)

    assert res.returncode == 1, res.stdout + res.stderr
    assert "Lokaler SSH-Fehler" in res.stdout
    assert "Bad owner or permissions" in res.stdout


def test_user_namespace_reicht_ssh_f_auch_an_rsync_weiter(tmp_path: Path) -> None:
    """Im User-Namespace bekommt auch rsync per -e das -F-Flag mit."""
    import sqlite3
    import tarfile

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "config").write_text("Host ft8-mk2\n", encoding="utf-8")

    # Kleines gueltiges Archiv als Mock-Antwort des Remote-SSH-Aufrufs erzeugen
    db_pfad = tmp_path / "qso.sqlite"
    con = sqlite3.connect(db_pfad)
    con.execute("create table qso (id integer primary key)")
    con.execute("insert into qso values (1)")
    con.commit()
    con.close()

    archiv_quelle = tmp_path / "mock-archiv.tgz"
    (tmp_path / "config.yaml").write_text("callsign: DK9XR\n", encoding="utf-8")
    (tmp_path / "runtime_state.json").write_text("{}\n", encoding="utf-8")
    with tarfile.open(archiv_quelle, "w:gz") as tf:
        tf.add(tmp_path / "config.yaml", arcname="etc/ft8-appliance/config.yaml")
        tf.add(tmp_path / "runtime_state.json", arcname="var/lib/ft8-appliance/runtime_state.json")
        tf.add(db_pfad, arcname="var/lib/ft8-appliance/qso.sqlite")

    rsync_log = tmp_path / "rsync.log"
    _ausfuehrbar(
        bin_dir / "stat",
        "#!/usr/bin/env bash\n"
        'if [ "${1:-}" = "-L" ] && [ "${4:-}" = "/etc/ssh/ssh_config" ]; then echo 65534; exit 0; fi\n'
        'exec /usr/bin/stat "$@"\n',
    )
    _ausfuehrbar(
        bin_dir / "ssh",
        "#!/usr/bin/env bash\n"
        'case "$*" in\n'
        '  *" true"*) exit 0 ;;\n'
        f'  *"bash -s"*) cat {str(archiv_quelle)!r}; exit 0 ;;\n'
        '  *"ls /var/lib/ft8-appliance/qsl"*) exit 1 ;;\n'
        "esac\n"
        "exit 0\n",
    )
    _ausfuehrbar(
        bin_dir / "rsync",
        f"#!/usr/bin/env bash\nprintf '%s\\n' \"$@\" > {str(rsync_log)!r}\nexit 0\n",
    )

    env = dict(os.environ, HOME=str(home), PATH=f"{bin_dir}:{os.environ['PATH']}")
    ziel = tmp_path / "ziel"
    res = subprocess.run(["bash", str(SKRIPT), "ft8-mk2", str(ziel)], env=env, capture_output=True, text=True, check=False)

    assert res.returncode == 0, res.stdout + res.stderr
    rsync_args = rsync_log.read_text(encoding="utf-8").splitlines()
    assert "-e" in rsync_args
    e_idx = rsync_args.index("-e")
    assert rsync_args[e_idx + 1] == f"ssh -F {home / '.ssh' / 'config'}"


def test_fehler_unit_nutzt_busctl_statt_notify_send_und_uebergibt_kritische_meldung(tmp_path: Path) -> None:
    """ft8-backup-fehler.service muss ohne notify-send (AppArmor-Blockade unter InaccessiblePaths) per busctl melden."""
    import json

    inhalt = FEHLER_UNIT.read_text(encoding="utf-8")
    exec_zeilen = [z[len("ExecStart=") :] for z in inhalt.splitlines() if z.startswith("ExecStart=")]
    assert len(exec_zeilen) == 1
    assert "notify-send" not in exec_zeilen[0]
    assert "busctl --user call" in exec_zeilen[0]

    if not shutil.which("dbus-run-session") or not shutil.which("busctl") or not Path("/usr/bin/python3").exists():
        pytest.skip("dbus-run-session, busctl oder /usr/bin/python3 nicht vorhanden")
    gi_check = subprocess.run(["/usr/bin/python3", "-c", "from gi.repository import Gio, GLib"], capture_output=True)
    if gi_check.returncode != 0:
        pytest.skip("python3-gi auf diesem System nicht installiert")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _ausfuehrbar(
        bin_dir / "journalctl",
        "#!/usr/bin/env bash\n"
        "cat <<'EOF'\n"
        "Zeile 1 verworfen\n"
        "Zeile 2 verworfen\n"
        "--fuehrender-strich\n"
        '!! Lokaler SSH-Fehler mit "Quotes" und \'Single\' sowie \\Backslash\n'
        "ft8-backup.service: Main process exited, code=exited, status=1/FAILURE\n"
        "Failed to start Sicherung der FT8-Appliance.\n"
        "EOF\n",
    )

    ausgabe_datei = tmp_path / "received.json"
    harness = tmp_path / "dbus_harness.py"
    harness.write_text(
        "import json, subprocess, sys, threading\n"
        "from pathlib import Path\n"
        "from gi.repository import Gio, GLib\n"
        "ziel = Path(sys.argv[1])\n"
        "cmd = sys.argv[2:]\n"
        "received = []\n"
        "rc_holder = [1]\n"
        "loop = GLib.MainLoop()\n"
        'xml = """<node><interface name="org.freedesktop.Notifications">\n'
        '  <method name="Notify">\n'
        '    <arg type="s" name="app_name" direction="in"/>\n'
        '    <arg type="u" name="replaces_id" direction="in"/>\n'
        '    <arg type="s" name="app_icon" direction="in"/>\n'
        '    <arg type="s" name="summary" direction="in"/>\n'
        '    <arg type="s" name="body" direction="in"/>\n'
        '    <arg type="as" name="actions" direction="in"/>\n'
        '    <arg type="a{sv}" name="hints" direction="in"/>\n'
        '    <arg type="i" name="expire_timeout" direction="in"/>\n'
        '    <arg type="u" name="id" direction="out"/>\n'
        "  </method>\n"
        "</interface></node>\"\"\"\n"
        "def on_call(conn, sender, path, iface, method, params, invocation):\n"
        "    received.append(list(params.unpack()))\n"
        '    invocation.return_value(GLib.Variant("(u)", (7,)))\n'
        "def on_bus(conn, name):\n"
        "    info = Gio.DBusNodeInfo.new_for_xml(xml)\n"
        '    conn.register_object("/org/freedesktop/Notifications", info.interfaces[0], on_call, None, None)\n'
        "def run_client():\n"
        "    res = subprocess.run(cmd, capture_output=True, text=True)\n"
        "    rc_holder[0] = res.returncode\n"
        "    if res.returncode != 0:\n"
        "        sys.stderr.write(res.stderr)\n"
        "    GLib.idle_add(loop.quit)\n"
        "def on_acquired(conn, name):\n"
        "    threading.Thread(target=run_client, daemon=True).start()\n"
        'Gio.bus_own_name(Gio.BusType.SESSION, "org.freedesktop.Notifications", Gio.BusNameOwnerFlags.NONE, on_bus, on_acquired, None)\n'
        "GLib.timeout_add_seconds(5, lambda: (loop.quit(), False)[1])\n"
        "loop.run()\n"
        'ziel.write_text(json.dumps({"rc": rc_holder[0], "calls": received}), encoding="utf-8")\n'
        "sys.exit(rc_holder[0])\n",
        encoding="utf-8",
    )

    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")
    cmd = ["dbus-run-session", "--", "/usr/bin/python3", str(harness), str(ausgabe_datei), *shlex.split(exec_zeilen[0])]
    res = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stdout + res.stderr

    daten = json.loads(ausgabe_datei.read_text(encoding="utf-8"))
    assert daten["rc"] == 0
    assert len(daten["calls"]) == 1
    app_name, replaces_id, app_icon, summary, body, actions, hints, timeout = daten["calls"][0]
    assert app_name == "FT8-Sicherung"
    assert replaces_id == 0
    assert app_icon == ""
    assert summary == "FT8-Sicherung fehlgeschlagen"
    assert body == (
        "--fuehrender-strich\n"
        '!! Lokaler SSH-Fehler mit "Quotes" und \'Single\' sowie \\Backslash\n'
        "ft8-backup.service: Main process exited, code=exited, status=1/FAILURE\n"
        "Failed to start Sicherung der FT8-Appliance."
    )
    assert actions == []
    assert hints == {"urgency": 2}
    assert timeout == -1
