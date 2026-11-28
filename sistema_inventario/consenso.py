# consenso.py
# replicación con consenso: cada cambio a los datos (inventario, clientes, guías, sucursales) se
# aprueba por votación antes de aplicarse, y todas las réplicas lo aplican en el mismo orden.
#
# protocolo: confirmación en dos fases (2pc) con quórum de mayoría
#   0. cualquier sucursal manda su petición (intención) al maestro: mensaje solicitud
#   1. el maestro la convierte en una operación concreta (ids, series, sucursal de cada unidad)
#   2. fase 1, preparar: el maestro manda la operación a los nodos activos; cada uno revisa que su
#      réplica esté al día y que la operación se pueda aplicar, y vota si o no
#   3. si los votos a favor (contando el del maestro) son mayoría de los nodos activos pasa a la
#      fase 2, confirmar: el maestro la aplica y manda confirmar a todos; si no, manda abortar
#   4. cada transacción lleva un número de versión consecutivo y el txid de la anterior (base). si
#      una réplica detecta que se saltó algo, pide una copia completa al maestro (sincronizar)

import threading
import time
import uuid

import cluster
import db
import red

TIEMPO_VOTO = 4.0       # segundos que el maestro espera los votos de cada nodo
REINTENTOS = 3          # rondas de votación si alguna réplica estaba desfasada

_ronda = threading.Lock()          # el maestro procesa una transacción a la vez (orden total)
_sincronizando = threading.Lock()  # evita dos sincronizaciones simultáneas en este nodo
_planificador = None               # función del negocio que convierte intenciones en operaciones


def iniciar(planificador):
    global _planificador
    _planificador = planificador
    red.registrar("SOLICITUD", _al_recibir_solicitud)
    red.registrar("PREPARAR", _al_preparar)
    red.registrar("CONFIRMAR", _al_confirmar)
    red.registrar("ABORTAR", _al_abortar)
    red.registrar("VERSION", _al_preguntar_version)
    red.registrar("SINCRONIZAR", _al_pedir_copia)
    threading.Thread(target=_vigilar_versiones, daemon=True).start()


# ---------------------------------------------------------------------------
# lado de la sucursal que pide el cambio
# ---------------------------------------------------------------------------

def proponer(intencion, datos):
    # punto de entrada para cualquier sucursal: manda la petición al maestro y espera el resultado
    maestro = cluster.lider
    if maestro is None:
        return {"ok": False, "mensaje": "No hay nodo maestro en este momento (elección en curso). "
                                        "Intenta de nuevo en unos segundos."}
    if maestro == red.MI_NODO:
        return coordinar(intencion, datos, red.MI_NODO)
    respuesta = red.enviar(maestro, {"tipo": "SOLICITUD", "intencion": intencion, "datos": datos},
                           timeout=40)
    if respuesta is None:
        return {"ok": False, "mensaje": f"El maestro ({maestro}) no respondió. Si se cayó, en unos "
                                        "segundos habrá un nuevo maestro; intenta de nuevo."}
    return {"ok": bool(respuesta.get("ok")), "mensaje": respuesta.get("mensaje", ""),
            "resultado": respuesta.get("resultado")}


# ---------------------------------------------------------------------------
# lado del maestro (coordinador del consenso)
# ---------------------------------------------------------------------------

def coordinar(intencion, datos, origen):
    with _ronda:
        if not cluster.soy_lider():
            return {"ok": False, "mensaje": "Este nodo ya no es el maestro; intenta de nuevo."}
        try:
            operacion, resultado, descripcion = _planificador(intencion, datos, origen)
        except db.ErrorNegocio as error:
            return {"ok": False, "mensaje": str(error)}

        # el maestro también vota: si ni en su propia réplica se puede aplicar, se rechaza
        valido, motivo = db.validar(operacion)
        if not valido:
            return {"ok": False, "mensaje": f"Operación rechazada: {motivo}"}

        version_actual, base = db.huella()
        version = version_actual + 1
        txid = f"tx{version}-{red.MI_NODO}-{uuid.uuid4().hex[:6]}"

        # fase 1: votación
        for intento in range(1, REINTENTOS + 1):
            participantes = cluster.nodos_vivos()
            total = len(participantes) + 1
            quorum = total // 2 + 1
            votos = red.difundir(participantes, {
                "tipo": "PREPARAR", "txid": txid, "version": version, "base": base,
                "operacion": operacion, "descripcion": descripcion}, timeout=TIEMPO_VOTO)
            a_favor = 1 + sum(1 for r in votos.values() if r and r.get("voto") == "SI")
            if a_favor >= quorum:
                break
            red.evento("consenso", f"{txid}: {a_favor}/{total} votos a favor, se necesitan {quorum}")
            desfasados = [n for n, r in votos.items() if r and r.get("desfasado")]
            if not desfasados or intento == REINTENTOS:
                red.difundir(participantes, {"tipo": "ABORTAR", "txid": txid}, timeout=2.0)
                rechazos = "; ".join(f"{n}: {r.get('motivo') if r else 'no respondió'}"
                                     for n, r in votos.items() if not r or r.get("voto") != "SI")
                return {"ok": False, "mensaje": f"No hubo consenso ({a_favor}/{total} votos a favor). {rechazos}"}
            # había réplicas atrasadas que ya se están sincronizando: se espera y se vota de nuevo
            time.sleep(1.5)

        # fase 2: confirmación
        conteo = f"{a_favor}/{total}"
        fecha = red.ahora()
        estado = db.aplicar(operacion, version, txid, base, descripcion, origen, red.MI_NODO, conteo, fecha)
        if estado != "aplicada":
            return {"ok": False, "mensaje": f"El maestro no pudo aplicar la transacción ({estado})."}
        red.difundir(participantes, {
            "tipo": "CONFIRMAR", "txid": txid, "version": version, "base": base,
            "operacion": operacion, "descripcion": descripcion, "origen_tx": origen,
            "votos": conteo, "fecha_tx": fecha}, timeout=TIEMPO_VOTO)
        red.evento("consenso", f"tx {version} confirmada ({conteo} votos): {descripcion}")
        return {"ok": True, "resultado": resultado,
                "mensaje": f"Operación confirmada por consenso ({conteo} votos, transacción {version})."}


def _al_recibir_solicitud(mensaje):
    if not cluster.soy_lider():
        return {"ok": False, "mensaje": "Este nodo no es el maestro."}
    return coordinar(mensaje.get("intencion"), mensaje.get("datos") or {}, mensaje["origen"])


# ---------------------------------------------------------------------------
# lado de las réplicas (participantes)
# ---------------------------------------------------------------------------

def _al_preparar(mensaje):
    maestro = mensaje.get("origen")
    if maestro != cluster.lider:
        return {"voto": "NO", "motivo": f"{red.MI_NODO} no reconoce a {maestro} como maestro"}
    if db.huella() != (mensaje["version"] - 1, mensaje["base"]):
        sincronizar_en_segundo_plano(maestro)
        return {"voto": "NO", "desfasado": True, "motivo": "réplica desfasada (se está sincronizando)"}
    valido, motivo = db.validar(mensaje["operacion"])
    return {"voto": "SI" if valido else "NO", "motivo": motivo}


def _al_confirmar(mensaje):
    estado = db.aplicar(mensaje["operacion"], mensaje["version"], mensaje["txid"], mensaje["base"],
                        mensaje.get("descripcion", ""), mensaje.get("origen_tx", "?"),
                        mensaje["origen"], mensaje.get("votos", "?"),
                        mensaje.get("fecha_tx") or red.ahora())
    if estado == "aplicada":
        red.evento("consenso", f"tx {mensaje['version']} aplicada en esta réplica "
                               f"({mensaje.get('votos', '?')} votos): {mensaje.get('descripcion', '')}")
    elif estado == "desfasada":
        sincronizar_en_segundo_plano(mensaje["origen"])
    return {"ok": estado != "desfasada", "estado": estado}


def _al_abortar(mensaje):
    red.evento("consenso", f"{mensaje.get('txid')} abortada por el maestro")
    return {"ok": True}


def _al_preguntar_version(mensaje):
    version, txid = db.huella()
    return {"ok": True, "version": version, "txid": txid}


def _al_pedir_copia(mensaje):
    return {"ok": True, "snapshot": db.exportar()}


# ---------------------------------------------------------------------------
# sincronización de réplicas
# ---------------------------------------------------------------------------

def sincronizar_desde(nodo):
    # pide la copia completa de la bd de otro nodo y la adopta (al reincorporarse o al quedar desfasado)
    with _sincronizando:
        respuesta = red.enviar(nodo, {"tipo": "SINCRONIZAR"}, timeout=20)
        if not respuesta or not respuesta.get("ok") or "snapshot" not in respuesta:
            red.evento("sync", f"no se pudo obtener la copia de la base de datos de {nodo}")
            return False
        copia = respuesta["snapshot"]
        anterior = db.huella()
        if db.importar(copia):
            red.evento("sync", f"base de datos sincronizada con {nodo}: versión {anterior[0]} -> {db.huella()[0]}")
        elif db.huella_de(copia)[0] < anterior[0]:
            # esta réplica es más nueva: se conserva y el maestro la copiará (ver _vigilar_versiones)
            red.evento("sync", f"esta réplica (versión {anterior[0]}) es más reciente que la de {nodo} "
                               f"(versión {db.huella_de(copia)[0]}); se conservan los datos locales")
        return True


def sincronizar_en_segundo_plano(nodo):
    if _sincronizando.locked():
        return      # ya hay una sincronización en curso
    threading.Thread(target=sincronizar_desde, args=(nodo,), daemon=True).start()


def preparar_liderazgo():
    # se ejecuta antes de que este nodo asuma como maestro: si otro nodo vivo tiene una versión
    # más nueva de los datos, primero se copia, así el nuevo maestro nunca arranca atrasado
    with _ronda:
        mia = db.huella()
        respuestas = red.difundir(cluster.nodos_vivos(), {"tipo": "VERSION"}, timeout=2.0)
        mejor_nodo, mejor_version = None, mia[0]
        for nodo, respuesta in sorted(respuestas.items(), key=lambda par: red.id_de(par[0])):
            if respuesta and respuesta.get("version", -1) > mejor_version:
                mejor_nodo, mejor_version = nodo, respuesta["version"]
        if mejor_nodo:
            red.evento("consenso", f"{mejor_nodo} tiene datos más recientes (versión {mejor_version} "
                                   f"contra {mia[0]}); se copian antes de asumir como maestro")
            sincronizar_desde(mejor_nodo)


def _vigilar_versiones():
    # mantiene a todo el clúster en la versión de datos más reciente:
    #   - si este nodo es el maestro y otro nodo vivo reporta una versión mayor (por ejemplo, porque el
    #     maestro arrancó con una bd vieja tras reiniciar todo el clúster), el maestro copia esa bd
    #   - si este nodo es esclavo y el maestro reporta una versión mayor en dos revisiones seguidas
    #     (se le pasó alguna confirmación), se sincroniza con el maestro
    atrasos = 0
    while True:
        time.sleep(3.0)
        try:
            mia = db.huella()[0]
            versiones = cluster.versiones_reportadas()
            if cluster.soy_lider():
                atrasos = 0
                adelantados = [(version, nodo) for nodo, version in versiones.items() if version > mia]
                if adelantados:
                    version, nodo = max(adelantados)
                    with _ronda:
                        if cluster.soy_lider() and db.huella()[0] < version:
                            red.evento("consenso", f"{nodo} tiene datos más recientes (versión {version} "
                                                   f"contra {mia}); el maestro los copia")
                            sincronizar_desde(nodo)
            else:
                maestro = cluster.lider
                if maestro and versiones.get(maestro, -1) > mia:
                    atrasos += 1
                    if atrasos >= 2:
                        atrasos = 0
                        sincronizar_en_segundo_plano(maestro)
                else:
                    atrasos = 0
        except Exception as error:
            red.evento("sync", f"error al revisar versiones: {error}")
