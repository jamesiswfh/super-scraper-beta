import unittest
from unittest.mock import MagicMock, Mock

import dns.resolver

from sssbot.dns_resolver import (
    DNSResolutionError, PublicDNSResolver, UnsafeAddress,
)


class DNSResolverTests(unittest.TestCase):
    def make_resolver(self, answers):
        fake = MagicMock()
        def resolve(host, record_type, **kwargs):
            value = answers.get(record_type)
            if isinstance(value, Exception):
                raise value
            if value is None:
                answer = MagicMock()
                answer.rrset = None
                return answer
            answer = Mock()
            answer.rrset.ttl = 60
            answer.__iter__ = lambda self: iter([Mock(address=x) for x in value])
            return answer
        fake.resolve.side_effect = resolve
        return PublicDNSResolver(resolver=fake), fake

    def test_public_ipv4_and_ipv6_are_returned(self):
        resolver, _ = self.make_resolver({
            "A": ["93.184.216.34"], "AAAA": ["2606:2800:220:1:248:1893:25c8:1946"]
        })
        result = resolver.resolve("Example.COM.")
        self.assertEqual(set(result.addresses), {
            "93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"
        })

    def test_private_answer_rejects_entire_answer_set(self):
        resolver, _ = self.make_resolver({"A": ["93.184.216.34", "10.0.0.2"]})
        with self.assertRaises(UnsafeAddress):
            resolver.resolve("example.com")

    def test_loopback_literal_rejected(self):
        resolver, _ = self.make_resolver({})
        with self.assertRaises(UnsafeAddress):
            resolver.resolve("127.0.0.1")

    def test_nat64_translation_prefix_rejected(self):
        resolver, _ = self.make_resolver({"AAAA": ["64:ff9b::a9fe:a9fe"]})
        with self.assertRaises(UnsafeAddress):
            resolver.resolve("nat64.example")

    def test_nat64_local_use_prefix_rejected(self):
        resolver, _ = self.make_resolver({"AAAA": ["64:ff9b:1::a9fe:a9fe"]})
        with self.assertRaises(UnsafeAddress):
            resolver.resolve("nat64-local.example")

    def test_six_to_four_embedded_private_ipv4_rejected(self):
        resolver, _ = self.make_resolver({"AAAA": ["2002:a9fe:a9fe::1"]})
        with self.assertRaises(UnsafeAddress):
            resolver.resolve("6to4.example")

    def test_teredo_embedded_private_client_ipv4_rejected(self):
        # Complement of 169.254.169.254 in the final 32 bits.
        resolver, _ = self.make_resolver({"AAAA": ["2001:0000:0808:0808:0000:0000:5601:5601"]})
        with self.assertRaises(UnsafeAddress):
            resolver.resolve("teredo.example")

    def test_empty_answer_fails_closed(self):
        resolver, _ = self.make_resolver({})
        with self.assertRaises(DNSResolutionError):
            resolver.resolve("empty.example")

    def test_nxdomain_fails_closed(self):
        resolver, _ = self.make_resolver({
            "A": dns.resolver.NXDOMAIN(), "AAAA": None
        })
        with self.assertRaises(DNSResolutionError):
            resolver.resolve("missing.example")

    def test_unexpected_dnspython_exception_is_normalised(self):
        resolver, fake = self.make_resolver({
            "A": dns.exception.DNSException("unexpected resolver failure")
        })
        with self.assertRaisesRegex(DNSResolutionError, "^DNS resolution failed$") as caught:
            resolver.resolve("broken-dns.example")
        self.assertIsInstance(caught.exception.__cause__, dns.exception.DNSException)
        fake.resolve.assert_called_once()

    def test_cache_uses_ttl_and_normalised_hostname(self):
        resolver, fake = self.make_resolver({"A": ["93.184.216.34"]})
        first = resolver.resolve("EXAMPLE.com.")
        second = resolver.resolve("example.com")
        self.assertEqual(first, second)
        self.assertEqual(fake.resolve.call_count, 2)  # A and AAAA only once

    def test_invalid_port_rejected(self):
        resolver, _ = self.make_resolver({})
        with self.assertRaises(DNSResolutionError):
            resolver.resolve("example.com", 0)


if __name__ == "__main__":
    unittest.main()
