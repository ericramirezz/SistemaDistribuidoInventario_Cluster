# db.py
# base de datos de cada sucursal con sqlite (viene incluido en python, no necesita servidor).
#
# replicación total: los 4 nodos guardan la base completa (todas las sucursales, artículos,
# clientes, inventario y guías). los cambios solo entran por consenso.py, que manda aplicar la
# misma operación en todos los nodos y en el mismo orden, así las 4 copias quedan idénticas.
#
# el inventario está distribuido porque cada caja (fila de la tabla inventario) pertenece a una
# sucursal (columna id_sucursal), y el maestro decide a qué sucursal va cada una.
#
# la base es persistente: vive en datos/inventario_nodo<n>.db y solo se crea con los datos
# iniciales si el archivo no existe.

import os
import sqlite3
import threading

RUTA = None                      # ruta del archivo .db de este nodo
_candado = threading.Lock()      # dentro de un nodo solo hay una escritura a la vez


class ErrorNegocio(Exception):
    # errores de las reglas del negocio: sin existencias, sin espacio, cliente que no existe, etc.
    pass


# orden de padres a hijos: así se insertan; para borrar se recorre al revés
TABLAS = ["sucursales", "articulos", "clientes", "inventario", "guias", "transacciones"]

ESQUEMA = """
CREATE TABLE IF NOT EXISTS sucursales (
    id_sucursal  INTEGER PRIMARY KEY,                    -- es el mismo id del nodo en config.json
    nombre       TEXT    NOT NULL,
    ciudad       TEXT    NOT NULL,
    capacidad    INTEGER NOT NULL,                       -- cajas que caben en la sucursal
    estado       TEXT    NOT NULL DEFAULT 'ACTIVA'       -- activa o caida
);

CREATE TABLE IF NOT EXISTS articulos (
    id_articulo  INTEGER PRIMARY KEY,
    nombre       TEXT    NOT NULL UNIQUE,
    precio       REAL    NOT NULL,                       -- precio por caja
    ultima_serie INTEGER NOT NULL DEFAULT 0              -- último número de serie asignado
);

CREATE TABLE IF NOT EXISTS clientes (
    id_cliente   INTEGER PRIMARY KEY,
    nombre       TEXT    NOT NULL,
    telefono     TEXT    NOT NULL DEFAULT '',
    direccion    TEXT    NOT NULL DEFAULT '',
    id_sucursal  INTEGER NOT NULL REFERENCES sucursales(id_sucursal)  -- donde se registró
);

-- una fila por caja física; (id_articulo, serie) la identifica
CREATE TABLE IF NOT EXISTS inventario (
    id_articulo  INTEGER NOT NULL REFERENCES articulos(id_articulo),
    serie        INTEGER NOT NULL,
    id_sucursal  INTEGER NOT NULL REFERENCES sucursales(id_sucursal), -- sucursal que la guarda
    PRIMARY KEY (id_articulo, serie)
);

-- una fila por caja vendida. id_guia = idarticulo-serie-sucursal-idcliente
CREATE TABLE IF NOT EXISTS guias (
    id_guia        TEXT    PRIMARY KEY,
    id_articulo    INTEGER NOT NULL REFERENCES articulos(id_articulo),
    serie          INTEGER NOT NULL,
    id_sucursal    INTEGER NOT NULL REFERENCES sucursales(id_sucursal), -- sucursal que surte
    id_cliente     INTEGER NOT NULL REFERENCES clientes(id_cliente),
    sucursal_venta INTEGER NOT NULL REFERENCES sucursales(id_sucursal), -- donde se hizo la compra
    precio         REAL    NOT NULL,
    fecha          TEXT    NOT NULL
);

-- bitácora del consenso: una fila por cambio confirmado. la última fila es la versión de la réplica
CREATE TABLE IF NOT EXISTS transacciones (
    version      INTEGER PRIMARY KEY,
    txid         TEXT    NOT NULL UNIQUE,
    operacion    TEXT    NOT NULL,
    descripcion  TEXT    NOT NULL,
    origen       TEXT    NOT NULL,                       -- nodo que pidió el cambio
    maestro      TEXT    NOT NULL,                       -- nodo que coordinó la votación
    votos        TEXT    NOT NULL,
    fecha        TEXT    NOT NULL
);
"""

# datos iniciales: son iguales en los 4 nodos, así todas las réplicas arrancan en la versión 0
SUCURSALES_BASE = {
    # id: (nombre, ciudad)
    1: ("Sucursal Acapulco", "Acapulco, Gro."),
    2: ("Sucursal Pedregal", "Coyoacán, CDMX"),
    3: ("Sucursal Azcapotzalco", "Azcapotzalco, CDMX"),
    4: ("Sucursal Naucalpan", "Naucalpan, Edo. Méx."),
}
CAPACIDAD_BASE = 50

ARTICULOS_BASE = [
    # mariscos de mayoreo: cada unidad es una caja o lote que se vende completo
    # (id, nombre, precio por caja, cajas iniciales)
    (1, "Camarón jumbo 10 kg", 3850.00, 8),
    (2, "Pulpo maya 10 kg", 2900.00, 8),
    (3, "Filete de tilapia 10 kg", 1250.00, 8),
    (4, "Ostión en concha 100 pz", 1100.00, 8),
    (5, "Huachinango 10 kg", 2600.00, 8),
    (6, "Jaiba azul 10 kg", 1400.00, 8),
    (7, "Calamar gigante 10 kg", 1150.00, 8),
]

CLIENTES_BASE = [
    # clientes de mayoreo: restaurantes, hoteles y pescaderías
    # (id, nombre, teléfono, dirección, sucursal donde se registró)
    (1, "Marisquería La Quebrada", "7441234567", "Av. Costera Miguel Alemán 120, Acapulco", 1),
    (2, "Restaurante Mar del Sur", "5523456789", "Periférico Sur 4500, Pedregal, CDMX", 2),
    (3, "Cocteles El Güero", "5534567890", "Av. Aquiles Serdán 900, Azcapotzalco, CDMX", 3),
    (4, "Pescadería San Bartolo", "5545678901", "Blvd. Manuel Ávila Camacho 500, Naucalpan", 4),
    (5, "Hotel Costa Azul", "7446789012", "Av. Cuauhtémoc 300, Acapulco", 1),
    (6, "Mariscos El Faro", "5527890123", "Av. San Jerónimo 1500, CDMX", 2),
]


# ---------------------------------------------------------------------------
# conexión y utilidades
# ---------------------------------------------------------------------------

def _conectar():
    conexion = sqlite3.connect(RUTA, timeout=15)
    conexion.row_factory = sqlite3.Row             # filas como diccionarios: fila["nombre"]
    conexion.execute("PRAGMA foreign_keys = ON")   # sqlite revisa las referencias entre tablas
    return conexion


def _consultar(sql, parametros=()):
    # ejecuta un select y regresa una lista de diccionarios
    conexion = _conectar()
    try:
        return [dict(fila) for fila in conexion.execute(sql, parametros)]
    finally:
        conexion.close()


def _exigir(condicion, mensaje):
    if not condicion:
        raise ErrorNegocio(mensaje)


# ---------------------------------------------------------------------------
# creación de la base de datos
# ---------------------------------------------------------------------------

def inicializar(nombre_nodo, ids_sucursales, carpeta):
    # abre (o crea) el archivo de la bd. si está vacía, carga los datos iniciales.
    # regresa true si se creó desde cero
    global RUTA
    RUTA = os.path.join(carpeta, f"inventario_{nombre_nodo}.db")
    conexion = _conectar()
    try:
        conexion.execute("PRAGMA journal_mode = WAL")    # permite leer mientras otro hilo escribe
        conexion.executescript(ESQUEMA)                  # crea las tablas que no existan
        vacia = conexion.execute("SELECT COUNT(*) FROM sucursales").fetchone()[0] == 0
        if vacia:
            _cargar_datos_iniciales(conexion, sorted(ids_sucursales))
            conexion.commit()
        return vacia
    finally:
        conexion.close()


def _cargar_datos_iniciales(conexion, ids):
    for id_sucursal in ids:
        nombre, ciudad = SUCURSALES_BASE.get(id_sucursal, (f"Sucursal {id_sucursal}", "Sin ciudad"))
        conexion.execute("INSERT INTO sucursales VALUES (?, ?, ?, ?, 'ACTIVA')",
                         (id_sucursal, nombre, ciudad, CAPACIDAD_BASE))

    # las cajas iniciales se reparten por turnos (1, 2, 3, 4, 1, 2...). como todas las sucursales
    # empiezan vacías e iguales, es lo mismo que la regla del maestro de "mayor espacio libre"
    turno = 0
    for id_articulo, nombre, precio, cantidad in ARTICULOS_BASE:
        conexion.execute("INSERT INTO articulos VALUES (?, ?, ?, ?)", (id_articulo, nombre, precio, cantidad))
        for serie in range(1, cantidad + 1):
            id_sucursal = ids[turno % len(ids)]
            conexion.execute("INSERT INTO inventario VALUES (?, ?, ?)", (id_articulo, serie, id_sucursal))
            turno += 1

    for id_cliente, nombre, telefono, direccion, id_sucursal in CLIENTES_BASE:
        if id_sucursal not in ids:
            id_sucursal = ids[0]
        conexion.execute("INSERT INTO clientes VALUES (?, ?, ?, ?, ?)",
                         (id_cliente, nombre, telefono, direccion, id_sucursal))


# ---------------------------------------------------------------------------
# consultas (solo lectura, sobre la réplica local)
# ---------------------------------------------------------------------------

def _huella(conexion):
    fila = conexion.execute("SELECT version, txid FROM transacciones ORDER BY version DESC LIMIT 1").fetchone()
    if fila is None:
        return (0, "inicial")              # todavía no hay cambios: versión 0
    return (fila["version"], fila["txid"])


def huella():
    # (versión, txid de la última transacción). si dos réplicas tienen la misma huella, son iguales
    conexion = _conectar()
    try:
        return _huella(conexion)
    finally:
        conexion.close()


def sucursales():
    # cada sucursal con sus cajas en inventario y su espacio libre
    return _consultar("""
        SELECT s.id_sucursal, s.nombre, s.ciudad, s.capacidad, s.estado,
               COUNT(i.serie)               AS en_inventario,
               s.capacidad - COUNT(i.serie) AS libre
        FROM sucursales s
        LEFT JOIN inventario i ON i.id_sucursal = s.id_sucursal
        GROUP BY s.id_sucursal
        ORDER BY s.id_sucursal""")


def sucursal(id_sucursal):
    for s in sucursales():
        if s["id_sucursal"] == id_sucursal:
            return s
    return None


def articulos():
    # cada artículo con el total de cajas que hay en todas las sucursales
    return _consultar("""
        SELECT a.id_articulo, a.nombre, a.precio, a.ultima_serie,
               COUNT(i.serie) AS existencias
        FROM articulos a
        LEFT JOIN inventario i ON i.id_articulo = a.id_articulo
        GROUP BY a.id_articulo
        ORDER BY a.id_articulo""")


def articulo(id_articulo):
    for a in articulos():
        if a["id_articulo"] == id_articulo:
            return a
    return None


def articulo_por_nombre(nombre):
    for a in articulos():
        if a["nombre"].lower() == nombre.strip().lower():
            return a
    return None


def existencias():
    # cajas de cada artículo en cada sucursal: {(id_articulo, id_sucursal): cantidad}
    filas = _consultar("SELECT id_articulo, id_sucursal, COUNT(*) AS cantidad "
                       "FROM inventario GROUP BY id_articulo, id_sucursal")
    return {(f["id_articulo"], f["id_sucursal"]): f["cantidad"] for f in filas}


def unidades(id_articulo=None, id_sucursal=None):
    # lista de cajas (artículo, serie, sucursal); se puede filtrar por artículo y/o por sucursal
    sql = ("SELECT i.id_articulo, a.nombre, i.serie, i.id_sucursal "
           "FROM inventario i JOIN articulos a ON a.id_articulo = i.id_articulo WHERE 1 = 1")
    parametros = []
    if id_articulo is not None:
        sql += " AND i.id_articulo = ?"
        parametros.append(id_articulo)
    if id_sucursal is not None:
        sql += " AND i.id_sucursal = ?"
        parametros.append(id_sucursal)
    return _consultar(sql + " ORDER BY i.id_articulo, i.serie", parametros)


def clientes():
    return _consultar("""
        SELECT c.id_cliente, c.nombre, c.telefono, c.direccion, c.id_sucursal, s.nombre AS sucursal
        FROM clientes c
        JOIN sucursales s ON s.id_sucursal = c.id_sucursal
        ORDER BY c.id_cliente""")


def cliente(id_cliente):
    for c in clientes():
        if c["id_cliente"] == id_cliente:
            return c
    return None


def guias(id_cliente=None, limite=50):
    sql = """
        SELECT g.id_guia, g.id_articulo, a.nombre AS articulo, g.serie, g.id_sucursal,
               g.id_cliente, c.nombre AS cliente, g.sucursal_venta, g.precio, g.fecha
        FROM guias g
        JOIN articulos a ON a.id_articulo = g.id_articulo
        JOIN clientes c ON c.id_cliente = g.id_cliente"""
    parametros = []
    if id_cliente is not None:
        sql += " WHERE g.id_cliente = ?"
        parametros.append(id_cliente)
    sql += " ORDER BY g.rowid DESC LIMIT ?"            # las más recientes primero
    parametros.append(limite)
    return _consultar(sql, parametros)


def transacciones(limite=20):
    return _consultar("SELECT * FROM transacciones ORDER BY version DESC LIMIT ?", (limite,))


def siguiente_id_articulo():
    return _consultar("SELECT COALESCE(MAX(id_articulo), 0) + 1 AS id FROM articulos")[0]["id"]


def siguiente_id_cliente():
    return _consultar("SELECT COALESCE(MAX(id_cliente), 0) + 1 AS id FROM clientes")[0]["id"]


# ---------------------------------------------------------------------------
# escritura: operaciones que llegan por consenso
# ---------------------------------------------------------------------------

def _ejecutar(conexion, op):
    # ejecuta una operación ya calculada por el maestro. todas las réplicas ejecutan exactamente
    # lo mismo (por eso aquí no se inventan ids ni series: ya vienen en la operación)
    tipo = op["op"]

    if tipo == "alta_articulo":
        if op["nuevo"]:                                   # artículo que no existía en el catálogo
            nuevo = op["nuevo"]
            conexion.execute("INSERT INTO articulos VALUES (?, ?, ?, 0)",
                             (nuevo["id_articulo"], nuevo["nombre"], nuevo["precio"]))
        for serie, id_sucursal in op["unidades"]:         # una fila por caja nueva
            conexion.execute("INSERT INTO inventario VALUES (?, ?, ?)", (op["id_articulo"], serie, id_sucursal))
        conexion.execute("UPDATE articulos SET ultima_serie = ? WHERE id_articulo = ?",
                         (op["ultima_serie"], op["id_articulo"]))
        _revisar_capacidad(conexion)

    elif tipo == "venta":
        for serie, id_guia in op["unidades"]:
            # 1. se saca la caja del inventario (si ya no está, alguien la vendió antes)
            cursor = conexion.execute(
                "DELETE FROM inventario WHERE id_articulo = ? AND serie = ? AND id_sucursal = ?",
                (op["id_articulo"], serie, op["id_sucursal"]))
            _exigir(cursor.rowcount == 1, "la unidad ya no está disponible (¿se vendió en otra sucursal?)")
            # 2. se guarda su guía de envío
            conexion.execute("INSERT INTO guias VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                             (id_guia, op["id_articulo"], serie, op["id_sucursal"], op["id_cliente"],
                              op["sucursal_venta"], op["precio"], op["fecha"]))

    elif tipo == "alta_cliente":
        conexion.execute("INSERT INTO clientes VALUES (?, ?, ?, ?, ?)",
                         (op["id_cliente"], op["nombre"], op["telefono"], op["direccion"], op["id_sucursal"]))

    elif tipo == "actualizar_cliente":
        cursor = conexion.execute("UPDATE clientes SET nombre = ?, telefono = ?, direccion = ? WHERE id_cliente = ?",
                                  (op["nombre"], op["telefono"], op["direccion"], op["id_cliente"]))
        _exigir(cursor.rowcount == 1, "el cliente no existe")

    elif tipo == "estado_sucursal":
        # marcar una sucursal como caida (y mover sus cajas) o reactivarla
        cursor = conexion.execute("UPDATE sucursales SET estado = ? WHERE id_sucursal = ?",
                                  (op["estado"], op["id_sucursal"]))
        _exigir(cursor.rowcount == 1, "la sucursal no existe")
        _mover(conexion, op["movimientos"])

    elif tipo == "reequilibrar":
        _mover(conexion, op["movimientos"])

    else:
        raise ErrorNegocio(f"operación desconocida: {tipo}")


def _mover(conexion, movimientos):
    # cada movimiento es [id_articulo, serie, sucursal_origen, sucursal_destino]
    for id_articulo, serie, desde, hacia in movimientos:
        cursor = conexion.execute(
            "UPDATE inventario SET id_sucursal = ? WHERE id_articulo = ? AND serie = ? AND id_sucursal = ?",
            (hacia, id_articulo, serie, desde))
        _exigir(cursor.rowcount == 1, f"la unidad {id_articulo}-{serie} no está en la sucursal {desde}")
    _revisar_capacidad(conexion)


def _revisar_capacidad(conexion):
    # ninguna sucursal puede tener más cajas que su capacidad
    llena = conexion.execute("""
        SELECT s.id_sucursal FROM sucursales s
        JOIN inventario i ON i.id_sucursal = s.id_sucursal
        GROUP BY s.id_sucursal
        HAVING COUNT(*) > s.capacidad""").fetchone()
    _exigir(llena is None, f"la sucursal {llena[0] if llena else ''} excedería su capacidad")


def validar(operacion):
    # fase 1 del consenso: se ejecuta la operación y luego se deshace (rollback).
    # si no hubo error, la réplica vota sí
    with _candado:
        conexion = _conectar()
        try:
            _ejecutar(conexion, operacion)
            return True, ""
        except (sqlite3.Error, ErrorNegocio, KeyError, TypeError, ValueError) as error:
            return False, str(error)
        finally:
            conexion.rollback()                           # nunca se guarda nada al validar
            conexion.close()


def aplicar(tx):
    # fase 2 del consenso: guarda la transacción 'tx' solo si esta réplica está justo en la versión
    # anterior. regresa "aplicada", "duplicada" (ya la tenía) o "desfasada" (le faltan cambios)
    with _candado:
        conexion = _conectar()
        try:
            actual = _huella(conexion)
            if actual[0] >= tx["version"]:
                return "duplicada"
            if actual != (tx["version"] - 1, tx["base"]):
                return "desfasada"
            _ejecutar(conexion, tx["operacion"])
            conexion.execute("INSERT INTO transacciones VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                             (tx["version"], tx["txid"], tx["operacion"]["op"], tx["descripcion"],
                              tx["origen"], tx["maestro"], tx["votos"], tx["fecha"]))
            conexion.commit()                             # todo o nada
            return "aplicada"
        except BaseException:
            conexion.rollback()
            raise
        finally:
            conexion.close()


# ---------------------------------------------------------------------------
# copia completa (para sincronizar un nodo que regresa o que se atrasó)
# ---------------------------------------------------------------------------

def exportar():
    # regresa {tabla: [filas]} con toda la bd. se toma el candado para que ninguna escritura
    # cambie los datos a media copia
    with _candado:
        conexion = _conectar()
        try:
            return {tabla: [dict(fila) for fila in conexion.execute(f"SELECT * FROM {tabla} ORDER BY rowid")]
                    for tabla in TABLAS}
        finally:
            conexion.close()


def huella_de(copia):
    # versión y txid de una copia exportada (la transacción más alta que trae)
    transacciones_copia = copia.get("transacciones") or []
    if not transacciones_copia:
        return (0, "inicial")
    ultima = max(transacciones_copia, key=lambda fila: fila["version"])
    return (ultima["version"], ultima["txid"])


def importar(copia):
    # reemplaza toda la bd local por la copia, en una sola transacción.
    # nunca se retrocede: si la copia es más vieja o igual que la réplica local, no se importa.
    # regresa true si se importó
    with _candado:
        conexion = _conectar()
        try:
            actual = _huella(conexion)
            nueva = huella_de(copia)
            if nueva[0] < actual[0] or nueva == actual:
                return False
            for tabla in reversed(TABLAS):                # se borra de hijos a padres
                conexion.execute(f"DELETE FROM {tabla}")
            for tabla in TABLAS:                          # se inserta de padres a hijos
                for fila in copia[tabla]:
                    columnas = ", ".join(fila)
                    signos = ", ".join("?" for _ in fila)
                    conexion.execute(f"INSERT INTO {tabla} ({columnas}) VALUES ({signos})", list(fila.values()))
            conexion.commit()
            return True
        except BaseException:
            conexion.rollback()
            raise
        finally:
            conexion.close()
