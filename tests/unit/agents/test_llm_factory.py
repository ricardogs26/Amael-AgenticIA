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


# ── Camino openai (`/v1` de Ollama o llama-server) ────────────────────────────

@pytest.fixture
def openai(monkeypatch, settings):
    pytest.importorskip("langchain_openai")
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "llm_base_url", "http://servidor-local:8080/v1")
    monkeypatch.setattr(settings, "llm_api_key", None)
    monkeypatch.setattr(settings, "llm_model", "modelo-local")


def _cuerpo(llm) -> dict:
    """Lo que viajaría en la petición, sin los mensajes."""
    cuerpo = dict(llm._get_request_payload("hola"))
    cuerpo.pop("messages", None)
    return cuerpo


def test_openai_usa_la_url_y_el_modelo_configurados(openai):
    llm = get_chat_llm(temperature=0.25, timeout=45)
    assert type(llm).__name__ == "ChatOpenAI"
    assert llm.openai_api_base == "http://servidor-local:8080/v1"
    assert llm.model_name == "modelo-local"
    assert llm.temperature == 0.25 and llm.request_timeout == 45


def test_openai_sin_llave_no_truena_y_no_reintenta(openai):
    llm = get_chat_llm()
    assert llm.openai_api_key.get_secret_value() == "sin-llave"
    assert llm.max_retries == 0


def test_openai_reasoning_false_manda_effort_none(openai):
    assert _cuerpo(get_chat_llm(reasoning=False))["reasoning_effort"] == "none"


def test_openai_sin_reasoning_no_manda_effort(openai):
    assert "reasoning_effort" not in _cuerpo(get_chat_llm())
    assert "reasoning_effort" not in _cuerpo(get_chat_llm(reasoning=True))


def test_openai_json_pide_response_format_en_el_cuerpo(openai):
    """En el cuerpo y no como argumento del modelo: así el stream conserva el conteo de tokens."""
    llm = get_chat_llm(fmt="json")
    assert llm.extra_body == {"response_format": {"type": "json_object"}}
    assert "response_format" not in _cuerpo(llm) and not llm.model_kwargs
    assert get_chat_llm().extra_body is None


def test_openai_va_por_stream_con_conteo_de_tokens(openai):
    """Como el cliente nativo: el timeout cuenta el silencio entre fragmentos, no la respuesta entera."""
    llm = get_chat_llm()
    assert llm.streaming is True and llm.stream_usage is True


def test_openai_max_tokens_viaja_como_max_tokens(openai):
    """Ollama ignora `max_completion_tokens`: el tope tiene que ir en `max_tokens`."""
    llm = get_chat_llm(max_tokens=512)
    assert llm.extra_body == {"max_tokens": 512}
    assert get_chat_llm().extra_body is None


def test_openai_sin_url_falla_en_vez_de_salir_a_internet(openai, monkeypatch, settings):
    monkeypatch.setattr(settings, "llm_base_url", None)
    with pytest.raises(ValueError, match="LLM_BASE_URL"):
        get_chat_llm()


def test_ollama_no_usa_llm_base_url(monkeypatch, settings):
    monkeypatch.setattr(settings, "llm_base_url", "http://servidor-local:8080/v1")
    llm = get_chat_llm()
    assert type(llm).__name__ == "ChatOllama" and llm.base_url == settings.ollama_base_url


def test_openai_la_peticion_real_lleva_lo_traducido(openai, monkeypatch, settings):
    """Lo que sale por el cable: `max_tokens` (no `max_completion_tokens`), effort y formato.

    Contra un servidor HTTP local y no con respx: el SDK de openai usa httpx2, que respx no intercepta.
    """
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    recibido: dict = {}

    def trozo(delta=None, fin=None, uso=None):
        d = {"id": "x", "object": "chat.completion.chunk", "created": 0, "model": "modelo-local",
             "choices": [] if delta is None and fin is None else
                        [{"index": 0, "delta": delta or {}, "finish_reason": fin}]}
        if uso:
            d["usage"] = uso
        return f"data: {json.dumps(d)}\n\n"

    flujo = (trozo({"role": "assistant", "content": '{"ok":'}) + trozo({"content": " true}"})
             + trozo({}, fin="stop")
             + trozo(uso={"prompt_tokens": 5, "completion_tokens": 4, "total_tokens": 9})
             + "data: [DONE]\n\n").encode()

    class Falso(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            recibido["ruta"] = self.path
            recibido["cuerpo"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(flujo)))
            self.end_headers()
            self.wfile.write(flujo)

        def log_message(self, *a):
            pass

    servidor = HTTPServer(("127.0.0.1", 0), Falso)
    threading.Thread(target=servidor.serve_forever, daemon=True).start()
    try:
        monkeypatch.setattr(settings, "llm_base_url", f"http://127.0.0.1:{servidor.server_port}/v1")
        r = get_chat_llm(temperature=0, timeout=10, reasoning=False, fmt="json", max_tokens=512,
                         keep_alive=-1).invoke("hola")
    finally:
        servidor.shutdown()
    cuerpo = recibido["cuerpo"]
    assert recibido["ruta"] == "/v1/chat/completions"
    assert cuerpo["max_tokens"] == 512 and "max_completion_tokens" not in cuerpo
    assert cuerpo["reasoning_effort"] == "none"
    assert cuerpo["response_format"] == {"type": "json_object"}
    assert "keep_alive" not in cuerpo
    assert cuerpo["model"] == "modelo-local" and cuerpo["temperature"] == 0
    assert cuerpo["stream"] is True and cuerpo["stream_options"] == {"include_usage": True}
    assert r.content == '{"ok": true}' and r.usage_metadata["output_tokens"] == 4


def test_openai_model_override(openai):
    assert get_chat_llm(model="otro").model_name == "otro"


def test_openai_no_comparte_instancia_con_ollama(openai, monkeypatch, settings):
    por_v1 = get_chat_llm(temperature=0)
    monkeypatch.setattr(settings, "llm_provider", "ollama")
    assert type(get_chat_llm(temperature=0)).__name__ == "ChatOllama"
    assert type(por_v1).__name__ == "ChatOpenAI"


def test_tier_profundo_sigue_en_ollama_con_provider_openai(openai, monkeypatch, settings):
    monkeypatch.setattr(settings, "ollama_deep_url", "http://ollama-cpu:11434")
    monkeypatch.setattr(settings, "llm_model_deep", "profundo:30b")
    llm = get_chat_llm(tier="deep")
    assert type(llm).__name__ == "ChatOllama" and llm.model == "profundo:30b"


def test_temperatura_del_modelo_es_la_del_modelfile():
    assert llm_factory.TEMPERATURA_MODELO == 0.25
