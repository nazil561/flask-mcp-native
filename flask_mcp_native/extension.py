from __future__ import annotations

import asyncio
from contextvars import ContextVar
import hashlib
import copy
import fnmatch
import importlib
import inspect
import json as _json
import re
import sys
import threading
import time
import uuid
import warnings
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Protocol, Type, runtime_checkable
from urllib.parse import quote

from flask import Flask

from .auth import AgentIdentity, AuthenticationError
from .telemetry import JSONLTelemetry, siem_event

_REPLAY_CONTEXT: ContextVar[bool] = ContextVar("flask_mcp_replay", default=False)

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

# Optional ecosystem imports – kept lazy so the library works without them
_PYDANTIC_AVAILABLE = False
try:
    import pydantic  # noqa: F401
    from pydantic import BaseModel
    _PYDANTIC_AVAILABLE = True
except Exception:
    pass

_MARSHMALLOW_AVAILABLE = False
try:
    import marshmallow  # noqa: F401
    from marshmallow import Schema, fields  # noqa: F401
    _MARSHMALLOW_AVAILABLE = True
except Exception:
    pass

_SMORREST_AVAILABLE = False
try:
    from flask_smorest import BP  # noqa: F401
    _SMORREST_AVAILABLE = True
except Exception:
    pass

_RESTX_AVAILABLE = False
try:
    from flask_restx import Api, fields as restx_fields  # noqa: F401
    _RESTX_AVAILABLE = True
except Exception:
    pass


class SchemaProvider:
    """Base class for schema providers that can infer JSON Schema from various ecosystems."""

    name: str = "schema-provider"

    def detect(self, view: Any) -> bool:
        """Return True if this provider can handle the given view function."""
        raise NotImplementedError

    def schema(self, view: Any, arg_names: list[str]) -> dict[str, Any] | None:
        """Attempt to infer a JSON Schema dict from the view function.
        Returns None if detection fails."""
        raise NotImplementedError


class PydanticSchemaProvider(SchemaProvider):
    """Infers JSON Schema from Pydantic BaseModel annotations."""

    name = "pydantic"

    def detect(self, view: Any) -> bool:
        if not _PYDANTIC_AVAILABLE:
            return False
        try:
            sig = inspect.signature(view)
        except Exception:
            return False
        for p in sig.parameters.values():
            ann = p.annotation
            if ann is not inspect._empty:
                # Check for BaseModel directly or via typing hint
                if isinstance(ann, type) and issubclass(ann, BaseModel):
                    return True
                # Check typing annotations
                origin = getattr(ann, "__origin__", None)
                if origin is not None and hasattr(origin, "__args__"):
                    for arg in getattr(ann, "__args__", ()):
                        if isinstance(arg, type) and issubclass(arg, BaseModel):
                            return True
        return False

    def schema(self, view: Any, arg_names: list[str]) -> dict[str, Any] | None:
        if not _PYDANTIC_AVAILABLE:
            return None
        try:
            sig = inspect.signature(view)
        except Exception:
            return None
        # Find the body parameter (typically named "body" or "payload")
        body_param_name = None
        for p in sig.parameters.values():
            if p.name in ("body", "payload"):
                body_param_name = p.name
                break
        if body_param_name is None:
            return None
        body_param = sig.parameters.get(body_param_name)
        if body_param is None or body_param.annotation is inspect._empty:
            return None
        ann = body_param.annotation
        # Resolve to actual BaseModel class
        model_class: Type[BaseModel] | None = None
        if isinstance(ann, type) and issubclass(ann, BaseModel):
            model_class = ann
        else:
            origin = getattr(ann, "__origin__", None)
            if origin is not None:
                for arg in getattr(ann, "__args__", ()):
                    if isinstance(arg, type) and issubclass(arg, BaseModel):
                        model_class = arg
                        break
        if model_class is None:
            return None
        # Build schema from the model
        schema: dict[str, Any] = {"type": "object", "properties": {}}
        required: list[str] = []
        for field_name, field in model_class.model_fields.items():
            schema["properties"][field_name] = {
                "type": field.annotation.__name__ if hasattr(field.annotation, "__name__") else str(field.annotation),
            }
            if field.is_required():
                required.append(field_name)
        if required:
            schema["required"] = required
        return schema


def _marshmallow_schema_from(model_class: Any) -> dict[str, Any]:
    """Build a small JSON Schema object from a Marshmallow Schema class."""
    schema: dict[str, Any] = {"type": "object", "properties": {}}
    required: list[str] = []
    for field_name, field_desc in getattr(model_class, "declared_fields", {}).items():
        json_type = "string"
        if _MARSHMALLOW_AVAILABLE:
            if isinstance(field_desc, fields.Integer):
                json_type = "integer"
            elif isinstance(field_desc, fields.Float):
                json_type = "number"
            elif isinstance(field_desc, fields.Boolean):
                json_type = "boolean"
            elif isinstance(field_desc, (fields.List, fields.Tuple)):
                json_type = "array"
            elif isinstance(field_desc, fields.Dict):
                json_type = "object"
        schema["properties"][field_name] = {
            "type": json_type,
            "field": type(field_desc).__name__,
        }
        if getattr(field_desc, "required", False):
            required.append(field_name)
    if required:
        schema["required"] = required
    return schema


class MarshmallowSchemaProvider(SchemaProvider):
    """Infers JSON Schema from Marshmallow Schema annotations."""

    name = "marshmallow"

    def detect(self, view: Any) -> bool:
        if not _MARSHMALLOW_AVAILABLE:
            return False
        try:
            sig = inspect.signature(view)
        except Exception:
            return False
        for p in sig.parameters.values():
            ann = p.annotation
            if ann is not inspect._empty:
                # Check for Schema class directly
                if isinstance(ann, type) and issubclass(ann, Schema):
                    return True
                # Check for marshmallow fields
                origin = getattr(ann, "__origin__", None)
                if origin is not None:
                    for arg in getattr(ann, "__args__", ()):
                        if isinstance(arg, type) and issubclass(arg, fields.Field):
                            return True
        return False

    def schema(self, view: Any, arg_names: list[str]) -> dict[str, Any] | None:
        if not _MARSHMALLOW_AVAILABLE:
            return None
        try:
            sig = inspect.signature(view)
        except Exception:
            return None
        body_param_name = None
        for p in sig.parameters.values():
            if p.name in ("body", "payload"):
                body_param_name = p.name
                break
        if body_param_name is None:
            return None
        body_param = sig.parameters.get(body_param_name)
        if body_param is None or body_param.annotation is inspect._empty:
            return None
        ann = body_param.annotation
        model_class: type | None = None
        if isinstance(ann, type) and issubclass(ann, Schema):
            model_class = ann
        else:
            origin = getattr(ann, "__origin__", None)
            if origin is not None:
                for arg in getattr(ann, "__args__", ()):
                    if isinstance(arg, type) and issubclass(arg, Schema):
                        model_class = arg
                        break
        if model_class is None:
            return None
        return _marshmallow_schema_from(model_class)


class SmorestSchemaProvider(MarshmallowSchemaProvider):
    """Infers JSON Schema from flask-smorest view schema attributes."""

    name = "smorest"

    def detect(self, view: Any) -> bool:
        if getattr(view, "__schema__", None) is not None or getattr(view, "schema", None) is not None:
            return True
        return bool(_SMORREST_AVAILABLE and super().detect(view))

    def schema(self, view: Any, arg_names: list[str]) -> dict[str, Any] | None:
        candidate = getattr(view, "__schema__", None) or getattr(view, "schema", None)
        if candidate is None:
            return super().schema(view, arg_names)
        if isinstance(candidate, dict):
            return candidate
        if _MARSHMALLOW_AVAILABLE and isinstance(candidate, type) and issubclass(candidate, Schema):
            return _marshmallow_schema_from(candidate)
        if hasattr(candidate, "declared_fields"):
            return _marshmallow_schema_from(candidate)
        return None


class RestxSchemaProvider(SchemaProvider):
    """Infers JSON Schema from flask-restx `__apidoc__['expect']` metadata."""

    name = "restx"

    def detect(self, view: Any) -> bool:
        apidoc = getattr(view, "__apidoc__", None)
        return bool(isinstance(apidoc, dict) and apidoc.get("expect"))

    def schema(self, view: Any, arg_names: list[str]) -> dict[str, Any] | None:
        apidoc = getattr(view, "__apidoc__", None)
        expected = apidoc.get("expect") if isinstance(apidoc, dict) else None
        if not expected:
            return None
        item = expected[0] if isinstance(expected, (list, tuple)) else expected
        if isinstance(item, dict):
            return _json_safe(item)
        for attr in ("schema", "model", "__schema__"):
            candidate = getattr(item, attr, None)
            if isinstance(candidate, dict):
                return _json_safe(candidate)
            if hasattr(candidate, "declared_fields"):
                return _marshmallow_schema_from(candidate)
        return None


class DocstringSchemaProvider(SchemaProvider):
    """Infers JSON Schema from docstring hints like :schema:, :param:, :returns:"""

    name = "docstring"

    def detect(self, view: Any) -> bool:
        try:
            doc = inspect.getdoc(view)
        except Exception:
            return False
        if not doc:
            return False
        # Look for schema-related keywords
        lower = doc.lower()
        return any(
            kw in lower
            for kw in (":schema:", ":param:", ":returns:", "type:", "schema")
        )

    def schema(self, view: Any, arg_names: list[str]) -> dict[str, Any] | None:
        try:
            doc = inspect.getdoc(view)
        except Exception:
            return None
        if not doc:
            return None
        # Very naive extraction – just return None for now;
        # real implementation would parse :param, :returns, etc.
        return None


class TypeHintSchemaProvider(SchemaProvider):
    """Infers JSON Schema from Python type hints (existing behavior)."""

    name = "type-hint"

    def detect(self, view: Any) -> bool:
        try:
            sig = inspect.signature(view)
        except Exception:
            return False
        # Check if any parameter has a non-trivial annotation
        for p in sig.parameters.values():
            if p.annotation is not inspect._empty and p.annotation is not Any:
                return True
        return False

    def schema(self, view: Any, arg_names: list[str]) -> dict[str, Any] | None:
        # Reuse existing inference logic from _view_param_schema
        from .extension import _view_param_schema  # type: ignore
        query_params, body_param = _view_param_schema(view, arg_names)
        schema: dict[str, Any] = {"type": "object", "properties": {}}
        # Add query params
        type_map = {
            "int": "integer",
            "float": "number",
            "bool": "boolean",
            "str": "string",
            "bytes": "string",
            "list": "array",
            "dict": "object",
        }
        for p in query_params:
            ann = p.annotation
            if ann is inspect._empty:
                ann = Any
            ann_name = getattr(ann, "__name__", str(ann)).replace("typing.", "").lower()
            schema["properties"][p.name] = {"type": type_map.get(ann_name, ann_name)}
        # Add body param if present
        if body_param is not None:
            body_annotation = _normalize_annotation(body_param.annotation)
            ann_name = getattr(body_annotation, "__name__", str(body_annotation)).replace("typing.", "").lower()
            schema["properties"]["body"] = {"type": type_map.get(ann_name, ann_name) if ann_name != "any" else "object"}
        if schema["properties"]:
            return schema
        return None


def _auto_detect_provider(view: Any, arg_names: list[str]) -> SchemaProvider | None:
    """Auto-detect the best schema provider for a view function.

    Tries providers in order of specificity/preference:
    1. Pydantic (most structured)
    2. Marshmallow
    3. Docstring hints
    4. Type hints (fallback)
    """
    providers: list[SchemaProvider] = [
        PydanticSchemaProvider(),
        MarshmallowSchemaProvider(),
        SmorestSchemaProvider(),
        RestxSchemaProvider(),
        DocstringSchemaProvider(),
        TypeHintSchemaProvider(),
    ]
    for provider in providers:
        if provider.detect(view):
            # Verify the provider can actually generate a schema
            result = provider.schema(view, arg_names)
            if result is not None:
                return provider
    return None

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
    "AnyConverter": str,
    "PathConverter": str,
    "UnicodeConverter": str,
    "UUIDConverter": str,
}


def _build_path(rule_str: str, kwargs: dict[str, Any]) -> str:
    def repl(m: re.Match[str]) -> str:
        token = m.group(1)
        name = token.split(":")[-1]
        if name not in kwargs:
            raise ValueError(f"Missing path parameter: {name}")
        return quote(str(kwargs[name]), safe="/")

    return re.sub(r"<([^>]+)>", repl, rule_str)


def _arg_type(rule: Any, name: str) -> type:
    conv = getattr(rule, "_converters", {}).get(name)
    if conv is None:
        return str
    return _CONVERTER_TYPES.get(type(conv).__name__, str)


def _sanitize_name(*parts: str) -> str:
    name = "_".join(p for p in parts if p)
    name = re.sub(r"[^a-zA-Z0-9_-]+", "_", name)
    name = re.sub(r"_+", "_", name).strip("_")
    return name or "tool"


def _safe_audit_headers(headers: Any, authenticator: Any = None) -> dict[str, str]:
    """Redact standard and configured credential headers before audit logging."""
    if not isinstance(headers, Mapping):
        return {}
    sensitive = {
        "authorization", "proxy-authorization", "cookie", "set-cookie",
        "x-api-key", "api-key", "x-mcp-signature",
    }
    if authenticator is not None:
        for attribute in (
            "header", "api_key_header", "credential_header",
            "timestamp_header", "signature_header",
        ):
            value = getattr(authenticator, attribute, None)
            if isinstance(value, str) and value.strip():
                sensitive.add(value.strip().lower())
    return {
        str(key): ("[REDACTED]" if str(key).lower() in sensitive else str(value))
        for key, value in headers.items()
    }


def _safe_audit_value(value: Any) -> Any:
    """Recursively redact common secret-bearing fields before audit/recording."""
    sensitive = {"password", "passwd", "secret", "token", "api_key", "apikey", "access_token", "refresh_token", "authorization", "client_secret", "signature", "credential"}
    if isinstance(value, Mapping):
        return {
            str(key): ("[REDACTED]" if str(key).lower().replace("-", "_") in sensitive else _safe_audit_value(item))
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_safe_audit_value(item) for item in value]
    return value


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


def _view_param_schema(view: Any, arg_names: list[str]) -> tuple[list[inspect.Parameter], inspect.Parameter | None]:
    reserved = set(arg_names) | {"query", "body", "form", "data", "headers", "return"}
    try:
        sig = inspect.signature(view)
    except Exception:
        return [], None

    query_params: list[inspect.Parameter] = []
    body_param: inspect.Parameter | None = None
    for p in sig.parameters.values():
        if p.name in reserved:
            if p.name in {"body", "payload"} and body_param is None:
                body_param = p
            continue
        if p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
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
        authenticator: Any | None = None,
        trusted_wsgi_environ: Mapping[str, Any] | Callable[[], Mapping[str, Any]] | None = None,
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
        policies: list[dict[str, Any]] | None = None,
        audit_log: bool | Callable[[dict[str, Any]], None] = False,
        telemetry: bool | Callable[[dict[str, Any]], None] = False,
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
        - authorize(ctx) -> bool: deny tool calls when False/exception.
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
        if expose_all:
            warnings.warn(
                "FlaskMCP(expose_all=True) exposes every eligible route; prefer an explicit include allowlist.",
                UserWarning,
                stacklevel=2,
            )
        self._authorize = authorize
        self._authenticator = authenticator
        # Only deployment/middleware-provided WSGI values are trusted for mTLS.
        self._trusted_wsgi_environ = trusted_wsgi_environ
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
        self._token_counter = token_counter or (lambda text: max(1, len(text) // 4))
        self._token_budget_per_tool = dict(token_budget_per_tool or {})
        self._policies = list(policies or [])
        self._audit_log = audit_log
        self._telemetry = JSONLTelemetry(telemetry if callable(telemetry) else None) if telemetry else None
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
        if self._context_propagation or self._authenticator is not None:
            self._install_context_propagation(app)
        if self._hot_reload:
            self._install_hot_reload(app)

    def _install_context_propagation(self, app: Flask) -> None:
        mapping = dict(self._context_propagation)

        @app.before_request
        def _flask_mcp_context_propagation():
            from flask import g, request
            for target, header_name in mapping.items():
                # A caller-supplied header can never set the verified identity.
                if target in {"g.mcp_agent_identity", "mcp_agent_identity"}:
                    continue
                value = request.headers.get(header_name)
                attr = target[2:] if target.startswith("g.") else target
                setattr(g, attr, value)
            identity = request.environ.get("flask_mcp_native.agent_identity")
            if identity is not None:
                g.mcp_agent_identity = identity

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

    def _evaluate_policies(self, ctx: dict[str, Any]) -> dict[str, Any] | None:
        """Return an error dict when a policy denies the call, else None."""
        tool = str(ctx.get("tool", ""))
        method = str(ctx.get("method", ""))
        ctx.setdefault("policies_applied", [])
        for index, policy in enumerate(self._policies):
            if not isinstance(policy, dict):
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
                        "body": "Policy evaluation failed",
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
            ctx["policies_applied"].append({"index": index, "action": action})
            if action == "allow":
                return None
            if action not in {"allow", "deny"}:
                action = "deny"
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

    def _emit_telemetry_event(self, event: str, **fields: Any) -> None:
        if self._telemetry is None:
            return
        payload = _json.dumps(fields, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        record = {
            "event": event,
            "trace_id": uuid.uuid4().hex,
            "payload_sha256": hashlib.sha256(payload).hexdigest(),
            "hook_decisions": [],
            "policies_applied": [],
            "replay_flags": {"is_replay": False},
            **fields,
        }
        self._telemetry.emit(siem_event(record))

    def _emit_audit(self, entry: dict[str, Any]) -> None:
        if self._telemetry is not None:
            self._telemetry.emit(siem_event(entry))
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
        rule_str = rule.rule
        if endpoint == "static":
            return False

        # Glob pattern matching for include/exclude
        # Supports patterns like: users.*, orders.get, admin.*, *
        # Also handles underscore-separated names (users_list, orders_get) via fallback
        def _matches_any(patterns: list[str] | None, value: str) -> bool:
            if patterns is None:
                return False
            for pat in patterns:
                # Try fnmatch first (supports users.*, orders.get, glob patterns)
                if fnmatch.fnmatch(value, pat):
                    return True
                # Check if bare pattern (without *) is a substring
                bare = pat.replace('*', '')
                if bare and bare in value:
                    return True
                # Also check with . swapped to _ and vice versa
                pat_swapped = pat.replace('.', '_').replace('*', '')
                pat_swapped_back = pat.replace('_', '.').replace('*', '')
                if pat_swapped and pat_swapped in value:
                    return True
                if pat_swapped_back and pat_swapped_back in value:
                    return True
                # Prefix/suffix matching with . _ interchange
                star_idx = pat.find('*')
                if star_idx >= 0:
                    prefix = pat[:star_idx]
                    suffix = pat[star_idx + 1:]
                    # Try direct prefix/suffix
                    if prefix and value.startswith(prefix):
                        return True
                    if suffix and value.endswith(suffix):
                        return True
                    # Try with .<->_ swap
                    pref2 = prefix.replace('.', '_').replace('_', '.')
                    suff2 = suffix.replace('.', '_').replace('_', '.')
                    if pref2 and value.startswith(pref2):
                        return True
                    if suff2 and value.endswith(suff2):
                        return True
            return False

        if self._exclude and (_matches_any(self._exclude, endpoint) or _matches_any(self._exclude, rule_str)):
            return False
        if self._include is not None:
            if _matches_any(self._include, endpoint) or _matches_any(self._include, rule_str):
                return True
            return False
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
        arg_names = list(rule.arguments)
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

        view_query_params, view_body_param = _view_param_schema(view, arg_names)
        for p in view_query_params:
            params.append(p)

        params.append(
            inspect.Parameter(
                "query",
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                annotation=dict,
                default=None,
            )
        )
        if needs_body:
            body_annotation = Any
            if view_body_param is not None:
                body_annotation = _normalize_annotation(view_body_param.annotation)
            params.append(
                inspect.Parameter(
                    "body",
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    annotation=body_annotation,
                    default=None,
                )
            )
            params.append(
                inspect.Parameter(
                    "form",
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    annotation=dict,
                    default=None,
                )
            )
            params.append(
                inspect.Parameter(
                    "data",
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    annotation=Any,
                    default=None,
                )
            )
        params.append(
            inspect.Parameter(
                "headers",
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                annotation=dict,
                default=None,
            )
        )

        # Infer JSON Schema via pluggable schema provider
        input_schema: dict[str, Any] | None = None
        provider_used: str = "type-hint"

        if self._schema_provider == "auto":
            # Try providers in preference order (deterministic).
            for pname, pcls in (
                ("pydantic", PydanticSchemaProvider),
                ("marshmallow", MarshmallowSchemaProvider),
                ("smorest", SmorestSchemaProvider),
                ("restx", RestxSchemaProvider),
                ("docstring", DocstringSchemaProvider),
                ("type-hint", TypeHintSchemaProvider),
            ):
                provider = pcls()
                try:
                    if provider.detect(view):
                        result = provider.schema(view, arg_names)
                        if result is not None:
                            input_schema = result
                            provider_used = pname
                            break
                except Exception:
                    continue
            # Fallback: infer from type hints / query+body params
            if input_schema is None:
                query_params, body_param = _view_param_schema(view, arg_names)
                schema: dict[str, Any] = {"type": "object", "properties": {}}
                for p in query_params:
                    ann = p.annotation if p.annotation is not inspect._empty else Any
                    ann_name = getattr(ann, "__name__", str(ann)).replace("typing.", "")
                    schema["properties"][p.name] = {"type": ann_name}
                if body_param is not None:
                    body_annotation = _normalize_annotation(body_param.annotation)
                    ann_name = getattr(body_annotation, "__name__", str(body_annotation)).replace("typing.", "")
                    schema["properties"]["body"] = {"type": ann_name if ann_name != "any" else "object"}
                if schema["properties"]:
                    input_schema = schema
                    provider_used = "type-hint"

        elif self._schema_provider in ("pydantic", "marshmallow", "smorest", "restx", "docstring", "type-hint"):
            class_map = {
                "pydantic": PydanticSchemaProvider,
                "marshmallow": MarshmallowSchemaProvider,
                "smorest": SmorestSchemaProvider,
                "restx": RestxSchemaProvider,
                "docstring": DocstringSchemaProvider,
                "type-hint": TypeHintSchemaProvider,
            }
            target_cls = class_map.get(self._schema_provider)
            if target_cls is not None:
                provider = target_cls()
                try:
                    if provider.detect(view):
                        input_schema = provider.schema(view, arg_names)
                        provider_used = self._schema_provider
                except Exception:
                    input_schema = None

        # Merge schemas if we have existing parameters
        if input_schema is not None and "properties" in input_schema:
            existing_props = {p.name: _annotation_name(p.annotation) for p in params if hasattr(p, "name")}
            merged = dict(input_schema)
            for k, v in existing_props.items():
                if k not in merged.get("properties", {}):
                    merged.setdefault("properties", {})[k] = v
            input_schema = merged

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
                path = _build_path(rule_str, path_kwargs) if arg_names else rule_str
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
                span = _start_otel_span(f"mcp.tool.{tool_name_for_ctx}", span_attributes)
                otel_span = _otel_span_wrapper(span)

                # Headers are available in ctx for auth hooks to use.
                # Users can map them to Flask's g object in their authorize hook if desired.
                # Example:
                #   @mcp.authorize
                #   def authorize(ctx):
                #       g.mcp_agent = ctx.get("headers", {}).get("X-Agent-Id")
                #       return True

                verified_identity = None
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
                    "branch_id": branch.id if branch is not None else None,
                    "hook_decisions": [],
                    "policies_applied": [],
                }

                def finish(out: Any, *, status_code: int | None = None, error: bool = False, source: str = "live") -> Any:
                    serialized = out if isinstance(out, str) else _json.dumps(out, ensure_ascii=False, default=str)
                    tokens = int(self._token_counter(serialized))
                    limit = self._token_budget_per_tool.get(tool_name_for_ctx, self._max_response_tokens)
                    if limit is not None and tokens > int(limit):
                        out = {
                            "error": True,
                            "status_code": 413,
                            "body": "Token budget exceeded",
                            "tokens": tokens,
                            "budget": int(limit),
                            "source": source,
                        }
                        serialized = _json.dumps(out, ensure_ascii=False, default=str)
                        tokens = int(self._token_counter(serialized))
                        status_code = 413
                        error = True
                    if status_code is None:
                        status_code = int(out.get("status_code", 200)) if isinstance(out, dict) else 200
                    duration_ms = round((time.monotonic() - t0) * 1000, 3)
                    canonical_payload = _json.dumps(
                        {"method": m, "path": path, "query": qs, "body": body, "form": form, "data": data},
                        sort_keys=True, separators=(",", ":"), default=str,
                    ).encode("utf-8")
                    replaying = _REPLAY_CONTEXT.get()
                    entry = {
                        "event": "mcp.tool.call",
                        "trace_id": uuid.uuid4().hex,
                        "payload_sha256": hashlib.sha256(canonical_payload).hexdigest(),
                        "tool": tool_name_for_ctx,
                        "method": m,
                        "endpoint": rule.endpoint,
                        "path": path,
                        "status_code": status_code,
                        "duration_ms": duration_ms,
                        "tokens": tokens,
                        "source": "replay" if replaying else source,
                        "auth_method": getattr(verified_identity, "method", None),
                        "hook_decisions": list(ctx.get("hook_decisions", [])),
                        "branch_id": ctx.get("branch_id"),
                        "commit_id": next((r.commit_id for r in reversed(self._commit_history) if r.branch_id == ctx.get("branch_id")), None) if ctx.get("branch_id") else None,
                        "policies_applied": list(ctx.get("policies_applied", [])),
                        "replay_flags": {"is_replay": bool(replaying), "recorded_call": bool(self._record_calls)},
                        "error": bool(error),
                        "call": {
                            "path_kwargs": _safe_audit_value(dict(path_kwargs)),
                            "query": _safe_audit_value(dict(qs) if isinstance(qs, dict) else qs),
                            "body": _safe_audit_value(body),
                            "form": _safe_audit_value(dict(form) if isinstance(form, dict) else form),
                            "data": _safe_audit_value(data),
                            "headers": _safe_audit_headers(headers, self._authenticator),
                        },
                    }
                    otel_span.set_attribute("mcp.trace_id", entry["trace_id"])
                    otel_span.set_attribute("mcp.payload_sha256", entry["payload_sha256"])
                    if entry.get("branch_id"):
                        otel_span.set_attribute("mcp.branch.id", entry["branch_id"])
                    otel_span.set_attribute("mcp.duration_ms", duration_ms)
                    otel_span.set_attribute("flask-mcp.response.tokens", tokens)
                    if error:
                        otel_span.set_attribute("flask-mcp.error", True)
                    self._record_call(entry)
                    self._emit_audit(entry)
                    otel_span.end()
                    return out

                # Authenticate before policy, authorization, rate limiting, and mutation gates.
                if self._authenticator is not None:
                    try:
                        auth_payload = _json.dumps(
                            {"method": m, "path": path, "query": qs, "body": body, "form": form, "data": data},
                            sort_keys=True, default=str,
                        )
                        trusted_environ: dict[str, Any] = {"body": auth_payload}
                        provider = self._trusted_wsgi_environ
                        if provider is not None:
                            supplied_environ = provider() if callable(provider) else provider
                            if not isinstance(supplied_environ, Mapping):
                                raise AuthenticationError("Trusted WSGI environ provider returned invalid data")
                            certificate_keys = {
                                "SSL_CLIENT_VERIFY", "SSL_CLIENT_S_DN",
                                getattr(self._authenticator, "verify_key", "SSL_CLIENT_VERIFY"),
                                getattr(self._authenticator, "subject_key", "SSL_CLIENT_S_DN"),
                            }
                            trusted_environ.update({
                                key: supplied_environ[key]
                                for key in certificate_keys if key in supplied_environ
                            })
                        verified_identity = self._authenticator.authenticate(headers or {}, trusted_environ)
                        ctx["hook_decisions"].append({"hook": "authentication", "allowed": True})
                        if not isinstance(verified_identity, AgentIdentity):
                            raise AuthenticationError("Authenticator returned an invalid identity")
                    except Exception:
                        ctx["hook_decisions"].append({"hook": "authentication", "allowed": False})
                        return finish({"error": True, "status_code": 401, "body": "Authentication failed"}, status_code=401, error=True)
                ctx["agent_identity"] = verified_identity

                policy_error = self._evaluate_policies(ctx)
                if policy_error is not None:
                    ctx["hook_decisions"].append({"hook": "policy", "allowed": False})
                    return finish(policy_error, status_code=403, error=True)

                # Authorization hook.
                if self._authorize is not None:
                    try:
                        allowed = bool(self._authorize(ctx))
                        ctx["hook_decisions"].append({"hook": "authorization", "allowed": allowed})
                    except Exception as e:
                        ctx["hook_decisions"].append({"hook": "authorization", "allowed": False, "error": True})
                        otel_span.set_attribute("flask-mcp.authorize.error", True)
                        return finish({"error": True, "status_code": 403, "body": "Authorization failed"}, status_code=403, error=True)
                    if not allowed:
                        otel_span.set_attribute("flask-mcp.authorize.blocked", True)
                        return finish({"error": True, "status_code": 403, "body": "Not authorized"}, status_code=403, error=True)

                # Rate limit (simple per-process per-minute window, or custom limiter).
                if self._rate_limiter is not None:
                    try:
                        allowed_rl = bool(self._rate_limiter(ctx))
                        ctx["hook_decisions"].append({"hook": "rate_limit", "allowed": allowed_rl})
                    except Exception as e:
                        ctx["hook_decisions"].append({"hook": "rate_limit", "allowed": False, "error": True})
                        otel_span.set_attribute("flask-mcp.rate_limiter.error", True)
                        return finish({"error": True, "status_code": 429, "body": "Rate limiter failed"}, status_code=429, error=True)
                    if not allowed_rl:
                        otel_span.set_attribute("flask-mcp.rate_limiter.blocked", True)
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
                    ctx["hook_decisions"].append({"hook": "rate_limit", "allowed": not over})
                    if over:
                        otel_span.set_attribute("flask-mcp.rate_limiter.blocked", True)
                        return finish({"error": True, "status_code": 429, "body": "Rate limit exceeded"}, status_code=429, error=True)

                # Confirmation gate for mutating methods.
                if m in ("POST", "PUT", "PATCH", "DELETE"):
                    if self._confirm_mutations is not None:
                        try:
                            ok = bool(self._confirm_mutations(ctx))
                            ctx["hook_decisions"].append({"hook": "mutation_confirmation", "allowed": ok})
                        except Exception as e:
                            ctx["hook_decisions"].append({"hook": "mutation_confirmation", "allowed": False, "error": True})
                            otel_span.set_attribute("flask-mcp.confirm_mutations.error", True)
                            return finish({"error": True, "status_code": 400, "body": "Mutation confirmation failed"}, status_code=400, error=True)
                        if not ok:
                            otel_span.set_attribute("flask-mcp.confirm_mutations.blocked", True)
                            return finish({"error": True, "status_code": 400, "body": "Mutation not confirmed"}, status_code=400, error=True)
                    elif self._require_mutation_confirmation:
                        ctx["hook_decisions"].append({"hook": "mutation_confirmation", "allowed": False})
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
                if verified_identity is not None:
                    req_kwargs["environ_overrides"] = {"flask_mcp_native.agent_identity": verified_identity}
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
                    return finish(out, status_code=status_code, error=True)

                # For successful responses, return parsed body directly (back-compat).
                # If non-200 2xx or truncated, return structured so info is not lost.
                if status_code != 200 or truncated:
                    out = {"status_code": status_code, "body": _json_safe(parsed)}
                    if truncated:
                        out["truncated"] = True
                    return finish(out, status_code=status_code)
                return finish(_json_safe(parsed), status_code=200)

            return run

        runner = _make_call(method, tool_name)

        reserved_kw = set(arg_names) | {"query", "body", "form", "data", "headers"}
        view_query_names = [p.name for p in view_query_params]

        def _prepare_call(kwargs: dict[str, Any]) -> tuple[Any, ...]:
            path_kwargs = {k: kwargs[k] for k in arg_names if k in kwargs}
            query = kwargs.get("query")
            extra_query = {k: kwargs[k] for k in view_query_names if k in kwargs and kwargs[k] is not None}
            if extra_query:
                merged = dict(extra_query)
                if isinstance(query, dict):
                    merged.update(query)
                query = merged
            body = kwargs.get("body") if needs_body else None
            form = kwargs.get("form") if needs_body else None
            data = kwargs.get("data") if needs_body else None
            headers = kwargs.get("headers")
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
            "input_schema": input_schema,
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
                meta["input_schema"] = schema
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

    async def replay(
        self,
        index: int = -1,
        *,
        overrides: dict[str, Any] | None = None,
        allow_mutations: bool = False,
    ) -> Any:
        """Replay a recorded call; mutating/unknown operations require explicit opt-in.

        Credential headers are redacted in the call log. Supply fresh credentials
        through ``overrides={"headers": ...}`` when replaying authenticated calls.
        """
        with self._call_log_lock:
            if not self._call_log:
                raise RuntimeError("No recorded calls; pass record_calls=True")
            entry = dict(self._call_log[index])
        call = dict(entry.get("call") or {})
        recorded_method = str(entry.get("method") or "").upper()
        if recorded_method not in {"GET", "HEAD", "OPTIONS"} and not allow_mutations:
            raise PermissionError(
                "Replay of mutating or unknown operations is disabled; pass allow_mutations=True to opt in"
            )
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
        token = _REPLAY_CONTEXT.set(True)
        try:
            if inspect.iscoroutinefunction(fn):
                return await fn(**kwargs)
            return await asyncio.to_thread(fn, **kwargs)
        finally:
            _REPLAY_CONTEXT.reset(token)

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
        branch_span = _otel_span_wrapper(_start_otel_span("mcp.branch.fork", {"mcp.branch.name": name or ""}))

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
        self._emit_telemetry_event("mcp.branch.fork", branch_id=branch.id, commit_id=None)
        branch_span.set_attribute("mcp.branch.id", branch.id)
        branch_span.end()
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
        return _await_sync(fn(**kwargs))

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
        commit_span = _otel_span_wrapper(_start_otel_span("mcp.branch.commit", {"mcp.branch.id": target.id}))
        if target.state == "committed":
            commit_span.end()
            return
        if target.state == "closed":
            commit_span.end()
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
                commit_span.end()
                raise
            except Exception as exc:
                commit_span.end()
                raise CommitDeniedError(
                    f"commit_authorize failed: {exc}"
                ) from exc

            if not allowed:
                commit_span.end()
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
                        commit_span.end()
                        raise CommitDeniedError(
                            f"Commit failed: {exc}; adapter rollback failed: "
                            f"{rollback_exc}"
                        ) from exc

                    if isinstance(exc, CommitDeniedError):
                        commit_span.end()
                        raise

                    commit_span.end()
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

                    commit_span.set_attribute("mcp.commit.id", commit_id)
                    commit_span.set_attribute("mcp.branch.reversible", bool(diff.reversible))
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
        self._emit_telemetry_event(
            "mcp.branch.commit",
            branch_id=target.id,
            commit_id=commit_id,
            hook_decisions=[{"hook": "commit_authorize", "allowed": True}] if self._commit_authorize is not None else [],
            policies_applied=[],
            replay_flags={"is_replay": False},
        )
        commit_span.end()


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
