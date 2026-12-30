"""Verified agent identity and authentication backends.

All authenticators return an AgentIdentity on success and raise
AuthenticationError on invalid credentials. No untrusted header is itself an
identity unless it has been cryptographically or operationally verified.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol


class AuthenticationError(Exception):
    """Raised when agent credentials cannot be verified."""


@dataclass(frozen=True)
class AgentIdentity:
    """A verified agent principal."""
    subject: str
    issuer: str = ""
    method: str = "unknown"
    claims: Mapping[str, Any] = field(default_factory=dict)


class AgentAuthenticator(Protocol):
    """Protocol implemented by agent authentication backends."""
    def authenticate(self, headers: Mapping[str, str], environ: Mapping[str, Any] | None = None) -> AgentIdentity:
        ...


def _header(headers: Mapping[str, str], name: str) -> str | None:
    wanted = name.lower()
    for key, value in headers.items():
        if str(key).lower() == wanted:
            return str(value)
    return None


class APIKeyAuthenticator:
    """Authenticate a bearer API key using constant-time comparison."""
    def __init__(self, api_keys: Mapping[str, str] | str, *, header: str = "Authorization"):
        self._keys = dict(api_keys) if isinstance(api_keys, Mapping) else {api_keys: "agent"}
        if not self._keys or any(not k for k in self._keys):
            raise ValueError("At least one non-empty API key is required")
        self.header = header

    def authenticate(self, headers, environ=None) -> AgentIdentity:
        supplied = _header(headers, self.header)
        if supplied and supplied.lower().startswith("bearer "):
            supplied = supplied[7:].strip()
        if not supplied:
            raise AuthenticationError("Missing API key")
        matched = None
        # Compare every configured key to avoid early-exit key-position leaks.
        for candidate, subject in self._keys.items():
            if hmac.compare_digest(supplied.encode(), candidate.encode()):
                matched = subject
        if matched is None:
            raise AuthenticationError("Invalid API key")
        return AgentIdentity(subject=str(matched), issuer="api-key", method="api_key")


class HMACAuthenticator:
    """Verify timestamped HMAC-SHA256 requests.

    Signature header format: ``t=<unix-seconds>,v1=<hex-digest>``. The signed
    bytes are ``<timestamp>.<raw-body>``; callers may provide X-MCP-Body as a
    UTF-8 body representation when the raw WSGI body is not available.
    """
    def __init__(self, secret: str | bytes, *, max_skew_seconds: int = 300,
                 timestamp_header: str = "X-MCP-Timestamp", signature_header: str = "X-MCP-Signature",
                 subject: str = "hmac-agent"):
        self.secret = secret.encode() if isinstance(secret, str) else bytes(secret)
        if not self.secret:
            raise ValueError("HMAC secret must not be empty")
        self.max_skew_seconds = int(max_skew_seconds)
        self.timestamp_header, self.signature_header, self.subject = timestamp_header, signature_header, subject

    def authenticate(self, headers, environ=None) -> AgentIdentity:
        timestamp = _header(headers, self.timestamp_header)
        signature = _header(headers, self.signature_header)
        if not timestamp or not signature:
            raise AuthenticationError("Missing HMAC timestamp or signature")
        try:
            stamp = int(timestamp)
        except (TypeError, ValueError) as exc:
            raise AuthenticationError("Invalid HMAC timestamp") from exc
        if abs(int(time.time()) - stamp) > self.max_skew_seconds:
            raise AuthenticationError("HMAC timestamp outside allowed window")
        if signature.startswith("v1="):
            signature = signature[3:]
        # When called by FlaskMCP, use the canonicalized actual tool payload
        # supplied through the trusted context rather than a client header.
        body = (environ or {}).get("body") if isinstance(environ, Mapping) else None
        if body is None:
            body = _header(headers, "X-MCP-Body") or ""
        message = str(stamp).encode() + b"." + str(body).encode()
        expected = hmac.new(self.secret, message, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature.lower()):
            raise AuthenticationError("Invalid HMAC signature")
        return AgentIdentity(subject=self.subject, issuer="hmac", method="hmac")


class JWTAuthenticator:
    """Verify HS256 JWT bearer tokens using the Python standard library."""
    def __init__(self, secret: str | bytes, *, issuer: str | None = None,
                 audience: str | None = None, leeway_seconds: int = 0):
        self.secret = secret.encode() if isinstance(secret, str) else bytes(secret)
        if not self.secret:
            raise ValueError("JWT secret must not be empty")
        self.issuer, self.audience = issuer, audience
        self.leeway_seconds = int(leeway_seconds)

    @staticmethod
    def _decode(segment: str) -> bytes:
        return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))

    def authenticate(self, headers, environ=None) -> AgentIdentity:
        value = _header(headers, "Authorization") or ""
        if not value.lower().startswith("bearer "):
            raise AuthenticationError("Missing bearer JWT")
        token = value[7:].strip()
        try:
            head, payload, sig = token.split(".")
            header_data = json.loads(self._decode(head))
            claims = json.loads(self._decode(payload))
        except Exception as exc:
            raise AuthenticationError("Malformed JWT") from exc
        if header_data.get("alg") != "HS256":
            raise AuthenticationError("Unsupported JWT algorithm")
        expected = hmac.new(self.secret, f"{head}.{payload}".encode(), hashlib.sha256).digest()
        try:
            supplied = self._decode(sig)
        except Exception as exc:
            raise AuthenticationError("Malformed JWT signature") from exc
        if not hmac.compare_digest(expected, supplied):
            raise AuthenticationError("Invalid JWT signature")
        now = int(time.time())
        if not isinstance(claims, dict):
            raise AuthenticationError("Malformed JWT claims")
        try:
            if "exp" not in claims:
                raise AuthenticationError("JWT expired or missing exp")
            exp = int(claims["exp"])
            nbf = int(claims["nbf"]) if "nbf" in claims else None
        except (TypeError, ValueError, OverflowError) as exc:
            raise AuthenticationError("Malformed JWT exp or nbf claim") from exc
        if exp < now - self.leeway_seconds:
            raise AuthenticationError("JWT expired or missing exp")
        if nbf is not None and nbf > now + self.leeway_seconds:
            raise AuthenticationError("JWT is not yet valid")
        if self.issuer is not None and claims.get("iss") != self.issuer:
            raise AuthenticationError("Invalid JWT issuer")
        if self.audience is not None:
            aud = claims.get("aud", [])
            if self.audience not in (aud if isinstance(aud, list) else [aud]):
                raise AuthenticationError("Invalid JWT audience")
        subject = claims.get("sub")
        if not subject:
            raise AuthenticationError("JWT subject is required")
        return AgentIdentity(str(subject), str(claims.get("iss", "")), "jwt", claims)


class WSGIMTLSAuthenticator:
    """Authenticate from trusted WSGI mTLS variables set by the TLS terminator."""
    def __init__(self, *, subject_key: str = "SSL_CLIENT_S_DN", verify_key: str = "SSL_CLIENT_VERIFY",
                 required_value: str = "SUCCESS"):
        self.subject_key, self.verify_key, self.required_value = subject_key, verify_key, required_value

    def authenticate(self, headers, environ=None) -> AgentIdentity:
        env = environ or {}
        if env.get(self.verify_key) != self.required_value:
            raise AuthenticationError("Verified client TLS certificate required")
        subject = env.get(self.subject_key)
        if not subject:
            raise AuthenticationError("Client certificate subject missing")
        return AgentIdentity(str(subject), issuer="mtls", method="mtls")
