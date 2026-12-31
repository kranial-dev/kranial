"""kranial.config — Path and configuration resolution. Leaf module after timeutil."""
import getpass
from datetime import datetime
import json
import os
import sys
from pathlib import Path
from .timeutil import now_sgt, default_timezone_name, resolve_tz as _resolve_tz



def default_db_path() -> Path:
    """Fresh-install DB: generic data/kranial.sqlite under the home.
    $KRANIAL_PROJECT_DB is kept only as an adopt-existing override."""
    return Path(os.environ.get("KRANIAL_DB")
                or os.environ.get("KRANIAL_PROJECT_DB")
                or Path.home() / ".kranial" / "data" / "kranial.sqlite")



def _config_home(home=None, env=None) -> Path:
    """Home resolution: CLI --home > $KRANIAL_HOME > ~/.kranial
    (Windows: %USERPROFILE%\\.kranial)."""
    env = os.environ if env is None else env
    return Path(home) if home else Path(env.get("KRANIAL_HOME")
                                        or Path.home() / ".kranial")



def project_db_path(home, project: str) -> Path:
    """Per-project DB under <home>/data/<project>.sqlite. Project names
    are reduced to a single safe path segment."""
    if Path(project).name != project or project in ("", ".", ".."):
        raise ValueError(f"invalid project name: {project!r}")
    name = "".join(c if (c.isalnum() or c in "-_.") else "-" for c in project).strip("-_.")
    if not name:
        raise ValueError(f"invalid project name: {project!r}")
    return _config_home(home) / "data" / f"{name}.sqlite"



def _default_holder() -> str:
    try:
        return getpass.getuser()
    except Exception:
        return os.environ.get("USER") or os.environ.get("USERNAME") or "unknown"



def layout_dirs(home: Path, db: Path) -> dict[str, Path]:
    """Directories a fresh install scaffolds. The DB's parent (data/ for
    the default, or an adopted DB's own folder) is included so setup can
    create it without moving anything."""
    home = Path(home)
    shared = home / "shared"
    return {
        "home": home,
        "data": Path(db).parent,
        "shared": shared,
        "jobs": shared / "jobs",
        # Date-only path segment: system-local date at setup (the
        # default timezone setup records); not a UTC slice.
        "jobs_today": shared / "jobs" /
        datetime.now().astimezone().date().isoformat(),
        "backups": home / "backups",
        "archives": home / "archives",
    }



def load_config(home=None, env=None) -> dict:
    """<home>/config.json as a dict; {} when absent or unparseable."""
    path = _config_home(home, env) / "config.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}



def default_config(home: Path, db: Path) -> dict:
    """Generic fresh-install defaults. No project-specific paths: the DB
    is <home>/data/kranial.sqlite unless --db/env/config adopts another
    (e.g. <home>/data/kranial.sqlite via $KRANIAL_PROJECT_DB)."""
    home = Path(home)
    return {
        "version": 1,
        "home": str(home),
        "db": str(db),
        "data_dir": str(Path(db).parent),
        "shared_dir": str(home / "shared"),
        "jobs_dir": str(home / "shared" / "jobs"),
        "backup_dir": str(home / "backups"),
        "archive_dir": str(home / "archives"),
        "default_holder": _default_holder(),
        "lease_ttl_seconds": 900,
        "heartbeat_threshold_minutes": 30,
        "age_threshold_hours": 24,
        "dashboard_out": str(home / "dashboard.html"),
        "dashboard_port": 8765,
        "dashboard_host": "127.0.0.1",
        "gate": "HUMAN",
        "gatekeeper_name": "HUMAN",
        # Rendering timezone for date-only fields; storage is UTC.
        # Default: system local at setup, recorded here.
        "timezone": default_timezone_name(),
        "python_min": "3.10",
    }



def resolve_setting(name, explicit=None, env_name=None, config=None, default=None,
                    env=None, cast=None):
    """Precedence: explicit CLI arg > env var > config key > built-in default.
    Empty strings count as unset; cast failures fall through to the next source."""
    env = os.environ if env is None else env
    for value in (explicit,
                  env.get(env_name) if env_name else None,
                  (config or {}).get(name)):
        if value is None or value == "":
            continue
        if cast is not None:
            try:
                return cast(value)
            except (TypeError, ValueError):
                continue
        return value
    return default



def configured_timezone(args=None, config=None, env=None):
    """Project configured timezone: explicit env KRANIAL_TIMEZONE >
    config ``timezone`` > SGT legacy fallback."""
    if config is None and args is not None:
        config = _config_for_args(args)
    return _resolve_tz(config=config, env=env)


def _config_for_args(args) -> dict:
    return load_config(getattr(args, "home", None))



def _resolve_db(args) -> Path:
    """DB resolution: --db > $KRANIAL_DB > $KRANIAL_PROJECT_DB > config "db"
    > <home>/data/kranial.sqlite (fresh, generic)."""
    home = _config_home(getattr(args, "home", None))
    value = resolve_setting("db", explicit=getattr(args, "db", None),
                            env_name="KRANIAL_DB", config={})
    if value:
        return Path(value)
    # $KRANIAL_PROJECT_DB kept as adopt-existing override only.
    if os.environ.get("KRANIAL_PROJECT_DB"):
        return Path(os.environ["KRANIAL_PROJECT_DB"])
    value = load_config(home).get("db")
    return Path(value) if value else home / "data" / "kranial.sqlite"



def _resolve_holder(args):
    """Holder default: explicit --holder > $KRANIAL_DEFAULT_HOLDER > config
    default_holder > OS user. A resolution that lands on 'unknown' is not
    safe to checkpoint under, so fail with how to set it."""
    holder = (getattr(args, "holder", None) or "").strip()
    if holder:
        return holder
    # Facade patches (e.g. tests replacing k._default_holder) must be
    # honoured: resolve through the package namespace when available.
    _facade_default = getattr(sys.modules.get(__package__), "_default_holder", _default_holder)
    resolved = resolve_setting(
        "default_holder", env_name="KRANIAL_DEFAULT_HOLDER",
        config=_config_for_args(args), default=_facade_default())
    if not resolved or resolved == "unknown":
        raise SystemExit(
            "error: holder could not be inferred safely — pass --holder "
            "<seat>, set $KRANIAL_DEFAULT_HOLDER, or set config default_holder")
    return resolved

