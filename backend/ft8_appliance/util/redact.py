"""Secrets aus Freitext entfernen, bevor er geloggt oder gepusht wird.

Hintergrund (2026-07-30): QRZ und ClubLog erwarten ihre Credentials als
GET-Query-Parameter — bei ClubLog ``?api=<key>``, bei QRZ
``?username=..&password=..``. httpx schreibt bei ``raise_for_status()``
die VOLLSTAENDIGE URL inklusive Query-String in die Exception-Message.
Diese Message landete als Preflight-``detail`` in einer ntfy-Push, und
ntfy-Topics sind oeffentlich und unauthentifiziert. Ein falscher oder
abgelaufener Key (ClubLog antwortet dann mit HTTP 403) hat den Key also
genau im Fehlerfall veroeffentlicht.

Die eigentliche Abhilfe ist, solche Exceptions gar nicht erst
weiterzureichen. Diese Funktion ist die zweite Verteidigungslinie fuer
alles, was doch als Fremdtext (Server-Body, Exception-repr) durchkommt.
"""

from __future__ import annotations

import re

# Query-Parameter, deren Wert ein Geheimnis ist. Bewusst als Ganzwort
# verankert (\b...=), damit "api" nicht in "rapid=" trifft.
_SECRET_PARAMS = (
    "api",
    "api_key",
    "apikey",
    "key",
    "password",
    "passwd",
    "pw",
    "token",
    "secret",
)

_SECRET_RE = re.compile(
    r"\b(" + "|".join(_SECRET_PARAMS) + r")=([^&\s'\"<>]+)",
    re.IGNORECASE,
)


# Einzelbuchstaben und "id" sind nur auf diesen API-URLs Zugangsdaten.
_HAMQTH_URL_RE = re.compile(r"https?://(?:www[.])?hamqth[.]com/xml[.]php\?[^\s'\"<>]+", re.I)
_QRZ_URL_RE = re.compile(r"https?://xmldata[.]qrz[.]com/[^\s'\"<>?]*\?[^\s'\"<>]+", re.I)
_HAMQTH_PARAM_RE = re.compile(r"([?&](?:p|id)=)[^&]+", re.I)
_QRZ_PARAM_RE = re.compile(r"([?&]s=)[^&]+", re.I)


def redact_secrets(text: str) -> str:
    """Werte bekannter Secret-Query-Parameter durch ``***`` ersetzen.

    Der Parametername bleibt stehen — fuer die Fehlersuche ist relevant,
    *dass* ein Key mitgeschickt wurde, nicht welcher.
    """
    text = _HAMQTH_URL_RE.sub(lambda m: _HAMQTH_PARAM_RE.sub(r"\1***", m[0]), text)
    text = _QRZ_URL_RE.sub(lambda m: _QRZ_PARAM_RE.sub(r"\1***", m[0]), text)
    return _SECRET_RE.sub(r"\1=***", text)
