"""Upload your master resume to DynamoDB so the Lambda server can read it.

Usage:  python scripts/upload_profile.py data/profile.md job-hunt-mcp us-east-1
The resume stays out of GitHub, the Docker image and Lambda settings.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from jobhunt.dynamo_store import DynamoStore  # noqa: E402

path, table, region = sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else "us-east-1"
text = Path(path).read_text(encoding="utf-8")
DynamoStore(table, region=region).set_profile(text)
print(f"Uploaded {len(text):,} characters from {path} to table {table}.")
