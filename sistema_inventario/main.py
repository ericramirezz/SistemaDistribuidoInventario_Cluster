# main.py
# punto de entrada de cada sucursal (nodo): arranca los servicios distribuidos y muestra el menú.
#
# uso en las máquinas virtuales:      python3 main.py
# uso para pruebas en una sola pc:    python3 main.py --config config.local.json --nodo nodo2
#
# módulos del sistema:
#   red.py        comunicación tcp + json (evolución del primer entregable)
#   cluster.py    latidos, detección de fallas y elección del maestro (bully)
#   exclusion.py  exclusión mutua centralizada para vender sin duplicar
#   consenso.py   replicación con consenso (2pc con quórum) y sincronización
#   logistica.py  reglas del negocio: reparto por espacio, ventas, guías, redistribución
#   db.py         base de datos sqlite local (réplica)

import argparse
import collections
import sys
import time

import cluster
import consenso
import db
import exclusion
import logistica
import red

LINEA = "=" * 72
SUBLINEA = "-" * 72


# ---------------------------------------------------------------------------
# arranque del nodo
# ---------------------------------------------------------------------------

def arrancar(ruta_config, nodo):
    red.cargar_configuracion(ruta_config, nodo)
    ids = sorted(datos["id"] for datos in red.NODOS.values())
    bd_nueva = db.inicializar(red.MI_NODO, ids, red.CARPETA_DATOS)
    sucursal = db.sucursal(red.MI_ID)
    datos_nodo = red.NODOS[red.MI_NODO]

    print(LINEA)
    print(f"  Iniciando {red.MI_NODO} ({sucursal['nombre'] if sucursal else 'sin sucursal'}) "
          f"en {datos_nodo['ip']}:{datos_nodo['puerto']}")
    print(f"  Base de datos: {db.RUTA}" + ("  (creada con datos iniciales)" if bd_nueva else ""))
    print(LINEA)

    # se conectan las piezas: cada módulo registra los tipos de mensaje que atiende
    exclusion.iniciar()
    consenso.iniciar(logistica.planificar)
    cluster.al_preparar_liderazgo(consenso.preparar_liderazgo)
    cluster.al_preparar_liderazgo(exclusion.reiniciar)
    cluster.registrar_manejadores()

    try:
        red.iniciar_servidor()
    except OSError as error:
        sys.exit(f"[!] No se pudo abrir el puerto {datos_nodo['puerto']}: {error}. "
                 "¿Ya hay otra instancia del programa corriendo?")
    cluster.iniciar_hilos()

    # al arrancar (o al reincorporarse después de una falla) primero se busca al maestro y se
    # copia su base de datos, y solo después se participa en las elecciones
    print("  [arranque] buscando al nodo maestro en la red...")
    maestro = cluster.descubrir()
    if maestro:
        print(f"  [arranque] el maestro actual es {maestro}; sincronizando la base de datos...")
        consenso.sincronizar_desde(maestro)
    else:
        print("  [arranque] no se encontró un maestro activo; se convocará una elección")
    cluster.comenzar(maestro)
    logistica.iniciar()

    # se espera un momento a que termine la elección para mostrar el menú con el rol correcto
    limite = time.monotonic() + 15
    while cluster.lider is None and time.monotonic() < limite:
        time.sleep(0.3)
    time.sleep(1.0)


# ---------------------------------------------------------------------------
# utilidades de entrada y formato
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
    while True:
        valor = input(mensaje).strip()
        if valor == "" and opcional:
            return None
        try:
            numero = int(valor)
        except ValueError:
            print("  [!] Escribe un número entero.")
            continue
        if minimo is not None and numero < minimo:
            print(f"  [!] El valor mínimo es {minimo}.")
        elif maximo is not None and numero > maximo:
            print(f"  [!] El valor máximo es {maximo}.")
        else:
            return numero


def leer_decimal(mensaje, minimo=0.0):
    while True:
        valor = input(mensaje).strip().replace(",", "").replace("$", "")
        try:
            numero = float(valor)
        except ValueError:
            print("  [!] Escribe un número (por ejemplo 1499.90).")
            continue
        if numero < minimo:
            print(f"  [!] El valor mínimo es {minimo}.")
            continue
        return numero


def confirmar(mensaje):
    return input(mensaje).strip().lower() in ("s", "si", "sí", "y", "yes")


def compactar(numeros):
    # convierte [1, 2, 3, 5, 7, 8] en "01-03, 05, 07-08" para mostrar series
    numeros = sorted(numeros)
    if not numeros:
        return "-"
    tramos = []
    inicio = anterior = numeros[0]
    for numero in numeros[1:] + [None]:
        if numero is not None and numero == anterior + 1:
            anterior = numero
            continue
        tramos.append(logistica.formato_serie(inicio) if inicio == anterior
                      else f"{logistica.formato_serie(inicio)}-{logistica.formato_serie(anterior)}")
        if numero is not None:
            inicio = anterior = numero
    return ", ".join(tramos)


def dinero(cantidad):
    return f"${cantidad:,.2f}"


def nombre_sucursal(id_sucursal):
    sucursal = db.sucursal(id_sucursal)
    return f"S{id_sucursal} {sucursal['nombre']}" if sucursal else f"S{id_sucursal}"


def existencias_activas():
    # unidades por artículo contando solo sucursales activas (las que pueden surtir)
    activas = {s["id_sucursal"] for s in db.sucursales() if s["estado"] == "ACTIVA"}
    totales = collections.Counter()
    for (id_articulo, id_sucursal), cantidad in db.existencias().items():
        if id_sucursal in activas:
            totales[id_articulo] += cantidad
    return totales


def mostrar_resultado_error(respuesta):
    print(f"\n  [!] {respuesta.get('mensaje') or 'La operación no se realizó.'}")


# ---------------------------------------------------------------------------
# pantallas del menú
# ---------------------------------------------------------------------------

def mostrar_encabezado():
    rol = "MAESTRO" if cluster.soy_lider() else "ESCLAVO"
    maestro = cluster.lider or "(elección en curso)"
    activos = len(cluster.nodos_vivos()) + 1
    version, _ = db.huella()
    sucursal = db.sucursal(red.MI_ID)
    nombre = sucursal["nombre"] if sucursal else f"Sucursal {red.MI_ID}"
    print("\n" + LINEA)
    print("  SISTEMA DISTRIBUIDO DE INVENTARIO Y LOGÍSTICA")
    print(f"  {nombre} (S{red.MI_ID}) | nodo: {red.MI_NODO} | rol: {rol}")
    print(f"  Maestro: {maestro} | nodos activos: {activos}/{len(red.NODOS)} | versión de datos: {version}")
    print(LINEA)


def ver_inventario_general():
    sucursales = db.sucursales()
    articulos = db.articulos()
    matriz = db.existencias()
    etiquetas = [f"S{s['id_sucursal']}" + ("*" if s["estado"] != "ACTIVA" else "") for s in sucursales]

    print("\n  INVENTARIO GENERAL DISTRIBUIDO (unidades por sucursal)")
    print("  " + SUBLINEA[:-2])
    print(f"  {'ID':>3}  {'Artículo':<24}{'Precio':>12}" + "".join(f"{e:>6}" for e in etiquetas) + f"{'Total':>7}")
    print("  " + SUBLINEA[:-2])
    for articulo in articulos:
        celdas = "".join(f"{matriz.get((articulo['id_articulo'], s['id_sucursal']), 0):>6}" for s in sucursales)
        print(f"  {articulo['id_articulo']:>3}  {articulo['nombre'][:23]:<24}{dinero(articulo['precio']):>12}"
              f"{celdas}{articulo['existencias']:>7}")
    print("  " + SUBLINEA[:-2])
    for titulo, campo in (("Inventario", "en_inventario"), ("Espacio libre", "libre"), ("Capacidad", "capacidad")):
        celdas = "".join(f"{s[campo]:>6}" for s in sucursales)
        total = sum(s[campo] for s in sucursales)
        print(f"  {'':>3}  {titulo:<24}{'':>12}{celdas}{total:>7}")
    print()
    for sucursal in sucursales:
        marca = "  <- CAÍDA (sus artículos se redistribuyeron)" if sucursal["estado"] != "ACTIVA" else ""
        print(f"  S{sucursal['id_sucursal']} = {sucursal['nombre']} ({sucursal['ciudad']}){marca}")
    pausa()


def ver_inventario_sucursal():
    for sucursal in db.sucursales():
        print(f"  S{sucursal['id_sucursal']}. {sucursal['nombre']:<20} [{sucursal['estado']}]  "
              f"inventario: {sucursal['en_inventario']}/{sucursal['capacidad']} unidades")
    id_sucursal = leer_entero(f"\n  ID de la sucursal (Enter = esta sucursal, S{red.MI_ID}): ", minimo=1, opcional=True)
    if id_sucursal is None:
        id_sucursal = red.MI_ID
    sucursal = db.sucursal(id_sucursal)
    if sucursal is None:
        print("  [!] Esa sucursal no existe.")
        return
    print(f"\n  INVENTARIO DE {sucursal['nombre'].upper()} ({sucursal['ciudad']}) - estado {sucursal['estado']}")
    print(f"  Inventario: {sucursal['en_inventario']}/{sucursal['capacidad']} | espacio libre: {sucursal['libre']}")
    print("  " + SUBLINEA[:-2])
    agrupadas = collections.OrderedDict()
    for unidad in db.unidades(id_sucursal=id_sucursal):
        agrupadas.setdefault((unidad["id_articulo"], unidad["nombre"]), []).append(unidad["serie"])
    if not agrupadas:
        print("  (sin unidades)")
    for (id_articulo, nombre), series in agrupadas.items():
        print(f"  {id_articulo:>3}  {nombre[:23]:<24}{len(series):>4} unidad(es)   series: {compactar(series)}")
    pausa()


def agregar_articulos():
    print("\n  AGREGAR ARTÍCULOS AL INVENTARIO GENERAL")
    print("  El maestro reparte las unidades entre las sucursales según su espacio libre.\n")
    for articulo in db.articulos():
        print(f"  {articulo['id_articulo']:>3}. {articulo['nombre']:<26} {dinero(articulo['precio']):>12}"
              f"   existencias: {articulo['existencias']}")
    id_articulo = leer_entero("\n  ID del artículo a surtir (Enter = registrar un artículo nuevo): ",
                              minimo=1, opcional=True)
    nombre = precio = None
    if id_articulo is None:
        nombre = leer_texto("  Nombre del artículo nuevo: ", obligatorio=True)
        precio = leer_decimal("  Precio unitario: $")
    elif db.articulo(id_articulo) is None:
        print("  [!] Ese artículo no existe.")
        return
    cantidad = leer_entero("  Cantidad de unidades a agregar: ", minimo=1, maximo=500)

    print("\n  [consenso] enviando la petición al maestro...")
    respuesta = logistica.agregar_articulos(cantidad, id_articulo, nombre, precio)
    if not respuesta["ok"]:
        mostrar_resultado_error(respuesta)
        pausa()
        return
    resultado = respuesta["resultado"]
    print(f"\n  [+] {respuesta['mensaje']}")
    print(f"  Artículo {resultado['id_articulo']} - {resultado['nombre']}"
          + (" (nuevo)" if resultado["nuevo"] else ""))
    print("  Reparto hecho por el maestro (mayor espacio libre primero):")
    for id_sucursal, series in sorted(resultado["reparto"].items(), key=lambda par: int(par[0])):
        libre_antes = resultado["libre_antes"].get(id_sucursal, "?")
        print(f"    - {nombre_sucursal(int(id_sucursal)):<24} espacio libre antes: {libre_antes:>3} -> "
              f"{len(series)} unidad(es), series {compactar(series)}")
    pausa()


def _avisar_espera(motivo):
    print(f"  [mutex] el artículo está {motivo}; esperando turno en la cola del maestro...")


def comprar_articulo():
    print("\n  COMPRAR ARTÍCULO")
    for cliente in db.clientes():
        print(f"  {cliente['id_cliente']:>3}. {cliente['nombre']}")
    id_cliente = leer_entero("\n  ID del cliente que compra: ", minimo=1)
    cliente = db.cliente(id_cliente)
    if cliente is None:
        print("  [!] Ese cliente no existe. Regístralo primero en el menú de clientes.")
        return

    totales = existencias_activas()
    print()
    for articulo in db.articulos():
        print(f"  {articulo['id_articulo']:>3}. {articulo['nombre']:<26} {dinero(articulo['precio']):>12}"
              f"   disponibles: {totales.get(articulo['id_articulo'], 0)}")
    id_articulo = leer_entero("\n  ID del artículo a comprar: ", minimo=1)
    articulo = db.articulo(id_articulo)
    if articulo is None:
        print("  [!] Ese artículo no existe.")
        return

    # exclusión mutua: solo una sucursal a la vez puede vender este artículo
    print(f"\n  [mutex] pidiendo al maestro acceso exclusivo a '{articulo['nombre']}'...")
    try:
        with exclusion.seccion_critica(f"articulo:{id_articulo}", al_esperar=_avisar_espera):
            print("  [mutex] acceso concedido: ninguna otra sucursal puede vender este artículo ahora.")
            _vender(articulo, cliente)
        print("  [mutex] acceso liberado.")
    except exclusion.SinAcceso as error:
        print(f"  [!] No se obtuvo el acceso exclusivo: {error}")
    pausa()


def _existencias_por_sucursal(id_articulo):
    # sucursales activas que tienen el artículo -> unidades disponibles en cada una
    activas = [s for s in db.sucursales() if s["estado"] == "ACTIVA"]
    matriz = db.existencias()
    return collections.OrderedDict(
        (s["id_sucursal"], matriz.get((id_articulo, s["id_sucursal"]), 0))
        for s in activas if matriz.get((id_articulo, s["id_sucursal"]), 0) > 0)


def _vender(articulo, cliente):
    # todo esto ocurre dentro de la sección crítica: nadie más vende este artículo mientras tanto
    id_articulo = articulo["id_articulo"]
    disponibles = sum(_existencias_por_sucursal(id_articulo).values())
    if disponibles == 0:
        print(f"  [!] Ya no hay existencias de '{articulo['nombre']}' en las sucursales activas.")
        return
    print(f"  Hay {disponibles} unidad(es) disponibles de '{articulo['nombre']}' "
          f"({dinero(articulo['precio'])} c/u).")
    pedidas = leer_entero(f"  ¿Cuántas unidades quieres comprar? (1-{disponibles}): ", minimo=1, maximo=disponibles)

    pendientes = pedidas
    guias = []
    while pendientes > 0:
        por_sucursal = _existencias_por_sucursal(id_articulo)
        if not por_sucursal:
            print(f"  [!] Ya no quedan existencias para completar el pedido (faltan {pendientes}).")
            break
        print(f"\n  Faltan {pendientes} unidad(es). Sucursales que tienen '{articulo['nombre']}':")
        for id_sucursal, cantidad in por_sucursal.items():
            print(f"    {id_sucursal}. {db.sucursal(id_sucursal)['nombre']:<24} {cantidad:>3} unidad(es)")
        id_sucursal = leer_entero("  Sucursal que surte (Enter = cancelar lo que falta): ", minimo=1, opcional=True)
        if id_sucursal is None:
            print("  Se canceló lo que faltaba del pedido.")
            break
        if id_sucursal not in por_sucursal:
            print("  [!] Esa sucursal no tiene el artículo o no está activa.")
            continue
        a_vender = min(pendientes, por_sucursal[id_sucursal])
        nombre = db.sucursal(id_sucursal)["nombre"]
        if a_vender < pendientes:
            print(f"  {nombre} solo tiene {a_vender}: se venden esas y después eliges de dónde completar el pedido.")
        if not confirmar(f"  ¿Confirmar la compra de {a_vender} unidad(es) de {nombre} para {cliente['nombre']}? (s/n): "):
            print("  Compra cancelada.")
            break
        respuesta = logistica.comprar(id_articulo, cliente["id_cliente"], id_sucursal, a_vender)
        if not respuesta["ok"]:
            mostrar_resultado_error(respuesta)
            continue
        resultado = respuesta["resultado"]
        imprimir_guias(resultado)
        print(f"  {respuesta['mensaje']}")
        guias.extend(resultado["unidades"])
        pendientes -= resultado["vendidas"]

    if guias:
        total = len(guias) * articulo["precio"]
        estado = "completo" if len(guias) == pedidas else "parcial"
        print(f"\n  Pedido {estado}: {len(guias)} de {pedidas} unidad(es), total {dinero(total)}.")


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
    ancho = 60
    print("\n  +" + "-" * ancho + "+")
    print("  |" + "GUÍA(S) DE ENVÍO".center(ancho) + "|")
    print("  |" + "(idarticulo-serie-sucursal-idcliente)".center(ancho) + "|")
    print("  +" + "-" * ancho + "+")
    for etiqueta, valor in renglones:
        print("  | " + f"{etiqueta:<19}: {valor}"[:ancho - 2].ljust(ancho - 2) + " |")
    print("  +" + "-" * ancho + "+")
    for serie, id_guia in venta["unidades"]:
        print("  | " + f"Guía {id_guia}   (serie {logistica.formato_serie(serie)})".ljust(ancho - 2) + " |")
    print("  +" + "-" * ancho + "+")


def ver_guias():
    id_cliente = leer_entero("\n  ID de cliente para filtrar (Enter = todas las guías): ", minimo=1, opcional=True)
    guias = db.guias(id_cliente=id_cliente, limite=50)
    print("\n  GUÍAS DE ENVÍO" + (f" DEL CLIENTE {id_cliente}" if id_cliente else " (últimas 50)"))
    print("  " + SUBLINEA[:-2])
    print(f"  {'Guía':<19}{'Artículo':<22}{'Surte':>6}{'Vendió':>7}  {'Cliente':<20}{'Fecha':<19}")
    print("  " + SUBLINEA[:-2])
    if not guias:
        print("  (no hay guías registradas)")
    for guia in guias:
        print(f"  {guia['id_guia']:<19}{guia['articulo'][:21]:<22}{'S' + str(guia['id_sucursal']):>6}"
              f"{'S' + str(guia['sucursal_venta']):>7}  {guia['cliente'][:19]:<20}{guia['fecha']:<19}")
    pausa()


# ---------------------------------------------------------------------------
# clientes (lista distribuida: se consulta en la réplica local y se actualiza por consenso)
# ---------------------------------------------------------------------------

def menu_clientes():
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
        if opcion == "1":
            listar_clientes()
        elif opcion == "2":
            consultar_cliente()
        elif opcion == "3":
            registrar_cliente()
        elif opcion == "4":
            actualizar_cliente()
        else:
            print("  [!] Opción inválida.")


def listar_clientes():
    print("\n  " + SUBLINEA[:-2])
    print(f"  {'ID':>3}  {'Nombre':<26}{'Teléfono':<13}{'Registrado en':<20}Dirección")
    print("  " + SUBLINEA[:-2])
    for cliente in db.clientes():
        print(f"  {cliente['id_cliente']:>3}  {cliente['nombre'][:25]:<26}{cliente['telefono'][:12]:<13}"
              f"{cliente['sucursal'][:19]:<20}{cliente['direccion']}")
    pausa()


def consultar_cliente():
    id_cliente = leer_entero("  ID del cliente: ", minimo=1)
    cliente = db.cliente(id_cliente)
    if cliente is None:
        print("  [!] Ese cliente no existe.")
        return
    print(f"\n  Cliente {cliente['id_cliente']}: {cliente['nombre']}")
    print(f"  Teléfono: {cliente['telefono'] or '-'}")
    print(f"  Dirección: {cliente['direccion'] or '-'}")
    print(f"  Registrado en: {cliente['sucursal']}")
    guias = db.guias(id_cliente=id_cliente, limite=100)
    print(f"  Compras: {len(guias)}")
    for guia in guias:
        print(f"    - guía {guia['id_guia']}: {guia['articulo']} serie {logistica.formato_serie(guia['serie'])} "
              f"({guia['fecha']})")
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
        mostrar_resultado_error(respuesta)
    pausa()


def actualizar_cliente():
    id_cliente = leer_entero("  ID del cliente a actualizar: ", minimo=1)
    if db.cliente(id_cliente) is None:
        print("  [!] Ese cliente no existe.")
        return
    # también se usa exclusión mutua para que dos sucursales no editen al mismo cliente a la vez
    print("  [mutex] pidiendo acceso exclusivo al registro del cliente...")
    try:
        with exclusion.seccion_critica(f"cliente:{id_cliente}", al_esperar=_avisar_espera_cliente):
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
                    mostrar_resultado_error(respuesta)
        print("  [mutex] acceso liberado.")
    except exclusion.SinAcceso as error:
        print(f"  [!] No se obtuvo el acceso exclusivo: {error}")
    pausa()


def _avisar_espera_cliente(motivo):
    print(f"  [mutex] el registro está {motivo}; esperando turno...")


# ---------------------------------------------------------------------------
# estado del clúster, mensajería y herramientas
# ---------------------------------------------------------------------------

def ver_estado_cluster():
    print("\n  ESTADO DEL CLÚSTER")
    print("  " + SUBLINEA[:-2])
    print(f"  {'Nodo':<8}{'Dirección':<22}{'Sucursal':<21}{'Rol':<9}{'Conexión':<12}{'Estado':<8}{'Inventario':>11}")
    print("  " + SUBLINEA[:-2])
    for nodo in sorted(red.NODOS, key=red.id_de):
        datos = red.NODOS[nodo]
        sucursal = db.sucursal(datos["id"])
        rol = "MAESTRO" if nodo == cluster.lider else "esclavo"
        conexion = "este nodo" if nodo == red.MI_NODO else cluster.estado_nodo(nodo).lower()
        nombre = sucursal["nombre"] if sucursal else "-"
        estado = sucursal["estado"] if sucursal else "-"
        inventario = f"{sucursal['en_inventario']}/{sucursal['capacidad']}" if sucursal else "-"
        direccion = f"{datos['ip']}:{datos['puerto']}"
        print(f"  {nodo:<8}{direccion:<22}{nombre[:20]:<21}{rol:<9}{conexion:<12}{estado:<8}{inventario:>11}")
    version, txid = db.huella()
    print(f"\n  Versión de datos de esta réplica: {version} (última transacción: {txid})")
    if cluster.soy_lider():
        duenos, colas = exclusion.candados_activos()
        if duenos:
            print("  Candados activos (exclusión mutua):")
            for recurso, dueno in duenos.items():
                print(f"    - {recurso}: lo tiene {dueno['nodo']} (en espera: {colas.get(recurso, 0)})")
        else:
            print("  Candados activos (exclusión mutua): ninguno")
    pausa()


def mensajeria():
    while True:
        print("\n  ENVIAR MENSAJE")
        print("  1. Broadcast (todas las sucursales)")
        opciones = {1: "todos"}
        for indice, nodo in enumerate(sorted(red.otros_nodos(), key=red.id_de), start=2):
            opciones[indice] = nodo
            print(f"  {indice}. {nombre_sucursal(red.id_de(nodo))} ({nodo})")
        print("  0. Volver")
        eleccion = leer_entero("  Destino: ", minimo=0, maximo=len(opciones))
        if eleccion == 0:
            return
        destino = opciones[eleccion]
        texto = leer_texto("  Mensaje: ", obligatorio=True)
        for nodo, respuesta in red.enviar_chat(destino, texto).items():
            if respuesta:
                print(f"  [*] {nodo} confirmó la recepción ({respuesta.get('fecha')})")
            else:
                print(f"  [!] No se pudo contactar a {nodo}")


def _resumen_mensaje(mensaje):
    tipo = mensaje.get("tipo")
    if tipo == "MENSAJE":
        return f"\"{mensaje.get('texto')}\""
    if tipo in ("PREPARAR", "CONFIRMAR"):
        return f"tx {mensaje.get('version')}: {mensaje.get('descripcion', '')}"
    if tipo == "SOLICITUD":
        return f"intención {mensaje.get('intencion')}"
    if tipo in ("CANDADO_SOLICITAR", "CANDADO_LIBERAR"):
        return f"recurso {mensaje.get('recurso')}"
    return ""


def ver_historial():
    registros = red.leer_historial(30)
    print("\n  HISTORIAL DE MENSAJES DE ESTE NODO")
    print("  " + SUBLINEA[:-2])
    if not registros:
        print("  (vacío)")
    for registro in registros:
        direccion = "->" if registro["direccion"] == "enviado" else "<-"
        resumen = _resumen_mensaje(registro.get("mensaje") or {})
        print(f"  {registro['fecha']} {direccion} {str(registro['nodo']):<6} {registro['tipo']:<18} {resumen[:60]}")
    pausa()


def ver_bitacora():
    print("\n  BITÁCORA DE TRANSACCIONES CONFIRMADAS POR CONSENSO (últimas 20)")
    print("  " + SUBLINEA[:-2])
    transacciones = db.transacciones(20)
    if not transacciones:
        print("  (todavía no hay transacciones; la réplica está en la versión 0)")
    for tx in transacciones:
        print(f"  v{tx['version']:<4} {tx['fecha']}  maestro {tx['maestro']:<6} votos {tx['votos']:<5} {tx['descripcion']}")
    pausa()


def menu_herramientas():
    while True:
        print("\n  HERRAMIENTAS")
        print("  1. Ver historial de mensajes de este nodo")
        print("  2. Ver bitácora de transacciones (consenso)")
        print("  3. Reequilibrar inventario entre sucursales activas")
        print("  0. Volver")
        opcion = input("  Opción: ").strip()
        if opcion == "0":
            return
        if opcion == "1":
            ver_historial()
        elif opcion == "2":
            ver_bitacora()
        elif opcion == "3":
            print("  [consenso] enviando la petición al maestro...")
            respuesta = logistica.reequilibrar()
            if respuesta["ok"]:
                print(f"  [+] Se movieron {respuesta['resultado']['movidas']} unidad(es). {respuesta['mensaje']}")
            else:
                mostrar_resultado_error(respuesta)
            pausa()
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
        "8": mensajeria,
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
            continue
        accion = opciones.get(opcion)
        if accion is None:
            print("  [!] Opción inválida.")
            continue
        try:
            accion()
        except (KeyboardInterrupt, EOFError):
            raise
        except Exception as error:
            # un error en una pantalla no debe tirar el nodo completo
            print(f"\n  [!] Error inesperado: {error}")


def main():
    parser = argparse.ArgumentParser(description="Nodo del sistema distribuido de inventario y logística")
    parser.add_argument("--config", default="config.json", help="archivo de configuración (por defecto config.json)")
    parser.add_argument("--nodo", default=None, help="nombre del nodo; si no se da se usa el hostname de config.json")
    parser.add_argument("--sin-menu", action="store_true", help="solo corre los servicios, sin menú (para pruebas)")
    argumentos = parser.parse_args()

    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass

    arrancar(argumentos.config, argumentos.nodo)
    try:
        if argumentos.sin_menu:
            while True:
                time.sleep(3600)
        else:
            menu_principal()
    except (KeyboardInterrupt, EOFError):
        pass
    print(f"\n  {red.MI_NODO} apagado. Los demás nodos detectarán su salida; si era el maestro "
          "habrá elección y su inventario se redistribuirá.")


if __name__ == "__main__":
    main()
