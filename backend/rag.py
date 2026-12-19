"""
rag.py — RAG (Retrieval-Augmented Generation) module for Mindpad AI.

Architecture:
  • Upload  → PyPDF2 text extraction → tiktoken token count
           → the LLM decides optimal chunk count (hard cap: 1000 tokens/chunk)
           → Pinecone multilingual-e5-large embeds each chunk
           → vectors upserted into namespace = Clerk user_id
           → metadata (doc_id, name, chunk_count…) saved to MongoDB

  • Chat    → embed user query → Pinecone top-3 retrieval from user namespace
           → inject retrieved context into LLM system prompt

  • Delete  → remove Pinecone vectors + MongoDB metadata row

Namespace strategy:
  Each Clerk user_id becomes an isolated Pinecone namespace so users
  can NEVER see each other's documents, even inside the same index.
"""

import os
import uuid
import asyncio
import io
import base64
import hashlib
import ipaddress
import socket
from html.parser import HTMLParser
from urllib.parse import urlparse, urljoin
from typing import List, Optional
from datetime import datetime, timezone

import tiktoken
from bson import ObjectId
from fastapi import APIRouter, UploadFile, File, Header, HTTPException
import httpx
import scrapedo
from pydantic import BaseModel
from llm import llm_complete, transcribe_audio
from storage import refresh_storage_used
import r2
from pinecone import Pinecone, ServerlessSpec
from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient

load_dotenv()

router = APIRouter(tags=["RAG"])

# ── Clients ────────────────────────────────────────────────────────────────────
_pc = Pinecone(api_key=os.environ.get("PINECONE_API_KEY"))
PINECONE_INDEX_NAME = os.environ.get("PINECONE_INDEX_NAME", "mindpad-ai")
EMBEDDING_MODEL = "multilingual-e5-large"   # 1024-dim, Pinecone-native
EMBED_DIM = 1024
EMBED_BATCH_SIZE = 90   # stay safely under multilingual-e5-large's 96-input limit

# Pinecone-hosted cross-encoder reranker (remote call, nothing runs locally).
# Set RERANK_MODEL="" to disable reranking.
RERANK_MODEL = os.environ.get("RERANK_MODEL", "bge-reranker-v2-m3")
RERANK_CANDIDATE_MULT = 4    # fetch top_k * 4 candidates, rerank, keep top_k
RERANK_MAX_CANDIDATES = 50   # API accepts up to 100 docs per call

_mongo = AsyncIOMotorClient(os.environ.get("MONGODB_URI"))
_db = _mongo["mindpad_ai"]
pdf_docs_col  = _db["pdf_docs"]    # per-PDF metadata for each user
notebooks_col = _db["notebooks"]   # same collection as chat.py uses

# ── Ensure MongoDB indexes (called once at startup) ────────────────────────────
async def ensure_indexes():
    """
    Create indexes needed for deduplication and list queries.
    Motor's create_index is idempotent — safe to call on every startup.
    """
    # Fast dedup lookup: (user_id, pdf_hash)
    await pdf_docs_col.create_index(
        [("user_id", 1), ("pdf_hash", 1)],
        name="user_pdf_hash",
        background=True,
    )
    # Fast notebook PDF listing
    await pdf_docs_col.create_index(
        [("notebook_id", 1), ("user_id", 1), ("uploaded_at", -1)],
        name="notebook_user_uploaded",
        background=True,
    )
    print("[RAG] MongoDB indexes ensured.")

# ── Tokenizer ──────────────────────────────────────────────────────────────────
_enc = tiktoken.get_encoding("cl100k_base")


def count_tokens(text: str) -> int:
    return len(_enc.encode(text))


def split_into_token_chunks(text: str, max_tokens: int) -> List[str]:
    """
    Split *text* into chunks of at most *max_tokens* each,
    breaking on whitespace boundaries so words are never cut mid-way.
    """
    words = text.split()
    chunks: List[str] = []
    current: List[str] = []
    current_tokens = 0

    for word in words:
        wt = len(_enc.encode(word))
        if current_tokens + wt > max_tokens and current:
            chunks.append(" ".join(current))
            current, current_tokens = [], 0
        current.append(word)
        current_tokens += wt

    if current:
        chunks.append(" ".join(current))
    return chunks


# ── Pinecone index (lazy-initialised once per process) ─────────────────────────
_index = None


def _init_index():
    """Create the Pinecone serverless index if it doesn't exist, then cache it."""
    global _index
    if _index is not None:
        return _index

    existing = [idx.name for idx in _pc.list_indexes()]
    if PINECONE_INDEX_NAME not in existing:
        print(f"[Pinecone] Creating index '{PINECONE_INDEX_NAME}' …")
        _pc.create_index(
            name=PINECONE_INDEX_NAME,
            dimension=EMBED_DIM,
            metric="cosine",
            spec=ServerlessSpec(cloud="aws", region="us-east-1"),
        )

    _index = _pc.Index(PINECONE_INDEX_NAME)
    print(f"[Pinecone] Index '{PINECONE_INDEX_NAME}' ready.")
    return _index


def get_index():
    return _init_index()


# ── LLM: choose optimal chunk count ──────────────────────────────────────────
async def decide_chunk_count(total_tokens: int, pdf_name: str, max_chunk_tokens: int = 1000) -> int:
    """
    Ask the LLM to pick the ideal number of chunks that balances semantic
    coherence vs. retrieval precision.  Hard constraints are enforced
    after the LLM responds:
      - max `max_chunk_tokens` tokens / chunk (1000 by default, 512 at low accuracy)
      - min 100 tokens  / chunk (to avoid meaningless micro-chunks)
    """
    # Hard-floor: need at least ⌈tokens/1000⌉ chunks to stay under 1000/chunk
    min_n = max(1, -(-total_tokens // max_chunk_tokens))        # ceiling division
    # Hard-ceiling: no more than ⌊tokens/100⌋ chunks (100-token min per chunk)
    max_n = max(1, total_tokens // 100)

    prompt = (
        f"You are a RAG chunking expert.\n"
        f"Document: \"{pdf_name}\" | Total tokens: {total_tokens}\n"
        f"Constraints: each chunk must be between 100 and {max_chunk_tokens} tokens.\n"
        f"Valid range for chunk count: {min_n} to {min(max_n, 50)}.\n"
        f"Goal: choose the optimal chunk count for precise, retrievable semantic chunks. "
        f"Prefer more, smaller chunks over fewer large ones when the document permits.\n"
        f"Reply with ONLY a single integer inside <answer> tags. Example: <answer>12</answer>"
    )

    resp = await llm_complete(
        messages=[{"role": "user", "content": prompt}],
        max_tokens=256,
        temperature=0.2,
    )
    raw = resp.choices[0].message.content.strip()

    # Primary: extract value from <answer> tags
    import re as _re
    answer_match = _re.search(r"<answer>\s*(\d+)\s*</answer>", raw)
    if answer_match:
        n = int(answer_match.group(1))
    else:
        # Fallback: take the last standalone integer in the response
        # (avoids grabbing token-count numbers from a reasoning preamble)
        all_ints = _re.findall(r"\b(\d+)\b", raw)
        n = int(all_ints[-1]) if all_ints else 0

    clamped = max(min_n, min(n, max_n, 50))
    print(f"[RAG] LLM suggested {n} chunks → clamped to {clamped} (valid range {min_n}–{min(max_n, 50)})")
    return clamped


# ── Accuracy slider (0-100) ───────────────────────────────────────────────────
#   < 33.33  : low  — chunks capped at 512 tokens, no reranking
#   33.33-66.66 : mid — dynamic chunking (≤1000 tokens), no reranking
#   >= 66.67 : high — dynamic chunking + reranking
ACCURACY_LOW_MAX = 100 / 3
ACCURACY_HIGH_MIN = 200 / 3
LOW_ACCURACY_CHUNK_TOKENS = 512


def parse_accuracy(value) -> Optional[float]:
    """Parse the accuracy slider value (0-100); None when absent or invalid."""
    try:
        return max(0.0, min(100.0, float(value)))
    except (TypeError, ValueError):
        return None


def max_chunk_tokens_for(accuracy: Optional[float]) -> int:
    return LOW_ACCURACY_CHUNK_TOKENS if accuracy is not None and accuracy < ACCURACY_LOW_MAX else 1000


# ── Embed helper (sync, runs in thread pool) ───────────────────────────────────
def _embed_sync(texts: List[str], input_type: str) -> List[List[float]]:
    result = _pc.inference.embed(
        model=EMBEDDING_MODEL,
        inputs=texts,
        parameters={"input_type": input_type, "truncate": "END"},
    )
    return [item["values"] for item in result]


async def embed_texts(texts: List[str], input_type: str = "passage") -> List[List[float]]:
    return await asyncio.to_thread(_embed_sync, texts, input_type)


def _rerank_sync(query: str, docs: List[str], top_n: int) -> List[tuple]:
    """Returns [(original_index, relevance_score)] in ranked order."""
    result = _pc.inference.rerank(
        model=RERANK_MODEL,
        query=query,
        documents=[{"id": str(i), "text": t} for i, t in enumerate(docs)],
        top_n=top_n,
        return_documents=False,
        parameters={"truncate": "END"},
    )
    return [(int(item["index"]), float(item["score"])) for item in result.data]


async def rerank_texts(query: str, docs: List[str], top_n: int) -> List[tuple]:
    return await asyncio.to_thread(_rerank_sync, query, docs, top_n)


# ── Public: RAG context retrieval (called from chat.py) ──────────────────────
async def generate_pdf_summary(doc_id: str, user_id: str, filename: str) -> tuple:
    """
    Generate a structured HTML summary AND a short notebook name for a newly-uploaded PDF
    in a single LLM call — eliminates the race condition that existed when both were
    separate sequential calls.

    Strategy:
      1. Embed a broad summary query
      2. Retry querying Pinecone up to 4 times (3 s apart) — serverless
         indexes can take a few seconds to become queryable after upsert
      3. Feed the top-10 retrieved chunks to the LLM, which responds with:
             NOTEBOOK_NAME: <4-7 word title in Title Case>
             <rest is clean HTML summary>
      4. Parse the first line to extract the notebook name
      5. Return (summary_html, notebook_name)
    """
    SUMMARY_QUERY = (
        "introduction overview main topic methodology findings results "
        "conclusions key points abstract"
    )
    fallback_name = (filename.rsplit(".", 1)[0] if "." in filename else filename)[:80]

    try:
        q_vec = await embed_texts([SUMMARY_QUERY], "query")
        index = await asyncio.to_thread(get_index)

        # ── Retry loop: wait for Pinecone to index the freshly upserted vectors
        # top_k=4 keeps us inside the LLM token limit:
        #   4 chunks × ~1000 tokens = ~4000 ctx + ~500 prompt + 1200 output ≈ 5700 total
        # (top_k=10 was causing rate-limit failures on subsequent uploads)
        results = None
        for attempt in range(4):                      # try up to 4 times
            r = await asyncio.to_thread(
                index.query,
                vector=q_vec[0],
                top_k=4,
                namespace=user_id,
                include_metadata=True,
                filter={"doc_id": {"$in": [doc_id]}},
            )
            if r.matches:
                results = r
                print(f"[RAG] Pinecone returned {len(r.matches)} matches on attempt {attempt+1}")
                break
            print(f"[RAG] Pinecone returned 0 matches (attempt {attempt+1}/4) — waiting 3 s…")
            await asyncio.sleep(3)

        if not results or not results.matches:
            print(f"[RAG] No Pinecone matches found after retries for doc_id={doc_id}")
            return "", fallback_name

        # Sort by chunk_index so context reads in document order
        sorted_matches = sorted(
            results.matches,
            key=lambda m: m.metadata.get("chunk_index", 0),
        )
        context = "\n\n---\n\n".join(
            m.metadata.get("text", "") for m in sorted_matches
        )

        prompt = (
            f'You are summarizing the PDF "{filename}".\n'
            f"Using ONLY the excerpts below, produce two things:\n\n"
            f"1. FIRST LINE ONLY — a short notebook title (4-7 words, Title Case, no quotes, no punctuation at end).\n"
            f"   Start this line with exactly: NOTEBOOK_NAME: \n"
            f"   Example: NOTEBOOK_NAME: Climate Change Economic Impacts Study\n\n"
            f"2. THEN — a comprehensive, structured HTML summary.\n"
            f"   Cover: main topic, key arguments, methodology (if present), findings, conclusions.\n\n"
            f"STRICT RULES:\n"
            f"  - The very first line must be: NOTEBOOK_NAME: <title>\n"
            f"  - After that, output ONLY clean HTML: <h3>, <p>, <ul>, <li>, <strong>, <em>, <hr> tags\n"
            f"  - No <html>/<body>/<head> tags, no inline styles, no markdown\n"
            f"  - Do NOT open the summary with 'Here is a summary' — go straight into content\n"
            f"  - The notebook title must NOT be generic (avoid: 'PDF Summary', 'Research Notes', 'Document Overview')\n"
            f"  - The notebook title must NOT be the filename or its words\n\n"
            f"DOCUMENT EXCERPTS:\n{context}"
        )

        resp = await llm_complete(
            messages=[{"role": "user", "content": prompt}],
            max_tokens=2400,
            temperature=0.3,
        )
        raw = resp.choices[0].message.content.strip()

        # ── Parse: first line = NOTEBOOK_NAME: <name>, rest = HTML summary
        notebook_name = fallback_name
        summary = raw

        lines = raw.split("\n", 1)
        first_line = lines[0].strip()
        if first_line.upper().startswith("NOTEBOOK_NAME:"):
            extracted = first_line[len("NOTEBOOK_NAME:"):].strip().strip('"\' ').rstrip(".,;:")
            if extracted:
                notebook_name = extracted
            summary = lines[1].strip() if len(lines) > 1 else ""
        else:
            # LLM didn't follow format — whole response is summary, use fallback name
            print(f"[RAG] Warning: LLM did not start with NOTEBOOK_NAME: prefix. Raw start: {first_line[:80]}")

        print(f"[RAG] Summary generated for '{filename}' ({len(summary)} chars)")
        print(f"[RAG] Notebook name extracted: '{notebook_name}'")
        return summary, notebook_name

    except Exception as exc:
        print(f"[RAG summary error] {exc}")
        return "", fallback_name


# generate_notebook_name has been merged into generate_pdf_summary above.
# Both the summary and the notebook name are now produced in a single LLM call
# to eliminate the race condition that occurred when the naming call ran
# before the summary was reliably written to MongoDB.


async def retrieve_rag_context(
    query: str,
    user_id: str,
    doc_ids: List[str],
    top_k: int = 3,
    namespace: Optional[str] = None,
    accuracy: Optional[float] = None,
) -> tuple:
    """
    Embed *query*, query Pinecone in the given namespace (defaults to the user's
    PDF namespace) filtered to *doc_ids*, and return:
      - formatted context string (for injection into system prompt)
      - list of source dicts (for frontend hover citations)

    Pass namespace=f"{user_id}_dr" to query the deep-research namespace.

    When multiple doc_ids are provided each doc is queried individually
    (1 chunk per doc guaranteed), then all results are merged and the
    top `top_k` by score are kept — ensuring every selected PDF contributes.

    *accuracy* (0-100, from the chat bar slider): reranking runs only at high
    accuracy (>= 66.67). None (other features) keeps the default of reranking on.

    Returns ("", []) if nothing relevant is found or an error occurs.
    """
    if not doc_ids:
        return "", []
    try:
        q_vec = await embed_texts([query], "query")
        index = await asyncio.to_thread(get_index)

        ns = namespace or user_id
        print(f"[RAG] retrieve_rag_context called: top_k={top_k}, doc_ids={doc_ids}, namespace='{ns}'")
        # Unified query across all selected PDFs — cosine similarity decides
        # relevance.  All PDFs in a notebook share the same user namespace so a
        # single $in filter is all that's needed; no per-doc round-trips.
        use_rerank = bool(RERANK_MODEL) and (accuracy is None or accuracy >= ACCURACY_HIGH_MIN)
        fetch_k = top_k
        if use_rerank:
            fetch_k = min(top_k * RERANK_CANDIDATE_MULT, RERANK_MAX_CANDIDATES)
        results = await asyncio.to_thread(
            index.query,
            vector=q_vec[0],
            top_k=fetch_k,
            namespace=ns,
            include_metadata=True,
            filter={"doc_id": {"$in": doc_ids}},
        )
        all_matches = results.matches or []
        print(f"[RAG] Pinecone returned {len(all_matches)} chunk(s) (fetch_k={fetch_k}, top_k={top_k}) across {len(doc_ids)} doc(s)")

        if not all_matches:
            return "", []

        # ── Rerank candidates with a cross-encoder; fall back to vector order on any failure
        rerank_scores: List[Optional[float]] = [None] * len(all_matches)
        if use_rerank and len(all_matches) > 1:
            try:
                texts = [(m.metadata or {}).get("text", "") or " " for m in all_matches]
                ranked = await rerank_texts(query, texts, min(top_k, len(all_matches)))
                rerank_scores = [s for _, s in ranked]
                all_matches = [all_matches[i] for i, _ in ranked]
                print(f"[RAG] Reranked with {RERANK_MODEL}: kept {len(all_matches)} of {len(texts)} candidates")
            except Exception as exc:
                print(f"[RAG] Rerank failed ({exc}) — using vector order")
                rerank_scores = [None] * len(all_matches)
        all_matches = all_matches[:top_k]

        parts: List[str] = []
        sources: List[dict] = []
        for pos, match in enumerate(all_matches):
            meta = match.metadata or {}
            source = meta.get("pdf_name", "document")
            chunk_text = meta.get("text", "")
            vec_score = round(float(match.score), 3) if match.score else 0.0
            parts.append(f"[Source: {source}]\n{chunk_text}")
            sources.append({
                "pdf_name":     source,
                "chunk_index":  meta.get("chunk_index", 0),
                "doc_id":       meta.get("doc_id", ""),
                "text":         chunk_text,
                "score":        round(rerank_scores[pos], 3) if rerank_scores[pos] is not None else vec_score,
                "vector_score": vec_score,
            })

        return "\n\n---\n\n".join(parts), sources

    except Exception as e:
        print(f"[RAG retrieve error] {e}")
        return "", []


# ── POST /upload-pdf ───────────────────────────────────────────────────────────
@router.post("/upload-pdf")
async def upload_pdf(
    file: UploadFile = File(...),
    authorization: Optional[str] = Header(None),
    x_notebook_id: Optional[str] = Header(None, alias="X-Notebook-Id"),
    x_multimedia_retrieval: Optional[str] = Header(None, alias="X-Multimedia-Retrieval"),
    x_accuracy: Optional[str] = Header(None, alias="X-Accuracy"),
):
    """
    Full RAG ingestion pipeline with deduplication:
      0. SHA-256 hash of raw bytes → check MongoDB for existing user doc
         If match found → reuse existing doc_id / vectors (skip steps 1-6)
      1. Extract text (PyPDF2)
      2. Count tokens (tiktoken cl100k_base)
      3. the LLM decides optimal chunk count (max 1000 tokens/chunk)
      4. Split text into chunks
      5. Embed with Pinecone multilingual-e5-large
      6. Upsert into Pinecone — namespace = Clerk user_id
      7. Save metadata to MongoDB pdf_docs collection
    """
    # ── Auth ───────────────────────────────────────────────────────────────────
    # Import here to avoid circular import at module load time
    from chat import get_current_user
    user_id, _ = await get_current_user(authorization)

    notebook_id = x_notebook_id or ""
    if not notebook_id:
        raise HTTPException(status_code=400, detail="X-Notebook-Id header is required")

    pdf_bytes = await file.read()
    filename = file.filename or "document.pdf"

    async def _extract_pdf_text() -> str:
        try:
            import PyPDF2
            reader = PyPDF2.PdfReader(io.BytesIO(pdf_bytes))
            return "\n".join(page.extract_text() or "" for page in reader.pages)
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"PDF read error: {exc}")

    return await _ingest_document(
        user_id, notebook_id, filename, pdf_bytes, _extract_pdf_text, kind="pdf",
        multimedia_enabled=(x_multimedia_retrieval or "").lower() in ("true", "1", "yes"),
        accuracy=parse_accuracy(x_accuracy),
    )


async def _ingest_document(
    user_id: str,
    notebook_id: str,
    filename: str,
    pdf_bytes: bytes,
    extract_text,
    kind: str = "pdf",
    multimedia_enabled: bool = False,
    source_url: str = "",
    accuracy: Optional[float] = None,
):
    """
    Shared ingestion pipeline for every source type (pdf | audio | website).
    `pdf_bytes` is the raw source (used for the size, dedup hash and image
    extraction); `extract_text` is an async callable that returns its text and is
    only awaited when the source has not been indexed before.
    """
    # ── Storage cap check ──────────────────────────────────────────────────────
    # Read user's plan-based storage limit (default 50 MB for free)
    _users_meta_col = _db["users_meta"]
    _meta = await _users_meta_col.find_one({"user_id": user_id}, {"storage_limit_mb": 1, "plan": 1})
    _limit_mb  = (_meta or {}).get("storage_limit_mb", 50)
    _limit_bytes = _limit_mb * 1024 * 1024

    # Sum up sizes of all previously uploaded PDFs for this user
    _used_bytes = 0
    async for _pdoc in pdf_docs_col.find({"user_id": user_id}, {"size": 1}):
        _used_bytes += _pdoc.get("size", 0)

    if _used_bytes + len(pdf_bytes) > _limit_bytes:
        _used_mb = round(_used_bytes / (1024 * 1024), 1)
        _file_mb = round(len(pdf_bytes) / (1024 * 1024), 1)
        raise HTTPException(
            status_code=413,
            detail=(
                f"Storage limit reached. You have used {_used_mb} MB of your "
                f"{_limit_mb} MB quota. This file is {_file_mb} MB. "
                f"Upgrade your plan to get more storage."
            ),
        )
    # ──────────────────────────────────────────────────────────────────────────

    # ── 0. Deduplication: hash the raw bytes ───────────────────────────────────
    pdf_hash = hashlib.sha256(pdf_bytes).hexdigest()
    print(f"[RAG] PDF hash for '{filename}': {pdf_hash[:16]}…")

    # Check if this user has already processed an identical PDF elsewhere
    existing_doc = await pdf_docs_col.find_one(
        {"user_id": user_id, "pdf_hash": pdf_hash},
        # Prefer docs that have a summary already; sort by upload date descending
        sort=[("uploaded_at", -1)],
    )

    if existing_doc:
        # ── Fast path: reuse existing vectors ─────────────────────────────────
        orig_doc_id      = existing_doc["doc_id"]
        orig_total_toks  = existing_doc.get("total_tokens", 0)
        orig_chunks      = existing_doc.get("chunk_count", 0)
        orig_tpc         = existing_doc.get("tokens_per_chunk", 0)
        orig_summary     = existing_doc.get("summary", "")
        orig_pdf_url    = existing_doc.get("pdf_url", "")
        orig_name        = existing_doc.get("suggested_name") or existing_doc.get("name", filename)

        print(f"[RAG] ♻️  Duplicate PDF detected — reusing doc_id={orig_doc_id} "
              f"from notebook {existing_doc.get('notebook_id')} "
              f"(skipping embed + Pinecone upsert)")

        # Create a fresh pdf_docs row for *this* notebook that points to the
        # same doc_id so Pinecone vector queries work without any re-indexing.
        new_meta = {
            "doc_id":           orig_doc_id,      # same Pinecone vectors!
            "notebook_id":      notebook_id,
            "user_id":          user_id,
            "name":             filename,
            "size":             len(pdf_bytes),
            "total_tokens":     orig_total_toks,
            "chunk_count":      orig_chunks,
            "tokens_per_chunk": orig_tpc,
            "uploaded_at":      datetime.now(timezone.utc),
            "selected":         True,
            "summary":          orig_summary,
            "pdf_url": orig_pdf_url,
            "pdf_hash":         pdf_hash,
            "source_type":      kind,
            "source_url":       source_url,
            "reused_from":      existing_doc["_id"],  # audit trail
        }
        await pdf_docs_col.insert_one(new_meta)

        # Persist a "♻️ Already indexed" summary message to the notebook chat
        if orig_summary:
            try:
                meta_line = (
                    f'<p><strong>{filename}</strong> '
                    f'&nbsp;<em style="font-size:0.8em;opacity:0.6">'
                    f'{orig_total_toks:,} tokens · {orig_chunks} chunks — '
                    f'<strong>♻️ reused from existing index</strong>'
                    f'</em></p><hr>'
                )
                await notebooks_col.update_one(
                    {"_id": ObjectId(notebook_id)},
                    {
                        "$push": {"messages": {"role": "assistant", "content": meta_line + orig_summary}},
                        "$set":  {"updated_at": datetime.now(timezone.utc)},
                    },
                )
                print(f"[RAG] Reuse summary persisted to notebook {notebook_id}")
            except Exception as exc:
                print(f"[RAG] Warning: could not persist reuse summary: {exc}")

        return {
            "doc_id":           orig_doc_id,
            "name":             filename,
            "total_tokens":     orig_total_toks,
            "chunk_count":      orig_chunks,
            "tokens_per_chunk": orig_tpc,
            "selected":         True,
            "summary":          orig_summary,
            "suggested_name":   orig_name,
            "pdf_url": orig_pdf_url,
            "reused":           True,   # ← tells frontend to skip the file re-upload
            "source_type":      kind,
        }
    # ── End fast path ─────────────────────────────────────────────────────────

    # ── 1. Extract text ────────────────────────────────────────────────────────
    full_text = ((await extract_text()) or "").strip()
    if not full_text:
        raise HTTPException(
            status_code=422,
            detail={
                "pdf": "No extractable text found. The PDF may be scanned or image-only.",
                "audio": "No speech could be transcribed from this audio file.",
                "website": "No readable text could be extracted from this page.",
            }.get(kind, "No extractable text found."),
        )

    # ── 2. Count tokens ────────────────────────────────────────────────────────
    total_tokens = count_tokens(full_text)
    print(f"[RAG] '{filename}' → {total_tokens} tokens")

    # ── 3. the LLM decides chunk count ────────────────────────────────────────────
    chunk_cap = max_chunk_tokens_for(accuracy)
    num_chunks_target = await decide_chunk_count(total_tokens, filename, chunk_cap)
    tokens_per_chunk = min(chunk_cap, max(200, total_tokens // max(1, num_chunks_target)))

    # ── 4. Split text ──────────────────────────────────────────────────────────
    chunks = split_into_token_chunks(full_text, tokens_per_chunk)
    actual_chunks = len(chunks)
    print(f"[RAG] {actual_chunks} chunks @ ≤{tokens_per_chunk} tokens each")

    # ── 5. Embed chunks (batched — multilingual-e5-large limit: 96 inputs/call) ──
    # A 1-second pause between batches avoids Pinecone inference 429s on large PDFs.
    try:
        embeddings: List[List[float]] = []
        for batch_idx, batch_start in enumerate(range(0, actual_chunks, EMBED_BATCH_SIZE)):
            if batch_idx > 0:
                await asyncio.sleep(1)   # rate-limit guard between batches
            batch = chunks[batch_start : batch_start + EMBED_BATCH_SIZE]
            batch_embeddings = await embed_texts(batch, "passage")
            embeddings.extend(batch_embeddings)
            print(f"[RAG] Embedded chunks {batch_start}–{batch_start + len(batch) - 1} "
                  f"({len(batch_embeddings)} vectors)")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Embedding failed: {exc}")

    # ── 6. Upsert to Pinecone ──────────────────────────────────────────────────
    doc_id = uuid.uuid4().hex
    vectors = [
        {
            "id": f"{doc_id}::chunk_{i}",
            "values": embeddings[i],
            "metadata": {
                "doc_id":      doc_id,
                "notebook_id": notebook_id,
                "user_id":     user_id,
                "pdf_name":    filename,
                "chunk_index": i,
                # Store at most 2 000 chars so Pinecone metadata stays lean
                "text":        chunks[i][:2000],
            },
        }
        for i in range(actual_chunks)
    ]

    try:
        index = await asyncio.to_thread(get_index)
        # Batch upserts — Pinecone recommends ≤100 vectors per call
        for batch_start in range(0, len(vectors), 100):
            await asyncio.to_thread(
                index.upsert,
                vectors=vectors[batch_start : batch_start + 100],
                namespace=user_id,          # ← user-isolated namespace
            )
        print(f"[RAG] Upserted {actual_chunks} vectors → namespace='{user_id}'")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Pinecone upsert failed: {exc}")

    # ── 7. Save metadata to MongoDB (summary + pdf_url added later) ────────
    await pdf_docs_col.insert_one({
        "doc_id":           doc_id,
        "notebook_id":      notebook_id,
        "user_id":          user_id,
        "name":             filename,
        "size":             len(pdf_bytes),
        "total_tokens":     total_tokens,
        "chunk_count":      actual_chunks,
        "tokens_per_chunk": tokens_per_chunk,
        "uploaded_at":      datetime.now(timezone.utc),
        "selected":         True,
        "summary":          "",   # placeholder — filled in step 8
        "pdf_url": "",   # placeholder — set by POST /storage/upload after the file is stored in R2
        "pdf_hash":         pdf_hash,  # for deduplication on future uploads
        "source_type":      kind,
        "source_url":       source_url,
    })

    # ── 8a. Multimedia retrieval: extract images, describe with Llama 4 Scout,
    #          embed descriptions, upsert into same Pinecone namespace ─────────
    if multimedia_enabled and kind == "pdf":
        img_count = await extract_and_index_images(
            pdf_bytes, doc_id, user_id, notebook_id, filename
        )
        print(f"[RAG] Multimedia retrieval: {img_count} image vectors added for '{filename}'")

    # ── 8. Query Pinecone for indexed vectors → single LLM call produces:
    #         • suggested_name  (parsed from first line: "NOTEBOOK_NAME: ...")
    #         • summary         (the rest of the response — clean HTML)
    #    generate_pdf_summary retries up to 4× (3 s apart) so Pinecone has time
    #    to make the freshly upserted vectors queryable.
    summary, suggested_name = await generate_pdf_summary(doc_id, user_id, filename)
    if summary:
        await pdf_docs_col.update_one(
            {"doc_id": doc_id, "notebook_id": notebook_id},
            {"$set": {"summary": summary, "suggested_name": suggested_name}},
        )
        print(f"[RAG] Summary saved to MongoDB for doc_id={doc_id}")

        # ── Persist the summary as an assistant chat message in the notebook ───────
        # This means the summary survives page refreshes: loadHistory() fetches
        # it back from MongoDB just like any other chat message.
        try:
            meta_line = (
                f'<p><strong>{filename}</strong> '
                f'&nbsp;<em style="font-size:0.8em;opacity:0.6">'
                f'{total_tokens:,} tokens · {actual_chunks} chunks indexed'
                f'</em></p><hr>'
            )
            summary_chat_msg = {
                "role":    "assistant",
                "content": meta_line + summary,
            }
            await notebooks_col.update_one(
                {"_id": ObjectId(notebook_id)},
                {
                    "$push": {"messages": summary_chat_msg},
                    "$set":  {"updated_at": datetime.now(timezone.utc)},
                },
            )
            print(f"[RAG] Summary message persisted to notebook {notebook_id}")
        except Exception as exc:
            print(f"[RAG] Warning: could not persist summary message to notebook: {exc}")
    else:
        print(f"[RAG] WARNING: summary empty for '{filename}' — notebook name will fall back to filename")

    print(f"[RAG] Suggested notebook name: '{suggested_name}'")

    return {
        "doc_id":           doc_id,
        "name":             filename,
        "total_tokens":     total_tokens,
        "chunk_count":      actual_chunks,
        "tokens_per_chunk": tokens_per_chunk,
        "selected":         True,
        "summary":          summary,        # returned to frontend for immediate display
        "suggested_name":   suggested_name, # parsed from same LLM response — no race condition
        "reused":           False,
        "source_type":      kind,
    }


# ── POST /upload-audio  &  POST /upload-url ────────────────────────────────────
# Audio files (mp3 …) are transcribed and websites are fetched + reduced to text;
# both then go through the same chunk → embed → Pinecone → summary pipeline as PDFs.
_AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".ogg", ".flac", ".webm", ".aac"}
_MAX_AUDIO_BYTES = 25 * 1024 * 1024
_MAX_PAGE_BYTES = 5 * 1024 * 1024


class _UrlBody(BaseModel):
    url: str


class _PageText(HTMLParser):
    """Collects the visible text and <title> of an HTML page."""
    _SKIP = {"script", "style", "noscript", "svg", "template", "iframe", "head"}
    _BLOCK = {"p", "div", "br", "li", "tr", "section", "article", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "blockquote"}

    def __init__(self):
        super().__init__()
        self.title = ""
        self._in_title = False
        self._skip_depth = 0
        self.parts: List[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self._in_title = True
        elif tag in self._SKIP and tag != "head":
            self._skip_depth += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        elif tag in self._SKIP and tag != "head":
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif self._skip_depth == 0 and data.strip():
            self.parts.append(data.strip() + " ")

    def text(self) -> str:
        import re
        t = "".join(self.parts)
        return re.sub(r"\n\s*\n+", "\n\n", re.sub(r"[ \t]+", " ", t)).strip()


def _assert_public_url(url: str) -> None:
    """Reject non-http(s) URLs and hosts that resolve to private/internal addresses (SSRF guard)."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(status_code=400, detail="Enter a valid http(s) website URL.")
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror:
        raise HTTPException(status_code=400, detail="Could not resolve that website address.")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            raise HTTPException(status_code=400, detail="That address is not allowed.")


async def _fetch_page(url: str) -> tuple:
    """Download a page (following up to 5 redirects, re-checking each hop) → (html, final_url)."""
    headers = {"User-Agent": "Mozilla/5.0 (compatible; MindpadBot/1.0)", "Accept": "text/html,application/xhtml+xml"}
    async with httpx.AsyncClient(timeout=20, follow_redirects=False) as http:
        for _ in range(6):
            await asyncio.to_thread(_assert_public_url, url)
            async with http.stream("GET", url, headers=headers) as resp:
                if resp.is_redirect:
                    url = urljoin(url, resp.headers.get("location", ""))
                    continue
                if resp.status_code >= 400:
                    raise HTTPException(status_code=422, detail=f"The website returned an error ({resp.status_code}).")
                ctype = resp.headers.get("content-type", "").lower()
                if ctype and "html" not in ctype and "text" not in ctype:
                    raise HTTPException(status_code=422, detail="That link is not a web page (use Upload for files).")
                body = b""
                async for chunk in resp.aiter_bytes():
                    body += chunk
                    if len(body) > _MAX_PAGE_BYTES:
                        break
                return body[:_MAX_PAGE_BYTES].decode(resp.encoding or "utf-8", errors="replace"), url
    raise HTTPException(status_code=422, detail="Too many redirects.")


@router.post("/upload-url")
async def upload_url(
    body: _UrlBody,
    authorization: Optional[str] = Header(None),
    x_notebook_id: Optional[str] = Header(None, alias="X-Notebook-Id"),
    x_accuracy: Optional[str] = Header(None, alias="X-Accuracy"),
):
    """Add a website as a source: fetch the page, extract its text, index it."""
    from chat import get_current_user
    user_id, _ = await get_current_user(authorization)
    if not x_notebook_id:
        raise HTTPException(status_code=400, detail="X-Notebook-Id header is required")

    url = body.url.strip()
    if "://" not in url:
        url = "https://" + url
    await asyncio.to_thread(_assert_public_url, url)

    # Scrape.do (handles JS-heavy / protected pages) when configured, else a direct fetch.
    text, final_url, title = "", url, ""
    if scrapedo.is_configured():
        text = await scrapedo.scrape_markdown(url, render=True)
        if text:
            for line in text.splitlines():
                if line.startswith("#"):
                    title = line.lstrip("# ").strip()[:80]
                    break
    if not text:
        try:
            html, final_url = await _fetch_page(url)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"Could not fetch that website: {exc}")
        parser = _PageText()
        parser.feed(html)
        text = parser.text()
        title = " ".join(parser.title.split())[:80]
    title = title or (urlparse(final_url).hostname or "Website")
    raw = text.encode("utf-8")

    async def _text() -> str:
        return text

    return await _ingest_document(
        user_id, x_notebook_id, title, raw, _text, kind="website", source_url=final_url,
        accuracy=parse_accuracy(x_accuracy),
    )


@router.post("/upload-audio")
async def upload_audio(
    file: UploadFile = File(...),
    authorization: Optional[str] = Header(None),
    x_notebook_id: Optional[str] = Header(None, alias="X-Notebook-Id"),
    x_accuracy: Optional[str] = Header(None, alias="X-Accuracy"),
):
    """Add an audio file (mp3 …) as a source: transcribe it, then index the transcript."""
    from chat import get_current_user
    user_id, _ = await get_current_user(authorization)
    if not x_notebook_id:
        raise HTTPException(status_code=400, detail="X-Notebook-Id header is required")

    filename = file.filename or "audio.mp3"
    if os.path.splitext(filename)[1].lower() not in _AUDIO_EXTS:
        raise HTTPException(status_code=415, detail="Unsupported audio type. Use mp3, wav, m4a, ogg, flac or aac.")
    audio = await file.read()
    if len(audio) > _MAX_AUDIO_BYTES:
        raise HTTPException(status_code=413, detail="Audio file is too large (max 25 MB).")

    async def _transcribe() -> str:
        try:
            return await transcribe_audio(audio, filename)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Transcription failed: {exc}")

    return await _ingest_document(user_id, x_notebook_id, filename, audio, _transcribe, kind="audio",
                                  accuracy=parse_accuracy(x_accuracy))


# ── Multimedia: extract images from PDF and index descriptions ──────────────────
async def extract_and_index_images(
    pdf_bytes: bytes,
    doc_id: str,
    user_id: str,
    notebook_id: str,
    filename: str,
) -> int:
    """
    Extract images from a PDF using PyMuPDF, describe each image with
    the LLM (OpenRouter vision), embed the descriptions, and upsert them
    into the same Pinecone namespace/doc_id as the text chunks.

    Returns the number of image description vectors added.
    """
    try:
        import fitz  # PyMuPDF
    except ImportError:
        print("[RAG] PyMuPDF not installed — skipping image extraction")
        return 0

    try:
        pdf_doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    except Exception as exc:
        print(f"[RAG] PyMuPDF could not open PDF: {exc}")
        return 0

    image_vectors: List[dict] = []
    seen_xrefs: set = set()
    img_global_idx = 0

    for page_index in range(len(pdf_doc)):
        page = pdf_doc[page_index]
        image_list = page.get_images(full=True)

        for img in image_list:
            xref = img[0]
            if xref in seen_xrefs:
                continue  # skip duplicate image references across pages
            seen_xrefs.add(xref)

            try:
                base_image = pdf_doc.extract_image(xref)
                image_bytes = base_image["image"]
                image_ext = base_image["ext"].lower()
                width = base_image.get("width", 0)
                height = base_image.get("height", 0)

                # Skip tiny images (icons / decorative elements)
                if width < 50 or height < 50:
                    continue

                # Build base64 data URL for the vision call
                b64 = base64.standard_b64encode(image_bytes).decode("utf-8")
                mime = "image/jpeg" if image_ext in ("jpg", "jpeg") else f"image/{image_ext}"

                resp = await llm_complete(
                    messages=[{
                        "role": "user",
                        "content": [
                            {
                                "type": "image_url",
                                "image_url": {"url": f"data:{mime};base64,{b64}"},
                            },
                            {
                                "type": "text",
                                "text": (
                                    "Describe this image in detail. Include: what type of visual "
                                    "it is (chart, table, diagram, photo, illustration, etc.), "
                                    "all visible text, data values, labels, axes, legends, and "
                                    "key insights also make sure if there is codes and algorithm be an OCR AI and extract all. Be thorough — this description will be used "
                                    "for semantic search retrieval."
                                ),
                            },
                        ],
                    }],
                    max_tokens=512,
                    temperature=0.2,
                )

                description = resp.choices[0].message.content.strip()
                if not description:
                    continue

                print(
                    f"[RAG] Image {img_global_idx + 1} (page {page_index + 1}, "
                    f"{width}×{height}px): {description[:80]}…"
                )

                # Embed description using the same model as text chunks
                embeddings = await embed_texts([description], "passage")
                if not embeddings or not embeddings[0]:
                    continue

                image_vectors.append({
                    "id": f"{doc_id}::img_{img_global_idx}",
                    "values": embeddings[0],
                    "metadata": {
                        "doc_id":      doc_id,
                        "notebook_id": notebook_id,
                        "user_id":     user_id,
                        "pdf_name":    filename,
                        "chunk_index": img_global_idx,
                        "chunk_type":  "image",
                        "page":        page_index + 1,
                        "text":        description[:2000],
                    },
                })
                img_global_idx += 1

                # brief pause between vision calls to be gentle on rate limits
                await asyncio.sleep(1)

            except Exception as exc:
                print(f"[RAG] Image description failed for xref={xref}: {exc}")
                continue

    pdf_doc.close()

    if not image_vectors:
        print(f"[RAG] No suitable images found in '{filename}'")
        return 0

    # Upsert image-description vectors into the same Pinecone namespace as text chunks
    try:
        index = await asyncio.to_thread(get_index)
        for batch_start in range(0, len(image_vectors), 100):
            await asyncio.to_thread(
                index.upsert,
                vectors=image_vectors[batch_start : batch_start + 100],
                namespace=user_id,
            )
        print(f"[RAG] Upserted {len(image_vectors)} image-description vectors → namespace='{user_id}'")
    except Exception as exc:
        print(f"[RAG] Image vector upsert failed: {exc}")
        return 0

    return len(image_vectors)


# ── GET /pdfs/{notebook_id} ────────────────────────────────────────────────────
@router.get("/pdfs/{notebook_id}")
async def list_pdfs(
    notebook_id: str,
    authorization: Optional[str] = Header(None),
):
    """Return all PDFs uploaded to the given notebook by the current user."""
    from chat import get_current_user
    user_id, _ = await get_current_user(authorization)

    cursor = pdf_docs_col.find(
        {"notebook_id": notebook_id, "user_id": user_id},
        {
            "_id": 0,
            "doc_id": 1, "name": 1, "size": 1,
            "total_tokens": 1, "chunk_count": 1,
            "tokens_per_chunk": 1, "uploaded_at": 1, "selected": 1,
            "source_type": 1, "source_url": 1,
        },
    ).sort("uploaded_at", -1)

    docs = await cursor.to_list(length=200)
    for d in docs:
        if d.get("uploaded_at"):
            d["uploaded_at"] = d["uploaded_at"].isoformat()

    return {"pdfs": docs}


# ── DELETE /pdfs/{doc_id} ──────────────────────────────────────────────────────
@router.delete("/pdfs/{doc_id}")
async def delete_pdf(
    doc_id: str,
    authorization: Optional[str] = Header(None),
    x_notebook_id: Optional[str] = Header(None, alias="X-Notebook-Id"),
):
    """
    Remove a PDF from a notebook.

    Strategy (dedup-safe):
      • Pinecone vectors are NEVER deleted — they stay in the user namespace
        so that an identical PDF uploaded to any future notebook can skip
        re-embedding entirely (zero Pinecone write-units reused).
      • Only the single pdf_docs MongoDB row for *this* notebook is removed.
      • The raw PDF file is deleted from Cloudflare R2 (storage cost, not compute).

    Only the owning user can delete.
    """
    from chat import get_current_user
    user_id, _ = await get_current_user(authorization)

    notebook_id = x_notebook_id or ""

    # Find the precise row for this user + notebook combination
    query: dict = {"doc_id": doc_id, "user_id": user_id}
    if notebook_id:
        query["notebook_id"] = notebook_id

    doc = await pdf_docs_col.find_one(query)
    if not doc:
        raise HTTPException(status_code=404, detail="PDF not found or access denied")

    pdf_url = doc.get("pdf_url", "")

    # ♻️  Pinecone vectors are intentionally preserved for deduplication reuse.
    #     If the same PDF is uploaded again (same sha-256 hash), the backend
    #     will find the still-existing vectors and skip all embedding work.
    print(
        f"[RAG] Removing MongoDB record for doc_id={doc_id} "
        f"notebook={notebook_id or 'any'} "
        f"(Pinecone vectors kept for dedup reuse)"
    )

    # Remove only this notebook's metadata row from MongoDB
    await pdf_docs_col.delete_one(query)

    # The file is shared by every notebook using this doc_id, so it is removed once and
    # sibling rows (other notebooks) stop pointing at it and stop counting toward usage.
    if pdf_url:
        await r2.delete_url(pdf_url)
        await pdf_docs_col.update_many(
            {"doc_id": doc_id, "user_id": user_id}, {"$set": {"pdf_url": ""}}
        )
    await refresh_storage_used(user_id)

    return {
        "status":           "deleted",
        "doc_id":           doc_id,
    }


# ── Notebook cascade cleanup (called from chat.py on notebook delete) ──────────
async def cleanup_notebook_pdfs(notebook_id: str, user_id: str) -> list:
    """
    Called when an entire notebook is deleted.  Handles three resources:

      Cloudflare R2     → the PDF files are deleted right here
                          (storage is billed per byte; always clean up)

      Pinecone vectors  → NEVER deleted — permanently preserved so that an
                          identical PDF uploaded to any future notebook can skip
                          re-embedding entirely (zero Pinecone write-units wasted).

      MongoDB pdf_docs  → rows that still have other notebook references are
                          deleted normally.  Rows that are the LAST reference for
                          a doc_id are converted into dedup anchors
                          (notebook_id="__dedup__") instead of being deleted, so
                          the pdf_hash → doc_id mapping survives for future uploads.

    Returns the list of PDF file URLs that were deleted from R2.
    """
    # 1. Fetch all PDF docs belonging to this notebook
    cursor = pdf_docs_col.find({"notebook_id": notebook_id, "user_id": user_id})
    notebook_pdfs = await cursor.to_list(length=500)

    if not notebook_pdfs:
        print(f"[RAG cleanup] No pdf_docs found for notebook {notebook_id}")
        return []

    file_urls: list = []
    anchor_ids: list = []  # _id's of rows to keep as dedup anchors
    removed_file_doc_ids: set = set()

    for doc in notebook_pdfs:
        doc_id = doc["doc_id"]
        file_url = doc.get("pdf_url", "")
        if file_url:
            file_urls.append(file_url)
            removed_file_doc_ids.add(doc_id)

        # Check if any OTHER notebook for this user still references this doc_id
        other_refs = await pdf_docs_col.count_documents({
            "user_id":     user_id,
            "doc_id":      doc_id,
            "notebook_id": {"$ne": notebook_id},
        })

        if other_refs == 0:
            # Last reference — promote this row to a dedup anchor so that
            # future uploads of the same PDF can still reuse existing vectors.
            # ♻️  Pinecone vectors are NEVER deleted.
            anchor_ids.append(doc["_id"])

    # 2. Convert last-reference rows into dedup anchors.
    #    Clear pdf_url because the stored file is about to be removed.
    if anchor_ids:
        await pdf_docs_col.update_many(
            {"_id": {"$in": anchor_ids}},
            {"$set": {
                "notebook_id":      "__dedup__",  # sentinel — won't match any real notebook query
                "pdf_url": "",           # file being deleted; URL no longer valid
                "dedup_anchor":     True,
            }},
        )
        print(
            f"[RAG cleanup] Converted {len(anchor_ids)} doc(s) to dedup anchors "
            f"(Pinecone vectors permanently preserved)"
        )

    # 2b. Every collected file is deleted from R2 below, so rows in other
    #     notebooks sharing those doc_ids no longer have a file to count.
    if removed_file_doc_ids:
        await pdf_docs_col.update_many(
            {"user_id": user_id, "doc_id": {"$in": list(removed_file_doc_ids)}},
            {"$set": {"pdf_url": ""}},
        )

    # 3. Delete all remaining rows for this notebook (anchor rows were already
    #    re-parented to '__dedup__' so they won't be matched here).
    result = await pdf_docs_col.delete_many({"notebook_id": notebook_id, "user_id": user_id})
    print(f"[RAG cleanup] Deleted {result.deleted_count} pdf_docs rows for notebook {notebook_id}")

    # 4. Delete the PDF files from R2 (one file per doc_id, however many notebooks used it)
    for url in dict.fromkeys(file_urls):
        await r2.delete_url(url)

    return file_urls


async def cleanup_user_all_data(user_id: str) -> None:
    """
    Called when a Clerk user is permanently deleted.
    Wipes ALL data for the user:
      • All pdf_docs rows (including dedup anchors)
      • Entire Pinecone namespace (all vectors)
    Notebooks and users_meta are deleted directly in chat.py before this is called.
    """
    # Delete all pdf_docs rows for this user (including dedup anchors)
    result = await pdf_docs_col.delete_many({"user_id": user_id})
    print(f"[RAG] Deleted {result.deleted_count} pdf_docs rows for user {user_id[:12]}…")

    # Delete entire Pinecone namespace for this user (PDF vectors)
    try:
        index = get_index()
        await asyncio.to_thread(index.delete, delete_all=True, namespace=user_id)
        print(f"[RAG] Deleted Pinecone PDF namespace for user {user_id[:12]}…")
    except Exception as e:
        print(f"[RAG] Pinecone PDF namespace delete failed for user {user_id[:12]}…: {e}")

    # Delete the deep-research namespace ({user_id}_dr) as well
    try:
        index = get_index()
        dr_namespace = f"{user_id}_dr"
        await asyncio.to_thread(index.delete, delete_all=True, namespace=dr_namespace)
        print(f"[RAG] Deleted Pinecone deep-research namespace for user {user_id[:12]}…")
    except Exception as e:
        print(f"[RAG] Pinecone DR namespace delete failed for user {user_id[:12]}…: {e}")
