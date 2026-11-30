"""Backend-side i18n for operator-facing strings the backend *generates*.

Scope: messages produced by the backend itself — TX-lock reasons (guards),
conversation/state hints, ntfy push bodies. These are deliberately separate
from the ~450 frontend UI keys (those live in
``frontend/src/lib/locales/*.js`` and cover frontend-rendered text). There is
no overlap: backend keys = backend-generated text, frontend keys =
frontend-rendered text.

Two language sources, matching where the string is produced:

* **Browser-facing** strings (status/SSE/control responses): the lock reason
  is generated in the slot loop (no request context), so we store a stable
  *code* + *params* on the state machine and translate at serialize time
  using the language the browser passes via ``?lang=`` (see :func:`ui_lang`).
* **ntfy pushes** (no browser request — they go to the phone): translated at
  generation time using the configured default language (:func:`default_lang`,
  fed from ``config.ui.language`` at startup).

The catalog is a flat ``key -> str`` dict per language; ``{name}`` style
placeholders are filled via :func:`translate`.
"""

from __future__ import annotations

_DE: dict[str, str] = {
    # --- TX-lock reasons (from statemachine/guards.py) ---
    "guard.time_no_sync": (
        "Systemuhr nicht synchron (chrony ohne Quelle) — kein GPS-Fix, kein NTP"
    ),
    "guard.time_no_sync_gps_idle": (
        "Systemuhr nicht synchron (chrony ohne Quelle) — GPS hat Fix, stellt "
        "die Uhr aber nicht (chrony laeuft NTP-only)"
    ),
    "guard.time_unknown": (
        "Zeit-Offset unbekannt (chronyc antwortet nicht) — kein TX ohne Messwert"
    ),
    "guard.time_offset": "Zeit-Offset {offset} s > {max} s erlaubt",
    "guard.swr": "SWR {swr} ueber Limit {max} — Antenne pruefen",
    "guard.alc": "ALC {alc} % > {max} % — Audio-Pegel zu hoch",
    "guard.battery": "Akku {volts} V < {min} V — Netzteil anschliessen",
    "guard.temp": "CPU-Temperatur {temp} °C > {max} °C — Pi kuehlen",
    "guard.audio_drift": "Audio-Drift {drift} Samples — Kalibrierung kaputt",
    "guard.antenna": (
        "Aktive Antenne deckt das aktuelle Band nicht ab — "
        "Antenne wechseln oder Band aendern"
    ),
    "guard.license": (
        "Aktuelles Band ist fuer die Lizenzklasse des Operators nicht "
        "freigegeben — Band wechseln"
    ),
    "guard.rig_link": (
        "Seit {age} s keine Messwerte vom Rig (max {max} s) — rigctld, "
        "USB-Kabel und Transceiver pruefen"
    ),
    "guard.dial": (
        "Rig steht auf {mhz} MHz — kein konfigurierter FT8/FT4-Dial "
        "(Toleranz {tol} Hz). Band waehlen oder Rollback"
    ),
    "guard.mode": (
        "Rig steht auf {ist} statt {soll} — im Sprechfunk-Modus kommt die "
        "Modulation nicht von der USB-Buchse. Am Geraet auf Datenbetrieb stellen "
        "oder Rig-Reset druecken"
    ),
    "guard.split": "Split ist am Rig eingeschaltet — die Aussendung ginge auf dem zweiten VFO hinaus",
    # --- CEPT-Sperrgruende (integrations/cept.py) ---
    "cept.unknown_country": "Land {code} nicht in CEPT-DB — manuell pruefen",
    "cept.suspended": (
        "{name}: CEPT-Mitgliedschaft ausgesetzt (Stand 2026-05-16) — kein "
        "Gastbetrieb moeglich"
    ),
    "cept.class_a_needs_guest": (
        "{name}: kurzfristiger Gastbetrieb braucht eine Gast-Lizenz (kein "
        "CEPT-Drop-in fuer Klasse A)"
    ),
    "cept.class_e_blocked": (
        "Klasse E (CEPT-Novice) ist in {name} nicht fuer Gastbetrieb zugelassen "
        "— dort darf nur Klasse A (T/R 61-01)"
    ),
    "cept.class_not_recognised": (
        "Klasse {cls} ist international nicht anerkannt — kein Auslandsbetrieb"
    ),
    # --- other lock reasons (orchestrator) ---
    "lock.ptt_stuck": "PTT-stuck recovery",
    "lock.tx_locked_prefix": "TX gesperrt: {reason}",
    "lock.tx_busy": "Eigene Aussendung läuft noch.",
    # --- conversation / state hints (web/routes/status.py) ---
    "hint.cq_calling": "sendet weiter CQ {call} bis jemand antwortet",
    "hint.qso_respond": "erwartet Signal-Report von {call}",
    "hint.qso_report": "erwartet RR73 von {call}",
    "hint.qso_grace": (
        "QSO mit {call} abgeschlossen — lauscht noch einen Slot "
        "ob er Wiederholung schickt"
    ),
    "hint.idle_hunt_cq": "Hunt + CQ aktiv: hört auf CQs und ruft selber wenn nichts kommt",
    "hint.idle_hunt": "hört auf hörbare CQs zum Beantworten",
    "hint.idle_cq": "wartet auf naechsten Slot um CQ zu rufen",
    "hint.idle_wait": "wartet — drücke CQ oder Antworten",
    # --- ntfy push bodies / titles / action labels (orchestrator) ---
    "push.preflight_title": "⚠ {call}: Upload-Setup unvollstaendig",
    "qsl.neu.title": "📬 {callsign}: neue eQSL-Karten",
    "qsl.neu.body": "{anzahl} Bestaetigung(en) im Posteingang.",
    "push.shutdown_msg": "Pi wird heruntergefahren — sicher zum Stecker-Ziehen in ~30 s",
    "push.shutdown_title": "🌙 FT8 Pi: shutdown",
    "push.reboot_msg": "Pi wird neu gestartet — kommt in ca. 30 s zurück",
    "push.reboot_title": "🔁 FT8 Pi: reboot",
    "push.badge_dxpedition": "🎯 DXpedition",
    "push.badge_watchlist": "👀 Watchlist",
    "push.watchlist_msg": "{kind} auf {band} ({snr})",
    "push.power_tamper_msg": (
        "TX-Leistung am Rig auf {rig}W verstellt (App-Stand war {expected}W). "
        "Jemand pfuscht am Rig."
    ),
    "push.tamper_settings_title": "🛠 Rig-Settings extern geaendert",
    "push.mode_tamper_msg": (
        "Rig-Modus ist {rig} statt {expected}. Damit funkt FT8 nicht richtig "
        "(USB-MOD-Audio wird nicht zum Modulator geroutet)."
    ),
    "push.tamper_mode_title": "🛠 Rig-Modus extern geaendert",
    "push.cq_idle_msg": (
        "CQ ruft seit {min} min ohne Antwort ({count} CQs gesendet). "
        "Band evtl. tot oder QRG belegt — STOP oder auf Hunting wechseln? "
        "Pi laeuft weiter bis du was machst."
    ),
    "push.cq_idle_title": "📡 CQ-Idle ohne Antwort",
    "push.bw_tamper_msg": "Filterbreite am Rig auf {rig} Hz verstellt (Soll {expected} Hz).",
    "push.rx_tamper_title": "Rig-Einstellung verstellt",
    "push.rx_tamper_msg": "Am Rig verstellt: {was} — das kostet FT8-Betrieb.",
    "push.rx_tamper_aus": "Am Rig verstellt und zurueckgestellt: {was}.",
    "push.rig_weg_title": "Funkgeraet nicht mehr am USB",
    "push.rig_weg_aus": "Vermutlich ausgeschaltet ({gruende}). Die Station wartet und macht von selbst weiter, sobald es wieder an ist.",
    "push.rig_weg_verdacht": "Das sieht NICHT nach Ausschalten aus: {gruende}. Netzteil und Geraet pruefen.",
    "push.rig_weg_g_tx": "verschwand waehrend oder direkt nach einer Aussendung",
    "push.rig_weg_g_kein_tx": "keine Aussendung in dem Moment",
    "push.rig_weg_g_spannung_ok": "letzte Spannung {v} V",
    "push.rig_weg_g_spannung_schlecht": "letzte Spannung {v} V ausserhalb der Grenzen",
    "push.rig_weg_g_bedient": "kurz davor wurde am Geraet bedient",
    "push.rig_da_title": "Funkgeraet wieder da",
    "push.rig_da_msg": "Nach {dauer} wieder am USB - die Station laeuft weiter.",
    "push.vd_title": "Versorgungsspannung am Rig",
    "push.rotor_title": "Rotor-Nachfuehrung ruht",
    "push.rotor_hand": "Die Antenne steht auf {ist} Grad statt auf {soll} — von Hand gedreht? Die Nachfuehrung ruht {min} Minuten.",
    "push.rotor_haengt": "Der Rotor ist nach {s} s nicht auf {soll} Grad angekommen (steht auf {ist}) — angehalten, die Nachfuehrung ruht {min} Minuten. Steuergeraet und Rotor pruefen.",
    "push.vd_hoch": "Das Rig meldet {v} V (Grenze {grenze} V) — Netzteil pruefen, bevor etwas Schaden nimmt.",
    "push.vd_tief": "Das Rig meldet nur {v} V (Grenze {grenze} V) — Netzteil, Kabel und Stecker pruefen.",
    "push.tamper_filter_title": "🛠 Rig-Filter extern geaendert",
    "push.silence_msg": (
        "Keine Decodes seit {stale} min UND kein RX-Audio seit {audio} min — "
        "Antenne / Audio-Kabel / Rig prüfen!"
    ),
    "push.silence_title": "📡 FT8 Pi: Funkstille (Audio tot)",
    "push.decoder_late_msg": (
        "Decoder-Late: {count} Slots >80% Laufzeit (max {dur}s). "
        "CPU vermutlich am Limit — Deep-Mode aus, andere Loads reduzieren?"
    ),
    "push.decoder_late_title": "🐢 FT8 Pi: Decoder-Last hoch",
    "push.tx_late_msg": (
        "TX startete {latency} s nach der Slot-Grenze, {count}x in Folge über "
        "dem Limit von {max} s — Partner-Decoder suchen nur ±2,5 s. {action}"
    ),
    "push.tx_late_action_two_stage": (
        "Decoder '{mode}' läuft jetzt zweistufig: Stufe 1 = standard, '{mode}' in Stufe 2."
    ),
    "push.tx_late_action_standard": "Decoder von '{mode}' auf 'standard' zurückgeschaltet.",
    "push.tx_late_action_none": "Decoder läuft schon auf '{mode}', nichts umzuschalten.",
    "push.tx_late_title": "🐢 FT8 Pi: TX startet zu spaet",
    "push.freq_tamper_msg": (
        "Rig ist auf {mhz} MHz ({delta} Hz von {band}/{khz} kHz). Wer hat gedreht?"
    ),
    "push.freq_tamper_title": "📻 Frequenz wurde verstellt",
    "push.mode_alert_title": "⚠️ FT8 {host}: Auto-Modus inaktiv",
    "push.mode_idle_bootmode": "Pi steht still — boot_mode={bm} aber kein Modus aktiv",
    "push.mode_idle_long": "Pi ist seit {min} min ohne Auto-Modus. Hunting starten?",
    "push.daily_title": "🌅 FT8 Pi: 24h-Übersicht",
    "push.daily_qsos": "📡 QSOs letzte 24h: {n} ({uniq} unique Calls)",
    "push.daily_dxccs": "🌍 DXCCs gesamt: {n}",
    "push.daily_bestdx": "⭐ Best DX: {call} ({grid})",
    "push.power_over_cap_title": "⚠️ Sendeleistung am Gerät zu hoch",
    "push.power_over_cap_msg": "{model} steht auf {rig} W, erlaubt sind {legal} W. Bitte am Gerät reduzieren — die Appliance kann die Leistung bei diesem Rig nicht setzen.",
    "push.monatspruefung_title": "📊 FT8 Pi: Monatsprüfung der Auswahllogik",
    "push.monatspruefung_kontrolle": "Kontrollarm gegen Regel (QSOs je Stunde, 30 Tage):",
    "push.monatspruefung_regeln": "Regeln ohne gültigen Beleg",
    "push.monatspruefung_zeit": "Ausbeute je Betriebsstunde:",
    "push.daily_pending": "⏳ QRZ-Pending: {n} (warten auf Connectivity)",
    "push.daily_pending_clublog": "⏳ ClubLog-Pending: {n}",
    "push.upload_stuck_title": "🚨 {service}-Upload haengt",
    "push.upload_stuck_msg": (
        "Der {service}-Upload-Loop crasht seit {n} Zyklen — QSOs bleiben "
        "ungeuploadet. Letzter Fehler: {err}"
    ),
    "push.daily_all_uploaded": "✅ Alle QSOs bei QRZ",
    "push.storm_closer": "Gewitter rueckt naeher — {km} km Entfernung",
    "push.storm_msg": "Gewitter in {km} km Entfernung (Radius {radius} km)",
    "push.storm_title": "Gewitterwarnung",
    "push.country_dx_title": "📍 DX-Operating?",
    "push.country_dx_msg": (
        "GPS sagt du bist seit 30+ min in {name} ({code}). "
        "Auf {code}/{call} umstellen?"
    ),
    "push.country_home_title": "🏠 Wieder daheim?",
    "push.country_home_msg": (
        "GPS sagt du bist zuhause aber sendest noch als {current}/{call}. "
        "Auf Heimat-Call zurueck?"
    ),
    "push.country_mismatch_title": "⚠️ Operating-Country Mismatch",
    "push.country_mismatch_msg": (
        "Du sendest {current}/{call} ({curname}) aber GPS sagt du bist in "
        "{detname} ({detected})."
    ),
    "push.swr_runaway_msg": (
        "SWR auf {swr} gestiegen (Limit {hard}) — TX wurde sofort abgebrochen. "
        "Antenne pruefen!"
    ),
    "push.swr_runaway_title": "🚨 SWR-Notabschaltung",
    "push.swr_warn_msg": (
        "SWR steigt auf {swr} (Warn-Schwelle {warn}, Lock bei {hard}). "
        "Antenne checken — Stehwelle könnte sich verschlechtert haben. "
        "Bei Erreichen von {hard} sperrt der Pi TX automatisch."
    ),
    "push.swr_warn_title": "⚠ SWR-Vorwarnung",
    "push.alc_warn_msg": (
        "ALC bei {alc}% (Warn-Schwelle {warn}%). Audio-Pegel zu hoch — der "
        "Closed-Loop sollte das selbst runter trimmen. Falls's nicht zurückgeht, "
        "manuell im Konfig audio_gain reduzieren oder TX-Leistung am Rig anpassen."
    ),
    "push.alc_warn_title": "⚠ ALC-Vorwarnung",
    "push.clipping_msg": (
        "RX-Pegel bei {dbfs} dBFS seit {secs}s — nahe am Clipping. Im IC-7300 "
        "MENU → SET → Connectors → AF/SQL Control → USB AF Output Level "
        "reduzieren (Default ~13, probier 8-10)."
    ),
    "push.clipping_title": "🔊 FT8 {host} — RX-Pegel zu hoch",
    "push.new_dxcc_prefix": "🆕 New DXCC! ",
    "push.qso_complete_prefix": "📡 QSO complete: ",
    "push.mf_suffix": " ⚓ Marinefunker MF #{nr}",
    "push.upload_giveup_msg": (
        "{service}-Upload fuer QSO {call} nach {attempts} Versuchen weiterhin ohne Bestätigung. "
        "QSO bleibt lokal im Log + ADIF — bei Bedarf manuell hochladen."
    ),
    "push.upload_giveup_title": "⚠️ Upload ohne Bestätigung",
    "push.config_persist_title": "⚠️ Konfiguration nicht gespeichert",
    "push.config_persist_msg": (
        "Die Konfiguration liess sich nicht auf die Platte schreiben ({grund}). "
        "Die letzte Aenderung gilt nur bis zum naechsten Neustart."
    ),
    "push.upload_konto_title": "⚠️ {service} lehnt die Zugangsdaten ab",
    "push.upload_konto_msg": (
        "{service} nimmt die Zugangsdaten von {konto} nicht an. Die offenen QSOs "
        "bleiben liegen, nichts ist verloren. Zugangsdaten in der "
        "Operator-Verwaltung pruefen; naechster Versuch in {hours} h."
    ),
    "push.upload_stau_title": "⚠️ Uploads bleiben liegen",
    "push.upload_stau_msg": (
        "{n} QSO(s) sind seit ueber {stunden} Stunden nicht bei {service} "
        "angekommen, aeltestes: {call}. Die Uploads laufen weiter, kommen "
        "aber nicht durch — Logbuch pruefen."
    ),
    "push.ohne_einrichtung_title": "⚠️ {dienst}: {call} nicht eingerichtet",
    "push.ohne_einrichtung_msg": (
        "{n} QSO(s) als {call} bleiben fuer {dienst} liegen: Dort ist {call} "
        "noch nicht eingerichtet, und ins Heimat-Log gehoeren sie nicht. "
        "{abhilfe} Danach laufen sie von selbst nach."
    ),
    "push.ohne_einrichtung_qrz": (
        "In QRZ ein eigenes Logbuch fuer {call} anlegen und dessen API-Schluessel "
        "in der Operator-Verwaltung eintragen."
    ),
    "push.ohne_einrichtung_clublog": (
        "In Club Log unter Settings → Callsigns {call} anlegen und in der "
        "Operator-Verwaltung eintragen."
    ),
    "push.ohne_einrichtung_eqsl": (
        "Bei eQSL ein angehaengtes Konto fuer {call} anlegen und die Zugangsdaten "
        "in der Operator-Verwaltung eintragen."
    ),
    "push.ohne_einrichtung_lotw": (
        "Ein LoTW-Zertifikat fuer {call} beantragen (fuer /MM und /AM mit DXCC "
        "-NONE-), mit 'tqsl -s' eine Station Location anlegen und sie in der "
        "Operator-Verwaltung eintragen."
    ),
    "push.eqsl_abgelehnt_title": "⚠️ eQSL hat QSOs abgelehnt",
    "push.eqsl_abgelehnt_msg": (
        "eQSL hat {n} von {gesamt} QSOs als {call} nicht angenommen, und es "
        "waren keine Duplikate: {meldungen}"
    ),
    "push.upload_giveup_many_msg": (
        "{service}-Upload fuer {n} QSOs nach {attempts} Versuchen weiterhin ohne Bestätigung: "
        "{calls}. QSOs bleiben lokal im Log + ADIF — bei Bedarf manuell hochladen."
    ),
    "push.bg_task_died_msg": (
        "Der Hintergrund-Task {name} ist abgestuerzt: {err}. Diese Funktion "
        "faellt bis zum Neustart des Dienstes aus, der Rest laeuft weiter."
    ),
    "push.bg_task_died_title": "⚠️ Subsystem gestorben: {name}",
    "push.spill_msg": (
        "QSO {call} konnte nicht in die DB geschrieben werden — auf Spill-Datei "
        "gesichert, wird automatisch nachgetragen. Bitte Speicherplatz/DB pruefen."
    ),
    "push.spill_title": "⚠️ QSO-Log-Fehler",
    "push.dxped_reminder_title": "📡 DXpedition morgen QRV: {call}",
    "push.tx_lock_title": "⚠️ FT8 {host} — TX-Lock",
}

_EN: dict[str, str] = {
    "guard.time_no_sync": (
        "System clock not synced (chrony has no source) — no GPS fix, no NTP"
    ),
    "guard.time_no_sync_gps_idle": (
        "System clock not synced (chrony has no source) — GPS has a fix but "
        "does not discipline the clock (chrony runs NTP-only)"
    ),
    "guard.time_unknown": (
        "Time offset unknown (chronyc not responding) — no TX without a reading"
    ),
    "guard.time_offset": "Time offset {offset} s > {max} s allowed",
    "guard.swr": "SWR {swr} above limit {max} — check antenna",
    "guard.alc": "ALC {alc} % > {max} % — audio level too high",
    "guard.battery": "Battery {volts} V < {min} V — connect power supply",
    "guard.temp": "CPU temperature {temp} °C > {max} °C — cool the Pi",
    "guard.audio_drift": "Audio drift {drift} samples — calibration broken",
    "guard.antenna": (
        "Active antenna doesn't cover the current band — "
        "switch antenna or change band"
    ),
    "guard.license": (
        "Current band is not permitted for the operator's licence class — "
        "change band"
    ),
    "guard.rig_link": (
        "No readings from the rig for {age} s (max {max} s) — check rigctld, "
        "the USB cable and the transceiver"
    ),
    "guard.dial": (
        "Rig is on {mhz} MHz — not a configured FT8/FT4 dial "
        "(tolerance {tol} Hz). Pick a band or roll back"
    ),
    "guard.mode": (
        "Rig is in {ist} instead of {soll} — in a voice mode the modulation does "
        "not come from the USB port. Switch the rig to data mode or press rig reset"
    ),
    "guard.split": "Split is on at the rig — the transmission would go out on the second VFO",
    "cept.unknown_country": "Country {code} not in the CEPT database — check manually",
    "cept.suspended": (
        "{name}: CEPT membership suspended (as of 2026-05-16) — no guest "
        "operation possible"
    ),
    "cept.class_a_needs_guest": (
        "{name}: short-term guest operation needs a guest licence (no CEPT "
        "drop-in for class A)"
    ),
    "cept.class_e_blocked": (
        "Class E (CEPT Novice) is not admitted for guest operation in {name} "
        "— only class A (T/R 61-01) may operate there"
    ),
    "cept.class_not_recognised": (
        "Class {cls} is not recognised internationally — no operation abroad"
    ),
    "lock.ptt_stuck": "PTT-stuck recovery",
    "lock.tx_locked_prefix": "TX locked: {reason}",
    "lock.tx_busy": "A transmission is still in progress.",
    "hint.cq_calling": "keeps calling CQ {call} until someone answers",
    "hint.qso_respond": "awaiting signal report from {call}",
    "hint.qso_report": "awaiting RR73 from {call}",
    "hint.qso_grace": (
        "QSO with {call} complete — listening one more slot "
        "in case of a repeat"
    ),
    "hint.idle_hunt_cq": "Hunt + CQ active: listens for CQs and calls itself if nothing comes",
    "hint.idle_hunt": "listens for audible CQs to answer",
    "hint.idle_cq": "waiting for the next slot to call CQ",
    "hint.idle_wait": "waiting — press CQ or Answer",
    # --- ntfy push bodies / titles / action labels (orchestrator) ---
    "push.preflight_title": "⚠ {call}: upload setup incomplete",
    "qsl.neu.title": "📬 {callsign}: new eQSL cards",
    "qsl.neu.body": "{anzahl} confirmation(s) in the inbox.",
    "push.shutdown_msg": "Pi is shutting down — safe to unplug in ~30 s",
    "push.shutdown_title": "🌙 FT8 Pi: shutdown",
    "push.reboot_msg": "Pi is rebooting — back in ~30 s",
    "push.reboot_title": "🔁 FT8 Pi: reboot",
    "push.badge_dxpedition": "🎯 DXpedition",
    "push.badge_watchlist": "👀 Watchlist",
    "push.watchlist_msg": "{kind} on {band} ({snr})",
    "push.power_tamper_msg": (
        "TX power changed at the rig to {rig}W (app had {expected}W). "
        "Someone is fiddling with the rig."
    ),
    "push.tamper_settings_title": "🛠 Rig settings changed externally",
    "push.mode_tamper_msg": (
        "Rig mode is {rig} instead of {expected}. FT8 won't work like this "
        "(USB-MOD audio isn't routed to the modulator)."
    ),
    "push.tamper_mode_title": "🛠 Rig mode changed externally",
    "push.cq_idle_msg": (
        "CQ has been calling for {min} min with no answer ({count} CQs sent). "
        "Band may be dead or the QRG busy — STOP or switch to hunting? "
        "The Pi keeps running until you act."
    ),
    "push.cq_idle_title": "📡 CQ idle, no answer",
    "push.bw_tamper_msg": "Filter width changed at the rig to {rig} Hz (should be {expected} Hz).",
    "push.rx_tamper_title": "Rig setting changed",
    "push.rx_tamper_msg": "Changed at the rig: {was} — this costs FT8 operation.",
    "push.rx_tamper_aus": "Changed at the rig and reset: {was}.",
    "push.rig_weg_title": "Rig no longer on USB",
    "push.rig_weg_aus": "Probably switched off ({gruende}). The station waits and resumes by itself once it is back on.",
    "push.rig_weg_verdacht": "This does NOT look like a switch-off: {gruende}. Check power supply and rig.",
    "push.rig_weg_g_tx": "vanished during or right after a transmission",
    "push.rig_weg_g_kein_tx": "no transmission at that moment",
    "push.rig_weg_g_spannung_ok": "last voltage {v} V",
    "push.rig_weg_g_spannung_schlecht": "last voltage {v} V outside limits",
    "push.rig_weg_g_bedient": "someone operated the rig shortly before",
    "push.rig_da_title": "Rig is back",
    "push.rig_da_msg": "Back on USB after {dauer} - the station carries on.",
    "push.vd_title": "Rig supply voltage",
    "push.rotor_title": "Rotator tracking paused",
    "push.rotor_hand": "The antenna points to {ist} degrees instead of {soll} — turned by hand? Tracking pauses for {min} minutes.",
    "push.rotor_haengt": "The rotator did not reach {soll} degrees within {s} s (now at {ist}) — stopped, tracking pauses for {min} minutes. Check controller and rotator.",
    "push.vd_hoch": "The rig reports {v} V (limit {grenze} V) — check the power supply before anything gets damaged.",
    "push.vd_tief": "The rig reports only {v} V (limit {grenze} V) — check power supply, cable and connectors.",
    "push.tamper_filter_title": "🛠 Rig filter changed externally",
    "push.silence_msg": (
        "No decodes for {stale} min AND no RX audio for {audio} min — "
        "check antenna / audio cable / rig!"
    ),
    "push.silence_title": "📡 FT8 Pi: radio silence (audio dead)",
    "push.decoder_late_msg": (
        "Decoder late: {count} slots >80% runtime (max {dur}s). "
        "CPU likely maxed out — turn off deep mode, reduce other loads?"
    ),
    "push.decoder_late_title": "🐢 FT8 Pi: decoder load high",
    "push.tx_late_msg": (
        "TX started {latency} s after the slot boundary, {count}x in a row over "
        "the {max} s limit — partner decoders only search ±2.5 s. {action}"
    ),
    "push.tx_late_action_two_stage": (
        "Decoder '{mode}' now runs in two stages: stage 1 = standard, '{mode}' in stage 2."
    ),
    "push.tx_late_action_standard": "Decoder switched from '{mode}' back to 'standard'.",
    "push.tx_late_action_none": "Decoder already runs '{mode}', nothing to switch.",
    "push.tx_late_title": "🐢 FT8 Pi: TX starting late",
    "push.freq_tamper_msg": (
        "Rig is on {mhz} MHz ({delta} Hz off {band}/{khz} kHz). Who turned the dial?"
    ),
    "push.freq_tamper_title": "📻 Frequency was changed",
    "push.mode_alert_title": "⚠️ FT8 {host}: auto mode inactive",
    "push.mode_idle_bootmode": "Pi is idle — boot_mode={bm} but no mode active",
    "push.mode_idle_long": "Pi has had no auto mode for {min} min. Start hunting?",
    "push.daily_title": "🌅 FT8 Pi: 24h summary",
    "push.daily_qsos": "📡 QSOs last 24h: {n} ({uniq} unique calls)",
    "push.daily_dxccs": "🌍 DXCCs total: {n}",
    "push.daily_bestdx": "⭐ Best DX: {call} ({grid})",
    "push.power_over_cap_title": "⚠️ TX power at the rig too high",
    "push.power_over_cap_msg": "{model} is set to {rig} W, {legal} W allowed. Please reduce at the rig — the appliance cannot set power on this model.",
    "push.monatspruefung_title": "📊 FT8 Pi: monthly review of the picker logic",
    "push.monatspruefung_kontrolle": "Control arm vs. rules (QSOs per hour, 30 days):",
    "push.monatspruefung_regeln": "Rules without valid evidence",
    "push.monatspruefung_zeit": "Yield per operating hour:",
    "push.daily_pending": "⏳ QRZ pending: {n} (waiting for connectivity)",
    "push.daily_pending_clublog": "⏳ ClubLog pending: {n}",
    "push.upload_stuck_title": "🚨 {service} upload stuck",
    "push.upload_stuck_msg": (
        "The {service} upload loop has been crashing for {n} cycles — QSOs "
        "remain un-uploaded. Last error: {err}"
    ),
    "push.daily_all_uploaded": "✅ All QSOs at QRZ",
    "push.storm_closer": "Thunderstorm getting closer — {km} km away",
    "push.storm_msg": "Thunderstorm {km} km away (radius {radius} km)",
    "push.storm_title": "Thunderstorm warning",
    "push.country_dx_title": "📍 DX operating?",
    "push.country_dx_msg": (
        "GPS says you've been in {name} ({code}) for 30+ min. "
        "Switch to {code}/{call}?"
    ),
    "push.country_home_title": "🏠 Back home?",
    "push.country_home_msg": (
        "GPS says you're home but you're still transmitting as {current}/{call}. "
        "Back to the home call?"
    ),
    "push.country_mismatch_title": "⚠️ Operating-country mismatch",
    "push.country_mismatch_msg": (
        "You're transmitting {current}/{call} ({curname}) but GPS says you're in "
        "{detname} ({detected})."
    ),
    "push.swr_runaway_msg": (
        "SWR rose to {swr} (limit {hard}) — TX was aborted immediately. "
        "Check the antenna!"
    ),
    "push.swr_runaway_title": "🚨 SWR emergency cut-off",
    "push.swr_warn_msg": (
        "SWR is rising to {swr} (warn threshold {warn}, lock at {hard}). "
        "Check the antenna — the standing wave may have worsened. "
        "On reaching {hard} the Pi locks TX automatically."
    ),
    "push.swr_warn_title": "⚠ SWR pre-warning",
    "push.alc_warn_msg": (
        "ALC at {alc}% (warn threshold {warn}%). Audio level too high — the "
        "closed loop should trim it down itself. If it doesn't recover, reduce "
        "audio_gain in the config manually or adjust TX power at the rig."
    ),
    "push.alc_warn_title": "⚠ ALC pre-warning",
    "push.clipping_msg": (
        "RX level at {dbfs} dBFS for {secs}s — near clipping. On the IC-7300 "
        "reduce MENU → SET → Connectors → AF/SQL Control → USB AF Output Level "
        "(default ~13, try 8-10)."
    ),
    "push.clipping_title": "🔊 FT8 {host} — RX level too high",
    "push.new_dxcc_prefix": "🆕 New DXCC! ",
    "push.qso_complete_prefix": "📡 QSO complete: ",
    "push.mf_suffix": " ⚓ Maritime op MF #{nr}",
    "push.upload_giveup_msg": (
        "{service} upload for QSO {call} still unconfirmed after {attempts} attempts. "
        "QSO stays local in the log + ADIF — upload manually if needed."
    ),
    "push.upload_giveup_title": "⚠️ Upload unconfirmed",
    "push.config_persist_title": "⚠️ Configuration not saved",
    "push.config_persist_msg": (
        "The configuration could not be written to disk ({grund}). "
        "The last change only holds until the next restart."
    ),
    "push.upload_konto_title": "⚠️ {service} rejects the credentials",
    "push.upload_konto_msg": (
        "{service} does not accept the credentials of {konto}. Open QSOs stay "
        "queued, nothing is lost. Check the credentials in operator admin; "
        "next attempt in {hours} h."
    ),
    "push.upload_stau_title": "⚠️ Uploads are piling up",
    "push.upload_stau_msg": (
        "{n} QSO(s) have not reached {service} for over {stunden} hours, "
        "oldest: {call}. The uploads keep running but do not get through — "
        "check the logbook."
    ),
    "push.ohne_einrichtung_title": "⚠️ {dienst}: {call} not set up",
    "push.ohne_einrichtung_msg": (
        "{n} QSO(s) as {call} are held back for {dienst}: {call} is not set up "
        "there yet, and they do not belong in the home log. {abhilfe} They will "
        "upload on their own afterwards."
    ),
    "push.ohne_einrichtung_qrz": (
        "Create a separate QRZ logbook for {call} and enter its API key in "
        "operator management."
    ),
    "push.ohne_einrichtung_clublog": (
        "Add {call} in Club Log under Settings → Callsigns and enter it in "
        "operator management."
    ),
    "push.ohne_einrichtung_eqsl": (
        "Create an attached eQSL account for {call} and enter its credentials "
        "in operator management."
    ),
    "push.ohne_einrichtung_lotw": (
        "Request a LoTW certificate for {call} (DXCC -NONE- for /MM and /AM), "
        "create a station location with 'tqsl -s' and enter it in operator "
        "management."
    ),
    "push.eqsl_abgelehnt_title": "⚠️ eQSL rejected QSOs",
    "push.eqsl_abgelehnt_msg": (
        "eQSL did not accept {n} of {gesamt} QSOs as {call}, and they were not "
        "duplicates: {meldungen}"
    ),
    "push.upload_giveup_many_msg": (
        "{service} upload for {n} QSOs still unconfirmed after {attempts} attempts: "
        "{calls}. QSOs stay local in the log + ADIF — upload manually if needed."
    ),
    "push.bg_task_died_msg": (
        "Background task {name} crashed: {err}. This function stays down "
        "until the service is restarted; everything else keeps running."
    ),
    "push.bg_task_died_title": "⚠️ Subsystem died: {name}",
    "push.spill_msg": (
        "QSO {call} couldn't be written to the DB — saved to the spill file, "
        "will be added automatically. Please check disk space / DB."
    ),
    "push.spill_title": "⚠️ QSO log error",
    "push.dxped_reminder_title": "📡 DXpedition QRV tomorrow: {call}",
    "push.tx_lock_title": "⚠️ FT8 {host} — TX lock",
}

_MESSAGES: dict[str, dict[str, str]] = {"de": _DE, "en": _EN}

_default_lang = "de"


def set_default_lang(lang: str) -> None:
    """Wire the appliance default language (from ``config.ui.language``)."""
    global _default_lang
    if lang in _MESSAGES:
        _default_lang = lang


def default_lang() -> str:
    return _default_lang


def translate(key: str, lang: str | None = None, /, **params: object) -> str:
    """Look up *key* in *lang* (falling back to the default, then DE, then key)."""
    table = _MESSAGES.get(lang or _default_lang) or _MESSAGES[_default_lang]
    template = table.get(key)
    if template is None:
        template = _MESSAGES["de"].get(key)
    if template is None:
        return key
    if params:
        try:
            return template.format(**params)
        except (KeyError, IndexError):
            return template
    return template
