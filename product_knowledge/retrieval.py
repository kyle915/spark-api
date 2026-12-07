"""Pick the few chunks of a brand's website/document text that answer a question.

Uses fast in-process BM25 lexical scoring first for exact product/fact lookups,
paired with cached OpenAI semantic embeddings (``text-embedding-3-small`` stored
in Django's cache — zero DB migrations) to recover recall on paraphrased or
synonym questions where BM25 finds no lexical match (or full hybrid BM25 +
cosine fusion when ``use_embeddings=True``). Degrades cleanly to BM25 whenever
``OPENAI_API_KEY`` is unset or embeddings are unavailable.
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
from collections import Counter
from dataclasses import dataclass

from django.conf import settings
from django.core.cache import cache

from .crawler import display_url

logger = logging.getLogger(__name__)

# ~800 tokens at ~4 chars/token.
CHUNK_CHARS = 3200
CHUNK_OVERLAP_CHARS = 300
TOP_K = 4
MAX_PER_SOURCE = 2
_K1 = 1.4
_B = 0.75
_EMBED_CACHE_TTL_SECONDS = 7 * 24 * 3600
_MAX_EMBED_CHUNKS = 250
_SEMANTIC_ONLY_MIN_COSINE = 0.25
_HYBRID_MIN_SCORE = 0.22

_STOP = set(
    """a an and are as at be but by can do does for from has have how i if in is it its
    me my of on or our so than that the their them then there these they this to
    us was we what when where which who why will with you your yours about any all
    much many does did get got just please tell know there's what's whats""".split()
)


def _stem(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def tokenize(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+(?:\.[0-9]+)?", (text or "").lower())
    return [_stem(w) for w in words if w not in _STOP and (len(w) > 1 or w.isdigit())]


def chunk_text(
    text: str, size: int = CHUNK_CHARS, overlap: int = CHUNK_OVERLAP_CHARS
) -> list[str]:
    """Split on line boundaries into ~size-char chunks with a little overlap."""
    text = (text or "").strip()
    if len(text) <= size:
        return [text] if text else []
    chunks: list[str] = []
    current: list[str] = []
    length = 0
    for line in text.split("\n"):
        while len(line) > size:  # one enormous line: hard-split it
            head, line = line[:size], line[size - overlap :]
            if current:
                chunks.append("\n".join(current))
                current, length = [], 0
            chunks.append(head)
        if length + len(line) + 1 > size and current:
            chunks.append("\n".join(current))
            tail = chunks[-1][-overlap:]
            current, length = [tail], len(tail)
        current.append(line)
        length += len(line) + 1
    if current:
        chunks.append("\n".join(current))
    return [c.strip() for c in chunks if c.strip()]


def source_label(source) -> str:
    """What the BA sees under an answer: the page address or document title."""
    if source.is_website:
        return f"From {display_url(source.url or source.ref)}"
    title = (source.title or "").strip() or source.get_kind_display()
    return f"From {title}"[:160]


@dataclass
class Chunk:
    source_id: int
    label: str
    text: str
    score: float = 0.0


def _embed_cache_key(model_name: str, text: str) -> str:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]
    return f"pk:emb:v1:{model_name}:{digest}"


def _semantic_scores(chunks: list[Chunk], question: str) -> list[float] | None:
    """Compute cached cosine similarity scores between ``question`` and each
    chunk. Returns ``None`` if embeddings are disabled, unconfigured, or fail."""
    if not chunks or len(chunks) > _MAX_EMBED_CHUNKS:
        return None
    if not (getattr(settings, "OPENAI_API_KEY", "") or "").strip():
        return None

    from utils.ai_text import (
        AiUnavailable,
        DEFAULT_EMBEDDING_MODEL,
        cosine_similarity,
        embed_texts,
    )

    model_name = (
        getattr(settings, "OPENAI_EMBEDDING_MODEL", "") or DEFAULT_EMBEDDING_MODEL
    ).strip() or DEFAULT_EMBEDDING_MODEL

    chunk_inputs = [f"{c.label}\n{c.text}"[:2400] for c in chunks]
    keys = [_embed_cache_key(model_name, t) for t in chunk_inputs]
    try:
        cached = cache.get_many(keys) or {}
    except Exception:  # noqa: BLE001
        cached = {}

    missing_indices: list[int] = []
    missing_texts: list[str] = []
    for idx, key in enumerate(keys):
        vec = cached.get(key)
        if not isinstance(vec, list) or not vec:
            missing_indices.append(idx)
            missing_texts.append(chunk_inputs[idx])

    try:
        # Batch the query + any uncached chunk texts in a single OpenAI request.
        batch_vectors, _used_model = embed_texts(
            [question, *missing_texts],
            model=model_name,
            timeout=8.0,
        )
    except (AiUnavailable, Exception) as exc:  # noqa: BLE001
        logger.debug("product_knowledge hybrid embeddings skipped: %s", exc)
        return None

    if not batch_vectors:
        return None
    q_vec = batch_vectors[0]
    new_vecs = batch_vectors[1:]
    to_cache: dict[str, list[float]] = {}
    for idx, vec in zip(missing_indices, new_vecs):
        cached[keys[idx]] = vec
        to_cache[keys[idx]] = vec
    if to_cache:
        try:
            cache.set_many(to_cache, timeout=_EMBED_CACHE_TTL_SECONDS)
        except Exception:  # noqa: BLE001
            pass

    return [
        max(0.0, cosine_similarity(q_vec, cached.get(key)))
        for key in keys
    ]


def _select_top(chunks: list[Chunk], *, k: int, min_score: float = 0.0) -> list[Chunk]:
    ranked = sorted(
        (c for c in chunks if c.score > min_score),
        key=lambda c: (-c.score, c.source_id, c.text[:40]),
    )
    picked: list[Chunk] = []
    per_source: Counter = Counter()
    for c in ranked:
        if per_source[c.source_id] >= MAX_PER_SOURCE:
            continue
        picked.append(c)
        per_source[c.source_id] += 1
        if len(picked) >= k:
            break
    return picked


def top_chunks(
    sources,
    question: str,
    k: int = TOP_K,
    *,
    use_embeddings: bool | None = None,
) -> list[Chunk]:
    """The best ``k`` chunks for ``question`` (BM25 + optional cached semantic
    embeddings over the brand's sources).

    ``sources`` are KnowledgeSource rows already filtered to one tenant and
    to non-excluded, readable rows. When ``use_embeddings`` is ``None``
    (default), cached semantic embeddings run automatically if BM25 finds no
    lexical match (recovering paraphrased questions) and
    ``PRODUCT_KNOWLEDGE_HYBRID_EMBEDDINGS`` is enabled. Pass
    ``use_embeddings=True`` for full hybrid BM25 + cosine fusion on every
    query, or ``False`` for pure BM25.
    """
    chunks: list[Chunk] = []
    docs: list[list[str]] = []
    for src in sources:
        label = source_label(src)
        # Title + address words count for every chunk of a source, so
        # "OG Luxe" finds the OG Luxe page even if the body says "it".
        head = tokenize(f"{src.title} {display_url(src.url) if src.url else ''}")
        for piece in chunk_text(src.text):
            chunks.append(Chunk(source_id=src.id, label=label, text=piece))
            docs.append(head + tokenize(piece))
    if not chunks:
        return []
    q_terms = list(dict.fromkeys(tokenize(question)))
    n = len(docs)
    avg = sum(len(d) for d in docs) / n or 1.0
    df: Counter = Counter()
    for d in docs:
        df.update(set(d))
    bm25_scores: list[float] = []
    for chunk, d in zip(chunks, docs):
        tf = Counter(d)
        score = 0.0
        for term in q_terms:
            f = tf.get(term, 0)
            if not f:
                continue
            idf = math.log(1 + (n - df[term] + 0.5) / (df[term] + 0.5))
            score += idf * f * (_K1 + 1) / (f + _K1 * (1 - _B + _B * len(d) / avg))
        chunk.score = score
        bm25_scores.append(score)

    max_bm25 = max(bm25_scores) if bm25_scores else 0.0
    hybrid_enabled = bool(getattr(settings, "PRODUCT_KNOWLEDGE_HYBRID_EMBEDDINGS", True))
    want_embeddings = (
        use_embeddings is True
        or (use_embeddings is None and hybrid_enabled and max_bm25 <= 0.0)
    )

    if want_embeddings:
        sem_scores = _semantic_scores(chunks, question)
        if sem_scores is not None:
            if max_bm25 > 0.0:
                for chunk, bm25, cos in zip(chunks, bm25_scores, sem_scores):
                    chunk.score = 0.55 * (bm25 / max_bm25) + 0.45 * cos
                picked = _select_top(chunks, k=k, min_score=_HYBRID_MIN_SCORE)
            else:
                for chunk, cos in zip(chunks, sem_scores):
                    chunk.score = cos
                picked = _select_top(chunks, k=k, min_score=_SEMANTIC_ONLY_MIN_COSINE)
            if picked:
                return picked

    picked = _select_top(chunks, k=k, min_score=0.0)
    if picked:
        return picked
    # Nothing matched: give the model the brand's own overview to work from.
    overview = sorted(
        (s for s in sources if s.is_website and s.text),
        key=lambda s: (len(display_url(s.url or s.ref)), s.id),
    )
    if overview:
        first = chunk_text(overview[0].text)[:1]
        return (
            [
                Chunk(
                    source_id=overview[0].id,
                    label=source_label(overview[0]),
                    text=first[0],
                )
            ]
            if first
            else []
        )
    return []
