"""DNS resolution and public-address policy for SSSBOT.

The resolver returns vetted addresses for the HTTP engine to pin at socket
connection time. The URL hostname remains in use for TLS SNI and Host headers.
"""
from __future__ import annotations

import ipaddress
import threading
import time
from dataclasses import dataclass
from typing import Iterable

import dns.exception
import dns.resolver


class DNSResolutionError(RuntimeError):
    """DNS lookup failed or returned no usable address."""


class UnsafeAddress(DNSResolutionError):
    """A hostname resolved to an address outside the public Internet."""


@dataclass(frozen=True)
class ResolvedTarget:
    hostname: str
    port: int
    addresses: tuple[str, ...]
    expires_at: float

    @property
    def ttl_remaining(self) -> float:
        return max(0.0, self.expires_at - time.monotonic())


class PublicDNSResolver:
    """Resolve A/AAAA records and reject every non-global destination.

    The default upstream is Cloudflare DNS. Set nameservers to another trusted
    resolver or pass an explicitly configured dnspython Resolver. DNS answers
    are cached only for the minimum TTL returned across A and AAAA records.
    """

    DEFAULT_NAMESERVERS = ("1.1.1.1", "1.0.0.1")

    def __init__(
        self,
        *,
        nameservers: Iterable[str] | None = None,
        timeout: float = 2.0,
        lifetime: float = 5.0,
        max_cache_entries: int = 1024,
        resolver: dns.resolver.Resolver | None = None,
    ) -> None:
        if timeout <= 0 or lifetime <= 0 or max_cache_entries < 1:
            raise ValueError("Invalid DNS resolver limits")
        self.timeout = float(timeout)
        self.lifetime = float(lifetime)
        self.max_cache_entries = int(max_cache_entries)
        self._resolver = resolver or dns.resolver.Resolver(configure=False)
        if resolver is None:
            self._resolver.nameservers = list(nameservers or self.DEFAULT_NAMESERVERS)
        elif nameservers is not None:
            self._resolver.nameservers = list(nameservers)
        self._resolver.timeout = self.timeout
        self._resolver.lifetime = self.lifetime
        self._cache: dict[tuple[str, int], ResolvedTarget] = {}
        self._lock = threading.RLock()

    @staticmethod
    def _normalise_hostname(hostname: str) -> str:
        if not isinstance(hostname, str) or not hostname:
            raise DNSResolutionError("A hostname is required")
        try:
            value = hostname.rstrip(".").encode("idna").decode("ascii").lower()
        except UnicodeError as exc:
            raise DNSResolutionError("Invalid internationalised hostname") from exc
        if not value or len(value) > 253:
            raise DNSResolutionError("Invalid hostname length")
        return value

    @staticmethod
    def _validate_addresses(addresses: Iterable[str]) -> tuple[str, ...]:
        parsed = set()
        nat64_prefixes = (
            ipaddress.ip_network("64:ff9b::/96"),
            ipaddress.ip_network("64:ff9b:1::/48"),
        )
        # IPv4-compatible IPv6 addresses use the deprecated ::/96 format.
        # Reject the whole prefix: interpreting embedded IPv4 values here is
        # unnecessary and risks treating non-public IPv4 destinations as global.
        ipv4_compatible = ipaddress.ip_network("::/96")
        six_to_four = ipaddress.ip_network("2002::/16")
        teredo = ipaddress.ip_network("2001::/32")
        for value in addresses:
            try:
                address = ipaddress.ip_address(value)
            except (ValueError, TypeError) as exc:
                raise DNSResolutionError("DNS returned an invalid IP address") from exc

            embedded = []
            if isinstance(address, ipaddress.IPv6Address):
                if address in ipv4_compatible:
                    raise UnsafeAddress(
                        f"DNS returned a deprecated IPv4-compatible IPv6 destination: {address}"
                    )
                if any(address in prefix for prefix in nat64_prefixes):
                    raise UnsafeAddress(f"DNS returned an address in a NAT64 translation prefix: {address}")
                if address.ipv4_mapped is not None:
                    embedded.append(address.ipv4_mapped)
                elif address in six_to_four:
                    embedded.append(ipaddress.IPv4Address((int(address) >> 80) & 0xffffffff))
                elif address in teredo:
                    # RFC 4380 stores the client IPv4 address, complemented,
                    # in the low 32 bits. The preceding fields are server,
                    # flags and port—not another embedded IPv4 address.
                    embedded.append(ipaddress.IPv4Address((~int(address)) & 0xffffffff))

            for inner in embedded:
                if not inner.is_global:
                    raise UnsafeAddress(
                        f"DNS returned an IPv6 transition address embedding a non-public IPv4 destination: {address}"
                    )

            # is_global is intentionally stricter than merely excluding RFC1918.
            # Reject the entire answer set if even one address is not globally routable.
            if not address.is_global:
                raise UnsafeAddress(f"DNS returned a non-public destination: {address}")
            parsed.add(address)
        if not parsed:
            raise DNSResolutionError("Hostname returned no A or AAAA addresses")
        return tuple(sorted((str(x) for x in parsed), key=lambda x: (":" in x, x)))

    @classmethod
    def validate_public_addresses(cls, addresses: Iterable[str]) -> tuple[str, ...]:
        """Independently apply the public-address policy to an address collection."""
        return cls._validate_addresses(addresses)

    def resolve(self, hostname: str, port: int = 443, *, deadline: float | None = None) -> ResolvedTarget:
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise DNSResolutionError("Invalid destination port")
        host = self._normalise_hostname(hostname)

        # IP literals do not require DNS, but receive the same public-IP policy.
        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            literal = None
        if literal is not None:
            addresses = self._validate_addresses((str(literal),))
            return ResolvedTarget(host, port, addresses, float("inf"))

        key = (host, port)
        now = time.monotonic()
        with self._lock:
            cached = self._cache.get(key)
            if cached and cached.expires_at > now:
                return cached
            self._cache.pop(key, None)

        answers: list[str] = []
        ttls: list[int] = []
        for record_type in ("A", "AAAA"):
            try:
                remaining = self.lifetime
                if deadline is not None:
                    remaining = min(remaining, deadline - time.monotonic())
                    if remaining <= 0:
                        raise DNSResolutionError("Total HTTP request deadline exceeded during DNS resolution")
                answer = self._resolver.resolve(
                    host, record_type, lifetime=remaining,
                    search=False, raise_on_no_answer=False,
                )
            except dns.resolver.NXDOMAIN as exc:
                raise DNSResolutionError("Hostname does not exist") from exc
            except (dns.resolver.NoNameservers, dns.exception.Timeout) as exc:
                raise DNSResolutionError("DNS resolution failed or timed out") from exc
            except dns.resolver.NoAnswer:
                continue
            except dns.exception.DNSException as exc:
                # Keep unexpected dnspython failures inside the resolver's
                # controlled error contract; callers must fail closed.
                raise DNSResolutionError("DNS resolution failed") from exc
            if answer.rrset is None:
                continue
            ttls.append(int(answer.rrset.ttl))
            answers.extend(record.address for record in answer)

        addresses = self._validate_addresses(answers)
        ttl = max(0, min(ttls)) if ttls else 0
        target = ResolvedTarget(host, port, addresses, time.monotonic() + ttl)
        if ttl:
            with self._lock:
                if len(self._cache) >= self.max_cache_entries:
                    # Drop expired entries first, then the earliest-expiring entry.
                    self._cache = {
                        k: v for k, v in self._cache.items()
                        if v.expires_at > time.monotonic()
                    }
                    if len(self._cache) >= self.max_cache_entries:
                        oldest = min(self._cache, key=lambda k: self._cache[k].expires_at)
                        self._cache.pop(oldest, None)
                self._cache[key] = target
        return target

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()
