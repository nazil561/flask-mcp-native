import asyncio
import inspect

import pytest
from flask import Flask, abort, jsonify, request, session

from flask_mcp_native import FlaskMCP


def _fn(tool):
    return getattr(tool, "fn", getattr(tool, "func", None))


def _tools(mcp):
    # FastMCP 1.x stores tools on _tool_manager._tools (dict name->Tool)
    mgr = mcp._tool_manager
    if hasattr(mgr, "_tools"):
        return mgr._tools
    # fallback
    return {t.name: t for t in mgr.list_tools()}


def _call(tool, **kwargs):
    fn = _fn(tool)
    return asyncio.run(fn(**kwargs))


def test_get_route_basic():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True)

    @app.route("/ping")
    def ping():
        """Ping."""
        return {"ok": True}

    mcp.discover()
    tools = _tools(mcp)
    assert "ping" in tools
    assert _call(tools["ping"]) == {"ok": True}


def test_url_param_typed():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True)

    @app.route("/user/<int:uid>")
    def user(uid):
        """User."""
        return {"id": uid}

    mcp.discover()
    tools = _tools(mcp)
    sig = inspect.signature(_fn(tools["user"]))
    assert sig.parameters["uid"].annotation is int
    assert _call(tools["user"], uid=5) == {"id": 5}


def test_methods_not_collapsed_get_and_post():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, read_only=False, expose_all=True)

    @app.route("/items", methods=["GET", "POST"])
    def items():
        if request.method == "POST":
            return {"method": "POST", "body": request.get_json(silent=True)}
        return {"method": "GET"}

    mcp.discover()
    names = set(_tools(mcp).keys())
    # must expose both methods (either distinct names or at least POST reachable)
    assert any("post" in n for n in names)
    assert any("get" in n or n == "items" for n in names)
    # call POST
    post_name = [n for n in names if "post" in n][0]
    res = _call(_tools(mcp)[post_name], body={"x": 1})
    assert res["method"] == "POST"
    assert res["body"] == {"x": 1}


def test_before_request_auth_not_bypassed():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True)

    @app.before_request
    def guard():
        abort(403)

    @app.route("/secret")
    def secret():
        return {"secret": "TOPSECRET"}

    mcp.discover()
    res = _call(_tools(mcp)["secret"])
    # must NOT leak secret; must surface error
    assert isinstance(res, dict)
    assert res.get("error") is True
    assert res.get("status_code") == 403
    assert "TOPSECRET" not in str(res)


def test_abort_returns_structured_error_not_exception():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True)

    @app.route("/missing")
    def missing():
        abort(404)

    mcp.discover()
    res = _call(_tools(mcp)["missing"])
    assert isinstance(res, dict)
    assert res.get("status_code") == 404
    assert res.get("error") is True


def test_status_code_preserved_for_non_200():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, read_only=False, expose_all=True)

    @app.route("/created", methods=["POST"])
    def created():
        return {"x": 1}, 201

    mcp.discover()
    tools = _tools(mcp)
    # find the POST tool
    name = [n for n in tools if "created" in n][0]
    res = _call(tools[name], body={})
    assert isinstance(res, dict)
    assert res.get("status_code") == 201
    assert res.get("body") == {"x": 1}


def test_post_without_body_does_not_415():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, read_only=False, expose_all=True)

    @app.route("/echo", methods=["POST"])
    def echo():
        payload = request.get_json(silent=True)
        return {"got": payload}

    mcp.discover()
    name = [n for n in _tools(mcp) if "echo" in n][0]
    res = _call(_tools(mcp)[name])  # no body
    assert isinstance(res, dict)
    assert res.get("status_code", 200) < 400
    assert res.get("got") is None


def test_query_params_supported():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True)

    @app.route("/search")
    def search():
        return {"q": request.args.get("q"), "limit": request.args.get("limit")}

    mcp.discover()
    tools = _tools(mcp)
    sig = inspect.signature(_fn(tools["search"]))
    assert "query" in sig.parameters
    res = _call(tools["search"], query={"q": "hello", "limit": "2"})
    assert res == {"q": "hello", "limit": "2"}


def test_blueprint_name_sanitized():
    from flask import Blueprint
    app = Flask(__name__)
    bp = Blueprint("admin", __name__)

    @bp.route("/wipe")
    def wipe():
        return {"ok": True}

    app.register_blueprint(bp)
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True)
    mcp.discover()
    names = list(_tools(mcp).keys())
    assert any("wipe" in n for n in names)
    assert all("." not in n for n in names)


def test_include_allowlist():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, include=["public"])

    @app.route("/public")
    def public():
        return {"ok": True}

    @app.route("/secret")
    def secret():
        return {"no": True}

    mcp.discover()
    names = set(_tools(mcp).keys())
    assert "public" in names
    assert "secret" not in names


def test_exclude():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, exclude=["secret"], expose_all=True)

    @app.route("/public")
    def public():
        return {"ok": True}

    @app.route("/secret")
    def secret():
        return {"no": True}

    mcp.discover()
    names = set(_tools(mcp).keys())
    assert "public" in names
    assert "secret" not in names


def test_read_only_skips_mutations():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, read_only=True, expose_all=True)

    @app.route("/items", methods=["GET", "POST"])
    def items():
        return {"ok": True}

    mcp.discover()
    names = list(_tools(mcp).keys())
    assert all("post" not in n.lower() for n in names)
    assert len(names) == 1

def test_default_read_only_blocks_mutations():
    app = Flask(__name__)
    mcp = FlaskMCP(app, expose_all=True)  # default read_only=True

    @app.route("/items", methods=["GET", "POST"])
    def items():
        return {"ok": True}

    mcp.discover()
    names = list(_tools(mcp).keys())
    assert any("items" in n for n in names)
    assert all("post" not in n.lower() for n in names)


def test_session_persists_across_tool_calls():
    app = Flask(__name__)
    app.secret_key = "test-secret"
    mcp = FlaskMCP(app, auto_discover=False, read_only=False, expose_all=True)

    @app.route("/login", methods=["POST"])
    def login():
        session["u"] = "nazil"
        return {"ok": True}

    @app.route("/me")
    def me():
        return {"u": session.get("u")}

    mcp.discover()
    tools = _tools(mcp)
    login_name = [n for n in tools if "login" in n][0]
    assert _call(tools[login_name], body={}) == {"ok": True}
    assert _call(tools["me"]) == {"u": "nazil"}


def test_discover_is_idempotent_no_duplicate_tools():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True)

    @app.route("/ping")
    def ping():
        return {"ok": True}

    mcp.discover()
    mcp.discover()
    mcp.discover()
    names = list(_tools(mcp).keys())
    assert names.count("ping") == 1


def test_manual_tool_name_sanitized_and_conflict_rejected():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True)

    @mcp.tool(name="bad.name")
    def f():
        return 1

    names = list(_tools(mcp).keys())
    assert "bad.name" not in names
    assert "bad_name" in names

    with pytest.raises(ValueError):
        @mcp.tool(name="bad.name")
        def g():
            return 2


def test_query_annotation_is_dict():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True)

    @app.route("/s")
    def s():
        return {"ok": True}

    mcp.discover()
    sig = inspect.signature(_fn(_tools(mcp)["s"]))
    assert sig.parameters["query"].annotation is dict

def test_default_discover_requires_allowlist_or_expose_all():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False)

    @app.route("/ping")
    def ping():
        return {"ok": True}

    with pytest.raises(ValueError):
        mcp.discover()


def test_empty_include_exposes_nothing():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, include=[])

    @app.route("/ping")
    def ping():
        return {"ok": True}

    mcp.discover()
    assert list(_tools(mcp).keys()) == []


def test_expose_all_allows_discovery_without_include():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True)

    @app.route("/ping")
    def ping():
        return {"ok": True}

    mcp.discover()
    assert "ping" in _tools(mcp)


def test_response_truncation():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True, max_response_bytes=1024)

    @app.route("/big")
    def big():
        return {"blob": "x" * 5000}

    mcp.discover()
    res = _call(_tools(mcp)["big"])
    assert isinstance(res, dict)
    assert res.get("truncated") is True
    assert res.get("status_code") == 200

def test_authorize_hook_denies_call():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True, authorize=lambda ctx: False)

    @app.route("/secret")
    def secret():
        return {"secret": "x"}

    mcp.discover()
    res = _call(_tools(mcp)["secret"])
    assert res["error"] is True
    assert res["status_code"] == 403


def test_rate_limit_blocks_excess_calls():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True, rate_limit_per_minute=2)

    @app.route("/ping")
    def ping():
        return {"ok": True}

    mcp.discover()
    tool = _tools(mcp)["ping"]
    assert _call(tool) == {"ok": True}
    assert _call(tool) == {"ok": True}
    res = _call(tool)
    assert res["error"] is True
    assert res["status_code"] == 429


def test_confirm_mutations_blocks_mutating_method():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True, read_only=False, confirm_mutations=lambda ctx: False)

    @app.route("/do", methods=["POST"])
    def do():
        return {"ok": True}

    mcp.discover()
    name = [n for n in _tools(mcp) if "do" in n][0]
    res = _call(_tools(mcp)[name], body={})
    assert res["error"] is True
    assert res["status_code"] == 400


def test_confirm_mutations_allows_when_confirmed():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True, read_only=False, confirm_mutations=lambda ctx: True)

    @app.route("/do", methods=["POST"])
    def do():
        return {"ok": True}

    mcp.discover()
    name = [n for n in _tools(mcp) if "do" in n][0]
    res = _call(_tools(mcp)[name], body={})
    assert res == {"ok": True}


def test_form_and_headers_supported():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True, read_only=False)

    @app.route("/submit", methods=["POST"])
    def submit():
        return {"name": request.form.get("name"), "ua": request.headers.get("X-Test")}

    mcp.discover()
    name = [n for n in _tools(mcp) if "submit" in n][0]
    res = _call(_tools(mcp)[name], form={"name": "nazil"}, headers={"X-Test": "1"})
    assert res == {"name": "nazil", "ua": "1"}

def test_rate_limit_per_tool_scope():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True, rate_limit_per_minute=1, rate_limit_scope="tool")

    @app.route("/a")
    def a():
        return {"a": True}

    @app.route("/b")
    def b():
        return {"b": True}

    mcp.discover()
    tools = _tools(mcp)
    assert _call(tools["a"]) == {"a": True}
    assert _call(tools["b"]) == {"b": True}  # separate bucket
    res = _call(tools["a"])
    assert res["status_code"] == 429


def test_require_mutation_confirmation_fail_closed():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True, read_only=False, require_mutation_confirmation=True)

    @app.route("/do", methods=["POST"])
    def do():
        return {"ok": True}

    mcp.discover()
    name = [n for n in _tools(mcp) if "do" in n][0]
    res = _call(_tools(mcp)[name], body={})
    assert res["error"] is True
    assert res["status_code"] == 400
    assert "confirmation" in str(res["body"]).lower()

def test_custom_rate_limiter_blocks():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True, rate_limiter=lambda ctx: False)

    @app.route("/ping")
    def ping():
        return {"ok": True}

    mcp.discover()
    res = _call(_tools(mcp)["ping"])
    assert res["error"] is True
    assert res["status_code"] == 429


def test_include_mutating_route_needs_read_only_false():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, include=["do"], expose_all=True)

    @app.route("/do", methods=["POST"])
    def do():
        return {"ok": True}

    mcp.discover()
    assert not any("do" in n for n in _tools(mcp))

    app2 = Flask(__name__)
    mcp2 = FlaskMCP(app2, auto_discover=False, include=["do"], read_only=False)

    @app2.route("/do", methods=["POST"], endpoint="do")
    def do2():
        return {"ok": True}

    mcp2.discover()
    assert any("do" in n for n in _tools(mcp2))


def test_raw_data_argument_supported():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True, read_only=False)

    @app.route("/raw", methods=["POST"])
    def raw():
        return {"body": request.get_data(as_text=True)}

    mcp.discover()
    name = [n for n in _tools(mcp) if "raw" in n][0]
    res = _call(_tools(mcp)[name], data="hello=world")
    assert res == {"body": "hello=world"}


def test_manual_only_default_discovery_does_not_require_allowlist():
    app = Flask(__name__)
    mcp = FlaskMCP(app)

    @mcp.tool
    def local():
        return 1

    mcp._ensure_discovered()
    assert "local" in _tools(mcp)


def test_init_app_rebind_refreshes_route_tool_metadata():
    app1 = Flask("one")
    app2 = Flask("two")
    mcp = FlaskMCP(app1, auto_discover=False, expose_all=True)

    @app1.route("/ping", endpoint="ping")
    def ping1():
        """APP1 ping."""
        return {"from": "app1"}

    mcp.discover()
    mcp.init_app(app2)

    @app2.route("/ping", endpoint="ping")
    def ping2():
        """APP2 ping."""
        return {"from": "app2"}

    mcp.discover()
    tools = _tools(mcp)
    assert "ping" in tools
    assert _call(tools["ping"]) == {"from": "app2"}
    description = getattr(tools["ping"], "description", "") or ""
    assert "APP1" not in description
    assert "APP2" in description


def test_init_app_preserves_manual_tools():
    app1 = Flask("one")
    app2 = Flask("two")
    mcp = FlaskMCP(app1, auto_discover=False, expose_all=True)

    @mcp.tool
    def local():
        return 7

    @app1.route("/ping")
    def ping():
        return {"from": "app1"}

    mcp.discover()
    mcp.init_app(app2)
    assert "local" in _tools(mcp)
    assert "ping" not in _tools(mcp)


def test_hook_context_includes_payload():
    seen = {}

    def authorize(ctx):
        seen.update(ctx)
        return True

    app = Flask(__name__)
    mcp = FlaskMCP(
        app,
        auto_discover=False,
        expose_all=True,
        read_only=False,
        authorize=authorize,
    )

    @app.route("/submit", methods=["POST"])
    def submit():
        return {"ok": True}

    mcp.discover()
    name = [n for n in _tools(mcp) if "submit" in n][0]
    res = _call(
        _tools(mcp)[name],
        body={"a": 1},
        form={"b": 2},
        data="raw",
        headers={"X-Test": "3"},
    )
    assert res == {"ok": True}
    assert seen["body"] == {"a": 1}
    assert seen["form"] == {"b": 2}
    assert seen["data"] == "raw"
    assert seen["headers"] == {"X-Test": "3"}
    assert seen["has_body"] is True


def test_describe_returns_manifest():
    app = Flask(__name__)
    mcp = FlaskMCP(app, name="demo", auto_discover=False, expose_all=True)

    @app.route("/users/<int:uid>")
    def get_user(uid):
        return {"id": uid}

    @mcp.tool
    def ping(x: int) -> int:
        return x

    mcp.discover()
    manifest = mcp.describe()

    assert manifest["name"] == "demo"
    assert manifest["version"]
    assert manifest["read_only"] is True
    assert manifest["expose_all"] is True
    names = [t["name"] for t in manifest["tools"]]
    assert names == ["get_user", "ping"]
    route = manifest["tools"][0]
    assert route["source"] == "route"
    assert route["method"] == "GET"
    assert route["rule"] == "/users/<int:uid>"
    assert route["parameters"]["uid"] == "int"
    assert route["input_schema"]["type"] == "object"
    manual = manifest["tools"][1]
    assert manual["source"] == "manual"
    assert manual["input_schema"]["properties"]["x"]["type"] == "integer"


def test_typed_query_and_body_schema_inferred():
    from typing_extensions import TypedDict

    class Item(TypedDict):
        name: str
        count: int

    app = Flask(__name__)
    mcp = FlaskMCP(app, name="demo", auto_discover=False, expose_all=True, read_only=False)

    @app.route("/search")
    def search(limit: int = 5, name: str = "x"):
        return {"limit": request.args.get("limit"), "name": request.args.get("name")}

    @app.route("/items", methods=["POST"])
    def create(body: Item = None):
        return request.get_json(silent=True)

    mcp.discover()
    manifest = {t["name"]: t for t in mcp.describe()["tools"]}

    search_schema = manifest["search"]["input_schema"]["properties"]
    assert "limit" in search_schema
    assert "name" in search_schema
    if "type" in search_schema["limit"]:
        assert search_schema["limit"]["type"] == "integer"
    if "type" in search_schema["name"]:
        assert search_schema["name"]["type"] == "string"

    create_schema = manifest["create"]["input_schema"]
    assert "body" in create_schema.get("properties", {})

    tools = _tools(mcp)
    assert _call(tools["search"], limit=10, name="nazil") == {"limit": "10", "name": "nazil"}
    assert _call(tools["create"], body={"name": "a", "count": 1}) == {"name": "a", "count": 1}

def test_namespace_blueprints_names_and_collision():
    from flask import Blueprint
    app = Flask(__name__)
    bp = Blueprint("users", __name__)

    @bp.route("/items", methods=["GET", "POST"])
    def items():
        return {"ok": True, "method": request.method}

    app.register_blueprint(bp, url_prefix="/users")
    mcp = FlaskMCP(app, auto_discover=False, read_only=False, expose_all=True, namespace_blueprints=True)
    mcp.discover()
    names = set(_tools(mcp).keys())
    assert any(n.startswith("users.items") for n in names)
    assert sum(1 for n in names if n.startswith("users.items")) == 2


def test_glob_include_exclude_patterns():
    from flask import Blueprint
    app = Flask(__name__)
    api = Blueprint("api", __name__)

    @api.route("/users")
    def users_list():
        return []

    @api.route("/admin")
    def admin_list():
        return []

    app.register_blueprint(api)
    mcp = FlaskMCP(app, auto_discover=False, include=["api.users*"], exclude=["api.admin*"])
    mcp.discover()
    names = set(_tools(mcp).keys())
    assert any("users" in n for n in names)
    assert not any("admin" in n for n in names)


def test_schema_provider_explicit_type_hint():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True, schema_provider="type-hint")

    @app.route("/s")
    def s(limit: int = 1):
        return {"limit": limit}

    mcp.discover()
    manifest = {t["name"]: t for t in mcp.describe()["tools"]}
    props = manifest["s"].get("input_schema", {}).get("properties", {})
    assert "limit" in props


def test_otel_span_wrapper_is_noop_safe():
    from flask_mcp_native.extension import _start_otel_span, _otel_span_wrapper
    span = _start_otel_span("test.span", {"k": "v"})
    wrapped = _otel_span_wrapper(span)
    wrapped.set_attribute("a", 1)
    wrapped.end()
    assert wrapped is not None

def test_context_propagation_maps_headers_to_g():
    from flask import g

    app = Flask(__name__)
    mcp = FlaskMCP(
        app,
        auto_discover=False,
        expose_all=True,
        context_propagation={"g.mcp_agent": "X-MCP-Agent", "g.mcp_session": "X-MCP-Session"},
    )

    @app.route("/who")
    def who():
        return {"agent": getattr(g, "mcp_agent", None), "session": getattr(g, "mcp_session", None)}

    mcp.discover()
    res = _call(_tools(mcp)["who"], headers={"X-MCP-Agent": "claude", "X-MCP-Session": "s1"})
    assert res == {"agent": "claude", "session": "s1"}

def test_blinker_signal_refreshes_route_tools():
    app = Flask("blinker-signal")
    mcp = FlaskMCP(
        app,
        name="blinker-signal",
        include=["signal_user", "signal_extra"],
        hot_reload=True,
    )

    @app.get("/signal_user")
    def signal_user():
        return {"name": "A"}

    mcp.discover()
    before = {t["name"] for t in mcp.list_tools()}

    @app.get("/signal_extra")
    def signal_extra():
        return {"extra": True}

    mcp.notify_routes_changed()
    after = {t["name"] for t in mcp.list_tools()}
    assert "signal_user" in before
    assert "signal_extra" not in before
    assert "signal_extra" in after


def test_hot_reload_discovers_new_routes():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True, hot_reload=True)

    @app.route("/one")
    def one():
        return {"n": 1}

    mcp.discover()
    assert "one" in _tools(mcp)

    @app.route("/two")
    def two():
        return {"n": 2}

    # trigger before_request hook which checks url map signature
    with app.test_client() as c:
        c.get("/one")
    assert "two" in _tools(mcp)
    assert _call(_tools(mcp)["two"]) == {"n": 2}


def test_custom_url_converter_is_typed_as_string_fallback():
    from werkzeug.routing import BaseConverter

    class UpperConverter(BaseConverter):
        def to_python(self, value):
            return value.upper()
        def to_url(self, value):
            return str(value)

    app = Flask(__name__)
    app.url_map.converters["upper"] = UpperConverter
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True)

    @app.route("/u/<upper:name>")
    def upper(name):
        return {"name": name}

    mcp.discover()
    sig = inspect.signature(_fn(_tools(mcp)["upper"]))
    assert sig.parameters["name"].annotation is str
    # converter runs (uppercases) and tool call still succeeds
    assert _call(_tools(mcp)["upper"], name="nazil") == {"name": "NAZIL"}


def test_methodview_grouping_exposes_methods():
    from flask.views import MethodView

    app = Flask(__name__)

    class Item(MethodView):
        def get(self):
            return {"method": "GET"}

        def post(self):
            return {"method": "POST"}

    app.add_url_rule("/item", view_func=Item.as_view("item"))
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True, read_only=False)
    mcp.discover()
    tools = _tools(mcp)
    assert "get_item" in tools
    assert "post_item" in tools
    assert _call(tools["get_item"]) == {"method": "GET"}
    assert _call(tools["post_item"]) == {"method": "POST"}


def test_wsgi_middleware_header_reaches_view():
    class Middleware:
        def __init__(self, app):
            self.app = app

        def __call__(self, environ, start_response):
            environ["HTTP_X_MIDDLEWARE"] = "outer"
            return self.app(environ, start_response)

    app = Flask(__name__)
    app.wsgi_app = Middleware(app.wsgi_app)
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True)

    @app.route("/mw")
    def mw():
        return {"v": request.headers.get("X-MIDDLEWARE")}

    mcp.discover()
    assert _call(_tools(mcp)["mw"]) == {"v": "outer"}


def test_policy_denies_by_tool_pattern():
    app = Flask(__name__)
    mcp = FlaskMCP(
        app,
        auto_discover=False,
        expose_all=True,
        policies=[{"tool": "secret", "deny": True, "message": "blocked"}],
    )

    @app.route("/secret")
    def secret():
        return {"never": True}

    mcp.discover()
    result = _call(_tools(mcp)["secret"])
    assert result["status_code"] == 403
    assert result["body"] == "blocked"


def test_mock_fixtures_and_snapshot():
    app = Flask(__name__)
    mcp = FlaskMCP(
        app,
        auto_discover=False,
        expose_all=True,
        mode="mock",
        fixtures={"ping": {"ok": "fixture"}},
        record_calls=True,
    )

    @app.route("/ping")
    def ping():
        raise AssertionError("view must not run in mock mode")

    mcp.discover()
    assert _call(_tools(mcp)["ping"]) == {"ok": "fixture"}
    snap = mcp.snapshot()
    assert snap["mode"] == "mock"
    assert snap["calls"]
    assert snap["calls"][0]["source"] == "mock"
    assert snap["calls"][0]["tool"] == "ping"


def test_token_budget_per_tool():
    app = Flask(__name__)
    mcp = FlaskMCP(
        app,
        auto_discover=False,
        expose_all=True,
        token_budget_per_tool={"big": 10},
        token_counter=lambda text: len(text),
    )

    @app.route("/big")
    def big():
        return {"data": "x" * 100}

    mcp.discover()
    result = _call(_tools(mcp)["big"])
    assert result["status_code"] == 413
    assert result["budget"] == 10
    assert result["tokens"] > 10


def test_audit_log_callable_receives_structured_event():
    events = []
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True, audit_log=events.append)

    @app.route("/audited")
    def audited():
        return {"ok": True}

    mcp.discover()
    _call(_tools(mcp)["audited"])
    assert events
    assert events[-1]["tool"] == "audited"
    assert events[-1]["status_code"] == 200
    assert "duration_ms" in events[-1]


def test_openapi_export_and_contract():
    app = Flask(__name__)
    mcp = FlaskMCP(
        app,
        auto_discover=False,
        expose_all=True,
        contracts={"user": {"sla_ms": 100}},
    )

    @app.route("/user/<int:uid>")
    def user(uid):
        return {"uid": uid}

    mcp.discover()
    doc = mcp.openapi(title="test")
    assert doc["openapi"] == "3.0.3"
    assert doc["info"]["title"] == "test"
    assert "/user/{uid}" in doc["paths"]
    assert doc["paths"]["/user/{uid}"]["get"]["parameters"][0]["name"] == "uid"
    assert mcp.list_tools()[0]["contract"] == {"sla_ms": 100}


def test_composite_tool_dry_run_and_rollback():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True)

    @app.route("/a")
    def a():
        return {"a": 1}

    @app.route("/b")
    def b():
        return {"b": 2}

    mcp.discover()
    mcp.compose("both", [{"tool": "a"}, {"tool": "b"}])
    dry = _call(_tools(mcp)["both"], dry_run=True)
    assert dry["dry_run"] is True
    assert dry["steps"][0]["tool"] == "a"
    real = _call(_tools(mcp)["both"])
    assert real["ok"] is True
    assert real["steps"][0]["result"] == {"a": 1}
    assert real["steps"][1]["result"] == {"b": 2}


def test_replay_recorded_call():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True, record_calls=True)

    @app.route("/echo")
    def echo():
        return {"q": request.args.get("q")}

    mcp.discover()
    assert _call(_tools(mcp)["echo"], query={"q": "first"}) == {"q": "first"}
    replayed = asyncio.run(mcp.replay(overrides={"query": {"q": "second"}}))
    assert replayed == {"q": "second"}


def test_smorest_schema_provider_reads_view_schema_attribute():
    app = Flask(__name__)
    mcp = FlaskMCP(
        app,
        auto_discover=False,
        expose_all=True,
        read_only=False,
        schema_provider="smorest",
    )

    @app.route("/smorest", methods=["POST"])
    def smorest_view(body):
        return body

    smorest_view.__schema__ = {
        "type": "object",
        "properties": {"name": {"type": "string"}},
        "required": ["name"],
    }
    mcp.discover()
    meta = next(t for t in mcp.list_tools() if t.get("endpoint") == "smorest_view")
    assert meta["schema_provider"] == "smorest"
    assert "name" in meta["input_schema"]["properties"]


def test_restx_schema_provider_reads_apidoc_expect():
    app = Flask(__name__)
    mcp = FlaskMCP(
        app,
        auto_discover=False,
        expose_all=True,
        read_only=False,
        schema_provider="restx",
    )

    @app.route("/restx", methods=["POST"])
    def restx_view(body):
        return body

    restx_view.__apidoc__ = {
        "expect": [{"type": "object", "properties": {"id": {"type": "integer"}}}]
    }
    mcp.discover()
    meta = next(t for t in mcp.list_tools() if t.get("endpoint") == "restx_view")
    assert meta["schema_provider"] == "restx"
    assert "id" in meta["input_schema"]["properties"]


def test_context_propagation_works_with_flask_login_required_and_current_user():
    import pytest
    flask_login = pytest.importorskip("flask_login")
    from flask import g, request, session

    app = Flask(__name__)
    app.secret_key = "test-secret"

    class User(flask_login.UserMixin):
        def __init__(self, user_id):
            self.id = user_id

    # Set the test session before Flask-Login's user-loading hook runs.
    @app.before_request
    def set_test_user():
        user_id = request.headers.get("X-Test-User")
        if user_id:
            session["_user_id"] = user_id
            session["_fresh"] = True

    login_manager = flask_login.LoginManager(app)
    login_manager.user_loader(lambda user_id: User(user_id))

    @app.get("/private-context")
    @flask_login.login_required
    def private_context():
        return {"user": flask_login.current_user.get_id(), "agent": g.mcp_agent}

    mcp = FlaskMCP(app, include=["private_context"], context_propagation={"g.mcp_agent": "X-Agent"})
    mcp.discover()
    result = _call(_tools(mcp)["private_context"], headers={"X-Test-User": "alice", "X-Agent": "agent-7"})
    assert result == {"user": "alice", "agent": "agent-7"}


def test_replay_of_mutating_route_requires_explicit_opt_in():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False, expose_all=True, read_only=False, record_calls=True)

    @app.post("/mutate")
    def mutate():
        return {"ok": True}

    mcp.discover()
    tool = _tools(mcp)["mutate"]
    assert _call(tool, body={"value": 1}) == {"ok": True}
    with pytest.raises(PermissionError, match="allow_mutations=True"):
        asyncio.run(mcp.replay())
    assert asyncio.run(mcp.replay(allow_mutations=True)) == {"ok": True}
