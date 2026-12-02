# EditorIA · Granja de clips

Una forma de producir muchos videos cortos y largos cada día **sin pagar APIs de generación**: las personas del equipo
prestan su computadora y su propia suscripción, y esta aplicación reparte el trabajo, lo revisa y lo organiza.

> Está construida sobre MoneyPrinterTurbo (el generador de videos original, que sigue dentro del proyecto).
> Este documento explica la parte nueva: la **granja de clips**.

**Cómo leer este documento**

- **Parte 1 · Para todos** (secciones 1 a 3): qué es, cómo se usa y qué necesita cada persona. No hace falta saber programar.
- **Parte 2 · Para el equipo técnico** (secciones 4 a 11): arquitectura, instalación, comandos, configuración y despliegue.

Si no eres técnico, puedes parar al final de la sección 3 sin perderte nada.

---

# Parte 1 · Para todos

## 1. Qué es y para qué sirve

Imagina una **fábrica de videos** con tres piezas:

| Pieza | Qué hace | Quién la usa |
|---|---|---|
| **La pantalla del administrador** | Ahí se escriben las ideas, se eligen los personajes, se ve todo lo que ocurre, se aprueba y se publica. Está protegida con contraseña. | Quien administra |
| **El hub** (el "centro") | Es el repartidor. Guarda la lista de trabajos, decide quién hace cuál, recibe los videos terminados y los revisa. Está encendido todo el día en un servidor propio (hoy administrado con Easypanel), así que **no depende de que el computador de nadie esté prendido**. | Nadie lo toca: trabaja solo |
| **Los trabajadores** | Personas del equipo que prestan su computadora. En ella corre un **agente** (por ejemplo Antigravity, que usa Gemini). El agente toma un trabajo, hace el video con **la suscripción de esa persona** y lo devuelve. | Cada persona invitada |

La idea clave: **la aplicación no genera los videos, los generan los agentes de las personas con sus propias cuentas.**
La aplicación solo organiza, vigila y entrega. Por eso no consume créditos de ninguna API de pago para esa parte.

Lo que esto permite:

- Producir muchos videos al día repartiéndolos entre varias personas.
- Ver en una sola pantalla quién hace qué, qué está listo y qué está atascado.
- Pedir cambios a un video ya entregado (rehacer el video o solo la miniatura).
- Aprobar cada video antes de publicarlo. **Nada se publica solo.**

> **Términos que aparecen en este documento**
> - **Agente:** un programa de inteligencia artificial que usa herramientas por ti. Aquí, Antigravity con Gemini.
> - **MCP:** una forma estándar de que un agente use las herramientas de otro programa. Es el "idioma" con que el agente habla con el hub.
> - **Servidor:** una computadora que está siempre encendida en internet (aquí, la que aloja el hub y la pantalla).
> - **Invitación:** un enlace de un solo uso con el que una persona conecta su computadora. No lleva contraseñas.
> - **Episodio:** un video completo. **Toma:** un solo clip dentro de una historia.

## 2. Cómo se usa en el día a día

### Quien administra

La **pantalla del administrador** es el centro de control de todo: desde ella se dan las ideas, se invita a las personas, se ve la cola,
se revisa lo que llega, se aprueba y se publica. No hay otro lugar para hacerlo.

1. **Entra** a la dirección de la granja (la de tu servidor) y escribe la contraseña de administrador.
2. **Invita a las personas.** En la sección **Granja de clips**, escribe el nombre de la persona y pulsa **Invitar**.
   Aparece un enlace que sirve **una sola vez** y caduca en 48 horas. Se lo mandas por un canal privado.
3. **Da la idea.** En la misma sección **Granja de clips**, en el bloque **Episodios completos en sus computadoras**, escribe
   las ideas (una por línea) y pulsa **Mandar episodios a la granja**. Indica el tono y lo que quieres en las indicaciones libres,
   la duración y los personajes. También puedes adjuntar un video de referencia, música o una miniatura de ejemplo, poner
   enlaces para imitar un estilo, o dejar que el agente elija la música. Cada persona toma un episodio cuando está libre.
   *(Las secciones **Nuevo episodio** y **Cola de producción** son el otro camino de la app, que dibuja y anima con servicios de pago:
   no usan a los trabajadores de la granja.)*
4. **Mira la cola.** Verás cuántos trabajos esperan, cuáles se están haciendo, cuáles están listos y cuáles necesitan
   a una persona.
5. **Revisa lo que llega.** Cuando un video se entrega, lo ves en la pantalla. Puedes pedir cambios, abrirlo en el
   **editor manual** (cortar, reordenar, cambiar música o subtítulos) o **aprobarlo**.
6. **Publica.** Solo un video aprobado se puede publicar, y es un clic por video, eligiendo la red social.

### Quien presta su computadora (trabajador)

1. **Abre el enlace** de invitación que le mandaron y pulsa **Conectar mi computadora**.
2. **Copia la configuración** que aparece y la pega en los ajustes de MCP de su agente (en Antigravity,
   el archivo `mcp_config.json`). Reinicia el agente.
3. **Le escribe al agente una sola vez** el texto que la misma página le da, algo como: *"toma una toma de la granja,
   hazla con mi suscripción, súbela y pide la siguiente"*.
4. **Deja trabajar al agente.** Este toma un trabajo, genera el video en su navegador con la cuenta de esa persona,
   lo envía y pide el siguiente, hasta que no quede nada.

### Qué pasa cuando algo se atasca

- Si el agente se topa con una **verificación, un captcha, un inicio de sesión o un límite de su cuenta**, **se detiene
  y avisa**. Nunca intenta saltarse la protección ni usa cuentas que no sean de esa persona.
- El trabajo pasa a **"Necesita a una persona"**. Cuando se resuelve el bloqueo, el administrador pulsa **Reanudar**.
- Si un video sale mal (otras caras, sin voz, idioma equivocado), el agente lo reporta y el trabajo se repite.
- Si un agente se queda callado mucho tiempo, su trabajo vuelve a la cola para que otro lo tome. Tras 3 intentos fallidos
  se marca como fallido.
- El administrador puede recibir **avisos en el celular** (Telegram, ntfy, Discord o Slack) cuando algo necesita atención.

### Seguridad, en simple

- **Nadie comparte contraseñas.** Cada persona recibe su propia llave a través de su invitación.
- El administrador puede **quitar el acceso a una persona al instante**, sin afectar a las demás.
- Se puede fijar **cuántos trabajos al día** hace cada persona y **pausarla** cuando haga falta.
- Los enlaces de descarga y subida de cada trabajo sirven **solo para ese trabajo y esa persona**, durante 2 horas.
- La pantalla del administrador no muestra nada hasta que se escribe la contraseña correcta, y bloquea los intentos
  repetidos.

## 3. Qué necesita cada persona

### El administrador

- Una **contraseña de administrador** (se define al montar el servidor).
- Acceso al **servidor** donde está instalada la granja.
- **Opcionales**, según lo que use:
  - Cuenta del **servicio de publicación** (Upload-Post), para publicar en redes. Sin ella puede aprobar y descargar, pero no publicar desde la app.
  - Cuenta de **Higgsfield** y claves de modelos de lenguaje, solo si usa las funciones de personajes, imágenes o historias
    que dibujan con esos servicios de pago. La granja de clips no los necesita.

### Cada trabajador

- Una **computadora** con internet y un **navegador** donde tenga abierta **su propia cuenta** de la herramienta de video que usa
  (por ejemplo su suscripción de Google/Gemini).
- Un **agente compatible con MCP**, como **Antigravity**.
- **Python** instalado es recomendable: sirve para subir videos grandes por partes y reanudar si se corta la conexión.
  Sin Python existe un método alternativo, solo para archivos pequeños.
- **No necesita** contraseña de la app, instalar la aplicación ni abrir puertos en su red.

> **Pendiente de confirmar:** qué herramienta de video concreta debe usar cada persona (por ejemplo, Flow de Google) y si
> hace falta alguna cuenta adicional como Higgsfield. El código solo dice "la herramienta de video de tu suscripción".

---

# Parte 2 · Para el equipo técnico

> **Dónde corre hoy:** el hub y la pantalla de administración corren en **un servidor propio (VPS) administrado con Easypanel**,
> en **un solo contenedor** construido con `Dockerfile.server`, con dominio propio, HTTPS (Let's Encrypt) y un volumen en `/data`.
> **Esa es la ruta principal y la única probada** (secciones 6 y 10). Railway está soportado en la configuración pero **no se ha probado**,
> y el modo en un computador personal es solo una alternativa para desarrollo.

## 4. Arquitectura

El **hub y el servidor MCP son el mismo proceso** (`app.farm_hub`): el hub levanta un servidor HTTP que atiende el protocolo MCP en `/mcp`
y las rutas de archivos y de invitación.

**La pantalla de administración** (Streamlit, protegida con contraseña) es el punto de control principal de todo el sistema, no un
extra: ahí el administrador **da las ideas, invita y pausa personas, ve la cola, revisa lo entregado, pide cambios, aprueba y publica**.
Lee y escribe los mismos archivos que el hub. Las demás piezas (hub y agentes) trabajan para ella.

```
                         INTERNET (HTTPS: lo termina Traefik, el proxy de Easypanel)
                                           │
                                           ▼
                  ┌──────────────────────────────────────────────────┐
                  │  CONTENEDOR ÚNICO (Dockerfile.server)            │
                  │                                                  │
                  │   nginx  (puerto público PORT, por defecto 8080) │
                  │     ├─ /mcp, /join/*, /farm/*  ─▶ hub  127.0.0.1:8765
                  │     └─ todo lo demás           ─▶ pantalla Streamlit 127.0.0.1:8501
                  │                                  (con contraseña)│
                  │                                                  │
                  │   hub (python -m app.farm_hub)                   │
                  │     ├─ servidor MCP + rutas de archivos          │
                  │     ├─ vigilante de trabajos (reasigna si un agente se calla)
                  │     ├─ limpieza de disco y avisos al administrador
                  │     └─ latido en library/farm/hub.json           │
                  │                                                  │
                  │   volumen /data  (config.toml + storage/)        │
                  └──────────────────────────────────────────────────┘
                                           ▲
                                           │ HTTPS saliente (el trabajador siempre conecta HACIA el hub)
                       ┌───────────────────┴───────────────────┐
                       │  Computadora del trabajador            │
                       │   Antigravity (Gemini)  ──MCP──▶ hub   │
                       │   navegador con su suscripción de video│
                       │   send.py / curl: sube el video        │
                       └────────────────────────────────────────┘
```

**Flujo de un episodio**

1. El administrador crea un trabajo de tipo `episode` en la pantalla, sección **Granja de clips** (idea, notas, personajes, adjuntos).
2. El agente llama a `farm_claim_job` y recibe el encargo completo: instrucciones del guionista, fotos de referencia,
   enlaces de descarga firmados y el comando de subida.
3. El agente hace todo el video en la computadora del trabajador (guion, clips, voces, música, subtítulos, edición, miniatura)
   y lo sube con `send.py` (por partes, reanudable).
4. El hub comprueba que el archivo sea un video de al menos 3 segundos y **marca avisos** si difiere de lo pedido
   (duración, forma, sonido, lado corto mínimo de 1080 px por defecto). **Los avisos no rechazan el video.**
5. El agente llama a `farm_finish_episode` con título, resumen y créditos. El canal recuerda el resumen para que los episodios
   siguientes continúen la historia.
6. El administrador **aprueba** y después **publica** (un clic por episodio) mediante el servicio Upload-Post.

Existe también el trabajo de tipo `shot`: una toma suelta de una historia (con el texto del personaje y las fotos de referencia).
Se crea con **Crear trabajos** (sección **Granja de clips**) a partir de una historia escrita en **Historias**, y el agente devuelve un clip (`clip.mp4`).

## 5. Requisitos

- **Python 3.11 o superior** (el proyecto declara `>=3.11`; la imagen de Docker usa 3.11).
- **Dependencias:** `requirements.txt` (con `requirements-security.txt` como sobreescrituras de versión).
- **ffmpeg** disponible en el sistema. La aplicación lo busca en este orden: variable `IMAGEIO_FFMPEG_EXE`,
  el `PATH` del sistema y el binario incluido en `imageio-ffmpeg`.
- **git** (se instala en la imagen de Docker).
- **nginx y gettext-base** solo para el contenedor de servidor (ya incluidos en `Dockerfile.server`).
- **Docker** y un volumen persistente para el despliegue en servidor.

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

## 6. Cómo correr el hub y la pantalla

### En el servidor (la ruta principal: así corre hoy)

Así corre el hub que está en uso: en un servidor propio, administrado con Easypanel, dentro de un contenedor
(ver la sección 10 para los pasos en Easypanel). Estos son los comandos equivalentes con Docker a secas:

```bash
docker build -f Dockerfile.server -t farm .
docker run -p 8080:8080 \
  -e PORT=8080 \
  -e MPT_ADMIN_PASSWORD=<la-contraseña> \
  -e MPT_PUBLIC_URL=https://<tu-dominio> \
  -v farm-data:/data \
  farm
```

El comando del contenedor es `bash docker/start.sh`, que en orden:

1. ejecuta `python -m app.server_boot` (aplica las variables de entorno a la configuración de la granja y limpia restos de la
   ejecución anterior; **se niega a arrancar** si `MPT_REQUIRE_PASSWORD=1` y no hay contraseña);
2. arranca el hub (`python -m app.farm_hub`), la pantalla (`streamlit run ./webui/Main.py` en `127.0.0.1:8501`) y nginx;
3. **si cualquiera de los tres se detiene, el contenedor termina** para que el host lo reinicie (una granja a medias es peor
   que una reiniciada).

### En un computador propio (alternativa, para desarrollo y pruebas)

Sirve para probar o desarrollar en Windows. **No es la forma de producción**: ahí el hub depende de que ese computador esté prendido.

```powershell
# Un clic: arranca el hub en su propio proceso y abre la pantalla
.\Granja.cmd
```

O por separado:

```powershell
$env:PYTHONPATH = (Get-Location).Path
python -m app.farm_hub                  # el hub (servidor MCP incluido), escucha en 127.0.0.1:8765
.\webui.bat                             # la pantalla (Streamlit, puerto 8501 por defecto)
```

En macOS o Linux la pantalla se arranca con `./webui.sh`.

Detalles útiles:

- El hub corre una sola vez: si ya hay uno, el segundo lo detecta y se cierra.
- En este modo el hub **escucha solo en `127.0.0.1`**, así que otras computadoras no lo alcanzan sin una dirección pública.
  La app todavía admite abrir un **túnel de Cloudflare** (`cloudflared`) o usar una dirección propia, configurable desde la pantalla.
  **En el modo servidor el túnel está desactivado** y no se usa.
- En Windows el hub puede arrancar al iniciar sesión (tarea programada `MoneyPrinterFarm`), configurable desde la pantalla.

### Comprobación rápida (sin llave)

```bash
curl https://<tu-dominio>/farm/health            # {"ok":true}
curl -X POST https://<tu-dominio>/mcp            # 401: exige llave personal
curl https://<tu-dominio>/join/inexistente       # 404
```

## 7. Registrar el servidor MCP en Antigravity

**Camino normal:** la persona abre su enlace de invitación (`https://<tu-dominio>/join/<código>`), pulsa el botón y copia el
bloque de configuración que la página genera con **su propia llave**. Ese enlace se puede abrir una sola vez.

**Entrada de configuración** (en el `mcp_config.json` de Antigravity):

```json
{
  "mcpServers": {
    "moneyprinter-farm": {
      "serverUrl": "https://<tu-dominio>/mcp",
      "headers": { "Authorization": "Bearer <llave-personal>" }
    }
  }
}
```

**Transporte:** MCP sobre **HTTP**. Cada mensaje JSON-RPC se envía con `POST /mcp` y el servidor responde en la misma
petición. No hay canal de servidor a cliente: `GET /mcp` devuelve `405`. Versiones del protocolo aceptadas:
`2025-06-18`, `2025-03-26` y `2024-11-05`. Sin la cabecera `Authorization: Bearer ...` válida se responde `401`.

Las llaves son personales y **revocables**; el hub guarda solo sus hashes, no las llaves.

## 8. Herramientas MCP

El servidor se identifica como `moneyprinter-farm` y expone **cinco** herramientas:

| Herramienta | Qué hace |
|---|---|
| `farm_claim_job` | Toma el siguiente trabajo. Devuelve qué hacer y exactamente cómo devolver el resultado, o avisa que no hay nada en espera (o por qué esa persona no puede tomar ahora: pausada, ya tiene uno en curso o llegó a su tope diario). |
| `farm_heartbeat` | Avisa que sigue trabajando en un trabajo para que no se reasigne. Se llama cada unos 5 minutos. |
| `farm_report` | Informa que no pudo entregar. Parámetro `outcome`: `needs_human` (hace falta una persona: verificación, login o límite), `bad_result` (salió mal, repetir la toma) o `cannot_do` (no se puede hacer). |
| `farm_finish_episode` | Después de subir el video de un episodio: título, resumen de dos o tres frases y créditos de música o efectos si los eligió el agente. |
| `farm_status` | Cuántos trabajos esperan, se están haciendo, están listos o necesitan a una persona. |

**Rutas HTTP que no son MCP** (las usan los comandos que el trabajo entrega al agente):

| Ruta | Para qué |
|---|---|
| `GET /farm/health` | Estado del hub (sin autenticación). |
| `GET /join/{código}` · `POST /join/{código}` | Página de invitación y canje. Solo el botón canjea: una vista previa del enlace en un chat no la gasta. |
| `GET /farm/asset/{trabajo}/{persona}/{n}` | Descarga de fotos de referencia. |
| `GET /farm/file/{trabajo}/{n}` | Descarga de archivos adjuntos (video de referencia, música...). |
| `GET /farm/result/{trabajo}/{clip\|thumbnail}` | Versión anterior, para pedidos de cambios. |
| `GET /farm/tool/send.py` | El script de subida (solo biblioteca estándar, sin secretos). |
| `POST /farm/upload/{trabajo}` y `GET /farm/upload/{trabajo}/status` | Subida (por partes y reanudable) y consulta de lo recibido. |

Todas, salvo `health` y la página de invitación, exigen la llave del trabajador o un **enlace firmado** de ese trabajo y esa persona.

**Reglas del reparto**

- Estados de un trabajo: `queued` (en espera), `claimed` (haciéndose), `done` (listo), `human` (necesita a una persona) y `failed` (falló).
- Un agente que no da señales pierde el trabajo: a los **15 minutos** en tomas y a las **2 horas** en episodios. Máximo **3 intentos**.
- Los enlaces firmados caducan a los **120 minutos**. Las invitaciones, a las **48 horas**.
- Límites por persona (configurables en la pantalla): trabajos al día, trabajos simultáneos (1 a 5) y pausa.
- Tamaños: un clip suelto hasta 400 MB; un episodio hasta 8 GB, subido por partes de hasta 64 MB (el script usa 48 MB por defecto,
  ajustable con `FARM_PART_MB`).

## 9. Variables de entorno y `config.toml`

No se usa archivo `.env`. La configuración sale de **variables de entorno** y de **`config.toml`**
(la ruta se puede cambiar con `MPT_CONFIG_FILE`; si no existe se copia de `config.example.toml`).
**Ninguna variable de servicios de pago es necesaria para arrancar la granja.**

### Servidor y despliegue

| Variable | Para qué |
|---|---|
| `PORT` | Puerto público único del contenedor. Por defecto `8080`. |
| `MPT_ADMIN_PASSWORD` | Contraseña de la pantalla de administración. |
| `MPT_REQUIRE_PASSWORD` | Con valor `1`, un servidor sin contraseña **no arranca** (ya viene en `Dockerfile.server`). |
| `MPT_SERVER` | Con valor `1`, la pantalla sabe que un servidor supervisa el hub y no ofrece apagarlo ni encenderlo (ya viene en `Dockerfile.server`). |
| `MPT_PUBLIC_URL` | Dirección pública que usan los trabajadores, con `https://`. Sin ella los enlaces de invitación no sirven. |
| `RAILWAY_PUBLIC_DOMAIN` | La define Railway; se usa como dirección pública si no hay `MPT_PUBLIC_URL`. |
| `MPT_NOTIFY_URL` | Webhook de avisos (ntfy.sh, Discord, Slack o uno genérico). |
| `MPT_TELEGRAM_TOKEN` y `MPT_TELEGRAM_CHAT` | Avisos por Telegram. Hacen falta las dos. |
| `MPT_HOME` | Carpeta donde viven `config.toml` y `storage/`. En el contenedor es `/data`. |
| `MPT_CONFIG_FILE` | Ruta alternativa para `config.toml`. |
| `MPT_LIBRARY_DIR` | Mueve la biblioteca (canales, personajes, historias, datos de la granja). Útil para pruebas. |
| `MPT_WORKSPACE_DIR`, `MPT_VISUAL_MODEL_DIR` | Carpetas de trabajo y de modelos visuales. |
| `IMAGEIO_FFMPEG_EXE` | Ruta explícita de ffmpeg. |
| `CORS_ALLOWED_ORIGINS` | Orígenes permitidos de la API REST original. |
| `FARM_PART_MB` | Lado del trabajador: tamaño de cada parte que sube `send.py`. |

### Claves de servicios de terceros (opcionales)

Se pueden poner como variable de entorno o en `config.toml`, solo si se usa ese proveedor. Si una clave está guardada en la
configuración, esa gana sobre la variable en el caso de Higgsfield.

`HF_API_KEY_ID` y `HF_API_KEY_SECRET` (Higgsfield) · `ELEVENLABS_API_KEY` · `FISH_API_KEY` · `MINIMAX_API_KEY` ·
`METASO_MINIMAX_API_KEY` · `MUAPI_API_KEY` · `OFOX_API_KEY` · `SONILO_API_KEY` · `INFISTAR_VIDEO_API_KEY` ·
`JALAPENO_VIDEO_API_KEY` · `VOLCENGINE_ARK_API_KEY`

### `config.toml` (sección `[app]`, nombres de claves)

| Clave | Para qué |
|---|---|
| `farm_min_short_side` | Lado corto mínimo, en píxeles, de un episodio entregado antes de marcarlo con aviso (por defecto `1080`; `0` = sin límite). No aparece en `config.example.toml`: se añade a mano si se quiere cambiar. |
| `upload_post_enabled`, `upload_post_api_key`, `upload_post_username` | Cuenta del servicio de publicación. |
| `upload_post_platforms`, `upload_post_auto_upload`, `upload_post_youtube_privacy_status`, `upload_post_youtube_made_for_kids` | Dónde y cómo se publica. |
| `llm_provider` y las claves de cada proveedor (`openai_api_key`, `gemini_api_key`...) | Solo para las funciones que escriben con un modelo de lenguaje desde la app. |

Otras secciones de `config.toml`: `[diagnostics]`, `[whisper]`, `[proxy]`, `[azure]`, `[siliconflow]`, `[minimax_tts]`,
`[elevenlabs]`, `[chatterbox]`, `[kokoro]`, `[fish_audio]`, `[voxcpm]` y `[ui]`. Consulta `config.example.toml` para todo el detalle.

### Ajustes propios de la granja

Se guardan en `library/farm/settings.json` (dentro del volumen), no en `config.toml`, para que el hub los lea con o sin la pantalla:
`public_url`, `tunnel`, `tunnel_token`, `port`, `signing_key`, `notify_url`, `notify_telegram_token`, `notify_telegram_chat`,
`notify_on_done`, `keep_previous_days`, `keep_parts_days` y `delete_published_days`. En modo servidor, `server_boot` fija
`tunnel=none` y `port=8765` en cada arranque.

> **Seguridad de secretos:** en Windows los secretos se cifran con DPAPI. **En Linux se guardan tal cual** en el volumen:
> protege ese volumen con permisos y copias de seguridad privadas.

## 10. Despliegue en producción

Se usa **una sola imagen** (`Dockerfile.server`) con **un solo puerto público**. HTTPS y el dominio los pone la plataforma.

**Qué hace el `Dockerfile.server`**

- Parte de `python:3.11-slim-trixie` tomada del espejo público de Amazon **fijada por digest** (evita el límite de descargas
  anónimas de Docker Hub y falla si le sirven otra imagen).
- Instala `git`, `ffmpeg`, `nginx` y `gettext-base`, y las dependencias con `uv`.
- Define `MPT_HOME=/data`, `MPT_REQUIRE_PASSWORD=1` y `MPT_SERVER=1`.
- Expone el puerto `8080` y trae un `HEALTHCHECK` sobre `/farm/health`.

### Easypanel (ruta principal: la que está en uso y probada)

1. Crear un servicio **App** desde el repositorio de GitHub y elegir **Dockerfile** con la ruta `Dockerfile.server`.
2. En **Environment**, definir `MPT_ADMIN_PASSWORD` y `MPT_PUBLIC_URL` (con `https://`). Opcionalmente las de avisos.
3. En **Storage / Mounts**, crear un **volumen** montado en `/data`. Sin él se pierden configuración, personas, personajes y videos al redesplegar.
4. En **Domains**, agregar el dominio con **HTTPS** activado y destino `http` puerto **`8080`**. Resolvedor de certificados: `letsencrypt`.
5. Apuntar el DNS del dominio a la IP del servidor con un registro `A`. Si usas Cloudflare, déjalo en **solo DNS** (nube gris) hasta que se emita el certificado.
6. Pulsar **Deploy**.

Notas aprendidas:

- Si el certificado no se emite tras corregir el DNS, **reiniciar Traefik** hace que reintente.
- Easypanel puede mostrar las variables de entorno en el **log de build**. Si compartes ese log, cambia la contraseña.
- Detrás de un proxy, la pantalla necesita **websockets**. El nginx del contenedor ya reenvía `Host` y las cabeceras de websocket
  al nivel del servidor; un bloque `location` con sus propias cabeceras haría que se pierdan (hay una prueba que lo vigila).

### Railway (opcional, no probado)

El repositorio incluye `railway.json` (constructor Dockerfile con `Dockerfile.server`, comprobación de salud en `/farm/health` y
reinicio siempre). La configuración está lista, pero **no se ha probado el despliegue en Railway** (pendiente de confirmar).

- Variables: las mismas de la sección 9 (`MPT_ADMIN_PASSWORD` como mínimo). Railway define `RAILWAY_PUBLIC_DOMAIN`, que se usa como dirección pública.
- Volumen: crear un volumen y montarlo en `/data`.

## 11. Pruebas y mantenimiento

```powershell
$env:PYTHONUTF8 = "1"
python -m pytest test/services -q
```

- **Cola y datos:** todo vive en el volumen, así que un reinicio no pierde trabajos. Al arrancar, `server_boot` borra el latido del
  contenedor anterior para que el hub nuevo no crea que ya hay otro corriendo.
- **Limpieza de disco:** cada 30 minutos el hub borra lo que solo estorba: subidas que nunca terminaron (`keep_parts_days`) y la
  versión anterior a la última de un episodio (`keep_previous_days`). Opcionalmente borra los ya publicados tras N días
  (`delete_published_days`, desactivado por defecto). El hub avisa al administrador cuando queda poco espacio (menos de 5 GB).
- **Herramientas heredadas de MoneyPrinterTurbo:** la API REST (`python main.py`, puerto `8080` en `config.toml`) y el editor visual
  siguen en el proyecto; no forman parte de la granja y en el contenedor de servidor no se arrancan.

### Pendiente de confirmar

- Qué herramienta de video exacta usa cada trabajador y si necesita cuentas adicionales (por ejemplo Higgsfield).
- Los comandos de descarga que el hub entrega al agente usan `curl.exe`, el nombre en Windows. En macOS o Linux habría que usar `curl`:
  no está probado.
- Despliegue en Railway (la configuración existe, no se ha probado).
- Prueba de punta a punta con un agente real (Antigravity en otra computadora): la conexión, la toma de un trabajo y la subida.
- Calidad de voz y parecido de los personajes en los videos que generan los agentes.
