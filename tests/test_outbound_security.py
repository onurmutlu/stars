import asyncio
import socket
import unittest
from unittest.mock import AsyncMock, patch
from app.outbound import public_ip, post_public_json

class OutboundTests(unittest.IsolatedAsyncioTestCase):
    def test_nonpublic(self):
        for ip in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "::ffff:127.0.0.1", "224.0.0.1"):
            self.assertFalse(public_ip(ip), ip)
        self.assertTrue(public_ip("8.8.8.8"))

    async def test_private_dns_rejected(self):
        loop = asyncio.get_running_loop()
        records = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
        with patch.object(loop, "getaddrinfo", new=AsyncMock(return_value=records)):
            with self.assertRaises(ValueError):
                await post_public_json("https://example.com/hook", {})

    async def test_invalid_urls(self):
        for url in ("http://example.com", "https://user:pass@example.com", "https://example.com:8443"):
            with self.assertRaises(ValueError):
                await post_public_json(url, {})

    async def test_forwarding_accepts_telegram_webhook_ports_only(self):
        from app.outbound import TELEGRAM_WEBHOOK_PORTS
        loop = asyncio.get_running_loop()
        records = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 8443))]
        with patch.object(loop, "getaddrinfo", new=AsyncMock(return_value=records)):
            with self.assertRaisesRegex(ValueError, "Non-public"):  # port accepted, private address refused
                await post_public_json("https://example.com:8443/hook", {}, ports=TELEGRAM_WEBHOOK_PORTS)
        with self.assertRaisesRegex(ValueError, "Public HTTPS"):
            await post_public_json("https://example.com:9000/hook", {}, ports=TELEGRAM_WEBHOOK_PORTS)
