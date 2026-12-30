import inspect

import pytest
from flask import Flask, g, request, session

from flask_mcp_native import (
    Branch,
    BranchDiff,
    CommitDeniedError,
    FlaskMCP,
)


def _app_and_mcp(**kwargs):
    app = Flask(__name__)
    app.secret_key = "test-secret"

    @app.post("/setsession")
    def setsession():
        session["user"] = request.get_json().get("user")
        return {"user": session["user"]}

    @app.get("/whoami")
    def whoami():
        return {"user": session.get("user")}

    @app.get("/setg")
    def setg():
        g.agent = request.args.get("agent", "")
        return {"agent": g.agent}

    @app.get("/getg")
    def getg():
        return {"agent": getattr(g, "agent", "none")}

    options = {"include": ["*"], "read_only": False, "branchable": True}
    options.update(kwargs)
    mcp = FlaskMCP(app, **options)
    return app, mcp


class FakeStateAdapter:
    def __init__(self):
        self.snapshots = 0
        self.restores = 0
        self.applies = 0
        self.payload = {"revision": 1}

    def snapshot(self):
        self.snapshots += 1
        return dict(self.payload)

    def restore(self, snapshot):
        self.restores += 1
        self.payload = dict(snapshot)

    def apply(self, snapshot):
        self.applies += 1
        self.payload = dict(snapshot)

    def changes(self):
        return {"revision": self.payload["revision"]}


class FakeSideEffectInterceptor:
    def __init__(self):
        self.recorded = []
        self.replayed = None
        self.discards = 0

    def record(self, event):
        self.recorded.append(dict(event))

    def events(self):
        return list(self.recorded)

    def replay(self, events):
        self.replayed = [dict(event) for event in events]

    def discard(self):
        self.discards += 1
        self.recorded = []


def test_branching_disabled_by_default():
    app = Flask(__name__)

    @app.get("/ping")
    def ping():
        return {"ok": True}

    mcp = FlaskMCP(app, include=["*"])
    with pytest.raises(RuntimeError):
        mcp.branch("disabled")


def test_branch_metadata_and_parent():
    _, mcp = _app_and_mcp()
    first = mcp.branch()
    assert isinstance(first, Branch)
    assert isinstance(first.id, str) and first.id
    assert isinstance(first.name, str) and first.name
    assert first.created_at.tzinfo is not None
    assert first.parent is None
    child = mcp.branch("child", parent=first.id)
    assert child.parent == first.id


def test_fork_is_isolated_and_commit_applies_to_trunk():
    _, mcp = _app_and_mcp()
    assert mcp.call("setsession", body={"user": "trunk"}) == {"user": "trunk"}

    branch = mcp.branch("sim-1")
    result = mcp.call("setsession", branch=branch.id, body={"user": "branch"})
    assert result == {"user": "branch"}
    assert not inspect.isawaitable(result)

    assert mcp.call("whoami", branch=branch.id) == {"user": "branch"}
    assert mcp.call("whoami") == {"user": "trunk"}

    diff = mcp.diff(branch.id)
    assert isinstance(diff, BranchDiff)
    assert diff.branch_id == branch.id
    assert diff.name == branch.name
    assert diff.mutations["cookies_changed"] is True
    assert diff.changed is True
    assert diff.to_dict()["branch_id"] == branch.id

    mcp.commit(branch.id)
    assert branch.state == "committed"
    assert mcp.call("whoami") == {"user": "branch"}


def test_rewind_restores_branch_and_is_noop_when_done():
    _, mcp = _app_and_mcp()
    mcp.call("setsession", body={"user": "trunk"})
    branch = mcp.branch("sim-2")
    mcp.call("setsession", branch=branch.id, body={"user": "branch"})

    mcp.rewind(branch.id)
    assert branch.state == "rewound"
    assert mcp.call("whoami", branch=branch.id) == {"user": "trunk"}

    mcp.rewind(branch.id)
    assert branch.state == "rewound"


def test_close_branch_unregisters_and_frees_memory():
    _, mcp = _app_and_mcp()
    branch = mcp.branch("sim-3")
    mcp.close_branch(branch.id)
    assert branch.state == "closed"
    with pytest.raises(ValueError):
        mcp.diff(branch.id)


def test_commit_authorize_denial_leaves_trunk_unchanged():
    _, mcp = _app_and_mcp(commit_authorize=lambda ctx, diff: False)
    mcp.call("setsession", body={"user": "trunk"})
    branch = mcp.branch("sim-4")
    mcp.call("setsession", branch=branch.id, body={"user": "branch"})

    with pytest.raises(CommitDeniedError):
        mcp.commit(branch.id)
    assert branch.state == "active"
    assert mcp.call("whoami") == {"user": "trunk"}


def test_commit_authorize_receives_ctx_and_diff():
    seen = {}

    def authorize(ctx, diff):
        seen["ctx"] = ctx
        seen["diff"] = diff
        return True

    _, mcp = _app_and_mcp(commit_authorize=authorize)
    branch = mcp.branch("sim-5")
    mcp.call("setsession", branch=branch.id, body={"user": "branch"})
    mcp.commit(branch.id)
    assert seen["ctx"]["branch_id"] == branch.id
    assert isinstance(seen["diff"], BranchDiff)


def test_state_adapter_snapshot_restore_and_apply():
    adapter = FakeStateAdapter()
    _, mcp = _app_and_mcp(state_adapter=adapter)

    branch = mcp.branch("sim-6")
    assert adapter.snapshots == 1
    mcp.rewind(branch.id)
    assert adapter.restores == 1

    committed = mcp.branch("sim-7")
    mcp.commit(committed.id)
    assert adapter.applies == 1
    # Two branch snapshots plus one pre-commit rollback snapshot.
    assert adapter.snapshots == 3


def test_side_effect_interceptor_records_replays_and_discards():
    interceptor = FakeSideEffectInterceptor()
    _, mcp = _app_and_mcp(side_effect_interceptor=interceptor)

    branch = mcp.branch("sim-8")
    mcp.record_side_effect({"kind": "email", "to": "agent@example.test"})
    diff = mcp.diff(branch.id)
    assert diff.simulated_side_effects == [{"kind": "email", "to": "agent@example.test"}]
    assert diff.risk == "high"
    assert diff.reversible is False

    mcp.commit(branch.id)
    assert interceptor.replayed == [{"kind": "email", "to": "agent@example.test"}]

    other = mcp.branch("sim-9")
    mcp.record_side_effect({"kind": "webhook"})
    mcp.rewind(other.id)
    assert interceptor.discards == 1


def test_branch_local_g_does_not_leak_to_trunk():
    _, mcp = _app_and_mcp()
    branch = mcp.branch("sim-10")

    assert mcp.call("setg", branch=branch.id, query={"agent": "branch"}) == {"agent": "branch"}
    assert mcp.call("getg", branch=branch.id) == {"agent": "branch"}
    assert mcp.call("getg") == {"agent": "none"}

    diff = mcp.diff(branch.id)
    assert diff.mutations["g_changed"] is True
    assert "agent" in diff.mutations["g_created"]
