"""The certificate a site serves on port 443, and whether it can be trusted."""
import ssl
from datetime import datetime, timezone

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import dsa, ec, ed448, ed25519, rsa
from cryptography.x509.oid import NameOID

from .names import Name
from .net import connect, tls_context

CURVES = {"secp256r1": "P-256", "secp384r1": "P-384", "secp521r1": "P-521"}

# OpenSSL verification codes worth explaining.
PROBLEMS = {
    9:  "The certificate is not valid yet",
    10: "The certificate has expired",
    18: "The certificate is self-signed",
    19: "The certificate chain ends in an untrusted self-signed root",
    20: "The issuer is not trusted, or the server did not send its full certificate chain",
    21: "The server did not send its full certificate chain",
    62: "The certificate is for a different name",
}


def _name(name: x509.Name, *oids) -> str | None:
    for oid in oids:
        if found := name.get_attributes_for_oid(oid):
            return str(found[0].value)
    return None


def _key(key) -> str:
    if isinstance(key, rsa.RSAPublicKey):
        return f"RSA {key.key_size} bit"
    if isinstance(key, ec.EllipticCurvePublicKey):
        return f"ECDSA {CURVES.get(key.curve.name, key.curve.name)}"
    if isinstance(key, dsa.DSAPublicKey):
        return f"DSA {key.key_size} bit"
    if isinstance(key, ed25519.Ed25519PublicKey):
        return "Ed25519"
    if isinstance(key, ed448.Ed448PublicKey):
        return "Ed448"
    return "Unknown"


def parse_certificate(der: bytes, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    cert = x509.load_der_x509_certificate(der)
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        names = san.get_values_for_type(x509.DNSName) + [str(i) for i in san.get_values_for_type(x509.IPAddress)]
    except (x509.ExtensionNotFound, ValueError):
        names = []
    try:
        key = _key(cert.public_key())
    except Exception:   # key types the library does not support
        key = "Unknown"
    algorithm = cert.signature_hash_algorithm
    return {
        "subject": _name(cert.subject, NameOID.COMMON_NAME),
        "organization": _name(cert.subject, NameOID.ORGANIZATION_NAME),
        "issuer": _name(cert.issuer, NameOID.ORGANIZATION_NAME, NameOID.COMMON_NAME),
        "issuer_name": _name(cert.issuer, NameOID.COMMON_NAME),
        "issued_on": cert.not_valid_before_utc.isoformat(),
        "expires_on": cert.not_valid_after_utc.isoformat(),
        "days_left": (cert.not_valid_after_utc - now).days,
        "lifetime_days": (cert.not_valid_after_utc - cert.not_valid_before_utc).days,
        "names": names,
        "key": key,
        "signature": algorithm.name.upper() if algorithm else "Built into key type",
        "serial": f"{cert.serial_number:x}",
        "sha256": cert.fingerprint(hashes.SHA256()).hex(":").upper(),
    }


async def _handshake(host: str, context: ssl.SSLContext) -> dict:
    _, writer = await connect(host, 443, context)
    try:
        tls = writer.get_extra_info("ssl_object")
        cipher = tls.cipher()
        return {**parse_certificate(tls.getpeercert(binary_form=True)),
                "tls_version": tls.version(), "cipher": cipher[0] if cipher else None}
    finally:
        writer.close()


async def collect(name: Name) -> dict:
    try:
        return {"trusted": True, "problem": None, **await _handshake(name.host, tls_context(True))}
    except ssl.SSLCertVerificationError as e:
        problem = PROBLEMS.get(e.verify_code, f"The certificate could not be verified ({e.verify_message})")
    # Not trusted: connect again without checks, only to read and show the certificate.
    return {"trusted": False, "problem": problem, **await _handshake(name.host, tls_context(False))}
