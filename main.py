import asyncio
import datetime
import json
import logging
import math
import os
import re
import time
from threading import Thread

from flask import Flask, jsonify
import numpy as np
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

TIER1 = {
    "EURUSD=X": "EURUSD",
    "GBPUSD=X": "GBPUSD",
    "AUDUSD=X": "AUDUSD",
    "BTC-USD": "BTCUSD",
}
MAP = {
    "EURUSD": "EURUSD=X",
    "GBPUSD": "GBPUSD=X",
    "AUDUSD": "AUDUSD=X",
    "BTCUSD": "BTC-USD",
}
MAP_REV = {v: k for k, v in MAP.items()}

STANDARD_TARGET = 10000.0
SWEEP_MULTIPLIER = 1.5
SWEEP_SHARE = 0.5
SESSION_START_UTC = 7
SESSION_END_UTC = 20
ATR_SL_MULT = 1.5
MIN_SL_PIPS = 12.0
ATR_BE_MULT = 0.0
RR_MULT = 2.0
RISK_PCT = 0.01
MAX_LOSSES_PER_PAIR = 3
MAX_ENTRIES_PER_PAIR_PER_DAY = 2
MAX_TOTAL_OPEN_POSITIONS = 4
MAX_DAILY_DD_PCT = 0.05

balance = 2000.0
account_type = "STANDARD"  # STANDARD or CENT
sweep_base = 2000.0
last_alerted_target = 0.0
standard_alerted = False
bot_active = True
day_start = 2000.0
today = datetime.datetime.now(datetime.timezone.utc).date()
per_losses = {k: 0 for k in MAP_REV}
daily_entries = {k: 0 for k in MAP_REV}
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

def parse_money_arg(raw: str):
  """2000 -> (2000.0, STANDARD), 2000c / 2000C / 2000usc -> (2000.0, CENT)"""
  s = str(raw or "").strip().lower().replace(",", "").replace("$", "")
  is_cent = s.endswith("c") or s.endswith("usc") or s.endswith("cent")
  if s.endswith("usc"):
    s = s[:-3]
  elif s.endswith("cent"):
    s = s[:-4]
  elif s.endswith("c"):
    s = s[:-1]
  val = round(float(s), 2)
  return val, ("CENT" if is_cent else "STANDARD")

def fmt_money(val: float) -> str:
  if account_type == "CENT":
    return f"{float(val):,.2f} USC"
  return f"${float(val):,.2f}"

def fmt_money_signed(val: float) -> str:
  sign = "+" if float(val) >= 0 else "-"
  if account_type == "CENT":
    return f"{sign}{abs(float(val)):,.2f} USC"
  return f"{sign}${abs(float(val)):,.2f}"

def reset_sweep_to_balance(new_balance: float, custom_base: float | None = None, new_account_type: str | None = None) -> None:
  global balance, sweep_base, last_alerted_target, account_type, day_start
  if new_account_type:
    account_type = str(new_account_type).upper()
  bal = round(max(0.0, float(new_balance)), 2)
  base = round(max(0.0, float(custom_base if custom_base is not None else bal)), 2)
  balance = bal
  sweep_base = base
  day_start = bal
  last_alerted_target = 0.0
  save()

def load():
  global history, balance, account_type, sweep_base, last_alerted_target, standard_alerted
  global day_start, per_losses, daily_entries, halted, active_trades, authorized
  global last_trade_close_ts, last_trade_side
  if os.path.exists("history.json"):
    try:
      with open("history.json", "r") as f:
        d = json.load(f)
        history = d.get("history", [])
        balance = float(d.get("balance", 2000.0))
        account_type = str(d.get("account_type", "STANDARD") or "STANDARD").upper()
        if account_type not in ("STANDARD", "CENT"):
          account_type = "STANDARD"
        raw_base = d.get("sweep_base")
        sweep_base = float(raw_base) if raw_base is not None else balance
        last_alerted_target = float(d.get("last_alerted_target", 0.0))
        standard_alerted = bool(d.get("standard_alerted", False))
        day_start = float(d.get("day_start", balance))
        loaded_losses = d.get("per_losses", {})
        for k in per_losses:
          per_losses[k] = int(loaded_losses.get(k, 0))
        loaded_entries = d.get("daily_entries", {})
        for k in daily_entries:
          daily_entries[k] = int(loaded_entries.get(k, 0))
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
              "account_type": account_type,
              "sweep_base": sweep_base,
              "last_alerted_target": last_alerted_target,
              "standard_alerted": standard_alerted,
              "day_start": day_start,
              "per_losses": per_losses,
              "daily_entries": daily_entries,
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
  global today, day_start, firm_halted, firm_reason, halted, per_losses, daily_entries
  nd = datetime.datetime.now(datetime.timezone.utc).date()
  if nd != today:
    today = nd
    day_start = balance
    firm_halted = False
    firm_reason = ""
    halted = {}
    for k in per_losses:
      per_losses[k] = 0
    for k in daily_entries:
      daily_entries[k] = 0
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

def _round_down_lot(raw: float, step: float = 0.01, min_lot: float = 0.01) -> float:
  if raw <= 0:
    return min_lot
  steps = math.floor(float(raw) / step)
  out = round(steps * step, 2)
  return max(out, min_lot)

def calc_lot(ticker, sl_dist):
  # Raw units: Standard $2000 and Cent 2000 USC both risk 20.00 units = same lot
  risk_units = balance * RISK_PCT
  if sl_dist <= 0:
    return 0.01
  if ticker == "BTC-USD":
    raw = risk_units / sl_dist
    return _round_down_lot(raw, step=0.01, min_lot=0.01)
  pips = sl_dist * 10000
  rpl = pips * 10.0
  if rpl <= 0:
    return 0.01
  raw = risk_units / rpl
  return _round_down_lot(raw, step=0.01, min_lot=0.01)

def fetch(ticker, interval="15m", period="15d"):
  try:
    df = yf.download(tickers=ticker, period=period, interval=interval, progress=False, timeout=15)
    if df is None or df.empty:
      return None
    if isinstance(df.columns, pd.MultiIndex):
      df.columns = [c[0] for c in df.columns]
    df.columns = [str(c).capitalize() for c in df.columns]
    if not all(c in df.columns for c in ["Open", "High", "Low", "Close"]):
      return None
    high = pd.to_numeric(df["High"].squeeze(), errors="coerce")
    low = pd.to_numeric(df["Low"].squeeze(), errors="coerce")
    close = pd.to_numeric(df["Close"].squeeze(), errors="coerce")
    df["High"] = high
    df["Low"] = low
    df["Close"] = close
    df["Open"] = pd.to_numeric(df["Open"].squeeze(), errors="coerce")
    df["atr14"] = ta.volatility.average_true_range(high, low, close, window=14)
    df["ema50"] = close.ewm(span=50, adjust=False).mean()
    df["ema200"] = close.ewm(span=200, adjust=False).mean()
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1.0/14, adjust=False, min_periods=14).mean()
    avg_loss = loss.ewm(alpha=1.0/14, adjust=False, min_periods=14).mean()
    rsi14 = 100.0 - (100.0 / (1.0 + avg_gain / avg_loss.replace(0, pd.NA)))
    df["rsi14"] = pd.to_numeric(rsi14, errors="coerce").fillna(50.0)
    return df
  except Exception as e:
    logging.error(f"Fetch error ({ticker}): {e}")
    return None

def get_signal(ticker):
  new_day()
  if daily_entries.get(ticker, 0) >= MAX_ENTRIES_PER_PAIR_PER_DAY:
    return None
  now_utc = datetime.datetime.now(datetime.timezone.utc)
  if ticker != "BTC-USD" and not (SESSION_START_UTC <= now_utc.hour < SESSION_END_UTC):
    return None
  df15 = fetch(ticker, "15m", "15d")
  df_h1 = fetch(ticker, "1h", "60d")
  if df15 is None or len(df15) < 60:
    return None
  if df_h1 is None or len(df_h1) < 210:
    return None
  h1_c = df_h1.iloc[-2]
  if pd.isna(h1_c["Close"]) or pd.isna(h1_c["ema50"]) or pd.isna(h1_c["ema200"]):
    return None
  if float(h1_c["Close"]) > float(h1_c["ema200"]) and float(h1_c["ema50"]) > float(h1_c["ema200"]):
    h1_trend = "BUY"
  elif float(h1_c["Close"]) < float(h1_c["ema200"]) and float(h1_c["ema50"]) < float(h1_c["ema200"]):
    h1_trend = "SELL"
  else:
    return None
  c = df15.iloc[-2]
  p = df15.iloc[-3]
  if pd.isna(c["atr14"]) or pd.isna(c["rsi14"]) or pd.isna(c["ema50"]):
    return None
  atr = float(c["atr14"])
  if atr <= 0:
    return None
  # --- Spread-to-ATR Guard (matches MT5: block if spread > 25% of ATR) ---
  close_p = float(c["Close"])
  if ticker == "BTC-USD":
    est_spread = max(close_p * 0.0004, 15.0)
  else:
    est_spread = 0.00015
  if atr > 0 and (est_spread / atr) > 0.25:
    return None
  rsi14 = float(c["rsi14"])
  candle = str(pd.to_datetime(df15.index[-2]))
  sig = None
  if h1_trend == "BUY" and 50.0 <= rsi14 <= 68.0 and (float(c["Low"]) <= float(c["ema50"]) + 0.5 * atr or float(p["Low"]) <= float(p["ema50"]) + 0.5 * atr) and (float(c["Close"]) > float(c["Open"]) and float(c["Close"]) > float(p["High"])):
    sig = "BUY"
  elif h1_trend == "SELL" and 32.0 <= rsi14 <= 50.0 and (float(c["High"]) >= float(c["ema50"]) - 0.5 * atr or float(p["High"]) >= float(p["ema50"]) - 0.5 * atr) and (float(c["Close"]) < float(c["Open"]) and float(c["Close"]) < float(p["Low"])):
    sig = "SELL"
  if not sig:
    return None
  min_floor = 50.0 if ticker == "BTC-USD" else 0.0012
  sl_dist = max(atr * ATR_SL_MULT, min_floor)
  tp_dist = sl_dist * RR_MULT
  be_dist = atr * ATR_BE_MULT
  decimals = 2 if ticker == "BTC-USD" else 5
  entry = round(close_p, decimals)
  sl = round(entry - sl_dist, decimals) if sig == "BUY" else round(entry + sl_dist, decimals)
  tp = round(entry + tp_dist, decimals) if sig == "BUY" else round(entry - tp_dist, decimals)
  return {"sig": sig, "entry": entry, "sl": sl, "tp": tp, "be_dist": be_dist, "decimals": decimals, "sl_dist": sl_dist, "tp_dist": tp_dist, "candle": candle, "rsi": round(rsi14, 1), "h1_trend": h1_trend}

def format_channel_text(raw_text: str) -> str:
  text = strip_emojis(raw_text or "")
  asset = ""
  direction = ""
  sl_val = ""
  tp_val = ""
  m_asset = re.search(r"AURA QUANTUM\s*[—\-]\s*([A-Z]{6,7})", text)
  if m_asset:
    asset = m_asset.group(1).strip()
  if not asset:
    for cand in ["EURUSD", "GBPUSD", "AUDUSD", "BTCUSD"]:
      if cand in text:
        asset = cand
        break
  if "BUY" in text.upper():
    direction = "BUY"
  elif "SELL" in text.upper():
    direction = "SELL"
  m_sl = re.search(r"SL\s+`?([0-9]+\.[0-9]+|[0-9]+)`?", text)
  if m_sl:
    sl_val = m_sl.group(1)
  m_tp = re.search(r"TP\s+`?([0-9]+\.[0-9]+|[0-9]+)`?", text)
  if m_tp:
    tp_val = m_tp.group(1)
  if not asset or not direction or not sl_val or not tp_val:
    return ""
  return f"{asset}\n{direction}\nSL: <code>{sl_val}</code>\nTP: <code>{tp_val}</code>"

flask_app = Flask(__name__)

@flask_app.route("/")
@flask_app.route("/health")
def health():
  return (jsonify({"brand": "AURA QUANTUM", "status": "ACTIVE" if bot_active and not firm_halted else "PAUSED", "balance": balance, "account_type": account_type, "balance_display": fmt_money(balance), "sweep_base": sweep_base, "next_sweep_target": round(sweep_base * SWEEP_MULTIPLIER, 2), "standard_milestone": STANDARD_TARGET, "active_trades": list(active_trades.keys()), "firm_halted": firm_halted, "halted": list(halted.keys()), "pairs": list(TIER1.values()), "code": 200}), 200)

def ping_loop():
  url = os.environ.get("RENDER_EXTERNAL_URL", "https://signal-bot-t8ud.onrender.com/health")
  while True:
    try:
      requests.get(url, timeout=10)
    except Exception:
      pass
    time.sleep(180)

def run_flask():
  flask_app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)), use_reloader=False)

async def btn_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
  q = update.callback_query
  await q.answer()
  if q.data == "post_to_channel":
    channel_msg = format_channel_text(q.message.text or "")
    if not channel_msg:
      await q.message.reply_text("Could not parse signal for channel.", parse_mode="Markdown")
      return
    await context.bot.send_message(chat_id=TELEGRAM_CHANNEL_ID, text=channel_msg, parse_mode=ParseMode.HTML)
    await q.edit_message_reply_markup(reply_markup=None)
    await q.message.reply_text("Posted to channel.", parse_mode="Markdown")

async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if context.args and context.args[0] == BOT_PASSCODE:
    authorized.add(update.effective_user.id)
    save()
    await update.message.reply_text(
        f"🔓 *AURA QUANTUM Ready - MT5 Match*\n"
        f"Type: `{account_type}` | Bal: `{fmt_money(balance)}` | Base: `{fmt_money(sweep_base)}` | Next {SWEEP_MULTIPLIER:g}x: `{fmt_money(sweep_base * SWEEP_MULTIPLIER)}`\n"
        f"Pairs: EURUSD, GBPUSD, AUDUSD, BTCUSD | H1 50/200 EMA | M15 50 EMA Pullback + Breakout | Risk: 1% | R:R 1:2\n"
        f"Set balance: `/balance 2000` Standard | `/balance 2000c` Cent",
        parse_mode="Markdown",
    )
  else:
    await update.message.reply_text("🔒 Use `/start [PASSCODE]`", parse_mode="Markdown")

async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if update.effective_user.id not in authorized:
    return
  state = "PAUSED" if not bot_active or firm_halted else "ACTIVE"
  halted_s = ", ".join(halted.keys()) if halted else "None"
  tracked = ", ".join([f"{t.get('label')}({'BE' if t.get('be_alerted') else 'WAIT'})" for t in active_trades.values()]) if active_trades else "None"
  per = " | ".join([f"{TIER1[k]}:{v}/{MAX_LOSSES_PER_PAIR}" for k, v in per_losses.items() if k in TIER1])
  entries = " | ".join([f"{TIER1[k]}:{v}/{MAX_ENTRIES_PER_PAIR_PER_DAY}" for k, v in daily_entries.items() if k in TIER1])
  await update.message.reply_text(
      f"📊 *AURA QUANTUM* `{state}` | Type: `{account_type}` | Bal: `{fmt_money(balance)}` | Day: `{fmt_money(day_start)}`\n"
      f"Sweep Base: `{fmt_money(sweep_base)}` -> Target: `{fmt_money(sweep_base * SWEEP_MULTIPLIER)}`\n"
      f"Tracking: `{tracked}`\n"
      f"Losses: `{per}` | Entries today: `{entries}` | Halted: `{halted_s}`",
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
      f"📈 *AURA QUANTUM {label} Win Rate:* `{rate:.1f}%` (`{wins}W / {losses}L`, `{total}` trades)\nNet P&L: `{fmt_money_signed(net_pnl)}` | Use `/winrate monthly` or `/winrate weekly`.",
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
    await update.message.reply_text(f"⚠️ {firm_reason}. Use `/reset`.", parse_mode="Markdown")
    return
  bot_active = True
  await update.message.reply_text("▶️ AURA QUANTUM active.", parse_mode="Markdown")

async def reset_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
  global bot_active, firm_halted, firm_reason, halted, per_losses, daily_entries, day_start, active_trades, last_alerted_target, last_trade_close_ts, last_trade_side, sweep_base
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
  for k in daily_entries:
    daily_entries[k] = 0
  day_start = balance
  bot_active = True
  save()
  await update.message.reply_text(
      f"🔄 AURA QUANTUM reset complete. Type: `{account_type}` | Bal: `{fmt_money(balance)}` | Base: `{fmt_money(sweep_base)}` | Next {SWEEP_MULTIPLIER:g}x: `{fmt_money(sweep_base * SWEEP_MULTIPLIER)}`.",
      parse_mode="Markdown",
  )

async def balance_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if update.effective_user.id not in authorized:
    return
  if context.args:
    try:
      new_bal, new_type = parse_money_arg(context.args[0])
      if len(context.args) >= 2:
        custom_base, base_type = parse_money_arg(context.args[1])
        # if base has c, that also forces cent; otherwise keep first arg type
        if base_type == "CENT":
          new_type = "CENT"
      else:
        custom_base = new_bal
      reset_sweep_to_balance(new_bal, custom_base=custom_base, new_account_type=new_type)
      await update.message.reply_text(
          f"💰 *AURA QUANTUM* Type: `{account_type}` | Bal: `{fmt_money(balance)}` | Sweep Base: `{fmt_money(sweep_base)}` | Next {SWEEP_MULTIPLIER:g}x: `{fmt_money(sweep_base * SWEEP_MULTIPLIER)}`",
          parse_mode="Markdown",
      )
    except Exception:
      await update.message.reply_text(
          "Use: `/balance 2000` for Standard or `/balance 2000c` for Cent (optional 2nd arg sets sweep base, e.g. `/balance 2000c 1500c`)",
          parse_mode="Markdown",
      )
  else:
    await update.message.reply_text(
        f"💰 *AURA QUANTUM* Type: `{account_type}` | Bal: `{fmt_money(balance)}` | Base: `{fmt_money(sweep_base)}` | Next {SWEEP_MULTIPLIER:g}x: `{fmt_money(sweep_base * SWEEP_MULTIPLIER)}`\nSet: `/balance 2000` Standard | `/balance 2000c` Cent",
        parse_mode="Markdown",
    )

async def sweep_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
  global balance, sweep_base, last_alerted_target
  if update.effective_user.id not in authorized:
    return
  if not context.args:
    suffix = "c" if account_type == "CENT" else ""
    await update.message.reply_text(f"Use: `/sweep 500{suffix}` after withdrawing profit.", parse_mode="Markdown")
    return
  try:
    swept, swept_type = parse_money_arg(context.args[0])
    if swept <= 0 or swept >= balance:
      await update.message.reply_text("Sweep amount must be greater than 0 and less than current balance.", parse_mode="Markdown")
      return
    new_bal = round(balance - swept, 2)
    reset_sweep_to_balance(new_bal, custom_base=new_bal, new_account_type=swept_type if str(context.args[0]).lower().endswith(("c", "usc", "cent")) else account_type)
    history.append({"type": "SWEEP", "swept": swept, "account_type": account_type, "new_base": sweep_base, "ts": datetime.datetime.now(datetime.timezone.utc).isoformat()})
    save()
    await update.message.reply_text(
        f"✅ *AURA QUANTUM* Swept `{fmt_money(swept)}` | Retained Base: `{fmt_money(sweep_base)}` | Next {SWEEP_MULTIPLIER:g}x Target: `{fmt_money(sweep_base * SWEEP_MULTIPLIER)}`",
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
      pnl, _ = parse_money_arg(args[2])
    elif len(args) >= 2:
      outcome = args[0].upper()
      pnl, _ = parse_money_arg(args[1])
    else:
      suffix = "c" if account_type == "CENT" else ""
      await update.message.reply_text(f"Use: `/clear EURUSD WIN 20{suffix}` or `/clear BTCUSD LOSS -20{suffix}`", parse_mode="Markdown")
      return
    signed_pnl = -abs(pnl) if outcome == "LOSS" else abs(pnl)
    cnt = record(ticker, outcome, signed_pnl)
    if ticker in active_trades:
      del active_trades[ticker]
    history.append({"ticker": ticker, "outcome": outcome, "pnl": signed_pnl, "account_type": account_type, "ts": datetime.datetime.now(datetime.timezone.utc).isoformat()})
    save()
    label = MAP_REV.get(ticker, ticker)
    msg = f"📝 *AURA QUANTUM — {label}* `{outcome}` (`{fmt_money_signed(signed_pnl)}`) | Bal: `{fmt_money(balance)}` | Losses: `{cnt}/{MAX_LOSSES_PER_PAIR}`"
    if ticker in halted:
      msg += f"\n🛑 *{label}* halted ({MAX_LOSSES_PER_PAIR} losses)."
    if firm_halted:
      msg += f"\n🛑 *{firm_reason}*."
    alert = get_sweep_alert()
    if alert:
      target, sweep_amt, retain_amt = alert
      suffix = "c" if account_type == "CENT" else ""
      msg += f"\n💎 *{SWEEP_MULTIPLIER:g}X TARGET `{fmt_money(target)}` HIT* — Sweep `{fmt_money(sweep_amt)}`, retain `{fmt_money(retain_amt)}`. Run `/sweep {sweep_amt:.2f}{suffix}`."
    if check_standard_milestone():
      msg += f"\n🏆 *{fmt_money(STANDARD_TARGET)} MILESTONE REACHED*"
    await update.message.reply_text(msg, parse_mode="Markdown")
  except Exception as e:
    await update.message.reply_text(f"Error: {e}", parse_mode="Markdown")

async def heartbeat(app):
  while True:
    await asyncio.sleep(10800)
    chat_id = get_primary_chat_id()
    if bot_active and chat_id:
      await app.bot.send_message(chat_id=chat_id, text=f"💓 *AURA QUANTUM* Type: `{account_type}` | Bal: `{fmt_money(balance)}` | Base: `{fmt_money(sweep_base)}` -> {SWEEP_MULTIPLIER:g}x: `{fmt_money(sweep_base * SWEEP_MULTIPLIER)}` | Active: `{len(active_trades)}`", parse_mode="Markdown")

async def trade_monitor_loop(app):
  while True:
    try:
      chat_id = get_primary_chat_id()
      if active_trades and chat_id:
        changed = False
        for ticker, trade in list(active_trades.items()):
          df = fetch(ticker, interval="15m", period="1d")
          if df is None or df.empty:
            continue
          bar_high = float(df.iloc[-1]["High"])
          bar_low = float(df.iloc[-1]["Low"])
          current_price = float(df.iloc[-1]["Close"])
          sig = str(trade.get("sig", "")).upper()
          label = trade.get("label", MAP_REV.get(ticker, ticker))
          # --- Automatic TP / SL Hit Detection (runs even if ATR_BE_MULT = 0.0) ---
          outcome = None
          pnl = 0.0
          if sig == "BUY":
            if bar_low <= float(trade["current_sl"]):
              outcome = "LOSS"
              pnl = -round(balance * RISK_PCT, 2)
            elif bar_high >= float(trade["tp"]):
              outcome = "WIN"
              pnl = round(balance * RISK_PCT * RR_MULT, 2)
          elif sig == "SELL":
            if bar_high >= float(trade["current_sl"]):
              outcome = "LOSS"
              pnl = -round(balance * RISK_PCT, 2)
            elif bar_low <= float(trade["tp"]):
              outcome = "WIN"
              pnl = round(balance * RISK_PCT * RR_MULT, 2)
          if outcome is not None:
            record(ticker, outcome, pnl)
            if ticker in active_trades:
              del active_trades[ticker]
            history.append({"ticker": ticker, "outcome": outcome, "pnl": pnl, "account_type": account_type, "ts": datetime.datetime.now(datetime.timezone.utc).isoformat()})
            save()
            msg = f"🏁 AURA QUANTUM — {label} {outcome} ({fmt_money_signed(pnl)}) | Bal: {fmt_money(balance)}"
            if ticker in halted:
              msg += f"\n🛑 {label} halted ({MAX_LOSSES_PER_PAIR} losses)."
            if firm_halted:
              msg += f"\n🛑 {firm_reason}."
            alert = get_sweep_alert()
            if alert:
              target, sweep_amt, retain_amt = alert
              suffix = "c" if account_type == "CENT" else ""
              msg += f"\n💎 {SWEEP_MULTIPLIER:g}X TARGET {fmt_money(target)} HIT — Sweep {fmt_money(sweep_amt)}, retain {fmt_money(retain_amt)}. Run /sweep {sweep_amt:.2f}{suffix}."
            if check_standard_milestone():
              msg += f"\n🏆 {fmt_money(STANDARD_TARGET)} MILESTONE REACHED"
            await app.bot.send_message(chat_id=chat_id, text=msg)
            continue
          # --- Breakeven (only if enabled) ---
          if ATR_BE_MULT > 0 and bot_active and not firm_halted:
            entry = float(trade["entry"])
            be_dist = float(trade.get("be_dist", 0.0) or 0.0)
            decimals = int(trade.get("decimals", 5))
            if be_dist > 0:
              if sig == "BUY" and not trade.get("be_alerted") and (current_price - entry) >= be_dist:
                trade["be_alerted"] = True
                trade["current_sl"] = entry
                changed = True
                await app.bot.send_message(chat_id=chat_id, text=f"🛡 *AURA QUANTUM — {label}* Move SL to breakeven `{entry:.{decimals}f}`.", parse_mode="Markdown")
              elif sig == "SELL" and not trade.get("be_alerted") and (entry - current_price) >= be_dist:
                trade["be_alerted"] = True
                trade["current_sl"] = entry
                changed = True
                await app.bot.send_message(chat_id=chat_id, text=f"🛡 *AURA QUANTUM — {label}* Move SL to breakeven `{entry:.{decimals}f}`.", parse_mode="Markdown")
        if changed:
          save()
    except Exception as e:
      logging.error(f"Monitor error: {e}")
    await asyncio.sleep(30)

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
        suffix = "c" if account_type == "CENT" else ""
        await app.bot.send_message(chat_id=chat_id, text=f"💎 *AURA QUANTUM {SWEEP_MULTIPLIER:g}X TARGET `{fmt_money(target)}` HIT* — Sweep `{fmt_money(sweep_amt)}`, retain `{fmt_money(retain_amt)}`. Run `/sweep {sweep_amt:.2f}{suffix}`.", parse_mode="Markdown")
      if check_standard_milestone() and chat_id:
        await app.bot.send_message(chat_id=chat_id, text=f"🏆 *AURA QUANTUM: {fmt_money(STANDARD_TARGET)} MILESTONE REACHED*", parse_mode="Markdown")
      if len(active_trades) >= MAX_TOTAL_OPEN_POSITIONS:
        await asyncio.sleep(15)
        continue
      assets = dict(TIER1)
      for ticker, label in assets.items():
        if len(active_trades) >= MAX_TOTAL_OPEN_POSITIONS:
          break
        if ticker in halted or ticker in active_trades:
          continue
        data = get_signal(ticker)
        if not data:
          continue
        cstr = data["candle"]
        if last_signals.get(ticker) != cstr:
          last_signals[ticker] = cstr
          last_trade_side[ticker] = data["sig"]
          daily_entries[ticker] = daily_entries.get(ticker, 0) + 1
          lot = calc_lot(ticker, data["sl_dist"])
          icon = "🟢" if data["sig"] == "BUY" else "🔴"
          active_trades[ticker] = {"label": label, "sig": data["sig"], "entry": data["entry"], "tp": data["tp"], "current_sl": data["sl"], "be_dist": data["be_dist"], "decimals": data["decimals"], "be_alerted": False}
          save()
          text = (
              f"⚡ *AURA QUANTUM — {label}* `{data['sig']}` {icon}\n"
              f"Entry `{data['entry']}` | Lot `{lot}` | {account_type} `{fmt_money(balance)}`\n"
              f"SL `{data['sl']}` | TP `{data['tp']}`\n"
              f"RSI {data['rsi']} | H1 {data['h1_trend']} | R:R 1:2"
          )
          kb = InlineKeyboardMarkup([[InlineKeyboardButton("Post Signal", callback_data="post_to_channel")]])
          if chat_id:
            await app.bot.send_message(chat_id=chat_id, text=text, parse_mode="Markdown", reply_markup=kb)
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
  app = (ApplicationBuilder().token(TELEGRAM_TOKEN).request(t_req).post_init(post_init).concurrent_updates(False).build())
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
