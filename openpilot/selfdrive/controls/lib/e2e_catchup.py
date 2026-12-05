"""e2e catch-up gate: 修复 min-accel 仲裁里 e2e 无条件参战压住巡航追赶的问题。

背景（2026-12-05 行车日志离线分析，debug_docs §9.1，commit de3aaf8fb）：
longitudinal_planner 的仲裁是 candidates=[mpc, cruise, e2e] 按 min(aTarget)
取胜，e2e（modelV2.action.desiredAcceleration）无条件参战。低于巡航且无前车
时模型 accel≈0/轻刹会恒压住巡航追赶加速（实锤：vCruise 50 / vEgo 27.8、
src=e2e 100%、aT=-0.57，8s 不提速；SET 后软加速 3-6s 同源）。
"""

# e2e 分档门阈值：
# 模型"未主动刹"判据 / "重刹=模型看见东西"下界
E2E_MILD_BRAKE_MIN = -0.3
E2E_HARD_BRAKE_MIN = -1.2


def e2e_catchup_gate(a_e2e: float, should_stop_e2e: bool, below_cruise: bool,
                     standstill: bool, lead_status: bool, a_cruise: float) -> float:
  """仅在"低于巡航 + 无前车 + 非 standstill + 模型无 shouldStop"窗口干预：

  - 模型未主动刹（> -0.3）：e2e 下限抬到巡航追赶加速度，恢复 stock 的
    min(mpc, cruise) 仲裁行为；
  - 模型轻刹（-1.2 ~ -0.3）：e2e 下限抬到 0，只允许 coast，不允许恒压速度；
  - 模型重刹（<= -1.2）或 shouldStop：模型大概率看见东西（红灯/障碍/急弯），
    不干预；有前车时不干预（跟车由 mpc/e2e 正常仲裁）。
  standstill 不干预：保持 2026-10-05 去 SNG 自动 resume 的决策（静止不自动起步）。
  """
  if not below_cruise or standstill or lead_status or should_stop_e2e:
    return a_e2e
  if a_e2e > E2E_MILD_BRAKE_MIN:
    return max(a_e2e, a_cruise)
  if a_e2e > E2E_HARD_BRAKE_MIN:
    return max(a_e2e, 0.0)
  return a_e2e
