"""Structural decryptor for Azure Promilia global-metadata.dat.

Instead of hardcoding the per-build obfuscation table, this locates the
DecryptChunk routine inside the shipped GameAssembly.dll and emulates it.
Point it at a new game build's DLL and it re-derives the decryption itself.

    decrypt.py <GameAssembly.dll> <global-metadata.dat> <out.dat>

Requires: pefile, unicorn  (pip install pefile unicorn)
"""

import bisect
import os
import struct
import sys

import pefile
from unicorn import (
    UC_ARCH_X86,
    UC_HOOK_MEM_FETCH_UNMAPPED,
    UC_HOOK_MEM_READ_UNMAPPED,
    UC_HOOK_MEM_WRITE_UNMAPPED,
    UC_MODE_64,
    UC_PROT_ALL,
    Uc,
    UcError,
)
from unicorn.x86_const import (
    UC_X86_REG_R8,
    UC_X86_REG_R9,
    UC_X86_REG_RCX,
    UC_X86_REG_RDX,
    UC_X86_REG_RSP,
)

PAGE = 0x1000
METADATA_MAGIC = 0x1357FEDA
WRAPPER_SIGNATURE = b"CODEPHIL"
IL2CPP_MAGIC = 0xFAB11BAF
BYTECODE_OFFSET = 0x108
BYTECODE_SIZE = 64
KEY_OFFSET = 8
KEY_SIZE = 256
CHUNK_SIZE = 64

# Scratch regions, kept clear of the mapped image.
STACK_BASE = 0x10_000_000
STACK_SIZE = 0x100000
RET_SENTINEL = 0x5_000_000
BC_ADDR = 0x6_000_000
KEY_ADDR = 0x6_010_000
CHUNK_ADDR = 0x6_020_000


class Image:
    def __init__(self, path):
        self.pe = pefile.PE(path)
        self.base = self.pe.OPTIONAL_HEADER.ImageBase
        self.raw = open(path, "rb").read()
        self.pe.parse_data_directories(
            directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_EXCEPTION"]]
        )
        self.runtime_funcs = {
            e.struct.BeginAddress: e.struct.UnwindData
            for e in self.pe.DIRECTORY_ENTRY_EXCEPTION
        }
        self.func_begins = sorted(self.runtime_funcs)

    def section(self, name):
        for s in self.pe.sections:
            if s.Name.rstrip(b"\0") == name:
                return s
        raise KeyError(name)

    def rva_to_off(self, rva):
        for s in self.pe.sections:
            vsize = max(s.Misc_VirtualSize, s.SizeOfRawData)
            if s.VirtualAddress <= rva < s.VirtualAddress + vsize:
                return s.PointerToRawData + (rva - s.VirtualAddress)
        return None

    def primary_entry(self, rva):
        """Resolve the primary function entry for any address, following the
        chained-unwind info that MSVC emits for multi-region functions."""
        begin = self.func_begins[bisect.bisect_right(self.func_begins, rva) - 1]
        for _ in range(16):
            unwind = self.runtime_funcs.get(begin)
            if unwind is None:
                return begin
            o = self.rva_to_off(unwind)
            flags = self.raw[o] >> 3
            code_count = self.raw[o + 2]
            if not (flags & 0x4):  # UNW_FLAG_CHAININFO
                return begin
            chain = o + 4 + ((code_count + 1) & ~1) * 2
            begin = struct.unpack("<I", self.raw[chain : chain + 4])[0]
        return begin


def candidate_dispatchers(img):
    """Find image-base-relative jump-table dispatchers: `lea r64, [rip+d]`
    resolving to the image base followed closely by `jmp rax`. This is the
    structural shape of the obfuscated 256-way switch, independent of the
    randomized constants."""
    text = img.section(b".text")
    text_va = img.base + text.VirtualAddress
    blob = img.raw[text.PointerToRawData : text.PointerToRawData + text.SizeOfRawData]
    results = []
    i = 0
    while True:
        j = blob.find(b"\x8d", i)
        if j < 0 or j + 6 > len(blob):
            break
        i = j + 1
        if j == 0 or not (0x48 <= blob[j - 1] <= 0x4F):
            continue
        if (blob[j + 1] & 0xC7) != 0x05:  # mod=00, rm=101 (rip-relative)
            continue
        disp = struct.unpack("<i", blob[j + 2 : j + 6])[0]
        insn_va = text_va + (j - 1)
        if insn_va + 7 + disp != img.base:
            continue
        if b"\xff\xe0" in blob[j + 6 : j + 6 + 0x18]:  # jmp rax
            results.append(insn_va + 1)  # address of the lea's opcode byte
    return results


class Emulator:
    def __init__(self, img):
        self.img = img
        self.uc = Uc(UC_ARCH_X86, UC_MODE_64)
        for name in (b".text", b".rdata"):
            self._map_section(img.section(name))
        self.uc.mem_map(STACK_BASE, STACK_SIZE)
        self.rsp = STACK_BASE + STACK_SIZE // 2
        self.uc.mem_map(RET_SENTINEL, PAGE)
        for addr in (BC_ADDR, KEY_ADDR, CHUNK_ADDR):
            self.uc.mem_map(addr, PAGE)
        self.uc.hook_add(
            UC_HOOK_MEM_READ_UNMAPPED
            | UC_HOOK_MEM_WRITE_UNMAPPED
            | UC_HOOK_MEM_FETCH_UNMAPPED,
            lambda *_: False,  # abort emulation on any stray access
        )

    def _map_section(self, s):
        va = self.img.base + s.VirtualAddress
        vsize = max(s.Misc_VirtualSize, s.SizeOfRawData)
        self.uc.mem_map(va, (vsize + PAGE - 1) & ~(PAGE - 1), UC_PROT_ALL)
        data = self.img.raw[s.PointerToRawData : s.PointerToRawData + s.SizeOfRawData]
        self.uc.mem_write(va, data)

    def decrypt_chunk(self, func, bytecode, key, chunk, count=0):
        uc = self.uc
        uc.mem_write(BC_ADDR, bytes(bytecode))
        uc.mem_write(KEY_ADDR, bytes(key))
        uc.mem_write(CHUNK_ADDR, bytes(chunk))
        uc.reg_write(UC_X86_REG_RSP, self.rsp)
        uc.mem_write(self.rsp, struct.pack("<Q", RET_SENTINEL))
        uc.mem_write(self.rsp + 0x28, struct.pack("<Q", len(chunk)))  # 5th arg: size
        uc.reg_write(UC_X86_REG_RCX, BC_ADDR)
        uc.reg_write(UC_X86_REG_RDX, len(bytecode))
        uc.reg_write(UC_X86_REG_R8, KEY_ADDR)
        uc.reg_write(UC_X86_REG_R9, CHUNK_ADDR)
        uc.emu_start(func, RET_SENTINEL, count=count)
        return bytes(uc.mem_read(CHUNK_ADDR, len(chunk)))


def parse_container(data):
    if len(data) < 8:
        raise ValueError("file too small to be valid metadata")
    magic, encrypted_size = struct.unpack("<II", data[:8])
    if magic != METADATA_MAGIC:
        raise ValueError(f"bad magic 0x{magic:08X}")
    if encrypted_size == 0 or encrypted_size > len(data):
        raise ValueError(f"bad encrypted size {encrypted_size}")
    header_size = len(data) - encrypted_size
    if header_size < BYTECODE_OFFSET + BYTECODE_SIZE:
        raise ValueError("header too small for bytecode")
    bytecode = data[BYTECODE_OFFSET : BYTECODE_OFFSET + BYTECODE_SIZE]
    key = data[KEY_OFFSET : KEY_OFFSET + KEY_SIZE]
    return bytecode, key, header_size, encrypted_size


def locate_decrypt_chunk(emu, img, bytecode, key, first_chunk):
    """Pick the dispatcher that actually reproduces the wrapper signature."""
    for lea_va in candidate_dispatchers(img):
        func = img.base + img.primary_entry(lea_va - img.base)
        try:
            out = emu.decrypt_chunk(func, bytecode, key, first_chunk, count=50000)
        except UcError:
            continue
        if out[:8] == WRAPPER_SIGNATURE:
            return func
    return None


def main(argv):
    if len(argv) != 4:
        print(f"Usage: {argv[0]} <GameAssembly.dll> <global-metadata.dat> <out.dat>")
        return 1
    dll_path, meta_path, out_path = argv[1:4]
    if os.path.abspath(out_path) in (os.path.abspath(meta_path), os.path.abspath(dll_path)):
        print("Refusing to overwrite an input file; pick a different output path.")
        return 1

    data = open(meta_path, "rb").read()
    bytecode, key, header_size, encrypted_size = parse_container(data)
    print(f"encrypted size: {encrypted_size} bytes, header: 0x{header_size:X}", flush=True)

    print("loading GameAssembly.dll (parsing PE, this takes a moment)...", flush=True)
    img = Image(dll_path)
    print("mapping image into the emulator...", flush=True)
    emu = Emulator(img)

    print("locating DecryptChunk...", flush=True)
    first = data[header_size : header_size + CHUNK_SIZE]
    func = locate_decrypt_chunk(emu, img, bytecode, key, first)
    if func is None:
        print("Could not locate DecryptChunk in the DLL (obfuscation changed?)")
        return 1
    print(f"DecryptChunk located at 0x{func:X}", flush=True)

    body = bytearray(data[header_size : header_size + encrypted_size])
    total = (encrypted_size + CHUNK_SIZE - 1) // CHUNK_SIZE
    print(f"decrypting {total} chunks...", flush=True)
    for i, off in enumerate(range(0, encrypted_size, CHUNK_SIZE)):
        size = min(CHUNK_SIZE, encrypted_size - off)
        body[off : off + size] = emu.decrypt_chunk(
            func, bytecode, key, bytes(body[off : off + size])
        )
        if i % 20000 == 0 or i == total - 1:
            print(f"\r  {i + 1}/{total} ({100 * (i + 1) // total}%)", end="", flush=True)
    print(flush=True)

    if body[:8] != WRAPPER_SIGNATURE:
        print(f"Warning: '{WRAPPER_SIGNATURE.decode()}' signature not found")
    decrypted = bytes(body[8:])  # strip wrapper signature

    open(out_path, "wb").write(decrypted)
    print(f"Decrypted {len(decrypted)} bytes -> {out_path}")

    if len(decrypted) >= 4:
        magic = struct.unpack("<I", decrypted[:4])[0]
        print(f"IL2CPP magic: 0x{magic:08X}", "(valid)" if magic == IL2CPP_MAGIC else "")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
