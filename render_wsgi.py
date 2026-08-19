"""
WSGI entry point for Render.com deployment
"""
from app import app

if __name__ == "__main__":
    app.run()
