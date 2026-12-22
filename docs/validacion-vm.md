# Validación en máquina virtual

Qué se ha probado de `linux/aurora-ssd`, cómo, con qué resultado y qué queda sin probar.

**Todo se hizo en una máquina virtual con la imagen real de Aurora Alarm. Nada de esto se ha probado en un Mac físico con Linux.** Una VM no reproduce el USB4/Thunderbolt, ni m1n1 y U-Boot, ni los controladores USB de Apple; ver [Lo que no está probado](#lo-que-no-está-probado).

## Resultado

| Prueba | Qué comprueba | Resultado |
|---|---|---|
| T1-vacia | Migrar por USB a una partición sin formato, como queda un SSD borrado desde macOS | **PASA** (41 comprobaciones) |
| T1 | Migrar por USB (`usb-storage`) a una partición NTFS, con otras dos con datos alrededor | **PASA** (42 comprobaciones) |
| T1-uas | Lo mismo por USB con UAS | NO PROBADO con la versión final; pasó con una anterior |
| T1-nvme | Lo mismo con el SSD como segundo NVMe | **PASA** (42 comprobaciones) |
| T2 | Rechazos: destinos que no valen, sonda que no demuestra nada, transporte distinto, sin *handoff* | **INCOMPLETA**: 57 comprobaciones bien y ninguna mal, pero la pasada no llegó al final ([detalle](#t2-rechazos)) |
| T3 | `--dry-run` no cambia nada | NO PROBADO como prueba aparte; solo `prepare --dry-run` ([detalle](#t3---dry-run)) |
| T4 | Dos cortes de corriente a media copia; después `aurora-ssd` la termina | NO PROBADO con la versión final; con una anterior, 54 comprobaciones bien y 2 mal ([detalle](#t4-corte-de-corriente-a-media-copia)) |
| T4b | Cortes en el instante final de la copia, reconstruidos a mano sobre las imágenes | NO PROBADO |
| T5 | Arrancar sin el SSD después de migrar | **PASA** (7 comprobaciones) |
| T6 | `unprepare` y un `prepare` que falla dejan todo como estaba | **PASA** (13 comprobaciones) |
| T7 | Los paquetes de `gaming` existen y se resuelven en los repositorios | **PASA** (7 comprobaciones) |
| T8 | Con terminal: menú, confirmación, Ctrl-C, cancelar, reintentar, segundo plano | **PASA** (42 comprobaciones) |
| Unitarias | `tests/unit.sh`: módulos con un sysfs falso, contenidos admitidos, sonda, etapas, shellcheck | **PASA** (396 comprobaciones) |

«NO PROBADO» en una fila quiere decir que esa prueba está escrita en `tests/vm/scenarios.py`, pero no se ha ejecutado con la versión actual de la herramienta. La validación se cerró antes de lo previsto, para dejar libre el disco del anfitrión.

Las pruebas con cortes empezaron fallando. Lo que se encontró y se corrigió está en [Fallos encontrados](#fallos-encontrados-durante-la-validación).

## Con qué

| | |
|---|---|
| Anfitrión | macOS 27.2.1 en un Mac con chip M4 |
| Virtualización | QEMU 11.1.1, `-accel hvf -cpu host`, máquina `virt,acpi=off,gic-version=3`, 4 CPU, 4 GiB |
| Imagen | Aurora, perfil `arch-minimal`, canal `testing`, secuencia 1797910755, `payloadDigest sha256:b04192e9a7edffb14fb7153a53b7bd222c1ffbf4462303fb6a9669c250bb3208`; el SHA-256 de cada una de las 4 partes se comprobó con el catálogo |
| Sistema invitado | Arch Linux ARM, `linux-aurora 7.3.0.aurora1-83` (páginas de 16 KiB, como en el Mac), `aurora-boot 20261018-41`, `btrfs-progs 7.3`, `mkinitcpio 42.2`, `systemd 262.2`, `limine 12.12.0`, `bash 5.3` |
| Disco interno | NVMe virtual con bloques de 4096: contenedor iBoot, contenedor de macOS (relleno), EFI, Boot, Root, recuperación (relleno) |
| Disco externo | bloques de 512, por USB (`usb-storage` o `usb-uas` en `qemu-xhci`) o como segundo NVMe |

La instalación se deja como la dejaría el instalador con `encrypt=0`: `install-ids` e `install.conf` en la partición EFI, y en `/chosen` del *device tree* la referencia a esa partición (`aurora,efi-system-partition`). El primer arranque pasa por el asistente de Aurora, tecleado en la consola virtual.

El arranque es el de la propia imagen: EDK2 (en lugar de U-Boot) → Limine → kernel e initramfs de la partición EFI. Esta imagen arranca con **Limine**, no con GRUB; a la herramienta le da igual, porque ni el UUID de la raíz ni los argumentos del kernel cambian.

### Cómo repetirlo

Hacen falta QEMU, mtools, `fdtput` (dtc) y Python 3.12, y unos 30 GB libres. No usa `sudo`, no monta nada y no toca discos del anfitrión: solo archivos de imagen.

```sh
# DIR: boot.img, root.img, esp/ e installer-data-arch-minimal.json, sacados del payload
tests/vm/scenarios.py --payload DIR --work TRABAJO setup      # una vez
tests/vm/scenarios.py --payload DIR --work TRABAJO T1 T2 T3 T4 # o: all
bash tests/unit.sh                                            # sin VM; bash >= 5
```

Cada escenario deja en `TRABAJO/logs/` un `.log` con las órdenes y sus respuestas, y un `.json` con las comprobaciones.

## Detalle

### T1. Camino normal

`prepare` → reinicio → `migrate` → dos reinicios. Se repite con estos discos:

- **T1-vacia**: como queda un SSD borrado desde macOS para esto: partición EFI y una partición de tipo «Linux filesystem» **sin formato**, con ceros solo al principio y al final y restos de datos en medio.
- **T1** (`usb-storage`): p1 FAT con archivos, p2 NTFS con datos (el destino), p3 exFAT con archivos.
- **T1-nvme**: el mismo disco como segundo NVMe.
- **T1-uas**: el mismo por `usb-uas`. Pasó con una versión anterior de la herramienta; no se repitió con la final.

En la primera, el menú solo ofrece la partición que sirve:

```
   -) sda1         200,0 MiB   NO: contiene vfat (datos compartidos o arranque): nunca se sobrescribe
   1) sda2         14,0 GiB    sin formato
```

Lo que anota la sonda del initramfs, y la copia:

```
aurora-ssd: seen=1 transport=usb uptime=1.75 recovered=none
Started on 22.Dec 06:27:41, finished on 22.Dec 06:27:49, 0 write errs, 0 uncorr. read errs
[    1.778025] BTRFS: device label AURORA_ROOT devid 1 transid 72 /dev/sda2 (8:2) scanned by mount (267)
```

Tras migrar y en cada reinicio: `/` está en p2 y el btrfs no usa nada más, `root=UUID=` no cambia, el sistema de archivos ocupa toda la partición, `btrfs device stats` a cero, ninguna unidad fallida, y el SHA-256 de todos los archivos de datos (medio GB aleatorio y unos 3900 archivos) es el de antes. Los cerca de 4 GiB usados se copiaron en unos 8 s.

Con la VM apagada, desde el anfitrión, el SHA-256 es **idéntico** antes y después en: la GPT primaria y la de respaldo de los dos discos, p1 y p3 del externo, todo lo que hay en el externo antes y después de p2, y las particiones ajenas del interno.

### T2. Rechazos

Cada orden tiene que fallar, decir por qué y no cambiar ningún archivo de `/etc`, `/usr/local`, `/boot`, la partición EFI ni `/var/lib/aurora-ssd` (sí queda apuntado en el registro).

**La pasada no llegó al final.** Las 57 comprobaciones que se hicieron salieron bien. El último paso era un arranque real sin la referencia a la partición EFI, y ahí el kernel de la VM se queda parado antes de ejecutar el initramfs, dos veces de dos. La herramienta no interviene en ese punto; parece cosa del arnés, que en ese caso pasa el *device tree* sin compactar, pero no se ha confirmado. Ese paso se ha quitado de la prueba.

Por eso tampoco se ejecutó la comparación final de los dos discos externos byte a byte. Lo que se comprobó a mano: ninguna de las dos imágenes recibió escrituras (su fecha de modificación es anterior a la primera orden), y en el disco principal la GPT, p1, p3 y todo lo que rodea a p2 tienen las mismas huellas SHA-256 que en T1.

- Destinos: vfat, exFAT, swap, datos sin firma desde el primer byte (como un volumen cifrado sin cabecera), pequeño, montado, el disco entero, `/boot`, la partición EFI, el contenedor de macOS, la propia raíz y un dispositivo que no existe.
- `migrate` sin `prepare`, sin haber reiniciado, sin sonda, con una sonda que no vio el disco, de otro arranque o de otra partición, con la confirmación mal escrita y sin terminal.
- **Transporte distinto**, de verdad: el sistema arranca con el disco en USB, el disco se desconecta y vuelve como NVMe por PCIe con el sistema en marcha, que es lo que hace una caja USB4 cuando se autoriza tarde.
- Simulados en la VM: `encrypt.state` que no dice `declined` y `root=` distinto del UUID, montando otro archivo encima.
- Solo en las pruebas unitarias, que también pasan dentro de la VM: la raíz LUKS y la falta de la referencia a la partición EFI en el *device tree*.

### T3. `--dry-run`

La prueba no se ejecutó. Lo que hay:

- `prepare --dry-run`: comprobado en la VM. Termina bien, dice lo que haría y no cambia ningún archivo, ni el registro.
- `migrate --dry-run` y `unprepare --dry-run`: en la VM solo se ejecutaron con la raíz ya migrada, cuando no tienen nada que hacer (y no cambiaron nada). Su caso normal **no está probado**; leyendo el código, `migrate --dry-run` termina antes de pedir la confirmación, de guardar el estado y de lanzar la copia.
- `gaming --dry-run`: solo se comprobó, en T7, que encuentra los paquetes.

### T4. Corte de corriente a media copia

**No se ha repetido con la versión final.** Se intentó dos veces al cierre y las dos las estropeó el arnés, no la herramienta: una huella que fallaba si aún no había registro, y unas imágenes de partida que ya llevaban la sonda. No quedó tiempo para otra.

Lo que sigue es de una versión anterior, del mismo día: 54 comprobaciones bien y 2 mal. Las dos malas son «no cambia nada» al rechazar `migrate`, y se atribuyen a cómo comparaba el arnés; los mismos motivos de rechazo pasan en T2 con la versión final. Desde entonces, en la parte de la sonda que actúa tras un corte solo ha cambiado el caso en que la copia ya había terminado (T4b).

SIGKILL a QEMU con 7,4 GiB usados y el SSD limitado a 120 MiB/s, para que el corte caiga a la mitad:

1. Corte al 36 %. Arranque **sin** el SSD: a los 45 s sigue solo, con la raíz interna entera, incluidos 64 MiB escritos durante la copia.
2. Se enchufa el SSD con el sistema en marcha: `migrate` se niega. Se reinicia con él: arranca la raíz interna.
3. Se vuelve a copiar y se corta al 62 %. Arranque con el SSD enchufado 20 s tarde: arranca la raíz interna.
4. `aurora-ssd` termina la migración; tras otro reinicio, datos idénticos y `btrfs scrub` sin errores. La GPT de los dos discos y las particiones ajenas tienen el mismo SHA-256 que antes de empezar.

```
[   20.632133] BTRFS info (device nvme0n1p5): start tree-log replay
[   20.687016] BTRFS info (device nvme0n1p5): cannot continue dev_replace, tgtdev is missing
[   20.698011] BTRFS info (device nvme0n1p5): suspended dev_replace from /dev/nvme0n1p5 (devid 1) to <missing disk> canceled
[   20.725137] early-probe[120]: aurora-ssd: seen=1 transport=usb uptime=20.61 recovered=canceled
[   20.737012] BTRFS: device label AURORA_ROOT devid 1 transid 73 /dev/nvme0n1p5 (259:5) scanned by mount (487)
```

**La copia no se reanuda: empieza de nuevo**, y hay que volver a escribir `BORRAR <partición>`. El motivo está en [Lo que se midió](#lo-que-se-midió-sobre-btrfs-replace).

### T5. Arrancar sin el SSD después de migrar

Linux no arranca, pero tampoco se rompe nada. A los 8 s la consola dice «aurora-ssd: esperando al SSD externo; conéctalo si no lo está.»; a los 45 s la sonda termina y systemd sigue esperando a la raíz **sin límite de tiempo** (`A start job is running for /dev/disk/by-uuid/… (59s / no limit)`). Se dejó 150 s y no se reinició. Al enchufar el SSD en ese momento, el arranque continuó solo. Con el SSD puesto desde el principio, arranca normal.

macOS no interviene en nada de esto, pero en una VM no se puede probar.

### T6. Deshacer

- Un `prepare` en el que `mkinitcpio` falla (se le mete un *hook* que no existe): lo dice, termina con error, no deja archivos, y el initramfs de `/boot` y la copia de la partición EFI son los de antes byte a byte.
- `unprepare` antes de migrar: no quedan archivos, el initramfs vuelve a tener la misma lista de archivos que el original, `aurora-limine-check` no encuentra fallos, y al reiniciar ya no hay sonda. El disco externo, igual byte a byte.

### T7. Paquetes para juegos

Con red, el 22-12-2026, en los repositorios que trae la imagen:

| Paquete | Repositorio | Versión |
|---|---|---|
| `steam` | aurora | 1:0.r202612202008.048670c2edc-2 |
| `fex-emu` | aurora | 2610.r202612212135.c6eaff90bd3-1 |
| `gamescope` | extra | 3.17.3-1 |
| `gamemode` | extra | 1.8.2-3 |

`pacman -S --needed --print` de los cuatro resuelve 134 paquetes y unos 930 MB de descarga sobre la imagen mínima. **No se instalaron.**

### T8. Con terminal

El asistente sin argumentos, tecleando: el menú solo numera las particiones que sirven; escribir «si» en lugar de `BORRAR <partición>` no migra; Ctrl-C no para la copia, abre un menú; «c» la cancela y la raíz sigue en el disco interno; se puede volver a empezar sobre la partición a medias; «f» deja la copia en segundo plano y sale; al volver a ejecutar `aurora-ssd`, termina. Después, las mismas comprobaciones que en T1.

## Lo que se midió sobre `btrfs replace`

En este kernel (7.3), con la raíz montada:

- Si el proceso que lanzó la copia recibe una señal, el kernel la **cancela**. Por eso corre en una unidad de systemd propia (`aurora-ssd-replace`): ni Ctrl-C ni cerrar la terminal o la sesión la alcanzan.
- Tras un corte a media copia **el kernel no monta ninguna de las dos mitades**: con la interna, `tgtdev (devid 0) is missing, need to run 'btrfs dev scan'?`; con la externa, `devid 1 … is missing`. `btrfs device scan` y las opciones `device=` no lo arreglan, porque el superbloque dice que hay un solo dispositivo y el kernel no lo registra antes de montar. Lo único que funciona es montar la interna sola con `degraded` y cancelar.
- Lo hace la sonda del initramfs, antes de montar la raíz: comprueba los dos superbloques (UUID, identificador de dispositivo, suma de comprobación y generación), cancela la copia en la mitad completa y quita la firma a la otra. Si algo no cuadra, no escribe nada. Al terminar la migración esa parte se desactiva.
- Al acabar, el kernel borra la firma de la raíz interna antigua (8 bytes por superbloque). La herramienta no escribe en ella, salvo si un corte cae justo en ese final: entonces la sonda repone la firma para poder arrancar o, si la copia ya estaba completa, termina de quitarla. **Eso solo está cubierto por las pruebas unitarias** (T4b, que lo reconstruye con imágenes reales, no se ejecutó).
- El porcentaje es la posición en el disco: con espacio libre acaba antes del 100 %.

## Fallos encontrados durante la validación

- **Un corte a media copia dejaba el sistema sin arranque** (T4, primera versión): se esperaba que el kernel reanudara la copia, y no puede. De ahí la recuperación en la sonda.
- **Una partición sin formato con restos de datos se rechazaba** por «datos sin firma». Es justo como deja macOS un SSD usado. Ahora basta con que no haya firma y empiece por 64 KiB de ceros; si conserva restos, se avisa antes de confirmar.
- Los controladores de un NVMe *multipath* no se encontraban cuando el destino era una partición (lo vio una prueba unitaria).
- El candado del initramfs se soltaba antes de tiempo y un error al terminar no detenía el programa (revisión propia, antes de la primera pasada).

## Lo que no está probado

- **Ningún Mac físico.** Ni los puertos USB-C de Apple (dwc3, PHY, Type-C) ni si sus módulos bastan en el initramfs. Para eso está la sonda: si el SSD no aparece durante el arranque, `migrate` se niega.
- **Thunderbolt/USB4.** QEMU no lo emula. La regla udev que autoriza la caja en el initramfs solo se ha validado con `udevadm verify` y en las pruebas unitarias. Lo más simple es un puerto y un cable que solo den USB.
- **La imagen con KDE Plasma**, y por tanto el aviso de la sonda en la pantalla de inicio gráfica (Plymouth), la sesión `gaming --session` y el lanzador. Tampoco se ha abierto Steam ni ningún juego.
- **El arranque por UKI.** En la VM, Limine carga kernel e initramfs sueltos; en un Mac, Aurora puede usar una imagen unificada, que genera su propio gancho de `mkinitcpio`.
- **La caché del SSD en un corte.** SIGKILL pierde la memoria del invitado, pero no lo que el disco ya había aceptado. Un SSD o una caja que mientan al vaciar su caché pueden perder más.
- Un corte mientras `mkinitcpio` escribe en `/boot` o en la partición EFI. Es el mismo riesgo que en cualquier actualización del kernel.
- **Un corte a media copia con la versión final** (T4): solo con una anterior.
- **Un corte en el instante final de la copia** (T4b), cuando el kernel ya ha borrado la firma del origen: solo pruebas unitarias.
- La orden `boltctl config auth-mode disabled` que sugiere un aviso de la herramienta: no se ha ejecutado.
- **Repetir `prepare` sin reiniciar.** `migrate` da por buena la sonda de ese arranque, que es la del initramfs anterior; al nuevo no se le ha visto arrancar. Con el mismo disco en el mismo puerto los controladores son los mismos, pero conviene reiniciar siempre después de `prepare`.
- **Suspender** con la raíz en el SSD, y desconectarlo con el sistema en marcha.
- El reloj: esta VM no tiene, y el arnés pone la hora y ejecuta un `mkinitcpio -P` a mano tras el primer arranque, que en un Mac hace el propio sistema.
