"""
===============================================================================
ICT EUR/USD & GBP/USD — CLOUD TELEGRAM BOT (v3.1 · TỰ ĐỘNG HÓA GOOGLE SHEETS)
===============================================================================
Chạy 100% miễn phí trên GitHub Actions (không cần mở máy tính, không cần MT5,
không cần thuê VPS, không cần mua TradingView Pro).

Nâng cấp v3.1:
  - Tự động ghi mọi tín hiệu Cấp 3 (Số Lot, Entry, SL, TP1, TP2, SMT/HTF) vào
    Google Sheets "Thống Kê Lịch Sử Giao Dịch ICT (EU & GU · Exness Cent)".
  - Chống trùng lặp tín hiệu trên cả Google Sheets lẫn Telegram.
  - Tự động theo dõi các lệnh đang mở trên Google Sheets mỗi 5 phút: khi giá
    chạm SL, chốt 50% TP1 + hòa vốn, hoặc chạm đủ TP2 (3R), bot tự điền Giá Đóng,
    Trạng thái vào Google Sheets và gửi báo cáo kết quả về Telegram.
===============================================================================
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yfinance as yf

# =============================================================================
# 1. CẤU HÌNH (TRÊN GITHUB ACTIONS SẼ TỰ ĐỌC TỪ REPOSITORY SECRETS)
# =============================================================================
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "DIEN_BOT_TOKEN_NEU_CHAY_MAY_TINH")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "DIEN_CHAT_ID_NEU_CHAY_MAY_TINH")
SHEETS_WEBHOOK_URL = os.getenv("SHEETS_WEBHOOK_URL", "").strip()

# Quản trị vốn Exness Standard Cent ($100 = 10,000 USC | 1 cent lot FX = $0.10/pip)
BALANCE_USC = float(os.getenv("BALANCE_USC", "10000"))
RISK_PCT = float(os.getenv("RISK_PCT", "1.5"))  # 1.5% của 10,000 USC = 150 USC ($1.50)

# Tham số ICT lọc nhiễu tối đa cho EU & GU
STRICT_HTF_H1_FILTER = True   # Chỉ báo Setup thuận chiều khung H1
PIVOT_LEN = 4                 # Độ dài Swing xác nhận MSS / Breaker / SMT
APPROACH_ATR_MULT = 0.60      # Báo SẮP VÀO LỆNH khi giá hồi cách vùng Entry <= 0.6 * ATR
FORCE_TEST_REPORT = os.getenv("FORCE_TEST_REPORT", "false").lower() == "true"

TZ_NY = ZoneInfo("America/New_York")
TZ_VN = ZoneInfo("Asia/Ho_Chi_Minh")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("ICT-EUGU-Cloud")


# =============================================================================
# 2. THÔNG SỐ TỐI ƯU RIÊNG CHO EUR/USD & GBP/USD (EXNESS CENT)
# =============================================================================
@dataclass
class FxSpec:
    key: str
    exness_sym: str
    yf_ticker: str
    comp_key: str
    comp_yf: str
    min_sl_pips: float
    spread_buffer_pips: float


SPECS: list[FxSpec] = [
    FxSpec(
        key="EUR/USD",
        exness_sym="EURUSDc",
        yf_ticker="EURUSD=X",
        comp_key="GBP/USD",
        comp_yf="GBPUSD=X",
        min_sl_pips=8.0,
        spread_buffer_pips=1.2,
    ),
    FxSpec(
        key="GBP/USD",
        exness_sym="GBPUSDc",
        yf_ticker="GBPUSD=X",
        comp_key="EUR/USD",
        comp_yf="EURUSD=X",
        min_sl_pips=10.0,
        spread_buffer_pips=1.5,
    ),
]

SYM_TO_KEY = {s.exness_sym: s.key for s in SPECS}
PIP_SIZE = 0.0001
USD_PER_PIP_PER_CENT_LOT = 0.10  # Exness Standard Cent: 1 cent lot = 1,000 units = $0.10/pip


@dataclass
class EntryZone:
    direction: str   # "BUY" hoặc "SELL"
    model: str       # "UNICORN" hoặc "SILVER BULLET"
    top: float
    bottom: float
    ce50: float
    bar_age: int     # Số nến kể từ khi vùng giá hình thành


# =============================================================================
# 3. TIỆN ÍCH TELEGRAM, GOOGLE SHEETS WEBHOOK & TẢI DỮ LIỆU CLOUD
# =============================================================================
def ny_range_to_vn(dt_ny: datetime, sh: int, sm: int, eh: int, em: int) -> str:
    s_vn = dt_ny.replace(hour=sh, minute=sm, second=0, microsecond=0).astimezone(TZ_VN)
    e_vn = dt_ny.replace(hour=eh, minute=em, second=0, microsecond=0).astimezone(TZ_VN)
    return f"{s_vn.strftime('%H:%M')}–{e_vn.strftime('%H:%M')} VN"


def is_weekend(dt_ny: datetime) -> bool:
    wd = dt_ny.weekday()
    return wd == 5 or (wd == 4 and dt_ny.hour >= 17) or (wd == 6 and dt_ny.hour < 17)


def in_hhmm(dt_ny: datetime, start_hhmm: int, end_hhmm: int) -> bool:
    cur = dt_ny.hour * 100 + dt_ny.minute
    return start_hhmm <= cur < end_hhmm if start_hhmm <= end_hhmm else (cur >= start_hhmm or cur < end_hhmm)


def send_telegram(text: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or "DIEN_" in TELEGRAM_BOT_TOKEN:
        log.warning("Chưa cấu hình TELEGRAM_BOT_TOKEN/CHAT_ID. Tin nhắn:\n%s", text)
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        resp = requests.post(
            url,
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True},
            timeout=15,
        )
        if resp.status_code != 200:
            log.error("Lỗi Telegram (%s): %s", resp.status_code, resp.text)
            return False
        return True
    except requests.RequestException as exc:
        log.error("Lỗi kết nối Telegram: %s", exc)
        return False


def sheets_post(payload: dict) -> Optional[dict]:
    if not SHEETS_WEBHOOK_URL:
        return None
    try:
        resp = requests.post(SHEETS_WEBHOOK_URL, json=payload, timeout=20, allow_redirects=True)
        if resp.status_code != 200:
            log.error("Lỗi Google Sheets POST (%s): %s", resp.status_code, resp.text[:200])
            return None
        return resp.json()
    except Exception as exc:
        log.error("Lỗi kết nối Google Sheets POST: %s", exc)
        return None


def sheets_get_open_trades() -> list[dict]:
    if not SHEETS_WEBHOOK_URL:
        return []
    try:
        resp = requests.get(SHEETS_WEBHOOK_URL, timeout=20, allow_redirects=True)
        if resp.status_code != 200:
            log.error("Lỗi Google Sheets GET (%s): %s", resp.status_code, resp.text[:200])
            return []
        data = resp.json()
        return data.get("open_trades", []) if data.get("ok") else []
    except Exception as exc:
        log.error("Lỗi kết nối Google Sheets GET: %s", exc)
        return []


def sync_open_trades_with_sheets(data_m5: dict[str, Optional[pd.DataFrame]], dt_vn: datetime) -> None:
    """
    Tự động kiểm tra các lệnh đang mở trên Google Sheets (cột Giá Đóng còn trống).
    Mô phỏng đúng chiến lược Exness Cent:
      - Chạm SL trước TP1 -> Đóng tại SL (Thua, -1R)
      - Chạm TP1 (1.5R) rồi chạm TP2 (3R) -> Đóng trung bình (TP1+TP2)/2 (Thắng, +2.25R)
      - Chạm TP1 (1.5R) rồi quay về Entry (BE) -> Đóng trung bình (TP1+Entry)/2 (Thắng, +0.75R)
    """
    open_trades = sheets_get_open_trades()
    if not open_trades:
        return

    for tr in open_trades:
        pair = tr.get("pair", "")
        key = SYM_TO_KEY.get(pair)
        if not key:
            continue
        df5 = data_m5.get(key)
        if df5 is None or df5.empty:
            continue

        try:
            date_s = str(tr.get("date", "")).strip()
            time_s = str(tr.get("time_vn", "")).strip() or "00:00"
            if "/" in date_s:
                entry_dt_vn = datetime.strptime(f"{date_s} {time_s}", "%d/%m/%Y %H:%M").replace(tzinfo=TZ_VN)
            else:
                entry_dt_vn = datetime.strptime(f"{date_s} {time_s}", "%Y-%m-%d %H:%M").replace(tzinfo=TZ_VN)
            entry_dt_ny = entry_dt_vn.astimezone(TZ_NY)
        except Exception:
            continue

        after = df5[df5["dt_ny"] > entry_dt_ny]
        if after.empty:
            continue

        direction = tr.get("direction", "").upper()
        entry = float(tr.get("entry", 0))
        sl = float(tr.get("sl", 0))
        tp1 = float(tr.get("tp1", 0))
        tp2 = float(tr.get("tp2", 0))
        row_num = int(tr.get("row", 0))
        if not (entry and sl and tp1 and tp2 and row_num >= 2):
            continue

        tp1_hit = False
        close_price: Optional[float] = None
        status = ""
        auto_note = ""

        for _, bar in after.iterrows():
            hi, lo = float(bar["high"]), float(bar["low"])
            if direction == "BUY":
                if not tp1_hit:
                    if lo <= sl:
                        close_price, status, auto_note = sl, "Thua", "[Auto: Chạm SL]"
                        break
                    if hi >= tp1:
                        tp1_hit = True
                        if hi >= tp2:
                            close_price, status, auto_note = round((tp1 + tp2) * 0.5, 5), "Thắng", "[Auto: 50% TP1 + 50% TP2]"
                            break
                else:
                    if hi >= tp2:
                        close_price, status, auto_note = round((tp1 + tp2) * 0.5, 5), "Thắng", "[Auto: 50% TP1 + 50% TP2]"
                        break
                    if lo <= entry:
                        close_price, status, auto_note = round((tp1 + entry) * 0.5, 5), "Thắng", "[Auto: 50% TP1 + 50% BE]"
                        break
            elif direction == "SELL":
                if not tp1_hit:
                    if hi >= sl:
                        close_price, status, auto_note = sl, "Thua", "[Auto: Chạm SL]"
                        break
                    if lo <= tp1:
                        tp1_hit = True
                        if lo <= tp2:
                            close_price, status, auto_note = round((tp1 + tp2) * 0.5, 5), "Thắng", "[Auto: 50% TP1 + 50% TP2]"
                            break
                else:
                    if lo <= tp2:
                        close_price, status, auto_note = round((tp1 + tp2) * 0.5, 5), "Thắng", "[Auto: 50% TP1 + 50% TP2]"
                        break
                    if hi >= entry:
                        close_price, status, auto_note = round((tp1 + entry) * 0.5, 5), "Thắng", "[Auto: 50% TP1 + 50% BE]"
                        break

        if close_price is not None:
            res = sheets_post({
                "action": "close_trade",
                "row": row_num,
                "close_price": close_price,
                "status": status,
                "append_note": auto_note,
            })
            if res and res.get("ok") and res.get("status") == "closed":
                pips = ((close_price - entry) if direction == "BUY" else (entry - close_price)) / PIP_SIZE
                lot = float(tr.get("lot", 0))
                pnl_usc = pips * lot * 10.0
                icon = "✅" if status == "Thắng" else "❌"
                send_telegram(
                    f"{icon} <b>[TỰ ĐỘNG CHỐT SHEET · DÒNG #{row_num}] {pair} {direction}</b>\n"
                    f"• Lúc <code>{dt_vn.strftime('%H:%M')} VN</code> | Trạng thái: <b>{status}</b> {auto_note}\n"
                    f"• Entry: <code>{entry:.5f}</code> → Giá đóng TB: <code>{close_price:.5f}</code>\n"
                    f"• Kết quả: <b>{pips:+.1f} pips</b> (<b>{pnl_usc:+.1f} USC</b> | <b>${pnl_usc/100:+.2f}</b>)\n"
                    f"• Bảng Báo Cáo Tổng Quan & Biểu đồ Drawdown đã tự động cập nhật."
                )
                log.info("Đã tự động đóng lệnh dòng #%s trên Google Sheets (%s %s)", row_num, pair, status)


def download_ohlc(ticker: str, interval: str, period: str) -> Optional[pd.DataFrame]:
    """Tải dữ liệu nến từ Yahoo Finance và chuẩn hóa cột OHLC theo múi giờ NY."""
    try:
        df = yf.download(ticker, interval=interval, period=period, progress=False, auto_adjust=False)
        if df is None or df.empty:
            return None
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = [c[0] for c in df.columns]
        df = df.rename(columns={"Open": "open", "High": "high", "Low": "low", "Close": "close"})
        df = df[["open", "high", "low", "close"]].dropna()
        if df.index.tz is None:
            df.index = df.index.tz_localize("UTC")
        df["dt_ny"] = df.index.tz_convert(TZ_NY)
        df = df.reset_index(drop=True)
        return df
    except Exception as exc:
        log.error("Lỗi tải dữ liệu %s (%s): %s", ticker, interval, exc)
        return None


def calc_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    prev_c = df["close"].shift(1)
    tr = pd.concat(
        [df["high"] - df["low"], (df["high"] - prev_c).abs(), (df["low"] - prev_c).abs()],
        axis=1,
    ).max(axis=1)
    return tr.rolling(period).mean()


# =============================================================================
# 4. PHIÊN GIAO DỊCH, HTF BIAS, THANH KHOẢN, SMT & MẪU HÌNH ÍT NHIỄU
# =============================================================================
def get_session(dt_ny: datetime) -> dict:
    in_lon_kz = in_hhmm(dt_ny, 200, 500)
    in_lon_sb = in_hhmm(dt_ny, 300, 400)
    in_ny_kz = in_hhmm(dt_ny, 700, 1000)
    in_ny_sb = in_hhmm(dt_ny, 1000, 1100)
    in_macro = (
        in_hhmm(dt_ny, 233, 300)
        or in_hhmm(dt_ny, 403, 430)
        or in_hhmm(dt_ny, 750, 810)
        or in_hhmm(dt_ny, 850, 910)
        or in_hhmm(dt_ny, 950, 1010)
    )

    if in_macro:
        label = "ICT MACRO (Khung giờ vàng)"
    elif in_ny_sb:
        label = f"NY Silver Bullet ({ny_range_to_vn(dt_ny, 10, 0, 11, 0)})"
    elif in_lon_sb:
        label = f"London Silver Bullet ({ny_range_to_vn(dt_ny, 3, 0, 4, 0)})"
    elif in_ny_kz:
        label = f"Phiên Mỹ NY AM ({ny_range_to_vn(dt_ny, 7, 0, 10, 0)})"
    elif in_lon_kz:
        label = f"Phiên Âu London Open ({ny_range_to_vn(dt_ny, 2, 0, 5, 0)})"
    else:
        label = "Ngoài giờ vàng"

    # Khớp chính xác danh sách Dropdown cột Phiên trên Google Sheets
    if in_ny_sb:
        sheet_session = "NY Silver Bullet (22h-23h)"
    elif in_ny_kz:
        sheet_session = "NY AM (19h-22h)"
    else:
        sheet_session = "London (14h-17h)"

    return {
        "in_active": in_lon_kz or in_ny_kz or in_ny_sb,
        "in_sb": in_lon_sb or in_ny_sb,
        "in_macro": in_macro,
        "label": label,
        "sheet_session": sheet_session,
    }


def compute_htf_bias(df_h1: pd.DataFrame) -> tuple[str, str]:
    """Tính xu hướng H1 và H4 (tổng hợp từ dữ liệu H1 để tiết kiệm lượt tải)."""
    if df_h1 is None or len(df_h1) < 60:
        return "TRUNG TÍNH", "TRUNG TÍNH"

    def _bias(d: pd.DataFrame) -> str:
        c = d["close"]
        e20 = c.ewm(span=20, adjust=False).mean().iloc[-1]
        e50 = c.ewm(span=50, adjust=False).mean().iloc[-1]
        mid = (d["high"].tail(20).max() + d["low"].tail(20).min()) * 0.5
        last_c = c.iloc[-1]
        if last_c > e20 and e20 > e50:
            return "TĂNG"
        if last_c < e20 and e20 < e50:
            return "GIẢM"
        return "TĂNG" if last_c >= mid else "GIẢM"

    h1_closed = df_h1.iloc[:-1]
    h1_bias = _bias(h1_closed)

    d4 = df_h1.set_index("dt_ny").resample("4h").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
    h4_bias = _bias(d4.iloc[:-1]) if len(d4) >= 25 else h1_bias
    return h4_bias, h1_bias


def get_liquidity_levels(df_m5: pd.DataFrame, df_d1: Optional[pd.DataFrame], dt_ny: datetime) -> dict[str, Optional[float]]:
    levels: dict[str, Optional[float]] = {"PDH": None, "PDL": None, "ASIA_H": None, "ASIA_L": None, "LON_H": None, "LON_L": None}
    if df_d1 is not None and len(df_d1) >= 2:
        levels["PDH"] = float(df_d1["high"].iloc[-2])
        levels["PDL"] = float(df_d1["low"].iloc[-2])

    today_ny = dt_ny.date()
    yest_ny = (dt_ny - timedelta(days=1)).date()

    asia = df_m5[(df_m5["dt_ny"].dt.date == yest_ny) & (df_m5["dt_ny"].dt.hour >= 20)]
    if not asia.empty:
        levels["ASIA_H"] = float(asia["high"].max())
        levels["ASIA_L"] = float(asia["low"].min())

    lon = df_m5[(df_m5["dt_ny"].dt.date == today_ny) & (df_m5["dt_ny"].dt.hour >= 2) & (df_m5["dt_ny"].dt.hour < 5)]
    if not lon.empty:
        levels["LON_H"] = float(lon["high"].max())
        levels["LON_L"] = float(lon["low"].min())
    return levels


def find_pivots(df: pd.DataFrame, lr: int) -> tuple[list[int], list[int]]:
    h = df["high"].values
    l = df["low"].values
    n = len(df)
    ph = [i for i in range(lr, n - lr) if h[i] == h[i - lr : i + lr + 1].max()]
    pl = [i for i in range(lr, n - lr) if l[i] == l[i - lr : i + lr + 1].min()]
    return ph, pl


def detect_fresh_smt(
    df_main: pd.DataFrame,
    df_comp: Optional[pd.DataFrame],
    df_dxy: Optional[pd.DataFrame],
    comp_name: str,
) -> Optional[tuple[str, str, bool]]:
    if df_comp is None:
        return None
    m = df_main.iloc[:-1][["dt_ny", "high", "low"]]
    c = df_comp.iloc[:-1][["dt_ny", "high", "low"]]
    merged = pd.merge(m, c, on="dt_ny", how="inner", suffixes=("_m", "_c"))
    if df_dxy is not None:
        d = df_dxy.iloc[:-1][["dt_ny", "high", "low"]].rename(columns={"high": "high_d", "low": "low_d"})
        merged = pd.merge(merged, d, on="dt_ny", how="left")
    if len(merged) < 40:
        return None

    ph, pl = find_pivots(merged.rename(columns={"high_m": "high", "low_m": "low"}), PIVOT_LEN)
    last_idx = len(merged) - 1

    if len(ph) >= 2:
        i1, i2 = ph[-2], ph[-1]
        if (last_idx - i2) <= PIVOT_LEN + 6 and (i2 - i1) <= 55:
            mh1, mh2 = merged["high_m"].iloc[i1], merged["high_m"].iloc[i2]
            ch1, ch2 = merged["high_c"].iloc[i1], merged["high_c"].iloc[i2]
            if (mh2 > mh1 and ch2 <= ch1) or (mh2 < mh1 and ch2 >= ch1):
                dxy_ok = "low_d" in merged.columns and pd.notna(merged["low_d"].iloc[i2]) and merged["low_d"].iloc[i2] >= merged["low_d"].iloc[i1]
                role = "Yếu hơn → ƯU TIÊN BÁN CẶP NÀY ★" if mh2 < mh1 else "Quét đỉnh (Bẫy)"
                lbl = f"BEAR SMT vs {comp_name}{' + DXY' if dxy_ok else ''} ({role})"
                return ("SELL", lbl, (last_idx - i2) == PIVOT_LEN)

    if len(pl) >= 2:
        i1, i2 = pl[-2], pl[-1]
        if (last_idx - i2) <= PIVOT_LEN + 6 and (i2 - i1) <= 55:
            ml1, ml2 = merged["low_m"].iloc[i1], merged["low_m"].iloc[i2]
            cl1, cl2 = merged["low_c"].iloc[i1], merged["low_c"].iloc[i2]
            if (ml2 < ml1 and cl2 >= cl1) or (ml2 > ml1 and cl2 <= cl1):
                dxy_ok = "high_d" in merged.columns and pd.notna(merged["high_d"].iloc[i2]) and merged["high_d"].iloc[i2] <= merged["high_d"].iloc[i1]
                role = "Mạnh hơn → ƯU TIÊN MUA CẶP NÀY ★" if ml2 > ml1 else "Quét đáy (Bẫy)"
                lbl = f"BULL SMT vs {comp_name}{' + DXY' if dxy_ok else ''} ({role})"
                return ("BUY", lbl, (last_idx - i2) == PIVOT_LEN)

    return None


def find_active_zones(df_closed: pd.DataFrame, h1_bias: str) -> list[EntryZone]:
    """Quét 18 nến M5 gần nhất để tìm vùng Unicorn hoặc Silver Bullet còn hiệu lực."""
    if len(df_closed) < 45:
        return []
    atr_s = calc_atr(df_closed, 14)
    ph, pl = find_pivots(df_closed.iloc[:-1], PIVOT_LEN)
    zones: list[EntryZone] = []
    n = len(df_closed)

    for idx in range(max(20, n - 18), n):
        c0, c1, c2 = df_closed.iloc[idx], df_closed.iloc[idx - 1], df_closed.iloc[idx - 2]
        atr = float(atr_s.iloc[idx]) if pd.notna(atr_s.iloc[idx]) else 0.0005
        bar_ny = c0["dt_ny"]
        in_sb = in_hhmm(bar_ny, 300, 400) or in_hhmm(bar_ny, 1000, 1100)

        # Bullish Zone
        if ((not STRICT_HTF_H1_FILTER) or (h1_bias == "TĂNG")) and (c0["low"] > c2["high"]) and ((c1["close"] - c1["open"]) > atr * 0.45):
            f_top, f_bot = float(c0["low"]), float(c2["high"])
            is_uni, z_top, z_bot = False, f_top, f_bot
            for p in reversed([x for x in ph if x < idx][-4:]):
                bb_top = float(df_closed["high"].iloc[p])
                bb_bot = float(min(df_closed["open"].iloc[p], df_closed["close"].iloc[p]))
                if c0["close"] > bb_top and f_top >= bb_bot and f_bot <= bb_top:
                    is_uni, z_top, z_bot = True, max(f_top, bb_top), min(f_bot, bb_bot)
                    break
            if is_uni or in_sb:
                after = df_closed.iloc[idx + 1 :]
                if after.empty or (after["close"] >= z_bot).all():
                    zones.append(EntryZone("BUY", "UNICORN" if is_uni else "SILVER BULLET", z_top, z_bot, (z_top + z_bot) * 0.5, n - 1 - idx))

        # Bearish Zone
        if ((not STRICT_HTF_H1_FILTER) or (h1_bias == "GIẢM")) and (c0["high"] < c2["low"]) and ((c1["open"] - c1["close"]) > atr * 0.45):
            f_top, f_bot = float(c2["low"]), float(c0["high"])
            is_uni, z_top, z_bot = False, f_top, f_bot
            for p in reversed([x for x in pl if x < idx][-4:]):
                bb_top = float(max(df_closed["open"].iloc[p], df_closed["close"].iloc[p]))
                bb_bot = float(df_closed["low"].iloc[p])
                if c0["close"] < bb_bot and f_top >= bb_bot and f_bot <= bb_top:
                    is_uni, z_top, z_bot = True, max(f_top, bb_top), min(f_bot, bb_bot)
                    break
            if is_uni or in_sb:
                after = df_closed.iloc[idx + 1 :]
                if after.empty or (after["close"] <= z_top).all():
                    zones.append(EntryZone("SELL", "UNICORN" if is_uni else "SILVER BULLET", z_top, z_bot, (z_top + z_bot) * 0.5, n - 1 - idx))

    return zones


def calc_cent_lot(spec: FxSpec, entry: float, sl: float) -> tuple[float, float, float]:
    risk_usd = (BALANCE_USC * (RISK_PCT / 100.0)) / 100.0
    sl_pips = max(spec.min_sl_pips, abs(entry - sl) / PIP_SIZE)
    cent_lot = max(0.01, round(risk_usd / (sl_pips * USD_PER_PIP_PER_CENT_LOT), 2))
    return risk_usd, sl_pips, cent_lot


def get_tf_advice(df_closed: pd.DataFrame) -> str:
    atr_s = calc_atr(df_closed, 14)
    atr_now = float(atr_s.iloc[-1])
    atr_avg = float(atr_s.tail(50).mean())
    last = df_closed.iloc[-1]
    body = abs(float(last["close"] - last["open"]))
    wick = float(last["high"] - last["low"]) - body
    return "Nâng M15 (Biến động/Râu lớn)" if (atr_now > atr_avg * 1.35 or wick > body * 1.6) else "M5 (Cấu trúc êm)"


# =============================================================================
# 5. CHẠY QUÉT 1 LƯỢT (STATELESS CHO GITHUB ACTIONS MỖI 5 PHÚT)
# =============================================================================
def run_once() -> None:
    dt_ny = datetime.now(TZ_NY)
    dt_vn = datetime.now(TZ_VN)
    sess = get_session(dt_ny)

    log.info("Bắt đầu quét | VN: %s | NY: %s | Phiên: %s", dt_vn.strftime("%H:%M"), dt_ny.strftime("%H:%M"), sess["label"])

    if is_weekend(dt_ny) and not FORCE_TEST_REPORT:
        log.info("Cuối tuần thị trường đóng cửa — bỏ qua.")
        return

    # Tải dữ liệu cho EU, GU và DXY
    data_m5: dict[str, Optional[pd.DataFrame]] = {}
    data_h1: dict[str, Optional[pd.DataFrame]] = {}
    data_d1: dict[str, Optional[pd.DataFrame]] = {}

    for spec in SPECS:
        data_m5[spec.key] = download_ohlc(spec.yf_ticker, "5m", "5d")
        data_h1[spec.key] = download_ohlc(spec.yf_ticker, "1h", "1mo")
        data_d1[spec.key] = download_ohlc(spec.yf_ticker, "1d", "10d")

    df_dxy = download_ohlc("DX-Y.NYB", "5m", "5d")

    # Tính HTF Bias & Mốc thanh khoản cho EU và GU
    biases: dict[str, tuple[str, str]] = {}
    levels_map: dict[str, dict[str, Optional[float]]] = {}
    for spec in SPECS:
        biases[spec.key] = compute_htf_bias(data_h1[spec.key])
        if data_m5[spec.key] is not None:
            levels_map[spec.key] = get_liquidity_levels(data_m5[spec.key], data_d1[spec.key], dt_ny)
        else:
            levels_map[spec.key] = {}

    # 1. CHẾ ĐỘ CHẠY THỬ (Bấm nút Run workflow thủ công trên GitHub)
    if FORCE_TEST_REPORT:
        sheet_status = "⚠️ Chưa cấu hình Secret SHEETS_WEBHOOK_URL"
        if SHEETS_WEBHOOK_URL:
            ping = sheets_post({"action": "ping"})
            sheet_status = "✅ Đã kết nối tự động Google Sheets" if (ping and ping.get("ok")) else "❌ Không kết nối được Google Sheets (kiểm tra lại Web App URL)"

        lines = [
            f"✅ <b>KIỂM TRA KẾT NỐI CLOUD BOT EU & GU (v3.1) THÀNH CÔNG</b>",
            f"• Giờ Việt Nam: <code>{dt_vn.strftime('%H:%M · %d/%m/%Y')} (GMT+7)</code>",
            f"• Phiên hiện tại: <b>{sess['label']}</b>",
            f"• Google Sheets: <b>{sheet_status}</b>",
            f"• Lịch vàng hôm nay: London <code>{ny_range_to_vn(dt_ny, 2, 0, 5, 0)}</code> | Mỹ <code>{ny_range_to_vn(dt_ny, 7, 0, 11, 0)}</code>",
            "",
        ]
        for spec in SPECS:
            h4, h1 = biases[spec.key]
            df5 = data_m5[spec.key]
            p_str = f"{df5['close'].iloc[-1]:.5f}" if df5 is not None else "N/A"
            lv = levels_map[spec.key]
            asia_s = f"{lv['ASIA_H']:.5f} / {lv['ASIA_L']:.5f}" if lv.get("ASIA_H") else "N/A"
            lines.append(
                f"🔹 <b>{spec.key}</b> (<code>{p_str}</code>)\n"
                f"   HTF: <b>H4 {h4} | H1 {h1}</b> | Biên Á: <code>{asia_s}</code>"
            )
        send_telegram("\n".join(lines))
        return

    # 1B. TỰ ĐỘNG KIỂM TRA & CHỐT CÁC LỆNH ĐANG MỞ TRÊN GOOGLE SHEETS
    sync_open_trades_with_sheets(data_m5, dt_vn)

    # 2. CẢNH BÁO CẤP 1 — NHẮC TRƯỚC 10 PHÚT MỞ PHIÊN (KHỚP ĐÚNG NHỊP 5 PHÚT)
    hhmm = dt_ny.hour * 100 + dt_ny.minute
    stage1_windows = [
        (150, 154, f"PHIÊN ÂU LONDON ({ny_range_to_vn(dt_ny, 2, 0, 5, 0)})", "Giờ vàng số 1 cho EU/GU! Quan sát quét biên Á (Asia H/L) và London Silver Bullet."),
        (650, 654, f"PHIÊN MỸ NY AM ({ny_range_to_vn(dt_ny, 7, 0, 10, 0)})", "Kiểm tra biên Âu (London H/L) và chuẩn bị đón tin Mỹ 8:30 ET."),
        (950, 954, f"NY SILVER BULLET ({ny_range_to_vn(dt_ny, 10, 0, 11, 0)})", "Cửa sổ 60 phút ít nhiễu nhất phiên Mỹ cho EU và GU."),
    ]
    for s_m, e_m, title, note in stage1_windows:
        if s_m <= hhmm <= e_m:
            b_lines = []
            for spec in SPECS:
                h4, h1 = biases[spec.key]
                lv = levels_map[spec.key]
                asia_s = f"{lv['ASIA_H']:.5f}/{lv['ASIA_L']:.5f}" if lv.get("ASIA_H") else "N/A"
                b_lines.append(f"• <b>{spec.key}</b>: H4 <b>{h4}</b> | H1 <b>{h1}</b> | Á: <code>{asia_s}</code>")
            send_telegram(
                f"⏰ <b>[CẤP 1 · CÒN 10 PHÚT] {title}</b>\n"
                f"• Giờ VN: <code>{dt_vn.strftime('%H:%M')} (GMT+7)</code>\n"
                + "\n".join(b_lines)
                + f"\n👉 {note}"
            )

    if not sess["in_active"]:
        log.info("Ngoài khung Killzone EU/GU — kết thúc lượt quét.")
        return

    # 3. QUÉT CẤP 2 & CẤP 3 CHO TỪNG CẶP (EU & GU)
    for spec in SPECS:
        df5 = data_m5[spec.key]
        if df5 is None or len(df5) < 50:
            continue

        df_closed = df5.iloc[:-1].copy()
        last_c = df_closed.iloc[-1]
        cur_price = float(df5["close"].iloc[-1])
        h4_bias, h1_bias = biases[spec.key]
        lvls = levels_map[spec.key]
        atr_now = float(calc_atr(df_closed, 14).iloc[-1])

        # Kiểm tra Sweep thanh khoản trên cây nến M5 vừa đóng
        for name, lvl in lvls.items():
            if lvl is None:
                continue
            is_low = name in ("PDL", "ASIA_L", "LON_L")
            swept_l = is_low and last_c["low"] < lvl and last_c["close"] > lvl
            swept_h = (not is_low) and last_c["high"] > lvl and last_c["close"] < lvl
            if swept_l or swept_h:
                send_telegram(
                    f"⚡ <b>[CẤP 2 · QUÉT THANH KHOẢN] {spec.key}</b>\n"
                    f"• Lúc <code>{dt_vn.strftime('%H:%M')} VN</code> · Quét <b>{name}</b> (<code>{lvl:.5f}</code>) → <b>{'MUA (Quét đáy)' if swept_l else 'BÁN (Quét đỉnh)'}</b>\n"
                    f"• Phiên: {sess['label']} | HTF: <b>H4 {h4_bias} / H1 {h1_bias}</b>"
                )

        # Kiểm tra SMT EU <-> GU + DXY
        smt = detect_fresh_smt(df5, data_m5[spec.comp_key], df_dxy, spec.comp_key)
        smt_label = smt[1] if smt else "Chưa có SMT gần đây"
        if smt and smt[2]:
            send_telegram(
                f"🔎 <b>[CẤP 2 · PHÂN KỲ SMT] {spec.key}</b>\n"
                f"• Lúc <code>{dt_vn.strftime('%H:%M')} VN</code> · {smt_label}\n"
                f"• Phiên: {sess['label']} | HTF: <b>H4 {h4_bias} / H1 {h1_bias}</b>"
            )

        # Kiểm tra Setup Unicorn / Silver Bullet & Cảnh báo Cấp 3 (Sắp chạm Entry)
        zones = find_active_zones(df_closed, h1_bias)
        if not zones:
            continue

        z = zones[-1]
        is_buy = z.direction == "BUY"

        if z.bar_age == 0:
            send_telegram(
                f"🎯 <b>[CẤP 2 · SETUP MỚI] {z.model} {z.direction} — {spec.key}</b>\n"
                f"• Lúc <code>{dt_vn.strftime('%H:%M')} VN</code> · Vùng: <code>{z.bottom:.5f} – {z.top:.5f}</code>\n"
                f"• Điểm tối ưu <b>50% CE</b>: <code>{z.ce50:.5f}</code>\n"
                f"• HTF: <b>H4 {h4_bias} | H1 {h1_bias}</b> · {get_tf_advice(df_closed)}\n"
                f"• SMT: {smt_label}"
            )

        approach_dist = atr_now * APPROACH_ATR_MULT
        near_buy = is_buy and (z.bottom < cur_price <= z.top + approach_dist) and (last_c["close"] < last_c["open"])
        near_sell = (not is_buy) and (z.bottom - approach_dist <= cur_price < z.top) and (last_c["close"] > last_c["open"])

        if near_buy or near_sell:
            buf = spec.spread_buffer_pips * PIP_SIZE
            min_sl = spec.min_sl_pips * PIP_SIZE
            if is_buy:
                sl = min(z.bottom - buf, z.ce50 - min_sl)
                dist = z.ce50 - sl
                tp1, tp2 = z.ce50 + dist * 1.5, z.ce50 + dist * 3.0
            else:
                sl = max(z.top + buf, z.ce50 + min_sl)
                dist = sl - z.ce50
                tp1, tp2 = z.ce50 - dist * 1.5, z.ce50 - dist * 3.0

            risk_usd, sl_pips, cent_lot = calc_cent_lot(spec, z.ce50, sl)
            half_lot = max(0.01, round(cent_lot * 0.5, 2))

            # Tự động ghi vào Google Sheets (kèm chống trùng lặp)
            sheet_note_line = ""
            if SHEETS_WEBHOOK_URL:
                sheet_model = "Unicorn" if z.model == "UNICORN" else "Silver Bullet"
                sheet_res = sheets_post({
                    "action": "log_signal",
                    "date": dt_vn.strftime("%Y-%m-%d"),
                    "time_vn": dt_vn.strftime("%H:%M"),
                    "session": sess["sheet_session"],
                    "pair": spec.exness_sym,
                    "model": sheet_model,
                    "direction": z.direction,
                    "lot": cent_lot,
                    "entry": round(z.ce50, 5),
                    "sl": round(sl, 5),
                    "tp1": round(tp1, 5),
                    "tp2": round(tp2, 5),
                    "note": f"H4 {h4_bias}/H1 {h1_bias} | {smt_label}",
                })
                if sheet_res and sheet_res.get("ok"):
                    if sheet_res.get("status") == "duplicate":
                        log.info("Tín hiệu %s %s đã được ghi trước đó (dòng #%s) — bỏ qua gửi trùng.", spec.exness_sym, z.direction, sheet_res.get("row"))
                        continue
                    sheet_note_line = f"\n• <b>Google Sheets:</b> ✅ Đã tự động ghi Nhật Ký (Dòng #{sheet_res.get('row')})"

            send_telegram(
                f"🚨 <b>[CẤP 3 · SẮP VÀO LỆNH {'MUA' if is_buy else 'BÁN'}] {spec.key} ({spec.exness_sym})</b>\n"
                f"• Lúc <code>{dt_vn.strftime('%H:%M')} VN</code> | <b>{z.model}</b> · {sess['label']}\n"
                f"• Đa khung: <b>H4 {h4_bias} | H1 {h1_bias}</b> · {get_tf_advice(df_closed)}\n"
                f"• SMT: {smt_label}\n"
                f"• Giá tham chiếu: <code>{cur_price:.5f}</code>\n"
                f"• <b>Entry Limit (50% CE):</b> <code>{z.ce50:.5f}</code>\n"
                f"• <b>Cắt lỗ (SL):</b> <code>{sl:.5f}</code> (~{sl_pips:.1f} pip)\n"
                f"• <b>Chốt lời:</b> TP1 (1.5R) <code>{tp1:.5f}</code> | TP2 (3R) <code>{tp2:.5f}</code>\n"
                f"• <b>Lot Exness Cent ($100):</b> <code>{cent_lot:.2f} cent lot</code> (Risk ${risk_usd:.2f})\n"
                f"  ↳ Chia lệnh trên app Exness: Chốt <code>{half_lot:.2f}</code> tại TP1 & dời hòa vốn, nuôi <code>{half_lot:.2f}</code> về TP2."
                + sheet_note_line
            )
            log.info("Đã gửi cảnh báo Cấp 3 Cloud: %s %s %s", spec.key, z.model, z.direction)


if __name__ == "__main__":
    run_once()
