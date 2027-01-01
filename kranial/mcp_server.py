"""kranial.mcp_server — stdio JSON-RPC MCP server (Part A, stdlib only).

Adaptation layer only: builds an argparse ``Namespace`` exactly as
``kranial/cli.py`` defines it for each subcommand, captures the core
``cmd_*`` stdout, and converts ``SystemExit`` into a structured
JSON-RPC tool error. No lease, fence, hash, gate, or seq logic is
re-derived here; read tools reuse ``build_packet`` / ``build_verify``
directly on a ``db_conn`` opened with the CLI's DB resolution.

Transport: newline-delimited JSON-RPC over stdio, local only. No
network listener. Identity is self-declared: ``holder`` (and
``inspector`` on gates) is a recorded claim, not authentication — the
trust boundary is the process/file permissions on the laptop.
"""
import argparse
import contextlib
import io
import json
import re
import sys

from .config import _resolve_db
from .db import db_conn
from .lifecycle import (
    PACKET_DEFAULT_MAX_CHARS,
    VERIFY_DEFAULT_MAX_OUTPUT,
    VERIFY_DEFAULT_TIMEOUT_SECONDS,
    build_packet,
    build_verify,
    cmd_checkpoint,
    cmd_claim,
    cmd_evidence_add,
    cmd_heartbeat,
    cmd_gate,
)

SERVER_NAME = "kranial"
SERVER_VERSION = "0.1.0a23"
PROTOCOL_VERSION = "2024-11-05"

_FENCE_RE = re.compile(r"fence=(\d+)")


# ---------------------------------------------------------------------------
# Tool schemas (holder is required on all seven)
# ---------------------------------------------------------------------------

def _string(desc, **extra):
    spec = {"type": "string", "description": desc}
    spec.update(extra)
    return spec


_HOLDER = _string(
    "Self-declared holder/seat name (required on every tool). Recorded "
    "claim, not authentication: anyone able to spawn or write to the "
    "stdio server can claim any seat. On write tools it goes through "
    "the core's resolution/lease checks; on read tools it is "
    "presence/audit only and creates no lease.")


def _schema(properties, required):
    return {"type": "object", "properties": properties,
            "required": required, "additionalProperties": False}


TOOL_DEFINITIONS = [
    {
        "name": "kranial_claim",
        "description": (
            "Claim a ticket lease. Use first on every fresh ticket, "
            "before any other work. Pass the ticket's per-ticket override "
            "here (ttl_seconds) when the ticket states its own TTL. Returns the fence issued by the "
            "core (parsed from its output, never computed here); pass "
            "that fence unchanged on every later checkpoint, evidence, "
            "and gate write. Fails if another holder owns an unexpired "
            "lease."),
        "inputSchema": _schema(
            {
                "ticket": _string("Ticket id, e.g. T-XXX."),
                "holder": _HOLDER,
                "ttl_seconds": {"type": "integer",
                                "description": "Lease TTL in seconds (default: "
                                               "KRANIAL_LEASE_TTL_SECONDS > config > 900)."},
                "at": _string("Optional ISO timestamp for the claim instant."),
            },
            ["ticket", "holder"]),
    },
    {
        "name": "kranial_heartbeat",
        "description": (
            "Renew the lease on a live ticket (liveness only: no step "
            "completed, no checkpoint row). Use during long awake silent "
            "steps — generation or sleep waits where the agent is alive "
            "but cannot checkpoint. Holder-only; fails on an expired "
            "lease (reclaim first — that failure is the takeover "
            "signal). Pass the claim fence; it is validated if given and "
            "never changed."),
        "inputSchema": _schema(
            {
                "ticket": _string("Ticket id, e.g. T-XXX."),
                "holder": _HOLDER,
                "ttl_seconds": {"type": "integer",
                                "description": "Lease TTL in seconds (default: "
                                               "KRANIAL_LEASE_TTL_SECONDS > config > 900). "
                                               "Pass the ticket's per-ticket override "
                                               "here on every heartbeat."},
                "fence": {"type": "integer",
                          "description": "Fence from claim; validated if given, "
                                         "never changed. Recommended: an un-fenced "
                                         "heartbeat cannot detect a superseded claim."},
                "at": _string("Optional ISO timestamp for the heartbeat instant."),
            },
            ["ticket", "holder"]),
    },
    {
        "name": "kranial_checkpoint",
        "description": (
            "Record a checkpoint after a completed step (never mid-step, "
            "never before compaction). Use after every completed step "
            "under standard policy; light policy only at end/milestones, "
            "batch only for several completed micro-steps. Light policy "
            "requires \"milestone\": true or terminal stage/next_step "
            "\"done\" (re-issue the same call plus \"milestone\": true, "
            "never drop policy). State must "
            "carry a non-blank next_step (preferred) or stage; the "
            "server passes state through and never synthesises one. "
            "Pass require_lease=true and the claim fence on every "
            "ticket checkpoint."),
        "inputSchema": _schema(
            {
                "ticket": _string("Ticket id, e.g. T-XXX."),
                "holder": _HOLDER,
                "state": {"type": "object",
                          "description": "Checkpoint state JSON object, "
                                         "passed through verbatim to the "
                                         "core (exactly one of state or "
                                         "state_file)."},
                "state_file": _string("Path to a JSON state file "
                                      "(exactly one of state or state_file)."),
                "fence": {"type": "integer",
                          "description": "Fence from claim; pass unchanged "
                                         "on every write. A missing/older "
                                         "fence on a fenced lease is a "
                                         "stale-write rejection: reclaim "
                                         "and resume, never retry with the "
                                         "old fence."},
                "require_lease": {"type": "boolean",
                                  "description": "Reject if no active, "
                                                 "unexpired lease for holder."},
                "seq": {"type": "integer",
                        "description": "Explicit seq (never pass manually; "
                                       "defaults to MAX(seq)+1 under a lock)."},
                "policy": {"type": "string",
                           "enum": ["light", "batch", "standard"],
                           "description": "Worker-chosen checkpoint policy "
                                          "(uncertain: standard). May also "
                                          "be set inside state; both must "
                                          "agree. Light requires "
                                          "\"milestone\": true or terminal "
                                          "stage/next_step \"done\"."},
                "batch_steps": {"type": "array",
                                "description": "Completed micro-steps "
                                               "(each {\"id\": ..., "
                                               "\"status\": \"done\"}), "
                                               "recorded atomically."},
                "evidence_file": {"type": "array", "items": {"type": "string"},
                                  "description": "Files to record as "
                                                 "evidence in the same call "
                                                 "(bytes/sha256 computed "
                                                 "from the file by the core)."},
                "evidence_kind": {"type": "string",
                                  "description": "Kind for all "
                                                 "evidence_file entries "
                                                 "(default: report)."},
                "ttl_seconds": {"type": "integer",
                                "description": "Lease renewal TTL when "
                                               "evidence_file is given."},
            },
            ["ticket", "holder"]),
    },
    {
        "name": "kranial_evidence",
        "description": (
            "Record evidence for an existing file as it is produced. "
            "bytes/sha256 are computed by the core from the file itself; "
            "caller-supplied bytes/sha256 are only validated against "
            "them. Use after producing an artifact worth proving. A "
            "missing/non-file path fails. Fence, when given, is passed "
            "through unchanged."),
        "inputSchema": _schema(
            {
                "ticket": _string("Ticket id, e.g. T-XXX."),
                "path": _string("Exact path of the evidence file."),
                "kind": _string("Evidence kind, e.g. report, raw, extract, "
                                "preview, qa, screenshot, log."),
                "holder": _HOLDER,
                "fence": {"type": "integer",
                          "description": "Fence from claim (passed through "
                                         "unchanged)."},
                "bytes": {"type": "integer",
                          "description": "Optional caller-supplied byte "
                                         "count; validated against computed."},
                "sha256": _string("Optional caller-supplied sha256; "
                                  "validated against computed."),
                "width": {"type": "integer"},
                "height": {"type": "integer"},
                "opaque": {"type": "integer"},
                "bbox": _string("Optional bounding box for visual evidence."),
                "in_repo": {"type": "boolean",
                            "description": "Evidence is committed in-repo."},
                "committed_sha": _string("Commit sha, with in_repo."),
            },
            ["ticket", "path", "kind", "holder"]),
    },
    {
        "name": "kranial_gate",
        "description": (
            "Record a gate verdict. Use REVIEWER first (inspection), "
            "then the ticket's named gate; HUMAN is reserved for the "
            "human final gate, verbatim. The core validates fence + "
            "unexpired lease, not holder: the inspector is a separate "
            "seat from the claim holder. With an active lease, an "
            "APPROVED HUMAN/REVIEWER/LEAD gate requires an explicit "
            "inspector distinct from the claim holder. Driver-recorded "
            "gates use a named inspector (e.g. driver-inspector), never "
            "HUMAN. No holder check is added by this server."),
        "inputSchema": _schema(
            {
                "ticket": _string("Ticket id, e.g. T-XXX."),
                "holder": _HOLDER,
                "gate": {"type": "string",
                         "enum": ["REVIEWER", "LEAD", "HUMAN"]},
                "outcome": {"type": "string",
                            "enum": ["APPROVED", "REJECTED", "BLOCKED", "FAIL"]},
                "inspector": _string("Recorded claim, not authentication. "
                                     "Defaults: HUMAN -> configured "
                                     "gatekeeper name; REVIEWER -> "
                                     "reviewer; LEAD -> lead."),
                "fence": {"type": "integer",
                          "description": "Fence from claim; validates "
                                         "fence + unexpired lease, not holder."},
                "at": _string("Optional ISO timestamp for the gate row."),
                "verbatim": _string("Verbatim decision text (mandatory "
                                    "for HUMAN outcomes)."),
                "decision_md_anchor": _string("STATE/DECISIONS.md anchor."),
            },
            ["ticket", "holder", "gate", "outcome"]),
    },
    {
        "name": "kranial_verify",
        "description": (
            "Read-only auto-verify. Use after the worker reports done "
            "(the driver verifies itself before dispatching dependents) "
            "and after fixing a failure. Re-hashes evidence, checks the "
            "checkpoint seq chain, state hashes, lease/fence state, and "
            "gate state. Writes nothing and renews nothing. ok=false "
            "with a pending gate state blocks dependents exactly as a "
            "failure does. By default nothing is executed; run_checks "
            "runs only commands recorded as acceptance checks from a "
            "trusted source."),
        "inputSchema": _schema(
            {
                "ticket": _string("Ticket id, e.g. T-XXX."),
                "holder": _HOLDER,
                "run_checks": {"type": "boolean",
                               "description": "Execute recorded acceptance "
                                              "checks (default: false)."},
                "timeout": {"type": "integer",
                            "description": "Per acceptance-check timeout "
                                           "in seconds (default: 30)."},
                "max_output": {"type": "integer",
                               "description": "Bounded output tail kept "
                                              "per failed check (default: 500)."},
            },
            ["ticket", "holder"]),
    },
    {
        "name": "kranial_packet",
        "description": (
            "Bounded, deterministic prebuilt packet for a fresh or "
            "compaction session: latest checkpoint only (seq/hash/next "
            "step), lease/fence state, evidence refs only (path + "
            "computed hash, never contents), and exact next "
            "claim/checkpoint/evidence/packet commands. Side-effect-"
            "free: holder is required for presence/audit only and "
            "creates no lease."),
        "inputSchema": _schema(
            {
                "ticket": _string("Ticket id, e.g. T-XXX."),
                "holder": _HOLDER,
                "max_chars": {"type": "integer",
                              "description": "Bound on rendered output "
                                             f"chars (default: {PACKET_DEFAULT_MAX_CHARS})."},
                "instructions_limit": {"type": "integer",
                                       "description": "Original-instructions "
                                                      "page size in chars."},
                "instructions_offset": {"type": "integer",
                                        "description": "Char offset into "
                                                       "stored original instructions."},
            },
            ["ticket", "holder"]),
    },
]

_TOOLS = {t["name"]: t for t in TOOL_DEFINITIONS}


# ---------------------------------------------------------------------------
# Adaptation layer
# ---------------------------------------------------------------------------

def _base_namespace(db, home):
    """Namespace attrs shared by every cmd_*: DB/home resolution only."""
    ns = argparse.Namespace()
    ns.db = db
    ns.home = home
    return ns


def _run_cmd(fn, ns):
    """Call a core cmd_* with stdout captured; SystemExit -> (code, text)."""
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            fn(ns)
    except SystemExit as exc:
        return exc.code, buf.getvalue()
    except Exception as exc:  # core errors surface as tool errors, not crashes
        return 1, f"error: {type(exc).__name__}: {exc}"
    return 0, buf.getvalue()


def _tool_result(text, *, is_error=False, structured=None):
    result = {"content": [{"type": "text", "text": text.strip() or ""}],
              "isError": bool(is_error)}
    if structured is not None:
        result["structuredContent"] = structured
    return result


def _tool_error(text):
    return {"content": [{"type": "text", "text": text.strip() or "error"}],
            "isError": True}


def _require(args, *names):
    for name in names:
        value = args.get(name)
        if value is None or (isinstance(value, str) and not value.strip()):
            return f"error: missing required argument: {name}"
    return None


# Each builder mirrors the cli.py parser defaults for its subcommand.

def _dispatch_claim(args, db, home):
    err = _require(args, "ticket", "holder")
    if err:
        return _tool_error(err)
    ns = _base_namespace(db, home)
    ns.ticket, ns.holder = args["ticket"], args["holder"]
    ns.ttl_seconds, ns.at = args.get("ttl_seconds"), args.get("at")
    code, out = _run_cmd(cmd_claim, ns)
    if code not in (0, None):
        return _tool_error(out or "error: claim failed")
    try:
        from .lifecycle import seat_check_report as _scr
        out = out.rstrip() + "\n" + _scr(args["holder"], home=home)
    except Exception:
        pass
    match = _FENCE_RE.search(out)
    structured = {"output": out.strip()}
    if match:
        structured["fence"] = int(match.group(1))
    return _tool_result(out, structured=structured)


def _dispatch_heartbeat(args, db, home):
    err = _require(args, "ticket", "holder")
    if err:
        return _tool_error(err)
    ns = _base_namespace(db, home)
    ns.ticket, ns.holder = args["ticket"], args["holder"]
    ns.ttl_seconds, ns.fence, ns.at = (args.get("ttl_seconds"),
                                       args.get("fence"), args.get("at"))
    code, out = _run_cmd(cmd_heartbeat, ns)
    return _tool_result(out, is_error=code not in (0, None)) if out else \
        _tool_error("error: heartbeat failed")


def _dispatch_checkpoint(args, db, home):
    err = _require(args, "ticket", "holder")
    if err:
        return _tool_error(err)
    if bool(args.get("state")) == bool(args.get("state_file")):
        return _tool_error("error: exactly one of state / state_file is required")
    ns = _base_namespace(db, home)
    ns.ticket, ns.holder = args["ticket"], args["holder"]
    ns.state_file = args.get("state_file")
    ns.state_json = (json.dumps(args["state"]) if args.get("state") else None)
    ns.seq = args.get("seq")
    ns.fence = args.get("fence")
    ns.require_lease = bool(args.get("require_lease", False))
    ns.evidence_file = args.get("evidence_file") or None
    ns.evidence_kind = args.get("evidence_kind") or "report"
    ns.ttl_seconds = args.get("ttl_seconds")
    ns.json = False
    ns.policy = args.get("policy")
    ns.batch_steps_file = None
    ns.batch_steps_json = (json.dumps(args["batch_steps"])
                           if args.get("batch_steps") else None)
    code, out = _run_cmd(cmd_checkpoint, ns)
    if out:
        try:
            from .lifecycle import seat_check_report as _scr
            out = out.rstrip() + "\n" + _scr(args["holder"], home=home)
        except Exception:
            pass
    return _tool_result(out, is_error=code not in (0, None)) if out else \
        _tool_error("error: checkpoint failed")


def _dispatch_evidence(args, db, home):
    err = _require(args, "ticket", "path", "kind", "holder")
    if err:
        return _tool_error(err)
    ns = _base_namespace(db, home)
    ns.ticket, ns.path, ns.kind = args["ticket"], args["path"], args["kind"]
    ns.holder = args["holder"]
    ns.bytes, ns.sha256 = args.get("bytes"), args.get("sha256")
    ns.width, ns.height = args.get("width"), args.get("height")
    ns.opaque, ns.bbox = args.get("opaque"), args.get("bbox")
    ns.in_repo = bool(args.get("in_repo", False))
    ns.committed_sha = args.get("committed_sha")
    ns.fence = args.get("fence")
    code, out = _run_cmd(cmd_evidence_add, ns)
    return _tool_result(out, is_error=code not in (0, None)) if out else \
        _tool_error("error: evidence failed")


def _dispatch_gate(args, db, home):
    err = _require(args, "ticket", "holder", "gate", "outcome")
    if err:
        return _tool_error(err)
    ns = _base_namespace(db, home)
    ns.ticket, ns.gate, ns.outcome = args["ticket"], args["gate"], args["outcome"]
    # Gate core validates fence + unexpired lease, NOT holder: the
    # holder arg is required for presence/audit only and is not passed
    # on (no holder check added by the server).
    ns.inspector = args.get("inspector")
    ns.at = args.get("at")
    ns.verbatim = args.get("verbatim")
    ns.decision_md_anchor = args.get("decision_md_anchor")
    ns.fence = args.get("fence")
    code, out = _run_cmd(cmd_gate, ns)
    return _tool_result(out, is_error=code not in (0, None)) if out else \
        _tool_error("error: gate failed")


def _dispatch_verify(args, db, home):
    err = _require(args, "ticket", "holder")
    if err:
        return _tool_error(err)
    ns = _base_namespace(db, home)  # holder: presence/audit only, no lease
    try:
        with db_conn(_resolve_db(ns)) as conn:
            result = build_verify(
                conn, args["ticket"],
                run_checks=bool(args.get("run_checks", False)),
                timeout=args.get("timeout") or VERIFY_DEFAULT_TIMEOUT_SECONDS,
                max_output=(args["max_output"] if args.get("max_output") is not None
                            else VERIFY_DEFAULT_MAX_OUTPUT))
    except Exception as exc:
        return _tool_error(f"error: {type(exc).__name__}: {exc}")
    text = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True)
    return _tool_result(text, is_error=not result.get("ok"), structured=result)


def _dispatch_packet(args, db, home):
    err = _require(args, "ticket", "holder")
    if err:
        return _tool_error(err)
    ns = _base_namespace(db, home)  # holder: presence/audit only, no lease
    try:
        db_path = _resolve_db(ns)
        with db_conn(db_path) as conn:
            packet = build_packet(
                conn, args["ticket"],
                max_chars=(args.get("max_chars") or PACKET_DEFAULT_MAX_CHARS),
                instructions_limit=args.get("instructions_limit"),
                instructions_offset=args.get("instructions_offset") or 0,
                db_path=db_path)
    except Exception as exc:
        return _tool_error(f"error: {type(exc).__name__}: {exc}")
    return _tool_result(json.dumps(packet, ensure_ascii=False, indent=2,
                                   sort_keys=True),
                        structured=packet)


_DISPATCH = {
    "kranial_claim": _dispatch_claim,
    "kranial_heartbeat": _dispatch_heartbeat,
    "kranial_checkpoint": _dispatch_checkpoint,
    "kranial_evidence": _dispatch_evidence,
    "kranial_gate": _dispatch_gate,
    "kranial_verify": _dispatch_verify,
    "kranial_packet": _dispatch_packet,
}


# ---------------------------------------------------------------------------
# JSON-RPC loop
# ---------------------------------------------------------------------------

def _rpc_result(msg_id, result):
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _rpc_error(msg_id, code, message):
    return {"jsonrpc": "2.0", "id": msg_id,
            "error": {"code": code, "message": message}}


def _handle(request, db, home):
    method = request.get("method")
    msg_id = request.get("id")
    params = request.get("params") or {}
    if msg_id is None:  # notification: never answered
        return None
    if method == "initialize":
        return _rpc_result(msg_id, {
            "protocolVersion": params.get("protocolVersion", PROTOCOL_VERSION),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        })
    if method == "ping":
        return _rpc_result(msg_id, {})
    if method == "tools/list":
        return _rpc_result(msg_id, {"tools": TOOL_DEFINITIONS})
    if method == "tools/call":
        name = params.get("name")
        tool_args = params.get("arguments") or {}
        if name not in _DISPATCH:
            return _rpc_error(msg_id, -32602, f"unknown tool: {name}")
        schema = _TOOLS[name]["inputSchema"]
        for required in schema.get("required", []):
            if required not in tool_args or tool_args.get(required) in (None, ""):
                return _rpc_error(msg_id, -32602,
                                  f"missing required argument: {required}")
        try:
            return _rpc_result(msg_id, _DISPATCH[name](tool_args, db, home))
        except Exception as exc:  # a tool must never crash the server
            return _rpc_result(msg_id, _tool_error(f"error: {type(exc).__name__}: {exc}"))
    return _rpc_error(msg_id, -32601, f"unknown method: {method}")


def serve(db=None, home=None, *, stdin=None, stdout=None):
    """Run the newline-delimited JSON-RPC loop until stdin EOF (exit 0)."""
    stdin = stdin if stdin is not None else sys.stdin
    stdout = stdout if stdout is not None else sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError as exc:
            stdout.write(json.dumps(_rpc_error(None, -32700,
                                               f"parse error: {exc}")) + "\n")
            stdout.flush()
            continue
        try:
            response = _handle(request, db, home)
        except Exception as exc:  # keep the loop alive on any handler bug
            response = _rpc_error(request.get("id"), -32603,
                                  f"internal error: {exc}")
        if response is not None:
            stdout.write(json.dumps(response) + "\n")
            stdout.flush()
    return 0


def cmd_mcp(args):
    # Session start: apply rendered seat files before serving (best-effort).
    try:
        from .render_cli import apply_all_seats
        for _name, _code in apply_all_seats(
                getattr(args, "home", None) or ".", getattr(args, "db", None) or ""):
            print(f"render apply {_name}: exit {_code}", file=sys.stderr)
    except Exception as _exc:
        print(f"render apply (session start) skipped: {_exc}", file=sys.stderr)
    raise SystemExit(serve(getattr(args, "db", None), getattr(args, "home", None)))
