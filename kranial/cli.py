"""kranial.cli — Argument parser and entry point."""
import argparse
import sqlite3
from pathlib import Path
from .detect import cmd_detect
from .lifecycle import CHECKPOINT_PAGE_SIZE, ORIGINAL_INSTRUCTIONS_PREVIEW_CHARS, PACKET_DEFAULT_MAX_CHARS, PACKET_MIN_MAX_CHARS, POLICY_LEVELS, STRUCTURE_KINDS, VERIFY_DEFAULT_MAX_OUTPUT, VERIFY_DEFAULT_TIMEOUT_SECONDS, cmd_add_ticket, cmd_checkpoint, cmd_claim, cmd_close, cmd_evidence_add, cmd_gate, cmd_gatekeeper_rename, cmd_gatekeeper_show, cmd_heartbeat, cmd_migrate, cmd_packet, cmd_parent_rollup, cmd_precedents, cmd_profile_show, cmd_release, cmd_resume, cmd_status, cmd_ticket_cancel, cmd_ticket_children, cmd_ticket_checkpoints, cmd_ticket_list, cmd_ticket_new, cmd_ticket_retry, cmd_verify
from .agents import cmd_agent_add, cmd_agent_list, cmd_agent_show, cmd_stack_capture, cmd_stack_list, cmd_stack_show
from .dashboard import cmd_dashboard, cmd_dashboard_serve, cmd_guide_install, cmd_guide_path, cmd_guide_show, cmd_metrics, cmd_sweep
from .setup import cmd_archive, cmd_setup, cmd_uninstall, cmd_update
from .roles import ROLE_CONTRACTS, cmd_roles_apply, cmd_roles_list, cmd_roles_show, cmd_roles_topology, cmd_ticket_lint, cmd_ticket_schema
from .marker_cli import cmd_marker_migrate, cmd_marker_patch, cmd_marker_setup, cmd_marker_show, cmd_marker_uninstall
from .project import cmd_project_env, cmd_project_run, cmd_project_setup
from .cleanup import cmd_cleanup_execute, cmd_cleanup_preview
from .mcp_server import cmd_mcp
from .adapter import cmd_adapter_check, cmd_adapter_wrap



def _package_version():
    """Version from pyproject.toml (single source of truth), else fallback."""
    try:
        import re
        text = Path(__file__).resolve().parent.parent.joinpath("pyproject.toml").read_text(encoding="utf-8")
        m = re.search(r'(?m)^version\s*=\s*"([^"]+)"', text)
        if m:
            return m.group(1)
    except OSError:
        pass
    return "0.1.0a23"


def cmd_poll(args):
    """Forwarding adapter: delegate to poll.main, preserving exit codes.
    Global --db wins over poll-level --db; --config db_path is resolved
    inside poll.main. stdout is poll's single JSON line, unchanged."""
    from .poll import main as poll_main
    forwarded = []
    if getattr(args, "db", None):
        forwarded += ["--db", args.db]
    elif getattr(args, "poll_db", None):
        forwarded += ["--db", args.poll_db]
    if getattr(args, "config", None):
        forwarded += ["--config", args.config]
    if getattr(args, "dry_run", False):
        forwarded.append("--dry-run")
    if getattr(args, "now", None):
        forwarded += ["--now", args.now]
    if getattr(args, "agents_json", None):
        forwarded += ["--agents-json", args.agents_json]
    if getattr(args, "url_file", None):
        forwarded += ["--url-file", args.url_file]
    if getattr(args, "token_file", None):
        forwarded += ["--token-file", args.token_file]
    if getattr(args, "enablement", None):
        forwarded += ["--enablement", args.enablement]
    if getattr(args, "once", False):
        forwarded.append("--once")
    raise SystemExit(poll_main(forwarded))


def build_parser():
    p = argparse.ArgumentParser(description="kranial alpha CLI")
    p.add_argument("--version", action="version", version=_package_version(),
                   help="print the kranial version and exit 0")
    p.add_argument("--db", default=None,
                   help="DB path (--db > $KRANIAL_DB > $KRANIAL_PROJECT_DB > config db "
                        "> <home>/data/kranial.sqlite)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("migrate").set_defaults(fn=cmd_migrate)
    sub.add_parser("status").set_defaults(fn=cmd_status)

    a = sub.add_parser("detect"); a.set_defaults(fn=cmd_detect)
    a.add_argument("--json", action="store_true"); a.add_argument("--home")

    a = sub.add_parser("setup"); a.set_defaults(fn=cmd_setup)
    a.add_argument("--home"); a.add_argument("--force", action="store_true")
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--no-migrate", action="store_true")
    a.add_argument("--plan", action="store_true",
                   help="print the guided setup recipe plan; touches nothing")
    a.add_argument("--json", action="store_true")
    a.add_argument("--hardware-json", help="hardware override JSON (gpus list)")
    a.add_argument("--out", help="with --plan: write plan JSON to this path only")
    a.add_argument("--gatekeeper",
                   help="final-gate person name stored in config + DB "
                        "profile (default: ask on a tty, else HUMAN)")
    a.add_argument("--lease-ttl-seconds", type=int, default=None,
                   help="project lease_ttl_seconds stored in config "
                        "(default: ask on first tty run for the longest "
                        "silent job, answer + 300s buffer; else 900)")

    a = sub.add_parser("update"); a.set_defaults(fn=cmd_update)
    a.add_argument("--confirm", action="store_true")
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--rollback", action="store_true")
    a.add_argument("--backup-dir")

    a = sub.add_parser("archive"); a.set_defaults(fn=cmd_archive)
    a.add_argument("--out"); a.add_argument("--ticket")
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--force", action="store_true")

    a = sub.add_parser("dashboard"); a.set_defaults(fn=cmd_dashboard)
    a.add_argument("--out", default=None,
                   help="output HTML (default: $KRANIAL_DASHBOARD_OUT > config "
                        "dashboard_out > dashboard.html in cwd)")
    a.add_argument("--json", action="store_true")
    a.add_argument("--limit", type=int, default=20)
    a.add_argument("--heartbeat-threshold-minutes", type=int, default=None,
                   help="default: $KRANIAL_HEARTBEAT_THRESHOLD_MINUTES > config > 30")
    a.add_argument("--age-threshold-hours", type=int, default=None,
                   help="default: $KRANIAL_AGE_THRESHOLD_HOURS > config > 24")
    a.add_argument("--now", help="ISO timestamp used as 'now' (default: current time, stored UTC)")
    a.add_argument("--serve", action="store_true",
                   help="alias of `dashboard serve`: serve the page on a "
                        "loopback server instead of writing a file; enables "
                        "the cleanup button (POST /cleanup)")
    a.add_argument("--host", default=None,
                   help="with --serve (default: $KRANIAL_DASHBOARD_HOST > "
                        "config dashboard_host > 127.0.0.1)")
    a.add_argument("--port", type=int, default=None,
                   help="with --serve (default: $KRANIAL_DASHBOARD_PORT > "
                        "config dashboard_port > 8765)")
    a.add_argument("--check", action="store_true",
                   help="with --serve: resolve + probe the port, print the "
                        "result, exit (0 = free, 1 = busy/no free fallback)")
    a.add_argument("--fallback", action="store_true",
                   help="with --serve: if the resolved port is busy, use the "
                        "next free port")
    a.add_argument("--max-fallbacks", type=int, default=10,
                   help="ports to try upward when --serve --fallback "
                        "(default: 10)")
    dash_sub = a.add_subparsers(dest="dashboard_cmd")
    sv = dash_sub.add_parser("serve"); sv.set_defaults(fn=cmd_dashboard_serve)
    sv.add_argument("--port", type=int, default=None,
                    help="port (default: $KRANIAL_DASHBOARD_PORT > config "
                         "dashboard_port > 8765)")
    sv.add_argument("--host", default=None,
                    help="bind host (default: $KRANIAL_DASHBOARD_HOST > config "
                         "dashboard_host > 127.0.0.1)")
    sv.add_argument("--check", action="store_true",
                    help="resolve + probe the port, print the result, exit "
                         "(0 = free, 1 = busy/no free fallback)")
    sv.add_argument("--json", action="store_true", help="with --check: JSON report")
    sv.add_argument("--fallback", action="store_true",
                    help="if the resolved port is busy, use the next free port")
    sv.add_argument("--max-fallbacks", type=int, default=10,
                    help="ports to try upward when --fallback (default: 10)")
    sv.add_argument("--limit", type=int, default=20)
    sv.add_argument("--heartbeat-threshold-minutes", type=int, default=None,
                    help="default: $KRANIAL_HEARTBEAT_THRESHOLD_MINUTES > config > 30")
    sv.add_argument("--age-threshold-hours", type=int, default=None,
                    help="default: $KRANIAL_AGE_THRESHOLD_HOURS > config > 24")
    sv.add_argument("--now", help="ISO timestamp used as 'now' (default: current time, stored UTC)")

    a = sub.add_parser("metrics"); a.set_defaults(fn=cmd_metrics)
    a.add_argument("--json", action="store_true")
    a.add_argument("--baseline", help="path to a previous `metrics --json` snapshot to diff against")
    a.add_argument("--now", help="ISO timestamp used as 'now' (default: current time, stored UTC)")

    gd = sub.add_parser("guide")
    gd_sub = gd.add_subparsers(dest="guide_cmd", required=True)
    a = gd_sub.add_parser("install"); a.set_defaults(fn=cmd_guide_install)
    a.add_argument("--home"); a.add_argument("--force", action="store_true")
    a = gd_sub.add_parser("show"); a.set_defaults(fn=cmd_guide_show)
    a = gd_sub.add_parser("path"); a.set_defaults(fn=cmd_guide_path)
    a.add_argument("--home")

    a = sub.add_parser("sweep"); a.set_defaults(fn=cmd_sweep)
    a.add_argument("--json", action="store_true")
    a.add_argument("--release-expired", action="store_true",
                   help="release expired unreleased leases (default: dry-run, touch nothing)")
    a.add_argument("--age-threshold-hours", type=int, default=24)
    a.add_argument("--heartbeat-threshold-minutes", type=int, default=30)
    a.add_argument("--now", help="ISO timestamp used as 'now' (default: current time, stored UTC)")

    a = sub.add_parser("uninstall"); a.set_defaults(fn=cmd_uninstall)
    a.add_argument("--home")
    a.add_argument("--soul", action="append", default=[],
                   help="Soul file to clean (repeatable; agent_profile rows added)")
    a.add_argument("--confirm", action="store_true",
                   help="apply (default without --dry-run: gated, exit 2)")
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--purge-db", action="store_true",
                   help="also delete the DB (default: DB kept — data, not config)")
    a.add_argument("--keep-config", action="store_true")
    a.add_argument("--json", action="store_true")

    ag = sub.add_parser("agent")
    ag_sub = ag.add_subparsers(dest="agent_cmd", required=True)
    a = ag_sub.add_parser("add"); a.set_defaults(fn=cmd_agent_add)
    a.add_argument("--seat-id", required=True); a.add_argument("--display-name")
    a.add_argument("--role"); a.add_argument("--harness"); a.add_argument("--model")
    a.add_argument("--runtime"); a.add_argument("--runtime-version")
    a.add_argument("--endpoint"); a.add_argument("--engine")
    a.add_argument("--engine-version"); a.add_argument("--model-version")
    a.add_argument("--layers-json")
    a.add_argument("--soul-path"); a.add_argument("--agents-path")
    a.add_argument("--kranial-db", help="pinned Kranial DB location (marker registry, v9)")
    a.add_argument("--cli-invocation", help="pinned CLI invocation/exe or module command (marker registry, v9)")
    a.add_argument("--holder", help="pinned holder for this seat (marker registry, v9)")
    a.add_argument("--marker-target-path", help="Souls.md or AGENTS.md path the marker patcher manages (v9)")
    a.add_argument("--status", default="ACTIVE",
                   choices=["ACTIVE", "IDLE", "PAUSED", "ARCHIVED"])
    a = ag_sub.add_parser("list"); a.set_defaults(fn=cmd_agent_list)
    a.add_argument("--json", action="store_true")
    a = ag_sub.add_parser("show"); a.set_defaults(fn=cmd_agent_show)
    a.add_argument("--seat-id", required=True)

    st = sub.add_parser("stack")
    st_sub = st.add_subparsers(dest="stack_cmd", required=True)
    a = st_sub.add_parser("capture"); a.set_defaults(fn=cmd_stack_capture)
    a.add_argument("--json", action="store_true"); a.add_argument("--home")
    a.add_argument("--harness"); a.add_argument("--runtime")
    a.add_argument("--endpoint"); a.add_argument("--engine")
    a.add_argument("--model")
    a = st_sub.add_parser("list"); a.set_defaults(fn=cmd_stack_list)
    a.add_argument("--json", action="store_true")
    a.add_argument("--limit", type=int, default=20)
    a = st_sub.add_parser("show"); a.set_defaults(fn=cmd_stack_show)
    a.add_argument("--id", type=int, required=True)

    a = sub.add_parser("add-ticket"); a.set_defaults(fn=cmd_add_ticket)
    a.add_argument("--ticket"); a.add_argument("--assignee")
    a.add_argument("--ticket-json", help="flat JSON file with string fields "
                   "ticket, assignee, attempt, status, created_date, "
                   "instructions (explicit flags win; nested/unknown/" 
                   "hash/evidence fields are rejected)")
    a.add_argument("--created-date", help="YYYY-MM-DD (default: today in the configured timezone)")
    a.add_argument("--attempt", choices=["v1", "v2", "v3", "v4"],
                   help="new ticket: default v1; re-registration: advance the single row")
    a.add_argument("--status",
                   choices=["OPEN", "PASS", "FAIL", "BLOCKED", "HOLD"],
                   help="new ticket: default OPEN; re-registration: update the single row")
    a.add_argument("--instructions",
                   help="original instructions, stored verbatim (surfaced "
                        "bounded only on explicit resume); re-registration updates them")
    a.add_argument("--instructions-file",
                   help="file with original instructions, stored verbatim "
                        "(wins over --instructions)")
    a.add_argument("--parent-id",
                   help="parent ticket id (schema v12; nullable, REFERENCES ticket(id) ON DELETE RESTRICT)")
    a.add_argument("--kind", choices=["task", "parent", "instance", "qa", "publish", "standing"],
                   help="ticket kind (schema v12; default 'task')")
    a.add_argument("--depends-on",
                   help="JSON array of ticket id strings, e.g. '[\"T-A\"]' (schema v12; default '[]')")
    a.add_argument("--deliverable",
                   help="deliverable (schema v12; default '')")
    a.add_argument("--auto-close", type=int, choices=[0, 1],
                   help="auto-close flag 0/1 (schema v12; default 0)")
    a.add_argument("--supersedes",
                   help="single predecessor ticket id (schema v12; default '')")
    a.add_argument("--schedule-routine-id",
                   help="schedule routine id (schema v12; default '')")

    a = sub.add_parser("claim"); a.set_defaults(fn=cmd_claim)
    a.add_argument("--ticket", required=True)
    a.add_argument("--holder", help="default: $KRANIAL_DEFAULT_HOLDER > config "
                                    "default_holder > OS user")
    a.add_argument("--ttl-seconds", type=int, default=None,
                   help="default: $KRANIAL_LEASE_TTL_SECONDS > config > 900")
    a.add_argument("--at")

    a = sub.add_parser("heartbeat"); a.set_defaults(fn=cmd_heartbeat)
    a.add_argument("--ticket", required=True)
    a.add_argument("--holder", help="default: $KRANIAL_DEFAULT_HOLDER > config "
                                    "default_holder > OS user")
    a.add_argument("--ttl-seconds", type=int, default=None,
                   help="default: $KRANIAL_LEASE_TTL_SECONDS > config > 900")
    a.add_argument("--fence", type=int, default=None,
                   help="fence from claim; validated if given, never changed")
    a.add_argument("--at")

    a = sub.add_parser("release"); a.set_defaults(fn=cmd_release)
    a.add_argument("--ticket", required=True)
    a.add_argument("--holder", help="default: $KRANIAL_DEFAULT_HOLDER > config "
                                    "default_holder > OS user")
    a.add_argument("--at")

    a = sub.add_parser("close"); a.set_defaults(fn=cmd_close)
    a.add_argument("--ticket", required=True)
    a.add_argument("--holder", help="default: $KRANIAL_DEFAULT_HOLDER > config "
                                    "default_holder > OS user")
    a.add_argument("--outcome", required=True, choices=["PASS", "FAIL", "BLOCKED"])
    a.add_argument("--fence", type=int, default=None, help="fence from claim")
    a.add_argument("--override", action="store_true",
                   help="close --outcome PASS despite latest gate REJECTED/BLOCKED "
                        "(requires --override-verbatim)")
    a.add_argument("--override-verbatim",
                   help="verbatim override justification, recorded in the close "
                        "checkpoint state (required with --override)")
    a.add_argument("--force-orphan", action="store_true",
                   help="close a parent despite unfinished children "
                        "(requires --force-orphan-verbatim; recorded in the "
                        "closing checkpoint)")
    a.add_argument("--force-orphan-verbatim",
                   help="verbatim force-orphan exception, recorded in the "
                        "closing checkpoint (required with --force-orphan)")
    a.add_argument("--state-file"); a.add_argument("--state-json"); a.add_argument("--at")

    a = sub.add_parser("checkpoint"); a.set_defaults(fn=cmd_checkpoint)
    a.add_argument("--ticket", required=True)
    a.add_argument("--holder", help="default: $KRANIAL_DEFAULT_HOLDER > config "
                                    "default_holder > OS user")
    a.add_argument("--state-file"); a.add_argument("--state-json"); a.add_argument("--seq", type=int)
    a.add_argument("--fence", type=int, default=None, help="fence from claim")
    a.add_argument("--require-lease", action="store_true")
    a.add_argument("--evidence-file", action="append", default=None, dest="evidence_file",
                   help="repeatable: record evidence for this file in the same "
                        "call (bytes/sha256 computed from the file)")
    a.add_argument("--evidence-kind", default="report",
                   help="kind for all --evidence-file entries (default: report)")
    a.add_argument("--ttl-seconds", type=int, default=None,
                   help="lease renewal TTL for this checkpoint "
                        "(default: heartbeat default, 900)")
    a.add_argument("--json", action="store_true",
                   help="terse single-line JSON output")
    a.add_argument("--policy", choices=list(POLICY_LEVELS), default=None,
                   help="checkpoint policy, worker-chosen at preflight "
                        "(uncertain: standard): light (trivial/short; "
                        "end/milestones only, evidence optional; light "
                        "requires \"milestone\": true or terminal "
                        "stage/next_step \"done\"), batch "
                        "(large but non-critical, many micro-steps; "
                        "several completed micro-steps per checkpoint via "
                        "--batch-steps-*), or standard (default; each "
                        "completed step, --evidence-file only when a step "
                        "produced an artifact worth proving); or set "
                        "'policy' (+ 'policy_reason') in the state JSON")
    a.add_argument("--batch-steps-file",
                   help="JSON file: array of completed step records "
                        "(each {'id': ..., 'status': 'done'}), recorded "
                        "atomically with this one checkpoint")
    a.add_argument("--batch-steps-json",
                   help="same as --batch-steps-file, inline JSON array")

    a = sub.add_parser("poll", help="deterministic driver poll (single pass; --once is explicit only)")
    a.set_defaults(fn=cmd_poll)
    a.add_argument("--db", dest="poll_db", default=None, help="project DB path (global --db wins)")
    a.add_argument("--config", help="JSON config: base_url, token, db_path")
    a.add_argument("--dry-run", action="store_true",
                   help="read DB + --agents-json, print one JSON line, write nothing")
    a.add_argument("--now", help="ISO timestamp override (tests/dry-run)")
    a.add_argument("--agents-json", help="file with a JSON list of agent objects")
    a.add_argument("--url-file", help="file containing base_url (automation/url)")
    a.add_argument("--token-file", help="file containing Bearer token (automation/token)")
    a.add_argument("--enablement", help="enablement JSON (department names + enabled flags only)")
    a.add_argument("--once", action="store_true", help="single pass (only mode)")

    a = sub.add_parser("mcp", help="stdio JSON-RPC MCP server (local only, seven tools)")
    a.set_defaults(fn=cmd_mcp)
    a.add_argument("--db"); a.add_argument("--home")

    ad = sub.add_parser("adapter", help="OpenCode adapter: pre-tool check + guarded shell wrap")
    ad_sub = ad.add_subparsers(dest="adapter_cmd", required=True)
    a = ad_sub.add_parser("check", help="fail-closed pre-tool check from packet (read-only)")
    a.set_defaults(fn=cmd_adapter_check)
    a.add_argument("--ticket", required=True); a.add_argument("--holder", required=True)
    a.add_argument("--fence", type=int, default=None)
    a.add_argument("--kind", choices=["mutation", "read", "checkpoint", "gate",
                                      "close", "evidence", "claim", "heartbeat"],
                   default="mutation")
    a.add_argument("--json", action="store_true")
    a = ad_sub.add_parser("wrap", help="guard + pre-tool check, then run a kranial command")
    a.set_defaults(fn=cmd_adapter_wrap)
    a.add_argument("--ticket"); a.add_argument("--holder")
    a.add_argument("--fence", type=int, default=None)
    a.add_argument("command", nargs=argparse.REMAINDER,
                   help="kranial command after --, e.g. -- checkpoint --ticket T-XXX ...")

    a = sub.add_parser("packet"); a.set_defaults(fn=cmd_packet)
    a.add_argument("--ticket", required=True)
    a.add_argument("--json", action="store_true",
                   help="JSON output (deterministic: sorted keys, fixed order)")
    a.add_argument("--max-chars", type=int,
                   default=PACKET_DEFAULT_MAX_CHARS,
                   help=f"bound on rendered output chars "
                        f"(default: {PACKET_DEFAULT_MAX_CHARS}, "
                        f"min: {PACKET_MIN_MAX_CHARS}); cuts are flagged")
    a.add_argument("--instructions-limit", type=int, default=None,
                   help=f"original-instructions page size in chars "
                        f"(default: {ORIGINAL_INSTRUCTIONS_PREVIEW_CHARS})")
    a.add_argument("--instructions-offset", type=int, default=0,
                   help="char offset into stored original instructions")

    a = sub.add_parser("verify"); a.set_defaults(fn=cmd_verify)
    a.add_argument("--ticket", required=True)
    a.add_argument("--json", action="store_true",
                   help="terse JSON: per-check name/status, detail only on fail")
    a.add_argument("--run-checks", action="store_true",
                   help="also execute commands explicitly recorded as "
                        "acceptance checks (default: verify hashes, chain, "
                        "lease/fence and gate only; nothing is executed)")
    a.add_argument("--timeout", type=int, default=VERIFY_DEFAULT_TIMEOUT_SECONDS,
                   help=f"per acceptance-check timeout in seconds "
                        f"(default: {VERIFY_DEFAULT_TIMEOUT_SECONDS})")
    a.add_argument("--max-output", type=int, default=VERIFY_DEFAULT_MAX_OUTPUT,
                   help=f"bounded output tail kept per failed check "
                        f"(default: {VERIFY_DEFAULT_MAX_OUTPUT} chars)")

    a = sub.add_parser("resume"); a.set_defaults(fn=cmd_resume)
    a.add_argument("--ticket", required=True)
    a.add_argument("--reason", choices=["fresh", "compaction", "dropped-ticket", "explicit"],
                   default=None, help="resume mode (default: explicit); fresh "
                   "surfaces no prior state or original instructions")
    a.add_argument("--instructions-limit", type=int, default=None,
                   help=f"original-instructions page size in chars "
                        f"(default: {ORIGINAL_INSTRUCTIONS_PREVIEW_CHARS})")
    a.add_argument("--instructions-offset", type=int, default=0,
                   help="char offset into stored original instructions")

    ev = sub.add_parser("evidence")
    ev_sub = ev.add_subparsers(dest="ev_cmd", required=True)
    a = ev_sub.add_parser("add"); a.set_defaults(fn=cmd_evidence_add)
    a.add_argument("--ticket", required=True); a.add_argument("--path", required=True)
    a.add_argument("--kind", required=True); a.add_argument("--bytes", type=int)
    a.add_argument("--sha256"); a.add_argument("--width", type=int)
    a.add_argument("--height", type=int); a.add_argument("--opaque", type=int)
    a.add_argument("--bbox"); a.add_argument("--in-repo", action="store_true")
    a.add_argument("--committed-sha")
    a.add_argument("--fence", type=int, default=None, help="fence from claim")
    a.add_argument("--holder", help="claim holder; checked only when given")

    a = sub.add_parser("gate"); a.set_defaults(fn=cmd_gate)
    a.add_argument("--ticket", required=True); a.add_argument("--gate", required=True)
    a.add_argument("--inspector",
                   help="recorded claim, not authentication; defaults on HUMAN "
                        "gates to the configured gatekeeper name, REVIEWER/LEAD "
                        "default to reviewer/lead. With an active lease, APPROVED "
                        "requires an explicit --inspector distinct from the claim holder")
    a.add_argument("--outcome", required=True)
    a.add_argument("--at"); a.add_argument("--verbatim"); a.add_argument("--decision-md-anchor")
    a.add_argument("--self-gate", action="store_true",
                   help="instance LEAD self-gate only: allow inspector == holder")
    a.add_argument("--fence", type=int, default=None,
                   help="fence from claim; validates fence + unexpired lease, not holder")

    gk = sub.add_parser("gatekeeper")
    gk_sub = gk.add_subparsers(dest="gk_cmd", required=True)
    a = gk_sub.add_parser("show"); a.set_defaults(fn=cmd_gatekeeper_show)
    a.add_argument("--home")
    a = gk_sub.add_parser("rename"); a.set_defaults(fn=cmd_gatekeeper_rename)
    a.add_argument("--name", required=True); a.add_argument("--home")

    pf = sub.add_parser("profile", help="project profile (read-only)")
    pf_sub = pf.add_subparsers(dest="profile_cmd", required=True)
    a = pf_sub.add_parser("show", help="read-only aggregation of config, "
                        "agents, gatekeeper and version")
    a.set_defaults(fn=cmd_profile_show)
    a.add_argument("--ticket", help="show status dimensions for this "
                   "ticket only (default: all tickets)")
    a.add_argument("--json", action="store_true")
    a.add_argument("--home")

    a = sub.add_parser("precedents"); a.set_defaults(fn=cmd_precedents)
    a.add_argument("query"); a.add_argument("--kind", default="all",
                                            choices=["all", "episode", "decision"])
    a.add_argument("--limit", type=int, default=10)

    rl = sub.add_parser("roles")
    rl_sub = rl.add_subparsers(dest="roles_cmd", required=True)
    a = rl_sub.add_parser("list"); a.set_defaults(fn=cmd_roles_list)
    a.add_argument("--json", action="store_true")
    a = rl_sub.add_parser("show"); a.set_defaults(fn=cmd_roles_show)
    a.add_argument("--role", required=True, choices=list(ROLE_CONTRACTS))
    a.add_argument("--json", action="store_true")
    a = rl_sub.add_parser("topology"); a.set_defaults(fn=cmd_roles_topology)
    a.add_argument("--mode", required=True,
                   choices=["novice", "veteran", "solo", "small", "large",
                            "custom"])
    a.add_argument("--json", action="store_true")
    a = rl_sub.add_parser("apply"); a.set_defaults(fn=cmd_roles_apply)
    a.add_argument("--mapping-json", required=True,
                   help='file with {"seat_id": "role", ...} or '
                        '[{"seat_id": ..., "role": ...}]')
    a.add_argument("--dry-run", action="store_true",
                   help="print the diff only (default when neither flag is given)")
    a.add_argument("--confirm", action="store_true",
                   help="write the proposed roles to agent_profile")

    mk = sub.add_parser("marker")
    mk_sub = mk.add_subparsers(dest="marker_cmd", required=True)
    a = mk_sub.add_parser("show"); a.set_defaults(fn=cmd_marker_show)
    a.add_argument("--seat-id", required=True); a.add_argument("--json", action="store_true")
    a = mk_sub.add_parser("setup"); a.set_defaults(fn=cmd_marker_setup)
    a.add_argument("--seat-id", required=True)
    a.add_argument("--path", help="target Souls.md or AGENTS.md path "
                   "(default: registered marker_target_path; missing -> refused, named)")
    a.add_argument("--kranial-db", help="pinned Kranial DB location "
                   "(default: registered db_path; missing -> refused, named)")
    a.add_argument("--cli-invocation", help="pinned CLI invocation/exe or module command "
                   "(default: registered cli_invocation; missing -> refused, named)")
    a.add_argument("--holder", help="pinned holder (default: registered holder, else seat id)")
    a.add_argument("--role", help="standard role template (decomposer|worker|inspector|gatekeeper|router|orchestrator|orchestrator-starter); custom roles are preserved/skipped")
    a.add_argument("--confirm", action="store_true")
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--json", action="store_true")
    a = mk_sub.add_parser("patch"); a.set_defaults(fn=cmd_marker_patch)
    a.add_argument("--seat-id")
    a.add_argument("--all", dest="all_registered", action="store_true", help="patch every registered seat")
    a.add_argument("--path", help="explicit target path (needs --seat-id and --confirm or --dry-run)")
    a.add_argument("--kranial-db"); a.add_argument("--cli-invocation"); a.add_argument("--holder")
    a.add_argument("--role", help="standard role template override; custom roles are preserved/skipped")
    a.add_argument("--confirm", action="store_true")
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--json", action="store_true")
    a = mk_sub.add_parser("migrate"); a.set_defaults(fn=cmd_marker_migrate)
    a.add_argument("--seat-id", required=True)
    a.add_argument("--path", required=True, help="target Souls.md or AGENTS.md path")
    a.add_argument("--kranial-db", help="pinned Kranial DB location (missing -> refused, named)")
    a.add_argument("--cli-invocation", help="pinned CLI invocation/exe or module command (missing -> refused, named)")
    a.add_argument("--holder", help="pinned holder (default: seat id)")
    a.add_argument("--role", help="standard role template (decomposer|worker|inspector|gatekeeper|router|orchestrator|orchestrator-starter); custom roles are preserved/skipped")
    a.add_argument("--confirm", action="store_true")
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--json", action="store_true")
    a = mk_sub.add_parser("uninstall"); a.set_defaults(fn=cmd_marker_uninstall)
    a.add_argument("--seat-id"); a.add_argument("--path")
    a.add_argument("--confirm", action="store_true")
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--json", action="store_true")

    tk = sub.add_parser("ticket")
    tk_sub = tk.add_subparsers(dest="ticket_cmd", required=True)
    a = tk_sub.add_parser("schema"); a.set_defaults(fn=cmd_ticket_schema)
    a.add_argument("--json", action="store_true")
    a = tk_sub.add_parser("lint"); a.set_defaults(fn=cmd_ticket_lint)
    a.add_argument("--file", required=True)
    a.add_argument("--known-assignees", help="comma-separated registered seat ids "
                   "to validate [Assignee:] against (default: agent_profile "
                   "in the resolved DB, when it has rows)")
    a.add_argument("--json", action="store_true")
    pr = sub.add_parser("project", help="isolated project-home tooling (setup/run/env)")
    pr_sub = pr.add_subparsers(dest="project_cmd", required=True)
    a = pr_sub.add_parser("setup", help="create an isolated project home with a scratch DB")
    a.set_defaults(fn=cmd_project_setup)
    a.add_argument("--home", required=True,
                   help="new project home (refused if it exists non-empty, is "
                        "already a kranial home, is the default home or "
                        "inside it, or is the filesystem root)")
    a.add_argument("--name", default=None,
                   help="optional project name (e.g. test-arm-b), stored as "
                        "project_name in <home>/config.json; a test/benchmark "
                        "arm is just a named project")
    a = pr_sub.add_parser("run", help="run a command with KRANIAL_HOME/KRANIAL_DB pointed at a project home")
    a.set_defaults(fn=cmd_project_run)
    a.add_argument("--home", required=True, help="project home created by `kranial project setup`")
    a.add_argument("command", nargs=argparse.REMAINDER,
                   help="command after --, executed without a shell; "
                        "child exit code and stdout/stderr pass through")
    a = pr_sub.add_parser("env", help="print KRANIAL_HOME/KRANIAL_DB for a project home")
    a.set_defaults(fn=cmd_project_env)
    a.add_argument("--home", required=True, help="project home created by `kranial project setup`")

    from .render_cli import register_render
    register_render(sub)

    cl = sub.add_parser("cleanup", help="preview-first inventory cleanup (archive/delete)")
    cl_sub = cl.add_subparsers(dest="cleanup_cmd", required=True)
    a = cl_sub.add_parser("preview", help="dry-run inventory + editable manifest")
    a.set_defaults(fn=cmd_cleanup_preview)
    a.add_argument("--home"); a.add_argument("--root", action="append", default=[])
    a.add_argument("--include", action="append", default=[])
    a.add_argument("--exclude", action="append", default=[])
    a.add_argument("--keep", action="append", default=[])
    a.add_argument("--delete", action="append", default=[])
    a.add_argument("--archive", action="append", default=[])
    a.add_argument("--mode", choices=["archive", "delete"], default=None)
    a.add_argument("--out"); a.add_argument("--cross-db", action="append", default=[])
    a.add_argument("--deep", action="store_true", help="also index checkpoint outputs_so_far refs")
    a.add_argument("--json", action="store_true")
    a = cl_sub.add_parser("execute", help="execute an approved preview manifest")
    a.set_defaults(fn=cmd_cleanup_execute)
    a.add_argument("--manifest", required=True)
    a.add_argument("--mode", required=True, choices=["archive", "delete"])
    a.add_argument("--confirm", action="store_true")
    a.add_argument("--confirm-active-use", action="append", default=[])
    a.add_argument("--allow-open-tickets", action="store_true")
    a.add_argument("--acknowledge-open-tickets", action="store_true")
    a.add_argument("--ticket", help="executing ticket: its own active lease does not block execution (other leases still block)")
    a.add_argument("--home")

    a = tk_sub.add_parser("list", help="read-only ticket enumeration by assignee/status")
    a.set_defaults(fn=cmd_ticket_list)
    a.add_argument("--assignee")
    a.add_argument("--status")
    a.add_argument("--json", action="store_true")
    a = tk_sub.add_parser("checkpoints"); a.set_defaults(fn=cmd_ticket_checkpoints)
    a.add_argument("--ticket", required=True)
    a.add_argument("--limit", type=int, default=None,
                   help=f"page size (default: {CHECKPOINT_PAGE_SIZE})")
    a.add_argument("--offset", type=int, default=0)
    a = tk_sub.add_parser("children", help="read-only direct children of a parent ticket")
    a.set_defaults(fn=cmd_ticket_children)
    a.add_argument("--ticket", required=True)
    a.add_argument("--json", action="store_true")
    a = tk_sub.add_parser("rollup", help="read-only parent rollup from direct children")
    a.set_defaults(fn=cmd_parent_rollup)
    a.add_argument("--ticket", required=True)
    a.add_argument("--json", action="store_true")
    a = tk_sub.add_parser("retry", help="create a retry ticket superseding a prior failure")
    a.set_defaults(fn=cmd_ticket_retry)
    a.add_argument("--ticket", required=True)
    a.add_argument("--assignee", required=True)
    a.add_argument("--supersedes", required=True,
                   help="prior failed ticket id (status FAIL/BLOCKED or latest gate REJECTED/FAIL/BLOCKED)")
    a.add_argument("--attempt", choices=["v1", "v2", "v3", "v4"],
                   help="default: one step above the prior ticket's attempt")
    a.add_argument("--parent-id")
    a.add_argument("--kind", choices=["task", "parent", "instance", "qa", "publish", "standing"])
    a.add_argument("--depends-on")
    a.add_argument("--deliverable")
    a.add_argument("--schedule-routine-id")
    a.add_argument("--instructions")
    a.add_argument("--instructions-file")
    a = tk_sub.add_parser("new", help="reference-only ticket skeleton "
                        "(parent, kind, deliverable, acceptance; <= 800 chars)")
    a.set_defaults(fn=cmd_ticket_new)
    a.add_argument("--ticket", required=True)
    a.add_argument("--parent-id", required=True)
    a.add_argument("--kind", required=True, choices=list(STRUCTURE_KINDS))
    a.add_argument("--deliverable", required=True)
    a.add_argument("--acceptance", required=True)
    a.add_argument("--assignee")
    a = tk_sub.add_parser("cancel", help="standing parent cancel: close/release OPEN children, then parent gate")
    a.set_defaults(fn=cmd_ticket_cancel)
    a.add_argument("--ticket", required=True)
    a.add_argument("--holder", help="default: $KRANIAL_DEFAULT_HOLDER > config default_holder > OS user")
    a.add_argument("--outcome", choices=["BLOCKED", "FAIL"], default="BLOCKED")
    a.add_argument("--gate", choices=["REVIEWER", "LEAD", "HUMAN"], default="LEAD")
    a.add_argument("--inspector")
    a.add_argument("--verbatim")
    a.add_argument("--at")
    pr = sub.add_parser("parent", help="parent rollup")
    pr_sub = pr.add_subparsers(dest="parent_cmd", required=True)
    a = pr_sub.add_parser("rollup", help="read-only parent rollup from direct children")
    a.set_defaults(fn=cmd_parent_rollup)
    a.add_argument("--ticket", required=True)
    a.add_argument("--json", action="store_true")
    return p



def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        args.fn(args)
    except sqlite3.IntegrityError as exc:
        raise SystemExit(f"error: constraint — {exc}")
    except sqlite3.OperationalError as exc:
        raise SystemExit(f"error: {exc}")
    return 0

