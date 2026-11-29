# db.py
# base de datos local de cada sucursal (sqlite, viene incluido en python).
#
# cada nodo guarda una réplica completa. los cambios solo entran por el protocolo de consenso
# (consenso.py), que manda aplicar la misma operación en todos los nodos y en el mismo orden,
# así todas las réplicas pasan por los mismos estados y quedan idénticas.
#
# el inventario general está distribuido porque cada unidad física pertenece a una sucursal
# (columna id_sucursal de la tabla inventario) y el maestro decide dónde queda cada unidad.

import os
import sqlite3
import threading
from contextlib import contextmanager

RUTA = None
_candado = threading.RLock()     # dentro de un mismo nodo solo hay una escritura a la vez


class ErrorNegocio(Exception):
    # errores de las reglas del negocio: sin existencias, sin espacio, cliente inexistente, etc.
    pass


# orden de padres a hijos (para insertar); para borrar se recorre al revés
TABLAS = ["sucursales", "articulos", "clientes", "inventario", "guias", "transacciones"]

ESQUEMA = """
CREATE TABLE IF NOT EXISTS sucursales (
    id_sucursal  INTEGER PRIMARY KEY,                    -- es el mismo id del nodo en config.json
    nombre       TEXT    NOT NULL,
    ciudad       TEXT    NOT NULL,
    capacidad    INTEGER NOT NULL CHECK (capacidad > 0), -- espacio máximo en unidades
    estado       TEXT    NOT NULL DEFAULT 'ACTIVA'
                 CHECK (estado IN ('ACTIVA', 'CAIDA'))
);

CREATE TABLE IF NOT EXISTS articulos (
    id_articulo  INTEGER PRIMARY KEY,
    nombre       TEXT    NOT NULL UNIQUE,
    precio       REAL    NOT NULL CHECK (precio >= 0),
    ultima_serie INTEGER NOT NULL DEFAULT 0              -- último número de serie asignado
);

CREATE TABLE IF NOT EXISTS clientes (
    id_cliente   INTEGER PRIMARY KEY,
    nombre       TEXT    NOT NULL,
    telefono     TEXT    NOT NULL DEFAULT '',
    direccion    TEXT    NOT NULL DEFAULT '',
    id_sucursal  INTEGER NOT NULL REFERENCES sucursales(id_sucursal)  -- donde se registró
);

-- cada fila es una unidad física; (id_articulo, serie) la identifica de forma única
CREATE TABLE IF NOT EXISTS inventario (
    id_articulo  INTEGER NOT NULL REFERENCES articulos(id_articulo),
    serie        INTEGER NOT NULL,
    id_sucursal  INTEGER NOT NULL REFERENCES sucursales(id_sucursal), -- sucursal que la guarda
    PRIMARY KEY (id_articulo, serie)
);

-- guía de envío: id_guia = idarticulo + serie + sucursal + idcliente
CREATE TABLE IF NOT EXISTS guias (
    id_guia        TEXT    PRIMARY KEY,
    id_articulo    INTEGER NOT NULL REFERENCES articulos(id_articulo),
    serie          INTEGER NOT NULL,
    id_sucursal    INTEGER NOT NULL REFERENCES sucursales(id_sucursal), -- sucursal que surte
    id_cliente     INTEGER NOT NULL REFERENCES clientes(id_cliente),
    sucursal_venta INTEGER NOT NULL REFERENCES sucursales(id_sucursal), -- donde se compró
    precio         REAL    NOT NULL,
    fecha          TEXT    NOT NULL
);

-- bitácora de transacciones confirmadas por consenso; la última fila es la versión de la réplica
CREATE TABLE IF NOT EXISTS transacciones (
    version      INTEGER PRIMARY KEY,
    txid         TEXT    NOT NULL UNIQUE,
    operacion    TEXT    NOT NULL,
    descripcion  TEXT    NOT NULL,
    origen       TEXT    NOT NULL,                       -- nodo que pidió el cambio
    maestro      TEXT    NOT NULL,                       -- nodo que coordinó el consenso
    votos        TEXT    NOT NULL,
    fecha        TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_inventario_sucursal ON inventario(id_sucursal);
"""

# datos semilla: son iguales en los 4 nodos, así todas las réplicas arrancan en la versión 0
SUCURSALES_BASE = {
    1: ("Sucursal Acapulco", "Acapulco, Gro."),
    2: ("Sucursal Pedregal", "Coyoacán, CDMX"),
    3: ("Sucursal Azcapotzalco", "Azcapotzalco, CDMX"),
    4: ("Sucursal Naucalpan", "Naucalpan, Edo. Méx."),
}
CAPACIDAD_BASE = 50

ARTICULOS_BASE = [
    # inventario de mariscos de mayoreo: cada unidad es una caja o lote que se vende completo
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
# conexión
# ---------------------------------------------------------------------------

def _conectar():
    conexion = sqlite3.connect(RUTA, timeout=15)
    conexion.row_factory = sqlite3.Row
    conexion.execute("PRAGMA foreign_keys = ON")
    return conexion


@contextmanager
def _transaccion():
    # abre una transacción de escritura; si algo falla se deshace completa (rollback)
    conexion = _conectar()
    try:
        conexion.execute("BEGIN IMMEDIATE")
        yield conexion
        conexion.commit()
    except BaseException:
        conexion.rollback()
        raise
    finally:
        conexion.close()


def _consultar(sql, parametros=()):
    conexion = _conectar()
    try:
        return [dict(fila) for fila in conexion.execute(sql, parametros).fetchall()]
    finally:
        conexion.close()


def _consultar_uno(sql, parametros=()):
    filas = _consultar(sql, parametros)
    return filas[0] if filas else None


def _exigir(condicion, mensaje):
    if not condicion:
        raise ErrorNegocio(mensaje)


# ---------------------------------------------------------------------------
# creación de la base de datos
# ---------------------------------------------------------------------------

def inicializar(nombre_nodo, ids_sucursales, carpeta):
    # crea el archivo de la bd (si no existe), las tablas y los datos semilla.
    # regresa true si la bd se creó desde cero
    global RUTA
    RUTA = os.path.join(carpeta, f"inventario_{nombre_nodo}.db")
    conexion = _conectar()
    try:
        conexion.execute("PRAGMA journal_mode = WAL")   # lecturas y escrituras sin bloquearse
        conexion.executescript(ESQUEMA)
        vacia = conexion.execute("SELECT COUNT(*) FROM sucursales").fetchone()[0] == 0
    finally:
        conexion.close()
    if vacia:
        with _candado, _transaccion() as conexion:
            _cargar_datos_iniciales(conexion, sorted(ids_sucursales))
    return vacia


def _cargar_datos_iniciales(conexion, ids):
    for id_sucursal in ids:
        nombre, ciudad = SUCURSALES_BASE.get(id_sucursal, (f"Sucursal {id_sucursal}", "Sin ciudad"))
        conexion.execute(
            "INSERT INTO sucursales (id_sucursal, nombre, ciudad, capacidad, estado) "
            "VALUES (?, ?, ?, ?, 'ACTIVA')",
            (id_sucursal, nombre, ciudad, CAPACIDAD_BASE))

    # las unidades iniciales se reparten con la misma regla del maestro (mayor espacio libre).
    # como todas las sucursales arrancan vacías y con la misma capacidad, eso equivale a turnarse
    turno = 0
    for id_articulo, nombre, precio, cantidad in ARTICULOS_BASE:
        conexion.execute(
            "INSERT INTO articulos (id_articulo, nombre, precio, ultima_serie) VALUES (?, ?, ?, ?)",
            (id_articulo, nombre, precio, cantidad))
        for serie in range(1, cantidad + 1):
            conexion.execute(
                "INSERT INTO inventario (id_articulo, serie, id_sucursal) VALUES (?, ?, ?)",
                (id_articulo, serie, ids[turno % len(ids)]))
            turno += 1

    for id_cliente, nombre, telefono, direccion, id_sucursal in CLIENTES_BASE:
        if id_sucursal not in ids:
            id_sucursal = ids[0]
        conexion.execute(
            "INSERT INTO clientes (id_cliente, nombre, telefono, direccion, id_sucursal) "
            "VALUES (?, ?, ?, ?, ?)",
            (id_cliente, nombre, telefono, direccion, id_sucursal))


# ---------------------------------------------------------------------------
# consultas (solo lectura, sobre la réplica local)
# ---------------------------------------------------------------------------

def _huella(conexion):
    fila = conexion.execute(
        "SELECT version, txid FROM transacciones ORDER BY version DESC LIMIT 1").fetchone()
    return (fila["version"], fila["txid"]) if fila else (0, "inicial")


def huella():
    # (versión, txid de la última transacción): sirve para saber si dos réplicas son iguales
    conexion = _conectar()
    try:
        return _huella(conexion)
    finally:
        conexion.close()


def sucursales():
    return _consultar("""
        SELECT s.id_sucursal, s.nombre, s.ciudad, s.capacidad, s.estado,
               COUNT(i.serie) AS en_inventario,
               s.capacidad - COUNT(i.serie) AS libre
        FROM sucursales s
        LEFT JOIN inventario i ON i.id_sucursal = s.id_sucursal
        GROUP BY s.id_sucursal
        ORDER BY s.id_sucursal""")


def sucursal(id_sucursal):
    return next((s for s in sucursales() if s["id_sucursal"] == id_sucursal), None)


def articulos():
    return _consultar("""
        SELECT a.id_articulo, a.nombre, a.precio, a.ultima_serie,
               COUNT(i.serie) AS existencias
        FROM articulos a
        LEFT JOIN inventario i ON i.id_articulo = a.id_articulo
        GROUP BY a.id_articulo
        ORDER BY a.id_articulo""")


def articulo(id_articulo):
    return next((a for a in articulos() if a["id_articulo"] == id_articulo), None)


def articulo_por_nombre(nombre):
    fila = _consultar_uno(
        "SELECT id_articulo FROM articulos WHERE lower(nombre) = lower(?)", (nombre.strip(),))
    return articulo(fila["id_articulo"]) if fila else None


def existencias():
    # matriz artículo x sucursal: {(id_articulo, id_sucursal): cantidad}
    filas = _consultar("""
        SELECT id_articulo, id_sucursal, COUNT(*) AS cantidad
        FROM inventario
        GROUP BY id_articulo, id_sucursal""")
    return {(f["id_articulo"], f["id_sucursal"]): f["cantidad"] for f in filas}


def unidades(id_articulo=None, id_sucursal=None):
    sql = """
        SELECT i.id_articulo, a.nombre, i.serie, i.id_sucursal
        FROM inventario i
        JOIN articulos a ON a.id_articulo = i.id_articulo"""
    condiciones, parametros = [], []
    if id_articulo is not None:
        condiciones.append("i.id_articulo = ?")
        parametros.append(id_articulo)
    if id_sucursal is not None:
        condiciones.append("i.id_sucursal = ?")
        parametros.append(id_sucursal)
    if condiciones:
        sql += " WHERE " + " AND ".join(condiciones)
    sql += " ORDER BY i.id_articulo, i.serie"
    return _consultar(sql, parametros)


def clientes():
    return _consultar("""
        SELECT c.id_cliente, c.nombre, c.telefono, c.direccion, c.id_sucursal,
               s.nombre AS sucursal
        FROM clientes c
        JOIN sucursales s ON s.id_sucursal = c.id_sucursal
        ORDER BY c.id_cliente""")


def cliente(id_cliente):
    return next((c for c in clientes() if c["id_cliente"] == id_cliente), None)


def guias(id_cliente=None, limite=30):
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
    sql += " ORDER BY g.rowid DESC LIMIT ?"
    parametros.append(limite)
    return _consultar(sql, parametros)


def transacciones(limite=20):
    return _consultar("SELECT * FROM transacciones ORDER BY version DESC LIMIT ?", (limite,))


def siguiente_id(tabla, columna):
    # solo se permiten estas combinaciones para no armar sql con texto arbitrario
    if (tabla, columna) not in {("articulos", "id_articulo"), ("clientes", "id_cliente")}:
        raise ValueError("tabla o columna no permitida")
    fila = _consultar_uno(f"SELECT COALESCE(MAX({columna}), 0) + 1 AS siguiente FROM {tabla}")
    return fila["siguiente"]


# ---------------------------------------------------------------------------
# escritura: operaciones que llegan por consenso
# ---------------------------------------------------------------------------

def _ejecutar(conexion, op):
    # ejecuta una operación concreta (ya calculada por el maestro) dentro de una transacción.
    # todas las réplicas ejecutan exactamente lo mismo, por eso no se generan ids aquí
    tipo = op.get("op")

    if tipo == "alta_articulo":
        nuevo = op.get("nuevo")
        if nuevo:
            conexion.execute(
                "INSERT INTO articulos (id_articulo, nombre, precio, ultima_serie) VALUES (?, ?, ?, 0)",
                (nuevo["id_articulo"], nuevo["nombre"], nuevo["precio"]))
        for serie, id_sucursal in op["unidades"]:
            conexion.execute(
                "INSERT INTO inventario (id_articulo, serie, id_sucursal) VALUES (?, ?, ?)",
                (op["id_articulo"], serie, id_sucursal))
        cursor = conexion.execute(
            "UPDATE articulos SET ultima_serie = ? WHERE id_articulo = ?",
            (op["ultima_serie"], op["id_articulo"]))
        _exigir(cursor.rowcount == 1, "el artículo no existe")
        _revisar_capacidad(conexion)

    elif tipo == "venta":
        # por cada unidad vendida: se descuenta del inventario y se guarda su guía de envío
        for serie, id_guia in op["unidades"]:
            cursor = conexion.execute(
                "DELETE FROM inventario WHERE id_articulo = ? AND serie = ? AND id_sucursal = ?",
                (op["id_articulo"], serie, op["id_sucursal"]))
            _exigir(cursor.rowcount == 1, "la unidad ya no está disponible (¿se vendió en otra sucursal?)")
            conexion.execute(
                "INSERT INTO guias (id_guia, id_articulo, serie, id_sucursal, id_cliente, "
                "sucursal_venta, precio, fecha) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (id_guia, op["id_articulo"], serie, op["id_sucursal"], op["id_cliente"],
                 op["sucursal_venta"], op["precio"], op["fecha"]))

    elif tipo == "alta_cliente":
        conexion.execute(
            "INSERT INTO clientes (id_cliente, nombre, telefono, direccion, id_sucursal) "
            "VALUES (?, ?, ?, ?, ?)",
            (op["id_cliente"], op["nombre"], op["telefono"], op["direccion"], op["id_sucursal"]))

    elif tipo == "actualizar_cliente":
        cursor = conexion.execute(
            "UPDATE clientes SET nombre = ?, telefono = ?, direccion = ? WHERE id_cliente = ?",
            (op["nombre"], op["telefono"], op["direccion"], op["id_cliente"]))
        _exigir(cursor.rowcount == 1, "el cliente no existe")

    elif tipo == "estado_sucursal":
        cursor = conexion.execute(
            "UPDATE sucursales SET estado = ? WHERE id_sucursal = ?",
            (op["estado"], op["id_sucursal"]))
        _exigir(cursor.rowcount == 1, "la sucursal no existe")
        _mover(conexion, op.get("movimientos", []))

    elif tipo == "reequilibrar":
        _mover(conexion, op["movimientos"])

    else:
        raise ErrorNegocio(f"operación desconocida: {tipo}")


def _mover(conexion, movimientos):
    # cada movimiento es [id_articulo, serie, sucursal_origen, sucursal_destino]
    for id_articulo, serie, desde, hacia in movimientos:
        cursor = conexion.execute(
            "UPDATE inventario SET id_sucursal = ? "
            "WHERE id_articulo = ? AND serie = ? AND id_sucursal = ?",
            (hacia, id_articulo, serie, desde))
        _exigir(cursor.rowcount == 1, f"la unidad {id_articulo}-{serie} no está en la sucursal {desde}")
    _revisar_capacidad(conexion)


def _revisar_capacidad(conexion):
    fila = conexion.execute("""
        SELECT s.id_sucursal
        FROM sucursales s
        JOIN inventario i ON i.id_sucursal = s.id_sucursal
        GROUP BY s.id_sucursal
        HAVING COUNT(*) > s.capacidad
        LIMIT 1""").fetchone()
    if fila is not None:
        raise ErrorNegocio(f"la sucursal {fila[0]} excedería su capacidad")


def validar(operacion):
    # fase 1 del consenso: se ejecuta la operación y se deshace (rollback). si no truena, el voto es sí
    with _candado:
        conexion = _conectar()
        try:
            conexion.execute("BEGIN IMMEDIATE")
            _ejecutar(conexion, operacion)
            return True, ""
        except (sqlite3.Error, ErrorNegocio, KeyError, TypeError, ValueError) as error:
            return False, str(error)
        finally:
            conexion.rollback()
            conexion.close()


def aplicar(operacion, version, txid, base, descripcion, origen, maestro, votos, fecha):
    # fase 2 del consenso: aplica la transacción solo si esta réplica está justo en la versión
    # anterior (base). regresa "aplicada", "duplicada" (ya la tenía) o "desfasada" (le faltan cambios)
    with _candado, _transaccion() as conexion:
        actual = _huella(conexion)
        if actual[0] >= version:
            return "duplicada"
        if actual != (version - 1, base):
            return "desfasada"
        _ejecutar(conexion, operacion)
        conexion.execute(
            "INSERT INTO transacciones (version, txid, operacion, descripcion, origen, maestro, "
            "votos, fecha) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (version, txid, operacion["op"], descripcion, origen, maestro, votos, fecha))
        return "aplicada"


# ---------------------------------------------------------------------------
# copia completa (para sincronizar un nodo que se reincorpora o que quedó desfasado)
# ---------------------------------------------------------------------------

def exportar():
    conexion = _conectar()
    try:
        conexion.execute("BEGIN")    # una sola transacción de lectura = copia consistente
        return {
            tabla: [dict(fila) for fila in conexion.execute(f"SELECT * FROM {tabla} ORDER BY rowid")]
            for tabla in TABLAS
        }
    finally:
        conexion.rollback()
        conexion.close()


def huella_de(copia):
    filas = copia.get("transacciones") or []
    if not filas:
        return (0, "inicial")
    ultima = max(filas, key=lambda fila: fila["version"])
    return (ultima["version"], ultima["txid"])


def importar(copia):
    # reemplaza toda la réplica local por la copia recibida, en una sola transacción.
    # nunca se retrocede: si la copia es más vieja que la réplica local (o es igual) no se importa.
    # regresa true si se importó
    nueva = huella_de(copia)
    with _candado, _transaccion() as conexion:
        actual = _huella(conexion)
        if nueva[0] < actual[0] or nueva == actual:
            return False
        for tabla in reversed(TABLAS):
            conexion.execute(f"DELETE FROM {tabla}")
        for tabla in TABLAS:
            # solo se aceptan columnas que existen en la tabla (protección contra datos raros)
            validas = {columna[1] for columna in conexion.execute(f"PRAGMA table_info({tabla})")}
            for fila in copia.get(tabla, []):
                columnas = [c for c in fila if c in validas]
                marcas = ", ".join("?" for _ in columnas)
                conexion.execute(
                    f"INSERT INTO {tabla} ({', '.join(columnas)}) VALUES ({marcas})",
                    [fila[c] for c in columnas])
        return True
