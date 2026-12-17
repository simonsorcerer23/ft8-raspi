#!/bin/bash
# Netzwache fuer den Zero 2 W am Rotor (ft8-rotor).
#
# Am 24.11.2026 12:41 stuerzte der WLAN-Chip (brcmfmac ueber SDIO) ab:
# "bus is down", "mmc1: card 0001 removed". Die Karte meldete sich neu,
# wlan0 kam aber nicht zurueck, und der Zero lief 22 Stunden ohne Netz,
# bis jemand den Stecker zog. Ohne Bildschirm und Tastatur ist das
# Netz der einzige Weg hinein.
#
# Alle 5 Minuten: Bei erreichbarem Router nur diagnostizieren.
# Bei fehlender Routerantwort erst das WLAN neu
# verbinden, dann den Treiber neu laden, nach 15 Minuten ohne Netz neu
# starten — aber hoechstens einmal je Stunde Laufzeit, damit ein
# ausgefallener Router keine Neustartschleife ausloest.
set -u
ZAEHLER=/run/ft8-rotor-netzwache

# Nach einem GTK-Fehler kann Unicast noch funktionieren, waehrend neue
# LAN-Nachbarn den Pi nicht mehr per ARP erreichen. Nie Recovery daraufhin.
multicast_pruefen() {
    local m rx zeit rest vorher alt_m alt_rx gtk
    local daten=/sys/class/net/wlan0/statistics probe=$ZAEHLER.probe
    read -r m < "$daten/multicast" && read -r rx < "$daten/rx_packets" &&
        read -r zeit rest < /proc/uptime || {
        echo "Router erreichbar, WLAN-Zaehler nicht lesbar"
        return 0
    }
    zeit=${zeit%%.*}
    [[ -f $probe ]] && read -r vorher alt_m alt_rx < "$probe"
    printf '%s %s %s\n' "$zeit" "$m" "$rx" > "$probe" || return 1
    [[ ${vorher:-} =~ ^[0-9]+$ && ${alt_rx:-} =~ ^[0-9]+$ && $m == "${alt_m:-}" ]] || return 1
    (( zeit - vorher >= 180 && zeit - vorher <= 450 && rx > alt_rx )) || return 1
    # Nur die letzte GTK-Meldung des laufenden Boots zaehlt. Eine neue
    # Anmeldung am Zugangspunkt ist noch kein erfolgreicher Gruppenwechsel.
    gtk=$(timeout 5 journalctl -b -q --since '-1 hour' -n 1 -o cat --no-pager \
        _COMM=wpa_supplicant --grep='^wlan0: WPA: (Failed to set GTK to the driver|Group rekeying completed)') || {
        echo "Router erreichbar, Multicast unveraendert, kein aktueller GTK-Beleg"
        return 0
    }
    [[ $gtk == 'wlan0: WPA: Failed to set GTK to the driver'* ]] || return 1
    echo "Router erreichbar, GTK-Fehler und Multicast unveraendert ($m), RX +$((rx - alt_rx)). ARP im LAN pruefen."
}

ziel=$(ip -4 route show default | awk '{print $3; exit}')
ziel=${ziel:-192.168.1.1}

if ping -c 2 -W 3 "$ziel" >/dev/null 2>&1; then
    [ -f "$ZAEHLER" ] && echo "Router wieder erreichbar ($ziel)"
    rm -f "$ZAEHLER"
    multicast_pruefen || echo "ok (Router)"
    exit 0
fi

rm -f "$ZAEHLER.probe"
n=$(( $(cat "$ZAEHLER" 2>/dev/null || echo 0) + 1 ))
echo "$n" > "$ZAEHLER"
echo "Router $ziel nicht erreichbar, Runde $n"

case "$n" in
    1)
        nmcli radio wifi off; sleep 3; nmcli radio wifi on
        ;;
    2)
        modprobe -r brcmfmac_wcc brcmfmac 2>/dev/null
        sleep 3
        modprobe brcmfmac
        ;;
    *)
        laufzeit=$(cut -d. -f1 /proc/uptime)
        if [ "$laufzeit" -ge 3600 ]; then
            echo "15 min ohne Netz, starte neu"
            systemctl reboot
        else
            echo "kein Neustart, Laufzeit erst ${laufzeit}s; wiederhole WLAN-Recovery"
            if [ "$((n % 2))" -eq 1 ]; then
                nmcli radio wifi off; sleep 3; nmcli radio wifi on
            else
                modprobe -r brcmfmac_wcc brcmfmac 2>/dev/null
                sleep 3
                modprobe brcmfmac
            fi
        fi
        ;;
esac
exit 0
