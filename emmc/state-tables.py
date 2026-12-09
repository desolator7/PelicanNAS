#!/usr/bin/env python3
"""Prepare sector-preserving MBR/EBR edits for the original My Cloud Home Duo layout."""

import struct
import sys
from pathlib import Path

MBR = [(0x83, 225280, 65536), (0x83, 290816, 1638400),
       (0x83, 1929216, 1638400), (0x05, 3567616, 3903488)]
EBR = [(0x83, 16, 1638400), (0x83, 1638416, 2252800), (0, 0, 0), (0, 0, 0)]


def merge(sector, expected, first):
    if len(sector) != 512 or sector[-2:] != b"\x55\xaa":
        raise ValueError("Keine gültige Duo-Partitionstabelle.")
    for i, entry in enumerate(expected):
        off = 446 + 16 * i
        if sector[off] or (sector[off + 4], *struct.unpack_from("<II", sector, off + 8)) != entry:
            raise ValueError("Unerwartete Ausgangspartitionen.")
    start, size = expected[first][1:]
    _, next_start, next_size = expected[first + 1]
    if start + size != next_start:
        raise ValueError("Partitionen grenzen nicht aneinander.")
    result = bytearray(sector)
    entry = 446 + first * 16
    result[entry + 5:entry + 8] = sector[entry + 21:entry + 24]
    struct.pack_into("<I", result, entry + 12, size + next_size)
    result[entry + 16:entry + 32] = bytes(16)
    return bytes(result)


def main(source, output):
    data = source.read_bytes()
    if len(data) != 1024:
        raise ValueError("MBR und EBR werden als zwei vollständige Sektoren erwartet.")
    for name, old, expected, first in [("mbr", data[:512], MBR, 1), ("ebr", data[512:], EBR, 0)]:
        (output / (name + ".old")).write_bytes(old)
        (output / (name + ".new")).write_bytes(merge(old, expected, first))


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
