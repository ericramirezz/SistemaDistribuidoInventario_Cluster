# red.py
# comunicación entre nodos. es la evolución del primer entregable (nodos.py):
# sockets tcp + mensajes json + respuesta (ack), con la lista de nodos de config.json.
#
# cómo funciona:
#   - cada nodo tiene un servidor tcp escuchando en su puerto
#   - para hablar con otro nodo se abre una conexión, se manda un mensaje json en una línea
#     y se espera la respuesta (también json en una línea). luego se cierra la conexión
#   - cada mensaje tiene un "tipo" (latido, eleccion, preparar, mensaje...). el servidor busca
#     qué función atiende ese tipo y le contesta al emisor con lo que esa función regrese
#
# mejoras respecto al entregable 1:
#   - el ejemplo leía solo 4096 bytes con recv(); aquí se lee hasta el salto de línea, así se
#     pueden mandar mensajes de cualquier tamaño (por ejemplo la copia completa de la bd)
#   - el historial se guarda en un archivo .jsonl (una línea por mensaje), sin reescribirlo todo

import datetime
import json
import os
import socket
import threading
import time

# --- datos de este nodo (se llenan en cargar_configuracion) ---
MI_NODO = None          # nombre de este nodo, por ejemplo "nodo1"
MI_ID = None            # número del nodo; también es el id de su sucursal
NODOS = {}              # nombre -> {"id": 1, "ip": "192.168.122.101", "puerto": 5000}
CARPETA_DATOS = None    # carpeta donde se guardan la bd y el historial

# último momento en que se tuvo noticia de cada nodo (lo usa cluster.py para detectar fallas)
ultimo_contacto = {}    # nombre del nodo -> time.monotonic() del último mensaje o respuesta

_manejadores = {}                        # tipo de mensaje -> función que lo atiende
_candado_historial = threading.Lock()    # evita que dos hilos escriban el historial a la vez
_candado_pantalla = threading.Lock()     # evita que dos avisos se impriman encimados

# los latidos llegan cada segundo y medio; no se guardan para no llenar el historial
TIPOS_SIN_HISTORIAL = ("LATIDO", "ESTADO")


# ---------------------------------------------------------------------------
# configuración
# ---------------------------------------------------------------------------

def cargar_configuracion(ruta, nodo_forzado=None):
    global MI_NODO, MI_ID, NODOS, CARPETA_DATOS
    carpeta_programa = os.path.dirname(os.path.abspath(__file__))
    # si el archivo no está en la carpeta actual, se busca junto al programa
    if not os.path.exists(ruta):
        ruta = os.path.join(carpeta_programa, ruta)
    with open(ruta, encoding="utf-8") as archivo:
        config = json.load(archivo)

    # el puerto puede venir por nodo o uno común para todos
    puerto_comun = config.get("puerto", 5000)
    for nombre, datos in config["nodos"].items():
        NODOS[nombre] = {"id": int(datos["id"]), "ip": datos["ip"],
                         "puerto": int(datos.get("puerto", puerto_comun))}

    # --nodo tiene prioridad; si no se da, se usa el hostname del archivo
    MI_NODO = nodo_forzado or config["hostname"]
    if MI_NODO not in NODOS:
        raise SystemExit(f"[!] El nodo '{MI_NODO}' no aparece en {ruta}. Revisa el campo hostname.")
    MI_ID = NODOS[MI_NODO]["id"]

    CARPETA_DATOS = os.path.join(carpeta_programa, "datos")
    os.makedirs(CARPETA_DATOS, exist_ok=True)


def id_de(nodo):
    return NODOS[nodo]["id"]


def nodo_de_id(id_nodo):
    for nombre, datos in NODOS.items():
        if datos["id"] == id_nodo:
            return nombre
    return None


def otros_nodos():
    # todos los nodos menos este, ordenados por id
    return sorted([n for n in NODOS if n != MI_NODO], key=id_de)


def ahora():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def evento(etiqueta, texto):
    # imprime un aviso del sistema, por ejemplo: [eleccion] nodo4 es el nuevo maestro
    with _candado_pantalla:
        print(f"\n  [{etiqueta}] {texto}", flush=True)


# ---------------------------------------------------------------------------
# envío de mensajes (lado cliente)
# ---------------------------------------------------------------------------

def _escribir(conexion, mensaje):
    linea = json.dumps(mensaje, ensure_ascii=False) + "\n"    # dict -> texto json + fin de línea
    conexion.sendall(linea.encode("utf-8"))                   # sendall manda todos los bytes


def _leer(conexion):
    # lee hasta el salto de línea aunque el mensaje llegue en varios pedazos
    with conexion.makefile("rb") as flujo:
        linea = flujo.readline()
    if not linea:
        return None
    return json.loads(linea.decode("utf-8"))                  # texto json -> dict


def enviar(nodo, mensaje, timeout=3.0):
    # manda un mensaje a un nodo y espera su respuesta.
    # regresa la respuesta (dict) o none si el nodo no contestó (apagado, caído o muy lento)
    if nodo not in NODOS or nodo == MI_NODO:
        return None
    destino = NODOS[nodo]
    paquete = dict(mensaje, origen=MI_NODO, fecha=ahora())    # se agrega quién lo manda y cuándo
    try:
        with socket.create_connection((destino["ip"], destino["puerto"]), timeout=timeout) as conexion:
            conexion.settimeout(timeout)      # tiempo máximo para esperar la respuesta
            _escribir(conexion, paquete)
            respuesta = _leer(conexion)
    except (OSError, ValueError):
        return None                           # no se pudo conectar o la respuesta no era json
    if not isinstance(respuesta, dict):
        return None
    ultimo_contacto[nodo] = time.monotonic()  # contestó: está vivo
    if paquete["tipo"] not in TIPOS_SIN_HISTORIAL:
        guardar_historial("enviado", nodo, paquete, respuesta)
    return respuesta


def difundir(nodos, mensaje, timeout=3.0):
    # manda el mismo mensaje a varios nodos al mismo tiempo (un hilo por nodo).
    # regresa {nodo: respuesta o none}
    respuestas = {}

    def enviar_a(nodo):
        respuestas[nodo] = enviar(nodo, mensaje, timeout)

    hilos = [threading.Thread(target=enviar_a, args=(nodo,), daemon=True) for nodo in nodos]
    for hilo in hilos:
        hilo.start()
    for hilo in hilos:
        hilo.join(timeout + 2)                # se espera a que todos terminen
    return {nodo: respuestas.get(nodo) for nodo in nodos}


# ---------------------------------------------------------------------------
# servidor (lado que recibe)
# ---------------------------------------------------------------------------

def registrar(tipo, funcion):
    # cada módulo dice aquí qué tipos de mensaje atiende, por ejemplo:
    #     red.registrar("latido", ...)  (el tipo real va en mayúsculas)
    _manejadores[tipo] = funcion


def iniciar_servidor():
    servidor = socket.socket(socket.AF_INET, socket.SOCK_STREAM)      # socket tcp
    servidor.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)    # reusar el puerto al reiniciar
    servidor.bind(("0.0.0.0", NODOS[MI_NODO]["puerto"]))              # escuchar en todas las interfaces
    servidor.listen(64)
    threading.Thread(target=_aceptar_conexiones, args=(servidor,), daemon=True).start()


def _aceptar_conexiones(servidor):
    while True:
        conexion, _ = servidor.accept()
        # cada conexión se atiende en su propio hilo para no bloquear a las demás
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
        if origen in NODOS:
            ultimo_contacto[origen] = time.monotonic()    # nos habló: está vivo

        # se busca la función que atiende este tipo de mensaje y se ejecuta
        tipo = mensaje.get("tipo")
        funcion = _manejadores.get(tipo)
        try:
            if funcion is None:
                respuesta = {"ok": False, "error": f"tipo de mensaje desconocido: {tipo}"}
            else:
                respuesta = funcion(mensaje) or {"ok": True}
        except Exception as error:
            evento("red", f"error al atender {tipo} de {origen}: {error}")
            respuesta = {"ok": False, "error": str(error)}

        # la respuesta es el ack del entregable 1
        respuesta.setdefault("tipo", "ACK")
        respuesta.setdefault("origen", MI_NODO)
        respuesta.setdefault("fecha", ahora())
        if tipo not in TIPOS_SIN_HISTORIAL:
            guardar_historial("recibido", origen, mensaje, respuesta)
        try:
            _escribir(conexion, respuesta)
        except OSError:
            pass                                          # el otro nodo ya cerró la conexión


# ---------------------------------------------------------------------------
# historial de mensajes (como el historial.json del entregable 1)
# ---------------------------------------------------------------------------

def _ruta_historial():
    return os.path.join(CARPETA_DATOS, f"historial_{MI_NODO}.jsonl")


def _sin_copia_bd(datos):
    # la copia completa de la bd no se guarda en el historial porque lo haría enorme
    if isinstance(datos, dict) and "snapshot" in datos:
        return dict(datos, snapshot="(copia completa de la base de datos omitida)")
    return datos


def guardar_historial(direccion, otro_nodo, mensaje, respuesta):
    registro = {"fecha": ahora(), "direccion": direccion, "nodo": otro_nodo,
                "tipo": mensaje.get("tipo"), "mensaje": _sin_copia_bd(mensaje),
                "respuesta": _sin_copia_bd(respuesta)}
    with _candado_historial:
        with open(_ruta_historial(), "a", encoding="utf-8") as archivo:     # "a" = agregar al final
            archivo.write(json.dumps(registro, ensure_ascii=False) + "\n")


def leer_historial(ultimos=30):
    if not os.path.exists(_ruta_historial()):
        return []
    with _candado_historial:
        with open(_ruta_historial(), encoding="utf-8") as archivo:
            lineas = archivo.readlines()[-ultimos:]       # solo las últimas líneas
    return [json.loads(linea) for linea in lineas if linea.strip()]


# ---------------------------------------------------------------------------
# mensajería entre sucursales (la función original del entregable 1)
# ---------------------------------------------------------------------------

def _al_recibir_mensaje(mensaje):
    alcance = "broadcast" if mensaje.get("alcance") == "todos" else "privado"
    with _candado_pantalla:
        print(f"\n  [mensaje {alcance}] {mensaje.get('origen')} dice: {mensaje.get('texto')}", flush=True)
    return {"ok": True, "status": "recibido"}


def enviar_mensaje(destino, texto):
    # destino es "todos" (broadcast) o el nombre de un nodo. regresa {nodo: respuesta o none}
    alcance = "todos" if destino == "todos" else "privado"
    destinos = otros_nodos() if destino == "todos" else [destino]
    return difundir(destinos, {"tipo": "MENSAJE", "texto": texto, "alcance": alcance})


registrar("MENSAJE", _al_recibir_mensaje)
