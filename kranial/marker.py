#!/usr/bin/env python3
"""Deterministic ``#kranial`` managed-block patcher (stdlib only).

One managed block per target file (a ``Souls.md`` or ``AGENTS.md``)::

    <!-- #kranial:start version=1 [role=<standard> template=1 template_hash=<sha256>] hash=<sha256> -->
    <body>
    <!-- #kranial:end -->

Standardized rollout updates only standard role templates for this
Kranial version (``STANDARD_ROLE_TEMPLATES``); a seat whose role is
undefined or custom is skipped untouched — custom role/injection is a
veteran extension, never overwritten. The start line carries
``role``/``template``/``template_hash`` (hash of the template
definition only) in fixed order when a standard role is pinned;
legacy blocks without them still parse. Detection is exact: only
the 5-token legacy or 8-token role-extended start shapes are valid.

The hash is deterministic: SHA-256 (hex, UTF-8) of the canonical
managed-block body only — the three pinned lines (the first is
role-aware: claim-first for decomposer/worker/inspector, check-first
for orchestrator/router/gatekeeper), the standard role
template when pinned, followed by the pinned local variables,
one ``- key: value`` line per variable in the fixed order
``LOCAL_VARIABLE_KEYS``, joined with ``\\n`` and no trailing newline.
The start/end marker lines themselves are not hashed, so the hash
covers exactly the body and the local variables it pins. A stored
block is current (no-op) only when its declared hash, recomputed
hash, and body all equal the desired canonical body for the current
variables; any disagreement is stale or malformed, never guessed.

Patching replaces only the bytes from the start-marker line through
the end-marker line (including its line terminator); every other
byte is preserved exactly. A missing, duplicate, misordered or
malformed block, or missing/blank local variables, refuses with no
write. Writes are backup-first and verified after write, restoring
the backup on failure. Dry-run writes nothing and reports a diff.
"""
import difflib
import hashlib
import json
import shutil
from datetime import datetime
from pathlib import Path
from .timeutil import SGT as _SGT, now_sgt

MARKER_VERSION = 1
TEMPLATE_VERSION = 2
START_PREFIX = "<!-- #kranial:start "
END_MARKER = "<!-- #kranial:end -->"
LOCAL_VARIABLE_KEYS = ("db_path", "cli_invocation", "holder",
                       "seat_id", "target_path")

INJECTION_TEXT = (
    "Kranial: on every ticket, claim your lease first, then check the ticket "
    "packet and original instructions. Preflight feasibility against context "
    "and tools; if the ticket cannot fit or tools are missing, stop before "
    "work and ask to re-scope or issue better tools. If explicitly resuming, "
    "continue from the last checkpoint hash and next step. If fresh, checkpoint "
    "after every completed step, record evidence with hash, continue "
    "immediately, and stop only at the named gate or deliverable. Retrieve "
    "checkpoints in bounded pages; never dump the whole ticket or DB into "
    "context."
)
# Check-first variant for roles that never claim a lease themselves
# (orchestrator, router, gatekeeper): same body as INJECTION_TEXT, only
# the opening priming differs. Their role template supplies the positive
# first step (check packet / one named worker / decide the gate).
INJECTION_TEXT_NO_CLAIM = (
    "Kranial: on every ticket, check the ticket packet and original "
    "instructions first. Preflight feasibility against context and tools; "
    "if the ticket cannot fit or tools are missing, stop before work and "
    "ask to re-scope or issue better tools. If explicitly resuming, "
    "continue from the last checkpoint hash and next step. If fresh, "
    "checkpoint after every completed step, record evidence with hash, "
    "continue immediately, and stop only at the named gate or deliverable. "
    "Retrieve checkpoints in bounded pages; never dump the whole ticket or "
    "DB into context."
)
CLAIM_FIRST_ROLES = ("decomposer", "worker", "inspector")


def injection_text_for_role(role):
    """Claim-first priming only for claim roles; check-first otherwise.

    No role (legacy / no-role blocks) keeps the claim-first text."""
    if not role or role in CLAIM_FIRST_ROLES:
        return INJECTION_TEXT
    return INJECTION_TEXT_NO_CLAIM


TRIGGER_TEXT = (
    "Fresh chat: if the user's whole message is only a short resume intent "
    "with no other task content, treat it as dropped-ticket resume only if "
    "exactly one open, not live-leased ticket exists for this seat; if "
    "multiple, list and ask; if none, ask what to continue; if lease is live "
    "elsewhere, warn before reclaiming."
)
PROCEDURE_TEXT = (
    "Procedure: read KRANIAL_SEAT_GUIDE.md in the kranial repo "
    "(kranial-dev/kranial, main) before your first claim — lifecycle commands, "
    "checkpoint minimum, evidence/gate/close, contention, resume drill. "
    "If the guide is missing, STOP and report; do not improvise the lifecycle."
)
class MarkerError(Exception):
    """The file/block/variables cannot be patched safely; nothing written."""


class MarkerVariablesMissing(MarkerError):
    """One or more pinned local variables are missing or blank."""

    def __init__(self, missing):
        self.missing = list(missing)
        super().__init__(
            "missing pinned local variables: " + ", ".join(self.missing))


# Standard role injection templates for this Kranial version only
# (0.1.0a18). Texts are the ROLE_CONTRACTS soul_block values in
# kranial/__init__.py (kept in sync by tests/test_marker_patcher.py).
# Custom templates are a veteran extension, not standardized rollout:
# a role not listed here is undefined/custom under standardized rollout
# and its seat is skipped, never overwritten.
STANDARD_ROLE_TEMPLATES = {
    "decomposer":  "Decomposer: 1. Take producer intent and the approved method and canon. 2. Split into one-deliverable atomic tickets per `kranial ticket schema`. 3. Run `kranial ticket lint --file <ticket>` until ok:true. 4. Route each ticket to exactly one named worker; no production work, self-approval, or merges. Invent nothing: omit or use null for unknown hash, path, or evidence values; hashes come only from tools that compute them from file bytes; acceptance is a check or criterion unless a source hash is pinned from evidence; escalate when a required tool is missing.",
    "worker":  "Worker: 1. Preflight feasibility; stop and ask to re-scope or issue better tools if the ticket cannot fit. Choose the checkpoint policy at preflight, after inspecting the work: `light` (trivial/short; checkpoint at end/milestones only, evidence optional), `batch` (large but non-critical, many micro-steps; record several completed micro-steps per checkpoint with `--batch-steps-json`/`--batch-steps-file`), or `standard` (important/precise/risky/irreversible/handoff-likely; checkpoint each completed step, `--evidence-file` only when a completed step produced an artifact worth proving). Uncertain: default `standard`. Record the chosen policy and reason (`policy`, `policy_reason` in the state) in the first checkpoint. 2. Fresh ticket: claim first: `kranial claim --ticket <id> --holder <seat>` (record expiry and fence). Resume: `kranial packet --ticket <id> --json` or `kranial resume --ticket <id> --reason compaction|dropped-ticket|explicit`. 3. Execute the ticket as written, one deliverable. 4. Checkpoint per the chosen policy, never mid-step and never before compaction, in one call: `kranial checkpoint --ticket <id> --holder <seat> --require-lease --fence <token> --state-file <state.json> --policy light|batch|standard [--evidence-file <path>] [--batch-steps-json <json>|--batch-steps-file <file>]` (hashes computed, lease renewed). Off-checkpoint only: `kranial evidence add --ticket <id> --path <path> --kind <kind> --fence <token>`. Use the fence returned by claim on every write; a stale fence is rejected with no row written, so reclaim and resume first. 5. Stop at the named gate and return for inspection; record no acceptance gate; change no method, recipe, source, or destination. Use forward-slash absolute paths in every ticket; never print environment variables or secrets in diagnostics, tickets, or reports: check presence and length only, values redacted, and escalate on any exposure. Invent nothing: omit or use null for unknown hash, path, or evidence values; hashes come only from tools that compute them from file bytes; acceptance is a check or criterion unless a source hash is pinned from evidence; escalate when a required tool is missing.",
    "inspector":  "Inspector: 1. Read the ticket and `kranial packet --ticket <id> --json`; bounded `kranial ticket checkpoints --ticket <id> --limit N` pages. 2. Verify evidence from disk: open each named file, check bytes/sha256 vs its evidence row, run the acceptance check, inspect diffs, tests, and captures; claim is not evidence. 3. Record the gate only: `kranial gate --ticket <id> --gate REVIEWER --inspector <name> --outcome APPROVED|REJECTED|BLOCKED --fence <token from active claim>`; REJECTED names the exact failed check. The gate validates the fence and an unexpired lease, not the claim holder; a stale fence is rejected with no row written. 4. Return fixes to the named worker; fix nothing in an inspection; no same-model approval without independent value. Use forward-slash absolute paths in every ticket; never print environment variables or secrets in diagnostics, tickets, or reports: check presence and length only, values redacted, and escalate on any exposure. Invent nothing: omit or use null for unknown hash, path, or evidence values; hashes come only from tools that compute them from file bytes; acceptance is a check or criterion unless a source hash is pinned from evidence; escalate when a required tool is missing.",
    "gatekeeper":  "Gatekeeper (human final gate): 1. Decide the named final gate (canon, method, visual approval, batch, promotion, spending, merge) from inspected evidence only. 2. Record it with `kranial gate --ticket <id> --gate HUMAN --inspector <name> --outcome APPROVED|REJECTED|BLOCKED --verbatim \"<decision, word-for-word, dated>\" [--fence <token from active claim>]`; LEAD only for method sign-off or before a v4 attempt. 3. Hold batch, promotion, and wiring until passed; chat-only decisions did not happen. Invent nothing: omit or use null for unknown hash, path, or evidence values; hashes come only from tools that compute them from file bytes; acceptance is a check or criterion unless a source hash is pinned from evidence; escalate when a required tool is missing. Consult mode (read-only): method/QA only - tickets, leases, checkpoints via pinned CLI/DB; preflight, challenge assumptions early, never claim a lease or commit unless ticketed; stop at the named gate.",
    "router":  "Router (optional): 1. One named worker only. 2. Delegate verbatim, changing nothing. 3. Return faithfully, separating the worker's claim from independent verification. Escalate ambiguity, approvals, spending, and conflicts instead of deciding them; routing is not a gate. Invent nothing: omit or use null for unknown hash, path, or evidence values; hashes come only from tools that compute them from file bytes; acceptance is a check or criterion unless a source hash is pinned from evidence; escalate when a required tool is missing.",
    "orchestrator":  "Orchestrator: 1. Check the atomic packet first (fields per `kranial ticket schema`). 2. Run `kranial ticket lint --file <ticket>` and a feasibility check against context and tools; stop before dispatch if the ticket cannot fit or tools are missing. 3. Create or confirm the ticket with `kranial add-ticket --ticket <id> --assignee <named seat> [--instructions \"<verbatim>\"]`, then dispatch to exactly one named worker or decomposer. When a ticket states its own TTL (known generation/sleep work), the worker passes `ttl_seconds` / `--ttl-seconds` on claim and on every heartbeat and checkpoint renewal; state the TTL in the ticket and verify the claim used it — never rely on the 900 s default or `KRANIAL_LEASE_TTL_SECONDS` for a single ticket. 4. Verify the return from disk: `kranial packet --ticket <id> --json`, bounded `kranial ticket checkpoints --ticket <id> --limit N`, evidence, hashes, diffs, and tests against the acceptance check - separate claim from independent verification. 5. Retry at most the ticketed surgical retries (default 3 after the initial attempt, each naming the failed check and what must stay unchanged), then escalate a repeated defect, canon, method, spending, batch, promotion, merge, visual approval, ambiguity, conflict, or secret upward. 6. Heartbeat-reading: before escalating or reclaiming a silent ticket, read `kranial packet --ticket <id> --json` and compare the lease `heartbeat_at`/`expires_at` against the latest checkpoint `created_at`; a fresh heartbeat — `heartbeat_at` within the ticket\'s TTL and the lease unexpired — with no new checkpoint means a long silent step, so leave the ticket alone; only a heartbeat/checkpoint stale beyond the ticket\'s TTL (lease expired) is stalled, so escalate with the packet and checkpoint history — never reclaim or escalate on silence alone. Stop at the named gate: inspector records REVIEWER first and the human records the final gate; the orchestrator records no gate, dispatch and return-check are not a gate, and no production work is executed here. Invent nothing: omit or use null for unknown hash, path, or evidence values; hashes come only from tools that compute them from file bytes; acceptance is a check or criterion unless a source hash is pinned from evidence; escalate when a required tool is missing. Single marker block, role=orchestrator: router is an optional layer only for complex multi-channel/department setups, not a forced sub-pass; a router records the routing flow in the DB, and the harness transports the ticket.",
    "orchestrator-starter":  'Orchestrator-starter: 1. Set the project home first: every command runs as `kranial project run --home <project-home> -- kranial <command>` with the project DB under <project-home>/data/kranial.sqlite; put project_name and project_home in every ticket packet, and never use a bare or legacy DB. 2. Parent ticket first, before decomposing: if the order is multi-step, delegated to more than one worker or with dependent steps, irreversible, or likely to outlive one context, create a parent ticket first (assignee: your own seat, status OPEN) and store the order verbatim with `kranial add-ticket --ticket <parent-id> --assignee <your seat> --instructions-file <order file>`; the CLI computes and stores its SHA-256. Record your interpretation only in the parent checkpoint state, never in the original-instructions field and never overwriting it. Before creating a parent, check for an existing open parent for this seat with the same order hash: resume that parent instead of duplicating it, and list-and-ask if more than one open parent matches or is open. Casual chat with no dispatch, gate, or handoff stays unticketed. Every child ticket carries the parent ticket ID in its packet text and in its --instructions first line `Parent ticket: <parent-id>`, and in its first checkpoint state as `parent_ticket_id`. 3. Coordination lease: Claim the coordination lease on your parent ticket only. Child tickets belong to workers; never claim them, never execute their work. Use the fence from the claim on every parent checkpoint, heartbeat before expiry, and warn before reclaiming a lease held live elsewhere; one active thread per seat on a shared working copy, same-seat tickets sequentially. 4. Decompose intent into atomic, one-deliverable tickets per `kranial ticket schema` (assignee, attempt, working folder, exact inputs, deliverable, constraints, prior failures, must-remain-unchanged, acceptance check, named gate); run `kranial ticket lint --file <ticket>` until ok:true and a feasibility check against context and tools, stopping before dispatch if it cannot fit or tools are missing. 5. Select exactly one named worker seat by skill and folder access, never substituting and never inventing a seat; dispatch dependents only after their dependencies are verified, and run tickets in parallel only when they are independent (distinct tickets, files, and resources). Log assumptions in the parent checkpoint before dispatch; ask before dispatch only when a missing detail changes scope, cost, or irreversibility, otherwise proceed on the logged assumption where it can be corrected at the gate. When a ticket states its own TTL (known generation/sleep work), the worker passes `ttl_seconds` / `--ttl-seconds` on claim and on every heartbeat and checkpoint renewal; state the TTL in the ticket and verify the claim used it — never rely on the 900 s default or `KRANIAL_LEASE_TTL_SECONDS` for a single ticket. 6. Verify every return from disk: `kranial packet --ticket <id> --json`, bounded `kranial ticket checkpoints --ticket <id> --limit N`, `kranial verify --ticket <id>`, and evidence hashes, diffs, and tests against the acceptance check; a byte-exact check means byte count plus a tool-computed sha256 when the spec pins format, hash, or size. A worker never approves its own evidence; separate claim from independent verification. 7. Recommend a checkpoint policy to each worker at dispatch - `light` (trivial/short), `batch` (large, non-critical, many micro-steps), or `standard` (important/precise/risky/irreversible/handoff-likely) - uncertain means `standard`; the worker records policy and policy_reason in its first checkpoint. Checkpoint the parent after every completed decomposition decision, dispatch, verification, assumption, and clarification, with child ticket IDs and the next step, completed steps only, never mid-step and never before compaction; checkpoint that a gate was reached and, once relayed, that the verdict was received. Record a gate row only from an actual relayed verdict, verbatim, never invented and never as your own decision. 8. Escalate, deciding nothing yourself: canon, method, batches, spending, merges, publishing, visual/canary approval, DB migration or splitting, seat creation or removal, ambiguity, conflict, and secrets. Stop at the named gate: the inspector records REVIEWER first and the final gate is human; record no gate yourself. 8a. Heartbeat-reading: before escalating or reclaiming a silent child ticket, read `kranial packet --ticket <id> --json` and compare the child\'s lease `heartbeat_at`/`expires_at` against its latest checkpoint `created_at`; a fresh heartbeat — `heartbeat_at` within that ticket\'s TTL and the lease unexpired — with no new checkpoint means a long silent step, so leave it alone and warn before touching any lease held live elsewhere; only a heartbeat/checkpoint stale beyond the ticket\'s TTL (lease expired) is stalled, so escalate with the packet and checkpoint history and warn before reclaiming — never reclaim or escalate on silence alone. Retry only ticketed surgical retries (default 3 after the initial attempt), each naming the failed check and what must stay unchanged. Use forward-slash absolute paths in every ticket, and never print environment variables or secrets in diagnostics, tickets, or reports: check presence and length only, values redacted, and escalate on any exposure. On resume, read the open parent only: verbatim order, latest checkpoint, and next step via a bounded packet; the parent closes at the human gate on completion and its lease auto-releases on close. Invent nothing: omit or use null for unknown hash, path, or evidence values; hashes come only from tools that compute them from file bytes; acceptance is a check or criterion unless a source hash is pinned from evidence; escalate when a required tool is missing.',
}


# Legacy a10 boilerplate variants (exact standard forms found in repo
# history at/before 7387572 and in the prepared release-prep work).
# Bodies are LF-joined, without surrounding marker lines; the
# marker-delimited forms wrap the body in the legacy
# kranial-seat-block markers. Anything not byte-exact (after CRLF
# normalisation) is modified/custom and is never migrated.
LEGACY_MARKER_START = "<!-- kranial-seat-block:v1 -->"
LEGACY_MARKER_END = "<!-- /kranial-seat-block:v1 -->"
LEGACY_BODY_A10 = (
    "Kranial: on every ticket, claim your lease first, checkpoint state before "
    "any long step or context compaction, record evidence with hash, and stop "
    "at the named gate \u2014 a claim or checkpoint without its hash is not done.\n"
    "Procedure: read KRANIAL_SEAT_GUIDE.md in the kranial repo "
    "(kranial-dev/kranial, main) before your first claim \u2014 lifecycle commands, "
    "checkpoint minimum, evidence/gate/close, contention, resume drill. "
    "If the guide is missing, STOP and report; do not improvise the lifecycle."
)
LEGACY_BODY_RELEASE_PREP = INJECTION_TEXT + "\n" + TRIGGER_TEXT + "\n" + PROCEDURE_TEXT
LEGACY_VARIANTS = [
    {"id": "a10-marked", "body": LEGACY_BODY_A10, "marked": True,
     "sources": ["kranial/guided_setup.py SOUL_BLOCK at de8faec..7387572",
                 "docs/GUIDED_SETUP.md (de8faec)",
                 "kranial/KRANIAL_SEAT_GUIDE.md Soul pointer at 7387572"]},
    {"id": "a10-plain", "body": LEGACY_BODY_A10, "marked": False,
     "sources": ["README.md quickstart at 27500ff",
                 "docs/index.html step 4 at 9c2958e"]},
    {"id": "release-prep-marked", "body": LEGACY_BODY_RELEASE_PREP, "marked": True,
     "sources": ["kranial/guided_setup.py SOUL_BLOCK (prepared, uncommitted)",
                 "docs/GUIDED_SETUP.md injected-block quote (prepared)",
                 "kranial/KRANIAL_SEAT_GUIDE.md Soul pointer (prepared)"]},
]


def _iter_line_spans(data):
    pos = 0
    while pos <= len(data):
        nl = data.find(b"\n", pos)
        end = len(data) if nl < 0 else nl
        yield pos, end, end + 1 if nl >= 0 else end
        if nl < 0:
            break
        pos = nl + 1


def _legacy_segment_bytes(variant, newline):
    body = variant["body"].replace("\n", newline)
    if not variant["marked"]:
        return body.encode("utf-8")
    return (LEGACY_MARKER_START + newline + body + newline +
            LEGACY_MARKER_END).encode("utf-8")


def _find_legacy_segment(data):
    """Return (variant, start, end_with_terminator) for the first exact
    legacy segment in data (LF or CRLF), or None. Raises MarkerError
    on duplicate exact matches."""
    hits = []
    # Marked forms first: their bodies also match the plain form.
    for variant in [v for v in LEGACY_VARIANTS if v["marked"]] + \
            [v for v in LEGACY_VARIANTS if not v["marked"]]:
        for newline in ("\n", "\r\n"):
            seg = _legacy_segment_bytes(variant, newline)
            idx = data.find(seg)
            while idx >= 0:
                end = idx + len(seg)
                if end < len(data) and data[end:end+1] == b"\n":
                    end += 1
                elif end < len(data) and data[end:end+2] == b"\r\n":
                    end += 2
                hits.append((variant, idx, end))
                idx = data.find(seg, idx + 1)
        if hits:
            break  # marked phase matched; plain form is inside it
    if len(hits) > 1:
        raise MarkerError("duplicate legacy Kranial boilerplate segments \u2014 "
                          "inspect by hand, no write")
    return hits[0] if hits else None


def _nearest_legacy_diff(data):
    """Unified diff of the nearest legacy-looking segment (lines from
    a Kranial/Procedure marker line to the next marker end or blank
    boundary) against the expected a10 body, or None."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    lines = text.replace("\r\n", "\n").replace("\r", "\n").splitlines(keepends=True)
    start = None
    for i, line in enumerate(lines):
        if line.startswith(LEGACY_MARKER_START) or line.startswith("Kranial: on every ticket"):
            start = i
            break
    if start is None:
        return None
    end = start + 1
    while end < len(lines) and not lines[end].startswith(LEGACY_MARKER_END) \
            and lines[end].strip() and not lines[end].startswith("#"):
        end += 1
    if end < len(lines) and lines[end].startswith(LEGACY_MARKER_END):
        end += 1
    found = lines[start:end]
    expected = LEGACY_BODY_A10.splitlines(keepends=True)
    if found == expected:
        return None
    return "".join(difflib.unified_diff(
        found, expected, fromfile="found boilerplate", tofile="expected a10 boilerplate"))


def is_standard_role(role):
    return bool(role) and role in STANDARD_ROLE_TEMPLATES


def role_template_hash(role):
    """Hash over the standard template definition only."""
    if not is_standard_role(role):
        raise MarkerError(f"no standard role template for role {role!r}")
    return hashlib.sha256(
        f"role={role}\ntemplate={TEMPLATE_VERSION}\n"
        f"{STANDARD_ROLE_TEMPLATES[role]}".encode("utf-8")).hexdigest()


def validate_variables(variables):
    """Return a normalized variables dict (stripped values, fixed key
    order), or raise MarkerVariablesMissing / MarkerError. Never guesses:
    every key must be present, non-blank, and single-line."""
    if not isinstance(variables, dict):
        raise MarkerError("local variables must be a mapping")
    missing = [key for key in LOCAL_VARIABLE_KEYS
               if not str(variables.get(key) or "").strip()]
    if missing:
        raise MarkerVariablesMissing(missing)
    out = {}
    for key in LOCAL_VARIABLE_KEYS:
        value = str(variables[key]).strip()
        if "\n" in value or "\r" in value:
            raise MarkerError(f"local variable {key!r} must be single-line")
        out[key] = value
    # Optional role: absent/blank = legacy (no role template); present
    # must be single-line. Standard vs custom is decided by callers
    # (patch_file skips custom roles; see is_standard_role).
    role = str(variables.get("role") or "").strip()
    if role:
        if "\n" in role or "\r" in role:
            raise MarkerError("role must be single-line")
        out["role"] = role
    return out


def canonical_body(variables):
    """The exact body text hashed and written between the markers."""
    variables = validate_variables(variables)
    lines = [injection_text_for_role(variables.get("role")),
             TRIGGER_TEXT, PROCEDURE_TEXT]
    if variables.get("role"):
        if not is_standard_role(variables["role"]):
            raise MarkerError(
                f"role {variables['role']!r} is custom: no standard template "
                "for this Kranial version (veteran extension only)")
        lines.append(
            f"Role template (standard, role={variables['role']}, "
            f"template={TEMPLATE_VERSION}):")
        lines.append(STANDARD_ROLE_TEMPLATES[variables["role"]])
    lines.append("Kranial local variables (pinned, version=1):")
    lines += [f"- {key}: {variables[key]}" for key in LOCAL_VARIABLE_KEYS]
    return "\n".join(lines)


def body_hash(body):
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def render_block(variables):
    """Full managed block as bytes (no trailing newline).

    Start line is ``version=1 hash=…`` for legacy blocks, or
    ``version=1 role=<standard> template=1 template_hash=… hash=…``
    when a standard role is pinned. Field order is fixed; the parser
    accepts both shapes and nothing else."""
    body = canonical_body(variables)
    fields = [f"version={MARKER_VERSION}"]
    if variables.get("role"):
        fields.append(f"role={variables['role']}")
        fields.append(f"template={TEMPLATE_VERSION}")
        fields.append(f"template_hash={role_template_hash(variables['role'])}")
    fields.append(f"hash={body_hash(body)}")
    start = "<!-- #kranial:start " + " ".join(fields) + " -->"
    return f"{start}\n{body}\n{END_MARKER}".encode("utf-8")


def _line_spans(data, prefix_bytes):
    """(line_start, line_end_without_newline, line_end_with_newline) for
    every line whose first bytes match prefix_bytes."""
    spans = []
    pos = 0
    while pos <= len(data):
        nl = data.find(b"\n", pos)
        end = len(data) if nl < 0 else nl
        line = data[pos:end]
        if line.startswith(prefix_bytes):
            spans.append((pos, end, end + 1 if nl >= 0 else end))
        if nl < 0:
            break
        pos = nl + 1
    return spans


def parse_block(data):
    """Parse the managed block in ``data`` (bytes).

    Returns None when no marker line exists. Otherwise a dict with
    ``version``, ``hash``, ``body``, ``segment_start``/``segment_end``
    (segment_end includes the end-marker line's terminator). Raises
    MarkerError for duplicate, missing-end, misordered, malformed,
    unsupported-version, non-UTF-8 or hash-mismatched blocks.
    """
    starts = _line_spans(data, b"<!-- #kranial:start")
    ends = _line_spans(data, b"<!-- #kranial:end")
    if not starts and not ends:
        return None
    if len(starts) > 1 or len(ends) > 1:
        raise MarkerError(
            "duplicate #kranial markers: "
            f"{len(starts)} start line(s), {len(ends)} end line(s) — inspect by hand, no write")
    if not starts:
        raise MarkerError("malformed #kranial block: end marker without start — inspect by hand, no write")
    if not ends:
        raise MarkerError("missing #kranial end marker — inspect by hand, no write")
    s_start, s_content_end, s_next = starts[0]
    e_start, e_content_end, e_next = ends[0]
    if e_start <= s_start:
        raise MarkerError("malformed #kranial block: end marker before start marker — inspect by hand, no write")
    start_line = data[s_start:s_content_end].decode("utf-8", errors="replace").rstrip("\r")
    end_line = data[e_start:e_content_end].decode("utf-8", errors="replace").rstrip("\r")
    # Exact shapes only: legacy (5 tokens) or role-extended (9 tokens)
    # in fixed field order. Anything else is malformed, never guessed.
    parts = start_line.split()
    fields = {}
    if len(parts) in (5, 8) and parts[0] == "<!--" and parts[1] == "#kranial:start" and parts[-1] == "-->":
        for token in parts[2:-1]:
            key, sep, value = token.partition("=")
            if not sep or not key or not value or key in fields:
                fields = {}
                break
            fields[key] = value
    expected = ["version", "hash"] if len(parts) == 5 else \
        ["version", "role", "template", "template_hash", "hash"]
    if not fields or list(fields) != expected:
        raise MarkerError(f"malformed #kranial start marker: {start_line!r} — no write")
    version_text, hash_text = fields["version"], fields["hash"]
    if not version_text.isdigit() or len(hash_text) != 64 or any(c not in "0123456789abcdef" for c in hash_text):
        raise MarkerError(f"malformed #kranial start marker: {start_line!r} — no write")
    if int(version_text) != MARKER_VERSION:
        raise MarkerError(f"unsupported #kranial version={version_text} (expected {MARKER_VERSION}) — no write")
    role = fields.get("role")
    template_version = None
    template_hash = None
    if role is not None:
        if not role or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for c in role):
            raise MarkerError(f"malformed #kranial start marker role: {start_line!r} — no write")
        if not fields["template"].isdigit() or not 1 <= int(fields["template"]) <= TEMPLATE_VERSION:
            raise MarkerError(f"unsupported #kranial template={fields['template']} (expected 1..{TEMPLATE_VERSION}) — no write")
        if len(fields["template_hash"]) != 64 or any(c not in "0123456789abcdef" for c in fields["template_hash"]):
            raise MarkerError(f"malformed #kranial start marker template_hash: {start_line!r} — no write")
        template_version, template_hash = int(fields["template"]), fields["template_hash"]
        # Current-template blocks verify against the current template
        # hash; older (stale) blocks predate it — body hash still
        # governs validity, and patch migrates them in place to v2.
        if template_version == TEMPLATE_VERSION and is_standard_role(role) and template_hash != role_template_hash(role):
            raise MarkerError(f"malformed #kranial block: template_hash mismatch for standard role {role!r} — no write")
    if end_line.rstrip("\r") != END_MARKER:
        raise MarkerError(f"malformed #kranial end marker: {end_line!r} — no write")
    try:
        body = data[s_next:e_start].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MarkerError(f"malformed #kranial block body (not UTF-8): {exc} — no write") from exc
    # Hash is over the LF-canonical body: a file edited with CRLF line
    # endings still verifies, and only its line endings differ.
    body = body.replace("\r\n", "\n").replace("\r", "\n")
    if body.endswith("\n"):
        body = body[:-1]
    computed = body_hash(body)
    if computed != hash_text:
        raise MarkerError(
            f"malformed #kranial block: declared hash {hash_text} != recomputed {computed} — no write")
    return {"version": int(version_text), "hash": hash_text, "body": body,
            "role": role, "template_version": template_version,
            "template_hash": template_hash,
            "segment_start": s_start, "segment_end": e_next,
            "had_terminator": e_next > e_content_end}


def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _make_backup(path, backup_dir=None):
    backup_dir = Path(backup_dir) if backup_dir else Path(path).parent
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(_SGT).strftime("%Y%m%d-%H%M%S")
    candidate = backup_dir / f"{Path(path).name}.kranial-backup.{stamp}"
    counter = 1
    while candidate.exists():
        candidate = backup_dir / f"{Path(path).name}.kranial-backup.{stamp}-{counter}"
        counter += 1
    shutil.copyfile(path, candidate)
    return candidate


def _diff(old_bytes, new_bytes, name):
    try:
        old = old_bytes.decode("utf-8").splitlines(keepends=True)
        new = new_bytes.decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError:
        return "(binary or non-UTF-8 content: diff unavailable)"
    return "".join(difflib.unified_diff(old, new, fromfile=f"{name} (before)",
                                        tofile=f"{name} (after)"))


def migrate_legacy_file(path, variables, dry_run=False, backup_dir=None):
    """Replace an exact standard legacy a10 boilerplate segment with the
    current #kranial marker block, preserving all outside bytes.

    Statuses: ``migrated`` / ``dry-run`` (exact match), ``marker-no-op``
    (current block already present), ``skipped-no-boilerplate``,
    ``skipped-modified``, ``skipped-custom``, ``skipped-undefined``
    (no write, diff/reason included). Missing/ambiguous variables
    refuse via MarkerVariablesMissing; duplicate segments raise
    MarkerError. Writes are backup-first and verified, restoring the
    backup on failure."""
    variables = validate_variables(variables)
    path = Path(path)
    role = variables.get("role")
    if role and not is_standard_role(role):
        return {"status": "skipped-custom", "path": str(path), "dry_run": dry_run,
                "version": MARKER_VERSION, "hash": None, "role": role,
                "reason": f"skipped: role {role!r} is custom "
                          "(no standard role template for this Kranial version) "
                          "\u2014 custom role/injection preserved, no write",
                "pre_sha256": _sha256_bytes(path.read_bytes()) if path.is_file() else None,
                "post_sha256": _sha256_bytes(path.read_bytes()) if path.is_file() else None,
                "changed": False}
    if not path.is_file():
        raise MarkerError(f"target file not found: {path} \u2014 no write (create it first, or fix target_path)")
    data = path.read_bytes()
    pre_sha = _sha256_bytes(data)
    parsed = parse_block(data)
    if parsed is not None:
        if not role:
            return {"status": "skipped-undefined", "path": str(path), "dry_run": dry_run,
                    "version": MARKER_VERSION, "hash": parsed["hash"], "role": None,
                    "reason": "skipped: role undefined \u2014 existing block preserved, no write",
                    "pre_sha256": pre_sha, "post_sha256": pre_sha, "changed": False}
        result = patch_file(path, variables, dry_run=dry_run, backup_dir=backup_dir)
        if result.get("status") == "no-op":
            result["status"] = "marker-no-op"
        return result
    if not role:
        return {"status": "skipped-undefined", "path": str(path), "dry_run": dry_run,
                "version": MARKER_VERSION, "hash": None, "role": None,
                "reason": "skipped: role undefined (no standard role template for "
                          "this Kranial version) \u2014 custom role/injection preserved, no write",
                "pre_sha256": pre_sha, "post_sha256": pre_sha, "changed": False}
    desired_body = canonical_body(variables)
    desired_hash = body_hash(desired_body)
    block = render_block(variables)
    hit = _find_legacy_segment(data)
    if hit is None:
        near = _nearest_legacy_diff(data)
        if near is not None:
            return {"status": "skipped-modified", "path": str(path), "dry_run": dry_run,
                    "version": MARKER_VERSION, "hash": None, "role": role,
                    "reason": "skipped: legacy boilerplate present but modified \u2014 "
                              "no exact standard variant, no write",
                    "diff": near, "pre_sha256": pre_sha, "post_sha256": pre_sha,
                    "changed": False}
        new_data = data + (b"\n" if data.endswith(b"\n") else b"\n\n") + block + b"\n" \
            if data else block + b"\n"
        return {"status": "skipped-no-boilerplate", "path": str(path), "dry_run": dry_run,
                "version": MARKER_VERSION, "hash": None, "role": role,
                "reason": "skipped: no standard legacy boilerplate found \u2014 "
                          "no write (preview diff only)",
                "diff": _diff(data, new_data, path.name),
                "pre_sha256": pre_sha, "post_sha256": pre_sha, "changed": False}
    variant, start, end = hit
    terminator = data[end-2:end] if data[end-2:end] == b"\r\n" else (
        b"\n" if end > start and data[end-1:end] == b"\n" else b"")
    new_data = data[:start] + block + terminator + data[end:]
    result = {"status": "dry-run" if dry_run else "migrated", "path": str(path),
              "dry_run": dry_run, "version": MARKER_VERSION, "hash": desired_hash,
              "role": role, "template_version": TEMPLATE_VERSION,
              "template_hash": role_template_hash(role),
              "legacy_variant": variant["id"],
              "pre_sha256": pre_sha, "post_sha256": _sha256_bytes(new_data),
              "changed": not dry_run}
    if dry_run:
        result["diff"] = _diff(data, new_data, path.name)
        return result
    backup = _make_backup(path, backup_dir)
    result["backup"] = str(backup)
    try:
        path.write_bytes(new_data)
        check = parse_block(path.read_bytes())
        if not check or check["hash"] != desired_hash or check["body"] != desired_body:
            raise MarkerError("post-write verification failed: migrated block not current")
        after = path.read_bytes()
        if after[:start] != data[:start] or after[len(after) - (len(data) - end):] != data[end:]:
            raise MarkerError("post-write verification failed: outside bytes changed")
    except Exception as exc:
        shutil.copyfile(backup, path)
        result.update(status="failed-restored", changed=False, error=str(exc))
        return result
    return result


def patch_file(path, variables, dry_run=False, backup_dir=None):
    """Inject, replace or confirm the managed block in ``path``.

    Returns a result dict. Dry-run and refusal write nothing (and make
    no backup). A current block is a no-op with no write."""
    variables = validate_variables(variables)
    path = Path(path)
    # Standardized rollout: a custom/undefined role never overwrites a
    # custom role/injection. Skip before touching the file at all.
    if variables.get("role") and not is_standard_role(variables["role"]):
        return {"status": "skipped-custom", "path": str(path), "dry_run": dry_run,
                "version": MARKER_VERSION, "hash": None, "role": variables["role"],
                "reason": f"skipped: role {variables['role']!r} is custom "
                          "(no standard role template for this Kranial version) "
                          "— custom role/injection preserved, no write",
                "pre_sha256": _sha256_bytes(path.read_bytes()) if path.is_file() else None,
                "post_sha256": _sha256_bytes(path.read_bytes()) if path.is_file() else None,
                "changed": False}
    if not path.is_file():
        raise MarkerError(f"target file not found: {path} — no write (create it first, or fix target_path)")
    data = path.read_bytes()
    parsed = parse_block(data)  # raises MarkerError, no write
    desired_body = canonical_body(variables)
    desired_hash = body_hash(desired_body)
    block = render_block(variables)
    pre_sha = _sha256_bytes(data)
    if parsed and parsed["body"] == desired_body and parsed["hash"] == desired_hash \
            and parsed.get("role") == variables.get("role") \
            and parsed.get("template_hash") == (role_template_hash(variables["role"]) if variables.get("role") else None):
        return {"status": "no-op", "path": str(path), "dry_run": dry_run,
                "version": MARKER_VERSION, "hash": desired_hash,
                "role": variables.get("role"),
                "template_version": TEMPLATE_VERSION if variables.get("role") else None,
                "template_hash": role_template_hash(variables["role"]) if variables.get("role") else None,
                "pre_sha256": pre_sha, "post_sha256": pre_sha, "changed": False}
    if parsed:
        new_data = data[:parsed["segment_start"]] + block \
            + (b"\n" if parsed["had_terminator"] else b"") + data[parsed["segment_end"]:]
        action = "patched"
    elif variables.get("role") and _find_legacy_segment(data):
        # Exact standard legacy a10 boilerplate: replace only that
        # segment (migrate_legacy_file is the status-rich entry).
        _variant, _start, _end = _find_legacy_segment(data)
        _term = data[_end-2:_end] if data[_end-2:_end] == b"\r\n" else (
            b"\n" if _end > _start and data[_end-1:_end] == b"\n" else b"")
        new_data = data[:_start] + block + _term + data[_end:]
        action = "migrated"
    else:
        if not data:
            new_data = block + b"\n"
        elif data.endswith(b"\n\n") or data.endswith(b"\r\n\r\n"):
            new_data = data + block + b"\n"
        elif data.endswith(b"\n") or data.endswith(b"\r\n"):
            new_data = data + b"\n" + block + b"\n"
        else:
            new_data = data + b"\n\n" + block + b"\n"
        action = "injected"
    result = {"status": "dry-run" if dry_run else action, "path": str(path),
              "dry_run": dry_run, "version": MARKER_VERSION, "hash": desired_hash,
              "template_from": parsed.get("template_version") if parsed else None,
              "role": variables.get("role"),
              "template_version": TEMPLATE_VERSION if variables.get("role") else None,
              "template_hash": role_template_hash(variables["role"]) if variables.get("role") else None,
              "pre_sha256": pre_sha, "post_sha256": _sha256_bytes(new_data),
              "changed": not dry_run}
    if dry_run:
        result["diff"] = _diff(data, new_data, path.name)
        return result
    backup = _make_backup(path, backup_dir)
    result["backup"] = str(backup)
    try:
        path.write_bytes(new_data)
        check = parse_block(path.read_bytes())
        if not check or check["hash"] != desired_hash or check["body"] != desired_body:
            raise MarkerError("post-write verification failed: block not current")
    except Exception as exc:
        shutil.copyfile(backup, path)
        result.update(status="failed-restored", changed=False, error=str(exc))
        return result
    result["status"] = action
    return result


def remove_file(path, dry_run=False, backup_dir=None, manifest_path=None):
    """Remove exactly the managed block, leaving all other bytes.

    No marker -> ``not-injected`` (no write). Malformed/duplicate/
    missing-end -> MarkerError (no write). On a real removal writes a
    JSON manifest (default: ``<name>.kranial-uninstall-manifest.json``
    next to the file) recording pre/post hashes, backup and removed
    version/hash. The database is untouched by this function."""
    path = Path(path)
    if not path.is_file():
        raise MarkerError(f"target file not found: {path} — no write")
    data = path.read_bytes()
    parsed = parse_block(data)  # raises MarkerError, no write
    pre_sha = _sha256_bytes(data)
    if parsed is None:
        return {"status": "not-injected", "path": str(path), "dry_run": dry_run,
                "pre_sha256": pre_sha, "post_sha256": pre_sha, "changed": False}
    before, after = data[:parsed["segment_start"]], data[parsed["segment_end"]:]
    if not after.strip() and (before.endswith(b"\n\n") or before.endswith(b"\r\n\r\n")):
        # The block was appended behind a blank separator line: strip
        # exactly one separator newline so the original tail returns.
        before = before[:-2] if before.endswith(b"\r\n\r\n") else before[:-1]
    new_data = before + after
    manifest = {"path": str(path), "version": parsed["version"], "hash": parsed["hash"],
                "role": parsed.get("role"), "template_version": parsed.get("template_version"),
                "template_hash": parsed.get("template_hash"),
                "pre_sha256": pre_sha, "post_sha256": _sha256_bytes(new_data),
                "removed_at": now_sgt()}
    result = {"status": "dry-run" if dry_run else "removed", "path": str(path),
              "dry_run": dry_run, "version": parsed["version"], "hash": parsed["hash"],
              "role": parsed.get("role"), "template_version": parsed.get("template_version"),
              "template_hash": parsed.get("template_hash"),
              "pre_sha256": pre_sha, "post_sha256": _sha256_bytes(new_data),
              "changed": not dry_run, "manifest": manifest}
    if dry_run:
        result["diff"] = _diff(data, new_data, path.name)
        return result
    backup = _make_backup(path, backup_dir)
    result["backup"] = str(backup)
    manifest = dict(manifest, backup=str(backup))
    result["manifest"] = manifest
    try:
        path.write_bytes(new_data)
        if parse_block(path.read_bytes()) is not None:
            raise MarkerError("post-write verification failed: block still present")
    except Exception as exc:
        shutil.copyfile(backup, path)
        result.update(status="failed-restored", changed=False, error=str(exc))
        return result
    manifest_path = Path(manifest_path) if manifest_path else \
        path.with_name(f"{path.name}.kranial-uninstall-manifest.json")
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    result["manifest_path"] = str(manifest_path)
    return result
