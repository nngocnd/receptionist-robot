"""Each LiveKit job may run on its own event loop. Clients cached across jobs must not reuse
connections opened on a loop that is closed (the robot lost a batch to "Event loop is closed")."""

import asyncio
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading

import pytest

from conftest import TEST_DSN, needs_pg
from memory_pg import db
from memory_pg.extract import LOCAL_TZ, Extractor, Turn

REPLY = {
    "id": "x", "object": "chat.completion", "created": 0, "model": "fake",
    "choices": [{"index": 0, "finish_reason": "stop", "message": {
        "role": "assistant",
        "content": json.dumps({"memories": [{"type": "personal", "key": "name", "content": "Minh."}]}),
    }}],
}


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive, like OpenRouter: the client pools the connection

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        body = json.dumps(REPLY).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def fake_llm():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/v1"
    server.shutdown()


def test_extractor_works_across_event_loops(fake_llm):
    ex = Extractor("key", "fake", timeout_s=5, base_url=fake_llm)
    turns = [Turn("user", "I'm Minh", datetime.now(LOCAL_TZ))]
    for _ in range(3):  # three jobs, three loops, one shared Extractor
        result = asyncio.run(ex.extract({}, [], turns))
        assert [p.key for p in result.personal] == ["name"]
    assert len(ex._clients) == 1  # clients of closed loops were dropped


@needs_pg
def test_pool_works_across_event_loops():
    async def query():
        pool = await db.get_pool(TEST_DSN)
        return await pool.fetchval("SELECT 1")

    for _ in range(3):
        assert asyncio.run(query()) == 1
    asyncio.run(query())
    assert len(db._pools) == 1  # pools of closed loops were terminated and dropped
    db._pools.clear()
