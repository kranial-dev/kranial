"""kranial.project — Isolated project-home tooling."""
import json
import os
import subprocess
from pathlib import Path
from .db import migrate



# ---------------------------------------------------------------- project tooling
# Project isolation lives here, in tooling: `project setup` scaffolds an
# isolated project home (home + data/kranial.sqlite + workspace/),
# `project run` injects KRANIAL_HOME/KRANIAL_DB into a child process so a
# bare `kranial` inside it resolves the project DB, and `project env`
# prints those two assignments. A test/benchmark arm is just a named
# project (e.g. --name test-arm-b). Production injection stays
# seamless/bare: nothing here changes how --db / $KRANIAL_DB /
# $KRANIAL_HOME resolve outside `project`.

def _project_home_resolved(raw) -> Path:
    home = Path(raw).expanduser().resolve()
    if home == Path(home.anchor) or home.parent == home:
        raise SystemExit(f"error: refused: {home} is the filesystem root")
    default_home = (Path.home() / ".kranial").resolve()
    if home == default_home or home.is_relative_to(default_home):
        raise SystemExit(
            f"error: refused: {home} is the default (production) home "
            f"{default_home} or inside it — pick a separate project home")
    return home



def _project_db_path(home: Path) -> Path:
    return home / "data" / "kranial.sqlite"



def _project_home_ready(raw) -> Path:
    """Resolve a project home for use; refuse missing / uninitialised / prod."""
    home = _project_home_resolved(raw)
    if not home.is_dir():
        raise SystemExit(f"error: project home not found: {home} — run `kranial project setup --home {home}` first")
    db = _project_db_path(home)
    if not db.is_file():
        raise SystemExit(
            f"error: project home uninitialised: {home} has no database at {db} "
            f"— run `kranial project setup --home {home}` first")
    return home



def cmd_project_setup(args):
    home = _project_home_resolved(args.home)
    db = _project_db_path(home)
    name = (getattr(args, "name", None) or "").strip()
    if getattr(args, "name", None) is not None and not name:
        raise SystemExit("error: refused: --name must be non-empty")
    # Validate everything before any write, so a refusal leaves no partial home.
    if home.exists():
        if not home.is_dir():
            raise SystemExit(f"error: refused: {home} exists and is not a directory")
        if (home / "config.json").exists() or db.exists():
            raise SystemExit(f"error: refused: {home} is already a kranial home (db: {db})")
        if any(home.iterdir()):
            raise SystemExit(f"error: refused: {home} exists and is not empty")
    (home / "data").mkdir(parents=True, exist_ok=True)
    (home / "workspace").mkdir(parents=True, exist_ok=True)
    applied = migrate(db)
    if name:
        from .timeutil import default_timezone_name
        (home / "config.json").write_text(
            json.dumps({"project_name": name,
                        "timezone": default_timezone_name()},
                       indent=2) + "\n", encoding="utf-8")
    print(f"project setup ok: home={home} db={db} "
          f"migrated={applied if applied else 'already up to date'}"
          + (f" name={name}" if name else ""))
    print(f"created: {home}, {home / 'data'}, {home / 'workspace'}"
          + (f", {home / 'config.json'}" if name else ""))
    print(f"next: kranial project run --home {home} -- <command...>")
    print(f"next: kranial project env --home {home}  # KRANIAL_HOME / KRANIAL_DB")



def cmd_project_env(args):
    home = _project_home_ready(args.home)
    print(f"KRANIAL_HOME={home}")
    print(f"KRANIAL_DB={_project_db_path(home)}")



def cmd_project_run(args):
    home = _project_home_ready(args.home)
    command = list(args.command or [])
    if not command or command[0] != "--":
        raise SystemExit(
            f"error: usage: kranial project run --home {home} -- <command...> "
            "(command after -- is required)")
    command = command[1:]
    if not command:
        raise SystemExit(f"error: usage: kranial project run --home {home} -- <command...> (no command given)")
    child_env = dict(os.environ)
    child_env["KRANIAL_HOME"] = str(home)
    child_env["KRANIAL_DB"] = str(_project_db_path(home))
    try:
        result = subprocess.run(command, shell=False, env=child_env)
    except FileNotFoundError:
        raise SystemExit(f"error: command not found: {command[0]}") from None
    except OSError as exc:
        raise SystemExit(f"error: could not run {command[0]}: {exc}") from None
    if result.returncode:
        raise SystemExit(result.returncode)

