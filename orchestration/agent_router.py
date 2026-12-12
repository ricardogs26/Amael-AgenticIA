"""
AgentRouter — mapea un request al agente o workflow apropiado.

Estrategia:
  1. Fast-path: keyword matching (determinístico, sin LLM, conf=0.9)
  2. Fallback LLM: clasificación semántica cuando no hay keyword match
  3. Default: workflow estándar (planner → executor → supervisor)
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field

from knowledge.intencion import PATRON as PATRON_CONOCIMIENTO

logger = logging.getLogger("orchestration.router")

_OLLAMA_URL = os.environ.get("OLLAMA_BASE_URL", "http://ollama-service:11434")
_MODEL_NAME = os.environ.get("MODEL_NAME", "qwen2.5:14b")


@dataclass
class RoutingDecision:
    """Resultado del router: intent detectado y agentes a invocar."""
    intent: str
    agents: list[str]
    confidence: float
    routing_reason: str
    llm_classified: bool = False
    metadata: dict = field(default_factory=dict)


# ── Reglas keyword (orden importa: más específico primero) ────────────────────
_KEYWORD_RULES = [
    # Conocimiento del vault: va antes que todo para que «Amael Code» no caiga en dev.
    (PATRON_CONOCIMIENTO, "knowledge", ["planner", "executor", "supervisor"]),
    # Crear evento de calendario — Haniel `create_event`. Va PRIMERO: «agenda
    # esta cita» no es un pendiente ni una lectura de agenda. Solo se evalúa
    # sobre el ENCABEZADO del mensaje (ver _CALENDAR_HEAD_CHARS en route()):
    # la orden viene al frente y el reenvío fusionado detrás puede decir
    # «agenda tu cita» en tercera persona.
    (r"\b(ag[eé]nda(me|lo|la)|(?<!necesito\s)(?<!que\s)agendar(lo|la|me)?|"
     r"agenda\s+(esta|esto|este|la|el|una?)\b|"
     r"pon(me|lo|la)?\s+(en\s+)?(mi|el|la)\s+(calendario|agenda)|"
     r"mete(me|lo|la)?\s+(en\s+)?(mi|el|la)\s+(calendario|agenda)|"
     r"a[ñn]ade(me|lo|la)?\s+(a|en)\s+(mi|el|la)\s+(calendario|agenda)|"
     r"anota(me|lo|la)?\s+en\s+(mi|el|la)\s+(calendario|agenda)|"
     r"crea(me)?\s+(un\s+)?evento)\b",
     "calendar_create", ["productivity"]),
    # Recordatorios / tareas programadas — Cassiel.
    # DEBE ir antes que "memory" (cuyo patrón atrapa recuerda|recordar) y que
    # "productivity" (que atrapa schedule|agenda): «recuérdame X cada lunes» es
    # un job, no una consulta de memoria ni un evento de calendario.
    (r"\b(recu[eé]rdame|recordatorio|record[aá]rmelo|"
     r"(m[aá]ndame|env[ií]ame|avisame|av[ií]same)\s+.*\b(cada|todos\s+los|diario|a\s+las)|"
     r"cada\s+(hora|d[ií]a|semana|mes|lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo)|"
     r"tengo\s+que\b|anota(me)?\b|apunta\b|/?pendientes?\b|"
     r"ya\s+lo\s+hice|ya\s+(compr[eé]|pagu[eé]|termin[eé]|fui)\b|"
     r"cancela\s+la\s+del?\b|no\s+me\s+interesa\b|deja\s+de\s+avisarme\b|"
     r"necesito\s+(agendar|comprar|llamar|pagar|revisar|renovar|llevar|recoger)\b|"
     r"todos\s+los\s+d[ií]as|tareas?\s+programadas?|mis\s+recordatorios|"
     # Conjugaciones de «recordar» («recuerda de mi mañana…», «me recuerdes
     # mañana…» — transcripciones de voz, caso real 16-ago) seguidas de una
     # referencia temporal cercana. OJO: «la próxima semana» sí, «la semana
     # pasada» no — esa es una consulta de memoria.
     r"recuerd\w*\b.{0,60}\b(ma[nñ]ana|hoy|pasado\s+ma[nñ]ana|a\s+las?\s+\d|"
     r"el\s+(lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo)|"
     r"la\s+pr[oó]xima\s+semana))\b",
     "reminder", ["scheduler"]),
    # SRE / incidentes
    (r"\b(incident|anomaly|crash\s*loop|oom|circuit.breaker|sre|postmortem|slo)\b",
     "sre", ["sre"]),
    # K8s / infraestructura
    (r"\b(pod|deployment|namespace|kubectl|k8s|kubernetes|cluster|node|ingress|service|pvc|helm)\b",
     "kubernetes", ["devops", "sre"]),
    # Monitoreo / métricas
    (r"\b(prometheus|grafana|metric|alert|latency|dashboard|log)\b",
     "monitoring", ["sre", "devops"]),
    # Memoria / historial — SOLO cuando el usuario pregunta («¿recuerdas…?»,
    # «¿te acuerdas…?», «¿qué te dije…?»). El `recuerdas?` viejo atrapaba
    # «te recuerda tu cita» de un recordatorio reenviado (10-oct-2026) y
    # Zaphkiel contestaba con el historial de «hola».
    (r"\b(remember|recall|history|last\s*time|previously|recuerdas|recuerdo|"
     r"te\s+acuerdas|qu[eé]\s+(te\s+)?dije|historial|recordar)\b",
     "memory", ["memory"]),
    # Productividad. OJO: esta regla se salta para textos largos pegados
    # (> _PRODUCTIVITY_MAX_LEN) — un aviso escolar que MENCIONA «agenda» no es
    # una petición de calendario/correo (caso real 17-ago). Ver route().
    (r"\b(calendar|meeting|email|gmail|schedule|event|agenda|correo|cita|reunion)\b",
     "productivity", ["productivity"]),
    # CTO / estrategia tecnológica (antes que coding para evitar falsos positivos)
    (r"\b(estrategia|roadmap|visi[oó]n\s*t[eé]cn|tech\s*lead|cto|planificaci[oó]n\s*t[eé]cn|decisi[oó]n\s*t[eé]cn)\b",
     "cto", ["cto"]),
    # Arquitectura de software (antes que coding)
    (r"\b(adr|architecture\s*decision|dise[nñ]o\s*de\s*sistema|hexagonal|clean\s*arch|domain.driven|patr[oó]n\s*de\s*dise[nñ]o|contrato\s*api|api\s*contract)\b",
     "arch", ["arch"]),
    # Código / desarrollo
    (r"\b(code|function|class|refactor|implement|bug|error|exception|debug|script|pull\s*request|\bpr\b|commit)\b",
     "dev", ["dev"]),
    # Investigación / documentos
    (r"\b(search|find|look\s*up|documentation|explain|buscar|documento|pdf|docx)\b",
     "research", ["researcher"]),
    # QA / validación — Phanuel. `tests?` cubre singular Y plural: la regla
    # vieja pedía `\btest\b` y «qué tests debo correr» caía a general (10-ago).
    # También rutea por nombre («Phanuel…») y por vocabulario de QA.
    (r"\b(phanuel|validate|tests?|checks?|verify|assert|validar|verificar|"
     r"probar|pruebas?|pytest|qa|cobertura|coverage|suite\s+de\s+tests?)\b",
     "qa", ["qa"]),
    # Charla social — DEBE ir al final: solo aplica si NINGUNA regla técnica matcheó.
    # Saludos, agradecimientos y despedidas → ruta rápida con modelo chico.
    (r"^\s*(hola|hey|holi|buen[oa]s?\s*(d[ií]as|tardes|noches)?|qu[eé]\s*tal|c[oó]mo\s*est[aá]s|c[oó]mo\s*va|gracias|muchas\s*gracias|ok|okay|vale|perfecto|genial|adi[oó]s|hasta\s*luego|nos\s*vemos|buen\s*d[ií]a|saludos)\b[\s!.,]*$",
     "chat", ["chat"]),
]

# Un texto más largo que esto no es una petición directa de productividad:
# las keywords (agenda, correo, fecha…) aparecen como MENCIÓN, no como orden.
_PRODUCTIVITY_MAX_LEN = 400

# La orden de agendar se busca solo al frente del mensaje: lo que sigue a
# «[Texto reenviado previamente…]» es texto ajeno.
_CALENDAR_HEAD_CHARS = 200


_INTENT_TO_AGENTS = {
    "calendar_create": ["productivity"],
    "reminder":     ["scheduler"],
    "sre":          ["sre"],
    "kubernetes":   ["devops", "sre"],
    "monitoring":   ["sre", "devops"],
    "productivity": ["productivity"],
    "cto":          ["cto"],
    "dev":          ["dev"],
    "coder":        ["coder"],      # Jophiel — código en memoria, sin tocar el repo
    "arch":         ["arch"],
    "coding":       ["dev"],        # alias legacy → dev
    "research":     ["researcher"],
    "memory":       ["memory"],
    "qa":           ["qa"],
    "chat":         ["chat"],
    "general":      ["planner", "executor", "supervisor"],
}

_LLM_ROUTING_PROMPT = """Clasifica la siguiente pregunta en uno de estos intents:
reminder, sre, kubernetes, monitoring, productivity, cto, dev, coder, arch, research, memory, qa, general

Reglas:
- reminder: recordatorios y tareas programadas recurrentes ("recuérdame", "mándame X cada día", listar/pausar/borrar tareas programadas)
- sre: incidentes, anomalías, circuit breaker, postmortem, SLO
- kubernetes: pods, deployments, namespaces, kubectl, cluster, nodos
- monitoring: prometheus, grafana, métricas, alertas, latencia, dashboards
- productivity: calendario, eventos, emails, gmail, agenda, organizar día
- cto: estrategia tecnológica, roadmap, visión, decisiones ejecutivas, planificación tech
- dev: Gabriel — cambiar el REPOSITORIO: commit, pull request, branch, "hazlo y ábreme un PR"
- coder: Jophiel — escribir o transformar código SIN tocar el repo: "escribe una función que...", "refactoriza este snippet", "genera tests para este código", "analiza este código", "docéstate esta función"
  Criterio de desempate: si la petición menciona repo, rama, commit, PR o "aplica el cambio al archivo", es `dev`. Si el usuario pega código o pide código nuevo sin mencionar el repo, es `coder`.
- arch: diseño de sistema, ADR, patrones de diseño, arquitectura hexagonal, contrato API
- research: buscar, documentos, PDF, explicar, investigar, búsqueda web
- memory: recordar, historial, conversación anterior
- qa: Phanuel — tests, pruebas, pytest, cobertura, «qué tests correr», ejecutar la suite de un componente
- general: cualquier otra cosa o preguntas generales

Pregunta: {question}

Responde ÚNICAMENTE con JSON:
{{"intent": "<intent>", "confidence": 0.0-1.0, "reason": "<una frase corta>"}}"""


def _record_routing_metric(intent: str, method: str) -> None:
    """Registra métricas de routing de forma best-effort."""
    try:
        from observability.metrics import ROUTER_DECISIONS_TOTAL
        ROUTER_DECISIONS_TOTAL.labels(intent=intent, method=method).inc()
    except Exception:
        pass


class AgentRouter:
    """
    Enruta un request al/los agente(s) apropiados.

    Estrategia:
      1. Keyword matching rápido (conf=0.9)
      2. Fallback LLM para queries ambiguas (conf variable)
      3. Default general (conf=0.5)

    Uso:
        router = AgentRouter()
        decision = await router.route("¿Cuál es el estado de los pods?")
        # → RoutingDecision(intent="kubernetes", agents=["devops","sre"], conf=0.9)
    """

    async def route(self, question: str) -> RoutingDecision:
        """
        Determina el intent y los agentes para manejar el request.
        """
        q_lower = question.lower()

        # 1. Keyword matching (determinístico, sin LLM)
        for pattern, intent, agents in _KEYWORD_RULES:
            if intent == "productivity" and len(question) > _PRODUCTIVITY_MAX_LEN:
                continue
            haystack = q_lower[:_CALENDAR_HEAD_CHARS] if intent == "calendar_create" else q_lower
            if re.search(pattern, haystack, re.IGNORECASE):
                _record_routing_metric(intent, "keyword")
                return RoutingDecision(
                    intent=intent,
                    agents=agents,
                    confidence=0.9,
                    routing_reason=f"keyword_match: {pattern[:40]}",
                    llm_classified=False,
                )

        # 2. Fallback LLM para queries ambiguas
        llm_decision = await self._route_with_llm(question)
        if llm_decision is not None:
            return llm_decision

        # 3. Default: workflow completo
        _record_routing_metric("general", "default")
        return RoutingDecision(
            intent="general",
            agents=["planner", "executor", "supervisor"],
            confidence=0.5,
            routing_reason="default_workflow",
            llm_classified=False,
        )

    async def _route_with_llm(self, question: str) -> RoutingDecision | None:
        """
        Clasifica el intent usando el LLM cuando el keyword matching no aplica.
        Timeout de 10s — si falla, retorna None para usar el default.
        """
        import concurrent.futures

        prompt = _LLM_ROUTING_PROMPT.format(question=question[:500])
        try:
            from skills.llm.skill import _get_ollama_llm
            llm = _get_ollama_llm()
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
                future = ex.submit(llm.invoke, prompt)
                raw    = future.result(timeout=10)

            raw = raw.strip() if isinstance(raw, str) else str(raw)
            # Extraer JSON de la respuesta
            match = re.search(r"\{.*?\}", raw, re.DOTALL)
            if not match:
                logger.debug(f"[router] LLM no retornó JSON válido: {raw[:100]!r}")
                return None

            data       = json.loads(match.group())
            intent     = data.get("intent", "general").lower().strip()
            confidence = float(data.get("confidence", 0.7))
            reason     = data.get("reason", "llm_classification")

            # Asegurar que el intent es conocido
            if intent not in _INTENT_TO_AGENTS:
                intent = "general"

            agents = _INTENT_TO_AGENTS[intent]
            _record_routing_metric(intent, "llm")
            logger.info(
                f"[router] LLM routing: intent={intent!r} "
                f"conf={confidence:.2f} reason={reason!r}"
            )
            return RoutingDecision(
                intent=intent,
                agents=agents,
                confidence=confidence,
                routing_reason=f"llm: {reason}",
                llm_classified=True,
            )

        except concurrent.futures.TimeoutError:
            logger.debug("[router] LLM routing timeout (10s). Usando default.")
        except Exception as exc:
            logger.debug(f"[router] LLM routing error: {exc}. Usando default.")
        return None
