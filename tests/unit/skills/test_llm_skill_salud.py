"""La revisión de salud del LLM por /v1 pregunta la lista de modelos; no genera texto."""
from __future__ import annotations

import asyncio
import os
import sys

import pytest

for _k, _v in {
    "INTERNAL_API_SECRET": "x" * 32,
    "JWT_SECRET_KEY": "x" * 32,
    "SESSION_SECRET_KEY": "x" * 32,
    "POSTGRES_PASSWORD": "test-password",
    "MINIO_ACCESS_KEY": "test-access",
    "MINIO_SECRET_KEY": "test-secret",
}.items():
    os.environ.setdefault(_k, _v)

from skills.llm import skill as llm_skill  # noqa: E402


class _Resp:
    def __init__(self, status, data):
        self.status_code, self._data = status, data

    def json(self):
        return self._data


@pytest.fixture
def por_v1(monkeypatch):
    import config.settings  # noqa: F401

    s = sys.modules["config.settings"].settings
    monkeypatch.setattr(s, "llm_provider", "openai")
    monkeypatch.setattr(s, "llm_base_url", "http://servidor-local:8080/v1/")
    monkeypatch.setattr(s, "llm_model", "gemma4-uncensored-amael:latest")
    monkeypatch.setattr(llm_skill, "_get_llm", lambda: pytest.fail("la salud no debe generar texto"))


def _salud(monkeypatch, status, ids):
    import requests

    vistas = []

    def get(url, timeout=None, **_):
        vistas.append(url)
        return _Resp(status, {"object": "list", "data": [{"id": i} for i in ids]})

    monkeypatch.setattr(requests, "get", get)
    return asyncio.run(llm_skill.LLMSkill().health_check()), vistas


def test_sano_si_el_modelo_esta_en_la_lista(por_v1, monkeypatch):
    sano, vistas = _salud(monkeypatch, 200, ["otro:1b", "gemma4-uncensored-amael:latest"])
    assert sano is True and vistas == ["http://servidor-local:8080/v1/models"]


def test_no_sano_si_falta_el_modelo_o_el_servidor_falla(por_v1, monkeypatch):
    assert _salud(monkeypatch, 200, ["otro:1b"])[0] is False
    assert _salud(monkeypatch, 503, [])[0] is False
