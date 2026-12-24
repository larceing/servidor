# Servidor DEV/PRO

La parte común del servidor, separada de las apps: la **entrada** de cada entorno
(`dev.<dominio>` y `pro.<dominio>`, que reparte por ruta: `/tareas/`, `/linai/`…),
la **portada** (`/`, con login y solo las apps de cada uno), **Ajustes**
(`/ajustes/`, solo IT: versiones de todas las apps en DEV y PRO, «Pasar a PRO»,
dominios propios, grupos) y lo que hay que hacer en **Keycloak** para cada app.

No sabe nada del código de ninguna app. Cada app vive en su repositorio, con su
propio despliegue, y se da de alta aquí con un **manifiesto** (`servidor.json`).

```
navegador ─► Nginx Proxy Manager ─► entrada-dev / entrada-pro (nginx, lo escribe servidor.py)
                                         ├─ /           ─► panel (portada)
                                         ├─ /ajustes/   ─► panel (Ajustes, login, salud)
                                         └─ /<ruta>/    ─► el contenedor de cada app
panel ── peticiones/ ──► agente (servidor.py agente, systemd, root)
      ◄─ estado/     ──    entrada, Keycloak, Nginx Proxy Manager, apps "servidor"
panel ──► GitHub API: lanzar el workflow de cada app, aprobar lo que espera para PRO
```

- `servidor.py`: el programa del servidor (Python 3, sin dependencias). Corre como
  servicio (`servidor-agente`) y como orden (`servidor estado`, `servidor soltar dev`…).
- `panel/`: la portada y Ajustes (FastAPI). El propio servidor construye su imagen.
- `pruebas/` y `panel/tests/`: pruebas; GitHub las pasa en cada cambio.

## Instalar (una vez)

En el servidor, como root:

```bash
curl -fsSL https://raw.githubusercontent.com/larceing/servidor/main/servidor.py | python3 - instalar dev
```

Baja este repositorio a `/opt/apps/servidor/codigo`, saca la configuración de la
instalación que ya hubiera (dominios, Keycloak, red del proxy, el token de GitHub y
las apps del Ajustes de antes), crea el cliente `servidor` en Keycloak, arranca el
panel, toma la entrada de DEV y deja el servicio que lo mantiene. Para PRO:
`servidor tomar pro`. Marcha atrás: `servidor soltar dev` (vuelve la entrada de antes).

Después no hace falta la terminal: cada cambio que llega a `main` con las pruebas en
verde se instala solo (el agente lo mira cada minuto; si el panel nuevo no arranca,
se queda con el de antes y lo apunta en `historial.log`).

## Dar de alta una app: `servidor.json`

En la raíz de su repositorio. Ajustes → *Añadir una aplicación* → `usuario/repo`.

```json
{
  "nombre": "Gestor de Tareas",
  "ruta": "tareas",
  "grupo": "Tareas",
  "contenedor": "tareas-{entorno}",
  "puerto": 8000,
  "prefijo": "conservar",
  "version": "version/",
  "despliegue": {
    "workflow": "despliegue.yml",
    "rama": "main",
    "campo_entorno": "entorno",
    "campo_version": "version",
    "anterior": true
  }
}
```

| Campo | Qué es | Por defecto |
|---|---|---|
| `nombre` | lo que se ve en la portada | la ruta |
| `ruta` | `/ruta/` en DEV y PRO | (obligatorio) |
| `grupo` | grupo de Keycloak sin `/DEV/` ni `/PRO/`: la ven `/DEV/<grupo>` en DEV y `/PRO/<grupo>` en PRO, y sus subgrupos. Se crean solos, con `/Admin` | solo IT |
| `contenedor` | nombre del contenedor en la red del proxy (`{entorno}` = dev o pro) | `{ruta}-{entorno}` |
| `puerto` | donde escucha | 8000 |
| `prefijo` | `quitar`: la app recibe `/...`; `conservar`: recibe `/ruta/...`. En los dos casos llega `X-Forwarded-Prefix: /ruta` | `quitar` |
| `entrada` | `servidor`: la ruta la pone el servidor; `propia`: la app escribe aún su `.conf` (transición) | `servidor` |
| `version` | camino (dentro de su ruta) que responde 200 con `{"version": "..."}` | `version/` |
| `estandar` | `aviso`: si la app no cumple el [estándar](docs/ESTANDAR.md) se despliega igual y la tarjeta lo dice; `bloqueo`: no se queda, vuelve la versión de antes | `aviso` |
| `icono` | fichero de la app (dentro de su ruta, sin pedir sesión) que sale en su tarjeta de la portada, p. ej. `img/logo.png`. Sin él, la inicial | — |
| `despliegue.workflow` | su workflow con `workflow_dispatch` y dos campos: entorno (dev/pro) y versión | — |
| `despliegue.anterior` | su workflow entiende la versión `anterior` (volver atrás) | `false` |
| `despliegue.tipo` | `workflow`, `servidor` (el servidor la despliega desde `imagen`) o `ninguno` | `workflow` |
| `despliegue.imagen` | (tipo `servidor`) imagen sin versión, p. ej. `ghcr.io/usuario/app` | — |
| `keycloak.cliente` | su cliente de Keycloak, p. ej. `{ruta}-{entorno}`: se crea si falta y su secret queda en `/opt/apps/servidor/secretos/<cliente>.env` | (tipo `servidor`: `{ruta}-{entorno}`) |
| `dentro` | la ruta de su app principal (ver abajo): va en `/<principal>/<ruta>/`. También se elige al añadirla | — |
| `login` | su propia página de login: `{"titulo", "lema", "color", "logo"}` (todo opcional; `logo` es un fichero de la app que se sirve sin sesión, como `icono`). El servidor genera el tema `app-<id>-<entorno>` sobre la plantilla común y se lo pone a su cliente. Ver «Login propio y app de móvil» | la plantilla común |
| `movil` | su app de móvil o tablet: `{"esquema": "brokkrcitas"}`. Crea el cliente público `<cliente>-movil` (PKCE, sin secret) que vuelve a `<esquema>://` en PRO y a `<esquema>-dev://` en DEV | — |
| `buscadores` | `false`: su dominio propio en PRO manda `X-Robots-Tag: noindex, nofollow` (apps con login). La entrada de DEV y PRO, el dominio de una app principal y cualquier dominio que cuelgue del propio servidor (el de PRO sin `pro.`, o `DOMINIO_INTERNO` en `servidor.env`) no se indexan nunca. El agente pone además la cabecera en los hosts de Nginx Proxy Manager de ese dominio (Keycloak, n8n, demos) y el tema de login de Keycloak lleva `<meta name="robots" content="noindex,nofollow">` | `true` |

Varias apps en un repositorio: `{"apps": [ {...}, {...} ]}`.

### Lo que el servidor espera de una app

- Que su contenedor esté en la red del proxy con el nombre de `contenedor`.
- Que responda su `version` (para el punto verde, la versión de cada entorno y «Pasar a PRO»).
- Que construya sus direcciones con `X-Forwarded-Prefix` y el `Host` de la petición: así
  vale igual en `pro.<dominio>/ruta/` que en un dominio propio.
- Su login: Keycloak, grupo `<ENTORNO>/<grupo>` para entrar, `IT` administra todo.

### Login propio y app de móvil

Todas las apps siguen entrando con el mismo Keycloak (realm `general`): la misma persona
y la misma contraseña para todas, y si ya ha entrado en una, en las demás entra sin verlo.
Lo que cambia es la **cara** del login:

- Con `login` en el manifiesto, el agente escribe `/opt/apps/servidor/temas/app-<id>-<ent>/`
  (hereda de `arcedatalab` y solo añade `css/app.css`: título, lema, color y logo), lo copia
  a Keycloak y se lo pone a su cliente de ese entorno. Si el tema falla, se ve la plantilla
  común. Se rehace al dar de alta la app, al cambiar su grupo y al arrancar el agente.
  Keycloak guarda en caché los temas: un tema **nuevo** se ve al momento; un cambio en uno
  que ya existía puede necesitar reiniciar Keycloak.
- Con `movil`, el cliente `<cliente>-movil` es público (la APK no guarda secretos), con
  código y PKCE `S256`, sin contraseña directa, con los grupos en el token y el permiso
  opcional `offline_access` para que la tablet siga dentro sin red. La APK abre el login en
  el navegador del móvil (en Expo, `expo-auth-session`), la persona entra y el navegador
  la devuelve a `<esquema>://...` ya con la sesión. En DEV el esquema es `<esquema>-dev`,
  para poder tener las dos APK instaladas.
- El registro libre en Keycloak sigue cerrado: las cuentas las crea IT o llegan por
  invitación desde la propia app.

### Apps principales (varias apps juntas, p. ej. las de un cliente)

Ajustes → **Nueva app principal** (p. ej. `spsil`, «SPSIL»). Es una portada que agrupa
subapps; no se despliega. Cada subapp se añade como cualquier app eligiendo **Dentro de**,
y se despliega por su cuenta, por DEV y PRO como todas:

| | DEV | PRO | PRO en su dominio |
|---|---|---|---|
| Portada de la principal | `dev…/spsil/` | `pro…/spsil/` | `spsil.dominio/` |
| Una subapp | `dev…/spsil/tareas/` | `pro…/spsil/tareas/` | `spsil.dominio/tareas/` |
| La ven | `/DEV/SPSIL/Tareas` | `/PRO/SPSIL/Tareas` | `/PRO/SPSIL/Tareas` |

Los grupos son iguales en todo el servidor (`/<ENTORNO>/<Principal>/<Grupo>`, con `/Admin`).
Su contenedor por defecto es `<principal>-<ruta>-<entorno>`; si en un entorno ya existe con
otro nombre, se dice al añadirla (*Si ya existe con otro nombre*). Cuando PRO va a su
dominio, `pro…/spsil/…` lleva allí, la portada de ese dominio tiene su propio cliente de
Keycloak (`servidor-<principal>`, con el tema que se le ponga) y su logo, y se pueden
redirigir rutas viejas (`stock>/paginas/`; a otro dominio sin camino, p. ej. `auth>https://users.midominio.com`, se lleva el camino entero).

La portada es la misma página para todos (`panel/panel/plantillas/portada.html`), la nuestra
y la de cada principal. De una a otra solo cambian datos: nombre, logo, color de la marca y
color de la cabecera, que se ponen en Ajustes. No se hacen plantillas por cliente.

### Sustituir una instalación anterior sin tocar las apps que la llaman

Si otras apps ya llaman a una instalación anterior por su nombre de red (p. ej. Odin a
`http://tareas-dev:8000`), la app nueva puede tomar ese nombre en un entorno: al releerla
en *Añadir* → *Si ya existe con otro nombre* → *También responde en DEV/PRO como*
(«ninguno» lo quita; vacío deja lo que hubiera). Solo en apps que despliega el servidor.
Al desplegar, si otro contenedor todavía tiene ese nombre, no despliega: dos contenedores
con el mismo nombre se repartirían las llamadas. Así que primero se le cambia el nombre a la
anterior y después se despliega la nueva. Volver atrás: «ninguno», desplegar y devolver su
nombre a la anterior. Las llaves que ya usaban las otras apps se heredan en la app nueva
(ver `docs/NUEVA_APP.md`), así que nadie tiene que crear otra conexión.

### Cambiar la dirección de una app sin romper nada

La `ruta` del manifiesto es la identidad de la app: de ella salen su contenedor, sus datos y su
cliente de Keycloak. Si se cambia, el servidor da de alta otra app, vacía. Para que solo cambie
la dirección que se ve, se relee la app en *Añadir* → *Entrar por otra dirección*, por separado
en DEV y en PRO («ninguno» vuelve a su ruta; vacío deja lo que hubiera). Entonces:

- Se entra por `/<nueva>/`, y Keycloak admite también esa dirección.
- Las páginas de `/<ruta>/` llevan a la nueva, con lo que hubiera detrás.
- `/<ruta>/api/` sigue contestando sin redirigir: muchos programas no siguen una redirección al
  mandar datos.
- Por dentro no cambia nada: `http://<ruta>-<entorno>:<puerto>` es la misma.

`APP_URL_PUBLICA` y `APP_RUTA_BASE` toman la dirección nueva en el siguiente despliegue. Solo en
apps sueltas con `entrada: servidor`.

### Su base de datos, en una red privada

Todas las apps comparten la red del proxy. Una base que esté también ahí la puede intentar abrir cualquiera
de ellas. Si la base tiene su propia red (la de su `docker-compose.yml`), se mete la app en esa red y se saca
la base de la compartida, en este orden:

1. `servidor red ID ENT RED` (por ejemplo `servidor red inventario dev inventario-bd_default`). Rehace el
   contenedor con la misma versión y, si no responde, lo deja como estaba. Se guarda en
   `apps/<id>/<ENT>/.env` (`RED_PRIVADA`) y se conserva en cada despliegue.
2. Se quita la red del proxy de la base, en su `docker-compose.yml`.

Para volver atrás, al revés: la base otra vez en la red del proxy y `servidor red ID ENT quitar`.

### Pasar a PRO

Ajustes → **Pasar a PRO**: pone en PRO la versión que DEV dice tener. Con `workflow`,
lanza su workflow con `entorno=pro` y esa versión, y si GitHub pide aprobación (entorno
`pro` con revisores) la aprueba sola. Con `servidor`, la despliega el agente, con
comprobación de salud y vuelta a la anterior si no responde.

### Desplegar sin el navegador (API)

Ajustes → **Acceso por API** crea una clave (por defecto solo DEV) para que un
programa, p. ej. Claude, haga lo mismo que «Poner» y vea cómo va:
`POST /ajustes/api/v1/apps/<id>/desplegar`. Todo queda apuntado en Ajustes. Ver
[docs/API.md](docs/API.md).

### PRO en su dominio

Ajustes → la app (o la principal) → *Más* → **Poner en su dominio** (solo PRO). El
servidor, por orden:

1. **DNS**: con el token de Cloudflare guardado (Ajustes → *Cloudflare*, permiso
   «Zone → DNS → Edit»), crea el registro `A` hacia el servidor sin proxy (nube gris).
   Si ya hay uno que va a otro sitio, no lo toca y lo dice. Sin token, el registro lo
   pones tú.
2. **Entrada de PRO**: sirve ese dominio.
3. **Nginx Proxy Manager**: el host con su certificado hacia la entrada de PRO. Si el
   dominio ya iba a otro sitio (p. ej. un portal de antes), lo apunta para poder volver,
   y copia de allí el logo, `/marca/` y `/js/`.
4. **Keycloak**: añade la dirección a los clientes de la app (y de sus subapps).

**⟳ Sincronizar** repite todo eso y arregla lo que falte; cada 10 minutos el servidor
mira solo si el DNS, el proxy, el certificado y la respuesta siguen bien, y Ajustes lo
enseña. **Quitar su dominio** lo devuelve a donde iba antes (el DNS no se toca). La app
tiene que aceptar esa dirección (ver *Lo que el servidor espera de una app*).

## «Seguir conectado» en el login

En Ajustes, «Seguir conectado» pone cuántos días (1 a 90, por defecto 30) dura la sesión de Keycloak de quien marca esa casilla al entrar. Lo aplica el agente en el realm (`rememberMe`, `ssoSessionIdleTimeoutRememberMe` y `ssoSessionMaxLifespanRememberMe`). Vale para todas las apps, en DEV y en PRO, porque comparten realm. Sin esto, Keycloak usa la sesión normal y pide la contraseña cada día. La cookie de Ajustes dura 12 horas sin uso, pero al caducar vuelve a entrar sola mientras la sesión de Keycloak siga viva.

## Solo IT: otros servicios detrás del login

Para un host de Nginx Proxy Manager del dominio del servidor que no es una app del
sistema (p. ej. el editor de n8n): Ajustes → *Solo IT* → dominio y rutas abiertas.

- El agente añade al `advanced_config` del host un bloque entre `# solo-it: inicio` y
  `# solo-it: fin`: `auth_request` al panel (`/ajustes/solo-it/comprobar`: 204 si es de IT,
  401 si no ha entrado, que lleva a `/ajustes/entrar` en el propio host, 403 si no es de IT).
- Las rutas abiertas (p. ej. `webhook form api/v1 mcp-server healthz media`) no lo piden.
  Si una es una ubicación propia del host (como `/media/`), se le pone `auth_request off`.
- Añade `https://<host>/ajustes/*` como vuelta del cliente `KEYCLOAK_CLIENTE` y apunta el host
  en `solo-it.json` (lo lee el panel desde `catalogo.json`).
- Si NPM no acepta la config, vuelve a la de antes. «Quitarlo» deja el host como estaba.

## Límite de peticiones, escaneos y registros

- **Límite por IP** (`LIMITES_EN` en `servidor.env`; por defecto solo `dev`; `dev pro` para
  los dos, `no` para ninguno): la entrada admite 30 peticiones por segundo y ráfagas de
  300, y en las rutas de entrar (`/login`, `/auth`, `/entrar`…) 2 por segundo y ráfagas de
  40. Quien se pasa recibe un 429. El agente lo aplica solo al cambiar `servidor.env`. No
  cubre los hosts que Nginx Proxy Manager manda directos a su contenedor (Keycloak, n8n).
- **Bloqueo de escaneos**: `servidor escaneos poner` instala fail2ban y corta (puertos 80 y
  443) la IP que pida 3 veces en 10 minutos cosas como `/.env`, `/.git` o `/wp-login.php`:
  1 hora, y más si repite, hasta 1 semana. **Vale para DEV y PRO a la vez**, porque el proxy
  es el mismo; por eso no se pone solo. No toca el SSH. `IPS_PERMITIDAS` (IP o redes) no se
  bloquean nunca; las privadas, tampoco. `LOGS_PROXY` es la carpeta de registros del proxy
  (por defecto `/opt/apps/proxy/data/logs`). Para soltar una IP:
  `fail2ban-client set servidor-escaneos unbanip <IP>`. Tras añadir un dominio nuevo,
  `servidor escaneos poner` otra vez para que lea también su registro. Marcha atrás:
  `servidor escaneos quitar`.
- **Siempre por HTTPS**: al arrancar, el agente deja todos los hosts de Nginx Proxy Manager con
  certificado de forma que `http://` lleve a `https://`, y les pone HSTS (sustituye al que mande
  la app). `HSTS_SEGUNDOS` en `servidor.env`: por
  defecto 604800 (una semana). Los navegadores lo recuerdan ese tiempo aunque se quite; `0`
  les dice que lo olviden. Tras cambiarlo, `systemctl restart servidor-agente`.
- **Registros**: los contenedores que crea el servidor guardan como mucho 50 MB cada uno
  (5 ficheros de 10 MB) desde la próxima vez que se creen. Los accesos los guarda Nginx
  Proxy Manager, con la IP de cada visitante, 4 semanas.

## Copias cifradas de cada noche

De las apps que despliega el servidor (tipo `servidor`), app por app y entorno por entorno. La app
se para unos segundos para que su base de datos quede entera, se copia su `/datos` y se arranca.
La copia se cifra con [age](https://age-encryption.org) según se hace, en
`/opt/apps/servidor/copias/<id>/<ENT>/`, solo para root.

- **La clave que las abre no está en el servidor.** Se crea fuera con `age-keygen` (1.4 o
  posterior: solo valen claves que resisten a un ordenador cuántico) y se guarda en un
  gestor de contraseñas; en `servidor.env` va solo la pública, `COPIAS_CLAVE_PUBLICA=age1pq1…`. Si se
  pierde la privada, las copias no se abren.
- **Las claves de la app no van dentro** (variables con `CLAVE`, `SECRET`, `TOKEN`…): la copia lleva
  solo sus nombres. Las que cifran datos hay que guardarlas aparte **antes** de fiarse de la copia.
- `servidor copias poner ID ENT` / `quitar ID ENT` / `estado` / `hacer ID ENT` (una ahora).
- El servidor instala él mismo `age` en `bin/`, una versión fija y comprobada (`AGE_VERSION`).
- `COPIAS_HORA` (por defecto `03:30`, hora del servidor) y `COPIAS_DIAS` (14; las 3 últimas no se
  borran nunca). Un intento por noche; Ajustes enseña la fecha de la última buena y si falló.
- **Fuera del servidor**: `servidor copias destino` pregunta el acceso a un almacén compatible con S3
  (dirección, bucket y clave), lo prueba y lo guarda en `.copias.env`. Cada copia sale al terminar;
  si falla, se reintenta con la siguiente y Ajustes lo avisa. El servidor **no borra nada allí**: en
  el almacén se pone un bloqueo de borrado y una regla que quite las viejas. En Cloudflare R2: bucket
  con jurisdicción UE (no se puede cambiar luego), clave «Object Read & Write» solo de ese bucket y
  la dirección S3 que acaba en `.eu.r2.cloudflarestorage.com`.

Restaurar: `servidor copias abrir FICHERO CLAVE CARPETA` deja `copia.json` (versión, manifiesto y
variables) y `_data` (lo de `/datos`). Con la app parada, se cambia el contenido de su volumen
`<id con guiones>-<ent>_datos` por el de `_data`, se ponen en `app.env` las claves que faltan y se
arranca **la misma versión** que dice `copia.json`. Al acabar se borran la carpeta y la clave.

## El mapa del servidor

Pestaña **Mapa** de la portada: servidor, dominios, portales, apps, dockers, bases de datos, copias y flujos de n8n,
con lo que usa cada uno, filtros, tabla, latidos y un simulacro de averías («¿Y si falla?»). Sale en la
portada de DEV y en la de PRO (`MAPA_EN` en `panel/panel/app.py`), **solo a IT**, y enseña los dos entornos.

- **Quién lo ve.** Solo en la dirección del propio entorno, nunca en la de un cliente. La sesión de 12 horas no
  basta: cada 15 minutos se pregunta a Keycloak si esa persona sigue siendo de IT, y si no, el mapa se quita de la
  pantalla. Si Keycloak no contesta, vale lo último que dijo, como mucho una hora. Al actualizar el panel hay
  que volver a entrar (sin contraseña si la sesión de Keycloak sigue abierta).
- **Cómo viaja y se guarda.** Hasta el servidor va por HTTPS; por dentro, por la red de Docker. `estado/mapa.json` solo lo leen root
  y el panel, y `estado/mapa_historia.json` solo root. La portada no puede mandar datos a otras webs (`connect-src`).
- **Excepciones al estándar.** Va en la portada, que no es una app: sin React ni MUI, y solo en español.
- Lo hace `mapa.py` en un hilo del agente, una vez por minuto. **Solo mira**: no cambia nada. No hay que
  dar de alta nada: sale del registro, de Docker y de los hosts de Nginx Proxy Manager.
- Mira la salud de cada contenedor (si no tiene, si contesta en su puerto), cada dominio como un
  visitante (DNS, certificado, respuesta), la memoria, el disco y las copias. Un dominio que apunta a un
  nombre de red que comparten **varios contenedores** es un fallo aunque conteste: abriría una app al azar.
- «Bien» es que se ha comprobado (su propia comprobación, o una visita de verdad por su dominio). Si solo
  se sabe que su puerto abre, sale «Solo contesta»; si no se sabe nada, «Sin vigilar». Si el agente deja de mandar latidos más de 5
  minutos, todo pasa a «Sin vigilar».
- «Quién usa a quién» sale del nombre de host que hay en la configuración de cada contenedor. Solo se guarda
  ese nombre: ninguna variable ni clave llega a `estado/mapa.json`.
- Historia en `estado/mapa_historia.json`: la última hora latido a latido, 24 horas y 30 días en porcentaje,
  y los últimos 40 cambios. Un latido por minuto no ve una caída de segundos, y si se cae el servidor
  entero el mapa tampoco se ve: para eso hace falta un vigilante fuera.
- También busca las bases que van dentro de las apps (SQLite y Postgres: motor, nombre y tamaño, nunca su
  contenido) y los servicios de fuera que salen en la configuración. Un servicio que solo esté en el código no sale.
- La copia general del servidor, si la hay: `COPIA_GENERAL` (por defecto `/opt/copias/datos`), con una carpeta
  `AAAA-MM-DD` por noche y `ULTIMA_COPIA_OK`, que su script reescribe solo cuando no ha fallado nada.
- **Lo que corre solo** (planta «Automático»): los flujos activos de cada n8n que use Postgres y los temporizadores
  de systemd de `/etc/systemd/system`. De cada flujo se ve cuándo corrió, sus fallos de 7 días y sus últimas 60
  ejecuciones; no se cuentan las de prueba. «Fallo» es que falló la última vez; «Aviso», que falló en las últimas
  24 horas y luego fue bien. Un flujo puede acabar bien y no haber hecho su trabajo: eso no se ve aquí.
  Se lee con una consulta de solo lectura en su base (`docker exec ... psql`), y nunca lo que hay dentro de un flujo
  ni de una ejecución. Las tareas de cron no salen, salvo la copia general.
- **Apagado a propósito:** `MAPA_APAGADAS=nombre-1,nombre-2` en `servidor.env`, con los nombres de los contenedores
  (sin reiniciar nada). Mientras estén parados salen «Apagada», ellos y sus dominios, que dejan de visitarse; no cuentan
  como fallo ni en los porcentajes. Si vuelven a arrancar, se vigilan como siempre.
- `MAPA=no` en `servidor.env` (y reiniciar `servidor-agente`) lo apaga.
- El dibujo 3D usa three.js 0.170.0 (licencia MIT), copiado en `panel/panel/mapa/three/`: no se pide nada a otras webs.

## Configuración: `/opt/apps/servidor/servidor.env`

La escribe `instalar`. `DOMINIO_DEV`, `DOMINIO_PRO`, `KEYCLOAK_ISSUER`,
`KEYCLOAK_CLIENTE`/`KEYCLOAK_SECRETO` (cliente de la portada), `GRUPO_IT`, `RED_PROXY`,
`ENTORNOS_GESTIONADOS`, `AJUSTES_EN` (dónde está Ajustes: PRO), `LEGADO` (la entrada de
antes, cuyas rutas se siguen copiando hasta que cada app tenga su manifiesto),
`PANEL_CLAVE`, `LIMITES_EN`, `MAPA`, `MAPA_APAGADAS`, `COPIA_GENERAL`, `HSTS_SEGUNDOS`, `IPS_PERMITIDAS`, `LOGS_PROXY`, `COPIAS_CLAVE_PUBLICA`, `COPIAS_HORA` y `COPIAS_DIAS` (opcionales, ver arriba), `SERVIDOR_IP` (opcional: la IP para el DNS; si no, la de `DOMINIO_PRO`).
Opcional: `KEYCLOAK_ADMIN_CLIENTE`/`KEYCLOAK_ADMIN_SECRETO`, una cuenta de servicio del realm
`master` con el rol `admin` para que el servidor gestione Keycloak (grupos, clientes y el tema del
login) sin el usuario admin, que puede llevar 2FA. Sin ellas usa `KC_BOOTSTRAP_ADMIN_*` del contenedor.
Aparte, solo para root: `.npm.env` (acceso a Nginx Proxy Manager) y `.cloudflare.env`
(token de Cloudflare) y `.copias.env` (almacén de las copias). Ningún dominio, servidor ni persona va en este repositorio.

## Pruebas

```bash
pip install -r panel/requirements.txt
python -c "import servidor, pathlib; servidor.instalar_age(pathlib.Path('/tmp/age'), ('age', 'age-keygen'))"   # para las pruebas de las copias
AGE_PRUEBAS=/tmp/age python -m unittest discover -s pruebas -v
(cd panel && python -m unittest discover -s tests -v)
```
