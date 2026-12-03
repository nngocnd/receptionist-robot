FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    PERSONA_DB=/data/persona.db

RUN useradd --create-home app
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# The robot persona of each guest (SQLite); owned by app so the named volume mounted here is writable.
RUN mkdir -p /data && chown app:app /data

COPY . .

USER app

# The worker serves its health check on 8081 in `start` mode; 503 means LiveKit is unreachable.
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8081/', timeout=4)"]

CMD ["python", "agent.py", "start"]
