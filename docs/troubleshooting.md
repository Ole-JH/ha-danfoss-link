# Troubleshooting

| Error | Meaning |
|---|---|
| *No CC is waiting for this code* | The code expired or was mistyped (everything but the last five characters identifies the CC). Start pairing on the CC again. |
| *The CC rejected the code* | The last five characters of the code didn't match. Check the code and retry, or get a new one. |
| *Codes starting with 0000...* | That is a local-network pairing code, which is not supported. |
| *Invalid credentials* | Check the app certificate and private key, the 20-byte peer ID, and the 64-hex-digit controller key fingerprint. |
| *CC public key does not match the saved fingerprint* | The controller presented a different key. Check that you are connecting to the intended CC. Use **Reconfigure** with a fresh code from that CC or supply its independently verified fingerprint. |
| *CC offline* | The relay accepted the identity but cannot reach your CC: check its internet connection and the peer ID. |
| *Cannot connect* | The relay could not be reached, or another client (the app) is using this identity. Close the app and retry. Outbound TCP 443 to `77.66.11.90/92` and `5.179.92.180/182` must be allowed. |

For more detail, enable debug logging:

```yaml
logger:
  logs:
    custom_components.danfoss_link: debug
```

Diagnostics (⋮ → Download diagnostics) redact the key, certificate, peer ID and
serial number, along with the controller public key fingerprint.

Existing entries without a fingerprint stay offline until you use **Reconfigure**.
Pairing with a fresh code creates a new Home Assistant app identity on the same CC.
Once the updated entry works, you can remove the old Home Assistant app pairing
from the CC. If the controller's replacement key also changes its peer ID, set it up
as a new integration entry.
