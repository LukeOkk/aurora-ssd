# SPDX-License-Identifier: MIT
"""One QEMU virtual machine for the aurora-ssd tests.

The guest starts through its own boot chain: EDK2 (in place of U-Boot) loads
EFI/BOOT/BOOTAA64.EFI (Limine) from the ESP image, which boots the kernel and
initramfs that `mkinitcpio -P` left there. The device tree carries the EFI
partition handoff that Stage 1 writes on a Mac.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import socket
import subprocess
import time

HANDOFF_PROPERTIES = ('aurora,efi-system-partition', 'asahi,efi-system-partition')
SHIFTED = {'!': '1', '@': '2', '#': '3', '$': '4', '%': '5', '^': '6', '&': '7', '*': '8', '(': '9', ')': '0',
           '_': 'minus', '+': 'equal', ':': 'semicolon', '"': 'apostrophe', '<': 'comma', '>': 'dot', '?': 'slash',
           '|': 'backslash', '~': 'grave_accent', '{': 'bracket_left', '}': 'bracket_right'}
PLAIN = {' ': 'spc', '\n': 'ret', '-': 'minus', '=': 'equal', '.': 'dot', ',': 'comma', '/': 'slash',
         ';': 'semicolon', "'": 'apostrophe', '[': 'bracket_left', ']': 'bracket_right', '\\': 'backslash',
         '`': 'grave_accent'}


class CommandError(RuntimeError):
    def __init__(self, command, result):
        super().__init__(f'{command!r} -> {result.returncode}\n{result.stdout}\n{result.stderr}')
        self.result = result


def firmware_dir() -> Path:
    for base in (os.environ.get('QEMU_SHARE'), '/opt/homebrew/share/qemu', '/usr/share/qemu', '/usr/share/AAVMF'):
        if base and (Path(base) / 'edk2-aarch64-code.fd').is_file():
            return Path(base)
    raise FileNotFoundError('edk2-aarch64-code.fd')


class VM:
    """`disks` lists the external disks: {'path', 'bus', 'sector', 'bps'}."""

    def __init__(self, work, internal, *, name='vm', disks=(), handoff=True, network=False, port=2299, memory=4096,
                 smp=4, key=None, extra_args=(), hotplug=()):
        self.work = Path(work) / name
        self.work.mkdir(parents=True, exist_ok=True)
        self.internal, self.disks = internal, list(disks)
        # Disks whose image is opened at start but that are plugged in later.
        self.hotplug = list(hotplug)
        self.handoff, self.network, self.port = handoff, network, port
        self.memory, self.smp, self.key = memory, smp, key
        self.extra_args = list(extra_args)
        self.name = name
        self.proc, self.started = None, 0.0
        self.serial = self.work / 'serial.log'
        # AF_UNIX paths are short; keep the socket out of deep directories.
        self.qmp = Path('/tmp') / f'aurora-ssd-vm-{os.getpid()}-{port}.sock'
        self.vars = self.work / 'vars.fd'
        self.boot_id = None

    # ---- life cycle ----

    def _args(self):
        fw = firmware_dir()
        args = ['qemu-system-aarch64', '-accel', 'hvf', '-cpu', 'host', '-m', str(self.memory), '-smp', str(self.smp),
                '-drive', f'if=pflash,format=raw,readonly=on,file={fw / "edk2-aarch64-code.fd"}',
                '-drive', f'if=pflash,format=raw,file={self.vars}',
                '-drive', f'if=none,id=int,format=raw,file={self.internal["path"]},cache=writeback,discard=unmap',
                '-device', 'nvme,serial=VMINTERNAL,drive=int,logical_block_size=4096,physical_block_size=4096,bootindex=0',
                '-device', 'qemu-xhci,id=xhci']
        for i, d in enumerate(self.disks):
            sector = d.get('sector', 512)
            throttle = f',throttling.bps-total={d["bps"]}' if d.get('bps') else ''
            args += ['-drive', f'if=none,id=ext{i},format=raw,file={d["path"]},cache=writeback,discard=unmap{throttle}']
            geometry = f'logical_block_size={sector},physical_block_size=4096'
            if d['bus'] == 'usb-storage':
                args += ['-device', f'usb-storage,bus=xhci.0,drive=ext{i},id=usbdisk{i},serial=VMEXT{i},{geometry}']
            elif d['bus'] == 'usb-uas':
                args += ['-device', f'usb-uas,bus=xhci.0,id=uas{i}',
                         '-device', f'scsi-hd,bus=uas{i}.0,drive=ext{i},serial=VMEXT{i},{geometry}']
            elif d['bus'] == 'nvme':
                args += ['-device', f'nvme,serial=VMEXT{i},drive=ext{i},{geometry}']
            else:
                raise ValueError(d['bus'])
        for i, d in enumerate(self.hotplug):
            args += ['-drive', f'if=none,id=late{i},format=raw,file={d["path"]},cache=writeback,discard=unmap']
            if d.get('bus') == 'nvme':
                args += ['-device', f'pcie-root-port,id=slot{i},chassis={i + 1},slot={i + 1}']
        restrict = '' if self.network else ',restrict=on'
        args += ['-device', 'virtio-gpu-pci,xres=1280,yres=800', '-device', 'virtio-keyboard-pci',
                 '-netdev', f'user,id=net{restrict},hostfwd=tcp:127.0.0.1:{self.port}-:22',
                 '-device', 'virtio-net-pci,romfile=,netdev=net', '-display', 'none', '-monitor', 'none']
        return args + self.extra_args

    def start(self):
        if not self.vars.exists():
            shutil.copyfile(firmware_dir() / 'edk2-arm-vars.fd', self.vars)
        args = self._args()
        dtb = self.work / 'machine.dtb'
        machine = 'virt,acpi=off,gic-version=3'
        subprocess.run([*args, '-machine', f'{machine},dumpdtb={dtb}'], check=True, capture_output=True)
        if self.handoff:
            for prop in HANDOFF_PROPERTIES:
                subprocess.run(['fdtput', '-t', 's', str(dtb), '/chosen', prop, self.internal['esp_partuuid']],
                               check=True, capture_output=True)
        self.qmp.unlink(missing_ok=True)
        self.started = time.monotonic()
        with open(self.work / 'qemu.err', 'ab') as err:
            self.proc = subprocess.Popen(
                [*args, '-machine', machine, '-dtb', str(dtb), '-serial', f'file:{self.serial}',
                 '-qmp', f'unix:{self.qmp},server=on,wait=off'],
                stdin=subprocess.DEVNULL, stdout=err, stderr=err, start_new_session=True)
        time.sleep(0.5)
        if self.proc.poll() is not None:
            raise RuntimeError((self.work / 'qemu.err').read_text()[-2000:])
        return self

    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def power_cut(self):
        """SIGKILL: what the guest had not written yet is gone."""
        os.kill(self.proc.pid, signal.SIGKILL)
        self.proc.wait()
        self.qmp.unlink(missing_ok=True)

    def wait_exit(self, timeout=180):
        self.proc.wait(timeout=timeout)
        self.qmp.unlink(missing_ok=True)

    def poweroff(self, timeout=180):
        self.ssh('systemctl poweroff', check=False)
        self.wait_exit(timeout)

    def close(self):
        if self.running():
            self.power_cut()

    # ---- QMP ----

    def qmp_call(self, command, arguments=None):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(30)
            sock.connect(str(self.qmp))
            stream = sock.makefile('rwb', buffering=0)
            stream.readline()
            for name, params in (('qmp_capabilities', {}), (command, arguments or {})):
                stream.write(json.dumps({'execute': name, 'arguments': params}).encode() + b'\n')
                while True:
                    msg = json.loads(stream.readline())
                    if 'error' in msg:
                        raise RuntimeError(f'QMP {name}: {msg["error"]}')
                    if 'return' in msg:
                        break
            return msg['return']

    def type(self, text, delay=0.03):
        for ch in text:
            if ch.isascii() and (ch.islower() or ch.isdigit()):
                keys = [ch]
            elif ch.isascii() and ch.isupper():
                keys = ['shift', ch.lower()]
            elif ch in SHIFTED:
                keys = ['shift', SHIFTED[ch]]
            else:
                keys = [PLAIN[ch]]
            self.qmp_call('send-key', {'keys': [{'type': 'qcode', 'data': k} for k in keys], 'hold-time': 20})
            time.sleep(delay)

    def screenshot(self, name):
        path = self.work / f'{name}.png'
        self.qmp_call('screendump', {'filename': str(path), 'format': 'png'})
        return path

    def plug(self, index=0):
        """Plug one of the `hotplug` disks in: a USB port, or a PCIe slot for 'bus': 'nvme'."""
        nvme = self.hotplug[index].get('bus') == 'nvme'
        self.qmp_call('device_add', {'driver': 'nvme' if nvme else 'usb-storage', 'bus': f'slot{index}' if nvme else 'xhci.0',
                                     'drive': f'late{index}', 'id': f'latedisk{index}', 'serial': f'VMLATE{index}',
                                     'logical_block_size': self.hotplug[index].get('sector', 512),
                                     'physical_block_size': 4096})

    def ink_rows(self, columns=40):
        """Which 16-pixel text rows of the screen have something in the first columns."""
        path = self.work / 'probe.ppm'
        self.qmp_call('screendump', {'filename': str(path)})
        magic, size, _depth, pixels = path.read_bytes().split(b'\n', 3)
        if magic != b'P6':
            return []
        width, height = map(int, size.split())
        rows = []
        for row in range(height // 16):
            rows.append(any(any(pixels[y * width * 3:(y * width + columns * 8) * 3])
                            for y in range(row * 16, row * 16 + 16)))
        return rows

    def wait_row(self, row, timeout=240):
        """Wait until text shows up in a row of the console."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if not self.running():
                raise RuntimeError(f'{self.name}: QEMU stopped')
            rows = self.ink_rows()
            if len(rows) > row and rows[row]:
                time.sleep(0.5)
                return
            time.sleep(0.5)
        self.screenshot('timeout')
        raise TimeoutError(f'{self.name}: nothing appeared in console row {row}')

    def unplug(self, device):
        self.qmp_call('device_del', {'id': device})

    # ---- guest ----

    def ssh(self, command, *, check=True, timeout=120, data=None, tty=False):
        argv = ['ssh', '-F', '/dev/null', '-i', str(self.key), '-p', str(self.port), '-o', 'IdentitiesOnly=yes',
                '-o', 'StrictHostKeyChecking=no', '-o', 'UserKnownHostsFile=/dev/null', '-o', 'LogLevel=ERROR',
                '-o', 'ConnectTimeout=5', '-o', 'BatchMode=yes', '-o', 'ServerAliveInterval=15',
                *(['-tt'] if tty else []), 'root@127.0.0.1', command]
        try:
            res = subprocess.run(argv, input=data, capture_output=True, timeout=timeout,
                                 stdin=subprocess.DEVNULL if data is None else None)
        except subprocess.TimeoutExpired as exc:
            res = subprocess.CompletedProcess(argv, 124, exc.stdout or b'', (exc.stderr or b'') + b'\n[timeout]')
        res.stdout = res.stdout.decode('utf-8', 'replace')
        res.stderr = res.stderr.decode('utf-8', 'replace')
        if check and res.returncode != 0:
            raise CommandError(command, res)
        return res

    def out(self, command, **kwargs):
        return self.ssh(command, **kwargs).stdout.strip()

    def put(self, data, dest, mode='0644'):
        if isinstance(data, Path):
            data = data.read_bytes()
        elif isinstance(data, str):
            data = data.encode()
        quoted = shlex.quote(dest)
        self.ssh(f'install -D -m {mode} /dev/stdin {quoted}', data=data)

    def wait_ssh(self, timeout=240):
        """Wait for a boot this object has not seen yet and note its boot ID."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if not self.running():
                raise RuntimeError(f'{self.name}: QEMU stopped; see {self.work / "qemu.err"}')
            res = self.ssh('cat /proc/sys/kernel/random/boot_id', check=False, timeout=20)
            boot_id = res.stdout.strip()
            if res.returncode == 0 and boot_id and boot_id != self.boot_id:
                self.boot_id = boot_id
                # The virt machine's RTC has no driver in this kernel, so the
                # guest starts in the past: set the clock before anything else.
                self.ssh(f'date -s @{int(time.time())} >/dev/null; '
                         'until systemctl -q is-active multi-user.target; do sleep 0.3; done', check=False)
                return boot_id
            time.sleep(1.5)
        raise TimeoutError(f'{self.name}: no new boot answered on SSH in {timeout} s')

    def reboot(self, timeout=240):
        self.ssh('systemctl reboot', check=False, timeout=30)
        return self.wait_ssh(timeout)

    def serial_text(self):
        raw = self.serial.read_bytes().decode('utf-8', 'replace') if self.serial.exists() else ''
        return re.sub(r'\x1b\[[0-9;?]*[A-Za-z]', '', raw).replace('\r', '')

    def wait_serial(self, pattern, timeout=240, start=0):
        end = time.monotonic() + timeout
        rx = re.compile(pattern)
        while time.monotonic() < end:
            match = rx.search(self.serial_text(), start)
            if match:
                return match
            if not self.running():
                return None
            time.sleep(0.5)
        return None
