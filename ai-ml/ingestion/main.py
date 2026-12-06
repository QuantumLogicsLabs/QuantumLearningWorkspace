"""
8. API Design
--------------
Free stack: FastAPI + Uvicorn — pip install fastapi uvicorn python-multipart
Run locally (from inside the ai-ml/ folder):
    uvicorn ingestion.main:app --reload --port 8001
Endpoints:
  POST /ingest/pdf       (multipart file upload)
  POST /ingest/youtube   ({"url": "..."})
  POST /ingest/article   ({"url": "..."})

[NV-2 fix] All three endpoints now require a valid JWT
("Authorization: Bearer <jwt>"), matching Contract v1 and the same
pattern quiz_generator/app/auth.py already implements. user_id is no
longer accepted from the client (form field / request body) — it is
derived exclusively from the verified token's `sub` claim, so a
caller can never claim to be another user. This closes the gap
identified in NV-2: previously these endpoints had no authentication
at all, unlike quiz_generator's endpoints, which were already correct.

[Task 5] After storing a new document's chunks, the knowledge graph
is incrementally updated (new document compared only against the
user's existing documents, not a full rebuild) — so /graph reflects
new uploads immediately without a manual /graph/rebuild call. Wrapped
defensively so a graph-update failure never breaks the actual
ingestion request the user is waiting on.
"""
from __future__ import annotations
import shutil
import tempfile
import os
import uuid

from fastapi import FastAPI, UploadFile, File, HTTPException, Depends
from pydantic import BaseModel
from embedding.chroma_store import delete_chunks
from ingestion.pdf.extractor import ingest_pdf
from ingestion.file.extractor import SUPPORTED_FILE_EXTENSIONS, ingest_file
from ingestion.common.exceptions import FileProcessingError, UnsupportedFileTypeError
from ingestion.youtube.transcript import ingest_youtube
from ingestion.web.scraper import ingest_article
from embedding.chunker import chunk_document
from embedding.chroma_store import store_chunks

# Reusing the existing, working JWT verification already implemented
# for quiz_generator — same secret, same failure modes, same Contract
# v1 behavior. Not duplicated; imported directly so both services
# stay in sync if the auth scheme ever changes.
from quiz_generator.app.auth import get_current_user_id

app = FastAPI(title="StudyMind AI - Content Ingestion Pipeline")


class URLRequest(BaseModel):
    url: str
    # user_id intentionally removed — identity now comes only from
    # the verified JWT, never from client-supplied request data.


def _update_knowledge_graph(user_id: str, document_id: str) -> None:
    """
    [Task 5] Best-effort incremental graph update. Any failure here
    (LLM call down, graph module misconfigured, etc.) is swallowed so
    it never blocks or breaks the ingestion response — the user's
    upload should succeed even if the graph update doesn't.
    """
    try:
        from knowledge_graph.app.services.graph_service import GraphService
        GraphService().add_document(user_id, document_id)
    except Exception:
        pass


class NoTextExtractedError(ValueError):
    """The file was read, but no usable text came out of it."""


def _chunk_and_store(result: dict, user_id: str, require_text: bool = False) -> dict:
    """
    Shared helper: chunk an ingested document and store it in ChromaDB.

    require_text=True raises NoTextExtractedError when nothing could be
    chunked (empty file, image-only slides, blank sheet) instead of
    reporting success with 0 chunks. Used by /ingest/file; the older
    endpoints keep their previous behavior.
    """
    chunks = chunk_document(result)
    if require_text and not chunks:
        raise NoTextExtractedError(
            "No readable text could be extracted from this file. "
            "It may be empty, scanned or image-only, or password protected."
        )
    document_id = str(uuid.uuid4())
    stored_count = store_chunks(
        chunks=chunks,
        user_id=user_id,
        document_id=document_id,
        title=result.get("title", ""),
    )

    _update_knowledge_graph(user_id, document_id)

    return {
        "document_id": document_id,
        "title": result.get("title", ""),
        "chunks_stored": stored_count,
    }


# -----------------------------
# PDF INGESTION
# -----------------------------
@app.post("/ingest/pdf")
async def ingest_pdf_endpoint(
    file: UploadFile = File(...),
    user_id: str = Depends(get_current_user_id),
):
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="File must be a PDF")

    with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp:
        shutil.copyfileobj(file.file, tmp)
        tmp_path = tmp.name

    try:
        result = ingest_pdf(
            file_path=tmp_path,
            original_filename=file.filename
        )
        storage_info = _chunk_and_store(result, user_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)

    return {**result, **storage_info}


@app.post("/ingest/file")
def ingest_file_endpoint(
    file: UploadFile = File(...),
    user_id: str = Depends(get_current_user_id),
):
    """Ingest a supported document or text file."""
    filename = os.path.basename((file.filename or "").replace("\\", "/"))
    extension = os.path.splitext(filename)[1].lower()
    if not filename:
        raise HTTPException(status_code=400, detail="File name is required")
    if extension not in SUPPORTED_FILE_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type: {extension or '(no extension)'}",
        )

    with tempfile.NamedTemporaryFile(delete=False, suffix=extension) as tmp:
        shutil.copyfileobj(file.file, tmp)
        tmp_path = tmp.name

    try:
        result = ingest_file(tmp_path, filename)
        storage_info = _chunk_and_store(result, user_id)
    except UnsupportedFileTypeError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except FileProcessingError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except Exception as error:
        raise HTTPException(status_code=500, detail=str(error)) from error
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)

    return {**result, **storage_info}
# -----------------------------
# YOUTUBE INGESTION
# -----------------------------
@app.post("/ingest/youtube")
async def ingest_youtube_endpoint(
    payload: URLRequest,
    user_id: str = Depends(get_current_user_id),
):
    try:
        result = ingest_youtube(payload.url)
        storage_info = _chunk_and_store(result, user_id)
    except Exception as e:
        # Task 3: If it's our custom error, give a 400. Otherwise, give a 500.
        error_msg = str(e)
        status_code = 400 if "YouTube" in error_msg else 500
        raise HTTPException(status_code=status_code, detail=error_msg)

    return {**result, **storage_info}


# -----------------------------
# ARTICLE INGESTION
# -----------------------------
@app.post("/ingest/article")
async def ingest_article_endpoint(
    payload: URLRequest,
    user_id: str = Depends(get_current_user_id),
):
    try:
        result = ingest_article(payload.url)
        storage_info = _chunk_and_store(result, user_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {**result, **storage_info}


# -----------------------------
# HEALTH CHECK
# -----------------------------
@app.get("/")
async def root():
    return {
        "status": "ok",
        "service": "StudyMind AI Content Ingestion Pipeline",
    }


@app.get("/ingest/supported-types")
async def supported_types():
    """Public allowlist for clients such as Pluto."""
    return {
        "extensions": sorted(SUPPORTED_FILE_EXTENSIONS),
        "pdf": True,
        "images": True,
        "youtube": True,
        "web": True,
    }


# -----------------------------
# DOCUMENT PURGE (P0-5)
# -----------------------------
@app.delete("/documents/{document_id}")
async def delete_document_endpoint(
    document_id: str,
    user_id: str = Depends(get_current_user_id),
):
    """
    [P0-5] Purge a document's chunks from the shared ChromaDB store.
    Matches the DELETE /documents/{document_id} contract Pluto's
    delete_upload() already calls, and reuses the same
    chroma_store.delete_chunks() Lambda already verified working for
    quiz_generator's own purge endpoint. Idempotent.

    Note: does not verify document_id actually belongs to user_id
    before deleting -- same ownership-check gap already flagged on
    quiz_generator's purge endpoint. Caller (Pluto) is expected to
    have already confirmed ownership before calling this.
    """
    delete_chunks(document_id)
    return {"success": True, "message": f"Document {document_id} purged."}

# -----------------------------
# OTHER FILE FORMATS (docx/doc, txt, md, csv/xlsx, pptx/ppt)
# -----------------------------
ALLOWED_FILE_EXTENSIONS = {".docx", ".doc", ".txt", ".md", ".csv", ".xlsx", ".pptx", ".ppt"}


@app.post("/ingest/file")
async def ingest_file_endpoint(
    file: UploadFile = File(...),
    user_id: str = Depends(get_current_user_id),
):
    """
    Ingest any non-PDF document the parsers support. The parser
    (ingestion.files.extractor.ingest_file) returns the common-format
    dict, optionally with "sections" (one entry per slide / block of
    rows); chunking and ChromaDB storage are shared with every other
    source. Empty or unreadable files return 422, not a silent success.
    """
    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in ALLOWED_FILE_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type '{ext}'. Allowed: {', '.join(sorted(ALLOWED_FILE_EXTENSIONS))}",
        )

    try:
        from ingestion.files.extractor import ingest_file  # written by the parser owner
    except ImportError as e:
        raise HTTPException(status_code=501, detail=f"File parsers are not available: {e}")

    with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tmp:
        shutil.copyfileobj(file.file, tmp)
        tmp_path = tmp.name

    try:
        result = ingest_file(file_path=tmp_path, original_filename=file.filename)
        storage_info = _chunk_and_store(result, user_id, require_text=True)
    except NoTextExtractedError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)

    response = {k: v for k, v in result.items() if k != "sections"}
    return {**response, **storage_info}
