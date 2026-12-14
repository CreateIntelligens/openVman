"""Use only the address supplied by the ASGI server."""

from ipaddress import IPv6Address, ip_address, ip_network

from fastapi import Request


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def rate_limit_ip(ip: str) -> str:
    try:
        address = ip_address(ip)
    except ValueError:
        return "unknown"
    if isinstance(address, IPv6Address):
        if address.ipv4_mapped:
            return str(address.ipv4_mapped)
        return str(ip_network((address, 64), strict=False))
    return str(address)
