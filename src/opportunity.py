"""四道门机会层（Phase B，2026-12-08）。

只读：读取本轮扫描已缓存的图（已收盘 K 线 + 通道/箱体/水平支撑阻力），按四道门输出机会状态。
本模块评估只读；纸面是否下单由 ledger.entry_mode/auto_fill 决定。不触发 autotrade。

层级（店小二 2026-12-08 确认的冲突规则）：
  1 定周期 → 2 价格结构看趋势 → 3 关键位（进入区间 = 机会靠近）→ 4 区内入场信号
  - 不做综合分 / 投票。
  - 同层冲突 → 「有分歧」，写明来源，不选边。
  - MACD / 均线（21/55/144）/ 量价 只做质量过滤，不单独开关机会。

状态：可交易机会 / 机会靠近 / 有分歧 / 等
"""

from __future__ import annotations

import threading
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")

INTERVAL_SEC = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400, "1d": 86400}
INTERVAL_CN = {"1m": "1分钟", "5m": "5分钟", "15m": "15分钟", "30m": "30分钟", "1h": "1小时", "4h": "4小时", "1d": "日线"}

# 2026-12-08 21:46 店小二：面板不再展示 1 分钟级别（机会列表 / 交易类型说明）。仅展示层过滤，STYLES 本身不改。
DISPLAY_HIDDEN_INTERVALS = frozenset({"1m"})

# 门1：交易类型 → 周期（熊猫教练四步）
STYLES: dict[str, dict[str, Any]] = {
    "scalp": {"cn": "短线游击队", "intervals": ["1m", "5m"], "desc": "快进快出，1分钟/5分钟"},
    "intraday": {"cn": "日内上班族", "intervals": ["15m", "30m"], "desc": "当天开仓不留过夜，15分钟/30分钟"},
    "swing": {"cn": "波段型选手", "intervals": ["1h", "4h", "1d"], "desc": "1小时/4小时/日线"},
}

# 去噪后的规则（只保留可执行的四道门 / 质量 / 执行纪律；来源标注）。
# 2026-12-08 09:02：SB/DD/2B/海龟汤/斐波那契二次测试/YTC-BPB 已进入 door_signal 检测（经典六形态仍保留）。
RULES: list[dict[str, str]] = [
    # ===== G1 框架·四道门 =====
    {"group": "G1", "door": "1 定周期", "rule": "先定持仓时间并锁死周期：短线1m/5m；日内15m/30m；波段1h/4h/日线。环境层只描述趋势/震荡；决策周期定Setup/方向/止损；执行周期无权推翻决策周期。", "source": "G1·四道门/K.Drift"},
    {"group": "G1", "door": "2 看趋势", "rule": "只看价格结构：HH+HL只找多；LH+LL只找空。形态是信号不是入场理由。", "source": "G1·四道门"},
    {"group": "G1", "door": "3 关键位", "rule": "关键位画区间（接触多、有反应、最好支阻互换）。进入区间＝机会靠近，不等于下单。", "source": "G1·四道门"},
    {"group": "G1", "door": "4 找信号", "rule": "位置瞄准、信号扣扳机：区内经典看涨/看跌形态；扩展检测须趋势+关键区内。四门全绿才可交易，否则等。", "source": "G1·四道门"},
    # ===== G2 环境 =====
    {"group": "G2", "door": "2 看趋势", "rule": "震荡：反复/重叠/推进后回原区→无主趋势。边沿低进高出；中间不追；突破尝试不追强K。与日线震荡跳过并列不选边。", "source": "G2·第140/127"},
    {"group": "G2", "door": "2 看趋势", "rule": "通道先看背景趋势；下降通道不再开多。宽窄取舍未量化→备查。", "source": "G2·通道/店小二"},
    {"group": "G2", "door": "质量过滤", "rule": "突破位置/阶段末期分值只质量；末期≠立刻反手。", "source": "G2·第25/109"},
    # ===== G3 突破 =====
    {"group": "G3", "door": "质量过滤", "rule": "突破三段：前蓄势（压力下紧贴横盘）/时放量（无阈值不单独确认）/后守住回踩＝BPB。不合成。", "source": "G3·第148"},
    {"group": "G3", "door": "4 找信号", "rule": "BPB：突破后回踩不破+信号K；突破当下不追。2B：假破后再顺势突破。海龟汤：假破孤立低点后收回突破。", "source": "G3·第七/五/四批"},
    {"group": "G3", "door": "质量过滤", "rule": "先分区间/趋势；区间突破多数假→少参与。走出来前不能确认。", "source": "G3·第125"},
    # ===== G4 回调 =====
    {"group": "G4", "door": "2 看趋势", "rule": "简单回调≈反向1折；复杂≥2折或形态。复杂三种分项：三推衰竭/通道式/背驰式（不当默认）。", "source": "G4·第133/九批"},
    {"group": "G4", "door": "4 找信号", "rule": "旗形：趋势确认后逆势通道；上下≥2验证；右侧突破；左侧不升级可交易。", "source": "G4·第122"},
    {"group": "G4", "door": "3 关键位", "rule": "斐区并列不揉合：0.382–0.618 / 0.5–0.618 / 0.705–0.79。二次企稳：0.705–0.79第一次不进，第二次+3K/双K。", "source": "G4·第131/118"},
    {"group": "G4", "door": "质量过滤", "rule": "271：回调动能与大趋势相反；分档1–4/5–7/8–10不合成。强+简单可再试1次；弱+复杂不允许。", "source": "G4·第130"},
    {"group": "G4", "door": "2 看趋势", "rule": "回调vs反转不看跌幅；趋势K强弱+中期防守。不写成逆下跌抄底。", "source": "G4·第126"},
    # ===== G5 反转/顺势 =====
    {"group": "G5", "door": "3 关键位", "rule": "3买位置参照：突破旧下跌重要高点(SMS)后第一次回踩且未跌回旧结构深处。与第64中枢上边缘并列不选边；不改门4；图注2B不并入2B。", "source": "G5·第158/64"},
    {"group": "G5", "door": "4 找信号", "rule": "DD：强趋势末端2–5根小K后顺势突破（检测仍2–5；「恰好两个」备查）。SB：两次突破失败后高2有效。Pinbar仅关键区。", "source": "G5·第14/SB/Pinbar"},
    {"group": "G5", "door": "质量过滤", "rule": "反转四关：前三关加减分；空间一票否决；看涨消失＝停手≠马上做空。不合成。", "source": "G5·第135"},
    {"group": "G5", "door": "2 看趋势", "rule": "123说明趋势已反转不是入场信号；顺大逆小确认后上车。画线实体/影线口径备查。", "source": "G5·第151/73"},
    # ===== G6 动能 =====
    {"group": "G6", "door": "质量过滤", "rule": "背驰四角度：空间/时间/回调深度/回调次数分项不合成；≠反转。", "source": "G6·第136"},
    {"group": "G6", "door": "质量过滤", "rule": "MACD族只质量：零轴关系、首次回踩0轴、背驰峰谷。非买卖信号。", "source": "G6·第107/128"},
    {"group": "G6", "door": "质量过滤", "rule": "量价三现象：量少价远/背离/量大价平；量≠确认转向；不单独开平仓。", "source": "G6·第134"},
    {"group": "G6", "door": "质量过滤", "rule": "均线21/55/144与EMA20只质量；与结构不一致以结构为准，不标有分歧。", "source": "G6·调度台"},
    # ===== G7 风控 =====
    {"group": "G7", "door": "执行纪律", "rule": "止损三法：1:2 / K极值 / 结构推损。推损顺序：先BMS再推到最后中期低点，不能反。不自动推损。", "source": "G7·第144/105/69"},
    {"group": "G7", "door": "订单管理", "rule": "减仓≠清仓：背驰先减仓留观察；清仓看最大密集区即止点。与88/40/86并列不选默认。", "source": "G7·第129"},
    {"group": "G7", "door": "执行纪律", "rule": "单笔≤2%、单日≤6%只作纪律备注，不进机会判定。", "source": "G7·第八批"},
    # ===== G8 备查 =====
    {"group": "G8", "door": "执行纪律", "rule": "备查不选边：回调类型45/51/32；确认K22/31；高1高2；周期层数；量价59/80；DD根数；趋势线实体/影线；3买中枢vsSMS；推损锚并列。", "source": "G8·集中备查"},
    {"group": "G8", "door": "2 看趋势", "rule": "真·有分歧：同层多空冲突（如摆动结构vs本机通道）→状态有分歧，不选边。", "source": "G8·本机通道"},
    # ===== G9 执行备注（不进判定）=====
    {"group": "G9", "door": "执行纪律", "rule": "【不进机会判定】盘前七问/八问、持仓三问、进场前三问：只作计划/执行备注；情绪不单独平仓。", "source": "G9·执行备注"},
]

STATUS_ORDER = {"可交易机会": 0, "机会靠近": 1, "有分歧": 2, "等": 3}


GROUP_LABELS: dict[str, str] = {
    "G1": "G1 框架·四道门",
    "G2": "G2 环境·趋势/震荡",
    "G3": "G3 突破与假突破",
    "G4": "G4 回调",
    "G5": "G5 反转与顺势确认",
    "G6": "G6 动能·背驰与质量",
    "G7": "G7 风控",
    "G8": "G8 备查与分歧",
    "G9": "G9 执行备注",
}

_GROUP_KW: list[tuple[str, tuple[str, ...]]] = [
    ("G3", ("BPB", "2B", "海龟", "突破三段", "假突破", "区间假突破", "突破分级", "突破位置")),
    ("G4", ("回调", "旗形", "斐波那契", "271", "二次企稳", "简单回调", "复杂回调", "斐区")),
    ("G5", ("DD", "SB", "Pinbar", "123", "SMS", "3买", "W底", "反转四关", "吞没", "锤形", "启明星", "黄昏", "顶底分型", "孤立支点", "高2", "高1")),
    ("G6", ("背驰", "MACD", "量价", "均线", "EMA", "动能", "力度")),
    ("G7", ("止损", "推损", "减仓", "清仓", "防守位", "2%", "6%", "BMS", "移动止盈")),
    ("G8", ("备查", "口径", "并列", "有分歧", "不选边")),
    ("G9", ("盘前", "持仓三问", "七问", "八问", "执行备注")),
    ("G2", ("震荡", "通道", "趋势结构", "阶段末期", "结构三问", "Po3")),
    ("G1", ("定周期", "四道门", "关键位画", "门1", "门2", "门3", "门4")),
]


def _group_of_text(name: str | None, text: str | None = None) -> str:
    blob = f"{name or ''} {text or ''}"
    for gid, kws in _GROUP_KW:
        if any(k in blob for k in kws):
            return gid
    return "G6"


def _enrich_panel_fields(row: dict[str, Any]) -> dict[str, Any]:
    """面板展示字段：北京时间标签、命中策略组、质量按组折叠。不改判定结果。"""
    if not isinstance(row, dict):
        return row
    bt = row.get("bar_time")
    row["time_label"] = f"{bt} 北京时间" if bt else "无"
    price = row.get("price")
    row["price_label"] = ("无" if price is None else str(price))
    d4 = (row.get("doors") or {}).get("4") or {}
    hits: list[str] = []
    for pat in d4.get("patterns") or []:
        if isinstance(pat, dict):
            g = _group_of_text(pat.get("name"), "")
            if g not in hits:
                hits.append(g)
    for tag in d4.get("signal_tags") or []:
        g = _group_of_text(str(tag), "")
        if g not in hits:
            hits.append(g)
    # door status implies G1 always relevant when evaluated
    if row.get("status") and "G1" not in hits:
        hits.insert(0, "G1")
    if (row.get("doors") or {}).get("2"):
        if "G2" not in hits:
            hits.append("G2")
    q_by: dict[str, list[dict[str, Any]]] = {k: [] for k in GROUP_LABELS}
    for q in row.get("quality") or []:
        if not isinstance(q, dict):
            continue
        g = _group_of_text(q.get("name"), q.get("text"))
        # cap per group to reduce panel noise
        if len(q_by[g]) < 4:
            q_by[g].append({"name": q.get("name"), "text": q.get("text"), "side": q.get("side"), "group": g})
        if g not in hits and g not in ("G9",):
            # quality alone does not invent trade groups beyond notes
            if g == "G8" and row.get("status") == "有分歧" and g not in hits:
                hits.append(g)
    # conflicts -> G8
    if row.get("conflicts") and "G8" not in hits:
        hits.append("G8")
    row["hit_groups"] = hits
    row["hit_group_labels"] = [GROUP_LABELS.get(g, g) for g in hits]
    row["quality_by_group"] = {g: q_by[g] for g in GROUP_LABELS if q_by[g]}
    row["group_labels"] = GROUP_LABELS
    return row


SWING_N = 3
LOOKBACK = 150
LOOKBACK_STRUCT = 250

# 2026-12-09：四道门信号检测的 ATR 倍数（全部 = 改动前字面值，仅挪进配置，未改数值）。
# door_level 的 half = min(0.35*atr, 0.015*price)、海龟汤与斐波那契二次测试未动，不走这里。
ATR_MULTS_DEFAULT: dict[str, float] = {
    "fake_break": 0.02,
    "near_level": 0.05,
    "retest_tolerance": 0.1,
    "far_from_level": 0.25,
    "pivot_near": 0.35,
    "pivot_below": 0.15,
    "fake_break_geom": 0.05,
}
_ATR_MULTS: dict[str, float] = dict(ATR_MULTS_DEFAULT)


def _atr_mults() -> dict[str, float]:
    """当前生效的 ATR 倍数（默认 = ATR_MULTS_DEFAULT；set_atr_mults 可覆盖）。"""
    return dict(_ATR_MULTS)


def set_atr_mults(mapping: dict[str, float] | None) -> None:
    """用 config opportunity.atr_mults 覆盖倍数；未知键忽略，非法值跳过。"""
    if not mapping:
        return
    for k, v in mapping.items():
        if k not in ATR_MULTS_DEFAULT:
            continue
        try:
            _ATR_MULTS[k] = float(v)
        except (TypeError, ValueError):
            continue


def apply_config(cfg: dict | None) -> None:
    """从 config.yaml 读 opportunity.atr_mults（扫描启动时调一次）。"""
    if not cfg:
        return
    set_atr_mults((cfg.get("opportunity") or {}).get("atr_mults"))


def _closed_candles(chart: dict[str, Any]) -> list[dict[str, float]]:
    bars = list(chart.get("candles") or [])
    iv = str(chart.get("interval") or "")
    step = INTERVAL_SEC.get(iv, 0)
    if bars and step:
        last_t = float(bars[-1].get("time") or 0)
        if last_t + step > time.time() + 1:
            bars = bars[:-1]
    out = []
    for b in bars:
        try:
            out.append({k: float(b[k]) for k in ("time", "open", "high", "low", "close")})
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _atr(bars: list[dict[str, float]], n: int = 14) -> float:
    if len(bars) < 2:
        return 0.0
    trs = []
    recent = bars[-(n * 3 + 1):]
    for i in range(1, len(recent)):
        h, l, pc = recent[i]["high"], recent[i]["low"], recent[i - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    trs = sorted(trs)[: max(1, int(len(trs) * 0.9))]  # 去掉极端插针
    trs = trs[-n:]
    return sum(trs) / len(trs) if trs else 0.0


def _swings(bars: list[dict[str, float]], n: int) -> tuple[list[tuple[int, float]], list[tuple[int, float]]]:
    highs, lows = [], []
    for i in range(n, len(bars) - n):
        h = bars[i]["high"]
        l = bars[i]["low"]
        if all(h > bars[j]["high"] for j in range(i - n, i + n + 1) if j != i):
            highs.append((i, h))
        if all(l < bars[j]["low"] for j in range(i - n, i + n + 1) if j != i):
            lows.append((i, l))
    return highs, lows


def _ema(values: list[float], period: int) -> list[float | None]:
    out: list[float | None] = []
    k = 2.0 / (period + 1)
    ema: float | None = None
    for i, v in enumerate(values):
        if i + 1 < period:
            out.append(None)
            continue
        if ema is None:
            ema = sum(values[i + 1 - period : i + 1]) / period
        else:
            ema = v * k + ema * (1 - k)
        out.append(ema)
    return out


def _line_last(line: Any) -> float | None:
    if isinstance(line, list) and line:
        try:
            return float(line[-1].get("value"))
        except (TypeError, ValueError, AttributeError):
            return None
    return None


# ---------------- 门2 趋势（价格结构） ----------------
def door_trend(bars: list[dict[str, float]], chart: dict[str, Any]) -> dict[str, Any]:
    work = bars[-LOOKBACK:]
    highs, lows = _swings(work, SWING_N)
    res: dict[str, Any] = {"door": "2 看趋势", "state": "unknown", "side": None, "detail": "", "conflicts": [], "quality": []}
    if len(highs) >= 2 and len(lows) >= 2:
        h1, h2 = highs[-2][1], highs[-1][1]
        l1, l2 = lows[-2][1], lows[-1][1]
        hh, hl = h2 > h1, l2 > l1
        lh, ll = h2 < h1, l2 < l1
        res["swings"] = {"highs": [round(h1, 8), round(h2, 8)], "lows": [round(l1, 8), round(l2, 8)]}
        if hh and hl:
            res.update(state="up", side="long", detail="高点抬高、低点垫高 → 上涨结构，只找多")
        elif lh and ll:
            res.update(state="down", side="short", detail="高点降低、低点下探 → 下跌结构，只找空")
        else:
            res.update(state="range", detail="摆动高低点方向不一致 → 震荡/结构不清")
    else:
        res.update(state="range", detail="摆动点不足，结构不清")

    # 结构被破坏：上涨结构但收盘跌破最近摆动低点 / 下跌结构但收盘升破最近摆动高点 → 结构失效
    if res.get("side") and (highs or lows):
        close = bars[-1]["close"]
        if res["side"] == "long" and lows and close < lows[-1][1]:
            res.update(state="broken", side=None,
                       detail=f"原上涨结构已被破坏：收盘 {close:.6g} 跌破最近摆动低点 {lows[-1][1]:.6g}")
        elif res["side"] == "short" and highs and close > highs[-1][1]:
            res.update(state="broken", side=None,
                       detail=f"原下跌结构已被破坏：收盘 {close:.6g} 升破最近摆动高点 {highs[-1][1]:.6g}")

    # 第六批辅助：跌破「创造最近高点的那个低点」→ 上涨定性失效（仅上涨；与「趋势起点」第七批不揉合）
    if res.get("side") == "long" and highs and lows:
        last_hi_i, last_hi = highs[-1]
        creators = [lv for (li, lv) in lows if li < last_hi_i]
        if creators:
            create_low = creators[-1]
            close = bars[-1]["close"]
            res["create_high_low"] = round(create_low, 8)
            if close < create_low:
                res.update(
                    state="broken",
                    side=None,
                    detail=f"上涨失效线：收盘 {close:.6g} 跌破创造高点的低点 {create_low:.6g}",
                )

    # 同层：本机通道方向（也是价格结构）
    ch = chart.get("channel") or {}
    if ch.get("valid") and ch.get("kind") in ("上升", "下降"):
        ch_side = "long" if ch.get("kind") == "上升" else "short"
        res["channel_kind"] = ch.get("kind")
        if res["side"] and ch_side != res["side"]:
            res["conflicts"].append({
                "layer": "2 看趋势",
                "sources": [
                    f"价格结构摆动：{'上涨' if res['side'] == 'long' else '下跌'}",
                    f"本机通道：{ch.get('kind')}通道",
                ],
            })

    # 质量：21/55/144 均线（只参考）
    closes = [b["close"] for b in bars]
    e21, e55, e144 = _ema(closes, 21), _ema(closes, 55), _ema(closes, 144)
    if e21 and e21[-1] is not None and e55[-1] is not None and e144[-1] is not None:
        if e21[-1] > e55[-1] > e144[-1]:
            ma_side, ma_txt = "long", "21>55>144 多头排列"
        elif e21[-1] < e55[-1] < e144[-1]:
            ma_side, ma_txt = "short", "21<55<144 空头排列"
        else:
            ma_side, ma_txt = None, "21/55/144 交织"
        # 2026-12-08 调度台决定：21/55/144 均线只做质量备注；与价格结构不一致时结构胜出，不标「有分歧」。
        if res["side"] and ma_side and ma_side != res["side"]:
            ma_txt += "（与价格结构不一致，仅质量提示；以结构为准）"
        res["quality"].append({"name": "均线21/55/144", "text": ma_txt, "side": ma_side})

    # 第九批：简单/复杂回调分类（展示；歧义→未定；不改 side / 不标有分歧）
    if res.get("side") == "long" and highs and lows and len(highs) >= 2 and len(lows) >= 2:
        try:
            # 近段：最近高点之后的回撤折数（用摆动低点）
            last_hi_i = highs[-1][0]
            pull_lows = [lv for (li, lv) in lows if li > highs[-2][0]]
            if len(pull_lows) <= 1:
                res["quality"].append({"name": "回调结构", "text": "简单回调（反向约1折）", "side": None})
                res["pullback_class"] = "简单"
            elif len(pull_lows) >= 2:
                # 第二折是否创新低
                if pull_lows[-1] < pull_lows[-2] - 1e-12:
                    res["quality"].append({"name": "回调结构", "text": "复杂回调（反向≥2折且创新低）", "side": None})
                    res["pullback_class"] = "复杂"
                else:
                    res["quality"].append({"name": "回调结构", "text": "简单回调（第二折未创新低，按第一折计）", "side": None})
                    res["pullback_class"] = "简单"
            else:
                res["quality"].append({"name": "回调结构", "text": "未定", "side": None})
                res["pullback_class"] = "未定"
        except Exception:
            res["quality"].append({"name": "回调结构", "text": "未定", "side": None})
            res["pullback_class"] = "未定"
    elif res.get("state") in ("range", "broken", "unknown") or not res.get("side"):
        # 无明确趋势时不讨论简单回调
        pass

    # 第十批：三件事结束确认（与第六批失效线、第七批趋势起点并列不选边）
    te = _three_events_trend_end(bars, highs if highs else [], lows if lows else [], res.get("side"))
    if te:
        res["quality"].append({"name": "趋势结束三件事", "text": te["text"], "side": None})
        res["trend_end_26"] = te["status"]
        sixth_broken = "上涨失效线" in (res.get("detail") or "") or "创造高点的低点" in (res.get("detail") or "")
        # 第六批已判失效但三件事未齐 → 有分歧（确认时点），清空方向保持等
        if sixth_broken and te["status"] == "未确认" and te.get("kind") == "up_end":
            res["conflicts"].append({
                "layer": "2 看趋势",
                "sources": [
                    "第六批：跌破创造高点的低点→上涨失效",
                    "第26条：三件事未齐→上涨结束·未确认",
                    "第七批：跌破趋势起点→反转（参照点并列）",
                ],
            })
            res["side"] = None
            res["state"] = "broken"
        # 三件事已确认但结构仍标上涨且未走第六批失效线 → 并列分歧，不选边
        elif te["status"] == "已确认" and res.get("side") == "long" and not sixth_broken:
            res["conflicts"].append({
                "layer": "2 看趋势",
                "sources": [
                    "价格结构摆动：仍见上涨结构",
                    "第26条：上涨结束·已确认（三件事齐）",
                    "第六批/第七批失效参照并列不选边",
                ],
            })
            res["side"] = None

    # 第十批：突破分级（质量，不加总）
    atr_local = _atr(bars) or 0.0
    bg = _breakout_grade(bars, highs if highs else [], lows if lows else [], atr_local)
    if bg:
        res["quality"].append(bg)

    # 第十批：一阳穿三线（仅质量）
    yt = _yang_through_three(bars, atr_local)
    if yt:
        res["quality"].append(yt)

    # 第十二批：结构三问 / 防守位两画法 / 斐波那契双区间 / 回调类型分歧备注
    s3 = _structure_three_questions(bars, highs if highs else [], lows if lows else [], res.get("side"))
    if s3:
        res["quality"].append(s3)
    for n in _defense_line_notes(bars, highs if highs else [], lows if lows else [], res.get("side")):
        res["quality"].append(n)
    fibn = _fib_dual_zone_note(bars, res.get("side"))
    if fibn:
        res["quality"].append(fibn)
    # 第十九批：3K偏见（≥4h）与摆动并列；相反→有分歧不选边
    q3k, c3k = _three_k_bias_notes(bars, chart, res.get("side"))
    for n in q3k:
        res["quality"].append(n)
    for c in c3k:
        res["conflicts"].append(c)
        # 不改 side，保持并列不选边
    ctn = _callback_type_conflict_note(res.get("pullback_class"))
    if ctn:
        res["quality"].append(ctn)
        if res.get("pullback_class") == "复杂":
            # 仅标注分歧来源，不因本条关掉方向；真正同层开冲突留给已有通道分歧等
            res.setdefault("notes", [])
            # 展示用冲突（不强制改 side）：若已有 DD 简单回调要求场景，由 door_signal 质量体现
            pass

    # 第十三批：中期结构升级/击穿离场备注（不升门2反转）
    for n in _mid_structure_notes(bars, res.get("side")):
        res["quality"].append(n)
    # 第十四批：123 / 反转带周期 / 简单回调四条件备注
    atr_local2 = _atr(bars) or 0.0
    for n in _rule123_notes(bars, res.get("side"), atr_local2):
        res["quality"].append(n)
    for n in _simple_callback_four_notes(res.get("pullback_class")):
        res["quality"].append(n)
    # 第十五批：趋势背驰终结 / 结构反转突破质量
    atr15 = _atr(bars) or 0.0
    for n in _trend_divergence_end_notes(bars, res.get("side"), atr15):
        res["quality"].append(n)
    sbf = _structure_break_follow_note(bars, res.get("side"), atr15)
    if sbf:
        res["quality"].append(sbf)
    # 第十七批：跌破前低三问 / BMS推损备注
    for n in _prevlow_three_questions(bars, res.get("side"), atr15):
        res["quality"].append(n)
    for n in _bms_trail_notes(bars, res.get("side"), atr15):
        res["quality"].append(n)

    return res


# ---------------- 门3 关键位 ----------------
def door_level(bars: list[dict[str, float]], chart: dict[str, Any], trend_side: str | None, atr: float) -> dict[str, Any]:
    res: dict[str, Any] = {"door": "3 关键位", "in_zone": False, "zones": [], "detail": ""}
    if not bars or atr <= 0:
        res["detail"] = "数据不足"
        return res
    last = bars[-1]
    price = last["close"]
    half = min(0.35 * atr, 0.015 * price)
    cands: list[dict[str, Any]] = []

    ch = chart.get("channel") or {}
    if ch.get("valid"):
        u, lo = _line_last(ch.get("upper")), _line_last(ch.get("lower"))
        if lo is not None:
            cands.append({"price": lo, "name": f"{ch.get('kind') or ''}通道下轨", "role": "support"})
        if u is not None:
            cands.append({"price": u, "name": f"{ch.get('kind') or ''}通道上轨", "role": "resistance"})
    bx = chart.get("box") or {}
    if bx.get("valid"):
        if bx.get("bottom"):
            cands.append({"price": float(bx["bottom"]), "name": "箱体下沿", "role": "support"})
        if bx.get("top"):
            cands.append({"price": float(bx["top"]), "name": "箱体上沿", "role": "resistance"})
    for g in chart.get("guides") or []:
        if g.get("kind") == "sr" and "EMA" not in str(g.get("label") or ""):
            v = _line_last(g.get("line"))
            if v is not None:
                cands.append({"price": v, "name": "水平支撑/阻力", "role": "both"})

    work = bars[-LOOKBACK:]
    highs, lows = _swings(work, SWING_N)
    # 第九批：三根 K 几何孤立低点（中间高低都更低）— 与摆动射线并列
    for i in range(1, len(work) - 1):
        a, b, c = work[i - 1], work[i], work[i + 1]
        if b["high"] < a["high"] and b["high"] < c["high"] and b["low"] < a["low"] and b["low"] < c["low"]:
            cands.append({"price": float(b["low"]), "name": "三根K孤立低点", "role": "support"})

    # 孤立低点射线（海龟汤支撑候选）：最近摆动低点，若其后若干根未再低于它
    if lows:
        li, lv = lows[-1]
        after = work[li + 1 : -1] if li + 1 < len(work) - 1 else []
        if after and all(b["low"] > lv - 1e-12 for b in after[:-1] or after):
            cands.append({"price": float(lv), "name": "孤立低点射线", "role": "support"})
        elif len(lows) >= 2:
            # 次近孤立：中间隔了明显抬高
            li2, lv2 = lows[-2]
            mid = work[li2 + 1 : li]
            if mid and min(b["low"] for b in mid) > lv2 + 0.15 * atr:
                cands.append({"price": float(lv2), "name": "孤立低点射线", "role": "support"})

    # BPB：曾突破的摆动高点，现回踩作支撑（支阻互换延长）
    if highs and trend_side == "long":
        for hi_i, hi_v in highs[-3:]:
            # 突破确认：之后某根收盘明显高于该高点
            broken = any(b["close"] > hi_v + 0.05 * atr for b in work[hi_i + 1 :])
            if broken and abs(price - hi_v) <= 1.2 * atr:
                cands.append({"price": float(hi_v), "name": "突破后支阻互换", "role": "support"})

    # 斐波那契 0.5–0.618 回撤区中点作候选关键位（仅上涨找多）
    if trend_side == "long" and highs and lows:
        # 取最近一段冲高：低点在高点之前
        hi_i, hi_v = highs[-1]
        prior_lows = [(i, v) for i, v in lows if i < hi_i]
        if prior_lows:
            lo_i, lo_v = prior_lows[-1]
            rng = hi_v - lo_v
            if rng > 0.5 * atr:
                z_hi = hi_v - 0.5 * rng
                z_lo = hi_v - 0.618 * rng
                mid = (z_hi + z_lo) / 2
                cands.append({"price": float(mid), "name": "斐波那契0.5–0.618区", "role": "support", "zone_hi": z_hi, "zone_lo": z_lo})
                z_lo2 = hi_v - 0.618 * rng
                z_hi2 = hi_v - 0.382 * rng
                mid2 = (z_lo2 + z_hi2) / 2
                cands.append({"price": float(mid2), "name": "斐波那契0.382–0.618区", "role": "support", "zone_hi": z_hi2, "zone_lo": z_lo2})

    merged: list[dict[str, Any]] = []
    for c in cands:
        hit = None
        for m in merged:
            if abs(m["price"] - c["price"]) <= half:
                hit = m
                break
        if hit:
            if c["name"] not in hit["names"]:
                hit["names"].append(c["name"])
            hit["roles"].add(c["role"])
            if c.get("zone_hi") is not None:
                hit["zone_hi"] = c["zone_hi"]
                hit["zone_lo"] = c["zone_lo"]
            continue
        merged.append({
            "price": c["price"],
            "names": [c["name"]],
            "roles": {c["role"]},
            "zone_hi": c.get("zone_hi"),
            "zone_lo": c.get("zone_lo"),
        })

    zones = []
    for m in merged:
        p = m["price"]
        th = sum(1 for _, v in highs if abs(v - p) <= half)
        tl = sum(1 for _, v in lows if abs(v - p) <= half)
        touches = th + tl
        flip = th >= 1 and tl >= 1
        band_lo = m["zone_lo"] if m.get("zone_lo") is not None else p - half
        band_hi = m["zone_hi"] if m.get("zone_hi") is not None else p + half
        in_zone = (last["low"] - half) <= band_hi and (last["high"] + half) >= band_lo and (last["low"] - half) <= p <= (last["high"] + half) or (
            band_lo - half <= price <= band_hi + half and any(n.startswith("斐波那契") for n in m["names"])
        )
        if any(n.startswith("斐波那契") for n in m["names"]) and m.get("zone_lo") is not None:
            in_zone = last["low"] <= band_hi + half and last["high"] >= band_lo - half
        # 区域角色：轨道/箱沿按名称定；水平位看验证它的摆动点是高点（阻力）还是低点（支撑），两者都有 = 支阻互换
        sr_role = "support" if tl > th and th == 0 else ("resistance" if th > tl and tl == 0 else "both")
        roles = set()
        for r0 in m["roles"]:
            roles.add(sr_role if r0 == "both" else r0)
        if trend_side == "long":
            aligned = bool(roles & {"support", "both"})
        elif trend_side == "short":
            aligned = bool(roles & {"resistance", "both"})
        else:
            aligned = False
        pos_role = "/".join(sorted(roles))
        zones.append({
            "price": round(p, 8),
            "low": round(band_lo if m.get("zone_lo") is not None else p - half, 8),
            "high": round(band_hi if m.get("zone_hi") is not None else p + half, 8),
            "names": m["names"],
            "touches": touches,
            "role_flip": flip or any("支阻互换" in n for n in m["names"]),
            "position": pos_role,
            "in_zone": in_zone,
            "aligned": aligned,
        })
    zones.sort(key=lambda z: abs(z["price"] - price))
    res["zones"] = zones[:8]
    active = [z for z in zones if z["in_zone"] and z["aligned"]]
    res["in_zone"] = bool(active)
    if active:
        z = active[0]
        bits = [f"{'、'.join(z['names'])} 区间 {z['low']:.6g}–{z['high']:.6g}", f"验证 {z['touches']} 次"]
        if z["role_flip"]:
            bits.append("有支阻互换")
        res["detail"] = "价格在关键区内：" + "，".join(bits)
        res["active_zone"] = z
    else:
        near = [z for z in zones if z["aligned"]]
        if near:
            z = near[0]
            res["detail"] = f"不在关键区；最近顺势关键区 {'、'.join(z['names'])} {z['low']:.6g}–{z['high']:.6g}"
        else:
            res["detail"] = "附近没有顺势关键区"
    return res


# ---------------- 门4 信号（只在关键区内） ----------------
def _body(b):
    return abs(b["close"] - b["open"])


def _rng(b):
    return max(b["high"] - b["low"], 1e-12)


def _is_small_or_doji(b, atr: float) -> bool:
    body = _body(b)
    rng = _rng(b)
    if body <= 0.35 * rng:
        return True
    if atr > 0 and body <= 0.25 * atr and rng <= 0.7 * atr:
        return True
    return False


def _bullish_bar(b) -> bool:
    return b["close"] > b["open"] and _body(b) >= 0.4 * _rng(b)


def _bearish_bar(b) -> bool:
    return b["close"] < b["open"] and _body(b) >= 0.4 * _rng(b)


def _classic_patterns(bars: list[dict[str, float]]) -> list[dict[str, str]]:
    if len(bars) < 3:
        return []
    c0, c1, c2 = bars[-3], bars[-2], bars[-1]
    pats: list[dict[str, str]] = []
    if c1["close"] < c1["open"] and c2["close"] > c2["open"] and c2["close"] >= c1["open"] and c2["open"] <= c1["close"] and _body(c2) > _body(c1):
        pats.append({"name": "看涨吞没", "side": "long"})
    if c1["close"] > c1["open"] and c2["close"] < c2["open"] and c2["open"] >= c1["close"] and c2["close"] <= c1["open"] and _body(c2) > _body(c1):
        pats.append({"name": "看跌吞没", "side": "short"})
    body = _body(c2)
    upper = c2["high"] - max(c2["open"], c2["close"])
    lower = min(c2["open"], c2["close"]) - c2["low"]
    rng = _rng(c2)
    if lower >= 2 * body and lower >= 0.6 * rng and upper <= 0.15 * rng:
        pats.append({"name": "锤形线/看涨Pinbar", "side": "long"})
    if upper >= 2 * body and upper >= 0.6 * rng and lower <= 0.15 * rng:
        pats.append({"name": "流星线/看跌Pinbar", "side": "short"})
    mid0 = (c0["open"] + c0["close"]) / 2
    if c0["close"] < c0["open"] and _body(c0) > 0.5 * _rng(c0) and _body(c1) <= 0.35 * _rng(c1) and c2["close"] > c2["open"] and c2["close"] > mid0:
        pats.append({"name": "启明星", "side": "long"})
    if c0["close"] > c0["open"] and _body(c0) > 0.5 * _rng(c0) and _body(c1) <= 0.35 * _rng(c1) and c2["close"] < c2["open"] and c2["close"] < mid0:
        pats.append({"name": "黄昏星", "side": "short"})
    return pats


def _detect_dd(bars: list[dict[str, float]], trend_side: str | None, atr: float, chart: dict[str, Any] | None) -> dict[str, str] | None:
    """DD：强趋势回撤末端 2–5 根小K/十字星后，顺势突破组高/低。"""
    if trend_side not in ("long", "short") or len(bars) < 8 or atr <= 0:
        return None
    # 在末根之前找 2–5 根连续小K
    for n in range(2, 6):
        if len(bars) < n + 1:
            continue
        group = bars[-(n + 1) : -1]
        brk = bars[-1]
        if not all(_is_small_or_doji(b, atr) for b in group):
            continue
        g_hi = max(b["high"] for b in group)
        g_lo = min(b["low"] for b in group)
        if g_hi - g_lo > 1.8 * atr:
            continue  # 振幅相差过大
        # 质量：挨近 EMA20（不升门）
        quality_near = False
        closes = [b["close"] for b in bars]
        e20 = _ema(closes, 20)
        if e20 and e20[-2] is not None:
            mid = (g_hi + g_lo) / 2
            if abs(mid - e20[-2]) <= 0.6 * atr:
                quality_near = True
        if trend_side == "long" and _bullish_bar(brk) and brk["close"] > g_hi and brk["high"] >= g_hi:
            name = "DD双十字星突破高点"
            if quality_near:
                name += "（近EMA20）"
            return {"name": name, "side": "long"}
        if trend_side == "short" and _bearish_bar(brk) and brk["close"] < g_lo and brk["low"] <= g_lo:
            name = "DD双十字星突破低点"
            if quality_near:
                name += "（近EMA20）"
            return {"name": name, "side": "short"}
    return None


def _detect_2b(bars: list[dict[str, float]], trend_side: str | None, zone: dict[str, Any] | None, atr: float) -> dict[str, str] | None:
    """2B：关键位附近假破后再向顺势方向突破。刚到关键位不算。"""
    if trend_side not in ("long", "short") or not zone or len(bars) < 6 or atr <= 0:
        return None
    m = _atr_mults()
    z_lo, z_hi = float(zone["low"]), float(zone["high"])
    win = bars[-10:]
    if trend_side == "long":
        # 假破：某根 low < z_lo，且收盘回到区内/之上；之后再向上突破假破那根的高点
        for i in range(len(win) - 2):
            b = win[i]
            if b["low"] < z_lo - m["fake_break"] * atr and b["close"] >= z_lo:
                # 后续突破
                for j in range(i + 1, len(win)):
                    c = win[j]
                    if c["close"] > b["high"] and c["close"] > z_hi * 0.999 and j >= len(win) - 2:
                        if abs(bars[-1]["close"] - z_lo) < m["near_level"] * atr and bars[-1]["low"] >= z_lo:
                            continue  # 刚到关键位
                        return {"name": "2B假破后向上突破", "side": "long"}
    else:
        for i in range(len(win) - 2):
            b = win[i]
            if b["high"] > z_hi + m["fake_break"] * atr and b["close"] <= z_hi:
                for j in range(i + 1, len(win)):
                    c = win[j]
                    if c["close"] < b["low"] and c["close"] < z_lo * 1.001 and j >= len(win) - 2:
                        return {"name": "2B假破后向下突破", "side": "short"}
    return None


def _detect_turtle_soup(bars: list[dict[str, float]], trend_side: str | None, atr: float) -> dict[str, str] | None:
    """海龟汤（多）：孤立低点第二次触碰假破后收回并突破创造低点的高点。"""
    if trend_side != "long" or len(bars) < 20 or atr <= 0:
        return None
    work = bars[-LOOKBACK:]
    pivots = []
    for i in range(2, len(work) - 2):
        lv = work[i]["low"]
        if lv <= min(work[j]["low"] for j in range(i - 2, i + 3)):
            pivots.append((i, lv))
    if not pivots:
        return None
    for li, lv in reversed(pivots[-6:]):
        if li >= len(work) - 4:
            continue
        create_high = work[li]["high"]
        mid = work[li + 1 : li + 4]
        if not mid or min(b["low"] for b in mid) < lv + 0.1 * atr:
            continue
        later = work[li + 4 :]
        if len(later) < 3:
            continue
        for k in range(len(later) - 1):
            b = later[k]
            if b["low"] < lv - 0.02 * atr:
                end_i = min(k + 3, len(later))
                for m in range(k, end_i):
                    if later[m]["close"] > lv:
                        for n in range(m, len(later)):
                            if later[n]["close"] > create_high and n >= len(later) - 2:
                                return {"name": "海龟汤（假破孤立低点后收回突破）", "side": "long"}
                        break
    return None



def _detect_fib_second(bars: list[dict[str, float]], trend_side: str | None, atr: float) -> dict[str, str] | None:
    """斐波那契二次测试：第二次进入 0.5–0.618 + 确认 K。"""
    if trend_side != "long" or len(bars) < 20 or atr <= 0:
        return None
    work = bars[-LOOKBACK:]
    hi_i = max(range(0, len(work) - 3), key=lambda i: work[i]["high"])
    hi_v = work[hi_i]["high"]
    left = work[max(0, hi_i - 30): hi_i]
    if not left:
        return None
    lo_v = min(b["low"] for b in left)
    rng = hi_v - lo_v
    if rng < 1.0 * atr:
        return None
    z_hi = hi_v - 0.5 * rng
    z_lo = hi_v - 0.618 * rng
    touches = 0
    inside = False
    touch_bars: list[int] = []
    for i in range(hi_i + 1, len(work)):
        b = work[i]
        now = b["low"] <= z_hi and b["high"] >= z_lo
        if now and not inside:
            touches += 1
            touch_bars.append(i)
            inside = True
        elif not now:
            inside = False
    if touches < 2 or touch_bars[-1] < len(work) - 3:
        return None
    brk = work[-1]
    if _bullish_bar(brk) and brk["low"] <= z_hi + 0.25 * atr:
        return {"name": "斐波那契二次测试(0.5–0.618)+确认K", "side": "long"}
    return None



def _detect_sb(bars: list[dict[str, float]], trend_side: str | None, zone: dict[str, Any] | None, atr: float) -> dict[str, str] | None:
    """SB：逆势力量两次突破失败；第二次失败 + 确认K（高2有效）。"""
    if trend_side not in ("long", "short") or not zone or len(bars) < 10 or atr <= 0:
        return None
    m = _atr_mults()
    z_lo, z_hi = float(zone["low"]), float(zone["high"])
    win = bars[-16:]
    fails: list[int] = []
    if trend_side == "long":
        # 空头两次向下刺破支撑失败（刺破后收回）
        for i, b in enumerate(win[:-1]):
            if b["low"] < z_lo - m["fake_break"] * atr and b["close"] > z_lo:
                fails.append(i)
    else:
        for i, b in enumerate(win[:-1]):
            if b["high"] > z_hi + m["fake_break"] * atr and b["close"] < z_hi:
                fails.append(i)
    if len(fails) < 2:
        return None
    # 第二次失败靠近末段，且末根为顺势确认 K
    if fails[-1] < len(win) - 4:
        return None
    last = win[-1]
    if trend_side == "long" and (_bullish_bar(last) or any(p["name"] in ("看涨吞没", "锤形线/看涨Pinbar", "启明星") for p in _classic_patterns(bars))):
        return {"name": "SB第二次突破失败+确认K", "side": "long"}
    if trend_side == "short" and (_bearish_bar(last) or any(p["name"] in ("看跌吞没", "流星线/看跌Pinbar", "黄昏星") for p in _classic_patterns(bars))):
        return {"name": "SB第二次突破失败+确认K", "side": "short"}
    return None


def _detect_bpb(bars: list[dict[str, float]], trend_side: str | None, zone: dict[str, Any] | None, atr: float) -> dict[str, str] | None:
    """YTC-BPB：真突破后回踩不破 + 看涨信号K；突破当下不追。"""
    if trend_side != "long" or not zone or len(bars) < 12 or atr <= 0:
        return None
    m = _atr_mults()
    if not any("支阻互换" in n or "突破后" in n for n in zone.get("names") or []):
        if not any("箱体" in n or "水平" in n or "通道上轨" in n for n in zone.get("names") or []):
            return None
    z_lo, z_hi = float(zone["low"]), float(zone["high"])
    lvl = float(zone["price"])
    work = bars[-LOOKBACK:]
    broke = False
    break_i = None
    for i, b in enumerate(work[:-2]):
        if b["close"] > lvl + m["near_level"] * atr:
            if any(x["close"] < lvl for x in work[max(0, i - 8) : i]):
                broke = True
                break_i = i
                break
    if not broke or break_i is None:
        return None
    after = work[break_i + 1 :]
    if len(after) < 2:
        return None
    retest = False
    for b in after[:-1]:
        if b["low"] <= z_hi + m["retest_tolerance"] * atr and b["close"] >= lvl - m["near_level"] * atr:
            retest = True
    if not retest:
        return None
    last = bars[-1]
    if last["low"] > z_hi + m["far_from_level"] * atr and last["close"] > lvl + 1.2 * atr:
        return None
    classics = [p for p in _classic_patterns(bars) if p["side"] == "long"]
    if classics or _bullish_bar(last):
        return {"name": "YTC-BPB回踩不破+看涨K", "side": "long"}
    return None




def _is_three_bar_isolated_low(left, mid, right) -> bool:
    return (
        mid["high"] < left["high"] and mid["high"] < right["high"]
        and mid["low"] < left["low"] and mid["low"] < right["low"]
    )


def _detect_isolated_pivot_twice(bars: list[dict[str, float]], trend_side: str | None, atr: float) -> dict[str, str] | None:
    """孤立支点两次不破（多）：3根K孤立低点；第一次下破失败；第二次回到该低点未跌破 + 看涨K。"""
    if trend_side != "long" or len(bars) < 12 or atr <= 0:
        return None
    m = _atr_mults()
    work = bars[-LOOKBACK:]
    pivots = []
    for i in range(1, len(work) - 1):
        if _is_three_bar_isolated_low(work[i - 1], work[i], work[i + 1]):
            pivots.append((i, float(work[i]["low"])))
    if not pivots:
        return None
    for pi, lv in reversed(pivots[-5:]):
        if pi >= len(work) - 4:
            continue
        later = work[pi + 2 :]  # 孤立确认后再看
        if len(later) < 4:
            continue
        # 第一次下破失败：刺破后收复
        first_fail = None
        for k, b in enumerate(later[:-2]):
            if b["low"] < lv - m["fake_break"] * atr and b["close"] > lv:
                first_fail = k
                break
        if first_fail is None:
            continue
        # 第二次回到附近且未跌破（收盘不破，低点可贴近但不有效跌破或跌破后立即收回且末段未破）
        second_ok = False
        for k in range(first_fail + 1, len(later) - 1):
            b = later[k]
            near = b["low"] <= lv + m["pivot_near"] * atr
            not_broken = b["close"] >= lv - m["fake_break"] * atr and b["low"] >= lv - m["pivot_below"] * atr
            if near and not_broken and k >= len(later) - 4:
                second_ok = True
                break
        if not second_ok:
            continue
        last = work[-1]
        if _bullish_bar(last) or any(p["side"] == "long" for p in _classic_patterns(bars)):
            return {"name": "孤立支点两次不破+看涨K", "side": "long"}
    return None




def _overlap_ratio(a: dict[str, float], b: dict[str, float]) -> float:
    lo = max(float(a["low"]), float(b["low"]))
    hi = min(float(a["high"]), float(b["high"]))
    if hi <= lo:
        return 0.0
    union = max(float(a["high"]), float(b["high"])) - min(float(a["low"]), float(b["low"]))
    if union <= 0:
        return 1.0
    return (hi - lo) / union


def _bar_strength(b: dict[str, float]) -> float:
    rng = _rng(b)
    if rng <= 0:
        return 0.0
    return _body(b) / rng


def _detect_fractal(bars: list[dict[str, float]]) -> dict[str, str] | None:
    """顶/底分型三根几何（第24条）。合并前口径；合并后待定不默认。"""
    if len(bars) < 3:
        return None
    a, b, c = bars[-3], bars[-2], bars[-1]
    if b["low"] < a["low"] and b["low"] < c["low"]:
        return {"name": "底分型（三根几何）", "side": "long"}
    if b["high"] > a["high"] and b["high"] > c["high"]:
        return {"name": "顶分型（三根几何）", "side": "short"}
    return None


def _entry_k_confirm(bars: list[dict[str, float]], trend_side: str | None) -> dict[str, Any] | None:
    """入场K有效确认（第22条）。相对比较，无硬编码阈值。"""
    if trend_side not in ("long", "short") or len(bars) < 4:
        return None
    sig, entry = bars[-2], bars[-1]
    atr = _atr(bars) or max(_rng(entry), 1e-9)
    if trend_side == "long":
        sig_ok = _bullish_bar(sig) or (
            min(sig["open"], sig["close"]) - sig["low"] >= 1.5 * max(_body(sig), 1e-12)
        )
        if not sig_ok:
            return None
        same_dir = _bullish_bar(entry)
        break_ext = entry["close"] > sig["high"]
        recent_lo = min(b["low"] for b in bars[-8:])
        at_extreme = entry["low"] <= recent_lo + 0.35 * atr
    else:
        sig_ok = _bearish_bar(sig) or (
            sig["high"] - max(sig["open"], sig["close"]) >= 1.5 * max(_body(sig), 1e-12)
        )
        if not sig_ok:
            return None
        same_dir = _bearish_bar(entry)
        break_ext = entry["close"] < sig["low"]
        recent_hi = max(b["high"] for b in bars[-8:])
        at_extreme = entry["high"] >= recent_hi - 0.35 * atr
    ov = _overlap_ratio(sig, entry)
    strength = _bar_strength(entry)
    overs = [_overlap_ratio(bars[i], bars[i + 1]) for i in range(max(0, len(bars) - 8), len(bars) - 1)]
    strengths = [_bar_strength(bars[i]) for i in range(max(0, len(bars) - 8), len(bars))]
    med_ov = sorted(overs)[len(overs) // 2] if overs else 0.5
    med_st = sorted(strengths)[len(strengths) // 2] if strengths else 0.5
    low_overlap = ov <= med_ov
    strong = strength >= med_st
    ok = bool(low_overlap and at_extreme and strong and same_dir and break_ext)
    return {
        "name": "入场K确认",
        "text": ("入场K有效" if ok else "信号K·待确认")
        + f"（重叠{'低' if low_overlap else '高'}/强度{'够' if strong else '弱'}/{'同向破极值' if (same_dir and break_ext) else '未破或逆向'}）",
        "side": None,
        "ok": ok,
    }


def _breakout_grade(bars: list[dict[str, float]], highs: list, lows: list, atr: float) -> dict[str, Any] | None:
    """突破分级分项标注（第25条），不加总。"""
    if len(bars) < 6 or atr <= 0 or (not highs and not lows):
        return None
    last = bars[-1]
    level = None
    direction = None
    if highs and last["high"] > highs[-1][1]:
        level, direction = highs[-1][1], "up"
    elif lows and last["low"] < lows[-1][1]:
        level, direction = lows[-1][1], "down"
    if level is None or direction is None:
        return None
    if direction == "up":
        pierced = last["high"] > level
        close_out = last["close"] > level
        withdrawn = pierced and last["close"] <= level
    else:
        pierced = last["low"] < level
        close_out = last["close"] < level
        withdrawn = pierced and last["close"] >= level
    if withdrawn:
        action, action_score = "刺破", 1
    elif close_out:
        follow = False
        if len(bars) >= 3:
            prev = bars[-2]
            if direction == "up" and prev["close"] > level and last["close"] > prev["close"]:
                follow = True
            if direction == "down" and prev["close"] < level and last["close"] < prev["close"]:
                follow = True
        if follow:
            action, action_score = "跟随破", 3
        else:
            action, action_score = "收盘破", 2
    else:
        return None
    if _bar_strength(last) >= 0.7 and _rng(last) >= 0.8 * atr:
        form, form_score = "趋势K急速", 2
    else:
        form, form_score = "形式未定(通道宽窄未知)", None
    follow_bars = bars[-3:]
    ov_mean = sum(
        _overlap_ratio(follow_bars[i], follow_bars[i + 1]) for i in range(len(follow_bars) - 1)
    ) / max(1, len(follow_bars) - 1)
    same = all((_bullish_bar(b) if direction == "up" else _bearish_bar(b)) for b in follow_bars[-2:])
    if same and ov_mean < 0.35:
        follow_txt, follow_score = "同向无重叠趋势", 2
    elif not same:
        follow_txt, follow_score = "反向/犹豫", 1
    else:
        follow_txt, follow_score = "重叠非趋势", 0
    window = bars[-LOOKBACK:]
    hi = max(b["high"] for b in window)
    lo = min(b["low"] for b in window)
    pos = (last["close"] - lo) / (hi - lo) if hi > lo else 0.5
    late = (direction == "up" and pos >= 0.85) or (direction == "down" and pos <= 0.15)
    # 第109：位置分值末期−1 / 非末期0；与第25并列，不加总、不作可交易阈值
    pos_score = -1 if late else 0
    pos_txt = f"位置末期({pos_score})" if late else f"位置非末期({pos_score})"
    return {
        "name": "突破分级",
        "text": f"动作/力量栏：动作{action}({action_score})"
        + (f"；形式{form}({form_score})" if form_score is not None else f"；形式{form}")
        + f"；跟进{follow_txt}({follow_score})"
        + f"；{pos_txt}"
        + "；分项不加总·高分≠马上入场",
        "side": None,
    }


def _three_events_trend_end(
    bars: list[dict[str, float]], highs: list, lows: list, side: str | None
) -> dict[str, Any] | None:
    """门2 三件事确认（第26条）。"""
    if len(highs) < 2 or len(lows) < 2 or len(bars) < 10:
        return None
    close = bars[-1]["close"]
    # --- 上涨结束 ---
    hi_i, hi_v = highs[-1]
    prev_lows = [(i, v) for i, v in lows if i < hi_i]
    if prev_lows:
        pre_lo = prev_lows[-1][1]
        after_lows = [(i, v) for i, v in lows if i > hi_i]
        after_highs = [(i, v) for i, v in highs if i > hi_i]
        broke_pre = close < pre_lo or any(v < pre_lo for _, v in after_lows)
        if side in ("long", None) and broke_pre:
            if after_highs:
                no_new_high = after_highs[-1][1] < hi_v
            else:
                rebound_hi = max((b["high"] for b in bars[hi_i + 1 :]), default=hi_v)
                no_new_high = rebound_hi < hi_v
            broken_lows = [v for _, v in after_lows if v < pre_lo]
            new_low = False
            if len(broken_lows) >= 2 and broken_lows[-1] < broken_lows[0]:
                new_low = True
            elif len(broken_lows) >= 1 and close < broken_lows[0] and no_new_high and bars[-1]["low"] < broken_lows[0]:
                new_low = True
            if broke_pre and no_new_high and new_low:
                return {"status": "已确认", "text": "上涨结束·已确认（第26条三件事齐）", "kind": "up_end"}
            if broke_pre:
                return {"status": "未确认", "text": "上涨结束·未确认（只破前低/未齐三件）", "kind": "up_end"}
    # --- 下跌结束 ---
    lo_i, lo_v = lows[-1]
    prev_highs = [(i, v) for i, v in highs if i < lo_i]
    if prev_highs and side in ("short", None):
        pre_hi = prev_highs[-1][1]
        after_highs2 = [(i, v) for i, v in highs if i > lo_i]
        after_lows2 = [(i, v) for i, v in lows if i > lo_i]
        broke_pre_h = close > pre_hi or any(v > pre_hi for _, v in after_highs2)
        if broke_pre_h:
            if after_lows2:
                no_new_low = after_lows2[-1][1] > lo_v
            else:
                rebound_lo = min((b["low"] for b in bars[lo_i + 1 :]), default=lo_v)
                no_new_low = rebound_lo > lo_v
            broken_highs = [v for _, v in after_highs2 if v > pre_hi]
            new_high = False
            if len(broken_highs) >= 2 and broken_highs[-1] > broken_highs[0]:
                new_high = True
            elif len(broken_highs) >= 1 and close > broken_highs[0] and no_new_low and bars[-1]["high"] > broken_highs[0]:
                new_high = True
            if broke_pre_h and no_new_low and new_high:
                return {"status": "已确认", "text": "下跌结束·已确认（第26条三件事齐）", "kind": "down_end"}
            if broke_pre_h:
                return {"status": "未确认", "text": "下跌结束·未确认（只破前高/未齐三件）", "kind": "down_end"}
    return None


def _yang_through_three(bars: list[dict[str, float]], atr: float) -> dict[str, Any] | None:
    """一阳穿三线质量备注（第23条）。"""
    if len(bars) < 40 or atr <= 0:
        return None
    closes = [b["close"] for b in bars]
    e5, e10, e30 = _ema(closes, 5), _ema(closes, 10), _ema(closes, 30)
    if not e5 or e5[-1] is None or e10[-1] is None or e30[-1] is None:
        return None
    last = bars[-1]
    if not _bullish_bar(last):
        return None
    below = min(e5[-1], e10[-1], e30[-1])
    above_all = last["close"] > e5[-1] and last["close"] > e10[-1] and last["close"] > e30[-1]
    opened_below = last["open"] <= below or last["low"] <= e30[-1]
    if not (above_all and opened_below and _bar_strength(last) >= 0.55):
        return None
    highs, lows = _swings(bars[-LOOKBACK:], SWING_N)
    if len(highs) < 1 or len(lows) < 1:
        return {"name": "一阳穿三线", "text": "一阳穿EMA5/10/30（回调深度未定）·仅质量", "side": None}
    hi_i, hi_v = highs[-1]
    prev_lo = [v for i, v in lows if i < hi_i]
    if not prev_lo:
        return {"name": "一阳穿三线", "text": "一阳穿EMA5/10/30（回调深度未定）·仅质量", "side": None}
    lo_v = prev_lo[-1]
    rng = hi_v - lo_v
    if rng <= 0:
        return None
    pull_lo = min(b["low"] for b in bars[hi_i:]) if hi_i < len(bars) else last["low"]
    depth = (hi_v - pull_lo) / rng
    if depth > 0.618 + 1e-9:
        return {"name": "一阳穿三线", "text": "一阳穿EMA5/10/30但回调已破61.8%（质量不足）", "side": None}
    return {"name": "一阳穿三线", "text": f"一阳穿EMA5/10/30且回调未破61.8%（深{depth:.2f}）·仅质量", "side": None}



def _is_trend_bar(b: dict[str, float], side: str | None = None) -> bool:
    rng = _rng(b)
    if rng <= 0:
        return False
    body = _body(b)
    upper = b["high"] - max(b["open"], b["close"])
    lower = min(b["open"], b["close"]) - b["low"]
    if body / rng < 0.55:
        return False
    if upper > 0.35 * rng and lower > 0.35 * rng:
        return False
    if side == "long" and not _bullish_bar(b):
        return False
    if side == "short" and not _bearish_bar(b):
        return False
    return True


def _macd_divergence_note(chart: dict[str, Any], side: str | None, bars: list[dict[str, float]]) -> dict[str, Any] | None:
    """MACD背驰仅质量；不进门2结束判定。"""
    hist = chart.get("macd_hist") or []
    if len(hist) < 20 or len(bars) < 20:
        return None
    def val(x):
        if isinstance(x, dict):
            return float(x.get("value") or x.get("hist") or 0)
        try:
            return float(x)
        except Exception:
            return 0.0
    n = min(len(hist), len(bars), 80)
    vals = [val(x) for x in hist[-n:]]
    win = bars[-n:]
    peaks = []
    troughs = []
    for i in range(1, len(vals) - 1):
        if vals[i] >= vals[i - 1] and vals[i] >= vals[i + 1] and vals[i] > 0:
            peaks.append((i, vals[i]))
        if vals[i] <= vals[i - 1] and vals[i] <= vals[i + 1] and vals[i] < 0:
            troughs.append((i, vals[i]))
    if side == "long" and len(peaks) >= 2:
        i1, v1 = peaks[-2]
        i2, v2 = peaks[-1]
        if win[i2]["high"] > win[i1]["high"] and v2 < v1:
            return {"name": "MACD背驰", "text": "MACD背驰·趋势可能末期（价高MACD峰不抬；末期≠反转）", "side": None}
    if side == "short" and len(troughs) >= 2:
        i1, v1 = troughs[-2]
        i2, v2 = troughs[-1]
        if win[i2]["low"] < win[i1]["low"] and v2 > v1:
            return {"name": "MACD背驰", "text": "MACD背驰·趋势可能末期（价低MACD谷抬；末期≠反转）", "side": None}
    return None


def _strength_notes(bars: list[dict[str, float]], side: str | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if len(bars) < 20:
        return out
    win = bars[-20:]
    n_trend = sum(1 for b in win if _is_trend_bar(b, side if side in ("long", "short") else None))
    out.append({"name": "K线强弱·趋势K数", "text": f"近20根趋势K约{n_trend}根（分项不加总）", "side": None})
    mid = len(win) // 2
    m1 = abs(win[mid - 1]["close"] - win[0]["open"])
    m2 = abs(win[-1]["close"] - win[mid]["open"])
    if m1 > 1e-12:
        if m2 > m1 * 1.2:
            slope = "斜率变陡·力量加强"
        elif m2 < m1 * 0.6:
            slope = "斜率变平·可能衰竭"
        else:
            slope = "斜率大致稳定"
        out.append({"name": "K线强弱·斜率", "text": slope + "（分项不加总）", "side": None})
    return out


def _detect_ema20_pullback(
    bars: list[dict[str, float]], trend_side: str | None, atr: float, in_zone: bool
) -> dict[str, Any] | None:
    if trend_side != "long" or len(bars) < 40 or atr <= 0:
        return None
    closes = [b["close"] for b in bars]
    e20 = _ema(closes, 20)
    if not e20 or e20[-1] is None:
        return None
    untouched = True
    start = len(bars) - 22
    end = len(bars) - 2
    if start < 0:
        return None
    for i in range(start, end):
        if e20[i] is None:
            untouched = False
            break
        b = bars[i]
        if b["low"] <= e20[i] <= b["high"]:
            untouched = False
            break
    if not untouched:
        return None
    highs, lows = _swings(bars[-LOOKBACK:], SWING_N)
    if len(highs) < 1 or len(lows) < 1:
        return None
    hi_i, hi_v = highs[-1]
    prev_lo = [v for i, v in lows if i < hi_i]
    if not prev_lo:
        return None
    lo_v = prev_lo[-1]
    rng = hi_v - lo_v
    if rng <= 0:
        return None
    pull_lo = min(b["low"] for b in bars[max(hi_i, 0):]) if hi_i < len(bars) else bars[-1]["low"]
    if (hi_v - pull_lo) / rng > 0.618 + 1e-9:
        return None
    last = bars[-1]
    ema = float(e20[-1])
    near = False
    for i in range(len(bars) - 4, len(bars)):
        if i < 0 or e20[i] is None:
            continue
        b = bars[i]
        ev = float(e20[i])
        if abs(b["low"] - ev) <= 0.35 * atr or (b["low"] < ev and b["close"] > ev):
            near = True
            break
    if not near:
        return None
    bull = any(p["side"] == "long" for p in _classic_patterns(bars)) or (
        min(last["open"], last["close"]) - last["low"] >= 1.6 * max(_body(last), 1e-12)
    )
    name = "回踩EMA20+转折K" if bull else "回踩EMA20·待转折K"
    if not in_zone:
        return {"name": name + "（质量待结构确认）", "side": "long", "quality_only": True}
    return {"name": name, "side": "long"}


def _signal_plus_trend_k(bars: list[dict[str, float]], trend_side: str | None) -> dict[str, Any] | None:
    if trend_side not in ("long", "short") or len(bars) < 4:
        return None
    sig, conf = bars[-2], bars[-1]
    if trend_side == "long":
        sig_ok = _bullish_bar(sig) or (min(sig["open"], sig["close"]) - sig["low"] >= 1.5 * max(_body(sig), 1e-12))
        if not sig_ok:
            return None
        if not (_is_trend_bar(conf, "long") or _bullish_bar(conf)):
            return None
        inside = conf["high"] <= sig["high"] and conf["low"] >= sig["low"]
        broke = conf["close"] > sig["high"]
    else:
        sig_ok = _bearish_bar(sig) or (sig["high"] - max(sig["open"], sig["close"]) >= 1.5 * max(_body(sig), 1e-12))
        if not sig_ok:
            return None
        if not (_is_trend_bar(conf, "short") or _bearish_bar(conf)):
            return None
        inside = conf["high"] <= sig["high"] and conf["low"] >= sig["low"]
        broke = conf["close"] < sig["low"]
    name = "信号K+趋势K确认"
    conflict = False
    if inside and not broke:
        name = "信号K+趋势K确认（内包·有分歧22破极值vs31内包）"
        conflict = True
    elif broke:
        name = "信号K+趋势K确认（破极值）"
    return {"name": name, "side": trend_side, "conflict_22_31": conflict}


def _structure_three_questions(bars: list[dict[str, float]], highs: list, lows: list, side: str | None) -> dict[str, Any] | None:
    """结构三问展示（第35条）；不把破低点单独升为反转确认。"""
    if len(bars) < 10 or not highs or not lows:
        return None
    close = bars[-1]["close"]
    parts = []
    # I 低点结构
    if side == "long" and lows:
        broke = close < lows[-1][1]
        parts.append("低点结构" + ("已破" if broke else "未破"))
    elif side == "short" and highs:
        broke = close > highs[-1][1]
        parts.append("高点结构" + ("已破" if broke else "未破"))
    else:
        parts.append("结构侧未定")
    # II 节奏：近5根平均实体 vs 前15根
    if len(bars) >= 20:
        def avg_body(xs):
            return sum(_body(b) for b in xs) / max(1, len(xs))
        a1 = avg_body(bars[-20:-5])
        a2 = avg_body(bars[-5:])
        if a1 > 1e-12:
            if a2 > a1 * 1.4:
                parts.append("节奏偏快")
            elif a2 < a1 * 0.7:
                parts.append("节奏偏慢")
            else:
                parts.append("节奏中性")
    # III 防守位：用创造高点的低点 / 前低 并列提示
    if side == "long" and highs and lows:
        hi_i, _ = highs[-1]
        creators = [lv for li, lv in lows if li < hi_i]
        if creators:
            def_lo = creators[-1]
            parts.append("防守位(前低)附近" if abs(close - def_lo) <= 0.4 * (_atr(bars) or 1) else (
                "已跌破防守位(前低)" if close < def_lo else "距防守位仍远"))
    return {"name": "结构三问", "text": "结构三问：" + "；".join(parts) + "（不单独确认反转）", "side": None}


def _defense_line_notes(bars: list[dict[str, float]], highs: list, lows: list, side: str | None) -> list[dict[str, Any]]:
    """最后防守位两种画法并列（第40条），不默认偏好。"""
    out = []
    if not bars or side not in ("long", "short"):
        return out
    close = bars[-1]["close"]
    atr = _atr(bars) or 0
    # 方法2：极值高/低点对应前低/前高
    if side == "long" and highs and lows:
        hi_i, _ = highs[-1]
        creators = [lv for li, lv in lows if li < hi_i]
        if creators:
            lv = creators[-1]
            st = "已跌破" if close < lv else ("附近" if atr and abs(close - lv) <= 0.35 * atr else "上方")
            out.append({"name": "防守位·画法2", "text": f"极值高点对应前低={lv:.6g}（{st}）；跌破即离场纪律·与门2确认分层", "side": None})
    if side == "short" and lows and highs:
        lo_i, _ = lows[-1]
        creators = [hv for hi, hv in highs if hi < lo_i]
        if creators:
            hv = creators[-1]
            st = "已升破" if close > hv else ("附近" if atr and abs(close - hv) <= 0.35 * atr else "下方")
            out.append({"name": "防守位·画法2", "text": f"极值低点对应前高={hv:.6g}（{st}）", "side": None})
    # 方法1：密集成交区近似——近LOOKBACK用ATR箱体停留最多的价位带中点
    if atr > 0 and len(bars) >= 40:
        win = bars[-LOOKBACK:]
        lo = min(b["low"] for b in win)
        hi = max(b["high"] for b in win)
        if hi > lo:
            bins = 12
            step = (hi - lo) / bins
            counts = [0] * bins
            for b in win:
                mid = (b["high"] + b["low"]) / 2
                bi = min(bins - 1, max(0, int((mid - lo) / step)))
                counts[bi] += 1
            bi = max(range(bins), key=lambda i: counts[i])
            band_mid = lo + (bi + 0.5) * step
            # 反向极值：多单用该带下沿
            edge = lo + bi * step if side == "long" else lo + (bi + 1) * step
            out.append({"name": "防守位·画法1", "text": f"最大密集成交带反向侧≈{edge:.6g}（与画法2并列，不默认偏好）", "side": None})
    return out


def _fib_dual_zone_note(bars: list[dict[str, float]], side: str | None) -> dict[str, Any] | None:
    """斐波那契三区间并列（0.382–0.618 / 0.5–0.618 / 0.705–0.79）。第118批增量。"""
    if side != "long" or len(bars) < 30:
        return None
    highs, lows = _swings(bars[-LOOKBACK:], SWING_N)
    if len(highs) < 1 or len(lows) < 1:
        return None
    hi_i, hi_v = highs[-1]
    prev = [v for i, v in lows if i < hi_i]
    if not prev:
        return None
    lo_v = prev[-1]
    rng = hi_v - lo_v
    if rng <= 0:
        return None
    price = bars[-1]["close"]
    depth = (hi_v - price) / rng
    tags = []
    if 0.382 - 0.03 <= depth <= 0.618 + 0.03:
        tags.append("落入0.382–0.618")
    if 0.5 - 0.03 <= depth <= 0.618 + 0.03:
        tags.append("落入0.5–0.618")
    if 0.705 - 0.03 <= depth <= 0.79 + 0.03:
        tags.append("落入0.705–0.79")
    base = "关键区并列0.382–0.618与0.5–0.618与0.705–0.79（不揉合；区域≠反转仍等信号）"
    if not tags:
        return {"name": "斐波那契三区间", "text": f"回调深{depth:.2f}；{base}（未落入）", "side": None}
    return {"name": "斐波那契三区间", "text": f"回调深{depth:.2f}；{'；'.join(tags)}；{base}", "side": None}


def _level_touch_resonance(bars: list[dict[str, float]], chart: dict[str, Any], atr: float) -> dict[str, Any] | None:
    """门3接触次数建议≥3（第53/56）。"""
    if atr <= 0 or len(bars) < 20:
        return None
    levels = []
    for z in (chart.get("levels") or chart.get("sr") or []):
        if isinstance(z, dict) and ("price" in z or "mid" in z):
            levels.append(float(z.get("price") or z.get("mid")))
    # fallback: swing highs/lows
    highs, lows = _swings(bars[-LOOKBACK:], SWING_N)
    for _, v in highs[-4:]:
        levels.append(v)
    for _, v in lows[-4:]:
        levels.append(v)
    if not levels:
        return None
    best = None
    for lv in levels:
        touches = 0
        for b in bars[-80:]:
            if abs(b["low"] - lv) <= 0.25 * atr or abs(b["high"] - lv) <= 0.25 * atr or (b["low"] <= lv <= b["high"]):
                touches += 1
        if best is None or touches > best[0]:
            best = (touches, lv)
    if not best:
        return None
    touches, lv = best
    ok = touches >= 3
    return {"name": "门3接触共振", "text": f"近端水平≈{lv:.6g}接触约{touches}次（建议≥3{'·达标' if ok else '·不足'}；实体优先口径展示）", "side": None}


def _weak_momentum_notes(bars: list[dict[str, float]], side: str | None) -> list[dict[str, Any]]:
    """弱动能三点分项（第58）。"""
    out = []
    if len(bars) < 20 or side not in ("long", "short"):
        return out
    win = bars[-20:]
    if side == "long":
        with_trend = sum(1 for b in win if _bullish_bar(b))
        against = sum(1 for b in win if _bearish_bar(b))
    else:
        with_trend = sum(1 for b in win if _bearish_bar(b))
        against = sum(1 for b in win if _bullish_bar(b))
    out.append({"name": "弱动能·反向占比", "text": f"近20根反向K约{against}、顺势约{with_trend}（分项不加总）", "side": None})
    bodies = [_body(b) for b in win]
    med = sorted(bodies)[len(bodies)//2] if bodies else 0
    small = sum(1 for x in bodies if x < 0.55 * med) if med > 0 else 0
    out.append({"name": "弱动能·力度", "text": f"近20根偏小实体约{small}根（分项不加总）", "side": None})
    # 有效回撤粗计：逆向突破前一根极值次数
    pulls = 0
    for i in range(1, len(win)):
        if side == "long" and win[i]["close"] < win[i-1]["low"]:
            pulls += 1
        if side == "short" and win[i]["close"] > win[i-1]["high"]:
            pulls += 1
    out.append({"name": "弱动能·有效回撤", "text": f"近20根有效回撤约{pulls}次（回撤内SMS≠第48结束SMS；分项不加总）", "side": None})
    return out


def _callback_type_conflict_note(pullback_class: str | None) -> dict[str, Any] | None:
    """回调类型三口径并列（45/51/32）。"""
    if not pullback_class:
        return None
    if pullback_class == "简单":
        return {"name": "回调类型口径", "text": "简单回调：第51条DD要求简单；第45条不做a段反转；第32条可配高1——三口径并列不选边", "side": None}
    if pullback_class == "复杂":
        return {"name": "回调类型口径", "text": "复杂回调：第45条允许等复杂终结后入场；第51条DD要求简单→同层有分歧；第32条可配高2——并列不选边", "side": None}
    return {"name": "回调类型口径", "text": "回调类型未定；第45/51/32三口径并列不选边", "side": None}


def _sma(vals: list[float], n: int) -> float | None:
    if len(vals) < n or n <= 0:
        return None
    return sum(vals[-n:]) / n


def _overlap_ratio(a: dict[str, float], b: dict[str, float]) -> float:
    lo = max(float(a["low"]), float(b["low"]))
    hi = min(float(a["high"]), float(b["high"]))
    if hi <= lo:
        return 0.0
    ra = max(1e-12, float(a["high"]) - float(a["low"]))
    rb = max(1e-12, float(b["high"]) - float(b["low"]))
    return (hi - lo) / min(ra, rb)


def _fractal_strength_notes(bars: list[dict[str, float]]) -> list[dict[str, Any]]:
    """第61条：分型强弱三项分项，不合成。"""
    if len(bars) < 5:
        return []
    a, b, c = bars[-3], bars[-2], bars[-1]
    kind = None
    if float(b["high"]) > float(a["high"]) and float(b["high"]) > float(c["high"]) and float(b["low"]) > float(a["low"]) and float(b["low"]) > float(c["low"]):
        kind = "顶分型"
    elif float(b["low"]) < float(a["low"]) and float(b["low"]) < float(c["low"]) and float(b["high"]) < float(a["high"]) and float(b["high"]) < float(c["high"]):
        kind = "底分型"
    else:
        # also allow classic mid extreme only (第24几何)
        if float(b["high"]) >= float(a["high"]) and float(b["high"]) >= float(c["high"]) and float(b["high"]) > float(a["high"]) and float(b["high"]) > float(c["high"]):
            kind = "顶分型"
        elif float(b["low"]) <= float(a["low"]) and float(b["low"]) <= float(c["low"]) and float(b["low"]) < float(a["low"]) and float(b["low"]) < float(c["low"]):
            kind = "底分型"
        else:
            return []
    out = []
    ov = max(_overlap_ratio(a, b), _overlap_ratio(b, c), _overlap_ratio(a, c))
    if ov >= 0.55:
        out.append({"name": "分型·包含", "text": f"{kind}：重叠度偏高≈{ov:.2f}（偏弱/易中继；重叠高底分型勿单独进）", "side": None})
    else:
        out.append({"name": "分型·包含", "text": f"{kind}：重叠度不高≈{ov:.2f}", "side": None})
    bodies = [_body(a), _body(b), _body(c)]
    med = sorted(bodies)[1]
    strong = med > 0 and _body(b) >= 0.85 * max(bodies) and ov < 0.55
    out.append({"name": "分型·力度", "text": f"{kind}：力度{'偏强' if strong else '偏弱/示意'}（分项不加总）", "side": None})
    if kind == "底分型":
        br = float(c["high"]) > float(a["high"]) or float(c["close"]) > float(a["high"])
        out.append({"name": "分型·突破", "text": f"底分型第3根{'已破' if br else '未破'}第1根高（突破项）", "side": None})
    else:
        br = float(c["low"]) < float(a["low"]) or float(c["close"]) < float(a["low"])
        out.append({"name": "分型·突破", "text": f"顶分型第3根{'已破' if br else '未破'}第1根低（突破项）", "side": None})
    closes = [float(x["close"]) for x in bars]
    ma5 = _sma(closes[:-1] + [float(c["close"])], 5)
    if ma5 is not None:
        if kind == "底分型":
            out.append({"name": "分型·5日MA", "text": f"第3根相对5日MA/SMA{'上方' if float(c['close']) > ma5 else '下方'}（仅参考，不用EMA）", "side": None})
        else:
            out.append({"name": "分型·5日MA", "text": f"第3根相对5日MA/SMA{'下方' if float(c['close']) < ma5 else '上方'}（仅参考，不用EMA）", "side": None})
    out.append({"name": "分型备注", "text": f"{kind}≠反转确认，须落在关键区内", "side": None})
    return out


def _mid_structure_notes(bars: list[dict[str, float]], side: str | None) -> list[dict[str, Any]]:
    """第63条：中期结构升级/击穿离场备注；不升门2反转。"""
    if len(bars) < 30 or side not in ("long", "short"):
        return []
    work = bars[-LOOKBACK:]
    # short-term isolated pivots (3-bar, both high&low extreme)
    sh, sl = [], []
    for i in range(1, len(work) - 1):
        a, b, c = work[i - 1], work[i], work[i + 1]
        # ignore inside bar mid: if b inside a, skip
        if float(b["high"]) <= float(a["high"]) and float(b["low"]) >= float(a["low"]):
            continue
        if float(b["high"]) > float(a["high"]) and float(b["high"]) > float(c["high"]) and float(b["low"]) > float(a["low"]) and float(b["low"]) > float(c["low"]):
            sh.append((i, float(b["high"])))
        if float(b["low"]) < float(a["low"]) and float(b["low"]) < float(c["low"]) and float(b["high"]) < float(a["high"]) and float(b["high"]) < float(c["high"]):
            sl.append((i, float(b["low"])))
    out = []
    close = float(work[-1]["close"])
    # define-trend hint
    if side == "long" and sh and sl:
        last_hi = sh[-1][1]
        prev_hi = sh[-2][1] if len(sh) >= 2 else None
        last_lo = sl[-1][1]
        start = sl[0][1]
        bits = []
        if prev_hi is not None and last_hi > prev_hi and last_lo > start:
            bits.append("HH+HL雏形可见")
        if close < start:
            bits.append("回调或已破起涨点附近")
        else:
            bits.append("未明显跌破起涨点")
        out.append({"name": "趋势定义备注", "text": "定义趋势备注：" + "；".join(bits) + "（未定义则勿作顺势依据）", "side": None})
    # mid high upgrade: short hi whose creating short lo is broken
    mid_hi = None
    mid_lo = None
    for hi_i, hi_v in sh:
        creators = [lv for li, lv in sl if li < hi_i]
        if not creators:
            continue
        c_lo = creators[-1]
        # later bars break that short low
        later = work[hi_i + 1 :]
        if any(float(x["low"]) < c_lo for x in later):
            mid_hi = hi_v
    if mid_hi is not None:
        out.append({"name": "中期高点", "text": f"中期高点候选≈{mid_hi:.6g}（创造该短期高点的短期低点已被突破·升级）", "side": None})
        # mid low: when mid high broken upward, corresponding low upgrades
        if any(float(x["close"]) > mid_hi for x in work[-8:]):
            # corresponding low ~ last short low before mid hi
            cands = [lv for li, lv in sl if True]
            if cands:
                mid_lo = cands[-1]
                out.append({"name": "中期低点", "text": f"中期低点候选≈{mid_lo:.6g}（中期高点向上突破后对应低点升级）", "side": None})
    # pierce note
    line = mid_lo if side == "long" else mid_hi
    if line is not None:
        if side == "long" and close < line:
            out.append({"name": "中期结构击穿", "text": "中期结构线疑似被击穿→离场备注；不升成门2反转确认（与第26条三件事并列不选边）", "side": None})
        elif side == "short" and mid_hi is not None and close > mid_hi:
            out.append({"name": "中期结构击穿", "text": "中期结构线疑似被击穿→离场备注；不升成门2反转确认（与第26条三件事并列不选边）", "side": None})
        elif side == "long" and mid_lo is not None:
            out.append({"name": "中期结构线", "text": f"中期防守参考≈{mid_lo:.6g}（击穿仅离场备注）", "side": None})
    return out


def _buy3_candidate_notes(bars: list[dict[str, float]], side: str | None, atr: float) -> list[dict[str, Any]]:
    """第64条：3买候选启发式，不新画中枢几何；两模型并列。"""
    if side != "long" or len(bars) < 40 or atr <= 0:
        return []
    work = bars[-LOOKBACK:]
    # heuristic consolidation band: densest price band mid as "中枢" proxy — label as 启发式
    lo = min(float(b["low"]) for b in work[-60:])
    hi = max(float(b["high"]) for b in work[-60:])
    if hi <= lo:
        return []
    bins = 10
    step = (hi - lo) / bins
    counts = [0] * bins
    for b in work[-60:]:
        mid = (float(b["high"]) + float(b["low"])) / 2
        bi = min(bins - 1, max(0, int((mid - lo) / step)))
        counts[bi] += 1
    bi = max(range(bins), key=lambda i: counts[i])
    band_lo = lo + bi * step
    band_hi = lo + (bi + 1) * step
    close = float(work[-1]["close"])
    out = []
    # left after upward leave: recent swing went above band_hi then pullback
    left = False
    for b in work[-30:-5]:
        if float(b["high"]) > band_hi + 0.15 * atr:
            left = True
            break
    pullback_ok = left and float(work[-1]["low"]) >= band_hi - 0.05 * atr
    if pullback_ok:
        out.append({"name": "3买候选·启发式", "text": f"启发式中枢上沿≈{band_hi:.6g}：向上离开后回抽低点未明显跌破上沿（非几何中枢，两模型并列展示）", "side": None})
        # model1 divergence proxy: recent down swing body sum vs prior up
        up = sum(_body(b) for b in work[-20:-10] if _bullish_bar(b))
        down = sum(_body(b) for b in work[-10:] if _bearish_bar(b))
        if up > 1e-12 and down < 0.7 * up:
            out.append({"name": "3买·模型一", "text": "模型一备注：离开段力度偏弱（b<a示意）→3买可能不成立；与模型二并列不默认", "side": None})
        else:
            out.append({"name": "3买·模型一", "text": "模型一：回抽未进中枢启发式带；未见明显b<a背驰示意", "side": None})
        out.append({"name": "3买·模型二", "text": "模型二并列：突破左侧密集带后的回调结束点亦可作右侧3买候选（不默认AI偏好）", "side": None})
    # 15m-style confirm already covered by isolated twice; add note when that tag present later
    out.append({"name": "3买纪律", "text": "新手严禁1买、只做右侧3买；不新画中枢几何；止损金K底与多头趋势K不认定同一根", "side": None})
    return out


def _volume_effort_notes(bars: list[dict[str, float]]) -> list[dict[str, Any]]:
    """第59条量价四组合。"""
    if len(bars) < 25:
        return []
    vols = [float(b.get("volume") or 0) for b in bars[-20:]]
    if sum(vols) <= 0:
        return [{"name": "量价", "text": "无成交量数据，量价四组合跳过", "side": None}]
    v_med = sorted(vols)[len(vols) // 2] or 1.0
    b = bars[-1]
    vol = float(b.get("volume") or 0)
    rng = float(b["high"]) - float(b["low"])
    ranges = [float(x["high"]) - float(x["low"]) for x in bars[-20:]]
    r_med = sorted(ranges)[len(ranges) // 2] or 1e-12
    effort = vol >= 1.3 * v_med
    result = rng >= 1.3 * r_med
    if effort and result:
        return [{"name": "量价确认", "text": "有努力有结果（量价确认）", "side": None}]
    if (not effort) and (not result):
        return [{"name": "量价确认", "text": "无努力无结果（量价确认）", "side": None}]
    if effort and not result:
        return [{"name": "量价异常", "text": "有努力没结果（异常警示，不单独开平仓）", "side": None}]
    return [{"name": "量价异常", "text": "无努力有结果（异常警示，不单独开平仓）", "side": None}]


def _momentum_efficiency_note(bars: list[dict[str, float]], side: str | None) -> dict[str, Any] | None:
    """第54条动能：绝对时间推进效率，无阈值不打分。"""
    if side not in ("long", "short") or len(bars) < 20:
        return None
    win = bars[-20:]
    net = float(win[-1]["close"]) - float(win[0]["open"])
    if side == "short":
        net = -net
    path = sum(abs(float(b["close"]) - float(b["open"])) for b in win) or 1e-12
    eff = net / path
    return {"name": "动能备注", "text": f"动能·绝对时间推进效率示意≈{eff:.2f}（无阈值不打分；不替换第58弱动能三点）", "side": None}


def _rule123_notes(bars: list[dict[str, float]], side: str | None, atr: float) -> list[dict[str, Any]]:
    """第73条123法则候选；与第26/48并列不标分歧。"""
    if len(bars) < 40 or atr <= 0:
        return []
    work = bars[-LOOKBACK:]
    highs, lows = _swings(work, SWING_N)
    out = []
    close = float(work[-1]["close"])
    # heuristic descending trendline: last two swing highs
    if len(highs) >= 2:
        (i1, h1), (i2, h2) = highs[-2], highs[-1]
        if i2 > i1 and h2 < h1:
            # line value at end
            slope = (h2 - h1) / max(1, i2 - i1)
            line = h2 + slope * (len(work) - 1 - i2)
            broke_line = close > line + 0.05 * atr
            # prior low
            prev_lows = [v for i, v in lows if i < i2]
            hold_low = True
            if prev_lows:
                pl = prev_lows[-1]
                hold_low = min(float(b["low"]) for b in work[i2:]) >= pl - 0.15 * atr
            # break prior high after line break
            prior_hi = h2
            broke_hi = close > prior_hi
            if broke_line and hold_low and broke_hi:
                out.append({"name": "123候选", "text": "看涨123候选：已破下降趋势线示意 + 未破前低 + 突破前高（破前低须在破线后；与第26/48并列）", "side": "long"})
            elif broke_line and not (hold_low and broke_hi):
                out.append({"name": "123预警", "text": "仅破下降趋势线示意=预警非确认", "side": None})
    if len(lows) >= 2:
        (i1, l1), (i2, l2) = lows[-2], lows[-1]
        if i2 > i1 and l2 > l1:
            slope = (l2 - l1) / max(1, i2 - i1)
            line = l2 + slope * (len(work) - 1 - i2)
            broke_line = close < line - 0.05 * atr
            prev_highs = [v for i, v in highs if i < i2]
            hold_hi = True
            if prev_highs:
                ph = prev_highs[-1]
                hold_hi = max(float(b["high"]) for b in work[i2:]) <= ph + 0.15 * atr
            prior_lo = l2
            broke_lo = close < prior_lo
            if broke_line and hold_hi and broke_lo:
                out.append({"name": "123候选", "text": "看跌123候选：已破上升趋势线示意 + 未破前高 + 突破前低（并列不标分歧）", "side": "short"})
            elif broke_line:
                out.append({"name": "123预警", "text": "仅破上升趋势线示意=预警非确认", "side": None})
    # door4 hint: engulf after
    if out and any(n.get("name") == "123候选" for n in out):
        a, b = work[-2], work[-1]
        if _bullish_bar(b) and float(b["close"]) > float(a["high"]) and float(b["open"]) <= float(a["close"]):
            out.append({"name": "123·金K", "text": "123后见实体突破/吞没示意（止损展示：吞没底极值）", "side": "long"})
        elif _bearish_bar(b) and float(b["close"]) < float(a["low"]) and float(b["open"]) >= float(a["close"]):
            out.append({"name": "123·金K", "text": "123后见看跌吞没示意", "side": "short"})
    if side:
        out.append({"name": "反转带周期", "text": f"反转/123标注周期=本图；小周期反转在大周期可能只是回调，不升级（第85）", "side": None})
    return out


def _detect_2b_geometry(bars: list[dict[str, float]], atr: float) -> dict[str, Any] | None:
    """第74条2B几何补全。"""
    if len(bars) < 8 or atr <= 0:
        return None
    m = _atr_mults()
    work = bars[-12:]
    # bottom 2B: pierce below prior swing low then reclaim and break the high that created that low
    highs, lows = _swings(work, 2)
    if lows:
        li, lv = lows[-1]
        # fake break after
        for j in range(li + 1, len(work)):
            if float(work[j]["low"]) < lv - m["fake_break_geom"] * atr:
                # reclaim
                if float(work[-1]["close"]) > lv:
                    creators = [hv for hi, hv in highs if hi < li]
                    if creators and float(work[-1]["close"]) > creators[-1]:
                        return {"name": "2B底几何", "text": "底2B几何示意：刺破前低后收回并破创造低点的高点；征兆≠确认（级别/末期/区间质量另看）", "side": "long"}
                break
    if highs:
        hi, hv = highs[-1]
        for j in range(hi + 1, len(work)):
            if float(work[j]["high"]) > hv + m["fake_break_geom"] * atr:
                if float(work[-1]["close"]) < hv:
                    creators = [lv for li, lv in lows if li < hi]
                    if creators and float(work[-1]["close"]) < creators[-1]:
                        return {"name": "2B顶几何", "text": "顶2B几何示意：刺破前高后收回并破创造高点的低点；征兆≠确认", "side": "short"}
                break
    return None


def _imbalance_notes(bars: list[dict[str, float]]) -> list[dict[str, Any]]:
    """第76条失衡区未填补/已填补。"""
    if len(bars) < 6:
        return []
    out = []
    # scan last few triplets
    for i in range(max(2, len(bars) - 30), len(bars) - 1):
        a, b, c = bars[i - 2], bars[i - 1], bars[i]
        # bullish imbalance: a.high < c.low
        if float(a["high"]) < float(c["low"]):
            gap_lo, gap_hi = float(a["high"]), float(c["low"])
            filled = any(float(x["low"]) <= gap_lo for x in bars[i + 1 :])
            out.append({"name": "失衡区", "text": f"多头失衡{gap_lo:.6g}-{gap_hi:.6g}（{'已填补' if filled else '未填补'}；FVG定义候选）", "side": None})
            break
        if float(a["low"]) > float(c["high"]):
            gap_hi, gap_lo = float(a["low"]), float(c["high"])
            filled = any(float(x["high"]) >= gap_hi for x in bars[i + 1 :])
            out.append({"name": "失衡区", "text": f"空头失衡{gap_lo:.6g}-{gap_hi:.6g}（{'已填补' if filled else '未填补'}；FVG定义候选）", "side": None})
            break
    return out[-1:] if out else []


def _isolated_hold_notes(bars: list[dict[str, float]], atr: float) -> list[dict[str, Any]]:
    """第78条孤立点真破持仓备注；不自动平仓。"""
    if len(bars) < 10 or atr <= 0:
        return []
    work = bars[-LOOKBACK:]
    out = []
    # last isolated high/low
    for i in range(len(work) - 4, 2, -1):
        a, b, c = work[i - 1], work[i], work[i + 1]
        if float(b["high"]) > float(a["high"]) and float(b["high"]) > float(c["high"]) and float(b["low"]) > float(a["low"]) and float(b["low"]) > float(c["low"]):
            # true break = close above
            if float(work[-1]["close"]) > float(b["high"]):
                out.append({"name": "孤立点持仓", "text": f"收盘实体真破孤立高点≈{float(b['high']):.6g}→继续持备注（只看主趋势支点；不自动平仓）", "side": None})
            break
    for i in range(len(work) - 4, 2, -1):
        a, b, c = work[i - 1], work[i], work[i + 1]
        if float(b["low"]) < float(a["low"]) and float(b["low"]) < float(c["low"]) and float(b["high"]) < float(a["high"]) and float(b["high"]) < float(c["high"]):
            if float(work[-1]["close"]) < float(b["low"]):
                out.append({"name": "孤立点清仓备注", "text": f"收盘实体真破孤立低点≈{float(b['low']):.6g}→清仓备注（不自动平仓）", "side": None})
            else:
                # doji wash?
                last = work[-1]
                body = _body(last)
                rng = float(last["high"]) - float(last["low"]) or 1e-12
                if body / rng < 0.25 and float(last["close"]) >= float(b["low"]):
                    out.append({"name": "孤立点洗盘", "text": "未真破孤立低+十字星示意→洗盘继续持备注", "side": None})
            break
    return out


def _supply_test_notes(bars: list[dict[str, float]]) -> list[dict[str, Any]]:
    """第80供给测试四情况；与第59分歧分别标注。"""
    if len(bars) < 25:
        return []
    b = bars[-1]
    vols = [float(x.get("volume") or 0) for x in bars[-20:]]
    if sum(vols) <= 0:
        return []
    v_med = sorted(vols)[len(vols) // 2] or 1.0
    vol = float(b.get("volume") or 0)
    high_vol = vol >= 1.3 * v_med
    low_vol = vol <= 0.7 * v_med
    out = []
    if _bearish_bar(b):
        rng = float(b["high"]) - float(b["low"]) or 1e-12
        big = _body(b) >= 0.6 * rng
        if big and high_vol:
            out.append({"name": "供给测试", "text": "大阴+高量：第80供给测试·异常2（威胁上涨）", "side": None})
            out.append({"name": "量价口径分歧", "text": "同根：第59量价匹配·确认 vs 第80供给测试·异常——分别标注不合成不选边", "side": None})
        elif big and low_vol:
            out.append({"name": "供给测试", "text": "大阴+低量：第80供给测试·确认2（供给不足）", "side": None})
            out.append({"name": "量价口径分歧", "text": "同根：第59量价匹配·异常 vs 第80供给测试·确认——分别标注不合成不选边", "side": None})
        elif (not big) and high_vol:
            out.append({"name": "供给测试", "text": "小阴/十字+高量：供给测试情况3示意", "side": None})
        elif (not big) and low_vol:
            out.append({"name": "供给测试", "text": "小阴+低量：供给测试情况4示意", "side": None})
    return out


def _buy2_candidate_notes(bars: list[dict[str, float]], side: str | None, atr: float) -> list[dict[str, Any]]:
    """第86条2买/类2买启发式；与3买并列。周期层数分歧只在RULES/看板点名，不每条升格有分歧。"""
    out: list[dict[str, Any]] = []
    if side != "long" or len(bars) < 40 or atr <= 0:
        return out
    work = bars[-LOOKBACK:]
    # heuristic: leave a dense band then pullback holds above mid
    lo = min(float(b["low"]) for b in work[-50:])
    hi = max(float(b["high"]) for b in work[-50:])
    if hi <= lo:
        return out
    mid = (lo + hi) / 2
    left = any(float(b["high"]) > mid + 0.5 * atr for b in work[-25:-5])
    if left and float(work[-1]["low"]) >= mid - 0.1 * atr:
        out.append({"name": "2买/类2买候选", "text": "启发式2买/类2买：离开密集中枢示意后回抽未破中轴（与第64的3买并列；不新画中枢；只做多不采纳）。门1两周期vs三层见RULES/看板，不改已锁周期", "side": None})
    return out


def _piercing_notes(bars: list[dict[str, float]]) -> list[dict[str, Any]]:
    """第84刺透：收盘扎进前阴实体一半以上。"""
    if len(bars) < 2:
        return []
    a, b = bars[-2], bars[-1]
    if not (_bearish_bar(a) and _bullish_bar(b)):
        return []
    a_body_mid = (float(a["open"]) + float(a["close"])) / 2
    if float(b["close"]) >= a_body_mid and float(b["open"]) < float(a["close"]):
        return [{"name": "刺透", "text": "刺透示意：收盘扎进前阴实体一半以上（须在关键区；吞没可多根延伸）", "side": "long"}]
    return []


def _simple_callback_four_notes(pullback_class: str | None) -> list[dict[str, Any]]:
    """第75简单回调四条件备注；加入45/51来源。"""
    if pullback_class == "简单":
        return [{"name": "简单回调四条件", "text": "第75：简单回调须满足四必要条件（含头两次回调、无逆势力量等）·与第45复杂过滤/第51DD简单要求并列来源，不选边", "side": None}]
    if pullback_class == "复杂":
        return [{"name": "简单回调四条件", "text": "回调判复杂：第75列简单回调陷阱场景；与第45/51并列不选边", "side": None}]
    return []


def _is_pinbar_name(name: str) -> bool:
    return "Pinbar" in name or "锤形" in name or "流星" in name


def _pinbar_three_conditions(
    bars: list[dict[str, float]],
    trend_side: str | None,
    in_zone: bool,
    atr: float,
    active_zone: dict[str, Any] | None,
) -> dict[str, Any]:
    """第92条 Pinbar 三条件分项；complete 才允许 Pinbar 升 found。"""
    out: dict[str, Any] = {"complete": False, "notes": [], "missing": []}
    if len(bars) < 8 or atr <= 0:
        return out
    # find pinbar bar: last or second last
    pin_i = None
    pin_side = None
    for i in range(len(bars) - 1, max(len(bars) - 4, 1), -1):
        b = bars[i]
        body = _body(b)
        upper = float(b["high"]) - max(float(b["open"]), float(b["close"]))
        lower = min(float(b["open"]), float(b["close"])) - float(b["low"])
        rng = _rng(b) or 1e-12
        if lower >= 2 * body and lower >= 0.6 * rng and upper <= 0.15 * rng:
            pin_i, pin_side = i, "long"
            break
        if upper >= 2 * body and upper >= 0.6 * rng and lower <= 0.15 * rng:
            pin_i, pin_side = i, "short"
            break
    if pin_i is None:
        return out
    pin = bars[pin_i]
    # ①位置
    pos = "无效"
    if in_zone:
        pos = "有效"
    # high value: pierce prior swing low then reclaim (liquidity sweep)
    highs, lows = _swings(bars[max(0, pin_i - 40) : pin_i + 1], SWING_N)
    if pin_side == "long" and lows:
        lv = lows[-1][1]
        # pin low below prior low then close back
        prior = [v for i, v in lows[:-1]]
        if prior and float(pin["low"]) < prior[-1] - 0.05 * atr and float(pin["close"]) > prior[-1]:
            pos = "高价值"
            out["notes"].append({"name": "Pinbar·位置", "text": "高价值：跌破前低扫损后迅速拉回（第78流动性清扫位置候选，不独立信号）", "side": None})
        else:
            out["notes"].append({"name": "Pinbar·位置", "text": f"位置={pos}（有效=关键区；无效=趋势初中期无支撑）", "side": None})
    elif pin_side == "short" and highs:
        hv = highs[-1][1]
        prior = [v for i, v in highs[:-1]]
        if prior and float(pin["high"]) > prior[-1] + 0.05 * atr and float(pin["close"]) < prior[-1]:
            pos = "高价值"
            out["notes"].append({"name": "Pinbar·位置", "text": "高价值：升破前高扫损后迅速拉回", "side": None})
        else:
            out["notes"].append({"name": "Pinbar·位置", "text": f"位置={pos}", "side": None})
    else:
        out["notes"].append({"name": "Pinbar·位置", "text": f"位置={pos}", "side": None})
    if pos == "无效":
        out["missing"].append("位置")
    # ②原趋势动能
    win = bars[max(0, pin_i - 12) : pin_i]
    if pin_side == "long":
        bear = [b for b in win if _bearish_bar(b)]
        bodies = [_body(b) for b in bear] or [0]
        # weakening: recent bear bodies shrinking
        weak = False
        if len(bodies) >= 3 and bodies[-1] < bodies[0] * 0.75:
            weak = True
        # new low distance shortening
        lows_seq = [float(b["low"]) for b in win]
        if len(lows_seq) >= 4 and (lows_seq[-1] - min(lows_seq[:-2])) > -1e9:
            # if last low not much lower than prior lows span
            span = max(lows_seq) - min(lows_seq) or 1e-12
            if abs(lows_seq[-1] - lows_seq[-3]) < 0.25 * span:
                weak = True
        mom = "减弱" if weak else "强劲"
    else:
        bull = [b for b in win if _bullish_bar(b)]
        bodies = [_body(b) for b in bull] or [0]
        weak = len(bodies) >= 3 and bodies[-1] < bodies[0] * 0.75
        mom = "减弱" if weak else "强劲"
    out["notes"].append({"name": "Pinbar·动能", "text": f"原趋势动能={mom}（强劲=喘息；减弱才利于反转）", "side": None})
    if mom != "减弱":
        out["missing"].append("动能")
    # ③后续验证
    verified = False
    if pin_i < len(bars) - 1:
        fol = bars[pin_i + 1 :]
        for f in fol:
            if pin_side == "long":
                if float(f["close"]) > float(pin["high"]) and _bullish_bar(f):
                    upper = float(f["high"]) - max(float(f["open"]), float(f["close"]))
                    if upper <= 0.35 * _rng(f):
                        verified = True
                        break
                # pierce only
                if float(f["high"]) > float(pin["high"]) and float(f["close"]) <= float(pin["high"]):
                    out["notes"].append({"name": "Pinbar·验证", "text": "仅刺破Pinbar高点、收盘未站稳 → 无效", "side": None})
            else:
                if float(f["close"]) < float(pin["low"]) and _bearish_bar(f):
                    lower = min(float(f["open"]), float(f["close"])) - float(f["low"])
                    if lower <= 0.35 * _rng(f):
                        verified = True
                        break
    if verified:
        out["notes"].append({"name": "Pinbar·验证", "text": "后续实体站稳Pinbar极值的趋势K → 验证通过", "side": None})
    else:
        out["missing"].append("验证")
        if not any(n.get("name") == "Pinbar·验证" for n in out["notes"]):
            out["notes"].append({"name": "Pinbar·验证", "text": "尚无实体站稳Pinbar极值的趋势K（仅刺破无效）", "side": None})
    out["complete"] = pos != "无效" and mom == "减弱" and verified and (trend_side in (None, pin_side))
    out["pin_side"] = pin_side
    out["pos"] = pos
    if out["complete"]:
        out["notes"].append({"name": "Pinbar·三条件", "text": "位置+动能+验证齐全 → 可从待确认升级", "side": None})
    else:
        out["notes"].append({"name": "Pinbar·待确认", "text": "缺：" + ("、".join(out["missing"]) or "条件未齐") + " → 保持等", "side": None})
    return out


def _trend_divergence_end_notes(bars: list[dict[str, float]], side: str | None, atr: float) -> list[dict[str, Any]]:
    """第95条趋势背驰终结·待判走向；不改方向、不判可交易反转。"""
    if side not in ("long", "short") or len(bars) < 50 or atr <= 0:
        return []
    work = bars[-LOOKBACK:]
    # range proxy: densest band in first half of last 40, then breakout
    win = work[-40:]
    lo = min(float(b["low"]) for b in win[:25])
    hi = max(float(b["high"]) for b in win[:25])
    if hi - lo < 0.8 * atr:
        return []
    mid = (lo + hi) / 2
    # late bars breakout above hi with weak body / volume
    late = win[25:]
    if not late:
        return []
    out = []
    if side == "long":
        broke = any(float(b["close"]) > hi + 0.05 * atr for b in late)
        if broke:
            out.append({"name": "突破区间·不追", "text": "已向上突破高位区间示意 → 不追（第95否定：突破区间就追）", "side": None})
            # weak momentum on breakout bars
            brk_bars = [b for b in late if float(b["high"]) > hi]
            weak = False
            if brk_bars:
                avg_body = sum(_body(b) for b in brk_bars) / len(brk_bars)
                base = sum(_body(b) for b in win[:25]) / 25
                if base > 0 and avg_body < 0.7 * base:
                    weak = True
            vols = [float(b.get("volume") or 0) for b in win]
            if sum(vols) > 0 and brk_bars:
                v_med = sorted(vols)[len(vols)//2] or 1
                if float(brk_bars[-1].get("volume") or 0) < 0.85 * v_med:
                    weak = True
            back = float(work[-1]["close"]) <= hi + 0.1 * atr
            defense_broke = float(work[-1]["close"]) < lo - 0.05 * atr
            if weak and (back or defense_broke):
                out.append({"name": "趋势背驰终结·待判走向", "text": "高位区间破后动能减弱+回区间/破防守示意 → 终结≠必然反转（可转反转或同向生长）；与第26/48/73并列不揉合", "side": None})
            elif weak:
                out.append({"name": "趋势背驰终结·待判走向", "text": "破区间+动能减弱示意，走向未分清前不改方向、不判可交易反转", "side": None})
    else:
        broke = any(float(b["close"]) < lo - 0.05 * atr for b in late)
        if broke:
            out.append({"name": "突破区间·不追", "text": "已向下突破低位区间示意 → 不追", "side": None})
            brk_bars = [b for b in late if float(b["low"]) < lo]
            weak = False
            if brk_bars:
                avg_body = sum(_body(b) for b in brk_bars) / len(brk_bars)
                base = sum(_body(b) for b in win[:25]) / 25
                if base > 0 and avg_body < 0.7 * base:
                    weak = True
            back = float(work[-1]["close"]) >= lo - 0.1 * atr
            if weak:
                out.append({"name": "趋势背驰终结·待判走向", "text": "低位区间破后动能减弱示意 → 待判走向；终结≠必然反转", "side": None})
    return out


def _structure_break_follow_note(bars: list[dict[str, float]], side: str | None, atr: float) -> dict[str, Any] | None:
    """第89：突破创造低点的高点 + 实体突破有跟随。"""
    if side != "long" or len(bars) < 20 or atr <= 0:
        return None
    highs, lows = _swings(bars[-LOOKBACK:], SWING_N)
    if not lows:
        return None
    lo_i, lo_v = lows[-1]
    # creating high = last high before that low
    creators = [(i, v) for i, v in highs if i < lo_i]
    if not creators:
        return None
    hi_i, hi_v = creators[-1]
    last = bars[-1]
    if float(last["close"]) > hi_v and _bullish_bar(last):
        # follow: next bar or same close above
        follow = True
        if len(bars) >= 2 and float(bars[-1]["close"]) <= float(bars[-2]["close"]):
            # weak follow
            follow = float(last["close"]) > hi_v + 0.05 * atr
        return {"name": "结构反转·突破质量", "text": f"实体突破创造低点的高点≈{hi_v:.6g}" + ("+有跟随" if follow else "+跟随偏弱") + "（第89/第25分级；中期沿用63）", "side": None}
    return None


def _space_calc_note(bars: list[dict[str, float]], atr: float, active_zone: dict[str, Any] | None, side: str | None) -> dict[str, Any] | None:
    """第93算空间只展示。"""
    if side not in ("long", "short") or atr <= 0 or len(bars) < 5:
        return None
    price = float(bars[-1]["close"])
    # stop proxy: last bar extreme
    if side == "long":
        stop = float(bars[-1]["low"])
        risk = max(1e-12, price - stop)
        # forward space: recent swing high
        highs, _ = _swings(bars[-LOOKBACK:], SWING_N)
        target = highs[-1][1] if highs else price + 2 * atr
        reward = max(0.0, target - price)
    else:
        stop = float(bars[-1]["high"])
        risk = max(1e-12, stop - price)
        _, lows = _swings(bars[-LOOKBACK:], SWING_N)
        target = lows[-1][1] if lows else price - 2 * atr
        reward = max(0.0, price - target)
    rr = reward / risk if risk > 0 else 0
    return {"name": "算空间", "text": f"前方空间≈{reward:.6g} / 止损距离≈{risk:.6g}（约1:{rr:.2f}）·只展示，不作为开门条件、不评分", "side": None}



def _prevlow_three_questions(bars: list[dict[str, float]], side: str | None, atr: float) -> list[dict[str, Any]]:
    """第104：跌破前低三问；只标注，不重开门2失效时点分歧。"""
    out: list[dict[str, Any]] = []
    if atr <= 0 or len(bars) < 40 or side not in ("long", "short"):
        return out
    work = bars[-LOOKBACK_STRUCT:]
    highs, lows = _swings(work, SWING_N)
    if len(lows) < 2 or len(highs) < 1:
        return out
    last = work[-1]
    close = float(last["close"])
    # short prior low = last swing low before now; mid low heuristic via mid-structure style
    short_lo_i, short_lo = lows[-1]
    # mid low candidate: earlier swing low that created a later swing high (defense)
    mid_lo = None
    mid_lo_i = None
    for hi_i, hi_v in highs[-4:]:
        creators = [(i, v) for i, v in lows if i < hi_i]
        if creators:
            mid_lo_i, mid_lo = creators[-1]
    if mid_lo is None:
        mid_lo_i, mid_lo = lows[-2] if len(lows) >= 2 else lows[-1]

    def _effective_break(level: float) -> str:
        # entity close below + no reclaim on subsequent bars
        after = work[max(0, len(work) - 6) :]
        broke = False
        for b in after:
            if float(b["close"]) < level:
                broke = True
            elif broke and float(b["close"]) >= level:
                return "假破/已收复"
        # wick pierce then reclaim on last bar
        if float(last["low"]) < level <= float(last["close"]):
            return "影线假破"
        if broke and close < level:
            return "有效跌破"
        if float(last["low"]) < level:
            return "刺破待确认"
        return "未跌破"

    if side == "long":
        short_st = _effective_break(float(short_lo))
        mid_st = _effective_break(float(mid_lo))
        bits = [
            f"短期前低≈{float(short_lo):.6g}·{short_st}",
            f"中期低点/最后防守≈{float(mid_lo):.6g}·{mid_st}",
        ]
        if short_st in ("有效跌破", "刺破待确认", "影线假破") and mid_st in ("未跌破", "影线假破", "假破/已收复"):
            bits.append("只破短期前低→中期上涨结构仍在")
        struct_break = mid_st == "有效跌破"
        # new down structure: LH+LL after mid break
        new_down = False
        if struct_break and len(highs) >= 2 and len(lows) >= 2:
            if highs[-1][1] < highs[-2][1] and lows[-1][1] < lows[-2][1] and close < float(mid_lo):
                new_down = True
        if struct_break:
            bits.append("上涨结构被破坏")
            bits.append("新下跌结构成立(LH+LL)" if new_down else "上涨结构破坏≠新下跌成立·继续观察")
        out.append({"name": "跌破前低三问", "text": "；".join(bits) + "（与第26/六七批并列不选边，不一致仍等）", "side": None})
        if mid_st == "影线假破":
            out.append({"name": "前低·假破", "text": "影线刺破中期低点后收回=假破", "side": None})
        elif mid_st == "有效跌破":
            out.append({"name": "前低·有效跌破", "text": "实体收在中期低点下方且反弹未收复", "side": None})
    return out


def _bms_trail_notes(bars: list[dict[str, float]], side: str | None, atr: float) -> list[dict[str, Any]]:
    """第105：BMS推损备注；只展示，不自动改止损。"""
    out: list[dict[str, Any]] = []
    if atr <= 0 or len(bars) < 40 or side not in ("long", "short"):
        return out
    work = bars[-LOOKBACK_STRUCT:]
    highs, lows = _swings(work, SWING_N)
    if len(highs) < 2 or len(lows) < 2:
        return out
    last = work[-1]
    # BMS long: after pullback, break prior swing high
    bms = False
    anchor = None
    if side == "long":
        prev_hi = highs[-2][1]
        last_hi_i, last_hi = highs[-1]
        # pullback low between
        pull = [v for i, v in lows if highs[-2][0] < i < last_hi_i]
        if pull and float(last["close"]) > prev_hi and last_hi >= prev_hi:
            bms = True
            anchor = pull[-1]
    else:
        prev_lo = lows[-2][1]
        last_lo_i, last_lo = lows[-1]
        pull = [v for i, v in highs if lows[-2][0] < i < last_lo_i]
        if pull and float(last["close"]) < prev_lo and last_lo <= prev_lo:
            bms = True
            anchor = pull[-1]
    if bms and anchor is not None:
        out.append({
            "name": "BMS推损备注",
            "text": f"疑似BMS（逆势回调后再破前极值）；推损候选锚≈最后中期低点{float(anchor):.6g}·只展示不自动改止损；可与第50移动止盈/第88清仓线并列不设默认锚",
            "side": None,
        })
        # no new extreme → chop exit remark
        if side == "long" and len(highs) >= 2 and highs[-1][1] <= highs[-2][1] + 1e-12:
            out.append({"name": "BMS后震荡离场备注", "text": "BMS后未见再创新高·按规则离场备注（不自动平仓）", "side": None})
    return out


def _watch_position_notes(bars: list[dict[str, float]], atr: float, in_zone: bool, active_zone: dict[str, Any] | None) -> list[dict[str, Any]]:
    """第102：位置三类候选并列；最后防守位备注。"""
    out: list[dict[str, Any]] = []
    if atr <= 0 or len(bars) < 30:
        return out
    work = bars[-LOOKBACK:]
    highs, lows = _swings(work, SWING_N)
    kinds = []
    if highs or lows:
        kinds.append("前期明显高低点")
    # multiple reactions near active zone / last swing
    lv = None
    if active_zone:
        lv = float(active_zone.get("price") or active_zone.get("low") or 0)
    elif lows:
        lv = float(lows[-1][1])
    if lv:
        touches = sum(1 for b in work[-60:] if abs(float(b["low"]) - lv) <= 0.3 * atr or abs(float(b["high"]) - lv) <= 0.3 * atr)
        if touches >= 2:
            kinds.append("多次发生反应")
    # first retest after breakout
    if highs and len(work) > highs[-1][0] + 2:
        hi_i, hi_v = highs[-1]
        broken = any(float(b["close"]) > hi_v + 0.05 * atr for b in work[hi_i + 1 :])
        retest = any(abs(float(b["low"]) - hi_v) <= 0.35 * atr for b in work[hi_i + 1 :])
        if broken and retest:
            kinds.append("突破后首次回踩")
    if not kinds:
        kinds.append("位置候选未齐")
    out.append({"name": "盯盘位置三类", "text": "位置候选：" + " / ".join(kinds) + "（并列不硬AND）" + ("；当前在关键区" if in_zone else ""), "side": None})
    # last defense = mid pullback low that created recent new high
    if highs and lows:
        hi_i, hi_v = highs[-1]
        creators = [v for i, v in lows if i < hi_i]
        if creators:
            out.append({"name": "最后防守位备注", "text": f"创近期新高≈{hi_v:.6g}对应中期回调低点≈{float(creators[-1]):.6g}（有效跌破→回到方向判断；复仇限两次备查）", "side": None})
    return out


def _independent_touch_notes(bars: list[dict[str, float]], atr: float, active_zone: dict[str, Any] | None) -> list[dict[str, Any]]:
    """第101：独立接触计数 + 强烈反应=改运行状态；测试次数≠强弱。"""
    out: list[dict[str, Any]] = []
    if atr <= 0 or not bars or not active_zone:
        return out
    lo = float(active_zone.get("low") or active_zone.get("price") or 0)
    hi = float(active_zone.get("high") or active_zone.get("price") or 0)
    if hi < lo:
        lo, hi = hi, lo
    pad = 0.15 * atr
    in_flags = []
    for b in bars[-120:]:
        in_flags.append(b["low"] <= hi + pad and b["high"] >= lo - pad)
    # independent contacts: leave then re-enter
    contacts = 0
    inside = False
    left = False
    strong = False
    for i, flag in enumerate(in_flags):
        if flag:
            if not inside:
                if left or contacts == 0:
                    contacts += 1
                inside = True
                left = False
            # reaction: after touch, close outside opposite of approach
            b = bars[-120:][i]
            body_mid = (b["open"] + b["close"]) / 2
            # strong reaction heuristic: long wick rejecting through zone then close away
            if b["close"] > hi + 0.05 * atr and (body_mid - b["low"]) > 0.6 * (b["high"] - b["low"] + 1e-12):
                strong = True
            if b["close"] < lo - 0.05 * atr and (b["high"] - body_mid) > 0.6 * (b["high"] - b["low"] + 1e-12):
                strong = True
        else:
            if inside:
                left = True
            inside = False
    bits = [f"独立接触约{contacts}次（离开再返回才计）"]
    bits.append("强烈反应·改运行状态" if strong else "未见明确改状态反应（区内波动大不算）")
    bits.append("测试次数不决定更强更弱")
    bits.append("有参考价值≠一定反弹")
    out.append({"name": "关键区接触独立性", "text": "；".join(bits), "side": None})
    return out


def _wbottom_notes(bars: list[dict[str, float]], side: str | None, atr: float, in_zone: bool) -> list[dict[str, Any]]:
    """第97：W底潜在/成立；只标注。成立才可作门4候选名。"""
    out: list[dict[str, Any]] = []
    if atr <= 0 or len(bars) < 30:
        return out
    work = bars[-LOOKBACK_STRUCT:]
    highs, lows = _swings(work, SWING_N)
    if len(lows) < 2 or len(highs) < 1:
        return out
    # A = earlier low, C = later low, B = neck high between them
    (ai, av), (ci, cv) = lows[-2], lows[-1]
    between = [(i, v) for i, v in highs if ai < i < ci]
    if not between:
        return out
    bi, bv = max(between, key=lambda x: x[1])
    # C tolerance vs A
    if cv < av - 0.8 * atr:
        return out  # deep break without recover not treated as W here
    last = work[-1]
    # screens
    screen_trend = side == "long"  # W bottom is long candidate; if structure still short keep wait
    screen_zone = bool(in_zone)
    # entry process heuristics near C
    seg = work[ci:]
    reject = False
    counter = False
    for b in seg[:8]:
        rng = max(b["high"] - b["low"], 1e-12)
        lower = min(b["open"], b["close"]) - b["low"]
        if lower >= 0.45 * rng and b["close"] >= b["open"]:
            reject = True
        if b["close"] > b["open"] and (b["close"] - b["open"]) >= 0.45 * rng:
            counter = True
    breakout = last["close"] > bv and last["close"] > last["open"]
    # value filter: mid-air without zone
    no_value = (not in_zone) and abs(av - cv) <= 0.35 * atr
    if no_value and not breakout:
        out.append({"name": "W底·无价值", "text": "疑似W形态但不在关键支压处（行情中间）·无交易价值", "side": None})
        return out
    if breakout and screen_zone:
        name = "W底·成立"
        text = f"突破颈线B≈{bv:.6g}且收盘站上；筛选：大级别顺势={'是' if screen_trend else '否/结构仍空→等'}；关键位置={'是' if screen_zone else '否'}；入场过程={'拒绝+反击' if (reject and counter) else ('仅拒绝·可能横盘' if reject else '过程未齐')}"
        out.append({"name": name, "text": text, "side": "long" if screen_trend else None})
        if not screen_trend:
            out.append({"name": "W底·待判", "text": "形态成立但价格结构仍偏空：保持等，不判可交易反转", "side": None})
    else:
        process = "拒绝+反击" if (reject and counter) else ("仅拒绝·可能横盘" if reject else "入场三步未齐")
        out.append({
            "name": "W底·潜在",
            "text": f"A≈{av:.6g}/B颈≈{bv:.6g}/C≈{cv:.6g}；未收盘站上颈线·无交易价值；筛选关键位={'是' if screen_zone else '否'}；{process}",
            "side": None,
        })
    return out


def _macd_foshan_duck_notes(chart: dict[str, Any], side: str | None) -> list[dict[str, Any]]:
    """第100：佛手向上 / 小鸭出水；只质量。优先用 macd_line/signal，否则退化 hist。"""
    out: list[dict[str, Any]] = []
    line = chart.get("macd") or chart.get("macd_dif") or chart.get("macd_line") or []
    sig = chart.get("macd_signal") or chart.get("macd_dea") or []
    hist = chart.get("macd_hist") or []

    def _vals(series):
        vals = []
        for x in series[-80:]:
            try:
                if isinstance(x, dict):
                    vals.append(float(x.get("value") if "value" in x else x.get("v")))
                else:
                    vals.append(float(x))
            except (TypeError, ValueError, KeyError):
                continue
        return vals

    dif = _vals(line)
    dea = _vals(sig)
    h = _vals(hist)
    if len(dif) >= 8 and len(dea) >= 8:
        # cross helpers
        def crosses_up(i):
            return dif[i - 1] <= dea[i - 1] and dif[i] > dea[i]
        def crosses_down(i):
            return dif[i - 1] >= dea[i - 1] and dif[i] < dea[i]
        # 佛手：曾在0下金叉，后dif>0，再回落靠近dea且未死叉
        golden_below = [i for i in range(1, len(dif) - 2) if crosses_up(i) and dif[i] < 0]
        foshan = False
        if golden_below:
            g0 = golden_below[-1]
            above = [i for i in range(g0 + 1, len(dif)) if dif[i] > 0]
            if above:
                a0 = above[0]
                # later pullback near slow line without death cross
                for i in range(a0 + 1, len(dif)):
                    if crosses_down(i):
                        break
                    if dif[i] > 0 and abs(dif[i] - dea[i]) <= max(1e-9, 0.25 * abs(dif[i]) + 1e-9) and dif[i] >= dea[i]:
                        foshan = True
                        break
        if foshan:
            note = {"name": "MACD·佛手向上", "text": "0轴下金叉→上到0轴上→回落靠近慢线未死叉（上涨回调结束延续·质量）", "side": None}
            if side == "short":
                note["text"] += "；价格结构仍偏空→保持等"
            out.append(note)
        # 小鸭：0下金叉→未站上0→死叉→短期内0下再金叉
        duck = False
        for i in range(1, len(dif) - 4):
            if not (crosses_up(i) and dif[i] < 0):
                continue
            # never stood above 0 before next death
            death = None
            stood = False
            for j in range(i + 1, min(len(dif), i + 25)):
                if dif[j] >= 0:
                    stood = True
                    break
                if crosses_down(j):
                    death = j
                    break
            if stood or death is None:
                continue
            for k in range(death + 1, min(len(dif), death + 20)):
                if dif[k] >= 0:
                    break
                if crosses_up(k) and dif[k] < 0:
                    duck = True
                    break
            if duck:
                break
        if duck:
            note = {"name": "MACD·小鸭出水", "text": "0轴下金叉→未站上0轴→再死叉→短期内0轴下再金叉（底部切换·质量）", "side": None}
            if side == "short":
                note["text"] += "；价格结构仍下跌→保持等"
            out.append(note)
    elif len(h) >= 6:
        # degraded: only hist slope note, no false foshan claim
        if h[-1] > h[-2] > h[-3] and h[-1] < 0:
            out.append({"name": "MACD·柱体备查", "text": "仅有柱体序列；佛手/小鸭需DIF/DEA，本图缺线·不判定形态", "side": None})
    return out


def _structure_range_note(bars: list[dict[str, float]], side: str | None) -> dict[str, Any] | None:
    """第98：观察范围≤250；顺中期逆短期备注。"""
    n = len(bars)
    txt = f"结构观察用最近{min(n, LOOKBACK_STRUCT)}根（上限250）"
    if side == "long":
        txt += "；方向按中期、回调按短期（顺中期逆短期）"
    elif side == "short":
        txt += "；方向按中期、反弹按短期（顺中期逆短期）"
    txt += "；中期确认沿用第63口径"
    return {"name": "结构范围≤250", "text": txt, "side": None}



def _bear_continuation_notes(bars: list[dict[str, float]], trend_side: str | None, atr: float, in_zone: bool) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """第110：下跌三法/断头阴/三鸦/仙人指路。返回(quality, muse_patterns)。仙人指路仅质量。"""
    quality: list[dict[str, Any]] = []
    muse: list[dict[str, str]] = []
    if atr <= 0 or len(bars) < 8:
        return quality, muse
    # --- 三鸦：连续3阴，递降，无十字 ---
    if len(bars) >= 3:
        a, b, c = bars[-3], bars[-2], bars[-1]
        def _bear(x):
            return float(x["close"]) < float(x["open"])
        def _doji(x):
            return _body(x) <= 0.15 * _rng(x)
        if all(_bear(x) for x in (a, b, c)) and not any(_doji(x) for x in (a, b, c)):
            ok = (
                float(c["high"]) < float(b["high"]) and float(c["low"]) < float(b["low"])
                and float(c["open"]) < float(b["open"]) and float(c["close"]) < float(b["close"])
                and float(b["high"]) < float(a["high"]) and float(b["low"]) < float(a["low"])
            )
            if ok:
                # late vs early-mid heuristic
                window = bars[-LOOKBACK:]
                hi = max(float(x["high"]) for x in window)
                lo = min(float(x["low"]) for x in window)
                pos = (float(c["close"]) - lo) / (hi - lo) if hi > lo else 0.5
                late = pos <= 0.2
                if late:
                    quality.append({"name": "三鸦·末期", "text": "三鸦成立但处下跌末期候选·可能诱空，看距下一支撑空间；不作单独开仓", "side": None})
                else:
                    quality.append({"name": "三鸦·延续", "text": "连续3阴递降无十字·下跌初中期延续候选", "side": None})
                    if trend_side == "short" and in_zone:
                        muse.append({"name": "三鸦·延续候选", "side": "short"})
    # --- 下跌三法：首尾大阴 + 中间1–6小阳 ---
    for mid_n in range(1, 7):
        need = mid_n + 2
        if len(bars) < need:
            continue
        seg = bars[-need:]
        first, last = seg[0], seg[-1]
        mids = seg[1:-1]
        if not (_bearish_bar(first) and _bearish_bar(last)):
            continue
        if _body(first) < 0.45 * atr or _body(last) < 0.45 * atr:
            continue
        # 首尾大阴大致持平（收盘接近）
        if abs(float(first["close"]) - float(last["close"])) > 0.55 * atr:
            continue
        if not all(float(m["close"]) > float(m["open"]) and _body(m) <= 0.45 * _rng(m) for m in mids):
            continue
        if not all(float(m["high"]) < max(float(first["open"]), float(first["close"])) + 0.15 * atr for m in mids):
            continue
        quality.append({"name": "下跌三法·延续候选", "text": f"首尾大阴持平+中间{mid_n}根小阳（标准3/最多6）·须下跌背景与关键区", "side": None})
        if trend_side == "short" and in_zone:
            muse.append({"name": "下跌三法·延续候选", "side": "short"})
        break
    # --- 断头阴：长阴破近期盘整 ---
    last = bars[-1]
    if _bearish_bar(last) and _body(last) >= 0.9 * atr:
        upper = float(last["high"]) - max(float(last["open"]), float(last["close"]))
        lower = min(float(last["open"]), float(last["close"])) - float(last["low"])
        short_wicks = upper <= 0.25 * _body(last) and lower <= 0.25 * _body(last)
        cons = bars[-12:-1]
        if len(cons) >= 6:
            chi = max(float(x["high"]) for x in cons)
            clo = min(float(x["low"]) for x in cons)
            narrow = (chi - clo) <= 1.6 * atr
            broke = float(last["close"]) < clo - 0.05 * atr
            if narrow and broke:
                txt = "盘整后长阴跌破区间"
                txt += "·影线短" if short_wicks else "·影线偏长仍候选"
                txt += "·不马上做空，观察跟随"
                quality.append({"name": "断头阴·待跟随", "text": txt, "side": None})
                if trend_side == "short" and in_zone:
                    muse.append({"name": "断头阴·待跟随", "side": "short"})
    # --- 仙人指路：只标名 ---
    if len(bars) >= 2:
        a, b = bars[-2], bars[-1]
        ab = _body(a)
        al = min(float(a["open"]), float(a["close"])) - float(a["low"])
        if ab <= 0.35 * _rng(a) and al >= 1.5 * max(ab, 1e-12) and _bearish_bar(b):
            # 第二阴实体完全包裹第一影线（至少下影）
            if float(b["open"]) >= float(a["high"]) * 0.999 and float(b["close"]) <= float(a["low"]) + 1e-12:
                quality.append({"name": "仙人指路·下跌", "text": "两根K：小实体长下影+阴线实体包裹影线；须关键位；文档延续/诱空并存→只标名不作入场依据", "side": None})
            elif float(b["open"]) > float(a["close"]) and float(b["close"]) < float(a["low"]):
                quality.append({"name": "仙人指路·下跌", "text": "阴线实体包裹前影线候选；须关键位；只标名不作入场依据", "side": None})
    return quality, muse


def _trailing_three_questions(bars: list[dict[str, float]], side: str | None, atr: float, chart: dict[str, Any] | None) -> list[dict[str, Any]]:
    """第117：移动止盈三问；只展示不自动推损。"""
    out: list[dict[str, Any]] = []
    if atr <= 0 or len(bars) < 30 or side not in ("long", "short"):
        return out
    closes = [float(b["close"]) for b in bars]
    e20 = _ema(closes, 20)
    last = bars[-1]
    bits = []
    if e20 and e20[-1] is not None:
        e = float(e20[-1])
        above = sum(1 for b in bars[-8:] if float(b["close"]) >= e) >= 5
        pierce = float(last["low"]) < e <= float(last["close"])
        hold = float(last["close"]) >= e
        if side == "long":
            if above and hold and not pierce:
                bits.append("回撤问：多在EMA20上方·回踩未破·可能正常")
            elif pierce:
                bits.append("回撤问：短暂刺破EMA20·可能仍正常（幅度阈值未清）；与第50缺口清仓条件不同并列")
            elif float(last["close"]) < e:
                bits.append("回撤问：收盘在EMA20下·回撤加深待观察")
            else:
                bits.append("回撤问：EMA20关系中性")
    # 强底分型候选
    if len(bars) >= 3:
        a, b, c = bars[-3], bars[-2], bars[-1]
        is_bot = float(b["low"]) < float(a["low"]) and float(b["low"]) < float(c["low"])
        strong = is_bot and float(c["close"]) > float(b["high"])
        if side == "long" and strong:
            plat = float(b["low"])
            bits.append(f"抬损问：强底分型候选→止损上抬平台下方参考≈{plat:.6g}（只展示不自动）")
            # 守住？
            if float(last["low"]) >= plat - 0.05 * atr:
                bits.append("守住问：抬高后低点暂守住·继续拿备注")
            else:
                bits.append("守住问：抬高后低点未守·按新止损离场备注（不自动）")
        elif side == "long":
            bits.append("抬损问：未见强底分型·暂不抬")
    if bits:
        out.append({"name": "移动止盈三问", "text": "；".join(bits) + "；与BMS/EMA20缺口/清仓线并列不选默认", "side": None})
    return out


def _macd_zero_axis_notes(chart: dict[str, Any], side: str | None) -> list[dict[str, Any]]:
    """第107：MACD零轴/快慢线关系质量；不单独开平仓。"""
    out: list[dict[str, Any]] = []
    line = chart.get("macd") or chart.get("macd_dif") or chart.get("macd_line") or []
    sig = chart.get("macd_signal") or chart.get("macd_dea") or []

    def _vals(series):
        vals = []
        for x in series[-60:]:
            try:
                if isinstance(x, dict):
                    vals.append(float(x.get("value") if "value" in x else x.get("v")))
                else:
                    vals.append(float(x))
            except (TypeError, ValueError, KeyError):
                continue
        return vals

    dif, dea = _vals(line), _vals(sig)
    if len(dif) < 5 or len(dea) < 5:
        return out
    d0, e0 = dif[-1], dea[-1]
    # cross
    cross = None
    if dif[-2] <= dea[-2] and d0 > e0:
        cross = "金叉"
    elif dif[-2] >= dea[-2] and d0 < e0:
        cross = "死叉"
    bits = []
    if cross:
        if d0 > 0 and cross == "金叉":
            bits.append("零轴上方金叉·上涨回调结束质量之一（非买入信号）")
        elif d0 < 0 and cross == "金叉":
            bits.append("零轴下方金叉·下跌反弹质量·不能轻易当反转")
        elif d0 < 0 and cross == "死叉":
            bits.append("零轴下方死叉·下跌中反弹结束质量之一（非卖出信号）")
        else:
            bits.append(f"零轴附近{cross}·质量备注")
    # wind
    near0 = abs(d0) <= max(1e-9, 0.15 * (abs(d0) + abs(e0) + 1e-9))
    wind = sum(1 for i in range(-6, 0) if abs(dif[i] - dea[i]) <= max(1e-9, 0.2 * (abs(dif[i]) + abs(dea[i]) + 1e-9))) >= 4
    if wind and near0:
        bits.append("零轴缠绕·交易区间/复杂回调·勿事后解读")
    # relative
    if d0 > e0 and min(abs(d0 - x) for x in dif[-4:-1]) > 0 and all(dif[i] > dea[i] for i in range(-4, 0)):
        # pullback not touching
        if min(dif[-4:]) > max(dea[-4:]):
            bits.append("快线回落未碰慢线·原趋势强/回调浅")
    if (dif[-2] - dea[-2]) * (d0 - e0) < 0:
        bits.append("快线穿过慢线·回调/反弹加深")
    if wind and not near0:
        bits.append("快慢线缠绕·行情偏乱")
    sep = abs(d0 - e0)
    avg = sum(abs(dif[i] - dea[i]) for i in range(-20, -1)) / 19 if len(dif) >= 20 else sep
    if sep > 2.2 * max(avg, 1e-9):
        bits.append("快慢线大幅分离·趋势加速/扩张")
    if bits:
        out.append({"name": "MACD零轴质量", "text": "；".join(bits) + "；不单独开平仓", "side": None})
    return out



def _three_k_bias_notes(bars: list[dict[str, float]], chart: dict[str, Any], swing_side: str | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """第113：≥4h 的3K偏见 + 多头订单管理备注。返回(quality, conflicts)。不改 swing side。"""
    quality: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    iv = str(chart.get("interval") or "")
    sec = INTERVAL_SEC.get(iv, 0)
    if sec < 14400 or len(bars) < 3:
        return quality, conflicts
    k1, k2 = bars[-2], bars[-1]
    o1, c1 = float(k1["open"]), float(k1["close"])
    o2, c2 = float(k2["open"]), float(k2["close"])
    h1, l1 = float(k1["high"]), float(k1["low"])
    h2, l2 = float(k2["high"]), float(k2["low"])
    body1_hi, body1_lo = max(o1, c1), min(o1, c1)
    body2_hi, body2_lo = max(o2, c2), min(o2, c2)
    # 外包/内包
    outside = h2 >= h1 and l2 <= l1 and (h2 > h1 or l2 < l1)
    inside = h2 <= h1 and l2 >= l1
    bias = None
    txt = ""
    if outside:
        quality.append({"name": "3K偏见", "text": f"{INTERVAL_CN.get(iv, iv)}·外包K分不清强弱·观望", "side": None})
    elif inside:
        quality.append({"name": "3K偏见", "text": f"{INTERVAL_CN.get(iv, iv)}·内包K·延续前一根偏见（不新开方向）", "side": None})
    else:
        upper = h2 - body2_hi
        # 偏多：2号实体收在1号最高上方
        if c2 > h1 and c2 > o2:
            bias = "long"
            txt = f"{INTERVAL_CN.get(iv, iv)}·2号实体破1号高→偏多；目标≈2号高{h2:.6g}"
        elif c2 < l1 and c2 < o2:
            bias = "short"
            txt = f"{INTERVAL_CN.get(iv, iv)}·2号实体破1号低→偏空；目标≈2号低{l2:.6g}"
        elif c2 <= h1 and upper >= 1.2 * max(_body(k2), 1e-12) and c2 > o2:
            txt = f"{INTERVAL_CN.get(iv, iv)}·2号未破前高且长上影→多头失去主导·观望"
        else:
            txt = f"{INTERVAL_CN.get(iv, iv)}·3K未形成明确偏见"
        quality.append({"name": "3K偏见", "text": txt, "side": bias})
        if bias and swing_side and bias != swing_side:
            conflicts.append({
                "layer": "2 看趋势",
                "sources": [
                    "第113条3K实体：" + ("偏多" if bias == "long" else "偏空"),
                    "摆动结构：" + ("上涨" if swing_side == "long" else "下跌"),
                ],
            })
            quality.append({"name": "有分歧：门2方向", "text": "第113条3K实体 vs 摆动结构·同周期相反·不选边", "side": None})
    # 订单管理（多头口径）
    if c2 > h1 and c2 > o2:
        quality.append({"name": "3K持仓管理", "text": "多头：最新K实体收在前一根最高上方→继续持备注；与117/105/50/88并列不选默认", "side": None})
    elif h2 > h1 and c2 <= h1:
        quality.append({"name": "3K持仓管理", "text": "多头：仅影线越过前高、实体未站上→减仓/离场备注；空头未讲不补；与117/105/50/88并列", "side": None})
    return quality, conflicts


def _flag_pattern_notes(bars: list[dict[str, float]], trend_side: str | None, atr: float, in_zone: bool) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """第122：旗形回调/右侧/左侧。返回(quality, muse_patterns仅右侧)。左侧不升级。"""
    quality: list[dict[str, Any]] = []
    muse: list[dict[str, str]] = []
    if trend_side not in ("long", "short") or atr <= 0 or len(bars) < 20:
        return quality, muse
    # 取近段回调窗口（排除最末可能突破根）
    win = bars[-18:]
    # 估计通道：用线性高低点
    n = len(win)
    xs = list(range(n))
    def _slope(ys):
        mx = sum(xs) / n
        my = sum(ys) / n
        den = sum((x - mx) ** 2 for x in xs) or 1.0
        return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den, my - (sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den) * mx
    highs = [float(b["high"]) for b in win]
    lows = [float(b["low"]) for b in win]
    sh, bh = _slope(highs)
    sl, bl = _slope(lows)
    # 上涨找下降旗形（通道下倾）；下跌找上升旗形（通道上倾）
    if trend_side == "long":
        if not (sh < 0 and sl < 0):
            return quality, muse
        flag_name = "下降旗形"
    else:
        if not (sh > 0 and sl > 0):
            return quality, muse
        flag_name = "上升旗形"
    # 宽度不过宽
    widths = [(bh + sh * i) - (bl + sl * i) for i in xs]
    avg_w = sum(widths) / n
    if avg_w > 2.8 * atr or avg_w < 0.25 * atr:
        return quality, muse
    # 上下触碰次数
    up_touch = lo_touch = 0
    for i, b in enumerate(win[:-1]):
        up_line = bh + sh * i
        lo_line = bl + sl * i
        if abs(float(b["high"]) - up_line) <= 0.35 * atr or float(b["high"]) >= up_line - 0.05 * atr and float(b["close"]) < up_line + 0.2 * atr:
            if float(b["high"]) >= up_line - 0.35 * atr:
                up_touch += 1
        if abs(float(b["low"]) - lo_line) <= 0.35 * atr or float(b["low"]) <= lo_line + 0.05 * atr:
            if float(b["low"]) <= lo_line + 0.35 * atr:
                lo_touch += 1
    if up_touch < 2 or lo_touch < 2:
        quality.append({"name": "旗形候选", "text": f"{flag_name}雏形·验证不足(上触{up_touch}/下触{lo_touch}，需各≥2)", "side": None})
        return quality, muse
    # 第三次回踩：近3根是否触及通道线
    third = False
    for i in range(max(0, n - 4), n - 1):
        lo_line = bl + sl * i
        up_line = bh + sh * i
        b = win[i]
        if trend_side == "long" and float(b["low"]) <= lo_line + 0.35 * atr:
            third = True
        if trend_side == "short" and float(b["high"]) >= up_line - 0.35 * atr:
            third = True
    last = win[-1]
    # 突破边界？
    last_i = n - 1
    up_line = bh + sh * last_i
    lo_line = bl + sl * last_i
    right = False
    if trend_side == "long" and float(last["close"]) > up_line + 0.05 * atr and _bullish_bar(last):
        right = True
    if trend_side == "short" and float(last["close"]) < lo_line - 0.05 * atr and _bearish_bar(last):
        right = True
    # 左侧：未突破时末根阴/看跌吞没
    left = False
    if not right and len(win) >= 2:
        a, b = win[-2], win[-1]
        if _bearish_bar(b) and (trend_side == "long" or trend_side == "short"):
            # 回踩通道不破场景的阴线
            if trend_side == "short" and float(b["high"]) <= up_line + 0.4 * atr and float(b["close"]) >= lo_line - 0.1 * atr:
                left = True
            if trend_side == "long" and float(b["low"]) >= lo_line - 0.4 * atr and float(b["close"]) <= up_line + 0.1 * atr:
                left = True
            # 看跌吞没
            if float(a["close"]) > float(a["open"]) and _bearish_bar(b) and float(b["open"]) >= float(a["close"]) and float(b["close"]) <= float(a["open"]):
                left = True
    if right:
        quality.append({"name": "旗形·右侧", "text": f"{flag_name}验证上{up_touch}/下{lo_touch}；第三回踩={'是' if third else '候选'}；沿原趋势突破边界→右侧入场标注", "side": None})
        if in_zone:
            muse.append({"name": "旗形·右侧突破", "side": trend_side})
    elif left:
        quality.append({"name": "旗形未终结·左侧", "text": f"{flag_name}仍在回调内·单根阴/看跌吞没属左侧·不升级可交易", "side": None})
    else:
        quality.append({"name": "旗形回调", "text": f"{flag_name}·上下验证≥2；等待第三次回踩结束或右侧突破；回踩不破允许假突破", "side": None})
    return quality, muse



def _reduce_vs_clear_notes(bars: list[dict[str, float]], side: str | None, atr: float, chart: dict[str, Any]) -> list[dict[str, Any]]:
    """第129：减仓≠清仓；背驰先减仓；突破最大密集区即止点才清仓备注。"""
    out: list[dict[str, Any]] = []
    if atr <= 0 or len(bars) < 40:
        return out
    # 密集成交带近似
    win = bars[-LOOKBACK:]
    step = max(atr * 0.5, 1e-12)
    lows = [float(b["low"]) for b in win]
    highs = [float(b["high"]) for b in win]
    lo0, hi0 = min(lows), max(highs)
    if hi0 <= lo0:
        return out
    bins: dict[int, int] = {}
    for b in win:
        mid = (float(b["high"]) + float(b["low"])) / 2
        idx = int((mid - lo0) / step)
        bins[idx] = bins.get(idx, 0) + 1
    if not bins:
        return out
    best = max(bins, key=lambda k: bins[k])
    band_lo = lo0 + best * step
    band_hi = band_lo + step
    last = bars[-1]
    close = float(last["close"])
    # 背驰质量：复用 MACD 峰/谷不抬示意
    macd_div = False
    line = chart.get("macd") or chart.get("macd_dif") or chart.get("macd_line") or []
    vals = []
    for x in line[-80:]:
        try:
            vals.append(float(x.get("value") if isinstance(x, dict) else x))
        except (TypeError, ValueError, AttributeError):
            continue
    if side == "long" and len(vals) >= 20 and len(bars) >= 20:
        if float(bars[-1]["high"]) >= max(float(b["high"]) for b in bars[-20:-1]) - 1e-12:
            if vals[-1] < max(vals[-20:-1]) - 1e-12:
                macd_div = True
    if side == "short" and len(vals) >= 20 and len(bars) >= 20:
        if float(bars[-1]["low"]) <= min(float(b["low"]) for b in bars[-20:-1]) + 1e-12:
            if vals[-1] > min(vals[-20:-1]) + 1e-12:
                macd_div = True
    if macd_div:
        out.append({"name": "减仓≠清仓", "text": "背驰示意→先大幅减仓留观察，不因此全清；与88/40/86并列；比例未给不补", "side": None})
    # 即止点
    broke = False
    if side == "long" and close < band_lo - 0.05 * atr:
        broke = True
        edge = band_lo
    elif side == "short" and close > band_hi + 0.05 * atr:
        broke = True
        edge = band_hi
    else:
        edge = band_lo if side == "long" else band_hi
    if broke:
        out.append({"name": "清仓·即止点", "text": f"收盘突破最大密集成交带边界≈{edge:.6g}→清仓即止点备注（≠默认反向极值；走势生长时随新密集区上移）", "side": None})
    # 未破且无背驰：不刷噪音
    return out


def _pullback_vs_reversal_notes(bars: list[dict[str, float]], side: str | None, atr: float, state: str | None, pullback_class: str | None) -> list[dict[str, Any]]:
    """第126：回调vs反转不看跌幅；趋势K强弱+中期防守。"""
    out: list[dict[str, Any]] = []
    if atr <= 0 or len(bars) < 25:
        return out
    # 粗分：近12根 vs 再前12根 趋势K强度
    def _trend_k_score(seg):
        strong = 0
        for b in seg:
            rng = _rng(b) or 1e-12
            body = _body(b)
            if body >= 0.55 * rng and (max(float(b["high"]) - max(float(b["open"]), float(b["close"])), min(float(b["open"]), float(b["close"])) - float(b["low"])) <= 0.25 * body):
                strong += 1
        return strong
    a = bars[-24:-12]
    b = bars[-12:]
    sa, sb = _trend_k_score(a), _trend_k_score(b)
    # 中期防守：下跌=最后中期高点
    highs, lows = _swings(bars[-LOOKBACK:], SWING_N)
    bits = [f"不看跌幅；趋势段趋势K≈{sa} vs 近段≈{sb}"]
    if sa > sb + 1:
        bits.append("趋势K对照：近段偏弱→回调候选（非跌幅）")
    elif sb > sa + 1:
        bits.append("趋势K对照：近段偏强→力量未衰竭备注")
    else:
        bits.append("趋势K对照：强弱接近")
    if side == "short" and highs:
        def_hi = float(highs[-1][1])
        bits.append(f"下跌中期防守≈最后中期高点{def_hi:.6g}")
        last = bars[-1]
        body_hi = max(float(last["open"]), float(last["close"]))
        if body_hi > def_hi and float(last["close"]) < def_hi:
            bits.append("实体曾站上防守后回落→等回调结束再入，不追突破当下")
        elif float(last["close"]) > def_hi:
            bits.append("收盘站上防守→中期结构受威胁备注（不写成逆下跌抄底）")
    elif side == "long" and lows:
        def_lo = float(lows[-1][1])
        bits.append(f"上涨中期防守≈最近摆动低{def_lo:.6g}")
    if pullback_class:
        bits.append(f"回调类={pullback_class}")
    if state == "range":
        return out  # 震荡不刷
    # 仅当强弱对照有差异或触及防守备注时输出
    if any(("偏弱" in b) or ("偏强" in b) or ("防守" in b) or ("站上" in b) for b in bits):
        out.append({"name": "回调vs反转", "text": "；".join(bits) + "；与35并列", "side": None})
    return out


def _range_fake_breakout_notes(bars: list[dict[str, float]], state: str | None, atr: float) -> list[dict[str, Any]]:
    """第125：先分区间/趋势；区间假突破倾向少参与。"""
    out: list[dict[str, Any]] = []
    if atr <= 0 or len(bars) < 20:
        return out
    if state == "range":
        win = bars[-30:]
        hi = max(float(b["high"]) for b in win)
        lo = min(float(b["low"]) for b in win)
        last = bars[-1]
        poked = float(last["high"]) > hi - 0.15 * atr or float(last["low"]) < lo + 0.15 * atr
        txt = "先分：交易区间；区间突破多数假突破→少参与，看上下沿机会+信号；走出来前不能确认；80%不当阈值"
        if poked and float(last["close"]) < hi and float(last["close"]) > lo:
            txt += "；近端刺破未站稳=假突破倾向备注"
        out.append({"name": "区间假突破倾向", "text": txt, "side": None})
    return out


def _kinetic_271_notes(bars: list[dict[str, float]], side: str | None, atr: float, pullback_class: str | None) -> list[dict[str, Any]]:
    """第130：回调动能反向分档（启发式1–10不合成）+再试条件。"""
    out: list[dict[str, Any]] = []
    if side not in ("long", "short") or atr <= 0 or len(bars) < 20:
        return out
    # 回调段：近10根相对主趋势的反向力度
    seg = bars[-10:]
    against = 0
    body_sum = 0.0
    for b in seg:
        bull = float(b["close"]) > float(b["open"])
        if side == "long" and not bull:
            against += 1
            body_sum += _body(b)
        if side == "short" and bull:
            against += 1
            body_sum += _body(b)
    # 分档启发式：反向根数与实体强度
    score = int(min(10, max(1, round(against * 0.7 + (body_sum / atr) * 1.2))))
    if score <= 4:
        band = "1–4绝佳入场档"
    elif score <= 7:
        band = "5–7右侧档"
    else:
        band = "8–10重新审视档"
    # 反向是否成立：回调方向应与大趋势相反
    reverse_ok = against >= 3
    bits = [
        f"回调动能启发式分档≈{score}（{band}；分档不合成）",
        "小周期回调方向与大趋势相反·成立" if reverse_ok else "回调动能反向不足·待观察",
    ]
    pb = pullback_class or "未定"
    # 再试
    strong = score <= 4 and side in ("long", "short")
    if strong and pb == "简单":
        bits.append("再试：强趋势+简单回调可再试1次（与复仇并列，不改单笔≤2%）")
    elif pb == "复杂" or score >= 8:
        bits.append("再试：弱/复杂不允许再试（与复仇并列）")
    else:
        bits.append("再试条件未齐·备查")
    bits.append("G1/D1不编码")
    out.append({"name": "271回调动能", "text": "；".join(bits), "side": None})
    return out


def _daily_filter_notes(chart: dict[str, Any], side: str | None, state: str | None) -> list[dict[str, Any]]:
    """第127：日线筛选备注；仅当本图是日线或作为筛选提示。不改锁定周期。"""
    out: list[dict[str, Any]] = []
    iv = str(chart.get("interval") or "")
    # 日线本图直接筛选；其他周期只备查三层排法
    if iv == "1d":
        if state == "range" or not side:
            out.append({"name": "日线筛选", "text": "日线震荡/结构不清→跳过该品种备注；30m定位/5m执行排法与两周期、86三层并列不选边，不改锁定周期", "side": None})
        elif side == "long":
            out.append({"name": "日线筛选", "text": "日线上涨→找回调；错过1买等3买；三层排法并列不选边", "side": None})
        elif side == "short":
            out.append({"name": "日线筛选", "text": "日线下跌→看衰竭背驰c＜b＜a备注；震荡才跳过；三层排法并列不选边", "side": None})
    # 非日线不刷备查噪音
    return out


def _macd_first_zero_retest_notes(bars: list[dict[str, float]], chart: dict[str, Any], side: str | None) -> list[dict[str, Any]]:
    """第128：MACD首次回踩0轴+附近交叉+转折K；只质量。"""
    out: list[dict[str, Any]] = []
    line = chart.get("macd") or chart.get("macd_dif") or chart.get("macd_line") or []
    sig = chart.get("macd_signal") or chart.get("macd_dea") or []

    def _vals(series):
        vals = []
        for x in series[-100:]:
            try:
                vals.append(float(x.get("value") if isinstance(x, dict) else x))
            except (TypeError, ValueError, AttributeError):
                continue
        return vals

    dif, dea = _vals(line), _vals(sig)
    if len(dif) < 30:
        return out
    # 首次回踩：曾远离0轴，现靠近，且此前未多次穿越近0
    abs_max = max(abs(x) for x in dif[-60:])
    near = abs(dif[-1]) <= 0.25 * max(abs_max, 1e-12)
    far_before = any(abs(x) >= 0.55 * max(abs_max, 1e-12) for x in dif[-60:-5])
    # 统计近段穿越0次数
    crosses0 = 0
    for i in range(-40, 0):
        if i == -40:
            continue
        if dif[i - 1] == 0:
            continue
        if (dif[i - 1] > 0) != (dif[i] > 0):
            crosses0 += 1
    firstish = crosses0 <= 2
    bits = []
    if dif[-1] > 0:
        bits.append("快线在0轴上方·关注上涨/做多质量")
    elif dif[-1] < 0:
        bits.append("快线在0轴下方·关注下跌/做空质量")
    if near and far_before and firstish:
        bits.append("MACD·首次回踩0轴候选")
    elif near:
        bits.append("靠近0轴但可能非首次·本套方法外")
    else:
        bits.append("未靠近0轴")
    if len(dea) >= 2:
        if dif[-2] <= dea[-2] and dif[-1] > dea[-1] and near:
            bits.append("0轴附近金叉")
        elif dif[-2] >= dea[-2] and dif[-1] < dea[-1] and near:
            bits.append("0轴附近死叉")
    # 转折K粗检
    if len(bars) >= 2:
        pats = []
        c1, c2 = bars[-2], bars[-1]
        if _body(c2) > 0 and min(float(c2["open"]), float(c2["close"])) - float(c2["low"]) >= 1.5 * _body(c2):
            pats.append("锤形/长下影")
        if float(c1["close"]) < float(c1["open"]) and float(c2["close"]) > float(c2["open"]) and float(c2["close"]) >= float(c1["open"]) and float(c2["open"]) <= float(c1["close"]):
            pats.append("看涨吞没")
        if float(c1["close"]) > float(c1["open"]) and float(c2["close"]) < float(c2["open"]) and float(c2["open"]) >= float(c1["close"]) and float(c2["close"]) <= float(c1["open"]):
            pats.append("看跌吞没")
        if pats:
            bits.append("转折K：" + "/".join(pats))
    bits.append("只质量不升门；离场EMA20缺口沿用50；初始止损先触发则不等缺口")
    out.append({"name": "MACD·首次回踩0轴·质量", "text": "；".join(bits), "side": None})
    return out



def _range_edge_notes(bars: list[dict[str, float]], state: str | None, atr: float) -> list[dict[str, Any]]:
    """第140：震荡边沿/中间不追/突破尝试不追强K。"""
    out: list[dict[str, Any]] = []
    if atr <= 0 or len(bars) < 20:
        return out
    if state != "range":
        return out
    win = bars[-40:]
    hi = max(float(b["high"]) for b in win)
    lo = min(float(b["low"]) for b in win)
    mid = (hi + lo) / 2
    last = bars[-1]
    c = float(last["close"])
    width = hi - lo
    if width <= 0:
        return out
    pos = (c - lo) / width
    bits = ["震荡：反复/重叠/推进后回原区；位置比信号；与127日线震荡跳过并列不选边"]
    if pos <= 0.2:
        bits.append("近下沿·边沿低进高出短线备注（不据此开仓）")
    elif pos >= 0.8:
        bits.append("近上沿·边沿低进高出/不顶追多备注")
    else:
        bits.append("中间位置·不追")
    # 强动能刺破尝试
    body = _body(last)
    if (float(last["high"]) >= hi - 0.1 * atr or float(last["low"]) <= lo + 0.1 * atr) and body >= 0.7 * atr:
        bits.append("突破尝试强动能K·不追，可等回踩")
    bits.append("宽损窄盈无距离·不改既有1:2")
    out.append({"name": "震荡边沿纪律", "text": "；".join(bits), "side": None})
    return out


def _complex_pb_three_notes(bars: list[dict[str, float]], side: str | None, atr: float, pullback_class: str | None) -> list[dict[str, Any]]:
    """第133：复杂回调三种分项标注不合成。"""
    out: list[dict[str, Any]] = []
    if atr <= 0 or len(bars) < 30 or side not in ("long", "short"):
        return out
    if pullback_class and pullback_class != "复杂":
        # 仍可提示未判复杂
        pass
    tags = []
    # 三推：近段反向折三次且末折变弱
    highs, lows = _swings(bars[-LOOKBACK:], SWING_N)
    if side == "long" and len(lows) >= 3:
        a, b, c = lows[-3][1], lows[-2][1], lows[-1][1]
        if c <= b <= a + 1e-12 or (b < a and c < b):
            # 第三次下探变弱：幅度减小
            if abs(b - a) > 0 and abs(c - b) < 0.85 * abs(b - a):
                tags.append("三推衰竭候选（结合SB观察，本篇无新SB几何）")
    if side == "short" and len(highs) >= 3:
        a, b, c = highs[-3][1], highs[-2][1], highs[-1][1]
        if c >= b >= a - 1e-12 or (b > a and c > b):
            if abs(b - a) > 0 and abs(c - b) < 0.85 * abs(b - a):
                tags.append("三推衰竭候选（结合SB观察，本篇无新SB几何）")
    # 通道式：近段高低同向倾斜
    win = bars[-16:]
    n = len(win)
    xs = list(range(n))
    def slope(ys):
        mx = sum(xs) / n
        my = sum(ys) / n
        den = sum((x - mx) ** 2 for x in xs) or 1.0
        return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den
    sh = slope([float(b["high"]) for b in win])
    sl = slope([float(b["low"]) for b in win])
    if side == "long" and sh < 0 and sl < 0:
        tags.append("通道式回调候选·左极值/右破线回踩并列考虑（vs旗形左备查）")
    if side == "short" and sh > 0 and sl > 0:
        tags.append("通道式回调候选·左极值/右破线回踩并列考虑（vs旗形左备查）")
    # 背驰式：离开段幅度 < 进入段（启发式）
    if len(bars) >= 24:
        a_seg = bars[-24:-12]
        b_seg = bars[-12:]
        a_rng = max(float(b["high"]) for b in a_seg) - min(float(b["low"]) for b in a_seg)
        b_rng = max(float(b["high"]) for b in b_seg) - min(float(b["low"]) for b in b_seg)
        if a_rng > 0 and b_rng < 0.85 * a_rng:
            tags.append("背驰式回调候选a-中枢-b（作者偏爱不当默认）")
    if not tags and pullback_class == "复杂":
        tags.append("复杂回调已判·三种结构未齐，分项不合成")
    if tags:
        out.append({"name": "复杂回调三种", "text": "；".join(tags) + "；分别标注不合成", "side": None})
    return out


def _reversal_four_gates_notes(bars: list[dict[str, float]], side: str | None, atr: float, chart: dict[str, Any], state: str | None) -> list[dict[str, Any]]:
    """第135：反转四关；前三关加减分；空间一票否决；看涨消失不反手。"""
    out: list[dict[str, Any]] = []
    if atr <= 0 or len(bars) < 20:
        return out
    # 噪音控制：仅结构破坏/明确反向讨论时标注
    if state not in ("broken", "range") and side in ("long", "short"):
        # 常规顺势持有不刷四关
        return out
    bits = []
    # 大背景：本机无更大周期数据时只备注
    bits.append("大背景：更大周期是否支持反向·只加分/不加（本机单图不合成）")
    # 反向动能
    seg = bars[-12:]
    against = 0
    for b in seg:
        if side == "long" and float(b["close"]) < float(b["open"]):
            against += 1
        if side == "short" and float(b["close"]) > float(b["open"]):
            against += 1
    if against >= 7:
        bits.append("反向动能：近段偏强·可加分")
    else:
        bits.append("反向动能：未明显强·可不加分")
    # 突破延续
    highs, lows = _swings(bars[-LOOKBACK:], SWING_N)
    cont = False
    if side == "long" and lows and float(bars[-1]["close"]) < float(lows[-1][1]) - 0.05 * atr:
        # 跌破后是否维持
        cont = all(float(b["close"]) <= float(lows[-1][1]) + 0.2 * atr for b in bars[-3:])
        bits.append("突破延续：" + ("维持中·可加分" if cont else "迅速拉回/未维持·可不加分"))
    elif side == "short" and highs and float(bars[-1]["close"]) > float(highs[-1][1]) + 0.05 * atr:
        cont = all(float(b["close"]) >= float(highs[-1][1]) - 0.2 * atr for b in bars[-3:])
        bits.append("突破延续：" + ("维持中·可加分" if cont else "迅速拉回/未维持·可不加分"))
    else:
        bits.append("突破延续：未见清晰反向突破延续")
    # 剩余空间一票否决（到最近摆动）
    last = float(bars[-1]["close"])
    veto = False
    if highs and lows:
        room = abs(float(highs[-1][1]) - last) if side == "short" else abs(last - float(lows[-1][1]))
        if room < 0.8 * atr:
            veto = True
            bits.append(f"盈亏比/剩余空间一票否决：距近摆动仅≈{room:.6g}（<{0.8*atr:.6g}）")
        else:
            bits.append(f"剩余空间≈{room:.6g}·未触发一票否决阈值启发式")
    if state == "broken" or (side is None and state in ("broken", "range")):
        bits.append("趋势终结/看涨消失→立刻停手，不等于马上做空")
    bits.append("MACD只质量；四关不合成总分")
    name = "反转四关"
    if veto:
        name = "反转四关·一票否决"
    out.append({"name": name, "text": "；".join(bits), "side": None})
    return out


def _fib_second_stabilize_notes(bars: list[dict[str, float]], side: str | None, atr: float) -> list[dict[str, Any]]:
    """第131：0.705–0.79 二次企稳 + 3K/双K。"""
    out: list[dict[str, Any]] = []
    if side != "long" or atr <= 0 or len(bars) < 40:
        return out
    highs, lows = _swings(bars[-LOOKBACK:], SWING_N)
    if len(highs) < 1 or len(lows) < 1:
        return out
    hi_i, hi_v = highs[-1]
    prev = [v for i, v in lows if i < hi_i]
    if not prev:
        return out
    lo_v = prev[-1]
    rng = hi_v - lo_v
    if rng <= 0:
        return out
    z_hi = hi_v - 0.705 * rng
    z_lo = hi_v - 0.79 * rng
    if z_lo > z_hi:
        z_lo, z_hi = z_hi, z_lo
    # 统计进入区间次数（收盘）
    visits = []
    for i, b in enumerate(bars[-60:]):
        c = float(b["close"])
        if z_lo - 0.05 * atr <= c <= z_hi + 0.05 * atr:
            visits.append(len(bars) - 60 + i)
    # 合并相邻访问为段
    entries = 0
    if visits:
        entries = 1
        for a, b in zip(visits, visits[1:]):
            if b - a > 3:
                entries += 1
    last = bars[-1]
    in_zone = z_lo - 0.05 * atr <= float(last["close"]) <= z_hi + 0.05 * atr
    bits = [f"斐0.705–0.79区≈[{z_lo:.6g},{z_hi:.6g}]；与0.5–0.618、0.382–0.618并列"]
    if entries <= 1 and in_zone:
        bits.append("第一次（或首段）到区间·不进")
    elif entries >= 2 and in_zone:
        bits.append(f"第二次回到同区间（段≈{entries}）")
        # 3K / 双K 反转粗检
        if len(bars) >= 3:
            a, b, c = bars[-3], bars[-2], bars[-1]
            # 红大绿小绿大（多）
            three = (
                float(a["close"]) > float(a["open"]) and _body(a) >= 0.45 * atr
                and float(b["close"]) < float(b["open"]) and _body(b) <= 0.55 * _body(a)
                and float(c["close"]) > float(c["open"]) and _body(c) >= 0.45 * atr
            )
            dual = float(a["close"]) > float(a["open"]) and float(b["close"]) < float(b["open"]) and _body(b) > _body(a) and float(b["close"]) <= float(a["open"])
            # dual uses last two: 红后接绿大 — use bars[-2], bars[-1]
            dual = (
                float(bars[-2]["close"]) > float(bars[-2]["open"])
                and float(bars[-1]["close"]) < float(bars[-1]["open"])
                and _body(bars[-1]) >= _body(bars[-2])
                and float(bars[-1]["close"]) <= float(bars[-2]["open"])
            )
            # For long stabilize we want bullish reversal: 绿后红大 / 看涨吞没 etc.
            dual_bull = (
                float(bars[-2]["close"]) < float(bars[-2]["open"])
                and float(bars[-1]["close"]) > float(bars[-1]["open"])
                and _body(bars[-1]) >= _body(bars[-2])
                and float(bars[-1]["close"]) >= float(bars[-2]["open"])
            )
            three_bull = (
                float(a["close"]) < float(a["open"]) and _body(a) >= 0.4 * atr
                and _body(b) <= 0.55 * _body(a)
                and float(c["close"]) > float(c["open"]) and _body(c) >= 0.4 * atr
                and float(c["close"]) > float(a["open"])
            )
            if three_bull:
                bits.append("3K反转企稳候选→可确认支撑备注（同名两形备查）")
            elif dual_bull:
                bits.append("双K反转企稳候选→可确认支撑备注")
            else:
                bits.append("第二次在区但未见3K/双K反转·仍等")
        bits.append("W形若被叫2B但未写假破→不并入74几何")
    else:
        bits.append("未在0.705–0.79区")
    out.append({"name": "二次企稳", "text": "；".join(bits), "side": None})
    return out


def _rally_four_features_notes(bars: list[dict[str, float]], side: str | None, atr: float, chart: dict[str, Any]) -> list[dict[str, Any]]:
    """第137：大涨前四特征分项；不因单特征标主升。"""
    out: list[dict[str, Any]] = []
    if atr <= 0 or len(bars) < 40:
        return out
    feats = []
    # 1 嵌套双底 + 低位长下影
    lows_p = [float(b["low"]) for b in bars[-30:]]
    if len(lows_p) >= 10:
        m1 = min(lows_p[:15])
        m2 = min(lows_p[15:])
        if abs(m1 - m2) <= 0.6 * atr:
            wick = 0
            for b in bars[-12:]:
                lower = min(float(b["open"]), float(b["close"])) - float(b["low"])
                if lower >= 1.2 * max(_body(b), 1e-12):
                    wick += 1
            if wick >= 2:
                feats.append("嵌套双底+低位长下影承接（区间套≠背驰中找背驰）")
    # 2 下降趋势线三次验证后破且回踩不回
    win = bars[-40:-5]
    if len(win) >= 15:
        highs = [(i, float(b["high"])) for i, b in enumerate(win)]
        # 简单：用前高点拟合下倾
        pts = sorted(highs, key=lambda x: -x[1])[:3]
        if len(pts) >= 3:
            pts = sorted(pts, key=lambda x: x[0])
            # 突破：最近收盘高于延长线
            x0, y0 = pts[0]
            x1, y1 = pts[-1]
            if x1 > x0 and y1 < y0:
                # 验证次数粗计触碰
                touches = 0
                for i, h in highs:
                    line = y0 + (y1 - y0) * (i - x0) / (x1 - x0)
                    if abs(h - line) <= 0.35 * atr:
                        touches += 1
                last_c = float(bars[-1]["close"])
                line_now = y0 + (y1 - y0) * ((len(win) + 4) - x0) / (x1 - x0)
                if touches >= 3 and last_c > line_now + 0.05 * atr:
                    # 回踩不回：近3根低点仍在线上方
                    if min(float(b["low"]) for b in bars[-3:]) >= line_now - 0.15 * atr:
                        feats.append(f"下降趋势线约{touches}次验证后破且回踩不回")
    # 3 EMA 压转托
    closes = [float(b["close"]) for b in bars]
    e20 = _ema(closes, 20)
    e55 = _ema(closes, 55)
    if e20 and e55 and e20[-1] is not None and e55[-1] is not None:
        if float(bars[-1]["close"]) > e20[-1] > e55[-1]:
            feats.append("EMA由压转托展示（只展示）")
    # 4 休息后 b>a
    if len(bars) >= 30:
        a = bars[-30:-15]
        b = bars[-15:]
        ar = max(float(x["high"]) for x in a) - min(float(x["low"]) for x in a)
        br = max(float(x["high"]) for x in b) - min(float(x["low"]) for x in b)
        if br > ar * 1.05:
            feats.append("休息后b>a·继续跟踪上涨备注")
    if feats:
        out.append({"name": "大涨前四特征", "text": "；".join(feats) + "；分项不因单特征标主升；等趋势位置信号齐", "side": None})
    return out


def _volume_three_phenomena_notes(bars: list[dict[str, float]], chart: dict[str, Any]) -> list[dict[str, Any]]:
    """第134：量少价远/量价背离/量大价平。"""
    out: list[dict[str, Any]] = []
    vols = []
    for b in bars[-40:]:
        v = b.get("volume")
        if v is None and isinstance(chart.get("volumes"), list):
            break
        try:
            vols.append(float(v))
        except (TypeError, ValueError):
            vols.append(0.0)
    if len(vols) < 20:
        # try chart volumes aligned
        raw = chart.get("volumes") or chart.get("volume") or []
        vols = []
        for x in raw[-40:]:
            try:
                vols.append(float(x.get("value") if isinstance(x, dict) else x))
            except (TypeError, ValueError, AttributeError):
                vols.append(0.0)
    if len(vols) < 20 or len(bars) < 20:
        return out
    seg_b = bars[-20:]
    seg_v = vols[-20:]
    v_med = sorted(seg_v)[len(seg_v)//2] or 1.0
    last_b, last_v = seg_b[-1], seg_v[-1]
    rng = _rng(last_b)
    body = _body(last_b)
    bits = []
    if rng >= 1.2 * (sum(_rng(x) for x in seg_b) / 20) and last_v <= 0.7 * v_med:
        bits.append("量少价远")
    # 价涨量缩
    if float(last_b["close"]) > float(seg_b[0]["close"]) and last_v < v_med * 0.85:
        bits.append("量价背离（价涨量缩）")
    if float(last_b["close"]) < float(seg_b[0]["close"]) and last_v < v_med * 0.85:
        bits.append("量价背离（价跌量缩）")
    if last_v >= 1.4 * v_med and body <= 0.25 * max(rng, 1e-12):
        bits.append("量大价平")
    if bits:
        out.append({"name": "量价三现象", "text": "；".join(bits) + "；≠已确认转向；不单独开平仓", "side": None})
    return out



def _breakout_three_stage_notes(bars: list[dict[str, float]], atr: float, chart: dict[str, Any]) -> list[dict[str, Any]]:
    """第148：突破前蓄势 / 突破时放量 / 突破后守住回踩。只备注，非入场开关。"""
    out: list[dict[str, Any]] = []
    if atr <= 0 or len(bars) < 20:
        return out
    highs, _lows = _swings(bars[-LOOKBACK:], SWING_N)
    if not highs:
        return out
    # 最近压力：最近摆动高点（不含末根新高则用此前）
    res_level = float(highs[-1][1])
    # 若末根已创新高，取前一个摆动高
    if len(highs) >= 2 and float(bars[-1]["high"]) >= res_level - 1e-12:
        res_level = float(highs[-2][1])
    pre = bars[-12:-2]
    if len(pre) < 5:
        return out
    # 蓄势：压力下方紧贴横盘
    near = 0
    small = 0
    for b in pre:
        hi = float(b["high"])
        if res_level - 1.2 * atr <= hi <= res_level + 0.15 * atr:
            near += 1
        if _rng(b) <= 0.8 * atr:
            small += 1
    prelude = near >= 4 and small >= 4
    last = bars[-1]
    broke = float(last["close"]) > res_level + 0.05 * atr
    # 放量：有量才比，无阈值
    vols = []
    for b in bars[-20:]:
        try:
            vols.append(float(b.get("volume") or 0))
        except (TypeError, ValueError):
            vols.append(0.0)
    vol_txt = "突破时放量：无量数据或无阈值·只质量不单独确认"
    if sum(1 for v in vols if v > 0) >= 8:
        med = sorted(vols[:-1])[len(vols[:-1]) // 2] or 1.0
        if broke and vols[-1] >= 1.3 * med:
            vol_txt = "突破时放量：突破K量相对近段偏大（无阈值·不单独确认真突破）"
        elif broke:
            vol_txt = "突破时放量：未见明显放大（无阈值·不单独确认）"
    # 突破后守住
    after_txt = "突破后·守住回踩：尚未见到突破后回踩"
    if len(bars) >= 3 and float(bars[-2]["close"]) > res_level and float(last["low"]) <= res_level + 0.25 * atr:
        if float(last["close"]) >= res_level - 0.05 * atr:
            after_txt = "突破后·守住回踩：回踩原压力未跌回＝BPB同义"
        else:
            after_txt = "突破后·守住回踩：回踩跌回压力下·假突破倾向"
    pre_txt = "突破前·蓄势：压力下方紧贴横盘" if prelude else "突破前·蓄势：未见压力下方紧贴横盘"
    bits = [pre_txt, vol_txt, after_txt, "假突破高发区：交易区间边界、趋势尾声；三段不合成；非入场开关"]
    if prelude or broke:
        out.append({"name": "突破三段筛查", "text": "；".join(bits), "side": None})
    return out


def _divergence_four_angles_notes(bars: list[dict[str, float]], side: str | None, atr: float) -> list[dict[str, Any]]:
    """第136：背驰四角度分项（空间/时间/回调深度/回调次数）；不合成；≠反转。"""
    out: list[dict[str, Any]] = []
    if atr <= 0 or len(bars) < 40 or side not in ("long", "short"):
        return out
    highs, lows = _swings(bars[-LOOKBACK:], SWING_N)
    bits = []
    # 空间：相邻同向推动幅度
    if side == "long" and len(highs) >= 2 and len(lows) >= 2:
        # 后一段上涨 vs 前一段上涨：用相邻摆动低到高
        # 简化：近段高低差 vs 前段
        a = abs(float(highs[-2][1]) - float(lows[-2][1])) if len(lows) >= 2 else 0
        b = abs(float(highs[-1][1]) - float(lows[-1][1]))
        if a > 0 and b < 0.85 * a and float(highs[-1][1]) >= float(highs[-2][1]):
            bits.append(f"空间：后段推动≈{b:.6g} < 前段≈{a:.6g}·力度减弱观察")
        else:
            bits.append("空间：相邻同向推动未明显缩短")
    elif side == "short" and len(lows) >= 2 and len(highs) >= 2:
        a = abs(float(highs[-2][1]) - float(lows[-2][1]))
        b = abs(float(highs[-1][1]) - float(lows[-1][1]))
        if a > 0 and b < 0.85 * a and float(lows[-1][1]) <= float(lows[-2][1]):
            bits.append(f"空间：后段推动≈{b:.6g} < 前段≈{a:.6g}·力度减弱观察")
        else:
            bits.append("空间：相邻同向推动未明显缩短")
    else:
        bits.append("空间：摆动不足")
    # 时间：后段K线数更多而空间不更大
    if len(highs) >= 2:
        dt_prev = abs(highs[-1][0] - (lows[-2][0] if len(lows) >= 2 else highs[-2][0]))
        dt_last = abs(len(bars[-LOOKBACK:]) - 1 - highs[-1][0])
        bits.append(f"时间：后段约{max(dt_last,1)}根 vs 前段约{max(dt_prev,1)}根（单位时间力度对照，不打分）")
    # 回调深度
    if side == "long" and len(highs) >= 1 and len(lows) >= 1:
        hi = float(highs[-1][1])
        lo = float(lows[-1][1])
        depth = (hi - lo) / max(hi - min(float(x["low"]) for x in bars[-LOOKBACK:]), 1e-12)
        bits.append(f"回调深度：近段回撤相对幅度≈{depth:.2f}（无数值口径，只观察）")
    elif side == "short" and len(lows) >= 1 and len(highs) >= 1:
        lo = float(lows[-1][1])
        hi = float(highs[-1][1])
        depth = (hi - lo) / max(max(float(x["high"]) for x in bars[-LOOKBACK:]) - lo, 1e-12)
        bits.append(f"回调深度：近段反弹相对幅度≈{depth:.2f}（无数值口径，只观察）")
    # 回调次数：反向折数
    if side == "long":
        n_pb = 0
        for i in range(1, len(lows)):
            if lows[i][0] > (highs[-1][0] if highs else 0) - 80:
                n_pb += 1
        bits.append(f"回调次数：近段反向摆动低约{min(n_pb, 8)}次（次数变多＝力度减弱佐证）")
    else:
        n_pb = len(highs[-6:])
        bits.append(f"回调次数：近段反向摆动高约{n_pb}次（次数变多＝力度减弱佐证）")
    bits.append("四项分项不合成；背驰只说明进入后半段、性价比下降，≠反转；MACD只质量")
    # 仅当出现减弱迹象才标注，避免全市场刷屏
    weak = any(("减弱" in b) or ("回调深度" in b and "≈0." in b) for b in bits)
    # 粗：空间句含 < 或 回调次数偏多
    if any("力度减弱" in b or "后段推动" in b for b in bits) or any("回调次数" in b and ("约" in b) for b in bits):
        # still too broad; require 力度减弱 or 后段推动 shorter
        if any("力度减弱" in b for b in bits):
            out.append({"name": "背驰四角度", "text": "；".join(bits), "side": None})
    return out



def _three_buy_sms_ref_notes(bars: list[dict[str, float]], atr: float) -> list[dict[str, Any]]:
    """第158：突破旧下跌重要高点（SMS）后第一次回踩，回踩低点仍在该线上方。只备注，不改第64条门4。"""
    out: list[dict[str, Any]] = []
    if atr <= 0 or len(bars) < 30:
        return out
    highs, lows = _swings(bars[-LOOKBACK:], SWING_N)
    if len(highs) < 2 or len(lows) < 1:
        return out
    # 旧下跌：更早的摆动高点高于其后低点之前的结构高
    # 取「下跌趋势里前期重要高点」：在最近低点之前的最高摆动高
    last_low_i, last_low = lows[-1]
    prior_highs = [(i, v) for i, v in highs if i < last_low_i]
    if not prior_highs:
        prior_highs = highs[:-1]
    if not prior_highs:
        return out
    sms_i, sms = max(prior_highs, key=lambda x: x[1])
    # 突破：sms 之后有收盘站上
    after = bars[sms_i + 1:] if sms_i + 1 < len(bars) else []
    # swings indices are relative to bars[-LOOKBACK:]
    work = bars[-LOOKBACK:]
    if sms_i >= len(work):
        return out
    after = work[sms_i + 1:]
    broke_at = None
    for k, b in enumerate(after):
        if float(b["close"]) > sms + 0.02 * atr:
            broke_at = k
            break
    if broke_at is None:
        return out
    post = after[broke_at + 1:]
    if len(post) < 2:
        return out
    # 第一次回踩：突破后第一段回落
    pull_low = min(float(b["low"]) for b in post)
    # 回踩发生：离开高点后有低点回落
    peak_after = max(float(b["high"]) for b in after[broke_at:])
    if peak_after <= sms:
        return out
    dipped = pull_low < peak_after - 0.3 * atr
    if not dipped:
        return out
    # 第一次回踩：回落段不重复多次深回（粗计）
    touches = 0
    in_pull = False
    for b in post:
        near = float(b["low"]) <= sms + 0.6 * atr
        if near and not in_pull:
            touches += 1
            in_pull = True
        elif not near:
            in_pull = False
    first = touches <= 1
    above = pull_low >= sms - 0.05 * atr
    # 旧结构深处：SMS 之前该段低点，不与 SMS 画成同一条
    deep = min(float(b["low"]) for b in work[:sms_i + 1]) if sms_i >= 0 else pull_low
    not_deep = pull_low > deep + 0.15 * atr
    if not (first and above and not_deep):
        return out
    txt = (
        f"突破旧下跌重要高点SMS≈{sms:.6g}后第一次回踩；回踩低点≈{pull_low:.6g}仍在该线上方，且未跌回旧结构深处≈{deep:.6g} → 潜在3买位置参照。"
        "与第64条「回抽低点不跌破中枢上边缘」并列不选边；灰色区上沿是否即SMS未说明，不画成同一条线；不改第64条门4；图注2B不并入2B。"
    )
    out.append({"name": "3买位置参照·SMS", "text": txt, "side": None})
    return out


def door_signal(
    bars: list[dict[str, float]],
    trend_side: str | None,
    in_zone: bool,
    chart: dict[str, Any] | None = None,
    atr: float = 0.0,
    active_zone: dict[str, Any] | None = None,
) -> dict[str, Any]:
    res: dict[str, Any] = {"door": "4 找信号", "found": False, "detail": "", "conflicts": [], "patterns": []}
    if len(bars) < 3:
        res["detail"] = "K 线不足"
        return res

    pats = _classic_patterns(bars)
    # Muse 扩展检测（仅关键区内）
    muse: list[dict[str, str]] = []
    # 第十六批 W底备注（潜在/成立）；成立且顺势才进 patterns
    for wn in _wbottom_notes(bars, trend_side, atr, in_zone):
        if wn.get("name") == "W底·成立" and wn.get("side") == trend_side and in_zone:
            muse.append({"name": "W底·成立", "side": wn["side"]})
        res.setdefault("quality_notes", []).append(wn)
    # 第十八批下跌延续形态
    bq, bm = _bear_continuation_notes(bars, trend_side, atr, in_zone)
    for n in bq:
        res.setdefault("quality_notes", []).append(n)
    muse.extend(bm)
    # 第十九批旗形
    fq, fm = _flag_pattern_notes(bars, trend_side, atr, in_zone)
    for n in fq:
        res.setdefault("quality_notes", []).append(n)
        # 左侧明确不进 muse
        if n.get("name") == "旗形未终结·左侧":
            pass
    muse.extend(fm)
    if in_zone and trend_side:
        for det in (
            _detect_dd(bars, trend_side, atr, chart),
            _detect_2b(bars, trend_side, active_zone, atr),
            _detect_turtle_soup(bars, trend_side, atr),
            _detect_fib_second(bars, trend_side, atr),
            _detect_sb(bars, trend_side, active_zone, atr),
            _detect_bpb(bars, trend_side, active_zone, atr),
            _detect_isolated_pivot_twice(bars, trend_side, atr),
            _detect_fractal(bars),
        ):
            if det:
                muse.append(det)
    # 第十一批：回踩EMA20（区内才进信号；区外仅质量）
    if trend_side:
        e20p = _detect_ema20_pullback(bars, trend_side, atr, in_zone)
        if e20p:
            if e20p.get("quality_only"):
                res.setdefault("quality_notes", []).append(
                    {"name": "回踩EMA20", "text": e20p["name"], "side": None}
                )
            elif in_zone:
                muse.append({"name": e20p["name"], "side": e20p["side"]})
        stk = _signal_plus_trend_k(bars, trend_side)
        if stk and in_zone:
            if stk.get("conflict_22_31"):
                res.setdefault("conflicts", []).append({
                    "layer": "4 找信号",
                    "sources": [
                        "第十批第22条：入场K须突破信号K极值",
                        "第十一批第31条：确认趋势K可内包于信号K",
                    ],
                })
            muse.append({"name": stk["name"], "side": stk["side"]})
    pats = pats + muse
    # 去重同名
    seen = set()
    uniq: list[dict[str, str]] = []
    for p in pats:
        key = (p["name"], p["side"])
        if key in seen:
            continue
        seen.add(key)
        uniq.append(p)
    pats = uniq

    # 第十批：入场K确认（2026-12-09 起为硬门槛：未确认不算 found，只展示、不开仓）
    ek = _entry_k_confirm(bars, trend_side)
    if ek:
        res.setdefault("quality_notes", []).append(ek)

    aligned = [p for p in pats if trend_side and p["side"] == trend_side]
    against = [p for p in pats if trend_side and p["side"] != trend_side]
    res["patterns"] = pats
    if not in_zone:
        res["detail"] = "不在关键区内，不看入场信号" + (f"（出现：{'、'.join(p['name'] for p in pats)}，不算）" if pats else "")
        return res
    if aligned and against:
        res["conflicts"] = [{"layer": "4 找信号", "sources": [f"{p['name']}（{'多' if p['side']=='long' else '空'}）" for p in aligned + against]}]
        res["detail"] = "区内多空信号同时出现"
        return res
    # 第十五批 Pinbar 三条件：缺一则 Pinbar 不升 found
    pb = _pinbar_three_conditions(bars, trend_side, in_zone, atr, active_zone)
    for n in pb.get("notes") or []:
        res.setdefault("quality_notes", []).append(n)
    if aligned:
        pin_aligned = [p for p in aligned if _is_pinbar_name(p["name"])]
        non_pin = [p for p in aligned if not _is_pinbar_name(p["name"])]
        if pin_aligned and not pb.get("complete"):
            aligned_use = non_pin
            if not aligned_use:
                res["found"] = False
                res["detail"] = "Pinbar·待确认（三条件未齐，保持等）：" + "、".join(p["name"] for p in pin_aligned)
                res["signal_tags"] = [p["name"] for p in pin_aligned]
                if ek:
                    res["detail"] += "；" + ek.get("text", "")
                return res
        else:
            aligned_use = aligned
        if ek and not ek.get("ok"):
            # 2026-12-09：入场K须收盘确认（收盘突破信号K极值）才算信号成立；
            # 未确认时只展示、不开仓——此前“信号K·待确认”仍可交易，账本显示此类入场持续亏损。
            res["found"] = False
            res["detail"] = "入场K未确认，保持等：" + ek["text"]
            res["signal_tags"] = [p["name"] for p in aligned_use]
            return res
        res["found"] = True
        res["detail"] = "区内顺势信号：" + "、".join(p["name"] for p in aligned_use)
        res["signal_tags"] = [p["name"] for p in aligned_use]
        if ek:
            res["detail"] += "；" + ek["text"]
    elif against:
        res["detail"] = "区内只有逆势信号：" + "、".join(p["name"] for p in against) + "（更高层趋势优先，不算）"
    else:
        res["detail"] = "在关键区内，等待入场信号"
    return res



def _macd_quality(chart: dict[str, Any], side: str | None) -> dict[str, Any] | None:
    hist = chart.get("macd_hist") or []
    if len(hist) < 2:
        return None
    try:
        h2, h1 = float(hist[-2]["value"]), float(hist[-1]["value"])
    except (TypeError, ValueError, KeyError):
        return None
    txt = f"MACD柱 {h2:.4g} → {h1:.4g}"
    agree = None
    if side == "long":
        agree = h1 > h2
    elif side == "short":
        agree = h1 < h2
    return {"name": "MACD", "text": txt + ("（与方向一致）" if agree else "（与方向不一致，仅提示）" if agree is False else ""), "side": None}


def evaluate_chart(chart: dict[str, Any], style: str) -> dict[str, Any] | None:
    bars = _closed_candles(chart)
    if len(bars) < 30:
        return None
    iv = str(chart.get("interval") or "")
    style_meta = STYLES.get(style) or STYLES["swing"]
    # 用最近 K 线自算 ATR（图里的 ATR 可能被早期暴涨暴跌放大）
    atr = _atr(bars) or float(chart.get("atr") or 0)

    d1_ok = iv in style_meta["intervals"]
    door1 = {
        "door": "1 定周期",
        "pass": d1_ok,
        "style": style_meta["cn"],
        "detail": f"{INTERVAL_CN.get(iv, iv)} ∈ {style_meta['cn']}（{'/'.join(style_meta['intervals'])}）" if d1_ok
        else f"{INTERVAL_CN.get(iv, iv)} 不属于 {style_meta['cn']}（{'/'.join(style_meta['intervals'])}）",
    }
    d2 = door_trend(bars, chart)
    d3 = door_level(bars, chart, d2.get("side"), atr)
    d4 = door_signal(bars, d2.get("side"), bool(d3.get("in_zone")), chart=chart, atr=atr, active_zone=d3.get("active_zone"))
    quality = list(d2.get("quality") or [])
    mq = _macd_quality(chart, d2.get("side"))
    if mq:
        quality.append(mq)
    md = _macd_divergence_note(chart, d2.get("side"), bars)
    if md:
        quality.append(md)
    quality.extend(_strength_notes(bars, d2.get("side")))
    quality.extend(_weak_momentum_notes(bars, d2.get("side")))
    tr = _level_touch_resonance(bars, chart, atr)
    if tr:
        quality.append(tr)
    # 第十三批：分型强弱 / 量价 / 动能 / 3买候选
    quality.extend(_fractal_strength_notes(bars))
    quality.extend(_volume_effort_notes(bars))
    men = _momentum_efficiency_note(bars, d2.get("side"))
    if men:
        quality.append(men)
    quality.extend(_buy3_candidate_notes(bars, d2.get("side"), atr))
    # 第十四批检测
    tb = _detect_2b_geometry(bars, atr)
    if tb:
        quality.append(tb)
    quality.extend(_imbalance_notes(bars))
    quality.extend(_isolated_hold_notes(bars, atr))
    quality.extend(_supply_test_notes(bars))
    quality.extend(_buy2_candidate_notes(bars, d2.get("side"), atr))
    quality.extend(_piercing_notes(bars))
    # 第十五批：算空间只展示
    sc = _space_calc_note(bars, atr, d3.get("active_zone"), d2.get("side"))
    if sc:
        quality.append(sc)
    # 第十六批：关键区独立接触 / MACD佛手小鸭 / 结构范围≤250
    quality.extend(_independent_touch_notes(bars, atr, d3.get("active_zone")))
    quality.extend(_macd_foshan_duck_notes(chart, d2.get("side")))
    srn = _structure_range_note(bars, d2.get("side"))
    if srn:
        quality.append(srn)
    # 第十七批：盯盘位置三类
    quality.extend(_watch_position_notes(bars, atr, bool(d3.get("in_zone")), d3.get("active_zone")))
    # 第十八批：移动止盈三问 / MACD零轴质量
    quality.extend(_trailing_three_questions(bars, d2.get("side"), atr, chart))
    quality.extend(_macd_zero_axis_notes(chart, d2.get("side")))
    # 第二十批：减仓清仓 / 回调vs反转 / 区间假突破 / 271 / 日线筛选 / MACD首次回踩0轴
    quality.extend(_reduce_vs_clear_notes(bars, d2.get("side"), atr, chart))
    quality.extend(_pullback_vs_reversal_notes(bars, d2.get("side"), atr, d2.get("state"), d2.get("pullback_class")))
    quality.extend(_range_fake_breakout_notes(bars, d2.get("state"), atr))
    quality.extend(_kinetic_271_notes(bars, d2.get("side"), atr, d2.get("pullback_class")))
    quality.extend(_daily_filter_notes(chart, d2.get("side"), d2.get("state")))
    quality.extend(_macd_first_zero_retest_notes(bars, chart, d2.get("side")))
    # 第二十一批：震荡边沿 / 复杂回调三种 / 反转四关 / 二次企稳 / 大涨四特征 / 量价三现象
    quality.extend(_range_edge_notes(bars, d2.get("state"), atr))
    quality.extend(_complex_pb_three_notes(bars, d2.get("side"), atr, d2.get("pullback_class")))
    quality.extend(_reversal_four_gates_notes(bars, d2.get("side"), atr, chart, d2.get("state")))
    quality.extend(_fib_second_stabilize_notes(bars, d2.get("side"), atr))
    quality.extend(_rally_four_features_notes(bars, d2.get("side"), atr, chart))
    quality.extend(_volume_three_phenomena_notes(bars, chart))
    # 第二十二批：突破三段 / 背驰四角度
    quality.extend(_breakout_three_stage_notes(bars, atr, chart))
    quality.extend(_divergence_four_angles_notes(bars, d2.get("side"), atr))
    # 第二十三批：3买位置参照 SMS（只备注）
    quality.extend(_three_buy_sms_ref_notes(bars, atr))
    # 59 vs 80：质量层分歧点名；升格「有分歧」仅当同根同时打出量价口径分歧标签
    names = [str(q.get("name")) for q in quality if isinstance(q, dict)]
    if "量价口径分歧" in names:
        d4.setdefault("conflicts", []).append({
            "layer": "质量·量价确认/异常",
            "sources": [
                "第59条：单根量价匹配确认/异常",
                "第80条：供给测试确认/异常（反向K威胁上涨）",
            ],
        })
    # 门1两周期 vs 三层：只在RULES/看板点名，不每图升格有分歧
    # DD复核：若信号含DD且回调为复杂 → 点名与第45/51分歧
    tags = (d4.get("signal_tags") or []) + [p.get("name") for p in (d4.get("patterns") or []) if isinstance(p, dict)]
    if any("DD" in str(t) for t in tags):
        pb = d2.get("pullback_class")
        if pb == "复杂":
            quality.append({"name": "DD复核·回调类型", "text": "出现DD但回调判为复杂：第51要求简单 vs 第45不见复杂不入——有分歧，不选边", "side": None})
            conflicts = list(d2.get("conflicts") or []) + list(d4.get("conflicts") or [])
            # merge into d4 conflicts for status
            d4.setdefault("conflicts", []).append({
                "layer": "2/4 回调类型",
                "sources": [
                    "第45条：不见复杂回调不入场",
                    "第51条DD：回调一定要是简单回调",
                    "第32条：按强弱分配高1/高2（第三口径）",
                ],
            })
        elif pb == "简单":
            quality.append({"name": "DD复核·简单回调", "text": "DD+简单回调：符合第51复核；与第45a段不做并存展示", "side": None})

    # 高1/高2 选用口径并列备注（默认仍 SB 高2）
    pb = d2.get("pullback_class")
    if pb == "简单" and d2.get("side"):
        quality.append({"name": "高1/高2口径", "text": "回调简单：第32条可考虑高1；未选风格前仍按SB高2必须有效（与第22风格口径并列）", "side": None})
    elif pb == "复杂" and d2.get("side"):
        quality.append({"name": "高1/高2口径", "text": "回调复杂：第32条偏向高2；与第22稳健高2同向，默认SB高2必须有效", "side": None})
    for n in (d4.get("quality_notes") or []):
        quality.append({"name": n.get("name"), "text": n.get("text"), "side": n.get("side")})

    conflicts = list(d2.get("conflicts") or []) + list(d4.get("conflicts") or [])
    if conflicts:
        status = "有分歧"
    elif not d1_ok or not d2.get("side"):
        status = "等"
    elif not d3.get("in_zone"):
        status = "等"
    elif d4.get("found"):
        status = "可交易机会"
    else:
        status = "机会靠近"

    # 1m/5m 仅看图，不标「可交易机会」（2026-12-09 起含 5m）：
    # 1m 噪声大（回放中 1m 空单显著拖累）；5m 在 2026-12-09 纸面账本中为最大亏损周期
    #（113 笔 -500.89 USDT），此前“5m 多单样本尚可且盈利”的判断已不成立。
    if iv in ("1m", "5m") and status == "可交易机会":
        status = "机会靠近"

    if status == "等":
        if not d1_ok:
            why = "周期不在所选交易类型内"
        elif not d2.get("side"):
            why = "趋势结构不清/震荡"
        else:
            why = "不在顺势关键区"
    elif status == "有分歧":
        why = "；".join(" vs ".join(c["sources"]) for c in conflicts)
    elif status == "机会靠近":
        if iv in ("1m", "5m") and d4.get("found"):
            why = f"{iv}仅看图：区内已有信号，但不标可交易机会"
        else:
            why = "已进入顺势关键区，等入场信号"
    else:
        why = "四门对齐：" + d4.get("detail", "")

    t = int(bars[-1]["time"])
    out = {
        "symbol": chart.get("symbol"),
        "market": chart.get("market"),
        "interval": iv,
        "interval_cn": INTERVAL_CN.get(iv, iv),
        "category": chart.get("category") or "",
        "price": bars[-1]["close"],
        "bar_time": datetime.fromtimestamp(t, TZ).strftime("%Y-%m-%d %H:%M"),
        "status": status,
        "direction": ("多" if d2.get("side") == "long" else "空" if d2.get("side") == "short" else None) if status in ("可交易机会", "机会靠近") else None,
        "trend_side": d2.get("side"),
        "why": why,
        "doors": {
            "1": door1,
            "2": {k: v for k, v in d2.items() if k not in ("quality",)},
            "3": d3,
            "4": d4,
        },
        "conflicts": conflicts,
        "quality": quality,
    }
    return _enrich_panel_fields(out)


_cache_lock = threading.Lock()
_cache: dict[str, Any] = {"key": None, "data": None}




def style_for_interval(interval: str) -> str:
    iv = str(interval or "")
    for key, meta in STYLES.items():
        if iv in meta.get("intervals", []):
            return key
    return "swing"


def attach_chart_opportunity(chart: dict[str, Any], style: str | None = None) -> dict[str, Any]:
    """给 /api/chart 载荷附带四道门机会摘要，供前端画「四道门·做多/做空」。只读，不写账本。"""
    if not isinstance(chart, dict):
        return chart
    iv = str(chart.get("interval") or "")
    use_style = style or style_for_interval(iv)
    try:
        row = evaluate_chart(chart, use_style)
    except Exception as exc:  # noqa: BLE001
        chart["opportunity"] = {
            "ok": False,
            "error": str(exc),
            "status": "等",
            "direction": None,
            "style": use_style,
        }
        return chart
    if not row:
        chart["opportunity"] = {
            "ok": True,
            "status": "等",
            "direction": None,
            "why": "K 线不足或无法评估",
            "style": use_style,
            "style_cn": (STYLES.get(use_style) or {}).get("cn"),
        }
        return chart
    d4 = (row.get("doors") or {}).get("4") or {}
    chart["opportunity"] = {
        "ok": True,
        "status": row.get("status"),
        "direction": row.get("direction"),
        "trend_side": row.get("trend_side"),
        "why": row.get("why"),
        "style": use_style,
        "style_cn": (STYLES.get(use_style) or {}).get("cn"),
        "signal_tags": list(d4.get("signal_tags") or []),
        "detail": d4.get("detail") or "",
        "bar_time": row.get("bar_time"),
        "time_label": row.get("time_label") or (("无" if not row.get("bar_time") else f"{row.get('bar_time')} 北京时间")),
        "price": row.get("price"),
        "price_label": row.get("price_label") if row.get("price_label") is not None else ("无" if row.get("price") is None else str(row.get("price"))),
        "hit_groups": list(row.get("hit_groups") or []),
        "hit_group_labels": list(row.get("hit_group_labels") or []),
    }
    return chart

def build_opportunities(bundle: Any, style: str = "swing", market: str = "futures_um", category: str = "all") -> dict[str, Any]:
    if style not in STYLES:
        style = "swing"
    scanned_at = getattr(bundle, "scanned_at", None) if bundle is not None else None
    key = (scanned_at, style, market, category)
    with _cache_lock:
        if _cache["key"] == key and _cache["data"] is not None:
            return _cache["data"]
    charts = dict(getattr(bundle, "charts", None) or {}) if bundle is not None else {}
    items: list[dict[str, Any]] = []
    for ck, chart in charts.items():
        if not isinstance(chart, dict):
            continue
        if market != "all" and str(chart.get("market")) != market:
            continue
        if category != "all" and str(chart.get("category") or "") != category:
            continue
        # 门1：只评估所选交易类型对应的周期（1m 仅看图：即使扫到也不标可交易机会；5m 仍可标）
        # 2026-12-08 21:46 店小二：面板不再展示 1 分钟级别——机会列表不返回 1m 行（仅展示层；纸面逻辑不变）
        if str(chart.get("interval") or "") in DISPLAY_HIDDEN_INTERVALS:
            continue
        if str(chart.get("interval") or "") not in STYLES[style]["intervals"]:
            continue
        try:
            row = evaluate_chart(chart, style)
        except Exception as exc:  # noqa: BLE001
            row = {"symbol": chart.get("symbol"), "interval": chart.get("interval"), "status": "等", "why": f"计算失败：{exc}"}
        if row:
            items.append(row)
    items.sort(key=lambda r: (STATUS_ORDER.get(r.get("status"), 9), str(r.get("symbol")), INTERVAL_SEC.get(str(r.get("interval")), 0)))
    counts = {s: 0 for s in STATUS_ORDER}
    for r in items:
        counts[r.get("status")] = counts.get(r.get("status"), 0) + 1
    out = {
        "ok": bundle is not None,
        "read_only": True,
        "paper": "scan_consumer（纸面 entry_mode=four_door 时扫描消费可交易机会；本接口只读展示）",
        "scanned_at": scanned_at,
        "generated_at": datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "style": style,
        "style_cn": STYLES[style]["cn"],
        "styles": {
            k: {
                "cn": v["cn"],
                "intervals": [x for x in v["intervals"] if x not in DISPLAY_HIDDEN_INTERVALS],
                "desc": str(v["desc"]).replace("1分钟/5分钟", "5分钟"),
            }
            for k, v in STYLES.items()
        },
        "market": market,
        "category": category,
        "counts": counts,
        "items": items,
        # 展示层：规则库文字里的「短线1m/5m」改为「短线5m」（RULES 源数据不改）
        "rules": [
            {kk: (vv.replace("短线1m/5m", "短线5m") if isinstance(vv, str) else vv) for kk, vv in r.items()}
            for r in RULES
        ],
        "policy": "四道门顺序判定：1定周期→2价格结构趋势→3关键位→4区内信号；不做综合分；有分歧只用于真正的同层冲突（如摆动结构 vs 本机通道方向、突破立场互相打架）并列出 source；21/55/144 均线与 MACD 只做质量备注，不改状态；门1 决策权（K.Drift 第16集）：决策周期定 Setup、方向、止损，执行周期只优化进场、无权推翻决策周期，不用更大周期临时否决已定的决策周期；大周期三种用法（不纳入系统 / 作环境变量 / 要求与决策周期同频）须事前选定并接受代价。",
    }
    with _cache_lock:
        _cache["key"] = key
        _cache["data"] = out
    return out
