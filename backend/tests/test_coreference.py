from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest

from app.services.coreference import process_extracted_entities


def make_mock_pool(fetchrow_results, fetch_results):
    pool = MagicMock()
    conn = AsyncMock()
    pool.acquire.return_value.__aenter__.return_value = conn
    conn.fetchrow.side_effect = fetchrow_results
    conn.fetch.side_effect = fetch_results
    return pool, conn


@pytest.mark.asyncio
async def test_exact_alias_creates_entity_mention():
    user_id = str(uuid.uuid4())
    chat_id = str(uuid.uuid4())
    message_id = str(uuid.uuid4())
    timestamp = datetime.now(timezone.utc)
    pool, conn = make_mock_pool(
        [{"timestamp": timestamp}, {"person_id": "person-1"}],
        [[], []],
    )

    await process_extracted_entities(
        pool, user_id, chat_id, message_id, "Abdullah is here",
        [{"text": "Abdullah", "label": "Person"}],
    )

    conn.execute.assert_awaited_once()
    assert "INSERT INTO public.entity_mentions" in conn.execute.await_args.args[0]


@pytest.mark.asyncio
async def test_high_confidence_local_typo_match_skips_llm():
    user_id = str(uuid.uuid4())
    chat_id = str(uuid.uuid4())
    message_id = str(uuid.uuid4())
    timestamp = datetime.now(timezone.utc)
    people = [{
        "id": "person-1",
        "canonical_name": "Abdullah",
        "message_count": 1,
        "aliases": [],
    }]
    pool, conn = make_mock_pool(
        [{"timestamp": timestamp}, None],
        [people, []],
    )

    with patch(
        "app.services.coreference.llm_service.generate_json",
        new_callable=AsyncMock,
    ) as generate_json:
        await process_extracted_entities(
            pool, user_id, chat_id, message_id, "Abdulah is here",
            [{"text": "Abdulah", "label": "Person"}],
        )

    generate_json.assert_not_awaited()
    assert "INSERT INTO public.entity_mentions" in conn.execute.await_args.args[0]
    assert conn.execute.await_args.args[5] == "local_fuzzy"


@pytest.mark.asyncio
async def test_high_confidence_llm_match_creates_entity_mention():
    user_id = str(uuid.uuid4())
    chat_id = str(uuid.uuid4())
    message_id = str(uuid.uuid4())
    timestamp = datetime.now(timezone.utc)
    people = [{
        "id": "person-1",
        "canonical_name": "Abdullah",
        "message_count": 1,
        "aliases": [],
    }]
    pool, conn = make_mock_pool(
        [{"timestamp": timestamp}, None],
        [people, []],
    )

    with patch(
        "app.services.coreference.llm_service.generate_json",
        new_callable=AsyncMock,
        return_value={
            "is_new_person": False,
            "suggested_canonical_name": "Abdullah",
            "confidence": 0.95,
            "reasoning": "Matches the known person.",
        },
    ):
        await process_extracted_entities(
            pool, user_id, chat_id, message_id, "Abdul is here",
            [{"text": "Abdul", "label": "Person"}],
        )

    conn.execute.assert_awaited_once()
    assert "INSERT INTO public.entity_mentions" in conn.execute.await_args.args[0]


@pytest.mark.asyncio
async def test_new_person_creates_alias_suggestion():
    user_id = str(uuid.uuid4())
    chat_id = str(uuid.uuid4())
    message_id = str(uuid.uuid4())
    timestamp = datetime.now(timezone.utc)
    pool, conn = make_mock_pool(
        [{"timestamp": timestamp}, None, None],
        [[], []],
    )

    with patch(
        "app.services.coreference.llm_service.generate_json",
        new_callable=AsyncMock,
        return_value={
            "is_new_person": True,
            "suggested_canonical_name": None,
            "confidence": 0.6,
            "reasoning": "No known person matches.",
        },
    ):
        await process_extracted_entities(
            pool, user_id, chat_id, message_id, "Zayd is here",
            [{"text": "Zayd", "label": "Person"}],
        )

    conn.execute.assert_awaited_once()
    assert "INSERT INTO public.alias_suggestions" in conn.execute.await_args.args[0]
