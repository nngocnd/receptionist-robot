FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 GUEST_DB=/data/mock_guests.json

RUN useradd --create-home app && install -d -o app -g app /data
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

USER app
EXPOSE 8001

# A plain TCP check: an HTTP request to /mcp without an MCP session returns an error by design.
HEALTHCHECK --interval=15s --timeout=3s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import socket; socket.create_connection(('127.0.0.1', 8001), 2).close()"]

CMD ["python", "server.py"]
