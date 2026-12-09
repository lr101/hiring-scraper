"""Local multilingual embedding service and asynchronous search indexer."""
from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from typing import Literal
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import numpy as np
import onnxruntime as ort
from fastapi import FastAPI, HTTPException
from huggingface_hub import hf_hub_download
from pydantic import BaseModel, Field
from sqlalchemy import delete, exists, func, or_, select, tuple_, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.dialects.postgresql import insert
from tokenizers import Tokenizer

from hiring_scraper.app.database import SessionLocal, log_worker_failure
from hiring_scraper.semantic_matching import EMBED_MAX_CHARS, MODEL_ID, MODEL_KEY, MODEL_REVISION
from hiring_scraper.app.models import (
    Company, Job, SemanticSearchDocument, SemanticSearchIndexState,
    SemanticSearchRefresh, utcnow,
)


LOG = logging.getLogger(__name__)
DIMENSIONS = 384
INFERENCE_BATCH_SIZE = 4
MODEL_DIR = Path(os.getenv("SEMANTIC_MODEL_DIR", "/opt/models/multilingual-e5-small"))
INDEX_BATCH_SIZE = max(2, int(os.getenv("SEMANTIC_INDEX_BATCH_SIZE", "32")))
INDEX_POLL_SECONDS = max(1, float(os.getenv("SEMANTIC_INDEX_POLL_SECONDS", "2")))
QUEUE_LEASE_SECONDS = 15 * 60
# Backfill probes this many ids per query and at most this many windows per batch.
BACKFILL_WINDOW = max(100, int(os.getenv("SEMANTIC_BACKFILL_WINDOW", "5000")))
BACKFILL_MAX_WINDOWS = 40
# The 512-token E5 model reads roughly the first 2,000-2,500 characters.
# Tokenizing a 12k-character description only to truncate it wastes CPU.
JOB_TEXT_CHARS = 2_500
_backfill_cursor: dict[str, int] = {"company": 0, "job": 0}
# Entity types whose cursor was resumed from the database in this process.
_backfill_loaded: set[str] = set()
_embedder: LocalE5 | None = None
# Set on application shutdown so the indexer stops between batches.
_stop = threading.Event()


class EmbedRequest(BaseModel):
    text: str = Field(min_length=1, max_length=1000)


class EmbedBatchRequest(BaseModel):
    texts: list[str] = Field(min_length=1, max_length=32)
    kind: Literal['query', 'passage']


class LocalE5:
    """Small CPU ONNX runtime for the pinned multilingual E5 model."""

    def __init__(self) -> None:
        self.tokenizer = Tokenizer.from_file(str(self._model_file("tokenizer.json")))
        self._inference_lock = threading.Lock()
        self.tokenizer.enable_truncation(max_length=512)
        self.tokenizer.enable_padding(pad_id=1, pad_token="<pad>")
        options = ort.SessionOptions()
        options.intra_op_num_threads = max(1, int(os.getenv("SEMANTIC_EMBEDDING_THREADS", "2")))
        options.inter_op_num_threads = 1
        options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        self.session = ort.InferenceSession(
            str(self._model_file("onnx/model_O4.onnx")), sess_options=options,
            providers=["CPUExecutionProvider"],
        )
        self.input_names = {item.name for item in self.session.get_inputs()}

    @staticmethod
    def _model_file(filename: str) -> Path:
        local_file = MODEL_DIR / filename
        if local_file.is_file():
            return local_file
        return Path(hf_hub_download(
            repo_id=MODEL_ID, filename=filename, revision=MODEL_REVISION,
            cache_dir=os.getenv("HF_HOME", "/tmp/huggingface"),
        ))

    def encode(self, texts: list[str]) -> list[list[float]]:
        vectors = []
        for start in range(0, len(texts), INFERENCE_BATCH_SIZE):
            # Attention memory grows with batch size and the square of token
            # length. Bound native runs, including simultaneous HTTP/indexer
            # requests, and release the lock between batches for query access.
            with self._inference_lock:
                vectors.extend(self._encode_batch(texts[start:start + INFERENCE_BATCH_SIZE]))
        return vectors

    def _encode_batch(self, texts: list[str]) -> list[list[float]]:
        encodings = self.tokenizer.encode_batch(texts, add_special_tokens=True)
        width = max(len(item.ids) for item in encodings)
        token_ids = np.zeros((len(encodings), width), dtype=np.int64)
        masks = np.zeros((len(encodings), width), dtype=np.int64)
        for index, item in enumerate(encodings):
            length = len(item.ids)
            token_ids[index, :length] = item.ids
            masks[index, :length] = item.attention_mask
        inputs: dict[str, np.ndarray] = {}
        if "input_ids" in self.input_names:
            inputs["input_ids"] = token_ids
        if "attention_mask" in self.input_names:
            inputs["attention_mask"] = masks
        if "token_type_ids" in self.input_names:
            inputs["token_type_ids"] = np.zeros_like(token_ids)
        hidden = np.asarray(self.session.run(None, inputs)[0], dtype=np.float32)
        weighted = hidden * masks[:, :, None].astype(np.float32)
        pooled = weighted.sum(axis=1) / np.maximum(masks.sum(axis=1, keepdims=True), 1)
        norms = np.linalg.norm(pooled, axis=1, keepdims=True)
        normalized = pooled / np.maximum(norms, 1e-12)
        return normalized.tolist()


def _company_text(company: Company) -> str:
    values = [f"Company: {company.name}"]
    for label, value in (("industry", company.category), ("website", company.domain),
                         ("location", company.location_label), ("region", company.state)):
        if value:
            values.append(f"{label}: {value}")
    return "passage: " + ". ".join(values)


def _job_text(job: Job) -> str:
    """Passage text bounded to what the model reads.

    Short facts keep their place after the description; the description is cut
    so that the facts still fit within ``JOB_TEXT_CHARS``.
    """
    facts = []
    for label, value in (("location", job.location_text),
                         ("employment type", job.employment_type), ("schedule", job.schedule),
                         ("work arrangement", job.work_arrangement), ("department", job.department),
                         ("seniority", job.seniority)):
        if value:
            facts.append(f"{label}: {str(value)[:300]}")
    head = f"passage: Job title: {str(job.title or '')[:300]}"
    if job.description:
        budget = JOB_TEXT_CHARS - len(head) - sum(len(fact) + 2 for fact in facts) - len(". description: ")
        description = str(job.description)[:max(500, budget)]
        values = [head, f"description: {description}", *facts]
    else:
        values = [head, *facts]
    return ". ".join(values)[:JOB_TEXT_CHARS]


def _content_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _claim_refreshes() -> tuple[str, list[tuple[str, int]]] | None:
    token = str(uuid4())
    now = utcnow()
    with SessionLocal.begin() as session:
        rows = session.execute(select(
            SemanticSearchRefresh.entity_type, SemanticSearchRefresh.entity_id,
        ).where(or_(SemanticSearchRefresh.lease_until.is_(None),
                    SemanticSearchRefresh.lease_until <= now))
            .order_by(SemanticSearchRefresh.queued_at, SemanticSearchRefresh.entity_type,
                      SemanticSearchRefresh.entity_id)
            .with_for_update(skip_locked=True).limit(INDEX_BATCH_SIZE)).all()
        if not rows:
            return None
        keys = [(row[0], row[1]) for row in rows]
        # One statement leases the whole batch instead of one UPDATE per row.
        session.execute(update(SemanticSearchRefresh).where(
            tuple_(SemanticSearchRefresh.entity_type, SemanticSearchRefresh.entity_id).in_(keys),
        ).values(lease_token=token, lease_until=now + timedelta(seconds=QUEUE_LEASE_SECONDS))
            .execution_options(synchronize_session=False))
        return token, keys


def _delete_refreshes(session, rows: list[tuple[str, int]], token: str) -> None:
    """Remove this lease's queue rows in one statement."""
    if not rows:
        return
    session.execute(delete(SemanticSearchRefresh).where(
        tuple_(SemanticSearchRefresh.entity_type, SemanticSearchRefresh.entity_id).in_(list(rows)),
        SemanticSearchRefresh.lease_token == token,
    ).execution_options(synchronize_session=False))


def _resume_backfill_cursor(session, entity_type: str) -> None:
    """Resume the scan from the persisted cursor once per process.

    Without the runtime column (a database not yet upgraded) the scan keeps its
    in-memory cursor, which only costs a rescan after restarts.
    """
    if entity_type in _backfill_loaded:
        return
    _backfill_loaded.add(entity_type)
    try:
        with session.begin_nested():
            stored = session.scalar(select(SemanticSearchIndexState.backfill_cursor).where(
                SemanticSearchIndexState.entity_type == entity_type,
                SemanticSearchIndexState.model_revision == MODEL_KEY,
            ))
    except DBAPIError:
        LOG.warning("semantic backfill cursor is not persisted yet; resuming %s from memory", entity_type)
        return
    if stored:
        _backfill_cursor[entity_type] = max(_backfill_cursor[entity_type], int(stored))


def _persist_backfill_cursor(entity_type: str, cursor: int) -> None:
    now = utcnow()
    try:
        with SessionLocal.begin() as session:
            statement = insert(SemanticSearchIndexState).values(
                entity_type=entity_type, model_revision=MODEL_KEY,
                backfill_complete=False, updated_at=now, backfill_cursor=cursor,
            )
            session.execute(statement.on_conflict_do_update(
                index_elements=["entity_type", "model_revision"],
                set_={"backfill_cursor": cursor, "updated_at": now},
            ))
    except DBAPIError as error:
        # The cursor is an optimization; never fail an indexed batch over it.
        log_worker_failure(LOG, "Could not persist semantic backfill cursor", error)


def _backfill_complete(session, entity_type: str) -> bool:
    return bool(session.scalar(select(SemanticSearchIndexState.backfill_complete).where(
        SemanticSearchIndexState.entity_type == entity_type,
        SemanticSearchIndexState.model_revision == MODEL_KEY,
    )))


def _scan_backfill(session, entity_type: str, limit: int) -> tuple[list[int], int, bool]:
    """Find unindexed rows after the backfill cursor, one bounded id window at a time.

    Returns ``(ids, next_cursor, pass_finished)``. Each query only probes
    ``BACKFILL_WINDOW`` ids, so its cost no longer grows with the inventory.
    Inserts and edits after migration are queued by database triggers; this scan
    only covers rows that predate the current model revision.
    """
    model = Company if entity_type == "company" else Job
    cursor = _backfill_cursor[entity_type]
    max_id = int(session.scalar(select(func.max(model.id))) or 0)
    candidates = select(model.id).where(
        ~exists(select(1).where(
            SemanticSearchDocument.entity_type == entity_type,
            SemanticSearchDocument.entity_id == model.id,
            SemanticSearchDocument.model_revision == MODEL_KEY,
        )),
        ~exists(select(1).where(
            SemanticSearchRefresh.entity_type == entity_type,
            SemanticSearchRefresh.entity_id == model.id,
        )),
    )
    found: list[int] = []
    windows = 0
    while limit > len(found) and cursor < max_id and windows < BACKFILL_MAX_WINDOWS:
        upper = min(cursor + BACKFILL_WINDOW, max_id)
        batch = [int(value) for value in session.scalars(candidates.where(
            model.id > cursor, model.id <= upper,
        ).order_by(model.id).limit(limit - len(found)))]
        found.extend(batch)
        cursor = batch[-1] if len(found) >= limit else upper
        windows += 1
    return found, cursor, cursor >= max_id


def _find_unindexed() -> tuple[list[tuple[str, int]], dict[str, tuple[int, bool]]]:
    """Backfill both entity types in every batch instead of starving jobs.

    Entity types whose backfill is complete are skipped entirely. The returned
    cursors are committed only after the batch has been embedded and saved.
    """
    found: dict[str, list[int]] = {"company": [], "job": []}
    progress: dict[str, tuple[int, bool]] = {}
    with SessionLocal() as session:
        pending = [kind for kind in ("company", "job") if not _backfill_complete(session, kind)]
        for kind in pending:
            _resume_backfill_cursor(session, kind)
        budget = INDEX_BATCH_SIZE
        for index, kind in enumerate(pending):
            share = budget // (len(pending) - index)
            ids, cursor, finished = _scan_backfill(session, kind, share)
            found[kind], progress[kind] = ids, (cursor, finished)
            budget -= len(ids)
        # Give capacity unused by one type to the other in the same batch.
        for kind in pending:
            if budget <= 0:
                break
            if progress[kind][1]:
                continue
            saved = _backfill_cursor[kind]
            _backfill_cursor[kind] = progress[kind][0]
            try:
                ids, cursor, finished = _scan_backfill(session, kind, budget)
            finally:
                _backfill_cursor[kind] = saved
            found[kind].extend(ids)
            progress[kind] = (cursor, finished)
            budget -= len(ids)
    rows = [*(("company", value) for value in found["company"]),
            *(("job", value) for value in found["job"])]
    return rows, progress


def _commit_backfill_progress(rows: list[tuple[str, int]], progress: dict[str, tuple[int, bool]]) -> None:
    for kind, (cursor, finished) in progress.items():
        if cursor != _backfill_cursor[kind]:
            _persist_backfill_cursor(kind, cursor)
        _backfill_cursor[kind] = cursor
        if finished and not any(row[0] == kind for row in rows) and not _has_pending_refreshes(kind):
            _mark_backfill_complete(kind)
            LOG.info("semantic %s backfill complete for %s", kind, MODEL_KEY)


def _has_pending_refreshes(entity_type: str | None = None) -> bool:
    with SessionLocal() as session:
        statement = select(1)
        if entity_type is None:
            statement = statement.where(SemanticSearchRefresh.entity_type.in_(("company", "job")))
        else:
            statement = statement.where(SemanticSearchRefresh.entity_type == entity_type)
        return bool(session.scalar(select(exists(statement))))


def _mark_backfill_complete(entity_type: str) -> None:
    now = utcnow()
    with SessionLocal.begin() as session:
        statement = insert(SemanticSearchIndexState).values(
            entity_type=entity_type, model_revision=MODEL_KEY,
            backfill_complete=True, updated_at=now,
        )
        session.execute(statement.on_conflict_do_update(
            index_elements=["entity_type", "model_revision"],
            set_={"backfill_complete": True, "updated_at": now},
        ))


def _existing_document_versions(
    session,
    keys: list[tuple[str, int]],
) -> dict[tuple[str, int], tuple[str, str]]:
    if not keys:
        return {}
    rows = session.execute(
        select(
            SemanticSearchDocument.entity_type,
            SemanticSearchDocument.entity_id,
            SemanticSearchDocument.content_hash,
            SemanticSearchDocument.model_revision,
        ).where(tuple_(SemanticSearchDocument.entity_type, SemanticSearchDocument.entity_id).in_(keys))
    ).all()
    return {(row[0], int(row[1])): (row[2], row[3]) for row in rows}


def _source_payloads(
    session, rows: list[tuple[str, int]], *, lock: bool = False,
) -> dict[tuple[str, int], tuple[str, str]]:
    result: dict[tuple[str, int], tuple[str, str]] = {}
    for kind, model, passage in (("company", Company, _company_text), ("job", Job, _job_text)):
        ids = [entity_id for entity_type, entity_id in rows if entity_type == kind]
        if ids:
            statement = select(model).where(model.id.in_(ids))
            if lock:
                statement = statement.order_by(model.id).with_for_update(read=True, of=model)
            for entity in session.scalars(statement):
                value = passage(entity)
                result[(kind, entity.id)] = value, _content_hash(value)
    return result


def _save_vectors(rows: list[tuple[str, int]], token: str | None,
                  vectors: list[list[float]], payloads: dict[tuple[str, int], tuple[str, str]]) -> None:
    now = utcnow()
    embeddings = dict(zip(rows, vectors))
    for kind in ("company", "job"):
        # Publish one source type per transaction. Holding company and job row
        # locks together would compete with ingestion's employer resolution.
        keys = sorted(key for key in embeddings if key[0] == kind and key in payloads)
        if not keys:
            continue
        with SessionLocal.begin() as session:
            current_payloads = _source_payloads(session, keys, lock=True)
            existing = _existing_document_versions(session, keys)
            values = []
            for key, (_, digest) in current_payloads.items():
                # An edit during embedding has already queued the new source.
                if digest != payloads[key][1] or existing.get(key) == (digest, MODEL_KEY):
                    continue
                values.append({
                    "entity_type": key[0], "entity_id": key[1],
                    "content_hash": digest, "model_revision": MODEL_KEY,
                    "embedding": embeddings[key], "indexed_at": now,
                })
            if values:
                statement = insert(SemanticSearchDocument).values(values)
                session.execute(statement.on_conflict_do_update(
                    index_elements=["entity_type", "entity_id"],
                    set_={
                        "content_hash": statement.excluded.content_hash,
                        "model_revision": statement.excluded.model_revision,
                        "embedding": statement.excluded.embedding,
                        "indexed_at": statement.excluded.indexed_at,
                    },
                ))
                if kind == "job":
                    from hiring_scraper.app.models import JobAnalysisQueue
                    changed_jobs = [value["entity_id"] for value in values]
                    session.execute(
                        update(JobAnalysisQueue)
                        .where(JobAnalysisQueue.job_id.in_(changed_jobs), JobAnalysisQueue.profile_set_hash.is_not(None))
                        .values(similarity=None, raw_similarity=None, profile_set_hash=None)
                    )
            if token:
                _delete_refreshes(session, keys, token)


def process_index_batch() -> bool:
    claimed = _claim_refreshes()
    token: str | None = None
    progress: dict[str, tuple[int, bool]] = {}
    if claimed:
        token, rows = claimed
    else:
        rows, progress = _find_unindexed()
        if not rows:
            _commit_backfill_progress(rows, progress)
            return any(not finished for _cursor, finished in progress.values())
    with SessionLocal() as session:
        payloads = _source_payloads(session, rows)
    if not payloads:
        if progress:
            _commit_backfill_progress(rows, progress)
        if token:
            with SessionLocal.begin() as session:
                _delete_refreshes(session, rows, token)
        return True
    candidates = [(entity_type, entity_id) for entity_type, entity_id in rows
                  if (entity_type, entity_id) in payloads]
    with SessionLocal() as session:
        existing = _existing_document_versions(session, candidates)
    unchanged = [
        key for key in candidates
        if existing.get(key) == (payloads[key][1], MODEL_KEY)
    ]
    unchanged_set = set(unchanged)
    work = [key for key in candidates if key not in unchanged_set]
    skip_refreshes = [item for item in rows if item not in payloads or item in unchanged_set]
    if token and skip_refreshes:
        with SessionLocal.begin() as session:
            _delete_refreshes(session, skip_refreshes, token)
    if not work:
        if progress:
            _commit_backfill_progress(rows, progress)
        return True
    embedder = _embedder
    if embedder is None:
        raise RuntimeError("Local embedding model is not ready")
    vectors = embedder.encode([payloads[key][0] for key in work])
    _save_vectors(work, token, vectors, payloads)
    if progress:
        _commit_backfill_progress(rows, progress)
    LOG.info("indexed %s semantic documents", len(work))
    return True


def _index_loop(stop: threading.Event | None = None) -> None:
    """Index until ``stop`` is set; each batch commits atomically, so stopping
    between batches never leaves a half-saved batch (leases expire otherwise)."""
    stop = stop or _stop
    while not stop.is_set():
        try:
            if not process_index_batch():
                stop.wait(INDEX_POLL_SECONDS)
        except Exception as error:
            log_worker_failure(LOG, "Semantic search indexing batch failed", error)
            stop.wait(INDEX_POLL_SECONDS)


app = FastAPI(title="Local semantic search embedding worker")


@app.on_event("startup")
def start_model_and_indexer() -> None:
    def load_and_index() -> None:
        global _embedder
        while _embedder is None and not _stop.is_set():
            try:
                _embedder = LocalE5()
                LOG.info("loaded %s for CPU semantic search", MODEL_KEY)
            except Exception:
                LOG.exception("Could not load local multilingual embedding model")
                _stop.wait(30)
        if _stop.is_set():
            return
        threading.Thread(target=_index_loop, name="semantic-indexer", daemon=True).start()

    threading.Thread(target=load_and_index, name="semantic-model-loader", daemon=True).start()


@app.on_event("shutdown")
def stop_indexer() -> None:
    # Uvicorn turns SIGTERM/SIGINT into this event; the indexer finishes its
    # current batch transaction and exits instead of being killed mid-write.
    _stop.set()


@app.get("/health/ready")
def ready() -> dict[str, str]:
    if _embedder is None:
        raise HTTPException(status_code=503, detail="Local embedding model is loading")
    return {"status": "ready", "model": MODEL_KEY}


@app.post("/embed")
def embed(request: EmbedRequest) -> dict[str, list[float]]:
    embedder = _embedder
    if embedder is None:
        raise HTTPException(status_code=503, detail="Local embedding model is loading")
    vector = embedder.encode(["query: " + request.text.strip()])[0]
    return {"embedding": vector}


@app.post('/embed/batch')
def embed_batch(request: EmbedBatchRequest):
    if _embedder is None:
        raise HTTPException(status_code=503, detail='Local embedding model is loading')
    if any(not text.strip() or len(text) > EMBED_MAX_CHARS for text in request.texts):
        raise HTTPException(status_code=422,
                            detail=f'Sections must contain between 1 and {EMBED_MAX_CHARS} characters')
    return {'model': MODEL_KEY, 'embeddings': _embedder.encode([
        request.kind + ': ' + text.strip() for text in request.texts])}


def main() -> None:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    import uvicorn
    uvicorn.run(app, host=os.getenv("SEMANTIC_EMBEDDING_HOST", "127.0.0.1"), port=int(os.getenv("SEMANTIC_EMBEDDING_PORT", "8001")),
                log_level=os.getenv("LOG_LEVEL", "info").lower())


if __name__ == "__main__":
    main()
