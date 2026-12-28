from click.testing import CliRunner
from flask import Flask

from flask_mcp_native.cli import main


def test_cli_requires_app_target():
    result = CliRunner().invoke(main, [])
    assert result.exit_code != 0
    assert "--app" in result.output


def test_cli_loads_factory_and_writes_json(tmp_path, monkeypatch):
    app = Flask("cli-test")
    @app.get("/health")
    def health():
        return {"ok": True}
    import flask_mcp_native.cli as cli
    monkeypatch.setattr(cli, "_load_app", lambda target: app)
    output = tmp_path / "audit.json"
    result = CliRunner().invoke(main, ["--app", "fake:create_app", "--output", "json", "--file", str(output)])
    assert result.exit_code == 1  # unauthenticated route is review
    assert output.exists()
    assert '"status": "review"' in output.read_text()


def test_cli_deny_override_has_exit_code_two(monkeypatch):
    app = Flask("cli-deny")
    @app.get("/health")
    def health():
        return {"ok": True}
    import flask_mcp_native.cli as cli
    monkeypatch.setattr(cli, "_load_app", lambda target: app)
    result = CliRunner().invoke(main, ["--app", "fake:app", "--deny", "health"])
    assert result.exit_code == 2
    assert "DENY" in result.output
