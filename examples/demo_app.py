from flask import Flask, jsonify, request
from flask_mcp_native import FlaskMCP

app = Flask(__name__)
# explicit allowlist is required (deny-by-default); include mutating routes intentionally
mcp = FlaskMCP(app, name="demo-mcp", include=["hello", "user", "add", "multiply"], read_only=False)

@app.route("/hello")
def hello():
    """Say hello from the Flask app."""
    return jsonify({"message": "hello from flask"})

@app.route("/user/<int:uid>")
def user(uid: int):
    """Get a user by ID."""
    return jsonify({"id": uid, "name": f"user{uid}"})

@app.route("/add", methods=["POST"])
def add():
    """Add a and b (pass as JSON body)."""
    data = request.get_json() or {}
    return jsonify({"result": data.get("a", 0) + data.get("b", 0)})

@mcp.tool
def multiply(a: float, b: float) -> float:
    """Multiply two numbers."""
    return a * b

if __name__ == "__main__":
    import sys
    if "--run" in sys.argv:
        mcp.run(transport="stdio")
    else:
        app.run(debug=False, host="127.0.0.1", port=5000)
