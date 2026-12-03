import os, socket
p = int(os.environ.get("SECSRV_PORT", "443")); s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", p)); s.listen(); print("fake secsrv on", p, "payload", os.environ.get("SEC_PAYLOAD"), flush=True)
while True: s.accept()[0].close()
