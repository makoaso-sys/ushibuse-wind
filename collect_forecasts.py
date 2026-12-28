#!/usr/bin/env python3
"""
牛臥海岸 風予測システム — フェーズ1: 気象モデル取得パイプライン
================================================================

複数の気象モデル(JMA MSM/GSM, ECMWF IFS/AIFS, GFS ...)の 12〜24 時間先予測を
Open-Meteo から定期取得し、SQLite に「縦持ち」(1予測点=1行)で蓄積する。

設計上の要点:
  * fetched_at(取得時刻=UTC)を発表時刻の代理として必ず記録する。
    Open-Meteo の通常 forecast API はモデルの初期時刻(init)を返さないため、
    リーク防止の基準には「取得時点で実際に手に入っていた」= fetched_at を使う。
    lead_hours = valid_time - fetched_at。これは保守的(過去の情報を先取りしない)。
  * モデルは config の MODELS で増減できる。1モデル=1リクエストにして、
    応答キーが素直(suffix なし)になるようにし、失敗を1モデルに閉じ込める。
  * 風速・風向はその場で u(東向き)・v(北向き)成分に分解して保存する。

使い方:
  python collect_forecasts.py            # 実際に取得して保存
  python collect_forecasts.py --demo     # ネット不要。合成データで一連の流れを検証
  python collect_forecasts.py --db /path/to/wind.db
"""

from __future__ import annotations

import argparse
import math
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

# ============================================================
# 設定(ここを編集する)
# ============================================================

# 牛臥海岸のおおよその座標。MSM は 5km 格子なので厳密でなくてよいが、
# 必要なら地図で確認して微調整すること。
LATITUDE = 35.074094
LONGITUDE = 138.868262
LOCATION_NAME = "Ushibuse Beach, Numazu"

# 取得するモデル(Open-Meteo の model 識別子)。
# 確実に動く定番から始め、AI 系は識別子が変わりやすいので任意で有効化する。
# 応答が空のモデルは自動でスキップしログに残るので、無効な ID があっても落ちない。
MODELS = [
    "jma_msm",        # 気象庁メソモデル 5km(日本特化・本命)
    "jma_gsm",        # 気象庁全球モデル
    "ecmwf_ifs025",   # ECMWF IFS 0.25°
    "gfs_seamless",   # NOAA GFS
    # --- 影で収集(2026-12-05〜)。本番の判定・補正には入らない ---
    # 本番に使うのは phase6_common.PRODUCTION_MODELS だけ。ここに足しただけでは効かない。
    # 方式の違うモデルを並べて、冬型で割れた日にどちらが当たるかを見るために集める。
    # 収集していない期間は後から遡れないので、評価より先に収集を始めている。
    "ecmwf_aifs025_single",  # ECMWF の AI モデル AIFS(0.25°)。6時間刻みを1時間へ補間した値。
                             # 突風は全時刻 null。旧ID "ecmwf_aifs025" は全時刻 null を返す
    "ecmwf_ifs",             # ECMWF IFS 9km 版。上空(925/850hPa)は全時刻 null。
                             # 格子点は 35.114, 138.841(浜の北北西約5kmの内陸)
    # "gfs_graphcast025",# GFS GraphCast(未検証)
]

# 取得する気象変数(Open-Meteo hourly 変数名)
HOURLY_VARS = [
    "wind_speed_10m",
    "wind_direction_10m",
    "wind_gusts_10m",
    "surface_pressure",
    "temperature_2m",
    "weather_code",
    "precipitation_probability",
    "precipitation",
    # 上空風。地上風は局地の地形効果で乱れるが、上空風は総観規模の場を保つため
    # 海風の発達判定に効く見込みがある(2026-07 時点では蓄積のみ、評価はデータが
    # 貯まってから)。4モデルとも取得可能なことを実機で確認済み。
    "wind_speed_925hPa",
    "wind_direction_925hPa",
    "wind_speed_850hPa",
    "wind_direction_850hPa",
    # 気圧面の気温と高度。静的安定度 N(ブラント・バイサラ振動数)を出すために要る。
    #   θ = T(1000/p)^0.286、N^2 = (g/θ)(dθ/dz)
    # N はフルード数 Fr = U/(N*h) の分母で、「風が尾根を越えるか迂回するか」を表す。
    # h は沼津アルプス 400m と愛鷹 1500m の2つを想定(analysis/README.md §9)。
    # 高度は気圧面の実際の高さなので、2層の θ の差を取る z 座標として使う。
    # 4モデルとも取得できることを実機で確認済み(2026-09-12)。
    "temperature_925hPa",
    "temperature_850hPa",
    "geopotential_height_925hPa",
    "geopotential_height_850hPa",
    # 気圧面の相対湿度。上の気温と合わせて**湿潤**の安定度(湿潤ブラント・バイサラ)を出せる。
    # 雲の中では乾燥 N より小さくなるため、Fr = U/(N*h) の分母が変わり「越えるか迂回するか」
    # の判定が変わる。海風は湿っていることが多いのでこの地点では効きうる。
    "relative_humidity_925hPa",
    "relative_humidity_850hPa",
    # 海風の駆動力まわり。日射が海陸温度差を作り、雲量がそれを鈍らせる。
    # ⚠️ jma_gsm は shortwave_radiation を全時刻 null で返す(2026-09-12 実機確認)。
    # 不具合ではなくモデル側に無いだけなので、NULL のまま保存して下流で落とす。
    # 他3モデル(jma_msm / ecmwf_ifs025 / gfs_seamless)は取得できる。
    "shortwave_radiation",
    "cloud_cover",
]

FORECAST_DAYS = 4          # UTC 0時起点の日数。表示の72h先を発表時刻に依らず確保するには4日要る
PAST_DAYS = 1              # 過去分も取得し、実測(直近12h)と予測を現在時刻で連続にする
PAST_KEEP_HOURS = 13       # 表示用に残す過去hourの範囲(実測窓12h+余裕)。これ以前は捨てる
WIND_SPEED_UNIT = "ms"     # m/s で取得(u/v 計算が素直。1kt = 0.514 m/s)
DB_PATH = "wind.db"
API_URL = "https://api.open-meteo.com/v1/forecast"
HTTP_TIMEOUT = 30          # seconds

# Open-Meteo は稀に障害を起こす(2026-09-06 09:01 UTC の例では全モデルが数十msで
# 500 や空bodyを返した)。数秒空けて数回粘れば大抵は復旧するので、1回の失敗で
# その回の取得を丸ごと落とさない。
FETCH_ATTEMPTS = 3         # 1モデルあたりの試行回数(初回 + リトライ2回)
RETRY_WAIT_SEC = 5         # 初回リトライまでの待ち(秒)。試行ごとに延ばす


# ============================================================
# 風の u/v 変換(気象慣習: 風向 = 風が吹いてくる向き)
# ============================================================

def deg_to_uv(speed: float, dir_deg: float) -> tuple[float, float]:
    """風速・風向 -> u(東向き), v(北向き)成分。"""
    r = math.radians(dir_deg)
    u = -speed * math.sin(r)
    v = -speed * math.cos(r)
    return u, v


# ============================================================
# SQLite
# ============================================================

SCHEMA = """
CREATE TABLE IF NOT EXISTS forecasts (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    model                TEXT    NOT NULL,
    fetched_at           TEXT    NOT NULL,
    valid_time           TEXT    NOT NULL,
    lead_hours           REAL    NOT NULL,
    wind_speed_ms        REAL,
    wind_dir_deg         REAL,
    wind_u               REAL,
    wind_v               REAL,
    surface_pressure_hpa REAL,
    temperature_2m_c     REAL,
    weather_code         INTEGER,
    precipitation_prob   REAL,
    precipitation_mm     REAL,
    wind_gusts_ms        REAL,
    latitude             REAL,
    longitude            REAL,
    UNIQUE(model, fetched_at, valid_time)
);
CREATE INDEX IF NOT EXISTS idx_valid      ON forecasts(valid_time);
CREATE INDEX IF NOT EXISTS idx_model_valid ON forecasts(model, valid_time);
CREATE INDEX IF NOT EXISTS idx_lead       ON forecasts(model, lead_hours);
"""

_MIGRATIONS = [
    "ALTER TABLE forecasts ADD COLUMN weather_code INTEGER",
    "ALTER TABLE forecasts ADD COLUMN precipitation_prob REAL",
    "ALTER TABLE forecasts ADD COLUMN precipitation_mm REAL",
    "ALTER TABLE forecasts ADD COLUMN wind_gusts_ms REAL",
    "ALTER TABLE forecasts ADD COLUMN wind_speed_925_ms REAL",
    "ALTER TABLE forecasts ADD COLUMN wind_dir_925_deg REAL",
    "ALTER TABLE forecasts ADD COLUMN wind_speed_850_ms REAL",
    "ALTER TABLE forecasts ADD COLUMN wind_dir_850_deg REAL",
    "ALTER TABLE forecasts ADD COLUMN temp_925_c REAL",
    "ALTER TABLE forecasts ADD COLUMN temp_850_c REAL",
    "ALTER TABLE forecasts ADD COLUMN gph_925_m REAL",
    "ALTER TABLE forecasts ADD COLUMN gph_850_m REAL",
    "ALTER TABLE forecasts ADD COLUMN rh_925_pct REAL",
    "ALTER TABLE forecasts ADD COLUMN rh_850_pct REAL",
    "ALTER TABLE forecasts ADD COLUMN shortwave_wm2 REAL",
    "ALTER TABLE forecasts ADD COLUMN cloud_cover_pct REAL",
]

INSERT_SQL = """
INSERT OR IGNORE INTO forecasts
    (model, fetched_at, valid_time, lead_hours,
     wind_speed_ms, wind_dir_deg, wind_u, wind_v,
     surface_pressure_hpa, temperature_2m_c,
     weather_code, precipitation_prob, precipitation_mm,
     wind_gusts_ms, latitude, longitude,
     wind_speed_925_ms, wind_dir_925_deg,
     wind_speed_850_ms, wind_dir_850_deg,
     temp_925_c, temp_850_c, gph_925_m, gph_850_m,
     rh_925_pct, rh_850_pct, shortwave_wm2, cloud_cover_pct)
VALUES
    (:model, :fetched_at, :valid_time, :lead_hours,
     :wind_speed_ms, :wind_dir_deg, :wind_u, :wind_v,
     :surface_pressure_hpa, :temperature_2m_c,
     :weather_code, :precipitation_prob, :precipitation_mm,
     :wind_gusts_ms, :latitude, :longitude,
     :wind_speed_925_ms, :wind_dir_925_deg,
     :wind_speed_850_ms, :wind_dir_850_deg,
     :temp_925_c, :temp_850_c, :gph_925_m, :gph_850_m,
     :rh_925_pct, :rh_850_pct, :shortwave_wm2, :cloud_cover_pct)
"""


def init_db(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    for sql in _MIGRATIONS:
        try:
            conn.execute(sql)
        except sqlite3.OperationalError:
            pass  # column already exists
    conn.commit()
    return conn


def insert_rows(conn: sqlite3.Connection, rows: list[dict]) -> int:
    cur = conn.executemany(INSERT_SQL, rows)
    conn.commit()
    return cur.rowcount


# ============================================================
# 取得とパース
# ============================================================

def parse_utc(t: str) -> datetime:
    """Open-Meteo の '2026-06-20T06:00' を UTC aware datetime にする。"""
    return datetime.fromisoformat(t).replace(tzinfo=timezone.utc)


def _get(seq, i):
    return seq[i] if seq and i < len(seq) and seq[i] is not None else None


def parse_payload(model: str, fetched_at: datetime, payload: dict) -> list[dict]:
    """Open-Meteo の単一モデル応答を行リストに変換する(直近の過去hourも表示用に保持)。"""
    hourly = payload.get("hourly") or {}
    times = hourly.get("time") or []
    speed = hourly.get("wind_speed_10m") or []
    wdir = hourly.get("wind_direction_10m") or []
    gusts = hourly.get("wind_gusts_10m") or []
    pres = hourly.get("surface_pressure") or []
    temp = hourly.get("temperature_2m") or []
    wcode = hourly.get("weather_code") or []
    prob = hourly.get("precipitation_probability") or []
    precip = hourly.get("precipitation") or []
    sp925 = hourly.get("wind_speed_925hPa") or []
    dir925 = hourly.get("wind_direction_925hPa") or []
    sp850 = hourly.get("wind_speed_850hPa") or []
    dir850 = hourly.get("wind_direction_850hPa") or []
    t925 = hourly.get("temperature_925hPa") or []
    t850 = hourly.get("temperature_850hPa") or []
    g925 = hourly.get("geopotential_height_925hPa") or []
    g850 = hourly.get("geopotential_height_850hPa") or []
    rh925 = hourly.get("relative_humidity_925hPa") or []
    rh850 = hourly.get("relative_humidity_850hPa") or []
    swr = hourly.get("shortwave_radiation") or []
    cc = hourly.get("cloud_cover") or []

    rows: list[dict] = []
    for i, t in enumerate(times):
        vt = parse_utc(t)
        lead = (vt - fetched_at).total_seconds() / 3600.0
        # 直近の過去hour(実測との連続表示用)だけ残し、それ以前は捨てる。
        # lead<0 は「後追い(ナウキャスト相当)」なので、補正は calibrate 側で lead>=0 に限定する。
        if lead < -PAST_KEEP_HOURS:
            continue
        sp = _get(speed, i)
        di = _get(wdir, i)
        u = v = None
        if sp is not None and di is not None:
            u, v = deg_to_uv(sp, di)
        rows.append({
            "model": model,
            "fetched_at": fetched_at.isoformat(),
            "valid_time": vt.isoformat(),
            "lead_hours": round(lead, 2),
            "wind_speed_ms": sp,
            "wind_dir_deg": di,
            "wind_u": round(u, 4) if u is not None else None,
            "wind_v": round(v, 4) if v is not None else None,
            "surface_pressure_hpa": _get(pres, i),
            "temperature_2m_c": _get(temp, i),
            "weather_code": _get(wcode, i),
            "precipitation_prob": _get(prob, i),
            "precipitation_mm": _get(precip, i),
            "wind_gusts_ms": _get(gusts, i),
            "latitude": payload.get("latitude", LATITUDE),
            "longitude": payload.get("longitude", LONGITUDE),
            "wind_speed_925_ms": _get(sp925, i),
            "wind_dir_925_deg": _get(dir925, i),
            "wind_speed_850_ms": _get(sp850, i),
            "wind_dir_850_deg": _get(dir850, i),
            "temp_925_c": _get(t925, i),
            "temp_850_c": _get(t850, i),
            "gph_925_m": _get(g925, i),
            "gph_850_m": _get(g850, i),
            "rh_925_pct": _get(rh925, i),
            "rh_850_pct": _get(rh850, i),
            "shortwave_wm2": _get(swr, i),
            "cloud_cover_pct": _get(cc, i),
        })
    return rows


def _request_payload(model: str, session: requests.Session,
                     params: dict) -> tuple[dict | None, bool]:
    """1回だけ API を叩く。(payload, リトライする価値があるか) を返す。

    payload が None なら失敗。時間を置けば直る類い(接続断・429・5xx・空body)は
    retryable=True、パラメータ側の誤り(モデル識別子の変更など 4xx)は False。
    """
    try:
        resp = session.get(API_URL, params=params, timeout=HTTP_TIMEOUT)
    except requests.RequestException as e:
        print(f"  [{model}] リクエスト失敗: {e}", file=sys.stderr)
        return None, True

    if resp.status_code != 200:
        print(f"  [{model}] HTTP {resp.status_code}: {resp.text[:160]}",
              file=sys.stderr)
        return None, resp.status_code == 429 or resp.status_code >= 500

    try:
        payload = resp.json()
    except ValueError:
        # 200 でも body が空や非JSONで返ることがある。障害中の Open-Meteo で実際に
        # 起き、ここで例外が漏れて取得ジョブごと停止した(2026-09-06)。
        print(f"  [{model}] 応答がJSONでない: {resp.text[:160]!r}", file=sys.stderr)
        return None, True

    if payload.get("error"):
        print(f"  [{model}] API エラー: {payload.get('reason')}", file=sys.stderr)
        return None, False
    return payload, False


def fetch_model(model: str, fetched_at: datetime,
                session: requests.Session) -> list[dict]:
    """1モデル分を取得してパース。失敗時は空リストを返す(全体は止めない)。"""
    params = {
        "latitude": LATITUDE,
        "longitude": LONGITUDE,
        "hourly": ",".join(HOURLY_VARS),
        "models": model,
        "forecast_days": FORECAST_DAYS,
        "past_days": PAST_DAYS,
        "wind_speed_unit": WIND_SPEED_UNIT,
        "timezone": "UTC",
    }
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        payload, retryable = _request_payload(model, session, params)
        if payload is not None:
            return parse_payload(model, fetched_at, payload)
        if not retryable or attempt == FETCH_ATTEMPTS:
            return []
        wait = RETRY_WAIT_SEC * attempt
        print(f"  [{model}] {wait}秒後に再試行 "
              f"({attempt}/{FETCH_ATTEMPTS - 1})", file=sys.stderr)
        time.sleep(wait)
    return []


# ============================================================
# デモ用合成応答(ネット不要・パイプライン検証用)
# ============================================================

def demo_payload(model: str, fetched_at: datetime) -> dict:
    """FORECAST_DAYS 日ぶんのそれらしい海陸風サイクルを合成する。"""
    # 当日 00:00 UTC から開始(Open-Meteo は time が 0:00 始まり)
    start = fetched_at.replace(hour=0, minute=0, second=0, microsecond=0)
    times, speed, wdir, pres, temp = [], [], [], [], []
    # モデルごとに少しバイアスを付けて差を演出
    bias = {"jma_msm": 0.0, "jma_gsm": 0.8, "ecmwf_ifs025": -0.5,
            "gfs_seamless": 0.4}.get(model, 0.2)
    for h in range(FORECAST_DAYS * 24):
        ts = start + timedelta(hours=h)
        hod = ts.hour
        # 日中(JST)に強まる海風(南寄り)、夜は弱い陸風(北寄り)の簡易モデル
        # JST 13時ごろ(=04 UTC)にピークが来るよう位相を設定
        sea = max(0.0, math.sin((hod + 2) / 24 * 2 * math.pi))
        sp = round(2.5 + 6.0 * sea + bias, 2)
        di = 200.0 if sea > 0.2 else 20.0          # 日中=南南西, 夜=北北東
        times.append(ts.strftime("%Y-%m-%dT%H:%M"))
        speed.append(sp)
        wdir.append(di)
        pres.append(round(1013.0 - 2 * sea, 1))
        temp.append(round(18.0 + 6 * sea, 1))
    return {
        "latitude": LATITUDE, "longitude": LONGITUDE,
        "hourly": {
            "time": times, "wind_speed_10m": speed,
            "wind_direction_10m": wdir, "surface_pressure": pres,
            "temperature_2m": temp,
        },
    }


# ============================================================
# メイン
# ============================================================

def collect(db_path: str, demo: bool = False) -> int:
    """取得して保存し、データが取れたモデル数を返す。"""
    fetched_at = datetime.now(timezone.utc).replace(microsecond=0)
    conn = init_db(db_path)
    session = requests.Session()
    session.headers.update({"User-Agent": "ushibuse-wind-collector/0.1"})

    print(f"=== 取得開始 {fetched_at.isoformat()} "
          f"({'DEMO' if demo else 'LIVE'}) ===")
    total_new = 0
    ok_models = 0
    for model in MODELS:
        if demo:
            rows = parse_payload(model, fetched_at, demo_payload(model, fetched_at))
        else:
            rows = fetch_model(model, fetched_at, session)
        if not rows:
            print(f"  [{model}] データなし(スキップ)")
            continue
        new = insert_rows(conn, rows)
        total_new += new
        ok_models += 1
        leads = [r["lead_hours"] for r in rows]
        print(f"  [{model}] {len(rows)}点取得 / {new}件新規 "
              f"(lead {min(leads):.0f}〜{max(leads):.0f}h)")

    print(f"=== 完了: 新規 {total_new} 件 / "
          f"{ok_models}/{len(MODELS)} モデル成功 -> {db_path} ===")
    _print_targets(conn, fetched_at)
    conn.close()
    return ok_models


def _print_targets(conn: sqlite3.Connection, fetched_at: datetime) -> None:
    """12h / 24h 近傍の予測を確認表示する(各モデルで lead に最も近い行)。"""
    print("\n--- 直近取得分の 12h / 24h 予測(各モデル lead 最近傍)---")
    for target in (12, 24):
        print(f"[+{target}h]")
        q = """
        SELECT model, valid_time, lead_hours, wind_speed_ms, wind_dir_deg
        FROM forecasts
        WHERE fetched_at = ?
        GROUP BY model
        HAVING MIN(ABS(lead_hours - ?))
        ORDER BY model
        """
        for row in conn.execute(q, (fetched_at.isoformat(), target)):
            model, vt, lead, sp, di = row
            sp_kn = sp * 1.94384 if sp is not None else None
            kn = f"{sp_kn:4.1f}kt" if sp_kn is not None else "  -  "
            print(f"   {model:14s} {vt}  lead={lead:5.1f}h  "
                  f"{sp:4.1f}m/s({kn})  {di:5.0f}°")


def _warn_no_data() -> None:
    """全モデル失敗を Actions のログとサマリに残す(ジョブは落とさない)。

    ここで exit 1 にすると後続のダッシュボード生成ごと止まり、既存 wind.db から
    作れるはずのページまで更新されなくなる。継続しつつ気付ける形にする
    (continue-on-error と同じで、黙って success にしないのが肝)。
    """
    msg = ("全モデルの取得に失敗した。予測は前回取得分のまま "
           "(Open-Meteo 側の障害が疑われる)。")
    print(f"::warning title=予測データを取得できず::{msg}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(f"### ⚠ 予測データを取得できず\n{msg}\n")


def main() -> None:
    ap = argparse.ArgumentParser(description="牛臥海岸 風予測 フェーズ1 取得")
    ap.add_argument("--db", default=DB_PATH, help="SQLite ファイルパス")
    ap.add_argument("--demo", action="store_true",
                    help="ネット不要の合成データで動作確認する")
    args = ap.parse_args()
    if collect(args.db, demo=args.demo) == 0:
        _warn_no_data()


if __name__ == "__main__":
    main()
