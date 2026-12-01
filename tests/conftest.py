import pytest

from agentbar.config import load_settings
from agentbar.quota import QuotaMonitor


@pytest.fixture
def settings(tmp_path):
    return load_settings(tmp_path / "state")


@pytest.fixture
def monitor(settings):
    return QuotaMonitor(settings)
