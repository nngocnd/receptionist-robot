"""Tiny keyword retriever over kb_data/*.md (one chunk per '## ' section).

Good enough for a KB of a few dozen pages. Swap in a vector index
(Chroma/FAISS + embeddings) behind the same `search()` when it grows.
"""

import math
import re
import unicodedata
from collections import Counter
from pathlib import Path

KB_DIR = Path(__file__).resolve().parent.parent / "kb_data"


def _normalize(text: str) -> str:
    text = text.lower().replace("đ", "d")
    text = unicodedata.normalize("NFD", text)
    return "".join(c for c in text if unicodedata.category(c) != "Mn")


def _tokens(text: str) -> list[str]:
    return re.findall(r"\w+", _normalize(text))


class KnowledgeBase:
    def __init__(self, kb_dir: Path = KB_DIR) -> None:
        self.chunks: list[str] = []
        for path in sorted(kb_dir.glob("*.md")):
            text = re.sub(r"<!--.*?-->", "", path.read_text(encoding="utf-8"), flags=re.S)
            for section in re.split(r"\n(?=## )", text):
                section = section.strip()
                if section.startswith("## "):
                    self.chunks.append(section)
        self._tf = [Counter(_tokens(c)) for c in self.chunks]
        df = Counter(t for tf in self._tf for t in tf)
        n = max(len(self.chunks), 1)
        self._idf = {t: math.log(1 + n / d) for t, d in df.items()}

    def full_text(self) -> str:
        return "\n\n".join(self.chunks)

    def search(self, query: str, k: int = 3) -> list[str]:
        q = _tokens(query)
        scored = []
        for chunk, tf in zip(self.chunks, self._tf):
            score = sum(self._idf.get(t, 0) * (1 + math.log(tf[t])) for t in q if tf[t])
            if score > 0:
                scored.append((score, chunk))
        scored.sort(key=lambda s: s[0], reverse=True)
        return [c for _, c in scored[:k]]
