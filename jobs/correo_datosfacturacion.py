#!/usr/bin/env python3
# **********************************************
# SEGUIMIENTO DATOS DE FACTURACIÓN (proyectos adjudicados y marcados en la web)
# **********************************************
"""Pide al cliente la orden de compra o los datos de facturación de un proyecto adjudicado.

Especificación de Pablo Valenzuela (#robotducto, 31-12-2026). Se escribe a un proyecto solo si:
- tiene activada la marca "seguimiento de datos de facturación" (la pone un usuario en Seguimiento de Proyectos);
- tiene fecha de adjudicación;
- no tiene medio, número ni fecha de confirmación;
- no está ANULADO ni EN PAUSA (los demás estados sirven).
Las condiciones se revisan de nuevo justo antes de cada correo.

Se ejecuta a las 18:00 en días hábiles de Chile. El primer correo sale en la primera ejecución después de marcar el
proyecto y se repite cada 5 días hábiles desde el último envío efectivo, sin máximo.

Cada envío queda al instante en el seguimiento del proyecto (Proyecto_Seg) con el texto SEGUIMIENTO. Ese comentario
es el historial de envíos: por eso quitar y volver a poner la marca no adelanta el siguiente correo.

    correo_datosfacturacion.py            # simulación: muestra qué haría, no envía ni graba
    correo_datosfacturacion.py --enviar   # envía (para el cron: 0 18 * * 1-5)

Además de las variables de los otros jobs, el .env necesita DUCTO_API_KEY (clave de solo lectura de la API).
Requiere: pip install holidays==0.107   (última versión para Python 3.10; actualizar una vez al año)
"""

import fcntl
import json
import os
import smtplib
import ssl
import sys
import urllib.request
from datetime import date, datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import escape
from zoneinfo import ZoneInfo

import holidays
import pyodbc
from dotenv import load_dotenv

from correos_omitidos import Destinatarios, MOTIVO_INVALIDA

load_dotenv("/srv/ducto/jobs/.env")

# Mientras sea False, --enviar no funciona. Se cambia cuando Paulo aprueba la activación.
ACTIVACION_APROBADA = False

DIAS_HABILES_ENTRE_ENVIOS = 5
ESTADOS_EXCLUIDOS = {7: "ANULADO", 10: "EN PAUSA"}  # tEstado, TipoEstado = 2
FERIADOS_EXTRA = set()  # feriados decretados que la librería no trae, p. ej. {date(2027, 1, 2)}
CC = ["robinson@ductoproyectos.cl", "camila@ductoproyectos.cl"]
ASUNTO = "Datos de facturación – Proyecto de basura {proyecto}"
SEGUIMIENTO = "Se solicitó orden de compra o datos de facturación."  # no cambiar: es el historial de envíos
SEGUIMIENTO_INVALIDO = "No se envía solicitud de orden de compra o datos de facturación: correo inválido"
MEDIO_VACIO = "........"  # opción en blanco de Medio Conf. en la web

CONSULTA = """
    SELECT p.Estado, p.FechaAdjudicacion, p.MedioCONF, p.NumCONF, p.FechaCONF, cot.NombreProyecto, cc.eMail,
           (SELECT MAX(s.Fecha) FROM Proyecto_Seg s
             WHERE s.IdProyecto = p.IdProyecto AND s.Comentario = ?) AS UltimoEnvio
      FROM Proyecto p
      JOIN Cotizacion cot ON cot.IdCotizacion = p.IdCotizacion
      LEFT JOIN Cliente_Contacto cc ON cc.IdContacto = cot.IdContacto
     WHERE p.IdProyecto = ?
"""


class ClienteRechazado(Exception):
    """El servidor de correo no acepta la dirección del cliente: no se envió nada, tampoco las copias."""


class RegistroFallido(Exception):
    """El correo salió, pero no se pudo guardar en el seguimiento."""


def require_env(*names: str) -> None:
    missing = [n for n in names if not os.getenv(n)]
    if missing:
        raise RuntimeError(f"Faltan variables en .env: {', '.join(missing)}")


def get_db_connection() -> pyodbc.Connection:
    require_env("SQL_SERVER", "SQL_DB", "SQL_UID", "SQL_PWD")
    conn_str = (
        "DRIVER={ODBC Driver 18 for SQL Server};"
        f"SERVER={os.getenv('SQL_SERVER')};"
        f"DATABASE={os.getenv('SQL_DB')};"
        f"UID={os.getenv('SQL_UID')};"
        f"PWD={os.getenv('SQL_PWD')};"
        "Encrypt=no;"
        "TrustServerCertificate=yes;"
        "Connection Timeout=30;"
    )
    return pyodbc.connect(conn_str)


# ---------------------------------------------------------------- Días hábiles
def hoy_chile() -> date:
    return datetime.now(ZoneInfo("America/Santiago")).date()


def es_habil(dia: date) -> bool:
    return dia.weekday() < 5 and dia not in FERIADOS_EXTRA and dia not in holidays.Chile(years=dia.year)


def sumar_habiles(dia: date, cantidad: int) -> date:
    while cantidad:
        dia += timedelta(days=1)
        if es_habil(dia):
            cantidad -= 1
    return dia


# ---------------------------------------------------------------- API de Sistema Ducto (solo lectura)
def api_get(ruta: str) -> dict:
    require_env("DUCTO_API_KEY")
    base = os.getenv("DUCTO_API_URL", "https://sistemaducto.cl/api/v1").rstrip("/")
    # Cloudflare responde 403 al User-Agent que urllib usa por defecto
    peticion = urllib.request.Request(f"{base}/{ruta}", headers={"X-API-Key": os.getenv("DUCTO_API_KEY"),
                                                                 "User-Agent": "robot-datos-facturacion/1.0"})
    with urllib.request.urlopen(peticion, timeout=30) as respuesta:
        return json.load(respuesta)


def proyectos_marcados() -> list:
    ids, pagina, paginas = set(), 1, 1
    while pagina <= paginas:
        datos = api_get(f"proyectos/?seguimiento_datos_facturacion=1&page_size=500&page={pagina}")
        ids.update(p["idproyecto"] for p in datos["results"] if p["seguimiento_datos_facturacion"] is True)
        paginas = datos["num_pages"]
        pagina += 1
    return sorted(ids)


# ---------------------------------------------------------------- Condiciones
def hay_datos(medio, numero, fecha) -> bool:
    return bool((medio or "").strip() not in ("", MEDIO_VACIO) or (numero or "").strip() or fecha)


def motivo_para_no_enviar(ficha, proyecto, hoy):
    """Por qué no corresponde escribir hoy, o None si corresponde. ficha: detalle de la API; proyecto: fila de la base."""
    if ficha.get("seguimiento_datos_facturacion") is not True:
        return "la marca está desactivada"
    conf = ficha["confirmacion"]
    if (hay_datos(conf["medio"], conf["numero"], conf["fecha"])
            or hay_datos(proyecto.MedioCONF, proyecto.NumCONF, proyecto.FechaCONF)):
        return "ya tiene datos de facturación"
    if not proyecto.FechaAdjudicacion:
        return "no tiene fecha de adjudicación"
    if proyecto.Estado is None or int(proyecto.Estado) in ESTADOS_EXCLUIDOS:
        return f"está {ESTADOS_EXCLUIDOS.get(proyecto.Estado, 'sin estado')}"
    if proyecto.UltimoEnvio:
        proximo = sumar_habiles(proyecto.UltimoEnvio.date(), DIAS_HABILES_ENTRE_ENVIOS)
        if hoy < proximo:
            return f"último envío {proyecto.UltimoEnvio:%d/%m/%Y}, el próximo corresponde el {proximo:%d/%m/%Y}"
    return None


# ---------------------------------------------------------------- Correo
def armar_correo(remitente, to_list, nombre):
    nombre = " ".join(str(nombre or "").split())
    mensaje = MIMEMultipart("alternative")
    mensaje["Subject"] = ASUNTO.format(proyecto=nombre)
    mensaje["From"] = remitente
    mensaje["To"] = ",".join(to_list)
    if CC:  # la prueba interna va sin copias
        mensaje["CC"] = ",".join(CC)

    html = f"""
    <html>
    <body>
        Estimados,<br><br>
        Junto con saludar, escribo para recordar el envío de la orden de compra o datos de facturación correspondiente al proyecto de basura {escape(nombre)}, cuya adjudicación ya nos ha sido confirmada.<br><br>
        Lo anterior es requisito para poder dar inicio al desarrollo del proyecto y hacer las entregas correspondientes.<br><br>
        Quedo atenta a su pronta respuesta.<br><br>
        Saludos cordiales,<br><br>

        <div style="text-align:left;font-size:12.8px;font-family:verdana,sans-serif">
          <b style="font-size:small;font-family:tahoma,sans-serif">Cindy Azuaje G.</b><br>
        </div><br>
        <div style="text-align:left">
          <span style="font-size:12.8px">Secretaria</span><br>
          <span style="color:rgb(34,34,34);font-size:small;font-family:tahoma,sans-serif">Ducto Proyectos y Asesorías</span>
        </div>
        <div style="text-align:left;font-family:tahoma,sans-serif;font-size:small">
          La Goleta N° 879, Las Condes
        </div>
        <a href="http://www.ductoproyectos.cl" target="_blank">www.ductoproyectos.cl</a><br>
        <img src="http://www.ductoproyectos.cl/wp-content/uploads/2017/09/logo_ductos.png">
    </body>
    </html>
    """
    mensaje.attach(MIMEText(html, "html"))
    return mensaje


def envio_correo(to_list, nombre):
    """Envía y devuelve las direcciones rechazadas. ClienteRechazado si el servidor no acepta ninguna del cliente:
    se consulta antes de enviar, para que las copias no reciban un correo que el cliente no recibió."""
    require_env("SMTP_USER", "SMTP_PASS")
    smtp_host = os.getenv("SMTP_HOST", "smtp.gmail.com")
    smtp_port = int(os.getenv("SMTP_PORT", "465"))
    username = os.getenv("SMTP_USER")
    mensaje = armar_correo(username, to_list, nombre)
    with smtplib.SMTP_SSL(smtp_host, smtp_port, context=ssl.create_default_context(), timeout=60) as server:
        server.login(username, os.getenv("SMTP_PASS"))
        server.mail(username)
        respuestas = {correo: server.rcpt(correo) for correo in to_list}
        server.rset()
        if not any(codigo in (250, 251) for codigo, _ in respuestas.values()):
            if all(codigo >= 500 for codigo, _ in respuestas.values()):
                raise ClienteRechazado(respuestas)
            raise RuntimeError(f"el servidor de correo no aceptó por ahora la dirección del cliente: {respuestas}")
        return server.sendmail(username, to_list + CC, mensaje.as_string())


# ---------------------------------------------------------------- Proceso
def anotar(cnx, id_proyecto, comentario):
    cnx.cursor().execute(
        "Exec [dbo].[GR_Proyecto_SEG] @IdProyecto = ?, @Comentario = ?, @EsRecordatorio = null, "
        "@FechaRecordatorio = null, @CambiaEstado = null, @IdUsuario = 'camila'",
        (id_proyecto, comentario),
    )


def procesar(cnx, filtro, id_proyecto, hoy, enviar) -> str:
    """Revisa un proyecto marcado y le escribe si corresponde. Devuelve el resultado para el resumen."""
    ficha = api_get(f"proyectos/{id_proyecto}/")
    proyecto = cnx.cursor().execute(CONSULTA, (SEGUIMIENTO, id_proyecto)).fetchone()
    motivo = motivo_para_no_enviar(ficha, proyecto, hoy) if proyecto else "no existe en la base"
    if motivo:
        print(f"IdProyecto={id_proyecto}: no corresponde, {motivo}")
        return "no corresponde"

    destinos, omitidas = filtro.filtrar(proyecto.eMail)
    if not filtro.queda_cliente(destinos):
        detalle = f"correo inválido: {', '.join(omitidas)}" if omitidas else "el contacto no tiene un correo de cliente"
        print(f"IdProyecto={id_proyecto}: no se envía, {detalle}")
        if enviar and omitidas and filtro.registrar(omitidas, MOTIVO_INVALIDA, False, id_proyecto=id_proyecto):
            anotar(cnx, id_proyecto, f"{SEGUIMIENTO_INVALIDO} ({', '.join(omitidas)})")
        cnx.commit()
        return "sin correo válido"

    if not enviar:
        print(f"IdProyecto={id_proyecto}: se enviaría a {', '.join(destinos)} | {proyecto.NombreProyecto}")
        return "simulado"

    # El comentario se graba sin confirmar, se envía y se confirma. Si el envío falla se deshace; si el proceso se
    # corta después, los proyectos anteriores ya quedaron guardados y no se repiten.
    anotar(cnx, id_proyecto, SEGUIMIENTO)
    try:
        rechazadas = envio_correo(destinos, proyecto.NombreProyecto)
    except ClienteRechazado as e:
        cnx.rollback()
        print(f"IdProyecto={id_proyecto}: no se envía, el servidor de correo rechazó la dirección")
        filtro.registrar_rechazadas(e.args[0], id_proyecto=id_proyecto)
        cnx.commit()
        return "rechazado"
    try:
        cnx.commit()
    except Exception as e:
        raise RegistroFallido(f"IdProyecto={id_proyecto}: el correo SALIÓ pero no quedó registrado ({e}). Agregar a "
                              f"mano en su seguimiento: {SEGUIMIENTO}") from e
    print(f"IdProyecto={id_proyecto}: enviado a {', '.join(destinos)}")

    filtro.registrar(omitidas, MOTIVO_INVALIDA, True, id_proyecto=id_proyecto)
    filtro.registrar_rechazadas(rechazadas, id_proyecto=id_proyecto)
    cnx.commit()
    return "enviado"


def main() -> int:
    enviar = "--enviar" in sys.argv[1:]
    if enviar and not ACTIVACION_APROBADA:
        print("Activación pendiente de aprobación: no se envía nada")
        return 1
    print(f"--- {datetime.now():%Y-%m-%d %H:%M:%S} {'ENVÍO' if enviar else 'SIMULACIÓN'}")

    candado = open(os.path.abspath(__file__), encoding="utf-8")
    try:
        fcntl.flock(candado, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        candado.close()
        print("Ya hay otra ejecución en curso")
        return 1

    try:
        hoy = hoy_chile()
        if not es_habil(hoy):
            print("Hoy no es día hábil")
            return 0
        marcados = proyectos_marcados()
        if not marcados:
            print("No hay proyectos marcados")
            return 0

        with get_db_connection() as cnx:
            filtro = Destinatarios(cnx, "datos_facturacion")
            total, errores = {}, 0
            for id_proyecto in marcados:
                try:
                    resultado = procesar(cnx, filtro, id_proyecto, hoy, enviar)
                    total[resultado] = total.get(resultado, 0) + 1
                except RegistroFallido:
                    raise  # la base no está guardando: seguir enviando repetiría correos
                except Exception as e:
                    cnx.rollback()
                    errores += 1
                    print(f"Error procesando IdProyecto={id_proyecto}: {e}")
            resumen = [f"{r}: {n}" for r, n in total.items()] + ([f"errores: {errores}"] if errores else [])
            print("Término Normal |", ", ".join(resumen))
            return 1 if errores else 0
    except Exception as err:
        print(f"Error general: {err}")
        return 1
    finally:
        candado.close()


if __name__ == "__main__":
    raise SystemExit(main())
