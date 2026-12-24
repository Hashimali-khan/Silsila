from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from tenacity import wait_none

from app.services.embedding import VoyageAIClient, record_token_usage, EmbeddingError

@pytest.mark.asyncio
async def test_embed_batch_success():
    with patch("app.services.embedding.voyageai.AsyncClient") as mock_client:
        mock_instance = mock_client.return_value
        mock_response = MagicMock()
        mock_response.embeddings = [[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]]
        mock_response.total_tokens = 10
        mock_instance.embed = AsyncMock(return_value=mock_response)
        mock_instance.tokenize.return_value = [
            SimpleNamespace(ids=[1, 2]),
            SimpleNamespace(ids=[3, 4]),
        ]
        
        with patch("app.services.embedding.settings") as mock_settings:
            mock_settings.VOYAGE_API_KEY = "test_key"
            mock_settings.VOYAGE_MODEL = "voyage-4"
            client = VoyageAIClient()
            client.client = mock_instance
        with patch("app.services.embedding._rate_limiter.acquire", new_callable=AsyncMock):
            embeddings, tokens = await client.embed_batch(["test text 1", "test text 2"])
        
        assert embeddings == [[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]]
        assert tokens == 10

@pytest.mark.asyncio
async def test_embed_batch_empty():
    with patch("app.services.embedding.voyageai.AsyncClient"):
        with patch("app.services.embedding.settings") as mock_settings:
            mock_settings.VOYAGE_API_KEY = "test_key"
            mock_settings.VOYAGE_MODEL = "voyage-4"
            client = VoyageAIClient()
            client.client = MagicMock()
        embeddings, tokens = await client.embed_batch([])
        assert embeddings == []
        assert tokens == 0

@pytest.mark.asyncio
async def test_embed_batch_splits_by_token_and_api_batch_limits():
    with patch("app.services.embedding.voyageai.AsyncClient") as mock_client:
        mock_instance = mock_client.return_value
        def tokenize(texts, model):
            assert model == "voyage-4"
            return [SimpleNamespace(ids=[0] * len(text)) for text in texts]

        mock_instance.tokenize.side_effect = tokenize

        async def embed(texts, **kwargs):
            assert kwargs["model"] == "voyage-4"
            response = MagicMock()
            response.embeddings = [[float(len(text))] for text in texts]
            response.total_tokens = sum(len(text) for text in texts)
            return response

        mock_instance.embed = AsyncMock(side_effect=embed)
        
        with patch("app.services.embedding.settings") as mock_settings:
            mock_settings.VOYAGE_API_KEY = "test_key"
            mock_settings.VOYAGE_MODEL = "voyage-4"
            client = VoyageAIClient()
            client.client = mock_instance

        texts = ["aa", "bbb", "c"]
        record_usage = AsyncMock()
        with patch("app.services.embedding.MAX_TOKENS_PER_MINUTE", 4), \
             patch("app.services.embedding._rate_limiter.acquire", new_callable=AsyncMock):
            embeddings, tokens = await client.embed_batch(texts, on_usage=record_usage)

        calls = [call.args[0] for call in mock_instance.embed.call_args_list]
        assert calls == [["aa"], ["bbb", "c"]]
        assert embeddings == [[2.0], [3.0], [1.0]]
        assert tokens == 6
        assert [call.args for call in record_usage.await_args_list] == [(2, 1), (4, 2)]

@pytest.mark.asyncio
async def test_embed_batch_does_not_truncate_more_than_128_texts():
    with patch("app.services.embedding.voyageai.AsyncClient") as mock_client:
        mock_instance = mock_client.return_value
        def tokenize(texts, model):
            assert model == "voyage-4"
            return [SimpleNamespace(ids=[0]) for _ in texts]

        mock_instance.tokenize.side_effect = tokenize

        async def embed(texts, **kwargs):
            assert kwargs["model"] == "voyage-4"
            response = MagicMock()
            response.embeddings = [[float(index)] for index, _ in enumerate(texts)]
            response.total_tokens = len(texts)
            return response

        mock_instance.embed = AsyncMock(side_effect=embed)
        with patch("app.services.embedding.settings") as mock_settings:
            mock_settings.VOYAGE_API_KEY = "test_key"
            mock_settings.VOYAGE_MODEL = "voyage-4"
            client = VoyageAIClient()
            client.client = mock_instance

        with patch("app.services.embedding._rate_limiter.acquire", new_callable=AsyncMock):
            embeddings, tokens = await client.embed_batch(["text"] * 150)

        assert [len(call.args[0]) for call in mock_instance.embed.call_args_list] == [128, 22]
        assert len(embeddings) == 150
        assert tokens == 150

@pytest.mark.asyncio
async def test_embed_batch_rejects_an_individual_text_over_the_token_limit():
    with patch("app.services.embedding.voyageai.AsyncClient") as mock_client:
        mock_instance = mock_client.return_value
        mock_instance.tokenize.return_value = [SimpleNamespace(ids=[0] * 5)]
        mock_instance.embed = AsyncMock()
        with patch("app.services.embedding.settings") as mock_settings:
            mock_settings.VOYAGE_API_KEY = "test_key"
            mock_settings.VOYAGE_MODEL = "voyage-4"
            client = VoyageAIClient()
            client.client = mock_instance

        with patch("app.services.embedding.MAX_TOKENS_PER_MINUTE", 4):
            with pytest.raises(EmbeddingError, match="Split the text"):
                await client.embed_batch(["oversized"])
        mock_instance.embed.assert_not_called()

@pytest.mark.asyncio
async def test_each_retry_attempt_passes_through_the_rate_limiter(monkeypatch):
    with patch("app.services.embedding.voyageai.AsyncClient") as mock_client:
        mock_instance = mock_client.return_value
        mock_instance.tokenize.return_value = [SimpleNamespace(ids=[0])]
        mock_response = MagicMock()
        mock_response.embeddings = [[0.1]]
        mock_response.total_tokens = 1
        mock_instance.embed = AsyncMock(
            side_effect=[RuntimeError("temporary failure"), mock_response]
        )
        with patch("app.services.embedding.settings") as mock_settings:
            mock_settings.VOYAGE_API_KEY = "test_key"
            mock_settings.VOYAGE_MODEL = "voyage-4"
            client = VoyageAIClient()
            client.client = mock_instance

        monkeypatch.setattr(client._embed_request.retry, "wait", wait_none())
        with patch(
            "app.services.embedding._rate_limiter.acquire",
            new_callable=AsyncMock,
        ) as acquire:
            embeddings, tokens = await client.embed_batch(["text"])

        assert embeddings == [[0.1]]
        assert tokens == 1
        assert mock_instance.embed.await_count == 2
        assert acquire.await_count == 2

@pytest.mark.asyncio
async def test_rate_limiter_enforces_request_and_token_windows(monkeypatch):
    from app.services.embedding import _SlidingWindowRateLimiter

    clock = [0.0]
    delays = []

    async def advance_clock(delay):
        delays.append(delay)
        clock[0] += delay

    monkeypatch.setattr("app.services.embedding.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("app.services.embedding.asyncio.sleep", advance_clock)
    token_limiter = _SlidingWindowRateLimiter(
        max_requests=3,
        max_tokens=10,
        window_seconds=60,
    )

    await token_limiter.acquire(6)
    await token_limiter.acquire(4)
    await token_limiter.acquire(1)

    assert delays == [60.0]
    assert len(token_limiter._events) == 1
    assert token_limiter._events[0] == (60.0, 1)

    clock[0] = 0.0
    delays.clear()
    request_limiter = _SlidingWindowRateLimiter(
        max_requests=2,
        max_tokens=100,
        window_seconds=60,
    )
    await request_limiter.acquire(1)
    await request_limiter.acquire(1)
    await request_limiter.acquire(1)

    assert delays == [60.0]

@pytest.mark.asyncio
async def test_record_token_usage():
    mock_conn = MagicMock()
    mock_conn.fetchrow = AsyncMock(return_value={"cumulative": 100})
    mock_conn.execute = AsyncMock()
    
    new_total = await record_token_usage(mock_conn, "user_1", "job_1", 50)
    
    assert new_total == 150
    mock_conn.execute.assert_called_once()
    
    # Test milestone alert
    mock_conn.fetchrow = AsyncMock(return_value={"cumulative": 149_999_990})
    with patch("app.services.embedding.logger") as mock_logger:
        new_total = await record_token_usage(mock_conn, "user_1", "job_1", 20)
        assert new_total == 150_000_010
        mock_logger.warning.assert_called_once()
