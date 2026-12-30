# Aqsa task — implementation and test review

## Files added/updated

- Added `flask_mcp_native/audit.py`
- Added `flask_mcp_native/cli.py`
- Added `flask_mcp_native/auth.py`
- Updated `flask_mcp_native/extension.py`
- Updated `flask_mcp_native/__init__.py`
- Updated `pyproject.toml` with `flask-mcp-audit` console script
- Added `tests/test_audit.py`, `tests/test_cli.py`, `tests/test_auth.py`, `tests/test_security_hooks.py`
- Added `docs/AQSA_SECURITY_IMPLEMENTATION.md`

## Requirement review

| Requirement | Implementation status |
|---|---|
| Pre-flight route audit and allow/review/deny reasons | Implemented |
| Deep source scan for risky side effects | Implemented |
| CLI deep/auth-decorator/allow/deny/output options | Implemented |
| Deny-by-default discovery remains in existing extension | Existing behavior retained |
| Warn when `expose_all=True` | Implemented |
| Authenticator abstraction and identity model | Implemented |
| API key constant-time comparison | Implemented |
| HS256 JWT validation | Implemented |
| Timestamp-checked HMAC | Implemented; binds canonical tool payload when integrated |
| WSGI mTLS authenticator | Implemented as WSGI-environ verifier; deployment must call it at trusted WSGI boundary |
| Authentication before authorization/rate limiting/mutation confirmation | Implemented in call pipeline |
| Verified identity in call context and Flask `g` | Implemented |
| Prevent header spoofing of `g.mcp_agent_identity` | Implemented |
| Credential redaction in audit logs | Implemented |
| Audit/CLI/auth/security tests | Added; runtime suite not yet executed |

## Verification results

- `python -m compileall -q flask_mcp_native tests`: passed.
- Standalone auth primitive smoke checks (API key, JWT, HMAC, mTLS): 4 passed.
- `python -m pytest -q`: blocked at collection because Flask is not installed in this environment (`ModuleNotFoundError: flask`).
- Installing Flask/MCP dependencies was attempted, but package-index network access is unavailable.

## Review verdict

**Not yet verified for merge.** The integrated test suite must pass in CI or a local environment with the declared dependencies. In particular, review the Flask test-client identity propagation and MCP SDK integration against the repository's pinned CI matrix before requesting merge.


## Follow-up security review changes (2026-12-29)

Implemented:
- Forward trusted, deployment-provided WSGI certificate variables to the
  configured authenticator through `FlaskMCP(trusted_wsgi_environ=...)`.
- Require exact explicitly configured auth hook names; keyword-like names
  such as `authentication_guard` no longer count as proof.
- Preserve `deny` when detected risk patterns exist, even if CLI `--allow`
  matches the endpoint.
- Added regression tests for each issue.

Validation in the current editing environment:
- Full pytest collection was attempted but could not run because Flask is not
  installed in this environment (`ModuleNotFoundError: flask`). Run the full
  project test suite in GitHub Actions after pushing these changes.

## Additional reviewer follow-up

- Integrated the security hooks into the uploaded `dev` branch `extension.py` baseline, preserving the dev-only commit history/revert and trunk `g` state features.
- Added redaction for configured API-key and HMAC credential headers in audit event payloads.
- Added defensive JWT NumericDate validation for malformed `exp` and `nbf` claims.
- Added regression tests for these cases.
- Local full pytest execution could not be completed in this environment because Flask and the project dependencies are not installed and package installation cannot reach the package index. GitHub Actions must be used for the authoritative full CI matrix.
