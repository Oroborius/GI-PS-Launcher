"""Passcode co-op tunnel — orchestration. Wires a hole-punched Session's Mux to real game sockets.

Host: run_host() -> (HostRunner, code). For each joiner Session a Mux bridges:
  - accepted reliable streams  -> TCP to the host's local dispatch (127.0.0.1:dispatch_port)
  - passthrough datagrams      -> UDP to the host's local game port (127.0.0.1:game_port); replies back
Joiner: run_joiner(code, ...) -> JoinerRunner. A local TCP listener (the patched client points its
dispatch here) opens one reliable stream per connection; a local UDP listener funnels game datagrams.
Everything flows back over the same hole-punched Session. Pure stdlib.

Loopback full-stack self-test (fake dispatch+game echo servers, client <-> joiner <-> host <-> fakes):
    python3 -m gipsl.cotunnel selftest
"""
import asyncio, socket, sys, threading
from . import tunnel, bridge

READ = 4096


async def _pipe_stream_to_tcp(stream, host, port, loop):
    """Host side: an accepted reliable stream <-> a TCP connection to the local dispatch."""
    try:
        reader, writer = await asyncio.open_connection(host, port)
    except OSError:
        stream.close()
        return
    stream.on_data = lambda d: writer.write(d)
    stream.on_eof = lambda: writer.close()
    try:
        while True:
            data = await reader.read(READ)
            if not data:
                break
            stream.write(data)
    except OSError:
        pass
    stream.close()


class _GameRelay(asyncio.DatagramProtocol):
    """Host side: one UDP socket to the local game port per joiner session. Datagrams the joiner sends
    go to the game port; the game's replies go back over the session as passthrough datagrams."""
    def __init__(self, mux):
        self.mux = mux
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        self.mux.send_dgram(data)          # game -> joiner

    def send(self, data):
        if self.transport:
            self.transport.sendto(data)    # joiner -> game


class HostRunner:
    def __init__(self, endpoint, dispatch_port, game_port):
        self.endpoint = endpoint
        self.dispatch_port = dispatch_port
        self.game_port = game_port
        self.muxes = {}

    async def _on_session(self, sess, loop):
        mux = bridge.Mux(sess.send, loop)
        sess.on_data = mux.on_frame
        relay = _GameRelay(mux)
        await loop.create_datagram_endpoint(lambda: relay,
                                            remote_addr=("127.0.0.1", self.game_port))
        mux.on_accept = lambda st: loop.create_task(
            _pipe_stream_to_tcp(st, "127.0.0.1", self.dispatch_port, loop))
        mux.on_dgram = relay.send
        self.muxes[sess.sid] = (mux, relay)

    def close(self):
        for mux, relay in self.muxes.values():
            if relay.transport:
                relay.transport.close()
        self.endpoint.close()


async def run_host(dispatch_port=8088, game_port=22101, loop=None):
    """Start hosting: STUN-discover, listen for joiners, bridge each to the local server. Returns
    (HostRunner, code). Share `code` with friends."""
    loop = loop or asyncio.get_event_loop()
    endpoint, code = await tunnel.HostEndpoint.start(loop)
    runner = HostRunner(endpoint, dispatch_port, game_port)
    endpoint.on_session = lambda sess: loop.create_task(runner._on_session(sess, loop))
    return runner, code


class _JoinerGame(asyncio.DatagramProtocol):
    """Joiner side: local UDP listener the client sends game traffic to. Remembers the client addr to
    route the host's replies back."""
    def __init__(self, mux):
        self.mux = mux
        self.transport = None
        self.client = None

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        self.client = addr
        self.mux.send_dgram(data)          # client -> host

    def deliver(self, data):
        if self.transport and self.client:
            self.transport.sendto(data, self.client)   # host -> client


class JoinerRunner:
    def __init__(self, endpoint, mux, server, game):
        self.endpoint = endpoint
        self.mux = mux
        self.server = server      # asyncio TCP server (local dispatch listener)
        self.game = game          # _JoinerGame

    def close(self):
        if self.server:
            self.server.close()
        if self.game and self.game.transport:
            self.game.transport.close()
        self.endpoint.close()


async def run_joiner(code, local_dispatch_port, local_game_port, loop=None):
    """Join a host by code. Starts local listeners the patched client points at:
    dispatch -> 127.0.0.1:local_dispatch_port (TCP), game -> 127.0.0.1:local_game_port (UDP).
    Raises TimeoutError if the host can't be reached (offline / hostile NAT)."""
    loop = loop or asyncio.get_event_loop()
    endpoint = await tunnel.JoinerEndpoint.connect(code, loop)
    sess = endpoint.session
    mux = bridge.Mux(sess.send, loop)
    sess.on_data = mux.on_frame

    async def handle_client(reader, writer):
        stream = mux.open_stream(bridge.DST_DISPATCH)
        stream.on_data = lambda d: writer.write(d)
        stream.on_eof = lambda: writer.close()
        try:
            while True:
                data = await reader.read(READ)
                if not data:
                    break
                stream.write(data)
        except OSError:
            pass
        stream.close()

    server = await asyncio.start_server(handle_client, "127.0.0.1", local_dispatch_port)
    game = _JoinerGame(mux)
    await loop.create_datagram_endpoint(lambda: game, local_addr=("127.0.0.1", local_game_port))
    mux.on_dgram = game.deliver
    return JoinerRunner(endpoint, mux, server, game)


class TunnelService:
    """Runs the tunnel's asyncio loop in a background thread so it coexists with tkinter's mainloop.
    The GUI calls host()/join()/stop() from its own thread; work is marshalled onto the loop thread.
    host()/join() block (with a timeout) and should be called off the Tk thread (e.g. via start_job)."""
    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, name="coop-tunnel", daemon=True)
        self._started = threading.Event()
        self._runner = None          # HostRunner or JoinerRunner
        self.code = None

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self._started.set()
        try:
            self.loop.run_forever()
        finally:
            self.loop.close()

    def start(self):
        if not self._thread.is_alive():
            self._thread.start()
            self._started.wait(3)

    def host(self, dispatch_port=8088, game_port=22101, timeout=20):
        """Begin hosting; returns the shareable code. Raises on failure (e.g. no STUN reachable)."""
        self.start()
        fut = asyncio.run_coroutine_threadsafe(
            run_host(dispatch_port, game_port, self.loop), self.loop)
        self._runner, self.code = fut.result(timeout)
        return self.code

    def join(self, code, local_dispatch_port, local_game_port, timeout=25):
        """Join a host by code; local listeners come up. Raises TimeoutError if unreachable."""
        self.start()
        fut = asyncio.run_coroutine_threadsafe(
            run_joiner(code, local_dispatch_port, local_game_port, self.loop), self.loop)
        self._runner = fut.result(timeout)
        return True

    def is_active(self):
        return self._runner is not None

    def stop(self):
        r, self._runner, self.code = self._runner, None, None
        if r is not None:
            self.loop.call_soon_threadsafe(r.close)

    def shutdown(self):
        self.stop()
        self.loop.call_soon_threadsafe(self.loop.stop)


# ---------------------------------------------------------------- self-test
async def _selftest():
    """client <-> joiner-listener <-> Session <-> host <-> fake dispatch(TCP)/game(UDP) echo servers."""
    loop = asyncio.get_event_loop()

    # fake host-local servers
    async def disp_echo(r, w):
        while True:
            d = await r.read(READ)
            if not d:
                break
            w.write(b"D:" + d)
            await w.drain()
        w.close()
    disp_srv = await asyncio.start_server(disp_echo, "127.0.0.1", 18088)

    class GEcho(asyncio.DatagramProtocol):
        def datagram_received(self, data, addr):
            self.transport.sendto(b"G:" + data, addr)
        def connection_made(self, t):
            self.transport = t
    await loop.create_datagram_endpoint(GEcho, local_addr=("127.0.0.1", 18101))

    host, code = await run_host(dispatch_port=18088, game_port=18101, loop=loop)
    ip, port, secret = tunnel.decode_code(code)
    loopcode, _ = tunnel.encode_code("127.0.0.1", port, secret)
    joiner = await run_joiner(loopcode, 19088, 19101, loop=loop)
    await asyncio.sleep(0.2)

    # client: dispatch TCP through the tunnel
    r, w = await asyncio.open_connection("127.0.0.1", 19088)
    w.write(b"hello-dispatch")
    await w.drain()
    disp_reply = await asyncio.wait_for(r.read(READ), 5.0)
    w.close()

    # client: game UDP through the tunnel
    gsock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    gsock.setblocking(False)
    gsock.bind(("127.0.0.1", 0))
    gfut = loop.create_future()
    class GClient(asyncio.DatagramProtocol):
        def datagram_received(self, data, addr):
            if not gfut.done():
                gfut.set_result(data)
    await loop.create_datagram_endpoint(lambda: GClient(), sock=gsock)
    gsock.sendto(b"ping-game", ("127.0.0.1", 19101))
    try:
        game_reply = await asyncio.wait_for(gfut, 5.0)
    except asyncio.TimeoutError:
        game_reply = b"(none)"

    ok_d = disp_reply == b"D:hello-dispatch"
    ok_g = game_reply == b"G:ping-game"
    print("dispatch:", disp_reply, "ok=", ok_d)
    print("game:    ", game_reply, "ok=", ok_g)
    joiner.close(); host.close(); disp_srv.close()
    print("SELFTEST:", "PASS" if (ok_d and ok_g) else "FAIL")
    return ok_d and ok_g


def _servicetest():
    """Two TunnelService instances (host + joiner) on loopback: host hands out a code, joiner connects
    through its own thread/loop. Validates the asyncio-in-thread bridge the GUI uses."""
    hostsvc = TunnelService()
    code = hostsvc.host(dispatch_port=18088, game_port=18101)
    print("host code:", code)
    ip, port, secret = tunnel.decode_code(code)
    loopcode, _ = tunnel.encode_code("127.0.0.1", port, secret)
    joinsvc = TunnelService()
    ok = False
    try:
        joinsvc.join(loopcode, 19088, 19101, timeout=15)
        ok = joinsvc.is_active() and hostsvc.is_active()
        print("joiner connected; host active=", hostsvc.is_active())
    except Exception as e:
        print("join failed:", e)
    joinsvc.shutdown()
    hostsvc.shutdown()
    print("SERVICETEST:", "PASS" if ok else "FAIL")
    return ok


def _main(argv):
    if len(argv) >= 2 and argv[1] == "selftest":
        return 0 if asyncio.run(_selftest()) else 1
    if len(argv) >= 2 and argv[1] == "servicetest":
        return 0 if _servicetest() else 1
    print("usage: python3 -m gipsl.cotunnel {selftest|servicetest}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv))
