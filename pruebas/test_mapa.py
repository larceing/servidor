# -*- coding: utf-8 -*-
"""Pruebas del mapa (mapa.py), con Docker, los dominios y la red simulados."""
import json
import os
import sys
import unittest
from unittest import mock

import mapa as M
from test_servidor import Base, S

MB = 1048576


def cont(nombre, imagen="ghcr.io/yo/x:sha-abc1234", redes=None, env=(), salud="healthy", estado="running", politica="unless-stopped", puerto=None):
    return {"Id": "id-" + nombre, "Name": "/" + nombre, "RestartCount": 0, "Image": "img", "Mounts": [{"Type": "volume", "Source": f"/x/volumes/{nombre}_datos/_data"}],
            "Config": {"Image": imagen, "Env": list(env), "ExposedPorts": {f"{puerto}/tcp": {}} if puerto else None},
            "State": {"Status": estado, "StartedAt": "2026-01-02T03:04:05Z", **({"Health": {"Status": salud}} if salud else {})},
            "HostConfig": {"Memory": 256 * MB, "RestartPolicy": {"Name": politica}},
            "NetworkSettings": {"Networks": {r: {"Aliases": a, "IPAddress": "172.18.0.9"} for r, a in (redes or {"proxy_default": []}).items()}}}


CONTS = [
    cont("proxy-npm-1", "jc21/nginx-proxy-manager:latest", salud="", puerto=81),
    cont("entrada-dev", "nginx:1.27-alpine", salud="", puerto=80),
    cont("servidor-panel", "servidor-panel:abc1234"),
    cont("keycloak", "quay.io/keycloak/keycloak:26.0", {"proxy_default": [], "kc": []}, ["KC_DB_URL=jdbc:postgresql://kc-db:5432/k", "KC_DB_PASSWORD=supersecreta"], salud=""),
    cont("kc-db-1", "postgres:16-alpine", {"kc": ["kc-db"]}),
    cont("inventario-dev-app-1", redes={"proxy_default": ["inventario-dev", "app"]},
         env=["APP_CLAVE=nosale", "CORREO_URL=http://usuario:clave123@correo-1:8000/x",
              "WEB=https://de-la-imagen.org/x", "PAGOS=https://u:clave123@api.pagos.com/v1", "RESEND_API_KEY=clave123"]),
    cont("correo-1", redes={"proxy_default": ["correo", "app"]}),
    cont("tarea-hecha", estado="exited", politica="no"),
    cont("viejo-1", estado="exited"),
]
HOSTS = [{"enabled": 1, "domain_names": ["dev.ejemplo.com"], "forward_host": "entrada-dev", "forward_port": 80},
         {"enabled": 1, "domain_names": ["roto.ejemplo.com"], "forward_host": "app", "forward_port": 3000},
         {"enabled": 0, "domain_names": ["apagado.ejemplo.com"], "forward_host": "x", "forward_port": 80}]
MAQUINA = {"mem": 100, "tope": 1000, "swap": 0, "swap_tope": 100, "disco": 40, "disco_gb": (4, 10), "dias": 3, "carga": 1.5, "nucleos": 4, "reiniciar": False}


class Montar(Base):
    def montar(self, conts=CONTS, web=None, latido=False):
        self.alta(keycloak={"cliente": "{ruta}-{entorno}"})
        (S._dir_app("inventario", "dev")).mkdir(parents=True, exist_ok=True)
        (S._dir_app("inventario", "dev") / ".env").write_text("VERSION=sha-abc1234\n")

        def run(cmd, **_):
            if cmd[1] == "image":
                return json.dumps([{"Id": "img", "Config": {"Env": ["WEB=https://de-la-imagen.org/x"]}}])
            return " ".join(c["Id"] for c in conts) if cmd[1] == "ps" else json.dumps(conts)
        with mock.patch.object(S, "run", run), mock.patch.object(S, "npm_token", return_value="t"), mock.patch.object(S, "_npm", return_value=HOSTS), \
                mock.patch.object(S, "ip_servidor", return_value="1.2.3.4"), mock.patch.object(M.socket, "gethostbyname", return_value="1.2.3.4"), \
                mock.patch.object(M, "mirar_web", return_value=web or {"codigo": 200, "ms": 5, "caduca": 60}), \
                mock.patch.object(M, "puerto_abierto", return_value=True), mock.patch.object(M, "memoria", return_value=50), \
                mock.patch.object(M, "maquina", return_value=MAQUINA), mock.patch.object(M, "TEMPORIZADORES", "/no/existe"):
            m = M.Mapa(S)
            d = m.latido() if latido else m.montar()
        return d, {p["id"]: p for p in d["piezas"]}, {(x["de"], x["a"]): x for x in d["conexiones"]}

    def test_lo_apagado_a_proposito_no_es_un_fallo_ni_se_visita(self):
        vieja = {"enabled": 1, "domain_names": ["vieja.ejemplo.com"], "forward_host": "viejo-1", "forward_port": 80}
        env = S.DIR / "servidor.env"
        antes = env.read_text()
        with mock.patch.object(sys.modules[__name__], "HOSTS", [*HOSTS, vieja]):
            self.assertEqual(self.montar(web={"error": "502"})[1]["d:vieja.ejemplo.com"]["s"], "caida")
            env.write_text(antes + "\nMAPA_APAGADAS=viejo-1, correo-1, tarea-hecha\n")
            p = self.montar(web={"error": "502"})[1]
        self.assertEqual([p[k]["s"] for k in ("c:viejo-1", "d:vieja.ejemplo.com", "d:dev.ejemplo.com")], ["apagada", "apagada", "caida"])
        self.assertEqual(p["c:tarea-hecha"]["s"], "apagada")   # aunque no tenga que arrancar sola (reinicio «no»)
        self.assertEqual(p["c:correo-1"]["s"], "viva")    # está en la lista, pero en marcha: se vigila

    def test_los_ficheros_no_los_lee_cualquiera(self):
        self.montar(latido=True)
        for f, modo in (("mapa.json", 0o640), ("mapa_historia.json", 0o600)):
            self.assertEqual((S.DIR / "estado" / f).stat().st_mode & 0o777, modo, f)

    def test_piezas_y_estados(self):
        d, p, _ = self.montar()
        self.assertEqual((p["a:inventario@dev"]["planta"], p["a:inventario@dev"]["s"], p["a:inventario@dev"]["version"]), ("dev", "viva", "abc1234"))
        self.assertIn("docker", p["a:inventario@dev"]["tipos"])
        self.assertEqual(p["c:kc-db-1"]["planta"], "bd")
        self.assertEqual(p["d:dev.ejemplo.com"]["s"], "viva")
        self.assertNotIn("c:tarea-hecha", p)              # terminó y no tenía que seguir
        self.assertEqual(p["c:viejo-1"]["s"], "aviso")    # debería estar en marcha
        self.assertNotIn("d:apagado.ejemplo.com", p)
        self.assertEqual(len(p), len(d["piezas"]))        # ningún id repetido

    def test_un_dominio_que_apunta_a_un_nombre_compartido_es_un_fallo_aunque_conteste(self):
        p = self.montar()[1]["d:roto.ejemplo.com"]
        self.assertEqual(p["s"], "caida")
        self.assertIn("lo comparten 2 contenedores", p["que"])

    def test_quien_usa_a_quien(self):
        lz = self.montar()[2]
        self.assertTrue(lz["c:keycloak", "c:kc-db-1"]["corta"])
        self.assertNotIn("corta", lz["a:inventario@dev", "c:correo-1"])
        self.assertIn(("a:inventario@dev", "c:keycloak"), lz)
        self.assertIn(("d:dev.ejemplo.com", "c:entrada-dev"), lz)

    def test_ninguna_clave_sale_en_el_mapa(self):
        d = self.montar(latido=True)[0]
        for f in ("mapa.json", "mapa_historia.json"):
            texto = (self.dir / "estado" / f).read_text()
            for secreto in ("supersecreta", "nosale", "clave123", "usuario"):
                self.assertNotIn(secreto, texto)
        self.assertEqual(d["piezas"][0]["latidos"], "v")

    def test_servicios_de_fuera(self):
        _, p, lz = self.montar()
        self.assertEqual({i for i in p if i.startswith("f:")}, {"f:pagos.com", "f:resend.com", "f:github.com"})
        self.assertEqual(p["f:pagos.com"]["s"], "abre")
        self.assertIn(("a:inventario@dev", "f:resend.com"), lz)

    def test_solo_contesta_no_es_bien_salvo_que_llegue_una_visita(self):
        p = self.montar()[1]
        self.assertEqual(p["c:entrada-dev"]["s"], "viva")            # dev.ejemplo.com llega hasta ella
        self.assertIn("dev.ejemplo.com", p["c:entrada-dev"]["que"])
        self.assertEqual(self.montar(web={"codigo": 502, "ms": 5, "caduca": 60})[1]["c:entrada-dev"]["s"], "abre")

    def test_en_solo_it_contesta_el_login_no_la_app(self):
        with mock.patch.object(S, "solo_it_lista", return_value={"dev.ejemplo.com": []}):
            p = self.montar()[1]
        self.assertEqual(p["c:entrada-dev"]["s"], "abre")
        self.assertEqual(p["c:proxy-npm-1"]["s"], "viva")

    def test_quien_entra_en_la_general(self):
        c = {"nombre": "proxy-npm-1", "carpetas": ["/opt/x"]}
        self.assertTrue(M.en_la_general(c, ["proxy-npm.tar.gz.gpg"]))
        self.assertFalse(M.en_la_general(c, ["proxy-npm-otro.tar.gz.gpg"]))

    def test_el_almacen_de_las_copias_sin_su_cuenta(self):
        (self.dir / ".copias.env").write_text("S3_DIRECCION=https://cuenta123.almacen.com\nS3_CLAVE_SECRETA=supersecreta\n")
        d, p, _ = self.montar()
        self.assertIn("f:almacen.com", p)
        self.assertNotIn("cuenta123", json.dumps(d))
        self.assertNotIn("supersecreta", json.dumps(d))

    def test_el_contenedor_es_de_la_app_que_lo_despliega(self):
        S.guardar_registro(S.validar_manifiesto({"ruta": "aaa", "nombre": "AAA", "grupo": "AAA", "contenedor": "inventario-dev",
                                                 "despliegue": {"tipo": "ninguno"}}, "yo/x"), "yo/x")
        _, p, lz = self.montar()
        self.assertEqual(p["a:inventario@dev"]["version"], "abc1234")
        self.assertEqual(p["a:aaa@dev"]["version"], "")
        self.assertIn(("a:aaa@dev", "a:inventario@dev"), lz)

    N8N = [cont("n8n", "n8nio/n8n:2", {"n8n": []}, ["DB_POSTGRESDB_HOST=n8n-db", "DB_POSTGRESDB_USER=u1", "DB_POSTGRESDB_PASSWORD=supersecreta"]),
           cont("n8n-db", "postgres:16-alpine", {"n8n": []})]
    FLUJO = {"id": "f1", "nombre": "Ada · Panel", "f1": 0, "f7": 0, "n1": 3, "tira": "vcv", "bien": 1_800_000_000.5, "mal": None}

    def test_flujos_de_n8n(self):
        otro = {**self.FLUJO, "id": "f2", "nombre": "Ada · Correos", "mal": 1_800_000_900}
        with mock.patch.object(M, "flujos_n8n", return_value=[self.FLUJO, otro, {**self.FLUJO, "id": "f3", "nombre": "Suelto"}]) as leer:
            d, p, lz = self.montar(CONTS + self.N8N)
        self.assertEqual(leer.call_args.args[1:], ("n8n-db", {"host": "n8n-db", "usuario": "u1", "base": "n8n", "esquema": "public"}))
        f = p["n:n8n:f1"]
        self.assertEqual((f["s"], f["planta"], f["zona"], f["corto"], f["pasadas"]), ("viva", "auto", "n8n: Ada", "Panel", "vcv"))
        self.assertIn(["Última vez bien", {"t": 1_800_000_000}], f["datos"])
        self.assertEqual((p["n:n8n:f2"]["s"], p["n:n8n:f3"]["zona"]), ("caida", "n8n"))
        self.assertTrue(lz["n:n8n:f1", "c:n8n"]["corta"])
        self.assertNotIn("supersecreta", json.dumps(d))

    def test_si_no_se_pueden_leer_los_flujos_no_salen_bien(self):
        m = M.Mapa(S)
        conts = [{"nombre": "n8n", "redes": {"r": {"n8n"}}, "n8n": {"host": "bd"}}, {"nombre": "bd", "redes": {"r": {"bd"}}, "n8n": {}}]
        with mock.patch.object(M, "flujos_n8n", side_effect=[[self.FLUJO], S.Error("x")]):
            self.assertTrue(m.leer_flujos(conts)[0][2])
            _, flujos, leido = m.leer_flujos(conts)[0]
        self.assertEqual((flujos, leido), ([self.FLUJO], False))

    def test_la_consulta_es_de_solo_lectura_y_sin_shell(self):
        run = mock.Mock(return_value="[]")
        M.flujos_n8n(run, "bd", {"usuario": "u", "base": "b", "esquema": "public"})
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[:2], ["docker", "exec"])
        self.assertTrue(any("default_transaction_read_only=on" in x for x in cmd))
        self.assertEqual(M.n8n_de(["DB_POSTGRESDB_HOST=bd", "DB_POSTGRESDB_SCHEMA=x -c y"]), {})

    def test_temporizadores(self):
        d = self.tmp / "systemd"
        d.mkdir()
        (d / "sube.timer").write_text("")
        (d / "sistema.timer").symlink_to(d / "sube.timer")

        def run(cmd, **_):
            if cmd[1] == "list-timers":   # como lo da systemd 255
                return json.dumps([{"next": None, "last": 1_800_000_000_304_574, "unit": "sube.timer", "activates": "sube.service"}])
            return "ActiveState=active\nUnit=sube.service\n" if cmd[2] == "sube.timer" else "Result=exit-code\nDescription=Sube cosas\n"
        t = M.temporizadores(run, str(d))
        self.assertEqual(t, [{"nombre": "sube", "activo": True, "bien": False, "desc": "Sube cosas", "ultima": 1_800_000_000}])
        self.assertEqual(M.juzgar_temporizador(t[0])[0], "caida")
        self.assertEqual(M.juzgar_temporizador({**t[0], "bien": True})[0], "viva")
        self.assertEqual(M.juzgar_temporizador({**t[0], "activo": False})[0], "aviso")

    def test_copia_general(self):
        d = self.tmp / "copias"
        for n in ("2026-01-01", "2026-01-02"):
            (d / n).mkdir(parents=True)
        (d / "2026-01-02" / "volumen-inventario-dev-app-1_datos.tar.gz.gpg").write_text("x")
        with (self.dir / "servidor.env").open("a") as f:
            f.write(f"COPIA_GENERAL={d}\n")
        self.assertEqual(self.montar()[1]["cp:general"]["s"], "caida")   # nunca ha terminado bien
        (d / "ULTIMA_COPIA_OK").write_text("x")
        p = self.montar()[1]
        self.assertEqual(p["cp:general"]["s"], "viva")
        self.assertIn(["Copia", "Entra en la general de cada noche"], p["a:inventario@dev"]["datos"])
        self.assertIn(["Copia", "No la veo en la copia general"], p["c:kc-db-1"]["datos"])
        manana = M.time.strftime("%Y-%m-%d", M.time.gmtime(M.time.time() + 86400))
        (d / manana).mkdir()                                              # la de ahora, a medias
        self.assertIn(["Copia", "Entra en la general de cada noche"], self.montar()[1]["a:inventario@dev"]["datos"])
        os.utime(d / "ULTIMA_COPIA_OK", (1, 1))
        self.assertEqual(self.montar()[1]["cp:general"]["s"], "caida")

    def test_bases_dentro(self):
        v = self.tmp / "v"
        (v / "pg" / "base" / "1").mkdir(parents=True)
        for f in ("pg/PG_VERSION", "pg/base/1/PG_VERSION"):
            (v / f).write_text("17")
        (v / "app.db").write_bytes(b"SQLite format 3\0" + b"x" * 84)
        (v / "app.db-wal").write_bytes(b"x" * 1_000_000)
        (v / "otra.db").write_text("no es una base")
        (v / "enlace.db").symlink_to(v / "app.db")
        b = M.bases_dentro([str(v), "/no/existe"])
        self.assertEqual(sorted((x["motor"], x["nombre"]) for x in b), [("Postgres", ""), ("SQLite", "app.db")])
        self.assertAlmostEqual(next(x["mb"] for x in b if x["nombre"]), 1.0, places=2)

    def test_app_sin_contenedor_es_un_fallo(self):
        p = self.montar([c for c in CONTS if c["Name"] != "/inventario-dev-app-1"])[1]
        self.assertEqual(p["a:inventario@dev"]["s"], "caida")

    def test_sin_acceso_a_npm_sigue_y_lo_dice(self):
        m = M.Mapa(S)
        with mock.patch.object(S, "npm_token", side_effect=S.Error("falta el acceso")), mock.patch.object(S, "ip_servidor", return_value=""):
            m.leer_dominios()
        self.assertIn("falta el acceso", m.nota)


class Juzgar(unittest.TestCase):
    C = {"estado": "running", "salud": "", "tope": 100}

    def test_contenedor(self):
        j = M.juzgar_contenedor
        self.assertEqual(j(self.C, None, False, 5)[0], "sinvig")         # nadie lo mira: nunca «bien»
        self.assertEqual(j(self.C, False, False, 5)[0], "sinvig")
        self.assertEqual(j(self.C, True, True, 5)[0], "abre")
        self.assertIn("(3000)", j({**self.C, "puertos": [3000]}, False, False, 5)[1])
        self.assertEqual(j(self.C, False, True, 5)[0], "caida")          # antes contestaba
        self.assertEqual(j(self.C, True, True, 95)[0], "aviso")          # casi sin memoria
        self.assertEqual(j({**self.C, "salud": "unhealthy"}, None, False, 5)[0], "caida")
        self.assertEqual(j({**self.C, "estado": "restarting"}, None, False, 5)[0], "caida")

    def test_web(self):
        j = M.juzgar_web
        self.assertEqual(j({"codigo": 302, "caduca": 60})[0], "viva")
        self.assertEqual(j({"codigo": 404, "caduca": 60})[0], "aviso")
        self.assertEqual(j({"codigo": 502, "caduca": 60})[0], "caida")
        self.assertEqual(j({"codigo": 200, "caduca": 10})[0], "aviso")
        self.assertEqual(j({"error": "no contesta"})[0], "caida")

    def test_flujo(self):
        j = lambda **k: M.juzgar_flujo({"bien": 0, "mal": 0, "f1": 0, "f7": 0, **k})[0]   # noqa: E731
        self.assertEqual(j(), "sinvig")
        self.assertEqual(j(bien=5), "viva")
        self.assertEqual(j(bien=5, mal=9, f1=1, f7=1), "caida")
        self.assertEqual(j(bien=9, mal=5, f1=1, f7=1), "aviso")
        self.assertEqual(j(bien=9, mal=5, f7=2), "viva")

    def test_maquina_junta_los_avisos(self):
        s, q = M.juzgar_maquina({**MAQUINA, "swap": 99, "reiniciar": True})
        self.assertEqual(s, "aviso")
        self.assertIn("reserva", q)
        self.assertIn("reinicio", q)

    def test_hosts_sin_claves(self):
        self.assertEqual(M.hosts_de(["A=postgres://u:p@base:5432/x", "DB_HOST=maria:3306", "CLAVE=hola", "X_HOST=con espacios"]), ["base", "maria"])


class Historia(unittest.TestCase):
    P = {"id": "x", "nombre": "X", "s": "viva", "que": ""}

    def test_porcentaje_y_cambios(self):
        h, t = {}, 1_800_000_000
        for i, s in enumerate(["viva", "viva", "caida", "aviso", "sinvig"]):
            h = M.apuntar(h, [{**self.P, "s": s, "que": s}], t + i * 60)
        self.assertEqual(h["piezas"]["x"]["l"], "vvcas")
        self.assertEqual(M.disponible(h["piezas"]["x"]["d"]), 75.0)      # lo que no se vigila no cuenta
        self.assertEqual([c["s"] for c in h["cambios"]], ["aviso", "caida"])

    def test_apagar_no_es_recuperarse_ni_cuenta(self):
        h, t = {}, 1_800_000_000
        for i, s in enumerate(["viva", "caida", "apagada", "apagada"]):
            h = M.apuntar(h, [{**self.P, "s": s}], t + i * 60)
        self.assertEqual((h["piezas"]["x"]["l"], M.disponible(h["piezas"]["x"]["d"])), ("vcoo", 50.0))
        self.assertEqual([c["s"] for c in h["cambios"]], ["caida"])

    def test_no_crece_sin_fin_y_marca_los_huecos(self):
        h, t = {}, 1_800_000_000
        for i in range(200):
            h = M.apuntar(h, [self.P], t + i * 86400 / 4)
        x = h["piezas"]["x"]
        self.assertLessEqual(len(x["l"]), M.LATIDOS)
        self.assertLessEqual(len(x["d"]), M.DIAS)
        self.assertIn("-", x["l"])
        self.assertEqual(M.apuntar(h, [], t)["piezas"], {})              # lo que ya no está se olvida

    def test_sin_datos_no_es_cien(self):
        self.assertIsNone(M.disponible([]))


class Agente(Base):
    def test_un_fallo_del_mapa_no_para_nada(self):
        class Fin(BaseException):
            pass
        with mock.patch.object(M.Mapa, "latido", side_effect=ValueError("x")), mock.patch.object(M.time, "sleep", side_effect=Fin), \
                mock.patch.object(M.threading, "Thread") as hilo, mock.patch("builtins.print") as dicho:
            M.arrancar(S)
            with self.assertRaises(Fin):
                hilo.call_args.kwargs["target"]()
        self.assertIn("mapa: ValueError", dicho.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
