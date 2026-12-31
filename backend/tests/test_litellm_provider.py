"""Pure tests for the LiteLLM provider (issue #204).

No network: the Router and ``litellm.acompletion`` are replaced by a recorder
that answers one queued response or raises one queued exception; only
``test_properties_and_real_router`` builds a real ``litellm.Router`` (offline,
0.25 s). The exceptions are real litellm instances with their actual constructor
orders — ``Timeout`` takes ``model`` BEFORE ``llm_provider``, ``APIError`` its
status code first.
"""

from types import SimpleNamespace
from typing import Any

import litellm
import pytest
from pydantic import BaseModel

from app.config import Settings
from app.llm import litellm_provider as mod
from app.llm.base import LLMAuthenticationError, LLMConnectionError, LLMError, LLMRateLimitError
from app.llm.factory import create_llm_provider
from app.llm.litellm_provider import LiteLLMProvider

# Saved before the autouse fixture patches it: one test builds the real Router.
_REAL_CREATE_ROUTER = LiteLLMProvider._create_router

MSGS = [{"role": "user", "content": "hi"}]

# Explicit kwargs beat env and .env — these six are all the provider reads.
_BASE = {
    "openai_api_key": "",
    "anthropic_api_key": "",
    "azure_api_key": "",
    "azure_api_base": "",
    "llm_model": "gpt-4",
    "debug": False,
}


@pytest.fixture(autouse=True)
def _no_router(monkeypatch):
    monkeypatch.setattr(LiteLLMProvider, "_create_router", lambda self: None)


def settings(**kw):
    return Settings(**{**_BASE, **kw})


def _resp(content):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


def _wire(monkeypatch, *, answer: Any = "ok", raises: BaseException | None = None, via_router=True):
    """A provider with an openai key whose complete() reaches a recording fake."""
    seen: dict[str, Any] = {}

    async def fake(**kwargs):
        seen.update(kwargs)
        if raises is not None:
            raise raises
        return _resp(answer)

    provider = LiteLLMProvider(settings(openai_api_key="sk-o"))
    if via_router:
        provider._router = SimpleNamespace(acompletion=fake)
    else:
        provider._router = None
        monkeypatch.setattr(mod.litellm, "acompletion", fake)
    return provider, seen


class _Out(BaseModel):
    answer: str


class _StrComplete(LiteLLMProvider):
    """complete() hands back whatever it was given — a str trips the type guard."""

    answer: Any = "plain"

    async def complete(self, messages, model=None, response_format=None, **kwargs):
        return self.answer


# --- the model list -----------------------------------------------------------------------


def _names(provider):
    return [(m["model_name"], m["litellm_params"]["model"]) for m in provider._model_list]


def test_no_keys_builds_nothing():
    provider = LiteLLMProvider(settings())
    assert provider._model_list == [] and provider._router is None
    assert not provider.is_available and provider._get_available_providers() == []


def test_openai_key_lists_three_openai_models():
    provider = LiteLLMProvider(settings(openai_api_key="sk-o"))
    assert _names(provider) == [
        ("gpt-4", "openai/gpt-4"),
        ("gpt-4-turbo", "openai/gpt-4-turbo-preview"),
        ("gpt-3.5-turbo", "openai/gpt-3.5-turbo"),
    ]
    assert all(m["litellm_params"]["api_key"] == "sk-o" for m in provider._model_list)
    assert provider._get_available_providers() == ["openai"]


def test_anthropic_only_aliased_as_gpt4():
    provider = LiteLLMProvider(settings(anthropic_api_key="sk-a"))
    assert _names(provider) == [
        ("claude-3-opus", "anthropic/claude-3-opus-20240229"),
        ("claude-3-sonnet", "anthropic/claude-3-sonnet-20240229"),
        ("gpt-4", "anthropic/claude-3-sonnet-20240229"),
    ]
    assert provider._model_list[2]["litellm_params"]["api_key"] == "sk-a"
    assert provider._get_available_providers() == ["anthropic"]


def test_openai_and_anthropic_no_alias():
    provider = LiteLLMProvider(settings(openai_api_key="sk-o", anthropic_api_key="sk-a"))
    assert [n for n, _ in _names(provider)] == [
        "gpt-4",
        "gpt-4-turbo",
        "gpt-3.5-turbo",
        "claude-3-opus",
        "claude-3-sonnet",
    ]
    assert provider._get_available_providers() == ["openai", "anthropic"]


def test_anthropic_and_azure_keep_the_anthropic_gpt4_alias_only():
    provider = LiteLLMProvider(
        settings(anthropic_api_key="sk-a", azure_api_key="sk-z", azure_api_base="https://az")
    )
    assert _names(provider) == [
        ("claude-3-opus", "anthropic/claude-3-opus-20240229"),
        ("claude-3-sonnet", "anthropic/claude-3-sonnet-20240229"),
        ("gpt-4", "anthropic/claude-3-sonnet-20240229"),
        ("azure-gpt-4", "azure/gpt-4"),
    ]
    assert provider._get_available_providers() == ["anthropic", "azure"]


def test_azure_only_needs_key_and_base():
    provider = LiteLLMProvider(settings(azure_api_key="sk-z", azure_api_base="https://az"))
    assert _names(provider) == [("azure-gpt-4", "azure/gpt-4"), ("gpt-4", "azure/gpt-4")]
    for entry in provider._model_list:
        params = entry["litellm_params"]
        assert params["api_key"] == "sk-z" and params["api_base"] == "https://az"
    assert provider._get_available_providers() == ["azure"]


def test_azure_key_without_base_is_ignored_and_no_alias_beside_openai():
    alone = LiteLLMProvider(settings(azure_api_key="sk-z"))
    assert alone._model_list == [] and alone._get_available_providers() == []
    beside = LiteLLMProvider(
        settings(openai_api_key="sk-o", azure_api_key="sk-z", azure_api_base="https://az")
    )
    assert [n for n, _ in _names(beside)] == [
        "gpt-4",
        "gpt-4-turbo",
        "gpt-3.5-turbo",
        "azure-gpt-4",
    ]
    assert beside._get_available_providers() == ["openai", "azure"]


def test_properties_and_real_router():
    provider = LiteLLMProvider(settings(openai_api_key="sk-o", llm_model="gpt-4-turbo"))
    assert provider.name == "litellm" and provider.default_model == "gpt-4-turbo"
    router = _REAL_CREATE_ROUTER(provider)
    assert isinstance(router, litellm.Router)
    assert [m["model_name"] for m in router.model_list] == ["gpt-4", "gpt-4-turbo", "gpt-3.5-turbo"]
    assert _REAL_CREATE_ROUTER(LiteLLMProvider(settings())) is None


# --- complete() ---------------------------------------------------------------------------


async def test_complete_without_providers_raises_before_any_call(monkeypatch):
    calls: list[dict[str, Any]] = []

    async def fake(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(mod.litellm, "acompletion", fake)
    provider = LiteLLMProvider(settings())
    with pytest.raises(LLMError, match="No LLM providers configured") as info:
        await provider.complete(MSGS)
    assert info.value.model is None and calls == []


async def test_complete_goes_through_the_router(monkeypatch):
    async def boom(**kwargs):
        raise AssertionError("the direct acompletion must not run while a Router exists")

    monkeypatch.setattr(mod.litellm, "acompletion", boom)
    provider, seen = _wire(monkeypatch, answer="hello")
    assert await provider.complete(MSGS) == "hello"
    assert seen == {"model": "gpt-4", "messages": MSGS, "timeout": 60.0}


async def test_complete_falls_back_to_direct_acompletion_without_router(monkeypatch):
    provider, seen = _wire(monkeypatch, answer="direct", via_router=False)
    assert provider._router is None
    assert await provider.complete(MSGS) == "direct"
    assert seen == {"model": "gpt-4", "messages": MSGS, "timeout": 60.0}


async def test_complete_passes_model_timeout_and_extra_kwargs(monkeypatch):
    provider, seen = _wire(monkeypatch)
    await provider.complete(MSGS, model="gpt-4-turbo", timeout=5, temperature=0.2)
    assert seen == {"model": "gpt-4-turbo", "messages": MSGS, "timeout": 5, "temperature": 0.2}


async def test_complete_empty_content_is_an_error(monkeypatch):
    provider, _ = _wire(monkeypatch, answer=None)
    with pytest.raises(LLMError, match="LLM returned empty content") as info:
        await provider.complete(MSGS)
    assert info.value.model == "gpt-4" and info.value.provider == "litellm"


async def test_complete_structured_parse(monkeypatch):
    provider, seen = _wire(monkeypatch, answer='{"answer": "x"}')
    assert await provider.complete(MSGS, response_format=_Out) == _Out(answer="x")
    assert seen["response_format"] == {"type": "json_object"}


async def test_complete_structured_parse_failure(monkeypatch):
    provider, _ = _wire(monkeypatch, answer="not json")
    with pytest.raises(LLMError, match="Failed to parse LLM response as _Out") as info:
        await provider.complete(MSGS, response_format=_Out)
    assert info.value.model == "gpt-4"


async def test_complete_structured_wrapper_and_its_type_guard():
    provider = _StrComplete(settings())
    with pytest.raises(LLMError, match="Expected _Out, got str"):
        await provider.complete_structured(MSGS, _Out)
    provider.answer = _Out(answer="x")
    assert await provider.complete_structured(MSGS, _Out) == _Out(answer="x")


@pytest.mark.parametrize(
    "raises, cls, prefix",
    [
        (
            litellm.AuthenticationError("bad key", "openai", "gpt-4"),
            LLMAuthenticationError,
            "Authentication failed: ",
        ),
        (
            litellm.RateLimitError("slow down", "openai", "gpt-4"),
            LLMRateLimitError,
            "Rate limit exceeded: ",
        ),
        (
            litellm.APIConnectionError("no route", "openai", "gpt-4"),
            LLMConnectionError,
            "Connection error: ",
        ),
        (
            litellm.Timeout("60s", "gpt-4", "openai"),
            LLMConnectionError,
            "Connection error: ",
        ),  # model FIRST
        (litellm.APIError(500, "boom", "openai", "gpt-4"), LLMError, "API error: "),
        (RuntimeError("weird"), LLMError, "Unexpected error: "),
    ],
)
async def test_complete_maps_provider_errors(monkeypatch, raises, cls, prefix):
    provider, _ = _wire(monkeypatch, raises=raises)
    with pytest.raises(LLMError) as info:
        await provider.complete(MSGS, model="gpt-4-turbo")
    e = info.value
    assert type(e) is cls and e.message.startswith(prefix)
    assert e.provider == "litellm" and e.model == "gpt-4-turbo"
    assert e.__cause__ is raises


async def test_complete_reraises_our_own_errors_untouched(monkeypatch):
    boom = LLMError("ours")
    provider, _ = _wire(monkeypatch, raises=boom)
    with pytest.raises(LLMError) as info:
        await provider.complete(MSGS)
    assert info.value is boom


# --- the factory --------------------------------------------------------------------------


def test_factory_builds_litellm_case_insensitively_and_rejects_the_rest():
    built = create_llm_provider(settings(llm_provider="LiteLLM"))
    assert isinstance(built, LiteLLMProvider) and built.name == "litellm"
    with pytest.raises(ValueError, match="Unknown LLM provider: groq"):
        create_llm_provider(settings(llm_provider="GROQ"))
