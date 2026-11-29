# main.py
# programa de cada sucursal (nodo): arranca los servicios distribuidos y muestra el menú.
#
# uso en las máquinas virtuales:      python3 main.py
# uso para pruebas en una sola pc:    python3 main.py --config config.local.json --nodo nodo2
#
# módulos:
#   red.py        comunicación tcp + json con ack (evolución del primer entregable)
#   cluster.py    latidos, detección de fallas y elección del maestro (bully)
#   exclusion.py  exclusión mutua centralizada (candados) para no vender dos veces
#   consenso.py   votación en dos fases (2pc) para cada cambio y sincronización de réplicas
#   logistica.py  reglas del negocio: reparto por espacio, ventas, guías, redistribución
#   db.py         base de datos sqlite de este nodo (réplica completa)

import argparse
import sys
import time

import cluster
import consenso
import db
import exclusion
import logistica
import red

LINEA = "=" * 72
SUBLINEA = "  " + "-" * 70


# ---------------------------------------------------------------------------
# arranque del nodo
# ---------------------------------------------------------------------------

def arrancar(ruta_config, nodo):
    # 1. leer config.json y abrir (o crear) la base de datos
    red.cargar_configuracion(ruta_config, nodo)
    ids = [datos["id"] for datos in red.NODOS.values()]
    bd_nueva = db.inicializar(red.MI_NODO, ids, red.CARPETA_DATOS)
    mis_datos = red.NODOS[red.MI_NODO]
    print(LINEA)
    print(f"  Iniciando {red.MI_NODO} ({db.sucursal(red.MI_ID)['nombre']}) en {mis_datos['ip']}:{mis_datos['puerto']}")
    print(f"  Base de datos: {db.RUTA}" + ("  (creada con datos iniciales)" if bd_nueva else ""))
    print(LINEA)

    # 2. conectar los módulos entre sí
    consenso.planificador = logistica.planificar          # el consenso usa las reglas del negocio
    cluster.antes_de_ser_maestro = [consenso.preparar_liderazgo, exclusion.reiniciar]
    cluster.iniciar()          # registra latido, eleccion, coordinador... y arranca los latidos
    consenso.iniciar()         # registra preparar, confirmar, abortar, sincronizar...
    exclusion.iniciar()        # registra candado_solicitar y candado_liberar

    # 3. abrir el servidor tcp
    try:
        red.iniciar_servidor()
    except OSError as error:
        sys.exit(f"[!] No se pudo abrir el puerto {mis_datos['puerto']}: {error}. "
                 "¿Ya hay otra instancia del programa corriendo?")

    # 4. buscar al maestro y copiar su bd (por si este nodo estuvo apagado y se atrasó)
    print("  [arranque] buscando al nodo maestro en la red...")
    maestro = cluster.descubrir()
    if maestro:
        print(f"  [arranque] el maestro actual es {maestro}; sincronizando la base de datos...")
        consenso.sincronizar_desde(maestro)
    else:
        print("  [arranque] no se encontró un maestro activo; se convocará una elección")

    # 5. participar en las elecciones y, si soy maestro, vigilar las sucursales
    cluster.comenzar(maestro)
    logistica.iniciar()

    # 6. esperar a que haya maestro para mostrar el menú con el rol correcto (máximo 15 s)
    limite = time.monotonic() + 15
    while cluster.lider is None and time.monotonic() < limite:
        time.sleep(0.3)
    time.sleep(1.0)


# ---------------------------------------------------------------------------
# lectura de datos del teclado
# ---------------------------------------------------------------------------

def pausa():
    input("\n  Presiona Enter para continuar...")


def leer_texto(mensaje, obligatorio=False):
    while True:
        valor = input(mensaje).strip()
        if valor or not obligatorio:
            return valor
        print("  [!] Este dato es obligatorio.")


def leer_entero(mensaje, minimo=None, maximo=None, opcional=False):
    # pide un número entero hasta que sea válido. si opcional y se deja vacío, regresa none
    while True:
        valor = input(mensaje).strip()
        if valor == "" and opcional:
            return None
        if not valor.isdigit():
            print("  [!] Escribe un número entero.")
        elif minimo is not None and int(valor) < minimo:
            print(f"  [!] El valor mínimo es {minimo}.")
        elif maximo is not None and int(valor) > maximo:
            print(f"  [!] El valor máximo es {maximo}.")
        else:
            return int(valor)


def leer_precio(mensaje):
    while True:
        valor = input(mensaje).strip().replace(",", "").replace("$", "")
        try:
            precio = float(valor)
        except ValueError:
            print("  [!] Escribe un número (por ejemplo 1499.90).")
            continue
        if precio < 0:
            print("  [!] El precio no puede ser negativo.")
            continue
        return precio


def confirmar(mensaje):
    return input(mensaje).strip().lower() in ("s", "si", "sí")


# ---------------------------------------------------------------------------
# formatos para mostrar
# ---------------------------------------------------------------------------

def dinero(cantidad):
    return f"{cantidad:.2f}"


def nombre_sucursal(id_sucursal):
    sucursal = db.sucursal(id_sucursal)
    return f"S{id_sucursal} {sucursal['nombre']}" if sucursal else f"S{id_sucursal}"


def compactar(series):
    # muestra las series en tramos: [1, 2, 3, 5, 7, 8] -> "01-03, 05, 07-08"
    series = sorted(series)
    tramos = []                                     # lista de [inicio, fin]
    for serie in series:
        if tramos and serie == tramos[-1][1] + 1:
            tramos[-1][1] = serie                   # continúa el tramo actual
        else:
            tramos.append([serie, serie])           # empieza un tramo nuevo
    textos = []
    for inicio, fin in tramos:
        if inicio == fin:
            textos.append(logistica.formato_serie(inicio))
        else:
            textos.append(f"{logistica.formato_serie(inicio)}-{logistica.formato_serie(fin)}")
    return ", ".join(textos) or "-"


def estado_sucursal(sucursal):
    # estado que se ve en pantalla: junta el estado guardado en la bd con lo que se sabe de la red.
    # una sucursal cuyo nodo todavía no se enciende sale "sin iniciar" (no se marca caída en la bd
    # para no repartir su inventario mientras las vms van arrancando)
    if sucursal["estado"] == "CAIDA":
        return "CAIDA"
    nodo = red.nodo_de_id(sucursal["id_sucursal"])
    conexion = cluster.estado_nodo(nodo) if nodo else "DESCONOCIDO"
    return {"VIVO": "ACTIVA", "CAIDO": "SIN CONEXIÓN", "DESCONOCIDO": "SIN INICIAR"}[conexion]


def cajas_disponibles(id_articulo):
    # {id_sucursal: cajas} de las sucursales encendidas que tienen el artículo
    existencias = db.existencias()
    disponibles = {}
    for sucursal in logistica.sucursales_disponibles():
        cantidad = existencias.get((id_articulo, sucursal["id_sucursal"]), 0)
        if cantidad > 0:
            disponibles[sucursal["id_sucursal"]] = cantidad
    return disponibles


def mostrar_error(respuesta):
    print(f"\n  [!] {respuesta.get('mensaje') or respuesta.get('error') or 'La operación no se realizó.'}")


# ---------------------------------------------------------------------------
# 1 y 2. inventario
# ---------------------------------------------------------------------------

def mostrar_encabezado():
    rol = "MAESTRO" if cluster.soy_lider() else "ESCLAVO"
    activos = len(cluster.nodos_vivos()) + 1                  # +1 = este nodo
    print("\n" + LINEA)
    print("  SISTEMA DISTRIBUIDO DE INVENTARIO Y LOGÍSTICA")
    print(f"  {db.sucursal(red.MI_ID)['nombre']} (S{red.MI_ID}) | nodo: {red.MI_NODO} | rol: {rol}")
    print(f"  Maestro: {cluster.lider or '(elección en curso)'} | nodos activos: {activos}/{len(red.NODOS)} "
          f"| versión de datos: {db.huella()[0]}")
    print(LINEA)


def ver_inventario_general():
    sucursales = db.sucursales()
    existencias = db.existencias()
    # encabezado de columnas: s1 s2 s3 s4 (con * si la sucursal no está activa)
    columnas = ""
    for s in sucursales:
        etiqueta = f"S{s['id_sucursal']}" + ("*" if estado_sucursal(s) != "ACTIVA" else "")
        columnas += f"{etiqueta:>6}"

    print("\n  INVENTARIO GENERAL DISTRIBUIDO (unidades por sucursal)")
    print(SUBLINEA)
    print(f"  {'ID':>3}  {'Artículo':<24}{'Precio':>12}{columnas}{'Total':>7}")
    print(SUBLINEA)
    for articulo in db.articulos():
        celdas = ""
        for s in sucursales:
            celdas += f"{existencias.get((articulo['id_articulo'], s['id_sucursal']), 0):>6}"
        print(f"  {articulo['id_articulo']:>3}  {articulo['nombre'][:23]:<24}{dinero(articulo['precio']):>12}"
              f"{celdas}{articulo['existencias']:>7}")
    print(SUBLINEA)
    for titulo, campo in (("Inventario", "en_inventario"), ("Espacio libre", "libre"), ("Capacidad", "capacidad")):
        celdas = "".join(f"{s[campo]:>6}" for s in sucursales)
        print(f"  {'':>3}  {titulo:<24}{'':>12}{celdas}{sum(s[campo] for s in sucursales):>7}")
    print()
    notas = {"ACTIVA": "",
             "CAIDA": "  <- CAÍDA (sus artículos se redistribuyeron)",
             "SIN INICIAR": "  <- SIN INICIAR (su nodo aún no se enciende)",
             "SIN CONEXIÓN": "  <- SIN CONEXIÓN (su nodo dejó de responder)"}
    for s in sucursales:
        print(f"  S{s['id_sucursal']} = {s['nombre']} ({s['ciudad']}){notas[estado_sucursal(s)]}")
    pausa()


def ver_inventario_sucursal():
    for s in db.sucursales():
        estado = "[" + estado_sucursal(s) + "]"
        print(f"  S{s['id_sucursal']}. {s['nombre']:<22} {estado:<15} inventario: {s['en_inventario']}/{s['capacidad']} unidades")
    id_sucursal = leer_entero(f"\n  ID de la sucursal (Enter = esta sucursal, S{red.MI_ID}): ", minimo=1, opcional=True)
    sucursal = db.sucursal(id_sucursal or red.MI_ID)
    if sucursal is None:
        print("  [!] Esa sucursal no existe.")
        return
    print(f"\n  INVENTARIO DE {sucursal['nombre'].upper()} ({sucursal['ciudad']}) - estado {estado_sucursal(sucursal)}")
    print(f"  Inventario: {sucursal['en_inventario']}/{sucursal['capacidad']} | espacio libre: {sucursal['libre']}")
    print(SUBLINEA)
    # se juntan las series por artículo: {(id, nombre): [series]}
    por_articulo = {}
    for caja in db.unidades(id_sucursal=sucursal["id_sucursal"]):
        por_articulo.setdefault((caja["id_articulo"], caja["nombre"]), []).append(caja["serie"])
    if not por_articulo:
        print("  (sin unidades)")
    for (id_articulo, nombre), series in por_articulo.items():
        print(f"  {id_articulo:>3}  {nombre[:23]:<24}{len(series):>4} unidad(es)   series: {compactar(series)}")
    pausa()


# ---------------------------------------------------------------------------
# 3. agregar artículos
# ---------------------------------------------------------------------------

def agregar_articulos():
    print("\n  AGREGAR ARTÍCULOS AL INVENTARIO GENERAL")
    print("  El maestro reparte las unidades entre las sucursales según su espacio libre.\n")
    for a in db.articulos():
        print(f"  {a['id_articulo']:>3}. {a['nombre']:<26} {dinero(a['precio']):>12}   existencias: {a['existencias']}")
    id_articulo = leer_entero("\n  ID del artículo a surtir (Enter = registrar un artículo nuevo): ", minimo=1, opcional=True)
    nombre = precio = None
    if id_articulo is None:
        nombre = leer_texto("  Nombre del artículo nuevo: ", obligatorio=True)
        precio = leer_precio("  Precio unitario: ")
    elif db.articulo(id_articulo) is None:
        print("  [!] Ese artículo no existe.")
        return
    cantidad = leer_entero("  Cantidad de unidades a agregar: ", minimo=1, maximo=500)

    print("\n  [consenso] enviando la petición al maestro...")
    respuesta = logistica.agregar_articulos(cantidad, id_articulo, nombre, precio)
    if not respuesta["ok"]:
        mostrar_error(respuesta)
        pausa()
        return
    resultado = respuesta["resultado"]
    print(f"\n  [+] {respuesta['mensaje']}")
    print(f"  Artículo {resultado['id_articulo']} - {resultado['nombre']}" + (" (nuevo)" if resultado["nuevo"] else ""))
    print("  Reparto hecho por el maestro (mayor espacio libre primero):")
    for id_sucursal in sorted(resultado["reparto"], key=int):
        series = resultado["reparto"][id_sucursal]
        print(f"    - {nombre_sucursal(int(id_sucursal)):<24} espacio libre antes: "
              f"{resultado['libre_antes'][id_sucursal]:>3} -> {len(series)} unidad(es), series {compactar(series)}")
    pausa()


# ---------------------------------------------------------------------------
# 4. comprar (exclusión mutua + consenso)
# ---------------------------------------------------------------------------

def avisar_espera(motivo):
    print(f"  [mutex] el recurso está {motivo}; esperando turno en la cola del maestro...")


def comprar_articulo():
    print("\n  COMPRAR ARTÍCULO")
    for c in db.clientes():
        print(f"  {c['id_cliente']:>3}. {c['nombre']}")
    cliente = db.cliente(leer_entero("\n  ID del cliente que compra: ", minimo=1))
    if cliente is None:
        print("  [!] Ese cliente no existe. Regístralo primero en el menú de clientes.")
        return
    print()
    for a in db.articulos():
        disponibles = sum(cajas_disponibles(a["id_articulo"]).values())
        print(f"  {a['id_articulo']:>3}. {a['nombre']:<26} {dinero(a['precio']):>12}   disponibles: {disponibles}")
    articulo = db.articulo(leer_entero("\n  ID del artículo a comprar: ", minimo=1))
    if articulo is None:
        print("  [!] Ese artículo no existe.")
        return

    # exclusión mutua: se pide al maestro el candado del artículo. mientras lo tengamos,
    # ninguna otra sucursal puede vender ese artículo
    print(f"\n  [mutex] pidiendo al maestro acceso exclusivo a '{articulo['nombre']}'...")
    try:
        permiso = exclusion.pedir(f"articulo:{articulo['id_articulo']}", al_esperar=avisar_espera)
    except exclusion.SinAcceso as error:
        print(f"  [!] No se obtuvo el acceso exclusivo: {error}")
        pausa()
        return
    try:
        print("  [mutex] acceso concedido: ninguna otra sucursal puede vender este artículo ahora.")
        vender(articulo, cliente)                 # sección crítica
    finally:
        exclusion.soltar(permiso)                 # el candado se suelta pase lo que pase
        print("  [mutex] acceso liberado.")
    pausa()


def vender(articulo, cliente):
    # esto corre dentro de la sección crítica
    disponibles = sum(cajas_disponibles(articulo["id_articulo"]).values())
    if disponibles == 0:
        print(f"  [!] Ya no hay existencias de '{articulo['nombre']}' en las sucursales activas.")
        return
    print(f"  Hay {disponibles} unidad(es) disponibles de '{articulo['nombre']}' ({dinero(articulo['precio'])} c/u).")
    pedidas = leer_entero(f"  ¿Cuántas unidades quieres comprar? (1-{disponibles}): ", minimo=1, maximo=disponibles)

    vendidas = 0
    while vendidas < pedidas:
        faltan = pedidas - vendidas
        # 1. mostrar qué sucursales tienen el artículo
        por_sucursal = cajas_disponibles(articulo["id_articulo"])
        if not por_sucursal:
            print(f"  [!] Ya no quedan existencias para completar el pedido (faltan {faltan}).")
            break
        print(f"\n  Faltan {faltan} unidad(es). Sucursales que tienen '{articulo['nombre']}':")
        for id_sucursal, cantidad in por_sucursal.items():
            print(f"    {id_sucursal}. {db.sucursal(id_sucursal)['nombre']:<24} {cantidad:>3} unidad(es)")

        # 2. elegir de cuál sucursal sale
        id_sucursal = leer_entero("  Sucursal que surte (Enter = cancelar lo que falta): ", minimo=1, opcional=True)
        if id_sucursal is None:
            print("  Se canceló lo que faltaba del pedido.")
            break
        if id_sucursal not in por_sucursal:
            print("  [!] Esa sucursal no tiene el artículo o no está activa.")
            continue

        # 3. si esa sucursal no alcanza, se vende lo que tiene y se vuelve a preguntar
        cantidad = min(faltan, por_sucursal[id_sucursal])
        nombre = db.sucursal(id_sucursal)["nombre"]
        if cantidad < faltan:
            print(f"  {nombre} solo tiene {cantidad}: se venden esas y después eliges de dónde completar el pedido.")
        if not confirmar(f"  ¿Confirmar la compra de {cantidad} unidad(es) de {nombre} para {cliente['nombre']}? (s/n): "):
            print("  Compra cancelada.")
            break

        # 4. la venta se aprueba por consenso y genera una guía por caja
        respuesta = logistica.comprar(articulo["id_articulo"], cliente["id_cliente"], id_sucursal, cantidad)
        if not respuesta["ok"]:
            mostrar_error(respuesta)
            continue
        imprimir_guias(respuesta["resultado"])
        print(f"  {respuesta['mensaje']}")
        vendidas += respuesta["resultado"]["vendidas"]

    if vendidas > 0:
        estado = "completo" if vendidas == pedidas else "parcial"
        print(f"\n  Pedido {estado}: {vendidas} de {pedidas} unidad(es), total {dinero(vendidas * articulo['precio'])}.")


def imprimir_guias(venta):
    series = [logistica.formato_serie(serie) for serie, _ in venta["unidades"]]
    renglones = [
        ("Artículo", f"{venta['id_articulo']} - {venta['articulo']}"),
        ("Unidades", f"{len(series)} (series {', '.join(series)})"),
        ("Sucursal que surte", nombre_sucursal(venta["id_sucursal"])),
        ("Cliente", f"{venta['id_cliente']} - {venta['cliente']}"),
        ("Vendido en", nombre_sucursal(venta["sucursal_venta"])),
        ("Precio unitario", dinero(venta["precio"])),
        ("Subtotal", dinero(venta["precio"] * len(series))),
        ("Fecha", venta["fecha"]),
    ]
    borde = "  +" + "-" * 60 + "+"
    print("\n" + borde)
    print("  |" + "GUÍA(S) DE ENVÍO".center(60) + "|")
    print("  |" + "(idarticulo-serie-sucursal-idcliente)".center(60) + "|")
    print(borde)
    for etiqueta, valor in renglones:
        texto = f"{etiqueta:<19}: {valor}"[:58]          # se corta si no cabe en el cuadro
        print(f"  | {texto:<58} |")
    print(borde)
    for serie, id_guia in venta["unidades"]:
        texto = f"Guía {id_guia}   (serie {logistica.formato_serie(serie)})"
        print(f"  | {texto:<58} |")
    print(borde)


# ---------------------------------------------------------------------------
# 5. guías
# ---------------------------------------------------------------------------

def ver_guias():
    id_cliente = leer_entero("\n  ID de cliente para filtrar (Enter = todas las guías): ", minimo=1, opcional=True)
    guias = db.guias(id_cliente=id_cliente, limite=50)
    print("\n  GUÍAS DE ENVÍO" + (f" DEL CLIENTE {id_cliente}" if id_cliente else " (últimas 50)"))
    print(SUBLINEA)
    print(f"  {'Guía':<19}{'Artículo':<22}{'Surte':>6}{'Vendió':>7}  {'Cliente':<20}{'Fecha':<19}")
    print(SUBLINEA)
    if not guias:
        print("  (no hay guías registradas)")
    for g in guias:
        surte = f"S{g['id_sucursal']}"
        vendio = f"S{g['sucursal_venta']}"
        print(f"  {g['id_guia']:<19}{g['articulo'][:21]:<22}{surte:>6}{vendio:>7}  {g['cliente'][:19]:<20}{g['fecha']:<19}")
    pausa()


# ---------------------------------------------------------------------------
# 6. clientes (se consultan en la réplica local y se modifican por consenso)
# ---------------------------------------------------------------------------

def menu_clientes():
    opciones = {"1": listar_clientes, "2": consultar_cliente, "3": registrar_cliente, "4": actualizar_cliente}
    while True:
        print("\n  CLIENTES (lista distribuida)")
        print("  1. Consultar lista de clientes")
        print("  2. Consultar un cliente y sus compras")
        print("  3. Registrar cliente nuevo")
        print("  4. Actualizar datos de un cliente")
        print("  0. Volver")
        opcion = input("  Opción: ").strip()
        if opcion == "0":
            return
        if opcion in opciones:
            opciones[opcion]()
        else:
            print("  [!] Opción inválida.")


def listar_clientes():
    print("\n" + SUBLINEA)
    print(f"  {'ID':>3}  {'Nombre':<26}{'Teléfono':<13}{'Registrado en':<20}Dirección")
    print(SUBLINEA)
    for c in db.clientes():
        print(f"  {c['id_cliente']:>3}  {c['nombre'][:25]:<26}{c['telefono'][:12]:<13}{c['sucursal'][:19]:<20}{c['direccion']}")
    pausa()


def consultar_cliente():
    cliente = db.cliente(leer_entero("  ID del cliente: ", minimo=1))
    if cliente is None:
        print("  [!] Ese cliente no existe.")
        return
    print(f"\n  Cliente {cliente['id_cliente']}: {cliente['nombre']}")
    print(f"  Teléfono: {cliente['telefono'] or '-'}")
    print(f"  Dirección: {cliente['direccion'] or '-'}")
    print(f"  Registrado en: {cliente['sucursal']}")
    guias = db.guias(id_cliente=cliente["id_cliente"], limite=100)
    print(f"  Compras: {len(guias)}")
    for g in guias:
        print(f"    - guía {g['id_guia']}: {g['articulo']} serie {logistica.formato_serie(g['serie'])} ({g['fecha']})")
    pausa()


def registrar_cliente():
    print("\n  REGISTRAR CLIENTE")
    nombre = leer_texto("  Nombre completo: ", obligatorio=True)
    telefono = leer_texto("  Teléfono: ")
    direccion = leer_texto("  Dirección de envío: ")
    print("  [consenso] enviando la petición al maestro...")
    respuesta = logistica.registrar_cliente(nombre, telefono, direccion)
    if respuesta["ok"]:
        print(f"\n  [+] Cliente registrado con ID {respuesta['resultado']['id_cliente']}. {respuesta['mensaje']}")
    else:
        mostrar_error(respuesta)
    pausa()


def actualizar_cliente():
    id_cliente = leer_entero("  ID del cliente a actualizar: ", minimo=1)
    if db.cliente(id_cliente) is None:
        print("  [!] Ese cliente no existe.")
        return
    # también hay exclusión mutua: dos sucursales no pueden editar al mismo cliente a la vez
    print("  [mutex] pidiendo acceso exclusivo al registro del cliente...")
    try:
        permiso = exclusion.pedir(f"cliente:{id_cliente}", al_esperar=avisar_espera)
    except exclusion.SinAcceso as error:
        print(f"  [!] No se obtuvo el acceso exclusivo: {error}")
        pausa()
        return
    try:
        actual = db.cliente(id_cliente)
        print("  Deja vacío para conservar el valor actual.")
        nombre = leer_texto(f"  Nombre [{actual['nombre']}]: ") or None
        telefono = leer_texto(f"  Teléfono [{actual['telefono']}]: ") or None
        direccion = leer_texto(f"  Dirección [{actual['direccion']}]: ") or None
        if nombre is None and telefono is None and direccion is None:
            print("  Sin cambios.")
        else:
            respuesta = logistica.actualizar_cliente(id_cliente, nombre, telefono, direccion)
            if respuesta["ok"]:
                print(f"\n  [+] Cliente actualizado en todas las sucursales. {respuesta['mensaje']}")
            else:
                mostrar_error(respuesta)
    finally:
        exclusion.soltar(permiso)
        print("  [mutex] acceso liberado.")
    pausa()


# ---------------------------------------------------------------------------
# 7. estado del clúster
# ---------------------------------------------------------------------------

def ver_estado_cluster():
    print("\n  ESTADO DEL CLÚSTER")
    print(SUBLINEA)
    print(f"  {'Nodo':<8}{'Dirección':<22}{'Sucursal':<22}{'Rol':<9}{'Conexión':<12}{'Estado':<14}{'Inventario':>11}")
    print(SUBLINEA)
    for nodo in sorted(red.NODOS, key=red.id_de):
        datos = red.NODOS[nodo]
        sucursal = db.sucursal(datos["id"])
        if nodo == cluster.lider:
            rol = "MAESTRO"
        elif cluster.esta_vivo(nodo):
            rol = "esclavo"
        else:
            rol = "-"                                   # apagado: no tiene rol
        conexion = "este nodo" if nodo == red.MI_NODO else cluster.estado_nodo(nodo).lower()
        direccion = f"{datos['ip']}:{datos['puerto']}"
        inventario = f"{sucursal['en_inventario']}/{sucursal['capacidad']}"
        print(f"  {nodo:<8}{direccion:<22}{sucursal['nombre'][:21]:<22}{rol:<9}{conexion:<12}"
              f"{estado_sucursal(sucursal):<14}{inventario:>11}")
    version, txid = db.huella()
    print(f"\n  Versión de datos de esta réplica: {version} (última transacción: {txid})")
    if cluster.soy_lider():
        duenos, colas = exclusion.candados_activos()
        if not duenos:
            print("  Candados activos (exclusión mutua): ninguno")
        else:
            print("  Candados activos (exclusión mutua):")
            for recurso, dueno in duenos.items():
                print(f"    - {recurso}: lo tiene {dueno['nodo']} (en espera: {colas.get(recurso, 0)})")
    pausa()


# ---------------------------------------------------------------------------
# 8. enviar mensaje (primer entregable)
# ---------------------------------------------------------------------------

def enviar_mensaje():
    while True:
        print("\n  ENVIAR MENSAJE")
        print("  1. Broadcast (todas las sucursales)")
        destinos = {1: "todos"}
        numero = 2
        for nodo in red.otros_nodos():
            destinos[numero] = nodo
            print(f"  {numero}. {nombre_sucursal(red.id_de(nodo))} ({nodo})")
            numero += 1
        print("  0. Volver")
        eleccion = leer_entero("  Destino: ", minimo=0, maximo=len(destinos))
        if eleccion == 0:
            return
        texto = leer_texto("  Mensaje: ", obligatorio=True)
        for nodo, respuesta in red.enviar_mensaje(destinos[eleccion], texto).items():
            if respuesta:
                print(f"  [*] {nodo} confirmó la recepción ({respuesta.get('fecha')})")
            else:
                print(f"  [!] No se pudo contactar a {nodo}")


# ---------------------------------------------------------------------------
# 9. herramientas
# ---------------------------------------------------------------------------

def resumen_mensaje(mensaje):
    # una línea corta que explica cada mensaje del historial
    tipo = mensaje.get("tipo")
    if tipo == "MENSAJE":
        return f"\"{mensaje.get('texto')}\""
    if tipo == "PREPARAR":
        return f"tx {mensaje.get('version')}: {mensaje.get('descripcion', '')}"
    if tipo == "CONFIRMAR":
        tx = mensaje.get("transaccion") or {}
        return f"tx {tx.get('version')}: {tx.get('descripcion', '')}"
    if tipo == "SOLICITUD":
        return f"intención {mensaje.get('intencion')}"
    if tipo in ("CANDADO_SOLICITAR", "CANDADO_LIBERAR"):
        return f"recurso {mensaje.get('recurso')}"
    return ""


def ver_historial():
    print("\n  HISTORIAL DE MENSAJES DE ESTE NODO")
    print(SUBLINEA)
    registros = red.leer_historial(30)
    if not registros:
        print("  (vacío)")
    for r in registros:
        flecha = "->" if r["direccion"] == "enviado" else "<-"
        print(f"  {r['fecha']} {flecha} {str(r['nodo']):<6} {r['tipo']:<18} {resumen_mensaje(r['mensaje'])[:60]}")
    pausa()


def ver_bitacora():
    print("\n  BITÁCORA DE TRANSACCIONES CONFIRMADAS POR CONSENSO (últimas 20)")
    print(SUBLINEA)
    transacciones = db.transacciones(20)
    if not transacciones:
        print("  (todavía no hay transacciones; la réplica está en la versión 0)")
    for tx in transacciones:
        print(f"  v{tx['version']:<4} {tx['fecha']}  maestro {tx['maestro']:<6} votos {tx['votos']:<5} {tx['descripcion']}")
    pausa()


def reequilibrar():
    print("  [consenso] enviando la petición al maestro...")
    respuesta = logistica.reequilibrar()
    if respuesta["ok"]:
        print(f"  [+] Se movieron {respuesta['resultado']['movidas']} unidad(es). {respuesta['mensaje']}")
    else:
        mostrar_error(respuesta)
    pausa()


def menu_herramientas():
    opciones = {"1": ver_historial, "2": ver_bitacora, "3": reequilibrar}
    while True:
        print("\n  HERRAMIENTAS")
        print("  1. Ver historial de mensajes de este nodo")
        print("  2. Ver bitácora de transacciones (consenso)")
        print("  3. Reequilibrar inventario entre sucursales activas")
        print("  0. Volver")
        opcion = input("  Opción: ").strip()
        if opcion == "0":
            return
        if opcion in opciones:
            opciones[opcion]()
        else:
            print("  [!] Opción inválida.")


# ---------------------------------------------------------------------------
# menú principal
# ---------------------------------------------------------------------------

def menu_principal():
    opciones = {
        "1": ver_inventario_general,
        "2": ver_inventario_sucursal,
        "3": agregar_articulos,
        "4": comprar_articulo,
        "5": ver_guias,
        "6": menu_clientes,
        "7": ver_estado_cluster,
        "8": enviar_mensaje,
        "9": menu_herramientas,
    }
    while True:
        mostrar_encabezado()
        print("  1. Consultar inventario general")
        print("  2. Consultar inventario de una sucursal")
        print("  3. Agregar artículos al inventario")
        print("  4. Comprar artículo (genera guía de envío)")
        print("  5. Consultar guías de envío")
        print("  6. Clientes (consultar / registrar / actualizar)")
        print("  7. Estado del clúster")
        print("  8. Enviar mensaje")
        print("  9. Herramientas (historial, bitácora, reequilibrar)")
        print("  0. Salir")
        opcion = input("\n  Selecciona una opción: ").strip()
        if opcion == "0":
            if confirmar("  ¿Seguro que quieres apagar este nodo? (s/n): "):
                return
        elif opcion in opciones:
            try:
                opciones[opcion]()
            except (KeyboardInterrupt, EOFError):
                raise                                 # ctrl+c sí debe cerrar el programa
            except Exception as error:
                print(f"\n  [!] Error inesperado: {error}")     # un error en una pantalla no tira el nodo
        else:
            print("  [!] Opción inválida.")


def main():
    parametros = argparse.ArgumentParser(description="Nodo del sistema distribuido de inventario y logística")
    parametros.add_argument("--config", default="config.json", help="archivo de configuración")
    parametros.add_argument("--nodo", default=None, help="nombre del nodo (si no se da, se usa el hostname de config.json)")
    argumentos = parametros.parse_args()

    arrancar(argumentos.config, argumentos.nodo)
    try:
        menu_principal()
    except (KeyboardInterrupt, EOFError):
        pass
    print(f"\n  {red.MI_NODO} apagado. Los demás nodos detectarán su salida; si era el maestro "
          "habrá elección y su inventario se redistribuirá.")


if __name__ == "__main__":
    main()
