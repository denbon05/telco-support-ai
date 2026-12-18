"""The knowledge base's vector snapshot, computed ahead of time.

    python -m mock_carrier.kb_snapshot
    # data/kb/*.md + LM Studio → data/kb/vectors.json

The embeddings are computed once, when an article changes (the
text-embedding-embeddinggemma-300m-qat model in LM Studio), and kept in
data/kb/vectors.json. `make seed` loads the articles with their vectors
into kb_chunks, so running the stack needs no local embedding model.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx2

KB_DIR = Path(__file__).resolve().parent.parent / "data" / "kb"
OUT_FILE = KB_DIR / "vectors.json"

EMBED_MODEL = "text-embedding-embeddinggemma-300m-qat"
EMBED_URL = "http://127.0.0.1:1234/v1/embeddings"

# embeddinggemma's prefixes: one for a query, another for a document.
QUERY_PREFIX = "task: search result | query: "
DOC_PREFIX = "title: none | text: "


def read_articles() -> list[dict]:
    articles = []
    for md in sorted(KB_DIR.glob("*.md")):
        lines = md.read_text(encoding="utf-8").splitlines()
        title = lines[0].lstrip("# ").strip() if lines else md.stem
        body = "\n".join(lines[1:]).strip()
        articles.append({"source": md.stem, "title": title, "body": body})
    return articles


def embed(texts: list[str]) -> list[list[float]]:
    with httpx2.Client(trust_env=False, timeout=120) as client:
        response = client.post(
            EMBED_URL,
            json={"model": EMBED_MODEL, "input": texts},
        )
        response.raise_for_status()
        items = sorted(response.json()["data"], key=lambda item: item["index"])
        return [item["embedding"] for item in items]


def main() -> None:
    articles = read_articles()
    vectors = embed(
        [
            DOC_PREFIX + article["title"] + "\n" + article["body"]
            for article in articles
        ]
    )
    dim = len(vectors[0])
    OUT_FILE.write_text(
        json.dumps(
            [
                {**article, "vector": vector}
                for article, vector in zip(articles, vectors)
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    print(f"ok: {len(articles)} articles, dim={dim} → {OUT_FILE.name}")


if __name__ == "__main__":
    main()
