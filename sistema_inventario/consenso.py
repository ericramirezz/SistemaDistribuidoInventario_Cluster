# consenso.py
# cada cambio a los datos (venta, alta de artículos, clientes, estado de sucursales) se vota
# antes de aplicarse, y todos los nodos lo aplican en el mismo orden. así las 4 réplicas de la
# base de datos siempre quedan iguales.
#
# protocolo: confirmación en dos fases (2pc) con quórum de mayoría
#   0. la sucursal manda su petición al maestro (mensaje solicitud)
#   1. el maestro la convierte en una operación exacta (qué series, a qué sucursal va cada caja...)
#   2. fase 1 - preparar: el maestro manda la operación a los nodos vivos. cada uno revisa que su
#      réplica esté al día y que la operación se pueda aplicar, y vota si o no
#   3. si los votos a favor (incluido el del maestro) son mayoría -> fase 2 - confirmar: todos la
#      aplican. si no hay mayoría -> abortar: nadie la aplica
#   4. cada transacción tiene un número de versión consecutivo. si una réplica ve que le falta una
#      versión, pide una copia completa de la bd al maestro (sincronizar)

import threading
import time
import uuid

import cluster
import db
import red

TIEMPO_VOTO = 4.0       # segundos que el maestro espera los votos
REINTENTOS = 3          # rondas de votación si alguna réplica estaba atrasada

_una_a_la_vez = threading.Lock()      # el maestro procesa una transacción a la vez (mismo orden en todos)
_sincronizando = threading.Lock()     # evita dos sincronizaciones al mismo tiempo en este nodo
planificador = None                   # función que convierte peticiones en operaciones (la pone main.py)


def iniciar():
    red.registrar("SOLICITUD", _al_recibir_solicitud)
    red.registrar("PREPARAR", _al_preparar)
    red.registrar("CONFIRMAR", _al_confirmar)
    red.registrar("ABORTAR", _al_abortar)
    red.registrar("VERSION", _al_preguntar_version)
    red.registrar("SINCRONIZAR", _al_pedir_copia)
    threading.Thread(target=_vigilar_versiones, daemon=True).start()


# ---------------------------------------------------------------------------
# paso 0: la sucursal manda su petición
# ---------------------------------------------------------------------------

def proponer(intencion, datos):
    # cualquier sucursal llama esto, por ejemplo: proponer("venta", {"id_articulo": 1, ...})
    # regresa {"ok": true/false, "mensaje": texto, "resultado": datos de la operación}
    maestro = cluster.lider
    if maestro is None:
        return {"ok": False, "mensaje": "No hay nodo maestro en este momento (elección en curso). "
                                        "Intenta de nuevo en unos segundos."}
    if maestro == red.MI_NODO:
        return coordinar(intencion, datos, red.MI_NODO)      # yo soy el maestro: lo hago directo
    respuesta = red.enviar(maestro, {"tipo": "SOLICITUD", "intencion": intencion, "datos": datos},
                           timeout=40)
    if respuesta is None:
        return {"ok": False, "mensaje": f"El maestro ({maestro}) no respondió. Si se cayó, en unos "
                                        "segundos habrá un nuevo maestro; intenta de nuevo."}
    return respuesta


def _al_recibir_solicitud(mensaje):
    if not cluster.soy_lider():
        return {"ok": False, "mensaje": "Este nodo no es el maestro."}
    return coordinar(mensaje["intencion"], mensaje["datos"], mensaje["origen"])


# ---------------------------------------------------------------------------
# pasos 1 a 3: el maestro coordina la votación
# ---------------------------------------------------------------------------

def coordinar(intencion, datos, origen):
    with _una_a_la_vez:
        if not cluster.soy_lider():
            return {"ok": False, "mensaje": "Este nodo ya no es el maestro; intenta de nuevo."}

        # paso 1: convertir la petición en una operación exacta
        try:
            operacion, resultado, descripcion = planificador(intencion, datos, origen)
        except db.ErrorNegocio as error:
            return {"ok": False, "mensaje": str(error)}

        # el maestro también vota: si en su propia réplica no se puede aplicar, se rechaza
        valido, motivo = db.validar(operacion)
        if not valido:
            return {"ok": False, "mensaje": f"Operación rechazada: {motivo}"}

        # la nueva transacción será la versión siguiente; "base" identifica a la anterior
        version_actual, base = db.huella()
        version = version_actual + 1
        txid = f"tx{version}-{red.MI_NODO}-{uuid.uuid4().hex[:6]}"

        # paso 2 (fase 1): pedir votos
        for intento in range(1, REINTENTOS + 1):
            participantes = cluster.nodos_vivos()
            total = len(participantes) + 1                   # +1 = el maestro
            quorum = total // 2 + 1                          # mayoría: más de la mitad
            votos = red.difundir(participantes, {
                "tipo": "PREPARAR", "txid": txid, "version": version, "base": base,
                "operacion": operacion, "descripcion": descripcion}, timeout=TIEMPO_VOTO)
            a_favor = 1 + sum(1 for r in votos.values() if r and r.get("voto") == "SI")
            if a_favor >= quorum:
                break                                        # hay mayoría: se confirma
            red.evento("consenso", f"{txid}: {a_favor}/{total} votos a favor, se necesitan {quorum}")
            # si alguien votó no porque estaba atrasado, se le da tiempo de sincronizarse y se repite
            atrasados = [nodo for nodo, r in votos.items() if r and r.get("desfasado")]
            if not atrasados or intento == REINTENTOS:
                # sin mayoría: abortar
                red.difundir(participantes, {"tipo": "ABORTAR", "txid": txid}, timeout=2.0)
                rechazos = "; ".join(f"{nodo}: {r.get('motivo') if r else 'no respondió'}"
                                     for nodo, r in votos.items() if not r or r.get("voto") != "SI")
                return {"ok": False, "mensaje": f"No hubo consenso ({a_favor}/{total} votos a favor). {rechazos}"}
            time.sleep(1.5)

        # paso 3 (fase 2): confirmar. primero lo aplica el maestro y luego lo manda a todos
        conteo = f"{a_favor}/{total}"
        fecha = red.ahora()
        transaccion = {"operacion": operacion, "version": version, "txid": txid, "base": base,
                       "descripcion": descripcion, "origen": origen, "maestro": red.MI_NODO,
                       "votos": conteo, "fecha": fecha}
        estado = db.aplicar(transaccion)
        if estado != "aplicada":
            return {"ok": False, "mensaje": f"El maestro no pudo aplicar la transacción ({estado})."}
        red.difundir(participantes, {"tipo": "CONFIRMAR", "transaccion": transaccion}, timeout=TIEMPO_VOTO)
        red.evento("consenso", f"tx {version} confirmada ({conteo} votos): {descripcion}")
        return {"ok": True, "resultado": resultado,
                "mensaje": f"Operación confirmada por consenso ({conteo} votos, transacción {version})."}


# ---------------------------------------------------------------------------
# lado de las réplicas: votar, confirmar, abortar
# ---------------------------------------------------------------------------

def _al_preparar(mensaje):
    maestro = mensaje["origen"]
    if maestro != cluster.lider:
        return {"voto": "NO", "motivo": f"{red.MI_NODO} no reconoce a {maestro} como maestro"}
    # mi réplica debe estar justo en la versión anterior; si no, me faltan cambios
    if db.huella() != (mensaje["version"] - 1, mensaje["base"]):
        sincronizar_en_segundo_plano(maestro)
        return {"voto": "NO", "desfasado": True, "motivo": "réplica desfasada (se está sincronizando)"}
    # se prueba la operación sin guardarla: si no truena, voto sí
    valido, motivo = db.validar(mensaje["operacion"])
    return {"voto": "SI" if valido else "NO", "motivo": motivo}


def _al_confirmar(mensaje):
    transaccion = mensaje["transaccion"]
    estado = db.aplicar(transaccion)
    if estado == "aplicada":
        red.evento("consenso", f"tx {transaccion['version']} aplicada en esta réplica "
                               f"({transaccion['votos']} votos): {transaccion['descripcion']}")
    elif estado == "desfasada":
        sincronizar_en_segundo_plano(mensaje["origen"])      # me faltaban cambios: pido copia
    return {"ok": estado != "desfasada", "estado": estado}


def _al_abortar(mensaje):
    red.evento("consenso", f"{mensaje['txid']} abortada por el maestro")
    return {"ok": True}


def _al_preguntar_version(mensaje):
    version, txid = db.huella()
    return {"ok": True, "version": version, "txid": txid}


def _al_pedir_copia(mensaje):
    return {"ok": True, "snapshot": db.exportar()}


# ---------------------------------------------------------------------------
# sincronización de réplicas (copia completa de la bd)
# ---------------------------------------------------------------------------

def sincronizar_desde(nodo):
    # pide a 'nodo' la copia completa de su bd y la adopta si es más nueva que la mía
    with _sincronizando:
        respuesta = red.enviar(nodo, {"tipo": "SINCRONIZAR"}, timeout=20)
        if not respuesta or "snapshot" not in respuesta:
            red.evento("sync", f"no se pudo obtener la copia de la base de datos de {nodo}")
            return
        mia = db.huella()[0]
        suya = db.huella_de(respuesta["snapshot"])[0]
        if db.importar(respuesta["snapshot"]):
            red.evento("sync", f"base de datos sincronizada con {nodo}: versión {mia} -> {suya}")
        elif suya < mia:
            # mi réplica es más nueva: me la quedo (el maestro la copiará en _vigilar_versiones)
            red.evento("sync", f"esta réplica (versión {mia}) es más reciente que la de {nodo} "
                               f"(versión {suya}); se conservan los datos locales")


def sincronizar_en_segundo_plano(nodo):
    if not _sincronizando.locked():                  # si ya hay una en curso, no se lanza otra
        threading.Thread(target=sincronizar_desde, args=(nodo,), daemon=True).start()


def preparar_liderazgo():
    # antes de asumir como maestro: si otro nodo vivo tiene datos más nuevos, primero se copian.
    # así el nuevo maestro nunca empieza atrasado
    with _una_a_la_vez:
        mia = db.huella()[0]
        respuestas = red.difundir(cluster.nodos_vivos(), {"tipo": "VERSION"}, timeout=2.0)
        mejor_nodo, mejor_version = None, mia
        for nodo in sorted(respuestas, key=red.id_de):
            respuesta = respuestas[nodo]
            if respuesta and respuesta.get("version", -1) > mejor_version:
                mejor_nodo, mejor_version = nodo, respuesta["version"]
        if mejor_nodo:
            red.evento("consenso", f"{mejor_nodo} tiene datos más recientes (versión {mejor_version} "
                                   f"contra {mia}); se copian antes de asumir como maestro")
            sincronizar_desde(mejor_nodo)


def _vigilar_versiones():
    # cada 3 s se comparan las versiones que vienen en los latidos:
    #   - maestro: si un nodo vivo tiene una versión mayor (pasa si el maestro arrancó con una bd
    #     vieja tras apagar todo el clúster), el maestro copia esa bd
    #   - esclavo: si el maestro va adelante en dos revisiones seguidas (se perdió alguna
    #     confirmación), se sincroniza con el maestro
    atrasos = 0
    while True:
        time.sleep(3.0)
        try:
            atrasos = _revisar_versiones(atrasos)
        except Exception as error:
            red.evento("sync", f"error al revisar versiones: {error}")     # el hilo nunca debe morir


def _revisar_versiones(atrasos):
    # regresa cuántas revisiones seguidas lleva este esclavo atrasado
    mia = db.huella()[0]
    versiones = cluster.versiones_de_vivos()
    if cluster.soy_lider():
        adelantados = [(version, nodo) for nodo, version in versiones.items() if version > mia]
        if adelantados:
            version, nodo = max(adelantados)                  # el más adelantado
            with _una_a_la_vez:
                if cluster.soy_lider() and db.huella()[0] < version:
                    red.evento("consenso", f"{nodo} tiene datos más recientes (versión {version} "
                                           f"contra {mia}); el maestro los copia")
                    sincronizar_desde(nodo)
        return 0
    if versiones.get(cluster.lider, -1) > mia:
        if atrasos + 1 >= 2:                                  # segunda revisión seguida atrasado
            sincronizar_en_segundo_plano(cluster.lider)
            return 0
        return atrasos + 1
    return 0
