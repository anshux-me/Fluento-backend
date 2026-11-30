"""
Shared Groq client provider with connection pooling and resource management.
"""

from typing import Optional
from groq import AsyncGroq
import httpx
from app.config import settings

_async_groq_client: Optional[AsyncGroq] = None


def get_async_groq_client() -> AsyncGroq:
    """
    Get or create a singleton AsyncGroq client with bounded timeouts and connection pooling.
    """
    global _async_groq_client
    if _async_groq_client is None:
        api_key = settings.GROQ_API_KEY
        if not api_key:
            raise ValueError(
                "GROQ_API_KEY is not configured. Please set the GROQ_API_KEY environment variable."
            )
        
        # Configure shared HTTP transport with connection pooling
        http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.GROQ_REQUEST_TIMEOUT_SECONDS, connect=5.0),
            limits=httpx.Limits(max_keepalive_connections=20, max_connections=50),
        )
        
        _async_groq_client = AsyncGroq(
            api_key=api_key,
            http_client=http_client,
            max_retries=settings.GROQ_MAX_RETRIES,
        )
    return _async_groq_client


async def close_groq_client():
    """Close the underlying HTTP client on shutdown."""
    global _async_groq_client
    if _async_groq_client is not None:
        await _async_groq_client.close()
        _async_groq_client = None
