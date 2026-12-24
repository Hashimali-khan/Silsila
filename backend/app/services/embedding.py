import asyncio
import logging
import time
from collections import deque
from threading import Lock
from typing import Awaitable, Callable, Deque, List, Optional, Tuple

import voyageai
from tenacity import retry, wait_exponential, stop_after_attempt, retry_if_exception_type
from app.config import settings
import asyncpg

logger = logging.getLogger(__name__)

# Note: Voyage AI batch limit for voyage-4 is 128 texts
BATCH_SIZE = 128
MAX_TOKENS_PER_MINUTE = 10_000
MAX_REQUESTS_PER_MINUTE = 3
RATE_LIMIT_WINDOW_SECONDS = 60.0
VOYAGE_BUDGET = getattr(settings, "voyage_token_budget", 200_000_000)


class EmbeddingError(Exception):
    pass


class _SlidingWindowRateLimiter:
    def __init__(
        self,
        max_requests: int = MAX_REQUESTS_PER_MINUTE,
        max_tokens: int = MAX_TOKENS_PER_MINUTE,
        window_seconds: float = RATE_LIMIT_WINDOW_SECONDS,
    ):
        self.max_requests = max_requests
        self.max_tokens = max_tokens
        self.window_seconds = window_seconds
        self._events: Deque[Tuple[float, int]] = deque()
        self._lock = Lock()

    async def acquire(self, tokens: int) -> None:
        if tokens > self.max_tokens:
            raise EmbeddingError(
                f"One text contains {tokens} tokens, exceeding the "
                f"{self.max_tokens}-token per-minute limit. Split the text before embedding."
            )

        while True:
            with self._lock:
                now = time.monotonic()
                while self._events and now - self._events[0][0] >= self.window_seconds:
                    self._events.popleft()

                used_tokens = sum(event_tokens for _, event_tokens in self._events)
                if (
                    len(self._events) < self.max_requests
                    and used_tokens + tokens <= self.max_tokens
                ):
                    self._events.append((now, tokens))
                    return

                wait_until = now
                if len(self._events) >= self.max_requests:
                    wait_until = max(
                        wait_until,
                        self._events[0][0] + self.window_seconds,
                    )

                if used_tokens + tokens > self.max_tokens:
                    remaining_tokens = used_tokens
                    for timestamp, event_tokens in self._events:
                        remaining_tokens -= event_tokens
                        if remaining_tokens + tokens <= self.max_tokens:
                            wait_until = max(
                                wait_until,
                                timestamp + self.window_seconds,
                            )
                            break

                delay = max(0.0, wait_until - now)

            await asyncio.sleep(delay)


_rate_limiter = _SlidingWindowRateLimiter()


class VoyageAIClient:
    def __init__(self):
        self.api_key = getattr(settings, "VOYAGE_API_KEY", None)
        self.model = getattr(settings, "VOYAGE_MODEL", "voyage-4")
        if not self.api_key:
            raise ValueError("VOYAGE_API_KEY is not set. Embeddings will fail.")
        # Retries are handled below so every API attempt passes through the limiter.
        self.client = voyageai.AsyncClient(api_key=self.api_key, max_retries=0)

    @retry(
        wait=wait_exponential(multiplier=2, min=2, max=8),
        stop=stop_after_attempt(3),
        retry=retry_if_exception_type(Exception),
        reraise=True,
    )
    async def _embed_request(self, texts: List[str], token_count: int):
        await _rate_limiter.acquire(token_count)
        return await self.client.embed(
            texts,
            model=self.model,
            input_type="document",
        )

    async def embed_batch(
        self,
        texts: List[str],
        on_usage: Optional[Callable[[int, int], Awaitable[None]]] = None,
    ) -> Tuple[List[List[float]], int]:
        if not texts:
            return [], 0

        if not self.client:
            raise EmbeddingError("VOYAGE_API_KEY is not configured.")

        try:
            tokenized = self.client.tokenize(texts, model=self.model)
            if len(tokenized) != len(texts):
                raise EmbeddingError("Voyage tokenizer returned an unexpected number of inputs.")

            token_counts = [len(item.ids) for item in tokenized]
            batches: List[Tuple[List[str], int]] = []
            batch_texts: List[str] = []
            batch_tokens = 0

            for index, (text, token_count) in enumerate(zip(texts, token_counts)):
                if token_count > MAX_TOKENS_PER_MINUTE:
                    raise EmbeddingError(
                        f"Text at index {index} contains {token_count} tokens, exceeding the "
                        f"{MAX_TOKENS_PER_MINUTE}-token per-minute limit. Split the text before embedding."
                    )

                if batch_texts and (
                    len(batch_texts) >= BATCH_SIZE
                    or batch_tokens + token_count > MAX_TOKENS_PER_MINUTE
                ):
                    batches.append((batch_texts, batch_tokens))
                    batch_texts = []
                    batch_tokens = 0

                batch_texts.append(text)
                batch_tokens += token_count

            if batch_texts:
                batches.append((batch_texts, batch_tokens))

            embeddings: List[List[float]] = []
            total_tokens = 0
            for batch_texts, batch_tokens in batches:
                response = await self._embed_request(batch_texts, batch_tokens)
                if len(response.embeddings) != len(batch_texts):
                    raise EmbeddingError(
                        "Voyage returned an unexpected number of embeddings for the submitted texts."
                    )
                if on_usage is not None:
                    await on_usage(response.total_tokens, len(batch_texts))
                embeddings.extend(response.embeddings)
                total_tokens += response.total_tokens

            return embeddings, total_tokens
        except EmbeddingError:
            raise
        except Exception as e:
            logger.error(f"Voyage AI embedding error: {e}")
            raise EmbeddingError(f"Embedding failed: {e}") from e

async def record_token_usage(conn: asyncpg.Connection, user_id: str, job_id: str, tokens_used: int) -> int:
    """
    Records token usage in the voyage_token_ledger table.
    Returns the new cumulative total for the system (across all users).
    """
    # 1. Get current cumulative total
    record = await conn.fetchrow(
        "SELECT cumulative FROM public.voyage_token_ledger ORDER BY recorded_at DESC LIMIT 1"
    )
    current_cumulative = record["cumulative"] if record else 0
    new_cumulative = current_cumulative + tokens_used

    # 2. Insert new ledger entry
    await conn.execute(
        """
        INSERT INTO public.voyage_token_ledger (user_id, job_id, tokens_used, cumulative)
        VALUES ($1, $2, $3, $4)
        """,
        user_id, job_id, tokens_used, new_cumulative
    )

    # 3. Check milestone alerts (ADR §5)
    if current_cumulative < 150_000_000 and new_cumulative >= 150_000_000:
        logger.warning(f"🚨 VOYAGE AI TOKEN BUDGET ALERT: 150M tokens used out of 200M budget!")
    elif current_cumulative < VOYAGE_BUDGET and new_cumulative >= VOYAGE_BUDGET:
        logger.error(f"🚨 VOYAGE AI TOKEN BUDGET EXHAUSTED: Over {VOYAGE_BUDGET} tokens used!")

    return new_cumulative
