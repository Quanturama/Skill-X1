"""
CMC Strategy Skill: regime-classifier
BNB Hack: AI Trading Agent Edition 2026 — Track 2 submission.

Classifies BSC market regime from microstructure inputs and returns a
full trade decision spec. Deterministic — no LLM required, fully backtestable.

Entry point: run(inputs: dict) -> dict
No external dependencies. Pure Python 3.11+.
"""

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SCORE_GATE = 6.5
CONFIDENCE_GATE = 0.65
MIN_RR = 2.0
MAX_TRADE_SIZE_PCT = 0.02
RANGE_EXTENSION = 0.80   # don't enter in top/bottom 20% of 24h range
SL_BUFFER = 0.005        # 0.5% beyond day high/low
MOMENTUM_THRESHOLD = 0.002  # 0.2% — below this 5m move is noise


# ---------------------------------------------------------------------------
# Scorer — Q1-Q5 deterministic microstructure scoring
# ---------------------------------------------------------------------------

def _q1_momentum(p5m: float, p1h: float) -> tuple[int, str]:
    """
    Q1: Momentum present and timeframes aligned? (0-3 pts)
    Direction is derived here — deterministic from 5m sign.
    """
    if abs(p5m) <= MOMENTUM_THRESHOLD:
        return 0, "FLAT"
    direction = "LONG" if p5m > 0 else "SHORT"
    aligned = (p5m > 0) == (p1h > 0)
    return (3 if aligned else 1), direction


def _q2_volume(vol_ratio: float) -> int:
    """Q2: Volume confirming the move? (0-2 pts)"""
    if vol_ratio >= 1.5:
        return 2
    if vol_ratio >= 1.2:
        return 1
    return 0


def _q3_execution(spread: float, risk_flags: list) -> int:
    """Q3: Execution conditions clean? (0-2 pts)"""
    if "SPREAD_WIDE" in risk_flags:
        return 0
    if spread < 0.001:
        return 2
    return 1


def _q4_funding(funding_rate: float) -> int:
    """Q4: Funding rate not fighting the trade? (0-2 pts)"""
    abs_f = abs(funding_rate)
    if abs_f < 0.0005:
        return 2
    if abs_f < 0.001:
        return 1
    return 0


def _q5_liquidity(liquidity_score: float) -> int:
    """Q5: Liquidity sufficient to exit at size? (0-1 pt)"""
    return 1 if liquidity_score >= 0.6 else 0


def score(inputs: dict) -> dict:
    """Run Q1-Q5 scoring. Returns score, confidence, direction_bias, breakdown."""
    p5m = float(inputs.get("price_5m_change_pct", 0.0))
    p1h = float(inputs.get("price_1h_change_pct", 0.0))
    vol = float(inputs.get("volume_1h_vs_avg", 1.0))
    spread = float(inputs.get("spread", 0.001))
    flags = inputs.get("risk_flags", [])
    funding = float(inputs.get("funding_rate", 0.0))
    liq = float(inputs.get("liquidity_score", 0.5))

    q1, direction = _q1_momentum(p5m, p1h)
    breakdown = {
        "Q1": q1,
        "Q2": _q2_volume(vol),
        "Q3": _q3_execution(spread, flags),
        "Q4": _q4_funding(funding),
        "Q5": _q5_liquidity(liq),
    }
    total = float(sum(breakdown.values()))
    confidence = round(total / 10.0, 4)

    return {
        "score": total,
        "confidence": confidence,
        "direction_bias": direction,
        "passed": total >= SCORE_GATE and confidence >= CONFIDENCE_GATE,
        "breakdown": breakdown,
    }


# ---------------------------------------------------------------------------
# Regime classifier
# ---------------------------------------------------------------------------

def _classify_regime(direction_bias: str, passed: bool) -> str:
    if not passed:
        return "NOISE"
    if direction_bias == "LONG":
        return "TRENDING_LONG"
    if direction_bias == "SHORT":
        return "TRENDING_SHORT"
    return "RANGING"


# ---------------------------------------------------------------------------
# Trade constructor — 3C check + structure-anchored SL/TP
# ---------------------------------------------------------------------------

def construct_trade(scored: dict, inputs: dict, symbol: str) -> dict | None:
    """
    Build trade spec from scored inputs.
    Returns None if 3C fails or R:R < 2.0.

    C1 — Context:      direction must be LONG or SHORT
    C2 — Catalyst:     price not extended in 24h range
    C3 — Confirmation: 1h momentum aligned with direction
    """
    direction = scored["direction_bias"]
    p1h = float(inputs.get("price_1h_change_pct", 0.0))
    entry = float(inputs.get("current_price", 0.0))
    high24 = float(inputs.get("price_24h_high", 0.0))
    low24 = float(inputs.get("price_24h_low", 0.0))

    # C1
    if direction == "FLAT":
        return None

    # C2 — range position check
    range_24h = high24 - low24
    if range_24h <= 0 or entry <= 0:
        return None

    range_pos = (entry - low24) / range_24h
    if direction == "LONG" and range_pos > RANGE_EXTENSION:
        return None
    if direction == "SHORT" and range_pos < (1 - RANGE_EXTENSION):
        return None

    # C3 — 1h confirmation
    if direction == "LONG" and p1h < 0:
        return None
    if direction == "SHORT" and p1h > 0:
        return None

    # SL/TP anchored to 24h structure
    if direction == "LONG":
        sl = round(low24 * (1 - SL_BUFFER), 8)
        risk = entry - sl
        tp1 = round(entry + 2.0 * risk, 8)
        tp2 = round(entry + 3.0 * risk, 8)
    else:
        sl = round(high24 * (1 + SL_BUFFER), 8)
        risk = sl - entry
        tp1 = round(entry - 2.0 * risk, 8)
        tp2 = round(entry - 3.0 * risk, 8)

    if risk <= 0:
        return None

    rr = round(abs(tp1 - entry) / risk, 4)
    if rr < MIN_RR:
        return None

    confidence = scored["confidence"]
    size = round(min(MAX_TRADE_SIZE_PCT * confidence, MAX_TRADE_SIZE_PCT), 6)

    return {
        "direction": direction,
        "entry": entry,
        "sl_price": sl,
        "tp1_price": tp1,
        "tp2_price": tp2,
        "rr_ratio": rr,
        "position_size_pct": size,
        "entry_condition": (
            f"{direction} {symbol} @ ${entry:.6f} "
            f"when score >= 6.5 and price in 20-80% of 24h range"
        ),
    }


# ---------------------------------------------------------------------------
# Skill entry point
# ---------------------------------------------------------------------------

def run(inputs: dict) -> dict:
    """
    CMC Skills Marketplace entry point.

    Takes microstructure inputs, returns regime label + full trade spec.
    All fields always present — trade spec fields are None when no trade.

    Example:
        result = run({
            "symbol": "ADA",
            "current_price": 0.62,
            "price_24h_high": 0.65,
            "price_24h_low": 0.58,
            "price_1h_change_pct": 0.012,
            "price_5m_change_pct": 0.004,
            "volume_1h_vs_avg": 1.65,
            "spread": 0.0004,
            "funding_rate": 0.0002,
            "liquidity_score": 0.75,
            "risk_flags": [],
        })
    """
    symbol = str(inputs.get("symbol", "UNKNOWN")).upper()

    scored = score(inputs)
    regime = _classify_regime(scored["direction_bias"], scored["passed"])

    out = {
        "regime": regime,
        "score": scored["score"],
        "confidence": scored["confidence"],
        "direction_bias": scored["direction_bias"],
        "passed": scored["passed"],
        "breakdown": scored["breakdown"],
        "reasoning": (
            f"{symbol} regime={regime} score={scored['score']:.1f}/10 "
            f"direction={scored['direction_bias']} confidence={scored['confidence']:.2f}"
        ),
        "entry_condition": None,
        "sl_price": None,
        "tp1_price": None,
        "tp2_price": None,
        "rr_ratio": None,
        "position_size_pct": None,
    }

    if not scored["passed"] or scored["direction_bias"] == "FLAT":
        return out

    trade = construct_trade(scored, inputs, symbol)
    if trade is None:
        out["entry_condition"] = "3C check failed: price extended or R:R < 2.0"
        return out

    out.update({
        "entry_condition": trade["entry_condition"],
        "sl_price": trade["sl_price"],
        "tp1_price": trade["tp1_price"],
        "tp2_price": trade["tp2_price"],
        "rr_ratio": trade["rr_ratio"],
        "position_size_pct": trade["position_size_pct"],
        "reasoning": (
            f"{symbol} {trade['direction']} regime={regime} score={scored['score']:.1f}/10 "
            f"R:R={trade['rr_ratio']:.2f} entry=${trade['entry']:.6f} "
            f"SL=${trade['sl_price']:.6f} TP1=${trade['tp1_price']:.6f}"
        ),
    })

    return out
