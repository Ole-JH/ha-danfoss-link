# Development

## Dev container

The repository has a [dev container](https://containers.dev) (`.devcontainer/`), the
usual setup for Home Assistant custom integrations. Open the folder in VS Code and choose
**Reopen in Container** (needs Docker). On first start it runs `scripts/setup`, which
installs Home Assistant, its test package and the linters into `.venv`.

- `scripts/test` runs the linters and the test suite, like CI does.
- `scripts/develop` starts Home Assistant on <http://localhost:8123> with this
  integration loaded straight from the checkout. Its config lives in `config/`
  (only `config/configuration.yaml` is committed).

To try an upcoming Home Assistant release, install its beta and run the tests again:

```bash
HA_VERSION=beta scripts/setup     # or min, latest, or an exact version like 2026.12.0b0
scripts/test
```

Every test fails if Home Assistant logs that the integration uses a deprecated API
(`tests/conftest.py`). Home Assistant logs these, rather than raising Python warnings,
about a year before the API stops working, so running the newest beta finds them early.

## Without the dev container

```bash
scripts/setup                 # makes .venv with the newest Home Assistant release
source .venv/bin/activate
scripts/test
```

`HA_VERSION` picks another release: `min` (the oldest `hacs.json` allows), `latest`
(the default), `beta`, or an exact version. `scripts/setup` picks the matching Python
and test package: Home Assistant 2026.11 and newer publish their own,
`pytest-homeassistant`; older releases use `pytest-homeassistant-custom-component`.
The tests work with both: helpers are imported through `tests/common.py`.

CI runs the suite on `min`, `latest` and `beta`, on every push and on Monday and
Thursday mornings, so a new Home Assistant release or beta is tested within a day of
coming out.

The tests run the real client against `tests/fake_mdg.py`, a local fake of the relay
and CC (including the CC's side of pairing) that uses OpenSSL on the server side.

The icon is original artwork, not the Danfoss logo. `scripts/generate_icons.py`
renders it into `custom_components/danfoss_link/brand/` (shown by Home Assistant 2026.3
and newer) and `docs/images/` (README header and GitHub social preview).
