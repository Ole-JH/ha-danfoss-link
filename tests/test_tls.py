"""Wire compatibility tests for the two Danfoss TLS profiles."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import socket
import ssl
from types import SimpleNamespace
from unittest.mock import Mock

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from ecdsa import SigningKey
from ecdsa.util import sigencode_der
import pytest
from tlslite import X509, TLSConnection, X509CertChain, parsePEMKey
from tlslite.constants import ContentType, Fault
from tlslite.messages import Finished, HelloRequest, Message, ServerKeyExchange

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


@pytest.mark.parametrize(("suite", "size"), [(0xC02B, 16), (0xC02C, 32)])
def test_record_protection(suite: int, size: int) -> None:
    """Check both directions independently of tlslite's record implementation."""
    master, cr, sr = bytes(48), bytes(32), b"s" * 32
    block = bytes(
        tls.calc_key(
            (3, 3),
            master,
            suite,
            b"key expansion",
            client_random=cr,
            server_random=sr,
            output_length=2 * size + 8,
        )
    )
    client_key, server_key = block[:size], block[size : 2 * size]
    client_iv, server_iv = block[-8:-4], block[-4:]
    # The server's explicit nonce need not equal its sequence number.
    nonce = b"abcdefgh"
    aad = bytes(8) + b"\x17\x03\x03\x00\x02"
    encrypted = AESGCM(server_key).encrypt(server_iv + nonce, b"ok", aad)
    record = b"\x17\x03\x03\x00\x1a" + nonce + encrypted
    sock = Mock()
    client = tls.TLSClient(sock, b"", Mock(), initial_data=record * 2)
    records = client._records
    records.calcPendingStates(suite, master, cr, sr, [])
    records.changeReadState()
    records.changeWriteState()
    client._established = True
    assert records.getCipherImplementation() == "cryptography"
    assert client.recv() == b"ok"
    with pytest.raises(ProtocolError, match="authentication"):
        client.recv()  # replay with the wrong sequence number

    client.send(b"x" * 17000)
    wire = b"".join(call.args[0] for call in sock.sendall.call_args_list)
    for seq, length in enumerate((16384, 616)):
        end = 5 + length + 24
        assert wire[:5] == b"\x17\x03\x03" + (length + 24).to_bytes(2, "big")
        aad = seq.to_bytes(8, "big") + wire[:3] + length.to_bytes(2, "big")
        plaintext = AESGCM(client_key).decrypt(client_iv + wire[5:13], wire[13:end], aad)
        assert plaintext == b"x" * length
        wire = wire[end:]
    assert not wire


def test_incorrect_server_finished_blocks_application_data() -> None:
    """Reject an authenticated record containing incorrect Finished verify_data."""
    cert = X509()
    cert.parse((FIXTURES / "server_cert.pem").read_text())
    key = parsePEMKey((FIXTURES / "server_key.pem").read_text(), private=True)
    client_sock, server_sock = socket.socketpair()
    with client_sock, server_sock, ThreadPoolExecutor(max_workers=1) as pool:
        client_sock.settimeout(5)
        server_sock.settimeout(5)
        server = TLSConnection(server_sock)
        # Corrupt verify_data before the server encrypts and authenticates the record.
        server.fault = Fault.badFinished
        peer = pool.submit(server.handshakeServer, certChain=X509CertChain([cert]), privateKey=key)
        client = tls.TLSClient(client_sock, b"", Mock())
        with pytest.raises(ProtocolError, match="TLS server Finished did not verify"):
            client.handshake()
        peer.result()
        with pytest.raises(ProtocolError, match="incomplete"):
            client.send(b"private")
        with pytest.raises(ProtocolError, match="incomplete"):
            client.recv()


@pytest.mark.parametrize("layout", ["fragmented", "coalesced", "wrong_type", "wrong_length"])
def test_server_finished_record_layout(layout: str, monkeypatch: pytest.MonkeyPatch) -> None:
    cert = X509()
    cert.parse((FIXTURES / "server_cert.pem").read_text())
    key = parsePEMKey((FIXTURES / "server_key.pem").read_text(), private=True)
    client_sock, server_sock = socket.socketpair()
    with client_sock, server_sock, ThreadPoolExecutor(max_workers=1) as pool:
        client_sock.settimeout(5)
        server_sock.settimeout(5)
        server = TLSConnection(server_sock)
        send_message = server._sendMsg

        def send_record_layout(message, *args, **kwargs):
            if not isinstance(message, Finished):
                yield from send_message(message, *args, **kwargs)
                return
            wire = message.write()
            if layout == "fragmented":
                fragments = [wire[:2], wire[2:9], wire[9:]]
            elif layout == "coalesced":
                fragments = [wire + HelloRequest().write()]
            elif layout == "wrong_type":
                fragments = [HelloRequest().write()]
            else:
                wire[3] += 1
                fragments = [wire[:4]]
            for fragment in fragments:
                yield from send_message(Message(ContentType.handshake, fragment), *args, **kwargs)

        monkeypatch.setattr(server, "_sendMsg", send_record_layout)
        peer = pool.submit(server.handshakeServer, certChain=X509CertChain([cert]), privateKey=key)
        client = tls.TLSClient(client_sock, b"", Mock())
        if layout in {"fragmented", "coalesced"}:
            client.handshake()
            peer.result()
            server.write(b"connected")
            assert client.recv() == b"connected"
        else:
            with pytest.raises(ProtocolError, match="TLS server Finished did not verify"):
                client.handshake()
            peer.result()
            with pytest.raises(ProtocolError, match="incomplete"):
                client.recv()


def test_mutual_tls_preserves_explicit_brainpool_client_certificate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cert = X509()
    cert.parse((FIXTURES / "server_cert.pem").read_text())
    key = parsePEMKey((FIXTURES / "server_key.pem").read_text(), private=True)
    client_der = ssl.PEM_cert_to_DER_cert((FIXTURES / "app_brainpool_cert.pem").read_text())
    client_key = SigningKey.from_pem((FIXTURES / "app_brainpool_key.pem").read_text())
    client_sock, server_sock = socket.socketpair()
    with client_sock, server_sock, ThreadPoolExecutor(max_workers=1) as pool:
        client_sock.settimeout(5)
        server_sock.settimeout(5)
        server = TLSConnection(server_sock)
        check_cert = server._check_certchain_with_settings

        def allow_fixture_curve(chain, settings):
            # Leave ECDHE negotiation unchanged. Allow the fixture's distinct
            # certificate curve when the peer verifies CertificateVerify.
            settings.eccCurves.append(client_key.curve.name)
            return check_cert(chain, settings)

        monkeypatch.setattr(server, "_check_certchain_with_settings", allow_fixture_curve)
        peer = pool.submit(
            server.handshakeServer, certChain=X509CertChain([cert]), privateKey=key, reqCert=True
        )
        tls.TLSClient(client_sock, client_der, client_key, profile=tls.PROFILE_CONTROL).handshake()
        peer.result()
        received = server.session.clientCertChain.x509List
        assert [bytes(certificate.bytes) for certificate in received] == [client_der]


def test_application_data_requires_finished_handshake() -> None:
    sock = Mock()
    client = tls.TLSClient(sock, b"", Mock())
    with pytest.raises(ProtocolError, match="incomplete"):
        client.send(b"private")
    with pytest.raises(ProtocolError, match="incomplete"):
        client.recv()
    sock.sendall.assert_not_called()
    sock.recv.assert_not_called()


def test_handshake_rejects_encrypted_bad_server_finished(monkeypatch: pytest.MonkeyPatch) -> None:
    sock = Mock()
    client = tls.TLSClient(sock, b"", Mock())
    cipher = 0xC02B
    client_random = b"c" * 32
    server_random = b"s" * 32
    premaster = b"p" * 32
    our_point = b"\x04" + (b"\x11" * 64)

    hello = client._client_hello(client_random)
    transcript = tls.HandshakeHashes()
    transcript.update(hello)
    flight = bytes(tls.msg.ClientKeyExchange(cipher, (3, 3)).createECDH(our_point).write())
    transcript.update(flight)
    master = tls.calc_key(
        (3, 3), premaster, cipher, b"master secret", transcript, client_random, server_random, 48
    )
    client_finished = bytes(
        tls.msg.Finished((3, 3))
        .create(
            tls.calc_key((3, 3), master, cipher, b"client finished", transcript, output_length=12)
        )
        .write()
    )
    transcript.update(client_finished)
    server_finished = bytes(
        tls.msg.Finished((3, 3))
        .create(
            tls.calc_key((3, 3), master, cipher, b"server finished", transcript, output_length=12)
        )
        .write()
    )
    wrong_finished = server_finished[:-1] + bytes([server_finished[-1] ^ 0x01])
    key_block = bytes(
        tls.calc_key(
            (3, 3),
            master,
            cipher,
            b"key expansion",
            client_random=client_random,
            server_random=server_random,
            output_length=40,
        )
    )
    server_key = key_block[16:32]
    server_iv = key_block[-4:]
    nonce = b"nonce123"
    aad = bytes(8) + b"\x16\x03\x03" + len(wrong_finished).to_bytes(2, "big")
    encrypted = AESGCM(server_key).encrypt(server_iv + nonce, wrong_finished, aad)
    record = b"\x16\x03\x03" + (len(wrong_finished) + 24).to_bytes(2, "big") + nonce + encrypted
    sock.recv.side_effect = [b"\x14\x03\x03\x00\x01\x01" + record]

    server = SimpleNamespace(
        cipher_suite=cipher,
        random=server_random,
        getExtension=lambda _ext_type: None,
    )
    monkeypatch.setattr(tls.os, "urandom", lambda n: client_random if n == 32 else (b"\x07" * n))
    monkeypatch.setattr(
        client,
        "_server_flight",
        lambda: (server, SimpleNamespace(named_curve=23, ecdh_Ys=b"\x04" + (b"s" * 64)), False),
    )
    monkeypatch.setattr(client, "_verify_server_key_exchange", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(client, "_ecdhe", lambda _point: (premaster, our_point))

    with pytest.raises(ProtocolError, match="TLS server Finished did not verify"):
        client.handshake()
    with pytest.raises(ProtocolError, match="incomplete"):
        client.send(b"private")
    with pytest.raises(ProtocolError, match="incomplete"):
        client.recv()


def test_reject_legacy_record() -> None:
    client = tls.TLSClient(Mock(), b"", Mock(), initial_data=b"\x80\x03abc")
    with pytest.raises(ProtocolError, match="SSLv2"):
        client._read_record()


_SERVER_HELLO = b"\x02\x00\x00\x26\x03\x03" + bytes(32) + b"\x00\xc0\x2b\x00"
_CERTIFICATE = b"\x0b\x00\x00\x07\x00\x00\x04\x00\x00\x01x"


@pytest.mark.parametrize(
    "flight",
    [
        b"\x02\x00\x00\x22\x03\x03" + bytes(32),
        _SERVER_HELLO + b"\x0b\x00\x00\x06\x00\x00\x03\x00\x00\x01",
        _SERVER_HELLO + _CERTIFICATE + b"\x0c\x00\x00\x04\x03\x00\x17\x41",
    ],
)
def test_truncated_vectors_fail_before_client_auth(flight: bytes) -> None:
    sock, key = Mock(), Mock()
    record = b"\x16\x03\x03" + len(flight).to_bytes(2, "big") + flight
    client = tls.TLSClient(sock, b"", key, initial_data=record)
    with pytest.raises(ProtocolError, match="Malformed TLS server handshake"):
        client.handshake()
    sock.sendall.assert_called_once()  # ClientHello only
    key.sign_digest.assert_not_called()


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
