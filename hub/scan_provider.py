"""Opt-in private ClamAV protocol adapter. No connector or coverage source is installed."""

import hashlib
import math
import re
import socket
import struct
import sys
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from threading import local
from time import monotonic
from uuid import UUID

from django.utils import timezone

from .quarantine import ContentRef, ScanResult, Verdict

_UNIX = getattr(socket, 'AF_UNIX', None)
_PEERCRED = getattr(socket, 'SO_PEERCRED', None) if sys.platform == 'linux' else None
_CREDENTIALS = struct.Struct('=iII')
_CHUNK = 64 * 1024
_MAX_REPLY = 1024


@dataclass(frozen=True, slots=True)
class ClamAVCoverage:
    """Independent trusted evidence, not fields supplied by the clamd text protocol."""

    content: ContentRef
    correlation: UUID
    policy: str
    definitions_valid_until: datetime
    supported: bool
    complete: bool


def _remaining(deadline):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def _instream(stream, data, deadline):
    stream.settimeout(_remaining(deadline))
    stream.sendall(b'zINSTREAM\0')
    for start in range(0, len(data), _CHUNK):
        chunk = data[start:start + _CHUNK]
        stream.settimeout(_remaining(deadline))
        stream.sendall(struct.pack('!I', len(chunk)) + chunk)
    stream.settimeout(_remaining(deadline))
    stream.sendall(b'\0\0\0\0')

    # One command per connection. Require EOF, not just a plausible first record.
    reply = bytearray()
    while len(reply) <= _MAX_REPLY:
        stream.settimeout(_remaining(deadline))
        part = stream.recv(_MAX_REPLY + 1 - len(reply))
        if not part:
            break
        reply.extend(part)
    if reply == b'stream: OK\0':
        return Verdict.COMPLETE_CLEAN
    if (len(reply) <= _MAX_REPLY and re.fullmatch(rb'stream: [!-~]+ FOUND\x00', reply)
            and not reply.startswith((b'stream: Heuristics.Limits.', b'stream: Heuristics.Encrypted.'))):
        return Verdict.DETECTED
    return Verdict.INCOMPLETE


class ClamAVScanner:
    """Synchronous worker adapter. Each thread authenticates its last reply exactly once.

    Trusted local supervision must open a fresh stream per call, bind that call to
    the engine's coverage evidence, and honor the supplied remaining time budgets.
    No client metadata, TCP fallback, or inference of coverage from 'OK'.
    """

    provider = 'clamav'

    def __init__(self, *, connect, coverage, daemon_pid, daemon_uid, policy, max_bytes, timeout, clock=timezone.now):
        if not all(type(value) is int and value > 0 for value in (daemon_pid, daemon_uid, max_bytes)):
            raise ValueError('Expected a pinned non-root daemon and a positive stream limit.')
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('Expected a finite positive scan deadline.')
        self.connect = connect
        self.coverage = coverage
        self.peer = daemon_pid, daemon_uid
        self.policy = policy
        self.max_bytes = max_bytes
        self.timeout = timeout
        self.clock = clock
        self._pending = local()

    def _exchange(self, content, data, correlation):
        if not data or len(data) > self.max_bytes:
            return Verdict.SKIPPED, None
        if not isinstance(data, bytes) or hashlib.sha256(data).hexdigest() != content.sha256:
            return Verdict.INCOMPLETE, None
        if _UNIX is None or _PEERCRED is None:
            raise PermissionError('Local peer authentication is unavailable.')
        deadline = monotonic() + self.timeout
        with closing(self.connect(content, correlation, _remaining(deadline))) as stream:
            if stream.family != _UNIX:
                raise PermissionError('Expected a private local socket.')
            credentials = stream.getsockopt(socket.SOL_SOCKET, _PEERCRED, _CREDENTIALS.size)
            if len(credentials) != _CREDENTIALS.size or _CREDENTIALS.unpack(credentials)[:2] != self.peer:
                raise PermissionError('Unverified local scanner.')
            verdict = _instream(stream, data, deadline)
        _remaining(deadline)
        if verdict == Verdict.INCOMPLETE:
            return verdict, None
        proof = self.coverage(correlation, _remaining(deadline))
        _remaining(deadline)
        if (not isinstance(proof, ClamAVCoverage) or proof.content != content or proof.correlation != correlation
                or proof.policy != self.policy or proof.supported is not True or proof.complete is not True
                or not isinstance(proof.definitions_valid_until, datetime)
                or timezone.is_naive(proof.definitions_valid_until)):
            return Verdict.INCOMPLETE, None
        return verdict, proof.definitions_valid_until

    def scan(self, content: ContentRef, data: bytes, correlation: UUID) -> object:
        self._pending.reply = None
        verdict, valid_until = self._exchange(content, data, correlation)
        ticket = object()
        self._pending.reply = ticket, correlation, ScanResult(content, verdict), valid_until
        return ticket

    def authenticate(self, response: object, correlation: UUID) -> ScanResult | None:
        reply = getattr(self._pending, 'reply', None)
        self._pending.reply = None
        if not reply:
            return None
        ticket, expected, result, valid_until = reply
        if response is not ticket or correlation != expected:
            return None
        if valid_until is not None and self.clock() >= valid_until:
            return ScanResult(result.content, Verdict.STALE)
        return result
