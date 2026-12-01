"""Smoke tests."""
import os

os.environ.setdefault("LLM_CHAT_FAMILY", "openai-latest")
os.environ.setdefault("ENVIRONMENT", "prod")


def test_app_imports_and_health():
    from fastapi.testclient import TestClient
    from app import app

    r = TestClient(app).get("/health")
    assert r.status_code == 200


def test_static_assets_present():
    root = os.path.join(os.path.dirname(__file__), "..", "static")
    for f in ("index.html", "app.js", "app.css", "voice.js", "voice_picker.js"):
        assert os.path.isfile(os.path.join(root, f)), f
