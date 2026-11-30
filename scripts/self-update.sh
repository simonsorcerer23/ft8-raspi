#!/usr/bin/env bash
# self-update.sh — pull latest tagged release from GitHub, install, restart.
#
# Aufgerufen von ft8-self-update.service (alle ~10 min via Timer, oder
# manuell durch Backend-API-Trigger via UI-Button).
#
# Verhalten:
#  1. git fetch --tags
#  2. Bestimme aktuellen Tag (oder "untagged" wenn Pi noch auf einem Commit
#     ohne Tag steht) + neuesten verfügbaren semver-Tag.
#  3. Wenn neuester == aktueller → exit 0 still.
#  4. Wenn neuer Tag verfügbar → idle-check via `curl /api/status`.
#     * Wenn TX läuft oder QSO aktiv → skip + ntfy 🟡 + exit 0.
#     * Wenn idle → durchziehen.
#  5. Markiere aktuellen Stand als rollback-target (`ROLLBACK_REF`).
#  6. `git checkout <new_tag>`, `pip install -e .[hardware]` falls deps
#     sich geändert haben, `sudo systemctl restart ft8-controller`.
#  7. Health-Probe: 10s warten, dann curl /api/healthcheck. Wenn nicht
#     "green"/"yellow" → Rollback (checkout zurück + pip + restart) + ntfy
#     🟡 ("rolled back"). Wenn auch Rollback fail → ntfy 🔴.
#  8. Bei Erfolg → ntfy 🟢.
#
# Idempotent. Sicher gegen mehrfache parallele Aufrufe (flock).

set -euo pipefail

# -----------------------------------------------------------------------------
# Konfiguration
INSTALL_ENV="/etc/ft8-appliance/install.env"
APP_DIR="/home/sebastian/ft8-appliance"
INSTALL_ENV_PRESENT=0
if [ -f "${INSTALL_ENV}" ]; then
    # shellcheck disable=SC1090
    . "${INSTALL_ENV}"
    INSTALL_ENV_PRESENT=1
fi
API_BASE="http://127.0.0.1:8000/api"
NTFY_SERVER="https://ntfy.sh"
NTFY_TOPIC="ft8-system-$(hostname)"
LOCK_FILE="/tmp/ft8-self-update.lock"
HEALTH_WAIT_S=12      # nach restart so viele Sekunden warten, dann healthcheck
HEALTH_RETRIES=3
HEALTH_RETRY_DELAY_S=4

# -----------------------------------------------------------------------------
log() { printf '[self-update] %s\n' "$*"; }
die() { log "FATAL: $*"; ntfy "🔴" "Self-Update FATAL: $*" || true; exit 1; }

# Wartemodus ("update-hold") wieder loesen, wenn das Update doch nicht kommt.
#
# Bis 2026-11-14 nahm ihn niemand zurueck: Scheiterte nach dem Ankuendigen
# der Checkout oder der Build (am 06.09. und 08.09. passiert), blieb die
# Station im Wartemodus stehen und rief niemanden mehr an, gemeldet wurde
# nur "checkout failed". Ein Neustart des Controllers loest den Wartemodus
# von selbst, deshalb nur ohne Neustart.
HOLD_GESETZT=0
CONTROLLER_NEU_GESTARTET=0
hold_setzen() {
    curl -fsS -m 5 -X POST -H 'content-type: application/json' -d '{"enabled": true}' \
        "${API_BASE}/control/update-hold" >/dev/null 2>&1 || true
    HOLD_GESETZT=1
}
hold_loesen() {
    if [ "${HOLD_GESETZT}" = "1" ] && [ "${CONTROLLER_NEU_GESTARTET}" = "0" ]; then
        if curl -fsS -m 5 -X POST -H 'content-type: application/json' -d '{"enabled": false}' \
                "${API_BASE}/control/update-hold" >/dev/null 2>&1; then
            log "Wartemodus zurueckgenommen (kein Neustart erfolgt)"
        fi
    fi
}
trap hold_loesen EXIT

# Best-effort panic call BEFORE systemctl restart.
#
# Hintergrund (2026-05-24, ft8 PTT-Cascade): self-update.sh hatte das
# erste Mal mitten in einem TX-Burst restartet (Idle-Check verfehlt den
# Slot-Übergang um Millisekunden). Folge: rigctld behielt PTT physisch
# asserted obwohl der orchestrator weg war. Neuer Prozess sah PTT-on
# für >18s, force-off zog länger als der systemd-Watchdog erlaubt,
# SIGABRT-Cascade, 3 Restarts in Folge.
#
# Fix: /api/control/panic ruft handle_panic — stoppt state machine,
# drain pending actions, set_ptt(False) via rigctld. handle_panic
# persistiert KEIN boot_mode (anders als handle_stop), d.h. nach
# restart resumed Hunt/CQ normal aus dem boot_mode-Feld.
graceful_pre_restart() {
    log "pre-restart: POST /api/control/panic (force PTT off, drain TX)"
    if curl -fsS -m 5 -X POST "${API_BASE}/control/panic" >/dev/null 2>&1; then
        log "  ✓ panic acked"
        # 2 s Puffer damit rigctld den deassert-Befehl wirklich ans
        # CAT-Interface schickt. Empirisch reicht <1s, wir geben 2.
        sleep 2
    else
        # Controller dead/unreachable — restart wird ihn eh ersetzen.
        # Kein Drama, kein ntfy.
        log "  (kein panic-ack — controller scheint tot, restart trotzdem ok)"
    fi
}

# Fire-and-forget ntfy post. Tolerant — wenn ntfy down ist, blockt es uns
# nicht. (curl -m 5 max 5s, --silent + --show-error.)
ntfy() {
    local icon="$1"; shift
    local msg="$*"
    local title="ft8 self-update ($(hostname))"
    curl -fsS -m 5 \
        -H "Title: ${title}" \
        -H "Tags: ${icon}" \
        -d "${msg}" \
        "${NTFY_SERVER}/${NTFY_TOPIC}" \
        >/dev/null 2>&1 \
        || log "warn: ntfy push failed (continuing)"
}

# Sicherstellen dass nur eine Instanz läuft (Timer + UI-Button-Trigger
# könnten in seltenen Edge-Cases überlappen).
exec 9>"${LOCK_FILE}"
if ! flock -n 9; then
    log "another self-update already running (lock ${LOCK_FILE}), exit"
    exit 0
fi

cd "${APP_DIR}"

# -----------------------------------------------------------------------------
# Vorbedingungen
if [ ! -d ".git" ]; then
    die "${APP_DIR} ist kein git-Workdir — bitte einmalige Migration via docs/self_update.md durchführen"
fi

# -----------------------------------------------------------------------------
# Tags holen
log "git fetch --tags"
# Fehlversuche in Folge zaehlen. Ein einzelner ist normal (Pi gerade ohne
# Netz) und bleibt still. Bis 2026-11-14 blieb aber auch ein dauerhafter
# Fehler still: ein auf GitHub neu gesetzter Tag ("would clobber existing
# tag") oder ein abgelaufener Schluessel legten das Self-Update fuer immer
# lahm, mit Exit 0 und ohne Meldung.
FETCH_ZAEHLER="${HOME}/.cache/ft8-self-update-fetch-fehler"
FETCH_AUS="$(git fetch --tags --prune --quiet 2>&1)" && FETCH_RC=0 || FETCH_RC=$?
[ -n "${FETCH_AUS}" ] && printf '%s\n' "${FETCH_AUS}" | tee -a /tmp/ft8-self-update.fetch.log
if [ "${FETCH_RC}" -ne 0 ]; then
    mkdir -p "$(dirname "${FETCH_ZAEHLER}")" 2>/dev/null || true
    N="$(( $(cat "${FETCH_ZAEHLER}" 2>/dev/null || echo 0) + 1 ))"
    echo "${N}" > "${FETCH_ZAEHLER}" 2>/dev/null || true
    log "git fetch failed (${N}x in Folge), skip this round"
    if printf '%s' "${FETCH_AUS}" | grep -q "would clobber existing tag"; then
        # Hilft nur ein Eingriff: der lokale Tag muss weg. Einmal am Tag melden.
        if [ "$(( (N - 1) % 144 ))" -eq 0 ]; then
            ntfy "🔴" "Self-Update steht: ein Tag wurde auf GitHub neu gesetzt (would clobber existing tag). Auf $(hostname): im Repo 'git fetch --tags --force' als Anmeldebenutzer." || true
        fi
    elif [ "${N}" -eq 18 ] || { [ "${N}" -gt 18 ] && [ "$(( N % 144 ))" -eq 0 ]; }; then
        # 18 Laeufe = drei Stunden ohne einen einzigen erfolgreichen Abruf.
        ntfy "🟡" "Self-Update holt seit ${N} Laeufen nichts von GitHub: $(printf '%s' "${FETCH_AUS}" | tail -1 | cut -c1-160)" || true
    fi
    exit 0
fi
rm -f "${FETCH_ZAEHLER}" 2>/dev/null || true

CURRENT_TAG="$(git describe --tags --exact-match HEAD 2>/dev/null || echo '')"
# rigctld-Envfile aus config.yaml rendern und bei Aenderung installieren +
# rigctld neu starten. Damit greift ein Rig-Wechsel in der Konfiguration ohne
# Hand am System (spaetestens beim naechsten Timer-Lauf). Nur wenn das
# konfigurierte serielle Geraet existiert — sonst zeigte rigctld ins Leere
# und liefe in einer Restart-Schleife, waehrend das bisherige Rig noch
# funktioniert. Seit 2026-09-14 (Yaesu am Digirig).
sync_rigctld_envfile() {
    local cfg="/etc/ft8-appliance/config.yaml"
    local out="${APP_DIR}/.deploy-rendered/ft8-rigctld.env"
    [ -f "${cfg}" ] || return 0
    mkdir -p "${APP_DIR}/.deploy-rendered"
    local dev
    # Seit 2026-09-28 gehoert config.yaml dem Dienstbenutzer (600); der
    # Self-Update-Lauf liest sie dann ueber sudo in eine eigene Kopie.
    local kopie
    kopie="$(mktemp)"
    if [ -r "${cfg}" ]; then cat "${cfg}" > "${kopie}"
    elif ! sudo -n /bin/cat "${cfg}" > "${kopie}" 2>/dev/null; then
        rm -f "${kopie}"; log "  ⚠ rigctld-envfile: config.yaml nicht lesbar"; return 0
    fi
    cfg="${kopie}"
    dev="$("${APP_DIR}/backend/.venv/bin/python" - "${cfg}" "${out}" <<'PY' 2>/dev/null
import sys
from ft8_appliance.config import load_config
from ft8_appliance.rig import write_rigctld_envfile
cfg = load_config(sys.argv[1])
write_rigctld_envfile(cfg.rig, sys.argv[2])
print(cfg.rig.serial_device)
PY
)" || { rm -f "${kopie}"; log "  ⚠ rigctld-envfile: render fehlgeschlagen"; return 0; }
    rm -f "${kopie}"
    if [ ! -e "${dev}" ]; then
        log "  rigctld-envfile: ${dev} nicht vorhanden — bleibt beim bisherigen Rig"
        return 0
    fi
    if [ -f /etc/default/ft8-rigctld ] && cmp -s "${out}" /etc/default/ft8-rigctld; then
        return 0
    fi
    # Ein rigctld-Neustart reisst PTT und die CAT-Verbindung kurz ab. Im
    # Update-Pfad ist die Station bereits gedrained; im Timer-Pfad ("already
    # on latest") nur neu starten, wenn sie gerade nichts sendet — sonst
    # beim naechsten Lauf in zehn Minuten.
    # "Nichts sendet" heisst: update_safe (kein QSO, kein Burst) und PTT aus.
    # Bis 2026-11-14 galt jeder Zustand CQ_CALLING als ruhig; die Station
    # ruft dann aber gerade CQ, und ein rigctld-Neustart mitten in der
    # Aussendung laesst bei CAT-PTT die PTT stehen (24.05. und 12.11.).
    # Antwortet der Controller nicht, sendet auch niemand.
    local state
    state="$(curl -s -m 3 http://127.0.0.1:8000/api/status 2>/dev/null \
        | "${APP_DIR}/backend/.venv/bin/python" -c 'import sys,json
d=json.load(sys.stdin)
ruhig = d.get("update_safe") is True and not (d.get("rig") or {}).get("ptt")
print("" if ruhig else (d.get("state") or "?"))' 2>/dev/null || true)"
    if [ -n "${state}" ]; then
        log "  rigctld-envfile: Aenderung liegt bereit, Station ist ${state} — Neustart beim naechsten Lauf"
        return 0
    fi
    if sudo -n /usr/bin/install -m 644 "${out}" /etc/default/ft8-rigctld 2>/dev/null; then
        log "  ↻ /etc/default/ft8-rigctld erneuert — rigctld neu starten"
        sudo -n /bin/systemctl restart ft8-rigctld.service 2>/dev/null \
            || log "  ⚠ rigctld restart nicht erlaubt (sudoers zu alt)"
    else
        log "  ⚠ sudo install /etc/default/ft8-rigctld fehlgeschlagen — sudoers zu alt"
    fi
}

CURRENT_DESC="$(git describe --tags --always --dirty 2>/dev/null || echo 'unknown')"
LATEST_TAG="$(git tag -l 'v*' --sort=-v:refname | head -1)"

log "current=${CURRENT_DESC} latest=${LATEST_TAG:-<none>}"

if [ -z "${LATEST_TAG}" ]; then
    log "no semver tags found in repo — nothing to do"
    exit 0
fi

if [ "${CURRENT_TAG}" = "${LATEST_TAG}" ]; then
    log "already on latest tag (${LATEST_TAG}), nothing to do"
    sync_rigctld_envfile
    exit 0
fi

# Defensive: nur "vorwärts" updaten. Wenn LATEST älter wäre als CURRENT
# (z.B. Tag wurde gelöscht und re-tagged), kein automatisches Downgrade.
if [ -n "${CURRENT_TAG}" ]; then
    # `sort -V` macht semver-Vergleich. Wenn current zuletzt sortiert wird
    # → current ist neuer als latest → wir würden downgraden → abbrechen.
    NEWEST="$(printf '%s\n%s\n' "${CURRENT_TAG}" "${LATEST_TAG}" | sort -V | tail -1)"
    if [ "${NEWEST}" != "${LATEST_TAG}" ]; then
        log "current ${CURRENT_TAG} ist neuer als latest ${LATEST_TAG} — kein Downgrade, skip"
        exit 0
    fi
fi

# -----------------------------------------------------------------------------
# Idle-Check via API
# -----------------------------------------------------------------------------
# Signatur des Tags pruefen — VOR allem anderen, auch vor dem Wartemodus
# weiter unten: Ein abgelehnter Tag darf die Station nicht angehalten
# zuruecklassen.
#
# Bis 2026-09-28 checkte dieses Skript jeden neueren v*-Tag von GitHub ohne
# Pruefung aus. Wer das GitHub-Konto (oder den Transport) uebernahm, spielte
# Code auf die Station, und der Self-Update-Lauf baut und installiert mit
# sudo. Jetzt muss der Tag mit einem Schluessel aus ALLOWED_SIGNERS signiert
# sein. Die Datei liegt root-eigen ausserhalb des Repos — ein Schluessel aus
# dem Repo wuerde genau das pruefen, was er absichern soll.
#
# Ohne die Datei (fremde Installationen) bleibt es beim alten Verhalten,
# mit einem Hinweis im Log. Einrichtung: docs/self_update.md.
ALLOWED_SIGNERS="${FT8_ALLOWED_SIGNERS:-/etc/ft8-self-update/allowed_signers}"
if [ -s "${ALLOWED_SIGNERS}" ]; then
    if ! git -c gpg.format=ssh -c "gpg.ssh.allowedSignersFile=${ALLOWED_SIGNERS}" \
            verify-tag "${LATEST_TAG}" >/dev/null 2>&1; then
        die "Tag ${LATEST_TAG} ist nicht mit einem zugelassenen Schluessel signiert — kein Update, Pi bleibt auf ${CURRENT_DESC}"
    fi
    # verify-tag prueft das Tag-Objekt, nicht den Namen, unter dem es im Repo
    # haengt. Wer pushen kann, haengte sonst das signierte Objekt eines alten
    # Releases unter einen neuen Namen (refs/tags/v9.9.9): Die Station nahm
    # die alte Version als neueste und kein echtes Release mehr an.
    NAME_IM_OBJEKT="$(git cat-file tag "${LATEST_TAG}" 2>/dev/null | sed -n '1,/^$/s/^tag //p' | head -1)"
    if [ "${NAME_IM_OBJEKT}" != "${LATEST_TAG}" ]; then
        die "Tag ${LATEST_TAG} traegt im signierten Objekt den Namen '${NAME_IM_OBJEKT}' — kein Update, Pi bleibt auf ${CURRENT_DESC}"
    fi
    log "Signatur von ${LATEST_TAG} geprueft"
else
    log "  ⚠ keine ${ALLOWED_SIGNERS} — Tag ${LATEST_TAG} wird OHNE Signaturpruefung uebernommen"
fi

log "checking orchestrator idle-state via ${API_BASE}/status"
STATUS_JSON="$(curl -fsS -m 5 "${API_BASE}/status" 2>/dev/null || echo '')"

if [ -z "${STATUS_JSON}" ]; then
    # Kein API-Response = Service down. Das ist ein Edge-Case: Pi läuft,
    # aber Backend tot. In dem Fall WOLLEN wir updaten (vermutlich pullt
    # man einen Fix), nicht skippen.
    log "no API response — controller appears dead, proceeding with update (might be fixing it)"
else
    STATE="$(printf '%s' "${STATUS_JSON}" | jq -r '.state // "UNKNOWN"')"
    QSO_CALL="$(printf '%s' "${STATUS_JSON}" | jq -r '.current_qso_call // ""')"
    PTT="$(printf '%s' "${STATUS_JSON}" | jq -r '.rig.ptt // false')"
    log "state=${STATE} current_qso_call=${QSO_CALL:-<none>} ptt=${PTT}"

    # Erlaubte Restart-States:
    #   - IDLE: alles ruhig
    #   - TX_LOCKED: Guard hat TX gesperrt, wir senden NICHT (Sebastian-
    #     Bugfix v0.4.4 — vorher skipte das Update + Pi sass im Lock
    #     fest weil unser eigenes Bugfix sich nicht ausrollen konnte =
    #     Catch-22). TX_LOCKED bedeutet das Gegenteil von "TX laeuft",
    #     restart ist sicher.
    # Unsafe: QSO_RESPOND/QSO_REPORT/QSO_LOG/GRACE/CQ_CALLING (sendet aktiv).
    # 2026-09-07: der Hunting-CQ-Fallback haelt die Box in CQ_CALLING, ohne
    # dass ein QSO laeuft — der Orchestrator meldet dafuer update_safe=true.
    # Ohne das fand der Timer stundenlang kein IDLE-Fenster ("not idle" x3).
    if printf '%s' "${STATUS_JSON}" | jq -e '.update_safe == true' >/dev/null 2>&1; then
        log "update_safe=true (IDLE, TX_LOCKED oder CQ-Fallback) — behandle als idle"
        STATE="IDLE"
    fi
    # 2026-09-07 (Sebastian: "Ping-Pong abwarten, dann Update und fertig"):
    # nicht mehr skippen, sondern dem Orchestrator das Update ankuendigen.
    # Der bringt das laufende QSO zu Ende und faengt nichts Neues an; wir
    # warten bis update_safe (max. 4 min), danach wird ohnehin aktualisiert,
    # sobald kein Burst mehr laeuft.
    if [ "${STATE}" != "IDLE" ] && [ "${STATE}" != "TX_LOCKED" ]; then
        log "state=${STATE} — kuendige Update an (Drain), warte auf das Ende des laufenden QSO"
        hold_setzen
        SAFE="false"
        for _i in $(seq 1 48); do
            sleep 5
            STATUS_JSON="$(curl -fsS -m 5 "${API_BASE}/status" 2>/dev/null || echo '')"
            if printf '%s' "${STATUS_JSON}" | jq -e '.update_safe == true' >/dev/null 2>&1; then
                SAFE="true"; break
            fi
        done
        if [ "${SAFE}" = "true" ]; then
            log "update_safe=true nach Drain — jetzt Update"
        else
            log "Drain-Timeout (4 min) — Update trotzdem, sobald kein Burst laeuft"
            for _i in $(seq 1 12); do
                PTT="$(curl -fsS -m 5 "${API_BASE}/status" 2>/dev/null \
                    | jq -r '.rig.ptt | select(type == "boolean")' 2>/dev/null || true)"
                if [ "${PTT}" = "false" ]; then
                    SAFE="true"; break
                fi
                sleep 5
            done
            if [ "${SAFE}" != "true" ]; then
                log "PTT aus nicht bestätigt — Update in diesem Durchgang verschoben"
                exit 0
            fi
        fi
    fi
fi

# Auch aus dem Leerlauf heraus ankuendigen: Checkout, pip und der Bau des
# Decoders dauern ein bis zwei Minuten, und ein QSO, das in dieser Zeit
# beginnt, wuerde der Neustart mittendrin abschneiden.
if [ "${HOLD_GESETZT}" = "0" ]; then
    hold_setzen
fi

# -----------------------------------------------------------------------------
# Rollback-Target merken (wir checkout-en NICHT mit tag-detach in einem
# named branch, sondern speichern den Commit-Hash für späteres
# git checkout zurück).
ROLLBACK_REF="$(git rev-parse HEAD)"
log "rollback target: ${ROLLBACK_REF} (was ${CURRENT_DESC})"

# -----------------------------------------------------------------------------
# Pre-checkout: requirements.txt / pyproject Hash MERKEN. Wenn nach
# checkout der Hash unterschiedlich → pip install nötig. Spart Zeit
# wenn Releases nur Code-Änderungen ohne Deps sind.
PYPROJECT_HASH_BEFORE="$(sha256sum backend/pyproject.toml 2>/dev/null | awk '{print $1}' || echo '')"

# -----------------------------------------------------------------------------
T0="$(date +%s)"
log "checkout ${LATEST_TAG}"
# _ft8_native.c war bis v0.169.0 tracked UND wird vom cffi-Build (_build_ft8)
# neu geschrieben — der Checkout war damit nach jedem Update "dirty", und ein
# spaeterer `git checkout <tag>` scheiterte an "local changes would be
# overwritten" (Pi 2026-09-06: "v0.67.0-dirty" direkt nach dem Update).
# Seit v0.169.1 ist es nur noch ignoriert. Die Zeile bleibt fuer den Weg von
# einer alten Version und fuer den Rueckfall auf eine: Dort ist es tracked.
git checkout --quiet -- backend/ft8_appliance/decode/_ft8_native.c 2>/dev/null || true
# Laufzeit-Artefakte aus frueheren Decoder-Versionen auch vor Rollback entfernen.
checkout_release() {
    local native="backend/ft8_appliance/decode/_ft8_native.c"
    if ! git ls-files --error-unmatch -- "$native" >/dev/null 2>&1; then
        rm -f -- "$native"
    fi
    rm -f -- decoded.txt backend/decoded.txt
    git checkout --quiet "$1"
}
if ! checkout_release "${LATEST_TAG}"; then
    die "git checkout ${LATEST_TAG} failed — Pi bleibt auf ${CURRENT_DESC}"
fi

PYPROJECT_HASH_AFTER="$(sha256sum backend/pyproject.toml 2>/dev/null | awk '{print $1}' || echo '')"

# -----------------------------------------------------------------------------
# Python-Deps refreshen wenn pyproject sich geändert hat.
NEEDS_PIP=0
if [ "${PYPROJECT_HASH_BEFORE}" != "${PYPROJECT_HASH_AFTER}" ]; then
    NEEDS_PIP=1
    log "pyproject changed → pip install -e .[hardware]"
fi

# -----------------------------------------------------------------------------
# Sync /etc/systemd/system/ + /etc/sudoers.d/ from the repo when files
# have changed. Best-effort: wenn das (alte) sudoers-Snippet die neuen
# install-Befehle noch nicht erlaubt, schlägt sudo fehl — wir loggen und
# machen weiter (der nächste Self-Update versucht's nochmal, oder
# Sebastian installiert das Snippet einmalig manuell).
#
# Sudoers wird mit Validierung gehandhabt: NEUE Datei vor Install via
# `visudo -c -f` prüfen — broken sudoers würde sonst zum Lockout führen.
DAEMON_RELOAD_NEEDED=0
SUDOERS_NEEDS_MANUAL_BOOTSTRAP=0

render_system_files_if_configured() {
    if [ "${INSTALL_ENV_PRESENT}" != "1" ]; then
        return 0
    fi
    local render_dir="${APP_DIR}/.deploy-rendered"
    log "render system files from ${INSTALL_ENV}"
    if ! "${APP_DIR}/deploy/render-install-files.sh" "${render_dir}" "${INSTALL_ENV}"; then
        log "  ⚠ render-install-files failed"
        return 1
    fi
}

sync_system_file() {
    local src="$1"     # relativer Pfad im Repo
    local dst="$2"     # absoluter Ziel-Pfad
    local mode="$3"    # 644 / 440
    [ -f "${src}" ] || return 0
    if [ -f "${dst}" ] && cmp -s "${src}" "${dst}"; then
        return 0  # identisch, nichts zu tun
    fi
    # Spezialbehandlung für sudoers: erst syntax-checken!
    if [[ "${dst}" == /etc/sudoers.d/* ]]; then
        if ! sudo -n /usr/sbin/visudo -c -f "$(readlink -f "${src}")" >/dev/null 2>&1; then
            log "  ⚠ sudoers-Validierung schlug fehl für ${src} — install skipped"
            return 1
        fi
    fi
    if sudo -n /usr/bin/install -m "${mode}" "$(readlink -f "${src}")" "${dst}" 2>/dev/null; then
        log "  ↻ reinstalled ${dst}"
        DAEMON_RELOAD_NEEDED=1
        return 0
    fi
    log "  ⚠ sudo install ${dst} fehlgeschlagen — sudoers-Snippet kennt diesen Pfad nicht"
    [[ "${dst}" == /etc/sudoers.d/* ]] && SUDOERS_NEEDS_MANUAL_BOOTSTRAP=1
    return 1
}

# Inner function so we can also call it during rollback.
install_and_restart() {
    local label="$1"
    if [ "${NEEDS_PIP}" = "1" ]; then
        if ! (cd backend && .venv/bin/pip install --quiet -e '.[hardware]'); then
            log "pip install fehlgeschlagen (${label})"
            return 1
        fi
    fi
    # ft8_lib rebuild — Library wird zur Laufzeit per cffi geladen. Wenn
    # vendor/ft8_lib sich geändert hat, müssen wir die .so neu bauen.
    # Wir machen das defensiv immer (make ist no-op wenn nichts neu ist),
    # aber nur wenn vendor/ft8_lib/Makefile existiert.
    if [ -f vendor/ft8_lib/Makefile ]; then
        (cd vendor/ft8_lib && make --quiet CFLAGS='-O3 -DHAVE_STPCPY -I. -fPIC') \
            || { log "ft8_lib build failed (${label})"; return 1; }
    fi
    # cffi-extension _ft8_native.so — bei migrations hatten wir den Fall
    # dass pip install -e . die Extension NICHT mit-baut und das Service-
    # Start dann die Decode-Pipeline disabled ("No module named _ft8_native").
    # Defensiv jedes Mal aufrufen — wenn nichts zu tun ist, ist's <1s no-op.
    (cd backend && .venv/bin/python -m ft8_appliance.decode._build_ft8) \
        >/dev/null 2>&1 \
        || { log "cffi _ft8_native build failed (${label})"; return 1; }

    # System-Files synchronisieren BEVOR wir restart machen — sonst
    # läuft der frisch-restartete Service noch mit altem unit-file und
    # ein zweiter restart wäre nötig.
    log "system-file sync (unit-files + sudoers)"
    if [ "${INSTALL_ENV_PRESENT}" = "1" ]; then
        if render_system_files_if_configured; then
            sync_system_file ".deploy-rendered/sudoers.d/ft8-self-update"       "/etc/sudoers.d/ft8-self-update"                440 || true
            sync_system_file ".deploy-rendered/systemd/ft8-controller.service"  "/etc/systemd/system/ft8-controller.service"    644 || true
            sync_system_file ".deploy-rendered/systemd/ft8-self-update.service" "/etc/systemd/system/ft8-self-update.service"   644 || true
            sync_system_file ".deploy-rendered/systemd/ft8-self-update.timer"   "/etc/systemd/system/ft8-self-update.timer"     644 || true
            sync_system_file ".deploy-rendered/systemd/ft8-ap-fallback.service" "/etc/systemd/system/ft8-ap-fallback.service"   644 || true
            sync_system_file ".deploy-rendered/systemd/ft8-rigctld.service"     "/etc/systemd/system/ft8-rigctld.service"       644 || true
            sync_rigctld_envfile
            sync_system_file "deploy/systemd/ft8-hostapd.service"               "/etc/systemd/system/ft8-hostapd.service"       644 || true
            sync_system_file "deploy/scripts/ft8-wlan"                          "/usr/local/sbin/ft8-wlan"                      755 || true
        else
            log "  ⚠ rendered system-file sync skipped"
        fi
    else
        sync_system_file "deploy/sudoers.d/ft8-self-update"       "/etc/sudoers.d/ft8-self-update"                440 || true
        sync_system_file "deploy/systemd/ft8-controller.service"  "/etc/systemd/system/ft8-controller.service"    644 || true
        sync_system_file "deploy/systemd/ft8-self-update.service" "/etc/systemd/system/ft8-self-update.service"   644 || true
        sync_system_file "deploy/systemd/ft8-self-update.timer"   "/etc/systemd/system/ft8-self-update.timer"     644 || true
        sync_system_file "deploy/systemd/ft8-ap-fallback.service" "/etc/systemd/system/ft8-ap-fallback.service"   644 || true
        sync_system_file "deploy/systemd/ft8-rigctld.service"     "/etc/systemd/system/ft8-rigctld.service"       644 || true
        sync_rigctld_envfile
        sync_system_file "deploy/systemd/ft8-hostapd.service"     "/etc/systemd/system/ft8-hostapd.service"       644 || true
        sync_system_file "deploy/scripts/ft8-wlan"                "/usr/local/sbin/ft8-wlan"                      755 || true
    fi
    if [ "${DAEMON_RELOAD_NEEDED}" = "1" ]; then
        sudo -n /bin/systemctl daemon-reload 2>/dev/null \
            || log "  ⚠ daemon-reload fehlgeschlagen (alte sudoers?) — wirkt erst nach reboot"
    fi

    # Graceful pre-restart: panic stop um den PTT-Cascade-Bug zu vermeiden.
    graceful_pre_restart

    log "systemctl restart ft8-controller (${label})"
    if ! sudo -n /bin/systemctl restart ft8-controller; then
        log "systemctl restart fehlgeschlagen — sudoers-snippet fehlt?"
        return 1
    fi
    CONTROLLER_NEU_GESTARTET=1
    return 0
}

# -----------------------------------------------------------------------------
if ! install_and_restart "forward"; then
    log "forward install/restart fehlgeschlagen → Rollback"
    checkout_release "${ROLLBACK_REF}" || die "Rollback-checkout selbst fehlgeschlagen"
    NEEDS_PIP=1  # bei rollback immer pip neu — sicherer
    if install_and_restart "rollback"; then
        ntfy "🟡" "Update ${LATEST_TAG} install/restart failed → rolled back zu ${CURRENT_DESC}"
        exit 0
    else
        die "Update UND Rollback failed — manueller Eingriff: ssh $(hostname) 'sudo systemctl status ft8-controller'"
    fi
fi

# -----------------------------------------------------------------------------
# Health-Probe nach Restart.
#
# Wir verwenden /api/system/version (HTTP 200) statt /api/healthcheck —
# Grund: /healthcheck.overall geht auf "red" sobald die rig-section fail
# meldet (rig.freq_hz is None). Solange kein Rig angeschlossen ist — oder
# rigctld bewusst aus bleibt — ist das der BASELINE-Zustand, nicht ein
# Regression-Signal.
# overall="red" wäre also kein verlässliches Indiz dass das Update was
# kaputt gemacht hat — wir würden permanent rollbacken.
#
# /api/system/version 200 OK = Controller läuft, FastAPI antwortet,
# Routes geladen. Das ist alles was wir nach „restart erfolgreich"
# wissen müssen. Echte Regression-Detection bleibt Sache des ntfy-
# Watchdogs (kein Decode in X min usw.).
log "Health-Probe in ${HEALTH_WAIT_S}s …"
sleep "${HEALTH_WAIT_S}"

HEALTHY=0
for i in $(seq 1 "${HEALTH_RETRIES}"); do
    if curl -fsS -m 5 -o /dev/null "${API_BASE}/system/version"; then
        log "Health-Probe ${i}/${HEALTH_RETRIES}: 200 OK"
        HEALTHY=1
        break
    fi
    log "Health-Probe ${i}/${HEALTH_RETRIES}: kein 200 — Controller noch nicht oben?"
    sleep "${HEALTH_RETRY_DELAY_S}"
done

if [ "${HEALTHY}" != "1" ]; then
    log "Health-Probe failed nach Update → Rollback"
    checkout_release "${ROLLBACK_REF}" || die "Rollback-checkout selbst fehlgeschlagen"
    NEEDS_PIP=1
    if install_and_restart "rollback"; then
        ntfy "🟡" "Update ${LATEST_TAG} health-check failed → rolled back zu ${CURRENT_DESC}"
        exit 0
    else
        die "Health-Check failed + Rollback failed — manueller Eingriff nötig"
    fi
fi

ELAPSED=$(( $(date +%s) - T0 ))
log "✓ Update ${CURRENT_DESC} → ${LATEST_TAG} erfolgreich (${ELAPSED}s)"
ntfy "🟢" "Update ${CURRENT_DESC} → ${LATEST_TAG} ok (${ELAPSED}s)"

# Wenn das sudoers-Snippet einen Bootstrap braucht (altes Snippet kennt
# /usr/bin/install noch nicht), pushen wir EINMAL einen Hinweis. Bei
# nächstem Self-Update versuchen wir's wieder.
if [ "${SUDOERS_NEEDS_MANUAL_BOOTSTRAP}" = "1" ]; then
    if [ "${INSTALL_ENV_PRESENT}" = "1" ]; then
        ntfy "⚙" "Self-Update: sudoers-Snippet hat sich geändert. Einmalig manuell: ssh $(hostname) 'cd ${APP_DIR} && deploy/render-install-files.sh .deploy-rendered /etc/ft8-appliance/install.env && sudo install -m 440 .deploy-rendered/sudoers.d/ft8-self-update /etc/sudoers.d/ft8-self-update'"
    else
        ntfy "⚙" "Self-Update: sudoers-Snippet hat sich geändert. Einmalig manuell: ssh $(hostname) 'sudo install -m 440 ${APP_DIR}/deploy/sudoers.d/ft8-self-update /etc/sudoers.d/ft8-self-update'"
    fi
fi

exit 0
