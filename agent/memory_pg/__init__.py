"""Long-term guest memory on Postgres (docs/step6-memory.md). Replaced Mem0 + Qdrant.

Read path (session start, no model call): repository.load -> notes for the instructions.
Write path (background, never blocks the conversation): store.PostgresMemory queues the
transcript, extract.py turns each batch into memories with a text LLM, repository.store_batch
resolves them against what is stored and writes them in one transaction.

agent.py does not import this package: it goes through memory_api.py.
"""
