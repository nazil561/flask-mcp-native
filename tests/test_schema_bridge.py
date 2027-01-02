import asyncio
import copy
import json
from typing import Literal

import pytest
from flask import Flask, Response, request
from jsonschema import Draft202012Validator
from pydantic import BaseModel, Field
from typing_extensions import TypedDict

from flask_mcp_native import FlaskMCP


class Line(BaseModel):
    sku: str
    quantity: int = Field(ge=1)


class Order(BaseModel):
    items: list[Line]
    note: str | None = None


class Receipt(TypedDict):
    accepted: bool
    count: int


def _manifest(mcp):
    (tool,) = mcp.list_tools()
    (wire,) = asyncio.run(mcp.mcp.list_tools())
    assert wire.model_dump(by_alias=True)["inputSchema"] == tool["input_schema"]
    Draft202012Validator.check_schema(tool["input_schema"])
    json.dumps(tool, allow_nan=False)
    return tool


def _invoke(mcp, name, **args):
    return asyncio.run(mcp._tool_manager._tools[name].run(args, context=None))


@pytest.mark.parametrize("provider", ["auto", "pydantic"])
def test_nested_models_round_trip_through_sdk(provider):
    app = Flask(__name__)

    @app.post("/buyers/<int:uid>/orders")
    def create(uid, payload: Order = None) -> Receipt:
        data = request.get_json()
        assert data["items"] == [{"sku": "A", "quantity": 2}]
        assert not request.args
        return {"accepted": True, "count": len(data["items"])}

    mcp = FlaskMCP(app, include=["create"], read_only=False, schema_provider=provider)
    tool = _manifest(mcp)
    assert tool["schema_provider"] == "pydantic"
    assert "payload" not in tool["input_schema"]["properties"]
    args = {"uid": 1, "body": {"items": [{"sku": "A", "quantity": 2}]}}
    validator = Draft202012Validator(tool["input_schema"])
    validator.validate(args)
    assert not validator.is_valid(
        {"uid": 1, "body": {"items": [{"sku": "A", "quantity": 0}]}}
    )
    result = _invoke(mcp, "create", **args)
    assert result == {"accepted": True, "count": 1}
    Draft202012Validator.check_schema(tool["output_schema"])
    Draft202012Validator(tool["output_schema"]).validate(result)
    assert mcp.call("create", uid=1, body=Order(**args["body"])) == result
    tool["input_schema"].clear()
    tool["output_schema"].clear()
    fresh = _manifest(mcp)
    assert fresh["input_schema"] and fresh["output_schema"]


def test_typed_query_and_response():
    app = Flask(__name__)

    @app.get("/items")
    def search(limit: int = 5, sort: Literal["asc", "desc"] = "asc") -> list[str]:
        return [request.args["sort"], request.args["limit"]]

    mcp = FlaskMCP(app, include=["search"], schema_provider="type-hint")
    tool = _manifest(mcp)
    assert tool["input_schema"]["properties"]["limit"]["default"] == 5
    assert tool["input_schema"]["properties"]["sort"]["enum"] == ["asc", "desc"]
    assert tool["output_schema"]["items"]["type"] == "string"
    assert _invoke(mcp, "search", limit=2, sort="desc") == ["desc", "2"]


def test_unresolved_and_unsupported_annotations_are_safe():
    app = Flask(__name__)

    @app.get("/items")
    def lookup(limit: "int" = 1, other=None, value: Response | None = None) -> Response:
        return Response("ok")

    lookup.__annotations__["other"] = "Missing"
    mcp = FlaskMCP(app, include=["lookup"])
    tool = _manifest(mcp)
    props = tool["input_schema"]["properties"]
    assert props["limit"]["type"] == "integer"
    assert "type" not in props["other"]
    assert "type" not in props["value"]
    assert tool["output_schema"] is None


def test_docstring_only_types_existing_parameters():
    app = Flask(__name__)

    @app.post("/items")
    def create(body=None, count=3):
        """Create items.

        :type count: int
        :type ghost: float
        :type body: dict
        """
        return {"body": request.get_json(), "count": request.args["count"]}

    mcp = FlaskMCP(
        app, include=["create"], read_only=False, schema_provider="docstring"
    )
    tool = _manifest(mcp)
    props = tool["input_schema"]["properties"]
    assert props["count"]["type"] == "integer"
    assert "ghost" not in props
    assert props["body"]["type"] == "object"
    assert _invoke(mcp, "create", body={"a": 1}, count=4) == {
        "body": {"a": 1},
        "count": "4",
    }


@pytest.mark.parametrize("provider", ["smorest", "restx"])
def test_provider_schema_does_not_mutate_source_and_fields_reach_body(provider):
    app = Flask(__name__)

    @app.post("/submit")
    def submit():
        return request.get_json()

    source = {
        "type": "object",
        "properties": {"id": {"type": "integer"}},
        "required": ["id"],
    }
    original = copy.deepcopy(source)
    if provider == "smorest":
        submit.__schema__ = source
    else:
        submit.__apidoc__ = {"expect": [source]}
    mcp = FlaskMCP(app, include=["submit"], read_only=False, schema_provider=provider)
    tool = _manifest(mcp)
    props = tool["input_schema"]["properties"]
    assert props["id"]["type"] == "integer"
    assert props["body"]["required"] == ["id"]
    assert _invoke(mcp, "submit", id=5) == {"id": 5}
    assert _invoke(mcp, "submit", body={"id": 6}) == {"id": 6}
    with pytest.raises(ValueError, match="explicit payload"):
        mcp.call("submit", id=5, body={"id": 6})
    assert source == original


@pytest.mark.parametrize(
    "malformed",
    [
        {"properties": "internal detail"},
        {"properties": {"secret": "internal detail"}},
        {"type": "object", "properties": {"secret": {"type": "internal detail"}}},
        {"properties": {"secret": {"$ref": "https://example.invalid/internal"}}},
        {"properties": {"secret": {"default": object()}}},
        {"type": "string"},
        {"required": ["internal detail"]},
    ],
)
def test_bad_provider_metadata_falls_back_without_leaking(malformed):
    app = Flask(__name__)

    @app.post("/submit")
    def submit(body: dict | None = None):
        return request.get_json()

    submit.__schema__ = malformed
    mcp = FlaskMCP(app, include=["submit"], read_only=False)
    tool = _manifest(mcp)
    assert tool["schema_provider"] == "type-hint"
    assert "internal detail" not in json.dumps(tool)
    assert "secret" not in tool["input_schema"]["properties"]
    assert mcp.call("submit", body={"id": 1}) == {"id": 1}


def test_real_marshmallow_annotation():
    ma = pytest.importorskip("marshmallow")

    class Item(ma.Schema):
        count = ma.fields.Int(required=True, data_key="qty")
        private = ma.fields.Str(dump_only=True)
        tags = ma.fields.List(ma.fields.Str())
        cost = ma.fields.Float(allow_none=True)
        available = ma.fields.Bool()
        extra = ma.fields.Dict()

    class Basket(ma.Schema):
        item = ma.fields.Nested(Item, required=True)

    app = Flask(__name__)

    @app.post("/basket")
    def basket(body: Basket = None):
        return request.get_json()

    mcp = FlaskMCP(app, include=["basket"], read_only=False)
    tool = _manifest(mcp)
    assert tool["schema_provider"] == "marshmallow"
    item = tool["input_schema"]["properties"]["body"]["properties"]["item"]
    assert item["required"] == ["qty"]
    assert item["properties"]["tags"]["items"]["type"] == "string"
    assert "private" not in item["properties"]
    assert _invoke(mcp, "basket", item={"qty": 3}) == {"item": {"qty": 3}}


def test_real_smorest_json_arguments():
    smorest = pytest.importorskip("flask_smorest")
    ma = pytest.importorskip("marshmallow")

    class Item(ma.Schema):
        count = ma.fields.Int(required=True)

    app = Flask(__name__)
    bp = smorest.Blueprint("items", __name__)

    @bp.post("/items")
    @bp.arguments(Item)
    def create(parsed):
        return parsed

    app.register_blueprint(bp)
    mcp = FlaskMCP(app, include=["items.*"], read_only=False)
    tool = _manifest(mcp)
    assert tool["schema_provider"] == "smorest"
    assert "parsed" not in tool["input_schema"]["properties"]
    assert _invoke(mcp, tool["name"], body={"count": 4}) == {"count": 4}


def test_real_restx_model():
    restx = pytest.importorskip("flask_restx")
    api = restx.Api()
    model = api.model("Item", {"count": restx.fields.Integer(required=True)})
    app = Flask(__name__)

    @app.post("/items")
    @api.expect(model)
    def create():
        return request.get_json()

    mcp = FlaskMCP(app, include=["create"], read_only=False)
    tool = _manifest(mcp)
    assert tool["schema_provider"] == "restx"
    assert _invoke(mcp, "create", count=2) == {"count": 2}


def test_malformed_provider_does_not_interrupt_other_routes():
    app = Flask(__name__)

    @app.post("/one")
    def one(body=None):
        return request.get_json()

    @app.post("/two")
    def two(body: Order | None = None) -> Receipt:
        return {"accepted": True, "count": len(request.get_json()["items"])}

    one.__apidoc__ = {"expect": [object()]}
    one.__schema__ = {"properties": {}}
    one.__schema__["properties"]["loop"] = one.__schema__
    mcp = FlaskMCP(app, include=["one", "two"], read_only=False)
    first, second = mcp.list_tools()
    assert first["schema_provider"] == "type-hint"
    assert second["schema_provider"] == "pydantic"
    assert _invoke(mcp, "two", body={"items": []}) == {"accepted": True, "count": 0}


def test_mixed_query_uses_explicit_mapping_and_keeps_false_values():
    app = Flask(__name__)

    @app.get("/search")
    def search(limit: int = 3, active: bool = True):
        return dict(request.args)

    mcp = FlaskMCP(app, include=["search"])
    assert mcp.call("search", active=False, limit=2, query={"limit": 0}) == {
        "active": "False",
        "limit": "0",
    }


def test_provider_helpers_produce_valid_schema_for_body_annotations():
    from flask_mcp_native.extension import (
        DocstringSchemaProvider,
        TypeHintSchemaProvider,
    )

    def item(body: list[str]):
        """:type body: list"""

    for provider in (DocstringSchemaProvider(), TypeHintSchemaProvider()):
        assert provider.detect(item)
        schema = provider.schema(item, [])
        Draft202012Validator.check_schema(schema)
        assert schema["type"] == "array"


def test_real_marshmallow_many_and_unknown_field():
    ma = pytest.importorskip("marshmallow")

    class Record(ma.Schema):
        value = ma.fields.Raw()

    app = Flask(__name__)

    @app.post("/batch")
    def batch():
        return request.get_json()

    batch.__schema__ = Record(many=True)
    mcp = FlaskMCP(app, include=["batch"], read_only=False)
    tool = _manifest(mcp)
    body = tool["input_schema"]["properties"]["body"]
    assert body["type"] == "array"
    assert body["items"]["properties"]["value"] == {}
    assert _invoke(mcp, "batch", body=[{"value": 0}]) == [{"value": 0}]
