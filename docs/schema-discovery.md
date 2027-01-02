# Route discovery and schema support

Register blueprints before calling `discover()` or listing tools. Match the
registered Flask endpoint or the URL rule, including its blueprint prefix.

```python
from flask import Blueprint, Flask, request
from flask_mcp_native import FlaskMCP

app = Flask(__name__)
api = Blueprint("api", __name__, url_prefix="/api")
catalog = Blueprint("catalog", __name__, url_prefix="/catalog")


@catalog.get("/<int(min=1):item_id>")
def item(item_id, lang: str = "en") -> dict[str, str]:
    return {"id": str(item_id), "lang": request.args.get("lang", "en")}


api.register_blueprint(catalog)
app.register_blueprint(api)
mcp = FlaskMCP(
    app,
    include=["api.catalog.*"],
    exclude=["api.catalog.internal*", "/api/catalog/private/*"],
    namespace_blueprints=True,
)
tool, = mcp.list_tools()
assert tool["input_schema"]["properties"]["item_id"]["minimum"] == 1
assert tool["output_schema"]["type"] == "object"
assert mcp.call("api.catalog.item", item_id=4, lang="fr") == {"id": "4", "lang": "fr"}
```

## Support matrix

| Case | Behavior | Limit |
| --- | --- | --- |
| Nested and repeated blueprints | Match full registered names, including registration aliases. Exclusions win. | Match before tool name sanitization or method suffixes. |
| Endpoint and URL globs | Case-sensitive whole-string `fnmatchcase` with `*`, `?` and character classes. | `*` spans dots and slashes. URL patterns match templates, including converter syntax. |
| Discovery defaults | Empty include selects nothing. Read-only selects GET. | App and blueprint static endpoints, build-only rules, redirects, aliases, WebSockets, private path arguments, HEAD and OPTIONS are skipped. |
| Converters | Integers and floats with declared bounds, UUID format, `any` choices, strings and paths. Werkzeug builds the URL and checks its destination. | Custom converters advertise strings. Fixed digits affect the URL. Defaulted arguments stay with Flask. Use ordinary host-relative HTTP rules. |
| View parameters | Named inputs become query arguments. An explicit `query` dictionary wins on duplicate keys. | Flask views read `request.args`. A path argument takes precedence over a same-named transport input. |
| Pydantic and Python types | Nested models, lists, optional values, literals and compatible TypedDicts use the SDK signature. Models serialize to JSON with aliases. | For writes, annotate `body` or `payload` and pass `body=`. Read JSON from the request or use a framework decorator. |
| Marshmallow | Load fields, external keys, required fields, lists, nested schemas, nullability and `many=True`. | Unrecognized fields have an unconstrained schema. Dump-only fields are omitted. |
| Flask-Smorest and Flask-RESTX | Single JSON argument schemas, view schema attributes and first RESTX `expect` model. | Use self-contained object or array metadata. Composed external references and multiple injected arguments are unsupported. |
| Docstrings | Simple `:type name: int` hints on existing untyped parameters. Also supports str, float, bool, dict and list. | No expression evaluation. Unresolved annotations fall back to untyped inputs. |
| Responses | `list_tools()` and `describe()` expose `output_schema` for supported return annotations. | Describes a successful JSON value only. Unannotated or unsupported responses yield `None`. HTTP errors and status wrappers retain their existing shape. |

## Migration and validation

Review **both include and exclude lists** when upgrading. A bare `users` no
longer matches `admin.users`, and `api_users` no longer matches `api.users`.
Use registered names such as `api.users.*` and check the actual inventory with
`flask --app your_module mcp-audit`. Include and exclude use the same matching
rules. A URL resolving to another view is rejected before dispatch.

`input_schema` mirrors the registered MCP tool. Prefer `body=` for JSON.
For Marshmallow, Smorest and RESTX, non-conflicting top-level field names
are also accepted as shortcuts. Pass an explicit body for nulls, reserved
keys or non-identifier names. Mixing shortcuts with a payload raises
`ValueError`. The application remains responsible for request validation.
Direct `mcp.call()` bypasses SDK argument coercion.

Malformed or non-serializable provider metadata falls back to the signature.
External metadata references are never fetched. SDK-generated Pydantic
definitions stay with the SDK schema.

## Reproduce the checks

```sh
python -m pip install -e ".[dev]" "mcp==1.26.0" pytest-cov marshmallow flask-smorest flask-restx
python -m pytest -q tests/test_schema_bridge.py tests/test_blueprint_discovery.py
python -m pytest -q --cov=flask_mcp_native --cov-report=term
```

The optional provider tests skip when their packages are absent.
