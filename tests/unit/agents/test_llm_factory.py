"""Pruebas de la fábrica de LLM: model, max_tokens y keep_alive por llamada."""
from __future__ import annotations

import os
import sys

import pytest

# Env mínimo para que config.settings valide (mismo patrón que test_jwt_auth).
for _k, _v in {
    "INTERNAL_API_SECRET": "x" * 32,
    "JWT_SECRET_KEY": "x" * 32,
    "SESSION_SECRET_KEY": "x" * 32,
    "POSTGRES_PASSWORD": "test-password",
    "MINIO_ACCESS_KEY": "test-access",
    "MINIO_SECRET_KEY": "test-secret",
}.items():
    os.environ.setdefault(_k, _v)

from agents.base import llm_factory  # noqa: E402
from agents.base.llm_factory import get_chat_llm  # noqa: E402


@pytest.fixture
def settings():
    """El objeto vigente: otros tests recargan config.settings y dejan viejo un import directo."""
    import config.settings  # noqa: F401

    return sys.modules["config.settings"].settings


@pytest.fixture(autouse=True)
def _cache_limpia(monkeypatch, settings):
    llm_factory._chat_cache.clear()
    monkeypatch.setattr(settings, "llm_provider", "ollama")
    yield
    llm_factory._chat_cache.clear()


def test_model_override():
    llm = get_chat_llm(model="otro:1b")
    assert llm.model == "otro:1b"


def test_sin_model_usa_el_de_settings(monkeypatch, settings):
    monkeypatch.setattr(settings, "llm_model", "base:9b")
    assert get_chat_llm().model == "base:9b"


def test_max_tokens_y_keep_alive_llegan_a_ollama():
    llm = get_chat_llm(max_tokens=512, keep_alive=-1)
    assert llm.num_predict == 512 and llm.keep_alive == -1


def test_sin_pedirlos_no_se_mandan():
    llm = get_chat_llm()
    assert llm.num_predict is None and llm.keep_alive is None


def test_la_cache_distingue_los_parametros_nuevos():
    assert get_chat_llm(max_tokens=512) is not get_chat_llm(max_tokens=4096)
    assert get_chat_llm(model="a") is not get_chat_llm(model="b")
    assert get_chat_llm(max_tokens=512) is get_chat_llm(max_tokens=512)


def test_tier_profundo_ignora_model(monkeypatch, settings):
    monkeypatch.setattr(settings, "ollama_deep_url", "http://cpu:11434")
    monkeypatch.setattr(settings, "llm_model_deep", "profundo:30b")
    llm = get_chat_llm(tier="deep", model="otro:1b", timeout=120)
    assert llm.model == "profundo:30b" and llm.base_url == "http://cpu:11434"
    assert llm.client_kwargs == {"timeout": 300}
