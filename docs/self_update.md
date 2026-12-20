# Self-Update — wie Pis automatisch neue Releases ziehen

Konzipiert + implementiert 2026-05-24 (Initial v0.1.0 → kritische
Fixes v0.1.1-v0.1.4). Diese Doku spiegelt den Stand ab v0.1.4 wider.
Für historische Begründungen siehe commit-history.

## TL;DR

1. **Du auf Workstation:** `./scripts/release.sh v0.1.5` → legt über
   `arbeitskopie.py` eine saubere Arbeitskopie auf `origin/main` an, baut
   Frontend, committet `static/` + `_version.py` + `CHANGELOG.md`, gibt nach
   `origin/main` ab, signiert + pusht den Tag und entfernt die Arbeitskopie
   sofort wieder.
2. **Jede Station** holt sich den neuen Tag binnen ~10 min via
   `ft8-self-update.timer`. Signaturprüfung, Wartemodus, checkout,
   sync system-files (units + sudoers), panic-stop, restart, health-probe.
3. **Wenn was schief geht:** automatischer Rollback auf vorherigen
   Commit-Hash, ntfy 🟡.
4. **Wenn auch Rollback schief geht:** ntfy 🔴, manueller Eingriff.

## Komponenten

| Pfad | Rolle |
|---|---|
| `scripts/release.sh` | Workstation-Side: Sanity-Checks + `arbeitskopie.py` (anlegen/abgeben/entfernen) + Frontend-Build + commit static/ + `_version.py` + tag + push |
| `scripts/self-update.sh` | Pi-Side: poll + idle-check + panic + checkout + unit-sync + restart + health-probe + rollback |
| `deploy/systemd/*.service.in` | Templates fuer systemd-Units; `install.sh` rendert User/Pfade konkret |
| `/etc/ft8-appliance/install.env` | Persistierter App-User/App-Pfad fuer Self-Update-Rendering |
| `deploy/render-install-files.sh` | Rendert systemd-Units + sudoers nach `.deploy-rendered/` |
| `deploy/systemd/ft8-self-update.service` | Default-Unit fuer historische `sebastian`-Installationen ohne `install.env` |
| `deploy/systemd/ft8-self-update.timer` | Boot+10min+04:00 poll-Trigger |
| `deploy/sudoers.d/ft8-self-update` | NOPASSWD scope: systemctl restart/start/is-active/daemon-reload + install + visudo |
| `backend/ft8_appliance/_version.py` | Single source of truth für installierte Version (auto-generiert von release.sh) |
| `backend/ft8_appliance/web/routes/system.py` | `/api/system/version` (read) + `/api/system/self-update` (POST trigger) |
| `frontend/src/components/SystemUpdateCard.svelte` | UI auf Konfig-Seite mit "Jetzt updaten"-Button |

## Versions-Schema

- Semver-Tags `vMAJOR.MINOR.PATCH` (z.B. `v0.1.0`, `v1.0.0`)
- Tags werden **immer** über `scripts/release.sh` gesetzt — nie direkt
  mit `git tag`. release.sh baut das Frontend mit, sonst hätte Pi nach
  Self-Update altes Frontend mit neuem Backend → weiße Seite.
- Pi vergleicht via `sort -V` und updated nur "vorwärts" — kein
  automatisches Downgrade.

## Pi-Side Flow (`self-update.sh`)

Pro Lauf, in dieser Reihenfolge:

1. `flock /tmp/ft8-self-update.lock` — nur eine Instanz gleichzeitig
2. `git fetch --tags --prune` — bei Network-Fail still exit 0
3. Latest semver tag bestimmen, mit `git describe` vergleichen
4. Wenn keine neuere Version: still exit 0 (vorher nur das rigctld-Envfile
   abgleichen). Kein Downgrade: ist der aktuelle Tag neuer, ebenfalls exit 0
5. **Signaturprüfung** des Tags samt Tag-Name im signierten Objekt (siehe
   „Signierte Releases"). Abgelehnt: ntfy 🔴, exit 1, Station unverändert
6. **Idle-Check** via `GET /api/status`. Meldet der Controller
   `update_safe: true` (IDLE, TX_LOCKED oder CQ-Rückfall ohne QSO), geht es
   weiter. Sonst kündigt das Skript das Update an (**Wartemodus**, siehe
   unten) und wartet bis zu 4 Minuten auf `update_safe`; danach noch bis zu
   einer Minute, bis kein Burst mehr läuft. Antwortet die API gar nicht,
   wird trotzdem aktualisiert (der Controller ist dann tot, das Update
   vielleicht die Reparatur)
7. Wartemodus setzen, falls noch nicht geschehen (auch aus dem Leerlauf)
8. Rollback-Target festhalten: `$(git rev-parse HEAD)`
9. `git checkout $LATEST_TAG`
10. Wenn `pyproject.toml` sich geändert hat: `pip install -e .[hardware]`
11. Wenn `vendor/ft8_lib/` da: `make` (no-op wenn unverändert)
12. `_build_ft8` für die cffi-Extension (no-op wenn unverändert)
13. **System-File-Sync** (siehe nächster Abschnitt)
14. **Panic** via `POST /api/control/panic` + 2s Sleep
15. `sudo systemctl restart ft8-controller`
16. **Health-Probe** via `GET /api/system/version` 200 OK (3 retries × 4s, 12s initial wait)
17. Bei Fail: Rollback (checkout zurück + pip + restart + Health-Probe)
18. Erfolg: ntfy 🟢

## Wartemodus (update-hold)

`POST /api/control/update-hold` mit `{"enabled": true}` kündigt dem
Controller das Update an (`Orchestrator.handle_update_hold`): Das laufende
QSO wird zu Ende gebracht, neue Anrufe und CQ-Rufe unterbleiben, und
`update_safe` im Status wird true, sobald kein QSO mehr läuft und kein Burst
spielt. Eingeführt am 2026-09-07; vorher übersprang das Skript den Lauf,
wenn die Station nicht in IDLE stand, und fand im Hunting-Betrieb
stundenlang kein Fenster.

Seit 2026-11-14 (v0.195.0):

- **Der Wartemodus wird wieder gelöst.** Endet das Skript, ohne den
  Controller neu gestartet zu haben (Checkout oder Build gescheitert),
  nimmt ein `trap … EXIT` den Wartemodus mit `{"enabled": false}` zurück.
  Vorher blieb er stehen: Am 06.09. und 08.09. rief die Station nach einem
  gescheiterten Checkout niemanden mehr an, gemeldet wurde nur „checkout
  failed". Nach einem Neustart des Controllers ist nichts zu lösen, der
  neue Prozess startet ohne Wartemodus.
- **Er wird auch aus dem Leerlauf gesetzt.** Checkout, pip und der Bau des
  Decoders dauern ein bis zwei Minuten; ein QSO, das in dieser Zeit beginnt,
  würde der Neustart mittendrin abschneiden. Vorher wurde der Wartemodus nur
  gesetzt, wenn beim Idle-Check gerade ein QSO lief.

## System-File-Sync (kritisch)

Self-Update synchronisiert nicht nur den Code im git-Workdir, sondern
auch die installierten Versionen von:

- `/etc/sudoers.d/ft8-self-update`
- `/etc/systemd/system/ft8-controller.service`
- `/etc/systemd/system/ft8-self-update.service`
- `/etc/systemd/system/ft8-self-update.timer`
- `/etc/systemd/system/ft8-ap-fallback.service`
- `/etc/systemd/system/ft8-rigctld.service`

Neue Installationen haben `/etc/ft8-appliance/install.env`. Dann rendert
`self-update.sh` zuerst:

```bash
deploy/render-install-files.sh .deploy-rendered /etc/ft8-appliance/install.env
```

Logik in `sync_system_file()`: `cmp -s` zwischen gerendertem File
(`.deploy-rendered/...`) und installiertem File. Wenn unterschiedlich:
`sudo install`, danach `daemon-reload` einmalig (wenn mindestens ein File
neu war).

Historische `sebastian`-Pis ohne `install.env` nutzen weiter die Repo-Files
unter `deploy/systemd/` und `deploy/sudoers.d/` direkt. Das ist Absicht:
Deren altes sudoers-Snippet erlaubt nur exakt diese Quellpfade.

**Sudoers ist Sonder-Fall:** Bevor wir das neue sudoers-Snippet
installieren, validieren wir die gerenderte Version per
`sudo visudo -c -f <rendered-path>`. Broken sudoers würde sonst zum
permanenten Lockout führen (kein NOPASSWD mehr → kein future
self-update mehr).

**Bootstrap-Problem:** Wenn das alte sudoers-Snippet auf dem Pi den
NEUEN install-Befehl noch nicht NOPASSWD erlaubt, schlägt sudo fehl.
Self-update.sh loggt das, schickt eine `⚙`-ntfy mit dem manuellen
Bootstrap-Befehl, und macht trotzdem mit dem systemctl restart weiter
(Best-Effort). Wenn die neue sudoers-Datei einen weiter eingeschränkten
oder weiter geöffneten Scope braucht, **manuell einmal rendern + sudo
installieren** bevor man das Tag cuttet.

## Restart-Safety: Panic vor Restart

Vor `systemctl restart ft8-controller` ruft self-update.sh:

```
POST /api/control/panic
```

Das ruft im orchestrator `handle_panic()` auf:
1. State Machine in stop-state versetzen (`on_user_stop()`)
2. Pending TX-Actions drainen
3. `await self.rig.set_ptt(False)` — physisch PTT am rig deassert

**Wichtig:** `handle_panic` persistiert KEIN `boot_mode` (anders als
`handle_stop`). Nach restart liest der neue orchestrator `boot_mode` aus
der config — wenn vorher `hunt` aktiv war, resumed Hunt automatisch.

**Warum überhaupt:** Ohne panic hatten wir 2026-05-24 einen
PTT-Cascade-Bug. Self-update restartete Millisekunden vor einem
Slot-Übergang während ein TX-Burst gerade lief. Idle-Check sah IDLE
(state machine hatte das zurückgesetzt), aber das Signal war physisch
noch auf dem rig. Rig blieb mit PTT-on hängen, orchestrator weg. Neuer
Prozess sah PTT > 18s → force-off → dauerte zu lange → systemd-Watchdog
kill (siehe „Watchdog NICHT aktiv" unten) → SIGABRT-Cascade.

2 s Sleep nach panic-ack gibt rigctld Zeit, den deassert physisch an
das CAT-Interface zu schicken.

## Rollback-Logik

Wenn Health-Probe nach Update fehlschlägt (3 retries, 4s Abstand):

1. `git checkout $ROLLBACK_REF` (Commit-Hash, kein Tag)
2. `NEEDS_PIP=1` forcen (deps könnten geupgraded sein)
3. install_and_restart erneut für den alten Stand
4. ntfy 🟡 "rolled back zu $CURRENT_DESC"

Wenn auch Rollback fehlschlägt: ntfy 🔴 + exit 1 (systemd loggt).

**Was Rollback NICHT macht:** DB-Migrationen rückgängig (haben wir
heute auch keine). Wenn das kommt, brauchen wir migration-aware
Rollback (oder „nur vorwärts"-Politik).

## Health-Probe: `/api/system/version` 200 OK

Self-update.sh prüft NICHT `/api/healthcheck` für die Pickup-Validierung.
Grund: `healthcheck.overall` geht auf `red` sobald die rig-section
fail meldet (rig.freq_hz == None). Solange kein Rig angeschlossen ist —
oder rigctld bewusst aus bleibt — ist das der BASELINE-Zustand, NICHT
ein Regression-Signal.

`/api/system/version` 200 OK = Controller läuft, FastAPI antwortet,
Routes geladen. Genug Liveness-Signal.

Echte Regressions-Detection (kein Decode in X min, kein QSO über Tag
hinweg etc.) bleibt Sache der Mode-/Decode-Watchdogs im orchestrator.

## ntfy-Channels

- `ft8-system-<hostname>` (System-Pushes der jeweiligen Station;
  `NTFY_TOPIC="ft8-system-$(hostname)"` in `self-update.sh`)

Einmal je Station in der ntfy-App abonnieren. Server `https://ntfy.sh`.
Der Topic-Name wird aus dem Hostnamen abgeleitet; jede Station hat damit
ihren eigenen Kanal.

Push-Formate (`<hostname>` setzt das Skript mit `$(hostname)` ein; für den
SSH-Aufruf von der Workstation gilt der Tailscale-Name der Station):
- 🟢 `Update v0.1.3 → v0.1.4 ok (16s)`
- 🟡 `Update v0.1.4 install/restart failed → rolled back zu v0.1.3`
- 🟡 `Update v0.1.4 health-check failed → rolled back zu v0.1.3`
- 🔴 `Self-Update FATAL: Tag v0.1.4 ist nicht mit einem zugelassenen Schluessel signiert — kein Update, Pi bleibt auf v0.1.3`
- 🔴 `Self-Update FATAL: git checkout v0.1.4 failed — Pi bleibt auf v0.1.3`
- 🔴 `Self-Update FATAL: Update UND Rollback failed — manueller Eingriff: ssh <hostname> 'sudo systemctl status ft8-controller'`
- ⚙ `Self-Update: sudoers-Snippet hat sich geändert. Einmalig manuell: ssh <hostname> 'cd <APP_DIR> && deploy/render-install-files.sh … && sudo install -m 440 …'`

Eine Meldung „Update verfügbar, skip (state=…)" gibt es seit dem Wartemodus
(2026-09-07) nicht mehr.

## Frontend / UI

SystemUpdateCard auf der Konfig-Seite (oberhalb der eigentlichen
Konfig-Felder, lädt asynchron — ist auch sichtbar wenn die Konfig
selbst noch nicht geladen ist):

- Zeigt installierte Version + latest bekannte
- Button **"Jetzt updaten"** falls neue Version → `POST /api/system/self-update`
- Sonst Button **"Update-Check erzwingen"** (manueller Timer-Trigger)
- Live-Anzeige während Update läuft (Poll alle 3s statt 30s)
- Warnung-Banner falls Pi noch eine rsync-Installation ist (`repo_is_git=false`)

## Sudoers-Scope

`/etc/sudoers.d/ft8-self-update` erlaubt dem in
`/etc/ft8-appliance/install.env` festgelegten App-User **NOPASSWD**:

**systemctl** (eng begrenzt auf 2 Services):
- `systemctl restart ft8-controller[.service]`
- `systemctl start ft8-controller[.service]`
- `systemctl is-active ft8-controller[.service]`
- `systemctl start ft8-self-update[.service]`
- `systemctl daemon-reload`

**install** (exakte src→dst-Pärchen, keine Wildcards):
- jede unit-Datei + die sudoers-Datei selbst

**visudo** (für Pre-Install-Validation):
- `visudo -c -f` auf repo-pfad und auf installiertem pfad

Nichts sonst. Kein `sudo rm`, kein `sudo apt`, kein `sudo systemctl
restart <beliebig>`.

**Das war bis 2026-09-28 keine Sicherheitsgrenze.** Zwei Gründe:

1. Der App-Benutzer, unter dem auch die Weboberfläche lief, hatte auf der
   Station zusätzlich `NOPASSWD: ALL`. Wer die Oberfläche übernahm, war root —
   die schmalen Regeln oben spielten daneben keine Rolle.
2. Die `install`-Regeln kopieren Dateien aus `.deploy-rendered/`, einem
   Verzeichnis, das dem App-Benutzer gehört. Wer dort schreiben kann, legt
   eine beliebige sudoers-Datei hinein; `visudo -c` prüft nur die Syntax.

Seitdem läuft der Controller unter einem eigenen **Dienstbenutzer**
(`SERVICE_USER` in `install.env`, eingerichtet mit
`deploy/dienstbenutzer-einrichten.sh`). Er hat kein sudo außer den Befehlen,
die die Oberfläche auslöst (zweiter Block im sudoers-Snippet), und er kann
weder Code noch `.deploy-rendered/` noch `install.env` ändern. Die
`install`-Regeln oben gelten nur noch für den App-Benutzer, der das
Self-Update fährt. rigctld läuft ebenfalls als Dienstbenutzer, weil seine
Argumente aus der `config.yaml` stammen.

## Signierte Releases

Seit 2026-09-28 übernimmt die Station nur Tags, die mit einem zugelassenen
Schlüssel signiert sind. Vorher checkte `self-update.sh` jeden neueren
`v*`-Tag von GitHub ungeprüft aus — wer das GitHub-Konto übernahm, spielte
Code auf die Station.

**Auf dem Rechner, der Releases baut** (einmalig, nur in diesem Repo):

```bash
git config gpg.format ssh
git config user.signingkey ~/.ssh/id_ed25519.pub
```

`scripts/release.sh` signiert dann jeden Tag (`git tag -s`). Ohne
`user.signingkey` warnt es und baut einen unsignierten Tag.

**Auf der Station** (einmalig): den öffentlichen Schlüssel in eine root-eigene
Datei außerhalb des Repos legen. Ein Schlüssel aus dem Repo würde genau das
prüfen, was er absichern soll. Am einfachsten bei der Installation:

```bash
sudo deploy/install.sh --release-key id_ed25519.pub
```

Ohne die Option warnt `install.sh` am Ende, dass Updates ungeprüft
übernommen werden. Ein Schlüssel ist bewusst nicht eingebaut — wer eigene
Releases baut, soll nicht an einem fremden Schlüssel hängen.

Die Datei (`/etc/ft8-self-update/allowed_signers`) gehört zur Sicherung:
`backup-appliance.sh` nimmt sie mit, `restore-appliance.sh` legt sie
root-eigen zurück. Eine aus der Sicherung aufgebaute Station prüft also weiter.

Das Self-Update prüft den Tag **vor** dem Wartemodus und vor dem Checkout;
ein abgelehnter Tag lässt die Station unverändert und meldet sich. Fehlt die
Datei, bleibt es beim alten Verhalten, mit Warnung im Log.

**Tag-Name im signierten Objekt (seit 2026-11-14, v0.195.0):** `git
verify-tag` prüft das Tag-Objekt, nicht den Namen, unter dem es im Repo
hängt. Wer pushen kann, konnte das signierte Objekt eines alten Releases
unter einem neuen Namen ablegen (`refs/tags/v9.9.9`): Die Station hielt die
alte Version für die neueste und nahm kein echtes Release mehr an. Das
Skript liest deshalb die Zeile `tag <name>` aus dem Objekt (`git cat-file
tag`) und bricht ab, wenn sie nicht dem Namen des Tags entspricht.

## Einmalige Migration: rsync-Pi → git-Pi

Wurde 2026-05-24 für ft8 + ft8-2 durchgeführt. Vorgehen pro Pi:

```bash
# Auf der Workstation
ssh <pi> 'ssh-keygen -t ed25519 -f ~/.ssh/ft8_deploy -N "" -C "ft8-self-update@$(hostname)"'
ssh <pi> 'cat ~/.ssh/ft8_deploy.pub'   # → github.com Repo-Settings → Deploy keys (Read-only)

ssh <pi> 'cat >> ~/.ssh/config <<EOF
Host github.com
  HostName github.com
  User git
  IdentityFile ~/.ssh/ft8_deploy
  IdentitiesOnly yes
EOF
chmod 600 ~/.ssh/config'

# Pi (Service-Stop ~30s)
ssh <pi> 'sudo systemctl stop ft8-controller
          mv ~/ft8-appliance ~/ft8-appliance.rsync-backup-$(date +%Y%m%d-%H%M%S)
          git clone git@github.com:simonsorcerer23/ft8-raspi.git ~/ft8-appliance
          # tiles aus altem Pfad retten falls vorhanden (separater Persistenz-Mountpoint)
          sudo mv /opt/ft8-appliance/tiles /var/lib/ft8-appliance/tiles || true'

# Build (Reihenfolge wichtig — cffi linkt gegen libft8.a)
ssh <pi> 'cd ~/ft8-appliance/vendor/ft8_lib && make CFLAGS="-O3 -DHAVE_STPCPY -I. -fPIC"'
ssh <pi> 'cd ~/ft8-appliance/backend && python3 -m venv .venv \
          && .venv/bin/pip install -e .[hardware] \
          && .venv/bin/python -m ft8_appliance.decode._build_ft8'

# System-Files installieren (neue generische Installationen)
ssh <pi> 'cd ~/ft8-appliance
          sudo install -d /etc/ft8-appliance
          printf "APP_USER=%q\nAPP_GROUP=%q\nAPP_HOME=%q\nAPP_DIR=%q\n" \
              "$(id -un)" "$(id -gn)" "$HOME" "$PWD" \
              | sudo tee /etc/ft8-appliance/install.env >/dev/null
          deploy/render-install-files.sh .deploy-rendered /etc/ft8-appliance/install.env
          sudo install -m 644 .deploy-rendered/systemd/ft8-controller.service    /etc/systemd/system/
          sudo install -m 644 .deploy-rendered/systemd/ft8-self-update.service   /etc/systemd/system/
          sudo install -m 644 .deploy-rendered/systemd/ft8-self-update.timer     /etc/systemd/system/
          sudo install -m 440 .deploy-rendered/sudoers.d/ft8-self-update         /etc/sudoers.d/ft8-self-update
          sudo visudo -c -f /etc/sudoers.d/ft8-self-update
          sudo systemctl daemon-reload
          sudo systemctl start ft8-controller
          sudo systemctl enable --now ft8-self-update.timer'

# Smoke-Test
ssh <pi> 'curl -s http://127.0.0.1:8000/api/system/version | jq'
```

Persistente Pfade (`/etc/ft8-appliance/config.yaml`,
`/var/lib/ft8-appliance/qso.sqlite`, `/var/lib/ft8-appliance/tiles/`)
bleiben unberührt — alles außerhalb des git-Workdirs.

## Failure-Modi & Recovery

| Symptom | Ursache | Recovery |
|---|---|---|
| ntfy 🟡 "skip (state=...)" alle 10 min | Pi macht permanent QSOs | OK by design. Update wartet auf Idle. |
| ntfy 🟡 "rolled back" | Neuer Release hat Bug | Bug fixen, neuen Tag cutten. Pi läuft weiter auf altem. |
| ntfy 🔴 "Update UND Rollback failed" | Schwerer Schaden | `ssh <pi> 'sudo systemctl status ft8-controller'` + `journalctl`, ggf. manuell git checkout + restart |
| ntfy ⚙ "sudoers hat sich geändert" | Neuer release hat erweiterten sudoers-Scope, alter erlaubt's nicht | Einmalig den im Push genannten Befehl ausführen |
| `update_in_progress=true` länger als 10 min | self-update.service hängt | `journalctl -u ft8-self-update -n 200`. TimeoutStartSec=600 würde killen. |
| `repo_is_git=false` in UI | Pi noch rsync-Installation | Migration durchführen (oben) |
| `latest_version` ändert sich nie | git fetch failed | `ssh <pi> 'cd ~/ft8-appliance && git fetch'` manuell. Letzter Fetch-Zeitpunkt steht im UI. |
| Service mehrfach pro Minute restartet, `NRestarts` wächst rapide | Echter Hang im event-loop ODER sd_notify-Heartbeat-Task stirbt | `journalctl -u ft8-controller --since "5 min ago"` nach Stack-Traces. Wenn die Heartbeat-Task selbst kaputt ist (`sd-heartbeat` Task-Name), ist's ein Code-Bug — `git checkout <bekannt-gut-Tag>` + restart |
| `systemctl status ft8-controller` = `failed`, kein Auto-Restart mehr | `StartLimitBurst=5` in 120s erreicht — systemd hat aufgegeben | `sudo systemctl reset-failed ft8-controller && sudo systemctl start ft8-controller`. Falls's gleich wieder failed: Root-Cause finden, nicht blind retry |

## Watchdog (ab v0.2.0 aktiv)

Seit v0.2.0 ist der systemd-Liveness-Watchdog wirklich wired. `ft8-
controller.service` läuft mit `Type=notify` + `NotifyAccess=main` +
`WatchdogSec=30`. Der orchestrator pingt alle 10 s per sd_notify
("WATCHDOG=1") aus einer dedizierten asyncio-Heartbeat-Task. Wenn der
event-loop hängt oder die Task stirbt, killt systemd den Prozess nach
30 s und startet via `Restart=always` neu.

### Implementierung

| Datei | Aufgabe |
|---|---|
| `backend/pyproject.toml` | `sdnotify>=0.3.2` als dep (Pure-Python, kein native dep, no-op wenn `NOTIFY_SOCKET` env nicht da) |
| `backend/ft8_appliance/runtime/orchestrator.py` | In `start()` ganz am Ende: wenn `NOTIFY_SOCKET` gesetzt → `SystemdNotifier`, READY=1, asyncio-Task `_sd_heartbeat_loop` (alle 10 s WATCHDOG=1) |
| `deploy/systemd/ft8-controller.service` | `Type=notify`, `NotifyAccess=main`, `WatchdogSec=30`, `StartLimitIntervalSec=120` + `StartLimitBurst=5` (verhindert Endlos-Restart-Loop) |

### Design-Entscheidungen

- **Kein try/except um den Heartbeat-Loop.** Wenn diese Task selbst eine
  Exception wirft oder hängt, MUSS systemd killen — genau das ist der
  Zweck eines Liveness-Watchdogs. Defensives Catching würde die Detektion
  blind machen.
- **`NOTIFY_SOCKET`-Gate auf Workstation-Seite.** Wenn die env-var nicht
  da ist (dev, Tests, manueller `uvicorn`-Start), wird weder Notifier
  noch Heartbeat-Task instantiiert. sdnotify wäre eh no-op, aber wir
  sparen uns auch den idlen Task.
- **READY=1 erst nach allen bg-tasks scheduled.** systemd wartet auf
  READY=1 bevor er "active" meldet. Vorher würde `systemctl start`
  hängen / failed melden, obwohl uvicorn schon HTTP-Requests akzeptiert.
- **`StartLimitBurst=5` in 120 s** — wenn der Watchdog ausreißt (Bug
  der bei jedem Start direkt triggert), gibt systemd nach 5 Restarts
  auf statt unendlich zu loopen. Mode-Watchdog im orchestrator + ntfy
  würden via Decode-Funkstille-Detection ankündigen.

### Was real getestet wurde (Pre-v0.2.0)

| Test | Erwartung | Resultat |
|---|---|---|
| READY=1 nach `start()` | systemd geht von "starting" → "active" | ✅ Log: `sd_notify: READY=1 (systemd liveness aktiv, WATCHDOG alle 10s)` |
| Normaler Betrieb mit Heartbeat | keine Watchdog-Kills | ✅ 90 s ohne kill auf ft8-2 |
| Stress: Heartbeat-Loop auf 120 s sleep | systemd killt nach 30 s | ✅ exakt 30 s nach READY: `Watchdog timeout (limit 30s)! Killing... SIGABRT` |
| Auto-Restart nach kill | RestartSec=5 → neuer Prozess | ✅ counter=1 nach 5 s |
| Revert + restart | wieder clean, kein kill | ✅ NRestarts=0 stabil |

### Historische Notiz (v0.1.0 → v0.1.4)

Bis v0.1.3 hatte `ft8-controller.service` `WatchdogSec=30` aus dem
Original-Repo blind übernommen, aber ohne sd_notify-Wiring im
orchestrator. Resultat: Pis liefen ab Migration ~80 min lang in einer
SIGABRT-Cascade alle ~30 s — beim Pi-Check entdeckt, in v0.1.4 erstmal
komplett entfernt (Quick-Fix), in v0.2.0 jetzt richtig implementiert.

## Monitoring / Observation

Was nach v0.2.0-Deploy zu beobachten ist (über mehrere Tage):

| Indikator | Erwartung | Wenn nicht: |
|---|---|---|
| `systemctl show ft8-controller -p NRestarts` | 0 bzw. einstellig pro Tag | Mehrfach pro Stunde = echtes Liveness-Problem |
| `journalctl -u ft8-controller \| grep -i "watchdog\|sigabrt"` | Leer im Normalbetrieb | Stack-Trace im Journal kurz vor dem kill ansehen |
| ntfy `ft8-system-*` Topics | Nur Self-Update-Pushes (🟢 / 🟡 selten) | 🔴 sind echte Probleme |
| ntfy Operator-Topics | QSO-Pushes wie üblich (Hunt-Antworten, CQ-Resends) | Stille = Pi macht nichts mehr |
| `/api/system/info` Uptime im UI | wächst monoton | Reset = Restart, einmal ok, häufig = Loop |
| pi-check.sh QSO-Counts | wächst tagsüber (Sebastian: ~100/Tag) | Stagnation → Pi tot / Band tot |

Sebastian's reguläres "Pi-Check"-Trigger-Phrase liefert das alles in
einem Rutsch — daher: bei Zweifel `ssh ft8-pi5 'bash -s' < scripts/pi-check.sh`
laufen lassen.

**Worauf besonders achten in den nächsten 24-72 h:**

1. **Erster Watchdog-False-Positive** — falls's einen gibt, wahrscheinlich
   ein QRZ-Sync-Loop oder DB-Migration die >10 s asyncio-blockierend ist
   und den Heartbeat verzögert. Lösungspfad: blocking-call in
   `asyncio.to_thread()` wrappen.
2. **NTfy-Push 🟢-Spam** — wenn Self-Update öfter als nötig fired (z.B.
   bei jedem Boot wegen `OnBootSec=2min`-Race). Sollte stumm bleiben
   bis nächste Tag-Push.
3. **Memory creep** — sdnotify selbst ist trivial, aber neue task ist
   neue task. `ssh ft8-pi5 'ps -o rss= -p $(pgrep -f uvicorn) | numfmt --to=iec --from-unit=K'`
   sollte stabil bei ~150-200 MB bleiben.

## Was Self-Update NICHT macht

- **Keine DB-Migrationen** (haben wir auch keine). Rollback ist heute
  code-only safe. Wenn migrations kommen, brauchen wir migration-aware
  Variante oder „nur vorwärts"-Politik.
- **Kein OS/apt-Update**. Manuell (`sudo apt update && sudo apt upgrade`).
- **Kein Auto-Tag**. Sebastian-Mandat: nur explizite gewollte Releases.
- **Kein Push zurück**. Deploy-Key ist Read-only — selbst wenn Pi
  kompromittiert wäre, kein Schreiben ins Repo möglich.
- **Kein npm/node auf dem Pi**. Frontend wird auf Workstation gebaut
  und als `backend/.../web/static/` ins Repo committed (per
  `release.sh`).

## Lessons learned (v0.1.0 → v0.1.4)

| # | Bug entdeckt in | Fix in | Lesson |
|---|---|---|---|
| 1 | cffi-Race in install.sh (pip vor ft8_lib) | v0.1.0 | Build-Order checken, „(already up-to-date)" lügt manchmal |
| 2 | Health-Probe overall=red baseline auf rig-losen Pis | v0.1.1 | Liveness ≠ Quality. Probe muss reine Existence-Frage stellen, nicht aggregierten Status |
| 3 | PTT-Cascade durch Restart mit physisch asserted PTT | v0.1.2 | Idle = state machine AND physical state. graceful pre-restart via API. |
| 4 | Unit-files / sudoers wurden nie synced | v0.1.2 | self-update muss vollständig sein, nicht nur Code |
| 5 | "Hochgericht" Branding im service-Unit-Description | v0.1.3 | systemd-Description ist sichtbar in `systemctl status`, mit-aufräumen |
| 6 | WatchdogSec=30 ohne sd_notify-Wiring | v0.1.4 | Copy-paste von Service-Direktiven IMMER gegen Code-Realität checken |

Half-Fix-Reflex-Lehre: Bug 6 hatte ich beim Service-Unit-Schreiben
direkt drin und niemand hat's gesehen bis zum Pi-Check. Beim
Phase-Abschluss systemd-Direktiven gegen die Realität des Codes
prüfen — sonst kostet's später eine SIGABRT-Cascade.


### `update_safe` (2026-09-07)

`/api/status` meldet `update_safe: true`, wenn ein Neustart niemanden stört: IDLE, TX_LOCKED oder der Hunting-CQ-Fallback (CQ_CALLING ohne laufendes QSO). `self-update.sh` behandelt das als idle; vorher fand der Timer bei aktivem Fallback stundenlang kein Fenster.


### Drain statt Skip (2026-09-07)

Ist die Box nicht IDLE, skippt `self-update.sh` nicht mehr bis zum nächsten Timer-Lauf, sondern ruft `POST /api/control/update-hold`. Der Orchestrator bringt das laufende QSO zu Ende, nimmt keine neuen Picks, Antworten oder CQs mehr an (`drain_for_update`) und meldet `update_safe: true`, sobald kein QSO mehr läuft und kein Burst spielt. Das Skript wartet darauf bis zu 4 Minuten und aktualisiert dann; nach dem Timeout aktualisiert es, sobald PTT aus ist. Nach dem Neustart ist der Drain automatisch weg. Anlass: Sebastian, 7.9.: „Ping-Pong abwarten, dann Update und fertig.“
