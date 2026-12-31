# Cleanup: preview, select, execute

`kranial cleanup` finds files that are no longer needed and removes them
safely. Nothing is deleted or moved without a reviewed preview first.

## The flow

1. **Preview (dry run).** Scan defined project areas — the project
   home's `data/`, `workspace/`, `evidence/`, `archives/`, `backups/`,
   and `shared/` folders (plus any extra `--root` you name) — and write
   a manifest describing every candidate:

   ```bash
   kranial cleanup preview --home DIR --mode delete --out preview.json
   ```

   Preview writes nothing except the manifest file. Each entry records
   its path, size, category, reason, references (tickets, evidence,
   registered agents), and an `entry_sha256` — a SHA-256 over the
   entry's canonical facts (path, size, mtime, kind, category, refs).
   Execute re-hashes every selected entry and refuses a stale manifest
   (file changed, or manifest hand-edited without recomputing hashes).
   Categories are facts, not decisions:
   `active-use`, `keep`, `archive`, `delete-eligible`, and `unknown`.

2. **Select.** The manifest is editable. Use preview flags
   (`--keep`, `--delete`, `--archive` globs, `--include`/`--exclude`
   patterns) and/or edit the manifest's `selection` per file
   (`keep` / `archive` / `delete` / `unselected`). A `keep` override
   always wins over any delete rule. Choose the mode up front:
   `--mode archive` moves files to a dated, reversible archive folder;
   `--mode delete` removes them permanently and reports the bytes
   actually freed. There is no silent default — a preview without a
   mode cannot be executed.

3. **Execute.** Run only from the approved manifest, with the same
   mode and an explicit confirmation:

   ```bash
   kranial cleanup execute --manifest preview.json --mode delete --confirm
   ```

   Execution re-checks every selected file against the manifest's
   hashes. If anything changed since the preview — a file edited, a
   new reference appeared, the manifest was hand-edited — execution
   refuses and asks you to re-preview. No manifest, no deletion.

## Safety bounds

- Paths outside the defined project roots are refused; symlinks and
  junctions that escape their root are listed but never followed.
- The filesystem root, your home folder, the default database
  location, the project database itself, and the project config are
  never delete targets.
- Files still in use — an agent's injected instruction file, an open
  or leased ticket's working files, evidence references — are flagged
  `active-use`, default to keep, and cannot be selected for deletion
  in the preview that first flags them. Deleting one later needs a
  second, per-file confirmation naming the impact.
- Active leases block execution outright, except the executing
  ticket's own lease: pass `--ticket T-XXX` to `cleanup execute` and
  that ticket's lease no longer blocks (other leases still do).
  Open tickets intersecting the selection need an explicit
  acknowledgement.
- SQLite sidecar files (`<db>-shm`, `<db>-wal`) are always `active-use`,
  never delete-eligible: deleting one corrupts the database it belongs to.

## Roots scope

Default scan roots are the project home's existing layout
subdirectories — `data/`, `workspace/`, `evidence/`, `archives/`,
`backups/`, `shared/` — plus config-defined directories inside the
home and database-derived directories inside an already-accepted root
or the home. Explicit `--root DIR` replaces the default set. The
project home itself, ancestors of the home, the filesystem root, the
user home, and anything inside the default/global home are refused as
roots; references outside the accepted roots are reported as
out-of-scope, never scanned.
- "Only copy" material (flagged in the ledger, or the sole copy in
  the scanned roots) defaults to keep and needs an exact per-path
  delete selection.

## Audit

Each execution writes one audit run to the database: manifest hash,
mode, status (`ok` / `partial` / `failed`), per-action counts, and
actual bytes freed or moved — plus one row per file, including files
that were kept. Partial failures report exactly which files failed;
completed files stay completed (no rollback), and re-running the
same manifest skips files already archived or deleted.

Archive mode also copies the manifest into the archive folder, so
every archive is self-describing and can be verified later.
