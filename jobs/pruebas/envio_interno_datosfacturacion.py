"""Prueba controlada: envía UN correo con la plantilla de correo_datosfacturacion.py solo a direcciones internas.

No consulta la base ni la API, no lee contactos de clientes y no anota nada en el seguimiento. El nombre del proyecto
se escribe a mano. Solo acepta direcciones @ductoproyectos.cl y reemplaza también las copias.

    python envio_interno_datosfacturacion.py --para X@ductoproyectos.cl [--cc Y@ductoproyectos.cl] --proyecto "NOMBRE"
    ... --confirmar     # sin esto solo muestra lo que enviaría
"""
import argparse
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import correo_datosfacturacion as job  # noqa: E402

DOMINIO = "@ductoproyectos.cl"


def main(args=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--para", required=True)
    p.add_argument("--cc", action="append", default=[])
    p.add_argument("--proyecto", default="PROYECTO DE PRUEBA")
    p.add_argument("--confirmar", action="store_true")
    a = p.parse_args(args)
    for correo in [a.para, *a.cc]:
        if not correo.lower().endswith(DOMINIO) or correo.count("@") != 1 or any(x in correo for x in ",; \r\n"):
            print(f"Dirección no permitida: {correo}. Solo se acepta {DOMINIO}")
            return 1
    job.CC = list(a.cc)
    job.ASUNTO = "[PRUEBA INTERNA] " + job.ASUNTO
    print(f"Para: {a.para} | CC: {', '.join(a.cc) or '(ninguna)'} | Asunto: {job.ASUNTO.format(proyecto=a.proyecto)}")
    if not a.confirmar:
        print("No se envió nada: falta --confirmar")
        return 0
    rechazadas = job.envio_correo([a.para], a.proyecto)
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} aceptado por el servidor de correo; rechazadas: {rechazadas or 'ninguna'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
