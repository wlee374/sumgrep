# src/sumgrep/mcp_server.py
"""Phase 5 — MCP server (stdio or HTTP, read-only).

Three tools: search_code(query) -> pointers to functions, search_docs(query)
-> pointers to sections of the repos' Markdown docs, index_status() -> what
is indexed. No reindex tool on purpose: indexing is a long-running write
that stays a human-triggered CLI command.

A pointer is the function name + its path relative to the repo root,
exactly as stored in the index. The server never looks at checkouts
and never prints absolute paths, so an index built on one machine works
unchanged on any other, wherever the checkout lives. The agent opens the
file in its own checkout (or greps the function name).

Which repo: the agent says, with repo= — its checkout's git remote (any
form; matched against the remote saved at index time) or the repo's name.
The server can't tell on its own: nothing tells it where the agent works.
With more than one repo indexed, search_code refuses without repo=, so
another repo's functions never fill the results; with one, it may be left
out.

Which config: $SUMGREP_CONFIG if set, else this project's sumgrep.toml,
else ~/.sumgrep/sumgrep.toml; never the session folder's. Installed
as a Claude Code plugin, the server runs from the plugin cache, so only
$SUMGREP_CONFIG or ~/.sumgrep/sumgrep.toml apply.

Run:   uv run --project ~/sumgrep python -P -m sumgrep.mcp_server
-P: the server starts in the session's folder; without it a typer.py or json.py
there would be imported, and run, in place of the real module.
Never print to stdout here — stdout is the MCP transport. Log to stderr.

Shared: `uv run sumgrep serve` (serve() below) serves the same tools at
http://HOST:8000/mcp, one server for a whole team (`claude mcp add
--transport http sumgrep http://HOST:8000/mcp`). Address and https (cert +
key) come from [server] in sumgrep.toml. There is no authentication either
way: anyone who can reach the port can search, so run it only on a private
network (office LAN or VPN). The shared server also writes every search to
[server] search_log (JSON lines, rotated), the one file it writes: the
teammates' own session histories never reach this machine. Over stdio
nothing is written.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from mcp.server.mcpserver import Context, MCPServer

from .config import PROJECT_ROOT

# qdrant-client/httpx log every request at INFO, and mcp's HTTP transport a
# "Terminating session" line per request; that noise would land in Claude
# Code's MCP log or the shared server's log. Keep only warnings and above.
for _name in ("httpx", "httpx2", "httpcore", "httpcore2", "anthropic", "qdrant_client",
              "mcp.server.streamable_http"):
    logging.getLogger(_name).setLevel(logging.WARNING)

mcp = MCPServer(
    "sumgrep",
    # How sumgrep behaves is described HERE, not in users' CLAUDE.md files:
    # Claude Code receives this on every session, so it updates with git pull.
    instructions=(
        "Semantic search over indexed repos' functions, by meaning. For "
        "'where is the code that does X' questions call search_code first; "
        "for exact identifiers, strings, or error messages use Grep instead. "
        "Results are pointers: function name + file path relative to the repo "
        "root — open that file in your checkout, or grep the function name. "
        "Always pass repo= with the repo you are working in: the output of "
        "`git remote get-url origin` in your project (run it once; https or "
        "ssh form both work), or that repo's name from index_status. With "
        "more than one repo indexed, search_code refuses without it. A second "
        "checkout of an indexed repo under another folder name is that repo: "
        "match by remote, not by folder name. If your project is not one of "
        "the indexed repos (index_status lists them with their remotes), "
        "don't use sumgrep; use Grep. The index is a snapshot at the commit "
        "index_status shows: line numbers may have drifted and newer code is missing — "
        "trust the file, grep if absent. For 'is there a design note, runbook "
        "or write-up about X' questions call search_docs, with the same "
        "repo=: it searches the repo's Markdown docs by meaning (if "
        "index_status shows docs for that repo) and points to a heading, "
        "file and lines; read the file. Never try to index; re-indexing is a "
        "manual step a human runs."
    ),
)


def _log(msg: str) -> None:
    print(f"[sumgrep] {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- search log

_searches: logging.Logger | None = None      # set by serve() only; stdio writes nothing


def _open_search_log(path: str, max_bytes: int = 10_000_000,
                     backups: int = 4) -> logging.Logger:
    """[server] search_log: one JSON line per search. At max_bytes the file
    moves to .1 (.1 to .2, ...) and the oldest beyond `backups` is deleted,
    so it never takes more than (backups + 1) x max_bytes."""
    from logging.handlers import RotatingFileHandler

    p = Path(path).expanduser()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(p, maxBytes=max_bytes, backupCount=backups,
                                      encoding="utf-8")
    except OSError as e:
        sys.exit(f"[sumgrep] [server] cannot write search_log={p}: {e}")
    handler.setFormatter(logging.Formatter("%(message)s"))
    log = logging.getLogger("sumgrep.searches")
    log.handlers = [handler]
    log.setLevel(logging.INFO)
    log.propagate = False
    return log


def _record_search(ctx: Context | None, rec: dict) -> None:
    """Append one search to the shared server's log, with the asking machine."""
    if _searches is None:
        return
    try:
        req = ctx.request_context.request if ctx else None
    except ValueError:                           # no request (called outside MCP)
        req = None
    client = getattr(getattr(req, "client", None), "host", None)
    line = {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "client": client, **rec}
    _searches.info(json.dumps(line, ensure_ascii=False))


# ---------------------------------------------------------------- lazy state

def _config_path() -> Path | None:
    env = os.environ.get("SUMGREP_CONFIG")
    return Path(env).expanduser() if env else None      # None = config.py's lookup


@lru_cache(maxsize=1)
def _state():
    """Config + clients, created on first tool call so startup is instant."""
    from qdrant_client import QdrantClient
    from .config import load_config
    from .embedder import Embedder

    cfg = load_config(_config_path())
    _log(f"config {cfg.source} · qdrant {cfg.qdrant_url} · embed {cfg.embed_model}")
    return cfg, QdrantClient(url=cfg.qdrant_url), Embedder(cfg.embed_model)


@lru_cache(maxsize=1)
def _reranker():
    """The [rerank] LLM client, built on first use. (None, why) if it cannot be
    built (no API key, unknown provider...): searches then return the
    retrieval order and the search log says so. Fixing it needs a restart."""
    from .rerank import make_reranker
    cfg = _state()[0]
    try:
        llm = make_reranker(cfg.rerank)
    except Exception as e:
        why = f"{type(e).__name__}: {str(e)[:200]}"
        _log(f"[rerank] disabled: cannot build the {cfg.rerank.provider} client: {why}")
        return None, why
    _log(f"[rerank] {cfg.rerank.model} ({cfg.rerank.provider}), "
         f"{cfg.rerank.candidates} candidates, timeout {cfg.rerank.timeout}s")
    return llm, None


def _metas(cfg, client, repo: str | None) -> tuple[list[dict], str | None]:
    """(meta of each repo to use, error message). All repos unless `repo`."""
    from .indexer import list_meta

    metas = list_meta(client, cfg.collection)
    if not metas:
        return [], "nothing is indexed yet"
    if repo is None:
        return metas, None
    picked = _pick(metas, repo)
    if not picked:
        from .indexer import normalize_remote
        # a name or path: maybe a second checkout of an indexed repo under
        # another folder name — only its remote can tell (logs: agents gave
        # up on sumgrep after this reply instead of retrying with the remote)
        hint = ("" if normalize_remote(repo) else
                " A checkout in a folder with another name is still the same "
                "repo: pass its remote instead, the output of "
                "`git remote get-url origin` in that checkout.")
        return [], (f"repo {_shown(repo)!r} is not indexed. "
                    f"Indexed: {_indexed(metas)}.{hint}")
    return picked, None


def _shown(repo: str | None) -> str | None:
    """repo= as logged and echoed back: a remote without its user name or token."""
    from .indexer import normalize_remote

    return repo and (normalize_remote(repo) or repo)


def _pick(metas: list[dict], repo: str) -> list[dict]:
    """The indexed repo(s) `repo` means: a git remote in any form, matched
    against the remote saved at index time, or a repo name (a path counts by
    its last folder). A remote never matches a repo indexed with a different
    remote, so an unrelated repo that only shares the name is not picked; a
    repo indexed before remotes were saved is matched by name."""
    from .indexer import normalize_remote

    remote = normalize_remote(repo)
    key = remote or repo.strip().lower().removesuffix(".git").strip("/")  # host/org/repo as listed
    by_remote = [m for m in metas if m.get("remote") and m["remote"] == key]
    if by_remote:
        return by_remote
    name = Path(repo.strip().replace("\\", "/").rstrip("/")).name.removesuffix(".git")
    return [m for m in metas if m.get("repo") == name
            and not (remote and m.get("remote"))]


def _indexed(metas: list[dict]) -> str:
    """'name (remote), ...' — what an agent can pass as repo=."""
    return ", ".join(f"{m.get('repo', '?')} ({m['remote']})" if m.get("remote")
                     else m.get("repo", "?") for m in metas)


# ---------------------------------------------------------------- tools

@mcp.tool()
def search_code(query: str, k: int | None = None, mode: str | None = None,
                repo: str | None = None, ctx: Context | None = None) -> str:
    """Semantic search over indexed repos' functions BY MEANING.

    Use for conceptual questions where you don't know the name of the
    code: "where do we cache the signing keys", "code that retries
    deleting a temp file", "how are search scores from two lists merged".
    Do NOT use for literal identifiers, exact strings, or error messages
    — use Grep for those.

    repo: the repo you are working in — the output of `git remote get-url
    origin` in your project (https or ssh form), or its name from
    index_status (a path counts by its last folder). Always pass it; with
    more than one repo indexed it is required. Only that repo is searched.

    Returns up to k pointers: function name, file path relative to the
    repo root, line range, kind, and the first sentence of an LLM-written
    summary. Never returns source code: open the file in your checkout
    (or grep the function name) to get the truth. The index is a snapshot
    at one commit (see index_status): line numbers may have drifted, and
    code written after that commit is not in it. Similarity is not
    confidence — if the results look unrelated to each other, the concept
    probably isn't in the index.

    A large function is also indexed in pieces. `Outer.inner` is a
    function defined inside `Outer`. `Outer#part3` (kind `part`) is one
    slice of `Outer`'s body: open the file at those lines.

    mode: "summary" (default, compares the query to each function's
    summary), "code" (to the raw source), or "hybrid" (both, fused).
    """
    return _logged(ctx, query, k, mode, repo)


@mcp.tool()
def search_docs(query: str, k: int | None = None, repo: str | None = None,
                ctx: Context | None = None) -> str:
    """Semantic search over indexed repos' Markdown docs BY MEANING: design
    notes, investigations, runbooks, READMEs.

    Use for questions a written document would answer: "why did we move
    the cache out of the request path", "how do I rotate the signing
    keys", "what was decided about retry limits". The question can be in
    another language than the docs. For where the code is, use
    search_code; for exact strings, Grep.

    repo: as for search_code — the output of `git remote get-url origin`
    in your project, or the repo's name from index_status. Only that
    repo's docs are searched, and only if index_status shows docs for it.

    Returns up to k pointers: the headings the section sits under, file
    path relative to the repo root, line range, and the date the file
    last changed as of the index. Never the text: open the file at those
    lines. `Title > Section#part2` is one slice of a long section. A
    dated or old note may describe how things were, not how they are:
    check the code. Similarity is not confidence.
    """
    return _logged(ctx, query, k, None, repo, docs=True)


def _logged(ctx: Context | None, query: str, k: int | None, mode: str | None,
            repo: str | None, docs: bool = False) -> str:
    """Run one search and append it to the shared server's search log."""
    rec: dict = {"query": query, "k": k, "mode": "docs" if docs else mode,
                 "repo": _shown(repo)}
    t0 = time.monotonic()
    out = _search(query, k, mode, repo, rec, docs)
    rec["ms"] = round((time.monotonic() - t0) * 1000)
    if "hits" not in rec:                        # no search ran: `out` says why
        rec["error"] = out
    _record_search(ctx, rec)
    return out


def _search(query: str, k: int | None, mode: str | None, repo: str | None,
            rec: dict, docs: bool = False) -> str:
    """The work of search_code, or of search_docs with `docs`; fills `rec`
    (k, mode, commits, hits) for the search log."""
    from .search import MODES, search

    try:
        cfg, client, embedder = _state()
    except FileNotFoundError as e:
        return f"sumgrep is not configured: {e}"
    sc = cfg.search
    if not docs:
        mode = rec["mode"] = mode or sc.mode
        if mode not in MODES:
            return f"mode must be one of {MODES}, got {mode!r}"
    k = rec["k"] = k or sc.k

    try:
        metas, err = _metas(cfg, client, repo)
    except Exception as e:
        return f"cannot reach the index: {type(e).__name__}: {e}"
    if err:
        return err
    if repo is None and len(metas) > 1:
        return (f"Not searched: {len(metas)} repos are indexed: {_indexed(metas)}. "
                "Pass repo= with the one you are working in: the output of "
                "`git remote get-url origin` in your project, or its name above.")

    names = [m["repo"] for m in metas]
    if docs:
        rec["commits"] = {m["repo"]: m.get("doc_commit", "")[:10] for m in metas}
        if not any(m.get("doc_count") for m in metas):
            return (f"no docs are indexed for {', '.join(names)}, only its functions "
                    "(search_code). Indexing docs is a manual step a human runs.")
        try:
            hits = search(client, cfg.collection, embedder, query,
                          repo=names if len(names) > 1 else names[0],
                          k=k, floor=sc.floor, docs=True)
        except Exception as e:
            return f"search failed: {type(e).__name__}: {e}"
        rec["hits"] = [{"symbol": h.symbol, "path": h.path, "start": h.start_line,
                        "end": h.end_line, "kind": h.kind, "cos": round(h.best_cos, 3),
                        **({"repo": h.repo} if len(names) > 1 else {})} for h in hits]
        if not hits:
            return f"no hits above the similarity floor (searched docs of: {', '.join(names)})"
        label = len(names) > 1
        return "\n".join(
            f"{h.repo + ': ' if label else ''}{h.pointer}\n"
            f"   last changed {h.date or '-'}" for h in hits)

    rec["commits"] = {m["repo"]: m.get("git_commit", "")[:10] for m in metas}
    rc = cfg.rerank
    try:
        hits = search(client, cfg.collection, embedder, query,
                      repo=names if len(names) > 1 else names[0],
                      k=max(k, rc.candidates) if rc.enabled else k,
                      mode=mode, floor=sc.floor, code_weight=sc.code_weight)
    except Exception as e:                       # Qdrant/Ollama down, etc.
        return f"search failed: {type(e).__name__}: {e}"
    if rc.enabled and hits:                      # reorder the top candidates; never fail the search
        from .rerank import rerank
        llm, why = _reranker()
        if llm is None:
            rec["rerank"] = {"model": rc.model, "error": why}
        else:
            hits, rec["rerank"] = rerank(query, hits, llm, rc)
    hits = hits[:k]
    rec["hits"] = [{"symbol": h.symbol, "path": h.path, "start": h.start_line,
                    "end": h.end_line, "kind": h.kind, "cos": round(h.best_cos, 3),
                    **({"repo": h.repo} if len(names) > 1 else {})} for h in hits]

    if not hits:
        return f"no hits above the similarity floor (searched: {', '.join(names)})"
    label = len(names) > 1                       # name the repo only when it's ambiguous
    return "\n".join(
        f"{h.repo + ': ' if label else ''}{h.pointer}\n   {h.first_sentence}"
        for h in hits)


@mcp.tool()
def index_status(repo: str | None = None) -> str:
    """What is indexed: for each repo (or only repo="name"), how many
    functions, at which commit, and when; and how many doc sections, if
    its docs are indexed (search_docs).

    The index is a snapshot at that commit. Compare it with `git log` in
    your checkout: code changed after it may have moved, and code added
    after it is not in the index — grep for it. Re-indexing is a manual
    CLI step, not a tool.
    """
    try:
        cfg, client, _ = _state()
    except FileNotFoundError as e:
        return f"sumgrep is not configured: {e}"
    try:
        metas, err = _metas(cfg, client, repo)
    except Exception as e:
        return f"cannot reach the index: {type(e).__name__}: {e}"
    if err:
        return err

    out = []
    for m in metas:
        out += [
            f"repo            {m.get('repo')}",
            f"remote          {m.get('remote') or '-'}",
            f"functions       {m.get('chunk_count')}",
            f"indexed commit  {m.get('git_commit', '')[:10] or '-'}",
            f"indexed at      {m.get('indexed_at') or '-'}",
            *([f"docs            {m['doc_count']} sections at commit "
               f"{m.get('doc_commit', '')[:10]}"] if m.get("doc_count") else []),
            "",
        ]
    rc = cfg.rerank
    out += [f"search mode     {cfg.search.mode}",
            f"rerank          {f'{rc.model} ({rc.provider})' if rc.enabled else 'off'}",
            "reindex         uv run sumgrep index --all   (or --repo <checkout>; "
            "a human runs this in the sumgrep project folder)"]
    return "\n".join(out)


def _http_address(value: str) -> tuple[str, int]:
    """'HOST:PORT' (or just 'PORT' = all interfaces) -> (host, port)."""
    host, _, port = value.rpartition(":")
    if not port.isdigit():
        sys.exit(f"[sumgrep] [server] address must be HOST:PORT, got {value!r}")
    return host.strip("[]") or "0.0.0.0", int(port)


def _tls_files(sc) -> tuple[str, str]:
    """[server] tls_cert / tls_key, checked here so errors aren't uvicorn tracebacks."""
    import ssl

    if not (sc.tls_cert and sc.tls_key):
        sys.exit("[sumgrep] [server] https = true needs tls_cert and tls_key")
    cert, key = str(Path(sc.tls_cert).expanduser()), str(Path(sc.tls_key).expanduser())
    try:
        ssl.create_default_context(ssl.Purpose.CLIENT_AUTH).load_cert_chain(cert, key)
    except (OSError, ssl.SSLError) as e:
        sys.exit(f"[sumgrep] [server] cannot use tls_cert={cert} / tls_key={key}: {e}")
    return cert, key


def serve(cfg) -> None:
    """The shared team server (`sumgrep serve`): the same tools over HTTP or
    HTTPS, as set in [server]. Stateless: the tools keep nothing between
    calls, so each request stands alone and clients survive a restart.
    Its own log is the start lines and errors only (no line per request);
    searches go to [server] search_log."""
    global _searches
    import uvicorn

    sc = cfg.server
    host, port = _http_address(sc.address)
    cert, key = _tls_files(sc) if sc.https else (None, None)
    if sc.search_log:
        _searches = _open_search_log(sc.search_log)
    os.environ["SUMGREP_CONFIG"] = str(cfg.source)   # tools read the same file
    _log(f"serving {'https' if sc.https else 'http'}://{host}:{port}/mcp · config "
         f"{cfg.source} · no auth: private network only")
    _log(f"search log {Path(sc.search_log).expanduser() if sc.search_log else 'off'}")
    app = mcp.streamable_http_app(stateless_http=True, host=host)
    uvicorn.run(app, host=host, port=port, ssl_certfile=cert, ssl_keyfile=key,
                log_level=mcp.settings.log_level.lower(), access_log=False)


def main() -> None:
    _log(f"starting · project {PROJECT_ROOT}")
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
