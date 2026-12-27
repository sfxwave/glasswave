import os
import socket
import tempfile

# Before anything imports glasswave: a private state folder and free ports, so tests never meet a real daemon.
os.environ["GLASSWAVE_HOME"] = tempfile.mkdtemp(prefix="glasswave-test-")
for var in ("GLASSWAVE_PORT", "GLASSWAVE_CDP_PORT"):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        os.environ[var] = str(s.getsockname()[1])
