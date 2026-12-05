from pathlib import Path

from openpilot.common.test import OpenpilotTestCase
from openpilot.common.params import Params
from openpilot.system.athena.registration import register, UNREGISTERED_DONGLE_ID, _DONGLE_ALPHABET, is_registered_device
from openpilot.common.hardware.hw import Paths


class TestRegistration(OpenpilotTestCase):

  def setup_method(self):
    # clear params and setup key paths
    self.params = Params()

    persist_dir = Path(Paths.persist_root()) / "comma"
    persist_dir.mkdir(parents=True, exist_ok=True)

    self.dongle_id = persist_dir / "dongle_id"

  def test_valid_cache(self, mocker):
    # if all params are written, return the cached dongle id.
    # should work with a dongle ID on either /persist/ or normal params
    dongle = "DONGLE_ID_123"
    m = mocker.patch("openpilot.system.athena.registration.api_get", create=True)
    for persist, params in [(True, True), (True, False), (False, True)]:
      self.params.put("DongleId", dongle if params else "", block=True)
      with open(self.dongle_id, "w") as f:
        f.write(dongle if persist else "")
      assert register() == dongle
      assert not m.called

  def test_local_dongle_id_generated(self, mocker):
    # no cached dongle id: registration with the comma.ai backend is
    # skipped entirely and a stable locally generated id is stored
    m = mocker.patch("openpilot.system.athena.registration.api_get", create=True)
    dongle = register()
    assert m.call_count == 0
    assert len(dongle) == 16
    assert all(c in _DONGLE_ALPHABET for c in dongle)
    assert dongle != UNREGISTERED_DONGLE_ID
    assert self.params.get("DongleId") == dongle
    # stable across subsequent calls
    assert register() == dongle

  def test_sentinel_value_migrated(self, mocker):
    # a stored sentinel value from older builds is replaced with a
    # freshly generated local id
    m = mocker.patch("openpilot.system.athena.registration.api_get", create=True)
    self.params.put("DongleId", UNREGISTERED_DONGLE_ID, block=True)
    dongle = register()
    assert m.call_count == 0
    assert dongle != UNREGISTERED_DONGLE_ID
    assert len(dongle) == 16
    assert self.params.get("DongleId") == dongle

  def test_never_reported_as_registered(self, mocker):
    # BYD C3L clone: comma.ai registration is skipped by design, so the
    # device is never reported as registered, even with a local dongle id
    register()
    assert not is_registered_device()
