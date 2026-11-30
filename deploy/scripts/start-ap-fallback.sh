#!/usr/bin/env bash
# Switch wlan0 from client-mode to access-point mode.
# Triggered by the controller (ap-fallback watchdog, Audit 2026-09-06 A4) when
# no upstream connection — neither WiFi nor Ethernet — has been up for
# network.fallback_delay_s, or by hand via POST /api/network/ap-fallback/start.
#
# SSID und Passphrase kommen seit 2026-09-28 aus network.ap_fallback der
# config.yaml (render-ap-conf.py → /run/ft8-ap.conf). Vorher las hostapd die
# Vorlage aus dem Repo — mit deren oeffentlicher Platzhalter-Passphrase.

set -euo pipefail

# ZUERST die Konfiguration, erst danach das WLAN anfassen. Scheitert das
# Erzeugen (keine oder eine bekannte Passphrase), bleibt wlan0 im
# Client-Modus — sonst waere die Station ohne Hotspot UND ohne WLAN.
SKRIPT_DIR="$(dirname "$(readlink -f "$0")")"
/usr/bin/python3 "$SKRIPT_DIR/render-ap-conf.py"

AP_IP=192.168.66.1/24
IFACE=wlan0

# Wait until NetworkManager has released wlan0. On any failure after
# taking it out of client mode, return it to NetworkManager.
rollback() {
    local rc=$?
    trap - EXIT
    if [ "$rc" -ne 0 ]; then
        "$SKRIPT_DIR/stop-ap-fallback.sh" || true
    fi
    exit "$rc"
}
trap rollback EXIT
nmcli device set "${IFACE}" managed no
UNMANAGED=0
for _ in $(seq 1 20); do
    if nmcli -t -f DEVICE,STATE device status 2>/dev/null | grep -q "^${IFACE}:unmanaged"; then
        UNMANAGED=1
        break
    fi
    sleep 0.25
done
if [ "$UNMANAGED" -ne 1 ]; then
    echo "AP-fallback FAILED: NetworkManager hält ${IFACE} weiter" >&2
    exit 1
fi
sleep 0.5

# Bring up wlan0 with the AP-mode IP
ip addr flush dev "${IFACE}"
ip addr add "${AP_IP}" dev "${IFACE}"
ip link set "${IFACE}" up

# hostapd as our own foreground unit (not Debian's hostapd@ template — see
# deploy/systemd/ft8-hostapd.service for why), then dnsmasq bound to wlan0.
systemctl reset-failed ft8-hostapd.service 2>/dev/null || true
systemctl restart ft8-hostapd.service
systemctl restart dnsmasq

# Install the captive-portal NAT rule
{
    if nft list table inet ft8_captive >/dev/null 2>&1; then
        printf 'delete table inet ft8_captive\n'
    fi
    cat /etc/nftables.d/ft8-captive.nft
} | nft -f -

# Verify the AP is really up — a oneshot that "succeeds" while hostapd is
# dead is exactly how this stayed unnoticed. Fail loudly instead.
sleep 3
if ! systemctl is-active --quiet ft8-hostapd.service; then
    echo "AP-fallback FAILED: ft8-hostapd not active" >&2
    journalctl -u ft8-hostapd -n 10 --no-pager -o cat >&2 || true
    exit 1
fi
trap - EXIT
echo "AP-fallback active on ${AP_IP} (SSID from /etc/hostapd/ft8-ap.conf)"
