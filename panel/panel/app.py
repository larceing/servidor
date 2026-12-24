# -*- coding: utf-8 -*-
"""Portada (/) y Ajustes (/ajustes/) del servidor.

La entrada de cada entorno (nginx, ver servidor.py) manda aqui "/" (como
/portada/) y "/ajustes/", con X-Entorno (dev o pro); la portada de una app
principal (p. ej. /spsil/, o / de su dominio) llega ademas con X-Principal.
El login es el de Keycloak (cliente propio, Authorization Code; el dominio de
una principal tiene el suyo): nadie ve nada sin entrar, cada uno ve solo las
apps de sus grupos (/DEV/<Grupo>, /PRO/<Grupo>, /PRO/<Principal>/<Grupo> o
un subgrupo) e IT (GRUPO_IT) las ve todas y entra en Ajustes.

Lo que sabe del servidor lo lee de /estado/catalogo.json (lo escribe el
agente); lo que pide al servidor (dar de alta una app, un dominio, un
grupo...) lo deja en /peticiones/ y el agente lo hace. Los despliegues de
las apps con su propio workflow van directos a GitHub."""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import claves, en_curso, github, guardado

ENTORNOS = ("dev", "pro")
NOMBRES = {"dev": "DEV", "pro": "PRO"}
VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
RUTA_RE = re.compile(r"^[a-z][a-z0-9-]{1,30}\Z")
ID_RE = re.compile(r"^(?:[a-z][a-z0-9-]{1,30}\.)?[a-z][a-z0-9-]{1,30}\Z")
FICHERO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}\Z")


def env(k: str, defecto: str = "") -> str:
    return os.environ.get(k, defecto).strip()


def _dir(k: str, defecto: str) -> Path:
    return Path(os.environ.get(k, defecto))


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(SessionMiddleware, secret_key=env("PANEL_CLAVE") or secrets.token_hex(32),
                   session_cookie="servidor_sesion", max_age=12 * 3600, same_site="lax",
                   https_only=env("SESION_SEGURA", "1") == "1")
plantillas = Jinja2Templates(directory=str(Path(__file__).parent / "plantillas"))


# ── datos del servidor ───────────────────────────────────────────────────────

def catalogo() -> dict:
    try:
        return json.loads((_dir("ESTADO_DIR", "/estado") / "catalogo.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"entradas": {}, "apps": [], "sin_alta": [], "dominios": {}}


def dominio(ent: str) -> str:
    return env(f"DOMINIO_{ent.upper()}")


def entorno_de(request: Request) -> str:
    e = request.headers.get("x-entorno", "")
    if e in ENTORNOS:
        return e
    host = request.headers.get("host", "").split(":")[0].lower()
    for ent in ENTORNOS:
        if host and host == dominio(ent):
            return ent
    return env("AJUSTES_EN", "pro") if env("AJUSTES_EN") in ENTORNOS else "pro"


def base_url(ent: str) -> str:
    d = dominio(ent)
    return f"https://{d}" if d else ""


def principales(cat: dict | None = None) -> dict:
    """{ruta: app} de las apps principales dadas de alta."""
    return {a["ruta"]: a for a in (cat or catalogo()).get("apps", []) if a.get("principal")}


def principal_de(request: Request) -> dict | None:
    """La app principal de esta peticion: X-Principal (lo pone la entrada) o su dominio."""
    ps = principales()
    p = request.headers.get("x-principal", "")
    if RUTA_RE.match(p) and p in ps:
        return ps[p]
    host = request.headers.get("host", "").split(":")[0].lower()
    return next((a for a in ps.values() if host and a.get("dominio") == host), None)


def en_dominio_de(request: Request) -> dict | None:
    """La principal si se esta entrando por su dominio (su login es otro cliente)."""
    p = principal_de(request)
    host = request.headers.get("host", "").split(":")[0].lower()
    return p if p and p.get("dominio") and host == p["dominio"] else None


def cliente_del_dominio(request: Request) -> dict | None:
    """La principal de cuyo dominio es esta peticion, mirando solo el host."""
    host = request.headers.get("host", "").split(":")[0].rstrip(".").lower()
    return next((a for a in principales().values() if host and a.get("dominio") == host), None)


# Lo unico de /ajustes/ que existe en el dominio de un cliente: el login, su portada y sus propios ajustes.
EN_SU_DOMINIO_RE = re.compile(r"^/ajustes/(?:|entrar|entrar/vuelta|salir|salud|marca/|estaticos/.*)\Z")


@app.middleware("http")
async def ajustes_generales_fuera_del_cliente(request: Request, call_next):
    """Los Ajustes del servidor (y su API) no se sirven en el dominio de un cliente, ni a IT."""
    camino = request.url.path
    if camino.startswith("/ajustes/") and not EN_SU_DOMINIO_RE.match(camino) and cliente_del_dominio(request):
        return Response(status_code=404)
    return await call_next(request)


@app.middleware("http")
async def cabeceras_de_seguridad(request: Request, call_next):
    """Ninguna otra web puede meter el panel en un marco, ni saber desde dónde se sale."""
    r = await call_next(request)
    r.headers.setdefault("X-Content-Type-Options", "nosniff")
    r.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    r.headers.setdefault("Referrer-Policy", "same-origin")
    r.headers.setdefault("Content-Security-Policy", "frame-ancestors 'self'; object-src 'none'; base-uri 'self'")
    return r


def solo_it_host(request: Request) -> str:
    """El host si es uno de «Solo IT» (su login vuelve a él, no a PRO)."""
    host = request.headers.get("host", "").split(":")[0].lower()
    return host if host and host in (catalogo().get("solo_it") or {}) else ""


def base_de(request: Request) -> str:
    p = en_dominio_de(request)
    if p:
        return f"https://{p['dominio']}"
    h = solo_it_host(request)
    return f"https://{h}" if h else base_url(entorno_de(request))


def cliente_de(request: Request) -> tuple:
    """(client_id, secret) del login de esta portada."""
    p = en_dominio_de(request)
    if p:
        k = p["ruta"].upper().replace("-", "_")
        if env(f"KEYCLOAK_CLIENTE_{k}"):
            return env(f"KEYCLOAK_CLIENTE_{k}"), env(f"KEYCLOAK_SECRETO_{k}")
    return env("KEYCLOAK_CLIENTE", "servidor"), env("KEYCLOAK_SECRETO")


# ── sesion y login con Keycloak ──────────────────────────────────────────────

def usuario(request: Request) -> str:
    return request.session.get("usuario", "")


def grupos(request: Request) -> list:
    return request.session.get("grupos") or []


def es_it(request: Request) -> bool:
    it = env("GRUPO_IT", "IT").strip("/")
    return bool(it) and it in grupos(request)


def normalizar(gs) -> list:
    return sorted({g.strip().strip("/") for g in (gs or []) if isinstance(g, str) and g.strip().strip("/")})


def puede_ver(grupos_app, mios: list, it: bool) -> bool:
    """grupos_app: uno o varios (camino entero); vale con estar en uno o en un subgrupo."""
    if it:
        return True
    lista = [grupos_app] if isinstance(grupos_app, str) else list(grupos_app or [])
    for g in (x.strip("/") for x in lista if isinstance(x, str)):
        if g and any(x == g or x.startswith(g + "/") for x in mios):
            return True
    return False


def _siguiente_valido(n: str) -> str:
    return n if n.startswith("/") and not n.startswith("//") and "\\" not in n else "/"


def _kc(camino: str) -> str:
    """Las llamadas de servidor a servidor pueden ir por dentro (KEYCLOAK_INTERNO)."""
    return (env("KEYCLOAK_INTERNO") or env("KEYCLOAK_ISSUER")).rstrip("/") + camino


@app.get("/ajustes/entrar")
def entrar(request: Request, next: str = "/"):
    if solo_it_host(request):
        # NPM manda la consulta original suelta (?next=/camino&a=1&b=2): vuelve entera
        resto = [(k, v) for k, v in request.query_params.multi_items() if k != "next"]
        if resto:
            next = f"{next}?{urlencode(resto)}"
    estado = secrets.token_urlsafe(24)
    base = base_de(request)
    request.session["login"] = {"estado": estado, "next": _siguiente_valido(next), "base": base}
    q = urlencode({"client_id": cliente_de(request)[0], "response_type": "code", "scope": "openid",
                   "redirect_uri": f"{base}/ajustes/entrar/vuelta", "state": estado})
    return RedirectResponse(f"{env('KEYCLOAK_ISSUER').rstrip('/')}/protocol/openid-connect/auth?{q}", status_code=303)


def canjear_codigo(code: str, redirect_uri: str, cliente: tuple = ()) -> dict:
    """{usuario, grupos, id_token} o {} si Keycloak no lo acepta."""
    cid, secreto = cliente or (env("KEYCLOAK_CLIENTE", "servidor"), env("KEYCLOAK_SECRETO"))
    try:
        r = httpx.post(_kc("/protocol/openid-connect/token"), timeout=10, data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
            "client_id": cid, "client_secret": secreto})
        if r.status_code != 200:
            return {}
        tok = r.json()
        u = httpx.get(_kc("/protocol/openid-connect/userinfo"), timeout=10,
                      headers={"Authorization": f"Bearer {tok['access_token']}"})
        if u.status_code != 200:
            return {}
        datos = u.json()
    except (httpx.HTTPError, ValueError, KeyError):
        return {}
    if not datos.get("preferred_username"):
        return {}
    return {"usuario": datos["preferred_username"], "grupos": normalizar(datos.get("groups")),
            "id_token": tok.get("id_token") or "", "refresco": tok.get("refresh_token") or ""}


# Para lo que enseña la infraestructura entera (el mapa) no basta con la sesión de 12 h: el permiso
# se vuelve a preguntar a Keycloak. Va en memoria y no en la cookie; al reiniciar el panel, se entra
# otra vez (Keycloak no pide la contraseña si su sesión sigue abierta).
REVISAR = 15 * 60          # cada cuánto se vuelve a preguntar
SIN_KEYCLOAK = 60 * 60     # si Keycloak no contesta, lo último que dijo vale como mucho esto
_vivas: dict = {}          # sid -> {usuario, host, cliente, refresco, visto, desde, cerrojo}


def _host(request: Request) -> str:
    return request.headers.get("host", "").split(":")[0].lower()


def recordar(request: Request, datos: dict) -> str:
    t = time.time()
    for k in [k for k, v in list(_vivas.items()) if t - v["desde"] > 12 * 3600]:
        _vivas.pop(k, None)
    sid = secrets.token_urlsafe(24)
    _vivas[sid] = {"usuario": datos["usuario"], "host": _host(request), "cliente": cliente_de(request),
                   "refresco": datos.get("refresco", ""), "visto": t, "desde": t, "cerrojo": threading.Lock()}
    return sid


def renovar(v: dict) -> list | None:
    """Los grupos de ahora mismo, o None si Keycloak ya no acepta la sesión. httpx.HTTPError si no contesta."""
    if not v["refresco"]:
        return None
    r = httpx.post(_kc("/protocol/openid-connect/token"), timeout=10, data={
        "grant_type": "refresh_token", "refresh_token": v["refresco"], "client_id": v["cliente"][0], "client_secret": v["cliente"][1]})
    if r.status_code >= 500:
        raise httpx.HTTPError(f"Keycloak responde {r.status_code}")
    if r.status_code != 200:
        return None
    tok = r.json()
    v["refresco"] = tok.get("refresh_token") or v["refresco"]
    u = httpx.get(_kc("/protocol/openid-connect/userinfo"), timeout=10, headers={"Authorization": f"Bearer {tok['access_token']}"})
    if u.status_code >= 500:
        raise httpx.HTTPError(f"Keycloak responde {u.status_code}")
    datos = u.json() if u.status_code == 200 else {}
    return normalizar(datos.get("groups")) if datos.get("preferred_username") == v["usuario"] else None


def sigue_siendo_it(request: Request) -> bool:
    """True si Keycloak ha dicho hace poco que esta persona es de IT."""
    sid = request.session.get("sid", "")
    v = _vivas.get(sid)
    if not v or v["host"] != _host(request) or v["usuario"] != usuario(request) or time.time() - v["desde"] > 12 * 3600:
        return False
    with v["cerrojo"]:
        if time.time() - v["visto"] < REVISAR:
            return _vivas.get(sid) is v
        try:
            gs = renovar(v)
        except (httpx.HTTPError, ValueError, KeyError):
            return time.time() - v["visto"] < SIN_KEYCLOAK
        if gs is None or env("GRUPO_IT", "IT").strip("/") not in gs:
            _vivas.pop(sid, None)
            return False
        v["visto"] = time.time()
        return True


@app.get("/ajustes/entrar/vuelta")
def vuelta(request: Request, code: str = "", state: str = ""):
    login = request.session.pop("login", None) or {}
    if not code or not state or not secrets.compare_digest(state, login.get("estado", "")):
        return RedirectResponse("/ajustes/entrar?next=/", status_code=303)
    base = base_de(request)   # la de esta peticion, no la de la sesion (que la pone el navegador)
    datos = canjear_codigo(code, f"{base}/ajustes/entrar/vuelta", cliente_de(request))
    if not datos:
        return Response("Keycloak no ha aceptado el inicio de sesión. Vuelve a intentarlo desde el inicio.",
                        status_code=400, media_type="text/plain; charset=utf-8")
    request.session.clear()
    request.session.update({"usuario": datos["usuario"], "grupos": datos["grupos"],
                            "csrf": secrets.token_urlsafe(24), "sid": recordar(request, datos),
                            # sin el id_token Keycloak pregunta al salir; si es enorme no cabe en la cookie
                            "id_token": datos["id_token"] if len(datos["id_token"]) < 1800 else ""})
    return RedirectResponse(login.get("next") or "/", status_code=303)


@app.get("/ajustes/salir")
def salir(request: Request):
    id_token = request.session.get("id_token", "")
    _vivas.pop(request.session.get("sid", ""), None)
    request.session.clear()
    p = principal_de(request)
    vuelta = f"{base_de(request)}/" if en_dominio_de(request) or not p else f"{base_de(request)}/{p['ruta']}/"
    q = {"client_id": cliente_de(request)[0], "post_logout_redirect_uri": vuelta}
    if id_token:
        q["id_token_hint"] = id_token
    return RedirectResponse(f"{env('KEYCLOAK_ISSUER').rstrip('/')}/protocol/openid-connect/logout?{urlencode(q)}",
                            status_code=303)


@app.get("/ajustes/solo-it/comprobar")
def solo_it_comprobar(request: Request):
    """Lo pregunta Nginx Proxy Manager (auth_request) en los hosts de «Solo IT»:
    204 si es una persona de IT, 401 si no ha entrado (le lleva al login), 403 si no es de IT."""
    if not usuario(request):
        return Response(status_code=401)
    return Response(status_code=204 if es_it(request) else 403)


@app.api_route("/ajustes/salud", methods=["GET", "HEAD"])
def salud():
    return JSONResponse({"ok": True, "version": env("VERSION", "local")})


# ── portada ──────────────────────────────────────────────────────────────────

ICONO_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9._-][A-Za-z0-9._/-]{0,99}\Z")
TITULOS = {"pro": "Producción", "dev": "Pruebas"}
SUBTITULOS = {"pro": "Las aplicaciones en uso.", "dev": "Versiones en pruebas: los datos de aquí no son los reales."}


def _enlace(a: dict, host_aqui: str) -> str:
    """A donde lleva su tarjeta: su camino, o su dominio si esta en otro."""
    cam = a.get("camino") or f"/{a['ruta']}/"
    h = a.get("host") or ""
    return cam if not h or h == host_aqui else f"https://{h}{cam}"


COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}\Z")
COLOR_NUESTRO = "#1D4F7A"


def _letra_sobre(color: str) -> str:
    """Blanco o casi negro: el que mejor se lee encima de ese color (contraste WCAG)."""
    def lin(v: float) -> float:
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    r, g, b = (lin(int(color[i:i + 2], 16) / 255) for i in (1, 3, 5))
    luz = 0.2126 * r + 0.7152 * g + 0.0722 * b
    return "#fff" if 1.05 / (luz + 0.05) >= (luz + 0.05) / 0.06 else "#1a1a1a"


def marca_de(p: dict | None) -> dict:
    """Lo único que cambia de una portada a otra: nombre, logo y colores."""
    nombre = p["nombre"] if p else env("MARCA_NOMBRE", "Arce Data Lab")
    color = (p or {}).get("color") or ""
    cabecera = (p or {}).get("color_cabecera") or ""
    color = color if COLOR_RE.match(color) else COLOR_NUESTRO
    cabecera = cabecera if COLOR_RE.match(cabecera) else ""
    logo = (p or {}).get("logo") or ""
    hay = bool(p and FICHERO_RE.match(logo) and (_dir("ESTADO_DIR", "/estado") / "estaticos" / p["ruta"] / logo).is_file())
    return {"nombre": nombre, "siglas": "".join(x[0] for x in nombre.split()[:2]).upper(), "color": color,
            "sobre_color": _letra_sobre(color), "cabecera": cabecera, "sobre_cabecera": _letra_sobre(cabecera) if cabecera else "",
            "logo": f"/ajustes/estaticos/{p['ruta']}/{logo}" if hay else ""}


def enlace_ajustes(p: dict | None) -> str:
    """Los ajustes de esta portada: los de un cliente llevan a los suyos, nunca a los generales."""
    general = f"{base_url(env('AJUSTES_EN', 'pro'))}/ajustes/"
    if not p:
        return general
    return f"https://{p['dominio']}/ajustes/" if p.get("dominio") else f"{general}de/{p['ruta']}/"


@app.get("/portada/")
def portada(request: Request):
    p = principal_de(request)
    inicio = "/" if not p or en_dominio_de(request) else f"/{p['ruta']}/"
    if not usuario(request):
        return RedirectResponse(f"/ajustes/entrar?next={inicio}", status_code=303, headers={"Cache-Control": "no-store"})
    ent = entorno_de(request)
    it = es_it(request)
    host = request.headers.get("host", "").split(":")[0].lower()
    todas = [a for a in catalogo().get("entradas", {}).get(ent, []) if not a.get("oculta")]
    mios = grupos(request)
    if p:
        apps = [a for a in todas if a.get("dentro") == p["ruta"] and puede_ver(a.get("grupos") or a.get("grupo", ""), mios, it)]
        titulo, sub = p["nombre"], ("" if en_dominio_de(request) else f"{SUBTITULOS[ent]}")
    else:
        dentro = {}
        for a in todas:
            if a.get("dentro") and puede_ver(a.get("grupos") or a.get("grupo", ""), mios, it):
                dentro[a["dentro"]] = True
        apps = [a for a in todas if not a.get("dentro") and (
            puede_ver(a.get("grupos") or a.get("grupo", ""), mios, it) or (a.get("principal") and dentro.get(a["ruta"])))]
        titulo, sub = TITULOS[ent], SUBTITULOS[ent]
    apps = [{**a, "enlace": _enlace(a, host),
             "salud_url": "" if a.get("principal") else _enlace(a, host) + (a.get("salud") or "version/"),
             "icono_url": _enlace(a, host) + a["icono"] if ICONO_RE.match(a.get("icono") or "") else ""} for a in apps]
    nombres = [a["nombre"].lower() for a in apps]
    for a in apps:   # dos con el mismo nombre: se distinguen por su ruta
        a["repetida"] = nombres.count(a["nombre"].lower()) > 1
    propio = bool(en_dominio_de(request))
    r = plantillas.TemplateResponse(request, "portada.html", {
        "usuario": usuario(request), "it": it, "apps": apps, "entorno": ent, "titulo": titulo, "sub": sub,
        "marca": marca_de(p), "principal": bool(p), "propio": propio, "volver": "/" if p and not propio else "",
        "version": env("VERSION", "local"), "mapa": _ve_mapa(request),
        "ajustes": enlace_ajustes(p)})
    r.headers["Cache-Control"] = "no-store"
    # la portada solo puede pedir y mandar datos a su propia dirección
    r.headers["Content-Security-Policy"] = "connect-src 'self' blob: data:; frame-ancestors 'self'; object-src 'none'; base-uri 'self'"
    return r


@app.get("/ajustes/estaticos/{ruta}/{fichero:path}")
def estatico(ruta: str, fichero: str):
    """Logo y /marca/ de la portada de una principal en su dominio (los copia el servidor)."""
    partes = fichero.split("/")
    if not RUTA_RE.match(ruta) or not partes or not all(FICHERO_RE.match(x) for x in partes):
        return Response(status_code=404)
    base = (_dir("ESTADO_DIR", "/estado") / "estaticos" / ruta).resolve()
    f = (base / fichero).resolve()
    if not f.is_relative_to(base) or not f.is_file():
        return Response(status_code=404)
    tipos = {"webp": "image/webp", "png": "image/png", "svg": "image/svg+xml", "ico": "image/x-icon", "jpg": "image/jpeg",
             "jpeg": "image/jpeg", "css": "text/css", "js": "text/javascript", "woff": "font/woff", "woff2": "font/woff2"}
    return Response(f.read_bytes(), media_type=tipos.get(f.suffix.lstrip(".").lower(), "application/octet-stream"),
                    headers={"Cache-Control": "public, max-age=3600", "X-Content-Type-Options": "nosniff"})


# ── el mapa del servidor (solo IT) ────────────────────────────────────────────

MAPA_EN = ("dev", "pro")
MAPA_TIPOS = {"js": "text/javascript", "css": "text/css", "glb": "model/gltf-binary"}


def _ve_mapa(request: Request) -> bool:
    """IT, y solo en la dirección del propio entorno: ni en la de un cliente ni en otra."""
    ent = entorno_de(request)
    return es_it(request) and ent in MAPA_EN and _host(request) == dominio(ent) and not principal_de(request)


@app.get("/ajustes/mapa/datos.json")
def mapa_datos(request: Request):
    """Lo que escribe mapa.py cada minuto. Si el dato es viejo, nada sale como «bien»."""
    if not _ve_mapa(request):
        return Response(status_code=404)
    if not sigue_siendo_it(request):
        return JSONResponse({"error": "Hay que volver a comprobar tu permiso."}, status_code=401, headers={"Cache-Control": "no-store"})
    try:
        datos = json.loads((_dir("ESTADO_DIR", "/estado") / "mapa.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return JSONResponse({"error": "El servidor aún no ha mandado el primer latido. Tarda un par de minutos."}, status_code=503,
                            headers={"Cache-Control": "no-store"})
    datos["viejo"] = datos.get("fecha", "") < (datetime.now(timezone.utc) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    if datos["viejo"]:
        for x in datos.get("piezas", []):
            x["s"], x["que"] = "sinvig", "No se sabe: el servidor ha dejado de mandar latidos"
    return JSONResponse(datos, headers={"Cache-Control": "no-store"})


@app.get("/ajustes/mapa/{fichero:path}")
def mapa_fichero(request: Request, fichero: str):
    base = Path(__file__).parent / "mapa"
    partes = fichero.split("/")
    f = base.joinpath(*partes) if all(FICHERO_RE.match(x) for x in partes) else None
    tipo = MAPA_TIPOS.get(f.suffix.lstrip(".")) if f else None
    if not tipo or not _ve_mapa(request) or not f.is_file():
        return Response(status_code=404)
    return Response(f.read_bytes(), media_type=tipo, headers={
        "Cache-Control": "private, max-age=86400" if partes[0] == "three" or tipo.startswith("model") else "no-cache",   # lo nuestro, siempre el de esta versión
        "X-Content-Type-Options": "nosniff"})


# ── Ajustes (solo IT) ────────────────────────────────────────────────────────

def version_en(ent: str, ruta: str, camino: str, host: str = "") -> dict:
    """Lo que dice la app en ese entorno, preguntando a su entrada por dentro.
    ruta: 'tareas' o 'spsil/tareas' (sin barras); host: su dominio si va por otro."""
    try:
        r = httpx.get(f"http://entrada-{ent}/{ruta.strip('/')}/{camino.lstrip('/')}", timeout=4, follow_redirects=False,
                      headers={"Host": host or dominio(ent) or "localhost", "X-Forwarded-Proto": "https", "Accept": "application/json"})
    except httpx.HTTPError:
        return {"ok": False, "version": "", "detalle": "no responde"}
    if r.status_code != 200:
        return {"ok": False, "version": "", "detalle": f"responde {r.status_code}"}
    try:
        d = r.json()
        v = str(d.get("version") or "") if isinstance(d, dict) else ""
    except ValueError:
        v = ""
    return {"ok": True, "version": v if VERSION_RE.match(v) else "", "detalle": "" if v else "responde, sin decir versión"}


def _peticiones_en_cola() -> list:
    d = _dir("PETICIONES_DIR", "/peticiones")
    try:
        return sorted(p.stem for p in d.glob("*.json"))
    except OSError:
        return []


def _resultados(limite: int = 10) -> list:
    d = _dir("ESTADO_DIR", "/estado") / "resultados"
    salida = []
    try:
        # por fecha: los nombres no ordenan bien (los de la API empiezan por «claude-…»)
        for p in sorted(d.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:limite]:
            try:
                salida.append(json.loads(p.read_text(encoding="utf-8")))
            except ValueError:
                pass
    except OSError:
        pass
    return salida


def pedir(request: Request | None, accion: str, datos: dict, quien: str = "") -> str:
    """Deja la peticion para el agente del servidor (escritura atomica).
    quien: la persona de la sesion, o "api:<clave>" si llega por la API."""
    d = _dir("PETICIONES_DIR", "/peticiones")
    pid = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f") + "-" + secrets.token_hex(3)
    tmp = d / f".{pid}.tmp"
    tmp.write_text(json.dumps({"accion": accion, "datos": datos, "quien": quien or usuario(request),
                               "fecha": datetime.now(timezone.utc).isoformat()}), encoding="utf-8")
    os.replace(tmp, d / f"{pid}.json")
    return pid


def _agente_vivo(cat: dict) -> bool:
    latido = cat.get("latido", "")
    hace = (datetime.now(timezone.utc) - timedelta(minutes=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return bool(latido) and latido >= hace


def tarjetas(cat: dict) -> list:
    """Una por app: las dadas de alta y las que solo tienen su ruta de antes."""
    lista, resultados = [], _resultados(30)
    for a in cat.get("apps", []):
        if not a.get("principal"):
            lista.append({**a, "id": a.get("id") or a["ruta"], "dentro": a.get("dentro") or "", "alta": True})
    for s in cat.get("sin_alta", []):
        nombre = next((x["nombre"] for e in ENTORNOS for x in cat.get("entradas", {}).get(e, []) if x["ruta"] == s["ruta"]), s["ruta"])
        salud = next((x["salud"] for e in ENTORNOS for x in cat.get("entradas", {}).get(e, []) if x["ruta"] == s["ruta"]), "version/")
        lista.append({"ruta": s["ruta"], "id": s["ruta"], "dentro": "", "nombre": nombre, "grupo": s.get("grupo", ""), "version": salud,
                      "despliegue": {"tipo": "ninguno"}, "alta": False, "repo": "", "dominio": ""})

    def donde(t: dict, e: str) -> dict:
        d = (t.get("donde") or {}).get(e) or {}
        return {"host": d.get("host") or dominio(e), "camino": d.get("camino") or f"/{t['ruta']}/"}
    trabajos = [(t, e) for t in lista for e in ENTORNOS]
    with ThreadPoolExecutor(max_workers=8) as pool:
        vers = list(pool.map(lambda te: version_en(te[1], donde(*te)["camino"], te[0].get("version") or "version/",
                                                   donde(*te)["host"]), trabajos))
    for t in lista:
        t["entornos"] = []
    for (t, e), v in zip(trabajos, vers):
        w = donde(t, e)
        t["entornos"].append({"nombre": e, "url": f"https://{w['host']}{w['camino']}" if w["host"] else "", **v})
    for t in lista:
        d = t["despliegue"]
        t["pendientes"], t["ejecuciones"], t["error"] = [], [], ""
        if d["tipo"] == "workflow" and guardado.hay_token():
            try:
                t["pendientes"] = github.pendientes(d)
                t["ejecuciones"] = github.ejecuciones(d)
            except github.GitHubError as e:
                t["error"] = str(e)
        if d["tipo"] == "servidor":
            vs = t.get("versiones", {})
            est = t.get("estandar_estado") or {}
            cop = t.get("copias_estado") or {}
            for e in t["entornos"]:
                e["version"] = e["version"] or vs.get(e["nombre"], "")
                e["estandar"] = est.get(e["nombre"]) or {}
                e["copia"] = cop.get(e["nombre"])   # None: no tiene copias cada noche
        t["version_dev"] = next((e["version"] for e in t["entornos"] if e["nombre"] == "dev"), "")
        t["version_pro"] = next((e["version"] for e in t["entornos"] if e["nombre"] == "pro"), "")
        # lo que GitHub esta desplegando (no las pruebas de un PR)
        t["en_marcha_github"] = next((r for r in t["ejecuciones"] if r.get("evento") in ("push", "workflow_dispatch", "release")
                                      and r.get("estado") in ("queued", "in_progress", "waiting", "pending", "requested")), None)
        t["en_curso"] = None
        if t.get("alta"):
            ent = (en_curso.leer().get(t["id"]) or {}).get("entorno", "")
            viva = next((e["version"] for e in t["entornos"] if e["nombre"] == ent), "")
            t["en_curso"] = en_curso.resolver(t["id"], d["tipo"], viva, t["ejecuciones"], resultados)
        vistas = []
        for e in ENTORNOS:
            x = next((x for x in cat.get("entradas", {}).get(e, []) if (x.get("id") or x["ruta"]) == t["id"]), None)
            vistas += (x.get("grupos") or ([x["grupo"]] if x.get("grupo") else [])) if x else []
        t["vista_por"] = list(dict.fromkeys(vistas))
        t["ocupada"] = bool((t["en_curso"] and not t["en_curso"].get("fallo")) or t["en_marcha_github"])
    return lista


def secciones(cat: dict, lista: list) -> list:
    """Ajustes por apps: las sueltas y luego cada principal con sus subapps."""
    salida = [{"principal": None, "tarjetas": [t for t in lista if not t.get("dentro")]}]
    for p in principales(cat).values():
        salida.append({"principal": p, "tarjetas": [t for t in lista if t.get("dentro") == p["ruta"]]})
    return salida


def _solo_it(request: Request):
    """None si vale; si no, la respuesta que toca."""
    ent = entorno_de(request)
    if ent != env("AJUSTES_EN", "pro") and base_url(env("AJUSTES_EN", "pro")):
        return RedirectResponse(f"{base_url(env('AJUSTES_EN', 'pro'))}/ajustes/", status_code=303)
    if not usuario(request):
        return RedirectResponse("/ajustes/entrar?next=/ajustes/", status_code=303)
    if not es_it(request):
        return plantillas.TemplateResponse(request, "ajustes.html", {
            "usuario": usuario(request), "sin_permiso": True, "marca": marca_de(None), "entorno": entorno_de(request),
            "version": env("VERSION", "local")},
                                           status_code=403)
    return None


def avisar(request: Request, tipo: str, texto: str) -> None:
    request.session.setdefault("avisos", []).append({"tipo": tipo, "texto": texto[:600]})


@app.get("/ajustes/")
def ajustes(request: Request):
    p = cliente_del_dominio(request)
    return pagina_cliente(request, p) if p else pagina_ajustes(request)


# ── los ajustes de un cliente ────────────────────────────────────────────────
# En su dominio son /ajustes/; sin dominio, /ajustes/de/<ruta>/. Solo lo suyo.

def _solo_it_cliente(request: Request, p: dict, aqui: str):
    """None si vale; si no, la respuesta que toca."""
    if not usuario(request):
        return RedirectResponse(f"/ajustes/entrar?next={aqui}", status_code=303)
    if not es_it(request):
        return plantillas.TemplateResponse(request, "ajustes_cliente.html", {
            "usuario": usuario(request), "sin_permiso": True, "marca": marca_de(p), "entorno": entorno_de(request),
            "volver": "/" if cliente_del_dominio(request) else f"/{p['ruta']}/", "version": env("VERSION", "local")},
                                           status_code=403)
    return None


def pagina_cliente(request: Request, p: dict):
    suyo = bool(cliente_del_dominio(request))
    aqui = "/ajustes/" if suyo else f"/ajustes/de/{p['ruta']}/"
    no = _solo_it_cliente(request, p, aqui)
    if no is not None:
        return no
    cat = catalogo()
    suyas = {**cat, "sin_alta": [], "apps": [a for a in cat.get("apps", []) if a.get("dentro") == p["ruta"]]}
    r = plantillas.TemplateResponse(request, "ajustes_cliente.html", {
        "usuario": usuario(request), "sin_permiso": False, "marca": marca_de(p), "principal": p, "aqui": aqui,
        "volver": "/" if suyo else f"/{p['ruta']}/", "tarjetas": tarjetas(suyas), "nombres": NOMBRES,
        "entorno": entorno_de(request), "avisos": request.session.pop("avisos", []),
        "csrf": request.session.setdefault("csrf", secrets.token_urlsafe(24)), "version": env("VERSION", "local")})
    r.headers["Cache-Control"] = "no-store"
    return r


async def _guardar_marca(request: Request, p: dict, aqui: str):
    """Solo sus colores: lo demas de su portada se queda como estaba."""
    if _solo_it_cliente(request, p, aqui) is not None:
        return Response(status_code=403)
    form = await request.form()
    if not secrets.compare_digest(str(form.get("csrf", "")), request.session.get("csrf", "-")):
        return Response(status_code=403)
    colores = {k: str(form.get(k, "")).strip() for k in ("color", "color_cabecera")}
    if any(v and not COLOR_RE.match(v) for v in colores.values()):
        avisar(request, "mal", "Los colores van como #1D4F7A.")
    else:
        pedir(request, "principal_ajustes", {
            "id": p["ruta"], "tema": p.get("tema") or "", "logo": p.get("logo") or "",
            "redirigir": " ".join(f"{r}>{d}" for r, d in (p.get("redirigir") or {}).items()), **colores})
        avisar(request, "bien", "Colores guardados. Se verán en menos de un minuto.")
    return RedirectResponse(aqui, status_code=303)


@app.post("/ajustes/marca/")
async def marca_en_su_dominio(request: Request):
    p = cliente_del_dominio(request)
    return await _guardar_marca(request, p, "/ajustes/") if p else Response(status_code=404)


@app.get("/ajustes/de/{ruta}/")
def ajustes_de(request: Request, ruta: str):
    p = principales().get(ruta)
    if not p:
        return Response(status_code=404)
    ent = env("AJUSTES_EN", "pro")
    if p.get("dominio") or (entorno_de(request) != ent and base_url(ent)):
        return RedirectResponse(enlace_ajustes(p), status_code=303)
    return pagina_cliente(request, p)


@app.post("/ajustes/de/{ruta}/marca/")
async def marca_de_cliente(request: Request, ruta: str):
    p = principales().get(ruta)
    return await _guardar_marca(request, p, f"/ajustes/de/{ruta}/") if p else Response(status_code=404)


def pagina_ajustes(request: Request, clave_nueva: dict | None = None):
    no = _solo_it(request)
    if no is not None:
        return no
    cat = catalogo()
    en_cola = _peticiones_en_cola()
    lista = tarjetas(cat)
    r = plantillas.TemplateResponse(request, "ajustes.html", {
        "usuario": usuario(request), "sin_permiso": False, "marca": marca_de(None),
        "entorno": entorno_de(request), "cat": cat, "tarjetas": lista,
        "secciones": secciones(cat, lista), "principales": sorted(principales(cat)),
        "token": guardado.hay_token(), "en_cola": en_cola, "resultados": _resultados(),
        "algo_en_curso": bool(en_curso.leer()),
        "agente_vivo": _agente_vivo(cat), "avisos": request.session.pop("avisos", []),
        "csrf": request.session.setdefault("csrf", secrets.token_urlsafe(24)), "nombres": NOMBRES,
        "portada": "/", "version": env("VERSION", "local"),
        "claves": claves.listar(), "api_registro": claves.registro(15), "clave_nueva": clave_nueva,
        "api_base": f"{base_url(env('AJUSTES_EN', 'pro'))}{API}"})
    r.headers["Cache-Control"] = "no-store"
    return r


async def _form(request: Request):
    """El formulario, si es de IT y trae el csrf de su sesion; si no, None."""
    if _solo_it(request) is not None:
        return None
    form = await request.form()
    if not secrets.compare_digest(str(form.get("csrf", "")), request.session.get("csrf", "-")):
        return None
    return form


class NoSePuede(Exception):
    """Un despliegue que no se pide; el texto es para quien lo pidio. codigo: el HTTP para la API."""
    def __init__(self, texto: str, codigo: int = 400):
        super().__init__(texto)
        self.codigo = codigo


def desplegar(a: dict, ent: str, version: str, quien: str) -> str:
    """Pide una version (o "anterior") de una app en un entorno. Lo usan el
    boton «Poner» y la API. Devuelve el aviso; si no se puede, NoSePuede."""
    if ent not in ENTORNOS or not VERSION_RE.match(version):
        raise NoSePuede("Datos no válidos.")
    d = a["despliegue"]
    if d["tipo"] == "workflow" and version == "anterior" and not d.get("anterior"):
        raise NoSePuede(f"El workflow de {a['nombre']} no sabe volver a la anterior: escribe la versión.")
    if d["tipo"] not in ("workflow", "servidor"):
        raise NoSePuede(f"{a['nombre']} no dice cómo se despliega.")
    _reservar(a, ent, version, quien)
    try:
        if d["tipo"] == "workflow":
            github.lanzar(d, ent, version)
        else:
            pedir(None, "desplegar", {"id": a["id"], "entorno": ent, "version": version}, quien=quien)
    except github.GitHubError as e:
        en_curso.soltar(a["id"])
        raise NoSePuede(str(e), 502) from e
    que = "la versión anterior" if version == "anterior" else version
    return f"Pedido: {que} de {a['nombre']} en {NOMBRES[ent]}. Tarda unos minutos."


def version_para_pro(a: dict) -> tuple:
    """(lo que tiene DEV, lo que tiene PRO) de una app, para «Pasar a PRO»."""
    d = a["despliegue"]
    if d["tipo"] == "servidor":
        vs = a.get("versiones") or {}
        return vs.get("dev", ""), vs.get("pro", "")
    return tuple(version_en(e, _donde(a, e)[0], a.get("version") or "version/", _donde(a, e)[1])["version"]
                 for e in ("dev", "pro"))


def pasar(a: dict, quien: str) -> str:
    """Lo que tiene DEV pasa a PRO (y si GitHub pide aprobacion, se aprueba sola)."""
    if a.get("principal"):
        raise NoSePuede("Esa app no está dada de alta.", 404)
    d = a["despliegue"]
    v, en_pro = version_para_pro(a)
    if not VERSION_RE.match(v or "") or v == "anterior":
        raise NoSePuede(f"No sé qué versión tiene {a['nombre']} en DEV: escríbela en «Poner» de PRO.", 409)
    if en_pro == v:
        return f"PRO ya tiene {v} de {a['nombre']}, lo mismo que DEV: no hay nada que pasar."
    if d["tipo"] not in ("workflow", "servidor"):
        raise NoSePuede(f"{a['nombre']} no dice cómo se despliega.")
    _reservar(a, "pro", v, quien)
    try:
        if d["tipo"] == "workflow":
            github.pasar_a_pro(d, v)
        else:
            pedir(None, "desplegar", {"id": a["id"], "entorno": "pro", "version": v}, quien=quien)
    except github.GitHubError as e:
        en_curso.soltar(a["id"])
        raise NoSePuede(str(e), 502) from e
    return f"Pedido: {v} de {a['nombre']} a PRO. Tarda unos minutos; la tarjeta lo dirá."


def _reservar(a: dict, ent: str, version: str, quien: str) -> None:
    """Que no se pidan dos despliegues de la misma app a la vez (en ninguna pestaña, ni por la API)."""
    otro = en_curso.reservar(a["id"], ent, version, quien)
    if otro:
        raise NoSePuede(f"{a['nombre']} ya se está desplegando ({otro['version']} en {NOMBRES.get(otro['entorno'], otro['entorno'])}, "
                        f"pedido por {otro['quien']}). Espera a que acabe.", 409)


def _volver() -> RedirectResponse:
    return RedirectResponse("/ajustes/", status_code=303)


def _app(ida: str) -> dict | None:
    """La app dada de alta con ese id (su ruta; una subapp, principal.ruta)."""
    for a in catalogo().get("apps", []):
        a = {**a, "id": a.get("id") or a["ruta"], "dentro": a.get("dentro") or ""}
        if a["id"] == ida:
            return a
    return None


def _id(form) -> str:
    v = str(form.get("id") or form.get("ruta") or "")
    return v if ID_RE.match(v) else ""


def _donde(a: dict, ent: str) -> tuple:
    d = (a.get("donde") or {}).get(ent) or {}
    return d.get("camino") or f"/{a['ruta']}/", d.get("host") or ""


@app.post("/ajustes/github/")
async def guardar_github(request: Request):
    form = await _form(request)
    if form is None:
        return Response(status_code=403)
    tok = str(form.get("token", "")).strip()
    if tok:
        if not re.fullmatch(r"[A-Za-z0-9_]{20,255}", tok):
            avisar(request, "mal", "Eso no parece un token de GitHub.")
        else:
            guardado.guardar_token(tok)
            avisar(request, "bien", "Token de GitHub guardado.")
    return _volver()


@app.post("/ajustes/apps/anadir/")
async def anadir(request: Request):
    """Lee servidor.json del repositorio y pide al servidor que dé de alta sus apps."""
    form = await _form(request)
    if form is None:
        return Response(status_code=403)
    repo = re.sub(r"^https?://github\.com/", "", str(form.get("repo", "")).strip().strip("/")).removesuffix(".git")
    rama = str(form.get("rama", "")).strip()
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or (rama and not re.fullmatch(r"[\w./-]{1,100}", rama)):
        avisar(request, "mal", "El repositorio va como usuario/nombre.")
        return _volver()
    dentro = str(form.get("dentro", "")).strip()
    if dentro and dentro not in principales():
        avisar(request, "mal", "Esa app principal no existe.")
        return _volver()
    try:
        apps = github.leer_manifiesto(repo, rama)
    except github.GitHubError as e:
        avisar(request, "mal", f"{repo}: {e}")
        return _volver()
    solo = str(form.get("solo", "")).strip().strip("/")
    if solo:
        apps = [m for m in apps if str(m.get("ruta", "")).strip("/") == solo]
        if not apps:
            avisar(request, "mal", f"{repo} no tiene ninguna app con ruta /{solo}/ en su servidor.json.")
            return _volver()
    for m in apps:
        datos = {"repo": repo, "manifiesto": m}
        if dentro:
            datos["dentro"] = dentro
        for k in ("contenedor_dev", "contenedor_pro"):   # si en un entorno ya se llama distinto
            if len(apps) == 1 and str(form.get(k, "")).strip():
                datos[k] = str(form.get(k)).strip()
        for k in ("tambien_dev", "tambien_pro"):   # la dirección de una instalación anterior que toma
            if len(apps) == 1 and str(form.get(k, "")).strip():
                datos[k] = str(form.get(k)).strip()
        for k in ("direccion_dev", "direccion_pro"):   # entrar por otra dirección sin cambiar nada más
            if len(apps) == 1 and str(form.get(k, "")).strip():
                datos[k] = str(form.get(k)).strip()
        if str(form.get("grupos_extra", "")).strip():
            datos["grupos_extra"] = str(form.get("grupos_extra"))
        pedir(request, "registrar", datos)
    rutas = ", ".join(f"/{dentro + '/' if dentro else ''}{m.get('ruta')}/" for m in apps)
    avisar(request, "bien", f"Pedido: dar de alta {rutas} desde {repo}.")
    return _volver()


@app.post("/ajustes/apps/principal/")
async def nueva_principal(request: Request):
    """Una app principal (p. ej. SPSIL): su portada en /<ruta>/ y dentro sus subapps."""
    form = await _form(request)
    if form is None:
        return Response(status_code=403)
    ruta = str(form.get("ruta", "")).strip().strip("/").lower()
    if not RUTA_RE.match(ruta):
        avisar(request, "mal", "La ruta va en minúsculas, números y guiones (p. ej. spsil).")
        return _volver()
    pedir(request, "principal", {"ruta": ruta, "nombre": str(form.get("nombre", "")).strip(),
                                 "grupo": str(form.get("grupo", "")).strip()})
    avisar(request, "bien", f"Pedido: app principal /{ruta}/. Luego añádele sus subapps eligiéndola en «Dentro de».")
    return _volver()


@app.post("/ajustes/apps/principal/ajustes/")
async def ajustes_principal(request: Request):
    form = await _form(request)
    if form is None:
        return Response(status_code=403)
    pedir(request, "principal_ajustes", {"id": _id(form), "tema": str(form.get("tema", "")), "logo": str(form.get("logo", "")),
                                         "color": str(form.get("color", "")), "color_cabecera": str(form.get("color_cabecera", "")),
                                         "redirigir": str(form.get("redirigir", ""))})
    avisar(request, "bien", "Pedido: guardar su portada (marca, tema y rutas viejas).")
    return _volver()


@app.post("/ajustes/apps/quitar/")
async def quitar(request: Request):
    form = await _form(request)
    if form is None:
        return Response(status_code=403)
    pedir(request, "quitar", {"id": _id(form)})
    avisar(request, "bien", "Pedido: quitarla del panel y de la entrada (su contenedor y sus grupos no se tocan).")
    return _volver()


@app.post("/ajustes/apps/grupo/")
async def grupo(request: Request):
    form = await _form(request)
    if form is None:
        return Response(status_code=403)
    datos = {"id": _id(form), "grupo": str(form.get("grupo", ""))}
    if "grupos_extra" in form:
        datos["grupos_extra"] = str(form.get("grupos_extra", ""))
    pedir(request, "grupo", datos)
    avisar(request, "bien", "Pedido: cambiar quién la ve en la portada.")
    return _volver()


@app.post("/ajustes/apps/ocultar/")
async def ocultar(request: Request):
    """En qué portadas sale; no cambia quién puede abrirla ni su dirección."""
    form = await _form(request)
    if form is None:
        return Response(status_code=403)
    pedir(request, "ocultar", {"id": _id(form), "ocultas": [e for e in ENTORNOS if form.get(f"ver_{e}") != "si"]})
    avisar(request, "bien", "Pedido: cambiar en qué portadas sale.")
    return _volver()


@app.post("/ajustes/apps/dominio/")
async def poner_dominio(request: Request):
    form = await _form(request)
    if form is None:
        return Response(status_code=403)
    pedir(request, "dominio", {"id": _id(form), "dominio": str(form.get("dominio", ""))})
    avisar(request, "bien", "Pedido: PRO en su dominio (DNS, certificado y login). La tarjeta dirá cómo va.")
    return _volver()


@app.post("/ajustes/apps/sincronizar/")
async def sincronizar(request: Request):
    form = await _form(request)
    if form is None:
        return Response(status_code=403)
    pedir(request, "sincronizar", {"id": _id(form)})
    avisar(request, "bien", "Pedido: revisar su dominio y arreglar lo que falte.")
    return _volver()


@app.post("/ajustes/apps/quitar-dominio/")
async def quitar_dominio(request: Request):
    form = await _form(request)
    if form is None:
        return Response(status_code=403)
    pedir(request, "quitar_dominio", {"id": _id(form)})
    avisar(request, "bien", "Pedido: quitarle su dominio (vuelve a donde iba antes).")
    return _volver()


@app.post("/ajustes/cloudflare/")
async def cloudflare(request: Request):
    form = await _form(request)
    if form is None:
        return Response(status_code=403)
    tok = str(form.get("token", "")).strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{30,200}", tok):
        avisar(request, "mal", "Eso no parece un token de Cloudflare.")
        return _volver()
    pedir(request, "cloudflare", {"token": tok})
    avisar(request, "bien", "Pedido: guardar el token de Cloudflare (solo lo lee el servidor).")
    return _volver()


RUTAS_ABIERTAS_RE = re.compile(r"^[a-z0-9.][a-z0-9_/ ,.-]{0,400}\Z")


@app.post("/ajustes/solo-it/")
async def solo_it(request: Request):
    form = await _form(request)
    if form is None:
        return Response(status_code=403)
    dom = str(form.get("dominio", "")).strip().lower()
    abiertas = str(form.get("abiertas", "")).strip().lower()
    activo = "no" if str(form.get("activo", "")) == "no" else "si"
    if not re.fullmatch(r"([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}", dom) or (abiertas and not RUTAS_ABIERTAS_RE.match(abiertas)):
        avisar(request, "mal", "Dominio o rutas no válidos.")
        return _volver()
    pedir(request, "solo_it", {"dominio": dom, "abiertas": abiertas, "activo": activo})
    avisar(request, "bien", f"Pedido: {dom} solo para IT." if activo == "si" else f"Pedido: quitar {dom} de Solo IT.")
    return _volver()


@app.post("/ajustes/sesiones/")
async def sesiones(request: Request):
    form = await _form(request)
    if form is None:
        return Response(status_code=403)
    dias = str(form.get("dias", "")).strip()
    if not re.fullmatch(r"[0-9]{1,2}", dias) or not 1 <= int(dias) <= 90:
        avisar(request, "mal", "Pon de 1 a 90 días.")
        return _volver()
    pedir(request, "sesiones", {"dias": dias})
    avisar(request, "bien", f"Pedido: «Seguir conectado» durará {dias} días.")
    return _volver()


@app.post("/ajustes/npm/")
async def npm(request: Request):
    form = await _form(request)
    if form is None:
        return Response(status_code=403)
    pedir(request, "npm", {"email": str(form.get("email", "")), "clave": str(form.get("clave", ""))})
    avisar(request, "bien", "Pedido: guardar el acceso a Nginx Proxy Manager.")
    return _volver()


@app.post("/ajustes/poner/")
async def poner(request: Request):
    """Una version (o "anterior") de una app en un entorno."""
    form = await _form(request)
    if form is None:
        return Response(status_code=403)
    a = _app(_id(form))
    if not a:
        avisar(request, "mal", "Datos no válidos.")
        return _volver()
    try:
        avisar(request, "bien", desplegar(a, str(form.get("entorno", "")), str(form.get("version", "")).strip(), usuario(request)))
    except NoSePuede as e:
        avisar(request, "mal", str(e))
    return _volver()


@app.post("/ajustes/pasar-a-pro/")
async def pasar_a_pro(request: Request):
    """El boton: lo que tiene DEV pasa a PRO (y si GitHub pide aprobacion, se aprueba sola)."""
    form = await _form(request)
    if form is None:
        return Response(status_code=403)
    a = _app(_id(form))
    if not a:
        avisar(request, "mal", "Esa app no está dada de alta.")
        return _volver()
    try:
        avisar(request, "bien", pasar(a, usuario(request)))
    except NoSePuede as e:
        avisar(request, "mal", str(e))
    return _volver()


@app.post("/ajustes/revisar/")
async def revisar(request: Request):
    form = await _form(request)
    if form is None:
        return Response(status_code=403)
    a = _app(_id(form))
    aprobar = form.get("decision") == "aprobar"
    try:
        if not a or a["despliegue"]["tipo"] != "workflow":
            raise github.GitHubError("Esa app no se despliega con un workflow.")
        github.revisar(a["despliegue"]["repo"], int(form.get("run_id", 0)), int(form.get("entorno_id", 0)), aprobar)
        avisar(request, "bien", "Aprobado: se está desplegando." if aprobar else "Rechazado: no se despliega.")
    except (github.GitHubError, ValueError) as e:
        avisar(request, "mal", str(e) or "Datos no válidos.")
    return _volver()


@app.get("/ajustes/estado.json")
def estado(request: Request):
    """Para que la pagina sepa cuando el servidor ha terminado lo pedido."""
    if _solo_it(request) is not None:
        return JSONResponse({}, status_code=403)
    return JSONResponse({"en_cola": _peticiones_en_cola(), "ultimo": (_resultados(1) or [{}])[0].get("id", ""),
                         "en_curso": sorted(en_curso.leer())},
                        headers={"Cache-Control": "no-store"})



# ── API (/ajustes/api/v1/): lo mismo que los botones, con una clave ──────────
# Para programas (p. ej. Claude): ver las apps y su estado, y desplegar en los
# entornos que permita la clave (por defecto solo DEV). Va con
# "Authorization: Bearer srv_...", nunca con la sesion del navegador (asi no
# hay CSRF que valga). Las claves las crea y las quita IT en Ajustes; todo lo
# que se pide queda apuntado (claves.apuntar) y se ve en Ajustes.

API = "/ajustes/api/v1"


def _ip(request: Request) -> str:
    return (request.headers.get("x-forwarded-for", "").split(",")[0].strip()
            or (request.client.host if request.client else ""))


def _clave(request: Request) -> dict | None:
    cab = request.headers.get("authorization", "")
    return claves.comprobar(cab[7:].strip()) if cab[:7].lower() == "bearer " else None


def _sin_clave(request: Request) -> JSONResponse:
    claves.apuntar(None, "rechazada", {"camino": request.url.path[:120]}, False, "clave que falta, no vale o ha caducado",
                   _ip(request))
    return JSONResponse({"ok": False, "error": "Falta la clave de la API, no vale o ha caducado."}, status_code=401,
                        headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"})


def _json(datos: dict, codigo: int = 200) -> JSONResponse:
    return JSONResponse(datos, status_code=codigo, headers={"Cache-Control": "no-store"})


def _ve(c: dict, ida: str) -> bool:
    return not c.get("apps") or ida in c["apps"]


def _app_api(a: dict, c: dict, con_github: bool = False) -> dict:
    """Una app como la ve la API: sus versiones en cada entorno y lo que hay en marcha."""
    d = a["despliegue"]
    entornos = {}
    for e in ENTORNOS:
        camino, host = _donde(a, e)
        v = version_en(e, camino, a.get("version") or "version/", host)
        if d["tipo"] == "servidor":
            v = {**v, "version": v["version"] or (a.get("versiones") or {}).get(e, "")}
        entornos[e] = {**v, "url": f"https://{host or dominio(e)}{camino}" if (host or dominio(e)) else "",
                       "puede_desplegar": claves.puede(c, a["id"], e) and d["tipo"] in ("workflow", "servidor")}
    salida = {"id": a["id"], "nombre": a.get("nombre") or a["ruta"], "ruta": a["ruta"], "dentro": a.get("dentro") or "",
              "repo": a.get("repo") or d.get("repo") or "", "despliegue": d["tipo"],
              "sabe_volver": d["tipo"] == "servidor" or bool(d.get("anterior")),
              "entornos": entornos, "en_curso": None, "ejecuciones": [], "error": ""}
    ejecuciones = []
    if con_github and d["tipo"] == "workflow" and guardado.hay_token():
        try:
            ejecuciones = github.ejecuciones(d)
        except github.GitHubError as e:
            salida["error"] = str(e)
    salida["ejecuciones"] = ejecuciones
    ent = (en_curso.leer().get(a["id"]) or {}).get("entorno", "")
    if con_github or d["tipo"] != "workflow":   # sin las ejecuciones de GitHub no se sabe si acabo
        salida["en_curso"] = en_curso.resolver(a["id"], d["tipo"], entornos.get(ent, {}).get("version", ""), ejecuciones,
                                               _resultados(30))
    else:
        salida["en_curso"] = en_curso.leer().get(a["id"])
    return salida


def _apps_de(c: dict) -> list:
    return [a for a in ({**a, "id": a.get("id") or a["ruta"], "dentro": a.get("dentro") or ""}
                        for a in catalogo().get("apps", []) if not a.get("principal")) if _ve(c, a["id"])]


@app.get(f"{API}/yo")
def api_yo(request: Request):
    """Lo que puede hacer esta clave (para comprobar que funciona)."""
    c = _clave(request)
    if not c:
        return _sin_clave(request)
    return _json({"ok": True, "clave": claves.publica(c)})


@app.get(f"{API}/apps")
def api_apps(request: Request):
    """Las apps que ve la clave, con la version de cada entorno."""
    c = _clave(request)
    if not c:
        return _sin_clave(request)
    apps = _apps_de(c)
    with ThreadPoolExecutor(max_workers=8) as pool:
        lista = list(pool.map(lambda a: _app_api(a, c), apps))
    return _json({"ok": True, "apps": lista})


@app.get(f"{API}/apps/{{ida}}")
def api_app(request: Request, ida: str):
    """Una app, con sus ultimas ejecuciones de GitHub (si va por workflow) y lo que hay en marcha."""
    c = _clave(request)
    if not c:
        return _sin_clave(request)
    a = _app(ida) if ID_RE.match(ida) else None
    if not a or a.get("principal") or not _ve(c, a["id"]):
        return _json({"ok": False, "error": "Esa app no existe o esta clave no la ve."}, 404)
    datos = _app_api(a, c, con_github=True)
    datos["resultados"] = [r for r in _resultados(30) if (r.get("datos") or {}).get("id") == a["id"]][:5]
    return _json({"ok": True, "app": datos})


async def _cuerpo(request: Request) -> dict:
    try:
        d = await request.json()
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


@app.post(f"{API}/apps/{{ida}}/desplegar")
async def api_desplegar(request: Request, ida: str):
    """{"entorno": "dev", "version": "sha-1234567" | "anterior"} -> 202 si se ha pedido."""
    c = _clave(request)
    if not c:
        return _sin_clave(request)
    cuerpo = await _cuerpo(request)
    ent, version = str(cuerpo.get("entorno", "")).strip(), str(cuerpo.get("version", "")).strip()
    datos = {"id": ida[:70], "entorno": ent[:10], "version": version[:70]}
    a = _app(ida) if ID_RE.match(ida) else None
    if not a or a.get("principal") or not _ve(c, a["id"]):
        claves.apuntar(c, "desplegar", datos, False, "app que no existe o que no ve", _ip(request))
        return _json({"ok": False, "error": "Esa app no existe o esta clave no la ve."}, 404)
    if ent in ENTORNOS and not claves.puede(c, a["id"], ent):
        claves.apuntar(c, "desplegar", datos, False, f"la clave no puede desplegar en {ent}", _ip(request))
        return _json({"ok": False, "error": f"Esta clave no puede desplegar en {NOMBRES[ent]}. "
                                            "Eso se hace desde Ajustes (o con una clave que lo permita)."}, 403)
    try:
        texto = desplegar(a, ent, version, f"api:{c['nombre']}")
    except NoSePuede as e:
        claves.apuntar(c, "desplegar", datos, False, str(e), _ip(request))
        return _json({"ok": False, "error": str(e)}, e.codigo)
    claves.apuntar(c, "desplegar", datos, True, texto, _ip(request))
    return _json({"ok": True, "mensaje": texto, "seguir": f"{API}/apps/{a['id']}"}, 202)


@app.post(f"{API}/apps/{{ida}}/pasar-a-pro")
async def api_pasar_a_pro(request: Request, ida: str):
    """Lo que tiene DEV, a PRO. Solo con una clave que pueda desplegar en PRO."""
    c = _clave(request)
    if not c:
        return _sin_clave(request)
    datos = {"id": ida[:70]}
    a = _app(ida) if ID_RE.match(ida) else None
    if not a or a.get("principal") or not _ve(c, a["id"]):
        claves.apuntar(c, "pasar_a_pro", datos, False, "app que no existe o que no ve", _ip(request))
        return _json({"ok": False, "error": "Esa app no existe o esta clave no la ve."}, 404)
    if not claves.puede(c, a["id"], "pro"):
        claves.apuntar(c, "pasar_a_pro", datos, False, "la clave no puede desplegar en pro", _ip(request))
        return _json({"ok": False, "error": "Esta clave no puede desplegar en PRO: «Pasar a PRO» se pulsa en Ajustes."}, 403)
    try:
        texto = pasar(a, f"api:{c['nombre']}")
    except NoSePuede as e:
        claves.apuntar(c, "pasar_a_pro", datos, False, str(e), _ip(request))
        return _json({"ok": False, "error": str(e)}, e.codigo)
    claves.apuntar(c, "pasar_a_pro", datos, True, texto, _ip(request))
    return _json({"ok": True, "mensaje": texto, "seguir": f"{API}/apps/{a['id']}"}, 202)


@app.get(f"{API}/estado")
def api_estado(request: Request):
    """Si el agente del servidor esta vivo, lo que espera en cola y lo ultimo que ha hecho."""
    c = _clave(request)
    if not c:
        return _sin_clave(request)
    cat = catalogo()
    return _json({"ok": True, "servidor": cat.get("version", ""), "panel": env("VERSION", "local"),
                  "agente_vivo": _agente_vivo(cat), "en_cola": len(_peticiones_en_cola()),
                  "en_curso": {k: v for k, v in en_curso.leer().items() if _ve(c, k)},
                  "resultados": [{k: r.get(k) for k in ("id", "accion", "ok", "quien", "fin", "datos")}
                                 for r in _resultados(10) if _ve(c, (r.get("datos") or {}).get("id", ""))]})


def instrucciones(c: dict, base: str, apps: list) -> str:
    """El traspaso: lo que necesita saber quien (persona o IA) vaya a desplegar
    con esta clave, con las apps y versiones de ahora mismo. Sin la clave."""
    ents = " y ".join(NOMBRES[e] for e in c.get("entornos") or [])
    filas = "\n".join(
        f"| `{a['id']}` | {a['nombre']} | {a['despliegue']} | `{a['entornos']['dev']['version'] or '?'}` | "
        f"`{a['entornos']['pro']['version'] or '?'}` | {', '.join(NOMBRES[e] for e in ENTORNOS if a['entornos'][e]['puede_desplegar']) or '—'} |"
        for a in apps) or "| — | (esta clave no ve ninguna app) | | | | |"
    solo_dev = "pro" not in (c.get("entornos") or [])
    return f"""# Traspaso: desplegar en el servidor con la API

Clave **{c['nombre']}** · puede desplegar en **{ents}**{'' if not c.get('apps') else ' · solo: ' + ', '.join(c['apps'])}
· caduca: {(c.get('caduca') or 'no caduca').replace('T', ' ')[:16]}. Generado el {claves.ahora().replace('T', ' ')[:16]} UTC.

La clave **no va en este texto ni en ningún chat**: está en la variable de entorno
`SERVIDOR_TOKEN` (en un entorno de Claude Code, como secreto del entorno).

## Apps

| id | Nombre | Despliegue | DEV | PRO | Puedes desplegar en |
|---|---|---|---|---|---|
{filas}

## Cómo se usa

```bash
export SERVIDOR_API="{base}{API}"
H="Authorization: Bearer $SERVIDOR_TOKEN"

curl -fsS -H "$H" "$SERVIDOR_API/yo"                 # qué puede hacer la clave
curl -fsS -H "$H" "$SERVIDOR_API/apps"               # apps y versión en DEV y PRO
curl -fsS -H "$H" "$SERVIDOR_API/apps/<id>"          # una app: lo que hay en marcha y lo último de GitHub
curl -fsS -H "$H" "$SERVIDOR_API/estado"             # el agente del servidor y lo último que ha hecho

# poner una versión en DEV (la etiqueta de la imagen, p. ej. sha-1234567, o "anterior" para volver atrás)
curl -sS -H "$H" -H 'Content-Type: application/json' \\
     -d '{{"entorno": "dev", "version": "sha-1234567"}}' "$SERVIDOR_API/apps/<id>/desplegar"
```

Respuestas: `202` pedido (sigue `GET /apps/<id>` hasta que `en_curso` sea `null`
y `entornos.dev.version` sea la pedida; si sale `en_curso.fallo`, ha fallado),
`401` clave que falta o no vale, `403` la clave no puede en ese entorno,
`404` app que no existe o que la clave no ve, `409` ya hay un despliegue de esa app
en marcha (espera), `502` GitHub no lo ha aceptado.

## Reglas

- DEV antes que PRO. {'**Esta clave no puede tocar PRO**: «Pasar a PRO» lo pulsa una persona en Ajustes.' if solo_dev else 'PRO solo con una versión que ya funciona en DEV (`POST /apps/<id>/pasar-a-pro`), y solo cuando lo diga el responsable.'}
- Un despliegue por app a la vez; espera a que acabe antes de pedir otro.
- Si algo falla, vuelve atrás con `"version": "anterior"` (si la app lo sabe: `sabe_volver`) y dilo.
- Todo lo que se pide con la clave queda apuntado en Ajustes, con su nombre.
"""


@app.get(f"{API}/traspaso")
def api_traspaso(request: Request):
    """Las instrucciones (Markdown) para quien vaya a desplegar con esta clave."""
    c = _clave(request)
    if not c:
        return _sin_clave(request)
    apps = _apps_de(c)
    with ThreadPoolExecutor(max_workers=8) as pool:
        lista = list(pool.map(lambda a: _app_api(a, c), apps))
    return Response(instrucciones(c, base_url(env("AJUSTES_EN", "pro")) or base_de(request), lista),
                    media_type="text/markdown; charset=utf-8", headers={"Cache-Control": "no-store"})


# ── claves de la API en Ajustes (solo IT) ────────────────────────────────────

@app.post("/ajustes/api/claves/")
async def crear_clave(request: Request):
    """Crea una clave y la ensena una sola vez (en esta respuesta, no en la sesion)."""
    form = await _form(request)
    if form is None:
        return Response(status_code=403)
    entornos = ["dev"] + (["pro"] if form.get("pro") == "si" else [])
    apps = [x.strip() for x in str(form.get("apps", "")).split(",") if x.strip()]
    if any(not ID_RE.match(x) for x in apps):
        avisar(request, "mal", "Las apps van por su id (p. ej. sindri o spsil.tareas), separadas por comas.")
        return _volver()
    try:
        dias = int(str(form.get("dias", "90")))
    except ValueError:
        dias = 90
    try:
        texto, c = claves.crear(str(form.get("nombre", "")), entornos, apps, usuario(request), max(0, min(dias, 3650)))
    except ValueError as e:
        avisar(request, "mal", str(e))
        return _volver()
    claves.apuntar(c, "clave_creada", {"entornos": c["entornos"], "apps": c["apps"], "por": usuario(request)}, True, "", _ip(request))
    return pagina_ajustes(request, clave_nueva={"texto": texto, **c})


@app.post("/ajustes/api/claves/quitar/")
async def quitar_clave(request: Request):
    form = await _form(request)
    if form is None:
        return Response(status_code=403)
    cid = str(form.get("id", ""))
    if re.fullmatch(r"[0-9a-f]{8}", cid) and claves.revocar(cid):
        claves.apuntar({"id": cid, "nombre": str(form.get("nombre", ""))[:60]}, "clave_quitada", {"por": usuario(request)}, True,
                       "", _ip(request))
        avisar(request, "bien", "Clave quitada: deja de funcionar ya.")
    else:
        avisar(request, "mal", "Esa clave no existe.")
    return _volver()
