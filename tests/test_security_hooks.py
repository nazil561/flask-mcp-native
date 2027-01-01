import asyncio
from flask import Flask, g

from flask_mcp_native import AgentIdentity, FlaskMCP


def _tool(mcp, name):
    manager = mcp._tool_manager
    tools = manager._tools if hasattr(manager, "_tools") else {t.name: t for t in manager.list_tools()}
    return tools[name]


def _call(tool, **kwargs):
    fn = getattr(tool, "fn", getattr(tool, "func", None))
    return asyncio.run(fn(**kwargs))


class GoodAuthenticator:
    def authenticate(self, headers, environ=None):
        if headers.get("X-Token") != "valid":
            raise ValueError("invalid")
        return AgentIdentity("verified-agent", method="test")


def test_authentication_precedes_authorization_rate_limit_and_mutation():
    app = Flask(__name__)
    calls = []
    mcp = FlaskMCP(app, include=["write"], read_only=False,
                   authenticator=GoodAuthenticator(),
                   authorize=lambda ctx: calls.append(("authorize", ctx["agent_identity"].subject)) or True,
                   rate_limiter=lambda ctx: calls.append(("rate", ctx["agent_identity"].subject)) or True,
                   confirm_mutations=lambda ctx: calls.append(("confirm", ctx["agent_identity"].subject)) or True)

    @app.post("/write")
    def write():
        return {"ok": True, "agent": g.mcp_agent_identity.subject}

    mcp.discover()
    tool = _tool(mcp, "write")
    denied = _call(tool, headers={"X-Token": "bad"})
    assert denied["status_code"] == 401
    assert calls == []
    result = _call(tool, headers={"X-Token": "valid"})
    assert result["agent"] == "verified-agent"
    assert [item[0] for item in calls] == ["authorize", "rate", "confirm"]


def test_untrusted_header_cannot_set_verified_identity():
    app = Flask(__name__)
    mcp = FlaskMCP(app, include=["who"], context_propagation={"g.mcp_agent_identity": "X-Fake"})

    @app.get("/who")
    def who():
        return {"identity": getattr(g, "mcp_agent_identity", None)}

    mcp.discover()
    result = _call(_tool(mcp, "who"), headers={"X-Fake": "attacker"})
    assert result["identity"] is None


def test_authorize_exception_fails_closed_without_leaking_exception():
    app = Flask(__name__)
    mcp = FlaskMCP(app, include=["read"], authorize=lambda ctx: (_ for _ in ()).throw(RuntimeError("secret detail")))

    @app.get("/read")
    def read():
        return {"ok": True}

    mcp.discover()
    result = _call(_tool(mcp, "read"))
    assert result["status_code"] == 403
    assert "secret detail" not in result["body"]


def test_mtls_authenticator_receives_trusted_wsgi_environ():
    from flask_mcp_native.auth import WSGIMTLSAuthenticator

    app = Flask(__name__)
    trusted_environ = {
        "SSL_CLIENT_VERIFY": "SUCCESS",
        "SSL_CLIENT_S_DN": "CN=trusted-agent",
        "PATH_INFO": "/must-not-be-forwarded",
    }
    mcp = FlaskMCP(
        app,
        include=["who"],
        authenticator=WSGIMTLSAuthenticator(),
        trusted_wsgi_environ=lambda: trusted_environ,
    )

    @app.get("/who")
    def who():
        return {"identity": g.mcp_agent_identity.subject}

    mcp.discover()
    result = _call(_tool(mcp, "who"))
    assert result["identity"] == "CN=trusted-agent"


def test_custom_api_key_and_hmac_headers_are_redacted_from_audit_log():
    from flask_mcp_native.auth import APIKeyAuthenticator, HMACAuthenticator
    import hashlib
    import hmac as hmac_module
    import time

    app = Flask(__name__)
    events = []
    auth = APIKeyAuthenticator({"top-secret": "agent"}, header="X-Company-Credential")
    mcp = FlaskMCP(app, include=["who"], authenticator=auth, audit_log=events.append)

    @app.get("/who")
    def who():
        return {"ok": True}

    mcp.discover()
    _call(_tool(mcp, "who"), headers={"X-Company-Credential": "top-secret"})
    logged = events[-1]["call"]["headers"]
    assert logged["X-Company-Credential"] == "[REDACTED]"
    assert "top-secret" not in str(logged)

    # HMAC header names are configurable too; both timestamp and signature
    # are credentials and must be hidden from audit output.
    app2 = Flask(__name__)
    events2 = []
    secret = b"shared-secret"
    stamp = str(int(time.time()))
    body = '{"method":"GET","path":"/who","query":{},"body":null,"form":null,"data":null}'
    # The extension signs its canonical auth payload; exercise redaction directly
    # through a recording authenticator while still using configured header names.
    class HeaderAuthenticator:
        timestamp_header = "X-Custom-Time"
        signature_header = "X-Custom-Proof"
        def authenticate(self, headers, environ=None):
            return AgentIdentity("agent", method="custom-hmac")

    mcp2 = FlaskMCP(app2, include=["who2"], authenticator=HeaderAuthenticator(), audit_log=events2.append)

    @app2.get("/who")
    def who2():
        return {"ok": True}

    mcp2.discover()
    _call(_tool(mcp2, "who2"), headers={"X-Custom-Time": stamp, "X-Custom-Proof": "signature-secret"})
    logged2 = events2[-1]["call"]["headers"]
    assert logged2["X-Custom-Time"] == "[REDACTED]"
    assert logged2["X-Custom-Proof"] == "[REDACTED]"
    assert "signature-secret" not in str(logged2)


def test_rate_limiter_exception_fails_closed_without_leaking_details():
    app = Flask(__name__)
    mcp = FlaskMCP(
        app,
        include=["read"],
        rate_limiter=lambda ctx: (_ for _ in ()).throw(RuntimeError("private backend secret")),
    )

    @app.get("/read")
    def read():
        return {"ok": True}

    mcp.discover()
    result = _call(_tool(mcp, "read"))
    assert result["status_code"] == 429
    assert "private backend secret" not in result["body"]


def test_expose_all_warns_at_startup():
    import pytest
    app = Flask(__name__)
    with pytest.warns(UserWarning, match="expose_all=True"):
        FlaskMCP(app, auto_discover=False, expose_all=True)
