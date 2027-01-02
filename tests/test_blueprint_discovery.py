import asyncio
from uuid import UUID

import pytest
from flask import Blueprint, Flask, request
from werkzeug.routing import BaseConverter

from flask_mcp_native import FlaskMCP


@pytest.fixture
def app():
    app = Flask(__name__)
    api = Blueprint("api", __name__, url_prefix="/v1")
    users = Blueprint("users", __name__, url_prefix="/users", static_folder="static")

    @users.get("/<int:uid>")
    def detail(uid):
        return {"id": uid}

    @users.get("/internal")
    def internal():
        pytest.fail("Excluded endpoint was invoked")

    api.register_blueprint(users)
    app.register_blueprint(api)
    app.register_blueprint(api, name="legacy", url_prefix="/v0")
    app.add_url_rule("/other", "api_users_detail", dict)
    app.add_url_rule("/other2", "api_users_detail_extra", dict)
    return app


@pytest.mark.parametrize(
    "include,exclude,expected",
    [
        (["api.users.detail"], [], {"api.users.detail"}),
        (["api.users.*"], ["*.internal"], {"api.users.detail"}),
        (["*.users.d?tail"], ["/v0/*"], {"api.users.detail"}),
        (
            ["/v[01]/users/*"],
            ["*.internal"],
            {"api.users.detail", "legacy.users.detail"},
        ),
        (["api.users.*tail"], [], {"api.users.detail"}),
        (["api.users.*wrong"], [], set()),
        (["api_users_detail"], [], {"api_users_detail"}),
        (["users"], [], set()),
        (["API.*"], [], set()),
        (["/V1/*"], [], set()),
        (["*"], ["*"], set()),
        ([], [], set()),
    ],
)
def test_whole_name_matching_and_exclusion_precedence(app, include, exclude, expected):
    mcp = FlaskMCP(app, include=include, exclude=exclude, expose_all=True)
    assert {tool["endpoint"] for tool in mcp.list_tools()} == expected


def test_discovery_is_stable_for_nested_and_repeated_registrations(app):
    mcp = FlaskMCP(
        app, include=["*.users.*"], exclude=["*.internal"], namespace_blueprints=True
    )
    initial = mcp.list_tools()
    assert [t["name"] for t in initial] == ["api.users.detail", "legacy.users.detail"]
    mcp.discover()
    mcp.notify_routes_changed()
    assert mcp.list_tools() == initial
    assert mcp.call("legacy.users.detail", uid=42) == {"id": 42}
    assert {t.name for t in asyncio.run(mcp.mcp.list_tools())} == {
        t["name"] for t in initial
    }
    with pytest.raises(ValueError, match="Unknown tool"):
        mcp.call("api.users.internal")


def test_skip_non_dispatchable_rules(app):
    app.add_url_rule("/download", "download", dict, build_only=True)
    app.add_url_rule("/moved", "moved", dict, redirect_to="/other")
    app.add_url_rule("/ws", "socket", dict, websocket=True)
    app.add_url_rule("/private/<_key>", "private_param", dict)
    mcp = FlaskMCP(app, expose_all=True)
    tools = mcp.list_tools()
    assert len(tools) == 6
    assert len({t["name"] for t in tools}) == 6
    assert {t["endpoint"] for t in tools}.isdisjoint(
        {
            "download",
            "moved",
            "socket",
            "private_param",
            "static",
            "api.users.static",
            "legacy.users.static",
        }
    )


def test_route_parameters_match_flask_dispatch():
    app = Flask(__name__)

    @app.get(
        "/<int(fixed_digits=3,min=1,max=999):code>/<float:price>/<uuid:uid>/<any(a,b):kind>/<path:slug>"
    )
    def detail(code, price, uid, kind, slug):
        assert isinstance(uid, UUID)
        return {
            "path": request.path,
            "code": code,
            "price": price,
            "kind": kind,
            "slug": slug,
        }

    mcp = FlaskMCP(app, include=["detail"])
    schema = mcp.list_tools()[0]["input_schema"]
    assert schema["properties"]["kind"]["enum"] == ["a", "b"]
    assert schema["properties"]["uid"]["format"] == "uuid"
    assert schema["properties"]["code"]["minimum"] == 1
    assert schema["properties"]["code"]["maximum"] == 999
    assert set(schema["required"]) == {"code", "price", "uid", "kind", "slug"}
    assert {k: schema["properties"][k]["type"] for k in schema["required"]} == {
        "code": "integer",
        "price": "number",
        "uid": "string",
        "kind": "string",
        "slug": "string",
    }
    uid = "cac6b6f0-19bc-4f5b-af88-e2ab68eaa047"
    result = mcp.call("detail", code=7, price=1.5, uid=uid, kind="a", slug="a b/c?#%")
    assert result["path"] == f"/007/1.5/{uid}/a/a b/c?#%"
    assert result["code"] == 7
    assert result["price"] == 1.5
    remote = asyncio.run(
        mcp.mcp.call_tool(
            "detail", {"code": 7, "price": 1.5, "uid": uid, "kind": "b", "slug": "a/b"}
        )
    )
    content = getattr(remote, "content", remote)
    assert "007/1.5" in content[0].text
    with pytest.raises(ValueError, match="Invalid route parameters"):
        mcp.call("detail", code=0, price=1.5, uid=uid, kind="b", slug="a")
    with pytest.raises(ValueError, match="Invalid route parameters"):
        mcp.call("detail", code=7, price=1.5, uid=uid, kind="wrong", slug="a")
    with pytest.raises(ValueError, match="Missing path parameter"):
        mcp.call("detail")


def test_custom_converter_uses_both_directions_and_defaults():
    class Prefixed(BaseConverter):
        regex = r"item-\d+"

        def to_url(self, value):
            return "item-" + str(value)

        def to_python(self, value):
            return int(value[5:])

    app = Flask(__name__)
    app.url_map.converters["prefixed"] = Prefixed

    @app.get("/<prefixed:code>", defaults={"page": 1})
    def item(code, page):
        return {"id": code, "page": page}

    mcp = FlaskMCP(app, include=["item"])
    props = mcp.list_tools()[0]["input_schema"]["properties"]
    assert "page" not in props
    assert props["code"]["type"] == "string"
    assert mcp.call("item", code="42") == {"id": 42, "page": 1}


def test_excluded_literal_route_cannot_be_selected_by_dynamic_value():
    app = Flask(__name__)

    @app.get("/docs/<path:name>")
    def document(name):
        return {"name": name}

    @app.get("/docs/internal")
    def private():
        pytest.fail("Wrong route invoked")

    mcp = FlaskMCP(app, include=["/docs/*"], exclude=["private"])
    assert mcp.call("document", name="public") == {"name": "public"}
    with pytest.raises(ValueError, match="different Flask route"):
        mcp.call("document", name="internal")


def test_transport_name_as_route_variable():
    app = Flask(__name__)

    @app.get("/lookup/<query>")
    def lookup(query):
        return {"query": query, "args": dict(request.args)}

    mcp = FlaskMCP(app, include=["lookup"])
    assert mcp.call("lookup", query="abc") == {"query": "abc", "args": {}}
