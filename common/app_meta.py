"""App identity/config, read from environment variables (.env).

Replaces the old platform metadata file: everything here has a safe local default.
"""
import os

APP_ID = os.environ.get("APP_ID", "jarvis-local")
APP_NAME = os.environ.get("APP_NAME", "jarvis")
SOURCE_ENV = os.environ.get("SOURCE_ENV", "local")
app_meta: dict = {"app_id": APP_ID, "app_name": APP_NAME, "source_env": SOURCE_ENV}
