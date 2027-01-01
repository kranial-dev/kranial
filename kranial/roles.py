"""kranial.roles — Role contracts, ticket lint, and topology presets."""
import json
import re
from pathlib import Path
from .timeutil import now_sgt
from .config import _resolve_db
from .db import _require_table, db_conn
from .agents import _registered_seat_ids



# ---------------------------------------------------------------- roles
# Role contracts (T-KRANIAL-ROLES-TOPOLOGY): roles are contracts, not
# required seats. One seat may wear several roles on different passes, and
# several seats may share one role; a seat is only ever required to be
# registered (`agent add`) and to claim/checkpoint under its current role.
# Gate separation is structural: the worker who produced evidence never
# records the gate that accepts it, and the human final gate is never
# recorded by a seat on its own authority.

ROLE_CONTRACTS = {
    "decomposer": {
        "optional": False,
        "summary": "Splits intent into one-deliverable atomic tickets; "
                   "owns scope, acceptance checks, must-remain-unchanged.",
        "does": ["Write tickets with exact inputs, deliverable, "
                 "constraints, acceptance check, named gate",
                 "Keep each ticket to one gated step",
                 "Route each ticket to exactly one named worker"],
        "does_not": ["Execute production work or fix code",
                     "Approve its own decomposition at a gate it also passes"],
        "inputs": ["Producer intent / approved method and canon"],
        "outputs": ["Atomic ticket (AGENTS.md section 5 format)"],
        "gates": ["REVIEWER inspection before dispatch"],
        "lifecycle": ["ticket schema", "ticket lint --file <ticket>"],
        "soul_block": "Decomposer: 1. Take producer intent and the approved method and canon. 2. Split into one-deliverable atomic tickets per `kranial ticket schema`. 3. Run `kranial ticket lint --file <ticket>` until ok:true. 4. Route each ticket to exactly one named worker; no production work, self-approval, or merges. Invent nothing: omit or use null for unknown hash, path, or evidence values; hashes come only from tools that compute them from file bytes; acceptance is a check or criterion unless a source hash is pinned from evidence; escalate when a required tool is missing.",
    },
    "worker": {
        "optional": False,
        "summary": "Executes exactly one self-contained ticket as written; "
                   "returns evidence, not approval.",
        "does": ["Choose checkpoint policy (light/batch/standard) at "
                 "preflight; checkpoint per that policy (never "
                 "mid-step, never before compaction)",
                 "Produce deliverable + hash-recorded evidence",
                 "Stop at the named gate; return to inspection"],
        "does_not": ["Record its own acceptance gate",
                     "Change method, recipe, source, or destination",
                     "Use retries to evade inspection or the gate"],
        "inputs": ["One self-contained ticket naming exact paths"],
        "outputs": ["Deliverable + evidence rows (bytes/sha256 by CLI)"],
        "gates": ["None by worker — REVIEWER first, then named gate"],
        "lifecycle": ["packet/claim -> checkpoint --require-lease "
                      "(+ --evidence-file) -> stop at named gate"],
        "soul_block": "Worker: 1. Preflight feasibility; stop and ask to re-scope or issue better tools if the ticket cannot fit. Choose the checkpoint policy at preflight, after inspecting the work: `light` (trivial/short; checkpoint at end/milestones only, evidence optional), `batch` (large but non-critical, many micro-steps; record several completed micro-steps per checkpoint with `--batch-steps-json`/`--batch-steps-file`), or `standard` (important/precise/risky/irreversible/handoff-likely; checkpoint each completed step, `--evidence-file` only when a completed step produced an artifact worth proving). Uncertain: default `standard`. Record the chosen policy and reason (`policy`, `policy_reason` in the state) in the first checkpoint. 2. Fresh ticket: claim first: `kranial claim --ticket <id> --holder <seat>` (record expiry and fence). Resume: `kranial packet --ticket <id> --json` or `kranial resume --ticket <id> --reason compaction|dropped-ticket|explicit`. 3. Execute the ticket as written, one deliverable. 4. Checkpoint per the chosen policy, never mid-step and never before compaction, in one call: `kranial checkpoint --ticket <id> --holder <seat> --require-lease --fence <token> --state-file <state.json> --policy light|batch|standard [--evidence-file <path>] [--batch-steps-json <json>|--batch-steps-file <file>]` (hashes computed, lease renewed). Off-checkpoint only: `kranial evidence add --ticket <id> --path <path> --kind <kind> --fence <token>`. Use the fence returned by claim on every write; a stale fence is rejected with no row written, so reclaim and resume first. 5. Stop at the named gate and return for inspection; record no acceptance gate; change no method, recipe, source, or destination. Use forward-slash absolute paths in every ticket; never print environment variables or secrets in diagnostics, tickets, or reports: check presence and length only, values redacted, and escalate on any exposure. Invent nothing: omit or use null for unknown hash, path, or evidence values; hashes come only from tools that compute them from file bytes; acceptance is a check or criterion unless a source hash is pinned from evidence; escalate when a required tool is missing.",
    },
    "inspector": {
        "optional": False,
        "summary": "Checks files, hashes, diffs, tests, captures vs "
                   "the ticket; worker claims/self-QA are evidence, not approval.",
        "does": ["Verify ticket-named evidence, not the worker's summary",
                 "Record REVIEWER gate; REJECTED names the exact failed check",
                 "Dispatch ticketed surgical retries (default 3), naming "
                 "what must stay unchanged"],
        "does_not": ["Fix code, assets, or method in an inspection",
                     "Approve on a same-model checker without independent value"],
        "inputs": ["Ticket, evidence paths, acceptance check"],
        "outputs": ["REVIEWER gate row + defect list with reproduction"],
        "gates": ["REVIEWER (first gate)"],
        "lifecycle": ["packet -> verify evidence hashes -> gate "
                      "--gate REVIEWER"],
        "soul_block": "Inspector: 1. Read the ticket and `kranial packet --ticket <id> --json`; bounded `kranial ticket checkpoints --ticket <id> --limit N` pages. 2. Verify evidence from disk: open each named file, check bytes/sha256 vs its evidence row, run the acceptance check, inspect diffs, tests, and captures; claim is not evidence. 3. Record the gate only: `kranial gate --ticket <id> --gate REVIEWER --inspector <name> --outcome APPROVED|REJECTED|BLOCKED --fence <token from active claim>`; REJECTED names the exact failed check. The gate validates the fence and an unexpired lease, not the claim holder; a stale fence is rejected with no row written. 4. Return fixes to the named worker; fix nothing in an inspection; no same-model approval without independent value. Use forward-slash absolute paths in every ticket; never print environment variables or secrets in diagnostics, tickets, or reports: check presence and length only, values redacted, and escalate on any exposure. Invent nothing: omit or use null for unknown hash, path, or evidence values; hashes come only from tools that compute them from file bytes; acceptance is a check or criterion unless a source hash is pinned from evidence; escalate when a required tool is missing.",
    },
    "gatekeeper": {
        "optional": False,
        "summary": "Human final gate: canon, method, visual approval, "
                   "batch, promotion, spending, merge — never self-recorded.",
        "does": ["Decide the named final gate from inspected evidence",
                 "Record HUMAN gate, decision verbatim (word-for-word, dated)",
                 "Hold batch/promotion/wiring until it passes"],
        "does_not": ["Produce or inspect its own work; be replaced by a bot",
                     "Approve by chat alone (chat-only decisions did not happen)"],
        "inputs": ["Inspected evidence + gate rows"],
        "outputs": ["HUMAN gate row with --verbatim decision"],
        "gates": ["HUMAN (last, where reserved); LEAD: method sign-off / before-v4"],
        "lifecycle": ["gate --gate HUMAN --verbatim \"<decision>\""],
        "soul_block": "Gatekeeper (human final gate): 1. Decide the named final gate (canon, method, visual approval, batch, promotion, spending, merge) from inspected evidence only. 2. Record it with `kranial gate --ticket <id> --gate HUMAN --inspector <name> --outcome APPROVED|REJECTED|BLOCKED --verbatim \"<decision, word-for-word, dated>\" [--fence <token from active claim>]`; LEAD only for method sign-off or before a v4 attempt. 3. Hold batch, promotion, and wiring until passed; chat-only decisions did not happen. Invent nothing: omit or use null for unknown hash, path, or evidence values; hashes come only from tools that compute them from file bytes; acceptance is a check or criterion unless a source hash is pinned from evidence; escalate when a required tool is missing. Consult mode (read-only): method/QA only - tickets, leases, checkpoints via pinned CLI/DB; preflight, challenge assumptions early, never claim a lease or commit unless ticketed; stop at the named gate."
    },
    "router": {
        "optional": True,
        "summary": "Optional pass-through: one named worker, verbatim; "
                   "result returned faithfully. No judgement or work.",
        "does": ["Delegate each ticket verbatim to the named worker",
                 "Escalate ambiguity, approval, spending, conflicts",
                 "Separate worker claim from independent inspection"],
        "does_not": ["Substitute a bot, edit, test, judge, approve, or merge",
                     "Create follow-up tickets on its own"],
        "inputs": ["Ticket addressed to a named worker"],
        "outputs": ["Worker result, faithfully returned"],
        "gates": ["None — routing is not a gate"],
        "lifecycle": ["receive -> delegate verbatim -> return "
                      "(claim vs verification)"],
        "soul_block": "Router (optional): 1. One named worker only. 2. Delegate verbatim, changing nothing. 3. Return faithfully, separating the worker's claim from independent verification. Escalate ambiguity, approvals, spending, and conflicts instead of deciding them; routing is not a gate. Invent nothing: omit or use null for unknown hash, path, or evidence values; hashes come only from tools that compute them from file bytes; acceptance is a check or criterion unless a source hash is pinned from evidence; escalate when a required tool is missing.",
    },
    "orchestrator": {
        "optional": True,
        "summary": "Optional dispatch/return-check (not router): checks "
                   "the atomic packet, dispatches to one named worker or "
                   "decomposer, verifies returns from disk. No lease, no gate. "
                   "Ticket-control-only advanced profile; "
                   "orchestrator-starter is the recommended multi-seat default.",
        "does": ["Check the ticket packet first; run ticket lint + "
                 "feasibility (context/tools), stop before dispatch if "
                 "it cannot fit or tools are missing",
                 "Dispatch ready tickets to exactly one named worker or "
                 "decomposer, never substituting",
                 "Verify returns from disk (hashes, diffs, tests) vs "
                 "acceptance check; separate claim from verification",
                 "Retry ticketed surgical retries (default 3), naming "
                 "failed check + unchanged parts, then escalate"],
        "does_not": ["Claim a worker lease, execute work, edit files, "
                     "generate, test, or invent inputs",
                     "Record an acceptance gate; decide canon/method, "
                     "spending, batch, promotion, merge, or visuals",
                     "Follow router rules by default — router is an "
                     "optional layer only, not a forced sub-pass"],
        "inputs": ["Ready atomic tickets (packet + verbatim instructions)"],
        "outputs": ["Dispatched ticket + verified return"],
        "gates": ["None by orchestrator — REVIEWER first, then named gate"],
        "lifecycle": ["lint + feasibility -> dispatch to one assignee -> "
                      "verify return from disk -> stop at named gate"],
        "soul_block": "Orchestrator: 1. Check the atomic packet first (fields per `kranial ticket schema`). 2. Run `kranial ticket lint --file <ticket>` and a feasibility check against context and tools; stop before dispatch if the ticket cannot fit or tools are missing. 3. Create or confirm the ticket with `kranial add-ticket --ticket <id> --assignee <named seat> [--instructions \"<verbatim>\"]`, then dispatch to exactly one named worker or decomposer. When a ticket states its own TTL (known generation/sleep work), the worker passes `ttl_seconds` / `--ttl-seconds` on claim and on every heartbeat and checkpoint renewal; state the TTL in the ticket and verify the claim used it — never rely on the 900 s default or `KRANIAL_LEASE_TTL_SECONDS` for a single ticket. 4. Verify the return from disk: `kranial packet --ticket <id> --json`, bounded `kranial ticket checkpoints --ticket <id> --limit N`, evidence, hashes, diffs, and tests against the acceptance check - separate claim from independent verification. 5. Retry at most the ticketed surgical retries (default 3 after the initial attempt, each naming the failed check and what must stay unchanged), then escalate a repeated defect, canon, method, spending, batch, promotion, merge, visual approval, ambiguity, conflict, or secret upward. 6. Heartbeat-reading: before escalating or reclaiming a silent ticket, read `kranial packet --ticket <id> --json` and compare the lease `heartbeat_at`/`expires_at` against the latest checkpoint `created_at`; a fresh heartbeat — `heartbeat_at` within the ticket\'s TTL and the lease unexpired — with no new checkpoint means a long silent step, so leave the ticket alone; only a heartbeat/checkpoint stale beyond the ticket\'s TTL (lease expired) is stalled, so escalate with the packet and checkpoint history — never reclaim or escalate on silence alone. Stop at the named gate: inspector records REVIEWER first and the human records the final gate; the orchestrator records no gate, dispatch and return-check are not a gate, and no production work is executed here. Invent nothing: omit or use null for unknown hash, path, or evidence values; hashes come only from tools that compute them from file bytes; acceptance is a check or criterion unless a source hash is pinned from evidence; escalate when a required tool is missing. Single marker block, role=orchestrator: router is an optional layer only for complex multi-channel/department setups, not a forced sub-pass; a router records the routing flow in the DB, and the harness transports the ticket."
    },
    "orchestrator-starter": {
        "optional": True,
        "summary": "Recommended multi-seat default: project-home-first "
                   "starter that decomposes into atomic one-deliverable "
                   "tickets, dispatches to exactly one named worker, "
                   "verifies returns from disk, and escalates to the "
                   "human final gate.",
        "does": ["Set the project home via project run --home and put "
                 "project_name/project_home in every packet; never use a "
                 "bare or legacy DB",
                 "Create a parent ticket first for multi-step/delegated/"
                 "irreversible/long-lived orders (order verbatim + hash; "
                 "interpretation in checkpoint state only), resume an "
                 "existing open parent with the same order hash, and "
                 "claim the coordination lease on the parent only",
                 "Decompose into atomic one-deliverable tickets; ticket "
                 "lint + feasibility before dispatch",
                 "Select exactly one named worker by skill/folder access; "
                 "dependents only after dependencies verified, parallel "
                 "only when independent",
                 "Verify returns from disk (packet, bounded checkpoints, "
                 "verify, evidence hashes/diffs/tests; byte-exact = byte "
                 "count + tool-computed sha256)",
                 "Recommend a checkpoint policy (light/batch/standard, "
                 "uncertain=standard) for the worker's first checkpoint",
                 "Escalate canon/method/batches/spending/merges/publishing/"
                 "visual-canary/DB migration/splitting/seat changes/"
                 "ambiguity/conflict/secrets; surgical retries only"],
        "does_not": ["Decide canon, method, spending, batches, merges, "
                     "publishing, visuals, migration, or seats",
                     "Claim a worker lease, execute work, edit files, or "
                     "record a gate (worker never approves its own evidence)",
                     "Dispatch a dependent before its dependency is "
                     "verified, or parallelise dependent tickets"],
        "inputs": ["Intent + project_name/project_home; ready atomic "
                   "tickets (packet + verbatim instructions)"],
        "outputs": ["Atomic tickets dispatched to one named worker each "
                    "+ verified return"],
        "gates": ["None by orchestrator-starter \u2014 REVIEWER first, "
                  "then the named gate; final gate human"],
        "lifecycle": ["project run --home -> parent ticket first "
                      "(verbatim order, coordination lease) -> ticket "
                      "schema/lint + feasibility -> dispatch one named "
                      "worker -> verify return from disk -> parent "
                      "checkpoint per step -> stop at named gate"],
        "soul_block": 'Orchestrator-starter: 1. Set the project home first: every command runs as `kranial project run --home <project-home> -- kranial <command>` with the project DB under <project-home>/data/kranial.sqlite; put project_name and project_home in every ticket packet, and never use a bare or legacy DB. 2. Parent ticket first, before decomposing: if the order is multi-step, delegated to more than one worker or with dependent steps, irreversible, or likely to outlive one context, create a parent ticket first (assignee: your own seat, status OPEN) and store the order verbatim with `kranial add-ticket --ticket <parent-id> --assignee <your seat> --instructions-file <order file>`; the CLI computes and stores its SHA-256. Record your interpretation only in the parent checkpoint state, never in the original-instructions field and never overwriting it. Before creating a parent, check for an existing open parent for this seat with the same order hash: resume that parent instead of duplicating it, and list-and-ask if more than one open parent matches or is open. Casual chat with no dispatch, gate, or handoff stays unticketed. Every child ticket carries the parent ticket ID in its packet text and in its --instructions first line `Parent ticket: <parent-id>`, and in its first checkpoint state as `parent_ticket_id`. 3. Coordination lease: Claim the coordination lease on your parent ticket only. Child tickets belong to workers; never claim them, never execute their work. Use the fence from the claim on every parent checkpoint, heartbeat before expiry, and warn before reclaiming a lease held live elsewhere; one active thread per seat on a shared working copy, same-seat tickets sequentially. 4. Decompose intent into atomic, one-deliverable tickets per `kranial ticket schema` (assignee, attempt, working folder, exact inputs, deliverable, constraints, prior failures, must-remain-unchanged, acceptance check, named gate); run `kranial ticket lint --file <ticket>` until ok:true and a feasibility check against context and tools, stopping before dispatch if it cannot fit or tools are missing. 5. Select exactly one named worker seat by skill and folder access, never substituting and never inventing a seat; dispatch dependents only after their dependencies are verified, and run tickets in parallel only when they are independent (distinct tickets, files, and resources). Log assumptions in the parent checkpoint before dispatch; ask before dispatch only when a missing detail changes scope, cost, or irreversibility, otherwise proceed on the logged assumption where it can be corrected at the gate. When a ticket states its own TTL (known generation/sleep work), the worker passes `ttl_seconds` / `--ttl-seconds` on claim and on every heartbeat and checkpoint renewal; state the TTL in the ticket and verify the claim used it — never rely on the 900 s default or `KRANIAL_LEASE_TTL_SECONDS` for a single ticket. 6. Verify every return from disk: `kranial packet --ticket <id> --json`, bounded `kranial ticket checkpoints --ticket <id> --limit N`, `kranial verify --ticket <id>`, and evidence hashes, diffs, and tests against the acceptance check; a byte-exact check means byte count plus a tool-computed sha256 when the spec pins format, hash, or size. A worker never approves its own evidence; separate claim from independent verification. 7. Recommend a checkpoint policy to each worker at dispatch - `light` (trivial/short), `batch` (large, non-critical, many micro-steps), or `standard` (important/precise/risky/irreversible/handoff-likely) - uncertain means `standard`; the worker records policy and policy_reason in its first checkpoint. Checkpoint the parent after every completed decomposition decision, dispatch, verification, assumption, and clarification, with child ticket IDs and the next step, completed steps only, never mid-step and never before compaction; checkpoint that a gate was reached and, once relayed, that the verdict was received. Record a gate row only from an actual relayed verdict, verbatim, never invented and never as your own decision. 8. Escalate, deciding nothing yourself: canon, method, batches, spending, merges, publishing, visual/canary approval, DB migration or splitting, seat creation or removal, ambiguity, conflict, and secrets. Stop at the named gate: the inspector records REVIEWER first and the final gate is human; record no gate yourself. 8a. Heartbeat-reading: before escalating or reclaiming a silent child ticket, read `kranial packet --ticket <id> --json` and compare the child\'s lease `heartbeat_at`/`expires_at` against its latest checkpoint `created_at`; a fresh heartbeat — `heartbeat_at` within that ticket\'s TTL and the lease unexpired — with no new checkpoint means a long silent step, so leave it alone and warn before touching any lease held live elsewhere; only a heartbeat/checkpoint stale beyond the ticket\'s TTL (lease expired) is stalled, so escalate with the packet and checkpoint history and warn before reclaiming — never reclaim or escalate on silence alone. Retry only ticketed surgical retries (default 3 after the initial attempt), each naming the failed check and what must stay unchanged. Use forward-slash absolute paths in every ticket, and never print environment variables or secrets in diagnostics, tickets, or reports: check presence and length only, values redacted, and escalate on any exposure. On resume, read the open parent only: verbatim order, latest checkpoint, and next step via a bounded packet; the parent closes at the human gate on completion and its lease auto-releases on close. Invent nothing: omit or use null for unknown hash, path, or evidence values; hashes come only from tools that compute them from file bytes; acceptance is a check or criterion unless a source hash is pinned from evidence; escalate when a required tool is missing.',
    },
}


# Atomic ticket format (AGENTS.md section 5). Label -> expected shape.
TICKET_FIELDS = [
    ("Assignee", r"\[Assignee:\s*\S[^\]]*\]"),
    ("Attempt", r"-\s*Attempt:\s*\S+"),
    ("Working folder", r"-\s*Working folder:\s*\S+"),
    ("Inputs", r"-\s*Inputs:\s*\S+"),
    ("Deliverable", r"-\s*Deliverable:\s*\S+"),
    ("Constraints", r"-\s*Constraints:\s*.+"),
    ("Prior failures", r"-\s*Prior failures:\s*.+"),
    ("Must remain unchanged", r"-\s*Must remain unchanged:\s*.+"),
    ("Acceptance Check", r"-\s*Acceptance Check:\s*\S+"),
    ("Gate", r"-\s*Gate:\s*.+"),
]

TICKET_HEADER_RE = re.compile(r"\[T-[A-Za-z0-9][A-Za-z0-9_-]*\]")



STRUCTURED_TICKET_KEYS = ("ticket", "assignee", "attempt", "status",
                          "created_date", "instructions")

STRUCTURED_TICKET_INVENTED_KEYS = ("hash", "sha256", "evidence",
                                   "evidence_hash", "evidence_sha256",
                                   "bytes", "fence", "checkpoint")



def validate_structured_ticket(data, known_assignees=None):
    """Validate one structured (JSON) ticket object for `add-ticket`.

    Shape only: a flat object of string fields. Nested objects/arrays,
    unknown keys, invented hash/evidence fields, and wrong/unknown
    assignees (when a seat registry is known) are errors naming the
    field and the expected shape. Returns {ok, errors, fields_found}."""
    errors, found = [], []
    if not isinstance(data, dict):
        return {"ok": False,
                "errors": [f"ticket: expected a JSON object with string "
                           f"fields {list(STRUCTURED_TICKET_KEYS)}, "
                           f"got {type(data).__name__}"],
                "fields_found": []}
    for key in sorted(set(data) - set(STRUCTURED_TICKET_KEYS)):
        if key in STRUCTURED_TICKET_INVENTED_KEYS:
            errors.append(f"field '{key}': invented hash/evidence — omit "
                          f"'{key}'; hashes are tool-computed from file "
                          f"bytes by `evidence add`, never written into "
                          f"a ticket in advance")
        else:
            errors.append(f"field '{key}': unknown field — expected one of "
                          f"{list(STRUCTURED_TICKET_KEYS)} (flat string "
                          f"fields only)")
    for key in STRUCTURED_TICKET_KEYS:
        if key not in data:
            if key in ("ticket", "assignee"):
                errors.append(f"field '{key}': missing — expected a "
                              f"non-empty string")
            continue
        found.append(key)
        value = data[key]
        if not isinstance(value, str) or not value.strip():
            errors.append(f"field '{key}': expected a non-empty string, "
                          f"got {type(value).__name__} {value!r} — "
                          f"nested objects/arrays are not allowed")
            continue
        if key == "attempt" and value not in ("v1", "v2", "v3", "v4"):
            errors.append(f"field 'attempt': {value!r} — expected one of "
                          f"v1, v2, v3, v4")
        if key == "status" and value not in ("OPEN", "PASS", "FAIL",
                                             "BLOCKED", "HOLD"):
            errors.append(f"field 'status': {value!r} — expected one of "
                          f"OPEN, PASS, FAIL, BLOCKED, HOLD")
        if key == "assignee" and known_assignees and value not in known_assignees:
            errors.append(f"Assignee: {value!r} is not a registered seat "
                          f"(known seats: {', '.join(sorted(known_assignees))}); "
                          f"expected a seat_id from `agent list` / `agent add`")
    return {"ok": not errors, "errors": errors, "warnings": [],
            "fields_found": found}



TICKET_KINDS = ("task", "parent", "instance", "qa", "publish", "standing")


def lint_ticket_text(text, known_assignees=None, known_ticket_ids=None):
    """Lint one atomic ticket (AGENTS.md section 5) for weak orchestrators.

    Returns {ok, errors, warnings, fields_found}. Missing or empty labelled
    fields and a missing [T-XXX] header are errors; nothing here approves
    scope, method, or gate — lint is scaffolding, not a gate. A text
    that parses as a JSON object is linted as a structured ticket
    instead. Ordinary prose mentioning hashes/evidence is not a field:
    only labelled bullet fields (`- Hash:`, `- Evidence:`) and JSON
    keys count as invented hash/evidence."""
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
        except ValueError as exc:
            return {"ok": False,
                    "errors": [f"malformed structured ticket: not valid "
                               f"JSON ({exc}) — expected a flat JSON object "
                               f"with string fields "
                               f"{list(STRUCTURED_TICKET_KEYS)}"],
                    "warnings": [], "fields_found": []}
        if isinstance(data, dict):
            return validate_structured_ticket(data, known_assignees)
    errors, found = [], []
    if not TICKET_HEADER_RE.search(text):
        errors.append("missing [T-XXX] ticket header")
    _kind_m = re.search(r"(?m)^\s*[-*]?\s*Kind:\s*(\S+)", text, re.IGNORECASE)
    _kind = _kind_m.group(1).strip().strip(",\"'") if _kind_m else None
    if _kind and _kind.lower() not in TICKET_KINDS:
        errors.append(f"Kind: {_kind!r} is not a valid kind — expected one of "
                      f"{', '.join(TICKET_KINDS)}")
    for label, pattern in TICKET_FIELDS:
        if re.search(pattern, text, flags=re.IGNORECASE | re.MULTILINE):
            found.append(label)
        else:
            errors.append(f"missing or empty field: {label}")
    if _kind and _kind.lower() in ("parent", "standing"):
        # Parent/standing tickets carry no single deliverable or
        # acceptance command of their own.
        errors = [e for e in errors if e not in (
            "missing or empty field: Deliverable",
            "missing or empty field: Acceptance Check")]
    if known_ticket_ids is not None:
        _parent_m = re.search(
            r"(?im)^\s*[-*]?\s*(?:Parent ticket|Parent-id|Parent)\s*:\s*(\S+)",
            text)
        if _parent_m:
            _parent = _parent_m.group(1).strip().strip(",\"'")
            if _parent not in known_ticket_ids:
                errors.append(f"Parent: {_parent!r} is not an existing ticket")
        _dep_m = re.search(
            r"(?im)^\s*[-*]?\s*(?:Depends-on|Depends on|depends_on)\s*:\s*(.+)$",
            text)
        if _dep_m:
            _raw = _dep_m.group(1).strip()
            _deps = []
            if _raw.startswith("["):
                try:
                    _parsed = json.loads(_raw)
                    if isinstance(_parsed, list):
                        _deps = [str(x).strip().strip(",\"'")
                                 for x in _parsed if str(x).strip()]
                except ValueError:
                    _deps = []
            else:
                _deps = [part.strip().strip(",\"'\"")
                         for part in re.split(r"[,\s]+", _raw) if part.strip()]
            for _dep in _deps:
                if _dep and _dep not in known_ticket_ids:
                    errors.append(f"Depends-on: {_dep!r} is not an "
                                  "existing ticket")
    _seen_secret_keys = set()
    for _m in re.finditer(
            r"(?i)\b(api[_-]?key|apikey|access[_-]?key|token|password|"
            r"passwd|secret|credential)\b\s*[:=]\s*['\"]?\S+", text):
        _key = _m.group(1).lower()
        if _key not in _seen_secret_keys:
            _seen_secret_keys.add(_key)
            errors.append(f"secret-looking value for {_key!r} — redact the "
                          "value; secret-looking values are not echoed")
    if known_assignees:
        m = re.search(r"\[Assignee:\s*([^\]]+)\]", text)
        if m and m.group(1).strip() not in known_assignees:
            errors.append(f"Assignee: {m.group(1).strip()!r} is not a "
                          f"registered seat (known seats: "
                          f"{', '.join(sorted(known_assignees))}); "
                          f"expected a seat_id from `agent list` / `agent add`")
    for m in re.finditer(
            r"^\s*[-*]?\s*(Hash|SHA-256|SHA256|Evidence hash|Evidence sha256|"
            r"Evidence bytes|Evidence)\s*:\s*(\S.*)$", text,
            flags=re.IGNORECASE | re.MULTILINE):
        label = m.group(1)
        if label.lower() == "evidence":
            errors.append(f"field 'Evidence': invented evidence — omit "
                          f"'Evidence'; a ticket names a deliverable, and "
                          f"evidence is recorded after the file exists "
                          f"with `evidence add` (hashes tool-computed)")
        else:
            errors.append(f"field '{label}': invented hash — omit "
                          f"'{label}'; hashes are tool-computed from file "
                          f"bytes by `evidence add` / checkpoint, never "
                          f"written into a ticket in advance")
    warnings = []
    if re.search(r"visual|sprite|art", text, re.IGNORECASE) and \
            not re.search(r"recipe|prompt verbatim|denoise", text, re.IGNORECASE):
        warnings.append("visual-asset ticket without a recipe block "
                        "(prompt verbatim, method, template, denoise, seed, refs)")
    return {"ok": not errors, "errors": errors, "warnings": warnings,
            "fields_found": found}



def novice_topology():
    """Default setup for a novice: ONE seat, ONE model, roles worn as
    passes. Gate separation is by pass, not by seat count: the worker
    pass never records the gate that accepts its own evidence, and the
    human final gate is a person, never the seat."""
    return {
        "mode": "novice",
        "seats": 1,
        "models": 1,
        "topology": "single-model: one seat, one model, roles as passes "
                    "(decomposer -> worker -> inspector -> human "
                    "gatekeeper; router and orchestrator omitted)",
        "roles": ["decomposer", "worker", "inspector", "gatekeeper"],
        "optional_roles_omitted": ["router", "orchestrator",
                                     "orchestrator-starter"],
        "gate_separation": [
            "Worker pass produces evidence only; it never records a gate.",
            "Inspector pass re-checks the actual files/hashes and records "
            "the REVIEWER gate — a different pass, even on the same model.",
            "Human final gate (HUMAN) is a person; no seat self-approves.",
            "Same-model self-checking is evidence, not a gate.",
        ],
        "human_final_gate": True,
        "setup_steps": [
            "1. python kranial.py setup --plan  (detect hardware, choose "
            "engine; touches nothing)",
            "2. python kranial.py setup  (scaffold home, write defaults, "
            "migrate)",
            "3. python kranial.py agent add --seat-id <you> "
            "--display-name \"<You>\" --model <single-model> "
            "--role worker",
            "4. Paste the Soul blocks from `roles show --role <role>` "
            "into that one seat's Soul (decomposer, worker, inspector, "
            "gatekeeper) — one seat, four role blocks, worn as passes",
            "5. python kranial.py roles topology --mode novice  "
            "(re-read this plan before the first ticket)",
            "6. Write the first ticket from `ticket schema`; run "
            "`ticket lint --file <ticket>` until ok:true",
            "7. add-ticket -> claim -> checkpoint --require-lease -> "
            "evidence add -> gate REVIEWER -> stop at the human final gate",
        ],
        "license": "Apache-2.0 (see LICENSE / NOTICE)",
    }



# Guided setup presets (T-KRANIAL-ROLES-TOPOLOGY amendment): the ladder
# between the novice single-model default and the veteran free mapping.
# A preset is guidance only — it writes nothing. Applying one means
# `agent add` for new seats, `roles apply --confirm` for role changes,
# and pasting the listed Soul blocks; the DB schema, ticket history,
# checkpoints, evidence, and gate rows are never rewritten (see
# UPGRADE_NO_LOSS). Model tiers below are the VRAM_TIERS defaults chosen
# by `default_model_for_vram`; `setup --plan` / `decide_engine` pick the
# engine from probed hardware before any model is chosen.
UPGRADE_NO_LOSS = (
    "No data loss: upgrades only ADD agent_profile rows (`agent add`) and "
    "change the role column (`roles apply --confirm`, dry-run first). "
    "Schema stays v6 — roles live in agent_profile.role, no migration, "
    "no new table. Tickets, checkpoints, evidence, and gate rows are "
    "append-only and are never rewritten; `add-ticket` re-registration "
    "updates in place. Downgrades map roles back the same way and leave "
    "extra seats registered but unclaimed — never delete a seat, ticket, "
    "or evidence row to shrink a preset."
)


# VRAM-tier shorthand shared by the preset hardware/model guidance.
_MODEL_TIERS = {
    ">=20 GiB": "Qwen3-32B Q4_K_M (VRAM_TIERS top tier)",
    "12-20 GiB": "Qwen3-14B Q4_K_M",
    "6-12 GiB": "Qwen3-8B Q4_K_M",
    "<6 GiB / unknown": "MiniCPM5-2B Q4_K_M (smallest safe default)",
}


PRESETS = {
    "solo": {
        "label": "Solo model worker",
        "seats": 1,
        "min_seats": 1,
        "models": 1,
        "topology": "One seat, one model. The seat is registered as "
                    "`worker`; decomposer and inspector are separate "
                    "passes by the same seat (fresh claim, evidence "
                    "re-read from disk) and the final gate is the human "
                    "person. Router omitted.",
        "seats_roles": [
            {"seat_id": "<you>", "role": "worker", "model_tier": "single",
             "notes": "Only seat. Wears decomposer/inspector passes in "
                      "separate claims; never records its own acceptance "
                      "gate."},
            {"seat_id": "(human person)", "role": "gatekeeper",
             "model_tier": "none",
             "notes": "Final gate is a person, not a seat — HUMAN, "
                      "word-for-word --verbatim."},
        ],
        "soul_blocks": ["worker", "decomposer", "inspector",
                        "gatekeeper (human only — paste into the human's "
                        "instructions, not the seat's)"],
        "gate_policy": [
            "Worker pass produces evidence only; it never records a gate.",
            "Inspector pass re-checks actual files/hashes from disk and "
            "records REVIEWER first — a different pass even on the same model; "
            "same-model self-checking is evidence, not a gate.",
            "Human final gate (HUMAN) is a person; no seat self-approves. "
            "LEAD method sign-off only before a v4 attempt.",
            "Stop at the named gate; one deliverable per ticket.",
        ],
        "hardware_model": {
            "guidance": "Start with `setup --plan` (detect hardware, "
                        "decide engine, touches nothing). Any single GPU "
                        "works, including <6 GiB / unknown VRAM.",
            "model": "One model only — the VRAM_TIERS default for the "
                     "probed GPU: " + "; ".join(
                         f"{k}: {v}" for k, v in _MODEL_TIERS.items()) + ".",
            "concurrency": "One model / one job at a time. If generation "
                           "runs, keep the single-runner VRAM hand-off "
                           "(unload before, free after) — never two "
                           "heavy jobs in one VRAM budget.",
        },
        "setup_steps": [
            "1. python kranial.py setup --plan (detect hardware/engine)",
            "2. python kranial.py setup",
            "3. python kranial.py agent add --seat-id <you> "
            "--display-name \"<You>\" --model <VRAM-tier default> "
            "--role worker",
            "4. Paste Soul blocks: roles show --role worker, then "
            "decomposer and inspector (worn as separate passes)",
            "5. python kranial.py roles topology --mode solo",
            "6. First ticket: ticket schema -> ticket lint until ok:true, "
            "then claim -> checkpoint --require-lease -> evidence add -> "
            "REVIEWER gate -> stop at the human final gate",
        ],
        "upgrade": {"to": "small", "how": "Keep the solo seat as `worker`; "
                    "`agent add` a decomposer (strongest model) and an "
                    "inspector (different/stronger model than the worker "
                    "if VRAM allows); `roles apply --confirm` only if the "
                    "solo seat's stored role needs changing. Paste the new "
                    "seats' Soul blocks. " + UPGRADE_NO_LOSS},
        "license": "Apache-2.0 (see LICENSE / NOTICE)",
    },
    "small": {
        "label": "Small orchestrated team",
        "seats": 3,
        "min_seats": 3,
        "models": "1-2 (sequential loading)",
        "topology": "Three seats plus the human: a decomposer lead, one "
                    "worker, one inspector. The router is optional — add "
                    "it only when a verbatim pass-through with no "
                    "judgement is genuinely needed.",
        "seats_roles": [
            {"seat_id": "<lead, e.g. lead>", "role": "decomposer",
             "model_tier": "strongest (12-20 GiB: Qwen3-14B; >=20 GiB: "
                           "Qwen3-32B)",
             "notes": "Decomposes intent into atomic tickets, signs off "
                      "method before v4. Executes no production work."},
            {"seat_id": "<worker>", "role": "worker",
             "model_tier": "mid (6-12 GiB: Qwen3-8B), or the lead's model "
                           "loaded sequentially",
             "notes": "Exactly one ticket at a time; evidence, not "
                      "approval."},
            {"seat_id": "<inspector, e.g. reviewer>", "role": "inspector",
             "model_tier": "different or stronger than the worker's "
                           "preferred; same model only with independent "
                           "evidence re-read",
             "notes": "Records REVIEWER first on every ticket; never fixes "
                      "inside an inspection."},
            {"seat_id": "(human person)", "role": "gatekeeper",
             "model_tier": "none",
             "notes": "Final gate is a person — HUMAN, word-for-word."},
        ],
        "soul_blocks": ["decomposer", "worker", "inspector",
                        "router (only if the router seat is added)",
                        "orchestrator (only if dispatch/return-check is "
                        "needed; optional, distinct from router)",
                        "gatekeeper (human only)"],
        "gate_policy": [
            "Gate separation by seat: the producing worker never records "
            "the gate that accepts its evidence.",
            "REVIEWER first — recorded by the inspector seat from actual "
            "files/hashes/diffs, not the worker's summary; REJECTED names "
            "the exact failed check (<=3 surgical retries).",
            "LEAD method sign-off before any v4 attempt; HUMAN final "
            "for canon, method, visual approval, batch, promotion, "
            "spending, merge. Human final gate is never self-recorded.",
            "Router, when present, records no gate — routing is not a "
            "gate; it delegates verbatim to exactly one named worker.",
        ],
        "hardware_model": {
            "guidance": "`setup --plan` first. 12 GiB+ VRAM preferred so "
                       "the decomposer/inspector tier fits alongside "
                       "sequential worker loading; <12 GiB still works "
                       "with one model loaded at a time.",
            "model": "Two tiers max: decomposer/inspector on the "
                     "12-20 GiB tier (Qwen3-14B Q4_K_M) or >=20 GiB "
                     "(Qwen3-32B Q4_K_M); worker on 6-12 GiB "
                     "(Qwen3-8B Q4_K_M) or the same model reloaded. "
                     "Unknown/<6 GiB: fall back to MiniCPM5-2B Q4_K_M "
                     "for the worker and keep decomposition human-led.",
            "concurrency": "Sequential model loading on one GPU; one "
                           "worker job at a time, with the single-runner "
                           "VRAM hand-off for generation.",
        },
        "setup_steps": [
            "1. python kranial.py setup --plan; then python kranial.py "
            "setup (if not already done)",
            "2. agent add the three seats above with their tier models "
            "and roles (decomposer, worker, inspector)",
            "3. Paste each seat's Soul block from `roles show --role "
            "<role>`; human gatekeeper block goes to the human, not a seat",
            "4. python kranial.py roles topology --mode small (re-read "
            "before the first ticket)",
            "5. First ticket: ticket schema -> ticket lint until "
            "ok:true; run claim -> checkpoint --require-lease -> "
            "evidence add -> REVIEWER (inspector) -> stop at HUMAN",
        ],
        "upgrade": {"to": "large", "how": "Keep all three seats and their "
                    "roles. Add a router seat (optional) and one "
                    "specialised `worker` seat per parallel lane (e.g. "
                    "art, sound, writing, design, QA) plus a second "
                    "inspector when lanes run concurrently; "
                    "`roles apply --confirm` for any role changes only. "
                    "Paste the new seats' Soul blocks. " + UPGRADE_NO_LOSS},
        "license": "Apache-2.0 (see LICENSE / NOTICE)",
    },
    "large": {
        "label": "Large parallel team",
        "seats": 6,
        "min_seats": 6,
        "models": "2-3 tiers",
        "topology": "A decomposer lead, an optional router, a pool of "
                    "specialised worker seats running in parallel on "
                    "distinct tickets, inspector(s) who never produced "
                    "the evidence they accept, and the human final "
                    "gatekeeper. Workers share the `worker` contract; "
                    "specialisation lives in the seat_id and its ticket "
                    "recipe, not in new roles.",
        "seats_roles": [
            {"seat_id": "<lead, e.g. lead>", "role": "decomposer",
             "model_tier": "strongest (>=20 GiB: Qwen3-32B Q4_K_M)",
             "notes": "Decomposition, method sign-off before v4, final "
                      "QA coordination. No bulk production work."},
            {"seat_id": "<router, optional>", "role": "router",
             "model_tier": "any (pass-through only)",
             "notes": "Delegates verbatim to exactly one named worker; "
                      "no judgement, no gate."},
            {"seat_id": "<worker-art / -sound / -writer / -designer / "
             "-qa ...>", "role": "worker",
             "model_tier": "mid (6-12 GiB: Qwen3-8B Q4_K_M) per lane, "
                           "scaled by VRAM_TIERS",
             "notes": "One lane, one ticket at a time; parallel lanes "
                      "only on distinct tickets, files, and VRAM "
                      "budgets."},
            {"seat_id": "<inspector, e.g. reviewer>", "role": "inspector",
             "model_tier": "different or stronger than each lane's worker",
             "notes": "Records REVIEWER first; never inspects its own lane's "
                      "output if it also works a lane."},
            {"seat_id": "<inspector-2, when lanes run concurrently>",
             "role": "inspector", "model_tier": "different or stronger "
             "than the lanes it checks",
             "notes": "Second inspector for parallel lanes; still never "
                      "the producer of the evidence it accepts."},
            {"seat_id": "(human person)", "role": "gatekeeper",
             "model_tier": "none",
             "notes": "Final gate is a person — HUMAN, word-for-word."},
        ],
        "soul_blocks": ["decomposer", "router (if the seat is added)",
                        "orchestrator-starter (recommended multi-seat "
                        "default; orchestrator is the ticket-control-only "
                        "advanced profile)",
                        "worker (paste into every worker lane seat)",
                        "inspector (paste into every inspector seat)",
                        "gatekeeper (human only)"],
        "gate_policy": [
            "Gate separation by seat and by evidence: the worker who "
            "produced evidence never records the gate that accepts it; "
            "an inspector never checks a lane it worked.",
            "REVIEWER first on every ticket, from actual files/hashes/diffs; "
            "checker bots on the same model as the lane worker are "
            "evidence, not gates.",
            "LEAD method sign-off before any v4 attempt; HUMAN final "
            "for canon, method, visual approval, batch, promotion, "
            "spending, merge — human final gate, never self-recorded.",
            "Parallelism is ticket-scoped: distinct tickets, distinct "
            "job folders/files, one claim per ticket; generation stays "
            "behind a single runner with VRAM hand-off (serialise "
            "heavy models even across lanes).",
        ],
        "hardware_model": {
            "guidance": "`setup --plan` first; size the pool to probed "
                       "VRAM/GPUs. 20 GiB+ or multi-GPU/multi-host "
                       "recommended; below that, run lanes sequentially "
                       "and treat the setup as `small` until hardware "
                       "allows true parallelism.",
            "model": "2-3 tiers: decomposer >=20 GiB (Qwen3-32B "
                     "Q4_K_M); inspectors 12-20 GiB (Qwen3-14B "
                     "Q4_K_M), different model from the lanes they "
                     "check; worker lanes 6-12 GiB (Qwen3-8B Q4_K_M) "
                     "per lane, MiniCPM5-2B Q4_K_M for lightweight "
                     "lanes. Unknown/<6 GiB: do not scale past solo.",
            "concurrency": "Parallel only where VRAM budgets are "
                           "disjoint; heavy generation serialised through "
                           "one runner with unload/free hand-off. "
                           "Heartbeat leases at least every TTL/2 during "
                           "long parallel runs.",
        },
        "setup_steps": [
            "1. python kranial.py setup --plan; confirm hardware fits "
            "the lanes (see hardware_model) or stay on `small`",
            "2. agent add decomposer, inspectors, and one worker seat "
            "per lane (all role=worker), router only if needed",
            "3. Paste Soul blocks per seat from `roles show --role "
            "<role>` (worker block into every lane; gatekeeper to the "
            "human only)",
            "4. python kranial.py roles topology --mode large",
            "5. First tickets: one per lane, ticket lint until "
            "ok:true; claim -> checkpoint --require-lease -> evidence "
            "add -> REVIEWER (non-producer inspector) -> stop at HUMAN",
        ],
        "upgrade": {"to": "custom", "how": "Freeze the large topology "
                    "and remap freely: `roles topology --mode custom` "
                    "detects the current seats, then `roles apply` "
                    "(dry-run first, --confirm to write). To shrink "
                    "instead: map lanes back to `worker`/`inspector` "
                    "and leave extra seats registered but unclaimed. "
                    + UPGRADE_NO_LOSS},
        "license": "Apache-2.0 (see LICENSE / NOTICE)",
    },
    "custom": {
        "label": "Custom / veteran mapping",
        "seats": "existing (detected, never invented)",
        "min_seats": 1,
        "models": "kept per seat",
        "topology": "The veteran path: detect existing agent_profile "
                    "seats, propose a role per seat by heuristic, report "
                    "uncovered non-optional roles as gaps, and apply "
                    "only a confirmed mapping. Multi-seat and router use "
                    "are opt-in; a seat is never created for a role.",
        "seats_roles": [
            {"seat_id": "<each detected seat>", "role": "(proposed by "
             "heuristic, then confirmed)",
             "model_tier": "unchanged — only the role column is proposed",
             "notes": "A stored role already naming a contract stands; "
                      "orchestrat* -> orchestrator, decomp* -> decomposer, inspect*/qa -> "
                      "inspector, gate*/human -> gatekeeper, rout* -> "
                      "router, otherwise worker."},
            {"seat_id": "(human person)", "role": "gatekeeper",
             "model_tier": "none",
             "notes": "Final gate is a person, even when a seat is "
                      "mapped gatekeeper for method sign-off passes."},
        ],
        "soul_blocks": ["decomposer", "worker", "inspector",
                        "gatekeeper (human only)", "router (only if "
                        "mapped)"],
        "gate_policy": [
            "Same structural gates as every preset: producer never "
            "records the accepting gate; REVIEWER first; LEAD before v4; "
            "human HUMAN final, word-for-word.",
            "Apply is gated: default / --dry-run prints the diff only; "
            "--confirm writes; --dry-run with --confirm is an error. "
            "The diff you confirm is the diff that is written, and the "
            "human who confirms it owns the override.",
        ],
        "hardware_model": {
            "guidance": "No hardware change: models stay as registered "
                       "per seat. Re-run `setup --plan` only when "
                       "hardware or engine changes.",
            "model": "Kept per seat; check each seat against VRAM_TIERS "
                     "(>=20 GiB Qwen3-32B, 12-20 GiB Qwen3-14B, "
                     "6-12 GiB Qwen3-8B, <6 GiB/unknown MiniCPM5-2B, "
                     "all Q4_K_M) when assigning a new lane.",
            "concurrency": "As the mapped seats allow; serialise heavy "
                           "generation through one runner with VRAM "
                           "hand-off regardless of seat count.",
        },
        "setup_steps": [
            "1. python kranial.py roles topology --mode custom "
            "(read-only detection + proposal + gaps)",
            "2. Edit the mapping ({\"Seat\": \"role\"} or a list of "
            "{seat_id, role}) — gaps stay gaps until a seat exists",
            "3. python kranial.py roles apply --mapping-json "
            "mapping.json (diff only), then --confirm",
            "4. Paste each changed seat's Soul block from `roles show "
            "--role <role>`",
        ],
        "upgrade": {"to": "custom", "how": "Custom is the top of the "
                    "ladder: solo -> small -> large -> custom, or jump "
                    "straight here from any preset by mapping the "
                    "existing seats. " + UPGRADE_NO_LOSS},
        "license": "Apache-2.0 (see LICENSE / NOTICE)",
    },
}


PRESET_ORDER = ["solo", "small", "large", "custom"]



def preset_topology(name):
    """Guided setup preset: seats/roles, Soul blocks, gate policy,
    hardware/model guidance, and the no-data-loss upgrade path.

    Pure guidance — writes nothing. `novice` remains the first-run
    single-model default and `veteran` the detection mode; presets are
    the named steps between them, `custom` being the veteran mapping
    with its ladder position made explicit."""
    if name not in PRESETS:
        raise ValueError(f"unknown preset {name!r} "
                         f"(choices: {', '.join(PRESET_ORDER)})")
    data = json.loads(json.dumps(PRESETS[name]))  # copy, not the source
    data["mode"] = name
    data["human_final_gate"] = True
    return data



def _propose_role(row):
    """Heuristic seat -> role proposal from an existing agent_profile row.
    A role already naming a contract stands; otherwise keywords in the
    stored role/display_name suggest one. Unknown seats propose 'worker':
    a seat is never invented for a role, and a missing role is reported
    as a gap, not filled with a phantom seat."""
    current = (row.get("role") or "").strip()
    if current.lower() in ROLE_CONTRACTS:
        return current.lower()
    hay = f"{current} {row.get('display_name') or ''}".lower()
    if "starter" in hay:
        return "orchestrator-starter"
    if "orchestrat" in hay:
        return "orchestrator"
    if any(k in hay for k in ("decomp", "lead")):
        return "decomposer"
    if any(k in hay for k in ("inspect", "qa", "check")):
        return "inspector"
    if any(k in hay for k in ("gate", "human", "human")):
        return "gatekeeper"
    if "rout" in hay:
        return "router"
    return "worker"



def veteran_proposal(rows):
    """Detect an existing topology from agent_profile rows and propose a
    role mapping. Pure: reads only; applying is a separate, gated step
    (`roles apply`)."""
    proposal, diff = [], []
    for row in sorted(rows, key=lambda r: r.get("seat_id") or ""):
        current = (row.get("role") or "").strip()
        proposed = _propose_role(row)
        proposal.append({"seat_id": row.get("seat_id"), "current_role": current,
                         "proposed_role": proposed,
                         "model": row.get("model") or ""})
        if proposed != current:
            diff.append({"seat_id": row.get("seat_id"), "from": current,
                         "to": proposed})
    covered = {p["proposed_role"] for p in proposal}
    gaps = [r for r in ROLE_CONTRACTS if r not in covered
            and r not in ("router", "orchestrator",
                          "orchestrator-starter")]
    return {"mode": "veteran",
            "detected_seats": len(rows),
            "multi_seat": len(rows) > 1,
            "router_optional": True,
            "proposal": proposal,
            "diff": diff,
            "gaps": gaps,
            "note": "Proposal only — nothing is written until "
                    "`roles apply --confirm`. Override any mapping and "
                    "acknowledge it explicitly (see ROLES.md)."}



def cmd_roles_list(args):
    data = [{"role": name, "optional": c["optional"], "summary": c["summary"]}
            for name, c in ROLE_CONTRACTS.items()]
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        for d in data:
            print(f"{d['role']}{' (optional)' if d['optional'] else ''}\t{d['summary']}")



def cmd_roles_show(args):
    contract = ROLE_CONTRACTS.get(args.role)
    if not contract:
        raise SystemExit(f"error: unknown role {args.role!r} "
                         f"(choices: {', '.join(ROLE_CONTRACTS)})")
    data = {"role": args.role, **contract}
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(f"# {args.role}" + (" (optional)" if contract["optional"] else ""))
        print(contract["summary"])
        for section in ("does", "does_not", "inputs", "outputs", "gates",
                        "lifecycle"):
            print(f"\n{section}:")
            for item in contract[section]:
                print(f"  - {item}")
        print(f"\nSoul block (paste-ready):\n{contract['soul_block']}")



def cmd_roles_topology(args):
    if args.mode == "novice":
        data = novice_topology()
        if args.json:
            print(json.dumps(data, indent=2, ensure_ascii=False))
        else:
            print(data["topology"])
            print("\nGate separation:")
            for rule in data["gate_separation"]:
                print(f"  - {rule}")
            print("\nSetup, step by step:")
            for step in data["setup_steps"]:
                print(f"  {step}")
            print(f"\nHuman final gate: {data['human_final_gate']} "
                  f"| License: {data['license']}")
        return
    if args.mode in ("solo", "small", "large"):
        data = preset_topology(args.mode)
        if args.json:
            print(json.dumps(data, indent=2, ensure_ascii=False))
        else:
            print(f"{data['label']}: {data['topology']}")
            print("\nSeats / roles:")
            for s in data["seats_roles"]:
                print(f"  {s['seat_id']}: {s['role']} "
                      f"(model tier: {s['model_tier']}) — {s['notes']}")
            print("\nSoul blocks (paste from `roles show --role <role>`):")
            for b in data["soul_blocks"]:
                print(f"  - {b}")
            print("\nGate policy:")
            for rule in data["gate_policy"]:
                print(f"  - {rule}")
            print("\nHardware / model guidance:")
            for key in ("guidance", "model", "concurrency"):
                print(f"  {key}: {data['hardware_model'][key]}")
            print(f"\nUpgrade -> {data['upgrade']['to']}: "
                  f"{data['upgrade']['how']}")
            print("\nSetup, step by step:")
            for step in data["setup_steps"]:
                print(f"  {step}")
            print(f"\nHuman final gate: {data['human_final_gate']} "
                  f"| License: {data['license']}")
        return
    with db_conn(_resolve_db(args)) as conn:
        _require_table(conn, "agent_profile")
        rows = [dict(r) for r in conn.execute(
            "SELECT seat_id, display_name, role, model FROM agent_profile")]
    data = veteran_proposal(rows)
    if args.mode == "custom":
        data["mode"] = "custom"
        data["preset"] = preset_topology("custom")
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(f"{args.mode}: {data['detected_seats']} seat(s) detected, "
              f"multi-seat={data['multi_seat']}, router optional")
        for p in data["proposal"]:
            print(f"  {p['seat_id']}: {p['current_role'] or '(none)'} "
                  f"-> {p['proposed_role']} (model: {p['model'] or 'unknown'})")
        print(f"diff: {len(data['diff'])} change(s); gaps: "
              f"{', '.join(data['gaps']) or 'none'}")
        print(data["note"])



def _load_mapping(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"error: cannot read mapping {path}: {exc}")
    if isinstance(data, dict):
        items = [{"seat_id": k, "role": v} for k, v in data.items()]
    elif isinstance(data, list):
        items = data
    else:
        raise SystemExit("error: mapping must be a JSON object "
                         "{seat_id: role} or a list of {seat_id, role}")
    for item in items:
        if not isinstance(item, dict) or not item.get("seat_id") \
                or item.get("role") not in ROLE_CONTRACTS:
            raise SystemExit(f"error: bad mapping entry {item!r} "
                             f"(role choices: {', '.join(ROLE_CONTRACTS)})")
    return items



def cmd_roles_apply(args):
    if args.dry_run and args.confirm:
        raise SystemExit("error: pass exactly one of --dry-run or --confirm")
    items = _load_mapping(args.mapping_json)
    with db_conn(_resolve_db(args)) as conn:
        _require_table(conn, "agent_profile")
        diff = []
        for item in items:
            row = conn.execute(
                "SELECT role FROM agent_profile WHERE seat_id = ?",
                (item["seat_id"],)).fetchone()
            if not row:
                raise SystemExit(f"error: unknown seat {item['seat_id']!r} "
                                 "(register with `agent add` first)")
            if row["role"] != item["role"]:
                diff.append({"seat_id": item["seat_id"], "from": row["role"],
                             "to": item["role"]})
        if not args.confirm:
            print("dry-run (default): no changes written")
            for d in diff:
                print(f"  {d['seat_id']}: {d['from'] or '(none)'} -> {d['to']}")
            print(f"{len(diff)} change(s) proposed")
            return
        for d in diff:
            conn.execute("UPDATE agent_profile SET role = ?, updated_at = ? "
                         "WHERE seat_id = ?", (d["to"], now_sgt(), d["seat_id"]))
        conn.commit()
    print(f"applied {len(diff)} role change(s)")
    for d in diff:
        print(f"  {d['seat_id']}: {d['from'] or '(none)'} -> {d['to']}")



def cmd_ticket_schema(args):
    template = ["[T-XXX] [Assignee: <seat>]",
                "- Attempt: <v1 initial | v2/v3 reviewer correction retry | "
                "v4 after lead method sign-off>",
                "- Working folder: <shared/jobs/YYYY-MM-DD/<ticket-id>/>",
                "- Inputs: <exact paths>",
                "- Deliverable: <exact file path(s)>",
                "- Constraints: <schema, method, scope rules>",
                "- Prior failures: <none, or exact failure modes + evidence paths>",
                "- Must remain unchanged: <approved parts, or none>",
                "- Acceptance Check: <exact CLI command or evidence>",
                "- Gate: <return to reviewer inspection | human gate | "
                "lead method sign-off | stop>"]
    data = {"fields": [label for label, _ in TICKET_FIELDS],
            "template": "\n".join(template)}
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(data["template"])



def cmd_ticket_lint(args):
    try:
        text = Path(args.file).read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit(f"error: cannot read ticket file: {exc}")
    known = None
    known_ticket_ids = None
    explicit = getattr(args, "known_assignees", None)
    if explicit:
        known = [s.strip() for s in explicit.split(",") if s.strip()] or None
    elif Path(_resolve_db(args)).exists():
        try:
            with db_conn(_resolve_db(args)) as conn:
                known = _registered_seat_ids(conn)
                if conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='ticket'").fetchone():
                    known_ticket_ids = {r[0] for r in conn.execute(
                        "SELECT id FROM ticket")}
        except SystemExit:
            raise
        except Exception:
            known = None  # registry unreadable -> skip, never guess
    result = lint_ticket_text(text, known_assignees=known,
                              known_ticket_ids=known_ticket_ids)
    result["file"] = args.file
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(f"ticket lint: {'OK' if result['ok'] else 'FAIL'} "
              f"({args.file})")
        for err in result["errors"]:
            print(f"  ERROR: {err}")
        for warn in result["warnings"]:
            print(f"  WARNING: {warn}")
        print(f"  fields found: {', '.join(result['fields_found'])}")
    if not result["ok"]:
        raise SystemExit(1)

