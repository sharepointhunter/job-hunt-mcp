"""Smoke-test a running Job Hunt MCP server over HTTP, exactly as a remote MCP client would.

Usage:  python scripts/smoke_test.py http://localhost:8000/mcp  <MCP_API_KEY>
        python scripts/smoke_test.py https://<your-app>.awsapprunner.com/mcp  <MCP_API_KEY>
"""

import asyncio
import json
import sys

import mcp.client.streamable_http as transport
from mcp.client.session import ClientSession

try:  # the MCP SDK ships its own httpx fork in v2
    import httpx2 as httpx
except ImportError:  # pragma: no cover
    import httpx


async def main(url: str, key: str) -> None:
    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {key}"}, timeout=60) as http:
        async with transport.streamable_http_client(url, http_client=http) as streams:
            read, write = streams[0], streams[1]
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                print("tools:", [t.name for t in tools.tools])
                job = await session.call_tool("add_job_from_text", {
                    "title": "Senior Site Reliability Engineer", "company": "Smoke Test Co",
                    "description": "Python, Kubernetes, Splunk, Terraform, OpenTelemetry, incident management."})
                job_id = job.structured_content["job_id"]
                score = await session.call_tool("score_ats_match", {"job_id": job_id})
                if getattr(score, "is_error", getattr(score, "isError", False)) or score.structured_content is None:
                    print("ats ERROR:", " ".join(getattr(c, "text", str(c)) for c in score.content))
                    sys.exit(1)
                print("ats:", json.dumps(score.structured_content, indent=2))


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2]))
