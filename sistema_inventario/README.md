# Manual de usuario: Sistema Distribuido de Inventario y Logística

Sistema de línea de comandos de 4 sucursales (nodos). Cada sucursal guarda una réplica de la base de datos y todos los cambios se aprueban por consenso.

## Requisitos

- Python 3.11 o superior (Debian 12 ya lo trae). No necesita librerías externas.
- Las 4 VMs en la misma red, con las IPs de `config.json`.

## Ejecutar

```bash
cd ~/proyecto_sd/sistema_inventario
python3 main.py
```

Hazlo en las 4 VMs. Para probar en una sola computadora usa 4 terminales:
`python3 main.py --config config.local.json --nodo nodo1` (y `nodo2`, `nodo3`, `nodo4`).

## Menú principal

```
1. Consultar inventario general         -> unidades de cada artículo por sucursal, inventario y espacio libre
2. Consultar inventario de una sucursal -> unidades y números de serie de una sucursal
3. Agregar artículos al inventario      -> el maestro reparte las unidades según el espacio libre
4. Comprar artículo                     -> cantidad y sucursal que surte; exclusión mutua + consenso; genera las guías
5. Consultar guías de envío             -> todas o las de un cliente
6. Clientes                             -> consultar, registrar y actualizar (lista distribuida)
7. Estado del clúster                   -> nodos, maestro, conexión, estado de cada sucursal
8. Enviar mensaje                       -> broadcast o a una sucursal
9. Herramientas                         -> historial de mensajes, bitácora de consenso, reequilibrar
0. Salir
```

## Arquitectura (módulos)

| Archivo | Responsabilidad |
|---|---|
| `red.py` | Comunicación TCP + JSON con ACK (evolución del primer entregable), historial y mensajería |
| `cluster.py` | Latidos, detección de fallas y elección del maestro (algoritmo Bully) |
| `exclusion.py` | Exclusión mutua centralizada en el maestro (candados con cola FIFO y caducidad) |
| `consenso.py` | Consenso en 2 fases con quórum de mayoría, orden total por versión y sincronización de réplicas |
| `logistica.py` | Reglas del negocio: reparto por mayor espacio, ventas y guías, redistribución por falla |
| `db.py` | Base de datos SQLite: esquema, datos iniciales, consultas y aplicación de operaciones |
| `main.py` | Arranque del nodo y menú de línea de comandos |

## Base de datos

| Tabla | Contenido |
|---|---|
| `sucursales` | id (igual al id del nodo), nombre, ciudad, capacidad, estado (ACTIVA/CAIDA) |
| `articulos` | catálogo: id, nombre, precio, última serie asignada |
| `clientes` | id, nombre, teléfono, dirección, sucursal donde se registró |
| `inventario` | una fila por unidad física: (id_articulo, serie) y la sucursal que la guarda |
| `guias` | guías de envío: id_guia = idarticulo-serie-sucursal-idcliente, precio y fecha |
| `transacciones` | bitácora del consenso: versión, txid, descripción, maestro y votos |
