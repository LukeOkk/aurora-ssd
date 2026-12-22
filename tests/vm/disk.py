# SPDX-License-Identifier: MIT
"""Disk images for the aurora-ssd VM tests.

Everything here works on plain image files. No loop devices, no mounts, no
host block devices: the GPT is written by this module, the ESP is formatted
and filled with mtools (`-i image@@offset`), ext4 is only read (debugfs).
"""
from __future__ import annotations

import binascii
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import struct
import subprocess
import uuid

MIB = 1024 * 1024
GIB = 1024 * MIB
ENTRY_COUNT = 128
ENTRY_SIZE = 128

ESP_TYPE = 'C12A7328-F81F-11D2-BA4B-00A0C93EC93B'
LINUX_TYPE = '0FC63DAF-8483-4772-8E79-3D69D8477DE4'
MSDATA_TYPE = 'EBD0A0A2-B9E5-4433-87C0-68B6B72699C7'
APPLE_ISC_TYPE = '69646961-6700-11AA-AA11-00306543ECAC'
APFS_TYPE = '7C3457EF-0000-11AA-AA11-00306543ECAC'
APFS_RECOVERY_TYPE = '52637672-7900-11AA-AA11-00306543ECAC'

MTOOLS_ENV = {**os.environ, 'MTOOLSRC': '/dev/null', 'MTOOLS_SKIP_CHECK': '1', 'LC_ALL': 'C'}


def _guid(value) -> bytes:
    return uuid.UUID(str(value)).bytes_le


def write_gpt(path, sector: int, parts: list[dict], disk_guid=None) -> None:
    """Write a protective MBR and both GPT copies into an existing image."""
    size = os.path.getsize(path)
    total = size // sector
    assert size % sector == 0
    entry_sectors = (ENTRY_COUNT * ENTRY_SIZE + sector - 1) // sector
    disk_guid = disk_guid or uuid.uuid4()
    entries = bytearray(ENTRY_COUNT * ENTRY_SIZE)
    for i, p in enumerate(parts):
        name = p['name'].encode('utf-16-le')[:72].ljust(72, b'\0')
        struct.pack_into('<16s16sQQQ72s', entries, i * ENTRY_SIZE, _guid(p['type']), _guid(p['uuid']),
                         p['start'], p['start'] + p['count'] - 1, p.get('attrs', 0), name)
    entries_crc = binascii.crc32(entries)
    first_usable = 2 + entry_sectors
    last_usable = total - entry_sectors - 2

    def header(own, other, entries_lba):
        head = bytearray(92)
        struct.pack_into('<8sIIIIQQQQ16sQIII', head, 0, b'EFI PART', 0x00010000, 92, 0, 0, own, other,
                         first_usable, last_usable, _guid(disk_guid), entries_lba, ENTRY_COUNT, ENTRY_SIZE,
                         entries_crc)
        struct.pack_into('<I', head, 16, binascii.crc32(head))
        return bytes(head).ljust(sector, b'\0')

    mbr = bytearray(512)
    struct.pack_into('<B3sB3sII', mbr, 446, 0, b'\x00\x02\x00', 0xEE, b'\xff\xff\xff', 1, min(total - 1, 0xFFFFFFFF))
    mbr[510:512] = b'\x55\xaa'
    with open(path, 'r+b') as f:
        f.write(bytes(mbr).ljust(sector, b'\0'))
        f.write(header(1, total - 1, 2))
        f.write(bytes(entries).ljust(entry_sectors * sector, b'\0'))
        f.seek((total - 1 - entry_sectors) * sector)
        f.write(bytes(entries).ljust(entry_sectors * sector, b'\0'))
        f.write(header(total - 1, 1, total - 1 - entry_sectors))


def read_gpt(path, sector: int) -> list[dict]:
    """The used entries of the primary GPT, after checking its checksums."""
    with open(path, 'rb') as f:
        f.seek(sector)
        head = f.read(92)
        assert head[:8] == b'EFI PART', 'no GPT'
        zeroed = head[:16] + bytes(4) + head[20:]
        assert struct.unpack_from('<I', head, 16)[0] == binascii.crc32(zeroed), 'bad GPT header CRC'
        lba, count, size, crc = struct.unpack_from('<QIII', head, 72)
        f.seek(lba * sector)
        table = f.read(count * size)
        assert binascii.crc32(table) == crc, 'bad GPT table CRC'
    out = []
    for i in range(count):
        typ, uid, first, last, attrs, name = struct.unpack_from('<16s16sQQQ72s', table, i * size)
        if typ == bytes(16):
            continue
        out.append({'index': i + 1, 'type': str(uuid.UUID(bytes_le=typ)).upper(), 'uuid': str(uuid.UUID(bytes_le=uid)),
                    'start': first, 'count': last - first + 1, 'attrs': attrs,
                    'name': name.decode('utf-16-le').rstrip('\0')})
    return out


def sha_range(path, offset: int, length: int) -> str:
    digest = hashlib.sha256()
    with open(path, 'rb') as f:
        f.seek(offset)
        left = length
        while left:
            chunk = f.read(min(left, 8 * MIB))
            if not chunk:
                raise EOFError(path)
            digest.update(chunk)
            left -= len(chunk)
    return digest.hexdigest()


def poke(path, offset: int, data: bytes) -> bytes:
    """Overwrite some bytes of an image; returns what was there."""
    with open(path, 'r+b') as f:
        f.seek(offset)
        old = f.read(len(data))
        f.seek(offset)
        f.write(data)
    return old


def btrfs_magics(size: int) -> list[int]:
    """Where the signature is in each superblock copy of a btrfs this big."""
    return [at + 64 for at in (64 * 1024, 64 * MIB, 256 * GIB) if at + 4096 <= size]


def copy_range(src, src_offset: int, dst, dst_offset: int, length: int) -> None:
    with open(src, 'rb') as s, open(dst, 'r+b') as d:
        s.seek(src_offset)
        d.seek(dst_offset)
        while length:
            buf = s.read(min(length, 8 * MIB))
            d.write(buf)
            length -= len(buf)


def gpt_hashes(path, sector: int) -> dict:
    """sha256 of the bytes of both GPT copies, the protective MBR included."""
    entry_sectors = (ENTRY_COUNT * ENTRY_SIZE + sector - 1) // sector
    size = os.path.getsize(path)
    return {
        'gpt_primary': sha_range(path, 0, (2 + entry_sectors) * sector),
        'gpt_backup': sha_range(path, size - (1 + entry_sectors) * sector, (1 + entry_sectors) * sector),
    }


def part_hashes(path, sector: int, indexes) -> dict:
    table = {p['index']: p for p in read_gpt(path, sector)}
    return {f'p{i}': sha_range(path, table[i]['start'] * sector, table[i]['count'] * sector) for i in indexes}


def copy_sparse_into(src, dst, offset: int) -> None:
    chunk = 4 * MIB
    zero = bytes(chunk)
    with open(src, 'rb') as s, open(dst, 'r+b') as d:
        pos = 0
        while True:
            buf = s.read(chunk)
            if not buf:
                break
            if buf != zero[:len(buf)]:
                d.seek(offset + pos)
                d.write(buf)
            pos += len(buf)


def clone(src, dst) -> None:
    """Copy an image; on APFS this is an instant copy-on-write clone."""
    Path(dst).unlink(missing_ok=True)
    if subprocess.run(['cp', '-c', str(src), str(dst)], capture_output=True).returncode != 0:
        shutil.copyfile(src, dst)


def mtools(*argv, **kwargs):
    return subprocess.run([str(a) for a in argv], check=True, env=MTOOLS_ENV, capture_output=True, **kwargs)


def esp_put(image, offset, dest: str, data: bytes) -> None:
    mtools('mcopy', '-o', '-i', f'{image}@@{offset}', '-', f'::{dest}', input=data)


def esp_get(image, offset, src: str) -> bytes:
    return mtools('mcopy', '-n', '-i', f'{image}@@{offset}', f'::{src}', '-').stdout


def _fill_random(path, offset, length):
    with open(path, 'r+b') as f:
        f.seek(offset)
        while length:
            n = min(length, MIB)
            f.write(secrets.token_bytes(n))
            length -= n


def build_internal(payload, out, *, root_grow=7 * GIB, handoff_conf_extra='', authorized_key='') -> dict:
    """The internal 4Kn disk as the installer leaves it with encrypt=0.

    ISC, a macOS container and the recovery container are stand-ins filled
    with random bytes, so the tests can show that nothing outside the Aurora
    partitions changes.
    """
    payload, out = Path(payload), Path(out)
    meta = json.loads(next(payload.glob('installer-data-*.json')).read_text())['os_list'][0]
    ids = meta['aurora_install_ids']
    boot_img, root_img = payload / 'boot.img', payload / 'root.img'
    sector = 4096
    esp_size = 512 * MIB
    root_size = root_img.stat().st_size + root_grow
    root_size -= root_size % MIB
    serial = f'{secrets.randbits(32):08X}'
    layout = [
        ('iBootSystemContainer', APPLE_ISC_TYPE, 32 * MIB),
        ('Container', APFS_TYPE, 64 * MIB),
        ('EFI - AURORA', ESP_TYPE, esp_size),
        ('Boot', LINUX_TYPE, boot_img.stat().st_size),
        ('Root', LINUX_TYPE, root_size),
        ('RecoveryOSContainer', APFS_RECOVERY_TYPE, 64 * MIB),
    ]
    parts, start = [], 256
    for name, typ, size in layout:
        parts.append({'name': name, 'type': typ, 'uuid': str(uuid.uuid4()), 'start': start, 'count': size // sector})
        start += size // sector
    total = start + 256
    out.unlink(missing_ok=True)
    with open(out, 'wb') as f:
        f.truncate(total * sector)
    write_gpt(out, sector, parts)
    offset = {p['name']: p['start'] * sector for p in parts}
    for name in ('iBootSystemContainer', 'Container', 'RecoveryOSContainer'):
        size = next(s for n, _, s in layout if n == name)
        _fill_random(out, offset[name], size)
    # The installer formats the ESP itself, with a serial of its own.
    esp = offset['EFI - AURORA']
    mtools('mformat', '-i', f'{out}@@{esp}', '-F', '-M', '4096', '-T', str(esp_size // sector), '-h', '1', '-s', '1',
           '-c', '1', '-N', serial, '-v', 'EFI-AURORA', '::')
    src = payload / 'esp'
    for entry in sorted(src.iterdir()):
        mtools('mcopy', '-s', '-o', '-i', f'{out}@@{esp}', entry, '::')
    mtools('mmd', '-D', 's', '-i', f'{out}@@{esp}', '::/aurora', '::/omarchy') if not (src / 'aurora').is_dir() else \
        mtools('mmd', '-D', 's', '-i', f'{out}@@{esp}', '::/omarchy')
    by_name = {p['name']: p['uuid'] for p in parts}
    new_boot, new_root = str(uuid.uuid4()), str(uuid.uuid4())
    install_ids = (f"format=1\nimage_esp_serial={ids['esp_serial'].upper()}\nesp_serial={serial[:4]}-{serial[4:]}\n"
                   f"image_boot_uuid={ids['boot_uuid']}\nimage_root_uuid={ids['root_uuid']}\n"
                   f"boot_partuuid={by_name['Boot']}\nroot_partuuid={by_name['Root']}\n"
                   f'boot_uuid={new_boot}\nroot_uuid={new_root}\n')
    conf = 'format=1\nencrypt=0\nlane=testing\nstats=0\n'
    if authorized_key:
        conf += f'authorized_key={authorized_key}\n'
    esp_put(out, esp, '/aurora/install-ids', install_ids.encode())
    esp_put(out, esp, '/omarchy/install.conf', (conf + handoff_conf_extra).encode())
    copy_sparse_into(boot_img, out, offset['Boot'])
    copy_sparse_into(root_img, out, offset['Root'])
    return {
        'path': str(out), 'sector': sector, 'esp_offset': esp, 'esp_partuuid': by_name['EFI - AURORA'],
        'boot_partuuid': by_name['Boot'], 'root_partuuid': by_name['Root'], 'boot_uuid': new_boot,
        'root_uuid': new_root, 'image_root_uuid': ids['root_uuid'], 'root_size': root_size,
        'root_offset': offset['Root'], 'boot_offset': offset['Boot'],
        'parts': [{'index': i + 1, **p} for i, p in enumerate(parts)],
    }


def build_unformatted(out, *, sector=512, p1=200 * MIB, p2=14 * GIB) -> dict:
    """The external disk as macOS leaves it when it is erased for this: an EFI
    partition and one of type "Linux filesystem" without a format. Only its first
    and last 2 MiB are zeros; what the disk held before is still in between.
    """
    out = Path(out)
    parts, start = [], 40
    for name, typ, size in (('EFI System Partition', ESP_TYPE, p1), ('', LINUX_TYPE, p2)):
        parts.append({'name': name, 'type': typ, 'uuid': str(uuid.uuid4()), 'start': start, 'count': size // sector})
        start += size // sector
    out.unlink(missing_ok=True)
    with open(out, 'wb') as f:
        f.truncate((start + 4096) * sector)
    write_gpt(out, sector, parts)
    mtools('mformat', '-i', f'{out}@@{40 * sector}', '-F', '-T', str(p1 // sector), '-h', '1', '-s', '1', '-v', 'EFI', '::')
    mtools('mcopy', '-i', f'{out}@@{40 * sector}', '-', '::/leeme.txt', input=b'no me borres\n')
    offset = parts[1]['start'] * sector
    for at in range(2 * MIB, p2 - 3 * MIB, 24 * MIB):
        _fill_random(out, offset + at, MIB)
    return {'path': str(out), 'sector': sector, 'parts': [{'index': i + 1, **p} for i, p in enumerate(parts)]}


def build_external(out, *, sector=512, p1=200 * MIB, p2=16 * GIB, p3=1 * GIB, tail=0) -> dict:
    """The external disk: small FAT, the target, and data to keep. Unformatted."""
    out = Path(out)
    layout = [('EXTRAS', MSDATA_TYPE, p1), ('AURORA-SSD', MSDATA_TYPE, p2), ('DATOS', MSDATA_TYPE, p3)]
    parts, start = [], MIB // sector
    for name, typ, size in layout:
        parts.append({'name': name, 'type': typ, 'uuid': str(uuid.uuid4()), 'start': start, 'count': size // sector})
        start += size // sector
    total = start + (MIB + tail) // sector
    out.unlink(missing_ok=True)
    with open(out, 'wb') as f:
        f.truncate(total * sector)
    write_gpt(out, sector, parts)
    return {'path': str(out), 'sector': sector, 'parts': [{'index': i + 1, **p} for i, p in enumerate(parts)]}
