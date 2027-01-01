"""kranial.adapter — OpenCode adapter: shell wrapper + pre-tool check.

Routing + argument guard only. No lease, fence, hash, gate, or seq logic
is re-derived here: the core (lifecycle / mcp_server) decides, exactly as
the MCP typed tools do. The wrapper exists because the shell path can
bypass MCP entirely and call ``kranial`` directly.

Layers (Gatekeeper consult, Step 3):
  1. OpenBot-mediated pre-tool check (primary): before a mutating tool
     call, run ``packet --ticket <id> --json`` (bounded, read-only) and
     assert an active unexpired lease held by this holder, a matching
     fence, and a latest checkpoint that is not terminal/gated-past.
     Fail-closed for mutations; fail-open for pure reads.
  2. Shell wrapper (secondary): route shell Kranial invocations through
     ``kranial project run --home <home> -- kranial <command>`` so the
     child resolves the project DB, never the live/default DB, and guard
     the arguments before the core runs.

The seven MCP typed tools (kranial_claim, kranial_heartbeat,
kranial_checkpoint, kranial_evidence, kranial_gate, kranial_verify,
kranial_packet) remain the canonical write path; this module governs
the shell path and neither layer substitutes for the other.
"""
from datetime import datetime, timezone

READ_ONLY_COMMANDS = frozenset({
    "packet", "verify", "status", "resume", "poll", "detect",
    "precedents", "ticket", "roles", "marker", "agent",
})
MUTATING_COMMANDS = frozenset({
    "claim", "heartbeat", "release", "close", "checkpoint", "gate",
    "evidence", "add-ticket",
})


def _flag_value(argv, name):
    for i, tok in enumerate(argv):
        if tok == name and i + 1 < len(argv):
            return argv[i + 1]
        if tok.startswith(name + "="):
            return tok.split("=", 1)[1]
    return None


def _has_flag(argv, name):
    return any(tok == name or tok.startswith(name + "=") for tok in argv)


def _command(argv):
    inner = list(argv)
    if inner and inner[0] == "kranial":
        inner = inner[1:]
    return inner[0] if inner else ""


def validate_guarded_args(argv):
    """Argument guard, checked before the core runs. Returns error strings."""
    cmd = _command(argv)
    errors = []
    if cmd == "checkpoint":
        if not _has_flag(argv, "--require-lease"):
            errors.append("checkpoint requires --require-lease")
        if _flag_value(argv, "--fence") is None:
            errors.append("checkpoint requires --fence <claim fence>")
    elif cmd == "gate":
        if _flag_value(argv, "--fence") is None:
            errors.append("gate requires --fence <claim fence>")
    elif cmd == "close":
        if _flag_value(argv, "--fence") is None:
            errors.append("close requires --fence <claim fence>")
    elif cmd == "evidence":
        if _flag_value(argv, "--fence") is None:
            errors.append("evidence add requires --fence <claim fence>")
    return errors


def route(argv, home):
    """Route a bare ``kranial <command>`` through ``project run``.

    Returns the argv to execute: the child resolves KRANIAL_HOME /
    KRANIAL_DB from ``home`` and never the live/default DB.
    """
    inner = list(argv)
    if inner and inner[0] == "kranial":
        inner = inner[1:]
    return ["kranial", "project", "run", "--home", str(home), "--",
            "kranial", *inner]


def _decision(allowed, kind, reason, *, fail_closed, packet=None):
    lease = (packet or {}).get("lease") if isinstance(packet, dict) else None
    return {
        "allowed": bool(allowed),
        "fail_closed": bool(fail_closed),
        "kind": kind,
        "reason": reason,
        "ticket": (packet or {}).get("ticket") if isinstance(packet, dict) else None,
        "lease_holder": lease.get("holder") if isinstance(lease, dict) else None,
        "lease_fence": lease.get("fence") if isinstance(lease, dict) else None,
        "lease_state": lease.get("state") if isinstance(lease, dict) else None,
    }


def _lease_expired(lease):
    if not isinstance(lease, dict):
        return True
    state = lease.get("state")
    if state:
        return state == "expired"
    expires_at = lease.get("expires_at")
    if not expires_at:
        return True
    try:
        return datetime.fromisoformat(expires_at) <= datetime.now(timezone.utc)
    except ValueError:
        return True


def _has_approved_gate(packet):
    gates = packet.get("gates") or []
    return bool(gates) and gates[-1].get("outcome") == "APPROVED"


def check_packet(packet, holder, fence=None, kind="mutation"):
    """Pure pre-tool decision from a ``packet --json`` dict.

    Reads are fail-open: a dead lease must not deadlock diagnosis.
    Mutations are fail-closed: no active lease, unknown/expired lease,
    wrong holder, missing or stale fence, or a terminal checkpoint with
    no APPROVED gate blocks the call before the core runs.
    """
    if kind == "read":
        return _decision(True, kind, "read-only: fail-open", fail_closed=False,
                         packet=packet)
    if not isinstance(packet, dict):
        return _decision(False, kind, "packet unavailable: fail-closed, "
                         "claim/reclaim first", fail_closed=True, packet=None)
    lease = packet.get("lease")
    if not lease:
        return _decision(False, kind, "unclaimed: no active lease; "
                         "claim first", fail_closed=True, packet=packet)
    if _lease_expired(lease):
        return _decision(False, kind, "lease expired; reclaim first",
                         fail_closed=True, packet=packet)
    if holder and lease.get("holder") != holder:
        return _decision(False, kind,
                         f"lease held by {lease.get('holder')!r}, "
                         f"not {holder!r}; claim/reclaim first",
                         fail_closed=True, packet=packet)
    if fence is None:
        return _decision(False, kind, "missing fence; pass the claim fence",
                         fail_closed=True, packet=packet)
    try:
        if int(fence) != int(lease.get("fence")):
            return _decision(False, kind,
                             f"stale fence {fence} != active fence "
                             f"{lease.get('fence')}; reclaim first",
                             fail_closed=True, packet=packet)
    except (TypeError, ValueError):
        return _decision(False, kind, f"invalid fence {fence!r}",
                         fail_closed=True, packet=packet)
    checkpoint = packet.get("latest_checkpoint") or {}
    terminal = (checkpoint.get("next_step") == "done"
                or checkpoint.get("state", {}).get("stage") == "done"
                or checkpoint.get("state", {}).get("next_step") == "done")
    if kind == "close" and not _has_approved_gate(packet):
        return _decision(False, kind, "gate-stop: close blocked, no APPROVED "
                         "gate row", fail_closed=True, packet=packet)
    if terminal and kind != "gate" and not _has_approved_gate(packet):
        return _decision(False, kind, "gate-stop: latest checkpoint is done "
                         "with no APPROVED gate row", fail_closed=True,
                         packet=packet)
    return _decision(True, kind, "active lease, holder and fence match",
                     fail_closed=True, packet=packet)


def pre_tool_check(db_path, ticket, holder, fence=None, kind="mutation"):
    """Run ``packet`` against ``db_path`` and decide via ``check_packet``.

    A packet error (unknown ticket, unreadable DB) is fail-closed for
    mutations and fail-open for reads.
    """
    from .db import db_conn
    from .lifecycle import build_packet
    try:
        with db_conn(db_path) as conn:
            packet = build_packet(conn, ticket, db_path=db_path)
    except BaseException as exc:  # SystemExit from build_packet included
        packet = None
        if kind != "read":
            return _decision(False, kind, f"packet error ({exc}); "
                             "fail-closed, claim/reclaim first",
                             fail_closed=True, packet=None)
        return _decision(True, kind, f"packet error ({exc}); read fail-open",
                         fail_closed=False, packet=None)
    return check_packet(packet, holder, fence=fence, kind=kind)


def cmd_adapter_check(args):
    from .config import _resolve_db
    decision = pre_tool_check(
        _resolve_db(args), args.ticket, args.holder,
        fence=getattr(args, "fence", None),
        kind=getattr(args, "kind", None) or "mutation")
    if getattr(args, "json", False):
        import json
        print(json.dumps(decision, sort_keys=True))
    elif decision["allowed"]:
        print(f"ALLOW {decision['kind']} ticket={decision['ticket']} "
              f"lease_holder={decision['lease_holder']} "
              f"fence={decision['lease_fence']}: {decision['reason']}")
    else:
        print(f"BLOCK {decision['kind']} ticket={decision['ticket']} "
              f"lease_holder={decision['lease_holder']} "
              f"fence={decision['lease_fence']}: {decision['reason']}")
    if not decision["allowed"]:
        raise SystemExit(2)
    return 0


def cmd_adapter_wrap(args):
    import sys
    from .config import _resolve_db
    command = list(getattr(args, "command", None) or [])
    if not command or command[0] == "--":
        command = command[1:]
    if not command:
        raise SystemExit("error: adapter wrap: command after -- is required")
    errors = validate_guarded_args(command)
    if errors:
        for error in errors:
            print(f"error: adapter guard: {error}", file=sys.stderr)
        raise SystemExit(2)
    ticket = getattr(args, "ticket", None) or _flag_value(command, "--ticket")
    holder = getattr(args, "holder", None) or _flag_value(command, "--holder")
    fence = getattr(args, "fence", None)
    if fence is None and _flag_value(command, "--fence") is not None:
        fence = int(_flag_value(command, "--fence"))
    cmd = _command(command)
    kind = "read" if cmd in READ_ONLY_COMMANDS else cmd or "mutation"
    db_path = _resolve_db(args)
    if ticket:
        decision = pre_tool_check(db_path, ticket, holder, fence=fence,
                                  kind=kind)
        if not decision["allowed"]:
            print(f"BLOCK {kind} ticket={ticket} "
                  f"lease_holder={decision['lease_holder']} "
                  f"fence={decision['lease_fence']}: {decision['reason']}",
                  file=sys.stderr)
            raise SystemExit(2)
    from .cli import main as cli_main
    return cli_main(["--db", str(db_path), *command])
