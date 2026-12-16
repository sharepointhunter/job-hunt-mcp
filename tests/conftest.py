import os

# Settings are read once at import time, so set the test environment before any jobhunt import.
os.environ["ANTHROPIC_API_KEY"] = ""  # empty, not removed: .env must not re-add a real key
os.environ.pop("PROFILE_TEXT", None)
os.environ["DB_PATH"] = "data/test.db"
os.environ["BOARD_CACHE_PATH"] = "data/test_board_cache.json"
os.environ["PROFILE_PATH"] = "tests/fixtures/profile.md"
os.environ["MCP_API_KEY"] = "test-key"
os.environ["MAX_JOB_AGE_DAYS"] = "0"   # age filter off for date-independent tests (tested directly)
os.environ["ALLOWED_HOSTS"] = "localhost,127.0.0.1"
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")       # moto fake credentials, never real ones
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
