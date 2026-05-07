"""
XAUUSD Scalper Bot v3 — Trend-Filtered Strategy
=================================================
Key improvements over previous version:
  - Trend filter: only trades WITH the trend, not against it
  - Kill switch fixed: uses equity not just balance
  - Smaller base lots: 0.01 fixed, no martingale by default
  - Cooldown: waits 60s between trades to avoid overtrading
  - Profit target: bot stops when daily profit target is hit
  - Wider RSI bands: only trades strong signals (RSI < 40 or > 60)

Requirements: pip install MetaTrader5 pandas
Run: python mt5_bot.py
"""

import time
import logging
import MetaTrader5 as mt5
import pandas as pd
from datetime import datetime

# ─────────────────────────────────────────────────────────────
#  CONFIG
# ─────────────────────────────────────────────────────────────
MT5_LOGIN    = 12345678
MT5_PASSWORD = "YourPassword"
MT5_SERVER   = "MetaQuotes-Demo"

SYMBOL    = "XAUUSD"
TIMEFRAME = mt5.TIMEFRAME_M5   # ← changed to 5-min (more reliable signals)
CANDLES   = 200

# ── Position sizing (SAFE defaults) ──────────────────────────
BASE_LOT      = 0.01   # fixed small lot — do NOT increase until profitable
MAX_POSITIONS = 3      # max 3 trades at once (down from 6)
GRID_SPACING  = 100    # wider spacing between grid levels

# ── Martingale OFF by default — too dangerous on sideways market
USE_MARTINGALE  = False
MARTINGALE_MULT = 1.5

# ── Risk / Safety ─────────────────────────────────────────────
RISK_PCT         = 0.005  # 0.5% risk per trade (halved for safety)
KILL_DRAWDOWN    = 0.05   # 5% drawdown → STOP (was 15% before — too loose)
DAILY_PROFIT_TGT = 0.03   # stop bot after 3% daily profit (lock in gains)
TP_POINTS        = 80     # wider TP gives trades room to breathe
SL_POINTS        = 40     # tighter SL cuts losses faster
TRADE_COOLDOWN   = 60     # seconds to wait between opening new trades

# ── Indicator settings ────────────────────────────────────────
RSI_PERIOD  = 14
RSI_BUY     = 40     # only buy when RSI is genuinely oversold
RSI_SELL    = 60     # only sell when RSI is genuinely overbought
BB_PERIOD   = 20
BB_STD      = 2.0
EMA_FAST    = 20     # fast EMA — short term trend
EMA_SLOW    = 50     # slow EMA — medium term trend

LOOP_SLEEP  = 3      # scan every 3 seconds
# ─────────────────────────────────────────────────────────────


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler("scalper_bot_v3.log"),
        logging.StreamHandler()
    ]
)
log = logging.getLogger(__name__)

# Track last trade time for cooldown
last_trade_time = 0


# ─────────────────────────────────────────────────────────────
#  CONNECTION
# ─────────────────────────────────────────────────────────────
def connect_mt5() -> bool:
    if not mt5.initialize():
        log.error(f"MT5 failed to initialize — {mt5.last_error()}")
        log.error("Make sure MetaTrader 5 is OPEN and logged in.")
        return False

    if MT5_LOGIN == 12345678 or MT5_PASSWORD == "YourPassword":
        account = mt5.account_info()
        if account is None:
            log.error("No MT5 account found. Log into MT5 manually first.")
            mt5.shutdown()
            return False
        log.info(f"Using open MT5 account: {account.login} on {account.server}")
    else:
        if not mt5.login(MT5_LOGIN, password=MT5_PASSWORD, server=MT5_SERVER):
            log.error(f"MT5 login failed — {mt5.last_error()}")
            mt5.shutdown()
            return False

    info = mt5.account_info()
    log.info("=" * 55)
    log.info(f"CONNECTED  Account : {info.login}")
    log.info(f"           Balance : ${info.balance:.2f}")
    log.info(f"           Broker  : {info.server}")
    log.info("=" * 55)
    return True


# ─────────────────────────────────────────────────────────────
#  INDICATORS
# ─────────────────────────────────────────────────────────────
def fetch_candles() -> pd.DataFrame:
    rates = mt5.copy_rates_from_pos(SYMBOL, TIMEFRAME, 0, CANDLES)
    if rates is None or len(rates) == 0:
        raise ValueError("No candle data — is the market open?")

    df = pd.DataFrame(rates)
    df["time"] = pd.to_datetime(df["time"], unit="s")

    # RSI
    delta    = df["close"].diff()
    gain     = delta.where(delta > 0, 0.0)
    loss     = -delta.where(delta < 0, 0.0)
    avg_gain = gain.ewm(com=RSI_PERIOD - 1, min_periods=RSI_PERIOD).mean()
    avg_loss = loss.ewm(com=RSI_PERIOD - 1, min_periods=RSI_PERIOD).mean()
    rs       = avg_gain / avg_loss.replace(0, 1e-9)
    df["rsi"] = 100 - (100 / (1 + rs))

    # Bollinger Bands
    df["bb_mid"]   = df["close"].rolling(BB_PERIOD).mean()
    bb_std         = df["close"].rolling(BB_PERIOD).std()
    df["bb_upper"] = df["bb_mid"] + BB_STD * bb_std
    df["bb_lower"] = df["bb_mid"] - BB_STD * bb_std

    # Dual EMA trend detection
    df["ema_fast"] = df["close"].ewm(span=EMA_FAST, adjust=False).mean()
    df["ema_slow"] = df["close"].ewm(span=EMA_SLOW, adjust=False).mean()

    return df


def get_trend(df: pd.DataFrame) -> str:
    """
    Determine market trend using dual EMA crossover.
    UP   = fast EMA above slow EMA = uptrend = only take BUY trades
    DOWN = fast EMA below slow EMA = downtrend = only take SELL trades
    FLAT = EMAs too close together = sideways = NO trades
    """
    last     = df.iloc[-1]
    ema_fast = last["ema_fast"]
    ema_slow = last["ema_slow"]
    diff_pct = abs(ema_fast - ema_slow) / ema_slow * 100

    # If EMAs are within 0.05% of each other = market is flat = skip
    if diff_pct < 0.05:
        return "FLAT"

    return "UP" if ema_fast > ema_slow else "DOWN"


def generate_signal(df: pd.DataFrame, trend: str) -> str:
    """
    Only trade IN the direction of the trend.
    Trend UP   → only look for BUY dips (RSI oversold)
    Trend DOWN → only look for SELL rallies (RSI overbought)
    Trend FLAT → no trades at all
    """
    if trend == "FLAT":
        return "WAIT"

    last  = df.iloc[-1]
    rsi   = last["rsi"]
    price = last["close"]
    bb_lo = last["bb_lower"]
    bb_up = last["bb_upper"]

    if pd.isna(rsi):
        return "WAIT"

    # BUY: uptrend + RSI oversold + price near lower BB
    if trend == "UP" and rsi < RSI_BUY and price <= bb_lo * 1.001:
        return "BUY"

    # SELL: downtrend + RSI overbought + price near upper BB
    if trend == "DOWN" and rsi > RSI_SELL and price >= bb_up * 0.999:
        return "SELL"

    return "WAIT"


# ─────────────────────────────────────────────────────────────
#  POSITION SIZING
# ─────────────────────────────────────────────────────────────
def calculate_lot_size(balance: float, level: int = 0) -> float:
    sym                 = mt5.symbol_info(SYMBOL)
    point               = sym.point
    lot_value_per_point = sym.trade_contract_size * point
    risk_amount         = balance * RISK_PCT
    base_lot            = risk_amount / (SL_POINTS * lot_value_per_point)
    base_lot            = max(BASE_LOT, round(base_lot, 2))

    if USE_MARTINGALE and level > 0:
        lot = base_lot * (MARTINGALE_MULT ** level)
    else:
        lot = base_lot

    return round(max(BASE_LOT, min(lot, 2.0)), 2)


# ─────────────────────────────────────────────────────────────
#  ORDER MANAGEMENT
# ─────────────────────────────────────────────────────────────
def get_open_positions() -> list:
    positions = mt5.positions_get(symbol=SYMBOL)
    if positions is None:
        return []
    return [p for p in positions if p.magic == 202401]


def place_order(order_type: int, lot: float, sl: float, tp: float) -> bool:
    global last_trade_time

    sym = mt5.symbol_info(SYMBOL)
    if sym is None:
        log.error(f"Symbol {SYMBOL} not found.")
        return False
    if not sym.visible:
        mt5.symbol_select(SYMBOL, True)

    tick  = mt5.symbol_info_tick(SYMBOL)
    price = tick.ask if order_type == mt5.ORDER_TYPE_BUY else tick.bid

    request = {
        "action"      : mt5.TRADE_ACTION_DEAL,
        "symbol"      : SYMBOL,
        "volume"      : lot,
        "type"        : order_type,
        "price"       : price,
        "sl"          : round(sl, 2),
        "tp"          : round(tp, 2),
        "deviation"   : 30,
        "magic"       : 202401,
        "comment"     : "scalper_v3",
        "type_time"   : mt5.ORDER_TIME_GTC,
        "type_filling": mt5.ORDER_FILLING_IOC,
    }

    result = mt5.order_send(request)
    if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
        code = result.retcode if result else "None"
        msg  = result.comment if result else mt5.last_error()
        log.error(f"Order FAILED — code: {code} | reason: {msg}")
        return False

    last_trade_time = time.time()
    direction = "BUY " if order_type == mt5.ORDER_TYPE_BUY else "SELL"
    log.info(
        f"ORDER PLACED  {direction} | {lot} lots | "
        f"@ {price:.2f} | SL: {sl:.2f} | TP: {tp:.2f} | "
        f"Ticket: #{result.order}"
    )
    return True


def close_all_positions(reason: str = ""):
    positions = get_open_positions()
    if not positions:
        return
    log.warning(f"CLOSING ALL {len(positions)} POSITIONS — {reason}")
    for pos in positions:
        close_type = mt5.ORDER_TYPE_SELL if pos.type == mt5.POSITION_TYPE_BUY \
                     else mt5.ORDER_TYPE_BUY
        tick  = mt5.symbol_info_tick(SYMBOL)
        price = tick.bid if pos.type == mt5.POSITION_TYPE_BUY else tick.ask
        request = {
            "action"      : mt5.TRADE_ACTION_DEAL,
            "symbol"      : SYMBOL,
            "volume"      : pos.volume,
            "type"        : close_type,
            "position"    : pos.ticket,
            "price"       : price,
            "deviation"   : 30,
            "magic"       : 202401,
            "comment"     : f"close_{reason}",
            "type_time"   : mt5.ORDER_TIME_GTC,
            "type_filling": mt5.ORDER_FILLING_IOC,
        }
        result = mt5.order_send(request)
        if result and result.retcode == mt5.TRADE_RETCODE_DONE:
            log.info(f"  Closed #{pos.ticket} | P&L: ${pos.profit:.2f}")
        else:
            log.error(f"  Failed to close #{pos.ticket}")


def should_add_grid_position(signal: str, positions: list) -> bool:
    if len(positions) >= MAX_POSITIONS:
        return False
    if len(positions) == 0:
        return True
    # Cooldown check
    if time.time() - last_trade_time < TRADE_COOLDOWN:
        return False
    point      = mt5.symbol_info(SYMBOL).point
    tick       = mt5.symbol_info_tick(SYMBOL)
    cur_price  = tick.ask if signal == "BUY" else tick.bid
    last_entry = positions[-1].price_open
    distance   = abs(cur_price - last_entry) / point
    return distance >= GRID_SPACING


# ─────────────────────────────────────────────────────────────
#  MAIN LOOP
# ─────────────────────────────────────────────────────────────
def run_bot():
    log.info("=" * 55)
    log.info("  XAUUSD Scalper Bot v3 — Trend Filtered")
    log.info(f"  Timeframe    : M5 (5 minute candles)")
    log.info(f"  Max positions: {MAX_POSITIONS}")
    log.info(f"  Kill switch  : {KILL_DRAWDOWN*100:.0f}% drawdown")
    log.info(f"  Profit target: {DAILY_PROFIT_TGT*100:.0f}% daily")
    log.info(f"  Martingale   : {'ON x' + str(MARTINGALE_MULT) if USE_MARTINGALE else 'OFF'}")
    log.info(f"  TP / SL      : {TP_POINTS}pts / {SL_POINTS}pts")
    log.info("=" * 55)

    if not connect_mt5():
        return

    start_balance = mt5.account_info().balance
    log.info(f"Starting balance: ${start_balance:.2f}")
    log.info(f"Kill switch at : ${start_balance * (1 - KILL_DRAWDOWN):.2f}")
    log.info(f"Profit target  : ${start_balance * (1 + DAILY_PROFIT_TGT):.2f}")

    try:
        while True:
            account  = mt5.account_info()
            if account is None:
                log.error("Lost MT5 connection. Retrying...")
                time.sleep(5)
                continue

            balance  = account.balance
            equity   = account.equity
            open_pos = get_open_positions()
            open_pnl = sum(p.profit for p in open_pos)
            drawdown = max(0.0, (start_balance - equity) / start_balance)
            profit   = (equity - start_balance) / start_balance

            # ── Kill switch (uses equity — catches floating losses) ──
            if drawdown >= KILL_DRAWDOWN:
                log.warning(f"KILL SWITCH — DD {drawdown*100:.1f}% >= {KILL_DRAWDOWN*100:.0f}%")
                close_all_positions("kill_switch")
                log.warning("Bot STOPPED. Do not restart until you review the log.")
                break

            # ── Daily profit target ───────────────────────────────
            if profit >= DAILY_PROFIT_TGT and len(open_pos) == 0:
                log.info(f"PROFIT TARGET HIT — {profit*100:.1f}% gained. Bot stopping.")
                break

            # ── Fetch data ────────────────────────────────────────
            try:
                df     = fetch_candles()
                trend  = get_trend(df)
                signal = generate_signal(df, trend)
                last   = df.iloc[-1]
            except Exception as e:
                log.error(f"Data error: {e}")
                time.sleep(LOOP_SLEEP)
                continue

            log.info(
                f"RSI={last['rsi']:.1f} | "
                f"Trend={trend} | "
                f"Signal={signal} | "
                f"Pos={len(open_pos)}/{MAX_POSITIONS} | "
                f"P&L=${open_pnl:.2f} | "
                f"Bal=${balance:.2f} | "
                f"DD={drawdown*100:.1f}%"
            )

            # ── Entry logic ───────────────────────────────────────
            if signal != "WAIT" and should_add_grid_position(signal, open_pos):
                level = len(open_pos)
                lot   = calculate_lot_size(balance, level)
                point = mt5.symbol_info(SYMBOL).point
                tick  = mt5.symbol_info_tick(SYMBOL)

                log.info(f"Opening layer {level+1}/{MAX_POSITIONS} | {lot} lots | Trend: {trend}")

                if signal == "BUY":
                    entry = tick.ask
                    place_order(mt5.ORDER_TYPE_BUY, lot,
                                entry - SL_POINTS * point,
                                entry + TP_POINTS * point)
                else:
                    entry = tick.bid
                    place_order(mt5.ORDER_TYPE_SELL, lot,
                                entry + SL_POINTS * point,
                                entry - TP_POINTS * point)

            time.sleep(LOOP_SLEEP)

    except KeyboardInterrupt:
        log.info("\nStopped by user (Ctrl+C)")
        try:
            if input("Close all positions? (y/n): ").strip().lower() == "y":
                close_all_positions("manual_stop")
        except Exception:
            pass
    finally:
        mt5.shutdown()
        log.info("MT5 disconnected. Full history in scalper_bot_v3.log")


if __name__ == "__main__":
    run_bot()
    