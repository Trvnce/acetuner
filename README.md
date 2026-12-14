# AceTuner

Sintonizador HDHomeRun para Plex Live TV/DVR con canales de Ace Stream e IPTV, en una sola imagen Docker ligera.

![Panel de AceTuner: estado del motor, un sintonizador emitiendo un canal P2P, canales, guía y listas](docs/captura.png)

<sub>Captura con canales de demostración.</sub>

- Plex lo ve como un HDHomeRun de red: canales, guía y grabaciones funcionan como con un sintonizador de verdad.
- Los canales salen de tus listas M3U. Las entradas de **Ace Stream** (P2P) las abre
  [aceclient](https://github.com/donmerendolo/aceclient), que va dentro de la imagen; las de **IPTV**
  (cualquier otra dirección http/https, casi siempre un `.m3u8`) las abre ffmpeg directamente.
- Las variantes de un mismo canal (varias calidades, varias listas, de los dos tipos) se agrupan en un solo
  canal de Plex con número estable. Si una no da vídeo se prueba la siguiente, y la que falla se deja para
  el final durante un rato.
- Guía XMLTV combinada a partir de las guías que anuncian las listas (`url-tvg`) y de las que añadas.
- Interfaz web en `/ui/` para ver el estado, activar canales, elegir su guía y cambiar los ajustes.

Diseño en [docs/ARQUITECTURA.md](docs/ARQUITECTURA.md).

## Cómo funciona

```
Plex ──HTTP──▶ AceTuner ──▶ aceclient (P2P de Ace Stream) ──▶ ffmpeg -c copy ──▶ MPEG-TS a Plex
                        └─▶ ffmpeg (IPTV por http/https) ──────────────────────▶ MPEG-TS a Plex
```

Al sintonizar, AceTuner ordena las variantes del canal (las vivas y las que han ido bien, primero), abre la
mejor y, si en unos segundos no hay vídeo, abre también la siguiente; gana la primera que lo da. Plex solo
recibe cabeceras cuando ya hay vídeo, así que un canal caído es un error limpio y no una pantalla en negro.

Con los canales de Ace, ffmpeg puede entregar a Plex a velocidad normal (`[remux] pace`, apagado por
defecto): una ráfaga corta para empezar y el resto al ritmo del directo. Cubre parones muy cortos del motor,
pero Plex tarda más en arrancar y los cortes largos se notan más, así que por defecto Plex recibe lo que llega.

## Instalación

La imagen es `ghcr.io/trvnce/acetuner:0.10.3`, para amd64 y arm64; no hace falta compilar nada. Docker la
descarga solo al arrancar.

1. Crea una carpeta donde vaya a vivir (por ejemplo, en tu NAS) y arráncalo desde ella de una de estas formas:
   - **Sin VPN, con `docker run`:**
     ```bash
     docker run -d --name acetuner -p 18410:5004 \
       -v "$PWD/config:/config:ro" -v "$PWD/data:/data" \
       -e TZ=Europe/Madrid --restart unless-stopped \
       ghcr.io/trvnce/acetuner:0.10.3
     ```
   - **Sin VPN, con Compose:** copia [`deploy/compose.novpn.yaml`](deploy/compose.novpn.yaml) a la carpeta y
     ```bash
     docker compose -f compose.novpn.yaml -p acetuner up -d
     ```
   - **Con VPN:** son dos contenedores, AceTuner y gluetun, así que va con Compose: ver [VPN](#vpn).
2. Abre la interfaz en `http://IP:18410/ui/` y, en **Ajustes**, añade tus listas M3U. AceTuner no trae
   ninguna lista: usa las tuyas. Lo que cambies ahí se guarda en `data/`.
3. Añádelo en Plex (ver [más abajo](#añadirlo-en-plex)).

**Opcional: `config/config.toml`.** Si prefieres dejar la configuración escrita en un fichero, copia
[`config.example.toml`](config.example.toml) a `config/config.toml`. Las listas van en `[sources.lists]`, y ahí
también se pone la contraseña del panel (ver [Seguridad](#seguridad)). Lo que está en el fichero manda sobre
lo de la interfaz. Con Compose, el puerto y la zona horaria se cambian en un `.env` (copia
[`deploy/.env.example`](deploy/.env.example)); con `docker run`, en el propio comando.

Para actualizar, cambia la versión de la imagen en el compose (o `ACETUNER_IMAGE` en `.env`) y repite el
`up -d`. Con `docker run`, borra el contenedor (`docker rm -f acetuner`) y vuelve a lanzarlo con la versión
nueva; los canales y la guía se quedan en `data/`.

Para construir la imagen tú desde este repositorio: `docker build -t ghcr.io/trvnce/acetuner:0.10.3 .`, y
luego el mismo comando de arranque, que usará la tuya.

### VPN

Con `compose.yaml`, AceTuner va dentro de la red de [gluetun](https://github.com/qdm12/gluetun), la imagen
oficial de gluetun, sin cambios: todo su tráfico sale por el túnel y, si el túnel cae, no sale nada. Plex y
el resto de tu red siguen saliendo por tu conexión. No hace falta ninguna imagen especial: solo decirle a
gluetun qué VPN usar.

1. En la carpeta de AceTuner, copia [`deploy/compose.yaml`](deploy/compose.yaml) y
   [`deploy/vpn.env.example`](deploy/vpn.env.example); renombra este a `vpn.env` y rellena una de las dos opciones:
   - **Cloudflare WARP**, gratis: un perfil WireGuard sacado con [wgcf](https://github.com/ViRb3/wgcf).
   - **Cualquier proveedor que admita gluetun** (ProtonVPN, Mullvad…): ver la
     [wiki de gluetun](https://github.com/qdm12/gluetun-wiki). Para P2P suele hacer falta un plan de pago.
2. `docker compose -p acetuner up -d`, y sigue con el paso 2 de la instalación.

`vpn.env` lleva tus claves: no lo subas a ningún sitio. gluetun necesita `NET_ADMIN` y `/dev/net/tun`; en
Synology y otros NAS cuyo gestor web no los permite, lánzalo por SSH.

El recuadro de la VPN del panel solo sabe reconocer WARP. Con otro proveedor, pon `[vpn] check_every = 0`
en `config.toml`, o dirá «Sin VPN» aunque salgas por el túnel.

### Añadirlo en Plex

Ajustes → Live TV y DVR → Configurar → «¿No ves tu dispositivo HDHomeRun?» e introduce `IP:puerto`
(por ejemplo `192.168.1.20:18410`). Como guía, elige XMLTV y pon `http://IP:puerto/xmltv.xml`.

Los números de canal no cambian nunca una vez asignados: Plex los tiene mapeados.

## Seguridad

- **No abras el puerto a internet.** Lo que usa Plex (`/discover.json`, `/lineup.json`, `/auto/v…`,
  `/xmltv.xml`) no puede llevar contraseña, porque Plex no sabe autenticarse, y la interfaz va por HTTP sin
  cifrar. Para llegar desde fuera, pon delante un proxy con TLS y su propio control de acceso.
- Sin contraseña, cualquiera de tu red puede cambiar los ajustes desde la interfaz. Con `[server] password`
  (o la variable `ACETUNER_PASSWORD`), cambiar pide entrar; mirar no, pero quien no ha entrado no ve la parte
  de las direcciones de listas y guías que puede llevar claves.
- La interfaz y su API solo responden si el navegador entra por una IP, `localhost` o un nombre sin punto.
  Un nombre con punto (`nas.casa.lan`) hay que añadirlo a `[server] allowed_hosts`.
- Las direcciones de las listas y las guías las descarga AceTuner desde su contenedor: pon solo las que
  conozcas. Las que no están en `config.toml` (las añadidas en la interfaz y las guías que anuncian las
  listas) y las direcciones IPTV de cualquier lista no pueden apuntar a la propia máquina (`127.0.0.1`,
  `localhost`) ni a enlace local (`169.254.x.x`), tampoco a través de un nombre o una redirección; la red
  de casa (`192.168.x`…) sí vale. `[server] allow_loopback = true` lo permite todo. No es una barrera
  perfecta: lo que ffmpeg siga por su cuenta al abrir una IPTV no se comprueba.

## Direcciones útiles

| Dirección | Qué es |
|---|---|
| `/ui/` | interfaz web |
| `/lineup.json`, `/discover.json`, `/device.xml` | lo que lee Plex |
| `/xmltv.xml` | la guía |
| `/playlist.m3u` | los mismos canales, para probarlos en VLC |
| `/api/status` | estado en JSON |
| `/engine/status.json` | estado de aceclient |
| `/healthz` | para el healthcheck |

## Desarrollo

Python 3.13 y [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run pytest -q
uv run ruff check . && uv run ruff format .
uv run acetuner -c dev/config.toml -d dev/data      # servidor en local
uv run acetuner explain -c dev/config.toml          # cómo se agrupan los canales, sin arrancar nada
```

Las pruebas que pasan vídeo por ffmpeg se saltan si no hay `ffmpeg` en el PATH.

## Licencia

GPL-3.0-or-later. Ver [LICENSE](LICENSE).
