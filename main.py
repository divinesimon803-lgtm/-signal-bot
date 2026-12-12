import asyncio
import datetime
import json
import logging
import os
import re
import time
from threading import Thread

from flask import Flask, jsonify
import pandas as pd
import requests
import ta
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)
from telegram.request import HTTPXRequest
import yfinance as yf

logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO
)

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
BOT_PASSCODE = os.getenv("BOT_PASSCODE")
TELEGRAM_CHANNEL_ID = os.getenv("TELEGRAM_CHANNEL_ID", TELEGRAM_CHAT_ID)

if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID or not BOT_PASSCODE:
  logging.warning(
      "Missing required environment variables (TELEGRAM_TOKEN,"
      " TELEGRAM_CHAT_ID, BOT_PASSCODE)."
  )

# ===== AURA QUANTUM - TELEGRAM MATCHES MT5 (OLD CONFIG) =====
# MT5 Config: REQUIRE_Z_HOOK=False, REQUIRE_FALLING_ADX=False,
# MIN_ATR_STRETCH=0.0, USE_H1_FILTER=False, MAX_SPREAD_ATR_PCT=0.0
# COOLDOWN=60, ADX_CAP=25.0, Z=2.0, 4 PAIRS ONLY
TIER1 = {
    "EURUSD=X": "EURUSD",
    "GBPUSD=X": "GBPUSD",
    "JPY=X": "USDJPY",
    "AUDUSD=X": "AUDUSD",
}
BTC = "BTC-USD"
MAP = {
    "EURUSD": "EURUSD=X",
    "GBPUSD": "GBPUSD=X",
    "USDJPY": "JPY=X",
    "AUDUSD": "AUDUSD=X",
    "BTCUSD": "BTC-USD",
}
MAP_REV = {v: k for k, v in MAP.items()}

STANDARD_TARGET = 1000.0
TIER2_THRESHOLD = 100.0
SWEEP_MULTIPLIER = 1.5
SWEEP_SHARE = 0.5
Z_WINDOW = 50
# --- MATCH MT5 CONFIG EXACTLY ---
Z_THRESHOLD = 2.0
Z_RESET_THRESHOLD = 1.0
ADX_MAX = 25.0
ATR_STRETCH_MIN = 0.0  # OFF in MT5
MAX_SPREAD_ATR_PCT = 0.0  # OFF in MT5
COOLDOWN_MINUTES = 60  # MT5 COOLDOWN_MINUTES
POST_TRADE_COOLDOWN = 60  # same as COOLDOWN for Telegram single timer
ATR_SL_MULT = 1.5
ATR_BE_MULT = 1.0
RR_MULT = 2.0
RISK_PCT = 0.01
MAX_LOSSES_PER_PAIR = 5
MAX_DAILY_DD_PCT = 0.05
REQUIRE_Z_HOOK = False  # MT5 OFF
REQUIRE_FALLING_ADX = False  # MT5 OFF
USE_H1_FILTER = False  # MT5 OFF

# Persistent & runtime state
balance = 20.0
sweep_base = 20.0
last_alerted_target = 0.0
standard_alerted = False
bot_active = True
day_start = 20.0
today = datetime.datetime.now(datetime.timezone.utc).date()
per_losses = {k: 0 for k in MAP_REV}
halted = {}
firm_halted = False
firm_reason = ""
last_signals = {}
active_trades = {}
last_trade_close_ts = {}
last_trade_side = {}
authorized = set()
history = []

EMOJI_PATTERN = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0001F1E6-\U0001F1FF"
    "]+",
    flags=re.UNICODE,
)

def strip_emojis(text: str) -> str:
  cleaned = EMOJI_PATTERN.sub("", text)
  cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
  return cleaned.strip()

def reset_sweep_to_balance(new_balance: float, custom_base: float | None = None) -> None:
  global balance, sweep_base, last_alerted_target
  bal = round(max(0.0, float(new_balance)), 2)
  base = round(max(0.0, float(custom_base if custom_base is not None else bal)), 2)
  balance = bal
  sweep_base = base
  last_alerted_target = 0.0
  save()

def load():
  global history, balance, sweep_base, last_alerted_target, standard_alerted
  global day_start, per_losses, halted, active_trades, authorized
  global last_trade_close_ts, last_trade_side
  if os.path.exists("history.json"):
    try:
      with open("history.json", "r") as f:
        d = json.load(f)
        history = d.get("history", [])
        balance = float(d.get("balance", 20.0))
        raw_base = d.get("sweep_base")
        sweep_base = float(raw_base) if raw_base is not None else balance
        last_alerted_target = float(d.get("last_alerted_target", 0.0))
        standard_alerted = bool(d.get("standard_alerted", False))
        day_start = float(d.get("day_start", balance))
        loaded_losses = d.get("per_losses", {})
        for k in per_losses:
          per_losses[k] = int(loaded_losses.get(k, 0))
        halted = d.get("halted", {})
        active_trades = d.get("active_trades", {})
        last_trade_close_ts = {
            k: float(v) for k, v in d.get("last_trade_close_ts", {}).items()
        }
        last_trade_side = {
            k: str(v).upper() for k, v in d.get("last_trade_side", {}).items()
        }
        authorized = {int(uid) for uid in d.get("authorized", [])}
    except Exception as e:
      logging.error(f"Load error: {e}")

def save():
  try:
    with open("history.json", "w") as f:
      json.dump(
          {
              "brand": "AURA QUANTUM",
              "history": history,
              "balance": balance,
              "sweep_base": sweep_base,
              "last_alerted_target": last_alerted_target,
              "standard_alerted": standard_alerted,
              "day_start": day_start,
              "per_losses": per_losses,
              "halted": halted,
              "active_trades": active_trades,
              "last_trade_close_ts": last_trade_close_ts,
              "last_trade_side": last_trade_side,
              "authorized": list(authorized),
          },
          f,
          indent=2,
      )
  except Exception as e:
    logging.error(f"Save error: {e}")

load()

def get_primary_chat_id():
  if authorized:
    return next(iter(authorized))
  if TELEGRAM_CHAT_ID:
    try:
      return int(TELEGRAM_CHAT_ID)
    except ValueError:
      return TELEGRAM_CHAT_ID
  return None

def new_day():
  global today, day_start, firm_halted, firm_reason, halted, per_losses
  nd = datetime.datetime.now(datetime.timezone.utc).date()
  if nd != today:
    today = nd
    day_start = balance
    firm_halted = False
    firm_reason = ""
    halted = {}
    for k in per_losses:
      per_losses[k] = 0
    save()

def check_firm():
  global firm_halted, firm_reason, bot_active
  new_day()
  if balance <= day_start * (1.0 - MAX_DAILY_DD_PCT):
    firm_halted = True
    firm_reason = f"Daily -{MAX_DAILY_DD_PCT * 100:.0f}% drawdown limit reached"
    bot_active = False
    save()
    return True
  return False

def get_sweep_alert():
  global last_alerted_target, sweep_base
  effective_base = sweep_base if sweep_base > 0 else balance
  target = round(effective_base * SWEEP_MULTIPLIER, 2)
  if balance >= target and target > last_alerted_target:
    last_alerted_target = target
    sweep_amt = round(balance * SWEEP_SHARE, 2)
    retain_amt = round(balance - sweep_amt, 2)
    save()
    return target, sweep_amt, retain_amt
  return None

def check_standard_milestone():
  global standard_alerted
  if balance >= STANDARD_TARGET and not standard_alerted:
    standard_alerted = True
    save()
    return True
  return False

def calc_winrate(period="weekly"):
  now = datetime.datetime.now(datetime.timezone.utc)
  cutoff = now - datetime.timedelta(days=7 if period == "weekly" else 30)
  wins = 0
  losses = 0
  net_pnl = 0.0
  for item in history:
    if "outcome" not in item:
      continue
    try:
      ts = datetime.datetime.fromisoformat(item["ts"])
      if ts.tzinfo is None:
        ts = ts.replace(tzinfo=datetime.timezone.utc)
      if ts >= cutoff:
        pnl = float(item.get("pnl", 0.0))
        net_pnl += pnl
        if item["outcome"] == "WIN":
          wins += 1
        elif item["outcome"] == "LOSS":
          losses += 1
    except Exception:
      continue
  total = wins + losses
  rate = (wins / total * 100.0) if total > 0 else 0.0
  return wins, losses, total, rate, round(net_pnl, 2)

def record(ticker, outcome, pnl):
  global balance
  new_day()
  balance = round(balance + pnl, 2)
  last_trade_close_ts[ticker] = time.time()
  if outcome == "WIN":
    per_losses[ticker] = 0
  else:
    per_losses[ticker] = per_losses.get(ticker, 0) + 1
    if per_losses[ticker] >= MAX_LOSSES_PER_PAIR:
      halted[ticker] = str(today)
  check_firm()
  save()
  return per_losses.get(ticker, 0)

def is_cooldown_active(ticker: str) -> bool:
  last_close = last_trade_close_ts.get(ticker)
  if not last_close:
    return False
  elapsed_min = (time.time() - float(last_close)) / 60.0
  return elapsed_min < COOLDOWN_MINUTES

def is_repeat_direction_blocked(ticker: str, sig: str, z_now: float) -> bool:
  prev_side = last_trade_side.get(ticker)
  if prev_side == sig and abs(z_now) > Z_RESET_THRESHOLD:
    return True
  return False

def calc_lot(ticker, sl_dist):
  risk_dollars = balance * RISK_PCT
  if sl_dist <= 0:
    return 0.01
  if ticker == "JPY=X":
    pips = sl_dist / 0.01
  elif ticker == "BTC-USD":
    return max(round(risk_dollars / sl_dist, 3), 0.001)
  else:
    pips = sl_dist * 10000
  rpl = pips * 10.0
  if rpl <= 0:
    return 0.01
  return max(round(risk_dollars / rpl, 2), 0.01)

def estimate_spread_price(ticker: str, close_p: float, atr: float) -> float:
  if atr <= 0 or close_p <= 0:
    return 0.0
  if ticker == "BTC-USD":
    return max(close_p * 0.0005, 5.0)
  if ticker == "JPY=X":
    return 0.002
  return 0.00002

def fetch(ticker, interval="15m", period="10d"):
  try:
    df = yf.download(
        tickers=ticker,
        period=period,
        interval=interval,
        progress=False,
        timeout=15,
    )
    if df is None or df.empty:
      return None
    if isinstance(df.columns, pd.MultiIndex):
      df.columns = [c[0] for c in df.columns]
    df.columns = [str(c).capitalize() for c in df.columns]
    if not all(c in df.columns for c in ["High", "Low", "Close"]):
      return None
    high = pd.to_numeric(df["High"].squeeze(), errors="coerce")
    low = pd.to_numeric(df["Low"].squeeze(), errors="coerce")
    close = pd.to_numeric(df["Close"].squeeze(), errors="coerce")
    if len(close.dropna()) < 200:
      return None
    df["atr14"] = ta.volatility.average_true_range(high, low, close, window=14)
    df["sma50"] = ta.trend.sma_indicator(close, window=50)
    df["sma200"] = ta.trend.sma_indicator(close, window=200)
    try:
      df["adx"] = ta.trend.adx(high, low, close, window=14)
    except Exception:
      df["adx"] = 15.0
    roll_mean = close.rolling(Z_WINDOW).mean()
    roll_std = close.rolling(Z_WINDOW).std().replace(0, pd.NA)
    df["z_score"] = (close - roll_mean) / roll_std
    return df
  except Exception as e:
    logging.error(f"Fetch error ({ticker}): {e}")
    return None

def get_signal(ticker):
  # MT5 uses M15 only when USE_H1_FILTER=False, so Telegram does same
  df15 = fetch(ticker, "15m", "10d")
  if df15 is None or len(df15) < Z_WINDOW + 2:
    return None

  c = df15.iloc[-2]
  p = df15.iloc[-3]

  close_p = float(c["Close"])
  z = float(c["z_score"]) if pd.notna(c["z_score"]) else 0.0
  z_prev = float(p["z_score"]) if pd.notna(p["z_score"]) else z
  atr = float(c["atr14"]) if pd.notna(c["atr14"]) else 0.0
  sma50 = float(c["sma50"]) if pd.notna(c["sma50"]) else close_p
  sma200 = float(c["sma200"]) if pd.notna(c["sma200"]) else close_p
  adx = float(c["adx"]) if pd.notna(c["adx"]) else 15.0
  adx_prev = float(p["adx"]) if pd.notna(p["adx"]) else adx
  candle = str(pd.to_datetime(df15.index[-2]))

  if atr <= 0:
    return None

  # ===== MT5 LOGIC - EXACT =====
  # MT5: z_signal_ok = (abs(z) > thresh) and z_hook_ok
  # z_hook_ok = True when REQUIRE_Z_HOOK=False, so hook is ignored
  # MT5: regime_ok = falling_adx_ok and not strong_trend
  # falling_adx_ok = True when REQUIRE_FALLING_ADX=False
  # strong_trend = adx >= ADX_CAP (25.0)
  # So regime_ok = adx < 25.0 only
  # MT5: atr_stretch is calculated but NEVER blocks when MIN_ATR_STRETCH=0.0
  # MT5: spread_ok = True when MAX_SPREAD_ATR_PCT=0.0
  # MT5: h1_ok = True when USE_H1_FILTER=False
  # MT5 does NOT have Telegram's extra SMA200 filter - removed to match
  atr_stretch = abs(close_p - sma50) / atr if atr > 0 else 0.0

  # Rule 1: Z only - MT5 style: > 2.0, not >=, no prev check
  rule_z = abs(z) > Z_THRESHOLD
  # Rule 2: ADX < 25.0 - MT5 strong_trend check
  rule_adx = adx < ADX_MAX

  # These are OFF in MT5, kept as variables only for display, never block:
  # rule_hook = abs(z) < abs(z_prev)  # OFF
  # rule_falling = adx <= adx_prev  # OFF
  # rule_stretch = atr_stretch >= 1.2  # OFF, MIN=0.0
  # rule_h1 = True  # OFF

  if not (rule_z and rule_adx):
    return None

  sig = None
  if z < -Z_THRESHOLD:
    sig = "BUY"
  elif z > Z_THRESHOLD:
    sig = "SELL"
  if not sig:
    return None

  # Spread - OFF in MT5, so skip block
  # Cooldown - MT5 60 min
  if is_cooldown_active(ticker):
    return None
  if is_repeat_direction_blocked(ticker, sig, z):
    return None

  # NO SMA200 filter, NO H1 filter - to match MT5

  sl_dist = atr * ATR_SL_MULT
  be_dist = atr * ATR_BE_MULT
  tp_dist = sl_dist * RR_MULT

  if ticker == "JPY=X":
    decimals = 2
    sl_dist = max(sl_dist, 0.02)
  elif ticker == "BTC-USD":
    decimals = 2
    sl_dist = max(sl_dist, 50.0)
  else:
    decimals = 4
    sl_dist = max(sl_dist, 0.0002)

  entry = round(close_p, decimals)
  sl = round(entry - sl_dist, decimals) if sig == "BUY" else round(entry + sl_dist, decimals)
  tp = round(entry + tp_dist, decimals) if sig == "BUY" else round(entry - tp_dist, decimals)

  score = min(abs(z) * 40.0, 99.0)
  return {
      "sig": sig,
      "entry": entry,
      "sl": sl,
      "tp": tp,
      "be_dist": be_dist,
      "decimals": decimals,
      "sl_dist": sl_dist,
      "candle": candle,
      "score": score,
      "adx": round(adx, 1),
      "adx_prev": round(adx_prev, 1),
      "z": round(z, 2),
      "z_prev": round(z_prev, 2),
      "atr_stretch": round(atr_stretch, 2),
  }

def format_channel_text(raw_text: str) -> str:
  no_emoji = strip_emojis(raw_text)
  lines = []
  for line in no_emoji.splitlines():
    s = line.strip()
    if not s:
      continue
    s = re.sub(r"\s*\|\s*Score\s+`?\d+`?", "", s)
    s = re.sub(r"\s*\|\s*Lot\s+`?[^`\s]+`?", "", s)
    s = re.sub(r"(?i)\bLot\s+`?[^`\s]+`?\s*\|?\s*", "", s)
    s = s.strip(" |")
    if s:
      lines.append(s)

  formatted_lines = []
  for line in lines:
    m = re.match(
        r"^SL\s+`?([^`\s|]+)`?\s*\|\s*TP\s+`?([^`\s|]+)`?$", line
    )
    if m:
      sl_val, tp_val = m.group(1), m.group(2)
      formatted_lines.append(f"SL: <code>{sl_val}</code>")
      formatted_lines.append(f"TP: <code>{tp_val}</code>")
      continue
    m_entry = re.match(r"^Entry\s+`?([^`\s|]+)`?$", line)
    if m_entry:
      formatted_lines.append(f"Entry: <code>{m_entry.group(1)}</code>")
      continue
    formatted_lines.append(line.replace("`", ""))

  return "\n".join(formatted_lines).strip()

flask_app = Flask(__name__)

@flask_app.route("/")
@flask_app.route("/health")
def health():
  return (
      jsonify({
          "brand": "AURA QUANTUM",
          "status": "ACTIVE" if bot_active and not firm_halted else "PAUSED",
          "balance": balance,
          "sweep_base": sweep_base,
          "next_sweep_target": round(sweep_base * SWEEP_MULTIPLIER, 2),
          "standard_milestone": STANDARD_TARGET,
          "active_trades": list(active_trades.keys()),
          "firm_halted": firm_halted,
          "halted": list(halted.keys()),
          "code": 200,
      }),
      200,
  )

def ping_loop():
  url = os.environ.get(
      "RENDER_EXTERNAL_URL", "https://signal-bot-t8ud.onrender.com/health"
  )
  while True:
    try:
      requests.get(url, timeout=10)
    except Exception:
      pass
    time.sleep(180)

def run_flask():
  flask_app.run(
      host="0.0.0.0", port=int(os.environ.get("PORT", 10000)), use_reloader=False
  )

async def btn_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
  q = update.callback_query
  await q.answer()
  if q.data == "post_to_channel":
    channel_msg = format_channel_text(q.message.text or "")
    await context.bot.send_message(
        chat_id=TELEGRAM_CHANNEL_ID,
        text=channel_msg,
        parse_mode=ParseMode.HTML,
    )
    await q.edit_message_reply_markup(reply_markup=None)
    await q.message.reply_text("Posted to channel.", parse_mode="Markdown")

async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if context.args and context.args[0] == BOT_PASSCODE:
    authorized.add(update.effective_user.id)
    save()
    tier = "Tier 1 (4 Pairs)" if balance < TIER2_THRESHOLD else "Tier 2 (+BTCUSD)"
    await update.message.reply_text(
        f"🔓 *AURA QUANTUM Ready - MT5 Match*\n"
        f"Bal: `${balance:.2f}` | Base: `${sweep_base:.2f}` | Next"
        f" {SWEEP_MULTIPLIER:g}x:"
        f" `${sweep_base * SWEEP_MULTIPLIER:.2f}`\n"
        f"Tier: `{tier}` | Risk: `1%` | Z: `>2.0` | ADX: `<25` | Hook: `OFF` | H1: `OFF` | Stretch: `OFF`",
        parse_mode="Markdown",
    )
  else:
    await update.message.reply_text(
        "🔒 Use `/start [PASSCODE]`", parse_mode="Markdown"
    )

async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if update.effective_user.id not in authorized:
    return
  state = "PAUSED" if not bot_active or firm_halted else "ACTIVE"
  halted_s = ", ".join(halted.keys()) if halted else "None"
  tracked = (
      ", ".join([
          f"{t.get('label')}({'BE' if t.get('be_alerted') else 'WAIT'})"
          for t in active_trades.values()
      ])
      if active_trades
      else "None"
  )
  per = " | ".join(
      [f"{TIER1[k]}:{v}/5" for k, v in per_losses.items() if k in TIER1]
  )
  await update.message.reply_text(
      f"📊 *AURA QUANTUM* `{state}` | Bal: `${balance:.2f}` | Day:"
      f" `${day_start:.2f}`\n"
      f"Sweep Base: `${sweep_base:.2f}` -> Target:"
      f" `${sweep_base * SWEEP_MULTIPLIER:.2f}`\n"
      f"Tracking: `{tracked}`\n"
      f"Losses: `{per}` | Halted: `{halted_s}`",
      parse_mode="Markdown",
  )

async def winrate_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if update.effective_user.id not in authorized:
    return
  mode = context.args[0].lower() if context.args else "weekly"
  if mode not in ("weekly", "monthly"):
    mode = "weekly"
  wins, losses, total, rate, net_pnl = calc_winrate(mode)
  label = "Weekly" if mode == "weekly" else "Monthly"
  await update.message.reply_text(
      f"📈 *AURA QUANTUM {label} Win Rate:* `{rate:.1f}%` (`{wins}W / {losses}L`,"
      f" `{total}` trades)\nNet P&L: `{net_pnl:+.2f}` | Use `/winrate monthly`"
      " or `/winrate weekly`.",
      parse_mode="Markdown",
  )

async def off_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
  global bot_active
  if update.effective_user.id not in authorized:
    return
  bot_active = False
  await update.message.reply_text("⏸ AURA QUANTUM paused.", parse_mode="Markdown")

async def on_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
  global bot_active
  if update.effective_user.id not in authorized:
    return
  if firm_halted:
    await update.message.reply_text(
        f"⚠️ {firm_reason}. Use `/reset`.", parse_mode="Markdown"
    )
    return
  bot_active = True
  await update.message.reply_text("▶️ AURA QUANTUM active.", parse_mode="Markdown")

async def reset_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
  global bot_active, firm_halted, firm_reason, halted, per_losses, day_start, active_trades, last_alerted_target, last_trade_close_ts, last_trade_side, sweep_base
  if update.effective_user.id not in authorized:
    return
  firm_halted = False
  firm_reason = ""
  halted = {}
  active_trades = {}
  last_trade_close_ts = {}
  last_trade_side = {}
  sweep_base = round(balance, 2)
  last_alerted_target = 0.0
  for k in per_losses:
    per_losses[k] = 0
  day_start = balance
  bot_active = True
  save()
  await update.message.reply_text(
      f"🔄 AURA QUANTUM reset complete. Bal: `${balance:.2f}` | Base:"
      f" `${sweep_base:.2f}` | Next {SWEEP_MULTIPLIER:g}x:"
      f" `${sweep_base * SWEEP_MULTIPLIER:.2f}`.",
      parse_mode="Markdown",
  )

async def balance_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if update.effective_user.id not in authorized:
    return
  if context.args:
    try:
      new_bal = round(float(context.args[0]), 2)
      custom_base = round(float(context.args[1]), 2) if len(context.args) >= 2 else new_bal
      reset_sweep_to_balance(new_bal, custom_base=custom_base)
      await update.message.reply_text(
          f"💰 *AURA QUANTUM* Bal: `${balance:.2f}` | Sweep Base:"
          f" `${sweep_base:.2f}` | Next {SWEEP_MULTIPLIER:g}x:"
          f" `${sweep_base * SWEEP_MULTIPLIER:.2f}`",
          parse_mode="Markdown",
      )
    except Exception:
      await update.message.reply_text(
          "Use: `/balance 40.00` (optional 2nd arg sets sweep base)",
          parse_mode="Markdown",
      )
  else:
    await update.message.reply_text(
        f"💰 *AURA QUANTUM* Bal: `${balance:.2f}` | Base: `${sweep_base:.2f}` |"
        f" Next {SWEEP_MULTIPLIER:g}x: `${sweep_base * SWEEP_MULTIPLIER:.2f}`",
        parse_mode="Markdown",
    )

async def sweep_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
  global balance, sweep_base, last_alerted_target
  if update.effective_user.id not in authorized:
    return
  if not context.args:
    await update.message.reply_text(
        "Use: `/sweep 20.00` after withdrawing profit.", parse_mode="Markdown"
    )
    return
  try:
    swept = round(float(context.args[0]), 2)
    if swept <= 0 or swept >= balance:
      await update.message.reply_text(
          "Sweep amount must be greater than 0 and less than current balance.",
          parse_mode="Markdown",
      )
      return
    new_bal = round(balance - swept, 2)
    reset_sweep_to_balance(new_bal, custom_base=new_bal)
    history.append({
        "type": "SWEEP",
        "swept": swept,
        "new_base": sweep_base,
        "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    })
    save()
    await update.message.reply_text(
        f"✅ *AURA QUANTUM* Swept `${swept:.2f}` | Retained Base:"
        f" `${sweep_base:.2f}` | Next {SWEEP_MULTIPLIER:g}x Target:"
        f" `${sweep_base * SWEEP_MULTIPLIER:.2f}`",
        parse_mode="Markdown",
    )
  except Exception as e:
    await update.message.reply_text(f"Error: {e}", parse_mode="Markdown")

async def clear_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if update.effective_user.id not in authorized:
    return
  args = context.args
  ticker = "EURUSD=X"
  try:
    if len(args) >= 3 and args[0].upper() in MAP:
      ticker = MAP[args[0].upper()]
      outcome = args[1].upper()
      pnl = float(args[2])
    elif len(args) >= 2:
      outcome = args[0].upper()
      pnl = float(args[1])
    else:
      await update.message.reply_text(
          "Use: `/clear EURUSD WIN 0.40` or `/clear EURUSD LOSS -0.20`",
          parse_mode="Markdown",
      )
      return

    signed_pnl = -abs(pnl) if outcome == "LOSS" else abs(pnl)
    cnt = record(ticker, outcome, signed_pnl)
    if ticker in active_trades:
      del active_trades[ticker]
    history.append({
        "ticker": ticker,
        "outcome": outcome,
        "pnl": signed_pnl,
        "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    })
    save()

    label = MAP_REV.get(ticker, ticker)
    msg = (
        f"📝 *AURA QUANTUM — {label}* `{outcome}` (`{signed_pnl:+.2f}`) |"
        f" Bal: `${balance:.2f}` | Losses: `{cnt}/5`"
    )
    if ticker in halted:
      msg += f"\n🛑 *{label}* halted (5 losses)."
    if firm_halted:
      msg += f"\n🛑 *{firm_reason}*."
    alert = get_sweep_alert()
    if alert:
      target, sweep_amt, retain_amt = alert
      msg += (
          f"\n💎 *{SWEEP_MULTIPLIER:g}X TARGET `${target:.2f}` HIT* — Sweep"
          f" `${sweep_amt:.2f}`, retain `${retain_amt:.2f}`. Run `/sweep"
          f" {sweep_amt:.2f}`."
      )
    if check_standard_milestone():
      msg += (
          "\n🏆 *100,000 CENT ($1,000) MILESTONE REACHED* — Ready to transition"
          " to Standard account."
      )
    await update.message.reply_text(msg, parse_mode="Markdown")
  except Exception as e:
    await update.message.reply_text(f"Error: {e}", parse_mode="Markdown")

async def heartbeat(app):
  while True:
    await asyncio.sleep(10800)
    chat_id = get_primary_chat_id()
    if bot_active and chat_id:
      await app.bot.send_message(
          chat_id=chat_id,
          text=(
              f"💓 *AURA QUANTUM* Bal: `${balance:.2f}` | Base:"
              f" `${sweep_base:.2f}` -> {SWEEP_MULTIPLIER:g}x:"
              f" `${sweep_base * SWEEP_MULTIPLIER:.2f}` | Active:"
              f" `{len(active_trades)}`"
          ),
          parse_mode="Markdown",
      )

async def trade_monitor_loop(app):
  while True:
    try:
      chat_id = get_primary_chat_id()
      if not bot_active or firm_halted or not chat_id:
        await asyncio.sleep(5)
        continue
      changed = False
      for ticker, trade in list(active_trades.items()):
        df = fetch(ticker, interval="15m", period="1d")
        if df is None or df.empty:
          continue
        current_price = float(df.iloc[-1]["Close"])
        sig = trade["sig"]
        entry = float(trade["entry"])
        be_dist = float(trade.get("be_dist", 0.0) or 0.0)
        decimals = int(trade.get("decimals", 2 if ticker == "JPY=X" else 4))
        if be_dist <= 0:
          continue
        if sig == "BUY":
          favorable_move = current_price - entry
          if not trade.get("be_alerted") and favorable_move >= be_dist:
            trade["be_alerted"] = True
            be_price = entry
            trade["current_sl"] = be_price
            changed = True
            await app.bot.send_message(
                chat_id=chat_id,
                text=(
                    f"🛡 *AURA QUANTUM — {trade['label']}* +{ATR_BE_MULT:g}x"
                    f" ATR reached — Move SL to breakeven"
                    f" `{be_price:.{decimals}f}`."
                ),
                parse_mode="Markdown",
            )
        elif sig == "SELL":
          favorable_move = entry - current_price
          if not trade.get("be_alerted") and favorable_move >= be_dist:
            trade["be_alerted"] = True
            be_price = entry
            trade["current_sl"] = be_price
            changed = True
            await app.bot.send_message(
                chat_id=chat_id,
                text=(
                    f"🛡 *AURA QUANTUM — {trade['label']}* +{ATR_BE_MULT:g}x"
                    f" ATR reached — Move SL to breakeven"
                    f" `{be_price:.{decimals}f}`."
                ),
                parse_mode="Markdown",
            )
      if changed:
        save()
    except Exception as e:
      logging.error(f"Monitor error: {e}")
    await asyncio.sleep(20)

async def signal_loop(app):
  while True:
    try:
      if not bot_active or firm_halted:
        await asyncio.sleep(10)
        continue
      new_day()
      chat_id = get_primary_chat_id()
      alert = get_sweep_alert()
      if alert and chat_id:
        target, sweep_amt, retain_amt = alert
        await app.bot.send_message(
            chat_id=chat_id,
            text=(
                f"💎 *AURA QUANTUM {SWEEP_MULTIPLIER:g}X TARGET"
                f" `${target:.2f}` HIT* — Sweep `${sweep_amt:.2f}`, retain"
                f" `${retain_amt:.2f}`. Run `/sweep {sweep_amt:.2f}`."
            ),
            parse_mode="Markdown",
        )
      if check_standard_milestone() and chat_id:
        await app.bot.send_message(
            chat_id=chat_id,
            text=(
                "🏆 *AURA QUANTUM: 100,000 CENT ($1,000) MILESTONE REACHED* —"
                " Ready to transition to Standard account."
            ),
            parse_mode="Markdown",
        )

      assets = dict(TIER1)
      if balance >= TIER2_THRESHOLD:
        assets[BTC] = "BTCUSD"

      for ticker, label in assets.items():
        if ticker in halted or ticker in active_trades:
          continue
        if is_cooldown_active(ticker):
          continue
        data = get_signal(ticker)
        if not data:
          continue
        cstr = data["candle"]
        if last_signals.get(ticker) != cstr:
          last_signals[ticker] = cstr
          last_trade_side[ticker] = data["sig"]
          lot = calc_lot(ticker, data["sl_dist"])
          icon = "🟢" if data["sig"] == "BUY" else "🔴"

          active_trades[ticker] = {
              "label": label,
              "sig": data["sig"],
              "entry": data["entry"],
              "tp": data["tp"],
              "current_sl": data["sl"],
              "be_dist": data["be_dist"],
              "decimals": data["decimals"],
              "be_alerted": False,
          }
          save()

          text = (
              f"⚡ *AURA QUANTUM — {label}* `{data['sig']}` {icon} |"
              f" Score `{data['score']:.0f}`\n"
              f"Entry `{data['entry']}` | Lot `{lot}`\n"
              f"SL `{data['sl']}` | TP `{data['tp']}`\n"
              f"Z `{data['z']}` | ADX `{data['adx']}` | Stretch `{data['atr_stretch']}`"
          )
          kb = InlineKeyboardMarkup([[
              InlineKeyboardButton("Post Signal", callback_data="post_to_channel")
          ]])
          if chat_id:
            await app.bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode="Markdown",
                reply_markup=kb,
            )
    except Exception as e:
      logging.error(f"Signal loop error: {e}")
      await asyncio.sleep(10)
    await asyncio.sleep(15)

async def post_init(app):
  asyncio.create_task(signal_loop(app))
  asyncio.create_task(trade_monitor_loop(app))
  asyncio.create_task(heartbeat(app))

def main():
  loop = asyncio.new_event_loop()
  asyncio.set_event_loop(loop)
  t_req = HTTPXRequest(connect_timeout=30.0, read_timeout=30.0)
  app = (
      ApplicationBuilder()
      .token(TELEGRAM_TOKEN)
      .request(t_req)
      .post_init(post_init)
      .concurrent_updates(False)
      .build()
  )

  app.add_handler(CommandHandler("start", start_cmd))
  app.add_handler(CommandHandler("status", status_cmd))
  app.add_handler(CommandHandler("winrate", winrate_cmd))
  app.add_handler(CommandHandler("balance", balance_cmd))
  app.add_handler(CommandHandler("sweep", sweep_cmd))
  app.add_handler(CommandHandler("off", off_cmd))
  app.add_handler(CommandHandler("on", on_cmd))
  app.add_handler(CommandHandler("reset", reset_cmd))
  app.add_handler(CommandHandler("clear", clear_cmd))
  app.add_handler(CallbackQueryHandler(btn_handler))

  Thread(target=run_flask, daemon=True).start()
  Thread(target=ping_loop, daemon=True).start()

  logging.info("AURA QUANTUM Blueprint Bot running.")
  app.run_polling(drop_pending_updates=True, close_loop=False)

if __name__ == "__main__":
  main()
