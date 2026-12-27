"""pymobiledevice3's CLI for a Wi-Fi iPhone, without a heartbeat of its own.

The iPhone keeps one heartbeat verdict per host: when any of this host's heartbeat connections closes, it drops the
services of all of them. the daemon holds the only heartbeat (WifiAnchor), so everything else must not open one."""
import sys

from pymobiledevice3.lockdown import TcpLockdownClient


async def _none(self) -> None:
    return None


TcpLockdownClient._ensure_heartbeat = _none

from pymobiledevice3.__main__ import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
