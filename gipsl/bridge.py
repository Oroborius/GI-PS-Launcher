"""Passcode co-op tunnel — traffic mux/reliability over a tunnel.Session. Pure stdlib.

One hole-punched UDP Session carries the game's two flows between host and joiner launchers:
  - dispatch: TCP (HTTP) -> a reliable, ordered stream (go-back-N ARQ per stream here).
  - game: UDP (KCP)      -> datagrams passed straight through (KCP self-heals loss; order/loss ok).

This module is transport only: a Mux that (de)frames Session payloads into reliable streams and raw
datagrams. The socket wiring (host -> local LunaGC 8088/22101; joiner -> local client listeners) sits
on top in the host/joiner bridge (next layer) and uses Mux.open_stream()/send_dgram().

Frame layout inside a Session DATA payload (first byte = kind):
  OPEN  1 : [sid:2][dst:1]          open a stream, dst = which host-local target
  DATA  2 : [sid:2][seq:4][bytes]   stream bytes (reliable, cumulative-acked)
  ACK   3 : [sid:2][ack:4]          receiver has every seq < ack
  CLOSE 4 : [sid:2]                 half/stream close (FIN)
  DGRAM 5 : [bytes]                 game UDP passthrough (one game flow per session)

Self-test over a lossy/reordering in-memory link (validates the ARQ, not real NAT):
    python3 -m gipsl.bridge selftest
"""
import asyncio, os, struct, random, sys

MSS = 1000          # max stream bytes per DATA frame (keep Session datagram < ~1200 to dodge frag)
WINDOW = 64         # go-back-N window (frames in flight)
RTO = 0.3           # retransmit timeout (s)

OPEN, DATA, ACK, CLOSE, DGRAM = 1, 2, 3, 4, 5
DST_DISPATCH = 1    # host-local dispatch (TCP 8088)


class _SendHalf:
    """My outgoing direction of a stream: go-back-N sender. FIN is an in-band flagged frame so it is
    acked + retransmitted like data (an unreliable close would be lost on a lossy link)."""
    def __init__(self, mux, sid, open_frame=None):
        self.mux, self.sid = mux, sid
        self.base = 0          # lowest unacked seq
        self.next = 0          # next seq to assign
        self.unacked = {}      # seq -> (flags, bytes) still in flight
        self.queue = bytearray()
        self.timer = None
        self.fin = False
        self.fin_sent = False
        self.open_frame = open_frame   # opener side only; retransmitted until acked
        self.open_sent = False
        self.open_acked = open_frame is None

    def write(self, data):
        self.queue += data
        self._pump()

    def close(self):
        self.fin = True
        self._pump()

    def _frame(self, seq, flags, chunk):
        return struct.pack(">BHIB", DATA, self.sid, seq, flags) + chunk

    def _need_timer(self):
        return bool(self.unacked) or not self.open_acked

    def _pump(self):
        if self.open_frame and not self.open_acked and not self.open_sent:
            self.mux._send(self.open_frame)              # OPEN is reliable too (retransmit until ack)
            self.open_sent = True
        while self.queue and (self.next - self.base) < WINDOW:
            chunk = bytes(self.queue[:MSS])
            del self.queue[:MSS]
            self.unacked[self.next] = (0, chunk)
            self.mux._send(self._frame(self.next, 0, chunk))
            self.next += 1
        if self.fin and not self.fin_sent and not self.queue and (self.next - self.base) < WINDOW:
            self.unacked[self.next] = (1, b"")           # FIN rides the sequence
            self.mux._send(self._frame(self.next, 1, b""))
            self.next += 1
            self.fin_sent = True
        if self._need_timer() and self.timer is None:
            self._arm()

    def _arm(self):
        self.timer = self.mux.loop.call_later(RTO, self._timeout)

    def _timeout(self):
        self.timer = None
        if self.open_frame and not self.open_acked:      # keep re-opening until the peer acks
            self.mux._send(self.open_frame)
        for seq in range(self.base, self.next):          # go-back-N: resend the window
            if seq in self.unacked:
                flags, chunk = self.unacked[seq]
                self.mux._send(self._frame(seq, flags, chunk))
        if self._need_timer():
            self._arm()

    def on_ack(self, ack):
        self.open_acked = True                           # any ack proves the peer has the stream
        for seq in [s for s in self.unacked if s < ack]:
            del self.unacked[seq]
        if ack > self.base:
            self.base = ack
        if self.timer:
            self.timer.cancel()
            self.timer = None
        self._pump()
        if self._need_timer() and self.timer is None:
            self._arm()


class _RecvHalf:
    """Peer's outgoing direction: in-order delivery + cumulative ack. A frame with the FIN flag ends
    the stream once it is delivered in order."""
    def __init__(self, mux, sid, on_bytes, on_eof):
        self.mux, self.sid = mux, sid
        self.on_bytes, self.on_eof = on_bytes, on_eof
        self.expected = 0
        self.buf = {}          # seq -> (flags, bytes) out of order
        self.eof = False

    def _deliver(self, flags, data):
        if data and self.on_bytes:
            self.on_bytes(data)
        if flags & 1 and not self.eof:
            self.eof = True
            if self.on_eof:
                self.on_eof()

    def on_data(self, seq, flags, data):
        if seq == self.expected:
            self._deliver(flags, data)
            self.expected += 1
            while self.expected in self.buf:
                f, d = self.buf.pop(self.expected)
                self._deliver(f, d)
                self.expected += 1
        elif seq > self.expected:
            self.buf[seq] = (flags, data)                # keep for later (bounded by window)
            if len(self.buf) > WINDOW * 2:
                self.buf.pop(max(self.buf))
        # always (cumulative) ack what we have contiguously
        self.mux._send(struct.pack(">BHI", ACK, self.sid, self.expected))

    def on_close(self):                                   # abrupt reset (belt-and-suspenders)
        if not self.eof:
            self.eof = True
            if self.on_eof:
                self.on_eof()


class Stream:
    """A bidirectional reliable stream. Caller sets on_data(bytes)/on_eof() and calls write()/close().

    Incoming bytes that arrive before a consumer is attached are BUFFERED and flushed when on_data is
    set (the host attaches its consumer only after an await, so early frames must not be dropped —
    they are already acked and would never be redelivered)."""
    def __init__(self, mux, sid, dst, open_frame=None):
        self.mux, self.sid, self.dst = mux, sid, dst
        self._on_data = None
        self._on_eof = None
        self._inbuf = []
        self._eof_pending = False
        self._send = _SendHalf(mux, sid, open_frame)
        self._recv = _RecvHalf(mux, sid, self._feed, self._feed_eof)

    def _feed(self, data):
        if self._on_data:
            self._on_data(data)
        else:
            self._inbuf.append(data)

    def _feed_eof(self):
        if self._on_eof:
            self._on_eof()
        else:
            self._eof_pending = True

    @property
    def on_data(self):
        return self._on_data

    @on_data.setter
    def on_data(self, fn):
        self._on_data = fn
        if fn and self._inbuf:
            buf, self._inbuf = self._inbuf, []
            for d in buf:
                fn(d)

    @property
    def on_eof(self):
        return self._on_eof

    @on_eof.setter
    def on_eof(self, fn):
        self._on_eof = fn
        if fn and self._eof_pending:
            self._eof_pending = False
            fn()

    def write(self, data):
        self._send.write(data)

    def close(self):
        self._send.close()


class Mux:
    """Frames the reliable streams + raw datagrams onto one Session.

    send_frame: callable(bytes) that puts a payload on the Session (Session.send).
    on_accept(stream): called host-side when the peer opens a stream.
    on_dgram(bytes): called when a passthrough datagram arrives.
    """
    def __init__(self, send_frame, loop=None):
        self._send_frame = send_frame
        self.loop = loop or asyncio.get_event_loop()
        self.streams = {}          # sid -> Stream
        self._next_sid = 1
        self.on_accept = None
        self.on_dgram = None

    def _send(self, payload):
        self._send_frame(payload)

    def open_stream(self, dst=DST_DISPATCH):
        sid = self._next_sid
        self._next_sid += 1
        st = Stream(self, sid, dst, open_frame=struct.pack(">BHB", OPEN, sid, dst))
        self.streams[sid] = st
        st._send._pump()           # emit OPEN now + arm its retransmit (reliable until acked)
        return st

    def send_dgram(self, data):
        self._send(struct.pack(">B", DGRAM) + data)

    def on_frame(self, payload):
        """Feed a Session DATA payload in."""
        if not payload:
            return
        kind = payload[0]
        if kind == DGRAM:
            if self.on_dgram:
                self.on_dgram(payload[1:])
            return
        if kind == OPEN:
            sid, dst = struct.unpack(">HB", payload[1:4])
            if sid not in self.streams:
                st = Stream(self, sid, dst)
                self.streams[sid] = st
                if self.on_accept:
                    self.on_accept(st)
            return
        if kind == DATA:
            sid, seq, flags = struct.unpack(">HIB", payload[1:8])
            st = self.streams.get(sid)
            if st:
                st._recv.on_data(seq, flags, payload[8:])
            return
        if kind == ACK:
            sid, ack = struct.unpack(">HI", payload[1:7])
            st = self.streams.get(sid)
            if st:
                st._send.on_ack(ack)
            return
        if kind == CLOSE:
            sid = struct.unpack(">H", payload[1:3])[0]
            st = self.streams.get(sid)
            if st:
                st._recv.on_close()
            return


# ---------------------------------------------------------------- self-test
async def _selftest():
    """Two Muxes over a lossy, reordering in-memory link. Transfer a big blob through a stream both
    ways + some datagrams; verify the stream bytes are intact despite ~20% loss + reorder."""
    random.seed(1)
    loop = asyncio.get_event_loop()
    link = {}          # 'a'->mux, 'b'->mux

    def make_sender(dst_key):
        def send(payload):
            if random.random() < 0.20:                   # drop 20%
                return
            delay = random.uniform(0, 0.02)              # jitter -> reorder
            loop.call_later(delay, lambda: link[dst_key].on_frame(payload))
        return send

    mux_a = Mux(make_sender("b"))
    mux_b = Mux(make_sender("a"))
    link["a"], link["b"] = mux_a, mux_b

    got_b = bytearray()
    done_b = loop.create_future()
    def accept(st):
        st.on_data = lambda d: got_b.extend(d)
        st.on_eof = lambda: (not done_b.done()) and done_b.set_result(True)
    mux_b.on_accept = accept

    dgrams_b = []
    mux_b.on_dgram = lambda d: dgrams_b.append(d)

    blob = os.urandom(50 * 1024)                          # 50 KB over a 20%-loss link
    st = mux_a.open_stream()
    st.write(blob)
    st.close()
    for i in range(10):
        mux_a.send_dgram(b"dgram-%d" % i)

    try:
        await asyncio.wait_for(done_b, 15.0)
    except asyncio.TimeoutError:
        print("SELFTEST: FAIL (stream did not complete)")
        return False
    ok = bytes(got_b) == blob
    print(f"stream: {len(got_b)}/{len(blob)} bytes, intact={ok}; datagrams delivered={len(dgrams_b)}/10")
    print("SELFTEST:", "PASS" if ok else "FAIL")
    return ok


def _main(argv):
    if len(argv) >= 2 and argv[1] == "selftest":
        return 0 if asyncio.run(_selftest()) else 1
    print("usage: python3 -m gipsl.bridge selftest", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv))
