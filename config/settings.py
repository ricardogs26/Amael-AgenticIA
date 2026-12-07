"""
Configuración centralizada de Amael-AgenticIA.

Todas las variables de entorno de la plataforma se definen aquí
usando Pydantic Settings. Un único punto de verdad para la config.

Uso:
    from config.settings import settings
    url = settings.ollama_base_url
"""
from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """
    Configuración de la plataforma leída desde variables de entorno.

    Los valores por defecto corresponden al entorno Kubernetes en-cluster
    (namespace amael-ia). Para desarrollo local, crear un archivo .env.
    """

    # ── LLM (Ollama — única GPU disponible) ───────────────────────────────────
    ollama_base_url: str = Field(
        default="http://ollama-service:11434",
        alias="OLLAMA_BASE_URL",
    )
    llm_provider: str = Field(
        default="ollama",
        alias="LLM_PROVIDER",
    )
    embed_provider: str = Field(
        default="ollama",
        alias="EMBED_PROVIDER",
    )
    embed_api_key: str | None = Field(default=None, alias="EMBED_API_KEY")
    llm_api_key: str | None = Field(default=None, alias="LLM_API_KEY")
    # URL base del servidor compatible con OpenAI (`…/v1`) cuando LLM_PROVIDER=openai:
    # el `/v1` de Ollama hoy, llama-server después. Sin ella ChatOpenAI iría a api.openai.com.
    llm_base_url: str | None = Field(default=None, alias="LLM_BASE_URL")
    llm_model: str = Field(
        default="qwen2.5:14b",
        alias="LLM_MODEL",
    )
    # Modelo chico para charla simple (saludos, respuestas cortas). Siempre
    # keep_alive en VRAM → respuesta ~1-2s sin invocar el pipeline completo.
    llm_model_fast: str = Field(
        default="qwen3:1.7b",
        alias="LLM_MODEL_FAST",
    )
    llm_vision_model: str = Field(
        default="qwen2.5-vl:7b",
        alias="LLM_VISION_MODEL",
    )
    llm_embed_model: str = Field(
        default="nomic-embed-text",
        alias="LLM_EMBED_MODEL",
    )
    # ── Tier profundo (instancia ollama-cpu, sin GPU) ─────────────────────────
    # Modelo MoE grande servido 100% en CPU para trabajo asíncrono, de modo que
    # no desaloje al modelo interactivo de la VRAM. Ver
    # k8s/infrastructure/09-ollama-cpu.yaml y
    # docs/benchmarks/ollama-baseline-2026-08-05.md
    #
    # Ambas vacías = tier desactivado → todo sigue yendo a la instancia GPU.
    # Medido 5-ago-2026: 16.7 tok/s decode, 28.6 s de carga en frío. Por eso
    # el timeout del tier profundo es mucho mayor que el de la ruta normal.
    ollama_deep_url: str = Field(
        default="",
        alias="OLLAMA_DEEP_URL",
    )
    llm_model_deep: str = Field(
        default="",
        alias="LLM_DEEP_MODEL",
    )
    # Capas del modelo de embeddings a descargar a GPU. 0 = CPU puro.
    #
    # La RTX 5070 tiene 12 GB y qwen3:14b ocupa 9.6 GB, así que no caben a la
    # vez: cada llamada de embeddings expulsaba el 14b y obligaba a recargarlo
    # entero (medido: 40 de 91 cargas de modelo en 6 h eran de nomic-embed-text,
    # 274 MB desalojando 9.6 GB). En CPU el coste por embedding es de decenas de
    # ms y desaparece el thrashing. Subir a -1 para devolverlo a GPU.
    embed_num_gpu: int = Field(
        default=0,
        alias="EMBED_NUM_GPU",
    )

    # A2 (7-ago-2026): los embeddings viven en el Ollama de CPU. El cómputo ya
    # era CPU (embed_num_gpu=0); moverlos de SERVIDOR libera al de GPU de
    # hospedar nomic-embed-text, elimina la carrera del postStart y permite
    # FLASH_ATTENTION + KV q8_0 globales sin romper al embedder (la mina
    # documentada en k8s/infrastructure/05-ollama.yaml).
    ollama_embed_url: str = Field(
        default="http://ollama-cpu-service:11434",
        alias="OLLAMA_EMBED_URL",
    )

    # ── Agents split — Phase 1 (feature flag) ────────────────────────────────
    # Controla si agents/sre/ y agents/devops/ corren in-process dentro del
    # backend o se delegan por HTTP a raphael-service y camael-service.
    # Default "inprocess" = comportamiento actual sin cambios.
    # En Phase 2/3 se flipa a "remote" tras canary.
    agents_mode: Literal["inprocess", "remote"] = Field(
        default="inprocess",
        alias="AGENTS_MODE",
        description="inprocess: SRE/DevOps corren dentro del backend. "
                    "remote: se llaman por HTTP a raphael-service y camael-service.",
    )
    # CAMAEL_MODE — flag SEPARADO de AGENTS_MODE para canary independiente.
    # Default "inprocess" incluso si AGENTS_MODE=remote, porque el canary de
    # Raphael (Fase 2) y el de Camael (Fase 3) se activan en commits distintos.
    # Ver docs/superpowers/specs/2026-04-23-phase-3-camael-standalone-design.md §7
    camael_mode: Literal["inprocess", "remote"] = Field(
        default="inprocess",
        alias="CAMAEL_MODE",
        description="inprocess: agents/devops/ corre dentro del proceso. "
                    "remote: se delega por HTTP a camael-service:8003.",
    )
    raphael_service_url: str = Field(
        default="http://raphael-service:8002",
        alias="RAPHAEL_SERVICE_URL",
    )
    camael_service_url: str = Field(
        default="http://camael-service:8003",
        alias="CAMAEL_SERVICE_URL",
    )

    # ── Servicios internos ────────────────────────────────────────────────────
    k8s_agent_url: str = Field(
        default="http://k8s-agent-service:8002",
        alias="K8S_AGENT_URL",
    )
    productivity_service_url: str = Field(
        default="http://productivity-service:8001",
        alias="PRODUCTIVITY_SERVICE_URL",
    )
    whatsapp_bridge_url: str = Field(
        default="http://whatsapp-bridge-service:3000",
        alias="WHATSAPP_BRIDGE_URL",
    )
    whatsapp_personal_url: str = Field(
        default="http://whatsapp-personal-service:3001",
        alias="WHATSAPP_PERSONAL_URL",
    )
    piper_service_url: str = Field(
        default="http://piper-service:8010",
        alias="PIPER_SERVICE_URL",
    )

    # ── Seguridad ─────────────────────────────────────────────────────────────
    internal_api_secret: str = Field(alias="INTERNAL_API_SECRET")
    jwt_secret_key: str = Field(alias="JWT_SECRET_KEY")
    jwt_algorithm: str = "HS256"
    session_secret_key: str = Field(alias="SESSION_SECRET_KEY")

    # ── OAuth (Google) ────────────────────────────────────────────────────────
    google_client_id: str | None = Field(default=None, alias="GOOGLE_CLIENT_ID")
    google_client_secret: str | None = Field(default=None, alias="GOOGLE_CLIENT_SECRET")
    google_redirect_uri: str = Field(
        default="https://amael-ia.richardx.dev/auth/callback",
        alias="GOOGLE_REDIRECT_URI",
    )

    # Control de acceso gestionado en PostgreSQL (user_profile + user_identities)
    # El admin_phone se usa en el day-planner para notificaciones WhatsApp
    admin_phone: str = Field(default="521XXXXXXXXXX", alias="ADMIN_PHONE")

    # ── Recepcionista de WhatsApp (números no registrados) ───────────────────
    reception_max_per_phone: int = Field(default=15, alias="RECEPTION_MAX_PER_PHONE")
    reception_max_per_day: int = Field(default=100, alias="RECEPTION_MAX_PER_DAY")

    # ── PostgreSQL ────────────────────────────────────────────────────────────
    postgres_host: str = Field(default="postgres-service", alias="POSTGRES_HOST")
    postgres_port: int = Field(default=5432, alias="POSTGRES_PORT")
    postgres_db: str = Field(default="amael", alias="POSTGRES_DB")
    postgres_user: str = Field(default="amael", alias="POSTGRES_USER")
    postgres_password: str = Field(alias="POSTGRES_PASSWORD")
    postgres_pool_min: int = Field(default=2, alias="POSTGRES_POOL_MIN")
    postgres_pool_max: int = Field(default=10, alias="POSTGRES_POOL_MAX")

    # ── Redis ─────────────────────────────────────────────────────────────────
    redis_host: str = Field(default="redis-service", alias="REDIS_HOST")
    redis_port: int = Field(default=6379, alias="REDIS_PORT")
    redis_db: int = Field(default=0, alias="REDIS_DB")

    # ── Qdrant ────────────────────────────────────────────────────────────────
    qdrant_url: str = Field(default="http://qdrant-service:6333", alias="QDRANT_URL")
    qdrant_api_key: str | None = Field(default=None, alias="QDRANT_API_KEY")

    # ── MinIO ─────────────────────────────────────────────────────────────────
    minio_endpoint: str = Field(default="minio-service:9000", alias="MINIO_ENDPOINT")
    minio_access_key: str = Field(alias="MINIO_ACCESS_KEY")
    minio_secret_key: str = Field(alias="MINIO_SECRET_KEY")
    minio_secure: bool = Field(default=False, alias="MINIO_SECURE")
    minio_bucket: str = Field(default="amael-uploads", alias="MINIO_BUCKET")

    # ── Observabilidad ────────────────────────────────────────────────────────
    otel_endpoint: str = Field(
        default="http://otel-collector.observability.svc.cluster.local:4317",
        alias="OTEL_EXPORTER_OTLP_ENDPOINT",
    )
    otel_service_name: str = Field(default="amael-backend", alias="OTEL_SERVICE_NAME")
    prometheus_port: int = Field(default=8000, alias="PROMETHEUS_PORT")

    # ── Rate Limiting ─────────────────────────────────────────────────────────
    rate_limit_max: int = Field(default=15, alias="RATE_LIMIT_MAX")
    rate_limit_window: int = Field(default=60, alias="RATE_LIMIT_WINDOW")

    # ── Agente SRE (k8s-agent) ────────────────────────────────────────────────
    sre_loop_interval_seconds: int = Field(default=60, alias="SRE_LOOP_INTERVAL")
    sre_confidence_threshold: float = Field(default=0.7, alias="SRE_CONFIDENCE_THRESHOLD")
    sre_max_restarts_per_hour: int = Field(default=3, alias="SRE_MAX_RESTARTS_PER_HOUR")
    sre_circuit_breaker_threshold: int = Field(default=5, alias="SRE_CB_THRESHOLD")
    sre_circuit_breaker_reset: int = Field(default=300, alias="SRE_CB_RESET_SECONDS")
    sre_prometheus_url: str = Field(
        default="http://kube-prometheus-stack-prometheus.observability:9090",
        alias="PROMETHEUS_URL",
    )
    sre_namespace: str = Field(default="amael-ia", alias="SRE_NAMESPACE")
    sre_lease_name: str = Field(default="sre-agent-leader", alias="SRE_LEASE_NAME")

    # ── Vault ─────────────────────────────────────────────────────────────────
    vault_addr: str = Field(
        default="http://vault.vault.svc.cluster.local:8200",
        alias="VAULT_ADDR",
    )
    vault_role: str = Field(default="amael-productivity", alias="VAULT_ROLE")

    # ── Gabriel — GitHub defaults ─────────────────────────────────────────────
    github_default_owner: str = Field(default="", alias="GABRIEL_GITHUB_OWNER")
    github_default_repo:  str = Field(default="", alias="GABRIEL_GITHUB_REPO")
    github_default_branch: str = Field(default="main", alias="GABRIEL_GITHUB_BRANCH")

    # ── Entorno ───────────────────────────────────────────────────────────────
    environment: str = Field(default="production", alias="ENVIRONMENT")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "extra": "ignore",
        "populate_by_name": True,
    }

    # ── Validadores de seguridad ──────────────────────────────────────────────

    @field_validator("jwt_secret_key", "internal_api_secret", "session_secret_key")
    @classmethod
    def validate_secret_length(cls, v: str, info) -> str:
        if len(v) < 28:
            raise ValueError(
                f"{info.field_name} debe tener al menos 28 caracteres "
                f"(actual: {len(v)}). Genera uno con: openssl rand -hex 32"
            )
        return v

    @field_validator("jwt_secret_key")
    @classmethod
    def validate_jwt_not_default(cls, v: str) -> str:
        insecure = {"dev-secret", "secret", "changeme", "password", "jwt-secret"}
        if v.lower() in insecure:
            raise ValueError("JWT_SECRET_KEY usa un valor inseguro conocido")
        return v

    # ── Propiedades derivadas ─────────────────────────────────────────────────

    @property
    def postgres_dsn(self) -> str:
        return (
            f"postgresql://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @property
    def is_development(self) -> bool:
        return self.environment == "development"

    @field_validator("log_level")
    @classmethod
    def validate_log_level(cls, v: str) -> str:
        valid = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        upper = v.upper()
        if upper not in valid:
            raise ValueError(f"log_level debe ser uno de {valid}")
        return upper


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """
    Retorna la instancia singleton de Settings.
    Usa lru_cache para que solo se lea el entorno una vez.

    En tests, invalida el cache con get_settings.cache_clear()
    para inyectar configuración diferente.
    """
    return Settings()


# Instancia global — importar directamente en el código
settings = get_settings()
