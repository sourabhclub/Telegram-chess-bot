"""Gunicorn entry point. One threaded worker owns the live games and Telegram loop."""
from server_telegram import app, start_telegram

start_telegram()
