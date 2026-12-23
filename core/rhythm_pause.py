"""对话节奏 / 爱好节奏的倒计时互斥暂停规则（纯计算，便于测试）。

规则：两条节奏的下一次触发时间相差小于 10 分钟，且另一条更晚时，
先触发的那条开始执行后，把另一条（后触发）的倒计时暂停；执行结束后恢复
（暂停期间经过的时间不计入倒计时）。
"""

from __future__ import annotations

from datetime import datetime

RHYTHM_PAUSE_GAP_SECONDS = 600


def pause_remaining_seconds(
    fired_when: datetime | None,
    other_when: datetime | None,
    now: datetime | None,
) -> int | None:
    """判断是否应暂停另一条节奏，返回暂停时剩余秒数；不该暂停返回 None。

    * fired_when: 先触发那条节奏的原定触发时间
    * other_when: 另一条（可能更晚）节奏的原定触发时间
    * now: 当前时间（执行开始时间）
    """
    if fired_when is None or other_when is None or now is None:
        return None
    gap = (other_when - fired_when).total_seconds()
    if gap <= 0 or gap >= RHYTHM_PAUSE_GAP_SECONDS:
        return None
    remaining = int((other_when - now).total_seconds())
    if remaining <= 0:
        return None
    return remaining
