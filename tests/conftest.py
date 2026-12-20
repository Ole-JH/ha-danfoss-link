"""Shared test fixtures."""

import logging

import pytest


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Let Home Assistant load custom_components/danfoss_link."""
    yield


@pytest.fixture(autouse=True)
def fail_on_ha_deprecations(caplog: pytest.LogCaptureFixture):
    """Fail any test in which Home Assistant reports that we use a deprecated API.

    Home Assistant logs these (they are not Python warnings) a year before the
    API stops working, e.g. "Detected that custom integration 'danfoss_link'
    ... which is deprecated ... This will stop working in Home Assistant
    2027.12.0". Failing on them lets CI against the newest Home Assistant
    release and beta catch them before users do.
    """
    yield
    reports = {
        record.getMessage()
        for when in ("setup", "call")
        for record in caplog.get_records(when)
        if record.levelno >= logging.WARNING
        and "danfoss_link" in record.getMessage()
        and (
            "deprecated" in record.getMessage().lower()
            or "will stop working" in record.getMessage()
        )
    }
    if reports:
        pytest.fail("Home Assistant reports deprecated API use:\n" + "\n".join(sorted(reports)))
