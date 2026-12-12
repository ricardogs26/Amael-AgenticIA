"""Pruebas del watchdog externo (agents/sre/watchdog.py)."""
from types import SimpleNamespace
from unittest.mock import MagicMock

from agents.sre import watchdog


def _dep(desired: int, available):
    return SimpleNamespace(
        spec=SimpleNamespace(replicas=desired),
        status=SimpleNamespace(available_replicas=available),
    )


def test_deployment_sano_no_reporta():
    api = MagicMock()
    api.read_namespaced_deployment.return_value = _dep(1, 1)
    assert watchdog.check_deployment(api, "amael-ia", "ollama-deployment") is None


def test_cero_replicas_disponibles_es_problema():
    """El caso ollama: 1 deseada, 0 disponible porque los pods huérfanos
    retenían la GPU."""
    api = MagicMock()
    api.read_namespaced_deployment.return_value = _dep(1, 0)

    problem = watchdog.check_deployment(api, "amael-ia", "ollama-deployment")

    assert problem is not None
    assert "SIN RÉPLICAS DISPONIBLES" in problem
    assert "ollama-deployment" in problem


def test_available_replicas_none_cuenta_como_cero():
    api = MagicMock()
    api.read_namespaced_deployment.return_value = _dep(1, None)
    assert "SIN RÉPLICAS" in watchdog.check_deployment(api, "amael-ia", "ollama-deployment")


def test_degradado_parcial_se_reporta():
    api = MagicMock()
    api.read_namespaced_deployment.return_value = _dep(2, 1)
    assert "degradado" in watchdog.check_deployment(api, "amael-ia", "demo")


def test_escalado_a_cero_a_proposito_no_alerta():
    """Los deployments demo viven en replicas: 0 hasta el día de la demo."""
    api = MagicMock()
    api.read_namespaced_deployment.return_value = _dep(0, 0)
    assert watchdog.check_deployment(api, "amael-ia", "demo-oom") is None


def test_deployment_inexistente_se_reporta():
    api = MagicMock()
    api.read_namespaced_deployment.side_effect = SimpleNamespace  # placeholder
    exc = Exception("boom")
    exc.status = 404
    api.read_namespaced_deployment.side_effect = exc

    assert "NO EXISTE" in watchdog.check_deployment(api, "amael-ia", "fantasma")


def test_parse_targets_ignora_entradas_sin_namespace():
    assert watchdog._parse_targets("amael-ia/ollama, ,suelto,vault/vault-0") == [
        ("amael-ia", "ollama"),
        ("vault", "vault-0"),
    ]


# ── Vault sellado (7-ago-2026) ────────────────────────────────────────────────
#
# Un pod de Vault que reinicia arranca sellado: el proceso responde y el
# Deployment se ve sano, así que check_deployment no ve nada. Esa mañana el
# brief de las 7:00 dijo «no se encontraron credenciales de Google Calendar,
# autoriza el acceso» — la autorización estaba intacta y Vault llevaba cuatro
# horas sellado. El watchdog tiene que nombrar la causa real.

class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


def _vault(monkeypatch, payload=None, exc=None):
    import requests

    def _get(url, timeout=None):
        assert "/v1/sys/seal-status" in url
        if exc:
            raise exc
        return _Resp(payload)

    monkeypatch.setattr(requests, "get", _get)
    monkeypatch.setattr(watchdog, "_VAULT_ADDR", "http://vault.vault:8200")


def test_vault_abierto_no_reporta(monkeypatch):
    _vault(monkeypatch, {"sealed": False, "initialized": True})
    assert watchdog.check_vault() is None


def test_vault_sellado_se_reporta(monkeypatch):
    _vault(monkeypatch, {"sealed": True, "initialized": True, "progress": 0, "t": 3})

    problem = watchdog.check_vault()

    assert problem is not None
    assert "SELLADO" in problem and "0/3" in problem
    # El aviso dice qué se rompe, no solo que algo pasó.
    assert "brief" in problem.lower()


def test_vault_sin_inicializar_se_reporta(monkeypatch):
    _vault(monkeypatch, {"sealed": True, "initialized": False})
    assert "NO INICIALIZADO" in watchdog.check_vault()


def test_vault_incomunicado_se_reporta(monkeypatch):
    """No poder preguntar no prueba que esté sellado, pero tampoco se calla."""
    _vault(monkeypatch, exc=RuntimeError("connection refused"))

    problem = watchdog.check_vault()

    assert "no se pudo consultar" in problem
    assert "SELLADO" not in problem


def test_vault_desactivable(monkeypatch):
    monkeypatch.setattr(watchdog, "_VAULT_ADDR", "")
    assert watchdog.check_vault() is None


def test_la_clave_de_dedup_sale_del_aviso(monkeypatch):
    """main() usa p.split('`')[1] — el aviso debe traer el recurso ahí."""
    _vault(monkeypatch, {"sealed": True, "initialized": True, "progress": 1, "t": 3})

    assert watchdog.check_vault().split("`")[1] == "vault/vault-0"


def test_el_whatsapp_incluye_como_abrir_vault(monkeypatch):
    enviado = {}

    class _Requests:
        @staticmethod
        def post(url, json=None, timeout=None):
            enviado["text"] = json["text"]
            return SimpleNamespace(status_code=200, text="ok")

    monkeypatch.setattr(watchdog, "_PHONE", "5210000000000")
    monkeypatch.setitem(__import__("sys").modules, "requests", _Requests)

    watchdog.send_alert(["`vault/vault-0` SELLADO (0/3 llaves)."])

    assert "vault operator unseal" in enviado["text"]
    assert "vault.root" in enviado["text"]


# ── PAT de GitHub ───────────────────────────────────────────────────────────
# Caso disparador: 12-ago-2026. El PAT clásico del github-runner (creado el
# 17-mar) expiró; el runner llevaba ~5 días en CrashLoop con 401 y Camael no
# podía abrir PRs. Ningún chequeo de réplicas lo habría dicho a tiempo.

def _github(monkeypatch, status=200, headers=None, exc=None):
    import requests

    def _get(url, headers=None, timeout=None):
        if exc:
            raise exc
        return SimpleNamespace(status_code=status, headers=_HEADERS, text="{}")

    _HEADERS = headers or {}
    monkeypatch.setattr(requests, "get", _get)
    monkeypatch.setattr(watchdog, "_GH_TOKEN", "ghp_falso")


def test_github_token_valido_no_reporta(monkeypatch):
    _github(monkeypatch, status=200)
    assert watchdog.check_github_token() is None


def test_github_token_expirado_se_reporta(monkeypatch):
    _github(monkeypatch, status=401)

    problem = watchdog.check_github_token()

    assert problem is not None
    assert "401" in problem or "INVÁLIDO" in problem
    # Dice qué se rompe, no solo que algo pasó.
    assert "runner" in problem.lower()
    assert "camael" in problem.lower()


def test_github_token_por_expirar_avisa_antes(monkeypatch):
    """El valor está en avisar ANTES del 401, no en confirmarlo cinco días
    después. GitHub manda la fecha en un header de la respuesta."""
    _github(
        monkeypatch,
        status=200,
        headers={"github-authentication-token-expiration": "2026-08-15 00:00:00 UTC"},
    )

    problem = watchdog.check_github_token()

    assert problem is not None
    assert "expira" in problem.lower()


def test_github_token_con_expiracion_lejana_no_reporta(monkeypatch):
    _github(
        monkeypatch,
        status=200,
        headers={"github-authentication-token-expiration": "2027-01-01 00:00:00 UTC"},
    )
    assert watchdog.check_github_token() is None


def test_github_expiracion_ilegible_no_inventa_problema(monkeypatch):
    """Un header con formato inesperado no es prueba de nada: el token
    respondió 200. Callar aquí es correcto; el 401 sigue cubierto."""
    _github(monkeypatch, status=200, headers={"github-authentication-token-expiration": "manana"})
    assert watchdog.check_github_token() is None


def test_github_incomunicado_se_reporta(monkeypatch):
    _github(monkeypatch, exc=RuntimeError("connection refused"))

    problem = watchdog.check_github_token()

    assert "no se pudo consultar" in problem
    assert "INVÁLIDO" not in problem


def test_github_desactivable_sin_token(monkeypatch):
    """Sin secreto montado el chequeo se apaga: un watchdog que alerta por su
    propia configuración incompleta enseña a ignorarlo."""
    monkeypatch.setattr(watchdog, "_GH_TOKEN", "")
    assert watchdog.check_github_token() is None


def test_la_clave_de_dedup_de_github_sale_del_aviso(monkeypatch):
    _github(monkeypatch, status=401)
    assert watchdog.check_github_token().split("`")[1] == "github/pat"


def test_el_whatsapp_incluye_como_rotar_el_pat(monkeypatch):
    enviado = {}

    class _Requests:
        @staticmethod
        def post(url, json=None, timeout=None):
            enviado["text"] = json["text"]
            return SimpleNamespace(status_code=200, text="ok")

    monkeypatch.setattr(watchdog, "_PHONE", "5210000000000")
    monkeypatch.setitem(__import__("sys").modules, "requests", _Requests)

    watchdog.send_alert(["`github/pat` INVÁLIDO (401)."])

    assert "github-runner-secret" in enviado["text"]


def test_aviso_preventivo_no_se_disfraza_de_caida(monkeypatch):
    """Un PAT que expira en 5 días no es un servicio caído. Titularlo así (y
    mandar a mirar pods) es el ruido que enseña a ignorar al watchdog."""
    enviado = {}

    class _Requests:
        @staticmethod
        def post(url, json=None, timeout=None):
            enviado["text"] = json["text"]
            return SimpleNamespace(status_code=200, text="ok")

    monkeypatch.setattr(watchdog, "_PHONE", "5210000000000")
    monkeypatch.setitem(__import__("sys").modules, "requests", _Requests)

    watchdog.send_alert(["`github/pat` expira en 5.0 días (2026-08-17 00:00:00 UTC)."])

    assert "caído" not in enviado["text"]
    assert "kubectl get pods" not in enviado["text"]
    assert "github-runner-secret" in enviado["text"]


def test_una_caida_real_sigue_mandando_a_mirar_pods(monkeypatch):
    enviado = {}

    class _Requests:
        @staticmethod
        def post(url, json=None, timeout=None):
            enviado["text"] = json["text"]
            return SimpleNamespace(status_code=200, text="ok")

    monkeypatch.setattr(watchdog, "_PHONE", "5210000000000")
    monkeypatch.setitem(__import__("sys").modules, "requests", _Requests)

    watchdog.send_alert(
        [
            "`amael-ia/ollama-deployment` SIN RÉPLICAS DISPONIBLES (0/1).",
            "`github/pat` expira en 5.0 días (2026-08-17 00:00:00 UTC).",
        ]
    )

    assert "caído" in enviado["text"]
    assert "kubectl get pods" in enviado["text"]


# ── Backups (23-sep-2026: 12 días fallando sin aviso) ───────────────────────────

from datetime import UTC, datetime, timedelta  # noqa: E402

_AHORA = datetime(2026, 9, 23, 14, 0, tzinfo=UTC)


def _cj(last_ok, suspend=False):
    return SimpleNamespace(
        spec=SimpleNamespace(suspend=suspend),
        status=SimpleNamespace(last_successful_time=last_ok),
    )


def _batch(cj):
    api = MagicMock()
    api.read_namespaced_cron_job.return_value = cj
    return api


def test_backup_reciente_no_reporta():
    api = _batch(_cj(_AHORA - timedelta(hours=3)))
    assert watchdog.check_backup(api, "amael-ia", "postgres-backup", now=_AHORA) is None


def test_backup_viejo_se_reporta_con_horas():
    """El caso real: último éxito el 11-sep, todas las corridas después fallaron."""
    api = _batch(_cj(datetime(2026, 9, 11, 11, 0, tzinfo=UTC)))

    problem = watchdog.check_backup(api, "amael-ia", "postgres-backup", now=_AHORA)

    assert "SIN BACKUP EXITOSO" in problem
    assert "291 h" in problem
    assert "`amael-ia/postgres-backup`" in problem


def test_backup_justo_en_el_umbral_no_reporta(monkeypatch):
    monkeypatch.setattr(watchdog, "_BACKUP_MAX_H", 26.0)
    api = _batch(_cj(_AHORA - timedelta(hours=26)))
    assert watchdog.check_backup(api, "amael-ia", "qdrant-backup", now=_AHORA) is None


def test_backup_sin_ningun_exito_se_reporta():
    api = _batch(SimpleNamespace(spec=SimpleNamespace(suspend=False),
                                 status=SimpleNamespace(last_successful_time=None)))
    assert "SIN NINGÚN BACKUP" in watchdog.check_backup(api, "amael-ia", "qdrant-backup", now=_AHORA)


def test_backup_suspendido_se_reporta():
    """Suspendido = no hay respaldo, aunque el último éxito sea reciente."""
    api = _batch(_cj(_AHORA - timedelta(hours=1), suspend=True))
    assert "SUSPENDIDO" in watchdog.check_backup(api, "amael-ia", "postgres-backup", now=_AHORA)


def test_backup_inexistente_se_reporta():
    api = MagicMock()
    exc = Exception("not found")
    exc.status = 404
    api.read_namespaced_cron_job.side_effect = exc
    assert "NO EXISTE" in watchdog.check_backup(api, "amael-ia", "postgres-backup", now=_AHORA)


def test_la_clave_de_dedup_de_backup_sale_del_aviso():
    api = _batch(_cj(_AHORA - timedelta(days=5)))
    problem = watchdog.check_backup(api, "amael-ia", "qdrant-backup", now=_AHORA)
    assert problem.split("`")[1] == "amael-ia/qdrant-backup"


def test_el_whatsapp_incluye_como_reintentar_backup(monkeypatch):
    import requests

    enviado = {}

    def _post(url, json, timeout):
        enviado.update(json)
        return SimpleNamespace(status_code=200, text="")

    monkeypatch.setattr(requests, "post", _post)
    monkeypatch.setattr(watchdog, "_PHONE", "5210000000000")

    watchdog.send_alert(["`amael-ia/postgres-backup` SIN BACKUP EXITOSO hace 291 h."])

    assert "--from=cronjob" in enviado["text"]
    assert "unseal" not in enviado["text"]


# ── Dedup solo tras envío exitoso ───────────────────────────────────────────
# 24-sep-2026: Chaos Mesh mató al bridge a las 02:00, el watchdog no pudo
# mandar el aviso (Connection refused) y aun así marcó el dedup — el reintento
# del Job y las corridas de la siguiente hora se quedaron callados.


class _FakeRedis:
    def __init__(self):
        self.data = {}

    def exists(self, key):
        return int(key in self.data)

    def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True


def test_envio_fallido_no_marca_dedup(monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(watchdog, "_redis", lambda: fake)
    monkeypatch.setattr(watchdog, "send_alert", lambda problems: False)

    watchdog.notify(["`amael-ia/whatsapp-bridge-deployment` SIN RÉPLICAS DISPONIBLES (0/1)."])

    assert fake.data == {}


def test_envio_exitoso_marca_dedup_y_la_siguiente_corrida_calla(monkeypatch):
    fake = _FakeRedis()
    enviados = []
    monkeypatch.setattr(watchdog, "_redis", lambda: fake)
    monkeypatch.setattr(watchdog, "send_alert", lambda problems: enviados.append(problems) or True)
    problema = "`amael-ia/postgres` SIN RÉPLICAS DISPONIBLES (0/1)."

    watchdog.notify([problema])
    watchdog.notify([problema])

    assert len(enviados) == 1
    assert "watchdog:alerted:amael-ia/postgres" in fake.data


def test_solo_se_envian_los_no_notificados(monkeypatch):
    fake = _FakeRedis()
    fake.data["watchdog:alerted:amael-ia/postgres"] = "1"
    enviados = []
    monkeypatch.setattr(watchdog, "_redis", lambda: fake)
    monkeypatch.setattr(watchdog, "send_alert", lambda problems: enviados.append(problems) or True)

    watchdog.notify([
        "`amael-ia/postgres` SIN RÉPLICAS DISPONIBLES (0/1).",
        "`amael-ia/redis` SIN RÉPLICAS DISPONIBLES (0/1).",
    ])

    assert enviados == [["`amael-ia/redis` SIN RÉPLICAS DISPONIBLES (0/1)."]]


def test_sin_redis_se_alerta_igual(monkeypatch):
    enviados = []
    monkeypatch.setattr(watchdog, "_redis", lambda: None)
    monkeypatch.setattr(watchdog, "send_alert", lambda problems: enviados.append(problems) or True)

    watchdog.notify(["`amael-ia/redis` SIN RÉPLICAS DISPONIBLES (0/1)."])

    assert len(enviados) == 1


# ── Runner self-hosted que no toma jobs ─────────────────────────────────────
# Caso disparador: 6-oct-2026. La imagen del runner traía 2.332.0 y GitHub
# exigía 2.337.0: el runner bajaba la actualización, salía, y el contenedor
# reiniciaba desde la imagen vieja. Pod Running, runner «online», y el build
# del backend 1.18.5 ~50 min en cola. Nada pintaba rojo.

def _gh_actions(monkeypatch, runs, jobs_by_run, exc=None):
    import requests

    def _get(url, headers=None, params=None, timeout=None):
        if exc:
            raise exc
        if url.endswith("/actions/runs"):
            st = (params or {}).get("status")
            return SimpleNamespace(status_code=200, json=lambda: {
                "workflow_runs": [r for r in runs if r["status"] == st]})
        run_id = int(url.rstrip("/").split("/")[-2])
        return SimpleNamespace(status_code=200, json=lambda: {"jobs": jobs_by_run[run_id]})

    monkeypatch.setattr(requests, "get", _get)
    monkeypatch.setattr(watchdog, "_GH_TOKEN", "ghp_falso")
    monkeypatch.setattr(watchdog, "_GH_REPOS", "ricardogs26/Amael-AgenticIA")


def _ago(minutes):
    from datetime import UTC, datetime, timedelta
    return (datetime.now(UTC) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _job(name, status, labels, minutes_ago):
    return {"name": name, "status": status, "labels": labels, "created_at": _ago(minutes_ago)}


def test_job_self_hosted_atorado_se_reporta(monkeypatch):
    _gh_actions(monkeypatch,
                runs=[{"id": 1, "status": "in_progress"}],
                jobs_by_run={1: [
                    _job("Tests & Lint", "completed", ["ubuntu-latest"], 60),
                    _job("Build & Push image", "queued", ["self-hosted", "amael-lab"], 45),
                ]})
    problem = watchdog.check_runner_queue()
    assert problem and "`github/runner`" in problem
    assert "Build & Push image" in problem
    assert "Runner update in progress" in problem  # dice dónde mirar


def test_job_recien_encolado_no_reporta(monkeypatch):
    _gh_actions(monkeypatch,
                runs=[{"id": 1, "status": "in_progress"}],
                jobs_by_run={1: [_job("Build & Push image", "queued", ["self-hosted"], 3)]})
    assert watchdog.check_runner_queue() is None


def test_job_hospedado_por_github_no_cuenta(monkeypatch):
    """Una cola larga en ubuntu-latest es problema de GitHub, no de nuestro runner."""
    _gh_actions(monkeypatch,
                runs=[{"id": 1, "status": "queued"}],
                jobs_by_run={1: [_job("Tests", "queued", ["ubuntu-latest"], 90)]})
    assert watchdog.check_runner_queue() is None


def test_runner_queue_incomunicado_no_inventa_problema(monkeypatch):
    """Sin internet el PAT ya avisa; la cola no duplica el aviso."""
    _gh_actions(monkeypatch, runs=[], jobs_by_run={}, exc=ConnectionError("sin red"))
    assert watchdog.check_runner_queue() is None


def test_runner_queue_desactivable_sin_token(monkeypatch):
    monkeypatch.setattr(watchdog, "_GH_TOKEN", "")
    assert watchdog.check_runner_queue() is None


# ── WAN (24-oct-2026): avisar cuando el internet sale por el respaldo ──────

class _WanRedis:
    def __init__(self):
        self.d = {}

    def get(self, k):
        return self.d.get(k)

    def set(self, k, v, nx=False, ex=None):
        if nx and k in self.d:
            return False
        self.d[k] = v
        return True

    def delete(self, k):
        self.d.pop(k, None)


def _wan(monkeypatch, org, ip="1.2.3.4"):
    monkeypatch.setattr(watchdog, "_wan_actual", lambda: (ip, org))


def _t(minutos):
    from datetime import UTC, datetime, timedelta
    return datetime(2026, 10, 24, 12, 0, tzinfo=UTC) + timedelta(minutes=minutos)


def test_wan_principal_no_reporta(monkeypatch):
    _wan(monkeypatch, "AS8151 Uninet S.A. de C.V.")
    assert watchdog.check_wan(_WanRedis(), _t(0)) == (None, None)


def test_wan_respaldo_breve_no_avisa(monkeypatch):
    """Un parpadeo (guardar la config de una WAN) no debe sonar."""
    _wan(monkeypatch, "AS14593 Space Exploration Technologies Corporation")
    r = _WanRedis()
    assert watchdog.check_wan(r, _t(0)) == (None, None)
    assert watchdog.check_wan(r, _t(10)) == (None, None)


def test_wan_respaldo_sostenido_avisa(monkeypatch):
    _wan(monkeypatch, "AS14593 Space Exploration Technologies Corporation", "129.222.201.136")
    r = _WanRedis()
    watchdog.check_wan(r, _t(0))
    problem, regreso = watchdog.check_wan(r, _t(20))
    assert regreso is None
    assert problem.startswith("`red/wan`")
    assert "AS14593" in problem and "~20 min" in problem


def test_wan_sin_redis_avisa_a_la_primera(monkeypatch):
    _wan(monkeypatch, "AS14593 Space Exploration Technologies Corporation")
    problem, _ = watchdog.check_wan(None, _t(0))
    assert problem is not None


def test_wan_regreso_se_anuncia_solo_si_hubo_aviso(monkeypatch):
    r = _WanRedis()
    _wan(monkeypatch, "AS14593 Space Exploration Technologies Corporation")
    watchdog.check_wan(r, _t(0))
    _wan(monkeypatch, "AS8151 Uninet S.A. de C.V.")
    # Regresó a los 5 min: nunca se avisó la caída, tampoco se anuncia el regreso.
    assert watchdog.check_wan(r, _t(5)) == (None, None)
    assert r.get(watchdog._WAN_SINCE_KEY) is None

    _wan(monkeypatch, "AS14593 Space Exploration Technologies Corporation")
    watchdog.check_wan(r, _t(10))
    _wan(monkeypatch, "AS8151 Uninet S.A. de C.V.")
    problem, regreso = watchdog.check_wan(r, _t(40))
    assert problem is None
    assert "de regreso" in regreso and "~30 min" in regreso


def test_wan_sin_respuesta_calla(monkeypatch):
    monkeypatch.setattr(watchdog, "_wan_actual", lambda: None)
    assert watchdog.check_wan(_WanRedis(), _t(0)) == (None, None)


def test_wan_con_vpn_avisa_vpn_y_no_wan_caida(monkeypatch):
    """17-nov-2026: con NordVPN se avisó «WAN caída» 8.5 h con Infinitum sano."""
    r = _WanRedis()
    _wan(monkeypatch, "AS14593 Space Exploration Technologies Corporation")
    watchdog.check_wan(r, _t(0))
    _wan(monkeypatch, "AS136787 PacketHub S.A.", "187.14.126.121")
    problem, regreso = watchdog.check_wan(r, _t(30))
    assert regreso is None
    assert problem.startswith("`red/vpn`")
    assert "RESPALDO" not in problem and "::1" in problem
    # El rato con VPN no cuenta como respaldo al desconectarla.
    assert r.get(watchdog._WAN_SINCE_KEY) is None
    _wan(monkeypatch, "AS8151 Uninet S.A. de C.V.")
    assert watchdog.check_wan(r, _t(40)) == (None, None)


def test_alerta_de_vpn_tiene_su_titulo(monkeypatch):
    sent = {}
    monkeypatch.setattr(watchdog, "_PHONE", "521")
    monkeypatch.setattr(watchdog, "_post", lambda text: sent.setdefault("t", text) or True)
    watchdog.send_alert(["`red/vpn` el host sale a internet por una VPN (AS136787, x)"])
    assert "VPN activa" in sent["t"]
    assert "internet en respaldo" not in sent["t"] and "kubectl get pods" not in sent["t"]


def test_alerta_de_wan_no_manda_a_mirar_pods(monkeypatch):
    sent = {}
    monkeypatch.setattr(watchdog, "_PHONE", "521")
    monkeypatch.setattr(watchdog, "_post", lambda text: sent.setdefault("t", text) or True)
    watchdog.send_alert(["`red/wan` el internet sale por el RESPALDO (AS14593, x)"])
    assert "internet en respaldo" in sent["t"]
    assert "kubectl" not in sent["t"]


# ── Correo si WhatsApp falla ──────────────────────────────────────────────────
class _RedisMarca:
    def __init__(self):
        self.valor = None

    def set(self, key, value, nx=False):
        if not (nx and self.valor is not None):
            self.valor = value

    def expire(self, key, seconds):
        pass

    def get(self, key):
        return self.valor


def _canales(monkeypatch, whatsapp, correo=True, smtp=True, r=None):
    enviados = []
    monkeypatch.setattr(watchdog, "_PHONE", "5210000000000")
    monkeypatch.setattr(watchdog, "_post", lambda text: whatsapp)
    monkeypatch.setattr(
        watchdog, "_send_email", lambda text: enviados.append(text) or correo
    )
    monkeypatch.setattr(watchdog, "_redis", lambda: r)
    monkeypatch.setattr(watchdog, "_SMTP_USER", "alertas@example.com" if smtp else "")
    monkeypatch.setattr(watchdog, "_SMTP_PASS", "x" if smtp else "")
    monkeypatch.setattr(watchdog, "_EMAIL_FROM", "alertas@example.com")
    monkeypatch.setattr(watchdog, "_EMAIL_TO", "destino@example.com")
    return enviados


PROBLEMA = "`amael-ia/redis` SIN RÉPLICAS DISPONIBLES (0/1)."


def test_whatsapp_correcto_no_manda_correo(monkeypatch):
    enviados = _canales(monkeypatch, whatsapp=True)
    assert watchdog.send_alert([PROBLEMA]) is True
    assert enviados == []


def test_primer_fallo_de_whatsapp_aun_no_manda_correo(monkeypatch):
    enviados = _canales(monkeypatch, whatsapp=False, r=_RedisMarca())
    assert watchdog.send_alert([PROBLEMA]) is False
    assert enviados == []


def test_el_reintento_del_job_no_cuenta_como_segundo_fallo(monkeypatch):
    r = _RedisMarca()
    t0 = datetime(2026, 10, 31, 2, 0, tzinfo=UTC)
    assert watchdog._email_due(r, now=t0) is False
    assert watchdog._email_due(r, now=t0 + timedelta(seconds=20)) is False


def test_segunda_corrida_fallida_manda_correo(monkeypatch):
    r = _RedisMarca()
    r.valor = str((datetime.now(UTC) - timedelta(minutes=10)).timestamp())
    enviados = _canales(monkeypatch, whatsapp=False, r=r)
    assert watchdog.send_alert([PROBLEMA]) is True
    assert len(enviados) == 1


def test_sin_redis_el_correo_sale_de_inmediato(monkeypatch):
    enviados = _canales(monkeypatch, whatsapp=False, r=None)
    assert watchdog.send_alert([PROBLEMA]) is True
    assert len(enviados) == 1


def test_ambos_canales_caidos_no_marca_exito(monkeypatch):
    r = _RedisMarca()
    r.valor = str((datetime.now(UTC) - timedelta(minutes=10)).timestamp())
    _canales(monkeypatch, whatsapp=False, correo=False, r=r)
    assert watchdog.send_alert([PROBLEMA]) is False


def test_sin_secret_sigue_solo_con_whatsapp(monkeypatch):
    enviados = _canales(monkeypatch, whatsapp=False, smtp=False, r=None)
    assert watchdog.send_alert([PROBLEMA]) is False
    assert enviados == []


# ── Latido externo ────────────────────────────────────────────────────────────
def test_latido_desactivado_sin_url(monkeypatch):
    import requests

    monkeypatch.setattr(watchdog, "_HEARTBEAT_URL", "")
    monkeypatch.setattr(requests, "post", MagicMock())
    watchdog.send_heartbeat()
    requests.post.assert_not_called()


def test_latido_lleva_el_token(monkeypatch):
    import requests

    monkeypatch.setattr(watchdog, "_HEARTBEAT_URL", "https://vigilante.example/latido")
    monkeypatch.setattr(watchdog, "_HEARTBEAT_TOKEN", "abc")
    post = MagicMock(return_value=SimpleNamespace(status_code=200))
    monkeypatch.setattr(requests, "post", post)
    watchdog.send_heartbeat()
    assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer abc"


def test_latido_fallido_no_rompe_la_corrida(monkeypatch):
    import requests

    monkeypatch.setattr(watchdog, "_HEARTBEAT_URL", "https://vigilante.example/latido")
    monkeypatch.setattr(watchdog, "_HEARTBEAT_TOKEN", "abc")
    monkeypatch.setattr(requests, "post", MagicMock(side_effect=OSError("sin red")))
    watchdog.send_heartbeat()


# ── Rotación de tokens de servicio ───────────────────────────────────────────

def _cm_tokens(estado):
    import json
    core = MagicMock()
    core.read_namespaced_config_map.return_value = SimpleNamespace(
        data={"estado.json": json.dumps(estado)})
    return core


def test_tokens_al_dia_no_reporta(monkeypatch):
    from datetime import UTC, datetime, timedelta
    monkeypatch.setattr(watchdog, "_TOKENS_CM", "amael-ia/rotacion-tokens-estado")
    now = datetime(2026, 11, 2, tzinfo=UTC)
    core = _cm_tokens({"ultimo_ok": (now - timedelta(hours=3)).isoformat(),
                       "tokens": {"bridge": (now + timedelta(days=80)).isoformat()}})
    assert watchdog.check_tokens_servicio(core, now) is None


def test_tokens_por_vencer_o_rotador_parado(monkeypatch):
    from datetime import UTC, datetime, timedelta
    monkeypatch.setattr(watchdog, "_TOKENS_CM", "amael-ia/rotacion-tokens-estado")
    now = datetime(2026, 11, 2, tzinfo=UTC)
    core = _cm_tokens({"ultimo_ok": (now - timedelta(days=3)).isoformat(),
                       "tokens": {"bridge": (now + timedelta(days=5)).isoformat(),
                                  "personal": None}})
    aviso = watchdog.check_tokens_servicio(core, now)
    assert aviso.startswith("`amael-ia/rotacion-tokens-estado`")
    assert "hace 72 h" in aviso and "bridge vence en 5.0" in aviso and "personal sin token" in aviso


def test_tokens_desactivado_sin_cm(monkeypatch):
    monkeypatch.setattr(watchdog, "_TOKENS_CM", "")
    assert watchdog.check_tokens_servicio(MagicMock()) is None


# ── Versión del runner (3-nov-2026): DISABLE_AUTO_UPDATE + aviso antes del corte ──

def _runner(monkeypatch, ultima="v2.338.2", dias=8, log="Current runner version: '2.338.0'\n",
            fase="Running", status=200, exc=None):
    from datetime import UTC, datetime, timedelta

    import requests

    publicada = (datetime.now(UTC) - timedelta(days=dias)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _get(url, headers=None, params=None, timeout=None):
        if exc:
            raise exc
        assert url.endswith("/repos/actions/runner/releases/latest")
        return SimpleNamespace(status_code=status,
                               json=lambda: {"tag_name": ultima, "published_at": publicada})

    monkeypatch.setattr(requests, "get", _get)
    monkeypatch.setattr(watchdog, "_GH_TOKEN", "ghp_falso")
    core = MagicMock()
    core.list_namespaced_pod.return_value.items = [
        SimpleNamespace(status=SimpleNamespace(phase=fase), metadata=SimpleNamespace(name="runner-1"))]
    core.read_namespaced_pod_log.return_value = log
    return core


def test_runner_atrasado_avisa_con_dias_restantes(monkeypatch):
    problema = watchdog.check_runner_version(_runner(monkeypatch, dias=8))
    assert problema and "`github/runner-version`" in problema
    assert "2.338.0" in problema and "2.338.2" in problema
    assert "le quedan 22 días" in problema
    assert "amael-services/github-runner/Dockerfile" in problema


def test_runner_al_dia_no_avisa(monkeypatch):
    log = "Current runner version: '2.338.2'\n"
    assert watchdog.check_runner_version(_runner(monkeypatch, log=log)) is None


def test_version_nueva_reciente_no_avisa_aun(monkeypatch):
    assert watchdog.check_runner_version(_runner(monkeypatch, dias=3)) is None


def test_pasado_el_corte_lo_dice(monkeypatch):
    problema = watchdog.check_runner_version(_runner(monkeypatch, dias=31))
    assert "ya puede haber dejado de asignarle jobs" in problema


def test_toma_la_ultima_version_del_log(monkeypatch):
    log = "Current runner version: '2.337.0'\nCurrent runner version: '2.338.2'\n"
    assert watchdog.check_runner_version(_runner(monkeypatch, log=log)) is None


def test_sin_pod_running_o_sin_red_calla(monkeypatch):
    assert watchdog.check_runner_version(_runner(monkeypatch, fase="Pending")) is None
    assert watchdog.check_runner_version(_runner(monkeypatch, exc=ConnectionError("x"))) is None
    assert watchdog.check_runner_version(_runner(monkeypatch, status=403)) is None


def test_version_del_runner_desactivable_sin_token(monkeypatch):
    core = _runner(monkeypatch)
    monkeypatch.setattr(watchdog, "_GH_TOKEN", "")
    assert watchdog.check_runner_version(core) is None


def test_aviso_de_version_se_repite_una_vez_al_dia(monkeypatch):
    ttl = {}

    class _R(_FakeRedis):
        def set(self, key, value, ex=None, nx=False):
            ttl[key] = ex
            return super().set(key, value, ex=ex, nx=nx)

    monkeypatch.setattr(watchdog, "_redis", lambda: _R())
    monkeypatch.setattr(watchdog, "send_alert", lambda problems: True)
    watchdog.notify(["`github/runner-version` en 2.338.0 …", "`amael-ia/postgres` SIN RÉPLICAS"])
    assert ttl["watchdog:alerted:github/runner-version"] == 24 * 60 * 60
    assert ttl["watchdog:alerted:amael-ia/postgres"] == watchdog._REALERT_MIN * 60


# ── Muestras WAN en Postgres (A3, 11-dic-2026) ─────────────────────────────

def test_estado_wan_clasifica():
    assert watchdog.estado_wan(None) == "sin_respuesta"
    assert watchdog.estado_wan(("1.2.3.4", "AS8151 UNINET")) == "principal"
    assert watchdog.estado_wan(("1.2.3.4", "AS136787 NordVPN")) == "vpn"
    assert watchdog.estado_wan(("1.2.3.4", "AS14593 Space Exploration")) == "respaldo"


def test_muestra_wan_sin_password_no_conecta(monkeypatch):
    monkeypatch.delenv("POSTGRES_PASSWORD", raising=False)
    assert watchdog.guardar_muestra_wan(("1.2.3.4", "AS8151 UNINET"), _t(0)) is False


def test_muestra_wan_inserta_estado(monkeypatch):
    import sys

    cur = MagicMock()
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    conn.__enter__.return_value = conn
    fake = SimpleNamespace(connect=MagicMock(return_value=conn))
    monkeypatch.setitem(sys.modules, "psycopg2", fake)
    monkeypatch.setenv("POSTGRES_PASSWORD", "x")

    assert watchdog.guardar_muestra_wan(("129.222.1.1", "AS14593 Starlink"), _t(0)) is True
    sql, params = cur.execute.call_args_list[-1].args
    assert "INSERT INTO sre_wan_muestras" in sql
    assert params[1:] == ("respaldo", "AS14593 Starlink", "129.222.1.1")
    conn.close.assert_called_once()


def test_muestra_wan_error_de_postgres_no_rompe(monkeypatch):
    import sys

    fake = SimpleNamespace(connect=MagicMock(side_effect=RuntimeError("caído")))
    monkeypatch.setitem(sys.modules, "psycopg2", fake)
    monkeypatch.setenv("POSTGRES_PASSWORD", "x")
    assert watchdog.guardar_muestra_wan(None, _t(0)) is False


def test_check_wan_guarda_muestra_aunque_ipinfo_no_conteste(monkeypatch):
    vistos = []
    monkeypatch.setattr(watchdog, "_wan_actual", lambda: None)
    monkeypatch.setattr(watchdog, "guardar_muestra_wan", lambda a, n: vistos.append(a))
    assert watchdog.check_wan(_WanRedis(), _t(0)) == (None, None)
    assert vistos == [None]
