#!/usr/bin/env python3
"""Mantenciones de sistemaducto pedidas por Slack. Solo biblioteca estándar.

Corre como servicio permanente en ubuntu-dev (ver herramientas/sistemaducto-slack.service). Revisa el canal
cada pocos segundos y, por cada mensaje de un usuario autorizado:

1. Responde en el hilo que lo recibió.
2. Ejecuta Claude Code sin terminal en la carpeta del proyecto, con el mensaje como instrucción. Claude carga
   CLAUDE.md, la memoria del proyecto y el historial, igual que en una sesión normal.
3. Publica el resultado en el hilo (y en el canal) cuando termina.

Una respuesta dentro del hilo continúa la misma conversación de Claude (para aclarar, corregir o pedir el
siguiente paso). Un mensaje nuevo en el canal empieza una conversación nueva. Las instrucciones se atienden de
a una, en orden de llegada.

Palabras que atiende el script mismo (en el canal o en un hilo), sin pasar por Claude:
    estado      qué está haciendo y qué hay en cola
    cancelar    detiene la mantención en curso

Configuración (fuera del repositorio): ~/.config/sistemaducto/slack.env
    SLACK_BOT_TOKEN=xoxb-...
    SLACK_CHANNEL_ID=C0CSW50CZFB
    SLACK_USUARIOS=U0CCS5N82JD        # ids de Slack autorizados a dar instrucciones, separados por coma
    CLAUDE_PERMISOS=bypassPermissions # modo de permisos de Claude Code (ver más abajo)
    SLACK_INTERVALO=10                # opcional, segundos entre revisiones
    CLAUDE_MINUTOS=90                 # opcional, tiempo máximo por instrucción
    CLAUDE_MODELO=                    # opcional, modelo de Claude Code

Permisos del bot en Slack: chat:write, groups:history (canal privado; channels:history si fuera público) y,
opcional, reactions:write. El bot debe estar invitado al canal (/invite @nombre-del-bot).

Seguridad: quien pueda escribir en el canal como un usuario autorizado puede hacer en este equipo todo lo que
hace Claude Code (base de producción, despliegue al VPS). Por eso SLACK_USUARIOS es obligatorio y los mensajes
de cualquier otro usuario, bot o integración se ignoran. Con CLAUDE_PERMISOS=bypassPermissions Claude trabaja
sin pedir confirmación, que es lo necesario para desplegar sin nadie frente a la terminal; con acceptEdits solo
edita archivos y los comandos que requieran permiso fallan.

Sesión abierta: si una sesión interactiva de Claude Code está escuchando (--escuchar), las instrucciones se le
entregan a ella por .slack/buzon/ en vez de abrir una conversación sin terminal, y su respuesta se publica en el
hilo igual que siempre. Si nadie escucha, el script las atiende solo.
    slack_mantencion.py --escuchar             # espera la próxima instrucción (o cancelación), la imprime y termina
    slack_mantencion.py --responder TS < texto # entrega la respuesta final de la instrucción TS

Uso manual:
    slack_mantencion.py --verificar     # revisa la configuración, el token y el acceso al canal, y termina
    slack_mantencion.py --una-vez       # un ciclo: atiende lo que haya pendiente y termina
"""
import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

PROYECTO = Path(__file__).resolve().parent.parent
CARPETA = PROYECTO / ".slack"
ESTADO = CARPETA / "estado.json"
CONFIG = Path(os.environ.get("SLACK_MANTENCION_CONFIG", Path.home() / ".config/sistemaducto/slack.env"))
BUZON = CARPETA / "buzon"
LATIDO = BUZON / "escuchando"   # su fecha de modificación indica que hay una sesión escuchando
SEGUNDOS_LATIDO = 90   # sin latido por más de esto, la sesión se da por cerrada
DIAS_HILO = 7          # los hilos se siguen revisando por respuestas durante estos días
LARGO_MENSAJE = 3500   # Slack corta los mensajes muy largos: se parten en trozos
MODOS = ("acceptEdits", "auto", "bypassPermissions", "dontAsk", "plan")

INDICACIONES = """Esta instrucción llegó por Slack (canal #ductosistema) de {autor}; no hay nadie frente a la \
terminal. Trabaja de forma autónoma siguiendo CLAUDE.md y la memoria del proyecto. Si falta una decisión que \
solo el usuario puede tomar, no la supongas: termina y pregunta, y el usuario responderá en el hilo. Tu \
respuesta final se publica tal cual en Slack: en español, breve, con el resultado primero (qué quedó hecho, \
qué se desplegó, qué falta), en texto simple con *negrita* de Slack y sin tablas ni encabezados.

Instrucción:
{texto}"""


def registrar(texto):
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {texto}", flush=True)


def leer_config():
    datos = {}
    if CONFIG.exists():
        for linea in CONFIG.read_text(encoding="utf-8").splitlines():
            if "=" in linea and not linea.strip().startswith("#"):
                clave, valor = linea.split("=", 1)
                datos[clave.strip()] = valor.split(" #")[0].strip().strip('"').strip("'")
    return datos


def validar_config(config):
    faltan = [c for c in ("SLACK_BOT_TOKEN", "SLACK_CHANNEL_ID", "SLACK_USUARIOS") if not config.get(c)]
    if faltan:
        raise RuntimeError(f"Falta {', '.join(faltan)} en {CONFIG}")
    if config.get("CLAUDE_PERMISOS", "bypassPermissions") not in MODOS:
        raise RuntimeError(f"CLAUDE_PERMISOS debe ser uno de: {', '.join(MODOS)}")
    if not ruta_claude():
        raise RuntimeError("No se encuentra el comando claude (Claude Code)")


def ruta_claude():
    return shutil.which("claude") or next(
        (str(p) for p in (Path.home() / ".local/bin/claude", Path("/usr/local/bin/claude")) if p.exists()), None)


def leer_estado():
    if ESTADO.exists():
        return json.loads(ESTADO.read_text(encoding="utf-8"))
    return {"ultimo_ts": "", "hilos": {}, "yo": ""}


def guardar_estado(estado):
    CARPETA.mkdir(exist_ok=True)
    temporal = ESTADO.with_suffix(".tmp")
    temporal.write_text(json.dumps(estado, ensure_ascii=False, indent=1), encoding="utf-8")
    temporal.replace(ESTADO)


def api(token, metodo, **parametros):
    cuerpo = urllib.parse.urlencode({k: v for k, v in parametros.items() if v not in (None, "")}).encode()
    peticion = urllib.request.Request(f"https://slack.com/api/{metodo}", data=cuerpo,
                                      headers={"Authorization": f"Bearer {token}"})
    for intento in range(3):
        try:
            with urllib.request.urlopen(peticion, timeout=30) as respuesta:
                datos = json.loads(respuesta.read().decode())
            break
        except urllib.error.HTTPError as e:
            if e.code != 429 or intento == 2:
                raise
            time.sleep(int(e.headers.get("Retry-After", "5")) + 1)  # Slack pide esperar
    if not datos.get("ok"):
        raise RuntimeError(f"Slack {metodo}: {datos.get('error')}")
    return datos


def trozos(texto, largo=LARGO_MENSAJE):
    """Parte un texto largo en mensajes, cortando en saltos de línea cuando se puede."""
    texto = texto.strip() or "(sin texto)"
    partes = []
    while len(texto) > largo:
        corte = texto.rfind("\n", 0, largo)
        corte = corte if corte > largo // 2 else largo
        partes.append(texto[:corte].rstrip())
        texto = texto[corte:].lstrip("\n")
    return partes + [texto]


# -------------------------------------------------------------------- Sesión abierta (buzón)
def hay_sesion():
    try:
        return time.time() - LATIDO.stat().st_mtime < SEGUNDOS_LATIDO
    except FileNotFoundError:
        return False


def escribir(ruta, texto):
    temporal = ruta.with_name(ruta.name + ".tmp")
    temporal.write_text(texto, encoding="utf-8")
    temporal.replace(ruta)


def proceso_claude():
    """Pid del Claude Code que lanzó este comando, para dejar de escuchar si se cierra."""
    pid = os.getppid()
    while pid > 1:
        if b"claude" in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[0]:
            return pid
        pid = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
    return None


def escuchar():
    """Espera la próxima instrucción o cancelación, la imprime en una línea JSON y termina."""
    BUZON.mkdir(parents=True, exist_ok=True)
    claude = proceso_claude()
    while claude is None or Path(f"/proc/{claude}").exists():
        LATIDO.touch()
        for ruta in sorted(BUZON.glob("*.cancelada")):
            ruta.unlink()
            return print(json.dumps({"cancelada": ruta.stem}), flush=True)
        for ruta in sorted(BUZON.glob("*.pendiente")):
            tomada = ruta.with_suffix(".tomada")
            try:
                ruta.rename(tomada)
            except FileNotFoundError:
                continue  # el servicio la retiró justo antes
            return print(tomada.read_text(encoding="utf-8"), flush=True)
        time.sleep(2)


def responder(ts):
    if not (BUZON / f"{ts}.tomada").exists():
        raise RuntimeError(f"La instrucción {ts} ya no está esperando respuesta (cancelada, vencida o respondida)")
    texto = sys.stdin.read().strip()
    if not texto:
        raise RuntimeError("La respuesta está vacía")
    escribir(BUZON / f"{ts}.respuesta", texto)


class Puente:
    def __init__(self, config):
        self.config = config
        self.token = config["SLACK_BOT_TOKEN"]
        self.canal = config["SLACK_CHANNEL_ID"]
        self.autorizados = {u.strip() for u in config["SLACK_USUARIOS"].split(",") if u.strip()}
        self.estado = leer_estado()
        self.cola = queue.Queue()
        self.candado = threading.Lock()   # protege self.estado y self.actual
        self.actual = None                # {'hilo', 'texto', 'inicio', 'proceso', 'cancelada'}
        self.en_cola = []                 # textos en espera, solo para informar

    # ---------------------------------------------------------------- Slack
    def decir(self, texto, hilo, al_canal=False):
        partes = trozos(texto)
        for i, parte in enumerate(partes):
            try:
                api(self.token, "chat.postMessage", channel=self.canal, text=parte, thread_ts=hilo,
                    unfurl_links="false", unfurl_media="false",
                    reply_broadcast="true" if al_canal and i == len(partes) - 1 else None)
            except Exception as e:
                registrar(f"No se pudo publicar en Slack: {e}")

    def reaccion(self, nombre, ts):
        try:
            api(self.token, "reactions.add", channel=self.canal, name=nombre, timestamp=ts)
        except Exception:
            pass  # sin el permiso reactions:write simplemente no hay reacción

    def revisar(self):
        """Trae los mensajes nuevos del canal y las respuestas nuevas de los hilos recientes."""
        with self.candado:
            desde = self.estado["ultimo_ts"]
            hilos = dict(self.estado["hilos"])
        if not desde:
            # Primera vez: no se atiende lo que ya estaba escrito en el canal
            desde = f"{time.time():.6f}"
            with self.candado:
                self.estado["ultimo_ts"] = desde
                guardar_estado(self.estado)
            return
        mensajes = api(self.token, "conversations.history", channel=self.canal, oldest=desde, limit=100).get("messages", [])
        for m in sorted(mensajes, key=lambda m: float(m["ts"])):
            self.recibir(m, hilo=m["ts"])
            with self.candado:
                self.estado["ultimo_ts"] = max(self.estado["ultimo_ts"], m["ts"], key=float)
        limite = time.time() - DIAS_HILO * 86400
        for raiz, datos in hilos.items():
            if float(raiz) < limite:
                continue
            try:
                respuestas = api(self.token, "conversations.replies", channel=self.canal, ts=raiz,
                                 oldest=datos.get("visto") or raiz, limit=100).get("messages", [])
            except RuntimeError as e:
                registrar(f"Hilo {raiz}: {e}")
                continue
            for r in sorted(respuestas, key=lambda m: float(m["ts"])):
                if float(r["ts"]) <= float(datos.get("visto") or raiz):
                    continue
                self.recibir(r, hilo=raiz)
                with self.candado:
                    self.estado["hilos"][raiz]["visto"] = r["ts"]
        with self.candado:
            self.estado["hilos"] = {h: d for h, d in self.estado["hilos"].items() if float(h) >= limite}
            guardar_estado(self.estado)

    def recibir(self, mensaje, hilo):
        """Decide qué hacer con un mensaje: ignorarlo, atender una palabra del script o encolarlo para Claude."""
        usuario, texto = mensaje.get("user"), (mensaje.get("text") or "").strip()
        if mensaje.get("subtype") or mensaje.get("bot_id") or usuario == self.estado.get("yo") or not texto:
            return
        if usuario not in self.autorizados:
            registrar(f"Mensaje ignorado de un usuario no autorizado ({usuario})")
            return self.decir("No atiendo este mensaje: tu usuario no está autorizado para dar instrucciones de "
                              "mantención en este canal.", hilo)
        palabra = texto.lower().strip(" .!¡")
        if palabra == "estado":
            return self.decir(self.informe(), hilo)
        if palabra in ("cancelar", "cancela", "detener"):
            return self.decir(self.cancelar(), hilo)
        with self.candado:
            self.estado["hilos"].setdefault(hilo, {"visto": mensaje["ts"], "sesion": ""})
            self.en_cola.append(texto)
            esperando = len(self.en_cola) - 1 + (1 if self.actual else 0)
            guardar_estado(self.estado)
        self.reaccion("eyes", mensaje["ts"])
        self.decir("Recibido, me pongo a trabajar." if not esperando else
                   f"Recibido. Hay {esperando} mantención(es) antes; la atiendo cuando termine(n).", hilo)
        self.cola.put({"hilo": hilo, "ts": mensaje["ts"], "texto": texto, "usuario": usuario})
        registrar(f"Instrucción recibida (hilo {hilo}): {texto[:120]!r}")

    def informe(self):
        with self.candado:
            if not self.actual and not self.en_cola:
                return "Sin mantenciones en curso. Escribe la instrucción en el canal y la atiendo."
            lineas = []
            if self.actual:
                minutos = int((time.time() - self.actual["inicio"]) / 60)
                lineas.append(f"*Trabajando* hace {minutos} min en: {self.actual['texto'][:200]}")
            lineas += [f"En cola: {t[:200]}" for t in self.en_cola]
            return "\n".join(lineas)

    def cancelar(self):
        with self.candado:
            if not self.actual:
                return "No hay ninguna mantención en curso."
            self.actual["cancelada"] = True
            proceso = self.actual["proceso"]
            tomada = BUZON / f"{self.actual['ts']}.tomada"
        if tomada.exists():
            escribir(tomada.with_suffix(".cancelada"), "")
        if proceso and proceso.poll() is None:
            os.killpg(proceso.pid, signal.SIGTERM)
        return "Cancelando la mantención en curso. Lo que ya se haya cambiado o desplegado queda como está."

    # ---------------------------------------------------------------- Claude Code
    def trabajar(self):
        """Hilo de trabajo: atiende las instrucciones de a una."""
        while True:
            tarea = self.cola.get()
            try:
                self.atender(tarea)
            except Exception as e:
                registrar(f"Error atendiendo la instrucción: {e}")
                self.decir(f":x: No pude atender la instrucción: {e}", tarea["hilo"], al_canal=True)
            finally:
                with self.candado:
                    self.actual = None
                self.cola.task_done()

    def atender_en_sesion(self, tarea, sesion_previa):
        """Entrega la instrucción a la sesión que escucha y publica su respuesta. False si nadie la tomó."""
        hilo, ts = tarea["hilo"], tarea["ts"]
        pendiente, tomada, respuesta = (BUZON / f"{ts}.{e}" for e in ("pendiente", "tomada", "respuesta"))
        escribir(pendiente, json.dumps({"ts": ts, "hilo": hilo, "usuario": tarea["usuario"], "texto": tarea["texto"],
                                        "sesion_previa": sesion_previa}, ensure_ascii=False))
        registrar(f"Instrucción entregada a la sesión abierta (hilo {hilo})")
        minutos = int(self.config.get("CLAUDE_MINUTOS", "90"))
        limite = time.time() + minutos * 60
        texto = ""
        while True:
            with self.candado:
                cancelada = self.actual["cancelada"]
            if cancelada:
                aviso, marca = ":octagonal_sign: *Mantención cancelada.*", "octagonal_sign"
                break
            if respuesta.exists():
                duracion = int((time.time() - self.actual["inicio"]) / 60)
                texto = respuesta.read_text(encoding="utf-8")
                aviso, marca = f":white_check_mark: *Listo* ({duracion} min)", "white_check_mark"
                break
            if not hay_sesion():
                try:
                    pendiente.rename(pendiente.with_suffix(".retirada"))
                except FileNotFoundError:
                    aviso, marca = (":warning: *La sesión que atendía esto se cerró.* Puede haber quedado a medias; "
                                    "responde en este hilo para retomarlo."), "warning"
                    break
                pendiente.with_suffix(".retirada").unlink()
                registrar(f"Nadie tomó la instrucción (hilo {hilo}); la atiende el script")
                return False
            if time.time() > limite:
                aviso, marca = f":warning: *Se cumplió el tiempo máximo ({minutos} min).* Puede haber quedado a medias.", "warning"
                break
            time.sleep(1)
        for ruta in (pendiente, tomada, respuesta):
            ruta.unlink(missing_ok=True)
        self.decir(f"{aviso}\n{texto}".strip(), hilo, al_canal=True)
        self.reaccion(marca, ts)
        registrar(f"Instrucción terminada en la sesión abierta (hilo {hilo}, {marca})")
        return True

    def atender(self, tarea):
        hilo = tarea["hilo"]
        with self.candado:
            if tarea["texto"] in self.en_cola:
                self.en_cola.remove(tarea["texto"])
            sesion = self.estado["hilos"].get(hilo, {}).get("sesion", "")
            self.actual = {"hilo": hilo, "ts": tarea["ts"], "texto": tarea["texto"], "inicio": time.time(), "proceso": None,
                           "cancelada": False}
        if hay_sesion() and self.atender_en_sesion(tarea, sesion):
            return
        orden = [ruta_claude(), "-p", "--output-format", "json",
                 "--permission-mode", self.config.get("CLAUDE_PERMISOS", "bypassPermissions")]
        if self.config.get("CLAUDE_MODELO"):
            orden += ["--model", self.config["CLAUDE_MODELO"]]
        if sesion:
            orden += ["--resume", sesion]
        instruccion = INDICACIONES.format(autor=f"<@{tarea['usuario']}>", texto=tarea["texto"])
        minutos = int(self.config.get("CLAUDE_MINUTOS", "90"))
        entorno = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "ANTHROPIC_"))}
        proceso = subprocess.Popen(orden, cwd=PROYECTO, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, env=entorno, start_new_session=True)
        with self.candado:
            self.actual["proceso"] = proceso
        try:
            salida, errores = proceso.communicate(instruccion, timeout=minutos * 60)
            vencida = False
        except subprocess.TimeoutExpired:
            os.killpg(proceso.pid, signal.SIGTERM)
            salida, errores = proceso.communicate()
            vencida = True
        with self.candado:
            cancelada = self.actual["cancelada"]
        duracion = int((time.time() - self.actual["inicio"]) / 60)
        try:
            datos = json.loads(salida) if salida.strip() else {}
        except json.JSONDecodeError:
            datos = {"result": salida}
        if isinstance(datos, list):  # algunas versiones entregan la lista de eventos: el último es el resultado
            datos = next((d for d in reversed(datos) if isinstance(d, dict) and d.get("type") == "result"), {})
        if datos.get("session_id"):
            with self.candado:
                self.estado["hilos"].setdefault(hilo, {"visto": tarea["ts"], "sesion": ""})["sesion"] = datos["session_id"]
                guardar_estado(self.estado)
        texto = (datos.get("result") or "").strip()
        if cancelada:
            aviso, marca = ":octagonal_sign: *Mantención cancelada.*", "octagonal_sign"
        elif vencida:
            aviso, marca = f":warning: *Se cumplió el tiempo máximo ({minutos} min) y la detuve.* Puede haber quedado a medias.", "warning"
        elif proceso.returncode != 0 or datos.get("is_error") or not texto:
            aviso, marca = ":x: *La mantención terminó con error.*", "x"
            texto = texto or (errores or "").strip()[-1500:] or f"Claude Code terminó con código {proceso.returncode} y sin respuesta."
        else:
            aviso, marca = f":white_check_mark: *Listo* ({duracion} min)", "white_check_mark"
        self.decir(f"{aviso}\n{texto}".strip(), hilo, al_canal=True)
        self.reaccion(marca, tarea["ts"])
        registrar(f"Instrucción terminada (hilo {hilo}, {duracion} min, código {proceso.returncode}, sesión {datos.get('session_id', '')})")


def main():
    if "--escuchar" in sys.argv:
        return escuchar()
    if "--responder" in sys.argv:
        return responder(sys.argv[sys.argv.index("--responder") + 1])
    config = leer_config()
    validar_config(config)
    puente = Puente(config)
    yo = api(puente.token, "auth.test")
    puente.estado["yo"] = yo.get("user_id", "")
    if "--verificar" in sys.argv:
        canal = api(puente.token, "conversations.info", channel=puente.canal)["channel"]
        api(puente.token, "conversations.history", channel=puente.canal, limit=1)
        print(f"Bot: {yo.get('user')} en {yo.get('team')}. Canal: #{canal.get('name')} (miembro: {canal.get('is_member')}).")
        print(f"Usuarios autorizados: {', '.join(sorted(puente.autorizados))}. Permisos de Claude: "
              f"{config.get('CLAUDE_PERMISOS', 'bypassPermissions')}. Claude Code: {ruta_claude()}")
        return
    for ruta in BUZON.glob("[0-9]*"):
        ruta.unlink()  # restos de una ejecución anterior
    threading.Thread(target=puente.trabajar, daemon=True).start()
    intervalo = int(config.get("SLACK_INTERVALO", "10"))
    registrar(f"Atendiendo el canal {puente.canal} como {yo.get('user')} (cada {intervalo} s)")
    while True:
        try:
            puente.revisar()
        except Exception as e:
            registrar(f"Error revisando el canal: {e}")
        if "--una-vez" in sys.argv:
            puente.cola.join()
            return
        time.sleep(intervalo)


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as e:
        sys.exit(f"Error: {e}")
