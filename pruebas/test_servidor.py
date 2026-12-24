# -*- coding: utf-8 -*-
"""Pruebas de servidor.py sin tocar Docker ni Keycloak (se simulan).
  python -m unittest discover -s pruebas -v"""
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))
import servidor as S  # noqa: E402

TAREAS_CONF = """# app: Gestor de Tareas
# salud: version/
location = /tareas { return 308 /tareas/; }
location /tareas/ {
  set $destino http://tareas-dev:8000;
  proxy_pass $destino;
}
"""
LINAI_CONF = """# app: Lin-AI
# grupo: DEV/Lin-AI
location /linai/ { proxy_pass http://linai-dev:8000/; }
"""


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.dir = self.tmp / "servidor"
        self.legado = self.tmp / "tareas" / "entrada"
        for ent in S.ENTORNOS:
            (self.legado / ent / "apps").mkdir(parents=True)
        (self.legado / "dev" / "apps" / "tareas.conf").write_text(TAREAS_CONF)
        (self.legado / "dev" / "apps" / "linai.conf").write_text(LINAI_CONF)
        (self.legado / "dev" / "apps" / "MAL nombre.conf").write_text("x")
        (self.legado / "grupos").write_text("paginas Paginas\n")
        self.dir.mkdir()
        (self.dir / "servidor.env").write_text(
            f"DOMINIO_DEV=dev.ejemplo.com\nDOMINIO_PRO=pro.ejemplo.com\nLEGADO={self.legado}\n"
            "KEYCLOAK_ISSUER=https://u.ejemplo.com/auth/realms/general\nENTORNOS_GESTIONADOS=dev\nPANEL_CLAVE=x\n")
        self.p = mock.patch.object(S, "DIR", self.dir)
        self.p.start()
        S.preparar_carpetas()
        S._RECHAZADAS.clear()

    def tearDown(self):
        self.p.stop()

    def alta(self, **m):
        base = {"ruta": "inventario", "nombre": "Inventario", "grupo": "Inventario",
                "despliegue": {"tipo": "servidor", "imagen": "ghcr.io/yo/inventario"}}
        S.guardar_registro(S.validar_manifiesto({**base, **m}, "yo/inventario"), "yo/inventario")



class Memoria(Base):
    def test_la_memoria_del_manifiesto_sobrevive_al_releer_el_registro(self):
        self.alta(despliegue={"tipo": "servidor", "imagen": "ghcr.io/yo/inventario", "memoria_mb": 1024})
        self.assertEqual(S.registro()["inventario"]["manifiesto"]["despliegue"]["memoria"], 1024)

    def test_desplegar_con_memoria_la_cambia_en_el_registro(self):
        self.alta()
        with mock.patch.object(S, "desplegar_app") as dep, mock.patch.object(S, "log"):
            S._acc_desplegar({"id": "inventario", "entorno": "pro", "version": "sha-abc1234", "memoria_mb": 1024})
        dep.assert_called_once_with("inventario", "pro", "sha-abc1234")
        self.assertEqual(S.registro()["inventario"]["manifiesto"]["despliegue"]["memoria"], 1024)
        self.assertEqual(S.registro()["inventario"]["repo"], "yo/inventario")

    def test_desplegar_sin_secret_lo_pide_a_keycloak_antes(self):
        self.alta(keycloak={"cliente": "{ruta}-{entorno}"})
        pedidos = []

        def kc_de(ida):
            pedidos.append(ida)
            S.poner_env(self.dir / "secretos" / "inventario-pro.env", {"KEYCLOAK_CLIENT_SECRET": "s3"})
        (self.dir / "secretos").mkdir(exist_ok=True)
        ok = mock.Mock(returncode=0)
        with mock.patch.object(S, "_keycloak_de", side_effect=kc_de), mock.patch.object(S, "log"), \
                mock.patch.object(S.subprocess, "run", return_value=ok), mock.patch.object(S, "_dca"), \
                mock.patch.object(S, "app_responde", return_value=True), mock.patch.object(S, "_compose_app"):
            S.desplegar_app("inventario", "pro", "sha-abc1234")
        self.assertEqual(pedidos, ["inventario"])
        env = S.leer_env(self.dir / "apps" / "inventario" / "pro" / "app.env")
        self.assertEqual(env["KEYCLOAK_CLIENT_SECRET"], "s3")

    def test_desplegar_sin_secret_y_keycloak_falla_no_arranca(self):
        self.alta(keycloak={"cliente": "{ruta}-{entorno}"})
        with mock.patch.object(S, "_keycloak_de"), mock.patch.object(S, "log"), mock.patch.object(S, "_dca") as dca:
            with self.assertRaises(S.Error):
                S.desplegar_app("inventario", "pro", "sha-abc1234")
        dca.assert_not_called()

    def test_memoria_fuera_de_rango_no_despliega(self):
        self.alta()
        with mock.patch.object(S, "desplegar_app") as dep:
            for malo in (10, 99999, "x"):
                with self.assertRaises(S.Error):
                    S._acc_desplegar({"id": "inventario", "entorno": "dev", "version": "sha-abc1234", "memoria_mb": malo})
        dep.assert_not_called()

class RedPrivada(Base):
    """La app entra también en la red de su base de datos."""

    def setUp(self):
        super().setUp()
        self.alta()
        self.d = self.dir / "apps" / "inventario" / "dev"
        self.d.mkdir(parents=True)
        (self.d / ".env").write_text("IMAGEN=ghcr.io/yo/inventario\nVERSION=sha-abc1234\n")
        S._compose_app(S.registro()["inventario"]["manifiesto"], "dev", "inventario", "inventario-dev")
        self.antes = self.compose()

    def compose(self):
        return (self.d / "docker-compose.yml").read_text()

    def red(self, red, responde=True, existe=0, dca=None):
        hecho = mock.Mock(returncode=existe)
        with mock.patch.object(S.subprocess, "run", return_value=hecho), mock.patch.object(S, "_dca", side_effect=dca) as d, \
                mock.patch.object(S, "app_responde", return_value=responde), mock.patch.object(S.time, "sleep"), mock.patch.object(S, "log"):
            S.red_privada("inventario", "dev", red)
        return d

    def test_poner_conservar_y_quitar(self):
        self.assertNotIn("privada", self.antes)
        self.red("bd_interna").assert_called_once_with("inventario", "dev", "up", "-d")
        self.assertIn("      privada: {}\nvolumes:", self.compose())
        self.assertIn("  privada:\n    name: bd_interna\n    external: true\n", self.compose())
        S._compose_app(S.registro()["inventario"]["manifiesto"], "dev", "inventario", "inventario-dev")   # otro despliegue
        self.assertIn("bd_interna", self.compose())
        self.assertEqual(S.leer_env(self.d / ".env")["VERSION"], "sha-abc1234")
        self.red("quitar")
        self.assertEqual(self.compose(), self.antes)

    def test_si_algo_va_mal_queda_como_estaba(self):
        with self.assertRaises(S.Error):
            self.red("bd_interna", responde=False)
        self.assertEqual(self.compose(), self.antes)
        with self.assertRaises(S.Error):
            self.red("bd_interna", dca=[S.Error("x"), ""])
        self.assertEqual(self.compose(), self.antes)

    def test_lo_que_no_vale(self):
        for red, existe in (("mal nombre", 0), ("proxy_default", 0), ("no-existe", 1), ("--x", 0)):
            with self.assertRaises(S.Error):
                self.red(red, existe=existe)
        self.assertEqual(self.compose(), self.antes)


class TambienResponde(Base):
    """Una app que toma la dirección de una instalación anterior (p. ej. tareas-dev) en un entorno."""

    def compose(self, tambien=""):
        S._compose_app(S.registro()["inventario"]["manifiesto"], "dev", "inventario", "inventario-dev", tambien)
        return (self.dir / "apps" / "inventario" / "dev" / "docker-compose.yml").read_text()

    def registrar(self, **d):
        man = {"ruta": "inventario", "nombre": "Inventario", "grupo": "Inventario",
               "despliegue": {"tipo": "servidor", "imagen": "ghcr.io/yo/inventario"}}
        with mock.patch.object(S, "_keycloak_de"), mock.patch.object(S, "aplicar_todo"), mock.patch.object(S, "log"):
            S._acc_registrar({"repo": "yo/inventario", "manifiesto": man, **d})

    def test_sin_el_campo_el_compose_sale_igual_que_antes(self):
        self.alta()
        texto = self.compose()
        self.assertIn("aliases: [inventario-dev]\n", texto)
        self.assertEqual(texto, self.compose(""))

    def test_con_el_campo_responde_tambien_con_el_otro_nombre(self):
        self.alta()
        self.assertIn("aliases: [inventario-dev, tareas-dev]\n", self.compose("tareas-dev"))

    def test_se_guarda_por_entorno_se_conserva_y_se_quita(self):
        self.registrar(tambien_dev="tareas-dev")
        self.assertEqual(S.registro()["inventario"]["tambien"], {"dev": "tareas-dev"})
        self.registrar()  # releer el manifiesto no lo borra
        self.assertEqual(S.registro()["inventario"]["tambien"], {"dev": "tareas-dev"})
        self.registrar(tambien_pro="tareas-pro")
        self.assertEqual(S.registro()["inventario"]["tambien"], {"dev": "tareas-dev", "pro": "tareas-pro"})
        self.registrar(tambien_dev="ninguno")
        self.assertEqual(S.registro()["inventario"]["tambien"], {"pro": "tareas-pro"})
        with self.assertRaises(S.Error):
            self.registrar(tambien_dev="MAL nombre")

    def test_no_toma_un_nombre_que_ya_tiene_otro_contenedor(self):
        self.registrar(tambien_dev="tareas-dev")
        (self.dir / "secretos").mkdir(exist_ok=True)
        S.poner_env(self.dir / "secretos" / "inventario-dev.env", {"KEYCLOAK_CLIENT_SECRET": "s3"})
        with mock.patch.object(S, "contenedor_de", return_value="tareas-dev-app-1"), mock.patch.object(S, "log"), \
                mock.patch.object(S, "_dca") as dca, mock.patch.object(S, "_compose_app") as comp:
            with self.assertRaisesRegex(S.Error, "tareas-dev ya es de tareas-dev-app-1"):
                S.desplegar_app("inventario", "dev", "sha-abc1234")
        dca.assert_not_called()
        comp.assert_not_called()
        ok = mock.Mock(returncode=0)
        with mock.patch.object(S, "contenedor_de", return_value="inventario-dev-app-1"), mock.patch.object(S, "log"), \
                mock.patch.object(S.subprocess, "run", return_value=ok), mock.patch.object(S, "_dca"), \
                mock.patch.object(S, "app_responde", return_value=True), mock.patch.object(S, "_compose_app") as comp, \
                mock.patch.object(S, "comprobar_estandar", return_value=[]), mock.patch.object(S, "guardar_estandar"):
            S.desplegar_app("inventario", "dev", "sha-abc1234")
        self.assertEqual(comp.call_args.args[4], "tareas-dev")

    def test_una_app_de_workflow_no_puede_tomar_otro_nombre(self):
        man = {"ruta": "inventario", "nombre": "Inventario", "grupo": "Inventario", "despliegue": {"workflow": "d.yml"}}
        with mock.patch.object(S, "_keycloak_de"), mock.patch.object(S, "aplicar_todo"), mock.patch.object(S, "log"):
            with self.assertRaises(S.Error):
                S._acc_registrar({"repo": "yo/inventario", "manifiesto": man, "tambien_dev": "tareas-dev"})


class Manifiesto(Base):
    def test_minimo_y_valores_por_defecto(self):
        m = S.validar_manifiesto({"ruta": "linai", "nombre": "Lin-AI", "grupo": "/DEV/Lin-AI",
                                  "despliegue": {"workflow": "linai.yml"}}, "yo/spsil")
        self.assertEqual(m["grupo"], "Lin-AI")
        self.assertEqual(m["contenedor"], "{ruta}-{entorno}")
        self.assertEqual((m["prefijo"], m["entrada"], m["version"]), ("quitar", "servidor", "version/"))
        self.assertEqual(m["despliegue"]["repo"], "yo/spsil")
        self.assertEqual(m["despliegue"]["campo_entorno"], "entorno")

    def test_rechaza_lo_que_no_cuadra(self):
        malos = [{"ruta": "ajustes"}, {"ruta": "A"}, {"ruta": "x;rm"}, {"ruta": "app", "contenedor": "a b"},
                 {"ruta": "app", "puerto": 0}, {"ruta": "app", "prefijo": "otro"},
                 {"ruta": "app", "despliegue": {"tipo": "workflow", "workflow": "../x.yml", "repo": "a/b"}},
                 {"ruta": "app", "despliegue": {"tipo": "servidor", "imagen": "img:latest"}},
                 {"ruta": "app", "nombre": "x'; alert(1)"}, {"ruta": "app", "grupo": "a;b"},
                 {"ruta": "app", "version": "a b"}, {"ruta": "app", "icono": "../x.png"},
                 {"ruta": "app", "icono": "img/"}, {"ruta": "app", "icono": "a b.png"},
                 {"ruta": "app", "contenedor": "x\nx"}]
        for m in malos:
            with self.assertRaises(S.Error, msg=m):
                S.validar_manifiesto(m)

    def test_contenedor_sin_espacios_ni_saltos(self):
        # Un salto de línea al final rompería la entrada de nginx de todo el entorno.
        self.assertEqual(S.validar_manifiesto({"ruta": "app", "contenedor": "app-{entorno}\n"})["contenedor"], "app-{entorno}")
        self.assertIsNone(S.CONTENEDOR.match("x\n"))
        self.assertIsNone(S.ID_PETICION.match("abcdef\n"))

    def test_icono(self):
        self.assertEqual(S.validar_manifiesto({"ruta": "app", "icono": "/img/logo.png"})["icono"], "img/logo.png")
        self.assertNotIn("icono", S.validar_manifiesto({"ruta": "app"}))

    def test_servidor_lleva_cliente_de_keycloak(self):
        m = S.validar_manifiesto({"ruta": "app", "despliegue": {"tipo": "servidor", "imagen": "ghcr.io/a/b"}})
        self.assertEqual(m["keycloak"], {"cliente": "{ruta}-{entorno}"})


class OtraDireccion(Base):
    """Se entra por otra dirección y la app sigue siendo la misma."""

    def registrar(self, ruta="inventario", **d):
        man = {"ruta": ruta, "nombre": "Inventario", "grupo": "Inventario",
               "despliegue": {"tipo": "servidor", "imagen": f"ghcr.io/yo/{ruta}"}, **d.pop("man", {})}
        with mock.patch.object(S, "_keycloak_de"), mock.patch.object(S, "aplicar_todo"), mock.patch.object(S, "log"):
            S._acc_registrar({"repo": f"yo/{ruta}", "manifiesto": man, **d})

    def test_solo_cambia_la_direccion_y_solo_en_ese_entorno(self):
        self.registrar()
        antes = {e: S.ficheros_entrada(e)["apps/inventario.conf"] for e in S.ENTORNOS}
        self.registrar(direccion_dev="/almacen/")
        reg = S.registro()
        self.assertEqual((S.camino(reg, reg["inventario"], "dev"), S.camino(reg, reg["inventario"], "pro")), ("/almacen", "/inventario"))
        self.assertEqual(S.contenedor_en(reg["inventario"], "dev"), "inventario-dev")
        self.assertEqual(S.ficheros_entrada("pro")["apps/inventario.conf"], antes["pro"])
        dev = S.ficheros_entrada("dev")["apps/inventario.conf"]
        self.assertIn("X-Forwarded-Prefix /almacen;", dev)
        self.assertIn("rewrite ^/inventario/(.*)$ /almacen/$1 redirect;", dev)
        api = dev.split("location /inventario/api/ {")[1]
        self.assertIn("set $destino inventario-dev:8000;", api)
        self.assertIn("X-Forwarded-Prefix /inventario;", api)
        self.registrar()   # releer el manifiesto no la borra
        self.assertEqual(S.registro()["inventario"]["direcciones"], {"dev": "almacen"})
        self.registrar(direccion_dev="ninguno")
        self.assertEqual({e: S.ficheros_entrada(e)["apps/inventario.conf"] for e in S.ENTORNOS}, antes)

    def test_nunca_dos_apps_en_la_misma_direccion(self):
        self.registrar(direccion_dev="almacen")
        self.registrar("otra")
        for d in ({"direccion_dev": "almacen"}, {"direccion_dev": "inventario"}, {"direccion_pro": "ajustes"},
                  {"direccion_pro": "a b"}, {"direccion_pro": "x;y"}):
            with self.assertRaises(S.Error, msg=d):
                self.registrar("otra", **d)
        with self.assertRaisesRegex(S.Error, "ya es la dirección de inventario"):
            self.registrar("almacen")

    def test_una_app_con_entrada_propia_no_puede(self):
        with self.assertRaises(S.Error):
            self.registrar(direccion_dev="almacen", man={"entrada": "propia", "despliegue": {"workflow": "d.yml"}})


class Entrada(Base):
    def test_default_manda_portada_y_ajustes_al_panel(self):
        f = S.ficheros_entrada("dev")["default.conf"]
        self.assertIn("proxy_pass $panel/portada/;", f)
        self.assertIn("proxy_set_header X-Entorno dev;", f)
        self.assertIn("include /etc/nginx/conf.d/legado/*.conf;", f)

    def test_legado_se_copia_tal_cual(self):
        f = S.ficheros_entrada("dev")
        self.assertEqual(f["legado/tareas.conf"], TAREAS_CONF)
        self.assertEqual(f["legado/linai.conf"], LINAI_CONF)
        self.assertFalse(any("MAL" in k for k in f))
        self.assertFalse(any(k.startswith("legado/") for k in S.ficheros_entrada("pro")))

    def test_app_del_servidor_quita_su_conf_de_antes(self):
        self.alta(ruta="tareas", nombre="Tareas", prefijo="conservar", contenedor="tareas-{entorno}",
                  despliegue={"tipo": "workflow", "workflow": "despliegue.yml"})
        f = S.ficheros_entrada("dev")
        self.assertNotIn("legado/tareas.conf", f)
        self.assertIn("set $destino tareas-dev:8000;", f["apps/tareas.conf"])
        self.assertNotIn("rewrite", f["apps/tareas.conf"])
        self.assertIn("X-Forwarded-Prefix /tareas;", f["apps/tareas.conf"])

    def test_propia_mantiene_su_conf(self):
        self.alta(ruta="linai", nombre="Lin-AI", entrada="propia", despliegue={"tipo": "workflow", "workflow": "linai.yml"})
        f = S.ficheros_entrada("dev")
        self.assertIn("legado/linai.conf", f)
        self.assertNotIn("apps/linai.conf", f)

    def test_quitar_prefijo_y_dominio(self):
        self.alta()
        reg = json.loads((self.dir / "registro" / "inventario.json").read_text())
        reg["dominio"] = "inventario.ejemplo.com"
        (self.dir / "registro" / "inventario.json").write_text(json.dumps(reg))
        dev, pro = S.ficheros_entrada("dev"), S.ficheros_entrada("pro")
        self.assertIn("rewrite ^/inventario/(.*)$ /$1 break;", dev["apps/inventario.conf"])
        self.assertNotIn("dominio-inventario.conf", dev)
        self.assertIn("server_name inventario.ejemplo.com;", pro["dominio-inventario.conf"])
        self.assertIn("set $destino inventario-pro:8000;", pro["dominio-inventario.conf"])
        # el www del mismo dominio redirige al dominio sin www
        self.assertIn("server_name www.inventario.ejemplo.com;", pro["dominio-inventario.conf"])
        self.assertIn("return 301 https://inventario.ejemplo.com$request_uri;", pro["dominio-inventario.conf"])

    def test_entrada_fuera_de_buscadores(self):
        # la entrada de cada entorno (logins, portadas, DEV) no se indexa
        for ent in S.ENTORNOS:
            self.assertIn('add_header X-Robots-Tag "noindex, nofollow" always;', S.ficheros_entrada(ent)["default.conf"])

    def _con_dominio(self, dom, **kw):
        self.alta(**kw)
        reg = json.loads((self.dir / "registro" / "inventario.json").read_text())
        reg["dominio"] = dom
        (self.dir / "registro" / "inventario.json").write_text(json.dumps(reg))
        return S.ficheros_entrada("pro")["dominio-inventario.conf"]

    def test_dominio_propio_se_indexa_salvo_que_lo_pida(self):
        self.assertNotIn("X-Robots-Tag", self._con_dominio("inventario.otro.com"))
        self.assertIn('add_header X-Robots-Tag "noindex, nofollow" always;',
                      self._con_dominio("inventario.otro.com", buscadores=False))

    def test_dominio_del_servidor_nunca_se_indexa(self):
        # pro.ejemplo.com → todo *.ejemplo.com es del servidor (logins, Keycloak…)
        self.assertEqual(S.dominio_interno(S.cfg()), "ejemplo.com")
        self.assertIn('add_header X-Robots-Tag "noindex, nofollow" always;', self._con_dominio("inventario.ejemplo.com"))
        self.assertFalse(S.es_interno(S.cfg(), "arcedatalab.com"))
        self.assertFalse(S.es_interno(S.cfg(), "otroejemplo.com"))

    def test_npm_noindex_vuelve_atras_si_npm_lo_rechaza(self):
        hosts = [{"id": 1, "domain_names": ["n8n.ejemplo.com"], "advanced_config": "x;"},
                 {"id": 2, "domain_names": ["users.ejemplo.com"], "advanced_config": ""}]
        puestos = []

        def falso(metodo, ruta, datos=None, token=""):
            if metodo == "GET":
                return hosts
            puestos.append((ruta, datos["advanced_config"]))
            return {"meta": {"nginx_online": False, "nginx_err": "unknown directive"}}
        with mock.patch.object(S, "_npm", side_effect=falso), mock.patch.object(S, "npm_token", return_value="t"):
            with self.assertRaises(S.Error):
                S.npm_no_indexar_internos()
        # el primero se prueba, se devuelve a como estaba y el segundo no se toca
        self.assertEqual([r for r, _ in puestos], ["/api/nginx/proxy-hosts/1", "/api/nginx/proxy-hosts/1"])
        self.assertEqual(puestos[-1][1], "x;")

    def test_npm_noindex_solo_en_hosts_internos(self):
        hosts = [
            {"id": 1, "domain_names": ["users.ejemplo.com"], "advanced_config": "proxy_buffer_size 128k;"},
            {"id": 2, "domain_names": ["web.otro.com", "www.web.otro.com"], "advanced_config": ""},
            {"id": 3, "domain_names": ["demo.ejemplo.com"], "advanced_config": 'more_set_headers "X-Robots-Tag: noindex, nofollow";'},
            {"id": 5, "domain_names": ["citas.ejemplo.com"], "advanced_config": 'add_header X-Robots-Tag "noindex, nofollow" always;'},
            {"id": 6, "domain_names": ["otra.ejemplo.com"], "advanced_config": 'location / { add_header X-Robots-Tag none; }'},
            {"id": 4, "domain_names": ["n8n.ejemplo.com"], "advanced_config": None},
        ]
        puestos = {}

        def falso(metodo, ruta, datos=None, token=""):
            if metodo == "GET":
                return hosts
            puestos[ruta] = datos
            return {}
        with mock.patch.object(S, "_npm", side_effect=falso), mock.patch.object(S, "npm_token", return_value="t"):
            self.assertEqual(S.npm_no_indexar_internos(), 3)
        self.assertEqual(sorted(puestos), ["/api/nginx/proxy-hosts/1", "/api/nginx/proxy-hosts/4", "/api/nginx/proxy-hosts/5"])
        mas = 'more_set_headers "X-Robots-Tag: noindex, nofollow";'
        self.assertEqual(puestos["/api/nginx/proxy-hosts/1"]["advanced_config"], "proxy_buffer_size 128k;\n" + mas)
        self.assertEqual(puestos["/api/nginx/proxy-hosts/4"]["advanced_config"], mas)
        # el add_header de antes (que NPM anulaba) se cambia por more_set_headers
        self.assertEqual(puestos["/api/nginx/proxy-hosts/5"]["advanced_config"], mas)

    def _hsts(self, hosts, respuesta=None):
        puestos = []

        def falso(metodo, ruta, datos=None, token=""):
            if metodo == "GET":
                return hosts
            puestos.append((ruta.rsplit("/", 1)[-1], datos))
            return respuesta or {}
        with mock.patch.object(S, "_npm", side_effect=falso), mock.patch.object(S, "npm_token", return_value="t"):
            try:
                S.npm_https()
            except S.Error:
                puestos.append("error")
        return puestos

    def test_https_obligatorio_y_hsts_donde_hay_certificado(self):
        ssl = {"certificate_id": 3, "ssl_forced": True, "enabled": True}
        linea = 'more_set_headers "Strict-Transport-Security: max-age=604800";'
        hosts = [
            {**ssl, "id": 1, "advanced_config": "proxy_buffer_size 128k;"},
            {**ssl, "id": 2, "advanced_config": linea},
            {**ssl, "id": 3, "advanced_config": 'x;\nmore_set_headers "Strict-Transport-Security: max-age=60";'},
            {**ssl, "id": 4, "advanced_config": 'add_header Strict-Transport-Security "max-age=9" always;'},
            {**ssl, "id": 5, "hsts_enabled": True},
            {**ssl, "id": 6, "ssl_forced": False},
            {**ssl, "id": 8, "enabled": False},
            {**ssl, "id": 7, "certificate_id": 0},
        ]
        self.assertEqual(self._hsts(hosts), [
            ("1", {"advanced_config": "proxy_buffer_size 128k;\n" + linea}), ("3", {"advanced_config": "x;\n" + linea}),
            ("6", {"ssl_forced": True, "advanced_config": linea})])

    def test_hsts_vuelve_atras_si_npm_no_lo_acepta(self):
        h = {"id": 1, "certificate_id": 3, "ssl_forced": False, "advanced_config": "x;", "domain_names": ["a.b"]}
        puestos = self._hsts([h, {**h, "id": 2}], {"meta": {"nginx_online": False}})
        self.assertEqual(puestos[1:], [("1", {"ssl_forced": False, "advanced_config": "x;"}), "error"])   # y el segundo no se toca

    def test_hsts_segundos(self):
        self.assertIn("max-age=0\"", S.linea_hsts({"HSTS_SEGUNDOS": "0"}))
        for malo in ("1 dia", "-1", "9\";x"):
            with self.assertRaises(S.Error):
                S.linea_hsts({"HSTS_SEGUNDOS": malo})

    def test_buscadores_tiene_que_ser_si_o_no(self):
        with self.assertRaises(S.Error):
            S.validar_manifiesto({"ruta": "crm", "buscadores": "no"})
        self.assertNotIn("buscadores", S.validar_manifiesto({"ruta": "crm"}))
        self.assertIs(S.validar_manifiesto({"ruta": "crm", "buscadores": False})["buscadores"], False)

    def test_dominio_con_www_no_se_duplica(self):
        self.assertEqual(S.conf_www("www.ejemplo.com"), "")
        self.assertIn("server_name www.ejemplo.com;", S.conf_www("ejemplo.com"))

    def test_aplicar_vuelve_atras_si_nginx_no_la_acepta(self):
        with mock.patch.object(S, "nginx_valida"), mock.patch("subprocess.run"):
            self.assertTrue(S.aplicar_entrada("dev"))
        antes = S._leer_carpeta(self.dir / "entrada" / "dev")
        self.alta()
        with mock.patch.object(S, "nginx_valida", side_effect=S.Error("roto")), mock.patch("subprocess.run"):
            with self.assertRaises(S.Error):
                S.aplicar_entrada("dev")
        self.assertEqual(S._leer_carpeta(self.dir / "entrada" / "dev"), antes)

    def test_no_reintenta_lo_que_nginx_rechazo(self):
        with mock.patch.object(S, "nginx_valida", side_effect=S.Error("roto")) as v, mock.patch("subprocess.run"):
            with self.assertRaises(S.Error):
                S.aplicar_entrada("dev")
            self.assertFalse(S.aplicar_entrada("dev"))
        self.assertEqual(v.call_count, 1)

    def test_sin_cambios_no_recarga(self):
        with mock.patch.object(S, "nginx_valida") as v, mock.patch("subprocess.run"):
            S.aplicar_entrada("dev")
            self.assertFalse(S.aplicar_entrada("dev"))
        self.assertEqual(v.call_count, 1)


class LimitesYEscaneos(Base):
    def test_el_limite_va_solo_en_dev_si_no_se_dice_otra_cosa(self):
        self.assertIn("00-limites.conf", S.ficheros_entrada("dev"))
        self.assertNotIn("00-limites.conf", S.ficheros_entrada("pro"))

    def test_limites_en(self):
        S.poner_env(self.dir / "servidor.env", {"LIMITES_EN": "dev pro"})
        self.assertIn("00-limites.conf", S.ficheros_entrada("pro"))
        S.poner_env(self.dir / "servidor.env", {"LIMITES_EN": "no"})
        self.assertNotIn("00-limites.conf", S.ficheros_entrada("dev"))

    def _filtro(self):
        texto = S.conf_escaneos(S.cfg())["filter.d/servidor-escaneos.conf"]
        linea = next(l for l in texto.splitlines() if l.startswith("failregex"))
        # fail2ban quita la fecha de la linea antes de aplicar la regla
        return re.compile(linea.split(" = ", 1)[1].replace("<HOST>", r"(?P<ip>[\d.]+)"))

    def _linea(self, ruta, estado=404):
        return (f' - {estado} {estado} - GET https dev.ejemplo.com "{ruta}" [Client 203.0.113.7] '
                '[Length 10] [Gzip -] [Sent-to entrada-dev] "curl" "-"')

    def test_reconoce_los_escaneos(self):
        f = self._filtro()
        for ruta in ("/.env", "/.env.local", "/tareas/.git/config", "/wp-login.php", "/blog/wp-admin/x", "/phpMyAdmin/"):
            self.assertEqual(f.search(self._linea(ruta))["ip"], "203.0.113.7", ruta)

    def test_reconoce_los_escaneos_directos_a_la_ip(self):
        linea = ' {} - GET http 203.0.113.1 "{}" [Client 203.0.113.7] [Length 10] [Gzip -] "curl" "-"'
        for estado in (200, 404):
            self.assertEqual(self._filtro().search(linea.format(estado, "/.env"))["ip"], "203.0.113.7")
        self.assertIsNone(self._filtro().search(linea.format(404, "/")))

    def test_no_toca_a_la_gente(self):
        f = self._filtro()
        for ruta in ("/", "/tareas/", "/.well-known/openid-configuration", "/environment", "/buscar?q=/.env",
                     "/tareas/api/v1/git", "/x/a.gitignore-guia"):
            self.assertIsNone(f.search(self._linea(ruta)), ruta)
        self.assertIsNone(f.search(self._linea("/wp-login.php", 200)))   # un WordPress de verdad

    def test_ips_permitidas_y_ssh(self):
        S.poner_env(self.dir / "servidor.env", {"IPS_PERMITIDAS": "203.0.113.9, 198.51.100.0/24"})
        jail = S.conf_escaneos(S.cfg())["jail.d/servidor-escaneos.conf"]
        self.assertIn("172.16.0.0/12 192.168.0.0/16 203.0.113.9 198.51.100.0/24", jail)
        self.assertIn('port="80,443"', jail)
        S.poner_env(self.dir / "servidor.env", {"IPS_PERMITIDAS": "x\n[otra]"})
        with self.assertRaises(S.Error):
            S.conf_escaneos(S.cfg())

    def test_si_fail2ban_no_acepta_la_config_se_quita(self):
        with mock.patch.object(S, "FAIL2BAN", self.tmp / "f2b"), mock.patch("shutil.which", return_value="/x"), \
                mock.patch("subprocess.run"), mock.patch.object(S, "run", side_effect=S.Error("mal")):
            with self.assertRaises(S.Error):
                S.escaneos("poner")
        self.assertEqual([p for p in (self.tmp / "f2b").rglob("*") if p.is_file()], [])


class Copias(Base):
    """Con tar y age de verdad; Docker, de mentira."""

    def setUp(self):
        super().setUp()
        age = os.environ.get("AGE_PRUEBAS", "")
        if not age:
            self.skipTest("AGE_PRUEBAS: carpeta con age y age-keygen (servidor.instalar_age)")
        self.keygen = f"{age}/age-keygen"
        (self.dir / "bin").mkdir()
        shutil.copy(f"{age}/age", self.dir / "bin" / "age")
        self.alta()
        self.app = S._dir_app("inventario", "dev")
        self.app.mkdir(parents=True)
        (self.app / ".env").write_text("IMAGEN=ghcr.io/yo/inventario\nVERSION=sha-1\n")
        (self.app / "app.env").write_text("KEYCLOAK_ISSUER=https://u/x\nKEYCLOAK_CLIENT_SECRET=secretisimo\n"
                                          "BROKKR_CLAVE_DATOS=claveprivada\nAPP_URL_PUBLICA=https://dev/x\n")
        self.datos = self.tmp / "vol" / "_data"
        (self.datos / "base").mkdir(parents=True)
        (self.datos / "base" / "1").write_text("paciente inventado")
        self.privada = self.tmp / "clave.txt"
        subprocess.run([self.keygen, "-o", str(self.privada)], check=True, capture_output=True)
        publica = subprocess.run([self.keygen, "-y", str(self.privada)], check=True, capture_output=True, text=True).stdout
        S.poner_env(self.dir / "servidor.env", {"COPIAS_CLAVE_PUBLICA": publica.strip()})
        self.ordenes = []
        real = S.run

        def run(cmd, *a, **k):
            return f"{self.datos}\n" if cmd[:3] == ["docker", "volume", "inspect"] else real(cmd, *a, **k)

        def dca(ida, ent, *args):
            self.ordenes.append(args[0])
            return "abc\n" if args[0] == "ps" else ""
        for p in (mock.patch.object(S, "run", run), mock.patch.object(S, "_dca", dca), mock.patch.object(S, "log"),
                  mock.patch.object(S, "app_responde", return_value=True), mock.patch("time.sleep")):
            p.start()
            self.addCleanup(p.stop)

    def _poner(self):
        S.copias(["poner", "inventario", "dev"])

    def _ficheros(self):
        return sorted(S._dir_copias("inventario", "dev").glob("*.age"))

    def test_se_cifra_y_se_abre_solo_con_la_clave(self):
        res = S.hacer_copia("inventario", "dev")
        self.assertEqual(self.ordenes, ["ps", "stop", "start"])
        f = self._ficheros()[0]
        self.assertEqual((f.name, f.stat().st_mode & 0o777), (res["fichero"], 0o600))
        self.assertNotIn(b"paciente", f.read_bytes())
        S.abrir_copia(str(f), str(self.privada), str(self.tmp / "abierta"))
        self.assertEqual((self.tmp / "abierta" / "_data" / "base" / "1").read_text(), "paciente inventado")
        texto = (self.tmp / "abierta" / "copia.json").read_text()
        self.assertNotIn("secretisimo", texto)
        self.assertNotIn("claveprivada", texto)
        info = json.loads(texto)
        self.assertEqual(info["claves_que_faltan"], ["BROKKR_CLAVE_DATOS", "KEYCLOAK_CLIENT_SECRET"])
        self.assertEqual(info["variables"]["KEYCLOAK_ISSUER"], "https://u/x")
        otra = self.tmp / "otra.txt"
        subprocess.run([self.keygen, "-o", str(otra)], check=True, capture_output=True)
        with self.assertRaises(S.Error):
            S.abrir_copia(str(f), str(otra), str(self.tmp / "no"))
        self.assertFalse((self.tmp / "no").exists())

    def test_si_falla_la_app_arranca_y_queda_apuntado_con_la_ultima_buena(self):
        buena = S.hacer_copia("inventario", "dev")
        with mock.patch.object(S, "_cifrar", side_effect=S.Error("disco roto")), self.assertRaises(S.Error):
            S.hacer_copia("inventario", "dev")
        self.assertEqual(self.ordenes[-2:], ["stop", "start"])
        x = S.leer_copia("inventario", "dev")
        self.assertEqual((x["ok"], x["error"], x["buena"]["fichero"]), (False, "disco roto", buena["fichero"]))
        self.assertEqual(list(S._dir_copias("inventario", "dev").glob(".*.tmp")), [])

    def test_si_se_corto_a_medias_se_arranca(self):
        d = S._dir_copias("inventario", "dev")
        d.mkdir(parents=True)
        (d / ".parada").touch()
        S.retomar_copias()
        S.retomar_copias()
        self.assertEqual(self.ordenes, ["start"])

    def test_una_app_parada_se_copia_sin_arrancarla(self):
        with mock.patch.object(S, "_dca", side_effect=lambda *a: self.ordenes.append(a[2]) or ""):
            S.hacer_copia("inventario", "dev")
        self.assertEqual(self.ordenes, ["ps"])

    def test_una_por_noche_y_solo_donde_esta_puesta(self):
        zona = dt.timezone.utc
        noche = dt.datetime(2030, 5, 2, 3, 31, tzinfo=zona)
        with mock.patch.object(S, "hacer_copia") as hacer:
            S.copias_de_la_noche(noche)
            hacer.assert_not_called()
            self._poner()
            S.copias_de_la_noche(noche.replace(hour=3, minute=0))
            S.copias_de_la_noche(noche.replace(hour=12))   # nunca de día
            hacer.assert_not_called()
            S.copias_de_la_noche(noche)
            hacer.assert_called_once_with("inventario", "dev")
            S._dir_copias("inventario", "dev").mkdir(parents=True)
            (S._dir_copias("inventario", "dev") / "estado.json").write_text('{"fecha": "2030-05-02T03:30:10Z", "ok": false}')
            S.copias_de_la_noche(noche)   # ya se intentó esta noche, aunque fallara
            self.assertEqual(hacer.call_count, 1)
            S.copias_de_la_noche(noche + dt.timedelta(days=1))
            self.assertEqual(hacer.call_count, 2)

    def test_volver_a_registrar_la_app_no_quita_las_copias(self):
        self._poner()
        self.alta(nombre="Otro")
        self.assertEqual(S.registro()["inventario"]["copias"], ["dev"])
        self.assertIn("dev", next(a for a in S.catalogo()["apps"] if a["id"] == "inventario")["copias_estado"])
        S.copias(["quitar", "inventario", "dev"])
        self.assertEqual(S.registro()["inventario"]["copias"], [])

    def test_borra_las_viejas_menos_las_ultimas(self):
        d = S._dir_copias("inventario", "dev")
        d.mkdir(parents=True)
        for i in range(5):
            f = d / f"inventario-dev-2020010{i + 1}-000000.tar.gz.age"
            f.touch()
            os.utime(f, (1, 1))
        S.hacer_copia("inventario", "dev")
        self.assertEqual([f.name[15:23] for f in self._ficheros()[:2]], ["20200104", "20200105"])
        self.assertEqual(len(self._ficheros()), 3)

    ACCESO = {"S3_DIRECCION": "https://cuenta.eu.ejemplo.com", "S3_CUBO": "copias", "S3_REGION": "auto",
              "S3_CLAVE_ID": "AKIDEXAMPLE12345", "S3_CLAVE_SECRETA": "wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY"}

    def test_salen_del_servidor_y_las_que_fallan_se_reintentan(self):
        S.hacer_copia("inventario", "dev")
        self.assertNotIn("fuera", S.leer_copia("inventario", "dev"))
        with mock.patch.object(S, "subir"):
            S.guardar_destino(self.ACCESO)
        self.assertEqual((self.dir / ".copias.env").stat().st_mode & 0o777, 0o600)
        with mock.patch.object(S, "subir", side_effect=S.Error("sin red")):
            S.hacer_copia("inventario", "dev")
        x = S.leer_copia("inventario", "dev")
        self.assertEqual((x["ok"], x["fuera"], x["fuera_error"]), (True, False, "sin red"))
        with mock.patch.object(S, "subir") as subir:
            S._subir_pendientes("inventario", "dev")
            subidas = [c.args[1] for c in subir.call_args_list]
            self.assertEqual(subidas, [f"inventario/dev/{f.name}" for f in self._ficheros()])
            S._subir_pendientes("inventario", "dev")
            self.assertEqual(subir.call_count, len(subidas))

    def test_un_acceso_que_no_funciona_no_se_guarda(self):
        with mock.patch.object(S, "subir", side_effect=S.Error("403 AccessDenied")), self.assertRaises(S.Error):
            S.guardar_destino(self.ACCESO)
        with mock.patch.object(S, "subir") as subir, self.assertRaises(S.Error):
            S.guardar_destino({**self.ACCESO, "S3_DIRECCION": "http://cuenta.ejemplo.com"})
        subir.assert_not_called()
        self.assertFalse((self.dir / ".copias.env").exists())

    def test_firma_s3(self):   # la misma que da botocore
        f = S.firma_s3(self.ACCESO, "cuenta.eu.ejemplo.com", "/copias/inventario/dev/a.tar.gz.age", "ab" * 32, "20300501T033010Z")
        self.assertTrue(f.endswith("Signature=15aba272455dab86a89dc51ffa9ec596e6aca3db1899862e599a74bb238a302b"), f)

    def test_solo_vale_una_clave_publica_de_las_nuevas(self):
        vieja = subprocess.run([self.keygen, "-pq=false"], check=True, capture_output=True, text=True).stdout
        vieja = re.search(r"public key: (\S+)", vieja)[1]
        for mala in ("", "AGE-SECRET-KEY-PQ-1X", vieja):
            S.poner_env(self.dir / "servidor.env", {"COPIAS_CLAVE_PUBLICA": mala})
            with self.assertRaises(S.Error):
                self._poner()

    def test_un_age_que_no_es_el_revisado_no_se_instala(self):
        with mock.patch("urllib.request.urlopen") as abrir, self.assertRaises(S.Error):
            abrir.return_value.__enter__.return_value.read.return_value = b"otra cosa"
            S.instalar_age(self.tmp / "bin")
        self.assertFalse((self.tmp / "bin").exists())


class Catalogo(Base):
    def test_grupos_por_entorno(self):
        self.alta()
        c = S.catalogo()
        dev = {a["ruta"]: a for a in c["entradas"]["dev"]}
        self.assertEqual(dev["linai"]["grupo"], "DEV/Lin-AI")
        self.assertEqual(dev["tareas"]["grupo"], "")
        self.assertEqual(dev["inventario"]["grupo"], "DEV/Inventario")
        self.assertEqual({a["ruta"] for a in c["entradas"]["pro"]}, {"inventario"})
        self.assertEqual({s["ruta"] for s in c["sin_alta"]}, {"tareas", "linai"})

    def test_grupo_de_antes_nunca_es_el_grupo_raiz(self):
        # "# grupo: Lin-AI" sin entorno (o con el de otro) no debe dar paso a /Lin-AI
        for linea in ("# grupo: Lin-AI", "# grupo: /Lin-AI", "# grupo: PRO/Lin-AI"):
            (self.legado / "dev" / "apps" / "linai.conf").write_text(LINAI_CONF.replace("# grupo: DEV/Lin-AI", linea))
            dev = {a["ruta"]: a for a in S.catalogo()["entradas"]["dev"]}
            self.assertEqual(dev["linai"]["grupo"], "DEV/Lin-AI", linea)

    def test_propia_sin_ruta_en_ese_entorno_no_sale(self):
        self.alta(ruta="linai", nombre="Lin-AI", grupo="Lin-AI", entrada="propia",
                  despliegue={"tipo": "workflow", "workflow": "linai.yml"})
        c = S.catalogo()
        self.assertIn("linai", {a["ruta"] for a in c["entradas"]["dev"]})
        self.assertNotIn("linai", {a["ruta"] for a in c["entradas"]["pro"]})


class Peticiones(Base):
    def pedir(self, accion, datos, pid="20260101000000-aaaa"):
        (self.dir / "peticiones" / f"{pid}.json").write_text(json.dumps({"accion": accion, "datos": datos, "quien": "henry"}))
        S.procesar_peticiones()
        return json.loads((self.dir / "estado" / "resultados" / f"{pid}.json").read_text())

    @mock.patch.object(S, "aplicar_entrada")
    @mock.patch.object(S, "kc_entrar")
    @mock.patch.object(S, "asegurar_caminos")
    @mock.patch.object(S, "asegurar_cliente", return_value="secreto")
    def test_registrar_crea_grupos_cliente_y_ruta(self, cli, grupos, _e, aplicar):
        r = self.pedir("registrar", {"repo": "yo/inventario", "manifiesto": {
            "ruta": "inventario", "nombre": "Inventario", "grupo": "Inventario",
            "despliegue": {"tipo": "servidor", "imagen": "ghcr.io/yo/inventario"}}})
        self.assertTrue(r["ok"], r["salida"])
        grupos.assert_called_once_with(["DEV/Inventario", "PRO/Inventario"])
        self.assertEqual([c.args[0] for c in cli.call_args_list], ["inventario-dev", "inventario-pro"])
        self.assertEqual(cli.call_args_list[1].args[2], ["https://pro.ejemplo.com/inventario"])
        self.assertEqual(S.leer_env(self.dir / "secretos" / "inventario-pro.env")["KEYCLOAK_CLIENT_SECRET"], "secreto")
        aplicar.assert_called_with("dev")
        self.assertIn("inventario", S.registro())

    def test_peticion_mala_no_rompe(self):
        r = self.pedir("borrarlo-todo", {})
        self.assertFalse(r["ok"])
        r = self.pedir("registrar", {"manifiesto": {"ruta": "../x"}}, pid="20260101000001-bbbb")
        self.assertFalse(r["ok"])
        self.assertEqual(S.registro(), {})
        self.assertEqual(list((self.dir / "peticiones").glob("*")), [])

    @mock.patch.object(S, "aplicar_entrada")
    @mock.patch.object(S, "kc_entrar")
    @mock.patch.object(S, "asegurar_grupos")
    def test_grupo_de_una_app_sin_alta(self, grupos, _e, _a):
        r = self.pedir("grupo", {"ruta": "tareas", "grupo": "PRO/Tareas"})
        self.assertTrue(r["ok"], r["salida"])
        grupos.assert_called_once_with("Tareas")
        self.assertEqual(S.grupos_sueltos()["tareas"], "Tareas")
        self.assertEqual({a["ruta"]: a["grupo"] for a in S.catalogo()["entradas"]["dev"]}["tareas"], "DEV/Tareas")

    def test_npm_no_deja_el_email_en_el_resultado(self):
        with mock.patch.object(S, "npm_token", side_effect=S.Error("no entra yo@x.com")):
            r = self.pedir("npm", {"email": "yo@x.com", "clave": "c"})
        self.assertFalse(r["ok"])
        self.assertNotIn("yo@x.com", r["salida"])
        self.assertFalse((self.dir / ".npm.env").exists())


class Versiones(Base):
    def test_anterior_no_rebota(self):
        h = self.tmp / "h.log"
        h.write_text("t\tv1\tok\tpanel\nt\tv2\tok\tpanel\nt\tv3\tfallo\tpanel\n")
        self.assertEqual(S.version_anterior(h, "v2"), "v1")
        h.write_text(h.read_text() + "t\tv1\tok\trollback\nt\tv2\trevertida\t-> v1\n")
        self.assertEqual(S.version_anterior(h, "v1"), "")


class Actualizar(Base):
    def test_pruebas_en_verde(self):
        def respuesta(runs):
            m = mock.MagicMock()
            m.__enter__.return_value = m
            m.read.return_value = json.dumps({"check_runs": runs}).encode()
            return m
        casos = [([], "esperando"), ([{"status": "in_progress"}], "esperando"),
                 ([{"status": "completed", "conclusion": "success"}], "ok"),
                 ([{"status": "completed", "conclusion": "failure"}], "mal")]
        for runs, esperado in casos:
            with mock.patch("urllib.request.urlopen", return_value=respuesta(runs)):
                self.assertEqual(S.pruebas_de("yo/servidor", "abc"), esperado)

    def test_no_se_queda_con_un_commit_que_falla(self):
        llamadas = []

        def run(cmd, **_k):
            llamadas.append(cmd)
            if cmd[-1] == "FETCH_HEAD":
                return "nuevo\n"
            if cmd[-1] == "HEAD":
                return "viejo\n"
            return ""
        with mock.patch.object(S, "run", side_effect=run), mock.patch.object(S, "pruebas_de", return_value="mal"):
            self.assertFalse(S.actualizar())
        self.assertIn("nuevo", S._malas())
        self.assertFalse(any("checkout" in c for c in llamadas))


class Principal(Base):
    """Una app principal (SPSIL) con subapps: pasan por DEV y PRO como todas,
    y PRO puede ir a su dominio."""
    def setUp(self):
        super().setUp()
        S.guardar_registro(S.validar_manifiesto({"ruta": "spsil", "nombre": "SPSIL", "grupo": "SPSIL", "principal": True}))
        S.guardar_registro(S.validar_manifiesto({"ruta": "tareas", "nombre": "Tareas", "grupo": "Tareas", "prefijo": "conservar",
                                                 "despliegue": {"workflow": "despliegue.yml"}}, "yo/tareas"), "yo/tareas")

    def sub(self, ruta="tareas", **extra):
        m = {"ruta": ruta, "nombre": f"{ruta} SPSIL", "grupo": ruta.capitalize(), "prefijo": "conservar", "entrada": "propia",
             "dentro": "spsil", "despliegue": {"workflow": "despliegue.yml"}}
        S.guardar_registro(S.validar_manifiesto(m, "yo/tareas-spsil"), "yo/tareas-spsil", **extra)

    def poner_dominio(self, dom="spsil.ejemplo.com", **extra):
        d = json.loads((self.dir / "registro" / "spsil.json").read_text())
        d.update({"dominio": dom, **extra})
        (self.dir / "registro" / "spsil.json").write_text(json.dumps(d))

    def test_subapp_va_dentro_y_no_choca_con_otra_app(self):
        self.sub()
        reg = S.registro()
        self.assertEqual(set(reg), {"spsil", "tareas", "spsil.tareas"})
        dev = S.ficheros_entrada("dev")
        self.assertIn("location /spsil/tareas/ {", dev["apps/spsil.tareas.conf"])
        self.assertIn("set $destino spsil-tareas-dev:8000;", dev["apps/spsil.tareas.conf"])   # no tareas-dev
        self.assertIn("X-Forwarded-Prefix /spsil/tareas;", dev["apps/spsil.tareas.conf"])
        self.assertIn("proxy_set_header X-Principal spsil;", dev["apps/spsil.conf"])
        self.assertIn("location = /spsil/ {", dev["apps/spsil.conf"])

    def test_grupos_iguales_para_todo_el_servidor(self):
        self.sub()
        c = S.catalogo()
        dev = {a["id"]: a for a in c["entradas"]["dev"]}
        self.assertEqual(dev["spsil.tareas"]["grupos"], ["DEV/SPSIL/Tareas"])
        self.assertEqual(dev["spsil"]["grupos"], ["DEV/SPSIL"])
        self.assertEqual(dev["tareas"]["grupos"], ["DEV/Tareas"])
        self.poner_dominio()
        pro = {a["id"]: a for a in S.catalogo()["entradas"]["pro"]}
        self.assertEqual(pro["spsil.tareas"]["grupos"], ["PRO/SPSIL/Tareas"])   # tambien en su dominio

    def test_contenedor_por_alias_de_npm(self):
        def run(cmd, **k):
            if cmd[:2] == ["docker", "ps"]:
                return "keycloak\nspsil-plataforma-portal-1\n"
            return {"keycloak": '{"proxy_default": {"Aliases": ["keycloak"]}}',
                    "spsil-plataforma-portal-1": '{"proxy_default": {"Aliases": ["spsil-portal", "portal"]}}'}[cmd[-1]]
        with mock.patch.object(S, "run", side_effect=run):
            self.assertEqual(S.contenedor_de("spsil-portal"), "spsil-plataforma-portal-1")
            self.assertEqual(S.contenedor_de("keycloak"), "keycloak")
            self.assertEqual(S.contenedor_de("no-existe"), "")

    def test_pro_en_su_dominio(self):
        self.sub()
        self.sub("linai")
        self.poner_dominio(redirigir={"stock": "/paginas/", "ajustes": "/x/", "auth": "https://users.ejemplo.com"})
        (self.dir / "estado" / "estaticos" / "spsil").mkdir(parents=True)
        (self.dir / "estado" / "estaticos" / "spsil" / "spsil-logo.webp").write_bytes(b"x")
        (self.dir / "estado" / "estaticos" / "spsil" / "js").mkdir()
        S.guardar_registro(S.registro()["spsil.tareas"]["manifiesto"], "yo/tareas-spsil", contenedores={"pro": "spsil-tareas"})
        pro, dev = S.ficheros_entrada("pro"), S.ficheros_entrada("dev")
        d = pro["dominio-spsil.conf"]
        self.assertIn("server_name spsil.ejemplo.com;", d)
        self.assertIn("location /tareas/ {", d)
        self.assertIn("set $destino spsil-tareas:8000;", d)   # el que ya habia
        self.assertIn("X-Forwarded-Prefix /tareas;", d)
        self.assertIn("location /linai/ {", d)
        self.assertIn("proxy_pass $panel/portada/;", d)
        self.assertIn("proxy_set_header X-Principal spsil;", d)
        self.assertIn("location = /spsil-logo.webp {", d)
        self.assertIn("rewrite ^/js/(.*)$ /ajustes/estaticos/spsil/js/$1 break;", d)
        self.assertNotIn("location /marca/", d)   # no la tenia
        self.assertIn("location /stock/ { return 301 /paginas/; }", d)
        self.assertNotIn("/x/", d)
        self.assertIn("location /auth { return 301 https://users.ejemplo.com$request_uri; }", d)
        self.assertNotIn("apps/spsil.tareas.conf", pro)   # en PRO ya solo por su dominio
        self.assertIn("https://spsil.ejemplo.com/$1 permanent;", pro["apps/spsil.conf"])
        self.assertIn("location /spsil/tareas/ {", dev["apps/spsil.tareas.conf"])   # DEV sigue igual
        a = next(x for x in S.catalogo()["apps"] if x["id"] == "spsil.tareas")
        self.assertEqual(a["donde"]["pro"], {"host": "spsil.ejemplo.com", "camino": "/tareas/"})
        self.assertEqual(a["donde"]["dev"], {"host": "dev.ejemplo.com", "camino": "/spsil/tareas/"})

    def test_subapp_sin_principal_no_vale(self):
        with self.assertRaises(S.Error):
            S.validar_manifiesto({"ruta": "x1", "dentro": "spsil", "principal": True})
        S.guardar_registro(S.validar_manifiesto({"ruta": "x1", "dentro": "otra"}))
        self.assertNotIn("otra.x1", S.registro())

    @mock.patch.object(S, "aplicar_entrada")
    @mock.patch.object(S, "kc_entrar")
    @mock.patch.object(S, "asegurar_caminos")
    @mock.patch.object(S, "asegurar_cliente", return_value="s")
    def test_registrar_dentro_desde_el_panel(self, _cli, caminos, _e, _a):
        r = self.pedir_ok("registrar", {"repo": "yo/lin", "dentro": "spsil", "contenedor_pro": "spsil-linai",
                                        "grupos_extra": "Lin-AI Editor",
                                        "manifiesto": {"ruta": "linai", "nombre": "Lin-AI", "grupo": "Lin-AI",
                                                       "despliegue": {"workflow": "linai.yml"}}})
        datos = S.registro()["spsil.linai"]
        self.assertEqual(datos["contenedores"], {"pro": "spsil-linai"})
        self.assertEqual(S.contenedor_en(datos, "dev"), "spsil-linai-dev")
        caminos.assert_called_once_with(["DEV/SPSIL/Lin-AI", "DEV/SPSIL/Lin-AI Editor", "PRO/SPSIL/Lin-AI", "PRO/SPSIL/Lin-AI Editor"])
        self.assertTrue(r["ok"])
        self.pedir_ok("registrar", {"dentro": "tareas", "manifiesto": {"ruta": "x1"}}, pid="20260101000002-cccc", ok=False)
        self.pedir_ok("quitar", {"id": "spsil"}, pid="20260101000003-dddd", ok=False)   # tiene subapps

    def pedir_ok(self, accion, datos, pid="20260101000000-aaaa", ok=True):
        (self.dir / "peticiones" / f"{pid}.json").write_text(json.dumps({"accion": accion, "datos": datos, "quien": "henry"}))
        S.procesar_peticiones()
        r = json.loads((self.dir / "estado" / "resultados" / f"{pid}.json").read_text())
        self.assertEqual(r["ok"], ok, r["salida"])
        return r

    def test_dominio_guarda_a_donde_iba_y_quitarlo_vuelve(self):
        self.sub()
        S.poner_env(self.dir / "servidor.env", {"ENTORNOS_GESTIONADOS": "dev pro"})
        npm = []
        with mock.patch.object(S, "npm_apuntar", side_effect=lambda d, h, p: npm.append((d, h, p)) or {"host": "spsil-portal", "puerto": 80}), \
                mock.patch.object(S, "aplicar_entrada"), mock.patch.object(S, "kc_entrar", side_effect=S.Error("sin kc")), \
                mock.patch.object(S, "copiar_estaticos") as copiar, mock.patch.object(S, "_reiniciar_panel"), \
                mock.patch.object(S, "comprobar_dominio", return_value={"partes": {}}), \
                mock.patch("socket.gethostbyname", return_value="1.2.3.4"):
            r = self.pedir_ok("dominio", {"id": "spsil", "dominio": "spsil.ejemplo.com"})
            self.assertEqual(S.registro()["spsil"]["npm_antes"], {"host": "spsil-portal", "puerto": 80})
            copiar.assert_called_once_with("spsil", "spsil-portal")
            self.pedir_ok("dominio", {"id": "spsil.tareas", "dominio": "otra.ejemplo.com"}, pid="20260101000004-eeee", ok=False)
            self.pedir_ok("quitar_dominio", {"id": "spsil"}, pid="20260101000005-ffff")
        self.assertEqual(npm[0], ("spsil.ejemplo.com", "entrada-pro", 80))
        self.assertEqual(npm[-1], ("spsil.ejemplo.com", "spsil-portal", 80))
        self.assertEqual(S.registro()["spsil"]["dominio"], "")
        self.assertIn("LISTO", r["salida"])

    def test_sincronizar_con_keycloak_pone_el_tema_de_su_login(self):
        self.sub()
        self.poner_dominio(tema="spsil")
        S.poner_env(self.dir / "servidor.env", {"KEYCLOAK_ISSUER": "https://kc.ejemplo.com/realms/r"})
        cli = {"clientId": "servidor-spsil", "attributes": {"login_theme": "keycloak"}}
        puestos = []

        def kc(*args, entrada=None):
            if args[:2] == ("get", "clients"):
                return "id1"
            if args[:2] == ("get", "clients/id1"):
                return json.dumps(cli)
            if args[0] == "update":
                puestos.append(json.loads(entrada))
            return "secreto"
        with mock.patch.object(S, "npm_apuntar", return_value={}), mock.patch.object(S, "aplicar_entrada"), \
                mock.patch.object(S, "kc_entrar"), mock.patch.object(S, "kc", side_effect=kc), \
                mock.patch.object(S, "_reiniciar_panel"), mock.patch.object(S, "comprobar_dominio", return_value={"partes": {}}), \
                mock.patch("socket.gethostbyname", return_value="1.2.3.4"):
            S.sincronizar_dominio("spsil")
        self.assertEqual(puestos[0]["attributes"]["login_theme"], "spsil")
        self.assertIn("https://spsil.ejemplo.com/ajustes/*", puestos[-1]["redirectUris"])

    def test_catalogo_lleva_tema_logo_y_rutas_viejas(self):
        self.poner_dominio(tema="spsil", logo="spsil-logo.webp", redirigir={"stock": "/paginas/"})
        a = next(x for x in S.catalogo()["apps"] if x["id"] == "spsil")
        self.assertEqual((a["tema"], a["logo"], a["redirigir"]), ("spsil", "spsil-logo.webp", {"stock": "/paginas/"}))

    def test_los_colores_de_su_marca(self):
        def guardado():
            return next((x["color"], x["color_cabecera"]) for x in S.catalogo()["apps"] if x["id"] == "spsil")
        self.poner_dominio()
        with mock.patch.object(S, "aplicar_todo"), mock.patch.object(S, "sincronizar_dominio"):
            S._acc_principal_ajustes({"id": "spsil", "color": "#F7C600", "color_cabecera": "#1a1a1a"})
            self.assertEqual(guardado(), ("#F7C600", "#1a1a1a"))
            S._acc_principal_ajustes({"id": "spsil"})   # sin mandarlos, se quedan
            self.assertEqual(guardado(), ("#F7C600", "#1a1a1a"))
            with self.assertRaises(S.Error):
                S._acc_principal_ajustes({"id": "spsil", "color": "red;}"})
            S._acc_principal_ajustes({"id": "spsil", "color": "", "color_cabecera": ""})
            self.assertEqual(guardado(), ("", ""))

    def test_ocultar_solo_la_quita_de_la_portada(self):
        def ocultas():
            cat = S.catalogo()
            return [e for e in S.ENTORNOS if next(x for x in cat["entradas"][e] if x["id"] == "spsil.tareas")["oculta"]]
        self.sub()
        antes = S.catalogo()["entradas"]["pro"]
        with mock.patch.object(S, "aplicar_todo"):
            S._acc_ocultar({"id": "spsil.tareas", "ocultas": ["pro"]})
            self.assertEqual(ocultas(), ["pro"])
            for a, b in zip(antes, S.catalogo()["entradas"]["pro"]):   # lo demás, igual
                self.assertEqual({**a, "oculta": 0}, {**b, "oculta": 0})
            m = S.registro()["spsil.tareas"]["manifiesto"]
            S.guardar_registro(m, "yo/x")   # al releer su manifiesto se conserva
            self.assertEqual(ocultas(), ["pro"])
            S._acc_ocultar({"id": "spsil.tareas", "ocultas": []})
            self.assertEqual(ocultas(), [])
            for malo in ({"id": "spsil.tareas", "ocultas": ["otro"]}, {"id": "spsil", "ocultas": ["pro"]}, {"id": "nada", "ocultas": []}):
                with self.assertRaises(S.Error):
                    S._acc_ocultar(malo)

    def test_sin_ninguna_version_no_sale_en_la_portada(self):
        m = S.validar_manifiesto({"nombre": "Nueva", "ruta": "nueva", "puerto": 8000, "dentro": "spsil",
                                  "despliegue": {"tipo": "servidor", "imagen": "ghcr.io/yo/nueva"}}, "yo/nueva")
        S.guardar_registro(m, "yo/nueva")
        d = S._dir_app("spsil.nueva", "dev")
        d.mkdir(parents=True, exist_ok=True)
        (d / ".env").write_text("VERSION=sha-1234567\n")
        cat = S.catalogo()["entradas"]
        self.assertEqual([next(x for x in cat[e] if x["id"] == "spsil.nueva")["oculta"] for e in ("dev", "pro")], [False, True])

    def test_cloudflare_crea_el_registro_y_no_pisa_otro(self):
        llamadas = []

        def cf(metodo, ruta, datos=None, token=""):
            llamadas.append((metodo, ruta))
            if ruta.startswith("/zones?name=ejemplo.com"):
                return [{"id": "z1"}]
            if ruta.startswith("/zones?"):
                return []
            if "dns_records?name=nuevo" in ruta:
                return []
            if "dns_records?name=viejo" in ruta:
                return [{"type": "A", "content": "9.9.9.9"}]
            return {}
        with mock.patch.object(S, "_cf", side_effect=cf):
            S.cloudflare_registro("nuevo.ejemplo.com", "1.2.3.4")
            S.cloudflare_registro("viejo.ejemplo.com", "1.2.3.4")
        posts = [x for x in llamadas if x[0] == "POST"]
        self.assertEqual(posts, [("POST", "/zones/z1/dns_records")])


if __name__ == "__main__":
    unittest.main()


class ComprobarDominio(unittest.TestCase):
    """«Responde» mira el panel en el dominio de una app principal y la página
    de versión de la app en el de una app suelta (ahí todo va a la app)."""

    def _mirada(self, manifiesto):
        pedidas = []

        class Resp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def abrir(req, timeout=0):
            pedidas.append(req.full_url)
            return Resp()

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(S, "DIR", Path(d)), mock.patch.object(S, "cfg", return_value={}), \
                mock.patch.object(S, "ip_servidor", return_value=""), \
                mock.patch.object(S, "registro", return_value={"x": {"dominio": "x.ejemplo.com", "manifiesto": manifiesto}}), \
                mock.patch.object(S.socket, "gethostbyname", return_value="1.2.3.4"), \
                mock.patch.object(S, "npm_host", return_value={"forward_host": "entrada-pro", "certificate_id": 1}), \
                mock.patch.object(S.urllib.request, "urlopen", abrir):
            estado = S.comprobar_dominio("x")
        return pedidas, estado

    def test_app_suelta_mira_su_version(self):
        pedidas, estado = self._mirada({"ruta": "soporte", "version": "version/"})
        self.assertEqual(pedidas, ["https://x.ejemplo.com/version/"])
        self.assertTrue(estado["ok"])

    def test_app_principal_mira_el_panel(self):
        pedidas, _ = self._mirada({"ruta": "spsil", "principal": True, "version": "version/"})
        self.assertEqual(pedidas, ["https://x.ejemplo.com/ajustes/salud"])


class TemaLogin(unittest.TestCase):
    """El login con la plantilla común: lo llevan la portada y las apps sueltas, no SPSIL."""

    def test_clientes_con_tema_deja_fuera_principales_y_subapps(self):
        reg = {
            "sindri": {"manifiesto": {"ruta": "sindri", "keycloak": {"cliente": "{ruta}-{entorno}"}}},
            "spsil": {"manifiesto": {"ruta": "spsil", "principal": True, "keycloak": {"cliente": "{ruta}-{entorno}"}}},
            "spsil.tareas": {"manifiesto": {"ruta": "tareas", "dentro": "spsil", "keycloak": {"cliente": "spsil-{ruta}-{entorno}"}}},
            "web": {"manifiesto": {"ruta": "web", "keycloak": {}}},
        }
        self.assertEqual(S.clientes_con_tema({"KEYCLOAK_CLIENTE": "servidor"}, reg),
                         ["servidor", "sindri-dev", "sindri-pro"])

    def _kc(self, tema):
        cli = {"clientId": "sindri-dev", "attributes": {"login_theme": tema} if tema is not None else {}}
        puestos = []

        def kc(*args, entrada=None):
            if args[:2] == ("get", "clients"):
                return "id1"
            if args[:2] == ("get", "clients/id1"):
                return json.dumps(cli)
            if args[0] == "update":
                puestos.append(json.loads(entrada))
            return ""
        return kc, puestos

    def test_pone_el_tema_si_tiene_el_de_serie(self):
        for tema in ("keycloak", "", None):
            kc, puestos = self._kc(tema)
            with mock.patch.object(S, "kc", side_effect=kc), mock.patch.object(S, "log"):
                self.assertTrue(S.poner_tema_si_de_serie("r", "sindri-dev", "arcedatalab"))
            self.assertEqual(puestos[0]["attributes"]["login_theme"], "arcedatalab")

    def test_no_pisa_un_tema_elegido(self):
        kc, puestos = self._kc("spsil")
        with mock.patch.object(S, "kc", side_effect=kc):
            self.assertFalse(S.poner_tema_si_de_serie("r", "sindri-dev", "arcedatalab"))
        self.assertEqual(puestos, [])

    def test_el_tema_del_repo_hereda_de_keycloak(self):
        props = (RAIZ / "keycloak" / "temas" / S.TEMA_LOGIN / "login" / "theme.properties").read_text()
        self.assertIn("parent=keycloak", props)
        self.assertIn("css/login.css", props)


class LoginYMovil(Base):
    """Login propio de cada app (tema generado) y cliente público para su APK."""

    def test_manifiesto_con_login_y_movil(self):
        m = S.validar_manifiesto({"ruta": "citas", "nombre": "Brokkr Citas",
                                  "despliegue": {"tipo": "servidor", "imagen": "ghcr.io/a/citas"},
                                  "login": {"lema": "Tus citas, con o sin red.", "color": "#0F766E", "logo": "/img/logo.svg"},
                                  "movil": {"esquema": "BrokkrCitas"}})
        self.assertEqual(m["login"], {"titulo": "Brokkr Citas", "lema": "Tus citas, con o sin red.",
                                      "color": "#0F766E", "logo": "img/logo.svg"})
        self.assertEqual(m["movil"], {"esquema": "brokkrcitas"})
        sin = S.validar_manifiesto({"ruta": "app"})
        self.assertNotIn("login", sin)
        self.assertNotIn("movil", sin)

    def test_rechaza_login_o_movil_que_no_cuadran(self):
        base = {"ruta": "app", "despliegue": {"tipo": "servidor", "imagen": "ghcr.io/a/b"}}
        malos = [{"login": {"titulo": 'x"; }'}}, {"login": {"color": "red"}}, {"login": {"logo": "../x.svg"}},
                 {"login": {"lema": "a\"b"}}, {"login": "si"}, {"movil": {"esquema": "x"}},
                 {"movil": {"esquema": "a b"}}, {"movil": {}  or {"esquema": ""}}]
        for extra in malos:
            with self.assertRaises(S.Error, msg=extra):
                S.validar_manifiesto({**base, **extra})
        with self.assertRaises(S.Error):   # sin cliente de Keycloak no hay login propio
            S.validar_manifiesto({"ruta": "app", "despliegue": {"workflow": "a.yml"}, "login": {"color": "#000000"}}, "a/b")

    def test_tema_generado_hereda_de_la_plantilla_comun(self):
        f = S.ficheros_tema_app({"titulo": "Brokkr Citas", "lema": "Hola", "color": "#336699"},
                                "https://dev.ejemplo.com/citas/img/logo.svg")
        self.assertIn(f"parent={S.TEMA_LOGIN}", f["login/theme.properties"])
        self.assertIn("css/app.css", f["login/theme.properties"])
        css = f["login/resources/css/app.css"]
        self.assertIn('content: "Brokkr Citas"', css)
        self.assertIn("--primario: #336699", css)
        self.assertIn("--primario-2: #27", css)
        self.assertIn('url("https://dev.ejemplo.com/citas/img/logo.svg")', css)
        self.assertIn('content: "Hola"', css)
        self.assertEqual(S.nombre_tema_app("spsil.tareas", "dev"), "app-spsil-tareas-dev")

    def _kc_vacio(self):
        creados, actualizados = [], []

        def kc(*args, entrada=None):
            if args[:2] == ("get", "clients"):
                return ""
            if args[0] == "create":
                creados.append(json.loads(entrada))
            if args[0] == "update":
                actualizados.append(json.loads(entrada))
            return ""
        return kc, creados, actualizados

    def test_cliente_movil_publico_con_pkce(self):
        kc, creados, _ = self._kc_vacio()
        with mock.patch.object(S, "kc", side_effect=kc), mock.patch.object(S, "log"):
            S.asegurar_cliente_movil("citas-dev-movil", "Citas", "brokkrcitas-dev", "app-citas-dev", ("brokkrcitas",))
        c = creados[0]
        self.assertTrue(c["publicClient"])
        self.assertFalse(c["directAccessGrantsEnabled"])
        self.assertEqual(c["redirectUris"], ["brokkrcitas-dev://*", "brokkrcitas://*"])
        self.assertEqual(c["attributes"]["pkce.code.challenge.method"], "S256")
        self.assertEqual(c["attributes"]["login_theme"], "app-citas-dev")
        self.assertIn("offline_access", c["optionalClientScopes"])

    def test_cliente_movil_existente_recibe_sus_alcances(self):
        llamadas = []

        def kc(*args, entrada=None):
            if args[:2] == ("get", "clients"):
                return "id\nabc"
            if args[:2] == ("get", "client-scopes"):
                return json.dumps([{"id": "p1", "name": "profile"}, {"id": "e1", "name": "email"},
                                   {"id": "o1", "name": "offline_access"}, {"id": "r1", "name": "roles"}])
            if args[:2] == ("get", "clients/abc/default-client-scopes"):
                return json.dumps([{"id": "r1", "name": "roles"}])
            if args[:2] == ("get", "clients/abc/optional-client-scopes"):
                return "[]"
            if args[:2] == ("get", "clients/abc"):
                return json.dumps({"redirectUris": ["brokkrcitas-dev://*"],
                                   "attributes": {"pkce.code.challenge.method": "S256"}})
            llamadas.append(args)
            return ""
        with mock.patch.object(S, "kc", side_effect=kc), mock.patch.object(S, "_cliente_id", return_value="abc"), \
                mock.patch.object(S, "log"):
            S.asegurar_cliente_movil("citas-dev-movil", "Citas", "brokkrcitas-dev")
        rutas = [a[1] for a in llamadas if a[0] == "update"]
        self.assertIn("clients/abc/default-client-scopes/p1", rutas)
        self.assertIn("clients/abc/default-client-scopes/e1", rutas)
        self.assertIn("clients/abc/optional-client-scopes/o1", rutas)
        self.assertNotIn("clients/abc/default-client-scopes/r1", rutas)

    def test_login_y_movil_de_una_app(self):
        self.alta(ruta="citas", nombre="Citas", login={"color": "#0F766E", "logo": "img/logo.svg"},
                  movil={"esquema": "brokkrcitas"})
        copiados, temas, moviles = [], [], []
        with mock.patch.object(S, "copiar_tema", side_effect=lambda n, f: copiados.append((n, f))), \
                mock.patch.object(S, "poner_tema_cliente", side_effect=lambda r, c, t: temas.append((c, t))), \
                mock.patch.object(S, "asegurar_cliente_movil", side_effect=lambda c, n, e, t, o=(): moviles.append((c, e, t, o))):
            S.login_y_movil_de("citas")
        self.assertEqual([n for n, _ in copiados], ["app-citas-dev", "app-citas-pro"])
        self.assertIn("https://dev.ejemplo.com/citas/img/logo.svg", copiados[0][1]["login/resources/css/app.css"])
        self.assertEqual(temas, [("citas-dev", "app-citas-dev"), ("citas-pro", "app-citas-pro")])
        # El de DEV acepta también la vuelta de la APK de PRO (quien administra entra en DEV con ella).
        self.assertEqual(moviles, [("citas-dev-movil", "brokkrcitas-dev", "app-citas-dev", ("brokkrcitas",)),
                                   ("citas-pro-movil", "brokkrcitas", "app-citas-pro", ())])

    def test_sin_login_ni_movil_no_toca_keycloak(self):
        self.alta()
        with mock.patch.object(S, "copiar_tema") as ct, mock.patch.object(S, "asegurar_cliente_movil") as cm:
            S.login_y_movil_de("inventario")
        ct.assert_not_called()
        cm.assert_not_called()


class KcEntrar(unittest.TestCase):
    """kcadm entra con la cuenta de servicio si está configurada (el usuario admin puede tener 2FA)."""

    def _llamadas(self, conf):
        llamadas = []

        def run(cmd, entrada=None, ok=(0,), timeout=600):
            llamadas.append((cmd, entrada))
            return ""
        with mock.patch.object(S, "cfg", return_value={"KEYCLOAK_CONTENEDOR": "keycloak", **conf}), \
                mock.patch.object(S, "run", side_effect=run):
            S.kc_entrar()
        return llamadas

    def test_con_cuenta_de_servicio_el_secret_va_por_la_entrada(self):
        [(cmd, entrada)] = self._llamadas({"KEYCLOAK_ADMIN_CLIENTE": "servidor-admin", "KEYCLOAK_ADMIN_SECRETO": "s3cr3t"})
        self.assertIn("--client servidor-admin", cmd[-1])
        self.assertNotIn("s3cr3t", " ".join(cmd))
        self.assertEqual(entrada, "s3cr3t\n")

    def test_sin_cuenta_de_servicio_usa_el_admin_del_contenedor(self):
        [(cmd, entrada)] = self._llamadas({})
        self.assertIn("KC_BOOTSTRAP_ADMIN_USERNAME", cmd[-1])
        self.assertIsNone(entrada)


class KcSesionCaducada(unittest.TestCase):
    """Con la cuenta de servicio la sesión de kcadm caduca en 1 min: kc entra otra vez y repite."""

    def _kc(self, fallos):
        llamadas = []

        def run(cmd, entrada=None, ok=(0,), timeout=600):
            llamadas.append(cmd)
            if fallos:
                raise fallos.pop(0)
            return "ok"
        with mock.patch.object(S, "cfg", return_value={"KEYCLOAK_CONTENEDOR": "keycloak"}), \
                mock.patch.object(S, "run", side_effect=run), mock.patch.object(S, "kc_entrar") as entrar:
            return S.kc("get", "groups"), llamadas, entrar

    def test_si_caduca_entra_otra_vez_y_repite(self):
        salida, llamadas, entrar = self._kc([S.Error("falló: docker exec...\nSession has expired. Login again")])
        self.assertEqual(salida, "ok")
        self.assertEqual(len(llamadas), 2)
        entrar.assert_called_once()

    def test_otro_error_no_se_repite(self):
        with self.assertRaises(S.Error):
            self._kc([S.Error("falló: docker exec...\nResource not found")])

    def test_solo_repite_una_vez(self):
        caducada = S.Error("Session has expired")
        with self.assertRaises(S.Error):
            self._kc([caducada, caducada])


class Sesiones(Base):
    @mock.patch.object(S, "kc_entrar")
    def test_pone_remember_me_en_el_realm(self, _kc):
        with mock.patch.object(S, "kc") as kc, mock.patch.object(S, "log"):
            S._acc_sesiones({"dias": "30"})
        args = kc.call_args[0]
        self.assertEqual(args[:2], ("update", "realms/general"))
        self.assertIn("ssoSessionIdleTimeoutRememberMe=2592000", args)
        self.assertIn("ssoSessionMaxLifespanRememberMe=2592000", args)
        self.assertIn("rememberMe=true", args)

    def test_dias_fuera_de_rango(self):
        for d in ("0", "91", "x", "", "30; rm"):
            with self.assertRaises(S.Error):
                S._acc_sesiones({"dias": d})


class SoloIt(Base):
    HOST = {"id": 15, "domain_names": ["n8n.ejemplo.com"], "advanced_config": "proxy_buffer_size 128k;",
            "locations": [{"path": "/media/", "forward_host": "n8n-media", "forward_port": 80, "advanced_config": ""}]}

    def npm_falso(self, respuesta=None):
        self.puestos = []
        host = json.loads(json.dumps(self.HOST))

        def falso(metodo, ruta, datos=None, token=""):
            if metodo == "GET":
                return [host]
            self.puestos.append(datos)
            host.update(datos)
            return respuesta if respuesta is not None and len(self.puestos) == 1 else {}
        return mock.patch.object(S, "_npm", side_effect=falso)

    def test_la_config_abre_solo_las_rutas_pedidas(self):
        conf = S.conf_solo_it(["webhook", "api/v1", "media"], ("media",))
        self.assertIn("auth_request /_solo_it;", conf)
        self.assertIn("location ~ ^/(webhook|api/v1)(/|$) {", conf)   # media va en su ubicación
        self.assertIn("proxy_pass $solo_it_panel/ajustes/solo-it/comprobar;", conf)
        self.assertIn("location ~ ^/ajustes/(entrar|entrar/vuelta|salir)$ {", conf)
        self.assertNotIn("location /ajustes/ ", conf)   # el resto de Ajustes no se sirve en ese host
        self.assertEqual(S.quitar_solo_it("a;\n" + conf + "\nb;"), "a;\nb;")

    @mock.patch.object(S, "kc_entrar")
    @mock.patch.object(S, "_cliente_id", return_value="cid")
    @mock.patch.object(S, "anadir_url_cliente")
    def test_poner_y_quitar(self, url, _cid, _kc):
        with self.npm_falso(), mock.patch.object(S, "npm_token", return_value="t"), mock.patch.object(S, "log"):
            S._acc_solo_it({"dominio": "n8n.ejemplo.com", "abiertas": "webhook, /api/v1/ media", "activo": "si"})
            url.assert_called_once_with("general", "cid", "https://n8n.ejemplo.com/ajustes")
            self.assertEqual(S.solo_it_lista(), {"n8n.ejemplo.com": ["api/v1", "media", "webhook"]})
            self.assertEqual(S.catalogo()["solo_it"], {"n8n.ejemplo.com": ["api/v1", "media", "webhook"]})
            puesto = self.puestos[-1]
            self.assertTrue(puesto["advanced_config"].startswith("proxy_buffer_size 128k;\n" + S.SOLO_IT_INICIO))
            self.assertIn("^/(api/v1|webhook)(/|$)", puesto["advanced_config"])
            self.assertEqual(puesto["locations"][0]["advanced_config"], S.SOLO_IT_OFF)
            self.assertEqual(puesto["locations"][0]["forward_host"], "n8n-media")
            S._acc_solo_it({"dominio": "n8n.ejemplo.com", "activo": "no"})
        self.assertEqual(self.puestos[-1]["advanced_config"], "proxy_buffer_size 128k;")
        self.assertEqual(self.puestos[-1]["locations"][0]["advanced_config"], "")
        self.assertEqual(S.solo_it_lista(), {})

    @mock.patch.object(S, "kc_entrar")
    @mock.patch.object(S, "_cliente_id", return_value="cid")
    @mock.patch.object(S, "anadir_url_cliente")
    def test_si_npm_no_la_acepta_vuelve_atras(self, *_):
        with self.npm_falso({"meta": {"nginx_online": False, "nginx_err": "unknown directive"}}), \
                mock.patch.object(S, "npm_token", return_value="t"), mock.patch.object(S, "log"):
            with self.assertRaises(S.Error):
                S._acc_solo_it({"dominio": "n8n.ejemplo.com", "abiertas": "webhook", "activo": "si"})
        self.assertEqual(self.puestos[-1]["advanced_config"], "proxy_buffer_size 128k;")

    def test_well_known_se_puede_abrir(self):
        self.assertIn("^/(\\.well-known|webhook)(/|$)", S.conf_solo_it([".well-known", "webhook"]))
        for malo in ("..", ".otra", "a.b", "./x"):
            self.assertIsNone(S.RUTA_ABIERTA.match(malo))

    def test_solo_hosts_internos_y_rutas_validas(self):
        for malo in ({"dominio": "web.otro.com"}, {"dominio": "pro.ejemplo.com"},
                     {"dominio": "n8n.ejemplo.com", "abiertas": "webhook;deny"},
                     {"dominio": "n8n.ejemplo.com", "abiertas": "ajustes"},
                     {"dominio": "n8n.ejemplo.com", "abiertas": "a b) { }"}):
            with self.assertRaises(S.Error):
                S._acc_solo_it({"activo": "si", **malo})


def _app_que_responde(version="sha-abc1234", salud=True, cabeceras=True, portada=b"<script src='./a.js'>"):
    """pedir() de una app de mentira para comprobar_estandar."""
    seg = {"x-content-type-options": "nosniff", "x-frame-options": "DENY"} if cabeceras else {}

    def pedir(cam):
        if cam == "version/":
            return 200, {**seg, "content-type": "application/json"}, json.dumps({"version": version}).encode()
        if cam == "api/health":
            return 200, {"content-type": "application/json"}, json.dumps({"ok": salud, "base_de_datos": "ok"}).encode()
        if cam == "":
            return 200, {"content-type": "text/html"}, portada
        return 404, {}, b""
    return pedir


class Estandar(Base):
    def test_una_app_que_cumple(self):
        res = S.comprobar_estandar(_app_que_responde(), "version/", "sha-abc1234")
        self.assertEqual(S.incumple(res), [])
        self.assertEqual([r["clave"] for r in res], ["version", "cabeceras", "salud", "prefijo"])

    def test_lo_que_incumple_se_nombra(self):
        res = S.comprobar_estandar(_app_que_responde(version="sha-otra", salud=False, cabeceras=False,
                                                     portada=b'<link href="/static/a.css">'), "version/", "sha-abc1234")
        self.assertEqual(S.incumple(res), ["version", "cabeceras", "salud", "prefijo"])

    def test_sin_salud_ni_json(self):
        def pedir(cam):
            return (200, {}, b"no es json") if cam == "version/" else (404, {}, b"")
        self.assertEqual(S.incumple(S.comprobar_estandar(pedir)), ["version", "cabeceras", "salud", "prefijo"])

    def test_la_portada_puede_pedir_login_y_enlaces_externos_valen(self):
        res = S.comprobar_estandar(_app_que_responde(portada=b'<a href="//cdn.ejemplo.com/x">'))
        self.assertEqual(S.incumple(res), [])

    def test_si_no_se_puede_preguntar_no_cuenta_como_incumplir(self):
        res = S.comprobar_estandar(lambda cam: (0, {}, b""))
        self.assertEqual(S.incumple(res), [])
        self.assertTrue(all(r["ok"] is None for r in res))

    def test_modo_del_manifiesto(self):
        self.assertNotIn("estandar", S.validar_manifiesto({"ruta": "x1", "nombre": "X", "grupo": "X"}))
        m = S.validar_manifiesto({"ruta": "x1", "nombre": "X", "grupo": "X", "estandar": "bloqueo"})
        self.assertEqual(S.modo_estandar(m), "bloqueo")
        with self.assertRaises(S.Error):
            S.validar_manifiesto({"ruta": "x1", "nombre": "X", "grupo": "X", "estandar": "a veces"})

    def test_el_servidor_puede_exigirlo_a_todas(self):
        with open(self.dir / "servidor.env", "a") as f:
            f.write("ESTANDAR=bloqueo\n")
        self.assertEqual(S.modo_estandar({"ruta": "x1"}), "bloqueo")

    def _desplegar(self, pedir, version="sha-abc1234"):
        ok = mock.Mock(returncode=0)
        (self.dir / "secretos").mkdir(exist_ok=True)
        S.poner_env(self.dir / "secretos" / "inventario-pro.env", {"KEYCLOAK_CLIENT_SECRET": "s"})
        with mock.patch.object(S, "log"), mock.patch.object(S.subprocess, "run", return_value=ok), \
                mock.patch.object(S, "_dca") as dca, mock.patch.object(S, "app_responde", return_value=True), \
                mock.patch.object(S, "_compose_app"), mock.patch.object(S, "_pedir_en_entrada", return_value=pedir):
            S.desplegar_app("inventario", "pro", version)
        return dca

    def test_una_subapp_se_arranca_en_su_carpeta_y_no_en_la_de_otra(self):
        # una suelta y una subapp con la misma ruta: cada una, su compose
        self.alta()
        S.guardar_registro(S.validar_manifiesto({"ruta": "cliente", "nombre": "Cliente", "grupo": "Cliente", "principal": True}))
        self.alta(dentro="cliente")
        (self.dir / "secretos").mkdir(exist_ok=True)
        S.poner_env(self.dir / "secretos" / "cliente-inventario-dev.env", {"KEYCLOAK_CLIENT_SECRET": "s"})
        with mock.patch.object(S, "log"), mock.patch.object(S.subprocess, "run", return_value=mock.Mock(returncode=0)), \
                mock.patch.object(S, "_dca") as dca, mock.patch.object(S, "app_responde", return_value=True), \
                mock.patch.object(S, "_pedir_en_entrada", return_value=_app_que_responde()):
            S.desplegar_app("cliente.inventario", "dev", "sha-abc1234")
        self.assertEqual(dca.call_args.args[:2], ("cliente.inventario", "dev"))
        self.assertTrue((self.dir / "apps" / "cliente.inventario" / "dev" / "docker-compose.yml").exists())
        self.assertFalse((self.dir / "apps" / "inventario").exists())

    def test_en_modo_aviso_despliega_y_lo_apunta(self):
        self.alta()
        self._desplegar(_app_que_responde(cabeceras=False))
        est = S.leer_estandar("inventario", "pro")
        self.assertEqual((est["cumple"], est["modo"]), (False, "aviso"))
        self.assertIn("ok", (self.dir / "apps" / "inventario" / "pro" / "historial.log").read_text())
        self.assertEqual(S.catalogo()["apps"][0]["estandar_estado"]["pro"]["cumple"], False)

    def test_en_modo_bloqueo_vuelve_a_la_version_de_antes(self):
        self.alta(estandar="bloqueo")
        self._desplegar(_app_que_responde(version="sha-1111111"), "sha-1111111")
        with self.assertRaises(S.Error) as e:
            self._desplegar(_app_que_responde(version="sha-2222222", salud=False), "sha-2222222")
        self.assertIn("no cumple el estándar (salud)", str(e.exception))
        self.assertIn("sha-1111111", str(e.exception))
        env = S.leer_env(self.dir / "apps" / "inventario" / "pro" / ".env")
        self.assertEqual(env["VERSION"], "sha-1111111")
