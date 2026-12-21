"""Shared test setup.

The app's startup runs the class-recording check every RECORDING_SYNC_MINUTES (read from the
local .env). Tests start the app through TestClient, so without this they would ask the real
Zoom accounts for recordings and copy them to the real Vimeo account. Environment values win
over the .env file, and this runs before any test imports the app.
"""
import os

os.environ['RECORDING_SYNC_MINUTES'] = '0'
