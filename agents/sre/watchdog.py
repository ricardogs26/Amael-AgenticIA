"""
agents.sre.watchdog — vigilante externo de deployments críticos.

Motivación (incidente ollama, 31-jul-2026): el nodo se reinició, dejó 5 pods de
`ollama-deployment` en ContainerStatusUnknown reteniendo la GPU, y el clúster
estuvo ~15 h sin LLM. Raphael sí lo detectó, pero su remediación fallaba y su
notificación estaba mal configurada, así que nadie se enteró.

Este módulo es deliberadamente **independiente** de Raphael:
  - No usa el SRE loop, ni el LLM, ni Qdrant, ni el registry de agentes.
  - Corre como CronJob aparte, en su propio pod y con su propia ServiceAccount.
  - Si Raphael está caído, en CrashLoop o mudo, esto sigue avisando.

Comprueba cinco cosas y manda un WhatsApp si fallan: que los deployments
críticos tengan al menos una réplica disponible, que Vault no esté sellado, que
el PAT de GitHub siga vivo, que el runner self-hosted tome jobs y que los
backups hayan corrido bien hace poco. Nada más — cada función extra es una forma nueva de que el
vigilante falle en silencio.

Lo de Vault entró el 7-ago-2026. Un pod de Vault que reinicia arranca SELLADO
siempre: el proceso corre y el Deployment se ve sano, pero no entrega secretos.
Esa mañana el brief de las 7:00 avisó «no se encontraron credenciales de Google
Calendar, autoriza el acceso» — la autorización estaba intacta; Vault llevaba
cuatro horas sellado tras un reciclado del cluster. Un fallo que solo se nota
por un mensaje engañoso a otra hora es exactamente lo que este módulo existe
para evitar. NO lo abre: solo avisa (las llaves Shamir no viven en el cluster).

Lo del PAT entró el 12-ago-2026 por la misma razón. El token clásico del
github-runner (creado el 17-mar) expiró y el runner llevaba ~5 días en
CrashLoop pidiendo su registration token con un 401. Ese PAT no solo registra
al runner: es el que Camael usa para abrir PRs en el flujo GitOps y el que
mueve el deploy del CI. O sea, un secreto caducado apaga tres cosas a la vez y
no aparece rojo en ningún Deployment que el watchdog ya mirara — el runner
efímero entra y sale de 0 réplicas por diseño, así que vigilarle las réplicas
sería puro ruido. Lo que se vigila es la credencial, y con anticipación: el
valor está en avisar ANTES del 401, no en confirmarlo cinco días después.

Lo de los backups entró el 23-sep-2026. Los CronJobs de postgres y qdrant
descargaban `mc` de dl.min.io en cada corrida; MinIO retiró esa descarga (410
Gone) y los respaldos fallaron del 12 al 23-sep sin que nadie lo supiera: las
PrometheusRule de `08-backup-alerts.yaml` se evalúan pero Alertmanager está
apagado, así que no avisan a nadie. Un Job fallido no pinta rojo ningún
Deployment. Se lee `status.lastSuccessfulTime` del CronJob — cubre también a
los jobs lanzados a mano con `--from=cronjob`.

Lo de la WAN entró el 24-oct-2026. La casa tiene dos internet en el ER605:
Infinitum (principal) y Starlink (respaldo con Link Backup). El 23-oct Starlink
murió de madrugada con el enlace arriba y el router siguió mandándole tráfico;
reparado eso, el failover funciona — pero es SILENCIOSO: si Infinitum cae, todo
sigue andando por Starlink y nadie se entera de que ya no hay respaldo. Se mira
el ASN de la IP pública de salida (ipinfo.io): si deja de ser el del principal
por más de WATCHDOG_WAN_BACKUP_MIN, se avisa; al volver, se avisa que regresó.

El correo entró el 31-oct-2026. El 30-oct el bridge perdió la sesión y los avisos
del watchdog dejaron de salir sin que nadie se enterara: si el canal es lo que se
cayó, avisar por ese mismo canal no sirve. El SMTP solo se usa si WhatsApp falla
y su credencial vive en un Secret, no en Vault: Vault sellado es uno de los avisos.

La señal de vida entró el mismo día. Si caen el nodo, el cluster o el internet,
este módulo tampoco corre: el Worker `vigilante-lab` (GitOps-Infra/vigilante-externo)
recibe un latido por corrida y avisa cuando deja de llegar.

Uso:
    python -m agents.sre.watchdog

Env vars:
    WATCHDOG_DEPLOYMENTS   CSV `namespace/nombre` (default: los de amael-ia)
    WATCHDOG_REALERT_MIN   minutos entre avisos repetidos del mismo recurso (60)
    WATCHDOG_VAULT_ADDR    URL de Vault ("" desactiva el chequeo)
    WATCHDOG_GITHUB_TOKEN  PAT a validar ("" desactiva el chequeo)
    WATCHDOG_GITHUB_API    API de GitHub (default https://api.github.com)
    WATCHDOG_GH_EXPIRY_DAYS  días de anticipación del aviso de expiración (7)
    WATCHDOG_GH_REPOS      CSV owner/repo cuyos jobs self-hosted se vigilan
    WATCHDOG_RUNNER_QUEUE_MIN  minutos en cola para avisar del runner (20)
    WATCHDOG_BACKUPS       CSV `namespace/cronjob` de backups ("" desactiva)
    WATCHDOG_BACKUP_MAX_HOURS  antigüedad máxima del último backup exitoso (26)
    WATCHDOG_WAN_PRIMARY_ASN  ASN de la WAN principal (AS8151 = Infinitum; "" desactiva)
    WATCHDOG_WAN_BACKUP_MIN   minutos en el respaldo antes de avisar (15)
    WATCHDOG_WAN_VPN_ASNS     ASN de VPN del host, separados por coma (AS136787 = NordVPN)
    WATCHDOG_SMTP_USER     usuario SMTP ("" desactiva el correo)
    WATCHDOG_SMTP_PASSWORD credencial SMTP
    WATCHDOG_SMTP_HOST     servidor SMTP con STARTTLS (smtp.resend.com)
    WATCHDOG_SMTP_PORT     puerto SMTP (587)
    WATCHDOG_EMAIL_FROM    remitente, de un dominio verificado
    WATCHDOG_EMAIL_TO      destinatario del correo
    WATCHDOG_EMAIL_AFTER_MIN  minutos de WhatsApp fallando antes del correo (9)
    WATCHDOG_HEARTBEAT_URL   URL del latido externo ("" desactiva)
    WATCHDOG_HEARTBEAT_TOKEN token del latido
    OWNER_PHONE            teléfono destino
    WHATSAPP_BRIDGE_URL    bridge (default http://whatsapp-bridge-service:3000)

Salida: exit 0 si todo sano, exit 1 si hubo algún deployment caído (para que el
Job quede marcado como fallido y sea visible en `kubectl get jobs`).
"""
from __future__ import annotations

import logging
import os
import sys
from datetime import UTC

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [watchdog] %(message)s",
)
logger = logging.getLogger("agents.sre.watchdog")

_DEFAULT_TARGETS = (
    "amael-ia/ollama-deployment,"
    "amael-ia/postgres,"
    "amael-ia/redis,"
    "amael-ia/qdrant,"
    "amael-ia/amael-agentic-deployment,"
    "amael-ia/raphael-service"
)

_TARGETS      = os.environ.get("WATCHDOG_DEPLOYMENTS", _DEFAULT_TARGETS)
_BACKUPS      = os.environ.get(
    "WATCHDOG_BACKUPS", "amael-ia/postgres-backup,amael-ia/qdrant-backup"
)
# Diarios: 26 h deja margen a un job lento sin esperar dos días para avisar.
_BACKUP_MAX_H = float(os.environ.get("WATCHDOG_BACKUP_MAX_HOURS", "26"))
_REALERT_MIN  = int(os.environ.get("WATCHDOG_REALERT_MIN", "60"))
_VAULT_ADDR   = os.environ.get("WATCHDOG_VAULT_ADDR",
                               "http://vault.vault.svc.cluster.local:8200")
_GH_TOKEN     = os.environ.get("WATCHDOG_GITHUB_TOKEN", "")
_GH_API       = os.environ.get("WATCHDOG_GITHUB_API", "https://api.github.com")
_GH_EXPIRY_D  = int(os.environ.get("WATCHDOG_GH_EXPIRY_DAYS", "7"))
_GH_REPOS     = os.environ.get("WATCHDOG_GH_REPOS", "ricardogs26/Amael-AgenticIA")
_RUNNER_QUEUE_MIN = int(os.environ.get("WATCHDOG_RUNNER_QUEUE_MIN", "20"))
_RUNNER_NS       = os.environ.get("WATCHDOG_RUNNER_NS", "amael-ia")
_RUNNER_SELECTOR = os.environ.get("WATCHDOG_RUNNER_SELECTOR", "app=github-runner")
# GitHub deja de asignar jobs a un runner con autoactualización apagada 30 días
# después de cada versión nueva; se avisa a partir de este número de días.
_RUNNER_LAG_D    = float(os.environ.get("WATCHDOG_RUNNER_LAG_DAYS", "7"))
_RUNNER_CORTE_D  = 30
# Avisos que no cambian de una hora a otra: re-aviso por clave, en minutos.
_REALERT_POR_CLAVE = {"github/runner-version": 24 * 60}
_WAN_PRIMARY_ASN = os.environ.get("WATCHDOG_WAN_PRIMARY_ASN", "AS8151")
_WAN_BACKUP_MIN  = int(os.environ.get("WATCHDOG_WAN_BACKUP_MIN", "15"))
_WAN_INFO_URL    = os.environ.get("WATCHDOG_WAN_INFO_URL", "https://ipinfo.io/json")
_WAN_SINCE_KEY   = "watchdog:wan:backup_since"
# Con NordVPN en el host la salida es la del servidor de la VPN (PacketHub):
# no dice nada de la WAN y el 17-nov-2026 se avisó «WAN caída» durante 8.5 h
# con Infinitum sano. Además NordVPN apaga IPv6 en `lo` y el apiserver se queda
# sin ::1: no se crean pods. Ese es el aviso útil.
_WAN_VPN_ASNS = tuple(
    a.strip() for a in os.environ.get("WATCHDOG_WAN_VPN_ASNS", "AS136787").split(",") if a.strip()
)
# Rotación de tokens de servicio (nov-2026): el rotador deja su estado en este
# ConfigMap. Vaciar para desactivar.
_TOKENS_CM      = os.environ.get("WATCHDOG_TOKENS_CM", "")
_TOKENS_AVISO_D = float(os.environ.get("WATCHDOG_TOKENS_EXPIRY_DAYS", "7"))
_TOKENS_OK_MAX_H = float(os.environ.get("WATCHDOG_TOKENS_OK_MAX_HOURS", "50"))
_BRIDGE_URL   = os.environ.get("WHATSAPP_BRIDGE_URL", "http://whatsapp-bridge-service:3000")
_SMTP_HOST    = os.environ.get("WATCHDOG_SMTP_HOST", "smtp.resend.com")
_SMTP_PORT    = int(os.environ.get("WATCHDOG_SMTP_PORT", "587"))
_SMTP_USER    = os.environ.get("WATCHDOG_SMTP_USER", "")
_SMTP_PASS    = os.environ.get("WATCHDOG_SMTP_PASSWORD", "")
_EMAIL_FROM   = os.environ.get("WATCHDOG_EMAIL_FROM", "")
_EMAIL_TO     = os.environ.get("WATCHDOG_EMAIL_TO", "")
# Dos corridas seguidas. Se mide en minutos porque el reintento del Job llega a
# los pocos segundos y contaría como segundo fallo.
_EMAIL_AFTER_MIN = float(os.environ.get("WATCHDOG_EMAIL_AFTER_MIN", "9"))
_WA_FAILING_KEY  = "watchdog:whatsapp:failing_since"
_HEARTBEAT_URL   = os.environ.get("WATCHDOG_HEARTBEAT_URL", "")
_HEARTBEAT_TOKEN = os.environ.get("WATCHDOG_HEARTBEAT_TOKEN", "")
_PHONE        = (
    os.environ.get("OWNER_PHONE")
    or os.environ.get("SRE_ALERT_PHONE")
    or os.environ.get("ADMIN_PHONE")
    or ""
)


def _parse_targets(raw: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        ns, _, name = item.partition("/")
        if name:
            out.append((ns, name))
        else:
            logger.warning(f"Target mal formado (falta namespace/): {item!r}")
    return out


def check_deployment(apps_v1, namespace: str, name: str) -> str | None:
    """Devuelve un mensaje de problema, o None si el deployment está sano."""
    try:
        dep = apps_v1.read_namespaced_deployment(name, namespace)
    except Exception as exc:
        status = getattr(exc, "status", None)
        if status == 404:
            return f"`{namespace}/{name}` NO EXISTE en el clúster."
        # Un error de API no es prueba de que el deployment esté caído; no
        # inventamos una caída, pero tampoco la ocultamos.
        return f"`{namespace}/{name}` no se pudo consultar: {exc}"

    desired   = dep.spec.replicas or 0
    available = dep.status.available_replicas or 0

    if desired == 0:
        return None  # escalado a cero a propósito (demos en standby)
    if available < 1:
        return (
            f"`{namespace}/{name}` SIN RÉPLICAS DISPONIBLES "
            f"({available}/{desired})."
        )
    if available < desired:
        return (
            f"`{namespace}/{name}` degradado: {available}/{desired} réplicas."
        )
    return None


def check_vault() -> str | None:
    """
    ¿Vault está sellado? Devuelve el problema, o None si entrega secretos.

    Un pod de Vault recién arrancado corre y responde, así que el Deployment se
    ve sano y `check_deployment` no ve nada — pero sellado no entrega un solo
    secreto. `/v1/sys/seal-status` es público (no lleva token) y es la única
    forma honesta de saberlo desde fuera.

    Devuelve el aviso con el recurso entre backticks porque `main()` saca de ahí
    la clave de dedup.
    """
    if not _VAULT_ADDR:
        return None
    try:
        import requests

        r = requests.get(f"{_VAULT_ADDR}/v1/sys/seal-status", timeout=10)
        data = r.json()
    except Exception as exc:
        # No poder preguntarle a Vault no prueba que esté sellado, pero un
        # gestor de secretos incomunicado tampoco es un estado sano.
        return f"`vault/seal-status` no se pudo consultar: {exc}"

    if not data.get("initialized", True):
        return "`vault/vault-0` NO INICIALIZADO."
    if data.get("sealed"):
        progreso = data.get("progress", 0)
        umbral = data.get("t", "?")
        return (
            f"`vault/vault-0` SELLADO ({progreso}/{umbral} llaves). "
            "Los secretos de Google no se pueden leer: el brief diario y "
            "productivity-service van a fallar."
        )
    return None


def check_backup(batch_v1, namespace: str, name: str, now=None) -> str | None:
    """
    ¿El CronJob de backup tuvo un éxito en las últimas `_BACKUP_MAX_H` horas?

    Se mira el último ÉXITO, no el último intento: un job que corre a diario y
    falla a diario se ve «activo» y es justo el caso del 12–23-sep-2026.
    """
    from datetime import datetime

    try:
        cj = batch_v1.read_namespaced_cron_job(name, namespace)
    except Exception as exc:
        if getattr(exc, "status", None) == 404:
            return f"`{namespace}/{name}` (backup) NO EXISTE en el clúster."
        return f"`{namespace}/{name}` (backup) no se pudo consultar: {exc}"

    if getattr(cj.spec, "suspend", False):
        return f"`{namespace}/{name}` SUSPENDIDO: no se están haciendo backups."

    last_ok = cj.status.last_successful_time if cj.status else None
    if last_ok is None:
        return f"`{namespace}/{name}` SIN NINGÚN BACKUP EXITOSO registrado."

    now = now or datetime.now(UTC)
    horas = (now - last_ok).total_seconds() / 3600
    if horas > _BACKUP_MAX_H:
        return (
            f"`{namespace}/{name}` SIN BACKUP EXITOSO hace {horas:.0f} h "
            f"(último: {last_ok:%Y-%m-%d %H:%M} UTC)."
        )
    return None


def _dias_para_expirar(header: str) -> float | None:
    """
    Días que le quedan al PAT según el header de GitHub, o None si no se pudo
    leer. Formatos vistos: `2026-08-15 00:00:00 UTC` y `2026-08-15 06:00:00
    -0700`. Un header ilegible devuelve None y el chequeo calla: el token
    respondió 200, no hay problema que reportar.
    """
    from datetime import datetime

    raw = header.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S %z", "%Y-%m-%d %H:%M:%S UTC"):
        try:
            fecha = datetime.strptime(raw, fmt)
        except ValueError:
            continue
        if fecha.tzinfo is None:
            fecha = fecha.replace(tzinfo=UTC)
        return (fecha - datetime.now(UTC)).total_seconds() / 86400
    return None


def check_github_token() -> str | None:
    """
    ¿El PAT de GitHub sigue sirviendo? Devuelve el problema, o None si está bien.

    Se pregunta a `/rate_limit` porque no consume cuota y porque devuelve el
    header `github-authentication-token-expiration` cuando el token tiene fecha
    de caducidad. Así el aviso llega días antes del 401, que es el único momento
    en que rotarlo cuesta barato.

    Devuelve el aviso con el recurso entre backticks porque `main()` saca de ahí
    la clave de dedup.
    """
    if not _GH_TOKEN:
        return None
    try:
        import requests

        r = requests.get(
            f"{_GH_API}/rate_limit",
            headers={
                "Authorization": f"Bearer {_GH_TOKEN}",
                "Accept": "application/vnd.github+json",
            },
            timeout=15,
        )
    except Exception as exc:
        # Quedarse sin internet no prueba que el token esté muerto.
        return f"`github/pat` no se pudo consultar: {exc}"

    if r.status_code in (401, 403):
        return (
            f"`github/pat` INVÁLIDO O EXPIRADO (HTTP {r.status_code}). "
            "El github-runner no puede registrarse (CrashLoop), Camael no "
            "puede abrir PRs y el deploy del CI queda muerto."
        )
    if r.status_code != 200:
        return f"`github/pat` no se pudo consultar: HTTP {r.status_code}."

    caduca = r.headers.get("github-authentication-token-expiration")
    if not caduca:
        return None  # PAT sin fecha de expiración
    dias = _dias_para_expirar(caduca)
    if dias is None or dias > _GH_EXPIRY_D:
        return None
    return (
        f"`github/pat` expira en {dias:.1f} días ({caduca}). "
        "Al vencer se caen a la vez el github-runner, los PRs de Camael y el "
        "deploy del CI."
    )


def check_tokens_servicio(core_v1, now=None) -> str | None:
    """
    ¿La rotación automática de tokens de servicio sigue al día?

    Avisa si el rotador no termina bien hace más de `_TOKENS_OK_MAX_H` horas (corre a
    diario) o si a algún token le quedan ≤ `_TOKENS_AVISO_D` días: con la rotación
    sana eso nunca pasa, porque renueva a 14 días.
    """
    if not _TOKENS_CM:
        return None
    import json
    from datetime import datetime

    ns, _, nombre = _TOKENS_CM.partition("/")
    clave = f"`{ns}/{nombre}` (rotación de tokens)"
    try:
        cm = core_v1.read_namespaced_config_map(nombre, ns)
        estado = json.loads((cm.data or {}).get("estado.json") or "{}")
    except Exception as exc:
        return f"{clave} no se pudo consultar: {exc}"

    now = now or datetime.now(UTC)
    problemas = []
    ultimo = estado.get("ultimo_ok")
    if not ultimo:
        problemas.append("el rotador nunca ha terminado bien")
    else:
        horas = (now - datetime.fromisoformat(ultimo)).total_seconds() / 3600
        if horas > _TOKENS_OK_MAX_H:
            problemas.append(f"el rotador no termina bien hace {horas:.0f} h")
    for svc, vence in sorted((estado.get("tokens") or {}).items()):
        if not vence:
            problemas.append(f"{svc} sin token")
            continue
        dias = (datetime.fromisoformat(vence) - now).total_seconds() / 86400
        if dias <= _TOKENS_AVISO_D:
            problemas.append(f"token de {svc} vence en {dias:.1f} días")
    if not problemas:
        return None
    return (
        f"{clave}: " + "; ".join(problemas) + ". Al vencer, ese servicio deja de hablar "
        "con Amael. Revisar los logs del último Job del CronJob "
        "rotacion-tokens."
    )


def check_runner_queue(now=None) -> str | None:
    """
    ¿Hay jobs self-hosted en cola más de WATCHDOG_RUNNER_QUEUE_MIN minutos?

    Caso disparador (6-oct-2026): la imagen del runner traía 2.332.0 y GitHub
    exigía 2.337.0. El runner bajaba la actualización y salía; el contenedor
    reiniciaba desde la imagen vieja → bucle. Pod Running, runner «online» en
    GitHub y el build del backend ~50 min en cola. Ni réplicas ni el PAT lo
    ven: se mira la cola, que es el síntoma que importa.

    Solo cuentan jobs con la etiqueta `self-hosted`: una cola larga en
    ubuntu-latest es problema de GitHub. Errores de red callan — el chequeo del
    PAT ya avisa cuando GitHub no responde.
    """
    if not _GH_TOKEN:
        return None
    from datetime import datetime

    now = now or datetime.now(UTC)
    headers = {"Authorization": f"Bearer {_GH_TOKEN}", "Accept": "application/vnd.github+json"}
    stuck: list[str] = []
    try:
        import requests

        for repo in [r.strip() for r in _GH_REPOS.split(",") if r.strip()]:
            for status in ("queued", "in_progress"):
                r = requests.get(f"{_GH_API}/repos/{repo}/actions/runs", headers=headers,
                                 params={"status": status, "per_page": 20}, timeout=15)
                if r.status_code != 200:
                    continue
                for run in r.json().get("workflow_runs", []):
                    jr = requests.get(f"{_GH_API}/repos/{repo}/actions/runs/{run['id']}/jobs",
                                      headers=headers, timeout=15)
                    if jr.status_code != 200:
                        continue
                    for job in jr.json().get("jobs", []):
                        if job.get("status") != "queued" or "self-hosted" not in job.get("labels", []):
                            continue
                        created = datetime.strptime(job["created_at"], "%Y-%m-%dT%H:%M:%SZ")
                        mins = (now - created.replace(tzinfo=UTC)).total_seconds() / 60
                        if mins >= _RUNNER_QUEUE_MIN:
                            stuck.append(f"«{job.get('name')}» ({repo}, {mins:.0f} min)")
    except Exception as exc:
        logger.warning(f"Cola del runner no evaluable: {exc}")
        return None

    if not stuck:
        return None
    return (
        f"`github/runner` no toma jobs: {', '.join(stuck)} en cola. Si el pod está "
        "Running y GitHub lo ve online, revisa sus logs: «Runner update in progress» "
        "en bucle = imagen vieja → subir la base en amael-services/github-runner/Dockerfile."
    )



def _version(texto: str) -> tuple[int, ...] | None:
    import re

    m = re.search(r"(\d+)\.(\d+)\.(\d+)", texto or "")
    return tuple(int(x) for x in m.groups()) if m else None


def _version_runner(core_v1) -> tuple[int, ...] | None:
    """Versión que reporta el runner al arrancar («Current runner version: 'X'»)."""
    import re

    pods = core_v1.list_namespaced_pod(_RUNNER_NS, label_selector=_RUNNER_SELECTOR).items
    for pod in pods:
        if (pod.status.phase or "") != "Running":
            continue
        log = core_v1.read_namespaced_pod_log(pod.metadata.name, _RUNNER_NS, tail_lines=300)
        hallazgos = re.findall(r"Current runner version: '([\d.]+)'", log or "")
        if hallazgos:
            return _version(hallazgos[-1])
    return None


def check_runner_version(core_v1, now=None) -> str | None:
    """
    ¿El runner (con DISABLE_AUTO_UPDATE) se está quedando atrás?

    Con la autoactualización encendida, una imagen vieja entra en bucle: baja la
    versión nueva, sale y reinicia desde la imagen (6-oct y 2-nov-2026, ~17
    avisos en una noche). Apagada, no hay bucle, pero GitHub deja de asignarle
    jobs 30 días después de cada versión nueva. Se avisa a los
    `_RUNNER_LAG_D` días, una vez al día, con los días que quedan.
    Errores de red o de logs callan: la cola atascada la vigila check_runner_queue.
    """
    if not _GH_TOKEN:
        return None
    from datetime import datetime

    now = now or datetime.now(UTC)
    try:
        import requests

        r = requests.get(
            f"{_GH_API}/repos/actions/runner/releases/latest",
            headers={"Authorization": f"Bearer {_GH_TOKEN}",
                     "Accept": "application/vnd.github+json"},
            timeout=15,
        )
        if r.status_code != 200:
            return None
        rel = r.json()
        ultima = _version(rel.get("tag_name", ""))
        publicada = datetime.strptime(rel["published_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        actual = _version_runner(core_v1)
    except Exception as exc:
        logger.warning(f"Versión del runner no evaluable: {exc}")
        return None
    if not ultima or not actual or actual >= ultima:
        return None
    dias = (now - publicada).total_seconds() / 86400
    if dias < _RUNNER_LAG_D:
        return None
    quedan = _RUNNER_CORTE_D - dias
    v = lambda t: ".".join(map(str, t))  # noqa: E731
    estado = (f"le quedan {quedan:.0f} días antes de que GitHub deje de asignarle jobs"
              if quedan > 0 else "GitHub ya puede haber dejado de asignarle jobs")
    return (
        f"`github/runner-version` en {v(actual)}; GitHub publicó {v(ultima)} hace "
        f"{dias:.0f} días y {estado}. Subir la base en amael-services/github-runner/Dockerfile "
        "y el tag en amael-services/k8s/38.-github-runner.yaml."
    )


def _wan_actual() -> tuple[str, str] | None:
    """(ip, org) de la salida a internet, o None si no se pudo preguntar."""
    try:
        import requests

        data = requests.get(_WAN_INFO_URL, timeout=10).json()
        return data.get("ip", "?"), data.get("org", "")
    except Exception as exc:
        logger.warning(f"WAN no evaluable: {exc}")
        return None


def check_wan(r=None, now=None) -> tuple[str | None, str | None]:
    """
    ¿El internet está saliendo por la WAN de respaldo? Devuelve
    (problema, aviso_de_regreso); cualquiera puede ser None.

    El cron corre cada 10 min, así que la primera vez que se ve el respaldo
    solo se anota la hora en Redis (`watchdog:wan:backup_since`) y se avisa
    cuando lleva WATCHDOG_WAN_BACKUP_MIN: un parpadeo de 30 s (como al guardar
    la config de una WAN) no debe sonar. Sin Redis no hay cómo medir la
    duración y se avisa a la primera (fail-loud, igual que el dedup).

    Sin respuesta de ipinfo se calla: sin internet tampoco saldría el WhatsApp,
    y que ipinfo no conteste no prueba nada de la WAN.
    """
    if not _WAN_PRIMARY_ASN:
        return None, None
    actual = _wan_actual()
    from datetime import datetime

    now = now or datetime.now(UTC)
    guardar_muestra_wan(actual, now)
    if actual is None:
        return None, None
    ip, org = actual

    if org.startswith(_WAN_PRIMARY_ASN):
        regreso = None
        if r is not None:
            try:
                since = r.get(_WAN_SINCE_KEY)
                if since is not None:
                    mins = (now.timestamp() - float(since)) / 60
                    r.delete(_WAN_SINCE_KEY)
                    # Solo se anuncia el regreso si antes se avisó la caída.
                    if mins >= _WAN_BACKUP_MIN:
                        r.delete("watchdog:alerted:red/wan")
                        regreso = (
                            f"✅ *WATCHDOG — internet principal de regreso*\n\n"
                            f"Ya se sale otra vez por {org} ({ip}) tras ~{mins:.0f} min "
                            "en el respaldo. Starlink vuelve a quedar de reserva."
                        )
            except Exception as exc:
                logger.warning(f"Redis falló en el chequeo WAN ({exc}).")
        return None, regreso

    if _WAN_VPN_ASNS and org.startswith(_WAN_VPN_ASNS):
        # No se sabe qué WAN está activa; se limpia el reloj del respaldo para
        # que al desconectar la VPN no se cuente este rato como caída.
        if r is not None:
            try:
                r.delete(_WAN_SINCE_KEY)
            except Exception as exc:
                logger.warning(f"Redis falló en el chequeo WAN ({exc}).")
        return (
            f"`red/vpn` el host sale a internet por una VPN ({org}, {ip}): no se puede "
            "saber qué WAN está activa. Con NordVPN conectado se apaga IPv6 en `lo` y el "
            "cluster no puede crear pods (`dial tcp [::1]:16443`). Desconéctala "
            "(`nordvpn disconnect`) o reactiva `lo` con "
            "`sudo sysctl -w net.ipv6.conf.lo.disable_ipv6=0`.",
            None,
        )

    mins = None
    if r is not None:
        try:
            r.set(_WAN_SINCE_KEY, str(now.timestamp()), nx=True)
            mins = (now.timestamp() - float(r.get(_WAN_SINCE_KEY))) / 60
        except Exception as exc:
            logger.warning(f"Redis falló en el chequeo WAN ({exc}) — se avisa sin esperar.")
            mins = None
        if mins is not None and mins < _WAN_BACKUP_MIN:
            logger.warning(f"WAN de respaldo en uso ({org}, {ip}) hace {mins:.0f} min — aún no se avisa.")
            return None, None

    desde = f" desde hace ~{mins:.0f} min" if mins is not None else ""
    return (
        f"`red/wan` el internet sale por el RESPALDO ({org or 'ASN desconocido'}, {ip}){desde}: "
        f"la WAN principal ({_WAN_PRIMARY_ASN}) está caída y ya no hay segundo internet. "
        "Revisa el módem Telmex (luz PON/LOS) y repórtalo a Telmex si sigue.",
        None,
    )


def estado_wan(actual: tuple[str, str] | None) -> str:
    """Clasifica la salida: principal, respaldo, vpn o sin_respuesta."""
    if actual is None:
        return "sin_respuesta"
    org = actual[1]
    if _WAN_PRIMARY_ASN and org.startswith(_WAN_PRIMARY_ASN):
        return "principal"
    if _WAN_VPN_ASNS and org.startswith(_WAN_VPN_ASNS):
        return "vpn"
    return "respaldo"


def guardar_muestra_wan(actual: tuple[str, str] | None, now) -> bool:
    """
    Guarda una muestra de la WAN en Postgres (`sre_wan_muestras`), una por
    corrida del cron (cada 10 min). Entró el 11-dic-2026: para decidir si se
    cancela Starlink hacía falta saber cuántas veces y cuánto tiempo falla
    Infinitum, y no había registro: el ER605 solo guarda ~27 h de log y el
    watchdog solo mandaba el WhatsApp. Con resolución de 10 min no se ven los
    parpadeos cortos; sí las caídas que importan.

    Nunca rompe el watchdog: sin POSTGRES_PASSWORD no hace nada y cualquier
    error se registra y se sigue (el watchdog también vigila a Postgres).
    """
    password = os.environ.get("POSTGRES_PASSWORD")
    if not password:
        return False
    ip, org = actual if actual is not None else (None, None)
    try:
        import psycopg2

        conn = psycopg2.connect(
            host=os.environ.get("POSTGRES_HOST", "postgres-service"),
            port=int(os.environ.get("POSTGRES_PORT", "5432")),
            dbname=os.environ.get("POSTGRES_DB", "amael_db"),
            user=os.environ.get("POSTGRES_USER", "amael_user"),
            password=password,
            connect_timeout=5,
        )
        try:
            with conn, conn.cursor() as cur:
                cur.execute(
                    "CREATE TABLE IF NOT EXISTS sre_wan_muestras ("
                    " ts timestamptz PRIMARY KEY,"
                    " estado text NOT NULL,"
                    " asn_org text,"
                    " ip text)"
                )
                cur.execute(
                    "INSERT INTO sre_wan_muestras (ts, estado, asn_org, ip) "
                    "VALUES (%s, %s, %s, %s) ON CONFLICT (ts) DO NOTHING",
                    (now, estado_wan(actual), org, ip),
                )
        finally:
            conn.close()
        return True
    except Exception as exc:
        logger.warning(f"No se guardó la muestra WAN en Postgres ({exc}).")
        return False


def _redis():
    """Cliente Redis para el dedup, o None si no responde (fail-loud: sin
    Redis se alerta igual)."""
    try:
        import redis

        r = redis.Redis(
            host=os.environ.get("REDIS_HOST", "redis-service"),
            port=int(os.environ.get("REDIS_PORT", "6379")),
            db=int(os.environ.get("REDIS_DB", "0")),
            decode_responses=True,
            socket_timeout=5,
        )
        r.ping()
        return r
    except Exception as exc:
        logger.warning(f"Redis no disponible ({exc}) — se alerta sin dedup.")
        return None


def notify(problems: list[str]) -> None:
    """Envía los problemas aún no notificados y marca el dedup SOLO si el
    envío salió. Marcarlo antes silenciaba la alerta cuando el caído era
    justo el bridge (24-sep-2026: Chaos Mesh lo mató a las 02:00, el envío dio
    Connection refused y el reintento del Job ya encontró el dedup puesto)."""
    r = _redis()
    keys = {p: f"watchdog:alerted:{p.split('`')[1]}" for p in problems}
    nuevos = problems
    if r is not None:
        try:
            nuevos = [p for p in problems if not r.exists(keys[p])]
        except Exception as exc:
            logger.warning(f"Redis falló al leer el dedup ({exc}) — se alerta igual.")
            r = None
    if not nuevos:
        logger.info(f"{len(problems)} problema(s) ya notificados — dedup activo.")
        return
    if not send_alert(nuevos):
        logger.warning("Alerta no enviada — sin dedup, se reintenta en la siguiente corrida.")
        return
    if r is not None:
        try:
            for p in nuevos:
                clave = keys[p].removeprefix("watchdog:alerted:")
                r.set(keys[p], "1", ex=_REALERT_POR_CLAVE.get(clave, _REALERT_MIN) * 60)
        except Exception as exc:
            logger.warning(f"No se pudo marcar el dedup ({exc}).")


def send_alert(problems: list[str]) -> bool:
    if not _PHONE:
        logger.error("OWNER_PHONE/SRE_ALERT_PHONE sin definir — no se puede alertar.")
        return False

    hay_vault = any("vault/" in p for p in problems)
    hay_github = any("github/" in p for p in problems)
    hay_backup = any("backup" in p.split("`")[1] for p in problems if "`" in p)
    # Un PAT que expira la semana que viene no es una caída. Titularlo como tal
    # (y mandar a mirar pods que están sanos) es exactamente el ruido que hace
    # que un aviso se aprenda a ignorar.
    solo_preventivo = all("expira en" in p for p in problems)
    # La WAN caída no es un pod caído: mandar a `kubectl get pods` despista.
    solo_red = all("`red/" in p for p in problems)
    if solo_red and all("`red/vpn`" in p for p in problems):
        text = (
            "🔒 *WATCHDOG — VPN activa en el host*\n\n"
            + "\n".join(f"• {p}" for p in problems)
        )
    elif solo_red:
        text = (
            "🌐 *WATCHDOG — internet en respaldo*\n\n"
            + "\n".join(f"• {p}" for p in problems)
        )
    elif solo_preventivo:
        text = (
            "⚠️ *WATCHDOG — credencial por vencer*\n\n"
            + "\n".join(f"• {p}" for p in problems)
        )
    else:
        text = (
            "🚨 *WATCHDOG — servicio crítico caído*\n\n"
            + "\n".join(f"• {p}" for p in problems)
            + "\n\nRevisa `kubectl get pods -n amael-ia`. "
            "Si hay pods en Unknown tras un reinicio del nodo, están reteniendo "
            "recursos (GPU/PVC) y hay que borrarlos con --force."
        )
    if hay_vault:
        # Vault no se arregla mirando pods: necesita las llaves, que a
        # propósito no viven en el cluster.
        text += (
            "\n\nPara Vault: `kubectl exec -n vault vault-0 -- vault operator "
            "unseal <LLAVE>` tres veces, con las llaves de `vault.root`."
        )
    if hay_github:
        # El PAT no se genera desde el cluster: hay que crearlo en GitHub
        # (scopes repo + workflow) y meterlo al Secret a mano.
        text += (
            "\n\nPara el PAT: crea uno nuevo en GitHub (scopes `repo` y "
            "`workflow`) y rota el Secret:\n"
            "`kubectl create secret generic github-runner-secret "
            "-n amael-ia --from-literal=ACCESS_TOKEN=<PAT> "
            "--dry-run=client -o yaml | kubectl apply -f -`\n"
            "Luego `kubectl rollout restart deploy/github-runner-deployment "
            "-n amael-ia`."
        )
    if hay_backup:
        text += (
            "\n\nPara los backups: `kubectl get jobs -n amael-ia | grep backup` "
            "y los logs del último fallido; para reintentar, "
            "`kubectl create job <nombre>-manual --from=cronjob/<cronjob> -n amael-ia`."
        )
    return _post(text) or _email_fallback(text)


def _email_due(r, now=None) -> bool:
    """
    ¿WhatsApp lleva fallando lo suficiente para mandar el correo?

    Chaos Mesh mata el bridge de noche y vuelve solo: un fallo suelto no debe
    llegar como correo. La marca caduca a los 15 min para que un fallo viejo no
    adelante el correo del siguiente. Sin Redis se manda ya (fail-loud).
    """
    if r is None:
        return True
    from datetime import datetime

    now = now or datetime.now(UTC)
    try:
        r.set(_WA_FAILING_KEY, str(now.timestamp()), nx=True)
        r.expire(_WA_FAILING_KEY, 15 * 60)
        mins = (now.timestamp() - float(r.get(_WA_FAILING_KEY))) / 60
    except Exception as exc:
        logger.warning(f"Redis falló al medir el fallo de WhatsApp ({exc}) — se manda el correo.")
        return True
    if mins < _EMAIL_AFTER_MIN:
        logger.warning(f"WhatsApp falla hace {mins:.0f} min — aún no se manda el correo.")
        return False
    return True


def _email_fallback(text: str) -> bool:
    if not (_SMTP_USER and _SMTP_PASS and _EMAIL_FROM and _EMAIL_TO):
        return False
    if not _email_due(_redis()):
        return False
    return _send_email(text)


def _send_email(text: str) -> bool:
    import smtplib
    from email.message import EmailMessage

    msg = EmailMessage()
    msg["Subject"] = text.splitlines()[0].replace("*", "").strip()
    msg["From"] = _EMAIL_FROM
    msg["To"] = _EMAIL_TO
    msg.set_content(text.replace("*", ""))
    try:
        with smtplib.SMTP(_SMTP_HOST, _SMTP_PORT, timeout=15) as smtp:
            smtp.starttls()
            smtp.login(_SMTP_USER, _SMTP_PASS)
            smtp.send_message(msg)
        logger.info("Alerta enviada por correo.")
        return True
    except Exception as exc:
        logger.error(f"Fallo enviando el correo: {exc}")
    return False


def _post(text: str) -> bool:
    if not _PHONE:
        logger.error("OWNER_PHONE/SRE_ALERT_PHONE sin definir — no se puede alertar.")
        return False
    try:
        import requests

        resp = requests.post(
            f"{_BRIDGE_URL}/send",
            json={"phoneNumber": _PHONE, "text": text},
            timeout=15,
        )
        if resp.status_code == 200:
            logger.info("Alerta WhatsApp enviada.")
            return True
        logger.error(f"Bridge respondió {resp.status_code}: {resp.text[:200]}")
    except Exception as exc:
        logger.error(f"Fallo enviando alerta: {exc}")
    return False


def send_heartbeat() -> None:
    """Un latido perdido no es un problema del cluster: el Worker tolera corridas
    sueltas, así que un fallo aquí solo queda en el log."""
    if not (_HEARTBEAT_URL and _HEARTBEAT_TOKEN):
        return
    try:
        import requests

        resp = requests.post(
            _HEARTBEAT_URL,
            headers={"Authorization": f"Bearer {_HEARTBEAT_TOKEN}"},
            timeout=10,
        )
        if resp.status_code != 200:
            logger.warning(f"Latido rechazado: HTTP {resp.status_code}")
    except Exception as exc:
        logger.warning(f"Latido no enviado: {exc}")


def main() -> int:
    from kubernetes import client, config

    try:
        config.load_incluster_config()
    except Exception:
        config.load_kube_config()
    apps_v1 = client.AppsV1Api()
    batch_v1 = client.BatchV1Api()
    core_v1 = client.CoreV1Api()

    targets = _parse_targets(_TARGETS)
    logger.info(f"Vigilando {len(targets)} deployments críticos.")

    problems: list[str] = []
    for ns, name in targets:
        problem = check_deployment(apps_v1, ns, name)
        if problem:
            logger.error(problem)
            problems.append(problem)
        else:
            logger.info(f"OK — {ns}/{name}")

    vault_problem = check_vault()
    if vault_problem:
        logger.error(vault_problem)
        problems.append(vault_problem)
    elif _VAULT_ADDR:
        logger.info("OK — vault (abierto)")

    gh_problem = check_github_token()
    if gh_problem:
        logger.error(gh_problem)
        problems.append(gh_problem)
    elif _GH_TOKEN:
        logger.info("OK — github pat (válido)")

    tokens_problem = check_tokens_servicio(core_v1)
    if tokens_problem:
        logger.error(tokens_problem)
        problems.append(tokens_problem)
    elif _TOKENS_CM:
        logger.info("OK — tokens de servicio (rotación al día)")

    runner_problem = check_runner_queue()
    if runner_problem:
        logger.error(runner_problem)
        problems.append(runner_problem)
    elif _GH_TOKEN:
        logger.info("OK — github runner (sin jobs atorados)")

    version_problem = check_runner_version(core_v1)
    if version_problem:
        logger.error(version_problem)
        problems.append(version_problem)
    elif _GH_TOKEN:
        logger.info("OK — github runner (versión al día o dentro del margen)")

    for ns, name in _parse_targets(_BACKUPS):
        backup_problem = check_backup(batch_v1, ns, name)
        if backup_problem:
            logger.error(backup_problem)
            problems.append(backup_problem)
        else:
            logger.info(f"OK — backup {ns}/{name}")

    wan_problem, wan_regreso = check_wan(_redis())
    if wan_problem:
        logger.error(wan_problem)
        problems.append(wan_problem)
    elif _WAN_PRIMARY_ASN:
        logger.info("OK — wan (sin alerta)")
    if wan_regreso:
        _post(wan_regreso)

    # Antes de notify: late también en una corrida con problemas.
    send_heartbeat()

    if not problems:
        logger.info("Todos los deployments críticos están sanos.")
        return 0

    notify(problems)
    return 1


if __name__ == "__main__":
    sys.exit(main())
