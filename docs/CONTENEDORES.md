# Multibot2 en contenedores Docker

Guía del estado real de producción, operación diaria y reglas de seguridad del
stack `multibot2`.

- **Estado verificado:** 2026-12-19 (UTC).
- **Corte ejecutado:** 2026-12-17 16:07 UTC.
- **Stack (fuente de verdad):** `/home/ubuntu/stacks/multibot2/` (`compose.yaml`).
- **Repositorio:** `/home/ubuntu/repos/multibot2` (rama `main`).

## 1. Estado actual

Al 2026-12-19, el bot corre en contenedores Docker dentro del stack local:

| Recurso | Estado |
| --- | --- |
| `multibot2-local-api` | `running` / `healthy` |
| `multibot2-bot` | `running` / `healthy` |
| `multibot2-bot.service` (systemd user del host) | `inactive` / `disabled` |
| `multibot2-local-api.service` (systemd user del host) | `inactive` / `disabled` |
| `freevc-ondemand.service` (systemd user del host) | `active` / `enabled` |

Regla crítica: **nunca ejecutes el contenedor y el servicio systemd al mismo
tiempo**. Ambos harían polling de Telegram y provocarían conflictos
(`TelegramConflictError`). El host ya no escucha en `127.0.0.1:8081`; ese puerto
solo existe dentro de la red interna del stack.

## 2. Servicios, contenedores, límites y healthchecks

| Servicio | Contenedor | Imagen | Límites | Healthcheck | Notas |
| --- | --- | --- | --- | --- | --- |
| `local-api` | `multibot2-local-api` | `aiogram/telegram-bot-api@sha256:64c28a2b615fa8a5ea75b933c519eedf00deecf922ca4b153941a60459c6bac8` (Bot API 10.5, Alpine) | 384 MB RAM / 0.75 CPU / 256 pids | `wget -S -O /dev/null http://127.0.0.1:8081/ 2>&1 \| grep -q 'HTTP/'` cada 15 s, timeout 5 s, 5 intentos, `start_period` 10 s | Sin puertos publicados; escucha en `0.0.0.0:8081` solo dentro de `multibot2_net`; `user: "1000:1000"`; `TELEGRAM_LOCAL=1`; datos en `/data/telegram-bot-api` y `/data/telegram-bot-api-tmp`. |
| `bot` | `multibot2-bot` | `multibot2-bot:${IMAGE_TAG:-local}` (build desde `/home/ubuntu/repos/multibot2` con el `Dockerfile` del stack) | 768 MB RAM / 1.0 CPU / 512 pids | `pgrep -f /opt/venv/bin/python run.py` cada 30 s, timeout 5 s, 3 intentos, `start_period` 20 s | Sin puertos publicados; polling; comando `/opt/venv/bin/python run.py`; `user: "1000:1000"`; `depends_on: local-api healthy`; `env_file: app.env`; healthcheck de **liveness únicamente: no verifica la conexión con Telegram**. |

**Ojo con el healthcheck del bot:** `pgrep` solo confirma que el proceso
`run.py` sigue vivo. Si Telegram no responde o el token tiene problemas, el
contenedor puede seguir marcado `healthy`; revisa los logs para confirmar el
polling real.

Configuración común de ambos servicios en `compose.yaml`:

- `restart: unless-stopped`, `init: true`, `security_opt: no-new-privileges:true`.
- Logging `json-file` con `max-size: 10m` y `max-file: 3`.
- Usuario `1000:1000`.
- Red propia `multibot2_net` (driver `bridge`).

Herramientas disponibles en la imagen del bot (verificadas en la imagen):

- ImageMagick `magick` 7.1.2-18
- ffmpeg 8.0.1
- G'MIC 2.9.4
- Deno 2.9.7
- yt-dlp 2026.12.12
- gallery-dl 1.32.14
- Node v22.22.1
- Python 3.14.4 (venv `/opt/venv`)

Modo de Telegram en producción: `TELEGRAM_LOCAL_MODE=True` con URL local
`http://local-api:8081/bot` (la URL y el resto de configuración no sensible
viven en `app.env` del stack; no lo leas ni lo imprimas).

## 3. Red interna y exposición

- Red propia `multibot2_net` (bridge). Nada del stack está conectado a la red
  `edge` ni al túnel de Cloudflare.
- Ningún servicio publica puertos en el host. `docker compose ps` puede mostrar
  `8081-8082/tcp` como puertos expuestos de la imagen, pero **no hay mapeo al
  host**; la API local solo es alcanzable por DNS interno (`local-api`) desde
  otros contenedores de `multibot2_net`.
- El bot trabaja por polling saliente; no necesita ingress.

## 4. Datos, montajes y FreeVC en el host

| Host | Contenedor | Modo | Uso |
| --- | --- | --- | --- |
| `/home/ubuntu/data/multibot2` | `/data` | rw (uid 1000) | Datos persistentes: `voice_refs/`, `user_settings/`, `tmp/`, `telegram-bot-api/` |
| `/home/ubuntu/freevc-colab` | `/home/ubuntu/freevc-colab` | rw (mismo path) | Intercambio con el glue de Colab: lee `url.txt`, `api_key`, `state`; escribe `start_request` |

Variables de paths de datos: `VOICE_REFS_DIR=/data/voice_refs`,
`USER_SETTINGS_DIR=/data/user_settings`, `TEMP_DIR=TMPDIR=/data/tmp`.
`local-api` además usa `/data/telegram-bot-api` y `/data/telegram-bot-api-tmp`.

**FreeVC:**

- `freevc-ondemand.service` **sigue en el host**, `active` y `enabled`. Es el
  glue que arranca la sesión de Colab cuando el bot toca `start_request`.
- **No se containerizó.** No lo detengas, no lo deshabilites y no lo borres.
- El bot lo usa a través del bind mount rw de `/home/ubuntu/freevc-colab`.
- Scripts y unidades relacionados en el repo: `scripts/arrancar_freevc.sh`,
  `scripts/parar_freevc.sh`, `scripts/freevc_ondemand.sh`,
  `deploy/systemd/freevc-ondemand.service`.
- **GPU compartida con DianaV2 (`whisper-colab`):** `scripts/arrancar_freevc.sh`
  adquiere el bloqueo compartido `/home/ubuntu/freevc-colab/colab_gpu.lock`
  antes de levantar `freevc`. Si la sesión `whisper` de DianaV2 está ocupada
  (`busy: true`), espera hasta `WHISPER_BUSY_WAIT` (default 60 s) y aborta sin
  interrumpirla; si está libre, la detiene y actualiza `/home/ubuntu/whisper-colab/state`.

## 5. Secretos y configuración

- Los secretos viven en `/home/ubuntu/stacks/multibot2/secrets/` (directorio
  `700`, archivos `600`) y se montan como Docker Compose secrets en
  `/run/secrets`:
  - `bot_token`
  - `replicate_api_token`
  - `telegram_api_id`
  - `telegram_api_hash`
  - `cookies_content_base64`
- `entrypoint.sh` (bot) exporta `BOT_TOKEN`, `REPLICATE_API_TOKEN` y
  `COOKIES_CONTENT_BASE64` desde `/run/secrets` sin imprimirlos.
- `entrypoint-local-api.sh` exporta `TELEGRAM_API_ID` y `TELEGRAM_API_HASH`
  desde `/run/secrets` y ejecuta `telegram-bot-api` como uid 1000.
- `.env` y `app.env` del stack contienen únicamente configuración no sensible
  (por ejemplo `IMAGE_TAG`, modo local de Telegram, paths y timeouts).
- **Nunca leas, imprimas, copies ni cites el contenido de `.env`, `app.env` ni
  `secrets/`**, ni los pases por argumentos de `docker`/`docker compose`.

## 6. Operación diaria

Usa el wrapper seguro `stackctl` (rutas fijas, sin operaciones destructivas):

```bash
/home/ubuntu/stacks/scripts/stackctl list
/home/ubuntu/stacks/scripts/stackctl ps multibot2
/home/ubuntu/stacks/scripts/stackctl health multibot2
/home/ubuntu/stacks/scripts/stackctl logs multibot2 bot
/home/ubuntu/stacks/scripts/stackctl logs multibot2 local-api
```

Si tu sesión no tiene el grupo `docker` activo, usa `sg docker -c '...'` o
invoca `stackctl` directamente (internamente usa `sg docker -c`).

Operaciones **mutantes** (aprobación explícita del usuario antes de ejecutar):

```bash
/home/ubuntu/stacks/scripts/stackctl restart multibot2 bot --yes
/home/ubuntu/stacks/scripts/stackctl restart multibot2 local-api --yes
```

Recomendaciones:

- Revisa logs sin volcar secretos; los entrypoints no los imprimen, pero evita
  comandos que muestren `/run/secrets` o variables de entorno.
- No ejecutes `docker compose up`/`stop`/`restart` directo sobre el stack sin
  aprobación.
- Para el rollback de emergencia a systemd, consulta
  `deploy/systemd/README.md` y el plan de rollback del stack. Antes de arrancar
  un servicio systemd, detén su contenedor correspondiente.

## 7. Despliegue, autodeploy y rollback

### Despliegue manual versionado

```bash
/home/ubuntu/stacks/scripts/deploy.sh multibot2 [--tag <version>] [--skip-build] [--dry-run]
```

- Requiere aprobación explícita (toca producción).
- `multibot2` no tiene PostgreSQL: `deploy.sh` omite el respaldo previo de base
  de datos.
- Tag por defecto: `YYYYMMDD-<shortsha>` (fecha UTC + commit corto del repo).
- Flujo: verifica salud previa, construye con `IMAGE_TAG=<tag> docker compose
  build`, levanta con `IMAGE_TAG=<tag> docker compose up -d` (nunca `down`),
  espera `healthy`, ejecuta smoke local, guarda la etiqueta sana en
  `/home/ubuntu/stacks/multibot2/.last_successful_tag` (600), actualiza
  `multibot2-bot:local` a la versión sana y aplica retención de etiquetas
  antiguas.
- Smoke de `multibot2` en `deploy.sh` (verificado en el script): confirma que
  `multibot2-local-api` y `multibot2-bot` existen, están `running`, `healthy` y
  con 0 reinicios. **No revisa logs ni la conexión real a Telegram**; esa
  verificación es manual (logs del bot y una interacción de prueba).
- Rollback automático: si falla build, `up`, health o smoke, restaura con
  `IMAGE_TAG=<tag_anterior> docker compose up -d` usando `.last_successful_tag`
  y vuelve a verificar salud/smoke.
- Logs de despliegue (sin secretos): `/home/ubuntu/backups/deploy/`
  (`deploy-multibot2-*.log`, directorio 700, archivos 600).
- `--dry-run` muestra el plan sin construir ni levantar.

### Autodeploy en push

Los pushes a `main` del repo `/home/ubuntu/repos/multibot2` disparan:

1. Webhook de GitHub.
2. Action `autodeploy` de Komodo.
3. `/home/ubuntu/stacks/scripts/autodeploy.sh multibot2`.
4. `git fetch` + `git merge --ff-only` en el repo local.
5. `/home/ubuntu/stacks/scripts/deploy.sh multibot2`.

- Si hay cambios locales sin commit en archivos versionados (`ALLOW_DIRTY=""` en
  `/home/ubuntu/stacks/scripts/autodeploy.conf`), el autodeploy **aborta sin
  tocar producción** y avisa por Telegram.
- Si el `HEAD` ya fue desplegado por una corrida anterior del mismo webhook,
  omite el build duplicado.
- Para pausar el autodeploy de este stack, edita `ENABLED_STACKS` en
  `/home/ubuntu/stacks/scripts/autodeploy.conf` (con aprobación).
- **Cada cambio se commitea en su propia rama desde `dev` y entra por PR a `dev`**
  (ver `/home/ubuntu/stacks/FLUJO_RAMAS.md`); llega a `main` con el PR de release
  `dev` → `main`, y ese merge dispara el autodeploy en producción. Deja el repo
  limpio antes de empujar.

### Rollback manual / emergencia

- Rollback versionado: `deploy.sh` lo hace automáticamente; manualmente puedes
  ejecutar `IMAGE_TAG=<tag_anterior> docker compose up -d` desde el stack solo
  con aprobación y sin `down`.
- Rollback a systemd del host: consulta `deploy/systemd/README.md` (units
  históricas, hoy `inactive`/`disabled`). No arranques ambos a la vez.
- Restauración del directorio de datos de Telegram (salto Bot API 10.3→10.5):
  hay respaldo completo en
  `/home/ubuntu/backups/pre-ajuste-2026-12-17/multibot2/`. No borres ni muevas
  respaldos sin aprobación.

## 8. Salto de Bot API 10.3 a 10.5 y respaldo

- En el host corría `telegram-bot-api` 10.3; en el contenedor `local-api` corre
  Bot API 10.5 (imagen `aiogram/telegram-bot-api` fijada por digest).
- El directorio `/home/ubuntu/data/multibot2/telegram-bot-api` es compartido
  entre host y contenedor (`/data/telegram-bot-api`).
- Antes del ajuste se tomó un backup completo del directorio en
  `/home/ubuntu/backups/pre-ajuste-2026-12-17/multibot2/` (incluye copia de
  `telegram-bot-api/`, además de `repo.env`, `local-api.env`, `voice_refs/` y
  `user_settings/`; no incluye `tmp/`).
- Si necesitas volver a 10.3 y hay incompatibilidad de datos, el procedimiento
  de restauración está en `/home/ubuntu/stacks/multibot2/MIGRATION_NOTES.md`
  (sección de rollback). Requiere aprobación y coordinación.

## 9. Validaciones y tests

- `/home/ubuntu/stacks/scripts/check-all.sh` para `multibot2` ejecuta:
  - `docker compose config -q`
  - verificación de permisos de `secrets/`
  El resto de validaciones funcionales/tests se documenta en
  `/home/ubuntu/stacks/multibot2/MIGRATION_NOTES.md`.
- Tests del repo dentro de la imagen (etapa `test` del `Dockerfile` del stack):

  ```bash
  sg docker -c 'docker build -f /home/ubuntu/stacks/multibot2/Dockerfile --target test -t multibot2-bot:test /home/ubuntu/repos/multibot2'
  sg docker -c 'docker run --rm --network none -e BOT_TOKEN=123456:dummy multibot2-bot:test'
  ```

  Resultado documentado: **358 passed, 6 failed**. Los 6 fallos son
  preexistentes del repo y no están relacionados con el contenedor:
  - 5 en `tests/integration/test_download_flow.py` (texto esperado/versión)
  - 1 en `test_join_downloads_document_file_id` (mocks)
  - Baseline del host antes del corte: 356 passed, 8 failed.
- Validación aislada de `local-api`: healthcheck interno e interno-entre-
  contenedores devuelven `HTTP/1.1 404 Not Found` (el `grep 'HTTP/'` pasa), sin
  puerto publicado y sin tocar `/home/ubuntu/data/multibot2`.
- `bot.config` se importó con secretos dummy: `TELEGRAM_LOCAL_MODE=True`, URL
  `http://local-api:8081/bot`, paths `/data/*`; `candid_engine.is_available()` y
  `gmic_available()` devuelven `True`.

## 10. Reglas de seguridad y prohibiciones

- Nunca leas, imprimas, copies ni cites valores de secretos, ni el contenido
  de `.env`, `app.env` o `secrets/`. No los pases por argumentos de Docker.
- Prohibido ejecutar `docker compose down`, `docker compose down -v`,
  `docker volume rm`, `docker rm -f`, `prune` o cualquier variante que borre
  contenedores, volúmenes, datos o respaldos.
- Toda operación mutante (reiniciar, detener, levantar, desplegar, reconstruir)
  requiere aprobación explícita del usuario.
- No toques el stack `edge`/`cloudflared-edge` ni otros stacks fuera de
  alcance.
- No montes `/var/run/docker.sock` en contenedores ni uses contenedores
  privilegiados.
- Los cambios entran por PR a `dev` y llegan a `main` con el PR de release `dev` → `main` (ver `/home/ubuntu/stacks/FLUJO_RAMAS.md`); ese merge dispara autodeploy a
  producción. Deja el repo limpio antes de empujar.
- No ejecutes contenedor y systemd del mismo servicio a la vez (doble polling).
- No detengas ni borres `freevc-ondemand.service`; sigue activo en el host.
- Las reglas completas del host están en `/home/ubuntu/stacks/AGENTS.md`.

## 11. Desarrollo local vs producción en contenedores

**Producción:** Docker Compose en `/home/ubuntu/stacks/multibot2/`. Los cambios
llegan por push a `main` (autodeploy) o por `deploy.sh` con aprobación.

**Desarrollo local:** puedes usar el venv del repo (`.venv`, Python 3.14.4) y
`python run.py` con configuración de desarrollo (`.env`, sin
`TELEGRAM_LOCAL_MODE` o con una API local de prueba). Consideraciones:

- La instalación y ejecución local descritas en el `README.md` son para
  desarrollo, no para producción.
- `TEMP_DIR`, `VOICE_REFS_DIR` y `USER_SETTINGS_DIR` en desarrollo deben apuntar
  a directorios de prueba (o a los paths `/data/*` solo si estás dentro del
  contenedor). No uses el data vivo de producción desde el host.
- Si pruebas con el token real, asegúrate de que ni el contenedor ni el systemd
  del host estén haciendo polling; nunca ejecutes dos pollers a la vez.
- Para correr tests localmente: `pytest tests/` con el venv del repo. Ten en
  cuenta los fallos preexistentes mencionados arriba.

## 12. Railway (legado)

El repo conserva archivos de la etapa Railway:

- `railway.toml`
- `Dockerfile` del repo (distinto del `Dockerfile` del stack)
- `docker/railway-entrypoint.sh`
- `docker-compose.yml` del repo (desarrollo local antiguo)

Son **legado histórico**. La producción actual es el stack local de Docker
Compose descrito en este documento; no afirmes que Railway esté activo ni lo
uses como referencia de despliegue. No borres esos archivos ni recursos de
Railway sin aprobación.

## 13. Referencias

- Reglas operativas del host: `/home/ubuntu/stacks/AGENTS.md`
- Scripts (`stackctl`, `deploy.sh`, `check-all.sh`):
  `/home/ubuntu/stacks/scripts/README.md`
- Panel y autodeploy (Komodo): `/home/ubuntu/stacks/komodo/README.md`
- Runbook de la segunda ola:
  `/home/ubuntu/repos/MIGRACION_SEGUNDA_OLA_RUNBOOK.md`
- Stack: `/home/ubuntu/stacks/multibot2/compose.yaml`,
  `/home/ubuntu/stacks/multibot2/README.md`,
  `/home/ubuntu/stacks/multibot2/MIGRATION_NOTES.md`
- Units systemd (históricas + FreeVC): `deploy/systemd/README.md`
- Nota: al 2026-12-19, el `README.md` y `MIGRATION_NOTES.md` del stack todavía
  describen el estado previo al corte; toma `compose.yaml` y este documento como
  referencia del estado actual.
