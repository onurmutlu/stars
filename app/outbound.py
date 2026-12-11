"""Outbound HTTPS requests pinned to a validated public IP."""
import asyncio
import ipaddress
import socket
import httpx

def public_ip(value: str) -> bool:
    ip = ipaddress.ip_address(value)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast and not ip.is_reserved

# the ports Telegram allows for bot webhooks: a forwarded bot may sit on any of them
TELEGRAM_WEBHOOK_PORTS = (443, 80, 88, 8443)


async def post_public_json(url: str, payload: dict, headers=None, timeout=5.0, ports=(443,)):
    target = httpx.URL(url)
    if target.scheme != "https" or not target.host or target.userinfo or target.fragment \
            or (target.port or 443) not in ports:
        raise ValueError("Public HTTPS endpoint required")
    host = target.raw_host.decode("ascii")
    records = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(
        host, target.port or 443, type=socket.SOCK_STREAM), timeout=timeout)
    addresses = list(dict.fromkeys(record[4][0] for record in records))
    if not addresses or not all(public_ip(ip) for ip in addresses):
        raise ValueError("Non-public webhook destination")
    # Connect to the checked address, not a second DNS lookup. Preserve TLS identity.
    pinned = target.copy_with(host=addresses[0])
    request_headers = dict(headers or {})
    request_headers["Host"] = host
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False) as client:
        return await client.post(pinned, json=payload, headers=request_headers,
                                 extensions={"sni_hostname": host})
