"""Resolve sign-in network metadata without contacting external services."""

import logging
import re
from functools import lru_cache
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network

import maxminddb
from django.conf import settings
from django.core import checks

from accounts.models import SignInLog

logger = logging.getLogger(__name__)
IPSource = SignInLog.IPSource
_PRIVATE_NETWORKS = tuple(ip_network(cidr) for cidr in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', 'fc00::/7'))


def _address(value: str) -> IPv4Address | IPv6Address:
    if '%' in value:
        raise ValueError('Scoped addresses are not valid network hops')
    address = ip_address(value.strip())
    if isinstance(address, IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def _forwarded_address(value: str) -> IPv4Address | IPv6Address:
    # App Service may include a source port. Never split bare IPv6 at its last colon.
    value = value.strip()
    match = re.fullmatch(r"([0-9.]+|\[[0-9a-fA-F:.]+\])(?::([0-9]{1,5}))?", value)
    if not match:
        return _address(value)
    host, port = match.groups()
    if port and not 1 <= int(port) <= 65535:
        raise ValueError('Invalid forwarded port')
    if host.startswith('['):
        if ':' not in host:
            raise ValueError('Expected bracketed IPv6 address')
        host = host[1:-1]
    return _address(host)


def _trusted_networks():
    # Never silently widen a mistyped single-peer entry into a subnet.
    networks = tuple(ip_network(cidr) for cidr in settings.TRUSTED_PROXY_CIDRS)
    if any(network.prefixlen == 0 for network in networks):
        raise ValueError('A default route is not a proxy network')
    return networks


@checks.register('sign_in_network', deploy=True)
def check_sign_in_network(app_configs, **kwargs):
    issues = []
    try:
        networks = _trusted_networks()
    except (ValueError, TypeError):
        issues.append(checks.Error(
            'TRUSTED_PROXY_CIDRS is invalid. Forwarded addresses will be ignored.',
            hint='Use verified peer IPs or exact network prefixes, not host addresses with subnet masks or /0.',
            id='accounts.E001',
        ))
    else:
        if not networks and settings.AZURE_MONITOR_ON_APP_SERVICE:
            issues.append(checks.Warning(
                'App Service forwarding is disabled. Sign-ins may record only the internal connection address.',
                hint='Verify the ingress route before setting TRUSTED_PROXY_CIDRS for this slot.',
                id='accounts.W001',
            ))
    if settings.SIGN_IN_CITY_DB:
        try:
            _city_reader(settings.SIGN_IN_CITY_DB)
        except (OSError, ValueError, maxminddb.InvalidDatabaseError):
            issues.append(checks.Warning(
                'Cannot open SIGN_IN_CITY_DB. Sign-in locations will be unavailable.',
                hint='Check the City database mount and read permissions on this instance.',
                id='accounts.W002',
            ))
    return issues


def resolve_ip(request) -> tuple[str, SignInLog.IPSource]:
    meta = request.META if request is not None else {}
    try:
        peer = _address(meta.get('REMOTE_ADDR') or '')
    except ValueError:
        return 'unknown', IPSource.UNKNOWN
    try:
        trusted = _trusted_networks()
    except (ValueError, TypeError):
        return str(peer), IPSource.UNKNOWN
    forwarded = meta.get('HTTP_X_FORWARDED_FOR') or ''
    if not any(peer in network for network in trusted):
        return str(peer), IPSource.IGNORED if forwarded.strip() else IPSource.PEER

    # Walk from the controlled end; stop before any client-supplied prefix.
    for hop in reversed(forwarded.split(',')):
        try:
            address = _forwarded_address(hop)
        except ValueError:
            break
        if not any(address in network for network in trusted):
            return str(address), IPSource.FORWARDED
    return str(peer), IPSource.PROXY


def _public_address(ip: IPv4Address | IPv6Address) -> bool:
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def network_summary(log: SignInLog) -> tuple[str, str, str]:
    """Return the display IP, location label and detail using only the recorded event."""
    if log.ip_source == IPSource.PROXY:
        return '', 'Proxy only', f'Proxy address: {log.ip_address}. No client IP was available to locate.'
    try:
        ip = _address(log.ip_address)
    except ValueError:
        return '', 'IP unavailable', 'No usable IP was recorded, so a location cannot be estimated.'

    if ip.is_link_local:
        detail = f'Recorded address: {log.ip_address}. A link-local address cannot reveal the public client IP or city.'
        if log.ip_source == IPSource.IGNORED:
            detail += ' Forwarding was ignored because the connection was not from a trusted proxy.'
        return '', 'Link-local address', detail

    if log.ip_source == IPSource.FORWARDED:
        source = 'A trusted proxy forwarded this address.'
    elif log.ip_source == IPSource.IGNORED:
        source = 'Only the connection IP was used because the sender was not a trusted proxy.'
    elif log.ip_source == IPSource.PEER:
        source = 'Request Hub recorded the connection address.'
    elif log.ip_source == IPSource.UNKNOWN:
        return '', 'Location unavailable', f'Recorded address: {log.ip_address}. Its source could not be verified.'
    else:
        source = 'This older entry has no recorded IP source.'

    if log.ip_location:
        return log.ip_address, log.ip_location, f'{source} This estimate describes a network that several people may share, not a device.'
    if ip.is_loopback:
        return log.ip_address, 'Localhost', f'{source} This address points to the local machine, not a public location.'
    if not _public_address(ip):
        label = 'Private network' if any(ip in network for network in _PRIVATE_NETWORKS) else 'Non-public address'
        return log.ip_address, label, (
            f'{source} Different users can appear behind a shared gateway. '
            'This entry has no public IP to estimate a city.'
        )
    return log.ip_address, 'Location not recorded', f'{source} No location estimate was saved for this public IP.'


@lru_cache(maxsize=1)
def _city_reader(path: str):
    return maxminddb.open_database(path)


def approximate_location(address: str, source: SignInLog.IPSource) -> str:
    if not settings.SIGN_IN_CITY_DB or source not in (IPSource.FORWARDED, IPSource.PEER, IPSource.IGNORED):
        return ''
    try:
        ip = ip_address(address)
        if not _public_address(ip):
            return ''
        record = _city_reader(settings.SIGN_IN_CITY_DB).get(address) or {}
        regions = record.get('subdivisions') or []
        parts = (record.get('city'), regions[0] if regions else None, record.get('country'))
        names = [(part.get('names') or {}).get('en') for part in parts if part]
        return ', '.join(dict.fromkeys(name for name in names if name))[:255]
    except Exception:
        # An unavailable or malformed optional database must not interrupt authentication.
        logger.warning('Sign-in location lookup failed. Check SIGN_IN_CITY_DB.')
        return ''
