"""A small TLS 1.2 client (ECDHE-ECDSA with AES-GCM) for the Danfoss MDG network.

Why not `ssl`? The MDG servers, the CC and the app identity all use
brainpoolP320r1 certificates with explicit curve parameters, which OpenSSL
refuses, and the CC only accepts a ClientHello shaped like the one sent by
the app's bundled LibreSSL. Key exchange and bulk encryption use standard
primitives from `cryptography`; brainpool signatures use `ecdsa`.

The handshake logic is derived from the MIT-licensed client in
https://github.com/dfhdsrfjgdf/ha-danfoss-link (see NOTICE).

Limitation: like that client, this does not validate the peer certificate
chain. The ServerKeyExchange signature is checked against the presented
certificate, which protects against a broken handshake but not against an
active man-in-the-middle presenting its own certificate.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import os
import socket
import struct

from asn1crypto import x509 as asn1_x509
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric import ec, x25519
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from ecdsa import ECDH, BRAINPOOLP320r1, MalformedPointError, SigningKey, VerifyingKey
from ecdsa.util import sigdecode_der, sigencode_der
from tlslite import extensions as ext, messages as msg
from tlslite.constants import (
    CipherSuite,
    ContentType,
    ExtensionType,
    HandshakeType,
    SignatureAlgorithm,
)
from tlslite.defragmenter import Defragmenter
from tlslite.errors import BaseTLSException, TLSAbruptCloseError, TLSBadRecordMAC
from tlslite.handshakehashes import HandshakeHashes
from tlslite.mathtls import calc_key
from tlslite.messagesocket import MessageSocket
from tlslite.utils.codec import Parser

from .credentials import _curve_from_params
from .errors import CannotConnect, ProtocolError

CT_CHANGE_CIPHER_SPEC = 20
CT_ALERT = 21
CT_HANDSHAKE = 22
CT_APPLICATION_DATA = 23

HS_CLIENT_HELLO = 1
HS_SERVER_HELLO = 2
HS_CERTIFICATE = 11
HS_SERVER_KEY_EXCHANGE = 12
HS_CERTIFICATE_REQUEST = 13
HS_SERVER_HELLO_DONE = 14
HS_CERTIFICATE_VERIFY = 15
HS_CLIENT_KEY_EXCHANGE = 16
HS_FINISHED = 20

TLS_ECDHE_ECDSA_AES128_GCM_SHA256 = 0xC02B
# Some tlslite parsers assert field constraints or look up identifiers in tables.
_DECODE_ERRORS = (SyntaxError, BaseTLSException, AssertionError, ValueError, LookupError)
_TLS12 = (3, 3)
TLS_ECDHE_ECDSA_AES256_GCM_SHA384 = CipherSuite.TLS_ECDHE_ECDSA_WITH_AES_256_GCM_SHA384
_KEY_LENGTHS = {
    TLS_ECDHE_ECDSA_AES256_GCM_SHA384: 32,
    CipherSuite.TLS_ECDHE_ECDSA_WITH_AES_128_GCM_SHA256: 16,
}
_CIPHERS = {
    TLS_ECDHE_ECDSA_AES128_GCM_SHA256: (16, "sha256"),
    TLS_ECDHE_ECDSA_AES256_GCM_SHA384: (32, "sha384"),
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


_SIG_HASHES = {2: "sha1", 3: "sha224", 4: "sha256", 5: "sha384", 6: "sha512"}

EXT_SERVER_NAME = 0x0000
EXT_SUPPORTED_GROUPS = 0x000A
EXT_EC_POINT_FORMATS = 0x000B
EXT_SIGNATURE_ALGORITHMS = 0x000D
EXT_HEARTBEAT = 0x000F
EXT_PADDING = 0x0015
EXT_EXTENDED_MASTER_SECRET = 0x0017
EXT_SIGNATURE_ALGORITHMS_CERT = 0x0032
EXT_RENEGOTIATION_INFO = 0xFF01

# The exact ClientHello offer of the Danfoss Link app (LibreSSL). The CC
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


def _u8(v: int) -> bytes:
    return bytes([v])


def _u16(v: int) -> bytes:
    return struct.pack(">H", v)


def _u24(v: int) -> bytes:
    return struct.pack(">I", v)[1:]


def _vec8(b: bytes) -> bytes:
    return _u8(len(b)) + b


def _vec16(b: bytes) -> bytes:
    return _u16(len(b)) + b


def _vec24(b: bytes) -> bytes:
    return _u24(len(b)) + b


def _handshake_msg(msg_type: int, body: bytes) -> bytes:
    return _u8(msg_type) + _vec24(body)


def prf(secret: bytes, label: bytes, seed: bytes, length: int, hash_name: str) -> bytes:
    """TLS 1.2 PRF (RFC 5246 section 5)."""
    digest = getattr(hashlib, hash_name)
    seed = label + seed
    out = b""
    a = seed
    while len(out) < length:
        a = hmac.new(secret, a, digest).digest()
        out += hmac.new(secret, a + seed, digest).digest()
    return out[:length]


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
    ) -> None:
        self.sock = sock
        self._cert_der = cert_der
        self._signing_key = signing_key
        self._profile = profile
        self._server_name = server_name
        self._transport = _Transport(sock, initial_data)
        self._messages = Defragmenter()
        self._messages.add_dynamic_size(ContentType.handshake, 1, 3)
        self._rbuf = initial_data  # bytes already read off the socket by the caller
        self._hs_buf = b""
        self._transcript = HandshakeHashes()
        self._hash_name = "sha256"
        self._client_key = self._server_key = b""
        self._client_iv = self._server_iv = b""
        self._client_seq = self._server_seq = 0
        self._records = _Records(self._transport, self._messages)
        self._records.version = _TLS12
        # The legacy handshake still passes sealed records including nonce and tag.
        self._records.recordSize = self._records.recv_record_limit = 16384 + 24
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
        if isinstance(version, int):
            version = divmod(version, 256)
        self._records.version = version
        self._records.sendMessageBlocking(msg.Message(content_type, bytearray(fragment)))
        self._records.version = _TLS12

    def has_buffered_data(self) -> bool:
        """True if bytes are already read from the socket but not yet returned."""
        return bool(self._transport.buffer)

    # ------------------------------------------------------------ handshake

    def _read_legacy_handshake(self) -> tuple[int, bytes]:
        buf, self._hs_buf = self._hs_buf, b""
        while len(buf) < 4 or len(buf) < 4 + int.from_bytes(buf[1:4], "big"):
            content_type, fragment = self._read_record()
            if content_type == CT_ALERT:
                raise ProtocolError(f"TLS alert during handshake: {fragment.hex()}")
            if content_type != CT_HANDSHAKE:
                raise ProtocolError(f"Expected handshake record, got type {content_type}")
            buf += fragment
        length = int.from_bytes(buf[1:4], "big")
        message = buf[: 4 + length]
        # A peer may pack several handshake messages into one record.
        self._hs_buf = buf[4 + length :]
        self._transcript += message
        return message[0], message[4:]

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
        self._transcript = b""
        client_random = os.urandom(32)
        hello = self._client_hello(client_random)
        self._transcript += hello
        self._send_record(CT_HANDSHAKE, hello, 0x0301 if self._profile == PROFILE_APP else 0x0303)

        server_random = b""
        ske = None
        cert_requested = False
        ems = False
        while True:
            msg_type, body = self._read_legacy_handshake()
            if msg_type == HS_SERVER_HELLO:
                server_random, ems = self._parse_server_hello(body)
            elif msg_type == HS_CERTIFICATE:
                self._parse_certificates(body)
            elif msg_type == HS_SERVER_KEY_EXCHANGE:
                ske = body
            elif msg_type == HS_CERTIFICATE_REQUEST:
                cert_requested = True
            elif msg_type == HS_SERVER_HELLO_DONE:
                break
        if not server_random or ske is None or not self.server_certs:
            raise ProtocolError("Incomplete TLS server handshake")

        server_point = self._verify_legacy_server_key_exchange(client_random, server_random, ske)
        premaster, our_point = self._ecdhe(server_point)

        flight = b""
        if cert_requested:
            flight += _handshake_msg(HS_CERTIFICATE, _vec24(_vec24(self._cert_der)))
        flight += _handshake_msg(HS_CLIENT_KEY_EXCHANGE, _vec8(our_point))

        if ems:
            session_hash = getattr(hashlib, self._hash_name)(self._transcript + flight).digest()
            master = prf(premaster, b"extended master secret", session_hash, 48, self._hash_name)
        else:
            master = prf(
                premaster, b"master secret", client_random + server_random, 48, self._hash_name
            )
        key_len, _ = _CIPHERS[self.cipher]  # type: ignore[index]
        block = prf(
            master, b"key expansion", server_random + client_random,
            2 * (key_len + 4), self._hash_name,
        )  # fmt: skip
        self._client_key = block[:key_len]
        self._server_key = block[key_len : 2 * key_len]
        self._client_iv = block[2 * key_len : 2 * key_len + 4]
        self._server_iv = block[2 * key_len + 4 : 2 * key_len + 8]

        if cert_requested:
            digest = hashlib.sha256(self._transcript + flight).digest()
            signature = self._signing_key.sign_digest(digest, sigencode=sigencode_der)
            flight += _handshake_msg(HS_CERTIFICATE_VERIFY, _u16(0x0403) + _vec16(signature))

        self._transcript += flight
        self._send_record(CT_HANDSHAKE, flight)
        self._send_record(CT_CHANGE_CIPHER_SPEC, b"\x01")
        verify = prf(master, b"client finished", self._transcript_hash(), 12, self._hash_name)
        finished = _handshake_msg(HS_FINISHED, verify)
        self._send_encrypted(CT_HANDSHAKE, finished)
        self._transcript += finished

        while True:
            content_type, fragment = self._read_record()
            if content_type == CT_CHANGE_CIPHER_SPEC:
                break
            if content_type == CT_ALERT:
                raise ProtocolError(f"TLS alert before ChangeCipherSpec: {fragment.hex()}")
        expected = prf(master, b"server finished", self._transcript_hash(), 12, self._hash_name)
        content_type, plaintext = self._read_encrypted()
        if (
            content_type != CT_HANDSHAKE
            or plaintext[:1] != bytes([HS_FINISHED])
            or not hmac.compare_digest(plaintext[4:16], expected)
        ):
            raise ProtocolError("TLS server Finished did not verify")

    def _transcript_hash(self) -> bytes:
        return getattr(hashlib, self._hash_name)(self._transcript).digest()

    def _parse_server_hello(self, body: bytes) -> tuple[bytes, bool]:
        if body[:2] != b"\x03\x03":
            raise ProtocolError(f"Server chose TLS version {body[:2].hex()}")
        server_random = body[2:34]
        pos = 35 + body[34]
        self.cipher = struct.unpack_from(">H", body, pos)[0]
        if self.cipher not in _CIPHERS:
            raise ProtocolError(f"Server chose unsupported cipher 0x{self.cipher:04X}")
        self._hash_name = _CIPHERS[self.cipher][1]
        pos += 3
        ems = False
        if pos + 2 <= len(body):
            end = pos + 2 + struct.unpack_from(">H", body, pos)[0]
            pos += 2
            while pos + 4 <= end:
                ext_type, ext_len = struct.unpack_from(">HH", body, pos)
                if ext_type == EXT_EXTENDED_MASTER_SECRET:
                    ems = True
                pos += 4 + ext_len
        return server_random, ems

    def _parse_certificates(self, body: bytes) -> None:
        total = int.from_bytes(body[:3], "big")
        pos = 3
        while pos < 3 + total:
            length = int.from_bytes(body[pos : pos + 3], "big")
            pos += 3
            self.server_certs.append(body[pos : pos + length])
            pos += length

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

    def _verify_legacy_server_key_exchange(
        self, client_random: bytes, server_random: bytes, ske: bytes
    ) -> bytes:
        """Check the ServerKeyExchange signature and return the server's ECDHE point."""
        if ske[0] != 3:
            raise ProtocolError("ServerKeyExchange does not use a named curve")
        self.group = struct.unpack_from(">H", ske, 1)[0]
        point_len = ske[3]
        params = ske[: 4 + point_len]
        server_point = ske[4 : 4 + point_len]
        sig_alg, sig_len = struct.unpack_from(">HH", ske, 4 + point_len)
        signature = ske[8 + point_len : 8 + point_len + sig_len]
        if sig_alg & 0xFF != 3 or (sig_alg >> 8) not in _SIG_HASHES:
            raise ProtocolError(f"Unsupported ServerKeyExchange signature 0x{sig_alg:04X}")

        try:
            key_info = asn1_x509.Certificate.load(self.server_certs[0]).public_key
            curve = _curve_from_params(key_info["algorithm"]["parameters"])
            verifying_key = VerifyingKey.from_string(key_info["public_key"].native, curve=curve)
        except Exception as err:
            raise ProtocolError(f"Cannot use the server certificate key: {err}") from err
        digest = getattr(hashlib, _SIG_HASHES[sig_alg >> 8])(
            client_random + server_random + params
        ).digest()
        try:
            verifying_key.verify_digest(
                signature, digest, sigdecode=sigdecode_der, allow_truncate=True
            )
        except Exception as err:
            raise ProtocolError("ServerKeyExchange signature is invalid") from err
        return server_point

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

    def _send_encrypted(self, content_type: int, plaintext: bytes) -> None:
        explicit = self._client_seq.to_bytes(8, "big")
        aad = explicit + _u8(content_type) + _u16(0x0303) + _u16(len(plaintext))
        ciphertext = AESGCM(self._client_key).encrypt(self._client_iv + explicit, plaintext, aad)
        self._client_seq += 1
        self._send_record(content_type, explicit + ciphertext)

    def _read_encrypted(self) -> tuple[int, bytes]:
        content_type, fragment = self._read_record()
        if len(fragment) < 24:
            raise ProtocolError("Encrypted TLS record too short")
        explicit, body = fragment[:8], fragment[8:]
        aad = (
            self._server_seq.to_bytes(8, "big")
            + _u8(content_type)
            + _u16(0x0303)
            + _u16(len(body) - 16)
        )
        try:
            plaintext = AESGCM(self._server_key).decrypt(self._server_iv + explicit, body, aad)
        except Exception as err:
            raise ProtocolError("TLS record failed authentication") from err
        self._server_seq += 1
        return content_type, plaintext

    def send(self, data: bytes) -> None:
        for i in range(0, len(data), 16384):
            self._send_encrypted(CT_APPLICATION_DATA, data[i : i + 16384])

    def recv(self) -> bytes:
        """Return the plaintext of the next application data record."""
        while True:
            content_type, plaintext = self._read_encrypted()
            if content_type == CT_APPLICATION_DATA:
                return plaintext
            if content_type == CT_ALERT:
                if plaintext[1:2] == b"\x00":
                    raise CannotConnect("Peer closed the TLS session")
                raise ProtocolError(f"TLS alert: {plaintext.hex()}")
            # Ignore post-handshake handshake messages such as HelloRequest.

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.sock.close()
