"""Pipeline interactivo (planner, executor, supervisor, chat rápido) usa la fábrica de LLM."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

# Env mínimo para que config.settings valide (mismo patrón que test_llm_factory).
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
from agents.executor import batch_runner  # noqa: E402
from agents.planner import agent as planner_agent  # noqa: E402
from agents.productivity import commitment_extractor, event_extractor  # noqa: E402
from agents.reception import receptionist  # noqa: E402
from agents.scheduler import agent as scheduler_agent  # noqa: E402
from agents.supervisor import quality_scorer  # noqa: E402
from orchestration import fast_chat  # noqa: E402

RAIZ = Path(__file__).resolve().parents[3]


@pytest.fixture
def settings():
    """El objeto vigente: otros tests recargan config.settings y dejan viejo un import directo."""
    import config.settings  # noqa: F401

    return sys.modules["config.settings"].settings


@pytest.fixture(autouse=True)
def _singletons_limpios(monkeypatch, settings):
    llm_factory._chat_cache.clear()
    monkeypatch.setattr(settings, "llm_provider", "ollama")
    monkeypatch.setattr(planner_agent, "_llm", None)
    monkeypatch.setattr(batch_runner, "_llm_reasoning", None)
    monkeypatch.setattr(quality_scorer, "_chat_llm", None)
    monkeypatch.setattr(fast_chat, "_fast_llm", None)
    yield
    llm_factory._chat_cache.clear()


def test_planner_usa_valores_de_hoy(settings):
    llm = planner_agent._get_llm()
    assert llm.model == settings.llm_model
    assert llm.base_url == settings.ollama_base_url
    assert llm.temperature == 0.25 and llm.reasoning is False
    assert llm.client_kwargs == {"timeout": 60}
    assert not llm.format  # ChatOllama no fija format por omisión


def test_executor_razona_por_omision(settings):
    llm = batch_runner._get_llm_reasoning()
    assert llm.model == settings.llm_model
    assert llm.base_url == settings.ollama_base_url
    assert llm.reasoning is None and llm.temperature == 0.25
    assert llm.client_kwargs == {"timeout": batch_runner._LLM_REASONING_TIMEOUT}


def test_supervisor_temperatura_cero(settings):
    llm = quality_scorer._get_llm()
    assert llm.model == settings.llm_model
    assert llm.base_url == settings.ollama_base_url
    assert llm.temperature == 0
    assert llm.client_kwargs == {"timeout": 60}


def test_fast_chat_modelo_chico(settings):
    llm = fast_chat._get_fast_llm()
    assert (llm.model, llm.num_predict, llm.keep_alive) == (settings.llm_model_fast, 512, -1)
    assert llm.temperature == 0.6 and llm.reasoning is False
    assert llm.client_kwargs == {"timeout": 30}
    assert llm.base_url == settings.ollama_base_url


def test_los_singletons_se_conservan():
    assert planner_agent._get_llm() is planner_agent._get_llm()
    assert fast_chat._get_fast_llm() is fast_chat._get_fast_llm()


@pytest.mark.parametrize("rel", [
    "agents/planner/agent.py",
    "agents/executor/batch_runner.py",
    "agents/supervisor/quality_scorer.py",
    "orchestration/fast_chat.py",
])
def test_fuente_sin_langchain_ollama(rel):
    assert "langchain_ollama" not in (RAIZ / rel).read_text()


# ── Extractores con JSON ────────────────────────────────────────────────────

@pytest.mark.parametrize("mod, temperatura, timeout, modelo", [
    (commitment_extractor, 0.0, "_LLM_TIMEOUT_S", "_MODEL"),
    (event_extractor, 0.0, "_LLM_TIMEOUT_S", "_MODEL"),
    (scheduler_agent, 0.1, "_LLM_TIMEOUT_S", "_MODEL"),
])
def test_extractores_json_usan_valores_de_hoy(settings, mod, temperatura, timeout, modelo):
    llm = mod._get_llm()
    assert llm.model == getattr(mod, modelo)
    assert llm.base_url == settings.ollama_base_url
    assert llm.temperature == temperatura
    assert llm.reasoning is False
    assert llm.format == "json"
    assert llm.client_kwargs == {"timeout": getattr(mod, timeout)}


def test_recepcionista_usa_modelo_rapido_en_json(settings):
    llm = receptionist._get_llm()
    assert llm.model == settings.llm_model_fast
    assert llm.base_url == settings.ollama_base_url
    assert llm.temperature == 0.3 and llm.reasoning is False
    assert llm.format == "json"
    assert llm.client_kwargs == {"timeout": receptionist.LLM_TIMEOUT_S}


@pytest.mark.parametrize("rel", [
    "agents/productivity/commitment_extractor.py",
    "agents/productivity/event_extractor.py",
    "agents/reception/receptionist.py",
    "agents/scheduler/agent.py",
])
def test_fuente_extractores_sin_langchain_ollama(rel):
    assert "langchain_ollama" not in (RAIZ / rel).read_text()
