import asyncio
import json

from flask import Flask

from flask_mcp_native import FlaskMCP
from flask_mcp_native.extension import _safe_audit_value
from flask_mcp_native.telemetry import JSONLTelemetry, siem_event


def _tool(mcp, name):
    manager = mcp._tool_manager
    tools = manager._tools if hasattr(manager, "_tools") else {t.name: t for t in manager.list_tools()}
    return tools[name]


def _call(tool, **kwargs):
    fn = getattr(tool, "fn", getattr(tool, "func", None))
    return asyncio.run(fn(**kwargs))


def test_siem_event_is_metadata_only_and_has_required_fields():
    source = {
        "event": "mcp.tool.call",
        "trace_id": "trace-1",
        "payload_sha256": "abc123",
        "tool": "read",
        "method": "GET",
        "status_code": 200,
        "auth_method": "api_key",
        "hook_decisions": [{"hook": "authorization", "allowed": True}],
        "branch_id": "branch-1",
        "commit_id": "commit-1",
        "policies_applied": [{"index": 0, "action": "allow"}],
        "replay_flags": {"is_replay": False},
        "call": {"body": {"password": "must-not-appear"}},
    }
    event = siem_event(source)
    assert event["trace_id"] == "trace-1"
    assert event["payload_sha256"] == "abc123"
    assert event["branch_id"] == "branch-1"
    assert event["commit_id"] == "commit-1"
    assert "call" not in event
    assert "must-not-appear" not in json.dumps(event)


def test_jsonl_telemetry_falls_back_to_stderr_when_sink_fails(capsys):
    telemetry = JSONLTelemetry(lambda event: (_ for _ in ()).throw(RuntimeError("sink down")))
    telemetry.emit({"event": "mcp.tool.call", "trace_id": "trace-2"})
    captured = capsys.readouterr()
    record = json.loads(captured.err.strip())
    assert record["trace_id"] == "trace-2"


def test_telemetry_emits_trace_hash_auth_hooks_and_branch_metadata():
    app = Flask(__name__)
    events = []
    mcp = FlaskMCP(
        app,
        include=["health"],
        telemetry=events.append,
        authorize=lambda ctx: True,
        record_calls=True,
    )

    @app.get("/health")
    def health():
        return {"ok": True}

    mcp.discover()
    assert _call(_tool(mcp, "health")) == {"ok": True}
    event = events[-1]
    assert event["event"] == "mcp.tool.call"
    assert event["trace_id"]
    assert len(event["payload_sha256"]) == 64
    assert event["hook_decisions"] == [{"hook": "authorization", "allowed": True}]
    assert event["replay_flags"]["is_replay"] is False


def test_replay_is_marked_in_telemetry():
    app = Flask(__name__)
    events = []
    mcp = FlaskMCP(app, include=["health"], telemetry=events.append, record_calls=True)

    @app.get("/health")
    def health():
        return {"ok": True}

    mcp.discover()
    _call(_tool(mcp, "health"))
    asyncio.run(mcp.replay())
    assert events[-1]["replay_flags"]["is_replay"] is True
    assert events[-1]["source"] == "replay"


def test_audit_payload_redacts_sensitive_fields_recursively():
    safe = _safe_audit_value({"profile": {"password": "pw", "display": "ok"}, "access-token": "abc"})
    assert safe == {"profile": {"password": "[REDACTED]", "display": "ok"}, "access-token": "[REDACTED]"}


def test_branch_fork_and_commit_emit_siem_events():
    app = Flask(__name__)
    events = []
    mcp = FlaskMCP(app, include=["health"], branchable=True, telemetry=events.append)

    @app.get("/health")
    def health():
        return {"ok": True}

    mcp.discover()
    branch = mcp.branch("telemetry-branch")
    mcp.commit(branch)
    assert events[0]["event"] == "mcp.branch.fork"
    assert events[0]["branch_id"] == "telemetry-branch"
    assert events[1]["event"] == "mcp.branch.commit"
    assert events[1]["branch_id"] == "telemetry-branch"
    assert events[1]["commit_id"]
