import asyncio
import datetime
import io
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
    ChatJoinRequestHandler,
    CommandHandler,
    ContextTypes,
)
from telegram.request import HTTPXRequest
import yfinance as yf

try:
  from PIL import Image, ImageDraw, ImageFont
except Exception:
  Image = None

logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO
)

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
BOT_PASSCODE = os.getenv("BOT_PASSCODE")
TELEGRAM_CHANNEL_ID = os.getenv("TELEGRAM_CHANNEL_ID", TELEGRAM_CHAT_ID)
BUY_CHART_URL = os.getenv("BUY_CHART_URL", "").strip()
SELL_CHART_URL = os.getenv("SELL_CHART_URL", "").strip()

if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID or not BOT_PASSCODE:
  logging.warning(
      "Missing required environment variables (TELEGRAM_TOKEN,"
      " TELEGRAM_CHAT_ID, BOT_PASSCODE)."
  )

TIER1 = {
    "GBPUSD=X": "GBPUSD",
    "EURUSD=X": "EURUSD",
    "BTC-USD": "BTCUSD",
}
MAP = {
    "GBPUSD": "GBPUSD=X",
    "EURUSD": "EURUSD=X",
    "BTCUSD": "BTC-USD",
}
MAP_REV = {v: k for k, v in MAP.items()}

STANDARD_TARGET = 10000.0
SWEEP_MULTIPLIER = 1.5
SWEEP_SHARE = 0.5
SESSION_START_UTC = 0
SESSION_END_UTC = 24
H1_ADX_MIN = 22.0
ATR_SL_MULT = 1.5
MIN_SL_PIPS = 12.0
ATR_BE_MULT = 0.0
FX_RR_MULT = 1.25
RR_MULT = 2.0
RISK_PCT = 0.01
MAX_LOSSES_PER_PAIR = 3
MAX_ENTRIES_PER_PAIR_PER_DAY = 2
MAX_TOTAL_OPEN_POSITIONS = 3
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

pending_mentor_drafts = {}
session_open_sent_date = None
quiet_day_sent_date = None
last_signal_activity_ts = time.time()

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


def reset_sweep_to_balance(
    new_balance: float,
    custom_base: float | None = None,
    new_account_type: str | None = None,
) -> None:
  global balance, sweep_base, last_alerted_target, account_type, day_start
  if new_account_type:
    account_type = str(new_account_type).upper()
  bal = round(max(0.0, float(new_balance)), 2)
  base = round(
      max(0.0, float(custom_base if custom_base is not None else bal)), 2
  )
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
              "brand": "DIVINE TRADES",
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
  if TELEGRAM_CHAT_ID:
    try:
      return int(TELEGRAM_CHAT_ID)
    except ValueError:
      return TELEGRAM_CHAT_ID
  if authorized:
    return next(iter(authorized))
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


def calc_lot(ticker, sl_dist, entry_price: float = 0.0):
  risk_units = balance * RISK_PCT
  if sl_dist <= 0:
    return 0.01
  if ticker == "BTC-USD":
    raw = risk_units / sl_dist
    return _round_down_lot(raw, step=0.01, min_lot=0.01)
  if str(ticker).upper().endswith("JPY=X"):
    pips = sl_dist * 100.0
    usd_per_pip_per_lot = 1000.0 / max(1.0, float(entry_price or 150.0))
    rpl = pips * usd_per_pip_per_lot
    if rpl <= 0:
      return 0.01
    raw = risk_units / rpl
    return _round_down_lot(raw, step=0.01, min_lot=0.01)
  pips = sl_dist * 10000
  rpl = pips * 10.0
  if rpl <= 0:
    return 0.01
  raw = risk_units / rpl
  return _round_down_lot(raw, step=0.01, min_lot=0.01)


def compute_adx14(df: pd.DataFrame, period: int = 14) -> pd.Series:
  try:
    high = df["High"].astype(float)
    low = df["Low"].astype(float)
    close = df["Close"].astype(float)
    up = high.diff()
    down = -low.diff()
    plus_dm = np.where((up > down) & (up > 0), up, 0.0)
    minus_dm = np.where((down > up) & (down > 0), down, 0.0)
    tr = pd.concat(
        [
            (high - low).abs(),
            (high - close.shift(1)).abs(),
            (low - close.shift(1)).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr = tr.ewm(alpha=1.0 / max(1, period), adjust=False).mean()
    plus_di = (
        100.0
        * pd.Series(plus_dm, index=df.index)
        .ewm(alpha=1.0 / max(1, period), adjust=False)
        .mean()
        / atr.replace(0, np.nan)
    )
    minus_di = (
        100.0
        * pd.Series(minus_dm, index=df.index)
        .ewm(alpha=1.0 / max(1, period), adjust=False)
        .mean()
        / atr.replace(0, np.nan)
    )
    dx = (
        (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    ) * 100.0
    return dx.ewm(alpha=1.0 / max(1, period), adjust=False).mean().fillna(0.0)
  except Exception:
    return pd.Series(0.0, index=df.index)


def fetch(ticker, interval="15m", period="15d"):
  try:
    df = yf.download(
        tickers=ticker, period=period, interval=interval, progress=False, timeout=15
    )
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
    df["adx14"] = compute_adx14(df, period=14)
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1.0 / 14, adjust=False, min_periods=14).mean()
    avg_loss = loss.ewm(alpha=1.0 / 14, adjust=False, min_periods=14).mean()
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
  if ticker != "BTC-USD" and now_utc.weekday() >= 5:
    return None
  df15 = fetch(ticker, "15m", "15d")
  df_h1 = fetch(ticker, "1h", "60d")
  if df15 is None or len(df15) < 60:
    return None
  if df_h1 is None or len(df_h1) < 210:
    return None
  h1_c = df_h1.iloc[-2]
  if (
      pd.isna(h1_c["Close"])
      or pd.isna(h1_c["ema50"])
      or pd.isna(h1_c["ema200"])
      or pd.isna(h1_c["adx14"])
  ):
    return None
  h1_adx = float(h1_c["adx14"])
  if h1_adx < H1_ADX_MIN:
    return None
  if float(h1_c["Close"]) > float(h1_c["ema200"]) and float(
      h1_c["ema50"]
  ) > float(h1_c["ema200"]):
    h1_trend = "BUY"
  elif float(h1_c["Close"]) < float(h1_c["ema200"]) and float(
      h1_c["ema50"]
  ) < float(h1_c["ema200"]):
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
  rsi14 = float(c["rsi14"])
  candle = str(pd.to_datetime(df15.index[-2]))
  sig = None
  if (
      h1_trend == "BUY"
      and 50.0 <= rsi14 <= 68.0
      and (
          float(c["Low"]) <= float(c["ema50"]) + 0.5 * atr
          or float(p["Low"]) <= float(p["ema50"]) + 0.5 * atr
      )
      and (float(c["Close"]) > float(c["Open"]) and float(c["Close"]) > float(p["High"]))
  ):
    sig = "BUY"
  elif (
      h1_trend == "SELL"
      and 32.0 <= rsi14 <= 50.0
      and (
          float(c["High"]) >= float(c["ema50"]) - 0.5 * atr
          or float(p["High"]) >= float(p["ema50"]) - 0.5 * atr
      )
      and (float(c["Close"]) < float(c["Open"]) and float(c["Close"]) < float(p["Low"]))
  ):
    sig = "SELL"
  if not sig:
    return None
  close_p = float(c["Close"])
  min_floor = 50.0 if ticker == "BTC-USD" else 0.0012
  sl_dist = max(atr * ATR_SL_MULT, min_floor)
  rr_used = RR_MULT if ticker == "BTC-USD" else FX_RR_MULT
  tp_dist = sl_dist * rr_used
  be_dist = atr * ATR_BE_MULT
  decimals = 2 if ticker == "BTC-USD" else 5
  entry = round(close_p, decimals)
  sl = (
      round(entry - sl_dist, decimals)
      if sig == "BUY"
      else round(entry + sl_dist, decimals)
  )
  tp = (
      round(entry + tp_dist, decimals)
      if sig == "BUY"
      else round(entry - tp_dist, decimals)
  )
  return {
      "sig": sig,
      "entry": entry,
      "sl": sl,
      "tp": tp,
      "be_dist": be_dist,
      "decimals": decimals,
      "sl_dist": sl_dist,
      "tp_dist": tp_dist,
      "rr": rr_used,
      "candle": candle,
      "rsi": round(rsi14, 1),
      "h1_trend": h1_trend,
      "h1_adx": round(h1_adx, 1),
  }


def build_side_chart_image(direction: str) -> bytes | None:
  if Image is None:
    return None
  side = direction.upper()
  is_buy = side == "BUY"
  w, h = 900, 420
  img = Image.new("RGB", (w, h), (15, 19, 26))
  draw = ImageDraw.Draw(img)

  for x in range(60, w - 40, 90):
    draw.line([(x, 40), (x, h - 50)], fill=(32, 39, 52), width=1)
  for y in range(50, h - 40, 60):
    draw.line([(60, y), (w - 40, y)], fill=(32, 39, 52), width=1)

  accent = (34, 197, 94) if is_buy else (239, 68, 68)
  pts = (
      [
          (90, 320),
          (190, 290),
          (270, 315),
          (390, 235),
          (490, 255),
          (620, 155),
          (730, 175),
          (830, 95),
      ]
      if is_buy
      else [
          (90, 105),
          (190, 135),
          (270, 110),
          (390, 195),
          (490, 175),
          (620, 275),
          (730, 255),
          (830, 335),
      ]
  )
  draw.line(pts, fill=accent, width=6)

  badge_box = [60, 28, 220, 76]
  draw.rounded_rectangle(badge_box, radius=10, fill=accent)
  font = ImageFont.load_default()
  draw.text((86, 44), f"[{side}]", fill=(255, 255, 255), font=font)
  draw.text((240, 44), "STRUCTURE SETUP", fill=(203, 213, 225), font=font)

  buf = io.BytesIO()
  img.save(buf, format="PNG")
  return buf.getvalue()


def format_channel_text(raw_text: str) -> str:
  text = strip_emojis(raw_text or "")
  asset = ""
  direction = ""
  entry_val = ""
  sl_val = ""
  tp_val = ""

  m_asset = re.search(
      r"(?:AURA QUANTUM|DIVINE TRADES)\s*[—\-]\s*([A-Z]{6,7})", text
  )
  if m_asset:
    asset = m_asset.group(1).strip()
  if not asset:
    for cand in ["GBPUSD", "EURUSD", "BTCUSD"]:
      if cand in text:
        asset = cand
        break

  m_dir = re.search(r"\b(BUY|SELL)\b", text.upper())
  if m_dir:
    direction = m_dir.group(1)

  m_entry = re.search(r"Entry\s+`?([0-9]+\.[0-9]+|[0-9]+)`?", text, re.I)
  if m_entry:
    entry_val = m_entry.group(1)

  m_sl = re.search(r"SL\s+`?([0-9]+\.[0-9]+|[0-9]+)`?", text, re.I)
  if m_sl:
    sl_val = m_sl.group(1)

  m_tp = re.search(r"TP\s+`?([0-9]+\.[0-9]+|[0-9]+)`?", text, re.I)
  if m_tp:
    tp_val = m_tp.group(1)

  if not asset or not direction or not entry_val or not sl_val or not tp_val:
    return ""

  return (
      f"[{direction}]\n"
      f"{asset}\n"
      f"Entry — <code>{entry_val}</code>\n"
      f"SL — <code>{sl_val}</code>\n"
      f"TP — <code>{tp_val}</code>\n\n"
      f"<i>Risk what you can afford [expires within 15 minutes]</i>"
  )


def generate_mentor_draft(event_type: str, context: dict | None = None) -> str:
  ctx = context or {}
  et = (event_type or "").lower().strip()

  if et == "session_open":
    return "Session open. 1% max risk, FX 1:1.25 / BTC 1:2 R:R, wait for confirmation."

  if et == "trade_closed":
    asset = ctx.get("asset", "PAIR")
    outcome = str(ctx.get("outcome", "")).upper()
    if outcome in ("WIN", "TP"):
      return f"{asset} TP hit. Keep sizing steady."
    return f"{asset} SL hit. Cut emotion, no revenge trades."

  if et in ("quiet_day", "choppy", "patience"):
    return "Choppy session. No forced entries."

  if et in ("loss", "drawdown"):
    return "Protect capital first. Reduce size if tilted."

  if et == "weekend":
    return "Market closed. Review levels and rest."

  return "Stick to 1% risk and skip late entries."


async def send_mentor_prompt(app, event_type: str, context: dict | None = None):
  admin_id = get_primary_chat_id()
  if not admin_id:
    return
  draft = generate_mentor_draft(event_type, context)
  draft_id = f"m_{int(time.time() * 1000)}_{len(pending_mentor_drafts)}"
  pending_mentor_drafts[draft_id] = draft
  kb = InlineKeyboardMarkup(
      [[InlineKeyboardButton("Post Mentor Note", callback_data=f"post_mentor:{draft_id}")]]
  )
  await app.bot.send_message(
      chat_id=admin_id,
      text=f"Mentor draft ({event_type}):\n\n{draft}",
      parse_mode=ParseMode.HTML,
      reply_markup=kb,
  )


async def expire_channel_signal(
    bot, chat_id, message_id: int, base_html: str, is_photo: bool = False
):
  await asyncio.sleep(900)
  try:
    expired_html = base_html.replace(
        "[expires within 15 minutes]", "[EXPIRED — DO NOT ENTER LATE]"
    )
    if is_photo:
      await bot.edit_message_caption(
          chat_id=chat_id,
          message_id=message_id,
          caption=expired_html,
          parse_mode=ParseMode.HTML,
      )
    else:
      await bot.edit_message_text(
          chat_id=chat_id,
          message_id=message_id,
          text=expired_html,
          parse_mode=ParseMode.HTML,
      )
  except Exception as e:
    logging.error(f"Signal expiry error: {e}")


async def join_request_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
  req = update.chat_join_request
  if not req:
    return
  user_id = req.from_user.id
  welcome_dm = (
      "Welcome to <b>DIVINE TRADES</b>.\n"
      "Rule: 1% max risk, FX 1:1.25 / BTC 1:2 R:R, no chasing.\n"
      "We do not win every trade—losses are a normal part of trading. "
      "Never risk money you cannot afford to lose, and always use strict position sizing."
  )
  try:
    await context.bot.send_message(
        chat_id=user_id, text=welcome_dm, parse_mode=ParseMode.HTML
    )
  except Exception as e:
    logging.warning(f"DM failed for {user_id}: {e}")
  await req.approve()


flask_app = Flask(__name__)


@flask_app.route("/")
@flask_app.route("/health")
def health():
  return (
      jsonify({
          "brand": "DIVINE TRADES",
          "status": "ACTIVE" if bot_active and not firm_halted else "PAUSED",
          "balance": balance,
          "account_type": account_type,
          "balance_display": fmt_money(balance),
          "sweep_base": sweep_base,
          "next_sweep_target": round(sweep_base * SWEEP_MULTIPLIER, 2),
          "standard_milestone": STANDARD_TARGET,
          "active_trades": list(active_trades.keys()),
          "firm_halted": firm_halted,
          "halted": list(halted.keys()),
          "pairs": list(TIER1.values()),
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
    if not channel_msg:
      await q.message.reply_text("Could not parse signal.", parse_mode="Markdown")
      return

    m = re.search(r"^\[(BUY|SELL)\]", channel_msg)
    side = m.group(1) if m else "BUY"
    chart_url = BUY_CHART_URL if side == "BUY" else SELL_CHART_URL
    img_bytes = build_side_chart_image(side)

    if chart_url:
      sent = await context.bot.send_photo(
          chat_id=TELEGRAM_CHANNEL_ID,
          photo=chart_url,
          caption=channel_msg,
          parse_mode=ParseMode.HTML,
      )
      is_photo = True
    elif img_bytes:
      sent = await context.bot.send_photo(
          chat_id=TELEGRAM_CHANNEL_ID,
          photo=io.BytesIO(img_bytes),
          caption=channel_msg,
          parse_mode=ParseMode.HTML,
      )
      is_photo = True
    else:
      sent = await context.bot.send_message(
          chat_id=TELEGRAM_CHANNEL_ID, text=channel_msg, parse_mode=ParseMode.HTML
      )
      is_photo = False

    asyncio.create_task(
        expire_channel_signal(
            context.bot,
            TELEGRAM_CHANNEL_ID,
            sent.message_id,
            channel_msg,
            is_photo=is_photo,
        )
    )
    await q.edit_message_reply_markup(reply_markup=None)
    await q.message.reply_text("Posted (15m expiry set).", parse_mode="Markdown")

  elif q.data and q.data.startswith("post_mentor:"):
    draft_id = q.data.split(":", 1)[1]
    draft = pending_mentor_drafts.pop(draft_id, None)
    if not draft:
      await q.message.reply_text("Draft expired.", parse_mode="Markdown")
      return
    await context.bot.send_message(
        chat_id=TELEGRAM_CHANNEL_ID, text=draft, parse_mode=ParseMode.HTML
    )
    await q.edit_message_reply_markup(reply_markup=None)
    await q.message.reply_text("Mentor note posted.", parse_mode="Markdown")


async def mentor_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if update.effective_user.id not in authorized:
    return
  topic = " ".join(context.args).strip().lower() if context.args else "general"
  draft = generate_mentor_draft(topic)
  draft_id = f"m_{int(time.time() * 1000)}_{len(pending_mentor_drafts)}"
  pending_mentor_drafts[draft_id] = draft
  kb = InlineKeyboardMarkup(
      [[InlineKeyboardButton("Post to Channel", callback_data=f"post_mentor:{draft_id}")]]
  )
  await update.message.reply_text(
      f"Draft ({topic}):\n\n{draft}", parse_mode=ParseMode.HTML, reply_markup=kb
  )


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if context.args and context.args[0] == BOT_PASSCODE:
    authorized.add(update.effective_user.id)
    save()
    await update.message.reply_text(
        f"🔓 *DIVINE TRADES Ready*\n"
        f"Type: `{account_type}` | Bal: `{fmt_money(balance)}` | Base: `{fmt_money(sweep_base)}` | Next {SWEEP_MULTIPLIER:g}x: `{fmt_money(sweep_base * SWEEP_MULTIPLIER)}`\n"
        f"Pairs: GBPUSD, EURUSD, BTCUSD | 1% Risk | FX 1:1.25 / BTC 1:2 R:R",
        parse_mode="Markdown",
    )
  else:
    await update.message.reply_text("🔒 Use `/start [PASSCODE]`", parse_mode="Markdown")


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
  per = " | ".join([
      f"{TIER1[k]}:{v}/{MAX_LOSSES_PER_PAIR}"
      for k, v in per_losses.items()
      if k in TIER1
  ])
  entries = " | ".join([
      f"{TIER1[k]}:{v}/{MAX_ENTRIES_PER_PAIR_PER_DAY}"
      for k, v in daily_entries.items()
      if k in TIER1
  ])
  await update.message.reply_text(
      f"📊 *DIVINE TRADES* `{state}` | Bal: `{fmt_money(balance)}` | Day: `{fmt_money(day_start)}`\n"
      f"Tracking: `{tracked}`\n"
      f"Losses: `{per}` | Entries: `{entries}` | Halted: `{halted_s}`",
      parse_mode="Markdown",
  )


async def winrate_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if update.effective_user.id not in authorized:
    return
  mode = context.args[0].lower() if context.args else "weekly"
  if mode not in ("weekly", "monthly"):
    mode = "weekly"
  wins, losses, total, rate, net_pnl = calc_winrate(mode)
  await update.message.reply_text(
      f"📈 *{mode.title()} WR:* `{rate:.1f}%` (`{wins}W/{losses}L`) | `{fmt_money_signed(net_pnl)}`",
      parse_mode="Markdown",
  )


async def off_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
  global bot_active
  if update.effective_user.id not in authorized:
    return
  bot_active = False
  await update.message.reply_text("⏸ Paused.", parse_mode="Markdown")


async def on_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
  global bot_active
  if update.effective_user.id not in authorized:
    return
  if firm_halted:
    await update.message.reply_text(f"⚠️ {firm_reason}. Use `/reset`.", parse_mode="Markdown")
    return
  bot_active = True
  await update.message.reply_text("▶️ Active.", parse_mode="Markdown")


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
      f"🔄 Reset complete. Bal: `{fmt_money(balance)}`.", parse_mode="Markdown"
  )


async def balance_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if update.effective_user.id not in authorized:
    return
  if context.args:
    try:
      new_bal, new_type = parse_money_arg(context.args[0])
      if len(context.args) >= 2:
        custom_base, base_type = parse_money_arg(context.args[1])
        if base_type == "CENT":
          new_type = "CENT"
      else:
        custom_base = new_bal
      reset_sweep_to_balance(
          new_bal, custom_base=custom_base, new_account_type=new_type
      )
      await update.message.reply_text(
          f"💰 `{account_type}` | Bal: `{fmt_money(balance)}` | Base: `{fmt_money(sweep_base)}`",
          parse_mode="Markdown",
      )
    except Exception:
      await update.message.reply_text("Use `/balance 2000` or `/balance 2000c`.", parse_mode="Markdown")
  else:
    await update.message.reply_text(
        f"💰 `{account_type}` | Bal: `{fmt_money(balance)}` | Base: `{fmt_money(sweep_base)}`",
        parse_mode="Markdown",
    )


async def sweep_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
  global balance, sweep_base, last_alerted_target
  if update.effective_user.id not in authorized:
    return
  if not context.args:
    suffix = "c" if account_type == "CENT" else ""
    await update.message.reply_text(f"Use `/sweep 500{suffix}`.", parse_mode="Markdown")
    return
  try:
    swept, swept_type = parse_money_arg(context.args[0])
    if swept <= 0 or swept >= balance:
      await update.message.reply_text("Amount must be > 0 and < balance.", parse_mode="Markdown")
      return
    new_bal = round(balance - swept, 2)
    reset_sweep_to_balance(
        new_bal,
        custom_base=new_bal,
        new_account_type=(
            swept_type
            if str(context.args[0]).lower().endswith(("c", "usc", "cent"))
            else account_type
        ),
    )
    history.append({
        "type": "SWEEP",
        "swept": swept,
        "account_type": account_type,
        "new_base": sweep_base,
        "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    })
    save()
    await update.message.reply_text(
        f"✅ Swept `{fmt_money(swept)}` | Base: `{fmt_money(sweep_base)}`",
        parse_mode="Markdown",
    )
  except Exception as e:
    await update.message.reply_text(f"Error: {e}", parse_mode="Markdown")


async def clear_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if update.effective_user.id not in authorized:
    return
  args = context.args
  ticker = "GBPUSD=X"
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
      await update.message.reply_text(
          f"Use `/clear GBPUSD WIN 20{suffix}` or `/clear BTCUSD LOSS -20{suffix}`",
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
        "account_type": account_type,
        "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    })
    save()
    label = MAP_REV.get(ticker, ticker)
    msg = (
        f"📝 *{label}* `{outcome}` (`{fmt_money_signed(signed_pnl)}`) | "
        f"Bal: `{fmt_money(balance)}` | Losses: `{cnt}/{MAX_LOSSES_PER_PAIR}`"
    )
    if ticker in halted:
      msg += f"\n🛑 *{label}* halted."
    if firm_halted:
      msg += f"\n🛑 *{firm_reason}*."
    alert = get_sweep_alert()
    if alert:
      target, sweep_amt, _ = alert
      suffix = "c" if account_type == "CENT" else ""
      msg += f"\n💎 `{fmt_money(target)}` HIT — `/sweep {sweep_amt:.2f}{suffix}`."
    if check_standard_milestone():
      msg += f"\n🏆 `{fmt_money(STANDARD_TARGET)}` HIT"
    await update.message.reply_text(msg, parse_mode="Markdown")
    await send_mentor_prompt(
        context.application, "trade_closed", {"asset": label, "outcome": outcome}
    )
  except Exception as e:
    await update.message.reply_text(f"Error: {e}", parse_mode="Markdown")


async def heartbeat(app):
  while True:
    await asyncio.sleep(10800)
    chat_id = get_primary_chat_id()
    if bot_active and chat_id:
      await app.bot.send_message(
          chat_id=chat_id,
          text=f"💓 `{account_type}` | Bal: `{fmt_money(balance)}` | Active: `{len(active_trades)}`",
          parse_mode="Markdown",
      )


async def trade_monitor_loop(app):
  while True:
    try:
      chat_id = get_primary_chat_id()
      if not bot_active or firm_halted or not chat_id:
        await asyncio.sleep(20)
        continue
      changed = False
      for ticker, trade in list(active_trades.items()):
        df = fetch(ticker, interval="15m", period="1d")
        if df is None or df.empty:
          continue
        bar_high = float(df.iloc[-1]["High"])
        bar_low = float(df.iloc[-1]["Low"])
        current_price = float(df.iloc[-1]["Close"])
        sig = trade["sig"]
        entry = float(trade["entry"])
        tp = float(trade["tp"])
        current_sl = float(trade["current_sl"])
        rr = float(trade.get("rr", FX_RR_MULT))
        be_dist = float(trade.get("be_dist", 0.0) or 0.0)
        decimals = int(trade.get("decimals", 5))
        label = trade.get("label", MAP_REV.get(ticker, ticker))

        outcome = None
        pnl = 0.0
        if sig == "BUY":
          if bar_low <= current_sl:
            outcome = "LOSS"
            pnl = -round(balance * RISK_PCT, 2)
          elif bar_high >= tp:
            outcome = "WIN"
            pnl = round(balance * RISK_PCT * rr, 2)
        elif sig == "SELL":
          if bar_high >= current_sl:
            outcome = "LOSS"
            pnl = -round(balance * RISK_PCT, 2)
          elif bar_low <= tp:
            outcome = "WIN"
            pnl = round(balance * RISK_PCT * rr, 2)

        if outcome is not None:
          cnt = record(ticker, outcome, pnl)
          del active_trades[ticker]
          history.append({
              "ticker": ticker,
              "outcome": outcome,
              "pnl": pnl,
              "account_type": account_type,
              "auto_closed": True,
              "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
          })
          save()
          changed = False
          msg = (
              f"🔒 Auto-closed *{label}* `{outcome}` (`{fmt_money_signed(pnl)}`) | "
              f"Bal: `{fmt_money(balance)}` | Losses: `{cnt}/{MAX_LOSSES_PER_PAIR}`"
          )
          if ticker in halted:
            msg += f"\n🛑 *{label}* halted."
          if firm_halted:
            msg += f"\n🛑 *{firm_reason}*."
          await app.bot.send_message(
              chat_id=chat_id, text=msg, parse_mode="Markdown"
          )
          await send_mentor_prompt(
              app, "trade_closed", {"asset": label, "outcome": outcome}
          )
          continue

        if ATR_BE_MULT > 0 and be_dist > 0:
          if (
              sig == "BUY"
              and not trade.get("be_alerted")
              and (current_price - entry) >= be_dist
          ) or (
              sig == "SELL"
              and not trade.get("be_alerted")
              and (entry - current_price) >= be_dist
          ):
            trade["be_alerted"] = True
            trade["current_sl"] = entry
            changed = True
            await app.bot.send_message(
                chat_id=chat_id,
                text=f"🛡 *{label}* Move SL to BE `{entry:.{decimals}f}`.",
                parse_mode="Markdown",
            )
      if changed:
        save()
    except Exception as e:
      logging.error(f"Monitor error: {e}")
    await asyncio.sleep(20)


async def signal_loop(app):
  global session_open_sent_date, quiet_day_sent_date, last_signal_activity_ts
  while True:
    try:
      if not bot_active or firm_halted:
        await asyncio.sleep(10)
        continue
      new_day()
      now_utc = datetime.datetime.now(datetime.timezone.utc)
      chat_id = get_primary_chat_id()

      if (
          now_utc.hour == SESSION_START_UTC
          and session_open_sent_date != today
          and chat_id
      ):
        session_open_sent_date = today
        await send_mentor_prompt(app, "session_open")

      if (
          now_utc.hour >= SESSION_END_UTC
          and quiet_day_sent_date != today
          and len(active_trades) == 0
          and (time.time() - last_signal_activity_ts) > 21600
          and chat_id
      ):
        quiet_day_sent_date = today
        await send_mentor_prompt(app, "quiet_day")

      alert = get_sweep_alert()
      if alert and chat_id:
        target, sweep_amt, _ = alert
        suffix = "c" if account_type == "CENT" else ""
        await app.bot.send_message(
            chat_id=chat_id,
            text=f"💎 `{fmt_money(target)}` HIT — `/sweep {sweep_amt:.2f}{suffix}`.",
            parse_mode="Markdown",
        )
      if check_standard_milestone() and chat_id:
        await app.bot.send_message(
            chat_id=chat_id,
            text=f"🏆 `{fmt_money(STANDARD_TARGET)}` HIT",
            parse_mode="Markdown",
        )
      if len(active_trades) >= MAX_TOTAL_OPEN_POSITIONS:
        await asyncio.sleep(15)
        continue
      for ticker, label in TIER1.items():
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
          last_signal_activity_ts = time.time()
          daily_entries[ticker] = daily_entries.get(ticker, 0) + 1
          lot = calc_lot(ticker, data["sl_dist"], entry_price=data["entry"])
          icon = "🟢" if data["sig"] == "BUY" else "🔴"
          active_trades[ticker] = {
              "label": label,
              "sig": data["sig"],
              "entry": data["entry"],
              "tp": data["tp"],
              "current_sl": data["sl"],
              "be_dist": data["be_dist"],
              "decimals": data["decimals"],
              "rr": data["rr"],
              "be_alerted": False,
          }
          save()
          text = (
              f"⚡ *DIVINE TRADES — {label}* `{data['sig']}` {icon}\n"
              f"Entry `{data['entry']}` | Lot `{lot}` | {account_type} `{fmt_money(balance)}`\n"
              f"SL `{data['sl']}` | TP `{data['tp']}`\n"
              f"RSI {data['rsi']} | H1 {data['h1_trend']} (ADX {data['h1_adx']}) | R:R 1:{data['rr']:g}"
          )
          kb = InlineKeyboardMarkup(
              [[InlineKeyboardButton("Post Signal", callback_data="post_to_channel")]]
          )
          if chat_id:
            await app.bot.send_message(
                chat_id=chat_id, text=text, parse_mode="Markdown", reply_markup=kb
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
  app.add_handler(ChatJoinRequestHandler(join_request_handler))
  app.add_handler(CommandHandler("start", start_cmd))
  app.add_handler(CommandHandler("status", status_cmd))
  app.add_handler(CommandHandler("winrate", winrate_cmd))
  app.add_handler(CommandHandler("balance", balance_cmd))
  app.add_handler(CommandHandler("sweep", sweep_cmd))
  app.add_handler(CommandHandler("off", off_cmd))
  app.add_handler(CommandHandler("on", on_cmd))
  app.add_handler(CommandHandler("reset", reset_cmd))
  app.add_handler(CommandHandler("clear", clear_cmd))
  app.add_handler(CommandHandler("mentor", mentor_cmd))
  app.add_handler(CallbackQueryHandler(btn_handler))
  Thread(target=run_flask, daemon=True).start()
  Thread(target=ping_loop, daemon=True).start()
  logging.info("DIVINE TRADES bot running.")
  app.run_polling(
      drop_pending_updates=True,
      close_loop=False,
      allowed_updates=Update.ALL_TYPES,
  )


if __name__ == "__main__":
  main()

