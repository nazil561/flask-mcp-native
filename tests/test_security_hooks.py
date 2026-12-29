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
