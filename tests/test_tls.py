"""Wire compatibility tests for the two Danfoss TLS profiles."""

from __future__ import annotations

import hashlib
import ssl
from unittest.mock import Mock

from ecdsa import SigningKey
from ecdsa.util import sigencode_der
import pytest
from tlslite.messages import ServerKeyExchange

from custom_components.danfoss_link.api import tls
from custom_components.danfoss_link.api.client import CONTROL_SERVER_NAME
from custom_components.danfoss_link.api.errors import ProtocolError

from .fake_mdg import FIXTURES


@pytest.mark.parametrize(
    ("profile", "digest"),
    [
        (tls.PROFILE_CONTROL, "261997ccb57e3cfb672a3c5d00236a8767fed43b2af105a027bd70b6561c0581"),
        (tls.PROFILE_APP, "0bf80979a2c14504260ba47f9555fbef056dc821d28b2672c491a2e5470955c9"),
    ],
)
def test_client_hello(profile: str, digest: str) -> None:
    """Freeze the existing wire format with a fixed random, including CC extension order."""
    client = tls.TLSClient(Mock(), b"", Mock(), profile=profile, server_name=CONTROL_SERVER_NAME)
    assert hashlib.sha256(client._client_hello(bytes(32))).hexdigest() == digest


@pytest.mark.parametrize(
    ("cipher", "expected"),
    [(0xC02B, "a03e091a5f5ddb43b665cef2"), (0xC02C, "29f25af679e214bb89395132")],
)
def test_finished(cipher: int, expected: str) -> None:
    """OpenSSL TLS1-PRF with 'client finished' followed by the suite's transcript hash."""
    client = tls.TLSClient(Mock(), b"", Mock())
    client.cipher = cipher
    client._transcript.update(b"transcript")
    assert client._finished(b"secret", b"client finished") == bytes.fromhex("1400000c" + expected)


def test_handshake_spans_records_and_preserves_surplus() -> None:
    sock = Mock()
    # The router already consumed part of a TLS header. The second record
    # finishes the first message and also contains a complete ServerHelloDone.
    sock.recv.side_effect = [
        b"\x03\x00\x02\x02\x00",
        b"\x16\x03\x03\x00\x07\x00\x01x\x0e\x00\x00\x00",
    ]
    client = tls.TLSClient(sock, b"", Mock(), initial_data=b"\x16\x03")
    assert client.has_buffered_data()
    kind, body = client._read_handshake()
    assert kind == 2 and body.getVarBytes(3) == b"x"
    kind, body = client._read_handshake()
    assert kind == 14 and body.getVarBytes(3) == b""
    transcript = b"\x02\x00\x00\x01x\x0e\x00\x00\x00"
    assert client._transcript.digest("sha256") == hashlib.sha256(transcript).digest()
    assert not client.has_buffered_data()


def test_reject_legacy_record() -> None:
    client = tls.TLSClient(Mock(), b"", Mock(), initial_data=b"\x80\x03abc")
    with pytest.raises(ProtocolError, match="SSLv2"):
        client._read_record()


def test_invalid_brainpool_point() -> None:
    client = tls.TLSClient(Mock(), b"", Mock())
    client.group = 29
    with pytest.raises(ProtocolError, match="Invalid ECDHE"):
        client._ecdhe(b"\x04" + bytes(80))


def test_brainpool_server_signature_covers_wire_parameters() -> None:
    """Sign the wire bytes independently of tlslite's parameter serializer."""
    cert = (FIXTURES / "app_brainpool_cert.pem").read_text()
    key = SigningKey.from_pem((FIXTURES / "app_brainpool_key.pem").read_text())
    client = tls.TLSClient(Mock(), b"", Mock())
    client.server_certs = [ssl.PEM_cert_to_DER_cert(cert)]
    point = key.verifying_key.to_string("uncompressed")
    params = b"\x03\x00\x1d\x51" + point
    cr, sr = bytes(32), b"s" * 32
    ske = ServerKeyExchange(0xC02B, (3, 3)).createECDH(3, 29, point)
    ske.hashAlg, ske.signAlg = 4, 3
    ske.signature = key.sign(cr + sr + params, hashfunc=hashlib.sha256, sigencode=sigencode_der)
    client._verify_server_key_exchange(cr, sr, ske)
    ske.named_curve = 23
    with pytest.raises(ProtocolError, match="signature is invalid"):
        client._verify_server_key_exchange(cr, sr, ske)
