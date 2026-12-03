#!/usr/bin/env python3
"""Parser for HoYoverse sophon chunk manifests (zstd-compressed protobuf)."""
import struct

def read_varint(buf, pos):
    result = 0; shift = 0
    while True:
        b = buf[pos]; pos += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80: return result, pos
        shift += 7

def skip_field(wire, buf, pos):
    if wire == 0: _, pos = read_varint(buf, pos)
    elif wire == 1: pos += 8
    elif wire == 2: ln, pos = read_varint(buf, pos); pos += ln
    elif wire == 5: pos += 4
    else: raise ValueError(f"bad wire {wire}")
    return pos

def parse_file(buf, pos, end):
    f = {"path": "", "isfolder": False, "size": 0, "md5": "", "chunks": []}
    while pos < end:
        tag, pos = read_varint(buf, pos)
        fn, wire = tag >> 3, tag & 7
        if fn == 1 and wire == 2:
            ln, pos = read_varint(buf, pos)
            f["path"] = buf[pos:pos+ln].decode("utf-8", "replace"); pos += ln
        elif fn == 2 and wire == 2:
            ln, pos = read_varint(buf, pos)
            sub_end = pos + ln
            c = {"id": "", "md5": "", "off": 0, "usz": 0}
            while pos < sub_end:
                t2, pos = read_varint(buf, pos)
                f2, w2 = t2 >> 3, t2 & 7
                if f2 == 1 and w2 == 2:
                    l2, pos = read_varint(buf, pos)
                    c["id"] = buf[pos:pos+l2].decode("ascii", "replace"); pos += l2
                elif f2 == 2 and w2 == 2:
                    l2, pos = read_varint(buf, pos)
                    c["md5"] = buf[pos:pos+l2].decode("ascii", "replace"); pos += l2
                elif f2 == 3 and w2 == 0: c["off"], pos = read_varint(buf, pos)
                elif f2 == 4 and w2 == 0: c["usz"], pos = read_varint(buf, pos)
                elif f2 == 5 and w2 == 0: c["csz"], pos = read_varint(buf, pos)
                else: pos = skip_field(w2, buf, pos)
            f["chunks"].append(c)
        elif fn == 3 and wire == 0:
            v, pos = read_varint(buf, pos); f["isfolder"] = bool(v)
        elif fn == 4 and wire == 0: f["size"], pos = read_varint(buf, pos)
        elif fn == 5 and wire == 2:
            ln, pos = read_varint(buf, pos)
            f["md5"] = buf[pos:pos+ln].decode("ascii", "replace"); pos += ln
        else: pos = skip_field(wire, buf, pos)
    return f

def parse_manifest(data):
    """data = decompressed protobuf; returns list of file dicts (top-level repeated File)."""
    files = []
    pos = 0
    n = len(data)
    while pos < n:
        tag, pos = read_varint(data, pos)
        fn, wire = tag >> 3, tag & 7
        if fn == 1 and wire == 2:  # asset (File)
            ln, pos = read_varint(data, pos)
            files.append(parse_file(data, pos, pos + ln)); pos += ln
        else:
            pos = skip_field(wire, data, pos)
    return files

try:
    import compression.zstd as _zstd
    def zdecomp(b): return _zstd.decompress(b)
except Exception:
    import subprocess
    def zdecomp(b):
        return subprocess.run(["zstd", "-dc"], input=b, capture_output=True, check=True).stdout

def load_manifest(path):
    with open(path, "rb") as fh:
        raw = fh.read()
    return parse_manifest(zdecomp(raw))
