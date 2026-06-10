"""Wrapper sd_notify minimaliste pour communiquer avec systemd sans dépendance.

Utilisé pour signaler READY=1, WATCHDOG=1, ou STATUS=... depuis un service Python
lancé via systemd avec `Type=notify`. No-op silencieux si NOTIFY_SOCKET absent
(exécution hors systemd).
"""
import os
import socket


def notify(state: str) -> None:
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):  # abstract socket
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.sendto(state.encode("utf-8"), addr)
    except OSError:
        pass


def ready() -> None:
    notify("READY=1")


def watchdog() -> None:
    notify("WATCHDOG=1")


def status(msg: str) -> None:
    notify(f"STATUS={msg}")


async def watchdog_loop(interval: float = 30.0) -> None:
    """Ping périodique systemd. À démarrer via asyncio.create_task ou gather.

    `interval` doit être < `WatchdogSec` du service unit (typiquement /3 ou /4).
    No-op si NOTIFY_SOCKET absent (exécution hors systemd).
    """
    import asyncio
    while True:
        watchdog()
        await asyncio.sleep(interval)
