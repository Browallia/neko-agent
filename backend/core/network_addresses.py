"""Reachable pairing addresses from the Hub listener and enabled plugins."""

import ctypes
import ipaddress
import os
import re
import socket
import sys
from itertools import islice
from urllib.parse import urlsplit, urlunsplit

from backend.ops import server_runtime
from backend.plugins import manager, secrets
from backend.plugins.sdk import RemoteEndpoint
from backend.safety.secret_detector import redact_secrets

VIRTUAL_PREFIXES = (
    "docker", "br-", "veth", "virbr", "cni", "vmnet", "podman", "vboxnet",
    "flannel", "cali", "lxcbr", "dummy", "utun", "tun", "tap",
    "vethernet", "wsl", "hyper-v", "loopback", "vmware", "virtualbox", "wintun",
    "clash", "flclash", "mihomo",
)
FAKE_IP = ipaddress.ip_network("198.18.0.0/15")
VPN = ipaddress.ip_network("100.64.0.0/10")
PREFERRED = tuple(
    ipaddress.ip_network(block)
    for block in ("10.0.0.0/8", "192.168.0.0/16", "172.16.0.0/12", str(VPN))
)
ULA = ipaddress.ip_network("fc00::/7")
DNS_NAME = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", re.ASCII)


class IfAddrs(ctypes.Structure):
    pass


IfAddrs._fields_ = [
    ("next", ctypes.POINTER(IfAddrs)),
    ("name", ctypes.c_char_p),
    ("flags", ctypes.c_uint),
    ("address", ctypes.c_void_p),
]


_get_adapters_addresses = None
if sys.platform == "win32":
    from ctypes import wintypes

    class _SOCKET_ADDRESS(ctypes.Structure):
        _fields_ = [("lpSockaddr", ctypes.c_void_p), ("iSockaddrLength", ctypes.c_int)]

    class _IP_ADAPTER_UNICAST_ADDRESS(ctypes.Structure):
        pass

    _IP_ADAPTER_UNICAST_ADDRESS._fields_ = [
        ("Length", wintypes.ULONG),
        ("Flags", wintypes.DWORD),
        ("Next", ctypes.POINTER(_IP_ADAPTER_UNICAST_ADDRESS)),
        ("Address", _SOCKET_ADDRESS),
    ]

    class _IP_ADAPTER_ADDRESSES(ctypes.Structure):
        pass

    _IP_ADAPTER_ADDRESSES._fields_ = [
        ("Length", wintypes.ULONG),
        ("IfIndex", wintypes.DWORD),
        ("Next", ctypes.POINTER(_IP_ADAPTER_ADDRESSES)),
        ("AdapterName", ctypes.c_char_p),
        ("FirstUnicastAddress", ctypes.POINTER(_IP_ADAPTER_UNICAST_ADDRESS)),
        ("FirstAnycastAddress", ctypes.c_void_p),
        ("FirstMulticastAddress", ctypes.c_void_p),
        ("FirstDnsServerAddress", ctypes.c_void_p),
        ("DnsSuffix", ctypes.c_wchar_p),
        ("Description", ctypes.c_wchar_p),
        ("FriendlyName", ctypes.c_wchar_p),
        ("PhysicalAddress", ctypes.c_ubyte * 8),
        ("PhysicalAddressLength", wintypes.DWORD),
        ("Flags", wintypes.DWORD),
        ("Mtu", wintypes.DWORD),
        ("IfType", wintypes.DWORD),
        ("OperStatus", ctypes.c_int),
    ]

    # Load once: dropping a ctypes.WinDLL object does not balance LoadLibrary.
    try:
        _get_adapters_addresses = ctypes.WinDLL("iphlpapi").GetAdaptersAddresses
    except (OSError, AttributeError):
        pass
    else:
        _get_adapters_addresses.argtypes = [
            wintypes.ULONG,
            wintypes.ULONG,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.ULONG),
        ]
        _get_adapters_addresses.restype = wintypes.ULONG


def _windows_interface_addresses():
    """Enumerate up Windows network adapters via Win32 GetAdaptersAddresses."""
    get_adapters = _get_adapters_addresses
    if get_adapters is None:
        return []
    flags = 0x0002 | 0x0004 | 0x0010  # SKIP_ANYCAST | SKIP_MULTICAST | SKIP_DNS_SERVER
    size = wintypes.ULONG(32768)
    buf = ctypes.create_string_buffer(size.value)
    rc = get_adapters(socket.AF_UNSPEC, flags, None, buf, ctypes.byref(size))
    if rc == 111:  # ERROR_BUFFER_OVERFLOW
        buf = ctypes.create_string_buffer(size.value)
        rc = get_adapters(socket.AF_UNSPEC, flags, None, buf, ctypes.byref(size))
    if rc != 0:
        return []

    addresses = []
    adapter_ptr = ctypes.cast(buf, ctypes.POINTER(_IP_ADAPTER_ADDRESSES))
    while adapter_ptr:
        adapter = adapter_ptr.contents
        if adapter.OperStatus == 1 and adapter.IfType != 24:  # IfOperStatusUp, non-loopback
            name = adapter.FriendlyName or adapter.Description or ""
            unicast_ptr = adapter.FirstUnicastAddress
            while unicast_ptr:
                unicast = unicast_ptr.contents
                sockaddr = unicast.Address.lpSockaddr
                socklen = unicast.Address.iSockaddrLength
                if sockaddr and socklen >= 8:
                    family = int.from_bytes(ctypes.string_at(sockaddr, 2), sys.byteorder)
                    if family == socket.AF_INET and socklen >= 8:
                        addr = ipaddress.ip_address(ctypes.string_at(sockaddr + 4, 4))
                        addresses.append((name, addr))
                    elif family == socket.AF_INET6 and socklen >= 24:
                        addr = ipaddress.ip_address(ctypes.string_at(sockaddr + 8, 16))
                        addresses.append((name, addr))
                unicast_ptr = unicast.Next
        adapter_ptr = adapter.Next
    return addresses


def interface_addresses():
    """Enumerate up interfaces across POSIX and Windows."""
    if sys.platform == "win32":
        return _windows_interface_addresses()
    darwin = sys.platform == "darwin"
    if not darwin and not sys.platform.startswith("linux"):
        return []
    try:
        libc = ctypes.CDLL(None)
        getifaddrs = libc.getifaddrs
        freeifaddrs = libc.freeifaddrs
    except (OSError, AttributeError):
        return []
    getifaddrs.argtypes = [ctypes.POINTER(ctypes.POINTER(IfAddrs))]
    freeifaddrs.argtypes = [ctypes.POINTER(IfAddrs)]
    freeifaddrs.restype = None
    head = ctypes.POINTER(IfAddrs)()
    if getifaddrs(ctypes.byref(head)) != 0:
        return []
    addresses = []
    try:
        entry = head
        while entry:
            item = entry.contents
            if item.flags & 1 and item.name and item.address:
                header = ctypes.string_at(item.address, 2)
                family = header[1] if darwin else int.from_bytes(header, sys.byteorder)
                if family in (socket.AF_INET, socket.AF_INET6):
                    offset, size = (4, 4) if family == socket.AF_INET else (8, 16)
                    address = ipaddress.ip_address(ctypes.string_at(item.address + offset, size))
                    addresses.append((os.fsdecode(item.name), address))
            entry = item.next
    finally:
        freeifaddrs(head)
    return addresses


def ip_address(host: str):
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def usable(address) -> bool:
    return address is not None and not (
        address.is_loopback or address.is_link_local or address.is_unspecified
        or address.is_multicast or address.is_reserved or address in FAKE_IP
        or getattr(address, "scope_id", None) or getattr(address, "ipv4_mapped", None)
        or (address.version == 4 and address.packed[0] == 0)
    )


def remote_url(value):
    if not isinstance(value, str) or len(value) > 1000 or any(
        char.isspace() or ord(char) < 33 or char == "\\" for char in value
    ):
        return None
    try:
        url = urlsplit(value)
        host = url.hostname
        port = url.port
    except ValueError:
        return None
    if (
        url.scheme != "https" or not host or url.username is not None
        or "?" in value or "#" in value or port == 0
    ):
        return None
    address = ip_address(host)
    if address is not None:
        if not usable(address) or not (address.is_global or address in VPN):
            return None
        host = f"[{address}]" if address.version == 6 else str(address)
    elif (
        not DNS_NAME.fullmatch(host) or "." not in host or host.endswith(".localhost")
        or any(not part or len(part) > 63 or part.startswith("-") or part.endswith("-")
               for part in host.split("."))
        or re.fullmatch(r"(?:[0-9]+|0x[0-9a-f]*)", host.rsplit(".", 1)[-1])
    ):
        return None
    authority = f"{host}:{port}" if port and port != 443 else host
    return urlunsplit(("https", authority, url.path.rstrip("/") + "/", "", ""))


def plugin_endpoints():
    host = manager.host()
    if host is None:
        return []
    endpoints = []
    for package in host.packages.values():
        if not package.enabled:
            continue
        explicit = []
        get_endpoints = getattr(getattr(package, "instance", None), "get_remote_endpoints", None)
        if callable(get_endpoints):
            try:
                for entry in islice(get_endpoints() or (), 16):
                    if not isinstance(entry, RemoteEndpoint) or not (url := remote_url(entry.url)):
                        continue
                    if secrets.redact(redact_secrets(url)) != url:
                        continue
                    label = secrets.redact(redact_secrets(entry.label)) if isinstance(entry.label, str) else ""
                    explicit.append({"url": url, "label": label.strip()[:80] or package.id,
                                     "scope": "remote", "ephemeral": entry.ephemeral is True})
            except Exception:
                explicit = []
        if explicit:
            endpoints.extend(explicit)
            continue
        item = host.public(package)
        panel = item.get("status_panel")
        access = panel.get("access_url") if isinstance(panel, dict) else None
        if not isinstance(access, dict) or not (url := remote_url(access.get("url"))):
            continue
        label = access.get("label")
        endpoints.append({
            "url": url,
            "label": label.strip()[:80] if isinstance(label, str) and label.strip() else package.id,
            "scope": "remote",
            "ephemeral": access.get("ephemeral") is True,
        })
    return endpoints


def direct_addresses(host: str, bound):
    if bound is not None and bound.is_unspecified:
        # asyncio's IPv6 wildcard listener is IPv6-only.
        return {
            address for name, address in interface_addresses()
            if not name.lower().startswith(VIRTUAL_PREFIXES)
            and address.version == bound.version and usable(address)
        }
    if bound is not None:
        return {bound} if usable(bound) else set()
    try:
        return {
            address for *_, sockaddr in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
            if usable(address := ip_address(sockaddr[0]))
        }
    except OSError:
        return set()


def pairing_addresses(launch, *, token: bool, lan=None) -> dict:
    launch = launch or {}
    host = str(launch.get("host") or os.getenv("HOST") or server_runtime.DEFAULT_HOST).strip("[]")
    try:
        port = int(launch.get("port") or os.getenv("PORT") or server_runtime.DEFAULT_PORT)
    except ValueError:
        port = 0
    bound = ip_address(host)
    loopback = host.lower().rstrip(".") == "localhost" or (
        bound is not None and (
            bound.is_loopback or getattr(bound, "ipv4_mapped", None) is not None
            and bound.ipv4_mapped.is_loopback
        )
    )
    endpoints = []
    if token:
        for configured in os.getenv("NEKO_PUBLIC_URL", "").split(","):
            if url := remote_url(configured.strip()):
                endpoints.append({"url": url, "label": urlsplit(url).netloc, "scope": "configured"})
        endpoints.extend(plugin_endpoints())
    direct = set()
    if not loopback and 1 <= port <= 65535 and (token or lan is not None):
        direct = direct_addresses(host, bound)
        if not token:
            direct.intersection_update({lan.ip})

    def priority(address):
        rank = next((i for i, network in enumerate(PREFERRED) if address in network), 4)
        return (lan is None or address != lan.ip, rank, address.version, address in ULA, int(address))

    for address in sorted(direct, key=priority):
        authority = f"[{address}]" if address.version == 6 else str(address)
        endpoints.append({
            "url": f"http://{authority}:{port}/",
            "label": f"{authority}:{port}",
            "scope": "vpn" if address in VPN else "lan",
        })

    unique = {}
    for endpoint in endpoints:
        unique.setdefault(endpoint["url"], endpoint)
    return {
        "bind_host": host,
        "lan_reachable": bool(direct),
        "listen_restricted": loopback,
        "endpoints": list(unique.values()),
    }
