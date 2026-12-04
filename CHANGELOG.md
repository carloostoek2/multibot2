multibot2 Changelog

Este documento registra cómo ha ido evolucionando el bot y qué problema intentamos resolver con cada cambio.

La idea no es listar cada modificación del código, sino dejar constancia de las decisiones detrás de cada cambio. Las entradas van de la más reciente a la más antigua.

---


Tailscale privado en lugar del túnel público — 2026-12-04

ComfyUI usaba el mismo camino que FreeVC: `comfyui-tunnel.service` hace `ssh root@colab-comfy` y ese host usa `colab ssh --proxy-mode`. No era un problema exclusivo del clonador: el endpoint SSH de Colab devuelve **HTTP 403** para estas cuentas, y el túnel de ComfyUI está deshabilitado justamente por eso. La solución es un transporte que no dependa del SSH de Colab.

- **Host:** Tailscale 1.106.4 instalado y unido como `multibot2-ec2` (100.95.6.22); MagicDNS activo.
- **Colab:** `tailscaled` en modo *userspace* (Colab no tiene `/dev/net/tun`) y `tailscale serve --bg --http=80 http://127.0.0.1:8000`. El nodo se llama `freevc-colab` y se llega por `http://freevc-colab.taile9d559.ts.net`. `serve` enruta por el Host de MagicDNS: la IP directa responde 404.
- **Auth:** la key va en `~/freevc-colab/ts_authkey` (modo 600, fuera de git). Si no existe, el launcher cae al quick tunnel de Cloudflare; si existe, Tailscale es el camino normal y Cloudflare no se levanta.
- **Estabilidad:** con una key ephemeral el nodo desaparece al cerrar la sesión y el nombre `freevc-colab` se reutiliza. La key actual **no** es ephemeral: el nodo anterior queda `idle` y el siguiente recibe `freevc-colab-1` (observado en la prueba). El launcher lee el DNS real de `tailscale status` y publica esa URL, así que el bot no depende del sufijo. Para limpiar los nodos `idle`, bórralos en el admin o cambia a una key ephemeral.
- **Verificado:** `/health` desde el host y una conversión real de 3 s por Tailscale (~32 s con el calentamiento de CUDA).
- **Privado:** a diferencia del quick tunnel, el puerto no queda expuesto a Internet; solo los nodos del tailnet llegan, y `/convert` sigue exigiendo `X-API-Key`.

---


FreeVC en T4 gratuita con túnel y arranque bajo demanda — 2026-12-04

El clonador no abría su sesión de Colab y, cuando lo hacía, el bot caía a Replicate (sin crédito). Había tres problemas encadenados y ninguno era que se pidiera una L4: el launcher ya pedía `--gpu T4`, pero Colab rechazaba la asignación de forma transitoria y el script se rendía al primer intento. Además, `colab exec -f` recibía la ruta remota `/content/...` y fallaba con `FileNotFoundError` local, y el plan gratuito devuelve **HTTP 403** en el endpoint SSH, así que el forward local nunca conectaba.

- **GPU:** T4 por defecto (la del plan gratuito). `FREEVC_GPU` permite pedir otra primero y `FREEVC_GPU_FALLBACK` (T4) se intenta **una sola vez** si la primera falla; entre intentos se limpia la sesión a medias. `FREEVC_GPU=L4` pediría L4 una vez y luego T4.
- **Arranque:** se corrigió la ruta de `colab exec -f` (el archivo se lee en la máquina local) y `freevc_colab_start.py` ahora levanta un **quick tunnel de Cloudflare** dentro de Colab y publica la URL. El túnel SSH anterior se elimina: esta cuenta recibe 403 incluso en una sesión CPU nueva.
- **URL:** `url.txt` guarda la URL `https://…trycloudflare.com`; `/convert` sigue exigiendo `X-API-Key`, así que el túnel expone el puerto pero no el clon sin clave.
- **Bajo demanda:** faltaba el daemon que atiende `start_request`. Se agrega `scripts/freevc_ondemand.sh` y `deploy/systemd/freevc-ondemand.service`; consulta `/health` antes de arrancar (no confía solo en `state`) y respeta un cooldown de 5 min tras un fallo.
- **Config local:** `VOICE_CLONE_BACKEND=freevc` para no intentar Replicate mientras no hay crédito.
- **Tests:** el launcher cubre la ruta local de `exec`, el fallback T4 y que el túnel sea Cloudflare y no SSH.

---


Cambio de cuenta del clonador de voz sin tocar ComfyUI — 2026-12-04

El clonador ya usaba un llavero OAuth propio (`/home/ubuntu/freevc-colab/.colab-keyring`), pero no había una forma práctica de cambiar de cuenta: había que editar o borrar el llavero a mano. Ahora el lanzador expone `login`, `whoami` y `status`, equivalentes a los de `colab-comfy` pero sobre el llavero aislado, así que la cuenta de ComfyUI no se modifica.

- **Cuenta:** `scripts/arrancar_freevc.sh login` detiene la sesión y el túnel de la cuenta anterior, borra el token del llavero aislado y falla si no pudo borrarlo; `whoami` muestra la cuenta activa y `status` añade sesión y salud del servidor.
- **Aislamiento:** colab-cli resuelve su `token.json` heredado con `~`, no con XDG, así que FreeVC usa además un `HOME` propio (`/home/ubuntu/freevc-colab/.colab-home`). Así no lee ni borra el token heredado de ComfyUI. El arranque exige un token válido propio y rechaza los corruptos.
- **Acceso:** en esta máquina, `colab-freevc login|whoami|status` es equivalente (enlace en `/home/ubuntu/bin`); una opción desconocida termina con error en vez de arrancar por accidente.
- **Tests:** `tests/unit/test_freevc_launcher_accounts.py` cubre help, whoami aislado, token corrupto, login con limpieza verificada, fallo al borrar, subcomando desconocido, rechazo de arranque sin cuenta y `parar_freevc.sh` con HOME aislado.

---


FreeVC self-hosted con EQ de cuerpo y ruido de sala — 2026-12-02

Seed-VC no daba el resultado buscado: su rama timbre-only sonaba limpia pero artificial, la rama de estilo re-generaba palabras en español y el modelo está archivado. Las pruebas A/B en T4 mostraron que FreeVC 24k conserva el contenido (WER 0,0 % en una conversión entre hablantes) y, una vez caliente, convierte una nota de 60 s en ~3 s. Con EQ de cuerpo y una cama de ruido marrón el resultado deja de sonar a parlante pequeño y gana cuerpo sin volver al robot.

- **Backend:** cliente HTTP `/health` y `/convert` para FreeVC 24k self-hosted en Colab, con Replicate como respaldo. `VOICE_CLONE_BACKEND=auto|freevc|replicate`.
- **Post-proceso:** EQ de cuerpo (highpass 70 Hz, +3,5 dB en 130 Hz, −1,5 dB en 400 Hz y 2,8 kHz, +1,5 dB en 5 kHz, compresión 3:1 y limitador), ruido marrón a −65 dBFS y `loudnorm` a −16 LUFS antes de Opus.
- **Referencia:** recorte de solo silencios de los extremos, sin quitar pausas internas, y 10 s por defecto (`VOICE_REF_SECONDS`).
- **Limpieza:** se elimina Seed-VC del bot, la configuración y los tests. Qwen3-TTS quedó descartado para este flujo: lee bien el texto, pero acelera, ignora puntuación y se degrada en pasajes largos.
- **Operación:** `scripts/arrancar_freevc.sh` y `scripts/parar_freevc.sh`; el servidor vive en `scripts/freevc_server.py`.


---


Clonar voz en T4: cuenta dedicada, timeouts y daemon consciente de conversiones — 2026-12-01

La cuenta de Colab del clonador se agotó (0 unidades, solo T4) y el motor pasó a una cuenta dedicada, sin compartirla con comfy. En T4 el arranque en frío tarda ~2 min (hasta 4+ si Colab reintenta la asignación) y una conversión de 15 s a 50 pasos mide ~21 s; una nota larga puede superar los 180 s. Los dos primeros clones fallaron: el daemon mató la sesión a mitad de conversión (`inactivo 182 s ≥ 180 s` → `RemoteProtocolError`) y, en el reintento, el bot se rindió a los 150 s mientras Colab reintentaba la T4 (`Assignment request failed; retrying`), cayendo a Replicate, que está sin crédito (402).

- **Cuenta aislada:** Seed-VC usa su propio keyring OAuth (`XDG_DATA_HOME=/home/ubuntu/seedvc-colab/.colab-keyring`) con `carlostoek2@gmail.com`. comfy conserva el keyring global y su cambio de cuenta manual.
- **Daemon:** `IDLE_STOP` 180→900 y `START_TIMEOUT` 360→900. El servidor solo marcaba `last_request_ts` al empezar y al terminar, así que una conversión larga en T4 parecía inactividad. `server.py` ahora reporta `busy` con `idle_seconds=0` mientras convierte, lo que permite volver a bajar `IDLE_STOP` sin quemar cuota.
- **Bot:** `SEEDVC_START_WAIT` 150→240 (default) y 300 en `.env`; `VOICE_CLONE_TIMEOUT` 360→600; `SEEDVC_CONVERT_TIMEOUT` 300→600. Medido en T4: pipeline completo 22.2 s con la sesión caliente.
- **Fallback:** Replicate sigue sin crédito; con los tiempos nuevos el fallback deja de dispararse por arranques lentos.

---


Clonar voz: referencia de 10 s y límite real de Seed-VC en español — 2026-11-26

La voz nueva sonaba muy limpia pero artificial. Buscando en la comunidad (GitHub issues, foros chinos/rusos/japoneses, Hugging Face y casos de doblaje) aparecen tres causas conocidas: el modelo V2 es de 22 kHz y su extractor de contenido es HuBERT entrenado en inglés; `convert_style=true` da naturalidad pero **re-genera** palabras; y los CFG altos añaden un brillo metálico. Con una frase natural de 15 s medimos WER: la rama de estilo quedó en **41–43%** (inventa palabras), y la rama timbre-only en **10.9% con referencia de 10 s**, 26.1% con 15 s/25 s, 19.6% con 8 s y 28.3% con 6 s. CFG 1.0 empeoró a 37%. Conclusión: Seed-VC no puede dar a la vez palabras fieles y emoción natural en español; 10 s es su mejor compromiso.

- **Bot:** la referencia que se envía a Seed-VC se limita a **10 s** (`SEEDVC_REF_SECONDS`), no a los 25 s que lee el modelo; así se reduce el prefijo AR y el drift. Se mantiene `convert_style=false` y 0.9/0.8, que fue el mejor WER.
- **Diagnóstico:** la rama de estilo no es una opción fiable para clonar contenido; la rama timbre-only es fiel en frases simples pero plana y sigue fallando en párrafos naturales. El techo es el modelo (22 kHz, contenido en inglés), no los pasos ni la GPU.
- **Siguiente paso recomendado:** modo «máxima calidad» con TTS nativo de español (CosyVoice 3 / Confucius4-TTS / Chatterbox Multilingual V3 con finetune es-ES/es-MX) o pipeline Qwen3-TTS español → Seed-VC para el timbre. Seed-VC queda como modo «fiel al ritmo».
- **Comunidad:** el issue #71 reporta un filtro robótico sobre todo en voces masculinas; la evaluación del propio proyecto admite DNSMOS algo por debajo de RVCv2; las pruebas rusas/japonesas prefieren el modelo de 44 kHz; los foros chinos avisan de que CFG alto produce metal; Vevo 1.5 es inestable y RVC necesita ~10 min de entrenamiento.

---


Clonar voz: timbre-only, 50 pasos y más guía de contenido — 2026-11-20

El clon seguía sonando metálico y cambiaba palabras. La causa principal era `convert_style=true`: en Seed-VC V2 activa la rama AR, que **regenera** acento y emoción en vez de conservar el contenido del audio original. El valor por defecto de Seed-VC es `false` (conversión de timbre). Además, 25 pasos es el valor por defecto, no el de calidad: el propio proyecto recomienda 30–50 para máxima calidad cuando no hay prisa.

- **Bot:** `SEEDVC_CONVERT_STYLE=false`, 50 pasos (`SEEDVC_DIFFUSION_STEPS`), `SEEDVC_INTELLIGIBILITY_CFG=0.9` y `SEEDVC_SIMILARITY_CFG=0.8`. El plazo de `/convert` sube de 120 s a 300 s para que 50 pasos no se corten en notas largas.
- **Servidor** (`/home/ubuntu/seedvc-colab/seedvc_cli.ipynb`, respaldo en `.bak-v2-25steps`): `convert_style` y los pasos por defecto también pasan a `false`/50, para que cualquier cliente que no envíe los campos obtenga el preset de calidad. Además, la salida se escala a un pico de −0.18 dBFS en vez de recortarse con `np.clip`, que distorsionaba la voz.
- **Entrega:** el post-proceso aplica una pre-ganancia de 0.95 y un limitador (`alimiter`) después del `lowshelf`; sin eso, el refuerzo de graves empujaba una señal que ya venía a 0 dBFS y el Opus terminaba recortando.
- **Por qué no basta con Seed-VC en español:** su extractor de contenido V2 usa `facebook/hubert-large-ll60k` (entrenado en inglés) y el proyecto está archivado desde 2025-04. Hay casos reportados de problemas con la /r/ y /rr/ en español. Si tras este cambio la pronunciación sigue fallando, la vía correcta es ASR + TTS zero-shot en español (CosyVoice 3, Chatterbox Multilingual V3 o Confucius4-TTS), no seguir subiendo pasos.

---


Clonar voz pasa a Seed-VC V2 con 25 pasos y entrega con menos pérdida — 2026-11-20

El clon sonaba peor que con FreeVC. El servidor usaba Seed-VC **V1** con **10 pasos** de difusión, que es el ajuste pensado para tiempo real. Con la misma nota medimos calidad estimada (SQUIM PESQ) y parecido con la voz de referencia (ECAPA): FreeVC 4.05 / 0.55, V1 con 10 pasos 1.97 / 0.67, y subir V1 a 25–60 pasos no limpiaba el audio. **V2 con 25 pasos** quedó en 2.92 / 0.65.

- **Servidor** (`/home/ubuntu/seedvc-colab/seedvc_cli.ipynb`, respaldo en `.bak-v1`): carga Seed-VC V2 por defecto (`SEEDVC_MODELO=v1` vuelve al anterior). `/convert` acepta `convert_style`, `intelligibility_cfg_rate`, `similarity_cfg_rate`, `top_p`, `temperature` y `repetition_penalty`, y `/health` informa el modelo.
- **Bot:** 25 pasos por defecto (`SEEDVC_DIFFUSION_STEPS`) y parámetros de V2 configurables por env (ver `.env.example`).
- **Referencia:** `/voz_ref` guarda además `reference.flac` (sin pérdida), que se prefiere al clonar. Antes de enviarla se le quitan los silencios (Seed-VC solo lee los primeros ~25 s) y se normaliza el volumen.
- **Entrega:** se quita el recorte de agudos (highshelf −2 dB @ 4 kHz) y la nota de voz pasa de Opus 24 kbps `voip` a 48 kbps `audio`.

---


El grano de «Fotográfico» depende de la luz, tiene tamaño y va al final del pipeline de álbum — 2026-11-11

El grano anterior era ruido de un píxel con la misma fuerza en todo el tono, y el de G'MIC por sí solo dejaba la piel casi lisa. Además, en el pipeline de álbum Mejorar corría después de la textura, así que podía volver a afilar el grano.

- **Grano de luminancia con tamaño:** monocromo, generado a menor resolución y ampliado para que cada grano ocupe varios píxeles. Es pleno en sombras y medios tonos y se apaga en altas luces (máscara `1 - 0.8·L²`). Los presets Sutil, Media y Fuerte ganan rangos de `grain_size`, `chroma_noise` y `sharpen`.
- **Ruido de croma solo en sombras**, más grueso que el grano de luminancia, con los dos motores.
- **Enfoque de ISP** (`-unsharp`) después de la caída óptica. Con G'MIC, el grano de ImageMagick se mantiene al 60 % (`GMIC_BASE_GRAIN`) y G'MIC solo aporta el carácter de película.
- **Grano más grueso en entrega como foto de Telegram:** con salida `.jpg` el tamaño se multiplica por 1.5 (`PHOTO_COARSE`), porque Telegram reescala y recomprime; en PNG se queda en 1.0.
- **Pipeline de álbum:** ahora es Mejorar (`suave`) → Fotográfico con el preset guardado del usuario, con la textura al final. Si ImageMagick no está, el segundo paso cae a Naturalizar.
- `ImageProcessor.add_noise` (Naturalizar) usa el mismo enfoque: grano de 1.6 px y máscara de luminancia, sin el bucle por píxel.
- Commit directo [`ca2ffc6`](https://github.com/carloostoek2/multibot2/commit/ca2ffc6fc7471e22893b0f87df5a612262c12896).

---

Nueva acción «📷 Fotográfico» con efecto candid y entrega configurable — 2026-10-28

Esta acción porta al bot la cadena fotográfica de `ai-candid/candid.py`, que da a una imagen el aspecto de una foto real (óptica, tono, balance de blancos imperfecto, historial JPEG y grano).

- **`bot/candid_engine.py`:** cadena con ImageMagick 7 y grano de película con G'MIC; si G'MIC no está, usa el grano de ImageMagick. Rechaza entradas de más de 40 MP (`MAX_INPUT_PIXELS`).
- **Menú de imágenes:** «📷 Fotográfico» con presets Sutil, Media (por defecto) y Fuerte. El preset se guarda por usuario (`image_candid_preset`).
- **Entrega:** como archivo PNG, sin la recompresión de Telegram (por defecto), o como imagen normal. El modo se guarda por usuario (`image_candid_delivery`: `document` o `photo`). En modo PNG los álbumes se envían como `InputMediaDocument`.
- La imagen Docker instala `imagemagick` y `gmic`.
- Commit directo [`71d6d38`](https://github.com/carloostoek2/multibot2/commit/71d6d38c19e57497edf423e0f9b45940f0b2438f).

---


Clonar voz usa Seed-VC propio, lo arranca bajo demanda y cae a FreeVC si no está — 2026-10-26

FreeVC en Replicate tarda de 3 a 5 minutos por nota. Ahora el bot puede usar un servidor Seed-VC propio por HTTP (por ejemplo, detrás de un túnel de Colab), que debería tardar menos de un minuto, y Replicate queda como respaldo.

- **`VOICE_CLONE_BACKEND`:** `seedvc`, `replicate` o `auto` (por defecto). En `auto` se usa Seed-VC si `GET /health` responde `ok` con el modelo cargado y, si falla la conversión, se cae a FreeVC en Replicate cuando hay token. Con `seedvc` explícito no hay respaldo: el error llega al usuario.
- **Conexión:** la URL y la clave se leen de archivos en cada llamada (`SEEDVC_URL_FILE` y `SEEDVC_API_KEY_FILE`; por defecto `/home/ubuntu/seedvc-colab/url.txt` y `/home/ubuntu/seedvc-colab/api_key`). URL vacía = Seed-VC apagado. La conversión es `POST {URL}/convert` con la nota y la voz de referencia y la cabecera `X-API-Key`, con plazo de 120 s.
- **`REPLICATE_API_TOKEN` solo se exige si se usa Replicate.** El mensaje de espera depende del backend: «menos de un minuto» con Seed-VC, «3–5 minutos» con Replicate.
- **Arranque bajo demanda:** si Seed-VC no está sano, el bot toca `start_request` (`SEEDVC_START_REQUEST_FILE`) para que el daemon `seedvc-ondemand.service` lo levante, muestra «🔌 Arrancando el motor de voz (~2 min)…» y consulta `state` (`SEEDVC_STATE_FILE`: `down`, `starting`, `up`, `stopping` o `cooldown`) y `/health` cada `SEEDVC_POLL_INTERVAL` s (5) hasta `SEEDVC_START_WAIT` s (150). En `auto` con token, `cooldown` o `stopping` (o `down` pasados `SEEDVC_DOWN_GRACE` s, 15) van directo a Replicate, y si se agota la espera también; el arranque sigue en segundo plano. La espera no bloquea el event loop.
- `httpx` entra en `requirements.txt`, y queda propuesto (no instalado) `deploy/multibot2-local-api.service.proposed`, un unit de la Local Bot API que lee `TELEGRAM_API_ID` / `TELEGRAM_API_HASH` de un `EnvironmentFile` para que no queden en la línea de comandos.
- Commits directos [`303475b`](https://github.com/carloostoek2/multibot2/commit/303475be3c885338db646dad3cf3cfce444408ef), [`17958c5`](https://github.com/carloostoek2/multibot2/commit/17958c5f131941e203991dc7aedd10ba5cab2a2c) (corrige la concatenación del mensaje de espera) y [`b68dd48`](https://github.com/carloostoek2/multibot2/commit/b68dd48a07c9e2ac5835b2942fa58da593c30325).

---


Las actualizaciones se procesan en paralelo y las descargas de Instagram van en fila — 2026-10-19

Una descarga larga (un mensaje con URL o un botón de descarga) bloqueaba el resto de las actualizaciones del bot.

- **Procesamiento concurrente** (`PerUserOrderedUpdateProcessor`, hasta 32 a la vez): callbacks (botones, incluidas las capturas), mensajes con URL y `/download` / `/downloads` corren en paralelo. El resto de los mensajes conserva el orden de llegada por usuario, para que las sesiones de unir, álbum y agrupar imágenes sigan funcionando.
- **Instagram de a una descarga a la vez para todo el bot:** una fila FIFO que se puede cancelar. Cada descarga la ocupa durante la espera en fila, el delay entre descargas, la descarga y la marca de terminado. Mientras espera, el usuario ve «En cola: hay otra descarga de Instagram en curso. Esperando tu turno... (puedes seguir usando el bot)».
- Cancelar funciona mientras se espera en la fila y durante el delay. Las capturas de pantalla no quedan bloqueadas por la fila.
- Commit directo [`81ddf11`](https://github.com/carloostoek2/multibot2/commit/81ddf11f67bf049cfc585ff29d17a6e3f39763c0).

---


Cortar video y audio acepta minutos:segundos — 2026-10-07

Los puntos de corte se leían con `float(message.text)`, así que para pedir el tramo de 5m28s había que calcular 328 a mano.

- Se aceptan segundos (`30`, `30.5`) o `M:SS` / `M:SS.d` (`1:24`, `2:34.5`). El bot repite los tiempos en el formato en que se escribieron.
- El parser vive en `bot/time_parser.py` (`parse_time_value` y `format_time`). Las capturas con tiempos manuales usan el mismo parser, así que también aceptan décimas de segundo.
- Commit directo [`5b3851f`](https://github.com/carloostoek2/multibot2/commit/5b3851f5d964b98883d3b7788b1b228c4adbbb39).

---


Archivos de trabajo en `TEMP_DIR` y chequeo de disco realista para lotes de imágenes; scripts de EC2 — 2026-10-02

En el host EC2, `/tmp` es un tmpfs chico (~3.8 GB) y `tempfile` de Python no lee `TEMP_DIR`, así que los archivos de trabajo caían ahí. Además, el chequeo previo de disco de álbumes y lotes reservaba por imagen `max_incoming_file_size_mb` (2000 MB en modo Local Bot API): un álbum de 5 fotos pedía 30 GB y fallaba con decenas de GB libres.

- Los directorios temporales y `check_disk_space` usan `TEMP_DIR` si está definido; si no, el directorio temporal del sistema.
- El chequeo de álbum, mejorar y ruido reserva 100 MB por imagen (`estimate_image_batch_space`, `IMAGE_BATCH_PER_FILE_MB`).
- Scripts de operación en `scripts/`: `run-local-bot-api.sh` (levanta la Local Bot API en `127.0.0.1:8081` con `TELEGRAM_API_ID` / `TELEGRAM_API_HASH` del `.env`), `ec2-cutover-start.sh` (solo después de detener el bot en Railway: habilita y arranca `multibot2-local-api` y `multibot2-bot`) y `ec2-rollback-stop.sh` (los detiene para volver a Railway).
- Commits directos [`4586162`](https://github.com/carloostoek2/multibot2/commit/458616203c73a3a4c536225ea2b8f2ba8116a612) y [`f40536e`](https://github.com/carloostoek2/multibot2/commit/f40536eb4bfb527023b67ac174df9e1cfb989df5).

---


La voz clonada llega como nota de voz, y el plazo ya no corta un clon que terminó bien — 2026-09-23

FreeVC suele tardar de 2 a 4 minutos o más. En Railway, `VOICE_CLONE_TIMEOUT=180` cancelaba el handler mientras Replicate seguía corriendo: el usuario veía el error de tiempo y el resultado nunca se enviaba.

- **Piso de 300 s:** el plazo efectivo es `max(VOICE_CLONE_TIMEOUT, 300)`, con un warning si el valor configurado es menor. El mensaje de espera dice «Esto puede tardar 3–5 minutos. No canceles.» y el de tiempo agotado sugiere una nota más corta o reintentar.
- **El envío se reintenta** si Telegram falla.
- **Ecualización y nota de voz:** el resultado pasa por un lowshelf +2 dB a 150 Hz y un highshelf −2 dB a 4 kHz (medios planos), se convierte a OGG Opus mono 48 kHz y se envía con `reply_voice`. Si la ecualización o la conversión fallan, se registra un warning y se manda el MP3 como antes.
- Commits directos [`160be17`](https://github.com/carloostoek2/multibot2/commit/160be17a173f2a12ebec9012bcc811bd04ab1390) y [`bcb66f3`](https://github.com/carloostoek2/multibot2/commit/bcb66f384fdb9cdbc95182f22600c1fc384505f5).

---


Pipeline automático para álbumes de imágenes, con interruptor en /config que sobrevive reinicios — 2026-09-30

Los álbumes de fotos tienen ahora un pipeline de un solo paso, y cada usuario decide en `/config` si corre solo al recibir el álbum. La preferencia se guarda en disco, así que sobrevive a los reinicios del bot.

- **Qué hace:** Naturalizar (**Sutil**, ruido 2) → Mejorar (**Equilibrado**) y manda solo el álbum final, sin álbumes intermedios. Aplica a álbumes de 2 a 10 fotos; no a fotos sueltas ni a videos.
- **Automático encendido:** al recibir el álbum (después del debounce) el pipeline corre directo, sin menú.
- **Automático apagado (por defecto):** sale el menú normal de álbum con un botón más, `⚡ Pipeline (Naturalizar + Mejorar)`.
- **La preferencia se guarda en disco** (`bot/user_settings.py`): `data/user_settings/{user_id}.json`, o `$USER_SETTINGS_DIR/{user_id}.json` si la variable está definida. La clave es `album_auto_pipeline` (apagada si no existe) y se escribe de forma atómica. `user_data` de PTB solo sirve de caché en memoria.
- **Railway:** montar un volumen y definir `USER_SETTINGS_DIR=/data/user_settings` para que la preferencia sobreviva a los redeploys (documentado en `.env.example`).
- Los `file_id` del álbum final quedan como resultado vigente del menú, igual que en el cambio de encadenado del 2026-09-30.
- PR [#5](https://github.com/carloostoek2/multibot2/pull/5).

---


Las acciones de imagen encadenadas trabajan sobre el último resultado — 2026-09-30

Después de una acción de imagen, «¿Quieres hacer algo más…?» → «Volver al menú» aplicaba la siguiente acción otra vez sobre la imagen **original**, no sobre el resultado. Los handlers nunca actualizaban el `file_id` del menú, y como `TempManager` borra los archivos locales, el `file_id` de Telegram es lo único que dura.

- Después de cada acción que modifica la imagen (comprimir, convertir, redimensionar, mejorar, ruido), los `file_id` de lo que se mandó pasan a ser los del menú (`image_menu_file_id(s)`). Es el mismo patrón que ya usaba el menú de video.
- Los originales se guardan una sola vez en `image_menu_original_file_ids`.
- En lotes, `_send_images_in_albums` devuelve los `file_id` del álbum en el orden de envío, y mejorar y ruido en lote los usan.
- **Fuera de alcance:** el «algo más» de audio y el encadenado de las sesiones de agrupar imágenes.
- PR [#4](https://github.com/carloostoek2/multibot2/pull/4).

---


Clonar voz pasa a voz a voz con FreeVC — 2026-09-17

El primer clonador transcribía la nota con Whisper y la volvía a decir con OpenVoice. Ahora la conversión es directa de voz a voz con FreeVC 24 kHz en Replicate, que conserva el ritmo de la nota original.

- Modelo fijado por versión: `jagilley/free-vc:e4f2ff8a1d3779a2411e119dfad7d451d5f3314a8cd7003a88f88ce4c3b18d95`, con `model_type` = `FreeVC (24kHz)`.
- La nota de Telegram (OGG) se convierte a WAV con ffmpeg antes de enviarla.
- Se quitó todo el camino de Whisper y OpenVoice.
- `VOICE_CLONE_TIMEOUT` sube de 180 a 300 s por defecto: FreeVC puede tardar unos minutos.
- `/voz_ref` y el menú de nota de voz no cambian.
- PR [#3](https://github.com/carloostoek2/multibot2/pull/3).

---


Clonar voz fallaba con 404: modelos de Replicate fijados por versión — 2026-09-17

«Clonar voz» respondía «No pude transcribir la nota de voz.». En los logs de Railway, `replicate.run("openai/whisper")` daba 404: los modelos sin versión fijada ya no se resolvían en Replicate.

- Whisper y OpenVoice quedan fijados por hash de versión, con una prueba que exige que sigan fijados.
- Este camino quedó reemplazado ese mismo día por FreeVC (PR #3).
- PR [#2](https://github.com/carloostoek2/multibot2/pull/2).

---


Las notas de voz muestran un menú, y llega la clonación de voz — 2026-09-16

Antes, cada nota de voz pasaba sola por el pipeline de podcast. Ahora el bot pregunta qué hacer con ella.

- **Menú de nota de voz:** 🎧 **Convertir y normalizar** (el mismo pipeline de antes: OGA → MP3, normalizar a −16 LUFS, bass boost 4), 🗣️ **Clonar voz** y ❌ **Cancelar**.
- **`/voz_ref`:** respondiendo a un audio o nota de voz (o adjuntándolo) se guarda la voz de referencia del usuario en `data/voice_refs/{user_id}/reference.mp3` (fuera de git). `VOICE_REFS_DIR` permite ponerla en un volumen; si no persiste, hay que repetir `/voz_ref` tras cada redeploy.
- **Clonación** con Replicate: en esta versión, Whisper para transcribir y OpenVoice v2 (`chenxwh/openvoice`, español nativo) para decir el texto con la voz de referencia. Reemplazado después por FreeVC (PR #3).
- **Configuración:** `REPLICATE_API_TOKEN` es opcional. El bot arranca sin él y «Clonar voz» responde con un error claro en español. `VOICE_CLONE_TIMEOUT` (180 s en esta versión).
- La lógica pesada vive en `bot/voice_clone.py`, fuera de `handlers.py`.
- PR [#1](https://github.com/carloostoek2/multibot2/pull/1).
