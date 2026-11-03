"""Plain display labels, including results saved by older prompt versions."""

import math


def duration_label(seconds):
    if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0:
        return ''
    if seconds < 1:
        return '不到 1 秒'
    total = int(seconds)
    return f'{total // 60} 分钟 {total % 60} 秒' if total >= 60 else f'{total} 秒'


def reply_stats_label(stats):
    if not isinstance(stats, dict):
        return ''
    parts = []
    milliseconds = stats.get('duration_ms')
    if type(milliseconds) in (int, float):
        duration = duration_label(milliseconds / 1000)
        if duration:
            parts.append('耗时 ' + duration)
    points = stats.get('credits_used')
    if stats.get('billing_status') == 'pending':
        parts.append('积分结算中')
    elif (stats.get('billing_status') == 'settled' and type(points) in (int, float)
          and math.isfinite(points) and points >= 0):
        parts.append('消耗 ' + f'{points:.3f}'.rstrip('0').rstrip('.') + ' 积分')
    return ' · '.join(parts)


def role_title(value, *, fallback="目标岗位"):
    text = str(value or "").strip()
    return fallback if text.casefold() in {
        "", "未提供岗位名称", "未提供", "未指定岗位", "未知", "none", "null", "n/a",
    } else text
