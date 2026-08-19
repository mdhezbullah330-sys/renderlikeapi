"""
Vercel WSGI entry point
"""
from app import app

# Export the Flask app for Vercel
# Vercel will automatically call this as the WSGI application
