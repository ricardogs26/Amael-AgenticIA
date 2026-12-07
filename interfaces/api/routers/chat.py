"""
Router /api/chat — endpoints de conversación.

Endpoints:
  POST /api/chat        — respuesta bloqueante JSON
  POST /api/chat/stream — SSE streaming compatible con frontend-next
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import urllib.request
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from interfaces.api.auth import check_rate_limit, get_current_user, resolver_usuario_bot
from observability.logging import set_log_context

logger = logging.getLogger("interfaces.api.chat")

router = APIRouter(prefix="/api", tags=["chat"])


# ── Modelos ───────────────────────────────────────────────────────────────────

class HistoryMessage(BaseModel):
    """Un turno previo de la conversación. role: 'user' | 'assistant'."""
    role:    str
    content: str


class ChatRequest(BaseModel):
    # Acepta tanto 'question' (nuevo) como 'prompt' (whatsapp-bridge legacy)
    question:        str | None = Field(default=None, max_length=4000)
    prompt:          str | None = Field(default=None, max_length=4000)
    conversation_id: str | None = None
    # history: turnos previos de la conversación. El whatsapp-bridge SIEMPRE los
    # envía (loadHistory, últimos 10), pero hasta el 5-ago-2026 este modelo no
    # declaraba el campo y Pydantic lo descartaba en silencio — el chat respondía
    # cada mensaje sin memoria del anterior. Ver orchestration/fast_chat.py.
    history:         list[HistoryMessage] = Field(default_factory=list)
    # user_id opcional: usado por whatsapp-bridge para indicar el usuario real
    # cuando el JWT pertenece al bot de servicio (bot-amael@richardx.dev)
    user_id:         str | None = None
    # phone opcional: número WhatsApp original del remitente (enviado por whatsapp-bridge)
    # permite enviar nota de voz aunque canonical_user_id sea un email
    phone:           str | None = None
    # wa_chat_id opcional: JID completo de WhatsApp (`<id>@c.us` o `<id>@lid`).
    # Target de envío fiable — evita inferir el sufijo a partir del número.
    wa_chat_id:      str | None = None
    # audio_base64: nota de voz recibida por WhatsApp — se transcribe antes de procesar
    audio_base64:    str | None = None
    audio_mimetype:  str | None = Field(default="audio/ogg; codecs=opus")
    # image: imagen enviada por WhatsApp — se analiza con modelo de visión
    image:           str | None = None
    # quoted_text: texto del mensaje que el usuario CITÓ al responder (lo manda
    # el bridge cuando el citado es nuestro). Si es el brief del día o un nudge
    # de pendientes, la respuesta va a Cassiel con ese texto como contexto.
    quoted_text:     str | None = Field(default=None, max_length=4000)

    @property
    def effective_question(self) -> str:
        return (self.question or self.prompt or "").strip()

class ChatResponse(BaseModel):
    answer:          str
    response:        str            # alias de answer — compatibilidad con whatsapp-bridge
    conversation_id: str
    request_id:      str
    intent:          str
    dispatch_mode:   str
    elapsed_ms:      float


# ── Endpoint ──────────────────────────────────────────────────────────────────

@router.post("/chat", response_model=ChatResponse)
async def chat(
    body:    ChatRequest,
    user_id: Annotated[str, Depends(get_current_user)],
) -> ChatResponse:
    """
    Endpoint principal de chat. Enruta al agente apropiado y retorna la respuesta.

    Requiere:
        Authorization: Bearer <jwt>

    Rate limit: 15 requests / 60s por usuario.
    """
    # Si el caller es el bot de servicio, usar el user_id del body (usuario real)
    effective_user = resolver_usuario_bot(user_id, body.user_id)

    # Rate limit
    check_rate_limit(effective_user)

    # Rol del usuario (para control de acceso por agente)
    from interfaces.api.auth import get_user_role
    user_role = get_user_role(effective_user)

    # Correlación de logs
    request_id      = str(uuid.uuid4())
    conversation_id = body.conversation_id or str(uuid.uuid4())
    set_log_context(
        request_id=request_id,
        user_id=effective_user,
        conversation_id=conversation_id,
    )

    # Transcripción de audio (si viene nota de voz de WhatsApp)
    # was_audio sobrevive al model_copy de abajo: quien habla por voz recibe voz.
    was_audio = bool(body.audio_base64)
    if body.audio_base64:
        try:
            from audio.transcriber import transcribe_audio_base64
            transcript = await asyncio.get_event_loop().run_in_executor(
                None,
                transcribe_audio_base64,
                body.audio_base64,
                body.audio_mimetype or "audio/ogg; codecs=opus",
            )
            if transcript:
                logger.info(f"[chat] Audio transcripto: '{transcript[:80]}'")
                # Sobreescribe el prompt con el texto transcripto
                body = body.model_copy(update={"question": transcript, "prompt": None, "audio_base64": None})
            else:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="No se detectó voz en el audio enviado.",
                )
        except HTTPException:
            raise
        except Exception as exc:
            logger.error(f"[chat] Error transcribiendo audio: {exc}")
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Error al transcribir el audio.")

    # Análisis de imagen con modelo de visión (qwen2.5-vl)
    if body.image:
        import time as _time
        _t0 = _time.time()
        try:
            answer = await _analyze_image(body.image, body.effective_question or "Describe esta imagen detalladamente.")
        except Exception as exc:
            logger.error(f"[chat] Error analizando imagen: {exc}")
            answer = "No pude analizar la imagen. Por favor intenta de nuevo."
        elapsed = round((_time.time() - _t0) * 1000, 1)
        _persist_message(conversation_id, effective_user, body.effective_question or "[imagen]", answer, request_id, "vision")
        asyncio.ensure_future(_store_memory_episode(effective_user, conversation_id, body.effective_question or "[imagen]", answer))
        return ChatResponse(
            answer=answer, response=answer,
            conversation_id=conversation_id, request_id=request_id,
            intent="vision", dispatch_mode="vision", elapsed_ms=elapsed,
        )

    # Input validation
    from security.validator import validate_prompt
    raw = body.effective_question
    if not raw:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Se requiere 'question' o 'prompt'")
    valid, result = validate_prompt(raw)
    if not valid:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=result)
    question = result

    # paste:pending — texto reenviado largo sin instrucción: se guarda y se
    # pregunta qué hacer, sin pasar por dispatch (misma familia de early-return
    # que el cache hit y el flujo de imagen, arriba).
    if _is_bare_paste(question):
        _set_pending_paste(effective_user, question)
        _persist_message(conversation_id, effective_user, question,
                         _PASTE_PENDING_PROMPT, request_id, "paste")
        asyncio.ensure_future(_store_memory_episode(
            effective_user, conversation_id, question, _PASTE_PENDING_PROMPT
        ))
        return ChatResponse(
            answer=_PASTE_PENDING_PROMPT, response=_PASTE_PENDING_PROMPT,
            conversation_id=conversation_id, request_id=request_id,
            intent="paste", dispatch_mode="paste_pending", elapsed_ms=0.0,
        )

    # P7-004: Response cache — Redis TTL 60s para queries idénticos del mismo usuario
    _cache_key = None
    _cached_answer = _get_cached_response(effective_user, question)
    if _cached_answer is not None:
        logger.debug(f"[chat] cache hit user={effective_user!r}")
        _persist_message(conversation_id, effective_user, question, _cached_answer, request_id, "cached")
        asyncio.ensure_future(_store_memory_episode(effective_user, conversation_id, question, _cached_answer))
        # `intent` y `elapsed_ms` son obligatorios en ChatResponse. Al omitirlos,
        # CADA cache hit reventaba con ValidationError → HTTP 500. Es decir:
        # repetir una pregunta devolvía un 500 en vez de la respuesta cacheada.
        # Detectado el 6-ago-2026 al lanzar la misma consulta 4 veces seguidas.
        return ChatResponse(answer=_cached_answer, response=_cached_answer,
                            conversation_id=conversation_id, request_id=request_id,
                            intent="cache", elapsed_ms=0.0,
                            dispatch_mode="cache")

    # Routing + dispatch
    try:
        from orchestration import dispatch

        question, decision = await _route_with_followup(
            effective_user, question, quoted_text=body.quoted_text)
        tools_map = _build_tools_map(effective_user)

        # Enriquecer con memoria (best-effort, no bloquea si falla).
        # Dos capas con reglas distintas (B2 del plan Hermes):
        #   - perfil: hechos destilados, inyectados COMPLETOS siempre — el
        #     coseno no recupera «prefiere respuestas cortas» cuando la
        #     pregunta es sobre Kong. Cacheado en Redis, tope duro en código.
        #   - episodios: lo circunstancial sí se recupera por similitud.
        # Con la pregunta: los hechos personales solo entran si son relevantes
        # (un «hola» llevaba datos de salud y «planta los domingos»; 7-oct-2026).
        profile_block = await _run_in_thread_safe(
            _render_profile_block, effective_user, question
        )
        memory_ctx = await _retrieve_memory_context(effective_user, question)

        partes = []
        if profile_block:
            partes.append(profile_block)
        if memory_ctx:
            partes.append(f"[Contexto de sesiones anteriores]\n{memory_ctx}")
        dispatch_q = (
            "\n\n".join(partes) + f"\n\n[Pregunta actual]\n{question}"
            if partes else question
        )

        result_dict = await dispatch(
            question=dispatch_q,
            user_id=effective_user,   # usar el usuario real, no el JWT del bot
            tools_map=tools_map,
            routing_decision=decision,
            request_id=request_id,
            conversation_id=conversation_id,
            user_role=user_role,
            history=[m.model_dump() for m in (body.history or [])],
        )
    except Exception as exc:
        logger.error(f"[chat] dispatch error: {exc}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error interno procesando tu solicitud",
        )

    # Output sanitization
    from security.sanitizer import sanitize_output
    answer = sanitize_output(result_dict.get("final_answer", ""))

    # P7-004: Guardar en cache (solo respuestas sin media embebida)
    if answer and "[MEDIA:" not in answer:
        _set_cached_response(effective_user, question, answer)

    # Persistir en historial
    _persist_message(
        conversation_id=conversation_id,
        user_id=effective_user,
        question=question,
        answer=answer,
        request_id=request_id,
        intent=result_dict.get("intent", "general"),
    )

    # Enviar nota de voz si el usuario lo pidió (fire-and-forget)
    # Preferir el JID completo (wa_chat_id) — el bridge lo usa tal cual sin inferir sufijo.
    # Fallback a body.phone (número crudo) y, por último, al canonical si es de WhatsApp.
    voice_phone = body.wa_chat_id or (
        body.phone if body.phone and _is_whatsapp_user(body.phone) else (
            effective_user if _is_whatsapp_user(effective_user) else None
        )
    )
    # Nota de voz cuando: (a) el mensaje LLEGÓ como audio — se responde en el
    # mismo canal, sin exigir keywords — o (b) el texto la pide explícitamente.
    if (was_audio or _is_voice_request(question)) and voice_phone:
        asyncio.create_task(_send_voice_note(phone=voice_phone, text=answer))

    # Almacenar episodio en memoria Zaphkiel (fire-and-forget)
    asyncio.create_task(_store_memory_episode(
        user_id=effective_user,
        conversation_id=conversation_id,
        user_message=question,
        assistant_reply=answer,
    ))

    logger.info(
        "Chat request completado",
        extra={
            "intent":        result_dict.get("intent"),
            "dispatch_mode": result_dict.get("dispatch_mode"),
            "elapsed_ms":    result_dict.get("elapsed_ms"),
        },
    )

    return ChatResponse(
        answer=answer,
        response=answer,        # alias para whatsapp-bridge
        conversation_id=conversation_id,
        request_id=request_id,
        intent=result_dict.get("intent", "general"),
        dispatch_mode=result_dict.get("dispatch_mode", "pipeline"),
        elapsed_ms=result_dict.get("elapsed_ms", 0.0),
    )


# ── Streaming endpoint ────────────────────────────────────────────────────────

class ChatStreamRequest(BaseModel):
    prompt:          str                  = Field(..., min_length=1, max_length=4000)
    history:         list[HistoryMessage] = Field(default_factory=list)
    conversation_id: str | None          = None
    agent:           str | None          = None  # "amael" | "raphael" | "camael"


def _sse(type_: str, **kwargs) -> str:
    """Formatea un evento SSE como string."""
    return f"data: {json.dumps({'type': type_, **kwargs})}\n\n"


@router.post("/chat/stream")
async def chat_stream(
    body:    ChatStreamRequest,
    user_id: Annotated[str, Depends(get_current_user)],
) -> StreamingResponse:
    """
    SSE streaming endpoint compatible con frontend-next.

    Emite eventos:
      data: {"type": "status", "msg": "..."}
      data: {"type": "token",  "content": "..."}
      data: {"type": "done"}
      data: {"type": "error",  "msg": "..."}
    """
    check_rate_limit(user_id)

    request_id      = str(uuid.uuid4())
    conversation_id = body.conversation_id or str(uuid.uuid4())
    set_log_context(
        request_id=request_id,
        user_id=user_id,
        conversation_id=conversation_id,
    )

    from interfaces.api.auth import get_user_role
    user_role = get_user_role(user_id)

    from security.validator import validate_prompt
    valid, result = validate_prompt(body.prompt or "")
    if not valid:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=result)
    question = result

    # Mapa agente_id → (intent, agents, label)
    _FORCED_AGENTS: dict[str, tuple[str, list[str], str]] = {
        "raphael": ("sre",    ["raphael"], "Raphael (SRE)"),
        "camael":  ("devops", ["camael"],  "Camael (DevOps)"),
    }

    async def generate():
        nonlocal question
        try:
            # paste:pending — mismo hook que /chat: texto largo sin
            # instrucción se guarda y se responde directo por el canal SSE,
            # sin pasar por dispatch.
            if _is_bare_paste(question):
                _set_pending_paste(user_id, question)
                yield _sse("token", content=_PASTE_PENDING_PROMPT)
                yield _sse("done")
                _persist_message(conversation_id, user_id, question,
                                 _PASTE_PENDING_PROMPT, request_id, "paste")
                asyncio.ensure_future(_store_memory_episode(
                    user_id, conversation_id, question, _PASTE_PENDING_PROMPT
                ))
                return

            from orchestration import RoutingDecision, dispatch

            tools_map = _build_tools_map(user_id)

            # Si se especificó un agente concreto, forzar routing sin pasar por el LLM
            forced = _FORCED_AGENTS.get(body.agent or "")
            if forced:
                intent, agents, label = forced
                decision = RoutingDecision(
                    intent=intent,
                    agents=agents,
                    confidence=1.0,
                    routing_reason=f"direct_agent_selection:{body.agent}",
                )
                yield _sse("status", msg=f"Conectando con {label}…")
            else:
                yield _sse("status", msg="Analizando tu pregunta…")
                # Mismo hook de followup que /chat: consume la pregunta
                # abierta de Cassiel para que no secuestre otro canal después.
                question, decision = await _route_with_followup(
                    user_id, question, quoted_text=body.quoted_text)

            yield _sse("status", msg="Procesando respuesta…")

            # Ejecutar dispatch como tarea concurrente para poder emitir
            # keepalive SSE cada 20s — evita que Cloudflare cierre la
            # conexión (~100s timeout) durante tareas largas como Gabriel.
            dispatch_task = asyncio.ensure_future(dispatch(
                question=question,
                user_id=user_id,
                tools_map=tools_map,
                routing_decision=decision,
                request_id=request_id,
                conversation_id=conversation_id,
                user_role=user_role,
            ))
            while True:
                done, _ = await asyncio.wait({dispatch_task}, timeout=20.0)
                if done:
                    break
                yield _sse("status", msg="Procesando respuesta…")

            result_dict = await dispatch_task

            from security.sanitizer import sanitize_output
            answer = sanitize_output(result_dict.get("final_answer", ""))

            # Emitir tokens palabra por palabra
            words = answer.split(" ")
            for i, word in enumerate(words):
                token = word if i == 0 else f" {word}"
                yield _sse("token", content=token)
                await asyncio.sleep(0.012)

            yield _sse("done")

            # Persistir en background (best-effort)
            _persist_message(
                conversation_id=conversation_id,
                user_id=user_id,
                question=question,
                answer=answer,
                request_id=request_id,
                intent=result_dict.get("intent", "general"),
            )

            logger.info(
                "Chat stream completado",
                extra={
                    "intent":        result_dict.get("intent"),
                    "dispatch_mode": result_dict.get("dispatch_mode"),
                    "elapsed_ms":    result_dict.get("elapsed_ms"),
                },
            )

        except Exception as exc:
            logger.error(f"[chat/stream] error: {exc}", exc_info=True)
            yield _sse("error", msg="Error interno procesando tu solicitud")

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control":    "no-cache",
            "X-Accel-Buffering": "no",    # desactiva buffering nginx para SSE
        },
    )


# ── Helpers ───────────────────────────────────────────────────────────────────

async def _route_with_followup(user_id: str, question: str, quoted_text: str | None = None):
    """
    Routing con continuidad conversacional — compartido por /chat y
    /chat/stream.

    0. brief citado — si el usuario responde CITANDO el brief del día o un
       nudge de pendientes («ya pagué la de Telcel»), va directo a Cassiel
       con el brief como contexto (Fase 2 F). El intent lo decide el código.

    Dos mecanismos de continuidad, en este orden:

    1. paste:pending — si el turno anterior guardó un texto reenviado
       (ver `_is_bare_paste`) y este mensaje es una respuesta corta
       (< 400 chars), se fusionan y el flujo sigue el ruteo NORMAL sobre
       el texto combinado. Si también hay un followup de Cassiel pendiente,
       el paste merge gana este turno y el followup NO se consume — se deja
       intacto en Redis para la próxima respuesta corta, así no se pierde.
    2. cassiel:followup — si el turno anterior dejó una pregunta abierta
       (Redis, GETDEL = un solo uso), este mensaje es la respuesta: va
       directo a Cassiel con la petición previa como contexto, sin pasar
       por el router. Si el usuario cambió de tema, Cassiel responde normal
       o vuelve a preguntar (action=unclear).

    Retorna (question_posiblemente_combinada, RoutingDecision).
    """
    from agents.scheduler.agent import merge_followup, pop_followup
    from orchestration import AgentRouter, RoutingDecision

    if _is_brief_quote(quoted_text):
        return _merge_brief_quote(question, quoted_text), RoutingDecision(
            intent="reminder", agents=["scheduler"], confidence=1.0,
            routing_reason="brief_reply",
        )

    # OJO: comprobar la longitud ANTES de hacer pop — GETDEL es incondicional
    # y destructivo (un solo uso). Si un follow-up largo hiciera el pop sin
    # ir a fusionarse, el texto guardado se perdía sin que nadie lo usara.
    if len(question) < 400:
        pending_paste = _pop_pending_paste(user_id)
        if pending_paste:
            merged = _merge_paste(question, pending_paste)
            return merged, await AgentRouter().route(merged)

    prev = pop_followup(user_id)
    if prev:
        return merge_followup(question, prev), RoutingDecision(
            intent="reminder", agents=["scheduler"], confidence=1.0,
            routing_reason="cassiel_followup",
        )
    return question, await AgentRouter().route(question)


# ── brief citado (Fase 2 F) ──────────────────────────────────────────────────

_BRIEF_QUOTE_MARKS = ("Brief del día", "📝 *Pendientes*", "⏰ *Vence esta semana*",
                      "pendientes que necesitan atención")
_BRIEF_QUOTE_MAX = 1200


def _is_brief_quote(quoted_text) -> bool:
    """¿Lo citado es el brief del día o un nudge de pendientes? Marcas fijas
    que solo escribe el código (brief_builder / runner), no el LLM."""
    if not quoted_text or not isinstance(quoted_text, str):
        return False
    return any(m in quoted_text for m in _BRIEF_QUOTE_MARKS)


def _merge_brief_quote(question: str, quoted_text: str) -> str:
    """Cassiel entiende «[Contexto: …] + petición» (es su formato de
    continuación). El brief se recorta: los ids y títulos van al inicio."""
    recorte = quoted_text.strip()[:_BRIEF_QUOTE_MAX]
    return (f"[Contexto: el usuario responde citando el brief del día:\n{recorte}]\n"
            f"{question.strip()}")


# ── paste:pending — texto reenviado sin instrucción ──────────────────────────
#
# Un mensaje reenviado (aviso escolar, correo, etc.) sin petición explícita
# no debe ir al pipeline de dispatch: Amael pregunta qué hacer con él, guarda
# el texto (Redis, mismo patrón que cassiel:followup) y la siguiente
# respuesta corta se fusiona con ese texto antes de rutear.

_PASTE_INSTRUCTION_RE = re.compile(
    # Solo órdenes dirigidas a Amael (imperativo + «me/lo/la», o «recuerda
    # que…»). El remitente de un reenvío habla en tercera persona: «te
    # recuerda tu cita», «con gusto te ayudamos», «agenda tu cita llamando
    # al…» (caso real 10-oct-2026: Dentalitos) — nada de eso es instrucción.
    r"resume|res[uú]me|recu[eé]rda(me|lo|la)?\b(?!\s+(tu|su|sus|tus)\b)|"
    r"recordarme|anota|apunta|guarda|analiza|explica|"
    r"traduce|ag[eé]nda(me|lo|la)\b|agendar\b|agenda\s+(esta|esto|este|la|el)\b|"
    r"ay[uú]da(me)?\b(?!\s*mos)|ayudarme|puedes|podr[ií]as|qué\b|cómo\b|cuándo\b|¿|"
    r"dime|hazme|necesito|quiero|busca|revisa",
    re.IGNORECASE,
)

# Un texto más largo que esto sin instrucción es, casi seguro, un reenvío.
# Era 400 y el recordatorio de Dentalitos medía exactamente 400 (10-oct-2026).
_PASTE_MIN_CHARS = 300

# Un "?" de cierre solo cuenta como pregunta si aparece cerca del inicio del
# mensaje — en un aviso largo puede aparecer por azar mucho más adelante
# (una cita, un horario "9:00?") sin que el mensaje completo sea una
# pregunta. "¿" de apertura sí es señal fuerte en cualquier posición de los
# primeros 200 chars (arriba) porque en español marca inequívocamente el
# INICIO de una interrogación.
_PASTE_QUESTION_MARK_WINDOW = 80

_PASTE_PENDING_TTL_S    = 600
_PASTE_PENDING_MAX_CHARS = 4000

_PASTE_PENDING_PROMPT = (
    "Recibí un texto largo 📄 ¿Qué hago con él? Puedo: agendarlo en tu "
    "calendario, crear un recordatorio de la fecha que menciona, anotarlo "
    "como pendiente, resumirlo, guardarlo en tus documentos, o nada."
)


def _has_instruction(text: str) -> bool:
    """True si los primeros 200 chars sugieren una petición explícita
    (verbo de acción o pregunta acentuada/con apertura ¿), en vez de solo
    texto pegado. Deliberadamente NO dispara con "que"/"como" sin acento
    (conectores comunísimos en español: "les recordamos que…", "el evento
    que se realizará…" — un aviso escolar real los usa todo el tiempo) ni
    con "record" suelto ("recordamos", "recordatorio" NO son instrucción;
    "recuerda"/"recuérdame" SÍ). El "?" de cierre solo cuenta si aparece
    cerca del inicio (ver `_PASTE_QUESTION_MARK_WINDOW`)."""
    if _PASTE_INSTRUCTION_RE.search(text[:200]):
        return True
    return "?" in text[:_PASTE_QUESTION_MARK_WINDOW]


def _is_bare_paste(question: str) -> bool:
    """True si `question` es un texto largo (>= _PASTE_MIN_CHARS) SIN
    instrucción — probable reenvío (aviso escolar, correo, recordatorio de
    cita) que requiere preguntar qué hacer antes de dispatchar."""
    return len(question) >= _PASTE_MIN_CHARS and not _has_instruction(question)


def _merge_paste(instruction: str, stored: str) -> str:
    """Combina la instrucción corta del usuario con el texto reenviado que
    quedó pendiente en Redis."""
    return f"{instruction}\n\n[Texto reenviado previamente por el usuario]:\n{stored}"


def _set_pending_paste(user_id: str, text: str) -> None:
    """Guarda el texto reenviado (truncado a 4000 chars, TTL 600s) para
    fusionarlo con la siguiente respuesta corta. Best-effort: sin Redis no
    persiste — el usuario tendría que reenviarlo."""
    try:
        from storage.redis.client import get_redis_client
        get_redis_client().setex(
            f"paste:pending:{user_id}", _PASTE_PENDING_TTL_S,
            text[:_PASTE_PENDING_MAX_CHARS],
        )
    except Exception:
        pass


def _pop_pending_paste(user_id: str) -> str | None:
    """Consume (GETDEL — un solo uso) el texto reenviado pendiente.
    Best-effort: sin Redis alcanzable devuelve None, jamás lanza."""
    try:
        from storage.redis.client import get_redis_client
        raw = get_redis_client().getdel(f"paste:pending:{user_id}")
        if raw is None:
            return None
        return raw.decode() if isinstance(raw, bytes) else str(raw)
    except Exception:
        return None


def _build_tools_map(user_id: str) -> dict:
    """
    Construye el tools_map completo para el pipeline LangGraph.

    Combina:
      - Herramientas de agente (k8s, rag, productivity, web_search) — callables (str → str)
      - Integraciones externas (prometheus, grafana, etc.) — BaseTool instances
    """
    tools: dict = {}

    # ── k8s: llama al k8s-agent service (FastAPI en k8s-agent-service:8002) ──
    def _k8s(query: str) -> str:
        import httpx

        from config.settings import settings
        from core.circuit_breaker import CircuitBreaker
        from observability.tracing import get_trace_headers
        from storage.redis.client import get_redis_client

        _cb = CircuitBreaker("k8s_agent", get_redis_client())
        if _cb.is_open():
            return "[k8s-agent] Servicio temporalmente no disponible (circuit breaker abierto). Reintenta en unos segundos."
        try:
            resp = httpx.post(
                f"{settings.k8s_agent_url}/api/k8s-agent",
                json={"query": query, "user_email": user_id},
                headers={
                    "Authorization": f"Bearer {settings.internal_api_secret}",
                    **get_trace_headers(),
                },
                timeout=60.0,
            )
            if resp.status_code == 200:
                data = resp.json()
                _cb.record_success()
                return data.get("response") or data.get("answer") or str(data)
            _cb.record_failure()
            return f"[k8s-agent] Error {resp.status_code}: {resp.text[:200]}"
        except Exception as exc:
            _cb.record_failure()
            return f"[k8s-agent] No disponible: {exc}"

    tools["k8s"] = _k8s

    # ── rag: búsqueda semántica en Qdrant del usuario ─────────────────────────
    def _rag(query: str) -> str:
        from agents.researcher.rag_retriever import retrieve_documents
        return retrieve_documents(user_id, query) or "No se encontraron documentos relevantes."

    tools["rag"] = _rag

    # ── knowledge: el vault según la identidad; el modelo solo aporta la consulta ──
    def _knowledge(query: str) -> str:
        from knowledge.service import consultar
        return consultar(user_id, query)

    tools["knowledge"] = _knowledge

    # ── productivity: llama al productivity-service ───────────────────────────
    def _productivity(query: str) -> str:
        import httpx

        from config.settings import settings
        from core.circuit_breaker import CircuitBreaker
        from observability.tracing import get_trace_headers
        from storage.redis.client import get_redis_client

        _cb = CircuitBreaker("productivity_service", get_redis_client())
        if _cb.is_open():
            return "[productivity] Servicio temporalmente no disponible (circuit breaker abierto). Reintenta en unos segundos."
        try:
            resp = httpx.post(
                f"{settings.productivity_service_url}/api/productivity",
                json={"question": query, "user_id": user_id},
                headers={
                    "Authorization": f"Bearer {settings.internal_api_secret}",
                    **get_trace_headers(),
                },
                timeout=30.0,
            )
            if resp.status_code == 200:
                data = resp.json()
                _cb.record_success()
                return data.get("response") or data.get("answer") or str(data)
            _cb.record_failure()
            return f"[productivity] Error {resp.status_code}: {resp.text[:200]}"
        except Exception as exc:
            _cb.record_failure()
            return f"[productivity] No disponible: {exc}"

    tools["productivity"] = _productivity

    # ── web_search: búsqueda web (síncrona, compatible con asyncio loop) ────────
    def _web_search(query: str) -> str:
        try:
            from agents.researcher.web_searcher import web_search
            return web_search(query)
        except Exception as exc:
            return f"[web_search] Error: {exc}"

    tools["web_search"] = _web_search

    # ── document: generación de documentos formales ───────────────────────────
    def _document(query: str) -> str:
        try:
            from agents.researcher.rag_retriever import retrieve_documents
            context = retrieve_documents(user_id, query, k=3)
            return context or f"Documento generado para: {query}"
        except Exception as exc:
            return f"[document] Error: {exc}"

    tools["document"] = _document

    # ── Integraciones externas (prometheus, grafana, etc.) ────────────────────
    try:
        from tools.registry import ToolRegistry
        for name in ToolRegistry.names():
            tools[name] = ToolRegistry.get_or_none(name)
    except Exception:
        pass

    return tools


def _persist_message(
    conversation_id: str,
    user_id: str,
    question: str,
    answer: str,
    request_id: str,
    intent: str,
) -> None:
    """Guarda el par pregunta/respuesta en PostgreSQL. Best-effort."""
    try:
        from storage.postgres.client import get_connection
        # Auto-título: primeras 60 chars de la pregunta, limpiando espacios
        auto_title = " ".join(question.split())[:60]
        if len(question.strip()) > 60:
            auto_title += "…"

        with get_connection() as conn:
            with conn.cursor() as cur:
                # Asegura que existe la conversación; pone título si aún no tiene
                cur.execute(
                    """
                    INSERT INTO conversations (id, user_id, title, created_at, last_active_at)
                    VALUES (%s, %s, %s, NOW(), NOW())
                    ON CONFLICT (id) DO UPDATE
                        SET last_active_at = NOW(),
                            title = COALESCE(conversations.title, EXCLUDED.title)
                    """,
                    (conversation_id, user_id, auto_title),
                )
                # Guarda los mensajes
                cur.execute(
                    """
                    INSERT INTO messages
                        (id, conversation_id, role, content, intent, created_at)
                    VALUES
                        (%s, %s, 'user',      %s, %s, NOW()),
                        (%s, %s, 'assistant', %s, %s, NOW())
                    """,
                    (
                        str(uuid.uuid4()), conversation_id, question,  intent,
                        str(uuid.uuid4()), conversation_id, answer,    intent,
                    ),
                )
    except Exception as exc:
        logger.warning(f"[chat] No se pudo persistir mensaje: {exc}")


def _render_profile_block(user_id: str, question: str | None = None) -> str:
    from agents.memory_agent.profile import render_profile_block
    return render_profile_block(user_id, question)


async def _run_in_thread_safe(fn, *args) -> str:
    """to_thread con red: la memoria jamás tumba el chat."""
    import asyncio
    try:
        return await asyncio.to_thread(fn, *args)
    except Exception as exc:
        logger.debug(f"[chat] perfil no disponible (no crítico): {exc}")
        return ""


async def _retrieve_memory_context(user_id: str, question: str) -> str:
    """
    Recupera recuerdos relevantes de Zaphkiel para enriquecer el contexto del LLM.
    Retorna string vacío si no hay memorias o si el agente no está disponible.
    Best-effort: nunca lanza excepción.
    """
    try:
        from agents.base.agent_registry import AgentRegistry
        from core.agent_base import AgentContext
        # conversation_id y llm son obligatorios en AgentContext. Omitirlos
        # lanzaba TypeError que el `except` de abajo se tragaba en un
        # logger.debug: la memoria llevaba caída en silencio desde siempre.
        # Zaphkiel no usa el LLM (trabaja con embeddings), de ahí llm=None.
        ctx    = AgentContext(
            user_id=user_id, conversation_id="", request_id="memory-retrieve",
            llm=None, via="memory",
        )
        agent  = AgentRegistry.get("zaphkiel", ctx)
        result = await agent.run({"action": "retrieve", "user_id": user_id, "query": question, "k": 4})
        if result.success and result.output:
            return result.output.get("context", "")
    except Exception as exc:
        logger.debug(f"[chat] memoria no disponible (no crítico): {exc}")
    return ""


async def _store_memory_episode(
    user_id: str,
    conversation_id: str,
    user_message: str,
    assistant_reply: str,
) -> None:
    """
    Almacena el episodio en Zaphkiel de forma asíncrona (fire-and-forget).
    Best-effort: nunca lanza excepción ni bloquea la respuesta al usuario.
    """
    try:
        from agents.base.agent_registry import AgentRegistry
        from core.agent_base import AgentContext
        ctx   = AgentContext(
            user_id=user_id, conversation_id=conversation_id or "",
            request_id="memory-store", llm=None, via="memory",
        )
        agent = AgentRegistry.get("zaphkiel", ctx)
        await agent.run({
            "action":          "store",
            "user_id":         user_id,
            "conversation_id": conversation_id,
            "user_message":    user_message,
            "assistant_reply": assistant_reply,
        })
    except Exception as exc:
        logger.debug(f"[chat] memoria store no crítico: {exc}")


# ── Helpers de voz ────────────────────────────────────────────────────────────

# Palabras clave que indican que el usuario quiere una respuesta en audio
_VOICE_KEYWORDS = (
    "nota de voz", "audio", "por audio", "en audio",
    "mándame un audio", "escuchar", "dime en voz",
    "respóndeme en voz", "voice note", "send audio",
    # idea 3 «léeme esto» (7-oct-2026)
    "léeme", "leeme", "lee en voz", "en voz alta", "lée", "read me", "read it to me",
    "read aloud", "read out loud",
)


def _is_voice_request(question: str) -> bool:
    """True si la pregunta contiene una petición explícita de nota de voz."""
    q = question.lower()
    return any(kw in q for kw in _VOICE_KEYWORDS)


def _is_whatsapp_user(user_id: str) -> bool:
    """True si el user_id es un número de teléfono (usuario de WhatsApp)."""
    # Los usuarios de WhatsApp tienen user_id numérico (ej: 521XXXXXXXXXX)
    return user_id.replace("+", "").replace("-", "").isdigit()


_TTS_STRIP_RE = re.compile(
    "["
    "\U0001F000-\U0001FAFF"   # emojis, pictogramas, símbolos suplementarios
    "⌀-⏿"           # misc técnicos (⏰⌛⏳…)
    "☀-➿"           # símbolos misc y dingbats (☀✅…)
    "⬀-⯿"           # flechas y símbolos misc
    "←-⇿"           # flechas
    "️‍⃣"      # variation selector, ZWJ, keycap
    "*_`#"                    # énfasis/encabezados markdown que el TTS leería
    "]+"
)


def _strip_for_tts(text: str) -> str:
    """Limpia el texto para síntesis: emojis y marcas markdown fuera.
    El texto original se conserva en el mensaje de WhatsApp — esto solo
    afecta lo que la voz pronuncia."""
    clean = _TTS_STRIP_RE.sub("", text)
    return re.sub(r"[ \t]{2,}", " ", clean).strip()


# Voz para quien no registró la suya: nunca la voz por defecto de cosyvoice
# (es la clonada de Ricardo) para responderle a otra persona.
_NEUTRAL_VOICE = os.environ.get("COSYVOICE_NEUTRAL_VOICE", "es_MX_female")


async def _send_voice_note(phone: str, text: str) -> str | None:
    """
    Lee el texto como nota de voz PTT. Devuelve el motor que la mandó
    ("clone" | "neutral" | "piper") o None si ninguno pudo.

    Orden (7-oct-2026, CosyVoice en GPU: ~1 s por segundo de audio):
      CosyVoice en GPU:
        0. Voz clonada del usuario (/tts/clone) si registró referencia.
        1. CosyVoice con la voz neutral (_NEUTRAL_VOICE).
        2. Piper.
      CosyVoice en CPU o caído (una nota tardaría minutos):
        1. Piper.
        2. CosyVoice neutral, como último recurso.
    CosyVoice lee textos largos (idea 3): CosyVoiceTool.speak() parte en
    fragmentos y une el audio — hasta ~2 500 chars en GPU, 500 en CPU. Piper
    sigue con 500 en fin de frase.
    Nunca lanza excepción ni bloquea la respuesta de texto.
    """
    from core import lang
    from tools.cosyvoice.chunking import truncate_at_sentence

    clean = _strip_for_tts(text)
    if not clean:
        return None
    language = lang.detect(clean) if lang.detect(clean) in lang.LANGS else "es"

    from tools.cosyvoice.tool import CosyVoiceTool

    cosy = CosyVoiceTool()
    fast = (await cosy.device()) == "cuda"

    async def _cosy_neutral() -> bool:
        try:
            result = await cosy.speak(clean, phone, voice=_NEUTRAL_VOICE, language=language)
            if result.success:
                logger.info(
                    f"[chat] Nota de voz CosyVoice ({_NEUTRAL_VOICE}) enviada a {phone} "
                    f"({result.data.get('duration_seconds', 0):.1f}s)"
                )
                return True
            logger.warning(f"[chat] CosyVoice neutral falló: {result.error}")
        except Exception as exc:
            logger.warning(f"[chat] CosyVoice neutral excepción: {exc}")
        return False

    async def _piper() -> bool:
        try:
            from tools.piper.tool import PiperTool
            from tools.piper.tool import SynthesizeAndSendInput as PiperInput
            result = await PiperTool().synthesize_and_send(
                PiperInput(text=truncate_at_sentence(clean, 500), phone=phone)
            )
            if result.success:
                logger.info(
                    f"[chat] Nota de voz Piper enviada a {phone} "
                    f"({result.data.get('duration_seconds', 0):.1f}s)"
                )
                return True
            logger.warning(f"[chat] Piper falló: {result.error}")
        except Exception as exc:
            logger.warning(f"[chat] Piper excepción: {exc}")
        return False

    if not fast:
        logger.info("[chat] CosyVoice no está en GPU — Piper primero")
        if await _piper():
            return "piper"
        return "neutral" if await _cosy_neutral() else None

    # 0. Voz clonada del usuario si hay referencia registrada
    try:
        import asyncio as _aio

        from audio.voice_ref import get_voice_reference
        ref = await _aio.to_thread(get_voice_reference, phone)
        if ref is not None:
            result = await cosy.speak(clean, phone, clone_ref=ref, language=language)
            if result.success:
                logger.info(
                    f"[chat] Nota de voz CLONADA enviada a {phone} "
                    f"({result.data.get('duration_seconds', 0):.1f}s)"
                )
                return "clone"
            logger.warning(f"[chat] Voz clonada falló: {result.error}")
    except Exception as exc:
        logger.warning(f"[chat] Voz clonada excepción: {exc}")

    if await _cosy_neutral():
        return "neutral"
    return "piper" if await _piper() else None


# ── P7-004: Response cache helpers ────────────────────────────────────────────

_CHAT_CACHE_TTL = 60  # segundos


def _chat_cache_key(user_id: str, question: str) -> str:
    import hashlib
    h = hashlib.sha256(f"{user_id}:{question}".encode()).hexdigest()[:32]
    return f"chat_cache:{h}"


def _get_cached_response(user_id: str, question: str) -> str | None:
    """Retorna respuesta cacheada o None si no hay cache hit."""
    try:
        from storage.redis.client import get_redis_client
        rc = get_redis_client()
        raw = rc.get(_chat_cache_key(user_id, question))
        if raw:
            return raw.decode() if isinstance(raw, bytes) else raw
    except Exception:
        pass
    return None


def _set_cached_response(user_id: str, question: str, answer: str) -> None:
    """Guarda la respuesta en Redis con TTL de 60s."""
    try:
        from storage.redis.client import get_redis_client
        rc = get_redis_client()
        rc.setex(_chat_cache_key(user_id, question), _CHAT_CACHE_TTL, answer)
    except Exception:
        pass


def _mime_de_imagen(image_base64: str) -> str:
    """Tipo de la imagen por sus primeros bytes (el data URI de /v1 lo exige). Por omisión, JPEG."""
    import base64

    try:
        cab = base64.b64decode(image_base64[:32] + "=" * (-len(image_base64[:32]) % 4))
    except Exception:
        return "image/jpeg"
    if cab.startswith(b"\x89PNG"):
        return "image/png"
    if cab[:4] == b"RIFF" and cab[8:12] == b"WEBP":
        return "image/webp"
    if cab[:3] == b"GIF":
        return "image/gif"
    return "image/jpeg"


async def _analyze_image(image_base64: str, question: str) -> str:
    """Analiza una imagen con el modelo de visión: por `/v1` o por la API nativa de Ollama."""
    from agents.base.llm_factory import llm_v1_base
    from config.settings import settings

    def _call() -> str:
        v1 = llm_v1_base()
        if v1:
            url = f"{v1}/chat/completions"
            cuerpo = {
                "model": settings.llm_vision_model,
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": question},
                        {"type": "image_url", "image_url": {
                            "url": f"data:{_mime_de_imagen(image_base64)};base64,{image_base64}"}},
                    ],
                }],
                "stream": False,
            }
        else:
            url = f"{settings.ollama_base_url}/api/chat"
            cuerpo = {
                "model": settings.llm_vision_model,
                "messages": [{
                    "role": "user",
                    "content": question,
                    "images": [image_base64],
                }],
                "stream": False,
            }
        req = urllib.request.Request(url, data=json.dumps(cuerpo).encode(),
                                     headers={"Content-Type": "application/json"})
        # Timeout largo: el modelo puede estar descargado de la VRAM y hay que cargarlo.
        with urllib.request.urlopen(req, timeout=180) as resp:  # nosec B310 — URL de configuración interna, no input de usuario
            data = json.loads(resp.read())
        if v1:
            opciones = data.get("choices") or [{}]
            texto = (opciones[0].get("message") or {}).get("content")
        else:
            texto = data.get("message", {}).get("content")
        return texto or "No pude interpretar la imagen."

    return await asyncio.to_thread(_call)
