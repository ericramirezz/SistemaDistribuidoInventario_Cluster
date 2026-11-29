# cluster.py
# latidos (heartbeats), detección de fallas y elección del maestro con el algoritmo bully.
#
# detección de fallas:
#   cada nodo manda un latido a los demás cada 1.5 s. si de un nodo no llega nada (latido o
#   respuesta) en 6 s, se considera caído.
#
# elección bully (el nodo vivo con el id más alto es el maestro):
#   1. quien nota que no hay maestro manda eleccion a los nodos con id mayor que el suyo
#   2. si alguno contesta, ese se encarga y este solo espera su anuncio coordinador
#   3. si ninguno contesta, este nodo se proclama maestro y manda coordinador a todos
#   4. si regresa un nodo con id mayor, se sincroniza y recupera el liderazgo

import threading
import time

import db
import red

INTERVALO_LATIDO = 1.5      # cada cuánto se manda un latido
TIEMPO_FALLA = 6.0          # segundos sin noticias para dar a un nodo por caído
ESPERA_COORDINADOR = 6.0    # cuánto se espera el anuncio del nuevo maestro

lider = None                # nombre del nodo maestro (none mientras hay una elección)
versiones = {}              # nodo -> versión de datos que reportó en su último latido
antes_de_ser_maestro = []   # funciones que se corren antes de asumir como maestro (las pone main.py)

_listo = False                          # true cuando el nodo ya arrancó y se sincronizó
_eleccion_en_curso = threading.Lock()   # solo una elección a la vez en este nodo
_llego_coordinador = threading.Event()  # se activa al recibir un anuncio coordinador
_avisados = {}                          # nodo -> último estado avisado en pantalla (true = en línea)


# ---------------------------------------------------------------------------
# consultas sobre el clúster
# ---------------------------------------------------------------------------

def soy_lider():
    return lider == red.MI_NODO


def esta_vivo(nodo):
    if nodo == red.MI_NODO:
        return True
    visto = red.ultimo_contacto.get(nodo)               # cuándo se supo de él por última vez
    return visto is not None and time.monotonic() - visto < TIEMPO_FALLA


def estado_nodo(nodo):
    # regresa "vivo", "caido" o "desconocido".
    # caído solo si estuvo vivo y dejó de responder. uno que nunca se ha visto es desconocido:
    # así, si las vms se encienden con minutos de diferencia, no se redistribuye nada antes de tiempo
    if esta_vivo(nodo):
        return "VIVO"
    if nodo in red.ultimo_contacto:
        return "CAIDO"
    return "DESCONOCIDO"


def nodos_vivos():
    # nodos vivos sin contar a este
    return [nodo for nodo in red.otros_nodos() if esta_vivo(nodo)]


def versiones_de_vivos():
    # versión de datos de cada nodo vivo (se ignoran los que no mandaron un número)
    return {nodo: version for nodo, version in versiones.items()
            if esta_vivo(nodo) and isinstance(version, int)}


# ---------------------------------------------------------------------------
# arranque
# ---------------------------------------------------------------------------

def iniciar():
    red.registrar("LATIDO", _al_recibir_latido)
    red.registrar("ESTADO", _al_preguntar_estado)
    red.registrar("ELECCION", _al_recibir_eleccion)
    red.registrar("COORDINADOR", _al_recibir_coordinador)
    threading.Thread(target=_mandar_latidos, daemon=True).start()
    threading.Thread(target=_vigilar_nodos, daemon=True).start()


def descubrir():
    # al arrancar se pregunta a todos quién es el maestro. regresa ese maestro (si está vivo)
    respuestas = red.difundir(red.otros_nodos(), {"tipo": "ESTADO"}, timeout=2.0)
    vivos = [nodo for nodo, respuesta in respuestas.items() if respuesta]
    maestros = [r["lider"] for r in respuestas.values() if r and r.get("lider") in vivos]
    if not maestros:
        return None
    return max(maestros, key=red.id_de)                 # si hubiera varios, el de id mayor


def comenzar(maestro):
    # se llama cuando el nodo ya se sincronizó; desde aquí participa en las elecciones
    global _listo
    if maestro:
        _reconocer(maestro)
    _listo = True
    # bully: si no hay maestro, o el maestro tiene un id menor que el mío, convoco elección
    if maestro is None or red.id_de(maestro) < red.MI_ID:
        lanzar_eleccion()


# ---------------------------------------------------------------------------
# latidos y detección de fallas
# ---------------------------------------------------------------------------

def _mandar_latidos():
    while True:
        # el latido dice quién creo que es el maestro y en qué versión de datos voy
        latido = {"tipo": "LATIDO", "lider": lider, "version": db.huella()[0]}
        respuestas = red.difundir(red.otros_nodos(), latido, timeout=1.0)
        for nodo, respuesta in respuestas.items():
            if respuesta:
                versiones[nodo] = respuesta.get("version")
                _revisar_lider_de(nodo, respuesta.get("lider"))
        time.sleep(INTERVALO_LATIDO)


def _al_recibir_latido(mensaje):
    versiones[mensaje["origen"]] = mensaje.get("version")
    _revisar_lider_de(mensaje["origen"], mensaje.get("lider"))
    return {"ok": True, "lider": lider, "version": db.huella()[0]}


def _al_preguntar_estado(mensaje):
    return {"ok": True, "lider": lider}


def _revisar_lider_de(nodo, lider_que_reporta):
    # si un nodo dice que él mismo es el maestro, se decide si reconocerlo.
    # así todos terminan con el mismo maestro aunque se hayan perdido algún anuncio
    if not _listo or lider_que_reporta != nodo or lider == nodo:
        return
    if lider is not None and red.id_de(nodo) < red.id_de(lider):
        return                      # ya reconozco a uno mayor; el otro se corregirá solo
    if red.id_de(nodo) < red.MI_ID:
        lanzar_eleccion()           # se dice maestro alguien menor que yo: convoco elección
        return
    _reconocer(nodo)


def _vigilar_nodos():
    global lider
    while True:
        time.sleep(1.0)
        # 1. avisos en pantalla cuando un nodo aparece o deja de responder
        for nodo in red.otros_nodos():
            vivo = esta_vivo(nodo)
            if vivo and _avisados.get(nodo) is not True:
                red.evento("cluster", f"{nodo} está en línea")
            elif not vivo and _avisados.get(nodo) is True:
                red.evento("cluster", f"{nodo} dejó de responder (posible falla)")
            if vivo or nodo in _avisados:
                _avisados[nodo] = vivo

        # 2. si el maestro dejó de responder, se convoca elección
        if not _listo:
            continue
        if lider is None:
            lanzar_eleccion()
        elif not esta_vivo(lider):
            red.evento("eleccion", f"el maestro {lider} no responde: se convoca una elección")
            lider = None
            lanzar_eleccion()


# ---------------------------------------------------------------------------
# elección (algoritmo bully)
# ---------------------------------------------------------------------------

def lanzar_eleccion():
    threading.Thread(target=_eleccion, daemon=True).start()


def _eleccion():
    if not _eleccion_en_curso.acquire(blocking=False):
        return                                  # ya hay una elección corriendo en este nodo
    try:
        mayores = [nodo for nodo in red.otros_nodos() if red.id_de(nodo) > red.MI_ID]
        if mayores:
            red.evento("eleccion", f"{red.MI_NODO} convoca elección; pregunta a los nodos de mayor id: "
                                   f"{', '.join(mayores)}")
        for _ in range(5):                      # se reintenta si nadie se anuncia a tiempo
            if soy_lider():
                return
            _llego_coordinador.clear()
            # paso 1: se pregunta a los nodos de id mayor
            respuestas = red.difundir(mayores, {"tipo": "ELECCION"}, timeout=2.0)
            contestaron = [nodo for nodo, r in respuestas.items() if r and r.get("ok")]
            # paso 3: nadie mayor contestó -> yo soy el maestro
            if not contestaron:
                _asumir_liderazgo()
                return
            # paso 2: alguien mayor contestó -> espero su anuncio coordinador
            red.evento("eleccion", f"respondió {', '.join(contestaron)} (mayor id); se espera su anuncio")
            if _llego_coordinador.wait(ESPERA_COORDINADOR):
                if lider is not None and red.id_de(lider) > red.MI_ID:
                    return
    finally:
        _eleccion_en_curso.release()


def _asumir_liderazgo():
    global lider
    red.evento("eleccion", "ningún nodo de mayor id respondió: este nodo asume como MAESTRO")
    # antes de anunciarse: copiar la bd más reciente del clúster y limpiar los candados
    for funcion in antes_de_ser_maestro:
        try:
            funcion()
        except Exception as error:
            red.evento("eleccion", f"aviso al preparar el liderazgo: {error}")
    # si mientras se preparaba apareció un maestro vivo con id mayor, se le deja el puesto
    if lider is not None and red.id_de(lider) > red.MI_ID and esta_vivo(lider):
        return
    lider = red.MI_NODO
    _llego_coordinador.set()
    red.difundir(red.otros_nodos(), {"tipo": "COORDINADOR"}, timeout=2.0)     # paso 3: anuncio
    red.evento("eleccion", f"{red.MI_NODO} es el nuevo maestro (anuncio coordinador enviado a todos)")


def _reconocer(nodo):
    # este nodo acepta a 'nodo' como maestro
    global lider
    if lider == nodo:
        return
    if lider == red.MI_NODO:
        red.evento("eleccion", f"{nodo} tiene mayor id: este nodo deja de ser el maestro")
    lider = nodo
    _llego_coordinador.set()
    red.evento("eleccion", f"el maestro ahora es {nodo}")


def _al_recibir_eleccion(mensaje):
    # un nodo menor me pregunta en una elección
    if soy_lider():
        # ya soy el maestro: le repito el anuncio
        threading.Thread(target=red.enviar, args=(mensaje["origen"], {"tipo": "COORDINADOR"}),
                         daemon=True).start()
    elif _listo:
        lanzar_eleccion()                       # sigo la elección con los nodos mayores que yo
    return {"ok": True}                         # "ok" = yo soy mayor y me encargo


def _al_recibir_coordinador(mensaje):
    nuevo = mensaje["origen"]
    if _listo and red.id_de(nuevo) < red.MI_ID:
        # se anunció un nodo menor que yo, pero yo estoy vivo: le corrijo
        if soy_lider():
            threading.Thread(target=red.enviar, args=(nuevo, {"tipo": "COORDINADOR"}), daemon=True).start()
        else:
            lanzar_eleccion()
        return {"ok": True}
    _reconocer(nuevo)
    return {"ok": True}
