"""Pruebas de correo_datosfacturacion.py. No usan red, base ni correo reales: todo es simulado.

    python -m unittest jobs/pruebas/prueba_datosfacturacion.py -v     (desde la raíz del repositorio)
"""
import contextlib
import email
import io
import json
import os
import sys
import threading
import unittest
from datetime import date, datetime
from email.header import decode_header, make_header
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import correo_datosfacturacion as job  # noqa: E402

CLAVE = "clave-de-prueba"
LUNES = date(2027, 1, 4)


def proyecto(**cambios):
    datos = dict(Estado=0, FechaAdjudicacion=date(2026, 12, 1), MedioCONF="", NumCONF=" " * 50, FechaCONF=None,
                 NombreProyecto="EDIFICIO <A> & B", eMail="cliente@empresa.cl")
    return {**datos, **cambios}


class Mundo:
    """Base, API y servidor de correo simulados. La base distingue lo confirmado (commit) de lo pendiente."""

    def __init__(self, proyectos, marcados=None, invalidos=()):
        self.proyectos = proyectos
        self.marcados = set(proyectos if marcados is None else marcados)
        self.invalidos = invalidos
        self.seguimiento, self.pendiente = [], []      # (id, comentario, fecha)
        self.omitidos = []
        self.enviados = []                             # (destinatarios, mensaje, comentarios ya confirmados)
        self.hoy = LUNES
        self.smtp_falla, self.smtp_rechaza, self.commit_falla = set(), {}, False
        self.api_caida, self.al_revisar = False, None

    # --- base
    def cursor(self):
        return self

    def execute(self, sql, params=()):
        if "CorreoRebotado" in sql:
            self.resultado = [(c,) for c in self.invalidos]
        elif sql == job.CONSULTA:
            texto, pid = params
            fechas = [f for i, c, f in self.seguimiento + self.pendiente if i == pid and c == texto]
            datos = self.proyectos.get(pid)
            self.resultado = [SimpleNamespace(**datos, UltimoEnvio=max(fechas, default=None))] if datos else []
        elif "GR_Proyecto_SEG" in sql:
            self.pendiente.append((params[0], params[1], datetime(self.hoy.year, self.hoy.month, self.hoy.day, 18, 0)))
        elif sql.startswith("UPDATE dbo.CorreoOmitido"):
            _, detalle, proceso, correo, motivo, _, pid = params
            self.rowcount = sum(o == (correo, motivo, pid) for o in self.omitidos)
        elif sql.startswith("INSERT INTO dbo.CorreoOmitido"):
            self.omitidos.append((params[1], params[2], params[5]))
        else:
            raise AssertionError(sql)
        return self

    def fetchall(self):
        return self.resultado

    def fetchone(self):
        return self.resultado[0] if self.resultado else None

    def commit(self):
        if self.commit_falla and self.pendiente:
            raise RuntimeError("base caída")
        self.seguimiento += self.pendiente
        self.pendiente = []

    def rollback(self):
        self.pendiente = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.rollback()

    # --- API
    def api(self, ruta):
        if self.api_caida:
            raise OSError("API caída")
        if ruta.startswith("proyectos/?"):
            return {"num_pages": 1, "results": [{"idproyecto": i, "seguimiento_datos_facturacion": True}
                                                for i in self.marcados]}
        pid = int(ruta.strip("/").split("/")[1])
        if self.al_revisar:
            self.al_revisar(pid)
        d = self.proyectos[pid]
        return {"seguimiento_datos_facturacion": pid in self.marcados,
                "confirmacion": {"medio": d["MedioCONF"], "numero": d["NumCONF"], "fecha": d["FechaCONF"]}}

    # --- correo
    def smtp(self, *_, **__):
        mundo = self

        class Servidor:
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def login(self, *_): pass
            def mail(self, *_): pass
            def rset(self): pass
            def rcpt(self, correo): return mundo.smtp_rechaza.get(correo, (250, b"ok"))

            def sendmail(self, _de, para, texto):
                if para[0] in mundo.smtp_falla:
                    raise OSError("conexión perdida")
                mundo.enviados.append((para, email.message_from_string(texto), len(mundo.seguimiento)))
                return {}
        return Servidor()

    def correr(self, dia=None, enviar=True, aprobada=True):
        self.hoy = dia or self.hoy
        salida = io.StringIO()
        with mock.patch.multiple(job, hoy_chile=lambda: self.hoy, api_get=self.api, get_db_connection=lambda: self,
                                 ACTIVACION_APROBADA=aprobada), \
                mock.patch.object(job.smtplib, "SMTP_SSL", self.smtp), \
                mock.patch.dict(os.environ, SMTP_USER="secretaria@ductoproyectos.cl", SMTP_PASS="x"), \
                mock.patch.object(sys, "argv", ["job"] + (["--enviar"] if enviar else [])), \
                contextlib.redirect_stdout(salida):
            codigo = job.main()
        self.salida = salida.getvalue()
        return codigo


class Seleccion(unittest.TestCase):
    def no_envia(self, texto, **cambios):
        m = Mundo({1: proyecto(**cambios)})
        self.assertEqual(m.correr(), 0)
        self.assertEqual((m.enviados, m.seguimiento), ([], []))
        self.assertIn(texto, m.salida)

    def test_marcado_y_sin_datos_recibe(self):
        m = Mundo({1: proyecto()})
        self.assertEqual(m.correr(), 0)
        self.assertEqual(len(m.enviados), 1)

    def test_sin_marca_no_recibe(self):
        m = Mundo({1: proyecto(), 2: proyecto()}, marcados=[2])
        m.correr()
        self.assertEqual([i for i, _, _ in m.seguimiento], [2])

    def test_sin_adjudicacion(self): self.no_envia("adjudicación", FechaAdjudicacion=None)
    def test_con_medio(self): self.no_envia("ya tiene datos", MedioCONF="Contrato")
    def test_con_numero(self): self.no_envia("ya tiene datos", NumCONF="S/N".ljust(50))
    def test_con_fecha(self): self.no_envia("ya tiene datos", FechaCONF=date(2026, 12, 2))
    def test_anulado(self): self.no_envia("ANULADO", Estado=7)
    def test_en_pausa(self): self.no_envia("EN PAUSA", Estado=10)

    def test_medio_en_blanco_de_la_web_no_cuenta(self):
        m = Mundo({1: proyecto(MedioCONF="........")})
        m.correr()
        self.assertEqual(len(m.enviados), 1)

    def test_los_demas_estados_sirven(self):
        m = Mundo({e: proyecto(Estado=e) for e in range(18)})
        m.correr()
        self.assertEqual({i for i, _, _ in m.seguimiento}, set(range(18)) - {7, 10})

    def test_revalida_justo_antes_de_cada_envio(self):
        """Mientras se procesa el lote, al 2 le quitan la marca y al 3 le ingresan los datos."""
        m = Mundo({1: proyecto(), 2: proyecto(), 3: proyecto()})

        def cambio(pid):
            if pid == 2:
                m.marcados.discard(2)
                m.proyectos[3]["MedioCONF"] = "eMail"
        m.al_revisar = cambio
        m.correr()
        self.assertEqual([i for i, _, _ in m.seguimiento], [1])


class Calendario(unittest.TestCase):
    def test_feriado_y_fin_de_semana_no_se_ejecuta(self):
        for dia in (date(2027, 1, 1), date(2027, 1, 2), date(2027, 1, 3), date(2027, 3, 26), date(2027, 9, 17)):
            m = Mundo({1: proyecto()})
            self.assertEqual(m.correr(dia), 0)
            self.assertEqual(m.enviados, [], dia)
            self.assertIn("no es día hábil", m.salida)

    def test_marcado_en_feriado_sale_el_dia_habil_siguiente(self):
        m = Mundo({1: proyecto()})
        for dia in (date(2027, 1, 1), date(2027, 1, 2), date(2027, 1, 3), date(2027, 1, 4)):
            m.correr(dia)
        self.assertEqual([f.date() for _, _, f in m.seguimiento], [date(2027, 1, 4)])

    def test_marcado_despues_de_la_ejecucion_sale_al_dia_siguiente(self):
        m = Mundo({1: proyecto()}, marcados=[])
        m.correr(date(2027, 1, 4))
        m.marcados.add(1)
        m.correr(date(2027, 1, 5))
        self.assertEqual([f.date() for _, _, f in m.seguimiento], [date(2027, 1, 5)])

    def test_cada_5_dias_habiles_sin_maximo(self):
        """Ejecución diaria del 4 de enero al 30 de abril de 2027; Viernes Santo (26 de marzo) corre la cadencia."""
        m = Mundo({1: proyecto()})
        for ordinal in range(date(2027, 1, 4).toordinal(), date(2027, 4, 30).toordinal() + 1):
            m.correr(date.fromordinal(ordinal))
        fechas = [f.date() for _, _, f in m.seguimiento]
        self.assertEqual(fechas[:3], [date(2027, 1, 4), date(2027, 1, 11), date(2027, 1, 18)])
        self.assertIn(date(2027, 3, 22), fechas)
        self.assertEqual(fechas[fechas.index(date(2027, 3, 22)) + 1], date(2027, 3, 30))
        self.assertEqual(len(fechas), 17)

    def test_feriado_extra(self):
        with mock.patch.object(job, "FERIADOS_EXTRA", {LUNES}):
            self.assertFalse(job.es_habil(LUNES))


class Reactivacion(unittest.TestCase):
    def setUp(self):
        self.m = Mundo({1: proyecto()})
        self.m.correr(date(2027, 1, 4))
        self.m.marcados.clear()
        self.m.correr(date(2027, 1, 5))
        self.m.marcados.add(1)

    def test_antes_de_5_dias_habiles_no_repite(self):
        for dia in (6, 7, 8):
            self.m.correr(date(2027, 1, dia))
            self.assertIn("el próximo corresponde el 11/01/2027", self.m.salida)
        self.assertEqual(len(self.m.enviados), 1)

    def test_despues_de_5_dias_habiles_envia(self):
        self.m.correr(date(2027, 1, 13))
        self.assertEqual(len(self.m.enviados), 2)


class Errores(unittest.TestCase):
    def test_correo_invalido_no_envia_y_se_anota_una_vez(self):
        m = Mundo({1: proyecto(eMail="malo@empresa.cl")}, invalidos=["malo@empresa.cl"])
        m.correr(date(2027, 1, 4))
        m.correr(date(2027, 1, 5))
        self.assertEqual(m.enviados, [])
        self.assertEqual([c for _, c, _ in m.seguimiento], [f"{job.SEGUIMIENTO_INVALIDO} (malo@empresa.cl)"])
        m.proyectos[1]["eMail"] = "bueno@empresa.cl"     # se corrige el contacto
        m.correr(date(2027, 1, 6))
        self.assertEqual(len(m.enviados), 1)

    def test_contacto_sin_correo_o_interno(self):
        m = Mundo({1: proyecto(eMail=None), 2: proyecto(eMail="camila@ductoproyectos.cl")})
        self.assertEqual(m.correr(), 0)
        self.assertEqual((m.enviados, m.seguimiento), ([], []))

    def test_falla_de_envio_no_cuenta_y_se_reintenta(self):
        m = Mundo({1: proyecto(eMail="a@x.cl"), 2: proyecto(eMail="b@x.cl"), 3: proyecto(eMail="c@x.cl")})
        m.smtp_falla = {"b@x.cl"}
        self.assertEqual(m.correr(date(2027, 1, 4)), 1)
        self.assertEqual([i for i, _, _ in m.seguimiento], [1, 3])
        m.smtp_falla = set()
        self.assertEqual(m.correr(date(2027, 1, 5)), 0)
        self.assertEqual([p[0] for p, _, _ in m.enviados], ["a@x.cl", "c@x.cl", "b@x.cl"])

    def test_direccion_rechazada_no_copia_a_nadie(self):
        m = Mundo({1: proyecto()})
        m.smtp_rechaza = {"cliente@empresa.cl": (550, b"no existe")}
        m.correr()
        self.assertEqual((m.enviados, m.seguimiento), ([], []))
        self.assertEqual(m.omitidos, [("cliente@empresa.cl", "rechazada", 1)])

    def test_rechazo_temporal_se_reintenta(self):
        m = Mundo({1: proyecto()})
        m.smtp_rechaza = {"cliente@empresa.cl": (450, b"intente luego")}
        self.assertEqual(m.correr(date(2027, 1, 4)), 1)
        self.assertEqual((m.enviados, m.seguimiento), ([], []))
        m.smtp_rechaza = {}
        m.correr(date(2027, 1, 5))
        self.assertEqual(len(m.enviados), 1)

    def test_api_caida_no_envia_nada(self):
        m = Mundo({1: proyecto()})
        m.api_caida = True
        self.assertEqual(m.correr(), 1)
        self.assertEqual(m.enviados, [])

    def test_si_la_base_no_guarda_se_detiene(self):
        m = Mundo({1: proyecto(), 2: proyecto()})
        m.commit_falla = True
        self.assertEqual(m.correr(), 1)
        self.assertEqual(len(m.enviados), 1)
        self.assertIn("SALIÓ pero no quedó registrado", m.salida)


class Registro(unittest.TestCase):
    def test_se_guarda_despues_de_cada_envio(self):
        m = Mundo({1: proyecto(), 2: proyecto(), 3: proyecto()})
        m.correr()
        self.assertEqual([ya for _, _, ya in m.enviados], [0, 1, 2])   # comentarios confirmados antes de cada correo
        self.assertEqual({c for _, c, _ in m.seguimiento}, {"Se solicitó orden de compra o datos de facturación."})

    def test_corte_a_mitad_del_lote_no_repite(self):
        m = Mundo({1: proyecto(), 2: proyecto()})

        def corte(pid):
            if pid == 2:
                raise KeyboardInterrupt
        m.al_revisar = corte
        with self.assertRaises(KeyboardInterrupt):
            m.correr()
        m.al_revisar = None
        m.correr()
        self.assertEqual([i for i, _, _ in m.seguimiento], [1, 2])
        self.assertEqual(len(m.enviados), 2)

    def test_dos_ejecuciones_el_mismo_dia_no_duplican(self):
        m = Mundo({1: proyecto()})
        m.correr()
        m.correr()
        self.assertEqual(len(m.enviados), 1)

    def test_ejecucion_simultanea_se_bloquea(self):
        import fcntl
        m = Mundo({1: proyecto()})
        with open(job.__file__) as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.assertEqual(m.correr(), 1)
        self.assertEqual(m.enviados, [])


class Seguridad(unittest.TestCase):
    def test_sin_aprobacion_no_envia(self):
        m = Mundo({1: proyecto()})
        self.assertEqual(m.correr(aprobada=False), 1)
        self.assertEqual(m.enviados, [])

    def test_simulacion_no_envia_ni_graba(self):
        m = Mundo({1: proyecto(), 2: proyecto(eMail="malo@x.cl")}, invalidos=["malo@x.cl"])
        self.assertEqual(m.correr(enviar=False), 0)
        self.assertEqual((m.enviados, m.seguimiento, m.omitidos), ([], [], []))


class Correo(unittest.TestCase):
    def test_contenido(self):
        m = Mundo({1: proyecto()})
        m.correr()
        para, msj, _ = m.enviados[0]
        self.assertEqual(para, ["cliente@empresa.cl", "robinson@ductoproyectos.cl", "camila@ductoproyectos.cl"])
        self.assertEqual((msj["From"], msj["To"], msj["CC"]), ("secretaria@ductoproyectos.cl", "cliente@empresa.cl",
                                                              "robinson@ductoproyectos.cl,camila@ductoproyectos.cl"))
        self.assertEqual(str(make_header(decode_header(msj["Subject"]))),
                         "Datos de facturación – Proyecto de basura EDIFICIO <A> & B")
        html = msj.get_payload()[0].get_payload(decode=True).decode("utf-8")
        for texto in ("Junto con saludar, escribo para recordar el envío de la orden de compra o datos de facturación "
                      "correspondiente al proyecto de basura EDIFICIO &lt;A&gt; &amp; B, cuya adjudicación ya nos ha sido confirmada.",
                      "Quedo atenta a su pronta respuesta.", "Cindy Azuaje G.", "logo_ductos.png"):
            self.assertIn(texto, html)


class Api(unittest.TestCase):
    def test_clave_y_paginacion(self):
        vistos = []

        class Servidor(BaseHTTPRequestHandler):
            def do_GET(self):
                q = parse_qs(urlparse(self.path).query)
                vistos.append((self.headers["X-API-Key"], self.headers["User-Agent"], q["seguimiento_datos_facturacion"], q["page"]))
                n = int(q["page"][0])
                cuerpo = json.dumps({"num_pages": 3, "results": [
                    {"idproyecto": n, "seguimiento_datos_facturacion": True},
                    {"idproyecto": n + 100, "seguimiento_datos_facturacion": False}]}).encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(cuerpo)

            def log_message(self, *_): pass

        srv = HTTPServer(("127.0.0.1", 0), Servidor)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with mock.patch.dict(os.environ, DUCTO_API_URL=f"http://127.0.0.1:{srv.server_port}/", DUCTO_API_KEY=CLAVE):
                self.assertEqual(job.proyectos_marcados(), [1, 2, 3])
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(vistos, [(CLAVE, "robot-datos-facturacion/1.0", ["1"], [str(n)]) for n in (1, 2, 3)])

    def test_sin_clave_no_consulta(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("DUCTO_API_KEY", None)
            with self.assertRaisesRegex(RuntimeError, "DUCTO_API_KEY"):
                job.api_get("proyectos/")


if __name__ == "__main__":
    unittest.main()
