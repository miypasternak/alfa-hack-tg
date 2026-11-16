import asyncio
import json

import httpx
import pytest

from shturman.core.settings import Env, Settings
from shturman.llm.base import ChatMessage, LLMError
from shturman.llm.factory import build_llm
from shturman.llm.fake import FakeProvider
from shturman.llm.gate import LLMGate, ModelSet
from shturman.llm.openai_provider import OpenAICompatProvider

MSG = [ChatMessage("user", "привет")]


async def test_gate_serializes_requests_and_reports_queue():
    class Slow(FakeProvider):
        async def complete(self, messages, **kw):
            await asyncio.sleep(0.05)
            return "ok"

    gate = LLMGate(Slow(), ModelSet("main", "fast"), concurrency=1)
    first = asyncio.create_task(gate.complete(MSG))
    await asyncio.sleep(0.01)
    assert gate.busy()
    second = asyncio.create_task(gate.complete(MSG))
    await asyncio.sleep(0.01)
    assert gate.queue_length == 1
    assert await first == "ok" and await second == "ok" and not gate.busy()


async def test_gate_falls_back_before_first_token():
    class FailsOnMain(FakeProvider):
        async def stream(self, messages, *, model, **kw):
            if model == "main":
                raise LLMError("недоступна")
            yield "ответ запасной модели"

    gate = LLMGate(FailsOnMain(), ModelSet("main", "fast", fallback="backup"))
    assert "".join([x async for x in gate.stream(MSG)]) == "ответ запасной модели"


async def test_gate_timeout_becomes_llm_error():
    class Hangs(FakeProvider):
        async def stream(self, messages, **kw):
            await asyncio.sleep(5)
            yield "x"

    gate = LLMGate(Hangs(), ModelSet("main", "fast"), first_token_timeout=0.05)
    with pytest.raises(LLMError):
        [x async for x in gate.stream(MSG)]
    assert not gate.busy()  # семафор освобождён


async def test_openai_compat_stream_and_complete():
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert request.url.path.endswith("/chat/completions") and body["model"] == "qwen"
        if body["stream"]:
            lines = [f'data: {json.dumps({"choices": [{"delta": {"content": p}}]})}' for p in ("При", "вет")]
            return httpx.Response(200, text="\n\n".join(lines + ["data: [DONE]"]) + "\n\n")
        return httpx.Response(200, json={"choices": [{"message": {"content": "готово"}}]})

    p = OpenAICompatProvider("http://ollama:11434/v1", transport=httpx.MockTransport(handler))
    assert [x async for x in p.stream(MSG, model="qwen")] == ["При", "вет"]
    assert await p.complete(MSG, model="qwen") == "готово"


async def test_openai_compat_http_error():
    p = OpenAICompatProvider("http://x/v1", transport=httpx.MockTransport(lambda r: httpx.Response(401, text="no")))
    with pytest.raises(LLMError, match="401"):
        await p.complete(MSG, model="m")


async def test_gigachat_provider_with_sdk():
    from gigachat.models.auth import AccessToken

    from shturman.llm.gigachat_provider import GigaChatProvider

    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.update(path=request.url.path, auth=request.headers["authorization"], body=body)
        if body.get("stream"):
            chunks = [{"choices": [{"delta": {"content": p}, "index": 0}], "created": 1, "model": "m",
                       "object": "chat.completion"} for p in ("Отв", "ет")]
            text = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
            return httpx.Response(200, text=text, headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ок"}, "index": 0}],
                                         "created": 1, "model": "m", "object": "chat.completion",
                                         "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})

    p = GigaChatProvider(credentials="key")
    p.client._access_token = AccessToken(access_token="TOKEN", expires_at=10**14)
    p.client._aclient_instance = httpx.AsyncClient(base_url=p.client._settings.base_url,
                                                   transport=httpx.MockTransport(handler))
    assert [x async for x in p.stream(MSG, model="GigaChat-2-Max", temperature=0)] == ["Отв", "ет"]
    assert seen["path"].endswith("/chat/completions") and seen["auth"] == "Bearer TOKEN"
    assert seen["body"]["temperature"] > 0  # GigaChat не принимает ровно 0
    assert await p.complete(MSG, model="GigaChat-2") == "ок"


def test_factory_without_credentials_means_no_llm():
    assert build_llm(Settings(Env(llm_provider="gigachat", gigachat_credentials=""), {})) is None
    assert build_llm(Settings(Env(llm_provider="none"), {})) is None
    assert build_llm(Settings(Env(llm_provider="openai_compat", llm_base_url=""), {})) is None
    gate = build_llm(Settings(Env(llm_provider="ollama"), {}))
    assert gate and gate.models.main == "qwen2.5:7b-instruct"


async def test_gate_retries_rate_limit_once(monkeypatch):
    import shturman.llm.gate as gate_mod
    from shturman.llm.base import LLMError
    from shturman.llm.gate import LLMGate, ModelSet

    monkeypatch.setattr(gate_mod, "RETRY_PAUSE", 0.0)

    class Flaky:
        name = "flaky"

        def __init__(self):
            self.calls = []

        async def stream(self, messages, *, model, temperature=0.2, max_tokens=900):
            self.calls.append(model)
            if len(self.calls) == 1:
                raise LLMError("HTTP 429 Too Many Requests")
            yield "ответ"

        async def complete(self, messages, *, model, temperature=0.0, max_tokens=400):
            self.calls.append(model)
            if len(self.calls) == 1:
                raise LLMError("503 Service Unavailable")
            return "ок"

    p = Flaky()
    gate = LLMGate(p, ModelSet("main", "fast", "backup"))
    assert "".join([x async for x in gate.stream([])]) == "ответ"
    assert p.calls == ["main", "main"]                 # повтор той же модели, а не сразу запасная
    p2 = Flaky()
    assert await LLMGate(p2, ModelSet("main", "fast")).complete([]) == "ок" and p2.calls == ["fast", "fast"]


def test_explicit_course_request_ignores_exchange_rate():
    from shturman.recsys.commerce import _EXPLICIT
    assert _EXPLICIT.search("Есть ли курс по управлению командой?")
    assert not _EXPLICIT.search("Какой курс биткоина будет через год?")
    assert not _EXPLICIT.search("Какой курс доллара на завтра?")
