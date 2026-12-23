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

Los estados: viva, aviso, caida y sinvig (en marcha, pero nadie comprueba que vaya
bien). Lo que no se ha podido mirar es sinvig, nunca viva."""
from __future__ import annotations

import datetime as _dt
import http.client
import json
import os
import re
import shutil
import socket
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CADA = 60                  # segundos entre latidos
CADA_DOMINIOS = 600        # cada cuanto se vuelve a leer la lista de Nginx Proxy Manager
LATIDOS = 60               # ultimos latidos que se guardan de cada pieza (uno por letra)
HORAS, DIAS = 24, 30       # y los totales por hora y por dia
CAMBIOS = 40
LETRA = {"viva": "v", "aviso": "a", "caida": "c", "sinvig": "s"}
PEOR = {"viva": 0, "sinvig": 1, "aviso": 2, "caida": 3}

BASES = re.compile(r"(?:^|/)(postgres|postgis|mariadb|mysql|mongo|redis|valkey|mssql)[^/]*\Z", re.I)
EN_URL = re.compile(r"://(?:[^@/\s]*@)?([A-Za-z0-9][A-Za-z0-9_.-]*)")
VARIABLE_HOST = re.compile(r"(?:HOST|HOSTNAME|SERVER|SERVIDOR)\Z", re.I)
NOMBRE_HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}(?::\d{1,5})?\Z")

PLANTAS = [{"id": "net", "nombre": "Internet"}, {"id": "pro", "nombre": "PRO", "reparto": "apps"},
           {"id": "dev", "nombre": "DEV", "reparto": "apps"}, {"id": "base", "nombre": "Base común"},
           {"id": "bd", "nombre": "Datos"}]
TIPOS = [{"id": i, "nombre": n, "uno": u} for i, n, u in (
    ("servidor", "Servidor", "Servidor"), ("portal", "Portales", "Portal"), ("dominio", "Dominios y DNS", "Dominio"),
    ("app", "Apps", "App"), ("docker", "Dockers", "Docker"), ("bd", "Bases de datos", "Base de datos"),
    ("copia", "Copias", "Copia"))]


# ── mirar ────────────────────────────────────────────────────────────────────

def contenedores(run) -> list[dict]:
    """Lo que hace falta de cada contenedor. Las variables se usan aqui para ver con quien
    habla y no salen de esta funcion."""
    ids = run(["docker", "ps", "-aq", "--no-trunc"], timeout=30).split()
    if not ids:
        return []
    salida = []
    # 0 y 1: si uno desaparece entre medias, inspect da 1 pero lista los demas
    for x in json.loads(run(["docker", "inspect", *ids], ok=(0, 1), timeout=60) or "[]"):
        conf, estado, host = x.get("Config") or {}, x.get("State") or {}, x.get("HostConfig") or {}
        nombre = x["Name"].lstrip("/")
        politica = (host.get("RestartPolicy") or {}).get("Name") or "no"
        if estado.get("Status") in ("exited", "created", "dead") and politica in ("no", "on-failure"):
            continue   # una tarea que ya termino
        redes, ip = {}, ""
        for red, r in ((x.get("NetworkSettings") or {}).get("Networks") or {}).items():
            redes[red] = {nombre, *(r.get("Aliases") or [])}
            ip = ip or r.get("IPAddress") or ""
        puertos = sorted(int(p.split("/")[0]) for p in (conf.get("ExposedPorts") or {}) if p.endswith("/tcp"))
        salida.append({"id": x["Id"], "nombre": nombre, "imagen": conf.get("Image") or "", "redes": redes, "ip": ip,
                       "puertos": puertos, "estado": estado.get("Status") or "", "reinicios": x.get("RestartCount") or 0,
                       "salud": (estado.get("Health") or {}).get("Status") or "", "desde": estado.get("StartedAt") or "",
                       "tope": round((host.get("Memory") or 0) / 1048576), "habla_con": hosts_de(conf.get("Env") or [])})
    return salida


def hosts_de(variables: list) -> list[str]:
    """Los nombres de host de su configuracion (de una URL o de una variable ...HOST)."""
    vistos = set()
    for v in variables:
        k, _, valor = v.partition("=")
        vistos.update(EN_URL.findall(valor))
        if VARIABLE_HOST.search(k) and NOMBRE_HOST.match(valor):
            vistos.add(valor.split(":")[0])
    return sorted(vistos)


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
        notas.append(("viva", "Contesta en su puerto (comprobación sencilla)"))
    elif puerto is False and antes_abria:
        notas.append(("caida", "Ha dejado de contestar en su puerto"))
    else:
        notas.append(("sinvig", ""))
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
        if previa and previa != letra and "c" in (previa, letra):   # solo lo que cae y lo que se recupera
            cambios.insert(0, {"t": int(t), "id": p["id"], "nombre": p["nombre"], "s": p["s"], "que": p["que"]})
        n = {"l": (h["l"] + ("-" if hueco and h["l"] else "") + letra)[-LATIDOS:]}
        for k, cual, cuantos in (("h", hora, HORAS), ("d", dia, DIAS)):
            filas = [list(f) for f in h[k] if f[0] > cual - cuantos]
            if letra != "s":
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

class Mapa:
    """`s` es el modulo servidor (sus funciones de leer: cfg, registro, run...)."""

    def __init__(self, s):
        self.s = s
        self.hosts, self.hosts_t, self.ip, self.nota = [], 0.0, "", ""
        self.abrian: set = set()   # contenedores cuyo puerto ha contestado alguna vez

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

    def _dns(self, dom: str) -> tuple:
        try:
            ip = socket.gethostbyname(dom)
        except OSError:
            return "caida", "Su DNS no apunta a ningún sitio"
        return ("viva", "") if not self.ip or ip == self.ip else ("aviso", "Su DNS apunta a otra dirección, no a este servidor")

    def montar(self) -> dict:
        s, c = self.s, self.s.cfg()
        reg, conts = s.registro(), contenedores(s.run)
        self.leer_dominios()
        vivos = {x["nombre"] for x in conts}
        self.abrian &= vivos
        with ThreadPoolExecutor(max_workers=8) as pool:
            sin_salud = [x for x in conts if x["estado"] == "running" and not x["salud"] and x["ip"] and x["puertos"]]
            puertos = dict(zip((x["nombre"] for x in sin_salud),
                               pool.map(lambda x: any(puerto_abierto(x["ip"], p) for p in x["puertos"][:4]), sin_salud)))
            webs = dict(zip((h["dom"] for h in self.hosts), pool.map(lambda h: (self._dns(h["dom"]), mirar_web(h["dom"])), self.hosts)))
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
            p = pieza(ident, planta, zona, nombre, [*tipos, "docker"], peor(suya, nota),
                      mem=mem, tope=x["tope"], version=corta.partition(":")[2].removeprefix("sha-"), datos=datos, **mas)
            lazo(ident, "srv", "Se para con él", corta=True, base=True)
            return p

        por_nombre = {x["nombre"]: x for x in conts}
        kc = por_nombre.get(c["KEYCLOAK_CONTENEDOR"])
        npm = next((x for x in conts if "nginx-proxy-manager" in x["imagen"]), None)
        proxy = {c["RED_PROXY"]}

        # las apps del registro, en cada entorno
        for ida, d in reg.items():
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
            zona = ".".join(dom.split(".")[-2:])
            destino = quien_es(h["host"], conts, set(npm["redes"]) if npm else None)
            nota = juzgar_destino(h["host"], conts, set(npm["redes"])) if npm else ("viva", "")
            pieza(f"d:{dom}", "net", zona, dom, ["dominio", "portal"] if dom in suyos else ["dominio"], peor(nota, dns, juzgar_web(w)),
                  corto=dom[:-len(zona) - 1] or "raíz", simbolo="mundo", cliente=cliente_de.get(dom, ""), desc="Una dirección de internet de este servidor.",
                  datos=[["Manda a", f"{h['host']}:{h['puerto']}"], ["DNS", dns[1] or "Apunta a este servidor"],
                         *([["Certificado", f"Le quedan {w['caduca']} días"], ["Contesta", f"{w['codigo']}, en {w['ms']} ms"]] if "codigo" in w else [])])
            if npm:
                lazo(f"d:{dom}", f"c:{npm['nombre']}", "No se abre", corta=True, base=True)
            if len(destino) == 1:
                lazo(f"d:{dom}", de_cont[destino[0]["nombre"]], "No se abre", corta=True)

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
        s.escribir(f, json.dumps(hist, separators=(",", ":"), ensure_ascii=False))
        for p in datos["piezas"]:
            h = hist["piezas"][p["id"]]
            p["latidos"], p["dia"], p["mes"] = h["l"], disponible(h["h"]), disponible(h["d"])
        datos["desde"] = min((_dt.date.fromordinal(719163 + h["d"][0][0]).isoformat() for h in hist["piezas"].values() if h["d"]), default="")
        datos["cambios"] = hist["cambios"]
        s.escribir(s.DIR / "estado" / "mapa.json", json.dumps(datos, separators=(",", ":"), ensure_ascii=False))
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
