"""Passcode co-op tunnel — transport/session layer. Pure stdlib (no pip, no install, no login).

Model (see also [[coop-tunnel-design]]): ONE host launcher + up to a few joiner launchers. No
port-forwarding and no middle server — the two launchers hole-punch a direct UDP path using only
public STUN (gipsl.nat). The host shares ONE reusable CODE; each joiner pastes it.

This module is the session layer only:
  - encode_code()/decode_code(): the shareable passcode <-> {host ip:port, secret}.
  - HostEndpoint: reuses the host's STUN-discovered socket, answers PUNCH from joiners, tracks each
    joiner session, keeps the NAT mapping alive.
  - JoinerEndpoint: decodes a code, hole-punches to the host, keeps its session alive.
  - Session: a live peer link with ordered-unreliable datagram send/recv (the traffic bridge on top
    passes game UDP straight through and runs its own tiny reliability for the dispatch TCP stream).

Hole-punch only traverses CONE NAT (nat.classify_nat() warns a symmetric/CGNAT peer up front); there
is no relay fallback by design. Standalone loopback self-test:
    python3 -m gipsl.tunnel selftest
"""
import asyncio, base64, os, socket, struct, time, sys
from . import nat

VERSION = 1
SECRET_LEN = 6

# wire types (1 byte)
T_PUNCH = 0x01       # joiner -> host: hello + secret
T_PUNCH_ACK = 0x02   # host -> joiner: accepted (+ assigned session id)
T_KEEPALIVE = 0x03   # both ways: hold the NAT mapping open
T_DATA = 0x10        # either way: opaque payload for the bridge layer above
T_BYE = 0x1F         # graceful close

KEEPALIVE_S = 15.0        # how often to ping to hold the mapping
PUNCH_INTERVAL_S = 0.25   # joiner retransmit cadence while punching
PUNCH_TIMEOUT_S = 20.0    # give up punching after this


# ---------------------------------------------------------------- code format
def encode_code(ip, port, secret=None):
    """Pack {host public ip:port, secret} into a short dash-grouped passcode.

    secret: 6 random bytes if None. Layout: ver(1) ip(4) port(2) secret(6) = 13 bytes, base32 ->
    ~21 chars, grouped in 4s. Returns (code, secret).
    """
    secret = secret or os.urandom(SECRET_LEN)
    raw = struct.pack(">B4sH", VERSION, socket.inet_aton(ip), port) + secret
    b32 = base64.b32encode(raw).decode("ascii").rstrip("=")
    code = "-".join(b32[i:i + 4] for i in range(0, len(b32), 4))
    return code, secret


def decode_code(code):
    """Parse a passcode -> (ip, port, secret). Raises ValueError on a malformed/old-version code."""
    b32 = code.strip().upper().replace("-", "").replace(" ", "")
    pad = (-len(b32)) % 8
    try:
        raw = base64.b32decode(b32 + "=" * pad)
    except (ValueError, Exception) as e:
        raise ValueError(f"not a valid code: {e}")
    if len(raw) != 7 + SECRET_LEN:
        raise ValueError("code has the wrong length")
    ver, ip4, port = struct.unpack(">B4sH", raw[:7])
    if ver != VERSION:
        raise ValueError(f"code is version {ver}, this launcher speaks {VERSION}")
    return socket.inet_ntoa(ip4), port, raw[7:]


def _frame(t, body=b""):
    return bytes([t]) + body


# ---------------------------------------------------------------- session
class Session:
    """A live link to one peer. The bridge layer registers on_data(payload) and calls send(payload)."""
    def __init__(self, transport, peer, secret, sid):
        self.transport = transport
        self.peer = peer            # (ip, port) we send to
        self.secret = secret
        self.sid = sid              # small int, host-assigned
        self.alive = True
        self.last_rx = time.monotonic()
        self.on_data = None         # callback(bytes) set by the bridge

    def send(self, payload):
        if self.alive:
            self.transport.sendto(_frame(T_DATA, payload), self.peer)

    def _deliver(self, payload):
        self.last_rx = time.monotonic()
        if self.on_data:
            self.on_data(payload)

    def close(self):
        if self.alive:
            self.alive = False
            try:
                self.transport.sendto(_frame(T_BYE), self.peer)
            except OSError:
                pass


class _Proto(asyncio.DatagramProtocol):
    def __init__(self, owner):
        self.owner = owner

    def connection_made(self, transport):
        self.owner._transport = transport

    def datagram_received(self, data, addr):
        self.owner._on_packet(data, addr)

    def error_received(self, exc):
        pass


class HostEndpoint:
    """Host side: answer joiners punching in, one Session each. Reuses the STUN socket so the code's
    ip:port is exactly the mapping joiners reach."""
    def __init__(self, secret, sock=None):
        self.secret = secret
        self._sock = sock
        self._transport = None
        self.sessions = {}          # sid -> Session
        self._by_peer = {}          # (ip,port) -> Session
        self._next_sid = 1
        self.on_session = None      # callback(Session) when a joiner connects
        self._ka_task = None

    @classmethod
    async def start(cls, loop=None):
        """STUN-discover a mapping, bind the host endpoint on that very socket, return (host, code)."""
        loop = loop or asyncio.get_event_loop()
        sock, ip, port = await loop.run_in_executor(None, nat.discover)
        sock.setblocking(False)
        secret = os.urandom(SECRET_LEN)
        self = cls(secret, sock)
        await loop.create_datagram_endpoint(lambda: _Proto(self), sock=sock)
        self._ka_task = loop.create_task(self._keepalive())
        code, _ = encode_code(ip, port, secret)
        return self, code

    def _on_packet(self, data, addr):
        if not data:
            return
        t = data[0]
        if t == T_PUNCH:
            if data[1:1 + SECRET_LEN] != self.secret:
                return                       # wrong code — ignore
            sess = self._by_peer.get(addr)
            if sess is None:
                sid = self._next_sid
                self._next_sid += 1
                sess = Session(self._transport, addr, self.secret, sid)
                self.sessions[sid] = sess
                self._by_peer[addr] = sess
                if self.on_session:
                    self.on_session(sess)
            self._transport.sendto(_frame(T_PUNCH_ACK, struct.pack(">H", sess.sid)), addr)
        elif t == T_KEEPALIVE:
            s = self._by_peer.get(addr)
            if s:
                s.last_rx = time.monotonic()
        elif t == T_DATA:
            s = self._by_peer.get(addr)
            if s:
                s._deliver(data[1:])
        elif t == T_BYE:
            s = self._by_peer.pop(addr, None)
            if s:
                s.alive = False
                self.sessions.pop(s.sid, None)

    async def _keepalive(self):
        try:
            while True:
                await asyncio.sleep(KEEPALIVE_S)
                now = time.monotonic()
                for addr, s in list(self._by_peer.items()):
                    if now - s.last_rx > KEEPALIVE_S * 4:
                        self._by_peer.pop(addr, None)
                        self.sessions.pop(s.sid, None)
                        s.alive = False
                        continue
                    try:
                        self._transport.sendto(_frame(T_KEEPALIVE), addr)
                    except OSError:
                        pass
        except asyncio.CancelledError:
            pass

    def close(self):
        if self._ka_task:
            self._ka_task.cancel()
        for s in list(self.sessions.values()):
            s.close()
        if self._transport:
            self._transport.close()


class JoinerEndpoint:
    """Joiner side: hole-punch to the host from the code, hold one Session open."""
    def __init__(self, ip, port, secret):
        self.host = (ip, port)
        self.secret = secret
        self._transport = None
        self.session = None
        self._acked = None
        self._ka_task = None

    @classmethod
    async def connect(cls, code, loop=None):
        """Decode `code`, punch to the host, return a connected JoinerEndpoint. Raises TimeoutError
        if the host never answers (likely: host offline, or a symmetric-NAT peer)."""
        loop = loop or asyncio.get_event_loop()
        ip, port, secret = decode_code(code)
        self = cls(ip, port, secret)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setblocking(False)
        sock.bind(("", 0))
        await loop.create_datagram_endpoint(lambda: _Proto(self), sock=sock)
        self._acked = loop.create_future()
        deadline = time.monotonic() + PUNCH_TIMEOUT_S
        while not self._acked.done():
            if time.monotonic() > deadline:
                self.close()
                raise TimeoutError("host did not answer (offline, or a NAT the punch can't cross)")
            try:
                self._transport.sendto(_frame(T_PUNCH, secret), self.host)
            except OSError:
                pass
            try:
                await asyncio.wait_for(asyncio.shield(self._acked), PUNCH_INTERVAL_S)
            except asyncio.TimeoutError:
                pass
        self._ka_task = loop.create_task(self._keepalive())
        return self

    def _on_packet(self, data, addr):
        if not data:
            return
        t = data[0]
        if t == T_PUNCH_ACK:
            if self.session is None:
                sid = struct.unpack(">H", data[1:3])[0] if len(data) >= 3 else 0
                self.session = Session(self._transport, self.host, self.secret, sid)
            if self._acked and not self._acked.done():
                self._acked.set_result(True)
        elif t == T_KEEPALIVE:
            if self.session:
                self.session.last_rx = time.monotonic()
        elif t == T_DATA:
            if self.session:
                self.session._deliver(data[1:])
        elif t == T_BYE:
            if self.session:
                self.session.alive = False

    async def _keepalive(self):
        try:
            while True:
                await asyncio.sleep(KEEPALIVE_S)
                try:
                    self._transport.sendto(_frame(T_KEEPALIVE), self.host)
                except OSError:
                    pass
        except asyncio.CancelledError:
            pass

    def close(self):
        if self._ka_task:
            self._ka_task.cancel()
        if self.session:
            self.session.close()
        if self._transport:
            self._transport.close()


# ---------------------------------------------------------------- self-test
async def _selftest():
    """Loopback: host + joiner establish a session and echo a payload both ways. (Loopback has no NAT,
    so this validates the handshake/keepalive/data plumbing, not real traversal.)"""
    host, code = await HostEndpoint.start()
    print("host code:", code)
    got = {}
    def on_sess(s):
        got["host_sess"] = s
        s.on_data = lambda p: (s.send(b"echo:" + p))   # host echoes back
    host.on_session = on_sess
    # joiner must reach the host's mapping; on loopback the STUN ext ip is public, so redirect to 127.
    ip, port, secret = decode_code(code)
    loopcode, _ = encode_code("127.0.0.1", port, secret)
    joiner = await JoinerEndpoint.connect(loopcode)
    print("joiner session id:", joiner.session.sid)
    fut = asyncio.get_event_loop().create_future()
    joiner.session.on_data = lambda p: fut.set_result(p)
    joiner.session.send(b"hello")
    reply = await asyncio.wait_for(fut, 3.0)
    print("joiner received:", reply)
    ok = reply == b"echo:hello"
    joiner.close(); host.close()
    print("SELFTEST:", "PASS" if ok else "FAIL")
    return ok


def _main(argv):
    if len(argv) >= 2 and argv[1] == "selftest":
        return 0 if asyncio.run(_selftest()) else 1
    if len(argv) >= 3 and argv[1] == "decode":
        print(decode_code(argv[2]))
        return 0
    print("usage: python3 -m gipsl.tunnel {selftest|decode <code>}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv))
