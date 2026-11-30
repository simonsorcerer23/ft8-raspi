"""Shared ADIF field encoders and mode mapping."""
from collections.abc import Callable
from unicodedata import combining, normalize


def adi_field(name: str, value: object, *, utf8: bool = False) -> str:
    """Encode an ADI field. UTF-8 is only for provider-specific fields."""
    if value is None or value == "":
        return ""
    text = str(value)
    if not utf8:
        text = "".join(
            char if " " <= char <= "~" else " " if char.isspace() else "?"
            for char in normalize("NFKD", text) if not combining(char)
        )
    return f"<{name}:{len(text.encode('utf-8'))}>{text}" if text else ""


def mode_fields(mode: str) -> dict[str, str]:
    if mode.upper() == "FT4":
        return {"MODE": "MFSK", "SUBMODE": "FT4"}
    return {"MODE": mode}


def adif_mode(mode: str, field: Callable[[str, str], str], *, uppercase: bool = False) -> str:
    return "".join(field(name if uppercase else name.lower(), value)
                   for name, value in mode_fields(mode).items())


def station_mode(mode: str | None, submode: str | None) -> str:
    """Read both legacy FT4 and current ADIF mode/submode records."""
    name = (mode or "").upper()
    if name == "MFSK" and (submode or "").upper() == "FT4":
        return "FT4"
    return name
