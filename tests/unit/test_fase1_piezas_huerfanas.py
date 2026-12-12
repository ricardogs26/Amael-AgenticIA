"""Fase 1 — desbloquear piezas huérfanas de Amael-AgenticIA.

Tres piezas estaban implementadas pero inalcanzables desde el chat:

  1. `TTS_TOOL` y `CODE_GENERATION` tienen handlers en el executor
     (`agents/executor/step_handlers.py`) pero el prompt del planner no los
     mencionaba, así que el LLM jamás los generaba.
  2. El intent `coder` existía en `_DIRECT_DISPATCH` pero no en
     `_INTENT_TO_AGENTS`, así que el router LLM nunca podía devolverlo y
     Jophiel (generación de código en memoria) era inalcanzable.
  3. El modo autónomo de Gabriel (`_autonomous_pipeline`) nunca recibía
     `mode: "autonomous"` porque `_dispatch_direct` construía el task sin él.

Estos tests fijan el cableado. El caso de TTS es el más sutil: el audio ya se
envía solo desde `interfaces/api/routers/chat.py` (`_send_voice_note`), así que
exponer `TTS_TOOL` al planner sin criterio duplicaba la síntesis.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from agents.planner.prompts import PLANNER_SYSTEM_PROMPT
from orchestration import agent_dispatcher, agent_router
from orchestration.agent_dispatcher import AgentDispatcher


class TestPlannerConocePiezasHuerfanas:
    """1.1 — el planner debe conocer TTS_TOOL y CODE_GENERATION."""

    @pytest.mark.parametrize("step_type", ["TTS_TOOL", "CODE_GENERATION"])
    def test_step_type_mencionado_en_prompt(self, step_type):
        assert step_type in PLANNER_SYSTEM_PROMPT

    def test_code_generation_documenta_formatos_que_el_handler_parsea(self):
        """El handler solo reconoce `read`, `create_branch` y `pull_request`.
        Si el prompt no documenta esos formatos, el paso cae al fallback
        de texto libre y no opera el repo."""
        for formato in ("read ", "create_branch ", "pull_request "):
            assert formato in PLANNER_SYSTEM_PROMPT

    def test_tts_tool_acotado_a_destino_distinto(self):
        """El audio del chat actual ya lo envía chat.py; TTS_TOOL es para
        enviarlo a otro número. Sin esta cota se sintetiza dos veces."""
        assert "destino" in PLANNER_SYSTEM_PROMPT.lower()
        assert "dos veces" in PLANNER_SYSTEM_PROMPT


class TestRouterEnrutaACoder:
    """1.2 — el intent `coder` debe ser alcanzable y distinto de `dev`."""

    def test_coder_esta_en_intent_to_agents(self):
        assert "coder" in agent_router._INTENT_TO_AGENTS
        assert agent_router._INTENT_TO_AGENTS["coder"] == ["coder"]

    def test_coder_en_prompt_de_clasificacion_llm(self):
        """Sin estar en la lista del prompt, el LLM no puede devolverlo
        aunque `_INTENT_TO_AGENTS` ya lo acepte."""
        assert "coder" in agent_router._LLM_ROUTING_PROMPT

    def test_coder_y_dev_son_intents_distintos(self):
        """Jophiel genera código en memoria; Gabriel cambia el repo.
        Colapsarlos perdería la distinción."""
        assert agent_router._INTENT_TO_AGENTS["coder"] != agent_router._INTENT_TO_AGENTS["dev"]

    async def test_llm_puede_devolver_coder(self):
        """Con el LLM clasificando `coder`, el router debe respetarlo.

        Se usa una frase que NO matchea ninguna keyword rule para forzar el
        fallback LLM. «escribe una función que valide un email» matchea
        «email» en la regla de `productivity` antes de llegar al LLM;
        «escribe una función lambda que valide un formato de fecha» no
        matchea ninguna y sí llega al fallback.
        """
        router = agent_router.AgentRouter()
        with patch.object(
            agent_router.AgentRouter,
            "_route_with_llm",
            AsyncMock(
                return_value=agent_router.RoutingDecision(
                    intent="coder", agents=["coder"], confidence=0.8,
                    routing_reason="llm", llm_classified=True,
                )
            ),
        ):
            d = await router.route("escribe una función lambda que valide un formato de fecha")
        assert d.intent == "coder"
        assert d.agents == ["coder"]


class TestModoAutonomoDeGabriel:
    """1.3 — el modo autónomo se activa solo con pedido explícito."""

    @pytest.mark.parametrize("frase", [
        "arregla el bug del parser y ábreme un PR",
        "haz el cambio y abre un pull request",
        "implementa el fix y commitealo",
        "aplica el cambio al repo",
        "corrígelo y súbelo",
        "ábre un PR",
        "abreme un PR",
        "haz un commit",
    ])
    def test_disparadores_explicitos(self, frase):
        assert agent_dispatcher._wants_autonomous(frase) is True

    @pytest.mark.parametrize("frase", [
        "arregla el bug del parser",           # sin pedido de entrega
        "cómo hago un pull request en github", # pregunta, no orden
        "explícame qué es un commit",
        "refactoriza esta función",
        "",
    ])
    def test_sin_disparador_no_se_activa(self, frase):
        """El modo autónomo commitea y abre PR sin preguntar: activarlo por
        el simple routing sorprendería al usuario con cambios en el repo."""
        assert agent_dispatcher._wants_autonomous(frase) is False

    async def test_dispatch_direct_pasa_mode_autonomous(self):
        """El task que recibe Gabriel debe llevar `mode` cuando hay disparador."""
        captured: dict = {}

        class FakeAgent:
            async def run(self, task):
                captured.update(task)
                from core.agent_base import AgentResult
                return AgentResult(success=True, output={"response": "ok"},
                                   agent_name="gabriel", duration_ms=1.0)

        dispatcher = AgentDispatcher()
        with patch("agents.base.agent_registry.AgentRegistry.get", return_value=FakeAgent()), \
             patch("orchestration.context_factory.ContextFactory.build_dev_context") as ctx:
            ctx.return_value = object()
            await dispatcher._dispatch_direct(
                agent_name="gabriel",
                question="arregla el bug y ábreme un PR",
                user_id="ricardo@example.com",
                intent="dev",
                request_id="r1",
                conversation_id="c1",
                extra_metadata=None,
            )

        assert captured.get("mode") == "autonomous"

    async def test_dispatch_direct_sin_disparador_no_pasa_mode(self):
        captured: dict = {}

        class FakeAgent:
            async def run(self, task):
                captured.update(task)
                from core.agent_base import AgentResult
                return AgentResult(success=True, output={"response": "ok"},
                                   agent_name="gabriel", duration_ms=1.0)

        dispatcher = AgentDispatcher()
        with patch("agents.base.agent_registry.AgentRegistry.get", return_value=FakeAgent()), \
             patch("orchestration.context_factory.ContextFactory.build_dev_context") as ctx:
            ctx.return_value = object()
            await dispatcher._dispatch_direct(
                agent_name="gabriel",
                question="arregla el bug del parser",
                user_id="ricardo@example.com",
                intent="dev",
                request_id="r1",
                conversation_id="c1",
                extra_metadata=None,
            )

        assert "mode" not in captured


class TestJophielRecibeUserIdCorrecto:
    """Jophiel lee `user_id` para el RAG; Gabriel lee `user_email`. Pasar la
    clave equivocada deja al agente sin contexto del proyecto."""

    async def test_coder_pasa_user_id(self):
        captured: dict = {}

        class FakeAgent:
            async def run(self, task):
                captured.update(task)
                from core.agent_base import AgentResult
                return AgentResult(success=True, output={"response": "ok"},
                                   agent_name="jophiel", duration_ms=1.0)

        dispatcher = AgentDispatcher()
        with patch("agents.base.agent_registry.AgentRegistry.get", return_value=FakeAgent()), \
             patch("orchestration.context_factory.ContextFactory.build_dev_context") as ctx:
            ctx.return_value = object()
            await dispatcher._dispatch_direct(
                agent_name="jophiel",
                question="escribe una función que valide un email",
                user_id="ricardo@example.com",
                intent="coder",
                request_id="r1",
                conversation_id="c1",
                extra_metadata=None,
            )

        assert captured.get("user_id") == "ricardo@example.com"
        assert "user_email" not in captured