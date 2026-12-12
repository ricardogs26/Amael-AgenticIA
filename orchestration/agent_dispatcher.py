"""
AgentDispatcher — ejecuta el routing decision invocando el agente correcto.

Dos caminos de ejecución:
  - Directo: SRE, Productivity, Researcher → BaseAgent.run() sin LangGraph
  - Pipeline: general, kubernetes, monitoring, coding, qa → LangGraph workflow

El dispatcher construye el AgentContext via ContextFactory, instancia el agente
via AgentRegistry, y retorna un resultado unificado.

Uso:
    dispatcher = AgentDispatcher()
    result = await dispatcher.dispatch(
        question="¿Qué pods están en CrashLoop?",
        user_id="user@example.com",
        tools_map=tools,
        routing_decision=decision,
    )
"""
from __future__ import annotations

import logging
import time
import uuid
from typing import Any

from orchestration.agent_router import RoutingDecision

logger = logging.getLogger("orchestration.dispatcher")

# ── Permisos por agente ───────────────────────────────────────────────────────
# Rol mínimo requerido para invocar cada agente via /api/chat.
# Si un agente no aparece aquí el mínimo es "user".
#
# Jerarquía: user (1) < operator (2) < admin (3)
_AGENT_MIN_ROLE: dict[str, str] = {
    # operator+: pueden consultar SRE, hacer código y ver arquitectura
    "raphael":    "operator",  # SRE — operator puede pedir status/diagnóstico
    "gabriel":    "operator",  # GitHub commits y PRs
    "raziel":     "operator",  # CTO / estrategia técnica
    "uriel":      "operator",  # Arquitectura y ADRs
    # admin only: operaciones destructivas o de entrega a producción
    "camael":     "admin",     # CI/CD deploys y operaciones de entrega
}
# Agentes sin entrada = accesibles por cualquier usuario autenticado (rol "user")


# ── Intents que van directamente a un agente específico (sin LangGraph)
# Formato: "intent_keyword" → "agent_registry_name"
_DIRECT_DISPATCH: dict[str, str] = {
    "reminder":     "cassiel",    # Cassiel — recordatorios y tareas programadas
    "memory":       "zaphkiel",   # Zaphkiel — búsqueda en el historial propio
    "sre":          "raphael",    # Raphael — SRE autónomo
    "productivity": "haniel",     # Haniel — Calendar/Gmail
    "calendar_create": "haniel",  # Haniel — crear evento desde el chat
    "research":     "sandalphon", # Sandalphon — RAG + web
    "cto":          "raziel",     # Raziel — estrategia técnica
    "dev":          "gabriel",    # Gabriel — código y PRs
    "arch":         "uriel",      # Uriel — arquitectura
    "coding":       "gabriel",    # alias legacy → Gabriel
    "coder":        "jophiel",    # Jophiel — generación/análisis de código en memoria
    "devops":       "camael",     # Camael — CI/CD y operaciones de entrega
    "qa":           "qa",         # Phanuel — ejecución de tests y reporte CI
}

def _render_tool_output(value: Any) -> str:
    """Convierte el output crudo de un agente en texto legible para el usuario.

    Un dict/list (o su repr como string) jamás debe llegar a WhatsApp — el
    caso real del 17-ago: la búsqueda de Gmail devolvió `{'emails': [...]}`
    y el dict crudo salió tal cual por el bridge.
    """
    if isinstance(value, dict) and isinstance(value.get("emails"), list):
        emails = value["emails"]
        lineas = [
            f"• {e.get('subject', '(sin asunto)')} — {e.get('from', '?')} ({e.get('date', '')})"
            for e in emails[:5] if isinstance(e, dict)
        ]
        return f"📧 {len(emails)} correos:\n" + "\n".join(lineas)
    if isinstance(value, str) and not value.lstrip().startswith(("{'", "[{")):
        return value
    logger.warning(
        f"[dispatcher] output de herramienta no legible (tipo {type(value).__name__}) "
        f"— se devuelve disculpa en vez del dato crudo"
    )
    return ("Obtuve datos de la herramienta pero no pude resumirlos — "
            "intenta reformular la petición.")


# Disparador del modo autónomo de Gabriel (analiza → lee → genera → commitea → PR).
# Es deliberadamente estrecho: el modo escribe en el repo sin preguntar, así que
# exige que el usuario pida BOTH el cambio Y la entrega. «arregla el bug» no basta.
#
# Los patrones cubren acentos y mayúsculas porque el usuario escribe en español
# natural: «ábreme un PR», «Abrime un PR», «haz un commit». Sin [aá], [eií] y
# IGNORECASE, la mayoría de las frases reales no activaban el modo.
_AUTONOMOUS_PATTERNS = (
    r"\b([aá]bre[s]?|[aá]br[eií]me|crea[r]?|ha[zz]|har?[aá]s?)\s+(me\s+)?(un\s+|el\s+)?(pull\s*request|pr)\b",
    r"\b(commitea|commitealo|haz\s+(el\s+|un\s+)?commit|s[uú]belo|sube\s+(el\s+)?cambio|mergea)\b",
    r"\b(aplica\s+(el\s+)?cambio|apl[ií]calo\s+al\s+repo|directo\s+al\s+repo)\b",
)


def _wants_autonomous(question: str) -> bool:
    """True si el usuario pidió explícitamente que Gabriel entregue el cambio.

    Sin esto el modo autónomo nunca se activaba: `_dispatch_direct` siempre
    construía el task sin `mode`, así que Gabriel operaba en modo conversacional
    y el pipeline `_autonomous_pipeline` quedaba inalcanzable.

    Usa `re.IGNORECASE` porque los patrones contienen literales en minúscula
    («pr», «commit») pero el usuario escribe «PR» y «Commit» con mayúsculas.
    Sin esto «ábreme un PR» no activaba el modo autónomo.
    """
    import re
    return any(re.search(p, question, re.IGNORECASE) for p in _AUTONOMOUS_PATTERNS)


# Intents que pasan por el pipeline LangGraph completo.
# "memory" salió de aquí (1.14.2): iba al pipeline, que no tiene NINGUNA
# herramienta de historial — «¿qué te dije del trader?» terminaba en un plan
# sin forma de consultar las conversaciones. Ahora va directo a Zaphkiel.
_PIPELINE_INTENTS = {"general", "kubernetes", "monitoring", "knowledge"}


class AgentDispatcher:
    """
    Despacha un request al camino de ejecución correcto.

    Prioridad de decisión:
      1. intent en _DIRECT_DISPATCH → agente directo (más rápido)
      2. intent en _PIPELINE_INTENTS → LangGraph workflow
      3. fallback → LangGraph workflow (comportamiento seguro)
    """

    async def dispatch(
        self,
        question: str,
        user_id: str,
        tools_map: dict[str, Any],
        routing_decision: RoutingDecision | None = None,
        request_id: str = "",
        conversation_id: str = "",
        extra_metadata: dict[str, Any] | None = None,
        user_role: str = "user",
        history: list[Any] | None = None,
    ) -> dict[str, Any]:
        """
        Ejecuta el request según el routing_decision.

        Args:
            question:         Pregunta del usuario.
            user_id:          Email / ID del usuario.
            tools_map:        Herramientas para el executor del LangGraph.
            routing_decision: Decisión del AgentRouter. Si None, usa pipeline.
            request_id:       UUID de correlación. Auto-generado si vacío.
            conversation_id:  ID de la conversación activa.
            extra_metadata:   Metadatos adicionales para el contexto.

        Returns:
            Dict con al menos {"final_answer": str, "intent": str, "dispatch_mode": str}
        """
        if not request_id:
            request_id = str(uuid.uuid4())

        intent = routing_decision.intent if routing_decision else "general"
        start  = time.time()

        try:
            # ── Verificar permiso de rol antes de despachar ───────────────────
            if intent in _DIRECT_DISPATCH:
                agent_name   = _DIRECT_DISPATCH[intent]
                min_role     = _AGENT_MIN_ROLE.get(agent_name, "user")
                from interfaces.api.auth import has_min_role
                if not has_min_role(user_role, min_role):
                    role_labels = {"operator": "operator o admin", "admin": "admin"}
                    needed = role_labels.get(min_role, min_role)
                    logger.warning(
                        f"[dispatcher] Acceso denegado: user_id={user_id} "
                        f"role={user_role} agent={agent_name} required={min_role}"
                    )
                    return {
                        "final_answer":  (
                            f"⛔ No tienes permiso para usar este agente. "
                            f"Se requiere rol *{needed}*."
                        ),
                        "intent":        intent,
                        "request_id":    request_id,
                        "dispatch_mode": "denied",
                        "elapsed_ms":    0.0,
                    }

            if intent == "chat":
                # Ruta rápida: charla simple → una llamada al modelo chico.
                # Si el modelo chico falla, cae al pipeline (comportamiento seguro).
                try:
                    from orchestration.fast_chat import handle_fast_chat
                    result = await handle_fast_chat(
                        question=question,
                        user_id=user_id,
                        request_id=request_id,
                        conversation_id=conversation_id,
                        history=history,
                    )
                except Exception as exc:
                    logger.warning(
                        f"[dispatcher] fast_chat falló, fallback a pipeline: {exc}"
                    )
                    result = await self._dispatch_pipeline(
                        question=question,
                        user_id=user_id,
                        tools_map=tools_map,
                        request_id=request_id,
                        conversation_id=conversation_id,
                        history=history,
                    )
            elif intent in _DIRECT_DISPATCH:
                result = await self._dispatch_direct(
                    agent_name=_DIRECT_DISPATCH[intent],
                    question=question,
                    user_id=user_id,
                    intent=intent,
                    request_id=request_id,
                    conversation_id=conversation_id,
                    extra_metadata=extra_metadata,
                )
            elif intent == "general":
                # Triage con el modelo chico: conocimiento general lo responde el
                # 1.7b; si necesita datos/herramientas devuelve None → pipeline (14b).
                # Cualquier fallo del triador también escala al pipeline (seguro).
                result = None
                try:
                    from orchestration.fast_chat import handle_fast_triage
                    result = await handle_fast_triage(
                        question=question,
                        user_id=user_id,
                        request_id=request_id,
                        conversation_id=conversation_id,
                        history=history,
                    )
                except Exception as exc:
                    logger.warning(f"[dispatcher] fast_triage falló, escala a pipeline: {exc}")
                if result is None:
                    result = await self._dispatch_pipeline(
                        question=question,
                        user_id=user_id,
                        tools_map=tools_map,
                        request_id=request_id,
                        conversation_id=conversation_id,
                        history=history,
                    )
            else:
                result = await self._dispatch_pipeline(
                    question=question,
                    user_id=user_id,
                    tools_map=tools_map,
                    request_id=request_id,
                    conversation_id=conversation_id,
                    history=history,
                )

            elapsed_ms = (time.time() - start) * 1000
            result["intent"]        = intent
            result["request_id"]    = request_id
            result["elapsed_ms"]    = round(elapsed_ms, 1)
            result["llm_classified"] = (
                routing_decision.llm_classified if routing_decision else False
            )
            self._record_metrics(
                intent,
                result.get("dispatch_mode", "pipeline"),
                success=True,
                elapsed_ms=round((time.time() - start) * 1000, 1),
            )
            return result

        except Exception as exc:
            logger.error(f"[dispatcher] Error en dispatch (intent={intent}): {exc}", exc_info=True)
            self._record_metrics(intent, "error", success=False)
            return {
                "final_answer":   f"❌ Error procesando tu request: {exc}",
                "intent":         intent,
                "request_id":     request_id,
                "dispatch_mode":  "error",
                "error":          str(exc),
            }

    async def _dispatch_direct(
        self,
        agent_name: str,
        question: str,
        user_id: str,
        intent: str,
        request_id: str,
        conversation_id: str,
        extra_metadata: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """
        Invoca un agente especializado directamente, sin pasar por LangGraph.
        Más rápido para intents claros (SRE, Productivity, Researcher).
        """
        from agents.base.agent_registry import AgentRegistry
        from orchestration.context_factory import ContextFactory

        # Construir contexto especializado por agente
        if intent == "sre":
            ctx = ContextFactory.build_sre_context(
                user_id=user_id,
                request_id=request_id,
                conversation_id=conversation_id,
            )
            task = {"query": question}

        elif intent in ("productivity", "calendar_create"):
            ctx = ContextFactory.build_productivity_context(
                user_id=user_id,
                request_id=request_id,
                conversation_id=conversation_id,
            )
            task = {"user_email": user_id, "query": question}
            if intent == "calendar_create":
                task["action"] = "create_event"

        elif intent == "research":
            ctx = ContextFactory.build_researcher_context(
                user_id=user_id,
                request_id=request_id,
                conversation_id=conversation_id,
            )
            task = {"query": question, "user_email": user_id}

        elif intent == "cto":
            ctx = ContextFactory.build_cto_context(
                user_id=user_id,
                request_id=request_id,
                conversation_id=conversation_id,
            )
            task = {"query": question, "user_email": user_id}

        elif intent in ("dev", "coding"):
            ctx = ContextFactory.build_dev_context(
                user_id=user_id,
                request_id=request_id,
                conversation_id=conversation_id,
            )
            task = {"query": question, "user_email": user_id}
            # El modo autónomo commitea y abre PR sin preguntar: solo se activa
            # con disparador explícito del usuario, nunca por el routing.
            if _wants_autonomous(question):
                task["mode"] = "autonomous"

        elif intent == "coder":
            # Jophiel trabaja en memoria: no toca el repo. `user_id` es la clave
            # que usa retrieve_rag_context (no `user_email`, a diferencia de Gabriel).
            ctx = ContextFactory.build_dev_context(
                user_id=user_id,
                request_id=request_id,
                conversation_id=conversation_id,
            )
            task = {"query": question, "user_id": user_id}

        elif intent == "arch":
            ctx = ContextFactory.build_arch_context(
                user_id=user_id,
                request_id=request_id,
                conversation_id=conversation_id,
            )
            task = {"query": question, "user_email": user_id}

        elif intent == "devops":
            ctx = ContextFactory.build_context(
                user_id=user_id,
                request_id=request_id,
                conversation_id=conversation_id,
                metadata=extra_metadata,
            )
            task = {"query": question, "user_id": user_id}

        elif intent == "reminder":
            # Cassiel no usa skills — solo el LLM de parseo y Postgres.
            ctx = ContextFactory.build_context(
                user_id=user_id,
                request_id=request_id,
                conversation_id=conversation_id,
                skill_names=[],
            )
            task = {"query": question, "user_email": user_id}

        elif intent == "memory":
            # Búsqueda de historial: pg_trgm + mensajes crudos, sin LLM.
            # El user_id viene del JWT — Zaphkiel jamás lo recibe del modelo.
            ctx = ContextFactory.build_context(
                user_id=user_id,
                request_id=request_id,
                conversation_id=conversation_id,
                skill_names=[],
            )
            task = {"action": "search_history", "user_id": user_id, "query": question}

        else:
            ctx = ContextFactory.build_context(
                user_id=user_id,
                request_id=request_id,
                conversation_id=conversation_id,
                metadata=extra_metadata,
            )
            task = {"query": question}

        try:
            agent  = AgentRegistry.get(agent_name, ctx)
            result = await agent.run(task)
        except Exception as exc:
            logger.error(f"[dispatcher] Agente '{agent_name}' error: {exc}")
            raise

        # Normalizar output del agente directo al formato unificado
        answer = ""
        if result.success and result.output:
            output = result.output
            if isinstance(output, dict):
                answer = _render_tool_output(
                    output.get("response")
                    or output.get("summary")
                    or output.get("result")
                    or output
                )
            else:
                answer = _render_tool_output(output)
        elif not result.success:
            answer = f"❌ {result.error or 'Error desconocido'}"

        return {
            "final_answer":  answer,
            "dispatch_mode": "direct",
            "agent":         agent_name,
            "duration_ms":   result.duration_ms,
            "success":       result.success,
        }

    async def _dispatch_pipeline(
        self,
        question: str,
        user_id: str,
        tools_map: dict[str, Any],
        request_id: str,
        conversation_id: str,
        history: list[Any] | None = None,
    ) -> dict[str, Any]:
        """
        Ejecuta el pipeline LangGraph completo:
        planner → grouper → batch_executor → supervisor
        """
        from orchestration.workflow_engine import run_workflow

        state = await run_workflow(
            question=question,
            user_id=user_id,
            tools_map=tools_map,
            request_id=request_id,
            conversation_id=conversation_id,
            history=history,
        )
        return {
            "final_answer":       state.get("final_answer") or "",
            "dispatch_mode":      "pipeline",
            "supervisor_score":   state.get("supervisor_score", 0),
            "supervisor_decision": state.get("supervisor_decision", ""),
            "retry_count":        state.get("retry_count", 0),
            "plan":               state.get("plan", []),
        }

    def _record_metrics(
        self,
        intent: str,
        mode: str,
        success: bool,
        elapsed_ms: float = 0.0,
    ) -> None:
        """Registra métricas Prometheus del dispatcher."""
        try:
            from observability.metrics import AGENT_REQUESTS_TOTAL, DISPATCHER_LATENCY_SECONDS
            result = "ok" if success else "error"
            AGENT_REQUESTS_TOTAL.labels(intent=intent, mode=mode, result=result).inc()
            if elapsed_ms > 0:
                DISPATCHER_LATENCY_SECONDS.labels(intent=intent, mode=mode).observe(
                    elapsed_ms / 1000
                )
        except Exception:
            pass  # Métricas son best-effort


# ── Función de conveniencia ───────────────────────────────────────────────────

_dispatcher = AgentDispatcher()


async def dispatch(
    question: str,
    user_id: str,
    tools_map: dict[str, Any],
    routing_decision: RoutingDecision | None = None,
    request_id: str = "",
    conversation_id: str = "",
    user_role: str = "user",
    history: list[Any] | None = None,
) -> dict[str, Any]:
    """
    Shortcut funcional que usa la instancia global del dispatcher.

    Equivalente a:
        await AgentDispatcher().dispatch(...)
    """
    return await _dispatcher.dispatch(
        question=question,
        user_id=user_id,
        tools_map=tools_map,
        routing_decision=routing_decision,
        request_id=request_id,
        conversation_id=conversation_id,
        user_role=user_role,
        history=history,
    )
