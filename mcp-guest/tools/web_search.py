"""Web search via the Tavily API (https://tavily.com), used for recent events/news."""

import os

import httpx

TAVILY_URL = "https://api.tavily.com/search"


async def tavily_search(query: str, max_results: int = 4) -> str:
    api_key = os.getenv("TAVILY_API_KEY")
    if not api_key:
        return "Web search is not configured."
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(
            TAVILY_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "query": query,
                "max_results": max_results,
                "topic": "news",
                "days": 30,
                "include_answer": True,
            },
        )
        resp.raise_for_status()
        data = resp.json()

    lines = []
    if data.get("answer"):
        lines.append(f"Summary: {data['answer']}")
    for r in data.get("results", []):
        lines.append(f"- {r.get('title')} ({r.get('published_date', 'n/a')}): {r.get('content', '')[:400]}")
    return "\n".join(lines) or "No results."
