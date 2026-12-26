"""
Shared Groq client provider with connection pooling and resource management.
"""

from typing import Optional
from groq import AsyncGroq
import httpx
from app.config import settings

_async_groq_client: Optional[AsyncGroq] = None
_shared_http_client: Optional[httpx.AsyncClient] = None


def get_shared_http_client() -> httpx.AsyncClient:
    """Get or create a shared pooled httpx.AsyncClient for Groq API requests."""
    global _shared_http_client
    if _shared_http_client is None or _shared_http_client.is_closed:
        _shared_http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.GROQ_REQUEST_TIMEOUT_SECONDS, connect=5.0),
            limits=httpx.Limits(max_keepalive_connections=20, max_connections=50),
        )
    return _shared_http_client


def get_async_groq_client() -> AsyncGroq:
    """
    Get or create a singleton AsyncGroq client reusing the shared HTTP connection pool.
    """
    global _async_groq_client
    if _async_groq_client is None:
        api_key = settings.GROQ_API_KEY
        if not api_key:
            raise ValueError(
                "GROQ_API_KEY is not configured. Please set the GROQ_API_KEY environment variable."
            )

        _async_groq_client = AsyncGroq(
            api_key=api_key,
            http_client=get_shared_http_client(),
            max_retries=settings.GROQ_MAX_RETRIES,
        )
    return _async_groq_client


async def close_groq_client():
    """Close the shared Groq client and underlying HTTP pool on shutdown."""
    global _async_groq_client, _shared_http_client
    if _async_groq_client is not None:
        await _async_groq_client.close()
        _async_groq_client = None
    if _shared_http_client is not None and not _shared_http_client.is_closed:
        await _shared_http_client.aclose()
    _shared_http_client = None
