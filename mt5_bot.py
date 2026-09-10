"""
Low-Noise Trend-Following on H1/M15 (XAUUSD)
===========================================
Chosen strategy: Low-Noise Trend-Following on H1/M15.

Why this is the best architecture for a first production-grade MT5 bot:
- Higher-timeframe trend confirmation reduces false entries
- M15 pullback entries capture better risk-reward setups
- ATR-based stops normalize risk across volatility regimes
- IOC market execution reduces fill delay and slippage drag
- Demo-safe guard rails make local verification practical before live trading

Requirements:
    pip install MetaTrader5 pandas
Run:
    python mt5_bot.py
Optional mock-mode validation:
    set MT5_MOCK_MODE=1
"""

import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Optional

import MetaTrader5 as mt5
import pandas as pd

# ─────────────────────────────────────────────────────────────
# CONFIGURATION
# ─────────────────────────────────────────────────────────────
SYMBOL = "XAUUSD"
MT5_PATH_CANDIDATES = [
    r"C:\Program Files\MetaTrader 5\terminal64.exe",
    r"C:\Program Files\MetaTrader 5\terminal.exe",
    r"C:\Program Files (x86)\MetaTrader 5\terminal64.exe",
    r"C:\Program Files (x86)\MetaTrader 5\terminal.exe",
]
MT5_PATH = os.getenv("MT5_PATH", next((p for p in MT5_PATH_CANDIDATES if os.path.exists(p)), ""))
MT5_LOGIN = int(os.getenv("MT5_LOGIN", "112423744"))
MT5_PASSWORD = os.getenv("MT5_PASSWORD", "RIG-T1Yt")
MT5_SERVER = os.getenv("MT5_SERVER", "MetaQuotes-Demo")
MOCK_MODE = os.getenv("MT5_MOCK_MODE", "0").lower() in {"1", "true", "yes", "on"}

if os.getenv("MT5_LOGIN") is None or os.getenv("MT5_PASSWORD") is None or os.getenv("MT5_SERVER") is None:
    log = logging.getLogger(__name__)
    log.warning("Using fallback MT5 Demo defaults. Set MT5_LOGIN, MT5_PASSWORD, and MT5_SERVER in the shell or .env to match your real account.")

TIMEFRAME_H1 = mt5.TIMEFRAME_H1
TIMEFRAME_M15 = mt5.TIMEFRAME_M15

# Risk and capital controls
RISK_PER_TRADE = 0.01   # 1% equity risk per trade
MAX_DAILY_DD = 0.05     # 5% daily equity drawdown cap
MAX_CONSECUTIVE_LOS = 3
MAX_OPEN_POSITIONS = 2
MAX_SLIPPAGE_POINTS = 12
TRADE_COOLDOWN_SEC = 15.0
POLL_INTERVAL_SEC = 0.5

# ATR and trend settings
ATR_PERIOD = 14
ATR_SL_MULT = 1.5
ATR_TP_MULT = 2.5
ATR_TRAIL_MULT = 0.75
MIN_ATR_POINTS = 18

EMA_FAST = 20
EMA_SLOW = 50
EMA_H1 = 200
RSI_PERIOD = 14

# Execution safety
ENTRY_DEVIATION = 12
MIN_TRADE_VALUE = 0.01

# Macroeconomic / news guard
NEWS_BLACKOUT_WINDOWS = [(13, 30, 15, 30)]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler("mt5_low_noise_trend.log"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger(__name__)

LAST_TRADE_TS = 0.0
START_BALANCE = 0.0
TRADE_MAGIC = 202401


@dataclass
class SignalContext:
    signal: str
    entry_price: float
    stop_loss: float
    take_profit: float
    atr_points: float
    lot_size: float
    reason: str


# ─────────────────────────────────────────────────────────────
# MT5 / SESSION HEALTH CHECK
# ─────────────────────────────────────────────────────────────
def mt5_health_check(mock_mode: bool = False) -> dict:
    """Verify MT5 terminal initialization, account state, and trading permissions before entry logic."""
    if mock_mode:
        log.info("[MOCK MODE] MT5 health check passed: terminal/session simulation active.")
        return {
            "ok": True,
            "mock": True,
            "balance": 10000.0,
            "equity": 10000.0,
            "trade_allowed": True,
            "server": "MOCK_DEMO",
            "login": 100000,
        }

    if not mt5.initialize(path=MT5_PATH, login=MT5_LOGIN, password=MT5_PASSWORD, server=MT5_SERVER):
        log.error(f"MT5 initialize failed: {mt5.last_error()}")
        return {"ok": False, "mock": False}

    account = mt5.account_info()
    if account is None:
        log.error("MT5 account info is unavailable. Log into the terminal first and retry.")
        mt5.shutdown()
        return {"ok": False, "mock": False}

    trade_allowed = bool(getattr(account, "trade_allowed", False))
    if not trade_allowed:
        log.warning("Trading disabled on this MT5 account: trade_allowed=False")
        mt5.shutdown()
        return {"ok": False, "mock": False}

    sym = mt5.symbol_info(SYMBOL)
    if sym is None:
        log.warning(f"Symbol {SYMBOL} not found in Market Watch. Trying to select it.")
        if not mt5.symbol_select(SYMBOL, True):
            log.error(f"Could not select {SYMBOL} in MT5.")
            mt5.shutdown()
            return {"ok": False, "mock": False}
        sym = mt5.symbol_info(SYMBOL)

    if sym is None:
        log.error(f"Symbol {SYMBOL} still not available after selection.")
        mt5.shutdown()
        return {"ok": False, "mock": False}

    log.info("=" * 70)
    log.info(f"MT5 HEALTH OK | login={account.login} | server={account.server}")
    log.info(f"balance=${account.balance:.2f} | equity=${account.equity:.2f} | trade_allowed={trade_allowed}")
    log.info(f"symbol={SYMBOL} | spread={sym.spread} | point={sym.point} | min_volume={sym.volume_min}")
    log.info("=" * 70)

    return {
        "ok": True,
        "mock": False,
        "balance": float(account.balance),
        "equity": float(account.equity),
        "trade_allowed": trade_allowed,
        "server": str(account.server),
        "login": int(account.login),
    }


def get_symbol_info() -> Optional[object]:
    sym = mt5.symbol_info(SYMBOL)
    if sym is None:
        if mt5.symbol_select(SYMBOL, True):
            sym = mt5.symbol_info(SYMBOL)
    return sym


# ─────────────────────────────────────────────────────────────
# DATA / INDICATOR ENGINE
# ─────────────────────────────────────────────────────────────
def fetch_rates(symbol: str, timeframe: int, count: int) -> pd.DataFrame:
    rates = mt5.copy_rates_from_pos(symbol, timeframe, 0, count)
    if rates is None or len(rates) == 0:
        raise ValueError(f"No candles returned for {symbol} @ timeframe {timeframe}")

    df = pd.DataFrame(rates)
    df["time"] = pd.to_datetime(df["time"], unit="s")

    # True Range / ATR
    df["tr"] = pd.concat(
        [
            (df["high"] - df["low"]).abs(),
            (df["high"] - df["close"].shift(1)).abs(),
            (df["low"] - df["close"].shift(1)).abs(),
        ],
        axis=1,
    ).max(axis=1)
    df["atr"] = df["tr"].rolling(ATR_PERIOD).mean()

    # EMA trend structure
    df["ema_fast"] = df["close"].ewm(span=EMA_FAST, adjust=False).mean()
    df["ema_slow"] = df["close"].ewm(span=EMA_SLOW, adjust=False).mean()
    df["ema_h1"] = df["close"].ewm(span=EMA_H1, adjust=False).mean()

    # RSI
    delta = df["close"].diff()
    gain = delta.where(delta > 0, 0.0)
    loss = -delta.where(delta < 0, 0.0)
    avg_gain = gain.ewm(com=RSI_PERIOD - 1, min_periods=RSI_PERIOD).mean()
    avg_loss = loss.ewm(com=RSI_PERIOD - 1, min_periods=RSI_PERIOD).mean()
    rs = avg_gain / avg_loss.replace(0, 1e-9)
    df["rsi"] = 100 - (100 / (1 + rs))
    return df


def is_news_blackout() -> bool:
    """Conservative macro filter. Replace with a live economic calendar feed in production."""
    now = datetime.now(timezone.utc)
    for start_hour, start_minute, end_hour, end_minute in NEWS_BLACKOUT_WINDOWS:
        start_dt = now.replace(hour=start_hour, minute=start_minute, second=0, microsecond=0)
        end_dt = now.replace(hour=end_hour, minute=end_minute, second=0, microsecond=0)
        if start_dt <= now <= end_dt:
            return True
    return False


def evaluate_signal() -> Optional[SignalContext]:
    """Low-noise H1/M15 trend-following entry generator."""
    try:
        h1 = fetch_rates(SYMBOL, TIMEFRAME_H1, 200)
        m15 = fetch_rates(SYMBOL, TIMEFRAME_M15, 200)
        h1_last = h1.iloc[-1]
        m15_last = m15.iloc[-1]

        if is_news_blackout():
            log.info("[FILTER] News blackout active; skip entry.")
            return None

        sym = get_symbol_info()
        if sym is None:
            return None

        atr_points = float(m15_last["atr"]) / max(float(sym.point), 1e-9)
        if atr_points < MIN_ATR_POINTS:
            return None

        h1_up = h1_last["close"] > h1_last["ema_h1"] and h1_last["ema_fast"] > h1_last["ema_slow"]
        h1_down = h1_last["close"] < h1_last["ema_h1"] and h1_last["ema_fast"] < h1_last["ema_slow"]
        if not (h1_up or h1_down):
            return None

        tick = mt5.symbol_info_tick(SYMBOL)
        bid = float(tick.bid)
        ask = float(tick.ask)

        ema20 = float(m15_last["ema_fast"])
        ema50 = float(m15_last["ema_slow"])
        rsi = float(m15_last["rsi"])
        close = float(m15_last["close"])

        if h1_up and close > ema20 > ema50 and 52 <= rsi <= 70:
            entry = ask
            sl_points = max(ATR_SL_MULT * atr_points, 30.0)
            sl_points = min(sl_points, 120.0)
            tp_points = max(ATR_TP_MULT * atr_points, 2.0 * sl_points)
            sl = entry - sl_points * float(sym.point)
            tp = entry + tp_points * float(sym.point)
            lot_size = calculate_position_size(entry, sl)
            return SignalContext(
                signal="BUY",
                entry_price=entry,
                stop_loss=sl,
                take_profit=tp,
                atr_points=atr_points,
                lot_size=lot_size,
                reason="H1 uptrend + M15 pullback + EMA support",
            )

        if h1_down and close < ema20 < ema50 and 30 <= rsi <= 48:
            entry = bid
            sl_points = max(ATR_SL_MULT * atr_points, 30.0)
            sl_points = min(sl_points, 120.0)
            tp_points = max(ATR_TP_MULT * atr_points, 2.0 * sl_points)
            sl = entry + sl_points * float(sym.point)
            tp = entry - tp_points * float(sym.point)
            lot_size = calculate_position_size(entry, sl)
            return SignalContext(
                signal="SELL",
                entry_price=entry,
                stop_loss=sl,
                take_profit=tp,
                atr_points=atr_points,
                lot_size=lot_size,
                reason="H1 downtrend + M15 pullback + EMA resistance",
            )

        return None
    except Exception as exc:
        log.warning(f"Signal generation failed: {exc}")
        return None


# ─────────────────────────────────────────────────────────────
# POSITION SIZING / ORDER MANAGEMENT
# ─────────────────────────────────────────────────────────────
def calculate_position_size(entry: float, stop_loss: float) -> float:
    """Risk-based lot sizing: fixed % equity loss per trade."""
    sym = get_symbol_info()
    account = mt5.account_info() if not MOCK_MODE else SimpleNamespace(equity=10000.0)
    if sym is None or account is None:
        return MIN_TRADE_VALUE

    risk_amount = account.equity * RISK_PER_TRADE
    stop_distance = abs(entry - stop_loss)
    value_per_unit = sym.trade_contract_size * stop_distance
    base_lot = risk_amount / max(value_per_unit, 1e-9)
    min_lot = float(sym.volume_min)
    max_lot = float(sym.volume_max)
    clamped = max(min_lot, min(base_lot, max_lot))
    return round(clamped, 2)


def get_open_positions() -> list:
    positions = mt5.positions_get(symbol=SYMBOL)
    if positions is None:
        return []
    return [p for p in positions if p.magic == TRADE_MAGIC]


def place_order(signal: str, ctx: SignalContext) -> bool:
    """Fast market order with IOC fill to minimize slippage and partial-fill delays."""
    if MOCK_MODE:
        log.info(f"[MOCK ORDER] {signal} | entry={ctx.entry_price:.2f} | lot={ctx.lot_size:.2f} | SL={ctx.stop_loss:.2f} | TP={ctx.take_profit:.2f}")
        return True

    order_type = mt5.ORDER_TYPE_BUY if signal == "BUY" else mt5.ORDER_TYPE_SELL
    request = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": SYMBOL,
        "volume": ctx.lot_size,
        "type": order_type,
        "price": ctx.entry_price,
        "sl": round(ctx.stop_loss, 2),
        "tp": round(ctx.take_profit, 2),
        "deviation": ENTRY_DEVIATION,
        "magic": TRADE_MAGIC,
        "comment": "low_noise_trend",
        "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": mt5.ORDER_FILLING_IOC,
    }

    result = mt5.order_send(request)
    if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
        log.error(f"Order failed: code={result.retcode if result else 'None'} msg={result.comment if result else mt5.last_error()}")
        return False

    log.info(f"ORDER FILLED | {signal} | lot={ctx.lot_size:.2f} | price={ctx.entry_price:.2f} | ticket={result.order}")
    return True


def close_all_positions(reason: str = ""):
    for pos in get_open_positions():
        close_type = mt5.ORDER_TYPE_SELL if pos.type == mt5.POSITION_TYPE_BUY else mt5.ORDER_TYPE_BUY
        tick = mt5.symbol_info_tick(SYMBOL)
        price = tick.bid if pos.type == mt5.POSITION_TYPE_BUY else tick.ask
        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": SYMBOL,
            "volume": pos.volume,
            "type": close_type,
            "position": pos.ticket,
            "price": price,
            "deviation": MAX_SLIPPAGE_POINTS,
            "comment": f"close_{reason}",
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": mt5.ORDER_FILLING_IOC,
        }
        result = mt5.order_send(request)
        if result and result.retcode == mt5.TRADE_RETCODE_DONE:
            log.info(f"Closed #{pos.ticket} | P&L=${pos.profit:.2f}")


def latest_atr_points() -> float:
    """Return the current ATR value in MT5 points so trailing stops scale with volatility."""
    try:
        sym = get_symbol_info()
        if sym is None:
            return 0.0
        df = fetch_rates(SYMBOL, TIMEFRAME_M15, 100)
        atr_value = float(df["atr"].iloc[-1])
        return atr_value / max(float(sym.point), 1e-9)
    except Exception as exc:
        log.warning(f"ATR read failed for trailing stop: {exc}")
        return 0.0


def update_trailing_stop(position) -> bool:
    """Trailing stop: lock profit after 1R and then trail by 0.75 ATR."""
    tick = mt5.symbol_info_tick(SYMBOL)
    price = tick.bid if position.type == mt5.POSITION_TYPE_BUY else tick.ask
    sym = get_symbol_info()
    if sym is None:
        return False

    atr_points = latest_atr_points()
    trail_distance = max(0.75 * atr_points, 12.0)

    if position.type == mt5.POSITION_TYPE_BUY:
        risk_distance = max(abs(position.price_open - position.sl), 1e-9)
        if (price - position.price_open) >= risk_distance:
            new_sl = price - trail_distance * float(sym.point)
            if position.sl is None or new_sl > position.sl:
                request = {
                    "action": mt5.TRADE_ACTION_SLTP,
                    "position": position.ticket,
                    "symbol": SYMBOL,
                    "sl": new_sl,
                    "tp": position.tp,
                }
                result = mt5.order_send(request)
                return bool(result and result.retcode == mt5.TRADE_RETCODE_DONE)
    else:
        risk_distance = max(abs(position.price_open - position.sl), 1e-9)
        if (position.price_open - price) >= risk_distance:
            new_sl = price + trail_distance * float(sym.point)
            if position.sl is None or new_sl < position.sl:
                request = {
                    "action": mt5.TRADE_ACTION_SLTP,
                    "position": position.ticket,
                    "symbol": SYMBOL,
                    "sl": new_sl,
                    "tp": position.tp,
                }
                result = mt5.order_send(request)
                return bool(result and result.retcode == mt5.TRADE_RETCODE_DONE)
    return False


def manage_trailing_stops():
    for pos in get_open_positions():
        update_trailing_stop(pos)


# ─────────────────────────────────────────────────────────────
# MAIN STRATEGY LOOP
# ─────────────────────────────────────────────────────────────
def run_strategy() -> None:
    global LAST_TRADE_TS, START_BALANCE

    if MOCK_MODE:
        log.warning("[MOCK MODE] No live orders will be sent. This is for local flow validation only.")

    health = mt5_health_check(MOCK_MODE)
    if not health["ok"]:
        log.error("MT5 health check failed. Exiting before live order logic.")
        return

    START_BALANCE = float(health["equity"])
    log.info(f"Strategy ready. Starting equity=${START_BALANCE:.2f}")

    try:
        while True:
            time.sleep(POLL_INTERVAL_SEC)

            if MOCK_MODE:
                account = SimpleNamespace(equity=START_BALANCE, balance=START_BALANCE)
            else:
                account = mt5.account_info()
                if account is None:
                    log.error("Session lost. Reinitializing MT5.")
                    mt5.shutdown()
                    if not mt5.initialize(path=MT5_PATH, login=MT5_LOGIN, password=MT5_PASSWORD, server=MT5_SERVER):
                        log.error("MT5 reinitialization failed.")
                        return
                    continue

            equity = float(getattr(account, "equity", START_BALANCE))
            balance = float(getattr(account, "balance", START_BALANCE))
            drawdown = max(0.0, (START_BALANCE - equity) / max(START_BALANCE, 1e-9))
            if drawdown >= MAX_DAILY_DD:
                log.warning(f"Daily drawdown cap triggered: {drawdown * 100:.2f}%")
                close_all_positions("daily_drawdown")
                break

            if len(get_open_positions()) >= MAX_OPEN_POSITIONS:
                manage_trailing_stops()
                continue

            signal = evaluate_signal()
            if signal is None:
                continue

            if time.time() - LAST_TRADE_TS < TRADE_COOLDOWN_SEC:
                continue

            if signal.lot_size < MIN_TRADE_VALUE:
                log.info(f"Signal rejected: lot too small ({signal.lot_size})")
                continue

            if place_order(signal.signal, signal):
                LAST_TRADE_TS = time.time()
                log.info(f"TRADE LOG | side={signal.signal} | lot={signal.lot_size:.2f} | eq=${equity:.2f} | bal=${balance:.2f}")

            manage_trailing_stops()

    except KeyboardInterrupt:
        log.info("User requested shutdown. Closing any active positions.")
        close_all_positions("manual_stop")
    finally:
        if not MOCK_MODE:
            mt5.shutdown()
        log.info("Strategy loop ended.")


if __name__ == "__main__":
    run_strategy()
