"""A small TLS 1.2 client (ECDHE-ECDSA with AES-GCM) for the Danfoss MDG network.

The relay signs with brainpoolP320r1 even when it negotiates P-256 ECDHE.
OpenSSL rejects that TLS signing curve. The routed CC also needs the app's
ClientHello and nonstandard group 29. See docs/tls.md for the library boundary.

The handshake logic is derived from the MIT-licensed client in
https://github.com/dfhdsrfjgdf/ha-danfoss-link (see NOTICE).

The ServerKeyExchange signature is checked against the presented certificate.
Controller reconnects also require a pinned public key. Relay and initial
pairing TLS handshakes do not validate the peer certificate chain.
"""

from __future__ import annotations

import contextlib
import hmac
import os
import socket

from asn1crypto import x509 as asn1_x509
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric import ec, x25519
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from ecdsa import ECDH, BRAINPOOLP320r1, MalformedPointError, SigningKey, VerifyingKey
from ecdsa.util import sigdecode_der, sigencode_der
from tlslite import extensions as ext, messages as msg
from tlslite.constants import (
    CertificateType,
    CipherSuite,
    ContentType,
    ExtensionType,
    HandshakeType,
    HashAlgorithm,
    SignatureAlgorithm,
)
from tlslite.defragmenter import Defragmenter
from tlslite.errors import BaseTLSException, TLSAbruptCloseError, TLSBadRecordMAC
from tlslite.handshakehashes import HandshakeHashes
from tlslite.mathtls import calc_key
from tlslite.messagesocket import MessageSocket
from tlslite.utils.codec import Parser
from tlslite.x509 import X509
from tlslite.x509certchain import X509CertChain

from .credentials import _curve_from_params, public_key_sha256
from .errors import CannotConnect, ControllerKeyMismatch, ProtocolError

# Some tlslite parsers assert field constraints or look up identifiers in tables.
_DECODE_ERRORS = (SyntaxError, BaseTLSException, AssertionError, ValueError, LookupError)
_TLS12 = (3, 3)
TLS_ECDHE_ECDSA_AES256_GCM_SHA384 = CipherSuite.TLS_ECDHE_ECDSA_WITH_AES_256_GCM_SHA384
_KEY_LENGTHS = {
    TLS_ECDHE_ECDSA_AES256_GCM_SHA384: 32,
    CipherSuite.TLS_ECDHE_ECDSA_WITH_AES_128_GCM_SHA256: 16,
}

_ECDHE_GROUPS: dict[int, ec.EllipticCurve | None] = {
    0x0017: ec.SECP256R1(),
    0x0018: ec.SECP384R1(),
    0x0019: ec.SECP521R1(),
    0x001D: None,  # x25519
}
_BRAINPOOL320_POINT_LEN = 1 + 2 * 40


def _brainpool320_ecdh(server_point: bytes) -> tuple[bytes, bytes]:
    """ECDH on brainpoolP320r1; returns (shared x-coordinate, our uncompressed point)."""
    exchange = ECDH(curve=BRAINPOOLP320r1)
    exchange.load_received_public_key_bytes(server_point)
    ours = exchange.generate_private_key()
    return exchange.generate_sharedsecret_bytes(), ours.to_string("uncompressed")


# The exact ClientHello offer of the Danfoss Link app (patched OpenSSL). The CC
# rejects other shapes with a handshake_failure alert.
_APP_CIPHERS = [
    0xC030, 0xC02C, 0xC028, 0xC024, 0xC014, 0xC00A, 0x00A5, 0x00A3, 0x00A1,
    0x009F, 0x006B, 0x006A, 0x0069, 0x0068, 0x0039, 0x0038, 0x0037, 0x0036,
    0xC032, 0xC02E, 0xC02A, 0xC026, 0xC00F, 0xC005, 0x009D, 0x003D, 0x0035,
    0xC02F, 0xC02B, 0xC027, 0xC023, 0xC013, 0xC009, 0x00A4, 0x00A2, 0x00A0,
    0x009E, 0x0067, 0x0040, 0x003F, 0x003E, 0x0033, 0x0032, 0x0031, 0x0030,
    0xC031, 0xC02D, 0xC029, 0xC025, 0xC00E, 0xC004, 0x009C, 0x003C, 0x002F,
    0x0007, 0xC012, 0xC008, 0x0016, 0x0013, 0x0010, 0x000D, 0xC00D, 0xC003,
    0x000A, 0x00FF,
]  # fmt: skip
_APP_GROUPS = [
    0x0017, 0x001D, 0x0019, 0x001C, 0x001B, 0x0018, 0x001A,
    0x0016, 0x000E, 0x000D, 0x000B, 0x000C, 0x0009, 0x000A,
]  # fmt: skip
_APP_SIGALGS = [(digest, sig) for digest in (6, 5, 4, 3, 2) for sig in (1, 2, 3)]
_SIGALGS = [(4, 3), (5, 3), (6, 3), (4, 1), (5, 1), (6, 1)]

PROFILE_CONTROL = "control"
PROFILE_APP = "app"


class _AESGCM:
    """tlslite AEAD interface backed exclusively by cryptography."""

    isAEAD = True
    isBlockCipher = False
    nonceLength = 12
    tagLength = 16
    implementation = "cryptography"

    def __init__(self, key: bytearray, implementations: list[str]) -> None:
        self.name = f"aes{len(key) * 8}gcm"
        self._cipher = AESGCM(bytes(key))

    def seal(self, nonce: bytearray, data: bytearray, aad: bytearray) -> bytearray:
        return bytearray(self._cipher.encrypt(bytes(nonce), bytes(data), bytes(aad)))

    def open(self, nonce: bytearray, data: bytearray, aad: bytearray) -> bytearray | None:
        try:
            return bytearray(self._cipher.decrypt(bytes(nonce), bytes(data), bytes(aad)))
        except InvalidTag:
            return None  # tlslite raises TLSBadRecordMAC


class _Records(MessageSocket):
    """Override tlslite-ng's private cipher factory for our two TLS 1.2 suites."""

    @staticmethod
    def _getCipherSettings(cipherSuite: int) -> tuple[int, int, type[_AESGCM]]:
        return _KEY_LENGTHS[cipherSuite], 4, _AESGCM

    def _decryptSSL2(self, data: bytearray, padding: int) -> bytearray:
        # tlslite also recognizes legacy headers, even after TLS 1.2 negotiation.
        raise ProtocolError("Unexpected SSLv2 record")


class _Transport:
    """Serve bytes already read by the router before reading the socket."""

    def __init__(self, sock: socket.socket, initial_data: bytes) -> None:
        self.sock = sock
        self.buffer = initial_data

    def recv(self, size: int) -> bytes:
        if not self.buffer:
            self.buffer = self.sock.recv(16384)
        data, self.buffer = self.buffer[:size], self.buffer[size:]
        return data

    def send(self, data: bytearray) -> int:
        self.sock.sendall(data)
        return len(data)


class TLSClient:
    """A blocking TLS 1.2 client over an already connected socket."""

    def __init__(
        self,
        sock: socket.socket,
        cert_der: bytes,
        signing_key: SigningKey,
        *,
        profile: str = PROFILE_CONTROL,
        server_name: str | None = None,
        initial_data: bytes = b"",
        cc_key_sha256: str | None = None,
    ) -> None:
        self.sock = sock
        self._cert_der = cert_der
        self._signing_key = signing_key
        self._profile = profile
        self._server_name = server_name
        self._cc_key_sha256 = cc_key_sha256
        self._transport = _Transport(sock, initial_data)
        self._messages = Defragmenter()
        self._messages.add_dynamic_size(ContentType.handshake, 1, 3)
        self._transcript = HandshakeHashes()
        self._records = _Records(self._transport, self._messages)
        self._records.version = _TLS12
        self._established = False
        self.server_certs: list[bytes] = []
        self.cipher: int | None = None
        self.group: int | None = None

    # ------------------------------------------------------------------ I/O

    def _read_record(self) -> tuple[int, bytes]:
        try:
            # The transport is blocking, so recvRecord yields a complete record.
            header, parser = next(self._records.recvRecord())
        except TLSAbruptCloseError as err:
            raise CannotConnect("Connection closed by peer") from err
        except TLSBadRecordMAC as err:
            raise ProtocolError("TLS record failed authentication") from err
        except _DECODE_ERRORS as err:
            raise ProtocolError("Malformed TLS record") from err
        return header.type, bytes(parser.bytes)

    def _send_record(
        self, content_type: int, fragment: bytes, version: tuple[int, int] = _TLS12
    ) -> None:
        self._records.version = version
        self._records.sendMessageBlocking(msg.Message(content_type, bytearray(fragment)))
        self._records.version = _TLS12

    def has_buffered_data(self) -> bool:
        """True if bytes are already read from the socket but not yet returned."""
        return bool(self._transport.buffer)

    # ------------------------------------------------------------ handshake

    def _read_handshake(self) -> tuple[int, Parser]:
        while (item := self._messages.get_message()) is None:
            content_type, fragment = self._read_record()
            if content_type == ContentType.alert:
                raise ProtocolError(f"TLS alert during handshake: {fragment.hex()}")
            if content_type != ContentType.handshake:
                raise ProtocolError(f"Expected handshake record, got type {content_type}")
            self._messages.add_data(content_type, fragment)
        _, message = item
        self._transcript.update(message)
        # tlslite message parsers consume the length prefix after the type.
        return message[0], Parser(message[1:])

    def _client_hello(self, client_random: bytes) -> bytes:
        if self._profile == PROFILE_APP:
            ciphers = _APP_CIPHERS
            extensions = [
                ext.ECPointFormatsExtension().create([3, 0, 1, 2]),
                ext.SupportedGroupsExtension().create(_APP_GROUPS),
                ext.SignatureAlgorithmsExtension().create(_APP_SIGALGS),
                ext.HeartbeatExtension().create(1),
                ext.PaddingExtension().create(250),
            ]
        else:
            ciphers = list(_KEY_LENGTHS)
            extensions = [
                ext.SignatureAlgorithmsExtension().create(_SIGALGS),
                ext.SupportedGroupsExtension().create([23]),
                ext.ECPointFormatsExtension().create([0]),
                ext.RenegotiationInfoExtension().create(b""),
                ext.TLSExtension(extType=ExtensionType.extended_master_secret).create(b""),
            ]
            if self._server_name:
                extensions.append(ext.SNIExtension().create(self._server_name.encode()))
            extensions.append(ext.SignatureAlgorithmsCertExtension().create(_SIGALGS))
        return bytes(
            msg.ClientHello()
            .create(_TLS12, client_random, b"", ciphers, extensions=extensions)
            .write()
        )

    def handshake(self) -> None:
        client_random = os.urandom(32)
        hello = self._client_hello(client_random)
        self._transcript.update(hello)
        self._send_record(
            ContentType.handshake, hello, (3, 1) if self._profile == PROFILE_APP else _TLS12
        )

        try:
            server, ske, cert_requested = self._server_flight()
            ems = server.getExtension(ExtensionType.extended_master_secret) is not None
        except _DECODE_ERRORS as err:
            raise ProtocolError("Malformed TLS server handshake") from err

        self.cipher = server.cipher_suite
        self.group = ske.named_curve
        self._verify_server_key_exchange(client_random, server.random, ske)
        if (
            self._cc_key_sha256 is not None
            and public_key_sha256(self.server_certs[0]) != self._cc_key_sha256
        ):
            raise ControllerKeyMismatch("CC public key does not match the stored fingerprint")
        premaster, our_point = self._ecdhe(bytes(ske.ecdh_Ys))

        flight = bytearray()
        if cert_requested:
            cert = X509()
            try:
                cert.parseBinary(self._cert_der)
            except _DECODE_ERRORS as err:
                raise ProtocolError("Cannot encode client certificate") from err
            flight += (
                msg.Certificate(CertificateType.x509, _TLS12).create(X509CertChain([cert])).write()
            )
        flight += msg.ClientKeyExchange(self.cipher, _TLS12).createECDH(our_point).write()
        # EMS and CertificateVerify cover the transcript through ClientKeyExchange.
        self._transcript.update(flight)

        master = calc_key(
            _TLS12,
            premaster,
            self.cipher,
            b"extended master secret" if ems else b"master secret",
            self._transcript,
            client_random,
            server.random,
            48,
        )
        # No fallback implementations if tlslite changes its cipher factory.
        self._records.calcPendingStates(self.cipher, master, client_random, server.random, [])

        if cert_requested:
            signature = self._signing_key.sign_digest(
                self._transcript.digest("sha256"), sigencode=sigencode_der
            )
            # In TLS 1.2 the pair specifies SHA-256 and ECDSA regardless of curve.
            proof = (
                msg.CertificateVerify(_TLS12)
                .create(signature, (HashAlgorithm.sha256, SignatureAlgorithm.ecdsa))
                .write()
            )
            self._transcript.update(proof)
            flight += proof

        self._send_record(ContentType.handshake, flight)
        self._send_record(ContentType.change_cipher_spec, msg.ChangeCipherSpec().create().write())
        finished = self._finished(master, b"client finished")
        self._records.changeWriteState()
        self._send_record(ContentType.handshake, finished)
        self._transcript.update(finished)

        if self._read_record() != (ContentType.change_cipher_spec, b"\x01"):
            raise ProtocolError("Expected server ChangeCipherSpec")
        self._records.changeReadState()
        expected = self._finished(master, b"server finished")
        received = bytearray()
        while len(received) < len(expected):
            content_type, fragment = self._read_record()
            if content_type != ContentType.handshake or not fragment:
                raise ProtocolError("TLS server Finished did not verify")
            # TLS 1.2 Finished has a fixed size. Ignore coalesced post-handshake
            # messages, just as recv() ignores them in separate records.
            received.extend(fragment[: len(expected) - len(received)])
            header_length = min(4, len(received))
            if received[:header_length] != expected[:header_length]:
                raise ProtocolError("TLS server Finished did not verify")
        if not hmac.compare_digest(received, expected):
            raise ProtocolError("TLS server Finished did not verify")
        self._established = True

    def _finished(self, master: bytes, label: bytes) -> bytes:
        verify = calc_key(_TLS12, master, self.cipher, label, self._transcript, output_length=12)
        return bytes(msg.Finished(_TLS12).create(verify).write())

    def _server_flight(self) -> tuple[msg.ServerHello, msg.ServerKeyExchange, bool]:
        kind, parser = self._read_handshake()
        if kind != HandshakeType.server_hello:
            raise ProtocolError("Expected ServerHello")
        server = msg.ServerHello().parse(parser)
        if server.server_version != _TLS12 or server.compression_method != 0:
            raise ProtocolError("Unsupported TLS version or compression")
        if server.cipher_suite not in _KEY_LENGTHS:
            raise ProtocolError(f"Server chose unsupported cipher 0x{server.cipher_suite:04X}")

        kind, parser = self._read_handshake()
        if kind != HandshakeType.certificate:
            raise ProtocolError("Expected server certificate")
        # Keep DER opaque until the signing key is checked against known curves.
        parser.startLengthCheck(3)
        chain = Parser(parser.getVarBytes(3))
        parser.stopLengthCheck()
        while chain.getRemainingLength():
            self.server_certs.append(bytes(chain.getVarBytes(3)))
        if not self.server_certs or not all(self.server_certs):
            raise ProtocolError("Missing server certificate")

        kind, parser = self._read_handshake()
        if kind != HandshakeType.server_key_exchange:
            raise ProtocolError("Expected ServerKeyExchange")
        ske = msg.ServerKeyExchange(server.cipher_suite, _TLS12).parse(parser)
        if (
            ske.curve_type != 3
            or ske.signAlg != SignatureAlgorithm.ecdsa
            or ske.hashAlg not in (2, 3, 4, 5, 6)
        ):
            raise ProtocolError("Unsupported ServerKeyExchange parameters")

        kind, parser = self._read_handshake()
        cert_requested = kind == HandshakeType.certificate_request
        if cert_requested:
            msg.CertificateRequest(_TLS12).parse(parser)
            kind, parser = self._read_handshake()
        if kind != HandshakeType.server_hello_done:
            raise ProtocolError("Expected ServerHelloDone")
        msg.ServerHelloDone().parse(parser)
        if not self._messages.is_empty():
            raise ProtocolError("Unexpected handshake data after ServerHelloDone")
        return server, ske, cert_requested

    def _verify_server_key_exchange(
        self, client_random: bytes, server_random: bytes, ske: msg.ServerKeyExchange
    ) -> None:
        """Check the signature against the presented certificate, not a trust anchor."""
        try:
            key_info = asn1_x509.Certificate.load(self.server_certs[0]).public_key
            curve = _curve_from_params(key_info["algorithm"]["parameters"])
            verifying_key = VerifyingKey.from_string(key_info["public_key"].native, curve=curve)
            verifying_key.verify_digest(
                ske.signature,
                ske.hash(client_random, server_random),
                sigdecode=sigdecode_der,
                allow_truncate=True,
            )
        except Exception as err:
            raise ProtocolError("ServerKeyExchange signature is invalid") from err

    def _ecdhe(self, server_point: bytes) -> tuple[bytes, bytes]:
        if self.group not in _ECDHE_GROUPS:
            raise ProtocolError(f"Server chose unsupported ECDHE group 0x{self.group:04X}")
        curve = _ECDHE_GROUPS[self.group]
        try:
            if self.group == 0x001D and len(server_point) == _BRAINPOOL320_POINT_LEN:
                # The app's patched OpenSSL uses ID 29 for brainpoolP320r1, not x25519.
                return _brainpool320_ecdh(server_point)
            if curve is None:
                private = x25519.X25519PrivateKey.generate()
                peer = x25519.X25519PublicKey.from_public_bytes(server_point)
                ours = private.public_key().public_bytes_raw()
                return private.exchange(peer), ours
            ec_private = ec.generate_private_key(curve)
            ec_peer = ec.EllipticCurvePublicKey.from_encoded_point(curve, server_point)
            ours = ec_private.public_key().public_bytes(
                Encoding.X962, PublicFormat.UncompressedPoint
            )
            return ec_private.exchange(ec.ECDH(), ec_peer), ours
        except (ValueError, MalformedPointError) as err:
            raise ProtocolError(f"Invalid ECDHE public key from server: {err}") from err

    # --------------------------------------------------------- record layer

    def send(self, data: bytes) -> None:
        if not self._established:
            raise ProtocolError("TLS handshake incomplete")
        if data:
            self._send_record(ContentType.application_data, data)

    def recv(self) -> bytes:
        """Return the plaintext of the next application data record."""
        if not self._established:
            raise ProtocolError("TLS handshake incomplete")
        while True:
            content_type, plaintext = self._read_record()
            if content_type == ContentType.application_data:
                return plaintext
            if content_type == ContentType.alert:
                if plaintext[1:2] == b"\x00":
                    raise CannotConnect("Peer closed the TLS session")
                raise ProtocolError(f"TLS alert: {plaintext.hex()}")
            # Ignore post-handshake handshake messages such as HelloRequest.

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.sock.close()
