# AceTuner — arquitectura

Diseño inicial del 2026-12-04, a partir del código de aceclient 0.1.0, de una lista real de prueba
y de un intento anterior. Aún no hay código. Los tamaños y los plazos de Plex son estimaciones que hay que medir.

## 1. Integración con aceclient: subproceso con contrato HTTP

- AceTuner lanza y supervisa `aceclient -c /data/aceclient.toml --http 6878`, ligado a `127.0.0.1`.
  Solo usa lo documentado: la CLI, el TOML, `GET /ace/getstream?id=`, `/status.json` y `/ace/playlist/<n>.m3u`. Cero imports internos.
- AceTuner abre `getstream` con httpx en streaming y ve el código exacto (200 con el primer vídeo, 503 si está muerto,
  502 si hay error). Después pasa los bytes a ffmpeg por stdin.
- Por qué:
  - El `cfg` global y el logger raíz de aceclient no chocan con uvicorn.
  - El motor oficial de F5 sigue el mismo contrato y es otra implementación de `Engine`.
  - Si aceclient se cae, se reinicia con backoff.
  - Los contadores de bytes son propios, lo que deja preparado el cambio en caliente.
- El TOML lo genera AceTuner:
  - copia tal cual la tabla `[aceclient]` de `config.toml`;
  - fuerza `server.port`, `server.bind` y `playlists.sources.acetuner = "/data/sources/_all.m3u"`;
  - si aceclient rechaza una clave, el error se ve en `/api/status`.
- `STATE_DIRECTORY=/data/aceclient` guarda transports, infohashes y peers.
- **Índice de vivos:** AceTuner escribe su M3U combinada en `_all.m3u` y pide `/ace/playlist/acetuner.m3u`. Los ids que
  vuelven están vivos, y de paso aceclient precarga los transport files.
- **Parones:**
  - Medida propia: un hueco de más de 3 s sin bytes del motor.
  - `/status.json` (`state`, `stall.for`, `stall.cause`) solo sirve para mostrar la causa. Se consulta cada 2 s, y solo
    con sesiones abiertas.
- **Riesgo acotado:**
  - Versión fijada con hash en `uv.lock`.
  - Un test de contrato con el motor real comprueba 200/503/400 y los campos de `status.json` que se usan
    (`channels[].id`, `state`, `stall`, `viewers`).
- Descartadas:
  - `Server` en el mismo bucle: obliga a replicar `cli.main_async` y a convivir con `cfg` y el logger.
  - `Channel.open` directo: máximo acoplamiento a internos de una 0.1.0.
  - ffmpeg leyendo la URL: se pierde el 503.

## 2. Modelo de datos

`Fuente → Entrada (content id + atributos) → Canal lógico → Variantes ordenadas`.

**Agrupado.**
- Dos entradas van juntas si comparten `tvg-id` (sin distinguir mayúsculas) **o** tienen el mismo nombre normalizado.
- Sin parecido aproximado.
- Normalización:
  - mayúsculas, sin acentos, emojis ni símbolos;
  - fuera paréntesis, `OP. N`, asteriscos y `1080P|720P|FHD|HD|SD`;
  - **se conservan los números y `HDR/4K/UHD`**;
  - lo quitado se guarda como etiquetas de la variante (calidad, estrellas, opción).
- En la lista de referencia, los 93 `tvg-id` agrupan limpio.

**Identidad estable.**
- Cada canal es un registro con `uid` y `number` (GuideNumber), que se localiza por una tabla persistente de alias
  (`tvg:<id>`, `name:<normalizado>`).
- En cada refresco, un grupo es el canal cuyo alias coincide. Si no coincide ninguno, es un canal nuevo con el siguiente número libre.
- Si un grupo enlazaría dos canales existentes, no se fusionan solos: se resuelve con un `merge` manual.
- Los content ids no son parte de la identidad.
- Los números empiezan en `first_number = 1000` y no se reutilizan.
- URL en Plex: `/auto/v<number>`. Id XMLTV = `number`. Cambiar un número obliga a remapear en Plex.

**Altas y bajas.**
- Qué canales entran (0.6): `[channels] entry` = `all` / `rules` / `none`. Con `rules`, entran los que cumplen alguna
  regla de incluir (o no hay ninguna) y ninguna de excluir. Reglas: `include_groups` / `exclude_groups` de config.toml
  más las de la web (`/data/settings.json` → `rules`: grupo, nombre —también el de la guía—, lista o «tiene guía»).
  Se evalúan en cada reconstrucción, para todos los canales; el `enabled` puesto a mano manda. Plex lo ve al
  reescanear. `POST /api/rules/preview` cuenta cuántos entrarían antes de guardar.
- Canal sin variantes: sigue en el lineup (sintonizar da 503). A los 7 días se oculta solo si nadie lo tocó.
- Variante que desaparece: se mantiene 24 h como último recurso.
- Grupo del canal: el de la fuente prioritaria, saltando grupos "escaparate" (detectados solos, más `showcase_groups`), salvo sobrecarga.

**Persistencia (ficheros legibles por SMB, sin SQLite).**
- `config.toml`: ajustes; solo lo escribe el usuario; se recarga por mtime.
- `/data/channels.json`: registros, alias y sobrecargas (`number`, `enabled`, `name`, `group`, `logo`, `epg_id`,
  `variant_mode`, `merge`, `disabled_variants`; `null` = automático). Escritura atómica. Lo escriben el asignador, el
  importador de `xepg.json` y, en F4, la UI.
- `/data/state.json`: DeviceID e historial por content id.
- `/data/sources/*.m3u` y `/data/epg/*`: últimas copias buenas.

## 3. Sintonización y failover

**Orden de variantes:**
1. No desactivada por el usuario.
2. Sin veto por re-sintonización.
3. Sin enfriamiento por fallo (10 min, doblando hasta 6 h).
4. En el índice de vivos (vivo > desconocido > ausente).
5. Salud histórica en tres tramos, por proporción de tiempo parado.
6. 1080p > 720p > sin dato; UHD detrás salvo `prefer_uhd`.
7. `*` antes que `**`.
8. Orden en la fuente.

**Apertura escalonada.**
- Se abre la variante 1. Si a los `hedge_after = 4 s` no hay vídeo, se abre también la 2 (`max_parallel = 2`).
- Gana el primer 200. Un 503/502 pasa a la siguiente al instante.
- `tune_timeout = 20 s` (provisional): agotado, 503 a Plex.
- Las cabeceras a Plex se retienen hasta el primer byte.
- Se sondea si el cliente se ha ido cada 0,5 s.

**Sintonizadores.**
- `tuner_count = 2`; decidirlo antes de añadirlo a Plex.
- Cuenta canales lógicos distintos en uso.
- Lleno: 503 con `X-HDHomeRun-Error: 805 All Tuners In Use`.
- Una segunda petición al mismo canal no consume sintonizador.

**Re-sintonizar = siguiente variante (F2).**
- Condición: petición a un canal menos de `retune_window = 120 s` después de cerrar una sesión suya que dio al menos 5 s
  de vídeo, sin otro espectador activo.
- Efecto: la variante que se veía recibe un veto de 30 min. Con todas vetadas, se empieza por la de veto más antiguo.

**Puntuación (F2, versión ligera).** Por content id: última apertura buena y mala, racha de fallos, tiempo al primer
byte, segundos parados y servidos. Alimenta los criterios 3 y 5.

**Variantes como canales (`[channels] variants`, 0.6).** Los subcanales de F2 (`N` más `N.1`…`N.3`) se quitaron:
Plex trata cada `N.k` como un canal más y el lineup quedaba duplicado. Ahora es un modo, general y cambiable por
canal (`variant_mode` en channels.json, `null` = el general):
- `"backup"` (por defecto): solo `N`, con saltos entre variantes.
- `"separate"`: `N.1`…`N.k` (como mucho `variants_max`), uno por variante de ahora y sin apartadas, en orden fijo y
  sin failover; un canal sin variantes de ahora sale como `N`. `N` sigue sintonizando por si Plex lo tenía mapeado.
- En XMLTV cada `N.k` repite la programación del canal.

**A mitad de emisión.**
- Si el motor cierra o hay más de `stall_close = 30 s` sin bytes, se corta.
- El cambio en caliente (relanzar ffmpeg con `-output_ts_offset`) queda como prueba al final de F2.

## 4. ffmpeg (uno por sesión HTTP)

```
ffmpeg -hide_banner -loglevel warning -fflags +genpts+discardcorrupt
  -probesize 1000000 -analyzeduration 1000000 -f mpegts -i pipe:0
  -map 0:v:0? -map 0:a? -c copy -sn -dn
  -muxdelay 0 -muxpreload 0 -flush_packets 1 -mpegts_flags +resend_headers
  -metadata service_name=<canal> -f mpegts pipe:1
```

- Sin `-copyts`.
- Argumentos en `[remux] args`; `remux = "none"` pasa los bytes tal cual (para diagnosticar).
- `stderr` a un búfer por sesión; SIGTERM y, a los 2 s, SIGKILL.
- `tini` como PID 1.

## 5. Fuentes y EPG

- **Fuentes:**
  - `refresh_every = 1800 s` con ETag.
  - Si la descarga falla o trae 0 entradas Ace, se conserva la última buena y se reintenta a 1, 2, 5 y 15 min.
  - Al arrancar se sirve desde disco.
  - El id sale de `getstream?id=`, `content_id=` o `acestream://`.
- **Plex:** `lineup.json` se genera en cada petición. Un refresco no cambia URLs ni números; solo los canales nuevos
  requieren reescanear en Plex.
- **EPG (F3, hecha; `epg.py` + `guide.py`):**
  - Origen: `epg.sources` y luego las `url-tvg` de las listas, sin repetir. Una guía que no aporta canales se mira
    cada 7 días.
  - Descarga cada 12 h a `/data/epg/` con ETag e If-Modified-Since. La copia se guarda tal como llega (el gzip se
    detecta por los bytes). Límites: 150 MB descargados y 500 MB descomprimidos. La copia nueva solo sustituye a la
    buena si se lee entera y trae programas; si falla, se reintenta a los 15 min y a 1 h.
  - Lectura en un hilo de prioridad baja con `XMLPullParser`:
    1. primera pasada: canales;
    2. segunda pasada: solo los programas de los ids que pueden casar, dentro de la ventana (−2 h a +7 días).
    - Un canal que aparece después de los programas provoca otra pasada.
    - Los caracteres de control se quitan al leer.
  - Emparejado, por fuerza de la clave: `epg_id` manual (`"-"` = sin guía) > `tvg-id` = id de la guía >
    `tvg-id` = un nombre de la guía > nombre del canal = un nombre de la guía.
    - A igual fuerza, gana la guía que va antes.
    - Si hay varios candidatos, el que tenga más programas; los demás quedan como alternativas.
    - Sin parecido aproximado.
  - Salida:
    - `guide.xml` y `.gz`, con id = número del lineup; los subcanales repiten la guía del padre.
    - Horas en UTC, con los programas ordenados y sin solapes. Los canales sin guía llevan relleno de 6 h.
    - Las categorías de dobleM se sacan del principio de la descripción («Deportes,Fútbol | …»), y se añade su
      equivalente en inglés (Sports, Movie, News…) para que Plex clasifique.
  - Nombre y logo de la guía como capa automática (`rec["guide"]`), por debajo de los manuales:
    - el logo solo si la lista no trae;
    - el nombre solo si casó por id y es el mismo canal mejor escrito («M+ LALIGA» → «M+ LaLiga»).
  - Se reconstruye con guía nueva o cuando cambia el lineup (60 s de espera), y con `POST /api/refresh?what=epg`.
    Para depurar: `/api/channels` (campo `epg`), `/api/status` (`epg`) y `/api/epg/channels?q=`.
  - Medido en local con la lista real: 87 de 91 canales con guía (78 de dobleM, 9 de epgshare/open-epg), unos 7.600
    programas y 3,5 MB (0,56 MB en gzip), en unos 9 s.

## 6. Superficie HTTP (un puerto, 5004)

- **HDHomeRun:** `/discover.json`, `/lineup.json`, `/lineup_status.json`, `POST /lineup.post`, `/device.xml`,
  `/auto/v{number}`.
  - `BaseURL` sale de la cabecera `Host` (`server.base_url` para forzarlo).
  - DeviceID aleatorio persistido.
- **Otros:** `/xmltv.xml` (F3), `/playlist.m3u` (F1, para VLC), `/healthz`.
- **API:** `GET /api/status`, `GET /api/channels`, `PATCH /api/channels/{uid}`, `POST /api/refresh?what=sources|epg`,
  `DELETE /api/sessions/{id}`, y `/engine/status(.json)` como proxy de la página de aceclient.
- **UI (F4):** HTML estático con JS sin compilación, en `/`. Sin autenticación (LAN).
- **Descubrimiento:** IP manual, sin SSDP (el multicast no cruza gluetun).

## 7. Estructura, imagen y F1

**Módulos (`src/acetuner/`):**
- `app.py`, `settings.py`
- `engine/base.py`, `engine/aceclient.py`
- `sources.py`, `normalize.py`, `catalog.py`, `ranking.py`
- `tuner.py`, `remux.py`, `hdhr.py`, `state.py`
- `api.py` y `web/` (F4: la interfaz en `/ui/`), `epg.py` y `guide.py` (F3)
- `webconfig.py` (ajustes que se pueden cambiar desde la web) y `auth.py` (modo edición con contraseña), F4b
- Más adelante: `epg.py`, `xepg_import.py`, `api.py`, `web/index.html`
- Tests con un motor falso (un `.ts` local, 503 y parones programados).

**Dockerfile.**
- `python:3.13-alpine` en dos etapas, `uv sync --frozen`, `apk add ffmpeg tini su-exec`.
- Objetivo: menos de 200 MB.
- Si arranca como root, hace `chown /data` y baja a `PUID/PGID`.

**Compose.**
- gluetun publica `IP:18410:5004`; `FIREWALL_VPN_INPUT_PORTS=8621` si hay port forwarding.
- `acetuner` con `network_mode: service:gluetun`, volúmenes relativos `./config:/config:ro` y `./data:/data`, sin `networks:`.
- Variante sin VPN incluida.

**F1.**
- Entra: supervisor de aceclient, una M3U con última buena, catálogo con agrupado, alias y números, endpoints
  HDHomeRun, `/auto/v` con una sola variante, remux, cupo de sintonizadores, `/playlist.m3u`, `/healthz`,
  `/api/status`, Dockerfile y compose.
- Fuera: failover, índice de vivos, EPG, UI e importador.

## 8. Riesgos y pruebas antes de programar

1. **El P2P en sí:** la imagen oficial de aceclient en el NAS, un id vivo según `aceclient --check`, y verlo en VLC.
2. **gluetun en el gestor del NAS** (veta `cap_add`, y gluetun necesita `NET_ADMIN` y `/dev/net/tun`): desplegar solo gluetun y ver si valida.
3. **Cuánto espera Plex al sintonizar:** `debug.first_byte_delay` en F1, midiendo con 10, 20, 30 y 45 s.
4. **aceclient beta:** pin y test de contrato.
5. **Agrupados erróneos:** `python -m acetuner catalog --explain` y tests con un fixture de la lista.
6. **Subcanales y salto de timestamps en Plex:** pruebas acotadas al final de F2.
7. **Privacidad:** aceclient sube a otros peers; sin VPN la IP queda expuesta. `upload.max_rate` en `[aceclient]`.
