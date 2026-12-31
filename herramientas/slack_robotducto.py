#!/usr/bin/env python3
"""Puente entre el canal privado #robotducto de Slack y la sesión de Claude Code encargada de los jobs.

Solo entrega instrucciones de Pablo Valenzuela (U0CCK09CPEZ); las de cualquier otra persona, bot o integración
no llegan a la sesión. A diferencia de slack_mantencion.py (#ductosistema), nunca ejecuta Claude por su cuenta:
si la sesión no está escuchando, la instrucción queda guardada en .slack/robotducto/ hasta que vuelva.

    slack_robotducto.py                       # servicio permanente (herramientas/robotducto-slack.service)
    slack_robotducto.py --verificar           # revisa el token y el acceso al canal
    slack_robotducto.py --escuchar            # lo usa la sesión: espera una instrucción o cancelación, la imprime y termina
    slack_robotducto.py --responder TS < txt  # lo usa la sesión: publica la respuesta en el hilo

Las instrucciones se entregan de a una: mientras haya una sin responder, --escuchar solo avisa cancelaciones.
Si la sesión que la tomó se cerró, se vuelve a entregar con "retomada": true.
En Slack, Pablo puede escribir "estado" o "cancelar"; responder en un hilo entrega el mensaje con el mismo "hilo".

El token es el de slack_mantencion.py (~/.config/sistemaducto/slack.env). El bot debe estar invitado al canal.
"""
import html
import json
import sys
import time
from pathlib import Path

import slack_mantencion as base

CANAL = "C0D1ER7H2EQ"
AUTORIZADO = "U0CCK09CPEZ"   # Pablo Valenzuela, único autorizado
CARPETA = base.PROYECTO / ".slack" / "robotducto"
ESTADO = CARPETA / "estado.json"
LATIDO = CARPETA / "escuchando"
INTERVALO = 10


def leer(ruta):
    return json.loads(ruta.read_text(encoding="utf-8"))


def guardar(ruta, datos):
    base.escribir(ruta, json.dumps(datos, ensure_ascii=False))


def archivos(extension):
    return sorted(CARPETA.glob(f"*.{extension}"), key=lambda r: float(r.stem))


def vivo(pid):
    return bool(pid) and Path(f"/proc/{pid}").exists()


# -------------------------------------------------------------------- Lado de la sesión
def escuchar():
    CARPETA.mkdir(parents=True, exist_ok=True)
    claude = base.proceso_claude()
    if not claude:
        raise RuntimeError("--escuchar debe ejecutarse desde una sesión de Claude Code")
    while vivo(claude):
        LATIDO.touch()
        for ruta in archivos("cancelada"):
            ruta.unlink()
            return print(json.dumps({"cancelada": ruta.stem}), flush=True)
        tomadas = archivos("tomada")
        for ruta in tomadas:
            datos = leer(ruta)
            if not vivo(datos.get("pid")):
                datos.update(pid=claude, retomada=True)
                guardar(ruta, datos)
                return print(json.dumps(datos, ensure_ascii=False), flush=True)
        if not tomadas:
            for ruta in archivos("pendiente"):
                datos = {**leer(ruta), "pid": claude}
                try:
                    ruta.rename(ruta.with_suffix(".tomada"))
                except FileNotFoundError:
                    continue  # se canceló justo antes
                guardar(ruta.with_suffix(".tomada"), datos)
                return print(json.dumps(datos, ensure_ascii=False), flush=True)
        time.sleep(2)


def responder(ts):
    tomada = CARPETA / f"{ts}.tomada"
    if not tomada.exists():
        raise RuntimeError(f"La instrucción {ts} no está esperando respuesta (cancelada o ya respondida)")
    texto = sys.stdin.read().strip()
    if not texto:
        raise RuntimeError("La respuesta está vacía")
    guardar(CARPETA / f"{ts}.respuesta", {"hilo": leer(tomada)["hilo"], "texto": texto})
    tomada.unlink()


# -------------------------------------------------------------------- Servicio
class Puente:
    def __init__(self, token):
        self.token = token
        self.estado = leer(ESTADO) if ESTADO.exists() else {"ultimo_ts": "", "hilos": {}}

    def api(self, metodo, **parametros):
        return base.api(self.token, metodo, channel=CANAL, **parametros)

    def decir(self, texto, hilo):
        for parte in base.trozos(texto):
            self.api("chat.postMessage", text=parte, thread_ts=hilo, unfurl_links="false", unfurl_media="false")

    def avisar(self, texto, hilo):
        """Mensaje de cortesía: si falla no debe impedir que la instrucción se entregue."""
        try:
            self.decir(texto, hilo)
        except Exception as e:
            base.registrar(f"No se pudo publicar en Slack: {e}")

    def reaccion(self, nombre, ts):
        try:
            self.api("reactions.add", name=nombre, timestamp=ts)
        except Exception:
            pass

    def sesion_activa(self):
        """La sesión escucha ahora o está trabajando en una instrucción."""
        if any(vivo(leer(r).get("pid")) for r in archivos("tomada")):
            return True
        return LATIDO.exists() and time.time() - LATIDO.stat().st_mtime < base.SEGUNDOS_LATIDO

    def mensajes(self, metodo, **parametros):
        """Todos los mensajes nuevos, del más antiguo al más reciente."""
        todos, cursor = [], ""
        while True:
            datos = self.api(metodo, limit=100, cursor=cursor, **parametros)
            todos += datos.get("messages", [])
            cursor = (datos.get("response_metadata") or {}).get("next_cursor", "")
            if not cursor:
                return sorted(todos, key=lambda m: float(m["ts"]))

    def revisar(self):
        if not self.estado["ultimo_ts"]:
            self.estado["ultimo_ts"] = f"{time.time():.6f}"  # no se atiende lo escrito antes de instalar
            return guardar(ESTADO, self.estado)
        for m in self.mensajes("conversations.history", oldest=self.estado["ultimo_ts"]):
            self.recibir(m, m["ts"])
            self.estado["ultimo_ts"] = m["ts"]
            guardar(ESTADO, self.estado)
        limite = time.time() - base.DIAS_HILO * 86400
        self.estado["hilos"] = {h: v for h, v in self.estado["hilos"].items() if float(v) >= limite}
        for hilo in list(self.estado["hilos"]):
            for m in self.mensajes("conversations.replies", ts=hilo, oldest=self.estado["hilos"][hilo]):
                if float(m["ts"]) > float(self.estado["hilos"][hilo]):
                    self.recibir(m, hilo)
                    self.estado["hilos"][hilo] = m["ts"]
                    guardar(ESTADO, self.estado)

    def recibir(self, m, hilo):
        if m.get("bot_id") or m.get("subtype") not in (None, "file_share"):
            return
        ts, texto = m["ts"], html.unescape(m.get("text") or "").strip()
        if m.get("user") != AUTORIZADO:
            base.registrar(f"Mensaje ignorado de un usuario no autorizado ({m.get('user')})")
            return
        palabra = texto.lower().strip(" .!¡")
        if palabra == "estado":
            return self.avisar(self.informe(), hilo)
        if palabra in ("cancelar", "cancela", "detener"):
            return self.avisar(self.cancelar(), hilo)
        adjuntos = [a.get("name", "archivo") for a in m.get("files", [])]
        if not texto and not adjuntos:
            return
        antes = len(archivos("pendiente")) + len(archivos("tomada"))
        guardar(CARPETA / f"{ts}.pendiente", {"ts": ts, "hilo": hilo, "usuario": AUTORIZADO, "texto": texto,
                                              "adjuntos": adjuntos})
        self.estado["hilos"].setdefault(hilo, ts)
        base.registrar(f"Instrucción recibida {ts} (hilo {hilo})")
        self.reaccion("eyes", ts)
        if not self.sesion_activa():
            aviso = "Recibido. La sesión de jobs no está abierta en este momento; la instrucción queda guardada y se atenderá cuando vuelva."
        elif antes:
            aviso = f"Recibido. Hay {antes} instrucción(es) antes; la atiendo cuando termine(n)."
        else:
            aviso = "Recibido, me pongo a trabajar."
        if adjuntos:
            aviso += " Los archivos adjuntos no se descargan: solo llega el texto y el nombre."
        self.avisar(aviso, hilo)

    def informe(self):
        lineas = ["Sesión de jobs: " + ("activa." if self.sesion_activa() else "cerrada; lo que llegue queda guardado.")]
        lineas += [f"*En curso:* {leer(r)['texto'][:200]}" for r in archivos("tomada")]
        lineas += [f"En cola: {leer(r)['texto'][:200]}" for r in archivos("pendiente")]
        return "\n".join(lineas if len(lineas) > 1 else lineas + ["Sin instrucciones pendientes."])

    def cancelar(self):
        """Cancela la que está en curso o, si no hay, la primera en cola."""
        for ruta in archivos("tomada"):
            ruta.rename(ruta.with_suffix(".cancelada"))
            return "Aviso a la sesión que se detenga. Lo que ya se haya cambiado o desplegado queda como está."
        for ruta in archivos("pendiente"):
            ruta.unlink(missing_ok=True)
            return "Retirada de la cola la instrucción que estaba esperando."
        return "No hay instrucciones en curso ni en cola."

    def publicar(self):
        for ruta in archivos("respuesta"):
            datos = leer(ruta)
            self.decir(datos["texto"], datos["hilo"])
            ruta.unlink()
            self.reaccion("white_check_mark", ruta.stem)
            base.registrar(f"Respuesta publicada {ruta.stem}")


def main():
    if "--escuchar" in sys.argv:
        return escuchar()
    if "--responder" in sys.argv:
        return responder(sys.argv[sys.argv.index("--responder") + 1])
    token = base.leer_config().get("SLACK_BOT_TOKEN")
    if not token:
        raise RuntimeError(f"Falta SLACK_BOT_TOKEN en {base.CONFIG}")
    CARPETA.mkdir(parents=True, exist_ok=True)
    puente = Puente(token)
    if "--verificar" in sys.argv:
        yo = base.api(token, "auth.test")["user"]
        try:
            puente.api("conversations.history", limit=1)
        except RuntimeError as e:
            raise RuntimeError(f"{e}. Falta invitar al bot en #robotducto: /invite @{yo}")
        return print(f"Bot {yo} con acceso a #robotducto. Único autorizado: {AUTORIZADO} (Pablo Valenzuela).")
    base.registrar(f"Atendiendo #robotducto ({CANAL}) cada {INTERVALO} s; único autorizado {AUTORIZADO}")
    ultimo_error = ""
    while True:
        error = ""
        for paso in (puente.revisar, puente.publicar):
            try:
                paso()
            except Exception as e:
                error = f"Error en {paso.__name__}: {e}"
                if error != ultimo_error:   # no repetir el mismo error cada 10 s
                    base.registrar(error)
        ultimo_error = error
        time.sleep(INTERVALO)


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as e:
        sys.exit(f"Error: {e}")
