# Archivo técnico: Sistema Distribuido de Inventario y Logística

**Materia:** Sistemas Distribuidos · **Equipo:** ____________ · **Fecha:** ____________

> Completa los campos con `____`. Las credenciales son las que configuraste en cada VM Debian.

## 1. Máquinas virtuales

| Nodo  | VM (nombre en Boxes) | Sistema | RAM | Disco | Usuario | Contraseña | Contraseña root |
|-------|----------------------|---------|-----|-------|---------|------------|-----------------|
| nodo1 | Debian 12 SD - 1 | Debian 12 (x86_64) | 2 GB | 20 GB (qcow2) | ______ | ______ | ______ |
| nodo2 | Debian 12 SD - 2 | Debian 12 (x86_64) | 2 GB | 20 GB (qcow2) | ______ | ______ | ______ |
| nodo3 | Debian 12 SD - 3 | Debian 12 (x86_64) | 2 GB | 20 GB (qcow2) | ______ | ______ | ______ |
| nodo4 | Debian 12 SD - 4 | Debian 12 (x86_64) | 2 GB | 20 GB (qcow2) | ______ | ______ | ______ |

Hipervisor de desarrollo: GNOME Boxes 50 (KVM/QEMU, libvirt de sesión) sobre Fedora 44.
Archivos en la USB: `MVs/nodo1.qcow2 … nodo4.qcow2` (discos) y `MVs/nodo1.xml … nodo4.xml` (definición libvirt).

## 2. Red

| Nodo  | Hostname | IP              | Máscara | Puerta de enlace / DNS | Puerto TCP |
|-------|----------|-----------------|---------|------------------------|------------|
| nodo1 | nodo1    | 192.168.122.101 | /24     | 192.168.122.1          | 5000       |
| nodo2 | nodo2    | 192.168.122.102 | /24     | 192.168.122.1          | 5000       |
| nodo3 | nodo3    | 192.168.122.103 | /24     | 192.168.122.1          | 5000       |
| nodo4 | nodo4    | 192.168.122.104 | /24     | 192.168.122.1          | 5000       |

- Red virtual: NAT `default` de libvirt (puente `virbr0`, 192.168.122.0/24). En el host se activa con `sudo virsh net-start default`.
- IP fija configurada dentro de cada VM (perfil NetworkManager `inventario-sd`, no atado a una tarjeta específica).
- Los 4 nodos están dados de alta en `/etc/hosts` de cada VM (`ping nodo2` funciona).
- Protocolo: TCP, mensajes JSON (una línea por mensaje) con respuesta/ACK. Firewall: Debian no trae uno activo; si hubiera `ufw`, se abre el puerto 5000.

## 3. Rutas y archivos

| Qué | Ruta (dentro de cada VM) |
|---|---|
| Carpeta del proyecto | `/home/<usuario>/proyecto_sd/` |
| Programa principal | `/home/<usuario>/proyecto_sd/sistema_inventario/main.py` |
| Configuración del nodo | `/home/<usuario>/proyecto_sd/sistema_inventario/config.json` (solo cambia `hostname`) |
| Base de datos (SQLite) | `/home/<usuario>/proyecto_sd/sistema_inventario/datos/inventario_nodoN.db` |
| Historial de mensajes | `/home/<usuario>/proyecto_sd/sistema_inventario/datos/historial_nodoN.jsonl` |
| Script de configuración | `/home/<usuario>/proyecto_sd/despliegue/configurar_vm.sh` |

La base de datos se crea sola con los datos iniciales la primera vez que se ejecuta el nodo. No usa usuario ni contraseña: SQLite es un archivo local y viene incluido en Python 3.

## 4. Cómo levantar el sistema

1. En el host: `sudo virsh net-start default` (solo si `virbr0` no existe).
2. Encender las 4 VMs e iniciar sesión con las credenciales de la tabla 1.
3. En cada VM: `cd ~/proyecto_sd/sistema_inventario && python3 main.py`
4. El sistema está operativo cuando el encabezado muestra `nodos activos: 4/4`. El maestro inicial es `nodo4` (id mayor).
5. Para apagar un nodo: opción `0` del menú o `Ctrl+C`. Los demás lo detectan como falla en unos 6 a 8 segundos.

Para reiniciar los datos desde cero: borrar la carpeta `datos/` en **las 4** VMs.

## 5. Parámetros del sistema

| Parámetro | Valor | Archivo |
|---|---|---|
| Intervalo de latido (heartbeat) | 1.5 s | `cluster.py` |
| Tiempo para dar un nodo por caído | 6 s | `cluster.py` |
| Algoritmo de elección | Bully (gana el id vivo más alto) | `cluster.py` |
| Exclusión mutua | Centralizada en el maestro, cola FIFO, TTL 60 s | `exclusion.py` |
| Consenso | 2 fases (preparar/confirmar) con quórum de mayoría de nodos activos | `consenso.py` |
| Capacidad por sucursal | 50 unidades | `db.py` |
| Inventario inicial | 5 artículos × 8 unidades = 40 (10 por sucursal) | `db.py` |
| Clientes iniciales | 6 | `db.py` |
| Formato de guía | `AAAA-SSSS-UU-CCCC` = id artículo + serie + sucursal + id cliente | `logistica.py` |
