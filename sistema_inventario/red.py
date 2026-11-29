# red.py
# capa de comunicación entre nodos. es la evolución del primer entregable (nodos.py):
# sockets tcp + mensajes json + ack, usando la lista de nodos de config.json.
#
# mejoras respecto al entregable 1:
#   - cada mensaje viaja como una sola línea json terminada en salto de línea, así se pueden
#     mandar mensajes de cualquier tamaño (el ejemplo solo leía 4096 bytes con recv)
#   - todo envío es petición/respuesta: el receptor siempre contesta (ack o datos)
#   - el servidor atiende cada conexión en su propio hilo y la despacha según su "tipo"
#   - el historial se guarda en formato json lines (una línea por mensaje) para no reescribir
#     todo el archivo en cada mensaje

import collections
import datetime
import json
import os
import socket
import threading

# --- datos de la configuración (se llenan con cargar_configuracion) ---
MI_NODO = None          # nombre de este nodo, por ejemplo "nodo1"
MI_ID = None            # id numérico del nodo; también es el id de su sucursal
NODOS = {}              # nombre -> {"id": int, "ip": str, "puerto": int}
CARPETA_DATOS = None    # carpeta donde viven la base de datos y el historial de este nodo
VERBOSO = True          # si es false no se imprimen los avisos del sistema (el chat sí)

_manejadores = {}               # tipo de mensaje -> función que lo atiende y regresa la respuesta
_observadores_contacto = []     # funciones a las que se avisa cuando un nodo da señales de vida
_candado_historial = threading.Lock()
_candado_pantalla = threading.Lock()

# mensajes muy frecuentes que no se guardan en el historial para no llenarlo de ruido
TIPOS_SIN_HISTORIAL = {"LATIDO", "ESTADO"}


# ---------------------------------------------------------------------------
# configuración
# ---------------------------------------------------------------------------

def cargar_configuracion(ruta, nodo_forzado=None):
    global MI_NODO, MI_ID, NODOS, CARPETA_DATOS
    base = os.path.dirname(os.path.abspath(__file__))
    # si la ruta no existe desde la carpeta actual se busca junto a este archivo
    if not os.path.isabs(ruta) and not os.path.exists(ruta):
        ruta = os.path.join(base, ruta)
    with open(ruta, "r", encoding="utf-8") as archivo:
        config = json.load(archivo)

    puerto_comun = int(config.get("puerto", 5000))
    NODOS = {}
    for nombre, datos in config["nodos"].items():
        NODOS[nombre] = {
            "id": int(datos["id"]),
            "ip": datos["ip"],
            "puerto": int(datos.get("puerto", puerto_comun)),
        }
    if len({datos["id"] for datos in NODOS.values()}) != len(NODOS):
        raise SystemExit(f"[!] Hay ids de nodo repetidos en {ruta}.")

    MI_NODO = nodo_forzado or config.get("hostname")
    if MI_NODO not in NODOS:
        raise SystemExit(f"[!] El nodo '{MI_NODO}' no aparece en {ruta}. Revisa el campo hostname.")
    MI_ID = NODOS[MI_NODO]["id"]

    CARPETA_DATOS = os.path.join(base, "datos")
    os.makedirs(CARPETA_DATOS, exist_ok=True)
    return ruta


def id_de(nodo):
    return NODOS[nodo]["id"]


def nodo_de_id(id_nodo):
    for nombre, datos in NODOS.items():
        if datos["id"] == id_nodo:
            return nombre
    return None


def otros_nodos():
    # todos los nodos menos este, ordenados por id
    return sorted((n for n in NODOS if n != MI_NODO), key=id_de)


def ahora():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def evento(etiqueta, texto):
    # avisos del sistema (elección, consenso, fallas...). se pueden apagar desde el menú
    if VERBOSO:
        with _candado_pantalla:
            print(f"\n  [{etiqueta}] {texto}", flush=True)


# ---------------------------------------------------------------------------
# envío y recepción de mensajes
# ---------------------------------------------------------------------------

def _escribir(conexion, mensaje):
    linea = json.dumps(mensaje, ensure_ascii=False) + "\n"
    conexion.sendall(linea.encode("utf-8"))


def _leer(conexion):
    # lee una línea completa (aunque llegue en varios pedazos) y la convierte de json a dict
    with conexion.makefile("rb") as flujo:
        linea = flujo.readline()
    if not linea:
        return None
    return json.loads(linea.decode("utf-8"))


def enviar(nodo, mensaje, timeout=3.0):
    # manda un mensaje a un nodo y espera su respuesta. regresa el dict de respuesta o none si el
    # nodo no contestó (caído, apagado o tiempo agotado)
    destino = NODOS.get(nodo)
    if destino is None or nodo == MI_NODO:
        return None
    paquete = dict(mensaje)
    paquete.setdefault("origen", MI_NODO)
    paquete.setdefault("fecha", ahora())
    try:
        with socket.create_connection((destino["ip"], destino["puerto"]), timeout=timeout) as conexion:
            conexion.settimeout(timeout)
            _escribir(conexion, paquete)
            respuesta = _leer(conexion)
    except (OSError, ValueError):
        return None
    if not isinstance(respuesta, dict):
        return None
    # si contestó, está vivo: se avisa al detector de fallas
    _avisar_contacto(nodo)
    if paquete.get("tipo") not in TIPOS_SIN_HISTORIAL:
        guardar_historial("enviado", nodo, paquete, respuesta)
    return respuesta


def difundir(nodos, mensaje, timeout=3.0):
    # manda el mismo mensaje a varios nodos en paralelo (un hilo por destino) y junta las
    # respuestas en un dict nodo -> respuesta (o none)
    respuestas = {}

    def tarea(nodo):
        respuestas[nodo] = enviar(nodo, mensaje, timeout)

    hilos = [threading.Thread(target=tarea, args=(n,), daemon=True) for n in nodos]
    for hilo in hilos:
        hilo.start()
    for hilo in hilos:
        hilo.join(timeout + 2)
    return {n: respuestas.get(n) for n in nodos}


# ---------------------------------------------------------------------------
# servidor
# ---------------------------------------------------------------------------

def registrar(tipo, funcion):
    # cada módulo registra aquí los tipos de mensaje que sabe atender
    _manejadores[tipo] = funcion


def al_contactar(funcion):
    _observadores_contacto.append(funcion)


def _avisar_contacto(nodo):
    for funcion in _observadores_contacto:
        funcion(nodo)


def iniciar_servidor():
    servidor = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    servidor.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    # se escucha en todas las interfaces para no depender de que la ip ya esté configurada
    servidor.bind(("0.0.0.0", NODOS[MI_NODO]["puerto"]))
    servidor.listen(64)
    threading.Thread(target=_aceptar_conexiones, args=(servidor,), daemon=True).start()


def _aceptar_conexiones(servidor):
    while True:
        try:
            conexion, _ = servidor.accept()
        except OSError:
            continue
        threading.Thread(target=_atender, args=(conexion,), daemon=True).start()


def _atender(conexion):
    with conexion:
        try:
            conexion.settimeout(10)
            mensaje = _leer(conexion)
        except (OSError, ValueError):
            return
        if not isinstance(mensaje, dict):
            return

        origen = mensaje.get("origen")
        if origen in NODOS and origen != MI_NODO:
            _avisar_contacto(origen)

        tipo = mensaje.get("tipo")
        manejador = _manejadores.get(tipo)
        try:
            if manejador is None:
                respuesta = {"ok": False, "error": f"tipo de mensaje desconocido: {tipo}"}
            else:
                respuesta = manejador(mensaje) or {"ok": True}
        except Exception as error:
            evento("red", f"error al atender {tipo} de {origen}: {error}")
            respuesta = {"ok": False, "error": str(error)}

        # la respuesta funciona como el ack del entregable 1
        respuesta.setdefault("tipo", "ACK")
        respuesta.setdefault("origen", MI_NODO)
        respuesta.setdefault("fecha", ahora())
        if tipo not in TIPOS_SIN_HISTORIAL:
            guardar_historial("recibido", origen, mensaje, respuesta)
        try:
            _escribir(conexion, respuesta)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# historial de mensajes (como el historial.json del entregable 1)
# ---------------------------------------------------------------------------

def _ruta_historial():
    return os.path.join(CARPETA_DATOS, f"historial_{MI_NODO}.jsonl")


def _resumir(datos):
    # la copia completa de la bd no se guarda en el historial porque lo haría enorme
    if isinstance(datos, dict) and "snapshot" in datos:
        datos = dict(datos)
        datos["snapshot"] = "(copia completa de la base de datos omitida)"
    return datos


def guardar_historial(direccion, otro_nodo, mensaje, respuesta=None):
    registro = {
        "fecha": ahora(),
        "direccion": direccion,
        "nodo": otro_nodo,
        "tipo": mensaje.get("tipo"),
        "mensaje": _resumir(mensaje),
        "respuesta": _resumir(respuesta),
    }
    with _candado_historial:
        with open(_ruta_historial(), "a", encoding="utf-8") as archivo:
            archivo.write(json.dumps(registro, ensure_ascii=False) + "\n")


def leer_historial(ultimos=25):
    ruta = _ruta_historial()
    if not os.path.exists(ruta):
        return []
    with _candado_historial:
        with open(ruta, "r", encoding="utf-8") as archivo:
            lineas = collections.deque(archivo, maxlen=ultimos)
    registros = []
    for linea in lineas:
        try:
            registros.append(json.loads(linea))
        except ValueError:
            pass
    return registros


# ---------------------------------------------------------------------------
# mensajería entre sucursales (la funcionalidad original del entregable 1)
# ---------------------------------------------------------------------------

def _al_recibir_chat(mensaje):
    alcance = "broadcast" if mensaje.get("alcance") == "todos" else "privado"
    with _candado_pantalla:
        print(f"\n  [mensaje {alcance}] {mensaje.get('origen')} dice: {mensaje.get('texto')}", flush=True)
    return {"ok": True, "status": "recibido"}


def enviar_chat(destino, texto):
    # destino puede ser "todos" o el nombre de un nodo; regresa {nodo: respuesta o none}
    alcance = "todos" if destino == "todos" else "privado"
    destinos = otros_nodos() if destino == "todos" else [destino]
    return difundir(destinos, {"tipo": "MENSAJE", "texto": texto, "alcance": alcance}, timeout=3.0)


registrar("MENSAJE", _al_recibir_chat)
