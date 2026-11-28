"""
Module Carrier Service: Hỗ trợ tra cứu vận đơn đa hãng (SPX, VNPost/EMS, GHTK, LEX, J&T, FUTA)
và nhận diện thông báo rõ các hãng chưa hỗ trợ tự động (ViettelPost, GHN, BEST Express).
Chuẩn hóa dữ liệu hành trình, tự động nhận diện hãng và format giao diện thông báo đồng bộ.
"""

import os
import re
import ssl
import html
import time
import json
import io
import base64
import threading
import logging
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any, List, Tuple

# Xử lý hình ảnh và OCR cho hệ thống giải Captcha đa hãng tự động
try:
    from PIL import Image, ImageEnhance
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

# Sử dụng curl_cffi nếu có, fallback về urllib
try:
    from curl_cffi import requests as cffi_requests
    HAS_CURL_CFFI = True
except ImportError:
    HAS_CURL_CFFI = False
    import urllib.request
    import urllib.error

# Import trực tiếp logic từ spx_service
from spx_service import (
    fetch_spx_tracking as _fetch_spx_internal,
    format_timestamp,
    translate_spx_status,
    estimate_delivery_date,
    VN_TZ
)

logger = logging.getLogger(__name__)

# Cấu hình OCR siêu nhẹ:
# - VNPost: Sử dụng Tesseract OCR siêu nhẹ (giải trong 0.04s, RAM cực thấp)
try:
    import pytesseract
    HAS_PYTESSERACT = True
    if os.name == 'nt':
        win_tess = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
        if os.path.exists(win_tess):
            pytesseract.pytesseract.tesseract_cmd = win_tess
except ImportError:
    HAS_PYTESSERACT = False

def _solve_captcha_image(img_bytes: bytes, carrier: str = "GENERIC") -> str:
    """Hàm giải Captcha tự động bằng Tesseract OCR siêu tốc (chuyên dụng cho VNPost)."""
    if not img_bytes:
        return ""

    if HAS_PYTESSERACT and HAS_PIL:
        try:
            img = Image.open(io.BytesIO(img_bytes))
            w, h = img.size
            resized = img.resize((w * 3, h * 3), Image.LANCZOS)
            gray = resized.convert('L')
            enh = ImageEnhance.Contrast(gray).enhance(2.5)
            bw = enh.point(lambda p: 0 if p < 160 else 255)
            config = '--psm 7 -c tessedit_char_whitelist=0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ'
            raw_text = pytesseract.image_to_string(bw, config=config).strip()
            clean = re.sub(r'[^a-zA-Z0-9]', '', raw_text)
            if len(clean) == 4:
                return clean
        except Exception as e:
            logger.debug(f"Tesseract OCR error: {e}")

    return ""

# Tên và biểu tượng đại diện cho các hãng vận chuyển
CARRIER_NAMES = {
    "SPX": "SPX Express",
    "VNPOST": "VNPost / EMS",
    "GHTK": "GHTK",
    "LEX": "LEX / Lazada Express",
    "JT": "J&T Express",
    "FUTA": "FUTA Express",
    "VTP": "ViettelPost",
    "GHN": "GHN",
    "BEST": "BEST Express",
    "UNKNOWN": "Vận chuyển"
}

CARRIER_ICONS = {
    "SPX": "🔔",
    "VNPOST": "📮",
    "GHTK": "⚡",
    "LEX": "🟣",
    "JT": "🚚",
    "FUTA": "🟠",
    "VTP": "🔴",
    "GHN": "🟧",
    "BEST": "🟡",
    "UNKNOWN": "📦"
}

CARRIER_URL_TEMPLATES = {
    "SPX": "https://spx.vn/track?{code}",
    "VNPOST": "https://ems.com.vn/tra-cuu-buu-gui?code={code}",
    "GHTK": "https://i.ghtk.vn/{code}",
    "LEX": "https://lex.vn/tracking",
    "JT": "https://jtexpress.vn/vi/tracking",
    "FUTA": "https://futaexpress.vn/",
    "VTP": "https://viettelpost.com.vn/tra-cuu-hanh-trinh-don/?order={code}",
    "GHN": "https://donhang.ghn.vn/?order_code={code}",
    "BEST": "https://www.best-inc.vn/track"
}

# Các hãng bị chặn Captcha / WAF / IP không hỗ trợ theo dõi tự động miễn phí
UNSUPPORTED_CARRIERS = {"VTP", "GHN", "BEST"}

UNSUPPORTED_SHORT_MESSAGES = {
    "VTP": "Đơn hàng của vtpost không hỗ trợ",
    "GHN": "Đơn hàng của GHN không hỗ trợ tự động (yêu cầu Cloudflare Captcha)",
    "BEST": "Đơn hàng của BEST Express không hỗ trợ tự động (yêu cầu Captcha)"
}

def get_unsupported_message(carrier: str, code: str = "") -> str:
    """Trả về thông báo HTML sạch (không link web) cho các hãng chưa hỗ trợ tự động."""
    c = (carrier or "").upper()
    short = UNSUPPORTED_SHORT_MESSAGES.get(c, f"Đơn hàng của {CARRIER_NAMES.get(c, c)} không hỗ trợ")
    if code:
        return f"❌ <b>{html.escape(short)}.</b>\n📦 Mã đơn: <code>{html.escape(code)}</code>"
    return f"❌ <b>{html.escape(short)}.</b>"

def format_check_command(code: str) -> str:
    """Chuyển mã vận đơn thành lệnh /check_... bấm được trên Telegram (thay '-' và '.' thành '_')."""
    safe = re.sub(r'[^A-Za-z0-9_]', '_', (code or "").strip().upper())
    return f"/check_{safe}"

def normalize_quick_code(raw_code: str) -> str:
    """Khôi phục mã vận đơn gốc từ lệnh nhanh /check_... (VD: 842607609676_3900 -> 842607609676-3900)."""
    clean = (raw_code or "").strip().upper()
    if not clean:
        return clean
    # Khôi phục hậu tố -4 số cuối SĐT hoặc -001..-999 (J&T, LEX, GHN, BEST) hoặc -1..-99 (FUTA)
    if re.match(r'^\d{12}_\d{4}$', clean):
        return clean[:-5] + "-" + clean[-4:]
    if re.match(r'^8\d{11}_\d{3}$', clean):
        return clean[:-4] + "-" + clean[-3:]
    if re.match(r'^(?:LEXVN\d{8,14}|LMP\d{8,14}[A-Z]{0,4}|VNMP[A-Z0-9]{8,14}|LZD[A-Z0-9]{8,14})_\d{4}$', clean):
        return clean[:-5] + "-" + clean[-4:]
    if re.match(r'^FX\d{9,15}_\d{1,3}$', clean):
        parts = clean.rsplit("_", 1)
        return f"{parts[0]}-{parts[1]}"
    if re.match(r'^(?:848|648)\d{11}_\d{4}$', clean):
        return clean[:-5] + "-" + clean[-4:]
    if re.match(r'^(?:GHN|VNGH)[A-Z0-9]{6,14}_\d{4}$', clean):
        return clean[:-5] + "-" + clean[-4:]
    if re.match(r'^(?=[A-Z0-9]*[A-Z])(?=[A-Z0-9]*\d)[A-Z0-9]{6,10}_\d{4}$', clean):
        return clean[:-5] + "-" + clean[-4:]
    return clean

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8"
}

def parse_datetime_to_timestamp(dt_str: Any) -> int:
    """Chuyển đổi các định dạng chuỗi ngày giờ tiếng Việt hoặc ISO sang Unix timestamp (UTC+7)."""
    if not dt_str:
        return 0
    if isinstance(dt_str, (int, float)):
        return int(dt_str) if dt_str < 1e11 else int(dt_str / 1000)
    
    clean_str = str(dt_str).strip()
    
    # 1. Thử phân tích cú pháp chuẩn ISO (hỗ trợ múi giờ như 2026-10-20T16:06:03+07:00)
    try:
        dt = datetime.fromisoformat(clean_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=VN_TZ)
        return int(dt.timestamp())
    except Exception:
        pass

    # 2. Thử các định dạng ngày tháng tiếng Việt thông dụng
    formats = [
        "%d/%m/%Y %H:%M:%S",
        "%d/%m/%Y %H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%SZ",
        "%d-%m-%Y %H:%M:%S",
        "%d-%m-%Y %H:%M",
        "%d/%m/%Y",
        "%Y-%m-%d"
    ]
    for fmt in formats:
        try:
            dt = datetime.strptime(clean_str, fmt)
            dt = dt.replace(tzinfo=VN_TZ)
            return int(dt.timestamp())
        except Exception:
            continue
            
    return int(time.time())

def detect_carrier(code: str) -> str:
    """
    Tự động nhận diện hãng vận chuyển dựa trên định dạng mã vận đơn:
    - SPX: SPXVN..., SLS..., SPX...
    - LEX: LEXVN..., LMP...VNA, VNMP..., LZD... (hỗ trợ kèm -4SốCuốiSĐT)
    - FUTA: FX + 9-15 số (có thể kèm -1, -2) hoặc FM...
    - VNPost/EMS: Chuẩn UPU 13 ký tự (2 chữ cái đầu, 9 số, 2 chữ cái đuôi) hoặc đầu EMS, VNPOST
    - GHTK: S + 6-16 số, S.xxx hoặc GHTK...
    - BEST (không hỗ trợ): 14 số đầu 848 / 648 (có thể kèm -4SốCuốiSĐT)
    - J&T Express: 12 số kèm -4SốCuốiSĐT (VD: 842607609676-3900), kiện con 8...+11 số kèm -001..-999,
      hoặc 12 số đầu 8 (nhắc bổ sung 4 số cuối SĐT)
    - GHN (không hỗ trợ): GHN.../VNGH... hoặc 6-10 ký tự chữ+số kèm -4SốCuốiSĐT (VD: GRQ7NHUF-3690)
    - ViettelPost (không hỗ trợ): VT..., VTP... hoặc dãy 10-12 số còn lại
    """
    clean = (code or "").strip().upper()
    if not clean:
        return "UNKNOWN"

    # 1. SPX Express
    if clean.startswith("SPXVN") or clean.startswith("SLS") or (clean.startswith("SPX") and len(clean) >= 8):
        return "SPX"

    # 2. LEX / Lazada Express (hỗ trợ cả MãĐơn lẫn MãĐơn-4SốCuốiSĐT)
    base_lex = re.sub(r'-\d{4}$', '', clean)
    if (
        re.match(r'^LEXVN\d{8,14}$', base_lex)
        or re.match(r'^LMP\d{8,14}[A-Z]{0,4}$', base_lex)
        or re.match(r'^VNMP[A-Z0-9]{8,14}$', base_lex)
        or re.match(r'^LZD[A-Z0-9]{8,14}$', base_lex)
    ):
        return "LEX"

    # 3. FUTA Express (Phương Trang)
    if re.match(r'^FX\d{9,15}(?:-\d{1,3})?$', clean) or re.match(r'^FM[A-Z0-9]{8,20}$', clean):
        return "FUTA"

    # 4. VNPost / EMS: Định dạng UPU S10 (2 chữ cái, 9 số, 2 chữ cái) hoặc tiền tố bưu điện
    if re.match(r'^[A-Z]{2}\d{9}[A-Z]{2}$', clean):
        return "VNPOST"
    if (clean.startswith("EMS") or clean.startswith("VNPOST")) and len(clean) >= 8:
        return "VNPOST"

    # 5. GHTK: Bắt đầu bằng S theo sau là số (tối thiểu 6 chữ số), S.xxx hoặc GHTK
    if clean.startswith("GHTK") and len(clean) >= 8:
        return "GHTK"
    if re.match(r'^S\d{6,16}$', clean) or (clean.startswith("S.") and len(clean) >= 6):
        return "GHTK"

    # 6. BEST Express (14 chữ số đầu 848 hoặc 648, có thể kèm -4SốCuốiSĐT)
    if re.match(r'^(?:848|648)\d{11}(?:-\d{4})?$', clean):
        return "BEST"

    # 7. J&T Express VN
    if re.match(r'^\d{12}-\d{4}$', clean):
        return "JT"
    if re.match(r'^8\d{11}-(?:00[1-9]|0[1-9]\d|[1-9]\d{2})$', clean):
        return "JT"
    if re.match(r'^8\d{11}$', clean):
        return "JT"

    # 8. GHN (Giao Hàng Nhanh)
    if re.match(r'^(?:GHN|VNGH)[A-Z0-9]{6,14}(?:-\d{4})?$', clean):
        return "GHN"
    if re.match(r'^(?=[A-Z0-9]*[A-Z])(?=[A-Z0-9]*\d)[A-Z0-9]{6,10}-\d{4}$', clean):
        return "GHN"

    # 9. ViettelPost: Bắt đầu bằng VT / VTP kèm số hoặc dãy số 10-12 số còn lại
    if (clean.startswith("VT") or clean.startswith("VTP")) and len(clean) >= 7 and re.search(r'\d', clean):
        return "VTP"
    if re.match(r'^\d{10,12}$', clean):
        return "VTP"

    return "UNKNOWN"

def get_tracking_url(code: str, carrier: str = None) -> str:
    """Tạo đường link tra cứu chính hãng trực tiếp từ mã vận đơn."""
    clean_code = (code or "").strip()
    c = carrier or detect_carrier(clean_code)
    template = CARRIER_URL_TEMPLATES.get(c, CARRIER_URL_TEMPLATES["SPX"])
    return template.format(code=clean_code)

def _http_get(url: str, headers: dict = None, timeout: int = 12, verify: bool = True) -> Optional[str]:
    """Helper gửi HTTP GET request với fallback giữa curl_cffi và urllib."""
    req_headers = {**DEFAULT_HEADERS, **(headers or {})}
    if HAS_CURL_CFFI:
        try:
            session = cffi_requests.Session(impersonate="chrome124")
            resp = session.get(url, headers=req_headers, timeout=timeout, verify=verify)
            if resp.status_code == 200:
                return resp.text
            logger.debug(f"HTTP GET {url} returned {resp.status_code}")
            return None
        except Exception as e:
            logger.debug(f"curl_cffi error on {url}: {e}, trying urllib")

    try:
        import urllib.request
        req = urllib.request.Request(url, headers=req_headers)
        ctx = None if verify else ssl._create_unverified_context()
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            if resp.status == 200:
                return resp.read().decode("utf-8", errors="ignore")
    except Exception as e:
        logger.error(f"HTTP GET error for {url}: {e}")

    return None

def _http_post_json(url: str, payload: dict, headers: dict = None, timeout: int = 12, verify: bool = True) -> Optional[dict]:
    """Helper gửi HTTP POST JSON request với fallback giữa curl_cffi và urllib."""
    req_headers = {
        **DEFAULT_HEADERS,
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        **(headers or {})
    }
    if HAS_CURL_CFFI:
        try:
            session = cffi_requests.Session(impersonate="chrome124")
            resp = session.post(url, json=payload, headers=req_headers, timeout=timeout, verify=verify)
            if resp.status_code == 200:
                return resp.json()
            logger.debug(f"HTTP POST {url} returned {resp.status_code}")
            return None
        except Exception as e:
            logger.debug(f"curl_cffi POST error on {url}: {e}, trying urllib")

    try:
        import urllib.request
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
        ctx = None if verify else ssl._create_unverified_context()
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            if resp.status == 200:
                raw = resp.read().decode("utf-8", errors="ignore")
                return json.loads(raw)
    except Exception as e:
        logger.error(f"HTTP POST JSON error for {url}: {e}")

    return None

def _extract_val(d: dict, *keys, default: str = "") -> str:
    """Trích xuất linh hoạt giá trị từ dict hỗ trợ nhiều kiểu đặt tên key hoa/thường."""
    if not isinstance(d, dict):
        return default
    for k in keys:
        if k in d and d[k] is not None:
            return str(d[k]).strip()
    d_lower = {str(k).lower(): v for k, v in d.items() if v is not None}
    for k in keys:
        kl = str(k).lower()
        if kl in d_lower:
            return str(d_lower[kl]).strip()
    return default

# ==============================================================================
# 1. TRA CỨU VNPOST / EMS
# ==============================================================================
def _fetch_vnpost_portal_live(clean_code: str) -> Optional[Dict[str, Any]]:
    """
    Tra cứu VNPost trực tiếp qua cổng vnpost.vn với Tesseract OCR siêu nhẹ
    (chuyên dụng cho các mã bưu kiện UPU/bưu phẩm như CQ..., CC..., CP..., RN...).
    """
    if not HAS_CURL_CFFI or not HAS_PIL:
        return None

    try:
        session = cffi_requests.Session(impersonate="chrome124")
    except Exception as e:
        logger.error(f"Cannot initialize curl_cffi session for VNPost: {e}")
        return None

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Referer": "https://vnpost.vn/vi",
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "application/json, text/plain, */*"
    }

    try:
        session.get("https://vnpost.vn/vi", headers=headers, timeout=8)
    except Exception:
        pass

    for attempt in range(8):
        try:
            r_cap = session.get("https://vnpost.vn/handle-captcha/refresh-captcha", headers=headers, timeout=8)
            if r_cap.status_code != 200:
                continue
            cap_url = r_cap.json().get("captcha")
            if not cap_url:
                continue
            img_resp = session.get(cap_url, headers=headers, timeout=8)
            if img_resp.status_code != 200:
                continue

            captcha_text = _solve_captcha_image(img_resp.content, carrier="VNPOST")
            if len(captcha_text) != 4:
                continue

            track_url = f"https://vnpost.vn/postcode/thong-tin?post_code={clean_code}&captcha={captcha_text}"
            r_track = session.get(track_url, headers=headers, timeout=10)
            if r_track.status_code == 200:
                try:
                    data = r_track.json()
                    if data.get("info") or data.get("locate"):
                        return data
                except Exception:
                    continue
        except Exception as e:
            logger.debug(f"VNPost live attempt {attempt+1} error: {e}")
            continue

    return None

def _parse_myems_data(clean_code: str, data: dict, label: str = "") -> Optional[Dict[str, Any]]:
    """Parse dữ liệu từ API myems.vn sang schema tracking thống nhất."""
    list_dinh_vi = data.get("List_TBL_DINH_VI") or []
    list_delivery = data.get("List_TBL_DELIVERY") or []
    tbl_info = data.get("TBL_INFO") or {}
    
    if not list_dinh_vi and not list_delivery and not tbl_info:
        return None
        
    history: List[Dict[str, Any]] = []
    
    for item in list_dinh_vi:
        if not isinstance(item, dict):
            continue
        dt_str = _extract_val(item, "DATE_TIME", "NgayGio", "DateTime", "Date", "TIME", "ThoiGian")
        pos = _extract_val(item, "POS_NAME", "POST_OFFICE", "Location", "TEN_BUU_CUC", "BuuCuc", "DiaDiem")
        status = _extract_val(item, "STATUS_NAME", "STATUS", "TRANG_THAI", "MoTa", "Description", "TrangThai", "NOTE", "GhiChu")
        ts = parse_datetime_to_timestamp(dt_str)
        history.append({
            "status": status or "Đang vận chuyển",
            "time": format_timestamp(ts) if ts else dt_str,
            "timestamp": ts,
            "location": pos,
            "message": status
        })
        
    delivery_success = False
    for item in list_delivery:
        if not isinstance(item, dict):
            continue
        dt_str = _extract_val(item, "DATE_TIME", "NgayGio", "DateTime", "Date", "TIME")
        pos = _extract_val(item, "POS_NAME", "POST_OFFICE", "Location", "BUU_TA", "DELIVERY_MAN")
        deliv_res = _extract_val(item, "DELIVERY_RESULT", "STATUS_NAME", "TRANG_THAI_PHAT", "STATUS", "KetQuaPhat")
        receiver = _extract_val(item, "RECEIVER_NAME", "NGUOI_NHAN", "NguoiNhan")
        
        status_line = deliv_res or "Phát hàng"
        if receiver:
            status_line += f" (Người nhận: {receiver})"
            
        ts = parse_datetime_to_timestamp(dt_str)
        history.append({
            "status": status_line,
            "time": format_timestamp(ts) if ts else dt_str,
            "timestamp": ts,
            "location": pos,
            "message": status_line
        })
        
        deliv_lower = deliv_res.lower()
        if any(w in deliv_lower for w in ["thành công", "đã phát", "ký nhận", "delivered"]):
            delivery_success = True
            
    history.sort(key=lambda x: x.get("timestamp") or 0)
    latest_event = history[-1] if history else {}
    
    latest_status = latest_event.get("status") or "Đang vận chuyển"
    latest_time = latest_event.get("timestamp") or 0
    latest_loc = latest_event.get("location") or ""
    
    status_lower = latest_status.lower()
    is_delivered = delivery_success or any(w in status_lower for w in [
        "phát thành công", "đã phát", "giao thành công", "đã giao", "người nhận đã ký", "ký nhận", "buyer received"
    ])
    is_cancelled = any(w in status_lower for w in [
        "chuyển hoàn", "hủy", "trả lại", "không phát được", "chuyển trả", "returned", "cancelled"
    ])
    is_completed = is_delivered or is_cancelled
    
    edd = ""
    if not is_completed and history:
        first_ts = history[0].get("timestamp") or 0
        if first_ts:
            edd_dt = datetime.fromtimestamp(first_ts + 3 * 86400, tz=VN_TZ)
            edd = f"~{edd_dt.strftime('%d/%m')}"
            
    return {
        "carrier": "VNPOST",
        "carrier_name": CARRIER_NAMES["VNPOST"],
        "tracking_number": clean_code,
        "label": label or "",
        "latest_status": latest_status,
        "timestamp": latest_time,
        "location": latest_loc,
        "estimated_delivery": edd or None,
        "is_delivered": is_delivered,
        "is_completed": is_completed,
        "is_cancelled": is_cancelled,
        "history": history,
        "tracking_url": get_tracking_url(clean_code, "VNPOST")
    }

def _parse_vnpost_portal_data(clean_code: str, data: dict, label: str = "") -> Optional[Dict[str, Any]]:
    """Chuyển đổi dữ liệu từ cổng tra cứu vnpost.vn sang schema tracking thống nhất."""
    info = data.get("info") or {}
    locates = data.get("locate") or []
    if not locates and not info:
        return None

    history: List[Dict[str, Any]] = []
    for item in locates:
        if not isinstance(item, dict):
            continue
        dt_str = item.get("TraceDate") or f"{item.get('Date', '')} {item.get('TimeDetail', '')}".strip()
        ts = parse_datetime_to_timestamp(dt_str)
        st_text = item.get("StatusText") or "Đang vận chuyển"
        loc = item.get("VI_TRI") or ""
        history.append({
            "status": st_text,
            "time": format_timestamp(ts) if ts else dt_str,
            "timestamp": ts,
            "location": loc,
            "message": st_text
        })

    history.sort(key=lambda x: x.get("timestamp") or 0)
    latest_event = history[-1] if history else {}
    latest_status = latest_event.get("status") or "Đang vận chuyển"
    latest_time = latest_event.get("timestamp") or int(time.time())
    latest_loc = latest_event.get("location") or info.get("BC_GUI") or ""

    st_lower = latest_status.lower()
    is_delivered = any(w in st_lower for w in [
        "phát thành công", "đã phát", "giao thành công", "đã giao", "người nhận đã ký", "ký nhận", "buyer received"
    ])
    is_cancelled = any(w in st_lower for w in [
        "chuyển hoàn", "hủy", "trả lại", "không phát được", "chuyển trả", "returned", "cancelled"
    ])
    is_completed = is_delivered or is_cancelled

    edd = ""
    if not is_completed and history:
        first_ts = history[0].get("timestamp") or 0
        if first_ts:
            edd_dt = datetime.fromtimestamp(first_ts + 3 * 86400, tz=VN_TZ)
            edd = f"~{edd_dt.strftime('%d/%m')}"

    return {
        "carrier": "VNPOST",
        "carrier_name": CARRIER_NAMES["VNPOST"],
        "tracking_number": clean_code,
        "label": label or "",
        "latest_status": latest_status,
        "timestamp": latest_time,
        "location": latest_loc,
        "estimated_delivery": edd or None,
        "is_delivered": is_delivered,
        "is_completed": is_completed,
        "is_cancelled": is_cancelled,
        "history": history,
        "tracking_url": get_tracking_url(clean_code, "VNPOST")
    }

def fetch_vnpost_tracking(code: str, label: str = "") -> Optional[Dict[str, Any]]:
    """
    Tra cứu vận đơn VNPost / EMS:
    1. Nếu là mã chuyển phát nhanh EMS (mã bắt đầu bằng E như EB..., EM... hoặc EMS): ưu tiên cổng API MyEMS (siêu tốc, không cần captcha)
    2. Nếu là mã bưu phẩm/bưu kiện thông thường (CQ..., CC..., CP..., RN...): tra cứu trực tiếp qua cổng vnpost.vn (giải captcha siêu nhẹ 0.04s)
    3. Tự động chuyển đổi qua lại giữa 2 cổng nếu một bên không có dữ liệu.
    """
    clean_code = code.strip().upper()
    is_ems_prefix = clean_code.startswith("E") or clean_code.startswith("EMS")

    def _try_ems() -> Optional[Dict[str, Any]]:
        itemcode_param = clean_code if clean_code.endswith("EMS") else f"{clean_code}EMS"
        api_url = f"https://api.myems.vn/TrackAndTraceItemCode?itemcode={itemcode_param}&language=0"
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://ems.com.vn/",
            "Origin": "https://ems.com.vn"
        }
        raw_text = _http_get(api_url, headers=headers, timeout=10)
        if raw_text:
            try:
                data = json.loads(raw_text)
                if isinstance(data, dict) and data.get("Code") == "00":
                    return _parse_myems_data(clean_code, data, label)
            except Exception:
                pass
        return None

    def _try_vnpost_portal() -> Optional[Dict[str, Any]]:
        portal_data = _fetch_vnpost_portal_live(clean_code)
        if portal_data:
            return _parse_vnpost_portal_data(clean_code, portal_data, label)
        return None

    if is_ems_prefix:
        res = _try_ems()
        if res:
            return res
        return _try_vnpost_portal()
    else:
        res = _try_vnpost_portal()
        if res:
            return res
        return _try_ems()

    return None

# ==============================================================================
# 2. TRA CỨU GHTK
# ==============================================================================
def fetch_ghtk_tracking(code: str, label: str = "") -> Optional[Dict[str, Any]]:
    """
    Tra cứu vận đơn GHTK qua:
    1. SSR https://i.ghtk.vn/{code} (trích xuất __NEXT_DATA__)
    2. Fallback gọi API iggw-service nếu SSR không có logs
    """
    clean_code = code.strip().upper()
    ssr_url = f"https://i.ghtk.vn/{clean_code}"
    html_text = _http_get(ssr_url, timeout=12)
    
    page_props: Dict[str, Any] = {}
    if html_text:
        m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html_text)
        if m:
            try:
                next_data = json.loads(m.group(1))
                page_props = next_data.get("props", {}).get("pageProps", {})
            except Exception as e:
                logger.error(f"Lỗi parse __NEXT_DATA__ GHTK {clean_code}: {e}")
                
    has_error = page_props.get("hasError", False)
    package_order = page_props.get("packageOrder") or page_props.get("tracking_code")
    
    # Thử gọi thêm iggw-service nếu SSR chưa có timeline hoặc báo lỗi
    logs = (
        page_props.get("logs") or 
        page_props.get("timeline") or 
        page_props.get("packageLog") or 
        page_props.get("aggregated_timelines") or 
        []
    )
    
    if not logs and not has_error:
        # Gọi API iggw
        api_url = f"https://iggw-service.giaohangtietkiem.vn/api/v2/package-tracking/get-package?q={clean_code}"
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://i.ghtk.vn/",
            "Origin": "https://i.ghtk.vn"
        }
        api_text = _http_get(api_url, headers=headers, timeout=10)
        if api_text:
            try:
                api_json = json.loads(api_text)
                api_data = api_json.get("data") or {}
                logs = (
                    api_data.get("aggregated_timelines") or 
                    api_data.get("logs") or 
                    api_data.get("timeline") or 
                    []
                )
                if not package_order:
                    package_order = api_data.get("package_order") or api_data.get("tracking_code")
            except Exception:
                pass
                
    # Nếu mã thực sự không tồn tại hoặc báo lỗi
    if has_error and not logs:
        return None
        
    history: List[Dict[str, Any]] = []
    for item in logs:
        if not isinstance(item, dict):
            continue
        content = _extract_val(item, "content", "status_text", "message", "action_text", "description")
        dt_val = item.get("timestamp") or item.get("action_time") or item.get("time") or _extract_val(item, "time", "date")
        loc = _extract_val(item, "hub_name", "location", "station", "kho")
        ts = parse_datetime_to_timestamp(dt_val)
        
        history.append({
            "status": content or "Đang xử lý",
            "time": format_timestamp(ts) if ts else str(dt_val),
            "timestamp": ts,
            "location": loc,
            "message": content
        })
        
    history.sort(key=lambda x: x.get("timestamp") or 0)
    latest_event = history[-1] if history else {}
    
    shop_name = page_props.get("shopName", "")
    latest_status = latest_event.get("status") or (f"Shop: {shop_name}" if shop_name else "Đang vận chuyển")
    latest_time = latest_event.get("timestamp") or int(time.time())
    latest_loc = latest_event.get("location") or ""
    
    status_lower = latest_status.lower()
    is_delivered = any(w in status_lower for w in [
        "giao hàng thành công", "đã giao hàng", "giao thành công", "đã nhận hàng", "ký nhận", "đối soát"
    ])
    is_cancelled = any(w in status_lower for w in [
        "hủy đơn", "đã hủy", "trả hàng", "chuyển hoàn", "không nhận hàng"
    ])
    is_completed = is_delivered or is_cancelled
    
    edd = ""
    if not is_completed:
        if "đang giao" in status_lower or "đi giao" in status_lower:
            edd = "Hôm nay"
        elif history:
            first_ts = history[0].get("timestamp") or 0
            if first_ts:
                edd_dt = datetime.fromtimestamp(first_ts + 3 * 86400, tz=VN_TZ)
                edd = f"~{edd_dt.strftime('%d/%m')}"
                
    return {
        "carrier": "GHTK",
        "carrier_name": CARRIER_NAMES["GHTK"],
        "tracking_number": package_order or clean_code,
        "label": label or "",
        "latest_status": latest_status,
        "timestamp": latest_time,
        "location": latest_loc,
        "estimated_delivery": edd or None,
        "is_delivered": is_delivered,
        "is_completed": is_completed,
        "is_cancelled": is_cancelled,
        "history": history,
        "tracking_url": get_tracking_url(clean_code, "GHTK")
    }

# ==============================================================================
# 3. TRA CỨU LEX / LAZADA EXPRESS VN (lex.vn)
# ==============================================================================
LEX_STATUS_VN = {
    "package_created": "Kiện hàng đã được tạo",
    "package_ready_to_be_shipped": "Sẵn sàng để lấy",
    "domestic_about_to_pickup": "Shipper sắp đến lấy hàng",
    "domestic_planned_for_pickup": "Đã lên lịch thu hồi - Tài xế đã được điều phối",
    "domestic_pickup_sign_in_success": "Đã lấy hàng",
    "domestic_pickup_sign_in_failure": "Lấy hàng không thành công",
    "domestic_sc_sign_in_success": "Đơn hàng đã được lấy",
    "domestic_ib_success_in_sort_center": "Hàng tới trung tâm phân loại",
    "domestic_ib_failure_in_sort_center": "Gói hàng gặp sự cố tại trung tâm phân loại",
    "domestic_ob_success_in_sort_center": "Rời khỏi trung tâm phân phối logistics",
    "domestic_linehaul_packed": "Đã điều phối chuyến trung chuyển",
    "domestic_pkg_outbound_attendance": "Hàng đang trung chuyển",
    "domestic_handover_accepted": "Đã bàn giao đơn vị vận chuyển chặng cuối",
    "domestic_package_stationed_in": "Hàng đã về Hub giao hàng",
    "domestic_package_stationed_out": "Hàng đã rời Hub giao hàng",
    "requesting_driver": "Đang phân bổ tài xế",
    "driver_assigned": "Tài xế đã được phân bổ",
    "need_review": "Phân công tài xế giao hàng mới",
    "domestic_out_for_delivery": "Đang giao hàng",
    "domestic_about_to_deliver": "Kiện hàng sắp đến",
    "domestic_handover_to_cp": "Hàng sẵn sàng tại điểm nhận hàng",
    "domestic_last_mile_customer_station_inbound": "Đã giao đến điểm lấy hàng",
    "domestic_last_mile_customer_station_outbound_success": "Giao hàng thành công",
    "domestic_delivered": "Giao hàng thành công",
    "domestic_1st_attempt_failed": "Giao hàng thất bại lần 1",
    "domestic_reattempts_failed": "Giao hàng thất bại lần 2",
    "domestic_redelivery": "Chuẩn bị giao lại",
    "domestic_delivery_failed": "Giao hàng thất bại",
    "domestic_on_hold": "Hàng tạm dừng - Cần xử lý",
    "domestic_last_mile_station_customer_failed_pickup": "Không thể lấy hàng tại điểm gửi hàng",
    "domestic_cp_return_to_3pl": "Gói hàng không được khách nhận - Đã chuyển trả lại ĐVVC",
    "domestic_with_hub_returned_from_station": "Kiện hàng đã được trả về hub từ trạm giao",
    "domestic_return_with_last_mile_3pl": "Hàng hoàn từ đối tác chặng cuối",
    "domestic_return_at_transit_hub": "Hàng hoàn về trung tâm phân loại",
    "domestic_warehouse_returned": "Kiện hàng đã được trả về kho",
    "domestic_back_to_shipper": "Đang hoàn hàng về nhà bán hàng",
    "domestic_package_return_attempt_failed": "Hoàn hàng thất bại lần 1",
    "domestic_package_return_failed_pickup_pending": "Yêu cầu nhận lại hàng - Đang lưu kho",
    "domestic_package_return_failed": "Hoàn hàng thất bại - Chuẩn bị tiêu hủy",
    "domestic_package_returned": "Hoàn hàng thành công về nhà bán hàng",
    "package_cancelled": "Đã hủy đơn",
    "package_intercepted": "Kiện hàng bị chặn lại",
    "package_lost": "Mất bởi đối tác giao hàng",
    "package_breached": "Sự cố thất lạc kiện hàng",
    "package_damaged": "Kiện hàng bị hư hại",
    "package_scrapped": "Kiện hàng bị tiêu hủy",
    "hidden": "Thông tin đơn hàng không thể hiển thị"
}

LEX_REASON_VN = {
    "recipient_not_reachable": "Không liên hệ được với khách hàng",
    "recipient_not_at_delivery_return_location": "Khách hàng không có ở nhà",
    "recipient_reschedule": "Khách hàng hẹn lại",
    "recipient_reschedule_out_of_delivery_sla": "Khách hàng hẹn lại quá hạn giao hàng",
    "recipient_reject_at_doorstep": "Khách hàng từ chối nhận",
    "receipient_reject_at_collection_point": "Khách từ chối nhận",
    "recipient_reject_due_to_wrong_package": "Khách hàng từ chối nhận vì sai sản phẩm",
    "recipient_reject_due_to_damaged_package": "Từ chối nhận vì kiện hàng bể vỡ",
    "recipient_have_insufficient_cash": "Khách hàng không đủ tiền mặt",
    "recipient_invalid_address": "Sai địa chỉ",
    "recipient_request_cancellation": "Khách hàng yêu cầu hủy",
    "customer_request": "Khách yêu cầu hủy",
    "seller_closed_unavailable": "Nhà bán hàng đóng cửa / không liên lạc được",
    "seller_request_pickup_cancellation": "Nhà bán hàng yêu cầu hủy",
    "package_not_ready": "Kiện hàng chưa sẵn sàng bàn giao",
    "package_will_not_be_fulfilled": "Đơn hàng chưa được chuẩn bị",
    "3pl_driver_overloaded": "Nhân viên giao hàng quá tải",
    "3pl_accident": "Đơn vị vận chuyển gặp sự cố",
    "3pl_breach_sla": "Không thể giao hàng đúng hẹn",
    "road_closure_or_heavy_traffic": "Đường cấm / kẹt xe",
    "force_majeure": "Sự cố bất khả kháng",
    "outside_3pl_coverage": "Địa chỉ ngoài khu vực giao hàng",
    "out_of_coverage": "Địa chỉ ngoài khu vực giao hàng",
    "out_of_capacity": "Ngoài khả năng đơn vị vận chuyển",
    "package_damaged": "Đơn hàng bị bể vỡ",
    "lost_and_untraceable": "Thất lạc trong quá trình vận chuyển",
    "overdue_collection": "Khách không đến lấy",
    "station_not_open": "Điểm nhận hàng đã đóng cửa",
    "system_error": "Lỗi hệ thống",
    "others": "Lý do khác"
}

def _translate_lex_status(raw_status: str, reason_code: str = "") -> str:
    """Dịch mã trạng thái LEX sang tiếng Việt chuẩn từ hệ thống lex.vn."""
    key = (raw_status or "").strip().lower()
    if key.startswith("lex@"):
        key = key[4:]
    if key.endswith("_title"):
        key = key[:-6]
    text = LEX_STATUS_VN.get(key) or (raw_status or "Đang vận chuyển").replace("_", " ").strip()

    if reason_code:
        rk = reason_code.strip().lower()
        if rk.startswith("lex@"):
            rk = rk[4:]
        if rk.startswith("reason_code."):
            rk = rk[len("reason_code."):]
        reason_vn = LEX_REASON_VN.get(rk)
        if reason_vn:
            text = f"{text} ({reason_vn})"
    return text

def fetch_lex_tracking(code: str, label: str = "") -> Optional[Dict[str, Any]]:
    """
    Tra cứu vận đơn LEX / Lazada Express VN qua REST JSON API công khai của lex.vn.
    Hỗ trợ cả định dạng `MãĐơn` (VD: LEXVN0123456789) lẫn `MãĐơn-4SốCuốiSĐT`.
    """
    clean_code = (code or "").strip().upper()
    if not clean_code:
        return None

    m_sec = re.match(r'^(.+?)-(\d{4})$', clean_code)
    tracking_code = m_sec.group(1) if m_sec else clean_code
    secret = m_sec.group(2) if m_sec else ""

    payload = {"trackingNumber": tracking_code}
    if secret:
        payload["secret"] = secret

    lex_hosts = ["https://lex.vn", "https://logistics.lazada.vn"]
    resp_json = None
    active_host = lex_hosts[0]
    for host in lex_hosts:
        headers = {
            "Origin": host,
            "Referer": f"{host}/tracking"
        }
        resp_json = _http_post_json(f"{host}/api/get_package_history", payload, headers=headers, timeout=12)
        if resp_json is not None:
            active_host = host
            break

    data_obj = (resp_json or {}).get("data") if isinstance(resp_json, dict) else None
    timeline = (data_obj.get("timeline") or []) if isinstance(data_obj, dict) else []
    top_status_key = (data_obj.get("status") or "") if isinstance(data_obj, dict) else ""

    # Fallback sang search_packages nếu đơn vừa tạo hoặc bị ẩn (chưa có timeline)
    if not data_obj or (not timeline and not top_status_key):
        headers = {
            "Origin": active_host,
            "Referer": f"{active_host}/tracking"
        }
        search_json = _http_post_json(
            f"{active_host}/api/search_packages",
            {"trackingNumbers": [tracking_code]},
            headers=headers,
            timeout=10
        )
        search_list = (search_json or {}).get("data") if isinstance(search_json, dict) else None
        if isinstance(search_list, list) and search_list:
            matched = next(
                (x for x in search_list if isinstance(x, dict) and str(x.get("trackingNumber", "")).upper() == tracking_code),
                search_list[0] if isinstance(search_list[0], dict) else None
            )
            if matched:
                top_status_key = matched.get("packageStatus") or matched.get("status") or ""
        if not timeline and not top_status_key:
            return None

    history: List[Dict[str, Any]] = []
    for item in timeline:
        if not isinstance(item, dict):
            continue
        raw_st = _extract_val(item, "status", "statusCode", "title")
        reason = _extract_val(item, "reasonCode", "reason")
        loc = _extract_val(item, "location", "stationName", "hubName", "address")
        dt_val = item.get("processTime") or item.get("timestamp") or item.get("time") or ""
        ts = parse_datetime_to_timestamp(dt_val)
        st_vn = _translate_lex_status(raw_st, reason)

        history.append({
            "status": st_vn,
            "raw_status": raw_st,
            "time": format_timestamp(ts) if ts else str(dt_val),
            "timestamp": ts,
            "location": loc,
            "message": st_vn
        })

    history.sort(key=lambda x: x.get("timestamp") or 0)
    latest_ev = history[-1] if history else {}

    latest_raw_key = (latest_ev.get("raw_status") or top_status_key or "").strip().lower()
    if latest_raw_key.startswith("lex@"):
        latest_raw_key = latest_raw_key[4:]
    if latest_raw_key.endswith("_title"):
        latest_raw_key = latest_raw_key[:-6]

    latest_status = latest_ev.get("status") or _translate_lex_status(top_status_key)
    latest_time = latest_ev.get("timestamp") or int(time.time())
    latest_loc = latest_ev.get("location") or ""

    is_delivered = latest_raw_key in (
        "domestic_delivered",
        "domestic_last_mile_customer_station_outbound_success",
        "delivered"
    ) or (
        "giao hàng thành công" in latest_status.lower()
        and "điểm lấy hàng" not in latest_status.lower()
    )
    is_cancelled = latest_raw_key in (
        "package_cancelled",
        "domestic_package_returned",
        "package_lost",
        "package_breached",
        "package_scrapped",
        "package_intercepted"
    ) or any(w in latest_status.lower() for w in ["đã hủy", "hoàn hàng thành công", "tiêu hủy", "thất lạc"])
    is_completed = is_delivered or is_cancelled

    edd = None
    if not is_completed:
        if latest_raw_key in ("domestic_out_for_delivery", "domestic_about_to_deliver", "driver_assigned"):
            edd = "Hôm nay"
        elif history:
            first_ts = history[0].get("timestamp") or 0
            if first_ts:
                edd_dt = datetime.fromtimestamp(first_ts + 3 * 86400, tz=VN_TZ)
                edd = f"~{edd_dt.strftime('%d/%m')}"

    return {
        "carrier": "LEX",
        "carrier_name": CARRIER_NAMES["LEX"],
        "tracking_number": clean_code,
        "label": label or "",
        "latest_status": latest_status,
        "timestamp": latest_time,
        "location": latest_loc,
        "estimated_delivery": edd,
        "is_delivered": is_delivered,
        "is_completed": is_completed,
        "is_cancelled": is_cancelled,
        "history": history,
        "tracking_url": ""
    }

# ==============================================================================
# 4. TRA CỨU FUTA EXPRESS — PHƯƠNG TRANG (futaexpress.vn)
# ==============================================================================
def _parse_futa_timestamp(dt_str: Any) -> int:
    """
    FUTA Express trả ISO string kèm hậu tố 'Z' nhưng thực chất là giờ địa phương Việt Nam (UTC+7).
    Hàm bỏ hậu tố 'Z' để tránh bị lệch +7 giờ khi hiển thị.
    """
    if not dt_str:
        return 0
    if isinstance(dt_str, (int, float)):
        return parse_datetime_to_timestamp(dt_str)
    s = str(dt_str).strip()
    if not s or s.startswith("0001-01-01"):
        return 0
    if s.endswith("Z"):
        s = s[:-1]
    # Cắt mili-giây về chuẩn ISO Python
    s = re.sub(r'\.\d+$', '', s)
    return parse_datetime_to_timestamp(s)

def fetch_futa_tracking(code: str, label: str = "") -> Optional[Dict[str, Any]]:
    """
    Tra cứu vận đơn FUTA Express (Phương Trang) qua API công khai miễn phí 100%:
    - Mã FX... (bưu cục): GET https://api.futaexpress.vn/bo-operation/f1/full-bill-by-code-public/{base_code}
    - Mã FM... (FirstMile): GET https://api.futaexpress.vn/firstmile/order/GetOrderPublic/{code}
    """
    clean_code = (code or "").strip().upper()
    if not clean_code:
        return None

    headers = {"Accept": "application/json"}

    # 1. Xử lý mã FirstMile FM...
    if clean_code.startswith("FM"):
        url_fm = f"https://api.futaexpress.vn/firstmile/order/GetOrderPublic/{clean_code}"
        raw_fm = _http_get(url_fm, headers=headers, timeout=12)
        if not raw_fm:
            return None
        try:
            fm_json = json.loads(raw_fm)
        except Exception:
            return None
        fm_data = fm_json.get("data") if isinstance(fm_json, dict) else None
        if not isinstance(fm_data, dict) or not fm_data:
            return None
        st = _extract_val(fm_data, "status_name", "status_bill", "status", default="Đang xử lý")
        dt_val = fm_data.get("updated_at") or fm_data.get("created_at") or ""
        ts = _parse_futa_timestamp(dt_val) or int(time.time())
        loc = _extract_val(fm_data, "to_department_name", "from_department_name", "to_address_full")
        st_lower = st.lower()
        is_del = ("đã giao" in st_lower or "hoàn thành" in st_lower) and "chưa" not in st_lower
        is_can = any(w in st_lower for w in ["đã hủy", "hủy đơn", "hoàn trả"])
        return {
            "carrier": "FUTA",
            "carrier_name": CARRIER_NAMES["FUTA"],
            "tracking_number": clean_code,
            "label": label or "",
            "latest_status": st,
            "timestamp": ts,
            "location": loc,
            "estimated_delivery": None,
            "is_delivered": is_del,
            "is_completed": is_del or is_can,
            "is_cancelled": is_can,
            "history": [{
                "status": st,
                "time": format_timestamp(ts),
                "timestamp": ts,
                "location": loc,
                "message": st
            }],
            "tracking_url": ""
        }

    # 2. Xử lý mã chuẩn FX... (cắt hậu tố kiện con -1, -2 nếu có)
    base_code = re.sub(r'-\d+$', '', clean_code)
    url = f"https://api.futaexpress.vn/bo-operation/f1/full-bill-by-code-public/{base_code}"
    raw_text = _http_get(url, headers=headers, timeout=12)
    if not raw_text:
        return None

    try:
        resp_json = json.loads(raw_text)
    except Exception as e:
        logger.error(f"Lỗi parse JSON FUTA {base_code}: {e}")
        return None

    data = resp_json.get("data") if isinstance(resp_json, dict) else None
    if not isinstance(data, dict):
        return None

    bill_id = data.get("bill_id") or 0
    barcode = (data.get("barcode") or "").strip().upper()
    if not bill_id and not barcode:
        return None

    from_dept = (data.get("from_department_name") or "").strip()
    to_dept = (data.get("to_department_name") or "").strip()
    to_addr = (data.get("to_address_full") or "").strip(" ,")
    status_bill = (data.get("status_bill") or "").strip()
    trackings = data.get("trackings") or data.get("packages") or []
    pkg_total = data.get("package_total") or len(trackings) or 1

    # Tổng hợp mốc lịch sử (khử trùng lặp khi đơn gồm nhiều kiện)
    create_ts = _parse_futa_timestamp(data.get("isprg_created_date"))
    go_ts = 0
    arrival_ts = 0
    receive_ts = 0
    current_dept = ""

    for tr in trackings:
        if not isinstance(tr, dict):
            continue
        ct = _parse_futa_timestamp(tr.get("create_time") or tr.get("isprg_created_date"))
        gt = _parse_futa_timestamp(tr.get("go_time"))
        at = _parse_futa_timestamp(tr.get("arrival_time"))
        rt = _parse_futa_timestamp(tr.get("receive_time"))
        if ct and (not create_ts or ct < create_ts):
            create_ts = ct
        if gt and gt > go_ts:
            go_ts = gt
        if at and at > arrival_ts:
            arrival_ts = at
        if rt and rt > receive_ts:
            receive_ts = rt
        dep = (tr.get("department_current_name") or "").strip()
        if dep:
            current_dept = dep

    history: List[Dict[str, Any]] = []
    pkg_suffix = f" ({pkg_total} kiện)" if pkg_total and pkg_total > 1 else ""

    if create_ts:
        history.append({
            "status": f"Đã tiếp nhận đơn hàng tại bưu cục gửi{pkg_suffix}",
            "time": format_timestamp(create_ts),
            "timestamp": create_ts,
            "location": from_dept,
            "message": ""
        })
    if go_ts:
        route_loc = f"{from_dept} → {to_dept}" if (from_dept and to_dept) else (from_dept or to_dept)
        history.append({
            "status": "Đơn hàng đã xuất bưu cục gửi, đang vận chuyển",
            "time": format_timestamp(go_ts),
            "timestamp": go_ts,
            "location": route_loc,
            "message": ""
        })
    if arrival_ts:
        history.append({
            "status": "Đơn hàng đã đến bưu cục đích",
            "time": format_timestamp(arrival_ts),
            "timestamp": arrival_ts,
            "location": to_dept or current_dept,
            "message": ""
        })
    if receive_ts:
        history.append({
            "status": status_bill or "Đã giao hàng thành công",
            "time": format_timestamp(receive_ts),
            "timestamp": receive_ts,
            "location": to_dept or to_addr,
            "message": ""
        })

    history.sort(key=lambda x: x.get("timestamp") or 0)
    latest_ev = history[-1] if history else {}

    latest_status = status_bill or latest_ev.get("status") or current_dept or "Đang vận chuyển"
    latest_time = latest_ev.get("timestamp") or int(time.time())
    latest_loc = latest_ev.get("location") or to_dept or from_dept

    status_lower = latest_status.lower()
    is_delivered = bool(receive_ts) or (
        ("đã giao" in status_lower or "hoàn thành" in status_lower or "đã nhận" in status_lower)
        and "chưa" not in status_lower
        and "đang giao" not in status_lower
    )
    is_cancelled = any(w in status_lower for w in ["đã hủy", "hủy đơn", "hoàn trả", "trả hàng"])
    is_completed = is_delivered or is_cancelled

    edd = None
    if not is_completed:
        if arrival_ts:
            edd = "Hôm nay"
        elif create_ts:
            edd_dt = datetime.fromtimestamp(create_ts + 2 * 86400, tz=VN_TZ)
            edd = f"~{edd_dt.strftime('%d/%m')}"

    return {
        "carrier": "FUTA",
        "carrier_name": CARRIER_NAMES["FUTA"],
        "tracking_number": barcode or base_code,
        "label": label or "",
        "latest_status": latest_status,
        "timestamp": latest_time,
        "location": latest_loc,
        "estimated_delivery": edd,
        "is_delivered": is_delivered,
        "is_completed": is_completed,
        "is_cancelled": is_cancelled,
        "history": history,
        "tracking_url": ""
    }

# ==============================================================================
# 5. TRA CỨU J&T EXPRESS VN (jtexpress.vn - SSR HTML, KHÔNG CAPTCHA)
# ==============================================================================
def _clean_html_text(raw: str) -> str:
    """Loại bỏ thẻ HTML và chuẩn hóa khoảng trắng."""
    if not raw:
        return ""
    txt = re.sub(r'<br\s*/?>', ' ', raw, flags=re.IGNORECASE)
    txt = re.sub(r'<[^>]+>', ' ', txt)
    txt = html.unescape(txt)
    txt = re.sub(r'\s+', ' ', txt).strip()
    return txt

def _parse_jt_tracking_html(html_text: str) -> Tuple[List[Dict[str, Any]], bool, bool]:
    """
    Phân tích HTML trả về từ jtexpress.vn/vi/tracking.
    Trả về tuple: (history_list, is_phone_error, is_empty).
    """
    if not html_text:
        return [], False, True

    # 1. Kiểm tra lỗi sai 4 số cuối SĐT (<input type="hidden" id="error" value="...">)
    m_err = re.search(r'<input[^>]+id=["\']error["\'][^>]*value=["\']([^"\']*)["\']', html_text, flags=re.IGNORECASE)
    if not m_err:
        m_err = re.search(r'<input[^>]+value=["\']([^"\']*)["\'][^>]*id=["\']error["\']', html_text, flags=re.IGNORECASE)
    if m_err and m_err.group(1).strip():
        return [], True, False

    # 2. Cắt khối <div class="result-tracking ..."> ... trước <div class="result-office
    m_start = re.search(r'<div[^>]+class=["\'][^"\']*result-tracking[^"\']*["\'][^>]*>', html_text, flags=re.IGNORECASE)
    if not m_start:
        return [], False, True

    block = html_text[m_start.end():]
    m_end = re.search(r'<div[^>]+class=["\'][^"\']*result-office[^"\']*["\']', block, flags=re.IGNORECASE)
    if m_end:
        block = block[:m_end.start()]

    # Kiểm tra trạng thái không tìm thấy vận đơn
    has_items = bool(re.search(r'result-vandon-item|result_vandon', block, flags=re.IGNORECASE))
    if "empty-vandon" in block and not has_items:
        return [], False, True

    # 3. Tách các mốc hành trình từ .result-vandon-item (hoặc fallback theo pattern ngày giờ)
    raw_items: List[str] = []
    item_splits = re.split(r'(?=<div[^>]+class=["\'][^"\']*result-vandon-item[^"\']*["\'])', block, flags=re.IGNORECASE)
    if len(item_splits) > 1:
        raw_items = [seg for seg in item_splits[1:] if seg.strip()]
    else:
        # Fallback: tách theo các block <li> hoặc <div> chứa ngày/giờ
        raw_items = [seg for seg in re.split(r'</(?:li|tr|div)>', block, flags=re.IGNORECASE) if seg.strip()]

    # Các mẫu ngày giờ J&T thường dùng
    dt_patterns = [
        re.compile(r'(\d{4}[-/]\d{2}[-/]\d{2})\s+(\d{2}:\d{2}(?::\d{2})?)'),
        re.compile(r'(\d{2}[-/]\d{2}[-/]\d{4})\s+(\d{2}:\d{2}(?::\d{2})?)'),
        re.compile(r'(\d{2}:\d{2}(?::\d{2})?)\s+(\d{2}[-/]\d{2}[-/]\d{4})'),
        re.compile(r'(\d{2}:\d{2}(?::\d{2})?)\s+(\d{4}[-/]\d{2}[-/]\d{2})'),
    ]

    history: List[Dict[str, Any]] = []
    seen = set()

    for seg in raw_items:
        txt = _clean_html_text(seg)
        if not txt or len(txt) < 8:
            continue
        if "không tìm thấy dữ liệu" in txt.lower():
            continue

        dt_str = ""
        matched_span = None
        for idx_p, pat in enumerate(dt_patterns):
            m_dt = pat.search(txt)
            if m_dt:
                g1, g2 = m_dt.group(1), m_dt.group(2)
                if idx_p in (2, 3):
                    # Đảo lại thành DATE TIME
                    dt_str = f"{g2} {g1}"
                else:
                    dt_str = f"{g1} {g2}"
                matched_span = m_dt.span()
                break

        if not dt_str:
            # Trường hợp date và time tách rời ở 2 vị trí trong cùng 1 item
            m_d = re.search(r'(\d{4}[-/]\d{2}[-/]\d{2}|\d{2}[-/]\d{2}[-/]\d{4})', txt)
            m_t = re.search(r'(\d{2}:\d{2}(?::\d{2})?)', txt)
            if m_d and m_t:
                dt_str = f"{m_d.group(1)} {m_t.group(1)}"

        if not dt_str:
            continue

        ts = parse_datetime_to_timestamp(dt_str)
        desc = txt
        if matched_span:
            desc = (txt[:matched_span[0]] + " " + txt[matched_span[1]:]).strip()
        else:
            desc = re.sub(r'\d{4}[-/]\d{2}[-/]\d{2}|\d{2}[-/]\d{2}[-/]\d{4}|\d{2}:\d{2}(?::\d{2})?', '', desc)
        desc = re.sub(r'^[\s\-|:•·]+|[\s\-|:•·]+$', '', desc).strip()
        if not desc:
            desc = "Đang xử lý tại J&T Express"

        # Trích xuất địa điểm nếu có dạng [Kho/Bưu cục] hoặc "tại ..."
        loc = ""
        m_br = re.search(r'\[([^\]]+)\]', desc)
        if m_br:
            loc = m_br.group(1).strip()
        else:
            m_loc = re.search(r'(?:tại|đến|về|ở)\s+(?:bưu cục|kho|trung tâm|trạm)?\s*([^.,;\n]{3,60})', desc, flags=re.IGNORECASE)
            if m_loc:
                loc = m_loc.group(1).strip()

        dedup_key = (ts, desc)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        history.append({
            "status": desc,
            "time": format_timestamp(ts) if ts else dt_str,
            "timestamp": ts,
            "location": loc,
            "message": desc
        })

    history.sort(key=lambda x: x.get("timestamp") or 0)
    return history, False, (len(history) == 0)

def fetch_jt_tracking(code: str, label: str = "") -> Optional[Dict[str, Any]]:
    """
    Tra cứu vận đơn J&T Express VN qua cổng SSR công khai jtexpress.vn (không có Captcha).
    Định dạng hỗ trợ:
    - `MãĐơn-4SốCuốiSĐT` (VD: 842607609676-3900)
    - Kiện con: `MãĐơn-001`..`-999` (không cần SĐT)
    - Nếu chỉ nhập 12 số đầu 8 (thiếu `-4SốCuốiSĐT`): trả cờ `needs_phone=True` để bot nhắc nhập.
    """
    clean_code = (code or "").strip().upper()
    if not clean_code:
        return None

    m_phone = re.match(r'^(\d{12})-(\d{4})$', clean_code)
    m_child = re.match(r'^(8\d{11}-(?:00[1-9]|0[1-9]\d|[1-9]\d{2}))$', clean_code)

    if m_phone:
        billcode, cellphone = m_phone.group(1), m_phone.group(2)
    elif m_child:
        billcode, cellphone = m_child.group(1), ""
    elif re.match(r'^8\d{11}$', clean_code):
        return {
            "carrier": "JT",
            "carrier_name": CARRIER_NAMES["JT"],
            "tracking_number": clean_code,
            "label": label or "",
            "latest_status": "Thiếu 4 số cuối SĐT người nhận/gửi",
            "timestamp": int(time.time()),
            "location": "",
            "estimated_delivery": None,
            "is_delivered": False,
            "is_completed": False,
            "is_cancelled": False,
            "history": [],
            "tracking_url": "",
            "needs_phone": True
        }
    else:
        return None

    if cellphone:
        url = f"https://jtexpress.vn/vi/tracking?type=track&billcode={billcode}&cellphone={cellphone}"
    else:
        url = f"https://jtexpress.vn/vi/tracking?type=track&billcode={billcode}"

    # Server jtexpress.vn thiếu chứng chỉ trung gian Sectigo -> cần verify=False trên Linux/OpenSSL
    headers = {
        "Referer": "https://jtexpress.vn/vi/tracking",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8"
    }
    html_text = _http_get(url, headers=headers, timeout=15, verify=False)
    if not html_text:
        return None

    history, is_phone_error, is_empty = _parse_jt_tracking_html(html_text)
    if is_phone_error:
        return {
            "carrier": "JT",
            "carrier_name": CARRIER_NAMES["JT"],
            "tracking_number": clean_code,
            "label": label or "",
            "latest_status": "Sai 4 số cuối số điện thoại",
            "timestamp": int(time.time()),
            "location": "",
            "estimated_delivery": None,
            "is_delivered": False,
            "is_completed": False,
            "is_cancelled": False,
            "history": [],
            "tracking_url": "",
            "phone_error": True
        }

    if is_empty or not history:
        return None

    latest_ev = history[-1]
    latest_status = latest_ev.get("status") or "Đang vận chuyển"
    latest_time = latest_ev.get("timestamp") or int(time.time())
    latest_loc = latest_ev.get("location") or ""

    status_lower = latest_status.lower()
    is_delivering = any(w in status_lower for w in ["đang giao", "đang phát", "delivering", "out for delivery"])
    is_delivered = (
        any(w in status_lower for w in [
            "ký nhận", "giao hàng thành công", "giao thành công", "đã giao hàng", "đã giao", "signed", "delivered"
        ])
        and not is_delivering
        and "không thành công" not in status_lower
        and "thất bại" not in status_lower
        and "chưa" not in status_lower
    )
    is_cancelled = any(w in status_lower for w in [
        "đã hủy", "hủy đơn", "chuyển hoàn thành công", "trả hàng thành công", "đã hoàn"
    ])
    is_completed = is_delivered or is_cancelled

    edd = None
    if not is_completed:
        if is_delivering:
            edd = "Hôm nay"
        elif history:
            first_ts = history[0].get("timestamp") or 0
            if first_ts:
                edd_dt = datetime.fromtimestamp(first_ts + 3 * 86400, tz=VN_TZ)
                edd = f"~{edd_dt.strftime('%d/%m')}"

    return {
        "carrier": "JT",
        "carrier_name": CARRIER_NAMES["JT"],
        "tracking_number": clean_code,
        "label": label or "",
        "latest_status": latest_status,
        "timestamp": latest_time,
        "location": latest_loc,
        "estimated_delivery": edd,
        "is_delivered": is_delivered,
        "is_completed": is_completed,
        "is_cancelled": is_cancelled,
        "history": history,
        "tracking_url": ""
    }

# ==============================================================================
# 6. CÁC HÃNG CHƯA HỖ TRỢ TỰ ĐỘNG (VIETTELPOST, GHN, BEST EXPRESS)
# ==============================================================================
def fetch_unsupported_tracking(code: str, carrier: str = "VTP", label: str = "") -> Dict[str, Any]:
    """Trả về kết quả chuẩn cho các hãng không hỗ trợ tự động (VTP, GHN, BEST)."""
    clean_code = (code or "").strip().upper()
    c = (carrier or "VTP").upper()
    return {
        "carrier": c,
        "carrier_name": CARRIER_NAMES.get(c, c),
        "tracking_number": clean_code,
        "label": label or "",
        "latest_status": UNSUPPORTED_SHORT_MESSAGES.get(c, f"Đơn hàng của {c} không hỗ trợ"),
        "timestamp": int(time.time()),
        "location": "",
        "estimated_delivery": None,
        "is_delivered": False,
        "is_completed": True,
        "is_cancelled": False,
        "history": [],
        "tracking_url": "",
        "is_fallback": True,
        "unsupported": True
    }

def fetch_viettelpost_tracking(code: str, label: str = "") -> Dict[str, Any]:
    """ViettelPost hiện không được hỗ trợ theo cấu hình hệ thống."""
    return fetch_unsupported_tracking(code, carrier="VTP", label=label)

# ==============================================================================
# 7. TRA CỨU SPX EXPRESS (WRAPPER)
# ==============================================================================
def fetch_spx_unified(code: str, label: str = "") -> Optional[Dict[str, Any]]:
    """Tra cứu bưu gửi SPX và chuẩn hóa sang cấu trúc chung."""
    clean_code = code.strip().upper()
    info = _fetch_spx_internal(clean_code, label)
    if not info:
        return None
        
    tracking_num = info.get("tracking_number", clean_code)
    history_raw = info.get("history", [])
    history_unified = []
    
    for ev in history_raw:
        ts = ev.get("timestamp") or ev.get("checkpoint_time", 0)
        st = ev.get("status") or ev.get("message") or ""
        msg = ev.get("message") or ev.get("description") or ""
        loc = ev.get("location") or ev.get("hub_name", "")

        # Tự động trích xuất vị trí kho/hub từ thông điệp của SPX
        if not loc and msg:
            m_at = re.search(r'at \[(.*?)\]', msg, re.IGNORECASE)
            m_to = re.search(r'transporting to \[(.*?)\]', msg, re.IGNORECASE)
            m_b = re.search(r'^\[(.*?)\]', msg)
            if m_at:
                loc = m_at.group(1)
            elif m_to:
                loc = f"Đang chuyển đến {m_to.group(1)}"
            elif m_b and not m_b.group(1).startswith("TO"):
                loc = m_b.group(1)

        st_vn = translate_spx_status(st, msg, loc)
        history_unified.append({
            "status": st_vn,
            "raw_status": st,
            "message": msg,
            "time": format_timestamp(ts),
            "timestamp": ts,
            "location": loc
        })
        
    latest_loc = info.get("location", "")
    if not latest_loc and history_unified:
        latest_loc = history_unified[-1].get("location", "")

    return {
        "carrier": "SPX",
        "carrier_name": CARRIER_NAMES["SPX"],
        "tracking_number": tracking_num,
        "label": label or "",
        "latest_status": info.get("latest_status", "Đang vận chuyển"),
        "timestamp": info.get("timestamp", 0),
        "location": latest_loc,
        "estimated_delivery": info.get("estimated_delivery") or None,
        "is_delivered": bool(info.get("is_delivered")),
        "is_completed": bool(info.get("is_completed")),
        "is_cancelled": bool(info.get("is_cancelled")),
        "history": history_unified,
        "tracking_url": get_tracking_url(tracking_num, "SPX")
    }

# ==============================================================================
# 8. HÀM CHUẨN HÓA TRUY VẤN TỔNG HỢP (UNIFIED ROUTER)
# ==============================================================================
def fetch_tracking_unified(code: str, label: str = "", carrier: str = None) -> Optional[Dict[str, Any]]:
    """
    Tra cứu vận đơn thống nhất cho tất cả các hãng.
    Nếu carrier không được truyền vào, hàm sẽ tự động nhận diện bằng detect_carrier().
    """
    clean_code = (code or "").strip().upper()
    if not clean_code:
        return None
        
    actual_carrier = (carrier or detect_carrier(clean_code)).upper()
    
    if actual_carrier == "SPX":
        return fetch_spx_unified(clean_code, label)
    elif actual_carrier == "VNPOST":
        return fetch_vnpost_tracking(clean_code, label)
    elif actual_carrier == "GHTK":
        return fetch_ghtk_tracking(clean_code, label)
    elif actual_carrier == "LEX":
        return fetch_lex_tracking(clean_code, label)
    elif actual_carrier == "FUTA":
        return fetch_futa_tracking(clean_code, label)
    elif actual_carrier == "JT":
        return fetch_jt_tracking(clean_code, label)
    elif actual_carrier in UNSUPPORTED_CARRIERS:
        return fetch_unsupported_tracking(clean_code, carrier=actual_carrier, label=label)
    else:
        # Nếu chưa rõ hãng, thử lần lượt các hãng miễn phí
        for fn in (fetch_spx_unified, fetch_lex_tracking, fetch_futa_tracking, fetch_vnpost_tracking, fetch_ghtk_tracking):
            res = fn(clean_code, label)
            if res:
                return res
        return None

# ==============================================================================
# 9. CÁC HÀM FORMAT TIN NHẮN ĐỒNG BỘ (KHÔNG CHỨA LINK WEB NGOÀI)
# ==============================================================================
def format_carrier_card(data: dict) -> str:
    """
    Định dạng thẻ thông tin (Card) cho thông báo cập nhật mới hoặc tra cứu đơn hàng.
    Không chứa bất kỳ đường link web bên ngoài nào.
    """
    carrier = data.get("carrier", "SPX")
    code = data.get("tracking_number", "")
    
    if carrier in UNSUPPORTED_CARRIERS or data.get("unsupported"):
        return get_unsupported_message(carrier, code)

    if data.get("phone_error"):
        return (
            f"❌ <b>Sai 4 số cuối số điện thoại cho đơn {html.escape(CARRIER_NAMES.get(carrier, carrier))}.</b>\n"
            f"📦 Mã đơn: <code>{html.escape(code)}</code>\n"
            f"👉 Vui lòng kiểm tra lại 4 số cuối SĐT người gửi/nhận và gửi lại dạng <code>MãĐơn-4SốCuối</code>."
        )

    carrier_name = data.get("carrier_name") or CARRIER_NAMES.get(carrier, "Vận chuyển")
    icon = CARRIER_ICONS.get(carrier, "📦")
    label = (data.get("label") or "").strip()
    latest_status = data.get("latest_status", "Đang cập nhật")
    ts = data.get("timestamp", 0)
    time_str = format_timestamp(ts) if ts else "Đang cập nhật"
    loc = data.get("location", "")
    edd = data.get("estimated_delivery") or ""
    is_fallback = data.get("is_fallback", False)
    is_delivered = data.get("is_delivered", False)
    
    # Tiêu đề mã đơn kèm ghi chú nếu có
    if label and label.lower() not in ("đơn hàng spx", "đơn spx", "tra cứu nhanh", "none", ""):
        pkg_title = f"<code>{html.escape(code)}</code> (<i>{html.escape(label)}</i>)"
    else:
        pkg_title = f"<code>{html.escape(code)}</code>"
        
    lines = [
        f"{icon} <b>{carrier_name.upper()} UPDATE</b>",
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"📦 <b>Mã đơn:</b> {pkg_title}",
        f"🏢 <b>Hãng:</b> {html.escape(carrier_name)}",
        f"📌 <b>Trạng thái:</b> <b>{html.escape(latest_status)}</b>",
        f"🕒 <b>Cập nhật:</b> {time_str}"
    ]
    
    if edd and not is_delivered and not is_fallback:
        lines.append(f"📅 <b>Dự kiến giao:</b> <code>{html.escape(edd)}</code>")
    if loc and not is_fallback:
        lines.append(f"📍 <b>Vị trí:</b> {html.escape(loc)}")
        
    return "\n".join(lines)

def format_carrier_journey(data: dict) -> str:
    """Định dạng toàn bộ lịch sử hành trình chi tiết (Full Journey Timeline)."""
    carrier = data.get("carrier", "SPX")
    code = data.get("tracking_number", "")
    
    if carrier in UNSUPPORTED_CARRIERS or data.get("unsupported"):
        return get_unsupported_message(carrier, code)

    if data.get("phone_error"):
        return (
            f"❌ <b>Sai 4 số cuối số điện thoại cho đơn {html.escape(CARRIER_NAMES.get(carrier, carrier))}.</b>\n"
            f"📦 Mã đơn: <code>{html.escape(code)}</code>"
        )

    carrier_name = data.get("carrier_name") or CARRIER_NAMES.get(carrier, "Vận chuyển")
    label = (data.get("label") or "").strip()
    latest_status = data.get("latest_status", "Đang cập nhật")
    ts = data.get("timestamp", 0)
    time_str = format_timestamp(ts) if ts else "Đang cập nhật"
    history = data.get("history", [])
    is_fallback = data.get("is_fallback", False)
    
    if label and label.lower() not in ("đơn hàng spx", "đơn spx", "tra cứu nhanh", "none", ""):
        pkg_title = f"<code>{html.escape(code)}</code> (<i>{html.escape(label)}</i>)"
    else:
        pkg_title = f"<code>{html.escape(code)}</code>"
        
    lines = [
        f"📜 <b>CHI TIẾT TOÀN BỘ HÀNH TRÌNH ({carrier_name.upper()})</b>",
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"📦 <b>Mã đơn:</b> {pkg_title}",
        f"🏢 <b>Đơn vị:</b> {carrier_name}",
        f"📌 <b>Trạng thái:</b> <b>{html.escape(latest_status)}</b>",
        f"🕒 <b>Cập nhật:</b> {time_str}",
        "━━━━━━━━━━━━━━━━━━━━━━"
    ]
    
    if is_fallback or not history:
        lines.append("<i>Chưa có dữ liệu lịch sử các mốc vận chuyển chi tiết từ hãng.</i>")
    else:
        lines.append(f"📋 <b>Lịch sử chi tiết ({len(history)} mốc):</b>\n")
        for idx, ev in enumerate(history, 1):
            t_str = ev.get("time") or format_timestamp(ev.get("timestamp", 0))
            st = ev.get("status", "")
            loc = ev.get("location", "")
            
            ev_text = f"<b>{idx}.</b> 🕒 <code>{t_str}</code>\n   🔹 <b>{html.escape(st)}</b>"
            if loc and loc.lower() not in st.lower():
                ev_text += f"\n   📍 Địa điểm: {html.escape(loc)}"
            lines.append(ev_text)
            
    return "\n".join(lines)

def format_carrier_list_item(item: Any, idx: int = 1) -> str:
    """
    Định dạng hiển thị từng dòng đơn hàng cho lệnh /list.
    item có thể là sqlite3 Row / dict từ CSDL hoặc dict unified.
    """
    if hasattr(item, "keys"):
        d = dict(item)
    elif isinstance(item, dict):
        d = item
    else:
        d = {}
        
    code = d.get("tracking_number", "")
    carrier = d.get("carrier") or detect_carrier(code)
    carrier_name = d.get("carrier_name") or CARRIER_NAMES.get(carrier, "Vận chuyển")
    icon = CARRIER_ICONS.get(carrier, "📦")
    label = (d.get("label") or "").strip()
    status = d.get("last_status") or d.get("latest_status") or "Đang vận chuyển"
    ts = d.get("last_timestamp") or d.get("timestamp") or 0
    t_str = format_timestamp(ts) if ts else "N/A"
    edd = d.get("estimated_delivery") or ""
    
    code_esc = html.escape(code)
    check_cmd = format_check_command(code)
    label_part = f" (<i>{html.escape(label)}</i>)" if label and label.lower() not in ("none", "") else ""
    edd_badge = f" <b>[Dự kiến: {html.escape(edd)}]</b>" if edd else ""
    
    return (
        f"<b>{idx}.</b> <code>{code_esc}</code>{edd_badge}{label_part}\n"
        f"   {icon} {carrier_name} | 📌 <b>{html.escape(status)}</b>\n"
        f"   🕒 {t_str}\n"
        f"   👉 Xem hành trình: {check_cmd}"
    )
