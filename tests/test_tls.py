"""Wire compatibility tests for the two Danfoss TLS profiles."""

from __future__ import annotations

import hashlib
from unittest.mock import Mock

import pytest

from custom_components.danfoss_link.api import tls
from custom_components.danfoss_link.api.client import CONTROL_SERVER_NAME
from custom_components.danfoss_link.api.errors import ProtocolError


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


def test_reject_legacy_record() -> None:
    client = tls.TLSClient(Mock(), b"", Mock(), initial_data=b"\x80\x03abc")
    with pytest.raises(ProtocolError, match="SSLv2"):
        client._read_record()


def test_invalid_brainpool_point() -> None:
    client = tls.TLSClient(Mock(), b"", Mock())
    client.group = 29
    with pytest.raises(ProtocolError, match="Invalid ECDHE"):
        client._ecdhe(b"\x04" + bytes(80))
