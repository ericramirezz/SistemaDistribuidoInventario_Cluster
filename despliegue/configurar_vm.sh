#!/usr/bin/env bash
# configura una vm debian 12 como nodo del sistema distribuido de inventario.
# hace: nombre del equipo, ip fija, /etc/hosts con los 4 nodos, revisa python y ajusta config.json
#
# uso (dentro de la vm, desde la carpeta del proyecto):
#     sudo bash despliegue/configurar_vm.sh 1        <- el número de nodo (1 a 4)
# si tu usuario no tiene sudo:  su -   y luego   bash /ruta/al/proyecto/despliegue/configurar_vm.sh 1

set -euo pipefail

NODO="${1:-}"
if [[ ! "$NODO" =~ ^[1-4]$ ]]; then
    echo "Uso: sudo bash despliegue/configurar_vm.sh <numero de nodo 1-4>"
    exit 1
fi
if [[ $EUID -ne 0 ]]; then
    echo "Este script necesita permisos de administrador: ejecútalo con sudo (o como root con su -)."
    exit 1
fi

# plan de direcciones (red nat por defecto de libvirt / gnome boxes: 192.168.122.0/24)
RED="192.168.122"
IP="${RED}.10${NODO}"
PUERTA="${RED}.1"
NOMBRE="nodo${NODO}"
PROYECTO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONFIG="${PROYECTO}/sistema_inventario/config.json"

echo "== Configurando ${NOMBRE} con IP ${IP} =="

# 1. nombre del equipo
hostnamectl set-hostname "${NOMBRE}"
if grep -q "^127\.0\.1\.1" /etc/hosts; then
    sed -i "s/^127\.0\.1\.1.*/127.0.1.1\t${NOMBRE}/" /etc/hosts
else
    echo -e "127.0.1.1\t${NOMBRE}" >> /etc/hosts
fi

# 2. los 4 nodos en /etc/hosts (así se puede hacer: ping nodo2)
sed -i '/# inventario-sd$/d' /etc/hosts
for i in 1 2 3 4; do
    echo -e "${RED}.10${i}\tnodo${i}  # inventario-sd" >> /etc/hosts
done

# 3. ip fija
if systemctl is-active --quiet NetworkManager; then
    # perfil propio sin atarlo a una tarjeta específica ('*'): si la vm se abre en otro hipervisor
    # y la tarjeta cambia de nombre, la ip fija se sigue aplicando
    nmcli -t -f NAME,TYPE connection show | awk -F: '$2=="802-3-ethernet"{print $1}' | while read -r perfil; do
        if [[ "${perfil}" != "inventario-sd" ]]; then
            nmcli connection modify "${perfil}" connection.autoconnect no || true
        fi
    done
    nmcli connection delete inventario-sd >/dev/null 2>&1 || true
    nmcli connection add type ethernet con-name inventario-sd ifname '*' \
        ipv4.method manual ipv4.addresses "${IP}/24" ipv4.gateway "${PUERTA}" ipv4.dns "${PUERTA}" \
        connection.autoconnect yes connection.autoconnect-priority 100 >/dev/null
    nmcli connection up inventario-sd >/dev/null
    echo "IP fija aplicada con NetworkManager (perfil inventario-sd)."
else
    # debian sin entorno gráfico usa ifupdown (/etc/network/interfaces)
    INTERFAZ="$(ip -o link show | awk -F': ' '$2 != "lo" {print $2; exit}')"
    cp /etc/network/interfaces "/etc/network/interfaces.respaldo.$(date +%s)"
    sed -i -E "s/^(allow-hotplug|auto) ${INTERFAZ}\$/# & (desactivado por configurar_vm.sh)/" /etc/network/interfaces
    sed -i -E "s/^iface ${INTERFAZ} inet dhcp/# & (desactivado por configurar_vm.sh)/" /etc/network/interfaces
    mkdir -p /etc/network/interfaces.d
    cat > /etc/network/interfaces.d/inventario-sd <<EOF
auto ${INTERFAZ}
iface ${INTERFAZ} inet static
    address ${IP}/24
    gateway ${PUERTA}
EOF
    echo "nameserver ${PUERTA}" > /etc/resolv.conf
    ifdown "${INTERFAZ}" >/dev/null 2>&1 || true
    ifup "${INTERFAZ}"
    echo "IP fija aplicada con ifupdown en ${INTERFAZ}."
fi

# 4. python 3 con sqlite (debian 12 ya lo trae)
if ! python3 -c "import sqlite3" >/dev/null 2>&1; then
    echo "Instalando python3..."
    apt-get update && apt-get install -y python3
fi
echo "Python: $(python3 --version)"

# 5. config.json con el nombre de este nodo
if [[ -f "${CONFIG}" ]]; then
    sed -i -E "s/\"hostname\": \"[^\"]*\"/\"hostname\": \"${NOMBRE}\"/" "${CONFIG}"
    echo "config.json actualizado: hostname = ${NOMBRE}"
else
    echo "AVISO: no se encontró ${CONFIG}; edita el campo hostname a mano."
fi

# 6. firewall: debian no trae uno activo por defecto; si hay ufw activo se abre el puerto 5000
if command -v ufw >/dev/null 2>&1 && ufw status | grep -q "Status: active"; then
    ufw allow 5000/tcp
fi

# 7. se borran datos de pruebas anteriores para arrancar todos en la versión 0
rm -rf "${PROYECTO}/sistema_inventario/datos"

echo
echo "== Listo =="
ip -4 -brief address show | grep -v "^lo"
echo "Prueba la red con:  ping -c 2 nodo1   (cuando las demás vms estén configuradas)"
echo "Ejecuta el nodo con:  cd ${PROYECTO}/sistema_inventario && python3 main.py"
