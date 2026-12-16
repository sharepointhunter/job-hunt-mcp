"""Repair .env: ensure real MCP_API_KEY and ANTHROPIC_API_KEY, saved as plain UTF-8. Never prints key values."""
import re
import secrets
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV = ROOT / ".env"
OLD = ROOT.parent / "job-agent" / ".env"


def read(p: Path) -> list[str]:
    raw = p.read_bytes()
    for enc in ("utf-8-sig", "utf-16"):
        try:
            return raw.decode(enc).replace("\x00", "").splitlines()
        except UnicodeDecodeError:
            pass
    return raw.decode("latin-1").splitlines()


def get(lines: list[str], name: str) -> str:
    for ln in lines:
        m = re.match(rf"^\s*(?:export\s+)?{name}\s*=\s*(.*)$", ln)
        if m:
            return m.group(1).strip().strip('"').strip("'")
    return ""


lines = read(ENV) if ENV.exists() else read(ROOT / ".env.example")
mcp = get(lines, "MCP_API_KEY")
ant = get(lines, "ANTHROPIC_API_KEY")

if len(mcp) < 20 or mcp.startswith("change-me"):
    mcp = secrets.token_urlsafe(32)
    print("MCP_API_KEY: generated new")
if len(ant) < 40 and OLD.exists():
    ant = get(read(OLD), "ANTHROPIC_API_KEY")
    print("ANTHROPIC_API_KEY: copied from job-agent\\.env" if ant else "ANTHROPIC_API_KEY: not found in job-agent\\.env")

out = [ln for ln in lines if not re.match(r"^\s*(?:export\s+)?(MCP_API_KEY|ANTHROPIC_API_KEY)\s*=", ln)]
out += [f"ANTHROPIC_API_KEY={ant}", f"MCP_API_KEY={mcp}"]
ENV.write_text("\n".join(out) + "\n", encoding="utf-8")

print(f"MCP len {len(mcp)} | Anthropic len {len(ant)} | Anthropic prefix ok: {ant.startswith('sk-ant-')}")
