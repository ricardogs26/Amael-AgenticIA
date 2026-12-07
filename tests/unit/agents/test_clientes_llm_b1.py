"""Pipeline interactivo (planner, executor, supervisor, chat rápido) usa la fábrica de LLM."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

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
from agents.devops import camael_analyzer  # noqa: E402
from agents.executor import batch_runner  # noqa: E402
from agents.planner import agent as planner_agent  # noqa: E402
from agents.productivity import commitment_extractor, event_extractor  # noqa: E402
from agents.reception import receptionist  # noqa: E402
from agents.scheduler import agent as scheduler_agent  # noqa: E402
from agents.sre import reporter  # noqa: E402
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
    monkeypatch.setattr(reporter, "_postmortem_llm", None)
    monkeypatch.setattr(camael_analyzer, "_analyzer_llm", None)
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


def test_texto_acepta_str_y_mensaje():
    assert reporter._texto("hola") == "hola"
    assert reporter._texto(AIMessage(content="hola")) == "hola"
    assert reporter._texto(AIMessage(content=["a", {"type": "text", "text": "b"}])) == "ab"


def test_postmortem_es_modelo_de_chat_en_gpu_aunque_haya_tier_profundo(settings, monkeypatch):
    monkeypatch.setattr(settings, "ollama_deep_url", "http://cpu:11434")
    monkeypatch.setattr(settings, "llm_model_deep", "profundo:30b")
    llm = reporter._get_postmortem_llm()
    assert llm.model == settings.llm_model
    assert llm.base_url == settings.ollama_base_url
    assert llm.client_kwargs == {"timeout": reporter.POSTMORTEM_TIMEOUT_S}
    assert llm.temperature == 0.25


def test_analizador_sin_tier_profundo(settings, monkeypatch):
    monkeypatch.setattr(settings, "ollama_deep_url", "")
    llm = camael_analyzer._get_analyzer_llm()
    assert llm.model == settings.llm_model
    assert llm.base_url == settings.ollama_base_url
    assert (llm.num_predict, llm.reasoning, llm.temperature) == (4096, False, 0)
    assert llm.client_kwargs == {"timeout": 120}


def test_analizador_con_tier_profundo(settings, monkeypatch):
    monkeypatch.setattr(settings, "ollama_deep_url", "http://cpu:11434")
    monkeypatch.setattr(settings, "llm_model_deep", "profundo:30b")
    llm = camael_analyzer._get_analyzer_llm()
    assert (llm.model, llm.base_url) == ("profundo:30b", "http://cpu:11434")
    assert (llm.num_predict, llm.reasoning, llm.temperature) == (4096, False, 0)
    assert llm.client_kwargs == {"timeout": 300}


def test_postmortem_extrae_json_de_un_mensaje_de_chat(monkeypatch):
    class _Chat:
        def invoke(self, prompt):
            return AIMessage(content='texto {"impact": "x", "timeline": "y"} fin')

    monkeypatch.setattr(reporter, "_get_postmortem_llm", lambda: _Chat())
    assert reporter._generate_postmortem_sync({"incident_key": "k"}) == {
        "impact": "x", "timeline": "y",
    }


def test_postmortem_extrae_json_de_un_str(monkeypatch):
    class _Plano:
        def invoke(self, prompt):
            return '{"impact": "x"}'

    monkeypatch.setattr(reporter, "_get_postmortem_llm", lambda: _Plano())
    assert reporter._generate_postmortem_sync({"incident_key": "k"}) == {"impact": "x"}


@pytest.mark.parametrize("rel", [
    "agents/sre/reporter.py",
    "agents/devops/camael_analyzer.py",
])
def test_fuente_postmortem_y_analizador_sin_langchain_ollama(rel):
    assert "langchain_ollama" not in (RAIZ / rel).read_text()
