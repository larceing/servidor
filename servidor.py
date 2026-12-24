#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""servidor: la parte comun del servidor DEV/PRO.

Hace lo que no es de ninguna app: la entrada de cada entorno (un nginx por
entorno que reparte por ruta: /tareas/, /linai/...), la portada (/) y
Ajustes (/ajustes/, el panel, que es otra app: carpeta panel/), los grupos y
clientes de Keycloak de cada app, los dominios propios y las apps que el
servidor despliega a partir de una imagen. No sabe nada del codigo de
ninguna app: cada una se da de alta con su manifiesto (servidor.json en su
repositorio, ver README.md).

Corre en el servidor como root:
  servidor estado                 que hay y como esta
  servidor instalar [dev|pro]     la primera vez (o para tomar otro entorno)
  servidor tomar ENT              esta entrada pasa a ser del servidor
  servidor soltar ENT             vuelve a la entrada de antes (marcha atras)
  servidor entrada                rehace la configuracion de las entradas
  servidor agente                 el servicio (systemd): peticiones del panel,
                                  sincroniza la entrada y se actualiza solo
  servidor actualizar             busca ya una version nueva de este repo
  servidor comprobar              prueba que este codigo funciona (sin tocar nada)
  servidor verificar URL [VER]    comprueba el estandar en una app (la que sea, donde sea)
  servidor escaneos poner|quitar|estado   bloquea solo (fail2ban) las IP que buscan
                                  ficheros de ataque; vale para DEV y PRO a la vez
  servidor copias estado          las copias cifradas de cada noche
  servidor copias poner|quitar|hacer ID ENT   (hacer: una ahora; para la app unos segundos)
  servidor copias destino         donde se guardan tambien fuera del servidor (lo pregunta)
  servidor copias abrir FICHERO CLAVE CARPETA   descifra una copia en una carpeta nueva
  servidor red ID ENT RED|quitar  mete la app tambien en una red privada (la de su base de datos)

Todo vive en /opt/apps/servidor (SERVIDOR_DIR):
  servidor.env        configuracion (dominios, Keycloak, red...), la escribe instalar
  codigo/             este repositorio (lo actualiza el agente)
  registro/           un manifiesto por app dada de alta
  entrada/<ENT>/      la configuracion de nginx de cada entorno
  estado/             lo que lee el panel: catalogo.json, mapa.json (ver mapa.py) y resultados/
  peticiones/         lo que pide el panel (crear, dominio, grupos...)
  apps/<ruta>/<ENT>/  las apps que despliega el servidor (tipo "servidor")
  secretos/           client secrets de Keycloak creados aqui (solo root)
  copias/<id>/<ENT>/  copias cifradas de los datos de cada app (solo root)
"""
from __future__ import annotations

import base64
import datetime as _dt
import fcntl
import getpass
import hashlib
import hmac
import ipaddress
import io
import json
import os
import platform
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO_POR_DEFECTO = "larceing/servidor"
DIR = Path(os.environ.get("SERVIDOR_DIR", "/opt/apps/servidor"))
ENTORNOS = ("dev", "pro")
IMAGEN_NGINX = "nginx:1.27-alpine"
PANEL = "servidor-panel"          # contenedor y nombre en la red del proxy
PANEL_UID = 10001                  # usuario del contenedor del panel
CADA_ACTUALIZAR = 60               # segundos entre busquedas de version nueva
CADA_DOMINIOS = 600                # cada cuanto se mira si los dominios propios siguen bien
CARPETAS_FIJAS = ("marca", "js")   # carpetas del portal de antes que sirve la portada en su dominio
ESPERA_SALUD = 300
# el estandar: lo que el servidor comprueba en cada app que despliega (ver docs/ESTANDAR.md)
ESTANDAR_MODOS = ("aviso", "bloqueo")
CAMINO_SALUD = "api/health"

RUTA = re.compile(r"^[a-z][a-z0-9-]{1,30}\Z")
RESERVADAS = {"ajustes", "auth", "portada", "version", "no-disponible", "static", "salud"}
NOMBRE = re.compile(r"^[\w .()-]{1,60}\Z")
GRUPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,40}\Z")
CONTENEDOR = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,62}\Z")
CAMINO = re.compile(r"^[A-Za-z0-9._/-]{0,100}\Z")
COLOR = re.compile(r"^#[0-9A-Fa-f]{6}\Z")
ESQUEMA = re.compile(r"^[a-z][a-z0-9.+-]{2,40}\Z")   # esquema de vuelta de una app de movil
REPO = re.compile(r"^[\w.-]{1,100}/[\w.-]{1,100}\Z")
WORKFLOW = re.compile(r"^[\w.-]{1,100}\.ya?ml\Z")
RAMA = re.compile(r"^[\w./-]{1,100}\Z")
CAMPO = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,40}\Z")
IMAGEN = re.compile(r"^[a-z0-9][a-z0-9./_-]{2,200}\Z")
VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
DOMINIO = re.compile(r"^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}\Z")
ID_PETICION = re.compile(r"^[A-Za-z0-9_-]{6,80}\Z")
ID_APP = re.compile(r"^(?:[a-z][a-z0-9-]{1,30}\.)?[a-z][a-z0-9-]{1,30}\Z")
ESTATICO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}\.(webp|png|svg|ico|jpg|jpeg|css|js|woff2?)\Z")
DESTINO = re.compile(r"^(/[A-Za-z0-9._/-]{0,100}|https://[a-z0-9.-]+(/[A-Za-z0-9._/-]{0,100})?)\Z")


class Error(Exception):
    """Algo que se puede contar tal cual (en la terminal o en el panel)."""


_SALIDA: list | None = None   # lo que se va diciendo mientras se atiende una peticion


def log(msg: str) -> None:
    print(f"· {msg}", flush=True)
    if _SALIDA is not None:
        _SALIDA.append(msg)


def ahora() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def run(cmd: list, entrada: str | None = None, ok=(0,), timeout: int = 600) -> str:
    """Ejecuta sin shell y devuelve la salida. Error si el codigo no es de 'ok'."""
    r = subprocess.run(cmd, input=entrada, capture_output=True, text=True, timeout=timeout)
    if r.returncode not in ok:
        detalle = (r.stderr or r.stdout).strip().splitlines()[-8:]
        raise Error(f"falló: {' '.join(str(c) for c in cmd[:4])}...\n" + "\n".join(detalle))
    return r.stdout


def leer_env(p: Path) -> dict:
    datos = {}
    try:
        for linea in p.read_text(encoding="utf-8").splitlines():
            linea = linea.strip()
            if linea and not linea.startswith("#") and "=" in linea:
                k, v = linea.split("=", 1)
                datos[k.strip()] = v.strip()
    except FileNotFoundError:
        pass
    return datos


def poner_env(p: Path, valores: dict) -> None:
    """Cambia o anade claves en un .env, dejando el resto como estaba."""
    lineas = p.read_text(encoding="utf-8").splitlines() if p.exists() else []
    pendientes = dict(valores)
    for i, linea in enumerate(lineas):
        k = linea.split("=", 1)[0].strip()
        if "=" in linea and not linea.lstrip().startswith("#") and k in pendientes:
            lineas[i] = f"{k}={pendientes.pop(k)}"
    lineas += [f"{k}={v}" for k, v in pendientes.items()]
    escribir(p, "\n".join(lineas) + "\n", modo=0o600)


def escribir(p: Path, texto: str, modo: int = 0o644) -> bool:
    """Escribe solo si cambia (atomico). True si ha cambiado."""
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists() and p.read_text(encoding="utf-8") == texto:
        return False
    tmp = p.with_name(f".{p.name}.tmp")
    tmp.write_text(texto, encoding="utf-8")
    os.chmod(tmp, modo)
    os.replace(tmp, p)
    return True


# ── configuracion ────────────────────────────────────────────────────────────

def cfg() -> dict:
    c = leer_env(DIR / "servidor.env")
    c.setdefault("RED_PROXY", "proxy_default")
    c.setdefault("GRUPO_IT", "IT")
    c.setdefault("REPO", REPO_POR_DEFECTO)
    c.setdefault("RAMA", "main")
    c.setdefault("KEYCLOAK_CLIENTE", "servidor")
    c.setdefault("KEYCLOAK_CONTENEDOR", "keycloak")
    gest = [e for e in c.get("ENTORNOS_GESTIONADOS", "").replace(",", " ").split() if e in ENTORNOS]
    c["_gestionados"] = gest
    # donde se limitan las peticiones por IP: DEV mientras no se diga otra cosa ("dev pro", o "no")
    c["_limites"] = [e for e in c.get("LIMITES_EN", "dev").replace(",", " ").split() if e in ENTORNOS]
    if c.get("AJUSTES_EN") not in ENTORNOS:
        c["AJUSTES_EN"] = "pro" if "pro" in gest else (gest[0] if gest else "pro")
    return c


def dominio(c: dict, ent: str) -> str:
    return c.get(f"DOMINIO_{ent.upper()}", "")


def dominio_interno(c: dict) -> str:
    """El dominio del propio servidor (el de PRO sin su primera parte: pro.x.com → x.com).
    Todo lo que cuelga de él (logins, Keycloak, n8n, demos) queda fuera de los buscadores.
    Se puede fijar con DOMINIO_INTERNO en servidor.env."""
    d = c.get("DOMINIO_INTERNO") or dominio(c, "pro").partition(".")[2]
    return d if DOMINIO.match(d or "") and "." in d else ""


def es_interno(c: dict, dom: str) -> bool:
    base = dominio_interno(c)
    return bool(base) and (dom == base or dom.endswith("." + base))


def legado(c: dict) -> Path | None:
    p = c.get("LEGADO", "")
    return Path(p) if p and Path(p).is_dir() else None


# ── manifiesto de una app ────────────────────────────────────────────────────
# Lo declara cada app en servidor.json (en la raiz de su repositorio). Ver
# README.md. Aqui se comprueba campo a campo: lo que no cuadra no entra.

def validar_manifiesto(m: dict, repo: str = "") -> dict:
    if not isinstance(m, dict):
        raise Error("el manifiesto tiene que ser un objeto JSON")
    ruta = str(m.get("ruta", "")).strip().strip("/").lower()
    if not RUTA.match(ruta) or ruta in RESERVADAS:
        raise Error(f"ruta no válida: '{ruta}' (minúsculas, números y guiones; no puede ser {', '.join(sorted(RESERVADAS))})")
    nombre = str(m.get("nombre") or ruta.capitalize()).strip()
    if not NOMBRE.match(nombre):
        raise Error(f"nombre no válido: '{nombre}'")
    grupo = str(m.get("grupo", "")).strip().strip("/")
    for pre in ("DEV/", "PRO/"):
        grupo = grupo.removeprefix(pre)
    if grupo and not GRUPO.match(grupo):
        raise Error(f"grupo no válido: '{grupo}' (p. ej. Tareas: lo ven /DEV/Tareas y /PRO/Tareas)")
    # una app principal (p. ej. SPSIL) agrupa subapps: su portada en /<ruta>/
    # y, en PRO, quiza su dominio; cada subapp va "dentro" de una
    principal = bool(m.get("principal", False))
    dentro = str(m.get("dentro") or "").strip().strip("/").lower()
    if dentro and (principal or not RUTA.match(dentro) or dentro in RESERVADAS or dentro == ruta):
        raise Error(f"dentro no válido: '{dentro}' (la ruta de su app principal)")
    contenedor = str(m.get("contenedor") or (f"{dentro}-{{ruta}}-{{entorno}}" if dentro else "{ruta}-{entorno}")).strip()
    for ent in ENTORNOS:
        if not CONTENEDOR.match(contenedor.replace("{entorno}", ent).replace("{ruta}", ruta)):
            raise Error(f"contenedor no válido: '{contenedor}' (p. ej. {ruta}-{{entorno}})")
    try:
        puerto = int(m.get("puerto", 8000))
    except (TypeError, ValueError):
        raise Error("puerto no válido") from None
    if not 1 <= puerto <= 65535:
        raise Error("puerto no válido")
    prefijo = m.get("prefijo", "quitar")
    if prefijo not in ("quitar", "conservar"):
        raise Error("prefijo: 'quitar' (la app recibe /...) o 'conservar' (recibe /<ruta>/...)")
    entrada = m.get("entrada", "servidor")
    if entrada not in ("servidor", "propia"):
        raise Error("entrada: 'servidor' (la ruta la pone el servidor) o 'propia'")
    version = str(m.get("version", "version/")).strip().lstrip("/")
    if not CAMINO.match(version):
        raise Error(f"camino de la versión no válido: '{version}'")
    # su icono en la portada: un fichero de la propia app (p. ej. img/logo.png), dentro de su ruta
    icono = str(m.get("icono") or "").strip().lstrip("/")
    if icono and (not CAMINO.match(icono) or ".." in icono or icono.endswith("/")):
        raise Error(f"icono no válido: '{icono}' (un fichero de la app, p. ej. img/logo.png)")
    buscadores = m.get("buscadores", True)
    if not isinstance(buscadores, bool):
        raise Error("buscadores: true (su dominio propio se puede indexar) o false")
    d = m.get("despliegue") or {}
    if not isinstance(d, dict):
        raise Error("despliegue tiene que ser un objeto")
    tipo = d.get("tipo", "workflow" if (d.get("workflow") or repo) else "ninguno")
    desp: dict = {"tipo": tipo}
    if tipo == "workflow":
        desp["repo"] = str(d.get("repo") or repo).strip()
        desp["workflow"] = str(d.get("workflow", "")).strip()
        desp["rama"] = str(d.get("rama") or "main").strip()
        desp["campo_entorno"] = str(d.get("campo_entorno") or "entorno").strip()
        desp["campo_version"] = str(d.get("campo_version") or "version").strip()
        desp["anterior"] = bool(d.get("anterior", False))
        if not REPO.match(desp["repo"]):
            raise Error(f"repositorio no válido: '{desp['repo']}' (usuario/nombre)")
        if not WORKFLOW.match(desp["workflow"]):
            raise Error(f"workflow no válido: '{desp['workflow']}' (el fichero de .github/workflows)")
        if not RAMA.match(desp["rama"]):
            raise Error("rama no válida")
        if not (CAMPO.match(desp["campo_entorno"]) and CAMPO.match(desp["campo_version"])) \
                or desp["campo_entorno"] == desp["campo_version"]:
            raise Error("los campos del workflow: letras, números, _ o -, y distintos")
    elif tipo == "servidor":
        desp["imagen"] = str(d.get("imagen", "")).strip().lower()
        if not IMAGEN.match(desp["imagen"]) or ":" in desp["imagen"]:
            raise Error(f"imagen no válida: '{desp['imagen']}' (sin versión, p. ej. ghcr.io/usuario/app)")
        try:
            # el registro guarda "memoria" (ya validada): al releerlo vale igual que memoria_mb
            desp["memoria"] = int(str(d.get("memoria_mb", d.get("memoria", 512))))
        except ValueError:
            raise Error("memoria_mb no válida") from None
        if not 64 <= desp["memoria"] <= 4096:
            raise Error("memoria_mb entre 64 y 4096")
        if entrada != "servidor":
            raise Error("una app que despliega el servidor tiene entrada 'servidor'")
    elif tipo != "ninguno":
        raise Error(f"despliegue.tipo no válido: '{tipo}' (workflow, servidor o ninguno)")
    kc = m.get("keycloak") or {}
    cliente = str(kc.get("cliente", "") if isinstance(kc, dict) else "").strip()
    if cliente and not CONTENEDOR.match(cliente.replace("{entorno}", "dev").replace("{ruta}", ruta)):
        raise Error(f"cliente de Keycloak no válido: '{cliente}' (p. ej. {ruta}-{{entorno}})")
    if tipo == "servidor" and not cliente:
        cliente = f"{dentro}-{{ruta}}-{{entorno}}" if dentro else "{ruta}-{entorno}"
    # su propia pagina de login (un tema de Keycloak que genera el servidor) y su app de movil
    lg = m.get("login") or {}
    if not isinstance(lg, dict):
        raise Error("login tiene que ser un objeto: titulo, lema, color y logo")
    login: dict = {}
    if lg:
        login["titulo"] = str(lg.get("titulo") or nombre).strip()
        if not NOMBRE.match(login["titulo"]):
            raise Error(f"login.titulo no válido: '{login['titulo']}'")
        lema = str(lg.get("lema") or "").strip()
        if lema and not re.match(r"^[\w .,()¿?¡!-]{1,80}\Z", lema):
            raise Error("login.lema no válido (letras, números y .,()¿?¡!-; hasta 80)")
        color = str(lg.get("color") or "").strip()
        if color and not COLOR.match(color):
            raise Error(f"login.color no válido: '{color}' (p. ej. #1D4F7A)")
        logo = str(lg.get("logo") or "").strip().lstrip("/")
        if logo and (not CAMINO.match(logo) or ".." in logo or logo.endswith("/")):
            raise Error(f"login.logo no válido: '{logo}' (un fichero de la app, p. ej. img/logo.svg)")
        login.update({k: v for k, v in (("lema", lema), ("color", color), ("logo", logo)) if v})
    mv = m.get("movil") or {}
    if not isinstance(mv, dict):
        raise Error("movil tiene que ser un objeto: esquema")
    movil: dict = {}
    if mv:
        esquema = str(mv.get("esquema") or "").strip().lower()
        if not ESQUEMA.match(esquema):
            raise Error(f"movil.esquema no válido: '{esquema}' (p. ej. brokkrcitas)")
        movil["esquema"] = esquema
    if (login or movil) and not cliente:
        raise Error("login y movil necesitan un cliente de Keycloak (keycloak.cliente)")
    if principal and tipo != "ninguno":
        raise Error("una app principal no se despliega: se despliegan sus subapps")
    if dentro:
        entrada = "servidor"   # la ruta de una subapp siempre la pone el servidor
    estandar = str(m.get("estandar") or "aviso").strip()
    if estandar not in ESTANDAR_MODOS:
        raise Error(f"estandar no válido: '{estandar}' (aviso o bloqueo)")
    m2 = {"ruta": ruta, "nombre": nombre, "grupo": grupo, "contenedor": contenedor, "puerto": puerto,
          "prefijo": prefijo, "entrada": entrada, "version": version, "despliegue": desp,
          "keycloak": {"cliente": cliente} if cliente else {}}
    if estandar != "aviso":
        m2["estandar"] = estandar
    if principal:
        m2["principal"] = True
    if dentro:
        m2["dentro"] = dentro
    if icono:
        m2["icono"] = icono
    if not buscadores:
        m2["buscadores"] = False
    if login:
        m2["login"] = login
    if movil:
        m2["movil"] = movil
    return m2


def nombre_de(plantilla: str, ruta: str, ent: str) -> str:
    return plantilla.replace("{ruta}", ruta).replace("{entorno}", ent)


# ── registro: las apps dadas de alta ─────────────────────────────────────────

# Lo que se guarda de una app ademas de su manifiesto (y se conserva al releerlo):
#   dominio        PRO en su dominio (una app suelta o una principal con sus subapps)
#   contenedores   {entorno: contenedor} si en un entorno se llama distinto (lo que ya habia)
#   tambien        {entorno: nombre} otro nombre de red que toma en ese entorno: la direccion de una
#                  instalacion anterior a la que otras apps ya llaman (solo apps que despliega el servidor)
#   direcciones    {entorno: ruta} por donde se entra en ese entorno si no es por su ruta. Solo cambia lo que
#                  se ve: id, contenedor, datos y cliente de Keycloak siguen siendo los de su ruta
#   grupos_extra   mas grupos que la ven (sin /DEV/ ni /PRO/)
#   copias         [entorno] donde se hace cada noche una copia cifrada de sus datos
#   ocultas        [entorno] donde no sale en la portada (su direccion sigue funcionando)
#   tema, logo     (principal) tema de Keycloak y logo de su portada en su dominio
#   redirigir      (principal) {ruta: destino} rutas viejas de su dominio
#   npm_antes      (principal) a donde iba su dominio antes (para volver atras)
CONSERVAR = ("dominio", "contenedores", "tambien", "direcciones", "grupos_extra", "tema", "logo", "color", "color_cabecera", "redirigir", "npm_antes",
             "ocultas", "copias")


def id_app(m: dict) -> str:
    """Una app se llama por su ruta; una subapp, principal.ruta (p. ej. spsil.tareas)."""
    return f"{m['dentro']}.{m['ruta']}" if m.get("dentro") else m["ruta"]


def _limpiar_extra(datos: dict) -> dict:
    """Lo guardado que no cuadra no se usa (lo puede haber tocado alguien a mano)."""
    cont = datos.get("contenedores") if isinstance(datos.get("contenedores"), dict) else {}
    datos["contenedores"] = {e: v for e, v in cont.items() if e in ENTORNOS and isinstance(v, str) and CONTENEDOR.match(v)}
    tam = datos.get("tambien") if isinstance(datos.get("tambien"), dict) else {}
    datos["tambien"] = {e: v for e, v in tam.items() if e in ENTORNOS and isinstance(v, str) and CONTENEDOR.match(v)}
    dirs = datos.get("direcciones") if isinstance(datos.get("direcciones"), dict) else {}
    datos["direcciones"] = {e: v for e, v in dirs.items() if e in ENTORNOS and isinstance(v, str) and RUTA.match(v) and v not in RESERVADAS}
    ge = datos.get("grupos_extra") if isinstance(datos.get("grupos_extra"), list) else []
    datos["grupos_extra"] = [g for g in ge if isinstance(g, str) and GRUPO.match(g)][:8]
    oc = datos.get("ocultas") if isinstance(datos.get("ocultas"), list) else []
    datos["ocultas"] = [e for e in ENTORNOS if e in oc]
    co = datos.get("copias") if isinstance(datos.get("copias"), list) else []
    datos["copias"] = [e for e in ENTORNOS if e in co]
    red = datos.get("redirigir") if isinstance(datos.get("redirigir"), dict) else {}
    datos["redirigir"] = {r: d for r, d in red.items() if RUTA.match(str(r)) and r not in ("ajustes", "portada")
                          and isinstance(d, str) and DESTINO.match(d)}
    datos["dominio"] = datos.get("dominio") if isinstance(datos.get("dominio"), str) and DOMINIO.match(datos.get("dominio") or "") else ""
    datos["tema"] = datos.get("tema") if isinstance(datos.get("tema"), str) and CONTENEDOR.match(datos.get("tema") or "") else ""
    datos["logo"] = datos.get("logo") if isinstance(datos.get("logo"), str) and ESTATICO.match(datos.get("logo") or "") else ""
    for k in ("color", "color_cabecera"):
        datos[k] = datos[k] if isinstance(datos.get(k), str) and COLOR.match(datos[k]) else ""
    return datos


def registro() -> dict:
    """{id: datos} de las apps dadas de alta (registro/<id>.json)."""
    apps = {}
    for f in sorted((DIR / "registro").glob("*.json")):
        try:
            datos = json.loads(f.read_text(encoding="utf-8"))
            m = validar_manifiesto(datos.get("manifiesto", {}), datos.get("repo", ""))
        except (ValueError, Error) as e:
            log(f"aviso: {f.name} no vale ({e}); no se usa")
            continue
        if id_app(m) != f.stem:
            continue
        datos["manifiesto"] = m
        apps[f.stem] = _limpiar_extra(datos)
    # una subapp sin su principal no va a ningun sitio
    return {k: d for k, d in apps.items()
            if not d["manifiesto"].get("dentro") or apps.get(d["manifiesto"]["dentro"], {}).get("manifiesto", {}).get("principal")}


def guardar_registro(m: dict, repo: str = "", origen: str = "panel", **extra) -> None:
    ida = id_app(m)
    previo = {}
    try:
        previo = json.loads((DIR / "registro" / f"{ida}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    datos = {**{k: v for k, v in previo.items() if k in CONSERVAR}, **extra,
             "manifiesto": m, "repo": repo, "origen": origen, "fecha": ahora()}
    escribir(DIR / "registro" / f"{ida}.json", json.dumps(datos, ensure_ascii=False, indent=2) + "\n")


# ── donde va cada app en cada entorno ────────────────────────────────────────

def principal_de(reg: dict, datos: dict) -> dict | None:
    d = datos["manifiesto"].get("dentro")
    return reg.get(d) if d else None


def en_su_dominio(reg: dict, datos: dict, ent: str) -> str:
    """El dominio por el que se entra a la app en ese entorno, si no es el del entorno."""
    m = datos["manifiesto"]
    if ent != "pro" or not (m.get("principal") or m.get("dentro")):
        return ""   # una app suelta con dominio propio sigue tambien en pro.../<ruta>/
    p = principal_de(reg, datos)
    return (p or datos).get("dominio", "")


def camino(reg: dict, datos: dict, ent: str) -> str:
    """Su ruta: /tareas (o la direccion que se le haya puesto en ese entorno); una subapp,
    /spsil/tareas (o /tareas en el dominio de su principal)."""
    m = datos["manifiesto"]
    if en_su_dominio(reg, datos, ent):
        return "" if m.get("principal") else f"/{m['ruta']}"
    if m.get("dentro"):
        return f"/{m['dentro']}/{m['ruta']}"
    return f"/{direccion_en(datos, ent) or m['ruta']}"


def direccion_en(datos: dict, ent: str) -> str:
    """La direccion puesta a mano en ese entorno ('' si entra por su ruta). Solo en apps sueltas
    cuya entrada pone el servidor."""
    m = datos["manifiesto"]
    if m.get("dentro") or m.get("principal") or m["entrada"] != "servidor":
        return ""
    v = (datos.get("direcciones") or {}).get(ent, "")
    return "" if v == m["ruta"] else v


def contenedor_en(datos: dict, ent: str) -> str:
    m = datos["manifiesto"]
    return datos.get("contenedores", {}).get(ent) or nombre_de(m["contenedor"], m["ruta"], ent)


def grupos_app(c: dict, reg: dict, datos: dict, ent: str, suelto: str = "") -> list:
    """Los grupos (camino entero, sin la / del principio) que la ven en ese entorno.
    Igual para todo el servidor: una app, /DEV/<Grupo>; una subapp,
    /DEV/<Principal>/<Grupo> (y /PRO/... en PRO, este o no en su dominio)."""
    m = datos["manifiesto"]
    nombres = [g for g in dict.fromkeys([m["grupo"] or suelto, *datos.get("grupos_extra", [])]) if g and GRUPO.match(g)]
    p = principal_de(reg, datos)
    if p is None:
        return [f"{ent.upper()}/{g}" for g in nombres]
    pg = p["manifiesto"]["grupo"] or p["manifiesto"]["nombre"]
    pg = pg if GRUPO.match(pg) else p["manifiesto"]["ruta"]
    return [f"{ent.upper()}/{pg}/{g}" for g in nombres]


def subapps(reg: dict, ruta_principal: str) -> dict:
    return {k: d for k, d in reg.items() if d["manifiesto"].get("dentro") == ruta_principal}


# ── apps de la entrada de antes (las rutas que escribe cada app) ────────────
# Hasta que una app pase a su manifiesto, su .conf de la carpeta de antes
# (LEGADO/<ENT>/apps/*.conf, con "# app:", "# salud:" y "# grupo:") se copia
# tal cual a entrada/<ENT>/legado/.

def grupos_sueltos() -> dict:
    """ruta -> grupo (sin DEV/ ni PRO/), de 'servidor grupo' o de la portada de antes."""
    g = {}
    c = cfg()
    for f in ([legado(c) / "grupos"] if legado(c) else []) + [DIR / "grupos"]:
        if f.exists():
            for linea in f.read_text(encoding="utf-8").splitlines():
                partes = linea.split(None, 1)
                if len(partes) == 2 and RUTA.match(partes[0]) and GRUPO.match(partes[1].strip()):
                    g[partes[0]] = partes[1].strip()
    return g


def apps_legado(ent: str) -> list[dict]:
    c = cfg()
    base = legado(c)
    if not base:
        return []
    salida = []
    for f in sorted((base / ent / "apps").glob("*.conf")):
        ruta = f.stem
        if not RUTA.match(ruta) or ruta in RESERVADAS:
            continue
        texto = f.read_text(encoding="utf-8", errors="replace")
        meta = {k: (re.search(rf"^# {k}: *(.+)$", texto, re.M) or [None, ""])[1].strip() for k in ("app", "salud", "grupo")}
        grupo = meta["grupo"].strip("/") if re.fullmatch(r"[A-Za-z0-9/ _.-]*", meta["grupo"]) else ""
        salud = meta["salud"] if CAMINO.match(meta["salud"]) else ""
        salida.append({"ruta": ruta, "nombre": re.sub(r"[<>\"';|$]", "", meta["app"])[:60] or ruta,
                       "salud": (salud or "version/").lstrip("/"), "grupo": grupo, "texto": texto})
    return salida


# ── la entrada (nginx) de cada entorno ───────────────────────────────────────

CABECERAS = """  proxy_http_version 1.1;
  proxy_set_header Host $host;
  proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
  proxy_set_header X-Forwarded-Proto $http_x_forwarded_proto;
  proxy_set_header X-Forwarded-Host $host;
  proxy_set_header Upgrade $http_upgrade;
  proxy_set_header Connection "upgrade";
"""


# Lo que sirve la entrada (pantallas de login, portadas, apps de DEV y PRO) no
# es para buscadores. Va en el server: lo heredan las locations sin add_header propio.
NO_INDEXAR = '  add_header X-Robots-Tag "noindex, nofollow" always;\n'


# Peticiones por IP. Holgado a proposito: una oficina entera sale por una sola IP
# y una pagina pide decenas de ficheros de golpe. Frena rafagas, no personas.
LIMITE_GENERAL = ("30r/s", 300)
LIMITE_ACCESO = ("2r/s", 40)       # las rutas de entrar
RUTAS_ACCESO = "entrar|login|acceso|auth|token|sesion"


def conf_limites() -> str:
    """Limite de peticiones por IP, para todo lo que sirve la entrada (429 si se pasa).
    La IP es la que ve Nginx Proxy Manager (X-Real-IP, que el siempre reescribe): el
    X-Forwarded-For lo puede empezar el visitante. Lo que venga con una IP privada
    (otro contenedor, o el proxy si no dijera quien es) no se limita: si no, todos los
    visitantes contarian como uno."""
    (ritmo, rafaga), (ritmo_acceso, rafaga_acceso) = LIMITE_GENERAL, LIMITE_ACCESO
    return f"""# Limite de peticiones por IP (lo escribe servidor.py; LIMITES_EN en servidor.env)
set_real_ip_from 10.0.0.0/8;
set_real_ip_from 172.16.0.0/12;
set_real_ip_from 192.168.0.0/16;
real_ip_header X-Real-IP;
geo $ip_privada {{
  default 0;
  127.0.0.0/8 1;
  10.0.0.0/8 1;
  172.16.0.0/12 1;
  192.168.0.0/16 1;
  ::1/128 1;
  fc00::/7 1;
}}
map $ip_privada $limite_general {{
  0 $binary_remote_addr;
  default "";
}}
map $uri $limite_acceso {{
  "~*/({RUTAS_ACCESO})(/|$)" $limite_general;
  default "";
}}
limit_req_zone $limite_general zone=general:5m rate={ritmo};
limit_req_zone $limite_acceso zone=acceso:5m rate={ritmo_acceso};
limit_req zone=general burst={rafaga} nodelay;
limit_req zone=acceso burst={rafaga_acceso} nodelay;
limit_req_status 429;
"""


def conf_default(ent: str) -> str:
    """La portada (/) y Ajustes (/ajustes/) van al panel; X-Entorno la pone
    esta entrada (el navegador no puede cambiarla). Cada app, en su ruta."""
    return f"""# Entrada del entorno {ent.upper()} (la escribe servidor.py: no la cambies a mano)
server {{
  listen 80 default_server;
  client_max_body_size 50m;
  resolver 127.0.0.11 valid=10s ipv6=off;
{NO_INDEXAR}  error_page 502 503 504 /no-disponible.html;
  location = /no-disponible.html {{ root /etc/nginx/conf.d/html; internal; }}
  location = / {{
    set $panel http://{PANEL}:8000;
    proxy_pass $panel/portada/;
{CABECERAS}    proxy_set_header X-Entorno {ent};
  }}
  location = /portada/ {{ return 302 /; }}
  location = /ajustes {{ return 308 /ajustes/; }}
  location /ajustes/ {{
    set $panel http://{PANEL}:8000;
    proxy_pass $panel;
{CABECERAS}    proxy_set_header X-Entorno {ent};
  }}
  include /etc/nginx/conf.d/apps/*.conf;
  include /etc/nginx/conf.d/legado/*.conf;
}}
""".replace("\n  proxy_", "\n    proxy_")


def conf_app(m: dict, ent: str, ruta: str = "", contenedor: str = "") -> str:
    """La app en su camino (ruta: 'tareas' o 'spsil/tareas')."""
    ruta = ruta or m["ruta"]
    destino = f"{contenedor or nombre_de(m['contenedor'], m['ruta'], ent)}:{m['puerto']}"
    quitar = f"  rewrite ^/{ruta}/(.*)$ /$1 break;\n" if m["prefijo"] == "quitar" else ""
    return f"""# app: {m['nombre']}
# creada-por: servidor
location = /{ruta} {{ return 308 /{ruta}/; }}
location /{ruta}/ {{
  set $destino {destino};
{quitar}  proxy_pass http://$destino;
{CABECERAS}  proxy_set_header X-Forwarded-Prefix /{ruta};
  proxy_read_timeout 300s;
}}
"""


def conf_ruta_vieja(m: dict, ent: str, nueva: str, contenedor: str) -> str:
    """Su ruta de siempre cuando se entra por otra direccion: las paginas llevan a la nueva y la API
    sigue contestando ahi, porque muchos programas no siguen una redireccion al mandar datos. Las
    redirecciones son temporales: si se vuelve a la ruta, ningun navegador se queda con la otra."""
    r = m["ruta"]
    quitar = f"  rewrite ^/{r}/(.*)$ /$1 break;\n" if m["prefijo"] == "quitar" else ""
    return f"""# la direccion de antes
location = /{r} {{ absolute_redirect off; return 307 /{nueva}/; }}
location /{r}/ {{
  absolute_redirect off;
  rewrite ^/{r}/(.*)$ /{nueva}/$1 redirect;
}}
location /{r}/api/ {{
  set $destino {contenedor}:{m['puerto']};
{quitar}  proxy_pass http://$destino;
{CABECERAS}  proxy_set_header X-Forwarded-Prefix /{r};
  proxy_read_timeout 300s;
}}
"""


def conf_principal(datos: dict, ent: str) -> str:
    """La portada de una app principal en /<ruta>/ (el panel, solo con sus subapps).
    Si en PRO ya tiene su dominio, /<ruta>/... lleva alli."""
    m = datos["manifiesto"]
    r = m["ruta"]
    if ent == "pro" and datos.get("dominio"):
        return f"""# app principal: {m['nombre']} (en su dominio)
location = /{r} {{ return 301 https://{datos['dominio']}/; }}
location /{r}/ {{ rewrite ^/{r}/(.*)$ https://{datos['dominio']}/$1 permanent; }}
"""
    return f"""# app principal: {m['nombre']}
location = /{r} {{ return 308 /{r}/; }}
location = /{r}/ {{
  set $panel http://{PANEL}:8000;
  proxy_pass $panel/portada/;
{CABECERAS}  proxy_set_header X-Entorno {ent};
  proxy_set_header X-Principal {r};
}}
"""


def conf_dominio_principal(reg: dict, datos: dict) -> str:
    """El dominio de una app principal (PRO): su portada en /, sus subapps en
    /<ruta>/, el login de su portada, sus ficheros fijos y sus rutas viejas."""
    m = datos["manifiesto"]
    r, dom = m["ruta"], datos["dominio"]
    def panel(camino: str, destino: str, reescribir: str = "") -> str:
        # con variable en proxy_pass, una URI ahi sustituye la peticion entera:
        # para un prefijo (/marca/) se reescribe antes
        return f"""  location {camino} {{
    set $panel http://{PANEL}:8000;
{reescribir}    proxy_pass $panel{destino};
{CABECERAS}    proxy_set_header X-Entorno pro;
    proxy_set_header X-Principal {r};
  }}
"""
    partes = [panel("= /", "/portada/"), "  location = /portada/ { return 302 /; }\n",
              "  location = /ajustes { return 308 /ajustes/; }\n", panel("/ajustes/", "")]
    for f in estaticos(r):
        partes.append(panel(f"= /{f}", f"/ajustes/estaticos/{r}/{f}"))
    for carpeta in CARPETAS_FIJAS:
        if (DIR / "estado" / "estaticos" / r / carpeta).is_dir():
            partes.append(panel(f"/{carpeta}/", "", f"    rewrite ^/{carpeta}/(.*)$ /ajustes/estaticos/{r}/{carpeta}/$1 break;\n"))
    for ruta, dest in sorted(datos.get("redirigir", {}).items()):
        if re.fullmatch(r"https://[a-z0-9.-]+", dest):   # a otro dominio: con el camino entero (/auth/... -> users.../auth/...)
            partes.append(f"  location /{ruta} {{ return 301 {dest}$request_uri; }}\n")
        else:
            partes.append(f"  location = /{ruta} {{ return 301 {dest}; }}\n  location /{ruta}/ {{ return 301 {dest}; }}\n")
    for sub in sorted(subapps(reg, r).values(), key=lambda d: d["manifiesto"]["ruta"]):
        sm = sub["manifiesto"]
        partes.append("".join("  " + l + "\n" if l else "\n"
                              for l in conf_app(sm, "pro", sm["ruta"], contenedor_en(sub, "pro")).splitlines()))
    return f"""# {m['nombre']} de PRO en su dominio (servidor.py)
server {{
  listen 80;
  server_name {dom};
  client_max_body_size 50m;
  resolver 127.0.0.11 valid=10s ipv6=off;
{NO_INDEXAR}  error_page 502 503 504 /no-disponible.html;
  location = /no-disponible.html {{ root /etc/nginx/conf.d/html; internal; }}
{"".join(partes)}}}
""".replace("\n  proxy_", "\n    proxy_") + conf_www(dom)


def estaticos(ruta: str) -> list:
    """Los ficheros fijos (logo...) de la portada de una app principal: estado/estaticos/<ruta>/."""
    base = DIR / "estado" / "estaticos" / ruta
    return sorted(f.name for f in base.glob("*") if f.is_file() and ESTATICO.match(f.name)) if base.is_dir() else []


def conf_www(dom: str) -> str:
    """www.<dominio> redirige al dominio sin www, con la misma ruta. Nginx Proxy
    Manager suele llevar los dos nombres en el mismo host: al apuntarlo a la
    entrada de PRO, el www tambien llega aqui y no debe quedarse sin respuesta."""
    if dom.startswith("www."):
        return ""
    return f"""
server {{
  listen 80;
  server_name www.{dom};
  return 301 https://{dom}$request_uri;
}}
"""


def conf_dominio(m: dict, dom: str) -> str:
    """Un dominio propio (solo PRO): la app entera en / de ese dominio. Fuera de
    los buscadores si su manifiesto lo pide ("buscadores": false) o si cuelga del
    dominio del propio servidor (es_interno)."""
    destino = f"{nombre_de(m['contenedor'], m['ruta'], 'pro')}:{m['puerto']}"
    indexar = "" if m.get("buscadores", True) and not es_interno(cfg(), dom) else NO_INDEXAR
    return f"""# {m['nombre']} en su dominio propio (servidor.py)
server {{
  listen 80;
  server_name {dom};
  client_max_body_size 50m;
  resolver 127.0.0.11 valid=10s ipv6=off;
{indexar}  error_page 502 503 504 /no-disponible.html;
  location = /no-disponible.html {{ root /etc/nginx/conf.d/html; internal; }}
  location / {{
    set $destino {destino};
    proxy_pass http://$destino;
{CABECERAS}    proxy_set_header X-Forwarded-Prefix "";
    proxy_read_timeout 300s;
  }}
}}
""".replace("\n  proxy_", "\n    proxy_") + conf_www(dom)


def pagina_no_disponible(ent: str) -> str:
    return f"""<!doctype html><html lang="es"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>No disponible · {ent.upper()}</title>
<style>
:root{{--fondo:#f4f6fb;--texto:#111827;--suave:#6b7280;--acento:#2563eb}}
@media (prefers-color-scheme:dark){{:root{{--fondo:#0b1020;--texto:#e5e7eb;--suave:#9ca3af;--acento:#60a5fa}}}}
body{{margin:0;min-height:100vh;font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--fondo);color:var(--texto)}}
main{{max-width:520px;margin:12vh auto 0;padding:0 20px;text-align:center}}
.ico{{margin:0 auto 20px;width:56px;height:56px;border-radius:14px;display:grid;place-items:center;font-weight:700;font-size:26px;color:#fff;background:linear-gradient(135deg,#2563eb,#7c3aed)}}
p{{color:var(--suave)}} a{{color:var(--acento)}}
.boton{{display:inline-block;margin-top:16px;padding:10px 18px;border-radius:10px;background:var(--acento);color:#fff;text-decoration:none;font-weight:600}}
</style>
<main><div class="ico">!</div><h1>Esta aplicación no está disponible</h1>
<p>Puede que se esté actualizando o que aún no tenga ninguna versión en {ent.upper()}. Prueba otra vez en unos segundos.</p>
<a class="boton" href="javascript:location.reload()">Reintentar</a><p><a href="/">Volver al inicio</a></p></main></html>
"""


def ficheros_entrada(ent: str) -> dict:
    """Todo lo que lleva la carpeta entrada/<ENT>/: {camino relativo: texto}."""
    reg = registro()
    f = {"default.conf": conf_default(ent), "html/no-disponible.html": pagina_no_disponible(ent)}
    if ent in cfg()["_limites"]:
        f["00-limites.conf"] = conf_limites()
    for ida, datos in reg.items():
        m = datos["manifiesto"]
        if m.get("principal"):
            f[f"apps/{ida}.conf"] = conf_principal(datos, ent)
            if ent == "pro" and datos.get("dominio"):
                f[f"dominio-{ida}.conf"] = conf_dominio_principal(reg, datos)
        elif m.get("dentro"):
            if not en_su_dominio(reg, datos, ent):   # si no, va en el server del dominio
                f[f"apps/{ida}.conf"] = conf_app(m, ent, camino(reg, datos, ent).lstrip("/"), contenedor_en(datos, ent))
        else:
            if m["entrada"] == "servidor":
                cont, nueva = contenedor_en(datos, ent), direccion_en(datos, ent)
                f[f"apps/{ida}.conf"] = conf_app(m, ent, nueva, cont) + (conf_ruta_vieja(m, ent, nueva, cont) if nueva else "")
            if ent == "pro" and datos.get("dominio"):
                f[f"dominio-{ida}.conf"] = conf_dominio({**m, "contenedor": contenedor_en(datos, "pro")}, datos["dominio"])
    propias_servidor = {r for r, d in reg.items() if d["manifiesto"]["entrada"] == "servidor"}
    for a in apps_legado(ent):
        if a["ruta"] not in propias_servidor:
            f[f"legado/{a['ruta']}.conf"] = a["texto"]
    return f


def _leer_carpeta(base: Path) -> dict:
    return {str(p.relative_to(base)): p.read_text(encoding="utf-8", errors="replace")
            for p in base.rglob("*") if p.is_file()}


def _volcar(base: Path, ficheros: dict) -> None:
    """Deja la carpeta exactamente con esos ficheros (sin cambiar la carpeta
    en si: nginx la tiene montada)."""
    base.mkdir(parents=True, exist_ok=True)
    for sub in ("apps", "legado", "html"):
        (base / sub).mkdir(exist_ok=True)
    for p in list(base.rglob("*")):
        if p.is_file() and str(p.relative_to(base)) not in ficheros:
            p.unlink()
    for rel, texto in ficheros.items():
        escribir(base / rel, texto)


def nginx_valida(base: Path) -> None:
    """nginx -t con esa carpeta, en un contenedor de usar y tirar. En la red
    del proxy si existe: una ruta de antes puede nombrar su contenedor sin
    variable y nginx lo busca al arrancar."""
    red = cfg()["RED_PROXY"]
    if subprocess.run(["docker", "network", "inspect", red], capture_output=True).returncode != 0:
        red = "none"
    run(["docker", "run", "--rm", "--network", red, "-v", f"{base}:/etc/nginx/conf.d:ro",
         IMAGEN_NGINX, "nginx", "-t", "-q"], timeout=120)


_RECHAZADAS: dict = {}   # entorno -> configuracion que nginx no acepto (para no reintentarla cada 3 s)


def aplicar_entrada(ent: str, forzar_recarga: bool = False) -> bool:
    """Pone la configuracion que toca; si nginx no la acepta, deja la de antes."""
    base = DIR / "entrada" / ent
    nuevos = ficheros_entrada(ent)
    antes = _leer_carpeta(base) if base.exists() else {}
    if antes == nuevos and not forzar_recarga:
        return False
    huella = hash(json.dumps(nuevos, sort_keys=True))
    if _RECHAZADAS.get(ent) == huella and not forzar_recarga:
        return False   # ya se probo y nginx no la quiso: hasta que cambie algo
    _volcar(base, nuevos)
    try:
        nginx_valida(base)
    except Error as e:
        _volcar(base, antes)
        _RECHAZADAS[ent] = huella
        raise Error(f"{ent}: nginx no acepta la configuración nueva; sigue la de antes.\n{e}") from None
    _RECHAZADAS.pop(ent, None)
    r = subprocess.run(["docker", "exec", f"entrada-{ent}", "nginx", "-s", "reload"], capture_output=True, text=True)
    if r.returncode != 0:
        log(f"aviso: {ent}: nginx -s reload falló: {(r.stderr or '').strip()[-200:]}")
    log(f"{ent}: entrada actualizada")
    return True


# Sin esto Docker guarda los registros de cada contenedor sin limite de tamano.
# Se nota cuando el contenedor se vuelve a crear (al desplegar), no antes.
REGISTROS = """    logging:
      driver: json-file
      options: {max-size: 10m, max-file: "5"}
"""


def compose_entrada(c: dict) -> Path:
    servicios = "".join(f"""  {ent}:
    image: {IMAGEN_NGINX}
    container_name: entrada-{ent}
    restart: unless-stopped
    mem_limit: 64m
{REGISTROS}    volumes:
      - ./{ent}:/etc/nginx/conf.d:ro
    networks:
      proxy:
        aliases: [entrada-{ent}]
""" for ent in c["_gestionados"])
    p = DIR / "entrada" / "docker-compose.yml"
    escribir(p, f"""# Entradas de los entornos que lleva el servidor (lo escribe servidor.py)
name: servidor-entrada
services:
{servicios or '  {}'}
networks:
  proxy:
    name: {c['RED_PROXY']}
    external: true
""")
    return p


# ── bloqueo automatico de escaneos (fail2ban) ────────────────────────────────
# Lee los registros de acceso de Nginx Proxy Manager, que es el mismo para DEV y
# PRO: por eso no se pone solo, hay que pedirlo (servidor escaneos poner).

FAIL2BAN = Path("/etc/fail2ban")
F2B = "servidor-escaneos"
LOGS_PROXY = "/opt/apps/proxy/data/logs"
REDES_PROPIAS = "127.0.0.0/8 ::1 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16"
# lo que nadie pide navegando. Solo en el camino, no en los parametros
RUTAS_ESCANEO = (r"\.(?:env|git|aws|ssh|svn|hg|htpasswd|vscode)\b|wp-login\.php|wp-admin\b|wp-config|"
                 r"xmlrpc\.php|wlwmanifest\.xml|phpmyadmin\b|phpinfo|vendor/phpunit|cgi-bin/")


def conf_escaneos(c: dict) -> dict:
    """{fichero: texto} para fail2ban. Se corta en DOCKER-USER, por donde pasa lo que
    va a los contenedores (las reglas de ufw no lo ven), y solo 80 y 443: el SSH no
    se toca nunca, asi que un bloqueo no deja a nadie sin entrar al servidor."""
    permitidas = c.get("IPS_PERMITIDAS", "").replace(",", " ").split()
    for ip in permitidas:
        try:
            ipaddress.ip_network(ip, strict=False)
        except ValueError:
            raise Error(f"IPS_PERMITIDAS: '{ip}' no es una IP ni una red") from None
    logs = c.get("LOGS_PROXY") or LOGS_PROXY
    if not re.fullmatch(r"/[A-Za-z0-9._/-]{1,200}", logs):
        raise Error(f"LOGS_PROXY no válido: '{logs}'")
    # Dos formatos: el de los hosts (cache, estado de la app y estado) y el del registro
    # de quien llega sin dominio (solo el estado). Ahi no hay ninguna app: vale cualquiera.
    return {f"filter.d/{F2B}.conf": rf"""# Lo escribe servidor.py: no lo cambies a mano
[Definition]
failregex = ^\s*(?:\S+ \S+ (?!2|304)\d{{3}}|\d{{3}}) - \S+ \S+ \S+ "/(?i:[^"?]*/)?(?i:{RUTAS_ESCANEO})[^"]*" \[Client <HOST>\]
ignoreregex =
datepattern = ^\[%%d/%%b/%%Y:%%H:%%M:%%S %%z\]
""", f"jail.d/{F2B}.conf": f"""# Lo escribe servidor.py: no lo cambies a mano
[sshd]
# el SSH solo acepta claves; bloquear aqui solo podria dejar fuera a quien si entra
enabled = false

[{F2B}]
enabled = true
backend = auto
filter = {F2B}
logpath = {logs}/proxy-host-*_access.log
          {logs}/fallback_http_access.log
ignoreip = {" ".join([REDES_PROPIAS, *permitidas])}
maxretry = 3
findtime = 10m
bantime = 1h
bantime.increment = true
bantime.maxtime = 1w
action = iptables-multiport[name={F2B}, chain=DOCKER-USER, port="80,443", protocol=tcp, blocktype=DROP]
"""}


def escaneos(orden: str) -> None:
    ficheros = conf_escaneos(cfg())
    if orden == "estado":
        print(run(["fail2ban-client", "status", F2B]) if shutil.which("fail2ban-client") else "sin poner")
    elif orden == "quitar":
        if shutil.which("fail2ban-client"):
            run(["systemctl", "disable", "--now", "fail2ban"])   # al parar suelta todos los bloqueos
        for rel in ficheros:
            (FAIL2BAN / rel).unlink(missing_ok=True)
        log("bloqueo de escaneos quitado")
    elif orden == "poner":
        # la configuracion va antes que el paquete: al instalarse ya arranca con ella
        for rel, texto in ficheros.items():
            escribir(FAIL2BAN / rel, texto)
        try:
            if not shutil.which("fail2ban-client"):
                run(["apt-get", "install", "-y", "-q", "fail2ban"], timeout=600)
            run(["fail2ban-client", "-t"])
            run(["systemctl", "enable", "fail2ban"])
            run(["systemctl", "restart", "fail2ban"])
        except Error:
            for rel in ficheros:
                (FAIL2BAN / rel).unlink(missing_ok=True)
            subprocess.run(["systemctl", "disable", "--now", "fail2ban"], capture_output=True)
            raise
        log("bloqueo de escaneos puesto (para DEV y PRO)")
    else:
        raise Error("servidor escaneos poner | quitar | estado")


# ── catalogo para el panel ───────────────────────────────────────────────────

def sin_version(ida: str, m: dict, ent: str) -> bool:
    """La despliega el servidor y en ese entorno aun no se ha puesto ninguna version: no hay nada que abrir."""
    return m["despliegue"]["tipo"] == "servidor" and not leer_env(_dir_app(ida, ent) / ".env").get("VERSION", "")


def catalogo() -> dict:
    c = cfg()
    reg = registro()
    sueltos = grupos_sueltos()
    entradas = {}
    for ent in ENTORNOS:
        lista, vistas = [], set()
        legado_ent = {a["ruta"]: a for a in apps_legado(ent)}
        for ida, datos in reg.items():
            m = datos["manifiesto"]
            if not m.get("dentro") and not m.get("principal") and m["entrada"] == "propia" and m["ruta"] not in legado_ent:
                continue   # su ruta aun no existe en este entorno
            gs = grupos_app(c, reg, datos, ent, "" if m.get("dentro") else sueltos.get(m["ruta"], ""))
            dom = en_su_dominio(reg, datos, ent)
            lista.append({"ruta": m["ruta"], "id": ida, "nombre": m["nombre"], "salud": m["version"] or "version/",
                          "grupo": gs[0] if gs else "", "grupos": gs, "camino": camino(reg, datos, ent) + "/",
                          "host": dom or dominio(c, ent), "dentro": m.get("dentro", ""),
                          "principal": bool(m.get("principal")), "icono": m.get("icono", ""),
                          "oculta": ent in datos["ocultas"] or sin_version(ida, m, ent)})
            vistas.add(m["ruta"])
        for ruta, a in legado_ent.items():
            if ruta in vistas:
                continue
            # siempre bajo el entorno: un "# grupo: Lin-AI" suelto no puede valer
            # como el grupo raiz /Lin-AI (otro sistema) ni el de PRO en DEV
            g = a["grupo"] or sueltos.get(ruta, "")
            for pre in ("DEV/", "PRO/"):
                g = g.removeprefix(pre)
            grupo = f"{ent.upper()}/{g}" if g else ""
            lista.append({"ruta": ruta, "id": ruta, "nombre": a["nombre"], "salud": a["salud"], "grupo": grupo,
                          "grupos": [grupo] if grupo else [], "camino": f"/{ruta}/", "host": dominio(c, ent),
                          "dentro": "", "principal": False})
        entradas[ent] = sorted(lista, key=lambda x: x["nombre"].lower())
    apps = []
    for ida, datos in sorted(reg.items()):
        m = datos["manifiesto"]
        extra = {}
        if m["despliegue"]["tipo"] == "servidor":
            extra["versiones"] = {e: leer_env(_dir_app(ida, e) / ".env").get("VERSION", "") for e in ENTORNOS}
            extra["estandar_estado"] = {e: leer_estandar(ida, e) for e in ENTORNOS}
            extra["copias_estado"] = {e: leer_copia(ida, e) for e in datos["copias"]}
        apps.append({**m, "id": ida, "dentro": m.get("dentro", ""), "principal": bool(m.get("principal")),
                     "repo": datos.get("repo", ""), "origen": datos.get("origen", ""), "dominio": datos.get("dominio", ""),
                     "grupos_extra": datos["grupos_extra"], "ocultas": datos["ocultas"], "contenedores": {e: contenedor_en(datos, e) for e in ENTORNOS},
                     "tema": datos.get("tema", ""), "logo": datos.get("logo", ""),
                     "color": datos.get("color", ""), "color_cabecera": datos.get("color_cabecera", ""), "redirigir": datos.get("redirigir", {}),
                     "donde": {e: {"host": en_su_dominio(reg, datos, e) or dominio(c, e), "camino": camino(reg, datos, e) + "/"}
                               for e in ENTORNOS},
                     "estado_dominio": leer_estado_dominio(ida) if datos.get("dominio") else {}, **extra})
    sin_alta = sorted({a["ruta"] for e in ENTORNOS for a in apps_legado(e)} - set(reg))
    return {"version": version_actual(), "latido": ahora(),
            "dominios": {e: dominio(c, e) for e in ENTORNOS}, "gestionados": c["_gestionados"],
            "ajustes_en": c["AJUSTES_EN"], "grupo_it": c["GRUPO_IT"], "entradas": entradas,
            "apps": apps, "sin_alta": [{"ruta": r, "grupo": sueltos.get(r, "")} for r in sin_alta],
            "npm": (DIR / ".npm.env").exists(), "cloudflare": (DIR / ".cloudflare.env").exists(),
            "solo_it": solo_it_lista()}


def escribir_catalogo() -> None:
    datos = catalogo()
    previo = {}
    try:
        previo = json.loads((DIR / "estado" / "catalogo.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    # el latido cambia siempre: se reescribe a lo sumo cada 30 s si no hay otra cosa
    sin = lambda d: {k: v for k, v in d.items() if k != "latido"}   # noqa: E731
    viejo = previo.get("latido", "")
    if sin(previo) == sin(datos) and viejo and viejo > _hace(30):
        return
    escribir(DIR / "estado" / "catalogo.json", json.dumps(datos, ensure_ascii=False, indent=1) + "\n")


def _hace(segundos: int) -> str:
    return (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(seconds=segundos)).strftime("%Y-%m-%dT%H:%M:%SZ")


def version_actual() -> str:
    try:
        return run(["git", "-C", str(DIR / "codigo"), "rev-parse", "--short=7", "HEAD"]).strip()
    except (Error, FileNotFoundError):
        return ""


# ── Keycloak (kcadm dentro de su contenedor) ─────────────────────────────────

def _realm(c: dict) -> str:
    issuer = c.get("KEYCLOAK_ISSUER", "")
    if "/realms/" not in issuer:
        raise Error("falta KEYCLOAK_ISSUER en servidor.env")
    return issuer.rstrip("/").rsplit("/", 1)[-1]


def kc(*args, entrada: str | None = None) -> str:
    """kcadm dentro del contenedor. Con la cuenta de servicio no hay refresh token y la
    sesion caduca con el access token (1 min por defecto): si caduca, entra otra vez y
    repite una sola vez."""
    cmd = ["docker", "exec", "-i", cfg()["KEYCLOAK_CONTENEDOR"], "/opt/keycloak/bin/kcadm.sh", *args]
    try:
        return run(cmd, entrada=entrada, timeout=60)
    except Error as e:
        if "Session has expired" not in str(e):
            raise
    kc_entrar()
    return run(cmd, entrada=entrada, timeout=60)


def kc_entrar() -> None:
    """kcadm entra como admin. Con KEYCLOAK_ADMIN_CLIENTE y KEYCLOAK_ADMIN_SECRETO en
    servidor.env, con esa cuenta de servicio del realm master (no le afecta el 2FA del
    usuario admin; el secret va por la entrada, no en la linea de comandos). Si no, con
    el usuario admin del contenedor (KC_BOOTSTRAP_ADMIN_*)."""
    c = cfg()
    base = "/opt/keycloak/bin/kcadm.sh config credentials --server http://localhost:8080/auth --realm master "
    cliente, secreto = c.get("KEYCLOAK_ADMIN_CLIENTE", ""), c.get("KEYCLOAK_ADMIN_SECRETO", "")
    try:
        if cliente and secreto:
            if not CONTENEDOR.match(cliente):
                raise Error(f"KEYCLOAK_ADMIN_CLIENTE no válido: '{cliente}'")
            run(["docker", "exec", "-i", c["KEYCLOAK_CONTENEDOR"], "sh", "-c",
                 f'read -r S; {base}--client {cliente} --secret "$S"'], entrada=secreto + "\n", timeout=60)
        else:
            run(["docker", "exec", c["KEYCLOAK_CONTENEDOR"], "sh", "-c",
                 base + '--user "$KC_BOOTSTRAP_ADMIN_USERNAME" --password "$KC_BOOTSTRAP_ADMIN_PASSWORD"'], timeout=60)
    except Error as e:
        raise Error(f"no puedo entrar en Keycloak como admin: {e}") from None


def kc_grupo(realm: str, padre: str, nombre: str) -> str:
    """id del grupo 'nombre' (dentro de 'padre', o arriba del todo); lo crea si falta."""
    lista = f"groups/{padre}/children" if padre else "groups"
    for fila in kc("get", lista, "-r", realm, "--fields", "id,name", "--format", "csv", "--noquotes").splitlines():
        gid, _, n = fila.strip().partition(",")
        if n == nombre:
            return gid
    gid = kc("create", lista, "-r", realm, "-s", f"name={nombre}", "-i").strip()
    log(f"Keycloak: grupo {nombre} creado")
    return gid


def asegurar_grupos(grupo: str) -> None:
    """/DEV/<grupo> y /PRO/<grupo>, cada uno con su /Admin. Si ya estan, nada."""
    asegurar_caminos([f"{ent.upper()}/{grupo}" for ent in ENTORNOS])


def asegurar_caminos(caminos: list) -> None:
    """Cada grupo (p. ej. DEV/SPSIL/Tareas, con los de por medio) con su /Admin."""
    realm = _realm(cfg())
    for cam in caminos:
        gid = ""
        for parte in cam.strip("/").split("/"):
            gid = kc_grupo(realm, gid, parte)
        kc_grupo(realm, gid, "Admin")


def _cliente_id(realm: str, cliente: str) -> str:
    filas = kc("get", "clients", "-r", realm, "-q", f"clientId={cliente}", "--fields", "id",
               "--format", "csv", "--noquotes").split()
    return filas[0].strip() if filas else ""


def asegurar_cliente(cliente: str, nombre: str, urls: list[str], tema: str = "") -> str:
    """El cliente (confidencial, con el mapper de grupos con su camino entero)
    y que admita volver a esas direcciones. Con tema, el de su login. Devuelve su secret."""
    c = cfg()
    realm = _realm(c)
    cid = _cliente_id(realm, cliente) or ""
    if not cid:
        cuerpo = {
            "clientId": cliente, "name": nombre, "enabled": True, "publicClient": False,
            "standardFlowEnabled": True, "directAccessGrantsEnabled": False,
            "redirectUris": [], "webOrigins": [], "attributes": {"login_theme": tema or "keycloak"},
            "protocolMappers": [{"name": "groups", "protocol": "openid-connect",
                                 "protocolMapper": "oidc-group-membership-mapper",
                                 "config": {"claim.name": "groups", "full.path": "true", "userinfo.token.claim": "true",
                                            "id.token.claim": "true", "access.token.claim": "true"}}]}
        cid = kc("create", "clients", "-r", realm, "-i", "-f", "-", entrada=json.dumps(cuerpo)).strip()
        log(f"Keycloak: cliente {cliente} creado")
    elif tema:
        cli = json.loads(kc("get", f"clients/{cid}", "-r", realm))
        if (cli.get("attributes") or {}).get("login_theme") != tema:
            cli.setdefault("attributes", {})["login_theme"] = tema
            kc("update", f"clients/{cid}", "-r", realm, "-f", "-", entrada=json.dumps(cli))
            log(f"Keycloak: {cliente} con el login {tema}")
    for u in urls:
        anadir_url_cliente(realm, cid, u)
    return kc("get", f"clients/{cid}/client-secret", "-r", realm, "--fields", "value",
              "--format", "csv", "--noquotes").strip()


# El login de Keycloak con la plantilla comun de las apps: keycloak/temas/<TEMA_LOGIN>
# (solo CSS sobre el tema «keycloak»). Se copia al contenedor y lo llevan la portada y las
# apps propias que siguen con el de serie; las principales (SPSIL) y sus subapps, el suyo.
TEMA_LOGIN = "arcedatalab"


def _huella_tema(carpeta: Path) -> str:
    h = hashlib.sha256()
    for f in sorted(p for p in carpeta.rglob("*") if p.is_file()):
        h.update(str(f.relative_to(carpeta)).encode() + b"\0" + f.read_bytes())
    return h.hexdigest()


def clientes_con_tema(c: dict, reg: dict) -> list[str]:
    """La portada y los clientes de las apps sueltas (ni principales ni subapps)."""
    nombres = [c["KEYCLOAK_CLIENTE"]] if c.get("KEYCLOAK_CLIENTE") else []
    for datos in reg.values():
        m = datos["manifiesto"]
        cliente = (m.get("keycloak") or {}).get("cliente", "")
        if m.get("principal") or m.get("dentro") or not cliente:
            continue
        nombres += [nombre_de(cliente, m["ruta"], ent) for ent in ENTORNOS]
    return nombres


def poner_tema_si_de_serie(realm: str, cliente: str, tema: str) -> bool:
    """Pone ese login al cliente si tiene el de serie; uno elegido a mano no se toca."""
    cid = _cliente_id(realm, cliente)
    if not cid:
        return False
    cli = json.loads(kc("get", f"clients/{cid}", "-r", realm))
    if ((cli.get("attributes") or {}).get("login_theme") or "keycloak") != "keycloak":
        return False
    cli.setdefault("attributes", {})["login_theme"] = tema
    kc("update", f"clients/{cid}", "-r", realm, "-f", "-", entrada=json.dumps(cli))
    log(f"Keycloak: {cliente} con el login {tema}")
    return True


def tema_login() -> None:
    """Copia el tema al contenedor de Keycloak si ha cambiado y lo pone a los clientes de serie."""
    c = cfg()
    carpeta = Path(__file__).resolve().parent / "keycloak" / "temas" / TEMA_LOGIN
    if not carpeta.is_dir():
        return
    huella = _huella_tema(carpeta)
    marca = DIR / ".tema-login"
    cont, destino = c["KEYCLOAK_CONTENEDOR"], f"/opt/keycloak/themes/{TEMA_LOGIN}"
    if not marca.exists() or marca.read_text().strip() != huella:
        run(["docker", "exec", "-u", "0", cont, "mkdir", "-p", destino], timeout=60)
        run(["docker", "cp", f"{carpeta}/.", f"{cont}:{destino}"], timeout=120)
        run(["docker", "exec", "-u", "0", cont, "chmod", "-R", "a+rX", destino], timeout=60)
        log(f"Keycloak: login {TEMA_LOGIN} copiado")
    kc_entrar()
    realm = _realm(c)
    for cliente in clientes_con_tema(c, registro()):
        poner_tema_si_de_serie(realm, cliente, TEMA_LOGIN)
    marca.write_text(huella + "\n")


def anadir_url_cliente(realm: str, cid: str, url: str) -> None:
    """Vuelta del login, origen y vuelta del cierre de sesion para url (https://host[/ruta])."""
    from urllib.parse import urlparse
    url = url.rstrip("/")
    cli = json.loads(kc("get", f"clients/{cid}", "-r", realm))
    p = urlparse(url)
    origen = f"{p.scheme}://{p.netloc}"
    antes = json.dumps(cli, sort_keys=True)
    cli["redirectUris"] = sorted(set(cli.get("redirectUris") or []) | {url + "/*"})
    cli["webOrigins"] = sorted(set(cli.get("webOrigins") or []) | {origen})
    a = cli.setdefault("attributes", {})
    v = [x for x in (a.get("post.logout.redirect.uris") or "").split("##") if x]
    a["post.logout.redirect.uris"] = "##".join(sorted(set(v) | {origen + "/*"}))
    if json.dumps(cli, sort_keys=True) != antes:
        kc("update", f"clients/{cid}", "-r", realm, "-f", "-", entrada=json.dumps(cli))
        log(f"Keycloak: {url} admitida en {cli.get('clientId')}")


# ── login propio de cada app y cliente de movil ──────────────────────────────
# Una app con "login" en su manifiesto tiene su pagina de login: un tema de Keycloak
# app-<id>-<entorno> que hereda de la plantilla comun (TEMA_LOGIN) y solo cambia el titulo,
# el lema, el color y el logo. Si algo falla, se ve la plantilla comun. Con "movil", un
# cliente publico <cliente>-movil (PKCE) que vuelve a la app por <esquema>:// (en DEV,
# <esquema>-dev://, para poder tener las dos instaladas). El de DEV acepta tambien
# <esquema>://: la APK de PRO deja a quien administra entrar en DEV sin otra APK.

def nombre_tema_app(ida: str, ent: str) -> str:
    return f"app-{ida.replace('.', '-')}-{ent}"


def _oscurecer(color: str, f: float = 0.78) -> str:
    r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
    return "#" + "".join(f"{max(0, min(255, int(x * f))):02X}" for x in (r, g, b))


def ficheros_tema_app(login: dict, logo_url: str = "") -> dict:
    """Los ficheros del tema (camino relativo -> texto). Los textos ya vienen validados."""
    css = ["/* Generado por servidor.py desde el servidor.json de la app: no editar. */"]
    color = login.get("color", "")
    if color:
        css.append(f":root {{ --primario: {color}; --primario-2: {_oscurecer(color)}; }}")
    titulo = login.get("titulo", "")
    fondo = f' background-image: url("{logo_url}");' if logo_url else ""
    css.append(f'#kc-header-wrapper::before {{ content: "{titulo}";{fondo} }}')
    if login.get("lema"):
        css.append(f'@media (min-width: 900px) {{ #kc-header-wrapper::after {{ content: "{login["lema"]}"; }} }}')
    props = (f"parent={TEMA_LOGIN}\nimport=common/keycloak\n"
             "styles=css/login.css css/arcedatalab.css css/app.css\n")
    return {"login/theme.properties": props, "login/resources/css/app.css": "\n".join(css) + "\n"}


def asegurar_cliente_movil(cliente: str, nombre: str, esquema: str, tema: str = "", otros: tuple = ()) -> None:
    """Cliente publico para una app de movil o tablet: codigo con PKCE (S256), sin secret,
    vuelta a <esquema>:// (y a los `otros` esquemas), con los grupos en el token y acceso sin
    conexion (offline_access)."""
    realm = _realm(cfg())
    vuelta = f"{esquema}://*"
    vueltas = [vuelta] + [f"{o}://*" for o in otros]
    cid = _cliente_id(realm, cliente)
    if not cid:
        cuerpo = {
            "clientId": cliente, "name": nombre, "enabled": True, "publicClient": True,
            "standardFlowEnabled": True, "directAccessGrantsEnabled": False, "implicitFlowEnabled": False,
            "redirectUris": vueltas, "webOrigins": [],
            "attributes": {"login_theme": tema or TEMA_LOGIN, "pkce.code.challenge.method": "S256",
                           "post.logout.redirect.uris": vuelta},
            "optionalClientScopes": ["offline_access"],
            "protocolMappers": [{"name": "groups", "protocol": "openid-connect",
                                 "protocolMapper": "oidc-group-membership-mapper",
                                 "config": {"claim.name": "groups", "full.path": "true", "userinfo.token.claim": "true",
                                            "id.token.claim": "true", "access.token.claim": "true"}}]}
        cid = kc("create", "clients", "-r", realm, "-i", "-f", "-", entrada=json.dumps(cuerpo)).strip()
        log(f"Keycloak: cliente de móvil {cliente} creado ({vuelta})")
        _alcances_movil(realm, cid, cliente)
        return
    _alcances_movil(realm, cid, cliente)
    cli = json.loads(kc("get", f"clients/{cid}", "-r", realm))
    antes = json.dumps(cli, sort_keys=True)
    cli["redirectUris"] = sorted(set(cli.get("redirectUris") or []) | set(vueltas))
    a = cli.setdefault("attributes", {})
    a["pkce.code.challenge.method"] = "S256"
    if tema:
        a["login_theme"] = tema
    if json.dumps(cli, sort_keys=True) != antes:
        kc("update", f"clients/{cid}", "-r", realm, "-f", "-", entrada=json.dumps(cli))
        log(f"Keycloak: cliente de móvil {cliente} al día")


ALCANCES_MOVIL = {"profile": "default", "email": "default", "roles": "default", "web-origins": "default",
                  "acr": "default", "basic": "default", "offline_access": "optional"}


def _alcances_movil(realm: str, cid: str, cliente: str) -> None:
    """La app pide 'openid profile email offline_access': si al cliente le falta alguno,
    Keycloak la devuelve con invalid_scope. Se asignan los que existan en el realm."""
    if not cid:
        return
    hay = {}
    for a in json.loads(kc("get", "client-scopes", "-r", realm, "--fields", "id,name") or "[]"):
        hay[a.get("name")] = a.get("id")
    tiene = set()
    for tipo in ("default", "optional"):
        for a in json.loads(kc("get", f"clients/{cid}/{tipo}-client-scopes", "-r", realm) or "[]"):
            tiene.add(a.get("name"))
    for nombre, tipo in ALCANCES_MOVIL.items():
        if nombre in tiene or not hay.get(nombre):
            continue
        kc("update", f"clients/{cid}/{tipo}-client-scopes/{hay[nombre]}", "-r", realm, "-n")
        log(f"Keycloak: {cliente} con el alcance {nombre} ({tipo})")


def poner_tema_cliente(realm: str, cliente: str, tema: str) -> None:
    """Pone ese login al cliente (lo pide la app en su manifiesto, asi que se fuerza)."""
    cid = _cliente_id(realm, cliente)
    if not cid:
        return
    cli = json.loads(kc("get", f"clients/{cid}", "-r", realm))
    if (cli.get("attributes") or {}).get("login_theme") != tema:
        cli.setdefault("attributes", {})["login_theme"] = tema
        kc("update", f"clients/{cid}", "-r", realm, "-f", "-", entrada=json.dumps(cli))
        log(f"Keycloak: {cliente} con el login {tema}")


def copiar_tema(nombre: str, ficheros: dict) -> bool:
    """Escribe el tema en DIR/temas/<nombre> y lo copia a Keycloak si ha cambiado."""
    c = cfg()
    carpeta = DIR / "temas" / nombre
    for rel, texto in ficheros.items():
        f = carpeta / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(texto, encoding="utf-8")
    huella = _huella_tema(carpeta)
    marca = carpeta / ".huella"
    if marca.exists() and marca.read_text().strip() == huella:
        return False
    cont, destino = c["KEYCLOAK_CONTENEDOR"], f"/opt/keycloak/themes/{nombre}"
    run(["docker", "exec", "-u", "0", cont, "mkdir", "-p", destino], timeout=60)
    run(["docker", "cp", f"{carpeta}/.", f"{cont}:{destino}"], timeout=120)
    run(["docker", "exec", "-u", "0", cont, "chmod", "-R", "a+rX", destino], timeout=60)
    marca.write_text(huella + "\n")
    log(f"Keycloak: login {nombre} copiado")
    return True


def login_y_movil_de(ida: str, ents=None) -> None:
    """Su login propio y su cliente de movil en cada entorno, si los pide su manifiesto."""
    c = cfg()
    reg = registro()
    datos = reg.get(ida)
    if not datos:
        return
    m = datos["manifiesto"]
    cliente = (m.get("keycloak") or {}).get("cliente", "")
    login, movil = m.get("login") or {}, m.get("movil") or {}
    if not cliente or not (login or movil):
        return
    realm = _realm(c)
    for ent in ents or ENTORNOS:
        nombre = nombre_de(cliente, m["ruta"], ent)
        tema = ""
        if login:
            host = en_su_dominio(reg, datos, ent) or dominio(c, ent)
            logo = f"https://{host}{camino(reg, datos, ent).rstrip('/')}/{login['logo']}" if host and login.get("logo") else ""
            tema = nombre_tema_app(ida, ent)
            copiar_tema(tema, ficheros_tema_app(login, logo))
            poner_tema_cliente(realm, nombre, tema)
        if movil:
            esquema = movil["esquema"] + ("" if ent == "pro" else f"-{ent}")
            otros = () if ent == "pro" else (movil["esquema"],)
            asegurar_cliente_movil(f"{nombre}-movil", f"{m['nombre']} · móvil ({ent.upper()})", esquema, tema, otros)


# ── Nginx Proxy Manager (dominios propios) ───────────────────────────────────

def _npm_url() -> str:
    u = leer_env(DIR / ".npm.env").get("NPM_URL", "")
    if u:
        return u
    for fila in run(["docker", "ps", "--format", "{{.ID}} {{.Image}}"]).splitlines():
        cid, _, imagen = fila.partition(" ")
        if "nginx-proxy-manager" in imagen:
            ip = run(["docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}", cid]).split()
            if ip:
                return f"http://{ip[0]}:81"
    raise Error("no encuentro Nginx Proxy Manager")


def _npm(metodo: str, ruta: str, datos=None, token: str = ""):
    cab = {"Content-Type": "application/json"}
    if token:
        cab["Authorization"] = f"Bearer {token}"
    r = urllib.request.Request(_npm_url() + ruta, method=metodo, headers=cab,
                               data=json.dumps(datos).encode() if datos is not None else None)
    try:
        with urllib.request.urlopen(r, timeout=180) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        raise Error(f"Nginx Proxy Manager respondió {e.code}: {e.read()[:300].decode(errors='replace')}") from None
    except urllib.error.URLError as e:
        raise Error(f"no llego a Nginx Proxy Manager: {e}") from None


def npm_token() -> str:
    a = leer_env(DIR / ".npm.env")
    if not a.get("NPM_EMAIL"):
        raise Error("falta el acceso a Nginx Proxy Manager (Ajustes → Acceso a Nginx Proxy Manager)")
    return _npm("POST", "/api/tokens", {"identity": a["NPM_EMAIL"], "secret": a.get("NPM_CLAVE", "")})["token"]


def npm_host(dom: str, token: str = "") -> dict:
    for h in _npm("GET", "/api/nginx/proxy-hosts", token=token or npm_token()):
        if dom in h.get("domain_names", []):
            return h
    return {}


def npm_apuntar(dom: str, host: str, puerto: int) -> dict:
    """Que dom vaya a host:puerto (lo crea con certificado si no esta). Devuelve
    a donde iba antes ({host, puerto}; vacio si no estaba)."""
    token = npm_token()
    h = npm_host(dom, token)
    if not h:
        npm_proxy_host(dom, host, puerto)
        return {}
    antes = {"host": h.get("forward_host", ""), "puerto": int(h.get("forward_port") or 80)}
    if (antes["host"], antes["puerto"]) != (host, puerto):
        _npm("PUT", f"/api/nginx/proxy-hosts/{int(h['id'])}", {"forward_host": host, "forward_port": puerto}, token=token)
        log(f"{dom}: en Nginx Proxy Manager ahora va a {host}:{puerto}")
    return antes


# more_set_headers (OpenResty, que es lo que lleva NPM) y no add_header: NPM pone su propio
# add_header (X-Served-By) en cada location, y en nginx eso anula los add_header del server.
NPM_NO_INDEXAR = 'more_set_headers "X-Robots-Tag: noindex, nofollow";'
NPM_NO_INDEXAR_VIEJO = 'add_header X-Robots-Tag "noindex, nofollow" always;'   # el de #27, que no llegaba


def _npm_cambiar(h: dict, nuevo: dict, token: str) -> None:
    """Cambia unos campos de un host; si NPM no lo acepta (deja el host caído),
    vuelve a los de antes y no sigue con los demás."""
    ruta = f"/api/nginx/proxy-hosts/{int(h['id'])}"
    r = _npm("PUT", ruta, nuevo, token=token) or {}
    if (r.get("meta") or {}).get("nginx_online") is False:
        antes = {"advanced_config": h.get("advanced_config") or "", "ssl_forced": bool(h.get("ssl_forced"))}
        _npm("PUT", ruta, {k: antes[k] for k in nuevo}, token=token)
        raise Error(f"{', '.join(h.get('domain_names') or [])}: Nginx Proxy Manager no acepta el cambio "
                    f"({str((r.get('meta') or {}).get('nginx_err') or '')[:200]}); vuelto a lo de antes")


# HSTS: el navegador entra siempre por HTTPS durante ese tiempo, y lo recuerda aunque
# se quite. Por eso empieza corto, y sin includeSubDomains ni preload. more_set_headers
# cambia la que mande la app: sale una sola, no dos con valores distintos.
HSTS_POR_DEFECTO = 604800          # una semana
HSTS_LINEA = re.compile(r'^\s*more_set_headers "Strict-Transport-Security: max-age=\d+";\s*$')


def linea_hsts(c: dict) -> str:
    valor = c.get("HSTS_SEGUNDOS") or str(HSTS_POR_DEFECTO)
    if not re.fullmatch(r"\d{1,8}", valor):
        raise Error(f"HSTS_SEGUNDOS no válido: '{valor}' (segundos; 0 para que los navegadores lo olviden)")
    return f'more_set_headers "Strict-Transport-Security: max-age={int(valor)}";'


def npm_https() -> int:
    """En cada host de Nginx Proxy Manager con certificado: http:// lleva siempre a
    https:// (si no, se puede llegar al login sin cifrar) y HSTS. El HSTS que ya venga
    puesto a mano o con el botón de NPM se deja. Devuelve cuántos cambia."""
    linea = linea_hsts(cfg())
    token = npm_token()
    hechos = 0
    for h in _npm("GET", "/api/nginx/proxy-hosts", token=token):
        if not h.get("enabled", True) or not h.get("certificate_id"):
            continue
        nuevo = {} if h.get("ssl_forced") else {"ssl_forced": True}
        antes = h.get("advanced_config") or ""
        resto = "\n".join(l for l in antes.splitlines() if not HSTS_LINEA.match(l))
        if not (h.get("hsts_enabled") or linea in antes.splitlines() or "strict-transport-security" in resto.lower()):
            nuevo["advanced_config"] = (resto.rstrip("\n") + "\n" if resto.strip() else "") + linea
        if nuevo:
            _npm_cambiar(h, nuevo, token)
            log(f"{', '.join(h.get('domain_names') or [])}: siempre por HTTPS")
            hechos += 1
    log(f"Nginx Proxy Manager: HTTPS obligatorio y HSTS, {hechos} host(s) cambiados")
    return hechos


def npm_no_indexar_internos() -> int:
    """Los hosts de Nginx Proxy Manager del dominio del servidor (Keycloak, n8n,
    demos…) mandan X-Robots-Tag: noindex. Solo los que cuelgan del dominio interno:
    los dominios propios de las apps (p. ej. la web) no se tocan. Devuelve cuántos cambia."""
    c = cfg()
    if not dominio_interno(c):
        return 0
    token = npm_token()
    hechos = 0
    for h in _npm("GET", "/api/nginx/proxy-hosts", token=token):
        doms = h.get("domain_names") or []
        antes = h.get("advanced_config") or ""
        if not doms or not all(es_interno(c, d) for d in doms) or NPM_NO_INDEXAR in antes:
            continue
        extra = "\n".join(l for l in antes.splitlines() if l.strip() != NPM_NO_INDEXAR_VIEJO)
        if "X-Robots-Tag" in extra:   # ya lo resuelve a su manera: no se toca
            continue
        nuevo = (extra.rstrip("\n") + "\n" if extra.strip() else "") + NPM_NO_INDEXAR
        _npm_cambiar(h, {"advanced_config": nuevo}, token)
        log(f"{', '.join(doms)}: fuera de los buscadores (X-Robots-Tag en Nginx Proxy Manager)")
        hechos += 1
    log(f"Nginx Proxy Manager: {hechos} host(s) de {dominio_interno(c)} puestos fuera de los buscadores")
    return hechos


def npm_proxy_host(dom: str, host: str, puerto: int) -> None:
    token = npm_token()
    if npm_host(dom, token):
        log(f"{dom} ya estaba en Nginx Proxy Manager")
        return
    extra = "proxy_buffer_size 128k;\nproxy_buffers 4 256k;\n" + linea_hsts(cfg())
    if es_interno(cfg(), dom):
        extra += "\n" + NPM_NO_INDEXAR
    _npm("POST", "/api/nginx/proxy-hosts", {
        "domain_names": [dom], "forward_scheme": "http", "forward_host": host, "forward_port": puerto,
        "certificate_id": "new", "ssl_forced": True, "http2_support": True, "block_exploits": True,
        "allow_websocket_upgrade": True, "access_list_id": 0, "caching_enabled": False,
        "hsts_enabled": False, "hsts_subdomains": False, "locations": [],
        "advanced_config": extra,
        "meta": {"letsencrypt_agree": True, "letsencrypt_email": leer_env(DIR / ".npm.env")["NPM_EMAIL"],
                 "dns_challenge": False}}, token=token)
    log(f"{dom}: creado en Nginx Proxy Manager, con certificado")


# ── Solo IT: un host interno de Nginx Proxy Manager detrás del login del servidor ──
# Para servicios fuera del sistema (p. ej. el editor de n8n): todo pide la sesión de
# Ajustes de una persona de IT, salvo las rutas abiertas (webhooks, API con su llave…).
# NPM hace la pregunta al panel con auth_request; el login corre en el propio host.

SOLO_IT_INICIO = "# solo-it: inicio (lo pone servidor.py; «Quitar» en Ajustes lo deshace)"
SOLO_IT_FIN = "# solo-it: fin"
SOLO_IT_OFF = "auth_request off;   # solo-it: ruta abierta"
# .well-known: los metadatos de OAuth (p. ej. los conectores MCP de n8n)
RUTA_ABIERTA = re.compile(r"^(\.well-known|[a-z0-9][a-z0-9_-]{0,40})(/[a-z0-9][a-z0-9_-]{0,40}){0,3}\Z")


def solo_it_lista() -> dict:
    """{dominio: [rutas abiertas]} de los hosts que están en Solo IT."""
    try:
        d = json.loads((DIR / "solo-it.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: [r for r in v if isinstance(r, str) and RUTA_ABIERTA.match(r)]
            for k, v in d.items() if isinstance(k, str) and DOMINIO.match(k) and isinstance(v, list)}


def conf_solo_it(abiertas: list[str], propias: tuple = ()) -> str:
    """Lo que va en el «advanced_config» del host de NPM (a nivel de server).
    propias: los caminos de las ubicaciones propias del host (p. ej. media): esas se
    abren en su ubicación; si entraran aquí, esta regex les quitaría su destino."""
    abiertas = [r for r in abiertas if not any(r == p or r.startswith(p + "/") for p in propias)]
    panel = (f"    resolver 127.0.0.11 valid=10s ipv6=off;\n    set $solo_it_panel http://{PANEL}:8000;\n")
    cab = ("    proxy_set_header Host $host;\n    proxy_set_header X-Forwarded-Proto https;\n"
           "    proxy_set_header X-Forwarded-For $remote_addr;\n")
    abiertas_re = "|".join(r.replace(".", "\\.") for r in abiertas)   # validadas con RUTA_ABIERTA
    partes = [SOLO_IT_INICIO,
              "auth_request /_solo_it;",
              "error_page 401 = @solo_it_entrar;",
              "location = /_solo_it {\n    internal;\n    auth_request off;\n" + panel +
              "    proxy_pass $solo_it_panel/ajustes/solo-it/comprobar;\n    proxy_method GET;\n    proxy_pass_request_body off;\n"
              '    proxy_set_header Content-Length "";\n' + cab + "}",
              "location @solo_it_entrar {\n    return 303 /ajustes/entrar?next=$uri&$args;\n}",   # el panel junta $args a next
              "location ~ ^/ajustes/(entrar|entrar/vuelta|salir)$ {\n    auth_request off;\n" + panel +
              "    proxy_pass $solo_it_panel;\n" + cab + "}"]
    if abiertas_re:
        partes.append(f"location ~ ^/({abiertas_re})(/|$) {{\n    auth_request off;\n"
                      "    include conf.d/include/proxy.conf;\n}")
    partes.append(SOLO_IT_FIN)
    return "\n".join(partes)


def quitar_solo_it(extra: str) -> str:
    """El advanced_config sin el bloque de Solo IT."""
    fuera, dentro = [], False
    for l in (extra or "").splitlines():
        if l.strip() == SOLO_IT_INICIO:
            dentro = True
            continue
        if dentro:
            if l.strip() == SOLO_IT_FIN:
                dentro = False
            continue
        fuera.append(l)
    return "\n".join(fuera).strip("\n")


def _locations_solo_it(locs: list, abiertas: list[str], activo: bool) -> list:
    """Las ubicaciones propias del host (p. ej. /media/): las abiertas, sin login."""
    nuevas = []
    for loc in locs or []:
        loc = dict(loc)
        extra = "\n".join(l for l in (loc.get("advanced_config") or "").splitlines() if l.strip() != SOLO_IT_OFF)
        camino = str(loc.get("path", "")).strip("/")
        if activo and any(camino == r or camino.startswith(r + "/") for r in abiertas):
            extra = (extra.rstrip("\n") + "\n" if extra.strip() else "") + SOLO_IT_OFF
        loc["advanced_config"] = extra
        nuevas.append(loc)
    return nuevas


def npm_solo_it(dom: str, abiertas: list[str], activo: bool) -> None:
    token = npm_token()
    h = npm_host(dom, token)
    if not h:
        raise Error(f"{dom} no está en Nginx Proxy Manager")
    antes = {"advanced_config": h.get("advanced_config") or ""}
    if h.get("locations"):
        antes["locations"] = h["locations"]
    extra = quitar_solo_it(antes["advanced_config"])
    if activo:
        propias = tuple(str(l.get("path", "")).strip("/") for l in antes.get("locations", []) if l.get("path"))
        extra = (extra + "\n" if extra.strip() else "") + conf_solo_it(abiertas, propias)
    nuevo = {"advanced_config": extra}
    if antes["locations"]:
        nuevo["locations"] = _locations_solo_it(antes["locations"], abiertas, activo)
    if nuevo == antes:
        log(f"{dom}: Nginx Proxy Manager ya estaba así")
        return
    r = _npm("PUT", f"/api/nginx/proxy-hosts/{int(h['id'])}", nuevo, token=token) or {}
    if (r.get("meta") or {}).get("nginx_online") is False:
        _npm("PUT", f"/api/nginx/proxy-hosts/{int(h['id'])}", antes, token=token)
        raise Error(f"{dom}: Nginx Proxy Manager no acepta la configuración "
                    f"({str((r.get('meta') or {}).get('nginx_err') or '')[:200]}); vuelto a lo de antes")


def _acc_solo_it(d: dict) -> None:
    c = cfg()
    dom = str(d.get("dominio", "")).strip().lower()
    activo = str(d.get("activo", "si")) == "si"
    if not DOMINIO.match(dom) or not es_interno(c, dom):
        raise Error(f"dominio no válido: '{dom}' (solo hosts de {dominio_interno(c) or 'el dominio del servidor'})")
    if dom in {dominio(c, e) for e in ENTORNOS}:
        raise Error("los dominios de DEV y PRO ya tienen su login")
    abiertas = []
    for r in str(d.get("abiertas", "")).replace(",", " ").split():
        r = r.strip("/").lower()
        if not RUTA_ABIERTA.match(r) or r.split("/")[0] in RESERVADAS:
            raise Error(f"ruta abierta no válida: '{r}'")
        abiertas.append(r)
    lista = solo_it_lista()
    if activo:
        try:
            kc_entrar()
            realm = _realm(c)
            cid = _cliente_id(realm, c["KEYCLOAK_CLIENTE"])
            if not cid:
                raise Error(f"no encuentro el cliente {c['KEYCLOAK_CLIENTE']} en Keycloak")
            anadir_url_cliente(realm, cid, f"https://{dom}/ajustes")
        except Error as e:
            raise Error(f"Keycloak: {e}") from None
        # primero el panel tiene que saber de este host (si no, su login vuelve a PRO)
        lista[dom] = sorted(set(abiertas))
        escribir(DIR / "solo-it.json", json.dumps(lista, indent=1) + "\n")
        escribir_catalogo()
        npm_solo_it(dom, lista[dom], True)
        log(f"{dom}: solo IT con el login del servidor; abiertas: {', '.join('/' + r for r in lista[dom]) or 'ninguna'}")
    else:
        npm_solo_it(dom, lista.get(dom, []), False)
        lista.pop(dom, None)
        escribir(DIR / "solo-it.json", json.dumps(lista, indent=1) + "\n")
        escribir_catalogo()
        log(f"{dom}: quitado de Solo IT (vuelve a estar como antes)")


def _acc_sesiones(d: dict) -> None:
    """Cuánto dura «Seguir conectado» en el login (Remember Me del realm). Sin esto
    Keycloak usa la sesión normal y pide la contraseña cada día."""
    try:
        dias = int(str(d.get("dias", "")).strip())
    except ValueError:
        dias = 0
    if not 1 <= dias <= 90:
        raise Error("los días de «Seguir conectado» van de 1 a 90")
    segundos = str(dias * 86400)
    try:
        kc_entrar()
        realm = _realm(cfg())
        kc("update", f"realms/{realm}", "-s", "rememberMe=true",
           "-s", f"ssoSessionIdleTimeoutRememberMe={segundos}",
           "-s", f"ssoSessionMaxLifespanRememberMe={segundos}")
    except Error as e:
        raise Error(f"Keycloak: {e}") from None
    log(f"Keycloak: «Seguir conectado» dura {dias} días en el realm {realm}")


# ── Cloudflare (DNS de los dominios propios, si se guarda su token) ─────────

def _cf(metodo: str, ruta: str, datos=None, token: str = ""):
    tok = token or leer_env(DIR / ".cloudflare.env").get("CF_TOKEN", "")
    if not tok:
        raise Error("falta el token de Cloudflare (Ajustes → Cloudflare)")
    r = urllib.request.Request("https://api.cloudflare.com/client/v4" + ruta, method=metodo,
                               headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                               data=json.dumps(datos).encode() if datos is not None else None)
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            d = json.load(resp)
    except urllib.error.HTTPError as e:
        raise Error(f"Cloudflare respondió {e.code}: {e.read()[:300].decode(errors='replace')}") from None
    except urllib.error.URLError as e:
        raise Error(f"no llego a Cloudflare: {e}") from None
    if not d.get("success"):
        raise Error(f"Cloudflare: {str(d.get('errors'))[:300]}")
    return d.get("result")


def cloudflare_registro(dom: str, ip: str) -> None:
    """El registro A de dom hacia ip, sin proxy (nube gris). Si ya hay uno que
    va a otro sitio, no se cambia: se avisa."""
    if not ip:
        raise Error("no sé la IP del servidor (pon SERVIDOR_IP en servidor.env)")
    partes = dom.split(".")
    zona = None
    for i in range(len(partes) - 1):
        z = _cf("GET", f"/zones?name={'.'.join(partes[i:])}")
        if z:
            zona = z[0]
            break
    if not zona:
        raise Error(f"el token de Cloudflare no ve la zona de {dom}")
    regs = _cf("GET", f"/zones/{zona['id']}/dns_records?name={dom}") or []
    a = [x for x in regs if x.get("type") == "A"]
    if not regs:
        _cf("POST", f"/zones/{zona['id']}/dns_records", {"type": "A", "name": dom, "content": ip, "proxied": False, "ttl": 1})
        log(f"{dom}: registro DNS creado hacia {ip} (nube gris)")
        return
    if a and a[0].get("content") == ip:
        if a[0].get("proxied"):
            log(f"aviso: {dom} tiene la nube naranja en Cloudflare: el certificado necesita la gris")
        else:
            log(f"{dom}: DNS ya bien ({ip})")
        return
    log(f"aviso: {dom} ya tiene en Cloudflare un registro que va a otro sitio ({(regs[0].get('type'))} {regs[0].get('content')}); no lo cambio")


def _acc_cloudflare(d: dict) -> None:
    tok = str(d.get("token", "")).strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{30,200}", tok):
        raise Error("eso no parece un token de Cloudflare")
    _cf("GET", "/user/tokens/verify", token=tok)
    poner_env(DIR / ".cloudflare.env", {"CF_TOKEN": tok})
    log("token de Cloudflare guardado (solo lo lee el servidor)")


# ── apps que despliega el servidor (despliegue.tipo = servidor) ──────────────

def _dir_app(ruta: str, ent: str) -> Path:
    return DIR / "apps" / ruta / ent


def _compose_app(m: dict, ent: str, ida: str, contenedor: str, tambien: str = "") -> None:
    d = _dir_app(ida, ent)
    nombres = ", ".join([contenedor] + ([tambien] if tambien and tambien != contenedor else []))
    privada = leer_env(d / ".env").get("RED_PRIVADA", "")   # la pone `servidor red`; se queda al desplegar
    en_privada = "      privada: {}\n" if privada else ""
    la_privada = f"  privada:\n    name: {privada}\n    external: true\n" if privada else ""
    escribir(d / "docker-compose.yml", f"""# {m['nombre']} en {ent.upper()} (lo escribe servidor.py)
services:
  app:
    image: ${{IMAGEN:?falta IMAGEN}}:${{VERSION:?falta VERSION}}
    restart: unless-stopped
    env_file:
      - path: app.env
        required: false
    mem_limit: {m['despliegue']['memoria']}m
{REGISTROS}    volumes:
      - datos:/datos
    networks:
      proxy:
        aliases: [{nombres}]
{en_privada}volumes:
  datos:
networks:
  proxy:
    name: {cfg()['RED_PROXY']}
    external: true
{la_privada}""")


def _dca(ruta: str, ent: str, *args) -> str:
    d = _dir_app(ruta, ent)
    return run(["docker", "compose", "--project-directory", str(d), "-p", f"{ruta.replace('.', '-')}-{ent}",
                "-f", str(d / "docker-compose.yml"), *args], timeout=900)


def app_responde(m: dict, ent: str, host: str = "", camino_app: str = "") -> bool:
    c = cfg()
    r = subprocess.run(["docker", "exec", f"entrada-{ent}", "wget", "-q", "-T", "5", "-O", "/dev/null",
                        "--header", f"Host: {host or dominio(c, ent) or 'localhost'}",
                        f"http://127.0.0.1{camino_app or '/' + m['ruta']}/{m['version']}"], capture_output=True)
    return r.returncode == 0


# ── el estandar: lo que toda app cumple ──────────────────────────────────────

_ABSOLUTA = re.compile(rb"""(?:src|href)\s*=\s*["']/(?!/)""", re.I)


def comprobar_estandar(pedir, camino_version: str = "version/", version: str = "") -> list[dict]:
    """Comprueba en una app viva lo que exige el estandar. `pedir(camino)` devuelve
    (estado, cabeceras con el nombre en minusculas, cuerpo en bytes) de un camino
    relativo a la raiz de la app; estado 0 = no se pudo preguntar. Cada resultado:
    {"clave", "ok": True/False/None (no se pudo comprobar), "detalle"}."""
    res = []

    def apunta(clave: str, ok, detalle: str = "") -> None:
        res.append({"clave": clave, "ok": ok, "detalle": detalle})

    def json_de(cuerpo: bytes):
        try:
            return json.loads(cuerpo.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None

    est, cab, cuerpo = pedir(camino_version)
    datos = json_de(cuerpo) if est == 200 else None
    if not est:
        apunta("version", None, "no se pudo preguntar")
    elif not isinstance(datos, dict) or not isinstance(datos.get("version"), str):
        apunta("version", False, f"{camino_version} tiene que dar 200 y JSON con \"version\" (dio {est})")
    elif version and datos["version"] != version:
        apunta("version", False, f"dice {datos['version']} y se ha puesto {version}")
    else:
        apunta("version", True, datos["version"])
    if est:
        falta = [n for n, ok in (("X-Content-Type-Options: nosniff", cab.get("x-content-type-options", "").lower() == "nosniff"),
                                 ("X-Frame-Options o frame-ancestors", bool(cab.get("x-frame-options"))
                                  or "frame-ancestors" in cab.get("content-security-policy", ""))) if not ok]
        apunta("cabeceras", not falta, "faltan: " + ", ".join(falta) if falta else "")
    else:
        apunta("cabeceras", None, "no se pudo preguntar")

    est, _, cuerpo = pedir(CAMINO_SALUD)
    datos = json_de(cuerpo) if est else None
    if not est:
        apunta("salud", None, "no se pudo preguntar")
    elif est != 200 or not isinstance(datos, dict) or not isinstance(datos.get("ok"), bool):
        apunta("salud", False, f"{CAMINO_SALUD} tiene que dar siempre 200 y JSON con \"ok\" (dio {est})")
    else:
        apunta("salud", datos["ok"], "" if datos["ok"] else "la app dice que algo no va: " +
               ", ".join(f"{k}={v}" for k, v in datos.items() if k != "ok" and isinstance(v, (str, int)))[:200])

    est, cab, cuerpo = pedir("")
    if not est:
        apunta("prefijo", None, "no se pudo abrir la portada")
    elif est >= 400 and est not in (401, 403):
        apunta("prefijo", False, f"la portada da {est}")
    elif "html" in cab.get("content-type", "") and _ABSOLUTA.search(cuerpo):
        apunta("prefijo", False, "la portada enlaza con rutas absolutas (/...): se rompen bajo /<ruta>/")
    else:
        apunta("prefijo", True)
    return res


def incumple(resultados: list[dict]) -> list[str]:
    return [r["clave"] for r in resultados if r["ok"] is False]


def _pedir_en_entrada(ent: str, host: str, base: str):
    """pedir() para comprobar_estandar desde la entrada del entorno, como lo ve un usuario."""
    def pedir(cam: str) -> tuple:
        r = subprocess.run(["docker", "exec", f"entrada-{ent}", "wget", "-S", "-T", "5", "-O", "-",
                            "--header", f"Host: {host}", f"http://127.0.0.1{base}/{cam}"],
                           capture_output=True, timeout=30)
        out = r.stdout if isinstance(r.stdout, bytes) else b""
        err = r.stderr.decode("utf-8", "replace") if isinstance(r.stderr, bytes) else ""
        estado, cab = 0, {}
        for linea in err.splitlines():
            t = linea.strip()
            mt = re.match(r"^(?:wget: server returned error: )?HTTP/[\d.]+ (\d{3})", t)
            if mt:
                estado, cab = int(mt.group(1)), {}   # tras una redireccion vale la ultima respuesta
            elif ":" in t and estado and linea.startswith(" "):
                k, v = t.split(":", 1)
                cab[k.strip().lower()] = v.strip()
        return estado, cab, out[:300_000]
    return pedir


def _pedir_url(base: str):
    """pedir() para comprobar_estandar contra una URL (orden `servidor verificar`)."""
    base = base.rstrip("/") + "/"

    def pedir(cam: str) -> tuple:
        req = urllib.request.Request(base + cam, headers={"User-Agent": "servidor-verificador"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310 - la URL la da quien lo ejecuta
                return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read(300_000)
        except urllib.error.HTTPError as e:
            return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read(300_000)
        except (urllib.error.URLError, OSError):
            return 0, {}, b""
    return pedir


def modo_estandar(m: dict) -> str:
    """bloqueo si lo pide la app o el servidor (ESTANDAR=bloqueo en servidor.env)."""
    if m.get("estandar") == "bloqueo" or cfg().get("ESTANDAR") == "bloqueo":
        return "bloqueo"
    return "aviso"


def guardar_estandar(d: Path, version: str, modo: str, resultados: list[dict]) -> None:
    escribir(d / "estandar.json", json.dumps({"fecha": ahora(), "version": version, "modo": modo,
                                              "cumple": not incumple(resultados), "comprobaciones": resultados},
                                             ensure_ascii=False, indent=1) + "\n")


def leer_estandar(ida: str, ent: str) -> dict:
    try:
        return json.loads((_dir_app(ida, ent) / "estandar.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def verificar(url: str, version: str = "", camino_version: str = "version/") -> int:
    """`servidor verificar URL [VERSION]`: lo mismo que se comprueba al desplegar, contra
    cualquier URL (una app en local, su CI...). Sale con 1 si incumple algo."""
    res = comprobar_estandar(_pedir_url(url), camino_version, version)
    for r in res:
        marca = {True: "ok ", False: "MAL", None: " ? "}[r["ok"]]
        print(f"[{marca}] {r['clave']}{': ' + r['detalle'] if r['detalle'] else ''}")
    malas = incumple(res)
    if not malas and res[0]["ok"] is None:
        print(f"no se puede llegar a {url}")
        return 2
    print("cumple el estándar" if not malas else f"no cumple: {', '.join(malas)}")
    return 1 if malas else 0


def version_anterior(hist: Path, actual: str) -> str:
    """La ultima desplegada con exito que no sea la actual ni una de la que ya se volvio atras."""
    orden, mala = [], set()
    for linea in hist.read_text().splitlines():
        p = linea.split("\t")
        if len(p) >= 3:
            if p[2] == "ok":
                orden.append(p[1])
            elif p[2] in ("revertida", "fallo"):
                mala.add(p[1])
    for v in reversed(orden):
        if v != actual and v not in mala:
            return v
    return ""


def desplegar_app(ida: str, ent: str, version: str, origen: str = "panel") -> None:
    reg = registro()
    if ida not in reg or reg[ida]["manifiesto"]["despliegue"]["tipo"] != "servidor":
        raise Error(f"'{ida}' no es una app que despliegue el servidor")
    if ent not in ENTORNOS:
        raise Error("entorno no válido")
    datos = reg[ida]
    m = datos["manifiesto"]
    ruta = m["ruta"]
    host = en_su_dominio(reg, datos, ent) or ""
    cam = camino(reg, datos, ent)
    c = cfg()
    d = _dir_app(ida, ent)
    d.mkdir(parents=True, exist_ok=True)
    hist = d / "historial.log"
    hist.touch()
    actual = leer_env(d / ".env").get("VERSION", "")
    volver_de = ""
    if version == "anterior":
        version, origen, volver_de = version_anterior(hist, actual), "rollback", actual
        if not version:
            raise Error(f"no hay una versión anterior buena de {ruta} en {ent}")
    if not VERSION.match(version):
        raise Error(f"versión no válida: '{version}'")
    imagen = m["despliegue"]["imagen"]
    # su login: cliente <ruta>-<ent> en Keycloak, grupo <ENT>/<grupo> (o /<ENT>/<Principal>/<grupo>)
    base = f"https://{host or dominio(c, ent)}{cam}"
    gs = grupos_app(c, reg, datos, ent, ruta.capitalize())
    entorno_app = {"SERVIDOR_ENTORNO": ent, "APP_URL_PUBLICA": base, "APP_RUTA_BASE": cam,
                   "KEYCLOAK_ISSUER": c.get("KEYCLOAK_ISSUER", ""),
                   "KEYCLOAK_GRUPO_APP": gs[0] if gs else f"{ent.upper()}/{ruta.capitalize()}",
                   "KEYCLOAK_GRUPO_ADMIN_GLOBAL": c["GRUPO_IT"]}
    cliente = nombre_de(m["keycloak"].get("cliente", ""), ruta, ent)
    if cliente and not leer_env(DIR / "secretos" / f"{cliente}.env").get("KEYCLOAK_CLIENT_SECRET"):
        # p. ej. un alta que se cortó a medias (sesión de Keycloak caducada): se rehace aquí
        log(f"{ruta} {ent}: falta el secret de {cliente}; lo pido a Keycloak")
        _keycloak_de(ida)
    if cliente:
        secreto = leer_env(DIR / "secretos" / f"{cliente}.env").get("KEYCLOAK_CLIENT_SECRET", "")
        if not secreto:
            raise Error(f"no hay secret de Keycloak para {cliente}; no despliego (mira el log de Keycloak)")
        entorno_app.update({"KEYCLOAK_CLIENT_ID": cliente, "KEYCLOAK_CLIENT_SECRET": secreto, "AUTH_MODO": "sso"})
    poner_env(d / "app.env", entorno_app)
    poner_env(d / ".env", {"IMAGEN": imagen, "VERSION": version})
    tambien = (datos.get("tambien") or {}).get(ent, "")
    if tambien:
        # nunca dos contenedores con el mismo nombre de red: si otro lo tiene, no se toma
        otro = contenedor_de(tambien)
        if otro and not otro.startswith(f"{ida.replace('.', '-')}-{ent}-"):
            raise Error(f"{tambien} ya es de {otro}: cámbiale antes el nombre a esa app; no despliego")
    _compose_app(m, ent, ida, contenedor_en(datos, ent), tambien)
    log(f"{ruta} {ent}: {imagen}:{version} (ahora: {actual or 'nada'})")
    if subprocess.run(["docker", "pull", "-q", f"{imagen}:{version}"], capture_output=True).returncode != 0:
        if subprocess.run(["docker", "image", "inspect", f"{imagen}:{version}"], capture_output=True).returncode != 0:
            poner_env(d / ".env", {"VERSION": actual})
            raise Error(f"no se puede descargar {imagen}:{version} (¿existe? si es privada, el servidor necesita "
                        "docker login ghcr.io)")
    _dca(ida, ent, "up", "-d", "--remove-orphans")
    t = 0
    while t < ESPERA_SALUD:
        if app_responde(m, ent, host, cam):
            modo = modo_estandar(m)
            resultados = comprobar_estandar(_pedir_en_entrada(ent, host or dominio(c, ent) or "localhost", cam),
                                            m["version"] or "version/", version)
            guardar_estandar(d, version, modo, resultados)
            malas = incumple(resultados)
            if malas:
                log(f"{ruta} {ent}: {version} no cumple el estándar ({', '.join(malas)}; modo {modo})")
            if malas and modo == "bloqueo":
                break
            with hist.open("a") as h:
                h.write(f"{ahora()}\t{version}\tok\t{origen}\n")
            log(f"{ruta} {ent} ya está en {version}")
            if volver_de and volver_de != version:
                with hist.open("a") as h:   # para que otro "anterior" no vuelva a ella
                    h.write(f"{ahora()}\t{volver_de}\trevertida\t-> {version}\n")
            return
        time.sleep(5)
        t += 5
    with hist.open("a") as h:
        h.write(f"{ahora()}\t{version}\tfallo\t{origen}\n")
    motivo = "no responde"
    est = leer_estandar(ida, ent)
    if est.get("version") == version and not est.get("cumple", True):
        motivo = "no cumple el estándar (" + ", ".join(incumple(est.get("comprobaciones", []))) + ")"
    if actual and actual != version:
        poner_env(d / ".env", {"VERSION": actual})
        _dca(ida, ent, "up", "-d", "--remove-orphans")
        raise Error(f"la versión {version} de {ruta} {motivo}: sigue {actual}")
    raise Error(f"la versión {version} de {ruta} {motivo}")


def red_privada(ida: str, ent: str, red: str) -> None:
    """Mete la app en la red de su base de datos, para que esa base no tenga que estar en la que
    comparten todas. No cambia de version. Si la app deja de responder, vuelve a como estaba."""
    datos = registro().get(ida)
    if not datos or datos["manifiesto"]["despliegue"]["tipo"] != "servidor":
        raise Error(f"'{ida}' no es una app que despliegue el servidor")
    if ent not in ENTORNOS:
        raise Error("entorno: dev o pro")
    red = "" if red == "quitar" else red
    if red and (not CONTENEDOR.match(red) or red == cfg()["RED_PROXY"]):
        raise Error(f"red no válida: '{red}'")
    d = _dir_app(ida, ent)
    antes = leer_env(d / ".env")
    if not antes.get("VERSION"):
        raise Error(f"{ida} no está desplegada en {ent}")
    if red and subprocess.run(["docker", "network", "inspect", red], capture_output=True).returncode != 0:
        raise Error(f"no existe la red Docker '{red}'")
    m, reg = datos["manifiesto"], registro()

    def poner(r: str) -> bool:
        poner_env(d / ".env", {"RED_PRIVADA": r})
        _compose_app(m, ent, ida, contenedor_en(datos, ent), (datos.get("tambien") or {}).get(ent, ""))
        _dca(ida, ent, "up", "-d")
        for _ in range(ESPERA_SALUD // 5):
            if app_responde(m, ent, en_su_dominio(reg, datos, ent) or "", camino(reg, datos, ent)):
                return True
            time.sleep(5)
        return False

    try:
        bien, motivo = poner(red), "no responde"
    except Error as e:
        bien, motivo = False, str(e)
    if not bien:
        poner(antes.get("RED_PRIVADA", ""))
        raise Error(f"{ida} {ent}: {motivo}; la dejo como estaba")
    log(f"{ida} {ent}: " + (f"también en la red {red}" if red else "sin red privada"))


# ── lo que pide el panel ─────────────────────────────────────────────────────

def _grupos_extra(valor) -> list:
    if isinstance(valor, str):
        valor = valor.replace("\n", ",").split(",")   # los grupos pueden llevar espacios
    lista = [str(g).strip().strip("/") for g in (valor or []) if str(g).strip()]
    malos = [g for g in lista if not GRUPO.match(g)]
    if malos:
        raise Error(f"grupo no válido: '{malos[0]}'")
    return list(dict.fromkeys(lista))[:8]


def _direcciones(d: dict, m: dict, reg: dict, ida: str) -> dict | None:
    """direccion_dev/direccion_pro de la peticion, sumadas a las que hubiera («ninguno» la quita).
    None si no se pide nada. Nunca dos apps en la misma direccion."""
    suelta = not m.get("dentro") and not m.get("principal")
    for otra, datos in reg.items():
        if suelta and otra != ida and m["ruta"] in datos["direcciones"].values():
            raise Error(f"/{m['ruta']}/ ya es la dirección de {otra}")
    pedidas = {}
    for ent in ENTORNOS:
        if f"direccion_{ent}" not in d:
            continue
        v = str(d.get(f"direccion_{ent}") or "").strip().strip("/").lower()
        v = "" if v in ("ninguno", m["ruta"]) else v
        if v:
            if not RUTA.match(v) or v in RESERVADAS:
                raise Error(f"dirección de {ent.upper()} no válida: '{v}'")
            if not suelta or m["entrada"] != "servidor":
                raise Error("solo una app suelta cuya entrada pone el servidor puede cambiar de dirección")
            ocupadas = {a["ruta"] for a in apps_legado(ent)}
            for otra, datos in reg.items():
                if otra != ida and not datos["manifiesto"].get("dentro"):
                    ocupadas |= {datos["manifiesto"]["ruta"], *datos["direcciones"].values()}
            if v in ocupadas:
                raise Error(f"/{v}/ ya es de otra app en {ent.upper()}")
        pedidas[ent] = v
    if not pedidas:
        return None
    antes = (reg.get(ida) or {}).get("direcciones") or {}
    return {e: v for e, v in {**antes, **pedidas}.items() if v}


def _acc_registrar(d: dict) -> None:
    repo = str(d.get("repo", "")).strip()
    if repo and not REPO.match(repo):
        raise Error("repositorio no válido")
    man = d.get("manifiesto")
    if isinstance(man, dict):
        man = dict(man)
        dentro = str(d.get("dentro", "") or "").strip()
        if dentro:
            man["dentro"] = dentro
            man.pop("principal", None)
    m = validar_manifiesto(man, repo)
    reg = registro()
    if m.get("dentro") and not reg.get(m["dentro"], {}).get("manifiesto", {}).get("principal"):
        raise Error(f"/{m['dentro']}/ no es una app principal (créala antes)")
    ida = id_app(m)
    otro = reg.get(ida)
    if otro and otro.get("repo") and repo and otro["repo"] != repo:
        raise Error(f"{ida} ya es de {otro['repo']}: quítala antes si quieres cambiarla")
    extra = {}
    if "grupos_extra" in d:
        extra["grupos_extra"] = _grupos_extra(d["grupos_extra"])
    conts = {}
    for ent in ENTORNOS:
        v = str(d.get(f"contenedor_{ent}", "") or "").strip()
        if v and not CONTENEDOR.match(v):
            raise Error(f"contenedor de {ent.upper()} no válido: '{v}'")
        if v:
            conts[ent] = v
    if conts:
        extra["contenedores"] = conts
    tambien = {}
    for ent in ENTORNOS:
        if f"tambien_{ent}" not in d:
            continue
        v = str(d.get(f"tambien_{ent}") or "").strip()
        v = "" if v == "ninguno" else v
        if v and not CONTENEDOR.match(v):
            raise Error(f"el otro nombre en {ent.upper()} no es válido: '{v}'")
        if v and m["despliegue"]["tipo"] != "servidor":
            raise Error("solo una app que despliega el servidor puede tomar otro nombre")
        tambien[ent] = v
    if tambien:
        antes = (reg.get(ida) or {}).get("tambien") or {}
        extra["tambien"] = {e: v for e, v in {**antes, **tambien}.items() if v}
    dirs = _direcciones(d, m, reg, ida)
    if dirs is not None:
        extra["direcciones"] = dirs
    guardar_registro(m, repo, origen=str(d.get("origen", "panel"))[:20], **extra)
    log(f"{ida} dada de alta: {m['nombre']}" + (f" (dentro de /{m['dentro']}/)" if m.get("dentro") else ""))
    _keycloak_de(ida)
    aplicar_todo()


def _keycloak_de(ida: str) -> None:
    """Sus grupos en DEV y PRO (con Admin) y, si lo dice su manifiesto, su cliente."""
    c = cfg()
    reg = registro()
    datos = reg.get(ida)
    if not datos:
        return
    m = datos["manifiesto"]
    try:
        kc_entrar()
        caminos = [g for ent in ENTORNOS for g in grupos_app(c, reg, datos, ent)]
        if caminos:
            asegurar_caminos(caminos)
            log("grupos " + ", ".join(f"/{g}" for g in caminos) + " (con Admin) listos")
        cliente = m["keycloak"].get("cliente", "")
        for ent in ENTORNOS if cliente else ():
            nombre = nombre_de(cliente, m["ruta"], ent)
            host = en_su_dominio(reg, datos, ent) or dominio(c, ent)
            urls = [f"https://{host}{camino(reg, datos, ent)}"] if host else []
            secreto = asegurar_cliente(nombre, f"{m['nombre']} ({ent.upper()})", urls)
            f = DIR / "secretos" / f"{nombre}.env"
            if not f.exists():
                f.parent.mkdir(mode=0o700, exist_ok=True)
                poner_env(f, {"KEYCLOAK_CLIENT_ID": nombre, "KEYCLOAK_CLIENT_SECRET": secreto})
                log(f"secret de {nombre} guardado en {f}")
        login_y_movil_de(ida)
    except Error as e:
        log(f"aviso: Keycloak: {e}")


def _id_de(d: dict) -> str:
    ida = str(d.get("id") or d.get("ruta") or "")
    if not ID_APP.match(ida):
        raise Error("esa app no está dada de alta")
    return ida


def _acc_quitar(d: dict) -> None:
    ida = _id_de(d)
    p = DIR / "registro" / f"{ida}.json"
    if not p.exists():
        raise Error("esa app no está dada de alta")
    reg = registro()
    if ida in reg and subapps(reg, ida):
        raise Error("tiene subapps: quítalas antes")
    if reg.get(ida, {}).get("dominio") and reg[ida]["manifiesto"].get("principal"):
        raise Error("está en su dominio: quítale antes el dominio")
    p.unlink()
    log(f"{ida} quitada del registro (sus contenedores y su grupo siguen como estaban)")
    aplicar_todo()


def _acc_grupo(d: dict) -> None:
    ida, grupo = str(d.get("id") or d.get("ruta") or ""), str(d.get("grupo", "")).strip().strip("/")
    for pre in ("DEV/", "PRO/"):
        grupo = grupo.removeprefix(pre)
    if not ID_APP.match(ida) or not GRUPO.match(grupo):
        raise Error("app o grupo no válidos (p. ej. Lin-AI)")
    reg = registro()
    if ida in reg:
        m = {**reg[ida]["manifiesto"], "grupo": grupo}
        extra = {"grupos_extra": _grupos_extra(d["grupos_extra"])} if "grupos_extra" in d else {}
        guardar_registro(m, reg[ida].get("repo", ""), reg[ida].get("origen", "panel"), **extra)
        _keycloak_de(ida)
        quienes = sorted({g for e in ENTORNOS for g in grupos_app(cfg(), registro(), registro()[ida], e)})
        log(f"{ida}: la ven " + ", ".join(f"/{g}" for g in quienes) + " (y sus subgrupos), e IT")
    elif RUTA.match(ida):
        f = DIR / "grupos"
        lineas = [l for l in (f.read_text().splitlines() if f.exists() else []) if l.split(None, 1)[:1] != [ida]]
        escribir(f, "\n".join(lineas + [f"{ida} {grupo}"]) + "\n")
        log(f"/{ida}/: la ven /DEV/{grupo} y /PRO/{grupo} (y sus subgrupos), e IT")
        try:
            kc_entrar()
            asegurar_grupos(grupo)
        except Error as e:
            log(f"aviso: Keycloak: {e}")
    else:
        raise Error("esa app no está dada de alta")
    aplicar_todo()


def _acc_ocultar(d: dict) -> None:
    """En que entornos no sale en la portada. Solo eso: su direccion, sus grupos y su contenedor siguen igual."""
    ida = _id_de(d)
    reg = registro()
    if ida not in reg or reg[ida]["manifiesto"].get("principal"):
        raise Error("esa app no está dada de alta")
    pedidas = d.get("ocultas")
    if not isinstance(pedidas, list) or any(e not in ENTORNOS for e in pedidas):
        raise Error("entornos no válidos")
    datos = reg[ida]
    guardar_registro(datos["manifiesto"], datos.get("repo", ""), datos.get("origen", "panel"), ocultas=pedidas)
    log(f"{ida}: " + (f"fuera de la portada de {', '.join(e.upper() for e in pedidas)}" if pedidas else "sale en las portadas"))
    aplicar_todo()


def _acc_principal(d: dict) -> None:
    """Crea (o renombra) una app principal: agrupa subapps bajo /<ruta>/."""
    m = validar_manifiesto({"ruta": d.get("ruta", ""), "nombre": d.get("nombre") or "", "grupo": d.get("grupo") or "",
                            "principal": True, "despliegue": {"tipo": "ninguno"}})
    if not m["grupo"]:
        m["grupo"] = m["nombre"] if GRUPO.match(m["nombre"]) else m["ruta"]
    reg = registro()
    if m["ruta"] in reg and not reg[m["ruta"]]["manifiesto"].get("principal"):
        raise Error(f"/{m['ruta']}/ ya es una app normal")
    guardar_registro(m, "", "panel")
    log(f"app principal /{m['ruta']}/: {m['nombre']} (sus subapps, en /{m['ruta']}/<subapp>/)")
    aplicar_todo()


def _acc_desplegar(d: dict) -> None:
    ida = _id_de(d)
    if d.get("memoria_mb") not in (None, ""):
        poner_memoria(ida, d["memoria_mb"])
    desplegar_app(ida, str(d.get("entorno", "")), str(d.get("version", "")).strip())


def poner_memoria(ida: str, valor) -> None:
    """Cambia la memoria de una app del servidor sin volver a registrarla (vale para el
    siguiente despliegue; el manifiesto del repo debería decir lo mismo)."""
    try:
        mb = int(str(valor))
    except ValueError:
        raise Error("memoria_mb no válida") from None
    if not 64 <= mb <= 4096:
        raise Error("memoria_mb entre 64 y 4096")
    datos = registro().get(ida)
    if not datos or datos["manifiesto"]["despliegue"]["tipo"] != "servidor":
        raise Error(f"'{ida}' no es una app que despliegue el servidor")
    m = datos["manifiesto"]
    if m["despliegue"].get("memoria") == mb:
        return
    m["despliegue"]["memoria"] = mb
    extra = {k: v for k, v in datos.items() if k not in ("manifiesto", "repo", "origen", "fecha")}
    guardar_registro(m, datos.get("repo", ""), origen=datos.get("origen", "panel"), **extra)
    log(f"{ida}: memoria {mb} MB")


def _acc_dominio(d: dict) -> None:
    """PRO de una app (o de una principal, con sus subapps) en su dominio."""
    c = cfg()
    ida = _id_de(d)
    dom = str(d.get("dominio", "")).strip().lower().removeprefix("https://").split("/")[0]
    reg = registro()
    if ida not in reg or reg[ida]["manifiesto"].get("dentro"):
        raise Error("el dominio se pone a una app o a una app principal (no a una subapp)")
    if not DOMINIO.match(dom) or dom in (dominio(c, "dev"), dominio(c, "pro")):
        raise Error(f"dominio no válido: '{dom}'")
    otra = next((k for k, x in reg.items() if x.get("dominio") == dom and k != ida), "")
    if otra:
        raise Error(f"{dom} ya es de {otra}")
    if "pro" not in c["_gestionados"]:
        raise Error("la entrada de PRO aún no es del servidor")
    datos = reg[ida]
    m = datos["manifiesto"]
    guardar_registro(m, datos.get("repo", ""), datos.get("origen", "panel"), dominio=dom)
    sincronizar_dominio(ida, primera=True)
    log(f"LISTO: https://{dom}/ es {m['nombre']} de PRO." + (
        "" if m.get("principal") else f" pro…/{m['ruta']}/ sigue funcionando. La app tiene que aceptar esa dirección para el login (ver README)."))


def _acc_sincronizar(d: dict) -> None:
    sincronizar_dominio(_id_de(d))


def _acc_quitar_dominio(d: dict) -> None:
    """Marcha atras: el dominio vuelve a donde iba antes (si iba a algun sitio)."""
    ida = _id_de(d)
    reg = registro()
    if ida not in reg or not reg[ida].get("dominio"):
        raise Error("esa app no tiene dominio")
    datos = reg[ida]
    dom, antes = datos["dominio"], datos.get("npm_antes") or {}
    if antes.get("host"):
        npm_apuntar(dom, antes["host"], int(antes.get("puerto") or 80))
        log(f"{dom} vuelve a {antes['host']}:{antes.get('puerto') or 80} en Nginx Proxy Manager")
    else:
        log(f"{dom} sigue en Nginx Proxy Manager (no iba a ningún sitio antes); el DNS no se toca")
    guardar_registro(datos["manifiesto"], datos.get("repo", ""), datos.get("origen", "panel"), dominio="", npm_antes={})
    (DIR / "estado" / "dominios" / f"{ida}.json").unlink(missing_ok=True)
    aplicar_todo()
    _reiniciar_panel(cfg())
    log(f"LISTO: {datos['manifiesto']['nombre']} de PRO vuelve a pro…{camino(registro(), registro()[ida], 'pro') or '/'}")


def ip_servidor(c: dict) -> str:
    """La IP publica de este servidor: SERVIDOR_IP o la de su dominio de PRO."""
    ip = c.get("SERVIDOR_IP", "")
    if re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", ip):
        return ip
    try:
        return socket.gethostbyname(dominio(c, "pro"))
    except OSError:
        return ""


def sincronizar_dominio(ida: str, primera: bool = False) -> dict:
    """Deja bien todo lo de su dominio (y arregla lo que falte): DNS, la entrada
    de PRO, Nginx Proxy Manager con su certificado y Keycloak. Idempotente."""
    c = cfg()
    reg = registro()
    datos = reg[ida]
    m = datos["manifiesto"]
    dom = datos["dominio"]
    principal = bool(m.get("principal"))
    log(f"1/4 DNS de {dom}")
    if (DIR / ".cloudflare.env").exists():
        cloudflare_registro(dom, ip_servidor(c))
    try:
        socket.gethostbyname(dom)
    except OSError:
        raise Error(f"{dom} aún no apunta a ningún sitio: " + (
            "Cloudflare tarda unos minutos; dale a «Sincronizar» luego" if (DIR / ".cloudflare.env").exists() else
            "crea en tu DNS el registro hacia este servidor (sin proxy, nube gris) o guarda en Ajustes el token de "
            "Cloudflare para que lo haga el servidor")) from None
    log(f"2/4 entrada de PRO: {dom} → {m['nombre']}")
    aplicar_entrada("pro")
    log("3/4 Nginx Proxy Manager, con certificado")
    antes = npm_apuntar(dom, "entrada-pro", 80)
    if antes and antes.get("host") not in ("entrada-pro", "") and not datos.get("npm_antes"):
        # iba a otro sitio (p. ej. un portal de antes): se apunta para poder volver
        if principal and CONTENEDOR.match(antes["host"]):
            copiar_estaticos(m["ruta"], antes["host"])
            aplicar_entrada("pro")
        guardar_registro(m, datos.get("repo", ""), datos.get("origen", "panel"), npm_antes=antes)
        log(f"{dom} iba a {antes['host']}:{antes['puerto']} (no se toca; «Quitar su dominio» vuelve ahí)")
    for que, poner in (("noindex", npm_no_indexar_internos), ("HTTPS", npm_https)):
        try:
            poner()
        except Error as e:
            log(f"aviso: {que} en Nginx Proxy Manager: {e}")
    log("4/4 Keycloak")
    try:
        kc_entrar()
        realm = _realm(c)
        if principal:
            cliente = f"{c['KEYCLOAK_CLIENTE']}-{m['ruta']}"
            secreto = asegurar_cliente(cliente, f"Portada {m['nombre']}", [f"https://{dom}/ajustes"],
                                       datos.get("tema") or "keycloak")
            f = DIR / "secretos" / f"{cliente}.env"
            if leer_env(f).get("KEYCLOAK_CLIENT_SECRET") != secreto:
                f.parent.mkdir(mode=0o700, exist_ok=True)
                poner_env(f, {"KEYCLOAK_CLIENT_ID": cliente, "KEYCLOAK_CLIENT_SECRET": secreto})
            lista = list(subapps(reg, m["ruta"]).values())
        else:
            lista = [datos]
        for x in lista:
            cli = nombre_de(x["manifiesto"]["keycloak"].get("cliente", ""), x["manifiesto"]["ruta"], "pro")
            cid = _cliente_id(realm, cli) if cli else ""
            if cid:
                anadir_url_cliente(realm, cid, f"https://{dom}" + (f"/{x['manifiesto']['ruta']}" if principal else ""))
    except Error as e:
        log(f"aviso: Keycloak: {e}")
    if principal:
        _reiniciar_panel(cfg())   # el login de su portada
    estado = comprobar_dominio(ida)
    log("estado: " + ", ".join(f"{k} {'✓' if v.get('ok') else '✗ ' + v.get('detalle', '')}" for k, v in estado["partes"].items()))
    return estado


def comprobar_dominio(ida: str) -> dict:
    """Mira (sin cambiar nada) si su dominio esta bien y lo deja en estado/dominios/<id>.json."""
    c = cfg()
    datos = registro().get(ida) or {}
    dom = datos.get("dominio", "")
    partes = {}
    ip = ip_servidor(c)
    try:
        vista = socket.gethostbyname(dom)
        partes["dns"] = {"ok": not ip or vista == ip, "detalle": "" if not ip or vista == ip else f"apunta a {vista}, no a {ip}"}
    except OSError:
        partes["dns"] = {"ok": False, "detalle": "no apunta a ningún sitio"}
    try:
        h = npm_host(dom)
        partes["proxy"] = {"ok": bool(h) and h.get("forward_host") == "entrada-pro",
                           "detalle": "" if h and h.get("forward_host") == "entrada-pro" else
                           (f"va a {h.get('forward_host')}" if h else "no está en Nginx Proxy Manager")}
        partes["certificado"] = {"ok": bool(h) and bool(h.get("certificate_id")), "detalle": "" if h and h.get("certificate_id") else "sin certificado"}
    except Error as e:
        partes["proxy"] = {"ok": False, "detalle": str(e)[:120]}
    # En el dominio de una app principal está el panel (/ajustes/salud); en el de
    # una app suelta todo va a la app, así que se mira su página de versión.
    m = datos.get("manifiesto") or {}
    camino = "ajustes/salud" if m.get("principal") or not m.get("version") else m["version"]
    try:
        with urllib.request.urlopen(urllib.request.Request(f"https://{dom}/{camino}", method="GET"), timeout=10) as r:
            partes["responde"] = {"ok": r.status == 200, "detalle": ""}
    except Exception as e:   # noqa: BLE001 - cualquier fallo es "no responde"
        partes["responde"] = {"ok": False, "detalle": str(e)[:120]}
    estado = {"dominio": dom, "fecha": ahora(), "ok": all(p["ok"] for p in partes.values()), "partes": partes}
    escribir(DIR / "estado" / "dominios" / f"{ida}.json", json.dumps(estado, ensure_ascii=False) + "\n")
    return estado


def leer_estado_dominio(ida: str) -> dict:
    try:
        return json.loads((DIR / "estado" / "dominios" / f"{ida}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def contenedor_de(alias: str) -> str:
    """El contenedor que hay detrás de un nombre de NPM: el suyo, o uno con ese alias de red
    (p. ej. spsil-portal es el alias de spsil-plataforma-portal-1)."""
    try:
        nombres = run(["docker", "ps", "--format", "{{.Names}}"], timeout=30).split()
        if alias in nombres:
            return alias
        for n in nombres:
            redes = json.loads(run(["docker", "inspect", "-f", "{{json .NetworkSettings.Networks}}", n], timeout=30) or "{}")
            if any(alias in (r.get("Aliases") or []) for r in redes.values()):
                return n
    except (Error, ValueError, subprocess.TimeoutExpired):
        pass
    return ""


def copiar_estaticos(ruta: str, contenedor: str) -> None:
    """El logo, /marca/ y /js/ del portal que servia antes el dominio (solo si aun no hay nada)."""
    import tempfile
    destino = DIR / "estado" / "estaticos" / ruta
    if destino.is_dir() and any(destino.iterdir()):
        return
    with tempfile.TemporaryDirectory() as tmp:
        nombre = contenedor_de(contenedor)
        if not nombre or subprocess.run(["docker", "cp", f"{nombre}:/usr/share/nginx/html/.", tmp],
                                        capture_output=True).returncode != 0:
            log(f"no pude copiar el logo de {contenedor}: súbelo a mano a estado/estaticos/{ruta}/")
            return
        origen = Path(tmp)
        destino.mkdir(parents=True, exist_ok=True)
        for f in origen.iterdir():
            if f.is_file() and not f.is_symlink() and ESTATICO.match(f.name):
                shutil.copyfile(f, destino / f.name)
        for carpeta in CARPETAS_FIJAS:
            base = origen / carpeta
            if not base.is_dir() or base.is_symlink():
                continue
            for f in base.rglob("*"):
                rel = f.relative_to(base)
                if f.is_file() and not f.is_symlink() and all(re.fullmatch(r"[A-Za-z0-9._-]+", x) for x in rel.parts):
                    (destino / carpeta / rel).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(f, destino / carpeta / rel)
    log(f"logo y ficheros fijos de {contenedor} copiados para la portada de /{ruta}/")


def _acc_principal_ajustes(d: dict) -> None:
    """La marca de una principal (logo y colores de su portada), el tema de su login y sus rutas viejas."""
    ida = _id_de(d)
    reg = registro()
    if not reg.get(ida, {}).get("manifiesto", {}).get("principal"):
        raise Error("no es una app principal")
    tema = str(d.get("tema", "")).strip()
    logo = str(d.get("logo", "")).strip().lstrip("/")
    if tema and not CONTENEDOR.match(tema):
        raise Error("tema no válido")
    if logo and not ESTATICO.match(logo):
        raise Error("logo no válido (p. ej. logo.webp)")
    # quien no manda los colores (una petición de antes) no los borra
    colores = {k: str(d[k]).strip() for k in ("color", "color_cabecera") if k in d}
    if any(v and not COLOR.match(v) for v in colores.values()):
        raise Error("color no válido (p. ej. #1D4F7A)")
    red = {}
    for par in str(d.get("redirigir", "")).replace(",", " ").split():
        r, _, dest = par.partition(">")
        if not (RUTA.match(r) and r not in ("ajustes", "portada") and DESTINO.match(dest)):
            raise Error(f"redirección no válida: '{par}' (ruta>/destino/ o ruta>https://...)")
        red[r] = dest
    datos = reg[ida]
    guardar_registro(datos["manifiesto"], datos.get("repo", ""), datos.get("origen", "panel"), tema=tema, logo=logo, redirigir=red, **colores)
    log(f"{ida}: guardado (tema {tema or 'keycloak'}, logo {logo or 'ninguno'}, {len(red)} rutas viejas)")
    aplicar_todo()
    if datos.get("dominio"):
        sincronizar_dominio(ida)


def _acc_npm(d: dict) -> None:
    email, clave = str(d.get("email", "")).strip(), str(d.get("clave", ""))
    if not re.fullmatch(r"[^@\s]+@[^@\s]+", email) or not clave or "\n" in clave:
        raise Error("email o contraseña no válidos")
    anterior = (DIR / ".npm.env").read_text() if (DIR / ".npm.env").exists() else None
    poner_env(DIR / ".npm.env", {"NPM_EMAIL": email, "NPM_CLAVE": clave})
    try:
        npm_token()
    except Error:
        if anterior is None:
            (DIR / ".npm.env").unlink()
        else:
            escribir(DIR / ".npm.env", anterior, modo=0o600)
        raise
    log("acceso a Nginx Proxy Manager guardado")


ACCIONES = {"registrar": _acc_registrar, "quitar": _acc_quitar, "grupo": _acc_grupo, "ocultar": _acc_ocultar,
            "desplegar": _acc_desplegar, "dominio": _acc_dominio, "npm": _acc_npm,
            "principal": _acc_principal, "principal_ajustes": _acc_principal_ajustes,
            "sincronizar": _acc_sincronizar, "quitar_dominio": _acc_quitar_dominio, "cloudflare": _acc_cloudflare,
            "solo_it": _acc_solo_it, "sesiones": _acc_sesiones}


def procesar_peticiones() -> int:
    global _SALIDA
    entrada, salida = DIR / "peticiones", DIR / "estado" / "resultados"
    hechas = 0
    for f in sorted(entrada.glob("*.json")):
        pid = f.stem
        try:
            pet = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pet = {}
        f.unlink(missing_ok=True)
        if not ID_PETICION.match(pid) or not isinstance(pet, dict):
            continue
        accion = str(pet.get("accion", ""))
        _SALIDA = []
        res = {"id": pid, "accion": accion, "quien": str(pet.get("quien", ""))[:80],
               "pedida": str(pet.get("fecha", ""))[:30], "inicio": ahora()}
        # Para que el panel sepa de qué app es cada resultado (sin tokens ni claves).
        datos = pet.get("datos") if isinstance(pet.get("datos"), dict) else {}
        res["datos"] = {k: str(datos[k])[:80] for k in ("id", "entorno", "version") if k in datos}
        try:
            if accion not in ACCIONES:
                raise Error(f"acción desconocida: '{accion}'")
            ACCIONES[accion](pet.get("datos") or {})
            res["ok"] = True
        except Error as e:
            log(f"ERROR: {e}")
            res["ok"] = False
        except Exception as e:   # que una peticion rara no tumbe al agente
            log(f"ERROR inesperado: {type(e).__name__}: {e}")
            res["ok"] = False
        res["fin"], res["salida"] = ahora(), "\n".join(_SALIDA[-60:])
        _SALIDA = None
        if accion == "npm":
            res["salida"] = "\n".join(l for l in res["salida"].splitlines() if "@" not in l)
        if accion == "cloudflare":
            tok = str((pet.get("datos") or {}).get("token", ""))
            if tok:
                res["salida"] = res["salida"].replace(tok, "•••")
        escribir(salida / f"{pid}.json", json.dumps(res, ensure_ascii=False, indent=1) + "\n")
        hechas += 1
    viejos = sorted(salida.glob("*.json"))[:-40] if salida.exists() else []
    for v in viejos:
        v.unlink(missing_ok=True)
    return hechas


def aplicar_todo() -> None:
    for ent in cfg()["_gestionados"]:
        try:
            aplicar_entrada(ent)
        except Error as e:
            log(str(e))
    escribir_catalogo()


# ── copias cifradas de los datos ─────────────────────────────────────────────
# Cada noche, de las apps que lo tienen puesto. Se cifran con age y una clave publica
# (COPIAS_CLAVE_PUBLICA): la privada, la unica que las abre, no esta en el servidor.
# Las claves de la app (CLAVE, SECRET, TOKEN...) no van dentro: solo sus nombres.

# Solo claves de age que resisten a un ordenador cuantico (age1pq1...): son datos que no caducan.
CLAVE_PUBLICA = re.compile(r"^age1pq1[02-9ac-hj-np-z]{1900,2000}\Z")
AGE_VERSION = "v1.4.0"             # el de los repositorios de Ubuntu y Debian es anterior a esas claves
AGE_SHA256 = {"amd64": "63d2f666efd5456eff86c956449ecb322f2b6eb6c5a5af4714ebb318650867cd",
              "arm64": "2d6f8a8c3eb30f365103993601a71fce71e57eeccf6a4c43c42192f899eab436"}
HORA = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)\Z")
VARIABLE_SECRETA = re.compile(r"CLAVE|CONTRASE|SECRET|TOKEN|PASS|KEY(?!CLOAK)|PWD|CREDEN|DATABASE_URL|_DSN", re.I)
URL_CON_CLAVE = re.compile(r"://[^/\s]*:[^/\s]*@")
VENTANA_COPIAS = 3 * 3600          # si a su hora el servidor estaba apagado, solo se recupera en este rato
COPIAS_MINIMAS = 3                 # por viejas que sean, las ultimas no se borran


def _age() -> Path:
    return DIR / "bin" / "age"


def instalar_age(carpeta: Path, programas: tuple = ("age",)) -> None:
    """age de su pagina oficial, solo si es exactamente el fichero que se reviso (sha256)."""
    maquina = {"x86_64": "amd64", "aarch64": "arm64"}.get(platform.machine(), "")
    if not maquina:
        raise Error(f"no hay age para este procesador ({platform.machine()})")
    url = f"https://github.com/FiloSottile/age/releases/download/{AGE_VERSION}/age-{AGE_VERSION}-linux-{maquina}.tar.gz"
    try:
        with urllib.request.urlopen(url, timeout=120) as r:  # noqa: S310 - direccion fija
            datos = r.read()
    except (urllib.error.URLError, OSError) as e:
        raise Error(f"no puedo descargar age: {e}") from None
    if hashlib.sha256(datos).hexdigest() != AGE_SHA256[maquina]:
        raise Error("el age descargado no es el esperado: no se instala")
    carpeta.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(datos)) as t:
        for p in programas:
            tmp = carpeta / f".{p}.tmp"
            tmp.write_bytes(t.extractfile(f"age/{p}").read())
            os.chmod(tmp, 0o755)
            os.replace(tmp, carpeta / p)


def _age_al_dia() -> bool:
    try:
        return run([str(_age()), "--version"]).strip() == AGE_VERSION
    except (Error, OSError):
        return False


# Fuera del servidor: un almacen compatible con S3 (Cloudflare R2...). Su acceso, en .copias.env.
# El servidor solo sube: borrar las viejas alli es cosa del propio almacen, para que quien entre
# aqui no pueda dejarlo sin copias.
CUBO = re.compile(r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]\Z")
REGION = re.compile(r"^[a-z0-9-]{2,30}\Z")


def _destino() -> dict:
    return leer_env(DIR / ".copias.env")


def firma_s3(acceso: dict, host: str, ruta: str, huella: str, fecha: str) -> str:
    """Authorization de un PUT (AWS Signature V4). ruta: /cubo/objeto, sin caracteres que haya que escapar."""
    region = acceso.get("S3_REGION") or "auto"
    ambito = f"{fecha[:8]}/{region}/s3/aws4_request"
    firmadas = "host;x-amz-content-sha256;x-amz-date"
    peticion = f"PUT\n{ruta}\n\nhost:{host}\nx-amz-content-sha256:{huella}\nx-amz-date:{fecha}\n\n{firmadas}\n{huella}"
    texto = f"AWS4-HMAC-SHA256\n{fecha}\n{ambito}\n{hashlib.sha256(peticion.encode()).hexdigest()}"
    clave = ("AWS4" + acceso["S3_CLAVE_SECRETA"]).encode()
    for parte in (fecha[:8], region, "s3", "aws4_request", texto):
        clave = hmac.new(clave, parte.encode(), hashlib.sha256).digest()
    return (f"AWS4-HMAC-SHA256 Credential={acceso['S3_CLAVE_ID']}/{ambito}, SignedHeaders={firmadas}, "
            f"Signature={clave.hex()}")


def subir(acceso: dict, objeto: str, f: Path) -> None:
    host = acceso["S3_DIRECCION"].removeprefix("https://")
    ruta = f"/{acceso['S3_CUBO']}/{objeto}"
    with f.open("rb") as h:
        suma = hashlib.sha256()
        while trozo := h.read(1 << 20):
            suma.update(trozo)
        h.seek(0)
        fecha = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        # el almacen rechaza el fichero si no llega con esta misma huella
        cab = {"x-amz-content-sha256": suma.hexdigest(), "x-amz-date": fecha, "Content-Length": str(f.stat().st_size),
               "Content-Type": "application/octet-stream",
               "Authorization": firma_s3(acceso, host, ruta, suma.hexdigest(), fecha)}
        try:
            with urllib.request.urlopen(urllib.request.Request(f"https://{host}{ruta}", data=h, method="PUT", headers=cab),
                                        timeout=900):
                pass
        except urllib.error.HTTPError as e:
            codigo = re.search(r"<Code>(\w+)</Code>", e.read(2000).decode("utf-8", "replace"))
            raise Error(f"el almacén de fuera respondió {e.code}{' ' + codigo[1] if codigo else ''}") from None
        except (urllib.error.URLError, OSError) as e:
            raise Error(f"no llego al almacén de fuera: {e}") from None


def _subir_pendientes(ida: str, ent: str) -> int:
    """Las que aun no han salido, tambien las de noches en que fallo. Junto a cada subida queda <fichero>.fuera."""
    acceso, n = _destino(), 0
    for f in sorted(_dir_copias(ida, ent).glob("*.tar.gz.age")):
        marca = f.with_name(f.name + ".fuera")
        if not marca.exists():
            subir(acceso, f"{ida}/{ent}/{f.name}", f)
            marca.touch(mode=0o600)
            n += 1
    return n


def poner_destino() -> None:
    """Pregunta el acceso, lo prueba subiendo un fichero y solo entonces lo guarda."""
    if not sys.stdin.isatty():
        raise Error("ejecútalo en una terminal: pregunta el acceso, para que no quede escrito en ninguna orden")
    acceso = {"S3_DIRECCION": input("Dirección S3 (https://...): ").strip().rstrip("/"), "S3_CUBO": input("Bucket: ").strip(),
              "S3_REGION": input("Región [auto]: ").strip() or "auto", "S3_CLAVE_ID": input("Access Key ID: ").strip(),
              "S3_CLAVE_SECRETA": getpass.getpass("Secret Access Key (no se ve al escribir): ").strip()}
    guardar_destino(acceso)


def guardar_destino(acceso: dict) -> None:
    dire = acceso["S3_DIRECCION"]
    if not dire.startswith("https://") or not DOMINIO.match(dire.removeprefix("https://")):
        raise Error("la dirección tiene que ser https://… sin nada detrás")
    if not CUBO.match(acceso["S3_CUBO"]) or not REGION.match(acceso["S3_REGION"]):
        raise Error("bucket o región no válidos")
    if not re.fullmatch(r"[A-Za-z0-9]{16,128}", acceso["S3_CLAVE_ID"]) or not re.fullmatch(r"[\w+/=-]{16,256}", acceso["S3_CLAVE_SECRETA"]):
        raise Error("esa clave de acceso no tiene la forma esperada")
    with tempfile.TemporaryDirectory() as tmp:
        prueba = Path(tmp) / "prueba"
        prueba.write_text(f"prueba de las copias del servidor, {ahora()}\n")
        subir(acceso, f"prueba-{_dt.datetime.now(_dt.timezone.utc):%Y%m%d-%H%M%S}.txt", prueba)
    poner_env(DIR / ".copias.env", acceso)
    log("acceso probado y guardado: las copias saldrán también del servidor")


def _dir_copias(ida: str, ent: str) -> Path:
    return DIR / "copias" / ida / ent


def leer_copia(ida: str, ent: str) -> dict:
    """El resultado del ultimo intento y, en "buena", el de la ultima copia que salio bien."""
    try:
        datos = json.loads((_dir_copias(ida, ent) / "estado.json").read_text(encoding="utf-8"))
        return datos if isinstance(datos, dict) else {}
    except (OSError, ValueError):
        return {}


def sin_secretos(env: dict) -> tuple[dict, list]:
    """Las variables que pueden ir en la copia y los nombres de las que no."""
    fuera = sorted(k for k, v in env.items() if VARIABLE_SECRETA.search(k) or URL_CON_CLAVE.search(v))
    return {k: v for k, v in env.items() if k not in fuera}, fuera


def _app_con_copias(ida: str, ent: str) -> dict:
    datos = registro().get(ida)
    if not datos or datos["manifiesto"]["despliegue"]["tipo"] != "servidor":
        raise Error(f"'{ida}' no es una app que despliegue el servidor")
    if ent not in ENTORNOS:
        raise Error("entorno: dev o pro")
    if not leer_env(_dir_app(ida, ent) / ".env").get("VERSION"):
        raise Error(f"{ida} no tiene ninguna versión en {ent.upper()}")
    return datos


def _cifrar(origenes: list, clave: str, destino: Path) -> None:
    """tar de [(carpeta, nombre)] directo a age: los datos sin cifrar no tocan el disco."""
    orden = ["tar", "-cz", "--numeric-owner"]
    for carpeta, nombre in origenes:
        orden += ["-C", str(carpeta), nombre]
    with tempfile.TemporaryFile() as errores:
        tar = subprocess.Popen(orden, stdout=subprocess.PIPE, stderr=errores)
        try:
            age = subprocess.run([str(_age()), "-r", clave, "-o", str(destino)], stdin=tar.stdout,
                                 stdout=subprocess.DEVNULL, stderr=errores, timeout=1800)
        finally:
            tar.stdout.close()
            if tar.poll() is None:
                try:
                    tar.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    tar.kill()
                    tar.wait()
        if tar.returncode or age.returncode:
            errores.seek(0)
            raise Error("no se pudo cifrar la copia: " + errores.read().decode("utf-8", "replace").strip()[-300:])


def _arrancar_tras_copia(ida: str, ent: str) -> None:
    _dca(ida, ent, "start")
    (_dir_copias(ida, ent) / ".parada").unlink(missing_ok=True)


def retomar_copias() -> None:
    """Si algo corto una copia a medias, la app se quedo parada: se arranca."""
    paradas = sorted((DIR / "copias").glob("*/*/.parada"))
    if not paradas:
        return
    with (DIR / "copias" / ".lock").open("w") as cerrojo:
        try:
            fcntl.flock(cerrojo, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return   # hay una copia en marcha: la arranca ella
        for f in paradas:
            ida, ent = f.parent.parent.name, f.parent.name
            try:
                if f.exists():
                    _arrancar_tras_copia(ida, ent)
                    log(f"{ida} {ent}: arrancada; se quedó parada a media copia")
            except Error as e:
                log(f"aviso: {ida} {ent} sigue parada tras una copia: {e}")


def _borrar_viejas(d: Path, dias: int) -> None:
    limite = time.time() - dias * 86400
    for f in sorted(d.glob("*.tar.gz.age"))[:-COPIAS_MINIMAS]:
        if f.stat().st_mtime < limite:
            f.unlink()
            f.with_name(f.name + ".fuera").unlink(missing_ok=True)


def _copiar(ida: str, ent: str) -> dict:
    datos = _app_con_copias(ida, ent)
    c = cfg()
    clave = c.get("COPIAS_CLAVE_PUBLICA", "")
    if not CLAVE_PUBLICA.match(clave):
        raise Error("falta COPIAS_CLAVE_PUBLICA (age1pq1...) en servidor.env")
    if not _age_al_dia():
        instalar_age(_age().parent)
    app, d = _dir_app(ida, ent), _dir_copias(ida, ent)
    volumen = f"{ida.replace('.', '-')}-{ent}_datos"
    origen = Path(run(["docker", "volume", "inspect", "-f", "{{.Mountpoint}}", volumen]).strip())
    if not origen.is_dir():
        raise Error(f"no encuentro los datos de {ida} en {ent}")
    ocupa = int(run(["du", "-sb", str(origen)]).split()[0])
    if shutil.disk_usage(d).free < 2 * ocupa + 500_000_000:
        raise Error("queda poco disco para otra copia")
    version = leer_env(app / ".env")
    env, fuera = sin_secretos(leer_env(app / "app.env"))
    nombre = f"{ida}-{ent}-{_dt.datetime.now(_dt.timezone.utc):%Y%m%d-%H%M%S}.tar.gz.age"
    a_medias = d / f".{nombre}.tmp"
    parada = 0.0
    try:
        with tempfile.TemporaryDirectory() as tmp:
            info = {"app": ida, "entorno": ent, "fecha": ahora(), "imagen": version.get("IMAGEN", ""),
                    "version": version["VERSION"], "manifiesto": datos["manifiesto"], "variables": env,
                    "claves_que_faltan": fuera}
            escribir(Path(tmp) / "copia.json", json.dumps(info, ensure_ascii=False, indent=1) + "\n", modo=0o600)
            en_marcha = bool(_dca(ida, ent, "ps", "-q", "--status", "running").strip())
            inicio = time.time()
            try:
                if en_marcha:
                    (d / ".parada").touch()
                    _dca(ida, ent, "stop")   # parada, la base de datos esta entera en el disco
                _cifrar([(tmp, "copia.json"), (origen.parent, origen.name)], clave, a_medias)
            finally:
                if en_marcha:
                    _arrancar_tras_copia(ida, ent)
                    parada = time.time() - inicio
        os.chmod(a_medias, 0o600)
        with a_medias.open("rb") as f:
            huella = hashlib.file_digest(f, "sha256").hexdigest() if hasattr(hashlib, "file_digest") \
                else hashlib.sha256(f.read()).hexdigest()
        os.replace(a_medias, d / nombre)
    finally:
        a_medias.unlink(missing_ok=True)
    if en_marcha:
        host = en_su_dominio(registro(), datos, ent)
        cam = camino(registro(), datos, ent)
        for _ in range(30):
            if app_responde(datos["manifiesto"], ent, host, cam):
                break
            time.sleep(2)
        else:
            raise Error(f"la copia está hecha, pero {ida} no responde en {ent.upper()} después de arrancarla")
    return {"fichero": nombre, "bytes": (d / nombre).stat().st_size, "sha256": huella,
            "version": version["VERSION"], "parada_s": round(parada, 1), "claves_que_faltan": fuera}


def hacer_copia(ida: str, ent: str) -> dict:
    """Una copia ahora. Deja apuntado el resultado, bueno o malo, y borra las viejas."""
    _app_con_copias(ida, ent)
    d = _dir_copias(ida, ent)
    d.mkdir(parents=True, exist_ok=True)
    for x in (DIR / "copias", d.parent, d):
        os.chmod(x, 0o700)
    antes = leer_copia(ida, ent)
    res = {"fecha": ahora(), "ok": False}
    with (DIR / "copias" / ".lock").open("w") as cerrojo:
        try:
            fcntl.flock(cerrojo, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Error("ya se está haciendo otra copia") from None
        try:
            res.update(_copiar(ida, ent), ok=True)
            res["buena"] = {k: res[k] for k in ("fecha", "fichero", "bytes")}
            dias = cfg().get("COPIAS_DIAS", "")
            _borrar_viejas(d, int(dias) if dias.isdigit() and int(dias) > 0 else 14)
            log(f"{ida} {ent}: copia {res['fichero']} ({res['bytes'] // 1024} KB, {res['parada_s']} s parada)")
            if _destino():
                try:
                    _subir_pendientes(ida, ent)
                    res["fuera"] = True
                    log(f"{ida} {ent}: copia guardada también fuera del servidor")
                except Exception as e:   # la de aqui vale: se vuelve a intentar con la siguiente
                    res["fuera"], res["fuera_error"] = False, str(e)[:300]
                    log(f"aviso: la copia de {ida} en {ent} no ha salido del servidor: {e}")
        except Exception as e:
            res["error"] = str(e)[:300]
            res["buena"] = antes.get("buena", {})
            raise
        finally:
            escribir(d / "estado.json", json.dumps(res, ensure_ascii=False, indent=1) + "\n", modo=0o600)
    return res


def copias_de_la_noche(momento: _dt.datetime | None = None) -> None:
    """Un intento por noche y app, a la hora COPIAS_HORA del servidor (03:30 si no se dice)."""
    momento = momento or _dt.datetime.now().astimezone()
    hora = cfg().get("COPIAS_HORA", "")
    h, m = (hora if HORA.match(hora) else "03:30").split(":")
    toca = momento.replace(hour=int(h), minute=int(m), second=0, microsecond=0)
    if momento < toca:
        toca -= _dt.timedelta(days=1)
    if (momento - toca).total_seconds() > VENTANA_COPIAS:
        return
    for ida, datos in registro().items():
        for ent in datos["copias"]:
            try:
                ultima = _dt.datetime.fromisoformat(leer_copia(ida, ent).get("fecha", "").replace("Z", "+00:00"))
            except ValueError:
                ultima = None
            if ultima and ultima >= toca:
                continue
            try:
                hacer_copia(ida, ent)
            except Exception as e:   # una app que falla no deja a las demas sin copia
                log(f"aviso: copia de {ida} en {ent}: {e}")


def abrir_copia(fichero: str, clave: str, carpeta: str) -> None:
    f, k, d = Path(fichero), Path(clave), Path(carpeta)
    if not f.is_file() or not k.is_file():
        raise Error("no encuentro la copia o el fichero de la clave")
    if d.exists():
        raise Error(f"{d} ya existe: di una carpeta nueva")
    if not _age_al_dia():
        instalar_age(_age().parent)
    d.mkdir(parents=True, mode=0o700)
    try:
        age = subprocess.Popen([str(_age()), "-d", "-i", str(k), str(f)], stdout=subprocess.PIPE)
        tar = subprocess.run(["tar", "-xzp", "--numeric-owner", "-C", str(d)], stdin=age.stdout)
        age.stdout.close()
        if age.wait() or tar.returncode:
            raise Error("la copia no se abre: no es su clave o el fichero está dañado")
    except BaseException:
        shutil.rmtree(d, ignore_errors=True)
        raise
    log(f"copia abierta en {d}: copia.json y _data (lo que va en /datos). Bórrala al acabar: ya no está cifrada")


def copias(resto: list) -> None:
    orden = resto[0] if resto else ""
    if orden == "estado":
        hay = [(i, e) for i, x in registro().items() for e in x["copias"]]
        for ida, ent in hay:
            x = leer_copia(ida, ent)
            print(f"{ida} {ent}: última buena {(x.get('buena') or {}).get('fecha', 'ninguna')}"
                  + (f" · el último intento falló: {x.get('error', '')}" if x and not x.get("ok") else "")
                  + (f" · no salió del servidor: {x.get('fuera_error', '')}" if x.get("fuera") is False else ""))
        if not hay:
            print("ninguna app tiene copias cada noche")
        print("fuera del servidor: " + (_destino().get("S3_CUBO") or "no se guardan ('servidor copias destino')"))
    elif orden in ("poner", "quitar") and len(resto) == 3:
        ida, ent = resto[1:]
        datos = _app_con_copias(ida, ent)
        lista = [e for e in datos["copias"] if e != ent]
        if orden == "poner":
            if not CLAVE_PUBLICA.match(cfg().get("COPIAS_CLAVE_PUBLICA", "")):
                raise Error("falta COPIAS_CLAVE_PUBLICA (age1pq1...) en servidor.env")
            if not _age_al_dia():
                instalar_age(_age().parent)
            lista.append(ent)
            _, fuera = sin_secretos(leer_env(_dir_app(ida, ent) / "app.env"))
            if fuera:
                log("la copia no lleva estas claves; guárdalas en tu gestor de contraseñas: " + ", ".join(fuera))
        guardar_registro(datos["manifiesto"], datos.get("repo", ""), datos.get("origen", "panel"), copias=lista)
        log(f"{ida} {ent}: copia cada noche {'puesta' if orden == 'poner' else 'quitada (las que hay siguen)'}")
    elif orden == "hacer" and len(resto) == 3:
        hacer_copia(resto[1], resto[2])
    elif orden == "destino" and len(resto) == 1:
        poner_destino()
    elif orden == "abrir" and len(resto) == 4:
        abrir_copia(*resto[1:])
    else:
        raise Error("servidor copias estado | poner ID ENT | quitar ID ENT | hacer ID ENT | "
                    "destino | abrir FICHERO CLAVE CARPETA")


# ── el panel (portada y Ajustes) ─────────────────────────────────────────────

def escribir_panel(c: dict, version: str) -> Path:
    d = DIR / "panel"
    claves = ("DOMINIO_DEV", "DOMINIO_PRO", "KEYCLOAK_ISSUER", "KEYCLOAK_INTERNO", "KEYCLOAK_CLIENTE",
              "KEYCLOAK_SECRETO", "GRUPO_IT", "PANEL_CLAVE", "AJUSTES_EN")
    valores = {k: c.get(k, "") for k in claves}
    valores["AJUSTES_EN"] = c["AJUSTES_EN"]
    # el login de la portada de cada app principal en su dominio (su cliente)
    for ida, datos in registro().items():
        if datos["manifiesto"].get("principal") and datos.get("dominio"):
            cli = f"{c['KEYCLOAK_CLIENTE']}-{ida}"
            clave = ida.upper().replace("-", "_")
            valores[f"KEYCLOAK_CLIENTE_{clave}"] = cli
            valores[f"KEYCLOAK_SECRETO_{clave}"] = leer_env(DIR / "secretos" / f"{cli}.env").get("KEYCLOAK_CLIENT_SECRET", "")
    escribir(d / "panel.env", "".join(f"{k}={v}\n" for k, v in valores.items()), modo=0o600)
    escribir(d / ".env", f"PANEL_VERSION={version}\n")
    escribir(d / "docker-compose.yml", f"""# Portada y Ajustes (lo escribe servidor.py)
name: servidor-panel
services:
  panel:
    image: servidor-panel:${{PANEL_VERSION:?}}
    pull_policy: never
    container_name: {PANEL}
    restart: unless-stopped
    mem_limit: 192m
{REGISTROS}    env_file: [panel.env]
    volumes:
      - datos:/datos
      - ../estado:/estado:ro
      - ../peticiones:/peticiones
    networks:
      proxy:
        aliases: [{PANEL}]
volumes:
  datos:
networks:
  proxy:
    name: {c['RED_PROXY']}
    external: true
""")
    return d


def _salud_panel() -> str:
    r = subprocess.run(["docker", "inspect", "-f", "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}",
                        PANEL], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else "parado"


def desplegar_panel(version: str) -> None:
    """Construye la imagen del panel con el codigo actual y la pone; si no
    arranca, vuelve a la de antes."""
    c = cfg()
    d = DIR / "panel"
    anterior = leer_env(d / ".env").get("PANEL_VERSION", "")
    log(f"panel: construyendo {version}")
    run(["docker", "build", "-q", "--build-arg", f"VERSION={version}", "-t", f"servidor-panel:{version}",
         str(DIR / "codigo" / "panel")], timeout=900)
    escribir_panel(c, version)
    compose = ["docker", "compose", "-f", str(d / "docker-compose.yml"), "--project-directory", str(d)]
    run([*compose, "up", "-d", "--remove-orphans"], timeout=300)
    t = 0
    while t < 120:
        estado = _salud_panel()
        if estado == "healthy":
            log(f"panel en {version}")
            for img in run(["docker", "images", "servidor-panel", "--format", "{{.Tag}}"]).split():
                if img not in (version, anterior):
                    subprocess.run(["docker", "rmi", f"servidor-panel:{img}"], capture_output=True)
            return
        time.sleep(3)
        t += 3
    if anterior and anterior != version:
        escribir_panel(c, anterior)
        subprocess.run([*compose, "up", "-d"], capture_output=True)
    raise Error(f"el panel {version} no arranca (docker logs {PANEL}); sigue {anterior or 'nada'}")


# ── actualizarse solo (git del repo, solo commits con las pruebas en verde) ──

def _malas() -> set:
    f = DIR / "estado" / "versiones-malas"
    return set(f.read_text().split()) if f.exists() else set()


def _marcar_mala(sha: str, motivo: str) -> None:
    f = DIR / "estado" / "versiones-malas"
    with f.open("a") as h:
        h.write(sha + "\n")
    with (DIR / "historial.log").open("a") as h:
        h.write(f"{ahora()}\t{sha[:7]}\tdescartada\t{motivo}\n")
    log(f"versión {sha[:7]} descartada: {motivo}")


def pruebas_de(repo: str, sha: str) -> str:
    """ok | esperando | mal, segun las comprobaciones de GitHub de ese commit."""
    try:
        with urllib.request.urlopen(urllib.request.Request(
                f"https://api.github.com/repos/{repo}/commits/{sha}/check-runs",
                headers={"Accept": "application/vnd.github+json", "User-Agent": "servidor"}), timeout=15) as r:
            datos = json.load(r)
    except (urllib.error.URLError, ValueError, OSError):
        return "esperando"
    runs = datos.get("check_runs", [])
    if not runs or any(x.get("status") != "completed" for x in runs):
        return "esperando"
    return "ok" if all(x.get("conclusion") in ("success", "skipped", "neutral") for x in runs) else "mal"


def actualizar(forzar_panel: bool = False) -> bool:
    """True si ha cambiado el codigo (el agente se reinicia para usarlo)."""
    c = cfg()
    git = ["git", "-C", str(DIR / "codigo")]
    try:
        run([*git, "fetch", "-q", "--depth", "50", "origin", c["RAMA"]], timeout=120)
    except Error as e:
        log(f"aviso: no puedo mirar si hay versión nueva: {e}")
        return False
    nuevo = run([*git, "rev-parse", "FETCH_HEAD"]).strip()
    actual = run([*git, "rev-parse", "HEAD"]).strip()
    if nuevo == actual:
        if forzar_panel:
            desplegar_panel(actual[:7])
        return False
    if nuevo in _malas():
        return False
    estado = pruebas_de(c["REPO"], nuevo)
    if estado == "esperando":
        return False
    if estado == "mal":
        _marcar_mala(nuevo, "las pruebas de GitHub fallan")
        return False
    run([*git, "checkout", "-q", "--detach", nuevo])
    r = subprocess.run([sys.executable, str(DIR / "codigo" / "servidor.py"), "comprobar"],
                       capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        run([*git, "checkout", "-q", "--detach", actual])
        _marcar_mala(nuevo, "no pasa 'servidor comprobar': " + (r.stderr or r.stdout).strip()[-300:])
        return False
    try:
        desplegar_panel(nuevo[:7])
    except Error as e:
        run([*git, "checkout", "-q", "--detach", actual])
        _marcar_mala(nuevo, str(e))
        return False
    with (DIR / "historial.log").open("a") as h:
        h.write(f"{ahora()}\t{nuevo[:7]}\tok\tde {actual[:7]}\n")
    log(f"servidor actualizado: {actual[:7]} -> {nuevo[:7]}")
    return True


# ── el agente (servicio de systemd) ──────────────────────────────────────────

def agente() -> None:
    cerrojo = open(DIR / ".agente.lock", "w")
    try:
        fcntl.flock(cerrojo, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("ya hay otro agente en marcha")
    preparar_carpetas()
    log(f"agente en marcha (versión {version_actual()})")
    try:
        tema_login()
        for ida in registro():
            login_y_movil_de(ida)
    except Error as e:
        log(f"aviso: login de Keycloak: {e}")
    for que, poner in (("noindex", npm_no_indexar_internos), ("HTTPS", npm_https)):
        try:
            poner()
        except Error as e:
            log(f"aviso: {que} en Nginx Proxy Manager: {e}")
    aplicar_todo()
    if cfg().get("MAPA", "si").lower() != "no":
        import mapa   # aqui y no arriba: servidor.py solo tambien vale (p. ej. `verificar` en el CI de una app)
        mapa.arrancar(sys.modules[__name__])
    ultima = 0.0
    ultima_dominios = 0.0
    while True:
        try:
            procesar_peticiones()
            retomar_copias()
            copias_de_la_noche()
            aplicar_todo()
            if time.time() - ultima_dominios > CADA_DOMINIOS:
                ultima_dominios = time.time()
                for ida, datos in registro().items():
                    if datos.get("dominio"):
                        comprobar_dominio(ida)
            if time.time() - ultima > CADA_ACTUALIZAR:
                ultima = time.time()
                if actualizar():
                    log("reinicio para usar el código nuevo")
                    sys.exit(0)   # systemd lo vuelve a arrancar (Restart=always)
        except Error as e:
            log(f"aviso: {e}")
        except Exception as e:   # sigue vivo pase lo que pase
            log(f"aviso inesperado: {type(e).__name__}: {e}")
        time.sleep(3)


def preparar_carpetas() -> None:
    for sub, modo in (("registro", 0o755), ("estado", 0o755), ("estado/resultados", 0o755),
                      ("estado/dominios", 0o755), ("estado/estaticos", 0o755),
                      ("peticiones", 0o700), ("secretos", 0o700), ("entrada", 0o755)):
        (DIR / sub).mkdir(parents=True, exist_ok=True)
        os.chmod(DIR / sub, modo)
    try:
        os.chown(DIR / "peticiones", PANEL_UID, PANEL_UID)   # el panel escribe ahi
    except PermissionError:
        pass


# ── instalar, tomar y soltar una entrada ─────────────────────────────────────

SERVICIO = """[Unit]
Description=Servidor DEV/PRO: entrada, portada, Ajustes y apps
After=docker.service
Requires=docker.service

[Service]
Environment=SERVIDOR_DIR={dir}
ExecStart=/usr/bin/python3 {dir}/codigo/servidor.py agente
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""


def _url_tareas(ent: str) -> str:
    """Dominio de un entorno sacado de la instalacion de Tareas de antes (solo al instalar)."""
    for clave in ("APP_URLS_ALTERNATIVAS", "APP_URL_PUBLICA"):
        for u in leer_env(Path(f"/opt/apps/tareas/{ent}/app.env")).get(clave, "").split(","):
            m = re.fullmatch(r"https://([^/]+)/tareas/?", u.strip())
            if m:
                return m.group(1)
    u = leer_env(Path(f"/opt/apps/tareas/{ent}/.env")).get("PORTADA_URL", "")
    return u.removeprefix("https://").strip("/")


def _preguntar(texto: str, defecto: str = "") -> str:
    if not sys.stdin.isatty():
        raise Error(f"no lo sé sacar de lo que hay en el servidor: {texto}. "
                    f"Escríbelo en {DIR / 'servidor.env'} y vuelve a ejecutar 'servidor instalar'")
    r = input(f"{texto}{f' [{defecto}]' if defecto else ''}: ").strip()
    return r or defecto


def configurar() -> dict:
    """servidor.env la primera vez: lo que se pueda, de la instalacion de antes."""
    f = DIR / "servidor.env"
    c = leer_env(f)
    nuevos = {}
    antes_dev = leer_env(Path("/opt/apps/tareas/dev/app.env"))
    for ent in ENTORNOS:
        clave = f"DOMINIO_{ent.upper()}"
        if not c.get(clave):
            nuevos[clave] = _url_tareas(ent) or _preguntar(f"Dominio de {ent.upper()} (p. ej. {ent}.midominio.com)")
    if not c.get("KEYCLOAK_ISSUER"):
        nuevos["KEYCLOAK_ISSUER"] = antes_dev.get("KEYCLOAK_ISSUER") or _preguntar(
            "Issuer de Keycloak (https://.../realms/REALM)")
    if not c.get("RED_PROXY"):
        nuevos["RED_PROXY"] = leer_env(Path("/opt/apps/tareas/dev/.env")).get("RED_PROXY") or "proxy_default"
    if not c.get("GRUPO_IT"):
        nuevos["GRUPO_IT"] = antes_dev.get("KEYCLOAK_GRUPO_ADMIN_GLOBAL") or "IT"
    if "LEGADO" not in c and Path("/opt/apps/tareas/entrada").is_dir():
        nuevos["LEGADO"] = "/opt/apps/tareas/entrada"
    if not c.get("PANEL_CLAVE"):
        nuevos["PANEL_CLAVE"] = secrets.token_hex(32)
    if not c.get("REPO"):
        nuevos["REPO"] = REPO_POR_DEFECTO
    if "ENTORNOS_GESTIONADOS" not in c:
        nuevos["ENTORNOS_GESTIONADOS"] = ""
    for k, v in nuevos.items():
        if k.startswith("DOMINIO_") and not DOMINIO.match(v):
            raise Error(f"{k} no válido: '{v}'")
    if nuevos:
        poner_env(f, nuevos)
    return cfg()


def cliente_panel(c: dict) -> None:
    kc_entrar()
    urls = [f"https://{dominio(c, e)}/ajustes" for e in ENTORNOS if dominio(c, e)]
    secreto = asegurar_cliente(c["KEYCLOAK_CLIENTE"], "Portada y Ajustes", urls)
    if secreto and secreto != c.get("KEYCLOAK_SECRETO"):
        poner_env(DIR / "servidor.env", {"KEYCLOAK_SECRETO": secreto})


def tomar(ent: str) -> None:
    """La entrada de ENT pasa a ser del servidor (portada y Ajustes del panel,
    rutas de las apps; las que aun escriben su .conf siguen igual)."""
    if ent not in ENTORNOS:
        raise Error("entorno: dev o pro")
    c = cfg()
    gest = c["_gestionados"] + ([ent] if ent not in c["_gestionados"] else [])
    poner_env(DIR / "servidor.env", {"ENTORNOS_GESTIONADOS": " ".join(gest),
                                     "AJUSTES_EN": "pro" if "pro" in gest else gest[0]})
    c = cfg()
    base = DIR / "entrada" / ent
    _volcar(base, ficheros_entrada(ent))
    nginx_valida(base)
    p = compose_entrada(c)
    subprocess.run(["docker", "rm", "-f", f"entrada-{ent}"], capture_output=True)
    run(["docker", "compose", "-f", str(p), "--project-directory", str(p.parent), "up", "-d", ent], timeout=300)
    log(f"{ent}: la entrada ya es del servidor")
    escribir_catalogo()
    _reiniciar_panel(c)   # el panel sabe donde va Ajustes


def _reiniciar_panel(c: dict) -> None:
    """Que el panel sepa lo nuevo (donde va Ajustes, el login de cada dominio)."""
    v = leer_env(DIR / "panel" / ".env").get("PANEL_VERSION", "")
    if v:
        d = DIR / "panel"
        antes = (d / "panel.env").read_text() if (d / "panel.env").exists() else ""
        escribir_panel(c, v)
        if (d / "panel.env").read_text() != antes:
            run(["docker", "compose", "-f", str(d / "docker-compose.yml"), "--project-directory", str(d), "up", "-d"])


def soltar(ent: str) -> None:
    """Marcha atras: la entrada de ENT vuelve a la de antes (la de Tareas)."""
    c = cfg()
    base = legado(c)
    if not base or not (base / "docker-compose.yml").exists():
        raise Error("no hay entrada de antes a la que volver")
    gest = [e for e in c["_gestionados"] if e != ent]
    poner_env(DIR / "servidor.env", {"ENTORNOS_GESTIONADOS": " ".join(gest),
                                     "AJUSTES_EN": "pro" if "pro" in gest else (gest[0] if gest else "pro")})
    compose_entrada(cfg())
    subprocess.run(["docker", "rm", "-f", f"entrada-{ent}"], capture_output=True)
    run(["docker", "compose", "-f", str(base / "docker-compose.yml"), "--project-directory", str(base),
         "up", "-d", ent], timeout=300)
    log(f"{ent}: vuelve a la entrada de antes ({base})")
    escribir_catalogo()


def importar_de_tareas() -> None:
    """Una vez, al instalar: lo que tenia el panel de Ajustes de Tareas (el
    token de GitHub y las apps) pasa al panel nuevo. Si algo no esta, se sigue."""
    tareas = Path("/opt/apps/tareas")
    pro = leer_env(tareas / "pro" / ".env")
    root = leer_env(tareas / "bd" / ".env").get("MARIADB_ROOT_PASSWORD", "")
    bd = pro.get("DB_NAME", "")
    if not (root and re.fullmatch(r"\w+", bd or "")):
        return
    r = subprocess.run(["docker", "exec", "-e", f"MYSQL_PWD={root}", "tareas-bd", "mariadb", "-uroot", "-N", "-B", "-e",
                        f"SELECT clave, valor FROM `{bd}`.ajustes_app WHERE clave LIKE 'despliegue.%'"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        log("aviso: no pude leer los Ajustes de antes (se pueden rellenar en el panel)")
        return
    a = dict(l.split("\t", 1) for l in r.stdout.splitlines() if "\t" in l)
    sueltos = grupos_sueltos()
    grupo_tareas = leer_env(tareas / "dev" / "app.env").get("KEYCLOAK_GRUPO_APP", "").strip("/")
    for pre in ("DEV/", "PRO/"):
        grupo_tareas = grupo_tareas.removeprefix(pre)
    reg = registro()
    if a.get("despliegue.repo") and "tareas" not in reg:
        try:
            m = validar_manifiesto({"ruta": "tareas", "nombre": leer_env(tareas / "pro" / "app.env").get("APP_NOMBRE") or "Tareas",
                                    "grupo": grupo_tareas if GRUPO.match(grupo_tareas or "-") else "",
                                    "entrada": "propia", "prefijo": "conservar", "contenedor": "tareas-{entorno}",
                                    "despliegue": {"tipo": "workflow", "workflow": a.get("despliegue.workflow") or "despliegue.yml",
                                                   "rama": a.get("despliegue.rama") or "main", "anterior": True}},
                                   a["despliegue.repo"])
            guardar_registro(m, a["despliegue.repo"], origen="importada")
            log("Tareas dada de alta con lo de antes")
        except Error as e:
            log(f"aviso: Tareas: {e}")
    try:
        externas = json.loads(a.get("despliegue.externas") or "[]")
    except ValueError:
        externas = []
    for x in externas if isinstance(externas, list) else []:
        try:
            ruta = str(x.get("ruta", ""))
            if ruta in registro():
                continue
            m = validar_manifiesto({"ruta": ruta, "nombre": x.get("nombre"), "grupo": sueltos.get(ruta, ""),
                                    "entrada": "propia", "version": x.get("salud") or "version/",
                                    "despliegue": {"tipo": "workflow", "workflow": x.get("workflow"), "rama": x.get("rama"),
                                                   "campo_entorno": x.get("campo_entorno"), "campo_version": x.get("campo_version"),
                                                   "anterior": bool(x.get("anterior"))}}, str(x.get("repo", "")))
            guardar_registro(m, str(x.get("repo", "")), origen="importada")
            log(f"/{ruta}/ dada de alta con lo de antes")
        except Error as e:
            log(f"aviso: {x.get('ruta')}: {e}")
    token = a.get("despliegue.token", "")
    if token.startswith("cifrado:") and pro.get("SESSION_SECRET_KEY"):
        datos = json.dumps({"cifrado": token[len("cifrado:"):], "clave": pro["SESSION_SECRET_KEY"]})
        r = subprocess.run(["docker", "exec", "-i", PANEL, "python", "-m", "panel.importar"],
                           input=datos, capture_output=True, text=True)
        log("token de GitHub traído de los Ajustes de antes" if r.returncode == 0
            else "aviso: no pude traer el token de GitHub (se pega una vez en Ajustes)")


def instalar(entornos: list[str]) -> None:
    if os.geteuid() != 0:
        raise Error("hay que ejecutarlo como root")
    for prog in ("docker", "git"):
        if not shutil.which(prog):
            raise Error(f"falta {prog}")
    DIR.mkdir(parents=True, exist_ok=True)
    preparar_carpetas()
    c = configurar()
    if subprocess.run(["docker", "network", "inspect", c["RED_PROXY"]], capture_output=True).returncode != 0:
        raise Error(f"no existe la red Docker '{c['RED_PROXY']}' del proxy")
    log("1/5 Keycloak: cliente de la portada y Ajustes")
    cliente_panel(c)
    c = cfg()
    log("2/5 portada y Ajustes (panel)")
    desplegar_panel(version_actual() or "local")
    importar_de_tareas()
    log("3/5 entradas")
    for ent in entornos:
        tomar(ent)
    log("4/5 servicio que se actualiza solo")
    escribir(Path("/etc/systemd/system/servidor-agente.service"), SERVICIO.format(dir=DIR))
    enlace = Path("/usr/local/bin/servidor")
    if not enlace.exists():
        enlace.symlink_to(DIR / "codigo" / "servidor.py")
    # que un cambio de permisos no cuente como cambio local (si no, git no actualiza)
    run(["git", "-C", str(DIR / "codigo"), "config", "core.fileMode", "false"])
    if Path("/run/systemd/system").exists():
        run(["systemctl", "daemon-reload"])
        run(["systemctl", "enable", "--now", "servidor-agente"])
        run(["systemctl", "restart", "servidor-agente"])
    else:
        log("aviso: este sistema no usa systemd: arranca el agente a mano (servidor agente)")
    log("5/5 comprobación")
    time.sleep(5)
    estado()
    c = cfg()
    print(f"\nLISTO. Portada: https://{dominio(c, entornos[0] if entornos else 'pro')}/   "
          f"Ajustes: https://{dominio(c, c['AJUSTES_EN'])}/ajustes/")
    print("Marcha atrás si algo no va: servidor soltar " + " ".join(entornos or ["ENT"]))


def estado() -> None:
    c = cfg()
    print(f"servidor {version_actual() or '?'} · gestiona: {' '.join(c['_gestionados']) or 'ninguna entrada'} · "
          f"Ajustes en {c['AJUSTES_EN'].upper()}")
    print(f"panel: {_salud_panel()} ({leer_env(DIR / 'panel' / '.env').get('PANEL_VERSION', '-')})")
    agente_vivo = subprocess.run(["systemctl", "is-active", "servidor-agente"], capture_output=True, text=True).stdout.strip()
    print(f"agente: {agente_vivo or '?'}")
    for ent in ENTORNOS:
        apps = catalogo()["entradas"][ent]
        print(f"{ent.upper()} https://{dominio(c, ent)}/ : " + (", ".join(f"/{a['ruta']}/" for a in apps) or "sin apps"))


def comprobar() -> None:
    """Lo que el agente prueba antes de quedarse con una version nueva: que
    el codigo carga y genera una configuracion que nginx acepta, sin tocar nada."""
    for ent in cfg()["_gestionados"] or ["dev"]:
        ficheros = ficheros_entrada(ent)
        with tempfile.TemporaryDirectory() as tmp:
            _volcar(Path(tmp), ficheros)
            os.chmod(tmp, 0o755)
            if shutil.which("docker"):
                nginx_valida(Path(tmp))
    catalogo()
    import mapa   # noqa: F401 - si no carga, el agente no arrancaria
    print("ok")


def _bootstrap(args: list[str]) -> None:
    """Primera vez, ejecutado desde curl | python3 -: baja el repositorio y
    sigue con la copia de verdad."""
    repo = os.environ.get("SERVIDOR_REPO", REPO_POR_DEFECTO)
    codigo = DIR / "codigo"
    if not (codigo / ".git").exists():
        DIR.mkdir(parents=True, exist_ok=True)
        run(["git", "clone", "-q", f"https://github.com/{repo}.git", str(codigo)], timeout=300)
    os.execv(sys.executable, [sys.executable, str(codigo / "servidor.py"), *args])


def main(argv: list[str]) -> None:
    orden = argv[1] if len(argv) > 1 else ""
    resto = argv[2:]
    try:
        if orden == "instalar" and not Path(__file__).resolve().is_relative_to(DIR / "codigo") \
                and not os.environ.get("SERVIDOR_SIN_BOOTSTRAP"):
            _bootstrap(argv[1:])
        if orden == "instalar":
            entornos = [e for e in resto if e in ENTORNOS]
            instalar(entornos or ["dev"])
        elif orden == "tomar" and resto:
            tomar(resto[0])
        elif orden == "soltar" and resto:
            soltar(resto[0])
        elif orden == "entrada":
            for ent in cfg()["_gestionados"]:
                aplicar_entrada(ent, forzar_recarga=True)
            escribir_catalogo()
        elif orden == "agente":
            agente()
        elif orden == "actualizar":
            print("actualizado" if actualizar(forzar_panel="--panel" in resto) else "sin cambios")
        elif orden == "comprobar":
            comprobar()
        elif orden == "estado":
            estado()
        elif orden == "verificar" and resto:
            sys.exit(verificar(resto[0], resto[1] if len(resto) > 1 else ""))
        elif orden == "escaneos":
            escaneos(resto[0] if resto else "")
        elif orden == "copias":
            copias(resto)
        elif orden == "red" and len(resto) == 3:
            red_privada(*resto)
        elif orden == "peticiones":
            print(procesar_peticiones())
        else:
            print(__doc__)
            sys.exit(1)
    except Error as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    if "__file__" not in globals():   # curl ... | python3 - instalar
        __file__ = "/dev/stdin"
    main(sys.argv)
