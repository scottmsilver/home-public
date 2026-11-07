import pytest

from homed.auth import AuthGate


@pytest.fixture(autouse=True)
def isolated_auth_state(tmp_path, monkeypatch):
    """Server tests must never read or write the operator's real auth state."""
    original_init = AuthGate.__init__

    def init(self, web_cfg, state_dir=None):
        original_init(self, web_cfg, state_dir=state_dir if state_dir is not None else tmp_path)

    monkeypatch.setattr(AuthGate, "__init__", init)
