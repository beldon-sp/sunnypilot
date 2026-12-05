import unittest

from openpilot.selfdrive.controls.lib.e2e_catchup import e2e_catchup_gate, E2E_MILD_BRAKE_MIN, E2E_HARD_BRAKE_MIN

# 2026-12-05 行车日志实锤场景（docs §9.1）
CASE_E2E_SUPPRESS = -0.57   # route 19/3: gap+22kph 8s 不提速
CASE_E2E_HALLUCINATED_BRAKE = -1.2  # route 19/4: e2e -1.2 软刹


class TestE2eCatchupGate(unittest.TestCase):
  def test_below_cruise_no_lead_mild(self):
    """低于巡航+无前车+模型未主动刹 → 下限抬到巡航追赶加速度"""
    self.assertEqual(e2e_catchup_gate(0.0, False, True, False, False, 1.0), 1.0)
    self.assertEqual(e2e_catchup_gate(-0.2, False, True, False, False, 0.8), 0.8)
    self.assertEqual(e2e_catchup_gate(0.5, False, True, False, False, 1.0), 1.0)  # 抬到巡航追赶加速度（e2e 退出竞争）

  def test_below_cruise_no_lead_mild_brake_coast(self):
    """模型轻刹（-1.2~-0.3）→ 下限抬到 0，coast 不压速度"""
    self.assertEqual(e2e_catchup_gate(CASE_E2E_SUPPRESS, False, True, False, False, 1.0), 0.0)
    self.assertEqual(e2e_catchup_gate(-1.0, False, True, False, False, 1.0), 0.0)

  def test_hard_brake_untouched(self):
    """模型重刹（<=-1.2）→ 不干预（红灯/障碍/急弯）"""
    self.assertEqual(e2e_catchup_gate(-1.5, False, True, False, False, 1.0), -1.5)
    self.assertEqual(e2e_catchup_gate(E2E_HARD_BRAKE_MIN, False, True, False, False, 1.0), E2E_HARD_BRAKE_MIN)

  def test_mild_brake_boundary(self):
    """-0.3 恰好属于轻刹档（> -0.3 才进追赶档）"""
    self.assertEqual(e2e_catchup_gate(E2E_MILD_BRAKE_MIN, False, True, False, False, 1.0), 0.0)
    self.assertEqual(e2e_catchup_gate(E2E_MILD_BRAKE_MIN + 1e-4, False, True, False, False, 1.0), 1.0)

  def test_no干预_conditions(self):
    """有前车 / shouldStop / standstill / 未低于巡航 → 原样返回"""
    a = CASE_E2E_SUPPRESS
    self.assertEqual(e2e_catchup_gate(a, False, True, False, True, 1.0), a)   # lead
    self.assertEqual(e2e_catchup_gate(a, True, True, False, False, 1.0), a)   # shouldStop
    self.assertEqual(e2e_catchup_gate(a, False, True, True, False, 1.0), a)   # standstill（不自动起步）
    self.assertEqual(e2e_catchup_gate(a, False, False, False, False, 1.0), a)  # 未低于巡航

  def test_sccm_curve_slow_honored(self):
    """a_cruise 为负（SCC-M 弯道预减速）：门只抬 e2e 下限不压上限，
    减速由 cruise candidate 在 min 仲裁里自行取胜"""
    self.assertEqual(e2e_catchup_gate(-0.1, False, True, False, False, -0.8), -0.1)  # max(-0.1,-0.8)
    self.assertEqual(e2e_catchup_gate(0.2, False, True, False, False, -0.8), 0.2)    # 门不压上限；min(cruise=-0.8,...) 会取刹车值

  def test_symmetric_noop_at_cruise(self):
    """已到巡航速度附近（未低于巡航-1）→ 无干预"""
    self.assertEqual(e2e_catchup_gate(0.0, False, False, False, False, 0.3), 0.0)


if __name__ == "__main__":
  unittest.main()
