"""Eastern publication time, including on hosts without a system IANA database."""

from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def new_york() -> ZoneInfo:
    key = "America/New_York"
    try:
        return ZoneInfo(key)
    except ZoneInfoNotFoundError:
        path = Path(__file__).with_name("tzdata_fallback") / "New_York"
        with path.open("rb") as stream:
            return ZoneInfo.from_file(stream, key=key)
