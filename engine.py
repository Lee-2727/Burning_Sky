from burning_sky.place_excel_paths import find_place_workbook
# -*- coding: utf-8 -*-
"""
火烧云预报工具 v1.4.67（本地200公里烧云规模评估）
Python 3.11 / Tkinter，无第三方依赖。

重要说明：
1. 本程序是可运行的初版分析工具，不是经过实况校准的业务预报系统。
2. 太阳位置采用 NOAA 常用近似算法。
3. 火烧云三角使用 D_max=2*sqrt(2*R*h_eff) 估算理论最远云边界；新增 Excel 实况模拟的太阳斜向光路—云层高度带相交分析，识别连续高云量屏障并对评分施加独立惩罚。
   该分析是基于区间云量/高度带的二维近似，不是三维云体、云光学厚度或辐射传输模拟。
4. 自动获取 CAMS Global 的 550 nm AOD 预报，并允许用户手动覆盖。
5. 按教程的指数垂直廓线与临界消光系数，计算多个衰减高度 L 情景下的气溶胶等效地面高度。
6. 优先从 Open-Meteo 气压层云量/相对湿度/位势高度剖面估算沿日落方向采样点的最低可能云底；失败时回退到手动值。
7. 将局地 AOD 与云底估算结合，逐点计算有效云底、理论最远云边界，并检查采样点的中高云是否落入理论照明范围。
8. 云底剖面属于数值模式推算，不是实测；气溶胶垂直分布仍按教程公式做 L 情景，评分未经过实况校准。
"""

import copy
import math
import colorsys
from burning_sky.cloud_overrides import parse_overrides, apply_overrides, apply_overrides_to_profiles
import json
import urllib.parse
import urllib.request
import urllib.error
from burning_sky.api_rate_limit import limited_urlopen
import time
import os
import re
import csv
import hashlib
import threading
import zipfile
import sys


# Tkinter is optional at import time so the same runtime can serve desktop and web.
# A GUI can only work when a display is really reachable. GitHub Actions runners and
# containers have no X server: the first Tk() attempt fails with TclError, which also
# leaves tkinter's internal default-root switch disabled, so every later dialog raises
# "No master specified and tkinter is configured to not support default root".
# Detect that before importing tkinter and use the headless stubs instead. The web
# client additionally forces BURNING_SKY_HEADLESS=1, so Streamlit never opens dialogs.
def gui_is_available():
    """True only when a real Tk window could be created in this process."""
    if os.environ.get("BURNING_SKY_HEADLESS", "").strip().lower() in ("1", "true", "yes", "on"):
        return False
    if sys.platform.startswith("linux"):
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return True


try:
    if not gui_is_available():
        raise ModuleNotFoundError("headless environment: Tk GUI disabled")
    import tkinter as tk
    from tkinter import ttk, messagebox, filedialog
    GUI_AVAILABLE = True
except (ImportError, ModuleNotFoundError):
    from types import SimpleNamespace
    GUI_AVAILABLE = False

    def _null_call(*args, **kwargs):
        return None

    class _NullWidget:
        """无界面运行时替代任意 Tk 控件：所有方法调用都安全地返回 None。"""
        def __init__(self, *args, **kwargs):
            pass

        def __getattr__(self, name):
            return _null_call

        def __setitem__(self, key, value):
            pass

        def __getitem__(self, key):
            return ""

    class _HeadlessTk:
        """无主窗口时仍需存在的 Tk 兼容入口（after/mainloop 等）。"""
        def after(self, *args, **kwargs):
            return None

        def after_idle(self, *args, **kwargs):
            return None

        def after_cancel(self, *args, **kwargs):
            return None

        def mainloop(self, *args, **kwargs):
            return None

        def destroy(self, *args, **kwargs):
            return None

        def withdraw(self, *args, **kwargs):
            return None

        def update_idletasks(self, *args, **kwargs):
            return None

        def winfo_exists(self, *args, **kwargs):
            return 0

    class _HeadlessNamespace(SimpleNamespace):
        """任意属性都返回一个空控件替身，旧界面代码保持可导入、可调用。"""
        def __getattr__(self, name):
            value = type(name, (_NullWidget,), {})
            setattr(self, name, value)
            return value

    class _HeadlessMessageBox:
        last_error = None
        last_info = None

        @classmethod
        def showerror(cls, title, message, **kwargs):
            cls.last_error = (str(title), str(message))
            return None

        @classmethod
        def showwarning(cls, title, message, **kwargs):
            cls.last_info = (str(title), str(message))
            return None

        @classmethod
        def showinfo(cls, title, message, **kwargs):
            cls.last_info = (str(title), str(message))
            return None

        @classmethod
        def askyesno(cls, *args, **kwargs):
            return False

        @classmethod
        def askokcancel(cls, *args, **kwargs):
            return False

    tk = _HeadlessNamespace(Tk=_HeadlessTk, TclError=Exception)
    ttk = _HeadlessNamespace()
    messagebox = _HeadlessMessageBox
    filedialog = _HeadlessNamespace()

if not hasattr(messagebox, "last_error"):
    messagebox.last_error = None
if not hasattr(messagebox, "last_info"):
    messagebox.last_info = None
if not getattr(messagebox, "_firecloud_tracking_wrapped", False):
    _original_showerror = getattr(messagebox, "showerror", None)
    _original_showinfo = getattr(messagebox, "showinfo", None)
    def _tracked_showerror(title, message, **kwargs):
        messagebox.last_error = (str(title), str(message))
        # 计算流程不能被弹窗异常中断：无显示环境、后台任务或云端部署都可能失败。
        try:
            return _original_showerror(title, message, **kwargs) if _original_showerror else None
        except Exception:
            return None
    def _tracked_showinfo(title, message, **kwargs):
        messagebox.last_info = (str(title), str(message))
        try:
            return _original_showinfo(title, message, **kwargs) if _original_showinfo else None
        except Exception:
            return None
    messagebox.showerror = _tracked_showerror
    messagebox.showinfo = _tracked_showinfo
    messagebox._firecloud_tracking_wrapped = True
from datetime import datetime, date, timedelta, timezone
from xml.sax.saxutils import escape as xml_escape

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:
    Image = ImageDraw = ImageFont = None


# Pure calculation core shared by the desktop and web clients.
from burning_sky.algorithm import *
from burning_sky.algorithm import _cloud_height_color

APP_TITLE = "火烧云预报工具 v1.4.67（本地200公里烧云规模评估）"

# Open-Meteo 单模式目录。前两项保持 ECMWF / GFS 的既有顺序与默认值。
# JMA MSM 已实测不可用，暂时注释停用；保留配置说明便于后续恢复。
WEATHER_MODEL_CATALOG = [
    {"label": "ECMWF IFS 0.25°", "id": "ecmwf_ifs025", "forecast_days": 16,
     "pressure_levels": [1000, 925, 850, 700, 600, 500, 400, 300, 250, 200, 150, 100, 50]},
    {"label": "GFS Global", "id": "ncep_gfs_global", "forecast_days": 16,
     "pressure_levels": [1000, 975, 950, 925, 900, 850, 800, 750, 700, 650, 600, 550, 500, 450, 400, 350, 300, 250, 200]},
    {"label": "ICON Global", "id": "icon_global", "forecast_days": 8,
     "pressure_levels": [1000, 950, 925, 900, 850, 800, 700, 600, 500, 400, 300, 250, 200, 150, 100, 70, 50]},
    # {"label": "JMA MSM", "id": "jma_msm", "forecast_days": 4,
    #  "pressure_levels": [1000, 975, 950, 925, 900, 850, 800, 700, 600, 500, 400, 300, 250, 200, 150, 100]},
    {"label": "CMA GRAPES Global", "id": "cma_grapes_global", "forecast_days": 10,
     "pressure_levels": [1000, 975, 950, 925, 900, 850, 800, 750, 700, 650, 600, 550, 500, 450, 400, 350, 300, 275, 250, 225, 200, 175, 150, 125, 100, 70, 50, 30]},
    {"label": "ECMWF (AI)", "id": "ecmwf_aifs025_single", "forecast_days": 15,
     "pressure_levels": [1000, 925, 850, 700, 600, 500, 400, 300, 250, 200, 150, 100, 50]},
]
WEATHER_MODEL_BY_LABEL = {item["label"]: item for item in WEATHER_MODEL_CATALOG}
WEATHER_MODEL_BY_ID = {item["id"]: item for item in WEATHER_MODEL_CATALOG}
# 兼容旧版案例/配置中保存的 AIFS 标签。
WEATHER_MODEL_BY_LABEL["ECMWF AIFS 0.25° Single"] = WEATHER_MODEL_BY_ID["ecmwf_aifs025_single"]
WEATHER_MODEL_LABELS = [item["label"] for item in WEATHER_MODEL_CATALOG]

def _weather_model_config(model_id):
    return WEATHER_MODEL_BY_ID.get(model_id, WEATHER_MODEL_BY_ID["ecmwf_ifs025"])

def _weather_model_id_from_label(label):
    return WEATHER_MODEL_BY_LABEL.get(str(label), WEATHER_MODEL_BY_ID["ecmwf_ifs025"])["id"]

# 全国天气数据内存缓存：避免用户反复绘图时重复请求相同模型和坐标。
_NATIONAL_WEATHER_CACHE = {}
_NATIONAL_CACHE_TTL_SECONDS = 3600
# 全进程共享请求锁：避免全国地图和本地/单次预报同时向 Open-Meteo 发请求。
_HTTP_REQUEST_LOCK = threading.Lock()
_HTTP_JSON_CACHE = {}
_HTTP_JSON_CACHE_TTL = 900


# 磁盘缓存放在脚本同目录的 fire_cloud_cache 文件夹；关闭程序后仍保留。
_CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fire_cloud_cache")
_MODEL_META_CACHE = {}
_MODEL_META_CACHE_TTL = 300


def _metadata_candidates(model_id):
    candidates = [model_id]
    if model_id == "ncep_gfs_global":
        candidates.extend(["gfs_seamless", "ncep_gfs025", "ncep_gfs_global"])
    elif model_id == "ecmwf_ifs025":
        candidates.extend(["ecmwf_ifs", "ecmwf_ifs025_seamless", "ecmwf_ifs025"])
    elif model_id == "ecmwf_aifs025_single":
        candidates.extend(["ecmwf_aifs025_single", "ecmwf_aifs"])
    elif model_id == "icon_global":
        candidates.extend(["icon_global", "icon"])
    elif model_id == "jma_msm":
        candidates.extend(["jma_msm", "jma"])
    elif model_id == "cma_grapes_global":
        candidates.extend(["cma_grapes_global", "cma"])
    return list(dict.fromkeys(candidates))


def _get_model_metadata_signature(model_id):
    """读取官方模型元数据。Open-Meteo 文档说明 metadata API 不计入日/月请求限额。"""
    now = time.time()
    cached = _MODEL_META_CACHE.get(model_id)
    if cached and now - cached[0] < _MODEL_META_CACHE_TTL:
        return cached[1]
    last_error = None
    deadline = time.time() + 8.0
    for candidate_id in _metadata_candidates(model_id):
        for host in ("https://api.open-meteo.com", "https://customer-api.open-meteo.com"):
            if time.time() >= deadline:
                break
            url = f"{host}/data/{candidate_id}/static/meta.json"
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "FireCloudForecast/1.4.0"})
                with limited_urlopen(req, timeout=min(3.0, max(0.5, deadline-time.time()))) as response:
                    data = json.loads(response.read().decode("utf-8"))
                if isinstance(data, dict) and any(k in data for k in (
                    "last_run_initialisation_time", "last_run_availability_time", "last_run_modification_time"
                )):
                    signature = {
                        "initialisation": data.get("last_run_initialisation_time"),
                        "availability": data.get("last_run_availability_time"),
                        "modification": data.get("last_run_modification_time"),
                    }
                    _MODEL_META_CACHE[model_id] = (time.time(), signature)
                    return signature
            except Exception as exc:
                last_error = exc
    _MODEL_META_CACHE[model_id] = (time.time(), None)
    return None


def _disk_cache_path(url):
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
    return os.path.join(_CACHE_DIR, digest + ".json")


def _read_disk_cache(url):
    path = _disk_cache_path(url)
    try:
        with open(path, "r", encoding="utf-8") as f:
            entry = json.load(f)
        if isinstance(entry, dict) and "payload" in entry:
            return entry
    except (OSError, ValueError, TypeError):
        pass
    return None


def _write_disk_cache(url, payload, signature):
    try:
        os.makedirs(_CACHE_DIR, exist_ok=True)
        path = _disk_cache_path(url)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"saved_at": time.time(), "meta_signature": signature, "payload": payload}, f,
                      ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
    except (OSError, TypeError, ValueError):
        # 缓存写入失败不应阻断天气查询。
        pass


def _request_json_impl(req, timeout=20, retries=3, cache_key=None, cache_ttl=None):
    """带内存/磁盘缓存的 HTTP 请求；对明确指定的 Open-Meteo 模型按最新数据上线时间判缓存。"""
    now = time.time()
    url = getattr(req, "full_url", "")
    is_forecast = "api.open-meteo.com/v1/forecast?" in url
    query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query) if url else {}
    model_values = query.get("models", [])
    model_id = model_values[0] if model_values else None
    signature = _get_model_metadata_signature(model_id) if is_forecast and model_id else None
    disk_entry = _read_disk_cache(url) if is_forecast else None

    # 若元数据确认模型运行批次没变，直接使用磁盘缓存；不再请求庞大的逐小时天气数据。
    if disk_entry is not None:
        age = now - float(disk_entry.get("saved_at", 0))
        old_sig = disk_entry.get("meta_signature")
        if signature is not None and old_sig == signature:
            if cache_key:
                _HTTP_JSON_CACHE[cache_key] = (now, disk_entry["payload"])
            return disk_entry["payload"]
        # 元数据暂时不可访问时，优先用最多 3 小时的缓存兜底，避免网络故障时反复请求。
        if signature is None and age < 3 * 3600:
            if cache_key:
                _HTTP_JSON_CACHE[cache_key] = (now, disk_entry["payload"])
            return disk_entry["payload"]
        # 未显式指定模型（Best Match）时无法把缓存绑定到单一模式运行批次，采用 1 小时 TTL。
        if not model_id and age < 3600:
            if cache_key:
                _HTTP_JSON_CACHE[cache_key] = (now, disk_entry["payload"])
            return disk_entry["payload"]

    # 对普通接口/空气质量接口仍采用短期内存缓存；明确模型的 forecast 不让短 TTL 覆盖元数据判断。
    if cache_key and not (is_forecast and model_id):
        cached = _HTTP_JSON_CACHE.get(cache_key)
        if cached and now - cached[0] < (cache_ttl or _HTTP_JSON_CACHE_TTL):
            return cached[1]

    acquired = _HTTP_REQUEST_LOCK.acquire(timeout=8)
    if not acquired:
        raise RuntimeError("天气请求正在被另一个任务占用。请等待当前任务结束后再查询。")
    try:
        if cache_key and not (is_forecast and model_id):
            cached = _HTTP_JSON_CACHE.get(cache_key)
            if cached and time.time() - cached[0] < (cache_ttl or _HTTP_JSON_CACHE_TTL):
                return cached[1]
        last_error = None
        for attempt in range(max(0, retries) + 1):
            try:
                with limited_urlopen(req, timeout=timeout) as response:
                    data = json.loads(response.read().decode("utf-8"))
                if cache_key:
                    _HTTP_JSON_CACHE[cache_key] = (time.time(), data)
                if is_forecast:
                    _write_disk_cache(url, data, signature)
                return data
            except urllib.error.HTTPError as exc:
                if exc.code == 429:
                    try:
                        body = exc.read(1200).decode("utf-8", errors="replace")
                    except Exception:
                        body = ""
                    reason = ""
                    try:
                        obj = json.loads(body) if body else {}
                        reason = obj.get("reason", "") if isinstance(obj, dict) else ""
                    except Exception:
                        pass
                    extra = (f"\n接口说明：{reason}" if reason else (f"\n接口返回：{body[:300]}" if body else ""))
                    raise RuntimeError("Open-Meteo 返回 HTTP 429，当前请求被限流。程序已停止重试，避免继续排队。请根据页面显示的冷却剩余时间再试；429可能涉及分钟额度或数据量额度。" + extra) from exc
                # 5xx 多为服务端临时不可用；少量退避重试，不对 429 重试，避免加重限流。
                if exc.code in (500, 502, 503, 504) and attempt < max(0, retries):
                    retry_after = exc.headers.get("Retry-After") if exc.headers else None
                    try:
                        wait_s = min(15.0, max(1.0, float(retry_after))) if retry_after else min(8.0, 2.0 ** (attempt + 1))
                    except (TypeError, ValueError):
                        wait_s = min(8.0, 2.0 ** (attempt + 1))
                    time.sleep(wait_s)
                    continue
                if (exc.code in (500, 502, 503, 504) and disk_entry is not None
                        and ("start_hour" not in query or old_sig == signature)):
                    return disk_entry["payload"]
                try:
                    body = exc.read(800).decode("utf-8", errors="replace")
                except Exception:
                    body = ""
                detail = f"\n接口返回：{body[:300]}" if body else ""
                if exc.code in (500, 502, 503, 504):
                    raise RuntimeError(f"Open-Meteo 服务暂时不可用（HTTP {exc.code}）。已进行有限重试；请稍后再试。{detail}") from exc
                raise RuntimeError(f"Open-Meteo 请求失败（HTTP {exc.code}）。{detail}") from exc
            except (TimeoutError, urllib.error.URLError, OSError) as exc:
                last_error = exc
                if attempt >= max(0, retries):
                    # 网络失败且存在缓存时返回旧数据；避免因为暂时的 SSL/代理故障丢失可用结果。
                    if disk_entry is not None and ("start_hour" not in query or old_sig == signature):
                        return disk_entry["payload"]
                    raise RuntimeError(f"天气接口连接失败或超时（单次最多等待 {timeout} 秒）：{exc}") from exc
                time.sleep(2)
        raise RuntimeError(f"天气接口请求失败：{last_error}")
    finally:
        _HTTP_REQUEST_LOCK.release()


# 案例请求缓存：按完整 URL 精确匹配，保证日期/坐标/模式不匹配时不会误用数据。
_CASE_REQUEST_CONTEXT = None
_CASE_REQUEST_CONTEXT_LOCK = threading.RLock()

def request_json(req, timeout=20, retries=3, cache_key=None, cache_ttl=None):
    url = getattr(req, "full_url", "")
    with _CASE_REQUEST_CONTEXT_LOCK:
        context = _CASE_REQUEST_CONTEXT
        if context and context.get("mode") == "replay":
            cache = context.get("cache", {})
            if url not in cache:
                from urllib.parse import urlsplit, parse_qsl
                def _signature(u):
                    v = urlsplit(u)
                    return (v.netloc.lower(), v.path, tuple(sorted(parse_qsl(v.query, keep_blank_values=True))))
                # Parameter ordering and percent-encoding may differ across releases.
                matches = [v for k, v in cache.items() if _signature(k) == _signature(url)]
                if len(matches) == 1:
                    return matches[0]
                raise RuntimeError("案例原始请求缓存不完整或与当前算法的采样请求不同，无法离线重新计算。\n"
                                   f"缺失请求：{url[:500]}\n已有请求数：{len(cache)}。"
                                   "可直接查看已保存的分析结果；如需按新版算法重新计算，必须重新联网获取缺失的采样数据。")
            return cache[url]
    # Reuse previously captured exact URL payloads, including sunshine-path samples.
    if context and context.get('mode')=='capture' and url in context.get('cache',{}):
        observer=context.get('progress_observer')
        if observer:
            observer('cache_hit', {'url':url})
        return context['cache'][url]
    observer=context.get('progress_observer') if context else None
    if observer:
        observer('request_start', {'url':url})
    try:
        payload = _request_json_impl(req, timeout=timeout, retries=retries, cache_key=cache_key, cache_ttl=cache_ttl)
    except Exception as exc:
        if observer:
            observer('request_failed', {'url':url, 'error':str(exc)[:300]})
        raise
    with _CASE_REQUEST_CONTEXT_LOCK:
        context = _CASE_REQUEST_CONTEXT
        if context and context.get("mode") == "capture":
            context.setdefault("cache", {})[url] = payload
    if observer:
        observer('request_completed', {'url':url})
    return payload


















































def burn_scale_class(value):
    """Shared scale labels: no burn takes precedence over ordinary labels only."""
    if value is None or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        return "暂不可判定"
    value = max(0.0, min(100.0, float(value)))
    if value <= 0: return "不烧"
    if value < 10: return "微烧"
    if value < 30: return "小烧"
    if value < 60: return "中烧"
    return "大烧"


def calculate_burn_scale(mid_cloud, high_cloud, tintable_ratio):
    """Empirical visible-cloud scale, capped at 100%."""
    values = (mid_cloud, high_cloud, tintable_ratio)
    if not all(isinstance(v, (int, float)) and math.isfinite(float(v)) for v in values):
        return None, "暂不可判定"
    cover = max(0.0, min(100.0, float(mid_cloud) + float(high_cloud)))
    ratio = max(0.0, min(100.0, float(tintable_ratio)))
    value = round(cover * ratio / 100.0, 2)
    return value, burn_scale_class(value)


def _confirmed_low_mid_high_zero(range_width, complete_data_width, cover_pct):
    """Only call a cloud resource zero when its full distance range was sampled.

    A zero denominator or incomplete layer data is missing information, not a
    measured cloud cover of zero.
    """
    try:
        width = float(range_width)
        complete = float(complete_data_width)
        cover = float(cover_pct)
    except (TypeError, ValueError):
        return False
    return (math.isfinite(width) and math.isfinite(complete) and math.isfinite(cover)
            and width > 0.0 and complete >= width - 1e-6 and cover < 5.0)


def visible_cloud_coverage(samples, earth_r=6371.0088):
    """Distance-cell weighted cloud resource within each layer's geometric horizon.

    This is a one-dimensional sunset/sunrise-direction proxy, NOT a 2D sky map.
    Layer tops are provisional 6/12 km, low top 2 km. No extra API requests.
    """
    ordered = sorted((x for x in (samples or []) if isinstance(x, dict) and
                      isinstance(x.get('distance_km'), (int, float))),
                     key=lambda x: float(x['distance_km']))
    total = {'mid': 0.0, 'high': 0.0, 'low': 0.0}
    widths = {'mid': 0.0, 'high': 0.0, 'low': 0.0}
    horizons = {'low': math.sqrt((earth_r+2)**2-earth_r**2),
                'mid': math.sqrt((earth_r+6)**2-earth_r**2),
                'high': math.sqrt((earth_r+12)**2-earth_r**2)}
    for i, sm in enumerate(ordered):
        d = float(sm['distance_km'])
        prev_d = float(ordered[i-1]['distance_km']) if i else d
        next_d = float(ordered[i+1]['distance_km']) if i+1<len(ordered) else d
        left = max(0.0, (prev_d+d)/2) if i else 0.0
        right = (d+next_d)/2 if i+1<len(ordered) else d+max(5.0,(d-prev_d)/2 if i else 12.5)
        for layer in total:
            span = max(0.0, min(right, horizons[layer])-left)
            v = sm.get('cloud_cover_'+layer)
            if span > 0 and isinstance(v,(int,float)) and math.isfinite(float(v)):
                total[layer] += span*max(0.0,min(100.0,float(v)))
                widths[layer] += span
    avg = {k: (total[k]/widths[k] if widths[k] else 0.0) for k in total}
    # Mid/high additive proxy, clipped at 100. Never infer unknown 2D overlap.
    cover = min(100.0, avg['mid']+avg['high'])
    return {'mid': avg['mid'], 'high': avg['high'], 'low': avg['low'],
            'mid_high': cover, 'horizon_km': horizons}


class FireCloudApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("1080x900")
        self.minsize(760, 560)
        self.configure(bg="#eef2f5")
        self._setup_style()
        self.vars = {}
        self.last_fetch_time = None
        self.aod_manual_override = False
        self._setting_aod_programmatically = False
        self.web_aod_value = None
        self.web_aod_valid_time = None
        self.aod_path_values = []
        self.cloud_path_samples = []
        self.cloud_path_result = None
        self.last_report = ""
        self.direction_results = {}
        self.satellite_correction_overrides = {"morning": [], "evening": []}
        self.satellite_correction_metadata = {}
        self.fetch_in_progress = False
        self.loaded_case_path = None
        self.case_cache_var = tk.BooleanVar(value=False)
        self.case_request_cache = {}
        self.loaded_case_state = None
        self.case_root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "案例数据")
        self._build_ui()

    def _scroll_main_with_wheel(self, event):
        """鼠标位于主窗口内容区时滚动主窗口；不抢占弹出的独立窗口滚动。"""
        widget = self.winfo_containing(event.x_root, event.y_root)
        node = widget
        belongs = False
        while node is not None:
            if node == self.main_scroll_canvas:
                belongs = True
                break
            node = getattr(node, "master", None)
        if not belongs:
            return
        if getattr(event, "num", None) == 4:
            units = -3
        elif getattr(event, "num", None) == 5:
            units = 3
        else:
            delta = getattr(event, "delta", 0)
            units = -int(delta / 120) * 3 if delta else 0
        if units:
            self.main_scroll_canvas.yview_scroll(units, "units")
        return "break"

    def _setup_style(self):
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TFrame", background="#eef2f5")
        style.configure("Card.TFrame", background="#ffffff")
        style.configure("TLabel", background="#eef2f5", foreground="#243447", font=("Microsoft YaHei UI", 10))
        style.configure("Card.TLabel", background="#ffffff", foreground="#243447", font=("Microsoft YaHei UI", 10))
        style.configure("Title.TLabel", background="#eef2f5", foreground="#172b4d", font=("Microsoft YaHei UI", 18, "bold"))
        style.configure("Sub.TLabel", background="#eef2f5", foreground="#5e6c84", font=("Microsoft YaHei UI", 9))
        style.configure("Section.TLabel", background="#ffffff", foreground="#172b4d", font=("Microsoft YaHei UI", 11, "bold"))
        style.configure("TButton", font=("Microsoft YaHei UI", 10), padding=(12, 7))
        style.configure("Accent.TButton", font=("Microsoft YaHei UI", 10, "bold"), padding=(14, 8))
        style.configure("TEntry", padding=5)
        style.configure("TCombobox", padding=5)

    def _add_var(self, key, value):
        self.vars[key] = tk.StringVar(value=str(value))

    def _build_ui(self):
        shell = ttk.Frame(self)
        shell.pack(fill="both", expand=True)
        self.main_scroll_canvas = tk.Canvas(shell, highlightthickness=0, bg="#eef2f5")
        main_scrollbar = ttk.Scrollbar(shell, orient="vertical", command=self.main_scroll_canvas.yview)
        self.main_scroll_canvas.configure(yscrollcommand=main_scrollbar.set)
        main_scrollbar.pack(side="right", fill="y")
        self.main_scroll_canvas.pack(side="left", fill="both", expand=True)
        outer = ttk.Frame(self.main_scroll_canvas, padding=16)
        self._main_outer_window = self.main_scroll_canvas.create_window((0, 0), window=outer, anchor="nw")
        outer.bind("<Configure>", lambda _e: self.main_scroll_canvas.configure(scrollregion=self.main_scroll_canvas.bbox("all")))
        self.main_scroll_canvas.bind("<Configure>", lambda e: self.main_scroll_canvas.itemconfigure(self._main_outer_window, width=e.width))
        self.bind_all("<MouseWheel>", self._scroll_main_with_wheel, add="+")
        self.bind_all("<Button-4>", self._scroll_main_with_wheel, add="+")
        self.bind_all("<Button-5>", self._scroll_main_with_wheel, add="+")

        header = ttk.Frame(outer)
        header.pack(fill="x", pady=(0, 12))
        ttk.Label(header, text="火烧云预报工具", style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            header,
            text="v1.4.63 · 地名联想/近场低云过滤修正；案例保存/加载",
            style="Sub.TLabel"
        ).pack(anchor="w", pady=(4, 0))
        # 全国地图快捷入口放在窗口顶部，避免左侧设置项较多时被挤到可视区域之外。
        ttk.Button(
            header, text="一键预报本地未来两日（8项）",
            style="Accent.TButton", command=self.open_local_2day_forecast
        ).pack(side="right", padx=(8, 0), pady=2)
        ttk.Button(
            header, text="一键绘制全国双模式地图",
            command=self.open_national_map
        ).pack(side="right", padx=(8, 0), pady=2)

        main = ttk.Frame(outer)
        main.pack(fill="both", expand=True)

        left = ttk.Frame(main, style="Card.TFrame", padding=14)
        left.pack(side="left", fill="y", padx=(0, 12))
        left.configure(width=340)
        # 让左侧设置面板按内容自然增长高度；超出屏幕的部分由主窗口滚动条访问。

        right = ttk.Frame(main, style="Card.TFrame", padding=14)
        right.pack(side="left", fill="both", expand=True)

        ttk.Label(left, text="案例库 / 实况验证", style="Section.TLabel").pack(anchor="w", pady=(0, 6))
        case_buttons = ttk.Frame(left, style="Card.TFrame")
        case_buttons.pack(fill="x", pady=(0, 10))
        ttk.Button(case_buttons, text="加载案例", command=self.load_case).pack(side="left", fill="x", expand=True, padx=(0, 3))
        ttk.Button(case_buttons, text="保存案例", command=self.save_case).pack(side="left", fill="x", expand=True, padx=3)
        ttk.Button(case_buttons, text="记录现场实况", command=self.record_field_observation).pack(side="left", fill="x", expand=True, padx=(3, 0))
        ttk.Button(left, text="导出案例 ZIP（供网页加载）", command=self.export_case_zip).pack(fill="x", pady=(0, 8))
        ttk.Button(left, text="360°独立受光实验（未绑定单次结果）",
                   command=self.open_experimental_compass360).pack(fill="x", pady=(0, 8))
        ttk.Checkbutton(left, text="从案例缓存读取（不请求天气 API）", variable=self.case_cache_var).pack(anchor="w", pady=(0, 8))
        ttk.Button(left, text="实况模拟（读取 Excel）", style="Accent.TButton", command=self.run_live_simulation).pack(fill="x", pady=(0, 10))
        ttk.Label(left, text="云图人工修正（每行：起点,终点,低云,中云,高云；空云量保留原值）", style="Sub.TLabel", wraplength=320).pack(anchor="w")
        self.cloud_override_text=tk.Text(left,height=4,width=34)
        self.cloud_override_text.pack(fill="x",pady=(3,4))
        ttk.Button(left,text="重新计算云图（不联网）",command=self.recalculate_cloud_overrides).pack(fill="x",pady=(0,4))
        ttk.Button(left,text="清除卫星修正（恢复原始草稿）",command=self.clear_satellite_corrections).pack(fill="x",pady=(0,8))
        ttk.Label(left, text="预报设置", style="Section.TLabel").pack(anchor="w", pady=(0, 10))
        form = ttk.Frame(left, style="Card.TFrame")
        form.pack(fill="x")

        visible_defaults = [
            ("地点名称", "合肥", "place"),
            ("预报日期 YYYY-MM-DD", date.today().isoformat(), "date"),
            ("纬度（°）", "31.8047", "lat"),
            ("经度（°）", "117.2214", "lon"),
            ("海拔（m）", "0", "elevation"),
        ]
        for label, value, key in visible_defaults:
            self._add_var(key, value)
            row = ttk.Frame(form, style="Card.TFrame")
            row.pack(fill="x", pady=5)
            ttk.Label(row, text=label, style="Card.TLabel").pack(anchor="w")
            entry = ttk.Entry(row, textvariable=self.vars[key], width=25)
            entry.pack(fill="x", pady=(2, 0))
            if key == "place":
                entry.bind("<KeyRelease>", self.update_place_suggestions)
                entry.bind("<Return>", self.on_place_enter)
                entry.bind("<Down>", self.focus_place_suggestions)
                self.place_suggestion_list = tk.Listbox(
                    row, height=6, activestyle="dotbox", exportselection=False,
                    font=("Microsoft YaHei UI", 9), relief="solid", bd=1
                )
                self.place_suggestion_list.pack(fill="x", pady=(2, 0))
                self.place_suggestion_list.pack_forget()
                self.place_suggestion_list.bind("<ButtonRelease-1>", self.select_place_suggestion)
                self.place_suggestion_list.bind("<Return>", self.select_place_suggestion)
                ttk.Label(row, text="输入前几个字即可联想 Excel 地名；点击候选项，或按 Enter 选择首项。垭口等地点可自行添加表格行。", style="Sub.TLabel", wraplength=300).pack(anchor="w", pady=(2, 0))
            elif key == "elevation":
                ttk.Label(row, text="读取地名表中的海拔；也可直接修改，单位为米。", style="Sub.TLabel", wraplength=300).pack(anchor="w", pady=(2, 0))

        self.place_lookup_status_var = tk.StringVar(value="优先读取 Burning Sky 根目录 china_city_coordinates.xlsx，兼容共享目录；海拔可手动维护。")
        ttk.Label(form, textvariable=self.place_lookup_status_var, style="Sub.TLabel", wraplength=300).pack(anchor="w", pady=(0, 4))

        # 云底来源模式仍为全局设置；AOD 与手动云底数值分别放在朝霞/晚霞结果区。
        base_row = ttk.Frame(form, style="Card.TFrame")
        base_row.pack(fill="x", pady=5)
        self._add_var("aod_source", "CAMS")
        self._add_var("morning_aod", "")
        self._add_var("evening_aod", "")
        self._add_var("cloud_base_mode", "自动剖面推算")
        ttk.Label(base_row, text="云底来源", style="Card.TLabel").pack(anchor="w", pady=(5, 0))
        ttk.Combobox(
            base_row, textvariable=self.vars["cloud_base_mode"],
            values=["自动剖面推算", "手动指定"], state="readonly"
        ).pack(fill="x", pady=(2, 0))
        ttk.Label(base_row, text="自动模式优先使用各自方向剖面，手动云底仅在自动推算失败时回退；要让手动值直接生效，请切换为‘手动指定’，再点击对应的‘查询朝霞’或‘查询晚霞’。", style="Sub.TLabel", wraplength=300).pack(anchor="w", pady=(3, 0))

        self._add_var("weather_model", "ECMWF IFS 0.25°")
        row = ttk.Frame(form, style="Card.TFrame")
        row.pack(fill="x", pady=5)
        ttk.Label(row, text="天气预报模式", style="Card.TLabel").pack(anchor="w")
        ttk.Combobox(
            row, textvariable=self.vars["weather_model"],
            values=WEATHER_MODEL_LABELS,
            state="readonly"
        ).pack(fill="x", pady=(2, 0))
        ttk.Label(row, text="JMA MSM 已暂时停用；ECMWF (AI) 的部分云层分层由湿度场推算；CMA GRAPES 公共数据服务可能出现拥堵，接口不可用时会明确提示，不会自动替换成其他模式。", style="Sub.TLabel", wraplength=300).pack(anchor="w", pady=(3, 0))

        btns = ttk.Frame(left, style="Card.TFrame")
        btns.pack(fill="x", pady=(8, 0))
        self.fetch_buttons = {}
        query_row = ttk.Frame(btns, style="Card.TFrame")
        query_row.pack(fill="x", pady=(0, 6))
        self.fetch_buttons["morning"] = ttk.Button(query_row, text="查询朝霞", style="Accent.TButton", command=lambda: self.fetch_weather("morning"))
        self.fetch_buttons["morning"].pack(side="left", fill="x", expand=True, padx=(0, 4))
        self.fetch_buttons["evening"] = ttk.Button(query_row, text="查询晚霞", style="Accent.TButton", command=lambda: self.fetch_weather("evening"))
        self.fetch_buttons["evening"].pack(side="left", fill="x", expand=True, padx=(4, 0))
        self.skip_rainbow_single_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(btns, text="朝霞/晚霞单独查询不分析彩虹（支持旧案例缓存）", variable=self.skip_rainbow_single_var).pack(anchor="w", pady=(0, 4))
        self.fetch_buttons["both"] = ttk.Button(btns, text="一键查询朝晚霞", style="Accent.TButton", command=lambda: self.fetch_weather("both"))
        self.fetch_buttons["both"].pack(fill="x", pady=(0, 6))
        ttk.Label(base_row, text="AOD 数据源", style="Card.TLabel").pack(anchor="w", pady=(6, 0))
        aod_source_row = ttk.Frame(base_row)
        aod_source_row.pack(anchor="w", fill="x")
        ttk.Combobox(aod_source_row, textvariable=self.vars["aod_source"],
                     values=["CAMS", "CAMS（垂直分布）", "手动输入"], state="readonly", width=14).pack(side="left")
        # Inline manual AOD fields; all three source selectors share the same variable.
        self.manual_aod_inline_frame = ttk.Frame(base_row, style="Card.TFrame")
        ttk.Label(self.manual_aod_inline_frame, text="朝霞 AOD (550 nm)", style="Card.TLabel").pack(side="left", padx=(0, 5))
        ttk.Entry(self.manual_aod_inline_frame, textvariable=self.vars["morning_aod"], width=9).pack(side="left", padx=(0, 12))
        ttk.Label(self.manual_aod_inline_frame, text="晚霞 AOD (550 nm)", style="Card.TLabel").pack(side="left", padx=(0, 5))
        ttk.Entry(self.manual_aod_inline_frame, textvariable=self.vars["evening_aod"], width=9).pack(side="left")
        def _toggle_manual_aod_fields(*_):
            if self.vars["aod_source"].get() == "手动输入":
                self.manual_aod_inline_frame.pack(anchor="w", fill="x", pady=(4, 2))
            else:
                self.manual_aod_inline_frame.pack_forget()
        self.vars["aod_source"].trace_add("write", _toggle_manual_aod_fields)
        _toggle_manual_aod_fields()
        ttk.Label(aod_source_row,text="垂直分布使用 CAMS AOD + 气压层湿度约束；缺少廓线时回退原 CAMS",style="Sub.TLabel").pack(side="left",padx=8)
        # Rainbow-only workflow: no cloud-base profiles, CAMS AOD, or fire-cloud requests.
        self.rainbow_period_var = tk.StringVar(value="晚霞")
        ttk.Combobox(btns, textvariable=self.rainbow_period_var, values=("朝霞", "晚霞"), state="readonly", width=12).pack(fill="x", pady=(0, 4))
        self.rainbow_only_button = ttk.Button(btns, text="🌈 单独分析彩虹（不查询火烧云）", style="Accent.TButton", command=self.fetch_rainbow_only)
        self.rainbow_only_button.pack(fill="x", pady=(0, 6))
        ttk.Button(btns, text="查看彩虹完整分析 / 各项扣分", command=self.show_rainbow_diagnostics).pack(fill="x", pady=(0, 6))
        ttk.Button(btns, text="导出独立彩虹案例 ZIP", command=self.export_rainbow_only_zip).pack(fill="x", pady=(0, 6))
        self.rainbow_summary_var = tk.StringVar(value='彩虹尚未分析。单独查询后将在这里显示结果；完整日志请点击上方按钮。')
        ttk.Label(btns,textvariable=self.rainbow_summary_var,style='Sub.TLabel',wraplength=305,justify='left').pack(fill='x',pady=(0,5))
        ttk.Label(btns,text='指定观察点（可选，纬度,经度）',style='Sub.TLabel').pack(anchor='w')
        self.rainbow_observer_var=tk.StringVar(value='')
        ttk.Entry(btns,textvariable=self.rainbow_observer_var).pack(fill='x',pady=(2,3))
        ttk.Button(btns,text='分析该观察点（优先复用彩虹缓存）',command=self.analyze_rainbow_observer).pack(fill='x',pady=(0,4))
        self.rainbow_observer_summary=tk.StringVar(value='观察点留空：仅区域预测。')
        ttk.Label(btns,textvariable=self.rainbow_observer_summary,style='Sub.TLabel',wraplength=305,justify='left').pack(fill='x',pady=(0,5))
        self.rainbow_preview_label = ttk.Label(btns)
        self.rainbow_preview_label.pack(fill='x',pady=(0,5))
        self.fetch_button = self.fetch_buttons["morning"]  # 兼容旧代码中对按钮状态的引用
        self.fetch_status_var = tk.StringVar(value="可分别查询朝霞/晚霞，也可一键更新两个时段。")
        ttk.Label(btns, textvariable=self.fetch_status_var, style="Sub.TLabel", wraplength=300).pack(anchor="w", pady=(0, 6))
        ttk.Button(btns, text="恢复合肥默认设置", command=self.reset_defaults).pack(fill="x")
        ttk.Label(
            left,
            text="提示：默认坐标为合肥。时区按中国标准时间（UTC+8）计算；更换国家/地区时需进一步设置时区。",
            style="Sub.TLabel", wraplength=300
        ).pack(anchor="w", pady=(12, 0))

        # 左下角统一进度显示；快捷功能仍保留在窗口右上角，避免左侧重复按钮。
        progress_panel = ttk.Frame(left, style="Card.TFrame")
        progress_panel.pack(side="bottom", fill="x", pady=(18, 0))
        progress_header = ttk.Frame(progress_panel, style="Card.TFrame")
        progress_header.pack(fill="x")
        ttk.Label(progress_header, text="任务进度", style="Section.TLabel").pack(side="left")
        self.main_progress_percent_var = tk.StringVar(value="0%")
        ttk.Label(progress_header, textvariable=self.main_progress_percent_var, style="Card.TLabel",
                  font=("Microsoft YaHei UI", 10, "bold")).pack(side="right")
        self.main_progressbar = ttk.Progressbar(progress_panel, mode="determinate", maximum=100, value=0)
        self.main_progressbar.pack(fill="x", pady=(6, 4))
        self.main_progress_status_var = tk.StringVar(value="等待任务")
        ttk.Label(progress_panel, textvariable=self.main_progress_status_var, style="Sub.TLabel",
                  wraplength=300).pack(anchor="w")

        ttk.Label(right, text="朝霞与晚霞预报", style="Section.TLabel").pack(anchor="w", pady=(0, 8))
        morning_result_row = ttk.Frame(right, style="Card.TFrame")
        morning_result_row.pack(fill="x", pady=(0, 8))
        self.morning_summary = tk.Text(
            morning_result_row, height=5, wrap="word", font=("Microsoft YaHei UI", 10),
            bg="#f7f9fb", fg="#243447", relief="flat", padx=12, pady=9
        )
        morning_score_frame = ttk.Frame(morning_result_row, style="Card.TFrame", padding=(6, 4), width=142)
        morning_score_frame.pack(side="right", fill="y")
        morning_score_frame.pack_propagate(False)
        self.morning_summary.pack(side="left", fill="both", expand=True)
        self.morning_summary.configure(state="disabled")
        morning_score_head = ttk.Frame(morning_score_frame, style="Card.TFrame")
        morning_score_head.pack(fill="x", pady=(3, 0))
        morning_swatch_col = ttk.Frame(morning_score_head, style="Card.TFrame")
        morning_swatch_col.pack(side="left", padx=(0, 5))
        self.morning_peak_swatch = tk.Canvas(morning_swatch_col, width=38, height=30, bg="#ffffff", highlightthickness=0)
        self.morning_peak_swatch.pack()
        ttk.Label(morning_swatch_col, text="峰值云色", style="Sub.TLabel", font=("Microsoft YaHei UI", 7)).pack()
        morning_score_num_col = ttk.Frame(morning_score_head, style="Card.TFrame")
        morning_score_num_col.pack(side="left", fill="x", expand=True)
        self.morning_score_label = tk.Label(morning_score_num_col, text="—", font=("Microsoft YaHei UI", 23, "bold"),
                                            fg="#1d4ed8", bg="#ffffff", width=5)
        self.morning_score_label.pack(pady=(0, 0))
        ttk.Label(morning_score_num_col, text="常规概率*", style="Sub.TLabel").pack()
        self.morning_upper_label = ttk.Label(morning_score_frame, text="上限概率 —", style="Card.TLabel", anchor="center")
        self.morning_upper_label.pack(pady=(5, 0))
        self.morning_color_score_label = tk.Label(morning_score_frame, text="色彩 —/100", font=("Microsoft YaHei UI", 9, "bold"),
                                                  fg="#c66a2b", bg="#ffffff", wraplength=116, justify="center")
        self.morning_color_score_label.pack(fill="x", pady=(4, 0))
        self.morning_judgment_label = tk.Text(morning_score_frame, height=2, width=15,
                                                font=("Microsoft YaHei UI", 10, "bold"), bg="#ffffff", fg="#243447",
                                                relief="flat", borderwidth=0, wrap="word", padx=0, pady=1)
        self.morning_judgment_label.pack(fill="x", pady=(3, 0))
        self.morning_judgment_label.tag_configure("color_平平无奇", foreground="#e2c76a")
        self.morning_judgment_label.tag_configure("color_普通", foreground="#c99b24")
        self.morning_judgment_label.tag_configure("color_绚烂", foreground="#e67e22")
        self.morning_judgment_label.tag_configure("color_史诗", foreground="#d62828")
        self.morning_judgment_label.tag_configure("color_世纪", foreground="#9d174d")
        self.morning_judgment_label.configure(state="disabled")
        self.morning_rainbow_label = tk.Label(morning_score_frame, text="彩虹：—", font=("Microsoft YaHei UI", 8),
                                              fg="#7c5a9e", bg="#ffffff", wraplength=116, justify="center")
        self.morning_rainbow_label.pack(fill="x", pady=(7, 3))
        self._set_text(self.morning_summary, "朝霞：尚未查询。选择日期与天气预报模式后点击对应的‘查询朝霞’或‘查询晚霞’。")
        self.morning_params_frame = ttk.Frame(right, style="Card.TFrame")
        self.morning_params_frame.pack(fill="x", pady=(0, 6))
        self._add_var("morning_cloud_base_km", "2.0")
        ttk.Label(self.morning_params_frame, text="朝霞 AOD（留空使用 CAMS）", style="Card.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=2)
        ttk.Combobox(self.morning_params_frame, textvariable=self.vars["aod_source"], values=["CAMS", "CAMS（垂直分布）", "手动输入"], state="readonly", width=17).grid(row=2, column=0, columnspan=2, sticky="w", pady=(2,5))
        ttk.Entry(self.morning_params_frame, textvariable=self.vars["morning_aod"], width=10).grid(row=0, column=1, sticky="w", padx=(0, 16), pady=2)
        ttk.Button(self.morning_params_frame, text="清空/恢复 CAMS", command=lambda: self.vars["morning_aod"].set("")).grid(row=0, column=2, sticky="w", padx=(0, 14), pady=2)
        ttk.Label(self.morning_params_frame, text="云底绝对高度手动值/回退值（km，海拔；改后需重新查询）", style="Card.TLabel").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=2)
        ttk.Entry(self.morning_params_frame, textvariable=self.vars["morning_cloud_base_km"], width=10).grid(row=1, column=1, sticky="w", pady=2)
        self.morning_aod_status_var = tk.StringVar(value="AOD 留空时自动使用朝霞方向 CAMS 值")
        ttk.Label(self.morning_params_frame, textvariable=self.morning_aod_status_var, style="Sub.TLabel").grid(row=0, column=3, sticky="w", padx=(8, 0), pady=2)
        self.morning_params_frame.columnconfigure(3, weight=1)
        self.morning_color_canvas = tk.Canvas(right, height=82, bg="#ffffff", highlightthickness=0)
        self.morning_color_canvas.pack(fill="x", pady=(0, 5))
        self.morning_color_canvas.bind("<Configure>", lambda _event: self._draw_colorbar("morning"))
        morning_actions = ttk.Frame(right, style="Card.TFrame")
        morning_actions.pack(fill="x", pady=(0, 10))
        ttk.Button(morning_actions, text="查看朝霞地图云层分布", command=lambda: self.show_path_cloud_map("morning")).pack(side="left")
        ttk.Button(morning_actions, text="剖面图", command=lambda: self.show_path_cloud_profile("morning")).pack(side="left", padx=(5, 0))
        ttk.Button(morning_actions, text="八方位补全图", command=lambda: self.show_2d_illumination("morning")).pack(side="left", padx=(5, 0))
        ttk.Button(morning_actions, text="卫星图修正", command=lambda: self.open_satellite_calibration("morning")).pack(side="left", padx=(5, 0))
        ttk.Button(morning_actions, text="显示朝霞各采样点具体云况", command=lambda: self.show_direction_details("morning")).pack(side="right")

        evening_result_row = ttk.Frame(right, style="Card.TFrame")
        evening_result_row.pack(fill="x", pady=(0, 8))
        self.evening_summary = tk.Text(
            evening_result_row, height=5, wrap="word", font=("Microsoft YaHei UI", 10),
            bg="#f7f9fb", fg="#243447", relief="flat", padx=12, pady=9
        )
        evening_score_frame = ttk.Frame(evening_result_row, style="Card.TFrame", padding=(6, 4), width=142)
        evening_score_frame.pack(side="right", fill="y")
        evening_score_frame.pack_propagate(False)
        self.evening_summary.pack(side="left", fill="both", expand=True)
        self.evening_summary.configure(state="disabled")
        evening_score_head = ttk.Frame(evening_score_frame, style="Card.TFrame")
        evening_score_head.pack(fill="x", pady=(3, 0))
        evening_swatch_col = ttk.Frame(evening_score_head, style="Card.TFrame")
        evening_swatch_col.pack(side="left", padx=(0, 5))
        self.evening_peak_swatch = tk.Canvas(evening_swatch_col, width=38, height=30, bg="#ffffff", highlightthickness=0)
        self.evening_peak_swatch.pack()
        ttk.Label(evening_swatch_col, text="峰值云色", style="Sub.TLabel", font=("Microsoft YaHei UI", 7)).pack()
        evening_score_num_col = ttk.Frame(evening_score_head, style="Card.TFrame")
        evening_score_num_col.pack(side="left", fill="x", expand=True)
        self.evening_score_label = tk.Label(evening_score_num_col, text="—", font=("Microsoft YaHei UI", 23, "bold"),
                                            fg="#1d4ed8", bg="#ffffff", width=5)
        self.evening_score_label.pack(pady=(0, 0))
        ttk.Label(evening_score_num_col, text="常规概率*", style="Sub.TLabel").pack()
        self.evening_upper_label = ttk.Label(evening_score_frame, text="上限概率 —", style="Card.TLabel", anchor="center")
        self.evening_upper_label.pack(pady=(5, 0))
        self.evening_color_score_label = tk.Label(evening_score_frame, text="色彩 —/100", font=("Microsoft YaHei UI", 9, "bold"),
                                                  fg="#c66a2b", bg="#ffffff", wraplength=116, justify="center")
        self.evening_color_score_label.pack(fill="x", pady=(4, 0))
        self.evening_judgment_label = tk.Text(evening_score_frame, height=2, width=15,
                                                font=("Microsoft YaHei UI", 10, "bold"), bg="#ffffff", fg="#243447",
                                                relief="flat", borderwidth=0, wrap="word", padx=0, pady=1)
        self.evening_judgment_label.pack(fill="x", pady=(3, 0))
        self.evening_judgment_label.tag_configure("color_平平无奇", foreground="#e2c76a")
        self.evening_judgment_label.tag_configure("color_普通", foreground="#c99b24")
        self.evening_judgment_label.tag_configure("color_绚烂", foreground="#e67e22")
        self.evening_judgment_label.tag_configure("color_史诗", foreground="#d62828")
        self.evening_judgment_label.tag_configure("color_世纪", foreground="#9d174d")
        self.evening_judgment_label.configure(state="disabled")
        self.evening_rainbow_label = tk.Label(evening_score_frame, text="彩虹：—", font=("Microsoft YaHei UI", 8),
                                              fg="#7c5a9e", bg="#ffffff", wraplength=116, justify="center")
        self.evening_rainbow_label.pack(fill="x", pady=(7, 3))
        self._set_text(self.evening_summary, "晚霞：尚未查询。")
        self.evening_params_frame = ttk.Frame(right, style="Card.TFrame")
        self.evening_params_frame.pack(fill="x", pady=(0, 6))
        self._add_var("evening_cloud_base_km", "2.0")
        ttk.Label(self.evening_params_frame, text="晚霞 AOD（留空使用 CAMS）", style="Card.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=2)
        ttk.Combobox(self.evening_params_frame, textvariable=self.vars["aod_source"], values=["CAMS", "CAMS（垂直分布）", "手动输入"], state="readonly", width=17).grid(row=2, column=0, columnspan=2, sticky="w", pady=(2,5))
        ttk.Entry(self.evening_params_frame, textvariable=self.vars["evening_aod"], width=10).grid(row=0, column=1, sticky="w", padx=(0, 16), pady=2)
        ttk.Button(self.evening_params_frame, text="清空/恢复 CAMS", command=lambda: self.vars["evening_aod"].set("")).grid(row=0, column=2, sticky="w", padx=(0, 14), pady=2)
        ttk.Label(self.evening_params_frame, text="云底绝对高度手动值/回退值（km，海拔；改后需重新查询）", style="Card.TLabel").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=2)
        ttk.Entry(self.evening_params_frame, textvariable=self.vars["evening_cloud_base_km"], width=10).grid(row=1, column=1, sticky="w", pady=2)
        self.evening_aod_status_var = tk.StringVar(value="AOD 留空时自动使用晚霞方向 CAMS 值")
        ttk.Label(self.evening_params_frame, textvariable=self.evening_aod_status_var, style="Sub.TLabel").grid(row=0, column=3, sticky="w", padx=(8, 0), pady=2)
        self.evening_params_frame.columnconfigure(3, weight=1)
        self.evening_color_canvas = tk.Canvas(right, height=82, bg="#ffffff", highlightthickness=0)
        self.evening_color_canvas.pack(fill="x", pady=(0, 5))
        self.evening_color_canvas.bind("<Configure>", lambda _event: self._draw_colorbar("evening"))
        evening_actions = ttk.Frame(right, style="Card.TFrame")
        evening_actions.pack(fill="x", pady=(0, 8))
        ttk.Button(evening_actions, text="查看晚霞地图云层分布", command=lambda: self.show_path_cloud_map("evening")).pack(side="left")
        ttk.Button(evening_actions, text="剖面图", command=lambda: self.show_path_cloud_profile("evening")).pack(side="left", padx=(5, 0))
        ttk.Button(evening_actions, text="八方位补全图", command=lambda: self.show_2d_illumination("evening")).pack(side="left", padx=(5, 0))
        ttk.Button(evening_actions, text="卫星图修正", command=lambda: self.open_satellite_calibration("evening")).pack(side="left", padx=(5, 0))
        ttk.Button(evening_actions, text="显示晚霞各采样点具体云况", command=lambda: self.show_direction_details("evening")).pack(side="right")
        ttk.Label(right, text="本地霞云距只限定染色目标；严格太阳光路默认独立检查上游700km，必要时更远。未覆盖或未达到云顶上方的射线不视为已证实受光。具体云况默认收起。", style="Sub.TLabel", wraplength=620).pack(anchor="w", pady=(2, 0))

        bottom = ttk.Frame(outer)
        bottom.pack(fill="x", pady=(10, 0))
        ttk.Button(bottom, text="保存分析报告", command=self.save_report).pack(side="right")

    def _set_main_progress(self, percent, status=None):
        """安全更新主窗口左下角的百分比进度条，可从后台线程调用。"""
        try:
            value = max(0, min(100, int(round(float(percent)))))
        except (TypeError, ValueError):
            value = 0
        def apply():
            try:
                self.main_progressbar.configure(value=value)
                self.main_progress_percent_var.set(f"{value}%")
                if status is not None:
                    self.main_progress_status_var.set(str(status))
            except (tk.TclError, AttributeError):
                pass
        try:
            self.after(0, apply)
        except tk.TclError:
            pass

    @staticmethod
    def _rainbow_high_opportunity_text(result, utc_offset=8):
        rows=sorted((r for r in result.get('timeline',[]) if r.get('time')),key=lambda r:r['time'])
        qualifying=[r for r in rows if max(r.get('primary_index',0),r.get('secondary_index',0))>30]
        if not qualifying:return '机会指数 >30 的时段：未检出（指数非统计概率）'
        segments=[];block=[]
        for row in qualifying:
            if block and (datetime.fromisoformat(row['time'])-datetime.fromisoformat(block[-1]['time'])).total_seconds()>900:
                segments.append(block);block=[]
            block.append(row)
        if block:segments.append(block)
        out=[]
        for block in segments:
            start=(datetime.fromisoformat(block[0]['time'])+timedelta(hours=utc_offset)).strftime('%H:%M')
            end=(datetime.fromisoformat(block[-1]['time'])+timedelta(hours=utc_offset)).strftime('%H:%M')
            peak=max(block,key=lambda r:max(r.get('primary_index',0),r.get('secondary_index',0)))
            out.append(f"{start}–{end} 主虹{peak.get('primary_index',0)}/100 质量{peak.get('primary_quality',0)}/100；副虹{peak.get('secondary_index',0)}/100 质量{peak.get('secondary_quality',0)}/100")
        return '机会指数 >30 的时段（北京时间；每段显示峰值时刻）：\n'+'\n'.join(out)

    def _update_rainbow_summary(self, result):
        """Inline summary; full diagnostics remains available on demand."""
        from burning_sky.rainbow_visual import render, summarize
        from PIL import ImageTk
        self.rainbow_summary_var.set(
            f"主虹 概率式分值 {result.get('primary_index',0)}/100 · 质量 {result.get('primary_quality',0)}/100\n"
            f"副虹 概率式分值 {result.get('secondary_index',0)}/100 · 质量 {result.get('secondary_quality',0)}/100\n"
            + '；'.join(summarize(result)['penalties'][:3])
            + '\n虹弧左右缺失及真实完整度：尚无法从现有采样确认。'
            + '\n' + self._rainbow_high_opportunity_text(result))
        image=render(result,width=640,height=330)
        self._rainbow_preview_photo=ImageTk.PhotoImage(image)
        self.rainbow_preview_label.configure(image=self._rainbow_preview_photo)

    def show_rainbow_diagnostics(self):
        """Full standalone per-time, per-site breakdown; no weather requests."""
        result=getattr(self,'rainbow_only_result',None)
        if not result:
            messagebox.showinfo('彩虹诊断','请先点击「单独分析彩虹」。')
            return
        win=tk.Toplevel(self)
        win.title('彩虹完整诊断 · 主虹/副虹概率式分值及质量')
        win.geometry('1120x780')
        frame=ttk.Frame(win,padding=8);frame.pack(fill='both',expand=True)
        bar=ttk.Frame(frame);bar.pack(fill='x')
        ttk.Label(bar,text='全部时段及采样区；概率式分值未经实况校准。点击导出可保存原始数据。').pack(side='left')
        body=tk.Text(frame,wrap='none',font=('Consolas',10))
        vs=ttk.Scrollbar(frame,orient='vertical',command=body.yview)
        hs=ttk.Scrollbar(frame,orient='horizontal',command=body.xview)
        body.configure(yscrollcommand=vs.set,xscrollcommand=hs.set)
        vs.pack(side='right',fill='y');hs.pack(side='bottom',fill='x');body.pack(fill='both',expand=True)
        lines=['环境数据源状态: '+json.dumps(result.get('environment_sources',{}),ensure_ascii=False),
               f"主虹概率式分值: {result.get('primary_index')} / 100   主虹质量: {result.get('primary_quality')} / 100",
               f"副虹概率式分值: {result.get('secondary_index')} / 100   副虹质量: {result.get('secondary_quality')} / 100",
               '提示：没有实况统计校准，数字不能当作真实发生概率；候选区域不是实际虹弧完整度。','']
        offset=getattr(self,'rainbow_only_metadata',{}).get('utc_offset',8)
        for row in result.get('timeline',[]):
            try: tm=(datetime.fromisoformat(row['time'])+timedelta(hours=offset)).strftime('%m-%d %H:%M')
            except Exception:tm=str(row.get('time'))
            lines.append(f"=== {tm} 太阳高度{row.get('solar_altitude_deg')}°  主虹{row.get('primary_index',0)}  副虹{row.get('secondary_index',0)}  候选点{row.get('illuminated_candidate_count',0)} ===")
            for d in row.get('details',[]):
                lines.append(f"距离{d.get('distance_km')}km 偏角{d.get('offset_deg')}° | {d.get('state','')} | 雨量{d.get('amount_mm')}mm PoP{d.get('probability_pct')}% 湿度{d.get('humidity_pct')}% 能见度{d.get('visibility_m')}m PM2.5={d.get('pm2_5')} PM10={d.get('pm10')} AOD={d.get('aod')} DNI={d.get('dni')} | 主虹{d.get('primary_index','-')} 副虹{d.get('secondary_index','-')} 质量{d.get('primary_quality','-')} | {d.get('reason','')}")
                if d.get('score_components'):lines.append('   分项系数: '+json.dumps(d['score_components'],ensure_ascii=False))
                if d.get('light_trials'):lines.append('   高度光路: '+json.dumps(d['light_trials'],ensure_ascii=False))
                if d.get('uncertainty_flags'):lines.append('   未确定项: '+', '.join(d['uncertainty_flags']))
            lines.append('')
        body.insert('1.0','\n'.join(lines));body.configure(state='disabled')

    def analyze_rainbow_observer(self):
        from burning_sky.rainbow_observer import evaluate_observer
        raw=self.rainbow_observer_var.get().strip().replace('，',',')
        if not raw:
            self.rainbow_observer_summary.set('未指定观察点；区域预测不受影响。')
            return
        try:
            lat,lon=map(float,raw.split(','))
            result=getattr(self,'rainbow_only_result',None)
            if result is None:
                data=self._read_inputs()
                model=_weather_model_id_from_label(self.vars['weather_model'].get())
                finder=find_sunrise if self.rainbow_period_var.get()=='朝霞' else find_sunset
                event,az=finder(data['date'],data['utc_offset'],data['lat'],data['lon'])
                if event is not None:
                    utc=(event-timedelta(hours=data['utc_offset'])).replace(tzinfo=None)
                    result=self._RAINBOW_RESULT_CACHE.get(self._rainbow_cache_key(data['lat'],data['lon'],utc,model,
                        self._rainbow_window(self.rainbow_period_var.get())))
            if result is None:
                messagebox.showinfo('观察点分析','尚无对应时段的彩虹区域数据。请先查询彩虹或朝霞/晚霞。')
                return
            assessment=evaluate_observer(result,lat,lon)
            self.rainbow_observer_result=assessment
            b=assessment.get('best') or {}
            self.rainbow_observer_summary.set(
                f"观察点 {lat:.4f},{lon:.4f}：主虹匹配指数 {b.get('primary_index',0)}/100，"
                f"副虹 {b.get('secondary_index',0)}/100；"
                f"主虹方向 {b.get('primary_side_hint','—')}；完整度尚不能可靠确定。"
                '（复用已有数据，未新增请求）')
        except Exception as exc:
            messagebox.showerror('观察点分析失败',str(exc))

    def fetch_rainbow_only(self):
        """Only the rainbow-specific 20 rain and 120 sunlight locations are requested."""
        if self.fetch_in_progress:
            return
        self.fetch_in_progress = True
        self.rainbow_only_button.configure(state="disabled")
        self.fetch_status_var.set("独立彩虹分析：只请求雨区和太阳光路，不调用火烧云/AOD/云底剖面。")
        def worker():
            global _CASE_REQUEST_CONTEXT
            try:
                data=self._read_inputs()
                model_id=_weather_model_id_from_label(self.vars['weather_model'].get())
                finder=find_sunrise if self.rainbow_period_var.get()=='朝霞' else find_sunset
                event_dt,az=finder(data['date'],data['utc_offset'],data['lat'],data['lon'])
                if event_dt is None: raise ValueError('无法计算该日期日落')
                event_utc=(event_dt-timedelta(hours=data['utc_offset'])).replace(tzinfo=None)
                key=self._rainbow_cache_key(data['lat'],data['lon'],event_utc,model_id,
                    self._rainbow_window(self.rainbow_period_var.get()))
                if key in self._RAINBOW_RESULT_CACHE:
                    result=self._RAINBOW_RESULT_CACHE[key]
                    self.rainbow_only_result=result
                    self.rainbow_only_metadata={'date':str(data['date']),'lat':data['lat'],'lon':data['lon'],
                        'model_id':model_id,'event_utc':event_utc.isoformat(),'sun_azimuth':az,'utc_offset':data['utc_offset']}
                    self.after(0,lambda r=result:(self._update_rainbow_summary(r),self.fetch_status_var.set('已复用同日期、地点、模式、时段的彩虹分析缓存，无新增请求。')))
                    return
                if self.case_cache_var.get():
                    if not self.loaded_case_path:
                        raise ValueError('请先加载案例缓存')
                    cp=os.path.join(self.loaded_case_path,'request_cache.json')
                    if not os.path.isfile(cp): raise ValueError('案例缺少 request_cache.json')
                    with open(cp,encoding='utf-8') as f: cache=json.load(f)
                    _CASE_REQUEST_CONTEXT={'mode':'replay','cache':cache}
                else:
                    if not isinstance(getattr(self,'case_request_cache',None),dict):
                        self.case_request_cache={}
                    _CASE_REQUEST_CONTEXT={'mode':'capture','cache':self.case_request_cache}
                result=self._estimate_rainbow_opportunity(data['lat'],data['lon'],az,event_utc,model_id,
                    minute_range=self._rainbow_window(self.rainbow_period_var.get()))
                self.rainbow_only_result=result
                self.rainbow_only_metadata={'date':str(data['date']),'lat':data['lat'],'lon':data['lon'],
                    'model_id':model_id,'event_utc':event_utc.isoformat(),'sun_azimuth':az,'utc_offset':data['utc_offset']}
                for row in result.get('timeline',[]):
                    print('[RAINBOW ONLY] '+json.dumps({k:row.get(k) for k in ('time','solar_altitude_deg','primary_index','secondary_index','illuminated_candidate_count','rejections')},ensure_ascii=False),flush=True)
                best_local=(datetime.fromisoformat(result['time'])+timedelta(hours=data['utc_offset'])).strftime('%Y-%m-%d %H:%M') if result.get('time') else '无'
                msg=(f"主虹概率式分值 {result.get('primary_index')}/100；主虹质量 {result.get('primary_quality')}/100；"
                     f"副虹概率式分值 {result.get('secondary_index')}/100；副虹质量 {result.get('secondary_quality')}/100；"
                     f"候选峰值(当地时间) {best_local}。请点击『查看彩虹完整分析』检查分项；数字未经实况校准。")
                self.after(0,lambda: (self.fetch_status_var.set(msg),self._update_rainbow_summary(result)))
            except Exception as exc:
                err=str(exc)
                self.after(0,lambda:messagebox.showerror('独立彩虹分析失败',err))
            finally:
                _CASE_REQUEST_CONTEXT=None
                self.after(0,self._finish_rainbow_only)
        threading.Thread(target=worker,daemon=True,name='rainbow-only-query').start()

    def _finish_rainbow_only(self):
        self.fetch_in_progress=False
        self.rainbow_only_button.configure(state='normal')

    def export_rainbow_only_zip(self):
        """Export original rain/path hourly series for exact offline blind replay."""
        result=getattr(self,'rainbow_only_result',None)
        if not result:
            messagebox.showinfo('没有彩虹结果','请先点击「单独分析彩虹」。')
            return
        path=filedialog.asksaveasfilename(title='保存独立彩虹案例',defaultextension='.zip',
            filetypes=[('ZIP压缩包','*.zip')],initialfile='Burning_Sky_Rainbow_Only_Case.zip')
        if not path:return
        payload={'schema_version':1,'metadata':getattr(self,'rainbow_only_metadata',{}),'rainbow':result}
        with zipfile.ZipFile(path,'w',compression=zipfile.ZIP_DEFLATED,compresslevel=6) as z:
            z.writestr('rainbow_only_case.json',json.dumps(self._json_safe(payload),ensure_ascii=False,indent=2))
        messagebox.showinfo('导出成功','彩虹原始候选雨区和光路逐时数据已写入 ZIP，可离线复算。')

    def fetch_weather(self, direction_key="both"):
        """在后台查询指定方向；不清空另一方向已有结果。"""
        if self.fetch_in_progress:
            return
        self.fetch_in_progress = True
        self._active_query_direction = direction_key
        try:
            for key, button in getattr(self, "fetch_buttons", {}).items():
                button.configure(state="disabled")
            self.fetch_status_var.set(("正在查询朝霞" if direction_key == "morning" else "正在查询晚霞" if direction_key == "evening" else "正在查询朝霞与晚霞") + "；天气接口遇到限流时会停止并提示。")
        except Exception:
            pass

        def worker():
            global _CASE_REQUEST_CONTEXT
            try:
                model_code = self._case_model_code()
                date_text = self.vars["date"].get().strip()
                if self.case_cache_var.get():
                    if not self.loaded_case_path or not self.loaded_case_state:
                        raise RuntimeError("请先加载案例，再勾选‘从案例缓存读取’。")
                    st = self.loaded_case_state
                    if st.get("date") != date_text or st.get("model_code") != model_code:
                        raise RuntimeError(f"案例数据不匹配：案例日期/模式为 {st.get('date')} / {st.get('model_code')}，当前查询为 {date_text} / {model_code}。请加载正确案例或取消缓存勾选。")
                    cached_dirs = set((st.get("direction_results") or {}).keys())
                    requested = {"morning", "evening"} if direction_key == "both" else {direction_key}
                    missing = requested - cached_dirs
                    if missing:
                        names = "、".join("朝霞" if x == "morning" else "晚霞" for x in sorted(missing))
                        raise RuntimeError(f"案例缺少{names}数据，请加载包含该方向的案例。")
                    cache_path = os.path.join(self.loaded_case_path, "request_cache.json")
                    with open(cache_path, "r", encoding="utf-8") as f:
                        cache = json.load(f)
                    _CASE_REQUEST_CONTEXT = {"mode": "replay", "cache": cache,
                        "saved_rainbows": {k: v.get("rainbow", {}) for k, v in
                                          (st.get("direction_results") or {}).items()
                                          if isinstance(v, dict)}}
                else:
                    # A normal online query must not silently replay requests from
                    # an older exported case. Fresh capture starts empty; only an
                    # explicit offline case replay may reuse archived HTTP payloads.
                    self.case_request_cache = {}
                    _CASE_REQUEST_CONTEXT = {"mode": "capture", "cache": self.case_request_cache}
                self._cloud_original_results=None
                self.satellite_correction_overrides={"morning": [], "evening": []}
                self.satellite_correction_metadata={}
                try:
                    self._fetch_weather_task(direction_key)
                except RuntimeError as replay_error:
                    # An archived result is still useful even if the current version
                    # generates different sampling URLs. Never request the network.
                    if not self.case_cache_var.get() or "案例原始请求缓存不完整" not in str(replay_error):
                        raise
                    saved = self.loaded_case_state.get("direction_results", {})
                    if not all(k in saved for k in requested):
                        raise
                    self.direction_results = self._restore_case_datetime_fields(saved)
                    self.last_report = self.loaded_case_state.get("last_report", "")
                    for key in requested:
                        result = self.direction_results[key]
                        prefix = "morning" if key == "morning" else "evening"
                        self._set_text(getattr(self, f"{prefix}_summary"), result.get("summary", ""))
                        inf = result.get("inferred", {})
                        getattr(self, f"{prefix}_score_label").configure(
                            text=f"{inf.get('regular_score')}%" if inf.get('regular_score') is not None else "—")
                        getattr(self, f"{prefix}_upper_label").configure(text=f"上限 {inf.get('upper_score', '—')}%")
                        self._draw_colorbar(key)
                    self.fetch_status_var.set("已显示案例保存时的结果（未联网）；原始请求缓存不满足新版算法重新计算要求。")
                    self.after(0, lambda: messagebox.showinfo("案例离线读取", "已恢复案例保存时的分析结果，没有请求天气 API。\n\n当前版本的采样请求与案例缓存不完全一致，因此本次没有按新版算法重新计算。若要重新计算，请取消缓存读取并联网查询。"))
            except Exception as exc:
                messagebox.showerror("案例缓存/查询失败", str(exc))
            finally:
                _CASE_REQUEST_CONTEXT = None
                try:
                    self.after(0, self._finish_fetch_weather)
                except Exception:
                    pass

        threading.Thread(target=worker, daemon=True, name="single-weather-query").start()

    def open_satellite_calibration(self, direction):
        """Bind a satellite screenshot to an EXISTING single-result direction."""
        result=(getattr(self,'direction_results',{}) or {}).get(direction)
        if not result:
            messagebox.showinfo('卫星图实况修正','请先完成相应朝霞或晚霞的单次查询，再上传卫星截图。')
            return
        if self.fetch_in_progress:
            messagebox.showwarning('卫星图实况修正','当前查询还未完成。');return
        # Never silently attach an earlier result to newly edited query settings.
        try:
            model_id=_weather_model_id_from_label(self.vars['weather_model'].get())
            original=result.get('origin')
            if result.get('query_model_id') and model_id!=result['query_model_id']:
                raise ValueError('当前已选择的模型与已完成结果不同。请切回原模型或重新查询。')
            if original and (abs(float(original[0])-float(self.vars['lat'].get()))>0.001 or
                             abs(float(original[1])-float(self.vars['lon'].get()))>0.001):
                raise ValueError('当前地点坐标与已完成结果不同。请切回原地点或重新查询。')
            event=result.get('event_dt')
            if event is not None and str(event)[:10]!=self.vars['date'].get()[:10]:
                raise ValueError('当前选择的日期与已完成结果不同。请切回原日期或重新查询。')
            from burning_sky.satellite_calibration import launch
            launch(self,result,direction,self._accept_satellite_edits)
        except Exception as exc:
            messagebox.showerror('卫星图实况修正',str(exc))

    def _accept_satellite_edits(self,direction,edits,metadata):
        """Store human-confirmed proposals per direction, never directly edit raw API data."""
        result=(self.direction_results or {}).get(direction)
        if not result:raise ValueError('当前方向结果已不存在')
        samples=sorted([float(s['distance_km']) for s in result.get('samples',[]) if isinstance(s.get('distance_km'),(float,int))])
        if not samples:raise ValueError('缺少原始距离采样')
        by_dist={}
        centers=sorted(set(float(item[0]) for item in edits))
        for dist,val,row in edits:
            # The 10km target is approximate (e.g. a 25km gap yields 8.33km).
            # Keep approved spans nonoverlapping, including irregular spacing.
            center=float(dist)
            neighbors=[abs(center-x) for x in centers if abs(center-x)>1e-6]
            half=min(float(row.get('segment_half_width_km',4.8)),
                     0.45*min(neighbors) if neighbors else 4.8)
            by_dist[round(center,3)]=(round(max(0.,center-half),3),
                                       round(center+half,3),None,None,float(val))
        if not getattr(self,'_cloud_original_results',None):
            self._cloud_original_results=copy.deepcopy(self.direction_results)
        self.satellite_correction_overrides[direction]=sorted(by_dist.values(),key=lambda r:r[0])
        self.satellite_correction_metadata[direction]=metadata
        self.fetch_status_var.set(f'已确认{len(by_dist)}处卫星修正，正在准备当前方向重新计算……')
        self._recalculate_satellite_direction(direction)


    def _recalculate_satellite_direction(self, direction):
        """Apply approved IR corrections to ONE direction and refresh the visible result.

        Capture mode first reuses exact cached API requests, then fetches only
        missing requests (including additional spatial samples). On failure,
        preserve the old result and the pending edits for retry.
        """
        if self.fetch_in_progress:
            messagebox.showwarning('卫星修正', '当前另一个查询仍在运行，请结束后再重试。')
            return
        try:
            manual=parse_overrides(self.cloud_override_text.get('1.0','end'))
            satellite=list((self.satellite_correction_overrides or {}).get(direction) or [])
            combined=sorted(manual+satellite,key=lambda r:r[0])
            for i in range(1,len(combined)):
                if combined[i][0]<combined[i-1][1]-1e-8:
                    raise ValueError('卫星修正与已有人工修正区间重叠，请先消除冲突。')
            # Probe around the center/boundary of selected cloud-hole changes.
            # Only points inside the existing main path are added.
            extra=[]
            for start,end,*_ in satellite:
                mid=(float(start)+float(end))/2
                extra.extend([max(0.,mid-4.),mid,min(mid+4.,end)])
            extra=sorted({round(x,2) for x in extra if x>=0})[:24]
        except Exception as exc:
            messagebox.showerror('卫星修正参数错误',str(exc))
            return
        previous=copy.deepcopy((self.direction_results or {}).get(direction))
        self.fetch_in_progress=True
        for btn in getattr(self,'fetch_buttons',{}).values():
            try:btn.configure(state='disabled')
            except Exception:pass
        label='朝霞' if direction=='morning' else '晚霞'
        self.fetch_status_var.set(f'{label}卫星校准：正在复用已有气象数据，必要时联网补采……')
        def worker():
            global _CASE_REQUEST_CONTEXT
            original_context=_CASE_REQUEST_CONTEXT
            try:
                # Existing request cache remains valid; capture mode fetches only misses.
                cache=getattr(self,'case_request_cache',None)
                if not isinstance(cache,dict):cache={};self.case_request_cache=cache
                _CASE_REQUEST_CONTEXT={
                    'mode':'capture','cache':cache,
                    'cloud_overrides':combined,
                    'satellite_extra_distances':extra,
                    'satellite_recompute':True,
                    'saved_rainbow':(previous or {}).get('rainbow'),
                }
                # The forecasting engine handles full geometry, coloring and plots.
                self._fetch_weather_task(direction, raise_errors=True, notify_success=False)
                new=(self.direction_results or {}).get(direction)
                if not new or new is previous:
                    raise RuntimeError('本次没有生成新的单次结果。')
                old_inf=(previous or {}).get('inferred') or {}
                new_inf=new.get('inferred') or {}
                def v(info,key):
                    x=info.get(key)
                    return '—' if x is None else str(x)
                old_line=(f"原始/先前：概率 {v(old_inf,'regular_score')}% | 色彩 {v(old_inf,'color_score')}"
                          f" | 几何规模 {v(old_inf,'geometric_burn_scale_index')}% | 视觉规模 {v(old_inf,'visual_burn_scale_index')}%")
                new_line=(f"卫星修正后：概率 {v(new_inf,'regular_score')}% | 色彩 {v(new_inf,'color_score')}"
                          f" | 几何规模 {v(new_inf,'geometric_burn_scale_index')}% | 视觉规模 {v(new_inf,'visual_burn_scale_index')}%")
                self.after(0,lambda: self.fetch_status_var.set(f'{label}卫星校准已完成，主页面已刷新；新增路径采样 {len(extra)} 个。'))
                self.after(0,lambda: messagebox.showinfo('卫星校准完成',old_line+'\n'+new_line+'\n原始预测保留在本次案例状态，可清除修正恢复。'))
            except Exception as exc:
                error=str(exc)
                if previous is not None:
                    self.direction_results[direction]=previous
                self.after(0,lambda: self.fetch_status_var.set(f'{label}卫星校准未成功，保留原结果：{error[:120]}'))
                self.after(0,lambda: messagebox.showerror('卫星校准重算失败',error+'\n已保留原结果与待审核修正；检查网络后可重试。'))
            finally:
                _CASE_REQUEST_CONTEXT=original_context
                self.after(0,lambda: self._finish_fetch_weather(preserve_status=True))
        threading.Thread(target=worker,name='satellite-one-direction-recompute',daemon=True).start()

    def clear_satellite_corrections(self):
        self.satellite_correction_overrides={'morning':[], 'evening':[]}
        self.satellite_correction_metadata={}
        self.fetch_status_var.set('已清除卫星修正草稿；点击“重新计算云图（不联网）”即可恢复原始/人工修正结果。')

    def recalculate_cloud_overrides(self):
        """Replay cached weather; manual edits apply both, satellite edits only own direction."""
        if self.fetch_in_progress:
            messagebox.showerror('云图修正','查询尚未结束。');return
        try:
            manual=parse_overrides(self.cloud_override_text.get('1.0','end'))
            if not getattr(self,'case_request_cache',None):
                raise ValueError('当前没有完整请求缓存。请先联网查询一次，或加载包含 request_cache.json 的案例。')
            if not getattr(self,'_cloud_original_results',None):
                self._cloud_original_results=copy.deepcopy(self.direction_results)
            satellite=getattr(self,'satellite_correction_overrides',{}) or {}
            if not manual and not any(satellite.values()):
                self.direction_results=copy.deepcopy(self._cloud_original_results)
                self.last_report='\n\n'.join(v.get('details','') for v in self.direction_results.values())
                for direction,widget in (('morning',self.morning_summary),('evening',self.evening_summary)):
                    if direction in self.direction_results:self._set_text(widget,self.direction_results[direction].get('summary',''))
                self.fetch_status_var.set('云图修正已清空，恢复原始结果（无 API 请求）')
                return
            global _CASE_REQUEST_CONTEXT
            previous=_CASE_REQUEST_CONTEXT
            try:
                for direction in list(self._cloud_original_results):
                    if direction not in ('morning','evening'):continue
                    combined=sorted(manual+list(satellite.get(direction) or []),key=lambda r:r[0])
                    for i in range(1,len(combined)):
                        if combined[i][0]<combined[i-1][1]-1e-8:
                            raise ValueError('人工修正与卫星修正在同一距离段重叠，请清理冲突区间后再计算。')
                    _CASE_REQUEST_CONTEXT={'mode':'replay','cache':self.case_request_cache,'cloud_overrides':combined}
                    self._fetch_weather_task(direction)
            finally:
                _CASE_REQUEST_CONTEXT=previous
            self.fetch_status_var.set('气象缓存已按方向重算（无 API 请求）；原始数据保留。')
        except Exception as exc:
            messagebox.showerror('云图修正失败',str(exc))

    def _finish_fetch_weather(self, preserve_status=False):
        self.fetch_in_progress = False
        try:
            for button in getattr(self, "fetch_buttons", {}).values():
                button.configure(state="normal")
            if not preserve_status:
                self.fetch_status_var.set("查询结束。若显示 HTTP 429，请先暂停 10–20 分钟再试。")
        except Exception:
            pass

    def _fetch_weather_task(self, requested_direction="both", raise_errors=False, notify_success=True):
        """后台查询：每个方向使用独立的计算调用，避免循环局部变量污染。"""
        if requested_direction == "both":
            # Desktop and web must use the exact same two independent engine
            # invocations. The old in-function morning/evening loop can leak
            # optional locals() diagnostics from morning into evening.
            messagebox.last_error = None
            self._fetch_weather_task("morning")
            if messagebox.last_error:
                return
            self._fetch_weather_task("evening")
            if messagebox.last_error:
                return
            morning_rb = (self.direction_results.get("morning") or {}).get("rainbow") or {}
            evening_rb = (self.direction_results.get("evening") or {}).get("rainbow") or {}
            self.rainbow_day_result = self._merge_rainbow_periods((morning_rb, evening_rb))
            self.rainbow_only_result = self.rainbow_day_result
            self.after(0, lambda r=self.rainbow_day_result: self._update_rainbow_summary(r))
            return
        try:
            data = self._read_inputs()
            model_label = self.vars["weather_model"].get()
            model_id = _weather_model_id_from_label(model_label)
            cloud_base_mode = self.vars["cloud_base_mode"].get()

            fetched_at = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")
            # 读取 Open-Meteo 模型元数据：起报时间与数据上线时间，均不是本机查询时间。
            model_meta = None if (_CASE_REQUEST_CONTEXT and _CASE_REQUEST_CONTEXT.get("mode") == "replay") else _get_model_metadata_signature(model_id)
            def _fmt_model_epoch(value):
                try:
                    return datetime.fromtimestamp(float(value), tz=timezone.utc).astimezone(
                        timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
                except (TypeError, ValueError, OSError, OverflowError):
                    return None
            model_init_time = _fmt_model_epoch((model_meta or {}).get("initialisation"))
            model_available_time = _fmt_model_epoch((model_meta or {}).get("availability"))
            model_modified_time = _fmt_model_epoch((model_meta or {}).get("modification"))
            if model_available_time:
                model_time_text = f"模型数据上线：{model_available_time}（北京时间）"
            elif model_modified_time:
                model_time_text = f"模型数据处理完成：{model_modified_time}（北京时间；上线时间不可用）"
            elif model_init_time:
                model_time_text = f"模式起报时间：{model_init_time}（北京时间；数据上线时间不可用）"
            else:
                model_time_text = "模型数据时间：暂时无法读取（元数据接口不可用）"
            # 起报时间已由上方模型数据时间字段说明，不再重复追加“| 模式起报”。
            results = {}
            directions_to_query = (("morning", "evening") if requested_direction == "both" else (requested_direction,))
            for direction_index, direction_key in enumerate(directions_to_query):
                base_progress = 3 if direction_index == 0 else 51
                self._set_main_progress(base_progress, ("正在计算朝霞路径……" if direction_key == "morning" else "朝霞完成，正在计算晚霞路径……"))
                if direction_key == "morning":
                    event_dt, azimuth = find_sunrise(data["date"], data["utc_offset"], data["lat"], data["lon"])
                    direction_name = "朝霞"
                else:
                    event_dt, azimuth = find_sunset(data["date"], data["utc_offset"], data["lat"], data["lon"])
                    direction_name = "晚霞"
                # 朝霞与晚霞各自读取参数，互不影响。
                cloud_base_key = f"{direction_key}_cloud_base_km"
                aod_key = f"{direction_key}_aod"
                cloud_base_km = parse_float(self.vars[cloud_base_key].get(), f"{direction_name}云底高度手动值/回退值")
                if not 0.1 <= cloud_base_km <= 15.0:
                    raise ValueError(f"{direction_name}云底绝对高度应在 0.1–15 km 之间，请以海拔绝对高度输入。")
                aod_source = self.vars.get("aod_source")
                aod_source = aod_source.get() if aod_source is not None else "CAMS"
                aod_text = self.vars[aod_key].get().strip() if aod_source == "手动输入" else ""
                if aod_source == "手动输入" and not aod_text:
                    raise ValueError(f"{direction_name}选择手动 AOD，但尚未输入数值。")
                manual_aod = parse_float(aod_text, f"{direction_name} AOD") if aod_text else None
                if manual_aod is not None and manual_aod < 0:
                    raise ValueError(f"{direction_name} AOD 不能小于 0。")
                if event_dt is None:
                    results[direction_key] = {"summary": f"{direction_name}：该日期/纬度无法定位日出日落。", "details": "无太阳事件数据。"}
                    continue
                event_utc = (event_dt - timedelta(hours=data["utc_offset"])).replace(tzinfo=None)
                rainbow_skip = self.__dict__.get("skip_rainbow_single_var")
                skip_rainbow = getattr(self, "skip_rainbow_for_overview", False) or (
                    rainbow_skip is not None and rainbow_skip.get())
                self._pressure_profile_direction = direction_key if skip_rainbow else None
                # 先用 0–200 km 粗采样剖面估算理论范围，再按最大几何深入距离扩展。
                coarse_distances = [0, 25, 50, 100, 150, 200]
                coarse_coords = [destination_point(data["lat"], data["lon"], azimuth, d) for d in coarse_distances]
                self._set_main_progress(base_progress + 7, f"{direction_name}：获取初始云层剖面……")
                try:
                    coarse_profiles = self._fetch_cloud_base_profiles(coarse_coords, coarse_distances, event_utc, model_id,
                                                                          local_ground_elevation_m=data.get("elevation_m"))["samples"]
                except Exception as exc:
                    coarse_profiles = [{"distance_km": d, "estimated_base_km": None, "status": f"剖面失败：{exc}", "levels": []} for d in coarse_distances]
                self._set_main_progress(base_progress + 13, f"{direction_name}：获取气溶胶数据……")
                try:
                    coarse_aod = self._fetch_selected_aod_path(coarse_coords, coarse_distances, event_utc, aod_source)["samples"]
                except Exception:
                    coarse_aod = [{"distance_km": d, "aod": None} for d in coarse_distances]
                aod_map = {x["distance_km"]: x.get("aod") for x in coarse_aod}
                reaches = []
                for profile in coarse_profiles:
                    base = profile.get("estimated_base_km") if cloud_base_mode == "自动剖面推算" else cloud_base_km
                    if base is None:
                        base = cloud_base_km
                    aod = manual_aod if manual_aod is not None else aod_map.get(profile["distance_km"])
                    eq = aerosol_equivalent_height_km(aod, 0.5) if aod is not None else 0.0
                    effective_base = max(0.0, base - (eq or 0.0))
                    reaches.append(math.sqrt(8.0 * 6371.0088 * effective_base) if effective_base > 0 else 0.0)
                max_reach = max(reaches) if reaches else 0.0
                # 至少到 200 km；按 50 km 步长向外扩展，并给最远理论范围预留约 100 km 的采样缓冲。
                source_scan_target = 1.3 * max_reach
                sample_limit = max(200, int(math.ceil(max(max_reach + 100.0, source_scan_target) / 50.0) * 50))
                distances = [0, 25, 50, 100, 150, 200]
                distances.extend(range(250, sample_limit + 1, 50))
                if _CASE_REQUEST_CONTEXT and _CASE_REQUEST_CONTEXT.get('satellite_extra_distances'):
                    distances.extend(float(d) for d in _CASE_REQUEST_CONTEXT['satellite_extra_distances'] if 0<=float(d)<=sample_limit)
                distances = sorted(set(d for d in distances if d <= sample_limit))
                coords = [destination_point(data["lat"], data["lon"], azimuth, d) for d in distances]

                # 每个纵向距离截面采样 9 点：中心点、垂直光路方向左右各 12/25/40 km，
                # 以及沿光路方向前后各 12 km。这样既保留局地空间均值，也能估算低云横向覆盖，
                # 避免把单个纵向采样点简单等同于“连续云墙”。
                area_coords_by_center = []
                cross_offsets_by_center = []
                for center_lat, center_lon in coords:
                    offsets = [None, -40.0, -25.0, -12.0, 12.0, 25.0, 40.0, None, None]
                    neighborhood = [(center_lat, center_lon)]
                    for off in offsets[1:7]:
                        bearing = (azimuth + (90.0 if off > 0 else -90.0)) % 360
                        neighborhood.append(destination_point(center_lat, center_lon, bearing, abs(off)))
                    neighborhood.append(destination_point(center_lat, center_lon, azimuth, 12.0))
                    neighborhood.append(destination_point(center_lat, center_lon, (azimuth + 180.0) % 360, 12.0))
                    area_coords_by_center.append(neighborhood)
                    cross_offsets_by_center.append(offsets)
                query_coords = [pt for group in area_coords_by_center for pt in group]
                self._set_main_progress(base_progress + 22, f"{direction_name}：请求沿线天气采样（{len(query_coords)} 个空间点）……")
                raw_locations = self._fetch_weather_locations(query_coords, model_id)
                self._set_main_progress(base_progress + 34, f"{direction_name}：整理沿线云量与天气数据……")
                cloud_keys = ("cloud_cover", "cloud_cover_low", "cloud_cover_mid", "cloud_cover_high",
                              "visibility", "wind_speed_10m", "precipitation_probability", "precipitation", "wind_gusts_10m")
                samples, raw_details = [], []
                for dist, coord, neighborhood, cross_offsets, locs in zip(distances, coords, area_coords_by_center, cross_offsets_by_center,
                                                          [raw_locations[i:i+len(area_coords_by_center[0])] for i in range(0, len(raw_locations), len(area_coords_by_center[0]))]):
                    records = []
                    for rec_idx, (subcoord, loc) in enumerate(zip(neighborhood, locs)):
                        hourly = loc.get("hourly", {})
                        times = hourly.get("time", [])
                        if not times:
                            continue
                        idx = min(range(len(times)), key=lambda i: abs((datetime.fromisoformat(times[i]) - event_utc).total_seconds()))
                        valid_dt = datetime.fromisoformat(times[idx])
                        gap_seconds = abs((valid_dt - event_utc).total_seconds())
                        if gap_seconds > 5400:
                            # 把时间窗写进错误提示，便于区分历史数据窗不足、时区偏移和接口缺数。
                            first_time = times[0] if times else "无"
                            last_time = times[-1] if times else "无"
                            raise ValueError(
                                f"{direction_name} {dist} km 采样点没有接近事件时刻的预报数据。\n"
                                f"目标时刻：{event_utc:%Y-%m-%d %H:%M} UTC；"
                                f"接口时间范围：{first_time} 至 {last_time}；"
                                f"最近数据相差 {gap_seconds / 3600:.1f} 小时。\n"
                                f"本版已请求过去 36 小时数据；如果仍出现此提示，请检查所选日期、系统时间和接口返回的时区/时间范围。"
                            )
                        record = {"lat": subcoord[0], "lon": subcoord[1], "time": times[idx],
                                  "cross_track_offset_km": cross_offsets[rec_idx]}
                        for key in cloud_keys:
                            series = hourly.get(key, [])
                            val = series[idx] if idx < len(series) else None
                            record[key] = val if isinstance(val, (int, float)) and math.isfinite(val) else None
                        dseries = hourly.get("wind_direction_10m", [])
                        record["wind_direction_10m"] = dseries[idx] if idx < len(dseries) and isinstance(dseries[idx], (int, float)) else None
                        records.append(record)
                    if not records:
                        raise ValueError(f"{direction_name} {dist} km 没有可用小时预报。")
                    def avg(k):
                        vals = [r[k] for r in records if r.get(k) is not None]
                        return sum(vals) / len(vals) if vals else None
                    dirs = [r["wind_direction_10m"] for r in records if r.get("wind_direction_10m") is not None]
                    wind_dir = math.degrees(math.atan2(sum(math.sin(math.radians(x)) for x in dirs),
                                                        sum(math.cos(math.radians(x)) for x in dirs))) % 360 if dirs else None
                    transverse_records = [r for r in records if r.get("cross_track_offset_km") is not None]
                    transverse_low = [r.get("cloud_cover_low") for r in transverse_records if r.get("cloud_cover_low") is not None]
                    center_low = records[0].get("cloud_cover_low") if records else None
                    sample = {"distance_km": dist, "lat": coord[0], "lon": coord[1], "time": records[0]["time"],
                              "cloud_cover": avg("cloud_cover"), "cloud_cover_low": avg("cloud_cover_low"),
                              "center_cloud_cover_low": center_low,
                              "cross_track_low_cover": transverse_low,
                              "cross_track_offsets_km": [r.get("cross_track_offset_km") for r in transverse_records],
                              "cross_track_low_ge70_count": sum(v >= 70 for v in transverse_low),
                              "cross_track_low_ge70_fraction": (sum(v >= 70 for v in transverse_low) / len(transverse_low)) if transverse_low else None,
                              "cloud_cover_mid": avg("cloud_cover_mid"), "cloud_cover_high": avg("cloud_cover_high"),
                              "visibility_m": avg("visibility"), "wind_ms": avg("wind_speed_10m"),
                              "precipitation_probability": avg("precipitation_probability"), "precipitation": avg("precipitation"),
                              "wind_direction": wind_dir, "wind_gusts": avg("wind_gusts_10m"),
                              "area_radius_km": 15, "area_sample_count": len(records)}
                    samples.append(sample)
                    raw_details.append({"distance_km": dist, "center": coord, "records": records, "mean": sample})

                # 若初始极限云距内未识别到可判读晴空间隔，则沿太阳方向补扫至600 km。
                # 该扩展扫描仅用于云洞距离修正，不把远端云底/AOD纳入本地几何上限。
                # Apply manual cloud edits before deciding whether the 600-km extension is necessary.
                _manual_overrides = (_CASE_REQUEST_CONTEXT or {}).get('cloud_overrides') or []
                apply_overrides(samples, _manual_overrides)
                initial_boundaries = estimate_path_cloud_boundaries(samples, max_reach)
                extended_scan_complete = False
                if not (initial_boundaries.get("clear_gaps") or []):
                    extra_distances = [d for d in range(250, 601, 50) if d not in set(distances)]
                    if extra_distances:
                        extra_coords = [destination_point(data["lat"], data["lon"], azimuth, d) for d in extra_distances]
                        # Remote clear-gap diagnostics need centerline cloud fields;
                        # do not request nine broad-area points at every distant km.
                        extra_groups = [[coord] for coord in extra_coords]
                        extra_query_coords = [pt for group in extra_groups for pt in group]
                        self._set_main_progress(base_progress + 36, f"{direction_name}：初始范围未识别云洞，扩展扫描至600 km……")
                        extra_locations = self._fetch_weather_locations(extra_query_coords, model_id)
                        group_size = len(extra_groups[0]) if extra_groups else 0
                        for dist, coord, group, locs in zip(extra_distances, extra_coords, extra_groups,
                                [extra_locations[i:i+group_size] for i in range(0, len(extra_locations), group_size)]):
                            records = []
                            for rec_idx, (subcoord, loc) in enumerate(zip(group, locs)):
                                hourly = loc.get("hourly", {})
                                times = hourly.get("time", [])
                                if not times:
                                    continue
                                idx = min(range(len(times)), key=lambda i: abs((datetime.fromisoformat(times[i])-event_utc).total_seconds()))
                                valid_dt = datetime.fromisoformat(times[idx])
                                if abs((valid_dt-event_utc).total_seconds()) > 5400:
                                    continue
                                rec = {"lat": subcoord[0], "lon": subcoord[1], "time": times[idx],
                                       "cross_track_offset_km": (None if rec_idx == 0 or rec_idx >= 7 else (-40,-25,-12,12,25,40)[rec_idx-1])}
                                for key in cloud_keys:
                                    series = hourly.get(key, [])
                                    val = series[idx] if idx < len(series) else None
                                    rec[key] = val if isinstance(val,(int,float)) and math.isfinite(val) else None
                                dseries = hourly.get("wind_direction_10m", [])
                                rec["wind_direction_10m"] = dseries[idx] if idx < len(dseries) and isinstance(dseries[idx],(int,float)) else None
                                records.append(rec)
                            if not records:
                                continue
                            def extra_avg(key):
                                vals=[r[key] for r in records if r.get(key) is not None]
                                return sum(vals)/len(vals) if vals else None
                            cross=[r.get("cloud_cover_low") for r in records if r.get("cross_track_offset_km") is not None and r.get("cloud_cover_low") is not None]
                            center_low=records[0].get("cloud_cover_low")
                            wind_dirs=[r["wind_direction_10m"] for r in records if isinstance(r.get("wind_direction_10m"),(int,float))]
                            wind_dir=(math.degrees(math.atan2(sum(math.sin(math.radians(x)) for x in wind_dirs),sum(math.cos(math.radians(x)) for x in wind_dirs)))%360) if wind_dirs else None
                            samples.append({"distance_km":dist,"lat":coord[0],"lon":coord[1],"time":records[0]["time"],
                                "cloud_cover":extra_avg("cloud_cover"),"cloud_cover_low":extra_avg("cloud_cover_low"),
                                "center_cloud_cover_low":center_low,"cross_track_low_cover":cross,
                                "cross_track_offsets_km":[r.get("cross_track_offset_km") for r in records if r.get("cross_track_offset_km") is not None],
                                "cross_track_low_ge70_count":sum(v>=70 for v in cross),
                                "cross_track_low_ge70_fraction":sum(v>=70 for v in cross)/len(cross) if cross else None,
                                "cloud_cover_mid":extra_avg("cloud_cover_mid"),"cloud_cover_high":extra_avg("cloud_cover_high"),
                                "visibility_m":extra_avg("visibility"),"wind_ms":extra_avg("wind_speed_10m"),
                                "precipitation_probability":extra_avg("precipitation_probability"),"precipitation":extra_avg("precipitation"),
                                "wind_direction":wind_dir,"wind_gusts":extra_avg("wind_gusts_10m"),
                                "area_radius_km":15,"area_sample_count":len(records)})
                            raw_details.append({"distance_km":dist,"center":coord,"records":records,"mean":samples[-1]})
                    # 仅当0–600 km范围的数据完整覆盖时，后续才允许“无云洞直接归零”。
                    extended_scan_complete = (len([r for r in samples if 0 <= float(r.get("distance_km",-1)) <= 600 and
                        all(isinstance(r.get(k),(int,float)) for k in ("cloud_cover_low","cloud_cover_mid","cloud_cover_high"))]) >= 8 and
                        max((float(r.get("distance_km",0)) for r in samples if all(isinstance(r.get(k),(int,float)) for k in ("cloud_cover_low","cloud_cover_mid","cloud_cover_high"))),default=0) >= 599)
                else:
                    extended_scan_complete = False

                # Newly fetched extended samples must receive the same override before all scoring.
                apply_overrides(samples, _manual_overrides)
                # 后台多模概览跳过彩虹专用采样与计算；单次单模式保持原逻辑。
                if skip_rainbow:
                    rainbow_result = {}
                else:
                    self._set_main_progress(base_progress + 37, f"{direction_name}：估算反太阳方向彩虹条件……")
                    try:
                        if _CASE_REQUEST_CONTEXT and _CASE_REQUEST_CONTEXT.get("mode") == "replay":
                            _CASE_REQUEST_CONTEXT["saved_rainbow"] = (
                                _CASE_REQUEST_CONTEXT.get("saved_rainbows") or {}).get(direction_key)
                        rainbow_result = self._estimate_rainbow_opportunity(
                            data["lat"], data["lon"], azimuth, event_utc, model_id,
                            minute_range=self._rainbow_window(direction_key))
                        self.rainbow_only_result = rainbow_result
                        self.rainbow_only_metadata = {'utc_offset': data['utc_offset'], 'date': str(data['date'])}
                        self.after(0, lambda r=rainbow_result: self._update_rainbow_summary(r))
                    except Exception as rainbow_exc:
                        rainbow_result = {"score": None, "label": "暂不可估", "distance_km": None,
                                          "precip_probability": None, "precipitation": None,
                                          "note": f"反太阳方向降水数据不可用：{rainbow_exc}"}

                self._set_main_progress(base_progress + 39, f"{direction_name}：细化气溶胶路径……")
                try:
                    aod_result = self._fetch_selected_aod_path(coords, distances, event_utc, aod_source)
                    aod_samples = aod_result["samples"]
                    aod_weighted = aod_result["weighted_aod"]
                    aod_time = aod_result.get("valid_time")
                except Exception as exc:
                    
                    aod_samples = [{"distance_km": d, "aod": None} for d in distances]
                    aod_weighted, aod_time = None, None
                    aod_error = str(exc)
                else:
                    aod_error = ""
                if manual_aod is not None:
                    effective_aod = manual_aod
                else:
                    effective_aod = aod_weighted
                self.aod_path_values = aod_samples
                self.web_aod_value = aod_weighted
                self.web_aod_valid_time = aod_time
                self._set_main_progress(base_progress + 44, f"{direction_name}：细化云底剖面并计算评分……")
                try:
                    profile_result = self._fetch_cloud_base_profiles(coords, distances, event_utc, model_id,
                                                                          local_ground_elevation_m=data.get("elevation_m"))
                    profiles = profile_result["samples"]
                except Exception as profile_exc:
                    profiles = [{"distance_km": d, "estimated_base_km": None,
                                 "status": f"剖面获取失败：{profile_exc}", "levels": []}
                                for d in distances]
                # Unified EC/GFS OM horizontal calibration is performed HERE,
                # before the original geometry, inference, and scoring pipeline.
                # No new OM-only probability/color multipliers are introduced.
                from burning_sky.spatial_pipeline import calibrate_path_samples
                _spatial_calibration = calibrate_path_samples(
                    samples, profiles, manual=bool(_manual_overrides), model_id=model_id)
                raw_profiles_before_reconstruction = copy.deepcopy(profiles)
                _vertical_aod = {"status":"未启用", "factor":1.0}
                if aod_source == "CAMS（垂直分布）":
                    from burning_sky.aod_vertical_experiment import estimate_vertical_color_factor
                    _vertical_aod = estimate_vertical_color_factor(raw_profiles_before_reconstruction, effective_aod)

                # Experimental cloud-height reconstruction: complete only missing layer
                # evidence; keep provenance for the user-facing diagnostic.
                try:
                    from burning_sky.cloud_height_reconstruction import reconstruct as _reconstruct_cloud_heights
                    _cloud_height_sources = _reconstruct_cloud_heights(profiles, samples)
                except Exception as _reconstruct_exc:
                    _cloud_height_sources = {"error":str(_reconstruct_exc),"counts":{},"percentages":{}}
                # Keep rendered pressure section and spherical ray tracing aligned
                # with the edited cloud corridor, without any additional API call.
                apply_overrides_to_profiles(profiles, samples, _manual_overrides)
                elevation_filter_result = apply_high_elevation_nearby_low_cloud_filter(
                    samples, profiles, data.get("elevation_m", 0.0), radius_km=80.0)
                geometry = analyze_cloud_base_geometry(
                    samples, profiles, aod_samples, data["date"], data["utc_offset"], data["lat"], data["lon"],
                    cloud_base_mode, cloud_base_km, manual_aod=manual_aod,
                    weighted_aod=effective_aod, scale_height_km=0.5,
                    event_type="sunrise" if direction_key == "morning" else "sunset",
                    ground_elevation_m=data.get("elevation_m", 0.0))
                local_profile = next((p for p in profiles if abs(float(p.get("distance_km", 999999))) < 0.01), None)
                local_low_above_ground = has_local_low_cloud_above_ground(local_profile.get("levels") if local_profile else None)
                inferred_cloud_height_sources = _cloud_height_sources
                inferred = infer_from_cloud_path(samples, effective_aod,
                                                 local_low_cloud_above_ground=local_low_above_ground)
                inferred["cloud_height_reconstruction"] = inferred_cloud_height_sources
                inferred["spatial_calibration"] = _spatial_calibration
                farthest = geometry["farthest"]
                local_geometry = next((r for r in geometry.get("rows", []) if r.get("distance_km") == 0), None)
                local_reach = local_geometry.get("reach_km") if local_geometry else None
                if not isinstance(local_reach, (int, float)):
                    local_reach = max_reach if max_reach > 0 else None
                # Compute the INITIAL target-cloud boundary before planning the
                # dynamic solar-source horizon.  The full boundaries are
                # recomputed after remote weather/profile extension below.
                # Previously `boundaries` was first assigned after this planner,
                # causing UnboundLocalError in both morning and evening forecasts.
                boundaries = estimate_path_cloud_boundaries(samples, local_reach)
                # Target reach decides which clouds matter. The source distance
                # is computed independently from each minute's actual Sun and
                # every candidate cloud-bottom / front target. Longer than 700km
                # if the Sun is low; never bless a short cloud sample corridor.
                from burning_sky.sky_six import dynamic_solar_source_horizon
                _source_plan=dynamic_solar_source_horizon(
                    profiles,event_dt,data['utc_offset'],data['lat'],data['lon'],
                    direction_key,float(local_reach or 0.),
                    target_limit_km=boundaries.get('fire_cloud_range_km'),min_scan_km=700.,extension_factor=1.3)
                _required_end=_source_plan['required_source_km']
                inferred['dynamic_source_horizon']=_source_plan
                # Fetch any missing 50km pressure-layer nodes to this horizon.
                for _extension_round in range(3):
                    _actual_end = max((float(p.get('distance_km', 0)) for p in profiles if p.get('levels')), default=0.0)
                    if _required_end <= _actual_end + 0.01:
                        break
                    _new_end = int(math.ceil((_required_end + 0.01) / 50.0) * 50)
                    _missing_distances = [d for d in range(250, _new_end + 1, 50)
                                          if d not in {int(x) for x in distances}]
                    if not _missing_distances:
                        # Missing level data inside the nominal sampled range;
                        # preserve the unresolved-data result instead of inventing coverage.
                        break
                    _extra_coords = [destination_point(data['lat'], data['lon'], azimuth, d)
                                     for d in _missing_distances]
                    # Existing 600-km gap scan already fetched some distant
                    # weather centers. Request only unobserved centers, while
                    # obtaining pressure profiles at ALL required distances.
                    _sampled_weather_distances = {int(float(x.get('distance_km',-1))) for x in samples}
                    _weather_distances = [d for d in _missing_distances if d not in _sampled_weather_distances]
                    _weather_coords = [destination_point(data['lat'], data['lon'], azimuth, d)
                                       for d in _weather_distances]
                    _extra_groups = [[coord] for coord in _weather_coords]
                    self._set_main_progress(base_progress + 44,
                        f'{direction_name}：补齐严格光路上游剖面至 {_new_end} km……')
                    try:
                        _extra_weather = (self._fetch_weather_locations(_weather_coords, model_id)
                                          if _weather_coords else [])
                        # Extended profiles start at 250+ km: the first point
                        # is NOT the user's observation site. Do not inject the
                        # user's elevation into that remote cloud-height datum.
                        _extra_profile_result = self._fetch_cloud_base_profiles(
                            _extra_coords, _missing_distances, event_utc, model_id,
                            local_ground_elevation_m=None)
                        _extra_profiles = _extra_profile_result['samples']
                        # Weather cloud fields are needed for the ray-trace target mask,
                        # not just pressure levels; build exactly the same 9-point mean.
                        for _dist, _coord, _group, _chunk in zip(
                                _weather_distances, _weather_coords, _extra_groups,
                                [[loc] for loc in _extra_weather]):
                            _records = []
                            for _index, (_subcoord, _loc) in enumerate(zip(_group, _chunk)):
                                _hourly = _loc.get('hourly', {})
                                _times = _hourly.get('time', [])
                                if not _times:
                                    continue
                                _idx = min(range(len(_times)), key=lambda i:
                                    abs((datetime.fromisoformat(_times[i]) - event_utc).total_seconds()))
                                if abs((datetime.fromisoformat(_times[_idx]) - event_utc).total_seconds()) > 5400:
                                    continue
                                _rec = {'lat':_subcoord[0], 'lon':_subcoord[1],
                                        'time':_times[_idx],
                                        'cross_track_offset_km':(None if _index == 0 or _index >= 7 else
                                            (-40.0,-25.0,-12.0,12.0,25.0,40.0)[_index-1])}
                                for _key in cloud_keys:
                                    _series = _hourly.get(_key, [])
                                    _value = _series[_idx] if _idx < len(_series) else None
                                    _rec[_key] = _value if isinstance(_value, (int,float)) and math.isfinite(_value) else None
                                _wind = _hourly.get('wind_direction_10m', [])
                                _rec['wind_direction_10m'] = _wind[_idx] if _idx < len(_wind) and isinstance(_wind[_idx], (int,float)) else None
                                _records.append(_rec)
                            if not _records:
                                raise ValueError(f'{_dist} km 缺少有效小时数据')
                            def _mean(key):
                                vals = [r[key] for r in _records if r.get(key) is not None]
                                return sum(vals)/len(vals) if vals else None
                            _cross = [r['cloud_cover_low'] for r in _records
                                      if r.get('cross_track_offset_km') is not None and r.get('cloud_cover_low') is not None]
                            _wind_dirs = [r['wind_direction_10m'] for r in _records
                                          if isinstance(r.get('wind_direction_10m'), (int,float))]
                            _wind_dir = (math.degrees(math.atan2(
                                sum(math.sin(math.radians(v)) for v in _wind_dirs),
                                sum(math.cos(math.radians(v)) for v in _wind_dirs)))%360) if _wind_dirs else None
                            _sample = {'distance_km':_dist,'lat':_coord[0],'lon':_coord[1],
                                'time':_records[0]['time'],'cloud_cover':_mean('cloud_cover'),
                                'cloud_cover_low':_mean('cloud_cover_low'),
                                'cloud_cover_mid':_mean('cloud_cover_mid'),
                                'cloud_cover_high':_mean('cloud_cover_high'),
                                'visibility_m':_mean('visibility'), 'wind_ms':_mean('wind_speed_10m'),
                                'precipitation_probability':_mean('precipitation_probability'),
                                'precipitation':_mean('precipitation'),
                                'wind_gusts':_mean('wind_gusts_10m'), 'wind_direction':_wind_dir,
                                'center_cloud_cover_low':_records[0].get('cloud_cover_low'),
                                'cross_track_low_cover':_cross,
                                'cross_track_offsets_km':[r['cross_track_offset_km'] for r in _records if r.get('cross_track_offset_km') is not None],
                                'cross_track_low_ge70_count':sum(v>=70 for v in _cross),
                                'cross_track_low_ge70_fraction':sum(v>=70 for v in _cross)/len(_cross) if _cross else None,
                                'area_radius_km':(15 if len(_records)>1 else 0),'area_sample_count':len(_records)}
                            samples.append(_sample)
                            raw_details.append({'distance_km':_dist,'center':_coord,
                                                'records':_records,'mean':_sample})
                        profiles.extend(_extra_profiles)
                        coords.extend(_extra_coords)
                        distances.extend(_missing_distances)
                        apply_overrides(samples, _manual_overrides)
                        try:
                            from burning_sky.cloud_height_reconstruction import reconstruct as _reconstruct_cloud_heights
                            _cloud_height_sources = _reconstruct_cloud_heights(profiles, samples)
                        except Exception:
                            pass
                        apply_overrides_to_profiles(profiles, samples, _manual_overrides)
                        elevation_filter_result = apply_high_elevation_nearby_low_cloud_filter(
                            samples, profiles, data.get('elevation_m',0.0), radius_km=80.0)
                        geometry = analyze_cloud_base_geometry(
                            samples, profiles, aod_samples, data['date'], data['utc_offset'],
                            data['lat'], data['lon'], cloud_base_mode, cloud_base_km,
                            manual_aod=manual_aod, weighted_aod=effective_aod, scale_height_km=0.5,
                            event_type='sunrise' if direction_key=='morning' else 'sunset',
                            ground_elevation_m=data.get('elevation_m',0.0))
                        local_geometry = next((r for r in geometry.get('rows', [])
                                               if r.get('distance_km') == 0), None)
                        local_reach = (local_geometry.get('reach_km') if local_geometry else None) or max_reach
                    except Exception as _extension_error:
                        # This is a real data failure; strict verification will report
                        # unresolved_data if profile coverage remains incomplete.
                        print(f'[STRICT CORRIDOR EXTENSION] {_extension_error}', flush=True)
                        break
                samples.sort(key=lambda x: float(x.get('distance_km',0)))
                profiles.sort(key=lambda x: float(x.get('distance_km',0)))
                # Reapply the per-layer OM/native guard after 700-km upstream
                # extensions.  It is idempotent: the saved original API layer
                # remains the reference and no additional HTTP requests occur.
                _spatial_calibration = calibrate_path_samples(
                    samples, profiles, manual=bool(_manual_overrides), model_id=model_id)
                inferred['spatial_calibration'] = _spatial_calibration
                boundaries = estimate_path_cloud_boundaries(samples, local_reach)
                # Preserve sampled physical clear intervals separately from verified illumination.
                # Never feed these diagnostic gaps back into geometric scoring.
                boundaries['observed_clear_gaps'] = [dict(g) for g in (boundaries.get('clear_gaps') or [])]
                boundaries['observed_clear_gap_count'] = len(boundaries['observed_clear_gaps'])
                # Cloud-hole decision order: direct clear-gap quick screen first;
                # if none exists, spherical ray tracing is the sole geometric fallback.
                cloud_hole_search = staged_cloud_hole_search(samples, local_reach)
                search_stage = cloud_hole_search.get("stage")
                inferred["quick_screen_diagnostic"] = {"stage":search_stage,"candidate_gaps":list(cloud_hole_search.get("gaps") or []),"note":"仅供诊断；不作为受光证据"}
                _ray_debug = None
                _adaptive = {'status':'unresolved_data','verified_minutes':[], 'verified_ray_traces':[]}
                _profile_end = max((float(p.get('distance_km',0)) for p in profiles if p.get('levels')),default=0.)
                _source_check_km = _required_end
                if True:  # TRACE_PRIMARY: quick screen is diagnostic only; never bypass ray tracing
                    try:
                        from burning_sky.spherical_raytrace import scan_window as _spherical_scan, render_schematic_map as _render_spherical_map, equivalent_gaps as _equivalent_gaps
                        _target_base = float(local_geometry.get("cloud_base_km") or cloud_base_km) if local_geometry else float(cloud_base_km)
                        from burning_sky.sky_six import multi_target_profile as _multi_target_profile
                        _multi_ray = _multi_target_profile(samples, profiles, event_dt,
                            data["utc_offset"], data["lat"], data["lon"],
                            direction=direction_key,
                            target_limit_km=boundaries.get("fire_cloud_range_km") or 100.)
                        inferred["multi_target_raytrace_summary"] = {
                            "targets_checked":len(_multi_ray["targets"]),
                            "targets_with_clear_sampled_path":_multi_ray["clear_count"],
                            "target_limit_km":_multi_ray["target_limit_km"],
                            "note":_multi_ray["note"]}
                        _ray_debug = _spherical_scan(samples, _target_base, event_dt, data["utc_offset"],
                                                     data["lat"], data["lon"], before_minutes=30,
                                                     after_minutes=30, max_distance_km=None,
                                                     profiles=profiles, direction=direction_key)
                        _debug_dir = os.path.join(os.getcwd(), "debug_logs")
                        os.makedirs(_debug_dir, exist_ok=True)
                        _stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                        _json_path = os.path.join(_debug_dir, f"spherical_raytrace_{direction_key}_{_stamp}.json")
                        _ray_debug["multi_target_diagnostic"] = _multi_ray
                        with open(_json_path, "w", encoding="utf-8") as _jf:
                            json.dump(_ray_debug, _jf, ensure_ascii=False, indent=2)
                        _png_path = os.path.join(_debug_dir, f"spherical_raytrace_map_{direction_key}_{_stamp}.png")
                        _render_spherical_map(_ray_debug, _png_path)
                        inferred["spherical_raytrace_debug_json"] = _json_path
                        inferred["spherical_raytrace_debug_map"] = _png_path
                        _clear_windows = _ray_debug.get("candidate_clear_windows") or []
                        _statuses = [r.get("status") for r in _ray_debug.get("results", [])]
                        from burning_sky.sky_six import adaptive_equivalent_gaps
                        # Auto-resample where the actual minute solar bearing
                        # leaves the event-axis corridor. This must query NEW
                        # pressure levels; extrapolating the old line would
                        # recreate the bug reported by the user.
                        from burning_sky.sky_six import (plan_off_axis_rays,
                            materialize_off_axis_rays)
                        _off_axis_profiles = {}
                        _off_axis_diag = {'state':'no_missing_rays','new_locations':0,
                                          'measured_rays':0,'failed_batches':[]}
                        try:
                            _required = _source_check_km
                            _plan = plan_off_axis_rays(profiles,event_dt,data['utc_offset'],
                                data['lat'],data['lon'],direction_key,float(local_reach or 0),
                                boundaries.get('fire_cloud_range_km'),source_scan_km=_required)
                            _extra_pts = _plan['coordinates']
                            _off_axis_diag.update({'state':'supplement_requested' if _extra_pts else 'original_axis_covers',
                                'new_locations':len(_extra_pts),'planned_rays':len(_plan['rays'])})
                            if _extra_pts:
                                _new_profiles = []
                                # 20 positions/request keeps pressure-level URLs modest.
                                # request_json uses its existing URL cache. On API 429,
                                # stop requesting more and leave missing beams unknown.
                                for _i in range(0,len(_extra_pts),20):
                                    _batch=_extra_pts[_i:_i+20]
                                    self._set_main_progress(base_progress+45,
                                        f'{direction_name}：补采真实太阳方位剖面 {_i+len(_batch)}/{len(_extra_pts)} 点……')
                                    try:
                                        _sub=self._fetch_cloud_base_profiles(_batch,
                                            list(range(len(_batch))),event_utc,model_id,
                                            local_ground_elevation_m=None)['samples']
                                        if len(_sub)!=len(_batch):
                                            raise ValueError('补采样返回的点数不匹配')
                                        _new_profiles.extend(_sub)
                                    except Exception as _rs_exc:
                                        _off_axis_diag['failed_batches'].append({
                                            'start':_i,'size':len(_batch),'error':str(_rs_exc)})
                                        _new_profiles.extend([{'levels':[]} for _ in _batch])
                                        if '429' in str(_rs_exc) or 'limit' in str(_rs_exc).lower():
                                            _new_profiles.extend([{'levels':[]} for _ in _extra_pts[_i+len(_batch):]])
                                            break
                                _off_axis_profiles=materialize_off_axis_rays(_plan,_new_profiles)
                                _off_axis_diag['measured_rays']=sum(bool(x) for x in _off_axis_profiles.values())
                                _off_axis_diag['state']='fetched' if not _off_axis_diag['failed_batches'] else 'partial_unverified'
                        except Exception as _plan_exc:
                            _off_axis_diag={'state':'resampling_failed','error':str(_plan_exc)}
                        inferred['off_axis_resampling']=_off_axis_diag
                        _adaptive = adaptive_equivalent_gaps(profiles, event_dt, data['utc_offset'],
                            data['lat'], data['lon'], direction_key, float(local_reach or 0),
                            extension_factor=1.3,
                            target_limit_km=boundaries.get('fire_cloud_range_km'),
                            # _source_check_km is already rounded to the provider
                            # grid. Passing it as min_scan_km would round it a
                            # second time (e.g. 900 -> 950) and reject rays that
                            # were correctly sampled only to 900 km. Let the
                            # validator recompute the same dynamic horizon from
                            # the same final profiles, using the common 700-km
                            # planning floor.
                            off_axis_ray_profiles=_off_axis_profiles,
                            use_horizontal_fusion=not bool(_manual_overrides))
                        _ray_debug['adaptive_equivalent'] = _adaptive
                        # Adaptive candidate targets are not cloud holes. Never promote them to clear_gaps.
                        # A ray must be traced from a LOCAL target, with upstream evidence beyond
                        # the geometric reach; otherwise the result is unresolved, not clear.
                        _equiv = []
                        inferred['adaptive_target_candidates'] = _adaptive.get('gaps', [])
                        inferred['verified_primary_ray_traces'] = _adaptive.get('verified_ray_traces', [])
                        inferred['verified_bottom_sample_traces'] = _adaptive.get('verified_target_bottom_points', [])
                        inferred['stacked_target_diagnostic'] = _adaptive.get('stacked_target_diagnostic', {})
                        inferred['verified_sunward_face_traces'] = [r for r in (_adaptive.get('verified_ray_traces') or [])
                            if r.get('status') == 'verified_sunward_face_full_sampled_corridor']
                        inferred['verified_sunward_face_bands'] = _adaptive.get('verified_target_bands', [])
                        inferred['strict_primary_path_diagnostic'] = {
                            'method_version':'DYNAMIC_SOLAR_CLOUD_EXIT_AUTO_RESAMPLE_V2',
                            'status':_adaptive.get('status'),
                            'verified_minutes':_adaptive.get('verified_minutes',[]),
                            'required_profile_km':_adaptive.get('required_profile_km'),
                            'available_profile_km':_adaptive.get('available_profile_km'),
                            'target_limit_km':_adaptive.get('target_limit_km'),
                            'off_axis_rays_measured':_adaptive.get('off_axis_rays_measured'),
                            'off_axis_rays_missing':_adaptive.get('off_axis_rays_missing'),
                            'earth_occluded_face_count':_adaptive.get('earth_occluded_face_count',0),
                            'earth_occluded_face_examples':_adaptive.get('earth_occluded_face_examples',[]),
                            'horizontal_ray_checks':_adaptive.get('horizontal_ray_checks',0),
                            'horizontal_evaluated_nodes':_adaptive.get('horizontal_evaluated_nodes',0),
                            'horizontal_conflict_count':_adaptive.get('horizontal_conflict_count',0),
                            'horizontal_target_conflict_count':_adaptive.get('horizontal_target_conflict_count',0),
                            'horizontal_fusion_enabled':_adaptive.get('horizontal_fusion_enabled',False),
                            'horizontal_conflict_unresolved_minutes':_adaptive.get('horizontal_conflict_unresolved_minutes',[]),
                            'horizontal_conflict_examples':_adaptive.get('horizontal_conflict_examples',[]),
                            'stacked_target_diagnostic':_adaptive.get('stacked_target_diagnostic',{}),
                            'note':_adaptive.get('note')}

                        _profile_end = max((float(p.get('distance_km', 0)) for p in profiles), default=0.0)
                        _source_check_km = _required_end
                        inferred['upstream_source_check'] = {
                            'method_version':'UPSTREAM_RAY_700_AUTO_RESAMPLE_V2',
                            'required_km': round(_source_check_km, 2),
                            'available_km': round(_profile_end, 2),
                            'status': 'insufficient_cached_profile' if _profile_end < _source_check_km else 'no_verified_local_source',
                            'note': '远端目标受光不能证明本地受光；尚未证实光路来源，不接受等效云洞。'}
                        if _adaptive.get('status') == 'local_targets_verified' and _adaptive.get('illuminated_target_count',0) > 0:
                            search_stage = 'spherical_raytrace_targets_verified'
                            cloud_hole_search.update({'stage':search_stage,'gaps':[],
                                'target_count_verified':_adaptive['illuminated_target_count']})
                            boundaries['clear_gaps'] = []
                            boundaries['clear_gap_count'] = 0
                            boundaries['gap_status'] = 'target_ray_verified'
                            inferred['upstream_source_check']['status']='verified_local_target_corridor'
                            inferred['upstream_source_check']['note'] = (
                                '已逐分钟验证目标云至太阳方向上游采样末端的球面光路；'
                                '末端射线高于云层上界且持续上升。')
                        elif _equiv:
                            search_stage = "spherical_raytrace_clear"
                            _gap = max(_equiv, key=lambda g: g["size_km"])
                            cloud_hole_search.update({"stage": search_stage, "gaps": _equiv,
                                "clear_windows": _clear_windows, "raytrace_status_counts":
                                {k:_statuses.count(k) for k in sorted(set(_statuses))}})
                            boundaries["clear_gaps"] = _equiv
                            boundaries["clear_gap_count"] = len(_equiv)
                            boundaries["clear_gap_start_km"] = _gap["start_km"]
                            boundaries["clear_gap_end_km"] = _gap["end_km"]
                            boundaries["largest_gap_size_km"] = _gap["size_km"]
                            boundaries["farthest_gap_distance_km"] = max(g["end_km"] for g in _equiv)
                            boundaries["farthest_gap_start_km"] = max(_equiv, key=lambda g:g["end_km"])["start_km"]
                            boundaries["gap_status"] = "effective_gap_candidate"
                        else:
                            _has_unresolved = _adaptive['status']=='unresolved_data' or any(r.get("status") == "unresolved_data" for r in _ray_debug.get("results", []))
                            search_stage = "spherical_raytrace_unresolved" if (_has_unresolved or _profile_end < _source_check_km) else "spherical_raytrace_no_clear_path"
                            cloud_hole_search.update({"stage": search_stage, "gaps": [],
                                "clear_windows": [], "raytrace_status_counts":
                                {k:_statuses.count(k) for k in sorted(set(_statuses))}})
                            boundaries["clear_gaps"] = []
                            boundaries["clear_gap_count"] = 0
                            boundaries["clear_gap_start_km"] = None
                            boundaries["clear_gap_end_km"] = None
                            boundaries["largest_gap_size_km"] = 0.0
                            boundaries["farthest_gap_distance_km"] = None
                            boundaries["farthest_gap_start_km"] = None
                            # No candidate from sampled profile; conservative screening, not physical proof.
                            boundaries["gap_status"] = "unknown"
                            inferred.setdefault("score_notes", []).append(
                                "严格球面光线追踪未发现数据完整且无遮挡的有效时刻；路径状态由球面追踪诊断记录，不再触发连续云经验封顶。")
                    except Exception as _ray_exc:
                        search_stage = "spherical_raytrace_error"
                        cloud_hole_search.update({"stage": search_stage, "gaps": []})
                        boundaries["clear_gaps"] = []
                        boundaries["clear_gap_count"] = 0
                        boundaries["gap_status"] = "unknown"
                        inferred["spherical_raytrace_debug_error"] = str(_ray_exc)
                        inferred.setdefault("score_notes", []).append(
                            "球面光线追踪执行失败，未将未知状态当作透光证据；按无有效透光路径保守处理。")
                inferred["cloud_hole_search_stage"] = search_stage
                inferred["cloud_hole_angle_intervals_deg"] = []
                boundaries["cloud_hole_search_stage"] = search_stage
                boundaries["cloud_hole_angle_intervals_deg"] = []
                # The observed clear intervals are the SAME input for native and manual cloud fields.
                # Restore them for the legacy probability score, independently of the
                # spherical target-illumination verdict (which is stored separately).
                _observed_gaps = boundaries.get('observed_clear_gaps') or []
                boundaries['clear_gaps'] = [dict(g) for g in _observed_gaps]
                boundaries['clear_gap_count'] = len(_observed_gaps)
                boundaries['largest_gap_size_km'] = max((float(g.get('size_km',0)) for g in _observed_gaps),default=0.0)
                if _observed_gaps:
                    _biggest = max(_observed_gaps,key=lambda g:float(g.get('size_km',0)))
                    boundaries['clear_gap_start_km'] = _biggest.get('start_km')
                    boundaries['clear_gap_end_km'] = _biggest.get('end_km')
                    boundaries['farthest_gap_distance_km'] = max(float(g.get('end_km',0)) for g in _observed_gaps)
                    boundaries['farthest_gap_start_km'] = max(_observed_gaps,key=lambda g:float(g.get('end_km',0))).get('start_km')
                    boundaries['gap_status'] = 'sampled_clear_gap'
                inferred = apply_path_score_pair(inferred, geometry, boundaries, samples=samples)
                inferred = apply_low_cloud_screen_constraint(inferred, samples=samples, source="online_path",
                                                             max_relevant_distance_km=max_reach,
                                                             local_low_cloud_above_ground=local_low_above_ground)
                inferred = apply_peak_cloud_color(inferred, boundaries, samples)
                inferred = enforce_single_mode_special_verdicts(inferred, geometry, boundaries, samples=samples)
                _uncapped_path_score = float(inferred.get("regular_score", inferred.get("score", 0)) or 0)
                # Keep the established probability scale.  Final geometric gate is
                # applied after target-illumination results have been computed.
                # No secondary beam-coefficient probability multiplier.  The legacy
                # path score already contains cloud-gap/geometry evidence.
                # Legacy height-angle intersection / fallback multiplier is intentionally disabled.
                if elevation_filter_result.get("applied"):
                    inferred.setdefault("score_notes", []).append(
                        "高海拔近场低云过滤：" + elevation_filter_result.get("reason", "已应用") +
                        f"；处理采样点 {elevation_filter_result.get('removed_points', 0)} 个。80 km外低云保留参与原有光路判断。")
                    inferred.setdefault("reasons", []).append(
                        "结果区低云量已按海拔过滤后的采样点重新加权；0–80 km内已确认位于机位以下的低云按0计，80 km外低云仍参与统计。")
                # 不再把“最远中高云采样点”作为独立结论展示，避免与“云边距”混淆。
                cloud_edge_text = '未估算' if boundaries['cloud_edge_distance_km'] is None else f"约 {boundaries['cloud_edge_distance_km']:.0f} km"
                fire_range_text = '未识别' if boundaries['fire_cloud_range_km'] is None else f"约 {boundaries['fire_cloud_range_km']} km"
                all_gaps = boundaries.get('observed_clear_gaps') or []
                search_stage = cloud_hole_search.get('stage')
                gap_ranges = '；'.join(f"{g['start_km']:.0f}–{g['end_km']:.0f} km（{g['size_km']:.0f} km）" for g in all_gaps)
                if search_stage == 'spherical_raytrace_targets_verified':
                    from burning_sky.equivalent_corridor import (summarize_verified_corridors,
                                                                  format_verified_corridors)
                    _corridor_summary = summarize_verified_corridors(_adaptive)
                    inferred['verified_equivalent_corridor'] = _corridor_summary
                    gap_display_label = '严格验证光路的距离投影（非实际云洞宽度）'
                    gap_text = format_verified_corridors(_corridor_summary)
                    _om_gate = inferred.get('strict_primary_path_diagnostic') or {}
                    _cal = inferred.get('spatial_calibration') or {}
                    if _om_gate.get('horizontal_evaluated_nodes',0)>0:
                        gap_text += ('；OM 已进行 %d 次光路节点复核，发现 %d 次水平/垂直冲突（冲突=未验证）' %
                                     (_om_gate['horizontal_evaluated_nodes'],
                                      _om_gate.get('horizontal_conflict_count',0)))
                    elif _cal.get('status') == 'applied':
                        gap_text += '；注意：采样云量已由 OM 校准，但该方向没有完成独立 OM 光路节点复核'
                    elif not bool(_manual_overrides):
                        gap_text += '；本次未确认 OM 校准覆盖，不能称为云场已验证通道'
                    if all_gaps:
                        gap_text += '；另有云量快筛间隔（使用已校准采样云量，非严格通道）：' + gap_ranges
                elif all_gaps:
                    gap_display_label = '晴空间隔（仅云量识别）'
                    gap_text = gap_ranges
                elif search_stage == 'spherical_raytrace_clear':
                    gap_display_label = '云洞（等效）'
                    _best_gap = max(all_gaps, key=lambda g: float(g.get('size_km', 0))) if all_gaps else None
                    gap_text = (f"距离 {_best_gap['start_km']:.0f}–{_best_gap['end_km']:.0f} km，大小 {_best_gap['size_km']:.0f} km（仅已采样范围）" if _best_gap else '尚未确定')
                elif search_stage in ('spherical_raytrace_no_clear_path', 'spherical_raytrace_unresolved', 'spherical_raytrace_error'):
                    gap_display_label = '球面光路未证实透光'
                    gap_text = '未找到有效无遮挡光路'
                elif search_stage == 'fallback_quick_screen':
                    gap_display_label = '可能有云洞'
                    gap_text = gap_ranges or '可能有云洞（扩展距离快筛）'
                else:
                    gap_display_label = '晴空间隔'
                    gap_text = gap_ranges if all_gaps else '未形成可判读的晴空间隔'
                if all_gaps and search_stage in ('spherical_raytrace_no_clear_path','spherical_raytrace_unresolved','spherical_raytrace_error'):
                    inferred.setdefault('score_notes', []).append('存在晴空间隔，但球面光路未证实本地目标云层受光；两项独立判定。')
                cap_note = "必要上游剖面数据可能不完整，请查看严格验证状态。" if max((float(p.get('distance_km',0)) for p in profiles if p.get('levels')),default=0) + 0.01 < _source_check_km else ""
                # Debug30: Desktop rainbow diagnostics in console and per-case file.
                # No additional weather API calls; records existing intermediate results.
                try:
                    if getattr(self, "skip_rainbow_for_overview", False):
                        raise StopIteration("overview skips rainbow diagnostics")
                    import json as _rainbow_json
                    print(f"\n[RAINBOW DEBUG] {direction_name} | 分析方向={direction_name}", flush=True)
                    print(f"[RAINBOW DEBUG] 机会指数={rainbow_result.get('score')} /100；峰值时间={rainbow_result.get('time')}；光路={rainbow_result.get('light_method')}", flush=True)
                    print(f"[RAINBOW DEBUG] 弧段采样覆盖={rainbow_result.get('sector_coverage_pct')}%（非实际完整度）；备注={rainbow_result.get('note')}", flush=True)
                    for _row in rainbow_result.get('timeline', []):
                        print('[RAINBOW TIME] '+_rainbow_json.dumps(_row,ensure_ascii=False,default=str),flush=True)
                    if rainbow_result.get('score') is None:
                        print('[RAINBOW ERROR] '+str(rainbow_result.get('note','未知错误')),flush=True)
                except StopIteration:
                    pass
                except Exception as _diag_exc:
                    print('[RAINBOW DEBUG ERROR] '+str(_diag_exc),flush=True)
                if rainbow_result.get("score") is None:
                    rainbow_summary = "彩虹出现机会：暂不可估"
                else:
                    rainbow_summary = f"彩虹出现机会：{rainbow_result['label']}（指数 {rainbow_result['score']}/100）"
                    if rainbow_result.get("distance_km") is not None:
                        rainbow_summary += f"；反太阳方向约 {rainbow_result['distance_km']:.0f} km 处降水条件最突出"
                # 主结果区只保留拍摄决策所需的摘要；完整解释和逐点数据仍在“详细采样报告”中。
                aod_short = ('垂直分布 ' + format(effective_aod, '.2f') if aod_source == "CAMS（垂直分布）" and effective_aod is not None else
                             '手动 ' + format(effective_aod, '.2f') if manual_aod is not None else
                             ('—' if effective_aod is None else format(effective_aod, '.2f')))
                base_short = ('—' if local_geometry is None or local_geometry.get('cloud_base_km') is None else
                              format(local_geometry.get('cloud_base_km'), '.2f') + ' km')
                base_source_raw = local_geometry.get('base_source', '未知来源') if local_geometry else '未知来源'
                if '剖面' in base_source_raw:
                    base_source_short = '剖面推算'
                elif '自动失败' in base_source_raw:
                    base_source_short = '默认值'
                elif '手动' in base_source_raw:
                    base_source_short = '手动值'
                else:
                    base_source_short = '默认值' if cloud_base_mode == '自动' else base_source_raw
                # 同一时刻、同一空间范围：霞云距内的中高云参与可染色比例及规模。
                # 晚霞只从日落时刻起统计；朝霞只统计日出前。不能把不同分钟
                # 各自最亮的云层累计为一张同时受光的云图。
                earth_r = 6371.0088
                ordered = sorted(samples, key=lambda q: float(q.get("distance_km", 0)))
                potential_limit = boundaries.get("fire_cloud_range_km")
                tint_num = 0.0
                tint_den = 0.0
                cloud_sum = 0.0
                range_width = 0.0
                cloud_amount_data_width = 0.0
                cells = []
                if event_dt and ordered and isinstance(potential_limit, (int, float)) and potential_limit > 0:
                    for si, sm in enumerate(ordered):
                        d = float(sm.get("distance_km", 0))
                        prev_d = float(ordered[si-1].get("distance_km", d)) if si else d
                        next_d = float(ordered[si+1].get("distance_km", d)) if si+1 < len(ordered) else d
                        left = max(0.0, (prev_d+d)/2.0) if si else 0.0
                        right = (d+next_d)/2.0 if si+1 < len(ordered) else d + max(5.0, (d-prev_d)/2.0 if si else 12.5)
                        width = max(0.0, min(float(potential_limit), right)-left)
                        if width <= 0: continue
                        layer_covers = []
                        layer_values = []
                        for key, lo, hi in (("cloud_cover_mid", 2.0, 6.0), ("cloud_cover_high", 6.0, 12.0)):
                            cover = sm.get(key)
                            valid_cover = (isinstance(cover, (int,float)) and math.isfinite(float(cover)))
                            layer_values.append(valid_cover)
                            if not valid_cover:
                                continue
                            cover = max(0.0, min(100.0, float(cover)))
                            if cover <= 0: continue
                            # 保留中高云加和的经验近似，云量和染色分母采用同一批采样单元。
                            layer_covers.append(cover)
                            cells.append((d, lo, hi, width * cover))
                        if all(layer_values):
                            cloud_amount_data_width += width
                        cloud_sum += width * min(100.0, sum(layer_covers))
                        range_width += width
                    tint_den = sum(weight for _, _, _, weight in cells)
                    if tint_den > 0:
                        # 取霞云距内所有云在同一分钟受光总量的峰值，而不是逐云取最佳分钟。
                        minute_offsets = range(0, 31) if direction_key == 'evening' else range(-30, 1)
                        for minute in minute_offsets:
                            dt = event_dt + timedelta(minutes=minute)
                            solar_alt, _ = solar_position(dt, data["utc_offset"], data["lat"], data["lon"])
                            lit_sum = 0.0
                            for d, lo, hi, weight in cells:
                                local_alt = solar_alt + math.degrees(d/earth_r)
                                def _shadow_angle(h):
                                    return -math.degrees(math.acos(max(-1.0, min(1.0, earth_r/(earth_r+h)))))
                                base_thr, top_thr = _shadow_angle(lo), _shadow_angle(hi)
                                if local_alt >= base_thr: lit = 1.0
                                elif local_alt <= top_thr: lit = 0.0
                                else: lit = (local_alt-top_thr)/max(1e-9, base_thr-top_thr)
                                lit_sum += weight * lit
                            tint_num = max(tint_num, lit_sum)
                tintable_ratio = round(max(0.0, min(100.0, 100.0*tint_num/tint_den))) if tint_den > 0 else (0 if ordered else None)
                # Record whether the mid/high layer resource was actually sampled.
                # range_width==0 means no usable fire-cloud range, NOT 0% cloud.
                # Debug17: shared local mid/high cloud area estimator (same cloud
                # denominator for ratio and scale, no additional API requests).
                from burning_sky.local_cloud_illumination import local_illumination as _local_illumination
                _local_light = _local_illumination(
                    profiles, event_dt, direction_key, data['utc_offset'],
                    data['lat'], data['lon'], potential_limit,
                    verified_target_bands=(_adaptive.get('verified_target_bands') or []),
                    verified_target_bottom_points=_adaptive.get('verified_target_bottom_points'))
                inferred['local_cloud_illumination_diagnostic'] = {
                    'available':bool(_local_light.get('available')),
                    'reason_code':_local_light.get('reason_code'),
                    'reason':_local_light.get('reason'),
                    'potential_km':_local_light.get('potential_km',potential_limit),
                    'profile_count':_local_light.get('profile_count',len(profiles or [])),
                    'profile_cloud_cell_count':_local_light.get('profile_cloud_cell_count'),
                    'eligible_target_cell_count':_local_light.get('eligible_target_cell_count'),
                    'eligible_zone_count':_local_light.get('target_count',0),
                }
                # Unified profile-target light coverage (1-minute diagnostic; no extra API requests).
                # A negative sample cannot prove that a sub-minute window does not exist.
                _light_times = []
                _light_fractions = []
                _light_targets = (_multi_ray.get('targets', []) if isinstance(locals().get('_multi_ray'), dict) and inferred.get('multi_target_raytrace_summary') else [])
                _light_times = (_multi_ray.get('times', []) if isinstance(locals().get('_multi_ray'), dict) and inferred.get('multi_target_raytrace_summary') else [])
                _target_weights = [max(0.0, float(t.get('cover', 0))) for t in _light_targets]
                _total_target_weight = sum(_target_weights)
                for _j in range(len(_light_times)):
                    _lit = sum(w for t,w in zip(_light_targets,_target_weights)
                               if _j < len(t.get('illuminated',[])) and t['illuminated'][_j])
                    _light_fractions.append(_lit/_total_target_weight if _total_target_weight else 0.0)
                _peak_fraction = max(_light_fractions,default=0.0)
                if _total_target_weight > 0 and _light_times:
                    tintable_ratio = round(100*_peak_fraction)
                    inferred['tintable_ratio_diagnostic'] = '已采样气压剖面内逐目标、每1分钟同步受光加权；未命中不代表连续光路不存在'
                else:
                    # No target hit / raytrace exception is not proof of zero.
                    # A zero ratio is assigned only after the complete primary
                    # cloud-bottom scan or a separately complete no-cloud check.
                    tintable_ratio = None
                inferred['sampled_target_illumination'] = {
                    'times': _light_times, 'fractions': [round(x,5) for x in _light_fractions],
                    'target_count':len(_light_targets),'profile_limited':True}
                if _total_target_weight > 0 and _light_times:
                    # No newly invented F/T multipliers or 20% caps.
                    # A positively illuminated target uses the legacy probability,
                    # already scored from the SAME modified cloud field.
                    if _peak_fraction <= 0:
                        # Sampling is not a proof of geometric impossibility.  Keep the
                        # separately computed probability estimate, but flag uncertainty.
                        inferred['verdict'] = '逐分钟目标采样未证实受光（非几何否定）'
                        inferred['target_light_unresolved'] = True
                    else:
                        inferred['verdict'] = '逐分钟目标采样存在有效受光时刻'
                    inferred.setdefault('score_notes',[]).append('保留原常规概率公式；人工与原始云洞同等参与；目标光路仅执行受光成立性门控，不额外乘时间或面积折扣。')
                elif search_stage == 'spherical_raytrace_no_clear_path':
                    inferred['regular_score'] = inferred['score'] = 0
                    inferred['verdict'] = '球面光路未证实透光'
                elif search_stage in ('spherical_raytrace_unresolved','spherical_raytrace_error'):
                    inferred['verdict'] = '光路资料不足，常规概率仅为原评分参考'
                # Explicit sampled clear corridors are retained for the legacy path score.
                # They are NOT sufficient on their own: require positive strict
                # local-face ray geometry at a matching time as well.
                # A sampled clear gap alone does not certify a sun-to-target ray.
                # Only the full upstream solar-source verifier may open
                # the area/timeline gate; this avoids promoting a convenient
                # local face proxy into an independently verified light path.
                _observed_gap_verified = False
                _bottom_rows = _adaptive.get('verified_target_bottom_points') or []
                _face_rows = _adaptive.get('verified_target_bands') or []
                _bottom_verified_count = sum(1 for row in _bottom_rows
                                             if row.get('status') == 'verified_bottom')
                _bottom_partial_cloud_count = sum(
                    row.get('status') == 'unresolved_partial_cloud' for row in _bottom_rows)
                _bottom_terminal_statuses = {
                    'verified_bottom', 'cloud_blocked', 'earth_or_source_horizon',
                    'not_underside_incidence', 'unresolved_partial_cloud',
                }
                _bottom_unresolved_count = sum(
                    row.get('status') not in _bottom_terminal_statuses for row in _bottom_rows)
                _face_verified_count = len(_face_rows)
                # Standard sunrise/sunset is a backlit view: ONLY a fully
                # verified cloud underside may open the primary path gate.
                # Verified sun-facing faces are preserved for reverse-burn
                # diagnostics, but cannot make the normal fire-cloud score nonzero.
                _primary_path_verified = _bottom_verified_count > 0
                _expected_bottom_minutes = set(range(-30,1) if direction_key=='morning' else range(0,31))
                from collections import Counter
                _bottom_minutes = Counter(row.get('minute_offset') for row in _bottom_rows)
                _bottom_scan_complete = bool(
                    _bottom_rows and _bottom_unresolved_count == 0
                    and set(_bottom_minutes) == _expected_bottom_minutes
                    and len(set(_bottom_minutes.values())) == 1
                    and _profile_end + 1e-6 >= _source_check_km)
                inferred['surface_path_diagnostics'] = {
                    'primary_view':'backlit_cloud_bottom_only',
                    'bottom_verified_samples':_bottom_verified_count,
                    'bottom_blocked_samples':sum(1 for row in _bottom_rows if row.get('status')=='cloud_blocked'),
                    'bottom_horizon_samples':sum(1 for row in _bottom_rows if row.get('status')=='earth_or_source_horizon'),
                    'bottom_unresolved_samples':_bottom_unresolved_count,
                    'bottom_partial_cloud_samples':_bottom_partial_cloud_count,
                    'bottom_scan_complete':_bottom_scan_complete,
                    'verified_sunward_face_bands':_face_verified_count,
                    'face_bands_used_in_primary_ratio':False,
                    'note':'常规朝霞/晚霞只统计云底受光；云锋面/侧面/顶部记录保留作反烧诊断，不进入本方向可染色占比。'}
                if _face_verified_count and not _bottom_verified_count:
                    inferred['upstream_source_check'] = {
                        **(inferred.get('upstream_source_check') or {}),
                        'status':'verified_sunward_face_only_not_primary_bottom',
                        'note':'太阳方向云锋面光路已验证，但常规逆光火烧云只接受云底受光；此面光记录不构成主方向可染色证据。'}
                # Scenario estimate is NOT strict verification.  Only allow a
                # separately labelled estimate when the continuous local-face
                # geometry is positive, a sampled upstream clear gap exists,
                # and the cached profile extends beyond the source-check limit.
                # FIX3: An unresolved primary ray is not proof of zero light.
                # The local-face estimator has TWO independent geometric envelopes:
                # strict (all sampled cloud cells opaque) and possible (only fully
                # overcast cells definite blockers). FIX2 incorrectly required
                # strict_fraction > 0 before it could report an estimate, making
                # the possible envelope unreachable in precisely this case.
                _height_estimated = sum(_cloud_height_sources.get('counts', {}).get(k, 0)
                                        for k in ('humidity', 'prior')) > 0
                _scenario_times = _local_light.get('times') or []
                # Strict full-corridor validation is the minute-level gate. The
                # continuous-cloud area estimator may refine verified minutes,
                # but must NEVER manufacture illumination in a rejected minute.
                # The illumination engine now accepts explicit, per-minute AND
                # per-target validated height bands. Do not substitute the old
                # minute-only gate, which promoted a single valid target into
                # illumination of unrelated clouds.
                _scenario_possible_peak = max((float(t.get('possible_fraction') or 0)
                                               for t in _scenario_times), default=0.0)
                _scenario_strict_peak = max((float(t.get('strict_fraction') or 0)
                                             for t in _scenario_times), default=0.0)
                _estimated_path_eligible = bool(
                    not _primary_path_verified
                    and search_stage == 'spherical_raytrace_unresolved'
                    and _observed_gaps
                    and _profile_end >= _source_check_km
                    and _local_light.get('available')
                    and _height_estimated)
                # FIX6: persist ACTUAL spherical analytic face-ray geometry for
                # visualization.  Never infer a curve from a nonzero percentage.
                # Each recorded ray has a specific minute, target face, altitude,
                # illuminated height, and conservative/possible obstruction model.
                _plot_traces = []
                if _local_light.get('available'):
                    from burning_sky.spherical_raytrace import profile_cloud_cells as _plot_cells
                    from burning_sky.critical_light_envelope import analyze_target_face as _plot_analyze
                    _plot_clouds = _plot_cells(profiles, threshold=25.0,
                                               blur_horizontal_km=0., blur_vertical_km=0.)
                    for _row in _scenario_times:
                        _dominant = _row.get('dominant') or _row.get('possible_dominant')
                        if not _dominant:
                            continue
                        _face = float(_dominant['face_km'])
                        _lo, _hi = map(float, _dominant['height_km'])
                        _angle = float(_dominant['solar_altitude_deg'])
                        _target = {'start_km': _face, 'end_km': _face,
                                   'bottom_km': _lo, 'top_km': _hi}
                        _upstream = [c for c in _plot_clouds
                                     if float(c['start_km']) >= _face - 1e-7]
                        for _kind, _blockers in (
                            ('strict', _upstream),
                            ('possible', [c for c in _upstream
                                          if float(c.get('cloud_cover', 0)) >= 99.999])):
                            _bands = _plot_analyze(_target, _blockers, _angle).get(
                                'possible_face_height_bands_km', [])
                            if not _bands:
                                continue
                            _band = max(_bands, key=lambda z:z[1]-z[0])
                            _plot_traces.append({
                                'time': _row['datetime'].isoformat(),
                                'kind': _kind, 'target_face_km': _face,
                                'target_height_km': round((_band[0]+_band[1])/2, 6),
                                'solar_altitude_deg': _angle,
                                'cloud_height_estimated': bool(_height_estimated),
                                'source': 'continuous_face_spherical_geometry',
                                'status': 'geometric_candidate_not_full_path_verified'})
                inferred['spherical_face_plot_traces'] = _plot_traces
                inferred['estimated_light_envelope'] = {
                    'strict_lower_pct': round(100*_scenario_strict_peak, 2),
                    'possible_upper_pct': round(100*_scenario_possible_peak, 2),
                    'sampled_minutes': len(_scenario_times),
                    'interpretation': '两种遮挡假设下的几何包络，不是统计置信区间；中心值是情景代理值'}
                inferred['estimated_path_eligible'] = _estimated_path_eligible
                inferred['cloud_height_estimation_warning'] = (
                    '包含估算云高，光路和染色数值为情景估计而非严格证实；'
                    '请结合云高来源占比解读。' if sum(_cloud_height_sources.get('counts',{}).get(k,0)
                    for k in ('humidity','prior')) else '')
                inferred['primary_path_gate'] = {
                    'verified': bool(_primary_path_verified),
                    'evidence': ('strict_spherical_cloud_bottom' if _primary_path_verified
                        else 'sunward_face_only_excluded_from_backlit_firecloud' if _face_verified_count
                        else 'none'),
                    'observed_gap_count': len(boundaries.get('observed_clear_gaps') or []),
                    'raytrace_stage': search_stage}
                # Only when the entire solar-source check is complete,
                # absence of any VERIFIED local illumination is a conservative
                # operational zero (not a claim of physical impossibility).
                # Do not classify missing profiles or raytrace exceptions as zero.
                _complete_no_local_path = bool(
                    not _primary_path_verified
                    and _bottom_scan_complete
                    and _source_check_km > 0
                    and profiles
                    and _local_light.get('available')
                    and _scenario_times
                    and not _observed_gap_verified
                    and _adaptive.get('status') != 'error')
                if _complete_no_local_path:
                    inferred['operational_no_local_path'] = True
                    inferred['regular_score'] = inferred['score'] = 0
                    inferred['verdict'] = '完整太阳上游光路未证实受光（保守判定0%）'
                    inferred.setdefault('score_notes', []).append(
                        '验证覆盖充分但未找到本地有效光路：常规概率、染色占比和规模统一按0%输出。')
                else:
                    inferred['operational_no_local_path'] = False
                    if not _primary_path_verified and _face_verified_count and not _bottom_scan_complete:
                        inferred['target_light_unresolved'] = True
                        inferred['verdict'] = '云底受光尚未完成验证（云锋面不计入常规逆光）'
                        inferred.setdefault('score_notes', []).append(
                            '太阳方向云锋面虽有验证记录，但常规逆光主结果只接受云底；云底扫描尚有未验证采样，保留不确定性，不把面光当作通过。')
                # A high probability must not coexist with a geometrically
                # blocked sky and a missing tint/curve. UNKNOWN remains distinct.
                if _complete_no_local_path or (not _primary_path_verified and search_stage == 'spherical_raytrace_no_clear_path'):
                    inferred['regular_score'] = inferred['score'] = 0
                    inferred['verdict'] = '不烧：未发现严格通过的云底受光路径'
                elif _observed_gap_verified:
                    inferred['verdict'] = '明确晴空间隔及连续云面严格光路均存在有效受光时刻' 
                visual_tintable_ratio = None
                if _local_light.get('available') and _primary_path_verified and not _complete_no_local_path:
                    # The official ratios now describe the WHOLE dawn/dusk event:
                    # a unique 15-km horizontal zone counts once if its cloud
                    # bottom passed strict validation at any sampled minute.
                    # The peak-minute ratio remains a separate timeline diagnostic.
                    _best_local = max(_local_light['times'],key=lambda x:x['fraction'])
                    inferred['tintable_ratio_kind'] = 'event_cumulative_unique_horizontal_zones'
                    tintable_ratio = round(100*float(_local_light.get('event_geometric_fraction',0.0)),1)
                    visual_tintable_ratio = round(100*float(_local_light.get('event_visual_fraction',0.0)),1)
                    _diag_row = max(_local_light['times'], key=lambda x:(x.get('fraction',0),x.get('face_only_zone_count',0)))
                    _event_unknown_count = int(_local_light.get('event_unknown_zone_count',0) or 0)
                    _event_unknown_note = (f"另有{_event_unknown_count}个区域尚未完成全窗口严格验证，当前两种占比均为已确认下限。"
                                           if _event_unknown_count else "霞云距内目标区域均完成验证。")
                    inferred['tintable_ratio_diagnostic'] = (
                        f"整个朝/晚霞窗口累计：曾经严格受光的唯一水平采样区 "
                        f"{_local_light.get('event_lit_zone_count',0)}/{_local_light.get('target_count',0)}；"
                        f"几何占比 {tintable_ratio:.1f}%，视角面积占比 {visual_tintable_ratio:.1f}%；"
                        f"峰值单分钟同时受光 {_diag_row.get('bottom_lit_zone_count',0)}/"
                        f"{_diag_row.get('eligible_zone_count',_local_light.get('target_count',0))} 区。"
                        f"{_event_unknown_note}另有云锋面受光候选{_diag_row.get('face_only_zone_count',0)}区，仅作反烧诊断，不计入本方向占比。")
                    inferred['local_cloud_illumination'] = {
                        'potential_km':_local_light['potential_km'],
                        'target_count':_local_light['target_count'],
                        'event_lit_zone_count':_local_light.get('event_lit_zone_count',0),
                        'event_unknown_zone_count':_local_light.get('event_unknown_zone_count',0),
                        'event_geometric_fraction':round(float(_local_light.get('event_geometric_fraction',0)),6),
                        'event_visual_fraction':round(float(_local_light.get('event_visual_fraction',0)),6),
                        'event_possible_geometric_fraction':round(float(_local_light.get('event_possible_geometric_fraction',0)),6),
                        'event_possible_visual_fraction':round(float(_local_light.get('event_possible_visual_fraction',0)),6),
                        'visual_total_solid_angle_sr':round(float(_local_light.get('visual_total_solid_angle_sr',0)),8),
                        'visual_lit_solid_angle_sr':round(float(_local_light.get('visual_lit_solid_angle_sr',0)),8),
                        'visual_zone_weights':[{
                            'zone_index':z.get('index'),
                            'distance_range_km':[round(float(z.get('start_km',0)),3),round(float(z.get('end_km',0)),3)],
                            'target_cover_pct':z.get('target_cover_pct'),
                            'visual_weight_sr':round(float(z.get('visual_weight_sr',0)),9),
                            'visual_weight_deg2':round(float(z.get('visual_weight_deg2',0)),6),
                            'ever_lit':bool(float((_local_light.get('event_zone_values') or {}).get(z.get('index'),0) or 0)>0)
                        } for z in (_local_light.get('eligible_zones') or [])],
                        'peak_minute':_best_local['minutes_from_event'],
                        'peak_fraction':round(_best_local['fraction'],5),
                        'peak_visual_fraction':round(_best_local.get('visual_fraction',0),5),
                        'front_face_peak_fraction':round(max((v.get('front_face_fraction',0) for v in _scenario_times),default=0),5),
                        'bottom_unresolved_at_peak':round(_best_local.get('bottom_unresolved_weight_fraction',0),5),
                        'strict_peak_fraction':round(_scenario_strict_peak,5),
                        'possible_peak_fraction':round(_scenario_possible_peak,5),
                        'visual_method':_local_light.get('visual_method'),
                        'caveat':_local_light['caveat']}
                else:
                    tintable_ratio = 0 if _complete_no_local_path else None
                    visual_tintable_ratio = tintable_ratio
                    if _complete_no_local_path and _local_light.get('available'):
                        _diag_row = max(_local_light['times'], key=lambda x:x.get('face_only_zone_count',0))
                        inferred['tintable_ratio_diagnostic'] = (
                            f"常规逆光云底统计：整个有效窗口内曾经受光0区/{_local_light.get('target_count',0)}区；"
                            f"云底阻挡{inferred['surface_path_diagnostics']['bottom_blocked_samples']}条，"
                            f"地球/光源地平线阻挡{inferred['surface_path_diagnostics']['bottom_horizon_samples']}条；"
                            f"另有云锋面受光{_diag_row.get('face_only_zone_count',0)}区，仅作反烧诊断，不计入占比。")
                    else:
                        inferred['tintable_ratio_diagnostic'] = ('云底受光尚未验证；云锋面记录不计入常规逆光可染色占比。'
                            if not _bottom_scan_complete else '完整云底扫描未发现严格受光云底')
                tintable_text = ("暂不可估" if tintable_ratio is None else f"约 {tintable_ratio}%")
                local_cover = min(100.0, cloud_sum/range_width) if range_width > 0 else None
                # A proven lack of illuminated clouds is a physical zero, not missing data.
                # Do not turn unresolved/error ray tracing into a fabricated zero.
                _scale_zero_reason = None
                if _complete_no_local_path:
                    _scale_zero_reason = '完整太阳上游光路未证实本地有效光路（保守零值）'
                elif (tintable_ratio is None and
                      _confirmed_low_mid_high_zero(range_width, cloud_amount_data_width, local_cover)):
                    _scale_zero_reason = '本地潜在霞云距内中高云不足5%（中高云分层采样完整）'
                if _scale_zero_reason is not None:
                    tintable_ratio = 0.0
                    visual_tintable_ratio = 0.0
                    tintable_text = '约 0%'
                    if not (_complete_no_local_path and _local_light.get('available')):
                        inferred['tintable_ratio_diagnostic'] = _scale_zero_reason
                inferred = apply_low_cloud_overburn_exception(
                    inferred, tintable_ratio,
                    strict_path_verified=bool(_primary_path_verified),
                    complete_no_local_path=bool(_complete_no_local_path))
                _low_pct = (inferred.get('special_rule_diagnostics') or {}).get('local_low_cloud_pct')
                geometric_burn_scale_index, geometric_burn_scale_label = (None, '暂不可估') if tintable_ratio is None else calculate_burn_scale(local_cover, 0.0, tintable_ratio)
                visual_burn_scale_index, _legacy_visual_scale_label = (None, '暂不可估') if visual_tintable_ratio is None else calculate_burn_scale(local_cover, 0.0, visual_tintable_ratio)
                from burning_sky.scale_grades import visual_scale_grade
                visual_burn_scale_label = visual_scale_grade(visual_burn_scale_index)
                # Backward compatibility: burn_scale_index remains the geometric scale.
                burn_scale_index, burn_scale_label = geometric_burn_scale_index, geometric_burn_scale_label
                # 视野内低云提示仍保留原几何可见距离定义，不参与规模计算。
                visible_cover = visible_cloud_coverage(samples)
                inferred['visible_cloud_cover'] = visible_cover
                inferred['visible_low_cloud_pct'] = round(visible_cover['low'], 1)
                inferred['potential_range_mid_high_pct'] = (round(local_cover, 2)
                    if local_cover is not None else None)
                inferred['potential_range_sampling_diagnostic'] = {
                    'potential_km':potential_limit,
                    'sampled_range_width_km':round(range_width,3),
                    'complete_mid_high_data_width_km':round(cloud_amount_data_width,3),
                    'mid_high_data_coverage_pct':(round(100.0*cloud_amount_data_width/range_width,1)
                        if range_width>0 else None),
                    'local_mid_high_cover_pct':round(local_cover,2) if local_cover is not None else None,
                    'zero_scale_requires_complete_cloud_data':True,
                }
                inferred["burn_scale_index"] = burn_scale_index
                inferred["burn_scale_label"] = burn_scale_label
                inferred["geometric_burn_scale_index"] = geometric_burn_scale_index
                inferred["geometric_burn_scale_label"] = geometric_burn_scale_label
                inferred["visual_burn_scale_index"] = visual_burn_scale_index
                inferred["visual_burn_scale_label"] = visual_burn_scale_label
                inferred['burn_summary_label'] = ('低云上烧' if inferred.get('low_cloud_overburn') and
                     isinstance(visual_burn_scale_index,(int,float)) and visual_burn_scale_index >= 3 else visual_burn_scale_label)
                inferred["tintable_ratio"] = tintable_ratio
                inferred["geometric_tintable_ratio"] = tintable_ratio
                inferred["visual_tintable_ratio"] = visual_tintable_ratio
                # Both scales share the same mid/high cloud resource; their
                # difference is the event-wide geometric vs apparent-solid-angle
                # fraction of unique target zones that were ever lit.
                inferred["satellite_corrected_colored_area_pct"] = burn_scale_index
                inferred["satellite_corrected_visual_colored_area_pct"] = visual_burn_scale_index
                inferred["satellite_corrected_cloud_cover_pct"] = (round(local_cover,2)
                    if local_cover is not None else None)
                inferred["satellite_correction_active"] = bool(_manual_overrides)
                special_summary_line = (f"\n特殊判定：{inferred.get('verdict_override')}" if inferred.get("verdict_override") else "")
                if inferred.get('low_cloud_overburn'):
                    special_summary_line = (f"\n一句话总结：{inferred['regular_score']}%常规概率，低云上烧；"
                                            f"可染色云占比{tintable_ratio}% > 本地低云{_low_pct:.0f}%的一半。")
                # Color score uses the bounded local cloud resource.
                potential_limit = boundaries.get("fire_cloud_range_km")
                if potential_limit is not None:
                    local_color_samples = [q for q in samples if float(q.get("distance_km", 0)) <= float(potential_limit)]
                    if float(potential_limit) <= 0:
                        inferred["color_score"] = 0
                        inferred["color_score_label"] = "云量不足"
                    elif local_color_samples:
                        local_color = infer_from_cloud_path(local_color_samples, effective_aod,
                            local_low_cloud_above_ground=local_low_above_ground)
                        for field in ("color_score", "color_score_label", "color_score_reasons", "color_score_note"):
                            if field in local_color:
                                inferred[field] = local_color[field]
                # The authoritative colour moment is the maximum 1 / 1/3 / 0
                # horizontal-zone coverage minute, not the legacy weighted
                # target list.  All targets at that minute contribute to the
                # representative colour angle in local_illumination().
                from burning_sky.algorithm import color_score_grade, horizontal_zone_color_peak
                _zone_times = (_local_light.get('times') or []) if _local_light.get('available') else []
                _peak_zone = horizontal_zone_color_peak(_local_light)
                # The weather-only probability can retain its 20% ceiling even
                # when the complete scan has no eligible cloud area to score.
                _no_eligible_color_area = (
                    inferred.get('verdict_rule') == 'zero_potential_fire_cloud_range_cap_20pct'
                    and _bottom_scan_complete
                    and potential_limit is None
                    and boundaries.get('cloudy_count') == 0
                )
                _no_colorable_cloud = (
                    inferred.get('verdict_override') == '云量不足'
                    and isinstance(inferred.get('regular_score'), (int, float))
                    and (float(inferred.get('regular_score')) <= 0.0 or _no_eligible_color_area)
                    and visual_burn_scale_index == 0.0
                    and isinstance(burn_scale_index, (int, float))
                    and float(burn_scale_index) <= 0.0
                    and isinstance(tintable_ratio, (int, float))
                    and float(tintable_ratio) <= 0.0
                )
                if _no_colorable_cloud:
                    inferred['color_score'] = 0
                    inferred['color_score_label'] = '云量不足'
                    inferred['color_score_note'] = '本地没有达到云量门槛的可染色区域，按0分记录色彩。'
                    inferred['color_score_peak_method'] = 'no_colorable_cloud_zero'
                elif _peak_zone is not None:
                    _peak_dt = _peak_zone['datetime']
                    _peak_solar_alt = _peak_zone.get('representative_solar_altitude_deg')
                    if _peak_solar_alt is None:
                        _peak_solar_alt, _ = solar_position(_peak_dt,data['utc_offset'],data['lat'],data['lon'])
                    # Angle changes hue through the colour palette, not the
                    # intrinsic score (orange and pink can both be excellent).
                    inferred['peak_illumination_time'] = _peak_dt.isoformat()
                    inferred['peak_illumination_solar_altitude'] = round(float(_peak_solar_alt),3)
                    from burning_sky.algorithm import apply_verified_solar_angle_color_score
                    _angle_applied = apply_verified_solar_angle_color_score(
                        inferred, _adaptive.get('verified_target_bottom_points') or [],
                        _adaptive.get('verified_ray_traces') or [], include_faces=False)
                    inferred['color_score_label'] = color_score_grade(inferred.get('color_score'))
                    inferred['color_score_note'] = (
                        '色彩质量评价AOD、能见度及严格验证的云底受光太阳高度角深度与跨度；'
                        '不因受光面积或云量规模直接加分。'
                        if _angle_applied else
                        '有效受光角度不足，未额外添加太阳角度分；保持大气色彩分。')
                    inferred['color_score_peak_method'] = 'horizontal_zone_1_1third_0'
                    # The CAMS vertical factor is derived from the same AOD;
                    # retain it as an uncertainty diagnostic, NOT another
                    # multiplier on the AOD-adjusted colour score.
                    if aod_source == "CAMS（垂直分布）" and _vertical_aod.get("status") == "已估算":
                        inferred['aod_vertical_diagnostic'] = _vertical_aod
                elif _local_light.get('available'):
                    # All valid, fully checked target zones are unlit in the
                    # queried window.  Do not display high colour potential as
                    # a confirmed sunset result.
                    _uncertain = any(float(r.get('bottom_unresolved_weight_fraction') or 0)>0
                                     for r in _zone_times)
                    if _uncertain and not _complete_no_local_path:
                        inferred['color_score'] = None
                        inferred['color_score_label'] = '严格受光尚未验证'
                        inferred['color_score_note'] = '部分采样区缺少完整受光验证，不能给确定性色彩评分'
                    else:
                        inferred['color_score'] = 0
                        inferred['color_score_label'] = color_score_grade(0)
                        inferred['color_score_note'] = '整个时间窗口内所有有云采样区均未验证出受光'
                else:
                    if potential_limit is not None and float(potential_limit)<=0:
                        inferred['color_score']=0
                        inferred['color_score_label']=color_score_grade(0)
                        inferred['color_score_note']='霞云距为零，没有可染色云目标'
                    else:
                        inferred['color_score']=None
                        inferred['color_score_label']='严格受光尚未验证'
                        inferred['color_score_note']='缺少可用的横向采样区受光结果，禁止确定性色彩评分'
                inferred['aod_color_quality_factor']=aod_color_quality_factor(effective_aod)
                _color_display = (f"{inferred['color_score']}/100" if
                                  isinstance(inferred.get('color_score'),(int,float))
                                  else '暂不可估')
                summary = (
                    f"{model_time_text}\n"
                    f"{direction_name} · {data['place']} · {data['date'].isoformat()}　{event_dt.strftime('%H:%M')} / 方位 {azimuth:.0f}°\n"
                    f"{model_label}　|　色彩评分 {_color_display}　|　云量 总 {self._fmt_pct(inferred['total'])} · 低 {self._fmt_pct(inferred['low'])} · 中 {self._fmt_pct(inferred['mid'])} · 高 {self._fmt_pct(inferred['high'])}\n"
                    f"整个朝/晚霞窗口累计可染色：几何 {tintable_text} · 视觉 {('暂不可估' if visual_tintable_ratio is None else f'约 {visual_tintable_ratio}%')}　|　规模：几何 {('暂不可估' if burn_scale_index is None else f'{burn_scale_index:.1f}%')} · 视觉 {('暂不可估' if visual_burn_scale_index is None else f'{visual_burn_scale_index:.1f}%')}\n"
                    f"潜在霞云距 {fire_range_text}　|　极限云距 {cloud_edge_text}　|　{gap_display_label} {gap_text}\n"
                    f"云底 {base_short}（{base_source_short}）　|　AOD {aod_short}"
                    f"{special_summary_line}"
                    f"\n视野内低云 {inferred['visible_low_cloud_pct']:.1f}%，以上结果不考虑低云影响可见性。"
                )
                detail_lines = [
                    f"{direction_name}详细采样报告", f"地点：{data['place']}；日期：{data['date']}；模式：{model_label}；事件时刻：{event_dt}；方位角：{azimuth:.2f}°",
                    f"火烧云发生概率估计：{inferred['regular_score']}%（经验估计，尚未经历史样本校准）",
                    f"有利情景上限：{inferred['upper_score']}%（表示条件理想时的潜在机会，不代表实际发生概率）",
                    f"色彩表现评分：{_color_display}（{inferred.get('color_score_label', '待估')}；{inferred.get('color_score_note', '经验指数')}）",
                    f"几何可染色占比：{tintable_text}；视觉可染色占比：{('暂不可估' if visual_tintable_ratio is None else f'约 {visual_tintable_ratio}%')}。两者均累计整个朝霞/晚霞窗口：同一15 km水平采样区只要有一分钟通过严格云底受光验证就计入一次；上下堆叠云不重复计数。几何占比对采样区等权，视觉占比按球面投影视角面积加权。",
                    f"几何规模：{('暂不可估' if burn_scale_index is None else f'{burn_scale_index:.1f}%')}；视觉规模：{('暂不可估' if visual_burn_scale_index is None else f'{visual_burn_scale_index:.1f}%')}。两者均为本地霞云距内中高云资源量乘以对应的累计可染色占比。",
                    model_time_text,
                    f"潜在霞云距（本地连续中高云末端）：{fire_range_text}；极限云距（几何上限）：{cloud_edge_text}；{gap_display_label}：{gap_text}",
                    (f"彩虹出现机会：暂不可估；{rainbow_result.get('note', '反太阳方向降水条件数据不可用。')}" if rainbow_result.get("score") is None else
                     f"彩虹出现机会：{rainbow_result['label']}（实验指数 {rainbow_result['score']}/100）；受光：{rainbow_result.get('light_method','未验证')}；弧段采样覆盖：{rainbow_result.get('sector_coverage_pct',0)}%（不是完整度）"),
                    f"采样动态扩展：初始 0–200 km；粗采样最大理论距离 {max_reach:.1f} km；按约 100 km 缓冲扩展，最终采样上限 {distances[-1]} km。",
                    "距离 | 中心坐标 | 总云/低云/中云/高云 | 能见度 | 风速 | 云底绝对海拔 | 有效云底绝对海拔 | 理论深入距离 | 几何筛选",
                ]
                prof_map = {x["distance_km"]: x for x in profiles}
                geo_map = {x["distance_km"]: x for x in geometry["rows"]}
                aod_map_final = {x["distance_km"]: x.get("aod") for x in aod_samples}
                for sm in samples:
                    pr, gr = prof_map.get(sm["distance_km"], {}), geo_map.get(sm["distance_km"], {})
                    cb = gr.get("cloud_base_km")
                    detail_lines.append(
                        f"{sm['distance_km']:>3} km | {sm['lat']:.3f},{sm['lon']:.3f} | "
                        f"{self._fmt_pct(sm.get('cloud_cover'))}/{self._fmt_pct(sm.get('cloud_cover_low'))}/"
                        f"{self._fmt_pct(sm.get('cloud_cover_mid'))}/{self._fmt_pct(sm.get('cloud_cover_high'))} | "
                        f"{('—' if sm.get('visibility_m') is None else format(sm['visibility_m']/1000,'.1f')+' km')} | "
                        f"{('—' if sm.get('wind_ms') is None else format(sm['wind_ms'],'.1f')+' m/s')} | "
                        f"{('—' if cb is None else format(cb,'.2f')+' km')} | {gr.get('effective_base_km',0):.2f} km | "
                        f"{gr.get('reach_km',0):.0f} km | {'通过' if gr.get('eligible') else '未通过'}"
                    )
                detail_lines.extend(["", "【各采样点 15 km 半径内的原始空间采样】"])
                for raw in raw_details:
                    detail_lines.append(f"\n距离 {raw['distance_km']} km（中心 {raw['center'][0]:.4f},{raw['center'][1]:.4f}）")
                    for i, rec in enumerate(raw["records"], 1):
                        detail_lines.append(
                            f"  点{i} {rec['lat']:.4f},{rec['lon']:.4f} | 总/低/中/高云 "
                            f"{self._fmt_pct(rec.get('cloud_cover'))}/{self._fmt_pct(rec.get('cloud_cover_low'))}/"
                            f"{self._fmt_pct(rec.get('cloud_cover_mid'))}/{self._fmt_pct(rec.get('cloud_cover_high'))} | "
                            f"能见度 {('—' if rec.get('visibility') is None else format(rec['visibility']/1000,'.1f')+' km')} | "
                            f"风速 {('—' if rec.get('wind_speed_10m') is None else format(rec['wind_speed_10m'],'.1f')+' m/s')}"
                        )
                detail_lines.extend(["", "【双评分说明】", *["• "+r for r in inferred["reasons"]],
                                     "常规概率为基于当前预报证据的经验估计；上限概率是假设有利云层形态/云隙恰好形成时的潜在机会估计。两者尚未经历史实况校准。",
                                     "边界定义：以中云或高云任一云量≥25%标记中高云采样点；潜在霞云距取本地连续中高云区沿太阳方向的末端。极限云距仅由本地有效云底按 D=2√(2Rh_eff) 计算，不再被远端云起点缩短。晴空间隔列出极限云距以内识别到的全部有效云洞，括号内为各云洞宽度；若最后一个云洞延伸至理论上限，则终点截断到极限云距。云洞边界为离散采样估算，不是连续云缘。",
                                     "重要限制：当前边界沿观测点至太阳方位的单线采样估算；地图视图使用现有每个距离点周边约15 km采样点，属于稀疏空间示意，不等于卫星云图或连续三维云体。要确认真实云洞边界，需要更密集二维采样与云顶/云底信息。",
                                     "彩虹原理依据教程第 2.3.2 节：一次内反射彩虹的视角约 42°，位于反太阳方向；观察者不一定要在本地下雨。当前仅用反太阳方向 0/25/50/100/150 km 的模式降水概率、小时降水量和本地总云量估算机会指数，无法识别雨滴直径、液态相态、云幡结构或实际可见度，因此指数不是统计概率。",
                                     "说明：剖面云底为气压层云量/RH启发式推算，不是实测。云底采用最低可能云层，不保证就是最易着色的云层。",
                                     "几何距离按 D=2√(2Rh_eff) 计算；实际照明时间使用简化太阳高度角模型。远距离采样间距较疏，采样点之间的云缘位置无法精确确定。"])
                # 用现有沿线云量采样构造动态曲线输入，不增加任何天气 API 请求。
                # 自动预报只有低/中/高云量层，没有精确云底云顶，因此使用宽高度带作为明确标注的近似。
                curve_zones = []
                ordered_curve_samples = sorted(samples, key=lambda q: q.get("distance_km", 0))
                local_curve_reach = None
                if local_geometry and isinstance(local_geometry.get("reach_km"), (int, float)) and local_geometry.get("reach_km") > 0:
                    local_curve_reach = float(local_geometry["reach_km"])
                potential_curve_limit = boundaries.get("fire_cloud_range_km")
                if potential_curve_limit is not None:
                    local_curve_reach = min(float(potential_curve_limit), local_curve_reach) if local_curve_reach is not None else float(potential_curve_limit)
                for si, sm_curve in enumerate(ordered_curve_samples):
                    dist_c = float(sm_curve.get("distance_km", 0))
                    if local_curve_reach is not None and dist_c > local_curve_reach:
                        continue
                    prev_d = float(ordered_curve_samples[si-1].get("distance_km", dist_c)) if si > 0 else dist_c
                    next_d = float(ordered_curve_samples[si+1].get("distance_km", dist_c)) if si+1 < len(ordered_curve_samples) else dist_c
                    left_d = max(0.0, (prev_d + dist_c) / 2.0) if si > 0 else 0.0
                    right_d = (dist_c + next_d) / 2.0 if si+1 < len(ordered_curve_samples) else dist_c + max(5.0, (dist_c-prev_d)/2.0 if si > 0 else 12.5)
                    if local_curve_reach is not None:
                        left_d = min(left_d, local_curve_reach)
                        right_d = min(right_d, local_curve_reach)
                    if right_d <= left_d:
                        continue
                    for cloud_key, height_band in (("cloud_cover_low", (0.0, 2000.0)),
                                                   ("cloud_cover_mid", (2000.0, 6000.0)),
                                                   ("cloud_cover_high", (6000.0, 12000.0))):
                        cloud_val = sm_curve.get(cloud_key)
                        if isinstance(cloud_val, (int, float)) and math.isfinite(cloud_val) and cloud_val > 0:
                            curve_zones.append({"start": left_d, "end": right_d, "cover": float(cloud_val),
                                                "layers": [height_band], "row": si+1})
                visibility_values = [sm.get("visibility_m")/1000.0 for sm in samples
                                     if isinstance(sm.get("visibility_m"), (int, float)) and sm.get("visibility_m") > 0]
                curve_data = {"direction": direction_key, "date": data["date"], "lat": data["lat"], "lon": data["lon"],
                              "utc_offset": data["utc_offset"], "aod": effective_aod,
                              "visibility_km": (sum(visibility_values)/len(visibility_values) if visibility_values else None)}
                dynamic_curve = self._build_dynamic_light_curve(curve_data, curve_zones, (event_dt, azimuth), single_mode=True,
                                            accepted_gaps=boundaries.get("clear_gaps") or []) if curve_zones else {"samples": [], "peak": None, "note": "缺少可用云量采样，未生成动态曲线。"}
                # Debug17: share exactly the same local target light field as
                # tintable ratio. Do not use sparse target witnesses as hard gate.
                if _local_light.get('available') and _primary_path_verified and (_scenario_strict_peak > 0 or _scenario_possible_peak > 0):
                    from burning_sky.local_cloud_illumination import apply_to_curve
                    _vis = curve_data.get('visibility_km')
                    _vis_factor = (1.0 if _vis is None else
                        max(.35,min(1.,.35+.65*min(float(_vis),30.)/30.)))
                    _aod_factor = math.exp(-.35*max(0.,float(effective_aod))) if effective_aod is not None else 1.
                    if aod_source == "CAMS（垂直分布）" and _vertical_aod.get("status") == "已估算":
                        _aod_factor *= _vertical_aod['factor']
                    _color_quality = aod_color_quality_factor(effective_aod)
                    if _vis is not None:
                        _color_quality *= max(0.,min(1.,(float(_vis)-2.)/28.))
                    _local_light['direction']=direction_key
                    dynamic_curve=apply_to_curve(dynamic_curve,_local_light,
                        atmospheric_factor=_vis_factor*_aod_factor,
                        color_fn=self._dynamic_cloud_color,
                        aod_color_quality=_color_quality,
                        target_cloud_cover_pct=local_cover)
                    inferred['timeline_geometry_gate']=dynamic_curve.get('geometry_gate_diagnostic',{})
                else:
                    # Do not display a fabricated twilight if local cloud data
                    # are unavailable; report unknown instead.
                    for _p in dynamic_curve.get('samples',[]):
                        _p['geometry_valid']=False
                        _p['brightness']=0.
                        _p['relative_brightness']=0.
                        _p['tintable_cloud_area']=0.
                    dynamic_curve['peak']=None
                    dynamic_curve['note']='严格主光路未验证有效透光通道；连续云面时序不生效。'
                    dynamic_curve['geometry_gate_diagnostic']={'mode':'primary_spherical_gate','stage':search_stage,'verified':False}
                # 峰值云色与动态曲线峰值时刻对齐：使用所有有效距离段共同计算出的峰值时刻色彩，
                # 避免 GUI 色块只由第一个云洞的距离规则决定；色相仍属于示意估算。
                dynamic_peak = dynamic_curve.get("peak")
                if dynamic_peak and isinstance(dynamic_peak.get("color"), (tuple, list)) and len(dynamic_peak["color"]) == 3:
                    # Hue is controlled by the verified peak minute, not a fixed
                    # cloud-gap-distance palette. Preserve the existing atmospheric
                    # haze/saturation encoded in the curve color.
                    inferred["color_rgb"] = tuple(int(max(0, min(255, c))) for c in dynamic_peak["color"])
                    inferred["peak_cloud_color_rule"] = "动态曲线峰值时刻的综合受光色（所有有效距离段加权；色相为示意估算）"
                    inferred["color_name"] = inferred["peak_cloud_color_rule"]
                # Refresh summary after integrated color / probability / tint changes.
                # The summary was already composed from the finalized score.
                # Do not turn an unknown score into a literal 'None/100'.
                results[direction_key] = {"summary": summary, "details": "\n".join(detail_lines), "inferred": inferred,
                                          "samples": samples, "raw_details": raw_details, "raw_profiles": raw_profiles_before_reconstruction, "profiles": profiles, "geometry": geometry,
                                          "distances": distances, "max_reach": max_reach, "aod": effective_aod, "aod_source": aod_source, "aod_vertical_diagnostic": _vertical_aod,
                                          "rainbow": rainbow_result, "dynamic_light_curve": dynamic_curve,
                                          "origin": (data["lat"], data["lon"]), "azimuth": azimuth, "event_dt": event_dt,
                                          "query_model_id": model_id, "query_model_label": model_label,
                                          "model_metadata_signature": model_meta,
                                          "boundaries": boundaries,
                                          # 保存本次实际请求返回的原始天气响应，供案例复盘；不额外发起请求。
                                          "raw_weather": raw_locations}

            # Combined query: merge morning/evening rainbow results only.
            # Never request a third noon corridor.
            if requested_direction == 'both':
                morning_rb=(results.get('morning') or {}).get('rainbow') or {}
                evening_rb=(results.get('evening') or {}).get('rainbow') or {}
                self.rainbow_day_result=self._merge_rainbow_periods((morning_rb,evening_rb))
                self.rainbow_only_result=self.rainbow_day_result
                self.after(0,lambda r=self.rainbow_day_result:self._update_rainbow_summary(r))
            self._set_main_progress(100, "朝霞与晚霞预报完成")
            merged_results = dict(getattr(self, "direction_results", {}) or {})
            merged_results.update(results)
            self.direction_results = merged_results
            self.last_fetch_time = fetched_at
            self.last_report = "\n\n".join(self.direction_results[k]["details"] for k in ("morning", "evening") if k in self.direction_results)
            if "morning" in results:
                self._set_text(self.morning_summary, results["morning"].get("summary", "朝霞暂无结果"))
                self._highlight_low_cloud(self.morning_summary)
            if "evening" in results:
                self._set_text(self.evening_summary, results["evening"].get("summary", "晚霞暂无结果"))
                self._highlight_low_cloud(self.evening_summary)
            for direction_key, prefix in (("morning", "morning"), ("evening", "evening")):
                if direction_key not in results:
                    continue
                result = results.get(direction_key, {})
                inferred_result = result.get("inferred", {})
                regular_score = inferred_result.get("regular_score", inferred_result.get("score", "—"))
                upper_score = inferred_result.get("upper_score", "—")
                getattr(self, f"{prefix}_score_label").configure(text=f"{regular_score}%" if regular_score != "—" else "—")
                getattr(self, f"{prefix}_upper_label").configure(text=f"上限概率 {upper_score}%")
                color_score = inferred_result.get("color_score")
                color_label = inferred_result.get("color_score_label", "色彩待估")
                getattr(self, f"{prefix}_color_score_label").configure(
                    text=(f"色彩 {color_score}/100\n{color_label}" if color_score is not None else "色彩 —/100"))
                _verdict = inferred_result.get('verdict_override')
                _scale = inferred_result.get('burn_scale_index')
                if not _verdict and isinstance(_scale, (int,float)) and _scale <= 0:
                    _verdict = '不烧'
                self._set_judgment_text(getattr(self, f"{prefix}_judgment_label"), regular_score, color_score,
                                         _verdict or inferred_result.get('burn_summary_label') or inferred_result.get("burn_scale_label"),
                                         inferred_result.get('visual_burn_scale_index'))
                rainbow = result.get("rainbow", {})
                getattr(self, f"{prefix}_rainbow_label").configure(
                    text=self._rainbow_indicator_text(rainbow, result.get("event_dt"), direction_key))
            for _draw_key in results:
                self._draw_peak_color_swatch(_draw_key)
                self._draw_colorbar(_draw_key)
            # 分别显示每个方向本次采用的 AOD 来源，不覆盖用户手动输入。
            for direction_key, status_var in (("morning", self.morning_aod_status_var), ("evening", self.evening_aod_status_var)):
                if direction_key not in results:
                    continue
                direction_result = results.get(direction_key, {})
                direction_aod = direction_result.get("aod")
                manual_text = self.vars[f"{direction_key}_aod"].get().strip() if direction_result.get("aod_source", "CAMS") == "手动输入" else ""
                if direction_result.get("aod_source") == "CAMS（垂直分布）":
                    _opt = direction_result.get("aod_vertical_diagnostic") or {}
                    status_var.set(f"CAMS AOD={direction_aod:.3f}；垂直分布：{_opt.get('status', '未估算')}" if direction_aod is not None else "CAMS AOD 不可用")
                elif manual_text:
                    status_var.set(f"采用手动 AOD={float(manual_text):.3f}")
                elif direction_aod is not None:
                    status_var.set(f"采用该方向 CAMS AOD={direction_aod:.3f}")
                else:
                    status_var.set("该方向 CAMS AOD 不可用；未做 AOD 修正")
            done_name = "朝霞" if requested_direction == "morning" else "晚霞" if requested_direction == "evening" else "朝霞与晚霞"
            if notify_success:
                messagebox.showinfo("查询完成", f"已完成 {model_label} {done_name}预报。")
        except Exception as exc:
            self._set_main_progress(0, "查询失败；请查看错误提示")
            if raise_errors:
                raise
            messagebox.showerror("获取失败", f"无法完成朝霞/晚霞预报：\n{exc}")

    @staticmethod
    def _rainbow_indicator_text(rainbow, event_dt=None, direction_key="evening"):
        """将彩虹经验指数压缩成评分下方的提示；不把经验指数冒充真实发生概率。"""
        score = rainbow.get("score") if isinstance(rainbow, dict) else None
        if score is None:
            return "彩虹：暂不可估"
        try:
            score = int(round(float(score)))
        except (TypeError, ValueError):
            return "彩虹：暂不可估"
        label = rainbow.get('label', '待评估')
        peak=rainbow.get('time')
        try:
            from datetime import timezone
            peak_local=datetime.fromisoformat(peak).replace(tzinfo=timezone.utc).astimezone(timezone(timedelta(hours=8))).strftime('%m-%d %H:%M') if peak else '—'
        except (TypeError,ValueError):
            peak_local=str(peak or '—')
        count=max((r.get('illuminated_candidate_count',0) for r in rainbow.get('timeline',[])),default=0)
        return f"🌈 区域彩虹{label}\n指数 {score}/100（非概率）\n候选峰值 {peak_local} 北京时间\n最多受光雨区 {count}处\n完整度：未验证"

    # Rainbow sampling is independent of fire-cloud sampling. Windows are relative
    # to sunrise/sunset, not restricted to the fire-cloud twilight interval.
    _RAINBOW_MORNING_WINDOW = (-90, 240)
    _RAINBOW_EVENING_WINDOW = (-240, 90)

    @staticmethod
    def _rainbow_window(direction):
        return (FireCloudApp._RAINBOW_MORNING_WINDOW if direction in ('morning','朝霞')
                else FireCloudApp._RAINBOW_EVENING_WINDOW)

    @staticmethod
    def _merge_rainbow_periods(results):
        rows = {r['time']:r for result in results for r in result.get('timeline',[]) if r.get('time')}
        timeline = [rows[k] for k in sorted(rows)]
        winner = max(timeline,key=lambda r:(r.get('primary_index',0),r.get('secondary_index',0)),default={})
        return {'timeline':timeline,'time':winner.get('time'),
                'score':winner.get('primary_index',0),
                'primary_index':winner.get('primary_index',0),
                'secondary_index':winner.get('secondary_index',0),
                'primary_quality':winner.get('primary_quality',0),
                'secondary_quality':winner.get('secondary_quality',0),
                'label':'朝间与晚间独立彩虹分析',
                'day_coverage':'仅日出前后和日落前后的彩虹太阳高度角窗口；无正午专门采样',
                'rainbow_completeness':'区域采样不能证明虹弧完整度'}

    _RAINBOW_RESULT_CACHE = {}

    @staticmethod
    def _rainbow_cache_key(lat, lon, event_utc, model_id, minute_range=(-240,90)):
        return (round(float(lat),5),round(float(lon),5),event_utc.isoformat(),str(model_id),tuple(minute_range))

    @staticmethod
    def _estimate_rainbow_opportunity(lat, lon, sun_azimuth, event_utc, model_id, local_sample=None, minute_range=(-240,90)):
        """Scan rain sectors and solar paths with rainbow-specific strict geometry."""
        key=FireCloudApp._rainbow_cache_key(lat,lon,event_utc,model_id,minute_range)
        cached=FireCloudApp._RAINBOW_RESULT_CACHE.get(key)
        case_mode = (_CASE_REQUEST_CONTEXT or {}).get("mode")
        # Capture must not skip requests through a pre-existing in-memory result.
        if cached is not None and case_mode not in ("capture", "replay"):
            return cached
        if case_mode == "replay":
            saved_rainbow = (_CASE_REQUEST_CONTEXT or {}).get("saved_rainbow")
            if isinstance(saved_rainbow, dict) and saved_rainbow:
                # Preserve the saved optional rainbow result. The main fire-cloud
                # calculations are still replayed from original weather requests.
                return __import__("copy").deepcopy(saved_rainbow)
        from burning_sky.rainbow_geometry import RAIN_DISTANCES, RAIN_BEARING_OFFSETS, SUN_DISTANCES, evaluate
        from burning_sky.algorithm import solar_position
        # Use real solar azimuth for every candidate time, not sunset azimuth.
        # The narrow sampling corridor is centered on the event's anti-solar axis;
        # time-dependent azimuth drift is a documented spatial approximation.
        anti_az=(float(sun_azimuth)+180.)%360.
        sites=[];coords=[]
        for dist in RAIN_DISTANCES:
            for offset in RAIN_BEARING_OFFSETS:
                rlat,rlon=destination_point(lat,lon,(anti_az+offset)%360,dist)
                sites.append((dist,offset,rlat,rlon));coords.append((rlat,rlon))
                # Solar-path samples for rain droplets at each site, not fire-cloud target base.
                for sd in SUN_DISTANCES:
                    slat,slon=destination_point(rlat,rlon,float(sun_azimuth),sd)
                    coords.append((slat,slon))
        locations=FireCloudApp._fetch_weather_locations(coords,model_id)
        rain_sites=[];paths=[];pos=0
        for dist,offset,rlat,rlon in sites:
            rain_sites.append((dist,offset,rlat,rlon,locations[pos].get('hourly',{})))
            paths.append([locations[pos+1+j].get('hourly',{}) for j in range(len(SUN_DISTANCES))])
            pos+=1+len(SUN_DISTANCES)
        # Supplemental environmental data are queried only at the 20 rain sites.
        # A missing field must never silently masquerade as clean air.
        from burning_sky.rainbow_environment import fetch_environment
        environment, environmental_status = fetch_environment(
            [(x[2], x[3]) for x in rain_sites], request_json,
            replay=bool(_CASE_REQUEST_CONTEXT and _CASE_REQUEST_CONTEXT.get('mode') == 'replay'))
        result=evaluate(lat,lon,event_utc,rain_sites,paths,environment=environment,minute_range=minute_range)
        result['environment_sources']=environmental_status

        # Preserve ALL original hourly series, including the 20 rain cells and
        # their 120 solar-path cells. Enables offline re-evaluation with no API.
        result['raw_candidate_data']={
            'environment':environment,'environment_sources':environmental_status,
            'schema_version':1,'time_zone':'UTC','event_utc':event_utc.isoformat(),
            'rain_sites':[{'distance_km':d,'offset_deg':o,'lat':a,'lon':b,'hourly':h}
                          for d,o,a,b,h in rain_sites],
            'sunlight_paths':[{'distance_km':d,'offset_deg':o,
                               'samples':[{'sun_distance_km':sd,'hourly':h}
                                          for sd,h in zip(SUN_DISTANCES,path)]}
                              for (d,o,_,_,_),path in zip(rain_sites,paths)],
            'caveat':'原始网格数据，不是现场实测雨滴；可离线复算。'
        }
        result['anti_solar_azimuth']=anti_az
        result['distance_km']=None
        result['precip_probability']=None
        result['precipitation']=None
        FireCloudApp._RAINBOW_RESULT_CACHE[key]=result
        return result

    @staticmethod
    def _fetch_weather_locations(coords, model_id):
        """按批次查询多个坐标，避免动态扩展后 URL/坐标数量过大。"""
        all_locations = []
        batch_size = 70
        for start in range(0, len(coords), batch_size):
            batch = coords[start:start + batch_size]
            observer=(_CASE_REQUEST_CONTEXT or {}).get('progress_observer')
            if observer:
                observer('batch_start', {'batch_number':start//batch_size+1,
                    'batch_total':(len(coords)+batch_size-1)//batch_size,
                    'points_completed':start, 'points_total':len(coords)})
            params = {
                "latitude": ",".join(f"{x[0]:.5f}" for x in batch),
                "longitude": ",".join(f"{x[1]:.5f}" for x in batch),
                "hourly": "cloud_cover,cloud_cover_low,cloud_cover_mid,cloud_cover_high,precipitation_probability,precipitation,relative_humidity_2m,visibility,wind_speed_10m,wind_direction_10m,wind_gusts_10m",
                "models": model_id, "timezone": "UTC", "forecast_days": _weather_model_config(model_id)["forecast_days"], "past_hours": 36,
                "wind_speed_unit": "ms", "timeformat": "iso8601",
            }
            url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(params)
            req = urllib.request.Request(url, headers={"User-Agent": "FireCloudForecast/1.4.7"})
            payload = request_json(req, timeout=20, cache_key=url)
            locations = payload if isinstance(payload, list) else [payload]
            if len(locations) != len(batch):
                raise ValueError(f"天气接口返回 {len(locations)} 个位置，预期 {len(batch)} 个。")
            all_locations.extend(locations)
            if observer:
                observer('batch_completed', {'batch_number':start//batch_size+1,
                    'batch_total':(len(coords)+batch_size-1)//batch_size,
                    'points_completed':len(all_locations),'points_total':len(coords)})
        return all_locations


    # ---------------- 全国双模式地图 ----------------
    CHINA_CAPITALS = [
        ("北京", 39.9042, 116.4074), ("天津", 39.0842, 117.2010), ("石家庄", 38.0428, 114.5149),
        ("太原", 37.8706, 112.5489), ("呼和浩特", 40.8426, 111.7492), ("沈阳", 41.8057, 123.4315),
        ("长春", 43.8171, 125.3235), ("哈尔滨", 45.8038, 126.5350), ("上海", 31.2304, 121.4737),
        ("南京", 32.0603, 118.7969), ("杭州", 30.2741, 120.1551), ("合肥", 31.8206, 117.2272),
        ("福州", 26.0745, 119.2965), ("南昌", 28.6820, 115.8579), ("济南", 36.6512, 117.1201),
        ("郑州", 34.7466, 113.6254), ("武汉", 30.5928, 114.3055), ("长沙", 28.2282, 112.9388),
        ("广州", 23.1291, 113.2644), ("南宁", 22.8170, 108.3665), ("海口", 20.0440, 110.1999),
        ("重庆", 29.5630, 106.5516), ("成都", 30.5728, 104.0668), ("贵阳", 26.6470, 106.6302),
        ("昆明", 25.0389, 102.7183), ("拉萨", 29.6520, 91.1721), ("西安", 34.3416, 108.9398),
        ("兰州", 36.0611, 103.8343), ("西宁", 36.6171, 101.7782), ("银川", 38.4872, 106.2309),
        ("乌鲁木齐", 43.8256, 87.6168), ("台北", 25.0330, 121.5654),
    ]

    # 路径地图使用的常见地级市候选点；不联网查询地名，避免为了标注城市额外增加 API 访问。
    MAP_CITIES = CHINA_CAPITALS + [
        ("苏州",31.2989,120.5853),("无锡",31.4912,120.3119),("常州",31.8107,119.9737),
        ("南通",31.9802,120.8943),("扬州",32.3936,119.4127),("镇江",32.1878,119.4250),
        ("宁波",29.8683,121.5440),("温州",27.9943,120.6994),("金华",29.0792,119.6474),
        ("台州",28.6564,121.4208),("绍兴",30.0303,120.5802),("嘉兴",30.7522,120.7509),
        ("芜湖",31.3525,118.4331),("安庆",30.5435,117.0638),("黄山",29.7152,118.3387),
        ("阜阳",32.8896,115.8142),("蚌埠",32.9168,117.3897),("六安",31.7357,116.5197),
        ("宿州",33.6461,116.9639),("徐州",34.2044,117.2841),("连云港",34.5967,119.2229),
        ("盐城",33.3474,120.1636),("泰州",32.4558,119.9231),("淮安",33.6104,119.0153),
        ("洛阳",34.6197,112.4540),("开封",34.7972,114.3076),("南阳",32.9908,112.5283),
        ("襄阳",32.0090,112.1224),("宜昌",30.6919,111.2865),("荆州",30.3348,112.2407),
        ("岳阳",29.3571,113.1289),("衡阳",26.8932,112.5719),("郴州",25.7706,113.0149),
        ("赣州",25.8311,114.9348),("九江",29.7051,116.0019),("上饶",28.4546,117.9434),
        ("泉州",24.8741,118.6757),("厦门",24.4798,118.0894),("漳州",24.5129,117.6471),
        ("汕头",23.3541,116.6819),("深圳",22.5431,114.0579),("珠海",22.2707,113.5767),
        ("佛山",23.0218,113.1219),("东莞",23.0207,113.7518),("惠州",23.1115,114.4152),
        ("桂林",25.2736,110.2900),("柳州",24.3255,109.4155),("三亚",18.2528,109.5119),
        ("绵阳",31.4675,104.6796),("乐山",29.5521,103.7656),("宜宾",28.7518,104.6417),
        ("泸州",28.8718,105.4423),("大理",25.6065,100.2676),("遵义",27.7257,106.9274),
        ("毕节",27.3017,105.2863),("大同",40.0768,113.3001),("临汾",36.0880,111.5189),
        ("包头",40.6574,109.8403),("榆林",38.2854,109.7346),("延安",36.5853,109.4897),
        ("天水",34.5809,105.7249),("张掖",38.9259,100.4498),("敦煌",40.1421,94.6619),
        ("喀什",39.4704,75.9898),("伊宁",43.9222,81.3163),("桂平",23.3943,110.0810),
        ("牡丹江",44.5517,129.6332),("齐齐哈尔",47.3543,123.9182),("吉林",43.8379,126.5496),
        ("锦州",41.0951,121.1270),("秦皇岛",39.9354,119.5996),("唐山",39.6305,118.1802),
        ("潍坊",36.7069,119.1618),("烟台",37.4638,121.4479),("青岛",36.0671,120.3826),
        ("临沂",35.1047,118.3564),("济宁",35.4154,116.5871),("菏泽",35.2338,115.4807),
        ("大连",38.9140,121.6147),("鞍山",41.1087,122.9946),("延吉",42.9068,129.5158),
    ]

    @staticmethod
    def _point_in_ring(lon, lat, ring):
        inside = False
        j = len(ring) - 1
        for i, pt in enumerate(ring):
            xi, yi = pt[0], pt[1]
            xj, yj = ring[j][0], ring[j][1]
            if ((yi > lat) != (yj > lat)) and (lon < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-12) + xi):
                inside = not inside
            j = i
        return inside

    @classmethod
    def _geojson_polygons(cls, geojson):
        polygons = []
        def add_geometry(geom):
            if not geom:
                return
            typ, coords = geom.get("type"), geom.get("coordinates", [])
            if typ == "Polygon":
                if coords:
                    polygons.append(coords)
            elif typ == "MultiPolygon":
                polygons.extend(coords)
        if geojson.get("type") == "FeatureCollection":
            for feat in geojson.get("features", []):
                add_geometry(feat.get("geometry"))
        elif geojson.get("type") == "Feature":
            add_geometry(geojson.get("geometry"))
        else:
            add_geometry(geojson)
        return polygons

    @classmethod
    def _point_in_china(cls, lon, lat, polygons):
        # GeoJSON polygon ring 0 is outer boundary; later rings are holes.
        for poly in polygons:
            if poly and cls._point_in_ring(lon, lat, poly[0]):
                if not any(cls._point_in_ring(lon, lat, hole) for hole in poly[1:]):
                    return True
        return False

    @staticmethod
    def _national_score(hourly, idx):
        """全国初筛：返回保守常规分；vals 同时携带上限分供地图/卡片展示。"""
        def v(key):
            arr = hourly.get(key, [])
            try:
                x = arr[idx]
                return None if x is None else float(x)
            except (IndexError, TypeError, ValueError):
                return None
        total, low, mid, high = v("cloud_cover"), v("cloud_cover_low"), v("cloud_cover_mid"), v("cloud_cover_high")
        precip = v("precipitation_probability")
        vals = {"total": total, "low": low, "mid": mid, "high": high, "precip": precip}
        if all(x is None for x in (total, low, mid, high)):
            vals.update({"upper_score": None})
            return None, vals
        t = 0 if total is None else total
        l = 0 if low is None else low
        m = 0 if mid is None else mid
        h = 0 if high is None else high
        rain = 0 if precip is None else precip
        target = min(100.0, 0.55*m + 0.75*h)
        useful = min(1.0, target / 65.0)
        coverage = max(0.0, 1.0 - abs(t - 55.0) / 100.0)
        # 常规分：对低云、极端满云、降水和缺测采取偏保守处理。
        regular = 100.0 * (0.62 * useful + 0.38 * coverage)
        regular *= (1 - min(0.55, l / 100.0 * 0.55))
        regular *= (1 - min(0.30, rain / 100.0 * 0.30))
        if total is None or low is None or (mid is None and high is None):
            regular -= 8
        if total is not None and total >= 95 and low is not None and low >= 65:
            regular -= 12
        # 上限分：放宽低云/降水/满云惩罚，但不忽略中高云不足。
        upper = 100.0 * (0.72 * useful + 0.28 * coverage)
        upper *= (1 - min(0.25, l / 100.0 * 0.25))
        upper *= (1 - min(0.12, rain / 100.0 * 0.12))
        if target < 15:
            upper = min(upper, 35)
        if mid is None and high is None:
            upper = min(upper, 55)
        regular = int(round(max(0, min(100, regular))))
        upper = int(round(max(regular, min(100, upper))))
        # 全国初筛没有路径宽度/云层高度带，不能假装已做光路追踪；但本地低云极高时
        # 仍使用统一的保守上限，避免此入口与主评分对同一低云条件给出相反结论。
        if low is not None and low >= 95:
            regular = min(regular, 18); upper = max(regular, min(upper, 30))
            vals["low_cloud_screen"] = "本地低云≥95%（无路径信息，按本地保守约束）"
        elif low is not None and low >= 85:
            regular = min(regular, 28); upper = max(regular, min(upper, 42))
            vals["low_cloud_screen"] = "本地低云≥85%（无路径信息，按本地保守约束）"
        vals.update({"upper_score": upper, "target_cloud": round(target, 1)})
        return regular, vals

    @staticmethod
    def _national_color(score):
        if score is None:
            return "#bfc5cc"
        stops = [(0, (220, 224, 230)), (20, (242, 229, 160)), (40, (247, 190, 83)),
                 (60, (244, 125, 53)), (80, (220, 62, 58)), (100, (139, 42, 112))]
        for i in range(len(stops) - 1):
            a, ca = stops[i]; b, cb = stops[i + 1]
            if score <= b:
                t = (score - a) / (b - a)
                rgb = tuple(round(ca[k] + (cb[k] - ca[k]) * t) for k in range(3))
                return "#%02x%02x%02x" % rgb
        return "#8b2a70"

    def open_national_map(self):
        try:
            target_date = datetime.strptime(self.vars["date"].get().strip(), "%Y-%m-%d").date()
        except ValueError:
            messagebox.showerror("日期错误", "请先把预报日期填写为 YYYY-MM-DD。")
            return
        delta_days = (target_date - date.today()).days
        if delta_days < 0 or delta_days > 15:
            messagebox.showwarning("日期超出预报范围", "全国地图使用 Open-Meteo 未来 16 天预报数据。请将日期设为今天至未来 15 天内。")
            return
        win = tk.Toplevel(self)
        win.title("全国火烧云潜力地图 · ECMWF / GFS × 朝霞 / 晚霞")
        win.geometry("1480x1000")
        win.minsize(1100, 760)
        outer = ttk.Frame(win, padding=10)
        outer.pack(fill="both", expand=True)
        header = ttk.Frame(outer)
        header.pack(fill="x")
        ttk.Label(header, text=f"全国火烧云潜力地图　{target_date.isoformat()}", font=("Microsoft YaHei UI", 14, "bold")).pack(side="left")
        # 网格间距由用户在 GUI 中选择；更小的间距会显著增加天气 API 请求量。
        grid_control = ttk.Frame(outer)
        grid_control.pack(fill="x", pady=(6, 2))
        ttk.Label(grid_control, text="全国地图网格间距：").pack(side="left")
        grid_step_var = tk.StringVar(value="1.25°")
        grid_step_box = ttk.Combobox(
            grid_control, textvariable=grid_step_var,
            values=["0.50°", "0.75°", "1.00°", "1.25°", "1.50°", "2.00°", "2.50°", "3.00°"],
            state="readonly", width=9
        )
        grid_step_box.pack(side="left", padx=(0, 14))
        ttk.Label(grid_control, text="地图评分：").pack(side="left")
        score_mode_var = tk.StringVar(value="常规评分")
        score_mode_box = ttk.Combobox(grid_control, textvariable=score_mode_var,
                                      values=["常规概率", "上限概率"], state="readonly", width=9)
        score_mode_box.pack(side="left", padx=(0, 10))
        ttk.Label(
            grid_control,
            text="间距越小地图越细，但查询更慢、API 请求更多；建议先试 0.75°–1.25°。",
            wraplength=900
        ).pack(side="left", fill="x", expand=True)
        status = tk.StringVar(value="先选择网格间距，再点击‘开始查询并绘图’。")
        ttk.Label(outer, textvariable=status).pack(anchor="w", pady=(4, 3))
        progress = ttk.Progressbar(outer, mode="determinate", maximum=100, value=0)
        progress.pack(fill="x", pady=(0, 6))
        selected_grid_step = {"value": 1.25}
        start_map_button = ttk.Button(grid_control, text="开始查询并绘图", style="Accent.TButton")
        start_map_button.pack(side="right", padx=(10, 0))
        canvases_frame = ttk.Frame(outer)
        canvases_frame.pack(fill="both", expand=True)
        canvases = {}
        titles = [("ec_morning", "ECMWF · 朝霞"), ("ec_evening", "ECMWF · 晚霞"),
                  ("gfs_morning", "GFS · 朝霞"), ("gfs_evening", "GFS · 晚霞")]
        for i, (key, title) in enumerate(titles):
            panel = ttk.Frame(canvases_frame, padding=4)
            panel.grid(row=i // 2, column=i % 2, sticky="nsew", padx=4, pady=4)
            ttk.Label(panel, text=title, font=("Microsoft YaHei UI", 11, "bold")).pack(anchor="w")
            canvas = tk.Canvas(panel, bg="#f7f9fb", highlightthickness=1, highlightbackground="#d8dee6", height=350)
            canvas.pack(fill="both", expand=True)
            canvases[key] = canvas
        canvases_frame.rowconfigure(0, weight=1); canvases_frame.rowconfigure(1, weight=1)
        canvases_frame.columnconfigure(0, weight=1); canvases_frame.columnconfigure(1, weight=1)
        legend = ttk.Frame(outer)
        legend.pack(fill="x", pady=(6, 0))
        leg_canvas = tk.Canvas(legend, height=42, bg="#eef2f5", highlightthickness=0)
        leg_canvas.pack(fill="x")
        ttk.Label(outer, text="颜色为 0–100 的全国初筛经验指数，不是火烧云发生概率；灰色表示数据缺失。省会点可查看该点分值与基础云况。", wraplength=1300).pack(anchor="w")

        def draw_legend():
            leg_canvas.delete("all")
            w = max(leg_canvas.winfo_width(), 600)
            x0, x1 = 40, w - 40
            n = max(1, int(x1 - x0))
            for i in range(n):
                score = 100 * i / n
                leg_canvas.create_line(x0 + i, 6, x0 + i, 24, fill=self._national_color(score))
            leg_canvas.create_text(x0, 34, text="0 · 较低", anchor="w", fill="#344054")
            leg_canvas.create_text((x0 + x1) / 2, 34, text="50 · 中等", anchor="center", fill="#344054")
            leg_canvas.create_text(x1, 34, text="100 · 较高", anchor="e", fill="#344054")
        leg_canvas.bind("<Configure>", lambda _e: draw_legend())

        map_render_data = {}
        def redraw_all_maps(_event=None):
            for key, args in list(map_render_data.items()):
                draw_map(*args)
        score_mode_box.bind("<<ComboboxSelected>>", redraw_all_maps)

        def draw_map(canvas, points, polygons, city_results, title):
            map_render_data[title] = (canvas, points, polygons, city_results, title)
            score_key = "upper_score" if score_mode_var.get() == "上限概率" else "score"
            canvas.delete("all")
            w, h = max(canvas.winfo_width(), 500), max(canvas.winfo_height(), 280)
            margin = 34
            lon_min, lon_max, lat_min, lat_max = 72.0, 135.5, 17.0, 54.5
            scale = min((w - 2 * margin) / (lon_max - lon_min), (h - 2 * margin) / (lat_max - lat_min))
            map_w, map_h = (lon_max - lon_min) * scale, (lat_max - lat_min) * scale
            ox, oy = (w - map_w) / 2, (h - map_h) / 2
            def xy(lon, lat): return ox + (lon - lon_min) * scale, oy + (lat_max - lat) * scale
            # 将稀疏规则网格双线性插值为一张细栅格图像，再一次性贴到 Canvas；
            # 插值只改善空间显示连续性，不会增加天气模型本身的信息量。
            grid_step = selected_grid_step["value"]
            regular = {}
            for p in points:
                value = p.get(score_key, p.get("score"))
                if value is None:
                    continue
                iy = round((p["lat"] - 18.0) / grid_step)
                ix = round((p["lon"] - 73.0) / grid_step)
                # 省会额外点不在规则网格上时不覆盖规则网格数据。
                if abs((18.0 + iy * grid_step) - p["lat"]) < 0.02 and abs((73.0 + ix * grid_step) - p["lon"]) < 0.02:
                    regular[(iy, ix)] = float(value)
            img_w = max(160, min(760, int(map_w)))
            img_h = max(100, min(460, int(map_h)))
            photo = tk.PhotoImage(master=canvas, width=img_w, height=img_h)
            def score_rgb(value):
                color = self._national_color(value)
                return tuple(int(color[i:i+2], 16) for i in (1, 3, 5))
            rgb_stops = [(0, (220,224,230)), (20,(242,229,160)), (40,(247,190,83)),
                         (60,(244,125,53)), (80,(220,62,58)), (100,(139,42,112))]
            def rgb_for_score(value):
                value = max(0.0, min(100.0, value))
                for j in range(len(rgb_stops)-1):
                    a, ca = rgb_stops[j]; b, cb = rgb_stops[j+1]
                    if value <= b:
                        t = (value-a)/(b-a)
                        return tuple(round(ca[k]+(cb[k]-ca[k])*t) for k in range(3))
                return rgb_stops[-1][1]
            for py in range(img_h):
                lat_v = lat_max - ((py + 0.5) / img_h) * (lat_max - lat_min)
                fy = (lat_v - 18.0) / grid_step
                iy = math.floor(fy); ty = fy - iy
                row_colors = []
                for px in range(img_w):
                    lon_v = lon_min + ((px + 0.5) / img_w) * (lon_max - lon_min)
                    fx = (lon_v - 73.0) / grid_step
                    ix = math.floor(fx); tx = fx - ix
                    vals = [regular.get((iy,ix)), regular.get((iy,ix+1)),
                            regular.get((iy+1,ix)), regular.get((iy+1,ix+1))]
                    if all(v is not None for v in vals):
                        a,b,c,d = vals
                        score_v = (a*(1-tx)*(1-ty) + b*tx*(1-ty) + c*(1-tx)*ty + d*tx*ty)
                        r,g,bv = rgb_for_score(score_v)
                        row_colors.append(f"#{r:02x}{g:02x}{bv:02x}")
                    else:
                        # 网格只在中国境内采样，国界/海岸附近经常缺少完整的四角，
                        # 这里仅在邻近 1.35 个网格间距内用最近有效格点补边，不做远距离外推。
                        nearest = None
                        nearest_d2 = 1.35 * 1.35
                        for jy in range(iy - 2, iy + 3):
                            for jx in range(ix - 2, ix + 3):
                                candidate = regular.get((jy, jx))
                                if candidate is None:
                                    continue
                                d2 = (fy - jy) ** 2 + (fx - jx) ** 2
                                if d2 < nearest_d2:
                                    nearest_d2 = d2
                                    nearest = candidate
                        if nearest is None:
                            row_colors.append("#f7f9fb")
                        else:
                            r,g,bv = rgb_for_score(nearest)
                            row_colors.append(f"#{r:02x}{g:02x}{bv:02x}")
                photo.put("{" + " ".join(row_colors) + "}", to=(0, py))
            canvas.create_image(ox, oy, image=photo, anchor="nw", tags=("heatmap",))
            canvas._heatmap_photo = photo
            # 叠加行政边界。省级 GeoJSON 轮廓若获取成功，会绘制每个省的边界。
            for poly in polygons:
                for ring in poly:
                    coords = []
                    for pt in ring:
                        lon, lat = pt[0], pt[1]
                        if lon_min - 2 <= lon <= lon_max + 2 and lat_min - 2 <= lat <= lat_max + 2:
                            px, py = xy(lon, lat); coords.extend([px, py])
                    if len(coords) >= 6:
                        canvas.create_line(*coords, fill="#536171", width=0.8, tags=("border",))
            # 省会点和标签，标签有轻微错位以减少重叠。
            for name, lat, lon in self.CHINA_CAPITALS:
                x, y = xy(lon, lat)
                res = city_results.get(name, {})
                score = res.get(score_key, res.get("score"))
                fill = self._national_color(score)
                canvas.create_oval(x-3.8, y-3.8, x+3.8, y+3.8, fill=fill, outline="#182230", width=1, tags=("city", name))
                canvas.create_text(x+5, y-5, text=name, anchor="sw", fill="#172b4d", font=("Microsoft YaHei UI", 7), tags=("citylabel", name))
                tip = (f"{name} · {title}\n常规概率：{'缺失' if res.get('score') is None else res.get('score')} / 100"
                       f"\n上限概率：{'缺失' if res.get('upper_score') is None else res.get('upper_score')} / 100"
                       f"\n总云 {self._pct(res.get('total'))} / 低云 {self._pct(res.get('low'))} / 中云 {self._pct(res.get('mid'))} / 高云 {self._pct(res.get('high'))}\n降水概率 {self._pct(res.get('precip'))}")
                canvas.tag_bind(name, "<Button-1>", lambda _e, text=tip: messagebox.showinfo("省会点详情", text, parent=win))
            canvas.create_text(w/2, h-8, text=f"中国区域示意投影 · {score_mode_var.get()}（经验指数，非概率）", fill="#667085", font=("Microsoft YaHei UI", 8))

        def worker():
            try:
                win.after(0, lambda: status.set("读取中国省级行政区边界……"))
                geo_url = "https://geo.datav.aliyun.com/areas_v3/bound/100000_full.json"
                req = urllib.request.Request(geo_url, headers={"User-Agent": "FireCloudForecast/1.1.1"})
                with limited_urlopen(req, timeout=25) as response:
                    geo = json.loads(response.read().decode("utf-8"))
                polygons = self._geojson_polygons(geo)
                if not polygons:
                    raise ValueError("中国行政区 GeoJSON 没有返回可用多边形。")
                # 使用 GUI 选择的网格间距；更小间距会增加点位数与 API 请求量。
                grid_step = selected_grid_step["value"]
                grid = []
                lat = 18.0
                while lat <= 53.0 + 1e-9:
                    lon = 73.0
                    while lon <= 134.5 + 1e-9:
                        if self._point_in_china(lon, lat, polygons):
                            grid.append((round(lat, 4), round(lon, 4)))
                        lon += grid_step
                    lat += grid_step
                cities = [(lat, lon) for _, lat, lon in self.CHINA_CAPITALS if self._point_in_china(lon, lat, polygons)]
                coords = list(dict.fromkeys(grid + cities))
                if len(coords) < 50:
                    raise ValueError("中国边界筛选后的网格点过少，请检查网络或行政区数据格式。")
                all_results = {}
                batch_count = max(1, math.ceil(len(coords) / 30))
                progress_state = {"done": 0, "total": batch_count * 2}
                def batch_progress(model_name, done_in_model, total_in_model):
                    progress_state["done"] += 1
                    done = progress_state["done"]
                    total = progress_state["total"]
                    pct = 100 * done / max(1, total)
                    win.after(0, lambda d=done, t=total, m=model_name, v=pct:
                              (progress.configure(value=v),
                               status.set(f"正在获取 {m} 天气数据……批次 {d}/{t}（缓存命中也会计入）")))
                    self._set_main_progress(pct, f"全国地图：{model_name} 数据批次 {done}/{total}")
                for model_label, model_id, prefix in [("ECMWF", "ecmwf_ifs025", "ec"), ("GFS", "ncep_gfs_global", "gfs")]:
                    win.after(0, lambda text=f"查询 {model_label} 天气数据（间距 {grid_step:g}°，共 {len(coords)} 个网格/城市点）……": status.set(text))
                    locs = self._fetch_national_weather(coords, model_id, progress_callback=lambda d, t, m=model_label: batch_progress(m, d, t))
                    for direction, event_name in [("morning", "sunrise"), ("evening", "sunset")]:
                        point_results, city_results = [], {}
                        for (lat, lon), loc in zip(coords, locs):
                            try:
                                event_dt, _az = (find_sunrise if event_name == "sunrise" else find_sunset)(target_date, 8.0, lat, lon)
                                if event_dt is None:
                                    score, vals = None, {}
                                else:
                                    event_utc = (event_dt - timedelta(hours=8)).replace(tzinfo=None)
                                    hourly = loc.get("hourly", {})
                                    times = hourly.get("time", [])
                                    if not times:
                                        score, vals = None, {}
                                    else:
                                        idx = min(range(len(times)), key=lambda i: abs((datetime.fromisoformat(times[i]) - event_utc).total_seconds()))
                                        if abs((datetime.fromisoformat(times[idx]) - event_utc).total_seconds()) > 5400:
                                            score, vals = None, {}
                                        else:
                                            score, vals = self._national_score(hourly, idx)
                                rec = {"lat": lat, "lon": lon, "score": score, **vals}
                                point_results.append(rec)
                                for name, clat, clon in self.CHINA_CAPITALS:
                                    if abs(lat-clat) < 0.0001 and abs(lon-clon) < 0.0001:
                                        city_results[name] = rec
                            except Exception:
                                point_results.append({"lat": lat, "lon": lon, "score": None})
                        all_results[f"{prefix}_{direction}"] = (point_results, city_results)
                def finish():
                    status.set(f"完成：间距 {grid_step:g}°，共 {len(coords)} 个网格/省会坐标 · {datetime.now().strftime('%H:%M:%S')} 更新。插值仅改善显示连续性。")
                    progress.configure(value=100)
                    self._set_main_progress(100, "全国地图绘制完成")
                    for key, title in titles:
                        pts, city_res = all_results[key]
                        draw_map(canvases[key], pts, polygons, city_res, title)
                    start_map_button.configure(state="normal")
                    win.update_idletasks()
                win.after(0, finish)
            except Exception as exc:
                def report_error(e=exc):
                    status.set("全国地图生成失败。可以稍后重试；相同采样数据成功获取后会在一小时内复用缓存。")
                    progress.configure(value=0)
                    self._set_main_progress(0, "全国地图任务失败")
                    start_map_button.configure(state="normal")
                    messagebox.showerror("全国地图失败", str(e), parent=win)
                win.after(0, report_error)

        def start_map_query():
            selected_grid_step["value"] = float(grid_step_var.get().replace("°", ""))
            start_map_button.configure(state="disabled")
            progress.configure(value=0)
            self._set_main_progress(0, "开始查询全国地图数据……")
            status.set(f"准备查询：网格间距 {selected_grid_step['value']:g}°……")
            import threading
            threading.Thread(target=worker, daemon=True).start()

        start_map_button.configure(command=start_map_query)

    def open_local_2day_forecast(self):
        """一键查询 GUI 当前坐标的未来四个日出/日落事件，ECMWF 与 GFS 共八项。"""
        try:
            lat = parse_float(self.vars["lat"].get(), "纬度")
            lon = parse_float(self.vars["lon"].get(), "经度")
            elevation_m = parse_float(self.vars["elevation"].get(), "海拔") if self.vars.get("elevation") and self.vars["elevation"].get().strip() else 0.0
            if not -90 <= lat <= 90 or not -180 <= lon <= 180:
                raise ValueError("纬度范围为 -90 到 90，经度范围为 -180 到 180。")
            local_now = datetime.now().astimezone()
            offset_td = local_now.utcoffset() or timedelta(0)
            utc_offset = offset_td.total_seconds() / 3600.0
            place = self.vars.get("place", tk.StringVar(value="本地坐标")).get().strip() or "本地坐标"
        except Exception as exc:
            messagebox.showerror("输入错误", str(exc), parent=self)
            return

        win = tk.Toplevel(self)
        win.title(f"{place} · 未来两日 EC/GFS 朝晚霞简报")
        win.geometry("1120x900")
        win.minsize(900, 720)
        outer = ttk.Frame(win, padding=12)
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, text=f"{place} · 本地坐标未来朝霞 / 晚霞", font=("Microsoft YaHei UI", 15, "bold")).pack(anchor="w")
        ttk.Label(outer, text=f"坐标 {lat:.4f}, {lon:.4f} · 系统本地时区 UTC{utc_offset:+g} · 按时间列出最近 4 个未来事件；每个事件分别比较 ECMWF 与 GFS。", wraplength=1060).pack(anchor="w", pady=(3, 8))
        status = tk.StringVar(value="准备获取 ECMWF 与 GFS 数据……")
        ttk.Label(outer, textvariable=status).pack(anchor="w", pady=(0, 3))
        progress = ttk.Progressbar(outer, mode="determinate", maximum=100, value=0, length=400)
        progress.pack(fill="x", pady=(0, 8))
        self._set_main_progress(0, "开始本地未来两日预报……")
        # 可滚动卡片区，避免云量/评分文字被固定行高挤出可视区域。
        body_shell = ttk.Frame(outer)
        body_shell.pack(fill="both", expand=True)
        body_canvas = tk.Canvas(body_shell, bg="#eef2f5", highlightthickness=0)
        body_scroll = ttk.Scrollbar(body_shell, orient="vertical", command=body_canvas.yview)
        body_canvas.configure(yscrollcommand=body_scroll.set)
        body_scroll.pack(side="right", fill="y")
        body_canvas.pack(side="left", fill="both", expand=True)
        cards = ttk.Frame(body_canvas)
        cards.columnconfigure(0, weight=1); cards.columnconfigure(1, weight=1)
        body_window = body_canvas.create_window((0, 0), window=cards, anchor="nw")
        cards.bind("<Configure>", lambda _e: body_canvas.configure(scrollregion=body_canvas.bbox("all")))
        body_canvas.bind("<Configure>", lambda e: body_canvas.itemconfigure(body_window, width=e.width))
        ttk.Label(cards, text="ECMWF IFS", font=("Microsoft YaHei UI", 11, "bold")).grid(row=0, column=0, sticky="w", padx=6, pady=2)
        ttk.Label(cards, text="GFS Global", font=("Microsoft YaHei UI", 11, "bold")).grid(row=0, column=1, sticky="w", padx=6, pady=2)
        card_refs = {}
        for i in range(4):
            cards.rowconfigure(i + 1, minsize=180, weight=0)
            for col, model_label in enumerate(("ECMWF", "GFS")):
                frame = tk.Frame(cards, bg="#ffffff", bd=1, relief="solid", padx=10, pady=8)
                frame.grid(row=i + 1, column=col, sticky="nsew", padx=5, pady=5)
                title_var = tk.StringVar(value=f"事件 {i+1} · {model_label}")
                score_var = tk.StringVar(value="火烧云潜力评分：等待数据")
                comment_var = tk.StringVar(value="云量与云层结构等待数据……")
                tk.Label(frame, textvariable=title_var, bg="#ffffff", fg="#172b4d",
                         font=("Microsoft YaHei UI", 11, "bold"), anchor="w", justify="left").pack(anchor="w", fill="x")
                swatch = tk.Frame(frame, width=100, height=24, bg="#bfc5cc", highlightbackground="#667085", highlightthickness=1)
                swatch.pack(anchor="w", pady=(5, 4))
                swatch.pack_propagate(False)
                tk.Label(frame, textvariable=score_var, bg="#ffffff", fg="#172b4d",
                         font=("Microsoft YaHei UI", 12, "bold"), anchor="w", justify="left").pack(anchor="w", fill="x")
                tk.Label(frame, textvariable=comment_var, bg="#ffffff", fg="#243447",
                         font=("Microsoft YaHei UI", 9), wraplength=500, justify="left", anchor="nw").pack(anchor="w", fill="x", pady=(5, 0))
                card_refs[(i, model_label)] = (title_var, score_var, comment_var, swatch)
        ttk.Button(outer, text="关闭", command=win.destroy).pack(anchor="e", pady=(8, 0))

        # 取当前时刻之后最近四个事件；每个事件分别使用两个模型评分，合计 8 项。
        events = []
        today = local_now.date()
        now_naive = local_now.replace(tzinfo=None)
        for day_offset in range(5):
            d = today + timedelta(days=day_offset)
            for key, label, fn in (("morning", "朝霞", find_sunrise), ("evening", "晚霞", find_sunset)):
                event_dt, _az = fn(d, utc_offset, lat, lon)
                if event_dt is not None and event_dt > now_naive:
                    events.append({"date": d, "key": key, "label": label, "dt": event_dt, "azimuth": _az})
        events.sort(key=lambda e: e["dt"])
        events = events[:4]
        if len(events) < 4:
            status.set("无法计算足够的未来日出/日落事件（可能位于极昼/极夜地区）。")
            return
        import threading
        def worker():
            try:
                model_specs = [("ECMWF", "ecmwf_ifs025"), ("GFS", "ncep_gfs_global")]
                results = {}
                # 低请求量折中：每个模型把四个事件的稀疏路径合并为一次天气请求。
                # 距离点 7 个；每个截面中心+左右各 20/40 km，共 5 点，四事件共 140 坐标/模型。
                # 云底剖面复用该模型本地逐小时剖面，AOD 复用下方一次本地 CAMS 查询，避免逐事件额外请求。
                path_distances = [0, 50, 100, 175, 250, 350, 450]
                path_layouts = {}
                batch_path_coords = []
                for event_index, event in enumerate(events):
                    azimuth = event.get("azimuth")
                    if azimuth is None:
                        path_layouts[event_index] = {"error": "缺少该事件太阳方位，无法建立光路采样。"}
                        continue
                    centers = [destination_point(lat, lon, azimuth, d) for d in path_distances]
                    all_coords, index_map = [], []
                    for clat, clon in centers:
                        pts = [(clat, clon)]
                        for off in (-40.0, -20.0, 20.0, 40.0):
                            bearing = (azimuth + (90.0 if off > 0 else -90.0)) % 360
                            pts.append(destination_point(clat, clon, bearing, abs(off)))
                        start_idx = len(batch_path_coords) + len(all_coords)
                        all_coords.extend(pts)
                        index_map.append((start_idx, start_idx + len(pts)))
                    path_layouts[event_index] = {"centers": centers, "index_map": index_map,
                                                 "all_coords": all_coords, "distances": path_distances}
                    batch_path_coords.extend(all_coords)

                def local_profile_for_event(hourly, idx, elevation, model_id):
                    levels = _weather_model_config(model_id)["pressure_levels"]
                    approx = {1000:110,975:320,950:500,925:800,900:1000,850:1500,800:1900,750:2500,
                              700:3000,650:3600,600:4200,550:4900,500:5600,450:6300,400:7200,
                              350:8100,300:9200,250:10400,200:11800,150:13500,100:15800,50:19300}
                    profile_levels = []
                    for level in levels:
                        def val(prefix):
                            arr = hourly.get(f"{prefix}_{level}hPa", [])
                            value = arr[idx] if idx < len(arr) else None
                            return float(value) if isinstance(value, (int, float)) and math.isfinite(float(value)) else None
                        height = val("geopotential_height")
                        if height is None:
                            height = approx.get(level)
                        profile_levels.append({"pressure_hpa": level, "height_m_asl": height,
                                               "cloud_cover": val("cloud_cover"),
                                               "relative_humidity": val("relative_humidity")})
                    estimate = estimate_cloud_base_from_profile(profile_levels, elevation or 0.0)
                    return estimate

                def score_future_event_path(event, model_id, event_aod, layout, path_locs, local_profile):
                    event_utc = (event["dt"] - timedelta(hours=utc_offset)).replace(tzinfo=None)
                    if layout.get("error"):
                        raise ValueError(layout["error"])
                    distances, centers = layout["distances"], layout["centers"]
                    all_coords, index_map = layout["all_coords"], layout["index_map"]
                    # index_map 指向合并请求的全局下标；按每个截面提取五个横向样本。
                    samples = []
                    for dist, center, (start_idx, end_idx) in zip(distances, centers, index_map):
                        records = []
                        for subcoord, loc in zip(batch_path_coords[start_idx:end_idx], path_locs[start_idx:end_idx]):
                            hourly_path = loc.get("hourly", {})
                            ts = hourly_path.get("time", [])
                            if not ts:
                                continue
                            ti = min(range(len(ts)), key=lambda j: abs((datetime.fromisoformat(ts[j]) - event_utc).total_seconds()))
                            if abs((datetime.fromisoformat(ts[ti]) - event_utc).total_seconds()) > 5400:
                                continue
                            rec = {"lat": subcoord[0], "lon": subcoord[1]}
                            for key in ("cloud_cover", "cloud_cover_low", "cloud_cover_mid", "cloud_cover_high", "visibility", "wind_speed_10m", "precipitation_probability", "precipitation"):
                                arr = hourly_path.get(key, [])
                                value = arr[ti] if ti < len(arr) else None
                                rec[key] = float(value) if isinstance(value, (int, float)) and math.isfinite(float(value)) else None
                            records.append(rec)
                        if not records:
                            raise ValueError(f"{dist} km 路径点缺少接近事件时刻的天气数据。")
                        def mean_key(key):
                            vals = [r[key] for r in records if r.get(key) is not None]
                            return sum(vals) / len(vals) if vals else None
                        transverse = records[1:5]
                        transverse_low = [r.get("cloud_cover_low") for r in transverse if r.get("cloud_cover_low") is not None]
                        offsets = [-40, -20, 20, 40]
                        samples.append({
                            "distance_km": dist, "lat": center[0], "lon": center[1],
                            "cloud_cover": mean_key("cloud_cover"), "cloud_cover_low": mean_key("cloud_cover_low"),
                            "center_cloud_cover_low": records[0].get("cloud_cover_low"),
                            "cross_track_low_cover": transverse_low,
                            "cross_track_offsets_km": offsets[:len(transverse_low)],
                            "cross_track_low_ge70_count": sum(v >= 70 for v in transverse_low),
                            "cross_track_low_ge70_fraction": (sum(v >= 70 for v in transverse_low) / len(transverse_low)) if transverse_low else None,
                            "cloud_cover_mid": mean_key("cloud_cover_mid"), "cloud_cover_high": mean_key("cloud_cover_high"),
                            "visibility_m": mean_key("visibility"), "wind_ms": mean_key("wind_speed_10m"),
                            "precipitation_probability": mean_key("precipitation_probability"),
                            "precipitation": mean_key("precipitation"), "area_sample_count": len(records),
                        })
                    direction_key = event["key"]
                    manual_base = parse_float(self.vars[f"{direction_key}_cloud_base_km"].get(), "云底高度")
                    aod_text = self.vars[f"{direction_key}_aod"].get().strip()
                    manual_aod = parse_float(aod_text, "手动 AOD") if aod_text else None
                    if manual_aod is not None and manual_aod < 0:
                        raise ValueError("AOD 不能小于 0。")
                    base_mode = self.vars["cloud_base_mode"].get()
                    effective_aod = manual_aod if manual_aod is not None else event_aod
                    profile_base = local_profile.get("estimated_base_km") if local_profile else None
                    profile_status = (local_profile.get("status", "本地剖面") if local_profile else "本地剖面缺测，使用手动回退高度")
                    profiles = [{"distance_km": d, "estimated_base_km": profile_base,
                                 "status": "本地剖面近似复用：未额外请求远端剖面" if profile_base is not None else profile_status,
                                 "levels": []} for d in distances]
                    aod_samples = [{"distance_km": d, "aod": effective_aod, "time": None} for d in distances]
                    geometry = analyze_cloud_base_geometry(
                        samples, profiles, aod_samples, event["date"], utc_offset, lat, lon,
                        base_mode, manual_base, manual_aod=manual_aod, weighted_aod=effective_aod,
                        scale_height_km=0.5,
                        event_type="sunrise" if direction_key == "morning" else "sunset",
                        ground_elevation_m=data.get("elevation_m", 0.0))
                    local_low_above_ground = has_local_low_cloud_above_ground(local_profile.get("levels") if local_profile else None)
                    inferred = infer_from_cloud_path(samples, effective_aod,
                                                     local_low_cloud_above_ground=local_low_above_ground)
                    local_geometry = next((r for r in geometry.get("rows", []) if r.get("distance_km") == 0), None)
                    reach = local_geometry.get("reach_km") if local_geometry else None
                    if not isinstance(reach, (int, float)):
                        reach = max((r.get("reach_km") or 0 for r in geometry.get("rows", [])), default=0)
                    boundaries = estimate_path_cloud_boundaries(samples, reach)
                    inferred = apply_path_score_pair(inferred, geometry, boundaries, samples=samples)
                    inferred = apply_low_cloud_screen_constraint(inferred, samples=samples, source="online_path",
                                                                 max_relevant_distance_km=reach,
                                                                 local_low_cloud_above_ground=local_low_above_ground)
                    return inferred, {"target_cloud": inferred.get("target_cloud"), "total": inferred.get("total"),
                                      "low": inferred.get("low"), "mid": inferred.get("mid"), "high": inferred.get("high"),
                                      "color_score": inferred.get("color_score"),
                                      "color_score_label": inferred.get("color_score_label"),
                                      "color_rgb": inferred.get("color_rgb"),
                                      "color_name": inferred.get("color_name"),
                                      "aod": effective_aod, "reach_km": reach,
                                      "path_samples": len(samples), "path_area_points": 5,
                                      "profile_source": "本地剖面近似复用" if profile_base is not None else "手动高度回退",
                                      "aod_source": "手动 AOD" if manual_aod is not None else "本地 CAMS AOD",
                                      "clear_gap_start_km": boundaries.get("clear_gap_start_km"),
                                      "cloud_edge_distance_km": boundaries.get("cloud_edge_distance_km")}

                # CAMS AOD 与天气模式无关：只请求一次，供四个事件共用，失败则明确按缺测处理。
                aod_times, aod_values = [], []
                try:
                    aod_params = {"latitude": f"{lat:.5f}", "longitude": f"{lon:.5f}",
                                  "hourly": "aerosol_optical_depth", "domains": "cams_global",
                                  "timezone": "UTC", "forecast_days": 5, "timeformat": "iso8601"}
                    aod_url = "https://air-quality-api.open-meteo.com/v1/air-quality?" + urllib.parse.urlencode(aod_params)
                    aod_req = urllib.request.Request(aod_url, headers={"User-Agent": "FireCloudForecast/1.4.12"})
                    aod_payload = request_json(aod_req, timeout=20, retries=0, cache_key=aod_url)
                    aod_loc = aod_payload[0] if isinstance(aod_payload, list) else aod_payload
                    aod_hourly = aod_loc.get("hourly", {})
                    aod_times = aod_hourly.get("time", [])
                    aod_values = aod_hourly.get("aerosol_optical_depth", [])
                except Exception:
                    aod_times, aod_values = [], []

                def aod_for_event(event_utc):
                    if not aod_times or not aod_values:
                        return None
                    try:
                        j = min(range(len(aod_times)), key=lambda k: abs((datetime.fromisoformat(aod_times[k]) - event_utc).total_seconds()))
                        gap = abs((datetime.fromisoformat(aod_times[j]) - event_utc).total_seconds())
                        value = aod_values[j] if j < len(aod_values) else None
                        return float(value) if gap <= 7200 and value is not None and math.isfinite(float(value)) and float(value) >= 0 else None
                    except Exception:
                        return None

                for model_index, (model_label, model_id) in enumerate(model_specs):
                    model_start = model_index * 50
                    win.after(0, lambda m=model_label: status.set(f"正在请求 {m} 逐小时云量数据……（路径数据按模型合并查询；遇到限流不自动连续重试）"))
                    self._set_main_progress(model_start + 5, f"本地未来两日：正在获取 {model_label} 数据……")
                    params = {
                        "latitude": f"{lat:.5f}", "longitude": f"{lon:.5f}",
                        "hourly": "cloud_cover,cloud_cover_low,cloud_cover_mid,cloud_cover_high,precipitation_probability,precipitation,visibility,wind_speed_10m," + ",".join(
                            f"{prefix}_{level}hPa" for level in ([1000,925,850,700,600,500,400,300,250,200,150,100,50] if model_id == "ecmwf_ifs025" else [1000,975,950,925,900,850,800,750,700,650,600,550,500,450,400,350,300,250,200])
                            for prefix in ("cloud_cover", "relative_humidity", "geopotential_height")), 
                        "models": model_id, "timezone": "UTC", "forecast_days": 4, "timeformat": "iso8601",
                    }
                    url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(params)
                    req = urllib.request.Request(url, headers={"User-Agent": "FireCloudForecast/1.4.24"})
                    # 不在 429 后循环重试，避免把配额不足变成更多请求。
                    payload = request_json(req, timeout=45, retries=0, cache_key=url)
                    loc = payload[0] if isinstance(payload, list) else payload
                    hourly = loc.get("hourly", {})
                    times = hourly.get("time", [])
                    # 每个模型只发起一次合并路径天气请求，避免每个事件分别请求。
                    path_locs = []
                    path_error = None
                    win.after(0, lambda m=model_label: status.set(f"{m} 本地数据已返回，正在获取四个事件合并后的路径天气（仅 1 次请求）……"))
                    try:
                        if not batch_path_coords:
                            raise ValueError("没有可用的路径坐标。")
                        cloud_hourly = "cloud_cover,cloud_cover_low,cloud_cover_mid,cloud_cover_high,visibility,wind_speed_10m,precipitation_probability,precipitation"
                        params_path = {
                            "latitude": ",".join(f"{x[0]:.5f}" for x in batch_path_coords),
                            "longitude": ",".join(f"{x[1]:.5f}" for x in batch_path_coords),
                            "hourly": cloud_hourly, "models": model_id, "timezone": "UTC",
                            "forecast_days": 4, "past_hours": 36, "timeformat": "iso8601",
                        }
                        path_url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(params_path)
                        path_req = urllib.request.Request(path_url, headers={"User-Agent": "FireCloudForecast/1.4.24"})
                        path_payload = request_json(path_req, timeout=45, retries=0, cache_key=path_url)
                        path_locs = path_payload if isinstance(path_payload, list) else [path_payload]
                        if len(path_locs) != len(batch_path_coords):
                            raise ValueError(f"合并路径天气接口返回 {len(path_locs)} 个位置，预期 {len(batch_path_coords)} 个。")
                    except Exception as exc:
                        path_error = str(exc)
                    for i, event in enumerate(events):
                        event_utc = (event["dt"] - timedelta(hours=utc_offset)).replace(tzinfo=None)
                        if not times:
                            score, vals = None, {}
                        else:
                            idx = min(range(len(times)), key=lambda j: abs((datetime.fromisoformat(times[j]) - event_utc).total_seconds()))
                            if abs((datetime.fromisoformat(times[idx]) - event_utc).total_seconds()) > 5400:
                                score, vals = None, {}
                            else:
                                # 本地两日预测优先使用 GUI 中选定/手动修改的观测点海拔。
                                loc_elevation = elevation_m
                                if not isinstance(loc_elevation, (int, float)) or not math.isfinite(loc_elevation):
                                    loc_elevation = 0.0
                                event_aod = aod_for_event(event_utc)
                                try:
                                    if path_error:
                                        raise RuntimeError("合并路径查询失败：" + path_error)
                                    layout = path_layouts.get(i, {"error": "路径配置缺失"})
                                    # 使用本地模式已返回的气压层资料推算本地云底；不再为每个事件单独查询远端剖面。
                                    local_profile = local_profile_for_event(hourly, idx, loc_elevation, model_id)
                                    inferred, geometry_info = score_future_event_path(
                                        event, model_id, event_aod, layout, path_locs, local_profile)
                                    score = inferred.get("regular_score")
                                    vals = {
                                        "total": inferred.get("total"), "low": inferred.get("low"),
                                        "mid": inferred.get("mid"), "high": inferred.get("high"),
                                        "precip": (hourly.get("precipitation_probability", [])[idx]
                                                   if idx < len(hourly.get("precipitation_probability", [])) else None),
                                        "upper_score": inferred.get("upper_score"),
                                        "target_cloud": inferred.get("target_cloud"),
                                        "aod": geometry_info.get("aod"), **geometry_info,
                                    }
                                except Exception as path_exc:
                                    score, vals = None, {"path_error": str(path_exc)}
                        results[(i, model_label)] = (score, vals)
                    self._set_main_progress(model_start + 50, f"本地未来两日：{model_label} 数据处理完成")
                    win.after(0, lambda v=model_start + 50: progress.configure(value=v))
                def finish():
                    progress.configure(value=100, maximum=100)
                    self._set_main_progress(100, "本地未来两日预报完成")
                    for i, event in enumerate(events):
                        event_title = f"{event['date'].strftime('%m-%d')} {event['label']} · {event['dt'].strftime('%H:%M')}"
                        for model_label in ("ECMWF", "GFS"):
                            score, vals = results[(i, model_label)]
                            title_var, score_var, comment_var, swatch = card_refs[(i, model_label)]
                            title_var.set(event_title + " · " + model_label)
                            color_rgb = vals.get("color_rgb")
                            color = self._hex(color_rgb) if isinstance(color_rgb, (tuple, list)) and len(color_rgb) == 3 else self._national_color(score)
                            swatch.configure(bg=color)
                            if score is None:
                                score_var.set("评分：路径数据不足，暂不评分")
                                err = vals.get("path_error")
                                comment_var.set(("路径采样失败：" + err) if err else "该时刻附近没有可用的逐小时预报数据。")
                                continue
                            upper_score = vals.get("upper_score")
                            color_score = vals.get("color_score")
                            score_var.set(f"发生概率估计*：{score}%　｜　有利情景上限：{upper_score if upper_score is not None else '—'}%　｜　色彩指数：{color_score if color_score is not None else '—'}/100")
                            total, low, mid, high, precip = (vals.get(k) for k in ("total", "low", "mid", "high", "precip"))
                            if score >= 75: lead = "常规判断：当前证据较有利，值得重点留意。"
                            elif score >= 55: lead = "常规判断：有一定机会，建议临近再确认。"
                            elif score >= 35: lead = "常规判断：条件一般，可作为备选。"
                            else: lead = "常规判断：当前证据偏弱；可同时参考上限评分。"
                            known_layers = [("低云", low), ("中云", mid), ("高云", high)]
                            known_layers = [(name, value) for name, value in known_layers if value is not None]
                            if not known_layers:
                                cloud_tendency = "云型倾向：云层分项缺测，无法判断。"
                            else:
                                dominant_name, dominant_value = max(known_layers, key=lambda item: item[1])
                                if dominant_name == "低云" and dominant_value >= 45:
                                    cloud_tendency = "云型倾向：低云占比较高，可能遮挡天空或压低霞光观感。"
                                elif dominant_name == "中云" and dominant_value >= 35:
                                    cloud_tendency = "云型倾向：中云较突出，若云隙与云底高度合适，可能有利于霞光显色。"
                                elif dominant_name == "高云" and dominant_value >= 35:
                                    cloud_tendency = "云型倾向：高云较突出，可能出现高空染色；若云层过薄，视觉效果也可能偏弱。"
                                elif max(value for _, value in known_layers) < 20:
                                    cloud_tendency = "云型倾向：低/中/高云量都偏少，可供着色的云体可能不足。"
                                else:
                                    cloud_tendency = f"云型倾向：{dominant_name}相对占优，需结合云层形态和实际云底判断。"
                            aod_value = vals.get("aod")
                            aod_text = "—" if aod_value is None else f"{aod_value:.2f}"
                            details = (
                                f"{lead}\n"
                                f"云量：总云 {self._pct(total)} ｜ 低云 {self._pct(low)} ｜ 中云 {self._pct(mid)} ｜ 高云 {self._pct(high)}\n"
                                f"降水概率：{self._pct(precip)} ｜ AOD：{aod_text}\n"
                                f"云底绝对海拔：{('约 '+format(vals.get('cloud_base_km'), '.2f')+' km ASL' if vals.get('cloud_base_km') is not None else '不可用')}；理论照明距离：{('约 '+format(vals.get('reach_km'), '.0f')+' km' if vals.get('reach_km') is not None else '不可用')}\n"
                                f"色彩倾向：{vals.get('color_name') or '待估'}；色彩评分是独立的经验指数。\n"
                                f"{cloud_tendency}\n"
                                "发生评分与色彩评分使用统一核心；颜色色块来自云况/能见度/AOD和低云屏障，不再用发生评分直接着色。\n"
                                "两日预测仍使用本地剖面近似复用，远端云底与光路信息少于指定日期详细路径；云隙项按当前路径证据判断。\n"
                                "注：发生评分不是经历史样本校准的统计概率；色彩评分也不是精确的色彩饱和度/红霞面积预测。"
                            )
                            comment_var.set(details)
                    status.set("完成：共 8 项（4 个未来事件 × ECMWF/GFS）；每个模型合并 1 次路径天气请求。云底剖面/AOD 复用本地值，精度与单日详细路径仍可能有差异；分数不是发生概率。")
                win.after(0, finish)
            except Exception as exc:
                msg = str(exc)
                self._set_main_progress(0, "本地未来两日预报失败")
                win.after(0, lambda m=msg: status.set("获取失败：" + m))
                win.after(0, lambda m=msg: messagebox.showerror("本地两日预报失败", m, parent=win))
        threading.Thread(target=worker, daemon=True).start()

    @staticmethod
    def _pct(value):
        return "—" if value is None else f"{value:.0f}%"

    @staticmethod
    def _fetch_national_weather(coords, model_id, progress_callback=None):
        """分批查询全国天气；遇到 429 时先退避，再自动拆小批次重试。可回报外层批次进度。"""
        all_locations = []
        # 60 个位置 × 16 天逐小时数据的响应体较大；用较小批次降低单次请求负担。
        batch_size = 30

        def fetch_batch(batch):
            cache_key = (model_id, tuple((round(x[0], 4), round(x[1], 4)) for x in batch))
            cached = _NATIONAL_WEATHER_CACHE.get(cache_key)
            if cached and time.time() - cached[0] < _NATIONAL_CACHE_TTL_SECONDS:
                return list(cached[1])

            params = {
                "latitude": ",".join(f"{x[0]:.4f}" for x in batch),
                "longitude": ",".join(f"{x[1]:.4f}" for x in batch),
                "hourly": "cloud_cover,cloud_cover_low,cloud_cover_mid,cloud_cover_high,precipitation_probability",
                "models": model_id, "timezone": "UTC", "forecast_days": 16, "timeformat": "iso8601",
            }
            url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(params)
            last_429 = None
            for attempt in range(3):
                req = urllib.request.Request(url, headers={"User-Agent": "FireCloudForecast/1.3.1"})
                try:
                    payload = request_json(req, timeout=50, cache_key=url)
                    locs = payload if isinstance(payload, list) else [payload]
                    if len(locs) != len(batch):
                        raise ValueError(f"全国地图天气接口返回 {len(locs)} 个位置，预期 {len(batch)} 个。")
                    _NATIONAL_WEATHER_CACHE[cache_key] = (time.time(), locs)
                    return locs
                except urllib.error.HTTPError as exc:
                    if exc.code != 429:
                        raise
                    last_429 = exc
                    retry_after = exc.headers.get("Retry-After")
                    try:
                        delay = min(90, max(5, int(retry_after))) if retry_after else (8, 20, 35)[attempt]
                    except (TypeError, ValueError):
                        delay = (8, 20, 35)[attempt]
                    if attempt < 2:
                        time.sleep(delay)

            # 若大批次持续被拒绝，拆成两半后再请求；单点仍被限流时，保留原始错误提示。
            if len(batch) > 1:
                midpoint = len(batch) // 2
                left = fetch_batch(batch[:midpoint])
                right = fetch_batch(batch[midpoint:])
                combined = left + right
                _NATIONAL_WEATHER_CACHE[cache_key] = (time.time(), combined)
                return combined
            raise last_429 or RuntimeError("天气接口请求失败，请稍后重试。")

        batches = [coords[start:start + batch_size] for start in range(0, len(coords), batch_size)]
        for batch_index, batch in enumerate(batches, start=1):
            all_locations.extend(fetch_batch(batch))
            if progress_callback:
                try:
                    progress_callback(batch_index, len(batches))
                except Exception:
                    pass
        return all_locations



    def show_path_cloud_map(self, direction_key):
        """在经纬网地理俯视底图上显示现有空间采样中的低/中/高云分布。"""
        result = getattr(self, "direction_results", {}).get(direction_key)
        if not result:
            messagebox.showinfo("尚无数据", "请先查询朝霞与晚霞，再查看地图云层分布。")
            return
        raw_details = result.get("raw_details", [])
        records = [rec for group in raw_details for rec in group.get("records", [])]
        if not records:
            messagebox.showinfo("空间数据不足", "本次查询没有保留可绘制的周边空间采样点，请重新查询后再试。")
            return
        title = "朝霞地图俯视云层分布" if direction_key == "morning" else "晚霞地图俯视云层分布"
        win = tk.Toplevel(self)
        win.title(title)
        win.geometry("1120x780")
        win.minsize(760, 540)
        outer = ttk.Frame(win, padding=10)
        outer.pack(fill="both", expand=True)
        note = ("采样云图：蓝色低云、紫色中云、橙色高云；云量越高越浓。"
                "只在已采样的约30 km走廊内平滑插值，外侧透明；不代表 Windy 连续模式网格或卫星实况。")
        ttk.Label(outer, text=note, wraplength=1080).pack(anchor="w", pady=(0, 6))
        controls = ttk.Frame(outer)
        controls.pack(fill="x", pady=(0, 5))
        ttk.Label(controls, text="云图图层：").pack(side="left")
        layer_var = tk.StringVar(value="综合")
        layer_select = ttk.Combobox(controls, textvariable=layer_var, values=("综合", "低云", "中云", "高云"), width=10, state="readonly")
        layer_select.pack(side="left", padx=(0, 12))
        ttk.Label(controls, text="云图仅在采样点约30 km内插值，未采样区域透明；不增加 API 请求。", foreground="#64748b").pack(side="left")
        map_row = ttk.Frame(outer)
        map_row.pack(fill="both", expand=True)
        canvas = tk.Canvas(map_row, bg="#f4f7f5", highlightthickness=1, highlightbackground="#cbd5e1")
        canvas.pack(side="left", fill="both", expand=True)
        height_bar = tk.Canvas(map_row, width=118, bg="#f4f7f5", highlightthickness=0)
        height_bar.pack(side="right", fill="y", padx=(8, 0))
        def draw_height_bar(_event=None):
            height_bar.delete("all")
            bh = height_bar.winfo_height()
            x0, x1 = 8, 28
            y0, y1 = 42, max(120, bh-70)
            # 连续混合色带：中云偏橙，高云偏紫；低云独立显示为蓝色。
            c0, c1 = (246, 189, 96), (139, 101, 189)
            steps = max(30, int(y1-y0))
            for i in range(steps):
                t = i / max(1, steps-1)
                rgb = tuple(round(c0[j]*(1-t)+c1[j]*t) for j in range(3))
                col = "#%02x%02x%02x" % rgb
                yy = y0 + (y1-y0)*i/steps
                yy2 = y0 + (y1-y0)*(i+1)/steps + 1
                height_bar.create_rectangle(x0, yy, x1, yy2, fill=col, outline=col)
            height_bar.create_text(58, 18, text="中高云色带", font=("Microsoft YaHei UI", 9, "bold"), fill="#334155")
            height_bar.create_text(34, y0, text="高云占比高", anchor="w", font=("Microsoft YaHei UI", 8), fill="#334155")
            height_bar.create_text(34, y1, text="中云占比高", anchor="w", font=("Microsoft YaHei UI", 8), fill="#334155")
            height_bar.create_rectangle(8, y1+22, 28, y1+36, fill="#8ec5ed", outline="#8ec5ed")
            height_bar.create_text(34, y1+29, text="低云", anchor="w", font=("Microsoft YaHei UI", 8), fill="#334155")
        height_bar.bind("<Configure>", draw_height_bar)
        legend = ttk.Frame(outer)
        legend.pack(fill="x", pady=(6, 0))
        for color, label in (("#8ec5ed", "低云（独立蓝色）"), ("#d99c76", "中高云混合色带见右侧"), ("#d94841", "观测点/日出日落方向")):
            sw = tk.Canvas(legend, width=18, height=12, highlightthickness=0, bg="#f4f7f5")
            sw.create_rectangle(1, 1, 17, 11, fill=color, outline=color)
            sw.pack(side="left", padx=(7, 3))
            ttk.Label(legend, text=label).pack(side="left", padx=(0, 12))

        # 根据当前数据范围自动设定地理视野；经度按 cos(latitude) 修正比例，避免高纬度变形。
        lats = [r["lat"] for r in records if isinstance(r.get("lat"), (int, float))]
        lons = [r["lon"] for r in records if isinstance(r.get("lon"), (int, float))]
        if not lats or not lons:
            messagebox.showinfo("坐标缺失", "采样点没有有效经纬度，无法绘制地图。")
            win.destroy()
            return
        # 若常见城市距采样路径不超过 120 km，也纳入视野范围，便于显示真实城市位置。
        center_samples_for_bounds = [r for r in result.get("samples", [])
                                     if isinstance(r.get("lat"), (int,float)) and isinstance(r.get("lon"), (int,float))]
        def _city_distance_km(lat1, lon1, lat2, lon2):
            mean_lat = math.radians((lat1 + lat2) / 2)
            return math.hypot((lon2-lon1)*111.32*math.cos(mean_lat), (lat2-lat1)*111.32)
        for _city_name, city_lat, city_lon in self.MAP_CITIES:
            if any(_city_distance_km(city_lat, city_lon, sm["lat"], sm["lon"]) <= 120
                   for sm in center_samples_for_bounds):
                lats.append(city_lat); lons.append(city_lon)
        min_lat, max_lat = min(lats), max(lats)
        min_lon, max_lon = min(lons), max(lons)
        pad_lat = max(0.15, (max_lat-min_lat)*0.10)
        pad_lon = max(0.15, (max_lon-min_lon)*0.10)
        min_lat -= pad_lat; max_lat += pad_lat
        min_lon -= pad_lon; max_lon += pad_lon
        origin = result.get("origin", (sum(lats)/len(lats), sum(lons)/len(lons)))
        azimuth = result.get("azimuth", 0.0)
        bounds = result.get("boundaries", {})

        _map_cache = {"photo": None, "image": None}
        def save_png():
            if _map_cache["image"] is None:
                return
            filename = filedialog.asksaveasfilename(parent=win, defaultextension=".png", filetypes=[("PNG image", "*.png")], initialfile="BurningSky_CloudMap_" + direction_key + ".png")
            if filename:
                _map_cache["image"].save(filename)
        ttk.Button(controls, text="保存云图 PNG", command=save_png).pack(side="right")
        def draw(_event=None):
            canvas.delete("all")
            w, h = canvas.winfo_width(), canvas.winfo_height()
            left, right, top, bottom = 64, 26, 28, 48
            pw, ph = max(100, w-left-right), max(100, h-top-bottom)
            lat_mid = (min_lat+max_lat)/2
            coslat = max(0.15, math.cos(math.radians(lat_mid)))
            lon_span = max(1e-5, (max_lon-min_lon)*coslat)
            lat_span = max(1e-5, max_lat-min_lat)
            scale = min(pw/lon_span, ph/lat_span)
            used_w, used_h = lon_span*scale, lat_span*scale
            xoff = left+(pw-used_w)/2
            yoff = top+(ph-used_h)/2
            def xy(lat, lon):
                return xoff+(lon-min_lon)*coslat*scale, yoff+(max_lat-lat)*scale
            # 经纬网底图
            lat_step = 0.25 if lat_span < 2 else (0.5 if lat_span < 5 else 1.0)
            lon_step = 0.25 if (max_lon-min_lon) < 2 else (0.5 if (max_lon-min_lon) < 5 else 1.0)
            first_lat = math.ceil(min_lat/lat_step)*lat_step
            v = first_lat
            while v <= max_lat:
                x1,y=xy(v,min_lon); x2,_=xy(v,max_lon)
                canvas.create_line(x1,y,x2,y,fill="#d8e0df",dash=(2,4))
                canvas.create_text(left-8,y,text=f"{v:.2f}°",anchor="e",fill="#52616b",font=("Microsoft YaHei UI",8))
                v += lat_step
            first_lon = math.ceil(min_lon/lon_step)*lon_step
            v = first_lon
            while v <= max_lon:
                x,y1=xy(max_lat,v); _,y2=xy(min_lat,v)
                canvas.create_line(x,y1,x,y2,fill="#d8e0df",dash=(2,4))
                canvas.create_text(x,top+ph+16,text=f"{v:.2f}°",anchor="n",fill="#52616b",font=("Microsoft YaHei UI",8))
                v += lon_step
            # Offline geography: coastlines / borders from bundled Natural Earth simplified geometry.
            try:
                _coast_file = os.path.join(os.path.dirname(__file__), "burning_sky", "world_coast_simplified.json")
                with open(_coast_file, encoding="utf-8") as _f:
                    _shapes = json.load(_f)
                for _shape in _shapes:
                    _polys = _shape["coordinates"] if _shape["type"] == "MultiPolygon" else [_shape["coordinates"]]
                    for _poly in _polys:
                        _ring = _poly[0]
                        if not _ring: continue
                        if max(q[0] for q in _ring)<min_lon or min(q[0] for q in _ring)>max_lon or max(q[1] for q in _ring)<min_lat or min(q[1] for q in _ring)>max_lat:continue
                        _coords = [xy(q[1],q[0]) for q in _ring]
                        canvas.create_line(*[v for pt in _coords for v in pt],fill="#9aa9a4",width=1)
            except (OSError, ValueError, KeyError, TypeError):
                pass
            # Smooth cloud field only within measured corridor. Outside is transparent.
            if Image is not None:
                try:
                    from PIL import ImageTk
                    from burning_sky.cloud_map_view import cloud_overlay
                    _overlay = cloud_overlay(records,(min_lat,max_lat,min_lon,max_lon),max(1,int(used_w)),max(1,int(used_h)),layer_var.get())
                    _map_cache["image"] = _overlay
                    _map_cache["photo"] = ImageTk.PhotoImage(_overlay,master=win)
                    canvas.create_image(xoff,yoff,anchor="nw",image=_map_cache["photo"])
                except Exception as exc:
                    canvas.create_text(left+8,top+12,text=f"云图绘制失败：{exc}",anchor="nw",fill="#a33")
            # 绘制采样路径（中心点连线），仅表示采样方向，不是光线的三维轨迹。
            center_samples = sorted(result.get("samples", []), key=lambda r: r.get("distance_km", 0))
            path_points = [xy(r["lat"], r["lon"]) for r in center_samples if isinstance(r.get("lat"), (int, float)) and isinstance(r.get("lon"), (int, float))]
            if len(path_points) >= 2:
                canvas.create_line(*[coord for point in path_points for coord in point], fill="#64748b", dash=(4, 3), width=1.5)

            # 城市标注：固定标出用户输入的本地名称，再挑选沿路径附近、彼此间距足够的城市。
            # 这使用脚本内置的常见城市坐标，不会为地图标签额外访问地名 API。
            ox, oy = xy(origin[0], origin[1])
            place_name = self.vars.get("place").get().strip() if getattr(self, "vars", None) and self.vars.get("place") else "本地"
            canvas.create_oval(ox-5, oy-5, ox+5, oy+5, fill="#d94841", outline="white", width=1.5)
            canvas.create_text(ox+8, oy-10, text=f"{place_name}（本地）", anchor="sw", fill="#9f2525",
                               font=("Microsoft YaHei UI", 9, "bold"), tags=("citylabel", "originlabel"))
            def approx_km(lat1, lon1, lat2, lon2):
                mean_lat = math.radians((lat1+lat2)/2)
                dx = (lon2-lon1)*111.32*math.cos(mean_lat)
                dy = (lat2-lat1)*111.32
                return math.hypot(dx, dy)
            candidates = []
            for city_name, city_lat, city_lon in self.MAP_CITIES:
                if city_name == place_name:
                    continue
                nearest = None
                for sample in center_samples:
                    if not isinstance(sample.get("lat"), (int,float)) or not isinstance(sample.get("lon"), (int,float)):
                        continue
                    off_km = approx_km(city_lat, city_lon, sample["lat"], sample["lon"])
                    if nearest is None or off_km < nearest[0]:
                        nearest = (off_km, float(sample.get("distance_km", 0)), sample)
                if nearest:
                    candidates.append((nearest[0], nearest[1], city_name, city_lat, city_lon))
            # 优先沿线 120 km 内的城市；至少再标一个最近城市，避免地图只剩本地标签。
            candidates.sort(key=lambda x: (x[0] > 120, x[0], x[1]))
            selected = []
            for item in candidates:
                off_km, along_km, city_name, city_lat, city_lon = item
                if off_km > 180 and selected:
                    continue
                if all(abs(along_km - old[1]) >= 70 for old in selected):
                    selected.append(item)
                if len(selected) >= 4:
                    break
            if not selected and candidates:
                selected = [candidates[0]]
            for off_km, along_km, city_name, city_lat, city_lon in selected:
                cx, cy = xy(city_lat, city_lon)
                # 若城市离路径有一定距离，用细虚线连到路径最近采样点，避免误以为城市正好位于路径上。
                nearest_sample = min(center_samples, key=lambda sm: approx_km(city_lat, city_lon, sm.get("lat", city_lat), sm.get("lon", city_lon))) if center_samples else None
                if nearest_sample and off_km > 12:
                    sx, sy = xy(nearest_sample["lat"], nearest_sample["lon"])
                    canvas.create_line(cx, cy, sx, sy, fill="#6b7280", dash=(2,3), width=1)
                canvas.create_oval(cx-3, cy-3, cx+3, cy+3, fill="#344054", outline="white", width=1)
                label = city_name if off_km <= 12 else f"{city_name}（偏离路径约{off_km:.0f}km）"
                canvas.create_text(cx+5, cy-5, text=label, anchor="sw", fill="#263548",
                                   font=("Microsoft YaHei UI", 8, "bold"), tags=("citylabel", city_name))
            # 绘制观测点与太阳方位箭头
            ox,oy = xy(origin[0],origin[1])
            canvas.create_oval(ox-5,oy-5,ox+5,oy+5,fill="#d94841",outline="white",width=1.5)
            canvas.create_text(ox+8,oy-9,text="观测点",anchor="sw",fill="#9f2525",font=("Microsoft YaHei UI",9,"bold"))
            # 方位角按地理北顺时针，长度只作方向提示。
            arrow_len = min(pw,ph)*0.18
            ar = math.radians(azimuth)
            ex = ox + math.sin(ar)*arrow_len
            ey = oy - math.cos(ar)*arrow_len
            canvas.create_line(ox,oy,ex,ey,fill="#d94841",width=2,arrow="last")
            canvas.create_text(ex,ey,text=f"日出/日落方向 {azimuth:.0f}°",anchor="s",fill="#9f2525",font=("Microsoft YaHei UI",9,"bold"))
            # 沿路径边界仅标记对应采样点位置，避免误画成连续真实云缘。
            sample_by_dist = {r.get("distance_km"):r for r in result.get("samples",[])}
            for key,color,label in (("fire_cloud_range_km","#0f766e","火烧云范围"),("cloud_edge_distance_km","#b45309","云边距")):
                d = bounds.get(key)
                if d is None or d not in sample_by_dist:
                    continue
                sm = sample_by_dist[d]
                x,y = xy(sm["lat"],sm["lon"])
                canvas.create_oval(x-5,y-5,x+5,y+5,fill=color,outline="white",width=1)
                canvas.create_text(x+7,y+8,text=f"{label} {d}km",anchor="nw",fill=color,font=("Microsoft YaHei UI",8,"bold"))
            canvas.create_text(left+pw-4,top+4,text="北 ↑",anchor="ne",fill="#334155",font=("Microsoft YaHei UI",10,"bold"))
        canvas.bind("<Configure>", draw)
        layer_select.bind("<<ComboboxSelected>>", draw)
        win.after(80, draw)


    def show_2d_illumination(self, direction_key):
        """Open the actual independent 16-target spherical-light compass for this result.

        The old four-lateral-probe figure is intentionally NOT used here: it
        requires a traditional clear gap and is not the 360-degree experiment.
        """
        result = getattr(self, 'direction_results', {}).get(direction_key)
        if not result:
            messagebox.showinfo('尚无数据', '请先完成相应的单次朝霞或晚霞查询。')
            return
        from burning_sky.experimental_compass360 import launch_desktop
        from datetime import datetime
        origin = result.get('origin')
        event_dt = result.get('event_dt')
        if isinstance(event_dt, str):
            try:
                event_dt = datetime.fromisoformat(event_dt)
            except ValueError:
                event_dt = None
        if not origin or event_dt is None:
            messagebox.showerror('缺少参数', '当前单次结果缺少精确观测坐标或事件时间。')
            return
        # Take model metadata captured with THIS result, not mutable left-form
        # controls that may have been changed after the query.
        model_id = result.get('query_model_id')
        model_label = result.get('query_model_label') or self.vars['weather_model'].get()
        if not model_id:
            model_id = _weather_model_id_from_label(model_label)
        if model_id not in ('ecmwf_ifs025', 'ncep_gfs_global'):
            messagebox.showwarning('实验支持范围', '360°受光实验目前支持EC/GFS。')
            return
        label = '朝霞' if direction_key == 'morning' else '晚霞'
        initial_hour = max(0, min(23, event_dt.hour + (1 if event_dt.minute >= 30 else 0)))
        launch_desktop(
            self, model_id, float(origin[0]), float(origin[1]),
            event_dt.date().isoformat(), event_hour=initial_hour,
            direction_label=label, model_label=model_label,
            event_time=event_dt.strftime('%H:%M'),
        )

    def show_path_cloud_profile(self, direction_key):
        """球面光线与云量灰阶剖面，图形诊断不影响预测。"""
        result = getattr(self, "direction_results", {}).get(direction_key)
        if not result:
            messagebox.showinfo("尚无数据", "请先查询朝霞与晚霞，再绘制路径云层剖面。")
            return
        profiles = result.get("profiles", [])
        samples = result.get("samples", [])
        profile_by_distance = {p.get("distance_km"): p for p in profiles}
        chart_profiles = []
        used_fallback = False
        for sm in sorted(samples, key=lambda x: x.get("distance_km", 0)):
            prof = profile_by_distance.get(sm.get("distance_km"), {})
            # Display-only fallback: pressure levels may exist but contain no
            # detectable cloud even when the independent layer-cover forecast does.
            # Do not feed these illustrative layers into the physical ray tracer.
            pressure_has_cloud = any(
                isinstance(lv.get("cloud_cover"), (int, float)) and lv["cloud_cover"] >= 25
                for lv in prof.get("levels", [])
            )
            layer_has_cloud = any(
                isinstance(sm.get(key), (int, float)) and sm[key] >= 10
                for key in ("cloud_cover_low", "cloud_cover_mid", "cloud_cover_high")
            )
            if prof.get("levels") and (pressure_has_cloud or not layer_has_cloud):
                chart_profiles.append(prof)
                continue
            # API 剖面缺失时，利用已有低/中/高云量绘制粗略高度带，保证图仍可用。
            used_fallback = True
            levels = []
            for key, height, pressure in (("cloud_cover_low", 1.0, 850), ("cloud_cover_mid", 4.5, 600), ("cloud_cover_high", 8.5, 300)):
                amount = sm.get(key)
                if isinstance(amount, (int, float)):
                    levels.append({"height_agl_km": height, "cloud_cover": amount,
                                   "relative_humidity": None, "pressure_hpa": pressure,
                                   "cloudy_candidate": amount >= 25})
            chart_profiles.append({"distance_km": sm.get("distance_km"), "estimated_base_km": None,
                                   "status": "分层云量高度带近似（剖面数据缺失）", "levels": levels,
                                   "fallback_layer_bands": True})
        raw_profiles = result.get("raw_profiles") or []
        view_var = tk.StringVar(value="reconstructed")
        valid = [p for p in chart_profiles if p.get("levels")]
        if len(valid) < 1:
            messagebox.showinfo("剖面数据不足", "本次既没有有效气压层剖面，也没有可用的低/中/高云量数据，暂时无法绘图。")
            return
        title = "朝霞剖面图" if direction_key == "morning" else "晚霞剖面图"
        win = tk.Toplevel(self)
        win.title(title)
        win.geometry("1080x700")
        win.minsize(780, 500)
        outer = ttk.Frame(win, padding=10)
        outer.pack(fill="both", expand=True)
        note = ("横轴：沿太阳方向的地表距离；纵轴：相对当地球面的高度。灰阶表示云量。"
                "仅绘制连续有效光束的上下临界紫线，并在两线之间填充紫红散点；"
                "严格验证曲线为紫色实线；逐分钟解析球面几何候选为紫色虚线，绝不冒充严格验证。"
                "所有紫色线均使用实际计算的太阳角度、目标云高及球面几何生成；没有轨迹数据则不画。" +
                ("部分点的气压层未识别出云，绘图使用估算高度带；请查看云高来源统计。" if used_fallback else ""))
        ttk.Label(outer, text=note, wraplength=1020).pack(anchor="w", pady=(0, 6))
        ttk.Label(outer, text=("Debug16 视野建议：以太阳方位为中心±15°、半径随云层可见性延伸至最多约300–350km；"
                              "30km仅作为近景细采样圈。当前气象输入仍是中心线一维剖面，尚不能计算真实扇形云面积或更新常规概率。"),
                  wraplength=1020, foreground="#7c3aed").pack(anchor="w", pady=(0, 6))
        views = ttk.Frame(outer)
        views.pack(anchor="w", pady=(0,5))
        ttk.Radiobutton(views,text="三级重建云场",variable=view_var,value="reconstructed",command=lambda: draw()).pack(side="left",padx=(0,12))
        ttk.Radiobutton(views,text="原始气压层",variable=view_var,value="raw",command=lambda: draw()).pack(side="left")
        canvas = tk.Canvas(outer, bg="#fbfcfe", highlightthickness=1, highlightbackground="#cbd5e1")
        canvas.pack(fill="both", expand=True)
        # The raytrace debug is the source of truth for blockage labels.
        ray_records = []
        ray_file = (result.get("inferred") or {}).get("spherical_raytrace_debug_json")
        if ray_file and os.path.isfile(ray_file):
            try:
                with open(ray_file, encoding="utf-8") as fp:
                    ray_records = json.load(fp).get("results", [])
            except (OSError, ValueError, TypeError):
                pass
        if ray_records:
            n = min(35, len(ray_records))
            # Include the geometric tangent and the first blocked/clear boundaries,
            # not just evenly spaced timestamps that may all look nearly straight.
            picked = {0, len(ray_records)-1}
            for i in range(1, len(ray_records)):
                if ray_records[i].get("status") != ray_records[i-1].get("status"):
                    picked.update((i-1, i))
            ranked = sorted(range(len(ray_records)), key=lambda i: abs(
                float(ray_records[i].get("minimum_ray_height_km", 1e6))
                if isinstance(ray_records[i].get("minimum_ray_height_km"),(int,float))
                else 1e6))
            picked.update(ranked[:2])
            picked = sorted(picked)
            if len(picked)>n:
                picked = picked[:n]
            if len(picked)<n:
                for i in [round(j*(len(ray_records)-1)/max(1,n-1)) for j in range(n)]:
                    picked.append(i)
                    picked=sorted(set(picked))
                    if len(picked)>=n:break
            rays = [ray_records[i] for i in picked]
        else:
            rays = []
            event_dt = result.get("event_dt")
            origin = result.get("origin")
            if event_dt is not None and origin:
                from burning_sky.algorithm import solar_position
                from datetime import timedelta
                for m in (-20,-15,-10,-5,0,5,10,15,20):
                    alt, _ = solar_position(event_dt+timedelta(minutes=m),
                                            float(result.get("utc_offset", 8)),
                                            origin[0], origin[1])
                    rays.append({"solar_altitude_deg": alt, "status": "not_checked", "first_block": None})
        target_base = rays[0].get("target_cloud_base_km") if rays else None
        if not isinstance(target_base, (int,float)):
            target_base = next((p.get("estimated_base_km") for p in valid
                                if p.get("distance_km")==0 and isinstance(p.get("estimated_base_km"),(int,float))),None)
        if not isinstance(target_base,(int,float)):
            target_base = 4.0
            ttk.Label(outer,text="注意：目标云底缺失，光路以 4 km 示意高度绘制，不能用于物理判定。").pack(anchor="w")
        from burning_sky.spherical_raytrace import _ray_height_km

        def draw(_event=None):
            canvas.delete("all")
            width, height = canvas.winfo_width(), canvas.winfo_height()
            left, right, top, bottom = 66, 90, 24, 54
            plot_w, plot_h = max(100, width-left-right), max(100, height-top-bottom)
            sample_by_dist = {x.get("distance_km"): x for x in samples}
            profs = sorted(([p for p in raw_profiles if p.get("levels")] if view_var.get()=="raw" and raw_profiles else valid), key=lambda p: p.get("distance_km", 0))
            distances = [p["distance_km"] for p in profs]
            max_dist = max(distances) if distances else 1
            plot_dist = max_dist + ((distances[-1]-distances[-2])/2 if len(distances) > 1 else 0)
            all_heights = [lv.get("height_agl_km", 0) for p in profs for lv in p.get("levels", [])
                           if isinstance(lv.get("height_agl_km"), (int, float))]
            max_h = min(22.0, max(8.0, target_base+4, math.ceil(max(all_heights or [10]))))
            def xmap(d): return left + (d/plot_dist)*plot_w if plot_dist else left
            def ymap(h): return top + plot_h - (max(0.0, min(max_h, h))/max_h)*plot_h
            # axes and grid
            for h in range(0, int(max_h)+1, 2):
                y = ymap(h)
                canvas.create_line(left, y, left+plot_w, y, fill="#e3e8ef")
                canvas.create_text(left-10, y, text=f"{h} km", anchor="e", fill="#334155", font=("Microsoft YaHei UI", 9))
            tick_step = 25 if max_dist <= 250 else (50 if max_dist <= 500 else 100)
            for d in range(0, int(max_dist)+1, tick_step):
                x = xmap(d)
                canvas.create_line(x, top, x, top+plot_h, fill="#edf0f4")
                canvas.create_text(x, top+plot_h+17, text=str(d), fill="#334155", font=("Microsoft YaHei UI", 8))
            canvas.create_line(left, top, left, top+plot_h, fill="#475569", width=1.5)
            canvas.create_line(left, top+plot_h, left+plot_w, top+plot_h, fill="#475569", width=1.5)
            canvas.create_text(left+plot_w/2, height-12, text="沿太阳方位距离（km）", fill="#1f2937", font=("Microsoft YaHei UI", 10))
            canvas.create_text(16, top+plot_h/2, text="球面相对高度", angle=90, fill="#1f2937", font=("Microsoft YaHei UI", 10))
            # Debug16: draw the EXACT cloud cells used for geometric ray blocking.
            from burning_sky.spherical_raytrace import profile_cloud_cells
            for cell in profile_cloud_cells(profs):
                x0,x1=xmap(cell['start_km']),xmap(cell['end_km'])
                h0,h1=cell['bottom_km'],cell['top_km']
                if h1<=0 or h0>max_h:continue
                cc=cell.get('cloud_cover')
                if not isinstance(cc,(int,float)):cc=50.0
                gray=int(250-205*max(0,min(100,cc))/100)
                color=f"#{gray:02x}{gray:02x}{gray:02x}"
                canvas.create_rectangle(x0,ymap(min(max_h,h1)),x1,ymap(max(0,h0)),fill=color,outline='#ffffff',width=.5)
                if cell.get('reconstructed_cloud') and view_var.get() != 'raw':
                    canvas.create_rectangle(x0,ymap(min(max_h,h1)),x1,ymap(max(0,h0)),
                                            outline='#e11d48',width=2,dash=(7,5))
            for prof in profs:
                base=prof.get('estimated_base_km')
                if isinstance(base,(int,float)) and 0<=base<=max_h:
                    d=prof['distance_km']
                    canvas.create_oval(xmap(d)-3,ymap(base)-3,xmap(d)+3,ymap(base)+3,fill='#d83c3c',outline='white')
            # Use one spherical formula for diagnostics and the ray tracer.
            # Draw the full geometric curve first, then overlay verified portions.
            # Never turn a path that intersects Earth back into a valid path.
            from burning_sky.profile_geometry import sample_ray_curve, curve_minimum
            from burning_sky.spherical_raytrace import _earth_occluded
            # Debug15: construct maximal contiguous runs of clear rays. Only the
            # TWO OUTER BOUNDARIES of each run are drawn; blocked and diagnostic
            # rays are never rendered. No filling across missing time samples.
            from datetime import datetime as _dt_parse
            ordered_rays = sorted((r for r in ray_records
                                   if isinstance(r.get('solar_altitude_deg'), (int,float))
                                   and isinstance(r.get('time'), str)),
                                  key=lambda r: r['time'])
            runs = []
            current = []
            for ray in ordered_rays:
                if ray.get('status') != 'clear_path':
                    if len(current) >= 2: runs.append(current)
                    current = []
                    continue
                if current:
                    try:
                        gap_seconds = (_dt_parse.fromisoformat(ray['time']) -
                                       _dt_parse.fromisoformat(current[-1]['time'])).total_seconds()
                    except (ValueError, TypeError):
                        gap_seconds = float('inf')
                    if not 1 <= gap_seconds <= 61:
                        if len(current) >= 2: runs.append(current)
                        current = []
                current.append(ray)
            if len(current) >= 2: runs.append(current)

            def draw_curve(alt, linecolor='#7434ac', linewidth=2.8):
                curve = sample_ray_curve(target_base, alt, plot_dist, 1201)
                run = []
                for d, h, earth_blocked in curve:
                    if not earth_blocked and math.isfinite(h) and 0 <= h <= max_h:
                        run.extend((xmap(d), ymap(h)))
                    else:
                        if len(run) >= 4:
                            canvas.create_line(*run, fill=linecolor, width=linewidth)
                        run = []
                if len(run) >= 4:
                    canvas.create_line(*run, fill=linecolor, width=linewidth)

            # Fill only BETWEEN outermost rays of each uninterrupted clear run.
            # Interior sampling rays remain invisible; they only validate the run.
            for group in runs:
                alts = [float(r['solar_altitude_deg']) for r in group]
                alt_low, alt_high = min(alts), max(alts)
                if abs(alt_high-alt_low) < 1e-8:
                    continue
                for col in range(1, 241):
                    d = plot_dist * col / 241.0
                    if (_earth_occluded(float(target_base), alt_low, d) or
                            _earth_occluded(float(target_base), alt_high, d)):
                        continue
                    h1 = _ray_height_km(float(target_base), alt_low, d)
                    h2 = _ray_height_km(float(target_base), alt_high, d)
                    if not (math.isfinite(h1) and math.isfinite(h2)):
                        continue
                    lower, upper = max(0.0, min(h1,h2)), min(max_h, max(h1,h2))
                    if upper <= lower: continue
                    x = xmap(d)
                    for k in range(1, 9):
                        y = ymap(lower + (upper-lower)*k/9.0)
                        canvas.create_oval(x-0.8,y-0.8,x+0.8,y+0.8,
                                           fill='#bb398d',outline='')
                draw_curve(alt_low)
                draw_curve(alt_high)
            # FIX6: show individually computed face rays, even if no TWO
            # consecutive strict full-path samples exist.  These are candidate
            # rays, not strict verification: draw them dashed and label clearly.
            # Each line is anchored at its ACTUAL target face and height, and
            # uses the exact spherical formula of the ray tracer.
            candidate_traces = (result.get('inferred') or {}).get('spherical_face_plot_traces') or []
            visible_candidates = 0
            # Keep one representative strict and possible ray per time; sample
            # across the actual candidate list to avoid overpainting the cloud.
            for kind, color in (('strict', '#7531ae'), ('possible', '#b16ad4')):
                kind_traces = [r for r in candidate_traces if r.get('kind') == kind]
                stride = max(1, math.ceil(len(kind_traces)/12))
                for trace in kind_traces[::stride]:
                    face = float(trace['target_face_km'])
                    h0 = float(trace['target_height_km'])
                    alt = float(trace['solar_altitude_deg'])
                    pts = []
                    # Draw only the computed ray from the cloud's sunward face
                    # towards the available upstream cloud-data boundary.
                    for k in range(181):
                        d = face + (plot_dist-face)*k/180
                        upstream = d-face
                        if _earth_occluded(h0, alt, upstream):
                            break
                        h = _ray_height_km(h0, alt, upstream)
                        if not math.isfinite(h) or h < 0 or h > max_h:
                            if len(pts)>=4:
                                canvas.create_line(*pts, fill=color, width=1.8, dash=(5,4))
                            pts=[]
                            continue
                        pts.extend((xmap(d), ymap(h)))
                    if len(pts)>=4:
                        canvas.create_line(*pts, fill=color, width=1.8, dash=(5,4))
                        visible_candidates += 1
                        canvas.create_oval(xmap(face)-2,ymap(h0)-2,
                                           xmap(face)+2,ymap(h0)+2,
                                           fill=color,outline='')
            if visible_candidates:
                canvas.create_text(left+plot_w/2, top+12,
                    text='紫色虚线：逐分钟球面几何候选光路（非严格全程验证）',
                    fill='#7531ae',font=('Microsoft YaHei UI',10))
            # Verified paths are primary tracer witnesses, not stylistic rays.
            # Draw only to their individually validated upstream limit; these
            # are NOT claims about the unmeasured atmosphere past that limit.
            verified_traces=(result.get('inferred') or {}).get('verified_primary_ray_traces') or []
            visible_verified=0
            stride=max(1, math.ceil(len(verified_traces)/8))
            for trace in verified_traces[::stride]:
                face=float(trace.get('target_bottom_position_km',trace['target_face_km']))
                h0=float(trace['target_height_km'])
                alt=float(trace['solar_altitude_deg'])
                source_end=min(plot_dist,float(trace['source_check_km']))
                if source_end<=face:continue
                pts=[]
                for k in range(241):
                    d=face+(source_end-face)*k/240.
                    up=d-face
                    if _earth_occluded(h0,alt,up):break
                    h=_ray_height_km(h0,alt,up)
                    if not math.isfinite(h) or h<0 or h>max_h:
                        if len(pts)>=4:
                            canvas.create_line(*pts,fill='#6926a6',width=3)
                        pts=[]
                        continue
                    pts.extend((xmap(d),ymap(h)))
                if len(pts)>=4:
                    canvas.create_line(*pts,fill='#6926a6',width=3)
                    visible_verified+=1
                    canvas.create_oval(xmap(face)-3,ymap(h0)-3,
                                       xmap(face)+3,ymap(h0)+3,fill='#6926a6',outline='white')
            if visible_verified:
                canvas.create_text(left+plot_w/2, top+30,
                    text='紫色实线：700km上游+云顶净空已通过的光路',
                    fill='#6926a6',font=('Microsoft YaHei UI',10))

            if not runs and not visible_candidates and not visible_verified:
                canvas.create_text(left+plot_w/2, top+24,
                    text='本次没有可绘制的球面验证光路或候选几何轨迹',
                    fill='#8b3274',font=('Microsoft YaHei UI',10))
            if rays and 0<=target_base<=max_h:
                xx,yy=xmap(0),ymap(target_base)
                canvas.create_oval(xx-5,yy-5,xx+5,yy+5,fill="#101820",outline="white")
                canvas.create_text(xx+7,yy-8,text=f"目标云底 {target_base:.2f} km",anchor="sw",fill="#111827")
            # Continuous grayscale cloud-cover colorbar.
            cbx=width-68; cby=top+30; cbh=max(90,plot_h-65)
            for k in range(100):
                gray=int(250-205*k/100)
                canvas.create_rectangle(cbx,cby+k*cbh/100,cbx+16,cby+(k+1)*cbh/100+1,
                                        fill=f"#{gray:02x}{gray:02x}{gray:02x}",outline="")
            for value in (0,25,50,75,100):
                canvas.create_text(cbx+21,cby+value*cbh/100,text=str(value),anchor="w",fill="#334155")
            canvas.create_text(cbx-4,cby-14,text="云量%",anchor="w",fill="#334155")
            # label the two heuristic boundaries, if they exist
            bounds = result.get("boundaries", {})
            for key, color, label, yoff in (("fire_cloud_range_km", "#0f766e", "火烧云范围", 10), ("cloud_edge_distance_km", "#b45309", "云边距", 26)):
                d = bounds.get(key)
                if d is not None:
                    x = xmap(d)
                    canvas.create_line(x, top, x, top+plot_h, fill=color, dash=(3, 3), width=1.5)
                    canvas.create_text(min(left+plot_w-5, max(left+5, x+4)), top+yoff, text=f"{label} {d}km", anchor="nw", fill=color, font=("Microsoft YaHei UI", 8))
            if not any((lv.get("cloudy_candidate") for p in profs for lv in p.get("levels", []))):
                canvas.create_text(left+plot_w/2, top+plot_h/2, text="剖面未识别到明显云层（云量/RH阈值）", fill="#64748b")
        canvas.bind("<Configure>", draw)
        win.after(80, draw)

    def show_direction_details(self, direction_key):
        """按需弹窗显示某一方向的详细云况，不在主界面常驻展开。"""
        result = getattr(self, "direction_results", {}).get(direction_key)
        if not result:
            messagebox.showinfo("尚无数据", "请先选择天气预报模式并查询朝霞与晚霞。")
            return
        title = "朝霞采样点具体云况" if direction_key == "morning" else "晚霞采样点具体云况"
        win = tk.Toplevel(self)
        win.title(title)
        win.geometry("900x680")
        frame = ttk.Frame(win, padding=10)
        frame.pack(fill="both", expand=True)
        text_box = tk.Text(frame, wrap="none", font=("Consolas", 9), padx=8, pady=8)
        yscroll = ttk.Scrollbar(frame, orient="vertical", command=text_box.yview)
        xscroll = ttk.Scrollbar(frame, orient="horizontal", command=text_box.xview)
        text_box.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
        text_box.grid(row=0, column=0, sticky="nsew")
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll.grid(row=1, column=0, sticky="ew")
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        text_box.insert("1.0", result["details"])
        text_box.configure(state="disabled")
        ttk.Button(frame, text="关闭", command=win.destroy).grid(row=2, column=0, sticky="e", pady=(8, 0))

    def _on_aod_edited(self, *_args):
        if self._setting_aod_programmatically:
            return
        # 用户在 AOD 框中修改数值后，后续预测优先采用手动值。
        self.aod_manual_override = bool(self.vars.get("aod") and self.vars["aod"].get().strip())
        if self.aod_manual_override:
            self.aod_status_var.set("已启用手动 AOD；点击“恢复网页 AOD”可取消覆盖")

    def _set_aod_field(self, value):
        self._setting_aod_programmatically = True
        try:
            self.vars["aod"].set("" if value is None else f"{value:.3f}")
        finally:
            self._setting_aod_programmatically = False

    def use_web_aod(self):
        if self.web_aod_value is None:
            messagebox.showinfo("提示", "当前还没有成功获取网页 AOD。请先点击“查询朝霞与晚霞”。")
            return
        self.aod_manual_override = False
        self._set_aod_field(self.web_aod_value)
        valid = f"；有效时刻 {self.web_aod_valid_time} UTC" if self.web_aod_valid_time else ""
        self.aod_status_var.set(
            f"网页默认：CAMS Global，AOD={self.web_aod_value:.3f}{valid}"
        )

    def _fetch_cloud_base_profiles(self, coords, distances, sunset_utc, model_id, local_ground_elevation_m=None):
        """读取沿日落方向中心采样点的气压层云量/RH/位势高度，推算最低可能云底。"""
        levels = _weather_model_config(model_id)["pressure_levels"]
        variables = []
        for level in levels:
            variables.extend([
                f"cloud_cover_{level}hPa",
                f"relative_humidity_{level}hPa",
                f"geopotential_height_{level}hPa",
            ])
        params = {
            "latitude": ",".join(f"{x[0]:.5f}" for x in coords),
            "longitude": ",".join(f"{x[1]:.5f}" for x in coords),
            "hourly": ",".join(variables),
            "models": model_id,
            "timezone": "UTC",
            "forecast_days": _weather_model_config(model_id)["forecast_days"],
            "past_hours": 36,
            "timeformat": "iso8601",
        }
        def fetch(points, query):
            query = dict(query, latitude=",".join(p[0] for p in points),
                         longitude=",".join(p[1] for p in points))
            url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(query)
            req = urllib.request.Request(url, headers={"User-Agent": "FireCloudForecast/0.9 (personal non-commercial tool)"})
            payload = request_json(req, timeout=18, cache_key=url)
            locations = payload if isinstance(payload, list) else [payload]
            if len(locations) != len(points):
                raise ValueError(f"云底剖面接口返回 {len(locations)} 个位置，预期 {len(points)} 个。")
            return locations

        points = [(f"{lat:.5f}", f"{lon:.5f}") for lat, lon in coords]
        direction = self.__dict__.get("_pressure_profile_direction", None)
        replay = (_CASE_REQUEST_CONTEXT or {}).get("mode") == "replay"
        if direction not in ("morning", "evening"):
            locations = fetch(points, params)
        else:
            first = sunset_utc - timedelta(minutes=30) if direction == "morning" else sunset_utc
            last = sunset_utc + timedelta(minutes=30) if direction == "evening" else sunset_utc
            first = first.replace(minute=0, second=0, microsecond=0)
            last = last.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
            required_hours = {
                (first + timedelta(hours=i)).isoformat(timespec="minutes")
                for i in range(int((last - first).total_seconds() / 3600) + 1)
            }
            batch_cache = self.__dict__.get("_overview_pressure_cache", None)
            signature = _get_model_metadata_signature(model_id) if batch_cache is not None and not replay else None
            cache_key = (model_id, tuple(variables), json.dumps(signature, sort_keys=True))
            cached_points = batch_cache.setdefault(cache_key, {}) if signature else {}
            available = {
                point: cached_points[point] for point in points
                if point in cached_points
                and required_hours.issubset(cached_points[point].get("hourly", {}).get("time", ()))
            }
            missing = [point for point in dict.fromkeys(points) if point not in available]
            if missing:
                query = dict(params)
                query.pop("forecast_days")
                query.pop("past_hours")
                end = max(last, self.__dict__.get("_overview_pressure_end_utc", last)) if signature else last
                query.update(start_hour=first.isoformat(timespec="minutes"),
                             end_hour=end.isoformat(timespec="minutes"))
                try:
                    fetched = fetch(missing, query)
                except (RuntimeError, urllib.error.HTTPError) as exc:
                    http_error = exc if isinstance(exc, urllib.error.HTTPError) else exc.__cause__
                    if not replay and (not isinstance(http_error, urllib.error.HTTPError)
                                       or http_error.code != 400):
                        raise
                    fetched = fetch(missing, params)
                else:
                    if signature and signature == _get_model_metadata_signature(model_id):
                        cached_points.update(zip(missing, fetched))
                available.update(zip(missing, fetched))
            locations = [available[point] for point in points]

        # 仅用于没有位势高度返回值时的近似回退；高度为海拔，不是离地高度。
        approx_height_asl_m = {
            1000: 110, 975: 320, 950: 500, 925: 800, 900: 1000,
            850: 1500, 800: 1900, 750: 2500, 700: 3000, 650: 3600,
            600: 4200, 550: 4900, 500: 5600, 450: 6300, 400: 7200,
            350: 8100, 300: 9200, 250: 10400, 200: 11800,
            150: 13500, 100: 15800, 50: 19300,
        }
        results = []
        for profile_index, (dist, coord, loc) in enumerate(zip(distances, coords, locations)):
            hourly = loc.get("hourly", {})
            times = hourly.get("time", [])
            if not times:
                results.append({"distance_km": dist, "estimated_base_km": None, "status": "接口无时间序列", "levels": []})
                continue
            idx = min(range(len(times)), key=lambda i: abs(
                (datetime.fromisoformat(times[i]) - sunset_utc).total_seconds()
            ))
            valid_dt = datetime.fromisoformat(times[idx])
            gap = abs((valid_dt - sunset_utc).total_seconds())
            if gap > 5400:
                results.append({"distance_km": dist, "estimated_base_km": None, "status": "无接近日落时刻的剖面", "levels": []})
                continue
            ground_elevation = loc.get("elevation")
            # 第一个点就是观测地点；优先采用用户在 GUI/Excel 中确认的海拔。
            if profile_index == 0 and isinstance(local_ground_elevation_m, (int, float)) and math.isfinite(float(local_ground_elevation_m)):
                ground_elevation = float(local_ground_elevation_m)
                elevation_note = f"用户地点海拔 {ground_elevation:.0f} m（用于本地云层高度换算）"
            elif not isinstance(ground_elevation, (int, float)) or not math.isfinite(ground_elevation):
                ground_elevation = 0.0
                elevation_note = "地形海拔缺失，按 0 m 近似"
            else:
                elevation_note = f"地形海拔 {ground_elevation:.0f} m"
            profile_levels = []
            for level in levels:
                def get_value(prefix):
                    series = hourly.get(f"{prefix}_{level}hPa", [])
                    value = series[idx] if idx < len(series) else None
                    return value if isinstance(value, (int, float)) and math.isfinite(value) else None
                height = get_value("geopotential_height")
                height_source = "model_geopotential" if height is not None else "missing"
                profile_levels.append({
                    "pressure_hpa": level,
                    "height_m_asl": height,
                    "height_source": height_source,
                    "cloud_cover": get_value("cloud_cover"),
                    "relative_humidity": get_value("relative_humidity"),
                })
            from burning_sky.cloud_vertical import analyze_vertical_layers
            vertical = analyze_vertical_layers(profile_levels)
            # Preserve original height fallback for the legacy cloud-base estimator;
            # never pass it off as a raw geopotential height.
            profile_levels = vertical["levels"]
            for _level in profile_levels:
                if _level.get("height_m_asl") is None:
                    _level["height_m_asl"] = approx_height_asl_m.get(_level["pressure_hpa"])
                    if _level["height_m_asl"] is not None:
                        _level["height_source"] = "standard_atmosphere_fallback"
            estimate = estimate_cloud_base_from_profile(profile_levels, ground_elevation)
            results.append({
                "distance_km": dist,
                "lat": coord[0], "lon": coord[1],
                "time": valid_dt.strftime("%Y-%m-%d %H:%M UTC"),
                "ground_elevation_m": ground_elevation,
                "elevation_note": elevation_note,
                "vertical_structure": vertical,
                **estimate,
            })
        return {"samples": results, "levels": levels}

    def _fetch_selected_aod_path(self, coords, distances, sunset_utc, source="CAMS"):
        if source == "CAMS（垂直分布）":
            # Same original CAMS 550 nm column AOD, no NASA request.
            return self._fetch_aod_path(coords, distances, sunset_utc)
        if source == "手动输入":
            return {"samples":[{"distance_km":d,"aod":None,"time":None} for d in distances],
                    "weighted_aod":None,"valid_time":None,"source":"manual"}
        return self._fetch_aod_path(coords,distances,sunset_utc)

    @staticmethod
    def _fetch_aod_path(coords, distances, sunset_utc):
        """获取 CAMS Global 550 nm AOD，按日落时刻取样并按距离加权。"""
        latitudes = ",".join(f"{x[0]:.5f}" for x in coords)
        longitudes = ",".join(f"{x[1]:.5f}" for x in coords)
        params = {
            "latitude": latitudes,
            "longitude": longitudes,
            "hourly": "aerosol_optical_depth",
            "domains": "cams_global",
            "timezone": "UTC",
            "forecast_days": 5,
            "timeformat": "iso8601",
        }
        url = "https://air-quality-api.open-meteo.com/v1/air-quality?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"User-Agent": "FireCloudForecast/0.8"})
        payload = request_json(req, timeout=18, cache_key=url)
        locations = payload if isinstance(payload, list) else [payload]
        if len(locations) != len(coords):
            raise ValueError(f"CAMS AOD 返回 {len(locations)} 个采样点，预期 {len(coords)} 个。")

        samples = []
        weighted_pairs = []
        valid_times = []
        for dist, coord, loc in zip(distances, coords, locations):
            hourly = loc.get("hourly", {})
            times = hourly.get("time", [])
            values = hourly.get("aerosol_optical_depth", [])
            if not times or not values:
                samples.append({"distance_km": dist, "aod": None, "time": None})
                continue
            idx = min(range(len(times)), key=lambda i: abs(
                (datetime.fromisoformat(times[i]) - sunset_utc).total_seconds()
            ))
            valid_dt = datetime.fromisoformat(times[idx])
            gap = abs((valid_dt - sunset_utc).total_seconds())
            value = values[idx] if idx < len(values) else None
            # CAMS Global AOD 为 3 小时分辨率；超过 2 小时不使用，避免拿相差过远的时刻代替。
            if gap > 2 * 3600 or value is None:
                value = None
            elif isinstance(value, (int, float)) and math.isfinite(value) and value >= 0:
                weight = 1.0 / (1.0 + dist / 100.0)
                weighted_pairs.append((float(value), weight))
                valid_times.append(valid_dt.strftime("%Y-%m-%d %H:%M"))
            else:
                value = None
            samples.append({"distance_km": dist, "aod": value,
                            "time": valid_dt.strftime("%Y-%m-%d %H:%M")})
        weighted_aod = (
            sum(v*w for v, w in weighted_pairs) / sum(w for _, w in weighted_pairs)
            if weighted_pairs else None
        )
        # CAMS 全球 AOD 通常为 3 小时数据；显示所采用的有效时刻中位值。
        valid_time = sorted(valid_times)[len(valid_times)//2] if valid_times else None
        return {"samples": samples, "weighted_aod": weighted_aod, "valid_time": valid_time}

    @staticmethod
    def _fetch_model_update_info(model_id):
        """读取 Open-Meteo 对应模型的静态元数据，显示起报时间和数据上线时间。"""
        # Open-Meteo 的模型更新时间不是 /v1/model-updates 查询接口；
        # 官方文档使用 /data/{model}/static/meta.json。
        candidate_ids = [model_id]
        if model_id == "ncep_gfs_global":
            candidate_ids.extend(["gfs_seamless", "ncep_gfs025"])
        elif model_id == "ecmwf_ifs025":
            candidate_ids.extend(["ecmwf_ifs", "ecmwf_ifs025_seamless"])
        elif model_id == "ecmwf_aifs025_single":
            candidate_ids.extend(["ecmwf_aifs"])
        elif model_id == "icon_global":
            candidate_ids.extend(["icon"])
        elif model_id == "jma_msm":
            candidate_ids.extend(["jma"])
        elif model_id == "cma_grapes_global":
            candidate_ids.extend(["cma"])

        payload = None
        last_error = None
        tried = set()
        for candidate_id in candidate_ids:
            if candidate_id in tried:
                continue
            tried.add(candidate_id)
            urls = [
                f"https://api.open-meteo.com/data/{candidate_id}/static/meta.json",
                f"https://customer-api.open-meteo.com/data/{candidate_id}/static/meta.json",
            ]
            for url in urls:
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": "FireCloudForecast/0.5.1"})
                    with limited_urlopen(req, timeout=8) as response:
                        candidate_payload = json.loads(response.read().decode("utf-8"))
                    if isinstance(candidate_payload, dict) and any(
                        key in candidate_payload for key in (
                            "last_run_initialisation_time", "last_run_availability_time",
                            "last_run_modification_time"
                        )
                    ):
                        payload = candidate_payload
                        break
                    last_error = ValueError(f"元数据中没有更新时间字段：{candidate_id}")
                except Exception as exc:
                    last_error = exc
            if payload is not None:
                break

        if payload is None:
            return {
                "display": "数据更新时间：暂时无法读取",
                "detail": f"模型更新时间元数据读取失败（{last_error}）",
            }

        def format_epoch(value):
            try:
                dt = datetime.fromtimestamp(float(value), tz=timezone.utc).astimezone(timezone(timedelta(hours=8)))
                return dt.strftime("%Y-%m-%d %H:%M")
            except (TypeError, ValueError, OSError, OverflowError):
                return None

        init_time = format_epoch(payload.get("last_run_initialisation_time"))
        available_time = format_epoch(payload.get("last_run_availability_time"))
        modified_time = format_epoch(payload.get("last_run_modification_time"))

        # 用户关心的是这批预报数据何时能在 Open-Meteo 上使用，优先显示 availability。
        # modification 仅代表下载/转换完成，availability 缺失时才作为次选并明确标注。
        if available_time:
            display = f"数据更新时间：{available_time}（北京时间）"
        elif modified_time:
            display = f"数据处理完成：{modified_time}（北京时间）"
        elif init_time:
            display = f"模式起报时间：{init_time}（北京时间）"
        else:
            display = "数据更新时间：暂时无法读取"

        details = []
        if init_time:
            details.append(f"模式起报 {init_time}")
        if available_time:
            details.append(f"数据上线 {available_time}")
        if modified_time:
            details.append(f"下载/转换完成 {modified_time}")
        detail = "，".join(details) + "（北京时间）" if details else "模型更新时间字段不完整"
        return {
            "display": display,
            "detail": detail,
            "initialisation": init_time,
            "availability": available_time,
            "modification": modified_time,
        }

    @staticmethod
    def _fmt_pct(value):
        return "无数据" if value is None else f"{value:.0f}%"

    @staticmethod
    def _hex(rgb):
        return "#%02x%02x%02x" % tuple(int(clamp(c, 0, 255)) for c in rgb)

    def _draw_peak_color_swatch(self, direction_key):
        result = self.direction_results.get(direction_key, {})
        inferred = result.get("inferred", {}) if isinstance(result, dict) else {}
        canvas = getattr(self, f"{direction_key}_peak_swatch", None)
        if canvas is None:
            return
        canvas.delete("all")
        rgb = inferred.get("color_rgb", (230, 135, 85))
        fill = self._hex(rgb) if isinstance(rgb, (tuple, list)) and len(rgb) == 3 else "#e68755"
        canvas.create_rectangle(2, 2, 36, 28, fill=fill, outline="#cbd5e1", width=1)
        canvas.create_rectangle(3, 3, 35, 27, outline="")

    def _draw_colorbar(self, direction_key):
        """在朝霞/晚霞摘要下显示对应的预测色块与连续色彩倾向条。"""
        canvas = (self.morning_color_canvas if direction_key == "morning"
                  else self.evening_color_canvas)
        direction_result = self.direction_results.get(direction_key, {})
        result = direction_result.get("inferred")
        dynamic = direction_result.get("dynamic_light_curve", {}).get("samples", [])
        canvas.delete("all")
        width = max(canvas.winfo_width(), 380)
        canvas.configure(height=136)
        if dynamic:
            # Dual-layer timeline: strict light is a pale categorical band,
            # while vivid foreground height is the actual minute's colored
            # cloud area proxy. Five percent is a display threshold only.
            x0, x1, y0, y1 = 38, width-12, 25, 76
            canvas.create_text(8, 5, text="云色时序：浅色=有效光路，实色=染色面积≥5%", anchor="nw",
                               fill="#243447", font=("Microsoft YaHei UI", 9, "bold"))
            def xx(i): return x0+(x1-x0)*i/max(1,len(dynamic)-1)
            def yy(v): return y1-(y1-y0)*max(0,min(100,float(v)))/100.0
            canvas.configure(background="white")
            for val in (0,5,20,40,60,80,100):
                y=yy(val); canvas.create_line(x0,y,x1,y,fill="#d9dee7",width=1)
                canvas.create_text(x0-7,y,text=str(val),anchor="e",fill="#475569",font=("Microsoft YaHei UI",7))
            canvas.create_line(x0,yy(5),x1,yy(5),fill="#ae7278",dash=(3,3),width=1)
            def _rgb(p):
                return tuple(max(0,min(255,int(v))) for v in p.get("color",(190,125,105)))
            def _hex(c): return '#%02x%02x%02x'%c
            interval=(x1-x0)/max(1,len(dynamic)-1)
            for i,p in enumerate(dynamic):
                if p.get('strict_light_window', False):
                    c=_rgb(p)
                    pale=tuple(int(255*.87 + v*.13) for v in c)
                    canvas.create_rectangle(max(x0,xx(i)-interval/2),y0,
                        min(x1,xx(i)+interval/2),y1,fill=_hex(pale),outline='')
            for i,p in enumerate(dynamic):
                if p.get('major_coloration_valid', False):
                    c=_rgb(p); top_y=yy(p.get('colored_cloud_area_pct',0))
                    canvas.create_rectangle(max(x0,xx(i)-interval/2),top_y,
                        min(x1,xx(i)+interval/2),y1,fill=_hex(c),outline='')
            for i in range(len(dynamic)-1):
                a,b=dynamic[i],dynamic[i+1]
                if a.get('major_coloration_valid',False) and b.get('major_coloration_valid',False):
                    canvas.create_line(xx(i),yy(a.get('colored_cloud_area_pct',0)),
                        xx(i+1),yy(b.get('colored_cloud_area_pct',0)),
                        fill=_hex(_rgb(a)),width=2)
            if not any('colored_cloud_area_pct' in p for p in dynamic):
                canvas.create_text((x0+x1)/2,(y0+y1)/2,
                    text="旧缓存缺少面积时序数据；请重新查询",fill="#64748b",
                    font=("Microsoft YaHei UI",8))
            # 标出日出/日落时刻，并显示横轴钟点刻度；刻度标签直接使用实际本地时间。
            event_i=min(range(len(dynamic)),key=lambda i:abs(dynamic[i].get("minutes_from_event",0)))
            ex=xx(event_i); canvas.create_line(ex,y0,ex,y1,fill="#64748b",dash=(2,3),width=1)
            span=dynamic[-1]["minutes_from_event"]-dynamic[0]["minutes_from_event"]
            target_ticks=6
            for tick in range(target_ticks+1):
                wanted=dynamic[0]["minutes_from_event"]+span*tick/target_ticks
                ti=min(range(len(dynamic)),key=lambda i:abs(dynamic[i]["minutes_from_event"]-wanted))
                tx=xx(ti)
                canvas.create_line(tx,y1,tx,y1+3,fill="#64748b",width=1)
                m=dynamic[ti]["minutes_from_event"]
                label=dynamic[ti]["datetime"].strftime("%H:%M")
                if abs(m)<0.51:
                    label += " 日出" if direction_key=="morning" else " 日落"
                canvas.create_text(tx,y1+5,text=label,anchor="n",fill="#334155",font=("Microsoft YaHei UI",7))
            peak=direction_result.get("dynamic_light_curve",{}).get("peak")
            if peak:
                pi=min(range(len(dynamic)),key=lambda i:abs((dynamic[i]["datetime"]-peak["datetime"]).total_seconds()))
                px,py=xx(pi),yy(dynamic[pi].get('colored_cloud_area_pct',0))
                if dynamic[pi].get('major_coloration_valid',False):
                    canvas.create_oval(px-3,py-3,px+3,py+3,fill="#ffffff",outline="#aa566c")
                peak_txt=(f"主要染色门槛≥5% · 峰值面积 {max(p.get('colored_cloud_area_pct',0) for p in dynamic):.1f}%"
                          f" · {peak['datetime'].strftime('%H:%M')}")
                canvas.create_text(x0+3,126,text=peak_txt,anchor="w",fill="#334155",font=("Microsoft YaHei UI",8))
            return
        canvas.configure(background="white")
        if not dynamic:
            # 显示层兜底：当单次查询万里无云、没有可参与受光估算的云层时，
            # 不要退回“预测色块 + colorbar”布局；保留与正常情况一致的曲线坐标框。
            # 这里只画零亮度参考线和时间轴，不伪造动态采样，也不修改任何评分/天气算法。
            canvas.configure(background="white")
            x0, x1, y0, y1 = 38, width-12, 25, 76
            canvas.create_text(8, 5, text="云色时序 · 受光窗口与染色面积", anchor="nw",
                               fill="#243447", font=("Microsoft YaHei UI", 9, "bold"))
            def empty_yy(v): return y1-(y1-y0)*max(0,min(100,float(v)))/100.0
            for val in (0,20,40,60,80,100):
                y=empty_yy(val)
                canvas.create_line(x0,y,x1,y,fill="#d9dee7",width=1)
                canvas.create_text(x0-7,y,text=str(val),anchor="e",fill="#475569",
                                   font=("Microsoft YaHei UI",7))
            baseline_y=empty_yy(0)
            canvas.create_line(x0,baseline_y,x1,baseline_y,fill="#94a3b8",width=2)
            # 有事件时间时显示对应时间刻度；没有则使用通用刻度，纯属空图显示。
            event_dt=direction_result.get("event_dt")
            if event_dt:
                is_morning = direction_key == "morning"
                start_dt=event_dt-timedelta(minutes=30)
                end_dt=event_dt+timedelta(minutes=30)
                for tick in range(7):
                    tx=x0+(x1-x0)*tick/6
                    tick_dt=start_dt+(end_dt-start_dt)*tick/6
                    canvas.create_line(tx,y1,tx,y1+3,fill="#64748b",width=1)
                    label=tick_dt.strftime("%H:%M")
                    if abs((tick_dt-event_dt).total_seconds()) <= 300:
                        label += " 日出" if is_morning else " 日落"
                    canvas.create_text(tx,y1+5,text=label,anchor="n",fill="#334155",
                                       font=("Microsoft YaHei UI",7))
            canvas.create_text((x0+x1)/2,103,text="当前无可参与动态受光估算的云层 · 相对亮度 0",
                               anchor="center",fill="#64748b",font=("Microsoft YaHei UI",9))
            canvas.create_text((x0+x1)/2,121,text="仅为显示占位，不代表新增预测采样",
                               anchor="center",fill="#94a3b8",font=("Microsoft YaHei UI",8))
            return

        if not result:
            canvas.create_text(8, 38, text="下方色条为颜色倾向；左侧峰值云色块表示主要受光云区的最鲜艳色相倾向",
                               anchor="w", fill="#5e6c84", font=("Microsoft YaHei UI", 9))
            return

        swatch_x0, swatch_x1 = 4, 90
        rgb = result.get("color_rgb", (230, 135, 85))
        canvas.create_rectangle(swatch_x0, 5, swatch_x1, 48,
                                fill=self._hex(rgb), outline="#d0d7de")
        canvas.create_text((swatch_x0 + swatch_x1) / 2, 62, text="预测色块",
                           fill="#243447", font=("Microsoft YaHei UI", 8))
        x0, x1, y0, y1 = 112, width - 14, 12, 39
        stops = [(0.0, (255, 238, 174)), (0.22, (255, 190, 83)),
                 (0.45, (255, 126, 42)), (0.67, (226, 65, 53)),
                 (0.84, (201, 66, 119)), (1.0, (112, 73, 151))]
        steps = max(80, int(x1 - x0))
        for i in range(steps):
            t = i / (steps - 1)
            for j in range(len(stops) - 1):
                if stops[j][0] <= t <= stops[j + 1][0]:
                    t0, c0 = stops[j]
                    t1, c1 = stops[j + 1]
                    f = (t - t0) / (t1 - t0)
                    color = tuple(round(c0[k] + (c1[k] - c0[k]) * f) for k in range(3))
                    break
            x = x0 + (x1 - x0) * i / steps
            canvas.create_rectangle(x, y0, x + (x1 - x0) / steps + 1, y1,
                                    fill=self._hex(color), outline="")
        marker_x = x0 + (x1 - x0) * clamp(result.get("color_pos", 0.45), 0, 1)
        canvas.create_line(marker_x, 5, marker_x, 45, fill="#202124", width=2)
        canvas.create_polygon(marker_x - 5, 5, marker_x + 5, 5, marker_x, 11,
                              fill="#202124", outline="#202124")
        canvas.create_text(x0, 52, text="淡黄白", anchor="w", fill="#243447",
                           font=("Microsoft YaHei UI", 8))
        canvas.create_text((x0 + x1) / 2, 52, text="金橙 · 橘红", anchor="center",
                           fill="#243447", font=("Microsoft YaHei UI", 8))
        canvas.create_text(x1, 52, text="洋红紫", anchor="e", fill="#243447",
                           font=("Microsoft YaHei UI", 8))
        canvas.create_text(x0, 70, text=result.get("color_name", "颜色倾向待估算"),
                           anchor="w", fill="#5e6c84", font=("Microsoft YaHei UI", 8))

    def _load_place_suggestion_records(self):
        """读取 Excel/旧 CSV 地名；返回 (name, lat, lon, elevation_m)。"""
        records = {}
        for name, lat, lon in list(self.CHINA_CAPITALS) + list(self.MAP_CITIES):
            records.setdefault(str(name), (str(name), float(lat), float(lon), None))
        base_dir = os.path.dirname(os.path.abspath(__file__))
        xlsx_path = find_place_workbook()
        csv_path = os.path.join(base_dir, "china_city_coordinates_common.csv")
        try:
            from openpyxl import load_workbook
            if os.path.isfile(xlsx_path):
                wb = load_workbook(xlsx_path, data_only=True, read_only=True)
                ws = wb["地名坐标表"] if "地名坐标表" in wb.sheetnames else wb.active
                rows = ws.iter_rows(values_only=True)
                headers = [str(v).strip() if v is not None else "" for v in next(rows, ())]
                def col(*names):
                    for candidate in names:
                        if candidate in headers:
                            return headers.index(candidate)
                    return None
                ni, lati, loni = col("地名", "城市名称", "name"), col("纬度", "lat"), col("经度", "lon", "longitude")
                ei = col("海拔（m）", "海拔(m)", "海拔", "elevation_m", "elevation")
                if ni is not None and lati is not None and loni is not None:
                    for row in rows:
                        if ni >= len(row) or not row[ni]:
                            continue
                        try:
                            lat, lon = float(row[lati]), float(row[loni])
                        except (TypeError, ValueError, IndexError):
                            continue
                        elev = None
                        if ei is not None and ei < len(row) and row[ei] not in (None, ""):
                            try: elev = float(row[ei])
                            except (TypeError, ValueError): pass
                        name = str(row[ni]).strip()
                        if name and -90 <= lat <= 90 and -180 <= lon <= 180:
                            records[name] = (name, lat, lon, elev)
                wb.close()
        except Exception:
            pass
        if os.path.isfile(csv_path):
            try:
                with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
                    for row in csv.DictReader(f):
                        name = (row.get("地名") or row.get("城市名称") or row.get("name") or "").strip()
                        if not name: continue
                        try:
                            lat = float(row.get("纬度") or row.get("lat")); lon = float(row.get("经度") or row.get("lon"))
                        except (TypeError, ValueError): continue
                        eraw = row.get("海拔（m）") or row.get("海拔(m)") or row.get("海拔") or row.get("elevation_m")
                        try: elev = float(eraw) if eraw not in (None, "") else None
                        except (TypeError, ValueError): elev = None
                        if -90 <= lat <= 90 and -180 <= lon <= 180:
                            previous = records.get(name)
                            if elev is None and previous: elev = previous[3]
                            records[name] = (name, lat, lon, elev)
            except OSError:
                pass
        return list(records.values())

    def update_place_suggestions(self, event=None):
        """根据输入前缀显示本地 Excel/CSV 地名联想，不发起网络请求。"""
        if event is not None and event.keysym in ("Return", "Escape", "Up", "Down", "Left", "Right", "Tab"):
            if event.keysym == "Escape":
                self.place_suggestion_list.pack_forget()
            return
        query = self.vars.get("place").get().strip() if self.vars.get("place") else ""
        if len(query) < 1:
            self.place_suggestion_list.pack_forget()
            return
        q = self._normalize_city_name(query).casefold()
        records = self._load_place_suggestion_records()
        starts, contains = [], []
        for rec in records:
            name = rec[0]
            norm = self._normalize_city_name(name).casefold()
            if not norm: continue
            if norm.startswith(q) or name.casefold().startswith(query.casefold()):
                starts.append(rec)
            elif q in norm or query.casefold() in name.casefold():
                contains.append(rec)
        matches = starts + contains
        # 稳定去重并限制高度，避免超长地名表挤占设置面板。
        unique, seen = [], set()
        for rec in matches:
            if rec[0] not in seen:
                unique.append(rec); seen.add(rec[0])
            if len(unique) >= 8: break
        lb = self.place_suggestion_list
        lb.delete(0, "end")
        self._place_suggestion_records = unique
        for name, lat, lon, elev in unique:
            elev_text = f" · {elev:.0f}m" if elev is not None else " · 海拔未填"
            lb.insert("end", f"{name}  ({lat:.4f}, {lon:.4f}){elev_text}")
        if unique:
            lb.configure(height=min(6, len(unique)))
            if not lb.winfo_manager(): lb.pack(fill="x", pady=(2, 0), before=lb.master.winfo_children()[-1])
        else:
            lb.pack_forget()

    def focus_place_suggestions(self, event=None):
        lb = getattr(self, "place_suggestion_list", None)
        if lb is not None and lb.winfo_manager() and getattr(self, "_place_suggestion_records", []):
            lb.focus_set()
            lb.selection_clear(0, "end")
            lb.selection_set(0)
            lb.activate(0)
            return "break"
        return None

    def on_place_enter(self, event=None):
        lb = getattr(self, "place_suggestion_list", None)
        if lb is not None and lb.winfo_manager() and getattr(self, "_place_suggestion_records", []):
            selected = lb.curselection()
            idx = selected[0] if selected else 0
            self._apply_place_suggestion(idx)
            return "break"
        self.lookup_place_coordinates()
        return "break"

    def select_place_suggestion(self, event=None):
        lb = getattr(self, "place_suggestion_list", None)
        if lb is None: return
        selected = lb.curselection()
        if not selected and event is not None and getattr(event, "y", None) is not None:
            idx = lb.nearest(event.y)
        else:
            idx = selected[0] if selected else 0
        self._apply_place_suggestion(idx)
        return "break"

    def _apply_place_suggestion(self, idx):
        records = getattr(self, "_place_suggestion_records", [])
        if not 0 <= idx < len(records): return
        name = records[idx][0]
        self.vars["place"].set(name)
        self.place_suggestion_list.pack_forget()
        self.lookup_place_coordinates()

    @staticmethod
    def _normalize_city_name(value):
        """规范地名以匹配城市表，支持“安徽省合肥市”等常见写法。"""
        value = str(value or "").strip().replace(" ", "").replace("　", "")
        # 若输入完整省市串，剥掉省级前缀，保留末端城市名。
        value = re.sub(r"^.*?(?:省|自治区|特别行政区)", "", value)
        value = re.sub(r"^(?:中华人民共和国)", "", value)
        for suffix in ("市", "地区", "自治州", "自治县", "盟"):
            if value.endswith(suffix):
                value = value[:-len(suffix)]
                break
        return value

    def lookup_place_coordinates(self, _event=None):
        """优先从同目录 Excel 地名表读取地点、坐标和海拔；兼容旧 CSV。"""
        query = self.vars.get("place").get().strip() if self.vars.get("place") else ""
        if not query:
            return
        query_norm = self._normalize_city_name(query)
        records_by_name = {}
        for name, lat, lon in list(self.CHINA_CAPITALS) + list(self.MAP_CITIES):
            records_by_name.setdefault(name, (name, lat, lon, None))

        base_dir = os.path.dirname(os.path.abspath(__file__))
        xlsx_path = find_place_workbook()
        csv_path = os.path.join(base_dir, "china_city_coordinates_common.csv")
        try:
            from openpyxl import load_workbook
            if os.path.isfile(xlsx_path):
                wb = load_workbook(xlsx_path, data_only=True, read_only=True)
                ws = wb["地名坐标表"] if "地名坐标表" in wb.sheetnames else wb.active
                rows = ws.iter_rows(values_only=True)
                headers = [str(v).strip() if v is not None else "" for v in next(rows, ())]
                def col(*names):
                    for candidate in names:
                        if candidate in headers:
                            return headers.index(candidate)
                    return None
                ni = col("地名", "城市名称", "name")
                lati = col("纬度", "lat")
                loni = col("经度", "lon", "longitude")
                ei = col("海拔（m）", "海拔(m)", "海拔", "elevation_m", "elevation")
                if ni is not None and lati is not None and loni is not None:
                    for row in rows:
                        if ni >= len(row) or not row[ni]:
                            continue
                        try:
                            lat, lon = float(row[lati]), float(row[loni])
                        except (TypeError, ValueError, IndexError):
                            continue
                        elev = None
                        if ei is not None and ei < len(row) and row[ei] not in (None, ""):
                            try:
                                elev = float(row[ei])
                            except (TypeError, ValueError):
                                elev = None
                        name = str(row[ni]).strip()
                        if -90 <= lat <= 90 and -180 <= lon <= 180:
                            records_by_name[name] = (name, lat, lon, elev)
                wb.close()
        except Exception:
            pass

        # 兼容用户或旧版本仍在使用的 CSV 表。
        if os.path.isfile(csv_path):
            try:
                with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
                    for row in csv.DictReader(f):
                        name = (row.get("地名") or row.get("城市名称") or row.get("name") or "").strip()
                        if not name:
                            continue
                        try:
                            lat = float(row.get("纬度") or row.get("lat"))
                            lon = float(row.get("经度") or row.get("lon"))
                        except (TypeError, ValueError):
                            continue
                        elev_raw = row.get("海拔（m）") or row.get("海拔(m)") or row.get("海拔") or row.get("elevation_m")
                        try:
                            elev = float(elev_raw) if elev_raw not in (None, "") else None
                        except (TypeError, ValueError):
                            elev = None
                        if -90 <= lat <= 90 and -180 <= lon <= 180:
                            # 旧 CSV 若没有海拔列，不得覆盖 Excel 中已维护的海拔值。
                            if elev is None and name in records_by_name:
                                elev = records_by_name[name][3]
                            records_by_name[name] = (name, lat, lon, elev)
            except OSError:
                pass

        records = list(records_by_name.values())
        exact = []
        for name, lat, lon, elev in records:
            if query_norm == self._normalize_city_name(name):
                exact.append((name, lat, lon, elev))
        if not exact:
            compact = re.sub(r"[省市区县旗盟州自治区特别行政区、,，/\\-]", "", query)
            for name, lat, lon, elev in records:
                norm = self._normalize_city_name(name)
                if compact.endswith(norm) and norm:
                    exact.append((name, lat, lon, elev))
        unique, seen = [], set()
        for rec in exact:
            if rec[0] not in seen:
                unique.append(rec); seen.add(rec[0])
        if not unique:
            # 没有匹配到 Excel 地名时，海拔默认回到 0 m，避免沿用上一个地点的高程。
            if "elevation" in self.vars:
                self.vars["elevation"].set("0")
            if hasattr(self, "place_lookup_status_var"):
                self.place_lookup_status_var.set(f"地名表未找到“{query}”；当前海拔按 0 m 默认值处理，坐标可手动输入或在 Excel 中添加地点。")
            return
        name, lat, lon, elev = unique[0]
        self.vars["lat"].set(f"{lat:.4f}")
        self.vars["lon"].set(f"{lon:.4f}")
        if "elevation" in self.vars:
            self.vars["elevation"].set("0" if elev is None else f"{elev:.0f}")
        if hasattr(self, "place_lookup_status_var"):
            elev_text = "Excel 未填写海拔，当前按 0 m 计算（可手动修改）" if elev is None else f"海拔 {elev:.0f} m"
            self.place_lookup_status_var.set(f"已匹配：{name} · 纬度 {lat:.4f}°，经度 {lon:.4f}° · {elev_text}")

    def reset_defaults(self):
        defaults = {
            "place": "合肥",
            "date": date.today().isoformat(),
            "lat": "31.8047",
            "lon": "117.2214",
            "elevation": "0",
            "weather_model": "ECMWF IFS 0.25°",
            "morning_cloud_base_km": "2.0",
            "evening_cloud_base_km": "2.0",
            "morning_aod": "",
            "evening_aod": "",
            "cloud_base_mode": "自动剖面推算",
        }
        for key, value in defaults.items():
            self.vars[key].set(value)
        self.last_fetch_time = None
        self.aod_manual_override = False
        self.morning_aod_status_var.set("AOD 留空时自动使用朝霞方向 CAMS 值")
        self.evening_aod_status_var.set("AOD 留空时自动使用晚霞方向 CAMS 值")

    def _read_inputs(self):
        try:
            parsed_date = datetime.strptime(self.vars["date"].get().strip(), "%Y-%m-%d").date()
        except ValueError:
            raise ValueError("日期格式请使用 YYYY-MM-DD，例如 2026-10-23。")
        data = {
            "lat": parse_float(self.vars["lat"].get(), "纬度"),
            "lon": parse_float(self.vars["lon"].get(), "经度"),
            "elevation_m": (parse_float(self.vars["elevation"].get(), "海拔") if self.vars.get("elevation") and self.vars["elevation"].get().strip() else 0.0),
            # 当前版本以中国标准时间为默认；自动识别任意地点时区尚未实现。
            "utc_offset": 8.0,
            "cloud_base": 2500.0,
            "cloud_top": 5000.0,
            "edge_distance": 120.0,
            "aod": 0.15,
            "aerosol_height": 1000.0,
            "wind": 5.0,
            "sunset_speed": 18.0,
            "date": parsed_date,
            "place": self.vars["place"].get().strip() or "未命名地点",
            "cloud_type": "未知",
            "cloud_amount": "未知",
            "obstruction": "未知",
        }
        if not -90 <= data["lat"] <= 90:
            raise ValueError("纬度必须在 -90 到 90 之间。")
        if not -180 <= data["lon"] <= 180:
            raise ValueError("经度必须在 -180 到 180 之间。")
        return data

    def calculate(self):
        """兼容旧版内部调用；v0.5 的主流程只使用自动云况预报。"""
        messagebox.showinfo("提示", "请选择天气预报模式，然后点击对应的‘查询朝霞’或‘查询晚霞’。")

    @staticmethod
    def _highlight_low_cloud(widget):
        try:
            widget.configure(state='normal')
            pos = widget.search('视野内低云', '1.0', stopindex='end')
            if pos:
                end = widget.index(f'{pos} lineend')
                widget.tag_add('low_cloud_warning', pos, end)
                widget.tag_configure('low_cloud_warning', foreground='#c62828',
                                     font=('Microsoft YaHei UI', 10, 'bold'))
            widget.configure(state='disabled')
        except Exception:
            pass

    @staticmethod
    def _set_judgment_text(widget, regular_score, color_score, burn_label, visual_scale=None):
        special_verdicts = {"云底过低", "低云遮挡过多", "机会太小，几乎不烧", "光板天", "云量不足", "不烧"}
        if str(burn_label or "") in special_verdicts:
            try:
                widget.configure(state="normal")
                widget.delete("1.0", "end")
                widget.insert("end", str(burn_label), "special_black")
                if isinstance(visual_scale, (int, float)) and math.isfinite(float(visual_scale)):
                    widget.insert("end", f"\n视觉规模 {float(visual_scale):.1f}%")
                widget.tag_configure("special_black", foreground="#111111")
                widget.configure(state="disabled")
            except Exception:
                pass
            return
        try:
            p = float(regular_score)
            probability_label = "小概率" if p < 45 else ("有概率" if p <= 75 else "高概率")
        except (TypeError, ValueError):
            probability_label = "—"
        try:
            c = float(color_score)
            color_label = "平平无奇" if c < 30 else ("普通" if c < 50 else ("绚烂" if c < 70 else ("史诗" if c < 90 else "世纪")))
        except (TypeError, ValueError):
            color_label = "—"
        try:
            widget.configure(state="normal")
            widget.delete("1.0", "end")
            widget.insert("end", probability_label + " ")
            widget.insert("end", color_label, "color_" + color_label)
            widget.insert("end", "的" + str(burn_label or "暂不可判定"))
            if isinstance(visual_scale, (int, float)) and math.isfinite(float(visual_scale)):
                widget.insert("end", f"\n视觉规模 {float(visual_scale):.1f}%")
            widget.configure(state="disabled")
        except Exception:
            pass

    @staticmethod
    def _set_text(widget, value):
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", value)
        # 仅突出摘要中的中云/高云字段，不改变数据与评分。
        try:
            import re
            widget.tag_configure("mid_high_cloud", foreground="#c62828", font=("Microsoft YaHei UI", 10, "bold"))
            widget.tag_configure("tintable_ratio", foreground="#111111", font=("Microsoft YaHei UI", 10, "bold"))
            widget.tag_configure("model_time", foreground="#111111", font=("Microsoft YaHei UI", 9, "bold"))
            for match in re.finditer(r"(?<!\S)(?:中|高)\s*\d+(?:\.\d+)?%", value):
                start = match.start()
                widget.tag_add("mid_high_cloud", f"1.0+{start}c", f"1.0+{match.end()}c")
            for match in re.finditer(r"可染色云占比：[^\n]+", value):
                widget.tag_add("tintable_ratio", f"1.0+{match.start()}c", f"1.0+{match.end()}c")
            for match in re.finditer(r"(?:模型数据上线|模型数据处理完成|模式起报时间|模型数据时间)：[^\n]+", value):
                widget.tag_add("model_time", f"1.0+{match.start()}c", f"1.0+{match.end()}c")
        except Exception:
            pass
        widget.configure(state="disabled")

    def _export_live_curve_comparison(self, source_xlsx, result, out_dir):
        """若输入是调试导出的 Excel，则把原单次曲线与实况模拟曲线逐分钟并排导出。"""
        try:
            from openpyxl import load_workbook, Workbook
            from openpyxl.styles import Font, PatternFill, Alignment
            from openpyxl.utils import get_column_letter
        except ImportError:
            return None
        try:
            src = load_workbook(source_xlsx, data_only=True, read_only=True)
            if "单次模式曲线" not in src.sheetnames:
                src.close()
                return None
            src_ws = src["单次模式曲线"]
            src_rows = list(src_ws.iter_rows(min_row=2, values_only=True))
            src.close()
            single = {}
            for row in src_rows:
                if not row or not row[0]:
                    continue
                key = str(row[0]).strip()[:19]
                single[key] = row
            dynamic = result.get("dynamic_light_curve", {}).get("samples", [])
            wb = Workbook()
            ws = wb.active
            ws.title = "曲线逐点对照"
            ws.append(["时间", "单次亮度", "实况亮度", "实况-单次", "单次太阳高度角", "实况太阳高度角",
                       "单次RGB", "实况RGB"])
            for point in dynamic:
                dt = point.get("datetime")
                if not isinstance(dt, datetime):
                    continue
                key = dt.strftime("%Y-%m-%d %H:%M:%S")
                original = single.get(key)
                single_b = original[4] if original and len(original) > 4 else None
                single_alt = original[2] if original and len(original) > 2 else None
                single_rgb = "" if not original or len(original) < 8 else f"{original[5]},{original[6]},{original[7]}"
                live_b = point.get("brightness")
                live_alt = point.get("solar_altitude_deg")
                color = point.get("color") or (0, 0, 0)
                live_rgb = f"{color[0]},{color[1]},{color[2]}"
                delta = (float(live_b) - float(single_b)) if isinstance(single_b, (int, float)) and isinstance(live_b, (int, float)) else None
                ws.append([key, single_b, live_b, delta, single_alt, live_alt, single_rgb, live_rgb])
            summary = wb.create_sheet("峰值摘要")
            summary.append(["项目", "单次模式", "实况模拟", "差异/说明"])
            single_peak = None
            if single:
                try:
                    best = max((r for r in single.values() if isinstance(r[4], (int, float))), key=lambda r:r[4])
                    single_peak = (best[4], str(best[0]))
                except Exception:
                    pass
            live_peak = result.get("dynamic_light_curve", {}).get("peak")
            live_peak_pair = (live_peak.get("brightness"), live_peak.get("datetime").strftime("%Y-%m-%d %H:%M:%S")) if live_peak else (None, None)
            summary.append(["峰值亮度", single_peak[0] if single_peak else None, live_peak_pair[0],
                            (round(float(live_peak_pair[0])-float(single_peak[0]), 2) if single_peak and live_peak_pair[0] is not None else "无法比较")])
            summary.append(["峰值时间", single_peak[1] if single_peak else None, live_peak_pair[1], "时间戳按秒对齐；若事件时刻有微秒，显示时已取整到秒"])
            summary.append(["曲线定义", "单次模式原始结果", "实况模拟重新计算", "输入层高按低/中/高云固定高度带近似映射；云层输入信息不同仍可能产生差异"])
            for sheet in wb.worksheets:
                sheet.freeze_panes = "A2"
                sheet.auto_filter.ref = sheet.dimensions
                for cell in sheet[1]:
                    cell.font = Font(bold=True, color="FFFFFF")
                    cell.fill = PatternFill("solid", fgColor="334155")
                    cell.alignment = Alignment(vertical="center", wrap_text=True)
                for col_idx in range(1, sheet.max_column+1):
                    vals = [str(sheet.cell(row=r, column=col_idx).value or "") for r in range(1, min(sheet.max_row, 80)+1)]
                    sheet.column_dimensions[get_column_letter(col_idx)].width = min(44, max(12, max((len(v) for v in vals), default=12)+2))
            out_path = os.path.join(out_dir, "动态曲线逐点对照.xlsx")
            wb.save(out_path)
            return out_path
        except Exception:
            # 对照表是调试附加产物，不应阻止正常实况模拟图生成。
            return None

    # ---------------- Excel 实况模拟 ----------------
    def run_live_simulation(self):
        """读取本地 Excel 实况云层区间，离线生成现场模拟图和剖面图。"""
        xlsx = filedialog.askopenfilename(
            title="选择实况模拟 Excel 文件", filetypes=[("Excel 工作簿", "*.xlsx"), ("所有文件", "*.*")]
        )
        if not xlsx:
            return
        try:
            data = self._read_live_simulation_excel(xlsx)
            result = self._calculate_live_simulation(data)
            out_dir = os.path.join(os.path.dirname(xlsx), f"实况模拟结果_{data['date'].isoformat()}_{data['direction_cn']}")
            os.makedirs(out_dir, exist_ok=True)
            scene_path = os.path.join(out_dir, "实况视觉模拟.jpg")
            profile_path = os.path.join(out_dir, "实况云层剖面.jpg")
            curve_path = os.path.join(out_dir, "动态亮度-色彩曲线.jpg")
            report_path = os.path.join(out_dir, "实况模拟分析.txt")
            self._draw_live_scene(data, result, scene_path)
            self._draw_live_profile(data, result, profile_path)
            self._draw_dynamic_light_curve(data, result, curve_path)
            palette_path = os.path.join(out_dir, "理想色彩与当前大气条件对照.jpg")
            self._draw_color_reference_palette(data, palette_path)
            with open(report_path, "w", encoding="utf-8-sig") as f:
                f.write(self._live_simulation_report(data, result, xlsx))
            comparison_path = self._export_live_curve_comparison(xlsx, result, out_dir)
            comparison_line = f"\n{comparison_path}" if comparison_path else "\n（输入文件没有‘单次模式曲线’工作表，未生成逐点对照表）"
            messagebox.showinfo(
                "实况模拟完成",
                f"方向：{data['direction_cn']}\n日期：{data['date']}\n发生概率估计：{result['inferred']['regular_score']}%\n有利情景上限：{result['inferred']['upper_score']}%\n相对亮度峰值：100/100；原始亮度指数：{result['inferred'].get('dynamic_peak_brightness', '—')}（{result['inferred'].get('dynamic_peak_time', '—')}）\n\n已生成：\n{scene_path}\n{profile_path}\n{curve_path}\n{palette_path}\n{report_path}"
            )
            try:
                import subprocess, sys
                if os.name == "nt":
                    os.startfile(out_dir)
            except Exception:
                pass
        except Exception as exc:
            messagebox.showerror("实况模拟失败", f"{exc}\n\n请检查 Excel 工作表名称、列名和数据格式。")

    @staticmethod
    def _parse_height_ranges(value):
        """解析例如“0~1000米，2000~6000米，8000~10000米”的多层高度。"""
        if value is None or not str(value).strip():
            return []
        text = str(value).replace("～", "~").replace("—", "~").replace("–", "~").replace("－", "~")
        # 兼容逗号、分号、顿号、换行分隔多个高度层。
        chunks = re.split(r"[,，;；、\n]+", text)
        out = []
        for chunk in chunks:
            chunk = chunk.strip().replace("米", "").replace("m", "").replace("M", "").replace(" ", "")
            if not chunk:
                continue
            m = re.fullmatch(r"(-?\d+(?:\.\d+)?)~(-?\d+(?:\.\d+)?)", chunk)
            if not m:
                raise ValueError(f"无法识别高度范围：{chunk}。请写成 0~1000米，多个高度层用逗号或分号分隔。")
            lo, hi = float(m.group(1)), float(m.group(2))
            if lo < 0 or hi <= lo:
                raise ValueError(f"高度范围无效：{chunk}；高度必须非负，且上限大于下限。")
            out.append((lo, hi))
        return out

    def _read_live_simulation_excel(self, path):
        try:
            from openpyxl import load_workbook
        except ImportError:
            raise RuntimeError("读取 Excel 需要 openpyxl。请在运行本脚本的 Python 环境执行：python -m pip install openpyxl")
        wb = load_workbook(path, data_only=True, read_only=True)
        if "基本信息" not in wb.sheetnames or "云层区间" not in wb.sheetnames:
            raise ValueError("Excel 必须包含‘基本信息’和‘云层区间’两个工作表。请使用随版本提供的模板。")
        meta = {}
        info_ws = wb["基本信息"]
        info_rows = list(info_ws.iter_rows(values_only=True))
        # 标准模板采用“字段 | 值”逐行布局；同时兼容首行列标题、第二行填值的布局。
        if info_rows:
            header = [str(v).strip() if v is not None else "" for v in info_rows[0]]
            if len(info_rows) > 1:
                for key, value in zip(header, info_rows[1]):
                    if key:
                        meta[key] = value
        for row in info_rows[1:]:
            if row and row[0] is not None:
                meta[str(row[0]).strip()] = row[1] if len(row) > 1 else None
        def get(key, default=None):
            v = meta.get(key, default)
            return default if v is None or str(v).strip() == "" else v
        direction_raw = str(get("类型", "晚霞")).strip()
        direction = "morning" if direction_raw in ("朝霞", "日出", "morning", "sunrise") else "evening" if direction_raw in ("晚霞", "日落", "evening", "sunset") else None
        if direction is None:
            raise ValueError("基本信息中的‘类型’请填写‘朝霞’或‘晚霞’。")
        try:
            dval = get("日期", date.today().isoformat())
            if isinstance(dval, datetime): dval = dval.date()
            if isinstance(dval, date): sim_date = dval
            else: sim_date = date.fromisoformat(str(dval).strip()[:10])
            lat, lon = float(get("纬度", 31.8047)), float(get("经度", 117.2214))
            elevation_m = float(get("海拔_m", get("观测点海拔_m", get("海拔（m）", get("海拔", 0.0)))))
            utc_offset = float(get("时区 UTC偏移", 8))
            aod_raw = get("AOD", None)
            aod = None if aod_raw is None else float(aod_raw)
            az_raw = get("太阳方位角_deg", None)
            event_azimuth = None if az_raw is None or str(az_raw).strip() == "" else float(az_raw)
        except Exception as exc:
            raise ValueError(f"基本信息中的日期、经纬度、时区或 AOD 格式不正确：{exc}")
        if not -90 <= lat <= 90 or not -180 <= lon <= 180 or not -12 <= utc_offset <= 14:
            raise ValueError("经纬度或 UTC 时区偏移超出有效范围。")
        if not -500 <= elevation_m <= 9000:
            raise ValueError("海拔应在 -500 至 9000 米之间。")
        if aod is not None and aod < 0: raise ValueError("AOD 不能小于 0。")
        ws = wb["云层区间"]
        rows = list(ws.iter_rows(values_only=True))
        if not rows: raise ValueError("‘云层区间’工作表没有数据。")
        headers = [str(x).strip() if x is not None else "" for x in rows[0]]
        aliases = {
            "距离起点_km": ["距离起点_km", "起始距离(km)", "起始距离_km", "距离起点"],
            "距离终点_km": ["距离终点_km", "结束距离(km)", "结束距离_km", "距离终点"],
            "云量_percent": ["云量_percent", "云量(%)", "云量", "云量百分比"],
            "云高度范围_m": ["云高度范围_m", "云高度范围", "高度范围(m)", "高度范围"],
        }
        col = {}
        for target, opts in aliases.items():
            idx = next((headers.index(o) for o in opts if o in headers), None)
            if idx is None: raise ValueError(f"‘云层区间’缺少列：{target}。请勿修改模板的列名。")
            col[target] = idx
        zones = []
        for line_no, row in enumerate(rows[1:], start=2):
            if not row or all(v is None or str(v).strip()=="" for v in row): continue
            try:
                start = float(row[col["距离起点_km"]]); end = float(row[col["距离终点_km"]])
                cover = float(row[col["云量_percent"]]); layers = self._parse_height_ranges(row[col["云高度范围_m"]])
            except Exception as exc:
                raise ValueError(f"云层区间第 {line_no} 行数据错误：{exc}")
            if start < 0 or end <= start: raise ValueError(f"第 {line_no} 行距离区间无效：终点必须大于起点，且距离不能为负。")
            if not 0 <= cover <= 100: raise ValueError(f"第 {line_no} 行云量必须在 0~100% 之间。")
            if not layers and cover > 0:
                raise ValueError(f"第 {line_no} 行云量大于 0%，必须至少填写一个高度范围；若该段明确无云，请将云量填 0%，高度范围留空。")
            zones.append({"start":start, "end":end, "cover":cover, "layers":layers, "row":line_no})
        event_raw = get("事件时刻", None)
        event_datetime = None
        if event_raw is not None:
            try:
                event_datetime = datetime.fromisoformat(str(event_raw).strip())
            except Exception:
                raise ValueError("基本信息中的‘事件时刻’格式不正确，请使用 YYYY-MM-DD HH:MM:SS；也可留空使用程序计算的日出/日落时刻。")
        wb.close()
        if not zones: raise ValueError("至少需要填写一条云层区间记录。")
        zones.sort(key=lambda z:(z["start"], z["end"], min((lo for lo,hi in z["layers"]), default=-1)))
        for i,z in enumerate(zones):
            if i and z["start"] < zones[i-1]["end"] - 1e-6:
                prev = zones[i-1]
                same_distance_band = abs(z["start"]-prev["start"]) <= 1e-6 and abs(z["end"]-prev["end"]) <= 1e-6
                vertical_overlap = any(max(a0,b0) < min(a1,b1)-1e-6
                                       for a0,a1 in z["layers"] for b0,b1 in prev["layers"])
                # Debug Excel 可在同一距离区间用多行分别表达低/中/高云量；仅允许完全相同距离段且高度层不重叠。
                if not (same_distance_band and not vertical_overlap):
                    raise ValueError(f"距离区间重叠：第 {prev['row']} 行与第 {z['row']} 行。只有完全相同距离段且高度层互不重叠时，才允许分多行填写不同云层。")
            if i and z["start"] > zones[i-1]["end"] + 1e-6:
                raise ValueError(f"距离区间不连续：第 {zones[i-1]['row']} 行结束于 {zones[i-1]['end']:g} km，第 {z['row']} 行从 {z['start']:g} km 开始。请补上中间区间；明确无云时填云量 0%。")
        if zones[0]["start"] > 1e-6:
            raise ValueError("距离区间必须从 0 km 开始；请补上 0 到第一个区间起点的记录。")
        return {"direction":direction, "direction_cn":"朝霞" if direction=="morning" else "晚霞", "date":sim_date,
                "place":str(get("地点", "未命名地点")), "lat":lat, "lon":lon, "elevation_m":elevation_m,
                "utc_offset":utc_offset, "aod":aod, "visibility_km":(float(get("能见度_km")) if get("能见度_km", None) is not None else None),
                "event_datetime":event_datetime, "event_azimuth":event_azimuth, "zones":zones, "source_excel":path}

    @staticmethod
    def _analyze_solar_path_barriers(zones):
        """旧版静态屏障判定停用。

        旧逻辑只扫描 0/1/2°，并把远处同高度带的云区相交直接换算成固定扣分，
        会把连续高云误判为强屏障。v1.4.25 将时间变化的遮挡交给动态光路曲线评估；
        此处不再仅凭高云高度带相交扣分。本地低云可见性约束由独立的
        apply_low_cloud_screen_constraint 处理；远端连续低云经验封顶已取消。
        """
        return {
            "penalty": 0.0,
            "upper_penalty": 0.0,
            "severity": "改用动态光路评估",
            "barriers": [],
            "note": ("已停用旧版静态高云屏障扣分：它仅扫描 0°/1°/2°，并可能把同一连续高云层的几何相交误判为强屏障。"
                     "本版使用逐分钟太阳高度角、云层高度与距离估算动态受光；仅本地低云可见性约束单独保留，远端连续低云经验封顶已停用。"
                     "云量不是云光学厚度，动态曲线属于经验几何估算，不是三维云体或辐射传输模拟。")
        }

    @staticmethod
    def _dynamic_cloud_color(solar_altitude_deg):
        """Solar-altitude reference colour, with pink/magenta twilight support.

        This remains an illustrative hue, not a real-world RGB prediction.
        Strict light gates, cloud area, AOD and visibility live in other modules.
        """
        from burning_sky.cloud_color_palette import cloud_rgb
        return cloud_rgb(solar_altitude_deg)

    def _build_dynamic_light_curve(self, data, zones, sun_event, single_mode=False, accepted_gaps=None):
        """按分钟扫描日出/日落前后动态受光，输出 0–100 亮度指数与示意色。

        单次单模式与 Excel 实况模拟共用同一套计算：球形地球地平线几何、距离权重、受光比例、
        最强异层遮挡衰减，以及能见度/AOD 修正。两种模式的输入云区/高度层来源不同，但算法定义一致。
        亮度是相对指数，不是实测辐射亮度。
        """
        if not sun_event or not sun_event[0]:
            return {"samples": [], "peak": None, "note": "无法计算日出/日落时刻，未生成动态曲线。"}
        event_dt=sun_event[0]
        is_morning=data.get("direction")=="morning"
        # 朝霞、晚霞统一只展示太阳事件前后各 30 分钟，共 1 小时。
        start_dt=event_dt-timedelta(minutes=30)
        end_dt=event_dt+timedelta(minutes=30)
        earth_r=6371.0088
        cloud_layers=[]
        # 即使 Excel 是 0–200 km 一个宽区间，也要在内部细分距离采样，
        # 否则只用区间中点会漏掉更远高云在日落后仍被照亮的时间窗口。
        spatial_step_km=5.0
        for zi,z in enumerate(zones):
            width=max(0.1,z["end"]-z["start"])
            n=max(1,int(math.ceil(width/spatial_step_km)))
            for seg_i in range(n):
                seg_start=z["start"]+width*seg_i/n
                seg_end=z["start"]+width*(seg_i+1)/n
                dist=(seg_start+seg_end)/2.0
                # Clear gaps are light corridors, not target clouds. Target every real cloud cell.
                seg_width=max(0.1,seg_end-seg_start)
                for lo,hi in z["layers"]:
                    if hi <= 1500 or hi <= lo:
                        continue
                    mid=(lo+hi)/2000.0
                    # 单次单模式与实况模拟使用完全相同的距离权重，避免同一类曲线因入口模式不同而改变定义。
                    # 采用实况模拟已使用的 1/(1+d/350)；这是经验权重，不是严格辐射传输或视角立体角模型。
                    spatial_weight = 1.0/(1.0+dist/350.0)
                    weight=seg_width*max(0.25,(hi-lo)/1000.0)*spatial_weight
                    cloud_layers.append({"zone_index":zi,"zone":z,"dist":dist,
                                         "segment_start":seg_start,"segment_end":seg_end,
                                         "lo_km":lo/1000.0,"hi_km":hi/1000.0,
                                         "mid_km":mid,"weight":weight,"cover":z["cover"]})
        total_weight=sum(x["weight"] for x in cloud_layers)
        if total_weight <= 0:
            return {"samples": [], "peak": None, "note": "没有可参与动态受光估算的 1.5 km 以上云层。"}
        vis=data.get("visibility_km")
        # 缺少能见度数据时不主动假定空气浑浊；否则会无依据地把所有曲线压灰。
        visibility_factor=1.0 if vis is None else max(0.35,min(1.0,0.35+0.65*min(float(vis),30.0)/30.0))
        aod=data.get("aod")
        # AOD 对亮度仍做温和消光；颜色灰化另用独立的 atmospheric_color_quality，高 AOD 下采用强非线性去饱和。
        aod_factor=math.exp(-0.35*max(0.0,float(aod))) if aod is not None else 1.0
        if vis is None:
            visibility_color_quality=1.0
        else:
            # 能见度 30 km 及以上近似不灰化；低能见度才逐渐降低饱和度。
            visibility_color_quality=max(0.0,min(1.0,(float(vis)-2.0)/28.0))
        aod_color_quality=aod_color_quality_factor(aod)
        atmospheric_color_quality=max(0.0,min(1.0,visibility_color_quality*aod_color_quality))
        # 如果输入中恰有近地相对湿度，则只作为温和灰化因素；缺测不推断水汽含量。
        rh=data.get("relative_humidity", data.get("humidity"))
        if rh is not None:
            try:
                rh=float(rh)
                atmospheric_color_quality *= max(0.78,min(1.0,1.0-max(0.0,rh-70.0)*0.007))
            except (TypeError, ValueError):
                pass
        # 空气质量仅影响色彩表现，不参与常规概率或规模计算。优先采用明确的 AQI，
        # 缺失时再由 PM2.5/PM10 估算温和的去饱和系数；不把缺测当作污染。
        aqi = data.get("aqi", data.get("air_quality_index"))
        pm25 = data.get("pm2_5", data.get("pm25"))
        pm10 = data.get("pm10")
        air_quality_factor = 1.0
        try:
            if aqi is not None:
                aq = max(0.0, float(aqi))
                air_quality_factor = max(0.72, min(1.0, 1.0 - max(0.0, aq - 50.0) * 0.0012))
            else:
                particulate = max(float(pm25 or 0.0), float(pm10 or 0.0) * 0.5)
                if particulate > 0:
                    air_quality_factor = max(0.76, min(1.0, 1.0 - max(0.0, particulate - 15.0) * 0.003))
        except (TypeError, ValueError):
            air_quality_factor = 1.0
        atmospheric_color_quality=max(0.0,min(1.0,atmospheric_color_quality * air_quality_factor))
        samples=[]
        count=int((end_dt-start_dt).total_seconds()//60)
        for minute in range(count+1):
            dt=start_dt+timedelta(minutes=minute)
            solar_alt,solar_az=solar_position(dt,data["utc_offset"],data["lat"],data["lon"])
            weighted_light=0.0
            color_weight=0.0
            transmitted_color_weight=0.0
            # 分母只统计当前太阳几何条件下“有机会被直射照亮”的云层权重。
            # 旧版把此刻已处于地球阴影中的中低云也放进固定分母，导致高云仍受光时
            # 亮度被大量不发光云层稀释，出现“峰值仅 16/100”的假低值。
            eligible_weight=0.0
            tintable_cloud_area=0.0
            for target in cloud_layers:
                z=target["zone"]
                dist=target["dist"]
                # 目标位于日落/日出方向时，局地地平线相对观测点旋转约 d/R。
                local_alt=solar_alt+math.degrees(dist/earth_r)
                base_h=target["lo_km"]; top_h=target["hi_km"]
                def shadow_threshold(h_km):
                    return -math.degrees(math.acos(max(-1.0,min(1.0,earth_r/(earth_r+max(0.0,h_km))))))
                base_thr=shadow_threshold(base_h)
                top_thr=shadow_threshold(top_h)
                if local_alt >= base_thr:
                    lit_fraction=1.0
                elif local_alt <= top_thr:
                    lit_fraction=0.0
                else:
                    denom=max(1e-6,base_thr-top_thr)
                    lit_fraction=max(0.0,min(1.0,(local_alt-top_thr)/denom))
                if lit_fraction <= 0 or target["cover"] <= 0:
                    continue
                # 分母按“实际受光比例”计权：仅有极薄边缘进入阳光的云层，
                # 不能像整层完全受光一样贡献完整分母，否则日出/日落附近会被人为压低峰值。
                eligible_weight += target["weight"] * lit_fraction
                # 检查太阳方向更远处的“不同高度层”是否与从目标云层延伸出去的光线相交。
                # 同一高度带的连续高云不再被当作硬屏障，避免旧版误判；异层相交只做渐进衰减。
                attenuation=1.0
                target_band=(target["lo_km"],target["hi_km"])
                target_alt=solar_alt+math.degrees(dist/earth_r)
                # 关键修正：cloud_layers 按 5 km 细分，一个宽云区会产生许多相邻采样段。
                # 旧逻辑把这些同属一个 Excel 距离区间的采样段重复当成独立遮挡物相乘，
                # 轻易把亮度压到个位数/十几。这里先按原始云区聚合，每个区间最多扣减一次，
                # 同一区间不同高度层只保留最强的有效遮挡，避免“重复计数”。
                zone_opacity={}
                for blocker in cloud_layers:
                    if blocker["zone_index"] == target["zone_index"]:
                        continue
                    if blocker["dist"] <= dist+2.5:
                        continue
                    overlap=max(0.0,min(target_band[1],blocker["hi_km"])-max(target_band[0],blocker["lo_km"]))
                    target_thick=max(0.1,target_band[1]-target_band[0])
                    # 高度带大幅重叠通常是同一片连续高云，不把它再次认定为独立屏障。
                    # Even the same height band can block a ray when the geometry intersects it.
                    dx=max(0.0,blocker["dist"]-dist)
                    if dx <= 1.0:
                        continue
                    ray_h=target["mid_km"]+dx*math.tan(math.radians(target_alt))+dx*dx/(2.0*earth_r)
                    # 将云层边界与 20% 云量门槛做渐进过渡，避免一跨过硬阈值亮度就跳变。
                    if ray_h < blocker["lo_km"]:
                        vertical_gap=blocker["lo_km"]-ray_h
                    elif ray_h > blocker["hi_km"]:
                        vertical_gap=ray_h-blocker["hi_km"]
                    else:
                        vertical_gap=0.0
                    vertical_factor=max(0.0,min(1.0,1.0-vertical_gap/0.75))
                    cover_factor=max(0.0,min(1.0,(float(blocker["cover"])-8.0)/32.0))
                    if vertical_factor > 0.0 and cover_factor > 0.0:
                        opacity=min(1.0, max(0.0, float(blocker['cover']) / 100.0) * vertical_factor)
                        zi=blocker["zone_index"]
                        zone_opacity[zi]=max(zone_opacity.get(zi,0.0),opacity)
                # 这些区间是沿同一观测方向的简化采样，不是独立、可无限相乘的真实遮光片。
                # 旧版将多个区间的 opacity 连乘，容易让普通高云层被重复衰减到 16/100 甚至更低。
                # 动态曲线只对最强的一个异层遮挡做有限衰减；严格的低云屏障仍由独立评分规则处理。
                strongest_opacity=max(zone_opacity.values(), default=0.0)
                # 两种模式统一采用实况模拟原有的有限异层遮挡衰减，避免同一曲线在不同入口下
                # 一边考虑光路遮挡、一边完全忽略遮挡。只取最强一处，不对多个采样区间连乘。
                attenuation = max(0.0, 1.0-strongest_opacity)
                # Do not count nearly opaque rays as illuminated clouds.
                if attenuation < 0.12:
                    attenuation = 0.0
                contribution=target["weight"]*(target["cover"]/100.0)*lit_fraction
                weighted_light += contribution*attenuation
                color_weight += contribution
                transmitted_color_weight += contribution*attenuation
                # 染色云面积代理量：按有效受光、云量和遮挡后的贡献累加，
                # 用于峰值云色选点，避免单纯按亮度峰值挑到云量很少的时刻。
                tintable_cloud_area += contribution*attenuation
            # 亮度定义为“当前可受光云层中的受光覆盖指数”，而不是所有高度层的平均值。
            # 这样太阳落低后，未受光的低层/中层不会把仍被照亮的高云峰值压得过低。
            raw_brightness=100.0*weighted_light/max(1e-9,eligible_weight)
            brightness=max(0.0,min(100.0,raw_brightness*visibility_factor*aod_factor))
            base_color=self._dynamic_cloud_color(solar_alt)
            # 分清三个概念：太阳高度决定基础色相；云层受光/遮挡主要影响亮度；
            # 灰化只由能见度、AOD，以及确实存在的湿度输入影响。不能把云量遮挡直接当成雾霾。
            transmission=(transmitted_color_weight/max(1e-9,color_weight)) if color_weight>0 else 0.0
            air_transmission=max(0.0,min(1.0,visibility_factor*aod_factor))
            color_quality=atmospheric_color_quality
            # 颜色只由太阳高度角的基础色相 + 大气灰化共同决定。
            # 云层遮挡/受光不足只反映在亮度纵轴，不再把曲线颜色额外压灰或压暗。
            # 即使当前没有有效受光云层，也保留该时刻的大气色彩估计，避免用灰色代替遮挡。
            r,g,b=[v/255.0 for v in base_color]
            h,l,sat=colorsys.rgb_to_hls(r,g,b)
            # AOD 色彩衰减采用分段非线性曲线：AOD=0.8 时接近中性灰；低能见度和实际输入的高湿度仍可进一步降低饱和度。
            sat *= 0.08+0.92*color_quality
            rr,gg,bb=colorsys.hls_to_rgb(h,max(0.0,min(1.0,l)),max(0.0,min(1.0,sat)))
            color=(int(round(rr*255)),int(round(gg*255)),int(round(bb*255)))
            # Only the pre-sunrise morning / post-sunset evening segment is
            # eligible for this fire-cloud timeline.
            in_twilight = dt < event_dt if is_morning else dt > event_dt
            geometry_valid = in_twilight and eligible_weight > 1e-9 and transmitted_color_weight > 1e-9
            samples.append({"datetime":dt,"minutes_from_event":(dt-event_dt).total_seconds()/60.0,
                            "solar_altitude_deg":solar_alt,"solar_azimuth_deg":solar_az,
                            # 几何无效时明确标记为断点；前端不得连接/插值跨越该点。
                            "geometry_valid":bool(geometry_valid),
                            "tintable_cloud_area":round(tintable_cloud_area,6),
                            "brightness":round(brightness,1) if geometry_valid else 0.0,"color":color,
                            "optical_transmission":round(color_quality,3),
                            "atmospheric_color_quality":round(atmospheric_color_quality,3),
                            "path_transmission":round(transmission,3),
                            "air_transmission":round(air_transmission,3)})
        # Discard negligible twilight tails: they are not a meaningful visible cloud-color window.
        _max_area=max((float(x['tintable_cloud_area']) for x in samples),default=0.0)
        _area_floor=max(1e-8, _max_area*0.03)
        for point in samples:
            if point['tintable_cloud_area'] < _area_floor:
                point['geometry_valid']=False
                point['brightness']=0.0
                point['tintable_cloud_area']=0.0
        # 新增本次预测内部的相对亮度：本时窗峰值=100，其余时刻按原始亮度比例缩放。
        # 原始 brightness 不覆盖，避免不同日期的绝对条件强弱信息丢失。
        raw_peak=max((float(x["brightness"]) for x in samples), default=0.0)
        for point in samples:
            point["relative_brightness"] = round(
                100.0 * float(point["brightness"]) / raw_peak, 1
            ) if raw_peak > 0 else 0.0
        valid_samples=[x for x in samples if x.get("geometry_valid")]
        # 峰值云色优先取染色云面积最大的有效时刻；面积相近时再比较相对亮度。
        peak=max(valid_samples,key=lambda x:(x.get("tintable_cloud_area",0.0),
                                             x.get("relative_brightness",0.0))) if valid_samples else None
        return {"samples":samples,"peak":peak,"raw_peak_brightness":round(raw_peak,1),
                "note":"逐分钟估算；brightness 是保留的原始受光覆盖经验指数，relative_brightness 是本次预测窗口内归一化的相对亮度（窗口峰值=100）。相对亮度适合观察同一次预测内的起伏，不可用于比较不同日期的绝对强弱。原始指数结合受光几何、有限的最强异层光路衰减及 AOD/能见度修正；色彩灰化与亮度衰减分开处理。它不是实测辐射亮度或真实色度预测。"}

    def _draw_color_reference_palette(self, data, path):
        """输出理想通透空气参考色与当前大气修正色，便于检查灰化是否过度。"""
        if Image is None:
            raise RuntimeError("生成色彩参考图需要 Pillow：python -m pip install pillow")
        from PIL import ImageDraw
        W,H=1500,620
        img=Image.new("RGB",(W,H),(248,249,251)); d=ImageDraw.Draw(img)
        title=self._jpg_font(34,True); label=self._jpg_font(23); small=self._jpg_font(18)
        d.text((55,30),"火烧云色彩参考｜理想空气 vs 当前大气条件",font=title,fill=(30,41,59))
        aod=data.get("aod"); vis=data.get("visibility_km")
        rh=data.get("relative_humidity",data.get("humidity"))
        d.text((58,82),f"AOD：{'缺测' if aod is None else f'{float(aod):.3f}'}    能见度：{'缺测' if vis is None else f'{float(vis):.1f} km'}    相对湿度：{'缺测' if rh is None else f'{float(rh):.0f}%'}",font=label,fill=(71,85,105))
        vis_q=1.0 if vis is None else max(0.0,min(1.0,(float(vis)-2.0)/28.0))
        aod_q=aod_color_quality_factor(aod)
        quality=max(0.0,min(1.0,vis_q*aod_q))
        if rh is not None:
            try: quality *= max(0.78,min(1.0,1.0-max(0.0,float(rh)-70.0)*0.007))
            except (TypeError,ValueError): pass
        d.text((58,140),"理想参考色：高透明度、低 AOD、无额外湿度惩罚（用于检查基础色带）",font=label,fill=(55,65,81))
        d.text((58,330),"当前条件色：按本次输入的 AOD / 能见度 / 可用湿度修正饱和度",font=label,fill=(55,65,81))
        swatches=[(0.5,"太阳高度 ≥ +0.5°"),(-0.5,"约 -0.5°"),(-2.0,"约 -2°"),(-4.5,"约 -4.5°")]
        margin=58; gap=18; sw=(W-2*margin-3*gap)//4
        for i,(alt,caption) in enumerate(swatches):
            x=margin+i*(sw+gap); ideal=self._dynamic_cloud_color(alt)
            rr,gg,bb=[v/255.0 for v in ideal]; hh,ll,ss=colorsys.rgb_to_hls(rr,gg,bb)
            rr,gg,bb=colorsys.hls_to_rgb(hh,ll,ss*(0.08+0.92*quality))
            current=(int(round(rr*255)),int(round(gg*255)),int(round(bb*255)))
            d.rounded_rectangle((x,180,x+sw,280),radius=10,fill=ideal)
            d.rounded_rectangle((x,370,x+sw,470),radius=10,fill=current)
            d.text((x+3,292),caption,font=small,fill=(55,65,81))
            d.text((x+3,482),f"RGB {ideal[0]},{ideal[1]},{ideal[2]}",font=small,fill=(55,65,81))
            d.text((x+3,512),f"RGB {current[0]},{current[1]},{current[2]}",font=small,fill=(55,65,81))
        d.text((58,570),f"本次大气色彩保留系数：{quality:.2f}。此图用于算法调试，不是对真实云彩 RGB 的精确预报。",font=small,fill=(71,85,105))
        img.save(path,"JPEG",quality=95,subsampling=0,optimize=True)

    def _draw_dynamic_light_curve(self, data, result, path):
        """绘制时间-亮度二维曲线，线段颜色随估算色相由灰暖色转红、暗红。"""
        if Image is None:
            raise RuntimeError("生成动态曲线需要 Pillow：python -m pip install pillow")
        from PIL import ImageDraw
        samples=result.get("dynamic_light_curve",{}).get("samples",[])
        if not samples:
            raise RuntimeError("当前案例无法生成动态亮度曲线：缺少太阳时刻或可用高云层。")
        W,H=1800,1000
        img=Image.new("RGB",(W,H),(255,255,255)); d=ImageDraw.Draw(img)
        title_font=self._jpg_font(32,True); label_font=self._jpg_font(20); small_font=self._jpg_font(16)
        d.text((55,25),f"{data['place']}｜{data['date']}｜{data['direction_cn']} 动态亮度-色彩曲线",font=title_font,fill=(30,41,59))
        d.text((58,72),"横轴：相对日出/日落时刻（分钟）｜纵轴：本次预测相对亮度（峰值=100）｜颜色按原始受光指数示意：金黄/橙红 → 红 → 暗红",font=label_font,fill=(71,85,105))
        left,right,top,bottom=130,1720,145,850
        def X(i): return left+(right-left)*i/max(1,len(samples)-1)
        def Y(v): return bottom-(bottom-top)*max(0,min(100,v))/100.0
        # 横向网格及坐标标注
        for v in range(0,101,20):
            yy=Y(v); d.line((left,yy,right,yy),fill=(220,226,234),width=1)
            d.text((left-18,yy),str(v),font=label_font,fill=(71,85,105),anchor="rm")
        d.line((left,top,left,bottom),fill=(100,116,139),width=2)
        d.line((left,bottom,right,bottom),fill=(100,116,139),width=2)
        # 白底导出图直接使用模型估算 RGB，不做饱和度/明度增强，避免人为美化色彩。
        for i in range(len(samples)-1):
            x0,x1=X(i),X(i+1); y0,y1=Y(samples[i]["relative_brightness"]),Y(samples[i+1]["relative_brightness"])
            c=tuple(max(0,min(255,int(v))) for v in samples[i].get("color",(190,125,105)))
            fill=tuple(int(255*0.08+c[k]*0.92) for k in range(3))
            d.polygon([(x0,bottom),(x0,y0),(x1,y1),(x1,bottom)],fill=fill)
            d.line((x0,y0,x1,y1),fill=c,width=5)
        # 不同颜色的逐分钟线段在像素边界可能出现细小白缝；覆盖接点以保证视觉连续。
        for i, sample in enumerate(samples):
            px, py = X(i), Y(sample["relative_brightness"])
            c = tuple(max(0,min(255,int(v))) for v in sample.get("color",(190,125,105)))
            d.ellipse((px-2,py-2,px+2,py+2),fill=c)
        # 连续色带同样使用模型估算色，不做增强；曲线下方面积仅做 8% 白色混合，避免大面积浅色填充造成整体发灰的视觉错觉。
        band_top,band_bottom=890,914
        for i,sample in enumerate(samples):
            xa=int(X(i)); xb=int(X(i+1)) if i+1<len(samples) else right
            if xb<=xa: xb=xa+1
            c=tuple(max(0,min(255,int(v))) for v in sample.get("color",(190,125,105)))
            d.rectangle((xa,band_top,xb,band_bottom),fill=c)
        d.text((left,band_bottom+8),"时刻色彩（模型估算 RGB；遮挡与空气透明度会影响色彩）",font=small_font,fill=(71,85,105))
        # 横轴使用实际本地钟点，首尾和事件时刻均标注；其他刻度约每 10 分钟显示。
        for i,sample in enumerate(samples):
            m=sample["minutes_from_event"]
            is_event=abs(m)<0.51
            if i not in (0,len(samples)-1) and not is_event and abs(m/10-round(m/10))>0.03:
                continue
            xx=X(i); d.line((xx,bottom,xx,bottom+8),fill=(170,179,194),width=1)
            label=sample["datetime"].strftime("%H:%M")
            if is_event: label += " 日出" if data.get("direction")=="morning" else " 日落"
            d.text((xx,bottom+18),label,font=small_font,fill=(71,85,105),anchor="mt")
        # 峰值点和说明
        peak=result.get("dynamic_light_curve",{}).get("peak")
        if peak:
            pi=min(range(len(samples)),key=lambda i:abs((samples[i]["datetime"]-peak["datetime"]).total_seconds()))
            px,py=X(pi),Y(peak["relative_brightness"])
            d.ellipse((px-7,py-7,px+7,py+7),fill=peak["color"],outline=(255,255,255),width=2)
            peak_label=f"相对峰值 {peak['relative_brightness']:.1f}/100｜原始指数 {peak['brightness']:.1f}｜{peak['datetime'].strftime('%H:%M')}｜太阳高度 {peak['solar_altitude_deg']:.2f}°"
            d.rounded_rectangle((left+20,top+15,left+710,top+62),radius=10,fill=(245,247,250),outline=(203,213,225),width=1)
            d.text((left+35,top+26),peak_label,font=label_font,fill=(30,41,59))
        d.text((W/2,950),"本地时间（HH:MM）",font=label_font,fill=(51,65,85),anchor="mt")
        d.text((25,115),"相对亮度",font=label_font,fill=(51,65,85))
        img.save(path,"JPEG",quality=95,subsampling=0,optimize=True)

    @staticmethod
    def _filter_live_zones_for_observer_elevation(zones, elevation_m, radius_km=80.0):
        """按“先验证云洞、再决定是否启用”的规则处理高海拔机位。

        所有云层高度均为绝对海拔 ASL。规则：
        1) 海拔为0，或本地0–80 km参考云底高于机位：完整沿用原算法；
        2) 若机位高于本地参考云底，先用0–80 km内高于机位的云层重估新云底和理论极限云距；
        3) 仅当新极限云距内、80 km以外存在明确的宽云洞（云量<=15%、有效宽度>=15 km，且路径上云洞两侧均有云区证据），
           才正式移除所有低于机位的云层并重新评分；否则回退原始0 m逻辑。
        """
        try:
            elevation_m = float(elevation_m or 0.0)
        except (TypeError, ValueError):
            elevation_m = 0.0
        original = [dict(z, layers=list(z.get("layers", []))) for z in zones]
        if not math.isfinite(elevation_m) or elevation_m <= 0:
            return original, {
                "enabled": False, "radius_km": radius_km, "removed_layers": 0,
                "removed_zone_km": 0.0, "candidate_cloud_base_m": None,
                "candidate_reach_km": None, "gap_evidence": None,
                "note": "观测点海拔为0 m或无效，完整沿用原算法。"
            }

        local_zones = [z for z in original if float(z["start"]) < radius_km and float(z["end"]) > 0]
        local_layers = [(lo, hi) for z in local_zones for lo, hi in z.get("layers", [])]
        if not local_layers:
            return original, {
                "enabled": False, "radius_km": radius_km, "removed_layers": 0,
                "removed_zone_km": 0.0, "candidate_cloud_base_m": None,
                "candidate_reach_km": None, "gap_evidence": None,
                "note": "0–80 km内没有可用于估算本地云底的高度层，回退原始0 m算法。"
            }
        local_base_m = min(lo for lo, hi in local_layers)
        if local_base_m > elevation_m:
            return original, {
                "enabled": False, "radius_km": radius_km, "removed_layers": 0,
                "removed_zone_km": 0.0, "local_base_m": local_base_m,
                "candidate_cloud_base_m": None, "candidate_reach_km": None,
                "gap_evidence": None,
                "note": f"本地参考云底 {local_base_m:.0f} m 高于机位 {elevation_m:.0f} m，保持原算法，不启用海拔过滤。"
            }

        # 只用0–80 km采样重估新云底：暂时排除低于机位的层，并裁切穿过机位高度的层。
        candidate_layers = []
        for z in local_zones:
            for lo, hi in z.get("layers", []):
                if hi <= elevation_m:
                    continue
                candidate_layers.append((max(lo, elevation_m), hi))
        if not candidate_layers:
            return original, {
                "enabled": False, "radius_km": radius_km, "removed_layers": 0,
                "removed_zone_km": 0.0, "local_base_m": local_base_m,
                "candidate_cloud_base_m": None, "candidate_reach_km": None,
                "gap_evidence": None,
                "note": f"机位 {elevation_m:.0f} m 高于0–80 km内全部云层，无法从近场采样重估新云底，回退原始0 m算法。"
            }
        candidate_base_m = min(lo for lo, hi in candidate_layers)
        candidate_reach_km = math.sqrt(8.0 * 6371.0088 * max(0.0, candidate_base_m / 1000.0))

        # 在新极限云距内寻找80 km以外的明确云洞。云洞宽度按与[80 km, 新极限云距]的交集计算；
        # 云洞后方云区可以延伸到极限云距以外，用来确认它是云层间隙而非路径终点。
        cloud_zones = [z for z in original if float(z.get("cover", 0.0)) > 15.0 and z.get("layers")]
        gap_evidence = []
        for z in original:
            start, end = float(z["start"]), float(z["end"])
            cover = float(z.get("cover", 0.0))
            if cover > 15.0 or end <= radius_km or start >= candidate_reach_km:
                continue
            clipped_start = max(start, radius_km)
            clipped_end = min(end, candidate_reach_km)
            if clipped_end - clipped_start < 15.0:
                continue
            has_left_cloud = any(float(c["start"]) < start and float(c["end"]) > 0 for c in cloud_zones)
            has_right_cloud = any(float(c["start"]) >= end - 1e-6 for c in cloud_zones)
            if has_left_cloud and has_right_cloud:
                gap_evidence.append({"start_km": clipped_start, "end_km": clipped_end,
                                     "width_km": clipped_end-clipped_start, "cover": cover})

        if not gap_evidence:
            return original, {
                "enabled": False, "radius_km": radius_km, "removed_layers": 0,
                "removed_zone_km": 0.0, "local_base_m": local_base_m,
                "candidate_cloud_base_m": candidate_base_m,
                "candidate_reach_km": candidate_reach_km, "gap_evidence": [],
                "note": (f"机位 {elevation_m:.0f} m 高于本地参考云底 {local_base_m:.0f} m；"
                         f"近场重估云底 {candidate_base_m:.0f} m、极限云距约 {candidate_reach_km:.0f} km，"
                         f"但80 km以外至极限云距内未找到明确云洞，回退原始0 m算法。")
            }

        # 有明确漏光云洞证据后，正式移除所有低于机位的云层（不局限于80 km）；
        # 穿过机位高度的云层只保留高于机位的部分。其后由原评分/云洞/距离流程统一重算。
        out = []
        removed_layers = 0
        removed_zone_km = 0.0
        for z in original:
            layers = []
            for lo, hi in z.get("layers", []):
                if hi <= elevation_m:
                    removed_layers += 1
                    continue
                if lo < elevation_m < hi:
                    layers.append((elevation_m, hi))
                    removed_layers += 1
                else:
                    layers.append((lo, hi))
            cover = float(z.get("cover", 0.0))
            if z.get("layers") and not layers:
                cover = 0.0
                removed_zone_km += float(z["end"]) - float(z["start"])
            out.append({**z, "cover": cover, "layers": layers, "elevation_filter_applied": True})
        out.sort(key=lambda z: (z["start"], z["end"], min((lo for lo, hi in z["layers"]), default=-1)))
        gap_summary = "; ".join(f"{g['start_km']:.0f}–{g['end_km']:.0f} km（{g['width_km']:.0f} km）" for g in gap_evidence)
        return out, {
            "enabled": True, "radius_km": radius_km, "removed_layers": removed_layers,
            "removed_zone_km": round(removed_zone_km, 3), "local_base_m": local_base_m,
            "candidate_cloud_base_m": candidate_base_m, "candidate_reach_km": candidate_reach_km,
            "gap_evidence": gap_evidence,
            "note": (f"机位 {elevation_m:.0f} m 高于本地参考云底 {local_base_m:.0f} m；"
                     f"0–80 km重估云底 {candidate_base_m:.0f} m、极限云距约 {candidate_reach_km:.0f} km；"
                     f"在80 km以外发现明确云洞：{gap_summary}。已移除所有低于机位的云层并重新计算。")
        }


    @staticmethod
    def _live_zone_band_cover(zones, band_lo, band_hi):
        """按原始距离采样计算某高度带云量，用于海拔过滤前后诊断。"""
        if not zones:
            return 0.0
        max_dist = max(z["end"] for z in zones)
        step = 5.0
        distances = []
        d = 0.0
        while d < max_dist:
            distances.append(d + min(step / 2, (max_dist - d) / 2))
            d += step
        if not distances or distances[-1] < max_dist:
            distances.append(max_dist)
        vals = []
        for dist in distances:
            matching = [z for z in zones if z["start"] <= dist < z["end"] or
                        (abs(dist - max_dist) < 1e-6 and z["end"] == max_dist)]
            layer_covers = [(lo, hi, float(z["cover"])) for z in matching
                            for lo, hi in z["layers"] if hi > band_lo and lo < band_hi]
            cover = sum(item[2] for item in layer_covers) / len(layer_covers) if layer_covers else 0.0
            weight = 1.0 / (1.0 + dist / 100.0)
            vals.append((cover, weight))
        return sum(v*w for v,w in vals) / sum(w for _,w in vals) if vals else 0.0

    def _calculate_live_simulation(self, data):
        """把手填区间转换为路径采样；海拔过滤后复用原评分核心。"""
        original_zones = data["zones"]
        original_band_cover = {
            "low": self._live_zone_band_cover(original_zones, 0, 2000),
            "mid": self._live_zone_band_cover(original_zones, 2000, 6000),
            "high": self._live_zone_band_cover(original_zones, 6000, 100000),
        }
        zones, elevation_filter = self._filter_live_zones_for_observer_elevation(
            original_zones, data.get("elevation_m", 0.0), 80.0
        )
        data["original_zones"] = original_zones
        data["zones"] = zones
        max_dist = max(z["end"] for z in zones)
        step = 5.0
        distances = []
        d = 0.0
        while d < max_dist:
            distances.append(d + min(step/2, (max_dist-d)/2))
            d += step
        if not distances or distances[-1] < max_dist: distances.append(max_dist)
        samples = []
        for dist in distances:
            matching = [z for z in zones if z["start"] <= dist < z["end"] or (abs(dist-max_dist)<1e-6 and z["end"]==max_dist)]
            if not matching:
                samples.append({"distance_km":dist,"cover":0.0,"layers":[],"layer_covers":[],"zone":None})
            else:
                # 同一距离段允许多行表示不同高度层；合并采样，避免只取第一行而丢失其他云层。
                layer_covers = [(lo, hi, float(z["cover"])) for z in matching for lo, hi in z["layers"]]
                layers = [(lo, hi) for lo, hi, _ in layer_covers]
                cover = sum(float(z["cover"]) for z in matching) / len(matching)
                samples.append({"distance_km":dist,"cover":cover,"layers":layers,
                                "layer_covers":layer_covers,"zone":matching[0],"zones":matching})
        sample_weights = [1.0 / (1.0 + sm["distance_km"] / 100.0) for sm in samples]
        def band_cover(band_lo, band_hi):
            vals=[]
            for sm, weight in zip(samples, sample_weights):
                matching_cover = [cover for lo, hi, cover in sm.get("layer_covers", [])
                                  if hi > band_lo and lo < band_hi]
                vals.append((sum(matching_cover)/len(matching_cover) if matching_cover else 0.0, weight))
            return sum(v*w for v,w in vals)/sum(w for _,w in vals) if vals else None
        low = band_cover(0, 2000)
        mid = band_cover(2000, 6000)
        high = band_cover(6000, 100000)
        # 距离加权云量；沿用现有路径分析“近处权重大、远处权重小”的衰减形式。
        weighted_total = sum(sm["cover"]*w for sm,w in zip(samples,sample_weights)) / sum(sample_weights) if sample_weights else 0
        # 采用起点附近最低云层作为几何参考；若首段不是从0km开始，明确由首个观测区间代表路径起始参考。
        first_candidates = [z for z in zones if z["start"] <= 0 < z["end"] and z["layers"]]
        first = first_candidates[0] if first_candidates else next((z for z in zones if z["start"] <= 0 < z["end"]), zones[0])
        first_layers = [(lo, hi) for z in first_candidates for lo, hi in z["layers"]]
        all_layers = [(lo,hi) for z in zones for lo,hi in z["layers"]]
        if not all_layers: raise ValueError("所有距离区间都标记为无云，没有可模拟的云层。")
        # 同一距离段可能分多行输入不同高度层；几何云底必须取起点处所有有效层的最低云底。
        local_base_m = min((lo for lo,hi in first_layers), default=min(lo for lo,hi in all_layers))
        # 高度层从 0m 起时，不能把云底物理上判为恰好 0m；用该层中点作几何近似并在报告中注明。
        geometry_base_m = local_base_m
        if geometry_base_m <= 0:
            first_layer = next(iter(first_layers), all_layers[0])
            geometry_base_m = (first_layer[0] + first_layer[1]) / 2
        max_top_m = max(hi for lo,hi in all_layers)
        effective_km = max(0.0, geometry_base_m/1000.0)
        reach_km = math.sqrt(8 * 6371.0088 * effective_km) if effective_km > 0 else 0
        # 仅将明确填写为 0% 的连续距离段视为晴空，不把未观测数据当作晴空。
        internal_gaps=[]
        for i,z in enumerate(zones):
            # 不是只有 0% 才算云洞：<=15% 且连续宽度>=15 km 才作为有效云洞候选，
            # 避免一个很窄的空档或小幅云量波动误触发“有云洞”。
            if z["cover"] <= 15 and (z["end"]-z["start"]) >= 15 and i > 0 and i < len(zones)-1:
                left_cloud=any(q["cover"] > 15 for q in zones[:i])
                right_cloud=any(q["cover"] > 15 for q in zones[i+1:])
                if left_cloud and right_cloud: internal_gaps.append((z["start"],z["end"]))
        if internal_gaps:
            gap_start,gap_end=internal_gaps[0]
            next_cloud=gap_end
            gap_status="effective_gap_candidate"
        else:
            gap_start=gap_end=next_cloud=None
            # Excel 区间是用户明确输入的连续路径；若多个区间连续且云量一直>15%，视为无有效云洞。
            # A contiguous cloudy horizontal sample is not a physical light-path verdict.
            # Strict spherical ray tracing is the sole illumination-path validator.
            gap_status = "unknown"
        inferred={"low":low,"mid":mid,"high":high,"total":weighted_total,"aod":data["aod"]}
        geometry={"rows":[{"distance_km":0,"effective_base_km":effective_km,"reach_km":reach_km}]}
        boundaries={"clear_gap_start_km":gap_start,"clear_gap_end_km":gap_end,"cloud_edge_distance_km":next_cloud,
                    "gap_status":gap_status,"gap_evidence_points":len(zones),"gap_evidence_span_km":max_dist,
                    "fire_cloud_range_km":max_dist}
        inferred=apply_path_score_pair(inferred,geometry,boundaries,samples=samples)
        barrier_analysis = self._analyze_solar_path_barriers(zones)
        # 太阳光路屏障是独立的关键约束：不让远处晴空段把连续高密遮挡带平均掉。
        inferred["pre_barrier_regular_score"] = inferred["regular_score"]
        inferred["pre_barrier_upper_score"] = inferred["upper_score"]
        inferred["solar_barrier_penalty"] = barrier_analysis["penalty"]
        inferred["solar_barrier_upper_penalty"] = barrier_analysis["upper_penalty"]
        inferred["regular_score"] = int(round(max(0, inferred["regular_score"]-barrier_analysis["penalty"])))
        inferred["upper_score"] = int(round(max(inferred["regular_score"], inferred["upper_score"]-barrier_analysis["upper_penalty"])))
        inferred["score"] = inferred["regular_score"]
        inferred = apply_low_cloud_screen_constraint(inferred, zones=zones, source="excel_live", max_relevant_distance_km=reach_km)
        if data.get("event_datetime") is not None:
            # Debug Excel 保存单次模式原始事件时刻与方位角，确保同一时间窗口/太阳方向。
            # 兼容旧版调试 Excel：若缺少方位角，则按该事件时刻重新计算，绝不把 None 传给绘图。
            event_dt = data["event_datetime"]
            event_azimuth = data.get("event_azimuth")
            if event_azimuth is None:
                _, event_azimuth = solar_position(event_dt, data["utc_offset"], data["lat"], data["lon"])
            sunset_info=(event_dt, event_azimuth)
        else:
            sunset_info=(find_sunrise(data["date"],data["utc_offset"],data["lat"],data["lon"]) if data["direction"]=="morning"
                         else find_sunset(data["date"],data["utc_offset"],data["lat"],data["lon"]))
        dynamic_curve = self._build_dynamic_light_curve(data, zones, sunset_info)
        peak = dynamic_curve.get("peak")
        inferred["dynamic_peak_brightness"] = peak["brightness"] if peak else None  # 原始经验指数
        inferred["dynamic_peak_relative_brightness"] = peak["relative_brightness"] if peak else None
        inferred["dynamic_peak_time"] = peak["datetime"].strftime("%H:%M") if peak else None
        return {"samples":samples,"max_distance":max_dist,"max_height_m":max_top_m,"inferred":inferred,"geometry":geometry,
                "boundaries":boundaries,"sun_event":sunset_info,"low":low,"mid":mid,"high":high,"total":weighted_total,
                "local_base_m":local_base_m,"reach_km":reach_km,"solar_barriers":barrier_analysis,
                "dynamic_light_curve":dynamic_curve,"elevation_filter":elevation_filter,
                "original_band_cover":original_band_cover}

    def _draw_live_scene(self, data, result, path):
        if Image is None: raise RuntimeError("生成 JPG 需要 Pillow：python -m pip install pillow")
        from PIL import ImageDraw
        import random
        W,H=1800,1000
        rng=random.Random(f"{data['date']}-{data['direction']}-{data['place']}")
        evening=data["direction"]=="evening"
        img=Image.new("RGB",(W,H),(40,60,95)); pix=img.load()
        for y in range(H):
            t=y/H
            if t<0.72:
                q=t/0.72; top=(34,55,91); mid=(130,150,177)
                col=tuple(int(top[i]*(1-q)+mid[i]*q) for i in range(3))
            else:
                q=(t-0.72)/0.28
                warm=(255,117,57) if evening else (255,166,105)
                if data["aod"] is not None:
                    warm,_ = adjust_color_for_aod(warm, data["aod"])
                col=tuple(int(mid[i]*(1-q)+warm[i]*q) for i in range(3))
            # 能见度较低时，模拟地平线附近的灰化/低对比度；不是物理辐射传输结果。
            vis=data.get("visibility_km")
            if vis is not None and vis < 20 and t > 0.55:
                haze=max(0.0,min(0.35,(20-vis)/20*0.35))*((t-0.55)/0.45)
                col=tuple(int(c*(1-haze)+150*haze) for c in col)
            for x in range(W): pix[x,y]=col
        draw=ImageDraw.Draw(img,"RGBA")
        # 视觉上将高度层投影到不同天空高度；云量百分比控制横向云块覆盖密度。
        max_h=max(1000,result["max_height_m"])
        max_dist=max(1,result["max_distance"])
        for zi,z in enumerate(data["zones"]):
            x0=int(70+(W-140)*z["start"]/max_dist); x1=int(70+(W-140)*z["end"]/max_dist)
            zone_w=max(1,x1-x0)
            for li,(lo,hi) in enumerate(z["layers"]):
                hmid=(lo+hi)/2
                ymid=int(710-(hmid/max_h)*530)
                thickness=max(20,int((hi-lo)/max_h*330))
                cover=z["cover"]
                is_low_intersecting_layer = (lo < 2000 and hi > 0)
                cloud_color=(156,170,187,190) if is_low_intersecting_layer else ((235,210,203,170) if hmid>=6000 else ((255,174,137,190) if hmid>=2000 else (156,170,187,190)))
                # 低云层本身保持灰蓝；所有中/高云先继承统一低云颜色系数，再叠加具体光路屏障。
                # 这样即使二维屏障几何没有命中，也不会出现评分大幅下降但视觉颜色完全不变。
                if hmid >= 2000 and not is_low_intersecting_layer:
                    attenuation = float(result.get("inferred", {}).get("low_cloud_color_factor", 1.0) or 0.0)
                    for barrier in result.get("solar_barriers", {}).get("barriers", []):
                        bd = barrier.get("distance", (float("inf"), float("inf")))
                        target_d = barrier.get("target_distance_km")
                        target_h = barrier.get("target_height_km")
                        if (target_d is not None and target_h is not None and
                                abs((z["start"] + z["end"]) / 2 - target_d) <= max(20.0, zone_w / max(1, W-140) * max_dist) and
                                (z["start"] + z["end"]) / 2 < bd[0] and
                                abs(hmid/1000.0 - target_h) <= max(1.5, (hi-lo)/2000.0)):
                            sev = float(barrier.get("severity", 0))
                            attenuation = min(attenuation, 0.12 if sev >= 24 else (0.30 if sev >= 12 else 0.55))
                    if attenuation < 1.0:
                        neutral=(116,119,126)
                        cloud_color=tuple(int(neutral[i]*(1-attenuation)+cloud_color[i]*attenuation) for i in range(3))+(cloud_color[3],)
                # 用确定性云团排列近似覆盖率；统一云量用于该距离段的全部高度层。
                count=max(0,int((zone_w/70)*(cover/100)))
                for _ in range(count):
                    cx=rng.randint(x0-25,max(x0-24,x1+25)); cy=ymid+rng.randint(-max(5,thickness//3),max(5,thickness//3))
                    cw=rng.randint(45,115); ch=rng.randint(14,max(15,min(52,thickness//2+20)))
                    alpha=int(85+cover*1.35)
                    col=(*cloud_color[:3],min(235,alpha))
                    for dx,dy,scale in [(-.34,.08,.75),(-.12,-.15,.95),(.13,-.22,1.0),(.36,.02,.8),(.04,.15,1.1)]:
                        draw.ellipse((cx+dx*cw-cw*.28*scale,cy+dy*ch-ch*.65*scale,cx+dx*cw+cw*.28*scale,cy+dy*ch+ch*.65*scale),fill=col)
            if zi>0:
                draw.line((x0,150,x0,760),fill=(255,255,255,100),width=2)
            draw.text((x0+5,765),f"{z['start']:g}–{z['end']:g} km  云量{z['cover']:g}%",font=self._jpg_font(18,True),fill=(255,255,255,235),stroke_width=1,stroke_fill=(25,35,50,180))
        # 地平线、太阳与前景轮廓
        draw.ellipse((W*0.77-32,735-32,W*0.77+32,735+32),fill=(255,206,129,245))
        draw.polygon([(0,810),(180,775),(350,815),(560,770),(760,820),(970,780),(1180,815),(1400,770),(1600,800),(1800,775),(1800,1000),(0,1000)],fill=(28,39,54,245))
        title=f"{data['place']}｜{data['date']}｜{data['direction_cn']} 实况视觉模拟"
        draw.text((55,30),title,font=self._jpg_font(32,True),fill=(255,255,255,255),stroke_width=1,stroke_fill=(20,30,45,200))
        ev=result["sun_event"]
        if ev and ev[0]:
            az_text = f"{ev[1]:.1f}°" if len(ev) > 1 and isinstance(ev[1], (int, float)) else "未知"
            draw.text((55,80),f"太阳时刻约 {ev[0].strftime('%H:%M')}｜方位角 {az_text}（当地时）",font=self._jpg_font(20),fill=(255,255,255,235))
        inf=result["inferred"]
        aod="缺测" if data["aod"] is None else f"{data['aod']:.2f}"
        vis_text="缺测" if data.get("visibility_km") is None else f"{data['visibility_km']:.1f}km"
        screen = inf.get("low_cloud_screen")
        screen_text = (f"低云屏障 {screen['start_km']:.0f}-{screen['end_km']:.0f}km" if screen else "低云屏障未命中")
        color_factor = float(inf.get("low_cloud_color_factor", 1.0) or 0.0)
        summary=f"发生概率估计 {inf['regular_score']}%   有利情景上限 {inf['upper_score']}%   {screen_text}   暖色系数 {color_factor:.2f}   AOD {aod}   能见度 {vis_text}"
        draw.rounded_rectangle((45,875,1755,950),radius=16,fill=(12,22,38,215),outline=(255,255,255,110),width=2)
        draw.text((70,895),summary,font=self._jpg_font(24,True),fill=(255,255,255,255))
        img.save(path,"JPEG",quality=94,subsampling=0,optimize=True)

    def _draw_live_profile(self, data, result, path):
        if Image is None: raise RuntimeError("生成 JPG 需要 Pillow：python -m pip install pillow")
        from PIL import ImageDraw
        W,H=1800,1050; img=Image.new("RGB",(W,H),(250,252,255)); d=ImageDraw.Draw(img)
        d.text((55,25),f"{data['place']}｜{data['date']}｜{data['direction_cn']} 实况云层剖面",font=self._jpg_font(32,True),fill=(23,43,77))
        d.text((58,72),"横轴：沿日出/日落方向的距离（km）；纵轴：离地高度（km）；同一距离段的云量统一作用于所有高度层",font=self._jpg_font(19),fill=(71,85,105))
        left,right,top,bottom=115,1730,140,900; maxd=max(1,result['max_distance']); maxh=max(10,math.ceil(result['max_height_m']/1000+1))
        X=lambda x:left+(right-left)*x/maxd; Y=lambda y:bottom-(bottom-top)*y/maxh
        for h in range(0,maxh+1,2):
            y=Y(h); d.line((left,y,right,y),fill=(221,229,239),width=2); d.text((left-18,y-10),str(h),font=self._jpg_font(17),fill=(71,85,105),anchor="rm")
        for z in data['zones']:
            x0,x1=X(z['start']),X(z['end']); cover=z['cover']
            for lo,hi in z['layers']:
                mid=(lo+hi)/2
                base=(70,150,220) if mid<2000 else ((239,159,45) if mid<6000 else (150,125,220))
                strength=cover/100
                color=tuple(int(248*(1-strength)+c*strength) for c in base)
                y0,y1=Y(lo/1000),Y(hi/1000)
                d.rectangle((x0,min(y0,y1),x1,max(y0,y1)),fill=color,outline=base,width=2)
                d.text(((x0+x1)/2,(y0+y1)/2),f"{cover:g}%",font=self._jpg_font(16,True),fill=(25,35,50),anchor="mm")
        d.rectangle((left,top,right,bottom),outline=(71,85,105),width=2)
        step=25 if maxd<=250 else (50 if maxd<=500 else 100)
        ticks=list(range(0,int(maxd)+1,step))
        if not ticks or ticks[-1]<maxd: ticks.append(int(maxd))
        for x in ticks:
            xx=X(x); d.line((xx,top,xx,bottom),fill=(232,237,244),width=1); d.text((xx,bottom+12),str(x),font=self._jpg_font(15),fill=(71,85,105),anchor="mt")
        d.text((W/2,965),"距离（km）",font=self._jpg_font(20),fill=(51,65,85),anchor="mt")
        d.text((18,110),"高度（km）",font=self._jpg_font(17),fill=(51,65,85))
        d.text((60,1010),f"发生概率估计 {result['inferred']['regular_score']}%｜有利情景上限 {result['inferred']['upper_score']}%｜AOD {'缺测' if data['aod'] is None else format(data['aod'],'.2f')}",font=self._jpg_font(20,True),fill=(23,43,77))
        img.save(path,"JPEG",quality=95,subsampling=0,optimize=True)

    def _live_simulation_report(self, data, result, source_path):
        inf=result['inferred']; ev=result['sun_event']
        az_text = f"{ev[1]:.2f}°" if ev and ev[1] is not None else "未知"
        aod_text = "缺测" if data["aod"] is None else f"{data['aod']:.3f}"
        low_text = "未知" if result["low"] is None else f"{result['low']:.1f}%"
        mid_text = "未知" if result["mid"] is None else f"{result['mid']:.1f}%"
        high_text = "未知" if result["high"] is None else f"{result['high']:.1f}%"
        visibility = data.get("visibility_km")
        visibility_text = "缺测" if visibility is None else f"{visibility:.1f} km"
        lines=["火烧云实况模拟分析报告",f"Excel：{source_path}",f"地点：{data['place']}",f"日期：{data['date']}",f"类型：{data['direction_cn']}",f"坐标：{data['lat']:.5f}, {data['lon']:.5f}",f"观测点海拔：{data.get('elevation_m', 0.0):.0f} m（云层高度范围按海拔绝对高度 ASL 解释）",f"当地时区：UTC{data['utc_offset']:+g}",
               f"太阳时刻：{ev[0].strftime('%H:%M:%S') if ev and ev[0] else '无法计算'}",f"太阳方位角：{az_text}",f"AOD：{aod_text}",f"海拔过滤：{result.get('elevation_filter', {}).get('note', '未提供过滤诊断')}",
               f"海拔判定细节：原始本地云底 {result.get('elevation_filter', {}).get('local_base_m', '未估算')} m；新云底 {result.get('elevation_filter', {}).get('candidate_cloud_base_m', '未重估')} m；新极限云距 {result.get('elevation_filter', {}).get('candidate_reach_km', '未重估')} km；明确云洞证据 {result.get('elevation_filter', {}).get('gap_evidence', '无/未触发')}",
               f"发生概率估计：{inf['regular_score']}%（光路屏障前 {inf.get('pre_barrier_regular_score', inf['regular_score'])}%，屏障扣分 {inf.get('solar_barrier_penalty',0):.1f} 个百分点）",f"有利情景上限：{inf['upper_score']}%（光路屏障前 {inf.get('pre_barrier_upper_score', inf['upper_score'])}%，屏障扣分 {inf.get('solar_barrier_upper_penalty',0):.1f} 个百分点）",f"太阳光路屏障判断：{result.get('solar_barriers',{}).get('severity','未知')}",f"本地低云可见性约束：{('未命中' if not inf.get('low_cloud_screen') else inf.get('low_cloud_screen'))}",f"低云颜色约束：{inf.get('low_cloud_color_note', '无')}",f"估算低层云量：{low_text}",f"估算中层云量：{mid_text}",f"估算高层云量：{high_text}",
               f"过滤前高度带云量（低/中/高）：{result.get('original_band_cover', {}).get('low', 0):.1f}% / {result.get('original_band_cover', {}).get('mid', 0):.1f}% / {result.get('original_band_cover', {}).get('high', 0):.1f}%；过滤后：{low_text} / {mid_text} / {high_text}",
               f"距离加权云量：{result['total']:.1f}%",f"参考起点云层下界：{result['local_base_m']:.0f} m",f"几何代表云底：{result['geometry']['rows'][0]['effective_base_km']*1000:.0f} m（若高度层从0m起，则用该层中点近似）",f"理论照明距离（简化几何）：{result['reach_km']:.1f} km",f"能见度：{visibility_text}", "", "太阳光路屏障明细："]
        barrier_info = result.get("solar_barriers", {})
        lines.append(barrier_info.get("note", "未提供光路屏障说明"))
        if barrier_info.get("barriers"):
            for b in barrier_info["barriers"]:
                layers = ", ".join(f"{lo:g}~{hi:g}m" for lo,hi in b["layers"])
                lines.append(f"{b['distance'][0]:g}~{b['distance'][1]:g} km｜云量 {b['cover']:g}%｜命中高度带 {layers}｜目标云高 {b['target_height_km']:.2f} km｜太阳高度角情景 {b['sun_altitude_deg']:.1f}°｜光线估算高度 {b['ray_height_km']:.2f} km｜屏障强度 {b['severity']:.1f}")
        else:
            lines.append("旧版静态高云屏障扣分已停用；未对高云高度带相交自动施加固定扣分。动态曲线仍是几何近似，不等于确认无遮挡。")
        lines += ["", "云层区间："]
        for z in data['zones']:
            heights="，".join(f"{lo:g}~{hi:g}m" for lo,hi in z['layers'])
            lines.append(f"{z['start']:g}~{z['end']:g} km｜云量 {z['cover']:g}%｜高度 {heights}")
        dynamic = result.get("dynamic_light_curve", {})
        peak = dynamic.get("peak")
        lines += ["", "动态受光曲线：", dynamic.get("note", "未生成动态曲线。")]
        if peak:
            lines.append(f"相对亮度峰值：{peak['relative_brightness']:.1f}/100；原始亮度指数峰值：{peak['brightness']:.1f}；时间 {peak['datetime'].strftime('%H:%M:%S')}；太阳高度角 {peak['solar_altitude_deg']:.2f}°")
        lines += ["", "评分说明：基础分沿用 apply_path_score_pair；旧版静态高云屏障扣分已停用，避免仅凭同高度云层相交就固定扣分。低云约束仍由独立规则处理；动态曲线逐分钟评估太阳高度、云层距离/高度及异层光路相交。", "高度分层：云层区间的高度均按海拔绝对高度 ASL（相对平均海平面）解释；低层<2km，中层2–6km，高层≥6km。观测点海拔单独记录，不将高度范围自动解释为离地高度。区间内云量百分比原样作用于该区间所有高度层，不把多层云量相加。", "重要限制：动态曲线是二维区间和球形地球几何下的原始受光指数估算；图中相对亮度将本次时间窗口的峰值归一化为100；云量百分比不等于不透明度，未建模真实三维云体、云光学厚度、云粒子散射及精确云层形态。曲线颜色为示意色，不是实际 RGB 预报；未填写的距离区间视为未提供观测，而非已确认晴空。评分是经验指数，不是经过校准的真实概率。"]
        return "\n".join(lines)

    # ---------------- 案例保存、加载与现场验证 ----------------
    def _case_model_code(self):
        label = self.vars.get("weather_model").get() if self.vars.get("weather_model") else "ECMWF IFS 0.25°"
        return {"ecmwf_ifs025": "EC", "ncep_gfs_global": "GFS", "icon_global": "ICON",
                "jma_msm": "JMA_MSM", "ecmwf_aifs025_single": "AIFS", "cma_grapes_global": "CMA_GRAPES"}.get(
                    _weather_model_id_from_label(label), "EC")

    def _case_folder_for_current(self):
        """案例目录按日期、当前填写的地名和天气模式唯一标识。"""
        date_text = self.vars.get("date").get().strip() if self.vars.get("date") else date.today().isoformat()
        try:
            d = date.fromisoformat(date_text)
            date_label = d.strftime("%Y年%m月%d日")
        except ValueError:
            date_label = date.today().strftime("%Y年%m月%d日")

        place_text = self.vars.get("place").get().strip() if self.vars.get("place") else "未命名地点"
        place_text = place_text or "未命名地点"
        # 过滤 Windows 文件夹名中的非法字符，同时避免名称末尾为空格或句点。
        place_label = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", place_text)
        place_label = re.sub(r"\s+", " ", place_label).strip(" .") or "未命名地点"
        # 形式示例：2026年10月25日_合肥_EC；同日、同地、同模型重复保存会覆盖预测文件。
        return os.path.join(self.case_root, f"{date_label}_{place_label}_{self._case_model_code()}")

    @staticmethod
    def _restore_case_datetime_fields(value, parent_key=None):
        """恢复案例 JSON 中的时间对象；仅转换明确的时间字段，不触碰查询日期字符串。"""
        datetime_keys = {"datetime", "event_dt", "event_datetime", "dt", "valid_time", "time_dt"}
        date_keys = {"date"}
        if isinstance(value, dict):
            return {k: FireCloudApp._restore_case_datetime_fields(v, k) for k, v in value.items()}
        if isinstance(value, list):
            return [FireCloudApp._restore_case_datetime_fields(v, parent_key) for v in value]
        if isinstance(value, str) and parent_key in datetime_keys | date_keys:
            text_value = value.strip()
            try:
                if parent_key in date_keys and len(text_value) == 10:
                    return date.fromisoformat(text_value)
                normalized = text_value.replace("Z", "+00:00")
                return datetime.fromisoformat(normalized)
            except (ValueError, TypeError):
                return value
        return value

    @staticmethod
    def _json_safe(value):
        """递归把结果转为 JSON 可保存的普通 Python 数据。"""
        if isinstance(value, dict):
            return {str(k): FireCloudApp._json_safe(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [FireCloudApp._json_safe(v) for v in value]
        if isinstance(value, (str, int, float, bool)) or value is None:
            if isinstance(value, float) and not math.isfinite(value):
                return None
            return value
        if hasattr(value, "isoformat"):
            return value.isoformat()
        return str(value)

    @staticmethod
    def _svg_write(path, width, height, body):
        svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">'
               '<rect width="100%" height="100%" fill="#fbfcfe"/>' + body + '</svg>')
        with open(path, "w", encoding="utf-8") as f:
            f.write(svg)

    def _save_profile_svg(self, result, direction_key, path):
        """将当前案例的云层剖面数据导出为独立 SVG 图像，不依赖第三方绘图库。"""
        profiles = result.get("profiles", [])
        samples = result.get("samples", [])
        pmap = {p.get("distance_km"): p for p in profiles}
        series = []
        for sm in sorted(samples, key=lambda x: x.get("distance_km", 0)):
            p = pmap.get(sm.get("distance_km"), {})
            levels = p.get("levels") or []
            if not levels:
                for key, h in (("cloud_cover_low", 1.0), ("cloud_cover_mid", 4.5), ("cloud_cover_high", 8.5)):
                    v = sm.get(key)
                    if isinstance(v, (int, float)):
                        levels.append({"height_agl_km": h, "cloud_cover": v, "cloudy_candidate": v >= 25})
            series.append((sm.get("distance_km", 0), levels, p.get("estimated_base_km")))
        if not any(levels for _, levels, _ in series):
            self._svg_write(path, 1200, 680, '<text x="40" y="70" font-size="24" fill="#334155">本次没有可绘制的高度剖面数据</text>')
            return
        W, H = 1200, 680
        left, right, top, bottom = 90, 1160, 70, 590
        max_d = max([float(d or 0) for d, _, _ in series] + [1.0])
        max_h = max([float(l.get("height_agl_km", 0) or 0) for _, ls, _ in series for l in ls] + [12.0])
        max_h = max(12.0, min(20.0, max_h + 1.0))
        def X(d): return left + (right-left) * float(d or 0) / max_d
        def Y(h): return bottom - (bottom-top) * float(h or 0) / max_h
        body = [f'<text x="{left}" y="35" font-size="23" font-weight="bold" fill="#172b4d">{xml_escape("朝霞" if direction_key=="morning" else "晚霞")}路径云层高度剖面</text>']
        for h in range(0, int(max_h)+1, 2):
            y=Y(h); body.append(f'<line x1="{left}" y1="{y:.1f}" x2="{right}" y2="{y:.1f}" stroke="#dbe3ec"/>')
            body.append(f'<text x="{left-12}" y="{y+5:.1f}" text-anchor="end" font-size="14" fill="#475569">{h} km</text>')
        ticks = sorted(set([0, int(max_d/4), int(max_d/2), int(max_d*3/4), int(max_d)]))
        for d in ticks:
            x=X(d); body.append(f'<line x1="{x:.1f}" y1="{top}" x2="{x:.1f}" y2="{bottom}" stroke="#e2e8f0"/>')
            body.append(f'<text x="{x:.1f}" y="{bottom+27}" text-anchor="middle" font-size="14" fill="#475569">{d} km</text>')
        for d, levels, base in series:
            x=X(d); band=max(7, min(23, (right-left)/max(1,len(series))*0.68))
            for lv in levels:
                h=float(lv.get("height_agl_km", 0) or 0); cover=lv.get("cloud_cover")
                if cover is None: continue
                if h < 2: color="#509dde"
                elif h < 6: color="#f4a636"
                else: color="#a678da"
                opacity=max(.18,min(.9,float(cover)/100.0))
                y=Y(h)
                body.append(f'<rect x="{x-band/2:.1f}" y="{y-7:.1f}" width="{band:.1f}" height="14" rx="3" fill="{color}" fill-opacity="{opacity:.2f}" stroke="{color}" stroke-opacity=".75"/>')
            if isinstance(base,(int,float)):
                y=Y(base); body.append(f'<path d="M{x-5:.1f},{y-5:.1f} L{x+5:.1f},{y+5:.1f} M{x+5:.1f},{y-5:.1f} L{x-5:.1f},{y+5:.1f}" stroke="#d83c3c" stroke-width="2"/>')
        body.append(f'<text x="{(left+right)/2}" y="650" text-anchor="middle" font-size="16" fill="#334155">沿太阳方位距离（离散采样）</text>')
        body.append('<rect x="780" y="18" width="14" height="14" fill="#509dde"/><text x="800" y="30" font-size="13" fill="#334155">低云</text><rect x="860" y="18" width="14" height="14" fill="#f4a636"/><text x="880" y="30" font-size="13" fill="#334155">中云</text><rect x="940" y="18" width="14" height="14" fill="#a678da"/><text x="960" y="30" font-size="13" fill="#334155">高云</text><path d="M1040 18 l10 10 m0 -10 l-10 10" stroke="#d83c3c" stroke-width="2"/><text x="1058" y="30" font-size="13" fill="#334155">推算云底</text>')
        self._svg_write(path, W, H, ''.join(body))

    @staticmethod
    def _format_cloud_hole_display(boundary):
        stage = boundary.get("cloud_hole_search_stage")
        observed = boundary.get('observed_clear_gaps') or []
        if observed:
            spans = '；'.join(f"{g['start_km']:.0f}–{g['end_km']:.0f} km" for g in observed)
            return f"晴空间隔：{spans}（球面光路：{stage or '未判定'}）"
        if stage == "spherical_raytrace_clear":
            return "球面光路透光：追踪发现无遮挡时段"
        if stage in ("spherical_raytrace_no_clear_path", "spherical_raytrace_error"):
            return "球面光路未证实透光"
        if stage == "fallback_quick_screen":
            return "可能有云洞：扩展距离快筛发现候选区间"
        start, end = boundary.get("clear_gap_start_km"), boundary.get("clear_gap_end_km")
        return (f"晴空间隔：{start}–{end} km" if start is not None and end is not None
                else "晴空间隔：未识别到可判读区间（不代表一定不存在）")

    def _save_scene_svg(self, result, direction_key, path):
        inferred = result.get("inferred", {})
        sm = next((x for x in result.get("samples", []) if x.get("distance_km") == 0), {})
        boundary = result.get("boundaries", {})
        aod = result.get("aod")
        def pct(v): return "未知" if v is None else f"{v:.0f}%"
        lines = [
            ("朝霞现场视觉预估" if direction_key == "morning" else "晚霞现场视觉预估", 30, "#172b4d", True),
            (f"发生概率估计：{inferred.get('regular_score', '—')}%    有利情景上限：{inferred.get('upper_score', '—')}%", 21, "#1d4ed8", True),
            (f"本地云量：总云 {pct(sm.get('cloud_cover'))}｜低云 {pct(sm.get('cloud_cover_low'))}｜中云 {pct(sm.get('cloud_cover_mid'))}｜高云 {pct(sm.get('cloud_cover_high'))}", 18, "#334155", False),
            (f"火烧云范围：{boundary.get('fire_cloud_range_km', '未知')} km；云边距：{boundary.get('cloud_edge_distance_km', '未知')} km", 18, "#334155", False),
            (self._format_cloud_hole_display(boundary), 17, "#334155", False),
            (f"AOD：{'缺测' if aod is None else f'{aod:.3f}'}；彩虹机会指数：{result.get('rainbow', {}).get('score', '暂不可估')}", 17, "#334155", False),
            ("说明：这是基于天气模式数据的经验性视觉预估，不是现场实拍，也不是发生概率。", 15, "#64748b", False),
        ]
        body=[]; y=65
        for txt, size, color, bold in lines:
            body.append(f'<text x="45" y="{y}" font-size="{size}" fill="{color}"'+(' font-weight="bold"' if bold else '')+f'>{xml_escape(txt)}</text>')
            y += 70 if size >= 25 else 58
        self._svg_write(path, 1200, 560, ''.join(body))

    @staticmethod
    def _jpg_font(size, bold=False):
        """加载 Windows 常见中文字体；若不存在则退回 Pillow 默认字体。"""
        if ImageFont is None:
            return None
        candidates = ([r"C:\Windows\Fonts\msyhbd.ttc", r"C:\Windows\Fonts\simhei.ttf"] if bold else
                      [r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\simsun.ttc"])
        # Linux/macOS 常见中文字体回退，方便在非 Windows 环境预览输出图。
        candidates += (["/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
                        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
                        "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc"] if bold else
                       ["/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
                        "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc"])
        for name in candidates:
            try:
                return ImageFont.truetype(name, size=size)
            except Exception:
                pass
        try:
            return ImageFont.truetype("DejaVuSans.ttf", size=size)
        except Exception:
            return ImageFont.load_default()

    @staticmethod
    def _num_pct(value):
        return None if not isinstance(value, (int, float)) else max(0, min(100, float(value)))

    def _save_scene_jpg(self, result, direction_key, path, place=""):
        """输出可直接查看的示意天空图：按预报低/中/高云量绘制云层与暖色受光倾向。"""
        if Image is None:
            raise RuntimeError("生成 JPG 图片需要 Pillow，请在运行脚本的 Python 环境执行：python -m pip install pillow")
        W, H = 1600, 900
        img = Image.new("RGB", (W, H), (35, 58, 94))
        pix = img.load()
        # 天空渐变：上方蓝灰，靠近地平线逐渐转为日出/日落暖色。
        for y in range(H):
            t = y / H
            if t < 0.69:
                q = t / 0.69
                top = (32, 53, 86); mid = (102, 128, 164)
                c = tuple(int(top[i] * (1-q) + mid[i] * q) for i in range(3))
            else:
                q = (t - 0.69) / 0.31
                base = (102, 128, 164); warm = (246, 143, 93)
                c = tuple(int(base[i] * (1-q) + warm[i] * q) for i in range(3))
            for x in range(W):
                pix[x, y] = c
        draw = ImageDraw.Draw(img, "RGBA")
        f_title = self._jpg_font(36, True); f_sub = self._jpg_font(23); f_layer = self._jpg_font(25, True); f_small = self._jpg_font(19)
        title = "朝霞天空现场视觉模拟" if direction_key == "morning" else "晚霞天空现场视觉模拟"
        place = (place or "未命名地点").strip()
        draw.text((48, 28), title, font=f_title, fill=(255,255,255,245), stroke_width=1, stroke_fill=(20,35,55,180))
        draw.text((50, 80), f"{place}  |  基于天气模式云量的示意图，不是实拍或精确云体预测", font=f_sub, fill=(255,255,255,235))
        samples = result.get("samples", [])
        sm = next((x for x in samples if x.get("distance_km") == 0), samples[0] if samples else {})
        layers = [
            ("高云", sm.get("cloud_cover_high"), 180, 0.18, (244, 188, 180)),
            ("中云", sm.get("cloud_cover_mid"), 350, 0.36, (250, 164, 128)),
            ("低云", sm.get("cloud_cover_low"), 535, 0.56, (119, 132, 154)),
        ]
        # 稳定伪随机排布：相同案例每次生成的示意图保持一致。
        seed = sum(ord(ch) for ch in (place + direction_key))
        import random
        rng = random.Random(seed)
        for layer_idx, (label, amount, ybase, spread, tint) in enumerate(layers):
            cover = self._num_pct(amount)
            cover = 0.0 if cover is None else cover
            # 云量越高，云团越密、横向覆盖越大；云的形状仅为示意。
            count = int(cover / 100 * 25)
            cloud_col = tint
            if layer_idx == 2:
                cloud_col = (112, 125, 147) if direction_key == "morning" else (122, 118, 139)
            elif layer_idx == 1:
                cloud_col = (249, 153, 122) if direction_key == "morning" else (255, 142, 111)
            else:
                cloud_col = (255, 203, 186) if direction_key == "morning" else (255, 188, 171)
            if layer_idx < 2:
                # colorbar 与场景图共用低云约束结果：高/中云暖色受光潜力同步衰减。
                factor = float(result.get("inferred", {}).get("low_cloud_color_factor", 1.0) or 0.0)
                neutral = (116, 119, 126)
                cloud_col = tuple(int(neutral[k] * (1-factor) + cloud_col[k] * factor) for k in range(3))
            for i in range(count):
                x = rng.randint(-80, W-30)
                yy = int(ybase + rng.uniform(-55, 55))
                ww = rng.randint(95, 235) * (0.7 + cover / 200)
                hh = rng.randint(22, 55) * (0.8 + cover / 250)
                alpha = int(95 + 115 * cover / 100)
                # 云团由多个椭圆组成，避免规则矩形块。
                for dx, dy, scale in [(-.35,.1,.72),(-.12,-.18,.9),(.15,-.23,1.0),(.38,.02,.78),(.08,.13,1.15)]:
                    bx = x + dx*ww; by = yy + dy*hh
                    draw.ellipse((bx-ww*.25*scale, by-hh*.65*scale, bx+ww*.25*scale, by+hh*.65*scale),
                                 fill=(*cloud_col, alpha))
            draw.rounded_rectangle((42, ybase-68, 330, ybase-18), radius=14, fill=(17, 30, 50, 145), outline=(255,255,255,90), width=1)
            text_amount = "缺测" if amount is None else f"{float(amount):.0f}%"
            draw.text((58, ybase-62), f"{label}  {text_amount}", font=f_layer, fill=(255,255,255,250))
        # 地平线和远山轮廓
        draw.polygon([(0, 765),(130,735),(245,760),(390,710),(520,748),(680,720),(850,760),(1030,720),(1200,755),(1390,710),(1600,745),(1600,900),(0,900)], fill=(36,47,62,210))
        draw.line((0,765,W,765), fill=(255,225,197,190), width=3)
        inf = result.get("inferred", {})
        score = inf.get("regular_score", "—"); upper = inf.get("upper_score", "—")
        aod = result.get("aod")
        summary = f"发生概率估计 {score}%   有利情景上限 {upper}%   AOD {'缺测' if aod is None else format(aod,'.3f')}"
        draw.rounded_rectangle((40, 812, 1110, 866), radius=14, fill=(15,25,42,180))
        draw.text((58, 822), summary, font=f_sub, fill=(255,255,255,245))
        img.save(path, "JPEG", quality=94, subsampling=0, optimize=True)

    def _save_profile_jpg(self, result, direction_key, path, place=""):
        """输出细化距离—高度云层剖面 JPG，使用已有逐点气压层数据。"""
        if Image is None:
            raise RuntimeError("生成 JPG 图片需要 Pillow，请在运行脚本的 Python 环境执行：python -m pip install pillow")
        profiles = result.get("profiles", [])
        samples = result.get("samples", [])
        pmap = {p.get("distance_km"): p for p in profiles}
        series = []
        for sm in sorted(samples, key=lambda x: x.get("distance_km", 0)):
            p = pmap.get(sm.get("distance_km"), {})
            levels = list(p.get("levels") or [])
            if not levels:
                for key, h in (("cloud_cover_low", 1.0), ("cloud_cover_mid", 4.5), ("cloud_cover_high", 8.5)):
                    v = sm.get(key)
                    if isinstance(v, (int, float)):
                        levels.append({"height_agl_km": h, "cloud_cover": v, "relative_humidity": None})
            series.append((float(sm.get("distance_km") or 0), levels, p.get("estimated_base_km")))
        if not any(levels for _, levels, _ in series):
            # 即便无剖面，仍生成一张清楚标注缺数据的 JPG，方便案例目录结构一致。
            img = Image.new("RGB", (1600, 900), "white")
            d = ImageDraw.Draw(img); d.text((60,60), "没有可绘制的云层高度剖面数据", font=self._jpg_font(34, True), fill=(60,70,85))
            img.save(path, "JPEG", quality=92); return
        W,H = 1800, 1050
        img = Image.new("RGB", (W,H), (250,252,255)); d = ImageDraw.Draw(img)
        f_title=self._jpg_font(34,True); f_axis=self._jpg_font(20); f_small=self._jpg_font(16); f_legend=self._jpg_font(19)
        title = "朝霞路径云层精细剖面" if direction_key == "morning" else "晚霞路径云层精细剖面"
        d.text((65,25), title, font=f_title, fill=(23,43,77))
        d.text((67,72), f"{place or '未命名地点'}｜横轴：沿太阳方位距离（km）｜纵轴：离地高度（km）", font=f_axis, fill=(71,85,105))
        left,right,top,bottom=110,1735,135,900
        max_dist=max([x[0] for x in series]+[1.0]); max_h=max(12.0,min(20.0,max([float(lv.get('height_agl_km') or 0) for _,ls,_ in series for lv in ls]+[12.0])+1))
        def X(v): return left+(right-left)*v/max_dist
        def Y(v): return bottom-(bottom-top)*max(0,min(max_h,v))/max_h
        for h in range(0,int(max_h)+1,2):
            y=Y(h); d.line((left,y,right,y), fill=(220,228,238), width=2); d.text((left-18,y-12),f"{h}",font=f_axis,fill=(71,85,105),anchor="rm")
        step=25 if max_dist<=250 else (50 if max_dist<=500 else 100)
        ticks=list(range(0,int(max_dist)+1,step))
        if not ticks or ticks[-1] < max_dist: ticks.append(int(max_dist))
        for dist in ticks:
            x=X(dist); d.line((x,top,x,bottom),fill=(232,237,244),width=1); d.text((x,bottom+18),str(dist),font=f_small,fill=(71,85,105),anchor="mt")
        n=len(series)
        for i,(dist,levels,base) in enumerate(series):
            if n>1:
                prev=series[i-1][0] if i else max(0,dist-(series[i+1][0]-dist)/2)
                nxt=series[i+1][0] if i<n-1 else dist+(dist-series[i-1][0])/2
                x0=X((prev+dist)/2) if i else X(max(0,dist-(series[1][0]-dist)/2))
                x1=X((dist+nxt)/2) if i<n-1 else X(min(max_dist,dist+(dist-series[i-1][0])/2))
            else: x0,x1=left,right
            x0=max(left,x0); x1=min(right,max(x0+2,x1))
            for lv in levels:
                h=lv.get("height_agl_km"); cc=lv.get("cloud_cover"); rh=lv.get("relative_humidity")
                if not isinstance(h,(int,float)): continue
                if isinstance(cc,(int,float)) and cc<15 and not (isinstance(rh,(int,float)) and rh>=80): continue
                if h<2: color=(66,153,225)
                elif h<6: color=(245,158,11)
                else: color=(167,139,250)
                strength=max(0.18,min(0.95,(float(cc)/100 if isinstance(cc,(int,float)) else 0.25)))
                # 将云量强度编码为颜色明度，并保留不同高度带的辨识色。
                pale=tuple(int(245*(1-strength)+c*strength) for c in color)
                hh=float(h); y0=Y(max(0,hh-0.28)); y1=Y(min(max_h,hh+0.28))
                d.rectangle((x0,min(y0,y1),x1,max(y0,y1)), fill=pale, outline=color, width=1)
            if isinstance(base,(int,float)) and 0<=base<=max_h:
                x=X(dist); y=Y(base); d.line((x-6,y-6,x+6,y+6),fill=(210,45,45),width=3); d.line((x+6,y-6,x-6,y+6),fill=(210,45,45),width=3)
        d.rectangle((left,top,right,bottom), outline=(71,85,105), width=2)
        d.text((W/2,980),"沿太阳方位的离散采样距离（km）",font=f_axis,fill=(51,65,85),anchor="mt")
        d.text((18,105),"高度（km）",font=f_small,fill=(51,65,85))
        # 图例
        legends=[((66,153,225),"低云/低层"),((245,158,11),"中云/中层"),((167,139,250),"高云/高层"),((210,45,45),"推算云底")]
        lx=120
        for color,label in legends:
            d.rectangle((lx,930,lx+28,950),fill=color,outline=color); d.text((lx+37,928),label,font=f_legend,fill=(51,65,85)); lx+=260
        d.text((W-65,1020),"云层高度与覆盖来自数值模式/启发式推算，不是实测云体",font=f_small,fill=(100,116,139),anchor="rs")
        img.save(path,"JPEG",quality=95,subsampling=0,optimize=True)

    def _build_summary_report(self):
        """生成用户需要的简要、直白分析记录；按分析项目快速回顾结论。"""
        lines = [f"火烧云预测简要记录｜{self.vars['place'].get()}｜{self.vars['date'].get()}",
                 f"天气模式：{self.vars['weather_model'].get()}｜模式数据时间：{self.last_fetch_time or '未记录'}", ""]
        for key, name in (("morning", "朝霞"), ("evening", "晚霞")):
            r = getattr(self, "direction_results", {}).get(key, {})
            if not r: continue
            inf=r.get("inferred",{}); b=r.get("boundaries",{}); samples=r.get("samples",[])
            sm=next((x for x in samples if x.get("distance_km")==0),samples[0] if samples else {})
            geo=r.get("geometry",{}).get("rows",[])
            g0=next((x for x in geo if x.get("distance_km")==0),{})
            def pct(v): return "未知/缺测" if not isinstance(v,(int,float)) else f"{v:.0f}%"
            def km(v): return "未知/未识别" if not isinstance(v,(int,float)) else f"约 {v:.0f} km"
            score=inf.get("regular_score"); upper=inf.get("upper_score")
            reasons=inf.get("reasons",[])
            low_reason=next((x for x in reasons if "低云" in x and ("遮挡" in x or "风险" in x)), "低云遮挡：模型证据不足，需现场确认。")
            vis_values=[x.get("visibility_m") for x in samples if isinstance(x.get("visibility_m"),(int,float))]
            mean_vis=(sum(vis_values)/len(vis_values)/1000) if vis_values else None
            aod=r.get("aod")
            lines.append(f"【{name}】")
            lines.append(f"总体判断：发生概率估计 {score if score is not None else '未知'}%；有利情景上限 {upper if upper is not None else '未知'}%。该数值为经验估计，尚未经历史样本校准，不等同于严格统计概率。")
            lines.append(f"云量结构：低云 {pct(sm.get('cloud_cover_low'))}；中云 {pct(sm.get('cloud_cover_mid'))}；高云 {pct(sm.get('cloud_cover_high'))}；总云量 {pct(sm.get('cloud_cover'))}。")
            lines.append(f"低云遮挡：{low_reason}")
            lines.append(f"云层延伸/云边界：本地连续中高云范围 {km(b.get('fire_cloud_range_km'))}；太阳方向推算云边距 {km(b.get('cloud_edge_distance_km'))}。")
            stage=b.get("cloud_hole_search_stage")
            if stage == "spherical_raytrace_clear":
                gap="球面光路透光（追踪发现无遮挡时段）"
            elif stage in ("spherical_raytrace_no_clear_path", "spherical_raytrace_error"):
                gap="球面光路未证实透光"
            elif stage == "fallback_quick_screen":
                gap="可能有云洞（扩展距离快筛候选）"
            else:
                gap_start=b.get('clear_gap_start_km'); gap_end=b.get('clear_gap_end_km')
                gap=(f"晴空间隔约 {gap_start}–{gap_end} km" if gap_start is not None and gap_end is not None else "未识别到可判读的晴空间隔（不代表一定没有）")
            lines.append(f"云隙/挡光：{gap}；远端云层能否被实际照亮，还受云体厚度、云顶高度和三维云缘影响。")
            lines.append(f"云底与理论照明：本地推算云底绝对海拔 {km(g0.get('cloud_base_km'))}；理论照明距离 {km(g0.get('reach_km'))}。云底来自模式剖面推算，不是实测。")
            lines.append(f"空气透明度：AOD {'缺测' if aod is None else f'{aod:.3f}'}；沿线模式能见度均值 {'缺测' if mean_vis is None else f'{mean_vis:.1f} km'}。低能见度或较高 AOD 可能削弱远处霞光与色彩饱和度。")
            color_note=next((x for x in reasons if any(t in x for t in ("色彩","AOD","饱和","透明度"))), None)
            lines.append("色彩饱和度潜力："+(color_note if color_note else "当前数据不能精确预测真实颜色；主要取决于空气透明度、云层厚度与受光角度。"))
            if isinstance(score,(int,float)):
                if score>=70: verdict="当前条件相对有利，值得重点关注；仍需临场核对云形、云隙和低云遮挡。"
                elif score>=45: verdict="存在一定机会，但条件不完整或不确定性较高，建议重点观察太阳方向的云隙和受光云层。"
                else: verdict="当前模型证据偏弱，不宜单凭本次预报期待明显火烧云；局地云形变化仍可能改变结果。"
            else: verdict="关键评分缺失，暂时无法给出可靠的总结判断。"
            lines.append("直白结论："+verdict)
            lines.append("")
        lines.append("说明：本摘要用于快速回顾；具体采样点、气压层、几何计算与评分理由见 analysis_report_detailed.txt / analysis_report.csv。")
        return "\n".join(lines)

    def _export_single_mode_live_excel(self, folder, direction_key, result):
        """将本次单次模式采样导出为可直接导入实况模拟的 Excel，并附原曲线供对照。

        自动模式的低/中/高云量分别映射为 0–2、2–6、6–12 km 的近似高度带；
        这是为了复用实况模拟的输入格式，不代表真实云底/云顶。
        """
        try:
            from openpyxl import Workbook
            from openpyxl.styles import Font, PatternFill, Alignment
            from openpyxl.utils import get_column_letter
        except ImportError as exc:
            raise RuntimeError("生成调试 Excel 需要 openpyxl。请执行：python -m pip install openpyxl") from exc

        samples = sorted(result.get("samples", []), key=lambda q: float(q.get("distance_km", 0)))
        if not samples:
            return None
        direction_cn = "朝霞" if direction_key == "morning" else "晚霞"
        place = str(self.vars["place"].get()).strip() or "未命名地点"
        date_text = str(self.vars["date"].get()).strip()
        try:
            event_date = date.fromisoformat(date_text[:10])
        except Exception:
            event_date = date.today()
        lat = float(self.vars["lat"].get())
        lon = float(self.vars["lon"].get())
        # 沿用单次模式最终采用的 AOD；不额外请求数据。
        aod = result.get("aod")
        if aod is None:
            aod = result.get("inferred", {}).get("aod")
        vis_values = [float(x["visibility_m"]) / 1000.0 for x in samples
                      if isinstance(x.get("visibility_m"), (int, float)) and x.get("visibility_m") > 0]
        visibility_km = sum(vis_values) / len(vis_values) if vis_values else None

        # 与单次模式构造 curve_zones 的规则完全一致：以相邻采样点中点作为距离区间边界。
        distance_rows = []
        for i, sm in enumerate(samples):
            d = float(sm.get("distance_km", 0))
            prev_d = float(samples[i-1].get("distance_km", d)) if i > 0 else d
            next_d = float(samples[i+1].get("distance_km", d)) if i+1 < len(samples) else d
            start = max(0.0, (prev_d + d) / 2.0) if i > 0 else 0.0
            end = (d + next_d) / 2.0 if i+1 < len(samples) else d + max(5.0, (d-prev_d)/2.0 if i > 0 else 12.5)
            if end <= start:
                end = start + 5.0
            distance_rows.append((start, end, sm))

        wb = Workbook()
        ws = wb.active
        ws.title = "基本信息"
        ws.append(["字段", "值"])
        metadata = [
            ("地点", place), ("日期", event_date.isoformat()), ("类型", direction_cn),
            ("纬度", lat), ("经度", lon),
            ("海拔_m", (parse_float(self.vars["elevation"].get(), "海拔") if self.vars.get("elevation") and self.vars["elevation"].get().strip() else 0.0)),
            ("时区 UTC偏移", 8),
            ("事件时刻", result.get("event_dt").strftime("%Y-%m-%d %H:%M:%S") if isinstance(result.get("event_dt"), datetime) else ""),
            ("太阳方位角_deg", result.get("azimuth")),
            ("AOD", aod), ("能见度_km", visibility_km),
            ("来源模式", "单次单模式自动天气采样"),
            ("高度映射说明", "云高度范围按海拔绝对高度 ASL：低云 0~2000m；中云 2000~6000m；高云 6000~12000m。为曲线对照使用的近似层，不是实测云底/云顶。"),
            ("距离分段说明", "区间边界按相邻沿线采样距离的中点生成，与单次模式构造动态曲线输入的规则一致。"),
            ("对照说明", "本工作簿可直接用于实况模拟。曲线仍可能因太阳事件时间、输入高度近似及实况模式其他处理不同而出现差异；请同时查看‘单次模式曲线’工作表。"),
        ]
        for row in metadata:
            ws.append(list(row))

        cloud_ws = wb.create_sheet("云层区间")
        cloud_ws.append(["距离起点_km", "距离终点_km", "云量_percent", "云高度范围_m", "来源云层", "原始采样距离_km"])
        bands = [
            ("cloud_cover_low", 0.0, 2000.0, "低云"),
            ("cloud_cover_mid", 2000.0, 6000.0, "中云"),
            ("cloud_cover_high", 6000.0, 12000.0, "高云"),
        ]
        for start, end, sm in distance_rows:
            wrote = False
            for key, lo, hi, label in bands:
                cover = sm.get(key)
                if isinstance(cover, (int, float)) and math.isfinite(float(cover)) and float(cover) > 0:
                    cloud_ws.append([round(start, 4), round(end, 4), round(float(cover), 4),
                                     f"{lo:g}~{hi:g}米", label, sm.get("distance_km")])
                    wrote = True
            if not wrote:
                cloud_ws.append([round(start, 4), round(end, 4), 0, None, "无云层覆盖", sm.get("distance_km")])

        curve_ws = wb.create_sheet("单次模式曲线")
        curve_ws.append(["时间", "相对事件分钟", "太阳高度角_deg", "太阳方位角_deg", "原始亮度指数", "本次相对亮度_峰值100", "示意色_R", "示意色_G", "示意色_B"])
        dynamic_samples = result.get("dynamic_light_curve", {}).get("samples", [])
        for point in dynamic_samples:
            dt = point.get("datetime")
            if isinstance(dt, datetime):
                dt_text = dt.strftime("%Y-%m-%d %H:%M:%S")
            else:
                dt_text = str(dt or "")
            color = point.get("color") or (0, 0, 0)
            curve_ws.append([dt_text, point.get("minutes_from_event"), point.get("solar_altitude_deg"),
                             point.get("solar_azimuth_deg"), point.get("brightness"), point.get("relative_brightness"),
                             color[0], color[1], color[2]])

        note_ws = wb.create_sheet("调试说明")
        note_ws.append(["项目", "说明"])
        notes = [
            ("用途", "用同一份单次模式沿线云量输入实况模拟，比较动态亮度/色彩曲线。"),
            ("关键限制", "单次模式只提供低/中/高云量，不提供可靠云底云顶；本文件按固定高度带近似映射。"),
            ("云量处理", "低、中、高云量分别写成相同距离范围内的独立行，云量各自保留，避免把三层云量错误合并成一个百分比。"),
            ("曲线数值", "同时保存原始亮度经验指数和本次窗口内归一化的相对亮度（本次峰值=100）。相对亮度用于观察同一次预测内的时间变化；跨日期比较请参考原始亮度指数。"),
            ("无额外请求", "生成文件只使用已获取并保存在案例中的采样数据，不发起天气 API 请求。"),
        ]
        for row in notes:
            note_ws.append(list(row))

        # 轻量格式化，便于直接查看和编辑。
        for sheet in wb.worksheets:
            sheet.freeze_panes = "A2"
            sheet.auto_filter.ref = sheet.dimensions if sheet.max_row > 1 else "A1"
            for cell in sheet[1]:
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor="334155")
                cell.alignment = Alignment(vertical="center", wrap_text=True)
            for col_idx in range(1, sheet.max_column + 1):
                values = [str(sheet.cell(row=r, column=col_idx).value or "") for r in range(1, min(sheet.max_row, 80) + 1)]
                width = min(58, max(12, max((len(v) for v in values), default=12) + 2))
                sheet.column_dimensions[get_column_letter(col_idx)].width = width
            sheet.row_dimensions[1].height = 28
        out_path = os.path.join(folder, f"{direction_key}_live_simulation_debug.xlsx")
        wb.save(out_path)
        return out_path

    def open_experimental_compass360(self):
        """Opt-in cloud survey; baseline Burning Sky evaluation is untouched."""
        from burning_sky.experimental_compass360 import launch_desktop
        try:
            model_id = _weather_model_id_from_label(self.vars["weather_model"].get())
            if model_id not in ("ecmwf_ifs025", "ncep_gfs_global"):
                messagebox.showwarning("实验支持范围", "当前实验仅支持EC/GFS，请先选择对应气象模式。")
                return
            day = self.vars['date'].get()
            date.fromisoformat(day)
            launch_desktop(self, model_id, float(self.vars['lat'].get()),
                           float(self.vars['lon'].get()), day)
        except Exception as exc:
            messagebox.showerror("360°实验启动失败", str(exc))

    def save_case(self):
        if not getattr(self, "direction_results", None):
            messagebox.showinfo("尚无分析结果", "请先完成一次单日单模式的朝霞/晚霞详细查询，再保存案例。")
            return
        folder = self._case_folder_for_current()
        if os.path.isdir(folder):
            # 不删除整个目录：保留已录入的现场实况，只更新预测部分文件。
            pass
        try:
            os.makedirs(folder, exist_ok=True)
            model_label = self.vars["weather_model"].get()
            state = {
                "schema_version": 2, "app_version": APP_TITLE,
                "saved_at": datetime.now().astimezone().isoformat(),
                "place": self.vars["place"].get(), "date": self.vars["date"].get(),
                "latitude": self.vars["lat"].get(), "longitude": self.vars["lon"].get(),
                "elevation_m": (parse_float(self.vars["elevation"].get(), "海拔")
                                if self.vars.get("elevation") and self.vars["elevation"].get().strip() else 0.0),
                "weather_model": model_label, "model_code": self._case_model_code(),
                "cloud_base_mode": self.vars["cloud_base_mode"].get(),
                "aod_inputs": {k: self.vars[k].get() for k in ("morning_aod", "evening_aod")},
                "cloud_base_inputs": {k: self.vars[k].get() for k in ("morning_cloud_base_km", "evening_cloud_base_km")},
                "last_fetch_time": self.last_fetch_time,
                "satellite_correction_overrides": self._json_safe(self.satellite_correction_overrides),
                "satellite_correction_metadata": self._json_safe(self.satellite_correction_metadata),
                # 原始 API 响应单独放在 weather_raw.json，避免状态文件重复膨胀。
                "direction_results": self._json_safe({k: {kk: vv for kk, vv in v.items() if kk != "raw_weather"}
                                                       for k, v in self.direction_results.items()}),
                "last_report": self.last_report,
                "note": "历史案例加载时原样显示已保存结果；不会自动重新请求天气 API。",
            }
            # Preserve screenshot evidence with the case if the source still exists.
            for _dir,_meta in (self.satellite_correction_metadata or {}).items():
                if not isinstance(_meta,dict):continue
                _src=_meta.get('screenshot_path')
                if _src and os.path.isfile(_src):
                    import shutil
                    _ext=os.path.splitext(_src)[1].lower()
                    if _ext not in ('.png','.jpg','.jpeg','.webp'):continue
                    _dest=f'satellite_{_dir}{_ext}'
                    if os.path.abspath(_src)!=os.path.abspath(os.path.join(folder,_dest)):
                        shutil.copy2(_src,os.path.join(folder,_dest))
                    state['satellite_correction_metadata'][_dir]['screenshot_in_case']=_dest
                    state['satellite_correction_metadata'][_dir].pop('screenshot_path',None)
            with open(os.path.join(folder, "analysis_state.json"), "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
            # 完整保存沿线天气 API 返回值；若当前旧案例没有原始响应，至少保留所有已解析采样数据。
            raw = {k: {"raw_weather": v.get("raw_weather", []), "samples": v.get("samples", []),
                       "profiles": v.get("profiles", []), "raw_details": v.get("raw_details", []),
                       "parallel_2d": v.get("parallel_2d"), "sunset_compass": v.get("sunset_compass"), "rainbow": v.get("rainbow"),
                       "solar_geometry": v.get("geometry"), "boundaries": v.get("boundaries")}
                   for k, v in self.direction_results.items()}
            with open(os.path.join(folder, "weather_raw.json"), "w", encoding="utf-8") as f:
                json.dump(self._json_safe(raw), f, ensure_ascii=False, indent=2)
            with open(os.path.join(folder, "request_cache.json"), "w", encoding="utf-8") as f:
                json.dump(self._json_safe(self.case_request_cache), f, ensure_ascii=False, indent=2)
            from burning_sky.case_manifest import write_manifest_folder
            write_manifest_folder(folder, state, self.case_request_cache,
                effective_parameters={
                    "cloud_base_mode": state["cloud_base_mode"],
                    "cloud_base_inputs": state["cloud_base_inputs"],
                    "aod_inputs": state["aod_inputs"],
                    "cloud_overrides": getattr(self, "case_cloud_overrides", None),
                })
            # A standalone diagnostics file is easier to inspect when improving rainbow predictions.
            with open(os.path.join(folder, "rainbow_diagnostics.json"), "w", encoding="utf-8") as f:
                json.dump(self._json_safe({k:{"rainbow":v.get("rainbow"),"event_dt":v.get("event_dt"),
                    "azimuth":v.get("azimuth"),"origin":v.get("origin"),
                    "parallel_2d":v.get("parallel_2d"),"sunset_compass":v.get("sunset_compass"),"samples":v.get("samples"),
                    "profiles":v.get("profiles")} for k,v in self.direction_results.items()}),
                    f, ensure_ascii=False, indent=2)
            with open(os.path.join(folder, "analysis_report.csv"), "w", encoding="utf-8-sig", newline="") as f:
                w = csv.writer(f)
                w.writerow(["方向", "分析项目", "结果", "直白解释", "数据/推断属性"])
                for key, name in (("morning", "朝霞"), ("evening", "晚霞")):
                    r = self.direction_results.get(key, {})
                    if not r.get("inferred"):
                        continue
                    inf = r.get("inferred", {}); s0 = next((x for x in r.get("samples", []) if x.get("distance_km") == 0), {})
                    b = r.get("boundaries", {}); geo = r.get("geometry", {}).get("rows", [])
                    near_geo = next((x for x in geo if x.get("distance_km") == 0), {})
                    aod = r.get("aod")
                    rows = [
                        ("本地总云量", s0.get("cloud_cover"), "本地天空总云量预报，不等于可见火烧云比例", "天气模式预报"),
                        ("本地低云量", s0.get("cloud_cover_low"), "低层云覆盖情况；是否遮挡还取决于云底、方位和实际云形", "天气模式预报"),
                        ("本地中云量", s0.get("cloud_cover_mid"), "中层云量，可能参与受光", "天气模式预报"),
                        ("本地高云量", s0.get("cloud_cover_high"), "高层云量，可能参与受光但不直接代表色彩饱和度", "天气模式预报"),
                        ("本地估算云底绝对海拔_km_ASL", near_geo.get("cloud_base_asl_km", near_geo.get("cloud_base_km")), "气压层离地云底估算值加观测点海拔，不是实测", "模式推算"),
                        ("本地估算云底离地高度_km_AGL", near_geo.get("cloud_base_agl_km"), "绝对云底海拔减去观测点海拔", "派生值"),
                        ("本地有效云底绝对海拔_km_ASL", near_geo.get("effective_base_km"), "绝对云底海拔减气溶胶等效高度后的几何估算", "模式推算"),
                        ("本地理论照明距离_km", near_geo.get("reach_km"), "几何理论距离，不代表该距离内一定有云", "公式估算"),
                        ("火烧云范围_km", b.get("fire_cloud_range_km"), "沿太阳方向离散采样得到的中高云连续范围", "路径采样估算"),
                        ("云边距_km", b.get("cloud_edge_distance_km"), "离散采样推算的云边界距离", "路径采样估算"),
                        ("晴空间隔起点_km", b.get("clear_gap_start_km"), "未识别到不代表不存在；采样稀疏时可能漏检", "路径采样估算"),
                        ("晴空间隔终点_km", b.get("clear_gap_end_km"), "未识别到不代表不存在；采样稀疏时可能漏检", "路径采样估算"),
                        ("AOD", aod, "气溶胶光学厚度；缺测时不做 AOD 修正", "CAMS/手动输入"),
                        ("常规评分", inf.get("regular_score"), "当前预报证据下的偏保守评分，不是发生概率", "经验评分"),
                        ("上限评分", inf.get("upper_score"), "有利情景下的潜在表现，不是发生概率", "经验评分"),
                        ("彩虹机会指数", r.get("rainbow", {}).get("score"), "经验指数，未校准为真实概率", "经验指数"),
                    ]
                    for title, value, explain, source in rows:
                        if isinstance(value, float): value = round(value, 3)
                        w.writerow([name, title, "未知/缺测" if value is None else value, explain, source])
                    w.writerow([name, "现场遮挡判断", "待现场验证", "预测云量不能单独确认实际地平线遮挡", "需现场问卷" ])
                    self._save_profile_svg(r, key, os.path.join(folder, f"{key}_cloud_profile.svg"))
                    self._save_scene_svg(r, key, os.path.join(folder, f"{key}_scene_estimate.svg"))
                    # JPG 是用户可直接双击查看的主图；SVG 继续保留作矢量备份。
                    self._save_profile_jpg(r, key, os.path.join(folder, f"{key}_cloud_profile.jpg"), self.vars["place"].get())
                    self._save_scene_jpg(r, key, os.path.join(folder, f"{key}_scene_estimate.jpg"), self.vars["place"].get())
                    # DEBUG：同时导出可直接用于实况模拟的分层 Excel，不增加天气请求。
                    self._export_single_mode_live_excel(folder, key, r)
            # 详细日志保留完整查询报告；简要日志用于快速回顾结论。
            detailed_report = self.last_report or "本次没有生成详细文本报告。"
            with open(os.path.join(folder, "analysis_report_detailed.txt"), "w", encoding="utf-8-sig") as f:
                f.write(detailed_report)
            with open(os.path.join(folder, "analysis_summary.txt"), "w", encoding="utf-8-sig") as f:
                f.write(self._build_summary_report())
            # 兼容旧版文件名，analysis_report.txt 仍保留详细日志内容。
            with open(os.path.join(folder, "analysis_report.txt"), "w", encoding="utf-8-sig") as f:
                f.write(detailed_report)
            self.loaded_case_path = folder
            messagebox.showinfo("案例已保存", f"案例已保存到：\n{folder}\n\n再次保存同一天同一模式会更新预测文件，并保留已填写的现场实况记录。")
        except Exception as exc:
            messagebox.showerror("保存案例失败", f"保存过程中发生错误：\n{exc}")

    def export_case_zip(self):
        folder = getattr(self, "loaded_case_path", None)
        if not folder or not os.path.isfile(os.path.join(folder, "analysis_state.json")):
            folder = self._case_folder_for_current()
        if not os.path.isfile(os.path.join(folder, "analysis_state.json")):
            messagebox.showinfo("尚无案例", "请先保存案例，再导出 ZIP。")
            return
        base_name = os.path.basename(folder.rstrip(os.sep)) + ".zip"
        output = filedialog.asksaveasfilename(title="导出案例 ZIP", initialdir=os.path.dirname(folder), initialfile=base_name, defaultextension=".zip", filetypes=[("ZIP 文件", "*.zip")])
        if not output:
            return
        try:
            with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as zf:
                for root, _, files in os.walk(folder):
                    for name in files:
                        path = os.path.join(root, name)
                        zf.write(path, os.path.relpath(path, folder))
            messagebox.showinfo("案例已导出", f"案例 ZIP 已导出：\n{output}\n\n可在网页版‘加载案例 ZIP’中上传。")
        except Exception as exc:
            messagebox.showerror("导出案例失败", str(exc))

    def load_case(self, folder=None):
        if folder is None:
            folder = filedialog.askdirectory(title="选择要加载的案例文件夹", initialdir=self.case_root if os.path.isdir(self.case_root) else os.path.dirname(os.path.abspath(__file__)))
        if not folder:
            return
        state_path = os.path.join(folder, "analysis_state.json")
        try:
            with open(state_path, "r", encoding="utf-8") as f:
                state = json.load(f)
            # 只恢复已保存的显示状态，不触发网络请求或重算评分。旧案例缺少海拔字段时回到 0 m，避免沿用上一个地点。
            if "elevation" in self.vars and state.get("elevation_m") in (None, ""):
                self.vars["elevation"].set("0")
            for key, state_key in (("place", "place"), ("date", "date"), ("lat", "latitude"), ("lon", "longitude"),
                                   ("elevation", "elevation_m"), ("weather_model", "weather_model"), ("cloud_base_mode", "cloud_base_mode")):
                if state.get(state_key) is not None and key in self.vars:
                    self.vars[key].set(str(state[state_key]))
            for key, value in state.get("aod_inputs", {}).items():
                if key in self.vars: self.vars[key].set(str(value))
            for key, value in state.get("cloud_base_inputs", {}).items():
                if key in self.vars: self.vars[key].set(str(value))
            self.direction_results = state.get("direction_results", {})
            # JSON 会把 datetime/date 对象序列化为 ISO 字符串；加载案例时恢复
            # 分析结果中需要参与时间格式化/运算的字段，避免 str.strftime 报错。
            self.direction_results = self._restore_case_datetime_fields(self.direction_results)
            self._cloud_original_results=None  # loaded case retains its evaluated state
            self.satellite_correction_overrides={k:[tuple(row) for row in (state.get('satellite_correction_overrides') or {}).get(k,[])] for k in ('morning','evening')}
            self.satellite_correction_metadata=state.get('satellite_correction_metadata') or {}
            self.loaded_case_state = state
            try:
                with open(os.path.join(folder, "request_cache.json"), "r", encoding="utf-8") as _cf:
                    self.case_request_cache = json.load(_cf)
            except Exception:
                self.case_request_cache = {}
            # 旧案例兼容：旧版保存的结果没有统一低云颜色系数时，按当前规则补算；不联网。
            for _direction_key, _saved_result in self.direction_results.items():
                _inf = _saved_result.get("inferred", {}) if isinstance(_saved_result, dict) else {}
                if isinstance(_inf, dict) and "low_cloud_color_factor" not in _inf:
                    _samples = _saved_result.get("samples", [])
                    _local = next((x for x in _samples if x.get("distance_km") == 0), _samples[0] if _samples else {})
                    if _inf.get("low") is None and _local.get("cloud_cover_low") is not None:
                        _inf["low"] = _local.get("cloud_cover_low")
                    if _inf.get("color_rgb_before_low_cloud") is not None:
                        _inf["color_rgb"] = _inf["color_rgb_before_low_cloud"]
                    if _inf.get("color_pos_before_low_cloud") is not None:
                        _inf["color_pos"] = _inf["color_pos_before_low_cloud"]
                    apply_low_cloud_screen_constraint(_inf, samples=_samples, source="loaded_case")
            self.last_report = state.get("last_report", "")
            self.last_fetch_time = state.get("last_fetch_time")
            for key, prefix, empty in (("morning", "morning", "朝霞暂无保存结果"), ("evening", "evening", "晚霞暂无保存结果")):
                r = self.direction_results.get(key, {})
                self._set_text(getattr(self, f"{prefix}_summary"), r.get("summary", empty))
                inf = r.get("inferred", {})
                getattr(self, f"{prefix}_score_label").configure(text=f"{inf.get('regular_score', '—')}%" if inf.get("regular_score") is not None else "—")
                getattr(self, f"{prefix}_upper_label").configure(text=f"上限 {inf.get('upper_score', '—')}%")
                rainbow = r.get("rainbow", {})
                getattr(self, f"{prefix}_rainbow_label").configure(
                    text=self._rainbow_indicator_text(rainbow, r.get("event_dt"), key))
                self._draw_colorbar(key)
                aod = r.get("aod")
                getattr(self, f"{prefix}_aod_status_var").set("案例中记录：AOD 缺测" if aod is None else f"案例中记录：AOD={aod:.3f}")
            self.loaded_case_path = folder
            messagebox.showinfo("案例已加载", f"已从本地加载案例：\n{folder}\n\n没有发起天气请求。点击‘剖面图’可查看当前案例的剖面数据；图片文件也保存在案例目录中。")
        except Exception as exc:
            messagebox.showerror("加载案例失败", f"无法读取案例状态文件：\n{exc}")

    def record_field_observation(self):
        folder = getattr(self, "loaded_case_path", None)
        if not folder or not os.path.isfile(os.path.join(folder, "analysis_state.json")):
            if getattr(self, "direction_results", None):
                folder = self._case_folder_for_current()
                if not os.path.isfile(os.path.join(folder, "analysis_state.json")):
                    if messagebox.askyesno("先保存预测案例", "当前预测还没有保存成案例。是否先保存案例，再填写现场实况？"):
                        self.save_case()
                        folder = getattr(self, "loaded_case_path", None)
                    else:
                        return
            else:
                messagebox.showinfo("提示", "请先加载一个案例，或完成并保存一次单日详细分析。")
                return
        if not folder or not os.path.isfile(os.path.join(folder, "analysis_state.json")):
            return
        state_path = os.path.join(folder, "analysis_state.json")
        try:
            with open(state_path, "r", encoding="utf-8") as f: state = json.load(f)
        except Exception as exc:
            messagebox.showerror("读取案例失败", str(exc)); return
        old = {}
        obs_path = os.path.join(folder, "field_observation.json")
        if os.path.isfile(obs_path):
            try:
                with open(obs_path, "r", encoding="utf-8") as f: old = json.load(f)
            except Exception: pass
        old_records = old.get("observations", {}) if isinstance(old.get("observations"), dict) else {}
        # 兼容试用版早期单条记录格式。
        if not old_records and old.get("direction"):
            old_records = {old.get("direction"): old}
        default_direction = old.get("last_direction", "晚霞")
        selected_old = old_records.get(default_direction, {})
        win = tk.Toplevel(self); win.title("记录现场实况并对照预测"); win.geometry("650x690"); win.transient(self)
        outer = ttk.Frame(win, padding=14); outer.pack(fill="both", expand=True)
        ttk.Label(outer, text=f"案例：{os.path.basename(folder)}", style="Section.TLabel").pack(anchor="w", pady=(0, 4))
        ttk.Label(outer, text="尽量在日出/日落后填写。选择‘不确定/未观察’不会被当成预测错误。", style="Sub.TLabel", wraplength=600).pack(anchor="w", pady=(0, 10))
        fields = [
            ("direction", "记录哪个时段", ["晚霞", "朝霞"]),
            ("actual_fire_cloud", "是否实际出现可观赏的火烧云", ["明显出现", "有但较弱", "没有出现", "未观察/不确定"]),
            ("actual_color_saturation", "实际色彩饱和度", ["很鲜艳", "中等", "偏淡", "基本无色彩", "未观察/不确定"]),
            ("actual_low_cloud_obstruction", "低云/近地云是否遮挡太阳方向", ["明显遮挡", "部分遮挡", "没有明显遮挡", "未观察/不确定"]),
            ("actual_cloud_gap", "太阳方向是否观察到明显云隙/晴空带", ["有明显云隙", "没有明显云隙", "不确定/看不到远处"]),
            ("actual_cloud_boundary", "远处云边界（可估距离）", ["0–50 km", "50–100 km", "100–200 km", "200 km 以外", "无法估计"]),
            ("actual_pollution_haze", "现场空气通透度/雾霾", ["通透", "轻度灰霾", "明显灰霾/雾", "未观察/不确定"]),
            ("actual_cloud_type", "主要受光云层形态", ["高云/卷云为主", "中高云混合", "低云/层云为主", "云型复杂/无法判断", "未观察/不确定"]),
            ("actual_photo", "是否拍到可供后续核对的照片", ["有照片", "无照片"]),
        ]
        controls = {}
        for key, label, options in fields:
            row=ttk.Frame(outer); row.pack(fill="x", pady=4)
            ttk.Label(row, text=label, width=30).pack(side="left", anchor="w")
            initial = default_direction if key == "direction" else selected_old.get(key, options[0])
            var=tk.StringVar(value=initial); controls[key]=var
            ttk.Combobox(row, textvariable=var, values=options, state="readonly", width=28).pack(side="right", fill="x", expand=True)
        ttk.Label(outer, text="补充备注（可写云层方向、持续时间、拍摄位置、照片文件名等）").pack(anchor="w", pady=(8, 2))
        note=tk.Text(outer, height=4, wrap="word"); note.pack(fill="x")
        note.insert("1.0", selected_old.get("notes", ""))
        def save_obs():
            obs={k:v.get() for k,v in controls.items()}; obs["notes"]=note.get("1.0","end").strip()
            obs["recorded_at"]=datetime.now().astimezone().isoformat(); obs["case_folder"]=os.path.basename(folder)
            observations = dict(old_records)
            direction_key = "morning" if obs["direction"] == "朝霞" else "evening"
            pred = state.get("direction_results", {}).get(direction_key, {})
            inf=pred.get("inferred", {})
            actual=obs.get("actual_fire_cloud")
            score=inf.get("regular_score")
            # 仅生成可解释的粗分类差异提示，不把主观现场判断伪装成严格统计误差。
            comparisons=[]
            if actual not in (None,"未观察/不确定"):
                if actual=="明显出现" and isinstance(score,(int,float)) and score < 40:
                    comparisons.append("预测评分偏低但现场明显出现：需复核是否低估了有利云层/云隙。")
                elif actual=="没有出现" and isinstance(score,(int,float)) and score >= 65:
                    comparisons.append("预测评分较高但现场未出现：需复核路径云况、低云遮挡、云层厚度或模型误差。")
                elif actual=="有但较弱" and isinstance(score,(int,float)) and score >= 75:
                    comparisons.append("预测潜力较高但现场表现较弱：需检查云隙、低云遮挡和云层实际受光情况。")
            if obs.get("actual_low_cloud_obstruction")=="明显遮挡":
                comparisons.append("现场确认低云明显遮挡：重点复核本地低云量、云底高度和遮挡判断。")
            if obs.get("actual_cloud_gap")=="有明显云隙":
                comparisons.append("现场观察到云隙：可与预测中的晴空间隔起止距离核对。")
            if obs.get("actual_pollution_haze")=="明显灰霾/雾":
                comparisons.append("现场通透度较差：检查 AOD 数据及气溶胶对色彩判断的影响。")
            obs["comparison_notes"]=comparisons
            observations[obs["direction"]] = obs
            data = {"schema_version": 2, "case_folder": os.path.basename(folder),
                    "last_direction": obs["direction"], "observations": observations}
            try:
                with open(obs_path,"w",encoding="utf-8") as f: json.dump(data,f,ensure_ascii=False,indent=2)
                with open(os.path.join(folder,"field_comparison.csv"),"w",encoding="utf-8-sig",newline="") as f:
                    w=csv.writer(f); w.writerow(["方向","预测常规分","预测上限分","现场火烧云","现场饱和度","低云遮挡","云隙观察","云边界估计","空气通透度","主要云型","照片","差异提示","备注"])
                    for direction, record in observations.items():
                        rk = "morning" if direction == "朝霞" else "evening"
                        ri = state.get("direction_results", {}).get(rk, {}).get("inferred", {})
                        w.writerow([direction,ri.get("regular_score"),ri.get("upper_score"),record.get("actual_fire_cloud"),record.get("actual_color_saturation"),record.get("actual_low_cloud_obstruction"),record.get("actual_cloud_gap"),record.get("actual_cloud_boundary"),record.get("actual_pollution_haze"),record.get("actual_cloud_type"),record.get("actual_photo"),"；".join(record.get("comparison_notes", [])),record.get("notes","")])
                win.destroy()
                messagebox.showinfo("现场记录已保存", "已写入 field_observation.json 与 field_comparison.csv。\n朝霞与晚霞可以分别记录，后续再次保存预测案例不会删除实况记录。\n这些规则只做初步提示，积累更多案例后再统计校准更可靠。")
            except Exception as exc:
                messagebox.showerror("保存现场记录失败", str(exc))
        actions=ttk.Frame(outer); actions.pack(fill="x", pady=(10,0))
        ttk.Button(actions,text="保存现场记录",style="Accent.TButton",command=save_obs).pack(side="right")
        ttk.Button(actions,text="取消",command=win.destroy).pack(side="right",padx=(0,6))

    def save_report(self):
        report = getattr(self, "last_report", "")
        if not report:
            messagebox.showinfo("提示", "请先计算预报。")
            return
        path = filedialog.asksaveasfilename(
            title="保存分析报告",
            defaultextension=".txt",
            filetypes=[("文本文件", "*.txt"), ("所有文件", "*.*")],
            initialfile=f"朝霞晚霞分析_{date.today().isoformat()}.txt",
        )
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8-sig") as f:
                f.write(report)
            messagebox.showinfo("保存成功", f"报告已保存：\n{path}")
        except OSError as exc:
            messagebox.showerror("保存失败", str(exc))


if __name__ == "__main__":
    app = FireCloudApp()
    app.mainloop()
