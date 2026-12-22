#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""End-to-end tests of linux/aurora-ssd in a QEMU virtual machine.

They install the real Aurora Alarm payload (profile arch-minimal) on a virtual
internal disk, go through its first boot, and move its root to a virtual
external disk. See docs/validacion-vm.md.

    scenarios.py --payload DIR --work DIR setup        # golden images, once
    scenarios.py --payload DIR --work DIR T1 T4 ...    # or: all

DIR/payload holds the unpacked payload (boot.img, root.img, esp/) and its
installer-data-*.json. Everything this script creates goes into --work.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import pty
import re
import select
import subprocess
import sys
import time
import traceback

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import disk  # noqa: E402
import machine  # noqa: E402

TOOL = Path(__file__).resolve().parents[2] / 'linux' / 'aurora-ssd'
USER, PASSWORD = 'auroravm', 'AuroraVm2026'
CONFIRM = 'AURORA_SSD_TEST_CONFIRM'
TOOL_FILES = ('/etc/aurora-ssd', '/etc/initcpio/install/aurora-ssd', '/etc/mkinitcpio.conf.d/95-aurora-ssd.conf')


class Failed(Exception):
    pass


class Env:
    def __init__(self, payload, work, port):
        self.payload, self.work, self.port = Path(payload), Path(work), port
        self.key = self.work / 'key'
        self.golden = self.work / 'golden'
        self.logs = self.work / 'logs'
        for d in (self.golden, self.logs, self.work / 'run'):
            d.mkdir(parents=True, exist_ok=True)
        if not self.key.exists():
            subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', 'vm-test', '-f', str(self.key)], check=True)

    def info(self, name):
        return json.loads((self.golden / f'{name}.json').read_text())

    def clone(self, name, scenario):
        """A private copy-on-write copy of a golden disk for one scenario."""
        info = self.info(name)
        target = self.work / 'run' / scenario
        target.mkdir(parents=True, exist_ok=True)
        path = target / f'{name}.raw'
        disk.clone(info['path'], path)
        return {**info, 'path': str(path)}


class Scenario:
    """Records what was run, what it answered and which checks passed."""

    def __init__(self, env, name):
        self.env, self.name = env, name
        self.checks = []
        self.vms = []
        self.log = open(env.logs / f'{name}.log', 'w', encoding='utf-8')

    def note(self, text):
        line = f'[{time.strftime("%H:%M:%S")}] {text}'
        print(f'  {line}', flush=True)
        self.log.write(line + '\n')
        self.log.flush()

    def check(self, label, ok, detail=''):
        ok = bool(ok)
        self.checks.append({'check': label, 'ok': ok, 'detail': str(detail)[:500]})
        self.note(f'{"PASA " if ok else "FALLA"} {label}' + (f' [{str(detail)[:200]}]' if detail and not ok else ''))
        return ok

    def need(self, label, ok, detail=''):
        if not self.check(label, ok, detail):
            raise Failed(label)

    def sh(self, vm, command, *, check=False, timeout=300, **kwargs):
        res = vm.ssh(command, check=False, timeout=timeout, **kwargs)
        self.log.write(f'$ {command}\n{res.stdout}{res.stderr}[exit {res.returncode}]\n')
        self.log.flush()
        if check and res.returncode != 0:
            raise Failed(f'{command} -> {res.returncode}: {res.stderr[-400:]}')
        return res

    def vm(self, internal, **kwargs):
        vm = machine.VM(self.env.work / 'run' / self.name, internal, key=self.env.key, port=self.env.port, **kwargs)
        self.vms.append(vm)
        return vm

    def done(self, error=None):
        for vm in self.vms:
            vm.close()
        ok = error is None and bool(self.checks) and all(c['ok'] for c in self.checks)
        result = {'scenario': self.name, 'ok': ok, 'error': error, 'checks': self.checks}
        (self.env.logs / f'{self.name}.json').write_text(json.dumps(result, indent=1, ensure_ascii=False))
        self.log.close()
        if ok:
            for image in (self.env.work / 'run' / self.name).glob('*.raw*'):
                image.unlink()
        return ok


# ---- shared steps ----

def install_tool(vm):
    vm.put(TOOL, '/usr/local/bin/aurora-ssd', '0755')


def root_source(vm):
    return vm.out('findmnt -nvo SOURCE /')


def node_of(vm, partuuid):
    return vm.out(f'readlink -f /dev/disk/by-partuuid/{partuuid}')


def part(info, index):
    return next(p for p in info['parts'] if p['index'] == index)


def host_hashes(internal, external):
    """From the host, with the VM off: what must never change."""
    out = {f'internal {k}': v for k, v in disk.gpt_hashes(internal['path'], internal['sector']).items()}
    out |= {f'internal {k}': v for k, v in disk.part_hashes(internal['path'], internal['sector'], (1, 2, 6)).items()}
    out |= {f'external {k}': v for k, v in disk.gpt_hashes(external['path'], external['sector']).items()}
    others = [p['index'] for p in external['parts'] if p['index'] != 2]
    out |= {f'external {k}': v for k, v in disk.part_hashes(external['path'], external['sector'], others).items()}
    # Not only the partitions: every byte of the disk before and after the target.
    start = part(external, 2)['start'] * external['sector']
    end = start + part(external, 2)['count'] * external['sector']
    out['external todo antes de p2'] = disk.sha_range(external['path'], 0, start)
    out['external todo después de p2'] = disk.sha_range(external['path'], end, os.path.getsize(external['path']) - end)
    return out


def compare_hashes(s, before, after):
    for key in before:
        s.check(f'sha256 idéntico: {key}', before[key] == after[key], f'{before[key][:16]} / {after[key][:16]}')
        s.log.write(f'    {key}: {before[key]} -> {after[key]}\n')


# Every file the tool could change. A refusal is logged; a dry run is not even that.
SNAPSHOT = r'''
find /etc /usr/local /var/lib/aurora-ssd /boot -xdev \( -type f -o -type l \) -printf '%p %s %T@ %C@\n' 2>/dev/null
find /boot/efi -type f -printf '%p %s %T@\n'
sha256sum /run/aurora-ssd/early 2>&1; systemctl list-units --all --plain --no-legend 'aurora-ssd*'
btrfs replace status -1 /; findmnt -no SOURCE,OPTIONS /'''
STRICT_SNAPSHOT = SNAPSHOT + '; ls -la --time-style=full-iso /var/log/aurora-ssd.log /run/aurora-ssd 2>&1 || true'


def difference(before, after):
    return ' | '.join(sorted(set(before.splitlines()) ^ set(after.splitlines())))


def prepare_and_reboot(s, vm, target_partuuid):
    install_tool(vm)
    node = node_of(vm, target_partuuid)
    res = s.sh(vm, f'aurora-ssd prepare --target {node}')
    s.need('prepare termina bien', res.returncode == 0, res.stderr)
    s.sh(vm, 'cat /etc/mkinitcpio.conf.d/95-aurora-ssd.conf /etc/aurora-ssd/target.conf /var/lib/aurora-ssd/state')
    res = s.sh(vm, f'{CONFIRM}="BORRAR {node.rsplit("/", 1)[1]}" aurora-ssd migrate')
    s.check('migrate se niega sin haber reiniciado', res.returncode != 0 and 'todavía no has reiniciado' in res.stderr,
            res.stderr)
    vm.reboot()
    early = s.sh(vm, 'cat /run/aurora-ssd/early; journalctl -b -u aurora-ssd-early --no-pager -o cat').stdout
    s.need('la sonda del initramfs vio el disco', 'seen=1' in early and target_partuuid in early, early)
    return early


def verify_migrated(s, vm, target_partuuid, internal):
    node = node_of(vm, target_partuuid)
    name = node.rsplit('/', 1)[1]
    s.check('la raíz está en la partición destino', root_source(vm) == node, root_source(vm))
    members = vm.out(f'ls /sys/fs/btrfs/{internal["root_uuid"]}/devices')
    s.check('el btrfs solo usa el destino', members == name, members)
    s.check('root=UUID= no ha cambiado', f'root=UUID={internal["root_uuid"]}' in vm.out('cat /proc/cmdline'))
    stats = vm.ssh('btrfs device stats --check /', check=False)
    s.check('btrfs device stats sin errores', stats.returncode == 0, stats.stdout)
    fs_size = int(vm.out('findmnt -nbo SIZE /'))
    part_size = int(vm.out(f'lsblk -dnbo SIZE {node}'))
    s.check('el sistema de archivos ocupa toda la partición', part_size - fs_size < 1024 * 1024, f'{fs_size}/{part_size}')
    failed = vm.out('systemctl --failed --no-legend --plain')
    s.check('ninguna unidad fallida', not failed, failed)


def manifest(s, vm, megabytes):
    """Random files with their checksums: the data that has to survive."""
    s.sh(vm, f'mkdir -p /home/datos && cd /home/datos && for i in $(seq 1 {max(1, megabytes // 256)}); do '
             'head -c 256M /dev/urandom > blob$i; done && cp -a /usr/share/doc . 2>/dev/null; '
             'find . -type f ! -name SHA -print0 | xargs -0 sha256sum > /root/SHA; sync; wc -l < /root/SHA', timeout=900)


def verify_manifest(s, vm):
    res = s.sh(vm, 'cd /home/datos && sha256sum --quiet -c /root/SHA && echo TODO-IGUAL', timeout=900)
    s.check('los datos de la raíz siguen idénticos (sha256)', 'TODO-IGUAL' in res.stdout, res.stderr[-300:])


# ---- golden images ----

def setup_internal(env):
    s = Scenario(env, 'setup-internal')
    pub = (env.work / 'key.pub').read_text().strip()
    info = disk.build_internal(env.payload, env.golden / 'internal.raw', authorized_key=pub)
    vm = s.vm(info)
    vm.start()
    s.note('primer arranque: asistente de Aurora en la consola')
    vm.wait_row(4)
    vm.screenshot('asistente')
    for row, text in ((4, USER), (5, ''), (6, PASSWORD), (7, PASSWORD)):
        vm.wait_row(row)
        vm.type(text + '\n')
    # The wizard clears the screen when it ends: the login prompt is on row 3.
    end = time.monotonic() + 240
    while time.monotonic() < end:
        rows = vm.ink_rows()
        if len(rows) > 7 and rows[3] and not any(rows[4:8]):
            break
        time.sleep(1)
    time.sleep(3)
    # sshd is off in the image; turn it on from the console, as its user would.
    vm.type(f'{USER}\n')
    time.sleep(2)
    vm.type(f'{PASSWORD}\n')
    time.sleep(3)
    vm.type('sudo -i\n')
    time.sleep(2)
    vm.type(f'{PASSWORD}\n')
    time.sleep(2)
    vm.type(f'install -d -m 700 /root/.ssh; cp ~{USER}/.ssh/authorized_keys /root/.ssh/; '
            'systemctl enable --now sshd; clear\n')
    vm.wait_ssh()
    s.sh(vm, 'cat /etc/os-release; uname -a; pacman -Q linux-aurora aurora-boot mkinitcpio btrfs-progs systemd util-linux limine')
    # First boot rebuilds the initramfs when it thinks it is older than the new
    # UUIDs. Without an RTC the guest is in the past and skips it: do it here.
    res = s.sh(vm, 'mkinitcpio -P && aurora-limine-check')
    s.need('mkinitcpio -P de serie termina bien', res.returncode == 0, res.stderr)
    vm.reboot()
    s.need('arranca con su propio UUID', f'root=UUID={info["root_uuid"]}' in vm.out('cat /proc/cmdline'))
    s.sh(vm, 'cat /boot/omarchy/encrypt.state /etc/aurora/image-layout; systemd-analyze; lsblk -o NAME,FSTYPE,SIZE,MOUNTPOINTS')
    vm.poweroff()
    (env.golden / 'internal.json').write_text(json.dumps(info, indent=1))
    return s.done()


def setup_external(env):
    """Format the external disks inside the VM and put files on them."""
    s = Scenario(env, 'setup-external')
    main = disk.build_external(env.golden / 'external.raw', p2=14 * disk.GIB, p3=1 * disk.GIB)
    odd = disk.build_external(env.golden / 'odd.raw', p1=2 * disk.GIB, p2=13 * disk.GIB, p3=64 * disk.MIB)
    vm = s.vm(env.clone('internal', s.name), network=True, disks=[
        {'path': main['path'], 'bus': 'nvme'}, {'path': odd['path'], 'bus': 'nvme'}])
    vm.start()
    vm.wait_ssh()
    s.sh(vm, 'until curl -sfI -m 5 http://mirror.archlinuxarm.org >/dev/null; do sleep 2; done', timeout=120)
    s.sh(vm, 'pacman -Sy --noconfirm --needed exfatprogs ntfsprogs dosfstools', check=True, timeout=600)
    n = {i: node_of(vm, part(main, i)['uuid']) for i in (1, 2, 3)}
    o = {i: node_of(vm, part(odd, i)['uuid']) for i in (1, 2, 3)}
    s.sh(vm, f'mkfs.vfat -F 32 -n EXTRAS {n[1]} && mkfs.ntfs -Q -L VIEJO {n[2]} && mkfs.exfat -L DATOS {n[3]}', check=True)
    s.sh(vm, f'mkdir -p /mnt/a && for d in {n[1]} {n[3]}; do mount $d /mnt/a && head -c 90M /dev/urandom > /mnt/a/foto.bin '
             "&& echo 'no me borres' > /mnt/a/leeme.txt && sha256sum /mnt/a/* ; umount /mnt/a; done", check=True)
    s.sh(vm, f'mount -t ntfs3 {n[2]} /mnt/a && head -c 300M /dev/urandom > /mnt/a/antiguo.bin; umount /mnt/a', check=True)
    s.sh(vm, f'mkfs.ext4 -q -L PEQUENA {o[1]}; head -c 8M /dev/urandom | dd of={o[2]} bs=1M seek=5000 conv=notrunc status=none; '
             f'mkswap {o[3]}; blkid -p {n[1]} {n[2]} {n[3]} {o[1]} {o[2]} {o[3]}; sync', check=True)
    vm.poweroff()
    s.check('discos externos formateados en la VM', True)
    (env.golden / 'external.json').write_text(json.dumps(main, indent=1))
    (env.golden / 'odd.json').write_text(json.dumps(odd, indent=1))
    return s.done()


def setup(env):
    return setup_internal(env) and setup_external(env)


# ---- scenarios ----

def t1(env, bus='usb-storage', golden='external', contents='ntfs'):
    """Happy path over one bus: prepare, reboot, migrate, two reboots."""
    s = Scenario(env, f'T1-{bus}' + ('' if golden == 'external' else f'-{golden}'))
    if golden == 'vacio' and not (env.golden / 'vacio.json').exists():
        info = disk.build_unformatted(env.golden / 'vacio.raw')
        (env.golden / 'vacio.json').write_text(json.dumps(info, indent=1))
    internal, external = env.clone('internal', s.name), env.clone(golden, s.name)
    before = host_hashes(internal, external)
    target = part(external, 2)['uuid']
    vm = s.vm(internal, disks=[{'path': external['path'], 'bus': bus}])
    vm.start()
    vm.wait_ssh()
    s.sh(vm, 'uname -r; getconf PAGESIZE; btrfs inspect-internal dump-super $(findmnt -nvo SOURCE /) | grep -E "^(sectorsize|nodesize|num_devices)"; '
             'lsblk -o NAME,TYPE,TRAN,LOG-SEC,PHY-SEC,SIZE,FSTYPE,PARTLABEL')
    manifest(s, vm, 512)
    early = prepare_and_reboot(s, vm, target)
    menu = s.sh(vm, 'aurora-ssd prepare < /dev/null').stderr
    s.check(f'el menú ofrece solo la partición destino, y la ve como «{contents}»',
            re.search(rf'1\) \S+ +14,0 GiB +{contents}', menu) and ' 2) ' not in menu, menu)
    s.check('la sonda anota el transporte', f'transport={"nvme" if bus == "nvme" else "usb"}' in early, early)
    node = node_of(vm, target)
    s.sh(vm, 'aurora-ssd status')
    res = s.sh(vm, f'{CONFIRM}="borrar {node.rsplit("/", 1)[1]}" aurora-ssd migrate')
    s.check('una confirmación inexacta no migra', res.returncode != 0 and root_source(vm) != node, res.stderr)
    started = time.monotonic()
    res = s.sh(vm, f'{CONFIRM}="BORRAR {node.rsplit("/", 1)[1]}" aurora-ssd migrate', timeout=900)
    s.note(f'migrate tardó {time.monotonic() - started:.0f} s')
    s.check('avisa de los restos de datos si los hay', ('conserva restos' in res.stderr) == (golden == 'vacio'), res.stderr)
    s.need('migrate termina bien', res.returncode == 0, res.stderr)
    verify_migrated(s, vm, target, internal)
    old = internal['root_partuuid']
    s.sh(vm, f'blkid -p /dev/disk/by-partuuid/{old}; cat /var/log/aurora-ssd.log')
    for turn in (1, 2):
        vm.reboot()
        s.note(f'reinicio {turn} tras migrar')
        verify_migrated(s, vm, target, internal)
        verify_manifest(s, vm)
    res = s.sh(vm, 'aurora-ssd status')
    s.check('status: migrado y todo en orden', 'la raíz está en el SSD' in res.stdout and 'todo en orden' in res.stdout, res.stdout)
    s.sh(vm, 'journalctl -b --no-pager -o short-monotonic | grep -iE "aurora-ssd|aurora-root|BTRFS|sysroot" | head -40')
    res = s.sh(vm, 'aurora-ssd unprepare')
    s.check('unprepare está prohibido tras migrar', res.returncode != 0 and 'ya está en el SSD' in res.stderr, res.stderr)
    res = s.sh(vm, 'aurora-ssd migrate')
    s.check('migrate otra vez no hace nada', res.returncode == 0 and 'No hay nada que migrar' in res.stdout, res.stdout)
    s.sh(vm, 'mkinitcpio -P && aurora-limine-check')
    vm.poweroff()
    compare_hashes(s, before, host_hashes(internal, external))
    return s.done()


def refuse(s, vm, label, command, expected):
    """The command must fail, say why and leave every file as it was."""
    before = vm.out(SNAPSHOT)
    res = s.sh(vm, command)
    changes = difference(before, vm.out(SNAPSHOT))
    s.check(f'rechaza: {label}', res.returncode not in (0, 2, 124, 255) and expected in res.stderr, res.stderr)
    s.check(f'  y no cambia nada: {label}', not changes, changes)


def t2(env):
    """Refusals, before and after preparing."""
    s = Scenario(env, 'T2')
    internal, external, odd = (env.clone(n, s.name) for n in ('internal', 'external', 'odd'))
    images = [external['path'], odd['path']]
    disk.poke(odd['path'], part(odd, 2)['start'] * odd['sector'], os.urandom(disk.MIB))
    before = [disk.sha_range(p, 0, os.path.getsize(p)) for p in images]
    vm = s.vm(internal, disks=[{'path': external['path'], 'bus': 'usb-storage'}, {'path': odd['path'], 'bus': 'usb-storage'}])
    vm.start()
    vm.wait_ssh()
    install_tool(vm)
    n = {i: node_of(vm, part(external, i)['uuid']) for i in (1, 2, 3)}
    o = {i: node_of(vm, part(odd, i)['uuid']) for i in (1, 2, 3)}
    whole = '/dev/' + vm.out(f'lsblk -dno PKNAME {n[2]}')
    boot = vm.out('findmnt -nvo SOURCE /boot')
    esp = vm.out('findmnt -nvo SOURCE /boot/efi')
    mac = vm.out(f'readlink -f /dev/disk/by-partuuid/{part(internal, 2)["uuid"]}')
    prepare = 'aurora-ssd prepare --target '
    refuse(s, vm, 'destino vfat', prepare + n[1], 'contiene vfat')
    refuse(s, vm, 'destino exfat', prepare + n[3], 'contiene exfat')
    refuse(s, vm, 'destino swap', prepare + o[3], 'intercambio')
    refuse(s, vm, 'datos sin firma desde el primer byte (como un volumen cifrado)', prepare + o[2], 'datos sin firma')
    refuse(s, vm, 'destino pequeño', prepare + o[1], 'es pequeña')
    refuse(s, vm, 'disco entero', prepare + whole, 'no es una partición')
    refuse(s, vm, '/boot como destino', prepare + boot, 'disco del que arranca')
    refuse(s, vm, 'partición EFI interna', prepare + esp, 'disco del que arranca')
    refuse(s, vm, 'contenedor de macOS interno', prepare + mac, 'disco del que arranca')
    refuse(s, vm, 'la propia raíz', prepare + root_source(vm), 'disco del que arranca')
    refuse(s, vm, 'dispositivo inexistente', prepare + '/dev/nada', 'no es un dispositivo de bloques')
    s.sh(vm, f'mkdir -p /mnt/x && mount -o ro -t ntfs3 {n[2]} /mnt/x', check=True)
    refuse(s, vm, 'destino montado', prepare + n[2], 'está en uso')
    s.sh(vm, 'umount /mnt/x', check=True)
    refuse(s, vm, 'migrate sin prepare', f'{CONFIRM}="BORRAR {n[2][5:]}" aurora-ssd migrate', 'primero hay que preparar')
    res = s.sh(vm, 'aurora-ssd prepare < /dev/null')
    s.check('sin --target y sin terminal, lista y no elige', res.returncode == 1 and '--target' in res.stderr, res.stderr)

    # The unit tests, with this system's bash and tools.
    for name in ('linux/aurora-ssd', 'tests/unit.sh'):
        vm.put(TOOL.parents[1] / name, f'/root/repo/{name}', '0755')
    res = s.sh(vm, 'bash /root/repo/tests/unit.sh', timeout=600)
    s.check('las pruebas unitarias pasan también en Arch Linux ARM', res.returncode == 0, res.stdout[-400:])
    res = s.sh(vm, "bash -c 'source /usr/local/bin/aurora-ssd; SYSFS=/run/tb; d=$SYSFS/bus/thunderbolt/devices/0-1; mkdir -p $d; "
                   "echo 1 > $d/authorized; echo 01234567-89ab-cdef-0123-456789abcdef > $d/unique_id; "
                   "thunderbolt_rules > /run/71-aurora-ssd-thunderbolt.rules'; "
                   "cat /run/71-aurora-ssd-thunderbolt.rules; udevadm verify --no-style /run/71-aurora-ssd-thunderbolt.rules")
    s.check('la regla udev de Thunderbolt es válida (udevadm verify)', res.returncode == 0 and '01234567' in res.stdout, res.stderr)

    # Pretend each precondition is missing, with mounts that vanish on reboot.
    s.sh(vm, 'mkdir -p /run/x && echo phase=active > /run/x/state && mount --bind /run/x/state /boot/omarchy/encrypt.state', check=True)
    refuse(s, vm, 'instalación cifrada (encrypt.state)', prepare + n[2], 'phase=declined')
    s.sh(vm, 'umount /boot/omarchy/encrypt.state', check=True)
    s.sh(vm, "sed 's/root=UUID=[^ ]*/root=LABEL=AURORA_ROOT/' /proc/cmdline > /run/x/cmdline && mount --bind /run/x/cmdline /proc/cmdline", check=True)
    refuse(s, vm, 'root= que no es el UUID', prepare + n[2], 'se esperaba «root=UUID=')
    s.sh(vm, 'umount /proc/cmdline', check=True)

    # Now a valid target, and then every way in which this boot may not prove anything.
    res = s.sh(vm, prepare + n[2])
    s.need('prepare acepta el destino ntfs', res.returncode == 0, res.stderr)
    migrate = f'{CONFIRM}="BORRAR {n[2][5:]}" aurora-ssd migrate'
    refuse(s, vm, 'migrate sin sonda (sin reiniciar)', migrate, 'todavía no has reiniciado')
    vm.reboot()
    n = {i: node_of(vm, part(external, i)['uuid']) for i in (1, 2, 3)}
    migrate = f'{CONFIRM}="BORRAR {n[2][5:]}" aurora-ssd migrate'
    s.sh(vm, 'cp /run/aurora-ssd/early /run/early.ok; cat /run/early.ok')
    for label, edit, expected in (
            ('la sonda no vio el disco', 's/^seen=1/seen=0/', 'no apareció durante el arranque'),
            ('transporte distinto (sonda editada)', 's/^transport=.*/transport=nvme/', 'cambiaría de sitio'),
            ('sonda de otro arranque', 's/^boot_id=.*/boot_id=0/', 'no pasó por la sonda'),
            ('sonda de otra partición', 's/^partuuid=.*/partuuid=0-0/', 'buscaba otra partición')):
        s.sh(vm, f"sed '{edit}' /run/early.ok > /run/aurora-ssd/early")
        refuse(s, vm, label, migrate, expected)
    s.sh(vm, 'rm /run/aurora-ssd/early')
    refuse(s, vm, 'migrate sin sonda (sin archivo)', migrate, 'no pasó por la sonda')
    s.sh(vm, 'cp /run/early.ok /run/aurora-ssd/early')
    refuse(s, vm, 'confirmación equivocada', f'{CONFIRM}="BORRAR sdz9" aurora-ssd migrate', 'confirmación no coincide')
    refuse(s, vm, 'sin terminal ni variable', 'aurora-ssd migrate < /dev/null', 'hace falta una terminal')
    s.check('la raíz sigue en el disco interno', vm.out('lsblk -dno PARTUUID $(findmnt -nvo SOURCE /)') == internal['root_partuuid'])
    vm.poweroff()

    # What a USB4 enclosure does when it is authorized late: the disk leaves USB and comes back over PCIe.
    both = s.vm(internal, name='cambio', disks=[{'path': external['path'], 'bus': 'usb-storage'}],
                hotplug=[{'path': external['path'], 'bus': 'nvme'}])
    both.start()
    both.wait_ssh()
    s.check('arranca con el disco por USB', 'transport=usb' in s.sh(both, 'cat /run/aurora-ssd/early').stdout)
    link = f'/dev/disk/by-partuuid/{part(external, 2)["uuid"]}'
    both.unplug('usbdisk0')
    s.sh(both, f'until [ ! -e {link} ]; do sleep 0.2; done', check=True, timeout=60)
    refuse(s, both, 'el disco se ha ido', 'aurora-ssd migrate', 'no encuentro la partición elegida')
    both.plug()
    s.sh(both, f'until [ -e {link} ]; do sleep 0.2; done; udevadm settle; readlink -f {link}', check=True, timeout=60)
    n3 = node_of(both, part(external, 2)['uuid'])
    s.check('el mismo disco vuelve como NVMe', n3.startswith('/dev/nvme'), n3)
    refuse(s, both, 'transporte distinto (USB al arrancar, PCIe ahora)', f'{CONFIRM}="BORRAR {n3[5:]}" aurora-ssd migrate',
           'llegó por USB y ahora está por NVMe (PCIe)')
    both.poweroff()
    # The missing EFI partition handoff is left to tests/unit.sh: without it this
    # guest's kernel hangs before it reaches the initramfs.
    after = [disk.sha_range(p, 0, os.path.getsize(p)) for p in images]
    s.check('los dos discos externos, idénticos byte a byte (sha256 desde el host)', before == after)
    return s.done()


def dry(s, vm, label, command, expected):
    """A dry run must say what it would do and change nothing, the log included."""
    first = vm.out(STRICT_SNAPSHOT)
    res = s.sh(vm, command)
    s.check(f'{label}: termina bien y dice lo que haría', res.returncode == 0 and expected in res.stdout, res.stderr or res.stdout[-300:])
    changes = difference(first, vm.out(STRICT_SNAPSHOT))
    s.check(f'{label}: no cambia nada', not changes, changes)


def t3(env):
    """--dry-run changes nothing."""
    s = Scenario(env, 'T3')
    internal, external = env.clone('internal', s.name), env.clone('external', s.name)
    size = os.path.getsize(external['path'])
    before = disk.sha_range(external['path'], 0, size)
    vm = s.vm(internal, disks=[{'path': external['path'], 'bus': 'usb-storage'}])
    vm.start()
    vm.wait_ssh()
    install_tool(vm)
    node = node_of(vm, part(external, 2)['uuid'])
    dry(s, vm, 'prepare --dry-run', f'aurora-ssd --dry-run prepare --target {node}', '[simulación] mkinitcpio -P')
    s.check('no queda ningún archivo', s.sh(vm, 'ls -d ' + ' '.join(TOOL_FILES) + ' /var/log/aurora-ssd.log').returncode != 0)
    dry(s, vm, 'gaming --dry-run', 'aurora-ssd gaming --session --dry-run || true', '[simulación] pacman -Sy')
    prepare_and_reboot(s, vm, part(external, 2)['uuid'])
    node = node_of(vm, part(external, 2)['uuid'])
    dry(s, vm, 'migrate --dry-run', 'aurora-ssd migrate --dry-run', f'[simulación] btrfs replace start -B -K -f 1 {node} /')
    s.check('la raíz sigue en el disco interno', root_source(vm) != node)
    dry(s, vm, 'unprepare --dry-run', 'aurora-ssd unprepare --dry-run', '[simulación] rm')
    vm.poweroff()
    s.check('disco externo idéntico byte a byte (sha256 desde el host)', before == disk.sha_range(external['path'], 0, size))
    return s.done()


def wait_percent(s, vm, percent, timeout=300):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        out = vm.ssh('btrfs replace status -1 /', check=False, timeout=20).stdout
        match = re.search(r'([0-9.]+)% done', out)
        if match and float(match.group(1)) >= percent:
            return float(match.group(1))
        if 'finished' in out:
            return None
        time.sleep(0.5)
    return None


EARLY = ('cat /run/aurora-ssd/early; journalctl -b --no-pager -o short-monotonic | '
         'grep -iE "aurora-ssd|BTRFS|sysroot.mount|dev_replace|temporary|bdev.c" | head -60')


def start_copy(s, vm, node, percent):
    """Run migrate in the background until the copy is that far."""
    s.sh(vm, f'{CONFIRM}="BORRAR {node[5:]}" setsid aurora-ssd migrate > /root/migrate.out 2>&1 < /dev/null & sleep 2')
    at = wait_percent(s, vm, percent)
    s.need('la copia está a medias', at is not None and at < 90, at)
    return at


def on_internal(s, vm, internal, recovered):
    """After a cut: the root is back on the internal disk, whole and alone."""
    early = s.sh(vm, EARLY).stdout
    s.check(f'la sonda lo resuelve (recovered={recovered})', f'recovered={recovered}\n' in early, early[:300])
    root = root_source(vm)
    s.check('Linux arranca con la raíz interna', vm.out(f'lsblk -dno PARTUUID {root}') == internal['root_partuuid'], root)
    s.check('/dev/disk/by-uuid apunta a la raíz interna',
            vm.out(f'readlink -f /dev/disk/by-uuid/{internal["root_uuid"]}') == root)
    members = vm.out(f'ls /sys/fs/btrfs/{internal["root_uuid"]}/devices')
    s.check('el btrfs solo usa el disco interno', members == root[5:], members)
    status = s.sh(vm, 'btrfs replace status -1 /').stdout
    s.check('no queda ninguna copia pendiente', 'canceled on' in status, status)
    verify_manifest(s, vm)


def finish(s, vm, target, internal):
    """`aurora-ssd` alone, confirmed again, has to take it to the end."""
    node = node_of(vm, target)
    res = s.sh(vm, f'{CONFIRM}="BORRAR {node[5:]}" aurora-ssd', timeout=900)
    s.need('aurora-ssd termina la migración', res.returncode == 0 and 'Hecho' in res.stdout, res.stderr)
    verify_migrated(s, vm, target, internal)
    verify_manifest(s, vm)
    vm.reboot()
    s.note('reinicio tras terminar')
    verify_migrated(s, vm, target, internal)
    verify_manifest(s, vm)
    res = s.sh(vm, 'btrfs scrub start -B /; tail -40 /var/log/aurora-ssd.log', timeout=900)
    s.check('btrfs scrub sin errores', 'no errors found' in res.stdout, res.stdout[-400:])


def t4(env):
    """Power cuts in the middle of the copy."""
    s = Scenario(env, 'T4')
    internal, external = env.clone('internal', s.name), env.clone('external', s.name)
    before = host_hashes(internal, external)
    target = part(external, 2)['uuid']
    slow = {'path': external['path'], 'bus': 'usb-storage', 'bps': 120 * disk.MIB}
    vm = s.vm(internal, disks=[slow])
    vm.start()
    vm.wait_ssh()
    manifest(s, vm, 1800)
    untouched = os.stat(external['path']).st_mtime_ns
    install_tool(vm)
    dry(s, vm, 'prepare --dry-run', f'aurora-ssd --dry-run prepare --target {node_of(vm, target)}', '[simulación] mkinitcpio -P')
    prepare_and_reboot(s, vm, target)
    dry(s, vm, 'migrate --dry-run', 'aurora-ssd migrate --dry-run', '[simulación] btrfs replace start -B -K -f 1 ')
    dry(s, vm, 'unprepare --dry-run', 'aurora-ssd unprepare --dry-run', '[simulación] rm')
    s.check('hasta aquí el disco externo no ha recibido ninguna escritura', untouched == os.stat(external['path']).st_mtime_ns)
    at = start_copy(s, vm, node_of(vm, target), 35)
    vm.ssh('dd if=/dev/urandom of=/home/datos/durante bs=1M count=64 status=none; sync; '
           'cd /home/datos && sha256sum ./durante >> /root/SHA; sync', check=False)
    vm.power_cut()
    s.note(f'corte 1 (SIGKILL a QEMU) con la copia al {at} %; se arranca sin el SSD')

    alone = s.vm(internal, name='sin-disco', hotplug=[{'path': external['path'], 'sector': 512}])
    alone.start()
    alone.wait_ssh()
    on_internal(s, alone, internal, 'canceled')
    s.check('la sonda esperó 45 s al disco antes de seguir', 'seen=0' in alone.out('cat /run/aurora-ssd/early'))
    res = s.sh(alone, 'aurora-ssd status')
    s.check('status cuenta que la copia se cortó', 'se cortó a medias' in res.stdout, res.stdout)
    refuse(s, alone, 'migrate sin el SSD', 'aurora-ssd migrate', 'no encuentro la partición elegida')
    alone.plug()
    s.sh(alone, f'until [ -e /dev/disk/by-partuuid/{target} ]; do sleep 0.2; done; udevadm settle; blkid -p /dev/disk/by-partuuid/{target}')
    refuse(s, alone, 'migrate con el SSD enchufado en marcha', 'aurora-ssd migrate', 'no apareció durante el arranque')
    verify_manifest(s, alone)
    alone.poweroff()

    vm = s.vm(internal, name='segundo', disks=[slow])
    vm.start()
    vm.wait_ssh()
    s.note('arranque con el SSD, que todavía tiene la copia a medias')
    on_internal(s, vm, internal, 'cleaned')
    at = start_copy(s, vm, node_of(vm, target), 55)
    vm.power_cut()
    s.note(f'corte 2 con la copia al {at} %; el SSD se enchufa tarde')

    late = s.vm(internal, name='tarde', hotplug=[{'path': external['path'], 'sector': 512}])
    late.start()
    time.sleep(24)
    s.check('sin el disco, el arranque espera', late.ssh('true', check=False, timeout=10).returncode != 0)
    late.screenshot('esperando')
    late.plug()
    late.wait_ssh()
    on_internal(s, late, internal, 'canceled')
    finish(s, late, target, internal)
    late.poweroff()
    compare_hashes(s, before, host_hashes(internal, external))
    return s.done()


def t4b(env):
    """The moments a power cut cannot be aimed at, built by hand on the images."""
    s = Scenario(env, 'T4b')
    target = part(env.info('external'), 2)['uuid']
    internal, external = env.clone('internal', s.name), env.clone('external', s.name)
    vm = s.vm(internal, disks=[{'path': external['path'], 'bus': 'usb-storage', 'bps': 60 * disk.MIB}])
    vm.start()
    vm.wait_ssh()
    manifest(s, vm, 256)
    prepare_and_reboot(s, vm, target)
    at = start_copy(s, vm, node_of(vm, target), 20)
    vm.power_cut()
    s.note(f'corte con la copia al {at} %: de aquí salen todos los casos')
    cut = {name: Path(info['path']).rename(info['path'] + '.corte') for name, info in (('internal', internal), ('external', external))}

    def images():
        internal, external = env.info('internal'), env.info('external')
        for info, name in ((internal, 'internal'), (external, 'external')):
            info['path'] = str(cut[name]).removesuffix('.corte')
            disk.clone(cut[name], info['path'])
        return internal, external

    def boot(internal, external, name):
        vm = s.vm(internal, name=name, disks=[{'path': external['path'], 'bus': 'usb-storage'}])
        vm.start()
        vm.wait_ssh()
        return vm

    s.note('A: corte a media copia, con el SSD conectado desde el principio')
    internal, external = images()
    before = host_hashes(internal, external)
    vm = boot(internal, external, 'a')
    on_internal(s, vm, internal, 'canceled')
    finish(s, vm, target, internal)
    vm.poweroff()
    compare_hashes(s, before, host_hashes(internal, external))

    s.note('B: corte cuando el kernel ya ha quitado la firma al origen, antes del último commit')
    internal, external = images()
    for at in disk.btrfs_magics(internal['root_size']):
        old = disk.poke(internal['path'], internal['root_offset'] + at, bytes(8))
        s.need('  la firma del origen estaba ahí', old == b'_BHRfS_M', old)
    vm = boot(internal, external, 'b')
    on_internal(s, vm, internal, 'canceled')
    finish(s, vm, target, internal)
    vm.poweroff()

    s.note('C: el destino ya es la raíz, pero ninguna de las dos mitades sabe que la copia acabó')
    internal, external = images()
    p2 = part(external, 2)
    disk.copy_range(internal['path'], internal['root_offset'], external['path'], p2['start'] * external['sector'],
                    internal['root_size'])
    vm = boot(internal, external, 'c')
    early = s.sh(vm, EARLY).stdout
    s.check('la sonda da la copia por buena (recovered=completed)', 'recovered=completed\n' in early, early[:300])
    s.check('Linux arranca desde el SSD', root_source(vm) == node_of(vm, target), root_source(vm))
    s.check('la partición interna ya no tiene firma',
            s.sh(vm, f'blkid -p -o value -s TYPE /dev/disk/by-partuuid/{internal["root_partuuid"]}').stdout.strip() == '')
    finish(s, vm, target, internal)
    vm.poweroff()

    s.note('D: la copia acabó, y el disco interno perdió la orden de borrar su firma')
    internal, external = images()
    vm = boot(internal, external, 'd')
    node = node_of(vm, target)
    s.sh(vm, "sed -i 's/^stage=.*/stage=replacing/' /var/lib/aurora-ssd/state; cat /var/lib/aurora-ssd/state", check=True)
    s.sh(vm, f'btrfs replace start -B -K -f 1 {node} / && btrfs replace status -1 / && sync', check=True, timeout=900)
    vm.power_cut()
    for at in disk.btrfs_magics(internal['root_size']):
        old = disk.poke(internal['path'], internal['root_offset'] + at, b'_BHRfS_M')
        s.need('  la firma del origen no estaba', old == bytes(8), old)
    vm = boot(internal, external, 'd2')
    early = s.sh(vm, EARLY).stdout
    s.check('la sonda jubila el origen (recovered=retired)', 'recovered=retired\n' in early, early[:300])
    s.check('Linux arranca desde el SSD', root_source(vm) == node_of(vm, target), root_source(vm))
    finish(s, vm, target, internal)
    early = s.sh(vm, 'cat /run/aurora-ssd/early /etc/aurora-ssd/early-probe | grep -E "^(recovered|source_partuuid)="').stdout
    s.check('terminada la migración, la sonda ya no toca nada', "source_partuuid=''" in early and 'recovered=none' in early, early)
    vm.poweroff()
    return s.done()


def t5(env):
    """After migrating: start without the external disk."""
    s = Scenario(env, 'T5')
    internal, external = env.clone('internal', s.name), env.clone('external', s.name)
    target = part(external, 2)['uuid']
    ext = {'path': external['path'], 'bus': 'usb-storage'}
    vm = s.vm(internal, disks=[ext])
    vm.start()
    vm.wait_ssh()
    prepare_and_reboot(s, vm, target)
    node = node_of(vm, target)
    res = s.sh(vm, f'{CONFIRM}="BORRAR {node[5:]}" aurora-ssd migrate', timeout=900)
    s.need('migrate termina bien', res.returncode == 0, res.stderr)
    vm.poweroff()

    alone = s.vm(internal, name='sin-disco', hotplug=[{'path': external['path'], 'sector': 512}])
    alone.start()
    for seconds in (25, 70, 150):
        while alone.running() and time.monotonic() - alone.started < seconds:
            time.sleep(1)
        s.note(f'a los {seconds} s: pantalla en {alone.screenshot(f"sin-disco-{seconds}s").name}, '
               f'QEMU {"en marcha" if alone.running() else "parado"}')
    s.check('sin el SSD no arranca (se queda esperando, no se reinicia solo)',
            alone.running() and alone.ssh('true', check=False, timeout=10).returncode != 0)
    alone.plug()
    try:
        alone.wait_ssh(120)
        s.check('al enchufarlo tarde, el arranque sigue solo', root_source(alone) == node_of(alone, target))
        s.sh(alone, 'cat /run/aurora-ssd/early; systemd-analyze; journalctl -b --no-pager -o short-monotonic | grep -iE "aurora-ssd|sysroot|by.x2duuid|BTRFS" | head -40')
        alone.poweroff()
    except TimeoutError as exc:
        s.note(f'al enchufarlo tarde NO sigue: {exc}')
        alone.screenshot('enchufado-tarde')
        s.check('al enchufarlo tarde, el arranque sigue solo', False)
        alone.power_cut()

    vm = s.vm(internal, name='con-disco', disks=[ext])
    vm.start()
    vm.wait_ssh()
    s.check('con el SSD conectado desde el principio vuelve a arrancar', root_source(vm) == node_of(vm, target))
    vm.poweroff()
    return s.done()


def t6(env):
    """unprepare puts everything back, and so does a failed prepare."""
    s = Scenario(env, 'T6')
    internal, external = env.clone('internal', s.name), env.clone('external', s.name)
    size = os.path.getsize(external['path'])
    before = disk.sha_range(external['path'], 0, size)
    target = part(external, 2)['uuid']
    vm = s.vm(internal, disks=[{'path': external['path'], 'bus': 'usb-storage'}])
    vm.start()
    vm.wait_ssh()
    install_tool(vm)
    listing = "lsinitcpio /boot/initramfs-linux-aurora.img | sort | sha256sum"
    original = vm.out(listing)

    # A build that fails: the hook list names something that does not exist.
    images = 'sha256sum /boot/initramfs-linux-aurora.img /boot/efi/Aurora/limine/linux-aurora/initramfs.img'
    sums = vm.out(images)
    s.sh(vm, "echo 'HOOKS+=(no-existe)' > /etc/mkinitcpio.conf.d/99-roto.conf")
    res = s.sh(vm, f'aurora-ssd prepare --target {node_of(vm, target)}')
    s.check('si mkinitcpio falla, prepare lo dice y termina con error', res.returncode == 1 and 'como estaba' in res.stderr, res.stderr)
    s.check('  y no deja archivos', s.sh(vm, 'ls -d ' + ' '.join(TOOL_FILES)).stdout == '')
    s.check('  y las imágenes de arranque son las de antes, byte a byte', vm.out(images) == sums)
    s.sh(vm, 'rm /etc/mkinitcpio.conf.d/99-roto.conf')

    prepare_and_reboot(s, vm, target)
    res = s.sh(vm, 'aurora-ssd unprepare')
    s.check('unprepare termina bien', res.returncode == 0, res.stderr)
    s.check('no quedan archivos', s.sh(vm, 'ls -d ' + ' '.join(TOOL_FILES) + ' /var/lib/aurora-ssd/state').stdout == '')
    s.check('el initramfs tiene los mismos archivos que antes', vm.out(listing) == original)
    s.check('la cadena de arranque es coherente', s.sh(vm, 'aurora-limine-check').returncode == 0)
    vm.reboot()
    s.check('arranca y ya no hay sonda', s.sh(vm, 'ls /run/aurora-ssd/early').returncode != 0)
    res = s.sh(vm, 'aurora-ssd unprepare')
    s.check('repetir unprepare no hace nada', res.returncode == 0 and 'No hay nada' in res.stdout, res.stdout)
    vm.poweroff()
    s.check('disco externo idéntico byte a byte (sha256 desde el host)', before == disk.sha_range(external['path'], 0, size))
    return s.done()


def t7(env):
    """The packages for games resolve in the image's own repositories."""
    s = Scenario(env, 'T7')
    internal = env.clone('internal', s.name)
    vm = s.vm(internal, network=True)
    vm.start()
    vm.wait_ssh()
    s.sh(vm, 'until curl -sfI -m 5 http://mirror.archlinuxarm.org >/dev/null; do sleep 2; done', timeout=120)
    res = s.sh(vm, 'pacman -Sy', timeout=300)
    s.need('pacman -Sy', res.returncode == 0, res.stderr)
    for package in ('steam', 'fex-emu', 'gamescope', 'gamemode'):
        res = s.sh(vm, f'pacman -Si {package}')
        repo = re.search(r'Repository\s*:\s*(\S+)', res.stdout)
        version = re.search(r'Version\s*:\s*(\S+)', res.stdout)
        s.check(f'pacman -Si {package}', res.returncode == 0, res.stderr)
        s.note(f'{package}: {repo.group(1) if repo else "-"} {version.group(1) if version else "-"}')
    res = s.sh(vm, "pacman -S --needed --print --print-format '%r/%n %v %s' steam fex-emu gamescope gamemode")
    s.check('pacman -S --needed --print steam fex-emu gamescope gamemode', res.returncode == 0, res.stderr)
    sizes = [int(line.rsplit(' ', 1)[1]) for line in res.stdout.splitlines() if re.search(r' \d+$', line)]
    s.note(f'{len(sizes)} paquetes, {sum(sizes) / 1e6:.0f} MB de descarga')
    install_tool(vm)
    res = s.sh(vm, 'aurora-ssd gaming --session --dry-run')
    s.check('gaming --dry-run encuentra los cuatro', 'steam fex-emu gamescope gamemode' in res.stdout, res.stdout + res.stderr)
    vm.poweroff()
    return s.done()


class Terminal:
    """`ssh -tt` on a pseudo-terminal: what a person would see and type."""

    def __init__(self, vm, command):
        self.master, slave = pty.openpty()
        argv = ['ssh', '-tt', '-F', '/dev/null', '-i', str(vm.key), '-p', str(vm.port), '-o', 'IdentitiesOnly=yes',
                '-o', 'StrictHostKeyChecking=no', '-o', 'UserKnownHostsFile=/dev/null', '-o', 'LogLevel=ERROR',
                'root@127.0.0.1', command]
        self.proc = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
        os.close(slave)
        self.text = ''

    def expect(self, pattern, timeout=120):
        end = time.monotonic() + timeout
        start = 0
        while time.monotonic() < end:
            if re.search(pattern, self.text[start:]):
                self.text = self.text[start:]
                return True
            ready, _, _ = select.select([self.master], [], [], 0.5)
            if ready:
                try:
                    data = os.read(self.master, 65536)
                except OSError:
                    data = b''
                if not data:
                    return bool(re.search(pattern, self.text))
                self.text += data.decode('utf-8', 'replace')
        return False

    def send(self, text):
        self.text = ''
        os.write(self.master, text.encode())

    def wait(self, timeout=60):
        try:
            return self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            return None


def t8(env):
    """A person at the terminal: menu, typed confirmation, Ctrl-C, cancel, retry, leaving it in the background."""
    s = Scenario(env, 'T8-interactivo')
    internal, external = env.clone('internal', s.name), env.clone('external', s.name)
    before = host_hashes(internal, external)
    target = part(external, 2)['uuid']
    vm = s.vm(internal, disks=[{'path': external['path'], 'bus': 'usb-uas', 'bps': 150 * disk.MIB}])
    vm.start()
    vm.wait_ssh()
    install_tool(vm)
    manifest(s, vm, 1024)
    node = node_of(vm, target)

    def log(term):
        s.log.write(term.text + '\n')

    term = Terminal(vm, 'aurora-ssd')
    s.need('el asistente ofrece las particiones externas', term.expect(r'Número de la partición'), term.text)
    s.check('  solo la que sirve lleva número', re.search(rf'1\) {node[5:]} ', term.text) and ' 2) ' not in term.text, term.text)
    log(term)
    term.send('1\r')
    s.check('elegir 1 prepara y pide reiniciar', term.expect(r'Reinicia con el SSD'), term.text)
    log(term)
    term.wait()
    vm.reboot()
    node = node_of(vm, target)

    term = Terminal(vm, 'aurora-ssd')
    s.need('tras reiniciar, el asistente pide la confirmación', term.expect(rf'BORRAR {node[5:]}'), term.text)
    log(term)
    term.send('si\r')
    s.check('«si» no vale', term.expect('confirmación no coincide'), term.text)
    s.check('  y termina con error', term.wait() == 1)
    s.check('  y la raíz sigue en el disco interno', root_source(vm) != node)

    term = Terminal(vm, 'aurora-ssd')
    term.expect(rf'BORRAR {node[5:]}')
    term.send(f'BORRAR {node[5:]}\r')
    s.need('la copia avanza', term.expect(r'Copiado: \d', 60), term.text)
    time.sleep(3)
    term.send('\x03')
    s.need('Ctrl-C no la para: abre un menú', term.expect(r'Opción \[s\]'), term.text)
    running = vm.out('cat /sys/fs/btrfs/*/exclusive_operation')
    s.check('  la copia sigue en marcha', running == 'device replace', running)
    log(term)
    term.send('c\r')
    s.check('«c» la cancela', term.expect('copia cancelada'), term.text)
    term.wait()
    log(term)
    s.check('  la raíz sigue en el disco interno', root_source(vm) != node, root_source(vm))
    s.sh(vm, 'btrfs replace status -1 /; aurora-ssd status')
    verify_manifest(s, vm)

    term = Terminal(vm, 'aurora-ssd')
    s.need('se puede reintentar sobre la partición a medias', term.expect(rf'BORRAR {node[5:]}'), term.text)
    term.send(f'BORRAR {node[5:]}\r')
    term.expect(r'Copiado: \d', 60)
    time.sleep(2)
    term.send('\x03')
    term.expect(r'Opción \[s\]')
    term.send('f\r')
    s.check('«f» la deja en segundo plano', term.expect('segundo plano'), term.text)
    s.check('  y sale', term.wait() == 130)
    running = vm.out('cat /sys/fs/btrfs/*/exclusive_operation')
    s.check('  la copia sigue sin terminal', running == 'device replace', running)
    s.sh(vm, 'systemd-inhibit --list --no-pager; systemctl status aurora-ssd-replace --no-pager | head -20')
    res = s.sh(vm, 'aurora-ssd', timeout=900)
    s.check('volver a ejecutarla la termina', res.returncode == 0 and 'Hecho' in res.stdout, res.stderr)
    verify_migrated(s, vm, target, internal)
    vm.reboot()
    verify_migrated(s, vm, target, internal)
    verify_manifest(s, vm)
    vm.poweroff()
    compare_hashes(s, before, host_hashes(internal, external))
    return s.done()


SCENARIOS = {
    'setup': setup,
    'setup-external': setup_external,
    'T1': t1,
    'T1-vacia': lambda env: t1(env, 'usb-storage', 'vacio', 'sin formato'),
    'T1-uas': lambda env: t1(env, 'usb-uas'),
    'T1-nvme': lambda env: t1(env, 'nvme'),
    'T2': t2, 'T3': t3, 'T4': t4, 'T4b': t4b, 'T5': t5, 'T6': t6, 'T7': t7, 'T8': t8,
}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--payload', required=True)
    parser.add_argument('--work', required=True)
    parser.add_argument('--port', type=int, default=2299)
    parser.add_argument('scenarios', nargs='+', help=', '.join([*SCENARIOS, 'all']))
    args = parser.parse_args()
    env = Env(args.payload, args.work, args.port)
    names = [n for n in SCENARIOS if not n.startswith('setup')] if args.scenarios == ['all'] else args.scenarios
    failed = []
    for name in names:
        print(f'== {name}', flush=True)
        live = []
        original = Scenario.__init__

        def remember(self, *a, _original=original, **k):
            _original(self, *a, **k)
            live.append(self)
        Scenario.__init__ = remember
        try:
            ok = SCENARIOS[name](env)
        except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - report, clean up, go on
            traceback.print_exc()
            ok = live[-1].done(f'{type(exc).__name__}: {exc}') if live else False
            if isinstance(exc, KeyboardInterrupt):
                raise
        finally:
            Scenario.__init__ = original
        print(f'== {name}: {"PASA" if ok else "FALLA"}', flush=True)
        if not ok:
            failed.append(name)
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
