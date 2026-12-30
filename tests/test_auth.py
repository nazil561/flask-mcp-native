import base64
import hashlib
import hmac
import json
import time

import pytest

from flask_mcp_native.auth import (
    AgentIdentity, APIKeyAuthenticator, AuthenticationError,
    HMACAuthenticator, JWTAuthenticator, WSGIMTLSAuthenticator,
)


def _jwt(secret, claims, alg="HS256"):
    enc = lambda value: base64.urlsafe_b64encode(value).rstrip(b"=").decode()
    header = enc(json.dumps({"alg": alg, "typ": "JWT"}).encode())
    payload = enc(json.dumps(claims).encode())
    signing = f"{header}.{payload}"
    signature = enc(hmac.new(secret.encode(), signing.encode(), hashlib.sha256).digest())
    return f"{signing}.{signature}"


def test_api_key_success_and_reject():
    auth = APIKeyAuthenticator({"secret-token": "agent-1"})
    identity = auth.authenticate({"Authorization": "Bearer secret-token"})
    assert identity == AgentIdentity("agent-1", issuer="api-key", method="api_key")
    with pytest.raises(AuthenticationError):
        auth.authenticate({"Authorization": "Bearer wrong"})


def test_jwt_valid_and_invalid_signature():
    auth = JWTAuthenticator("secret", issuer="issuer", audience="api")
    token = _jwt("secret", {"sub": "agent", "iss": "issuer", "aud": "api", "exp": int(time.time()) + 60})
    assert auth.authenticate({"Authorization": f"Bearer {token}"}).subject == "agent"
    with pytest.raises(AuthenticationError):
        auth.authenticate({"Authorization": f"Bearer {token[:-2]}xx"})


def test_jwt_expired_and_wrong_issuer():
    auth = JWTAuthenticator("secret", issuer="issuer")
    token = _jwt("secret", {"sub": "agent", "iss": "other", "exp": int(time.time()) - 30})
    with pytest.raises(AuthenticationError):
        auth.authenticate({"Authorization": f"Bearer {token}"})


def test_hmac_valid_and_stale():
    secret = b"shared"
    stamp = str(int(time.time()))
    body = "hello"
    sig = hmac.new(secret, stamp.encode() + b"." + body.encode(), hashlib.sha256).hexdigest()
    auth = HMACAuthenticator(secret)
    identity = auth.authenticate({"X-MCP-Timestamp": stamp, "X-MCP-Signature": sig, "X-MCP-Body": body})
    assert identity.method == "hmac"
    with pytest.raises(AuthenticationError):
        auth.authenticate({"X-MCP-Timestamp": "1", "X-MCP-Signature": sig})


def test_mtls_requires_verified_wsgi_certificate():
    auth = WSGIMTLSAuthenticator()
    with pytest.raises(AuthenticationError):
        auth.authenticate({}, {})
    identity = auth.authenticate({}, {"SSL_CLIENT_VERIFY": "SUCCESS", "SSL_CLIENT_S_DN": "CN=agent"})
    assert identity.subject == "CN=agent"


def test_hmac_prefers_trusted_request_body_context():
    secret = b"shared"
    stamp = str(int(time.time()))
    actual_body = '{"operation":"delete"}'
    forged_header_body = '{"operation":"read"}'
    sig = hmac.new(secret, stamp.encode() + b"." + actual_body.encode(), hashlib.sha256).hexdigest()
    auth = HMACAuthenticator(secret)
    assert auth.authenticate(
        {"X-MCP-Timestamp": stamp, "X-MCP-Signature": sig, "X-MCP-Body": forged_header_body},
        {"body": actual_body},
    ).method == "hmac"
    with pytest.raises(AuthenticationError):
        auth.authenticate(
            {"X-MCP-Timestamp": stamp, "X-MCP-Signature": sig, "X-MCP-Body": forged_header_body},
            {"body": forged_header_body},
        )

@pytest.mark.parametrize("claim,value", [("exp", "not-a-number"), ("exp", None), ("nbf", "bad"), ("nbf", [])])
def test_jwt_malformed_exp_and_nbf_raise_authentication_error(claim, value):
    claims = {"sub": "agent", "exp": int(time.time()) + 60}
    claims[claim] = value
    auth = JWTAuthenticator("secret")
    token = _jwt("secret", claims)
    with pytest.raises(AuthenticationError):
        auth.authenticate({"Authorization": f"Bearer {token}"})
