#!/usr/bin/env python3
import secrets
from pathlib import Path

from openpilot.common.params import Params
from openpilot.selfdrive.selfdrived.alertmanager import set_offroad_alert
from openpilot.common.hardware.hw import Paths
from openpilot.common.swaglog import cloudlog


UNREGISTERED_DONGLE_ID = "UnregisteredDevice"

# locally generated ids mimic the comma dongle-id shape (16 chars) while
# excluding visually ambiguous characters (I/L/O/0/1)
_DONGLE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


def _generate_local_dongle_id() -> str:
  return "".join(secrets.choice(_DONGLE_ALPHABET) for _ in range(16))


def is_registered_device() -> bool:
  # BYD C3L clone: registration with the comma.ai backend is skipped by
  # design and any stored DongleId (including a locally generated one) is
  # not a comma.ai registration — always report unregistered so comma API
  # consumers (prime_state, trips, firehose) keep short-circuiting.
  return False


def register(show_spinner=False) -> str | None:
  """
  BYD C3L clone: registration with the comma.ai backend is skipped
  entirely — there is no usable IMEI and pilotauth is unreachable,
  so the original flow would block startup forever. A cached dongle
  id (params or /persist) is still honored; otherwise a stable local
  id (16 chars, comma dongle-id shape) is generated once so the UI
  and loggerd route names get a proper device identifier instead of
  the "UnregisteredDevice" sentinel. A stored sentinel value from
  older builds is migrated to a fresh local id.

  is_registered_device() always returns False: manager skips athenad
  and the uploader, and comma API consumers keep short-circuiting.
  """
  params = Params()

  dongle_id: str | None = params.get("DongleId")
  if dongle_id is None and Path(Paths.persist_root()+"/comma/dongle_id").is_file():
    # not all devices will have this; added early in comma 3X production (2/28/24)
    with open(Paths.persist_root()+"/comma/dongle_id") as f:
      dongle_id = f.read().strip()

  if dongle_id in (None, "", UNREGISTERED_DONGLE_ID):
    dongle_id = _generate_local_dongle_id()
    cloudlog.warning("skipping device registration with comma.ai backend, using locally generated dongle id")

  if dongle_id:
    params.put("DongleId", dongle_id, block=True)
    # BYD C3L clone: registration is skipped by design, so never surface the
    # unregistered-hardware alert (also clears any stale one).
    set_offroad_alert("Offroad_UnregisteredHardware", False)
  return dongle_id


if __name__ == "__main__":
  print(register())
