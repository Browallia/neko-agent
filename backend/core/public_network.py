"""Address checks for server-side outbound requests."""

import http.client
import ipaddress
import socket
from urllib.parse import urljoin, urlsplit


def is_public_address(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif ip.sixtofour or ip.teredo or ip in ipaddress.ip_network("64:ff9b::/96"):
            return False
    return (
        ip.is_global
        and not ip.is_multicast
        and not ip.is_reserved
        and ip != ipaddress.ip_address("168.63.129.16")
    )


class PublicNetworkError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise PublicNetworkError(message)


def https_url(url):
    require(
        isinstance(url, str) and len(url) <= 4096
        and not any(char.isspace() or ord(char) < 32 or char == "\\" for char in url),
        "下载地址无效",
    )
    try:
        parsed = urlsplit(url)
        valid = (
            parsed.scheme == "https" and parsed.hostname and parsed.port in (None, 443)
            and parsed.username is None and parsed.password is None and not parsed.fragment
        )
    except ValueError:
        valid = False
    require(valid, "下载源必须是公开的 HTTPS 地址")
    return parsed


def download(url, limit, *, user_agent="Neko", etag=None, prefer_ipv4=True):
    for _ in range(6):
        parsed = https_url(url)
        addresses = socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)
        require(
            addresses and all(is_public_address(row[4][0]) for row in addresses),
            "下载源禁止访问非公开地址",
        )
        # Connect to the checked IP while retaining the original hostname for TLS.
        connection = http.client.HTTPSConnection(parsed.hostname, timeout=10)
        ips = [row[4][0] for row in addresses]
        address = next((ip for ip in ips if ":" not in ip), ips[0]) if prefer_ipv4 else ips[0]
        connection._create_connection = (
            lambda _target, timeout, source_address, *, address=address: (
                socket.create_connection((address, 443), timeout, source_address)
            )
        )
        try:
            path = parsed.path or "/"
            if parsed.query:
                path += "?" + parsed.query
            headers = {"User-Agent": user_agent}
            if etag:
                headers["If-None-Match"] = etag
            connection.request("GET", path, headers=headers)
            response = connection.getresponse()
            if response.status in {301, 302, 303, 307, 308}:
                location = response.getheader("Location")
                require(location, "无效的下载跳转")
                url = urljoin(url, location)
                continue
            if etag and response.status == 304:
                return None, etag
            require(response.status == 200, f"下载失败（HTTP {response.status}）")
            data = response.read(limit + 1)
            require(len(data) <= limit, "下载超过大小限制")
            if etag is not None:
                return data, response.getheader("ETag")
            return data
        finally:
            connection.close()
    raise PublicNetworkError("下载跳转过多")
