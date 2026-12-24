"""Who a request comes from, for counting sign-in attempts and for the logs.

X-Forwarded-For is written by whoever sends the request, so it is believed
only from a proxy: this machine or its own network (nginx, cloudflared), or
Cloudflare. Anyone else is the address they connect from, whatever they say.
Read from the right, the first address that is not itself a proxy is the
visitor's; what stands to the left of it came with the request.

Copyright (C) 2025-2026 Ga Hing Woo (Jiaxing Hu). AGPL-3.0-or-later; see LICENSE.
"""
from __future__ import annotations

import ipaddress
from functools import lru_cache

# https://www.cloudflare.com/ips-v4 and /ips-v6, 24 December 2026
_CLOUDFLARE = tuple(ipaddress.ip_network(n) for n in (
    '173.245.48.0/20', '103.21.244.0/22', '103.22.200.0/22', '103.31.4.0/22',
    '141.101.64.0/18', '108.162.192.0/18', '190.93.240.0/20', '188.114.96.0/20',
    '197.234.240.0/22', '198.41.128.0/17', '162.158.0.0/15', '104.16.0.0/13',
    '104.24.0.0/14', '172.64.0.0/13', '131.0.72.0/22',
    '2400:cb00::/32', '2606:4700::/32', '2803:f800::/32', '2405:b500::/32',
    '2405:8100::/32', '2a06:98c0::/29', '2c0f:f248::/32'))


def _address(text):
    try:
        ip = ipaddress.ip_address(text.strip())
    except ValueError:
        return None
    return getattr(ip, 'ipv4_mapped', None) or ip


@lru_cache(maxsize=4096)
def is_proxy(text: str) -> bool:
    ip = _address(text)
    return ip is not None and (ip.is_loopback or ip.is_private or
                               any(ip in net for net in _CLOUDFLARE if net.version == ip.version))


def client_ip(environ) -> str:
    """The visitor's address, from a WSGI environ (before or after ProxyFix)."""
    before = environ.get('werkzeug.proxy_fix.orig') or {}
    peer = before.get('REMOTE_ADDR') or environ.get('REMOTE_ADDR') or ''
    if not is_proxy(peer):
        return peer
    seen = peer
    for hop in reversed(environ.get('HTTP_X_FORWARDED_FOR', '').split(',')):
        ip = _address(hop)
        if ip is None:
            break
        seen = str(ip)
        if not is_proxy(seen):
            break
    return seen
