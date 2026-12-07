"""B4: las llamadas HTTP directas al LLM (visión, precarga, salud) siguen a la fábrica: /v1 o nativa."""
from __future__ import annotations

import asyncio
import base64
import io
import json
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

from agents.base.llm_factory import llm_v1_base  # noqa: E402

PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 40).decode()
JPG = base64.b64encode(b"\xff\xd8\xff\xe0" + b"\x00" * 40).decode()


@pytest.fixture
def settings():
    import config.settings  # noqa: F401

    return sys.modules["config.settings"].settings


@pytest.fixture
def nativo(monkeypatch, settings):
    monkeypatch.setattr(settings, "llm_provider", "ollama")
    monkeypatch.setattr(settings, "llm_base_url", "http://no-se-usa:1/v1")
    monkeypatch.setattr(settings, "ollama_base_url", "http://ollama:11434")


@pytest.fixture
def v1(monkeypatch, settings):
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "llm_base_url", "http://servidor:11434/v1/")
    monkeypatch.setattr(settings, "ollama_base_url", "http://ollama:11434")


@pytest.fixture
def red(monkeypatch):
    """Captura cada urlopen y responde con lo que se le deje en `red.respuesta`."""
    import urllib.request

    class Red:
        vistas: list = []
        respuesta: dict = {}

    def urlopen(req, timeout=None):
        url = req if isinstance(req, str) else req.full_url
        cuerpo = None if isinstance(req, str) or req.data is None else json.loads(req.data)
        Red.vistas.append((url, cuerpo))
        return io.BytesIO(json.dumps(Red.respuesta).encode())

    Red.vistas = []
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return Red


def test_llm_v1_base_sigue_al_proveedor(nativo, monkeypatch, settings):
    assert llm_v1_base() is None
    monkeypatch.setattr(settings, "llm_provider", "openai")
    assert llm_v1_base() == "http://no-se-usa:1/v1"
    monkeypatch.setattr(settings, "llm_base_url", None)
    assert llm_v1_base() is None


def test_mime_de_imagen():
    from interfaces.api.routers.chat import _mime_de_imagen

    assert _mime_de_imagen(PNG) == "image/png"
    assert _mime_de_imagen(JPG) == "image/jpeg"
    assert _mime_de_imagen("esto no es base64 !!") == "image/jpeg"


def test_vision_por_v1_manda_data_uri(v1, red, settings):
    from interfaces.api.routers.chat import _analyze_image

    red.respuesta = {"choices": [{"message": {"content": "un gato"}}]}
    assert asyncio.run(_analyze_image(PNG, "¿qué ves?")) == "un gato"
    url, cuerpo = red.vistas[-1]
    assert url == "http://servidor:11434/v1/chat/completions"
    assert cuerpo["model"] == settings.llm_vision_model and cuerpo["stream"] is False
    partes = cuerpo["messages"][0]["content"]
    assert partes[0] == {"type": "text", "text": "¿qué ves?"}
    assert partes[1]["image_url"]["url"] == f"data:image/png;base64,{PNG}"


def test_vision_nativa_no_cambia(nativo, red):
    from interfaces.api.routers.chat import _analyze_image

    red.respuesta = {"message": {"content": "un perro"}}
    assert asyncio.run(_analyze_image(JPG, "¿qué ves?")) == "un perro"
    url, cuerpo = red.vistas[-1]
    assert url == "http://ollama:11434/api/chat"
    assert cuerpo["messages"][0] == {"role": "user", "content": "¿qué ves?", "images": [JPG]}


def test_vision_sin_texto_avisa(v1, red):
    from interfaces.api.routers.chat import _analyze_image

    red.respuesta = {"choices": []}
    assert asyncio.run(_analyze_image(PNG, "x")) == "No pude interpretar la imagen."


def test_salud_pregunta_models_por_v1_y_tags_por_nativa(v1, red, monkeypatch, settings):
    from observability import health

    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama:11434")
    assert asyncio.run(health._check_ollama()).healthy is True
    assert red.vistas[-1][0] == "http://servidor:11434/v1/models"
    monkeypatch.setattr(settings, "llm_provider", "ollama")
    assert asyncio.run(health._check_ollama()).healthy is True
    assert red.vistas[-1][0] == "http://ollama:11434/api/tags"
