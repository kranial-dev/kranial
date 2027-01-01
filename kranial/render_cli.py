"""CLI entry points for Step 2-C wiring. Check/report only on tool calls;
apply only here (manual) and from lifecycle pre-claim (see lifecycle.seat_apply_pre_claim)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from .render import (RenderError, apply_seat, check_seat, diff_seat,
                     load_composition, render_seat)


def _paths(args):
    home = Path(getattr(args, "home", None) or os.environ.get("KRANIAL_HOME", "."))
    root = Path(getattr(args, "root", None) or home.parent.parent)
    return home, root


def apply_all_seats(home, db_path, root=None):
    """Setup/session-start apply: each registered seat (agent_profile rows
    with marker_target_path), target from registry marker_target_path or
    composition, registry updated via render.update_registry. Returns
    [(seat, exit_code)]. No-op when no composition exists yet."""
    import sqlite3
    from .render import apply_seat, load_composition
    home = Path(home)
    root = Path(root) if root else home.parent.parent
    comp_path = home / "composition.toml"
    if not comp_path.is_file():
        return []
    comp = load_composition(comp_path)
    results = []
    try:
        conn = sqlite3.connect(str(db_path))
        rows = conn.execute(
            "SELECT seat_id, display_name, marker_target_path FROM agent_profile").fetchall() \
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                            "AND name='agent_profile'").fetchone() else []
        conn.close()
    except sqlite3.Error:
        rows = []
    for seat_id, display_name, marker_target in rows:
        seat_key = seat_id if seat_id in comp.get("seat", {}) else display_name
        if seat_key not in comp.get("seat", {}):
            results.append((seat_id, 1))  # registered, missing composition entry = ERROR
            continue
        target = Path(marker_target) if marker_target else home / "AGENTS.md"
        results.append((seat_id, apply_seat(
            comp, seat_key, home, target, root / "kranial" / "checks.toml",
            home / "backups", packaged_dir=root, db_path=db_path,
            registry_id=seat_id)))
    return results


def cmd_render(args):
    home, root = _paths(args)
    comp = load_composition(home / "composition.toml")
    if args.render_cmd == "check":
        code = check_seat(comp, args.seat, home, root / "kranial" / "checks.toml", root)
        print(f"check {args.seat}: {'ok' if code == 0 else 'validation error' if code == 1 else 'over budget'}")
        return code
    if args.render_cmd == "diff":
        return diff_seat(comp, args.seat, home, Path(args.target), root)
    if args.render_cmd == "apply":
        return apply_seat(comp, args.seat, home, Path(args.target),
                          root / "kranial" / "checks.toml",
                          home / "backups", dry_run=bool(args.dry_run),
                          packaged_dir=root)
    rendered = render_seat(comp, args.seat, home, root)
    if getattr(args, "out", None):
        Path(args.out).write_text(rendered, encoding="utf-8", newline="\n")
    else:
        sys.stdout.write(rendered)
    return 0


def register_render(sub):
    r = sub.add_parser("render", help="file-driven seat render (check/diff/apply)")
    r_sub = r.add_subparsers(dest="render_cmd", required=True)
    for name in ("check", "diff", "apply"):
        a = r_sub.add_parser(name)
        a.set_defaults(fn=cmd_render)
        a.add_argument("--seat", required=True)
        a.add_argument("--home", default=None, help="project home (default: $KRANIAL_HOME)")
        a.add_argument("--root", default=None, help="packaged kranial root (default: <home>/../..)")
        if name == "diff":
            a.add_argument("--target", required=True)
        if name == "apply":
            a.add_argument("--target", required=True)
            a.add_argument("--dry-run", action="store_true")
    a = r_sub.add_parser("show")
    a.set_defaults(fn=cmd_render)
    a.add_argument("--seat", required=True)
    a.add_argument("--home", default=None)
    a.add_argument("--root", default=None)
    a.add_argument("--out", default=None)
