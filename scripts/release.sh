#!/usr/bin/env bash
# release.sh — cut a new tagged release of the FT8-Appliance.
#
# Aufgerufen auf der Workstation, NICHT auf dem Pi. Macht:
#   1. Sanity-Checks (version-tag noch nicht vergeben, semver vMAJOR.MINOR.PATCH,
#      keine ungepushten Commits in der aufrufenden Kopie).
#   2. Legt — wenn arbeitskopie.py vorhanden ist — vom gepushten Stand origin/main
#      eine eigene temporäre Arbeitskopie an und räumt sie beim Beenden (Erfolg
#      wie Abbruch) sofort wieder über arbeitskopie.py entfernen weg.
#   3. Test-, Typ- und Frontend-Gates + npm install & npm run build im frontend/.
#   4. _version.py, CHANGELOG.md und backend/ft8_appliance/web/static/ committen.
#   5. Über arbeitskopie.py abgeben nach origin/main pushen, Tag signieren + pushen.
#
# Der Pi holt sich den neuen Tag automatisch via
# ft8-self-update.timer innerhalb von ~10 Minuten (oder sofort via
# Konfig-UI Button).
#
# Usage:
#   ./scripts/release.sh v0.1.0
#   ./scripts/release.sh v0.1.0 --yes
#   ./scripts/release.sh v0.1.0 --dry-run

set -euo pipefail

# -----------------------------------------------------------------------------
TAG=""
DRY_RUN=0
AUTO_YES=0
for arg in "$@"; do
    case "$arg" in
        --dry-run) DRY_RUN=1 ;;
        --yes|-y) AUTO_YES=1 ;;
        -*)
            echo "usage: $0 vMAJOR.MINOR.PATCH [--dry-run] [--yes]" >&2
            exit 2
            ;;
        *)
            if [ -z "${TAG}" ]; then
                TAG="$arg"
            else
                echo "usage: $0 vMAJOR.MINOR.PATCH [--dry-run] [--yes]" >&2
                exit 2
            fi
            ;;
    esac
done

if [ -z "${TAG}" ]; then
    echo "usage: $0 vMAJOR.MINOR.PATCH [--dry-run] [--yes]" >&2
    exit 2
fi

# Semver-Format prüfen — vermeidet typos wie "0.1.0" (ohne v) oder "v0.1".
if [[ ! "${TAG}" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    echo "FATAL: '${TAG}' ist kein semver-Tag (erwarte vMAJOR.MINOR.PATCH)" >&2
    exit 2
fi

# -----------------------------------------------------------------------------
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
CALLER_REPO="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${CALLER_REPO}"

MAIN_REPO="$(git worktree list --porcelain 2>/dev/null | awk '/^worktree / {print substr($0, 10); exit}')"
if [ -z "${MAIN_REPO}" ]; then
    MAIN_REPO="${CALLER_REPO}"
fi
REPO_NAME="$(basename "${MAIN_REPO}")"
REPOS_ROOT="${ARBEITSKOPIE_REPOS:-$(dirname "${MAIN_REPO}")}"
ARBEITSKOPIE_PY="${ARBEITSKOPIE_PY:-${HOME}/Dokumente/GitHub/altec-server-setup/ops/leitstand/arbeitskopie.py}"

USE_ARBEITSKOPIE=0
if [ -f "${ARBEITSKOPIE_PY}" ]; then
    USE_ARBEITSKOPIE=1
fi

TAG_SLUG="$(printf '%s' "${TAG}" | tr '[:upper:].' '[:lower:]-')"
WT_KURZNAME="ft8-rel-${TAG_SLUG}"
WT_DIR="${REPOS_ROOT}/wt-${WT_KURZNAME}"
WT_CREATED=0
WT_ABGEGEBEN=0
ENTRY_FILE=""

step() { printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
abort() { printf '\033[1;31mFATAL: %s\033[0m\n' "$*" >&2; exit 1; }

cleanup() {
    local rc=$?
    rm -f "${ENTRY_FILE:-}" "${ENTRY_FILE:-}.x"
    if [ "${WT_CREATED}" = "1" ] && [ -d "${WT_DIR}" ]; then
        cd "${MAIN_REPO}" 2>/dev/null || cd /
        if [ "${WT_ABGEGEBEN}" != "1" ]; then
            git -C "${WT_DIR}" reset --hard --quiet origin/main 2>/dev/null || true
        fi
        git -C "${WT_DIR}" clean -fdxq 2>/dev/null || true
        if ARBEITSKOPIE_REPOS="${REPOS_ROOT}" python3 -I "${ARBEITSKOPIE_PY}" entfernen "${WT_KURZNAME}"; then
            WT_CREATED=0
        else
            echo "WARNUNG: Arbeitskopie ${WT_DIR} konnte nicht automatisch entfernt werden" >&2
            if [ "$rc" -eq 0 ]; then
                rc=1
            fi
        fi
    fi
    return "$rc"
}
trap cleanup EXIT

run() {
    if [ "${DRY_RUN}" = "1" ]; then
        printf '  [dry-run] %s\n' "$*"
    else
        # Subshell — sonst persistiert ein „cd frontend" in den nächsten
        # Aufruf und der zweite cd findet den Pfad nicht mehr.
        ( eval "$@" )
    fi
}

# -----------------------------------------------------------------------------
step "Sanity-Checks"

git -C "${MAIN_REPO}" fetch --quiet origin --tags

# Tag noch frei (lokal + remote)?
if git -C "${MAIN_REPO}" rev-parse "${TAG}" >/dev/null 2>&1 \
   || git -C "${MAIN_REPO}" ls-remote --exit-code --tags origin "refs/tags/${TAG}" >/dev/null 2>&1; then
    abort "Tag ${TAG} existiert schon — wähle einen anderen"
fi

REMOTE_HEAD="$(git -C "${MAIN_REPO}" rev-parse origin/main 2>/dev/null || echo '')"
if [ "${USE_ARBEITSKOPIE}" = "1" ]; then
    if [ -z "${REMOTE_HEAD}" ]; then
        abort "origin/main nicht gefunden"
    fi
    AHEAD_CALLER="$(git -C "${CALLER_REPO}" rev-list --count "${REMOTE_HEAD}..HEAD" 2>/dev/null || echo 0)"
    if [ "${AHEAD_CALLER}" != "0" ]; then
        abort "aktuelle Kopie hat ${AHEAD_CALLER} ungepushte(n) Commit(s) gegenüber origin/main — erst pushen / arbeitskopie.py abgeben"
    fi
    if [ "${CALLER_REPO}" != "${MAIN_REPO}" ] && [ -n "$(git -C "${CALLER_REPO}" status --porcelain)" ]; then
        abort "ungespeicherte Änderungen in Arbeitskopie ${CALLER_REPO} — erst committen und abgeben"
    fi
    if [ -n "$(git -C "${MAIN_REPO}" status --porcelain)" ]; then
        echo "  Hinweis: ungespeicherte Änderungen in Hauptkopie bleiben unberührt; Release baut vom gepushten Stand origin/main (${REMOTE_HEAD:0:7})"
    fi
    echo "  ✓ tag frei, origin/main (${REMOTE_HEAD:0:7}) bereit, Bau über arbeitskopie.py (${WT_KURZNAME})"
    if [ "${DRY_RUN}" = "1" ]; then
        echo "  [dry-run] python3 -I ${ARBEITSKOPIE_PY} anlegen ${REPO_NAME} ${WT_KURZNAME}"
        REPO="${CALLER_REPO}"
    else
        ARBEITSKOPIE_REPOS="${REPOS_ROOT}" python3 -I "${ARBEITSKOPIE_PY}" anlegen "${REPO_NAME}" "${WT_KURZNAME}"
        WT_CREATED=1
        REPO="${WT_DIR}"
    fi
else
    # Fallback ohne arbeitskopie.py: klassisch direkt auf main
    BRANCH="$(git rev-parse --abbrev-ref HEAD)"
    if [ "${BRANCH}" != "main" ]; then
        abort "nicht auf main (aktuell: ${BRANCH}) — release nur von main"
    fi
    if [ -n "$(git status --porcelain)" ]; then
        abort "working tree nicht clean — committe / stash erst"
    fi
    LOCAL_HEAD="$(git rev-parse HEAD)"
    if [ -n "${REMOTE_HEAD}" ] && [ "${LOCAL_HEAD}" != "${REMOTE_HEAD}" ]; then
        abort "local main weicht von origin/main ab — rebase/push erst"
    fi
    echo "  ✓ on main, clean, tag frei, upstream sync"
    REPO="${CALLER_REPO}"
fi

cd "${REPO}"

if [ -x "${REPO}/backend/.venv/bin/python" ]; then
    FT8_PYTHON="${REPO}/backend/.venv/bin/python"
elif [ -x "${MAIN_REPO}/backend/.venv/bin/python" ]; then
    FT8_PYTHON="${MAIN_REPO}/backend/.venv/bin/python"
else
    abort "kein backend/.venv/bin/python gefunden (weder in ${REPO} noch in ${MAIN_REPO})"
fi
export FT8_PYTHON
export PYTHONPATH="${REPO}/backend${PYTHONPATH:+:${PYTHONPATH}}"

if [ "${DRY_RUN}" = "0" ] && [ -f "${REPO}/vendor/ft8_lib/Makefile" ] \
   && ! compgen -G "${REPO}/backend/ft8_appliance/decode/_ft8_native*.so" >/dev/null; then
    step "Native FT8-Extension in Arbeitskopie bauen"
    run "make -C vendor/ft8_lib CFLAGS='-O3 -DHAVE_STPCPY -I. -fPIC'"
    run "\"${FT8_PYTHON}\" -m ft8_appliance.decode._build_ft8"
fi

# -----------------------------------------------------------------------------
step "Test-Gate (die komplette Suite)"
# Bis 2026-09-14 lief hier NICHTS: release.sh prüfte Typen und Frontend-API,
# aber nie die Tests. Genau so ging v0.152.1 mit einem roten Test raus — ein
# Test, der die Startstellen eines Loops zählte und nach dem Hinzufügen der
# zweiten fehlschlug. Aufgefallen ist es erst beim nächsten Lauf von Hand.
# Siebzig Sekunden sind billiger als ein Release, dem niemand mehr traut.
# faulthandler_timeout: bleibt ein Test haengen (10.10.2026, liegen gelassene
# DB-Verbindungen), stehen nach fuenf Minuten die Stacks aller Threads da.
run "cd backend && \"${FT8_PYTHON}\" -m pytest tests/ -q -p no:cacheprovider -o faulthandler_timeout=300"

# -----------------------------------------------------------------------------
step "Typ-Gate (Crash-Bugklasse: attr-defined/call-arg/…)"
# Blockt das Release wenn ein NEUER mypy-Crash-Bugklasse-Treffer dazukam
# (z.B. Aufruf einer nicht-existenten Methode wie das ntfy.push-Debakel).
# Baseline-Ratchet — Altbestand wird toleriert, Neues nicht.
run "./scripts/typecheck.sh"

step "Frontend-Gate (kein rohes fetch/EventSource am Auth-Layer vorbei)"
# Faengt Panels die per rohem fetch() den Token-Header umgehen → 401 → leer
# (Live-Konversation/Solar/Map-Debakel nach der Auth-Einfuehrung).
run "./scripts/check_frontend_api.sh"

step "Frontend bauen"

if [ ! -d "frontend" ]; then
    abort "kein frontend/-Verzeichnis"
fi

if ! command -v npm >/dev/null; then
    abort "npm nicht installiert — release läuft NUR auf der Workstation, nicht auf dem Pi"
fi

run "cd frontend && npm install --prefer-offline --no-audit --no-fund"
# vite.config schreibt direkt nach ../backend/ft8_appliance/web/static/
# (emptyOutDir=true räumt vorher auf), also kein Copy-Step danach nötig.
run "cd frontend && npm run build"

STATIC_DIR="backend/ft8_appliance/web/static"
if [ "${DRY_RUN}" = "0" ]; then
    if [ ! -f "${STATIC_DIR}/index.html" ]; then
        abort "Build hat ${STATIC_DIR}/index.html nicht produziert"
    fi
    echo "  ✓ Build: $(find "${STATIC_DIR}" -type f | wc -l) Dateien in ${STATIC_DIR}/"
fi

# -----------------------------------------------------------------------------
step "VERSION-File aktualisieren"
VERSION_FILE="backend/ft8_appliance/_version.py"
if [ "${DRY_RUN}" = "0" ]; then
    cat > "${VERSION_FILE}" <<EOF
# Auto-generiert von scripts/release.sh — NICHT manuell editieren.
__version__ = "${TAG#v}"
__tag__ = "${TAG}"
EOF
fi
echo "  ✓ ${VERSION_FILE} → ${TAG}"

# -----------------------------------------------------------------------------
step "Changelog"

# Eintrag aus den Commit-Subjects seit dem letzten Tag bauen (HEAD ist hier
# noch der letzte Feature-Commit; der release-Build-Commit kommt danach).
LAST_TAG="$(git tag -l 'v*' --sort=-v:refname | sed -n '1p')"
ENTRY_FILE="$(mktemp)"
{
    echo "## ${TAG} — $(date +%F)"
    BEREICH=(HEAD)
    [ -z "$LAST_TAG" ] || BEREICH=("${LAST_TAG}..HEAD")
    git log --no-merges --pretty='%s' "${BEREICH[@]}" \
        | sed -E '/^(release: build for|Auto-generiert|Merge |Co-Authored-By)/d; s/^/- /'
    echo
} > "${ENTRY_FILE}"
echo "  Eintrag für ${TAG} (seit ${LAST_TAG:-Anfang}):"
sed 's/^/    /' "${ENTRY_FILE}"

if [ "${DRY_RUN}" = "1" ]; then
    echo "  [dry-run] würde CHANGELOG.md aktualisieren"
else
    # Neuen Block nach dem Intro (vor dem ersten "## ") einfügen.
    if [ -f CHANGELOG.md ] && grep -q '^## ' CHANGELOG.md; then
        awk -v ef="${ENTRY_FILE}" '
            !ins && /^## / { while ((getline l < ef) > 0) print l; ins=1 }
            { print }
        ' CHANGELOG.md > "${ENTRY_FILE}.x" && mv "${ENTRY_FILE}.x" CHANGELOG.md
    else
        cat "${ENTRY_FILE}" >> CHANGELOG.md
    fi
    echo "  ✓ CHANGELOG.md aktualisiert"
fi

# -----------------------------------------------------------------------------
step "Commit (wenn Änderungen)"

# Stage exakt die release-relevanten Pfade
run "git add ${STATIC_DIR} ${VERSION_FILE} CHANGELOG.md"

if [ "${DRY_RUN}" = "0" ] && [ -z "$(git diff --cached --name-only)" ]; then
    echo "  (keine Änderungen — Frontend-Build war identisch)"
else
    run "git commit -m 'release: build for ${TAG}' -m 'Auto-generiert von scripts/release.sh'"
    echo "  ✓ release-commit erstellt"
fi

# -----------------------------------------------------------------------------
step "Tag + Push"

tag_release() {
    # Annotation = der Changelog-Eintrag (echte Änderungen statt "Release X").
    # Signiert, wenn ein Signaturschluessel eingerichtet ist (git config
    # user.signingkey, bei SSH-Schluesseln gpg.format=ssh). Die Station prueft
    # seit 2026-09-28 jeden Tag vor dem Update gegen ihre allowed_signers; ein
    # unsignierter Tag wird dort abgelehnt.
    if [ -n "$(git config --get user.signingkey || true)" ]; then
        run "git tag -s ${TAG} -F ${ENTRY_FILE}"
    else
        echo "WARNUNG: kein user.signingkey — Tag ${TAG} wird NICHT signiert"
        run "git tag -a ${TAG} -F ${ENTRY_FILE}"
    fi
}

publish_github_release() {
    if command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
        if gh release create "${TAG}" --title "${TAG}" --notes-file "${ENTRY_FILE}" >/dev/null 2>&1; then
            echo "  ✓ GitHub-Release ${TAG} erstellt"
        else
            echo "  (GitHub-Release ${TAG} nicht erstellt — evtl. existiert es schon)"
        fi
    else
        echo "  (gh nicht verfügbar/authed → kein GitHub-Release; Tag-Annotation reicht)"
    fi
}

if [ "${DRY_RUN}" = "0" ]; then
    if [ "${AUTO_YES}" = "1" ]; then
        CONFIRM="y"
    else
        echo
        echo "Release-Build ${TAG} bereit. Abgeben, Tag ${TAG} setzen & pushen? [y/N]"
        read -r CONFIRM || CONFIRM="n"
    fi
    if [ "${CONFIRM}" = "y" ] || [ "${CONFIRM}" = "Y" ]; then
        if [ "${USE_ARBEITSKOPIE}" = "1" ]; then
            ARBEITSKOPIE_REPOS="${REPOS_ROOT}" python3 -I "${ARBEITSKOPIE_PY}" abgeben "${WT_KURZNAME}"
            WT_ABGEGEBEN=1
            tag_release
            git push origin "${TAG}"
            git -C "${MAIN_REPO}" fetch --quiet origin --tags
        else
            tag_release
            git push origin main
            git push origin "${TAG}"
        fi
        echo "  ✓ pushed origin/main + ${TAG}"
        publish_github_release
    else
        if [ "${USE_ARBEITSKOPIE}" = "1" ]; then
            echo "  → Abgebrochen, nichts gepusht; temporäre Arbeitskopie wird entfernt."
            exit 0
        else
            tag_release
            echo "  → Tag bleibt lokal. Push später mit: git push origin main && git push origin ${TAG}"
        fi
    fi
else
    tag_release
    if [ "${USE_ARBEITSKOPIE}" = "1" ]; then
        echo "  [dry-run] python3 -I ${ARBEITSKOPIE_PY} abgeben ${WT_KURZNAME}"
        echo "  [dry-run] git push origin ${TAG}"
        echo "  [dry-run] python3 -I ${ARBEITSKOPIE_PY} entfernen ${WT_KURZNAME}"
    else
        echo "  [dry-run] würde 'git push origin main' + 'git push origin ${TAG}' machen"
    fi
fi

echo
echo "------------------------------------------------------------"
echo "  Release ${TAG} fertig."
echo "  Pis holen sich's via Self-Update-Timer (max ~10min)"
echo "  oder sofort: Konfig-Seite → 'Jetzt updaten'."
echo "------------------------------------------------------------"
