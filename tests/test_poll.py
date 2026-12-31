"""Tests for kranial-poll.py -- deterministic detection, safeguards, cadence.

Run: python -m pytest workspace/driver-poll/test_kranial_poll.py
"""
import hashlib
import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from kranial import poll as kp

NOW = datetime(2026, 12, 31, 10, 0, 0, tzinfo=timezone.utc)  # 18:00 SGT, not quiet


def ts(dt):
    return dt.isoformat()


def mk_ticket(tid="T-1", assignee="agent-1", status="OPEN", created=None,
              instructions="", lease=None, ckpt_at=None, ckpt_state=None, gate=None):
    return kp.TicketSnapshot(
        ticket_id=tid, assignee=assignee, status=status,
        created_at=created if created is not None else NOW - timedelta(hours=3),
        instructions=instructions, lease=lease,
        latest_checkpoint_at=ckpt_at, checkpoint_state=ckpt_state or {},
        latest_gate=gate)


def mk_lease(heartbeat_age_s, ttl_s, expired=True, released=False):
    hb = NOW - timedelta(seconds=heartbeat_age_s)
    exp = NOW - timedelta(seconds=60) if expired else NOW + timedelta(seconds=ttl_s)
    return kp.LeaseInfo(holder="Seat 1", heartbeat_at=hb, expires_at=exp,
                        fence=1, released=released)


def agent(aid="agent-1", status="working", **kw):
    return kp.AgentSnapshot(agent_id=aid, status=status, **kw)


def run_detect(tickets, agents, history=None):
    return kp.detect(tickets, agents, NOW, history if history is not None else {})


# ------------------------------------------------------------- constants

def test_named_thresholds_pinned():
    assert kp.PARKED_IDLE_SECONDS == 900
    assert kp.NEVER_CLAIMED_BUDGET_SECONDS == 1200
    assert kp.MAX_RESTARTS == 2
    assert kp.ACTIVE_POLL_SECONDS == 60
    assert kp.IDLE_POLL_SECONDS == 3600
    assert (kp.QUIET_START_HOUR_SGT, kp.QUIET_END_HOUR_SGT) == (2, 5)


# ------------------------------------------------------------- detectors

def test_stalled_mid_turn_reclaim_resume():
    t = mk_ticket(lease=mk_lease(1800, 900, expired=True),
                  ckpt_at=NOW - timedelta(seconds=1800))
    acts = run_detect([t], [agent(status="working")])
    assert len(acts) == 1 and acts[0].action == "reclaim_resume"
    assert acts[0].kind == "stalled"


def test_stalled_requires_expired_and_frozen():
    # Live lease, no checkpoint: silent step, not a stall.
    t = mk_ticket(lease=mk_lease(1800, 900, expired=False), ckpt_at=None)
    acts = run_detect([t], [agent(status="working")])
    assert not any(a.action == "reclaim_resume" for a in acts)


def test_parked_idle_boundary():
    # idle 899s < 900 -> no nudge; 900s -> nudge (ttl 900)
    t = mk_ticket(ckpt_at=NOW - timedelta(seconds=899))
    assert not any(a.action == "resume_nudge"
                   for a in run_detect([t], [agent(status="ready")]))
    t2 = mk_ticket(ckpt_at=NOW - timedelta(seconds=900))
    acts = run_detect([t2], [agent(status="ready")])
    assert any(a.action == "resume_nudge" for a in acts)


def test_parked_idle_never_inside_ticket_ttl():
    # ttl 3600: idle 2000s >= 900 floor but < ttl -> no nudge; 3600 -> nudge
    state = {"ttl_seconds": 3600}
    t = mk_ticket(ckpt_at=NOW - timedelta(seconds=2000), ckpt_state=state)
    assert not any(a.action == "resume_nudge"
                   for a in run_detect([t], [agent(status="ready")]))
    t2 = mk_ticket(ckpt_at=NOW - timedelta(seconds=3600), ckpt_state=state)
    assert any(a.action == "resume_nudge"
               for a in run_detect([t2], [agent(status="ready")]))


def test_never_claimed_budget_boundaries():
    t = mk_ticket(created=NOW - timedelta(seconds=1199))
    assert not any(a.action == "interrupt_redispatch"
                   for a in run_detect([t], [agent(status="working")]))
    t2 = mk_ticket(created=NOW - timedelta(seconds=1200))
    acts = run_detect([t2], [agent(status="working")])
    assert any(a.action == "interrupt_redispatch" for a in acts)


def test_stale_wait_counterpart_from_db_not_status_text():
    # Assignee agent says ready, but counterpart not done in DB -> no action.
    waiter = mk_ticket(tid="T-W", assignee="agent-1",
                       ckpt_state={"waiting_for": "T-C", "wait_status": "open"},
                       ckpt_at=NOW - timedelta(seconds=1800))
    counter = mk_ticket(tid="T-C", assignee="agent-2", status="OPEN")
    assert not any(a.action == "cancel_resume"
                   for a in run_detect([waiter, counter], [agent(status="ready")]))
    # Counterpart PASS in DB -> cancel_resume even though agent status is ready.
    counter_done = mk_ticket(tid="T-C", assignee="agent-2", status="PASS")
    acts = run_detect([waiter, counter_done], [agent(status="ready")])
    assert any(a.action == "cancel_resume" for a in acts)


def test_stale_wait_counterpart_gate_approved_counts_done():
    waiter = mk_ticket(tid="T-W", assignee="agent-1",
                       ckpt_state={"waiting_for": "T-C", "wait_status": "open"},
                       ckpt_at=NOW - timedelta(seconds=1800))
    counter = mk_ticket(tid="T-C", assignee="agent-2", status="OPEN",
                        gate={"gate": "REVIEWER", "outcome": "APPROVED", "at": NOW})
    assert any(a.action == "cancel_resume"
               for a in run_detect([waiter, counter], [agent(status="ready")]))


# ------------------------------------------------------------- safeguards

def test_fresh_heartbeat_left_alone_however_long():
    # Heartbeat 60s old (within ttl 900), lease live, checkpoint 5h old.
    t = mk_ticket(lease=mk_lease(60, 900, expired=False),
                  ckpt_at=NOW - timedelta(hours=5))
    acts = run_detect([t], [agent(status="working")])
    assert len(acts) == 1 and acts[0].action == "leave_alone"


def test_ttl_override_respected():
    # ttl 3600: heartbeat 1800s old is still fresh (would be stale at 900).
    t = mk_ticket(lease=mk_lease(1800, 3600, expired=False),
                  ckpt_at=NOW - timedelta(hours=5), ckpt_state={"ttl_seconds": 3600})
    acts = run_detect([t], [agent(status="working")])
    assert len(acts) == 1 and acts[0].action == "leave_alone"


def test_checkpoint_progress_blocks_restart():
    # Lease expired + heartbeat frozen, but a checkpoint 60s ago -> no reclaim.
    t = mk_ticket(lease=mk_lease(1800, 900, expired=True),
                  ckpt_at=NOW - timedelta(seconds=60))
    acts = run_detect([t], [agent(status="working")])
    assert not any(a.action == "reclaim_resume" for a in acts)


def test_max_restarts_then_escalate():
    t = mk_ticket(lease=mk_lease(1800, 900, expired=True),
                  ckpt_at=NOW - timedelta(seconds=1800))
    hist = {"T-1": {"restarts": 2, "last_signature": "other"}}
    acts = run_detect([t], [agent(status="working")], hist)
    assert len(acts) == 1 and acts[0].action == "escalate"


def test_identical_stall_signature_stops_reaction():
    t = mk_ticket(lease=mk_lease(1800, 900, expired=True),
                  ckpt_at=NOW - timedelta(seconds=1800))
    sig = f"stalled:T-1:hb={ts(t.lease.heartbeat_at)}:ckpt={ts(t.latest_checkpoint_at)}"
    hist = {"T-1": {"restarts": 1, "last_signature": sig}}
    acts = run_detect([t], [agent(status="working")], hist)
    assert len(acts) == 1 and acts[0].action == "leave_alone"


def test_needs_person_escalates_never_auto_answers():
    t = mk_ticket()
    acts = run_detect([t], [agent(status="needs-person", needs_person=True)])
    assert len(acts) == 1 and acts[0].action == "escalate"
    assert acts[0].kind == "needs-person"


# ------------------------------------------------------------- cadence / quiet

def test_cadence_active_and_idle_with_standing_excluded():
    assert kp.next_interval([mk_ticket()]) == 60
    assert kp.next_interval([mk_ticket(status="PASS")]) == 3600
    assert kp.next_interval([]) == 3600
    standing = mk_ticket(instructions="standing: true\n")
    assert kp.next_interval([standing]) == 3600  # standing is long-cadence


def test_quiet_hours_sgt_from_utc():
    # 02:30 SGT = 18:30 UTC previous day; 05:00 SGT = 21:00 UTC.
    assert kp.is_quiet_hours(datetime(2026, 12, 30, 18, 30, tzinfo=timezone.utc))
    assert not kp.is_quiet_hours(datetime(2026, 12, 30, 21, 0, tzinfo=timezone.utc))
    assert not kp.is_quiet_hours(NOW)


def test_quiet_hours_active_keeps_recovery_standing_log_only(tmp_path):
    quiet_now = datetime(2026, 12, 31, 19, 0, tzinfo=timezone.utc)  # 03:00 SGT Jan 1
    # Active (OPEN, non-standing) ticket keeps recovery in quiet hours.
    db = tmp_path / "scratch.sqlite"
    _make_scratch_db(db, base=quiet_now)
    _, record = kp.run_poll_once(str(db), [agent(status="working")], quiet_now, {})
    assert record["cadence"] == "quiet-hours"
    assert any(a["action"] == "reclaim_resume" for a in record["actions"])
    # Overnight-approved active ticket also keeps recovery.
    db2 = tmp_path / "scratch2.sqlite"
    _make_scratch_db(db2, overnight=True, base=quiet_now)
    _, record2 = kp.run_poll_once(str(db2), [agent(status="working")], quiet_now, {})
    assert any(a["action"] == "reclaim_resume" for a in record2["actions"])
    # Standing ticket is log-only in quiet hours (same stale state).
    db3 = tmp_path / "scratch3.sqlite"
    _make_scratch_db(db3, base=quiet_now, standing=True)
    _, record3 = kp.run_poll_once(str(db3), [agent(status="working")], quiet_now, {})
    assert all(a["action"] in ("leave_alone", "log_only") for a in record3["actions"])
    assert any(a["action"] == "log_only" for a in record3["actions"])
    # Outside quiet hours the standing ticket acts normally again.
    _, record4 = kp.run_poll_once(str(db3), [agent(status="working")],
                                  quiet_now + timedelta(hours=3), {})
    assert any(a["action"] == "reclaim_resume" for a in record4["actions"])


def test_overnight_approved_marker_from_instructions():
    assert mk_ticket(instructions="overnight_approved: true\n").is_overnight_approved()
    assert mk_ticket(ckpt_state={"overnight_approved": True}).is_overnight_approved()
    assert not mk_ticket(instructions="overnight_approved: false\n").is_overnight_approved()


def test_oldest_open_report_sorted():
    older = mk_ticket(tid="T-OLD", created=NOW - timedelta(days=2))
    newer = mk_ticket(tid="T-NEW", created=NOW - timedelta(hours=1))
    report = kp.oldest_open_report([newer, older], NOW)
    assert [r["ticket_id"] for r in report] == ["T-OLD", "T-NEW"]


def test_describe_config_presence_length_only():
    d = kp.describe_config({"base_url": "https://x", "token": "secret-token"})
    assert d == {"base_url_present": True, "base_url_length": 9,
                 "token_present": True, "token_length": 12, "db_path_present": False}
    assert "secret-token" not in json.dumps(d)


# ------------------------------------------------------------- DB reader

def _make_scratch_db(path, overnight=False, base=NOW, standing=False):
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE ticket (id TEXT PRIMARY KEY, assignee TEXT, status TEXT,
            created_date TEXT, original_instructions TEXT);
        CREATE TABLE lease (id INTEGER PRIMARY KEY, ticket_id TEXT, holder TEXT,
            heartbeat_at TEXT, expires_at TEXT, released_at TEXT, fence INTEGER);
        CREATE TABLE checkpoint (id INTEGER PRIMARY KEY, ticket_id TEXT, seq INTEGER,
            state_json TEXT, created_at TEXT, fence INTEGER);
        CREATE TABLE ticket_gate (id INTEGER PRIMARY KEY, ticket_id TEXT, gate TEXT,
            outcome TEXT, at TEXT, fence INTEGER);
    """)
    instructions = ("overnight_approved: true\n" if overnight else "") + \
                   ("standing: true\n" if standing else "")
    conn.execute("INSERT INTO ticket VALUES (?,?,?,?,?)",
                 ("T-1", "agent-1", "OPEN", "2026-12-30", instructions))
    conn.execute("INSERT INTO lease VALUES (1,'T-1','Seat 1',?,?,NULL,1)",
                 (ts(base - timedelta(seconds=1800)), ts(base - timedelta(seconds=60))))
    conn.execute("INSERT INTO checkpoint VALUES (1,'T-1',1,?,? ,0)",
                 (json.dumps({"stage": "work", "ttl_seconds": 900}),
                  ts(base - timedelta(seconds=1800))))
    conn.commit(); conn.close()
    return path


def test_read_tickets_read_only_and_fields(tmp_path):
    db = _make_scratch_db(tmp_path / "scratch.sqlite")
    before = hashlib.sha256(Path(db).read_bytes()).hexdigest()
    snaps = kp.read_tickets(str(db))
    assert hashlib.sha256(Path(db).read_bytes()).hexdigest() == before  # read-only
    assert len(snaps) == 1
    snap = snaps[0]
    assert snap.ticket_id == "T-1" and snap.assignee == "agent-1" and snap.status == "OPEN"
    assert snap.lease is not None and not snap.lease.released
    assert snap.ticket_ttl_seconds() == 900
    assert snap.latest_checkpoint_at == NOW - timedelta(seconds=1800)  # base=NOW default


def test_dry_run_structured_log_and_no_writes(tmp_path):
    db = _make_scratch_db(tmp_path / "scratch.sqlite")
    before = hashlib.sha256(Path(db).read_bytes()).hexdigest()
    agents_file = tmp_path / "agents.json"
    agents_file.write_text(json.dumps(
        [{"id": "agent-1", "status": "working", "turnStartedAt": ts(NOW)}]),
        encoding="utf-8")
    out = subprocess.run(
        [sys.executable, "-m", "kranial.poll",
         "--dry-run", "--db", str(db), "--now", ts(NOW),
         "--agents-json", str(agents_file)],
        capture_output=True, text=True, check=True)
    record = json.loads(out.stdout)
    assert record["dry_run"] is True
    assert record["cadence"] == "active" and record["interval_seconds"] == 60
    assert any(a["action"] == "reclaim_resume" for a in record["actions"])
    assert record["oldest_open"][0]["ticket_id"] == "T-1"
    assert hashlib.sha256(Path(db).read_bytes()).hexdigest() == before


def test_live_mode_without_config_is_stop():
    out = subprocess.run(
        [sys.executable, "-m", "kranial.poll",
         "--db", "whatever.sqlite"],
        capture_output=True, text=True)
    assert out.returncode == 2


# ------------------------------------------------------------- HTTP layer

class _FakeResp:
    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return json.dumps(self._payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _install_fake_urlopen(monkeypatch, routes, calls):
    """routes: {url-suffix: payload}. Records (url, Authorization)."""
    def fake_urlopen(req, timeout=None):
        url = req.full_url
        calls.append((url, req.headers.get("Authorization")))
        for suffix, payload in routes.items():
            if url.endswith(suffix):
                return _FakeResp(payload)
        raise AssertionError(f"unexpected URL: {url}")
    monkeypatch.setattr(kp.urllib.request, "urlopen", fake_urlopen)


def test_fetch_agents_parses_and_bearer(monkeypatch):
    calls = []
    _install_fake_urlopen(monkeypatch, {
        "/v1/agents": [{"id": "a1", "name": "One", "status": "working",
                        "turnStartedAt": ts(NOW), "queuedMessages": 2}],
    }, calls)
    agents = kp.fetch_agents("https://host", "tok-123")
    assert len(agents) == 1
    assert agents[0].agent_id == "a1" and agents[0].status == "working"
    assert agents[0].queued_messages == 2 and agents[0].turn_started_at == NOW
    assert calls == [("https://host/v1/agents", "Bearer tok-123")]


def test_fetch_agents_pending_only_for_non_ready(monkeypatch):
    calls = []
    _install_fake_urlopen(monkeypatch, {
        "/v1/agents": [
            {"id": "ready-1", "status": "ready"},
            {"id": "busy-1", "status": "waiting"},
        ],
        "/v1/agents/busy-1/pending": {"prompts": [{"id": "p1"}], "approvals": [],
                                       "browserTakeovers": []},
    }, calls)
    agents = kp.fetch_agents("https://host", "tok")
    by_id = {a.agent_id: a for a in agents}
    assert by_id["busy-1"].needs_person is True
    assert by_id["ready-1"].needs_person is False
    urls = [u for u, _ in calls]
    assert "https://host/v1/agents/ready-1/pending" not in urls
    assert "https://host/v1/agents/busy-1/pending" in urls


def test_pending_needs_person_variants():
    assert kp._pending_needs_person({"prompts": [{}], "approvals": []}) is True
    assert kp._pending_needs_person({"prompts": [], "approvals": [{}]}) is True
    assert kp._pending_needs_person({"prompts": [], "approvals": [],
                                     "browserTakeovers": [{}]}) is False
    assert kp._pending_needs_person({}) is False
    assert kp._pending_needs_person([]) is False


def test_load_credentials_presence_length_only(tmp_path):
    url_f, tok_f = tmp_path / "url", tmp_path / "token"
    url_f.write_text("https://example.local\n")
    tok_f.write_text("secret-value-123\n")
    base, token = kp.load_credentials(str(url_f), str(tok_f))
    assert base == "https://example.local" and token == "secret-value-123"
    desc = kp.describe_credentials(base, token)
    assert desc == {"base_url_present": True, "base_url_length": 21,
                    "token_present": True, "token_length": 16}
    assert "secret-value-123" not in json.dumps(desc)
    assert kp.load_credentials(str(tmp_path / "missing"), str(tmp_path / "missing")) == (None, None)


def test_enablement_summary_flags_only(tmp_path):
    p = tmp_path / "enablement.json"
    p.write_text(json.dumps({"departments": {"test": {"enabled": True},
                                             "kranial": {"enabled": False},
                                             "transcendence": {"enabled": False}}}))
    import subprocess as _sp
    out = _sp.run([sys.executable, "-m", "kranial.poll",
                   "--dry-run", "--db", str(_make_scratch_db(tmp_path / "s.sqlite")),
                   "--enablement", str(p)], capture_output=True, text=True, check=True)
    record = json.loads(out.stdout)
    assert record["enablement"] == {"test": True, "kranial": False, "transcendence": False}
