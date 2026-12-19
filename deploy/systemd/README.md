# Units systemd de usuario (host EC2)

## Estado actual

Al 2026-12-19, la producción de `multibot2` corre en contenedores Docker con el
stack `/home/ubuntu/stacks/multibot2/` (ver `docs/CONTENEDORES.md`).

Las units del host quedaron así tras el corte del 2026-12-17 16:07 UTC:

| Unit | Estado | Nota |
| --- | --- | --- |
| `multibot2-bot.service` | `inactive` / `disabled` | Histórica; solo rollback de emergencia |
| `multibot2-local-api.service` | `inactive` / `disabled` | Histórica; solo rollback de emergencia |
| `freevc-ondemand.service` | `active` / `enabled` | **Sigue activa en el host**; no se containerizó |

Regla crítica: **nunca arranques una unit de `multibot2` mientras su contenedor
está corriendo**. Eso provocaría doble polling y conflictos con Telegram
(`TelegramConflictError`). Antes de reactivar una unit, detén el contenedor
correspondiente con aprobación explícita.

`freevc-ondemand.service` es el glue de Colab que usa el bot. No la detengas, no
la deshabilites y no la borres; el contenedor `multibot2-bot` la usa a través
del bind mount `/home/ubuntu/freevc-colab`.

## Units históricas de multibot2 (rollback de emergencia)

Estas instrucciones son solo de referencia histórica. No las uses en operación
normal; el procedimiento de rollback y sus riesgos están en
`/home/ubuntu/stacks/multibot2/MIGRATION_NOTES.md` y
`docs/CONTENEDORES.md`.

Rutas de instalación en el host:

```text
~/.config/systemd/user/multibot2-bot.service
~/.config/systemd/user/multibot2-local-api.service
```

La unit propuesta de la API local histórica está en
`deploy/multibot2-local-api.service.proposed` y leía `TELEGRAM_API_ID` /
`TELEGRAM_API_HASH` desde `~/.config/multibot2/local-api.env` (no imprimas ni
cites su contenido).

Instalación / recarga (solo como usuario `ubuntu`, y solo en rollback
autorizado):

```bash
systemctl --user daemon-reload
systemctl --user enable --now multibot2-bot.service
```

Recuerda el orden en un rollback: detén primero el contenedor del bot y luego el
de `local-api` (sin `docker compose down`), arranca `multibot2-local-api` y
verifica que escuche en `127.0.0.1:8081`, y al final arranca `multibot2-bot`.

## FreeVC on-demand starter (activo en el host)

`freevc-ondemand.service` vigila `~/freevc-colab/start_request` (el archivo que
el bot toca cuando necesita el motor de voz) y ejecuta
`scripts/arrancar_freevc.sh` en segundo plano. Esta unit **sigue activa y
habilitada** en el host y no se movió a contenedores.

La instalación ya está hecha; si necesitaras reinstalarla (solo con
aprobación):

```bash
mkdir -p ~/.config/systemd/user
cp deploy/systemd/freevc-ondemand.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now freevc-ondemand.service
```

Necesita que la sesión del usuario siga viva aunque cierres sesión:

```bash
loginctl enable-linger ubuntu   # una vez; puede requerir sudo
```

Los logs van a `~/freevc-colab/ondemand.log` y al journal
(`journalctl --user -u freevc-ondemand`).

El lanzador expone el servidor de Colab a través de Tailscale cuando existe
`~/freevc-colab/ts_authkey` (modo 600); si no existe, usa un túnel rápido de
Cloudflare. El host debe estar unido al mismo tailnet:

```bash
sudo tailscale up --hostname=multibot2-ec2
tailscale status
```

El nodo de Colab es `freevc-colab` y el bot lo alcanza por MagicDNS
(`http://freevc-colab.<tailnet>.ts.net`), URL que el lanzador escribe en
`~/freevc-colab/url.txt`.

## Directorios de disco y temporales

`/tmp` en este host es un tmpfs pequeño. Por eso la unit histórica del bot
configuraba ambos:

- `TEMP_DIR=%h/data/multibot2/tmp` — lo usan `check_disk_space` y `TempManager`
- `TMPDIR=%h/data/multibot2/tmp` — lo usa `tempfile` de la stdlib de Python

`ExecStartPre` crea el directorio. En el contenedor actual los paths
equivalentes son `/data/tmp` (vía bind mount
`/home/ubuntu/data/multibot2:/data`). Si usas desarrollo local, mantén
`TEMP_DIR` en `.env` alineado con un directorio de prueba.
