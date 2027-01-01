"""Step 2 Option A proofs (Gatekeeper consult §7, test-first).

Run: python -m pytest tests/test_poll_option_a.py -q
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
QUIET_NOW = datetime(2026, 12, 31, 19, 0, tzinfo=timezone.utc)  # 03:00 SGT


def ts(dt):
    return dt.isoformat() if dt is not None else None


def mk_ticket(tid="T-1", assignee="agent-1", status="OPEN", created=None,
              instructions="", lease=None, ckpt_at=None, ckpt_state=None, gate=None):
    return kp.TicketSnapshot(
        ticket_id=tid, assignee=assignee, status=status,
        created_at=created if created is not None else NOW - timedelta(hours=3),
        instructions=instructions, lease=lease,
        latest_checkpoint_at=ckpt_at, checkpoint_state=ckpt_state or {},
        latest_gate=gate)


def mk_lease(hb_age_s, ttl_s, expired=True, released=False, fence=1):
    hb = NOW - timedelta(seconds=hb_age_s)
    exp = NOW - timedelta(seconds=60) if expired else NOW + timedelta(seconds=ttl_s)
    return kp.LeaseInfo(holder="Seat 1", heartbeat_at=hb, expires_at=exp,
                        fence=fence, released=released)


def agent(aid="agent-1", status="working", **kw):
    return kp.AgentSnapshot(agent_id=aid, status=status, **kw)


def _schema(conn):
    conn.executescript("""
        CREATE TABLE ticket (id TEXT PRIMARY KEY, assignee TEXT, status TEXT,
            created_date TEXT, original_instructions TEXT);
        CREATE TABLE lease (id INTEGER PRIMARY KEY, ticket_id TEXT, holder TEXT,
            heartbeat_at TEXT, expires_at TEXT, released_at TEXT, fence INTEGER);
        CREATE TABLE checkpoint (id INTEGER PRIMARY KEY, ticket_id TEXT, seq INTEGER,
            state_json TEXT, created_at TEXT, fence INTEGER, state_sha256 TEXT);
        CREATE TABLE ticket_gate (id INTEGER PRIMARY KEY, ticket_id TEXT, gate TEXT,
            outcome TEXT, at TEXT, fence INTEGER);
    """)


def make_db(path, base=NOW, instructions="", ckpt_state=None, hb_age=1800,
            lease_expired=True, fence=1, ckpt_age=1800, ckpt_seq=1,
            ticket_id="T-1", assignee="agent-1", extra_tickets=()):
    """Scratch DB with one (or more) stale/working tickets. extra_tickets:
    iterable of dicts with keys ticket_id/assignee/instructions/hb_age/ckpt_age."""
    conn = sqlite3.connect(path)
    _schema(conn)
    rows = [dict(ticket_id=ticket_id, assignee=assignee, instructions=instructions,
                 hb_age=hb_age, ckpt_age=ckpt_age, fence=fence)] + list(extra_tickets)
    for i, r in enumerate(rows, start=1):
        conn.execute("INSERT INTO ticket VALUES (?,?,?,?,?)",
                     (r["ticket_id"], r.get("assignee", "agent-1"), "OPEN",
                      "2026-12-30", r.get("instructions", "")))
        exp = ts(base - timedelta(seconds=60)) if lease_expired else ts(base + timedelta(seconds=900))
        conn.execute("INSERT INTO lease VALUES (?,?,?,?,?,NULL,?)",
                     (i, r["ticket_id"], "Seat 1", ts(base - timedelta(seconds=r["hb_age"])),
                      exp, r.get("fence", 1)))
        state = ckpt_state if ckpt_state is not None else {"stage": "work", "ttl_seconds": 900}
        conn.execute("INSERT INTO checkpoint VALUES (?,?,?,?,?,0,?)",
                     (i, r["ticket_id"], ckpt_seq, json.dumps(state),
                      ts(base - timedelta(seconds=r["ckpt_age"])), "0" * 64))
    conn.commit(); conn.close()
    return path


def set_lease(db, ticket_id, hb, exp, fence=1, lease_id=1):
    conn = sqlite3.connect(db)
    conn.execute("UPDATE lease SET heartbeat_at=?, expires_at=?, fence=? WHERE id=?",
                 (ts(hb), ts(exp), fence, lease_id))
    conn.commit(); conn.close()


def add_checkpoint(db, ticket_id, seq, ckpt_at, state=None, ckpt_id=99):
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO checkpoint VALUES (?,?,?,?,?,0,?)",
                 (ckpt_id, ticket_id, seq,
                  json.dumps(state if state is not None else {"stage": "work", "ttl_seconds": 900}),
                  ts(ckpt_at), "0" * 64))
    conn.commit(); conn.close()


def hp_for(db):
    return Path(db).parent / "poll-history.json"


def run(db, now, history=None, agents=None, dry_run=False):
    return kp.run_poll_once(str(db), agents if agents is not None else [agent(status="working")],
                            now, history if history is not None else {},
                            dry_run=dry_run, history_path=str(hp_for(db)))


def stalled_sig(hb, ckpt):
    return f"stalled:T-1:hb={hb.isoformat()}:ckpt={ckpt.isoformat()}"


def cli_poll(*args):
    return subprocess.run(
        [sys.executable, "-c",
         "import sys; from kranial.cli import main; raise SystemExit(main(sys.argv[1:]))",
         "poll", *args],
        capture_output=True, text=True)


# ------------------------------------------------------------------ 1-3

def test_constants_cooldown_and_history_cap():
    assert kp.COOLDOWN_SECONDS == 900
    assert kp.HISTORY_INTERVENTIONS_PER_TICKET == 20
    assert kp.history_path_for("some/dir/scratch.sqlite") == Path("some/dir/poll-history.json")


def test_history_roundtrip_persists_across_calls(tmp_path):
    db = make_db(tmp_path / "scratch.sqlite")
    history = {}
    actions, record = run(db, NOW, history)
    assert any(a.action == "reclaim_resume" for a in actions)
    hp = hp_for(db)
    assert hp.is_file()
    loaded, corrupt = kp.load_history(str(hp))
    assert corrupt is False
    assert loaded == history
    entry = loaded["T-1"]
    assert entry["restarts"] == 1 and entry["last_signature"]
    assert entry["cooldown_until"] == ts(NOW + timedelta(seconds=900))
    assert entry["failed_wakeups"] == 0 and entry["consecutive_failed_wakeups"] == 0
    assert entry["interventions"][-1]["outcome"] == "emitted"
    assert entry["baseline"]["fence"] == 1
    assert record["history_path"] == str(hp) and record["corrupt"] is False
    # Second call 60s later: cooldown, no new restart counted.
    actions2, _ = run(db, NOW + timedelta(seconds=60), loaded)
    assert any(a.action == "leave_alone" and "cooldown" in a.reason for a in actions2)
    assert loaded["T-1"]["restarts"] == 1


@pytest.mark.parametrize("bad", ["garbage bytes", "[]", '{"tickets": []}', '{"tickets": "x"}'])
def test_corrupt_history_renamed_and_poll_continues(tmp_path, bad):
    db = make_db(tmp_path / "scratch.sqlite")
    hp = hp_for(db)
    hp.write_bytes(bad.encode() if isinstance(bad, str) else bad)
    history, corrupt = kp.load_history(str(hp))
    assert history == {} and corrupt is True
    assert list(tmp_path.glob("poll-history.json.corrupt-*"))
    assert not hp.exists()
    actions, record = run(db, NOW, history)
    assert any(a.action == "reclaim_resume" for a in actions)
    assert record["corrupt"] is False  # fresh load after corrupt: no second corrupt


def test_missing_history_loads_empty(tmp_path):
    history, corrupt = kp.load_history(str(tmp_path / "nope.json"))
    assert history == {} and corrupt is False


def test_save_history_atomic_and_no_tmp_orphan(tmp_path, monkeypatch):
    db = make_db(tmp_path / "scratch.sqlite")
    history = {}
    run(db, NOW, history)
    hp = hp_for(db)
    assert not list(tmp_path.glob("poll-history.json.tmp.*"))
    data = json.loads(hp.read_text(encoding="utf-8"))
    assert data["version"] == 1 and data["updated_at"]
    # Failed replace leaves the previous complete file intact.
    before = hp.read_text(encoding="utf-8")

    def boom(*a, **k):
        raise OSError("simulated crash")

    monkeypatch.setattr(kp.os, "replace", boom)
    with pytest.raises(OSError):
        kp.save_history(str(hp), history, NOW + timedelta(seconds=1))
    assert hp.read_text(encoding="utf-8") == before


# ------------------------------------------------------------------ 4

def test_dry_run_writes_no_history_and_db_unchanged(tmp_path):
    db = make_db(tmp_path / "scratch.sqlite")
    before = hashlib.sha256(Path(db).read_bytes()).hexdigest()
    hp = hp_for(db)
    hp.write_text('{"sentinel": true}', encoding="utf-8")
    hp_before = hp.read_bytes()
    run(db, NOW, {}, dry_run=True)
    assert hp.read_bytes() == hp_before
    assert hashlib.sha256(Path(db).read_bytes()).hexdigest() == before
    # And via the -m CLI with no pre-existing history: none created.
    sub2 = tmp_path / "sub2"
    sub2.mkdir()
    db2 = make_db(sub2 / "scratch2.sqlite")
    out = subprocess.run([sys.executable, "-m", "kranial.poll", "--dry-run",
                          "--db", str(db2), "--now", ts(NOW)],
                         capture_output=True, text=True, check=True)
    assert json.loads(out.stdout)["dry_run"] is True
    assert not hp_for(db2).exists()


# ------------------------------------------------------------------ 5

def test_restart_bounding_durable_across_reload(tmp_path):
    db = make_db(tmp_path / "scratch.sqlite")
    history, _ = kp.load_history(str(hp_for(db)))
    history["T-1"] = {"restarts": 2, "last_signature": "other"}
    kp.save_history(str(hp_for(db)), history, NOW)
    loaded, _ = kp.load_history(str(hp_for(db)))
    actions, _ = run(db, NOW, loaded)
    assert any(a.action == "escalate" and a.kind == "stalled" for a in actions)
    assert not any(a.action == "reclaim_resume" for a in actions)
    # Identical signature after reload: leave_alone, no restart counted.
    old_hb = NOW - timedelta(seconds=1800)
    old_ckpt = NOW - timedelta(seconds=1800)
    history2 = {"T-1": {"restarts": 1, "last_signature": stalled_sig(old_hb, old_ckpt)}}
    kp.save_history(str(hp_for(db)), history2, NOW)
    loaded2, _ = kp.load_history(str(hp_for(db)))
    actions2, _ = run(db, NOW, loaded2)
    assert any(a.action == "leave_alone" for a in actions2)
    assert loaded2["T-1"]["restarts"] == 1


# ------------------------------------------------------------------ 6

def test_cooldown_suppresses_then_reemits_and_other_signature_unaffected(tmp_path):
    db = make_db(tmp_path / "scratch.sqlite", extra_tickets=[
        {"ticket_id": "T-2", "hb_age": 1800, "ckpt_age": 1800}])
    history = {}
    a1, _ = run(db, NOW, history)
    assert sum(1 for a in a1 if a.action == "reclaim_resume") == 2
    a2, _ = run(db, NOW + timedelta(seconds=60), history)
    assert not any(a.action == "reclaim_resume" for a in a2)
    assert all("cooldown" in a.reason for a in a2 if a.action == "leave_alone")
    # T-2 gets a new signature (still stale); T-1 unchanged -> only T-2 re-emits.
    set_lease(db, "T-2", NOW + timedelta(seconds=120) - timedelta(seconds=1800),
              NOW + timedelta(seconds=120) - timedelta(seconds=60), lease_id=2)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE checkpoint SET created_at=? WHERE id=2",
                 (ts(NOW + timedelta(seconds=120) - timedelta(seconds=1800)),))
    conn.commit(); conn.close()
    a3, _ = run(db, NOW + timedelta(seconds=120), history)
    by_id = {a.ticket_id: a for a in a3}
    assert by_id["T-2"].action == "reclaim_resume"
    assert by_id["T-1"].action == "leave_alone"
    # At cooldown expiry the original signature re-emits.
    history2 = {}
    a4, _ = run(db, NOW + timedelta(seconds=900), history2)
    assert any(a.ticket_id == "T-1" and a.action == "reclaim_resume" for a in a4)


def test_max_restarts_escalate_fires_once(tmp_path):
    db = make_db(tmp_path / "scratch.sqlite")
    history = {"T-1": {"restarts": 2, "last_signature": "other"}}
    a1, _ = run(db, NOW, history)
    assert [a.action for a in a1] == ["escalate"]
    a2, _ = run(db, NOW + timedelta(seconds=60), history)
    assert not any(a.action == "escalate" for a in a2)
    assert all(a.action == "leave_alone" for a in a2)


# ------------------------------------------------------------------ 7-8

def test_failed_wakeups_then_escalate_then_progress_resets(tmp_path):
    db = make_db(tmp_path / "scratch.sqlite")
    history = {}
    a1, _ = run(db, NOW, history)
    assert any(a.action == "reclaim_resume" for a in a1)
    # Poll 2 (+900: cooldown over), DB unchanged -> first wakeup failed, re-emit.
    a2, _ = run(db, NOW + timedelta(seconds=900), history)
    assert history["T-1"]["failed_wakeups"] == 1
    assert history["T-1"]["consecutive_failed_wakeups"] == 1
    assert history["T-1"]["interventions"][0]["outcome"] == "failed"
    assert any(a.action == "reclaim_resume" for a in a2)
    # Poll 3 (+900), still unchanged -> second failure, escalate (not a 3rd wake).
    a3, _ = run(db, NOW + timedelta(seconds=1800), history)
    assert history["T-1"]["failed_wakeups"] == 2
    esc = [a for a in a3 if a.action == "escalate"]
    assert esc and "failed_wakeups=2" in esc[0].reason
    # Checkpoint advances -> progress resets consecutive failures.
    add_checkpoint(db, "T-1", 2, NOW + timedelta(seconds=1800) - timedelta(seconds=60))
    run(db, NOW + timedelta(seconds=1800), history)
    assert history["T-1"]["consecutive_failed_wakeups"] == 0
    assert history["T-1"]["last_outcome"] == "progress"


def _first_poll_then(tmp_path, mutate):
    db = make_db(tmp_path / "scratch.sqlite")
    history = {}
    run(db, NOW, history)
    assert history["T-1"]["interventions"][-1]["outcome"] == "emitted"
    mutate(db)
    run(db, NOW + timedelta(seconds=900), history)
    return history


def test_progress_heartbeat_and_expiry_advance(tmp_path):
    t2 = NOW + timedelta(seconds=900)
    h = _first_poll_then(tmp_path, lambda db: set_lease(
        db, "T-1", t2 - timedelta(seconds=60), t2 + timedelta(seconds=900)))
    assert h["T-1"]["interventions"][0]["outcome"] == "progress"
    assert h["T-1"]["last_outcome"] == "progress"


def test_progress_fence_advance_only(tmp_path):
    h = _first_poll_then(tmp_path, lambda db: set_lease(
        db, "T-1", NOW - timedelta(seconds=1800), NOW - timedelta(seconds=60), fence=2))
    assert h["T-1"]["interventions"][0]["outcome"] == "progress"


def test_progress_checkpoint_advance_only(tmp_path):
    t2 = NOW + timedelta(seconds=900)
    h = _first_poll_then(tmp_path, lambda db: add_checkpoint(
        db, "T-1", 2, t2 - timedelta(seconds=60)))
    assert h["T-1"]["interventions"][0]["outcome"] == "progress"


def test_progress_seq_advance_only(tmp_path):
    # Same created_at as baseline, higher seq -> progress by seq alone.
    h = _first_poll_then(tmp_path, lambda db: add_checkpoint(
        db, "T-1", 2, NOW - timedelta(seconds=1800)))
    assert h["T-1"]["interventions"][0]["outcome"] == "progress"


def test_no_progress_counts_failed(tmp_path):
    h = _first_poll_then(tmp_path, lambda db: None)
    assert h["T-1"]["interventions"][0]["outcome"] == "failed"
    assert h["T-1"]["consecutive_failed_wakeups"] == 1


def test_read_tickets_captures_checkpoint_seq(tmp_path):
    db = make_db(tmp_path / "scratch.sqlite", ckpt_seq=3)
    snap = kp.read_tickets(str(db))[0]
    assert snap.checkpoint_seq == 3
    assert snap.checkpoint_state_sha256 == "0" * 64


# ------------------------------------------------------------------ 9

def test_cli_poll_matches_module_and_forwarding(tmp_path):
    db = make_db(tmp_path / "scratch.sqlite")
    agents_file = tmp_path / "agents.json"
    agents_file.write_text(json.dumps(
        [{"id": "agent-1", "status": "working", "turnStartedAt": ts(NOW)}]),
        encoding="utf-8")
    common = ["--dry-run", "--now", ts(NOW), "--agents-json", str(agents_file)]
    mod = subprocess.run([sys.executable, "-m", "kranial.poll", "--db", str(db), *common],
                         capture_output=True, text=True, check=True)
    cli = cli_poll("--db", str(db), *common)
    assert cli.returncode == 0, cli.stderr
    assert json.loads(cli.stdout) == json.loads(mod.stdout)
    # Global --db (before the subcommand) wins over poll-level --db.
    cli2 = subprocess.run(
        [sys.executable, "-c",
         "import sys; from kranial.cli import main; raise SystemExit(main(sys.argv[1:]))",
         "--db", str(db), "poll", "--db", "nonexistent.sqlite", *common],
        capture_output=True, text=True)
    assert cli2.returncode == 0, cli2.stderr
    assert json.loads(cli2.stdout)["db_path"] == str(db)
    # --once and no-flag are the same single pass.
    once = cli_poll("--db", str(db), *common, "--once")
    assert json.loads(once.stdout) == json.loads(cli.stdout)
    # Live without config/url/token is a stop.
    assert cli_poll("--db", str(db)).returncode == 2


def test_cli_poll_enablement_preserved(tmp_path):
    db = make_db(tmp_path / "scratch.sqlite")
    p = tmp_path / "enablement.json"
    p.write_text(json.dumps({"departments": {"test": {"enabled": True},
                                             "kranial": {"enabled": False}}}))
    out = cli_poll("--dry-run", "--db", str(db), "--enablement", str(p))
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout)["enablement"] == {"test": True, "kranial": False}


# ----------------------------------------------------------------- 10

def test_quiet_hours_overnight_approved_exempts_standing_only(tmp_path):
    # standing + overnight_approved -> normal recovery, not log_only.
    db = make_db(tmp_path / "s.sqlite", base=QUIET_NOW,
                 instructions="standing: true\novernight_approved: true\n")
    _, rec = run(db, QUIET_NOW, {})
    assert any(a["action"] == "reclaim_resume" for a in rec["actions"])
    assert not any(a["action"] == "log_only" for a in rec["actions"])
    # standing alone -> log_only.
    db2 = make_db(tmp_path / "s2.sqlite", base=QUIET_NOW, instructions="standing: true\n")
    _, rec2 = run(db2, QUIET_NOW, {})
    assert any(a["action"] == "log_only" for a in rec2["actions"])
    # overnight alone (non-standing) -> unchanged recovery.
    db3 = make_db(tmp_path / "s3.sqlite", base=QUIET_NOW,
                  instructions="overnight_approved: true\n")
    _, rec3 = run(db3, QUIET_NOW, {})
    assert any(a["action"] == "reclaim_resume" for a in rec3["actions"])
    # Idle cadence is unaffected by the marker (standing stays long-cadence).
    assert kp.next_interval([mk_ticket(instructions="standing: true\noverning: x\n")]) == 3600


# ----------------------------------------------------------------- 11

def _waiter(ckpt_age=1800, lease=None):
    return mk_ticket(tid="T-W", assignee="agent-1",
                     ckpt_state={"waiting_for": "T-C", "wait_status": "open"},
                     ckpt_at=NOW - timedelta(seconds=ckpt_age), lease=lease)


def test_wait_open_stale_checkpoint_falls_through_to_stalled():
    waiter = _waiter(lease=mk_lease(1800, 900, expired=True))
    counter = mk_ticket(tid="T-C", assignee="agent-2", status="OPEN")
    acts = kp.detect([waiter, counter], [agent(status="working")], NOW, {})
    assert any(a.action == "reclaim_resume" and a.kind == "stalled" for a in acts)


def test_wait_open_fresh_checkpoint_suppresses_detectors():
    waiter = _waiter(ckpt_age=60, lease=mk_lease(1800, 900, expired=True))
    counter = mk_ticket(tid="T-C", assignee="agent-2", status="OPEN")
    acts = kp.detect([waiter, counter], [agent(status="working")], NOW, {})
    assert not any(a.action in ("reclaim_resume", "cancel_resume", "resume_nudge")
                   for a in acts)


def test_wait_open_counterpart_done_stale_still_cancel_resume():
    waiter = _waiter(ckpt_age=1800)
    counter = mk_ticket(tid="T-C", assignee="agent-2", status="PASS")
    acts = kp.detect([waiter, counter], [agent(status="ready")], NOW, {})
    assert any(a.action == "cancel_resume" for a in acts)


def test_wait_open_missing_counterpart_falls_through():
    waiter = _waiter(lease=mk_lease(1800, 900, expired=True))
    acts = kp.detect([waiter], [agent(status="working")], NOW, {})
    assert any(a.action == "reclaim_resume" and a.kind == "stalled" for a in acts)


def test_stale_wait_first_test_still_suppresses_when_counterpart_open_and_fresh():
    # Existing test_poll.py stale-wait case uses ckpt 1800s with a ready
    # agent: no cancel_resume either way (counterpart not done).
    waiter = _waiter(ckpt_age=1800)
    counter = mk_ticket(tid="T-C", assignee="agent-2", status="OPEN")
    assert not any(a.action == "cancel_resume"
                   for a in kp.detect([waiter, counter], [agent(status="ready")], NOW, {}))


# ----------------------------------------------------------------- 12

def test_executor_contract_action_carries_baseline_fields():
    t = mk_ticket(lease=mk_lease(1800, 900, expired=True),
                  ckpt_at=NOW - timedelta(seconds=1800))
    acts = kp.detect([t], [agent(status="working")], NOW, {})
    d = acts[0].to_dict()
    assert d["assignee"] == "agent-1" and d["holder"] == "Seat 1" and d["fence"] == 1
    base = d["baseline"]
    assert base["fence"] == 1
    assert base["heartbeat_at"] == ts(t.lease.heartbeat_at)
    assert base["expires_at"] == ts(t.lease.expires_at)
    assert base["latest_checkpoint_at"] == ts(t.latest_checkpoint_at)
    assert "checkpoint_seq" in base


def test_poll_module_executes_nothing():
    src = Path(kp.__file__).read_text(encoding="utf-8")
    assert "send_message" not in src
    assert "interrupt_agent" not in src
    assert "send_to_channel" not in src
