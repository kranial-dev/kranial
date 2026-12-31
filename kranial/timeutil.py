"""kranial.timeutil — Time helpers (SGT clock). Leaf module."""
from datetime import datetime, timedelta, timezone

SGT = timezone(timedelta(hours=8))



def now_sgt() -> str:
    return datetime.now(SGT).isoformat(timespec="seconds")



def _fmt_iso(dt):
    return dt.astimezone(SGT).isoformat(timespec="seconds")

