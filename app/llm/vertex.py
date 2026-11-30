"""
Google Vertex AI model-as-a-service (`protocol: "vertex"`), e.g. `openai/gpt-oss-120b-maas`.

Vertex serves MaaS models over the OpenAI chat completions protocol, so the wire format is the
OpenAI-compatible provider's; only auth differs: a short-lived Google OAuth token, from
`vertex.credentials_file` (service-account JSON) or Application Default Credentials
(`gcloud auth application-default login` locally, the attached service account on GCP).

google-auth is imported only when a Vertex model is first called, so a missing package or bad
credentials fail that model's requests (and trigger its fallbacks), never startup or other models.
"""
import asyncio
from typing import AsyncIterator, Optional

import httpx
import openai
from openai import AsyncOpenAI, DefaultAsyncHttpxClient

from app.llm.base import LLMError, LLMProvider, LLMRequest, LLMResult, StreamItem
from app.llm.openai_compatible import OpenAICompatibleProvider
from app.llm.settings import ModelConfig

SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]


class VertexAuthError(Exception):
    """Credentials could not be loaded or refreshed."""


class GoogleTokenAuth(httpx.Auth):
    """Puts a fresh Google access token on every request, refreshing it shortly before it expires."""

    def __init__(self, credentials_file: Optional[str] = None) -> None:
        self._credentials_file = credentials_file
        self._credentials = None
        self._lock = asyncio.Lock()

    async def token(self) -> str:
        async with self._lock:
            if self._credentials is None or not self._credentials.valid:
                # google-auth refreshes over blocking HTTP; keep it off the event loop.
                await asyncio.to_thread(self._refresh)
            return self._credentials.token

    def _refresh(self) -> None:
        try:
            import google.auth
            from google.auth.transport.requests import Request
            from google.oauth2 import service_account
        except ImportError as exc:
            raise VertexAuthError("google-auth is not installed (pip install 'google-auth[requests]')") from exc

        try:
            if self._credentials is None:
                if self._credentials_file:
                    self._credentials = service_account.Credentials.from_service_account_file(
                        self._credentials_file, scopes=SCOPES
                    )
                else:
                    self._credentials, _ = google.auth.default(scopes=SCOPES)
            self._credentials.refresh(Request())
        except Exception as exc:
            raise VertexAuthError(str(exc) or type(exc).__name__) from exc

    async def async_auth_flow(self, request: httpx.Request):
        request.headers["Authorization"] = f"Bearer {await self.token()}"
        yield request


class VertexProvider(OpenAICompatibleProvider):
    def __init__(self, settings: ModelConfig) -> None:
        LLMProvider.__init__(self, settings)
        self._auth = GoogleTokenAuth(settings.vertex.credentials_file)
        self._client = AsyncOpenAI(
            base_url=settings.base_url,
            api_key="google-oauth",  # replaced on every request by GoogleTokenAuth
            timeout=settings.timeout,
            max_retries=settings.max_retries,
            default_headers=settings.headers or None,
            http_client=DefaultAsyncHttpxClient(auth=self._auth),
        )

    async def _ensure_token(self) -> None:
        """Fail fast with a clear error instead of the SDK's generic connection error."""
        try:
            await self._auth.token()
        except VertexAuthError as exc:
            raise self._auth_error(exc) from exc

    def _auth_error(self, exc: VertexAuthError) -> LLMError:
        return LLMError(
            f"{self.settings.provider} credentials unavailable: {exc}", 502, code="provider_auth_error"
        )

    def _translate(self, exc: openai.OpenAIError) -> LLMError:
        if isinstance(exc.__cause__, VertexAuthError):
            return self._auth_error(exc.__cause__)
        return super()._translate(exc)

    async def complete(self, request: LLMRequest) -> LLMResult:
        await self._ensure_token()
        return await super().complete(request)

    async def stream(self, request: LLMRequest) -> AsyncIterator[StreamItem]:
        await self._ensure_token()
        async for item in super().stream(request):
            yield item

    async def list_models(self) -> list[str]:
        # Vertex's OpenAI endpoint has no /models listing; report the configured model once auth works.
        await self._ensure_token()
        return [self.settings.model]
