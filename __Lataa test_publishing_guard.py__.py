"""Safe test of x_publisher.py fail-closed publishing guard. No network or Git writes."""
import importlib.util
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch
from cryptography.fernet import Fernet

spec = importlib.util.spec_from_file_location("publisher", "x_publisher.py")
publisher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(publisher)

with tempfile.TemporaryDirectory() as tmp:
    original_cwd = Path.cwd()
    os.chdir(tmp)
    try:
        key = Fernet.generate_key()
        os.environ["X_STATE_KEY"] = key.decode("ascii")
        os.environ["X_INITIAL_REFRESH_TOKEN"] = "TEST_ONLY_NOT_REAL"
        publisher.STATE = Path(".github/x-publisher-state.enc")
        publisher.TEST_MODE = True
        publisher.MODE = "live"
        publisher.EXPECTED_USER = "testaccount"
        publisher.MAX_POSTS = 1
        item = {"id": "x-test-2026-001", "title": "Testi", "link": "https://stat.fi/fi/julkaisu/example"}
        calls = []

        def mock_request(url, method="GET", data=None, headers=None):
            if url.endswith("/users/me"):
                return {"data": {"username": "testaccount"}}
            if url.endswith("/tweets"):
                calls.append("post")
                return {"data": {"id": "simulated-post"}}
            raise AssertionError("Unexpected network request: " + url)

        def mock_save(cipher, state, message):
            if message == "Record published X item":
                raise RuntimeError("Simulated failure AFTER X accepted the post")
            publisher.STATE.parent.mkdir(parents=True, exist_ok=True)
            publisher.STATE.write_bytes(cipher.encrypt(json.dumps(state).encode("utf-8")))

        with patch.object(publisher, "read_feed", return_value=[item]), \
             patch.object(publisher, "renew_token", return_value="simulated-access"), \
             patch.object(publisher, "request", side_effect=mock_request), \
             patch.object(publisher, "save_state", side_effect=mock_save):
            try:
                publisher.main()
                raise AssertionError("Expected simulated save failure")
            except RuntimeError as exc:
                assert "Simulated failure" in str(exc), str(exc)
            assert calls == ["post"], calls
            try:
                publisher.main()
                raise AssertionError("Expected pending guard to stop retry")
            except RuntimeError as exc:
                assert "UNRESOLVED PUBLISHING" in str(exc), str(exc)
            assert calls == ["post"], "Duplicate publish attempt detected"
        print("PASS: pending marker saved before X call")
        print("PASS: simulated failure after X response")
        print("PASS: next run blocked duplicate publication")
        print("No real X calls or Git commits were made.")
    finally:
        os.chdir(original_cwd)
