import pytest

pytest_plugins = "pytest_homeassistant_custom_component"


@pytest.fixture(autouse=True)
def _auto_enable(enable_custom_integrations):
    yield


@pytest.fixture
def expected_lingering_timers() -> bool:
    """MQTT-mocken efterlader selv periodiske timere."""
    return True
