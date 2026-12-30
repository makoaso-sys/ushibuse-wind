#!/usr/bin/env python3
"""
静的ダッシュボード生成 — wind.db から PNG と HTML を出力する。

サーバを立てずに「画像＋HTMLを置くだけ」で、スマホからどこでも見られるようにする。
GitHub Actions(クラウド)で定期実行し、GitHub Pages で公開する想定(README参照)。
PCの電源状態に依存しない。

出力:
  docs/forecast.png   … 複数モデル風予測チャート(m/s, JST, 曜日付き)
  docs/index.html     … それを表示するモバイル向けページ(自動再読込つき)

使い方:
  python generate_dashboard.py            # wind.db -> docs/
  python generate_dashboard.py --db ... --out ...
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone


import matplotlib
matplotlib.use("Agg")
import matplotlib.font_manager as fm
from matplotlib.font_manager import FontProperties
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
from matplotlib.ticker import FuncFormatter
from matplotlib.offsetbox import AnnotationBbox, DrawingArea
from matplotlib.patches import Circle as _MplCircle
import numpy as np

import obs_quality
import phase6_common as pc

MAX_LEAD = 72
# 気温・降水量の数字。72h表示で3h刻みが詰まり、13だと隣と接したため小さくした
TEMP_FONTSIZE = 11
PRECIP_FONTSIZE = 11
# 参考予測の線。判定には使わない並走表示(analysis/README.md §20)
# 系列5色との対は analysis/validate_palette.py で合格。判定時刻の縦線(#6741d9)とは色が近いが、
# あちらは時刻ラベル付きの縦の点線なので形で区別する
REF_COLOR = "#845ef7"
REF_LABEL = "参考: 補正の見直し案"

_LAT = 35.074094   # 牛臥海岸
_LON = 138.868262

# 日本語フォント: インストール済みのものを優先順に選択
_available_fonts = {f.name for f in fm.fontManager.ttflist}
for _f in ("Noto Sans CJK JP", "Noto Sans CJK", "Hiragino Sans", "YuGothic",
           "BIZ UDGothic", "IPAGothic", "AppleGothic", "sans-serif"):
    if _f in _available_fonts or _f == "sans-serif":
        plt.rcParams["font.family"] = _f
        break
plt.rcParams["axes.unicode_minus"] = False

# 天気シンボル用フォント(☀☁☔ が入っているもの。DejaVu Sans を優先)
_sym_fp = None
for _fn in ("DejaVu Sans", "Apple Symbols"):
    if _fn in _available_fonts:
        _sym_fp = FontProperties(family=_fn)
        break

_WD = ["月", "火", "水", "木", "金", "土", "日"]   # weekday() 0..6

# ── 田子の浦港 調和定数 (JCG 公開値ベース) ──────────────────────────
# 速度: °/h, H: m, g: phase lag (deg, Greenwich) — 外部APIなし・永続利用可
_TIDE_Z0 = 1.15          # 基準面上の平均水面 (m)
_TIDE_T0_JST = datetime(2000, 1, 1, 9, 0, 0)   # J2000 UTC を JST naive に換算
_TIDE_CONSTS = [
    ("M2", 28.984104, 0.577, 178.6),
    ("S2", 30.000000, 0.238, 199.1),
    ("N2", 28.439730, 0.124, 158.4),
    ("K1", 15.041069, 0.141, 221.6),
    ("O1", 13.943036, 0.103, 192.5),
    ("M4", 57.968208, 0.040, 320.0),
]


def _predict_tide_cm(dt_jst_naive_arr):
    """JST naive datetime の配列から潮位 (cm, 基準面からの高さ) を返す numpy 配列。"""
    h = np.full(len(dt_jst_naive_arr), _TIDE_Z0 * 100.0)
    for _, speed, H, g in _TIDE_CONSTS:
        for i, dt in enumerate(dt_jst_naive_arr):
            t_h = (dt - _TIDE_T0_JST).total_seconds() / 3600.0
            h[i] += H * 100.0 * math.cos(math.radians(speed * t_h - g))
    return h


def _tide_peaks(h, order=30):
    """潮位配列から極大(満潮)・極小(干潮)のインデックスを返す。order=30 → ±300分窓。"""
    hi, lo = [], []
    n = len(h)
    for i in range(order, n - order):
        seg = h[i - order: i + order + 1]
        if h[i] == seg.max():
            hi.append(i)
        if h[i] == seg.min():
            lo.append(i)
    return hi, lo

# 凡例の表示順
_LEGEND_ORDER = ["jma_msm", "jma_gsm", "gfs_seamless", "ecmwf_ifs025"]


def _is_daytime(dt_jst) -> bool:
    """日の出〜日の入りの間なら True(天文計算、外部ライブラリ不要)。"""
    n = dt_jst.timetuple().tm_yday
    decl = math.radians(23.45 * math.sin(math.radians(360 / 365 * (n - 81))))
    lat_r = math.radians(_LAT)
    cos_ha = -math.tan(lat_r) * math.tan(decl)
    cos_ha = max(-1.0, min(1.0, cos_ha))
    ha = math.degrees(math.acos(cos_ha))          # 日照半角(度)
    b = math.radians(360 / 365 * (n - 81))
    eot = (9.87 * math.sin(2 * b) - 7.53 * math.cos(b) - 1.5 * math.sin(b)) / 60
    solar_noon_utc = 12 - _LON / 15 - eot
    sunrise_utc = solar_noon_utc - ha / 15
    sunset_utc  = solar_noon_utc + ha / 15
    utc_h = (dt_jst.hour + dt_jst.minute / 60) - 9   # JST -> UTC
    if utc_h < 0:
        utc_h += 24
    return sunrise_utc <= utc_h <= sunset_utc


def _temp_color(temp) -> str:
    """気温 -> 段階的な色  赤/オレンジ/黄/水色/青"""
    if temp is None:   return "#aaa"
    if temp >= 30:     return "#E53935"   # 赤
    if temp >= 20:     return "#FB8C00"   # オレンジ
    if temp >= 10:     return "#FDD835"   # 黄
    if temp >= 0:      return "#29B6F6"   # 水色
    return             "#1565C0"          # 青


def _draw_crescent(ax, x_date, y_data, color="#FFB300"):
    """塗りつぶし三日月を2つの円パッチで描画する。"""
    da = DrawingArea(24, 24, 12, 12)
    da.add_artist(_MplCircle((0, 0),      9,   color=color, zorder=2))
    da.add_artist(_MplCircle((-3.5, 1.5), 7.5, color="white", zorder=3))
    ab = AnnotationBbox(da, (mdates.date2num(x_date), y_data),
                        xycoords="data", frameon=False, box_alignment=(0.5, 0.5),
                        zorder=5)
    ax.add_artist(ab)


def _wmo_label(code, daytime: bool = True) -> tuple[str, str]:
    """WMO天気コード -> (シンボル, 文字色)  ☀/☽=晴  ☁=曇/霧  ☔=雨/雪/雷"""
    if code is None:
        return "", "#aaa"
    c = int(code)
    if c <= 1:
        if daytime:
            return "☀", "#E65100"       # 快晴・晴れ (deep orange)
        else:
            return "☽", "#FFB300"       # 夜間晴れ — _draw_crescent で描画
    if c <= 60: return "☁", "#37474F"   # 曇り・霧・霧雨 (dark blue-grey)
    return "☔", "#0D47A1"               # 雨・雪・驟雨・雷雨 (dark blue)


def _fmt_date(x, pos=None):
    d = mdates.num2date(x)
    return f"{d.month}/{d.day}({_WD[d.weekday()]})\n{d:%H:%M}"


def _jst_naive(iso: str):
    return datetime.fromisoformat(iso).astimezone(pc.JST).replace(tzinfo=None)


def _dir_break(times, degs):
    """方位[0-360)の折れ線を、ラップ(隣接で>180のジャンプ)で NaN 分断して縦線を防ぐ。"""
    ts, ds = [], []
    for i, (t, d) in enumerate(zip(times, degs)):
        if i > 0 and abs(d - degs[i - 1]) > 180:
            ts.append(t); ds.append(np.nan)
        ts.append(t); ds.append(d)
    return ts, ds


def _load_cal() -> dict | None:
    """calibration.json を読む。なければ None。

    判定と同じものを見るよう phase6_common に一本化してある(グラフ描画用)。
    """
    return pc.load_calibration()


def _load_obs(fa_iso: str, hours: int = 12) -> list | None:
    """observations.db から作成時刻(fa)の直近 hours 時間の計測値を返す。

    戻り値: [(t_jst, speed_ms, gust_ms, dir_deg, temp_c), ...]  無ければ None。
    観測DBは Private のみに存在するため、なければ黙ってスキップする(公開側で安全)。
    """
    obs_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "observations.db")
    if not os.path.exists(obs_path):
        return None
    try:
        fa_utc = datetime.fromisoformat(fa_iso).astimezone(timezone.utc).replace(tzinfo=None)
        start = (fa_utc - timedelta(hours=hours)).isoformat()
        end = fa_utc.isoformat()
        oc = sqlite3.connect(obs_path)
        oc.row_factory = sqlite3.Row
        rows = oc.execute(
            """SELECT valid_time, wind_speed_ms, wind_dir_deg, wind_gust_ms, temp_c
               FROM observations WHERE valid_time BETWEEN ? AND ?
               ORDER BY valid_time""", (start, end)).fetchall()
        oc.close()
    except Exception:
        return None
    out = []
    for r in rows:
        t_jst = datetime.fromisoformat(r["valid_time"]) + timedelta(hours=9)  # UTC->JST naive
        # 取り込み側でも弾いているが、観測機のスパイクをそのまま描かないよう表示側でも通す
        v, _ = obs_quality.sanitize({k: r[k] for k in r.keys()})
        out.append((t_jst, v["wind_speed_ms"], v["wind_gust_ms"],
                    v["wind_dir_deg"], v["temp_c"]))
    return out or None


# ============================================================
# チャート生成
# ============================================================
def make_chart(conn, fa: str, path: str) -> None:
    # 影で収集しているモデル(PRODUCTION_MODELS 以外)は描かない
    models = [r["model"] for r in conn.execute(
        "SELECT DISTINCT model FROM forecasts WHERE fetched_at=? ORDER BY model", (fa,))
        if r["model"] in pc.PRODUCTION_MODELS]
    fig, (ax1, ax2, ax3, ax4) = plt.subplots(4, 1, figsize=(9, 11.1), sharex=True,
                                             gridspec_kw={"height_ratios": [3, 0.7, 0.98, 0.82]})
    colors = {"jma_msm": "#d6336c", "jma_gsm": "#f08c00",
              "ecmwf_ifs025": "#1f5fa5", "gfs_seamless": "#2f9e44"}

    cal = _load_cal()
    obs = _load_obs(fa)          # 直近12hの計測値(なければ None)

    # 現在時刻(発表時刻)を基準に表示窓を固定する。
    # past_days で予測が過去まで伸びても、左端は実測窓(12h前)に合わせる。
    now_jst     = datetime.fromisoformat(fa).astimezone(pc.JST).replace(tzinfo=None)
    chart_left  = now_jst - timedelta(hours=12)
    chart_right = now_jst + timedelta(hours=MAX_LEAD)

    # ── パネル1: 風速 ──────────────────────────────────────────
    t0 = None
    corrected_by_time: dict = {}

    for m in models:
        rows = conn.execute(
            """SELECT valid_time, wind_speed_ms FROM forecasts
               WHERE fetched_at=? AND model=? AND lead_hours<=?
               ORDER BY valid_time""", (fa, m, MAX_LEAD)).fetchall()
        if not rows:
            continue
        t = [_jst_naive(r["valid_time"]) for r in rows]
        ms_raw = [r["wind_speed_ms"] for r in rows]
        t0 = t0 or t[0]

        # 時間帯別バイアス補正
        if cal and m in cal["models"]:
            hb = cal["models"][m]["hourly_bias"]
            ob = cal["models"][m]["bias_overall"]
            wt = cal["models"][m]["weight"]
            ms = []
            for ti, v in zip(t, ms_raw):
                if v is not None:
                    c = max(0.0, v - hb.get(str(ti.hour), ob))
                    ms.append(c)
                    corrected_by_time.setdefault(ti, []).append((wt, c))
                else:
                    ms.append(None)
        else:
            ms = ms_raw
            for ti, v in zip(t, ms_raw):
                if v is not None:
                    corrected_by_time.setdefault(ti, []).append((1.0, v))

        lw    = (2.0 if m == "jma_msm" else 1.2) if cal else (2.8 if m == "jma_msm" else 1.5)
        alpha = 0.65 if cal else 1.0
        # 個別モデル線は未来のみ表示(過去は加重平均線だけにする)
        t_f  = [ti for ti in t if ti >= now_jst]
        ms_f = [v for ti, v in zip(t, ms) if ti >= now_jst]
        ax1.plot(t_f, ms_f, label=m,
                 color=colors.get(m, "#888"), linewidth=lw, marker="o",
                 markersize=2.5, alpha=alpha)

    # 加重アンサンブル線（補正済み）
    ens_t, ens_ms = [], []
    if corrected_by_time:
        ens_t  = sorted(corrected_by_time.keys())
        ens_ms = [sum(w * v for w, v in corrected_by_time[ti]) /
                  sum(w for w, _ in corrected_by_time[ti])
                  for ti in ens_t]
        if cal:
            ax1.plot(ens_t, ens_ms, color="#111", lw=2.8, ls="--",
                     label="加重平均（補正済み）", zorder=6)

    # 参考予測(実測風速の重みを外した補正)。判定には使わない。古い calibration.json には無い
    ref = pc.reference_calibration(cal)
    if ref:
        chosen_by_time: dict = {}
        in_sql, in_args = pc.sql_in_production()
        for r in conn.execute(
                f"""SELECT model, valid_time, wind_speed_ms, wind_u, wind_v FROM forecasts
                    WHERE fetched_at=? AND lead_hours<=? AND {in_sql}""",
                (fa, MAX_LEAD, *in_args)):
            chosen_by_time.setdefault(_jst_naive(r["valid_time"]), {})[r["model"]] = r
        ref_t = sorted(chosen_by_time)
        ref_ms = [pc.corrected_weighted(chosen_by_time[ti], ti, ref)[0] for ti in ref_t]
        ref_ms = [np.nan if v is None else v for v in ref_ms]
        ax1.plot(ref_t, ref_ms, color=REF_COLOR, lw=2.0, ls="-.", label=REF_LABEL, zorder=5.5)

    # 突風の加重平均
    gust_by_time: dict = {}
    n_models = max(len(models), 1)
    for m in models:
        grows = conn.execute(
            """SELECT valid_time, wind_gusts_ms FROM forecasts
               WHERE fetched_at=? AND model=? AND lead_hours<=? AND wind_gusts_ms IS NOT NULL
               ORDER BY valid_time""", (fa, m, MAX_LEAD)).fetchall()
        if not grows:
            continue
        wt = cal["models"][m]["weight"] if cal and m in cal["models"] else 1.0 / n_models
        for r in grows:
            ti = _jst_naive(r["valid_time"])
            gust_by_time.setdefault(ti, []).append((wt, r["wind_gusts_ms"]))
    if gust_by_time:
        gt = sorted(gust_by_time.keys())
        gms = [sum(w * v for w, v in gust_by_time[ti]) /
               sum(w for w, _ in gust_by_time[ti]) for ti in gt]
        ax1.plot(gt, gms, color="#e8590c", lw=1.5, ls=":", label="突風Gust(加重平均)", zorder=5)
        # 風速と突風の間を塗りつぶし
        if ens_t:
            ct = [ti for ti in ens_t if ti in gust_by_time]
            ew = [ens_ms[ens_t.index(ti)] for ti in ct]
            gw = [sum(w * v for w, v in gust_by_time[ti]) /
                  sum(w for w, _ in gust_by_time[ti]) for ti in ct]
            ax1.fill_between(ct, ew, gw, alpha=0.10, color="#e8590c")

    # ── 実測(計測)風速・突風: 作成時刻の直近12h ──
    if obs:
        # 実測 風速と突風の間を薄い灰色で塗る(両方そろう時刻のみ)
        both = [(o[0], o[1], o[2]) for o in obs if o[1] is not None and o[2] is not None]
        if both:
            ax1.fill_between([p[0] for p in both], [p[1] for p in both],
                             [p[2] for p in both], color="#888", alpha=0.18, zorder=5)
        # 実測 突風: 予測突風と同じ点線・濃い灰色
        og = [(o[0], o[2]) for o in obs if o[2] is not None]
        if og:
            ax1.plot([p[0] for p in og], [p[1] for p in og], color="#555",
                     lw=1.5, ls=":", label="実測 突風", zorder=7)
        # 実測 風速: 細い濃い灰色の実線(マーカーなし)
        os_ = [(o[0], o[1]) for o in obs if o[1] is not None]
        if os_:
            ax1.plot([p[0] for p in os_], [p[1] for p in os_], color="#555",
                     lw=1.4, label="実測 風速", zorder=8)

    ax1.axhspan(pc.SAIL_MIN_MS, pc.SAIL_MAX_MS, color="#2f9e44", alpha=0.08)
    ax1.axhline(pc.SAIL_MIN_MS, color="#2f9e44", ls="--", lw=1, alpha=.6)
    ax1.axhline(pc.SAIL_MAX_MS, color="#e8590c", ls="--", lw=1, alpha=.6)
    ax1.text(chart_left, pc.SAIL_MAX_MS + 0.3, "出走レンジ", color="#2f9e44", fontsize=9)
    ax1.set_ylabel("風速 (m/s)")
    # 0 より下に数値行(予測 / 実測)の帯を確保する。目盛は 0 以上のみ。
    _y_top    = max(pc.SAIL_MAX_MS + 2, 16)
    _row_pred = -_y_top * 0.075
    _row_obs  = -_y_top * 0.165
    _y_bottom = -_y_top * (0.225 if obs else 0.13)
    ax1.set_ylim(_y_bottom, _y_top)
    ax1.set_yticks(np.arange(0, _y_top + 0.01, 2))
    ax1.set_axisbelow(True)
    ax1.axhspan(_y_bottom, 0, facecolor="white", edgecolor="none", zorder=1.5)
    ax1.axhline(0, color="#bbb", lw=0.8, zorder=1.6)
    _fa = datetime.fromisoformat(fa).astimezone(pc.JST)
    ax1.set_title(f"Ushibuse Beach Multi-model Wind Forecast  (issued {_fa.month}/{_fa.day}"
                  f"({_WD[_fa.weekday()]}) {_fa:%H:%M} JST)", fontsize=12)
    ax1.grid(alpha=.25)

    # 凡例: 加重平均を先頭に、個別モデルを後ろに
    handles_dict = {line.get_label(): line for line in ax1.get_lines()}
    ordered_handles, ordered_labels = [], []
    for lbl in ["実測 風速", "実測 突風", "加重平均（補正済み）", REF_LABEL,
                "突風Gust(加重平均)"]:
        if lbl in handles_dict:
            ordered_handles.append(handles_dict[lbl])
            ordered_labels.append(lbl)
    for m in _LEGEND_ORDER:
        if m in handles_dict:
            ordered_handles.append(handles_dict[m])
            ordered_labels.append(m)
    ax1.legend(ordered_handles, ordered_labels, fontsize=8, loc="upper right",
               ncol=1, framealpha=0.8)

    # 出走判定の対象時刻に縦線
    for vtiso in pc.next_n_clock_valid_times(conn, fa, pc.TARGET_HOURS_JST):
        x = _jst_naive(vtiso)
        hour = datetime.fromisoformat(vtiso).astimezone(pc.JST).hour
        ax1.axvline(x, color="#6741d9", ls=":", lw=1.3, alpha=.7)
        ax1.text(x, 0.15, f"{hour:02d}:00", color="#6741d9",
                 fontsize=8, ha="center", va="bottom", zorder=3,
                 bbox=dict(facecolor="white", edgecolor="none", pad=0.6, alpha=0.85))

    # ── パネル1の一番下: 3時間おきの風速数値(予測=加重平均 / 実測) ──
    _ens_map = {ti: v for ti, v in zip(ens_t, ens_ms)}
    _obs_map = {o[0]: o[1] for o in obs} if obs else {}

    def _at(dmap, ti, tol_min=30):
        """ti に最も近い(±tol_min 分)値を返す。無ければ None。"""
        best, bd = None, timedelta(minutes=tol_min)
        for k, v in dmap.items():
            if v is None:
                continue
            d = abs(k - ti)
            if d <= bd:
                best, bd = v, d
        return best

    ax1.text(-0.008, _row_pred, "予測", transform=ax1.get_yaxis_transform(),
             ha="right", va="center", fontsize=9, color="#111")
    if obs:
        ax1.text(-0.008, _row_obs, "実測", transform=ax1.get_yaxis_transform(),
                 ha="right", va="center", fontsize=9, color="#555")

    _lt = chart_left.replace(minute=0, second=0, microsecond=0)
    while _lt.hour % 3 != 0:
        _lt += timedelta(hours=1)
    while _lt <= chart_right - timedelta(minutes=30):
        if _lt >= chart_left + timedelta(minutes=30):
            pv = _at(_ens_map, _lt)
            if pv is not None:
                ax1.text(_lt, _row_pred, f"{pv:.1f}", ha="center", va="center",
                         fontsize=9, color="#111", zorder=3)
            ov = _at(_obs_map, _lt)
            if obs and ov is not None:
                ax1.text(_lt, _row_obs, f"{ov:.1f}", ha="center", va="center",
                         fontsize=9, color="#555", zorder=3)
        _lt += timedelta(hours=3)

    # 日時軸はパネル1の下に置く(パネル4ではなく)
    ax1.xaxis.set_major_formatter(FuncFormatter(_fmt_date))
    ax1.tick_params(axis="x", labelbottom=True, labelsize=9)

    # ── パネル2: 風向（0-360°の折れ線, N/E/S/W/N） ─────────────────
    # 補正済み加重平均の風向(吹いてくる向き)を計算する
    dir_by_time: dict = {}
    _n_models = max(len(models), 1)
    for m in models:
        drows = conn.execute(
            """SELECT valid_time, wind_u, wind_v FROM forecasts
               WHERE fetched_at=? AND model=? AND lead_hours<=? AND wind_u IS NOT NULL
               ORDER BY valid_time""", (fa, m, MAX_LEAD)).fetchall()
        if not drows:
            continue
        # 風向は専用の重みを使う。風向に情報を持たないモデル(2026-07 時点では
        # ecmwf_ifs025)は dir_weight=0 で除外される。古い calibration.json には
        # このキーが無いので weight にフォールバックする。
        if cal and m in cal["models"]:
            wt = cal["models"][m].get("dir_weight", cal["models"][m]["weight"])
        else:
            wt = 1.0 / _n_models
        if wt <= 0:
            continue
        for r in drows:
            ti = _jst_naive(r["valid_time"])
            u_r, v_r = r["wind_u"], r["wind_v"]
            if cal and m in cal["models"]:
                hdb = cal["models"][m].get("hourly_dir_bias", {})
                bias_deg = hdb.get(str(ti.hour), cal["models"][m]["dir_bias"])
                bias_rad = math.radians(bias_deg)
                # バイアス = 予報 - 実測 なので、補正後の風向は θ-b(phase6_common と同じ式)。
                u_r = r["wind_u"] * math.cos(bias_rad) - r["wind_v"] * math.sin(bias_rad)
                v_r = r["wind_u"] * math.sin(bias_rad) + r["wind_v"] * math.cos(bias_rad)
            dir_by_time.setdefault(ti, []).append((wt, u_r, v_r))

    # 予測: 過去は青線、未来は3時間おきの青矢印（中心をSの線=180°に固定）
    if dir_by_time:
        ft = sorted(dir_by_time.keys())
        fu, fv, fdir = [], [], []
        for ti in ft:
            entries = dir_by_time[ti]
            w_tot = sum(w for w, _, _ in entries)
            au = sum(w * u for w, u, _ in entries) / w_tot
            av = sum(w * v for w, _, v in entries) / w_tot
            fu.append(au); fv.append(av)
            fdir.append(pc.uv_to_speed_dir(au, av)[1])   # 吹いてくる向き(度)

        past_idx = [i for i, ti in enumerate(ft) if ti <= now_jst]
        if past_idx:
            pt = [ft[i] for i in past_idx]
            pdir = [fdir[i] for i in past_idx]
            lt, ld = _dir_break(pt, pdir)
            ax2.plot(lt, ld, color="#1f5fa5", lw=1.6, zorder=4)

        fut_idx = [i for i, ti in enumerate(ft) if ti >= now_jst][::3]
        if fut_idx:
            qt = [ft[i] for i in fut_idx]
            qu = np.array([fu[i] for i in fut_idx], dtype=float)
            qv = np.array([fv[i] for i in fut_idx], dtype=float)
            qmag = np.hypot(qu, qv); qmag[qmag == 0] = 1.0
            ax2.quiver(qt, np.full(len(qt), 180), qu / qmag, qv / qmag, color="#1f5fa5",
                       angles="uv", scale_units="inches", scale=2.2, width=0.004,
                       headwidth=4, headlength=5, pivot="mid", zorder=6)

    # 実測: 灰線（直近12h）
    if obs:
        ot = [o[0] for o in obs if o[3] is not None]
        oval = [o[3] for o in obs if o[3] is not None]
        if ot:
            lt, ld = _dir_break(ot, oval)
            ax2.plot(lt, ld, color="#555", lw=1.4, label="実測", zorder=5)

    ax2.set_ylim(0, 360)
    ax2.set_yticks([0, 90, 180, 270, 360])
    ax2.set_yticklabels(["N", "E", "S", "W", "N"], fontsize=9)
    ax2.set_ylabel("風向", fontsize=11)
    _dir_note = "風が吹いてくる向き ／ 青線=予測(過去) 矢印=予測(未来,3hおき)"
    if obs:
        _dir_note += " 灰線=実測(直近12h)"
    ax2.text(0.005, 0.97, _dir_note, transform=ax2.transAxes,
             fontsize=8, va="top", color="#555")
    ax2.grid(alpha=.2)

    # ── パネル3: 天気・気温・降水（テキスト表形式） ──────────────

    # 全モデルのweather_code・降水量を取得（多数決・中央値計算用）
    in_sql, in_args = pc.sql_in_production()
    all_wx = conn.execute(
        f"""SELECT valid_time, weather_code, precipitation_mm FROM forecasts
           WHERE fetched_at=? AND lead_hours<=? AND {in_sql}
           ORDER BY valid_time""", (fa, MAX_LEAD, *in_args)).fetchall()

    # 気温は jma_msm と gfs_seamless の平均を使う。
    #
    # 2026-07-27〜08-13 の実測照合(18日/385点, lead 3〜27h)より。単独の MAE は
    # gfs 1.05 / msm 1.09 °C でこの2つに有意差はない(対応のある95%CI が0をまたぐ)が、
    # 平均すると 0.97 °C まで下がり、両者に対して有意に良い(vs gfs -0.085
    # [-0.142,-0.029], vs msm -0.124 [-0.178,-0.070])。全 lead 帯で勝ち、
    # 大外し(|誤差|>3°C)も 14/385 と最小。誤差の向きが逆(gfs bias -0.12,
    # msm +0.31)なので打ち消し合う。
    #
    # 他候補は不採用: icon/jma_gsm/ecmwf は有意に劣る。tenki.jp は時刻別バイアス
    # 補正をすれば 0.99 まで下がるが、改善の正体は系統誤差(11時 +2.5°C)で補正の
    # 維持が要るうえ、他サイトのスクレイピングに依存するので割に合わない。
    # 検証は analysis/temp_source_compare.py と temp-source-compare.yml。
    #
    # AVG は NULL を無視するので、片方のモデルの気温が欠けた回でも値が出る
    # (jma_msm は他モデルより気温の欠損がやや多い)。
    temp_map = {r["valid_time"]: r["temp_c"] for r in conn.execute(
        """SELECT valid_time, AVG(temperature_2m_c) AS temp_c FROM forecasts
           WHERE fetched_at=? AND model IN ('jma_msm','gfs_seamless')
             AND lead_hours<=?
           GROUP BY valid_time
           HAVING temp_c IS NOT NULL
           ORDER BY valid_time""", (fa, MAX_LEAD)).fetchall()}

    # valid_time ごとに集約
    from collections import defaultdict
    _wx_codes: dict = defaultdict(list)
    _precip_vals: dict = defaultdict(list)
    for r in all_wx:
        if r["weather_code"] is not None:
            _wx_codes[r["valid_time"]].append(int(r["weather_code"]))
        if r["precipitation_mm"] is not None:
            _precip_vals[r["valid_time"]].append(r["precipitation_mm"])
    valid_times = sorted(set(r["valid_time"] for r in all_wx))

    # y軸: 3行構成(天気=2.5, 気温=1.5, 降水=0.5)
    ax3.set_ylim(0, 3)
    ax3.set_yticks([0.5, 1.5, 2.5])
    ax3.set_yticklabels(["降水量\n(mm/h)", "気温\n(°C)", "天気"], fontsize=11)
    ax3.tick_params(axis="y", length=0)
    ax3.axhline(1.0, color="#ddd", lw=0.7)
    ax3.axhline(2.0, color="#ddd", lw=0.7)

    step = 3
    for i, vt in enumerate(valid_times):
        if i % step != 0:
            continue
        x = _jst_naive(vt)
        if x < now_jst:            # 過去は実測(下で気温を描画)に任せ、予測は未来のみ
            continue

        # 天気シンボル: 4モデル多数決 (y=2.5)
        codes = _wx_codes.get(vt, [])
        n = len(codes)
        n_sunny = sum(1 for c in codes if c <= 1)
        n_rainy = sum(1 for c in codes if c >= 61)
        if n >= 2 and n_sunny * 2 >= n:
            vote_code = 0    # 晴れ多数
        elif n >= 2 and n_rainy * 2 >= n:
            vote_code = 99   # 雨多数
        elif n > 0:
            vote_code = 3    # 曇り
        else:
            vote_code = None
        label, color = _wmo_label(vote_code, daytime=_is_daytime(x))
        if label == "☽":
            _draw_crescent(ax3, x, 2.5, color)
        else:
            ax3.text(x, 2.5, label if label else "--", ha="center", va="center",
                     fontsize=22, color=color, fontproperties=_sym_fp)

        # 気温 (jma_msm、y=1.5)
        temp = temp_map.get(vt)
        t_color = _temp_color(temp)
        ax3.text(x, 1.5, f"{temp:.0f}°" if temp is not None else "--",
                 ha="center", va="center", fontsize=TEMP_FONTSIZE, color=t_color, fontweight="bold")

        # 降水量: 4モデル中央値 (y=0.5) — 四捨五入後の値で色を決定
        pvals = _precip_vals.get(vt, [])
        precip = float(np.median(pvals)) if pvals else None
        precip_int = round(precip) if precip is not None else None
        precip_txt = str(precip_int) if precip_int is not None else "--"
        color = "#1565C0" if (precip_int or 0) > 0 else "#999"
        ax3.text(x, 0.5, precip_txt, ha="center", va="center",
                 fontsize=PRECIP_FONTSIZE, color=color, fontweight="bold" if (precip_int or 0) > 0 else "normal")

    # 実測気温を灰字で気温行(y=1.5)に重ねる。3時間おき。
    # 左端(12h前)は数字がグラフからはみ出るため表示しない。
    if obs:
        for o in obs[::3]:
            temp = o[4]
            if temp is None or o[0] < chart_left + timedelta(hours=1):
                continue
            ax3.text(o[0], 1.5, f"{temp:.0f}°", ha="center", va="center",
                     fontsize=TEMP_FONTSIZE, color="#666", fontweight="bold")

    ax3.grid(alpha=.2, axis="x")

    # ── パネル4: 潮位（田子の浦港 調和定数による計算値） ───────────────
    # 表示範囲より前後6h広く計算し、左端(最初の満潮)近くの極値も検出できるようにする。
    pad = timedelta(hours=6)
    tide_start = chart_left - pad
    n_tide = int(((chart_right + pad) - tide_start).total_seconds() // 600) + 1  # 10分刻み
    dt_tide = [tide_start + timedelta(minutes=10 * i) for i in range(n_tide)]
    h_tide  = _predict_tide_cm(dt_tide)
    ax4.plot(dt_tide, h_tide, color="#1565C0", lw=1.8, zorder=3)
    ax4.fill_between(dt_tide, 0, h_tide, alpha=0.15, color="#1565C0", zorder=2)
    hi_idx, lo_idx = _tide_peaks(h_tide, order=30)
    for idx in hi_idx:
        dt, hv = dt_tide[idx], h_tide[idx]
        if not (chart_left <= dt <= chart_right):     # 表示範囲内の極値のみ注記
            continue
        ax4.annotate(f"満 {hv:.0f}cm\n{dt:%H:%M}",
                     xy=(dt, hv), xytext=(0, 2), textcoords="offset points",
                     ha="center", fontsize=7, color="#C62828", fontweight="bold")
    for idx in lo_idx:
        dt, hv = dt_tide[idx], h_tide[idx]
        if not (chart_left <= dt <= chart_right):
            continue
        ax4.annotate(f"干 {hv:.0f}cm\n{dt:%H:%M}",
                     xy=(dt, hv), xytext=(0, -16), textcoords="offset points",
                     ha="center", fontsize=7, color="#1565C0", fontweight="bold",
                     annotation_clip=False)
    ax4.set_ylim(0, 280)
    ax4.set_ylabel("潮位 (cm)", fontsize=10)
    ax4.grid(alpha=0.2, axis="x")
    ax4.tick_params(axis="x", labelbottom=False)

    ax1.set_xlim(chart_left, chart_right)   # 共有軸: 実測窓(左)〜MAX_LEAD先(右)に固定
    # 下端は干潮の注記(軸の外にはみ出す)用に少し空ける
    plt.tight_layout(rect=(0, 0.028, 1, 1))

    # パネル1の下に日時ラベルを入れた分、tight_layout が全段の隙間を等しく広げて
    # しまう。パネル2〜4の隙間だけ詰め直し、空いた分を各段の高さに戻す。
    _axes = (ax2, ax3, ax4)
    _pos = [a.get_position() for a in _axes]
    _gap = 0.012
    _top, _bottom = _pos[0].y1, _pos[-1].y0
    _tot = sum(p.height for p in _pos)
    _avail = (_top - _bottom) - _gap * (len(_axes) - 1)
    _y = _top
    for _a, _p in zip(_axes, _pos):
        _h = _avail * _p.height / _tot
        _a.set_position([_p.x0, _y - _h, _p.width, _h])
        _y -= _h + _gap
    plt.savefig(path, dpi=110)
    plt.close(fig)


# ============================================================
# HTML 生成
# ============================================================
HTML = """<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="1800">
<title>Ushibuse Beach Wind Forecast</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ font-family: system-ui, sans-serif; margin: 0; padding: 16px;
         max-width: 900px; margin-inline: auto; }}
  h1 {{ font-size: 1.3rem; margin: .2em 0; }}
  .updated {{ color: #888; font-size: .85rem; margin: 0 0 12px; }}
  .cards {{ display: flex; gap: 10px; flex-wrap: wrap; margin-bottom: 14px; }}
  .card {{ flex: 1 1 140px; border: 1px solid #ccc8; border-radius: 12px;
          padding: 12px 14px; }}
  .card .lead {{ font-size: .8rem; color: #888; }}
  .card .v {{ font-size: 1.5rem; font-weight: 700; }}
  .card .verdict {{ font-size: 1rem; margin-top: 4px; }}
  .ok {{ color: #2f9e44; }}
  .no {{ color: #e8590c; }}
  img {{ width: 100%; height: auto; border: 1px solid #ccc8; border-radius: 12px; }}
  .card .ref {{ color: #888; font-size: .8rem; margin-top: 6px; }}
  .note {{ color: #888; font-size: .8rem; margin-top: 10px; }}
</style>
</head>
<body>
<h1>🏄 Ushibuse Beach Wind Forecast</h1>
<p class="updated">最終更新: {updated} JST　/　出走レンジ {smin:.0f}–{smax:.0f} m/s</p>
<div class="cards">{cards}</div>
<img src="forecast.png?v={ver}" alt="複数モデル風予測">
<p class="note">出走判定は 10:00 / 14:00（JST）時点の補正済み加重平均風速に基づく（補正データがない場合は単純平均）。このページは約30分ごとに自動再読込します。</p>
<p class="note">【出走判定条件】風速 {smin:.0f}〜{smax:.0f} m/s（風向は判定に使っていません。表示のみ）</p>{ref_note}
</body>
</html>
"""

CARD = """<div class="card">
  <div class="lead">{when}</div>
  <div class="v">{speed:.1f} m/s</div>
  <div>{compass}（{deg}°）</div>
  <div class="verdict {cls}">{verdict}</div>{ref}
</div>"""


CARD_REF = """
  <div class="ref">参考: {speed:.1f} m/s（判定には不使用）</div>"""

REF_NOTE = """
<p class="note">【参考: 補正の見直し案】検証中の別の補正による予測です。全体の誤差は小さい一方、強く吹く日は低めに出る傾向があります。出走判定と通知には使っていません。</p>"""


def make_html(conn, fa: str, path: str) -> None:
    cards = []
    has_ref = False
    for vt_iso in pc.next_n_clock_valid_times(conn, fa, pc.TARGET_HOURS_JST):
        # 補正済み加重平均の風速・風向、およびそれに基づく出走可否は
        # phase6_common.evaluate_at() が返す(notify.py と同じ判定を使う)。
        ev = pc.evaluate_at(conn, vt_iso, fa)
        if not ev:
            continue
        vt = ev["valid_time_jst"]
        when = vt.strftime(f"%-m/%-d({_WD[vt.weekday()]}) %H:%M") if vt else "-"
        ref_speed = ev["reference_speed_ms"]
        has_ref = has_ref or ref_speed is not None
        cards.append(CARD.format(
            ref=CARD_REF.format(speed=ref_speed) if ref_speed is not None else "",
            when=when, speed=ev["mean_speed_ms"],
            compass=ev["mean_compass"], deg=ev["mean_dir_deg"],
            cls="ok" if ev["sailable"] else "no",
            verdict="✅ 出走可" if ev["sailable"] else "⚠️ 見送り"))
    _fa = datetime.fromisoformat(fa).astimezone(pc.JST)
    updated = f"{_fa.month}/{_fa.day}({_WD[_fa.weekday()]}) {_fa:%H:%M}"
    ver = re.sub(r"\D", "", fa)[:12]
    html = HTML.format(updated=updated, smin=pc.SAIL_MIN_MS, smax=pc.SAIL_MAX_MS,
                       cards="".join(cards), ver=ver,
                       ref_note=REF_NOTE if has_ref else "")
    with open(path, "w", encoding="utf-8") as f:
        f.write(html)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="wind.db")
    ap.add_argument("--out", default="docs")
    args = ap.parse_args()

    conn = pc.connect(args.db)
    # 旧DBに新カラムがない場合のマイグレーション
    for sql in ("ALTER TABLE forecasts ADD COLUMN weather_code INTEGER",
                "ALTER TABLE forecasts ADD COLUMN precipitation_prob REAL",
                "ALTER TABLE forecasts ADD COLUMN precipitation_mm REAL"):
        try:
            conn.execute(sql)
        except Exception:
            pass
    conn.commit()
    fa = pc.latest_fetched_at(conn)
    if not fa:
        print("予測データがありません。先に collect_forecasts.py を実行してください。")
        return
    os.makedirs(args.out, exist_ok=True)
    make_chart(conn, fa, os.path.join(args.out, "forecast.png"))
    make_html(conn, fa, os.path.join(args.out, "index.html"))
    print(f"生成完了: {args.out}/index.html, {args.out}/forecast.png  (発表 {fa} UTC)")


if __name__ == "__main__":
    main()
