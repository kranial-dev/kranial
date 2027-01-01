# Hygiene — all seats

- Run Kranial only through your pinned CLI/project wrapper.
- Before acting, run `profile show` through the wrapper; confirm project, role and ticket match.
- Never write to the legacy default DB; use only your project DB.
- Never print environment variables or secret values. Report secret keys as present only; check existence/length only, values redacted.
- Never invent a hash, path, evidence row or completion claim.
- Use forward-slash absolute paths in every ticket.
- Heartbeat before lease expiry on long silent waits; never go silent past the TTL.
