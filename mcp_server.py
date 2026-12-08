"""Run the demo Flask app as an MCP (stdio) server.

Usage:
    python mcp_server.py
"""
from examples.demo_app import mcp

if __name__ == "__main__":
    mcp.run(transport="stdio")
