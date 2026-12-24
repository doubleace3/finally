"""Chat endpoint."""

from fastapi import APIRouter

from app.chat import handle_message
from app.dependencies import Cache, Conn, LlmClient, Source
from app.schemas import ChatRequest, ChatResponse

router = APIRouter(prefix="/api/chat", tags=["chat"])


@router.post("")
async def chat(
    body: ChatRequest, conn: Conn, cache: Cache, source: Source, llm: LlmClient
) -> ChatResponse:
    return await handle_message(conn, cache, source, llm, body.message)
