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

STANDARD_TARGET = 1000.0  # 100,000 cents = $1,000 equivalent
SWEEP_MULTIPLIER = 1.5
ADX_MAX = 35.0
Z_THRESHOLD = 2.0
ATR_SL_MULT = 1.5
RR_MULT = 1.5

# Persistent & runtime state
balance = 20.0
sweep_base = 20.0
last_alerted_target = 0.0
standard_alerted = False
bot_active = True
day_start = 20.0
today = datetime.datetime.now(datetime.timezone.utc).date()
per_losses = {
    "EURUSD=X": 0,
    "GBPUSD=X": 0,
    "JPY=X": 0,
    "AUDUSD=X": 0,
    "BTC-USD": 0,
}
halted = {}
firm_halted = False
firm_reason = ""
last_signals = {}
active_trades = {}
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


def load():
  global history, balance, sweep_base, last_alerted_target, standard_alerted
  global day_start, per_losses, halted, active_trades, authorized
  if os.path.exists("history.json"):
    try:
      with open("history.json", "r") as f:
        d = json.load(f)
        history = d.get("history", [])
        balance = float(d.get("balance", 20.0))
        sweep_base = float(d.get("sweep_base", balance))
        last_alerted_target = float(d.get("last_alerted_target", 0.0))
        standard_alerted = bool(d.get("standard_alerted", False))
        day_start = float(d.get("day_start", balance))
        per_losses = d.get("per_losses", per_losses)
        halted = d.get("halted", {})
        active_trades = d.get("active_trades", {})
        authorized = {int(uid) for uid in d.get("authorized", [])}
    except Exception as e:
      logging.error(f"Load error: {e}")


def save():
  try:
    with open("history.json", "w") as f:
      json.dump(
          {
              "history": history,
              "balance": balance,
              "sweep_base": sweep_base,
              "last_alerted_target": last_alerted_target,
              "standard_alerted": standard_alerted,
              "day_start": day_start,
              "per_losses": per_losses,
              "halted": halted,
              "active_trades": active_trades,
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
  if balance <= day_start * 0.95:
    firm_halted = True
    firm_reason = "Daily -5% drawdown limit reached"
    bot_active = False
    save()
    return True
  return False


def get_sweep_alert():
  """1.5x Expansion Rule from post-sweep baseline."""
  global last_alerted_target
  target = round(sweep_base * SWEEP_MULTIPLIER, 2)
  if balance >= target and target > last_alerted_target:
    last_alerted_target = target
    sweep_amt = round(balance / 3.0, 2)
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
  if outcome == "WIN":
    per_losses[ticker] = 0
  else:
    per_losses[ticker] = per_losses.get(ticker, 0) + 1
    if per_losses[ticker] >= 5:
      halted[ticker] = str(today)
  check_firm()
  save()
  return per_losses.get(ticker, 0)


def calc_lot(ticker, sl_dist):
  risk_dollars = balance * 0.01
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
      df["adx"] = 15
    df["z_score"] = (close - close.rolling(50).mean()) / close.rolling(
        50
    ).std()
    return df
  except Exception as e:
    logging.error(f"Fetch error ({ticker}): {e}")
    return None


def get_signal(ticker):
  df15 = fetch(ticker, "15m", "10d")
  df1h = fetch(ticker, "60m", "60d")
  if df15 is None or len(df15) < 50:
    return None
  c = df15.iloc[-2]
  close_p = float(c["Close"])
  z = float(c["z_score"]) if pd.notna(c["z_score"]) else 0.0
  atr = float(c["atr14"]) if pd.notna(c["atr14"]) else 0.0
  sma50 = float(c["sma50"]) if pd.notna(c["sma50"]) else close_p
  sma200 = float(c["sma200"]) if pd.notna(c["sma200"]) else close_p
  adx = float(c["adx"]) if pd.notna(c["adx"]) else 15.0
  candle = str(pd.to_datetime(df15.index[-2]))

  sig = "BUY" if z < -Z_THRESHOLD else ("SELL" if z > Z_THRESHOLD else None)
  if not sig:
    return None

  if adx >= ADX_MAX:
    return None
  if sig == "SELL" and close_p > sma200 and sma50 > sma200:
    return None
  if sig == "BUY" and close_p < sma200 and sma50 < sma200:
    return None

  if df1h is not None and len(df1h) > 50:
    h = df1h.iloc[-2]
    hz = float(h["z_score"]) if pd.notna(h["z_score"]) else 0.0
    hsma200 = float(h["sma200"]) if pd.notna(h["sma200"]) else close_p
    hclose = float(h["Close"])
    if sig == "BUY" and hclose < hsma200 and hz > 1.0:
      return None
    if sig == "SELL" and hclose > hsma200 and hz < -1.0:
      return None

  if ticker == "JPY=X":
    entry = round(close_p, 2)
    sl_dist = atr * ATR_SL_MULT
    be_offset = 0.15
    sl = round(entry - sl_dist, 2) if sig == "BUY" else round(entry + sl_dist, 2)
    tp = (
        round(entry + sl_dist * RR_MULT, 2)
        if sig == "BUY"
        else round(entry - sl_dist * RR_MULT, 2)
    )
  elif ticker == "BTC-USD":
    entry = round(close_p, 2)
    sl_dist = max(atr * ATR_SL_MULT, 50.0)
    be_offset = 150.0
    sl = round(entry - sl_dist, 2) if sig == "BUY" else round(entry + sl_dist, 2)
    tp = (
        round(entry + sl_dist * RR_MULT, 2)
        if sig == "BUY"
        else round(entry - sl_dist * RR_MULT, 2)
    )
  else:
    entry = round(close_p, 4)
    sl_dist = atr * ATR_SL_MULT
    be_offset = 0.0015
    sl = (
        round(entry - sl_dist, 4) if sig == "BUY" else round(entry + sl_dist, 4)
    )
    tp = (
        round(entry + sl_dist * RR_MULT, 4)
        if sig == "BUY"
        else round(entry - sl_dist * RR_MULT, 4)
    )

  score = min(abs(z) * 35.0, 99.0)
  return {
      "sig": sig,
      "entry": entry,
      "sl": sl,
      "tp": tp,
      "be_offset": be_offset,
      "sl_dist": sl_dist,
      "candle": candle,
      "score": score,
  }


def format_channel_text(raw_text: str) -> str:
  # Strip emojis and remove Lot / Score while keeping SL and TP clickable to copy.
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
    # Convert `SL 1.0800 | TP 1.0900` into tap-to-copy HTML <code> blocks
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
    tier = "Tier 1 (4 Majors)" if balance < 100 else "Tier 2 (+BTCUSD)"
    await update.message.reply_text(
        f"🔓 *Aura Quantum Ready*\n"
        f"Bal: `${balance:.2f}` | Base: `${sweep_base:.2f}` | Next"
        f" {SWEEP_MULTIPLIER:g}x:"
        f" `${sweep_base * SWEEP_MULTIPLIER:.2f}`\n"
        f"Tier: `{tier}` | Risk: `1%`",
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
      f"📊 *{state}* | Bal: `${balance:.2f}` | Day: `${day_start:.2f}`\n"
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
      f"📈 *{label} Win Rate:* `{rate:.1f}%` (`{wins}W / {losses}L`, `{total}`"
      f" trades)\nNet P&L: `{net_pnl:+.2f}` | Use `/winrate monthly` or"
      " `/winrate weekly`.",
      parse_mode="Markdown",
  )


async def off_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
  global bot_active
  if update.effective_user.id not in authorized:
    return
  bot_active = False
  await update.message.reply_text("⏸ Bot paused.", parse_mode="Markdown")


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
  await update.message.reply_text("▶️ Bot active.", parse_mode="Markdown")


async def reset_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
  global bot_active, firm_halted, firm_reason, halted, per_losses, day_start, active_trades, last_alerted_target
  if update.effective_user.id not in authorized:
    return
  firm_halted = False
  firm_reason = ""
  halted = {}
  active_trades = {}
  last_alerted_target = 0.0
  for k in per_losses:
    per_losses[k] = 0
  day_start = balance
  bot_active = True
  save()
  await update.message.reply_text(
      f"🔄 Reset complete. Bal: `${balance:.2f}` | Base: `${sweep_base:.2f}`.",
      parse_mode="Markdown",
  )


async def balance_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
  global balance, sweep_base, last_alerted_target
  if update.effective_user.id not in authorized:
    return
  if context.args:
    try:
      new_bal = round(float(context.args[0]), 2)
      balance = new_bal
      if len(context.args) >= 2:
        sweep_base = round(float(context.args[1]), 2)
      else:
        sweep_base = new_bal
      last_alerted_target = 0.0
      save()
      await update.message.reply_text(
          f"💰 Bal: `${balance:.2f}` | Sweep Base: `${sweep_base:.2f}` | Next"
          f" {SWEEP_MULTIPLIER:g}x: `${sweep_base * SWEEP_MULTIPLIER:.2f}`",
          parse_mode="Markdown",
      )
    except Exception:
      await update.message.reply_text(
          "Use: `/balance 40.00` (optional 2nd arg sets sweep base)",
          parse_mode="Markdown",
      )
  else:
    await update.message.reply_text(
        f"💰 Bal: `${balance:.2f}` | Base: `${sweep_base:.2f}` | Next"
        f" {SWEEP_MULTIPLIER:g}x: `${sweep_base * SWEEP_MULTIPLIER:.2f}`",
        parse_mode="Markdown",
    )


async def sweep_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
  """Confirm a profit sweep: `/sweep 20.00` deducts swept cash from balance

  and sets the remaining balance as the new 1.5x compounding baseline.
  """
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
    balance = round(balance - swept, 2)
    sweep_base = balance
    last_alerted_target = 0.0
    history.append({
        "type": "SWEEP",
        "swept": swept,
        "new_base": sweep_base,
        "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    })
    save()
    await update.message.reply_text(
        f"✅ Swept `${swept:.2f}` | Retained Base: `${sweep_base:.2f}` | Next"
        f" {SWEEP_MULTIPLIER:g}x Target:"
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
        f"📝 *{label}* `{outcome}` (`{signed_pnl:+.2f}`) | Bal:"
        f" `${balance:.2f}` | Losses: `{cnt}/5`"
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
              f"💓 Bal: `${balance:.2f}` | Base: `${sweep_base:.2f}` ->"
              f" {SWEEP_MULTIPLIER:g}x:"
              f" `${sweep_base * SWEEP_MULTIPLIER:.2f}` | Active:"
              f" `{len(active_trades)}`"
          ),
          parse_mode="Markdown",
      )


async def trade_monitor_loop(app):
  # Breakeven at +15 pips only (profit trailing removed).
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
        entry = trade["entry"]
        be_offset = trade["be_offset"]
        pip_size = 0.01 if ticker == "JPY=X" else 0.0001
        decimals = 2 if ticker == "JPY=X" else 4

        if sig == "BUY":
          pips_diff = (current_price - entry) / pip_size
          if not trade.get("be_alerted") and pips_diff >= 15.0:
            trade["be_alerted"] = True
            be_price = round(entry + be_offset, decimals)
            trade["current_sl"] = be_price
            changed = True
            await app.bot.send_message(
                chat_id=chat_id,
                text=(
                    f"🛡 *{trade['label']}* +15 pips — Move SL to `{be_price}`."
                ),
                parse_mode="Markdown",
            )

        elif sig == "SELL":
          pips_diff = (entry - current_price) / pip_size
          if not trade.get("be_alerted") and pips_diff >= 15.0:
            trade["be_alerted"] = True
            be_price = round(entry - be_offset, decimals)
            trade["current_sl"] = be_price
            changed = True
            await app.bot.send_message(
                chat_id=chat_id,
                text=(
                    f"🛡 *{trade['label']}* +15 pips — Move SL to `{be_price}`."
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
                f"💎 *{SWEEP_MULTIPLIER:g}X TARGET `${target:.2f}` HIT* — Sweep"
                f" `${sweep_amt:.2f}`, retain `${retain_amt:.2f}`. Run `/sweep"
                f" {sweep_amt:.2f}`."
            ),
            parse_mode="Markdown",
        )
      if check_standard_milestone() and chat_id:
        await app.bot.send_message(
            chat_id=chat_id,
            text=(
                "🏆 *100,000 CENT ($1,000) MILESTONE REACHED* — Ready to"
                " transition to Standard account."
            ),
            parse_mode="Markdown",
        )

      assets = dict(TIER1)
      if balance >= 100:
        assets[BTC] = "BTCUSD"

      for ticker, label in assets.items():
        if ticker in halted or ticker in active_trades:
          continue
        data = get_signal(ticker)
        if not data:
          continue
        cstr = data["candle"]
        if last_signals.get(ticker) != cstr:
          last_signals[ticker] = cstr
          lot = calc_lot(ticker, data["sl_dist"])
          icon = "🟢" if data["sig"] == "BUY" else "🔴"

          active_trades[ticker] = {
              "label": label,
              "sig": data["sig"],
              "entry": data["entry"],
              "tp": data["tp"],
              "current_sl": data["sl"],
              "be_offset": data["be_offset"],
              "be_alerted": False,
          }
          save()

          # Private alert keeps Lot for your personal/bot reference; channel post strips Lot & emojis.
          text = (
              f"⚡ *{label}* `{data['sig']}` {icon} | Score `{data['score']:.0f}`\n"
              f"Entry `{data['entry']}` | Lot `{lot}`\n"
              f"SL `{data['sl']}` | TP `{data['tp']}`"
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

  logging.info("Aura Quantum Temporary Bot running.")
  app.run_polling(drop_pending_updates=True, close_loop=False)


if __name__ == "__main__":
  main()
