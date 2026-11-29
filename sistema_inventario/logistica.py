# logistica.py
# reglas del negocio de inventario y logística.
#   - planificar(): la ejecuta el maestro. convierte la intención de una sucursal en una operación
#     concreta y determinista (ids, series y a qué sucursal va cada unidad). después esa operación
#     se vota y se replica con consenso.py
#   - vigilancia: hilo del maestro que detecta sucursales caídas y redistribuye su inventario
#   - funciones de servicio (agregar_articulos, comprar, ...): las usa el menú de cualquier sucursal

import collections
import threading
import time

import cluster
import consenso
import db
import red

_ultimo_intento = {}     # id_sucursal -> instante del último intento fallido de cambiar su estado


# ---------------------------------------------------------------------------
# utilidades de reparto
# ---------------------------------------------------------------------------

def sucursales_disponibles(excluir=None):
    # sucursales que pueden recibir o surtir artículos: activas en la bd y con su nodo vivo
    disponibles = []
    for sucursal in db.sucursales():
        if sucursal["id_sucursal"] == excluir or sucursal["estado"] != "ACTIVA":
            continue
        nodo = red.nodo_de_id(sucursal["id_sucursal"])
        if nodo is None or not cluster.esta_vivo(nodo):
            continue
        disponibles.append(sucursal)
    return disponibles


def repartir_por_espacio(cantidad, libres):
    # reparte 'cantidad' unidades una por una: cada unidad va a la sucursal que en ese momento tiene
    # más espacio libre (si empatan, a la de menor id). así el reparto queda equitativo y nunca se
    # rebasa la capacidad. regresa la lista de sucursales destino, una por unidad
    libres = dict(libres)
    destinos = []
    if not libres:
        return destinos
    for _ in range(cantidad):
        destino = max(sorted(libres), key=lambda id_sucursal: libres[id_sucursal])
        if libres[destino] <= 0:
            break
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
    plan = planes.get(intencion)
    if plan is None:
        raise db.ErrorNegocio(f"Intención desconocida: {intencion}")
    try:
        return plan(datos, origen)
    except (KeyError, TypeError, ValueError) as error:
        raise db.ErrorNegocio(f"Datos inválidos para {intencion}: {error}")


def _plan_alta_articulo(datos, origen):
    cantidad = int(datos["cantidad"])
    if cantidad < 1 or cantidad > 500:
        raise db.ErrorNegocio("La cantidad debe estar entre 1 y 500.")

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
            articulo = {"id_articulo": db.siguiente_id("articulos", "id_articulo"),
                        "nombre": nombre, "precio": precio, "ultima_serie": 0}
            nuevo = {"id_articulo": articulo["id_articulo"], "nombre": nombre, "precio": precio}

    # el maestro revisa qué sucursal tiene mayor espacio y reparte ahí las unidades
    disponibles = sucursales_disponibles()
    if not disponibles:
        raise db.ErrorNegocio("No hay sucursales activas para recibir artículos.")
    libres = {s["id_sucursal"]: max(0, s["libre"]) for s in disponibles}
    if sum(libres.values()) < cantidad:
        raise db.ErrorNegocio(f"No hay espacio suficiente: se piden {cantidad} unidades y solo hay "
                              f"{sum(libres.values())} lugares libres en las sucursales activas.")
    destinos = repartir_por_espacio(cantidad, libres)

    # cada unidad recibe un número de serie consecutivo por artículo
    primera = articulo["ultima_serie"] + 1
    unidades = [[primera + i, destino] for i, destino in enumerate(destinos)]
    operacion = {"op": "alta_articulo", "nuevo": nuevo, "id_articulo": articulo["id_articulo"],
                 "unidades": unidades, "ultima_serie": primera + cantidad - 1}

    reparto = collections.defaultdict(list)
    for serie, destino in unidades:
        reparto[str(destino)].append(serie)
    resultado = {"id_articulo": articulo["id_articulo"], "nombre": articulo["nombre"],
                 "nuevo": nuevo is not None, "reparto": dict(reparto),
                 "libre_antes": {str(k): v for k, v in libres.items()}}
    descripcion = f"alta de {cantidad} unidad(es) de '{articulo['nombre']}' pedida por {origen}"
    return operacion, resultado, descripcion


def formato_serie(serie):
    # las series se muestran con al menos 2 dígitos: 1 -> 01
    return f"{int(serie):02d}"


def _plan_venta(datos, origen):
    # una venta = una o varias unidades de un artículo surtidas por una sola sucursal.
    # si el cliente pide más de las que hay en esa sucursal, el menú vende las que hay y
    # pregunta de qué otra sucursal se completa el pedido (cada tramo es una transacción)
    id_articulo = int(datos["id_articulo"])
    id_cliente = int(datos["id_cliente"])
    id_sucursal = int(datos["id_sucursal"])
    cantidad = int(datos.get("cantidad") or 1)
    sucursal_venta = red.id_de(origen)

    articulo = db.articulo(id_articulo)
    if articulo is None:
        raise db.ErrorNegocio(f"No existe el artículo {id_articulo}.")
    cliente = db.cliente(id_cliente)
    if cliente is None:
        raise db.ErrorNegocio(f"No existe el cliente {id_cliente}.")
    if cantidad < 1:
        raise db.ErrorNegocio("La cantidad debe ser al menos 1.")
    if id_sucursal not in {s["id_sucursal"] for s in sucursales_disponibles()}:
        raise db.ErrorNegocio(f"La sucursal {id_sucursal} no está activa.")

    # dentro de la sucursal salen primero las series más antiguas
    candidatas = db.unidades(id_articulo=id_articulo, id_sucursal=id_sucursal)
    if not candidatas:
        raise db.ErrorNegocio(f"La sucursal {id_sucursal} ya no tiene '{articulo['nombre']}'.")
    vendidas = candidatas[:cantidad]

    # guía de envío = idarticulo + serie + sucursal + idcliente (con ceros y guiones para leerla)
    unidades = [[u["serie"], f"{id_articulo:04d}-{u['serie']:04d}-{id_sucursal:02d}-{id_cliente:04d}"]
                for u in vendidas]
    operacion = {"op": "venta", "id_articulo": id_articulo, "id_sucursal": id_sucursal,
                 "id_cliente": id_cliente, "sucursal_venta": sucursal_venta, "unidades": unidades,
                 "precio": articulo["precio"], "fecha": red.ahora()}
    resultado = dict(operacion, articulo=articulo["nombre"], cliente=cliente["nombre"],
                     solicitadas=cantidad, vendidas=len(unidades))
    series = ", ".join(formato_serie(serie) for serie, _ in unidades)
    descripcion = (f"venta de {len(unidades)} '{articulo['nombre']}' (series {series}) "
                   f"de la sucursal {id_sucursal} a {cliente['nombre']}")
    return operacion, resultado, descripcion


def _plan_alta_cliente(datos, origen):
    nombre = str(datos.get("nombre") or "").strip()
    if not nombre:
        raise db.ErrorNegocio("El nombre del cliente es obligatorio.")
    id_cliente = db.siguiente_id("clientes", "id_cliente")
    operacion = {"op": "alta_cliente", "id_cliente": id_cliente, "nombre": nombre,
                 "telefono": str(datos.get("telefono") or "").strip(),
                 "direccion": str(datos.get("direccion") or "").strip(),
                 "id_sucursal": red.id_de(origen)}
    return operacion, dict(operacion), f"alta del cliente {id_cliente} '{nombre}' desde {origen}"


def _plan_actualizar_cliente(datos, origen):
    id_cliente = int(datos["id_cliente"])
    actual = db.cliente(id_cliente)
    if actual is None:
        raise db.ErrorNegocio(f"No existe el cliente {id_cliente}.")

    # los campos que vienen vacíos (none) conservan su valor actual
    def valor(campo):
        nuevo = datos.get(campo)
        return actual[campo] if nuevo is None else str(nuevo).strip()

    nombre = valor("nombre")
    if not nombre:
        raise db.ErrorNegocio("El nombre del cliente no puede quedar vacío.")
    operacion = {"op": "actualizar_cliente", "id_cliente": id_cliente, "nombre": nombre,
                 "telefono": valor("telefono"), "direccion": valor("direccion")}
    return operacion, dict(operacion), f"actualización del cliente {id_cliente} desde {origen}"


def _plan_estado_sucursal(datos, origen):
    id_sucursal = int(datos["id_sucursal"])
    estado = datos["estado"]
    if estado not in ("ACTIVA", "CAIDA"):
        raise db.ErrorNegocio(f"Estado inválido: {estado}")
    sucursal = db.sucursal(id_sucursal)
    if sucursal is None:
        raise db.ErrorNegocio(f"No existe la sucursal {id_sucursal}.")
    if sucursal["estado"] == estado:
        raise db.ErrorNegocio(f"La sucursal {id_sucursal} ya está {estado}.")

    movimientos = []
    sin_lugar = 0
    if estado == "CAIDA":
        # las unidades de la sucursal caída se reparten entre las demás según su espacio libre
        libres = {s["id_sucursal"]: max(0, s["libre"]) for s in sucursales_disponibles(excluir=id_sucursal)}
        unidades = db.unidades(id_sucursal=id_sucursal)
        destinos = repartir_por_espacio(len(unidades), libres)
        movimientos = [[u["id_articulo"], u["serie"], id_sucursal, destino]
                       for u, destino in zip(unidades, destinos)]
        sin_lugar = len(unidades) - len(movimientos)

    reparto = collections.Counter(str(m[3]) for m in movimientos)
    operacion = {"op": "estado_sucursal", "id_sucursal": id_sucursal, "estado": estado,
                 "movimientos": movimientos}
    resultado = {"id_sucursal": id_sucursal, "estado": estado, "movidas": len(movimientos),
                 "sin_lugar": sin_lugar, "reparto": dict(reparto)}
    if estado == "CAIDA":
        destinos_texto = ", ".join(f"S{k}: {v}" for k, v in sorted(reparto.items())) or "ninguna"
        descripcion = (f"sucursal {id_sucursal} marcada como CAIDA; {len(movimientos)} unidad(es) "
                       f"redistribuidas ({destinos_texto})")
        if sin_lugar:
            descripcion += f"; {sin_lugar} sin lugar disponible"
    else:
        descripcion = f"sucursal {id_sucursal} reactivada"
    return operacion, resultado, descripcion


def _plan_reequilibrar(datos, origen):
    # mueve unidades de la sucursal con menos espacio libre a la que tiene más, hasta que la
    # diferencia de espacio libre entre ellas sea de una unidad como máximo
    disponibles = sucursales_disponibles()
    if len(disponibles) < 2:
        raise db.ErrorNegocio("Se necesitan al menos dos sucursales activas para reequilibrar.")
    libres = {s["id_sucursal"]: s["libre"] for s in disponibles}
    ubicacion = {s["id_sucursal"]: [(u["id_articulo"], u["serie"])
                                    for u in db.unidades(id_sucursal=s["id_sucursal"])]
                 for s in disponibles}
    movimientos = []
    while True:
        llena = min(sorted(libres), key=lambda s: libres[s])
        vacia = max(sorted(libres), key=lambda s: libres[s])
        if libres[vacia] - libres[llena] <= 1 or not ubicacion[llena]:
            break
        # se mueve una pieza del artículo que más abunda en la sucursal llena
        conteo = collections.Counter(id_articulo for id_articulo, _ in ubicacion[llena])
        id_articulo = max(sorted(conteo), key=lambda a: conteo[a])
        unidad = max(u for u in ubicacion[llena] if u[0] == id_articulo)
        ubicacion[llena].remove(unidad)
        ubicacion[vacia].append(unidad)
        libres[llena] += 1
        libres[vacia] -= 1
        movimientos.append([unidad[0], unidad[1], llena, vacia])
    if not movimientos:
        raise db.ErrorNegocio("El inventario ya está equilibrado entre las sucursales activas.")
    operacion = {"op": "reequilibrar", "movimientos": movimientos}
    resultado = {"movidas": len(movimientos)}
    return operacion, resultado, f"reequilibrio de inventario: {len(movimientos)} unidad(es) movidas"


# ---------------------------------------------------------------------------
# vigilancia de sucursales (solo actúa en el maestro)
# ---------------------------------------------------------------------------

def iniciar():
    threading.Thread(target=_vigilar_sucursales, daemon=True).start()


def _vigilar_sucursales():
    while True:
        time.sleep(2.0)
        if not cluster.soy_lider():
            continue
        try:
            _revisar_sucursales()
        except Exception as error:
            red.evento("maestro", f"error al revisar las sucursales: {error}")


def _revisar_sucursales():
    # compara el estado guardado en la bd con lo que ve el detector de fallas y corrige las
    # diferencias por consenso: sucursal caída -> redistribuir; sucursal que regresa -> reactivar
    for sucursal in db.sucursales():
        id_sucursal = sucursal["id_sucursal"]
        nodo = red.nodo_de_id(id_sucursal)
        if nodo is None:
            continue
        if time.monotonic() - _ultimo_intento.get(id_sucursal, -1e9) < 10:
            continue    # se reintenta cada 10 s para no saturar si el consenso falló
        conexion = "VIVO" if nodo == red.MI_NODO else cluster.estado_nodo(nodo)

        if sucursal["estado"] == "ACTIVA" and conexion == "CAIDO":
            red.evento("maestro", f"falla detectada en {sucursal['nombre']} ({nodo}): se redistribuyen "
                                  f"sus {sucursal['en_inventario']} artículo(s) entre las demás sucursales")
            _aplicar_cambio_estado(id_sucursal, "CAIDA")
        elif sucursal["estado"] == "CAIDA" and conexion == "VIVO":
            red.evento("maestro", f"{sucursal['nombre']} ({nodo}) volvió a responder: se reactiva")
            _aplicar_cambio_estado(id_sucursal, "ACTIVA")


def _aplicar_cambio_estado(id_sucursal, estado):
    respuesta = consenso.coordinar("estado_sucursal", {"id_sucursal": id_sucursal, "estado": estado},
                                   red.MI_NODO)
    if respuesta["ok"]:
        _ultimo_intento.pop(id_sucursal, None)
        resultado = respuesta["resultado"]
        if estado == "CAIDA":
            texto = f"redistribución terminada: {resultado['movidas']} unidad(es) movidas"
            if resultado["sin_lugar"]:
                texto += f", {resultado['sin_lugar']} sin lugar (se quedan hasta que la sucursal regrese)"
            red.evento("maestro", texto)
    else:
        _ultimo_intento[id_sucursal] = time.monotonic()
        red.evento("maestro", f"no se pudo actualizar la sucursal {id_sucursal}: {respuesta['mensaje']}")


# ---------------------------------------------------------------------------
# servicios que usa el menú de cualquier sucursal
# ---------------------------------------------------------------------------

def agregar_articulos(cantidad, id_articulo=None, nombre=None, precio=None):
    return consenso.proponer("alta_articulo", {"cantidad": cantidad, "id_articulo": id_articulo,
                                               "nombre": nombre, "precio": precio})


def comprar(id_articulo, id_cliente, id_sucursal, cantidad):
    # se debe llamar dentro de exclusion.seccion_critica("articulo:<id>")
    return consenso.proponer("venta", {"id_articulo": id_articulo, "id_cliente": id_cliente,
                                       "id_sucursal": id_sucursal, "cantidad": cantidad})


def registrar_cliente(nombre, telefono, direccion):
    return consenso.proponer("alta_cliente", {"nombre": nombre, "telefono": telefono,
                                              "direccion": direccion})


def actualizar_cliente(id_cliente, nombre=None, telefono=None, direccion=None):
    return consenso.proponer("actualizar_cliente", {"id_cliente": id_cliente, "nombre": nombre,
                                                    "telefono": telefono, "direccion": direccion})


def reequilibrar():
    return consenso.proponer("reequilibrar", {})
