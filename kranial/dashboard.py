"""kranial.dashboard — Dashboard, metrics, sweep, and guide rendering/serving."""
import hashlib
import html
import json
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from .timeutil import SGT, _fmt_iso, now_utc_dt, parse_at, parse_iso
from .config import _config_for_args, _config_home, _resolve_db, resolve_setting
from .db import MIGRATIONS, _has_table, _ro_conn, _ro_conn_ctx, _sha256_file, _table_counts, db_conn, user_version
from .detect import LAYER_NAMES, _human_bytes



def _parse_iso(value):
    """Parse an ISO timestamp; naive values are assumed in the configured
    timezone (KRANIAL_TIMEZONE > config > SGT legacy fallback, the only
    timezone ever written before canonical UTC storage). None on failure."""
    return parse_iso(value)



def _age_str(now: datetime, then: datetime) -> str:
    seconds = max(0, int((now - then).total_seconds()))
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60}s"
    if seconds < 86400:
        return f"{seconds // 3600}h {(seconds % 3600) // 60}m"
    return f"{seconds // 86400}d {(seconds % 86400) // 3600}h"



def _dashboard_data(db: Path, limit: int = 20, heartbeat_threshold_minutes: int = 30,
                    age_threshold_hours: int = 24, now_iso: str | None = None) -> dict:
    now_dt = parse_iso(now_iso) if now_iso else now_utc_dt()
    now = _fmt_iso(now_dt)
    with _ro_conn_ctx(db) as conn:
        version = user_version(conn)
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        pending = [v for v, _ in MIGRATIONS if v > version]
        counts = _table_counts(conn)

        def grouped(sql):
            return [{"key": r[0], "count": r[1]} for r in conn.execute(sql)]

        tickets = {"by_status": [], "by_assignee": [], "recent": []}
        if _has_table(conn, "ticket"):
            tickets["by_status"] = grouped(
                "SELECT status, COUNT(*) FROM ticket GROUP BY status ORDER BY 2 DESC, 1")
            tickets["by_assignee"] = grouped(
                "SELECT assignee, COUNT(*) FROM ticket GROUP BY assignee ORDER BY 2 DESC, 1")
            tickets["recent"] = [dict(r) for r in conn.execute(
                "SELECT id, created_date, assignee, attempt, status, gate, summary"
                " FROM ticket ORDER BY rowid DESC LIMIT ?", (limit,))]

        leases = {"active": [], "expired_active": 0, "recent": []}
        if _has_table(conn, "lease"):
            active = [dict(r) for r in conn.execute(
                "SELECT * FROM lease WHERE released_at IS NULL ORDER BY rowid DESC")]
            leases["active"] = active
            leases["expired_active"] = sum(
                1 for r in active if r["expires_at"] and r["expires_at"] <= now)
            leases["recent"] = [dict(r) for r in conn.execute(
                "SELECT * FROM lease ORDER BY rowid DESC LIMIT ?", (limit,))]

        checkpoints = []
        if _has_table(conn, "checkpoint"):
            for r in conn.execute(
                    "SELECT * FROM checkpoint WHERE id IN"
                    " (SELECT MAX(id) FROM checkpoint GROUP BY ticket_id)"
                    " ORDER BY id DESC LIMIT ?", (limit,)):
                row = dict(r)
                row["sha256_ok"] = hashlib.sha256(
                    row["state_json"].encode("utf-8")).hexdigest() == row["state_sha256"]
                checkpoints.append(row)

        gates = {"by_gate_outcome": [], "recent": []}
        if _has_table(conn, "ticket_gate"):
            gates["by_gate_outcome"] = [
                {"gate": r[0], "outcome": r[1], "count": r[2]} for r in conn.execute(
                    "SELECT gate, outcome, COUNT(*) FROM ticket_gate"
                    " GROUP BY gate, outcome ORDER BY 3 DESC, 1, 2")]
            gates["recent"] = [dict(r) for r in conn.execute(
                "SELECT ticket_id, gate, inspector, outcome, at, verbatim,"
                " decision_md_anchor FROM ticket_gate ORDER BY id DESC LIMIT ?",
                (limit,))]

        # ---- v2: stalled / agents / stack (all read-only, thresholds configurable)
        # Stalled rules (each ticket may carry several reasons):
        #   1. active lease expired (expires_at <= now)
        #   2. heartbeat age > heartbeat_threshold_minutes (default 30m)
        #   3. OPEN/BLOCKED ticket created > age_threshold_hours ago
        #      (created_date is date-only, taken as 00:00 SGT that day)
        #   4. active lease (claimed) but no checkpoint rows for the ticket
        stalled = []
        if _has_table(conn, "ticket") and _has_table(conn, "lease"):
            by_ticket: dict[str, list[str]] = {}
            age_cutoff = now_dt - timedelta(hours=age_threshold_hours)
            hb_cutoff = now_dt - timedelta(minutes=heartbeat_threshold_minutes)
            for t in conn.execute(
                    "SELECT id, status, created_date, assignee FROM ticket"
                    " WHERE status IN ('OPEN', 'BLOCKED')"):
                created = _parse_iso(t["created_date"])
                if created and created < age_cutoff:
                    by_ticket.setdefault(t["id"], []).append(
                        f"OPEN/BLOCKED age {_age_str(now_dt, created)}"
                        f" > {age_threshold_hours}h (created {t['created_date']})")
            for lease in conn.execute(
                    "SELECT * FROM lease WHERE released_at IS NULL"):
                reasons = []
                exp, hb = _parse_iso(lease["expires_at"]), _parse_iso(lease["heartbeat_at"])
                if exp and exp <= now_dt:
                    reasons.append(f"lease expired {_age_str(now_dt, exp)} ago"
                                   f" (expires {lease['expires_at']})")
                if hb and hb < hb_cutoff:
                    reasons.append(f"heartbeat age {_age_str(now_dt, hb)}"
                                   f" > {heartbeat_threshold_minutes}m")
                if not conn.execute(
                        "SELECT 1 FROM checkpoint WHERE ticket_id = ? LIMIT 1",
                        (lease["ticket_id"],)).fetchone():
                    reasons.append("claimed, no checkpoint")
                if reasons:
                    by_ticket.setdefault(lease["ticket_id"], []).extend(
                        [f"{r} (holder {lease['holder']})" for r in reasons])
            stalled = [{"ticket_id": tid, "reasons": reasons}
                       for tid, reasons in sorted(by_ticket.items())]

        agents = []
        if _has_table(conn, "agent_profile"):
            for prof in conn.execute(
                    "SELECT * FROM agent_profile ORDER BY seat_id"):
                lease = conn.execute(
                    "SELECT * FROM lease WHERE released_at IS NULL"
                    " AND (holder = ? OR holder = ?) ORDER BY id DESC LIMIT 1",
                    (prof["seat_id"], prof["display_name"])).fetchone() \
                    if _has_table(conn, "lease") else None
                latest_cp = None
                if lease and _has_table(conn, "checkpoint"):
                    cp = conn.execute(
                        "SELECT * FROM checkpoint WHERE ticket_id = ?"
                        " ORDER BY seq DESC LIMIT 1", (lease["ticket_id"],)).fetchone()
                    if cp:
                        latest_cp = dict(cp)
                        latest_cp["sha256_ok"] = hashlib.sha256(
                            cp["state_json"].encode("utf-8")).hexdigest() \
                            == cp["state_sha256"]
                agents.append({"profile": dict(prof),
                               "active_lease": dict(lease) if lease else None,
                               "latest_checkpoint": latest_cp})

        stack_latest = None
        if _has_table(conn, "stack_snapshot"):
            row = conn.execute(
                "SELECT * FROM stack_snapshot ORDER BY id DESC LIMIT 1").fetchone()
            if row:
                stack_latest = dict(row)
                captured = _parse_iso(row["captured_at"])
                stack_latest["captured_age"] = (
                    _age_str(now_dt, captured) if captured else None)
        # Polish (T-KRANIAL-DASHBOARD-POLISH): headline lifecycle metrics and
        # sweep findings, computed read-only with the same thresholds so the
        # page, `metrics`, and `sweep` never disagree.
        sweep = _sweep_findings(conn, now_dt,
                                age_threshold_hours=age_threshold_hours,
                                heartbeat_threshold_minutes=heartbeat_threshold_minutes)
    metrics = _metrics_data(db, now_iso=now)
    return {"generated_at": now, "db_path": str(db), "db_bytes": db.stat().st_size,
            "db_sha256": _sha256_file(db), "user_version": version,
            "integrity": integrity, "pending_migrations": pending,
            "python": sys.version.split()[0], "sqlite_version": sqlite3.sqlite_version,
            "table_counts": counts, "tickets": tickets, "leases": leases,
            "checkpoints": checkpoints, "gates": gates,
            "stalled": stalled, "agents": agents, "stack_latest": stack_latest,
            "metrics": metrics, "sweep": sweep,
            "stall_thresholds": {"heartbeat_minutes": heartbeat_threshold_minutes,
                                 "age_hours": age_threshold_hours}}



def _esc(value) -> str:
    return html.escape("" if value is None else str(value))



def _table(headers, rows, min_width=900):
    if not rows:
        return '<p class="empty">None recorded.</p>'
    head = "".join(f"<th>{_esc(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{_esc(c)}</td>" for c in row) + "</tr>"
                   for row in rows)
    # Scroll container: wide tables scroll inside their own box instead of
    # squeezing narrow columns (v1 wrapping defect). Layered Agents rows
    # need more room than the default, hence the min_width parameter.
    return (f'<div class="tbl-scroll"><table style="min-width:{min_width}px">'
            f"<thead><tr>{head}</tr></thead>"
            f"<tbody>{body}</tbody></table></div>")



def _render_dashboard(data: dict) -> str:
    d = data["tickets"]; l = data["leases"]; g = data["gates"]
    counts = data["table_counts"]
    health_rows = [
        ["db_path", data["db_path"]], ["db_bytes", data["db_bytes"]],
        ["db_sha256", data["db_sha256"]], ["user_version", data["user_version"]],
        ["integrity_check", data["integrity"]],
        ["pending_migrations", data["pending_migrations"] or "none"],
        ["python", data["python"]], ["sqlite_version", data["sqlite_version"]],
    ]
    count_rows = [[t, n] for t, n in counts.items()]
    ticket_rows = [[r["id"], r["created_date"], r["assignee"], r["attempt"],
                    r["status"], r["gate"], r["summary"]] for r in d["recent"]]
    lease_rows = [[r["id"], r["ticket_id"], r["holder"], r["acquired_at"],
                   r["heartbeat_at"], r["expires_at"], r["released_at"]]
                  for r in l["recent"]]
    cp_rows = [[r["ticket_id"], r["holder"], r["seq"], r["created_at"],
                r["sha256_ok"], r["state_sha256"]] for r in data["checkpoints"]]
    gate_rows = [[r["ticket_id"], r["gate"], r["inspector"], r["outcome"],
                  r["at"], r["verbatim"]] for r in g["recent"]]
    stalled_rows = [[s["ticket_id"], "; ".join(s["reasons"])]
                    for s in data.get("stalled", [])]
    m = data.get("metrics") or {}
    mg, mc, me, ml, mcov = (m.get("gates", {}), m.get("checkpoints", {}),
                            m.get("evidence", {}), m.get("leases", {}),
                            m.get("coverage", {}))
    metrics_rows = [
        ["sendbacks (REJECTED gates)", mg.get("sendbacks", 0)],
        ["resumable tickets (latest checkpoint hash ok)", mc.get("resumable", 0)],
        ["checkpoints total / max seq", f"{mc.get('total', 0)} / {mc.get('max_seq', 0)}"],
        ["evidence total / bytes", f"{me.get('total', 0)} / {me.get('total_bytes', 0)}"],
        ["leases total / active / expired", f"{ml.get('total', 0)} / {ml.get('active', 0)} / {ml.get('expired_active', 0)}"],
        ["takeovers (tickets claimed >1x)", ml.get("takeovers", 0)],
        ["coverage complete (checkpoint+evidence+gate)",
         f"{mcov.get('complete', 0)}/{mcov.get('tickets', 0)} "
         f"({mcov.get('complete_fraction', 0):.1%})"],
    ]
    sw = data.get("sweep") or {}
    sweep_rows = [
        ["expired_leases", ", ".join(r["ticket_id"] for r in sw.get("expired_leases", [])) or "none"],
        ["stale_heartbeats", ", ".join(r["ticket_id"] for r in sw.get("stale_heartbeats", [])) or "none"],
        ["stale_tickets", ", ".join(r["id"] for r in sw.get("stale_tickets", [])) or "none"],
        ["claimed_no_checkpoint", ", ".join(r["ticket_id"] for r in sw.get("claimed_no_checkpoint", [])) or "none"],
    ]
    def _profile_layer(p, name):
        try:
            return json.loads(p.get("layers_json") or "{}").get(name, {})
        except ValueError:
            return {}

    agent_rows = []
    for a in data.get("agents", []):
        p, lease, cp = a["profile"], a["active_lease"], a["latest_checkpoint"]
        def _cell(col, layer_name, layer_key="name"):
            layer = _profile_layer(p, layer_name)
            if layer.get(layer_key):
                prov = layer.get("provenance", "unknown")
                return f"{layer[layer_key]} ({prov})"
            return p.get(col) or "-"
        agent_rows.append([
            p["seat_id"], p["display_name"], p["role"],
            _cell("harness", "harness"),
            _cell("runtime", "runtime"),
            _cell("endpoint_url", "endpoint"),
            _cell("engine", "engine"),
            _cell("model", "model"),
            p["status"], lease["ticket_id"] if lease else "-",
            lease["expires_at"] if lease else "-",
            f"seq {cp['seq']} @ {cp['created_at']} ok={cp['sha256_ok']}"
            if cp else "-"])
    stack = data.get("stack_latest")
    stack_layer_rows = []
    if stack:
        try:
            stack_layers = json.loads(stack.get("layers_json") or "{}")
        except ValueError:
            stack_layers = {}
        for layer_name in LAYER_NAMES:
            layer = stack_layers.get(layer_name, {})
            stack_layer_rows.append([
                layer_name, layer.get("name") or "unknown",
                layer.get("version") or "-", layer.get("provenance", "unknown"),
                layer.get("confidence", 0.0)])
        stack_rows = [
            ["captured_at", f"{stack['captured_at']} (age: {stack.get('captured_age') or 'unknown'})"],
            ["hostname", stack["hostname"]], ["os", stack["os"]],
            ["cpu", stack["cpu"]],
            ["ram", f"{_human_bytes(stack['ram_bytes']) or '-'}"
                    f" ({stack['ram_bytes']})" if stack.get("ram_bytes") is not None else "-"],
            ["gpu", stack["gpu"]],
            ["vram", f"{_human_bytes(stack['vram_bytes']) or '-'}"
                     f" ({stack['vram_bytes']})" if stack.get("vram_bytes") is not None else "-"],
            ["python_version", stack["python_version"]],
            ["kranial_version", stack["kranial_version"]],
            ["kranial_schema", stack["kranial_schema"]],
            ["engine (legacy flat)", f"{stack['engine_name']} {stack['engine_version'] or ''}"],
            ["harness (legacy flat)", f"{stack['harness_name']} {stack['harness_version'] or ''}"],
            ["source", stack["source"]]]
    else:
        stack_rows = []
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>kranial dashboard</title>
<style>
body{{font-family:system-ui,sans-serif;margin:2rem auto;max-width:1100px;padding:0 1rem;line-height:1.45}}
h1{{font-size:1.5rem}} h2{{font-size:1.15rem;margin-top:2rem;border-bottom:1px solid #ccc;padding-bottom:.25rem}}
.tbl-scroll{{overflow-x:auto}} .tbl-scroll table{{border-collapse:collapse;width:100%;min-width:900px}}
th,td{{border:1px solid #ccc;padding:.35rem .5rem;text-align:left;vertical-align:top;overflow-wrap:anywhere;max-width:420px}}
th{{background:#eee;white-space:nowrap}} .empty{{color:#666;font-style:italic}}
.meta{{color:#555}} .bad{{color:#b00020;font-weight:600}}
button#cleanup-btn{{font:inherit;padding:.4rem .9rem;cursor:pointer}}
</style></head><body>
<h1>kranial dashboard</h1>
<p class="meta">Generated {_esc(data["generated_at"])} (UTC) from {_esc(data["db_path"])}.
Read-only: generating this page does not modify the DB.</p>

<h2>Health</h2>
<p>Integrity: <strong class="{'bad' if data['integrity'] != 'ok' else ''}">{_esc(data['integrity'])}</strong>
&middot; user_version: {_esc(data['user_version'])} &middot; pending migrations:
{_esc(data['pending_migrations'] or 'none')} &middot; active leases:
{_esc(len(l['active']))} ({_esc(l['expired_active'])} expired)</p>
{_table(["Field", "Value"], health_rows)}
<h3>Table counts</h3>
{_table(["Table", "Rows"], count_rows)}

<h2>Metrics</h2>
<p>Headline lifecycle aggregates from <code>kranial metrics</code> (read-only,
same numbers as the command; <code>--baseline</code> diffs not shown here).</p>
{_table(["Metric", "Value"], metrics_rows)}

<h2>Sweep</h2>
<p>Findings from <code>kranial sweep</code> (dry-run view; nothing released by
generating this page, and no scheduler runs it for you — cleanup is lazy,
on demand only). Click <strong>Cleanup</strong> to release the expired
leases below now: served pages (<code>dashboard serve</code>, alias
<code>dashboard --serve</code>) apply it via <code>POST /cleanup</code>;
a static file shows the equivalent command instead.</p>
<p><button id="cleanup-btn" type="button"
  data-expired="{_esc(', '.join(r['ticket_id'] for r in sw.get('expired_leases', [])))}"
  data-command="kranial sweep --release-expired --json">Cleanup</button>
 <span id="cleanup-status" role="status"></span></p>
<p id="cleanup-command" hidden><code>kranial sweep --release-expired --json</code></p>
{_table(["Finding", "Tickets"], sweep_rows)}
<script>
document.getElementById("cleanup-btn").addEventListener("click", async () => {{
  const status = document.getElementById("cleanup-status");
  status.textContent = "cleaning up…";
  try {{
    const res = await fetch("/cleanup", {{method: "POST"}});
    if (!res.ok) throw new Error("HTTP " + res.status);
    const d = await res.json();
    status.textContent = "released: " +
      ((d.released || []).join(", ") || "[] (none expired)") +
      " — regenerate the page for fresh findings.";
  }} catch (err) {{
    document.getElementById("cleanup-command").hidden = false;
    status.textContent = "not served (static file): run the command above.";
  }}
}});
</script>

<h2>Stalled</h2>
<p>Thresholds: heartbeat age &gt; {_esc(data['stall_thresholds']['heartbeat_minutes'])}m,
OPEN/BLOCKED age &gt; {_esc(data['stall_thresholds']['age_hours'])}h, plus expired leases
and claimed tickets with no checkpoint. {_esc(len(data.get('stalled', [])))} stalled ticket(s).</p>
{_table(["Ticket", "Reasons (with age)"], stalled_rows)}

<h2>Agents</h2>
<p>Profile registry joined to the active lease (holder = seat_id or display_name)
and that ticket's latest checkpoint. Stack columns show the v6 layered model
(name with provenance in parentheses; 'unknown' when unconfirmed).</p>
{_table(["Seat", "Display name", "Role", "Harness", "Runtime", "Endpoint",
         "Engine", "Model", "Status",
         "Active ticket", "Lease expires", "Latest checkpoint"], agent_rows,
        min_width=1100)}

<h2>Stack</h2>
{"" if stack else '<p class="empty">not captured yet — run <code>python kranial.py stack capture</code>.</p>'}
<h3>Layers (v6)</h3>
{_table(["Layer", "Name", "Version", "Provenance", "Confidence"], stack_layer_rows) if stack else '<p class="empty">not captured yet</p>'}
<h3>Capture details</h3>
{_table(["Field", "Value"], stack_rows) if stack else ""}

<h2>Tickets</h2>
<p>{_esc(sum(r['count'] for r in d['by_status']))} tickets total.</p>
<h3>By status</h3>
{_table(["Status", "Count"], [[r['key'], r['count']] for r in d['by_status']])}
<h3>By assignee</h3>
{_table(["Assignee", "Count"], [[r['key'], r['count']] for r in d['by_assignee']])}
<h3>Recent tickets</h3>
{_table(["Ticket", "Created", "Assignee", "Attempt", "Status", "Gate", "Summary"], ticket_rows)}

<h2>Leases</h2>
<p>{_esc(len(l['active']))} active lease(s), {_esc(l['expired_active'])} expired.</p>
<h3>Recent leases</h3>
{_table(["Id", "Ticket", "Holder", "Acquired", "Heartbeat", "Expires", "Released"], lease_rows)}
<h3>Latest checkpoints (per ticket)</h3>
{_table(["Ticket", "Holder", "Seq", "Created", "sha256_ok", "sha256"], cp_rows)}

<h2>Gates</h2>
<h3>By gate / outcome</h3>
{_table(["Gate", "Outcome", "Count"], [[r['gate'], r['outcome'], r['count']] for r in g['by_gate_outcome']])}
<h3>Recent gate decisions</h3>
{_table(["Ticket", "Gate", "Inspector", "Outcome", "At", "Verbatim"], gate_rows)}

<p class="meta">kranial dashboard — static HTML generated by
<code>python kranial.py dashboard</code> (or regenerated per request by
<code>dashboard serve</code> / alias <code>dashboard --serve</code>, which
also powers the cleanup button); no background scheduler runs anything.</p>
</body></html>
"""



def cmd_dashboard(args):
    db = _resolve_db(args)
    config = _config_for_args(args)
    heartbeat_minutes = resolve_setting(
        "heartbeat_threshold_minutes",
        explicit=args.heartbeat_threshold_minutes,
        env_name="KRANIAL_HEARTBEAT_THRESHOLD_MINUTES", config=config,
        default=30, cast=int)
    age_hours = resolve_setting(
        "age_threshold_hours", explicit=args.age_threshold_hours,
        env_name="KRANIAL_AGE_THRESHOLD_HOURS", config=config,
        default=24, cast=int)
    if getattr(args, "serve", False):
        # Alias of `dashboard serve`: identical resolution, --check,
        # --fallback and server; only the entry point differs.
        _dashboard_serve(db, config, args)
        return
    now_iso = _fmt_iso(parse_at(args.now, label='--now')) if args.now else None
    data = _dashboard_data(
        db, limit=args.limit,
        heartbeat_threshold_minutes=heartbeat_minutes,
        age_threshold_hours=age_hours, now_iso=now_iso)
    out = Path(resolve_setting("dashboard_out", explicit=args.out,
                               env_name="KRANIAL_DASHBOARD_OUT", config=config,
                               default="dashboard.html"))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(_render_dashboard(data), encoding="utf-8")
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(f"dashboard written: {out}")



# ---------------------------------------------------------------- dashboard serve

DASHBOARD_PORT_MIN = 1

DASHBOARD_PORT_MAX = 65535

DASHBOARD_PORT_DEFAULT = 8765

DASHBOARD_HOST_DEFAULT = "127.0.0.1"



def resolve_dashboard_port(explicit=None, env_name="KRANIAL_DASHBOARD_PORT",
                           config=None, default=DASHBOARD_PORT_DEFAULT, env=None):
    """Port precedence: explicit --port > $KRANIAL_DASHBOARD_PORT > config
    'dashboard_port' > built-in default (8765). Raises SystemExit on a
    non-integer or out-of-range value from the winning source."""
    port = resolve_setting("dashboard_port", explicit=explicit, env_name=env_name,
                           config=config, default=default, env=env, cast=int)
    if not isinstance(port, int) or not DASHBOARD_PORT_MIN <= port <= DASHBOARD_PORT_MAX:
        raise SystemExit(
            f"error: invalid dashboard port {port!r} "
            f"(must be {DASHBOARD_PORT_MIN}..{DASHBOARD_PORT_MAX})")
    return port



def resolve_dashboard_host(explicit=None, env_name="KRANIAL_DASHBOARD_HOST",
                           config=None, default=DASHBOARD_HOST_DEFAULT, env=None):
    return resolve_setting("dashboard_host", explicit=explicit, env_name=env_name,
                           config=config, default=default, env=env)



def _port_available(host, port):
    """Bind probe: True when (host, port) can be bound right now."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((host, port))
        return True
    except OSError:
        return False



def check_dashboard_port(host, port, max_fallbacks=0):
    """Dynamic port check: report whether the resolved port is free; with
    max_fallbacks > 0, walk upward from the requested port to the first
    free one instead of failing on a busy port. Returns a dict with the
    requested/resolved/final ports, availability, and every attempt."""
    attempts = []
    for candidate in range(port, min(port + max_fallbacks + 1, DASHBOARD_PORT_MAX + 1)):
        free = _port_available(host, candidate)
        attempts.append({"port": candidate, "available": free})
        if free:
            return {"host": host, "requested_port": port,
                    "resolved_port": candidate, "available": True,
                    "fallback_used": candidate != port, "attempts": attempts}
    return {"host": host, "requested_port": port,
            "resolved_port": None, "available": False,
            "fallback_used": False, "attempts": attempts}



def _dashboard_handler(render_html, render_json, cleanup=None):
    class DashboardHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path in ("/", "/index.html"):
                body, ctype = render_html(), "text/html; charset=utf-8"
            elif self.path == "/dashboard.json":
                body, ctype = render_json(), "application/json; charset=utf-8"
            else:
                self.send_error(404)
                return
            payload = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self):  # noqa: N802
            # Cleanup button: only on a served page, releases expired
            # leases only (lazy sweep --release-expired).
            if cleanup is not None and self.path == "/cleanup":
                payload = json.dumps(cleanup(), indent=2,
                                     ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type",
                                 "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            else:
                self.send_error(404)

        def log_message(self, *args):  # keep stdout clean
            pass

    return DashboardHandler



def dashboard_server(host, port, render_html, render_json, cleanup=None):
    """ThreadingHTTPServer bound to (host, port); port 0 picks an ephemeral
    port (server_address then reports the real one)."""
    return ThreadingHTTPServer(
        (host, port), _dashboard_handler(render_html, render_json, cleanup))



def _dashboard_serve(db, config, args):
    """One serve implementation behind both entry points: the canonical
    `dashboard serve` and the `dashboard --serve` alias. Host/port resolve
    --flag > env > config > default (port 8765, host 127.0.0.1); --check
    probes and exits; --fallback walks upward from a busy port; the startup
    banner prints the actual bound URL."""
    host = resolve_dashboard_host(explicit=args.host, config=config)
    if args.port == 0 and not args.check:
        # Explicit ephemeral bind (tests/scripts): skip resolution/probe;
        # the banner below still prints the actual bound URL.
        port = 0
    else:
        requested = resolve_dashboard_port(explicit=args.port, config=config)
        check = check_dashboard_port(
            host, requested,
            max_fallbacks=args.max_fallbacks if args.fallback else 0)
        if args.check:
            if args.json:
                print(json.dumps(check, indent=2, ensure_ascii=False))
            else:
                print(f"dashboard port check: {host}:{check['requested_port']} "
                      f"available={check['available']} "
                      f"resolved={check['resolved_port']}")
            raise SystemExit(0 if check["available"] else 1)
        if not check["available"]:
            raise SystemExit(
                f"error: no free dashboard port from {requested} "
                f"({len(check['attempts'])} attempt(s) on {host}) — "
                "pass --fallback or set a free --port")
        port = check["resolved_port"]
    thresholds = {
        "heartbeat_threshold_minutes": resolve_setting(
            "heartbeat_threshold_minutes",
            explicit=args.heartbeat_threshold_minutes,
            env_name="KRANIAL_HEARTBEAT_THRESHOLD_MINUTES", config=config,
            default=30, cast=int),
        "age_threshold_hours": resolve_setting(
            "age_threshold_hours", explicit=args.age_threshold_hours,
            env_name="KRANIAL_AGE_THRESHOLD_HOURS", config=config,
            default=24, cast=int)}

    def _data():
        return _dashboard_data(db, limit=args.limit, now_iso=args.now, **thresholds)

    def render_html():
        return _render_dashboard(_data())

    def render_json():
        return json.dumps(_data(), indent=2, ensure_ascii=False)

    def cleanup():
        now_dt = parse_at(args.now, label='--now') if args.now else now_utc_dt()
        return _do_sweep(db, now_dt, release_expired=True, **thresholds)

    server = dashboard_server(host, port, render_html, render_json, cleanup)
    print(f"dashboard serving: http://{host}:{server.server_address[1]} "
          f"(db={db}, GET / read-only; POST /cleanup = lazy sweep "
          f"--release-expired; regenerated per request) — Ctrl+C to stop",
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()



def cmd_dashboard_serve(args):
    _dashboard_serve(_resolve_db(args), _config_for_args(args), args)



# ---------------------------------------------------------------- metrics
def _metrics_data(db: Path, now_iso: str | None = None) -> dict:
    """Read-only lifecycle aggregates: sendbacks, resume coverage, takeover
    signals, and gate/evidence/checkpoint coverage vs a comparable baseline.

    Pure aggregation over the existing tables — no writes, no new schema.
    `coverage` is the fraction of tickets that have all three lifecycle
    artefacts (a checkpoint, evidence, and a gate row); `resumable` counts
    tickets whose latest checkpoint hash verifies and whose lease state is
    known (active, or released after a close)."""
    now_dt = parse_iso(now_iso) if now_iso else now_utc_dt()
    with _ro_conn_ctx(db) as conn:
        def grouped(sql):
            return [{"key": r[0], "count": r[1]} for r in conn.execute(sql)]

        tickets = {"by_status": [], "by_assignee": [], "total": 0}
        if _has_table(conn, "ticket"):
            tickets["by_status"] = grouped(
                "SELECT status, COUNT(*) FROM ticket GROUP BY status ORDER BY 2 DESC, 1")
            tickets["by_assignee"] = grouped(
                "SELECT assignee, COUNT(*) FROM ticket GROUP BY assignee ORDER BY 2 DESC, 1")
            tickets["total"] = conn.execute(
                "SELECT COUNT(*) FROM ticket").fetchone()[0]

        gates = {"by_outcome": [], "sendbacks": 0, "sendback_tickets": []}
        if _has_table(conn, "ticket_gate"):
            gates["by_outcome"] = grouped(
                "SELECT outcome, COUNT(*) FROM ticket_gate GROUP BY outcome ORDER BY 2 DESC, 1")
            gates["sendbacks"] = conn.execute(
                "SELECT COUNT(*) FROM ticket_gate WHERE outcome = 'REJECTED'").fetchone()[0]
            gates["sendback_tickets"] = [
                {"ticket_id": r[0], "rejections": r[1]} for r in conn.execute(
                    "SELECT ticket_id, COUNT(*) FROM ticket_gate"
                    " WHERE outcome = 'REJECTED' GROUP BY ticket_id ORDER BY 2 DESC, 1")]

        checkpoints = {"total": 0, "max_seq": 0, "resumable": 0, "hash_ok": 0}
        if _has_table(conn, "checkpoint"):
            checkpoints["total"] = conn.execute(
                "SELECT COUNT(*) FROM checkpoint").fetchone()[0]
            checkpoints["max_seq"] = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM checkpoint").fetchone()[0]
            for r in conn.execute(
                    "SELECT ticket_id, state_json, state_sha256 FROM checkpoint"
                    " WHERE id IN (SELECT MAX(id) FROM checkpoint GROUP BY ticket_id)"):
                if hashlib.sha256(r["state_json"].encode("utf-8")).hexdigest() == r["state_sha256"]:
                    checkpoints["hash_ok"] += 1
                    checkpoints["resumable"] += 1

        evidence = {"total": 0, "total_bytes": 0, "by_kind": []}
        if _has_table(conn, "evidence"):
            row = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(bytes), 0) FROM evidence").fetchone()
            evidence["total"], evidence["total_bytes"] = row[0], row[1]
            evidence["by_kind"] = grouped(
                "SELECT kind, COUNT(*) FROM evidence GROUP BY kind ORDER BY 2 DESC, 1")

        leases = {"total": 0, "active": 0, "expired_active": 0, "takeovers": 0,
                  "reclaimed_tickets": []}
        if _has_table(conn, "lease"):
            leases["total"] = conn.execute("SELECT COUNT(*) FROM lease").fetchone()[0]
            active = [dict(r) for r in conn.execute(
                "SELECT * FROM lease WHERE released_at IS NULL")]
            leases["active"] = len(active)
            leases["expired_active"] = sum(
                1 for r in active if r["expires_at"] and r["expires_at"] <= _fmt_iso(now_dt))
            # A takeover/reclaim: a ticket claimed more than once — either a
            # second holder, or the same holder re-claiming after expiry.
            for tid, n, holders in conn.execute(
                    "SELECT ticket_id, COUNT(*), COUNT(DISTINCT holder) FROM lease"
                    " GROUP BY ticket_id HAVING COUNT(*) > 1 ORDER BY 2 DESC, 1"):
                leases["reclaimed_tickets"].append(
                    {"ticket_id": tid, "claims": n, "distinct_holders": holders})
            leases["takeovers"] = len(leases["reclaimed_tickets"])

        coverage = {"tickets": tickets["total"], "with_checkpoint": 0,
                    "with_evidence": 0, "with_gate": 0, "complete": 0,
                    "complete_fraction": 0.0}
        if _has_table(conn, "ticket"):
            for tid in [r[0] for r in conn.execute("SELECT id FROM ticket")]:
                has_cp = _has_table(conn, "checkpoint") and bool(conn.execute(
                    "SELECT 1 FROM checkpoint WHERE ticket_id = ? LIMIT 1", (tid,)).fetchone())
                has_ev = _has_table(conn, "evidence") and bool(conn.execute(
                    "SELECT 1 FROM evidence WHERE ticket_id = ? LIMIT 1", (tid,)).fetchone())
                has_gt = _has_table(conn, "ticket_gate") and bool(conn.execute(
                    "SELECT 1 FROM ticket_gate WHERE ticket_id = ? LIMIT 1", (tid,)).fetchone())
                coverage["with_checkpoint"] += has_cp
                coverage["with_evidence"] += has_ev
                coverage["with_gate"] += has_gt
                coverage["complete"] += has_cp and has_ev and has_gt
            if coverage["tickets"]:
                coverage["complete_fraction"] = round(
                    coverage["complete"] / coverage["tickets"], 4)
    return {"generated_at": _fmt_iso(now_dt), "db_path": str(db),
            "db_bytes": db.stat().st_size, "db_sha256": _sha256_file(db),
            "user_version": None,  # filled by cmd_metrics via a read-only open
            "tickets": tickets, "gates": gates, "checkpoints": checkpoints,
            "evidence": evidence, "leases": leases, "coverage": coverage}



def _metrics_diff(current: dict, baseline: dict) -> dict:
    """Delta of headline counters vs a baseline `metrics --json` snapshot."""
    def pick(d, *path):
        for p in path:
            d = d.get(p, {}) if isinstance(d, dict) else {}
        return d
    keys = [("tickets_total", ("tickets", "total")),
            ("sendbacks", ("gates", "sendbacks")),
            ("checkpoints_total", ("checkpoints", "total")),
            ("checkpoints_max_seq", ("checkpoints", "max_seq")),
            ("resumable", ("checkpoints", "resumable")),
            ("evidence_total", ("evidence", "total")),
            ("evidence_total_bytes", ("evidence", "total_bytes")),
            ("leases_total", ("leases", "total")),
            ("leases_active", ("leases", "active")),
            ("takeovers", ("leases", "takeovers")),
            ("coverage_complete", ("coverage", "complete")),
            ("coverage_complete_fraction", ("coverage", "complete_fraction"))]
    out = {}
    for name, path in keys:
        cur, base = pick(current, *path), pick(baseline, *path)
        if isinstance(cur, (int, float)) and isinstance(base, (int, float)):
            out[name] = {"baseline": base, "current": cur, "delta": round(cur - base, 4)}
    return out



def _render_metrics(data: dict, diff: dict | None = None) -> str:
    lines = [f"kranial metrics — {data['generated_at']}  db={data['db_path']} "
             f"({data['db_bytes']} bytes, sha256={data['db_sha256'][:16]}…)"]
    t, g, c, e, l, cov = (data["tickets"], data["gates"], data["checkpoints"],
                          data["evidence"], data["leases"], data["coverage"])
    lines.append(f"tickets: {t['total']}  by_status={ {r['key']: r['count'] for r in t['by_status']} }")
    lines.append(f"gates: sendbacks(REJECTED)={g['sendbacks']}  "
                 f"by_outcome={ {r['key']: r['count'] for r in g['by_outcome']} }")
    lines.append(f"checkpoints: total={c['total']} max_seq={c['max_seq']} "
                 f"latest_hash_ok={c['hash_ok']} resumable={c['resumable']}")
    lines.append(f"evidence: total={e['total']} bytes={e['total_bytes']} "
                 f"by_kind={ {r['key']: r['count'] for r in e['by_kind']} }")
    lines.append(f"leases: total={l['total']} active={l['active']} "
                 f"expired_active={l['expired_active']} takeovers(reclaimed)={l['takeovers']}")
    lines.append(f"coverage: complete(checkpoint+evidence+gate)={cov['complete']}/"
                 f"{cov['tickets']} = {cov['complete_fraction']:.1%} "
                 f"(checkpoint {cov['with_checkpoint']}, evidence {cov['with_evidence']}, "
                 f"gate {cov['with_gate']})")
    if diff:
        lines.append("vs baseline:")
        for k, v in diff.items():
            lines.append(f"  {k}: {v['baseline']} -> {v['current']} ({v['delta']:+})")
    return "\n".join(lines)



def cmd_metrics(args):
    db = _resolve_db(args)
    now_iso = _fmt_iso(parse_at(args.now, label='--now')) if args.now else None
    data = _metrics_data(db, now_iso=now_iso)
    # user_version needs a connection; fill it without mutating the DB.
    try:
        with _ro_conn(db) as conn:
            data["user_version"] = user_version(conn)
    except sqlite3.Error:
        data["user_version"] = None
    diff = None
    if args.baseline:
        baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
        diff = _metrics_diff(data, baseline)
        if args.json:
            data["baseline"] = args.baseline
            data["diff"] = diff
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(_render_metrics(data, diff))



# ---------------------------------------------------------------- sweep
def _sweep_findings(conn, now_dt, age_threshold_hours: int = 24,
                    heartbeat_threshold_minutes: int = 30) -> dict:
    """Findings for sweep: expired unreleased leases (reclaimable), active
    leases with stale heartbeats, OPEN/BLOCKED tickets older than the age
    threshold, and claimed tickets with no checkpoint (checkpoint lost).
    Read-only; the caller decides whether to apply the release action."""
    now = _fmt_iso(now_dt)
    findings = {"expired_leases": [], "stale_heartbeats": [], "stale_tickets": [],
                "claimed_no_checkpoint": []}
    if _has_table(conn, "lease"):
        hb_cutoff = now_dt - timedelta(minutes=heartbeat_threshold_minutes)
        for r in conn.execute("SELECT * FROM lease WHERE released_at IS NULL"):
            row = dict(r)
            exp, hb = _parse_iso(row["expires_at"]), _parse_iso(row["heartbeat_at"])
            if exp and exp <= now_dt:
                findings["expired_leases"].append(row)
            elif hb and hb < hb_cutoff:
                findings["stale_heartbeats"].append(row)
            if _has_table(conn, "checkpoint") and not conn.execute(
                    "SELECT 1 FROM checkpoint WHERE ticket_id = ? LIMIT 1",
                    (row["ticket_id"],)).fetchone():
                findings["claimed_no_checkpoint"].append(row)
    if _has_table(conn, "ticket"):
        age_cutoff = now_dt - timedelta(hours=age_threshold_hours)
        for t in conn.execute(
                "SELECT id, status, created_date, assignee FROM ticket"
                " WHERE status IN ('OPEN', 'BLOCKED')"):
            created = _parse_iso(t["created_date"])
            if created and created < age_cutoff:
                findings["stale_tickets"].append(dict(t))
    return findings



def _do_sweep(db: Path, now_dt: datetime, age_threshold_hours: int = 24,
              heartbeat_threshold_minutes: int = 30,
              release_expired: bool = False) -> dict:
    """One sweep pass. Findings are always computed first (read-only);
    expired leases are released only when `release_expired` — the lazy
    cleanup path used by `sweep --release-expired` and the dashboard
    cleanup button (POST /cleanup), never at dashboard generation."""
    with _ro_conn(db) as conn:
        findings = _sweep_findings(conn, now_dt,
                                   age_threshold_hours=age_threshold_hours,
                                   heartbeat_threshold_minutes=heartbeat_threshold_minutes)
    released = []
    if release_expired and findings["expired_leases"]:
        with db_conn(db) as conn:
            for lease in findings["expired_leases"]:
                conn.execute("UPDATE lease SET released_at = ? WHERE id = ?",
                             (_fmt_iso(now_dt), lease["id"]))
                released.append(lease["ticket_id"])
            conn.commit()
    return {"generated_at": _fmt_iso(now_dt), "db_path": str(db),
            "dry_run": not release_expired,
            "age_threshold_hours": age_threshold_hours,
            "heartbeat_threshold_minutes": heartbeat_threshold_minutes,
            "findings": findings, "released": released}



def cmd_sweep(args):
    now_dt = parse_at(args.now, label='--now') if args.now else now_utc_dt()
    result = _do_sweep(_resolve_db(args), now_dt,
                       age_threshold_hours=args.age_threshold_hours,
                       heartbeat_threshold_minutes=args.heartbeat_threshold_minutes,
                       release_expired=args.release_expired)
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        f = result["findings"]
        print(f"sweep — {result['generated_at']}  dry_run={result['dry_run']}")
        print(f"expired_leases: {[r['ticket_id'] for r in f['expired_leases']]}")
        print(f"stale_heartbeats: {[r['ticket_id'] for r in f['stale_heartbeats']]}")
        print(f"stale_tickets: {[r['id'] for r in f['stale_tickets']]}")
        print(f"claimed_no_checkpoint: {[r['ticket_id'] for r in f['claimed_no_checkpoint']]}")
        if result["released"]:
            print(f"released: {result['released']}")
        elif args.release_expired:
            print("released: [] (none expired)")



# ---------------------------------------------------------------- guide
def _guide_source() -> Path:
    """Bundled KRANIAL_SEAT_GUIDE.md (package data next to __init__.py)."""
    return Path(__file__).resolve().parent / "KRANIAL_SEAT_GUIDE.md"



def _guide_dest(home) -> Path:
    return _config_home(home) / "KRANIAL_SEAT_GUIDE.md"



def cmd_guide_install(args):
    src = _guide_source()
    if not src.is_file():
        raise SystemExit(f"error: bundled guide not found: {src}")
    dest = _guide_dest(args.home)
    if dest.exists() and not args.force:
        print(f"guide already installed (use --force to overwrite): {dest}")
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    data = src.read_bytes()
    dest.write_bytes(data)
    print(f"guide installed: {dest} ({len(data)} bytes, sha256={hashlib.sha256(data).hexdigest()})")



def cmd_guide_show(args):
    src = _guide_source()
    if not src.is_file():
        raise SystemExit(f"error: bundled guide not found: {src}")
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    print(src.read_text(encoding="utf-8"))



def cmd_guide_path(args):
    print(f"source: {_guide_source()}")
    print(f"destination: {_guide_dest(args.home)}")

