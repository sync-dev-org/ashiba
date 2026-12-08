"""The errors module carries failures that callers can show to the user."""

import pytest

from ashiba.errors import AshibaError, SettingsError


@pytest.mark.req("SP-ASHIBA-012")
def test_failure_preserves_the_operation_and_next_action():
    """A failed operation carries its cause and the user's next action."""
    error = AshibaError(
        "restore binaries", "archive is missing", "download the binary archive"
    )
    assert error.operation == "restore binaries"
    assert error.reason == "archive is missing"
    assert error.next_action == "download the binary archive"
    assert "restore binaries" in str(error)
    assert "archive is missing" in str(error)
    assert "download the binary archive" in str(error)


@pytest.mark.req("SP-ASHIBA-014")
def test_invalid_settings_can_be_caught_as_a_user_facing_failure():
    """Settings failures retain the setting diagnosis and correction."""
    error = SettingsError("read settings", "consumer is missing", "set consumer")
    assert isinstance(error, AshibaError)
    assert error.reason == "consumer is missing"
    assert "set consumer" in str(error)
