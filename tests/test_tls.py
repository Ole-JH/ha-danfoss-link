"""Wire compatibility tests for the two Danfoss TLS profiles."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from custom_components.danfoss_link.api import tls
from custom_components.danfoss_link.api.errors import ProtocolError


def test_invalid_brainpool_point() -> None:
    client = tls.TLSClient(Mock(), b"", Mock())
    client.group = 29
    with pytest.raises(ProtocolError, match="Invalid ECDHE"):
        client._ecdhe(b"\x04" + bytes(80))
