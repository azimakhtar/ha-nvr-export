"""Turns what a person types ("18:05", "yesterday 18:05", "11/12 18:05",
"2026-12-11 18:05:30") into an exact UK-local start time, and "5m" / "90s" /
"1h30m" / "10" (minutes) into a duration."""
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo


class TimeError(ValueError):
    pass


_DUR = re.compile(r"^\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m(?:in)?s?)?\s*(?:(\d+)\s*s(?:ec)?s?)?\s*$", re.I)


def parse_duration(text) -> timedelta:
    """'5m', '90s', '1h30m', '2 min', or a bare number of minutes."""
    if isinstance(text, (int, float)):
        return timedelta(minutes=float(text))
    s = str(text).strip().lower()
    if not s:
        raise TimeError("No duration given")
    if re.fullmatch(r"\d+(\.\d+)?", s):
        return timedelta(minutes=float(s))
    m = _DUR.match(s)
    if not m or not any(m.groups()):
        raise TimeError(f"Can't read the duration {text!r}: use e.g. 5m, 90s or 1h30m")
    h, mi, se = (int(g) if g else 0 for g in m.groups())
    return timedelta(hours=h, minutes=mi, seconds=se)


def _clock(s: str):
    m = re.fullmatch(r"(\d{1,2})[:.](\d{2})(?:[:.](\d{2}))?\s*(am|pm)?", s.strip(), re.I)
    if not m:
        return None
    h, mi, se, ap = int(m[1]), int(m[2]), int(m[3] or 0), (m[4] or "").lower()
    if ap == "pm" and h < 12:
        h += 12
    if ap == "am" and h == 12:
        h = 0
    if h > 23 or mi > 59 or se > 59:
        return None
    return h, mi, se


def parse_start(text: str, tz: str = "Europe/London", now: datetime | None = None) -> datetime:
    """Returns an aware datetime in `tz`. A bare time that is still in the
    future today means yesterday."""
    zone = ZoneInfo(tz)
    now = (now or datetime.now(zone)).astimezone(zone)
    s = re.sub(r"^(\d{4}-\d{2}-\d{2})t", r"\1 ", str(text or "").strip().lower())
    s = re.sub(r"\s+", " ", s).removesuffix(" uk").strip()
    if not s:
        raise TimeError("No start time given")

    day = None
    explicit_day = True
    for word, delta in (("today", 0), ("yesterday", 1)):
        if s.startswith(word):
            day = now.date() - timedelta(days=delta)
            s = s[len(word):].strip(" ,at")
            break
    if day is None:
        explicit_day = False
        # 2026-12-11 18:05[:30]
        m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})[ ,]+(.+)$", s)
        if m:
            day, s, explicit_day = date(int(m[1]), int(m[2]), int(m[3])), m[4], True
        else:
            # 11/12/2026 18:05  or  11/12 18:05  (UK order: day/month)
            m = re.match(r"^(\d{1,2})[/.-](\d{1,2})(?:[/.-](\d{2,4}))?[ ,]+(.+)$", s)
            if m:
                y = int(m[3]) if m[3] else now.year
                y += 2000 if y < 100 else 0
                try:
                    day = date(y, int(m[2]), int(m[1]))
                except ValueError:
                    raise TimeError(f"{text!r} isn't a real date (day/month order)")
                if not m[3] and day > now.date():
                    day = day.replace(year=y - 1)
                s, explicit_day = m[4], True
    hms = _clock(s)
    if not hms:
        raise TimeError(f"Can't read the time {text!r}: use e.g. 18:05, yesterday 18:05, 11/12 18:05 or 2026-12-11 18:05")
    day = day or now.date()
    start = datetime(day.year, day.month, day.day, *hms, tzinfo=zone)
    if not explicit_day and start > now:
        start -= timedelta(days=1)
    if start > now:
        raise TimeError(f"{start:%a %d %b %H:%M} is in the future")
    return start


def parse_end(text, start: datetime, tz: str = "Europe/London") -> datetime:
    """End time. A bare clock time ('18:12', '18:12:30') is on the start's day
    (or the next day if that would be before the start); anything with a day
    in it is read like a start time."""
    s = str(text or "").strip().lower().removesuffix(" uk").strip()
    hms = _clock(s)
    if hms:
        start = start.astimezone(ZoneInfo(tz))
        end = start.replace(hour=hms[0], minute=hms[1], second=hms[2], microsecond=0)
        if end <= start:
            end += timedelta(days=1)
        return end
    return parse_start(text, tz)
