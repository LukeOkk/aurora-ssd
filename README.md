# aurora-ssd

Arch Linux ARM + KDE Plasma + Steam, FEX y gamescope en un **SSD externo**, para Mac con Apple Silicon, sobre [Aurora Silicon](https://github.com/aurora-silicon).

Proyecto independiente y no oficial. No está afiliado a Aurora Silicon, Asahi Linux, Arch Linux ARM, Valve ni Apple.

## Descarga

En [Releases](https://github.com/LukeOkk/aurora-ssd/releases/latest):

- `Aurora-SSD-<versión>.dmg`: el Aurora Installer oficial (sin modificar, firmado y notarizado por su autor), la herramienta `aurora-ssd` y la guía `LEEME.html`.
- `aurora-ssd`: la herramienta sola, para bajarla desde Linux.
- `SHA256SUMS`.

## Cómo funciona

Un Mac con Apple Silicon solo arranca desde su disco interno, y el instalador de Aurora solo instala en él. `aurora-ssd` no cambia eso; lo aprovecha:

1. **macOS**: el Aurora Installer instala Arch Linux ARM + KDE Plasma en el interno, con el tamaño mínimo y sin cifrado.
2. **Linux, primera pasada** (`sudo aurora-ssd`): eliges una partición ya existente del SSD. La herramienta añade al initramfs los módulos del camino hasta ese disco y una sonda que anota si el disco aparece durante el arranque. Pide reiniciar. No borra nada.
3. **Linux, segunda pasada** (`sudo aurora-ssd`): solo si la sonda vio el disco en el arranque, y tras escribir `BORRAR <partición>`, mueve la raíz Btrfs en caliente con `btrfs replace` y la amplía a toda la partición. El sistema de archivos conserva su UUID, así que ni `fstab` ni GRUB cambian.
4. **Juegos** (`sudo aurora-ssd gaming`): instala `steam` (cliente ARM64 de Aurora), `fex-emu`, `gamescope` y `gamemode`.

En el interno quedan la partición de arranque de Apple, la EFI y `/boot` (entre 4 y 8 GB) y la antigua partición raíz, ya sin uso (casi todo lo que el instalador reservó para Linux; `aurora-ssd` no la toca ni la devuelve a macOS). Todo lo demás vive en el SSD.

Los pasos detallados para el usuario están en [`macos/LEEME.html`](macos/LEEME.html).

## Garantías de la herramienta

- Solo escribe dentro de la partición destino. No crea, borra ni redimensiona particiones, ni cambia su tipo, ni toca la tabla de particiones.
- Se niega, sin opción de forzar, a usar como destino particiones exFAT, FAT, APFS, Mac OS Plus, LUKS, LVM, RAID, ZFS o swap, y cualquier partición montada o del disco de arranque.
- Se niega a migrar si la raíz está cifrada, si falta el traspaso de la partición EFI en el *device tree* o si el arranque anterior no vio el disco por el mismo camino (USB o NVMe) que ahora.
- `--dry-run` muestra lo que haría sin cambiar nada.
- La copia no se reanuda. Tras un corte de corriente el sistema sigue entero en el disco interno: una sonda en el initramfs anula la copia a medias y el mismo comando la empieza de nuevo. Para eso la sonda puede escribir los 8 bytes de la firma Btrfs en la partición destino o en la antigua raíz interna, y nada más.

## Límites conocidos

- El SSD tiene que estar conectado para arrancar Linux. macOS arranca siempre, con o sin él.
- Raíz cifrada (LUKS): no admitida en esta versión.
- Un SSD Thunderbolt/USB4 puede presentarse como USB 3 durante el arranque y cambiar a PCIe al autorizarlo en el escritorio. `aurora-ssd` detecta la discrepancia y no migra. El camino más simple es un puerto USB-C que no sea Thunderbolt.
- Una actualización futura de Aurora podría cambiar las comprobaciones del initrd. `sudo aurora-ssd status` las vuelve a revisar.

## Qué está comprobado

Ver [`docs/validacion-vm.md`](docs/validacion-vm.md): pruebas en máquina virtual con la imagen real de Aurora Alarm, con sus resultados. **La instalación en un Mac físico no está comprobada por este proyecto.**

## Construir el DMG

En macOS:

```sh
macos/build-dmg.sh
```

Descarga la versión fijada del Aurora Installer, comprueba su SHA-256, su firma y su notarización, y genera `dist/Aurora-SSD-<versión>.dmg`. No compila ni firma nada.

## Licencia

MIT; ver [`LICENSE`](LICENSE) y [`NOTICE`](NOTICE).
