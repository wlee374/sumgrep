# src/sumgrep/indexer.py
"""Phase 3 — the incremental index driver.

For each function in the repo:
  fingerprint unchanged, lines unchanged  -> nothing
  fingerprint unchanged, lines moved      -> cheap payload update (no LLM, no embed)
  fingerprint new/changed                 -> summarize (cache) + embed x2 + upsert
Functions no longer present               -> delete their points
Then a meta point records the indexed commit, the repo's git remote and the
embedding model.

Docs (index_docs) go the same way without the LLM: each piece of a Markdown
file is embedded as written into the `code` vector only, as kind "doc".
"""
from __future__ import annotations

import re
import subprocess
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from qdrant_client import QdrantClient, models

from .chunker import Chunk, chunk_repo
from .docs import DOC_EXTS, chunk_docs, embed_text
from .embedder import Embedder
from .summarizer import Summarizer, SummaryCache, cache_key, summarize_chunks

NAMESPACE = uuid.UUID("6ba7b810-9dad-11d1-80b4-00c04fd430c8")   # never change
UPSERT_BATCH = 64


def point_id(repo: str, path: str, symbol: str) -> str:
    return str(uuid.uuid5(NAMESPACE, f"{repo}:{path}:{symbol}"))


def meta_id(repo: str) -> str:
    return str(uuid.uuid5(NAMESPACE, f"meta:{repo}"))


def git_head(repo_path: Path) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo_path), "rev-parse", "HEAD"], text=True).strip()


def git_dirty_count(repo_path: Path) -> int:
    out = subprocess.check_output(
        ["git", "-C", str(repo_path), "status", "--porcelain"], text=True)
    return sum(1 for line in out.splitlines() if line.strip())


def git_remote(repo_path: Path) -> str:
    """origin's address via normalize_remote; "" if the repo has no origin."""
    try:
        url = subprocess.check_output(
            ["git", "-C", str(repo_path), "remote", "get-url", "origin"],
            text=True, stderr=subprocess.DEVNULL)
    except (subprocess.CalledProcessError, OSError):
        return ""
    return normalize_remote(url)


_SCP_REMOTE = re.compile(r"^(?:[^@/\\]+@)?([^/:\\]{2,}):(?!//)([^\\]+)$")   # git@host:org/repo


def normalize_remote(url: str) -> str:
    """A git remote as host/path, the same for every clone however it was made:
    https://user:token@Host/Org/Repo.git, ssh://git@host:22/org/repo and
    git@host:org/repo.git all give host/org/repo. User names, passwords and
    tokens are dropped, never stored. "" when `url` is not a remote (a repo
    name, a local path, file://)."""
    u = url.strip()
    if "://" in u:
        scheme, rest = u.split("://", 1)
        if scheme.lower() == "file":
            return ""
        hostpart, _, path = rest.partition("/")
        host = hostpart.rsplit("@", 1)[-1].split(":")[0]        # drop user@ and :port
    elif m := _SCP_REMOTE.match(u):                             # a drive letter (C:\) is too short
        host, path = m.groups()
    else:
        return ""
    path = path.strip("/").removesuffix(".git").strip("/")
    return f"{host}/{path}".lower() if host and path else ""


# ---------------------------------------------------------------- collection

def ensure_collection(client: QdrantClient, name: str, dims: int,
                      embed_model: str, recreate: bool = False) -> None:
    if recreate and client.collection_exists(name):
        client.delete_collection(name)
    if not client.collection_exists(name):
        client.create_collection(
            name,
            vectors_config={
                "code":    models.VectorParams(size=dims, distance=models.Distance.COSINE),
                "summary": models.VectorParams(size=dims, distance=models.Distance.COSINE),
            },
        )
        client.create_payload_index(name, "repo", models.PayloadSchemaType.KEYWORD)
        client.create_payload_index(name, "kind", models.PayloadSchemaType.KEYWORD)
        return
    # existing collection: the embedding model is married to it — verify
    info = client.get_collection(name)
    have = info.config.params.vectors["code"].size
    if have != dims:
        raise RuntimeError(
            f"collection {name!r} has {have}-dim vectors but {embed_model} "
            f"produces {dims}. Changing embedding models requires "
            f"`sumgrep index --recreate` (full re-embed).")


def read_meta(client: QdrantClient, name: str, repo: str) -> dict | None:
    if not client.collection_exists(name):
        return None
    pts = client.retrieve(name, ids=[meta_id(repo)], with_payload=True,
                          with_vectors=False)
    return pts[0].payload if pts else None


def list_meta(client: QdrantClient, name: str) -> list[dict]:
    """Meta payloads of every indexed repo."""
    if not client.collection_exists(name):
        return []
    flt = models.Filter(must=[
        models.FieldCondition(key="kind", match=models.MatchValue(value="meta"))])
    out: list[dict] = []
    offset = None
    while True:
        pts, offset = client.scroll(name, scroll_filter=flt, limit=100,
                                    offset=offset, with_payload=True,
                                    with_vectors=False)
        out.extend(p.payload for p in pts)
        if offset is None:
            return out


def _write_meta(client: QdrantClient, name: str, repo: str, dims: int,
                payload: dict) -> None:
    """Set `payload` on the repo's meta point, keeping what is already there:
    a code run and a docs run each write their own part."""
    unit = [1.0] + [0.0] * (dims - 1)          # valid unit vector, never matched
    blank = {"git_commit": "", "indexed_at": "", "chunk_count": 0, "summarize_model": ""}
    old = read_meta(client, name, repo) or {}
    client.upsert(name, points=[models.PointStruct(
        id=meta_id(repo), vector={"code": unit, "summary": unit},
        payload={**blank, **old, "kind": "meta", "repo": repo, **payload})])


def _existing(client: QdrantClient, name: str, repo: str,
              docs: bool = False) -> dict[str, dict]:
    """{point_id: {code_hash, start_line, end_line}} for this repo's functions,
    or with `docs` for its doc pieces (those also carry doc_date)."""
    out: dict[str, dict] = {}
    kind = (models.MatchValue(value="doc") if docs
            else models.MatchExcept(**{"except": ["meta", "doc"]}))
    flt = models.Filter(must=[
        models.FieldCondition(key="repo", match=models.MatchValue(value=repo)),
        models.FieldCondition(key="kind", match=kind),
    ])
    offset = None
    while True:
        pts, offset = client.scroll(
            name, scroll_filter=flt, limit=1000, offset=offset,
            with_payload=["code_hash", "start_line", "end_line", "doc_date"],
            with_vectors=False)
        for p in pts:
            out[str(p.id)] = p.payload
        if offset is None:
            break
    return out


# ---------------------------------------------------------------- driver

@dataclass
class IndexStats:
    chunks: int = 0
    unchanged: int = 0
    lines_refreshed: int = 0
    upserted: int = 0          # new or changed functions embedded
    deleted: int = 0
    summarized: int = 0        # actual LLM calls
    failed: int = 0
    errors: list[str] = field(default_factory=list)


def needs_summary(
    repo_path: Path,
    excludes: tuple[str, ...],
    client: QdrantClient,
    collection: str,
    cache: SummaryCache,
    key: str,
    recreate: bool = False,
) -> list[Chunk]:
    """The functions index_repo would send to the LLM now: new or changed since
    the last run (all of them with `recreate`) and without a cached summary."""
    repo = repo_path.resolve().name
    chunks, _ = chunk_repo(repo_path, excludes)
    existing = {} if recreate else _existing(client, collection, repo)
    return [c for c in chunks
            if existing.get(point_id(repo, c.path, c.symbol), {}).get("code_hash") != c.code_hash
            and cache.get(c.code_hash, key) is None]


def index_repo(
    repo_path: Path,
    excludes: tuple[str, ...],
    client: QdrantClient,
    collection: str,
    embedder: Embedder,
    summarizer: Summarizer,
    cache: SummaryCache,
    concurrency: int,
    log: Callable[[str], None] = lambda s: None,
    recreate: bool = False,
    cached_only: bool = False,
) -> IndexStats:
    """`cached_only`: make no LLM calls. A function without a cached summary
    counts as failed and is left for the next run (`--batch`)."""
    st = IndexStats()
    repo_path = repo_path.resolve()
    repo = repo_path.name
    commit = git_head(repo_path)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    dims = embedder.probe_dims()
    ensure_collection(client, collection, dims, embedder.model, recreate)

    chunks, skipped = chunk_repo(repo_path, excludes)
    st.chunks = len(chunks)
    log(f"{len(chunks)} chunks · HEAD {commit[:10]}")
    existing = _existing(client, collection, repo)

    # ---- classify
    todo: list[Chunk] = []
    refresh: list[tuple[str, Chunk]] = []
    current_ids: set[str] = set()
    for c in chunks:
        pid = point_id(repo, c.path, c.symbol)
        current_ids.add(pid)
        old = existing.get(pid)
        if old is None or old.get("code_hash") != c.code_hash:
            todo.append(c)
        elif (old.get("start_line"), old.get("end_line")) != (c.start_line, c.end_line):
            refresh.append((pid, c))
        else:
            st.unchanged += 1
    log(f"unchanged {st.unchanged} · moved {len(refresh)} · new/changed {len(todo)}"
        f" · to delete {len(existing) - len(current_ids & set(existing))}")

    # ---- embed + upsert helper
    def flush(ready: list[Chunk], summaries: dict[str, str]) -> None:
        for i in range(0, len(ready), UPSERT_BATCH):
            batch = ready[i:i + UPSERT_BATCH]
            code_vecs = embedder.embed([c.code for c in batch])
            sum_vecs = embedder.embed([summaries[c.chunk_id] for c in batch])
            client.upsert(collection, points=[
                models.PointStruct(
                    id=point_id(repo, c.path, c.symbol),
                    vector={"code": cv, "summary": sv},
                    payload={
                        "repo": repo, "path": c.path, "symbol": c.symbol,
                        "kind": c.kind, "language": c.language,
                        "start_line": c.start_line, "end_line": c.end_line,
                        "summary": summaries[c.chunk_id],
                        "code_hash": c.code_hash,
                        "git_commit": commit, "indexed_at": now,
                    })
                for c, cv, sv in zip(batch, code_vecs, sum_vecs)
            ])
            st.upserted += len(batch)
            log(f"  embedded {st.upserted}/{len(todo)}")

    if todo:
        # cached summaries first — fast, useful work before any LLM call
        key = cache_key(summarizer.model)
        cached: dict[str, str] = {}
        misses: list[Chunk] = []
        for c in todo:
            s_ = cache.get(c.code_hash, key)
            if s_ is None:
                misses.append(c)
            else:
                cached[c.chunk_id] = s_
        hits = [c for c in todo if c.chunk_id in cached]
        log(f"summaries cached {len(hits)} · need LLM {len(misses)}")
        flush(hits, cached)

        if misses and cached_only:
            st.failed = len(misses)
            st.errors.extend(f"{c.chunk_id}: no summary from the batch" for c in misses)
        elif misses:
            def progress(done: int, total: int) -> None:
                if done % 25 == 0 or done == total:
                    log(f"  summarized {done}/{total}")
            ss = summarize_chunks(misses, summarizer, cache, concurrency,
                                  on_progress=progress)
            st.summarized = ss.misses - ss.failed
            st.failed = ss.failed
            st.errors.extend(ss.errors)
            flush([c for c in misses if c.chunk_id in ss.summaries], ss.summaries)

    # ---- cheap line-number refresh for moved-but-unchanged functions
    for pid, c in refresh:
        client.set_payload(collection, points=[pid], payload={
            "start_line": c.start_line, "end_line": c.end_line,
            "git_commit": commit, "indexed_at": now})
    st.lines_refreshed = len(refresh)

    # ---- deletions
    gone = [pid for pid in existing if pid not in current_ids]
    if gone:
        client.delete(collection, points_selector=models.PointIdsList(points=gone))
    st.deleted = len(gone)

    # ---- meta
    _write_meta(client, collection, repo, dims, {
        "git_commit": commit, "remote": git_remote(repo_path),
        "embed_model": embedder.model, "dims": dims,
        "indexed_at": now, "chunk_count": len(chunks),
        "summarize_model": cache_key(summarizer.model),
    })
    return st


# ---------------------------------------------------------------- docs

def doc_dates(repo_path: Path) -> dict[str, str]:
    """{path: date of the last commit that changed it} for Markdown files."""
    out = subprocess.run(
        ["git", "-C", str(repo_path), "-c", "core.quotepath=off", "log",
         "--format=@%cs", "--name-only", "--", *(f"*{e}" for e in DOC_EXTS)],
        capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
    dates: dict[str, str] = {}
    date = ""
    for line in out.splitlines():
        if line.startswith("@"):
            date = line[1:]
        elif line:
            dates.setdefault(line, date)           # newest commit comes first
    return dates


def index_docs(
    repo_path: Path,
    excludes: tuple[str, ...],
    client: QdrantClient,
    collection: str,
    embedder: Embedder,
    log: Callable[[str], None] = lambda s: None,
    enabled: bool = True,
) -> IndexStats:
    """Bring the repo's doc pieces (kind "doc") up to date. A piece is embedded
    as written (docs.embed_text) into the `code` vector; it has no summary.
    `enabled` false = docs are off for this repo: its doc pieces are removed."""
    st = IndexStats()
    repo_path = repo_path.resolve()
    repo = repo_path.name
    commit = git_head(repo_path)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    dims = embedder.probe_dims()
    ensure_collection(client, collection, dims, embedder.model)
    chunks = chunk_docs(repo_path, excludes)[0] if enabled else []
    existing = _existing(client, collection, repo, docs=True)
    if not chunks and not existing:
        return st
    dates = doc_dates(repo_path)
    st.chunks = len(chunks)

    todo: list[Chunk] = []
    refresh: list[tuple[str, Chunk]] = []
    current_ids: set[str] = set()
    for c in chunks:
        pid = point_id(repo, c.path, c.symbol)
        current_ids.add(pid)
        old = existing.get(pid)
        if old is None or old.get("code_hash") != c.code_hash:
            todo.append(c)
        elif ((old.get("start_line"), old.get("end_line"), old.get("doc_date"))
              != (c.start_line, c.end_line, dates.get(c.path, ""))):
            refresh.append((pid, c))
        else:
            st.unchanged += 1
    gone = [pid for pid in existing if pid not in current_ids]
    log(f"docs: {len(chunks)} sections · unchanged {st.unchanged} · moved {len(refresh)}"
        f" · new/changed {len(todo)} · to delete {len(gone)}")

    for i in range(0, len(todo), UPSERT_BATCH):
        batch = todo[i:i + UPSERT_BATCH]
        vecs = embedder.embed([embed_text(c) for c in batch])
        client.upsert(collection, points=[
            models.PointStruct(
                id=point_id(repo, c.path, c.symbol),
                vector={"code": v},
                payload={
                    "repo": repo, "path": c.path, "symbol": c.symbol,
                    "kind": c.kind, "language": c.language,
                    "start_line": c.start_line, "end_line": c.end_line,
                    "code_hash": c.code_hash, "doc_date": dates.get(c.path, ""),
                    "git_commit": commit, "indexed_at": now,
                })
            for c, v in zip(batch, vecs)
        ])
        st.upserted += len(batch)
        log(f"  docs embedded {st.upserted}/{len(todo)}")

    for pid, c in refresh:
        client.set_payload(collection, points=[pid], payload={
            "start_line": c.start_line, "end_line": c.end_line,
            "doc_date": dates.get(c.path, ""),
            "git_commit": commit, "indexed_at": now})
    st.lines_refreshed = len(refresh)

    if gone:
        client.delete(collection, points_selector=models.PointIdsList(points=gone))
    st.deleted = len(gone)

    _write_meta(client, collection, repo, dims, {
        "doc_count": len(chunks), "doc_commit": commit,
        "remote": git_remote(repo_path),
        "embed_model": embedder.model, "dims": dims,
    })
    return st
