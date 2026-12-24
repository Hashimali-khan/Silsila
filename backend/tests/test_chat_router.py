import json
import pytest
from unittest.mock import patch, AsyncMock, MagicMock
from httpx import AsyncClient, ASGITransport
from app.main import app

# Need to mock get_current_user_id and get_db_pool dependencies
@pytest.fixture
def override_dependencies():
    from app.dependencies import get_current_user_id
    from app.db.connection import get_pool
    
    async def override_get_current_user_id():
        return "user_1"
        
    from contextlib import asynccontextmanager

    mock_pool = MagicMock()
    mock_conn = AsyncMock()
    
    @asynccontextmanager
    async def mock_acquire():
        yield mock_conn
        
    mock_pool.acquire = mock_acquire
    
    async def override_get_pool():
        return mock_pool
        
    app.dependency_overrides[get_current_user_id] = override_get_current_user_id
    app.dependency_overrides[get_pool] = override_get_pool
    
    yield mock_conn
    
    app.dependency_overrides.clear()

@pytest.mark.asyncio
async def test_chat_endpoint_success(override_dependencies, mock_llm_service):
    # Mock hybrid_search
    mock_hybrid_search = AsyncMock(return_value=[{"id": "chunk_1"}])
    
    # Mock build_evidence
    mock_build_evidence = AsyncMock(return_value=[{"thread_id": "thread_1", "content": "evidence"}])
    
    with patch("app.routers.chat.hybrid_search", mock_hybrid_search), \
         patch("app.routers.chat.build_evidence", mock_build_evidence), \
         patch("app.routers.chat.llm_service", mock_llm_service):
         
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.post("/api/chat", json={
                "query_text": "hello",
                "chat_id": "chat_1"
            })
            
            assert response.status_code == 200
            
            content = response.content.decode("utf-8")
            events = [
                json.loads(line[len("data: "):])
                for line in content.splitlines()
                if line.startswith("data: ")
            ]

            assert [event["type"] for event in events] == [
                "status", "status", "evidence", "token", "token", "done"
            ]
            assert "Searching" in events[0]["content"]
            assert "Analyzing" in events[1]["content"]
            assert events[3]["content"] == "mock"
            assert events[4]["content"] == " answer"

@pytest.mark.asyncio
async def test_chat_endpoint_no_results(override_dependencies):
    mock_hybrid_search = AsyncMock(return_value=[])
    
    with patch("app.routers.chat.hybrid_search", mock_hybrid_search):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.post("/api/chat", json={
                "query_text": "hello",
                "chat_id": "chat_1"
            })
            
            assert response.status_code == 200
            content = response.content.decode("utf-8")
            events = [
                json.loads(line[len("data: "):])
                for line in content.splitlines()
                if line.startswith("data: ")
            ]

            assert [event["type"] for event in events] == ["status", "error"]
            assert "Searching" in events[0]["content"]
            assert events[1]["content"] == "No messages found in this chat to answer from."
