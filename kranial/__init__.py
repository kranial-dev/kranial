"""kranial — alpha CLI: leases, checkpoints, resume over the SQLite ledger.

Stdlib only. Fresh-install layout (all overridable, see README
"Fresh install"): home ~/.kranial (Windows: %USERPROFILE%\\.kranial),
config.json pointer at the home root, DB at data/kranial.sqlite
(per-project data/<project>.sqlite), shared/jobs/YYYY-MM-DD/<ticket>/,
backups/ and archives/. DB path resolution: --db, else $KRANIAL_DB,
else $KRANIAL_PROJECT_DB (adopt an existing DB, e.g.
<home>/data/kranial.sqlite), else config "db", else
<home>/data/kranial.sqlite. No Kranial-specific fresh defaults.

    python kranial.py migrate
    python kranial.py add-ticket --ticket T-XXX --assignee alice
    python kranial.py claim --ticket T-XXX --holder alice
    python kranial.py heartbeat --ticket T-XXX --holder alice
    python kranial.py release --ticket T-XXX --holder alice
    python kranial.py close --ticket T-XXX --holder alice --outcome PASS
    python kranial.py checkpoint --ticket T-XXX --holder alice --state-json '{...}' [--require-lease]
    python kranial.py resume --ticket T-XXX
    python kranial.py evidence add --ticket T-XXX --path <p> --kind report
    python kranial.py gate --ticket T-XXX --gate HUMAN --outcome APPROVED
        # --inspector omitted on HUMAN gates: uses the configured gatekeeper
        # name (gatekeeper_profile > $KRANIAL_GATEKEEPER > config
        # gatekeeper_name > HUMAN); explicit --inspector always wins.
    python kranial.py gatekeeper show
    python kranial.py gatekeeper rename --name <name>  # on the fly, history unchanged
    python kranial.py precedents "<fts5 query>"
    python kranial.py detect [--json]
    python kranial.py project setup --home DIR [--name NAME]
    python kranial.py project run --home DIR -- <command...>
    python kranial.py project env --home DIR
    python kranial.py cleanup preview [--home DIR] [--root DIR]... [--mode archive|delete] [--out FILE]
    python kranial.py cleanup execute --manifest FILE --mode archive|delete --confirm
    python kranial.py setup [--home DIR] [--force] [--dry-run]
    python kranial.py update [--confirm] [--dry-run] [--rollback] [--backup-dir DIR]
    python kranial.py archive [--out DIR] [--ticket T-XXX] [--dry-run]
    python kranial.py agent add --seat-id alice [--display-name ...] [--role ...]
    python kranial.py agent list [--json]
    python kranial.py agent show --seat-id alice
    python kranial.py stack capture [--json] [--home DIR]
    python kranial.py stack list [--json] [--limit N]
    python kranial.py stack show --id N
    python kranial.py dashboard [--out dashboard.html] [--json] [--limit N]
        [--heartbeat-threshold-minutes 30] [--age-threshold-hours 24] [--now ISO]
    python kranial.py dashboard serve [--port 8765] [--host 127.0.0.1]
        [--check] [--fallback] [--max-fallbacks 10] [--json]
        # canonical serve command; `dashboard --serve` is an identical alias;
        # port: --port > $KRANIAL_DASHBOARD_PORT > config dashboard_port > 8765;
        # host: --host > $KRANIAL_DASHBOARD_HOST > config dashboard_host >
        # 127.0.0.1; regenerates the dashboard read-only per request, POST
        # /cleanup releases expired leases only; --check probes only.
    python kranial.py uninstall [--confirm|--dry-run] [--purge-db]
        [--keep-config] [--soul PATH] [--json]
    python kranial.py roles list | roles show --role <role>
    python kranial.py roles topology --mode novice|veteran|solo|small|large|custom
    python kranial.py roles apply --mapping-json FILE [--dry-run | --confirm]
    python kranial.py ticket schema | ticket lint --file <ticket> [--json]

Lifecycle: detect reports hardware/stack (read-only), setup writes
defaults + migrates, update is gated (--confirm) and backs up before
migrating with rollback on failure, archive exports a verified snapshot.
v5 adds agent_profile (seat registry) and stack_snapshot (append-only
machine/stack captures reusing detect's read-only probes).
v6 adds the layered stack model (harness, runtime, endpoint, engine, model;
each name/version + provenance + confidence) to agent_profile and
stack_snapshot. Detection never infers an engine from a runtime binary:
unprobed layers stay 'unknown'.
v7 adds gatekeeper_profile (singleton: the configured final-gate person
name, default 'HUMAN') and relaxes ticket_gate: outcome gains REJECTED /
BLOCKED, inspector is free-form so `gate` can store the configured name.
History rows are copied verbatim; ticket rows are untouched.
v8 adds ticket.original_instructions / original_instructions_sha256:
the ticket's original instructions, stored verbatim by add-ticket and
surfaced (bounded, paged) only on explicit resume / trigger.
v9 adds the marker registry: registered seats and their managed
#kranial block versions, used by `marker setup/patch/migrate`.
v11 adds the cleanup audit ledger (cleanup_run / cleanup_entry) for
`cleanup preview` / `cleanup execute`; cleanup itself changes no other
behaviour and records its mode in the preview manifest.
v10 adds fencing tokens: a per-ticket monotonic high-water counter
and a fence column on lease/checkpoint/evidence/ticket_gate, issued
at claim and validated on every later write (0 = pre-v10 legacy).

Migrations live in migrations/ (v1..v11), applied forward-only and
idempotently by `migrate`, tracked in schema_migrations + PRAGMA user_version.
"""

import argparse
import getpass
import hashlib
import html
import json
import os
import platform
import re
import shutil
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .timeutil import SGT, now_sgt, _fmt_iso
from .config import default_db_path, _config_home, project_db_path, _default_holder, layout_dirs, load_config, default_config, resolve_setting, _config_for_args, _resolve_db, _resolve_holder
from .db import SQL_DIR, MIGRATIONS, SQLITE_HEADER, _check_db_header, connect, db_conn, user_version, migrate, _stamp, _sha256_file, _pending_migrations, _backup_db, _latest_backup, _restore_backup, _integrity, _KNOWN_TABLES, _table_counts, _require_ticket, _require_table, _active_lease, _has_column, _lease_fence, _validate_fence, _has_table, _ro_conn, _ro_conn_ctx
from .detect import LAYER_NAMES, LAYER_PROVENANCE, RUNTIME_BINARIES, PROBE_ROUTES, PROBE_TIMEOUT_SECONDS, detect_stack, _layer, _human_bytes, _probe_http, _default_basalt_config, _read_basalt_config, _detect_runtimes, _endpoint_candidates, _detect_layers, cmd_detect, RECIPE_VERSION, VRAM_TIERS, _gpu_vendor, _is_blackwell, _is_rdna4, _is_rdna3, _parse_version_int, probe_gpus, detect_hardware, decide_engine, default_model_for_vram, _step, _prereq, _recipe_basalt, _recipe_radiance, _recipe_brilliance, build_recipe_plan, _render_plan, _load_hardware_json
from .lifecycle import ORIGINAL_INSTRUCTIONS_PREVIEW_CHARS, CHECKPOINT_PAGE_SIZE, DEFAULT_GATEKEEPER, _gatekeeper_from_db, _store_gatekeeper_profile, resolve_gatekeeper_name, _ask_gatekeeper_name, cmd_gatekeeper_show, cmd_gatekeeper_rename, cmd_migrate, cmd_status, _bound_instructions, _instructions_conflict, cmd_add_ticket, cmd_claim, cmd_heartbeat, _write_checkpoint, cmd_release, cmd_close, POLICY_LEVELS, DEFAULT_POLICY, normalize_policy, validate_policy, validate_batch_steps, cmd_checkpoint, cmd_resume, PACKET_DEFAULT_MAX_CHARS, PACKET_MIN_MAX_CHARS, _packet_next_commands, build_packet, _render_packet_text, cmd_packet, VERIFY_DEFAULT_TIMEOUT_SECONDS, VERIFY_DEFAULT_MAX_OUTPUT, _verify_check, _acceptance_commands, build_verify, cmd_verify, cmd_ticket_checkpoints, cmd_evidence_add, cmd_gate, _fts_query, cmd_precedents, derived_status, status_dimensions, build_profile, cmd_profile_show, cmd_ticket_new
from .agents import _agent_layers_from_args, cmd_agent_add, _agent_rows, cmd_agent_list, cmd_agent_show, _ram_bytes, _gpu_probe, _engine_probe, _kranial_version, capture_stack, cmd_stack_capture, cmd_stack_list, cmd_stack_show, _registered_seat_ids
from .dashboard import _parse_iso, _age_str, _dashboard_data, _esc, _table, _render_dashboard, cmd_dashboard, DASHBOARD_PORT_MIN, DASHBOARD_PORT_MAX, DASHBOARD_PORT_DEFAULT, DASHBOARD_HOST_DEFAULT, resolve_dashboard_port, resolve_dashboard_host, _port_available, check_dashboard_port, _dashboard_handler, dashboard_server, _dashboard_serve, cmd_dashboard_serve, _metrics_data, _metrics_diff, _render_metrics, cmd_metrics, _sweep_findings, _do_sweep, cmd_sweep, _guide_source, _guide_dest, cmd_guide_install, cmd_guide_show, cmd_guide_path
from .setup import cmd_setup, cmd_update, cmd_archive, _known_soul_paths, _known_marker_paths, _uninstall, cmd_uninstall
from .roles import ROLE_CONTRACTS, TICKET_FIELDS, TICKET_HEADER_RE, TICKET_KINDS, STRUCTURED_TICKET_KEYS, STRUCTURED_TICKET_INVENTED_KEYS, validate_structured_ticket, lint_ticket_text, novice_topology, UPGRADE_NO_LOSS, _MODEL_TIERS, PRESETS, PRESET_ORDER, preset_topology, _propose_role, veteran_proposal, cmd_roles_list, cmd_roles_show, cmd_roles_topology, _load_mapping, cmd_roles_apply, cmd_ticket_schema, cmd_ticket_lint
from .marker_cli import _marker_row, _marker_variables_from_row, _existing_block_role, _resolve_marker_role, _save_marker_registry, _print_marker_result, cmd_marker_show, cmd_marker_setup, cmd_marker_patch, cmd_marker_migrate, cmd_marker_uninstall
from .project import _project_home_resolved, _project_db_path, _project_home_ready, cmd_project_setup, cmd_project_env, cmd_project_run
from .cleanup import cmd_cleanup_preview, cmd_cleanup_execute
from .cli import build_parser, main

# Submodule imports bind each submodule as a package attribute; drop
# those bindings so dir(kranial) matches the pre-split facade exactly.
for _name in ("timeutil", "config", "db", "detect", "lifecycle", "agents",
              "dashboard", "setup", "roles", "marker_cli", "project", "cli", "cleanup"):
    globals().pop(_name, None)
del _name

if __name__ == "__main__":
    sys.exit(main())
