# PyPI token scope

Author: Alauzhen. Ticket: T-KRANIAL-PUBLIC-SETUP (2026-12-27, SGT).

## Current state (verified 2026-12-27)

- PyPI project `kranial` is live; latest release **0.1.0a6**
  (`https://pypi.org/pypi/kranial/json` → HTTP 200).
- The upload token is held only as the environment variable
  `KRANIAL_PYPI_TOKEN` (179 chars, `pypi-` prefix). It is **not**
  committed, printed, or stored in any file in this repo.
- Whether the token is scoped or legacy is a PyPI account setting only
  the account owner can see — see "Albert action" below.

## Required scope

| Setting | Value |
|---|---|
| Scope | Project-scoped to `kranial` only (never "Entire account") |
| Role / permissions | Upload only — no delete |
| Expiry | Set (rotate at public alpha; do not leave never-expiring) |
| Storage | `KRANIAL_PYPI_TOKEN` env var only — never in git, chat, or logs |

## Publish (once scope is confirmed)

```sh
python -m build
# KRANIAL_PYPI_TOKEN is read from the environment; never paste it on the command line:
TWINE_PASSWORD="$KRANIAL_PYPI_TOKEN" python -m twine upload dist/* --username __token__
```

## Albert action (if needed)

1. PyPI → account → **Settings → API tokens**: confirm the token is
   scoped to `kranial`, upload-only, with an expiry.
2. If it is legacy / account-wide / never-expiring: delete it, create a
   new project-scoped upload token, and set `KRANIAL_PYPI_TOKEN` to it.
   Keep the old token valid until the next release is verified on PyPI.
3. Report the scope (scoped/legacy, role, expiry date) back — do not
   paste the token itself.
