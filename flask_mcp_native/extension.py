from __future__ import annotations

import asyncio
import copy
import fnmatch
import inspect
import json as _json
import keyword
import re
import sys
import threading
import time
import uuid
import warnings
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, ClassVar, Literal, Protocol, get_args, runtime_checkable
from urllib.parse import unquote, urlsplit

from flask import Flask
from jsonschema import Draft202012Validator
from pydantic import BaseModel, Field, TypeAdapter, WithJsonSchema
from werkzeug.exceptions import HTTPException

from .budget import get_token_counter, truncate_to_token_budget
from .policies import DataPolicy, apply_data_policy, compile_data_policies

try:
    from blinker import Namespace

    _signal_namespace = Namespace()
    routes_changed = _signal_namespace.signal("flask-mcp-routes-changed")
except Exception:  # pragma: no cover - Blinker ships with Flask
    _signal_namespace = None
    routes_changed = None

# OpenTelemetry tracing (optional - lazy, no-op when unavailable)
_OTEL_AVAILABLE = False
_otel_tracer = None


def _init_otel():
    global _OTEL_AVAILABLE, _otel_tracer
    if _OTEL_AVAILABLE or _otel_tracer is False:
        return
    try:
        from opentelemetry import trace as _trace  # type: ignore

        _otel_tracer = _trace.get_tracer("flask_mcp_native")
        _OTEL_AVAILABLE = True
    except Exception:
        _otel_tracer = False
        _OTEL_AVAILABLE = False


class _Span:
    """No-op span (wraps a real OTel span when active)."""

    def __init__(self, span=None):
        self._span = span

    def set_attribute(self, key, value):
        if self._span is None:
            return
        try:
            self._span.set_attribute(key, value)
        except Exception:
            pass

    def end(self):
        if self._span is None:
            return
        try:
            self._span.end()
        except Exception:
            pass
        finally:
            self._span = None


_DUMMY_SPAN = _Span(None)


def _start_otel_span(name, attributes=None):
    """Start an OpenTelemetry span for a tool call. No-op when unavailable."""
    _init_otel()
    if not _OTEL_AVAILABLE or not _otel_tracer or _otel_tracer is False:
        return _DUMMY_SPAN
    try:
        return _Span(_otel_tracer.start_span(name, attributes=attributes or {}))
    except Exception:
        return _DUMMY_SPAN


def _otel_span_wrapper(span):
    """Compatibility wrapper; _start_otel_span already returns a _Span."""
    if isinstance(span, _Span):
        return span
    if span is None:
        return _DUMMY_SPAN
    return _Span(span)

# The MCP SDK builds its input schema from the registered signature. Keep
# provider metadata and that signature together so the manifest cannot drift.
_JSON_BODY = TypeAdapter(Any)

try:
    from marshmallow import Schema, fields
except ImportError:
    Schema = None  # type: ignore[assignment,misc]


def _safe_annotation(annotation: Any, view: Any) -> Any:
    """Resolve simple deferred names without evaluating annotation expressions."""
    if isinstance(annotation, str):
        simple = {
            "int": int,
            "float": float,
            "str": str,
            "bool": bool,
            "dict": dict,
            "list": list,
            "bytes": bytes,
        }
        annotation = simple.get(
            annotation, getattr(view, "__globals__", {}).get(annotation)
        )
        if not isinstance(annotation, type):
            return Any
    if annotation is inspect.Parameter.empty:
        return Any
    try:
        TypeAdapter(annotation).json_schema()
    except Exception:  # noqa: BLE001 - third-party schema hooks can raise arbitrary errors
        return Any
    return annotation


def _response_schema(view: Any) -> dict[str, Any] | None:
    """Describe an annotated successful response, independently of HTTP errors."""
    try:
        annotation = _safe_annotation(inspect.signature(view).return_annotation, view)
        if annotation is not Any:
            return TypeAdapter(annotation).json_schema(mode="serialization")
    except Exception:  # noqa: BLE001 - output metadata is optional
        return None
    return None


def _body_annotation(view: Any) -> Any:
    for p in inspect.signature(view).parameters.values():
        if p.name in {"body", "payload"}:
            return p.annotation
    return inspect.Parameter.empty


class SchemaProvider:
    """Infer the JSON body schema for a Flask view."""

    name = "schema-provider"

    def detect(self, view: Any) -> bool:
        raise NotImplementedError

    def schema(self, view: Any, arg_names: list[str]) -> dict[str, Any] | None:
        raise NotImplementedError


class PydanticSchemaProvider(SchemaProvider):
    name = "pydantic"

    def detect(self, view: Any) -> bool:
        ann = _safe_annotation(_body_annotation(view), view)
        return any(
            isinstance(t, type) and issubclass(t, BaseModel)
            for t in (ann, *get_args(ann))
        )

    def schema(self, view: Any, arg_names: list[str]) -> dict[str, Any] | None:
        return TypeAdapter(_safe_annotation(_body_annotation(view), view)).json_schema()


def _marshmallow_field(field: Any) -> dict[str, Any]:
    if isinstance(field, fields.List):
        result = {"type": "array", "items": _marshmallow_field(field.inner)}
    elif isinstance(field, fields.Nested):
        result = _marshmallow_schema_from(field.schema)
    elif isinstance(field, fields.Integer):
        result = {"type": "integer"}
    elif isinstance(field, fields.Boolean):
        result = {"type": "boolean"}
    elif isinstance(field, fields.Number):
        result = {"type": "number"}
    elif isinstance(field, fields.Dict):
        result = {"type": "object"}
    elif isinstance(field, fields.String):
        result = {"type": "string"}
    else:
        result = {}
    return {"anyOf": [result, {"type": "null"}]} if field.allow_none else result


def _marshmallow_schema_from(candidate: Any) -> dict[str, Any] | None:
    if Schema is None:
        return None
    if isinstance(candidate, type) and issubclass(candidate, Schema):
        candidate = candidate()
    if not isinstance(candidate, Schema):
        return None
    props, required = {}, []
    for name, field in candidate.load_fields.items():
        key = field.data_key or name
        props[key] = _marshmallow_field(field)
        if field.required:
            required.append(key)
    schema = {"type": "object", "properties": props}
    if required:
        schema["required"] = required
    return {"type": "array", "items": schema} if candidate.many else schema


class MarshmallowSchemaProvider(SchemaProvider):
    name = "marshmallow"

    def detect(self, view: Any) -> bool:
        ann = _body_annotation(view)
        return Schema is not None and isinstance(ann, type) and issubclass(ann, Schema)

    def schema(self, view: Any, arg_names: list[str]) -> dict[str, Any] | None:
        return _marshmallow_schema_from(_body_annotation(view))


class SmorestSchemaProvider(SchemaProvider):
    name = "smorest"

    def _candidate(self, view: Any) -> Any:
        for param in (
            getattr(view, "_apidoc", {}).get("arguments", {}).get("parameters", [])
        ):
            if param.get("in") == "json":
                return param.get("schema")
        return getattr(view, "__schema__", None) or getattr(view, "schema", None)

    def detect(self, view: Any) -> bool:
        return self._candidate(view) is not None

    def schema(self, view: Any, arg_names: list[str]) -> dict[str, Any] | None:
        candidate = self._candidate(view)
        return (
            candidate
            if isinstance(candidate, dict)
            else _marshmallow_schema_from(candidate)
        )


class RestxSchemaProvider(SchemaProvider):
    name = "restx"

    def detect(self, view: Any) -> bool:
        return bool(getattr(view, "__apidoc__", {}).get("expect"))

    def schema(self, view: Any, arg_names: list[str]) -> dict[str, Any] | None:
        expected = view.__apidoc__["expect"]
        item = expected[0] if isinstance(expected, (list, tuple)) else expected
        for attr in ("__schema__", "schema", "model"):
            candidate = getattr(item, attr, None)
            if isinstance(candidate, dict):
                return candidate
        return item if isinstance(item, dict) else None


class DocstringSchemaProvider(SchemaProvider):
    """Read simple reStructuredText parameter types without executing expressions."""

    name = "docstring"
    _types: ClassVar[dict[str, type]] = {
        "int": int,
        "str": str,
        "bool": bool,
        "float": float,
        "dict": dict,
        "list": list,
    }

    def hints(self, view: Any) -> dict[str, type]:
        doc = inspect.getdoc(view) or ""
        pairs = re.findall(r"(?m)^[ \t]*:type\s+(\w+):[ \t]*(\w+)[ \t]*$", doc)
        return {k: self._types[v] for k, v in pairs if v in self._types}

    def detect(self, view: Any) -> bool:
        return bool(self.hints(view))

    def schema(self, view: Any, arg_names: list[str]) -> dict[str, Any] | None:
        hints = self.hints(view)
        ann = hints.get("body", hints.get("payload"))
        return TypeAdapter(ann).json_schema() if ann else None


class TypeHintSchemaProvider(SchemaProvider):
    name = "type-hint"

    def detect(self, view: Any) -> bool:
        return _body_annotation(view) is not inspect.Parameter.empty

    def schema(self, view: Any, arg_names: list[str]) -> dict[str, Any] | None:
        ann = _safe_annotation(_body_annotation(view), view)
        return TypeAdapter(ann).json_schema() if ann is not Any else None


def _provider_body(
    view: Any, args: list[str], requested: str
) -> tuple[str, dict[str, Any] | None]:
    """Accept only self-contained JSON metadata. Never resolve external references."""
    for provider in (
        PydanticSchemaProvider(),
        MarshmallowSchemaProvider(),
        SmorestSchemaProvider(),
        RestxSchemaProvider(),
    ):
        if requested not in ("auto", provider.name):
            continue
        try:
            if not provider.detect(view):
                continue
            schema = provider.schema(view, args)
            if not isinstance(schema, dict) or not schema:
                continue
            if provider.name == "pydantic":
                # The SDK generates and scopes the model's $defs from its annotation.
                return provider.name, None
            schema = _json.loads(_json.dumps(schema, allow_nan=False))
            if schema.get("type", "object") not in ("object", "array"):
                continue
            if "properties" not in schema and "items" not in schema:
                continue
            if _has_schema_reference(schema):
                continue
            Draft202012Validator.check_schema(schema)
            return provider.name, schema
        except Exception:  # noqa: BLE001, S112 - do not log provider data
            # Optional metadata must not prevent registration of unrelated views.
            continue
    return "type-hint", None


def _has_schema_reference(value: Any) -> bool:
    if isinstance(value, dict):
        return any(
            k in {"$ref", "$dynamicRef", "$recursiveRef"} or _has_schema_reference(v)
            for k, v in value.items()
        )
    if isinstance(value, list):
        return any(_has_schema_reference(v) for v in value)
    return False


# MCP SDK compatibility:
# - mcp 1.x: FastMCP in mcp.server.fastmcp
# - mcp 2.x: MCPServer (FastMCP renamed/moved); keep FastMCP fallback for 1.x
_MCPServer: Any = None
try:  # mcp 2.x
    from mcp.server.mcpserver import MCPServer as _MCPServer  # type: ignore
except Exception:  # pragma: no cover
    try:  # mcp 1.x
        from mcp.server.fastmcp import FastMCP as _MCPServer  # type: ignore
    except Exception:  # pragma: no cover
        from mcp.server import FastMCP as _MCPServer  # type: ignore


_CONVERTER_TYPES = {
    "IntegerConverter": int,
    "FloatConverter": float,
    "StringConverter": str,
    "PathConverter": str,
    "UnicodeConverter": str,
}


def _build_path(app: Flask, rule: Any, method: str, kwargs: dict[str, Any]) -> str:
    """Use the registered converter and ensure the resulting URL selects this rule."""
    missing = rule.arguments - (rule.defaults or {}).keys() - kwargs.keys()
    if missing:
        raise ValueError(f"Missing path parameter: {min(missing)}")
    try:
        built = rule.build(kwargs, append_unknown=False)
        if built is None:
            raise ValueError
        _, path = built
        matched, _ = app.url_map.bind("localhost").match(
            unquote(urlsplit(path).path), method=method, return_rule=True
        )
    except (HTTPException, ValueError, TypeError, OverflowError):
        raise ValueError("Invalid route parameters") from None
    if matched is not rule:
        raise ValueError("Parameters select a different Flask route")
    return path


def _arg_type(rule: Any, name: str) -> Any:
    conv = getattr(rule, "_converters", {}).get(name)
    kind = type(conv).__name__
    if kind == "AnyConverter" and conv.items:
        return Literal[tuple(sorted(conv.items))]
    if kind == "UUIDConverter":
        return uuid.UUID
    base = _CONVERTER_TYPES.get(kind, str)
    if base in (int, float) and (conv.min is not None or conv.max is not None):
        return Annotated[base, Field(ge=conv.min, le=conv.max)]
    return base


def _sanitize_name(*parts: str) -> str:
    name = "_".join(p for p in parts if p)
    name = re.sub(r"[^a-zA-Z0-9_-]+", "_", name)
    name = re.sub(r"_+", "_", name).strip("_")
    return name or "tool"


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return str(value)


def _annotation_name(annotation: Any) -> str:
    if annotation is inspect._empty:
        return "any"
    if isinstance(annotation, str):
        return annotation
    if annotation is uuid.UUID:
        return "str"
    if getattr(annotation, "__metadata__", None):
        return _annotation_name(get_args(annotation)[0])
    if annotation is Any:
        return "any"
    name = getattr(annotation, "__name__", None)
    if name:
        return name
    return str(annotation).replace("typing.", "")


def _normalize_annotation(annotation: Any) -> Any:
    if annotation is inspect._empty:
        return Any
    return annotation


def _view_param_schema(
    view: Any, arg_names: list[str]
) -> tuple[list[inspect.Parameter], inspect.Parameter | None]:
    reserved = set(arg_names) | {
        "query",
        "body",
        "payload",
        "form",
        "data",
        "headers",
        "return",
    }
    try:
        sig = inspect.signature(view)
    except Exception:
        return [], None

    query_params: list[inspect.Parameter] = []
    body_param: inspect.Parameter | None = None
    for p in sig.parameters.values():
        if p.name in reserved:
            if (
                p.name not in arg_names
                and p.name in {"body", "payload"}
                and body_param is None
            ):
                body_param = p
            continue
        if p.name.startswith("_") or p.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue
        query_params.append(
            inspect.Parameter(
                p.name,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                default=p.default,
                annotation=_normalize_annotation(p.annotation),
            )
        )
    return query_params, body_param


# ---------------------------------------------------------------------------
# Agent sandbox branching (opt-in via FlaskMCP(branchable=True))
# ---------------------------------------------------------------------------
#
# Honest scope notes for this feature:
# - The only in-process state forked per branch is the Werkzeug test-client
#   cookie dict (`Client._cookies`, a dict of deep-copyable Cookie dataclasses).
#   Flask's default session IS the signed session cookie stored in that dict;
#   there is no separate session store to fork.
# - flask.g is app-context scoped. Each branch call pushes its own app context
#   so view writes land in a branch-local g snapshot; this is best-effort and
#   never mutates a long-lived outer/trunk g.
# - External side effects (Stripe/S3/webhooks/smtplib/...) and ORM/DB writes are
#   NOT captured automatically. A user-supplied SideEffectInterceptor and
#   StateAdapter opt in explicitly; only what they report is tracked, replayed
#   or rolled back. DB atomicity is exactly what the adapter provides - this
#   library claims none beyond it.


class CommitDeniedError(RuntimeError):
    """Raised when a branch commit is denied or cannot be applied safely.

    Raised when ``commit_authorize`` returns False (or raises), or when
    applying branch state fails. On any such failure the trunk cookie dict is
    rolled back and trunk state is left unchanged.
    """


@runtime_checkable
class StateAdapter(Protocol):
    """Bridge for state the cookie fork cannot see (e.g. a database).

    ``snapshot()`` runs when a branch is forked, ``restore()`` when a branch is
    rewound/closed, and ``apply()`` when a branch is committed to trunk.
    """

    def snapshot(self) -> Any:
        """Capture branchable state; stored on the branch at fork time."""
        ...

    def restore(self, snapshot: Any) -> None:
        """Re-apply a previously captured snapshot (rewind/close)."""
        ...

    def apply(self, snapshot: Any) -> None:
        """Promote a branch snapshot onto trunk state (commit)."""
        ...


class NullStateAdapter(StateAdapter):
    """Safe default no-op adapter: forks nothing, restores nothing, applies nothing."""

    def snapshot(self) -> Any:
        return None

    def restore(self, snapshot: Any) -> None:
        return None

    def apply(self, snapshot: Any) -> None:
        return None


@runtime_checkable
class SideEffectInterceptor(Protocol):
    """Explicit recorder for external side effects.

    The library cannot hook arbitrary Stripe/S3/webhook/smtplib calls; only
    events explicitly recorded through ``record()`` are tracked, surfaced in
    ``BranchDiff.simulated_side_effects``, replayed on commit and discarded on
    rewind/close.
    """

    def record(self, event: dict[str, Any]) -> None:
        """Record one side-effect event."""
        ...

    def events(self) -> list[dict[str, Any]]:
        """Return all recorded events (newest content; order is the recorder's)."""
        ...

    def replay(self, events: list[dict[str, Any]]) -> None:
        """Re-execute previously recorded events (commit)."""
        ...

    def discard(self) -> None:
        """Drop recorded events without replaying them (rewind/close)."""
        ...


class NullSideEffectInterceptor(SideEffectInterceptor):
    """Safe default no-op interceptor: records nothing, replays nothing, discards nothing."""

    def record(self, event: dict[str, Any]) -> None:
        return None

    def events(self) -> list[dict[str, Any]]:
        return []

    def replay(self, events: list[dict[str, Any]]) -> None:
        return None

    def discard(self) -> None:
        return None


class Branch:
    """A copy-on-write sandbox forked from trunk (or another branch).

    States: ``active`` -> ``committed`` / ``rewound`` -> ``closed``.
    ``rewind`` is a safe no-op once rewound or committed; ``close_branch``
    rewinds, marks ``closed`` and unregisters the branch.
    """

    def __init__(self, id: str, name: str, created_at: datetime, parent: str | None = None) -> None:
        self.id = id
        self.name = name
        self.created_at = created_at
        self.parent = parent
        self.state = "active"
        # Per-branch lock (RLock so hooks invoked under commit can re-enter the
        # same branch safely). Lock order in commit: trunk lock, then branch lock.
        self._lock = threading.RLock()
        self._client: Any = None
        self._cookie_snapshot: dict[Any, Any] = {}
        self._g_snapshot: dict[str, Any] = {}
        self._g_fork: dict[str, Any] = {}
        self._state_snapshot: Any = None

    def __repr__(self) -> str:
        return f"<Branch {self.id!r} state={self.state!r}>"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "created_at": self.created_at.isoformat(),
            "parent": self.parent,
            "state": self.state,
        }


@dataclass(frozen=True)
class BranchDiff:
    """Immutable snapshot of what committing a branch would change.

    ``mutations`` reports created/updated/deleted cookie keys, g key changes,
    adapter changes (empty unless the adapter exposes ``changes()``),
    interceptor events, plus ``cookies_changed`` / ``g_changed`` / ``changed``
    flags. ``risk`` is one of ``none`` / ``low`` / ``medium`` / ``high``.
    """

    branch_id: str
    name: str
    mutations: dict[str, Any]
    risk: str
    reversible: bool
    simulated_side_effects: list[dict[str, Any]]

    @property
    def changed(self) -> bool:
        return bool(self.mutations.get("changed"))

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe representation (tuple cookie keys become lists)."""
        return {
            "branch_id": self.branch_id,
            "name": self.name,
            "mutations": _json_safe(self.mutations),
            "risk": self.risk,
            "reversible": self.reversible,
            "simulated_side_effects": _json_safe(self.simulated_side_effects),
        }


def _hook_approved(
    hook: Callable[[dict[str, Any]], bool], ctx: dict[str, Any], span: _Span, name: str
) -> bool:
    """Only an explicit True from a synchronous hook approves a route call."""
    try:
        decision = hook(ctx)
        if inspect.iscoroutine(decision):
            decision.close()
        if decision is True:
            return True
        if decision is not False:
            span.set_attribute(f"flask-mcp.{name}.invalid_result", True)
    except Exception:
        # Hook errors can include private application or request data.
        span.set_attribute(f"flask-mcp.{name}.error", True)
    span.set_attribute(f"flask-mcp.{name}.blocked", True)
    return False


def _coerce_hook(value: Any, default_cls: type) -> Any:
    """Accept None (-> default instance), a class (-> instantiated) or an instance."""
    if value is None:
        return default_cls()
    if isinstance(value, type):
        return value()
    return value


def _same_value(left: Any, right: Any) -> bool:
    try:
        return bool(left == right)
    except Exception:
        return False


def _current_g_dict(app: Flask | None = None) -> dict[str, Any] | None:
    """Best-effort snapshot of the active flask.g namespace.

    Returns None when no application context is active or it belongs to a
    different app. g is app-context scoped, so without a pushed/pinned context
    this is empty at fork time - that is expected, not a bug.
    """
    try:
        from flask.globals import _cv_app

        ctx = _cv_app.get(None)
        if ctx is None:
            return None
        if app is not None and ctx.app is not app:
            return None
        return dict(ctx.g.__dict__)
    except Exception:
        return None


def _restore_branch_g(snapshot: dict[str, Any]) -> None:
    """Best-effort restore of a branch-local flask.g namespace into the current context."""
    try:
        from flask import g

        target = g.__dict__
        target.clear()
        target.update(snapshot)
    except Exception:
        pass


def _await_sync(awaitable: Any) -> Any:
    """Complete an awaitable from synchronous code; pass non-awaitables through."""
    if not inspect.isawaitable(awaitable):
        return awaitable
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(awaitable)
    # Already inside a running loop: finish it on a helper thread with its own loop.
    box: dict[str, Any] = {}

    def _runner() -> None:
        try:
            box["result"] = asyncio.run(awaitable)
        except BaseException as exc:
            box["error"] = exc

    worker = threading.Thread(target=_runner, daemon=True)
    worker.start()
    worker.join()
    if "error" in box:
        raise box["error"]
    return box["result"]

class CommitExpiredError(RuntimeError):
    """Raised when a commit is too old to undo or revert."""


@dataclass(frozen=True)
class CommitRecord:
    """Immutable metadata for a successful branch commit or revert."""

    commit_id: str
    branch_id: str
    branch_name: str
    committed_at: datetime
    expires_at: datetime
    reversible: bool
    diff: dict[str, Any]
    reverts: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "commit_id": self.commit_id,
            "branch_id": self.branch_id,
            "branch_name": self.branch_name,
            "committed_at": self.committed_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "reversible": self.reversible,
            "diff": _json_safe(self.diff),
            "reverts": self.reverts,
        }
        return {
            "commit_id": self.commit_id,
            "branch_id": self.branch_id,
            "branch_name": self.branch_name,
            "committed_at": self.committed_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "reversible": self.reversible,
            "diff": _json_safe(self.diff),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "commit_id": self.commit_id,
            "branch_id": self.branch_id,
            "branch_name": self.branch_name,
            "committed_at": self.committed_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "reversible": self.reversible,
            "diff": _json_safe(self.diff),
            "reverts": self.reverts,
        }
class FlaskMCP:
    def __init__(
        self,
        app: Flask | None = None,
        name: str | None = None,
        *,
        auto_discover: bool = True,
        include: list[str] | tuple[str, ...] | None = None,
        exclude: list[str] | tuple[str, ...] | None = None,
        read_only: bool = True,
        max_response_bytes: int = 256_000,
        expose_all: bool = False,
        authorize: Callable[[dict[str, Any]], bool] | None = None,
        rate_limit_per_minute: int | None = None,
        confirm_mutations: Callable[[dict[str, Any]], bool] | None = None,
        require_mutation_confirmation: bool = False,
        rate_limit_scope: str = "global",
        rate_limiter: Callable[[dict[str, Any]], bool] | None = None,
        namespace_blueprints: bool = False,
        schema_provider: str | None = "auto",
        context_propagation: dict[str, str] | None = None,
        hot_reload: bool = False,
        max_response_tokens: int | None = None,
        token_counter: Callable[[str], int] | None = None,
        token_budget_per_tool: dict[str, int] | None = None,
        token_encoding: str = "cl100k_base",
        token_truncation: bool = False,
        policies: list[dict[str, Any]] | None = None,
        data_policy: DataPolicy | dict[str, Any] | None = None,
        data_policy_per_tool: dict[str, DataPolicy | dict[str, Any]] | None = None,
        audit_log: bool | Callable[[dict[str, Any]], None] = False,
        mode: str = "live",
        fixtures: dict[str, Any] | None = None,
        record_calls: bool = False,
        contracts: dict[str, dict[str, Any]] | None = None,
        branchable: bool = False,
        state_adapter: Any | None = None,
        side_effect_interceptor: Any | None = None,
        commit_authorize: Callable[[dict[str, Any], BranchDiff], bool] | None = None,
        commit_retention_days: int = 30,
        ):
        """Expose Flask routes as MCP tools.

        Security defaults: read_only=True (GET only). For real agent-facing use,
        pass an explicit include= allowlist. If include is omitted, all routes
        (subject to read_only/exclude) are exposed only when expose_all=True;
        otherwise discover() raises to prevent accidental exposure.

        Optional safeguards:
        Route hooks are synchronous. Only True approves a call. Exceptions
        and other return values deny it without exposing exception details.
        - authorize(ctx) -> bool: check permission to call the route.
        - rate_limit_per_minute: simple per-process limit.
        - rate_limit_scope: "global" (default) or "tool" (per-tool limit).
        - rate_limiter(ctx) -> bool: custom limiter (use for Redis/shared infra). False = block.
        - confirm_mutations(ctx) -> bool: gate mutating HTTP methods.
        - require_mutation_confirmation: if True and no confirm_mutations hook is set,
          mutating methods are denied (safe fail-closed).

        Agent sandbox branching (branchable=True, default off):
        - state_adapter=None: safe no-op adapter; DB state is NOT forked without
          a user-supplied StateAdapter.
        - side_effect_interceptor=None: safe no-op interceptor; external I/O is
          NOT captured/replayed without a user-supplied SideEffectInterceptor.
        - commit_authorize(ctx, diff) -> bool: optional gate run before any
          state is applied on commit; False raises CommitDeniedError.
        """
        self.app: Flask | None = None
        self.mcp = _MCPServer(name or "flask-mcp-native")
        self._auto_discover = auto_discover
        self._include = list(include) if include is not None else None
        self._exclude = set(exclude or [])
        self._read_only = read_only
        self._max_response_bytes = max(1024, int(max_response_bytes))
        self._expose_all = expose_all
        self._authorize = authorize
        self._confirm_mutations = confirm_mutations
        self._require_mutation_confirmation = require_mutation_confirmation
        self._rate_limit_per_minute = rate_limit_per_minute
        self._rate_limit_scope = (rate_limit_scope or "global").lower()
        if self._rate_limit_scope not in {"global", "tool"}:
            raise ValueError("rate_limit_scope must be 'global' or 'tool'")
        self._rate_limiter = rate_limiter
        self._rate_window_start = time.monotonic()
        self._rate_count = 0
        self._rate_tool_windows: dict[str, tuple[float, int]] = {}
        self._rate_lock = threading.Lock()
        self._discovered = False
        self._registered_names: set[str] = set()
        self._route_tool_names: set[str] = set()
        self._registered_keys: set[tuple[str, str, str]] = set()
        self._tool_meta: dict[str, dict[str, Any]] = {}
        self._client: Any = None
        self._client_lock = threading.Lock()
        self._namespace_blueprints = namespace_blueprints
        self._schema_provider = (schema_provider or "auto").lower()
        if self._schema_provider not in {"auto", "pydantic", "marshmallow", "smorest", "restx", "docstring", "type-hint"}:
            raise ValueError("schema_provider must be one of: auto, pydantic, marshmallow, smorest, restx, docstring, type-hint")
        self._context_propagation = dict(context_propagation or {})
        self._hot_reload = bool(hot_reload)
        self._hot_reload_lock = threading.Lock()
        self._url_map_sig: tuple | None = None
        self._max_response_tokens = max_response_tokens
        self._token_encoding = token_encoding or "cl100k_base"
        self._token_truncation = bool(token_truncation)
        self._token_budget_per_tool = dict(token_budget_per_tool or {})
        if token_counter is not None:
            self._token_counter = token_counter
        elif max_response_tokens is not None or self._token_budget_per_tool:
            try:
                self._token_counter = get_token_counter(encoding=self._token_encoding)
            except RuntimeError as e:
                warnings.warn(
                    f"{e}; falling back to character-based token heuristic",
                    RuntimeWarning,
                    stacklevel=2,
                )
                self._token_counter = lambda text: max(1, len(text) // 4)
        else:
            self._token_counter = lambda text: max(1, len(text) // 4)
        self._policies = list(policies or [])
        self._data_policies = compile_data_policies(self._policies)
        self._data_policy = data_policy
        self._data_policy_per_tool = dict(data_policy_per_tool or {})
        self._audit_log = audit_log
        self._mode = (mode or "live").lower()
        if self._mode not in {"live", "mock"}:
            raise ValueError("mode must be 'live' or 'mock'")
        self._fixtures = dict(fixtures or {})
        self._record_calls = bool(record_calls)
        self._call_log: list[dict[str, Any]] = []
        self._call_log_lock = threading.Lock()
        self._contracts = dict(contracts or {})
        self._branchable = bool(branchable)
        self.state_adapter = _coerce_hook(state_adapter, NullStateAdapter)
        self.side_effect_interceptor = _coerce_hook(side_effect_interceptor, NullSideEffectInterceptor)
        if (
            isinstance(commit_retention_days, bool)
            or not isinstance(commit_retention_days, int)
            or commit_retention_days <= 0
        ):
            raise ValueError("commit_retention_days must be a positive integer")
        self._commit_authorize = commit_authorize
        self._commit_retention_days = commit_retention_days
        self._commit_history: list[CommitRecord] = []
        self._commit_snapshots: dict[str, Any] = {}
        self._undone_commits: set[str] = set()
        self._reverted_commits: set[str] = set()
        self._commit_lock = threading.RLock()
        self._branches: dict[str, Branch] = {}
        self._tool_invokers: dict[str, dict[str, Any]] = {}
        self._events_consumed = 0
        # Persistent Flask g state for trunk requests.
        self._trunk_g_snapshot: dict[str, Any] = {}
        if app is not None:
            self.init_app(app, auto_discover=auto_discover)

    @property
    def _tool_manager(self) -> Any:
        tm = getattr(self.mcp, "_tool_manager", None)
        if tm is not None:
            return tm
        # mcp 2.x MCPServer may expose tool manager differently in future; best-effort.
        return getattr(self.mcp, "tool_manager", None)

    def init_app(self, app: Flask, *, auto_discover: bool | None = None) -> None:
        self.app = app
        if auto_discover is not None:
            self._auto_discover = auto_discover
        self._clear_route_tools()
        self._branches.clear()
        self._events_consumed = 0
        self._trunk_g_snapshot = {}
        self._discovered = False
        # persistent test client preserves cookies/session across tool calls
        self._client = app.test_client()
        if not hasattr(app, "extensions"):
            app.extensions = {}
        app.extensions["flask_mcp_native"] = self
        if self._context_propagation:
            self._install_context_propagation(app)
        if self._hot_reload:
            self._install_hot_reload(app)

    def _install_context_propagation(self, app: Flask) -> None:
        mapping = dict(self._context_propagation)

        @app.before_request
        def _flask_mcp_context_propagation():
            from flask import g, request
            for target, header_name in mapping.items():
                value = request.headers.get(header_name)
                attr = target[2:] if target.startswith("g.") else target
                setattr(g, attr, value)

    def _url_map_signature(self, app: Flask) -> tuple:
        sig = []
        for rule in sorted(app.url_map.iter_rules(), key=lambda r: (str(r), sorted((r.methods or set()) - {"HEAD", "OPTIONS"}))):
            methods = tuple(sorted((rule.methods or set()) - {"HEAD", "OPTIONS"}))
            sig.append((rule.endpoint, str(rule), methods))
        return tuple(sig)

    def _refresh_route_tools(self, app: Flask | None = None) -> None:
        app = app or self.app
        if app is None:
            return
        with self._hot_reload_lock:
            self._url_map_sig = self._url_map_signature(app)
            self._clear_route_tools()
            self._discover_routes()
            self._discovered = True

    def _install_hot_reload(self, app: Flask) -> None:
        self._url_map_sig = self._url_map_signature(app)
        if routes_changed is not None:
            try:
                routes_changed.connect(lambda sender, **kwargs: self._refresh_route_tools(app), sender=app, weak=False)
            except Exception:
                pass

        @app.before_request
        def _flask_mcp_hot_reload():
            with self._hot_reload_lock:
                current = self._url_map_signature(app)
                if current != self._url_map_sig:
                    self._url_map_sig = current
                    self._clear_route_tools()
                    self._discover_routes()
                    self._discovered = True

    def notify_routes_changed(self) -> None:
        """Emit a Blinker signal and refresh route tools immediately."""
        self._refresh_route_tools()
        if routes_changed is not None:
            try:
                routes_changed.send(self, app=self.app)
            except Exception:
                pass

    def _apply_data_policies(self, data: Any, tool_name: str) -> tuple[Any, dict[str, int]]:
        combined = {
            "redactions": 0,
            "dropped_fields": 0,
            "truncated_arrays": 0,
            "omitted_items": 0,
        }
        candidates: list[Any] = list(self._data_policies)
        if self._data_policy is not None:
            candidates.append(self._data_policy)
        per_tool = self._data_policy_per_tool.get(tool_name)
        if per_tool is not None:
            candidates.append(per_tool)
        if not candidates:
            return data, combined
        current = data
        for policy in candidates:
            current, report = apply_data_policy(current, policy)
            for key in combined:
                combined[key] += int(report.get(key, 0))
        return current, combined

    def _apply_response_guards(
        self, out: Any, tool_name: str, *, error: bool = False, source: str = "live",
        apply_data: bool = True,
    ) -> tuple[Any, int, bool]:
        if apply_data and not error:
            out, report = self._apply_data_policies(out, tool_name)
            if any(report.values()) and isinstance(out, dict):
                out = dict(out)
                out["policy"] = report
        serialized = out if isinstance(out, str) else _json.dumps(out, ensure_ascii=False, default=str)
        tokens = int(self._token_counter(serialized))
        limit = self._token_budget_per_tool.get(tool_name, self._max_response_tokens)
        if limit is None or tokens <= int(limit):
            return out, tokens, False
        if self._token_truncation:
            payload = dict(out) if isinstance(out, dict) else {"body": out}
            payload["truncated"] = True
            payload["budget"] = int(limit)
            safe, report = truncate_to_token_budget(payload, int(limit), self._token_counter)
            if isinstance(safe, dict):
                safe.setdefault("truncated", True)
                safe.setdefault("budget", int(limit))
                safe.setdefault("tokens", int(report.get("final_tokens", tokens)))
            serialized = safe if isinstance(safe, str) else _json.dumps(safe, ensure_ascii=False, default=str)
            if int(self._token_counter(serialized)) > int(limit):
                safe, report = truncate_to_token_budget(payload, int(limit), self._token_counter)
                if isinstance(safe, dict):
                    safe.setdefault("truncated", True)
                    safe.setdefault("budget", int(limit))
                    safe.setdefault("tokens", int(report.get("final_tokens", 0)))
                serialized = safe if isinstance(safe, str) else _json.dumps(safe, ensure_ascii=False, default=str)
            return safe, int(self._token_counter(serialized)), False
        out = {
            "error": True,
            "status_code": 413,
            "body": "Token budget exceeded",
            "tokens": tokens,
            "budget": int(limit),
            "source": source,
        }
        serialized = _json.dumps(out, ensure_ascii=False, default=str)
        return out, int(self._token_counter(serialized)), True

    def _evaluate_policies(self, ctx: dict[str, Any]) -> dict[str, Any] | None:
        """Return an error dict when a policy denies the call, else None."""
        tool = str(ctx.get("tool", ""))
        method = str(ctx.get("method", ""))
        for index, policy in enumerate(self._policies):
            if not isinstance(policy, dict):
                continue
            if not any(k in policy for k in ("tool", "tool_name", "method", "when", "action", "deny", "allow")):
                continue
            name_pattern = policy.get("tool", policy.get("tool_name"))
            if name_pattern is not None and not fnmatch.fnmatch(tool, str(name_pattern)):
                continue
            method_pattern = policy.get("method")
            if method_pattern is not None and not fnmatch.fnmatch(method, str(method_pattern)):
                continue
            when = policy.get("when")
            if callable(when):
                try:
                    if not bool(when(dict(ctx))):
                        continue
                except Exception as e:
                    return {
                        "error": True,
                        "status_code": 400,
                        "body": f"Policy error: {e}",
                        "policy_index": index,
                    }
            action = policy.get("action")
            if action is None:
                if "deny" in policy:
                    action = "deny" if policy["deny"] else "allow"
                elif "allow" in policy:
                    action = "allow" if policy["allow"] else "deny"
                else:
                    action = "deny"
            action = str(action).lower()
            if action == "allow":
                return None
            if action == "deny":
                return {
                    "error": True,
                    "status_code": 403,
                    "body": policy.get("message") or "Blocked by policy",
                    "policy_index": index,
                }
        return None

    def _mock_result(self, ctx: dict[str, Any]) -> tuple[bool, Any]:
        """Return (handled, result) for mock mode."""
        tool = ctx.get("tool")
        endpoint = ctx.get("endpoint")
        if tool in self._fixtures:
            fixture = self._fixtures[tool]
        elif endpoint in self._fixtures:
            fixture = self._fixtures[endpoint]
        else:
            return True, {
                "error": True,
                "status_code": 404,
                "body": f"No mock fixture for tool {tool}",
            }
        if callable(fixture):
            try:
                return True, fixture(dict(ctx))
            except Exception as e:
                return True, {
                    "error": True,
                    "status_code": 500,
                    "body": f"Mock fixture error: {e}",
                }
        try:
            return True, _json.loads(_json.dumps(fixture))
        except Exception:
            return True, fixture

    def _emit_audit(self, entry: dict[str, Any]) -> None:
        if not self._audit_log:
            return
        try:
            if callable(self._audit_log):
                self._audit_log(dict(entry))
            else:
                print(_json.dumps(entry, sort_keys=True, default=str), file=sys.stderr, flush=True)
        except Exception:
            pass

    def _record_call(self, entry: dict[str, Any]) -> None:
        if not self._record_calls:
            return
        with self._call_log_lock:
            self._call_log.append(dict(entry))

    def snapshot(self) -> dict[str, Any]:
        with self._call_log_lock:
            calls = list(self._call_log)
        return {
            "version": 1,
            "mode": self._mode,
            "package_version": self._package_version(),
            "tools": self.list_tools(),
            "calls": calls,
        }

    def clear_call_log(self) -> None:
        with self._call_log_lock:
            self._call_log.clear()

    def _clear_route_tools(self) -> None:
        """Remove route-derived tools; keep tools registered manually via @mcp.tool."""
        if not self._route_tool_names:
            self._registered_keys.clear()
            return
        tm = self._tool_manager
        tools = getattr(tm, "_tools", None) if tm is not None else None
        remove_tool = getattr(tm, "remove_tool", None) if tm is not None else None
        for tool_name in list(self._route_tool_names):
            if isinstance(tools, dict):
                tools.pop(tool_name, None)
            elif callable(remove_tool):
                try:
                    remove_tool(tool_name)
                except Exception:
                    pass
            self._registered_names.discard(tool_name)
            self._tool_invokers.pop(tool_name, None)
        self._route_tool_names.clear()
        self._registered_keys.clear()
        for name in list(self._tool_meta):
            if self._tool_meta[name].get("source") == "route":
                del self._tool_meta[name]

    def discover(self) -> None:
        """(Re)discover routes and register tools. Idempotent/safe to call repeatedly."""
        self._discover_routes()
        self._discovered = True

    def _ensure_discovered(self) -> None:
        if self._discovered or not self._auto_discover or self.app is None:
            return
        self._discover_routes()
        self._discovered = True

    def _route_allowed(self, rule: Any) -> bool:
        endpoint = rule.endpoint
        if (
            endpoint == "static"
            or endpoint.endswith(".static")
            or rule.build_only
            or rule.alias
            or rule.redirect_to is not None
            or rule.websocket
        ):
            return False
        if any(name.startswith("_") for name in rule.arguments):
            # FastMCP rejects private parameters during registration.
            return False

        def matches(pattern: str) -> bool:
            # Match Flask's registered names, before MCP tool name sanitization.
            return fnmatch.fnmatchcase(endpoint, pattern) or fnmatch.fnmatchcase(
                rule.rule, pattern
            )

        if any(matches(p) for p in self._exclude):
            return False
        if self._include is not None:
            return any(matches(p) for p in self._include)
        return bool(self._expose_all)

    def _discover_routes(self) -> None:
        if self.app is None:
            raise RuntimeError("FlaskMCP.init_app(app) must be called before discover()/run()")
        rules = [rule for rule in self.app.url_map.iter_rules() if rule.endpoint != "static"]
        if not rules:
            return
        if self._include is None and not self._expose_all:
            raise ValueError(
                "Refusing to auto-expose routes without an allowlist. "
                "Pass include=[...] (recommended) or expose_all=True to expose routes intentionally."
            )
        for rule in rules:
            if not self._route_allowed(rule):
                continue
            view = self.app.view_functions.get(rule.endpoint)
            if view is None:
                continue
            self._register_route_tools(rule, view)

    def _register_route_tools(self, rule: Any, view: Any) -> None:
        methods = sorted((rule.methods or set()) - {"HEAD", "OPTIONS"})
        if self._read_only:
            methods = [m for m in methods if m in ("GET",)]
        for method in methods:
            self._register_route_tool(rule, view, method)

    def _register_route_tool(self, rule: Any, view: Any, method: str) -> None:
        assert self.app is not None
        app = self.app
        rule_str: str = rule.rule
        arg_names = sorted(rule.arguments - (rule.defaults or {}).keys())
        needs_body = method in ("POST", "PUT", "PATCH", "DELETE")

        key = (rule.endpoint, method.upper(), rule_str)
        if key in self._registered_keys:
            return  # idempotent

        # name: single-method routes keep endpoint name for compat; multi-method get suffix
        methods = sorted((rule.methods or set()) - {"HEAD", "OPTIONS"})

        if self._namespace_blueprints:
            # Use the full endpoint name (e.g. "users.get_user", "admin.wipe") as namespace
            # Dots are preserved as namespace separators; method suffix appended for multi-method
            if len(methods) == 1:
                base_name = rule.endpoint
            else:
                base_name = f"{rule.endpoint}_{method.lower()}"
        else:
            base_name = _sanitize_name(rule.endpoint) if len(methods) == 1 else _sanitize_name(method.lower(), rule.endpoint)

        tool_name = base_name
        if tool_name in self._registered_names:
            if self._namespace_blueprints:
                # for namespaced, disambiguate with method then numeric suffix
                tool_name = f"{rule.endpoint}_{method.lower()}"
            else:
                tool_name = _sanitize_name(method.lower(), rule.endpoint)
        if tool_name in self._registered_names:
            i = 2
            base = tool_name
            while tool_name in self._registered_names:
                tool_name = f"{base}_{i}"
                i += 1

        params: list[inspect.Parameter] = [
            inspect.Parameter(
                a,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                annotation=_arg_type(rule, a),
            )
            for a in arg_names
        ]

        view_query_params, view_body_param = _view_param_schema(
            view, list(rule.arguments)
        )
        provider_used, provider_body = ("type-hint", None)
        if needs_body:
            provider_used, provider_body = _provider_body(
                view, arg_names, self._schema_provider
            )
            # Flask-Smorest injects the decoded JSON as a positional argument.
            if (
                provider_used == "smorest"
                and view_body_param is None
                and getattr(view, "_apidoc", None)
            ):
                view_query_params = view_query_params[1:]
        hints = {}
        if provider_used == "type-hint" and self._schema_provider in (
            "auto",
            "docstring",
        ):
            hints = DocstringSchemaProvider().hints(view)
            if hints:
                provider_used = "docstring"

        for p in view_query_params:
            ann = _safe_annotation(p.annotation, view)
            if ann is Any:
                ann = hints.get(p.name, Any)
            params.append(
                p.replace(kind=inspect.Parameter.KEYWORD_ONLY, annotation=ann)
            )

        # Path variables take precedence over optional transport parameters.
        def add_optional(name: str, annotation: Any) -> None:
            if name not in arg_names:
                params.append(
                    inspect.Parameter(
                        name,
                        inspect.Parameter.KEYWORD_ONLY,
                        annotation=annotation,
                        default=None,
                    )
                )

        add_optional("query", dict)
        body_fields: set[str] = set()
        if needs_body:
            body_annotation = Any
            if view_body_param is not None:
                body_annotation = _safe_annotation(view_body_param.annotation, view)
                if body_annotation is Any:
                    body_annotation = hints.get(view_body_param.name, Any)
            if provider_body is not None and "body" not in arg_names:
                body_annotation = Annotated[Any, WithJsonSchema(provider_body)]
                # Preserve existing top-level provider fields as callable shortcuts.
                reserved = {p.name for p in params} | {
                    "body",
                    "form",
                    "data",
                    "headers",
                    "branch",
                }
                for field, schema in provider_body.get("properties", {}).items():
                    if (
                        field.isascii()
                        and field.isidentifier()
                        and not keyword.iskeyword(field)
                        and not field.startswith("_")
                        and field not in reserved
                        and isinstance(schema, dict)
                    ):
                        add_optional(field, Annotated[Any, WithJsonSchema(schema)])
                        body_fields.add(field)
            add_optional("body", body_annotation)
            add_optional("form", dict)
            add_optional("data", Any)
        add_optional("headers", dict)
        output_schema = _response_schema(view)

        _init_otel()

        def _make_call(m: str, tool_name_for_ctx: str):
            def run(
                path_kwargs: dict[str, Any],
                query: dict[str, Any] | None,
                body: Any,
                form: dict[str, Any] | None = None,
                headers: dict[str, str] | None = None,
                data: Any = None,
                branch: Branch | None = None,
            ) -> Any:
                t0 = time.monotonic()
                path = _build_path(app, rule, m, path_kwargs) if arg_names else rule_str
                qs = query or {}

                if branch is not None and branch.state not in ("active", "rewound"):
                    raise RuntimeError(
                        f"Branch {branch.id!r} is {branch.state}; calls require an active branch"
                    )

                # Start OpenTelemetry span for this tool call
                span_attributes: dict[str, Any] = {
                    "flask-mcp.tool": tool_name_for_ctx,
                    "flask-mcp.endpoint": rule.endpoint,
                    "flask-mcp.method": m,
                    "flask-mcp.rule": rule_str,
                }
                span = _start_otel_span(f"flask-mcp.tool.{tool_name_for_ctx}", span_attributes)
                otel_span = _otel_span_wrapper(span)

                # Headers are available in ctx for auth hooks to use.
                # Users can map them to Flask's g object in their authorize hook if desired.
                # Example:
                #   @mcp.authorize
                #   def authorize(ctx):
                #       g.mcp_agent = ctx.get("headers", {}).get("X-Agent-Id")
                #       return True

                ctx = {
                    "tool": tool_name_for_ctx,
                    "method": m,
                    "endpoint": rule.endpoint,
                    "rule": rule_str,
                    "path": path,
                    "query": qs,
                    "has_body": body is not None,
                    "body": body,
                    "form": form,
                    "data": data,
                    "headers": headers,
                }

                def finish(out: Any, *, status_code: int | None = None, error: bool = False, source: str = "live",
                           policy_applied: bool = False) -> Any:
                    out, tokens, budget_rejected = self._apply_response_guards(
                        out, tool_name_for_ctx, error=error, source=source, apply_data=not policy_applied
                    )
                    if budget_rejected:
                        status_code = 413
                        error = True
                    if status_code is None:
                        status_code = int(out.get("status_code", 200)) if isinstance(out, dict) else 200
                    duration_ms = round((time.monotonic() - t0) * 1000, 3)
                    entry = {
                        "tool": tool_name_for_ctx,
                        "method": m,
                        "endpoint": rule.endpoint,
                        "path": path,
                        "status_code": status_code,
                        "duration_ms": duration_ms,
                        "tokens": tokens,
                        "source": source,
                        "error": bool(error),
                        "call": {
                            "path_kwargs": dict(path_kwargs),
                            "query": dict(qs) if isinstance(qs, dict) else qs,
                            "body": body,
                            "form": dict(form) if isinstance(form, dict) else form,
                            "data": data,
                            "headers": dict(headers) if isinstance(headers, dict) else headers,
                        },
                    }
                    otel_span.set_attribute("flask-mcp.duration_ms", duration_ms)
                    otel_span.set_attribute("flask-mcp.response.tokens", tokens)
                    if error:
                        otel_span.set_attribute("flask-mcp.error", True)
                    self._record_call(entry)
                    self._emit_audit(entry)
                    otel_span.end()
                    return out

                policy_error = self._evaluate_policies(ctx)
                if policy_error is not None:
                    return finish(policy_error, status_code=403, error=True)

                # Rate limit (simple per-process per-minute window, or custom limiter).
                if self._rate_limiter is not None:
                    if not _hook_approved(self._rate_limiter, ctx, otel_span, "rate_limiter"):
                        return finish({"error": True, "status_code": 429, "body": "Rate limit exceeded"}, status_code=429, error=True)
                elif self._rate_limit_per_minute is not None:
                    limit = max(1, int(self._rate_limit_per_minute))
                    with self._rate_lock:
                        now = time.monotonic()
                        if self._rate_limit_scope == "tool":
                            start, count = self._rate_tool_windows.get(tool_name_for_ctx, (now, 0))
                            if now - start >= 60:
                                start, count = now, 0
                            count += 1
                            self._rate_tool_windows[tool_name_for_ctx] = (start, count)
                            over = count > limit
                        else:
                            if now - self._rate_window_start >= 60:
                                self._rate_window_start = now
                                self._rate_count = 0
                            self._rate_count += 1
                            over = self._rate_count > limit
                    if over:
                        otel_span.set_attribute("flask-mcp.rate_limiter.blocked", True)
                        return finish({"error": True, "status_code": 429, "body": "Rate limit exceeded"}, status_code=429, error=True)

                # Authorization hook.
                if self._authorize is not None:
                    if not _hook_approved(self._authorize, ctx, otel_span, "authorize"):
                        return finish({"error": True, "status_code": 403, "body": "Not authorized"}, status_code=403, error=True)

                # Confirmation gate for mutating methods.
                if m in ("POST", "PUT", "PATCH", "DELETE"):
                    if self._confirm_mutations is not None:
                        if not _hook_approved(self._confirm_mutations, ctx, otel_span, "confirm_mutations"):
                            return finish({"error": True, "status_code": 400, "body": "Mutation not confirmed"}, status_code=400, error=True)
                    elif self._require_mutation_confirmation:
                        otel_span.set_attribute("flask-mcp.mutation_confirmation.required", True)
                        return finish({"error": True, "status_code": 400, "body": "Mutation confirmation required"}, status_code=400, error=True)

                if self._mode == "mock":
                    handled, mocked = self._mock_result(ctx)
                    if handled:
                        status = int(mocked.get("status_code", 200)) if isinstance(mocked, dict) else 200
                        failed = bool(isinstance(mocked, dict) and mocked.get("error"))
                        return finish(_json_safe(mocked), status_code=status, error=failed, source="mock")

                req_kwargs: dict[str, Any] = {"method": m, "query_string": qs}
                if body is not None:
                    req_kwargs["json"] = body
                elif form is not None:
                    req_kwargs["data"] = form
                elif data is not None:
                    req_kwargs["data"] = data
                if headers is not None:
                    req_kwargs["headers"] = headers
                lock = (
                    branch._lock
                    if branch is not None
                    else self._client_lock
                )
                client = (
                    branch._client
                    if branch is not None
                    else (self._client or app.test_client())
                )
                managed_ctx = app.app_context()
                context_pushed = False
                try:
                    with lock:
                        managed_ctx.push()
                        context_pushed = True
                        try:
                            # Restore persistent Flask g state.
                            if branch is not None:
                                _restore_branch_g(branch._g_snapshot)
                            else:
                                _restore_branch_g(self._trunk_g_snapshot)

                            resp = client.open(path, **req_kwargs)

                            raw = resp.get_data()
                            status_code = resp.status_code
                            mimetype = resp.mimetype
                            content_type = resp.content_type or ""

                        finally:
                            try:
                                # Save Flask g state after request.
                                captured = _current_g_dict(app)

                                if captured is not None:
                                    if branch is not None:
                                        branch._g_snapshot = captured
                                    else:
                                        self._trunk_g_snapshot = captured

                            finally:
                                if context_pushed:
                                    managed_ctx.pop()
                                    context_pushed = False

                except RuntimeError as e:
                    msg = str(e)

                    if "async" in msg.lower():
                        otel_span.set_attribute(
                            "flask-mcp.async.error", msg
                        )

                        return finish({
                            "error": True,
                            "status_code": 500,
                            "body": (
                                "Async Flask view requires Flask async support. "
                                "Install with: pip install flask[async] "
                                "(provides asgiref). Original: " + msg
                            ),
                        }, status_code=500, error=True)

                    return finish({
                        "error": True,
                        "status_code": 500,
                        "body": msg,
                    }, status_code=500, error=True)

                except Exception as e:
                    otel_span.set_attribute(
                        "flask-mcp.execution.error", str(e)
                    )

                    return finish({
                        "error": True,
                        "status_code": 500,
                        "body": f"Tool execution error: {e}",
                    }, status_code=500, error=True)


                # Record response status on span
                otel_span.set_attribute("flask-mcp.status_code", status_code)

                # Apply data-level policies before byte capping so a secret
                # straddling the cap cannot survive as a partial fragment.
                if self._data_policies or self._data_policy or tool_name_for_ctx in self._data_policy_per_tool:
                    is_json_early = mimetype == "application/json" or content_type.startswith("application/json")
                    try:
                        text_early = raw.decode("utf-8", errors="replace")
                        early = _json.loads(text_early) if is_json_early else text_early
                        transformed, policy_report = self._apply_data_policies(early, tool_name_for_ctx)
                        if any(policy_report.values()) and isinstance(transformed, dict):
                            transformed = dict(transformed)
                            transformed["policy"] = policy_report
                        if is_json_early:
                            raw = _json.dumps(_json_safe(transformed), ensure_ascii=False).encode("utf-8")
                        elif isinstance(transformed, str):
                            raw = transformed.encode("utf-8", errors="replace")
                    except Exception:
                        pass

                # Cap response size to protect agent context/memory.
                truncated = False
                if len(raw) > self._max_response_bytes:
                    raw = raw[: self._max_response_bytes]
                    truncated = True

                # Prefer JSON when possible.
                parsed: Any
                is_json = mimetype == "application/json" or content_type.startswith("application/json")
                text = raw.decode("utf-8", errors="replace")
                if is_json and not truncated:
                    try:
                        parsed = _json.loads(text)
                    except Exception:
                        parsed = text
                else:
                    parsed = text
                    if truncated:
                        parsed = text + "\n...[truncated]"

                if status_code >= 400:
                    out = {
                        "error": True,
                        "status_code": status_code,
                        "body": _json_safe(parsed),
                    }
                    if truncated:
                        out["truncated"] = True
                    return finish(out, status_code=status_code, error=True, policy_applied=True)

                # For successful responses, return parsed body directly (back-compat).
                # If non-200 2xx or truncated, return structured so info is not lost.
                if status_code != 200 or truncated:
                    out = {"status_code": status_code, "body": _json_safe(parsed)}
                    if truncated:
                        out["truncated"] = True
                    return finish(out, status_code=status_code, policy_applied=True)
                return finish(_json_safe(parsed), status_code=200, policy_applied=True)

            return run

        runner = _make_call(method, tool_name)

        view_query_names = [p.name for p in view_query_params]

        def _prepare_call(kwargs: dict[str, Any]) -> tuple[Any, ...]:
            path_kwargs = {k: kwargs[k] for k in arg_names if k in kwargs}

            def transport(name: str) -> Any:
                return kwargs.get(name) if name not in arg_names else None

            query = transport("query")
            extra_query = {
                k: kwargs[k] for k in view_query_names if kwargs.get(k) is not None
            }
            if extra_query:
                if isinstance(query, dict):
                    extra_query.update(query)
                query = extra_query
            body = transport("body") if needs_body else None
            form = transport("form") if needs_body else None
            data = transport("data") if needs_body else None
            headers = transport("headers")
            flat = {k: kwargs[k] for k in body_fields if kwargs.get(k) is not None}
            if flat:
                if body is not None or form is not None or data is not None:
                    raise ValueError(
                        "Pass provider fields or an explicit payload, not both"
                    )
                body = flat
            if body is not None:
                body = _JSON_BODY.dump_python(body, mode="json", by_alias=True)
            return path_kwargs, query, body, form, headers, data

        async def _tool(**kwargs: Any) -> Any:
            branch = None
            if "branch" in kwargs and "branch" not in arg_names and "branch" not in view_query_names:
                branch = self._resolve_branch(kwargs.pop("branch"))
            path_kwargs, query, body, form, headers, data = _prepare_call(kwargs)
            return await asyncio.to_thread(runner, path_kwargs, query, body, form, headers, data, branch)

        _tool.__signature__ = inspect.Signature(params)  # type: ignore[attr-defined]
        _tool.__name__ = _sanitize_name(rule.endpoint)
        _tool.__doc__ = (inspect.getdoc(view) or f"{method} {rule_str}").strip()
        description = _tool.__doc__

        self._tool_invokers[tool_name] = {"prepare": _prepare_call, "runner": runner}

        # Register; FastMCP forbids duplicate names. We made name unique above.
        self.mcp.add_tool(_tool, name=tool_name, description=description)
        self._registered_names.add(tool_name)
        self._route_tool_names.add(tool_name)
        self._registered_keys.add(key)
        self._tool_meta[tool_name] = {
            "name": tool_name,
            "source": "route",
            "endpoint": rule.endpoint,
            "method": method.upper(),
            "rule": rule_str,
            "description": description,
            "parameters": {p.name: _annotation_name(p.annotation) for p in params},
            "output_schema": output_schema,
            "schema_provider": provider_used,
        }
        if tool_name in self._contracts:
            self._tool_meta[tool_name]["contract"] = dict(self._contracts[tool_name])

    def tool(self, fn: Any = None, *, name: str | None = None, description: str | None = None, contract: dict[str, Any] | None = None):
        def decorator(func: Any) -> Any:
            tool_name = _sanitize_name(name or func.__name__)
            if tool_name in self._registered_names:
                raise ValueError(f"Tool name already registered: {tool_name}")
            desc = description or func.__doc__
            self.mcp.add_tool(func, name=tool_name, description=desc)
            self._registered_names.add(tool_name)
            self._tool_meta[tool_name] = {
                "name": tool_name,
                "source": "manual",
                "endpoint": None,
                "method": None,
                "rule": None,
                "description": (desc or "").strip(),
                "parameters": {
                    p.name: _annotation_name(p.annotation)
                    for p in inspect.signature(func).parameters.values()
                },
            }
            if contract is not None:
                self._tool_meta[tool_name]["contract"] = dict(contract)
            return func

        return decorator(fn) if fn is not None else decorator

    def list_tools(self) -> list[dict[str, Any]]:
        self._ensure_discovered()
        out: list[dict[str, Any]] = []
        tm = self._tool_manager
        tools = getattr(tm, "_tools", None)
        if isinstance(tools, dict):
            items = list(tools.items())
        else:
            items = []
        for name, tool in sorted(items, key=lambda x: x[0]):
            meta = dict(self._tool_meta.get(name, {}))
            if meta.get("output_schema") is not None:
                meta["output_schema"] = copy.deepcopy(meta["output_schema"])
            meta.setdefault("name", name)
            meta.setdefault("description", getattr(tool, "description", None))
            schema = getattr(tool, "parameters", None)
            if not isinstance(schema, dict):
                schema = getattr(tool, "inputSchema", None)
            if not isinstance(schema, dict):
                fn = getattr(tool, "fn", getattr(tool, "func", None))
                schema_fn = getattr(fn, "__input_schema__", None)
                if isinstance(schema_fn, dict):
                    schema = schema_fn
            if isinstance(schema, dict) and meta.get("input_schema") is None:
                meta["input_schema"] = copy.deepcopy(schema)
            out.append(meta)
        return out


    def openapi(self, *, title: str = "flask-mcp-native", version: str | None = None) -> dict[str, Any]:
        """Generate a minimal OpenAPI 3 description from discovered route tools."""
        self._ensure_discovered()
        paths: dict[str, dict[str, Any]] = {}
        for meta in self.list_tools():
            method = meta.get("method")
            rule = meta.get("rule")
            if not method or not rule:
                continue
            path = re.sub(r"<(?:[^:<>]+:)?([^<>]+)>", r"{\1}", str(rule))
            path_vars = set(re.findall(r"\{([^}]+)\}", path))
            parameters: list[dict[str, Any]] = []
            for arg_name, annotation in (meta.get("parameters") or {}).items():
                type_name = str(annotation)
                schema_type = "integer" if "int" in type_name else ("number" if "float" in type_name else ("boolean" if "bool" in type_name else "string"))
                if arg_name in path_vars:
                    parameters.append({"name": arg_name, "in": "path", "required": True, "schema": {"type": schema_type}})
                else:
                    parameters.append({"name": arg_name, "in": "query", "required": False, "schema": {"type": schema_type}})
            operation: dict[str, Any] = {
                "operationId": meta.get("name"),
                "summary": meta.get("description") or meta.get("name"),
                "parameters": parameters,
                "responses": {"200": {"description": "Successful response"}},
            }
            contract = meta.get("contract")
            if contract:
                operation["x-contract"] = contract
            input_schema = meta.get("input_schema")
            body_props = input_schema.get("properties", {}) if isinstance(input_schema, dict) else {}
            if method.upper() in {"POST", "PUT", "PATCH"} and body_props:
                operation["requestBody"] = {
                    "required": bool(input_schema.get("required")),
                    "content": {"application/json": {"schema": input_schema}},
                }
            paths.setdefault(path, {})[method.lower()] = operation
        return {
            "openapi": "3.0.3",
            "info": {"title": title, "version": version or self._package_version()},
            "paths": paths,
        }

    async def replay(self, index: int = -1, *, overrides: dict[str, Any] | None = None) -> Any:
        """Replay a recorded tool call by index."""
        with self._call_log_lock:
            if not self._call_log:
                raise RuntimeError("No recorded calls; pass record_calls=True")
            entry = dict(self._call_log[index])
        call = dict(entry.get("call") or {})
        kwargs: dict[str, Any] = dict(call.get("path_kwargs") or {})
        for key in ("query", "body", "form", "data", "headers"):
            if call.get(key) is not None:
                kwargs[key] = call[key]
        if overrides:
            kwargs.update(overrides)
        tool_name = entry.get("tool")
        tool = getattr(self._tool_manager, "_tools", {}).get(tool_name)
        if tool is None:
            raise RuntimeError(f"Recorded tool no longer registered: {tool_name}")
        fn = getattr(tool, "fn", getattr(tool, "func", None))
        if fn is None:
            raise RuntimeError(f"Recorded tool has no callable: {tool_name}")
        if inspect.iscoroutinefunction(fn):
            return await fn(**kwargs)
        return await asyncio.to_thread(fn, **kwargs)

    def compose(self, name: str, steps: list[dict[str, Any]], *, description: str | None = None, rollback: list[Any] | None = None):
        """Register a composite tool that runs steps with dry_run/rollback support."""
        if not steps:
            raise ValueError("compose() requires at least one step")

        async def composed(**kwargs: Any) -> Any:
            dry_run = bool(kwargs.get("dry_run", False))
            overrides = {k: v for k, v in kwargs.items() if k != "dry_run"}
            executed: list[dict[str, Any]] = []
            try:
                for index, step in enumerate(steps):
                    if not isinstance(step, dict) or "tool" not in step:
                        raise ValueError(f"Invalid step {index}: expected dict with 'tool'")
                    tool_name = str(step["tool"])
                    args = dict(step.get("args") or {})
                    args.update(overrides)
                    if dry_run:
                        executed.append({"tool": tool_name, "args": args, "dry_run": True})
                        continue
                    tool = getattr(self._tool_manager, "_tools", {}).get(tool_name)
                    if tool is None:
                        raise RuntimeError(f"Unknown tool in composite step: {tool_name}")
                    fn = getattr(tool, "fn", getattr(tool, "func", None))
                    if fn is None:
                        raise RuntimeError(f"Tool has no callable: {tool_name}")
                    result = await fn(**args) if inspect.iscoroutinefunction(fn) else await asyncio.to_thread(fn, **args)
                    executed.append({"tool": tool_name, "result": result})
                return {"ok": True, "dry_run": dry_run, "steps": executed}
            except Exception as e:
                for handler in rollback or []:
                    try:
                        result = handler(executed) if not inspect.iscoroutinefunction(handler) else await handler(executed)
                        if inspect.isawaitable(result):
                            await result
                    except Exception:
                        pass
                return {"error": True, "status_code": 500, "body": f"Composite tool failed: {e}", "steps": executed}

        composed.__signature__ = inspect.Signature(  # type: ignore[attr-defined]
            [inspect.Parameter("dry_run", inspect.Parameter.KEYWORD_ONLY, annotation=bool, default=False),
             inspect.Parameter("kwargs", inspect.Parameter.VAR_KEYWORD, annotation=Any)]
        )
        return self.tool(composed, name=name, description=description, contract={"composite": True, "steps": steps})

    # -- Agent sandbox branching -----------------------------------------------

    def branch(self, name: str | None = None, *, parent: str | Branch | None = None) -> Branch:
        """Fork a copy-on-write sandbox branch off trunk (or another branch).

        ``name`` is optional and auto-generated when omitted; when given it is
        also used as the branch id. Cookies are deep-copied from trunk's test
        client (Flask's default session is that cookie dict), g is snapshotted
        best-effort, and ``state_adapter.snapshot()`` runs once per fork.
        """
        if not self._branchable:
            raise RuntimeError(
                "Branching is disabled; construct FlaskMCP(..., branchable=True) to enable it."
            )
        if self.app is None:
            raise RuntimeError("FlaskMCP.init_app(app) must be called before branch().")

        if name is not None:
            branch_id = str(name)
            if branch_id in self._branches:
                raise ValueError(f"Branch already exists: {branch_id}")
        else:
            branch_id = str(uuid.uuid4())

        parent_id: str | None = None
        if parent is not None:
            parent_branch = self._resolve_branch(parent)
            parent_id = parent_branch.id
            with parent_branch._lock:
                cookies = copy.deepcopy(parent_branch._client._cookies)
                g_snapshot = dict(parent_branch._g_snapshot)
        else:
            with self._client_lock:
                cookies = copy.deepcopy(self._client._cookies)
                g_snapshot = dict(self._trunk_g_snapshot)

        display_name = str(name) if name is not None else f"branch-{branch_id.split('-')[0]}"
        branch = Branch(
            id=branch_id,
            name=display_name,
            created_at=datetime.now(timezone.utc),
            parent=parent_id,
        )
        client = self.app.test_client()
        # Werkzeug stores cookies in Client._cookies (deep-copyable dataclass
        # values). Flask's default session is the signed session cookie in this
        # dict - there is no separate session store to fork.
        client._cookies = cookies
        branch._client = client
        branch._cookie_snapshot = copy.deepcopy(cookies)
        branch._g_fork = dict(g_snapshot)
        branch._g_snapshot = dict(g_snapshot)
        branch._state_snapshot = self.state_adapter.snapshot()
        self._branches[branch.id] = branch
        return branch

    def _resolve_branch(self, ref: str | Branch) -> Branch:
        if not self._branchable:
            raise RuntimeError(
                "Branching is disabled; construct FlaskMCP(..., branchable=True) to enable it."
            )
        if isinstance(ref, Branch):
            branch = self._branches.get(ref.id)
            if branch is not ref:
                raise ValueError(f"Unknown branch: {ref.id!r}")
            return branch
        if isinstance(ref, str):
            branch = self._branches.get(ref)
            if branch is not None:
                return branch
            for candidate in self._branches.values():
                if candidate.name == ref:
                    return candidate
            raise ValueError(f"Unknown branch: {ref!r}")
        raise ValueError(f"Invalid branch reference: {ref!r}")

    def _resolve_tool_name(self, tool_name: str) -> str:
        tools = getattr(self._tool_manager, "_tools", None) or {}
        if tool_name in tools:
            return tool_name
        for name, meta in self._tool_meta.items():
            if meta.get("source") == "route" and meta.get("endpoint") == tool_name:
                return name
        sanitized = _sanitize_name(tool_name)
        if sanitized in tools:
            return sanitized
        raise ValueError(f"Unknown tool: {tool_name}")

    def call(self, tool_name: str, **kwargs: Any) -> Any:
        """Synchronously invoke a registered tool and return its result directly.

        ``branch`` is a reserved kwarg (branch id, name or Branch object)
        selecting the sandbox branch; every other kwarg is passed through to
        the tool as before. Unlike the MCP-registered async tool wrappers,
        ``call`` never returns a coroutine.
        """
        self._ensure_discovered()
        branch_ref = kwargs.pop("branch", None)
        branch = self._resolve_branch(branch_ref) if branch_ref is not None else None
        resolved = self._resolve_tool_name(tool_name)
        invoker = self._tool_invokers.get(resolved)
        if invoker is not None:
            prepared = invoker["prepare"](kwargs)
            return invoker["runner"](*prepared, branch)
        tool = getattr(self._tool_manager, "_tools", {}).get(resolved)
        if tool is None:
            raise ValueError(f"Unknown tool: {tool_name}")
        fn = getattr(tool, "fn", getattr(tool, "func", None))
        if fn is None:
            raise ValueError(f"Tool has no callable: {tool_name}")
        if branch is not None:
            raise ValueError(
                f"Tool {tool_name!r} is not branchable; only route-derived tools run on branches"
            )
        out, _, _ = self._apply_response_guards(_await_sync(fn(**kwargs)), resolved)
        return out

    def record_side_effect(self, event: dict[str, Any]) -> None:
        """Explicitly record an external side effect on the active interceptor.

        The library cannot intercept arbitrary Stripe/S3/webhook/smtplib calls;
        only events recorded here (or directly via
        ``side_effect_interceptor.record``) are tracked and replayed.
        """
        if not isinstance(event, dict):
            raise TypeError("record_side_effect() requires a dict event")
        self.side_effect_interceptor.record(dict(event))

    def _adapter_changes(self) -> dict[str, Any]:
        changes = getattr(self.state_adapter, "changes", None)
        if not callable(changes):
            return {}
        try:
            result = changes()
        except Exception:
            return {}
        return dict(result) if isinstance(result, dict) else {}

    def _pending_side_effects(self) -> list[dict[str, Any]]:
        try:
            recorded = list(self.side_effect_interceptor.events())
        except Exception:
            return []
        start = self._events_consumed
        if start > len(recorded):
            start = 0
        return [dict(event) for event in recorded[start:]]

    def _compute_diff(self, branch: Branch) -> BranchDiff:
        cookies_now = branch._client._cookies
        cookies_fork = branch._cookie_snapshot
        cookies_created = [key for key in cookies_now if key not in cookies_fork]
        cookies_deleted = [key for key in cookies_fork if key not in cookies_now]
        cookies_updated = [
            key
            for key in cookies_now
            if key in cookies_fork and not _same_value(cookies_now[key], cookies_fork[key])
        ]

        g_now = branch._g_snapshot
        g_fork = branch._g_fork
        g_created = [key for key in g_now if key not in g_fork]
        g_deleted = [key for key in g_fork if key not in g_now]
        g_updated = [
            key for key in g_now if key in g_fork and not _same_value(g_now[key], g_fork[key])
        ]

        adapter_changes = self._adapter_changes()
        events = self._pending_side_effects()

        cookies_changed = bool(cookies_created or cookies_updated or cookies_deleted)
        g_changed = bool(g_created or g_updated or g_deleted)
        changed = cookies_changed or g_changed or bool(adapter_changes) or bool(events)

        if not changed:
            risk = "none"
        elif events:
            risk = "high"
        elif adapter_changes:
            risk = "medium"
        else:
            risk = "low"

        mutations: dict[str, Any] = {
            "cookies_created": cookies_created,
            "cookies_updated": cookies_updated,
            "cookies_deleted": cookies_deleted,
            "g_created": g_created,
            "g_updated": g_updated,
            "g_deleted": g_deleted,
            "adapter_changes": dict(adapter_changes),
            "interceptor_events": [dict(event) for event in events],
            "cookies_changed": cookies_changed,
            "g_changed": g_changed,
            "changed": changed,
        }
        return BranchDiff(
            branch_id=branch.id,
            name=branch.name,
            mutations=mutations,
            risk=risk,
            reversible=not events,
            simulated_side_effects=[dict(event) for event in events],
        )
    def diff(self, branch: str | Branch) -> BranchDiff:
        """Return an immutable BranchDiff of what committing this branch would change."""
        target = self._resolve_branch(branch)
        with target._lock:
            return self._compute_diff(target)




    def commit(self, branch: str | Branch) -> None:
        """Apply a branch to trunk and record the successful commit."""
        target = self._resolve_branch(branch)
        if target.state == "committed":
            return
        if target.state == "closed":
            raise RuntimeError(f"Branch {target.id!r} is closed")
        with target._lock:
            diff = self._compute_diff(target)
        ctx: dict[str, Any] = {
            "branch": target.id,
            "branch_id": target.id,
            "branch_name": target.name,
            "name": target.name,
            "parent": target.parent,
            "state": target.state,
        }

        if self._commit_authorize is not None:
            try:
                allowed = bool(self._commit_authorize(ctx, diff))
            except CommitDeniedError:
                raise
            except Exception as exc:
                raise CommitDeniedError(
                    f"commit_authorize failed: {exc}"
                ) from exc

            if not allowed:
                raise CommitDeniedError(
                    f"Commit denied for branch {target.id!r}"
                )

        with self._client_lock:
            with target._lock:
                saved_trunk_cookies = copy.deepcopy(
                    self._client._cookies
                )
                saved_adapter_state = copy.deepcopy(
                    self.state_adapter.snapshot()
                )
                saved_trunk_g = copy.deepcopy(
                    self._trunk_g_snapshot
                )

                try:
                    self._client._cookies = copy.deepcopy(
                        target._client._cookies
                    )

                    self._trunk_g_snapshot = copy.deepcopy(
                        target._g_snapshot
                    )

                    self.state_adapter.apply(target._state_snapshot)

                    events = self._pending_side_effects()
                    if events:
                        self.side_effect_interceptor.replay(events)
                        self._events_consumed += len(events)

                except Exception as exc:
                    self._client._cookies = saved_trunk_cookies
                    self._trunk_g_snapshot = saved_trunk_g

                    try:
                        self.state_adapter.restore(saved_adapter_state)
                    except Exception as rollback_exc:
                        raise CommitDeniedError(
                            f"Commit failed: {exc}; adapter rollback failed: "
                            f"{rollback_exc}"
                        ) from exc

                    if isinstance(exc, CommitDeniedError):
                        raise

                    raise CommitDeniedError(
                        f"Commit failed: {exc}"
                    ) from exc

                committed_at = datetime.now(timezone.utc)
                commit_id = str(uuid.uuid4())

                record = CommitRecord(
                    commit_id=commit_id,
                    branch_id=target.id,
                    branch_name=target.name,
                    committed_at=committed_at,
                    expires_at=committed_at + timedelta(
                        days=self._commit_retention_days
                    ),
                    reversible=diff.reversible,
                    diff=diff.to_dict(),
                )

                with self._commit_lock:
                    self._commit_history.append(record)

                    self._commit_snapshots[commit_id] = {
                        # State before commit
                        "before_cookies": saved_trunk_cookies,
                        "before_g": saved_trunk_g,
                        "before_adapter": saved_adapter_state,

                        # State after commit
                        "after_cookies": copy.deepcopy(
                            self._client._cookies
                        ),
                        "after_g": copy.deepcopy(
                            self._trunk_g_snapshot
                        ),
                        "after_adapter": copy.deepcopy(
                            target._state_snapshot
                        ),
                    }

                target.state = "committed"


    def undo_commit(self, commit_id: str | None = None) -> dict[str, Any]:
        """Undo the latest reversible commit if trunk state is unchanged."""
        with self._client_lock:
            with self._commit_lock:
                if not self._commit_history:
                    raise ValueError("No commits available to undo")

                record = self._commit_history[-1]

                if commit_id is not None and commit_id != record.commit_id:
                    raise ValueError(
                        "Only the latest commit can be undone"
                    )

                if record.commit_id in self._undone_commits:
                    raise ValueError(
                        f"Commit {record.commit_id!r} has already been undone"
                    )

                if record.expires_at <= datetime.now(timezone.utc):
                    raise CommitExpiredError(
                        f"Commit {record.commit_id!r} has expired"
                    )

                if not record.reversible:
                    raise CommitDeniedError(
                        "This commit cannot be undone because it contains "
                        "non-reversible changes"
                    )

                snapshot = self._commit_snapshots.get(record.commit_id)

                if snapshot is None:
                    raise CommitExpiredError(
                        f"Snapshot for commit {record.commit_id!r} is unavailable"
                    )

                # Verify trunk still matches the state produced by this commit.
                current_cookies = copy.deepcopy(
                    self._client._cookies
                )
                current_g = copy.deepcopy(
                    self._trunk_g_snapshot
                )
                current_adapter = copy.deepcopy(
                    self.state_adapter.snapshot()
                )

                if current_cookies != snapshot["after_cookies"]:
                    raise CommitDeniedError(
                        "Cannot undo: trunk cookies changed after commit"
                    )

                if current_g != snapshot["after_g"]:
                    raise CommitDeniedError(
                        "Cannot undo: trunk Flask g state changed after commit"
                    )

                if current_adapter != snapshot["after_adapter"]:
                    raise CommitDeniedError(
                        "Cannot undo: adapter state changed after commit"
                    )

                try:
                    self._client._cookies = copy.deepcopy(
                        snapshot["before_cookies"]
                    )

                    self._trunk_g_snapshot = copy.deepcopy(
                        snapshot["before_g"]
                    )

                    self.state_adapter.restore(
                        copy.deepcopy(snapshot["before_adapter"])
                    )

                except Exception as exc:
                    # Attempt to restore the state that existed before undo.
                    self._client._cookies = current_cookies
                    self._trunk_g_snapshot = current_g

                    try:
                        self.state_adapter.restore(current_adapter)
                    except Exception as rollback_exc:
                        raise CommitDeniedError(
                            f"Undo failed: {exc}; rollback also failed: "
                            f"{rollback_exc}"
                        ) from exc

                    raise CommitDeniedError(
                        f"Undo failed: {exc}"
                    ) from exc

                self._undone_commits.add(record.commit_id)
                # If this was a compensating revert commit, allow the original
                # commit to be reverted again after its revert has been undone.
                if record.reverts is not None:
                    self._reverted_commits.discard(record.reverts)

                return {
                    "success": True,
                    "action": "undo",
                    "commit_id": record.commit_id,
                    "branch_id": record.branch_id,
                    "branch_name": record.branch_name,
                    "message": "Commit successfully undone",
                }

    def revert_commit(self, commit_id: str) -> dict[str, Any]:
        """
        Revert a commit by creating a new compensating commit.

        The target commit can only be reverted when trunk still matches
        the exact state produced by that commit. This prevents overwriting
        unrelated changes.
        """
        if not isinstance(commit_id, str) or not commit_id.strip():
            raise ValueError("commit_id must be a non-empty string")

        with self._client_lock:
            with self._commit_lock:

                # 1. Find the original commit.
                record = next(
                    (
                        item for item in self._commit_history
                        if item.commit_id == commit_id
                    ),
                    None,
                )

                if record is None:
                    raise ValueError(
                        f"Commit not found: {commit_id!r}"
                    )

                # 2. Validate commit status.
                if record.expires_at <= datetime.now(timezone.utc):
                    raise CommitExpiredError(
                        f"Commit {commit_id!r} has expired"
                    )

                if commit_id in self._undone_commits:
                    raise ValueError(
                        f"Commit {commit_id!r} has already been undone"
                    )

                if commit_id in self._reverted_commits:
                    raise ValueError(
                        f"Commit {commit_id!r} has already been reverted"
                    )

                if not record.reversible:
                    raise CommitDeniedError(
                        "This commit cannot be reverted because it contains "
                        "non-reversible changes"
                    )

                snapshot = self._commit_snapshots.get(commit_id)

                if snapshot is None:
                    raise CommitExpiredError(
                        f"Snapshot for commit {commit_id!r} is unavailable"
                    )

                # 3. Capture current trunk state.
                current_cookies = copy.deepcopy(
                    self._client._cookies
                )
                current_g = copy.deepcopy(
                    self._trunk_g_snapshot
                )
                current_adapter = copy.deepcopy(
                    self.state_adapter.snapshot()
                )

                # 4. Strict safety check:
                # Revert only if trunk still matches the target commit's
                # exact post-commit state.
                if current_cookies != snapshot["after_cookies"]:
                    raise CommitDeniedError(
                        "Cannot revert: trunk cookies changed after commit"
                    )

                if current_g != snapshot["after_g"]:
                    raise CommitDeniedError(
                        "Cannot revert: trunk Flask g state changed after commit"
                    )

                if current_adapter != snapshot["after_adapter"]:
                    raise CommitDeniedError(
                        "Cannot revert: adapter state changed after commit"
                    )

                # 5. Run the existing authorization hook.
                if self._commit_authorize is not None:
                    try:
                        original_diff = record.diff

                        authorization_diff = BranchDiff(
                            branch_id=record.branch_id,
                            name=record.branch_name,
                            mutations=original_diff.get("mutations", {}),
                            risk=original_diff.get("risk", "medium"),
                            reversible=record.reversible,
                            simulated_side_effects=original_diff.get(
                                "simulated_side_effects", []
                            ),
                        )

                        ctx = {
                            "action": "revert",
                            "commit_id": commit_id,
                            "branch": record.branch_id,
                            "branch_id": record.branch_id,
                            "branch_name": record.branch_name,
                            "name": record.branch_name,
                            "state": "revert",
                        }

                        allowed = bool(
                            self._commit_authorize(
                                ctx,
                                authorization_diff,
                            )
                        )

                    except CommitDeniedError:
                        raise

                    except Exception as exc:
                        raise CommitDeniedError(
                            f"Revert authorization failed: {exc}"
                        ) from exc

                    if not allowed:
                        raise CommitDeniedError(
                            f"Revert denied for commit {commit_id!r}"
                        )

                # 6. Restore the state from before the original commit.
                try:
                    self._client._cookies = copy.deepcopy(
                        snapshot["before_cookies"]
                    )

                    self._trunk_g_snapshot = copy.deepcopy(
                        snapshot["before_g"]
                    )

                    self.state_adapter.restore(
                        copy.deepcopy(snapshot["before_adapter"])
                    )

                except Exception as exc:
                    # Roll back to the state that existed before revert.
                    self._client._cookies = current_cookies
                    self._trunk_g_snapshot = current_g

                    try:
                        self.state_adapter.restore(current_adapter)
                    except Exception as rollback_exc:
                        raise CommitDeniedError(
                            f"Revert failed: {exc}; rollback also failed: "
                            f"{rollback_exc}"
                        ) from exc

                    raise CommitDeniedError(
                        f"Revert failed: {exc}"
                    ) from exc

                # 7. Create a new compensating commit.
                reverted_at = datetime.now(timezone.utc)
                reverted_id = str(uuid.uuid4())

                revert_record = CommitRecord(
                    commit_id=reverted_id,
                    branch_id=record.branch_id,
                    branch_name=f"revert:{record.branch_name}",
                    committed_at=reverted_at,
                    expires_at=reverted_at + timedelta(
                        days=self._commit_retention_days
                    ),
                    reversible=True,
                    diff={
                        "action": "revert",
                        "reverts": record.commit_id,
                        "original_diff": copy.deepcopy(record.diff),
                    },
                    reverts=record.commit_id,
                )

                # Capture the actual state after restoration.
                after_revert_cookies = copy.deepcopy(
                    self._client._cookies
                )
                after_revert_g = copy.deepcopy(
                    self._trunk_g_snapshot
                )
                after_revert_adapter = copy.deepcopy(
                    self.state_adapter.snapshot()
                )

                self._commit_history.append(revert_record)

                self._commit_snapshots[reverted_id] = {
                    # State before the compensating commit.
                    "before_cookies": current_cookies,
                    "before_g": current_g,
                    "before_adapter": current_adapter,

                    # State after the compensating commit.
                    "after_cookies": after_revert_cookies,
                    "after_g": after_revert_g,
                    "after_adapter": after_revert_adapter,
                }

                self._reverted_commits.add(commit_id)

                return {
                    "success": True,
                    "action": "revert",
                    "commit_id": reverted_id,
                    "reverted_commit_id": commit_id,
                    "branch_id": record.branch_id,
                    "branch_name": record.branch_name,
                    "message": "Commit successfully reverted",
                }

    def get_commit_history(self) -> list[dict[str, Any]]:
        """Return commit history, newest first."""
        now = datetime.now(timezone.utc)

        with self._commit_lock:
            self._commit_history = [
                record for record in self._commit_history
                if record.expires_at > now
            ]

            active_ids = {record.commit_id for record in self._commit_history}
            self._commit_snapshots = {
                commit_id: snapshot
                for commit_id, snapshot in self._commit_snapshots.items()
                if commit_id in active_ids
            }

            return [
                record.to_dict()
                for record in reversed(self._commit_history)
            ]


    def get_commit(self, commit_id: str) -> dict[str, Any]:
        """Return a single commit record by ID."""
        with self._commit_lock:
            for record in self._commit_history:
                if record.commit_id == commit_id:
                    if record.expires_at <= datetime.now(timezone.utc):
                        raise CommitExpiredError(
                            f"Commit {commit_id!r} has expired"
                        )
                    return record.to_dict()

        raise ValueError(f"Commit not found: {commit_id!r}")

    def rewind(self, branch: str | Branch) -> None:
        """Restore a branch to its fork state (cookies, g, adapter, side effects).

        Safe no-op when the branch is already rewound or committed; a committed
        branch keeps its changes on trunk.
        """
        target = self._resolve_branch(branch)
        if target.state in ("rewound", "committed", "closed"):
            return
        with target._lock:
            self.state_adapter.restore(target._state_snapshot)
            target._client._cookies = copy.deepcopy(target._cookie_snapshot)
            target._g_snapshot = dict(target._g_fork)
            self.side_effect_interceptor.discard()
            self._events_consumed = 0
            target.state = "rewound"

    def close_branch(self, branch: str | Branch) -> None:
        """Rewind the branch, mark it closed and unregister it (frees memory)."""
        target = self._resolve_branch(branch)
        self.rewind(target)
        target.state = "closed"
        self._branches.pop(target.id, None)

    def describe(self) -> dict[str, Any]:
        self._ensure_discovered()
        return {
            "name": getattr(self.mcp, "name", None),
            "version": self._package_version(),
            "read_only": self._read_only,
            "expose_all": self._expose_all,
            "branchable": self._branchable,
            "include": list(self._include) if self._include is not None else None,
            "exclude": sorted(self._exclude),
            "tools": self.list_tools(),
        }

    def _package_version(self) -> str:
        try:
            from . import __version__

            return __version__
        except Exception:
            return "unknown"

    def run(self, transport: str = "stdio", **kwargs: Any) -> None:
        self._ensure_discovered()
        self.mcp.run(transport=transport, **kwargs)
