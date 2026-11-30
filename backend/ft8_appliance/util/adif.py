"""Map the appliance mode names to the ADIF mode and submode fields."""
from collections.abc import Callable


def adif_mode(mode: str, field: Callable[[str, str], str], *, uppercase: bool = False) -> str:
    tag = "MODE" if uppercase else "mode"
    if mode.upper() != "FT4":
        return field(tag, mode)
    submode_tag = "SUBMODE" if uppercase else "submode"
    return field(tag, "MFSK") + field(submode_tag, "FT4")


def station_mode(mode: str | None, submode: str | None) -> str:
    """Read both legacy FT4 and current ADIF mode/submode records."""
    name = (mode or "").upper()
    if name == "MFSK" and (submode or "").upper() == "FT4":
        return "FT4"
    return name
