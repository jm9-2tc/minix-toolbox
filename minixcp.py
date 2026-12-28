#!/usr/bin/env python3
"""
minixcp.py - Zero-dependency CLI tool for reading and writing files/directories
(recursively) on Minix 2.0.3 disk images (Minix FS v2 and v1) without mounting or a VM.
Automatically detects '/' and '/usr' partition offsets from MBR and Minix subpartitions.
"""

import argparse
import os
import posixpath
import re
import stat
import struct
import sys
import time
from typing import BinaryIO, Dict, List, Optional, Set, Tuple

SECTOR_SIZE = 512
BLOCK_SIZE = 1024
SUPERBLOCK_OFFSET = 1024  # Superblock always starts at block 1 of the partition

MBR_PART_TABLE_OFFSET = 0x1BE
MBR_SIGNATURE_OFFSET = 0x1FE
MBR_SIGNATURE = 0xAA55
MINIX_PART_TYPES = (0x81, 0x80)

# s_magic values (little-endian): version and max filename length
MAGIC_V1_14 = 0x137F
MAGIC_V1_30 = 0x138F
MAGIC_V2_14 = 0x2468
MAGIC_V2_30 = 0x2478

MAGIC_MAP = {
    MAGIC_V1_14: (1, 14),
    MAGIC_V1_30: (1, 30),
    MAGIC_V2_14: (2, 14),
    MAGIC_V2_30: (2, 30),
}

ROOT_INO = 1
DIRECT_ZONES = 7

# On-disk little-endian struct layouts (x86 Minix 2.0.3)
SUPERBLOCK_FMT = "<HHHHHHIHHI"  # 24 bytes
INODE_V1_FMT = "<HHIIBB9H"      # 32 bytes
INODE_V2_FMT = "<HHHHIIII10I"   # 64 bytes


class MinixFSError(Exception):
    pass


class SuperBlock:
    def __init__(
        self,
        ninodes: int,
        nzones_v1: int,
        imap_blocks: int,
        zmap_blocks: int,
        firstdatazone: int,
        log_zone_size: int,
        max_size: int,
        magic: int,
        state: int,
        zones_v2: int,
    ) -> None:
        if magic not in MAGIC_MAP:
            raise MinixFSError("Unknown Minix FS magic: 0x{:04x}".format(magic))

        self.version, self.max_name_len = MAGIC_MAP[magic]
        self.ninodes = ninodes
        self.nzones_v1 = nzones_v1
        self.imap_blocks = imap_blocks
        self.zmap_blocks = zmap_blocks
        self.firstdatazone = firstdatazone
        self.log_zone_size = log_zone_size
        self.max_size = max_size
        self.magic = magic
        self.state = state
        self.total_zones = zones_v2 if self.version == 2 else nzones_v1

        self.zone_size = BLOCK_SIZE << self.log_zone_size
        self.inode_size = 64 if self.version == 2 else 32
        self.dir_entry_size = 2 + self.max_name_len
        self.ptr_size = 4 if self.version == 2 else 2
        self.ptr_fmt = "<I" if self.version == 2 else "<H"
        self.ptrs_per_block = BLOCK_SIZE // self.ptr_size

    @classmethod
    def parse(cls, data: bytes) -> "SuperBlock":
        if len(data) < struct.calcsize(SUPERBLOCK_FMT):
            raise MinixFSError("Truncated superblock read.")
        fields = struct.unpack_from(SUPERBLOCK_FMT, data, 0)
        sb = cls(*fields)
        if sb.ninodes == 0 or sb.total_zones == 0:
            raise MinixFSError("Invalid ninodes/zones in superblock.")
        if sb.imap_blocks == 0 or sb.zmap_blocks == 0:
            raise MinixFSError("Invalid bitmap sizes in superblock.")
        if sb.firstdatazone >= sb.total_zones:
            raise MinixFSError("firstdatazone exceeds total zone count.")
        if sb.log_zone_size > 6:
            raise MinixFSError("Invalid log_zone_size value.")
        return sb


class Inode:
    def __init__(
        self,
        ino: int,
        mode: int,
        nlinks: int,
        uid: int,
        gid: int,
        size: int,
        atime: int,
        mtime: int,
        ctime: int,
        zones: List[int],
    ) -> None:
        self.ino = ino
        self.mode = mode
        self.nlinks = nlinks
        self.uid = uid
        self.gid = gid
        self.size = size
        self.atime = atime
        self.mtime = mtime
        self.ctime = ctime
        self.zones = zones

    @property
    def is_dir(self) -> bool:
        return stat.S_ISDIR(self.mode)

    @property
    def is_reg(self) -> bool:
        return stat.S_ISREG(self.mode)

    @property
    def is_lnk(self) -> bool:
        return stat.S_ISLNK(self.mode)


class PartitionInfo:
    def __init__(
        self,
        label: str,
        offset: int,
        size_bytes: int,
        sb: SuperBlock,
        mbr_idx: Optional[int] = None,
        sub_idx: Optional[int] = None,
    ) -> None:
        self.label = label
        self.offset = offset
        self.size_bytes = size_bytes
        self.sb = sb
        self.mbr_idx = mbr_idx
        self.sub_idx = sub_idx


class MinixFS:
    """Single Minix FS (v1 or v2) partition starting at a byte offset in a disk image."""

    def __init__(self, fh: BinaryIO, offset: int, writable: bool = False) -> None:
        self.fh = fh
        self.offset = offset
        self.writable = writable

        self.fh.seek(self.offset + SUPERBLOCK_OFFSET)
        self.sb = SuperBlock.parse(self.fh.read(BLOCK_SIZE))

        self.imap_offset = self.offset + 2 * BLOCK_SIZE
        self.zmap_offset = self.imap_offset + self.sb.imap_blocks * BLOCK_SIZE
        self.inode_table_offset = self.zmap_offset + self.sb.zmap_blocks * BLOCK_SIZE

        self.fh.seek(self.imap_offset)
        self.imap = bytearray(self.fh.read(self.sb.imap_blocks * BLOCK_SIZE))
        self.fh.seek(self.zmap_offset)
        self.zmap = bytearray(self.fh.read(self.sb.zmap_blocks * BLOCK_SIZE))
        self._imap_dirty = False
        self._zmap_dirty = False

    def flush(self) -> None:
        if not self.writable:
            return
        if self._imap_dirty:
            self.fh.seek(self.imap_offset)
            self.fh.write(self.imap)
            self._imap_dirty = False
        if self._zmap_dirty:
            self.fh.seek(self.zmap_offset)
            self.fh.write(self.zmap)
            self._zmap_dirty = False
        self.fh.flush()

    def _require_writable(self) -> None:
        if not self.writable:
            raise MinixFSError("Attempted to write to a read-only image.")

    def count_free_inodes(self) -> int:
        free = 0
        for ino in range(1, self.sb.ninodes + 1):
            if not (self.imap[ino >> 3] & (1 << (ino & 7))):
                free += 1
        return free

    def count_free_zones(self) -> int:
        # Bit 0 in zmap is reserved; bit 1 maps to firstdatazone
        max_bit = self.sb.total_zones - self.sb.firstdatazone
        free = 0
        for bit in range(1, max_bit + 1):
            if not (self.zmap[bit >> 3] & (1 << (bit & 7))):
                free += 1
        return free

    def alloc_inode(self) -> int:
        self._require_writable()
        for ino in range(1, self.sb.ninodes + 1):
            byte_idx = ino >> 3
            mask = 1 << (ino & 7)
            if not (self.imap[byte_idx] & mask):
                self.imap[byte_idx] |= mask
                self._imap_dirty = True
                return ino
        raise MinixFSError("No free inodes left on Minix FS partition.")

    def free_inode(self, ino: int) -> None:
        self._require_writable()
        if ino < 1 or ino > self.sb.ninodes:
            return
        self.imap[ino >> 3] &= ~(1 << (ino & 7))
        self._imap_dirty = True

    def alloc_zone(self, zero_fill: bool = True) -> int:
        self._require_writable()
        max_bit = self.sb.total_zones - self.sb.firstdatazone
        for bit in range(1, max_bit + 1):
            byte_idx = bit >> 3
            mask = 1 << (bit & 7)
            if not (self.zmap[byte_idx] & mask):
                self.zmap[byte_idx] |= mask
                self._zmap_dirty = True
                zone = bit + self.sb.firstdatazone - 1
                if zero_fill:
                    self._write_zone_raw(zone, b"\x00" * self.sb.zone_size)
                return zone
        raise MinixFSError("No free space (zones) left on Minix FS partition.")

    def free_zone(self, zone: int) -> None:
        self._require_writable()
        if zone < self.sb.firstdatazone or zone >= self.sb.total_zones:
            return
        bit = zone - self.sb.firstdatazone + 1
        self.zmap[bit >> 3] &= ~(1 << (bit & 7))
        self._zmap_dirty = True

    def _zone_byte_offset(self, zone: int) -> int:
        return self.offset + zone * self.sb.zone_size

    def _read_zone_raw(self, zone: int) -> bytes:
        if zone == 0:
            return b"\x00" * self.sb.zone_size
        self.fh.seek(self._zone_byte_offset(zone))
        data = self.fh.read(self.sb.zone_size)
        if len(data) < self.sb.zone_size:
            data += b"\x00" * (self.sb.zone_size - len(data))
        return data

    def _write_zone_raw(self, zone: int, data: bytes) -> None:
        self._require_writable()
        if zone < self.sb.firstdatazone or zone >= self.sb.total_zones:
            raise MinixFSError("Attempted to write outside data zone range: {}".format(zone))
        if len(data) < self.sb.zone_size:
            data = data + b"\x00" * (self.sb.zone_size - len(data))
        elif len(data) > self.sb.zone_size:
            data = data[: self.sb.zone_size]
        self.fh.seek(self._zone_byte_offset(zone))
        self.fh.write(data)

    def _read_indirect_ptrs(self, zone: int) -> List[int]:
        raw = self._read_zone_raw(zone)[:BLOCK_SIZE]
        fmt = "<{}{}".format(self.sb.ptrs_per_block, "I" if self.sb.version == 2 else "H")
        return list(struct.unpack(fmt, raw))

    def _write_indirect_ptrs(self, zone: int, ptrs: List[int]) -> None:
        fmt = "<{}{}".format(self.sb.ptrs_per_block, "I" if self.sb.version == 2 else "H")
        raw = struct.pack(fmt, *ptrs)
        self._write_zone_raw(zone, raw)

    def read_inode(self, ino: int) -> Inode:
        if ino < 1 or ino > self.sb.ninodes:
            raise MinixFSError("Invalid inode number: {}".format(ino))
        pos = self.inode_table_offset + (ino - 1) * self.sb.inode_size
        self.fh.seek(pos)
        raw = self.fh.read(self.sb.inode_size)
        if len(raw) < self.sb.inode_size:
            raise MinixFSError("Unexpected EOF while reading inode {}.".format(ino))

        if self.sb.version == 2:
            vals = struct.unpack(INODE_V2_FMT, raw)
            mode, nlinks, uid, gid, size, atime, mtime, ctime = vals[:8]
            zones = list(vals[8:])
            return Inode(ino, mode, nlinks, uid, gid, size, atime, mtime, ctime, zones)
        else:
            vals = struct.unpack(INODE_V1_FMT, raw)
            mode, uid, size, mtime, gid, nlinks = vals[:6]
            zones = list(vals[6:])
            return Inode(ino, mode, nlinks, uid, gid, size, mtime, mtime, mtime, zones)

    def write_inode(self, inode: Inode) -> None:
        self._require_writable()
        if inode.ino < 1 or inode.ino > self.sb.ninodes:
            raise MinixFSError("Invalid inode number: {}".format(inode.ino))
        pos = self.inode_table_offset + (inode.ino - 1) * self.sb.inode_size

        if self.sb.version == 2:
            zones = (inode.zones + [0] * 10)[:10]
            raw = struct.pack(
                INODE_V2_FMT,
                inode.mode & 0xFFFF,
                inode.nlinks & 0xFFFF,
                inode.uid & 0xFFFF,
                inode.gid & 0xFFFF,
                inode.size & 0xFFFFFFFF,
                inode.atime & 0xFFFFFFFF,
                inode.mtime & 0xFFFFFFFF,
                inode.ctime & 0xFFFFFFFF,
                *zones,
            )
        else:
            zones = (inode.zones + [0] * 9)[:9]
            raw = struct.pack(
                INODE_V1_FMT,
                inode.mode & 0xFFFF,
                inode.uid & 0xFFFF,
                inode.size & 0xFFFFFFFF,
                inode.mtime & 0xFFFFFFFF,
                inode.gid & 0xFF,
                inode.nlinks & 0xFF,
                *zones,
            )

        self.fh.seek(pos)
        self.fh.write(raw)

    def _get_file_zone(self, inode: Inode, logical_idx: int) -> int:
        """Resolves a logical file zone index to a physical zone number (0 = sparse hole)."""
        ppb = self.sb.ptrs_per_block

        if logical_idx < DIRECT_ZONES:
            return inode.zones[logical_idx]

        # Single indirect (zones[7])
        rem = logical_idx - DIRECT_ZONES
        if rem < ppb:
            ind1 = inode.zones[7]
            if ind1 == 0:
                return 0
            return self._read_indirect_ptrs(ind1)[rem]

        # Double indirect (zones[8])
        rem -= ppb
        if rem < ppb * ppb:
            ind2 = inode.zones[8]
            if ind2 == 0:
                return 0
            l1_zone = self._read_indirect_ptrs(ind2)[rem // ppb]
            if l1_zone == 0:
                return 0
            return self._read_indirect_ptrs(l1_zone)[rem % ppb]

        # Triple indirect (zones[9], v2 only)
        if self.sb.version == 2:
            rem -= ppb * ppb
            if rem < ppb * ppb * ppb:
                ind3 = inode.zones[9]
                if ind3 == 0:
                    return 0
                l2_zone = self._read_indirect_ptrs(ind3)[rem // (ppb * ppb)]
                if l2_zone == 0:
                    return 0
                l1_zone = self._read_indirect_ptrs(l2_zone)[(rem // ppb) % ppb]
                if l1_zone == 0:
                    return 0
                return self._read_indirect_ptrs(l1_zone)[rem % ppb]

        raise MinixFSError("Zone index exceeds maximum Minix FS file size.")

    def _set_file_zone(self, inode: Inode, logical_idx: int, phys_zone: int) -> None:
        """Maps a logical zone index to a physical zone, allocating indirect blocks on demand."""
        ppb = self.sb.ptrs_per_block

        if logical_idx < DIRECT_ZONES:
            inode.zones[logical_idx] = phys_zone
            return

        rem = logical_idx - DIRECT_ZONES
        if rem < ppb:
            if inode.zones[7] == 0:
                inode.zones[7] = self.alloc_zone(zero_fill=True)
            ptrs = self._read_indirect_ptrs(inode.zones[7])
            ptrs[rem] = phys_zone
            self._write_indirect_ptrs(inode.zones[7], ptrs)
            return

        rem -= ppb
        if rem < ppb * ppb:
            if inode.zones[8] == 0:
                inode.zones[8] = self.alloc_zone(zero_fill=True)
            l2_ptrs = self._read_indirect_ptrs(inode.zones[8])
            i1 = rem // ppb
            i2 = rem % ppb
            if l2_ptrs[i1] == 0:
                l2_ptrs[i1] = self.alloc_zone(zero_fill=True)
                self._write_indirect_ptrs(inode.zones[8], l2_ptrs)
            l1_ptrs = self._read_indirect_ptrs(l2_ptrs[i1])
            l1_ptrs[i2] = phys_zone
            self._write_indirect_ptrs(l2_ptrs[i1], l1_ptrs)
            return

        if self.sb.version == 2:
            rem -= ppb * ppb
            if rem < ppb * ppb * ppb:
                if inode.zones[9] == 0:
                    inode.zones[9] = self.alloc_zone(zero_fill=True)
                l3_ptrs = self._read_indirect_ptrs(inode.zones[9])
                i1 = rem // (ppb * ppb)
                i2 = (rem // ppb) % ppb
                i3 = rem % ppb
                if l3_ptrs[i1] == 0:
                    l3_ptrs[i1] = self.alloc_zone(zero_fill=True)
                    self._write_indirect_ptrs(inode.zones[9], l3_ptrs)
                l2_ptrs = self._read_indirect_ptrs(l3_ptrs[i1])
                if l2_ptrs[i2] == 0:
                    l2_ptrs[i2] = self.alloc_zone(zero_fill=True)
                    self._write_indirect_ptrs(l3_ptrs[i1], l2_ptrs)
                l1_ptrs = self._read_indirect_ptrs(l2_ptrs[i2])
                l1_ptrs[i3] = phys_zone
                self._write_indirect_ptrs(l2_ptrs[i2], l1_ptrs)
                return

        raise MinixFSError("File exceeds maximum supported size for this Minix FS.")

    def _free_indirect_recursive(self, zone: int, level: int) -> None:
        if zone == 0:
            return
        if level > 0:
            ptrs = self._read_indirect_ptrs(zone)
            for child_zone in ptrs:
                if child_zone != 0:
                    self._free_indirect_recursive(child_zone, level - 1)
        self.free_zone(zone)

    def truncate_inode(self, inode: Inode) -> None:
        self._require_writable()
        for idx in range(DIRECT_ZONES):
            if inode.zones[idx] != 0:
                self.free_zone(inode.zones[idx])
                inode.zones[idx] = 0
        if inode.zones[7] != 0:
            self._free_indirect_recursive(inode.zones[7], 1)
            inode.zones[7] = 0
        if inode.zones[8] != 0:
            self._free_indirect_recursive(inode.zones[8], 2)
            inode.zones[8] = 0
        if self.sb.version == 2 and inode.zones[9] != 0:
            self._free_indirect_recursive(inode.zones[9], 3)
            inode.zones[9] = 0
        inode.size = 0

    def read_file_data(self, inode: Inode) -> bytes:
        if inode.size == 0:
            return b""
        chunks = []
        remaining = inode.size
        zsize = self.sb.zone_size
        num_zones = (inode.size + zsize - 1) // zsize
        for z_idx in range(num_zones):
            phys_zone = self._get_file_zone(inode, z_idx)
            chunk = self._read_zone_raw(phys_zone)
            if remaining < zsize:
                chunks.append(chunk[:remaining])
            else:
                chunks.append(chunk)
            remaining -= zsize
        return b"".join(chunks)

    def write_file_data(self, inode: Inode, data: bytes) -> None:
        self._require_writable()
        if len(data) > self.sb.max_size:
            raise MinixFSError(
                "File exceeds maximum Minix FS size ({} > {} B).".format(
                    len(data), self.sb.max_size
                )
            )
        self.truncate_inode(inode)
        zsize = self.sb.zone_size
        total_len = len(data)
        num_zones = (total_len + zsize - 1) // zsize if total_len > 0 else 0

        for z_idx in range(num_zones):
            start = z_idx * zsize
            chunk = data[start : start + zsize]
            phys_zone = self.alloc_zone(zero_fill=False)
            self._write_zone_raw(phys_zone, chunk)
            self._set_file_zone(inode, z_idx, phys_zone)

        inode.size = total_len
        now = int(time.time())
        inode.mtime = now
        inode.ctime = now
        self.write_inode(inode)

    def list_dir_inode(self, dir_inode: Inode) -> List[Tuple[str, int]]:
        if not dir_inode.is_dir:
            raise MinixFSError("Inode {} is not a directory.".format(dir_inode.ino))
        raw = self.read_file_data(dir_inode)
        entry_size = self.sb.dir_entry_size
        name_len = self.sb.max_name_len
        entries: List[Tuple[str, int]] = []

        for off in range(0, len(raw) - (len(raw) % entry_size), entry_size):
            ino = struct.unpack_from("<H", raw, off)[0]
            if ino == 0:
                continue
            raw_name = raw[off + 2 : off + 2 + name_len]
            name_bytes = raw_name.split(b"\x00", 1)[0]
            name = name_bytes.decode("latin1")
            if name:
                entries.append((name, ino))
        return entries

    def lookup_in_dir(self, dir_inode: Inode, name: str) -> Optional[int]:
        for entry_name, ino in self.list_dir_inode(dir_inode):
            if entry_name == name:
                return ino
        return None

    def resolve_path(self, path: str) -> Optional[Inode]:
        norm = posixpath.normpath(path)
        if not norm.startswith("/"):
            norm = "/" + norm
        cur_inode = self.read_inode(ROOT_INO)
        if norm == "/":
            return cur_inode

        parts = [p for p in norm.split("/") if p and p != "."]
        for part in parts:
            if not cur_inode.is_dir:
                return None
            child_ino = self.lookup_in_dir(cur_inode, part)
            if child_ino is None:
                return None
            cur_inode = self.read_inode(child_ino)
        return cur_inode

    def _add_dir_entry(self, dir_inode: Inode, name: str, child_ino: int) -> None:
        self._require_writable()
        name_bytes = name.encode("latin1")
        if len(name_bytes) == 0 or len(name_bytes) > self.sb.max_name_len:
            raise MinixFSError(
                "Name '{}' exceeds the {}-character limit for this Minix FS.".format(
                    name, self.sb.max_name_len
                )
            )
        if b"/" in name_bytes or b"\x00" in name_bytes:
            raise MinixFSError("Invalid characters in filename: '{}'".format(name))

        entry_size = self.sb.dir_entry_size
        padded_name = name_bytes + b"\x00" * (self.sb.max_name_len - len(name_bytes))
        new_entry = struct.pack("<H", child_ino) + padded_name

        dir_data = bytearray(self.read_file_data(dir_inode))
        rem = len(dir_data) % entry_size
        if rem != 0:
            dir_data.extend(b"\x00" * (entry_size - rem))

        # Reuse the first deleted slot (ino == 0) before growing the directory
        inserted = False
        for off in range(0, len(dir_data), entry_size):
            slot_ino = struct.unpack_from("<H", dir_data, off)[0]
            if slot_ino == 0:
                dir_data[off : off + entry_size] = new_entry
                inserted = True
                break

        if not inserted:
            dir_data.extend(new_entry)

        self.write_file_data(dir_inode, bytes(dir_data))

    def ensure_dir(self, path: str, mode: int = 0o755, parents: bool = True) -> Inode:
        self._require_writable()
        norm = posixpath.normpath(path)
        if not norm.startswith("/"):
            norm = "/" + norm
        cur_inode = self.read_inode(ROOT_INO)
        if norm == "/":
            return cur_inode

        parts = [p for p in norm.split("/") if p and p != "."]
        for idx, part in enumerate(parts):
            child_ino = self.lookup_in_dir(cur_inode, part)
            if child_ino is not None:
                child_inode = self.read_inode(child_ino)
                if not child_inode.is_dir:
                    raise MinixFSError(
                        "Path '{}' collides with an existing non-directory file.".format(
                            "/" + "/".join(parts[: idx + 1])
                        )
                    )
                cur_inode = child_inode
            else:
                if not parents and idx < len(parts) - 1:
                    raise MinixFSError(
                        "Parent directory does not exist: '{}'".format(
                            "/" + "/".join(parts[: idx + 1])
                        )
                    )
                cur_inode = self._create_subdir(cur_inode, part, mode)
        return cur_inode

    def _create_subdir(self, parent_inode: Inode, name: str, mode: int = 0o755) -> Inode:
        self._require_writable()
        new_ino = self.alloc_inode()
        now = int(time.time())
        num_zones = 10 if self.sb.version == 2 else 9
        dir_inode = Inode(
            ino=new_ino,
            mode=stat.S_IFDIR | (mode & 0o777),
            nlinks=2,  # Parent entry + '.'
            uid=0,
            gid=0,
            size=0,
            atime=now,
            mtime=now,
            ctime=now,
            zones=[0] * num_zones,
        )

        name_len = self.sb.max_name_len
        dot = struct.pack("<H", new_ino) + b"." + b"\x00" * (name_len - 1)
        dotdot = struct.pack("<H", parent_inode.ino) + b".." + b"\x00" * (name_len - 2)
        self.write_file_data(dir_inode, dot + dotdot)

        self._add_dir_entry(parent_inode, name, new_ino)
        parent_inode.nlinks += 1  # Account for child's '..'
        self.write_inode(parent_inode)
        return dir_inode

    def put_regular_file(
        self,
        path: str,
        data: bytes,
        mode: int = 0o644,
        mtime: Optional[int] = None,
        create_parents: bool = False,
    ) -> Inode:
        self._require_writable()
        norm = posixpath.normpath(path)
        if not norm.startswith("/"):
            norm = "/" + norm
        parent_path, filename = posixpath.split(norm)
        if not filename or filename in (".", ".."):
            raise MinixFSError("Invalid destination filename: '{}'".format(path))

        parent_inode = self.resolve_path(parent_path)
        if parent_inode is None:
            if create_parents:
                parent_inode = self.ensure_dir(parent_path, mode=0o755, parents=True)
            else:
                raise MinixFSError("Destination directory does not exist: '{}'".format(parent_path))
        if not parent_inode.is_dir:
            raise MinixFSError("Parent path is not a directory: '{}'".format(parent_path))

        existing_ino = self.lookup_in_dir(parent_inode, filename)
        now = int(time.time())
        ts = int(mtime) if mtime is not None else now
        ts = max(0, min(ts, 0xFFFFFFFF))

        if existing_ino is not None:
            inode = self.read_inode(existing_ino)
            if inode.is_dir:
                raise MinixFSError(
                    "Cannot overwrite directory '{}' with a regular file.".format(norm)
                )
            inode.mode = stat.S_IFREG | (mode & 0o777)
            self.write_file_data(inode, data)
            inode.mtime = ts
            inode.atime = ts
            self.write_inode(inode)
            return inode

        new_ino = self.alloc_inode()
        num_zones = 10 if self.sb.version == 2 else 9
        inode = Inode(
            ino=new_ino,
            mode=stat.S_IFREG | (mode & 0o777),
            nlinks=1,
            uid=0,
            gid=0,
            size=0,
            atime=ts,
            mtime=ts,
            ctime=now,
            zones=[0] * num_zones,
        )
        self.write_file_data(inode, data)
        inode.mtime = ts
        inode.atime = ts
        self.write_inode(inode)
        self._add_dir_entry(parent_inode, filename, new_ino)
        return inode

    def put_symlink(
        self,
        path: str,
        target: str,
        create_parents: bool = False,
    ) -> Inode:
        self._require_writable()
        norm = posixpath.normpath(path)
        if not norm.startswith("/"):
            norm = "/" + norm
        parent_path, filename = posixpath.split(norm)
        if not filename or filename in (".", ".."):
            raise MinixFSError("Invalid symlink name: '{}'".format(path))

        parent_inode = self.resolve_path(parent_path)
        if parent_inode is None:
            if create_parents:
                parent_inode = self.ensure_dir(parent_path, mode=0o755, parents=True)
            else:
                raise MinixFSError("Destination directory does not exist: '{}'".format(parent_path))

        target_bytes = target.encode("latin1")
        existing_ino = self.lookup_in_dir(parent_inode, filename)
        now = int(time.time())

        if existing_ino is not None:
            inode = self.read_inode(existing_ino)
            if inode.is_dir:
                raise MinixFSError("Cannot overwrite directory '{}' with a symlink.".format(norm))
            inode.mode = stat.S_IFLNK | 0o777
            self.write_file_data(inode, target_bytes)
            return inode

        new_ino = self.alloc_inode()
        num_zones = 10 if self.sb.version == 2 else 9
        inode = Inode(
            ino=new_ino,
            mode=stat.S_IFLNK | 0o777,
            nlinks=1,
            uid=0,
            gid=0,
            size=0,
            atime=now,
            mtime=now,
            ctime=now,
            zones=[0] * num_zones,
        )
        self.write_file_data(inode, target_bytes)
        self._add_dir_entry(parent_inode, filename, new_ino)
        return inode


def _try_parse_superblock(fh: BinaryIO, img_size: int, offset: int) -> Optional[SuperBlock]:
    if offset < 0 or offset + SUPERBLOCK_OFFSET + BLOCK_SIZE > img_size:
        return None
    fh.seek(offset + SUPERBLOCK_OFFSET)
    raw = fh.read(BLOCK_SIZE)
    try:
        sb = SuperBlock.parse(raw)
    except MinixFSError:
        return None
    inode_blocks = (sb.ninodes * sb.inode_size + BLOCK_SIZE - 1) // BLOCK_SIZE
    min_meta_end = offset + (2 + sb.imap_blocks + sb.zmap_blocks + inode_blocks) * BLOCK_SIZE
    if min_meta_end > img_size:
        return None
    return sb


def _parse_mbr_entries(sector: bytes) -> List[Tuple[int, int, int, int]]:
    """Returns (index, sys_id, lba_start, lba_size) for non-empty MBR partition table entries."""
    if len(sector) < SECTOR_SIZE:
        return []
    sig = struct.unpack_from("<H", sector, MBR_SIGNATURE_OFFSET)[0]
    if sig != MBR_SIGNATURE:
        return []
    entries = []
    for idx in range(4):
        entry_off = MBR_PART_TABLE_OFFSET + idx * 16
        _, _, sys_id, _, lba_start, lba_size = struct.unpack_from("<B3sB3sII", sector, entry_off)
        if sys_id != 0 and lba_size > 0:
            entries.append((idx, sys_id, lba_start, lba_size))
    return entries


def discover_minix_partitions(fh: BinaryIO) -> List[PartitionInfo]:
    """Scans MBR primary partitions, Minix subpartitions (pXsY), and raw offset 0."""
    fh.seek(0, os.SEEK_END)
    img_size = fh.tell()

    by_offset: Dict[int, PartitionInfo] = {}

    def register(part: PartitionInfo) -> None:
        # Prefer more specific subpartition labels (pXsY) when offsets overlap
        prev = by_offset.get(part.offset)
        if prev is None or (prev.sub_idx is None and part.sub_idx is not None):
            by_offset[part.offset] = part

    fh.seek(0)
    mbr_entries = _parse_mbr_entries(fh.read(SECTOR_SIZE))

    for p_idx, sys_id, p_lba, p_size in mbr_entries:
        p_off = p_lba * SECTOR_SIZE
        if p_off >= img_size:
            continue

        if sys_id in MINIX_PART_TYPES:
            fh.seek(p_off)
            sub_entries = _parse_mbr_entries(fh.read(SECTOR_SIZE))
            for s_idx, s_type, s_lba, s_size in sub_entries:
                if s_type not in MINIX_PART_TYPES:
                    continue
                # Minix 2.0.3 stores absolute LBAs in subpartition tables; fall back to relative
                abs_off = s_lba * SECTOR_SIZE
                sb = _try_parse_superblock(fh, img_size, abs_off)
                if sb is not None:
                    register(
                        PartitionInfo(
                            label="p{}s{}".format(p_idx, s_idx),
                            offset=abs_off,
                            size_bytes=s_size * SECTOR_SIZE,
                            sb=sb,
                            mbr_idx=p_idx,
                            sub_idx=s_idx,
                        )
                    )
                else:
                    rel_off = (p_lba + s_lba) * SECTOR_SIZE
                    if rel_off != abs_off:
                        sb_rel = _try_parse_superblock(fh, img_size, rel_off)
                        if sb_rel is not None:
                            register(
                                PartitionInfo(
                                    label="p{}s{}".format(p_idx, s_idx),
                                    offset=rel_off,
                                    size_bytes=s_size * SECTOR_SIZE,
                                    sb=sb_rel,
                                    mbr_idx=p_idx,
                                    sub_idx=s_idx,
                                )
                            )

        sb_direct = _try_parse_superblock(fh, img_size, p_off)
        if sb_direct is not None:
            register(
                PartitionInfo(
                    label="p{}".format(p_idx),
                    offset=p_off,
                    size_bytes=p_size * SECTOR_SIZE,
                    sb=sb_direct,
                    mbr_idx=p_idx,
                    sub_idx=None,
                )
            )

    if not by_offset:
        sb_raw = _try_parse_superblock(fh, img_size, 0)
        if sb_raw is not None:
            register(PartitionInfo(label="raw", offset=0, size_bytes=img_size, sb=sb_raw))

    return sorted(by_offset.values(), key=lambda p: p.offset)


def _read_root_dir_names(fh: BinaryIO, offset: int) -> Set[str]:
    try:
        fs = MinixFS(fh, offset, writable=False)
        root = fs.read_inode(ROOT_INO)
        return {name for name, _ in fs.list_dir_inode(root)}
    except MinixFSError:
        return set()


def _parse_fstab_usr_target(fh: BinaryIO, root_offset: int) -> Optional[Tuple[Optional[int], Optional[int]]]:
    """Parses Minix 2.0.3 /etc/fstab (e.g. 'usr=/dev/c0d0p0s2') for the /usr partition indices."""
    try:
        fs = MinixFS(fh, root_offset, writable=False)
        inode = fs.resolve_path("/etc/fstab")
        if inode is None or not inode.is_reg:
            return None
        text = fs.read_file_data(inode).decode("latin1", errors="ignore")
    except MinixFSError:
        return None

    m_sub = re.search(r"^\s*usr\s*=\s*/dev/\S*?p(\d+)s(\d+)", text, re.MULTILINE)
    if m_sub:
        return (int(m_sub.group(1)), int(m_sub.group(2)))
    m_prim = re.search(r"^\s*usr\s*=\s*/dev/\S*?p(\d+)\b", text, re.MULTILINE)
    if m_prim:
        return (int(m_prim.group(1)), None)
    return None


class MinixVFS:
    """Routes Minix system paths transparently between the '/' and '/usr' partitions."""

    def __init__(
        self,
        image_path: str,
        writable: bool = False,
        root_offset: Optional[int] = None,
        usr_offset: Optional[int] = None,
    ) -> None:
        self.image_path = image_path
        self.writable = writable
        mode = "r+b" if writable else "rb"
        self.fh: BinaryIO = open(image_path, mode)
        self.partitions: List[PartitionInfo] = []
        self.mounts: Dict[str, MinixFS] = {}
        self.mount_info: Dict[str, Optional[PartitionInfo]] = {"/": None, "/usr": None}

        try:
            self._init_mounts(root_offset, usr_offset)
        except Exception:
            self.fh.close()
            raise

    def _init_mounts(
        self,
        forced_root_offset: Optional[int],
        forced_usr_offset: Optional[int],
    ) -> None:
        self.partitions = discover_minix_partitions(self.fh)

        root_part: Optional[PartitionInfo] = None
        usr_part: Optional[PartitionInfo] = None

        if forced_root_offset is not None:
            self.mounts["/"] = MinixFS(self.fh, forced_root_offset, writable=self.writable)
            for p in self.partitions:
                if p.offset == forced_root_offset:
                    root_part = p
                    break
            if root_part is None:
                root_part = PartitionInfo(
                    label="manual",
                    offset=forced_root_offset,
                    size_bytes=self.mounts["/"].sb.total_zones * self.mounts["/"].sb.zone_size,
                    sb=self.mounts["/"].sb,
                )
        else:
            if not self.partitions:
                raise MinixFSError(
                    "No Minix FS partitions found in image '{}'.".format(self.image_path)
                )
            part_names = {p.offset: _read_root_dir_names(self.fh, p.offset) for p in self.partitions}

            def root_score(p: PartitionInfo) -> Tuple[int, int, int]:
                names = part_names[p.offset]
                score = 0
                if "etc" in names:
                    score += 5
                if "dev" in names:
                    score += 4
                if "usr" in names:
                    score += 3
                if "bin" in names:
                    score += 1
                if "sbin" in names or "boot" in names or "minix" in names:
                    score += 2
                # Prefer s0, the default Minix 2.0.3 root subpartition
                is_s0 = 1 if p.sub_idx == 0 else 0
                return (score, is_s0, -p.offset)

            root_part = max(self.partitions, key=root_score)
            self.mounts["/"] = MinixFS(self.fh, root_part.offset, writable=self.writable)

        self.mount_info["/"] = root_part

        if forced_usr_offset is not None:
            self.mounts["/usr"] = MinixFS(self.fh, forced_usr_offset, writable=self.writable)
            for p in self.partitions:
                if p.offset == forced_usr_offset:
                    usr_part = p
                    break
            if usr_part is None:
                usr_part = PartitionInfo(
                    label="manual",
                    offset=forced_usr_offset,
                    size_bytes=self.mounts["/usr"].sb.total_zones * self.mounts["/usr"].sb.zone_size,
                    sb=self.mounts["/usr"].sb,
                )
        else:
            candidates = [p for p in self.partitions if p.offset != root_part.offset]
            if candidates:
                fstab_target = _parse_fstab_usr_target(self.fh, root_part.offset)
                if fstab_target is not None:
                    t_mbr, t_sub = fstab_target
                    for p in candidates:
                        if p.mbr_idx == t_mbr and p.sub_idx == t_sub:
                            usr_part = p
                            break

                if usr_part is None:
                    part_names = {p.offset: _read_root_dir_names(self.fh, p.offset) for p in candidates}

                    def usr_score(p: PartitionInfo) -> Tuple[int, int, int]:
                        names = part_names[p.offset]
                        score = 0
                        for marker in ("include", "lib", "src", "man", "adm", "local", "bin"):
                            if marker in names:
                                score += 2
                        if "etc" in names and "dev" in names:
                            score -= 5
                        # Prefer s2, the default Minix 2.0.3 /usr subpartition
                        is_s2 = 1 if p.sub_idx == 2 else 0
                        return (score, is_s2, p.sb.total_zones)

                    best = max(candidates, key=usr_score)
                    root_names = _read_root_dir_names(self.fh, root_part.offset)
                    if usr_score(best)[0] > 0 or ("usr" in root_names and best.sub_idx in (1, 2)):
                        usr_part = best

            if usr_part is not None:
                self.mounts["/usr"] = MinixFS(self.fh, usr_part.offset, writable=self.writable)

        self.mount_info["/usr"] = usr_part

    def close(self) -> None:
        try:
            for fs in self.mounts.values():
                fs.flush()
            if self.writable:
                os.fsync(self.fh.fileno())
        finally:
            self.fh.close()

    def __enter__(self) -> "MinixVFS":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def normalize_path(self, path: str) -> str:
        if not path:
            return "/"
        norm = posixpath.normpath(path)
        if not norm.startswith("/"):
            norm = "/" + norm
        return norm

    def resolve_mount(self, minix_path: str) -> Tuple[MinixFS, str, str]:
        """Returns (MinixFS, partition-relative path, mountpoint) for a system path."""
        norm = self.normalize_path(minix_path)
        if "/usr" in self.mounts and (norm == "/usr" or norm.startswith("/usr/")):
            internal = norm[len("/usr") :]
            if not internal:
                internal = "/"
            return self.mounts["/usr"], internal, "/usr"
        return self.mounts["/"], norm, "/"

    def stat_path(self, minix_path: str) -> Optional[Inode]:
        fs, internal, _ = self.resolve_mount(minix_path)
        return fs.resolve_path(internal)

    def list_dir(self, minix_path: str) -> List[Tuple[str, Inode]]:
        norm = self.normalize_path(minix_path)
        fs, internal, _ = self.resolve_mount(norm)
        dir_inode = fs.resolve_path(internal)
        if dir_inode is None:
            raise MinixFSError("Path does not exist in Minix image: '{}'".format(norm))
        if not dir_inode.is_dir:
            raise MinixFSError("Path is not a directory: '{}'".format(norm))

        results: List[Tuple[str, Inode]] = []
        seen_names: Set[str] = set()
        for name, ino in fs.list_dir_inode(dir_inode):
            if name in (".", ".."):
                continue
            child_full = posixpath.join(norm, name)
            # Cross mount boundary into /usr when listing '/'
            if child_full == "/usr" and "/usr" in self.mounts:
                child_inode = self.mounts["/usr"].read_inode(ROOT_INO)
            else:
                child_inode = fs.read_inode(ino)
            results.append((name, child_inode))
            seen_names.add(name)

        if norm == "/" and "/usr" in self.mounts and "usr" not in seen_names:
            results.append(("usr", self.mounts["/usr"].read_inode(ROOT_INO)))

        return sorted(results, key=lambda item: item[0])

    def read_file(self, minix_path: str) -> bytes:
        fs, internal, _ = self.resolve_mount(minix_path)
        inode = fs.resolve_path(internal)
        if inode is None:
            raise MinixFSError("File does not exist in Minix image: '{}'".format(minix_path))
        if inode.is_dir:
            raise MinixFSError("Path is a directory, not a file: '{}'".format(minix_path))
        return fs.read_file_data(inode)

    def ensure_dir(self, minix_path: str, mode: int = 0o755, parents: bool = True) -> Inode:
        fs, internal, _ = self.resolve_mount(minix_path)
        return fs.ensure_dir(internal, mode=mode, parents=parents)

    def write_file(
        self,
        minix_path: str,
        data: bytes,
        mode: int = 0o644,
        mtime: Optional[int] = None,
        create_parents: bool = False,
    ) -> Inode:
        fs, internal, _ = self.resolve_mount(minix_path)
        return fs.put_regular_file(
            internal,
            data,
            mode=mode,
            mtime=mtime,
            create_parents=create_parents,
        )

    def write_symlink(
        self,
        minix_path: str,
        target: str,
        create_parents: bool = False,
    ) -> Inode:
        fs, internal, _ = self.resolve_mount(minix_path)
        return fs.put_symlink(internal, target, create_parents=create_parents)


def _format_mode(mode: int) -> str:
    return stat.filemode(mode)


def copy_host_to_minix(
    vfs: MinixVFS,
    host_src: str,
    minix_dst: str,
    create_parents: bool = False,
    follow_symlinks: bool = False,
    verbose: bool = False,
) -> int:
    if not os.path.lexists(host_src):
        raise MinixFSError("Host source path does not exist: '{}'".format(host_src))

    dst_has_trailing_slash = minix_dst.endswith("/") and minix_dst != "/"
    dst_norm = vfs.normalize_path(minix_dst)

    src_is_link = os.path.islink(host_src) and not follow_symlinks
    src_is_dir = (not src_is_link) and os.path.isdir(host_src)

    if src_is_dir:
        if dst_has_trailing_slash:
            base_name = os.path.basename(os.path.normpath(host_src))
            target_root = posixpath.join(dst_norm, base_name)
        else:
            target_root = dst_norm
        return _copy_dir_host_to_minix(
            vfs,
            host_src,
            target_root,
            create_parents=True,
            follow_symlinks=follow_symlinks,
            verbose=verbose,
        )

    existing_dst = vfs.stat_path(dst_norm)
    if dst_has_trailing_slash or (existing_dst is not None and existing_dst.is_dir):
        target_path = posixpath.join(dst_norm, os.path.basename(host_src))
    else:
        target_path = dst_norm

    _copy_single_host_to_minix(
        vfs,
        host_src,
        target_path,
        create_parents=create_parents,
        follow_symlinks=follow_symlinks,
        verbose=verbose,
    )
    return 1


def _copy_single_host_to_minix(
    vfs: MinixVFS,
    host_path: str,
    minix_path: str,
    create_parents: bool,
    follow_symlinks: bool,
    verbose: bool,
) -> None:
    if os.path.islink(host_path) and not follow_symlinks:
        link_target = os.readlink(host_path)
        vfs.write_symlink(minix_path, link_target, create_parents=create_parents)
        if verbose:
            _, _, mnt = vfs.resolve_mount(minix_path)
            print("[put -> {}] {} -> {} (symlink -> {})".format(mnt, host_path, minix_path, link_target))
        return

    st = os.stat(host_path)
    if not stat.S_ISREG(st.st_mode):
        print(
            "Warning: skipping special host file: '{}'".format(host_path),
            file=sys.stderr,
        )
        return

    with open(host_path, "rb") as src_f:
        data = src_f.read()

    vfs.write_file(
        minix_path,
        data,
        mode=st.st_mode & 0o777,
        mtime=int(st.st_mtime),
        create_parents=create_parents,
    )
    if verbose:
        _, _, mnt = vfs.resolve_mount(minix_path)
        print("[put -> {}] {} -> {} ({} B)".format(mnt, host_path, minix_path, len(data)))


def _copy_dir_host_to_minix(
    vfs: MinixVFS,
    host_dir: str,
    minix_dir: str,
    create_parents: bool,
    follow_symlinks: bool,
    verbose: bool,
) -> int:
    st = os.stat(host_dir)
    vfs.ensure_dir(minix_dir, mode=st.st_mode & 0o777, parents=create_parents)
    if verbose:
        _, _, mnt = vfs.resolve_mount(minix_dir)
        print("[mkdir -> {}] {}".format(mnt, minix_dir))

    copied = 0
    for entry in sorted(os.listdir(host_dir)):
        src_child = os.path.join(host_dir, entry)
        dst_child = posixpath.join(minix_dir, entry)

        if os.path.islink(src_child) and not follow_symlinks:
            _copy_single_host_to_minix(
                vfs, src_child, dst_child, create_parents=True, follow_symlinks=False, verbose=verbose
            )
            copied += 1
        elif os.path.isdir(src_child):
            copied += _copy_dir_host_to_minix(
                vfs, src_child, dst_child, create_parents=True, follow_symlinks=follow_symlinks, verbose=verbose
            )
        else:
            _copy_single_host_to_minix(
                vfs,
                src_child,
                dst_child,
                create_parents=True,
                follow_symlinks=follow_symlinks,
                verbose=verbose,
            )
            copied += 1
    return copied


def copy_minix_to_host(
    vfs: MinixVFS,
    minix_src: str,
    host_dst: str,
    verbose: bool = False,
) -> int:
    src_norm = vfs.normalize_path(minix_src)
    src_inode = vfs.stat_path(src_norm)
    if src_inode is None:
        raise MinixFSError("Source path does not exist in Minix image: '{}'".format(src_norm))

    dst_has_trailing_slash = host_dst.endswith(os.sep) or host_dst.endswith("/")

    if src_inode.is_dir:
        if dst_has_trailing_slash and src_norm != "/":
            target_root = os.path.join(host_dst, posixpath.basename(src_norm))
        else:
            target_root = host_dst
        return _copy_dir_minix_to_host(vfs, src_norm, src_inode, target_root, verbose=verbose)

    if dst_has_trailing_slash or os.path.isdir(host_dst):
        os.makedirs(host_dst, exist_ok=True)
        target_path = os.path.join(host_dst, posixpath.basename(src_norm))
    else:
        parent = os.path.dirname(os.path.abspath(host_dst))
        if parent and not os.path.exists(parent):
            raise MinixFSError("Host destination directory does not exist: '{}'".format(parent))
        target_path = host_dst

    _copy_single_minix_to_host(vfs, src_norm, src_inode, target_path, verbose=verbose)
    return 1


def _copy_single_minix_to_host(
    vfs: MinixVFS,
    minix_path: str,
    inode: Inode,
    host_path: str,
    verbose: bool,
) -> None:
    if inode.is_lnk:
        target = vfs.read_file(minix_path).decode("latin1")
        if os.path.lexists(host_path):
            os.unlink(host_path)
        os.symlink(target, host_path)
        if verbose:
            _, _, mnt = vfs.resolve_mount(minix_path)
            print("[get <- {}] {} -> {} (symlink -> {})".format(mnt, minix_path, host_path, target))
        return

    if not inode.is_reg:
        print(
            "Warning: skipping special Minix FS file: '{}' (mode={})".format(
                minix_path, _format_mode(inode.mode)
            ),
            file=sys.stderr,
        )
        return

    data = vfs.read_file(minix_path)
    with open(host_path, "wb") as dst_f:
        dst_f.write(data)
    try:
        os.chmod(host_path, inode.mode & 0o777)
        if inode.mtime > 0:
            atime = inode.atime if inode.atime > 0 else inode.mtime
            os.utime(host_path, (atime, inode.mtime))
    except OSError:
        pass

    if verbose:
        _, _, mnt = vfs.resolve_mount(minix_path)
        print("[get <- {}] {} -> {} ({} B)".format(mnt, minix_path, host_path, len(data)))


def _copy_dir_minix_to_host(
    vfs: MinixVFS,
    minix_dir: str,
    dir_inode: Inode,
    host_dir: str,
    verbose: bool,
) -> int:
    os.makedirs(host_dir, exist_ok=True)
    if verbose:
        _, _, mnt = vfs.resolve_mount(minix_dir)
        print("[mkdir <- {}] {}".format(mnt, host_dir))

    copied = 0
    for name, child_inode in vfs.list_dir(minix_dir):
        child_minix = posixpath.join(minix_dir, name)
        child_host = os.path.join(host_dir, name)
        if child_inode.is_dir:
            copied += _copy_dir_minix_to_host(vfs, child_minix, child_inode, child_host, verbose=verbose)
        else:
            _copy_single_minix_to_host(vfs, child_minix, child_inode, child_host, verbose=verbose)
            copied += 1

    try:
        os.chmod(host_dir, (dir_inode.mode & 0o777) | 0o700)
    except OSError:
        pass
    return copied


def cmd_ls(vfs: MinixVFS, minix_path: str) -> None:
    norm = vfs.normalize_path(minix_path)
    inode = vfs.stat_path(norm)
    if inode is None:
        raise MinixFSError("Path does not exist: '{}'".format(norm))

    if not inode.is_dir:
        print(
            "{} {:3d} {:5d} {:5d} {:10d} {}".format(
                _format_mode(inode.mode),
                inode.nlinks,
                inode.uid,
                inode.gid,
                inode.size,
                norm,
            )
        )
        return

    for name, child in vfs.list_dir(norm):
        suffix = "/" if child.is_dir else ""
        if child.is_lnk:
            target = vfs.read_file(posixpath.join(norm, name)).decode("latin1")
            suffix = " -> {}".format(target)
        print(
            "{} {:3d} {:5d} {:5d} {:10d} {}{}".format(
                _format_mode(child.mode),
                child.nlinks,
                child.uid,
                child.gid,
                child.size,
                name,
                suffix,
            )
        )


def cmd_info(vfs: MinixVFS) -> None:
    print("Image: {}".format(vfs.image_path))
    print("Detected Minix FS partitions ({}):".format(len(vfs.partitions)))
    for p in vfs.partitions:
        fs = MinixFS(vfs.fh, p.offset, writable=False)
        free_kb = (fs.count_free_zones() * p.sb.zone_size) // 1024
        total_kb = (p.sb.total_zones * p.sb.zone_size) // 1024
        role = ""
        if vfs.mount_info["/"] and vfs.mount_info["/"].offset == p.offset:
            role = " [mounted as /]"
        elif vfs.mount_info["/usr"] and vfs.mount_info["/usr"].offset == p.offset:
            role = " [mounted as /usr]"
        print(
            "  - {:6s} offset={:<10d} (0x{:08x})  Minix v{} ({}B names)  "
            "size={} KiB  free={} KiB  free_inodes={}/{}{}".format(
                p.label,
                p.offset,
                p.offset,
                p.sb.version,
                p.sb.max_name_len,
                total_kb,
                free_kb,
                fs.count_free_inodes(),
                p.sb.ninodes,
                role,
            )
        )

    print("\nActive mount points:")
    for mnt in ("/", "/usr"):
        info = vfs.mount_info.get(mnt)
        if info is not None:
            print("  {:4s} -> {} (offset {} B)".format(mnt, info.label, info.offset))
        else:
            print("  {:4s} -> no separate partition (uses /)".format(mnt))


def _parse_int_offset(val: str) -> int:
    try:
        num = int(val, 0)
        if num < 0:
            raise ValueError
        return num
    except ValueError:
        raise argparse.ArgumentTypeError("Offset must be a non-negative integer: '{}'".format(val))


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--root-offset",
        type=_parse_int_offset,
        default=None,
        help="Manually override byte offset of the '/' partition (e.g. 32256 or 0x7e00).",
    )
    common.add_argument(
        "--usr-offset",
        type=_parse_int_offset,
        default=None,
        help="Manually override byte offset of the '/usr' partition.",
    )
    common.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Print each copied path and its resolved partition.",
    )

    parser = argparse.ArgumentParser(
        prog="minixcp.py",
        description=(
            "CLI utility for copying files and directories (recursively) between host "
            "and a Minix 2.0.3 disk image (Minix FS v2/v1) with automatic '/' and '/usr' "
            "partition offset detection."
        ),
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    p_put = subparsers.add_parser(
        "put",
        parents=[common],
        help="Copy a file or directory (recursively) from host to Minix image.",
    )
    p_put.add_argument("image", help="Path to the disk image file (.img).")
    p_put.add_argument("src", help="Source file or directory path on host.")
    p_put.add_argument("dst", help="Destination path in Minix (e.g. /etc/rc or /usr/src/mydir).")
    p_put.add_argument(
        "-r",
        "-R",
        "--recursive",
        action="store_true",
        help="Directories are copied recursively by default (accepted for convenience).",
    )
    p_put.add_argument(
        "-p",
        "--parents",
        action="store_true",
        help="Create missing parent directories when copying a single file.",
    )
    p_put.add_argument(
        "-L",
        "--follow-symlinks",
        action="store_true",
        help="Copy symlink target contents instead of symlinks themselves.",
    )

    p_get = subparsers.add_parser(
        "get",
        parents=[common],
        help="Copy a file or directory (recursively) from Minix image to host.",
    )
    p_get.add_argument("image", help="Path to the disk image file (.img).")
    p_get.add_argument("src", help="Source path in Minix (e.g. /etc/fstab or /usr/src/kernel).")
    p_get.add_argument("dst", help="Destination file or directory path on host.")
    p_get.add_argument(
        "-r",
        "-R",
        "--recursive",
        action="store_true",
        help="Directories are copied recursively by default (accepted for convenience).",
    )

    p_ls = subparsers.add_parser(
        "ls",
        parents=[common],
        help="List directory contents inside the Minix image.",
    )
    p_ls.add_argument("image", help="Path to the disk image file (.img).")
    p_ls.add_argument("path", nargs="?", default="/", help="Path in Minix (default: '/').")

    p_info = subparsers.add_parser(
        "info",
        parents=[common],
        help="Show detected partitions, offsets, Minix FS version, and free space.",
    )
    p_info.add_argument("image", help="Path to the disk image file (.img).")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not os.path.isfile(args.image):
        print("Error: image file does not exist: '{}'".format(args.image), file=sys.stderr)
        return 1

    writable = args.command == "put"

    try:
        with MinixVFS(
            args.image,
            writable=writable,
            root_offset=args.root_offset,
            usr_offset=args.usr_offset,
        ) as vfs:
            if args.command == "info":
                cmd_info(vfs)
            elif args.command == "ls":
                cmd_ls(vfs, args.path)
            elif args.command == "put":
                count = copy_host_to_minix(
                    vfs,
                    args.src,
                    args.dst,
                    create_parents=args.parents,
                    follow_symlinks=args.follow_symlinks,
                    verbose=args.verbose,
                )
                if args.verbose:
                    print("Done (wrote {} item(s)).".format(count))
            elif args.command == "get":
                count = copy_minix_to_host(
                    vfs,
                    args.src,
                    args.dst,
                    verbose=args.verbose,
                )
                if args.verbose:
                    print("Done (read {} item(s)).".format(count))
    except MinixFSError as exc:
        print("Minix FS error: {}".format(exc), file=sys.stderr)
        return 1
    except OSError as exc:
        print("I/O error: {}".format(exc), file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())