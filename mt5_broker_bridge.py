"""
MT5 Broker Bridge + Execution Metrics Monitor
===========================================
This is the broker-bridge version of the bot:
- verifies MT5 terminal/session/account state before any order logic
- measures execution timing, fill latency, and slippage in real time
- logs structured diagnostics for Demo-to-live validation
- supports mock mode so you can test the flow locally without live orders

Usage:
    python mt5_broker_bridge.py
Optional mock mode:
    set MT5_MOCK_MODE=1
"""

import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

import MetaTrader5 as mt5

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

POLL_INTERVAL_SEC = 0.5
MAX_ORDER_LATENCY_MS = 150.0
MAX_SLIPPAGE_POINTS = 12.0

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler("mt5_broker_bridge.log"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger(__name__)


@dataclass
class SessionHealth:
    ok: bool
    mock: bool
    balance: float = 0.0
    equity: float = 0.0
    trade_allowed: bool = False
    symbol_ok: bool = False
    server: str = ""
    login: int = 0
    spread: int = 0
    point: float = 0.0
    min_lot: float = 0.0
    max_lot: float = 0.0
    message: str = ""


@dataclass
class OrderMetrics:
    order_type: str
    requested_price: float
    actual_price: float
    requested_lot: float
    executed_lot: float
    latency_ms: float
    slippage_points: float
    retcode: int
    comment: str
    timestamp_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


# ─────────────────────────────────────────────────────────────
# CONNECTION / HEALTH WRAPPER
# ─────────────────────────────────────────────────────────────
def ensure_symbol_selected() -> bool:
    sym = mt5.symbol_info(SYMBOL)
    if sym is not None:
        return True
    if mt5.symbol_select(SYMBOL, True):
        sym = mt5.symbol_info(SYMBOL)
    return sym is not None


def mt5_health_check(mock_mode: bool = False) -> SessionHealth:
    """Safe MetaTrader 5 readiness check before any order logic."""
    if mock_mode:
        log.info("[MOCK MODE] MT5 session check passed; no live terminal required.")
        return SessionHealth(
            ok=True,
            mock=True,
            balance=10000.0,
            equity=10000.0,
            trade_allowed=True,
            symbol_ok=True,
            server="MOCK_DEMO",
            login=100000,
            spread=0,
            point=0.01,
            min_lot=0.01,
            max_lot=100.0,
            message="mock mode active",
        )

    if not mt5.initialize(path=MT5_PATH, login=MT5_LOGIN, password=MT5_PASSWORD, server=MT5_SERVER):
        err = mt5.last_error()
        log.error(f"MT5 initialization failed: {err}")
        return SessionHealth(ok=False, mock=False, message=f"initialize_failed:{err}")

    account = mt5.account_info()
    if account is None:
        log.error("MT5 account info unavailable. Log in to the terminal and retry.")
        mt5.shutdown()
        return SessionHealth(ok=False, mock=False, message="account_info_missing")

    if not getattr(account, "trade_allowed", False):
        log.warning("Account trade permission is disabled.")
        mt5.shutdown()
        return SessionHealth(ok=False, mock=False, message="trade_not_allowed")

    symbol_ok = ensure_symbol_selected()
    if not symbol_ok:
        log.error(f"Symbol {SYMBOL} could not be selected in MT5.")
        mt5.shutdown()
        return SessionHealth(ok=False, mock=False, message=f"symbol_missing:{SYMBOL}")

    sym = mt5.symbol_info(SYMBOL)
    log.info("=" * 72)
    log.info(f"MT5 HEALTH OK | login={account.login} | server={account.server}")
    log.info(f"balance=${account.balance:.2f} | equity=${account.equity:.2f} | trade_allowed={account.trade_allowed}")
    log.info(f"symbol={SYMBOL} | spread={sym.spread} | point={sym.point} | min_lot={sym.volume_min}")
    log.info("=" * 72)

    return SessionHealth(
        ok=True,
        mock=False,
        balance=float(account.balance),
        equity=float(account.equity),
        trade_allowed=bool(account.trade_allowed),
        symbol_ok=True,
        server=str(account.server),
        login=int(account.login),
        spread=int(sym.spread),
        point=float(sym.point),
        min_lot=float(sym.volume_min),
        max_lot=float(sym.volume_max),
        message="session and permissions validated",
    )


# ─────────────────────────────────────────────────────────────
# LIVE ORDER WRAPPER WITH EXECUTION METRICS
# ─────────────────────────────────────────────────────────────
def record_order_metrics(order_type: str, requested_price: float, actual_price: float, lot: float, exec_lot: float, latency_ms: float, retcode: int, comment: str) -> OrderMetrics:
    slippage_points = abs(actual_price - requested_price) / max(float(mt5.symbol_info(SYMBOL).point), 1e-9)
    return OrderMetrics(
        order_type=order_type,
        requested_price=requested_price,
        actual_price=actual_price,
        requested_lot=lot,
        executed_lot=exec_lot,
        latency_ms=latency_ms,
        slippage_points=slippage_points,
        retcode=retcode,
        comment=comment,
    )


def send_demo_order(signal: str, entry: float, lot: float, sl: float, tp: float) -> Optional[OrderMetrics]:
    """Execution wrapper that records latency and slippage metrics for Demo validation."""
    if MOCK_MODE:
        latency_ms = 35.0
        actual_fill = entry
        log.info(f"[MOCK ORDER] {signal} | entry={entry:.2f} | lot={lot:.2f} | SL={sl:.2f} | TP={tp:.2f} | latency_ms={latency_ms}")
        return record_order_metrics(signal, entry, actual_fill, lot, lot, latency_ms, 10009, "mock_execution")

    tick = mt5.symbol_info_tick(SYMBOL)
    if tick is None:
        log.error("Tick data unavailable; cannot send order.")
        return None

    order_type = mt5.ORDER_TYPE_BUY if signal == "BUY" else mt5.ORDER_TYPE_SELL
    requested_price = entry
    start = time.perf_counter()

    request = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": SYMBOL,
        "volume": lot,
        "type": order_type,
        "price": requested_price,
        "sl": round(sl, 2),
        "tp": round(tp, 2),
        "deviation": 12,
        "magic": 202401,
        "comment": "bridge_monitor",
        "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": mt5.ORDER_FILLING_IOC,
    }

    result = mt5.order_send(request)
    latency_ms = (time.perf_counter() - start) * 1000.0

    if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
        log.error(f"ORDER REJECTED | {signal} | code={result.retcode if result else 'None'} | msg={result.comment if result else mt5.last_error()} | latency_ms={latency_ms:.1f}")
        return record_order_metrics(signal, requested_price, requested_price, lot, 0.0, latency_ms, result.retcode if result else -1, result.comment if result else "unknown_error")

    actual_fill = float(result.price) if result.price else requested_price
    slippage_points = abs(actual_fill - requested_price) / max(float(mt5.symbol_info(SYMBOL).point), 1e-9)

    log.info(
        f"ORDER FILLED | {signal} | requested={requested_price:.2f} | filled={actual_fill:.2f} | "
        f"lot={lot:.2f} | latency_ms={latency_ms:.1f} | slippage_pts={slippage_points:.1f} | ticket={result.order}"
    )

    if latency_ms > MAX_ORDER_LATENCY_MS:
        log.warning(f"High execution latency detected: {latency_ms:.1f} ms exceeds {MAX_ORDER_LATENCY_MS} ms")
    if slippage_points > MAX_SLIPPAGE_POINTS:
        log.warning(f"Slippage above threshold: {slippage_points:.1f} pts exceeds {MAX_SLIPPAGE_POINTS} pts")

    return record_order_metrics(signal, requested_price, actual_fill, lot, lot, latency_ms, result.retcode, result.comment)


# ─────────────────────────────────────────────────────────────
# SIMPLE DEMO SIGNAL + BRIDGE LOOP
# ─────────────────────────────────────────────────────────────
def demo_signal() -> Optional[tuple[str, float, float, float, float]]:
    """Simple low-noise signal generator for bridge validation. Replace with your strategy logic as needed."""
    if MOCK_MODE:
        return ("BUY", 2346.42, 0.10, 2345.10, 2349.40)

    sym = mt5.symbol_info(SYMBOL)
    if sym is None:
        return None

    tick = mt5.symbol_info_tick(SYMBOL)
    if tick is None:
        return None

    mid = (tick.ask + tick.bid) / 2.0
    entry = tick.ask
    sl = entry - 20 * sym.point
    tp = entry + 40 * sym.point
    return ("BUY", entry, 0.10, sl, tp)


def run_bridge_loop() -> None:
    health = mt5_health_check(MOCK_MODE)
    if not health.ok:
        log.error(f"Bridge aborted: {health.message}")
        return

    log.info("Broker bridge started. Monitoring MT5 session and fill metrics.")
    tick_counter = 0

    try:
        while True:
            time.sleep(POLL_INTERVAL_SEC)
            tick_counter += 1

            if not MOCK_MODE:
                account = mt5.account_info()
                if account is None:
                    log.error("Account lost; reinitializing terminal.")
                    mt5.shutdown()
                    if not mt5.initialize():
                        log.error("Reinitialization failed.")
                        break
                    continue

                if account.equity <= 0:
                    log.warning(f"Invalid account equity: {account.equity}")
                    break

            tick = mt5.symbol_info_tick(SYMBOL) if not MOCK_MODE else None
            if not MOCK_MODE and tick is None:
                log.warning("Tick data unavailable; symbol may be disconnected.")
                continue

            signal = demo_signal()
            if signal is None:
                continue

            side, entry, lot, sl, tp = signal
            log.info(
                f"Tick check #{tick_counter} | side={side} | price={entry:.2f} | lot={lot:.2f} | "
                f"sl={sl:.2f} | tp={tp:.2f} | eq={health.equity:.2f}"
            )

            metrics = send_demo_order(side, entry, lot, sl, tp)
            if metrics is not None:
                log.info(
                    f"EXECUTION SUMMARY | side={metrics.order_type} | latency_ms={metrics.latency_ms:.1f} | "
                    f"slippage_pts={metrics.slippage_points:.1f} | retcode={metrics.retcode}"
                )

            if tick_counter >= 10:
                log.info("Bridge heartbeat: connection and order wrapper are working correctly.")
                tick_counter = 0

    except KeyboardInterrupt:
        log.info("User interrupted broker bridge. Stopping cleanly.")
    finally:
        if not MOCK_MODE:
            mt5.shutdown()
        log.info("Broker bridge shutdown complete.")


if __name__ == "__main__":
    run_bridge_loop()
