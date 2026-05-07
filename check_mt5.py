"""
MT5 Symbol Info Checker
========================
Run this BEFORE the bot to verify:
  - MT5 connects successfully
  - XAUUSD is available on your broker
  - Shows all symbol properties (point size, lot size, spread, etc.)

Run: python symbol_check.py
"""

import MetaTrader5 as mt5

# ── Step 1: Initialize MT5 ────────────────────────────────────
print("Connecting to MT5...")
if not mt5.initialize():
    print(f"ERROR: MT5 failed to initialize — {mt5.last_error()}")
    print("Make sure MetaTrader 5 is OPEN and logged in.")
    quit()

print("MT5 connected successfully.\n")

# ── Step 2: Make XAUUSD visible if it isn't already ──────────
if not mt5.symbol_select("XAUUSD", True):
    print("WARNING: Could not select XAUUSD.")
    print("In MT5: right-click Market Watch > Show All > find XAUUSD")

# ── Step 3: Get symbol info ───────────────────────────────────
info = mt5.symbol_info("XAUUSD")

if info is None:
    print("ERROR: XAUUSD not found on this broker.")
    print("Your broker may list it as GOLD, XAUUSDm, or XAUUSD.")
    mt5.shutdown()
    quit()

# ── Step 4: Print everything useful ──────────────────────────
print("=" * 55)
print("  XAUUSD Symbol Information")
print("=" * 55)

# The most important fields for the bot
print(f"\n  TRADING BASICS")
print(f"  Point size        : {info.point}")
print(f"  Digits            : {info.digits}")
print(f"  Spread (points)   : {info.spread}")
print(f"  Contract size     : {info.trade_contract_size}")
print(f"  Min lot           : {info.volume_min}")
print(f"  Max lot           : {info.volume_max}")
print(f"  Lot step          : {info.volume_step}")

print(f"\n  CURRENT PRICE")
tick = mt5.symbol_info_tick("XAUUSD")
if tick:
    print(f"  Bid               : {tick.bid}")
    print(f"  Ask               : {tick.ask}")
    print(f"  Spread $          : {round(tick.ask - tick.bid, 2)}")

print(f"\n  MARGIN & LEVERAGE")
print(f"  Margin initial    : {info.margin_initial}")
print(f"  Margin hedged     : {info.margin_hedged}")

print(f"\n  TRADE ALLOWED")
print(f"  Trade mode        : {info.trade_mode}")
print(f"  Symbol visible    : {info.visible}")

# ── Step 5: Print ALL available fields ───────────────────────
print(f"\n{'=' * 55}")
print("  ALL AVAILABLE FIELDS")
print(f"{'=' * 55}")
all_fields = [field for field in dir(info) if not field.startswith("_")]
for field in all_fields:
    try:
        value = getattr(info, field)
        if not callable(value):
            print(f"  {field:<30} : {value}")
    except Exception:
        pass

# ── Step 6: Verify the bot's lot size calculation ─────────────
print(f"\n{'=' * 55}")
print("  BOT LOT SIZE PREVIEW (1% risk, $1000 balance)")
print(f"{'=' * 55}")
balance         = 1000
risk_pct        = 0.01
sl_points       = 150
point           = info.point
lot_value       = info.trade_contract_size * point
risk_amount     = balance * risk_pct
calculated_lot  = risk_amount / (sl_points * lot_value)
calculated_lot  = round(max(info.volume_min, min(calculated_lot, info.volume_max)), 2)
print(f"  Risk amount       : ${risk_amount:.2f}")
print(f"  SL distance       : {sl_points} points")
print(f"  Lot value/point   : {lot_value:.6f}")
print(f"  Calculated lot    : {calculated_lot}")
print(f"  Min allowed lot   : {info.volume_min}")
print(f"\n  Bot will open {calculated_lot} lot trades on a $1000 balance.")

# ── Done ──────────────────────────────────────────────────────
mt5.shutdown()
print(f"\n{'=' * 55}")
print("  MT5 disconnected. Symbol check complete.")
print(f"{'=' * 55}")