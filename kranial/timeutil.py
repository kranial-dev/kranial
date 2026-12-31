"""kranial.timeutil — Time helpers. Leaf module.

Storage is canonical UTC with an explicit offset (``+00:00``); rendering
(date-only fields, human display) uses the project configured timezone.
The configured timezone comes from ``KRANIAL_TIMEZONE`` > config
``timezone`` > SGT (legacy fallback: SGT was the only timezone ever
written, so naive legacy values are read as SGT). ``SGT`` / ``now_sgt``
are kept as back-compat aliases: ``now_sgt()`` now returns the current
time in canonical UTC, and ``_fmt_iso`` stores UTC.
"""
import os
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover - zoneinfo is stdlib on 3.9+
    ZoneInfo = None

SGT = timezone(timedelta(hours=8))
UTC = timezone.utc


def _parse_offset(name):
    """'+08:00' / '-05:00' / '+0800' / 'Z' -> fixed-offset tzinfo."""
    n = name.strip()
    if n in ("Z", "UTC", "Etc/UTC"):
        return UTC
    sign = 1
    if n[:1] in "+-":
        sign = -1 if n[0] == "-" else 1
        n = n[1:]
    digits = n.replace(":", "")
    if not digits.isdigit() or len(digits) not in (2, 4):
        raise ValueError(f"invalid timezone offset: {name!r}")
    hours = int(digits[:2])
    minutes = int(digits[2:] or 0)
    if hours > 23 or minutes > 59:
        raise ValueError(f"invalid timezone offset: {name!r}")
    return timezone(sign * timedelta(hours=hours, minutes=minutes))


def tzinfo_for(name):
    """Resolve a configured timezone name to tzinfo.

    Accepts IANA names (``Asia/Singapore``), ``UTC``/``Z``, fixed
    offsets (``+08:00``), and ``SGT``. Raises ValueError when unknown.
    """
    if not name or not str(name).strip():
        raise ValueError("empty timezone")
    name = str(name).strip()
    if name == "SGT":
        return SGT
    if ZoneInfo is not None:
        try:
            return ZoneInfo(name)
        except Exception:
            pass
    return _parse_offset(name)


def default_timezone_name():
    """System-local timezone as a config value: IANA name when it can be
    resolved cheaply, else the local fixed offset (e.g. '+08:00')."""
    try:
        local = datetime.now().astimezone()
        if ZoneInfo is not None:
            key = getattr(local.tzinfo, "key", None)
            if key:
                return key
    except Exception:
        pass
    off = datetime.now().astimezone().utcoffset() or timedelta(0)
    total = int(off.total_seconds())
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    return f"{sign}{total // 3600:02d}:{(total % 3600) // 60:02d}"


def resolve_tz(config=None, env=None, explicit=None):
    """Configured timezone: explicit > $KRANIAL_TIMEZONE > config
    ``timezone`` > SGT (legacy fallback). Invalid values raise ValueError
    naming the offending value."""
    env = os.environ if env is None else env
    for value in (explicit, env.get("KRANIAL_TIMEZONE"),
                  (config or {}).get("timezone")):
        if value:
            try:
                return tzinfo_for(value)
            except ValueError:
                raise ValueError(
                    f"invalid configured timezone {value!r} "
                    "(expected an IANA name like 'Asia/Singapore', 'UTC', "
                    "or a fixed offset like '+08:00')") from None
    return SGT


def configured_tz_name(config=None, env=None, explicit=None):
    """The configured timezone as a display name (for error messages)."""
    env = os.environ if env is None else env
    for value in (explicit, env.get("KRANIAL_TIMEZONE"),
                  (config or {}).get("timezone")):
        if value:
            return str(value)
    return "SGT (+08:00)"


def now_utc_dt() -> datetime:
    return datetime.now(UTC)


def now_utc() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def now_sgt() -> str:
    """Back-compat alias: current time in canonical UTC storage form."""
    return now_utc()


def fmt_iso(dt) -> str:
    """Canonical storage form: aware UTC with explicit offset."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SGT)
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def _fmt_iso(dt) -> str:
    return fmt_iso(dt)


def fmt_in(dt, tz) -> str:
    """Render an aware datetime in ``tz`` (display/date derivation only;
    never store this). Naive input is assumed in ``tz``."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(tz).isoformat(timespec="seconds")


def today_in(tz) -> str:
    """YYYY-MM-DD of now, in ``tz`` (date-only fields)."""
    return datetime.now(tz).date().isoformat()


def parse_at(value, *, tz=None, label="--at"):
    """Parse a model/supplied ISO timestamp deterministically.

    Naive values are interpreted in the configured timezone ``tz``
    (SGT fallback when unconfigured). Aware values whose offset disagrees
    with ``tz`` at that instant are rejected — a model-supplied offset
    that disagrees with the configured timezone is never silently
    trusted. Returns an aware datetime.
    """
    if tz is None:
        tz = resolve_tz()
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        raise SystemExit(f"error: {label} is not ISO: {value!r}") from None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tz)
    if dt.astimezone(tz).utcoffset() != dt.utcoffset():
        raise SystemExit(
            f"error: {label} {value!r} offset {dt.utcoffset()} disagrees "
            f"with the configured timezone ({configured_tz_name() if tz is SGT else tz})")
    return dt


def parse_iso(value, *, tz=None):
    """Parse a stored ISO timestamp. Aware values keep their offset;
    naive values are assumed in the configured timezone (SGT fallback).
    Returns None on failure/empty."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        return dt
    return dt.replace(tzinfo=tz if tz is not None else resolve_tz())
