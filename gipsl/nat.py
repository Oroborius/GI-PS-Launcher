"""NAT discovery for the passcode co-op tunnel. Pure stdlib (no pip, no install).

A UDP socket behind a home router gets a public "mapping" (ext IP:port) that peers
can reach. STUN (RFC 5389) is a tiny request to a public server that echoes back
that mapping. We use it for two things:

- discover(): learn this socket's public ip:port so it can go into the host code.
- classify_nat(): is the mapping endpoint-INDEPENDENT (cone -> hole-punch works)
  or endpoint-DEPENDENT (symmetric -> a direct peer link can't be predicted)?
  The valid test is ONE local socket -> several STUN servers: same external port
  across servers = cone; a different port per server = symmetric.

No credentials, no account; public STUN servers only. Standalone:
    python3 -m gipsl.nat          # probe this network, print mapping + NAT type
"""
import socket, struct, os, sys

COOKIE = 0x2112A442
BINDING_REQUEST = 0x0001
BINDING_RESPONSE = 0x0101
XOR_MAPPED_ADDRESS = 0x0020
MAPPED_ADDRESS = 0x0001

# Public STUN servers (host, port). First that answers wins for discover().
DEFAULT_STUN = [
    ("stun.l.google.com", 19302),
    ("stun.cloudflare.com", 3478),
    ("stun1.l.google.com", 19302),
    ("stun.nextcloud.com", 3478),
]


def _parse_mapping(data):
    """Pull an (ip, port) out of a STUN binding response, or None."""
    if len(data) < 20 or data[0] << 8 | data[1] != BINDING_RESPONSE:
        return None
    i = 20
    fallback = None
    while i + 4 <= len(data):
        atype, alen = struct.unpack(">HH", data[i:i + 4])
        val = data[i + 4:i + 4 + alen]
        if atype == XOR_MAPPED_ADDRESS and len(val) >= 8:
            port = struct.unpack(">H", val[2:4])[0] ^ (COOKIE >> 16)
            ip = struct.unpack(">I", val[4:8])[0] ^ COOKIE
            return socket.inet_ntoa(struct.pack(">I", ip)), port
        if atype == MAPPED_ADDRESS and len(val) >= 8:  # pre-RFC5389 servers
            port = struct.unpack(">H", val[2:4])[0]
            fallback = (socket.inet_ntoa(val[4:8]), port)
        i += 4 + alen + ((4 - alen % 4) % 4)
    return fallback


def query(sock, server, port, timeout=3.0):
    """Send one STUN binding request on `sock`; return ((ip,port), None) or (None, err).

    Reusing the SAME socket across servers is what makes classify_nat() valid.
    """
    try:
        addr = socket.gethostbyname(server)
    except OSError as e:
        return None, f"dns {server}: {e}"
    tid = os.urandom(12)
    req = struct.pack(">HHI", BINDING_REQUEST, 0, COOKIE) + tid
    old = sock.gettimeout()
    sock.settimeout(timeout)
    try:
        sock.sendto(req, (addr, port))
        # Read until we see a binding response (ignore stray datagrams).
        for _ in range(4):
            data, _src = sock.recvfrom(1024)
            m = _parse_mapping(data)
            if m:
                return m, None
        return None, f"{server}: no binding response"
    except OSError as e:
        return None, f"{server}: {e}"
    finally:
        sock.settimeout(old)


def discover(local_port=0, servers=None):
    """Bind a UDP socket and learn its public mapping.

    Returns (sock, public_ip, public_port) — the socket stays OPEN and bound so the
    caller can hole-punch from the very same mapping. Raises OSError if no STUN
    server answered. local_port=0 picks an ephemeral port.
    """
    servers = servers or DEFAULT_STUN
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("", local_port))
    for server, port in servers:
        mapping, _err = query(sock, server, port)
        if mapping:
            return sock, mapping[0], mapping[1]
    sock.close()
    raise OSError("no STUN server reachable")


def classify_nat(servers=None):
    """Probe several STUN servers from ONE socket and classify the NAT.

    Returns a dict: {ip, nat, ports, local_port, mappings, hole_punch}.
    nat is "cone" (hole-punch works), "symmetric" (needs a relay), or "unknown".
    """
    servers = servers or DEFAULT_STUN
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("", 0))
    local_port = sock.getsockname()[1]
    mappings = []
    for server, port in servers:
        mapping, _err = query(sock, server, port)
        if mapping:
            mappings.append(mapping)
    sock.close()
    if len(mappings) < 2:
        return {"ip": mappings[0][0] if mappings else None, "nat": "unknown",
                "ports": sorted({m[1] for m in mappings}), "local_port": local_port,
                "mappings": mappings, "hole_punch": None}
    ports = sorted({m[1] for m in mappings})
    nat = "cone" if len(ports) == 1 else "symmetric"
    return {"ip": mappings[0][0], "nat": nat, "ports": ports,
            "local_port": local_port, "mappings": mappings,
            "hole_punch": nat == "cone"}


def _main():
    info = classify_nat()
    if not info["ip"]:
        print("No STUN server answered — can't probe this network.", file=sys.stderr)
        return 2
    print(f"public IP   : {info['ip']}")
    print(f"local port  : {info['local_port']}")
    print(f"ext port(s) : {info['ports']}")
    if info["nat"] == "cone":
        print("NAT type    : cone (endpoint-independent) -> hole-punch WILL work")
    elif info["nat"] == "symmetric":
        print("NAT type    : symmetric -> direct hole-punch won't work here (needs a relay)")
    else:
        print("NAT type    : unknown (not enough STUN responses)")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
