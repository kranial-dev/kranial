# kranial (alpha)

Lease + checkpoint resume layer over the SQLite production ledger.
Stdlib-only Python CLI; migrations v1–v4 in `migrations/`.

```sh
python kranial.py migrate
python kranial.py claim --ticket T-XXX --holder <name> [--ttl-seconds 900]
python kranial.py heartbeat --ticket T-XXX --holder <name>
python kranial.py checkpoint --ticket T-XXX --holder <name> --state-json '{...}'
python kranial.py resume --ticket T-XXX            # lease + latest verified checkpoint
python kranial.py evidence add --ticket T-XXX --path <p> --kind report
python kranial.py gate --ticket T-XXX --gate ALBERT --inspector Albert --outcome APPROVED
python kranial.py precedents "<fts5 query>"
```

DB path: `--db`, else `$KRANIAL_DB` / `$TRANSCENDENCE_DB`, else
`~/.kranial/transcendence.sqlite`. Tests: `python -m unittest discover -s tests`.

**Alpha status:** skeleton only — Albert merge/publish gate pending. No registry publish.
