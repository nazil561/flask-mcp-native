import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from examples.demo_app import mcp
mcp.run(transport="stdio")
