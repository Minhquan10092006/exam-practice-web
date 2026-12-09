from contextlib import asynccontextmanager
from collections import defaultdict
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from fastapi import FastAPI, HTTPException, Body, Query, Header, Request
import asyncio
import time
import hashlib
import hmac
import secrets
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
from bson import ObjectId
import uvicorn
import os
import re
import json
import base64
import bson
from google import genai
from google.genai import types as genai_types
from pypdf import PdfReader
from dotenv import load_dotenv

# Load secrets from .env (must be before anything that reads os.getenv)
load_dotenv()

# --- PHẦN 1: CẤU HÌNH HỆ THỐNG (CONFIGURATION) ---

# Absolute path to project root (works regardless of cwd)
BASE_DIR = Path(__file__).resolve().parent

# Only override DNS when running locally (Render/Vercel set their own env vars)
if not os.getenv("RENDER") and not os.getenv("VERCEL"):
    import dns.resolver
    dns.resolver.default_resolver = dns.resolver.Resolver(configure=False)
    dns.resolver.default_resolver.nameservers = ["8.8.8.8", "8.8.4.4"]

# Cấu hình MongoDB — loaded from .env (maxPoolSize=5 để tránh chạm trần 500 connections của M0 Free)
MONGO_URI = os.getenv("MONGO_URI", "")
if not MONGO_URI:
    raise RuntimeError("Thiếu MONGO_URI trong file .env!")
client_db = AsyncIOMotorClient(
    MONGO_URI,
    maxPoolSize=5,
    minPoolSize=1,
    serverSelectionTimeoutMS=5000,
)
db = client_db.quizdb


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Tự động tạo MongoDB Indexes & TTL Indexes khi khởi động (bảo vệ dung lượng 512MB gói M0)."""
    try:
        await db.users.create_index("msv", unique=True)
        await db.user_data.create_index("msv", unique=True)
        await db.questions.create_index("subject")
        await db.questions.create_index("q_id")
        await db.results.create_index([("mssv", 1), ("timestamp", -1)])
        await db.ai_explanations.create_index("cache_key", unique=True)
        await db.orders.create_index("order_code", unique=True)
        await db.orders.create_index([("mssv", 1), ("created_at", -1)])
        await db.decks.create_index("deck_id", unique=True)
        await db.decks.create_index("content_hash")
        await db.decks.create_index([("owner_msv", 1), ("created_at", -1)])
        await db.decks.create_index([("is_public", 1), ("created_at", -1)])
        # TTL indexes: tự động xóa log rác để không bao giờ đầy 512MB MongoDB Free
        await db.logs.create_index("created_at", expireAfterSeconds=259200)          # 3 ngày
        await db.choices.create_index("created_at", expireAfterSeconds=604800)       # 7 ngày
        await db.security_logs.create_index("created_at", expireAfterSeconds=2592000) # 30 ngày
    except Exception as e:
        print(f"⚠️ Cảnh báo khởi tạo MongoDB indexes: {e}")
    yield


app = FastAPI(lifespan=lifespan)

# CORS — chỉ cho phép domain thực tế (thay * bằng domain cụ thể)
ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv("ALLOWED_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000").split(",")
    if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Cấu hình Gemini AI — loaded from .env
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
if not GEMINI_API_KEY:
    raise RuntimeError("Thiếu GEMINI_API_KEY trong file .env!")
client_gemini = genai.Client(api_key=GEMINI_API_KEY)

# Admin key — loaded from .env (KHÔNG còn hardcode trong code)
ADMIN_KEY = os.getenv("ADMIN_KEY", "")
if not ADMIN_KEY:
    raise RuntimeError("Thiếu ADMIN_KEY trong file .env!")

# Token secret — loaded from .env
_token_secret_str = os.getenv("AES_SECRET_KEY", "")
if not _token_secret_str:
    raise RuntimeError("Thiếu AES_SECRET_KEY trong file .env!")
TOKEN_SECRET = _token_secret_str.encode("utf-8")

# Admin token secret — separate from user token secret
ADMIN_TOKEN_SECRET = hashlib.sha256(TOKEN_SECRET + b":admin").digest()

# Cấu hình gói PRO & Thanh toán VietQR (từ .env)
VIETQR_BANK_ID = os.getenv("VIETQR_BANK_ID", "MB").strip()
VIETQR_ACCOUNT_NO = os.getenv("VIETQR_ACCOUNT_NO", "0123456789").strip()
VIETQR_ACCOUNT_NAME = os.getenv("VIETQR_ACCOUNT_NAME", "UET NET MASTER").strip()
PAYMENT_WEBHOOK_SECRET = os.getenv("PAYMENT_WEBHOOK_SECRET", "").strip()

FREE_DAILY_AI_EXPLAIN_LIMIT = 3
FREE_DAILY_AI_DASH_LIMIT = 1
FREE_QUESTION_LIMIT = int(os.getenv("FREE_QUESTION_LIMIT", "15"))
ENABLE_USER_AI = os.getenv("ENABLE_USER_AI", "false").strip().lower() == "true"

# Giới hạn bảo vệ chi phí API khi tạo bộ đề từ PDF/Văn bản
FREE_MONTHLY_DECK_LIMIT = int(os.getenv("FREE_MONTHLY_DECK_LIMIT", "1"))
PRO_MONTHLY_DECK_LIMIT = int(os.getenv("PRO_MONTHLY_DECK_LIMIT", "15"))
MAX_PDF_BYTES = 5 * 1024 * 1024  # Tối đa 5 MB
MAX_AI_INPUT_CHARS = 15000       # Cắt cứng 15.000 ký tự (~100đ/lần gọi Gemini Flash-Lite)

PRO_PLANS = {
    "exam_pass": {
        "id": "exam_pass",
        "name": "Gói Cứu Hộ Mùa Thi",
        "duration_label": "30 ngày",
        "days": 30,
        "amount": 39000,
        "badge": "PHỔ BIẾN",
    },
    "semester_pass": {
        "id": "semester_pass",
        "name": "Gói Cả Học Kỳ",
        "duration_label": "120 ngày",
        "days": 120,
        "amount": 79000,
        "badge": "TIẾT KIỆM 50%",
    },
}


# --- PHẦN 2: CÔNG CỤ HỖ TRỢ (HELPERS) ---


def server_clean_text(text):
    """Làm sạch text để so khớp (Dùng cho API get-answer)"""
    text = re.sub(r"<\/?[^>]+(>|$)", "", text)
    text = "".join(e for e in text if e.isalnum())
    return text.lower()


def question_helper(q) -> dict:
    return {
        "q_id": str(
            q.get("q_id", q["_id"])
        ),  # Ưu tiên lấy q_id nếu có, không thì lấy _id
        "q": q["q"],
        "options": q.get("options", []),
        "type": q.get("type", "multiple_choice"),  # short_answer or multiple_choice
    }


def hash_password(password: str, salt: str = None) -> tuple:
    """Hash password with SHA-256 + salt. Returns (hash, salt)."""
    if salt is None:
        salt = secrets.token_hex(16)
    hashed = hashlib.sha256((salt + password).encode("utf-8")).hexdigest()
    return hashed, salt


def create_token(msv: str) -> str:
    """Create a simple HMAC-based session token: base64(msv:timestamp:hmac)"""
    ts = str(int(time.time()))
    payload = f"{msv}:{ts}"
    sig = hmac.new(TOKEN_SECRET, payload.encode("utf-8"), hashlib.sha256).hexdigest()
    token_raw = f"{msv}:{ts}:{sig}"
    return base64.urlsafe_b64encode(token_raw.encode("utf-8")).decode("utf-8")


def verify_token(token: str) -> str | None:
    """Verify token and return msv if valid (tokens valid for 7 days). Returns None if invalid."""
    try:
        decoded = base64.urlsafe_b64decode(token.encode("utf-8")).decode("utf-8")
        parts = decoded.split(":")
        if len(parts) != 3:
            return None
        msv, ts, sig = parts
        # Verify HMAC
        expected = hmac.new(TOKEN_SECRET, f"{msv}:{ts}".encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        # Check expiry (7 days)
        if int(time.time()) - int(ts) > 7 * 86400:
            return None
        return msv
    except Exception:
        return None


def require_token(token: str) -> str:
    """Verify user token, raise 401 if invalid. Returns msv."""
    if not token:
        raise HTTPException(status_code=401, detail="Token không được cung cấp!")
    msv = verify_token(token)
    if not msv:
        raise HTTPException(status_code=401, detail="Token không hợp lệ hoặc đã hết hạn!")
    return msv


def create_admin_token() -> str:
    """Create an admin session token (separate from user tokens)."""
    ts = str(int(time.time()))
    payload = f"__admin__:{ts}"
    sig = hmac.new(ADMIN_TOKEN_SECRET, payload.encode("utf-8"), hashlib.sha256).hexdigest()
    token_raw = f"__admin__:{ts}:{sig}"
    return base64.urlsafe_b64encode(token_raw.encode("utf-8")).decode("utf-8")


def verify_admin_token(token: str) -> bool:
    """Verify admin token. Returns True if valid."""
    try:
        decoded = base64.urlsafe_b64decode(token.encode("utf-8")).decode("utf-8")
        parts = decoded.split(":")
        if len(parts) != 3:
            return False
        prefix, ts, sig = parts
        if prefix != "__admin__":
            return False
        expected = hmac.new(ADMIN_TOKEN_SECRET, f"__admin__:{ts}".encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return False
        # Admin tokens valid for 24 hours
        if int(time.time()) - int(ts) > 24 * 3600:
            return False
        return True
    except Exception:
        return False


def require_admin_token(token: str):
    """Verify admin token, raise 401/403 if invalid."""
    if not token:
        raise HTTPException(status_code=401, detail="Admin token không được cung cấp!")
    if not verify_admin_token(token):
        raise HTTPException(status_code=403, detail="Admin token không hợp lệ hoặc đã hết hạn!")


def extract_token(authorization: str | None = None, fallback: str | None = None) -> str:
    """Ưu tiên lấy token từ header Authorization: Bearer <token>, fallback về query/body cũ."""
    if authorization:
        parts = authorization.strip().split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1].strip()
        return authorization.strip()
    return (fallback or "").strip()


# --- IN-MEMORY RATE LIMITER (chống brute-force & spam Gemini API) ---
_rate_limit_buckets: dict[str, list[float]] = defaultdict(list)


def get_client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def check_rate_limit(key: str, max_requests: int, window_seconds: int = 60):
    now = time.time()
    cutoff = now - window_seconds
    timestamps = [t for t in _rate_limit_buckets[key] if t > cutoff]
    if len(timestamps) >= max_requests:
        _rate_limit_buckets[key] = timestamps
        raise HTTPException(
            status_code=429,
            detail=f"Bạn thao tác quá nhanh! Vui lòng thử lại sau {window_seconds} giây.",
        )
    timestamps.append(now)
    _rate_limit_buckets[key] = timestamps


GEMINI_FALLBACK_MODELS = [
    "gemini-2.5-flash-lite",
    "gemini-2.5-flash",
    "gemini-3.1-flash-lite-preview",
]


async def generate_ai_text(
    prompt: str,
    model: str | None = None,
    max_output_tokens: int = 4096,
) -> str:
    """Gọi Gemini AI qua thread pool + tự động fallback sang model dự phòng nếu dính 503/429."""
    models_to_try = [model] + [m for m in GEMINI_FALLBACK_MODELS if m != model] if model else list(GEMINI_FALLBACK_MODELS)
    config = genai_types.GenerateContentConfig(max_output_tokens=max_output_tokens)
    last_err = None
    for m in models_to_try:
        try:
            response = await asyncio.to_thread(
                client_gemini.models.generate_content,
                model=m,
                contents=prompt,
                config=config,
            )
            if response and response.text:
                return response.text
        except Exception as e:
            last_err = e
            print(f"⚠️ Gemini model '{m}' lỗi ({type(e).__name__}): {str(e)[:120]} — thử model dự phòng...")
    raise last_err or RuntimeError("Tất cả model Gemini dự phòng đều đang bận!")


async def fetch_questions_map(q_ids: list[str]) -> dict[str, dict]:
    """Batch query tất cả câu hỏi trong 1 lần gọi MongoDB (fix lỗi N+1 query)."""
    if not q_ids:
        return {}
    str_ids = [str(qid) for qid in q_ids if qid is not None]
    obj_ids = []
    for qid in str_ids:
        try:
            obj_ids.append(ObjectId(qid))
        except Exception:
            pass

    or_clauses = [{"q_id": {"$in": str_ids}}]
    if obj_ids:
        or_clauses.append({"_id": {"$in": obj_ids}})

    q_map: dict[str, dict] = {}
    cursor = db.questions.find({"$or": or_clauses})
    async for doc in cursor:
        if "q_id" in doc and doc["q_id"] is not None:
            q_map[str(doc["q_id"])] = doc
        q_map[str(doc["_id"])] = doc
    return q_map


def _today_key() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def get_user_plan_info(user_doc: dict | None) -> dict:
    """Tính trạng thái gói Free/Pro và lượt AI còn lại trong ngày của user."""
    now = time.time()
    pro_expires_at = (user_doc or {}).get("pro_expires_at", 0) or 0
    is_pro = bool(pro_expires_at > now)
    today = _today_key()
    month_key = time.strftime("%Y-%m", time.gmtime())
    usage_today = ((user_doc or {}).get("ai_usage") or {}).get(today) or {}
    explain_used = int(usage_today.get("explain", 0))
    dash_used = int(usage_today.get("dashboard", 0))
    decks_used_month = int(((user_doc or {}).get("deck_usage") or {}).get(month_key, 0))
    deck_limit = PRO_MONTHLY_DECK_LIMIT if is_pro else FREE_MONTHLY_DECK_LIMIT

    return {
        "plan": "pro" if is_pro else "free",
        "is_pro": is_pro,
        "pro_expires_at": pro_expires_at if is_pro else None,
        "free_question_limit": FREE_QUESTION_LIMIT,
        "enable_user_ai": ENABLE_USER_AI,
        "decks_used_month": decks_used_month,
        "deck_monthly_limit": deck_limit,
        "decks_remaining_month": max(0, deck_limit - decks_used_month),
        "ai_explain_used": explain_used,
        "ai_explain_limit": None if is_pro else FREE_DAILY_AI_EXPLAIN_LIMIT,
        "ai_explain_remaining": None if is_pro else max(0, FREE_DAILY_AI_EXPLAIN_LIMIT - explain_used),
        "ai_dash_used": dash_used,
        "ai_dash_limit": None if is_pro else FREE_DAILY_AI_DASH_LIMIT,
    }


async def consume_ai_quota(msv: str, feature: str, free_limit: int) -> dict:
    """Kiểm tra & trừ lượt AI theo ngày cho gói Free. Gói Pro không giới hạn."""
    user = await db.users.find_one({"msv": msv})
    plan_info = get_user_plan_info(user)
    if plan_info["is_pro"]:
        return plan_info

    today = _today_key()
    used = int((((user or {}).get("ai_usage") or {}).get(today) or {}).get(feature, 0))
    if used >= free_limit:
        label = "AI Giải thích" if feature == "explain" else "AI Phân tích Dashboard"
        raise HTTPException(
            status_code=402,
            detail=f"Bạn đã dùng hết {free_limit}/{free_limit} lượt {label} miễn phí hôm nay! Nâng cấp PRO (chỉ 39k) để mở khóa không giới hạn.",
        )

    await db.users.update_one(
        {"msv": msv},
        {"$inc": {f"ai_usage.{today}.{feature}": 1}},
    )
    return plan_info


async def activate_user_pro(msv: str, days: int) -> float:
    """Kích hoạt hoặc cộng dồn ngày sử dụng gói PRO cho user."""
    now = time.time()
    user = await db.users.find_one({"msv": msv})
    current_exp = (user or {}).get("pro_expires_at", 0) or 0
    base_ts = max(now, current_exp)
    new_exp = base_ts + days * 86400
    await db.users.update_one(
        {"msv": msv},
        {"$set": {"plan": "pro", "pro_expires_at": new_exp}},
    )
    return new_exp


# --- PHẦN 3: CÁC ĐIỂM CUỐI (ENDPOINTS) ---


@app.get("/")
async def read_index():
    index_path = BASE_DIR / "index.html"
    if index_path.exists():
        return FileResponse(index_path)
    return {"error": "Không tìm thấy file index.html!"}


# --- PHẦN 3A: AUTHENTICATION ENDPOINTS ---


@app.post("/api/auth/signup")
async def auth_signup(request: Request, data: dict = Body(...)):
    """Đăng ký tài khoản mới với MSV, tên, và mật khẩu"""
    check_rate_limit(f"signup:{get_client_ip(request)}", max_requests=5, window_seconds=60)
    msv = (data.get("msv") or "").strip()
    password = (data.get("password") or "").strip()
    name = (data.get("name") or "").strip()

    if not msv or not password:
        raise HTTPException(status_code=400, detail="MSV và mật khẩu không được để trống!")
    if len(password) < 6:
        raise HTTPException(status_code=400, detail="Mật khẩu phải có ít nhất 6 ký tự!")
    if not name:
        raise HTTPException(status_code=400, detail="Họ và tên không được để trống!")

    # Check if MSV already exists
    existing = await db.users.find_one({"msv": msv})
    if existing:
        raise HTTPException(status_code=409, detail="MSV này đã được đăng ký!")

    # Hash password and store
    hashed, salt = hash_password(password)
    await db.users.insert_one({
        "msv": msv,
        "name": name,
        "password_hash": hashed,
        "salt": salt,
        "role": "student",  # Thêm role mặc định
        "created_at": time.time()
    })

    # Initialize empty user data
    await db.user_data.insert_one({
        "msv": msv,
        "dashboard": {"events": [], "streak": 0, "lastDate": ""},
        "wrong_questions": [],
        "sr_data": {}
    })

    token = create_token(msv)
    return {
        "status": "success",
        "token": token,
        "msv": msv,
        "name": name,
        **get_user_plan_info({}),
    }


@app.post("/api/auth/login")
async def auth_login(request: Request, data: dict = Body(...)):
    """Đăng nhập bằng MSV và mật khẩu"""
    check_rate_limit(f"login:{get_client_ip(request)}", max_requests=10, window_seconds=60)
    msv = (data.get("msv") or "").strip()
    password = (data.get("password") or "").strip()

    if not msv or not password:
        raise HTTPException(status_code=400, detail="MSV và mật khẩu không được để trống!")

    user = await db.users.find_one({"msv": msv})
    if not user:
        raise HTTPException(status_code=401, detail="MSV không tồn tại!")

    # Verify password (dùng compare_digest chống timing attack)
    hashed, _ = hash_password(password, user["salt"])
    if not hmac.compare_digest(hashed, user["password_hash"]):
        raise HTTPException(status_code=401, detail="Mật khẩu không đúng!")

    token = create_token(msv)
    return {
        "status": "success",
        "token": token,
        "msv": msv,
        "name": user.get("name", ""),
        **get_user_plan_info(user),
    }


@app.get("/api/auth/me")
async def auth_me(
    token: str | None = Query(None),
    authorization: str | None = Header(None),
):
    """Xác minh token và trả về thông tin user + gói Free/Pro"""
    msv = require_token(extract_token(authorization, token))
    user = await db.users.find_one({"msv": msv})
    if not user:
        raise HTTPException(status_code=401, detail="User không tồn tại!")
    return {"msv": msv, "name": user.get("name", ""), **get_user_plan_info(user)}


# --- PHẦN 3B: USER DATA PERSISTENCE ---


@app.get("/api/user-data/{msv}")
async def get_user_data(
    msv: str,
    token: str | None = Query(None),
    authorization: str | None = Header(None),
):
    """Lấy toàn bộ dữ liệu học tập của user (dashboard, wrong_qs, sr)"""
    token_msv = verify_token(extract_token(authorization, token))
    if not token_msv or token_msv != msv:
        raise HTTPException(status_code=401, detail="Unauthorized")

    doc = await db.user_data.find_one({"msv": msv})
    if not doc:
        return {"dashboard": {"events": [], "streak": 0, "lastDate": ""}, "wrong_questions": [], "sr_data": {}}

    return {
        "dashboard": doc.get("dashboard", {"events": [], "streak": 0, "lastDate": ""}),
        "wrong_questions": doc.get("wrong_questions", []),
        "sr_data": doc.get("sr_data", {})
    }


@app.put("/api/user-data/{msv}")
async def save_user_data(
    msv: str,
    data: dict = Body(...),
    authorization: str | None = Header(None),
):
    """Lưu/cập nhật dữ liệu học tập của user"""
    token_msv = verify_token(extract_token(authorization, data.get("token", "")))
    if not token_msv or token_msv != msv:
        raise HTTPException(status_code=401, detail="Unauthorized")

    update_doc = {}
    if "dashboard" in data:
        update_doc["dashboard"] = data["dashboard"]
    if "wrong_questions" in data:
        update_doc["wrong_questions"] = data["wrong_questions"]
    if "sr_data" in data:
        update_doc["sr_data"] = data["sr_data"]

    if update_doc:
        await db.user_data.update_one(
            {"msv": msv},
            {"$set": update_doc},
            upsert=True
        )

    return {"status": "saved"}


# --- PHẦN 3C: AI DASHBOARD ANALYSIS ---


@app.post("/api/analyze-dashboard")
async def analyze_dashboard(
    data: dict = Body(...),
    authorization: str | None = Header(None),
):
    """Phân tích dashboard thông minh — tự động dùng thuật toán 0đ quota khi ENABLE_USER_AI=false"""
    msv = require_token(extract_token(authorization, data.get("token", "")))
    check_rate_limit(f"ai_dash:{msv}", max_requests=10, window_seconds=60)

    quiz_count = int(data.get("quizCount", 0) or 0)
    accuracy = float(data.get("accuracy", 0) or 0)
    streak = int(data.get("streak", 0) or 0)
    cards_learned = int(data.get("cardsLearned", 0) or 0)
    wrong_count = int(data.get("wrongCount", 0) or 0)
    subject_stats = data.get("subjectStats") or {}

    if not ENABLE_USER_AI:
        # Phân tích theo thuật toán server-side: phản hồi <20ms, 0 lần gọi Gemini, không bao giờ dính 429
        weak_subj = None
        weak_acc = 101.0
        strong_subj = None
        strong_acc = -1.0
        for subj, st in subject_stats.items():
            tot = int((st or {}).get("total", 0) or 0)
            cor = int((st or {}).get("correct", 0) or 0)
            if tot > 0:
                pct = (cor / tot) * 100.0
                if pct < weak_acc:
                    weak_acc = pct
                    weak_subj = subj
                if pct > strong_acc:
                    strong_acc = pct
                    strong_subj = subj

        level = (
            "🔥 Xuất sắc — sẵn sàng ăn điểm A/A+!"
            if accuracy >= 85
            else ("⚡ Khá tốt — cần siết lại các câu hay sai để bứt phá." if accuracy >= 65 else "🚨 Cần tăng tốc ôn tập ngay trước kỳ thi!")
        )
        lines = [
            f"📊 ĐÁNH GIÁ TỔNG QUAN: {level}",
            f"• Đã hoàn thành {quiz_count} bài thi | Độ chính xác trung bình: {accuracy:.1f}% | Streak: {streak} ngày | Flashcard: {cards_learned} thẻ.",
            "",
            "🎯 ĐIỂM MẠNH & ĐIỂM YẾU:",
        ]
        if strong_subj:
            lines.append(f"• Môn tốt nhất: {strong_subj} ({strong_acc:.1f}% chính xác).")
        if weak_subj and weak_subj != strong_subj:
            lines.append(f"• Môn cần ưu tiên ôn gấp: {weak_subj} ({weak_acc:.1f}% chính xác).")
        elif weak_subj:
            lines.append(f"• Môn đang ôn: {weak_subj} ({weak_acc:.1f}% chính xác).")
        if wrong_count > 0:
            lines.append(f"• Bạn đang có {wrong_count} câu sai chưa master — đây là mỏ điểm dễ gỡ nhất!")

        lines.extend([
            "",
            "🚀 CHIẾN LƯỢC ÔN THI HIỆU QUẢ:",
            "1. Vào mục Flashcard → chọn 'Luyện câu sai' để xử lý dứt điểm toàn bộ câu hay nhầm (đúng 2 lần liên tiếp sẽ tự đánh dấu Master).",
            "2. Duy trì làm ít nhất 1 đề Practice mỗi ngày để giữ chuỗi Streak và phản xạ đọc đề nhanh.",
            "3. Trước ngày thi 24h, chạy lại chế độ Quiz bấm giờ để rèn tâm lý phòng thi.",
        ])
        return {"analysis": "\n".join(lines), "mode": "smart_analytics"}

    await consume_ai_quota(msv, "dashboard", FREE_DAILY_AI_DASH_LIMIT)

    try:
        prompt = (
            "Bạn là một trợ lý học tập AI. Hãy phân tích dữ liệu học tập sau của sinh viên "
            "và đưa ra lời khuyên cụ thể để cải thiện điểm số trong kỳ thi.\n\n"
            f"Dữ liệu:\n"
            f"- Tổng số bài thi: {quiz_count}\n"
            f"- Tỷ lệ đúng trung bình: {accuracy}%\n"
            f"- Số ngày streak học liên tiếp: {streak}\n"
            f"- Số thẻ flashcard đã học: {cards_learned}\n"
            f"- Số câu sai chưa master: {wrong_count}\n"
            f"- Thống kê theo môn: {json.dumps(subject_stats, ensure_ascii=False)}\n"
            f"- Lịch sử gần đây (10 bài gần nhất): {json.dumps(data.get('recentHistory', []), ensure_ascii=False)}\n\n"
            "Yêu cầu:\n"
            "1. Đánh giá tổng quan hiệu suất học tập (ngắn gọn).\n"
            "2. Chỉ ra điểm mạnh và điểm yếu cụ thể.\n"
            "3. Đưa ra 3-5 lời khuyên CỤ THỂ, HÀNH ĐỘNG ĐƯỢC để cải thiện điểm số.\n"
            "4. Gợi ý chiến lược ôn thi hiệu quả dựa trên dữ liệu.\n"
            "5. Trả lời bằng tiếng Việt, ngắn gọn, rõ ràng, dùng emoji để sinh động.\n"
        )

        text = await generate_ai_text(prompt)
        return {"analysis": text, "mode": "gemini_ai"}
    except Exception as e:
        print(f"Lỗi AI Dashboard Analysis: {e}")
        return {"analysis": "⚠️ Hệ thống AI đang bận, vui lòng thử lại sau!"}


@app.get("/api/questions/{subject}")
async def get_questions(
    subject: str,
    token: str | None = Query(None),
    authorization: str | None = Header(None),
):
    """Lấy đề thi theo môn — Free giới hạn FREE_QUESTION_LIMIT câu, PRO mở khóa 100% ngân hàng đề"""
    msv = require_token(extract_token(authorization, token))

    try:
        user = await db.users.find_one({"msv": msv})
        plan_info = get_user_plan_info(user)
        is_pro = plan_info["is_pro"]

        total_in_bank = await db.questions.count_documents({"subject": subject})
        query_limit = 1000 if is_pro else FREE_QUESTION_LIMIT

        cursor = db.questions.find({"subject": subject}).limit(query_limit)
        questions = []
        async for q in cursor:
            questions.append(question_helper(q))

        if not questions:
            return {
                "questions": [],
                "total_in_bank": 0,
                "is_limited": False,
                "free_limit": FREE_QUESTION_LIMIT,
                "is_pro": is_pro,
                "message": "No questions found for this subject",
            }

        return {
            "questions": questions,
            "total_in_bank": total_in_bank,
            "is_limited": (not is_pro) and (total_in_bank > FREE_QUESTION_LIMIT),
            "free_limit": FREE_QUESTION_LIMIT,
            "is_pro": is_pro,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/get-answers")
async def get_answers(
    data: dict = Body(...),
    authorization: str | None = Header(None),
):
    """Lấy đáp án — YÊU CẦU TOKEN (batch query 1 lần, fix N+1)"""
    require_token(extract_token(authorization, data.get("token", "")))

    q_ids = data.get("q_ids", [])
    try:
        q_map = await fetch_questions_map(q_ids)
        answers = {}
        for q_id in q_ids:
            q = q_map.get(str(q_id))
            if q:
                if q.get("type") == "short_answer":
                    answers[q_id] = {"type": "short_answer", "ans": q.get("ans", "")}
                else:
                    answers[q_id] = q.get("answer", q.get("ans"))
        return answers
    except Exception as e:
        return {"error": str(e)}


@app.post("/api/grade-quiz")
async def grade_quiz(
    data: dict = Body(...),
    authorization: str | None = Header(None),
):
    """Chấm điểm bài thi SERVER-SIDE — batch query 1 lần, không chấm ở frontend"""
    msv = require_token(extract_token(authorization, data.get("token", "")))

    subject = data.get("subject", "")
    answers = data.get("answers", [])  # [{q_id, choice}]

    if not answers:
        raise HTTPException(status_code=400, detail="Không có câu trả lời!")

    try:
        q_ids = [ans.get("q_id", "") for ans in answers if ans.get("q_id")]
        q_map = await fetch_questions_map(q_ids)

        correct = 0
        total = len(answers)
        results = []

        for ans in answers:
            q_id = ans.get("q_id", "")
            user_choice = ans.get("choice")
            q = q_map.get(str(q_id))

            if not q:
                results.append({
                    "q_id": q_id,
                    "user_choice": user_choice,
                    "correct_choice": None,
                    "is_correct": False,
                    "type": "unknown"
                })
                continue

            q_type = q.get("type", "multiple_choice")
            is_correct = False

            if q_type == "short_answer":
                correct_ans = q.get("ans", "")
                results.append({
                    "q_id": q_id,
                    "user_choice": user_choice,
                    "correct_choice": {"type": "short_answer", "ans": correct_ans},
                    "is_correct": None,  # Fill questions: tự đối chiếu
                    "type": "short_answer",
                    "q": q.get("q", ""),
                    "options": q.get("options", [])
                })
            else:
                correct_choice = q.get("answer", q.get("ans"))
                is_correct = (
                    user_choice is not None
                    and user_choice != -1
                    and correct_choice is not None
                    and str(user_choice).strip() == str(correct_choice).strip()
                )
                if is_correct:
                    correct += 1
                results.append({
                    "q_id": q_id,
                    "user_choice": user_choice,
                    "correct_choice": correct_choice,
                    "is_correct": is_correct,
                    "type": "multiple_choice",
                    "q": q.get("q", ""),
                    "options": q.get("options", [])
                })

        # Lưu kết quả vào DB
        result_doc = {
            "mssv": msv,
            "subject": subject,
            "score": f"{correct}/{total}",
            "correct": correct,
            "total": total,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "status": "COMPLETED"
        }
        await db.results.insert_one(result_doc)

        return {
            "status": "success",
            "correct": correct,
            "total": total,
            "results": results
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/heartbeat")
async def receive_heartbeat(
    data: dict = Body(...),
    authorization: str | None = Header(None),
):
    """Lắng nghe nhịp tim liêm chính — yêu cầu token & tự xóa sau 3 ngày (TTL)"""
    msv = require_token(extract_token(authorization, data.get("token", "")))
    await db.logs.insert_one({
        "mssv": msv,
        "event": data.get("event", "heartbeat"),
        "created_at": datetime.now(timezone.utc),
    })
    return {"status": "recorded"}


@app.post("/api/analyze-integrity")
async def analyze_integrity(
    behavior_data: dict = Body(...),
    authorization: str | None = Header(None),
):
    """Phân tích hành vi thi — dùng thuật toán 0đ quota khi ENABLE_USER_AI=false"""
    msv = require_token(extract_token(authorization, behavior_data.get("token", "")))
    check_rate_limit(f"ai_integrity:{msv}", max_requests=10, window_seconds=60)

    if not ENABLE_USER_AI:
        tab_outs = int(behavior_data.get("tabOuts", behavior_data.get("tabSwitches", 0)) or 0)
        fast_ans = int(behavior_data.get("fastAnswers", 0) or 0)
        dev_tools = int(behavior_data.get("devTools", 0) or 0)
        mouse_leaves = int(behavior_data.get("mouseLeaves", 0) or 0)
        risk = tab_outs * 30 + dev_tools * 40 + fast_ans * 10 + min(mouse_leaves * 3, 20)
        if risk == 0:
            verdict = "🟢 ĐỘ TIN CẬY TUYỆT ĐỐI (100/100) — Không phát hiện bất kỳ hành vi bất thường nào trong suốt phiên thi."
        elif risk < 40:
            verdict = f"🟡 ĐỘ TIN CẬY KHÁ ({max(60, 100 - risk)}/100) — Ghi nhận một vài thao tác nhỏ (chuyển tab: {tab_outs}, rời chuột: {mouse_leaves}, trả lời siêu nhanh: {fast_ans})."
        else:
            verdict = f"🔴 CẢNH BÁO RỦI RO CAO ({max(10, 100 - risk)}/100) — Phát hiện nhiều tín hiệu đáng ngờ (chuyển tab: {tab_outs}, DevTools: {dev_tools}, trả lời siêu nhanh: {fast_ans})."
        return {"analysis": verdict, "mode": "rule_guard"}

    try:
        safe_data = {k: v for k, v in behavior_data.items() if k != "token"}
        prompt = f"Phân tích dữ liệu thi Cyberpunk: {safe_data}"
        text = await generate_ai_text(prompt)
        return {"analysis": text, "mode": "gemini_ai"}
    except Exception as e:
        print(f"Lỗi AI System: {e}")
        return {"analysis": "Hệ thống AI Guard đang bận, vui lòng thử lại sau!"}


@app.post("/api/submit")
async def submit_score():
    """Đã tắt để chống gian lận gửi điểm từ client — sử dụng /api/grade-quiz"""
    raise HTTPException(
        status_code=410,
        detail="Endpoint /api/submit đã ngưng hoạt động. Vui lòng dùng /api/grade-quiz để chấm điểm server-side!",
    )


# --- ENDPOINT NHẬN LỰA CHỌN CỦA THÍ SINH ---
@app.post("/api/submit-choice")
async def submit_choice(
    data: dict = Body(...),
    authorization: str | None = Header(None),
):
    """Nhận lựa chọn của thí sinh — yêu cầu token & tự xóa sau 7 ngày (TTL)"""
    msv = require_token(extract_token(authorization, data.get("token", "")))

    try:
        log_data = {
            "mssv": msv,
            "q_id": data.get("q_id"),
            "choice": data.get("choice"),
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "created_at": datetime.now(timezone.utc),
        }
        await db.choices.insert_one(log_data)
        return {"status": "received", "message": "Lựa chọn đã được ghi nhận"}
    except Exception as e:
        print(f"Lỗi lưu lựa chọn: {e}")
        raise HTTPException(
            status_code=500, detail="Server đang bận, vui lòng thử lại!"
        )


# --- GHI NHẬN VI PHẠM & ĐÌNH CHỈ THÍ SINH ---
@app.post("/api/security-breach")
async def security_breach(
    data: dict = Body(...),
    authorization: str | None = Header(None),
):
    """Ghi lại vết gian lận — yêu cầu token & tự xóa log sau 30 ngày (TTL)"""
    msv = require_token(extract_token(authorization, data.get("token", "")))

    try:
        now_utc = datetime.now(timezone.utc)
        breach_data = {
            "mssv": msv,
            "user": data.get("user", "Unknown"),
            "reason": data.get("reason"),
            "timestamp": data.get("timestamp"),
            "created_at": now_utc,
        }
        await db.security_logs.insert_one(breach_data)

        await db.results.insert_one({
            "mssv": msv,
            "user": data.get("user", "Unknown"),
            "status": "DISQUALIFIED",
            "reason": data.get("reason"),
            "timestamp": data.get("timestamp"),
        })
        print(f"🚨 CẢNH BÁO: Thí sinh {msv} đã bị đình chỉ do {data.get('reason')}")
        return {"status": "logged_and_disqualified"}
    except Exception as e:
        return {"error": str(e)}


@app.get("/api/dashboard/{mssv}")
async def get_dashboard_stats(
    mssv: str,
    token: str | None = Query(None),
    authorization: str | None = Header(None),
):
    """Lấy thống kê tổng hợp cho Dashboard — yêu cầu token và verify MSV khớp"""
    token_msv = require_token(extract_token(authorization, token))
    if token_msv != mssv:
        raise HTTPException(status_code=403, detail="Không có quyền xem dashboard người khác!")

    try:
        quiz_count = await db.results.count_documents({"mssv": mssv, "status": "COMPLETED"})

        cursor = db.results.find({"mssv": mssv}).sort("timestamp", -1).limit(20)
        history = []
        async for r in cursor:
            history.append({
                "status": r.get("status", ""),
                "timestamp": r.get("timestamp", ""),
                "score": r.get("score", ""),
            })

        return {
            "quiz_count": quiz_count,
            "history": history,
        }
    except Exception as e:
        return {"error": str(e)}


# --- PHẦN 4: API MỚI — DANH SÁCH MÔN HỌC & GIẢI THÍCH AI ---


@app.get("/api/subjects")
async def get_subjects():
    """Lấy danh sách các môn học có trong ngân hàng câu hỏi"""
    try:
        subjects = await db.questions.distinct("subject")
        return subjects
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/explain")
async def explain_answer(
    data: dict = Body(...),
    authorization: str | None = Header(None),
):
    """Gọi Gemini AI giải thích đáp án — có CACHE MongoDB + tôn trọng công tắc ENABLE_USER_AI"""
    msv = require_token(extract_token(authorization, data.get("token", "")))

    question = (data.get("question") or "").strip()
    options = data.get("options", [])
    correct_answer = str(data.get("correct_answer", "")).strip()
    user_answer = str(data.get("user_answer", "")).strip()

    if not question:
        raise HTTPException(status_code=400, detail="Thiếu nội dung câu hỏi!")

    # Tạo cache key chuẩn hóa để nhiều sinh viên hỏi cùng 1 câu chỉ tốn 1 lần gọi Gemini
    raw_key = json.dumps(
        {
            "q": question,
            "o": options,
            "c": correct_answer,
            "u": user_answer,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    cache_key = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()

    # 1. Kiểm tra cache MongoDB trước (trả về tức thì <100ms, không tốn quota Gemini)
    try:
        cached_doc = await db.ai_explanations.find_one({"cache_key": cache_key})
        if cached_doc and cached_doc.get("explanation"):
            return {"explanation": cached_doc["explanation"], "cached": True}
    except Exception as e:
        print(f"Cảnh báo đọc AI cache: {e}")

    # Nếu đang tắt gọi AI realtime cho user (ENABLE_USER_AI=false), trả lời gọn mà không gọi Gemini
    if not ENABLE_USER_AI:
        return {
            "explanation": (
                f"📌 Đáp án đúng: {correct_answer}\n\n"
                "ℹ️ Tính năng giải thích AI trực tiếp đang tạm đóng để đảm bảo tốc độ tối đa cho mùa thi. "
                "Hãy lưu câu này vào mục 'Luyện câu sai' (Flashcard) để ôn lặp lại nhé!"
            ),
            "cached": False,
            "ai_disabled": True,
        }

    # 2. Chỉ kiểm tra quota & rate limit khi thực sự gọi Gemini API
    await consume_ai_quota(msv, "explain", FREE_DAILY_AI_EXPLAIN_LIMIT)
    check_rate_limit(f"ai_explain:{msv}", max_requests=20, window_seconds=60)

    try:
        options_text = "\n".join(
            [f"  {i+1}. {opt}" for i, opt in enumerate(options)]
        )
        prompt = (
            f"Hãy giải thích câu hỏi trắc nghiệm sau bằng tiếng Việt:\n\n"
            f"Câu hỏi: {question}\n"
            f"Các đáp án:\n{options_text}\n"
            f"Đáp án đúng: {correct_answer}\n"
            f"Đáp án người dùng chọn: {user_answer}\n\n"
            f"Yêu cầu:\n"
            f"1. Giải thích tại sao đáp án đúng là đúng.\n"
            f"2. Nếu đáp án người dùng chọn khác đáp án đúng, giải thích tại sao nó sai.\n"
            f"3. Đưa ra một mẹo ghi nhớ ngắn gọn để nhớ kiến thức này.\n"
        )

        explanation = await generate_ai_text(prompt)

        # Lưu vào MongoDB cache cho các lượt hỏi sau
        if explanation:
            try:
                await db.ai_explanations.update_one(
                    {"cache_key": cache_key},
                    {
                        "$set": {
                            "cache_key": cache_key,
                            "explanation": explanation,
                            "updated_at": datetime.now(timezone.utc),
                        }
                    },
                    upsert=True,
                )
            except Exception as e:
                print(f"Cảnh báo ghi AI cache: {e}")

        return {"explanation": explanation, "cached": False}
    except Exception as e:
        print(f"Lỗi Gemini AI (explain): {e}")
        raise HTTPException(
            status_code=500,
            detail="Gemini AI đang gặp sự cố, vui lòng thử lại sau!",
        )


# --- PHẦN 5: API QUẢN TRỊ (ADMIN ENDPOINTS) ---


@app.post("/api/admin/login")
async def admin_login(request: Request, data: dict = Body(...)):
    """Admin đăng nhập bằng admin key — server-side verification + rate limit"""
    check_rate_limit(f"admin_login:{get_client_ip(request)}", max_requests=5, window_seconds=60)
    admin_key = (data.get("admin_key") or "").strip()
    if not admin_key:
        raise HTTPException(status_code=400, detail="Thiếu admin key!")

    if not hmac.compare_digest(admin_key, ADMIN_KEY):
        raise HTTPException(status_code=403, detail="Admin key không hợp lệ!")

    admin_token = create_admin_token()
    return {"status": "success", "admin_token": admin_token}


@app.get("/api/admin/questions")
async def admin_get_questions(
    admin_token: str | None = Query(None, description="Admin token"),
    authorization: str | None = Header(None),
    subject: str = Query(None, description="Lọc theo môn học"),
    search: str = Query(None, description="Tìm kiếm trong nội dung câu hỏi"),
    skip: int = Query(0, ge=0, description="Số câu bỏ qua (phân trang)"),
    limit: int = Query(200, ge=1, le=500, description="Số câu tối đa mỗi trang"),
):
    """Lấy danh sách câu hỏi cho trang quản trị — YÊU CẦU ADMIN TOKEN"""
    require_admin_token(extract_token(authorization, admin_token))

    try:
        query_filter = {}
        if subject:
            query_filter["subject"] = subject
        if search:
            query_filter["q"] = {"$regex": re.escape(search), "$options": "i"}

        cursor = db.questions.find(query_filter).skip(skip).limit(limit)
        questions = []
        async for q in cursor:
            q_type = q.get("type", "multiple_choice")
            questions.append({
                "_id": str(q["_id"]),
                "q_id": str(q.get("q_id", q["_id"])),
                "q": q.get("q", ""),
                "options": q.get("options", []),
                "answer": q.get("answer", q.get("ans")),
                "subject": q.get("subject", ""),
                "type": q_type,
                "ans_text": q.get("ans", "") if q_type == "short_answer" else "",
            })
        return questions
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/admin/question")
async def admin_create_question(
    data: dict = Body(...),
    authorization: str | None = Header(None),
):
    """Thêm câu hỏi mới — yêu cầu admin_token"""
    require_admin_token(extract_token(authorization, data.get("admin_token", "")))

    q_type = data.get("type", "multiple_choice")
    if not data.get("q"):
        raise HTTPException(status_code=400, detail="Thiếu nội dung câu hỏi!")
    if q_type == "short_answer" and not data.get("ans"):
        raise HTTPException(status_code=400, detail="Thiếu đáp án cho câu hỏi điền!")
    if q_type != "short_answer" and not data.get("options"):
        raise HTTPException(status_code=400, detail="Thiếu các lựa chọn cho câu trắc nghiệm!")

    try:
        q_id = f"admin_{int(time.time())}"
        new_question = {
            "q_id": q_id,
            "q": data["q"],
            "options": data.get("options", []),
            "subject": data.get("subject", "general"),
            "type": q_type,
        }
        if q_type == "short_answer":
            new_question["ans"] = data.get("ans", "")
        else:
            new_question["answer"] = data.get("answer", 0)
            new_question["options"] = data["options"]
        result = await db.questions.insert_one(new_question)
        return {
            "status": "success",
            "q_id": q_id,
            "_id": str(result.inserted_id),
            "message": "Đã thêm câu hỏi mới thành công!",
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/api/admin/question/{question_id}")
async def admin_update_question(
    question_id: str,
    data: dict = Body(...),
    authorization: str | None = Header(None),
):
    """Cập nhật câu hỏi — yêu cầu admin_token"""
    require_admin_token(extract_token(authorization, data.get("admin_token", "")))

    try:
        update_data = {k: v for k, v in data.items() if k != "admin_token"}
        if not update_data:
            raise HTTPException(status_code=400, detail="Không có dữ liệu để cập nhật!")

        result = None
        try:
            result = await db.questions.update_one(
                {"_id": ObjectId(question_id)}, {"$set": update_data}
            )
        except bson.errors.InvalidId:
            result = await db.questions.update_one(
                {"q_id": question_id}, {"$set": update_data}
            )

        if result.matched_count == 0:
            raise HTTPException(status_code=404, detail="Không tìm thấy câu hỏi!")

        return {"status": "success", "message": "Đã cập nhật câu hỏi thành công!"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/admin/question/{question_id}")
async def admin_delete_question(
    question_id: str,
    data: dict = Body(...),
    authorization: str | None = Header(None),
):
    """Xóa câu hỏi — yêu cầu admin_token"""
    require_admin_token(extract_token(authorization, data.get("admin_token", "")))

    try:
        result = None
        try:
            result = await db.questions.delete_one({"_id": ObjectId(question_id)})
        except bson.errors.InvalidId:
            result = await db.questions.delete_one({"q_id": question_id})

        if result.deleted_count == 0:
            raise HTTPException(status_code=404, detail="Không tìm thấy câu hỏi để xóa!")

        return {"status": "success", "message": "Đã xóa câu hỏi thành công!"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/admin/subjects")
async def admin_create_subject(
    data: dict = Body(...),
    authorization: str | None = Header(None),
):
    """Tạo môn học mới — yêu cầu admin_token"""
    require_admin_token(extract_token(authorization, data.get("admin_token", "")))

    subject_name = data.get("name", "").strip()
    if not subject_name:
        raise HTTPException(status_code=400, detail="Thiếu tên môn học!")

    try:
        existing = await db.questions.find_one({"subject": subject_name})
        if existing:
            return {"status": "exists", "message": f"Môn '{subject_name}' đã tồn tại!"}

        placeholder = {
            "q_id": f"placeholder_{subject_name}_{int(time.time())}",
            "q": f"[Placeholder] Câu hỏi mẫu cho môn {subject_name}",
            "options": ["A", "B", "C", "D"],
            "answer": 0,
            "subject": subject_name,
        }
        await db.questions.insert_one(placeholder)
        return {
            "status": "success",
            "message": f"Đã tạo môn học '{subject_name}' thành công!",
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# --- PHẦN 6: THANH TOÁN VIETQR & GÓI PRO (BILLING) ---


def _build_vietqr_url(amount: int, order_code: str) -> str:
    from urllib.parse import quote
    acc_name = quote(VIETQR_ACCOUNT_NAME)
    info = quote(order_code)
    return (
        f"https://img.vietqr.io/image/{VIETQR_BANK_ID}-{VIETQR_ACCOUNT_NO}-compact2.png"
        f"?amount={amount}&addInfo={info}&accountName={acc_name}"
    )


@app.get("/api/billing/plans")
async def get_billing_plans():
    """Trả về danh sách các gói PRO và thông tin ngân hàng nhận chuyển khoản"""
    return {
        "plans": list(PRO_PLANS.values()),
        "free_limits": {
            "ai_explain_per_day": FREE_DAILY_AI_EXPLAIN_LIMIT,
            "ai_dashboard_per_day": FREE_DAILY_AI_DASH_LIMIT,
        },
        "bank": {
            "bank_id": VIETQR_BANK_ID,
            "account_no": VIETQR_ACCOUNT_NO,
            "account_name": VIETQR_ACCOUNT_NAME,
        },
    }


@app.post("/api/billing/create-order")
async def create_billing_order(
    data: dict = Body(...),
    authorization: str | None = Header(None),
):
    """Tạo đơn hàng nâng cấp PRO và sinh mã VietQR động"""
    msv = require_token(extract_token(authorization, data.get("token", "")))
    check_rate_limit(f"order:{msv}", max_requests=10, window_seconds=60)

    plan_id = (data.get("plan_id") or "exam_pass").strip()
    plan = PRO_PLANS.get(plan_id)
    if not plan:
        raise HTTPException(status_code=400, detail="Gói dịch vụ không hợp lệ!")

    order_code = f"UETPRO{secrets.token_hex(3).upper()}"
    now_ts = time.time()
    order_doc = {
        "order_code": order_code,
        "mssv": msv,
        "plan_id": plan["id"],
        "plan_name": plan["name"],
        "amount": plan["amount"],
        "days": plan["days"],
        "status": "pending",
        "created_at": now_ts,
        "paid_at": None,
    }
    await db.orders.insert_one(order_doc)

    return {
        "status": "success",
        "order_code": order_code,
        "amount": plan["amount"],
        "plan_name": plan["name"],
        "days": plan["days"],
        "qr_url": _build_vietqr_url(plan["amount"], order_code),
        "bank": {
            "bank_id": VIETQR_BANK_ID,
            "account_no": VIETQR_ACCOUNT_NO,
            "account_name": VIETQR_ACCOUNT_NAME,
        },
    }


@app.get("/api/billing/status/{order_code}")
async def get_billing_order_status(
    order_code: str,
    token: str | None = Query(None),
    authorization: str | None = Header(None),
):
    """Kiểm tra trạng thái thanh toán của đơn hàng (Frontend polling mỗi 5s)"""
    msv = require_token(extract_token(authorization, token))
    order = await db.orders.find_one({"order_code": order_code.strip().upper(), "mssv": msv})
    if not order:
        raise HTTPException(status_code=404, detail="Không tìm thấy đơn hàng!")

    user = await db.users.find_one({"msv": msv})
    return {
        "order_code": order["order_code"],
        "status": order["status"],
        "amount": order["amount"],
        "plan_name": order["plan_name"],
        **get_user_plan_info(user),
    }


@app.post("/api/billing/webhook")
async def billing_webhook(
    data: dict = Body(...),
    authorization: str | None = Header(None),
    x_webhook_secret: str | None = Header(None),
):
    """Webhook nhận giao dịch tự động từ SePay / Casso → tự động kích hoạt gói PRO"""
    if not PAYMENT_WEBHOOK_SECRET:
        raise HTTPException(status_code=503, detail="Chưa cấu hình PAYMENT_WEBHOOK_SECRET trên server!")

    provided = (x_webhook_secret or "").strip()
    if not provided and authorization:
        # SePay gửi: Authorization: Apikey <secret> hoặc Bearer <secret>
        parts = authorization.strip().split(" ", 1)
        provided = parts[1].strip() if len(parts) == 2 else parts[0].strip()

    if not provided or not hmac.compare_digest(provided, PAYMENT_WEBHOOK_SECRET):
        raise HTTPException(status_code=403, detail="Webhook secret không hợp lệ!")

    # Chỉ xử lý giao dịch tiền VÀO (bỏ qua nếu SePay gửi transferType == "out")
    transfer_type = str(data.get("transferType") or "in").lower()
    if transfer_type != "in":
        return {"success": True, "status": "ignored", "reason": "Outgoing transfer"}

    # Hỗ trợ cả định dạng SePay (content, transferAmount) và Casso (description, amount)
    content = str(data.get("content") or data.get("description") or "").upper()
    amount = int(float(data.get("transferAmount") or data.get("amount") or 0))

    match = re.search(r"UETPRO[A-F0-9]{6}", content)
    if not match:
        return {"success": True, "status": "ignored", "reason": "No matching order_code"}

    order_code = match.group(0)
    order = await db.orders.find_one({"order_code": order_code})
    if not order:
        return {"success": True, "status": "ignored", "reason": "Order not found"}
    if order["status"] == "paid":
        return {"success": True, "status": "already_paid", "order_code": order_code}
    if amount < int(order["amount"]):
        return {"success": True, "status": "underpaid", "expected": order["amount"], "received": amount}

    new_exp = await activate_user_pro(order["mssv"], int(order["days"]))
    await db.orders.update_one(
        {"order_code": order_code},
        {"$set": {"status": "paid", "paid_at": time.time(), "paid_amount": amount, "source": "webhook"}},
    )
    return {"success": True, "status": "activated", "order_code": order_code, "mssv": order["mssv"], "pro_expires_at": new_exp}


@app.get("/api/admin/orders")
async def admin_get_orders(
    admin_token: str | None = Query(None),
    authorization: str | None = Header(None),
):
    """Admin xem danh sách đơn hàng VietQR và tổng doanh thu"""
    require_admin_token(extract_token(authorization, admin_token))

    cursor = db.orders.find({}).sort("created_at", -1).limit(100)
    orders = []
    total_revenue = 0
    paid_count = 0
    pending_count = 0
    async for o in cursor:
        status = o.get("status", "pending")
        amt = int(o.get("amount", 0))
        if status == "paid":
            total_revenue += amt
            paid_count += 1
        else:
            pending_count += 1
        orders.append({
            "order_code": o.get("order_code", ""),
            "mssv": o.get("mssv", ""),
            "plan_name": o.get("plan_name", ""),
            "amount": amt,
            "days": o.get("days", 30),
            "status": status,
            "created_at": o.get("created_at", 0),
            "paid_at": o.get("paid_at"),
        })

    return {
        "orders": orders,
        "summary": {
            "total_revenue": total_revenue,
            "paid_count": paid_count,
            "pending_count": pending_count,
        },
    }


@app.post("/api/admin/orders/{order_code}/approve")
async def admin_approve_order(
    order_code: str,
    data: dict = Body(default={}),
    authorization: str | None = Header(None),
):
    """Admin duyệt đơn thủ công 1 chạm → kích hoạt PRO ngay cho sinh viên"""
    require_admin_token(extract_token(authorization, data.get("admin_token", "")))

    order = await db.orders.find_one({"order_code": order_code.strip().upper()})
    if not order:
        raise HTTPException(status_code=404, detail="Không tìm thấy đơn hàng!")
    if order["status"] == "paid":
        return {"status": "already_paid", "message": "Đơn hàng này đã được duyệt trước đó!"}

    new_exp = await activate_user_pro(order["mssv"], int(order["days"]))
    await db.orders.update_one(
        {"order_code": order["order_code"]},
        {"$set": {"status": "paid", "paid_at": time.time(), "source": "admin_manual"}},
    )
    return {
        "status": "success",
        "message": f"Đã kích hoạt PRO ({order['days']} ngày) cho sinh viên {order['mssv']}!",
        "pro_expires_at": new_exp,
    }


# --- PHẦN 7: AI IMPORT ĐỀ THI THÔNG MINH & BULK INSERT ---


@app.post("/api/admin/import-ai")
async def admin_import_ai(
    data: dict = Body(...),
    authorization: str | None = Header(None),
):
    """Dán văn bản đề thi thô (PDF/Word/Txt) → Gemini AI tự động tách thành JSON câu hỏi chuẩn"""
    require_admin_token(extract_token(authorization, data.get("admin_token", "")))

    raw_text = (data.get("raw_text") or "").strip()
    subject = (data.get("subject") or "general").strip()
    if len(raw_text) < 20:
        raise HTTPException(status_code=400, detail="Vui lòng dán nội dung đề thi (ít nhất 20 ký tự)!")
    if len(raw_text) > 30000:
        raw_text = raw_text[:30000]

    prompt = (
        "Bạn là công cụ trích xuất câu hỏi trắc nghiệm chính xác tuyệt đối.\n"
        "Hãy phân tích đoạn văn bản đề thi sau và trả về DUY NHẤT một mảng JSON hợp lệ (KHÔNG kèm markdown ```json, KHÔNG giải thích thêm).\n\n"
        "Định dạng mỗi phần tử trong mảng JSON:\n"
        '- Nếu là câu trắc nghiệm: {"q": "Nội dung câu hỏi", "options": ["Đáp án A", "Đáp án B", "Đáp án C", "Đáp án D"], "answer": 0, "type": "multiple_choice"}\n'
        '  (trong đó "answer" là chỉ số 0, 1, 2, 3 tương ứng A, B, C, D. Nếu văn bản không ghi rõ đáp án đúng, hãy dùng kiến thức của bạn để chọn đáp án đúng nhất).\n'
        '- Nếu là câu điền ngắn: {"q": "Nội dung câu hỏi", "options": [], "ans": "Đáp án đúng", "type": "short_answer"}\n\n'
        f"Văn bản đề thi:\n{raw_text}"
    )

    try:
        raw_output = await generate_ai_text(prompt)
        cleaned = raw_output.strip()
        # Gỡ bỏ markdown code fence nếu Gemini vẫn bọc ```json ... ```
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)

        parsed = json.loads(cleaned)
        if not isinstance(parsed, list):
            raise ValueError("AI không trả về danh sách câu hỏi!")

        normalized = []
        for item in parsed:
            if not isinstance(item, dict) or not item.get("q"):
                continue
            q_type = item.get("type", "multiple_choice")
            if q_type == "short_answer":
                normalized.append({
                    "q": str(item["q"]).strip(),
                    "options": [],
                    "ans": str(item.get("ans", "")).strip(),
                    "subject": subject,
                    "type": "short_answer",
                })
            else:
                opts = [str(o).strip() for o in (item.get("options") or []) if str(o).strip()]
                if len(opts) < 2:
                    continue
                ans_idx = int(item.get("answer", 0))
                if ans_idx < 0 or ans_idx >= len(opts):
                    ans_idx = 0
                normalized.append({
                    "q": str(item["q"]).strip(),
                    "options": opts,
                    "answer": ans_idx,
                    "subject": subject,
                    "type": "multiple_choice",
                })

        return {"status": "success", "count": len(normalized), "questions": normalized}
    except json.JSONDecodeError:
        raise HTTPException(status_code=502, detail="AI trả về định dạng không hợp lệ, vui lòng thử lại với đoạn văn bản rõ ràng hơn!")
    except Exception as e:
        print(f"Lỗi AI Import: {e}")
        raise HTTPException(status_code=500, detail=f"Lỗi AI Import: {str(e)}")


@app.post("/api/admin/questions/bulk")
async def admin_bulk_create_questions(
    data: dict = Body(...),
    authorization: str | None = Header(None),
):
    """Lưu hàng loạt câu hỏi (sau khi xem trước từ AI Import) trong 1 lệnh insert_many"""
    require_admin_token(extract_token(authorization, data.get("admin_token", "")))

    questions = data.get("questions", [])
    default_subject = (data.get("subject") or "general").strip()
    if not isinstance(questions, list) or not questions:
        raise HTTPException(status_code=400, detail="Danh sách câu hỏi trống!")

    ts = int(time.time())
    docs = []
    for idx, q in enumerate(questions):
        if not isinstance(q, dict) or not q.get("q"):
            continue
        q_type = q.get("type", "multiple_choice")
        doc = {
            "q_id": f"ai_{ts}_{idx}",
            "q": str(q["q"]).strip(),
            "options": q.get("options", []),
            "subject": (q.get("subject") or default_subject).strip(),
            "type": q_type,
        }
        if q_type == "short_answer":
            doc["ans"] = str(q.get("ans", "")).strip()
        else:
            doc["answer"] = int(q.get("answer", 0))
        docs.append(doc)

    if not docs:
        raise HTTPException(status_code=400, detail="Không có câu hỏi hợp lệ để lưu!")

    result = await db.questions.insert_many(docs)
    return {
        "status": "success",
        "inserted_count": len(result.inserted_ids),
        "message": f"Đã lưu thành công {len(result.inserted_ids)} câu hỏi vào ngân hàng đề!",
    }


# --- PHẦN 8: TẠO PHÒNG THI TỪ PDF / TÀI LIỆU + LINK CHIA SẺ (3 LỚP CHỐNG SPAM API) ---


def _extract_text_from_pdf_bytes(pdf_bytes: bytes) -> str:
    """Trích xuất văn bản từ file PDF (chạy trong thread pool để không chặn event loop)."""
    reader = PdfReader(BytesIO(pdf_bytes))
    chunks = []
    total_len = 0
    for page in reader.pages:
        txt = (page.extract_text() or "").strip()
        if txt:
            chunks.append(txt)
            total_len += len(txt)
            if total_len >= MAX_AI_INPUT_CHARS + 1000:
                break
    return "\n\n".join(chunks)


@app.post("/api/decks/generate")
async def generate_deck_from_document(
    request: Request,
    data: dict = Body(...),
    authorization: str | None = Header(None),
):
    """
    Upload PDF (base64) hoặc dán văn bản → AI tạo bộ đề trắc nghiệm + link chia sẻ cho cả lớp.
    3 lớp bảo vệ chi phí API:
    1) Giới hạn theo tài khoản (Free: 1 bộ/tháng + IP limit 2/ngày; PRO: 15 bộ/tháng).
    2) Cắt trần 5MB PDF, 15.000 ký tự đầu vào, 4096 max_output_tokens.
    3) Cache SHA-256 chống tạo trùng file (10 người up cùng 1 PDF chỉ tốn 1 lần gọi AI).
    """
    msv = require_token(extract_token(authorization, data.get("token", "")))
    user = await db.users.find_one({"msv": msv})
    plan_info = get_user_plan_info(user)
    is_pro = plan_info["is_pro"]

    # Lớp khóa 1: Kiểm tra hạn mức tháng (Free vs PRO) + IP rate limit cho Free
    if plan_info["decks_remaining_month"] <= 0:
        raise HTTPException(
            status_code=402,
            detail=(
                f"Bạn đã dùng hết {plan_info['deck_monthly_limit']} lượt tạo bộ đề từ PDF trong tháng này! "
                "Nâng cấp gói PRO (39k) để tạo tới 15 bộ đề/tháng (tối đa 40 câu/bộ) và chia sẻ cho cả lớp."
            ),
        )

    if not is_pro:
        check_rate_limit(f"deck_free_ip:{get_client_ip(request)}", max_requests=2, window_seconds=86400)
    else:
        check_rate_limit(f"deck_pro:{msv}", max_requests=5, window_seconds=300)

    title = (data.get("title") or "").strip()
    is_public = bool(data.get("is_public", True))
    max_q = 40 if is_pro else 15
    req_num_q = int(data.get("num_questions", 15) or 15)
    num_questions = max(5, min(req_num_q, max_q))

    # Lớp khóa 2: Trích xuất text & cắt trần dung lượng
    extracted_text = (data.get("raw_text") or "").strip()
    file_b64 = (data.get("file_b64") or "").strip()
    filename = (data.get("filename") or "").strip()

    if file_b64:
        # Gỡ tiền tố data:...;base64, nếu frontend gửi DataURL
        if "," in file_b64:
            file_b64 = file_b64.split(",", 1)[1]
        try:
            file_bytes = base64.b64decode(file_b64)
        except Exception:
            raise HTTPException(status_code=400, detail="File tải lên không hợp lệ!")

        if len(file_bytes) > MAX_PDF_BYTES:
            raise HTTPException(status_code=413, detail="File quá lớn! Vui lòng chọn file dưới 5 MB.")

        lower_name = filename.lower()
        if lower_name.endswith(".pdf") or file_bytes[:4] == b"%PDF":
            try:
                extracted_text = await asyncio.to_thread(_extract_text_from_pdf_bytes, file_bytes)
            except Exception as e:
                raise HTTPException(status_code=400, detail=f"Không đọc được nội dung PDF (có thể là PDF dạng ảnh scan): {e}")
        else:
            extracted_text = file_bytes.decode("utf-8", errors="ignore").strip()

    if len(extracted_text) < 80:
        raise HTTPException(
            status_code=400,
            detail="Nội dung tài liệu quá ngắn (cần ít nhất 80 ký tự chữ). Nếu là PDF scan ảnh, hãy copy chữ dán trực tiếp!",
        )

    was_truncated = len(extracted_text) > MAX_AI_INPUT_CHARS
    extracted_text = extracted_text[:MAX_AI_INPUT_CHARS]

    if not title:
        title = re.sub(r"\.(pdf|txt|md)$", "", filename, flags=re.IGNORECASE).strip() or f"Bộ đề AI ({time.strftime('%d/%m')})"
    title = title[:120]

    # Lớp khóa 3: Hash SHA-256 kiểm tra file trùng (tiết kiệm 100% tiền API nếu nhiều bạn up cùng 1 đề cương)
    content_hash = hashlib.sha256(f"{num_questions}:{extracted_text}".encode("utf-8")).hexdigest()
    cached_deck = await db.decks.find_one({"content_hash": content_hash})

    normalized_questions = []
    cached_from_hash = False

    if cached_deck and cached_deck.get("questions"):
        normalized_questions = cached_deck["questions"]
        cached_from_hash = True
    else:
        prompt = (
            f"Bạn là chuyên gia ra đề thi trắc nghiệm đại học. Từ tài liệu học tập bên dưới, "
            f"hãy tạo ĐÚNG {num_questions} câu hỏi trắc nghiệm chất lượng cao (ưu tiên bám sát kiến thức trọng tâm trong tài liệu, "
            f"nếu tài liệu vốn đã là danh sách câu hỏi trắc nghiệm thì hãy trích xuất chính xác các câu hỏi đó).\n\n"
            "Trả về DUY NHẤT một mảng JSON hợp lệ (KHÔNG kèm markdown ```json, KHÔNG giải thích ngoài mảng).\n"
            "Định dạng mỗi câu:\n"
            '{"q": "Nội dung câu hỏi bằng tiếng Việt (hoặc theo ngôn ngữ tài liệu)", '
            '"options": ["Lựa chọn A", "Lựa chọn B", "Lựa chọn C", "Lựa chọn D"], '
            '"answer": 0}\n'
            '(trong đó "answer" là chỉ số 0, 1, 2 hoặc 3 tương ứng đáp án đúng nhất).\n\n'
            f"TÀI LIỆU:\n{extracted_text}"
        )

        try:
            raw_output = await generate_ai_text(prompt, max_output_tokens=4096)
            cleaned = raw_output.strip()
            cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
            cleaned = re.sub(r"\s*```$", "", cleaned)
            parsed = json.loads(cleaned)
            if not isinstance(parsed, list):
                raise ValueError("AI không trả về mảng câu hỏi!")

            ts = int(time.time())
            for idx, item in enumerate(parsed):
                if not isinstance(item, dict) or not item.get("q"):
                    continue
                opts = [str(o).strip() for o in (item.get("options") or []) if str(o).strip()]
                if len(opts) < 2:
                    continue
                ans_idx = int(item.get("answer", 0))
                if ans_idx < 0 or ans_idx >= len(opts):
                    ans_idx = 0
                normalized_questions.append({
                    "q_id": f"dkq_{ts}_{idx}",
                    "q": str(item["q"]).strip(),
                    "options": opts[:6],
                    "answer": ans_idx,
                    "type": "multiple_choice",
                })
        except json.JSONDecodeError:
            raise HTTPException(status_code=502, detail="AI trả về dữ liệu chưa chuẩn, vui lòng thử lại!")
        except Exception as e:
            print(f"Lỗi tạo deck từ PDF: {e}")
            raise HTTPException(status_code=500, detail="Hệ thống AI đang bận hoặc hết lượt, vui lòng thử lại sau ít phút!")

    if not normalized_questions:
        raise HTTPException(status_code=400, detail="Không thể tạo câu hỏi từ tài liệu này. Vui lòng thử tài liệu khác!")

    deck_id = f"dk_{secrets.token_hex(4)}"
    owner_name = (user or {}).get("name") or msv
    deck_doc = {
        "deck_id": deck_id,
        "title": title,
        "owner_msv": msv,
        "owner_name": owner_name,
        "is_public": is_public,
        "content_hash": content_hash,
        "question_count": len(normalized_questions),
        "questions": normalized_questions,
        "plays": 0,
        "created_at": time.time(),
    }
    await db.decks.insert_one(deck_doc)

    # Cộng lượt sử dụng tháng của user (chỉ tính nếu không phải cache trùng, hoặc tính chung để công bằng)
    month_key = time.strftime("%Y-%m", time.gmtime())
    await db.users.update_one({"msv": msv}, {"$inc": {f"deck_usage.{month_key}": 1}})

    updated_user = await db.users.find_one({"msv": msv})
    return {
        "status": "success",
        "deck_id": deck_id,
        "title": title,
        "question_count": len(normalized_questions),
        "cached_from_hash": cached_from_hash,
        "was_truncated": was_truncated,
        "share_path": f"/?deck={deck_id}",
        **get_user_plan_info(updated_user),
    }


@app.get("/api/decks/my")
async def get_my_decks(
    token: str | None = Query(None),
    authorization: str | None = Header(None),
):
    """Lấy danh sách bộ đề PDF do user hiện tại tạo"""
    msv = require_token(extract_token(authorization, token))
    cursor = db.decks.find(
        {"owner_msv": msv},
        {"questions": 0, "_id": 0},
    ).sort("created_at", -1).limit(50)
    decks = [doc async for doc in cursor]
    return {"decks": decks}


@app.get("/api/decks/public")
async def get_public_decks():
    """Lấy danh sách bộ đề cộng đồng mới nhất (ai cũng làm miễn phí được)"""
    cursor = db.decks.find(
        {"is_public": True},
        {"questions": 0, "_id": 0},
    ).sort("created_at", -1).limit(30)
    decks = [doc async for doc in cursor]
    return {"decks": decks}


@app.get("/api/decks/{deck_id}")
async def get_shared_deck(deck_id: str):
    """Mở bộ đề từ link chia sẻ (?deck=dk_xxxx) — ẩn đáp án để thi thử công bằng"""
    deck = await db.decks.find_one({"deck_id": deck_id.strip()})
    if not deck:
        raise HTTPException(status_code=404, detail="Không tìm thấy bộ đề này (có thể đã bị xóa)!")

    await db.decks.update_one({"deck_id": deck["deck_id"]}, {"$inc": {"plays": 1}})
    safe_questions = [
        {
            "q_id": q.get("q_id", f"q_{i}"),
            "q": q.get("q", ""),
            "options": q.get("options", []),
            "type": q.get("type", "multiple_choice"),
        }
        for i, q in enumerate(deck.get("questions", []))
    ]
    return {
        "deck_id": deck["deck_id"],
        "title": deck.get("title", "Bộ đề chia sẻ"),
        "owner_name": deck.get("owner_name", "Sinh viên"),
        "plays": int(deck.get("plays", 0)) + 1,
        "question_count": len(safe_questions),
        "questions": safe_questions,
    }


@app.post("/api/decks/{deck_id}/answers")
async def get_shared_deck_answers(deck_id: str):
    """Lấy đáp án cho chế độ Practice / Flashcard trên bộ đề chia sẻ"""
    deck = await db.decks.find_one({"deck_id": deck_id.strip()})
    if not deck:
        raise HTTPException(status_code=404, detail="Không tìm thấy bộ đề!")
    answers = {}
    for i, q in enumerate(deck.get("questions", [])):
        qid = q.get("q_id", f"q_{i}")
        answers[qid] = q.get("answer", 0)
    return answers


@app.post("/api/decks/{deck_id}/grade")
async def grade_shared_deck(
    deck_id: str,
    data: dict = Body(...),
    authorization: str | None = Header(None),
):
    """Chấm điểm server-side cho bộ đề chia sẻ (cả khách vãng lai lẫn đã đăng nhập đều làm được)"""
    deck = await db.decks.find_one({"deck_id": deck_id.strip()})
    if not deck:
        raise HTTPException(status_code=404, detail="Không tìm thấy bộ đề!")

    answers = data.get("answers", [])
    if not answers:
        raise HTTPException(status_code=400, detail="Không có câu trả lời!")

    q_map = {q.get("q_id", f"q_{i}"): q for i, q in enumerate(deck.get("questions", []))}
    correct = 0
    total = len(answers)
    results = []

    for ans in answers:
        q_id = ans.get("q_id", "")
        user_choice = ans.get("choice")
        q = q_map.get(q_id)
        if not q:
            results.append({
                "q_id": q_id,
                "user_choice": user_choice,
                "correct_choice": None,
                "is_correct": False,
                "type": "unknown",
            })
            continue
        correct_choice = q.get("answer", 0)
        is_correct = (
            user_choice is not None
            and user_choice != -1
            and str(user_choice).strip() == str(correct_choice).strip()
        )
        if is_correct:
            correct += 1
        results.append({
            "q_id": q_id,
            "user_choice": user_choice,
            "correct_choice": correct_choice,
            "is_correct": is_correct,
            "type": "multiple_choice",
            "q": q.get("q", ""),
            "options": q.get("options", []),
        })

    # Lưu kết quả nếu user đã đăng nhập
    token_str = extract_token(authorization, data.get("token", ""))
    msv = verify_token(token_str) if token_str else None
    if msv:
        await db.results.insert_one({
            "mssv": msv,
            "subject": f"deck:{deck['deck_id']}",
            "deck_title": deck.get("title", ""),
            "score": f"{correct}/{total}",
            "correct": correct,
            "total": total,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "status": "COMPLETED",
        })

    return {"status": "success", "correct": correct, "total": total, "results": results}


@app.delete("/api/decks/{deck_id}")
async def delete_my_deck(
    deck_id: str,
    authorization: str | None = Header(None),
    token: str | None = Query(None),
):
    """Xóa bộ đề của chính mình"""
    msv = require_token(extract_token(authorization, token))
    res = await db.decks.delete_one({"deck_id": deck_id.strip(), "owner_msv": msv})
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Không tìm thấy bộ đề hoặc bạn không có quyền xóa!")
    return {"status": "success", "message": "Đã xóa bộ đề thành công!"}


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)
