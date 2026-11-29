# exclusion.py
# exclusión mutua centralizada: el maestro reparte "candados" (permisos) sobre los recursos.
# antes de vender un artículo, la sucursal pide el candado "articulo:<id>" al maestro. mientras lo
# tenga, ninguna otra sucursal puede vender ese artículo, así nunca se vende dos veces.
#
# algoritmo centralizado con cola fifo (el primero que llega es el primero en pasar):
#   1. la sucursal manda candado_solicitar al maestro
#   2. si el recurso está libre, el maestro se lo da. si está ocupado, la petición se forma en la
#      cola y el maestro contesta hasta que le toque su turno (o se acabe el tiempo de espera)
#   3. al terminar, la sucursal manda candado_liberar y el maestro deja pasar al siguiente
# protecciones: un candado caduca solo (ttl) y se libera si el nodo que lo tiene se cae.
#
# uso desde el menú:
#     permiso = exclusion.pedir("articulo:3")
#     try:
#         ...sección crítica: solo una sucursal a la vez...
#     finally:
#         exclusion.soltar(permiso)

import threading
import time
import uuid

import cluster
import red

TTL_CANDADO = 180.0     # segundos máximos que se puede tener un candado (la compra es interactiva)
ESPERA_MAXIMA = 90.0    # segundos máximos que una sucursal espera su turno

# --- tabla de candados (solo la usa el nodo maestro) ---
_condicion = threading.Condition()   # protege las tablas y permite "dormir" hasta que haya cambios
_duenos = {}            # recurso -> {"nodo": quién lo tiene, "id": id de la solicitud, "expira": instante}
_colas = {}             # recurso -> [id_solicitud, id_solicitud, ...] en orden de llegada


class SinAcceso(Exception):
    # no se pudo entrar a la sección crítica (no hay maestro, se acabó el tiempo, etc.)
    pass


def iniciar():
    red.registrar("CANDADO_SOLICITAR", _al_solicitar)
    red.registrar("CANDADO_LIBERAR", _al_liberar)


# ---------------------------------------------------------------------------
# lado del maestro (coordinador de los candados)
# ---------------------------------------------------------------------------

def _quitar_vencidos():
    # libera los candados que caducaron o cuyo dueño se cayó (se llama con _condicion tomada)
    for recurso, dueno in list(_duenos.items()):
        se_cayo = not cluster.esta_vivo(dueno["nodo"])
        if se_cayo or time.monotonic() > dueno["expira"]:
            motivo = "su nodo se cayó" if se_cayo else "caducó"
            red.evento("mutex", f"se libera el candado {recurso} de {dueno['nodo']} ({motivo})")
            del _duenos[recurso]
            _condicion.notify_all()             # despierta a los que esperan turno


def _otorgar(recurso, nodo, id_solicitud, espera):
    # intenta darle el candado a 'nodo', esperando hasta 'espera' segundos.
    # regresa (true, none) si se le dio o (false, motivo) si no
    limite = time.monotonic() + espera
    with _condicion:
        cola = _colas.setdefault(recurso, [])
        cola.append(id_solicitud)               # se forma al final de la cola
        try:
            while True:
                _quitar_vencidos()
                if not cluster.soy_lider():
                    return False, "el nodo consultado dejó de ser el maestro"
                # ¿está libre y es su turno (el primero de la cola)? -> se le da
                if recurso not in _duenos and cola[0] == id_solicitud:
                    _duenos[recurso] = {"nodo": nodo, "id": id_solicitud,
                                        "expira": time.monotonic() + TTL_CANDADO}
                    return True, None
                # si ya no puede esperar más, se le dice quién lo tiene
                if time.monotonic() >= limite:
                    dueno = _duenos.get(recurso)
                    return False, f"ocupado por {dueno['nodo'] if dueno else 'otra sucursal'}"
                # duerme hasta que alguien libere (o máximo medio segundo) y vuelve a revisar
                _condicion.wait(0.5)
        finally:
            cola.remove(id_solicitud)           # sale de la cola (ya tenga el candado o no)
            if not cola:
                del _colas[recurso]
            _condicion.notify_all()


def _liberar(recurso, id_solicitud):
    with _condicion:
        dueno = _duenos.get(recurso)
        if dueno is None or dueno["id"] != id_solicitud:
            return False                        # no era el dueño (por ejemplo, ya había caducado)
        del _duenos[recurso]
        _condicion.notify_all()                 # le toca al siguiente de la cola
        return True


def reiniciar():
    # al asumir como maestro se empieza con la tabla de candados vacía
    with _condicion:
        _duenos.clear()
        _colas.clear()
        _condicion.notify_all()


def candados_activos():
    # para la pantalla de estado: quién tiene cada candado y cuántos esperan
    with _condicion:
        return ({recurso: dict(dueno) for recurso, dueno in _duenos.items()},
                {recurso: len(cola) for recurso, cola in _colas.items()})


def _al_solicitar(mensaje):
    if not cluster.soy_lider():
        return {"ok": False, "otorgado": False, "motivo": "este nodo no es el maestro"}
    espera = min(float(mensaje.get("espera", 0)), ESPERA_MAXIMA)
    otorgado, motivo = _otorgar(mensaje["recurso"], mensaje["origen"], mensaje["id_solicitud"], espera)
    if otorgado:
        red.evento("mutex", f"candado {mensaje['recurso']} otorgado a {mensaje['origen']}")
    return {"ok": True, "otorgado": otorgado, "motivo": motivo}


def _al_liberar(mensaje):
    if _liberar(mensaje["recurso"], mensaje["id_solicitud"]):
        red.evento("mutex", f"candado {mensaje['recurso']} liberado por {mensaje['origen']}")
    return {"ok": True}


# ---------------------------------------------------------------------------
# lado de la sucursal que quiere entrar a la sección crítica
# ---------------------------------------------------------------------------

def _solicitar(recurso, id_solicitud, maestro, espera):
    # regresa (otorgado, motivo)
    if maestro == red.MI_NODO:
        return _otorgar(recurso, red.MI_NODO, id_solicitud, espera)   # yo soy el maestro
    respuesta = red.enviar(maestro, {"tipo": "CANDADO_SOLICITAR", "recurso": recurso,
                                     "id_solicitud": id_solicitud, "espera": espera},
                           timeout=espera + 5)
    if respuesta is None:
        return False, f"el maestro ({maestro}) no respondió"
    return respuesta.get("otorgado", False), respuesta.get("motivo")


def pedir(recurso, al_esperar=None):
    # pide el candado al maestro. regresa el "permiso" para soltarlo después, o lanza el error sinacceso.
    # al_esperar es una función opcional para avisar en pantalla que hay que esperar turno
    maestro = cluster.lider
    if maestro is None:
        raise SinAcceso("no hay nodo maestro en este momento (elección en curso)")
    id_solicitud = f"{red.MI_NODO}-{uuid.uuid4().hex[:8]}"    # identificador único de esta petición

    # primer intento sin esperar: así se sabe si está ocupado y se puede avisar al usuario
    otorgado, motivo = _solicitar(recurso, id_solicitud, maestro, espera=0)
    if not otorgado:
        if al_esperar:
            al_esperar(motivo)
        # segundo intento: se forma en la cola del maestro y espera su turno
        otorgado, motivo = _solicitar(recurso, id_solicitud, maestro, espera=ESPERA_MAXIMA)
    if not otorgado:
        raise SinAcceso(motivo or "no se obtuvo el acceso exclusivo")
    return {"recurso": recurso, "id_solicitud": id_solicitud, "maestro": maestro}


def soltar(permiso):
    # devuelve el candado al mismo maestro que lo dio
    if permiso["maestro"] == red.MI_NODO:
        _liberar(permiso["recurso"], permiso["id_solicitud"])
    else:
        red.enviar(permiso["maestro"], {"tipo": "CANDADO_LIBERAR", "recurso": permiso["recurso"],
                                        "id_solicitud": permiso["id_solicitud"]})
