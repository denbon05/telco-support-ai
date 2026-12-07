"""Снапшот векторов базы знаний: считается заранее, студенту не нужен.

    python -m kb.build_snapshot     # data/kb/*.md + LM Studio → kb/vectors.json

Эмбеддинги считаются один раз при сборке эталона (модель
text-embedding-embeddinggemma-300m-qat в LM Studio) и складываются в
kb/vectors.json. `make seed` грузит статьи вместе с векторами в
kb_chunks — локальная модель эмбеддингов студенту не требуется.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx2

KB_DIR = Path(__file__).resolve().parent.parent / "data" / "kb"
OUT_FILE = Path(__file__).resolve().parent / "vectors.json"

EMBED_MODEL = "text-embedding-embeddinggemma-300m-qat"
EMBED_URL = "http://127.0.0.1:1234/v1/embeddings"

# Префиксы embeddinggemma (как в М2): разные для запроса и документа.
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
