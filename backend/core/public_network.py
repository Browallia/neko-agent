"""Address checks for server-side outbound requests."""

import ipaddress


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
