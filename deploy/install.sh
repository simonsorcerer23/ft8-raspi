#!/usr/bin/env bash
# install.sh — provision a fresh Raspberry Pi OS Lite for the FT8 Appliance
#
# Idempotent. Re-runnable. Reads architecture.md from the checked-out repo
# for context, /etc/ft8-appliance/config.yaml for runtime config.
#
# Expected starting point:
#   * Pi OS Lite 64-bit (trixie) — Python >= 3.12 is a hard requirement
#     (bookworm ships 3.11 and cannot run this app)
#   * Booted from NVMe, USB-SSD or SD
#   * A normal Linux user with sudo for the first install
#   * Repo either cloned or rsynced to that user's ~/ft8-appliance
#   * SSH key from workstation installed in the app user's authorized_keys
#
# Services are installed but left DISABLED by default. Enabling rigctld and
# the controller means the appliance can key the transmitter, so that step is
# opt-in via --enable-services once the rig, USB audio, serial device and all
# TX limits in config.yaml have actually been verified on the hardware.
#
# Hinweis: dieses Script ist nur für die *erste* Inbetriebnahme nötig.
# Spätere Updates kommen via systemd-Timer `ft8-self-update.timer` aus
# getaggten Releases im GitHub-Repo (siehe docs/self_update.md).

set -euo pipefail

usage() {
    cat >&2 <<'EOF'
usage: sudo ./deploy/install.sh [--user USER] [--dir APP_DIR] [--enable-services]
                                [--release-key KEY.pub]

Defaults:
  --dir   repository root containing this script
  --user  SUDO_USER when available, otherwise owner of APP_DIR

  --enable-services
          Enable and start ft8-rigctld, ft8-controller and the self-update
          timer. Off by default: without it the units are installed but stay
          disabled, so nothing can key the rig until you have verified the
          real hardware and TX limits.

  --release-key KEY.pub
          Public SSH key of whoever signs the releases this station should
          accept. Written to /etc/ft8-self-update/allowed_signers (root-owned,
          outside the repo); self-update then rejects any tag not signed with
          it. Without this option updates are taken UNVERIFIED — a warning
          says so at the end. No key is built in: a fork with its own
          releases must not depend on someone else's key.
EOF
}

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd -P)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd -P)"
APP_DIR="${FT8_APP_DIR:-${REPO_ROOT}}"
APP_USER="${FT8_APP_USER:-${SUDO_USER:-}}"
ENABLE_SERVICES=0
RELEASE_KEY=""

while [ "$#" -gt 0 ]; do
    case "$1" in
        --user)
            APP_USER="${2:-}"
            shift 2
            ;;
        --dir)
            APP_DIR="${2:-}"
            shift 2
            ;;
        --enable-services)
            ENABLE_SERVICES=1
            shift
            ;;
        --release-key)
            RELEASE_KEY="${2:-}"
            shift 2
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            usage
            exit 2
            ;;
    esac
done

APP_DIR="$(realpath -m "${APP_DIR}")"
if [ -z "${APP_USER}" ] && [ -d "${APP_DIR}" ]; then
    APP_USER="$(stat -c '%U' "${APP_DIR}")"
fi

ETC_DIR="/etc/ft8-appliance"
INSTALL_ENV="${ETC_DIR}/install.env"
LOG_DIR="/var/log/ft8-appliance"
LIB_DIR="/var/lib/ft8-appliance"
TILES_DIR="${LIB_DIR}/tiles"

if [ "$(id -u)" -ne 0 ]; then
    echo "install.sh must run as root (sudo)" >&2
    exit 1
fi

if [ ! -d "${APP_DIR}" ]; then
    echo "expected ${APP_DIR} to exist (git clone or rsync the repo there first)" >&2
    exit 1
fi

if [ -z "${APP_USER}" ] || ! id -u "${APP_USER}" >/dev/null 2>&1; then
    echo "expected user '${APP_USER}' to exist on this system" >&2
    exit 1
fi

APP_HOME="$(getent passwd "${APP_USER}" | cut -d: -f6)"
APP_GROUP="$(id -gn "${APP_USER}")"
if [ ! -d "${APP_HOME}" ]; then
    echo "could not determine home directory for user '${APP_USER}'" >&2
    exit 1
fi

# ----------------------------------------------------------------------------
section() { printf '\n\033[1;36m== %s ==\033[0m\n' "$1"; }

section "0/8  Preflight"
# backend/pyproject.toml sets requires-python = ">=3.12". Bookworm ships 3.11,
# so a bookworm host fails deep inside the pip install with a confusing error.
# Fail here instead, with the actual reason.
PY_VER="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)'; then
    echo "python3 is ${PY_VER}, but this app requires >= 3.12." >&2
    echo "Install on Raspberry Pi OS trixie (or newer), not bookworm." >&2
    exit 1
fi
echo "python3 ${PY_VER} ok (>= 3.12 required)"
echo "$(. /etc/os-release && echo "host: ${PRETTY_NAME}")"

section "1/8  APT packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update
# NOTE: there is no `hamlib-utils` package in Debian — the rigctld binary
# lives in `libhamlib-utils`. Listing the non-existent name made the whole
# apt-get install fail.
apt-get install -y --no-install-recommends \
    python3 python3-venv python3-dev python3-yaml build-essential \
    libasound2-dev \
    libhamlib-utils \
    gpsd gpsd-clients \
    chrony \
    hostapd dnsmasq nftables \
    network-manager \
    avahi-daemon \
    sqlite3 jq curl git \
    wsjtx
# wsjtx: liefert /usr/bin/jt9 — WSJT-X' Decoder als Stufe 3 (2026-09-08). Zieht Qt
# mit (~150 MB), stoert headless nicht. Ohne das Paket bleibt Stufe 3 einfach aus.

# ----------------------------------------------------------------------------
section "2/8  Directories"
# Hat dienstbenutzer-einrichten.sh schon umgestellt, steht der Dienstbenutzer
# in install.env. Bis 2026-11-12 vergass ein zweiter Lauf ihn: Units, Daten
# und /etc/ft8-appliance gehoerten danach wieder dem APP_USER (mit sudo).
SERVICE_USER=""
SERVICE_GROUP=""
if [ -r "${INSTALL_ENV}" ]; then
    SERVICE_USER="$(. "${INSTALL_ENV}"; echo "${SERVICE_USER:-}")"
    SERVICE_GROUP="$(. "${INSTALL_ENV}"; echo "${SERVICE_GROUP:-}")"
fi
if [ -n "${SERVICE_USER}" ]; then
    SERVICE_GROUP="${SERVICE_GROUP:-${SERVICE_USER}}"
    install -d -o "${SERVICE_USER}" -g "${SERVICE_GROUP}" "${LOG_DIR}" "${LIB_DIR}" "${TILES_DIR}"
    [ -d "${ETC_DIR}" ] || install -d -m 1775 -o root -g "${SERVICE_GROUP}" "${ETC_DIR}"
else
    install -d -o "${APP_USER}" -g "${APP_GROUP}" "${ETC_DIR}" "${LOG_DIR}" "${LIB_DIR}" "${TILES_DIR}"
fi
{
    printf 'APP_USER=%q\n' "${APP_USER}"
    printf 'APP_GROUP=%q\n' "${APP_GROUP}"
    printf 'APP_HOME=%q\n' "${APP_HOME}"
    printf 'APP_DIR=%q\n' "${APP_DIR}"
    if [ -n "${SERVICE_USER}" ]; then
        printf 'SERVICE_USER=%q\n' "${SERVICE_USER}"
        printf 'SERVICE_GROUP=%q\n' "${SERVICE_GROUP}"
    fi
} > "${INSTALL_ENV}"
chown root:root "${INSTALL_ENV}"
chmod 644 "${INSTALL_ENV}"

# ----------------------------------------------------------------------------
# Reihenfolge wichtig: ft8_lib MUSS vor dem cffi-build da sein, weil
# _build_ft8.py gegen vendor/ft8_lib/libft8.a linkt. Frühere Versionen
# hatten venv/cffi vor ft8_lib stehen und _build_ft8.py meldete
# fälschlich "(already up-to-date)" ohne die .so zu produzieren —
# Service startete dann mit disabled Decode-Pipeline.
section "3/8  ft8_lib (vendored submodule, compile with -fPIC)"
sudo -u "${APP_USER}" env APP_DIR="${APP_DIR}" bash -lc '
    set -e
    cd "${APP_DIR}/vendor/ft8_lib"
    make clean
    make CFLAGS="-O3 -DHAVE_STPCPY -I. -fPIC"
'

# ----------------------------------------------------------------------------
section "4/8  Python venv + dependencies + cffi-Extension"
sudo -u "${APP_USER}" env APP_DIR="${APP_DIR}" bash -lc '
    set -e
    cd "${APP_DIR}/backend"
    python3 -m venv .venv
    .venv/bin/pip install --upgrade pip setuptools wheel
    .venv/bin/pip install -e .[hardware]
    .venv/bin/python -m ft8_appliance.decode._build_ft8
'

# ----------------------------------------------------------------------------
section "5/8  Config files"
if [ ! -f "${ETC_DIR}/config.yaml" ]; then
    # Never ship a known default PSK: the AP fallback is reachable by anyone
    # in radio range, and a hardcoded password is an open door.
    AP_PSK="$(head -c 18 /dev/urandom | base64 | tr -d '\n/+=' | cut -c1-20)"
    cat > "${ETC_DIR}/config.yaml" <<YAML
operator:
  callsign: DK9XR
bands:
  - { name: "20m", freq_khz: 14074, antenna: endfed_2040 }
  - { name: "40m", freq_khz:  7074, antenna: endfed_2040 }
antennas:
  - { name: endfed_2040, bands: ["20m", "40m"] }
operating:
  swr_max: 2.0
  max_ptt_s: 18
  # decoder_mode defaults to "extreme" in the model. Start every fresh install
  # at "standard" and only move up after measuring decode runtime against the
  # 15 s slot deadline on this specific board.
  decoder_mode: standard
rig:
  # VERIFY BEFORE ENABLING ft8-rigctld:
  #   serial_device — take the real path from: ls -l /dev/serial/by-id/
  #   cat_baud      — must match the rig's CI-V / CAT setting
  #   max_power_w   — must respect the operator's licence class
  # rigctld stays disabled until these are confirmed against the hardware.
  model: ic7300
network:
  ap_fallback:
    ssid: ft8-hotspot
    psk: ${AP_PSK}
ui:
  language: de
YAML
    if [ -n "${SERVICE_USER}" ]; then
        chown "${SERVICE_USER}:${SERVICE_GROUP}" "${ETC_DIR}/config.yaml"
        chmod 600 "${ETC_DIR}/config.yaml"
    else
        chown "${APP_USER}:${APP_GROUP}" "${ETC_DIR}/config.yaml"
        chmod 640 "${ETC_DIR}/config.yaml"
    fi
    echo "wrote default ${ETC_DIR}/config.yaml — EDIT IT before enabling services"
    echo "generated AP fallback PSK: ${AP_PSK}"
fi

# ----------------------------------------------------------------------------
section "6/8  System service files + sudoers"
RENDER_DIR="${APP_DIR}/.deploy-rendered"
APP_USER="${APP_USER}" APP_GROUP="${APP_GROUP}" APP_HOME="${APP_HOME}" APP_DIR="${APP_DIR}" \
    "${APP_DIR}/deploy/render-install-files.sh" "${RENDER_DIR}" "${INSTALL_ENV}"
chown -R "${APP_USER}:${APP_GROUP}" "${RENDER_DIR}"

install -m 644 "${RENDER_DIR}/systemd/ft8-controller.service"    /etc/systemd/system/
install -m 644 "${RENDER_DIR}/systemd/ft8-rigctld.service"       /etc/systemd/system/
install -m 644 "${RENDER_DIR}/systemd/ft8-ap-fallback.service"   /etc/systemd/system/
install -m 644 "${APP_DIR}/deploy/systemd/ft8-hostapd.service"    /etc/systemd/system/
install -m 644 "${RENDER_DIR}/systemd/ft8-self-update.service"   /etc/systemd/system/
install -m 644 "${RENDER_DIR}/systemd/ft8-self-update.timer"     /etc/systemd/system/
# WLAN-Profile aus der Oberflaeche: der Dienstbenutzer darf nur dieses Skript.
install -m 755 "${APP_DIR}/deploy/scripts/ft8-wlan"              /usr/local/sbin/ft8-wlan

# Journal dauerhaft auf die Platte. Raspberry Pi OS setzt per Drop-in
# Storage=volatile (fuer SD-Karten gedacht); auf einem Pi, der von NVMe
# bootet, kostet das nach jedem Neustart saemtliche Logs. Details stehen in
# der Datei. Nur wenn das Wurzeldateisystem nicht selbst fluechtig ist.
if findmnt -no FSTYPE / | grep -qvE "^(tmpfs|overlay)$"; then
    install -d -m 755 /etc/systemd/journald.conf.d
    install -m 644 "${APP_DIR}/deploy/systemd-dropins/99-ft8-journal-persistent.conf" \
        /etc/systemd/journald.conf.d/99-ft8-journal-persistent.conf
    systemctl restart systemd-journald || true
    journalctl --flush >/dev/null 2>&1 || true
fi

# Sudoers-Snippet für Self-Update + Backend-trigger des Self-Update-Service.
# Scope ist absichtlich minimal: nur 4 spezifische systemctl-Befehle.
install -m 440 "${RENDER_DIR}/sudoers.d/ft8-self-update"             /etc/sudoers.d/ft8-self-update
visudo -c -f /etc/sudoers.d/ft8-self-update >/dev/null

# Render /etc/default/ft8-rigctld from RigConfig in config.yaml so the
# rigctld unit knows which Hamlib model / serial device / baud to launch with.
# Re-run this whenever the operator switches rigs (IC-705 <-> IC-7300 etc.).
#
# Only rendered when the configured serial device actually exists. Writing an
# envfile for a rig that is not plugged in produces a config that looks
# verified but points at nothing.
#
# Als root: config.yaml gehoert mit Dienstbenutzer nur diesem (600), und nach
# /etc/default darf nur root schreiben. Unter APP_USER scheiterte beides.
RIG_DEV="$("${APP_DIR}/backend/.venv/bin/python" -c "
from ft8_appliance.config import load_config
print(load_config('${ETC_DIR}/config.yaml').rig.serial_device)
")"
if [ -e "${RIG_DEV}" ]; then
    "${APP_DIR}/backend/.venv/bin/python" -c "
from ft8_appliance.config import load_config
from ft8_appliance.rig import write_rigctld_envfile
cfg = load_config('${ETC_DIR}/config.yaml')
write_rigctld_envfile(cfg.rig, '/etc/default/ft8-rigctld')
print('wrote /etc/default/ft8-rigctld for', cfg.rig.model)
"
else
    echo "SKIP /etc/default/ft8-rigctld: ${RIG_DEV} not present"
    echo "     plug in the rig, fix rig.serial_device in config.yaml, re-run."
fi

install -m 644 "${APP_DIR}/deploy/chrony/ft8-gps.conf"            /etc/chrony/conf.d/
install -m 644 "${APP_DIR}/deploy/dnsmasq/ap-fallback.conf"       /etc/dnsmasq.d/ft8-ap-fallback.conf
install -m 644 "${APP_DIR}/deploy/hostapd/ap.conf"                /etc/hostapd/ft8-ap.conf

install -d /etc/nftables.d
install -m 644 "${APP_DIR}/deploy/nftables/captive-redirect.nft"  /etc/nftables.d/ft8-captive.nft

# ----------------------------------------------------------------------------
# data/cty.dat — DXCC-Laenderdatenbank. Per .gitignore vom Repo
# ausgeschlossen, ein frischer Klon hat sie also nicht. Ohne sie faellt die
# Laenderzuordnung komplett aus: keine Flaggen in den ntfy-Pushes, "0 DXCCs"
# in der QRZ-Statistik, und die Antwortstrategie kann Laender-Neuheit nicht
# bewerten. Der Betrieb laeuft trotzdem — deshalb faellt es sonst erst spaet
# auf (Pi-5-Umzug 2026-09-09). Kein Download hier: die Datei kommt aus dem
# Backup (backup-/restore-appliance.sh nehmen sie mit) oder von Hand.
if [ ! -f "${APP_DIR}/data/cty.dat" ]; then
    echo ""
    echo "!! ${APP_DIR}/data/cty.dat fehlt — keine DXCC-Zuordnung:"
    echo "   keine Laenderflaggen, 0 DXCCs in der Statistik, Laender-Neuheit"
    echo "   fliesst nicht in die Antwortstrategie ein."
    echo "   Aus dem Backup einspielen oder von Hand dorthin kopieren."
    echo ""
else
    echo "cty.dat vorhanden ($(wc -l < "${APP_DIR}/data/cty.dat") Zeilen)"
fi

section "7/8  gpsd configuration"
# Point gpsd at the u-blox VK-162, nur ueber seinen /dev/serial/by-id/-Namen.
# Bis 2026-11-12 galt /dev/ttyACM0 als Rueckfall: Das IC-7300MK2 meldet sich
# selbst als ttyACM0 (CI-V), und gpsd lief am MK2-Pi auf dem CAT-Port des
# Funkgeraets. Ein GPS ohne u-blox-Namen muss man von Hand eintragen.
# Without a GPS attached, gpsd is left alone and chrony falls back to network
# NTP. Pinning DEVICES to a non-existent node just makes gpsd fail on boot.
GPS_DEV=""
for cand in /dev/serial/by-id/*u-blox*; do
    if [ -e "${cand}" ]; then
        GPS_DEV="${cand}"
        break
    fi
done
if [ -n "${GPS_DEV}" ]; then
    # USBAUTO="false": Mit gepinntem DEVICES braucht gpsd keine Hotplug-
    # Suche — und die ist gefaehrlich: Sie greift jeden neuen USB-Seriell-
    # Port ab, auch den CP2102 eines Digirig, und wackelt dort an den
    # Handshake-Leitungen. RTS ist beim Digirig die PTT: das Rig sendet
    # dann ohne Anlass (digirig.net/troubleshooting-digital-modes,
    # "Constant transmission"). Stand 2026-09-14.
    cat > /etc/default/gpsd <<EOF
START_DAEMON="true"
USBAUTO="false"
DEVICES="${GPS_DEV}"
GPSD_OPTIONS="-n -G"
GPSD_SOCKET="/var/run/gpsd.sock"
EOF
    echo "gpsd device: ${GPS_DEV}"
    HAVE_GPS=1
else
    echo "SKIP gpsd device config: /dev/ttyACM0 not present (no GPS attached)"
    echo "     time sync will come from network NTP via chrony"
    HAVE_GPS=0
fi

# ----------------------------------------------------------------------------
section "8/8  Enable services"
systemctl daemon-reload

# Infrastructure only. These carry no TX risk.
systemctl enable --now chrony avahi-daemon NetworkManager
if [ "${HAVE_GPS}" -eq 1 ]; then
    systemctl enable --now gpsd
else
    echo "gpsd left alone (no GPS device)"
fi
systemctl restart chrony

# dnsmasq belongs to the AP fallback, which starts it on demand
# (deploy/scripts/start-ap-fallback.sh). Debian enables it on install, so it
# would otherwise autostart at boot, read our ft8-ap-fallback.conf, fail to
# bind the still-down wlan0 and leave a failed unit behind on every boot.
# Disable (not mask) — masking would break the on-demand restart.
# ----------------------------------------------------------------------------
# Signierte Releases (seit 2026-09-28): self-update.sh prueft jeden Tag gegen
# diese Datei. Root-eigen und ausserhalb des Repos — ein Schluessel aus dem
# Repo wuerde genau das pruefen, was er absichern soll.
SIGNERS=/etc/ft8-self-update/allowed_signers
if [ -n "${RELEASE_KEY}" ]; then
    if ! ssh-keygen -l -f "${RELEASE_KEY}" >/dev/null 2>&1; then
        echo "--release-key: ${RELEASE_KEY} ist kein oeffentlicher SSH-Schluessel" >&2
        exit 2
    fi
    install -d -m 755 -o root -g root /etc/ft8-self-update
    printf 'ft8-release namespaces="git" %s\n' "$(head -1 "${RELEASE_KEY}")" \
        | install -m 644 -o root -g root /dev/stdin "${SIGNERS}"
    echo "release key installed: $(ssh-keygen -l -f "${RELEASE_KEY}" | awk '{print $2}')"
fi

systemctl disable dnsmasq >/dev/null 2>&1 || true
systemctl stop dnsmasq >/dev/null 2>&1 || true
echo "dnsmasq disabled at boot — started on demand by ft8-ap-fallback"

if [ "${ENABLE_SERVICES}" -eq 1 ]; then
    # ft8-rigctld opens CAT control and ft8-controller can key PTT. Only reached
    # when the operator explicitly asked for it.
    systemctl enable --now ft8-rigctld
    systemctl enable --now ft8-controller
    systemctl enable --now ft8-self-update.timer
    STATE="ENABLED — the appliance can key the rig"
elif systemctl is-enabled --quiet ft8-controller 2>/dev/null; then
    # Ein zweiter Lauf auf einer laufenden Station (etwa nur fuer
    # --release-key, wie der Hinweis unten selbst empfiehlt) nahm bis
    # 2026-11-14 den Autostart weg: Die Dienste liefen weiter, nach dem
    # naechsten Neustart blieb die Station aus und aktualisierte sich nicht
    # mehr. Was schon aktiviert ist, bleibt es.
    STATE="UNCHANGED — services were already enabled and stay enabled"
else
    STATE="INSTALLED BUT DISABLED — nothing can key the rig"
fi

echo
echo "------------------------------------------------------------"
echo "Install done. Service state: ${STATE}"
if [ ! -s "${SIGNERS}" ]; then
    echo
    echo "WARNUNG: kein Release-Schluessel (${SIGNERS})."
    echo "         Self-Update uebernimmt neue Tags OHNE Signaturpruefung."
    echo "         Nachholen: sudo ${APP_DIR}/deploy/install.sh --release-key <schluessel.pub>"
fi
echo "Edit:         ${ETC_DIR}/config.yaml"
if [ "${ENABLE_SERVICES}" -eq 1 ]; then
    echo "UI:           http://ft8.local/ (or http://$(hostname -I | awk '{print $1}'):8000/)"
    echo "Check:        systemctl status ft8-controller"
    echo "Self-Update:  systemctl list-timers ft8-self-update.timer"
    echo "Logs:         journalctl -u ft8-controller -f"
else
    echo
    echo "Before enabling, verify on the real hardware:"
    echo "  * USB audio capture device      arecord -l"
    echo "  * CAT serial device             ls -l /dev/serial/by-id/"
    echo "  * rig model, cat_baud, antenna, licence class, power, SWR limits"
    echo "  * decoder runtime vs slot deadline at decoder_mode: standard"
    echo
    echo "Foreground dry run (no autostart):"
    echo "  sudo systemctl start ft8-controller   # stops on reboot"
    echo "Then enable permanently with:"
    echo "  sudo ${APP_DIR}/deploy/install.sh --enable-services"
fi
echo "------------------------------------------------------------"
