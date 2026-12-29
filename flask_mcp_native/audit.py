"""Static pre-flight security auditing for Flask applications.

The audit is intentionally conservative: routes are not considered safe merely
because they are GET routes. Unknown or ambiguous cases require review.
"""
from __future__ import annotations

import inspect
import re
from typing import Any, Iterable

_MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
_RISK_PATTERNS = {
    "shell execution": re.compile(r"\b(subprocess\.(?:run|Popen|call)|os\.system|eval|exec)\s*\("),
    "file mutation": re.compile(r"\b(open\s*\([^\n]*(?:['\"][wax]|mode\s*=\s*['\"][wax])|\.write_text\s*\(|\.unlink\s*\(|\.remove\s*\()"),
    "database mutation": re.compile(r"\b(?:\.commit\s*\(|\.execute\s*\([^\n]*(?:INSERT|UPDATE|DELETE|DROP)|\.delete\s*\(|\.update\s*\()", re.I),
    "outbound network call": re.compile(r"\b(?:requests\.(?:get|post|put|delete)|httpx\.(?:get|post|put|delete)|urlopen)\s*\("),
}


def _source(view: Any, deep: bool) -> str:
    if not deep:
        return (inspect.getdoc(view) or "")
    try:
        return inspect.getsource(inspect.unwrap(view))
    except (OSError, TypeError):
        return inspect.getdoc(view) or ""


def _decorator_names(view: Any) -> set[str]:
    names: set[str] = set()
    current = view
    for _ in range(8):
        if current is None:
            break
        names.add(getattr(current, "__name__", ""))
        names.add(getattr(current, "__qualname__", ""))
        try:
            current = getattr(current, "__wrapped__", None)
        except Exception:
            break
    return {n for n in names if n}


def audit_app(
    app: Any,
    deep: bool = False,
    auth_decorators: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """Audit Flask routes and return structured findings.

    Each result contains endpoint, rule, methods, signature, status, reasons,
    detected risks, and whether authentication evidence was found.
    """
    if not hasattr(app, "url_map") or not hasattr(app, "view_functions"):
        raise TypeError("audit_app expects a Flask application")
    known_auth = set(auth_decorators or ())
    hook_groups = getattr(app, "before_request_funcs", {})
    before_hooks = [hook for hooks in hook_groups.values() for hook in hooks]
    hook_names = {getattr(h, "__name__", type(h).__name__) for h in before_hooks}
    # A hook's function name is not evidence that it enforces authentication.
    # Only an explicitly configured name is accepted as an authentication hook.
    hook_auth = bool(hook_names & known_auth)
    results: list[dict[str, Any]] = []

    for rule in sorted(app.url_map.iter_rules(), key=lambda r: (r.rule, r.endpoint)):
        if rule.endpoint == "static":
            continue
        view = app.view_functions.get(rule.endpoint)
        if view is None:
            continue
        methods = sorted(set(rule.methods or ()) - {"HEAD", "OPTIONS"})
        try:
            signature = str(inspect.signature(inspect.unwrap(view)))
        except (TypeError, ValueError):
            signature = "<unavailable>"
        names = _decorator_names(view)
        decorator_source = ""
        if known_auth:
            try:
                decorator_source = inspect.getsource(view)
            except (OSError, TypeError):
                pass
        source_has_auth_decorator = any(
            re.search(r"@\s*" + re.escape(name) + r"\b", decorator_source)
            for name in known_auth
        )
        auth_found = bool(names & known_auth) or source_has_auth_decorator or hook_auth
        reasons: list[str] = []
        risks: list[str] = []
        source = _source(view, deep)
        if not auth_found:
            reasons.append("No configured authentication decorator or app-level before_request hook detected")
        for label, pattern in _RISK_PATTERNS.items():
            if pattern.search(source):
                risks.append(label)
        if set(methods) & _MUTATING:
            reasons.append("Route accepts mutating HTTP methods")
        if risks:
            reasons.append("Potential side-effect pattern detected: " + ", ".join(risks))

        # Explicitly safe allow requires a read-only route and observable auth evidence.
        if risks:
            status = "deny"
        elif set(methods) & _MUTATING:
            status = "review"
        elif auth_found:
            status = "allow"
        else:
            status = "review"
        results.append({
            "endpoint": rule.endpoint,
            "rule": rule.rule,
            "methods": methods,
            "signature": signature,
            "status": status,
            "reasons": reasons or ["Read-only route with configured authentication evidence"],
            "risks": risks,
            "authentication_detected": auth_found,
            "authentication_hooks": sorted(hook_names),
        })
    return results


def render_audit(audits: Iterable[dict[str, Any]]) -> str:
    """Render audit results as a human-readable table."""
    rows = list(audits)
    if not rows:
        return "No Flask routes found."
    headers = ("STATUS", "METHODS", "ENDPOINT", "RULE", "REASONS")
    values = [headers]
    for item in rows:
        values.append((
            str(item.get("status", "review")).upper(),
            ",".join(item.get("methods", [])),
            str(item.get("endpoint", "")),
            str(item.get("rule", "")),
            "; ".join(item.get("reasons", [])),
        ))
    widths = [max(len(row[i]) for row in values) for i in range(len(headers))]
    lines = [" | ".join(value.ljust(widths[i]) for i, value in enumerate(values[0]))]
    lines.append("-+-".join("-" * width for width in widths))
    lines.extend(" | ".join(value.ljust(widths[i]) for i, value in enumerate(row)) for row in values[1:])
    return "\n".join(lines)


def generate_authorize(audits: Iterable[dict[str, Any]], app: Any):
    """Create a fail-closed FlaskMCP authorize(ctx) callback from audit results.

    Only routes classified ``allow`` are authorized. ``review`` and ``deny``
    are rejected until explicitly resolved by changing the audit policy.
    """
    allowed = {str(item.get("endpoint")) for item in audits if item.get("status") == "allow"}
    known_endpoints = set(getattr(app, "view_functions", {}))

    def authorize(ctx: dict[str, Any]) -> bool:
        endpoint = str(ctx.get("endpoint", ""))
        return endpoint in known_endpoints and endpoint in allowed

    return authorize
