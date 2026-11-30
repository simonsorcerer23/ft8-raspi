#!/usr/bin/env bash
# Spielt ein Backup von backup-appliance.sh auf eine FRISCH installierte
# Appliance ein (deploy/install.sh muss dort schon gelaufen sein).
#
#   ./scripts/restore-appliance.sh <backup.tgz> <HOST> [--ueberschreiben]
#
# Der Zielhost ist Pflicht. Bis 2026-11-14 war ft8-pi5 die Vorgabe: Wer bei
# einer Probe auf einem zweiten Geraet den Host vergass, ueberschrieb ohne
# Rueckfrage Logbuch und Konfiguration der Produktivstation. Hat das Ziel
# schon QSOs im Logbuch, bricht das Skript ab; mit --ueberschreiben legt es
# vorher eine Kopie von Datenbank und Konfiguration daneben.
#
# Was NICHT eingespielt wird und warum:
#   install.env  - gehoert zur neuen Installation (Pfade/User koennen abweichen)
#   config.txt   - Pi-Modell-spezifisch (Pi 5 hat andere Boot-Parameter)
#   tailscale    - Neuanmeldung ist einfacher und sauberer als State-Kopie
set -euo pipefail

TGZ="${1:?Backup-Archiv angeben: ./scripts/restore-appliance.sh <backup.tgz> <host> [--ueberschreiben]}"
# s. backup-appliance.sh: "ft8" ist der alte, tote Knoten.
HOST="${2:?Zielhost angeben (z. B. ft8-pi5 oder ft8-mk2) — es gibt keine Vorgabe mehr}"
UEBERSCHREIBEN=0
[ "${3:-}" = "--ueberschreiben" ] && UEBERSCHREIBEN=1
[ -f "$TGZ" ] || { echo "Archiv nicht gefunden: $TGZ"; exit 1; }

umask 077
WORK="$(mktemp -d)"
REMOTE_WORK=""
aufraeumen() {
    rm -rf "$WORK"
    if [ -n "$REMOTE_WORK" ]; then
        ssh -o ConnectTimeout=10 "sebastian@${HOST}" "rm -rf -- '$REMOTE_WORK'" || true
    fi
}
trap aufraeumen EXIT
tar xzf "$TGZ" -C "$WORK"

# Aeltere Archive enthalten noch die SQLite-Nebendateien. Beim Kopieren
# werden deren bestaetigte Aenderungen in eine eigenstaendige DB uebernommen.
DB="${WORK}/var/lib/ft8-appliance/qso.sqlite"
[ -f "$DB" ] || { echo "qso.sqlite fehlt im Archiv"; exit 1; }
python3 - "$DB" <<'PY'
from pathlib import Path
import sqlite3, sys

db = Path(sys.argv[1])
neu = db.with_suffix(".restore.sqlite")
with sqlite3.connect(db) as quelle:
    with sqlite3.connect(neu) as ziel:
        quelle.backup(ziel)
        if ziel.execute("pragma integrity_check").fetchone() != ("ok",):
            raise SystemExit("qso.sqlite im Archiv ist defekt")
        print(f"== Archiv-Logbuch: {ziel.execute('select count(*) from qso').fetchone()[0]} QSOs")
for ende in ("-wal", "-shm", "-journal"):
    Path(str(db) + ende).unlink(missing_ok=True)
neu.replace(db)
PY
CFG="${WORK}/etc/ft8-appliance/config.yaml"
[ -f "$CFG" ] || { echo "config.yaml fehlt im Archiv"; exit 1; }

# Die AP-SSID stand am 6.9. nur in der hostapd-Conf, nicht in der config.yaml
# (von Hand geaendert). install.sh rendert hostapd aus der config.yaml — ohne
# diese Korrektur hiesse der Hotspot nach dem Neuaufbau wieder anders.
if grep -q "ssid: ft8-hochgericht" "$CFG"; then
    sed -i 's/ssid: ft8-hochgericht/ssid: ft8-hotspot/' "$CFG"
    echo "== AP-SSID in config.yaml auf ft8-hotspot korrigiert"
fi

echo "== Bereite Konfiguration und Daten fuer ${HOST} vor"
REMOTE_WORK="$(ssh -o ConnectTimeout=20 "sebastian@${HOST}" 'umask 077; mktemp -d /tmp/ft8-restore.XXXXXXXX')"
[[ "$REMOTE_WORK" =~ ^/tmp/ft8-restore[.][a-zA-Z0-9]{8}$ ]] || {
    REMOTE_WORK=""
    echo "Unerwarteter Pfad fuer den Ziel-Arbeitsordner"
    exit 1
}

PAKET=(etc/ft8-appliance/config.yaml var/lib/ft8-appliance)
[ ! -d "${WORK}/etc/hostapd" ] || PAKET+=(etc/hostapd)
[ ! -d "${WORK}/etc/NetworkManager/system-connections" ] || PAKET+=(etc/NetworkManager/system-connections)
[ ! -f "${WORK}/etc/ft8-self-update/allowed_signers" ] || PAKET+=(etc/ft8-self-update)
tar czf "${WORK}/payload.tgz" -C "$WORK" "${PAKET[@]}"
scp -q "${WORK}/payload.tgz" "sebastian@${HOST}:${REMOTE_WORK}/"

# cty.dat separat uebertragen: APP_DIR auf Quelle und Ziel kann abweichen.
CTY_SRC="$(find "$WORK" -path '*/data/cty.dat' -type f -print -quit)"
if [ -n "$CTY_SRC" ]; then
    scp -q "$CTY_SRC" "sebastian@${HOST}:${REMOTE_WORK}/cty.dat"
else
    echo "== HINWEIS: keine cty.dat im Backup."
fi

echo "== Pruefe und sichere Ziel-Logbuch auf ${HOST}"
ssh -o ConnectTimeout=20 "sebastian@${HOST}" "bash -s -- '$REMOTE_WORK' '$UEBERSCHREIBEN'" <<'REMOTE'
set -euo pipefail
PAKET=$1
UEBERSCHREIBEN=$2
qsos_am_ziel() {
    sudo python3 - <<'PY'
from pathlib import Path
import sqlite3

db = Path("/var/lib/ft8-appliance/qso.sqlite")
if db.exists():
    with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as verbindung:
        print(verbindung.execute("select count(*) from qso").fetchone()[0])
elif any(Path(str(db) + ende).exists() for ende in ("-wal", "-shm", "-journal")):
    raise SystemExit("SQLite-Nebendatei ohne qso.sqlite am Ziel")
else:
    print(0)
PY
}
pruefe_ueberschreiben() {
    if [ "$1" -gt 0 ] && [ "$UEBERSCHREIBEN" -ne 1 ]; then
        echo "!! Das Ziel hat $1 QSOs. Restore nur mit --ueberschreiben."
        return 1
    fi
}
VORHANDEN="$(qsos_am_ziel)"
pruefe_ueberschreiben "$VORHANDEN"
WAR_AKTIV=0
if sudo systemctl is-active --quiet ft8-controller; then WAR_AKTIV=1; fi
sudo systemctl stop ft8-controller
# Zwischen Lesetest und Dienststopp koennte ein QSO hinzugekommen sein.
if ! VORHANDEN="$(qsos_am_ziel)" || ! pruefe_ueberschreiben "$VORHANDEN"; then
    if [ "$WAR_AKTIV" -eq 1 ]; then sudo systemctl start ft8-controller; fi
    exit 1
fi

# Der Rollback-Stand muss einschliesslich des alten WAL lesbar sein.
sudo python3 - <<'PY'
from pathlib import Path
import os, shutil, sqlite3, tempfile

os.umask(0o077)
daten = Path("/var/lib/ft8-appliance")
db = daten / "qso.sqlite"
backup = Path(tempfile.mkdtemp(prefix="ft8-vor-restore-", dir="/var/backups"))
if db.exists():
    with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as quelle:
        with sqlite3.connect(backup / db.name) as ziel:
            quelle.backup(ziel)
            if ziel.execute("pragma integrity_check").fetchone() != ("ok",):
                raise SystemExit("Rollback-Logbuch ist defekt")
cfg = Path("/etc/ft8-appliance/config.yaml")
if cfg.exists():
    shutil.copyfile(cfg, backup / cfg.name)
print(f"== Rollback-Stand: {backup}")
for ende in ("-wal", "-shm", "-journal"):
    Path(str(db) + ende).unlink(missing_ok=True)
PY
sudo tar xzf "$PAKET/payload.tgz" -C / --no-same-owner

# Eigentuemer/Rechte geradeziehen: NetworkManager verweigert Profile, die
# nicht root:root 0600 sind; die App laeuft als SERVICE_USER (Vorgabe
# APP_USER). Mit eigenem Dienstbenutzer ist /etc/ft8-appliance root-eigen mit
# Sticky-Bit, damit er install.env nicht ersetzen kann
# (deploy/dienstbenutzer-einrichten.sh).
if [ -f /etc/ft8-appliance/install.env ]; then
    . /etc/ft8-appliance/install.env
fi
APP_USER=${APP_USER:-sebastian}
DIENST=${SERVICE_USER:-${APP_USER}}
APP_DIR=${APP_DIR:-/home/sebastian/ft8-raspi}
sudo chown -R "${DIENST}:${DIENST}" /var/lib/ft8-appliance
if [ "${DIENST}" = "${APP_USER}" ]; then
    sudo chown -R "${APP_USER}:${APP_USER}" /etc/ft8-appliance
else
    sudo chown root:"${DIENST}" /etc/ft8-appliance && sudo chmod 1775 /etc/ft8-appliance
    sudo chown "${DIENST}:${DIENST}" /etc/ft8-appliance/config.yaml
    sudo chown root:root /etc/ft8-appliance/install.env 2>/dev/null || true
fi
sudo chown root:root /etc/NetworkManager/system-connections/*.nmconnection 2>/dev/null || true
# Release-Schluessel: root-eigen, sonst koennte der Dienstbenutzer ihn tauschen.
if [ -f /etc/ft8-self-update/allowed_signers ]; then
    sudo chown -R root:root /etc/ft8-self-update
    sudo chmod 755 /etc/ft8-self-update
    sudo chmod 644 /etc/ft8-self-update/allowed_signers
    echo "Release-Schluessel eingespielt — Updates werden weiter geprueft"
else
    echo "HINWEIS: kein Release-Schluessel im Backup — Updates laufen ungeprueft"
fi
sudo chmod 600 /etc/NetworkManager/system-connections/*.nmconnection 2>/dev/null || true
sudo nmcli connection reload 2>/dev/null || true

# cty.dat an den Platz legen, den der Orchestrator beim Start liest.
if [ -f "$PAKET/cty.dat" ]; then
    sudo install -d -o "${APP_USER}" -g "${APP_USER}" "${APP_DIR}/data"
    sudo install -m 644 -o "${APP_USER}" -g "${APP_USER}" "$PAKET/cty.dat" "${APP_DIR}/data/cty.dat"
    echo "cty.dat nach ${APP_DIR}/data/ eingespielt"
fi

REMOTE

# QSL-Karten liegen seit dem 2026-09-21 nicht mehr im Archiv, sondern als
# Spiegel daneben (backup-appliance.sh: taeglich 218 MB dieselben JPEGs waren
# Verschwendung). Sie sind der einzige Bestand, der sich nicht wiederbeschaffen
# laesst — eQSL gibt hoechstens sechs Bilder je Minute heraus, die 6400 Karten
# brauchten knapp sechs Tage. Der Spiegel liegt eine Ebene ueber dem Archiv;
# FT8_QSL_SPIEGEL ueberschreibt das, etwa beim Einspielen von einer anderen Platte.
SPIEGEL="${FT8_QSL_SPIEGEL:-$(dirname "$(dirname "$(readlink -f "$TGZ")")")/qsl-spiegel}"
if [ -d "$SPIEGEL" ] && command -v rsync >/dev/null 2>&1; then
    ANZ="$(find "$SPIEGEL" -type f -name '*.jpg' | wc -l)"
    echo "== Spiele ${ANZ} QSL-Karten ein"
    ssh "sebastian@${HOST}" 'sudo mkdir -p /var/lib/ft8-appliance/qsl'
    rsync -a --rsync-path="sudo rsync" "${SPIEGEL}/" "sebastian@${HOST}:/var/lib/ft8-appliance/qsl/"
    ssh "sebastian@${HOST}" 'sudo chown -R --reference=/var/lib/ft8-appliance /var/lib/ft8-appliance/qsl'
elif [ -d "$SPIEGEL" ]; then
    echo "== HINWEIS: rsync fehlt — QSL-Karten nicht eingespielt (${SPIEGEL})"
else
    echo "== HINWEIS: kein QSL-Spiegel unter ${SPIEGEL} — die Karten fehlen dann."
    echo "   Sie werden nicht neu geholt: Die Datenbank kennt sie als vorhanden."
fi

ssh "sebastian@${HOST}" 'sudo systemctl start ft8-controller'

echo "== Warte auf die API"
for _ in $(seq 1 30); do
    if ssh "sebastian@${HOST}" 'curl -fsS -m 3 localhost:8000/api/status >/dev/null 2>&1'; then break; fi
    sleep 2
done
ssh "sebastian@${HOST}" 'curl -s -m 5 localhost:8000/api/status | python3 -c "
import sys, json
s = json.load(sys.stdin)
print(\"Callsign:\", s.get(\"callsign\"), \"| State:\", s.get(\"state\"), \"| TX:\", s.get(\"tx_power_w\"), \"W\")
r = s.get(\"rig\") or {}
print(\"Rig:\", r.get(\"freq_hz\"), r.get(\"mode\"), \"| Antenne:\", s.get(\"active_antenna\"), \"| QSOs:\", s.get(\"worked_count\"))"'
echo "== Restore fertig. Offen: Tailscale anmelden (sudo tailscale up), Leistung pruefen."
