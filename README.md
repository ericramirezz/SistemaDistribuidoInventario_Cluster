# SistemaDistribuidoInventario_Cluster

Sistema distribuido de inventario y logística para un mayorista de mariscos, en Python (solo línea de comandos) que corre en 4 nodos. Incluye:

- elección del maestro (Bully)
- exclusión mutua centralizada para que un artículo no se venda dos veces
- consenso en 2 fases para cada cambio
- reparto de artículos por mayor espacio libre
- guías de envío
- redistribución del inventario cuando una sucursal falla

| Carpeta / archivo | Contenido |
|---|---|
| `sistema_inventario/` | Código del sistema (se copia a cada VM). Ver su `README.md` (manual de usuario) |
| `despliegue/configurar_vm.sh` | Configura una VM Debian como nodo: nombre, IP fija, hosts y config.json |
| `docs/GUIA_DESPLIEGUE.md` | Paso a paso: red del host, VMs, demostración y exportación a la USB |
| `docs/ARCHIVO_TECNICO.md` | Archivo técnico de la entrega: IPs, rutas, puertos y credenciales |
| `ejemplo/` | Proyecto de referencia de otro equipo (no se entrega) |
| `indicaciones.txt` | Requisitos del proyecto |
