# Video Note Bot

Bot de Telegram que convierte videos en notas de video circulares (video notes).

## Descripción

Este bot recibe videos de cualquier formato y los convierte automáticamente en notas de video circulares de Telegram, listas para compartir. El procesamiento es automático: solo envías un video y recibes la nota de video de vuelta.

**Características:**
- Conversión automática a formato circular
- Recorte centrado a proporción 1:1
- Redimensionamiento a 640x640 píxeles
- Límite automático de 60 segundos
- Sin audio (formato video note)

Historial de cambios: [CHANGELOG.md](CHANGELOG.md).

## Estado actual: contenedores

Producción corre en contenedores Docker con el stack
`/home/ubuntu/stacks/multibot2/` (fuente de verdad: `compose.yaml`): el bot
(`multibot2-bot`) y la API local de Telegram (`multibot2-local-api`), ambos
`healthy`, sin puertos publicados y en la red interna `multibot2_net`. Los
servicios systemd `multibot2-bot` y `multibot2-local-api` del host están
`inactive`/`disabled`; nunca ejecutes contenedor y systemd a la vez (doble
polling).

`freevc-ondemand.service` sigue activo en el host como glue de Colab; no está
containerizado y el contenedor del bot lo usa mediante el bind mount
`/home/ubuntu/freevc-colab`.

La instalación y ejecución local de este README son para **desarrollo**. Para
operación, despliegue, rollback, secretos, reglas de seguridad y el legado de
Railway, consulta [docs/CONTENEDORES.md](docs/CONTENEDORES.md).

## Requisitos

Requisitos para desarrollo local. Antes de comenzar, asegúrate de tener:

- **Python 3.9** o superior
- **ffmpeg** instalado en tu sistema
- Un **token de bot de Telegram** (obtenido de [@BotFather](https://t.me/botfather))

### Verificar requisitos

```bash
# Verificar Python
python --version  # Debe ser 3.9+

# Verificar ffmpeg
ffmpeg -version   # Debe mostrar información de ffmpeg
```

## Instalación local (desarrollo)

Sigue estos pasos para instalar el bot en tu entorno de desarrollo. En
producción no se usa este flujo: se usa la imagen construida por el stack de
Docker (ver [docs/CONTENEDORES.md](docs/CONTENEDORES.md)).

### 1. Clonar el repositorio

```bash
git clone <url-del-repositorio>
cd videonote-bot
```

### 2. Crear entorno virtual

```bash
python -m venv venv
```

### 3. Activar entorno virtual

**Linux/macOS:**
```bash
source venv/bin/activate
```

**Windows:**
```bash
venv\Scripts\activate
```

### 4. Instalar dependencias

```bash
pip install -r requirements.txt
```

## Configuración

### 1. Crear archivo de configuración

```bash
cp .env.example .env
```

### 2. Obtener token de bot

1. Abre Telegram y busca [@BotFather](https://t.me/botfather)
2. Envía el comando `/newbot`
3. Sigue las instrucciones para crear tu bot
4. Copia el token proporcionado

### 3. Configurar variables de entorno

Edita el archivo `.env` y reemplaza `your_bot_token_here` con tu token:

```bash
BOT_TOKEN=tu_token_aqui
```

### 4. Clonación de voz (opcional)

«Clonar voz» usa FreeVC 24 kHz self-hosted (Colab) y cae a Replicate si el
servidor no está disponible:

- `VOICE_CLONE_BACKEND`: `auto` (por defecto; FreeVC self-hosted si `/health`
  responde con el modelo cargado y, si no, Replicate), `freevc` (sin respaldo)
  o `replicate`.
- `REPLICATE_API_TOKEN`: solo hace falta si se usa Replicate.
- `FREEVC_URL_FILE` y `FREEVC_API_KEY_FILE`: URL base y clave del servidor
  FreeVC (por defecto `/home/ubuntu/freevc-colab/url.txt` y `api_key`). Se leen
  en cada clonación; URL vacía = FreeVC apagado.
- Arranque: `scripts/arrancar_freevc.sh` levanta la sesión T4, arranca el
  servidor y publica la URL local; `scripts/parar_freevc.sh` la detiene.
- Host en producción: `freevc-ondemand.service` sigue activo en el host (no se
  containerizó) y el contenedor del bot lee/escribe en
  `/home/ubuntu/freevc-colab` mediante bind mount rw.
- Cuenta: el clonador usa su propio llavero
  (`/home/ubuntu/freevc-colab/.colab-keyring`) y su propio `HOME`
  (`/home/ubuntu/freevc-colab/.colab-home`), independientes de ComfyUI.
  `scripts/arrancar_freevc.sh login` cambia la cuenta, `whoami` muestra la
  activa y `status` resume cuenta, sesión y salud del servidor. En esta
  máquina los atajos son `colab-freevc login|whoami|status`.
- `VOICE_REF_SECONDS` (10 s), `VOICE_ROOM_TONE_ENABLED`,
  `VOICE_ROOM_TONE_DB` (−65) y `VOICE_ROOM_TONE_COLOR` (brown) controlan el
  post-proceso: EQ de cuerpo, ruido de sala y normalización a −16 LUFS.
- `VOICE_CLONE_TIMEOUT`: plazo de la clonación; el bot nunca usa menos de 300 s.

Detalle en `CHANGELOG.md` (2026-12-02).

## Ejecución local (desarrollo)

Para iniciar el bot en desarrollo:

```bash
python run.py
```

Producción corre en Docker (`multibot2-bot` y `multibot2-local-api`). Si pruebas
con el token real en local, asegúrate de que ni el contenedor ni el systemd del
host estén haciendo polling; nunca ejecutes dos pollers a la vez.

Verás un mensaje como:
```
Starting bot...
```

El bot está funcionando cuando ves mensajes de log indicando que está escuchando mensajes.

Para detener el bot, presiona `Ctrl+C`.

## Uso

Una vez que el bot está ejecutándose:

1. **Busca tu bot en Telegram** por el nombre que le diste a @BotFather
2. **Envía `/start`** para recibir el mensaje de bienvenida
3. **Envía cualquier video** al bot (como archivo o video normal)
4. **Espera unos segundos** mientras procesa
5. **Recibe tu video note** circular listo para usar

### Ejemplo de uso

```
Usuario: /start
Bot: ¡Hola! Envíame un video y lo convertiré en una nota de video circular.
     El video debe ser de máximo 60 segundos.

Usuario: [envía video de 10 segundos]
Bot: [envía video note circular del mismo contenido]
```

## Limitaciones

- **Duración máxima:** 60 segundos (los videos más largos se truncan automáticamente)
- **Procesamiento:** Síncrono (un video a la vez)
- **Formato de salida:** MP4 sin audio
- **Resolución:** 640x640 píxeles máximo

## Solución de problemas

### Error "No pude descargar el video"

- Verifica tu conexión a internet
- Intenta con un video más pequeño
- El archivo podría estar corrupto

### Error "Hubo un problema procesando el video"

- Asegúrate de que sea un video válido
- Verifica que ffmpeg esté instalado correctamente
- Intenta con otro formato de video

### Error "El video tardó demasiado en procesarse"

- El video es muy largo o pesado
- Intenta con un video más corto
- El servidor podría estar sobrecargado

### El bot no responde

- Verifica que el token en `.env` sea correcto
- Asegúrate de que el entorno virtual esté activado
- Revisa los logs para ver errores

## Estructura del proyecto

```
videonote-bot/
├── bot/
│   ├── __init__.py
│   ├── config.py          # Configuración y variables de entorno
│   ├── error_handler.py   # Manejo centralizado de errores
│   ├── handlers.py        # Handlers de mensajes de Telegram
│   ├── main.py            # Punto de entrada principal
│   ├── temp_manager.py    # Gestión de archivos temporales
│   └── video_processor.py # Procesamiento con ffmpeg
├── .env                   # Variables de entorno (no incluir en git)
├── .env.example           # Ejemplo de variables de entorno
├── .gitignore
├── README.md              # Este archivo
├── requirements.txt       # Dependencias de Python
└── run.py                 # Script de ejecución
```

## Desarrollo

Para contribuir o modificar el bot:

1. Activa el entorno virtual
2. Instala dependencias de desarrollo (si las hay)
3. Realiza tus cambios
4. Prueba localmente antes de desplegar

La instalación/ejecución local de este documento es solo para desarrollo. El
despliegue a producción se hace con el stack de contenedores
(`/home/ubuntu/stacks/multibot2/`) mediante `deploy.sh` o autodeploy al mergear
el PR de release a `main`; revisa [docs/CONTENEDORES.md](docs/CONTENEDORES.md) antes de
tocar producción. El flujo de ramas (rama de cambio desde `dev` → PR a `dev`) está
en `/home/ubuntu/stacks/FLUJO_RAMAS.md`.

## Licencia

Este proyecto es de código abierto. Consulta el archivo LICENSE para más detalles.

---

**Nota:** Este bot está diseñado para uso personal y educativo. Asegúrate de cumplir con los términos de servicio de Telegram al usarlo.
