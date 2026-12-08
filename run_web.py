"""Run the demo Flask app as a normal web server."""
from examples.demo_app import app

if __name__ == "__main__":
    app.run(port=5000)
