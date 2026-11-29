# logistica.py
# reglas del negocio del mayorista de mariscos.
#   - planificar(): solo la ejecuta el maestro. convierte la petición de una sucursal en una
#     operación exacta (ids, series, a qué sucursal va cada caja). luego consenso.py la vota y la
#     replica en todos los nodos
#   - vigilancia: hilo del maestro que detecta sucursales caídas y reparte sus cajas
#   - servicios (agregar_articulos, comprar...): los usa el menú de cualquier sucursal

import threading
import time

import cluster
import consenso
import db
import red

_ultimo_intento = {}     # id_sucursal -> momento del último intento fallido de cambiar su estado


# ---------------------------------------------------------------------------
# utilidades
# ---------------------------------------------------------------------------

def formato_serie(serie):
    # las series se muestran con al menos 2 dígitos: 1 -> "01"
    return f"{int(serie):02d}"


def sucursales_disponibles(excluir=None):
    # sucursales que pueden recibir o surtir cajas: activas en la bd y con su nodo encendido
    disponibles = []
    for sucursal in db.sucursales():
        nodo = red.nodo_de_id(sucursal["id_sucursal"])
        if sucursal["id_sucursal"] == excluir or sucursal["estado"] != "ACTIVA":
            continue
        if nodo is None or not cluster.esta_vivo(nodo):
            continue
        disponibles.append(sucursal)
    return disponibles


def repartir_por_espacio(cantidad, libres):
    # reparte las cajas una por una: cada caja va a la sucursal que en ese momento tiene más
    # espacio libre (si empatan, a la de menor id). así el reparto es equitativo y nunca se
    # rebasa la capacidad.
    # libres = {id_sucursal: lugares libres}. regresa la lista de destinos, uno por caja
    libres = dict(libres)                                 # copia para no modificar el original
    destinos = []
    for _ in range(cantidad):
        if not libres:
            break
        destino = max(sorted(libres), key=lambda id_sucursal: libres[id_sucursal])
        if libres[destino] <= 0:
            break                                         # ya no cabe en ninguna
        destinos.append(destino)
        libres[destino] -= 1
    return destinos


# ---------------------------------------------------------------------------
# planificador (solo lo ejecuta el maestro)
# ---------------------------------------------------------------------------

def planificar(intencion, datos, origen):
    # regresa (operacion, resultado, descripcion) o lanza db.errornegocio si no se puede hacer
    planes = {
        "alta_articulo": _plan_alta_articulo,
        "venta": _plan_venta,
        "alta_cliente": _plan_alta_cliente,
        "actualizar_cliente": _plan_actualizar_cliente,
        "estado_sucursal": _plan_estado_sucursal,
        "reequilibrar": _plan_reequilibrar,
    }
    if intencion not in planes:
        raise db.ErrorNegocio(f"Intención desconocida: {intencion}")
    try:
        return planes[intencion](datos, origen)
    except (KeyError, TypeError, ValueError) as error:
        raise db.ErrorNegocio(f"Datos inválidos para {intencion}: {error}")


def _plan_alta_articulo(datos, origen):
    cantidad = int(datos["cantidad"])
    if cantidad < 1 or cantidad > 500:
        raise db.ErrorNegocio("La cantidad debe estar entre 1 y 500.")

    # 1. ¿artículo existente o nuevo?
    nuevo = None
    if datos.get("id_articulo"):
        articulo = db.articulo(int(datos["id_articulo"]))
        if articulo is None:
            raise db.ErrorNegocio(f"No existe el artículo {datos['id_articulo']}.")
    else:
        nombre = str(datos.get("nombre") or "").strip()
        precio = round(float(datos.get("precio") or 0), 2)
        if not nombre:
            raise db.ErrorNegocio("El nombre del artículo es obligatorio.")
        if precio < 0:
            raise db.ErrorNegocio("El precio no puede ser negativo.")
        articulo = db.articulo_por_nombre(nombre)
        if articulo is None:
            # artículo nuevo: el maestro le asigna el siguiente id
            nuevo = {"id_articulo": db.siguiente_id_articulo(), "nombre": nombre, "precio": precio}
            articulo = dict(nuevo, ultima_serie=0)

    # 2. el maestro revisa el espacio libre de cada sucursal y reparte
    libres = {s["id_sucursal"]: max(0, s["libre"]) for s in sucursales_disponibles()}
    if not libres:
        raise db.ErrorNegocio("No hay sucursales activas para recibir artículos.")
    if sum(libres.values()) < cantidad:
        raise db.ErrorNegocio(f"No hay espacio suficiente: se piden {cantidad} unidades y solo hay "
                              f"{sum(libres.values())} lugares libres en las sucursales activas.")
    destinos = repartir_por_espacio(cantidad, libres)

    # 3. cada caja recibe el siguiente número de serie de su artículo
    primera = articulo["ultima_serie"] + 1
    unidades = [[primera + i, destino] for i, destino in enumerate(destinos)]   # [serie, sucursal]
    operacion = {"op": "alta_articulo", "nuevo": nuevo, "id_articulo": articulo["id_articulo"],
                 "unidades": unidades, "ultima_serie": primera + cantidad - 1}

    # resultado para mostrar en pantalla: qué series fueron a cada sucursal
    reparto = {}
    for serie, destino in unidades:
        reparto.setdefault(str(destino), []).append(serie)
    resultado = {"id_articulo": articulo["id_articulo"], "nombre": articulo["nombre"],
                 "nuevo": nuevo is not None, "reparto": reparto,
                 "libre_antes": {str(k): v for k, v in libres.items()}}
    descripcion = f"alta de {cantidad} unidad(es) de '{articulo['nombre']}' pedida por {origen}"
    return operacion, resultado, descripcion


def _plan_venta(datos, origen):
    # una venta = una o varias cajas de un artículo que surte una sola sucursal.
    # si se piden más de las que tiene esa sucursal, el menú vende las que hay y pregunta de qué
    # otra sucursal completar el pedido (cada parte es una transacción distinta)
    id_articulo = int(datos["id_articulo"])
    id_cliente = int(datos["id_cliente"])
    id_sucursal = int(datos["id_sucursal"])
    cantidad = int(datos["cantidad"])

    articulo = db.articulo(id_articulo)
    cliente = db.cliente(id_cliente)
    if articulo is None:
        raise db.ErrorNegocio(f"No existe el artículo {id_articulo}.")
    if cliente is None:
        raise db.ErrorNegocio(f"No existe el cliente {id_cliente}.")
    if cantidad < 1:
        raise db.ErrorNegocio("La cantidad debe ser al menos 1.")
    if id_sucursal not in [s["id_sucursal"] for s in sucursales_disponibles()]:
        raise db.ErrorNegocio(f"La sucursal {id_sucursal} no está activa.")

    # salen primero las series más antiguas de esa sucursal
    cajas = db.unidades(id_articulo=id_articulo, id_sucursal=id_sucursal)[:cantidad]
    if not cajas:
        raise db.ErrorNegocio(f"La sucursal {id_sucursal} ya no tiene '{articulo['nombre']}'.")

    # guía de envío = idarticulo-serie-sucursal-idcliente, con ceros a la izquierda
    unidades = []
    for caja in cajas:
        id_guia = f"{id_articulo:04d}-{caja['serie']:04d}-{id_sucursal:02d}-{id_cliente:04d}"
        unidades.append([caja["serie"], id_guia])
    operacion = {"op": "venta", "id_articulo": id_articulo, "id_sucursal": id_sucursal,
                 "id_cliente": id_cliente, "sucursal_venta": red.id_de(origen), "unidades": unidades,
                 "precio": articulo["precio"], "fecha": red.ahora()}
    resultado = dict(operacion, articulo=articulo["nombre"], cliente=cliente["nombre"], vendidas=len(unidades))
    series = ", ".join(formato_serie(serie) for serie, _ in unidades)
    descripcion = (f"venta de {len(unidades)} '{articulo['nombre']}' (series {series}) "
                   f"de la sucursal {id_sucursal} a {cliente['nombre']}")
    return operacion, resultado, descripcion


def _plan_alta_cliente(datos, origen):
    nombre = str(datos.get("nombre") or "").strip()
    if not nombre:
        raise db.ErrorNegocio("El nombre del cliente es obligatorio.")
    id_cliente = db.siguiente_id_cliente()
    operacion = {"op": "alta_cliente", "id_cliente": id_cliente, "nombre": nombre,
                 "telefono": str(datos.get("telefono") or "").strip(),
                 "direccion": str(datos.get("direccion") or "").strip(),
                 "id_sucursal": red.id_de(origen)}
    return operacion, operacion, f"alta del cliente {id_cliente} '{nombre}' desde {origen}"


def _plan_actualizar_cliente(datos, origen):
    id_cliente = int(datos["id_cliente"])
    actual = db.cliente(id_cliente)
    if actual is None:
        raise db.ErrorNegocio(f"No existe el cliente {id_cliente}.")
    # los campos que llegan vacíos (none) conservan su valor actual
    nuevos = {}
    for campo in ("nombre", "telefono", "direccion"):
        valor = datos.get(campo)
        nuevos[campo] = actual[campo] if valor is None else str(valor).strip()
    if not nuevos["nombre"]:
        raise db.ErrorNegocio("El nombre del cliente no puede quedar vacío.")
    operacion = dict(nuevos, op="actualizar_cliente", id_cliente=id_cliente)
    return operacion, operacion, f"actualización del cliente {id_cliente} desde {origen}"


def _plan_estado_sucursal(datos, origen):
    id_sucursal = int(datos["id_sucursal"])
    estado = datos["estado"]                              # "caida" o "activa"
    sucursal = db.sucursal(id_sucursal)
    if sucursal is None:
        raise db.ErrorNegocio(f"No existe la sucursal {id_sucursal}.")
    if sucursal["estado"] == estado:
        raise db.ErrorNegocio(f"La sucursal {id_sucursal} ya está {estado}.")

    movimientos = []
    sin_lugar = 0
    if estado == "CAIDA":
        # las cajas de la sucursal caída se reparten entre las demás según su espacio libre
        libres = {s["id_sucursal"]: max(0, s["libre"]) for s in sucursales_disponibles(excluir=id_sucursal)}
        cajas = db.unidades(id_sucursal=id_sucursal)
        destinos = repartir_por_espacio(len(cajas), libres)
        for caja, destino in zip(cajas, destinos):
            movimientos.append([caja["id_articulo"], caja["serie"], id_sucursal, destino])
        sin_lugar = len(cajas) - len(movimientos)         # las que no cupieron en ningún lado

    operacion = {"op": "estado_sucursal", "id_sucursal": id_sucursal, "estado": estado,
                 "movimientos": movimientos}
    resultado = {"movidas": len(movimientos), "sin_lugar": sin_lugar}
    if estado == "CAIDA":
        por_destino = {}
        for movimiento in movimientos:
            por_destino[movimiento[3]] = por_destino.get(movimiento[3], 0) + 1
        texto = ", ".join(f"S{k}: {v}" for k, v in sorted(por_destino.items())) or "ninguna"
        descripcion = f"sucursal {id_sucursal} marcada como CAIDA; {len(movimientos)} unidad(es) redistribuidas ({texto})"
        if sin_lugar:
            descripcion += f"; {sin_lugar} sin lugar disponible"
    else:
        descripcion = f"sucursal {id_sucursal} reactivada"
    return operacion, resultado, descripcion


def _plan_reequilibrar(datos, origen):
    # mueve cajas de la sucursal más llena a la más vacía, una por una, hasta que la diferencia
    # de espacio libre entre ellas sea de 1 como máximo
    disponibles = sucursales_disponibles()
    if len(disponibles) < 2:
        raise db.ErrorNegocio("Se necesitan al menos dos sucursales activas para reequilibrar.")
    libres = {s["id_sucursal"]: s["libre"] for s in disponibles}
    cajas = {s["id_sucursal"]: [(u["id_articulo"], u["serie"]) for u in db.unidades(id_sucursal=s["id_sucursal"])]
             for s in disponibles}
    movimientos = []
    while True:
        llena = min(sorted(libres), key=lambda s: libres[s])     # la de menos espacio libre
        vacia = max(sorted(libres), key=lambda s: libres[s])     # la de más espacio libre
        if libres[vacia] - libres[llena] <= 1 or not cajas[llena]:
            break                                                # ya está equilibrado
        caja = cajas[llena].pop()                                # se mueve la última caja de la llena
        cajas[vacia].append(caja)
        libres[llena] += 1
        libres[vacia] -= 1
        movimientos.append([caja[0], caja[1], llena, vacia])
    if not movimientos:
        raise db.ErrorNegocio("El inventario ya está equilibrado entre las sucursales activas.")
    operacion = {"op": "reequilibrar", "movimientos": movimientos}
    return operacion, {"movidas": len(movimientos)}, f"reequilibrio de inventario: {len(movimientos)} unidad(es) movidas"


# ---------------------------------------------------------------------------
# vigilancia de sucursales (solo actúa en el maestro)
# ---------------------------------------------------------------------------

def iniciar():
    threading.Thread(target=_vigilar_sucursales, daemon=True).start()


def _vigilar_sucursales():
    while True:
        time.sleep(2.0)
        if cluster.soy_lider():
            try:
                _revisar_sucursales()
            except Exception as error:
                red.evento("maestro", f"error al revisar las sucursales: {error}")


def _revisar_sucursales():
    # compara el estado guardado en la bd con lo que ve el detector de fallas:
    #   sucursal activa cuyo nodo se cayó -> se marca caída y se reparten sus cajas
    #   sucursal caída cuyo nodo regresó  -> se reactiva
    for sucursal in db.sucursales():
        id_sucursal = sucursal["id_sucursal"]
        nodo = red.nodo_de_id(id_sucursal)
        if nodo is None:
            continue
        if id_sucursal in _ultimo_intento and time.monotonic() - _ultimo_intento[id_sucursal] < 10:
            continue                                      # si falló hace poco, se espera 10 s
        conexion = cluster.estado_nodo(nodo)              # "vivo", "caido" o "desconocido"

        if sucursal["estado"] == "ACTIVA" and conexion == "CAIDO":
            red.evento("maestro", f"falla detectada en {sucursal['nombre']} ({nodo}): se redistribuyen "
                                  f"sus {sucursal['en_inventario']} artículo(s) entre las demás sucursales")
            _cambiar_estado(id_sucursal, "CAIDA")
        elif sucursal["estado"] == "CAIDA" and conexion == "VIVO":
            red.evento("maestro", f"{sucursal['nombre']} ({nodo}) volvió a responder: se reactiva")
            _cambiar_estado(id_sucursal, "ACTIVA")


def _cambiar_estado(id_sucursal, estado):
    # el cambio de estado también pasa por consenso, como cualquier otro cambio
    respuesta = consenso.coordinar("estado_sucursal", {"id_sucursal": id_sucursal, "estado": estado}, red.MI_NODO)
    if not respuesta["ok"]:
        _ultimo_intento[id_sucursal] = time.monotonic()
        red.evento("maestro", f"no se pudo actualizar la sucursal {id_sucursal}: {respuesta['mensaje']}")
        return
    _ultimo_intento.pop(id_sucursal, None)
    if estado == "CAIDA":
        resultado = respuesta["resultado"]
        texto = f"redistribución terminada: {resultado['movidas']} unidad(es) movidas"
        if resultado["sin_lugar"]:
            texto += f", {resultado['sin_lugar']} sin lugar (se quedan hasta que la sucursal regrese)"
        red.evento("maestro", texto)


# ---------------------------------------------------------------------------
# servicios que usa el menú (cualquier sucursal). todos pasan por consenso
# ---------------------------------------------------------------------------

def agregar_articulos(cantidad, id_articulo=None, nombre=None, precio=None):
    return consenso.proponer("alta_articulo", {"cantidad": cantidad, "id_articulo": id_articulo,
                                               "nombre": nombre, "precio": precio})


def comprar(id_articulo, id_cliente, id_sucursal, cantidad):
    # se llama con el candado "articulo:<id>" tomado (exclusión mutua)
    return consenso.proponer("venta", {"id_articulo": id_articulo, "id_cliente": id_cliente,
                                       "id_sucursal": id_sucursal, "cantidad": cantidad})


def registrar_cliente(nombre, telefono, direccion):
    return consenso.proponer("alta_cliente", {"nombre": nombre, "telefono": telefono, "direccion": direccion})


def actualizar_cliente(id_cliente, nombre=None, telefono=None, direccion=None):
    return consenso.proponer("actualizar_cliente", {"id_cliente": id_cliente, "nombre": nombre,
                                                    "telefono": telefono, "direccion": direccion})


def reequilibrar():
    return consenso.proponer("reequilibrar", {})
