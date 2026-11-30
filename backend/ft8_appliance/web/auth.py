"""API token authentication (v0.37.0, Audit 2026-05-30 SEC-C1).

The HTTP API controls a real transmitter and exposes credentials, so it
must not be open to anyone who can reach the port. We enforce a token via
an ASGI middleware:

  * Requests from **localhost** (127.0.0.1 / ::1) bypass auth entirely —
    being on the Pi already means full control (SSH), and the self-update
    script talks to the API over localhost.
  * Non-``/api`` paths (the SPA, static assets, map tiles, captive-portal
    probes) are public so the login page can load and the AP-fallback
    captive portal works.
  * Everything under ``/api`` requires the **master token** (``api_token``)
    via ``Authorization: Bearer <t>`` or ``?token=<t>`` (the query form is
    needed for ``EventSource``/SSE which cannot set headers).
  * Bis 2026-09-13 wurde zusaetzlich ein enger **action token**
    (``ntfy_action_token``) fuer die Steuerpfade akzeptiert; er steckte in
    den Aktionsknoepfen der ntfy-Meldungen. Die Knoepfe sind weg, und mit
    ihnen der Token: Das ntfy-Topic leitet sich aus dem Rufzeichen ab
    (``ft8-dk9xr``) und liegt auf einem oeffentlichen Dienst, wo jeder
    jedes Topic abonnieren kann — der Token stand also in jeder Meldung im
    Klartext. Erreichbar war er nur deshalb nicht, weil die Knopf-Adresse
    auf einen von aussen nicht aufloesbaren Hostnamen zeigte. Benutzt
    wurden die Knoepfe nie.
  * Seit 2026-09-28 gibt es zusaetzlich einen **Lese-Token**
    (``api_read_token``) fuer den Spiegel auf dk9xr.de. Er oeffnet nur die
    GET-Abrufe in ``LESE_PFADE`` — keine Konfiguration, keine Zugangsdaten,
    keine Steuerung. Vorher lag auf dem Webserver der Master-Token.
  * Ist kein ``api_token`` geladen, bleibt die API fuer alle ausser
    localhost zu (503). Bis 2026-11-14 ging dann jede Anfrage durch; der
    Start erzeugt zwar immer einen Token, aber nur, wenn die Konfiguration
    ueberhaupt geladen werden kann.
"""

from __future__ import annotations

import logging
import re
import secrets
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse

log = logging.getLogger(__name__)


_LOCALHOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1", "localhost"})

# Was der Lese-Token (``api_read_token``) oeffnet — und sonst nichts. Genau
# die Abrufe von scripts/spiegel.py fuer dk9xr.de, nur per GET. Bis
# 2026-09-28 lag dort der Master-Token, der auch Konfiguration,
# Zugangsdaten und Shutdown freigibt. Wer hier einen Pfad ergaenzt, gibt
# ihn einem Webserver frei: Nichts eintragen, was Geheimnisse liefert.
LESE_PFADE: frozenset[str] = frozenset({
    "/api/status", "/api/stats", "/api/map",
    "/api/psk/who-heard-me", "/api/psk/tagesprofil",
    "/api/qsl", "/api/qsl/stand",
})
_LESE_MUSTER = re.compile(r"^/api/qsl/\d+/bild$")


def lese_pfad(method: str, path: str) -> bool:
    return method in ("GET", "HEAD") and (path in LESE_PFADE or bool(_LESE_MUSTER.match(path)))


def generate_token() -> str:
    return secrets.token_urlsafe(24)


# Stehen oder standen im Repo bzw. als Vorgabe im Code (deploy/hostapd/ap.conf,
# ApFallbackConfig, frueher web/routes/network.py). Dieselbe Liste pflegt
# deploy/scripts/render-ap-conf.py, das ohne App-Umgebung laufen muss.
PLATZHALTER_PSK: frozenset[str] = frozenset({"changeme-please", "ft8setup1"})


def neue_hotspot_passphrase() -> str:
    # 20 Zeichen aus Buchstaben und Ziffern: abtippbar, WPA-tauglich (8..63).
    alphabet = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(20))


def _presented_token(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    if auth.startswith("Bearer "):
        return auth[7:].strip()
    qt = request.query_params.get("token")
    return qt.strip() if qt else None


def _is_localhost(request: Request) -> bool:
    client = request.client
    return bool(client and client.host in _LOCALHOSTS)


def _fremde_herkunft(request: Request) -> bool:
    """Kommt die Anfrage von einer anderen Webseite?

    Localhost braucht keinen Token. Ueber einen SSH-Tunnel (der dokumentierte
    Weg, die Oberflaeche zu testen) kommt aber auch der Browser als 127.0.0.1
    am Pi an, und mit ihm jede Seite, die in diesem Browser gerade offen ist:
    Ein bodyloser POST von dort an /api/control/cq oder /api/system/reboot
    ging bis 2026-11-14 ohne Token durch. Der Browser nennt die Herkunft
    selbst (Origin, Sec-Fetch-Site); curl und das Self-Update senden keines
    von beiden und bleiben unberuehrt.
    """
    host = request.headers.get("host", "")
    try:
        ziel = urlsplit(f"//{host}")
        if ziel.netloc != host or ziel.username is not None or ziel.hostname not in _LOCALHOSTS:
            return True
        ziel.port  # Malformed ports also disqualify the Host.
        if request.headers.get("sec-fetch-site", "").lower() == "cross-site":
            return True
        origin = request.headers.get("origin")
        if origin is None:
            return False
        herkunft = urlsplit(origin)
        return herkunft.scheme not in ("http", "https") or herkunft.netloc.lower() != host.lower()
    except ValueError:
        return True


def _eq(a: str | None, b: str | None) -> bool:
    """Constant-time compare, tolerant of None.

    Nicht-ASCII im Token: compare_digest wirft dafuer einen TypeError, und
    die Anfrage endete bis 2026-11-14 mit 500 statt 401.
    """
    if not a or not b:
        return False
    try:
        return secrets.compare_digest(a.encode("utf-8"), b.encode("utf-8"))
    except (UnicodeError, AttributeError):
        return False


async def auth_middleware(request: Request, call_next):
    path = request.url.path

    # Public: everything that is not the JSON API or the SSE streams (SPA,
    # /assets, /tiles, captive-portal probes, "/"). SSE (/sse/*) IS gated —
    # EventSource kann keine Header → Token kommt dort als ?token=.
    if not (path.startswith("/api/") or path.startswith("/sse/")):
        return await call_next(request)

    # OpenAPI docs/schema stay reachable (no secrets); avoids confusing 401s.
    if path in ("/api/docs", "/api/openapi.json"):
        return await call_next(request)

    # Localhost is trusted (on-Pi == full access; self-update lives here).
    if _is_localhost(request) and not _fremde_herkunft(request):
        return await call_next(request)

    from ..config import get_config
    try:
        cfg = get_config()
    except Exception:
        cfg = None

    master = getattr(cfg, "api_token", None) if cfg else None

    # Ohne Token bleibt die API zu. Bis 2026-11-14 ging hier jede Anfrage
    # durch ("kurzes Sicherheitsventil"): War config.yaml nicht lesbar oder
    # ungueltig, standen WLAN-Profile, Self-Update und Token-Vergabe jedem
    # im Netz offen, und systemd startete den Dienst in diesem Zustand
    # endlos neu. Vom Pi selbst (localhost, oben schon durchgelassen)
    # bleibt alles erreichbar.
    if not master:
        log.warning("auth: kein api_token geladen, %s abgewiesen", path)
        return JSONResponse(
            {"detail": "API-Token nicht geladen (Konfiguration pruefen)"},
            status_code=503,
        )

    presented = _presented_token(request)
    if _eq(presented, master):
        return await call_next(request)
    lesen = getattr(cfg, "api_read_token", None) if cfg else None
    if lesen and _eq(presented, lesen) and lese_pfad(request.method, path):
        return await call_next(request)
    return JSONResponse(status_code=401, content={"detail": "unauthorized"})
