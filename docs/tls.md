# TLS compatibility and maintenance

The [Danfoss TLS client](../custom_components/danfoss_link/api/tls.py) handles
two TLS 1.2 profiles. Control connects to the MDG relay, including during remote
pairing. The app profile starts after the router hands the socket to the CC.

The client checks the ServerKeyExchange signature with the key supplied by
the peer. On controller connections after pairing, it verifies that key
against the saved SHA-256 fingerprint before sending its client flight.
Initial pairing authenticates the controller key with PACE. The relay's
certificate chain is unverified.

## Why the standard TLS backend cannot take over

* **Control.** All four configured relay endpoints presented the same MDG
  Control v2 certificate with explicit brainpoolP320r1 parameters. They
  negotiated P-256 for ephemeral key exchange. These are separate curves.
  With the dedicated app CA, allowing the explicit parameters in a local
  replay got past certificate verification, then OpenSSL rejected the signing
  curve. Changing the list of ECDHE groups does not fix that check.
* **Routed CC.** The app's patched OpenSSL assigns group 29 to brainpoolP320r1.
  Standard TLS assigns it to X25519. The integration also preserves a specific
  ClientHello byte layout. See the [app analysis](connection-spec.md#11-critical-non-standard-curve-id-29--brainpoolp320r1).
* **Backend boundary.** Python's ssl and pyOpenSSL have no supported API to
  resume record protection from a separately negotiated TLS 1.2 handshake.
  A local OpenSSL provider experiment on 3.5 and 4.1 mapped group 29 but
  still failed the [TLS signing curve check](https://github.com/openssl/openssl/blob/openssl-3.5/ssl/t1_lib.c#L2596-L2601).
  Loading a separate system libcrypto via ctypes depends on the host's
  library and ABI. Botan would require a new native dependency.

## What tlslite-ng handles

The integration pins [tlslite-ng](https://github.com/tlsfuzzer/tlslite-ng)
in its manifest and imports it as `tlslite`. We use its protocol components
directly. Its complete connection backend interprets group 29 as X25519.
Its [security policy](https://github.com/tlsfuzzer/tlslite-ng/blob/master/SECURITY.md)
also warns about its pure Python ciphers and the need for external certificate
verification. The local `_Records` subclass overrides the private
`_getCipherSettings` factory to use cryptography AESGCM. Check this hook on
every tlslite-ng upgrade. The second private hook, `_decryptSSL2`, rejects legacy records. An empty implementation list disables fallback
to tlslite-ng's own ciphers.

| Methods | Delegated work | Integration responsibility |
| --- | --- | --- |
| `__init__`, `_Transport`, `has_buffered_data`, `close` | Python sockets | Preserve router read-ahead and signal buffered data to the control poller. |
| `_read_record`, `_send_record` | MessageSocket frames, fragments and protects records, including sequence numbers, nonces and associated data. | Select the initial record version and translate errors. |
| `_read_handshake` | Defragmenter reassembles messages. HandshakeHashes updates the transcript. | Route alerts and feed each complete handshake message once. |
| `_client_hello` | ClientHello and extension classes serialize both profiles. | Preserve cipher and extension ordering, control SNI, CC point formats and padding. |
| `_server_flight` | ServerHello, ServerKeyExchange, CertificateRequest and ServerHelloDone parse the server messages. Parser reads the length-prefixed certificate list. | Enforce the expected order, version, compression and cipher policy. Keep peer DER opaque until the signing key can be matched against known curves. |
| `_verify_server_key_exchange` | tlslite-ng hashes the signed parameters, asn1crypto extracts the public key and ecdsa verifies the signature. | Restrict the signing curve to known parameters. Signature verification alone does not establish peer identity. |
| `_ecdhe`, `_brainpool320_ecdh` | cryptography handles NIST curves and X25519. ecdsa.ECDH handles Brainpool. | Route the 81-byte group 29 point to Brainpool. |
| `handshake`, `_finished` | tlslite-ng serializes the client flight, maintains transcript digests and derives the master secret, key block and Finished values with calc_key. | Verify the controller key pin when required, select the [extended master secret](https://www.rfc-editor.org/rfc/rfc7627#section-4) when negotiated, sign with ecdsa, activate each direction at ChangeCipherSpec and check the complete server Finished with hmac.compare_digest. |
| `send`, `recv` | Python sockets and the record methods above | Distinguish data, alerts and close notifications. |

## Validation

Run `scripts/test`. The fake relay exercises both profiles with Python ssl and
P-256 certificates. The group 29 test in `tests/test_pairing.py` independently
checks the Brainpool shared secret. `tests/test_tls.py` covers the original
ClientHello fingerprints, Finished values from OpenSSL, fragmented input,
explicit Brainpool signatures, malformed vectors and authenticated records.
These fixtures cannot establish whether a physical controller accepts a
changed ClientHello.
