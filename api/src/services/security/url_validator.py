"""
URL Validation Security Module.

Provides SSRF (Server-Side Request Forgery) protection by validating URLs
before making HTTP requests.
"""

import ipaddress
import logging
import re
import socket
from urllib.parse import urlparse, urlsplit

logger = logging.getLogger(__name__)


# Private/internal IP ranges that should be blocked
PRIVATE_IP_RANGES = [
    ipaddress.ip_network("10.0.0.0/8"),  # Private Class A
    ipaddress.ip_network("172.16.0.0/12"),  # Private Class B
    ipaddress.ip_network("192.168.0.0/16"),  # Private Class C
    ipaddress.ip_network("127.0.0.0/8"),  # Loopback
    ipaddress.ip_network("169.254.0.0/16"),  # Link-local (includes AWS metadata)
    ipaddress.ip_network("::1/128"),  # IPv6 loopback
    ipaddress.ip_network("fc00::/7"),  # IPv6 unique local
    ipaddress.ip_network("fe80::/10"),  # IPv6 link-local
    ipaddress.ip_network("0.0.0.0/8"),  # Current network
    ipaddress.ip_network("100.64.0.0/10"),  # Carrier-grade NAT
    ipaddress.ip_network("192.0.0.0/24"),  # IETF Protocol Assignments
    ipaddress.ip_network("192.0.2.0/24"),  # TEST-NET-1
    ipaddress.ip_network("198.51.100.0/24"),  # TEST-NET-2
    ipaddress.ip_network("203.0.113.0/24"),  # TEST-NET-3
    ipaddress.ip_network("224.0.0.0/4"),  # Multicast
    ipaddress.ip_network("240.0.0.0/4"),  # Reserved
]

# Blocked hostnames
BLOCKED_HOSTNAMES = [
    "localhost",
    "localhost.localdomain",
    "127.0.0.1",
    "0.0.0.0",
    "::1",
    "[::1]",
    "metadata.google.internal",  # GCP metadata
    "metadata.google",
    "metadata",
    "kubernetes.default",  # Kubernetes
    "kubernetes.default.svc",
    "kubernetes.default.svc.cluster.local",
]

# Cloud metadata / platform-internal IP addresses — blocked for every caller, even when private
# network targets are allowed (some of these are in public address space).
CLOUD_METADATA_IPS = [
    "169.254.169.254",  # AWS, GCP, Azure, DigitalOcean, etc.
    "169.254.170.2",  # AWS ECS task metadata
    "169.254.169.253",  # AWS VPC DNS
    "fd00:ec2::254",  # AWS IPv6 metadata
    "168.63.129.16",  # Azure wireserver
    "100.100.100.200",  # Alibaba Cloud metadata
    "192.0.0.192",  # Oracle Cloud metadata
]


class SSRFError(Exception):
    """Exception raised when SSRF protection blocks a request."""

    pass


_NAT64_NETWORK = ipaddress.ip_network("64:ff9b::/96")


def _unwrap_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """Return the IPv4 address embedded in IPv4-mapped, 6to4, Teredo or NAT64 IPv6 addresses."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return ip.ipv4_mapped
        if ip.sixtofour:
            return ip.sixtofour
        if ip.teredo:
            return ip.teredo[1]
        if ip in _NAT64_NETWORK:
            # NAT64 well-known prefix (RFC 6052): the low 32 bits are the IPv4 destination
            return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip


def is_private_ip(ip_str: str) -> bool:
    """
    Check if an IP address is private/internal (anything that is not globally routable).

    Args:
        ip_str: IP address string

    Returns:
        True if IP is private/internal, False otherwise
    """
    try:
        ip = _unwrap_ip(ipaddress.ip_address(ip_str))
    except ValueError:
        # Invalid IP address format
        return False
    return (
        str(ip) in CLOUD_METADATA_IPS
        or not ip.is_global
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_private
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
        or any(ip in network for network in PRIVATE_IP_RANGES)
    )


def private_network_targets_allowed() -> bool:
    """Whether tenant-configured connections may target private hosts (ALLOW_PRIVATE_NETWORK_TARGETS)."""
    from src.config.settings import settings

    if settings.allow_private_network_targets is not None:
        return settings.allow_private_network_targets
    # app_env DEFAULTS to "development", so a production deploy that forgot APP_ENV must not inherit
    # the development behaviour: only an explicitly configured APP_ENV (or APP_DEBUG) opts in.
    if "app_env" in settings.model_fields_set:
        return settings.app_env in ("development", "test")
    return bool(settings.app_debug)


def _platform_service_endpoints() -> list[tuple[str, int]]:
    """Synkora's own Postgres, Redis and Qdrant (host, port) — never valid tenant targets."""
    from src.config.settings import settings

    endpoints = [(settings.db_host, int(settings.db_port))]
    for url, default_port in ((settings.redis_url and str(settings.redis_url), 6379), (settings.qdrant_url, 6333)):
        if url:
            parsed = urlparse(url)
            if parsed.hostname:
                endpoints.append((parsed.hostname, parsed.port or default_port))
    return endpoints


def check_network_target(host: str, port: int | None) -> str | None:
    """
    Check a tenant-supplied host/port before connecting to it. Blocking (DNS) — call off the event loop.

    Returns an error message, or None if the target is allowed. Cloud metadata/link-local addresses and
    Synkora's own DB/Redis/Qdrant are always rejected; other private addresses only when
    ALLOW_PRIVATE_NETWORK_TARGETS is off.
    """
    hostname = (host or "").strip().strip("[]").lower()
    if not hostname:
        return "Host is required"
    if hostname in CLOUD_METADATA_IPS or hostname.startswith("metadata."):
        return "Cloud metadata endpoints are not allowed"
    ips = [hostname] if _is_ip_literal(hostname) else resolve_hostname(hostname)
    if not ips:
        return f"Host '{host}' could not be resolved"
    allow_private = private_network_targets_allowed()
    for ip_str in ips:
        ip = _unwrap_ip(ipaddress.ip_address(ip_str))
        if str(ip) in CLOUD_METADATA_IPS or ip.is_link_local or ip.is_unspecified or ip.is_multicast:
            return "Host resolves to a forbidden address"
        if not allow_private and is_private_ip(str(ip)):
            return "Host resolves to a private/internal address (set ALLOW_PRIVATE_NETWORK_TARGETS to allow)"
    target_ips = {str(_unwrap_ip(ipaddress.ip_address(ip))) for ip in ips}
    for svc_host, svc_port in _platform_service_endpoints():
        if port is not None and int(port) != svc_port:
            continue
        svc_host = svc_host.strip("[]").lower()
        svc_ips = [svc_host] if _is_ip_literal(svc_host) else resolve_hostname(svc_host)
        if hostname == svc_host or target_ips & {str(_unwrap_ip(ipaddress.ip_address(ip))) for ip in svc_ips}:
            return "Connections to Synkora's own infrastructure are not allowed"
    return None


_HOSTNAME_RE = re.compile(
    r"(?=.{1,253}$)[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?"
    r"(?:\.[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?)*\.?"
)


def is_valid_hostname(host: str) -> bool:
    """True for a bare DNS name or IP literal — no scheme, port, path, credentials, spaces or separators."""
    return isinstance(host, str) and (_is_ip_literal(host) or _HOSTNAME_RE.fullmatch(host) is not None)


# Connection types whose connector never dials a tenant-supplied host.
HOSTLESS_DB_TYPES = frozenset({"SQLITE", "DUCKDB", "BIGQUERY", "SNOWFLAKE"})
# Connection types whose "host" may be a URL (Supabase project URL, Docker tcp:// endpoint).
_URL_HOST_DB_TYPES = frozenset({"SUPABASE", "DOCKER"})


def check_database_target(db_type: object, host: str | None, port: int | None) -> str | None:
    """
    Check a database connection's target before saving it AND right before a connector dials it
    (covers DNS rebinding and rows saved before validation existed). Blocking (DNS) — call off the event loop.

    Returns an error message, or None if the target is allowed. The host must be a bare hostname/IP
    (or a URL for Supabase/Docker); see check_network_target for the address rules.
    """
    kind = str(getattr(db_type, "value", db_type)).upper().rsplit(".", 1)[-1]
    if kind in HOSTLESS_DB_TYPES:
        return None
    host = host.strip() if isinstance(host, str) else ""
    if kind == "DOCKER" and (not host or host.startswith(("unix:", "npipe:", "ssh:"))):
        # An empty host means the platform's own Docker socket.
        return None if private_network_targets_allowed() else "Local Docker daemons are not allowed"
    hostname = host or ("datadoghq.com" if kind == "DATADOG" else "")  # the Datadog connector's default site
    if kind in _URL_HOST_DB_TYPES and "://" in host:
        parsed = urlsplit(host)
        hostname = parsed.hostname or ""
        try:
            port = parsed.port or port or {"https": 443, "http": 80}.get(parsed.scheme)
        except ValueError:
            return "Invalid host"
    elif hostname.startswith("[") and hostname.endswith("]"):
        hostname = hostname[1:-1]
    if not is_valid_hostname(hostname):
        return "Invalid host: expected a hostname or IP address"
    if kind == "DATADOG":
        hostname, port = f"api.{hostname}", 443
    return check_network_target(hostname, port)


def _is_ip_literal(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def resolve_hostname(hostname: str) -> list[str]:
    """
    Resolve a hostname to IP addresses.

    Args:
        hostname: Hostname to resolve

    Returns:
        List of resolved IP addresses
    """
    try:
        # Get all IP addresses for the hostname
        addr_info = socket.getaddrinfo(hostname, None, socket.AF_UNSPEC)
        ips = list({info[4][0] for info in addr_info})
        return ips
    except socket.gaierror:
        return []


def validate_url(
    url: str,
    allowed_schemes: list[str] | None = None,
    allowed_domains: list[str] | None = None,
    block_private_ips: bool = True,
    resolve_dns: bool = True,
) -> tuple[bool, str | None]:
    """
    Validate a URL for SSRF protection.

    Args:
        url: URL to validate
        allowed_schemes: List of allowed URL schemes (default: ['http', 'https'])
        allowed_domains: Optional list of allowed domains (if set, only these are allowed)
        block_private_ips: Whether to block private/internal IP addresses
        resolve_dns: Whether to resolve DNS and check resolved IPs

    Returns:
        Tuple of (is_valid, error_message)
    """
    if allowed_schemes is None:
        allowed_schemes = ["http", "https"]

    try:
        parsed = urlparse(url)

        # Check scheme
        if parsed.scheme.lower() not in allowed_schemes:
            return False, f"URL scheme '{parsed.scheme}' is not allowed. Allowed: {allowed_schemes}"

        # Extract hostname
        hostname = parsed.hostname
        if not hostname:
            return False, "URL has no hostname"

        # Normalize hostname
        hostname_lower = hostname.lower()

        # Check against blocked hostnames
        if hostname_lower in BLOCKED_HOSTNAMES:
            logger.warning(f"SSRF blocked: hostname '{hostname}' is in blocklist")
            return False, f"Hostname '{hostname}' is not allowed"

        # Check if hostname is a cloud metadata IP
        if hostname in CLOUD_METADATA_IPS:
            logger.warning(f"SSRF blocked: cloud metadata IP '{hostname}'")
            return False, "Cloud metadata endpoints are not allowed"

        # Check if allowed_domains is set and hostname matches
        if allowed_domains:
            domain_allowed = False
            for allowed in allowed_domains:
                if hostname_lower == allowed.lower():
                    domain_allowed = True
                    break
                # Check subdomain match
                if hostname_lower.endswith("." + allowed.lower()):
                    domain_allowed = True
                    break

            if not domain_allowed:
                return False, f"Domain '{hostname}' is not in the allowed list"

        # Check if hostname is an IP address
        try:
            ip = ipaddress.ip_address(hostname)
            if block_private_ips and is_private_ip(hostname):
                logger.warning(f"SSRF blocked: private IP '{hostname}'")
                return False, "Private/internal IP addresses are not allowed"
            # Direct IP access is allowed if not private
        except ValueError:
            # Not an IP address, it's a hostname - resolve it if requested
            if resolve_dns and block_private_ips:
                resolved_ips = resolve_hostname(hostname)
                for ip in resolved_ips:
                    if is_private_ip(ip):
                        logger.warning(f"SSRF blocked: hostname '{hostname}' resolves to private IP '{ip}'")
                        return False, "Hostname resolves to a private/internal IP address"

                    if ip in CLOUD_METADATA_IPS:
                        logger.warning(f"SSRF blocked: hostname '{hostname}' resolves to cloud metadata IP '{ip}'")
                        return False, "Hostname resolves to a cloud metadata endpoint"

        # Check port
        port = parsed.port
        if port:
            # Block common internal service ports
            blocked_ports = [
                22,  # SSH
                23,  # Telnet
                25,  # SMTP
                53,  # DNS
                135,  # RPC
                137,
                138,
                139,  # NetBIOS
                445,  # SMB
                3306,  # MySQL
                5432,  # PostgreSQL
                6379,  # Redis
                27017,  # MongoDB
                11211,  # Memcached
            ]
            if port in blocked_ports and not allowed_domains:
                logger.warning(f"SSRF blocked: port {port} is blocked")
                return False, f"Port {port} is not allowed for external requests"

        return True, None

    except Exception as e:
        logger.warning(f"URL validation error: {e}")
        return False, f"Invalid URL: {str(e)}"


def validate_url_strict(url: str) -> tuple[bool, str | None]:
    """
    Strict URL validation - blocks all private IPs and resolves DNS.

    Args:
        url: URL to validate

    Returns:
        Tuple of (is_valid, error_message)
    """
    return validate_url(
        url,
        allowed_schemes=["https"],  # Only HTTPS
        block_private_ips=True,
        resolve_dns=True,
    )


def validate_url_for_webhook(url: str) -> tuple[bool, str | None]:
    """
    URL validation for webhook destinations.

    Args:
        url: URL to validate

    Returns:
        Tuple of (is_valid, error_message)
    """
    return validate_url(url, allowed_schemes=["http", "https"], block_private_ips=True, resolve_dns=True)


def validate_url_for_openapi_import(url: str) -> tuple[bool, str | None]:
    """
    URL validation for OpenAPI schema imports.

    Args:
        url: URL to validate

    Returns:
        Tuple of (is_valid, error_message)
    """
    return validate_url(
        url,
        allowed_schemes=["https"],  # Only HTTPS for schema imports
        block_private_ips=True,
        resolve_dns=True,
    )
