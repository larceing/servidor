# -*- coding: utf-8 -*-
"""El mapa del servidor: que hay, como se conecta y si va bien, cada minuto.

Lo arranca el agente (servidor.py) en un hilo aparte y SOLO MIRA: no cambia nada
en Docker, ni en Nginx Proxy Manager, ni en ninguna app. Escribe:
  estado/mapa.json            piezas, conexiones y el estado de cada una (lo lee el panel)
  estado/mapa_historia.json   los latidos guardados y los ultimos cambios

De donde sale cada cosa:
  apps, portales y copias     del registro (servidor.json de cada app)
  dockers                     de `docker inspect`
  dominios                    de los hosts de Nginx Proxy Manager
  «esta usa aquella»          del nombre de host que hay en su configuracion. Solo se guarda
                              el nombre del otro contenedor: nunca una variable ni una clave.
  flujos de n8n               de su base de datos, con una consulta de solo lectura: nombre, cuando
                              corrio y si fallo. Nunca lo que hay dentro de un flujo o de una ejecucion.
  tareas del servidor         de los temporizadores de systemd que ha puesto alguien (no los del sistema)

Los estados: viva (se ha comprobado), abre (contesta en su puerto y nada mas), aviso, caida
y sinvig (en marcha, pero no se sabe). Lo que no se ha podido mirar es sinvig, nunca viva.
Y apagada: parada a proposito, dicho en MAPA_APAGADAS (servidor.env)."""
from __future__ import annotations

import datetime as _dt
import http.client
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CADA = 60                  # segundos entre latidos
CADA_DOMINIOS = 600        # cada cuanto se vuelve a leer la lista de Nginx Proxy Manager
LATIDOS = 60               # ultimos latidos que se guardan de cada pieza (uno por letra)
HORAS, DIAS = 24, 30       # y los totales por hora y por dia
CAMBIOS = 40
CADA_BASES = 3600          # cada cuanto se buscan las bases que van dentro de las apps
LETRA = {"viva": "v", "abre": "p", "aviso": "a", "caida": "c", "sinvig": "s", "apagada": "o"}
PEOR = {"viva": 0, "abre": 1, "sinvig": 2, "aviso": 3, "caida": 4}
APAGADA = ("apagada", "Apagada a propósito")

BASES = re.compile(r"(?:^|/)(postgres|postgis|mariadb|mysql|mongo|redis|valkey|mssql)[^/]*\Z", re.I)
EN_URL = re.compile(r"://(?:[^@/\s]*@)?([A-Za-z0-9][A-Za-z0-9_.-]*)")
VARIABLE_HOST = re.compile(r"(?:HOST|HOSTNAME|SERVER|SERVIDOR)\Z", re.I)
NOMBRE_HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}(?::\d{1,5})?\Z")

# Un servicio de fuera del que solo se ve su clave (el nombre de la variable, nunca su valor)
POR_CLAVE = {"RESEND_API_KEY": "api.resend.com", "OPENAI_API_KEY": "api.openai.com", "ANTHROPIC_API_KEY": "api.anthropic.com"}

# Los flujos activos de n8n. Solo cuentan las ejecuciones que no son de prueba (manual) ni estan borradas:
# las que n8n no guarda se quedan en «running» y borradas hasta su limpieza, y no estan colgadas. De esas
# solo queda la fecha, en workflow_statistics.
FLUJOS_SQL = """
with e as (select "workflowId" w, status, "startedAt" t, row_number() over (partition by "workflowId" order by id desc) n
             from execution_entity where "deletedAt" is null and mode <> 'manual' and status in ('success', 'error', 'crashed')),
     r as (select w, max(t) filter (where status = 'success') bien, max(t) filter (where status <> 'success') mal,
                  count(*) filter (where status <> 'success' and t > now() - interval '1 day') f1,
                  count(*) filter (where status <> 'success' and t > now() - interval '7 days') f7,
                  count(*) filter (where t > now() - interval '1 day') n1,
                  string_agg(case status when 'success' then 'v' else 'c' end, '' order by n desc) filter (where n <= 60) tira
             from e group by w),
     s as (select "workflowId" w, max("latestEvent") filter (where name = 'production_success') bien,
                  max("latestEvent") filter (where name = 'production_error') mal
             from workflow_statistics group by 1)
select coalesce(json_agg(json_build_object('id', f.id, 'nombre', f.name, 'f1', coalesce(r.f1, 0), 'f7', coalesce(r.f7, 0),
         'n1', coalesce(r.n1, 0), 'tira', coalesce(r.tira, ''),
         'bien', extract(epoch from greatest(r.bien, s.bien)), 'mal', extract(epoch from greatest(r.mal, s.mal))) order by f.name), '[]')
  from workflow_entity f left join r on r.w = f.id left join s on s.w = f.id
 where f.active and not f."isArchived"
"""
TEMPORIZADORES = "/etc/systemd/system"   # los del sistema estan en /usr/lib

PLANTAS = [{"id": "net", "nombre": "Internet"}, {"id": "pro", "nombre": "PRO", "reparto": "apps"},
           {"id": "dev", "nombre": "DEV", "reparto": "apps"}, {"id": "auto", "nombre": "Automático"}, {"id": "base", "nombre": "Base común"},
           {"id": "bd", "nombre": "Datos"}]
TIPOS = [{"id": i, "nombre": n, "uno": u} for i, n, u in (
    ("servidor", "Servidor", "Servidor"), ("portal", "Portales", "Portal"), ("dominio", "Dominios y DNS", "Dominio"),
    ("app", "Apps", "App"), ("docker", "Dockers", "Docker"), ("bd", "Bases de datos", "Base de datos"),
    ("tarea", "Flujos y tareas", "Tarea"),
    ("copia", "Copias", "Copia"), ("fuera", "Servicios de fuera", "Servicio de fuera"))]


# ── mirar ────────────────────────────────────────────────────────────────────

def contenedores(run, de_imagen: dict, apagadas=()) -> list[dict]:
    """Lo que hace falta de cada contenedor. Las variables se usan aqui para ver con quien
    habla y no salen de esta funcion. de_imagen: {imagen: sus variables} (se rellena y se guarda en
    memoria), para no contar lo que ya trae la imagen y no ha puesto nadie. apagadas: nombres que se
    quieren ver aunque esten parados y no tengan que arrancar solos."""
    ids = run(["docker", "ps", "-aq", "--no-trunc"], timeout=30).split()
    if not ids:
        return []
    salida = []
    # 0 y 1: si uno desaparece entre medias, inspect da 1 pero lista los demas
    todos = json.loads(run(["docker", "inspect", *ids], ok=(0, 1), timeout=60) or "[]")
    nuevas = sorted({x.get("Image") or "" for x in todos} - set(de_imagen) - {""})
    if nuevas:
        for i in json.loads(run(["docker", "image", "inspect", *nuevas], ok=(0, 1), timeout=60) or "[]"):
            de_imagen[i["Id"]] = set((i.get("Config") or {}).get("Env") or [])
    for x in todos:
        conf, estado, host = x.get("Config") or {}, x.get("State") or {}, x.get("HostConfig") or {}
        nombre = x["Name"].lstrip("/")
        politica = (host.get("RestartPolicy") or {}).get("Name") or "no"
        if estado.get("Status") in ("exited", "created", "dead") and politica in ("no", "on-failure") and nombre not in apagadas:
            continue   # una tarea que ya termino
        redes, ip = {}, ""
        for red, r in ((x.get("NetworkSettings") or {}).get("Networks") or {}).items():
            redes[red] = {nombre, *(r.get("Aliases") or [])}
            ip = ip or r.get("IPAddress") or ""
        puertos = sorted(int(p.split("/")[0]) for p in (conf.get("ExposedPorts") or {}) if p.endswith("/tcp"))
        salida.append({"id": x["Id"], "nombre": nombre, "imagen": conf.get("Image") or "", "redes": redes, "ip": ip,
                       "puertos": puertos, "estado": estado.get("Status") or "", "reinicios": x.get("RestartCount") or 0,
                       "salud": (estado.get("Health") or {}).get("Status") or "", "desde": estado.get("StartedAt") or "",
                       "tope": round((host.get("Memory") or 0) / 1048576), "habla_con": hosts_de([v for v in conf.get("Env") or [] if v not in de_imagen.get(x.get("Image"), ())]),
                       "n8n": n8n_de(conf.get("Env") or []),
                       "carpetas": [m["Source"] for m in x.get("Mounts") or [] if m.get("Type") in ("volume", "bind") and m.get("Source")]})
    return salida


def hosts_de(variables: list) -> list[str]:
    """Los nombres de host de su configuracion (de una URL o de una variable ...HOST)."""
    vistos = set()
    for v in variables:
        k, _, valor = v.partition("=")
        if valor and k in POR_CLAVE:
            vistos.add(POR_CLAVE[k])
        vistos.update(EN_URL.findall(valor))
        if VARIABLE_HOST.search(k) and NOMBRE_HOST.match(valor):
            vistos.add(valor.split(":")[0])
    return sorted(vistos)


def n8n_de(variables: list) -> dict:
    """Donde guarda sus datos un n8n con Postgres: host, usuario, base y esquema. Nunca la contraseña."""
    v = dict(x.split("=", 1) for x in variables if x.startswith("DB_POSTGRESDB_") and "=" in x)
    d = {"host": v.get("DB_POSTGRESDB_HOST", ""), "usuario": v.get("DB_POSTGRESDB_USER") or "postgres",
         "base": v.get("DB_POSTGRESDB_DATABASE") or "n8n", "esquema": v.get("DB_POSTGRESDB_SCHEMA") or "public"}
    return d if NOMBRE_HOST.match(d["host"]) and all(re.fullmatch(r"[A-Za-z0-9_]{1,63}", d[k]) for k in ("usuario", "base", "esquema")) else {}


def flujos_n8n(run, base: str, donde: dict) -> list[dict]:
    """Los flujos activos y como les ha ido. Se pregunta desde dentro del contenedor de su base, sin contraseña."""
    opciones = f"-c default_transaction_read_only=on -c statement_timeout=5000 -c search_path={donde['esquema']}"
    return json.loads(run(["docker", "exec", "-e", f"PGOPTIONS={opciones}", base, "psql", "-X", "-U", donde["usuario"],
                           "-d", donde["base"], "-At", "-v", "ON_ERROR_STOP=1", "-c", FLUJOS_SQL], timeout=20))


def temporizadores(run, carpeta: str) -> list[dict]:
    """Los de systemd que ha puesto alguien en este servidor, y como acabo su ultima vez."""
    def ver(unidad: str, *props: str) -> dict:
        salida = run(["systemctl", "show", unidad, *(f"--property={p}" for p in props)], timeout=20)
        return dict(x.split("=", 1) for x in salida.splitlines() if "=" in x)
    lista, ultimas = [], None
    for f in sorted(Path(carpeta).glob("*.timer")):
        if f.is_symlink() or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]*\.timer", f.name):
            continue
        if ultimas is None:   # en microsegundos; `show` da esa fecha en texto, tambien con --timestamp=unix
            todos = json.loads(run(["systemctl", "list-timers", "--all", "--output=json", "--no-pager"], timeout=20) or "[]")
            ultimas = {x.get("unit"): int(x.get("last") or 0) // 1_000_000 for x in todos}
        t = ver(f.name, "ActiveState", "Unit")
        s = ver(t.get("Unit") or f.name[:-6] + ".service", "Result", "Description")
        lista.append({"nombre": f.name[:-6], "activo": t.get("ActiveState") == "active", "bien": s.get("Result") == "success",
                      "desc": s.get("Description") or "", "ultima": ultimas.get(f.name, 0)})
    return lista


def quien_es(nombre: str, conts: list, redes=None) -> list[dict]:
    """Los contenedores que responden a ese nombre (en esas redes). Mas de uno es un problema:
    Docker reparte las visitas entre todos."""
    return [c for c in conts if any(nombre in n for r, n in c["redes"].items() if redes is None or r in redes)]


def memoria(cid: str) -> int | None:
    """MB que usa un contenedor, como `docker stats` pero leyendo un fichero (cgroup v2)."""
    d = Path("/sys/fs/cgroup/system.slice") / f"docker-{cid}.scope"
    try:
        usa = int((d / "memory.current").read_text())
        cache = re.search(r"^inactive_file (\d+)$", (d / "memory.stat").read_text(), re.M)
        return round(max(0, usa - (int(cache[1]) if cache else 0)) / 1048576)
    except (OSError, ValueError):
        return None


def bases_dentro(carpetas: list) -> list[dict]:
    """Las bases de datos que una app lleva en sus propios datos (SQLite o Postgres): motor, nombre y MB.
    Solo mira nombres, tamaños y la firma del fichero. No sigue enlaces y tiene un tope de ficheros."""
    vistas, quedan = [], 5000

    def pesa(d: str) -> int:
        total, n = 0, 0
        for raiz, _, fs in os.walk(d):
            for f in fs:
                n += 1
                try:
                    total += os.lstat(os.path.join(raiz, f)).st_size
                except OSError:
                    pass
            if n > 20000:
                break
        return total

    for base in carpetas:
        pila = [(base, 0)] if os.path.isdir(base) and os.path.dirname(base) != "/" else []
        while pila and quedan > 0:
            d, hondo = pila.pop()
            try:
                hijos = sorted(os.scandir(d), key=lambda e: e.name)
            except OSError:
                continue
            quedan -= len(hijos)
            if any(e.name == "PG_VERSION" for e in hijos):
                vistas.append({"motor": "Postgres", "nombre": "", "mb": pesa(d) / 1e6})
                continue
            for e in hijos:
                if e.is_dir(follow_symlinks=False) and hondo < 5:
                    pila.append((e.path, hondo + 1))
                elif e.name.endswith((".db", ".sqlite", ".sqlite3")) and e.is_file(follow_symlinks=False):
                    try:
                        with open(e.path, "rb") as f:
                            if f.read(15) == b"SQLite format 3":
                                # lo ultimo que se ha escrito puede estar aun en el -wal
                                pesan = sum(x.stat(follow_symlinks=False).st_size for x in hijos if x.name in (e.name, e.name + "-wal"))
                                vistas.append({"motor": "SQLite", "nombre": e.name, "mb": pesan / 1e6})
                    except OSError:
                        pass
    return vistas


def copia_general(carpeta: str) -> dict | None:
    """La copia nocturna de todo el servidor (la hace su propio script): una carpeta AAAA-MM-DD por
    noche y ULTIMA_COPIA_OK, que solo se reescribe si no fallo nada. None si aqui no hay."""
    d = Path(carpeta)
    try:
        noches = sorted(x.name for x in d.iterdir() if re.fullmatch(r"\d{4}-\d\d-\d\d", x.name))
        if not noches:
            return None
        ok = d / "ULTIMA_COPIA_OK"
        buena = ok.stat().st_mtime if ok.exists() else 0.0
        # la de esta noche puede estar a medias: se mira la ultima que termino bien
        dia = time.strftime("%Y-%m-%d", time.gmtime(buena))
        noche = max((n for n in noches if n <= dia), default=noches[-1])
        ficheros = {f.name: f.stat().st_size for f in (d / noche).iterdir() if f.is_file()}
        return {"noches": len(noches), "buena": buena,
                "ficheros": sorted(ficheros), "mb": round(sum(ficheros.values()) / 1e6)}
    except OSError:
        return None


def en_la_general(c: dict, ficheros: list) -> bool:
    """Si sus datos van en la copia general: su base (<contenedor>.sql...), su
    carpeta (<contenedor>.tar...) o uno de sus volumenes."""
    nombres = {c["nombre"], re.sub(r"-1\Z", "", c["nombre"])}
    suyos = [f"{n}.{t}." for n in nombres for t in ("sql", "tar")] + [f"volumen-{m[1]}.tar." for m in (re.search(r"/volumes/([^/]+)/_data\Z", x) for x in c["carpetas"]) if m]
    return any(f.startswith(s) for f in ficheros for s in suyos)


def puerto_abierto(ip: str, puerto: int) -> bool:
    try:
        with socket.create_connection((ip, puerto), timeout=3):
            return True
    except OSError:
        return False


def mirar_web(dom: str, camino: str = "/") -> dict:
    """Entra como un visitante: {codigo, ms, caduca (dias del certificado)} o {error}. Prueba dos veces."""
    for intento in (1, 2):
        con = None
        try:
            t = time.monotonic()
            con = http.client.HTTPSConnection(dom, timeout=10, context=ssl.create_default_context())
            con.connect()
            caduca = ssl.cert_time_to_seconds(con.sock.getpeercert()["notAfter"])
            con.request("GET", camino, headers={"User-Agent": "servidor-mapa"})
            r = con.getresponse()
            if r.status < 500 or intento == 2:
                return {"codigo": r.status, "ms": round((time.monotonic() - t) * 1000), "caduca": int((caduca - time.time()) // 86400)}
        except ssl.SSLCertVerificationError:
            return {"error": "su certificado no vale"}
        except (OSError, http.client.HTTPException) as e:
            if intento == 2:
                return {"error": "tarda demasiado en contestar" if isinstance(e, TimeoutError) else "no contesta"}
        finally:
            if con:
                con.close()
        time.sleep(1)
    return {"error": "no contesta"}


def maquina() -> dict:
    m = {k: int(v) // 1024 for k, v in re.findall(r"^(\w+):\s+(\d+) kB", Path("/proc/meminfo").read_text(), re.M)}
    disco = shutil.disk_usage("/")
    return {"mem": m["MemTotal"] - m.get("MemAvailable", 0), "tope": m["MemTotal"],
            "swap": m.get("SwapTotal", 0) - m.get("SwapFree", 0), "swap_tope": m.get("SwapTotal", 0),
            "disco": disco.used / disco.total * 100, "disco_gb": (disco.used // 10**9, disco.total // 10**9),
            "dias": int(float(Path("/proc/uptime").read_text().split()[0]) // 86400), "carga": os.getloadavg()[0],
            "nucleos": os.cpu_count() or 1, "reiniciar": Path("/run/reboot-required").exists()}


def zona_de(dom: str) -> str:
    return ".".join(dom.split(".")[-2:])


# ── juzgar (sin tocar nada: se prueba con datos inventados) ──────────────────

def peor(*notas: tuple) -> tuple:
    """La peor de varias (estado, por que); a igualdad, la primera."""
    return max(notas, key=lambda n: PEOR[n[0]])


def juzgar_maquina(m: dict) -> tuple:
    notas = []
    if m["disco"] >= 95:
        notas.append(("caida", f"El disco está al {m['disco']:.0f} %"))
    elif m["disco"] >= 85:
        notas.append(("aviso", f"El disco está al {m['disco']:.0f} %"))
    if m["mem"] >= m["tope"] * .92:
        notas.append(("aviso", "Queda muy poca memoria"))
    if m["swap_tope"] and m["swap"] >= m["swap_tope"] * .9:
        notas.append(("aviso", "La memoria de reserva está llena"))
    if m["reiniciar"]:
        notas.append(("aviso", "Le falta un reinicio de actualización"))
    if not notas:
        return "viva", ""
    return peor(*notas)[0], ". ".join(q for _, q in notas)


def juzgar_contenedor(c: dict, puerto: bool | None, antes_abria: bool, mem: int | None) -> tuple:
    """puerto: si contesta el suyo (None: no tiene o no se ha mirado)."""
    if c["estado"] == "restarting":
        return "caida", "Se reinicia una y otra vez"
    if c["estado"] != "running":
        return "aviso", "Está parado"
    notas = []
    if c["salud"] == "unhealthy":
        notas.append(("caida", "Su propia comprobación falla"))
    elif c["salud"] == "starting":
        notas.append(("aviso", "Está arrancando"))
    elif c["salud"] == "healthy":
        notas.append(("viva", ""))
    elif puerto:
        notas.append(("abre", ""))
    elif puerto is False and antes_abria:
        notas.append(("caida", "Ha dejado de contestar en su puerto"))
    else:
        ps = c.get("puertos") or []
        notas.append(("sinvig", "En marcha, pero no se puede comprobar: " + (
            f"no contesta en el puerto que declara ({', '.join(map(str, ps[:4]))})" if puerto is False and ps else "no dice en qué puerto escucha")))
    if mem is not None and c["tope"] and mem >= c["tope"] * .9:
        notas.append(("aviso", f"Usa {mem} de los {c['tope']} MB que tiene de tope"))
    return peor(*notas)


def juzgar_web(w: dict) -> tuple:
    if w.get("error"):
        return "caida", f"No se abre: {w['error']}"
    if w["codigo"] >= 500:
        return "caida", f"Contesta con un error ({w['codigo']})"
    if w["caduca"] < 14:
        return ("caida" if w["caduca"] < 2 else "aviso"), f"Su certificado caduca en {max(0, w['caduca'])} días y no se ha renovado"
    if w["codigo"] == 404:
        return "aviso", "Contesta, pero su portada no existe (404)"
    return "viva", ""


def juzgar_flujo(f: dict) -> tuple:
    """Manda la ultima vez que corrio. Que lleve tiempo sin correr no es un fallo: puede esperar una llamada."""
    bien, mal = f["bien"] or 0, f["mal"] or 0
    if not bien and not mal:
        return "sinvig", "Está activo, pero no consta que haya corrido nunca"
    if mal > bien:
        return "caida", "Falló la última vez que corrió"
    veces = lambda n: "1 vez" if n == 1 else f"{n} veces"   # noqa: E731
    if f["f1"]:
        return "aviso", f"La última vez fue bien, pero en 24 horas ha fallado {veces(f['f1'])}"
    return "viva", f"La última vez fue bien. En 7 días ha fallado {veces(f['f7'])}" if f["f7"] else "La última vez fue bien"


def juzgar_temporizador(t: dict) -> tuple:
    if not t["activo"]:
        return "aviso", "Está apagado"
    if not t["ultima"]:
        return "sinvig", "Está activo, pero no consta que haya corrido"
    return ("viva", "La última vez fue bien") if t["bien"] else ("caida", "Falló la última vez que corrió")


def juzgar_destino(host: str, conts: list, redes) -> tuple:
    """A donde manda Nginx Proxy Manager un dominio (o la entrada una ruta)."""
    duenos = quien_es(host, conts, redes)
    if len(duenos) > 1:
        return "caida", f"Puede abrir otra aplicación: el nombre «{host}» lo comparten {len(duenos)} contenedores"
    if not duenos and "." not in host and host != "localhost":
        return "caida", f"Manda a «{host}», que no existe"
    return "viva", ""


# ── la historia ──────────────────────────────────────────────────────────────

def apuntar(hist: dict, piezas: list, t: float) -> dict:
    """Un latido mas de cada pieza. Lo que ya no esta se olvida; un hueco sin mirar cuenta como sinvig."""
    antes, hueco = hist.get("piezas") or {}, t - (hist.get("t") or t) > CADA * 5
    hora, dia = int(t // 3600), int(t // 86400)
    cambios, nuevas = list(hist.get("cambios") or []), {}
    for p in piezas:
        h = antes.get(p["id"]) or {"l": "", "h": [], "d": []}
        letra = LETRA[p["s"]]
        previa = h["l"].replace("-", "")[-1:]
        if previa and letra != "o" and previa != letra and "c" in (previa, letra):   # solo lo que cae y lo que se recupera
            cambios.insert(0, {"t": int(t), "id": p["id"], "nombre": p["nombre"], "s": p["s"], "que": p["que"]})
        n = {"l": (h["l"] + ("-" if hueco and h["l"] else "") + letra)[-LATIDOS:]}
        for k, cual, cuantos in (("h", hora, HORAS), ("d", dia, DIAS)):
            filas = [list(f) for f in h[k] if f[0] > cual - cuantos]
            if letra not in "so":   # sin vigilar o apagada a proposito: ni suma ni resta
                if not filas or filas[-1][0] != cual:
                    filas.append([cual, 0, 0])
                filas[-1][1] += letra != "c"
                filas[-1][2] += 1
            n[k] = filas
        nuevas[p["id"]] = n
    return {"t": t, "piezas": nuevas, "cambios": cambios[:CAMBIOS]}


def disponible(filas: list) -> float | None:
    total = sum(f[2] for f in filas)
    return round(sum(f[1] for f in filas) / total * 100, 2) if total else None


# ── montar el mapa ───────────────────────────────────────────────────────────

def guardar(p: Path, texto: str, lector: int | None = None) -> None:
    """Atomico, y solo para root y, si se dice, el grupo `lector`: el mapa enseña toda la infraestructura."""
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.tmp")
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        f.write(texto)
    if lector is not None:
        try:
            os.chown(tmp, -1, lector)
        except PermissionError:   # sin ser root (pruebas)
            pass
        os.chmod(tmp, 0o640)
    os.replace(tmp, p)


class Mapa:
    """`s` es el modulo servidor (sus funciones de leer: cfg, registro, run...)."""

    def __init__(self, s):
        self.s = s
        self.hosts, self.hosts_t, self.ip, self.nota = [], 0.0, "", ""
        self.abrian: set = set()   # contenedores (y servicios de fuera) que han contestado alguna vez
        self.de_imagen: dict = {}
        self.dentro, self.dentro_t = {}, 0.0   # {contenedor: sus bases internas}
        self.flujos: dict = {}     # {contenedor de n8n: sus flujos, los ultimos que se pudieron leer}

    def leer_dominios(self) -> None:
        if time.time() - self.hosts_t < CADA_DOMINIOS and self.hosts_t:
            return
        self.hosts_t = time.time()
        try:
            filas = self.s._npm("GET", "/api/nginx/proxy-hosts", token=self.s.npm_token())
            self.hosts = [{"dom": d, "host": h.get("forward_host") or "", "puerto": int(h.get("forward_port") or 80)}
                          for h in filas if h.get("enabled") for d in h.get("domain_names") or [] if self.s.DOMINIO.match(d)]
            self.nota = ""
        except (self.s.Error, ValueError, KeyError, OSError) as e:
            # se queda con la lista de antes, y se dice
            self.nota = "No puedo leer los dominios de Nginx Proxy Manager: " + str(e)[:160]
        try:
            self.ip = self.s.ip_servidor(self.s.cfg())
        except (self.s.Error, OSError):
            pass

    def servicios_de_fuera(self, c: dict, conts: list) -> dict:
        """{host de fuera: contenedores que lo tienen en su configuracion}"""
        s = self.s
        nuestros = {zona_de(d) for d in [h["dom"] for h in self.hosts] + [s.dominio(c, e) for e in s.ENTORNOS] if d}
        fuera: dict = {}
        for x in conts:
            for h in {h.lower() for h in x["habla_con"]}:
                if s.DOMINIO.match(h) and zona_de(h) not in nuestros and not h.endswith((".internal", ".local", ".localhost")) and not quien_es(h, conts):
                    fuera.setdefault(h, set()).add(x["nombre"])
        # lo que usa el propio servidor
        if any(x["nombre"] == s.PANEL for x in conts):
            fuera.setdefault("api.github.com", set()).add(s.PANEL)
            if (s.DIR / ".cloudflare.env").exists():
                fuera.setdefault("api.cloudflare.com", set()).add(s.PANEL)
        almacen = self.almacen()
        if almacen:
            fuera.setdefault(almacen, set())   # lo usan las copias, no un contenedor
        return fuera

    def almacen(self) -> str:
        """El host donde se guardan fuera las copias cifradas, si lo hay."""
        h = self.s._destino().get("S3_DIRECCION", "").removeprefix("https://").split("/")[0].lower()
        return h if self.s.DOMINIO.match(h) else ""

    def leer_flujos(self, conts: list) -> list:
        """[(contenedor de n8n, sus flujos, si se acaban de leer)]. Si no se puede, los de antes sin darlos por buenos."""
        salida, bases = [], set()
        for x in conts:
            base = quien_es(x["n8n"]["host"], conts, set(x["redes"])) if x["n8n"] else []
            if len(base) != 1 or base[0]["nombre"] in bases:   # varios contenedores de un mismo n8n son uno
                continue
            bases.add(base[0]["nombre"])
            try:
                self.flujos[x["nombre"]], leido = flujos_n8n(self.s.run, base[0]["nombre"], x["n8n"]), True
            except (self.s.Error, OSError, ValueError, subprocess.SubprocessError):   # sin el detalle: podria llevar datos
                leido = False
            salida.append((x, self.flujos.get(x["nombre"], []), leido))
        return salida

    def _dns(self, dom: str) -> tuple:
        try:
            ip = socket.gethostbyname(dom)
        except OSError:
            return "caida", "Su DNS no apunta a ningún sitio"
        return ("viva", "") if not self.ip or ip == self.ip else ("aviso", "Su DNS apunta a otra dirección, no a este servidor")

    def montar(self) -> dict:
        s, c = self.s, self.s.cfg()
        a_proposito = set(c.get("MAPA_APAGADAS", "").replace(",", " ").split())
        reg, conts = s.registro(), contenedores(s.run, self.de_imagen, a_proposito)
        self.leer_dominios()
        apagadas = {x["nombre"] for x in conts if x["estado"] not in ("running", "restarting")} & a_proposito
        proxy_en = next((set(x["redes"]) for x in conts if "nginx-proxy-manager" in x["imagen"]), None)
        a_apagada = {h["dom"] for h in self.hosts if (q := quien_es(h["host"], conts, proxy_en)) and all(x["nombre"] in apagadas for x in q)}
        vivos = {x["nombre"] for x in conts}
        self.abrian = {a for a in self.abrian if a in vivos or a.startswith("fuera:")}
        if time.time() - self.dentro_t > CADA_BASES or set(self.dentro) != vivos:
            self.dentro_t = time.time()
            self.dentro = {x["nombre"]: [] if BASES.search(x["imagen"].split("@")[0]) else bases_dentro(x["carpetas"]) for x in conts}
        fuera = self.servicios_de_fuera(c, conts)
        with ThreadPoolExecutor(max_workers=8) as pool:
            sin_salud = [x for x in conts if x["estado"] == "running" and not x["salud"] and x["ip"] and x["puertos"]]
            puertos = dict(zip((x["nombre"] for x in sin_salud),
                               pool.map(lambda x: any(puerto_abierto(x["ip"], p) for p in x["puertos"][:4]), sin_salud)))
            webs = dict(zip((h["dom"] for h in self.hosts), pool.map(lambda h: (self._dns(h["dom"]), {} if h["dom"] in a_apagada else mirar_web(h["dom"])), self.hosts)))
            contestan = dict(zip(fuera, pool.map(lambda h: puerto_abierto(h, 443), fuera)))
            portales = [(ida, d, e) for ida, d in reg.items() if d["manifiesto"].get("principal") for e in c["_gestionados"]
                        if not s.en_su_dominio(reg, d, e) and s.dominio(c, e) and e not in d["ocultas"]]
            ve = list(pool.map(lambda x: mirar_web(s.dominio(c, x[2]), s.camino(reg, x[1], x[2]) + "/"), portales))
        piezas, lazos = [], {}
        de_cont: dict = {}      # contenedor -> id de su pieza

        def pieza(ident, planta, zona, nombre, tipos, nota, **mas):
            p = {"id": ident, "sitio": ident, "planta": planta, "zona": zona, "nombre": nombre, "corto": nombre, "tipos": list(tipos),
                 "cliente": "", "desc": "", "simbolo": "caja", "version": "", "mem": None, "tope": 0, "datos": [],
                 **mas, "s": nota[0], "que": nota[1]}
            piezas.append(p)
            return p

        def lazo(de, a, si, **mas):
            if de != a:
                lazos.setdefault((de, a), {"de": de, "a": a, "si": si, **mas})

        # el servidor
        m = maquina()
        pieza("srv", "base", "Plataforma", "Servidor", ["servidor"], juzgar_maquina(m), simbolo="servidor", mem=m["mem"], tope=m["tope"],
              desc="La máquina donde vive todo.", datos=[
                  ["Procesador", f"{m['nucleos']} núcleos, carga {m['carga']:.2f}".replace(".", ",")], ["Memoria", f"{m['mem']} de {m['tope']} MB"],
                  ["Memoria de reserva", f"{m['swap']} de {m['swap_tope']} MB"],
                  ["Disco", f"{m['disco_gb'][0]} de {m['disco_gb'][1]} GB ({m['disco']:.0f} %)"], ["Encendido", f"{m['dias']} días"]])

        def docker(x, ident, planta, zona, nombre, tipos, nota=("viva", ""), **mas):
            mem, abre = memoria(x["id"]), puertos.get(x["nombre"])
            suya = juzgar_contenedor(x, abre, x["nombre"] in self.abrian, mem)
            if abre:
                self.abrian.add(x["nombre"])
            imagen = x["imagen"].split("@")[0]
            corta = imagen.rsplit("/", 1)[-1]
            de_cont[x["nombre"]] = ident
            datos = mas.pop("datos", []) + [
                ["Docker", x["nombre"]], ["Imagen", corta],
                ["Comprobación", {"": "Solo su puerto" if abre is not None else "No tiene"}.get(x["salud"], "La suya, de Docker")],
                ["Memoria", ("" if mem is None else f"{mem} MB, ") + (f"tope {x['tope']} MB" if x["tope"] else "sin tope propio")],
                ["En marcha desde", x["desde"][:10]], ["Reinicios", str(x["reinicios"])]]
            internas = self.dentro.get(x["nombre"]) or []
            if internas:
                tipos = [*tipos, "bd"]
                datos += [["Base de datos", " ".join(filter(None, (b["motor"], b["nombre"]))) + f", {b['mb']:.1f} MB, dentro de la app".replace(".", ",")]
                          for b in internas[:6]]
            p = pieza(ident, planta, zona, nombre, [*tipos, "docker"], APAGADA if x["nombre"] in apagadas else peor(suya, nota),
                      mem=mem, tope=x["tope"], version=corta.partition(":")[2].removeprefix("sha-"), datos=datos, **mas)
            lazo(ident, "srv", "Se para con él", corta=True, base=True)
            return p

        por_nombre = {x["nombre"]: x for x in conts}
        kc = por_nombre.get(c["KEYCLOAK_CONTENEDOR"])
        npm = next((x for x in conts if "nginx-proxy-manager" in x["imagen"]), None)
        proxy = {c["RED_PROXY"]}

        # las apps del registro, en cada entorno
        for ida, d in sorted(reg.items(), key=lambda x: x[1]["manifiesto"]["despliegue"]["tipo"] == "ninguno"):   # el contenedor es de quien lo despliega
            man = d["manifiesto"]
            if man.get("principal"):
                continue
            prin = s.principal_de(reg, d)
            cliente = prin["manifiesto"]["nombre"] if prin else ""
            for e in c["_gestionados"]:
                if s.sin_version(ida, man, e):
                    continue
                host = s.contenedor_en(d, e)
                duenos = quien_es(host, conts, proxy) or quien_es(host, conts)
                if not duenos and man["despliegue"]["tipo"] != "servidor":
                    continue   # nunca se ha desplegado ahi
                nota = juzgar_destino(host, conts, proxy) if duenos else ("caida", "No está en marcha: no encuentro su contenedor")
                est = s.leer_estandar(ida, e) if man["despliegue"]["tipo"] == "servidor" else {}
                if nota[0] == "viva" and est.get("cumple") is False:
                    nota = ("aviso", "No cumple el estándar: " + ", ".join(s.incumple(est.get("comprobaciones") or [])))
                ident = f"a:{ida}@{e}"
                icono = f"{s.camino(reg, d, 'dev')}/{man['icono']}" if man.get("icono") and "dev" in c["_gestionados"] else ""
                mas = {"sitio": ida, "corto": man["nombre"], "cliente": cliente, "simbolo": "pagina", "icono_url": icono,
                       "desc": "Aplicación" + (f" de {cliente}" if cliente else "") + (
                           ". No sale en la portada" if e in d["ocultas"] else "") + ".",
                       "datos": [["Dirección", (s.en_su_dominio(reg, d, e) or s.dominio(c, e)) + s.camino(reg, d, e) + "/"]]}
                nombre = f"{man['nombre']} {e.upper()}"
                if len(duenos) == 1 and duenos[0]["nombre"] not in de_cont:
                    docker(duenos[0], ident, e, cliente or "Aplicaciones", nombre, ["app"], nota, **mas)
                else:
                    if len(duenos) == 1:   # va en el contenedor de otra: su estado es el de esa
                        otra = next(p for p in piezas if p["id"] == de_cont[duenos[0]["nombre"]])
                        nota = peor(nota, (otra["s"], otra["que"]))
                        lazo(ident, otra["id"], "Va en el mismo contenedor", corta=True)
                    pieza(ident, e, cliente or "Aplicaciones", nombre, ["app"], nota, **mas)
                if f"entrada-{e}" in por_nombre:
                    lazo(ident, f"c:entrada-{e}", "Funciona, pero no se llega a ella", corta=True, base=True)
                if kc and man["keycloak"].get("cliente"):
                    lazo(ident, f"c:{kc['nombre']}", "Quien no haya entrado ya, no puede entrar", base=True)

        # los demas contenedores
        for x in conts:
            if x["nombre"] in de_cont:
                continue
            ident, n = f"c:{x['nombre']}", x["nombre"]
            ent = next((e for e in s.ENTORNOS if n == f"entrada-{e}"), "")
            if ent:
                docker(x, ident, ent, "Entrada", f"Entrada {ent.upper()}", ["portal"], sitio="entrada", corto="Entrada", simbolo="puerta",
                       desc=f"Reparte cada visita de {ent.upper()} a su app.")
                if s.PANEL in por_nombre:
                    lazo(ident, f"c:{s.PANEL}", "No se ve la portada con las apps")
            elif BASES.search(x["imagen"].split("@")[0]):
                docker(x, ident, "bd", "Bases de datos", re.sub(r"-1\Z", "", n), ["bd"], simbolo="bd", desc="Un servidor de bases de datos.")
            elif x is npm:
                docker(x, ident, "base", "Plataforma", "Proxy y certificados", [], corto="Proxy", simbolo="candado",
                       desc="Recibe todo lo que llega de internet y pone el candado.")
            elif x is kc:
                docker(x, ident, "base", "Plataforma", "Inicio de sesión", [], corto="Login", simbolo="persona",
                       desc="La cuenta y la contraseña de todas las apps (Keycloak).")
            elif n == s.PANEL:
                docker(x, ident, "base", "Plataforma", "Portada y Ajustes", ["portal"], corto="Portada", simbolo="casa",
                       desc="La página de entrada con las apps de cada persona, y Ajustes.")
                if kc:
                    lazo(ident, f"c:{kc['nombre']}", "Quien no haya entrado ya, no puede entrar")
            else:
                docker(x, ident, "base", "Otros servicios", re.sub(r"-1\Z", "", n), [], desc="Un contenedor que no está dado de alta en Ajustes.")

        # quien usa a quien, por su configuracion
        tipo_de = {p["id"]: p["tipos"] for p in piezas}
        for x in conts:
            for h in x["habla_con"]:
                duenos = [y for y in quien_es(h, conts, set(x["redes"])) if y is not x]
                if len(duenos) == 1 and not quien_es(h, [x]):
                    a = de_cont[duenos[0]["nombre"]]
                    if "bd" in tipo_de[a]:
                        lazo(de_cont[x["nombre"]], a, "No funciona: ahí están sus datos", corta=True)
                    else:
                        lazo(de_cont[x["nombre"]], a, "Pierde lo que hace con ella")

        # sin nombre en sus variables (su configuracion va en un fichero): la unica base de su red privada
        for x in conts:
            redes = set(x["redes"]) - proxy
            bases = [y for y in conts if BASES.search(y["imagen"].split("@")[0]) and redes & set(y["redes"])]
            mia = de_cont[x["nombre"]]
            if len(bases) == 1 and bases[0] is not x and x["puertos"] and not self.dentro.get(x["nombre"]) and not any(d == mia and "bd" in tipo_de[a] for d, a in lazos if a in tipo_de):
                lazo(mia, de_cont[bases[0]["nombre"]], "Puede dejar de funcionar: comparte red privada con esa base")

        # los servicios de fuera, uno por empresa
        for zona in sorted({zona_de(h) for h in fuera}):
            hs = sorted(h for h in fuera if zona_de(h) == zona)
            abre, clave = any(contestan[h] for h in hs), f"fuera:{zona}"
            nota = ("abre", "") if abre else ("caida", "Ha dejado de contestar") if clave in self.abrian else ("sinvig", "No contesta en el puerto 443: no se puede comprobar")
            if abre:
                self.abrian.add(clave)
            pieza(f"f:{zona}", "net", "Fuera de tu servidor", zona, ["fuera"], nota, simbolo="nube",
                  desc="Un servicio de otra empresa que usa algo de este servidor. Se deduce de su configuración, y no se ve si su cuenta o su clave van bien.", 
                  datos=[["Direcciones", ", ".join(h if h != self.almacen() else zona for h in hs)]])   # la del almacen lleva el id de la cuenta
            for n in {n for h in hs for n in fuera[h]}:
                lazo(de_cont[n], f"f:{zona}", "Pierde lo que hace con ese servicio")

        # lo que corre solo: los flujos activos de n8n...
        for x, flujos, leido in self.leer_flujos(conts):
            motor = de_cont[x["nombre"]]
            suya = next(p for p in piezas if p["id"] == motor)
            suya["datos"].append(["Flujos activos", str(len(flujos)) if leido else "No los puedo leer"])
            grupo = [f["nombre"].partition(" · ")[0] for f in flujos if " · " in f["nombre"]]
            for f in flujos:
                g, _, resto = f["nombre"].partition(" · ")
                junto = bool(resto) and grupo.count(g) > 1
                ident = f"n:{x['nombre']}:{f['id']}"
                pieza(ident, "auto", f"n8n: {g}" if junto else "n8n", f["nombre"], ["tarea"],
                      juzgar_flujo(f) if leido else ("sinvig", "No puedo leer las ejecuciones de n8n"),
                      corto=resto if junto else f["nombre"], simbolo="flujo", desc="Un flujo de n8n que está activo.", pasadas=f["tira"], datos=[
                          ["Última vez bien", {"t": int(f["bien"])} if f["bien"] else "Ninguna"], ["Último fallo", {"t": int(f["mal"])} if f["mal"] else "Ninguno"],
                          ["Fallos en 7 días", str(f["f7"])],
                          ["Guardadas en 24 horas", str(f["n1"])]])
                lazo(ident, motor, "No corre", corta=True, base=True)

        # ...y las tareas del propio servidor
        try:
            tareas = temporizadores(s.run, TEMPORIZADORES)
        except (s.Error, OSError, ValueError, subprocess.SubprocessError):
            tareas = []
        for t in tareas:
            pieza(f"t:{t['nombre']}", "auto", "Del servidor", t["nombre"], ["tarea"], juzgar_temporizador(t), simbolo="pulso",
                  desc=t["desc"] or "Una tarea programada del servidor.", datos=[["Última vez", {"t": t["ultima"]} if t["ultima"] else "Ninguna"]])
            lazo(f"t:{t['nombre']}", "srv", "No corre", corta=True, base=True)

        # las portadas de cada cliente dentro de un entorno
        for (ida, d, e), w in zip(portales, ve):
            n = d["manifiesto"]["nombre"]
            pieza(f"p:{ida}@{e}", e, n, f"Portal de {n} {e.upper()}", ["portal"], juzgar_web(w), sitio=f"p:{ida}", corto="Portal", simbolo="casa",
                  cliente=n, desc=f"La portada de {n} en {e.upper()}.", datos=[["Dirección", s.dominio(c, e) + s.camino(reg, d, e) + "/"],
                                                                              *([["Tarda", f"{w['ms']} ms"]] if "ms" in w else [])])
            lazo(f"p:{ida}@{e}", f"c:entrada-{e}", "No se llega a él", corta=True)

        # los dominios
        cliente_de = {d["dominio"]: d["manifiesto"]["nombre"] for d in reg.values() if d.get("dominio") and d["manifiesto"].get("principal")}
        suyos = {s.dominio(c, e) for e in s.ENTORNOS} | set(cliente_de)
        for h in self.hosts:
            dom, (dns, w) = h["dom"], webs[h["dom"]]
            zona = zona_de(dom)
            destino = quien_es(h["host"], conts, set(npm["redes"]) if npm else None)
            nota = juzgar_destino(h["host"], conts, set(npm["redes"])) if npm else ("viva", "")
            pieza(f"d:{dom}", "net", zona, dom, ["dominio", "portal"] if dom in suyos else ["dominio"],
                  APAGADA if dom in a_apagada else peor(nota, dns, juzgar_web(w)),
                  corto=dom[:-len(zona) - 1] or "raíz", simbolo="mundo", cliente=cliente_de.get(dom, ""), desc="Una dirección de internet de este servidor.",
                  datos=[["Manda a", f"{h['host']}:{h['puerto']}"], ["DNS", dns[1] or "Apunta a este servidor"],
                         *([["Certificado", f"Le quedan {w['caduca']} días"], ["Contesta", f"{w['codigo']}, en {w['ms']} ms"]] if "codigo" in w else [])])
            if npm:
                lazo(f"d:{dom}", f"c:{npm['nombre']}", "No se abre", corta=True, base=True)
            if len(destino) == 1:
                lazo(f"d:{dom}", de_cont[destino[0]["nombre"]], "No se abre", corta=True)

        # sin comprobacion propia, pero una visita de verdad por su dominio ha llegado hasta el
        estados = {p["id"]: p for p in piezas}
        solo_it = s.solo_it_lista()   # ahi contesta el login, no lo que hay detras
        for h in self.hosts:
            d, destino = estados[f"d:{h['dom']}"], quien_es(h["host"], conts, set(npm["redes"]) if npm else None)
            if d["s"] != "viva" or len(destino) != 1:
                continue
            for x in (npm,) if h["dom"] in solo_it else (destino[0], npm):
                p = x and estados[de_cont[x["nombre"]]]
                if p and p["s"] == "abre" and p["que"] == "":
                    p["s"], p["que"] = "viva", f"Contesta a las visitas de {h['dom']}"

        # las bases que no usa nadie, y si DEV y PRO llevan lo mismo
        usadas = {a for _, a in lazos}
        for p in piezas:
            if p["planta"] == "bd" and p["id"] not in usadas:
                p["datos"].append(["La usa", "Nadie, que se vea. Puede ser un resto"])
            if p["id"].startswith("a:") and p["version"]:
                otra = estados.get(p["id"].rpartition("@")[0] + ("@pro" if p["planta"] == "dev" else "@dev"))
                if otra and otra["version"]:
                    p["datos"].append(["DEV y PRO", "Misma versión" if otra["version"] == p["version"] else "Versiones distintas"])

        # la copia general, y quien entra en ella
        g = copia_general(c.get("COPIA_GENERAL", "/opt/copias/datos"))
        if g:
            hace = (time.time() - g["buena"]) / 3600
            pieza("cp:general", "bd", "Copias", "Copia general de cada noche", ["copia"],
                  ("viva", "") if hace < 26 else ("caida", "Hace más de un día que no termina bien" if g["buena"] else "Ninguna ha terminado bien"),
                  corto="General", simbolo="copia", desc="Cifrada, de las bases y los datos de todo el servidor. Aquí no se ve si además sale fuera.",
                  datos=[["Última buena", time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(g["buena"])) if g["buena"] else "Ninguna"],
                         ["Ocupa", f"{g['mb']} MB en {len(g['ficheros'])} ficheros"], ["Guarda", f"{g['noches']} noches"]])
            lazo("cp:general", "srv", "Esta noche no habría copia", corta=True)
            for x in conts:
                p = estados[de_cont[x["nombre"]]]
                if en_la_general(x, g["ficheros"]):
                    p["datos"].append(["Copia", "Entra en la general de cada noche"])
                elif "bd" in p["tipos"]:
                    p["datos"].append(["Copia", "No la veo en la copia general"])

        # las copias cifradas de cada noche
        ayer = s._hace(26 * 3600)
        for ida, d in reg.items():
            for e in d["copias"]:
                k, n = s.leer_copia(ida, e), d["manifiesto"]["nombre"]
                buena = k if k.get("ok") else k.get("buena") or {}
                nota = (("aviso", "Todavía no se ha hecho ninguna") if not k else
                        ("caida", "La última copia falló") if not k.get("ok") else
                        ("caida", "Hace más de un día que no hay copia") if (k.get("fecha") or "") < ayer else ("viva", ""))
                pieza(f"cp:{ida}@{e}", "bd", "Copias", f"Copia de {n} {e.upper()}", ["copia"], nota, corto=f"{n} {e.upper()}", simbolo="copia",
                      desc="La copia cifrada de cada noche.", datos=[["Última buena", (buena.get("fecha") or "Ninguna").replace("T", " ").replace("Z", " UTC")]])
                lazo(f"cp:{ida}@{e}", f"a:{ida}@{e}", "No hay de qué hacer la copia")
                if self.almacen():
                    lazo(f"cp:{ida}@{e}", f"f:{zona_de(self.almacen())}", "La copia se queda solo en el servidor")

        hay = {p["id"] for p in piezas}
        return {"fecha": s.ahora(), "cada": CADA, "nota": self.nota, "plantas": PLANTAS, "tipos": TIPOS, "piezas": piezas,
                "conexiones": [x for x in lazos.values() if x["de"] in hay and x["a"] in hay]}

    def latido(self) -> dict:
        s, f = self.s, self.s.DIR / "estado" / "mapa_historia.json"
        datos = self.montar()
        try:
            hist = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            hist = {}
        hist = apuntar(hist, datos["piezas"], time.time())
        guardar(f, json.dumps(hist, separators=(",", ":"), ensure_ascii=False))
        for p in datos["piezas"]:
            h = hist["piezas"][p["id"]]
            p["latidos"], p["dia"], p["mes"] = h["l"], disponible(h["h"]), disponible(h["d"])
        datos["desde"] = min((_dt.date.fromordinal(719163 + h["d"][0][0]).isoformat() for h in hist["piezas"].values() if h["d"]), default="")
        datos["cambios"] = hist["cambios"]
        guardar(s.DIR / "estado" / "mapa.json", json.dumps(datos, separators=(",", ":"), ensure_ascii=False), s.PANEL_UID)
        return datos


def arrancar(s) -> threading.Thread:
    """El hilo del agente. Pase lo que pase aqui, el agente sigue; el fallo se dice una vez, no cada minuto."""
    def bucle():
        mapa, ultimo = Mapa(s), ""
        while True:
            t = time.monotonic()
            try:
                mapa.latido()
                fallo = ""
            except Exception as e:   # noqa: BLE001 - el mapa nunca para el agente
                fallo = f"{type(e).__name__}: {str(e)[:200]}"
            if fallo and fallo != ultimo:
                print(f"· aviso: mapa: {fallo}", flush=True)   # no con log(): no es de ninguna peticion
            ultimo = fallo
            time.sleep(max(10, CADA - (time.monotonic() - t)))
    h = threading.Thread(target=bucle, name="mapa", daemon=True)
    h.start()
    return h
