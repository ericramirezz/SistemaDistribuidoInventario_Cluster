# cluster.py
# membresía del clúster: latidos (heartbeats), detección de fallas y elección del maestro.
#
# detección de fallas: cada nodo manda un mensaje latido a todos cada 1.5 s. si de un nodo no
# llega ninguna señal de vida (latido o respuesta) en tiempo_falla segundos, se considera caído.
#
# elección: algoritmo del grandulón (bully). el nodo vivo con el id más alto es el maestro.
#   1. quien detecta que el maestro no responde manda eleccion a los nodos con id mayor
#   2. si alguno contesta, ese continúa la elección y este solo espera el anuncio coordinador
#   3. si ninguno contesta, este nodo se proclama maestro y manda coordinador a todos
#   4. si regresa un nodo con id mayor, primero se sincroniza y luego recupera el liderazgo

import threading
import time

import db
import red

INTERVALO_LATIDO = 1.5      # cada cuánto se manda un latido a los demás nodos
TIEMPO_FALLA = 6.0          # segundos sin señales de vida para dar a un nodo por caído
ESPERA_COORDINADOR = 6.0    # cuánto se espera el anuncio del nuevo maestro tras recibir un ok

lider = None                    # nombre del nodo maestro actual (none durante una elección)
_candado = threading.RLock()
_ultimo_contacto = {}           # nodo -> instante (time.monotonic) de su última señal de vida
_versiones = {}                 # nodo -> versión de datos que reportó en su último latido
_reportado = {}                 # último estado que se avisó en pantalla de cada nodo
_listo = False                  # true cuando el nodo terminó de arrancar y de sincronizarse
_eleccion_en_curso = threading.Lock()
_anuncio = threading.Event()    # se activa cuando llega un coordinador
_preparativos = []              # funciones que corren antes de asumir como maestro


# ---------------------------------------------------------------------------
# consultas sobre el estado del clúster
# ---------------------------------------------------------------------------

def soy_lider():
    return lider == red.MI_NODO


def registrar_contacto(nodo):
    with _candado:
        _ultimo_contacto[nodo] = time.monotonic()


def esta_vivo(nodo):
    if nodo == red.MI_NODO:
        return True
    with _candado:
        visto = _ultimo_contacto.get(nodo)
    return visto is not None and time.monotonic() - visto < TIEMPO_FALLA


def estado_nodo(nodo):
    # regresa vivo, caido o desconocido. solo se considera caído un nodo que estuvo vivo y dejó de
    # responder (falla observada); uno que nunca se ha visto queda como desconocido. así, si las vms se
    # encienden con minutos de diferencia, el primer nodo no se queda con el inventario de las demás
    if esta_vivo(nodo):
        return "VIVO"
    with _candado:
        alguna_vez = nodo in _ultimo_contacto
    return "CAIDO" if alguna_vez else "DESCONOCIDO"


def nodos_vivos():
    # nodos vivos sin contar a este
    return [n for n in red.otros_nodos() if esta_vivo(n)]


def versiones_reportadas():
    # versión de datos que reportó cada nodo vivo en su último latido
    with _candado:
        return {n: v for n, v in _versiones.items() if isinstance(v, int) and esta_vivo(n)}


def _guardar_version(nodo, version):
    if nodo in red.NODOS and isinstance(version, int):
        with _candado:
            _versiones[nodo] = version


def al_preparar_liderazgo(funcion):
    _preparativos.append(funcion)


# ---------------------------------------------------------------------------
# arranque
# ---------------------------------------------------------------------------

def registrar_manejadores():
    red.al_contactar(registrar_contacto)
    red.registrar("LATIDO", _al_recibir_latido)
    red.registrar("ESTADO", _al_preguntar_estado)
    red.registrar("ELECCION", _al_recibir_eleccion)
    red.registrar("COORDINADOR", _al_recibir_coordinador)


def iniciar_hilos():
    threading.Thread(target=_latidos, daemon=True).start()
    threading.Thread(target=_monitor, daemon=True).start()


def descubrir():
    # pregunta a todos quién es el maestro; regresa el maestro reportado (y vivo) de mayor id
    respuestas = red.difundir(red.otros_nodos(), {"tipo": "ESTADO"}, timeout=2.0)
    vivos = {nodo for nodo, r in respuestas.items() if r}
    candidatos = {r.get("lider") for r in respuestas.values() if r and r.get("lider") in vivos}
    return max(candidatos, key=red.id_de) if candidatos else None


def comenzar(maestro_descubierto):
    # se llama cuando el nodo ya se sincronizó; a partir de aquí participa en las elecciones
    global _listo
    if maestro_descubierto:
        _adoptar(maestro_descubierto)
    _listo = True
    # si no hay maestro o el maestro tiene menor id que este nodo, se convoca elección (bully)
    if maestro_descubierto is None or red.id_de(maestro_descubierto) < red.MI_ID:
        lanzar_eleccion()


# ---------------------------------------------------------------------------
# latidos y monitor de fallas
# ---------------------------------------------------------------------------

def _latidos():
    while True:
        # el latido lleva quién cree este nodo que es el maestro y su versión de datos
        latido = {"tipo": "LATIDO", "lider": lider, "version": db.huella()[0]}
        respuestas = red.difundir(red.otros_nodos(), latido, timeout=1.0)
        for nodo, respuesta in respuestas.items():
            if respuesta:
                _guardar_version(nodo, respuesta.get("version"))
                _observar_lider(nodo, respuesta.get("lider"))
        time.sleep(INTERVALO_LATIDO)


def _al_recibir_latido(mensaje):
    _guardar_version(mensaje.get("origen"), mensaje.get("version"))
    _observar_lider(mensaje.get("origen"), mensaje.get("lider"))
    return {"ok": True, "lider": lider, "version": db.huella()[0]}


def _al_preguntar_estado(mensaje):
    return {"ok": True, "lider": lider}


def _observar_lider(nodo, lider_reportado):
    # cuando otro nodo dice ser el maestro se decide si reconocerlo. con esto todos terminan
    # reconociendo al maestro de mayor id aunque se hayan perdido algún anuncio
    if not _listo or nodo not in red.NODOS or lider_reportado != nodo:
        return
    actual = lider
    if actual == nodo:
        return
    if actual is not None and red.id_de(nodo) < red.id_de(actual):
        return      # el otro se corregirá solo cuando vea al maestro de mayor id
    if red.id_de(nodo) < red.MI_ID:
        lanzar_eleccion()    # dice ser maestro alguien menor que yo: me toca convocar elección
        return
    _adoptar(nodo)


def _monitor():
    global lider
    while True:
        time.sleep(1.0)
        for nodo in red.otros_nodos():
            vivo = esta_vivo(nodo)
            anterior = _reportado.get(nodo)    # none = nunca se ha visto
            if vivo and anterior is not True:
                red.evento("cluster", f"{nodo} está en línea")
                _reportado[nodo] = True
            elif not vivo and anterior is True:
                red.evento("cluster", f"{nodo} dejó de responder (posible falla)")
                _reportado[nodo] = False

        if not _listo:
            continue
        actual = lider
        if actual is None:
            lanzar_eleccion()
        elif actual != red.MI_NODO and not esta_vivo(actual):
            red.evento("eleccion", f"el maestro {actual} no responde: se convoca una elección")
            with _candado:
                if lider == actual:
                    lider = None
            lanzar_eleccion()


# ---------------------------------------------------------------------------
# elección (algoritmo del grandulón / bully)
# ---------------------------------------------------------------------------

def lanzar_eleccion():
    threading.Thread(target=_eleccion, daemon=True).start()


def _eleccion():
    # solo corre una elección a la vez en este nodo
    if not _eleccion_en_curso.acquire(blocking=False):
        return
    try:
        mayores = [n for n in red.otros_nodos() if red.id_de(n) > red.MI_ID]
        if mayores:
            red.evento("eleccion", f"{red.MI_NODO} convoca elección; pregunta a los nodos de mayor id: {', '.join(mayores)}")
        for _ in range(5):
            if soy_lider():
                return
            _anuncio.clear()
            respuestas = red.difundir(mayores, {"tipo": "ELECCION"}, timeout=2.0)
            vivos = [n for n, r in respuestas.items() if r and r.get("ok")]
            if not vivos:
                _asumir_liderazgo()
                return
            red.evento("eleccion", f"respondió {', '.join(vivos)} (mayor id); se espera su anuncio de coordinador")
            if _anuncio.wait(ESPERA_COORDINADOR):
                actual = lider
                if actual is not None and red.id_de(actual) > red.MI_ID:
                    return
            # nadie se anunció a tiempo: se repite la elección
    finally:
        _eleccion_en_curso.release()


def _asumir_liderazgo():
    global lider
    red.evento("eleccion", "ningún nodo de mayor id respondió: este nodo asume como MAESTRO")
    # antes de anunciarse se prepara: copia la bd más reciente del clúster y limpia los candados
    for preparar in _preparativos:
        try:
            preparar()
        except Exception as error:
            red.evento("eleccion", f"aviso al preparar el liderazgo: {error}")
    with _candado:
        actual = lider
        if actual is not None and actual != red.MI_NODO and red.id_de(actual) > red.MI_ID and esta_vivo(actual):
            return    # mientras se preparaba apareció un maestro con mayor id
        lider = red.MI_NODO
    _anuncio.set()
    red.difundir(red.otros_nodos(), {"tipo": "COORDINADOR"}, timeout=2.0)
    red.evento("eleccion", f"{red.MI_NODO} es el nuevo maestro (anuncio coordinador enviado a todos)")


def _adoptar(nodo):
    global lider
    with _candado:
        if lider == nodo:
            return
        anterior = lider
        lider = nodo
    _anuncio.set()
    if anterior == red.MI_NODO:
        red.evento("eleccion", f"{nodo} tiene mayor id: este nodo deja de ser el maestro")
    red.evento("eleccion", f"el maestro ahora es {nodo}")


def _al_recibir_eleccion(mensaje):
    origen = mensaje.get("origen")
    if soy_lider():
        # ya soy el maestro: solo se lo recuerdo a quien preguntó
        threading.Thread(target=red.enviar, args=(origen, {"tipo": "COORDINADOR"}), daemon=True).start()
    elif _listo:
        lanzar_eleccion()
    return {"ok": True}    # este "ok" le dice al nodo menor que yo me encargo


def _al_recibir_coordinador(mensaje):
    nuevo = mensaje.get("origen")
    if nuevo not in red.NODOS:
        return {"ok": False}
    if _listo and red.id_de(nuevo) < red.MI_ID:
        # se proclamó un nodo menor, pero este nodo es mayor y está vivo: se le corrige
        if soy_lider():
            threading.Thread(target=red.enviar, args=(nuevo, {"tipo": "COORDINADOR"}), daemon=True).start()
        else:
            lanzar_eleccion()
        return {"ok": True}
    _adoptar(nuevo)
    return {"ok": True}
