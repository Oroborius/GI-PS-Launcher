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
    def __init__(self, endpoint, dispatch_port, game_port, target_host="127.0.0.1"):
        self.endpoint = endpoint
        self.dispatch_port = dispatch_port
        self.game_port = game_port
        self.target_host = target_host     # where the host's own server lives (default: loopback)
        self.muxes = {}

    async def _on_session(self, sess, loop):
        mux = bridge.Mux(sess.send, loop)
        sess.on_data = mux.on_frame
        relay = _GameRelay(mux)
        await loop.create_datagram_endpoint(lambda: relay,
                                            remote_addr=(self.target_host, self.game_port))
        mux.on_accept = lambda st: loop.create_task(
            _pipe_stream_to_tcp(st, self.target_host, self.dispatch_port, loop))
        mux.on_dgram = relay.send
        self.muxes[sess.sid] = (mux, relay)

    def add_joiner(self, join_code):
        """Register a friend's JOIN code so the host punches toward them (opens its own filter).
        Returns the joiner's (ip, port). Raises ValueError on a bad/foreign code."""
        return self.endpoint.add_joiner(join_code)

    def close(self):
        for mux, relay in self.muxes.values():
            if relay.transport:
                relay.transport.close()
        self.endpoint.close()


async def run_host(dispatch_port=8088, game_port=22101, target_host="127.0.0.1", loop=None):
    """Start hosting: STUN-discover, listen for joiners, bridge each to the host's server. Returns
    (HostRunner, code). Share `code` with friends. target_host is where the server listens (default
    loopback; a container/LAN IP when the server isn't on the launcher's own loopback)."""
    loop = loop or asyncio.get_event_loop()
    endpoint, code = await tunnel.HostEndpoint.start(loop)
    runner = HostRunner(endpoint, dispatch_port, game_port, target_host)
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
        if self.mux:
            self.mux.send_dgram(data)      # client -> host (dropped until the session connects)

    def deliver(self, data):
        if self.transport and self.client:
            self.transport.sendto(data, self.client)   # host -> client


class JoinerRunner:
    def __init__(self, endpoint, join_code, server, game):
        self.endpoint = endpoint
        self.join_code = join_code    # hand this to the host
        self.server = server          # asyncio TCP server (local dispatch listener)
        self.game = game              # _JoinerGame
        self.mux = None               # set once the session connects

    def close(self):
        if self.server:
            self.server.close()
        if self.game and self.game.transport:
            self.game.transport.close()
        self.endpoint.close()


async def run_joiner(host_code, local_dispatch_port, local_game_port, on_connected=None, loop=None):
    """Join a host by its HOST code (bidirectional punch). Returns (JoinerRunner, join_code) at once
    — hand join_code to the host; the local listeners (dispatch TCP, game UDP) come up immediately
    and start forwarding once the session connects (on_connected fires then). Raises ValueError on a
    malformed/wrong-kind code."""
    loop = loop or asyncio.get_event_loop()
    endpoint, join_code = await tunnel.JoinerEndpoint.start(host_code, loop)
    game = _JoinerGame(None)          # mux attached on connect
    await loop.create_datagram_endpoint(lambda: game, local_addr=("127.0.0.1", local_game_port))
    runner = JoinerRunner(endpoint, join_code, None, game)

    def _connected(sess):
        mux = bridge.Mux(sess.send, loop)
        sess.on_data = mux.on_frame
        game.mux = mux
        mux.on_dgram = game.deliver
        runner.mux = mux
        if on_connected:
            on_connected()
    endpoint.on_connected = _connected

    async def handle_client(reader, writer):
        # the client only connects here after the user sees "connected" and presses Launch, but
        # wait briefly for the session just in case.
        for _ in range(300):
            if runner.mux is not None:
                break
            await asyncio.sleep(0.1)
        mux = runner.mux
        if mux is None:
            writer.close()
            return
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

    runner.server = await asyncio.start_server(handle_client, "127.0.0.1", local_dispatch_port)
    return runner, join_code


class TunnelService:
    """Runs the tunnel's asyncio loop in a background thread so it coexists with tkinter's mainloop.
    The GUI calls host()/join()/stop() from its own thread; work is marshalled onto the loop thread.
    host()/join() block (with a timeout) and should be called off the Tk thread (e.g. via start_job)."""
    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, name="coop-tunnel", daemon=True)
        self._started = threading.Event()
        self._runner = None          # HostRunner or JoinerRunner
        self.host_code = None
        self.join_code = None
        self._connected = threading.Event()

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

    def host(self, dispatch_port=8088, game_port=22101, target_host="127.0.0.1", timeout=20):
        """Begin hosting; returns the shareable HOST code. Raises on failure (e.g. no STUN)."""
        self.start()
        fut = asyncio.run_coroutine_threadsafe(
            run_host(dispatch_port, game_port, target_host, self.loop), self.loop)
        self._runner, self.host_code = fut.result(timeout)
        return self.host_code

    def add_joiner(self, join_code, timeout=10):
        """Host side: register a friend's JOIN code. Returns their (ip, port); raises on a bad code."""
        async def _add():
            return self._runner.add_joiner(join_code)
        fut = asyncio.run_coroutine_threadsafe(_add(), self.loop)
        return fut.result(timeout)

    def join(self, host_code, local_dispatch_port, local_game_port, timeout=25):
        """Join by HOST code. Returns the JOIN code to hand back to the host; connection happens
        later (poll is_connected()). Raises on a malformed/wrong-kind code."""
        self.start()
        self._connected.clear()
        fut = asyncio.run_coroutine_threadsafe(
            run_joiner(host_code, local_dispatch_port, local_game_port, self._connected.set, self.loop),
            self.loop)
        self._runner, self.join_code = fut.result(timeout)
        return self.join_code

    def is_connected(self):
        return self._connected.is_set()

    def is_active(self):
        return self._runner is not None

    def stop(self):
        r, self._runner, self.host_code, self.join_code = self._runner, None, None, None
        self._connected.clear()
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
    kind, ip, port, secret = tunnel.decode_code(code)
    loopcode, _ = tunnel.encode_code("127.0.0.1", port, secret, tunnel.KIND_HOST)
    connected = loop.create_future()
    joiner, joincode = await run_joiner(
        loopcode, 19088, 19101,
        on_connected=lambda: (not connected.done()) and connected.set_result(True), loop=loop)
    # On loopback the host receives the joiner's punch directly (no NAT filtering), so no add_joiner
    # is needed; just wait for the session to establish.
    await asyncio.wait_for(connected, 5.0)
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
    import time
    hostsvc = TunnelService()
    code = hostsvc.host(dispatch_port=18088, game_port=18101)
    print("host code:", code)
    kind, ip, port, secret = tunnel.decode_code(code)
    loopcode, _ = tunnel.encode_code("127.0.0.1", port, secret, tunnel.KIND_HOST)
    joinsvc = TunnelService()
    ok = False
    try:
        joincode = joinsvc.join(loopcode, 19088, 19101, timeout=15)
        print("join code:", joincode)
        # loopback: host gets the joiner's punch directly; just wait for the session.
        for _ in range(50):
            if joinsvc.is_connected():
                break
            time.sleep(0.1)
        ok = joinsvc.is_connected() and hostsvc.is_active()
        print("joiner connected=", joinsvc.is_connected(), "host active=", hostsvc.is_active())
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
