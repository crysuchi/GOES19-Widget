import os
import sys

# Renderizado por software para evitar el glitch de damero D3D11 en Windows 11 + NVIDIA.
# --disable-webgl evita sondas WebGL innecesarias y --log-level=3 silencia avisos GLES3 no fatales.
os.environ.setdefault(
    "QTWEBENGINE_CHROMIUM_FLAGS",
    "--disable-gpu --disable-gpu-compositing --disable-webgl "
    "--disable-features=CalculateNativeWinOcclusion --log-level=3",
)

import ctypes
import functools
import html
from concurrent.futures import ThreadPoolExecutor, as_completed
import gc
import json
import math
import re
import traceback
import threading
import time
import unicodedata
import webbrowser
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from urllib.parse import urljoin

import numpy as np
import requests
from PIL import Image
from PyQt6.QtCore import (
  QLockFile,
    QObject,
    QPoint,
    QRectF,
    QTimer,
    QUrl,
    Qt,
    pyqtSignal,
    pyqtSlot,
)
from PyQt6.QtGui import QColor, QCursor, QGuiApplication, QIcon, QPainterPath, QRegion
from PyQt6.QtWebChannel import QWebChannel
from PyQt6.QtWebEngineCore import QWebEngineSettings
from PyQt6.QtWebEngineWidgets import QWebEngineView
from PyQt6.QtWidgets import QApplication, QColorDialog, QVBoxLayout, QWidget

if sys.platform == "win32":
    import winreg

# ---------------------------------------------------------------------------
# Constantes oficiales GOES-19 (GOES-East) ABI Fixed Grid (PUG NOAA/NESDIS)
# ---------------------------------------------------------------------------
SAT_LON_DEG = -75.2
SAT_H = 35786023.0
R_EQ = 6378137.0
R_POL = 6356752.31414
H_TOTAL = SAT_H + R_EQ
E2 = (R_EQ * R_EQ - R_POL * R_POL) / (R_EQ * R_EQ)
MAX_RAD = 0.151844

LAT_SOUTH = -57.0
LAT_NORTH = -10.0
LON_WEST = -84.0
LON_EAST = -32.0

CALIBRATED_OFFSET_LON = 0.26

BASE_URL = "https://cdn.star.nesdis.noaa.gov/GOES19/ABI/FD/{band}/"
SMN_CAP_FEED_URL = "https://ssl.smn.gob.ar/CAP/AR.php"
NWS_ALERTS_URL = "https://api.weather.gov/alerts/active"
GITHUB_CREDITS_URL = "https://github.com/crysuchi"
AUTOSTART_REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_VAL_NAME = "GOES19DesktopWidget"

KEEP_DISK_MIN = 36
FALLBACK_CORNER_RADIUS = 20
WEATHER_REFRESH_MS = 15 * 60 * 1000
ALERTS_CACHE_SECONDS = 5 * 60
ARG_TZ = timezone(timedelta(hours=-3))
USER_AGENT = "GOES19DesktopWidget/6.0 (Windows; PyQt6-WebEngine; github.com/crysuchi)"

BANDS = {
    "13": "IR · B13",
    "08": "VA Alto · B08",
    "09": "VA Medio · B09",
    "10": "VA Bajo · B10",
}

VALID_BASE_MAPS = {"esri_streets", "esri_dark", "esri_satellite", "argenmap", "argenmap_dark"}
HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
ALLOWED_EXTERNAL_URLS = {GITHUB_CREDITS_URL, "https://www.smn.gob.ar/alertas"}

DEFAULT_CONFIG = {
    "config_version": 6,
    "win_x": 120,
    "win_y": 90,
    "win_w": 780,
    "win_h": 520,
    "pinned_to_desktop": True,
    "map_lat": -33.30,
    "map_lon": -66.34,
    "map_zoom": 5.0,
    "base_map": "esri_dark",
    "labels_on_top": True,
    "band": "13",
    "quality": "high",
    "frame_count": 24,
    "refresh_minutes": 30,
    "play_interval_ms": 300,
    "overlay_opacity": 0.90,
    "blend_mode": "screen",
    "auto_transparent": True,
    "bg_cut_ir": 90,
    "bg_cut_wv": 90,
    "bg_feather": 50,
    "offset_lat": 0.0,
    "offset_lon": CALIBRATED_OFFSET_LON,
    "weather_mode": "auto",
    "weather_query": "",
    "weather_label": "",
    "weather_region": "",
    "weather_country": "",
    "weather_lat": None,
    "weather_lon": None,
    "gui_accent": "#1f6feb",
    "gui_surface": "#0e131b",
    "autostart": False,
}

_lut_lock = threading.Lock()
_warp_lock = threading.Lock()
_lut_cache: dict[tuple[int, int, int], tuple] = {}


def get_resource_dir() -> Path:
    """Carpeta de recursos empaquetados (solo lectura, p. ej. icon.ico)."""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    return Path(__file__).resolve().parent


def get_data_dir() -> Path:
    """Carpeta persistente del usuario para config.json, cache_v3 y widget.html."""
    if not getattr(sys, "frozen", False):
        return Path(__file__).resolve().parent
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "GOES19DesktopWidget"
    base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    return base / "goes19-widget"


def acquire_single_instance(data_dir: Path):
    """Evita abrir dos copias del widget si se hace doble clic varias veces."""
    if sys.platform == "win32":
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        ctypes.set_last_error(0)
        handle = k32.CreateMutexW(None, False, r"Local\GOES19DesktopWidget_SingleInstance")
        if handle and ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            k32.CloseHandle(handle)
            return None
        return handle
    lock = QLockFile(str(data_dir / "widget.lock"))
    lock.setStaleLockTime(0)
    return lock if lock.tryLock(100) else None


def install_error_logger(data_dir: Path) -> None:
    """Guarda excepciones no capturadas en error.log (clave al compilar sin consola)."""
    log_path = data_dir / "error.log"

    def _hook(exc_type, exc_val, exc_tb):
        try:
            data_dir.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(f"\n--- {datetime.now().isoformat(timespec='seconds')} ---\n")
                traceback.print_exception(exc_type, exc_val, exc_tb, file=fh)
        except OSError:
            pass

    sys.excepthook = _hook


def normalize_text(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower().strip()


def sanitize_hex(color: str, fallback: str) -> str:
    s = (color or "").strip()
    if HEX_COLOR_RE.match(s):
        return s.lower()
    return fallback


# ---------------------------------------------------------------------------
# Inicio automatico con el sistema (desactivado por defecto)
# ---------------------------------------------------------------------------
def _get_autostart_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}"'
    py_exe = Path(sys.executable).resolve()
    if py_exe.name.lower() == "python.exe":
        pyw = py_exe.with_name("pythonw.exe")
        if pyw.exists():
            py_exe = pyw
    return f'"{py_exe}" "{Path(__file__).resolve()}"'


def get_autostart_enabled() -> bool:
    if sys.platform == "win32":
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_REG_KEY, 0, winreg.KEY_READ) as key:
                val, _ = winreg.QueryValueEx(key, AUTOSTART_VAL_NAME)
                return bool(val)
        except FileNotFoundError:
            return False
        except OSError:
            return False
    desktop = Path.home() / ".config" / "autostart" / "goes19-widget.desktop"
    return desktop.exists()


def set_autostart_enabled(enabled: bool) -> tuple[bool, str]:
    if sys.platform == "win32":
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, AUTOSTART_REG_KEY, 0, winreg.KEY_SET_VALUE
            ) as key:
                if enabled:
                    winreg.SetValueEx(key, AUTOSTART_VAL_NAME, 0, winreg.REG_SZ, _get_autostart_command())
                else:
                    try:
                        winreg.DeleteValue(key, AUTOSTART_VAL_NAME)
                    except FileNotFoundError:
                        pass
            return True, ""
        except OSError as exc:
            return False, f"No se pudo modificar el inicio automático: {exc}"

    desktop = Path.home() / ".config" / "autostart" / "goes19-widget.desktop"
    try:
        if enabled:
            desktop.parent.mkdir(parents=True, exist_ok=True)
            desktop.write_text(
                "[Desktop Entry]\n"
                "Type=Application\n"
                "Name=GOES-19 Map Widget\n"
                f"Exec={_get_autostart_command()}\n"
                "Terminal=false\n"
                "X-GNOME-Autostart-enabled=true\n",
                encoding="utf-8",
            )
        elif desktop.exists():
            desktop.unlink()
        return True, ""
    except OSError as exc:
        return False, f"Error en autostart: {exc}"


# ---------------------------------------------------------------------------
# Clima WMO + Parser CAP oficial SMN Argentina + NWS USA
# ---------------------------------------------------------------------------
def map_wmo_weather(code: int) -> str:
    if code == 0:
        return "Soleado"
    if code == 1:
        return "Parcialmente Soleado"
    if code == 2:
        return "Parcialmente Nublado"
    if code in (3, 45, 48):
        return "Nublado"
    if code in (51, 53, 55, 56, 57, 61, 80):
        return "Ligera Lluvia"
    if code in (63, 65, 66, 67, 81, 82):
        return "Lluvia"
    if code in (71, 77, 85):
        return "Ligera Nieve"
    if code in (73, 75, 86):
        return "Nieve"
    if code == 95:
        return "Tormenta"
    if code in (96, 99):
        return "Tormenta Fuerte"
    return "Nublado"


def _xml_local(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _parse_iso_dt(value: str) -> datetime | None:
    if not value:
        return None
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _point_in_polygon(lat: float, lon: float, pts: list[tuple[float, float]]) -> bool:
    if len(pts) < 3:
        return False
    inside = False
    n = len(pts)
    j = n - 1
    for i in range(n):
        yi, xi = pts[i]
        yj, xj = pts[j]
        if ((yi > lat) != (yj > lat)) and (lon < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-12) + xi):
            inside = not inside
        j = i
    return inside


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def _classify_alert_level(severity: str, headline: str, description: str, params: dict[str, str]) -> tuple[str, int, str]:
    blob = normalize_text(
        " ".join([severity, headline, " ".join(params.values()), description[:220]])
    )
    if "rojo" in blob or "extreme" in blob or "roja" in blob:
        return "Rojo", 3, "#ef4444"
    if "naranja" in blob or "severe" in blob or "naranjado" in blob:
        return "Naranja", 2, "#f97316"
    if "amarillo" in blob or "amarilla" in blob or "corto plazo" in blob or "moderate" in blob:
        return "Amarillo", 1, "#eab308"
    if "verde" in blob:
        return "Verde", 0, "#22c55e"
    return "Aviso", 1, "#eab308"


def _parse_cap_alert_element(alert_el: ET.Element) -> dict | None:
    ident = ""
    status = "Actual"
    msg_type = "Alert"
    refs_raw = ""
    info_el = None
    info_es = None

    for child in alert_el:
        name = _xml_local(child.tag)
        txt = (child.text or "").strip()
        if name == "identifier":
            ident = txt
        elif name == "status":
            status = txt
        elif name == "msgType":
            msg_type = txt
        elif name == "references":
            refs_raw = txt
        elif name == "info":
            if info_el is None:
                info_el = child
            for ic in child:
                if _xml_local(ic.tag) == "language" and (ic.text or "").lower().startswith("es"):
                    info_es = child
                    break

    if status and status.lower() != "actual":
        return None
    if info_es is not None:
        info_el = info_es
    if info_el is None:
        return None

    refs: list[str] = []
    if refs_raw:
        for tok in refs_raw.split():
            parts = tok.split(",")
            if len(parts) >= 2 and parts[1]:
                refs.append(parts[1])

    event = ""
    severity = ""
    headline = ""
    description = ""
    instruction = ""
    expires_raw = ""
    onset_raw = ""
    params: dict[str, str] = {}
    areas: list[dict] = []

    for child in info_el:
        name = _xml_local(child.tag)
        txt = (child.text or "").strip()
        if name == "event":
            event = txt
        elif name == "severity":
            severity = txt
        elif name == "headline":
            headline = txt
        elif name == "description":
            description = txt
        elif name == "instruction":
            instruction = txt
        elif name == "expires":
            expires_raw = txt
        elif name == "onset":
            onset_raw = txt
        elif name == "parameter":
            vn = ""
            vv = ""
            for pc in child:
                pn = _xml_local(pc.tag)
                if pn == "valueName":
                    vn = (pc.text or "").strip()
                elif pn == "value":
                    vv = (pc.text or "").strip()
            if vn:
                params[vn] = vv
        elif name == "area":
            desc = ""
            polygons: list[list[tuple[float, float]]] = []
            circles: list[tuple[float, float, float]] = []
            for ac in child:
                an = _xml_local(ac.tag)
                atxt = (ac.text or "").strip()
                if an == "areaDesc":
                    desc = atxt
                elif an == "polygon" and atxt:
                    pts = []
                    for pair in atxt.split():
                        if "," in pair:
                            try:
                                plat, plon = pair.split(",", 1)
                                pts.append((float(plat), float(plon)))
                            except ValueError:
                                pass
                    if len(pts) >= 3:
                        polygons.append(pts)
                elif an == "circle" and atxt:
                    parts = atxt.split()
                    if len(parts) == 2 and "," in parts[0]:
                        try:
                            clat, clon = parts[0].split(",", 1)
                            circles.append((float(clat), float(clon), float(parts[1])))
                        except ValueError:
                            pass
            areas.append({"desc": desc, "polygons": polygons, "circles": circles})

    return {
        "id": ident,
        "msg_type": msg_type,
        "refs": refs,
        "event": event or headline or "Alerta meteorológica",
        "severity": severity,
        "headline": headline,
        "description": description,
        "instruction": instruction,
        "onset_dt": _parse_iso_dt(onset_raw),
        "expires_dt": _parse_iso_dt(expires_raw),
        "params": params,
        "areas": areas,
    }


def _match_alert_location(parsed: dict, lat: float, lon: float, city_hint: str, region_hint: str) -> str | None:
    city_norm = normalize_text(city_hint)
    region_norm = normalize_text(region_hint)
    # Quitar prefijos comunes como "ciudad de " o "provincia de "
    for pref in ("ciudad de ", "provincia de ", "municipio de "):
        if city_norm.startswith(pref):
            city_norm = city_norm[len(pref):].strip()
        if region_norm.startswith(pref):
            region_norm = region_norm[len(pref):].strip()

    for area in parsed["areas"]:
        for poly in area["polygons"]:
            if _point_in_polygon(lat, lon, poly):
                return area["desc"] or "Zona local"
        for clat, clon, rad_km in area["circles"]:
            if _haversine_km(lat, lon, clat, clon) <= rad_km:
                return area["desc"] or "Zona local"

    # Respaldo por nombre solo si el area no trajo poligonos/circulos
    has_geom = any(a["polygons"] or a["circles"] for a in parsed["areas"])
    if not has_geom:
        for area in parsed["areas"]:
            desc_norm = normalize_text(area["desc"])
            if not desc_norm:
                continue
            if len(city_norm) >= 4 and city_norm in desc_norm:
                return area["desc"]
            if len(region_norm) >= 4 and region_norm in desc_norm:
                return area["desc"]
    return None


def _is_in_argentina(lat: float, lon: float, country_code: str) -> bool:
    if country_code:
        return country_code.upper() == "AR"
    return (-56.5 <= lat <= -21.0) and (-74.5 <= lon <= -52.5)


# ---------------------------------------------------------------------------
# Servidor HTTP local en 127.0.0.1 con CORS y cierre limpio
# ---------------------------------------------------------------------------
class LocalCacheHTTPHandler(SimpleHTTPRequestHandler):
    def end_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "public, max-age=3600")
        super().end_headers()

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        pass


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address) -> None:
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def start_local_cache_server(cache_root: Path) -> tuple[QuietThreadingHTTPServer, threading.Thread, str]:
    handler = functools.partial(LocalCacheHTTPHandler, directory=str(cache_root))
    httpd = QuietThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, thread, f"http://127.0.0.1:{port}"


def parse_local_time(filename: str) -> str:
    match = re.match(r"^(\d{4})(\d{3})(\d{2})(\d{2})", filename)
    if not match:
        return "Hora desc."
    year, doy, hour, minute = (int(x) for x in match.groups())
    try:
        dt_utc = datetime.strptime(f"{year}{doy:03d}{hour:02d}{minute:02d}", "%Y%j%H%M").replace(
            tzinfo=timezone.utc
        )
        return dt_utc.astimezone(ARG_TZ).strftime("%d/%m %H:%M ART")
    except ValueError:
        return f"{year}-{doy:03d} {hour:02d}:{minute:02d}"


def choose_fd_resolution(resolutions: list[str], quality: str) -> str:
    parsed = sorted(
        ((int(r.split("x")[0]), int(r.split("x")[1]), r) for r in resolutions),
        key=lambda t: t[0] * t[1],
    )
    if quality == "fast":
        mid = [t for t in parsed if 1500 <= t[0] <= 2400]
        return mid[0][2] if mid else parsed[0][2]
    hi = [t for t in parsed if 4000 <= t[0] <= 6000]
    return hi[-1][2] if hi else parsed[-1][2]


def get_out_width(quality: str) -> int:
    return 1280 if quality == "high" else 960


def get_reprojection_lut(src_w: int, src_h: int, out_w: int) -> tuple:
    key = (src_w, src_h, out_w)
    with _lut_lock:
        if key in _lut_cache:
            return _lut_cache[key]

        _lut_cache.clear()

        my_s = math.log(math.tan(math.pi / 4.0 + math.radians(LAT_SOUTH) / 2.0))
        my_n = math.log(math.tan(math.pi / 4.0 + math.radians(LAT_NORTH) / 2.0))
        mx_w = math.radians(LON_WEST)
        mx_e = math.radians(LON_EAST)
        out_h = int(round(out_w * (my_n - my_s) / (mx_e - mx_w)))

        lons = np.linspace(mx_w, mx_e, out_w, endpoint=False, dtype=np.float64) + (mx_e - mx_w) / (2.0 * out_w)
        mys = np.linspace(my_n, my_s, out_h, endpoint=False, dtype=np.float64) - (my_n - my_s) / (2.0 * out_h)
        lats = 2.0 * np.arctan(np.exp(mys)) - math.pi / 2.0

        lon_grid, lat_grid = np.meshgrid(lons, lats)

        r_ratio_sq = (R_POL * R_POL) / (R_EQ * R_EQ)
        phi_c = np.arctan(r_ratio_sq * np.tan(lat_grid))
        cos_pc = np.cos(phi_c)
        sin_pc = np.sin(phi_c)
        r_c = R_POL / np.sqrt(1.0 - E2 * cos_pc * cos_pc)

        dlon = lon_grid - math.radians(SAT_LON_DEG)
        sx = H_TOTAL - r_c * cos_pc * np.cos(dlon)
        sy = -r_c * cos_pc * np.sin(dlon)
        sz = r_c * sin_pc

        visible = (H_TOTAL * (H_TOTAL - sx)) >= (R_EQ * R_EQ)
        rs = np.sqrt(sx * sx + sy * sy + sz * sz)
        scan_x = np.arcsin(np.clip(-sy / rs, -1.0, 1.0))
        scan_y = np.arctan(sz / sx)

        src_x = (scan_x + MAX_RAD) / (2.0 * MAX_RAD) * (src_w - 1)
        src_y = (MAX_RAD - scan_y) / (2.0 * MAX_RAD) * (src_h - 1)

        in_bounds = visible & (src_x >= 0.0) & (src_x <= src_w - 1.0) & (src_y >= 0.0) & (src_y <= src_h - 1.0)

        sx_c = np.clip(src_x, 0.0, src_w - 1.0001)
        sy_c = np.clip(src_y, 0.0, src_h - 1.0001)

        x0_f = np.floor(sx_c)
        y0_f = np.floor(sy_c)
        x0 = x0_f.astype(np.int32)
        y0 = y0_f.astype(np.int32)

        x_min = int(x0[in_bounds].min())
        x_max = int(x0[in_bounds].max())
        y_min = int(y0[in_bounds].min())
        y_max = int(y0[in_bounds].max())

        x_end = min(src_w, x_max + 2)
        y_end = min(src_h, y_max + 2)
        crop_w = x_end - x_min
        crop_h = y_end - y_min

        x0_u16 = np.clip(x0 - x_min, 0, crop_w - 1).astype(np.uint16)
        y0_u16 = np.clip(y0 - y_min, 0, crop_h - 1).astype(np.uint16)
        wx = (sx_c - x0_f).astype(np.float32)[..., None]
        wy = (sy_c - y0_f).astype(np.float32)[..., None]

        lut = (x_min, y_min, x_end, y_end, x0_u16, y0_u16, wx, wy, in_bounds)
        _lut_cache[key] = lut
        return lut


def reproject_fd_to_mercator_jpg(raw_bytes: bytes, dest_path: Path, out_w: int) -> None:
    with _warp_lock:
        with Image.open(BytesIO(raw_bytes)) as im:
            src_w, src_h = im.size
            x_min, y_min, x_end, y_end, x0, y0, wx, wy, in_bounds = get_reprojection_lut(
                src_w, src_h, out_w
            )
            crop_im = im.crop((x_min, y_min, x_end, y_end)).convert("RGB")
            crop = np.asarray(crop_im, dtype=np.uint8)
            crop_im.close()
        del raw_bytes

        crop_h, crop_w, _ = crop.shape
        out_h = x0.shape[0]
        out = np.empty((out_h, out_w, 3), dtype=np.uint8)

        chunk = 160
        for r0 in range(0, out_h, chunk):
            r1 = min(out_h, r0 + chunk)
            cx0 = x0[r0:r1].astype(np.int32)
            cy0 = y0[r0:r1].astype(np.int32)
            cx1 = np.minimum(cx0 + 1, crop_w - 1)
            cy1 = np.minimum(cy0 + 1, crop_h - 1)
            cwx = wx[r0:r1]
            cwy = wy[r0:r1]
            cmask = in_bounds[r0:r1]

            w00 = (1.0 - cwx) * (1.0 - cwy)
            w10 = cwx * (1.0 - cwy)
            w01 = (1.0 - cwx) * cwy
            w11 = cwx * cwy

            acc = crop[cy0, cx0].astype(np.float32)
            acc *= w00
            acc += crop[cy0, cx1].astype(np.float32) * w10
            acc += crop[cy1, cx0].astype(np.float32) * w01
            acc += crop[cy1, cx1].astype(np.float32) * w11
            acc[~cmask] = 0.0
            np.clip(acc, 0, 255, out=acc)
            out[r0:r1] = acc.astype(np.uint8)

        del crop
        tmp = dest_path.with_suffix(".tmp")
        Image.fromarray(out, mode="RGB").save(str(tmp), format="JPEG", quality=90)
        tmp.replace(dest_path)
        del out


def write_json_atomic(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def read_json_safe(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def list_cached_frames(cache_dir: Path, cache_key: str, http_base: str, frame_count: int) -> list[dict]:
    if not cache_dir.exists():
        return []
    files = sorted(p for p in cache_dir.glob("*.jpg") if p.stat().st_size > 0)
    selected = files[-frame_count:]
    return [
        {
            "filename": p.name,
            "url": f"{http_base}/{cache_key}/{p.name}",
            "label": parse_local_time(p.name),
        }
        for p in selected
    ]


# ---------------------------------------------------------------------------
# Interfaz HTML + Temas dinámicos + Caché LRU de cuadros + Alertas + Rápida
# ---------------------------------------------------------------------------
WIDGET_HTML = r"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" />
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<script src="qrc:///qtwebchannel/qwebchannel.js"></script>
<style>
  :root {
    --accent: #1f6feb;
    --accent-hover: #388bfd;
    --accent-light: #79c0ff;
    --accent-fg: #ffffff;
    --accent-border: rgba(121, 192, 255, 0.72);
    --accent-soft: rgba(31, 111, 235, 0.24);
    --bg-surface: rgba(14, 19, 27, 0.96);
    --bg-pill: rgba(13, 17, 23, 0.88);
    --bg-control: rgba(255, 255, 255, 0.09);
    --bg-control-hover: rgba(255, 255, 255, 0.19);
    --bg-input: rgba(0, 0, 0, 0.42);
    --text-main: #e6edf3;
    --text-muted: rgba(230, 237, 243, 0.72);
    --border-subtle: rgba(255, 255, 255, 0.18);
    --border-strong: rgba(255, 255, 255, 0.24);
    --sep-color: rgba(255, 255, 255, 0.12);
    --scroll-thumb: rgba(255, 255, 255, 0.26);
    --danger-bg: rgba(190, 48, 48, 0.95);
    --danger-border: rgba(255, 140, 140, 0.65);
  }

  * { box-sizing: border-box; user-select: none; }
  html, body {
    margin: 0; padding: 0;
    width: 100%; height: 100%;
    overflow: hidden;
    background: #0d131a;
    font-family: "Segoe UI", system-ui, sans-serif;
    color: var(--text-main);
  }
  #app {
    position: relative;
    width: 100%; height: 100%;
    overflow: hidden;
    background: #0d131a;
  }
  #app.fallback-round { border-radius: 20px; }

  /* isolation: isolate evita que mix-blend-mode recompute con los menús/HUD en hover */
  #map {
    width: 100%; height: 100%;
    background: #0d131a;
    isolation: isolate;
  }
  #sat-canvas {
    position: absolute;
    top: 0; left: 0;
    pointer-events: none;
  }
  #inner-rim {
    position: absolute; inset: 0;
    box-shadow: inset 0 0 0 1px var(--border-subtle);
    pointer-events: none;
    z-index: 1150;
  }
  #app.native-round #inner-rim { border-radius: 8px; }
  #app.fallback-round #inner-rim { border-radius: 20px; }

  .leaflet-control-attribution {
    background: var(--bg-pill) !important;
    color: var(--text-muted) !important;
    font-size: 9px !important;
    border-radius: 8px 0 0 0;
    padding: 1px 6px !important;
    margin-right: 22px !important;
    opacity: 0;
    transition: opacity 0.08s linear;
  }
  #app:hover .leaflet-control-attribution { opacity: 1; }
  .leaflet-control-attribution a { color: var(--accent-light) !important; }

  #hud-top {
    position: absolute; top: 10px; left: 10px; right: 92px;
    z-index: 1050;
    display: flex; flex-direction: column; gap: 5px;
    pointer-events: none;
    contain: layout style;
  }
  .hud-pill {
    display: inline-flex; align-items: center; gap: 7px;
    background: var(--bg-pill);
    border: 1px solid var(--border-subtle);
    border-radius: 999px;
    padding: 4px 10px;
    font-size: 11.5px;
    width: fit-content;
    max-width: 100%;
    white-space: nowrap;
    overflow: hidden;
  }
  #hud-main-pill {
    opacity: 0;
    transition: opacity 0.08s linear;
  }
  #app:hover #hud-main-pill,
  #app.menu-open #hud-main-pill { opacity: 1; }
  #hud-band { font-weight: 700; color: var(--accent-light); }
  #hud-time { color: var(--text-main); font-variant-numeric: tabular-nums; }
  #hud-frame { color: var(--text-muted); font-variant-numeric: tabular-nums; font-size: 10.5px; }

  #hud-status {
    display: none;
    background: var(--accent);
    border-color: var(--accent-border);
    color: var(--accent-fg);
    font-size: 10.5px;
    padding: 2px 9px;
    text-overflow: ellipsis;
  }
  #hud-status.visible { display: inline-flex; }
  #hud-status.error { background: var(--danger-bg); border-color: var(--danger-border); color: #fff; }

  /* Pastilla de clima + indicador de alertas */
  #hud-weather-pill {
    position: absolute;
    left: 10px;
    bottom: 10px;
    z-index: 1060;
    display: inline-flex;
    align-items: center;
    gap: 5px;
    background: var(--bg-pill);
    border: 1px solid var(--border-subtle);
    border-radius: 999px;
    padding: 3px 10px;
    font-size: 11px;
    max-width: calc(100% - 36px);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    cursor: pointer;
    pointer-events: auto;
    transition: bottom 0.09s linear, opacity 0.08s linear;
  }
  #hud-weather-pill:hover { border-color: var(--accent-border); }
  #app:hover #hud-weather-pill,
  #app.alerts-open #hud-weather-pill { bottom: 52px; }
  #app.menu-open #hud-weather-pill { opacity: 0; pointer-events: none; }
  #w-temp { font-weight: 700; color: var(--accent-light); font-variant-numeric: tabular-nums; }
  #w-sep { color: var(--text-muted); opacity: 0.65; }
  #w-desc { color: var(--text-main); overflow: hidden; text-overflow: ellipsis; }
  #w-alert-badge {
    display: none;
    align-items: center;
    gap: 3px;
    margin-left: 3px;
    padding: 0 5px;
    height: 15px;
    border-radius: 999px;
    font-size: 9.5px;
    font-weight: 700;
    color: #0b0f14;
    background: #eab308;
    flex-shrink: 0;
  }
  #w-alert-badge.visible { display: inline-flex; }

  /* Panel desplegable de clima y alertas meteorológicas */
  #weather-popover {
    display: none;
    position: absolute;
    left: 10px;
    bottom: 82px;
    width: min(330px, calc(100% - 20px));
    max-height: calc(100% - 128px);
    z-index: 1280;
    background: var(--bg-surface);
    border: 1px solid var(--border-strong);
    border-radius: 14px;
    padding: 9px 10px;
    flex-direction: column;
    gap: 7px;
    overflow: hidden;
    contain: layout style;
  }
  #weather-popover.open { display: flex; }
  .wp-header {
    display: flex; align-items: center; justify-content: space-between; gap: 6px;
  }
  .wp-title-wrap { min-width: 0; }
  .wp-loc {
    font-size: 11.5px; font-weight: 700; color: var(--text-main);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .wp-sub {
    font-size: 10.5px; color: var(--text-muted);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .wp-actions { display: flex; align-items: center; gap: 4px; flex-shrink: 0; }
  .wp-alerts-list {
    overflow-y: auto;
    display: flex;
    flex-direction: column;
    gap: 6px;
    padding-right: 2px;
    min-height: 0;
  }
  .alert-empty {
    font-size: 11px; color: var(--text-muted);
    background: var(--bg-control);
    border: 1px solid var(--sep-color);
    border-radius: 10px;
    padding: 7px 9px;
  }
  .alert-card {
    background: var(--bg-control);
    border: 1px solid var(--border-subtle);
    border-left: 3px solid #eab308;
    border-radius: 9px;
    padding: 6px 8px;
    display: flex;
    flex-direction: column;
    gap: 3px;
  }
  .alert-head {
    display: flex; align-items: center; justify-content: space-between; gap: 6px;
  }
  .alert-event { font-size: 11px; font-weight: 700; color: var(--text-main); }
  .alert-level {
    font-size: 9.5px; font-weight: 700;
    padding: 1px 6px; border-radius: 999px;
    color: #0b0f14; flex-shrink: 0;
  }
  .alert-meta { font-size: 9.8px; color: var(--accent-light); }
  .alert-body { font-size: 10.2px; color: var(--text-main); line-height: 1.32; opacity: 0.92; user-select: text; }
  .alert-instr { font-size: 9.8px; color: var(--text-muted); line-height: 1.28; user-select: text; }
  .wp-source {
    font-size: 9.5px; color: var(--text-muted);
    display: flex; justify-content: space-between; align-items: center; gap: 6px;
    flex-shrink: 0;
  }
  .ext-link {
    color: var(--accent-light);
    cursor: pointer;
    text-decoration: underline;
    font-size: 10.5px;
  }

  #fab-area {
    position: absolute; top: 10px; left: 10px; right: 10px; bottom: 54px;
    z-index: 1300;
    display: flex; flex-direction: column; align-items: flex-end;
    pointer-events: none;
    contain: layout style;
  }
  .fab-top-row {
    display: flex; align-items: center; gap: 6px;
    flex-shrink: 0;
    opacity: 0;
    pointer-events: none;
    transition: opacity 0.08s linear;
  }
  #app:hover .fab-top-row,
  #app.menu-open .fab-top-row {
    opacity: 1;
    pointer-events: auto;
  }
  .icon-btn {
    width: 34px; height: 34px;
    border-radius: 50%;
    border: 1px solid var(--border-strong);
    background: var(--bg-surface);
    color: var(--text-main);
    font-size: 15px;
    cursor: pointer;
    display: grid; place-items: center;
    touch-action: none;
  }
  .icon-btn:hover { background: var(--accent-soft); border-color: var(--accent-border); }
  #btn-settings.active { background: var(--accent); border-color: var(--accent-border); color: var(--accent-fg); }
  #btn-move { cursor: grab; font-size: 14px; }
  #btn-move:active { cursor: grabbing; }

  #menu-workspace {
    width: 100%;
    display: flex;
    flex-direction: row;
    align-items: flex-start;
    justify-content: flex-end;
    gap: 8px;
    margin-top: 7px;
    flex: 1;
    min-height: 0;
    pointer-events: none;
  }

  #submenu-dock {
    display: none;
    pointer-events: auto;
    flex: 0 1 290px;
    min-width: 0;
    max-width: 100%;
    max-height: 100%;
    overflow-y: auto;
    overflow-x: hidden;
    background: var(--bg-surface);
    border: 1px solid var(--border-strong);
    border-radius: 14px;
    padding: 8px 9px;
    z-index: 1320;
    contain: layout style;
  }
  #submenu-dock.open { display: block; }

  #cascade-menu {
    display: none;
    flex-direction: column;
    align-items: flex-end;
    gap: 5px;
    flex: 0 0 auto;
    max-width: 44%;
    max-height: 100%;
    overflow-y: auto;
    overflow-x: hidden;
    padding-right: 2px;
    pointer-events: auto;
    z-index: 1310;
  }
  #cascade-menu.open { display: flex; }

  #submenu-dock::-webkit-scrollbar,
  #cascade-menu::-webkit-scrollbar,
  .wp-alerts-list::-webkit-scrollbar { width: 5px; height: 5px; }
  #submenu-dock::-webkit-scrollbar-track,
  #cascade-menu::-webkit-scrollbar-track,
  .wp-alerts-list::-webkit-scrollbar-track { background: transparent; }
  #submenu-dock::-webkit-scrollbar-thumb,
  #cascade-menu::-webkit-scrollbar-thumb,
  .wp-alerts-list::-webkit-scrollbar-thumb {
    background: var(--scroll-thumb);
    border-radius: 999px;
  }
  #submenu-dock::-webkit-scrollbar-thumb:hover,
  #cascade-menu::-webkit-scrollbar-thumb:hover,
  .wp-alerts-list::-webkit-scrollbar-thumb:hover { background: var(--accent-border); }

  .sub-panel { display: none; width: 100%; min-width: 0; }
  .sub-panel.open { display: flex; flex-wrap: wrap; align-items: center; gap: 5px; }
  .sub-panel.col.open { flex-direction: column; flex-wrap: nowrap; align-items: stretch; gap: 6px; }

  .menu-pill {
    display: inline-flex; align-items: center; gap: 6px;
    height: 28px; padding: 0 11px;
    border-radius: 999px;
    border: 1px solid var(--border-subtle);
    background: var(--bg-surface);
    color: var(--text-main);
    font-size: 11.5px;
    cursor: pointer;
    white-space: nowrap;
    pointer-events: auto;
    flex-shrink: 0;
  }
  .menu-pill:hover, .menu-pill.active {
    background: var(--accent);
    border-color: var(--accent-border);
    color: var(--accent-fg);
  }
  .menu-pill.danger:hover { background: var(--danger-bg); border-color: var(--danger-border); color: #fff; }

  .chip-row { display: flex; flex-wrap: wrap; gap: 4px; }
  .chip {
    padding: 3px 8px;
    border-radius: 9px;
    border: 1px solid var(--border-subtle);
    background: var(--bg-control);
    color: var(--text-main);
    font-size: 11px;
    cursor: pointer;
  }
  .chip:hover { background: var(--bg-control-hover); }
  .chip.selected {
    background: var(--accent);
    border-color: var(--accent-border);
    color: var(--accent-fg);
    font-weight: 600;
  }
  .mini-input {
    width: 48px; padding: 3px 5px;
    border-radius: 7px;
    border: 1px solid var(--border-strong);
    background: var(--bg-input);
    color: var(--text-main); font-size: 11px; text-align: center;
    user-select: text;
  }
  .text-input {
    flex: 1; min-width: 72px;
    padding: 4px 7px;
    border-radius: 7px;
    border: 1px solid var(--border-strong);
    background: var(--bg-input);
    color: var(--text-main); font-size: 11px;
    user-select: text;
  }
  .text-input::placeholder { color: var(--text-muted); opacity: 0.7; }
  .sep-line { height: 1px; background: var(--sep-color); margin: 1px 0; }
  .slider-row {
    display: flex; align-items: center; justify-content: space-between; gap: 6px;
    font-size: 11px; color: var(--text-main); min-width: 0;
  }
  .slider-row > span:first-child { flex-shrink: 0; }
  .slider-row input[type="range"] { flex: 1; min-width: 50px; accent-color: var(--accent-hover); cursor: pointer; }
  .val-badge { width: 32px; flex-shrink: 0; text-align: right; font-variant-numeric: tabular-nums; font-size: 10.5px; color: var(--accent-light); }
  .zoom-ctrl { display: flex; align-items: center; gap: 4px; flex: 1; min-width: 0; }
  .zoom-btn {
    width: 20px; height: 20px; padding: 0; border-radius: 6px; flex-shrink: 0;
    border: 1px solid var(--border-subtle);
    background: var(--bg-control);
    color: var(--text-main); font-size: 12px; line-height: 1; cursor: pointer;
    display: grid; place-items: center;
  }
  .zoom-btn:hover { background: var(--accent); color: var(--accent-fg); }
  .align-row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 4px; font-size: 11px; }
  .align-btns { display: flex; align-items: center; gap: 3px; }
  .nudge {
    min-width: 22px; height: 21px; padding: 0 3px; border-radius: 6px;
    border: 1px solid var(--border-subtle);
    background: var(--bg-control);
    color: var(--text-main); cursor: pointer; font-size: 10px;
  }
  .nudge:hover { background: var(--accent); color: var(--accent-fg); }
  .coord-val { width: 44px; text-align: center; font-variant-numeric: tabular-nums; font-size: 10px; color: var(--accent-light); }
  .weather-info { font-size: 10.5px; color: var(--text-muted); line-height: 1.3; }
  .weather-msg { font-size: 10px; color: var(--accent-light); min-height: 12px; }
  .weather-msg.error { color: #ff8b8b; }

  /* Selector de tema y créditos */
  .color-row {
    display: flex; align-items: center; justify-content: space-between; gap: 6px;
    font-size: 11px; color: var(--text-main);
  }
  .color-ctrl { display: flex; align-items: center; gap: 5px; }
  .color-swatch-btn {
    width: 26px; height: 22px;
    border-radius: 6px;
    border: 1px solid var(--border-strong);
    cursor: pointer;
    padding: 0;
  }
  .hex-input {
    width: 68px;
    padding: 2px 5px;
    border-radius: 6px;
    border: 1px solid var(--border-subtle);
    background: var(--bg-input);
    color: var(--text-main);
    font-size: 10.5px;
    font-family: ui-monospace, Consolas, monospace;
    text-align: center;
    user-select: text;
  }
  .preset-dots { display: flex; align-items: center; gap: 5px; flex-wrap: wrap; }
  .preset-dot {
    width: 20px; height: 20px; border-radius: 50%;
    border: 1px solid var(--border-strong);
    cursor: pointer; padding: 0;
  }
  .preset-dot:hover { border-color: var(--accent-light); }
  .credits-box {
    font-size: 10.5px; color: var(--text-muted);
    display: flex; align-items: center; justify-content: space-between; gap: 6px;
  }

  #player-bar {
    position: absolute; bottom: 10px; left: 10px; right: 28px;
    z-index: 1200;
    display: flex; align-items: center; gap: 6px;
    padding: 5px 9px;
    border-radius: 999px;
    background: var(--bg-pill);
    border: 1px solid var(--border-subtle);
    opacity: 0;
    pointer-events: none;
    transition: opacity 0.08s linear;
    contain: layout style;
  }
  #app:hover #player-bar,
  #app.menu-open #player-bar,
  #app.alerts-open #player-bar { opacity: 1; pointer-events: auto; }
  .nav-btn {
    width: 22px; height: 22px; border-radius: 50%;
    border: 1px solid var(--border-subtle);
    background: var(--bg-control);
    color: var(--text-main); cursor: pointer;
    display: grid; place-items: center; flex-shrink: 0; padding: 0;
  }
  .nav-btn:hover { background: var(--accent); border-color: var(--accent-border); color: var(--accent-fg); }
  #btn-play {
    width: 24px; height: 24px; border-radius: 50%; border: none;
    background: var(--accent); color: var(--accent-fg); cursor: pointer;
    display: grid; place-items: center; flex-shrink: 0; padding: 0;
  }
  #btn-play:hover { background: var(--accent-hover); }
  #scrubber { flex: 1; accent-color: var(--accent-hover); cursor: pointer; height: 4px; min-width: 48px; }
  .quick-op-wrap {
    display: flex; align-items: center; gap: 4px; padding-left: 7px;
    border-left: 1px solid var(--sep-color);
    font-size: 10.5px; color: var(--text-muted); flex-shrink: 0;
  }
  #quick-opacity { width: 62px; accent-color: var(--accent-light); cursor: pointer; height: 4px; }
  #quick-opacity-val { width: 30px; text-align: right; font-variant-numeric: tabular-nums; color: var(--accent-light); }

  #resize-grip {
    position: absolute; right: 4px; bottom: 4px; width: 16px; height: 16px;
    z-index: 1250; cursor: nwse-resize; opacity: 0; transition: opacity 0.08s linear;
    touch-action: none;
    background: linear-gradient(135deg, transparent 45%, rgba(255,255,255,0.5) 46%, rgba(255,255,255,0.5) 58%, transparent 59%, transparent 72%, rgba(255,255,255,0.5) 73%, rgba(255,255,255,0.5) 84%, transparent 85%);
  }
  #app:hover #resize-grip { opacity: 0.9; }

  @media (max-width: 520px) {
    #hud-main-pill { font-size: 10.5px; padding: 3px 8px; gap: 5px; }
    #menu-workspace { gap: 6px; }
    #submenu-dock { padding: 6px 7px; border-radius: 12px; }
    #cascade-menu { gap: 4px; }
    .menu-pill { height: 24px; padding: 0 8px; font-size: 10.2px; gap: 4px; }
    .chip { padding: 2px 6px; font-size: 10px; }
    .slider-row, .color-row { font-size: 10.3px; gap: 4px; }
    .val-badge { width: 29px; font-size: 10px; }
    #quick-opacity { width: 46px; }
    #quick-opacity-val { width: 28px; font-size: 10px; }
    #weather-popover { bottom: 80px; max-height: calc(100% - 122px); }
  }
</style>
</head>
<body>
<div id="app">
  <div id="map"></div>
  <div id="inner-rim"></div>

  <div id="hud-top">
    <div id="hud-main-pill" class="hud-pill">
      <span id="hud-band">IR · B13</span>
      <span id="hud-time">Cargando...</span>
      <span id="hud-frame">0/0</span>
    </div>
    <div id="hud-status" class="hud-pill"></div>
  </div>

  <div id="hud-weather-pill" title="Clic para ver clima y alertas meteorológicas">
    <span id="w-temp">--°C</span>
    <span id="w-sep">·</span>
    <span id="w-desc">Cargando</span>
    <span id="w-alert-badge"></span>
  </div>

  <div id="weather-popover">
    <div class="wp-header">
      <div class="wp-title-wrap">
        <div class="wp-loc" id="wp-loc">Ubicación local</div>
        <div class="wp-sub" id="wp-sub">Consultando clima y alertas...</div>
      </div>
      <div class="wp-actions">
        <button id="wp-btn-change" class="chip" title="Cambiar ubicación">Cambiar</button>
        <button id="wp-btn-refresh" class="chip" title="Actualizar ahora">↻</button>
        <button id="wp-btn-close" class="chip" title="Cerrar">✕</button>
      </div>
    </div>
    <div class="sep-line"></div>
    <div class="wp-alerts-list" id="wp-alerts-list">
      <div class="alert-empty">Buscando alertas vigentes...</div>
    </div>
    <div class="wp-source">
      <span id="wp-source-label">Fuente: Open-Meteo / SMN</span>
      <span id="wp-smn-link" class="ext-link" style="display:none;">SMN Alertas</span>
    </div>
  </div>

  <div id="fab-area">
    <div class="fab-top-row">
      <button id="btn-move" class="icon-btn" title="Arrastrar widget (o clic derecho y arrastrar)">✥</button>
      <button id="btn-settings" class="icon-btn" title="Menú">⚙</button>
    </div>

    <div id="menu-workspace">
      <div id="submenu-dock">
        <div class="sub-panel col" id="sub-band">
          <div class="chip-row">
            <button class="chip" data-band="13">IR B13</button>
            <button class="chip" data-band="08">VA Alto B08</button>
            <button class="chip" data-band="09">VA Medio B09</button>
            <button class="chip" data-band="10">VA Bajo B10</button>
          </div>
          <div class="slider-row" style="flex-wrap:wrap;">
            <span>Calidad</span>
            <div style="display:flex; gap:4px;">
              <button class="chip" data-quality="high">Alta (5424)</button>
              <button class="chip" data-quality="fast">Rápida (1808)</button>
            </div>
          </div>
        </div>

        <div class="sub-panel" id="sub-frames">
          <button class="chip" data-frames="6">6</button>
          <button class="chip" data-frames="12">12</button>
          <button class="chip" data-frames="24">24</button>
          <button class="chip" data-frames="36">36</button>
          <input id="custom-frames" class="mini-input" type="number" min="2" max="48" placeholder="N" />
          <button id="apply-frames" class="chip">OK</button>
        </div>

        <div class="sub-panel" id="sub-refresh">
          <button class="chip" data-refresh="10">10m</button>
          <button class="chip" data-refresh="15">15m</button>
          <button class="chip" data-refresh="30">30m</button>
          <button class="chip" data-refresh="60">60m</button>
          <input id="custom-refresh" class="mini-input" type="number" min="5" max="240" placeholder="min" />
          <button id="apply-refresh" class="chip">OK</button>
        </div>

        <div class="sub-panel col" id="sub-map">
          <div class="chip-row">
            <button class="chip" data-base="esri_streets">Calles</button>
            <button class="chip" data-base="esri_dark">Oscuro</button>
            <button class="chip" data-base="esri_satellite">Satélite</button>
            <button class="chip" data-base="argenmap">IGN</button>
            <button class="chip" data-base="argenmap_dark">IGN Osc.</button>
          </div>
          <div class="slider-row">
            <span>Opacidad</span>
            <input id="opacity-slider" type="range" min="0" max="1" step="0.05" />
            <span id="opacity-val" class="val-badge">90%</span>
          </div>
          <div class="slider-row">
            <span>Zoom</span>
            <div class="zoom-ctrl">
              <button id="btn-zoom-out" class="zoom-btn" title="Alejar 0.1">−</button>
              <input id="zoom-slider" type="range" min="3" max="14" step="0.1" />
              <button id="btn-zoom-in" class="zoom-btn" title="Acercar 0.1">+</button>
            </div>
            <span id="zoom-val" class="val-badge">5.0</span>
          </div>
          <div class="slider-row">
            <span>Mezcla</span>
            <div style="display:flex; gap:4px;">
              <button class="chip" data-blend="normal">Normal</button>
              <button class="chip" data-blend="screen">Pantalla</button>
            </div>
          </div>
          <div class="slider-row">
            <span>Etiquetas</span>
            <button id="btn-labels-top" class="chip">Sí</button>
          </div>
          <div class="sep-line"></div>
          <div class="slider-row" title="Quita el fondo gris/negro para dejar solo nubes">
            <span>Quitar fondo</span>
            <button id="btn-auto-trans" class="chip">Sí</button>
          </div>
          <div class="slider-row" id="row-cut">
            <span>Corte</span>
            <input id="cut-slider" type="range" min="20" max="220" step="2" />
            <span id="cut-val" class="val-badge">90</span>
          </div>
          <div class="slider-row" id="row-feather">
            <span>Suavizado</span>
            <input id="feather-slider" type="range" min="10" max="90" step="2" />
            <span id="feather-val" class="val-badge">50</span>
          </div>
        </div>

        <div class="sub-panel col" id="sub-align">
          <div class="align-row">
            <span>Lat</span>
            <div class="align-btns">
              <button class="nudge" data-k="lat" data-d="-0.1">−.1</button>
              <button class="nudge" data-k="lat" data-d="-0.02">−.02</button>
              <span id="val-lat" class="coord-val">0.00°</span>
              <button class="nudge" data-k="lat" data-d="0.02">+.02</button>
              <button class="nudge" data-k="lat" data-d="0.1">+.1</button>
            </div>
          </div>
          <div class="align-row">
            <span>Lon</span>
            <div class="align-btns">
              <button class="nudge" data-k="lon" data-d="-0.1">−.1</button>
              <button class="nudge" data-k="lon" data-d="-0.02">−.02</button>
              <span id="val-lon" class="coord-val">+0.26°</span>
              <button class="nudge" data-k="lon" data-d="0.02">+.02</button>
              <button class="nudge" data-k="lon" data-d="0.1">+.1</button>
            </div>
          </div>
          <div class="chip-row" style="justify-content:space-between;">
            <button id="btn-cal-align" class="chip">Calibrado (+0.26°)</button>
            <button id="btn-reset-align" class="chip">0.00°</button>
          </div>
        </div>

        <div class="sub-panel col" id="sub-weather">
          <div class="weather-info" id="weather-current-label">Ubicación: Automática</div>
          <div style="display:flex; gap:4px; align-items:center;">
            <input id="weather-city-input" class="text-input" type="text" placeholder="Ciudad o lugar..." />
            <button id="btn-weather-search" class="chip">OK</button>
          </div>
          <div class="chip-row" style="justify-content:space-between;">
            <button id="btn-weather-auto" class="chip">Usar local (Auto)</button>
            <button id="btn-weather-refresh" class="chip">↻</button>
          </div>
          <div class="weather-msg" id="weather-msg"></div>
        </div>

        <div class="sub-panel col" id="sub-settings">
          <div class="color-row">
            <span>Color acento</span>
            <div class="color-ctrl">
              <input id="hex-accent" class="hex-input" type="text" maxlength="7" />
              <button id="pick-accent" class="color-swatch-btn" title="Elegir color de acento"></button>
            </div>
          </div>
          <div class="color-row">
            <span>Color paneles</span>
            <div class="color-ctrl">
              <input id="hex-surface" class="hex-input" type="text" maxlength="7" />
              <button id="pick-surface" class="color-swatch-btn" title="Elegir color de paneles"></button>
            </div>
          </div>
          <div class="preset-dots">
            <button class="preset-dot" data-preset="#1f6feb|#0e131b" style="background:#1f6feb" title="Azul clásico"></button>
            <button class="preset-dot" data-preset="#0ea5e9|#0a151c" style="background:#0ea5e9" title="Cian"></button>
            <button class="preset-dot" data-preset="#60ed24|#0b120c" style="background:#60ed24" title="Verde neón"></button>
            <button class="preset-dot" data-preset="#8000ff|#120d1a" style="background:#8000ff" title="Violeta"></button>
            <button class="preset-dot" data-preset="#f59e0b|#17120a" style="background:#f59e0b" title="Ámbar"></button>
            <button class="preset-dot" data-preset="#ef4444|#180d10" style="background:#ef4444" title="Rojo"></button>
            <button id="btn-theme-reset" class="chip" style="margin-left:auto;">Restablecer</button>
          </div>
          <div class="sep-line"></div>
          <div class="slider-row">
            <span>Iniciar con el sistema</span>
            <button id="btn-autostart" class="chip">No</button>
          </div>
          <div class="weather-msg" id="settings-msg"></div>
          <div class="sep-line"></div>
          <div class="credits-box">
            <span>Créditos:</span>
            <span id="link-github" class="ext-link">crysuchi en GitHub</span>
          </div>
        </div>
      </div>

      <div id="cascade-menu">
        <button class="menu-pill" data-sub="sub-band">🛰 Satélite</button>
        <button class="menu-pill" data-sub="sub-frames">🎞 Imágenes</button>
        <button class="menu-pill" data-sub="sub-refresh">⏱ Actualizar</button>
        <button class="menu-pill" data-sub="sub-map">🗺 Mapa</button>
        <button class="menu-pill" data-sub="sub-weather">🌦 Clima</button>
        <button class="menu-pill" data-sub="sub-align">🎯 Ajuste</button>
        <button class="menu-pill" data-sub="sub-settings">🎨 Ajustes</button>
        <button id="btn-refresh-now" class="menu-pill">↻ Recargar</button>
        <button id="btn-pin" class="menu-pill">📌 Fijado</button>
        <button id="btn-close" class="menu-pill danger">✕ Cerrar</button>
      </div>
    </div>
  </div>

  <div id="player-bar">
    <button id="btn-prev" class="nav-btn" title="Imagen anterior">
      <svg width="10" height="10" viewBox="0 0 12 12" fill="currentColor">
        <rect x="1.5" y="2" width="1.6" height="8" rx="0.6"/>
        <path d="M10 2.2v7.6a.4.4 0 0 1-.63.33L4.1 6.33a.4.4 0 0 1 0-.66l5.27-3.8A.4.4 0 0 1 10 2.2z"/>
      </svg>
    </button>
    <button id="btn-play" title="Reproducir / Pausar">
      <svg id="icon-play" width="10" height="10" viewBox="0 0 12 12" fill="currentColor">
        <rect x="2.2" y="1.8" width="2.7" height="8.4" rx="0.7"/>
        <rect x="7.1" y="1.8" width="2.7" height="8.4" rx="0.7"/>
      </svg>
    </button>
    <button id="btn-next" class="nav-btn" title="Imagen siguiente">
      <svg width="10" height="10" viewBox="0 0 12 12" fill="currentColor">
        <rect x="8.9" y="2" width="1.6" height="8" rx="0.6"/>
        <path d="M2 2.2v7.6a.4.4 0 0 0 .63.33L7.9 6.33a.4.4 0 0 0 0-.66L2.63 1.87A.4.4 0 0 0 2 2.2z"/>
      </svg>
    </button>
    <input id="scrubber" type="range" min="0" max="0" value="0" />
    <div class="quick-op-wrap" title="Transparencia del satélite sobre el mapa">
      <span>👁</span>
      <input id="quick-opacity" type="range" min="0" max="1" step="0.05" />
      <span id="quick-opacity-val">90%</span>
    </div>
  </div>

  <div id="resize-grip" title="Redimensionar"></div>
</div>

<script>
const BAND_NAMES = {
  "13": "IR · B13",
  "08": "VA Alto · B08",
  "09": "VA Medio · B09",
  "10": "VA Bajo · B10",
};

const SVG_PAUSE = '<rect x="2.2" y="1.8" width="2.7" height="8.4" rx="0.7"/><rect x="7.1" y="1.8" width="2.7" height="8.4" rx="0.7"/>';
const SVG_PLAY = '<path d="M3 1.8v8.4a.5.5 0 0 0 .77.42l6.5-4.2a.5.5 0 0 0 0-.84l-6.5-4.2A.5.5 0 0 0 3 1.8z"/>';

const BASE_LAYERS = {
  esri_streets: {
    url: "https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{z}/{y}/{x}",
    maxZoom: 18,
    attr: "© Esri, Garmin, USGS | NOAA GOES-19",
    labels: "https://server.arcgisonline.com/arcgis/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}",
  },
  esri_dark: {
    url: "https://server.arcgisonline.com/arcgis/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}",
    maxZoom: 16,
    attr: "© Esri, HERE, Garmin | NOAA GOES-19",
    labels: "https://server.arcgisonline.com/arcgis/rest/services/Canvas/World_Dark_Gray_Reference/MapServer/tile/{z}/{y}/{x}",
  },
  esri_satellite: {
    url: "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
    maxZoom: 18,
    attr: "© Esri, Maxar, Earthstar | NOAA GOES-19",
    labels: "https://server.arcgisonline.com/arcgis/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}",
  },
  argenmap: {
    url: "https://wms.ign.gob.ar/geoserver/gwc/service/tms/1.0.0/capabaseargenmap@EPSG%3A3857@png/{z}/{x}/{-y}.png",
    maxZoom: 18,
    attr: "© IGN Argentina (Argenmap) | NOAA GOES-19",
    labels: "https://server.arcgisonline.com/arcgis/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}",
  },
  argenmap_dark: {
    url: "https://wms.ign.gob.ar/geoserver/gwc/service/tms/1.0.0/argenmap_oscuro@EPSG%3A3857@png/{z}/{x}/{-y}.png",
    maxZoom: 18,
    attr: "© IGN Argentina (Argenmap) | NOAA GOES-19",
    labels: "https://server.arcgisonline.com/arcgis/rest/services/Canvas/World_Dark_Gray_Reference/MapServer/tile/{z}/{y}/{x}",
  },
};

const DEFAULT_ACCENT = "#1f6feb";
const DEFAULT_SURFACE = "#0e131b";
const HEX_RE = /^#[0-9a-fA-F]{6}$/;

let bridge = null;
let map = null;
let baseLayer = null;
let labelsLayer = null;
let satCanvas = null;
let satCtx = null;
let cfg = null;
let readyForSave = false;
let saveViewTimer = null;
let saveOpacityTimer = null;
let saveTransTimer = null;
let statusClearTimer = null;
let drawQueued = false;
let prekeyTimer = null;
let isMapDragging = false;
let activeSubBtn = null;

// Estado geométrico cacheado para evitar recalcular coordenadas en cada tick
let cachedSizeX = 0;
let cachedSizeY = 0;
let cachedDpr = 1;
let cachedDrawGeom = null;

// Caché de imágenes crudas y caché LRU de cuadros ya recortados (0 ms en bucle)
const rawImgCache = new Map();
const keyedCache = new Map(); // url -> { canvas, ctx, sig }
let lastDrawable = null;

let frameData = [];
let lastUrlsKey = "";
let activeBand = "13";
let currentIdx = 0;
let playing = true;
let playTimer = null;

function hexToRgb(hex) {
  const h = HEX_RE.test(hex) ? hex : DEFAULT_ACCENT;
  return [
    parseInt(h.slice(1, 3), 16),
    parseInt(h.slice(3, 5), 16),
    parseInt(h.slice(5, 7), 16),
  ];
}

function rgbToHex(r, g, b) {
  const clamp = (v) => Math.max(0, Math.min(255, Math.round(v)));
  return "#" + [clamp(r), clamp(g), clamp(b)].map((v) => v.toString(16).padStart(2, "0")).join("");
}

function mixRgb(rgb, target, t) {
  return [
    rgb[0] + (target[0] - rgb[0]) * t,
    rgb[1] + (target[1] - rgb[1]) * t,
    rgb[2] + (target[2] - rgb[2]) * t,
  ];
}

function relLum(rgb) {
  return (0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]) / 255;
}

function applyTheme(accentHex, surfaceHex) {
  const aHex = HEX_RE.test(accentHex) ? accentHex.toLowerCase() : DEFAULT_ACCENT;
  const sHex = HEX_RE.test(surfaceHex) ? surfaceHex.toLowerCase() : DEFAULT_SURFACE;
  cfg.gui_accent = aHex;
  cfg.gui_surface = sHex;

  const aRgb = hexToRgb(aHex);
  const sRgb = hexToRgb(sHex);
  const isLightSurface = relLum(sRgb) > 0.48;
  const isBrightAccent = relLum(aRgb) > 0.52;

  const aHover = mixRgb(aRgb, [255, 255, 255], 0.16);
  const aLight = isLightSurface
    ? mixRgb(aRgb, [0, 0, 0], 0.25)
    : mixRgb(aRgb, [255, 255, 255], 0.42);
  const root = document.documentElement.style;

  root.setProperty("--accent", aHex);
  root.setProperty("--accent-hover", rgbToHex(aHover[0], aHover[1], aHover[2]));
  root.setProperty("--accent-light", rgbToHex(aLight[0], aLight[1], aLight[2]));
  root.setProperty("--accent-fg", isBrightAccent ? "#0b0f14" : "#ffffff");
  root.setProperty("--accent-border", `rgba(${Math.round(aLight[0])}, ${Math.round(aLight[1])}, ${Math.round(aLight[2])}, 0.72)`);
  root.setProperty("--accent-soft", `rgba(${aRgb[0]}, ${aRgb[1]}, ${aRgb[2]}, 0.24)`);
  root.setProperty("--bg-surface", `rgba(${sRgb[0]}, ${sRgb[1]}, ${sRgb[2]}, 0.96)`);
  root.setProperty("--bg-pill", `rgba(${sRgb[0]}, ${sRgb[1]}, ${sRgb[2]}, 0.89)`);

  if (isLightSurface) {
    root.setProperty("--text-main", "#111827");
    root.setProperty("--text-muted", "rgba(17, 24, 39, 0.72)");
    root.setProperty("--bg-control", "rgba(0, 0, 0, 0.08)");
    root.setProperty("--bg-control-hover", "rgba(0, 0, 0, 0.16)");
    root.setProperty("--bg-input", "rgba(255, 255, 255, 0.75)");
    root.setProperty("--border-subtle", "rgba(0, 0, 0, 0.18)");
    root.setProperty("--border-strong", "rgba(0, 0, 0, 0.28)");
    root.setProperty("--sep-color", "rgba(0, 0, 0, 0.12)");
    root.setProperty("--scroll-thumb", "rgba(0, 0, 0, 0.28)");
  } else {
    root.setProperty("--text-main", "#e6edf3");
    root.setProperty("--text-muted", "rgba(230, 237, 243, 0.72)");
    root.setProperty("--bg-control", "rgba(255, 255, 255, 0.09)");
    root.setProperty("--bg-control-hover", "rgba(255, 255, 255, 0.19)");
    root.setProperty("--bg-input", "rgba(0, 0, 0, 0.42)");
    root.setProperty("--border-subtle", "rgba(255, 255, 255, 0.18)");
    root.setProperty("--border-strong", "rgba(255, 255, 255, 0.24)");
    root.setProperty("--sep-color", "rgba(255, 255, 255, 0.12)");
    root.setProperty("--scroll-thumb", "rgba(255, 255, 255, 0.26)");
  }

  const pickAcc = document.getElementById("pick-accent");
  const pickSurf = document.getElementById("pick-surface");
  const hexAcc = document.getElementById("hex-accent");
  const hexSurf = document.getElementById("hex-surface");
  if (pickAcc) pickAcc.style.background = aHex;
  if (pickSurf) pickSurf.style.background = sHex;
  if (hexAcc && document.activeElement !== hexAcc) hexAcc.value = aHex;
  if (hexSurf && document.activeElement !== hexSurf) hexSurf.value = sHex;
}

function getCutForBand(band) {
  return band === "13" ? (cfg.bg_cut_ir ?? 90) : (cfg.bg_cut_wv ?? 90);
}

function getKeyedLimit() {
  return cfg.quality === "fast" ? 36 : 24;
}

function getCurrentKeySig() {
  return `${activeBand}|${getCutForBand(activeBand)}|${cfg.bg_feather ?? 50}`;
}

function setPlaying(state) {
  playing = !!state;
  const icon = document.getElementById("icon-play");
  if (icon) icon.innerHTML = playing ? SVG_PAUSE : SVG_PLAY;
}

function setBaseMap(style) {
  const spec = BASE_LAYERS[style] || BASE_LAYERS.esri_dark;
  if (baseLayer) { map.removeLayer(baseLayer); baseLayer = null; }
  if (labelsLayer) { map.removeLayer(labelsLayer); labelsLayer = null; }
  baseLayer = L.tileLayer(spec.url, {
    maxZoom: 16,
    maxNativeZoom: spec.maxZoom,
    attribution: spec.attr,
    keepBuffer: 2,
    updateWhenIdle: false,
  }).addTo(map);
  if (cfg.labels_on_top && spec.labels) {
    labelsLayer = L.tileLayer(spec.labels, {
      pane: "labelsPane",
      maxZoom: 16,
      maxNativeZoom: spec.maxZoom,
      keepBuffer: 2,
    }).addTo(map);
  }
}

function applyBlendMode() {
  const pane = map.getPane("satPane");
  pane.style.mixBlendMode = cfg.blend_mode === "screen" ? "screen" : "normal";
}

function syncZoomUI() {
  if (!map) return;
  const z = map.getZoom();
  const zClamped = Math.max(3, Math.min(14, z));
  const slider = document.getElementById("zoom-slider");
  if (slider && Math.abs(parseFloat(slider.value) - zClamped) > 0.02) {
    slider.value = zClamped.toFixed(1);
  }
  const badge = document.getElementById("zoom-val");
  if (badge) badge.textContent = z.toFixed(1);
}

function updateCanvasGeometryCache() {
  if (!map || !satCanvas) return;
  const size = map.getSize();
  const dpr = window.devicePixelRatio || 1;
  const targetW = Math.max(1, Math.round(size.x * dpr));
  const targetH = Math.max(1, Math.round(size.y * dpr));
  if (satCanvas.width !== targetW || satCanvas.height !== targetH || cachedDpr !== dpr) {
    satCanvas.width = targetW;
    satCanvas.height = targetH;
    satCanvas.style.width = size.x + "px";
    satCanvas.style.height = size.y + "px";
    cachedDpr = dpr;
    satCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }
  cachedSizeX = size.x;
  cachedSizeY = size.y;
  L.DomUtil.setPosition(satCanvas, map.containerPointToLayerPoint([0, 0]));

  const pb = cfg.proj_bounds;
  const north = pb.north + (cfg.offset_lat || 0);
  const south = pb.south + (cfg.offset_lat || 0);
  const west = pb.west + (cfg.offset_lon || 0);
  const east = pb.east + (cfg.offset_lon || 0);

  const pNW = map.latLngToContainerPoint([north, west]);
  const pSE = map.latLngToContainerPoint([south, east]);
  const dstW = pSE.x - pNW.x;
  const dstH = pSE.y - pNW.y;
  if (dstW <= 0 || dstH <= 0) {
    cachedDrawGeom = null;
    return;
  }

  const visLeft = Math.max(0, pNW.x);
  const visTop = Math.max(0, pNW.y);
  const visRight = Math.min(size.x, pSE.x);
  const visBottom = Math.min(size.y, pSE.y);
  if (visRight <= visLeft || visBottom <= visTop) {
    cachedDrawGeom = null;
    return;
  }

  cachedDrawGeom = {
    fx: (visLeft - pNW.x) / dstW,
    fy: (visTop - pNW.y) / dstH,
    fw: (visRight - visLeft) / dstW,
    fh: (visBottom - visTop) / dstH,
    dx: visLeft,
    dy: visTop,
    dw: visRight - visLeft,
    dh: visBottom - visTop,
  };
}

function keyImageIntoEntry(img, entry, band, cut, feather, sig) {
  const w = img.naturalWidth;
  const h = img.naturalHeight;
  if (entry.canvas.width !== w || entry.canvas.height !== h) {
    entry.canvas.width = w;
    entry.canvas.height = h;
    entry.ctx = entry.canvas.getContext("2d", { willReadFrequently: true });
  }
  const ctx = entry.ctx;
  ctx.clearRect(0, 0, w, h);
  ctx.drawImage(img, 0, 0);

  let imgData;
  try {
    imgData = ctx.getImageData(0, 0, w, h);
  } catch (err) {
    return false;
  }

  const d = imgData.data;
  const len = d.length;
  const isIR = band === "13";
  const f = Math.max(1, feather | 0);
  const cutInt = cut | 0;
  const cutHi = cutInt + f;

  for (let i = 0; i < len; i += 4) {
    const r = d[i];
    const g = d[i + 1];
    const b = d[i + 2];

    const mx = r > g ? (r > b ? r : b) : (g > b ? g : b);
    if (mx <= 6) {
      d[i + 3] = 0;
      continue;
    }

    const lum = (r * 77 + g * 150 + b * 29) >> 8;
    if (lum >= cutHi) {
      d[i + 3] = 255;
      continue;
    }

    let a = lum > cutInt ? (((lum - cutInt) * 255) / f) | 0 : 0;
    const mn = r < g ? (r < b ? r : b) : (g < b ? g : b);

    if (isIR) {
      const sat = mx - mn;
      if (sat >= 28) {
        a = 255;
      } else if (sat > 14) {
        const sa = (((sat - 14) * 255) / 14) | 0;
        if (sa > a) a = sa;
      }
    } else {
      const coolDiff = (b > g ? b : g) - r;
      if (coolDiff >= 26) {
        a = 255;
      } else if (coolDiff > 12) {
        const ca = (((coolDiff - 12) * 255) / 14) | 0;
        if (ca > a) a = ca;
      }
      if (a < 255 && (mx - mn) >= 35 && mx >= 170) {
        a = 255;
      }
    }
    d[i + 3] = a;
  }

  ctx.putImageData(imgData, 0, 0);
  entry.sig = sig;
  return true;
}

function getOrCreateKeyedEntry(url) {
  let entry = keyedCache.get(url);
  if (entry) {
    // Refrescar orden LRU
    keyedCache.delete(url);
    keyedCache.set(url, entry);
    return entry;
  }
  const limit = getKeyedLimit();
  while (keyedCache.size >= limit) {
    const oldestKey = keyedCache.keys().next().value;
    const oldEntry = keyedCache.get(oldestKey);
    if (oldEntry && oldEntry.canvas) {
      oldEntry.canvas.width = 0;
      oldEntry.canvas.height = 0;
    }
    keyedCache.delete(oldestKey);
  }
  const canvas = document.createElement("canvas");
  entry = { canvas, ctx: null, sig: "" };
  keyedCache.set(url, entry);
  return entry;
}

function resolveDrawableForUrl(url, allowKeyNow) {
  const raw = rawImgCache.get(url);
  if (!raw || !raw.complete || raw.naturalWidth === 0) return null;
  if (!cfg.auto_transparent) return raw;

  const sig = getCurrentKeySig();
  const cached = keyedCache.get(url);
  if (cached && cached.sig === sig && cached.canvas.width > 0) {
    return cached.canvas;
  }
  if (!allowKeyNow) return null;

  const entry = getOrCreateKeyedEntry(url);
  const ok = keyImageIntoEntry(raw, entry, activeBand, getCutForBand(activeBand), cfg.bg_feather ?? 50, sig);
  return ok ? entry.canvas : raw;
}

function schedulePrekeyNext() {
  clearTimeout(prekeyTimer);
  if (!cfg.auto_transparent || frameData.length < 2 || isMapDragging) return;
  prekeyTimer = setTimeout(() => {
    if (isMapDragging || !cfg.auto_transparent || frameData.length < 2) return;
    const sig = getCurrentKeySig();
    for (let step = 1; step < frameData.length; step++) {
      const idx = (currentIdx + step) % frameData.length;
      const u = frameData[idx].url;
      const raw = rawImgCache.get(u);
      if (!raw || !raw.complete || raw.naturalWidth === 0) continue;
      const entry = keyedCache.get(u);
      if (!entry || entry.sig !== sig) {
        resolveDrawableForUrl(u, true);
        if (step < 4) schedulePrekeyNext();
        break;
      }
    }
  }, 55);
}

function scheduleDraw() {
  if (drawQueued) return;
  drawQueued = true;
  requestAnimationFrame(() => {
    drawQueued = false;
    drawCanvasNow();
  });
}

function drawCanvasNow() {
  if (!map || !satCanvas || !satCtx) return;
  if (cachedSizeX === 0 || cachedSizeY === 0) {
    updateCanvasGeometryCache();
  }
  satCtx.clearRect(0, 0, cachedSizeX, cachedSizeY);
  if (!cachedDrawGeom || cfg.overlay_opacity <= 0 || !frameData.length) return;

  const url = frameData[currentIdx].url;
  let drawable = resolveDrawableForUrl(url, !isMapDragging);
  if (!drawable) drawable = lastDrawable;
  if (!drawable) return;
  lastDrawable = drawable;

  const srcW = drawable.width || drawable.naturalWidth;
  const srcH = drawable.height || drawable.naturalHeight;
  if (!srcW || !srcH) return;

  const g = cachedDrawGeom;
  let sx = g.fx * srcW;
  let sy = g.fy * srcH;
  let sw = g.fw * srcW;
  let sh = g.fh * srcH;
  if (sx < 0) { sw += sx; sx = 0; }
  if (sy < 0) { sh += sy; sy = 0; }
  if (sx + sw > srcW) sw = srcW - sx;
  if (sy + sh > srcH) sh = srcH - sy;
  if (sw <= 0 || sh <= 0) return;

  satCtx.globalAlpha = cfg.overlay_opacity;
  satCtx.imageSmoothingEnabled = true;
  satCtx.imageSmoothingQuality = "low";
  satCtx.drawImage(drawable, sx, sy, sw, sh, g.dx, g.dy, g.dw, g.dh);

  schedulePrekeyNext();
}

function loadUrlIntoCache(url, onLoaded) {
  const existing = rawImgCache.get(url);
  if (existing && existing.complete && existing.naturalWidth > 0) {
    if (onLoaded) onLoaded(existing);
    return;
  }
  if (existing) return;
  const img = new Image();
  img.crossOrigin = "anonymous";
  rawImgCache.set(url, img);
  img.onload = () => { if (onLoaded) onLoaded(img); };
  img.onerror = () => { rawImgCache.delete(url); };
  img.src = url;
}

function pruneCaches(keepSet) {
  for (const [key, img] of rawImgCache.entries()) {
    if (!keepSet.has(key)) {
      img.onload = null;
      img.onerror = null;
      img.src = "";
      rawImgCache.delete(key);
    }
  }
  for (const [key, entry] of keyedCache.entries()) {
    if (!keepSet.has(key)) {
      if (entry.canvas) {
        entry.canvas.width = 0;
        entry.canvas.height = 0;
      }
      keyedCache.delete(key);
    }
  }
}

function clearKeyedCache() {
  for (const entry of keyedCache.values()) {
    if (entry.canvas) {
      entry.canvas.width = 0;
      entry.canvas.height = 0;
    }
  }
  keyedCache.clear();
}

function fmtSignedDeg(v) {
  const n = Number(v || 0);
  return (n > 0 ? "+" : "") + n.toFixed(2) + "°";
}

function syncTransUI() {
  const enabled = !!cfg.auto_transparent;
  const btn = document.getElementById("btn-auto-trans");
  btn.textContent = enabled ? "Sí" : "No";
  btn.classList.toggle("selected", enabled);
  document.getElementById("row-cut").style.opacity = enabled ? "1" : "0.45";
  document.getElementById("row-feather").style.opacity = enabled ? "1" : "0.45";

  const cut = getCutForBand(activeBand);
  document.getElementById("cut-slider").value = cut;
  document.getElementById("cut-val").textContent = String(cut);
  const f = cfg.bg_feather ?? 50;
  document.getElementById("feather-slider").value = f;
  document.getElementById("feather-val").textContent = String(f);
}

function syncWeatherModeUI() {
  const autoBtn = document.getElementById("btn-weather-auto");
  const isAuto = (cfg.weather_mode || "auto") === "auto";
  autoBtn.classList.toggle("selected", isAuto);
  const inp = document.getElementById("weather-city-input");
  if (cfg.weather_query && !isAuto && document.activeElement !== inp) {
    inp.value = cfg.weather_query;
  } else if (isAuto && document.activeElement !== inp) {
    inp.value = "";
  }
}

function syncAutostartUI() {
  const btn = document.getElementById("btn-autostart");
  const on = !!cfg.autostart;
  btn.textContent = on ? "Sí" : "No";
  btn.classList.toggle("selected", on);
}

function renderHud() {
  document.getElementById("hud-band").textContent = BAND_NAMES[activeBand] || ("B" + activeBand);
  const hudTime = document.getElementById("hud-time");
  const hudFrame = document.getElementById("hud-frame");
  const scrubber = document.getElementById("scrubber");
  if (!frameData.length) {
    hudTime.textContent = "Sin caché";
    hudFrame.textContent = "0/0";
    scrubber.max = 0;
    scrubber.value = 0;
    return;
  }
  hudTime.textContent = frameData[currentIdx].label;
  hudFrame.textContent = `${currentIdx + 1}/${frameData.length}`;
  scrubber.max = Math.max(0, frameData.length - 1);
  scrubber.value = currentIdx;
}

function applyOpacityUI(val) {
  cfg.overlay_opacity = val;
  const pct = Math.round(val * 100) + "%";
  document.getElementById("opacity-slider").value = val;
  document.getElementById("opacity-val").textContent = pct;
  document.getElementById("quick-opacity").value = val;
  document.getElementById("quick-opacity-val").textContent = pct;
  scheduleDraw();
}

function syncStaticControls() {
  document.querySelectorAll("[data-band]").forEach((el) => el.classList.toggle("selected", el.dataset.band === cfg.band));
  document.querySelectorAll("[data-quality]").forEach((el) => el.classList.toggle("selected", el.dataset.quality === cfg.quality));
  document.querySelectorAll("[data-frames]").forEach((el) => el.classList.toggle("selected", Number(el.dataset.frames) === cfg.frame_count));
  document.querySelectorAll("[data-refresh]").forEach((el) => el.classList.toggle("selected", Number(el.dataset.refresh) === cfg.refresh_minutes));
  document.querySelectorAll("[data-base]").forEach((el) => el.classList.toggle("selected", el.dataset.base === cfg.base_map));
  document.querySelectorAll("[data-blend]").forEach((el) => el.classList.toggle("selected", el.dataset.blend === cfg.blend_mode));
  const labelsBtn = document.getElementById("btn-labels-top");
  labelsBtn.textContent = cfg.labels_on_top ? "Sí" : "No";
  labelsBtn.classList.toggle("selected", !!cfg.labels_on_top);
  document.getElementById("btn-pin").textContent = cfg.pinned_to_desktop ? "📌 Fijado" : "📍 Flotante";
  document.getElementById("val-lat").textContent = fmtSignedDeg(cfg.offset_lat);
  document.getElementById("val-lon").textContent = fmtSignedDeg(cfg.offset_lon);
  syncTransUI();
  syncWeatherModeUI();
  syncAutostartUI();
  applyTheme(cfg.gui_accent, cfg.gui_surface);
  applyOpacityUI(cfg.overlay_opacity);
  syncZoomUI();
}

function onFramesUpdated(payload) {
  const bandChanged = payload.band !== activeBand;
  activeBand = payload.band;
  syncTransUI();

  const newFrames = payload.frames || [];
  const urlsKey = activeBand + "|" + newFrames.map((f) => f.url).join("|");
  if (urlsKey === lastUrlsKey) {
    renderHud();
    return;
  }
  lastUrlsKey = urlsKey;
  frameData = newFrames;

  const keepSet = new Set(frameData.map((f) => f.url));
  pruneCaches(keepSet);

  if (bandChanged) {
    clearKeyedCache();
    lastDrawable = null;
  }

  if (!frameData.length) {
    currentIdx = 0;
    renderHud();
    scheduleDraw();
    return;
  }

  currentIdx = bandChanged || currentIdx >= frameData.length ? frameData.length - 1 : currentIdx;
  loadUrlIntoCache(frameData[currentIdx].url, () => scheduleDraw());

  const ordered = [...frameData.map((f) => f.url)].reverse();
  let i = 0;
  function preloadNext() {
    if (urlsKey !== lastUrlsKey || i >= ordered.length) return;
    loadUrlIntoCache(ordered[i++], null);
    setTimeout(preloadNext, 35);
  }
  setTimeout(preloadNext, 50);

  renderHud();
  scheduleDraw();
}

function escapeHtml(s) {
  return String(s || "").replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));
}

function onWeatherUpdated(payload) {
  const tempEl = document.getElementById("w-temp");
  const descEl = document.getElementById("w-desc");
  const badgeEl = document.getElementById("w-alert-badge");
  const infoEl = document.getElementById("weather-current-label");
  const msgEl = document.getElementById("weather-msg");
  const wpLoc = document.getElementById("wp-loc");
  const wpSub = document.getElementById("wp-sub");
  const wpList = document.getElementById("wp-alerts-list");
  const wpSource = document.getElementById("wp-source-label");
  const wpSmnLink = document.getElementById("wp-smn-link");

  if (payload.message) {
    msgEl.textContent = payload.message;
    msgEl.classList.toggle("error", !!payload.is_error);
  } else {
    msgEl.textContent = "";
    msgEl.classList.remove("error");
  }

  if (payload.temp_c !== undefined && payload.temp_c !== null) {
    tempEl.textContent = `${payload.temp_c}°C`;
    descEl.textContent = payload.condition || "";
    const modeTag = payload.mode === "custom" ? "Personalizado" : "Local";
    const loc = payload.label || modeTag;
    const upd = payload.updated_at ? ` · ${payload.updated_at}` : "";
    infoEl.textContent = `${modeTag}: ${loc}`;
    wpLoc.textContent = loc;
    wpSub.textContent = `${payload.temp_c}°C · ${payload.condition}${upd}`;
  } else if (payload.is_error && !tempEl.textContent.includes("°")) {
    descEl.textContent = "Sin datos";
  }

  if (Array.isArray(payload.alerts)) {
    const alerts = payload.alerts;
    const sourceText = payload.alerts_source || "Sin fuente oficial";
    wpSource.textContent = `Fuente: Open-Meteo / ${sourceText}`;
    wpSmnLink.style.display = sourceText.includes("SMN") ? "inline" : "none";

    if (alerts.length > 0) {
      const top = alerts[0];
      badgeEl.textContent = `⚠ ${alerts.length}`;
      badgeEl.style.background = top.color || "#eab308";
      badgeEl.classList.add("visible");

      wpList.innerHTML = alerts.map((a) => {
        const metaParts = [a.area, a.expires_label ? `Hasta ${a.expires_label}` : ""].filter(Boolean);
        const meta = metaParts.join(" · ");
        return `<div class="alert-card" style="border-left-color:${escapeHtml(a.color || "#eab308")}">
          <div class="alert-head">
            <span class="alert-event">${escapeHtml(a.event)}</span>
            <span class="alert-level" style="background:${escapeHtml(a.color || "#eab308")}">${escapeHtml(a.level || "Aviso")}</span>
          </div>
          ${meta ? `<div class="alert-meta">${escapeHtml(meta)}</div>` : ""}
          ${a.description ? `<div class="alert-body">${escapeHtml(a.description)}</div>` : ""}
          ${a.instruction ? `<div class="alert-instr">${escapeHtml(a.instruction)}</div>` : ""}
        </div>`;
      }).join("");
    } else {
      badgeEl.classList.remove("visible");
      const emptyMsg = payload.alerts_note || "Sin alertas meteorológicas vigentes para esta ubicación.";
      wpList.innerHTML = `<div class="alert-empty">${escapeHtml(emptyMsg)}</div>`;
    }
  }
}

function onStatusUpdated(payload) {
  clearTimeout(statusClearTimer);
  const el = document.getElementById("hud-status");
  if (!payload.text) {
    el.classList.remove("visible", "error");
    el.textContent = "";
    return;
  }
  el.textContent = payload.text;
  el.classList.add("visible");
  el.classList.toggle("error", !!payload.is_error);
  if (payload.auto_hide_ms) {
    statusClearTimer = setTimeout(() => {
      el.classList.remove("visible", "error");
      el.textContent = "";
    }, payload.auto_hide_ms);
  }
}

function onPartialSetting(payload) {
  if ("band" in payload) {
    cfg.band = payload.band;
    document.querySelectorAll("[data-band]").forEach((el) => el.classList.toggle("selected", el.dataset.band === cfg.band));
  }
  if ("quality" in payload) {
    cfg.quality = payload.quality;
    document.querySelectorAll("[data-quality]").forEach((el) => el.classList.toggle("selected", el.dataset.quality === cfg.quality));
  }
  if ("frame_count" in payload) {
    cfg.frame_count = payload.frame_count;
    document.querySelectorAll("[data-frames]").forEach((el) => el.classList.toggle("selected", Number(el.dataset.frames) === cfg.frame_count));
  }
  if ("refresh_minutes" in payload) {
    cfg.refresh_minutes = payload.refresh_minutes;
    document.querySelectorAll("[data-refresh]").forEach((el) => el.classList.toggle("selected", Number(el.dataset.refresh) === cfg.refresh_minutes));
  }
  if ("base_map" in payload) {
    cfg.base_map = payload.base_map;
    setBaseMap(cfg.base_map);
    document.querySelectorAll("[data-base]").forEach((el) => el.classList.toggle("selected", el.dataset.base === cfg.base_map));
  }
  if ("labels_on_top" in payload) {
    cfg.labels_on_top = payload.labels_on_top;
    setBaseMap(cfg.base_map);
    const b = document.getElementById("btn-labels-top");
    b.textContent = cfg.labels_on_top ? "Sí" : "No";
    b.classList.toggle("selected", !!cfg.labels_on_top);
  }
  if ("blend_mode" in payload) {
    cfg.blend_mode = payload.blend_mode;
    applyBlendMode();
    document.querySelectorAll("[data-blend]").forEach((el) => el.classList.toggle("selected", el.dataset.blend === cfg.blend_mode));
  }
  if ("pinned_to_desktop" in payload) {
    cfg.pinned_to_desktop = payload.pinned_to_desktop;
    document.getElementById("btn-pin").textContent = cfg.pinned_to_desktop ? "📌 Fijado" : "📍 Flotante";
  }
  if ("weather_mode" in payload || "weather_query" in payload || "weather_label" in payload) {
    if ("weather_mode" in payload) cfg.weather_mode = payload.weather_mode;
    if ("weather_query" in payload) cfg.weather_query = payload.weather_query;
    if ("weather_label" in payload) cfg.weather_label = payload.weather_label;
    syncWeatherModeUI();
  }
  if ("gui_accent" in payload || "gui_surface" in payload) {
    applyTheme(
      "gui_accent" in payload ? payload.gui_accent : cfg.gui_accent,
      "gui_surface" in payload ? payload.gui_surface : cfg.gui_surface
    );
  }
  if ("autostart" in payload) {
    cfg.autostart = payload.autostart;
    syncAutostartUI();
  }
  if ("settings_msg" in payload) {
    const m = document.getElementById("settings-msg");
    m.textContent = payload.settings_msg || "";
    m.classList.toggle("error", !!payload.settings_err);
  }
  if ("offset_lat" in payload || "offset_lon" in payload) {
    if ("offset_lat" in payload) cfg.offset_lat = payload.offset_lat;
    if ("offset_lon" in payload) cfg.offset_lon = payload.offset_lon;
    document.getElementById("val-lat").textContent = fmtSignedDeg(cfg.offset_lat);
    document.getElementById("val-lon").textContent = fmtSignedDeg(cfg.offset_lon);
    updateCanvasGeometryCache();
    scheduleDraw();
  }
}

function restartPlayTimer() {
  if (playTimer) clearInterval(playTimer);
  playTimer = setInterval(() => {
    if (!playing || isMapDragging || frameData.length < 2) return;
    currentIdx = (currentIdx + 1) % frameData.length;
    renderHud();
    scheduleDraw();
  }, cfg.play_interval_ms || 300);
}

function closeAlertsPopover() {
  document.getElementById("weather-popover").classList.remove("open");
  document.getElementById("app").classList.remove("alerts-open");
}

function toggleAlertsPopover() {
  const pop = document.getElementById("weather-popover");
  const opening = !pop.classList.contains("open");
  if (opening) closeMenu();
  pop.classList.toggle("open", opening);
  document.getElementById("app").classList.toggle("alerts-open", opening);
}

function closeAllSubs() {
  activeSubBtn = null;
  document.getElementById("submenu-dock").classList.remove("open");
  document.querySelectorAll(".sub-panel").forEach((s) => s.classList.remove("open"));
  document.querySelectorAll("[data-sub]").forEach((b) => b.classList.remove("active"));
}

function closeMenu() {
  closeAllSubs();
  document.getElementById("cascade-menu").classList.remove("open");
  document.getElementById("btn-settings").classList.remove("active");
  document.getElementById("app").classList.remove("menu-open");
}

function clampDockPosition() {
  const dock = document.getElementById("submenu-dock");
  if (!dock.classList.contains("open") || !activeSubBtn) return;
  const ws = document.getElementById("menu-workspace");
  dock.style.marginTop = "0px";
  const wsRect = ws.getBoundingClientRect();
  const btnRect = activeSubBtn.getBoundingClientRect();
  const desiredTop = Math.max(0, btnRect.top - wsRect.top);
  const availH = ws.clientHeight;
  const panelH = dock.offsetHeight;
  const clamped = Math.max(0, Math.min(desiredTop, Math.max(0, availH - panelH)));
  dock.style.marginTop = clamped + "px";
}

function openSubmenu(subId) {
  closeAlertsPopover();
  const cascade = document.getElementById("cascade-menu");
  const dock = document.getElementById("submenu-dock");
  const appEl = document.getElementById("app");
  const settingsBtn = document.getElementById("btn-settings");
  const target = document.getElementById(subId);
  const btn = document.querySelector(`[data-sub="${subId}"]`);
  if (!target || !btn) return;

  cascade.classList.add("open");
  settingsBtn.classList.add("active");
  appEl.classList.add("menu-open");
  closeAllSubs();
  dock.classList.add("open");
  target.classList.add("open");
  btn.classList.add("active");
  activeSubBtn = btn;
  clampDockPosition();
}

function initApp(initialCfg) {
  cfg = initialCfg;
  activeBand = cfg.band;

  const appEl = document.getElementById("app");
  appEl.classList.toggle("native-round", !!cfg.native_round);
  appEl.classList.toggle("fallback-round", !cfg.native_round);

  map = L.map("map", {
    zoomControl: false,
    attributionControl: true,
    worldCopyJump: false,
    zoomAnimation: false,
    fadeAnimation: false,
    markerZoomAnimation: false,
    zoomSnap: 0.1,
    zoomDelta: 0.5,
    wheelPxPerZoomLevel: 90,
  });

  const satPane = map.createPane("satPane");
  satPane.style.zIndex = 350;
  satPane.style.pointerEvents = "none";

  const labelsPane = map.createPane("labelsPane");
  labelsPane.style.zIndex = 450;
  labelsPane.style.pointerEvents = "none";

  satCanvas = document.createElement("canvas");
  satCanvas.id = "sat-canvas";
  satPane.appendChild(satCanvas);
  satCtx = satCanvas.getContext("2d", { alpha: true });

  setBaseMap(cfg.base_map);
  applyBlendMode();
  map.setView([cfg.map_lat, cfg.map_lon], cfg.map_zoom, { animate: false });
  updateCanvasGeometryCache();
  readyForSave = true;

  map.on("dragstart", () => { isMapDragging = true; clearTimeout(prekeyTimer); });
  map.on("dragend", () => { isMapDragging = false; updateCanvasGeometryCache(); scheduleDraw(); });
  map.on("zoom", () => { syncZoomUI(); updateCanvasGeometryCache(); scheduleDraw(); });
  map.on("move moveend zoomend viewreset resize", () => { updateCanvasGeometryCache(); scheduleDraw(); });
  map.on("moveend zoomend", () => {
    syncZoomUI();
    if (!readyForSave) return;
    clearTimeout(saveViewTimer);
    saveViewTimer = setTimeout(() => {
      const c = map.getCenter();
      bridge.saveMapView(c.lat, c.lng, map.getZoom());
    }, 350);
  });
  map.on("mousedown", (ev) => {
    if (ev.originalEvent.button === 0) {
      closeMenu();
      closeAlertsPopover();
    }
  });

  window.addEventListener("resize", () => {
    clampDockPosition();
    updateCanvasGeometryCache();
    scheduleDraw();
  });

  syncStaticControls();
  renderHud();
  scheduleDraw();
  restartPlayTimer();
  setupUIEvents();
  bridge.onFrontendReady();
}

function onOpacityInput(val) {
  applyOpacityUI(val);
  clearTimeout(saveOpacityTimer);
  saveOpacityTimer = setTimeout(() => bridge.setOverlayOpacity(val), 180);
}

function applyZoomFromUI(val) {
  const z = Math.max(3, Math.min(14, Number(val)));
  document.getElementById("zoom-slider").value = z.toFixed(1);
  document.getElementById("zoom-val").textContent = z.toFixed(1);
  if (map) map.setZoom(z, { animate: false });
}

function triggerTransSave() {
  clearTimeout(saveTransTimer);
  saveTransTimer = setTimeout(() => {
    bridge.setTransparencySettings(
      !!cfg.auto_transparent,
      Number(cfg.bg_cut_ir ?? 90),
      Number(cfg.bg_cut_wv ?? 90),
      Number(cfg.bg_feather ?? 50)
    );
  }, 220);
}

function stepFrame(delta) {
  if (!frameData.length) return;
  setPlaying(false);
  currentIdx = (currentIdx + delta + frameData.length) % frameData.length;
  renderHud();
  scheduleDraw();
}

function setupUIEvents() {
  const settingsBtn = document.getElementById("btn-settings");
  const cascade = document.getElementById("cascade-menu");
  const dock = document.getElementById("submenu-dock");
  const appEl = document.getElementById("app");
  const wpPop = document.getElementById("weather-popover");

  settingsBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    closeAlertsPopover();
    const opening = !cascade.classList.contains("open");
    closeAllSubs();
    cascade.classList.toggle("open", opening);
    settingsBtn.classList.toggle("active", opening);
    appEl.classList.toggle("menu-open", opening);
  });

  // Pastilla de clima abre el panel de clima + alertas
  document.getElementById("hud-weather-pill").addEventListener("click", (e) => {
    e.stopPropagation();
    toggleAlertsPopover();
  });
  wpPop.addEventListener("mousedown", (e) => e.stopPropagation());
  wpPop.addEventListener("wheel", (e) => e.stopPropagation());
  document.getElementById("wp-btn-close").addEventListener("click", (e) => {
    e.stopPropagation();
    closeAlertsPopover();
  });
  document.getElementById("wp-btn-refresh").addEventListener("click", (e) => {
    e.stopPropagation();
    bridge.refreshWeather(true);
  });
  document.getElementById("wp-btn-change").addEventListener("click", (e) => {
    e.stopPropagation();
    openSubmenu("sub-weather");
  });
  document.getElementById("wp-smn-link").addEventListener("click", (e) => {
    e.stopPropagation();
    bridge.openExternalUrl("https://www.smn.gob.ar/alertas");
  });

  document.querySelectorAll("[data-sub]").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const target = document.getElementById(btn.dataset.sub);
      const willOpen = !target.classList.contains("open");
      closeAllSubs();
      if (willOpen) {
        dock.classList.add("open");
        target.classList.add("open");
        btn.classList.add("active");
        activeSubBtn = btn;
        clampDockPosition();
      }
    });
  });

  dock.addEventListener("mousedown", (e) => e.stopPropagation());
  dock.addEventListener("wheel", (e) => e.stopPropagation());
  cascade.addEventListener("wheel", (e) => e.stopPropagation());

  document.querySelectorAll("[data-band]").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const b = btn.dataset.band;
      if (b === activeBand) return;
      document.getElementById("hud-band").textContent = BAND_NAMES[b] || ("B" + b);
      bridge.switchBand(b);
    });
  });

  document.querySelectorAll("[data-quality]").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      bridge.setQuality(btn.dataset.quality);
    });
  });

  document.querySelectorAll("[data-frames]").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      bridge.setFrameCount(Number(btn.dataset.frames));
    });
  });
  document.getElementById("apply-frames").addEventListener("click", (e) => {
    e.stopPropagation();
    const val = parseInt(document.getElementById("custom-frames").value, 10);
    if (!Number.isNaN(val)) bridge.setFrameCount(Math.min(48, Math.max(2, val)));
  });

  document.querySelectorAll("[data-refresh]").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      bridge.setRefreshMinutes(Number(btn.dataset.refresh));
    });
  });
  document.getElementById("apply-refresh").addEventListener("click", (e) => {
    e.stopPropagation();
    const val = parseInt(document.getElementById("custom-refresh").value, 10);
    if (!Number.isNaN(val)) bridge.setRefreshMinutes(Math.min(240, Math.max(5, val)));
  });

  document.querySelectorAll("[data-base]").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      bridge.setBaseMap(btn.dataset.base);
    });
  });

  document.getElementById("opacity-slider").addEventListener("input", (e) => onOpacityInput(parseFloat(e.target.value)));
  document.getElementById("quick-opacity").addEventListener("input", (e) => onOpacityInput(parseFloat(e.target.value)));

  document.getElementById("zoom-slider").addEventListener("input", (e) => applyZoomFromUI(parseFloat(e.target.value)));
  document.getElementById("btn-zoom-out").addEventListener("click", (e) => {
    e.stopPropagation();
    if (map) applyZoomFromUI(Number((map.getZoom() - 0.1).toFixed(1)));
  });
  document.getElementById("btn-zoom-in").addEventListener("click", (e) => {
    e.stopPropagation();
    if (map) applyZoomFromUI(Number((map.getZoom() + 0.1).toFixed(1)));
  });

  document.querySelectorAll("[data-blend]").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      bridge.setBlendMode(btn.dataset.blend);
    });
  });

  document.getElementById("btn-labels-top").addEventListener("click", (e) => {
    e.stopPropagation();
    bridge.toggleLabelsOnTop();
  });

  document.getElementById("btn-auto-trans").addEventListener("click", (e) => {
    e.stopPropagation();
    cfg.auto_transparent = !cfg.auto_transparent;
    syncTransUI();
    scheduleDraw();
    triggerTransSave();
  });

  document.getElementById("cut-slider").addEventListener("input", (e) => {
    const val = parseInt(e.target.value, 10);
    if (activeBand === "13") cfg.bg_cut_ir = val;
    else cfg.bg_cut_wv = val;
    document.getElementById("cut-val").textContent = String(val);
    scheduleDraw();
    triggerTransSave();
  });

  document.getElementById("feather-slider").addEventListener("input", (e) => {
    const val = parseInt(e.target.value, 10);
    cfg.bg_feather = val;
    document.getElementById("feather-val").textContent = String(val);
    scheduleDraw();
    triggerTransSave();
  });

  // Clima
  const submitWeatherCity = () => {
    const q = document.getElementById("weather-city-input").value.trim();
    if (!q) return;
    document.getElementById("weather-msg").textContent = "Buscando lugar...";
    document.getElementById("weather-msg").classList.remove("error");
    bridge.setWeatherCustomLocation(q);
  };
  document.getElementById("btn-weather-search").addEventListener("click", (e) => {
    e.stopPropagation();
    submitWeatherCity();
  });
  document.getElementById("weather-city-input").addEventListener("keydown", (e) => {
    e.stopPropagation();
    if (e.key === "Enter") submitWeatherCity();
  });
  document.getElementById("btn-weather-auto").addEventListener("click", (e) => {
    e.stopPropagation();
    document.getElementById("weather-msg").textContent = "Detectando ubicación...";
    document.getElementById("weather-msg").classList.remove("error");
    bridge.setWeatherAutoLocation();
  });
  document.getElementById("btn-weather-refresh").addEventListener("click", (e) => {
    e.stopPropagation();
    bridge.refreshWeather(true);
  });

  // Ajustes de color, inicio automático y créditos
  document.getElementById("pick-accent").addEventListener("click", (e) => {
    e.stopPropagation();
    bridge.pickGuiColor("accent");
  });
  document.getElementById("pick-surface").addEventListener("click", (e) => {
    e.stopPropagation();
    bridge.pickGuiColor("surface");
  });

  const bindHexInput = (id, target) => {
    const el = document.getElementById(id);
    el.addEventListener("keydown", (e) => {
      e.stopPropagation();
      if (e.key === "Enter") el.blur();
    });
    el.addEventListener("change", () => {
      let val = el.value.trim();
      if (val && !val.startsWith("#")) val = "#" + val;
      if (HEX_RE.test(val)) {
        const nextAcc = target === "accent" ? val : cfg.gui_accent;
        const nextSurf = target === "surface" ? val : cfg.gui_surface;
        applyTheme(nextAcc, nextSurf);
        bridge.setGuiColors(nextAcc, nextSurf);
      } else {
        el.value = target === "accent" ? cfg.gui_accent : cfg.gui_surface;
      }
    });
  };
  bindHexInput("hex-accent", "accent");
  bindHexInput("hex-surface", "surface");

  document.querySelectorAll("[data-preset]").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const [acc, surf] = btn.dataset.preset.split("|");
      applyTheme(acc, surf);
      bridge.setGuiColors(acc, surf);
    });
  });

  document.getElementById("btn-theme-reset").addEventListener("click", (e) => {
    e.stopPropagation();
    applyTheme(DEFAULT_ACCENT, DEFAULT_SURFACE);
    bridge.setGuiColors(DEFAULT_ACCENT, DEFAULT_SURFACE);
  });

  document.getElementById("btn-autostart").addEventListener("click", (e) => {
    e.stopPropagation();
    bridge.toggleAutostart();
  });

  document.getElementById("link-github").addEventListener("click", (e) => {
    e.stopPropagation();
    bridge.openExternalUrl("https://github.com/crysuchi");
  });

  // Ajuste fino
  document.querySelectorAll(".nudge").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const d = parseFloat(btn.dataset.d);
      if (btn.dataset.k === "lat") cfg.offset_lat = Number(((cfg.offset_lat || 0) + d).toFixed(2));
      else cfg.offset_lon = Number(((cfg.offset_lon || 0) + d).toFixed(2));
      document.getElementById("val-lat").textContent = fmtSignedDeg(cfg.offset_lat);
      document.getElementById("val-lon").textContent = fmtSignedDeg(cfg.offset_lon);
      updateCanvasGeometryCache();
      scheduleDraw();
      bridge.saveOffsets(cfg.offset_lat, cfg.offset_lon);
    });
  });

  document.getElementById("btn-cal-align").addEventListener("click", (e) => {
    e.stopPropagation();
    cfg.offset_lat = 0.0;
    cfg.offset_lon = cfg.calibrated_offset_lon;
    document.getElementById("val-lat").textContent = fmtSignedDeg(cfg.offset_lat);
    document.getElementById("val-lon").textContent = fmtSignedDeg(cfg.offset_lon);
    updateCanvasGeometryCache();
    scheduleDraw();
    bridge.saveOffsets(cfg.offset_lat, cfg.offset_lon);
  });

  document.getElementById("btn-reset-align").addEventListener("click", (e) => {
    e.stopPropagation();
    cfg.offset_lat = 0.0;
    cfg.offset_lon = 0.0;
    document.getElementById("val-lat").textContent = fmtSignedDeg(0.0);
    document.getElementById("val-lon").textContent = fmtSignedDeg(0.0);
    updateCanvasGeometryCache();
    scheduleDraw();
    bridge.saveOffsets(0.0, 0.0);
  });

  document.getElementById("btn-refresh-now").addEventListener("click", () => {
    bridge.forceRefresh();
    closeMenu();
  });
  document.getElementById("btn-pin").addEventListener("click", () => bridge.togglePin());
  document.getElementById("btn-close").addEventListener("click", () => bridge.closeWidget());

  document.getElementById("btn-prev").addEventListener("click", () => stepFrame(-1));
  document.getElementById("btn-next").addEventListener("click", () => stepFrame(1));
  document.getElementById("btn-play").addEventListener("click", () => setPlaying(!playing));
  document.getElementById("scrubber").addEventListener("input", (e) => {
    currentIdx = parseInt(e.target.value, 10) || 0;
    renderHud();
    scheduleDraw();
  });

  // Arrastre y redimensionado nativos en OS/Python (cero IPC por píxel)
  document.getElementById("btn-move").addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    e.preventDefault(); e.stopPropagation();
    bridge.startNativeMove();
  });

  appEl.addEventListener("pointerdown", (e) => {
    if (e.button === 2) {
      e.preventDefault(); e.stopPropagation();
      bridge.startRightDragMove();
    }
  });

  document.getElementById("resize-grip").addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    e.preventDefault(); e.stopPropagation();
    bridge.startNativeResize();
  });

  window.addEventListener("contextmenu", (e) => e.preventDefault());
}

window.addEventListener("DOMContentLoaded", () => {
  new QWebChannel(qt.webChannelTransport, (channel) => {
    bridge = channel.objects.bridge;
    bridge.framesUpdated.connect((raw) => onFramesUpdated(JSON.parse(raw)));
    bridge.statusUpdated.connect((raw) => onStatusUpdated(JSON.parse(raw)));
    bridge.weatherUpdated.connect((raw) => onWeatherUpdated(JSON.parse(raw)));
    bridge.settingUpdated.connect((raw) => onPartialSetting(JSON.parse(raw)));
    bridge.getInitialConfig((raw) => initApp(JSON.parse(raw)));
  });
});
</script>
</body>
</html>
"""


class WorkerSignals(QObject):
    progress = pyqtSignal(str, str)
    frames_ready = pyqtSignal(str, list, bool)
    failed = pyqtSignal(str, str)
    finished = pyqtSignal(str)
    weather_ready = pyqtSignal(int, dict)


class WidgetBridge(QObject):
    framesUpdated = pyqtSignal(str)
    statusUpdated = pyqtSignal(str)
    weatherUpdated = pyqtSignal(str)
    settingUpdated = pyqtSignal(str)

    def __init__(self, widget: "GoesMapWidget"):
        super().__init__()
        self.widget = widget

    @pyqtSlot(result=str)
    def getInitialConfig(self) -> str:
        payload = dict(self.widget.config)
        payload["native_round"] = self.widget.using_dwm_round
        payload["calibrated_offset_lon"] = CALIBRATED_OFFSET_LON
        payload["proj_bounds"] = {
            "south": LAT_SOUTH,
            "north": LAT_NORTH,
            "west": LON_WEST,
            "east": LON_EAST,
        }
        return json.dumps(payload)

    @pyqtSlot()
    def onFrontendReady(self) -> None:
        self.widget.on_frontend_ready()

    @pyqtSlot(str)
    def switchBand(self, band: str) -> None:
        self.widget.switch_band(band)

    @pyqtSlot(str)
    def setQuality(self, quality: str) -> None:
        self.widget.set_quality(quality)

    @pyqtSlot(int)
    def setFrameCount(self, count: int) -> None:
        self.widget.set_frame_count(count)

    @pyqtSlot(int)
    def setRefreshMinutes(self, minutes: int) -> None:
        self.widget.set_refresh_minutes(minutes)

    @pyqtSlot(str)
    def setBaseMap(self, style: str) -> None:
        self.widget.set_base_map(style)

    @pyqtSlot(float)
    def setOverlayOpacity(self, opacity: float) -> None:
        self.widget.set_overlay_opacity(opacity)

    @pyqtSlot(str)
    def setBlendMode(self, mode: str) -> None:
        self.widget.set_blend_mode(mode)

    @pyqtSlot()
    def toggleLabelsOnTop(self) -> None:
        self.widget.toggle_labels_on_top()

    @pyqtSlot(bool, int, int, int)
    def setTransparencySettings(self, enabled: bool, cut_ir: int, cut_wv: int, feather: int) -> None:
        self.widget.set_transparency_settings(enabled, cut_ir, cut_wv, feather)

    @pyqtSlot(str)
    def setWeatherCustomLocation(self, query: str) -> None:
        self.widget.set_weather_custom_location(query)

    @pyqtSlot()
    def setWeatherAutoLocation(self) -> None:
        self.widget.set_weather_auto_location()

    @pyqtSlot(bool)
    def refreshWeather(self, force_alerts: bool) -> None:
        self.widget.refresh_weather(force_alerts=force_alerts)

    @pyqtSlot(str)
    def pickGuiColor(self, target: str) -> None:
        QTimer.singleShot(0, lambda: self.widget.pick_gui_color(target))

    @pyqtSlot(str, str)
    def setGuiColors(self, accent: str, surface: str) -> None:
        self.widget.set_gui_colors(accent, surface)

    @pyqtSlot()
    def toggleAutostart(self) -> None:
        self.widget.toggle_autostart()

    @pyqtSlot(str)
    def openExternalUrl(self, url: str) -> None:
        if url in ALLOWED_EXTERNAL_URLS:
            webbrowser.open(url)

    @pyqtSlot(float, float)
    def saveOffsets(self, dlat: float, dlon: float) -> None:
        self.widget.save_offsets(dlat, dlon)

    @pyqtSlot(float, float, float)
    def saveMapView(self, lat: float, lon: float, zoom: float) -> None:
        self.widget.save_map_view(lat, lon, zoom)

    @pyqtSlot()
    def forceRefresh(self) -> None:
        self.widget.sync_band(self.widget.config["band"], force=True)

    @pyqtSlot()
    def togglePin(self) -> None:
        self.widget.toggle_pin()

    @pyqtSlot()
    def closeWidget(self) -> None:
        QTimer.singleShot(0, self.widget.force_quit)

    @pyqtSlot()
    def startNativeMove(self) -> None:
        QTimer.singleShot(0, self.widget.start_native_move)

    @pyqtSlot()
    def startRightDragMove(self) -> None:
        QTimer.singleShot(0, lambda: self.widget.start_poll_move(vk_code=0x02))

    @pyqtSlot()
    def startNativeResize(self) -> None:
        QTimer.singleShot(0, self.widget.start_native_resize)


class GoesMapWidget(QWidget):
    def __init__(self):
        super().__init__()
        self.app_dir = get_data_dir()
        self.app_dir.mkdir(parents=True, exist_ok=True)
        self.cache_root = self.app_dir / "cache_v3"
        self.cache_root.mkdir(parents=True, exist_ok=True)
        self.config_path = self.app_dir / "config.json"
        self.config = self._load_config()
        if getattr(sys, "frozen", False) and self.config.get("autostart"):
            set_autostart_enabled(True)
        self.using_dwm_round = False

        self._httpd, self._httpd_thread, self._http_base = start_local_cache_server(self.cache_root)

        self._closing = False
        self._geom_save_ready = False
        self._state_lock = threading.Lock()
        self._active_syncs: set[str] = set()
        self._cancel_event = threading.Event()
        self._frames_mem_cache: dict[str, list[dict]] = {}
        self._weather_gen = 0
        self._auto_geo: tuple[float, float, str, str, str] | None = None

        # Caché en memoria para el feed CAP de alertas del SMN
        self._smn_feed_ts = 0.0
        self._smn_parsed_alerts: list[dict] = []
        self._smn_xml_cache: dict[str, dict | None] = {}

        # Temporizador para guardar config.json sin bloquear la UI
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(300)
        self._save_timer.timeout.connect(self._flush_config)

        # Respaldo de arrastre/redimensionado en Python (125 Hz, cero IPC por píxel)
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(8)
        self._poll_timer.timeout.connect(self._on_poll_tick)
        self._poll_mode: str | None = None
        self._poll_vk = 0x01
        self._poll_cursor_start = QPoint(0, 0)
        self._poll_last_cursor = QPoint(0, 0)
        self._poll_win_origin = QPoint(0, 0)
        self._poll_win_size = (0, 0)

        self._signals = WorkerSignals(self)
        self._signals.progress.connect(self._on_sync_progress)
        self._signals.frames_ready.connect(self._on_sync_frames)
        self._signals.failed.connect(self._on_sync_failed)
        self._signals.finished.connect(self._on_sync_finished)
        self._signals.weather_ready.connect(self._on_weather_ready)

        self._setup_window()
        self._setup_web_view()
        self._setup_timers()

    def _cache_key(self, band: str, quality: str | None = None) -> str:
        return f"{band}_{quality or self.config['quality']}"

    def _load_config(self) -> dict:
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        saved = read_json_safe(self.config_path)
        for k, v in saved.items():
            if k in cfg:
                cfg[k] = v

        if cfg["base_map"] not in VALID_BASE_MAPS:
            cfg["base_map"] = "esri_dark"
        if cfg["quality"] not in ("high", "fast"):
            cfg["quality"] = "high"
        if cfg["blend_mode"] not in ("screen", "normal"):
            cfg["blend_mode"] = "screen"
        if cfg["weather_mode"] not in ("auto", "custom"):
            cfg["weather_mode"] = "auto"

        cfg["map_zoom"] = float(cfg.get("map_zoom", 5.0))
        cfg["overlay_opacity"] = max(0.0, min(1.0, float(cfg.get("overlay_opacity", 0.90))))
        cfg["bg_cut_ir"] = max(20, min(220, int(cfg.get("bg_cut_ir", 90))))
        cfg["bg_cut_wv"] = max(20, min(220, int(cfg.get("bg_cut_wv", 90))))
        cfg["bg_feather"] = max(10, min(90, int(cfg.get("bg_feather", 50))))
        cfg["gui_accent"] = sanitize_hex(str(cfg.get("gui_accent", "")), DEFAULT_CONFIG["gui_accent"])
        cfg["gui_surface"] = sanitize_hex(str(cfg.get("gui_surface", "")), DEFAULT_CONFIG["gui_surface"])
        cfg["autostart"] = get_autostart_enabled() if "autostart" in saved else False

        if not saved:
            write_json_atomic(self.config_path, cfg)

        return cfg

    def _flush_config(self) -> None:
        write_json_atomic(self.config_path, self.config)

    def _schedule_save_config(self) -> None:
        if not self._closing:
            self._save_timer.start()

    def _apply_rounded_corners(self) -> None:
        if sys.platform == "win32":
            try:
                hwnd = int(self.winId())
                val = ctypes.c_int(2)
                res = ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    ctypes.c_void_p(hwnd),
                    ctypes.c_uint(33),
                    ctypes.byref(val),
                    ctypes.sizeof(val),
                )
                if res == 0:
                    self.using_dwm_round = True
                    self.clearMask()
                    return
            except Exception:
                pass
        self.using_dwm_round = False
        path = QPainterPath()
        path.addRoundedRect(
            QRectF(0, 0, self.width(), self.height()),
            FALLBACK_CORNER_RADIUS,
            FALLBACK_CORNER_RADIUS,
        )
        self.setMask(QRegion(path.toFillPolygon().toPolygon()))

    def _setup_window(self) -> None:
        self.setWindowTitle("GOES-19 Map Widget")
        self.setMinimumSize(420, 300)
        self.resize(int(self.config["win_w"]), int(self.config["win_h"]))
        x, y = int(self.config["win_x"]), int(self.config["win_y"])
        rect = self.geometry()
        rect.moveTo(x, y)
        if any(s.availableGeometry().intersects(rect) for s in QGuiApplication.screens()):
            self.move(x, y)
        else:
            p = QGuiApplication.primaryScreen().availableGeometry()
            self.move(p.left() + 80, p.top() + 80)
        self._apply_window_flags(show_after=False)

    def _apply_window_flags(self, show_after: bool = True) -> None:
        layer = (
            Qt.WindowType.WindowStaysOnBottomHint
            if self.config["pinned_to_desktop"]
            else Qt.WindowType.WindowStaysOnTopHint
        )
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool | layer)
        if show_after:
            self.show()
            self._apply_rounded_corners()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._geom_save_ready = True

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        if self._geom_save_ready and not self._closing:
            self.config["win_x"] = self.x()
            self.config["win_y"] = self.y()
            self._schedule_save_config()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if not self.using_dwm_round:
            self._apply_rounded_corners()
        if self._geom_save_ready and not self._closing:
            self.config["win_w"] = self.width()
            self.config["win_h"] = self.height()
            self._schedule_save_config()

    def _setup_web_view(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self.web = QWebEngineView(self)
        self.web.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.web.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        settings = self.web.settings()
        settings.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, True)
        settings.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessFileUrls, True)
        settings.setAttribute(QWebEngineSettings.WebAttribute.WebGLEnabled, False)
        settings.setAttribute(QWebEngineSettings.WebAttribute.Accelerated2dCanvasEnabled, False)
        settings.setAttribute(QWebEngineSettings.WebAttribute.ScrollAnimatorEnabled, False)
        self.web.page().profile().setHttpUserAgent(USER_AGENT)
        self.web.page().setBackgroundColor(QColor("#0d131a"))

        self.channel = QWebChannel(self.web.page())
        self.bridge = WidgetBridge(self)
        self.channel.registerObject("bridge", self.bridge)
        self.web.page().setWebChannel(self.channel)

        html_path = self.app_dir / "widget.html"
        html_path.write_text(WIDGET_HTML, encoding="utf-8")
        self.web.load(QUrl.fromLocalFile(str(html_path.resolve())))
        layout.addWidget(self.web)

    def _setup_timers(self) -> None:
        self.refresh_timer = QTimer(self)
        self.refresh_timer.timeout.connect(lambda: self.sync_band(self.config["band"], force=False))
        self.refresh_timer.start(int(self.config["refresh_minutes"]) * 60 * 1000)

        self.weather_timer = QTimer(self)
        self.weather_timer.timeout.connect(lambda: self.refresh_weather(force_alerts=False))
        self.weather_timer.start(WEATHER_REFRESH_MS)

    def _emit_status(self, text: str, is_error: bool = False, auto_hide_ms: int = 0) -> None:
        self.bridge.statusUpdated.emit(
            json.dumps({"text": text, "is_error": is_error, "auto_hide_ms": auto_hide_ms})
        )

    def _emit_frames(self, band: str, frames: list[dict]) -> None:
        self.bridge.framesUpdated.emit(json.dumps({"band": band, "frames": frames}))

    def _emit_setting(self, partial: dict) -> None:
        self.bridge.settingUpdated.emit(json.dumps(partial))

    # ------------------------------------------------------------------
    # Arrastre y redimensionado nativos (cero lag de IPC)
    # ------------------------------------------------------------------
    def _is_vk_pressed(self, vk_code: int) -> bool:
        if sys.platform == "win32":
            return bool(ctypes.windll.user32.GetAsyncKeyState(vk_code) & 0x8000)
        btns = QApplication.mouseButtons()
        if vk_code == 0x02:
            return bool(btns & Qt.MouseButton.RightButton)
        return bool(btns & Qt.MouseButton.LeftButton)

    def _stop_poll(self) -> None:
        if self._poll_timer.isActive():
            self._poll_timer.stop()
        self._poll_mode = None

    def _on_poll_tick(self) -> None:
        if self._closing or not self._poll_mode or not self._is_vk_pressed(self._poll_vk):
            self._stop_poll()
            self._schedule_save_config()
            return
        cur = QCursor.pos()
        if cur == self._poll_last_cursor:
            return
        self._poll_last_cursor = cur
        dx = cur.x() - self._poll_cursor_start.x()
        dy = cur.y() - self._poll_cursor_start.y()
        if self._poll_mode == "move":
            self.move(self._poll_win_origin.x() + dx, self._poll_win_origin.y() + dy)
        elif self._poll_mode == "resize":
            self.resize(max(420, self._poll_win_size[0] + dx), max(300, self._poll_win_size[1] + dy))

    def start_poll_move(self, vk_code: int = 0x02) -> None:
        if self._closing:
            return
        self._stop_poll()
        self._poll_mode = "move"
        self._poll_vk = vk_code
        self._poll_cursor_start = QCursor.pos()
        self._poll_last_cursor = self._poll_cursor_start
        self._poll_win_origin = self.pos()
        self._poll_timer.start()

    def start_native_move(self) -> None:
        if self._closing:
            return
        self._stop_poll()
        handle = self.windowHandle()
        if handle is not None:
            try:
                if handle.startSystemMove():
                    return
            except Exception:
                pass
        self.start_poll_move(vk_code=0x01)

    def start_native_resize(self) -> None:
        if self._closing:
            return
        self._stop_poll()
        handle = self.windowHandle()
        if handle is not None:
            try:
                if handle.startSystemResize(Qt.Edge.BottomEdge | Qt.Edge.RightEdge):
                    return
            except Exception:
                pass
        self._poll_mode = "resize"
        self._poll_vk = 0x01
        self._poll_cursor_start = QCursor.pos()
        self._poll_last_cursor = self._poll_cursor_start
        self._poll_win_size = (self.width(), self.height())
        self._poll_timer.start()

    # ------------------------------------------------------------------
    # Tema GUI (QColorDialog nativo) y Autostart
    # ------------------------------------------------------------------
    def pick_gui_color(self, target: str) -> None:
        if target not in ("accent", "surface"):
            return
        key = "gui_accent" if target == "accent" else "gui_surface"
        title = "Color de acento" if target == "accent" else "Color de paneles"
        initial = self.config[key]

        dlg = QColorDialog(QColor(initial), self)
        dlg.setWindowTitle(title)
        dlg.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        dlg.currentColorChanged.connect(
            lambda c: self._emit_setting({key: c.name()}) if c.isValid() else None
        )
        if dlg.exec() == QColorDialog.DialogCode.Accepted:
            col = dlg.selectedColor()
            if col.isValid():
                self.config[key] = col.name().lower()
                self._schedule_save_config()
                self._emit_setting({key: self.config[key]})
                return
        self._emit_setting({key: initial})

    def set_gui_colors(self, accent: str, surface: str) -> None:
        self.config["gui_accent"] = sanitize_hex(accent, DEFAULT_CONFIG["gui_accent"])
        self.config["gui_surface"] = sanitize_hex(surface, DEFAULT_CONFIG["gui_surface"])
        self._schedule_save_config()
        self._emit_setting(
            {"gui_accent": self.config["gui_accent"], "gui_surface": self.config["gui_surface"]}
        )

    def toggle_autostart(self) -> None:
        desired = not bool(self.config["autostart"])
        ok, err = set_autostart_enabled(desired)
        if ok:
            self.config["autostart"] = desired
            self._schedule_save_config()
            self._emit_setting(
                {
                    "autostart": desired,
                    "settings_msg": "Inicio con el sistema activado." if desired else "Inicio con el sistema desactivado.",
                    "settings_err": False,
                }
            )
        else:
            self._emit_setting({"settings_msg": err, "settings_err": True})

    # ------------------------------------------------------------------
    # Clima y alertas meteorológicas (Open-Meteo + SMN CAP + NWS USA)
    # ------------------------------------------------------------------
    def _get_cached_frames(self, cache_key: str, count: int) -> list[dict]:
        mem = self._frames_mem_cache.get(cache_key)
        if mem is not None and len(mem) >= count:
            return mem[-count:]
        cache_dir = self.cache_root / cache_key
        frames = list_cached_frames(cache_dir, cache_key, self._http_base, count)
        if frames:
            self._frames_mem_cache[cache_key] = list_cached_frames(
                cache_dir, cache_key, self._http_base, max(count, KEEP_DISK_MIN)
            )
        return frames

    def _needs_sync(self, cache_key: str, rgb_count: int) -> bool:
        target = int(self.config["frame_count"])
        if rgb_count == 0:
            return True
        meta = read_json_safe(self.cache_root / cache_key / "meta.json")
        last_sync = float(meta.get("last_sync_ts", 0))
        available = int(meta.get("available_count", target))
        if (time.time() - last_sync) >= int(self.config["refresh_minutes"]) * 60:
            return True
        return rgb_count < min(target, available)

    def on_frontend_ready(self) -> None:
        self.sync_band(self.config["band"], force=False)
        self.refresh_weather(force_alerts=False)

    def _next_weather_gen(self) -> int:
        with self._state_lock:
            self._weather_gen += 1
            return self._weather_gen

    def refresh_weather(self, force_alerts: bool = False) -> None:
        gen = self._next_weather_gen()
        mode = self.config["weather_mode"]
        custom_lat = self.config.get("weather_lat")
        custom_lon = self.config.get("weather_lon")
        custom_label = self.config.get("weather_label") or ""
        custom_region = self.config.get("weather_region") or ""
        custom_country = self.config.get("weather_country") or ""
        fallback_lat = float(self.config["map_lat"])
        fallback_lon = float(self.config["map_lon"])
        threading.Thread(
            target=self._run_weather_fetch,
            args=(
                gen,
                mode,
                custom_lat,
                custom_lon,
                custom_label,
                custom_region,
                custom_country,
                fallback_lat,
                fallback_lon,
                None,
                force_alerts,
            ),
            daemon=True,
        ).start()

    def set_weather_auto_location(self) -> None:
        self.config["weather_mode"] = "auto"
        self.config["weather_query"] = ""
        self.config["weather_label"] = ""
        self.config["weather_region"] = ""
        self.config["weather_country"] = ""
        self.config["weather_lat"] = None
        self.config["weather_lon"] = None
        self._auto_geo = None
        self._schedule_save_config()
        self._emit_setting({"weather_mode": "auto", "weather_query": "", "weather_label": ""})
        self.refresh_weather(force_alerts=False)

    def set_weather_custom_location(self, query: str) -> None:
        clean = query.strip()
        if not clean:
            return
        gen = self._next_weather_gen()
        threading.Thread(
            target=self._run_weather_fetch,
            args=(
                gen,
                "custom",
                None,
                None,
                "",
                "",
                "",
                float(self.config["map_lat"]),
                float(self.config["map_lon"]),
                clean,
                True,
            ),
            daemon=True,
        ).start()

    def _resolve_auto_coords(
        self, session: requests.Session, fb_lat: float, fb_lon: float
    ) -> tuple[float, float, str, str, str]:
        if self._auto_geo is not None:
            return self._auto_geo

        try:
            r = session.get("https://ipwho.is/", timeout=8)
            if r.ok:
                data = r.json()
                if data.get("success") and data.get("latitude") is not None and data.get("longitude") is not None:
                    city = data.get("city") or ""
                    region = data.get("region") or ""
                    cc = (data.get("country_code") or "").upper()
                    label = f"{city}, {region}" if city and region and city != region else (city or region or "Local")
                    self._auto_geo = (float(data["latitude"]), float(data["longitude"]), label, region, cc)
                    return self._auto_geo
        except Exception:
            pass

        try:
            r = session.get("http://ip-api.com/json/?fields=status,lat,lon,city,regionName,countryCode", timeout=8)
            if r.ok:
                data = r.json()
                if data.get("status") == "success" and data.get("lat") is not None and data.get("lon") is not None:
                    city = data.get("city") or ""
                    region = data.get("regionName") or ""
                    cc = (data.get("countryCode") or "").upper()
                    label = f"{city}, {region}" if city and region and city != region else (city or region or "Local")
                    self._auto_geo = (float(data["lat"]), float(data["lon"]), label, region, cc)
                    return self._auto_geo
        except Exception:
            pass

        return fb_lat, fb_lon, "Ubicación del mapa", "", ""

    @staticmethod
    def _parse_xml_bytes(raw: bytes) -> ET.Element:
      cleaned = raw.lstrip(b"\xef\xbb\xbf \t\r\n")
      try:
        return ET.fromstring(cleaned)
      except ET.ParseError:
        txt = cleaned.decode("utf-8", errors="replace")
        txt = re.sub(r"<\?xml[^>]*\?>", "", txt, count=1)
        txt = re.sub(
          r"&(?!amp;|lt;|gt;|quot;|apos;|#\d+;|#x[0-9a-fA-F]+;)",
          "&amp;",
          txt,
        )
        return ET.fromstring(txt)

    def _load_smn_feed_alerts(self, session: requests.Session, force: bool) -> list[dict]:
      now_ts = time.time()
      with self._state_lock:
        if not force and (now_ts - self._smn_feed_ts) < ALERTS_CACHE_SECONDS and self._smn_feed_ts > 0:
          return list(self._smn_parsed_alerts)

      resp = session.get(
        SMN_CAP_FEED_URL,
        headers={"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"},
        timeout=12,
      )
      resp.raise_for_status()

      parsed_list: list[dict] = []
      detail_urls: list[str] = []
      seen_urls: set[str] = set()

      def _add_url(raw_u: str) -> None:
        if not raw_u:
          return
        u = html.unescape(raw_u.strip())
        low = u.lower()
        if not u or low.startswith(("#", "javascript:", "mailto:")):
          return
        full = urljoin(SMN_CAP_FEED_URL, u)
        if full.rstrip("/") == SMN_CAP_FEED_URL.rstrip("/"):
          return
        if low.endswith((".css", ".js", ".png", ".jpg", ".jpeg", ".gif", ".ico")):
          return
        if full not in seen_urls:
          seen_urls.add(full)
          detail_urls.append(full)

      # 1) Intento directo como XML (CAP inline o RSS/Atom)
      try:
        root = self._parse_xml_bytes(resp.content)
        if _xml_local(root.tag) == "alert":
          p = _parse_cap_alert_element(root)
          if p:
            parsed_list.append(p)
        else:
          for elem in root.iter():
            ename = _xml_local(elem.tag)
            if ename == "alert":
              p = _parse_cap_alert_element(elem)
              if p:
                parsed_list.append(p)
            elif ename in ("item", "entry"):
              cand_xml = ""
              cand_any = ""
              for child in elem:
                cname = _xml_local(child.tag)
                if cname == "link":
                  cand = (child.attrib.get("href", "") or child.text or "").strip()
                  if cand:
                    cand_any = cand_any or cand
                    if ".xml" in cand.lower() or "cap" in cand.lower():
                      cand_xml = cand
                elif cname == "enclosure":
                  enc = child.attrib.get("url", "").strip()
                  if enc:
                    cand_xml = cand_xml or enc
                elif cname == "guid":
                  g = (child.text or "").strip()
                  if g.startswith("http") and ".xml" in g.lower():
                    cand_xml = cand_xml or g
              _add_url(cand_xml or cand_any)
      except ET.ParseError:
        pass

      # 2) Respaldo HTML para la vista web de AR.php (botones "Ver XML CAP" / links .xml)
      if not parsed_list and not detail_urls:
        page_text = resp.content.decode(resp.encoding or "utf-8", errors="replace")
        for m in re.finditer(
          r'<a\b[^>]*\bhref\s*=\s*["\']([^"\']+)["\'][^>]*>(.*?)</a>',
          page_text,
          re.IGNORECASE | re.DOTALL,
        ):
          href, body = m.group(1), m.group(2)
          body_l = body.lower()
          if "ver xml" in body_l or "xml cap" in body_l or ".xml" in href.lower():
            _add_url(href)

        for m in re.finditer(
          r'\bhref\s*=\s*["\']([^"\']+\.xml(?:\?[^"\']*)?)["\']',
          page_text,
          re.IGNORECASE,
        ):
          _add_url(m.group(1))

        for m in re.finditer(
          r'(?:window\.open\s*\(|location\.href\s*=)\s*["\']([^"\']*(?:\.xml|cap)[^"\']*)["\']',
          page_text,
          re.IGNORECASE,
        ):
          _add_url(m.group(1))

      # 3) Descarga paralela de los XML CAP no cacheados
      to_fetch: list[str] = []
      for u in detail_urls[:80]:
        if u in self._smn_xml_cache:
          cached_p = self._smn_xml_cache[u]
          if cached_p:
            parsed_list.append(cached_p)
        else:
          to_fetch.append(u)

      def _fetch_single_cap(u: str) -> tuple[str, dict | None, bool]:
        try:
          dr = requests.get(
            u,
            headers={"User-Agent": USER_AGENT, "Accept": "application/xml,text/xml,*/*"},
            timeout=6,
          )
          if not dr.ok:
            return u, None, False
          droot = self._parse_xml_bytes(dr.content)
          if _xml_local(droot.tag) == "alert":
            return u, _parse_cap_alert_element(droot), True
          return u, None, True
        except Exception:
          return u, None, False

      if to_fetch and not (self._cancel_event.is_set() or self._closing):
        with ThreadPoolExecutor(max_workers=8) as pool:
          futures = [pool.submit(_fetch_single_cap, u) for u in to_fetch]
          try:
            for fut in as_completed(futures, timeout=12):
              if self._cancel_event.is_set() or self._closing:
                break
              u, parsed_item, cacheable = fut.result()
              if cacheable:
                self._smn_xml_cache[u] = parsed_item
              if parsed_item:
                parsed_list.append(parsed_item)
          except TimeoutError:
            pass

      if len(self._smn_xml_cache) > 150:
        self._smn_xml_cache = dict(list(self._smn_xml_cache.items())[-100:])

      if parsed_list or detail_urls:
        with self._state_lock:
          self._smn_feed_ts = time.time()
          self._smn_parsed_alerts = parsed_list
      return parsed_list

    def _fetch_alerts_for_location(
        self,
        session: requests.Session,
        lat: float,
        lon: float,
        city_label: str,
        region_hint: str,
        country_code: str,
        force: bool,
    ) -> tuple[list[dict], str, str]:
        if _is_in_argentina(lat, lon, country_code):
            try:
                raw_alerts = self._load_smn_feed_alerts(session, force=force)
            except Exception as exc:
              return [], "SMN Argentina", f"Error consultando SMN: {exc}"

            superseded: set[str] = set()
            for a in raw_alerts:
                for ref_id in a["refs"]:
                    superseded.add(ref_id)

            now_utc = datetime.now(timezone.utc)
            city_only = city_label.split(",", 1)[0].strip()
            matched: list[dict] = []
            seen_ids: set[str] = set()

            for a in raw_alerts:
                aid = a["id"]
                if aid and (aid in superseded or aid in seen_ids):
                    continue
                if a["msg_type"].lower() == "cancel":
                    continue
                exp = a["expires_dt"]
                if exp is not None and exp < now_utc:
                    continue
                area_match = _match_alert_location(a, lat, lon, city_only, region_hint)
                if not area_match:
                    continue
                level, rank, color = _classify_alert_level(
                    a["severity"], a["headline"], a["description"], a["params"]
                )
                if level == "Verde":
                    continue
                if aid:
                    seen_ids.add(aid)
                matched.append(
                    {
                        "event": a["event"],
                        "level": level,
                        "rank": rank,
                        "color": color,
                        "area": area_match[:80],
                        "expires_label": exp.astimezone(ARG_TZ).strftime("%d/%m %H:%M ART") if exp else "",
                        "description": (a["description"] or a["headline"] or "")[:360],
                        "instruction": (a["instruction"] or "")[:240],
                    }
                )
            matched.sort(key=lambda x: -x["rank"])
            note = "" if matched else f"Sin alertas vigentes para esta ubicación ({len(raw_alerts)} avisos activos revisados en AR)."
            return matched[:6], "SMN Argentina", note

        if country_code.upper() == "US":
            try:
                r = session.get(
                    NWS_ALERTS_URL,
                    params={"point": f"{lat:.4f},{lon:.4f}"},
                    timeout=8,
                )
                r.raise_for_status()
                feats = r.json().get("features") or []
                matched = []
                for f in feats[:6]:
                    props = f.get("properties") or {}
                    sev = props.get("severity") or ""
                    headline = props.get("headline") or ""
                    desc = props.get("description") or ""
                    level, rank, color = _classify_alert_level(sev, headline, desc, {})
                    exp_dt = _parse_iso_dt(props.get("expires") or "")
                    matched.append(
                        {
                            "event": props.get("event") or headline or "Weather Alert",
                            "level": level,
                            "rank": rank,
                            "color": color,
                            "area": (props.get("areaDesc") or "")[:80],
                            "expires_label": exp_dt.astimezone(ARG_TZ).strftime("%d/%m %H:%M ART") if exp_dt else "",
                            "description": (desc or headline)[:360],
                            "instruction": (props.get("instruction") or "")[:240],
                        }
                    )
                matched.sort(key=lambda x: -x["rank"])
                return matched, "NWS (NOAA)", ""
            except Exception:
                return [], "NWS (NOAA)", "No se pudo consultar NWS ahora."

        return [], "Sin alertas oficiales", "No hay alertas oficiales disponibles sin clave para esta región."

    def _run_weather_fetch(
        self,
        gen: int,
        mode: str,
        custom_lat,
        custom_lon,
        custom_label: str,
        custom_region: str,
        custom_country: str,
        fb_lat: float,
        fb_lon: float,
        search_query: str | None,
        force_alerts: bool,
    ) -> None:
        session = requests.Session()
        session.headers.update({"User-Agent": USER_AGENT})
        try:
            if search_query:
                geo = session.get(
                    "https://geocoding-api.open-meteo.com/v1/search",
                    params={"name": search_query, "count": 1, "language": "es", "format": "json"},
                    timeout=10,
                )
                geo.raise_for_status()
                results = geo.json().get("results") or []
                if not results:
                    if not self._closing:
                        self._signals.weather_ready.emit(
                            gen, {"is_error": True, "message": "No se encontró ese lugar."}
                        )
                    return
                top = results[0]
                lat = float(top["latitude"])
                lon = float(top["longitude"])
                region_hint = top.get("admin1") or ""
                country_code = (top.get("country_code") or "").upper()
                parts = [top.get("name", ""), country_code]
                label = ", ".join(p for p in parts if p) or search_query
                save_custom = {
                    "query": search_query,
                    "label": label,
                    "region": region_hint,
                    "country": country_code,
                    "lat": lat,
                    "lon": lon,
                }
            elif mode == "custom" and custom_lat is not None and custom_lon is not None:
                lat, lon = float(custom_lat), float(custom_lon)
                label = custom_label or f"{lat:.2f}, {lon:.2f}"
                region_hint = custom_region
                country_code = custom_country
                save_custom = None
            else:
                lat, lon, label, region_hint, country_code = self._resolve_auto_coords(session, fb_lat, fb_lon)
                save_custom = None

            if self._cancel_event.is_set() or self._closing:
                return

            fc = session.get(
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude": lat,
                    "longitude": lon,
                    "current": "temperature_2m,weather_code",
                    "timezone": "auto",
                },
                timeout=12,
            )
            fc.raise_for_status()
            cur = fc.json().get("current") or {}
            temp_raw = cur.get("temperature_2m")
            code_raw = cur.get("weather_code", 3)
            if temp_raw is None:
                raise ValueError("Respuesta sin temperatura")

            alerts, alerts_source, alerts_note = self._fetch_alerts_for_location(
                session, lat, lon, label, region_hint, country_code, force=force_alerts
            )

            payload = {
                "temp_c": int(round(float(temp_raw))),
                "condition": map_wmo_weather(int(code_raw)),
                "mode": "custom" if (save_custom or mode == "custom") else "auto",
                "label": label,
                "updated_at": datetime.now().strftime("%H:%M"),
                "is_error": False,
                "message": "Actualizado" if search_query else "",
                "alerts": alerts,
                "alerts_source": alerts_source,
                "alerts_note": alerts_note,
            }
            if save_custom:
                payload["_save_custom"] = save_custom
            if not self._closing:
                self._signals.weather_ready.emit(gen, payload)
        except Exception:
            if not self._cancel_event.is_set() and not self._closing:
                self._signals.weather_ready.emit(
                    gen, {"is_error": True, "message": "No se pudo consultar el clima."}
                )
        finally:
            session.close()

    def _on_weather_ready(self, gen: int, payload: dict) -> None:
        if gen != self._weather_gen:
            return
        save_custom = payload.pop("_save_custom", None)
        if save_custom:
            self.config["weather_mode"] = "custom"
            self.config["weather_query"] = save_custom["query"]
            self.config["weather_label"] = save_custom["label"]
            self.config["weather_region"] = save_custom["region"]
            self.config["weather_country"] = save_custom["country"]
            self.config["weather_lat"] = round(save_custom["lat"], 4)
            self.config["weather_lon"] = round(save_custom["lon"], 4)
            self._schedule_save_config()
            self._emit_setting(
                {
                    "weather_mode": "custom",
                    "weather_query": self.config["weather_query"],
                    "weather_label": self.config["weather_label"],
                }
            )
        self.bridge.weatherUpdated.emit(json.dumps(payload))

    # ------------------------------------------------------------------
    # Descarga y reproyección satelital GOES-19
    # ------------------------------------------------------------------
    def switch_band(self, band: str) -> None:
        if band not in BANDS:
            return
        self.config["band"] = band
        self._schedule_save_config()
        self._emit_setting({"band": band})
        self._emit_status("")
        self.sync_band(band, force=False)

    def set_quality(self, quality: str) -> None:
        if quality not in ("high", "fast") or quality == self.config["quality"]:
            return
        self.config["quality"] = quality
        self._schedule_save_config()
        self._emit_setting({"quality": quality})
        self.sync_band(self.config["band"], force=False)

    def sync_band(self, band: str, force: bool = False) -> None:
        quality = self.config["quality"]
        cache_key = self._cache_key(band, quality)
        target_count = int(self.config["frame_count"])
        cached = self._get_cached_frames(cache_key, target_count)
        if band == self.config["band"]:
            self._emit_frames(band, cached)

        if not force and not self._needs_sync(cache_key, len(cached)):
            return

        with self._state_lock:
            if cache_key in self._active_syncs:
                if force and band == self.config["band"]:
                    self._emit_status(f"Actualizando {BANDS[band]}...", False, 2000)
                return
            self._active_syncs.add(cache_key)

        threading.Thread(
            target=self._run_sync_task,
            args=(band, quality, cache_key, target_count),
            daemon=True,
        ).start()

    def _run_sync_task(self, band: str, quality: str, cache_key: str, frame_count: int) -> None:
        cache_dir = self.cache_root / cache_key
        cache_dir.mkdir(parents=True, exist_ok=True)
        meta_path = cache_dir / "meta.json"
        meta = read_json_safe(meta_path)
        url = BASE_URL.format(band=band)
        out_w = get_out_width(quality)
        session = requests.Session()
        session.headers.update({"User-Agent": USER_AGENT})

        headers = {}
        if meta.get("etag"):
            headers["If-None-Match"] = meta["etag"]
        if meta.get("last_modified"):
            headers["If-Modified-Since"] = meta["last_modified"]

        def download_and_warp(remote_fname: str, local_name: str) -> None:
            if self._cancel_event.is_set():
                return
            dest = cache_dir / local_name
            if dest.exists() and dest.stat().st_size > 0:
                return
            r = session.get(url + remote_fname, timeout=60)
            r.raise_for_status()
            raw = r.content
            r.close()
            reproject_fd_to_mercator_jpg(raw, dest, out_w)
            del raw

        try:
            if not self._closing:
                self._signals.progress.emit(cache_key, f"Consultando {BANDS[band]} Full Disk...")

            resp = session.get(url, headers=headers, timeout=45)
            if self._cancel_event.is_set():
                return

            if resp.status_code == 304:
                meta["last_sync_ts"] = time.time()
                write_json_atomic(meta_path, meta)
                frames = list_cached_frames(cache_dir, cache_key, self._http_base, frame_count)
                if not self._closing:
                    self._signals.frames_ready.emit(cache_key, frames, True)
                return

            resp.raise_for_status()
            pattern = re.compile(
                rf'href="(\d{{11,14}}_GOES19-ABI-FD-{band}-(\d+x\d+)\.jpg)"',
                re.IGNORECASE,
            )
            matches = pattern.findall(resp.text)
            if not matches:
                if not self._closing:
                    self._signals.failed.emit(cache_key, f"Sin imágenes Full Disk para B{band}.")
                return

            chosen_res = choose_fd_resolution(list({res for _, res in matches}), quality)
            all_files = sorted({fname for fname, res in matches if res == chosen_res})

            pairs = [(fn, f"{fn.split('_', 1)[0]}_GOES19-FD-{band}-{quality}.jpg") for fn in all_files]
            latest_pairs = pairs[-frame_count:]
            keep_set = {loc for _, loc in pairs[-max(frame_count, KEEP_DISK_MIN) :]}

            missing = [
                (rem, loc)
                for rem, loc in latest_pairs
                if not (cache_dir / loc).exists() or (cache_dir / loc).stat().st_size == 0
            ]

            if missing:
                total = len(missing)
                if not any(cache_dir.glob("*.jpg")):
                    missing = [missing[-1]] + missing[:-1]

                for idx, (rem, loc) in enumerate(missing, start=1):
                    if self._cancel_event.is_set():
                        return
                    if not self._closing:
                        self._signals.progress.emit(
                            cache_key, f"B{band}: {idx}/{total} ({chosen_res} → Mercator)"
                        )
                    download_and_warp(rem, loc)
                    if idx == 1 and not self._closing:
                        self._signals.frames_ready.emit(
                            cache_key,
                            list_cached_frames(cache_dir, cache_key, self._http_base, frame_count),
                            False,
                        )

            for old in cache_dir.glob("*.jpg"):
                if old.name not in keep_set:
                    try:
                        old.unlink()
                    except OSError:
                        pass

            write_json_atomic(
                meta_path,
                {
                    "last_sync_ts": time.time(),
                    "chosen_res": chosen_res,
                    "available_count": len(all_files),
                    "etag": resp.headers.get("ETag", ""),
                    "last_modified": resp.headers.get("Last-Modified", ""),
                },
            )

            if not self._closing:
                self._signals.frames_ready.emit(
                    cache_key,
                    list_cached_frames(cache_dir, cache_key, self._http_base, frame_count),
                    True,
                )
        except Exception as exc:
            if not self._cancel_event.is_set() and not self._closing:
                self._signals.failed.emit(cache_key, f"Error B{band}: {exc}")
        finally:
            session.close()
            gc.collect()
            if not self._closing:
                self._signals.finished.emit(cache_key)

    def _on_sync_progress(self, cache_key: str, msg: str) -> None:
        if cache_key == self._cache_key(self.config["band"]):
            self._emit_status(msg, False)

    def _on_sync_frames(self, cache_key: str, frames: list, is_final: bool) -> None:
        band = cache_key.split("_", 1)[0]
        if is_final:
            self._frames_mem_cache[cache_key] = list_cached_frames(
                self.cache_root / cache_key,
                cache_key,
                self._http_base,
                max(int(self.config["frame_count"]), KEEP_DISK_MIN),
            )
        if cache_key == self._cache_key(self.config["band"]):
            self._emit_frames(band, frames)
            if is_final:
                self._emit_status("Alineado y actualizado", False, 1600)

    def _on_sync_failed(self, cache_key: str, msg: str) -> None:
        if cache_key == self._cache_key(self.config["band"]):
            self._emit_status(msg, True, 6000)

    def _on_sync_finished(self, cache_key: str) -> None:
        with self._state_lock:
            self._active_syncs.discard(cache_key)

    def set_frame_count(self, count: int) -> None:
        count = max(2, min(48, int(count)))
        self.config["frame_count"] = count
        self._schedule_save_config()
        self._emit_setting({"frame_count": count})
        self.sync_band(self.config["band"], force=False)

    def set_refresh_minutes(self, minutes: int) -> None:
        minutes = max(5, min(240, int(minutes)))
        self.config["refresh_minutes"] = minutes
        self.refresh_timer.start(minutes * 60 * 1000)
        self._schedule_save_config()
        self._emit_setting({"refresh_minutes": minutes})

    def set_base_map(self, style: str) -> None:
        if style not in VALID_BASE_MAPS:
            return
        self.config["base_map"] = style
        self._schedule_save_config()
        self._emit_setting({"base_map": style})

    def set_overlay_opacity(self, opacity: float) -> None:
        self.config["overlay_opacity"] = max(0.0, min(1.0, float(opacity)))
        self._schedule_save_config()

    def set_blend_mode(self, mode: str) -> None:
        if mode not in ("screen", "normal"):
            return
        self.config["blend_mode"] = mode
        self._schedule_save_config()
        self._emit_setting({"blend_mode": mode})

    def toggle_labels_on_top(self) -> None:
        self.config["labels_on_top"] = not bool(self.config["labels_on_top"])
        self._schedule_save_config()
        self._emit_setting({"labels_on_top": self.config["labels_on_top"]})

    def set_transparency_settings(self, enabled: bool, cut_ir: int, cut_wv: int, feather: int) -> None:
        self.config["auto_transparent"] = bool(enabled)
        self.config["bg_cut_ir"] = max(20, min(220, int(cut_ir)))
        self.config["bg_cut_wv"] = max(20, min(220, int(cut_wv)))
        self.config["bg_feather"] = max(10, min(90, int(feather)))
        self._schedule_save_config()

    def save_offsets(self, dlat: float, dlon: float) -> None:
        self.config["offset_lat"] = round(float(dlat), 2)
        self.config["offset_lon"] = round(float(dlon), 2)
        self._schedule_save_config()

    def save_map_view(self, lat: float, lon: float, zoom: float) -> None:
        self.config["map_lat"] = round(float(lat), 5)
        self.config["map_lon"] = round(float(lon), 5)
        self.config["map_zoom"] = round(float(zoom), 2)
        self._schedule_save_config()

    def toggle_pin(self) -> None:
        self.config["pinned_to_desktop"] = not self.config["pinned_to_desktop"]
        self._schedule_save_config()
        self._emit_setting({"pinned_to_desktop": self.config["pinned_to_desktop"]})
        QTimer.singleShot(0, lambda: self._apply_window_flags(show_after=True))

    # ------------------------------------------------------------------
    # Cierre limpio y terminación garantizada del proceso
    # ------------------------------------------------------------------
    def _shutdown_httpd_fast(self) -> None:
        def _stop():
            try:
                self._httpd.shutdown()
            except Exception:
                pass
            try:
                self._httpd.server_close()
            except Exception:
                pass

        t = threading.Thread(target=_stop, daemon=True)
        t.start()
        t.join(timeout=0.25)

    def force_quit(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._cancel_event.set()
        self._stop_poll()
        self.refresh_timer.stop()
        self.weather_timer.stop()
        self._save_timer.stop()
        self._flush_config()
        self.hide()
        self._shutdown_httpd_fast()
        try:
            self.web.stop()
            page = self.web.page()
            if page is not None:
                page.deleteLater()
            self.web.close()
            self.web.deleteLater()
        except Exception:
            pass
        # Garantía final si un subproceso/socket bloquea el cierre normal
        guard = threading.Timer(0.6, lambda: os._exit(0))
        guard.daemon = True
        guard.start()
        app = QApplication.instance()
        if app is not None:
            app.quit()
        else:
            os._exit(0)

    def closeEvent(self, event) -> None:
        if not self._closing:
            event.accept()
            self.force_quit()
            return
        super().closeEvent(event)


if __name__ == "__main__":
    data_dir = get_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    install_error_logger(data_dir)

    _instance_guard = acquire_single_instance(data_dir)
    if _instance_guard is None:
        sys.exit(0)

    app = QApplication(sys.argv)
    app.setApplicationName("GOES19DesktopWidget")
    app.setOrganizationName("crysuchi")
    app.setQuitOnLastWindowClosed(False)

    icon_path = get_resource_dir() / "icon.ico"
    if icon_path.exists():
        app.setWindowIcon(QIcon(str(icon_path)))

    w = GoesMapWidget()
    w.show()
    w._apply_rounded_corners()
    exit_code = app.exec()
    os._exit(exit_code)