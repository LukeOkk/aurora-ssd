#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
#
# Unit tests of linux/aurora-ssd. They need no root and touch no device: sysfs
# is a tree in a temporary folder and lsblk, blkid, btrfs, modinfo... are
# functions that answer from a table. They run on Linux and on macOS.
#
#   bash tests/unit.sh          (bash >= 5; shellcheck and dash if installed)
#
# shellcheck disable=SC2329 # functions that replace the ones the script calls

if ((BASH_VERSINFO[0] < 5)); then
    echo 'Hace falta bash 5 o posterior.' >&2
    exit 2
fi
export LC_ALL=C.UTF-8

HERE=$(cd -- "${BASH_SOURCE[0]%/*}" && pwd -P)
TOOL=$HERE/../linux/aurora-ssd
SHELLCHECK=${SHELLCHECK:-shellcheck}
TMP=$(cd -- "$(mktemp -d)" && pwd -P)
trap 'rm -rf -- "$TMP"' EXIT

# shellcheck source=../linux/aurora-ssd
source "$TOOL"
set +e

PASSED=0 FAILED=0 SKIPPED=0

section() { printf '== %s\n' "$1"; }

pass() { PASSED=$((PASSED + 1)); }

fail() {
    FAILED=$((FAILED + 1))
    printf '  FALLA %s\n' "$1"
    shift
    if (($#)); then printf '        %s\n' "$@"; fi
}

skip() {
    SKIPPED=$((SKIPPED + 1))
    printf '  SALTADA %s\n' "$1"
}

equal() {
    # equal LABEL EXPECTED ACTUAL
    if [[ $2 == "$3" ]]; then pass; else fail "$1" "se esperaba: ${2@Q}" "salió:       ${3@Q}"; fi
}

has() {
    # has LABEL TEXT ACTUAL: ACTUAL contains TEXT.
    if [[ $3 == *"$2"* ]]; then pass; else fail "$1" "se esperaba que tuviera: ${2@Q}" "salió: ${3@Q}"; fi
}

lacks() {
    if [[ $3 != *"$2"* ]]; then pass; else fail "$1" "sobra: ${2@Q}" "salió: ${3@Q}"; fi
}

capture() {
    # capture COMMAND...: in a subshell with errexit, as the script runs. Sets OUT and RC.
    OUT=$(set -e; "$@" 2>&1)
    RC=$?
}

# ---------------------------------------------------------------------------
# A fake machine
# ---------------------------------------------------------------------------

SYSFS=$TMP/sys PROCFS=$TMP/proc ETC_DIR=$TMP/etc/aurora-ssd STATE_DIR=$TMP/var RUN_DIR=$TMP/run
BOOT_DIR=$TMP/boot ESP_DIR=$TMP/boot/efi MODULES_DIR=$TMP/modules IMAGE_LAYOUT=$TMP/etc/image-layout
ENCRYPT_STATE=$TMP/boot/encrypt.state FSTAB=$TMP/etc/fstab LOG_FILE=$TMP/log
mkdir -p "$SYSFS/class/block" "$SYSFS/fs/btrfs" "$PROCFS/sys/kernel/random" "$ETC_DIR" "$STATE_DIR" "$RUN_DIR" \
    "$BOOT_DIR" "$MODULES_DIR"
echo 11111111-aaaa-bbbb-cccc-222222222222 > "$PROCFS/sys/kernel/random/boot_id"

node() { mkdir -p "$SYSFS/devices/$1"; }

bind() {
    # bind DEVICE DRIVER [MODULE]: no module when the driver is built in.
    node "$1"
    mkdir -p "$SYSFS/bus/any/drivers/$2"
    ln -sfn "$SYSFS/bus/any/drivers/$2" "$SYSFS/devices/$1/driver"
    if [[ -n ${3:-} ]]; then
        mkdir -p "$SYSFS/module/$3"
        ln -sfn "$SYSFS/module/$3" "$SYSFS/bus/any/drivers/$2/module"
    fi
}

depends() {
    # depends CONSUMER SUPPLIER: what device_link_add() leaves in sysfs.
    local link=$SYSFS/devices/virtual/devlink/platform:${2##*/}--platform:${1##*/}
    node "$1"
    node "$2"
    mkdir -p "$link"
    ln -sfn "$SYSFS/devices/$2" "$link/supplier"
    ln -sfn "$SYSFS/devices/$1" "$link/consumer"
    ln -sfn "$link" "$SYSFS/devices/$1/supplier:platform:${2##*/}"
}

block() {
    node "$1"
    ln -sfn "$SYSFS/devices/$1" "$SYSFS/class/block/${1##*/}"
}

# DEV[name.COLUMN]: what the fake lsblk, blkid and btrfs know about /dev/name.
declare -A DEV=()
declare -a DEVICES=()

device() {
    # device NAME COLUMN=VALUE...
    local name=$1 pair
    shift
    [[ -n ${DEV[$name.NAME]:-} ]] || DEVICES+=("$name")
    DEV[$name.NAME]=/dev/$name
    for pair; do DEV[$name.${pair%%=*}]=${pair#*=}; done
}

lsblk() {
    local columns='' only='' tree=1 name column line
    while (($#)); do
        case $1 in
            --) ;;
            -*o)
                [[ $1 != -d* ]] || tree=0
                columns=$2
                shift
                ;;
            /dev/*) only=${1#/dev/} ;;
        esac
        shift
    done
    [[ -z $only || -n ${DEV[$only.NAME]:-} ]] || return 32
    for name in "${DEVICES[@]}"; do
        if [[ -n $only && $name != "$only" ]]; then
            ((tree)) && [[ ${DEV[$name.PKNAME]:-} == "$only" ]] || continue
        fi
        line=''
        for column in ${columns//,/ }; do line+="${line:+ }${DEV[$name.$column]:-}"; done
        printf '%s\n' "$line"
    done
}

blkid() {
    # -p -o value -s TYPE|UUID -- NODE
    local name=${*: -1} tag=$5
    name=${name#/dev/}
    case ${DEV[$name.CONTENT]:-} in
        '' | none) return 2 ;;
        silent) return 0 ;;
        ambiguous) return 8 ;;
        broken) return 4 ;;
    esac
    if [[ $tag == TYPE ]]; then printf '%s\n' "${DEV[$name.CONTENT]}"; else printf '%s\n' "${DEV[$name.UUID]:-}"; fi
}

cmp() {
    # -s -i OFFSET:0 -n BYTES -- NODE /dev/zero: START and REST say whether the
    # beginning of the partition and what comes after are all zeros.
    local name=${7#/dev/}
    if [[ $3 == 0:0 ]]; then [[ ${DEV[$name.START]:-data} == zeros ]]; else [[ ${DEV[$name.REST]:-data} == zeros ]]; fi
}

btrfs() {
    local name=${*: -1}
    name=${name#/dev/}
    case "$1 $2" in
        'inspect-internal dump-super')
            [[ -n ${DEV[$name.SB_FSID]:-} ]] || return 1
            printf 'magic\t\t\t%s [match]\nfsid\t\t\t%s\nnum_devices\t\t%s\ndev_item.devid\t\t%s\n' \
                "${DEV[$name.SB_MAGIC]:-_BHRfS_M}" "${DEV[$name.SB_FSID]}" "${DEV[$name.SB_DEVICES]:-1}" "${DEV[$name.SB_DEVID]:-1}"
            ;;
        'replace status') printf '%s\n' "${REPLACE_STATUS:-Never started}" ;;
        *) return 1 ;;
    esac
}

readlink() {
    # Nothing in the fake /dev is a link.
    if [[ ${*: -1} == /dev/* ]]; then printf '%s\n' "${*: -1}"; else command readlink "$@"; fi
}

FSID=33333333-dddd-eeee-ffff-444444444444
machine() {
    # A Mac with Aurora on the internal disk and an external one with a partition of every kind.
    DEV=() DEVICES=()
    device nvme0n1 TYPE=disk SIZE=500000000000
    device nvme0n1p4 TYPE=part PKNAME=nvme0n1 SIZE=1073741824 PARTUUID=aaaa-4 CONTENT=ext4 RO=0 MOUNTPOINTS=/boot
    device nvme0n1p5 TYPE=part PKNAME=nvme0n1 SIZE=107374182400 PARTUUID=aaaa-5 CONTENT=btrfs UUID=$FSID RO=0 MOUNTPOINTS='/home\x0a/'
    device sda TYPE=disk SIZE=2000000000000
    device sda1 TYPE=part PKNAME=sda SIZE=209715200 PARTUUID=bbbb-1 CONTENT=vfat RO=0
    device sda2 TYPE=part PKNAME=sda SIZE=214748364800 PARTUUID=bbbb-2 CONTENT=ntfs RO=0
    device sda3 TYPE=part PKNAME=sda SIZE=536870912000 PARTUUID=bbbb-3 CONTENT=exfat RO=0
    ROOT_NODE=/dev/nvme0n1p5 ROOT_TYPE=part ROOT_DISK=nvme0n1 ROOT_PARTUUID=aaaa-5 ROOT_SIZE=107374182400 ROOT_FSID=$FSID
    BOOT_NODE=/dev/nvme0n1p4 BOOT_DISK=nvme0n1 ESP_DISK=nvme0n1
    TARGET_PARTUUID='' TARGET_TRANSPORT='' PREPARED_BOOT_ID='' STATE_STAGE='' STATE_STARTED='' STATE_SOURCE=''
    PROBLEMS=() REPLACE_STATUS=''
    rm -rf -- "$SYSFS/fs/btrfs" "$SYSFS/class/block"
    mkdir -p "$SYSFS/fs/btrfs/$FSID/devices" "$SYSFS/class/block"
    ln -s /nowhere "$SYSFS/fs/btrfs/$FSID/devices/nvme0n1p5"
    echo none > "$SYSFS/fs/btrfs/$FSID/exclusive_operation"
}

# ---------------------------------------------------------------------------
section 'Lectores pequeños'
# ---------------------------------------------------------------------------

equal 'human: GiB con coma decimal' '11,4 GiB' "$(human 12338593792)"
equal 'human: exacto' '1,0 MiB' "$(human 1048576)"
equal 'human: bytes' '512 B' "$(human 512)"
equal 'pad cuenta caracteres, no bytes' 'vacía   |' "$(pad vacía 8)|"
equal 'unescape: los \xNN de lsblk' 'a b' "$(unescape 'a\x20b')"
printf 'uno=1\ndos=a=b\nuno=3' > "$TMP/kv"
equal 'read_kv: la primera gana' 1 "$(read_kv "$TMP/kv" uno)"
equal 'read_kv: el valor puede llevar =' a=b "$(read_kv "$TMP/kv" dos)"
capture read_kv "$TMP/kv" tres
equal 'read_kv: clave ausente' 1 "$RC"
printf 'root=/dev/x quiet root=UUID=%s rw\n' "$FSID" > "$PROCFS/cmdline"
equal 'cmdline_root: vale la última' "UUID=$FSID" "$(cmdline_root)"

for args in '--desconocida' 'prepare migrate' 'status --target /dev/x' 'migrate --session' 'prepare --target'; do
    # shellcheck disable=SC2086 # several arguments
    capture bash "$TOOL" $args
    equal "argumentos «${args}»: error de uso" 2 "$RC"
done
capture bash "$TOOL" --version
equal '--version' "aurora-ssd $VERSION" "$OUT"
capture bash "$TOOL" --help
has '--help en español' 'Órdenes:' "$OUT"
has '--help documenta la variable de pruebas' AURORA_SSD_TEST_CONFIRM "$OUT"

# ---------------------------------------------------------------------------
section 'Módulos en el camino al disco (sysfs falso)'
# ---------------------------------------------------------------------------

# A USB stick (BOT) behind an Apple Type-C port. The PHY depends on the Type-C
# controller, which hangs from an I2C bus, and points back at the USB one.
usb=platform/soc/382280000.usb
phy=platform/soc/380000000.phy
tps=platform/soc/235010000.i2c/i2c-0/0-0038
disk=$usb/xhci-hcd.1.auto/usb1/1-1/1-1:1.0/host0/target0:0:0/0:0:0:0
bind "$usb" dwc3-apple dwc3_apple
bind "$usb/xhci-hcd.1.auto" xhci-hcd xhci_plat_hcd
bind "$usb/xhci-hcd.1.auto/usb1/1-1" usb
bind "$usb/xhci-hcd.1.auto/usb1/1-1/1-1:1.0" usb-storage usb_storage
bind "$disk" sd
block "$disk/block/sda"
block "$disk/block/sda/sda2"
bind "$phy" phy-apple-atc phy_apple_atc
bind "$tps" tps6598x tps6598x
bind platform/soc/235010000.i2c i2c-pasemi i2c_pasemi_platform
bind platform/soc/382f00000.iommu apple-dart apple_dart
bind platform/soc/382280000.power pmgr-pwrstate
depends "$usb" "$phy"
depends "$usb" platform/soc/382f00000.iommu
depends "$usb" platform/soc/382280000.power
depends "$phy" "$tps"
depends "$tps" "$usb"
equal 'USB (BOT): ancestros y proveedores recursivos, con ciclo' \
    'apple_dart dwc3_apple i2c_pasemi_platform phy_apple_atc tps6598x usb_storage xhci_plat_hcd' \
    "$(path_modules sda2 | sort | tr '\n' ' ' | sed 's/ $//')"

uas=$usb/xhci-hcd.1.auto/usb2/2-1/2-1:1.0
bind "$uas" uas uas
bind "$uas/host1/target1:0:0/1:0:0:0" sd
block "$uas/host1/target1:0:0/1:0:0:0/block/sdb"
block "$uas/host1/target1:0:0/1:0:0:0/block/sdb/sdb1"
out=$(path_modules sdb1)
has 'UAS: el módulo es uas' uas "$out"
lacks 'UAS: sin usb_storage' usb_storage "$out"

# An NVMe drive in a Thunderbolt enclosure: the tunnelled port depends on the host interface.
nhi=platform/soc/701000000.thunderbolt
pci=platform/soc/702000000.pcie/pci0000:00/0000:00:00.0/0000:01:00.0/0000:02:00.0
bind "$nhi" thunderbolt-apple thunderbolt_apple
bind platform/soc/702000000.pcie apple-pcie pcie_apple
bind "$pci" nvme nvme
depends platform/soc/702000000.pcie "$nhi"
block "$pci/nvme/nvme1/nvme1n1"
block "$pci/nvme/nvme1/nvme1n1/nvme1n1p2"
equal 'NVMe por Thunderbolt: incluye el controlador del túnel' 'nvme pcie_apple thunderbolt_apple' \
    "$(path_modules nvme1n1p2 | sort | tr '\n' ' ' | sed 's/ $//')"

# With native multipath the disk is virtual and links to its controllers.
head=virtual/nvme-subsystem/nvme-subsys1
block "$head/nvme1n2"
block "$head/nvme1n2/nvme1n2p2"
ln -sfn "$SYSFS/devices/$pci/nvme/nvme1" "$SYSFS/devices/$head/nvme1"
has 'NVMe multipath: sigue hasta el controlador real' thunderbolt_apple "$(path_modules nvme1n2p2)"

previous=$usb
for ((i = 0; i < MAX_SYSFS_NODES + 50; i++)); do
    bind "platform/chain$i" "chain$i" "chain$i"
    depends "$previous" "platform/chain$i"
    previous=platform/chain$i
done
count=$(path_modules sda2 | wc -l)
if ((count <= MAX_SYSFS_NODES && count > 100)); then pass; else fail 'cadena enorme: se corta en el límite' "$count"; fi

# loadable_modules: two kernels; only what both know and is a file.
mkdir -p "$MODULES_DIR/7.0-a" "$MODULES_DIR/7.0-b" "$MODULES_DIR/sin-imagen"
echo linux-a > "$MODULES_DIR/7.0-a/pkgbase"
echo linux-b > "$MODULES_DIR/7.0-b/pkgbase"
echo linux-c > "$MODULES_DIR/sin-imagen/pkgbase"
touch "$BOOT_DIR/vmlinuz-linux-a" "$BOOT_DIR/vmlinuz-linux-b"
modinfo() {
    # -k RELEASE -F filename MODULE
    case $5 in
        nvme) echo '(builtin)' ;;
        solo_a) [[ $2 == 7.0-a ]] && echo "/usr/lib/modules/$2/solo_a.ko" ;;
        inventado) return 1 ;;
        *) echo "/usr/lib/modules/$2/$5.ko" ;;
    esac
}
equal 'kernel_releases: solo los que tienen imagen' '7.0-a 7.0-b' "$(kernel_releases | tr '\n' ' ' | sed 's/ $//')"
equal 'loadable_modules: sin integrados, desconocidos ni repetidos' 'usb_storage uas' \
    "$(printf '%s\n' usb-storage nvme inventado uas usb_storage solo_a | loadable_modules | tr '\n' ' ' | sed 's/ $//')"

# ---------------------------------------------------------------------------
section 'Transporte: igual en el sistema y en el initramfs'
# ---------------------------------------------------------------------------

transports=(
    "/sys/devices/$disk/block/sda/sda2|usb"
    "/sys/devices/$uas/host1/target1:0:0/1:0:0:0/block/sdb/sdb1|usb"
    "/sys/devices/$pci/nvme/nvme1/nvme1n1/nvme1n1p2|nvme"
    "/sys/devices/$head/nvme1n2/nvme1n2p2|nvme"
    '/sys/devices/pci0000:00/0000:00:03.0/virtio1/block/vda/vda1|virtio'
    '/sys/devices/pci0000:00/0000:00:1f.2/ata1/host0/target0:0:0/0:0:0:0/block/sda/sda1|ata'
    '/sys/devices/platform/soc/1.mmc/mmc_host/mmc0/mmc0:0001/block/mmcblk0/mmcblk0p1|mmc'
    '/sys/devices/virtual/block/loop0|other'
)
declare -f transport_of > "$TMP/transport.sh"
# shellcheck disable=SC2016 # for the other shell to expand
echo 'transport_of "$1"' >> "$TMP/transport.sh"
shells=(sh)
if command -v dash >/dev/null; then shells+=(dash); fi
for entry in "${transports[@]}"; do
    equal "transport_of ${entry%|*}" "${entry#*|}" "$(transport_of "${entry%|*}")"
    for shell in "${shells[@]}"; do
        equal "transport_of en $shell ${entry%|*}" "${entry#*|}" "$("$shell" "$TMP/transport.sh" "${entry%|*}")"
    done
done

# ---------------------------------------------------------------------------
section 'Contenidos: la lista blanca'
# ---------------------------------------------------------------------------

machine
for type in ntfs ext2 ext3 ext4 btrfs xfs f2fs; do
    if content_allowed "$type"; then pass; else fail "se admite $type"; fi
    device sda2 "CONTENT=$type" SB_FSID=otro
    equal "destino con $type" '' "$(target_problem /dev/sda2)"
done
refused=(exfat vfat msdos apfs hfs hfsplus crypto_LUKS BitLocker LVM2_member linux_raid_member zfs_member swap swsuspend
    isw_raid_member ddf_raid_member bcache ceph_bluestore iso9660 udf squashfs erofs bcachefs nilfs2 jfs reiserfs ufs
    minix DM_verity_hash NTFS Ext4 'ext4 ' tipo-del-futuro)
for type in "${refused[@]}"; do
    if content_allowed "$type"; then fail "no se admite $type"; else pass; fi
    device sda2 "CONTENT=$type"
    if [[ -n $(target_problem /dev/sda2) ]]; then pass; else fail "destino con $type: se rechaza"; fi
done
for type in exfat vfat apfs hfsplus crypto_LUKS LVM2_member linux_raid_member zfs_member swap; do
    device sda2 "CONTENT=$type"
    has "destino con $type: se dice por qué" 'nunca se sobrescribe' "$(target_problem /dev/sda2)"
done

machine
device sda2 CONTENT=none START=zeros REST=zeros
equal 'sin firma y todo ceros: vacía' empty "$(content_of /dev/sda2)"
equal 'partición vacía: vale' '' "$(target_problem /dev/sda2)"
if has_leftovers /dev/sda2 214748364800; then fail 'partición a ceros: sin restos'; else pass; fi
device sda2 CONTENT=silent
equal 'blkid sin respuesta y sin error: vacía' empty "$(content_of /dev/sda2)"
device sda2 CONTENT=none REST=data
equal 'sin firma, con el principio a ceros y restos después: vacía' empty "$(content_of /dev/sda2)"
equal '  y vale (así deja macOS una partición sin formato)' '' "$(target_problem /dev/sda2)"
if has_leftovers /dev/sda2 214748364800; then pass; else fail '  y se ven los restos'; fi
device sda2 START=data
equal 'sin firma, con datos desde el principio' unknown "$(content_of /dev/sda2)"
has '  se rechaza: puede ser un volumen cifrado' 'datos sin firma reconocible' "$(target_problem /dev/sda2)"
device sda2 CONTENT=ambiguous
has 'varias firmas: se rechaza' 'varios sistemas de archivos' "$(target_problem /dev/sda2)"
device sda2 CONTENT=broken
has 'ilegible: se rechaza' 'no se puede leer' "$(target_problem /dev/sda2)"

fake_cmp=$(declare -f cmp)
unset -f cmp
dd if=/dev/zero of="$TMP/vacio" bs=1048576 count=0 seek=9 2>/dev/null
if zeros "$TMP/vacio" 0 65536 && ! has_leftovers "$TMP/vacio" 9437184; then pass; else fail 'nueve MiB de ceros'; fi
for at in 0 65535 65536; do
    cp "$TMP/vacio" "$TMP/con-datos"
    printf x | dd of="$TMP/con-datos" bs=1 seek="$at" conv=notrunc 2>/dev/null
    if zeros "$TMP/con-datos" 0 65536; then starts=zeros; else starts=data; fi
    equal "un byte en $at: ¿cuenta como principio?" "$( ((at < 65536)) && echo data || echo zeros)" "$starts"
done
for at in 143360 9175040; do
    # The first and the last of the 64 samples.
    cp "$TMP/vacio" "$TMP/con-datos"
    printf x | dd of="$TMP/con-datos" bs=1 seek="$at" conv=notrunc 2>/dev/null
    if has_leftovers "$TMP/con-datos" 9437184; then pass; else fail "restos en $at"; fi
done
eval "$fake_cmp"

# ---------------------------------------------------------------------------
section 'El destino: dónde está y si está en uso'
# ---------------------------------------------------------------------------

machine
equal 'ntfs, en otro disco, libre y con sitio: vale' '' "$(target_problem /dev/sda2)"
has 'disco entero' 'no es una partición' "$(target_problem /dev/sda)"
has 'dispositivo que lsblk no conoce' 'no es una partición' "$(target_problem /dev/sdz9)"
has 'partición del disco de arranque' 'disco del que arranca' "$(target_problem /dev/nvme0n1p4)"
has 'la propia raíz' 'disco del que arranca' "$(target_problem /dev/nvme0n1p5)"
device sda2 MOUNTPOINTS='/mnt\x0a/otra'
has 'montada' 'está en uso' "$(target_problem /dev/sda2)"
device sda2 MOUNTPOINTS='[SWAP]'
has 'swap activa' 'está en uso' "$(target_problem /dev/sda2)"
device sda2 MOUNTPOINTS=''
mkdir -p "$SYSFS/class/block/sda2/holders/dm-0"
has 'usada por un dispositivo dm' 'en uso por dm-0' "$(target_problem /dev/sda2)"
rm -rf -- "$SYSFS/class/block/sda2"
mkdir -p "$SYSFS/fs/btrfs/otro/devices"
ln -s /nowhere "$SYSFS/fs/btrfs/otro/devices/sda2"
has 'segundo disco de un btrfs montado' 'btrfs montado' "$(target_problem /dev/sda2)"
rm -rf -- "$SYSFS/fs/btrfs/otro"
device sda2 RO=1
has 'solo lectura' 'solo lectura' "$(target_problem /dev/sda2)"
device sda2 RO=0 PARTUUID=''
has 'sin PARTUUID' 'PARTUUID' "$(target_problem /dev/sda2)"
device sda2 PARTUUID=bbbb-2 SIZE=107374182399
has 'un byte más pequeña que la raíz' 'es pequeña' "$(target_problem /dev/sda2)"
device sda2 SIZE=107374182400
equal 'justo del tamaño de la raíz: vale' '' "$(target_problem /dev/sda2)"
device sda2 PKNAME=''
has 'sin disco conocido' 'no se sabe a qué disco' "$(target_problem /dev/sda2)"

machine
device sda2 CONTENT=btrfs UUID=otro SB_FSID=otro SB_DEVICES=2
has 'btrfs de varios discos' 'varios discos' "$(target_problem /dev/sda2)"
device sda2 UUID=$FSID SB_FSID=$FSID SB_DEVICES=1 SB_DEVID=1
STATE_STARTED=bbbb-2
has 'una copia completa del sistema' 'el mismo UUID' "$(target_problem /dev/sda2)"
device sda2 SB_DEVID=0
equal 'nuestra copia a medias: vale' '' "$(target_problem /dev/sda2)"
STATE_STARTED=''
has 'una copia a medias que no empezamos aquí' 'el mismo UUID' "$(target_problem /dev/sda2)"

machine
equal 'node_of_partuuid' /dev/sda2 "$(node_of_partuuid BBBB-2)"
capture node_of_partuuid no-existe
equal 'node_of_partuuid: ninguna' 1 "$RC"
device sdb2 TYPE=part PKNAME=sdb PARTUUID=bbbb-2
capture node_of_partuuid bbbb-2
equal 'node_of_partuuid: dos iguales (disco clonado)' 2 "$RC"
machine
equal 'external_partitions: solo las del otro disco' '/dev/sda1 /dev/sda2 /dev/sda3' "$(external_partitions | tr '\n' ' ' | sed 's/ $//')"
ln -sfn "$SYSFS/devices/$disk/block/sda/sda2" "$SYSFS/class/block/sda2"
table=$(print_disk_table /dev/sda2)
equal 'la tabla marca una sola partición para borrar' 1 "$(grep -c 'SE BORRA ENTERA' <<< "$table")"
has 'y es la elegida' '>> sda2' "$(grep 'SE BORRA ENTERA' <<< "$table")"
equal 'las demás no se tocan' 2 "$(grep -c 'no se toca' <<< "$table")"

# ---------------------------------------------------------------------------
section 'El sistema: raíz, /boot y device tree'
# ---------------------------------------------------------------------------

ROOT_FSTYPE=btrfs
findmnt() { if [[ $* == *FSTYPE* ]]; then echo "$ROOT_FSTYPE"; fi; }
findfs() { [[ $1 == PARTUUID=aaaa-5 ]] && echo /dev/nvme0n1p5; }
printf 'UUID=%s / btrfs subvol=root 0 0\n# /dev/nvme0n1p5 /x btrfs\nUUID=ffff /boot ext4 defaults 0 2\n' "$FSID" > "$FSTAB"
printf 'root=UUID=%s rootflags=subvol=root\n' "$FSID" > "$PROCFS/cmdline"

system_problems() {
    PROBLEMS=()
    check_root_fs "${1:-}"
    check_boot_chain "${2:-internal}"
    printf '%s\n' "${PROBLEMS[@]}"
}

good_boot() {
    machine
    ROOT_FSTYPE=btrfs
    mkdir -p "$SYSFS/firmware/devicetree/base/chosen"
    printf 'uuid\0' > "$SYSFS/firmware/devicetree/base/chosen/aurora,efi-system-partition"
    rm -f -- "$SYSFS/firmware/devicetree/base/chosen/asahi,efi-system-partition"
    touch "$IMAGE_LAYOUT"
    echo phase=declined > "$ENCRYPT_STATE"
}

good_boot
equal 'instalación normal sin cifrar: sin problemas' '' "$(system_problems)"
ROOT_TYPE=crypt ROOT_NODE=/dev/mapper/root ROOT_DISK=''
has 'raíz LUKS: se rechaza' 'cifrada (LUKS)' "$(system_problems)"
good_boot
ROOT_TYPE=lvm
has 'raíz en LVM: se rechaza' 'no es una partición normal' "$(system_problems)"
good_boot
ROOT_FSTYPE=ext4
has 'raíz ext4: se rechaza' 'la raíz es ext4' "$(system_problems)"
good_boot
ln -s /nowhere "$SYSFS/fs/btrfs/$FSID/devices/sdc1"
has 'raíz btrfs en dos discos: se rechaza' 'usa 2 dispositivos' "$(system_problems)"
equal 'salvo mientras dura nuestra copia' '' "$(system_problems replacing)"
good_boot
rm "$SYSFS/firmware/devicetree/base/chosen/aurora,efi-system-partition"
has 'sin handoff de la partición EFI: se rechaza' 'device tree' "$(system_problems)"
printf 'uuid\0' > "$SYSFS/firmware/devicetree/base/chosen/asahi,efi-system-partition"
equal 'vale el handoff con el nombre de Asahi' '' "$(system_problems)"
good_boot
echo phase=encrypted > "$ENCRYPT_STATE"
has 'instalación cifrada: se rechaza' 'phase=declined' "$(system_problems)"
rm "$ENCRYPT_STATE"
has 'sin encrypt.state: se rechaza' 'phase=declined' "$(system_problems)"
good_boot
rm "$IMAGE_LAYOUT"
has 'no es Aurora: se rechaza' 'no parece una instalación de Aurora' "$(system_problems)"
good_boot
BOOT_NODE=''
has '/boot dentro de la raíz: se rechaza' '/boot no es una partición aparte' "$(system_problems)"
good_boot
BOOT_DISK=sdq
has '/boot en otro disco antes de migrar: se rechaza' 'ya no está en el disco interno' "$(system_problems)"
equal 'pero es lo normal después' '' "$(system_problems '' any)"
good_boot
printf 'root=UUID=0000 quiet\n' > "$PROCFS/cmdline"
has 'root= no es el UUID del btrfs: se rechaza' 'se esperaba «root=UUID=' "$(system_problems)"
printf 'root=UUID=%s\n' "${FSID^^}" > "$PROCFS/cmdline"
equal 'mayúsculas en root=: da igual' '' "$(system_problems)"
for spec in /dev/nvme0n1p5 PARTUUID=aaaa-5; do
    printf '%s /home btrfs subvol=home 0 0\n' "$spec" > "$FSTAB"
    has "fstab con $spec: se rechaza" "monta /home con «${spec}»" "$(system_problems)"
done

# status looks at all that again, and at the initramfs.
check_images() { [[ $1 == "$PROBE_IN_IMAGE" ]]; }
boot_copy_failures() { printf '%s' "${LIMINE_FAILURES:-}"; }
printf 'UUID=%s / btrfs subvol=root 0 0\n' "$FSID" > "$FSTAB"
status_problems() {
    status_checks "$1"
    printf '%s\n' "${PROBLEMS[@]}"
}
good_boot
PROBE_IN_IMAGE=with
equal 'status: preparado y en orden' '' "$(status_problems prepared)"
has 'status: sin preparar, pero con restos en el initramfs' 'restos de aurora-ssd' "$(status_problems none)"
PROBE_IN_IMAGE=without
has 'status: migrado y el initramfs sin la sonda' 'antes de reiniciar' "$(status_problems migrated)"
equal 'status: sin preparar y en orden' '' "$(status_problems none)"
LIMINE_FAILURES=$'FAIL: uno\nFAIL: dos'
has 'status: cuenta lo que diga aurora-limine-check' 'FAIL: uno; FAIL: dos' "$(status_problems none)"
LIMINE_FAILURES=''
BOOT_DISK=sdq PROBE_IN_IMAGE=with
equal 'status: migrado, con /boot en otro disco' '' "$(status_problems migrated)"
echo phase=encrypted > "$ENCRYPT_STATE"
has 'status: una actualización cambió encrypt.state' 'phase=declined' "$(status_problems migrated)"

# ---------------------------------------------------------------------------
section 'La sonda de este arranque'
# ---------------------------------------------------------------------------

machine
ln -sfn "$SYSFS/devices/$disk/block/sda/sda2" "$SYSFS/class/block/sda2"
TARGET_PARTUUID=bbbb-2
early() {
    # early KEY=VALUE...: a good record with some lines changed.
    local pair
    printf 'format=1\nseen=1\npartuuid=bbbb-2\ntransport=usb\nwaited=0\nboot_id=%s\n' "$(boot_id)" > "$RUN_DIR/early"
    for pair; do
        sed "s|^${pair%%=*}=.*|$pair|" "$RUN_DIR/early" > "$TMP/early"
        mv "$TMP/early" "$RUN_DIR/early"
    done
}
early
equal 'todo coincide' '' "$(early_problem /dev/sda2)"
early seen=0
has 'no vio el disco' 'no apareció' "$(early_problem /dev/sda2)"
early partuuid=bbbb-3
has 'buscaba otra partición' 'otra partición' "$(early_problem /dev/sda2)"
early transport=nvme
has 'llegó por otro bus' 'cambiaría de sitio' "$(early_problem /dev/sda2)"
early boot_id=viejo
has 'es de otro arranque' 'no pasó por la sonda' "$(early_problem /dev/sda2)"
rm "$RUN_DIR/early"
has 'no hay sonda' 'no pasó por la sonda' "$(early_problem /dev/sda2)"
PREPARED_BOOT_ID=$(boot_id)
has 'todavía no se ha reiniciado' 'todavía no has reiniciado' "$(early_problem /dev/sda2)"

confirm() { AURORA_SSD_TEST_CONFIRM=$1 confirm_erase /dev/sda2 < /dev/null; }
if confirm 'BORRAR sda2'; then pass; else fail 'confirmación exacta'; fi
for answer in 'borrar sda2' 'BORRAR sda' 'BORRAR sda2 ' ' BORRAR sda2' 'BORRAR  sda2' 'BORRAR /dev/sda2' sí si BORRAR sda2 '*' 'BORRAR sda?'; do
    if confirm "$answer"; then fail "confirmación «${answer}»: no vale"; else pass; fi
done
capture confirm ''
equal 'sin terminal: no se confirma' 1 "$RC"

# ---------------------------------------------------------------------------
section 'Etapas'
# ---------------------------------------------------------------------------

machine
equal 'recién instalado' none "$(detect_stage)"
TARGET_PARTUUID=bbbb-2
equal 'preparado' prepared "$(detect_stage)"
STATE_STAGE=replacing
equal 'copia cortada: vuelve a preparado' prepared "$(detect_stage)"
echo 'device replace' > "$SYSFS/fs/btrfs/$FSID/exclusive_operation"
equal 'copia en marcha' replacing "$(detect_stage)"
echo none > "$SYSFS/fs/btrfs/$FSID/exclusive_operation"
ROOT_PARTUUID=bbbb-2 ROOT_DISK=sda
equal 'la raíz ya está en el SSD, falta rematar' finishing "$(detect_stage)"
STATE_STAGE=migrated
equal 'terminado' migrated "$(detect_stage)"
TARGET_PARTUUID=''
equal 'raíz externa que no movimos nosotros' moved "$(detect_stage)"

# ---------------------------------------------------------------------------
section 'Archivos que deja prepare'
# ---------------------------------------------------------------------------

machine
TARGET_PARTUUID=bbbb-2 TARGET_TRANSPORT=usb PREPARED_BOOT_ID=uno
target_conf > "$ETC_DIR/target.conf"
TARGET_PARTUUID='' TARGET_TRANSPORT='' PREPARED_BOOT_ID=''
load_config
equal 'target.conf: se escribe y se lee' 'bbbb-2 usb uno' "$TARGET_PARTUUID $TARGET_TRANSPORT $PREPARED_BOOT_ID"
# shellcheck disable=SC2016 # it must not expand
printf 'partuuid=$(touch %s)\n' "$TMP/ejecutado" > "$ETC_DIR/target.conf"
capture load_config
equal 'target.conf manipulado: se rechaza' 1 "$RC"
if [[ ! -e $TMP/ejecutado ]]; then pass; else fail 'target.conf no se ejecuta nunca'; fi

(
    # As mkinitcpio reads it.
    MODULES=(uno) HOOKS=(base)
    dropin_conf usb_storage uas > "$TMP/dropin"
    # shellcheck disable=SC1091
    source "$TMP/dropin"
    printf '%s|%s\n' "${MODULES[*]}" "${HOOKS[*]}"
) > "$TMP/out"
equal 'drop-in: añade, no sustituye' 'uno usb_storage uas|base aurora-ssd' "$(< "$TMP/out")"
lacks 'drop-in: ningún módulo con «?»' '?' "$(grep MODULES "$TMP/dropin")"

mkdir -p "$ETC_DIR"
touch "$ETC_DIR/early-probe" "$ETC_DIR/aurora-ssd-early.service"
hook_script > "$TMP/hook"
if bash -n "$TMP/hook"; then pass; else fail 'el hook es bash válido'; fi
hook_calls() (
    # The hook with mkinitcpio's functions replaced by a recorder.
    add_module() { echo "module $1"; }
    add_binary() { echo "binary $1"; }
    add_file() { echo "file $2 $3"; }
    add_symlink() { echo "link $1 $2"; }
    map() { local command=$1 item; shift; for item; do "$command" "$item"; done; }
    warning() { echo "warning"; }
    # shellcheck disable=SC1091
    source "$TMP/hook"
    build
)
calls=$(hook_calls)
for module in usb_storage uas sd_mod xhci_hcd xhci_plat_hcd xhci_pci nvme thunderbolt thunderbolt_apple dwc3 dwc3_apple typec; do
    has "el hook pide $module como opcional" "module $module?" "$calls"
done
has 'el hook mete la sonda' 'file /usr/lib/aurora-ssd/early-probe 755' "$calls"
has 'el hook activa la unidad' 'link /usr/lib/systemd/system/initrd.target.wants/aurora-ssd-early.service' "$calls"
lacks 'sin Thunderbolt no hay regla udev' rules.d "$calls"
probe_script aaaa-5 > "$TMP/probe"
for command in sh btrfs dd mkdir mount mv readlink rm sleep udevadm umount; do
    has "el hook lleva $command, que usa la sonda" "binary $command"$'\n' "$calls"$'\n'
    if [[ $command == sh ]] || grep -qE "(^|[ |(])$command " "$TMP/probe"; then pass; else fail "la sonda usa $command"; fi
done
unit=$(probe_unit)
has 'la unidad va antes de montar la raíz' 'Before=sysroot.mount' "$unit"
has 'la unidad no puede impedir el arranque' 'ExecStart=-/usr/lib/aurora-ssd/early-probe' "$unit"
lacks 'nada la exige' 'RequiredBy' "$unit"

# Thunderbolt: the Mac's own router, an authorized dock, the enclosure behind it and a stranger.
tb() {
    # tb NAME PARENT AUTHORIZED ID
    mkdir -p "$SYSFS/devices/tb/$2/$1" "$SYSFS/bus/thunderbolt/devices"
    echo "$3" > "$SYSFS/devices/tb/$2/$1/authorized"
    echo "$4" > "$SYSFS/devices/tb/$2/$1/unique_id"
    ln -sfn "$SYSFS/devices/tb/$2/$1" "$SYSFS/bus/thunderbolt/devices/$1"
}
tb 0-0 domain0 1 00000000-0000-0000-0000-000000000000
tb 0-301 domain0/0-0/0-1 1 22222222-0000-0000-0000-000000000000
tb 0-1 domain0/0-0 1 11111111-0000-0000-0000-000000000000
tb 0-3 domain0/0-0 0 33333333-0000-0000-0000-000000000000
rules=$(thunderbolt_rules)
equal 'reglas: una por dispositivo autorizado' 2 "$(wc -l <<< "$rules" | tr -d ' ')"
has 'reglas: primero el de más arriba' '11111111-' "$(head -n 1 <<< "$rules")"
lacks 'reglas: no autoriza lo que no lo está' 33333333- "$rules"
lacks 'reglas: sin el propio Mac' 00000000-0000-0000-0000-000000000000 "$rules"
equal 'reglas: formato' \
    'ACTION=="add|change", SUBSYSTEM=="thunderbolt", ENV{DEVTYPE}=="thunderbolt_device", ATTR{unique_id}=="11111111-0000-0000-0000-000000000000", ATTR{authorized}=="0", ATTR{authorized}="1"' \
    "$(head -n 1 <<< "$rules")"
has 'USB con un Thunderbolt sin autorizar: se avisa' 'NO la autorices' "$(warn_thunderbolt usb 2>&1)"
equal 'por NVMe no hace falta avisar' '' "$(warn_thunderbolt nvme 2>&1)"
tb 0-3 domain0/0-0 1 33333333-0000-0000-0000-000000000000
equal 'sin dispositivos por autorizar no se avisa' '' "$(warn_thunderbolt usb 2>&1)"
tb 0-3 domain0/0-0 1 'x", RUN+="/bin/sh'
lacks 'un identificador raro no llega a la regla' RUN "$(thunderbolt_rules)"

# ---------------------------------------------------------------------------
section 'La sonda: copias cortadas a medias (mandos falsos)'
# ---------------------------------------------------------------------------

# The generated probe itself, with its paths moved into the temporary folder and
# the commands it uses replaced. S is the internal partition and T the target:
# small files with a real signature and, next to them, what btrfs would say.
export FAKE=$TMP/initramfs
mkdir -p "$FAKE/bin"
cat > "$FAKE/bin/btrfs" <<'EOF'
#!/bin/sh
for last; do :; done
case "$1 $2" in
    'inspect-internal dump-super')
        file=$(readlink -f "$last")
        [ -e "$file.super" ] || exit 1
        . "$file.super"
        magic=$(dd if="$file" bs=1 skip=65600 count=8 2>/dev/null | tr '\0' .)
        if [ "$magic" = _BHRfS_M ] && [ "$csum" = ok ]; then match='[match]'; else match="[DON'T MATCH]"; fi
        printf 'csum\t\t\t0x1234 %s\nbytenr\t\t\t65536\nmagic\t\t\t%s [match]\nfsid\t\t\t%s\n' "$match" "$magic" "$fsid"
        printf 'metadata_uuid\t\t0\ngeneration\t\t%s\nchunk_root_generation\t7\ndev_item.devid\t\t%s\n' "$generation" "$devid"
        ;;
    'inspect-internal dump-tree')
        . "$(readlink -f "$last").super"
        printf 'device tree key (DEV_TREE ROOT_ITEM 0)\n\titem 0 key (DEV_STATS PERSISTENT_ITEM 0) itemoff 1 itemsize 1\n'
        printf '\t\tpersistent item objectid DEV_STATS offset 0\n\titem 1 key (0 DEV_REPLACE 0) itemoff 1 itemsize 72\n'
        printf '\t\tsrc devid 1 cursor left 1 cursor right 2 mode ALWAYS\n\t\tstate %s write errors 0 uncorrectable read errors 0\n' "$replace"
        printf '\titem 2 key (1 DEV_EXTENT 1) itemoff 1 itemsize 48\n\t\tstate STARTED\n'
        ;;
    'replace cancel')
        read -r file < "$FAKE/mounted" || exit 1
        echo "cancel ${file##*/}" >> "$FAKE/calls"
        [ ! -e "$FAKE/cancel-fails" ] || exit 1
        echo replace=CANCELED >> "$file.super"
        ;;
esac
EOF
cat > "$FAKE/bin/mount" <<'EOF'
#!/bin/sh
[ "$1 $2 $3 $4" = '-t btrfs -o degraded' ] || exit 1
echo "mount ${5##*/}" >> "$FAKE/calls"
[ ! -e "$FAKE/mount-fails" ] || exit 32
readlink -f "$5" > "$FAKE/mounted"
EOF
cat > "$FAKE/bin/umount" <<'EOF'
#!/bin/sh
echo umount >> "$FAKE/calls"
rm "$FAKE/mounted"
EOF
cat > "$FAKE/bin/udevadm" <<'EOF'
#!/bin/sh
echo "udevadm $1" >> "$FAKE/calls"
EOF
cat > "$FAKE/bin/sleep" <<'EOF'
#!/bin/sh
# One second goes by, and the disk appears when the test says so.
read -r now _ < "$FAKE/proc/uptime"
now=$((${now%.*} + 1))
echo "$now.50 0" > "$FAKE/proc/uptime"
if [ -e "$FAKE/plug-at" ] && [ "$now" -ge "$(cat "$FAKE/plug-at")" ]; then
    ln -sfn "$FAKE/sda2" "$FAKE/dev/disk/by-partuuid/bbbb-2"
fi
EOF
chmod +x "$FAKE"/bin/*

boot() {
    # boot TARGET SOURCE [ARMED]: run the probe. Each is "absent" or
    # "MAGIC FSID DEVID GENERATION REPLACE CSUM". Leaves the results in EARLY,
    # CALLS, and S and T ("signed" or "clean").
    local which spec file magic fsid devid generation replace csum
    rm -rf -- "${FAKE:?}"/{dev,proc,sys,run,calls,console} "$FAKE"/sda2* "$FAKE"/nvme0n1p5*
    mkdir -p "$FAKE/dev/disk/by-partuuid" "$FAKE/proc/sys/kernel/random" "$FAKE/sys/class/block" \
        "$FAKE/sys/devices/x/usb1/1-1/block/sda/sda2"
    ln -s "$FAKE/sys/devices/x/usb1/1-1/block/sda/sda2" "$FAKE/sys/class/block/sda2"
    echo '3.10 0' > "$FAKE/proc/uptime"
    echo un-arranque > "$FAKE/proc/sys/kernel/random/boot_id"
    : > "$FAKE/calls"
    for which in "sda2 bbbb-2 $1" "nvme0n1p5 aaaa-5 $2"; do
        read -r file link spec <<< "$which"
        dd if=/dev/zero of="$FAKE/$file" bs=1024 count=68 2>/dev/null
        [[ $spec != absent ]] || continue
        read -r magic fsid devid generation replace csum <<< "$spec"
        if [[ $magic == ok ]]; then printf _BHRfS_M | dd of="$FAKE/$file" bs=1 seek=65600 conv=notrunc 2>/dev/null; fi
        if [[ $fsid != - ]]; then
            printf 'fsid=%s\ndevid=%s\ngeneration=%s\nreplace=%s\ncsum=%s\n' "$fsid" "$devid" "$generation" "$replace" \
                "${csum:-ok}" > "$FAKE/$file.super"
        fi
        ln -s "$FAKE/$file" "$FAKE/dev/disk/by-partuuid/$link"
    done
    probe_script "${3-aaaa-5}" | sed -e "s|/proc/|$FAKE/proc/|g" -e "s|/dev/disk/|$FAKE/dev/disk/|g" \
        -e "s|/dev/console|$FAKE/console|g" -e "s|run=/run/aurora-ssd|run=$FAKE/run|" -e "s|/sys/class|$FAKE/sys/class|g" > "$FAKE/probe"
    PATH=$FAKE/bin:$PATH "$PROBE_SHELL" "$FAKE/probe" > "$FAKE/journal" 2>&1
    RC=$?
    EARLY=$(cat "$FAKE/run/early" 2>/dev/null)
    CALLS=$(tr '\n' ' ' < "$FAKE/calls")
    S=clean T=clean
    if [[ $(dd if="$FAKE/nvme0n1p5" bs=1 skip=65600 count=8 2>/dev/null | tr '\0' .) == _BHRfS_M ]]; then S=signed; fi
    if [[ $(dd if="$FAKE/sda2" bs=1 skip=65600 count=8 2>/dev/null | tr '\0' .) == _BHRfS_M ]]; then T=signed; fi
}

expect() {
    # expect LABEL RECOVERED SOURCE TARGET [CALLS]
    local recovered
    recovered=$(sed -n 's/^recovered=//p' <<< "$EARLY")
    equal "$1" "recovered=$2 interna=$3 ssd=$4 salida=0" "recovered=$recovered interna=$S ssd=$T salida=$RC"
    if (($# > 4)); then equal "$1: qué ejecuta" "$5" "${CALLS% }"; fi
}

TARGET_PARTUUID=bbbb-2 ROOT_FSID=$FSID
half="ok $FSID 0 64 STARTED" running="ok $FSID 1 64 STARTED" quiet="ok $FSID 1 64 FINISHED"
for PROBE_SHELL in "${shells[@]}"; do
    boot 'absent' "$quiet"
    expect "[$PROBE_SHELL] arranque normal sin el SSD" none signed clean ''
    boot "ok - - - -" "$quiet"
    expect "[$PROBE_SHELL] SSD con otra cosa: ni se toca" none signed signed ''
    boot "$half" "$running"
    expect "[$PROBE_SHELL] corte a media copia" canceled signed clean 'mount aaaa-5 cancel nvme0n1p5 umount udevadm trigger'
    has "[$PROBE_SHELL]   y se dice en la pantalla" 'se cortó a medias' "$(< "$FAKE/console")"
    boot absent "$running"
    expect "[$PROBE_SHELL] corte a media copia, y ahora sin el SSD" canceled signed clean
    has "[$PROBE_SHELL]   la sonda no lo vio" 'seen=0' "$EARLY"
    boot "$half" "ok $FSID 1 64 SUSPENDED"
    expect "[$PROBE_SHELL] apagado normal a media copia" canceled signed clean
    boot "$half" "ok $FSID 1 70 CANCELED"
    expect "[$PROBE_SHELL] la copia ya se canceló sin el SSD" cleaned signed clean 'udevadm trigger'
    boot "$half" "gone $FSID 1 64 STARTED"
    expect "[$PROBE_SHELL] corte justo al jubilar el origen" canceled signed clean
    boot "$half" "gone $FSID 1 64 STARTED bad"
    expect "[$PROBE_SHELL] lo mismo, con el superbloque roto: no se toca" failed clean signed
    boot "ok $FSID 0 64 STARTED bad" "$running"
    expect "[$PROBE_SHELL] media copia con el superbloque roto: se cancela, no se escribe en ella" canceled signed signed
    boot "ok $FSID 1 66 FINISHED" "gone $FSID 1 64 STARTED"
    expect "[$PROBE_SHELL] migrado, arranque normal" none clean signed ''
    boot absent "gone $FSID 1 64 STARTED"
    expect "[$PROBE_SHELL] migrado, sin el SSD: el origen no resucita" none clean clean ''
    boot "ok $FSID 1 66 FINISHED" "$running"
    expect "[$PROBE_SHELL] migrado, pero el origen conserva la firma" retired clean signed 'udevadm trigger'
    boot "ok $FSID 1 64 STARTED" "$running"
    expect "[$PROBE_SHELL] copia terminada sin anotar" completed clean signed 'mount bbbb-2 cancel sda2 umount udevadm trigger'
    boot "ok $FSID 1 60 FINISHED" "$running"
    expect "[$PROBE_SHELL] SSD más viejo que el origen: en duda, nada" none signed signed ''
    boot "ok otro 0 64 STARTED" "$quiet"
    expect "[$PROBE_SHELL] media copia de otro sistema: no se toca" none signed signed ''
    boot "$half" "ok otro 1 64 STARTED"
    expect "[$PROBE_SHELL] interna reinstalada con otro UUID: no se toca nada" none signed signed ''
    boot "$half" "$running" ''
    expect "[$PROBE_SHELL] sonda desarmada: solo mira" none signed signed ''
    touch "$FAKE/mount-fails"
    boot "$half" "$running"
    expect "[$PROBE_SHELL] si no se puede montar, no se borra nada" failed signed signed
    rm "$FAKE/mount-fails"
    touch "$FAKE/mount-fails"
    boot "ok $FSID 1 64 STARTED" "$running"
    expect "[$PROBE_SHELL] copia terminada sin anotar, y el SSD no se puede montar: el origen sigue ahí" failed signed signed
    rm "$FAKE/mount-fails"
    touch "$FAKE/cancel-fails"
    boot "$half" "$running"
    expect "[$PROBE_SHELL] si no se puede cancelar, no se borra nada" failed signed signed 'mount aaaa-5 cancel nvme0n1p5 umount udevadm trigger'
    rm "$FAKE/cancel-fails"
done
PROBE_SHELL='sh'

boot absent "$quiet"
has 'sin SSD: espera el límite y sigue' "waited=$PROBE_SECONDS" "$EARLY"
has 'sin SSD: transporte ninguno' 'transport=none' "$EARLY"
has 'sin SSD: avisa en la pantalla' 'esperando al SSD externo' "$(< "$FAKE/console")"
has 'anota el arranque' 'boot_id=un-arranque' "$EARLY"
echo 20 > "$FAKE/plug-at"
boot absent "$quiet"
has 'SSD enchufado tarde: lo ve' 'seen=1' "$EARLY"
has '  y cuenta la espera' 'waited=16' "$EARLY"
has '  y por dónde llegó' 'transport=usb' "$EARLY"
rm "$FAKE/plug-at"
boot "ok - - - -" "$quiet"
has 'SSD puesto: lo ve sin esperar' $'uptime=3.10\nwaited=0' "$EARLY"
if [[ ! -e $FAKE/console ]]; then pass; else fail 'SSD puesto: no dice nada en la pantalla'; fi

# ---------------------------------------------------------------------------
section 'Copias a medias, en el sistema en marcha'
# ---------------------------------------------------------------------------

dd() { echo "dd $*"; }
udevadm() { echo "udevadm $*"; }
machine
device sda2 CONTENT=btrfs SB_FSID=$FSID SB_DEVID=0
equal 'sin copia empezada no se hace nada' '' "$(clear_half_copy)"
STATE_STARTED=bbbb-2
has 'nuestra media copia: se le quita la firma' 'dd if=/dev/zero of=/dev/sda2 bs=1 seek=65600 count=8 conv=notrunc,fsync' "$(clear_half_copy)"
device sda2 SB_DEVID=1
lacks 'una copia completa no se toca' 'dd ' "$(clear_half_copy)"
device sda2 SB_DEVID=0 SB_FSID=otro
lacks 'un btrfs ajeno no se toca' 'dd ' "$(clear_half_copy)"
device sda2 SB_FSID=$FSID SB_MAGIC=........
lacks 'sin firma no hay nada que quitar' 'dd ' "$(clear_half_copy)"
STATE_STARTED=cccc-9
has 'el SSD de la media copia no está: se avisa' 'no está conectado' "$(clear_half_copy 2>&1)"
unset -f dd udevadm

# ---------------------------------------------------------------------------
section 'Lo que el programa no puede contener'
# ---------------------------------------------------------------------------

code=$(grep -vE '^[[:space:]]*#' "$TOOL")
for word in sgdisk gdisk sfdisk cfdisk fdisk parted wipefs mkfs blkdiscard partprobe partx cryptsetup efibootmgr 'btrfstune' '--force' 'curl' 'wget'; do
    if grep -qE "(^|[^[:alnum:]_])$word([^[:alnum:]_]|\$)" <<< "$code"; then fail "el programa no usa $word"; else pass; fi
done
equal 'los únicos dd escriben la firma btrfs (sonda: 2, programa: 1)' 3 "$(grep -cE '(^|[|[:space:]])dd (if|of)=' <<< "$code")"
lacks 'ninguna ruta personal' /Users/ "$(cat "$TOOL" "$HERE/unit.sh" | grep -v 'ninguna ruta personal')"

# ---------------------------------------------------------------------------
section 'shellcheck'
# ---------------------------------------------------------------------------

if command -v "$SHELLCHECK" >/dev/null; then
    lint() {
        # lint LABEL ARGUMENT...
        local label=$1 report
        shift
        if report=$("$SHELLCHECK" "$@" 2>&1); then pass; else fail "$label" "$report"; fi
    }
    lint 'linux/aurora-ssd' "$TOOL"
    lint 'la sonda, como sh' -s sh "$TMP/probe"
    lint 'la sonda, como dash' -s dash "$TMP/probe"
    lint 'el hook de mkinitcpio' "$TMP/hook"
    lint 'el lanzador de juegos' <(game_launcher)
    lint 'tests/unit.sh' -x -P "$HERE" "$HERE/unit.sh"
else
    skip 'shellcheck no está instalado (o indica dónde con SHELLCHECK=)'
fi

printf '%d pasan, %d fallan, %d saltadas\n' "$PASSED" "$FAILED" "$SKIPPED"
((FAILED == 0))
