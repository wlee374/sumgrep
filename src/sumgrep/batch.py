# src/sumgrep/batch.py
"""`sumgrep index --batch`: summaries through Anthropic's Message Batches API.

Half the price of normal calls, for a wait: a batch's answers come back
together, usually within an hour and after 24 hours at the latest. The batch
keeps running at Anthropic when sumgrep stops, so its id stays in the summary
cache (table `batches`) until its summaries are in there too; the next `index`
run picks it up. A request's custom_id is the function's code_hash, the cache
key, so nothing else has to be remembered.
"""
from __future__ import annotations

from typing import Callable

import anthropic
import httpx2                    # the HTTP client inside anthropic 1.x

from .chunker import Chunk
from .summarizer import (AnthropicSummarizer, SummaryCache, cache_key,
                         render_prompt, trim_repetition)

# The API takes 100,000 requests or 256 MB per batch. A request is at most
# ~33 KB (8,000 characters of code), so this many always fit.
MAX_REQUESTS = 5_000


def submit(chunks: list[Chunk], summarizer: AnthropicSummarizer,
           cache: SummaryCache, log: Callable[[str], None]) -> None:
    """Send one summary request per distinct function."""
    todo = list({c.code_hash: c for c in chunks}.values())      # custom_id must be unique
    for i in range(0, len(todo), MAX_REQUESTS):
        part = todo[i:i + MAX_REQUESTS]
        batch = summarizer.client.messages.batches.create(requests=[
            {"custom_id": c.code_hash,
             "params": summarizer.request(*render_prompt(c, summarizer.max_words))}
            for c in part])
        cache.add_batch(batch.id, cache_key(summarizer.model))
        log(f"batch {batch.id}: {len(part)} functions sent")


def collect(summarizer: AnthropicSummarizer, cache: SummaryCache,
            log: Callable[[str], None]) -> int:
    """Move the summaries of every finished batch into the cache. Returns how
    many batches are still running."""
    running = 0
    for batch_id, key in cache.batches():
        try:
            if not _save(batch_id, key, summarizer, cache, log):
                running += 1
                continue
        except anthropic.NotFoundError:
            log(f"batch {batch_id}: not found with this API key, forgotten")
        except (anthropic.APIError, httpx2.TransportError) as e:
            if not _temporary(e):
                raise
            log(f"batch {batch_id}: {type(e).__name__}, will ask again")
            running += 1
            continue
        cache.drop_batch(batch_id)
    return running


def _save(batch_id: str, key: str, summarizer: AnthropicSummarizer,
          cache: SummaryCache, log: Callable[[str], None]) -> bool:
    """Store one batch's summaries; False if it is still running."""
    batches = summarizer.client.messages.batches
    batch = batches.retrieve(batch_id)
    if batch.processing_status != "ended":
        return False
    if batch.results_url is None:                  # Anthropic keeps them for 29 days
        log(f"batch {batch_id}: its results have expired, forgotten")
        return True
    saved = in_tokens = out_tokens = 0
    failed: dict[str, int] = {}
    for item in batches.results(batch_id):
        if item.result.type == "succeeded":
            r = summarizer.read(item.result.message)
            cache.put(item.custom_id, key, trim_repetition(r.text))
            saved += 1
            in_tokens += r.in_tokens
            out_tokens += r.out_tokens
        else:                                      # errored | canceled | expired
            why = item.result.type
            if why == "errored":
                why += f" ({item.result.error.error.message})"
            failed[why] = failed.get(why, 0) + 1
    log(f"batch {batch_id}: {saved} summaries · failed {sum(failed.values())}"
        f" · tokens in {in_tokens:,} · out {out_tokens:,}")
    for why, n in failed.items():
        log(f"  ! {n} {why}")
    return True


def _temporary(e: Exception) -> bool:
    """No network, a cut-off download, or the API being busy: worth asking again."""
    if isinstance(e, anthropic.APIStatusError):
        return e.status_code == 429 or e.status_code >= 500
    return isinstance(e, (anthropic.APIConnectionError, httpx2.TransportError))
