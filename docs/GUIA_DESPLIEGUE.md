# Guía de despliegue: 4 máquinas virtuales Debian 12 en GNOME Boxes

Host: Fedora 44 con GNOME Boxes. Invitadas: 4 VMs **Debian 12** (traen Python 3.11 con SQLite; no se instala nada extra).

Plan de red (red NAT por defecto de libvirt, `virbr0`, 192.168.122.0/24):

| VM en Boxes       | Nodo  | Sucursal           | IP fija          | Puerto |
|-------------------|-------|--------------------|------------------|--------|
| Debian 12 SD - 1  | nodo1 | Sucursal Norte     | 192.168.122.101  | 5000   |
| Debian 12 SD - 2  | nodo2 | Sucursal Centro    | 192.168.122.102  | 5000   |
| Debian 12 SD - 3  | nodo3 | Sucursal Occidente | 192.168.122.103  | 5000   |
| Debian 12 SD - 4  | nodo4 | Sucursal Sur       | 192.168.122.104  | 5000   |

> Si vas a usar otras VMs de las 13 que tienes, solo respeta el número de nodo.

---

## Paso 0: probar todo en tu laptop (opcional, 2 minutos)

Antes de tocar las VMs puedes levantar los 4 nodos en tu propia máquina, en 4 terminales:

```bash
cd sistema_inventario
python3 main.py --config config.local.json --nodo nodo1   # terminal 1
python3 main.py --config config.local.json --nodo nodo2   # terminal 2
python3 main.py --config config.local.json --nodo nodo3   # terminal 3
python3 main.py --config config.local.json --nodo nodo4   # terminal 4
```

Al terminar, borra la carpeta `sistema_inventario/datos/` para que no se vaya con los datos de prueba.

---

## Paso 1: activar la red `virbr0` en el host (Fedora)

Tus VMs están conectadas al puente `virbr0`, que ahora no existe en el host. Sin él, las VMs no arrancan o quedan sin red:

```bash
sudo virsh net-start default        # crea virbr0 (192.168.122.1)
sudo virsh net-autostart default    # para que se cree solo en cada arranque
ip addr show virbr0                 # debe mostrar 192.168.122.1/24
```

Si `net-start` dice que la red ya está activa, no hay problema.

## Paso 2: copiar el proyecto a cada VM

Usa cualquiera de estas opciones:

**A) Arrastrar un zip (lo más fácil).** En el host:
```bash
cd ~/Documentos/Semestre_9/Sistemas\ Distribuidos/SistemaDistribuidoInventario_Cluster
zip -r sd_inventario.zip sistema_inventario despliegue -x '*/datos/*' '*/__pycache__/*'
```
Arrastra `sd_inventario.zip` a la ventana de cada VM en Boxes. Llega a `~/Descargas`. Dentro de la VM:
```bash
mkdir -p ~/proyecto_sd && cd ~/proyecto_sd && unzip ~/Descargas/sd_inventario.zip
```

**B) Con git** (las VMs tienen internet por la NAT), después de subir tu repo a GitHub:
```bash
sudo apt install -y git
git clone https://github.com/ericramirezz/SistemaDistribuidoInventario_Cluster.git ~/proyecto_sd
```

La ruta final debe quedar `~/proyecto_sd/sistema_inventario/main.py` (la del archivo técnico).

## Paso 3: configurar cada VM (nombre, IP fija y config.json)

En **cada** VM, con su número de nodo:

```bash
cd ~/proyecto_sd
sudo bash despliegue/configurar_vm.sh 1     # en SD - 1 usa 1, en SD - 2 usa 2, etc.
```

Si tu usuario no tiene `sudo` (pasa en Debian cuando pusiste contraseña de root al instalar):
```bash
su -
bash /home/TU_USUARIO/proyecto_sd/despliegue/configurar_vm.sh 1
exit
```

El script deja el nombre `nodoN`, la IP `192.168.122.10N`, los 4 nodos en `/etc/hosts` y el `hostname` correcto en `config.json`.

## Paso 4: verificar la red entre VMs

Con las 4 configuradas, desde cualquiera:

```bash
ping -c 2 nodo1 && ping -c 2 nodo2 && ping -c 2 nodo3 && ping -c 2 nodo4
```

Si un ping falla, revisa en esa VM que la IP sea la correcta (`ip -brief address`) y que la VM esté encendida.

## Paso 5: ejecutar el sistema

En las 4 VMs (el orden no importa; el de mayor id queda como maestro):

```bash
cd ~/proyecto_sd/sistema_inventario
python3 main.py
```

En el encabezado del menú verás el rol (MAESTRO/ESCLAVO), quién es el maestro y cuántos nodos están activos.

---

## Guion de demostración (cada requisito y cómo mostrarlo)

| Requisito | Cómo demostrarlo |
|---|---|
| El maestro distribuye los artículos | Opción **1**: cada sucursal empieza con 10 unidades repartidas por el maestro |
| Agregar artículos desde cualquier sucursal y repartir por mayor espacio | En un esclavo, opción **3**: agrega 6 unidades. Se muestra el espacio libre de cada sucursal y a dónde fue cada unidad |
| Clientes distribuidos: consultar y actualizar en cualquier sucursal | Opción **6**: registra un cliente en nodo2 y consúltalo en nodo3 |
| Compra con exclusión mutua (no vender dos veces) | Crea un artículo con **1 unidad**. Entra a la opción **4** con ese artículo en dos VMs y espera en "¿Confirmar?" en la primera. La segunda muestra *esperando turno*. Confirma la primera: la segunda ve *Ya no hay existencias* |
| Guía de envío IDARTICULO+SERIE+SUCURSAL+IDCLIENTE | Al comprar se imprime la guía. Opción **5** las lista todas |
| Consenso en cada actualización | Mira los avisos `[consenso] tx N confirmada (4/4 votos)` y la opción **9 → 2** (bitácora) |
| Falla de una sucursal y redistribución | Cierra el programa en un esclavo (Ctrl+C) o apaga su VM. En ~8 s el maestro la marca CAÍDA y reparte sus artículos (opción **1**) |
| Falla del maestro y elección | Cierra el programa en el maestro. En ~8 s se elige al siguiente id más alto y se redistribuye su inventario |
| Reincorporación | Vuelve a ejecutar `python3 main.py` en el nodo caído: se sincroniza, se reactiva su sucursal y, si tiene mayor id, recupera el liderazgo (Bully) |
| Comunicación del primer entregable | Opción **8** (mensajería) y opción **9 → 1** (historial de mensajes) |

---

## Paso 6: dejar las VMs listas para la USB

1. En las 4 VMs, borra los datos de prueba para que todas arranquen en la versión 0:
   `rm -rf ~/proyecto_sd/sistema_inventario/datos`
2. Apaga las 4 VMs desde Debian (Apagar), no solo cerrando la ventana.
3. En el host, exporta discos y definiciones. Se comprimen y quedan de unos 3 a 5 GB cada una; una USB de 32 GB alcanza:

```bash
USB=/run/media/$USER/TU_USB/MVs        # ajusta la ruta de tu USB
mkdir -p "$USB"
for i in "" -2 -3 -4; do
  n=$([ -z "$i" ] && echo 1 || echo ${i#-})
  qemu-img convert -p -c -O qcow2 ~/.local/share/gnome-boxes/images/debian12-uni$i "$USB/nodo$n.qcow2"
  virsh -c qemu:///session dumpxml debian12-uni$i > "$USB/nodo$n.xml"
done
```

**Para abrirlas en otra PC con Boxes o virt-manager (KVM):** copia el `.qcow2`, en Boxes usa *Crear máquina virtual → Archivo de imagen de disco* y elígelo. Conéctala a la red NAT `default`.

**Si el profesor usa VMware Workstation:** convierte cada disco con
`qemu-img convert -p -O vmdk -o adapter_type=lsilogic,subformat=monolithicSparse nodo1.qcow2 nodo1.vmdk`.
En VMware crea una VM *Debian 12 64-bit* con "usar un disco existente" y pon **las 4 en la misma red** (NAT o un mismo *LAN Segment*). Como la IP fija está dentro de cada VM, se comunican entre sí aunque la red de VMware use otra subred.
