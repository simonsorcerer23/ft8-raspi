# Changelog

Alle nennenswerten Änderungen dieses Projekts. Generiert aus den
git-Tags via `scripts/gen_changelog.sh` (Quelle: Commit-Messages).

## v0.201.12 — 2026-12-18
- Standby ohne Dauer-Push: 'Auto-Modus inaktiv' einmal je Leerlauf statt alle 15 min, 'Sendesperre haengt' nur bei laufendem Hunting oder Auto-CQ
- Rotor: Stand der installierten Diagnose und unveränderte Wiederherstellung festhalten
- Rotor: GTK-Fehler und stillstehenden Multicast bei erreichbarem Router gesondert melden

## v0.201.11 — 2026-12-13
- FT8 und FT4 behalten verspätete Audioblöcke bei belegtem Aufholen im ALSA-Puffer

## v0.201.10 — 2026-12-13
- FT8 und FT4 empfangen ohne künstliche Audiolücken durch schwankende ALSA-Lesezeiten
- Bilanztests auch mit Altdatenbank und zwölf Tagen an die Teststation binden

## v0.201.9 — 2026-12-13
- Frequenzwarnung beim Wechsel FT8/FT4 erst nach dem eigenen Dialwechsel auswerten
- chore(messplan): ft4_probe_psk entschieden, autopilot_psk auf 24.12. geschoben (Sebastian 10.12., L-6QUT)
- Clear stale transmit locator after a configuration change
- Close remaining FT8 audit gaps in configuration, logging and runtime
- Keep ambiguous legacy eQSL photos out of operator recovery
- Disambiguate UK and neighbouring countries in GPS country lookup
- Keep blocking system probes out of the slot loop and make rollback safe
- Isolate WLAN profiles and repair workstation and UI audit findings
- Synchronize decoder and transmit decisions and isolate operator data
- Verify closing and CQ in separate orchestrator slots
- Keep periodic CQ scheduling after reserving closing slots
- Verify SQLite backup before rotation and fix frontend lifecycle
- Make transmit playback independent and harden logbook and API paths
- Sendeaufträge vor PTT erneut absichern und Konfigurationsdaten schützen

## v0.201.5 — 2026-11-28
- fix: der Dienstbenutzer darf nmcli nicht mehr frei aufrufen, nur noch das feste Hilfsskript /usr/local/sbin/ft8-wlan mit fuenf Aktionen, das nur WLAN-Profile aendert und jede Eingabe prueft; bis jetzt liess sich mit "nmcli connection add|modify|delete|up *" jede Verbindung umbauen, auch die kabelgebundene (Audit 28.11.); das WLAN-Passwort geht ueber stdin statt in die Prozessliste; frontend/jsconfig.json angelegt, npm run check laeuft wieder (0 Fehler)

## v0.201.4 — 2026-11-27
- feat: das Tier new_dxcc bevorzugt neue DXCC-Gebiete nur noch mit PSK-Beleg — ohne Beleg schlossen sie am MK2 mit 19 % gegen 31 % ab, am Pi 5 mit 5 % gegen 20 % (Sebastian 27.11.: „nur mit psk“); Messplan neu_dxcc entschieden

## v0.201.3 — 2026-11-27
- fix: dieselbe Nachricht, die gerade gesendet wird, gilt bei einem zweiten Ausloeser nicht mehr als ausgefallen (am MK2 27 von 207 Verwerfungen in 48 h, jede loeste einen ueberfluessigen weiteren Anruf aus); Messplan: Sonnenindizes und Rauschflur verworfen, solar_log und band_noise werden nicht mehr geschrieben (Sebastian 27.11.), Autopilot, FT4-Versuche und SWR-Verlauf um 14 Tage geschoben; Testhelfer setzt die Log-Ebene per setLevel

## v0.201.2 — 2026-11-27
- test: LoTW-Logtest schneidet direkt am Logger mit statt ueber caplog (propagate=False aus web/app.py machte ihn reihenfolgeabhaengig)
- fix: Blitzortung-Server mit falschem Zertifikat bleiben 6 h aus der Rotation (ws7 liefert seit 24.11. das von maps.blitzortung.org, 236 Warnungen in 48 h); eine harte LoTW-Ablehnung ist je Call und Code nur einmal ERROR (am MK2 stuendlich wegen eines DK9XR-QSOs ohne DK9XR-Zertifikat)
- fix(backup): ft8-pi5 darf beliebig lange aus sein, statt die Sicherung nach 48 h jede Nacht rot zu machen
- feat(rotor): Netzwache fuer den Zero am Rotor — WLAN neu, Treiber neu, nach 15 min ohne Netz Neustart; WLAN-Stromsparen aus. Am 24.11. 12:41 stuerzte der WLAN-Chip ab und der Zero lief 22 h ohne Netz

## v0.201.1 — 2026-11-25
- fix: Zentrale — leere Kartenbilder gehen nicht mehr hinaus (sha256 null), und ein abgelehntes Bild (4xx) wird uebersprungen und gemerkt statt den ganzen Durchgang abzubrechen; am MK2 stand das Nachholen deshalb eine Stunde

## v0.201.0 — 2026-11-25
- test: der Bilanz-Rauchtest fragt eine lokale Stellvertreter-Station statt des echten Pi 5 — war der offline, scheiterte der Test und mit ihm jedes Release
- feat: die Station meldet selbst an die DK9XR-Zentrale (Schnittstelle v1) — Livedaten wie live.json, Tagesprofil, QSOs mit taeglichem Abgleich und eQSL-Karten mit Operator; die DB ist die Warteschlange, offline geht nichts verloren; ohne zentrale.url und zentrale.token passiert nichts (Sebastian 25.11.: „1.ja, beides“)

## v0.200.11 — 2026-11-23
- fix: certifi ab 2026.10.18 vorgeschrieben — die CVE-Wache fand auf dem Pi 5 certifi 2026.7.22 mit den emSign-Wurzeln, deren Zwischen-CA-Schluessel kompromittiert sind (GHSA-6q48-6c7w-9gw2, kritisch); das Self-Update zieht es beim naechsten Lauf nach

## v0.200.10 — 2026-11-23
- fix: die Frequenz-Drift-Meldung nennt die Sollfrequenz der Betriebsart statt der FT8-Bandvorgabe — am MK2 stand nach dem Wechsel auf FT4 "von 15m/21074 kHz", obwohl gegen 21140 kHz gemessen wurde

## v0.200.9 — 2026-11-23
- fix: nach einem FT8/FT4- oder Bandwechsel ruft die Station niemanden mehr aus alten Decodes an — am MK2 rief sie am 23.11. nach dem Wechsel auf FT4 die FT8-Station EA4ZM auf 21,140 MHz, weil die zweite Decoder-Stufe noch Funde aus dem letzten FT8-Slot lieferte
- docs: rotctld laeuft auf eigenem Zero 2 W (ft8-rotor) — Unit, Firewall und festgehaltener wpasupplicant (SAE-Fehler im WPA2/WPA3-Netz)

## v0.200.8 — 2026-11-18
- feat: Marinefunker passieren das Kontinent-Gate wie schon das Fernziel-Gate — die vier US-Mitglieder der MF-Runde fielen ohne PSK-Bestaetigung aus Nordamerika heraus, bevor der marine-Tier sie nach oben holen konnte

## v0.200.7 — 2026-11-18
- feat: Watchlist hat in der Rangfolge Vorrang (eigener Tier direkt hinter den beiden Filtern) — bisher hob sie nur die Sperren auf, und ein neues DXCC oder ein Marinefunker im selben Slot gewann gegen den Funkfreund, mit dem ein Kontakt zustande kommen soll

## v0.200.6 — 2026-11-18
- fix: keine dringende Sperr-Meldung mehr fuer die Startphase — die Zeitsperre aus dem 99-s-Platzhalter vor der ersten Messung hebt die Station selbst auf, echte Gruende meldet weiter der Sperr-Waechter
- fix: nach dem Operator-Wechsel 50 % der Hoechstleistung von Rig und Klasse auf dem Band (IC-7300 50 W, FT-817 2 W) statt des festen Profilwerts — das MK2 lief nach einem Wechsel 45 Minuten mit den 10 W aus dem DO3XR-Profil

## v0.200.5 — 2026-11-18
- fix: QSOs gehoeren dem Operator, unter dessen Rufzeichen sie gesendet wurden — am 18.11. kam ein DK9XR-QSO zehn Sekunden nach dem Wechsel auf DO3XR ins Log, wurde DO3XR zugeschrieben und blieb bei QRZ und Club Log liegen
- docs: SSD-Tausch am MK2 am 16.11. — alte SK hynix am Mint ohne Befund (SMART sauber, 1 TB fehlerfrei gelesen), jetzt Gigabyte 512 GB; faellt die NVMe wieder aus, liegt es nicht an der SSD
- fix: NVMe-Wache am MK2 bedient jetzt den Hardware-Watchdog statt selbst neu zu starten — am 16.11. erkannte sie den NVMe-Ausfall, der SysRq-Neustart kam aber nie, und der Pi stand 4,5 Stunden
- feat: scripts/stationsvergleich.py stellt beide Stationen in den gemeinsamen Betriebsstunden nebeneinander, mit Empfaengern, die beide in derselben Stunde gemeldet haben, nach Richtung

## v0.200.4 — 2026-11-15
- fix: Rotor-Trockenlauf uebernimmt nach einem Neustart die letzte gedachte Richtung statt bei 0 Grad zu beginnen

## v0.200.3 — 2026-11-15
- feat: Rotor-Nachfuehrung mit erlaubtem Drehbereich, falls die Kabel am Mast keine volle Umdrehung hergeben; Pruefschritte am Mast und am Anschlag in der Inbetriebnahme

## v0.200.2 — 2026-11-15
- fix: Rotor-Nachfuehrung beschliesst die Drehung auch waehrend eines QSOs und dreht danach — auf einem vollen Band traf die Pruefung sonst kaum je einen freien Moment

## v0.200.1 — 2026-11-15
- feat: Rotor-Trockenlauf entscheidet mit echten PSK-Daten ohne Rotor und zeigt vorab, wie oft und wie weit gedreht wuerde; Verschleissgrenze von 1440 Grad Drehweg je Tag

## v0.200.0 — 2026-11-15
- feat: Rotor-Nachfuehrung dreht die Richtantenne dorthin, wo Empfaenger im eigenen Feld laut PSK Reporter die meisten Sender hoeren — nie beim Senden oder im QSO, Handbetrieb hat Vorrang, jede zweite Stunde Kontrolle; standardmaessig aus, vorbereitet fuer RC5B-3 mit ERC-Interface

## v0.199.1 — 2026-11-14
- fix: Station startet mit Autopilot in der zuletzt gefahrenen Betriebsart statt in der aus der Config — nach dem Self-Update hoerte der MK2 fuenf Minuten auf einem leeren FT4-Kanal

## v0.199.0 — 2026-11-14
- fix: Autopilot-Messung bekommt eine Vergleichsgruppe, Kontrollarm protokolliert auch die Einzelkandidaten-Gates, Versorgungsspannung kommt ueber VD_METER, FT-817/818 nimmt Leistung und SWR nur waehrend der eigenen Aussendung — die Messregel konnte nicht scheitern, der Akku-Guard nie ausloesen, und am FT-817 haette der SWR-Guard vor der ersten Aussendung gesperrt

## v0.198.0 — 2026-11-14
- feat: Station stellt eine falsche Betriebsart und Split selbst zurueck und sendet bis dahin nicht; Vorab-Decode wird neu gemessen (Messplan vorab_decode, Lesetermin 28.11.) — die Messung vom September lief mit dem Paritaetsfehler und galt zu Unrecht als entschieden

## v0.197.1 — 2026-11-14
- fix: wiederholt der Partner nach dem Abschluss sein RR73, kommt ein 73 hinterher; eigener Leistungsbefehl waehrend des Rig-Schnappschusses loest keinen Alarm 'extern verstellt' mehr aus — QSO_GRACE dauerte null Slots und konnte das 73 nie senden

## v0.197.0 — 2026-11-14
- docs: Audit-Stand nach v0.197.0 — 70 von 79 Befunden behoben
- fix: Autopilot bewertet ein anderes Band auf der FT8-Zeile statt auf der leeren FT4-Zeile, Pile-Up-Erkennung zaehlt die Anrufer im Slot davor — je belebter das andere Band war, desto sicherer blieb der Autopilot stehen; die Pile-Up-Zaehlung suchte Anrufer im selben Slot wie das CQ, wo sie nie senden
- fix: verspaetete Aussendung ragt nicht mehr in den Folgeslot, spaete Decoder-Funde gehen auf den naechsten eigenen Slot statt in den des Partners — bei 6 oder 11 s Verspaetung wurde trotzdem gesendet
- fix: PSK-Reporter-Upload traegt die Betriebsart und die Quelle unter den Feldnummern der Spezifikation — die Berichte kamen ohne Betriebsart an, als Antenne stand fuer jede Station fest 'IC-7300 + EFHW'

## v0.196.0 — 2026-11-14
- docs: Audit-Stand nach v0.196.0 — 61 von 79 Befunden behoben
- fix: Station sperrt, wenn das Rig nicht im Datenbetrieb steht oder Split an ist — bisher kam nur eine Meldung, und bei USB statt USB-D wurde ein leerer Traeger oder das Mikrofon getastet (mode_guard)
- fix: Karte loescht beim Verlassen beide Timer und escaped jeden Fremdtext in Popups und Tooltips, die Popup-Beschriftungen laufen ueber t() — der Terminator-Timer lief nach jedem Besuch des Karten-Tabs weiter, und Kommentar und Land aus dem DX-Cluster gingen roh ins Popup-HTML (Audit F12, Texte aus F10)
- fix: DXpedition-Zeiten werden als UTC eingegeben und so beschriftet, die Statustexte laufen ueber t() — die Eingabe wurde als Ortszeit gedeutet, die Tabelle darunter zeigte UTC, also 1 bis 2 Stunden daneben (Audit F11, Texte aus F10)
- fix: NR-Lampe folgt dem Schalter nr_on, ANF und Tuner werden angezeigt; Texte in Rig-Panel, Decode-Liste, Live-Konversation, Log und SWR-Chart laufen ueber t(), Rig-Zuruecksetzen nennt keine feste Filterbreite mehr — die Lampe hing an der NR-Staerke, die Texte liefen am i18n-Gate vorbei und nannten 2700 Hz, wo die Icom-Profile 3600 Hz einstellen (Audit F6, F10)
- fix: /api/operators liefert den eQSL-QTH-Nickname mit, das Formular zeigt ihn und ein geleertes Feld loescht ihn — das Feld fehlte in der Antwort, das Formular startete immer leer und leer galt als unveraendert (Audit F9)
- fix: QSL-Bild verwirft sein Motiv, sobald die Karte wechselt, und eine verspaetete Antwort fuer die vorige Karte — in der Grossansicht blieb beim Blaettern mit den Pfeiltasten das alte Bild unter den neuen Daten stehen (Audit F8)
- fix: Bricht die Verbindung zur Station ab, steht oben rot „keine Verbindung seit …“ mit dem Fehler des Abrufs, und ein Klick auf ein Badge klappt Grund und Werte auf — vorher blieb die Oberflaeche mit alten Werten still stehen und der Badge-Klick schrieb nur in die Browser-Konsole (Audit F5)
- fix: QSO-Ton kommt, wenn der QSO-Zaehler des aktiven Operators waechst, Meldungen ueber t() und in UTC, QSO_GRACE hat einen Namen in Statusleiste und Banner — der Ton hing an QSO_REPORT/QSO_LOG → IDLE, kam also nie beim geloggten QSO (das laeuft ueber QSO_GRACE), dafuer bei Timeout und Skip (Audit F4)
- fix: Heute-Kacheln zaehlen nur QSOs des aktiven Operators, der ADIF-Export im Funk-Tab filtert auf ihn und der Dateiname kommt vom Server — vorher mischten Kacheln und Export DK9XR und DO3XR, die Datei hiess fest dk9xr_ft8.adif (Audit F7)
- fix: Konfigseite, Wizard, Rig- und Bedienpanel lesen eine gemeinsame Rig-Tabelle (lib/rigs.js) mit FT-817/818 — die Konfigseite kannte beide Modelle nicht, der Zugriff auf die Werksleistung warf und die Seite blieb leer (Audit F3)
- fix: Decoder gibt bis zu 150 statt 50 Decodes je Slot zurueck und zaehlt, wenn die Grenze erreicht wird — bei 60 Signalen fehlten die zehn schwaechsten wortlos; Audiopuffer gegen gleichzeitiges Lesen und Schreiben gesperrt
- docs: NVMe-Wache und Kernel-Mitschrift des MK2-Pi liegen jetzt unter deploy/mk2-nvme, install.sh-Hinweis und Kommentare an den Stand vom 14.11. angepasst — vendor/ft8_lib ist kein Submodul, FT4-Trennung per PSK geht nur auf 40/15/10 m
- fix: Vorab-Durchgang rechnet mit der Paritaet des richtigen Slots, FT4-Paritaeten ueberleben den Neustart richtig herum, Frequenzwechsel wartet das Ende der eigenen Aussendung ab, am Geraet ueber das Erlaubte gedrehte Leistung wird zurueckgestellt, Anmeldefehler bei QRZ und Club Log verbuchen nichts mehr als hochgeladen
- fix: Betriebsskripte — Self-Update meldet einen dauerhaften Abruffehler und startet rigctld nicht mehr mitten im CQ neu, Restore verlangt den Zielhost und ueberschreibt kein Logbuch ohne --ueberschreiben, ein zweiter install.sh-Lauf nimmt den Autostart nicht mehr weg; die fest ausgeschriebenen Units entsprechen wieder den Vorlagen
- fix: rigctld-Client liest eine Fehlerantwort nicht mehr als 'aus' und eine abgerissene Verbindung nicht mehr als 'gesetzt' — der PTT-Stuck-Waechter stellte bei 'RPRT -11' seinen Timer zurueck; Vorverstaerker und Abschwaecher kommen als Level statt als Funktion (am MK2 nachgesehen)
- docs: README — IC-7300MK2 im Betrieb, Bring-up mit --enable-services, --release-key und Dienstbenutzer, widerlegte Regeln als widerlegt, Panic sperrt nicht, 1818 Tests
- docs: architecture — Lese-Token statt ntfy_action_token, API ohne Token zu, Panic sperrt nicht, Zeit- und Dial-Guard, 22 Stufen, Abschnitt Autopilot mit seinen Grenzen
- docs: Betriebsdoku an den Code angeglichen — Sendeleistung nach Neustart und Bandwechsel, 22 Picker-Stufen, Self-Update mit Wartemodus und Tag-Namen, zwei Stationen, NVMe-Wache als Handinstallation
- fix: QRZ-Historie der gearbeiteten Stationen ueberlebt den Neustart — nach jedem Self-Update fehlte bis zu 24 h alles ausserhalb der eigenen Datenbank (1614 statt 7349 Rufzeichen), laengst Gearbeitete galten als neu
- feat: Spiegel schreibt auto_cq, auto_answer und die Betriebsart unter station, Locator ueber FT8_SPIEGEL_GRID — fuer das Stationsboard und einen zweiten Spiegel des MK2-Pi

## v0.195.1 — 2026-11-14
- fix: Autopilot setzt beim Moduswechsel immer den Dial, und der Dial-Guard verlangt den Dial der eingestellten Betriebsart — nach dem Neustart auf v0.195.0 rief der MK2 zwei Minuten lang FT4-CQ auf 21,074 MHz, weil ein veralteter Frequenzwert den FT4-Dial vortaeuschte

## v0.195.0 — 2026-11-14
- docs: Audit der ganzen Box vom 14.11. — 78 Befunde, 30 behoben, neun Fragen an den Betreiber
- fix: Decoder schreibt keine Debug-Zeilen mehr ins Journal, Controller wartet beim Start auf den Zeitabgleich — neun von zehn Journalzeilen waren 'N_FFT = …' (5400 je Stunde), und Telemetrie der ersten Sekunden trug die Uhr vom letzten Herunterfahren
- fix: naechtliche Sicherung holt beide Stationen, jede in ihr eigenes Ziel — der MK2-Pi war nirgends gesichert, und die Datenbank lag achtfach im Archiv (544 MB je Tag); pick_candidate wird mit aufgeraeumt
- fix: Self-Update prueft den Tag-Namen im signierten Objekt und loest den Wartemodus wieder — ein altes signiertes Tag liess sich unter neuem Namen unterschieben, und nach einem gescheiterten Checkout rief die Station niemanden mehr an
- fix: eQSL und LoTW geben QSOs bei Netzausfall nicht mehr auf, eQSL-Posteingang nur noch fuer den aktiven Operator — nach 13,5 h ohne Internet standen QSOs als hochgeladen im Log, und der MK2-Pi lud Raymonds 7857 Karten ein zweites Mal; haengendes tqsl wird beendet
- fix: Speichern der Konfigseite setzt nichts mehr zurueck, was das Formular nicht kennt, und liefert keine Zugangsdaten mehr zurueck — 72 von 124 Betriebseinstellungen fielen auf Werkswert; API ohne geladenen Token ist zu statt offen; eQSL-Passwort und QRZ-Logbuch-Schluessel standen in Journal und Aenderungshistorie; Anmeldung haengt bei falschem Passwort nicht mehr
- fix: Sendepfad nach Audit — Zeit-Guard hielt chrony ohne Quelle fuer synchron, SWR-Notabschaltung hob sich nach 10 min selbst auf, erster Burst nach Bandwechsel und Operatorwechsel liefen mit alter Leistung, nach Stop wurde noch gesendet, ALC-Sperre liess sich nicht quittieren
- feat: Autopilot versucht FT4 nur, wenn im Grossfeld FT4 gemeldet wird, und schreibt jeden Versuch mit der PSK-Lage mit — bisher loeste allein die FT8-Dichte den Wechsel aus, am 14.11. gingen drei von sieben Versuchen ohne QSO zurueck; ft4_probe_log, Messplan ft4_probe_psk
- docs: zweiter NVMe-Haenger am MK2-Pi — PCIe-Stromsparen aus, NVMe-Wache startet neu

## v0.194.1 — 2026-11-13
- fix: TX-zu-spaet-Meldung nennt den echten Zaehler, die Zeit auf 0,01 s und was der Decoder tat — stand '1.5 s, Limit 1.5 s, 0x in Folge, auf standard zurueckgeschaltet', obwohl nur die Zweiteilung zurueckkam
- docs: NVMe-Haenger am MK2-Pi — APST aus, Kernelmeldungen auf die SD-Karte

## v0.194.0 — 2026-11-12
- feat: Autopilot schaetzt die anderen Baender aus der PSK-Reporter-Aktivitaet im eigenen Feld — zaehlte nur das aktive Band und wechselte erst, wenn es einschlief; Schalter autopilot_psk_aktivitaet, bandwechsel_log, Messplan autopilot_psk

## v0.193.4 — 2026-11-12
- fix: Bandwechsel stellt den Filter aus dem Rig-Profil ein (Icom 3600 Hz) statt fest 2700 — galt als eigener Befehl, die Filterpruefung stellte nie zurueck

## v0.193.3 — 2026-11-12
- fix: Controller stoppt vor rigctld und nimmt die PTT noch zurueck — systemd stoppte beide zugleich, am MK2-Pi lief set_ptt(False) mitten im Senden ins Leere

## v0.193.2 — 2026-11-12
- fix: gpsd nimmt nicht mehr /dev/ttyACM0 als Rueckfall — am MK2-Pi war das der CI-V-Port des Funkgeraets

## v0.193.1 — 2026-11-12
- fix: zweiter install.sh-Lauf nimmt den Dienstbenutzer nicht mehr zurueck, IC-7300MK2 wird erkannt — am MK2-Pi liefen Units und Daten danach wieder als Anmeldebenutzer mit sudo

## v0.193.0 — 2026-10-31
- feat: Pi-Waerme je Minute (Temperatur, Luefter, Takt, Throttle-Fahnen) — get_throttled zeigte 0xe0000, Zeitpunkt war nicht feststellbar; Messplan pi_waerme, Bilanzabschnitt

## v0.192.1 — 2026-10-18
- fix: eigene Aussendung wird nicht mehr als Decode gefuehrt und nicht an PSK Reporter gemeldet — siebenmal 'DK9XR hoert DK9XR' 2000 Hz versetzt

## v0.192.0 — 2026-10-14
- feat: AGC langsam als festes FT8-Soll — AGC- und Tuner-Vergleich entschieden (langsam 891 gegen 722 Decodes je Block, Tuner ohne Gewinn)

## v0.191.1 — 2026-10-13
- fix: Station stoesst ein von NetworkManager aufgegebenes WLAN selbst wieder an — nach einem abgewiesenen Handshake blieb sie 26 Minuten ohne Netz

## v0.191.0 — 2026-10-12
- feat: Tuner-Vergleich (an/aus im 15-Minuten-Wechsel) mit Messplan-Eintrag und Bilanz-Abschnitt — werden wir mit Tuner besser gehoert?

## v0.190.1 — 2026-10-11
- fix: ausgeschaltetes Rig wird auch ohne Sendeversuch bemerkt und einmal gemeldet

## v0.190.0 — 2026-10-11
- fix: Antworten im laufenden QSO (Rapport, R-Rapport, RR73, 73), die zu spaet im Slot faellig werden, gehen zur naechsten eigenen Slot-Grenze hinaus statt zu entfallen

## v0.189.1 — 2026-10-11
- fix: verworfener erster Anruf wird an der naechsten Slot-Grenze nachgeholt statt auszufallen; 'spaet' richtet sich nach der Uhr — Stufe 2 loeste seit v0.189.0 jede Wiederholung 30 s zu spaet aus

## v0.189.0 — 2026-10-11
- fix: spaet decodiertes CQ des Partners verbraucht keine Wiederholung mehr — die Antwort wird vorgemerkt und an der naechsten passenden Slot-Grenze gesendet, statt mitten im Slot zu entfallen

## v0.188.1 — 2026-10-11
- feat: SWR-Protokoll bucht schon Aenderungen ab 0,05 — ohne Tuner misst die Reihe die Antenne

## v0.188.0 — 2026-10-11
- feat: Soll des Antennentuners einstellbar (an/aus/egal), ohne Meldungen — auf der Station aus, damit der SWR-Schutz die Antenne selbst sieht

## v0.187.1 — 2026-10-11
- fix: bei ausgeschaltetem Rig schreibt die Station nicht mehr je Slot und je Minute ins Protokoll

## v0.187.0 — 2026-10-10
- feat: eine ruhige Meldung, wenn das Rig vom USB verschwindet (mit Indizien: ausgeschaltet oder Stoerung), keine Wiederholung nach Neustarts, Meldung beim Wiedereinschalten; Verstell-Meldungen hoechstens alle zehn Minuten je Einstellung

## v0.186.2 — 2026-10-10
- fix: rigctld-Waechter wartet still auf das Rig, statt ueber systemd alle zehn Sekunden neu zu starten

## v0.186.1 — 2026-10-10
- fix: Waechter beendet rigctld, wenn das Rig vom USB verschwindet, und systemd startet es neu, sobald es wieder da ist

## v0.186.0 — 2026-10-10
- fix: Station kommt nach Aus- und Wiedereinschalten des Rigs von selbst zurueck — rigctld wird immer neu gestartet, die Tonaufnahme wartet auf die Soundkarte statt beim Dienststart aufzugeben; AGC-Vergleich zaehlt Bloecke ohne Rig nicht mit

## v0.185.1 — 2026-10-10
- fix: Versorgungs-Protokoll bucht keine Messwerte vom Uebergang Senden/Empfang mehr; Diagramm und Bilanz lassen die schon gebuchten aus

## v0.185.0 — 2026-10-10
- feat: AGC-Vergleich (schnell, langsam, aus) im 15-Minuten-Wechsel mit Messplan-Eintrag und Bilanz-Abschnitt; Icom-Profile stellen immer den breitesten Filter (3600 Hz) ein; AGC-Namen folgen hamlib

## v0.184.0 — 2026-10-10
- fix: Testlauf blieb haengen — liegen gelassene DB-Engines werden nach jedem Test und beim Ersetzen geschlossen; Filter unter 2500 Hz wird auf den breiten zurueckgestellt (WSJT-X-Handbuch: breitester Filter)

## v0.183.0 — 2026-10-10
- feat: Rauschsperre (SQL) am Rig wird ueberwacht und geoeffnet — am Ersatzgeraet stand sie auf 39 %

## v0.182.0 — 2026-10-10
- feat: solange die Station laeuft, stellt sie alle ueberwachten Rig-Einstellungen auf das FT8-Soll zurueck — auch Daempfungsglied, Kompressor und USB-Audiopegel

## v0.181.0 — 2026-10-10
- feat: Station schaltet den eingebauten Antennentuner wieder ein und VOX ab, statt beides nur zu melden (rig_tuner_einschalten)

## v0.180.0 — 2026-10-10
- feat: alle Rig-Profile nehmen das neuere hamlib unter /opt/hamlib, wenn es da ist — am IC-7300 gegen 4.6.2 verglichen und im Sendebetrieb erprobt; Versorgungs-Protokoll ohne Zeile je Messwert, Tamper-Meldung nennt die Abweichung richtig

## v0.179.0 — 2026-10-08
- feat: Profil fuer das IC-7300MK2 vorbereitet (hamlib 4.7.2 neben dem der Distribution, deploy/hamlib-bauen.sh); Erstinstallation schlaegt die halbe Rig-Leistung als Anfangswert vor

## v0.178.0 — 2026-10-06
- feat: Versorgungsspannung und Endstufenstrom des Rigs mitschreiben, plotten und bei Abweichung melden — nach dem Ausfall des IC-7300 am 02.10. liess sich das Netzteil nicht belegen
- messplan: Bandrand entschieden — Grenze bleibt bei 400 Hz (Mischeffekt, Sendeposition nicht ursaechlich)
- fix(bilanz): Bandrand-Abschnitt trennt Anrufe unter 400 Hz vom Bereich 400-499 Hz

## v0.177.1 — 2026-09-29
- feat: nach Stop keine Rig-Meldungen und kein Zuruecksetzen — das Rig gehoert dann dem, der davor sitzt
- feat: nach Stop keine Rig-Meldungen und kein Zuruecksetzen — das Rig gehoert dann dem, der davor sitzt

## v0.177.0 — 2026-09-29
- feat: Rig-Ueberwachung auf Notch, RIT, Delta-TX, Split, HF-Verstaerkung und PBT erweitert; Tuner, Kompressor, VOX und USB-Pegel melden; Lautstaerke nie

## v0.176.1 — 2026-09-28
- fix: Status zeigt, ob NR/ANF an sind und das Daempfungsglied steht

## v0.176.0 — 2026-09-28
- feat: NR, NB und Auto-Notch am Rig im Datenbetrieb erkennen und abschalten, Daempfungsglied melden

## v0.175.0 — 2026-09-28
- feat: Release-Schluessel in Sicherung, Wiederherstellung und install.sh (--release-key); Pfad-Vorhersage abgeschaltet, MUF-Frage entschieden

## v0.174.1 — 2026-09-28
- docs: SSH-Ziel ft8-pi5 statt des toten Knotens ft8

## v0.174.0 — 2026-09-28
- feat: Self-Update prueft die Tag-Signatur vor dem Update; release.sh signiert mit dem SSH-Schluessel
- fix: MUF-Zuordnung im Stundentakt der Vorhersage (+/-2 Viertelstunden) — 66 % statt 91 % zugeordnet

## v0.173.0 — 2026-09-28
- feat: Controller und rigctld unter eigenem Dienstbenutzer ohne sudo (SERVICE_USER); Umstellung per deploy/dienstbenutzer-einrichten.sh

## v0.172.1 — 2026-09-28
- fix: Notfall-Hotspot sendet mit der Passphrase aus config.yaml statt mit dem Platzhalter aus dem Repo; ohne gueltige Passphrase kein Hotspot

## v0.172.0 — 2026-09-28
- feat: Lese-Token fuer den dk9xr.de-Spiegel — der Webserver bekommt nicht mehr den Master-Token
- fix: Sicherung meldet Fehlschlaege statt sie als Erfolg zu zaehlen; Offline-Fall mit Frist, keine leeren Staende mehr
- messplan: Sonnenindizes am 22.09. gelesen — K-Index nur Hinweis (r=+0,25), Sonnenfluss braucht 10 Tage; neu am 12.10.
- feat: Sicherung zweigeteilt (Archiv taeglich, QSL-Karten als Spiegel), Aufraeumen und Doku

## v0.171.1 — 2026-09-21
- fix: Betriebsfenster nach Kontinenten trennen — die gemeldete Abendschwaeche war die Mischung, nicht die Tageszeit

## v0.171.0 — 2026-09-21
- feat: Betriebsfenster je Tageszeit aus den Empfangsberichten, blinder SWR-Sensor wird benannt, hoechstens zwei A/B gleichzeitig

## v0.170.3 — 2026-09-21
- fix: Pfad-Vorhersage hoechstens einmal je Stunde — der Dienst rechnet alle 15 min, wir holten 1900-mal am Tag
- messplan: DXCC-Frage vorgelegt, Sebastian sammelt erst weiter — neu lesen am 19.10.

## v0.170.2 — 2026-09-21
- feat: die neun offenen Messreihen auswerten, MUF-Zuordnung auf 16 Empfangsfelder, MUF-Abfrage ueber ein Zeitraster (7 min -> 2 min)

## v0.170.1 — 2026-09-21
- docs: Schwach-Filter in flags.md als widerlegt vermerkt

## v0.170.0 — 2026-09-21
- feat: Schwach-Filter abgeschaltet (widerlegt), Kontrollarm-Kampagne beendet — Anteil zurueck auf 0,1
- regelregister: Kontinent-Gate belegt (3,3 % gegen 16,0 %), Schwach-Filter widerlegt (16,9 % gegen 16,0 %, A/B z=-0,12)

## v0.169.2 — 2026-09-18
- fix: eQSL-Posteingang stuendlich statt zweimal am Tag abgleichen — neue Karten hingen bis zu 12 h, ehe sie auf dk9xr.de erschienen

## v0.169.1 — 2026-09-18
- self-update: Kommentar zu _ft8_native.c nachgezogen — seit v0.169.1 nur noch ignoriert
- chore: _ft8_native.c nicht mehr im Repo — Generat des cffi-Builds, machte jeden Checkout auf dem Pi dirty

## v0.169.0 — 2026-09-18
- feat: jt9-Funde nicht mehr neu anrufen — 0 von 50 gegen 27 von 170; in laufenden QSOs bleibt jt9
- messplan: Kontrollarm am 18.09. gelesen — 23,4 h Kontrolle, Regel verlangt 30; Termin 20.09.

## v0.168.2 — 2026-09-17
- feat: Antwortfrequenz und Fernziel-Gate entschieden; Ausweichen am Rand eigener Schalter
- feat: Messplan — jede Messreihe mit Frage, Entscheidungsregel und Lesetermin

## v0.168.1 — 2026-09-17
- feat: Decodes und Anrufversuche merken sich ihre Decoder-Stufe

## v0.168.0 — 2026-09-17
- feat: Rufzeichen-Varianten gehen nie ins Heimat-Log — bei keinem der vier Dienste

## v0.167.3 — 2026-09-17
- fix(sicherheit): GET /api/config lieferte das eQSL-Passwort im Klartext aus

## v0.167.2 — 2026-09-17
- fix: automatisch gefundene DXpeditionen gelten fuer jeden Operator
- fix: Bilanz trennt Nachgeben von Verwerfen und wertet die Sonnenindizes aus

## v0.167.1 — 2026-09-17
- feat: Spiegel holt das Tagesprofil; Laender darin nach Flagge zusammengefasst

## v0.167.0 — 2026-09-17
- fix: ALC-Regler meldet den Sweet-Spot auch in der ersten Stunde nach dem Start
- feat: Tagesprofil der Empfangsberichte je Band, Kontinent und Stunde

## v0.166.1 — 2026-09-16
- fix: je Station hoechstens eine Kartenabfrage pro Runde

## v0.166.0 — 2026-09-16
- feat: Kartenabrufe holen zuerst Stationen, die noch nicht zu sehen sind
- docs: Posteingang, Spiegel und Kartengalerie ins README; interne Adressen raus
- feat: Spiegel der Stationsdaten auf den Webserver

## v0.165.0 — 2026-09-16
- feat: QSL-Galerie zeigt je Station eine Karte
- feat: QSL-Galerie zeigt je Station eine Karte

## v0.164.2 — 2026-09-16
- fix: QSL-Kacheln zeigten den Alt-Text statt der Karte

## v0.164.1 — 2026-09-16
- fix: Kartenabruf haelt die Transaktion nicht mehr fuenf Minuten offen

## v0.164.0 — 2026-09-16
- feat: QSL-Galerie zum Durchblaettern in der Oberflaeche

## v0.163.0 — 2026-09-16
- feat: eQSL-Posteingang holen, Karten lokal vorhalten
- test: Schwach-Gate im Kontrollarm ohne starren A/B-Arm pruefen

## v0.162.0 — 2026-09-16
- feat: Kontrollarm misst jede Gate-Stufe einzeln
- fix: zwei Fehlschluesse in der Bilanz abstellen
- fix: Bestaetigungsueberschuss nicht als LoTW-Wirkung ausgeben
- feat: Bestaetigungsstand messbar machen

## v0.161.0 — 2026-09-15
- build: Frontend mit der Station-Location-Zeile
- feat: LoTW signiert getrennt nach Sende-Rufzeichen
- docs: LoTW-Einrichtung nach der Inbetriebnahme korrigiert

## v0.160.1 — 2026-09-15
- test: Stundenspanne der Tageszeile auf den Inhalt pruefen, nicht auf die Ueberschrift

## v0.160.0 — 2026-09-15
- fix: Bilanz kennzeichnet den laufenden Tag und die abgedeckten Stunden
- docs: Kontamination im Antwortfrequenz-A/B beziffert (~22 von 779 Zeilen)

## v0.159.0 — 2026-09-15
- fix: CQ-Wiederholungen getrennt messen, Wochenauswertung der Antwortstrategie

## v0.158.0 — 2026-09-15
- fix: Erwartungswert-Modell abgeschaltet, Bilanz warnt vor kurzer Messzeit

## v0.157.0 — 2026-09-14
- feat: Plausibilitaetssperre — kein Logeintrag ohne Sendung an uns

## v0.156.0 — 2026-09-14
- fix: ein RR73 an einen Dritten ist keine Bestaetigung an uns

## v0.155.0 — 2026-09-14
- fix: p_cq-Messung abgeschaltet — sie zaehlte fremde Erfolge als CQ-Ertrag

## v0.154.0 — 2026-09-14
- feat: LoTW-Upload ueber die TQSL-Kommandozeile

## v0.153.1 — 2026-09-14
- fix: eQSL-Meldungen zaehlen statt aufzaehlen

## v0.153.0 — 2026-09-14
- fix: eQSL-Upload startet auch ueber die Operator-Verwaltung
- fix: eQSL-Kontoname statt 'QTH-Kennung' — das Feld ist kein Ort

## v0.152.3 — 2026-09-14
- fix: release.sh laesst die Tests laufen, bevor es taggt

## v0.152.2 — 2026-09-14
- test: Startstellen des eQSL-Loops zaehlen, statt genau eine zu erwarten

## v0.152.1 — 2026-09-14
- fix: eQSL-Upload startet auch ohne Neustart, sobald Zugangsdaten eingetragen sind

## v0.152.0 — 2026-09-14
- feat: eQSL.cc-Upload — Karten entstehen dort, wir liefern die QSOs

## v0.151.1 — 2026-09-14
- fix: rigctld-Neustart durch den Envfile-Sync nur, wenn die Station nichts sendet

## v0.151.0 — 2026-09-14
- feat: Yaesu FT-817/818 am Digirig Mobile als Rig — vorbereitet ohne Geraet

## v0.150.0 — 2026-09-14
- feat: Erwartungswert-Modell als A/B gegen die Filterkette
- docs: Bilanz-Befehl und die vier entscheidenden Abschnitte in der Betriebsdoku

## v0.149.0 — 2026-09-14
- feat: Regelregister mit Verfallsdatum und monatliche Selbstpruefung

## v0.148.0 — 2026-09-14
- feat: permanenter Kontrollarm — 10 % der Zeit ohne Lohnt-sich-Gates

## v0.147.0 — 2026-09-14
- feat: Zeitprotokoll je Zustand — QSOs je Stunde statt je Anruf; Wartezeit gemessen

## v0.146.0 — 2026-09-14
- feat: Kandidatenprotokoll — jeder Kandidat eines Slots mit seinem Schicksal

## v0.145.0 — 2026-09-14
- feat: Schwelle fuer schwache Ziele adaptiv und wertabhaengig

## v0.144.0 — 2026-09-14
- fix: Konfigurations-Neuladen loeste Manipulationsalarm fuer die Sendeleistung aus

## v0.143.0 — 2026-09-14
- feat: A/B — verwerfen wir zu viel? Der Filter fuer schwache Ziele laeuft nur noch halb

## v0.142.0 — 2026-09-14
- feat: A/B des Stunden-Tiers beendet — und die Historie fing den Hauptweg nicht

## v0.141.0 — 2026-09-13
- feat: Push-Meldungen ohne Aktionsknoepfe — der Steuer-Token lag offen

## v0.140.0 — 2026-09-13
- fix: Nachstempeln buchte Erfolge doppelt — Wettlauf der beiden Telemetrie-Schritte
- docs: das S-Meter meldet das Geraet selbst als Null — CI-V-Mitschnitt
- docs: das tote S-Meter liegt nicht an hamlib

## v0.139.0 — 2026-09-13
- fix: vier Luecken in der Datenerfassung

## v0.138.0 — 2026-09-12
- fix: Bilanz stuerzte im neuen A/B-Abschnitt ab, und urteilte bei zu duennen Daten

## v0.137.3 — 2026-09-12
- fix: Anmeldemaske erschien auch dort, wo der Server keinen Token verlangt

## v0.137.2 — 2026-09-12
- fix: Deckkraft-Regler der MUF-Ebene war wirkungslos

## v0.137.1 — 2026-09-12
- fix: MUF-Ebene blieb leer — ein Bild kann keinen Auth-Header senden

## v0.137.0 — 2026-09-12
- feat: MUF-Weltkarte als Kartenebene

## v0.136.0 — 2026-09-12
- feat: Stunden-Tier aus der Anruf-Telemetrie statt aus der QSO-Tabelle
- fix: aeltere DB-Kopien rissen die Bilanz ab
- docs: Ueberlagerung erklaert die Decoder-Verluste nicht
- docs: Docstring-Kopfzeile sagte weiter synchronous=NORMAL

## v0.135.0 — 2026-09-12
- fix: Grayline aus dem Grid statt aus der Landesmitte; ALC-Regler meldet sich
- fix: kein voller Cooldown nach picked_another
- fix: SQLite synchronous=FULL — NORMAL stammte aus SD-Karten-Zeiten

## v0.134.0 — 2026-09-12
- fix: Empfangsfelder nach Berichtsumme statt nach Spitzenreiter
- feat: Ersatz fuer den fehlenden Empfangsbeleg — und er traegt

## v0.133.0 — 2026-09-12
- feat: Vorhersagen dorthin, wo uns wirklich jemand hoert
- fix: zwei Fehler in meiner eigenen MUF-Auswertung
- feat: drei Messreihen bekommen einen Abnehmer
- docs: README und Architektur auf den Stand von heute gebracht
- fix: Logs ueberlebten keinen Neustart
- test: die Zweisprachigkeit der Oberflaeche wird jetzt geprueft
- test: Stub des Filterzaehler-Tests kannte db_enabled nicht

## v0.132.0 — 2026-09-12
- feat: Filterstufen bekommen eine Tageshistorie
- test: Rauchtest fuer die Bilanz — 16 Abschnitte, vorher ungetestet

## v0.131.0 — 2026-09-12
- fix: Rauschreihe mass den Wert, der bei diesem Rig kaputt ist

## v0.130.0 — 2026-09-12
- fix: die Wunschliste wurde vom Cooldown ausgehebelt
- fix: Bilanz schickte einen Header, den niemand liest
- docs: context_health-Zahlen gelten je Slot, nicht kumuliert

## v0.129.0 — 2026-09-12
- fix: die seltensten DXCC waren fuer den Picker unsichtbar

## v0.128.0 — 2026-09-12
- feat: die strenge Auswahl sagt jetzt, wenn sie greift
- docs: stiller Deckel auf den Report-Wiederholungen benannt

## v0.127.0 — 2026-09-12
- fix: Hotspot springt nicht mehr nach einer Minute Aussetzer an

## v0.126.0 — 2026-09-12
- feat: der Hotspot ist keine Sackgasse mehr

## v0.125.0 — 2026-09-12
- fix: "taegliche" Wartung lief fuenf Minuten nach jedem Neustart
- docs: Hotspot-Modus und seine Folgen im Betriebsleitfaden
- fix: Sicherung zielte auf den toten Tailscale-Knoten
- docs: Betriebsleitfaden erklaert, was die ntfy-Meldungen bedeuten
- docs: Schwelle des Upload-Waechters an 219 QSOs nachgemessen
- fix: MUF-Tabelle zeigt die Gelegenheiten, nicht nur die Treffer
- feat: Bilanz sagt jetzt, ob ein Unterschied echt ist
- fix: Sicherung prueft jetzt, ob die Datenbank heil ist — und laeuft taeglich

## v0.124.0 — 2026-09-12
- feat: Waechter meldet liegengebliebene Uploads

## v0.123.0 — 2026-09-12
- fix: ClubLog sagt "Dupe", wir suchten "duplicate"

## v0.122.0 — 2026-09-12
- fix: abgebrochene QSOs bleiben ueber einen Neustart fortsetzbar

## v0.121.0 — 2026-09-12
- fix: QRZ-Logbuchabgleich lief 81-mal in 48 Stunden statt zweimal

## v0.120.0 — 2026-09-12
- fix: Strict-Modus und Fehlschlag-Eskalation ueberleben den Neustart
- fix: hamqsl-Abruf am gemessenen Stundenrhythmus statt am geratenen

## v0.119.0 — 2026-09-12
- fix: Abruf der Pfadvorhersage am Stundenlauf des Dienstes ausrichten
- feat: qso_bilanz wertet Empfangsberichte und Pfadvorhersage aus

## v0.118.0 — 2026-09-12
- fix: ungenutzte Importe in der Pfad-Vorhersage-Schleife

## v0.116.0 — 2026-09-12
- fix: Grid-Ausnahme fraß das Fernziel-Gate, Vorab-Decode gemessen wirkungslos

## v0.115.0 — 2026-09-11
- feat: Waechter gegen dauerhaft haengende Sendesperre

## v0.114.0 — 2026-09-11
- fix: Sperre aus der Startphase blieb haengen, die Station funkte nicht mehr

## v0.113.0 — 2026-09-11
- fix: fehlender SWR-Wert heisst 'unbekannt', nicht 'perfekt'

## v0.112.0 — 2026-09-11
- feat: Stehwellenverlauf wird aufgezeichnet

## v0.111.0 — 2026-09-11
- feat: Empfangsberichte werden gespeichert statt weggeworfen
- docs: Warnhinweise zum Entwickler-Stack auf die Regel statt auf den Anlass gestuetzt

## v0.110.0 — 2026-09-11
- fix: A/B-Arm des Fernziel-Gates lief in Slots statt in Zeitbloecken
- test: Kette vom Fernziel-Gate bis zum CQ-Fallback festgenagelt

## v0.109.0 — 2026-09-11
- feat: Fernziel-Gate fuer den Alleingang, mit A/B-Schalter
- feat: qso_bilanz.py zeigt die A/B-Auswertung des Vorab-Decodes
- test: stille Kopplung der Slot-Paritaets-Formel festgenagelt
- test: Quelltextpruefungen durch Verhaltenstests ersetzt
- docs: Vorab-Decode auf den tatsaechlichen Stand gebracht

## v0.108.0 — 2026-09-11
- fix: Reputation, Sendemarke und Logzeile standen vor den Verwerfungspunkten

## v0.107.0 — 2026-09-11
- fix: regulaerer Durchgang verarbeitete alle Vorab-Decodes ein zweites Mal

## v0.106.0 — 2026-09-11
- fix: zwei Folgefehler der Vorab-Sendung

## v0.105.0 — 2026-09-11
- fix: Vorab-Decode fuehrte seine Entscheidung nie aus

## v0.104.0 — 2026-09-11
- fix: A/B-Takt des Vorab-Decodes lief synchron zum Sende-Rhythmus
- docs: Auswertung des Vorab-Decodes und die zwei Fallstricke

## v0.103.0 — 2026-09-11
- feat: Sendeversatz je Anrufversuch in der Telemetrie

## v0.102.0 — 2026-09-11
- fix: Wiederaufnahme-Zaehler verfiel nie, Vorab-Decode lief in Sende-Slots

## v0.101.0 — 2026-09-11
- fix: QSO-Cooldown von 30 auf 360 Minuten
- docs: Wartezeit bis zur Slot-Grenze in Architektur und Flags

## v0.100.1 — 2026-09-11
- fix: vorab entschiedene Aussendung wartet auf die Slot-Grenze

## v0.100.0 — 2026-09-11
- fix: drei Konfigurationsschalter liefen ins Leere

## v0.99.1 — 2026-09-11
- fix: Vorab-Decode-Statistik wurde vom regulaeren Durchgang geloescht

## v0.99.0 — 2026-09-11
- fix: wiederholter Report des Partners nimmt das QSO wieder auf
- docs: Reihenfolge beim Setzen neuer Konfigurationsschalter
- docs: Wortdopplung im README-Absatz zum Decode-Fenster aufloesen
- docs: Vorab-Decode in Architektur, Flags und README

## v0.98.0 — 2026-09-11
- feat: Vorab-Decode vor der Slot-Grenze, mit A/B-Schalter

## v0.97.0 — 2026-09-11
- feat: Zeitaufteilung im Slot bis zur Sendeentscheidung messen

## v0.96.0 — 2026-09-11
- fix: RR73 nachschicken, wenn der Partner weiter auf uns wartet
- docs: Anlaufverhalten von gearbeitete_calls festhalten

## v0.95.0 — 2026-09-11
- fix: PSK-Liste ueberlebt den Neustart

## v0.94.0 — 2026-09-11
- fix: gelernte Slot-Paritaeten ueberleben den Neustart
- docs: Lesart der Datenbasis-Anzeige klarstellen

## v0.93.0 — 2026-09-11
- fix: Picker-Kontext stammte aus den Decodes des vorigen Slots

## v0.92.0 — 2026-09-11
- fix: Erfolgs-Cooldown ueberlebt jetzt den Neustart

## v0.91.0 — 2026-09-11
- feat: Picker-Filterstufen zaehlen mit, was sie wegnehmen

## v0.90.0 — 2026-09-11
- fix: Doppel-QSOs durch zu kurzen Erfolgs-Cooldown
- docs: Begruendung des Paritaets-Fixes richtiggestellt

## v0.89.0 — 2026-09-10
- fix: Slot-Paritaets-Pruefung war gegen den falschen Slot gerichtet
- docs: README auf Entwicklerperspektive umgestellt
- fix: dev_run.py lud Simulator-Decodes zu pskreporter.info hoch

## v0.88.0 — 2026-09-10
- fix: Randfrequenzen weichen auf den ruhigen Bin aus statt gefiltert zu werden
- docs: veralteten Kommentar zur Telemetrie korrigiert, Negativbefunde festgehalten

## v0.87.1 — 2026-09-10
- fix: Empfangsabfrage pausierte dauerhaft, seit CQ und Hunting zusammen laufen
- tools: qso_bilanz.py — Abschlussquoten nach Weg, Kennzahl der Sequenz-Loecher

## v0.87.0 — 2026-09-10
- fix: Wunschliste erreicht den Picker, Telemetrie erfasst eingehende Anrufe

## v0.86.0 — 2026-09-10
- fix: vier weitere Sequenz-Loecher geschlossen, toten Zustand entfernt

## v0.85.0 — 2026-09-10
- fix: R-Report des Partners schliesst das QSO ab statt in den Timeout zu laufen

## v0.84.5 — 2026-09-10
- fix: ntfy verwarf jede Push-Nachricht mit Sperre-loesen-Knopf
- docs: Sprache auf besetzten Betrieb ziehen
- docs: architecture — Multicore-Decoder und einstufiger Betrieb auf dem Pi 5
- docs: README auf den Stand vom 9.9. — Multicore-Decoder, voller Modus vor der Sendeentscheidung, Pi 5

## v0.84.4 — 2026-09-09
- fix: gemerkte Sendeleistung ueberlebt den Neustart

## v0.84.3 — 2026-09-09
- fix: boot_mode merkt sich beide Schalter; Decoder-Stufen getrennt protokolliert

## v0.84.2 — 2026-09-09
- docs: extreme in Stufe 1 auf dem Pi 5 dokumentiert; Decoder-Log meldet Stufenwechsel

## v0.84.1 — 2026-09-09
- decoder: LDPC-Faktor in Stufe 1 auf late_ldpc_pct deckeln, wenn der volle Modus dort laeuft

## v0.84.0 — 2026-09-09
- decoder: Kandidatenschleifen mit OpenMP parallel — extreme auf dem Pi 5 von 2,2 auf 1,0 s
- docs: Pi-5-Messreihen und Multicore-Umbauplan fuer den Decoder

## v0.83.3 — 2026-09-09
- decoder: Subtraktionsschwelle von 20 auf 15 (Messung am Pi 5: 312 statt 311 Referenz-Decodes bei 15 statt 17 unbestaetigten, gleiche Laufzeit)

## v0.83.2 — 2026-09-09
- fix: cty.dat geht bei Umzug und Neuinstallation verloren (Backup/Restore/Installer)

## v0.83.1 — 2026-09-09
- fix: CQ-Idle-Warnung abschaltbar machen und ntfy-Ablehnungen diagnostizierbar
- docs: Runbook um den tatsaechlichen Pi-5-Umzug ergaenzt (Trixie ohne custom.toml, NVMe-Klon, WLAN, SSH-Bremse)
- docs: RTC-Batterie im Runbook — BAT-Anschluss identifizieren, Ladeschaltung bei CR2032 aus lassen
- docs: Runbook um den getrennten Aufbau ergaenzt (Pi 5 in der Firma, Rig kommt spaeter)

## v0.83.0 — 2026-09-08
- fix: TX bleibt gesperrt, wenn rigctld gar nicht erst hochkommt

## v0.82.3 — 2026-09-08
- fix: decoded.txt war versehentlich eingecheckt; Self-Update raeumt Laufzeit-Artefakte weg

## v0.82.2 — 2026-09-08
- fix: jt9 schreibt decoded.txt nicht mehr ins Repo (blockierte das Self-Update)
- docs+scripts: Backup und Restore der Appliance, Runbook fuer den Umzug auf den Pi 5

## v0.82.1 — 2026-09-08
- feat: jt9 fuer FT4 (-5) und WSJT-X-AP (-X 1 mit Call/Partner) freigegeben — gemessen, unsichere AP-Decodes verworfen

## v0.82.0 — 2026-09-08
- feat: jt9 Tiefe 3 im Sendezyklus (QSO/CQ), FT4- und AP-Plumbing fuer jt9 (beides bis zur Messung aus)
- feat: jt9 Tiefe 3 im Sendezyklus (QSO/CQ), FT4- und AP-Plumbing fuer jt9 (beides bis zur Messung aus)
- docs: dritte Decoderstufe (jt9) in architecture.md/.de.md und README-Hardware

## v0.81.0 — 2026-09-08
- feat: Stufe 3 — WSJT-X' jt9 als Unterprozess neben Stufe 2 (Korpus 88 % -> 98 % der WSJT-X-Decodes)
- docs: README.de — versehentlich geloeschte Abschnitte (Architektur, Schnellstart, Inbetriebnahme) wiederhergestellt
- docs: README auf Stand v0.80.0 — Pi 4B, 22 Picker-Stufen, Decoder/Antwortstrategie/Rig-Leitplanken, Gewitter- und Self-Update-Text; GitHub-Beschreibung und Topics gesetzt

## v0.80.0 — 2026-09-08
- feat: adaptiver CQ-Fallback, eine Wiederholung statt zwei, Kontinent-Gate mit PSK-Ausnahme

## v0.79.1 — 2026-09-07
- fix: Gewitterwarnung nur bei Eintritt in 10 km und bei deutlicher Annaeherung

## v0.79.0 — 2026-09-07
- feat: Antenne 'Bandwechsel ohne Abstimmung' — Autopilot wechselt das Band nur mit dieser Freigabe

## v0.78.0 — 2026-09-07
- feat: Self-Update wartet nur das laufende QSO ab (Drain statt Skip)

## v0.77.3 — 2026-09-07
- fix: Antwortmodus aus beendet den CQ-Fallback (Box rief sonst weiter CQ)

## v0.77.2 — 2026-09-07
- fix: Self-Update findet im Hunting-CQ-Fallback ein Fenster (status.update_safe)

## v0.77.1 — 2026-09-07
- fix: CQ-Idle-Push schweigt im Hunting-CQ-Fallback; Fallback-Deckel (20 CQs -> 10 min Pause)

## v0.77.0 — 2026-09-07
- feat: Antwortstrategie aus der Pick-Telemetrie — Schwach-Gate mit PSK-Ausnahme, CQ-Fallback, A/B Antwortfrequenz, Kontinent-Prior

## v0.76.0 — 2026-09-06
- feat: Rig zuruecksetzen — Button (PKTUSB, 2700 Hz, Dial) und optionaler Auto-Restore aus der Tamper-Erkennung

## v0.75.5 — 2026-09-06
- fix: ALC-Regelung und SWR-Runaway messen nur waehrend eigener Bursts

## v0.75.4 — 2026-09-06
- fix: Stufe-2-Decodes senden nie in einen laufenden Burst und zaehlen nie als slot-getriebener TX

## v0.75.3 — 2026-09-06
- fix: Stufe-2-Decodes senden nie in einen laufenden Burst und zaehlen nie als slot-getriebener TX

## v0.75.2 — 2026-09-06
- feat: eigener Call und QSO-Partner jeden Slot in der Known-Call-Tabelle

## v0.75.1 — 2026-09-06
- fix: Known-Call-Tabelle nahm alle Python-Eintraege in EINEM Slot auf (n22=0-Dedupe)
- chore: Decoder-Korpus-Benchmark als Repo-Skript (scripts/bench_decoder_corpus.py), Doku-Verweis

## v0.75.0 — 2026-09-06
- feat: FT4 — 2-Symbol-Analysefenster fuer den osr-4-Pass, kohaerente Subtraktion, Pass-Dedupe; Doku Pi 4B/Decoder-Stand
- test: Tier-Zaehler 21 (lonely_cq); Feinsync-Raster als Knoepfe (9x9 bleibt Optimum: 309 vs 307/308)

## v0.74.0 — 2026-09-06
- feat: Hunt-Tier lonely_cq — einsame CQ-Rufer bevorzugen (Pick-Telemetrie: 56 % went silent)

## v0.73.0 — 2026-09-06
- feat: Feinsynchronisation + symbolsynchrone Demodulation im Hint-Pass — Korpus 300 -> 309 Treffer

## v0.72.1 — 2026-09-06
- feat: std-Pass mit time_osr 4, Dedupe ueber die Nutzlast statt CRC-14, Stufe-2-LDPC 150 %

## v0.72.0 — 2026-09-06
- feat: Analysefenster pro Decoder-Pass, Hint-Pass auf osr 4 — Korpus 285 -> 299 Treffer

## v0.71.0 — 2026-09-06
- feat: OSD-Decoder im Hint-Pass (ordered statistics decoding), Known-Call-Gate nicht mehr zirkulaer

## v0.70.0 — 2026-09-06
- fix: Decoder-dt auf WSJT-X kalibriert, Subtraktion jetzt kohaerent, Stack-Ueberlauf im Hash-Lookup

## v0.69.0 — 2026-09-06
- feat: Hunting — gerichtete CQs respektieren, Antwort auf freier Frequenz, Stufe 2 mit mehr LDPC

## v0.68.0 — 2026-09-06
- fix: two_stage/late_pass_sink per setattr — decode_source ist als Callable typisiert (mypy-Gate)
- feat: zweistufiger Decoder — Standard-Pass entscheidet ueber TX, der teure Rest laeuft nebenher

## v0.67.2 — 2026-09-06
- fix: AP-Aktiv-Check fragt hostapd statt der oneshot-Unit, Stop-Skript idempotent
- fix: Captive-Portal geht auf dem Handy auf, SSID heisst ft8-hotspot, AP-Stop verbindet WLAN wieder
- docs: GPS→chrony-Pfad am 06.09. gemessen — funktioniert mit Fix (±200 ms), NTP bevorzugt

## v0.67.1 — 2026-09-06
- fix: manueller CQ-/Reply-Klick sendet nicht mehr mitten im Slot (B4)
- fix: Self-Update setzt das generierte _ft8_native.c vor dem Checkout zurueck

## v0.67.0 — 2026-09-06
- fix: AP-Fallback startet jetzt wirklich — Watchdog im Controller, eigene hostapd-Unit
- fix: Upload-Pfad — kein Fremdkonto fuer verwaiste QSOs, QRZ-Sync liest den Key pro Zyklus
- fix: Lizenztabelle gegen AFuV Anlage 1, CEPT-Gruende zweisprachig, Config-Lock
- fix: TX-Start-Versatz zur Slot-Grenze messen, Audio-Gain pro Rig persistieren
- fix: Sendepfad-Guards schliessen — Zeit, Dial, set-freq, Akku, PTT beim Start
- docs: hostapd-Kommentare sagen, was wirklich passiert (PSK wird nicht gerendert)
- fix: TX sperren wenn das Rig nicht mehr auslesbar ist
- fix: sterbende Background-Loops melden sich statt still auszufallen
- fix: ADIF-Export schreibt das tatsaechlich gesendete Rufzeichen
- fix: ALC- und Akku-Guard scharfschalten (waren seit jeher tot)
- fix: RR73, Folge-CQ und TX-Power-Slider laufen nicht mehr an den Limits vorbei
- fix: Upload-Drains verlieren keine QSOs mehr (inaktiver Operator, Head-of-Line)
- fix: Audit-Befunde - Secret-Leak, stiller QSO-Verlust, fehlender Lizenz-Guard
- test: Chaos-Tests unterscheiden GPS-Verlust von echtem Zeitverlust
- fix: Installer auf Raspberry Pi OS Trixie lauffaehig machen
- docs: verbleibende Multi-Pi-Referenzen auf einen Pi zurueckgebaut
- fix: CPU-Fallback greift jetzt auch im Decoder-Mode "extreme"
- feat: QRZ- und ClubLog-Zugangsdaten pro Operator verwalten
- docs: Projekt auf einen Pi reduziert (ft8-2 abgezogen)

## v0.66.16 — 2026-06-15
- fix: download ADIF exports with auth header

## v0.66.15 — 2026-06-15
- fix: choose operator for manual ClubLog export

## v0.66.14 — 2026-06-15
- feat: add manual ClubLog ADIF export batches

## v0.66.13 — 2026-06-15
- fix: escape weak ft4 probes after dwell

## v0.66.12 — 2026-06-15
- fix: prime ft4 probe timer after restart

## v0.66.11 — 2026-06-15
- fix: tighten autopilot probes and health polling

## v0.66.10 — 2026-06-14
- fix: slow PSK Reporter polling per public IP

## v0.66.9 — 2026-06-14
- fix: relax PSK Reporter query timeout

## v0.66.8 — 2026-06-14
- fix: jitter PSK Reporter startup fetch

## v0.66.7 — 2026-06-14
- fix: reduce PSK Reporter load

## v0.66.6 — 2026-06-14
- fix: reconcile boot dial after rig becomes ready

## v0.66.5 — 2026-06-14
- fix: suppress boot frequency tamper false positives

## v0.66.4 — 2026-06-14
- feat: show decode stats by mode

## v0.66.3 — 2026-06-14
- fix: make autopilot decode stats mode-aware

## v0.66.2 — 2026-06-14
- tune: make FT4 autopilot probes stricter

## v0.66.1 — 2026-06-13
- fix: prevent config control overlap

## v0.66.0 — 2026-06-13
- feat: add band mode autopilot

## v0.65.9 — 2026-06-12
- deploy: render install paths from environment
- docs: update hunt picker documentation

## v0.65.8 — 2026-06-12
- Improve hunt picker heuristics

## v0.65.7 — 2026-06-11
- fix: kein FT4-Log-Spam mehr — "short by samples" nur bei echtem Signalverlust

## v0.65.6 — 2026-06-11
- docs: FT8↔FT4 wechselt live (Restart-Limitation entfernt)
- fix: FT8↔FT4-Mode-Wechsel ohne Service-Neustart (Live-Slot-Retune)

## v0.65.5 — 2026-06-07
- fix: kein "Auto-Modus inaktiv"-Fehlalarm beim Self-Update-Restart

## v0.65.4 — 2026-06-07
- fix: ClubLog-Pending in Tageszusammenfassung nur für Operatoren mit Key

## v0.65.3 — 2026-06-04
- tune: psk_heard_us-Uprank zurückgenommen (größeres Sample widerlegt ihn)
- docs: GitHub-Außendarstellung auf Stand bringen (i18n, Telemetrie-Tuning, tz-Fix)

## v0.65.2 — 2026-06-03
- tune: tail_end_target unter snr (Telemetrie — als Entscheider nur ~3% Completion)

## v0.65.1 — 2026-06-03
- tune: hunt_priority — psk_heard_us hoch, tail_end_target runter (datengetrieben)

## v0.65.0 — 2026-06-03
- fix+audit: restliche tz-naive/aware-Bugs + Observability gegen stille Upload-Tode

## v0.64.4 — 2026-06-03
- fix: QRZ-/ClubLog-Uploads tot — tz-naive/aware-Crash im Drain-Loop

## v0.64.3 — 2026-06-02
- fix: PSK-Reciprocity-Loop liest Client pro Zyklus (Config-Save ohne Restart)

## v0.64.2 — 2026-06-02
- fix: DX-Cluster-Reader-Leak bei Config-Save (gleiche Bugklasse wie Blitzortung)

## v0.64.1 — 2026-06-02
- fix: Gewitter-Radius (und andere Blitzortung-Settings) per Hot-Reload wirksam

## v0.64.0 — 2026-06-01
- feat: Pick-Telemetrie komplett — winning_tier, PSK-SNR, Distanz & mehr

## v0.63.0 — 2026-06-01
- feat: Pick-Telemetrie erweitern — alles JETZT sammeln statt in einer Woche

## v0.62.0 — 2026-06-01
- feat: Pick-Latenz-Telemetrie — went_silent-Ursache instrumentieren

## v0.61.0 — 2026-06-01
- feat: 3. Frontend-i18n-Gate — hartcodiertes Deutsch ohne t() erkennen

## v0.60.0 — 2026-06-01
- fix: i18n-Audit-Nachzügler — restliche hartcodierte DE-Strings übersetzt
- ci: i18n-Audits als permanente Gates (Backend + Frontend)

## v0.59.1 — 2026-06-01
- fix: i18n-Audit — 5 hartkodierte deutsche UI-Strings nachgezogen

## v0.59.0 — 2026-06-01
- feat: Backend-i18n Welle B — alle ntfy-Push-Texte zweisprachig

## v0.58.0 — 2026-06-01
- feat: Backend-i18n Welle A — TX-Lock-Gründe + State-Hints zweisprachig
- docs: architecture.md englisch-primär + deutscher Mirror (architecture.de.md)

## v0.57.0 — 2026-06-01
- feat: i18n Welle 10 — restliche Panel-Strings (Residual-Cleanup)

## v0.56.0 — 2026-06-01
- feat: i18n Welle 9 — ConfigPanel, OperatorSwitcher, SystemUpdateCard, SolarWidget

## v0.55.2 — 2026-06-01
- feat: i18n Welle 8 — StateIndicator, SystemUpdateCard, SolarWidget

## v0.55.1 — 2026-06-01
- fix: DecodeList t() ohne i18n-Import (Laufzeit-Crash) + Gate dagegen

## v0.55.0 — 2026-06-01
- feat: i18n Welle 7 — WifiManager, OperatorAdminPanel, Map

## v0.54.0 — 2026-06-01
- feat: i18n Welle 6 — DecodeList, Charts, AccessPanel, FirstBootWizard

## v0.53.0 — 2026-06-01
- feat: i18n Welle 5 — ADIFTable-Filter + Kontinent-Namen (cont.*)

## v0.52.0 — 2026-06-01
- feat: i18n Welle 4 — 9 Komponenten (Panels, Charts, Stats, RigPanel)

## v0.51.0 — 2026-06-01
- feat: i18n Welle 3 — LoginGate, QsoConversation, OperatingLocationCard, DemoModeToggle

## v0.50.0 — 2026-06-01
- feat: i18n Welle 2 (StatusBar + ControlPanel) + zweisprachige README (DE/EN)

## v0.49.0 — 2026-06-01
- feat: i18n-Fundament (DE/EN) + Welle 1 (Header/Tabs/Footer) + Sprach-Umschalter
- docs: Screenshot-Galerie auf Englisch (README ist sonst eh EN + DE-Kurzfassung)
- docs: Screenshot-Galerie erweitert (DX-Jagd, Empfaenger, Konfiguration)

## v0.48.3 — 2026-06-01
- fix: 'Empfaenger' (PSK who-heard-me) zeigt im Demo die geseedeten DB-Zeilen
- feat: seed_demo_data fuellt auch Watchlist/Blacklist/Reputation/DXpedition/Empfaenger
- docs: Screenshot-Galerie (Demo-Modus) in README + architecture.md

## v0.48.2 — 2026-06-01
- fix: ntfy-Titel zeigt echten Hostnamen + Demo-Box schickt keine Mode-Alerts
- fix: seed_demo_data garantiert ~6 QSOs von heute (Dashboard 'QSOs heute')

## v0.48.1 — 2026-06-01
- feat: Demo-Modus ueberzeugend — Sim-Rig + Health-Demo-Awareness + frischere Seeds

## v0.48.0 — 2026-06-01
- feat: Demo-Modus per Konfig-Button umschaltbar

## v0.47.2 — 2026-06-01
- fix: seed_demo_data.py initialisiert DB-Engine (init_engine) vor session_scope

## v0.47.1 — 2026-06-01
- feat: demo_mode deaktiviert Uploads + Seed-Skript fuer Demo-QSOs

## v0.47.0 — 2026-06-01
- feat: Demo-Modus (Band-Simulator) fuer Onboarding & Doku-Screenshots

## v0.46.0 — 2026-05-31
- chore: Audit-Welle 2 — Exception-Sichtbarkeit, ruff-Gate, Mock-spec, Suite gruen

## v0.45.0 — 2026-05-31
- feat: Log-Filter fuer DXCC-Land, Kontinent & Marinefunker

## v0.44.1 — 2026-05-31
- fix: leere Panels (Live-Konversation/Solar/Map) — rohes fetch umging Token-Auth

## v0.44.0 — 2026-05-31
- feat: Headless-Autonomie statt DXCC-Spot-Notifications

## v0.43.0 — 2026-05-31
- fix: DX-Cluster-DXCC-Spots — Empty-Log-Guard gegen Fehlalarme

## v0.42.0 — 2026-05-31
- fix: 3 weitere 'existiert-gar-nicht'-Bugs + mypy-Typ-Gate gegen die Klasse

## v0.41.0 — 2026-05-31
- fix: ntfy-Pushes komplett kaputt (.push existiert nicht, heisst .notify)
- architecture.md auf Ist-Stand gebracht (war Planungsdokument)
- README: fehlende Features ergänzt (Auth, CEPT/GPS, Daten-Sicherheit, Changelog)
- Changelog: CHANGELOG.md (rückwirkend) + Auto-Generierung im Release

## v0.40.0 — 2026-05-30
- DATA-H1/H2: QRZ/ClubLog Upload-Klassifizierung — kein stiller Upload-Verlust

## v0.39.0 — 2026-05-30
- Auth-UX: merkbares Login-Passwort statt Zufalls-Token

## v0.38.0 — 2026-05-30
- Welle 2: Telemetrie-Retention + DB-Backup + nmcli-Guard + Write-Lock

## v0.37.0 — 2026-05-30
- SEC-C1: API-Token-Authentifizierung (Welle 3)

## v0.36.0 — 2026-05-30
- DATA-C1: QSO-Log bruchsicher — kein stiller Verlust mehr

## v0.35.0 — 2026-05-30
- Security/Daten-Haertung Welle 1 (Audit 2026-05-30)

## v0.34.0 — 2026-05-30
- Haertung: alle Config-Schreibpfade atomar + Guard auf alle Secrets

## v0.33.0 — 2026-05-30
- FIX (Datenverlust): config-save plaettet Operatoren/Credentials nicht mehr

## v0.32.0 — 2026-05-30
- QSO-Cooldown band-bewusst: blockt nicht mehr neue Band-Slots

## v0.31.0 — 2026-05-30
- Pick-Telemetrie: was_worked, was_new_dxcc, n_decodes, bail_reason

## v0.30.0 — 2026-05-30
- Pick-Attempt-Telemetrie für psk_heard_us-A/B (Vorwärts-Experiment)

## v0.29.3 — 2026-05-30
- DT-Drift-ntfy entfernt — Audio-Latenz ist nicht handlungsrelevant

## v0.29.2 — 2026-05-29
- UI: TX-Callsign prominent + API-Key-Verwaltung auf Konfig-Seite

## v0.29.1 — 2026-05-29
- Pre-Flight: ClubLog clublog_user=false ist kein "nicht angelegt"-Alarm

## v0.29.0 — 2026-05-29
- Operator-Modell: 2 Personen, Prä-/Suffixe als Sende-Calls darunter

## v0.28.3 — 2026-05-29
- Pre-Flight-Warnung auch beim DX-Location-Wechsel

## v0.28.2 — 2026-05-29
- ntfy-Topic pro Person statt pro On-Air-Call

## v0.28.1 — 2026-05-29
- Pre-Flight: QRZ-Logbuch-Callsign-Mismatch erkennen

## v0.28.0 — 2026-05-29
- Operator-Identitaet: Picker-Daten teilen + Pre-Flight-Setup-Check

## v0.27.0 — 2026-05-29
- Reputation: global statt pro-Operator + Basis-Call-Normalisierung

## v0.26.0 — 2026-05-29
- GPS-Country-Detection: Point-in-Polygon statt grober Rechtecke

## v0.25.0 — 2026-05-29
- CEPT-Laenderliste haarfein gegen DARC-Primaerquelle verifiziert

## v0.24.1 — 2026-05-29
- v0.24.1: USA fuer Klasse E freigeschaltet (CEPT-Novice korrekt)

## v0.24.0 — 2026-05-29
- v0.24.0: komplette CEPT-Laenderliste A+E + Klasse-E-CEPT-Fix

## v0.23.3 — 2026-05-29
- v0.23.3: Blitzortung-WS Reconnect mit Exp-Backoff

## v0.23.2 — 2026-05-29
- v0.23.2: PSK-Reporter Rate-Limit-Schonung (Ban-Praevention)

## v0.23.1 — 2026-05-29
- v0.23.1: Funkstille-Watchdog mit Audio-Liveness-Diskriminator

## v0.23.0 — 2026-05-29
- v0.23.0: konsequent UTC ueberall + PSK-Robustheit

## v0.22.0 — 2026-05-28
- v0.22.0: DX-Operating-Location mit GPS-Detection + CEPT-Compliance

## v0.21.5 — 2026-05-28
- v0.21.5: TZ-aware ISO-Timestamps für API-Responses

## v0.21.4 — 2026-05-28
- clublog: putlogs.php-Bulk-Upload statt realtime-Spam (v0.21.4)

## v0.21.3 — 2026-05-28
- clublog: Response-Matcher um Live-Varianten erweitert (v0.21.3)
- public-prep: LICENSE (MIT) + CREDITS.md + README internationalisiert
- security: app-password aus clublog.py docstring entfernt

## v0.21.2 — 2026-05-28
- v0.21.2: ADIF-Export mit ?operator= Filter + dynamischer Filename

## v0.21.1 — 2026-05-28
- v0.21.1: ClubLog api_key als drittes Credential-Feld

## v0.21.0 — 2026-05-28
- v0.21.0: ClubLog Real-Time-Upload-Integration

## v0.20.4 — 2026-05-27
- v0.20.4: Hard-Filter im Picker fuer die drei Filter-Tiers

## v0.20.3 — 2026-05-27
- v0.20.3: Pile-Up-Badge inline + ActiveHoursChart-Kachel

## v0.20.2 — 2026-05-27
- v0.20.2: freq-rep trackt Hunt-Picks + 3 neue Read-API-Endpunkte

## v0.20.1 — 2026-05-27
- v0.20.1: Hint-Texte-Sweep durchs ganze Frontend

## v0.20.0 — 2026-05-27
- v0.20.0: UI-Hints raus + Directed-CQ aufs Funk-Dashboard

## v0.19.2 — 2026-05-27
- v0.19.2: NG3K-Push-Throttle + Rarity-Gate (Anti-Spam)

## v0.19.1 — 2026-05-27
- v0.19.1: NG3K Auto-Import fuer DXpedition-Schedule

## v0.19.0 — 2026-05-27
- v0.19.0: Pile-Up-Avoidance + DXpedition-Schedule-Manager

## v0.18.0 — 2026-05-27
- v0.18.0: TX-Audio-Freq Smart-Hop + Frequency-Reputation

## v0.17.0 — 2026-05-27
- v0.17.0: Buddy-Seen + Adaptive-Cooldown + Watchlist-Hint

## v0.16.1 — 2026-05-27
- v0.16.1: AP-Fallback Save-Bug fix + Reputation-Panel im UI

## v0.16.0 — 2026-05-27
- v0.16.0: Hour-of-Day-Predictor + Tail-End-PreStage

## v0.15.0 — 2026-05-27
- v0.15.0: Soft-Blacklist (Bail-Reason-aware) + Slot-Parity-Predictor

## v0.14.0 — 2026-05-27
- v0.14.0: Watchlist + Grayline + Band-Open Tier

## v0.13.4 — 2026-05-27
- blitzortung: ws3 aus der Host-Rotation raus

## v0.13.3 — 2026-05-27
- ui: Antennen-Hint auch raus

## v0.13.2 — 2026-05-27
- ui: Online-Dienste entzerren + Hint-Texte raus

## v0.13.1 — 2026-05-27
- self-update: --no-block fix + sudoers + Blitzortung-Hint raus

## v0.13.0 — 2026-05-27
- blitzortung: 🌩️ Live-WS + ntfy-Storm-Warnung + Layout-Fix Auto-ALC

## v0.12.0 — 2026-05-27
- tail-end-button: 🎯 manueller Tail-End-Pickup in DecodeList

## v0.11.1 — 2026-05-27
- tail-end-hunter: 24h-Cooldown auch im synthetic-injection-Pfad respektieren

## v0.11.0 — 2026-05-26
- tail-end-hunter: 🎯 neuer Picker-Tier für RR73-Tail-End-Pickup

## v0.10.5 — 2026-05-26
- psk-badge: 📡 PSK-Reciprocity-Marker in DecodeList

## v0.10.4 — 2026-05-26
- psk-reciprocity: refresh-loop attribute-fix + diagnostic logging (v0.10.4)

## v0.10.3 — 2026-05-26
- hunt-priority: auto-migration für fehlende Tier-Namen (v0.10.3)

## v0.10.2 — 2026-05-26
- hunt-priority + ui-fixes (v0.10.2)

## v0.10.1 — 2026-05-26
- ui: operating section refactor — toggle-switches + sub-gruppen + konsistente inputs

## v0.10.0 — 2026-05-26
- hunt-priority: 9-Tier kaskadierender Picker + PSK-Reciprocity + 5BWAS + DXCC-Rarity

## v0.9.2 — 2026-05-26
- mf: eigene Operator-Calls aus Badge-Detection ausschliessen

## v0.9.1 — 2026-05-26
- fix: mf_lookup-import-Pfad in web/routes/ (3 dots statt 2)

## v0.9.0 — 2026-05-26
- Marinefunker-Mitgliederlookup ⚓ + Badge in Decodes/Log/ntfy

## v0.8.2 — 2026-05-26
- UI: Reboot-Button neben Shutdown + sudoers-Erweiterung

## v0.8.1 — 2026-05-25
- v0.8.1: Conversation-View strict filter (Bug-Fix)
- docs: decoder_evolution.md + architecture Decision-Journal Updates

## v0.8.0 — 2026-05-25
- v0.8.0: Decoder-Telemetrie + Self-Tuning — A+B+C+D+H+I

## v0.7.1 — 2026-05-25
- v0.7.1: Default decoder_mode = "extreme"

## v0.7.0 — 2026-05-25
- v0.7.0: Pi-5-Power — Subtract-and-Rerun + Hint-Decoder + Auto-Notch

## v0.6.4 — 2026-05-25
- v0.6.4: Compound-Call-TX-Bug — angle-brackets aus Decoded-Calls strippen

## v0.6.3 — 2026-05-25
- v0.6.3: decoder_mode + actual_decoder_mode in /api/status sichtbar

## v0.6.2 — 2026-05-25
- v0.6.2: Permission-Audit Findings — atomic config-write + auto-bak

## v0.6.1 — 2026-05-25
- v0.6.1: multi-default + YAML-magic-bool fix + DT-Push neutralisiert

## v0.6.0 — 2026-05-25
- v0.6.0: Anti-WSJT-X-Audit — alle 6 technischen Builds

## v0.5.4 — 2026-05-25
- v0.5.4: DT-Filter im Hunting-Picker (Audit-Lücke 1 vs WSJT-X)

## v0.5.3 — 2026-05-25
- v0.5.3: 'Naechste Aktion'-Hint vollstaendig — QSO_GRACE + auto_cq-Branch

## v0.5.2 — 2026-05-25
- v0.5.2: 3 Bugfixes — Funkstille-Spam, Tamper-Race, Conversation-IDLE-RX

## v0.5.1 — 2026-05-24
- band_hint dynamic: Live aus rig.freq_hz statt hartkodiertem bands[0] (v0.5.1)

## v0.5.0 — 2026-05-24
- Hashed-Call-Resolver: <...> in Decodes wird aufgeloest (v0.5.0)

## v0.4.6 — 2026-05-24
- QSO-Log + ntfy: Mode (FT8/FT4) sichtbar + filterbar (v0.4.6)

## v0.4.5 — 2026-05-24
- safety-floor: skip wenn Band fuer Klasse nicht erlaubt (v0.4.5)

## v0.4.4 — 2026-05-24
- UI + Self-Update + YAML-Fix-Bundle (v0.4.4)

## v0.4.3 — 2026-05-24
- FT4-Bugfix-Bundle: dial-switch defensiv + tamper + band-detect (v0.4.3)

## v0.4.2 — 2026-05-24
- FT4-Sub-Band-Support: Dial-Freq folgt Mode + Mode korrekt im QSO-Log (v0.4.2)

## v0.4.1 — 2026-05-24
- fix: Svelte 5 @const-in-markup invalid, inline expressions stattdessen
- RigPanel: Mode-Tag + Directed-CQ-Tag jetzt funktional (v0.4.1)

## v0.4.0 — 2026-05-24
- FT4-Mode voll unterstuetzt + UI-Toggle (Audit F6 v0.4.0)

## v0.3.4 — 2026-05-24
- FT8-Audit-Bundle F5+F7+F8+F9: 4 Findings erledigt (v0.3.4)

## v0.3.3 — 2026-05-24
- FT8-Komplettaudit: 4 Fixes + 6 dokumentierte Findings (v0.3.3)

## v0.3.2 — 2026-05-24
- WSJT-X-konformer R-Report: R + SNR-of-them-at-us (Audit Action 5)

## v0.3.1 — 2026-05-24
- fix(qso-log): rst_sent capture im Hunt-Pfad + Call-Spalte breiter
- docs/flags: cty.dat-Deployment-Hinweis (Runtime-Data, gitignored)

## v0.3.0 — 2026-05-24
- flags: DXCC-Country-Flag-Emojis in UI/Log/Decodes/ntfy

## v0.2.3 — 2026-05-24
- tx-power: Safety-Floor bei Reset-Events (Variante B clamp-down-only)

## v0.2.2 — 2026-05-24
- QSO_REPORT: picked_another-Bail (Audit Action 4)

## v0.2.1 — 2026-05-24
- QSO_REPORT: R-Resend auch bei 'Partner fällt zurück zu CQ' + docs

## v0.2.0 — 2026-05-24
- watchdog: sd_notify wired (READY + 10s heartbeat) + Type=notify
- docs/self_update: vollständige Aktualisierung + Watchdog-Rebuild-Plan

## v0.1.4 — 2026-05-24
- ft8-controller: WatchdogSec entfernt (war nie wired)

## v0.1.3 — 2026-05-24
- ft8-controller.service: Description ohne Hochgericht (Restbestand)

## v0.1.2 — 2026-05-24
- self-update: panic-before-restart + unit-file/sudoers sync

## v0.1.1 — 2026-05-24
- self-update.sh: Health-Probe nutzt /api/system/version (200 OK)

## v0.1.0 — 2026-05-24
- release.sh: cd in subshell, sonst persistiert es zwischen run-Calls
- ntfy: 'Auto-Modus inaktiv' + rig-check + Hochgericht→hostname
- Frontend: hostname im Titel; cffi-Build-Race fix in install + self-update
- Add tag-based self-update for both Pis + UI trigger
- Initial import: hochgericht-server-setup/ft8 → ft8-raspi standalone

