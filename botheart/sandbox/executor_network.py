"""Per-task IPv4 networking. All parent rules live in the executor container netns."""
from __future__ import annotations

import asyncio
import ipaddress
import json
import re

# Includes IANA non-global, multicast, documentation, benchmark and reserved ranges.
DENIED_IPV4 = (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8",
    "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24",
    "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24",
    "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4",
)


def public_ipv4(address: str, denied=()) -> bool:
    ip = ipaddress.ip_address(address)
    return isinstance(ip, ipaddress.IPv4Address) and ip.is_global and not any(
        ip in ipaddress.IPv4Network(network, strict=False) for network in (*DENIED_IPV4, *denied)
    )


async def _drain(stream, limit: int) -> bytes:
    data = bytearray()
    while chunk := await stream.read(16384):
        if len(data) < limit:
            data.extend(chunk[:limit - len(data)])
    return bytes(data)


async def command(*args: str, input: str | None = None, timeout: float = 20) -> str:
    """Bound command output and always reap failed/cancelled helper processes."""
    process = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.PIPE if input is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    readers = [asyncio.create_task(_drain(process.stdout, 262144)), asyncio.create_task(_drain(process.stderr, 65536))]
    async def finish():
        if input is not None:
            try:
                process.stdin.write(input.encode())
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                process.stdin.close()
        await process.wait()
        return await asyncio.gather(*readers)
    try:
        stdout, stderr = await asyncio.wait_for(finish(), timeout)
    except BaseException:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.wait()
        for reader in readers:
            reader.cancel()
        await asyncio.gather(*readers, return_exceptions=True)
        raise
    if process.returncode:
        raise RuntimeError(f"{' '.join(args[:4])}: {stderr.decode(errors='replace')[:1000]}")
    return stdout.decode(errors="replace")


async def network_environment() -> tuple[str, tuple[str, ...]]:
    routes = json.loads(await command("ip", "-j", "-4", "route", "show", "default"))
    route = next((item for item in routes if item.get("dev")), None)
    if route is None:
        raise RuntimeError("Executor has no IPv4 default route")
    external = route["dev"]
    if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,15}", external):
        raise RuntimeError("Invalid default route interface")
    rows = json.loads(await command("ip", "-j", "-4", "address", "show"))
    addresses = [str(ipaddress.IPv4Address(info["local"])) for row in rows
                 for info in row.get("addr_info", ()) if info.get("family") == "inet"]
    addresses.extend(str(ipaddress.IPv4Address(item["gateway"])) for item in routes if item.get("gateway"))
    return external, tuple(addresses)


class OfflineTaskNetwork:
    """A fresh network namespace with no external interfaces."""

    def __init__(self, task_id: str):
        if not re.fullmatch(r'[a-f0-9]{32}', task_id):
            raise ValueError('Invalid task id')
        self.name = 'bh-off-' + task_id

    @property
    def namespace_path(self) -> str:
        return '/run/netns/' + self.name

    async def create(self):
        await command('ip', 'netns', 'add', self.name)

    async def destroy(self):
        try:
            await command('ip', 'netns', 'delete', self.name)
        except Exception as exc:
            if not any(text in str(exc) for text in ('No such', 'Cannot find', 'does not exist')):
                raise


class TaskNetwork:
    """A veth joins the OCI network namespace to this container; no host rules."""
    def __init__(self, task_id: str, denied):
        if not re.fullmatch(r"[a-f0-9]{32}", task_id):
            raise ValueError("Invalid task id")
        self.name = "bh-" + task_id[:12]
        self.host = "bhv" + task_id[:10]
        self.table = "bh_" + task_id[:12]
        self.denied = tuple(str(ipaddress.IPv4Network(item, strict=False)) for item in denied)
        self.host_ip = "100.127.0.1"
        self.peer_ip = "100.127.0.2"

    @property
    def namespace_path(self) -> str:
        return "/run/netns/" + self.name

    def rules(self, external: str, local_addresses) -> str:
        denied = ", ".join(sorted(set((*DENIED_IPV4, *self.denied,
                                        *(str(ipaddress.IPv4Address(item)) for item in local_addresses)))))
        # Filtering is outside runsc's netstack, before the container's NAT, and
        # cannot be changed by the sandbox even if it gains root in its rootfs.
        return f'''table inet {self.table} {{
 chain input {{ type filter hook input priority -20; policy accept;
  iifname "{self.host}" drop
 }}
 chain forward {{ type filter hook forward priority -20; policy accept;
  iifname "{self.host}" meta nfproto ipv6 drop
  oifname "{self.host}" meta nfproto ipv6 drop
  iifname "{self.host}" ip saddr != {self.peer_ip} drop
  iifname "{self.host}" ip daddr {{ {denied} }} drop
  iifname "{self.host}" oifname != "{external}" drop
  iifname "{self.host}" ct state invalid drop
  iifname "{self.host}" ct state new,established,related accept
  iifname "{self.host}" drop
  oifname "{self.host}" iifname "{external}" ip daddr {self.peer_ip} ct state established,related accept
  oifname "{self.host}" drop
 }}
}}
table ip {self.table} {{
 chain postrouting {{ type nat hook postrouting priority srcnat; policy accept;
  ip saddr {self.peer_ip} oifname "{external}" masquerade
 }}
}}
'''

    async def create(self):
        external, local = await network_environment()
        # Install deny policy before bringing either end up.
        await command("nft", "-f", "-", input=self.rules(external, local))
        await command("ip", "netns", "add", self.name)
        await command("ip", "link", "add", self.host, "type", "veth", "peer", "name", "eth0", "netns", self.name)
        await command("ip", "address", "add", self.host_ip + "/30", "dev", self.host)
        prefix = ("ip", "netns", "exec", self.name)
        await command(*prefix, "sysctl", "-qw", "net.ipv6.conf.all.disable_ipv6=1")
        await command(*prefix, "sysctl", "-qw", "net.ipv6.conf.default.disable_ipv6=1")
        await command(*prefix, "ip", "address", "add", self.peer_ip + "/30", "dev", "eth0")
        await command(*prefix, "ip", "link", "set", "lo", "up")
        await command(*prefix, "ip", "link", "set", "eth0", "up")
        await command(*prefix, "ip", "route", "add", "default", "via", self.host_ip)
        await command("ip", "link", "set", self.host, "up")
        # This sysctl is in the executor's private network namespace.
        await command("sysctl", "-qw", "net.ipv4.ip_forward=1")

    async def destroy(self):
        errors = []
        veth_removed = True
        # Remove connectivity first; only remove nftables after veth is confirmed gone (never fail-open).
        for idx, args in enumerate((("ip", "link", "delete", self.host),
                                    ("ip", "netns", "delete", self.name))):
            try:
                await command(*args)
            except Exception as exc:
                message = str(exc)
                if not any(text in message for text in ("No such", "Cannot find", "does not exist")):
                    errors.append(message)
                    if idx == 0:
                        veth_removed = False
                        try:
                            await command("ip", "link", "set", self.host, "down")
                        except Exception:
                            pass
        if veth_removed:
            for args in (("nft", "delete", "table", "inet", self.table),
                         ("nft", "delete", "table", "ip", self.table)):
                try:
                    await command(*args)
                except Exception as exc:
                    message = str(exc)
                    if not any(text in message for text in ("No such", "Cannot find", "does not exist")):
                        errors.append(message)
        if errors:
            raise RuntimeError("; ".join(errors))
