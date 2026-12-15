"""Entry point for gunicorn / local run:  gunicorn wsgi:app   |   python wsgi.py"""
import os
from backend.web import create_app

app = create_app()

if __name__ == "__main__":
    app.run(host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "3000")))
