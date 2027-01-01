#!/usr/bin/env python3
"""Marker patcher tests (T-KRANIAL-MARKER-PATCHER): deterministic
#kranial managed block, registry v9, registered-only updates,
dry-run/backup, refusal cases, byte preservation, uninstall.

Run: python -m unittest discover -s tests (from repo root)
"""
import pathlib
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import kranial as k  # noqa: E402
from kranial import marker as m  # noqa: E402
from kranial.guided_setup import SOUL_BLOCK  # noqa: E402


_ROLE_FILE_NAMES = {"orchestrator-starter": "orchestrator", "orchestrator": "orchestrator",
                    "worker": "builder", "inspector": "qa", "gatekeeper": "gatekeeper"}


def _role_text(name):
    return (pathlib.Path(__file__).resolve().parents[1] / "kranial" / "roles"
            / f"{_ROLE_FILE_NAMES.get(name, name)}.md").read_text(encoding="utf-8")


def run_cli(*argv, db):
    return subprocess.run([sys.executable, "-m", "kranial", "--db", str(db), *argv],
                          capture_output=True, text=True, cwd=str(ROOT))


class MarkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "scratch.sqlite"
        k.migrate(self.db)
        self.target = self.dir / "Souls.md"
        self.target.write_text("# Seat\n\nUser content stays.\n", encoding="utf-8")
        self.vars = {"db_path": str(self.db),
                     "cli_invocation": f"kranial --db {self.db}",
                     "holder": "alice", "seat_id": "alice",
                     "target_path": str(self.target)}

    def tearDown(self):
        self.tmp.cleanup()

    def _backups(self, name=None):
        return [p for p in self.dir.glob(f"{name or self.target.name}.kranial-backup.*")]

    def test_hash_covers_body_and_local_variables_deterministically(self):
        body = m.canonical_body(self.vars)
        self.assertEqual(m.body_hash(body),
                         hashlib.sha256(body.encode()).hexdigest())
        # Variable order in the input dict does not change the hash.
        reordered = dict(reversed(list(self.vars.items())))
        self.assertEqual(m.canonical_body(reordered), body)
        # Any pinned value changes the hash.
        changed = dict(self.vars, holder="bob")
        self.assertNotEqual(m.body_hash(m.canonical_body(changed)), m.body_hash(body))
        # Retargeted: body is the role file + pinned variables (no injection constants).
        self.assertIn("Kranial local variables (pinned, version=1):", body)
        block = m.render_block(self.vars).decode()
        self.assertTrue(block.startswith(
            f"<!-- #kranial:start version=1 hash={m.body_hash(body)} -->"))
        self.assertTrue(block.endswith(m.END_MARKER))

    def test_inject_souls_and_agents_noop_and_outside_preserved(self):
        before = self.target.read_bytes()
        result = m.patch_file(self.target, self.vars)
        self.assertEqual(result["status"], "injected")
        self.assertTrue(self._backups())
        after = self.target.read_bytes()
        self.assertTrue(after.startswith(before))
        self.assertIn(b"#kranial:start version=1 hash=", after)
        # Second patch with same variables: no-op, no new backup, same bytes.
        backups = self._backups()
        again = m.patch_file(self.target, self.vars)
        self.assertEqual(again["status"], "no-op")
        self.assertEqual(self.target.read_bytes(), after)
        self.assertEqual(self._backups(), backups)
        # AGENTS.md target works the same way.
        agents = self.dir / "AGENTS.md"
        agents.write_text("# Agents\nRules.\n", encoding="utf-8")
        res = m.patch_file(agents, dict(self.vars, target_path=str(agents)))
        self.assertEqual(res["status"], "injected")
        self.assertIn("Rules.", agents.read_text(encoding="utf-8"))

    def test_old_block_replaced_only_inside_markers(self):
        old_vars = dict(self.vars, holder="old-holder")
        m.patch_file(self.target, old_vars)
        text = self.target.read_text(encoding="utf-8")
        text = text.replace("User content stays.", "User content stays. EDITED.")
        self.target.write_text(text, encoding="utf-8")
        result = m.patch_file(self.target, self.vars)
        self.assertEqual(result["status"], "patched")
        out = self.target.read_text(encoding="utf-8")
        self.assertIn("User content stays. EDITED.", out)  # outside kept
        self.assertIn("- holder: alice", out)
        self.assertNotIn("- holder: old-holder", out)
        self.assertEqual(out.count("#kranial:start"), 1)

    def test_duplicate_missing_end_and_malformed_refuse_no_write(self):
        block = m.render_block(self.vars).decode()
        cases = {
            "duplicate": f"# Seat\n{block}\n{block}\n",
            "missing-end": "# Seat\n" + block.replace(m.END_MARKER, "unterminated"),
            "malformed-hash": "# Seat\n" + block.replace(
                f"hash={m.body_hash(m.canonical_body(self.vars))}", "hash=" + "0" * 64)
                + f"\n{m.END_MARKER}\n",
        }
        for name, content in cases.items():
            self.target.write_text(content, encoding="utf-8")
            before = self.target.read_bytes()
            with self.assertRaises(m.MarkerError, msg=name):
                m.patch_file(self.target, self.vars)
            self.assertEqual(self.target.read_bytes(), before, name)
            self.assertEqual(self._backups(), [], name)

    def test_missing_variables_refuse_and_uninstall_clean(self):
        for missing in ({"db_path": ""}, {"cli_invocation": "  "}, {"target_path": ""}):
            bad = dict(self.vars); bad.update(missing)
            with self.assertRaises(m.MarkerVariablesMissing):
                m.patch_file(self.target, bad)
        self.assertEqual(self.target.read_text(encoding="utf-8"),
                         "# Seat\n\nUser content stays.\n")
        # Inject then uninstall: restores original bytes exactly, writes
        # backup + manifest, leaves user content.
        m.patch_file(self.target, self.vars)
        original = "# Seat\n\nUser content stays.\n"
        result = m.remove_file(self.target)
        self.assertEqual(result["status"], "removed")
        self.assertEqual(self.target.read_text(encoding="utf-8"), original)
        self.assertTrue(Path(result["backup"]).is_file())
        self.assertTrue(Path(result["manifest_path"]).is_file())
        manifest = json.loads(Path(result["manifest_path"]).read_text(encoding="utf-8"))
        self.assertEqual(manifest["hash"], result["hash"])
        # Idempotent removal: no marker -> not-injected, no write.
        again = m.remove_file(self.target)
        self.assertEqual(again["status"], "not-injected")
        self.assertEqual(self.target.read_text(encoding="utf-8"), original)

    def test_dry_run_no_write_no_backup(self):
        before = self.target.read_bytes()
        result = m.patch_file(self.target, self.vars, dry_run=True)
        self.assertEqual(result["status"], "dry-run")
        self.assertIn("#kranial:start", result["diff"])
        self.assertEqual(self.target.read_bytes(), before)
        self.assertEqual(self._backups(), [])
        m.patch_file(self.target, self.vars)
        before = self.target.read_bytes()
        preview = m.remove_file(self.target, dry_run=True)
        self.assertEqual(preview["status"], "dry-run")
        self.assertEqual(self.target.read_bytes(), before)
        self.assertIn("#kranial:start", preview["diff"])

    def test_migrate_v9_registry_fields_backward_compatible(self):
        with k.db_conn(self.db) as conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(agent_profile)")}
            self.assertTrue({"db_path", "cli_invocation", "holder",
                             "marker_target_path", "marker_version",
                             "marker_hash", "marker_updated_at"} <= cols)
            self.assertEqual(k.user_version(conn), 13)
        # Pre-v9 row shape: insert without the new columns, defaults apply.
        with k.db_conn(self.db) as conn:
            conn.execute("INSERT INTO agent_profile (seat_id, updated_at) VALUES ('legacy', '2026-01-01T00:00:00+08:00')")
            conn.commit()
        row = k._marker_row(self.db, "legacy")
        self.assertEqual(row["db_path"], "")
        self.assertEqual(row["marker_version"], 0)

    def test_cli_setup_registered_only_patch_and_uninstall(self):
        # Missing variables: setup refuses, names the gap, writes no file.
        res = run_cli("marker", "setup", "--seat-id", "alice", "--path", str(self.target),
                      "--kranial-db", str(self.db), "--confirm", db=self.db)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("cli_invocation", res.stdout + res.stderr)
        self.assertNotIn("#kranial:start", self.target.read_text(encoding="utf-8"))
        # Full setup with a standard role auto-injects and registers.
        res = run_cli("marker", "setup", "--seat-id", "alice", "--path", str(self.target),
                      "--kranial-db", str(self.db), "--role", "worker",
                      "--cli-invocation", f"kranial --db {self.db}", "--confirm", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn(f"#kranial:start version=1 role=worker template={m.TEMPLATE_VERSION} template_hash=",
                      self.target.read_text(encoding="utf-8"))
        row = k._marker_row(self.db, "alice")
        self.assertEqual(row["marker_version"], 1)
        self.assertEqual(row["holder"], "alice")
        # Registered patch is a no-op; unregistered seat patches nothing.
        res = run_cli("marker", "patch", "--seat-id", "alice", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("no-op", res.stdout)
        res = run_cli("marker", "patch", "--seat-id", "ghost", db=self.db)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("unregistered", res.stdout + res.stderr)
        # Explicit unregistered path needs consent or dry-run.
        other = self.dir / "OTHER.md"
        other.write_text("# Other\n", encoding="utf-8")
        res = run_cli("marker", "patch", "--seat-id", "alice", "--path", str(other),
                      "--kranial-db", str(self.db),
                      "--cli-invocation", f"kranial --db {self.db}", db=self.db)
        self.assertEqual(res.returncode, 2)
        self.assertNotIn("#kranial:start", other.read_text(encoding="utf-8"))
        res = run_cli("marker", "patch", "--seat-id", "alice", "--path", str(other),
                      "--kranial-db", str(self.db),
                      "--cli-invocation", f"kranial --db {self.db}", "--dry-run", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn("#kranial:start", other.read_text(encoding="utf-8"))
        # Uninstall via seat clears only the block; DB row kept, version cleared.
        res = run_cli("marker", "uninstall", "--seat-id", "alice", "--confirm", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.target.read_text(encoding="utf-8"),
                         "# Seat\n\nUser content stays.\n")
        row = k._marker_row(self.db, "alice")
        self.assertIsNotNone(row)
        self.assertEqual(row["marker_version"], 0)

    def test_agent_add_preserves_marker_fields_on_partial_readd(self):
        res = run_cli("agent", "add", "--seat-id", "alice", "--kranial-db", str(self.db),
                      "--cli-invocation", "kranial --db x",
                      "--marker-target-path", str(self.target), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        res = run_cli("agent", "add", "--seat-id", "alice", "--role", "worker", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        row = k._marker_row(self.db, "alice")
        self.assertEqual(row["marker_target_path"], str(self.target))
        self.assertEqual(row["cli_invocation"], "kranial --db x")


    def _custom_block_file(self, name="Custom.md"):
        """A file with user content around a hand-written custom block."""
        path = self.dir / name
        custom_hash = hashlib.sha256(b"custom template body").hexdigest()
        content = (
            "# Custom seat\n\nMy custom injection, hand-written.\n\n"
            f"<!-- #kranial:start version=1 role=art-lead template=1 template_hash={custom_hash} hash={custom_hash} -->\n"
            "Custom role template text, do not touch.\n"
            "<!-- #kranial:end -->\n\nTrailing user notes.\n")
        path.write_bytes(content.encode("utf-8"))
        return path, content

    def test_standard_role_templates_match_role_contracts(self):
        # Retargeted: role files are the authority; hash is file content hash.
        for role in ("worker", "inspector", "gatekeeper", "orchestrator",
                     "orchestrator-starter", "decomposer", "router"):
            self.assertEqual(m.role_template_hash(role),
                             hashlib.sha256(_role_text(role).encode("utf-8")).hexdigest(), role)

    def test_template1_block_accepted_and_migrated_in_place(self):
        # Retargeted: template field is legacy (always 1); hash is role-file sha256.
        vars_worker = dict(self.vars, role="worker")
        body = m.canonical_body(vars_worker)
        v1_thash = m.role_template_hash("worker")
        self.assertEqual(v1_thash, hashlib.sha256(
            _role_text("worker").encode("utf-8")).hexdigest())
        block = (f"<!-- #kranial:start version=1 role=worker template=1 "
                 f"template_hash={v1_thash} hash={m.body_hash(body)} -->\n"
                 f"{body}\n{m.END_MARKER}\n")
        prefix, suffix = "# Seat\n\nBefore the block.\n\n", "\nAfter the block.\n"
        self.target.write_text(prefix + block + suffix, encoding="utf-8")
        parsed = m.parse_block(self.target.read_bytes())
        self.assertEqual(parsed["template_version"], 1)
        result = m.patch_file(self.target, vars_worker)
        self.assertIn(result["status"], ("patched", "no-op"))
        after = self.target.read_text(encoding="utf-8")
        self.assertTrue(after.startswith(prefix))
        self.assertTrue(after.endswith(suffix))
        self.assertIn(f"role=worker template={m.TEMPLATE_VERSION}", after)
        self.assertEqual(m.parse_block(self.target.read_bytes())["template_version"],
                         m.TEMPLATE_VERSION)
        self.assertEqual(m.patch_file(self.target, vars_worker)["status"], "no-op")

    def test_standard_role_update_and_noop(self):
        result = m.patch_file(self.target, dict(self.vars, role="worker"))
        self.assertEqual(result["status"], "injected")
        self.assertEqual(result["role"], "worker")
        self.assertEqual(result["template_version"], m.TEMPLATE_VERSION)
        text = self.target.read_text(encoding="utf-8")
        self.assertIn(f"role=worker template={m.TEMPLATE_VERSION} template_hash={m.role_template_hash('worker')} hash=", text)
        self.assertIn(_role_text("worker"), text)
        parsed = m.parse_block(self.target.read_bytes())
        self.assertEqual((parsed["role"], parsed["template_version"]),
                         ("worker", m.TEMPLATE_VERSION))
        # Same standard role: no-op, no write. Different standard role:
        # only the managed block changes, outside bytes preserved.
        before = self.target.read_bytes()
        self.assertEqual(m.patch_file(self.target, dict(self.vars, role="worker"))["status"], "no-op")
        self.assertEqual(self.target.read_bytes(), before)
        patched = m.patch_file(self.target, dict(self.vars, role="inspector"))
        self.assertEqual(patched["status"], "patched")
        out = self.target.read_bytes()
        self.assertTrue(out.startswith(before.split(b"<!-- #kranial:start")[0]))
        self.assertIn("# Seat", out.decode())
        self.assertIn("User content stays.", out.decode())
        self.assertIn(_role_text("inspector"), out.decode())
        self.assertNotIn(_role_text("worker"), out.decode())

    def test_custom_role_skip_preserves_file_byte_for_byte(self):
        path, content = self._custom_block_file()
        result = m.patch_file(path, dict(self.vars, role="art-lead",
                                         target_path=str(path)))
        self.assertEqual(result["status"], "skipped-custom")
        self.assertIn("custom", result["reason"])
        self.assertIn("preserved", result["reason"])
        self.assertIn("no write", result["reason"])
        self.assertEqual(path.read_bytes(), content.encode("utf-8"))
        # Inside the custom block and outside it: both untouched.
        self.assertIn("Custom role template text, do not touch.",
                      path.read_text(encoding="utf-8"))
        self.assertIn("Trailing user notes.", path.read_text(encoding="utf-8"))

    def test_legacy_block_still_parses_without_role(self):
        m.patch_file(self.target, self.vars)  # no role: legacy 5-token marker
        parsed = m.parse_block(self.target.read_bytes())
        self.assertIsNone(parsed["role"])
        self.assertIsNone(parsed["template_version"])
        self.assertIsNone(parsed["template_hash"])

    def test_cli_standard_custom_and_undefined_roles(self):
        custom_path, custom_content = self._custom_block_file()
        # Standard: setup injects the extended marker.
        res = run_cli("marker", "setup", "--seat-id", "std", "--path", str(self.target),
                      "--kranial-db", str(self.db), "--role", "worker",
                      "--cli-invocation", f"kranial --db {self.db}", "--confirm", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("role=worker", self.target.read_text(encoding="utf-8"))
        # Custom: setup registers, reports skipped-custom, injects nothing.
        res = run_cli("marker", "setup", "--seat-id", "custom", "--path", str(custom_path),
                      "--kranial-db", str(self.db), "--role", "art-lead",
                      "--cli-invocation", f"kranial --db {self.db}", "--confirm", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("skipped-custom", res.stdout)
        self.assertIn("preserved", res.stdout)
        self.assertEqual(custom_path.read_bytes(), custom_content.encode("utf-8"))
        # Patch of the custom seat: skipped, byte-for-byte, rc 0.
        res = run_cli("marker", "patch", "--seat-id", "custom", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("skipped-custom", res.stdout)
        self.assertIn("role 'art-lead' is custom", res.stdout)
        self.assertIn("no write", res.stdout)
        self.assertEqual(custom_path.read_bytes(), custom_content.encode("utf-8"))
        # Undefined: registered seat with no role and no block -> skipped-undefined.
        norole_target = self.dir / "NoRole.md"
        norole_target.write_bytes(b"# No role\n\nCustom injection here.\n")
        run_cli("agent", "add", "--seat-id", "norole",
                "--kranial-db", str(self.db), "--cli-invocation", "kranial --db x",
                "--marker-target-path", str(norole_target), db=self.db)
        before = norole_target.read_bytes()
        res = run_cli("marker", "patch", "--seat-id", "norole", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("skipped-undefined", res.stdout)
        self.assertIn("role undefined", res.stdout)
        self.assertIn("preserved", res.stdout)
        self.assertEqual(norole_target.read_bytes(), before)
        # marker show reports role kind + template hash for the standard seat.
        show = json.loads(run_cli("marker", "show", "--seat-id", "std",
                                  "--json", db=self.db).stdout)
        self.assertEqual(show["role_kind"], "standard")
        self.assertEqual(show["template_hash"], m.role_template_hash("worker"))
        show_custom = json.loads(run_cli("marker", "show", "--seat-id", "custom",
                                         "--json", db=self.db).stdout)
        self.assertEqual(show_custom["role_kind"], "custom")
        self.assertIsNone(show_custom["template_hash"])


    def test_marker_show_template_status_current_stale_unknown(self):
        res = run_cli("marker", "setup", "--seat-id", "std", "--path", str(self.target),
                      "--kranial-db", str(self.db), "--role", "worker",
                      "--cli-invocation", f"kranial --db {self.db}", "--confirm", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        show = json.loads(run_cli("marker", "show", "--seat-id", "std",
                                  "--json", db=self.db).stdout)
        self.assertEqual((show["template_version"], show["template_current"],
                          show["upgrade"]), (m.TEMPLATE_VERSION, m.TEMPLATE_VERSION, "current"))
        self.assertEqual(show["registered"]["marker_version"], 1)  # format, not template
        text = run_cli("marker", "show", "--seat-id", "std", db=self.db).stdout
        self.assertIn(f"template: {m.TEMPLATE_VERSION}/{m.TEMPLATE_VERSION} current", text)
        self.assertIn("marker_version=1 (format)", text)
        # Corrupt template_hash: show reports unknown (parse fails), patch restores.
        vars_worker = dict(self.vars, role="worker")
        body = m.canonical_body(vars_worker)
        self.target.write_text(
            f"<!-- #kranial:start version=1 role=worker template=1 "
            f"template_hash={'0' * 64} hash={m.body_hash(body)} -->\n"
            f"{body}\n{m.END_MARKER}\n", encoding="utf-8")
        show = json.loads(run_cli("marker", "show", "--seat-id", "std",
                                  "--json", db=self.db).stdout)
        self.assertEqual(show["upgrade"], "unknown")
        res = run_cli("marker", "patch", "--seat-id", "std", db=self.db)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("template_hash mismatch", res.stderr)
        # Reset target, then setup restores a current block.
        self.target.write_text("# Seat\n", encoding="utf-8")
        res = run_cli("marker", "setup", "--seat-id", "std", "--path", str(self.target),
                      "--kranial-db", str(self.db), "--role", "worker",
                      "--cli-invocation", f"kranial --db {self.db}", "--confirm", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        show = json.loads(run_cli("marker", "show", "--seat-id", "std",
                                  "--json", db=self.db).stdout)
        self.assertEqual(show["upgrade"], "current")
        self.assertEqual(show["registered"]["marker_version"], 1)


class RoleAwareInjectionTests(unittest.TestCase):
    """Common block is role-aware: claim-first only for claim roles."""

    _BASE = {"db_path": "data/kranial.sqlite",
             "cli_invocation": "kranial --db data/kranial.sqlite",
             "holder": "seat", "seat_id": "seat-1",
             "target_path": "AGENTS.md"}

    def _body(self, role=None):
        variables = dict(self._BASE)
        if role:
            variables["role"] = role
        return m.canonical_body(variables)

    def test_claim_first_only_for_claim_roles(self):
        for role, phrase in (("worker", "Claim the lease before work"),
                             ("inspector", "Claim the inspection lease"),
                             ("decomposer", "ticket lint")):
            body = self._body(role)
            self.assertIn(phrase, body, role)
            self.assertNotIn("check the ticket packet and original "
                             "instructions first", body, role)
        for role in ("orchestrator", "router", "gatekeeper"):
            body = self._body(role)
            self.assertNotIn("claim your lease first", body, role)
        # No-role / legacy blocks carry no role text (variables only).
        self.assertNotIn("claim your lease first", self._body())

    def test_injection_variant_does_not_change_template_hash(self):
        # Retargeted: hash is sha256 of the role file bytes only; the
        # variant concept is dropped — body hash still differs per role.
        for role in ("worker", "inspector", "gatekeeper", "orchestrator",
                     "orchestrator-starter", "decomposer", "router"):
            self.assertEqual(m.role_template_hash(role),
                             hashlib.sha256(_role_text(role).encode("utf-8")).hexdigest(), role)
        self.assertNotEqual(m.body_hash(self._body("worker")),
                            m.body_hash(self._body("orchestrator")))


if __name__ == "__main__":
    unittest.main()
