"""Published case retrieval with isolated vector indexes and explicit degradation."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import select

from app.core.config import settings
from app.models.collaboration import KnowledgeCase
from app.models.user_config import UserConfig


def terms(text):
    output = set(re.findall(r"[a-z0-9_./-]+", text.casefold()))
    for word in re.findall(r"[\u4e00-\u9fff]+", text):
        output.update(word[i:i+2] for i in range(max(1, len(word)-1)))
    return output


async def search_cases(scope, query, limit=8):
    async with scope.store.sessions() as db:
        cases = (await db.execute(select(KnowledgeCase).where(KnowledgeCase.owner_id == scope.user_id,
            KnowledgeCase.status == "published").order_by(KnowledgeCase.updated_at.desc()).limit(500))).scalars().all()
        config = (await db.execute(select(UserConfig).where(UserConfig.user_id == scope.user_id))).scalar_one_or_none()
        embedding_config = (json.loads(config.other_config or "{}").get("embedding_config") or {}) if config else {}
    if not cases:
        return {"cases": [], "retrieval_mode": "keyword", "degraded_reason": "no_published_cases"}
    words = terms(query)
    scores = {}
    for case in cases:
        title = (case.title+json.dumps(case.attributes, ensure_ascii=False)).casefold()
        body = case.content.casefold()
        scores[case.id] = sum(4 * (word in title) + (word in body) for word in words)
    lexical = sorted([case.id for case in cases if scores[case.id] > 0 or not words], key=lambda value: scores[value], reverse=True)
    vector = []
    mode, reason = "keyword", "embedding_not_configured"
    if embedding_config.get("model") and (embedding_config.get("api_key") or embedding_config.get("provider") == "ollama"):
        try:
            vector = await asyncio.wait_for(_vector_search(scope, query, cases, embedding_config), timeout=30)
            mode, reason = "hybrid", None
        except Exception as exc:
            reason = "vector_unavailable:" + type(exc).__name__
    ranks = {}
    for ranking in (lexical, vector):
        for rank, case_id in enumerate(ranking):
            ranks[case_id] = ranks.get(case_id, 0) + 1/(60+rank+1)
    by_id = {case.id: case for case in cases}
    chosen = sorted(ranks, key=ranks.get, reverse=True)[:min(limit, 8)]
    return {"cases": [{"id": key, "version": by_id[key].version, "title": by_id[key].title,
                       "content": by_id[key].content[:12000], "attributes": by_id[key].attributes,
                       "score": ranks[key]} for key in chosen],
            "retrieval_mode": mode, "degraded_reason": reason}


async def _thread_call(function, *args, **kwargs):
    # Wait for a database/index thread to exit before releasing its cross-process lock.
    pending = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError:
        await pending
        raise


async def _vector_search(scope, query, cases, config):
    import portalocker
    import chromadb
    from app.core.encryption import decrypt_sensitive_data
    from app.services.rag.embeddings import EmbeddingService
    from app.services.llm.usage_recorder import start_usage, finish_usage

    embedding = EmbeddingService(provider=config.get("provider"), model=config["model"],
        api_key=decrypt_sensitive_data(config.get("api_key") or ""), base_url=config.get("base_url"),
        dimension=config.get("dimensions"))
    signature = hashlib.sha256(json.dumps({k:config.get(k) for k in ("provider", "model", "base_url", "dimensions")},
                                         sort_keys=True).encode()).hexdigest()[:24]
    owner = hashlib.sha256(scope.user_id.encode()).hexdigest()[:24]
    folder = Path(settings.UPLOAD_DIR).resolve()/"knowledge_indexes"/owner
    folder.mkdir(parents=True, exist_ok=True)
    lock = portalocker.Lock(str(folder/"index.lock"), timeout=10)
    # A cancelled to_thread acquisition must not leave an unowned lock behind.
    acquired = asyncio.create_task(asyncio.to_thread(lock.acquire))
    try:
        await asyncio.shield(acquired)
    except BaseException:
        try:
            await acquired
        finally:
            await asyncio.to_thread(lock.release)
        raise
    try:
        client = await _thread_call(chromadb.PersistentClient, path=str(folder/"chroma"))
        collection = await _thread_call(client.get_or_create_collection, name="cases-"+signature,
                                             metadata={"hnsw:space": "cosine"})

        async def embed(texts):
            payload = await start_usage(SimpleNamespace(provider=embedding.provider, model=embedding.model),
                task_id=scope.task_id, user_id=scope.user_id, agent_type="knowledge_embedding")
            try:
                results = await embedding._provider.embed_texts(texts)
                if len(results) != len(texts): raise ValueError("Incomplete embedding batch")
                tokens = sum(int(item.tokens_used or 0) for item in results)
                # Some existing embedding adapters apportion the batch total per
                # item. Mark multi-document batches estimated to avoid overstating precision.
                usage = {"prompt_tokens": tokens, "completion_tokens": 0, "total_tokens": tokens} if tokens else None
                await finish_usage(payload, usage, status="completed", estimated=len(texts)>1)
                return [item.embedding for item in results]
            except BaseException as exc:
                await finish_usage(payload, None, status="interrupted" if isinstance(exc, asyncio.CancelledError) else "error")
                raise

        documents, ids, metadata = [], [], []
        current = {case.id:case.version for case in cases}
        for case in cases:
            text = case.title+"\n"+json.dumps(case.attributes, ensure_ascii=False)+"\n"+case.content
            for offset in range(0, len(text), 1600):
                identifier = f"{case.id}:{case.version}:{offset}"
                documents.append(text[offset:offset+2000]); ids.append(identifier)
                metadata.append({"case_id":case.id, "version":case.version})
        for start in range(0, len(ids), 16):
            batch_ids = ids[start:start+16]
            existing = await _thread_call(collection.get, ids=batch_ids, include=[])
            present = set(existing.get("ids") or [])
            missing = [index for index in range(start, min(start+16, len(ids))) if ids[index] not in present]
            if not missing: continue
            vectors = await embed([documents[index] for index in missing])
            await _thread_call(collection.upsert, ids=[ids[index] for index in missing], embeddings=vectors,
                documents=[documents[index] for index in missing], metadatas=[metadata[index] for index in missing])
        vector = (await embed([query]))[0]
        count = await _thread_call(collection.count)
        result = await _thread_call(collection.query, query_embeddings=[vector], n_results=min(count, 40),
            include=["metadatas", "distances"])
        output = []
        for item in (result.get("metadatas") or [[]])[0]:
            if current.get(item.get("case_id")) == item.get("version") and item["case_id"] not in output:
                output.append(item["case_id"])
        return output
    finally:
        await asyncio.to_thread(lock.release)
