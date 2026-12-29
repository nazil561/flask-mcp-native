"""Command-line interface for Flask application pre-flight audits."""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from typing import Any

import click

from .audit import audit_app, render_audit


def _load_app(target: str) -> Any:
    """Load ``module:app`` or ``module:create_app()`` Flask target."""
    if ":" not in target:
        raise click.ClickException("App target must use module:app or module:create_app format")
    module_name, object_name = target.split(":", 1)
    try:
        module = importlib.import_module(module_name)
        obj = getattr(module, object_name)
        app = obj() if callable(obj) and not hasattr(obj, "url_map") else obj
    except Exception as exc:
        raise click.ClickException(f"Could not load Flask app '{target}': {exc}") from exc
    if not hasattr(app, "url_map"):
        raise click.ClickException(f"'{target}' did not resolve to a Flask application")
    return app


@click.command(context_settings={"help_option_names": ["-h", "--help"]})
@click.option("--app", "app_target", required=True, help="Flask app target: module:app or module:create_app.")
@click.option("--deep", is_flag=True, help="Inspect route source for risky side-effect patterns.")
@click.option("--auth-decorator", "auth_decorators", multiple=True, help="Known authentication decorator name; repeatable.")
@click.option("--allow", "allow_overrides", multiple=True, help="Endpoint or glob pattern to classify as allow.")
@click.option("--deny", "deny_overrides", multiple=True, help="Endpoint or glob pattern to classify as deny.")
@click.option("--output", type=click.Choice(["table", "json"], case_sensitive=False), default="table", show_default=True)
@click.option("--file", "output_file", type=click.Path(path_type=Path, dir_okay=False), help="Write report to this file.")
def main(app_target, deep, auth_decorators, allow_overrides, deny_overrides, output, output_file):
    """Run a pre-flight security audit against a Flask application."""
    import fnmatch

    app = _load_app(app_target)
    audits = audit_app(app, deep=deep, auth_decorators=auth_decorators)
    for item in audits:
        endpoint = item["endpoint"]
        if any(fnmatch.fnmatch(endpoint, pattern) for pattern in deny_overrides):
            item["status"] = "deny"
            item["reasons"].append("Denied by CLI override")
        elif any(fnmatch.fnmatch(endpoint, pattern) for pattern in allow_overrides):
            if item.get("risks"):
                # An explicit allow must never suppress detected dangerous behavior.
                item["reasons"].append(
                    "Allow override ignored because detected security risks cannot be overridden"
                )
            else:
                item["status"] = "allow"
                item["reasons"].append("Allowed by CLI override")
    report = json.dumps(audits, indent=2) if output.lower() == "json" else render_audit(audits)
    if output_file:
        output_file.write_text(report + "\n", encoding="utf-8")
        click.echo(f"Audit report written to {output_file}")
    else:
        click.echo(report)
    if any(item["status"] == "deny" for item in audits):
        raise click.exceptions.Exit(2)
    if any(item["status"] == "review" for item in audits):
        raise click.exceptions.Exit(1)


if __name__ == "__main__":
    main()
