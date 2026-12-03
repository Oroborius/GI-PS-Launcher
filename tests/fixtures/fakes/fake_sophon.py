"""A fake HoYo sophon chunk CDN on 127.0.0.1 for tests: the getBuild API, zstd-compressed
protobuf manifests and zstd chunks, in the real formats the vendored GenshinManager reads.
Point GenshinManager at it with GIPSL_SOPHON_API=http://127.0.0.1:<port> (testing only).

Library use:   srv = FakeSophon(root).start(); ...; srv.stop()
Stand-alone:   python3 -I fake_sophon.py ROOT [--port-file F]   (serves until killed)

The fake build ("7.0.0") is a tiny but complete install: GenshinImpact.exe, pkg_version, an
English voice-over with its Audio_English(US)_pkg_version, and binary files whose bytes include
\\n, \\r\\n, \\x1a and \\x00 (text-mode writes on Windows would corrupt them), one of them split
over several chunks (non-zero offsets)."""
import hashlib, json, os, shutil, subprocess, sys, threading, urllib.parse
import http.server

try:                                   # Python 3.14+
    from compression.zstd import compress as _zcompress
except ImportError:                    # 3.13: the zstd CLI, like GenshinManager's own fallback
    def _zcompress(b):
        return subprocess.run(["zstd", "-q", "-c"], input=b, capture_output=True, check=True).stdout


def zstd_ok():
    """Can this interpreter build the fake CDN (and GenshinManager decompress it)?"""
    return _zcompress.__module__ != __name__ or shutil.which("zstd") is not None

VERSION = "7.0.0"
BUILD_ID = "fakeBuild700"
CHUNK = 4096                       # bytes per chunk (the real CDN uses larger ones)


def _bin(seed, n):
    """Deterministic binary data that is dense in \\n, \\r\\n, \\x1a and \\x00."""
    out, x = bytearray(), seed
    while len(out) < n:
        x = (x * 1103515245 + 12345) & 0x7FFFFFFF
        out += bytes([x & 0xFF, 0x0A, 0x0D, 0x0A, 0x1A, 0x00, (x >> 8) & 0xFF])
    return bytes(out[:n])


def game_files():
    """{category: {path: bytes}} — 'game' and 'en-us' (the English voice-over)."""
    game = {
        "GenshinImpact.exe": b"MZ\x90\x00\r\n\x1a\n" + _bin(1, 9000),       # 3 chunks
        "GenshinImpact_Data/Plugins/Astrolabe.dll": b"STOCK-ASTROLABE\n" * 40,
        "GenshinImpact_Data/Managed/Metadata/global-metadata.dat": _bin(2, 3000),
        "GenshinImpact_Data/StreamingAssets/text_like.txt": b"line1\nline2\r\nend\n\x1a tail",
        "GenshinImpact_Data/StreamingAssets/VideoAssets/StandaloneWindows64/skip.usm": b"VIDEO" * 50,
    }
    en = {"GenshinImpact_Data/StreamingAssets/AudioAssets/English(US)/1.pck": _bin(3, 5000)}
    pv = [json.dumps({"remoteName": p, "md5": hashlib.md5(b).hexdigest(), "fileSize": len(b)})
          for p, b in sorted(game.items())]
    game["pkg_version"] = ("\r\n".join(pv) + "\r\n").encode()
    en["Audio_English(US)_pkg_version"] = ("\r\n".join(
        json.dumps({"remoteName": p, "md5": hashlib.md5(b).hexdigest(), "fileSize": len(b)})
        for p, b in sorted(en.items())) + "\r\n").encode()
    return {"game": game, "en-us": en}


# ------------------------------------------------------------------ protobuf (writer side)
def _varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _field(num, wire, payload):
    tag = _varint(num << 3 | wire)
    if wire == 0:
        return tag + _varint(payload)
    payload = payload.encode() if isinstance(payload, str) else payload
    return tag + _varint(len(payload)) + payload


def build(root):
    """Write manifests/ and chunks/<category>/ under root. Returns {category: manifest id}."""
    ids = {}
    for cat, files in game_files().items():
        cdir = os.path.join(root, "chunks", cat)
        os.makedirs(cdir, exist_ok=True)
        man = bytearray()
        for path, data in files.items():
            f = _field(1, 2, path)
            for off in range(0, max(len(data), 1), CHUNK):
                part = data[off:off + CHUNK]
                comp = _zcompress(part)
                cid = f"{hashlib.md5(part).hexdigest()}_{cat}_{off}"
                with open(os.path.join(cdir, cid), "wb") as fh:
                    fh.write(comp)
                c = (_field(1, 2, cid) + _field(2, 2, hashlib.md5(part).hexdigest())
                     + _field(3, 0, off) + _field(4, 0, len(comp)) + _field(5, 0, len(part)))
                f += _field(2, 2, c)
            f += _field(3, 0, 0) + _field(4, 0, len(data)) + _field(5, 2, hashlib.md5(data).hexdigest())
            man += _field(1, 2, f)
        mid = f"manifest_{cat}_{BUILD_ID}"
        os.makedirs(os.path.join(root, "manifests"), exist_ok=True)
        with open(os.path.join(root, "manifests", mid), "wb") as fh:
            fh.write(_zcompress(bytes(man)))
        ids[cat] = mid
    return ids


def expected(with_videos=False, audio=("en-us",)):
    """{path: md5} that a download of the fake build must produce."""
    out = {}
    for cat, files in game_files().items():
        if cat != "game" and cat not in audio:
            continue
        for p, b in files.items():
            if not with_videos and p.startswith("GenshinImpact_Data/StreamingAssets/VideoAssets/"):
                continue
            out[p] = hashlib.md5(b).hexdigest()
    return out


class FakeSophon:
    """getBuild + manifests + chunks over plain HTTP on 127.0.0.1 (random port)."""

    def __init__(self, root, port=0):
        self.root = os.path.abspath(root)
        self.ids = build(self.root)
        self.requests = []
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, code, body, ctype="application/octet-stream"):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                u = urllib.parse.urlsplit(self.path)
                outer.requests.append(u.path)
                if u.path.endswith("/downloader/sophon_chunk/api/getBuild"):
                    tag = urllib.parse.parse_qs(u.query).get("tag", [""])[0]
                    self._send(200, json.dumps(outer.getbuild(tag)).encode(), "application/json")
                    return
                rel = u.path.lstrip("/")
                p = os.path.realpath(os.path.join(outer.root, *rel.split("/")))
                if not p.startswith(outer.root + os.sep) or not os.path.isfile(p):
                    self._send(404, b"not found")
                    return
                with open(p, "rb") as fh:
                    self._send(200, fh.read())

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"

    def getbuild(self, tag):
        if tag not in ("", VERSION):
            return {"retcode": -202, "message": f"no build {tag}", "data": None}
        b = self.base
        mans = [{"category_id": "10016", "category_name": "game", "matching_field": "game",
                 "manifest": {"id": self.ids["game"]},
                 "manifest_download": {"url_prefix": b + "/manifests"},
                 "chunk_download": {"url_prefix": b + "/chunks/game"}},
                {"category_id": "10017", "category_name": "English", "matching_field": "en-us",
                 "manifest": {"id": self.ids["en-us"]},
                 "manifest_download": {"url_prefix": b + "/manifests"},
                 "chunk_download": {"url_prefix": b + "/chunks/en-us"}}]
        return {"retcode": 0, "message": "OK",
                "data": {"build_id": BUILD_ID, "tag": VERSION, "manifests": mans}}

    def start(self):
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


if __name__ == "__main__":
    args = sys.argv[1:]
    pf = None
    if "--port-file" in args:
        i = args.index("--port-file")
        pf = args[i + 1]
        del args[i:i + 2]
    srv = FakeSophon(args[0])
    print(f"fake sophon CDN on {srv.base} (GIPSL_SOPHON_API={srv.base})", flush=True)
    if pf:
        with open(pf + ".tmp", "w") as fh:
            fh.write(str(srv.port))
        os.replace(pf + ".tmp", pf)
    srv.httpd.serve_forever()
