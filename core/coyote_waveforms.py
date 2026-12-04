"""
DG-Lab 郊狼（Coyote）自定义波形生成引擎 (Custom Waveform Generator)

为伴侣 AI 与 Live2D 桌面端提供细致入微的参数化与情绪化物理脉冲时间轴合成。
每一步规范：{"strength": 强度(0~100), "durationMs": 时长毫秒(50~5000), "fade": "linear" | "instant"}
在 Live2D 端 (erdi_pet) 中由 synthesizeCustomWaveFrames 执行 25ms 精度插值，并生成真实 DG-Lab 脉冲硬件帧。
"""
from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional, Tuple

_COYOTE_TAG_RE = re.compile(
    r'[\[【]coyote\s*[:：]\s*(?:wave\s*[:：]\s*)?([a-zA-Z0-9_\u4e00-\u9fa5]+)[\]】]',
    re.IGNORECASE,
)


def generate_preset_wave(preset: str, max_strength: int = 30) -> List[Dict[str, Any]]:
    """根据预设名称生成高精度关键帧时间轴 (customWave)"""
    preset = (preset or "").strip().lower()
    max_s = max(5, min(100, int(max_strength or 30)))

    # 1. 心跳漏拍 (Heartbeat) - 咚--咚咚--微麻
    if preset in ("heartbeat", "心跳", "心动", "心跳漏拍"):
        return [
            {"strength": max(2, int(max_s * 0.2)), "durationMs": 400, "fade": "linear"},
            {"strength": max_s, "durationMs": 140, "fade": "instant"},
            {"strength": max(2, int(max_s * 0.35)), "durationMs": 120, "fade": "linear"},
            {"strength": max_s, "durationMs": 180, "fade": "instant"},
            {"strength": max(2, int(max_s * 0.15)), "durationMs": 700, "fade": "linear"},
            {"strength": 0, "durationMs": 200, "fade": "instant"},
        ]

    # 2. 挑逗试探 (Tease) - 由浅入深，轻咬一下又抽离，层层递进
    if preset in ("tease", "挑逗", "试探", "调戏", "撩拨"):
        return [
            {"strength": max(2, int(max_s * 0.25)), "durationMs": 350, "fade": "linear"},
            {"strength": 0, "durationMs": 200, "fade": "instant"},
            {"strength": max(4, int(max_s * 0.55)), "durationMs": 450, "fade": "linear"},
            {"strength": 0, "durationMs": 250, "fade": "instant"},
            {"strength": max_s, "durationMs": 650, "fade": "linear"},
            {"strength": max(2, int(max_s * 0.2)), "durationMs": 500, "fade": "linear"},
            {"strength": 0, "durationMs": 200, "fade": "instant"},
        ]

    # 3. 惩罚爆发 (Punish Burst) - 突发刺痛强脉冲三连击，紧接长紧绷
    if preset in ("punish", "punish_burst", "惩罚", "电击", "受罚", "警告", "惩罚三连"):
        return [
            {"strength": max_s, "durationMs": 200, "fade": "instant"},
            {"strength": 0, "durationMs": 150, "fade": "instant"},
            {"strength": max_s, "durationMs": 250, "fade": "instant"},
            {"strength": 0, "durationMs": 150, "fade": "instant"},
            {"strength": max_s, "durationMs": 400, "fade": "linear"},
            {"strength": max(5, int(max_s * 0.4)), "durationMs": 500, "fade": "linear"},
            {"strength": 0, "durationMs": 200, "fade": "instant"},
        ]

    # 4. 潮汐起伏 (Tide) - 宛若海浪般起伏涌动，一浪高过一浪
    if preset in ("tide", "潮汐", "浪涌", "海浪"):
        return [
            {"strength": max(2, int(max_s * 0.2)), "durationMs": 350, "fade": "linear"},
            {"strength": max(4, int(max_s * 0.5)), "durationMs": 500, "fade": "linear"},
            {"strength": max(2, int(max_s * 0.25)), "durationMs": 400, "fade": "linear"},
            {"strength": max(6, int(max_s * 0.8)), "durationMs": 650, "fade": "linear"},
            {"strength": max(2, int(max_s * 0.3)), "durationMs": 450, "fade": "linear"},
            {"strength": max_s, "durationMs": 900, "fade": "linear"},
            {"strength": 0, "durationMs": 600, "fade": "linear"},
        ]

    # 5. 微颤酥麻 (Tremble) - 密集高频微小电流，令人起鸡皮疙瘩
    if preset in ("tremble", "酥麻", "颤抖", "微颤", "发麻"):
        steps = []
        for _ in range(5):
            steps.append({"strength": max_s, "durationMs": 100, "fade": "instant"})
            steps.append({"strength": max(1, int(max_s * 0.3)), "durationMs": 100, "fade": "instant"})
        steps.append({"strength": 0, "durationMs": 300, "fade": "linear"})
        return steps

    # 6. 冲刺巅峰 (Climax Surge) - 从微弱一路平滑攀升至顶点，最高峰骤停放空
    if preset in ("climax", "surge", "climax_surge", "冲刺", "巅峰", "高潮"):
        return [
            {"strength": max(2, int(max_s * 0.2)), "durationMs": 700, "fade": "linear"},
            {"strength": max(4, int(max_s * 0.45)), "durationMs": 700, "fade": "linear"},
            {"strength": max(8, int(max_s * 0.75)), "durationMs": 600, "fade": "linear"},
            {"strength": max_s, "durationMs": 600, "fade": "linear"},
            {"strength": 0, "durationMs": 100, "fade": "instant"},
        ]

    # 7. 阶梯递增 (Staircase) - 步进式加码，压迫感逐渐累积
    if preset in ("staircase", "阶梯", "步进"):
        return [
            {"strength": max(2, int(max_s * 0.25)), "durationMs": 500, "fade": "linear"},
            {"strength": max(4, int(max_s * 0.5)), "durationMs": 500, "fade": "linear"},
            {"strength": max(6, int(max_s * 0.75)), "durationMs": 500, "fade": "linear"},
            {"strength": max_s, "durationMs": 600, "fade": "linear"},
            {"strength": 0, "durationMs": 200, "fade": "instant"},
        ]

    # 默认回退为温柔呼吸波
    return [
        {"strength": max(2, int(max_s * 0.2)), "durationMs": 400, "fade": "linear"},
        {"strength": max_s, "durationMs": 700, "fade": "linear"},
        {"strength": max(2, int(max_s * 0.15)), "durationMs": 500, "fade": "linear"},
        {"strength": 0, "durationMs": 200, "fade": "instant"},
    ]


def synthesize_math_wave(
    wave_type: str = "sine",
    cycles: int = 2,
    min_str: int = 5,
    max_str: int = 35,
    cycle_ms: int = 800,
) -> List[Dict[str, Any]]:
    """通过数学三角函数生成超平滑波形关键帧序列"""
    steps = []
    points_per_cycle = 4  # 每个周期采样 4 个关键点 (插值器会自动做 25ms 平滑)
    total_points = max(2, min(16, cycles * points_per_cycle))
    step_duration = max(50, cycle_ms // points_per_cycle)

    for i in range(total_points):
        phase = (i / points_per_cycle) * 2 * math.pi
        if wave_type == "sine":
            val = (math.sin(phase - math.pi / 2) + 1.0) / 2.0
        elif wave_type == "triangle":
            val = 2.0 * abs((phase / (2 * math.pi)) % 1.0 - 0.5)
        else:
            val = 1.0 if (i % 2 == 0) else 0.0

        current_strength = int(min_str + (max_str - min_str) * val)
        steps.append({
            "strength": current_strength,
            "durationMs": step_duration,
            "fade": "linear" if wave_type != "square" else "instant",
        })

    steps.append({"strength": 0, "durationMs": 150, "fade": "instant"})
    return steps


def extract_coyote_tag(text: str) -> Tuple[str, Optional[str]]:
    """
    检查模型是否输出了波形控制标记，例如 [coyote:wave:tease] 或 [coyote:punish]，
    清洗文本并返回对应的预设名称。
    """
    if not text:
        return text, None
    m = _COYOTE_TAG_RE.search(text)
    if not m:
        return text, None
    preset = m.group(1).strip()
    clean_text = _COYOTE_TAG_RE.sub("", text).strip()
    return clean_text, preset
