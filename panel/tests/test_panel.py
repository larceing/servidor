# -*- coding: utf-8 -*-
"""Pruebas del panel (portada y Ajustes). Keycloak y GitHub, simulados.
  cd panel && python -m unittest discover -s tests -v"""
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

TMP = tempfile.mkdtemp()
os.environ.update({
    "PANEL_CLAVE": "clave-de-pruebas", "SESION_SEGURA": "0",
    "DOMINIO_DEV": "dev.ejemplo.com", "DOMINIO_PRO": "pro.ejemplo.com", "AJUSTES_EN": "pro",
    "KEYCLOAK_ISSUER": "https://usuarios.ejemplo.com/auth/realms/general", "KEYCLOAK_CLIENTE": "servidor",
    "KEYCLOAK_SECRETO": "x", "GRUPO_IT": "IT",
    "ESTADO_DIR": f"{TMP}/estado", "PETICIONES_DIR": f"{TMP}/peticiones", "DATOS_DIR": f"{TMP}/datos",
})
for d in ("estado/resultados", "peticiones", "datos"):
    Path(TMP, d).mkdir(parents=True, exist_ok=True)

from fastapi.testclient import TestClient  # noqa: E402

from panel import app as panel, claves, en_curso, github, guardado, importar  # noqa: E402

CATALOGO = {
    "version": "abc1234", "latido": "2999-01-01T00:00:00Z", "dominios": {"dev": "dev.ejemplo.com", "pro": "pro.ejemplo.com"},
    "entradas": {
        "dev": [{"ruta": "tareas", "nombre": "Tareas", "salud": "version/", "grupo": "DEV/Tareas"},
                {"ruta": "linai", "nombre": "Lin-AI", "salud": "version/", "grupo": "DEV/Lin-AI"},
                {"ruta": "secreta", "nombre": "Secreta", "salud": "version/", "grupo": ""}],
        "pro": [{"ruta": "tareas", "nombre": "Tareas", "salud": "version/", "grupo": "PRO/Tareas"}]},
    "apps": [{"ruta": "tareas", "nombre": "Tareas", "grupo": "Tareas", "version": "version/", "repo": "yo/tareas",
              "despliegue": {"tipo": "workflow", "repo": "yo/tareas", "workflow": "despliegue.yml", "rama": "main",
                             "campo_entorno": "entorno", "campo_version": "version", "anterior": True}},
             {"ruta": "inventario", "nombre": "Inventario", "grupo": "Inventario", "version": "version/",
              "despliegue": {"tipo": "servidor", "imagen": "ghcr.io/yo/inventario"},
              "versiones": {"dev": "sha-1111111", "pro": ""}}],
    "sin_alta": [{"ruta": "linai", "grupo": "Lin-AI"}], "npm": False,
}


def poner_catalogo(c=CATALOGO):
    Path(TMP, "estado", "catalogo.json").write_text(json.dumps(c))


def cliente(usuario=None, grupos=(), entorno="pro"):
    c = TestClient(panel.app, base_url=f"http://{os.environ['DOMINIO_' + entorno.upper()]}")
    c.headers["X-Entorno"] = entorno
    if usuario:
        datos = {"usuario": usuario, "grupos": sorted(g.strip("/") for g in grupos), "id_token": "tok"}
        with mock.patch.object(panel, "canjear_codigo", return_value=datos):
            r = c.get("/ajustes/entrar?next=/", follow_redirects=False)
            from urllib.parse import parse_qs, urlparse
            state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
            r = c.get(f"/ajustes/entrar/vuelta?code=abc&state={state}", follow_redirects=False)
            assert r.status_code == 303, r.text
    return c


def sin_versiones(*_a, **_k):
    return {"ok": True, "version": "sha-2222222", "detalle": ""}


class Portada(unittest.TestCase):
    def setUp(self):
        poner_catalogo()

    def test_sin_sesion_pide_login(self):
        r = cliente().get("/portada/", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertTrue(r.headers["location"].startswith("/ajustes/entrar"))

    def test_login_lleva_a_keycloak_con_vuelta_del_entorno(self):
        r = cliente(entorno="dev").get("/ajustes/entrar?next=/", follow_redirects=False)
        self.assertIn("usuarios.ejemplo.com/auth/realms/general/protocol/openid-connect/auth", r.headers["location"])
        self.assertIn("https%3A%2F%2Fdev.ejemplo.com%2Fajustes%2Fentrar%2Fvuelta", r.headers["location"])

    def test_vuelta_con_state_malo_no_entra(self):
        c = cliente()
        c.get("/ajustes/entrar?next=/", follow_redirects=False)
        with mock.patch.object(panel, "canjear_codigo", return_value={"usuario": "x", "grupos": ["IT"], "id_token": ""}):
            r = c.get("/ajustes/entrar/vuelta?code=a&state=otro", follow_redirects=False)
        self.assertEqual(r.headers["location"], "/ajustes/entrar?next=/")
        self.assertEqual(c.get("/portada/", follow_redirects=False).status_code, 303)

    def test_cada_uno_ve_sus_apps(self):
        r = cliente("ana", ["/DEV/Lin-AI/Editor"], entorno="dev").get("/portada/")
        self.assertIn("Lin-AI", r.text)
        self.assertNotIn(">Tareas<", r.text)
        self.assertNotIn("Secreta", r.text)
        self.assertNotIn("Ajustes", r.text)

    def test_grupo_de_pro_no_da_dev(self):
        r = cliente("ana", ["/PRO/Lin-AI"], entorno="dev").get("/portada/")
        self.assertIn("No tienes acceso", r.text)

    def test_it_ve_todo_y_ajustes_de_pro(self):
        r = cliente("henry", ["/IT"], entorno="dev").get("/portada/")
        for n in ("Tareas", "Lin-AI", "Secreta"):
            self.assertIn(n, r.text)
        self.assertIn("https://pro.ejemplo.com/ajustes/", r.text)

    def test_icono_de_la_app_en_su_tarjeta(self):
        cat = json.loads(json.dumps(CATALOGO))
        cat["entradas"]["dev"][0]["icono"] = "img/logo.png"
        cat["entradas"]["dev"][1]["icono"] = "../fuera.png"   # no vale: se queda la inicial
        poner_catalogo(cat)
        r = cliente("henry", ["/IT"], entorno="dev").get("/portada/")
        self.assertIn('src="/tareas/img/logo.png"', r.text)
        self.assertNotIn("fuera.png", r.text)

    def test_salir_cierra_keycloak_y_vuelve_a_la_portada(self):
        c = cliente("henry", ["/IT"])
        r = c.get("/ajustes/salir", follow_redirects=False)
        self.assertIn("protocol/openid-connect/logout", r.headers["location"])
        self.assertIn("post_logout_redirect_uri=https%3A%2F%2Fpro.ejemplo.com%2F", r.headers["location"])
        self.assertIn("id_token_hint=tok", r.headers["location"])
        self.assertEqual(c.get("/portada/", follow_redirects=False).status_code, 303)

    def test_next_no_puede_ir_fuera(self):
        self.assertEqual(panel._siguiente_valido("//malo.com"), "/")
        self.assertEqual(panel._siguiente_valido("https://malo.com"), "/")
        self.assertEqual(panel._siguiente_valido("/ajustes/"), "/ajustes/")

    def test_salud(self):
        self.assertEqual(cliente().get("/ajustes/salud").json()["ok"], True)
        self.assertEqual(cliente().head("/ajustes/salud").status_code, 200)


@mock.patch.object(panel, "version_en", sin_versiones)
class Ajustes(unittest.TestCase):
    def setUp(self):
        poner_catalogo()
        for p in Path(TMP, "peticiones").glob("*"):
            p.unlink()
        Path(TMP, "datos", "en_curso.json").unlink(missing_ok=True)

    def csrf(self, c):
        import re
        return re.search(r'name="csrf" value="([^"]+)"', c.get("/ajustes/").text).group(1)

    def test_solo_it(self):
        r = cliente("ana", ["/PRO/Tareas/Admin"]).get("/ajustes/")
        self.assertEqual(r.status_code, 403)
        self.assertIn("solo para IT", r.text)

    def test_sin_sesion_al_login(self):
        r = cliente().get("/ajustes/", follow_redirects=False)
        self.assertEqual(r.headers["location"], "/ajustes/entrar?next=/ajustes/")

    def test_desde_dev_se_va_al_de_pro(self):
        r = cliente("henry", ["/IT"], entorno="dev").get("/ajustes/", follow_redirects=False)
        self.assertEqual(r.headers["location"], "https://pro.ejemplo.com/ajustes/")

    def test_it_ve_las_tarjetas(self):
        r = cliente("henry", ["/IT"]).get("/ajustes/")
        self.assertEqual(r.status_code, 200)
        for t in ("Tareas", "Inventario", "Lin-AI", "aún sin manifiesto", "Pasar a PRO"):
            self.assertIn(t, r.text)

    def test_post_sin_csrf_no_vale(self):
        r = cliente("henry", ["/IT"]).post("/ajustes/apps/grupo/", data={"ruta": "linai", "grupo": "Lin-AI"})
        self.assertEqual(r.status_code, 403)

    def test_post_de_quien_no_es_it_no_vale(self):
        c = cliente("ana", ["/PRO/Tareas"])
        r = c.post("/ajustes/apps/grupo/", data={"ruta": "linai", "grupo": "Lin-AI", "csrf": "x"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(list(Path(TMP, "peticiones").glob("*.json")), [])

    def test_grupo_deja_peticion(self):
        c = cliente("henry", ["/IT"])
        r = c.post("/ajustes/apps/grupo/", data={"ruta": "linai", "grupo": "Lin-AI", "csrf": self.csrf(c)}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        [p] = Path(TMP, "peticiones").glob("*.json")
        datos = json.loads(p.read_text())
        self.assertEqual((datos["accion"], datos["datos"], datos["quien"]), ("grupo", {"id": "linai", "grupo": "Lin-AI"}, "henry"))

    def test_sesiones_deja_peticion_y_valida_dias(self):
        c = cliente("henry", ["/IT"])
        c.post("/ajustes/sesiones/", data={"dias": "120", "csrf": self.csrf(c)})
        self.assertEqual(list(Path(TMP, "peticiones").glob("*.json")), [])
        c.post("/ajustes/sesiones/", data={"dias": "30", "csrf": self.csrf(c)})
        [p] = Path(TMP, "peticiones").glob("*.json")
        datos = json.loads(p.read_text())
        self.assertEqual((datos["accion"], datos["datos"]), ("sesiones", {"dias": "30"}))

    def test_pasar_a_pro_workflow(self):
        c = cliente("henry", ["/IT"])
        def ver(ent, *_a):
            return {"ok": True, "version": "sha-2222222" if ent == "dev" else "v1.0.0", "detalle": ""}
        with mock.patch.object(github, "pasar_a_pro") as pap, mock.patch.object(panel, "version_en", ver):
            c.post("/ajustes/pasar-a-pro/", data={"ruta": "tareas", "csrf": self.csrf(c)})
        d, v = pap.call_args[0]
        self.assertEqual((d["workflow"], v), ("despliegue.yml", "sha-2222222"))

    def test_pasar_a_pro_servidor_usa_la_version_de_dev(self):
        c = cliente("henry", ["/IT"])
        c.post("/ajustes/pasar-a-pro/", data={"ruta": "inventario", "csrf": self.csrf(c)})
        [p] = Path(TMP, "peticiones").glob("*.json")
        self.assertEqual(json.loads(p.read_text())["datos"], {"id": "inventario", "entorno": "pro", "version": "sha-1111111"})

    def test_poner_anterior(self):
        c = cliente("henry", ["/IT"])
        with mock.patch.object(github, "lanzar") as lanzar:
            c.post("/ajustes/poner/", data={"ruta": "tareas", "entorno": "dev", "version": "anterior", "csrf": self.csrf(c)})
        self.assertEqual(lanzar.call_args[0][1:], ("dev", "anterior"))

    def test_pasar_a_pro_no_hace_nada_si_pro_ya_es_igual(self):
        c = cliente("henry", ["/IT"])
        with mock.patch.object(github, "pasar_a_pro") as pap:
            r = c.post("/ajustes/pasar-a-pro/", data={"ruta": "tareas", "csrf": self.csrf(c)})
        pap.assert_not_called()
        self.assertIn("PRO ya tiene sha-2222222", r.text)
        self.assertIn("PRO ya tiene lo mismo que DEV", r.text)

    def test_despliegue_en_curso_se_ve_en_otra_pestana_y_no_deja_otro(self):
        a, b = cliente("henry", ["/IT"]), cliente("luis", ["/IT"])
        with mock.patch.object(github, "lanzar") as lanzar:
            a.post("/ajustes/poner/", data={"ruta": "tareas", "entorno": "pro", "version": "v9.9.9", "csrf": self.csrf(a)})
            # otra persona (otra sesion) abre Ajustes: lo ve, y no puede pedir otro encima
            r = b.get("/ajustes/")
            self.assertIn("Poniendo <b>v9.9.9</b> en <b>PRO</b>", r.text)
            self.assertIn("pedido por henry", r.text)
            r = b.post("/ajustes/poner/", data={"ruta": "tareas", "entorno": "dev", "version": "anterior", "csrf": self.csrf(b)})
            self.assertIn("ya se está desplegando", r.text)
        self.assertEqual(lanzar.call_count, 1)

    def test_en_curso_servidor_solo_acaba_con_su_resultado(self):
        en_curso.soltar("sindri")
        en_curso.reservar("sindri", "dev", "sha-1111111", "henry")
        desde = en_curso.leer()["sindri"]["desde"]
        otra = [{"accion": "desplegar", "ok": False, "fin": desde, "datos": {"id": "mail"}}]
        self.assertIsNotNone(en_curso.resolver("sindri", "servidor", "", [], otra))
        self.assertNotIn("fallo", en_curso.leer()["sindri"])
        suya = [{"accion": "desplegar", "ok": True, "fin": desde, "datos": {"id": "sindri"}}]
        self.assertIsNone(en_curso.resolver("sindri", "servidor", "", [], suya))

    def test_en_curso_acaba_cuando_github_termina(self):
        c = cliente("henry", ["/IT"])
        with mock.patch.object(github, "lanzar"):
            c.post("/ajustes/poner/", data={"ruta": "tareas", "entorno": "pro", "version": "anterior", "csrf": self.csrf(c)})
        desde = en_curso.leer()["tareas"]["desde"]
        guardado.guardar_token("github_pat_" + "b" * 40)
        mal = [{"id": 1, "titulo": "x", "estado": "completed", "resultado": "failure", "url": "https://gh/run/1",
                "evento": "workflow_dispatch", "creada": desde, "fecha": ""}]
        with mock.patch.object(github, "ejecuciones", return_value=mal), mock.patch.object(github, "pendientes", return_value=[]):
            r = c.get("/ajustes/")
            self.assertIn("Falló poner", r.text)
            self.assertIn("https://gh/run/1", r.text)
        bien = [{**mal[0], "id": 2, "resultado": "success"}]
        with mock.patch.object(github, "lanzar"):
            c.post("/ajustes/poner/", data={"ruta": "tareas", "entorno": "pro", "version": "anterior", "csrf": self.csrf(c)})
        with mock.patch.object(github, "ejecuciones", return_value=bien), mock.patch.object(github, "pendientes", return_value=[]):
            self.assertNotIn("Poniendo", c.get("/ajustes/").text)
        self.assertEqual(en_curso.leer(), {})

    def test_si_github_falla_al_pedir_no_se_queda_en_curso(self):
        c = cliente("henry", ["/IT"])
        with mock.patch.object(github, "lanzar", side_effect=github.GitHubError("no")):
            c.post("/ajustes/poner/", data={"ruta": "tareas", "entorno": "pro", "version": "v1.0.0", "csrf": self.csrf(c)})
        self.assertEqual(en_curso.leer(), {})

    def test_anadir_lee_el_manifiesto(self):
        c = cliente("henry", ["/IT"])
        apps = [{"ruta": "linai", "nombre": "Lin-AI"}, {"ruta": "paginas", "nombre": "Páginas"}]
        with mock.patch.object(github, "leer_manifiesto", return_value=apps):
            c.post("/ajustes/apps/anadir/", data={"repo": "https://github.com/yo/spsil-proyecto", "csrf": self.csrf(c)})
        pets = [json.loads(p.read_text()) for p in sorted(Path(TMP, "peticiones").glob("*.json"))]
        self.assertEqual([(p["accion"], p["datos"]["repo"], p["datos"]["manifiesto"]["ruta"]) for p in pets],
                         [("registrar", "yo/spsil-proyecto", "linai"), ("registrar", "yo/spsil-proyecto", "paginas")])

    def test_token(self):
        c = cliente("henry", ["/IT"])
        c.post("/ajustes/github/", data={"token": "github_pat_" + "a" * 40, "csrf": self.csrf(c)})
        self.assertEqual(guardado.token(), "github_pat_" + "a" * 40)
        self.assertNotIn("github_pat_", Path(TMP, "datos", "ajustes.json").read_text())

    def test_agente_parado_se_avisa(self):
        poner_catalogo({**CATALOGO, "latido": "2001-01-01T00:00:00Z"})
        self.assertIn("no está atendiendo", cliente("henry", ["/IT"]).get("/ajustes/").text)


class Importar(unittest.TestCase):
    def test_token_de_antes(self):
        import base64
        import hashlib
        import os as _os
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        sal, nonce = _os.urandom(16), _os.urandom(12)
        k = hashlib.pbkdf2_hmac("sha256", b"secreto-de-tareas", sal, 200_000, dklen=32)
        cifrado = base64.b64encode(sal + nonce + AESGCM(k).encrypt(nonce, b"github_pat_viejo", None)).decode()
        self.assertEqual(importar.descifrar_de_antes("secreto-de-tareas", cifrado), "github_pat_viejo")


class GitHub(unittest.TestCase):
    def test_aprueba_lo_que_espera_para_pro(self):
        d = {"repo": "yo/tareas", "workflow": "despliegue.yml"}
        respuestas = [
            {"workflow_runs": [{"id": 7, "status": "waiting", "created_at": "2030-01-01T00:00:00Z"}]},
            [{"environment": {"name": "pro", "id": 3}, "current_user_can_approve": True}],
            None,
        ]
        with mock.patch.object(github, "llamar", side_effect=respuestas) as llamar:
            self.assertTrue(github.aprobar_cuando_llegue(d, "2029-01-01T00:00:00Z", dormir=lambda s: None))
        self.assertEqual(llamar.call_args[0][:2], ("POST", "/repos/yo/tareas/actions/runs/7/pending_deployments"))
        self.assertEqual(llamar.call_args[1]["json"]["state"], "approved")

    def test_manifiesto_con_varias_apps(self):
        import base64
        cuerpo = {"content": base64.b64encode(json.dumps({"apps": [{"ruta": "a"}, {"ruta": "b"}]}).encode()).decode()}
        with mock.patch.object(github, "llamar", return_value=cuerpo):
            self.assertEqual([a["ruta"] for a in github.leer_manifiesto("yo/x")], ["a", "b"])


SPSIL = {"ruta": "spsil", "id": "spsil", "nombre": "SPSIL", "grupo": "SPSIL", "principal": True, "dominio": "spsil.ejemplo.com",
         "logo": "spsil-logo.webp", "version": "version/", "despliegue": {"tipo": "ninguno"},
         "estado_dominio": {"fecha": "2030-01-01T10:00:00Z", "partes": {"dns": {"ok": True}, "proxy": {"ok": False, "detalle": "va a spsil-portal"}}}}
TAREAS_SPSIL = {"ruta": "tareas", "id": "spsil.tareas", "dentro": "spsil", "nombre": "Tareas SPSIL", "grupo": "Tareas",
                "version": "version/", "repo": "yo/tareas-spsil",
                "donde": {"dev": {"host": "dev.ejemplo.com", "camino": "/spsil/tareas/"},
                          "pro": {"host": "spsil.ejemplo.com", "camino": "/tareas/"}},
                "despliegue": {"tipo": "workflow", "repo": "yo/tareas-spsil", "workflow": "despliegue.yml", "rama": "main",
                               "campo_entorno": "entorno", "campo_version": "version", "anterior": True}}
CON_SPSIL = {**CATALOGO, "apps": CATALOGO["apps"] + [SPSIL, TAREAS_SPSIL], "entradas": {
    "dev": CATALOGO["entradas"]["dev"] + [
        {"ruta": "spsil", "id": "spsil", "nombre": "SPSIL", "principal": True, "camino": "/spsil/", "host": "dev.ejemplo.com",
         "grupos": ["DEV/SPSIL"], "salud": "version/"},
        {"ruta": "tareas", "id": "spsil.tareas", "nombre": "Tareas SPSIL", "dentro": "spsil", "camino": "/spsil/tareas/",
         "host": "dev.ejemplo.com", "grupos": ["DEV/SPSIL/Tareas"], "salud": "version/"}],
    "pro": CATALOGO["entradas"]["pro"] + [
        {"ruta": "spsil", "id": "spsil", "nombre": "SPSIL", "principal": True, "camino": "/", "host": "spsil.ejemplo.com",
         "grupos": ["PRO/SPSIL"], "salud": "version/"},
        {"ruta": "tareas", "id": "spsil.tareas", "nombre": "Tareas SPSIL", "dentro": "spsil", "camino": "/tareas/",
         "host": "spsil.ejemplo.com", "grupos": ["PRO/SPSIL/Tareas"], "salud": "version/"}]}}


def cliente_spsil(usuario=None, grupos=()):
    """Por su dominio: la entrada de PRO pone X-Entorno pro y X-Principal spsil."""
    c = TestClient(panel.app, base_url="http://spsil.ejemplo.com")
    c.headers.update({"X-Entorno": "pro", "X-Principal": "spsil"})
    if usuario:
        datos = {"usuario": usuario, "grupos": sorted(g.strip("/") for g in grupos), "id_token": "tok"}
        with mock.patch.object(panel, "canjear_codigo", return_value=datos) as canje:
            r = c.get("/ajustes/entrar?next=/", follow_redirects=False)
            from urllib.parse import parse_qs, urlparse
            state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
            c.get(f"/ajustes/entrar/vuelta?code=abc&state={state}", follow_redirects=False)
            c.canje = canje
    return c


@mock.patch.dict(os.environ, {"KEYCLOAK_CLIENTE_SPSIL": "servidor-spsil", "KEYCLOAK_SECRETO_SPSIL": "s2"})
class Principal(unittest.TestCase):
    def setUp(self):
        poner_catalogo(CON_SPSIL)
        for p in Path(TMP, "peticiones").glob("*"):
            p.unlink()

    def test_su_dominio_usa_su_cliente_y_vuelve_a_su_dominio(self):
        r = cliente_spsil().get("/ajustes/entrar?next=/", follow_redirects=False)
        self.assertIn("client_id=servidor-spsil", r.headers["location"])
        self.assertIn("https%3A%2F%2Fspsil.ejemplo.com%2Fajustes%2Fentrar%2Fvuelta", r.headers["location"])
        c = cliente_spsil("susana", ["/PRO/SPSIL/Tareas"])
        self.assertEqual(c.canje.call_args.args[2], ("servidor-spsil", "s2"))
        r = c.get("/ajustes/salir", follow_redirects=False)
        self.assertIn("client_id=servidor-spsil", r.headers["location"])
        self.assertIn("post_logout_redirect_uri=https%3A%2F%2Fspsil.ejemplo.com%2F", r.headers["location"])

    def test_su_portada_solo_ensena_sus_subapps(self):
        r = cliente_spsil("susana", ["/PRO/SPSIL/Tareas"]).get("/portada/")
        self.assertIn("Tareas SPSIL", r.text)
        self.assertIn('href="/tareas/"', r.text)
        self.assertNotIn("Inventario", r.text)
        self.assertNotIn(">Tareas<", r.text)
        r = cliente_spsil("ana", ["/PRO/Tareas"]).get("/portada/")   # lo vuestro no da SPSIL
        self.assertIn("No tienes acceso", r.text)

    def test_en_dev_esta_en_su_ruta_y_en_la_portada_de_dev_sale_una_tarjeta(self):
        c = cliente("ana", ["/DEV/SPSIL/Tareas"], entorno="dev")
        r = c.get("/portada/")
        self.assertIn('href="/spsil/"', r.text)
        self.assertNotIn("Tareas SPSIL", r.text)
        r = c.get("/portada/", headers={"X-Principal": "spsil"})
        self.assertIn('href="/spsil/tareas/"', r.text)
        self.assertIn('volver" href="/"', r.text)   # y de vuelta a la portada de DEV

    def test_en_su_dominio_no_hay_portada_a_la_que_volver(self):
        r = cliente_spsil("susana", ["/PRO/SPSIL/Tareas"]).get("/portada/")
        self.assertNotIn('volver" href="/"', r.text)

    def test_la_misma_portada_con_la_marca_del_cliente(self):
        cat = json.loads(json.dumps(CON_SPSIL))
        app = next(a for a in cat["apps"] if a.get("principal"))
        app.update(color="#F7C600", color_cabecera="#1A1A1A", logo="logo-marca.webp")
        poner_catalogo(cat)
        ver = lambda: cliente("ana", ["/DEV/SPSIL/Tareas"], entorno="dev").get("/portada/", headers={"X-Principal": "spsil"}).text  # noqa: E731
        self.assertIn("--primario:#F7C600;--sobre-primario:#1a1a1a", ver())
        self.assertIn("--cab:#1A1A1A;--sobre-cab:#fff", ver())
        self.assertNotIn("logo-marca.webp", ver())   # aún no está en el servidor
        f = Path(TMP, "estado", "estaticos", "spsil", "logo-marca.webp")
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"x")
        self.addCleanup(f.unlink)
        self.assertIn('src="/ajustes/estaticos/spsil/logo-marca.webp"', ver())
        app["color"] = "red;}"   # tocado a mano: se usa el nuestro
        poner_catalogo(cat)
        self.assertIn("--primario:#1D4F7A;--sobre-primario:#fff", ver())

    def test_ajustes_va_por_partes_y_con_el_mismo_menu(self):
        with mock.patch.object(panel, "version_en", sin_versiones):
            r = cliente("henry", ["/IT"]).get("/ajustes/")
        for parte in ("aplicaciones", "anadir", "conexiones", "api", "actividad"):
            self.assertEqual(r.text.count(f'<section class="parte" id="{parte}">'), 1)
            self.assertIn(f'<a href="#{parte}">', r.text)
        self.assertIn('class="informacion"', r.text)
        self.assertNotIn("fonts.googleapis", r.text)
        r = cliente("ana", ["/PRO/Tareas"]).get("/ajustes/")
        self.assertEqual(r.status_code, 403)
        self.assertNotIn('class="parte"', r.text)

    def test_ajustes_ensena_como_va_la_copia(self):
        cat = json.loads(json.dumps(CATALOGO))
        app = cat["apps"][0]
        app["despliegue"] = {"tipo": "servidor", "imagen": "ghcr.io/yo/x"}

        def ver(estado):
            app["copias_estado"] = estado
            poner_catalogo(cat)
            with mock.patch.object(panel, "version_en", sin_versiones):
                return cliente("henry", ["/IT"]).get("/ajustes/").text
        self.assertNotIn("copia", ver({}).lower().split('id="anadir"')[0].split('id="aplicaciones"')[1])
        self.assertIn("Aún no hay ninguna copia", ver({"dev": {}}))
        t = ver({"dev": {"ok": False, "error": "poco disco <b>", "buena": {"fecha": "2030-05-01T03:30:10Z"}}})
        self.assertIn("La última copia falló: poco disco &lt;b&gt;", t)
        self.assertIn("Última copia buena: 2030-05-01", t)
        self.assertNotIn("No salió del servidor", t)
        self.assertIn("No salió del servidor", ver({"dev": {"ok": True, "fuera": False, "buena": {"fecha": "2030-05-01"}}}))

    def test_dos_apps_con_el_mismo_nombre_ensenan_su_ruta(self):
        cat = json.loads(json.dumps(CATALOGO))
        cat["entradas"]["dev"][1]["nombre"] = cat["entradas"]["dev"][0]["nombre"]
        poner_catalogo(cat)
        r = cliente("henry", ["/IT"], entorno="dev").get("/portada/")
        self.assertEqual(r.text.count("<small>/"), 2)

    def test_las_ocultas_no_salen_en_la_portada(self):
        cat = json.loads(json.dumps(CON_SPSIL))
        next(a for a in cat["entradas"]["pro"] if a.get("id") == "spsil.tareas")["oculta"] = True
        poner_catalogo(cat)
        self.assertNotIn("Tareas SPSIL", cliente_spsil("henry", ["/IT"]).get("/portada/").text)
        self.assertIn("Tareas SPSIL", cliente("henry", ["/IT"], entorno="dev").get("/portada/", headers={"X-Principal": "spsil"}).text)
        with mock.patch.object(panel, "version_en", sin_versiones):   # en Ajustes sigue estando
            r = cliente("henry", ["/IT"]).get("/ajustes/")
        self.assertIn('name="id" value="spsil.tareas"', r.text)

    def test_ocultar_deja_peticion(self):
        c = cliente("henry", ["/IT"])
        with mock.patch.object(panel, "version_en", sin_versiones):
            csrf = __import__("re").search(r'name="csrf" value="([^"]+)"', c.get("/ajustes/").text).group(1)
        c.post("/ajustes/apps/ocultar/", data={"id": "spsil.tareas", "ver_pro": "si", "csrf": csrf}, follow_redirects=False)
        pet = json.loads(next(Path(TMP, "peticiones").glob("*.json")).read_text())
        self.assertEqual((pet["accion"], pet["datos"]), ("ocultar", {"id": "spsil.tareas", "ocultas": ["dev"]}))

    def test_ajustes_la_agrupa_con_su_dominio(self):
        with mock.patch.object(panel, "version_en", sin_versiones):
            r = cliente("henry", ["/IT"]).get("/ajustes/")
        self.assertIn("App principal", r.text)
        self.assertIn("Tareas SPSIL", r.text)
        self.assertIn("https://spsil.ejemplo.com/tareas/", r.text)
        self.assertIn("Sincronizar", r.text)
        self.assertIn("va a spsil-portal", r.text)
        self.assertIn('name="id" value="spsil.tareas"', r.text)

    def test_su_portada_lleva_a_sus_ajustes_y_no_a_los_generales(self):
        r = cliente_spsil("henry", ["/IT"]).get("/portada/")
        self.assertIn('href="https://spsil.ejemplo.com/ajustes/"', r.text)
        self.assertNotIn("pro.ejemplo.com/ajustes/", r.text)
        r = cliente("henry", ["/IT"], entorno="dev").get("/portada/", headers={"X-Principal": "spsil"})
        self.assertIn('href="https://spsil.ejemplo.com/ajustes/"', r.text)
        self.assertNotIn("pro.ejemplo.com/ajustes/", r.text)
        cat = json.loads(json.dumps(CON_SPSIL))
        next(a for a in cat["apps"] if a.get("principal"))["dominio"] = ""
        poner_catalogo(cat)
        r = cliente("henry", ["/IT"]).get("/portada/", headers={"X-Principal": "spsil"})
        self.assertIn('href="https://pro.ejemplo.com/ajustes/de/spsil/"', r.text)

    def test_sus_ajustes_solo_ensenan_lo_suyo(self):
        with mock.patch.object(panel, "version_en", sin_versiones):
            r = cliente_spsil("henry", ["/IT"]).get("/ajustes/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Tareas SPSIL", r.text)
        for ajeno in ("Inventario", "Lin-AI", "yo/tareas", "token", "Cloudflare", "/ajustes/poner/", "/ajustes/apps/", "pro.ejemplo.com"):
            self.assertNotIn(ajeno, r.text, ajeno)

    def test_en_su_dominio_no_existen_los_ajustes_generales(self):
        """Ni escribiendo la dirección, ni siendo de IT."""
        for c in (cliente_spsil(), cliente_spsil("susana", ["/PRO/SPSIL/Tareas"]), cliente_spsil("henry", ["/IT"])):
            for camino in ("estado.json", "de/spsil/", "api/v1/yo", "api/v1/apps"):
                self.assertEqual(c.get(f"/ajustes/{camino}", follow_redirects=False).status_code, 404, camino)
            for camino in ("poner/", "pasar-a-pro/", "github/", "npm/", "apps/anadir/", "apps/quitar/", "cloudflare/"):
                self.assertEqual(c.post(f"/ajustes/{camino}", data={"id": "tareas"}).status_code, 404, camino)
        self.assertEqual(cliente_spsil().get("/ajustes/salud").status_code, 200)

    def test_una_persona_del_cliente_no_entra_en_ningunos_ajustes(self):
        for g in (["/PRO/SPSIL/Tareas"], ["/PRO/SPSIL/Tareas/Admin"], ["/PRO/SPSIL/IT"]):
            c = cliente_spsil("susana", g)
            self.assertNotIn("Ajustes", c.get("/portada/").text)
            r = c.get("/ajustes/")
            self.assertEqual(r.status_code, 403)
            self.assertNotIn('class="parte"', r.text)
            self.assertEqual(c.post("/ajustes/marca/", data={"color": "#000000"}).status_code, 403)
            c = cliente("susana", g)   # y por la dirección general, tampoco
            for camino in ("", "estado.json"):
                self.assertEqual(c.get(f"/ajustes/{camino}").status_code, 403)
        self.assertEqual(list(Path(TMP, "peticiones").glob("*.json")), [])

    def test_guardar_su_marca_no_toca_lo_demas(self):
        cat = json.loads(json.dumps(CON_SPSIL))
        app = next(a for a in cat["apps"] if a.get("principal"))
        app.update(tema="spsil", logo="l.webp", redirigir={"stock": "/paginas/", "auth": "https://users.ejemplo.com"})
        poner_catalogo(cat)
        c = cliente_spsil("henry", ["/IT"])
        with mock.patch.object(panel, "version_en", sin_versiones):
            csrf = __import__("re").search(r'name="csrf" value="([^"]+)"', c.get("/ajustes/").text).group(1)
            self.assertEqual(c.post("/ajustes/marca/", data={"color": "#F7C600"}).status_code, 403)   # sin csrf
            c.post("/ajustes/marca/", data={"color": "rojo", "csrf": csrf})
            self.assertEqual(list(Path(TMP, "peticiones").glob("*.json")), [])
            r = c.post("/ajustes/marca/", data={"color": "#F7C600", "color_cabecera": "", "csrf": csrf}, follow_redirects=False)
        self.assertEqual(r.headers["location"], "/ajustes/")
        pet = json.loads(next(Path(TMP, "peticiones").glob("*.json")).read_text())
        self.assertEqual((pet["accion"], pet["quien"]), ("principal_ajustes", "henry"))
        self.assertEqual(pet["datos"], {"id": "spsil", "tema": "spsil", "logo": "l.webp", "color": "#F7C600", "color_cabecera": "",
                                        "redirigir": "stock>/paginas/ auth>https://users.ejemplo.com"})

    def test_ajustes_de_un_cliente_sin_dominio(self):
        cat = json.loads(json.dumps(CON_SPSIL))
        next(a for a in cat["apps"] if a.get("principal"))["dominio"] = ""
        poner_catalogo(cat)
        with mock.patch.object(panel, "version_en", sin_versiones):
            r = cliente("henry", ["/IT"]).get("/ajustes/de/spsil/")
        self.assertEqual(r.status_code, 200)
        self.assertIn('volver" href="/spsil/"', r.text)
        self.assertIn('action="/ajustes/de/spsil/marca/"', r.text)
        self.assertNotIn("Inventario", r.text)
        self.assertEqual(cliente("ana", ["/PRO/SPSIL"]).get("/ajustes/de/spsil/").status_code, 403)
        self.assertEqual(cliente("henry", ["/IT"]).get("/ajustes/de/otra/").status_code, 404)

    def test_anadir_dentro(self):
        c = cliente("henry", ["/IT"])
        with mock.patch.object(panel, "version_en", sin_versiones):
            csrf = __import__("re").search(r'name="csrf" value="([^"]+)"', c.get("/ajustes/").text).group(1)
        with mock.patch.object(github, "leer_manifiesto", return_value=[{"ruta": "linai"}, {"ruta": "paginas"}]):
            c.post("/ajustes/apps/anadir/", data={"repo": "yo/spsil-proyecto", "dentro": "spsil", "solo": "linai",
                                                  "contenedor_pro": "spsil-linai", "tambien_dev": "linai-vieja-dev",
                                                  "tambien_pro": "", "direccion_dev": "lin", "csrf": csrf})
        pets = [json.loads(p.read_text())["datos"] for p in Path(TMP, "peticiones").glob("*.json")]
        self.assertEqual(len(pets), 1)
        self.assertEqual((pets[0]["dentro"], pets[0]["manifiesto"]["ruta"], pets[0]["contenedor_pro"]), ("spsil", "linai", "spsil-linai"))
        self.assertEqual(pets[0]["tambien_dev"], "linai-vieja-dev")
        self.assertEqual(pets[0]["direccion_dev"], "lin")
        self.assertNotIn("direccion_pro", pets[0])
        self.assertNotIn("tambien_pro", pets[0])   # vacío: se queda lo que hubiera

    def test_estaticos_sin_salirse(self):
        d = Path(TMP, "estado", "estaticos", "spsil")
        d.mkdir(parents=True, exist_ok=True)
        (d / "spsil-logo.webp").write_bytes(b"RIFF")
        c = TestClient(panel.app)
        r = c.get("/ajustes/estaticos/spsil/spsil-logo.webp")
        self.assertEqual((r.status_code, r.headers["content-type"]), (200, "image/webp"))
        for malo in ("/ajustes/estaticos/spsil/..%2Fcatalogo.json", "/ajustes/estaticos/spsil/.oculto",
                     "/ajustes/estaticos/../estado/x.webp"):
            self.assertEqual(c.get(malo).status_code, 404, malo)


class Mapa(unittest.TestCase):
    def setUp(self):
        poner_catalogo()
        self.poner(datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))

    def poner(self, fecha):
        Path(TMP, "estado", "mapa.json").write_text(json.dumps({"fecha": fecha, "piezas": [{"id": "srv", "s": "viva", "que": ""}]}))

    def test_solo_it_en_los_dos_entornos(self):
        for ent in ("dev", "pro"):
            it = cliente("henry", ["/IT"], entorno=ent)
            self.assertIn('id="t-mapa"', it.get("/portada/").text)
            self.assertEqual(it.get("/ajustes/mapa/datos.json").json()["piezas"][0]["s"], "viva")
        for c in (cliente("ana", ["/PRO/Tareas/Admin"]), cliente("ana", ["/DEV/Tareas"], entorno="dev"), cliente(entorno="dev"), cliente()):
            self.assertNotIn('id="t-mapa"', c.get("/portada/").text if c.cookies else "")
            for f in ("datos.json", "mapa.js"):
                self.assertEqual(c.get(f"/ajustes/mapa/{f}").status_code, 404)

    def test_solo_en_la_direccion_del_entorno(self):
        c = cliente("henry", ["/IT"])
        self.assertEqual(c.get("/ajustes/mapa/datos.json", headers={"Host": "otra.ejemplo.com"}).status_code, 404)

    def test_la_cookie_sola_no_basta(self):
        """Ni copiada a la otra dirección, ni después de salir, ni sin un login de este panel."""
        c = cliente("henry", ["/IT"], entorno="dev")
        cookie = {"Cookie": f"servidor_sesion={c.cookies['servidor_sesion']}"}
        self.assertEqual(cliente().get("/ajustes/mapa/datos.json", headers=cookie).status_code, 401)
        self.assertEqual(cliente(entorno="dev").get("/ajustes/mapa/datos.json", headers=cookie).status_code, 200)
        c.get("/ajustes/salir", follow_redirects=False)
        self.assertEqual(cliente(entorno="dev").get("/ajustes/mapa/datos.json", headers=cookie).status_code, 401)

    def pasado(self, segundos, **kc):
        """Lo que contesta el mapa si el permiso se miró hace `segundos` y Keycloak responde `kc`."""
        panel._vivas.clear()
        c = cliente("henry", ["/IT"])
        v = next(iter(panel._vivas.values()))
        v["visto"] -= segundos
        with mock.patch.object(panel, "renovar", **kc) as m:
            return c.get("/ajustes/mapa/datos.json").status_code, m.called, len(panel._vivas)

    def test_el_permiso_se_vuelve_a_preguntar(self):
        self.assertEqual(self.pasado(60, return_value=None), (200, False, 1))
        self.assertEqual(self.pasado(16 * 60, return_value=["IT"]), (200, True, 1))
        self.assertEqual(self.pasado(16 * 60, return_value=["PRO/Tareas"]), (401, True, 0))   # ya no es de IT
        self.assertEqual(self.pasado(16 * 60, return_value=None), (401, True, 0))             # cuenta cerrada
        caido = panel.httpx.ConnectError("no")
        self.assertEqual(self.pasado(16 * 60, side_effect=caido), (200, True, 1))
        self.assertEqual(self.pasado(61 * 60, side_effect=caido), (401, True, 1))

    def test_renovar_habla_con_keycloak(self):
        v = {"usuario": "henry", "cliente": ("servidor", "x"), "refresco": "r1"}
        R = panel.httpx.Response
        with mock.patch.object(panel.httpx, "post", return_value=R(200, json={"access_token": "a", "refresh_token": "r2"})), \
             mock.patch.object(panel.httpx, "get", return_value=R(200, json={"preferred_username": "henry", "groups": ["/IT"]})):
            self.assertEqual(panel.renovar(v), ["IT"])
        self.assertEqual(v["refresco"], "r2")
        with mock.patch.object(panel.httpx, "post", return_value=R(400, json={})):
            self.assertIsNone(panel.renovar(v))
        with mock.patch.object(panel.httpx, "post", return_value=R(503)), self.assertRaises(panel.httpx.HTTPError):
            panel.renovar(v)
        self.assertIsNone(panel.renovar({**v, "refresco": ""}))

    def test_cabeceras_de_seguridad(self):
        c = cliente("henry", ["/IT"])
        for camino in ("/portada/", "/ajustes/", "/ajustes/mapa/datos.json"):
            h = c.get(camino).headers
            self.assertEqual((h["x-frame-options"], h["x-content-type-options"]), ("SAMEORIGIN", "nosniff"), camino)
            self.assertIn("frame-ancestors 'self'", h["content-security-policy"])
        self.assertIn("connect-src 'self'", c.get("/portada/").headers["content-security-policy"])

    def test_sin_latidos_nada_sale_bien(self):
        self.poner("2020-01-01T00:00:00Z")
        d = cliente("henry", ["/IT"], entorno="dev").get("/ajustes/mapa/datos.json").json()
        self.assertTrue(d["viejo"])
        self.assertEqual(d["piezas"][0]["s"], "sinvig")

    def test_ficheros(self):
        c = cliente("henry", ["/IT"], entorno="dev")
        for f, t in (("vivo.js", "text/javascript"), ("mapa.css", "text/css"), ("byte.glb", "model/gltf-binary"),
                     ("three/three.module.min.js", "text/javascript"), ("three/addons/controls/OrbitControls.js", "text/javascript")):
            r = c.get(f"/ajustes/mapa/{f}")
            self.assertEqual((r.status_code, r.headers["content-type"].split(";")[0]), (200, t), f)
        for f in ("%2e%2e/app.py", "..%2fapp.py", "three", "three/LICENSE", "no.js"):
            self.assertEqual(c.get(f"/ajustes/mapa/{f}").status_code, 404, f)


if __name__ == "__main__":
    unittest.main()


@mock.patch.object(panel, "version_en", sin_versiones)
class Api(unittest.TestCase):
    """La API con clave: ver las apps y desplegar sin sesion, por defecto solo en DEV."""

    def setUp(self):
        poner_catalogo()
        for p in Path(TMP, "peticiones").glob("*"):
            p.unlink()
        for f in ("en_curso.json", "api.json", "api.log"):
            Path(TMP, "datos", f).unlink(missing_ok=True)

    def clave(self, **kw):
        return claves.crear(kw.get("nombre", "Claude"), kw.get("entornos", ["dev"]), kw.get("apps", []), "henry",
                            kw.get("dias", 90))[0]

    def api(self, clave=None):
        c = cliente(entorno="pro")
        if clave:
            c.headers["Authorization"] = f"Bearer {clave}"
        return c

    def test_sin_clave_o_clave_mala_no_entra(self):
        self.assertEqual(self.api().get("/ajustes/api/v1/apps").status_code, 401)
        k = self.clave()
        self.assertEqual(self.api(k[:-2] + "xx").get("/ajustes/api/v1/apps").status_code, 401)
        self.assertEqual(self.api("srv_00000000_" + "a" * 43).get("/ajustes/api/v1/yo").status_code, 401)
        self.assertTrue(any(r["accion"] == "rechazada" for r in claves.registro()))

    def test_la_sesion_de_it_no_vale_como_clave(self):
        c = cliente("henry", ["/IT"])
        r = c.post("/ajustes/api/v1/apps/inventario/desplegar", json={"entorno": "dev", "version": "sha-3333333"})
        self.assertEqual(r.status_code, 401)
        self.assertEqual(list(Path(TMP, "peticiones").glob("*.json")), [])

    def test_caducada_no_vale(self):
        k = self.clave()
        datos = json.loads(Path(TMP, "datos", "api.json").read_text())
        datos["claves"][0]["caduca"] = "2001-01-01T00:00:00Z"
        Path(TMP, "datos", "api.json").write_text(json.dumps(datos))
        self.assertEqual(self.api(k).get("/ajustes/api/v1/yo").status_code, 401)

    def test_solo_se_guarda_el_hash(self):
        k = self.clave()
        self.assertNotIn(k.split("_", 2)[2], Path(TMP, "datos", "api.json").read_text())

    def test_yo_y_apps(self):
        k = self.clave()
        r = self.api(k).get("/ajustes/api/v1/yo").json()
        self.assertEqual((r["clave"]["nombre"], r["clave"]["entornos"]), ("Claude", ["dev"]))
        apps = {a["id"]: a for a in self.api(k).get("/ajustes/api/v1/apps").json()["apps"]}
        self.assertEqual(set(apps), {"tareas", "inventario"})
        self.assertTrue(apps["inventario"]["entornos"]["dev"]["puede_desplegar"])
        self.assertFalse(apps["inventario"]["entornos"]["pro"]["puede_desplegar"])

    def test_desplegar_en_dev_deja_la_peticion_y_lo_apunta(self):
        k = self.clave()
        r = self.api(k).post("/ajustes/api/v1/apps/inventario/desplegar", json={"entorno": "dev", "version": "sha-3333333"})
        self.assertEqual(r.status_code, 202, r.text)
        [p] = Path(TMP, "peticiones").glob("*.json")
        pet = json.loads(p.read_text())
        self.assertEqual((pet["accion"], pet["datos"], pet["quien"]),
                         ("desplegar", {"id": "inventario", "entorno": "dev", "version": "sha-3333333"}, "api:Claude"))
        [ultimo] = [x for x in claves.registro() if x["accion"] == "desplegar"]
        self.assertTrue(ultimo["ok"])
        # mientras, nadie pide otro encima (ni la API ni el boton)
        r = self.api(k).post("/ajustes/api/v1/apps/inventario/desplegar", json={"entorno": "dev", "version": "anterior"})
        self.assertEqual(r.status_code, 409)
        self.assertIn("pedido por api:Claude", cliente("luis", ["/IT"]).get("/ajustes/").text)

    def test_workflow_lanza_github(self):
        k = self.clave()
        with mock.patch.object(github, "lanzar") as lanzar:
            r = self.api(k).post("/ajustes/api/v1/apps/tareas/desplegar", json={"entorno": "dev", "version": "anterior"})
        self.assertEqual(r.status_code, 202)
        self.assertEqual(lanzar.call_args[0][1:], ("dev", "anterior"))

    def test_pro_no_con_una_clave_de_dev(self):
        k = self.clave()
        with mock.patch.object(github, "lanzar") as lanzar, mock.patch.object(github, "pasar_a_pro") as pap:
            r1 = self.api(k).post("/ajustes/api/v1/apps/tareas/desplegar", json={"entorno": "pro", "version": "v1"})
            r2 = self.api(k).post("/ajustes/api/v1/apps/tareas/pasar-a-pro")
        self.assertEqual((r1.status_code, r2.status_code), (403, 403))
        lanzar.assert_not_called()
        pap.assert_not_called()
        self.assertEqual(en_curso.leer(), {})
        self.assertFalse(any(x["ok"] for x in claves.registro() if x["accion"] in ("desplegar", "pasar_a_pro")))

    def test_pro_con_una_clave_que_lo_permite(self):
        k = self.clave(entornos=["dev", "pro"])
        r = self.api(k).post("/ajustes/api/v1/apps/inventario/pasar-a-pro")
        self.assertEqual(r.status_code, 202, r.text)
        [p] = Path(TMP, "peticiones").glob("*.json")
        self.assertEqual(json.loads(p.read_text())["datos"], {"id": "inventario", "entorno": "pro", "version": "sha-1111111"})

    def test_clave_de_una_app_no_ve_las_demas(self):
        k = self.clave(apps=["inventario"])
        self.assertEqual([a["id"] for a in self.api(k).get("/ajustes/api/v1/apps").json()["apps"]], ["inventario"])
        self.assertEqual(self.api(k).get("/ajustes/api/v1/apps/tareas").status_code, 404)
        r = self.api(k).post("/ajustes/api/v1/apps/tareas/desplegar", json={"entorno": "dev", "version": "v1"})
        self.assertEqual(r.status_code, 404)

    def test_datos_malos(self):
        k = self.clave()
        r = self.api(k).post("/ajustes/api/v1/apps/inventario/desplegar", json={"entorno": "dev", "version": "a b; rm"})
        self.assertEqual(r.status_code, 400)
        r = self.api(k).post("/ajustes/api/v1/apps/inventario/desplegar", content=b"no es json")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(list(Path(TMP, "peticiones").glob("*.json")), [])

    def test_traspaso_trae_apps_y_no_la_clave(self):
        k = self.clave()
        r = self.api(k).get("/ajustes/api/v1/traspaso")
        self.assertEqual(r.status_code, 200)
        self.assertIn("text/markdown", r.headers["content-type"])
        self.assertIn("`inventario`", r.text)
        self.assertIn("https://pro.ejemplo.com/ajustes/api/v1", r.text)
        self.assertIn("no puede tocar PRO", r.text)
        self.assertNotIn(k, r.text)

    def test_estado(self):
        k = self.clave()
        r = self.api(k).get("/ajustes/api/v1/estado").json()
        self.assertTrue(r["agente_vivo"])
        self.assertEqual(r["en_cola"], 0)

    def test_ajustes_crea_ensena_una_vez_y_quita(self):
        import re
        c = cliente("henry", ["/IT"])
        csrf = re.search(r'name="csrf" value="([^"]+)"', c.get("/ajustes/").text).group(1)
        r = c.post("/ajustes/api/claves/", data={"nombre": "Claude", "dias": "30", "csrf": csrf})
        texto = re.search(r"(srv_[0-9a-f]{8}_[A-Za-z0-9_-]+)", r.text).group(1)
        self.assertEqual(claves.comprobar(texto)["entornos"], ["dev"])
        self.assertNotIn(texto, c.get("/ajustes/").text)
        cid = texto.split("_")[1]
        c.post("/ajustes/api/claves/quitar/", data={"id": cid, "csrf": csrf})
        self.assertIsNone(claves.comprobar(texto))
        self.assertEqual(self.api(texto).get("/ajustes/api/v1/yo").status_code, 401)

    def test_crear_clave_pide_csrf_e_it(self):
        r = cliente("ana", ["/PRO/Tareas/Admin"]).post("/ajustes/api/claves/", data={"nombre": "x", "csrf": "x"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(claves.listar(), [])


class Resultados(unittest.TestCase):
    def test_lo_ultimo_va_primero_aunque_el_nombre_ordene_antes(self):
        d = Path(TMP, "estado", "resultados")
        viejo, nuevo = d / "claude-pro-web-abc.json", d / "20261111214500000000-aaaaaa.json"
        viejo.write_text('{"id": "viejo"}')
        nuevo.write_text('{"id": "nuevo"}')
        os.utime(viejo, (1, 1))
        try:
            self.assertEqual(panel._resultados(1)[0]["id"], "nuevo")
        finally:
            viejo.unlink()
            nuevo.unlink()


class SoloIt(unittest.TestCase):
    """Un host de «Solo IT» (p. ej. n8n): NPM pregunta al panel antes de dejar pasar."""
    def setUp(self):
        poner_catalogo({**CATALOGO, "solo_it": {"n8n.ejemplo.com": ["webhook"]}})
        for p in Path(TMP, "peticiones").glob("*"):
            p.unlink()

    def de_n8n(self, usuario=None, grupos=()):
        c = TestClient(panel.app, base_url="http://n8n.ejemplo.com")
        if usuario:
            datos = {"usuario": usuario, "grupos": list(grupos), "id_token": "tok"}
            with mock.patch.object(panel, "canjear_codigo", return_value=datos) as canje:
                r = c.get("/ajustes/entrar?next=/home/workflows", follow_redirects=False)
                self.assertIn("redirect_uri=https%3A%2F%2Fn8n.ejemplo.com%2Fajustes%2Fentrar%2Fvuelta", r.headers["location"])
                from urllib.parse import parse_qs, urlparse
                state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
                r = c.get(f"/ajustes/entrar/vuelta?code=abc&state={state}", follow_redirects=False)
                self.assertEqual(r.headers["location"], "/home/workflows")
                self.assertEqual(canje.call_args[0][1], "https://n8n.ejemplo.com/ajustes/entrar/vuelta")
        return c

    def test_sin_entrar_401_sin_ser_it_403_y_de_it_204(self):
        self.assertEqual(self.de_n8n().get("/ajustes/solo-it/comprobar").status_code, 401)
        self.assertEqual(self.de_n8n("bruno", ["PRO/Tareas"]).get("/ajustes/solo-it/comprobar").status_code, 403)
        self.assertEqual(self.de_n8n("ana", ["IT"]).get("/ajustes/solo-it/comprobar").status_code, 204)

    def test_la_consulta_original_vuelve_entera(self):
        c = TestClient(panel.app, base_url="http://n8n.ejemplo.com")
        datos = {"usuario": "ana", "grupos": ["IT"], "id_token": "tok"}
        with mock.patch.object(panel, "canjear_codigo", return_value=datos):
            r = c.get("/ajustes/entrar?next=/oauth/consent&client_id=x&redirect_uri=https%3A%2F%2Fa.b%2Fc", follow_redirects=False)
            from urllib.parse import parse_qs, urlparse
            state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
            r = c.get(f"/ajustes/entrar/vuelta?code=abc&state={state}", follow_redirects=False)
        self.assertEqual(r.headers["location"], "/oauth/consent?client_id=x&redirect_uri=https%3A%2F%2Fa.b%2Fc")

    def test_otro_host_sigue_volviendo_a_pro(self):
        c = TestClient(panel.app, base_url="http://otro.ejemplo.com")
        r = c.get("/ajustes/entrar?next=/", follow_redirects=False)
        self.assertIn("redirect_uri=https%3A%2F%2Fpro.ejemplo.com", r.headers["location"])

    def test_ajustes_pide_solo_it(self):
        c = cliente("ana", ["/IT"])
        csrf = c.get("/ajustes/").text.split('name="csrf" value="')[1].split('"')[0]
        r = c.post("/ajustes/solo-it/", data={"csrf": csrf, "dominio": "n8n.ejemplo.com", "abiertas": "webhook api/v1"},
                   follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        pet = json.loads(next(Path(TMP, "peticiones").glob("*.json")).read_text())
        self.assertEqual((pet["accion"], pet["datos"]), ("solo_it", {"dominio": "n8n.ejemplo.com", "abiertas": "webhook api/v1", "activo": "si"}))
        r = c.post("/ajustes/solo-it/", data={"csrf": csrf, "dominio": "n8n.ejemplo.com", "abiertas": "a;b"}, follow_redirects=False)
        self.assertEqual(len(list(Path(TMP, "peticiones").glob("*.json"))), 1)
