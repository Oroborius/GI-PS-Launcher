"""Dispatch forwarder. The patch DLL makes the client talk plain HTTP to 127.0.0.1:8088; this
relays that port to the real dispatch server:
- http://HOST:PORT (or HOST:PORT): plain TCP relay, bytes unchanged;
- https://HOST:PORT: TLS origination — every request's Host header is rewritten to the target,
  `Connection: close` is forced (so each request travels on its own connection and is rewritten),
  and the TLS connection uses SNI = HOST with certificate verification (system CAs, an extra
  CA file, or verification off when explicitly asked).

Standalone: python3 -m gipsl.forwarder --listen 127.0.0.1:8088 --target https://h:443
(also `gi-ps-launcher.py forward ...`). Stdlib only."""
import argparse, asyncio, re, ssl, sys, threading

HEAD_LIMIT = 64 << 10


def hp(s):
    host, _, port = s.rpartition(":")
    return host.strip("[]"), int(port)


def parse_target(s):
    m = re.fullmatch(r'(?:(https?)://)?(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.\-]+):(\d{1,5})/?', s.strip())
    if not m or not 0 < int(m.group(3)) < 65536:
        raise ValueError(f"bad target {s!r} (want [http://|https://]HOST:PORT)")
    return (m.group(1) or "http").lower(), m.group(2).strip("[]"), int(m.group(3))


def client_ssl_context(verify=True, cafile=None):
    ctx = ssl.create_default_context(cafile=cafile or None)
    if cafile:
        ctx.load_default_certs()
    if not verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


async def pump(r, w):
    try:
        while True:
            b = await r.read(65536)
            if not b:
                break
            w.write(b)
            await w.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        try:
            if w.can_write_eof():
                w.write_eof()
        except (ConnectionError, OSError, RuntimeError):
            pass


def rewrite_head(head, host_header):
    """Request head (bytes up to and incl. the blank line) with Host replaced and
    Connection: close forced (hop-by-hop keep-alive headers dropped)."""
    lines = head.split(b"\r\n")
    out = [lines[0]]
    for ln in lines[1:]:
        if not ln:
            continue
        name = ln.split(b":", 1)[0].strip().lower()
        if name in (b"host", b"connection", b"keep-alive", b"proxy-connection"):
            continue
        out.append(ln)
    out.insert(1, b"Host: " + host_header.encode("idna"))
    out.append(b"Connection: close")
    return b"\r\n".join(out) + b"\r\n\r\n"


class Forwarder:
    def __init__(self, listen, target, verify=True, cafile=None, log=None):
        self.listen = hp(listen) if isinstance(listen, str) else listen
        self.scheme, self.host, self.port = parse_target(target)
        if self.scheme == "http" and (self.host, self.port) == self.listen:
            raise ValueError("target equals the listen address (would loop)")
        if self.scheme == "https" and (self.host, self.port) == self.listen:
            raise ValueError("target equals the listen address (would loop)")
        self.ssl = client_ssl_context(verify, cafile) if self.scheme == "https" else None
        self.log = log or (lambda m: print(f"[forward] {m}", file=sys.stderr, flush=True))
        default = 443 if self.scheme == "https" else 80
        self.host_header = (f"[{self.host}]" if ":" in self.host else self.host) + \
            ("" if self.port == default else f":{self.port}")
        self.server = None
        self.loop = None

    async def _connect(self):
        return await asyncio.wait_for(asyncio.open_connection(
            self.host, self.port, ssl=self.ssl,
            server_hostname=self.host if self.ssl else None), 15)

    async def handle(self, cr, cw):
        tw = None
        try:
            if self.ssl is None:
                tr, tw = await self._connect()
                await asyncio.gather(pump(cr, tw), pump(tr, cw))
                return
            try:
                head = await asyncio.wait_for(cr.readuntil(b"\r\n\r\n"), 30)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
                return
            tr, tw = await self._connect()
            tw.write(rewrite_head(head, self.host_header))
            await tw.drain()
            await asyncio.gather(pump(cr, tw), pump(tr, cw))
        except (OSError, asyncio.TimeoutError, ssl.SSLError) as e:
            self.log(f"cannot reach {self.scheme}://{self.host}:{self.port}: {e}")
        finally:
            for w in (cw, tw):
                if w is not None:
                    try:
                        w.close()
                    except (OSError, RuntimeError):
                        pass

    async def start(self):
        self.server = await asyncio.start_server(self.handle, *self.listen, limit=HEAD_LIMIT)
        self.log(f"{self.listen[0]}:{self.listen[1]} -> {self.scheme}://{self.host}:{self.port}")

    async def run(self):
        await self.start()
        async with self.server:
            await self.server.serve_forever()

    # ---- in-process use (GUI / tests): run the loop in a daemon thread
    def start_thread(self):
        ready = threading.Event()
        err = []

        def main():
            self.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.loop)
            try:
                self.loop.run_until_complete(self.start())
            except OSError as e:
                err.append(e)
                ready.set()
                return
            ready.set()
            try:
                self.loop.run_forever()
            finally:
                self.server.close()
                self.loop.run_until_complete(self.server.wait_closed())
                self.loop.close()
        t = threading.Thread(target=main, daemon=True)
        t.start()
        ready.wait(10)
        if err:
            raise err[0]
        self.thread = t
        return self

    def stop(self):
        if self.loop is not None:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(10)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="gi-ps-launcher forward",
                                 description="Relay the client's fixed dispatch port to a server.")
    ap.add_argument("--listen", default="127.0.0.1:8088")
    ap.add_argument("--target", required=True, help="[http://|https://]HOST:PORT")
    ap.add_argument("--cafile", help="extra CA bundle for an https target (self-signed servers)")
    ap.add_argument("--insecure", action="store_true", help="https: don't verify the certificate")
    a = ap.parse_args(argv)
    try:
        f = Forwarder(a.listen, a.target, verify=not a.insecure, cafile=a.cafile)
        asyncio.run(f.run())
    except ValueError as e:
        print(f"[forward] {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
