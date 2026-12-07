# B1 — Clientes del LLM a la fábrica — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Que todo cliente de chat del backend, Raphael y Camael se construya en `agents/base/llm_factory.py`, sin cambiar lo que hoy se le manda a Ollama.

**Architecture:** `get_chat_llm()` gana tres parámetros (`model`, `max_tokens`, `keep_alive`) y los 10 sitios que hoy hacen `ChatOllama(...)` u `OllamaLLM(...)` pasan a llamarla. Cada módulo conserva su función `_get_*llm()` (las pruebas la parchan); solo cambia su cuerpo. Sigue `LLM_PROVIDER=ollama`: el camino `openai` se completa en B2.

**Tech Stack:** Python 3.11, LangChain (`langchain-ollama`), pytest, ruff.

**Spec:** `~/obsidian-vault/lab/2026-12-07-plan-llama-cpp-sustituir-ollama.md` (sección «Backend de Amael: inventario fino», decisión D8-A).

## Global Constraints

- Cero cambio de comportamiento: mismo modelo, URL, temperatura, timeout, `reasoning`, `format`, `num_predict` y `keep_alive` que hoy en cada sitio.
- La temperatura efectiva de quien hoy no la manda es la del Modelfile de `gemma4-uncensored-amael`: **0.25** (medido 7-dic-2026 con `ollama show --parameters`). La fábrica pone 0.7 si no se le pasa, así que esos sitios pasan `temperature=0.25` explícito.
- No se tocan `agents/trader/analyzer.py` ni `agents/trader/chat.py`: son la copia legada del trader (el vivo está en `~/k8s-lab/trader-service`, dinero real, va al final de la fase 1).
- No se tocan los embeddings (`OllamaEmbeddings` en `rag_retriever.py` y en la fábrica): D2-B.
- No se agrega `langchain-openai` ni se cambia ningún ConfigMap.
- Pruebas: `python3 -m pytest -q -m "not e2e" tests/ -p no:cacheprovider` · lint: `ruff check .`
- Nada de `git push`, `docker push` ni `kubectl apply` sin aprobación de Ricardo (tarea 6). Los commits de las tareas 1 a 5 quedan locales hasta entonces.
- Nunca `kubectl set image`; nunca repushear un tag publicado.

## Review Focus

- Un sitio que hoy no manda temperatura y queda en 0.7 por omisión (planner, executor, reporter): la prueba de cada uno afirma `temperature == 0.25`.
- `timeout` que deja de viajar en `client_kwargs`: cada prueba afirma `client_kwargs == {"timeout": N}`.
- El reporter pasa de `OllamaLLM` (devuelve `str`) a modelo de chat (devuelve `AIMessage`): la prueba cubre ambas formas de respuesta, porque las pruebas existentes lo parchan devolviendo `str`.
- Camael con tier profundo configurado debe seguir yendo a `ollama_deep_url` con 300 s; sin él (como hoy en producción), a GPU con 120 s.
- Dos sitios con los mismos argumentos comparten instancia por la caché de la fábrica: ninguno debe mutar el objeto que recibe (`.bind()` devuelve copia; asignar atributos no).

---

### Task 1: La fábrica acepta `model`, `max_tokens` y `keep_alive`

**Files:**
- Modify: `agents/base/llm_factory.py`
- Test: `tests/unit/agents/test_llm_factory.py` (nuevo)

**Interfaces:**
- Produces:
  ```python
  def get_chat_llm(
      temperature: float | None = None,
      timeout: int = 90,
      tier: str = "default",
      reasoning: bool | None = None,
      fmt: str | None = None,
      model: str | None = None,        # None → settings.llm_model; se ignora si tier="deep" está activo
      max_tokens: int | None = None,   # Ollama: num_predict
      keep_alive: int | str | None = None,
  ) -> Any
  ```
  Los tres nuevos entran en la clave de la caché. En el camino `ollama`, `max_tokens` se pasa como `num_predict` y `keep_alive` como `keep_alive`, solo si no son `None`. En los demás proveedores B1 los ignora (B2 los conecta).

- [ ] **Step 1: Pruebas que fallan** — fixture `autouse` que vacía `llm_factory._chat_cache`; con `settings.llm_provider="ollama"`:

```python
def test_model_override():
    llm = get_chat_llm(model="otro:1b")
    assert llm.model == "otro:1b"

def test_sin_model_usa_el_de_settings(monkeypatch):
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

def test_tier_profundo_ignora_model(monkeypatch):
    monkeypatch.setattr(settings, "ollama_deep_url", "http://cpu:11434")
    monkeypatch.setattr(settings, "llm_model_deep", "profundo:30b")
    llm = get_chat_llm(tier="deep", model="otro:1b", timeout=120)
    assert llm.model == "profundo:30b" and llm.base_url == "http://cpu:11434"
    assert llm.client_kwargs == {"timeout": 300}
```

- [ ] **Step 2:** `python3 -m pytest -q tests/unit/agents/test_llm_factory.py -p no:cacheprovider` → FAIL (`unexpected keyword argument 'model'`).
- [ ] **Step 3:** Implementar la firma de arriba en `get_chat_llm` y `_build_chat_llm`; actualizar el docstring.
- [ ] **Step 4:** Misma orden → PASS. `tests/unit/agents/test_memory_consolidation.py` y `productivity/test_brief_fallos.py` siguen en verde.
- [ ] **Step 5:** `git commit -m "feat(llm_factory): model, max_tokens y keep_alive por llamada"`

### Task 2: Pipeline interactivo — planner, executor, supervisor, chat rápido

**Files:**
- Modify: `agents/planner/agent.py` (`_get_llm`), `agents/executor/batch_runner.py` (`_get_llm_reasoning`), `agents/supervisor/quality_scorer.py` (`_get_llm`), `orchestration/fast_chat.py` (`_get_fast_llm`)
- Test: `tests/unit/agents/test_clientes_llm_b1.py` (nuevo)

**Interfaces:**
- Consumes: `get_chat_llm(...)` de la tarea 1.
- Produces: las mismas cuatro funciones, mismo nombre y sin argumentos.

Llamadas exactas (valores de hoy):

| Función | Llamada |
|---|---|
| planner `_get_llm` | `get_chat_llm(temperature=0.25, timeout=60, reasoning=False)` |
| executor `_get_llm_reasoning` | `get_chat_llm(temperature=0.25, timeout=_LLM_REASONING_TIMEOUT)` |
| supervisor `_get_llm` | `get_chat_llm(temperature=0, timeout=60)` |
| fast_chat `_get_fast_llm` | `get_chat_llm(temperature=0.6, timeout=30, reasoning=False, model=settings.llm_model_fast, max_tokens=512, keep_alive=-1)` |

- [ ] **Step 1: Pruebas que fallan** — una por función; reinician el singleton del módulo y la caché de la fábrica, llaman a la función y afirman sobre el objeto devuelto. Ejemplo que fija el patrón; las otras tres siguen la tabla:

```python
def test_planner():
    llm = planner_agent._get_llm()
    assert llm.model == settings.llm_model
    assert llm.base_url == settings.ollama_base_url
    assert llm.temperature == 0.25 and llm.reasoning is False
    assert llm.client_kwargs == {"timeout": 60}
    assert llm.format is None

def test_executor_razona_por_omision():
    llm = batch_runner._get_llm_reasoning()
    assert llm.reasoning is None and llm.temperature == 0.25

def test_fast_chat():
    llm = fast_chat._get_fast_llm()
    assert (llm.model, llm.num_predict, llm.keep_alive) == (settings.llm_model_fast, 512, -1)
```
  Más una prueba de fuente: ninguno de los cuatro archivos contiene `langchain_ollama`.

- [ ] **Step 2:** correr → FAIL (temperatura `None` en planner/executor, y la de fuente).
- [ ] **Step 3:** Cambiar el cuerpo de las cuatro funciones; quitar los imports y anotaciones de `ChatOllama` (anotar `Any`). El singleton de módulo se conserva.
- [ ] **Step 4:** correr el archivo nuevo y `tests/unit -k "planner or executor or supervisor or fast_chat"` → PASS.
- [ ] **Step 5:** `git commit -m "refactor(llm): pipeline interactivo usa la fábrica"`

### Task 3: Extractores con JSON — compromisos, eventos, recepcionista, Cassiel

**Files:**
- Modify: `agents/productivity/commitment_extractor.py:84-89`, `agents/productivity/event_extractor.py:94-103`, `agents/reception/receptionist.py:168-179`, `agents/scheduler/agent.py:315-325`
- Test: `tests/unit/agents/test_clientes_llm_b1.py` (ampliar)

**Interfaces:**
- Consumes: `get_chat_llm(...)`.
- Produces: en cada módulo una función nueva sin argumentos que devuelve el cliente, usada en el punto donde hoy se construye en línea:
  `commitment_extractor._get_llm()`, `event_extractor._get_llm()`, `receptionist._get_llm()`, `scheduler.agent._get_llm()`.

| Módulo | Llamada |
|---|---|
| commitment_extractor | `get_chat_llm(temperature=0.0, timeout=_LLM_TIMEOUT_S, reasoning=False, fmt="json", model=_MODEL)` |
| event_extractor | igual, con su `_LLM_TIMEOUT_S` |
| receptionist | `get_chat_llm(temperature=0.3, timeout=LLM_TIMEOUT_S, reasoning=False, fmt="json", model=settings.llm_model_fast)` |
| scheduler/agent | `get_chat_llm(temperature=0.1, timeout=_LLM_TIMEOUT_S, reasoning=False, fmt="json", model=_MODEL)` |

`_MODEL` sigue leyéndose de `LLM_MODEL` como hoy. Se borra `_OLLAMA_BASE_URL` de los tres módulos que la definen si queda sin uso (la URL la pone la fábrica: `settings.ollama_base_url`, la misma variable `OLLAMA_BASE_URL`).

- [ ] **Step 1: Pruebas que fallan** — una por módulo: `llm = mod._get_llm()`; afirma `model`, `temperature`, `reasoning is False`, `format == "json"`, `client_kwargs == {"timeout": <constante del módulo>}`, y que el archivo no contiene `langchain_ollama`.
- [ ] **Step 2:** correr → FAIL (`has no attribute '_get_llm'`).
- [ ] **Step 3:** Implementar.
- [ ] **Step 4:** correr el archivo nuevo más `tests/unit/agents/productivity tests/unit/agents/reception tests/unit/agents/test_scheduler.py tests/unit/agents/test_cassiel_tasks.py` → PASS.
- [ ] **Step 5:** `git commit -m "refactor(llm): extractores JSON usan la fábrica"`

### Task 4: Raphael y Camael — postmortem y analizador de GitOps

**Files:**
- Modify: `agents/sre/reporter.py:55-85` y `:284-296`, `agents/devops/camael_analyzer.py:90-131`
- Test: `tests/unit/agents/sre/test_postmortem_llm.py` (ajustar), `tests/unit/agents/test_clientes_llm_b1.py` (ampliar)

**Interfaces:**
- Consumes: `get_chat_llm(...)`.
- Produces: `reporter._get_postmortem_llm()` y `camael_analyzer._get_analyzer_llm()` (mismos nombres); `reporter._texto(resp: Any) -> str`, que devuelve `resp` si es `str` y `resp.content` (unido si es lista) si es un mensaje.

| Función | Llamada |
|---|---|
| `_get_postmortem_llm` | `get_chat_llm(temperature=0.25, timeout=POSTMORTEM_TIMEOUT_S)` — tier `default` siempre (decisión del 4-sep-2026: nunca el profundo) |
| `_get_analyzer_llm` | `get_chat_llm(temperature=0, timeout=120, tier="deep", reasoning=False, max_tokens=4096)` — la fábrica ya cae a GPU si el tier profundo no está configurado y sube a 300 s si lo está |

Cambio de transporte que sí ocurre y se acepta: el postmortem pasa de `/api/generate` (`OllamaLLM`) a `/api/chat`. Es requisito de la migración (llama-server y `/v1` son de chat). El razonamiento queda como hoy, por omisión.

- [ ] **Step 1: Pruebas que fallan**

```python
def test_texto_acepta_str_y_mensaje():
    assert reporter._texto("hola") == "hola"
    assert reporter._texto(AIMessage(content="hola")) == "hola"

def test_postmortem_es_modelo_de_chat_en_gpu(monkeypatch):   # con tier profundo configurado
    llm = reporter._get_postmortem_llm()
    assert llm.model == settings.llm_model and llm.base_url == settings.ollama_base_url
    assert llm.client_kwargs == {"timeout": reporter.POSTMORTEM_TIMEOUT_S}
    assert llm.temperature == 0.25

def test_analizador_sin_tier_profundo(monkeypatch):          # ollama_deep_url=""
    llm = camael_analyzer._get_analyzer_llm()
    assert llm.base_url == settings.ollama_base_url
    assert (llm.num_predict, llm.reasoning, llm.temperature) == (4096, False, 0)
    assert llm.client_kwargs == {"timeout": 120}

def test_analizador_con_tier_profundo(monkeypatch):
    # ollama_deep_url="http://cpu:11434", llm_model_deep="profundo:30b"
    llm = camael_analyzer._get_analyzer_llm()
    assert (llm.model, llm.base_url) == ("profundo:30b", "http://cpu:11434")
    assert llm.client_kwargs == {"timeout": 300}
```
  Y una prueba de `_generate_postmortem_sync` con el LLM parchado devolviendo `AIMessage(content='{"impact": "x", ...}')`: el JSON se extrae igual que con `str`.

- [ ] **Step 2:** correr → FAIL.
- [ ] **Step 3:** Implementar; en `_generate_postmortem_sync`, `raw = _texto(future.result(timeout=POSTMORTEM_TIMEOUT_S))`.
- [ ] **Step 4:** `python3 -m pytest -q tests/unit/agents/sre tests/unit/agents/test_clientes_llm_b1.py -p no:cacheprovider` → PASS.
- [ ] **Step 5:** `git commit -m "refactor(llm): postmortem y analizador de Camael usan la fábrica"`

### Task 5: Candado y documentación

**Files:**
- Modify: `tests/unit/agents/test_ollama_params.py`, `CLAUDE.md` (sección «Reglas aprendidas»)

- [ ] **Step 1: Prueba candado** en `test_ollama_params.py`:

```python
_PERMITIDOS = {
    "agents/base/llm_factory.py",
    "agents/researcher/rag_retriever.py",   # embeddings (D2-B)
    "agents/trader/analyzer.py",            # copia legada del trader
    "agents/trader/chat.py",
}

def test_solo_la_fabrica_construye_clientes_de_ollama():
    fuera = sorted(
        str(p.relative_to(_ROOT)) for p in _ROOT.rglob("*.py")
        if "langchain_ollama" in p.read_text()
        and not {"tests", ".venv", "venv", "docs"} & set(p.relative_to(_ROOT).parts)
        and str(p.relative_to(_ROOT)) not in _PERMITIDOS
    )
    assert fuera == []
```
  Ajustar `_CHAT_OLLAMA_SITES` a los tres archivos que aún construyen `ChatOllama`; quitar `test_reasoning_and_scorer_have_real_timeout` y `test_planner_no_razona` (los cubren las pruebas de comportamiento de la tarea 2).
- [ ] **Step 2:** correr → PASS (falla solo si quedó algún sitio sin migrar: corregirlo).
- [ ] **Step 3:** Agregar a `CLAUDE.md`: «**Todo cliente de chat sale de `get_chat_llm()`** (`agents/base/llm_factory.py`): es el único punto donde se cambia de Ollama a `/v1`. Sin temperatura explícita la fábrica pone 0.7, no la del Modelfile (0.25).»
- [ ] **Step 4:** Suite completa: `python3 -m pytest -q -m "not e2e" tests/ -p no:cacheprovider` y `ruff check .` → sin fallas nuevas (comparar contra `main` antes del cambio).
- [ ] **Step 5:** `git commit -m "test(llm): candado, solo la fábrica construye clientes de Ollama"`

### Task 6: Versiones y despliegue (cada paso con aprobación de Ricardo)

**Files:**
- Modify: `k8s/agents/05-backend-deployment.yaml` (1.20.2 → **1.20.3**), `k8s/agents/13-raphael-deployment.yaml` (1.1.51 → **1.1.52**), `k8s/agents/15-camael-deployment.yaml` (1.1.4 → **1.1.5**), `~/k8s-lab/CLAUDE.md` (tabla de versiones), `~/obsidian-vault/amael/historial-versiones.md`

Orden, de menor a mayor alcance; no se avanza si el anterior no quedó verificado:

- [ ] **Step 1: Camael 1.1.5** — build con `APP_MODULE=camael_service.main:app APP_PORT=8003`, `docker inspect … --format '{{.Config.Cmd}}'`, push, `kubectl apply`, `rollout status`. Verificar: en el log aparece `[llm_factory] Chat LLM inicializado … timeout=120s` al primer análisis (o provocarlo con una llamada de prueba al analizador dentro del pod, con tope de tokens).
- [ ] **Step 2: Raphael 1.1.52** — build con `APP_MODULE=raphael_service.main:app APP_PORT=8002`, misma verificación del `Cmd`, push, apply, rollout. Verificar: loop corriendo (`/sre estado`) y un postmortem de prueba generado dentro del pod con `_generate_postmortem_sync` sobre un incidente ficticio: devuelve las 6 claves.
- [ ] **Step 3: Backend 1.20.3** — push a `main` (dispara el CI). Verificar con un mensaje real por cada camino: saludo (chat rápido), pregunta general (planner → executor → supervisor), «recuérdame…» (Cassiel), y los logs sin `Traceback`.
- [ ] **Step 4:** Actualizar tabla de versiones, historial del vault, nota del plan (B1 hecho), cronología, commit y push del vault.

Rollback de cualquiera: regresar el tag en su manifest y `kubectl apply` (las imágenes anteriores siguen en el registry).
