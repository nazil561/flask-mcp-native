import json

from flask import Flask

from flask_mcp_native.audit import audit_app, generate_authorize, render_audit


def test_audit_marks_unauthenticated_get_for_review():
    app = Flask(__name__)

    @app.get("/public")
    def public():
        return {"ok": True}

    result = audit_app(app)
    assert result[0]["endpoint"] == "public"
    assert result[0]["status"] == "review"
    assert result[0]["authentication_detected"] is False


def test_authentication_like_hook_name_is_not_proof_of_authentication():
    app = Flask(__name__)

    @app.before_request
    def authentication_guard():
        # A name that sounds security-related does not enforce authentication.
        return None

    @app.get("/private")
    def private():
        return {"ok": True}

    result = audit_app(app)
    assert result[0]["status"] == "review"
    assert result[0]["authentication_detected"] is False


def test_explicitly_configured_auth_hook_is_recognized():
    app = Flask(__name__)

    @app.before_request
    def enforce_agent_auth():
        return None

    @app.get("/private")
    def private():
        return {"ok": True}

    result = audit_app(app, auth_decorators=["enforce_agent_auth"])
    assert result[0]["status"] == "allow"
    assert result[0]["authentication_detected"] is True


def test_audit_marks_mutations_for_review():
    app = Flask(__name__)

    @app.post("/update")
    def update():
        return {"ok": True}

    result = audit_app(app)
    assert result[0]["status"] == "review"
    assert any("mutating" in reason.lower() for reason in result[0]["reasons"])


def test_deep_audit_detects_shell_execution():
    app = Flask(__name__)

    @app.get("/run")
    def run_command():
        import os
        os.system("echo unsafe")
        return {"ok": True}

    result = audit_app(app, deep=True)
    assert result[0]["status"] == "deny"
    assert "shell execution" in result[0]["risks"]


def test_render_and_authorize_are_fail_closed():
    app = Flask(__name__)

    @app.get("/safe")
    def safe():
        return {"ok": True}

    @app.get("/unknown")
    def unknown():
        return {"ok": True}

    audits = audit_app(app)
    rendered = render_audit(audits)
    assert "ENDPOINT" in rendered
    authorize = generate_authorize(audits, app)
    assert authorize({"endpoint": "safe"}) is False
    assert authorize({"endpoint": "unknown"}) is False
    assert authorize({"endpoint": "not_registered"}) is False


def test_audit_recognizes_configured_auth_decorator_source():
    app = Flask(__name__)

    def login_required(fn):
        return fn

    @app.get("/decorated")
    @login_required
    def decorated():
        return {"ok": True}

    result = audit_app(app, auth_decorators=["login_required"])
    assert result[0]["authentication_detected"] is True
    assert result[0]["status"] == "allow"


def test_deep_audit_of_200_routes_completes_within_two_seconds():
    import time

    app = Flask(__name__)
    for index in range(200):
        def view(index=index):
            return {"route": index}
        app.add_url_rule(f"/generated/{index}", endpoint=f"generated_{index}", view_func=view)

    started = time.perf_counter()
    findings = audit_app(app, deep=True)
    elapsed = time.perf_counter() - started
    assert len(findings) == 200
    assert elapsed < 2.0
