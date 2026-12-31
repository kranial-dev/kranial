#!/usr/bin/env python3
"""Deterministic driver poll for Kranial project tickets.

Detection loop is code only -- no model in it. Poll sources: GET /v1/agents
(status / turnStartedAt / queuedMessages) + project DB open tickets with
lease heartbeat_at/expires_at and checkpoint age + /pending when an agent
is non-ready. The DB is opened read-only (mode=ro) and never held across
the poll interval.

Cadence: ACTIVE_POLL_SECONDS when any active (non-standing) ticket is
open, IDLE_POLL_SECONDS when none are. Standing tickets are a
long-cadence class: excluded from the active count so the poll can idle.
Quiet hours QUIET_START_HOUR_SGT..QUIET_END_HOUR_SGT (Asia/Singapore,
computed from UTC): active (OPEN, non-standing) tickets keep
polling+recovery; standing tickets are log-only.

Detectors: stalled mid-turn, parked-idle, never-claimed, stale waits.
Safeguards: fresh heartbeat left alone however long; per-ticket TTL
override respected (judged from the ticket's TTL, not the 900 s
default); checkpoint-progress check before any restart; bounded
restarts (MAX_RESTARTS, then escalate with history); identical-stall
signature stops re-action; needs-person escalates immediately and is
never auto-answered; interrupt ownership-scoped (agent working on the
ticket), reclaim + fence-bounce as fallback only.

Overnight-approved marker (checkable): latest checkpoint state JSON
"overnight_approved": true, or a line "overnight_approved: true" in
the ticket's original instructions. Standing marker likewise:
checkpoint state "standing": true or instructions line "standing: true".
Per-ticket TTL: latest checkpoint state "ttl_seconds" (int > 0),
else DEFAULT_TICKET_TTL_SECONDS. Wait state: latest checkpoint state
"waiting_for" (counterpart ticket id) + "wait_status": "open".
Dispatch age for never-claimed is measured from ticket.created_date
(date granularity -- see report note).

Stdlib only. Dry-run: --dry-run --db <scratch> [--now ISO]
[--agents-json file] prints one structured JSON log line and writes
nothing. Without --dry-run, --config is required (base_url/token from
existing project config/routine files); a missing config is a stop,
never a fallback -- values are never printed (presence/length only).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

from .db import _ro_conn_ctx

# Named thresholds (pinned -- see tests; do not inline magic numbers).
ACTIVE_POLL_SECONDS = 60
IDLE_POLL_SECONDS = 3600
QUIET_START_HOUR_SGT = 2
QUIET_END_HOUR_SGT = 5
DEFAULT_TICKET_TTL_SECONDS = 900
PARKED_IDLE_SECONDS = 900
NEVER_CLAIMED_BUDGET_SECONDS = 1200
MAX_RESTARTS = 2

try:
    SGT = ZoneInfo("Asia/Singapore")
except Exception:  # no tzdata on host: SGT is fixed UTC+8, no DST
    SGT = timezone(timedelta(hours=8))
TERMINAL_STATUSES = ("PASS",)
READY_STATUSES = ("ready", "working")


class PollConfigError(Exception):
    """Missing/invalid config: stop, do not invent a fallback."""


def parse_ts(value):
    """Parse an ISO timestamp to an aware datetime. Naive -> UTC."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _age(now, ts):
    if ts is None:
        return None
    return (now - ts).total_seconds()


# ---------------------------------------------------------------- snapshots

@dataclass
class LeaseInfo:
    holder: str
    heartbeat_at: datetime | None
    expires_at: datetime | None
    fence: int = 0
    released: bool = False


@dataclass
class TicketSnapshot:
    ticket_id: str
    assignee: str = ""
    status: str = "OPEN"
    created_at: datetime | None = None
    instructions: str = ""
    lease: LeaseInfo | None = None
    latest_checkpoint_at: datetime | None = None
    checkpoint_state: dict = field(default_factory=dict)
    latest_gate: dict | None = None  # {"gate": str, "outcome": str, "at": datetime|None}

    def ticket_ttl_seconds(self):
        ttl = self.checkpoint_state.get("ttl_seconds")
        if isinstance(ttl, int) and not isinstance(ttl, bool) and ttl > 0:
            return ttl
        return DEFAULT_TICKET_TTL_SECONDS

    def _marker(self, key):
        if self.checkpoint_state.get(key) is True:
            return True
        for line in (self.instructions or "").splitlines():
            if line.strip() == f"{key}: true":
                return True
        return False

    def is_standing(self):
        return self._marker("standing")

    def is_overnight_approved(self):
        return self._marker("overnight_approved")

    def is_active_ticket(self):
        return self.status == "OPEN" and not self.is_standing()

    def wait_counterpart(self):
        """(counterpart_id, is_open) from checkpoint state, else (None, False)."""
        target = self.checkpoint_state.get("waiting_for")
        if isinstance(target, str) and target and self.checkpoint_state.get("wait_status") == "open":
            return target, True
        return None, False


@dataclass
class AgentSnapshot:
    agent_id: str
    status: str = "unknown"  # e.g. ready | working | needs-person | ...
    turn_started_at: datetime | None = None
    queued_messages: int = 0
    needs_person: bool = False


@dataclass
class Action:
    ticket_id: str
    kind: str          # stalled | parked-idle | never-claimed | stale-wait | needs-person
    action: str        # reclaim_resume | resume_nudge | interrupt_redispatch | cancel_resume | escalate | leave_alone | log_only
    reason: str
    signature: str = ""
    restart_count: int = 0

    def to_dict(self):
        return {
            "ticket_id": self.ticket_id,
            "kind": self.kind,
            "action": self.action,
            "reason": self.reason,
            "signature": self.signature,
            "restart_count": self.restart_count,
        }


# --------------------------------------------------------------------- DB

def read_tickets(db_path):
    """Read open-relevant tickets from the project DB, read-only."""
    path = Path(db_path)
    if not path.is_file():
        raise PollConfigError(f"db not found: {db_path}")
    with _ro_conn_ctx(path) as conn:
        tickets = {}
        # Row layout: (id, assignee, status, created_date, original_instructions)
        for row in conn.execute(
            "SELECT id, assignee, status, created_date, original_instructions "
            "FROM ticket ORDER BY created_date, id"
        ):
            created = parse_ts(row[3] + "T00:00:00+00:00") if row[3] else None
            tickets[row[0]] = TicketSnapshot(
                ticket_id=row[0], assignee=row[1] or "", status=row[2] or "OPEN",
                created_at=created, instructions=row[4] or "",
            )
        for row in conn.execute(
            "SELECT ticket_id, holder, heartbeat_at, expires_at, released_at, fence "
            "FROM lease ORDER BY id"
        ):
            snap = tickets.get(row[0])
            if snap is not None:  # latest row wins (ORDER BY id)
                snap.lease = LeaseInfo(
                    holder=row[1] or "",
                    heartbeat_at=parse_ts(row[2]),
                    expires_at=parse_ts(row[3]),
                    fence=row[5] or 0,
                    released=row[4] is not None,
                )
        for row in conn.execute(
            "SELECT ticket_id, state_json, created_at FROM checkpoint ORDER BY ticket_id, seq"
        ):
            snap = tickets.get(row[0])
            if snap is not None:
                try:
                    state = json.loads(row[1]) if row[1] else {}
                except (ValueError, TypeError):
                    state = {}
                snap.checkpoint_state = state if isinstance(state, dict) else {}
                snap.latest_checkpoint_at = parse_ts(row[2])
        for row in conn.execute(
            "SELECT ticket_id, gate, outcome, at FROM ticket_gate ORDER BY id"
        ):
            snap = tickets.get(row[0])
            if snap is not None:
                snap.latest_gate = {"gate": row[1], "outcome": row[2], "at": parse_ts(row[3])}
    return list(tickets.values())


def counterpart_done(snap):
    """Done = PASS status, or an APPROVED latest gate, or latest
    checkpoint state stage/next_step 'done'. DB/packet data only."""
    if snap is None:
        return False
    if snap.status in TERMINAL_STATUSES:
        return True
    if snap.latest_gate and snap.latest_gate.get("outcome") == "APPROVED":
        return True
    state = snap.checkpoint_state or {}
    return state.get("stage") == "done" or state.get("next_step") == "done"


# ------------------------------------------------------------------ HTTP

def _get_json(url, token):
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def load_credentials(url_file=None, token_file=None):
    """Read base_url/token from files (automation/url, automation/token).
    Returns (base_url, token) or (None, None) when a file is absent.
    Values are never printed/logged; callers use describe_credentials."""
    base_url = token = None
    if url_file:
        try:
            base_url = Path(url_file).read_text(encoding="utf-8").strip() or None
        except OSError:
            base_url = None
    if token_file:
        try:
            token = Path(token_file).read_text(encoding="utf-8").strip() or None
        except OSError:
            token = None
    return base_url, token


def describe_credentials(base_url, token):
    """Presence/length only -- never values."""
    return {
        "base_url_present": bool(base_url),
        "base_url_length": len(base_url or ""),
        "token_present": bool(token),
        "token_length": len(token or ""),
    }


def _pending_needs_person(payload):
    """Per-agent /pending payload: {prompts, approvals, browserTakeovers}.
    Needs-person when any prompt or approval is waiting."""
    if not isinstance(payload, dict):
        return False
    return bool(payload.get("prompts") or payload.get("approvals"))


def fetch_agents(base_url, token):
    """GET /v1/agents; per-agent /v1/agents/{id}/pending when non-ready."""
    if not base_url or not token:
        raise PollConfigError("missing base_url/token config: stop, do not invent")
    try:
        payload = _get_json(base_url.rstrip("/") + "/v1/agents", token)
    except (urllib.error.URLError, ValueError, OSError) as exc:
        raise PollConfigError(f"/v1/agents fetch failed: {type(exc).__name__}") from exc
    raw = payload.get("agents", payload) if isinstance(payload, dict) else payload
    agents = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        agents.append(AgentSnapshot(
            agent_id=str(item.get("id") or item.get("agentId") or ""),
            status=str(item.get("status") or "unknown"),
            turn_started_at=parse_ts(item.get("turnStartedAt")),
            queued_messages=int(item.get("queuedMessages") or 0),
            needs_person=bool(item.get("needsPerson") or item.get("needs_person")),
        ))
    for agent in agents:
        if agent.status in READY_STATUSES or not agent.agent_id:
            continue
        try:
            pending = _get_json(
                base_url.rstrip("/") + f"/v1/agents/{agent.agent_id}/pending", token)
        except (urllib.error.URLError, ValueError, OSError):
            continue
        if _pending_needs_person(pending):
            agent.needs_person = True
    return agents


def load_config(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise PollConfigError("config root must be a JSON object")
    return data


def describe_config(config):
    """Presence/length only -- never values."""
    return {
        "base_url_present": bool(config.get("base_url")),
        "base_url_length": len(str(config.get("base_url") or "")),
        "token_present": bool(config.get("token")),
        "token_length": len(str(config.get("token") or "")),
        "db_path_present": bool(config.get("db_path")),
    }


# --------------------------------------------------------------- detection

def is_quiet_hours(now_utc):
    local = now_utc.astimezone(SGT)
    return QUIET_START_HOUR_SGT <= local.hour < QUIET_END_HOUR_SGT


def next_interval(tickets):
    return ACTIVE_POLL_SECONDS if any(t.is_active_ticket() for t in tickets) else IDLE_POLL_SECONDS


def cadence_class(tickets, now):
    if is_quiet_hours(now):
        return "quiet-hours"
    return "active" if any(t.is_active_ticket() for t in tickets) else "idle"


def oldest_open_report(tickets, now):
    open_tickets = [t for t in tickets if t.status == "OPEN"]
    open_tickets.sort(key=lambda t: (t.created_at is None, t.created_at or datetime.max.replace(tzinfo=timezone.utc)))
    return [
        {
            "ticket_id": t.ticket_id,
            "assignee": t.assignee,
            "standing": t.is_standing(),
            "age_seconds": _age(now, t.created_at),
            "lease_active": bool(t.lease and not t.lease.released),
            "checkpoint_age_seconds": _age(now, t.latest_checkpoint_at),
        }
        for t in open_tickets
    ]


def _fresh_heartbeat(snap, now):
    """Lease unexpired and heartbeat within the ticket's TTL."""
    if not snap.lease or snap.lease.released:
        return False
    if snap.lease.expires_at is None or snap.lease.expires_at <= now:
        return False
    age = _age(now, snap.lease.heartbeat_at)
    return age is not None and age < snap.ticket_ttl_seconds()


def _checkpoint_fresh(snap, now):
    age = _age(now, snap.latest_checkpoint_at)
    return age is not None and age < snap.ticket_ttl_seconds()


def _restart_bounded(snap, history, signature, now, kind, action, reason):
    """MAX_RESTARTS then escalate; identical signature stops re-action."""
    entry = history.get(snap.ticket_id, {})
    if entry.get("last_signature") == signature:
        return Action(snap.ticket_id, kind, "leave_alone",
                      "identical-stall signature already acted on", signature,
                      int(entry.get("restarts", 0)))
    if int(entry.get("restarts", 0)) >= MAX_RESTARTS:
        return Action(snap.ticket_id, kind, "escalate",
                      f"max restarts ({MAX_RESTARTS}) reached; escalate with history",
                      signature, int(entry.get("restarts", 0)))
    return Action(snap.ticket_id, kind, action, reason, signature,
                  int(entry.get("restarts", 0)) + 1)


def detect(tickets, agents, now, history):
    """Pure detection. history: {ticket_id: {restarts, last_signature}}
    from previous polls; not mutated here (run_poll_once updates it)."""
    by_assignee = {a.agent_id: a for a in agents}
    by_id = {t.ticket_id: t for t in tickets}
    actions = []
    for snap in tickets:
        if snap.status != "OPEN":
            continue
        agent = by_assignee.get(snap.assignee)
        # needs-person escalates immediately, never auto-answered.
        if agent is not None and agent.needs_person:
            actions.append(Action(snap.ticket_id, "needs-person", "escalate",
                                  "agent needs-person (pending); never auto-answer"))
            continue
        ttl = snap.ticket_ttl_seconds()
        # Safeguard: fresh heartbeat left alone however long.
        if _fresh_heartbeat(snap, now):
            actions.append(Action(snap.ticket_id, "fresh-heartbeat", "leave_alone",
                                  "fresh heartbeat within ticket TTL; lease unexpired"))
            continue
        # Stale waits: counterpart done verified from DB/packet data only.
        target, wait_open = snap.wait_counterpart()
        if wait_open:
            if counterpart_done(by_id.get(target)):
                sig = f"stale-wait:{snap.ticket_id}:{target}"
                if _checkpoint_fresh(snap, now):
                    actions.append(Action(snap.ticket_id, "stale-wait", "leave_alone",
                                          "checkpoint fresh; wait re-check next poll"))
                else:
                    actions.append(_restart_bounded(
                        snap, history, sig, now, "stale-wait", "cancel_resume",
                        f"counterpart {target} done (DB/packet); cancel wait, resume"))
            continue
        # Stalled mid-turn: working + lease expired + heartbeat frozen.
        if agent is not None and agent.status == "working" and snap.lease and not snap.lease.released:
            hb_age = _age(now, snap.lease.heartbeat_at)
            if snap.lease.expires_at is not None and snap.lease.expires_at <= now \
                    and hb_age is not None and hb_age >= ttl \
                    and not _checkpoint_fresh(snap, now):
                sig = (f"stalled:{snap.ticket_id}:hb={snap.lease.heartbeat_at.isoformat()}"
                       f":ckpt={snap.latest_checkpoint_at.isoformat() if snap.latest_checkpoint_at else None}")
                actions.append(_restart_bounded(
                    snap, history, sig, now, "stalled", "reclaim_resume",
                    "working + lease expired + heartbeat frozen beyond ticket TTL"))
                continue
        # Never-claimed: working + unclaimed + dispatch age beyond budget.
        if agent is not None and agent.status == "working" and (not snap.lease or snap.lease.released):
            age = _age(now, snap.created_at)
            if age is not None and age >= NEVER_CLAIMED_BUDGET_SECONDS:
                sig = f"never-claimed:{snap.ticket_id}:created={snap.created_at.isoformat()}"
                actions.append(_restart_bounded(
                    snap, history, sig, now, "never-claimed", "interrupt_redispatch",
                    f"working + unclaimed; dispatch age {int(age)}s >= budget {NEVER_CLAIMED_BUDGET_SECONDS}s; re-dispatch claim-first"))
                continue
        # Parked-idle: ready + open ticket + no checkpoint advance beyond
        # max(PARKED_IDLE_SECONDS, ticket TTL) -- never nudge inside TTL.
        if agent is not None and agent.status == "ready":
            baseline = snap.latest_checkpoint_at or snap.created_at
            idle = _age(now, baseline)
            threshold = max(PARKED_IDLE_SECONDS, ttl)
            if idle is not None and idle >= threshold:
                sig = (f"parked-idle:{snap.ticket_id}:baseline="
                       f"{baseline.isoformat() if baseline else None}")
                entry = history.get(snap.ticket_id, {})
                if entry.get("last_signature") == sig:
                    actions.append(Action(snap.ticket_id, "parked-idle", "leave_alone",
                                          "identical parked-idle signature already nudged", sig))
                else:
                    actions.append(Action(snap.ticket_id, "parked-idle", "resume_nudge",
                                          f"ready + open ticket; no checkpoint advance {int(idle)}s >= {threshold}s",
                                          sig))
        # Otherwise: no detector fires this poll.
    return actions


def run_poll_once(db_path, agents, now, history, dry_run=False):
    """One deterministic pass. Returns (actions, structured log record).
    Quiet hours: non-overnight-approved actions become log_only.
    History is updated in place for restart-type actions emitted."""
    tickets = read_tickets(db_path)
    actions = detect(tickets, agents, now, history)
    quiet = is_quiet_hours(now)
    by_id = {t.ticket_id: t for t in tickets}
    if quiet:
        # Active (OPEN, non-standing) tickets keep polling+recovery in
        # quiet hours; standing tickets are log-only. Overnight-approved
        # tickets are active by definition of the marker, kept as-is.
        for action in actions:
            snap = by_id.get(action.ticket_id)
            if action.action != "leave_alone" and snap is not None and snap.is_standing():
                action.action = "log_only"
                action.reason = f"quiet-hours (SGT {QUIET_START_HOUR_SGT:02d}:00-{QUIET_END_HOUR_SGT:02d}:00), standing log-only: {action.reason}"
    for action in actions:
        if action.action in ("reclaim_resume", "interrupt_redispatch", "cancel_resume"):
            history[action.ticket_id] = {"restarts": action.restart_count,
                                         "last_signature": action.signature}
        elif action.action == "resume_nudge" and action.signature:
            entry = history.setdefault(action.ticket_id, {"restarts": 0})
            entry["last_signature"] = action.signature
    record = {
        "ts": now.astimezone(timezone.utc).isoformat(),
        "cadence": cadence_class(tickets, now),
        "interval_seconds": next_interval(tickets),
        "quiet_hours": quiet,
        "dry_run": dry_run,
        "db_path": str(db_path),
        "agents_seen": len(agents),
        "actions": [a.to_dict() for a in actions],
        "oldest_open": oldest_open_report(tickets, now),
    }
    return actions, record


# --------------------------------------------------------------------- CLI

def main(argv=None):
    parser = argparse.ArgumentParser(description="Deterministic Kranial driver poll.")
    parser.add_argument("--db", help="Project DB path (read-only).")
    parser.add_argument("--config", help="JSON config: base_url, token, db_path.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Read DB + --agents-json (or no agents), print one JSON log line, write nothing.")
    parser.add_argument("--now", help="ISO timestamp override (tests/dry-run).")
    parser.add_argument("--agents-json", help="File with a JSON list of agent objects.")
    parser.add_argument("--url-file", help="File containing base_url (automation/url).")
    parser.add_argument("--token-file", help="File containing Bearer token (automation/token). Never printed.")
    parser.add_argument("--enablement", help="Enablement JSON (department names + enabled flags only).")
    parser.add_argument("--once", action="store_true", help="Single pass (default with --dry-run).")
    args = parser.parse_args(argv)

    now = parse_ts(args.now) if args.now else datetime.now(timezone.utc)
    if now is None:
        print("invalid --now", file=sys.stderr)
        return 2
    config = load_config(args.config) if args.config else {}
    db_path = args.db or config.get("db_path")
    if not db_path:
        print("missing db: pass --db or set db_path in --config", file=sys.stderr)
        return 2
    base_url, token = load_credentials(args.url_file, args.token_file)
    base_url = base_url or config.get("base_url")
    token = token or config.get("token")
    if args.dry_run:
        if args.url_file or args.token_file:
            try:
                agents = fetch_agents(base_url, token)
            except PollConfigError as exc:
                print(f"live fetch failed: {exc}", file=sys.stderr)
                return 2
        elif args.agents_json:
            raw = json.loads(Path(args.agents_json).read_text(encoding="utf-8"))
            agents = [AgentSnapshot(
                agent_id=str(item.get("id") or item.get("agentId") or ""),
                status=str(item.get("status") or "unknown"),
                turn_started_at=parse_ts(item.get("turnStartedAt")),
                queued_messages=int(item.get("queuedMessages") or 0),
                needs_person=bool(item.get("needsPerson") or item.get("needs_person")),
            ) for item in (raw.get("agents", raw) if isinstance(raw, dict) else raw) if isinstance(item, dict)]
        else:
            agents = []
        _, record = run_poll_once(db_path, agents, now, {}, dry_run=True)
        record["auth"] = describe_credentials(base_url, token)
        if args.enablement:
            record["enablement"] = _enablement_summary(args.enablement)
        print(json.dumps(record))
        return 0
    if not (args.url_file or args.token_file or args.config):
        print("live mode requires --url-file/--token-file or --config; missing credentials is a stop, not a fallback",
              file=sys.stderr)
        return 2
    agents = fetch_agents(base_url, token)
    _, record = run_poll_once(db_path, agents, now, {}, dry_run=False)
    print(json.dumps(record))
    return 0


def _enablement_summary(path):
    """Department names + enabled flags only (no paths/secrets)."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"error": "unreadable"}
    departments = data.get("departments", data) if isinstance(data, dict) else {}
    out = {}
    if isinstance(departments, dict):
        for name, info in departments.items():
            out[name] = bool(info.get("enabled")) if isinstance(info, dict) else bool(info)
    return out


if __name__ == "__main__":
    raise SystemExit(main())
