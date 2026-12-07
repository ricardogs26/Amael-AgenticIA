"""
LLMFactory — único punto de construcción de instancias LLM y Embeddings.

Providers chat soportados:
  ollama     → ChatOllama    (default — requiere OLLAMA_BASE_URL)
  openai     → ChatOpenAI    (servidor compatible en LLM_BASE_URL: `/v1` de Ollama o llama-server)
  groq       → ChatGroq      (requiere LLM_API_KEY)
  gemini     → ChatGoogleGenerativeAI (requiere LLM_API_KEY)
  anthropic  → ChatAnthropic (requiere LLM_API_KEY)

Providers embeddings soportados:
  ollama     → OllamaEmbeddings            (default — 768 dims con nomic-embed-text)
  openai     → OpenAIEmbeddings            (requiere LLM_API_KEY o EMBED_API_KEY)
  google     → GoogleGenerativeAIEmbeddings (requiere EMBED_API_KEY — 768 dims, sin re-indexar)

Variables de entorno:
  LLM_PROVIDER   — proveedor de chat       (default: "ollama")
  LLM_MODEL      — modelo de chat          (default: "qwen2.5:14b")
  LLM_API_KEY    — API key cloud           (requerido si provider != ollama)
  LLM_BASE_URL   — URL base opcional       (para OpenAI-compatible / llm-adapter)
  EMBED_PROVIDER — proveedor de embeddings (default: igual a LLM_PROVIDER)
  EMBED_MODEL    — modelo de embeddings    (default: LLM_EMBED_MODEL)
  EMBED_API_KEY  — API key embeddings      (default: LLM_API_KEY)

Uso:
    from agents.base.llm_factory import get_chat_llm, get_embeddings

    llm      = get_chat_llm()             # temperatura por defecto
    llm_zero = get_chat_llm(temperature=0) # determinístico (supervisor)
    emb      = get_embeddings()
"""
from __future__ import annotations

import logging
import threading
from typing import Any

logger = logging.getLogger("agents.base.llm_factory")

# Cache de instancias: una por combinación de argumentos (ver `key` en get_chat_llm).
_chat_cache: dict[tuple, Any] = {}
_chat_lock = threading.Lock()

# Singleton de embeddings
_embed_instance: Any = None
_embed_lock = threading.Lock()


# Timeout mínimo del tier profundo. El modelo corre en CPU (~16.7 tok/s) y su
# carga en frío desde disco toma ~28.6 s, así que los 90 s de la ruta normal se
# quedan cortos para cualquier generación mediana.
_DEEP_TIMEOUT_S = 300

# Temperatura que fija el Modelfile de producción. Los sitios que antes no pasaban
# ninguna (y por eso corrían con esta) la piden explícita: sin argumento, la fábrica
# usa 0.7. llama-server no lee Modelfile, así que el valor tiene que viajar en la llamada.
TEMPERATURA_MODELO = 0.25


def llm_v1_base() -> str | None:
    """URL base `/v1` si el chat va por un servidor compatible con OpenAI; None si va por la API nativa de Ollama.

    Lo usan las llamadas HTTP directas (visión, precarga, salud), que no pasan por un
    cliente de LangChain, para decidir a qué API hablarle con la misma regla que la fábrica.
    """
    from config.settings import settings

    if settings.llm_provider.lower() == "openai" and settings.llm_base_url:
        return settings.llm_base_url.rstrip("/")
    return None


def get_chat_llm(
    temperature: float | None = None,
    timeout: int = 90,
    tier: str = "default",
    reasoning: bool | None = None,
    fmt: str | None = None,
    model: str | None = None,
    max_tokens: int | None = None,
    keep_alive: int | str | None = None,
) -> Any:
    """
    Retorna una instancia de BaseChatModel cacheada según la configuración activa.

    Args:
        temperature: Override de temperatura. None usa el default del provider (0.7).
        timeout:     Timeout en segundos para llamadas LLM (default 90s).
        reasoning:   `False` apaga el thinking de qwen3. Para respuestas que
                     DEBEN ser JSON es obligatorio: razonando, el modelo agota
                     la generación pensando y devuelve `content` VACÍO (medido
                     el 14-ago-2026 en el plan diario: 83 s y cero caracteres).
                     `None` deja el default del modelo. OJO: el campo de
                     ChatOllama se llama `reasoning`; `think` es el nombre de la
                     API de Ollama y langchain lo DESCARTA en silencio.
        fmt:         `"json"` fuerza salida JSON del modelo.
        model:       Modelo a usar. None usa `settings.llm_model`. Se ignora si el
                     tier "deep" está activo (ese tier fija su propio modelo).
        max_tokens:  Tope de tokens generados (Ollama: `num_predict`; openai:
                     `max_tokens` en el cuerpo). None no lo manda. groq, gemini y
                     anthropic lo ignoran.
        keep_alive:  Cuánto mantiene Ollama el modelo en memoria (p. ej. -1 o "5m").
                     None no lo manda. Solo existe en el camino nativo de Ollama.
        tier:        "default" → instancia GPU (ruta interactiva).
                     "deep"    → instancia ollama-cpu, para trabajo asíncrono que
                                 no debe desalojar el modelo interactivo de la
                                 VRAM. Si OLLAMA_DEEP_URL / LLM_DEEP_MODEL no
                                 están configuradas, cae de vuelta a "default".

    Returns:
        Instancia de BaseChatModel compatible con LangChain.
    """
    from config.settings import settings

    provider = settings.llm_provider.lower()
    model = model or settings.llm_model
    # Con provider openai la URL es la del servidor compatible (LLM_BASE_URL).
    base_url = settings.llm_base_url if provider == "openai" else settings.ollama_base_url

    if tier == "deep":
        if settings.ollama_deep_url and settings.llm_model_deep:
            # El tier profundo es siempre Ollama local, con independencia del
            # provider configurado para la ruta normal.
            provider = "ollama"
            model = settings.llm_model_deep
            base_url = settings.ollama_deep_url
            timeout = max(timeout, _DEEP_TIMEOUT_S)
        else:
            logger.debug(
                "[llm_factory] tier='deep' pedido pero OLLAMA_DEEP_URL/"
                "LLM_DEEP_MODEL no configuradas — usando la instancia normal."
            )

    temp = temperature if temperature is not None else 0.7

    # base_url va en la clave: dos tiers pueden compartir nombre de modelo.
    key = (provider, model, base_url, temp, timeout, reasoning, fmt, max_tokens, keep_alive)
    if key not in _chat_cache:
        with _chat_lock:
            if key not in _chat_cache:
                instance = _build_chat_llm(
                    provider, model, temp, timeout, settings, base_url, reasoning, fmt,
                    max_tokens, keep_alive,
                )
                _chat_cache[key] = instance
                logger.info(
                    f"[llm_factory] Chat LLM inicializado: provider={provider} "
                    f"model={model} base_url={base_url} temp={temp} "
                    f"timeout={timeout}s tier={tier}"
                )
    return _chat_cache[key]


def _build_chat_llm(
    provider: str,
    model: str,
    temperature: float,
    timeout: int,
    settings: Any,
    base_url: str | None = None,
    reasoning: bool | None = None,
    fmt: str | None = None,
    max_tokens: int | None = None,
    keep_alive: int | str | None = None,
) -> Any:
    if provider == "openai":
        from langchain_openai import ChatOpenAI

        # Camino para servidores locales compatibles con OpenAI (el `/v1` de Ollama,
        # llama-server). Traduce los mismos parámetros que el camino nativo:
        #   reasoning=False → reasoning_effort="none" (en `/v1`, Ollama ignora `think`).
        #   fmt="json"      → response_format json_object, en el cuerpo.
        #   max_tokens      → `max_tokens` en el cuerpo. ChatOpenAI manda
        #                     `max_completion_tokens`, que Ollama ignora: medido el
        #                     7-dic-2026, un tope de 8 generó 194 tokens.
        #   keep_alive      → no existe en `/v1`; se ignora.
        # max_retries=0: el cliente nativo no reintenta y los llamadores ya manejan
        # el timeout; con reintentos, un timeout de 90 s se volvería de 270 s.
        # streaming=True: el cliente nativo recibe por fragmentos y su timeout solo
        # cuenta el silencio entre ellos. Sin stream, `/v1` corta la respuesta completa
        # al llegar al límite (medido el 7-dic-2026: timeout=2 → nativo termina en
        # 32.6 s, `/v1` sin stream corta a los 2.0 s). Con stream se comportan igual.
        # stream_usage=True conserva el conteo de tokens (`usage_metadata`).
        kwargs: dict[str, Any] = dict(
            model=model,
            temperature=temperature,
            timeout=timeout,
            max_retries=0,
            streaming=True,
            stream_usage=True,
            # Los servidores locales no piden llave, pero el cliente exige una.
            api_key=settings.llm_api_key or "sin-llave",
        )
        # Sin URL, ChatOpenAI mandaría cada prompt a api.openai.com (con datos de
        # los usuarios) y solo después regresaría un 401. Mejor fallar aquí.
        if not base_url:
            raise ValueError(
                "LLM_PROVIDER=openai requiere LLM_BASE_URL (p. ej. http://ollama-service:11434/v1)"
            )
        kwargs["base_url"] = base_url
        if reasoning is False:
            kwargs["reasoning_effort"] = "none"
        # Los dos van en el cuerpo. `response_format` como argumento del modelo manda
        # la llamada por otro camino de langchain que, con stream, pierde el conteo
        # de tokens (medido: usage_metadata None en 4 de 4).
        cuerpo: dict[str, Any] = {}
        if fmt == "json":
            cuerpo["response_format"] = {"type": "json_object"}
        if max_tokens is not None:
            cuerpo["max_tokens"] = max_tokens
        if cuerpo:
            kwargs["extra_body"] = cuerpo
        return ChatOpenAI(**kwargs)

    elif provider == "groq":
        from langchain_groq import ChatGroq

        return ChatGroq(
            model=model,
            temperature=temperature,
            groq_api_key=settings.llm_api_key,
        )

    elif provider == "gemini":
        from langchain_google_genai import ChatGoogleGenerativeAI

        return ChatGoogleGenerativeAI(
            model=model,
            temperature=temperature,
            google_api_key=settings.llm_api_key,
        )

    elif provider == "anthropic":
        from langchain_anthropic import ChatAnthropic

        return ChatAnthropic(
            model=model,
            temperature=temperature,
            timeout=timeout,
            api_key=settings.llm_api_key,
        )

    else:  # ollama (default)
        from langchain_ollama import ChatOllama

        # El timeout va en client_kwargs: ChatOllama no tiene request_timeout y
        # langchain_ollama descarta los kwargs desconocidos sin avisar, así que
        # hasta ahora estas llamadas no tenían límite de tiempo.
        # Solo se mandan los que se pidieron explícitamente. El nombre del
        # campo importa: ChatOllama lo llama `reasoning`, y `think` —el nombre
        # en la API de Ollama— se descarta sin avisar, que fue exactamente cómo
        # el brief pasó de un fallo a otro sin cambiar nada de verdad.
        extra: dict[str, Any] = {}
        if reasoning is not None:
            extra["reasoning"] = reasoning
        if fmt is not None:
            extra["format"] = fmt
        if max_tokens is not None:
            extra["num_predict"] = max_tokens
        if keep_alive is not None:
            extra["keep_alive"] = keep_alive
        return ChatOllama(
            model=model,
            base_url=base_url or settings.ollama_base_url,
            temperature=temperature,
            client_kwargs={"timeout": timeout},
            **extra,
        )


def get_embeddings() -> Any:
    """
    Retorna el singleton de Embeddings según la configuración activa.

    Returns:
        Instancia compatible con langchain_core.embeddings.Embeddings.
    """
    global _embed_instance
    if _embed_instance is None:
        with _embed_lock:
            if _embed_instance is None:
                from config.settings import settings

                _embed_instance = _build_embeddings(settings)
                logger.info(
                    f"[llm_factory] Embeddings inicializado: "
                    f"provider={settings.embed_provider} model={settings.llm_embed_model}"
                )
    return _embed_instance


def _build_embeddings(settings: Any) -> Any:
    provider = settings.embed_provider.lower()
    model = settings.llm_embed_model
    api_key = settings.embed_api_key or settings.llm_api_key

    if provider == "openai":
        from langchain_openai import OpenAIEmbeddings

        kwargs: dict[str, Any] = dict(model=model, api_key=api_key)
        if settings.llm_base_url:
            kwargs["base_url"] = settings.llm_base_url
        return OpenAIEmbeddings(**kwargs)

    elif provider == "google":
        from langchain_google_genai import GoogleGenerativeAIEmbeddings

        # text-embedding-004 produce 768 dims — compatible con colecciones Qdrant actuales
        return GoogleGenerativeAIEmbeddings(model=model, google_api_key=api_key)

    else:  # ollama (default)
        from langchain_ollama import OllamaEmbeddings

        # num_gpu=0 → el modelo de embeddings corre en CPU y deja la VRAM
        # íntegra para el modelo generativo. Ver settings.embed_num_gpu.
        return OllamaEmbeddings(
            model=model,
            # Servidor de embeddings dedicado (A2) — no el Ollama generativo.
            base_url=settings.ollama_embed_url,
            num_gpu=settings.embed_num_gpu,
        )
