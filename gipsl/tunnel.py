"""Passcode co-op tunnel — transport/session layer. Pure stdlib (no pip, no install, no login).

Model (see also [[coop-tunnel-design]]): ONE host launcher + up to a few joiner launchers. No
port-forwarding and no middle server — the two launchers hole-punch a direct UDP path using only
public STUN (gipsl.nat).

BIDIRECTIONAL punch (required on real home routers): a one-sided punch (joiner -> host only) needs
the HOST to be full-cone (endpoint-independent FILTERING), which most home routers are NOT, so the
joiner's unsolicited packet is dropped. Instead BOTH sides punch at each other: each STUN-discovers
its own public mapping and shares a CODE; the host enters each joiner's code so it also punches
toward that joiner, opening its own filter. Then the joiner's punch gets in and the session forms.
"Simultaneous" only means both are punching during an overlapping window — the 0.25s retransmit loop
absorbs human timing slack (a joiner punches continuously from the moment it has the host code).

A full-cone host (or one that opened a port via UPnP) still works with no joiner code — the joiner's
punch reaches it directly; add_joiner() is then a no-op speed-up. Only SYMMETRIC/CGNAT peers can't be
traversed (per-destination port changes break the prediction); nat.classify_nat() warns them.

Codes carry a type byte: a HOST code (the reusable one the host shares) and a JOIN code (what a
joiner hands back). Standalone loopback self-test:
    python3 -m gipsl.tunnel selftest
"""
import asyncio, base64, os, socket, struct, time, sys
from . import nat

VERSION = 2
SECRET_LEN = 6
KIND_HOST = 0        # code the host shares (reusable)
KIND_JOIN = 1        # code a joiner hands back to the host

# wire types (1 byte)
T_PUNCH = 0x10       # either way: hello + secret (opens this side's filter; gated by the secret)
T_PUNCH_ACK = 0x11   # host -> joiner: accepted (+ assigned session id)
T_KEEPALIVE = 0x12   # both ways: hold the NAT mapping open
T_DATA = 0x20        # either way: opaque payload for the bridge layer above
T_BYE = 0x2F         # graceful close

KEEPALIVE_S = 15.0        # ping cadence to hold a live session's mapping
MAP_REFRESH_S = 15.0      # host: refresh its own public mapping while waiting for joiners
PUNCH_INTERVAL_S = 0.25   # punch retransmit cadence
JOIN_PUNCH_TIMEOUT_S = 600.0   # joiner keeps punching this long (minutes; a human relays the code)
HOST_PUNCH_TIMEOUT_S = 300.0   # host punches a given joiner addr up to this long


# ---------------------------------------------------------------- code format
def encode_code(ip, port, secret=None, kind=KIND_HOST):
    """Pack {kind, ip:port, secret} into a short dash-grouped passcode. Returns (code, secret).

    Layout: ver(1) kind(1) ip(4) port(2) secret(6) = 14 bytes, base32 -> grouped in 4s.
    """
    secret = secret or os.urandom(SECRET_LEN)
    raw = struct.pack(">BB4sH", VERSION, kind, socket.inet_aton(ip), port) + secret
    b32 = base64.b32encode(raw).decode("ascii").rstrip("=")
    code = "-".join(b32[i:i + 4] for i in range(0, len(b32), 4))
    return code, secret


def decode_code(code):
    """Parse a passcode -> (kind, ip, port, secret). Raises ValueError on a malformed/old code."""
    b32 = code.strip().upper().replace("-", "").replace(" ", "")
    pad = (-len(b32)) % 8
    try:
        raw = base64.b32decode(b32 + "=" * pad)
    except Exception as e:
        raise ValueError(f"not a valid code: {e}")
    if len(raw) != 8 + SECRET_LEN:
        raise ValueError("code has the wrong length")
    ver, kind, ip4, port = struct.unpack(">BB4sH", raw[:8])
    if ver != VERSION:
        raise ValueError(f"code is version {ver}, this launcher speaks {VERSION}")
    return kind, socket.inet_ntoa(ip4), port, raw[8:]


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
    ip:port is exactly the mapping joiners reach. For restricted-NAT hosts, add_joiner(join_code)
    punches toward that joiner so the joiner's punch is let back in."""
    def __init__(self, secret, sock, ip, port):
        self.secret = secret
        self._sock = sock
        self.ip, self.port = ip, port
        self._transport = None
        self.sessions = {}          # sid -> Session
        self._by_peer = {}          # (ip,port) -> Session
        self._next_sid = 1
        self.on_session = None      # callback(Session) when a joiner connects
        self._tasks = set()         # background punch tasks (per added joiner)
        self._ka_task = None
        self._loop = None
        self._stun_addr = None      # resolved STUN server for mapping refresh

    @classmethod
    async def start(cls, loop=None):
        """STUN-discover a mapping, bind the host endpoint on that very socket, return (host, code)."""
        loop = loop or asyncio.get_event_loop()
        sock, ip, port = await loop.run_in_executor(None, nat.discover)
        sock.setblocking(False)
        secret = os.urandom(SECRET_LEN)
        self = cls(secret, sock, ip, port)
        self._loop = loop
        await loop.create_datagram_endpoint(lambda: _Proto(self), sock=sock)
        try:
            self._stun_addr = (socket.gethostbyname(nat.DEFAULT_STUN[0][0]), nat.DEFAULT_STUN[0][1])
        except OSError:
            self._stun_addr = None
        self._ka_task = loop.create_task(self._keepalive())
        code, _ = encode_code(ip, port, secret, KIND_HOST)
        return self, code

    @property
    def code(self):
        c, _ = encode_code(self.ip, self.port, self.secret, KIND_HOST)
        return c

    def add_joiner(self, join_code):
        """Register a joiner by its JOIN code and punch toward it so its punch is let back in.
        Returns the joiner's (ip, port). Raises ValueError on a bad code / wrong session."""
        kind, jip, jport, jsecret = decode_code(join_code)
        if kind != KIND_JOIN:
            raise ValueError("that looks like a HOST code, not a friend's join code")
        if jsecret != self.secret:
            raise ValueError("that join code is for a different host session")
        peer = (jip, jport)
        if peer not in self._by_peer and self._loop is not None:
            t = self._loop.create_task(self._punch(peer))
            self._tasks.add(t)
            t.add_done_callback(self._tasks.discard)
        return peer

    async def _punch(self, peer):
        """Fire T_PUNCH at a joiner until a session with it exists (or we time out)."""
        deadline = time.monotonic() + HOST_PUNCH_TIMEOUT_S
        while time.monotonic() < deadline and peer not in self._by_peer:
            try:
                self._transport.sendto(_frame(T_PUNCH, self.secret), peer)
            except OSError:
                pass
            await asyncio.sleep(PUNCH_INTERVAL_S)

    def _on_packet(self, data, addr):
        if not data:
            return
        t = data[0]
        if t == T_PUNCH:
            if data[1:1 + SECRET_LEN] != self.secret:
                return                       # wrong code — ignore (also harmlessly drops STUN echoes)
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
        """Ping live sessions, and while idle keep the host's own public mapping from expiring by
        sending a STUN binding request on the tunnel socket (its response is ignored above)."""
        try:
            last_refresh = 0.0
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
                if self._stun_addr and (now - last_refresh) >= MAP_REFRESH_S:
                    last_refresh = now
                    try:                       # refresh our own mapping (hold the NAT port open)
                        tid = os.urandom(12)
                        req = struct.pack(">HHI", nat.BINDING_REQUEST, 0, nat.COOKIE) + tid
                        self._transport.sendto(req, self._stun_addr)
                    except OSError:
                        pass
        except asyncio.CancelledError:
            pass

    def close(self):
        if self._ka_task:
            self._ka_task.cancel()
        for t in list(self._tasks):
            t.cancel()
        for s in list(self.sessions.values()):
            s.close()
        if self._transport:
            self._transport.close()


class JoinerEndpoint:
    """Joiner side: STUN-discover its own mapping (so the host can punch back), punch the host
    continuously, hold one Session. Non-blocking: start() returns at once with the join code; the
    session appears later via on_connected()."""
    def __init__(self, host, secret, sock, ip, port):
        self.host = host            # (ip, port) of the host
        self.secret = secret
        self._sock = sock
        self.ip, self.port = ip, port
        self._transport = None
        self.session = None
        self.on_connected = None    # callback(Session) once the host ACKs
        self._punch_task = None
        self._ka_task = None
        self._loop = None

    @classmethod
    async def start(cls, host_code, loop=None):
        """Decode a HOST code, STUN-discover our own mapping, begin punching. Returns
        (JoinerEndpoint, join_code). Hand join_code to the host; on_connected fires when linked."""
        loop = loop or asyncio.get_event_loop()
        kind, ip, port, secret = decode_code(host_code)
        if kind != KIND_HOST:
            raise ValueError("that code is a join code, not a host's code")
        sock, myip, myport = await loop.run_in_executor(None, nat.discover)
        sock.setblocking(False)
        self = cls((ip, port), secret, sock, myip, myport)
        self._loop = loop
        await loop.create_datagram_endpoint(lambda: _Proto(self), sock=sock)
        self._punch_task = loop.create_task(self._punch())
        join_code, _ = encode_code(myip, myport, secret, KIND_JOIN)
        return self, join_code

    async def _punch(self):
        deadline = time.monotonic() + JOIN_PUNCH_TIMEOUT_S
        while self.session is None and time.monotonic() < deadline:
            try:
                self._transport.sendto(_frame(T_PUNCH, self.secret), self.host)
            except OSError:
                pass
            await asyncio.sleep(PUNCH_INTERVAL_S)

    def _on_packet(self, data, addr):
        if not data:
            return
        t = data[0]
        if t == T_PUNCH_ACK:
            if self.session is None:
                sid = struct.unpack(">H", data[1:3])[0] if len(data) >= 3 else 0
                self.session = Session(self._transport, self.host, self.secret, sid)
                if self._ka_task is None and self._loop is not None:
                    self._ka_task = self._loop.create_task(self._keepalive())
                if self.on_connected:
                    self.on_connected(self.session)
        elif t == T_PUNCH:
            # host punching back; we're already punching, so just note liveness
            if self.session:
                self.session.last_rx = time.monotonic()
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
        if self._punch_task:
            self._punch_task.cancel()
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
        s.on_data = lambda p: s.send(b"echo:" + p)      # host echoes back
    host.on_session = on_sess
    # joiner must reach the host's mapping; on loopback the STUN ext ip is public, so rewrite to 127.
    kind, ip, port, secret = decode_code(code)
    loopcode, _ = encode_code("127.0.0.1", port, secret, KIND_HOST)
    joiner, joincode = await JoinerEndpoint.start(loopcode)
    print("join code:", joincode)
    # restricted-NAT emulation isn't possible on loopback; just confirm the data plane links.
    fut = asyncio.get_event_loop().create_future()
    def on_conn(sess):
        sess.on_data = lambda p: (not fut.done()) and fut.set_result(p)
        sess.send(b"hello")
    joiner.on_connected = on_conn
    reply = await asyncio.wait_for(fut, 5.0)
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
