# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Create a private CA, issue server certificates from it, and check them.

Pure functions over PEM bytes: no files, Kubernetes or network. Example::

    ca = create_ca("Helix private CA")
    server = issue_server_certificate(ca, "api", dns_names=["api.helix.svc"], ip_addresses=["127.0.0.1"])
    verify_server_certificate(server.certificate_pem, server.key_pem, ca.certificate_pem, dns_names=["api.helix.svc"])
    when = renewal_deadline(server.certificate_pem)

Every failure is a `CertificateError`. Datetimes without a time zone are read as UTC.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.types import PublicKeyTypes
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

DEFAULT_CA_LIFETIME = timedelta(days=3650)
DEFAULT_SERVER_LIFETIME = timedelta(days=90)
# Renew once this fraction of the lifetime is left.
DEFAULT_RENEWAL_WINDOW = 1 / 3
_CLOCK_SKEW = timedelta(minutes=5)
_MAX_COMMON_NAME = 64  # RFC 5280 upper bound
# Exact host names: letters, digits and hyphens in labels of up to 63 characters, 253 in total, no trailing dot.
_HOST_NAME = re.compile(
    r"(?=.{1,253}$)[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*"
)


class CertificateError(ValueError):
    """A certificate request or check failed. Messages never contain key material."""


@dataclass(frozen=True)
class KeyAndCertificate:
    """A PEM certificate and its unencrypted PEM private key.

    The key is left out of `repr`, `==` and `hash` so it does not reach logs by accident.
    """

    key_pem: bytes = field(repr=False, compare=False)
    certificate_pem: bytes


def create_ca(
    common_name: str,
    *,
    lifetime: timedelta = DEFAULT_CA_LIFETIME,
    now: datetime | None = None,
) -> KeyAndCertificate:
    """Create a self-signed CA that can sign server certificates but no sub-CAs."""
    name = _name(common_name)
    start, end = _validity(now, lifetime, "CA lifetime")
    key = ec.generate_private_key(ec.SECP256R1())
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(start)
        .not_valid_after(end)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(_key_usage(key_cert_sign=True, crl_sign=True), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    return _pem(key, certificate)


def issue_server_certificate(
    ca: KeyAndCertificate,
    common_name: str,
    *,
    dns_names: Sequence[str] = (),
    ip_addresses: Sequence[str] = (),
    lifetime: timedelta = DEFAULT_SERVER_LIFETIME,
    now: datetime | None = None,
) -> KeyAndCertificate:
    """Issue a server-auth certificate for exactly the given DNS names and IPs, with a fresh key."""
    subject = _name(common_name)
    names = _general_names(dns_names, ip_addresses)
    if not names:
        raise CertificateError("A server certificate needs at least one DNS name or IP address.")
    start, end = _validity(now, lifetime, "server certificate lifetime")
    ca_certificate = _load_certificate(ca.certificate_pem)
    ca_key = _load_private_key(ca.key_pem)
    if _public_der(ca_key.public_key()) != _public_der(ca_certificate.public_key()):
        raise CertificateError("The CA private key does not match the CA certificate.")
    _require_ca(ca_certificate, start + _CLOCK_SKEW)
    if end > ca_certificate.not_valid_after_utc:
        raise CertificateError("The server certificate would outlive the CA; use a shorter lifetime or renew the CA.")

    key = ec.generate_private_key(ec.SECP256R1())
    try:
        ca_key_id = ca_certificate.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value
    except x509.ExtensionNotFound:
        ca_key_id = x509.SubjectKeyIdentifier.from_public_key(ca_certificate.public_key())
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(ca_certificate.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(start)
        .not_valid_after(end)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(_key_usage(digital_signature=True), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ca_key_id), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    return _pem(key, certificate)


def verify_server_certificate(
    certificate_pem: bytes,
    key_pem: bytes,
    ca_certificate_pem: bytes,
    *,
    dns_names: Sequence[str] = (),
    ip_addresses: Sequence[str] = (),
    now: datetime | None = None,
) -> None:
    """Raise CertificateError unless the certificate is usable by a server today.

    `ca_certificate_pem` may hold several CAs (for example during a CA change); one of them must
    have signed the certificate. Checks that issuer is a valid CA, the key matches, the certificate
    is valid now and allows server auth, and its names include every one given.
    Extra names in the certificate are allowed.
    """
    certificate = _load_certificate(certificate_pem)
    key = _load_private_key(key_pem)
    issuer = next((ca for ca in _load_certificates(ca_certificate_pem) if _issued_by(certificate, ca)), None)
    if issuer is None:
        raise CertificateError("The certificate was not issued by the given CA.")
    if _public_der(key.public_key()) != _public_der(certificate.public_key()):
        raise CertificateError("The private key does not match the certificate.")

    moment = _utc(now)
    # CA first: when it has expired, renewing the server certificate cannot help.
    _require_ca(issuer, moment)
    _require_valid_at(certificate, moment, "certificate")

    try:
        if certificate.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
            raise CertificateError("The certificate is a CA certificate, not a server certificate.")
    except x509.ExtensionNotFound:
        pass
    try:
        usage = certificate.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    except x509.ExtensionNotFound:
        usage = None
    if usage is None or ExtendedKeyUsageOID.SERVER_AUTH not in usage:
        raise CertificateError("The certificate does not allow server authentication.")

    try:
        san = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        san = x509.SubjectAlternativeName([])
    have_dns = {n.lower() for n in san.get_values_for_type(x509.DNSName)}
    have_ips = set(san.get_values_for_type(x509.IPAddress))
    if not have_dns and not have_ips:
        raise CertificateError("The certificate has no DNS or IP names.")
    # Clients dial `host` and `host.` alike, so compare without the trailing dot.
    missing = sorted(n for n in dns_names if n.lower().rstrip(".") not in have_dns)
    missing += sorted(str(ip) for ip in _parse_ips(ip_addresses) if ip not in have_ips)
    if missing:
        raise CertificateError(f"The certificate does not cover: {', '.join(missing)}.")


def renewal_deadline(certificate_pem: bytes, window: float = DEFAULT_RENEWAL_WINDOW) -> datetime:
    """Return when to start renewing: `window` (a fraction of the lifetime) before expiry."""
    if not 0 < window <= 1:
        raise CertificateError("The renewal window must be greater than 0 and at most 1 (a fraction of the lifetime).")
    certificate = _load_certificate(certificate_pem)
    lifetime = certificate.not_valid_after_utc - certificate.not_valid_before_utc
    return certificate.not_valid_after_utc - lifetime * window


def _name(common_name: str) -> x509.Name:
    if not 1 <= len(common_name) <= _MAX_COMMON_NAME:
        raise CertificateError(f"The common name must be 1 to {_MAX_COMMON_NAME} characters.")
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _general_names(dns_names: Sequence[str], ip_addresses: Sequence[str]) -> list[x509.GeneralName]:
    hosts: list[str] = []
    for name in dns_names:
        if not _HOST_NAME.fullmatch(name):
            raise CertificateError(
                f"Invalid DNS name {name[:64]!r}: use an exact host name (letters, digits, hyphens and dots; "
                "no wildcard, spaces or trailing dot)."
            )
        if name.lower() not in hosts:
            hosts.append(name.lower())
    names: list[x509.GeneralName] = [x509.DNSName(h) for h in hosts]
    names += [x509.IPAddress(ip) for ip in dict.fromkeys(_parse_ips(ip_addresses))]
    return names


def _parse_ips(ip_addresses: Sequence[str]) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    try:
        return [ipaddress.ip_address(ip) for ip in ip_addresses]
    except ValueError:
        raise CertificateError("An IP address is not valid.") from None


def _key_usage(
    *, digital_signature: bool = False, key_cert_sign: bool = False, crl_sign: bool = False
) -> x509.KeyUsage:
    return x509.KeyUsage(
        digital_signature=digital_signature,
        content_commitment=False,
        key_encipherment=False,
        data_encipherment=False,
        key_agreement=False,
        key_cert_sign=key_cert_sign,
        crl_sign=crl_sign,
        encipher_only=False,
        decipher_only=False,
    )


def _validity(now: datetime | None, lifetime: timedelta, label: str) -> tuple[datetime, datetime]:
    """Return (not_before, not_after): backdated for clock skew, whole seconds as stored in the certificate."""
    if lifetime <= timedelta(0):
        raise CertificateError(f"The {label} must be positive.")
    start = _utc(now).replace(microsecond=0) - _CLOCK_SKEW
    try:
        return start, start + _CLOCK_SKEW + lifetime
    except OverflowError:
        raise CertificateError(f"The {label} is too long.") from None


def _require_ca(ca: x509.Certificate, moment: datetime) -> None:
    try:
        constraints = ca.extensions.get_extension_for_class(x509.BasicConstraints).value
        usage = ca.extensions.get_extension_for_class(x509.KeyUsage).value
    except x509.ExtensionNotFound:
        raise CertificateError("The CA certificate is not a CA certificate.") from None
    if not (constraints.ca and usage.key_cert_sign):
        raise CertificateError("The CA certificate is not a CA certificate.")
    _require_valid_at(ca, moment, "CA certificate")


def _require_valid_at(certificate: x509.Certificate, moment: datetime, label: str) -> None:
    if moment < certificate.not_valid_before_utc:
        raise CertificateError(f"The {label} is not valid yet.")
    if moment >= certificate.not_valid_after_utc:
        raise CertificateError(f"The {label} has expired.")


def _issued_by(certificate: x509.Certificate, issuer: x509.Certificate) -> bool:
    try:
        certificate.verify_directly_issued_by(issuer)
    except (ValueError, TypeError, InvalidSignature):
        return False
    return True


def _load_certificate(pem: bytes) -> x509.Certificate:
    return _load_certificates(pem)[0]


def _load_certificates(pem: bytes) -> list[x509.Certificate]:
    try:
        return x509.load_pem_x509_certificates(pem)
    except ValueError:
        raise CertificateError("Could not read a PEM certificate.") from None


def _load_private_key(pem: bytes) -> ec.EllipticCurvePrivateKey:
    try:
        key = serialization.load_pem_private_key(pem, password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        raise CertificateError("Could not read an unencrypted PEM private key.") from None
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise CertificateError("Only elliptic-curve private keys are supported.")
    return key


def _public_der(public_key: PublicKeyTypes) -> bytes:
    return public_key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)


def _pem(key: ec.EllipticCurvePrivateKey, certificate: x509.Certificate) -> KeyAndCertificate:
    return KeyAndCertificate(
        key_pem=key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
        certificate_pem=certificate.public_bytes(serialization.Encoding.PEM),
    )


def _utc(moment: datetime | None) -> datetime:
    if moment is None:
        return datetime.now(timezone.utc)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
