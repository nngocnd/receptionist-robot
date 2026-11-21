"""Receptionist tools exposed as an MCP server (streamable HTTP): the knowledge
base, web search and a mock guest registry.

The agent connects to http://<host>:8001/mcp and discovers the tools below.
Swap the JSON store for the real visitor-management API later; the agent
does not need to change.
"""

import json
import logging
import os
import threading
import uuid
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from mcp.server.mcpserver import MCPServer

from tools.kb import KnowledgeBase
from tools.web_search import tavily_search

load_dotenv(Path(__file__).resolve().parent.parent / ".env")  # project-root .env
logger = logging.getLogger("mcp-server")

DATA_FILE = Path(os.getenv("GUEST_DB", Path(__file__).parent / "mock_guests.json"))
_lock = threading.Lock()

kb = KnowledgeBase()
mcp = MCPServer("technopark-receptionist")


def _load() -> list[dict]:
    if not DATA_FILE.exists():
        return []
    return json.loads(DATA_FILE.read_text(encoding="utf-8"))


def _save(guests: list[dict]) -> None:
    DATA_FILE.write_text(json.dumps(guests, ensure_ascii=False, indent=2), encoding="utf-8")


@mcp.tool()
def search_knowledge_base(query: str) -> str:
    """Look up information about Technopark (building, hours, parking, facilities,
    visitor rules) and the companies located in it.

    Args:
        query: What to look up, e.g. "parking", "Demo Robotics floor".
    """
    hits = kb.search(query)
    logger.info("kb query=%r hits=%d", query, len(hits))
    return "\n\n".join(hits) if hits else "No matching information in the knowledge base."


@mcp.tool()
async def web_search(query: str) -> str:
    """Search the web for recent events, news or other time-sensitive information.

    Args:
        query: Search query. Add the city/country when it helps.
    """
    logger.info("web_search query=%r", query)
    try:
        return await tavily_search(query)
    except Exception as e:
        logger.warning("web search failed: %s", e)
        return "Web search is temporarily unavailable."


@mcp.tool()
def register_guest(
    name: str,
    phone: str,
    host_company: str,
    purpose: str,
    host_person: str = "",
) -> dict:
    """Register a visitor at the Technopark front desk.

    Args:
        name: Guest's full name.
        phone: Guest's phone number.
        host_company: Company the guest is visiting.
        purpose: Reason for the visit (meeting, interview, delivery, ...).
        host_person: Person the guest is meeting, if known.
    """
    guest = {
        "guest_id": f"G-{uuid.uuid4().hex[:6].upper()}",
        "name": name,
        "phone": phone,
        "host_company": host_company,
        "host_person": host_person,
        "purpose": purpose,
        "checked_in_at": datetime.now().isoformat(timespec="seconds"),
    }
    with _lock:
        guests = _load()
        guests.append(guest)
        _save(guests)
    return {"status": "registered", **guest}


@mcp.tool()
def lookup_guest(name: str = "", phone: str = "") -> list[dict]:
    """Find previously registered guests by (partial) name or phone number."""
    name, phone = name.strip().lower(), phone.strip()
    with _lock:
        guests = _load()
    return [
        g
        for g in guests
        if (name and name in g["name"].lower()) or (phone and phone in g["phone"])
    ][:5]


if __name__ == "__main__":
    mcp.run(
        transport="streamable-http",
        host=os.getenv("MCP_HOST", "0.0.0.0"),
        port=int(os.getenv("MCP_PORT", "8001")),
    )
