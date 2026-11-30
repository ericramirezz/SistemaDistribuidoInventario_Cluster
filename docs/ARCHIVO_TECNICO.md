# Archivo técnico: Sistema Distribuido de Inventario y Logística

**Materia:** Sistemas Distribuidos · **Equipo:** ____________ · **Fecha:** ____________

> Completa los campos con `____`. Las credenciales son las que configuraste en cada VM Debian.

## 1. Contenido de la USB

```
USB/
├── ARCHIVO_TECNICO.pdf      <- este documento
├── DOCUMENTACION.pdf        <- documentación del proyecto
├── MVs/
│   ├── nodo1.vmdk           <- disco de la vm 1 (VirtualBox y VMware)
│   ├── nodo2.vmdk
│   ├── nodo3.vmdk
│   └── nodo4.vmdk
└── codigo/                  <- copia del código fuente (ya está instalado dentro de cada vm)
```

Los discos `.vmdk` abren en **VirtualBox** (gratuito) y en **VMware Workstation**, en Windows, Linux o macOS (Intel).

## 2. Máquinas virtuales y credenciales

| Nodo  | Archivo de disco | Sistema | RAM | CPU | Usuario | Contraseña | Contraseña root |
|-------|------------------|---------|-----|-----|---------|------------|-----------------|
| nodo1 | `nodo1.vmdk` | Debian 12 (64 bits) | 2 GB | 1 | ______ | ______ | ______ |
| nodo2 | `nodo2.vmdk` | Debian 12 (64 bits) | 2 GB | 1 | ______ | ______ | ______ |
| nodo3 | `nodo3.vmdk` | Debian 12 (64 bits) | 2 GB | 1 | ______ | ______ | ______ |
| nodo4 | `nodo4.vmdk` | Debian 12 (64 bits) | 2 GB | 1 | ______ | ______ | ______ |

- Firmware: **BIOS** (no EFI).
- El equipo anfitrión necesita unos 8 GB de RAM para las 4 VMs y unos 30 GB libres en disco.
- No se instala nada dentro de las VMs: Python 3.11 y SQLite ya vienen en Debian 12.

## 3. Red

| Nodo  | Hostname | IP fija         | Máscara | Puerto TCP |
|-------|----------|-----------------|---------|------------|
| nodo1 | nodo1    | 192.168.122.101 | /24     | 5000       |
| nodo2 | nodo2    | 192.168.122.102 | /24     | 5000       |
| nodo3 | nodo3    | 192.168.122.103 | /24     | 5000       |
| nodo4 | nodo4    | 192.168.122.104 | /24     | 5000       |

- La IP fija está configurada **dentro** de cada VM y no depende del hipervisor. El único requisito es que **las 4 VMs estén conectadas a la misma red virtual** (sección 4).
- Los 4 nodos están dados de alta en `/etc/hosts`, así que `ping nodo2` funciona.
- Protocolo: TCP, mensajes JSON de una línea con respuesta (ACK). No hay firewall activo.
- El sistema no necesita internet.

### ¿Por qué IPs fijas?

Al crear las VMs en GNOME Boxes, cada una recibió una IP automática (DHCP) de la red virtual del equipo anfitrión. Antes de entregarlas se cambiaron por IPs fijas (`192.168.122.101` a `.104`) por tres razones:

1. **El programa localiza a los demás nodos por su IP**, que está escrita en `config.json`. Una IP automática puede cambiar al reiniciar la VM o el anfitrión. Si cambia, los nodos ya no se encuentran.
2. **En la computadora del evaluador no hay quién reparta IPs.** En VirtualBox ("Red interna") y VMware ("LAN Segment") las VMs se conectan entre sí sin servidor DHCP. Con IP automática se quedarían sin dirección; con IP fija funcionan apenas encienden.
3. **La configuración queda igual en cualquier hipervisor.** La IP se guarda dentro de Debian (perfil de NetworkManager `inventario-sd`, o systemd-networkd), sin depender del nombre de la tarjeta de red. Por eso funciona igual en Boxes, VirtualBox o VMware.

Esta configuración la hace el script `despliegue/configurar_vm.sh <número de nodo>`. Además pone el nombre del equipo (`nodoN`), agrega los 4 nodos a `/etc/hosts` y ajusta `config.json`.

## 4. Instalación en Windows

Copia primero la carpeta `MVs` de la USB al disco duro, por ejemplo a `C:\MVs`. Desde la USB funcionaría, pero muy lento.

### Opción A: VirtualBox (gratuito, https://www.virtualbox.org)

Repite estos pasos para **nodo1, nodo2, nodo3 y nodo4**:

1. **Máquina → Nueva**.
   - Nombre: `nodo1`. Tipo: **Linux**. Versión: **Debian (64-bit)**.
   - No elijas ninguna imagen ISO. Si aparece "Omitir instalación desatendida", márcalo.
2. Memoria: **2048 MB**. Procesadores: **1**. Deja **desmarcado** "Habilitar EFI".
3. Disco duro: **Usar un archivo de disco duro virtual existente** → icono de carpeta → **Añadir** → `C:\MVs\nodo1.vmdk` → **Terminar**.
4. Selecciona la VM → **Configuración → Red → Adaptador 1**:
   - Conectado a: **Red interna**
   - Nombre: `inventario` (el **mismo nombre en las 4**)
   - **Aceptar**
5. **Iniciar**.

### Opción B: VMware Workstation

Repite para cada nodo:

1. **File → New Virtual Machine → Custom (advanced)** → Next.
2. **I will install the operating system later**.
3. Sistema: **Linux**, versión **Debian 12.x 64-bit**. Nombre: `nodo1`.
4. 1 procesador, **2048 MB**. Network: **Do not use a network connection** (se configura en el paso 7).
5. Controlador de disco: el recomendado. **Use an existing virtual disk** → `C:\MVs\nodo1.vmdk`. Si pregunta por convertir el formato, elige **Keep existing format**.
6. **Finish**.
7. **VM → Settings → Add → Network Adapter**:
   - **LAN segment** → botón **LAN Segments… → Add** → nombre `inventario`
   - Selecciona ese segmento (el **mismo en las 4**)
   - **OK**
8. **Power on this virtual machine**.

### Opción C: Linux con GNOME Boxes o virt-manager

Crea la VM con el disco existente (`.vmdk`; `qemu-img convert -O qcow2` si se prefiere qcow2) y conéctala a la red NAT `default` (`sudo virsh net-start default`).

### Verificar la red

Con las 4 VMs encendidas, inicia sesión en cualquiera (credenciales de la sección 2), abre una terminal y ejecuta:

```bash
ping -c 2 nodo1 && ping -c 2 nodo2 && ping -c 2 nodo3 && ping -c 2 nodo4
```

Si algún ping falla, revisa que esa VM esté encendida y conectada a la **misma red interna o LAN segment** (`inventario`).

## 5. Cómo correr el sistema

En **cada una de las 4 VMs**, en una terminal:

```bash
cd ~/proyecto_sd/sistema_inventario
python3 main.py
```

- El orden en que se inician no importa.
- El sistema está operativo cuando el encabezado del menú muestra `nodos activos: 4/4`.
- El maestro inicial es **nodo4** (el id más alto, algoritmo Bully).
- Para detener un nodo: opción `0` del menú o `Ctrl+C`. Los demás lo detectan como caído en unos 6 a 8 segundos.
- Para volver a los datos iniciales: detén los 4 nodos y borra la carpeta `datos/` en **las 4** VMs (`rm -rf ~/proyecto_sd/sistema_inventario/datos`).

### Menú

| Opción | Función |
|---|---|
| 1 | Inventario general: unidades por sucursal, inventario y espacio libre |
| 2 | Inventario de una sucursal con números de serie |
| 3 | Agregar artículos (el maestro los reparte por mayor espacio libre) |
| 4 | Comprar artículo: cantidad y sucursal que surte (exclusión mutua + consenso; genera las guías de envío) |
| 5 | Consultar guías de envío |
| 6 | Clientes: consultar, registrar y actualizar |
| 7 | Estado del clúster: nodos, maestro, sucursales |
| 8 | Enviar mensaje: broadcast o a una sucursal |
| 9 | Herramientas: historial de mensajes, bitácora de consenso, reequilibrar |
| 0 | Salir |

### Pruebas sugeridas

| Requisito | Cómo comprobarlo |
|---|---|
| El maestro distribuye los artículos | Opción **1**: cada sucursal empieza con 14 cajas de mariscos |
| Agregar artículos desde cualquier sucursal | En nodo1, opción **3**: agrega 6 unidades. Se muestra a qué sucursal fue cada una |
| Clientes distribuidos | Opción **6**: registra un cliente en nodo2 y consúltalo en nodo3 |
| Exclusión mutua | Agrega un artículo con 1 unidad. Entra a la opción **4** en dos VMs con ese artículo y detente en "¿Confirmar?" en la primera. La segunda queda *esperando turno*. Al confirmar la primera, la segunda recibe *Ya no hay existencias* |
| Guía de envío | Se imprime al comprar con el formato `AAAA-SSSS-UU-CCCC` (artículo-serie-sucursal-cliente). Opción **5** |
| Consenso | Avisos `[consenso] tx N confirmada (4/4 votos)` y opción **9 → 2** |
| Falla de una sucursal | `Ctrl+C` en nodo2: a los ~8 s queda CAÍDA y sus artículos se reparten (opción **1**) |
| Falla del maestro | `Ctrl+C` en nodo4: se elige nodo3 como maestro y se redistribuye el inventario de nodo4 |
| Reincorporación | Vuelve a ejecutar `python3 main.py` en el nodo caído: se sincroniza y se reactiva su sucursal |

## 6. Rutas y archivos (dentro de cada VM)

| Qué | Ruta |
|---|---|
| Carpeta del proyecto | `/home/<usuario>/proyecto_sd/` |
| Programa principal | `/home/<usuario>/proyecto_sd/sistema_inventario/main.py` |
| Configuración del nodo | `/home/<usuario>/proyecto_sd/sistema_inventario/config.json` (solo cambia `hostname`) |
| Base de datos (SQLite) | `/home/<usuario>/proyecto_sd/sistema_inventario/datos/inventario_nodoN.db` |
| Historial de mensajes | `/home/<usuario>/proyecto_sd/sistema_inventario/datos/historial_nodoN.jsonl` |
| Script de configuración | `/home/<usuario>/proyecto_sd/despliegue/configurar_vm.sh` |

La base de datos se crea sola con los datos iniciales la primera vez que corre el nodo. No usa usuario ni contraseña: SQLite es un archivo local incluido en Python 3.

## 7. Parámetros del sistema

| Parámetro | Valor | Archivo |
|---|---|---|
| Intervalo de latido (heartbeat) | 1.5 s | `cluster.py` |
| Tiempo para dar un nodo por caído | 6 s | `cluster.py` |
| Algoritmo de elección | Bully (gana el id vivo más alto) | `cluster.py` |
| Exclusión mutua | Centralizada en el maestro, cola FIFO, TTL 180 s | `exclusion.py` |
| Consenso | 2 fases (preparar/confirmar) con quórum de mayoría de nodos activos | `consenso.py` |
| Capacidad por sucursal | 50 unidades | `db.py` |
| Inventario inicial | 7 artículos (mariscos de mayoreo, por caja) × 8 cajas = 56 (14 por sucursal) | `db.py` |
| Clientes iniciales | 6 (restaurantes, hoteles y pescaderías) | `db.py` |
| Formato de guía | `AAAA-SSSS-UU-CCCC` = id artículo + serie + sucursal + id cliente | `logistica.py` |

## 8. Problemas comunes

| Síntoma | Solución |
|---|---|
| VirtualBox: "VT-x is not available" | Activar la virtualización (Intel VT-x / AMD-V) en la BIOS de la PC, o desactivar Hyper-V en Windows |
| La VM no arranca (pantalla negra o "no bootable medium") | Revisar que **EFI esté desactivado** y que el disco `.vmdk` esté conectado |
| `nodos activos: 1/4` | Las VMs no están en la misma red: revisar que las 4 usen la red interna / LAN segment `inventario` |
| La pantalla de la VM se ve pequeña | Es normal (no hay guest additions). No afecta al sistema |
