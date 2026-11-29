# exclusion.py
# exclusión mutua centralizada: el maestro es el coordinador de los candados.
# antes de vender un artículo la sucursal pide el candado "articulo:<id>" al maestro; mientras lo
# tenga, ninguna otra sucursal puede vender ese mismo artículo, así no se vende dos veces.
#
# algoritmo centralizado con cola fifo:
#   1. la sucursal manda candado_solicitar al maestro
#   2. si el recurso está libre el maestro lo otorga; si no, la petición se forma en la cola y el
#      maestro contesta hasta que le toque su turno (o hasta que se agote la espera)
#   3. al terminar, la sucursal manda candado_liberar y el maestro despierta al siguiente
# protecciones: el candado caduca solo (ttl) y se libera si el nodo que lo tiene se cae.

import threading
import time
import uuid
from contextlib import contextmanager

import cluster
import red

TTL_CANDADO = 180.0     # segundos máximos que un nodo puede retener un candado (la compra es interactiva)
ESPERA_MAXIMA = 90.0    # segundos máximos que una sucursal espera su turno

_condicion = threading.Condition()
_duenos = {}            # recurso -> {"nodo", "id", "expira"}
_colas = {}             # recurso -> [id_solicitud, ...] en orden de llegada


class SinAcceso(Exception):
    # no se pudo entrar a la sección crítica (sin maestro, tiempo agotado, etc.)
    pass


def iniciar():
    red.registrar("CANDADO_SOLICITAR", _al_solicitar)
    red.registrar("CANDADO_LIBERAR", _al_liberar)


# ---------------------------------------------------------------------------
# lado del coordinador (solo lo usa el maestro)
# ---------------------------------------------------------------------------

def _limpiar_vencidos():
    # quita candados caducados o de nodos caídos. se llama con _condicion tomada
    instante = time.monotonic()
    hubo_cambios = False
    for recurso, dueno in list(_duenos.items()):
        nodo_caido = dueno["nodo"] != red.MI_NODO and not cluster.esta_vivo(dueno["nodo"])
        if dueno["expira"] < instante or nodo_caido:
            motivo = "su nodo se cayó" if nodo_caido else "caducó"
            red.evento("mutex", f"se libera el candado {recurso} de {dueno['nodo']} ({motivo})")
            del _duenos[recurso]
            hubo_cambios = True
    if hubo_cambios:
        _condicion.notify_all()


def _otorgar(recurso, nodo, id_solicitud, espera):
    # regresa (true, none) si se otorgó o (false, motivo) si no
    limite = time.monotonic() + espera
    with _condicion:
        cola = _colas.setdefault(recurso, [])
        cola.append(id_solicitud)
        try:
            while True:
                _limpiar_vencidos()
                if not cluster.soy_lider():
                    return False, "el nodo consultado dejó de ser el maestro"
                if recurso not in _duenos and cola[0] == id_solicitud:
                    # está libre y es su turno: se le otorga
                    cola.pop(0)
                    _duenos[recurso] = {"nodo": nodo, "id": id_solicitud,
                                        "expira": time.monotonic() + TTL_CANDADO}
                    return True, None
                restante = limite - time.monotonic()
                if restante <= 0:
                    dueno = _duenos.get(recurso)
                    return False, f"ocupado por {dueno['nodo'] if dueno else 'otra sucursal'}"
                _condicion.wait(min(restante, 0.5))
        finally:
            if id_solicitud in cola:
                cola.remove(id_solicitud)
            if not cola:
                _colas.pop(recurso, None)
            _condicion.notify_all()


def _liberar(recurso, id_solicitud):
    with _condicion:
        dueno = _duenos.get(recurso)
        if dueno and dueno["id"] == id_solicitud:
            del _duenos[recurso]
            _condicion.notify_all()
            return True
        return False


def reiniciar():
    # al asumir como maestro se empieza con la tabla de candados vacía
    with _condicion:
        _duenos.clear()
        _colas.clear()
        _condicion.notify_all()


def candados_activos():
    with _condicion:
        return {recurso: dict(dueno) for recurso, dueno in _duenos.items()}, \
               {recurso: len(cola) for recurso, cola in _colas.items()}


def _al_solicitar(mensaje):
    if not cluster.soy_lider():
        return {"ok": False, "otorgado": False, "motivo": "este nodo no es el maestro"}
    espera = max(0.0, min(float(mensaje.get("espera", 0)), ESPERA_MAXIMA))
    otorgado, motivo = _otorgar(mensaje["recurso"], mensaje["origen"], mensaje["id_solicitud"], espera)
    if otorgado:
        red.evento("mutex", f"candado {mensaje['recurso']} otorgado a {mensaje['origen']}")
    return {"ok": True, "otorgado": otorgado, "motivo": motivo}


def _al_liberar(mensaje):
    liberado = _liberar(mensaje["recurso"], mensaje["id_solicitud"])
    if liberado:
        red.evento("mutex", f"candado {mensaje['recurso']} liberado por {mensaje['origen']}")
    return {"ok": True, "liberado": liberado}


# ---------------------------------------------------------------------------
# lado de la sucursal que quiere entrar a la sección crítica
# ---------------------------------------------------------------------------

def _pedir(recurso, espera):
    # regresa (otorgado, id_solicitud, coordinador, motivo)
    id_solicitud = f"{red.MI_NODO}-{uuid.uuid4().hex[:8]}"
    coordinador = cluster.lider
    if coordinador is None:
        return False, None, None, "no hay nodo maestro en este momento (elección en curso)"
    if coordinador == red.MI_NODO:
        otorgado, motivo = _otorgar(recurso, red.MI_NODO, id_solicitud, espera)
        if otorgado:
            red.evento("mutex", f"candado {recurso} otorgado a {red.MI_NODO} (el propio maestro)")
        return otorgado, id_solicitud, coordinador, motivo
    respuesta = red.enviar(coordinador, {"tipo": "CANDADO_SOLICITAR", "recurso": recurso,
                                         "id_solicitud": id_solicitud, "espera": espera},
                           timeout=espera + 5)
    if respuesta is None:
        return False, None, coordinador, f"el maestro ({coordinador}) no respondió"
    return bool(respuesta.get("otorgado")), id_solicitud, coordinador, respuesta.get("motivo")


def _soltar(recurso, id_solicitud, coordinador):
    # el candado se le devuelve al mismo maestro que lo otorgó
    if coordinador == red.MI_NODO:
        _liberar(recurso, id_solicitud)
    elif coordinador:
        red.enviar(coordinador, {"tipo": "CANDADO_LIBERAR", "recurso": recurso,
                                 "id_solicitud": id_solicitud}, timeout=3)


@contextmanager
def seccion_critica(recurso, al_esperar=None):
    # uso:   with exclusion.seccion_critica("articulo:3"):
    #            ...aquí solo entra una sucursal a la vez...
    otorgado, id_solicitud, coordinador, motivo = _pedir(recurso, 0)
    if not otorgado and id_solicitud is not None:
        # el recurso está ocupado: se avisa y se forma en la cola del maestro
        if al_esperar:
            al_esperar(motivo)
        otorgado, id_solicitud, coordinador, motivo = _pedir(recurso, ESPERA_MAXIMA)
    if not otorgado:
        raise SinAcceso(motivo or "no se obtuvo el acceso exclusivo")
    try:
        yield coordinador
    finally:
        _soltar(recurso, id_solicitud, coordinador)
