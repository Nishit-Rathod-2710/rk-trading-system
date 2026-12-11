r"""Make a self-signed HTTPS certificate for the dashboard (remote mode, reached from your phone or laptop).

Run on the VPS, giving the VPS public IP (one or more --ip, optional --dns):

    .venv\Scripts\python.exe scripts\make_dashboard_cert.py --ip 203.0.113.5

It writes data/tls/dashboard.crt and data/tls/dashboard.key (data/ is not committed) and prints the settings to put
in config/settings.local.yaml. Browsers show a "not trusted" warning once per device because nobody vouches for a
self-signed certificate; the connection is still encrypted. Valid for 825 days: run it again before it expires.
"""

from __future__ import annotations

import argparse
import ipaddress
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

ROOT = Path(__file__).resolve().parent.parent
DAYS = 825


def make_cert(ips: list[str], dns: list[str], out_dir: Path) -> tuple[Path, Path]:
    """Write ``dashboard.crt`` and ``dashboard.key`` into ``out_dir``; returns their paths."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Gold Bot dashboard")])
    san = [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
    san += [x509.IPAddress(ipaddress.ip_address(i)) for i in ips]
    san += [x509.DNSName(d) for d in dns]
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=DAYS))
            .add_extension(x509.SubjectAlternativeName(san), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    out_dir.mkdir(parents=True, exist_ok=True)
    crt, pem = out_dir / "dashboard.crt", out_dir / "dashboard.key"
    crt.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()))
    return crt, pem


def main() -> int:
    ap = argparse.ArgumentParser(description="Self-signed HTTPS certificate for the Gold Bot dashboard")
    ap.add_argument("--ip", action="append", default=[], help="VPS public IP (repeat for several)")
    ap.add_argument("--dns", action="append", default=[], help="a host name that points at the VPS (optional)")
    ap.add_argument("--out", default=str(ROOT / "data" / "tls"), help="output folder (default data/tls)")
    a = ap.parse_args()
    if not a.ip and not a.dns:
        print("Give at least one --ip (the VPS public IP) or --dns.", file=sys.stderr)
        return 1
    try:
        for i in a.ip:
            ipaddress.ip_address(i)
    except ValueError as e:
        print(f"Not an IP address: {e}", file=sys.stderr)
        return 1
    crt, key = make_cert(a.ip, a.dns, Path(a.out))
    print(f"Wrote {crt}\nWrote {key}  (keep this file private)\n")
    print("Put this in config/settings.local.yaml (next to the dashboard login settings, see DEPLOY.md):\n")
    print("dashboard:\n  tls_cert: data/tls/dashboard.crt\n  tls_key: data/tls/dashboard.key")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
