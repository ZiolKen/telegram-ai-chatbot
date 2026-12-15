"""Central configuration — loaded from environment variables."""
import os

# ── Bot ───────────────────────────────────────────────────────────────────
BOT_TOKEN: str      = os.getenv("BOT_TOKEN", "")
OWNER_ID: int       = int(os.getenv("OWNER_ID", "0"))
PORT: int           = int(os.getenv("PORT", 8080))
WEBHOOK_URL: str    = os.getenv("WEBHOOK_URL", "")
WEBHOOK_SECRET: str = os.getenv("WEBHOOK_SECRET", "")

# ── PostgreSQL ────────────────────────────────────────────────────────────
DATABASE_URL: str  = os.getenv("DATABASE_URL", "")
MAX_CONV_ROWS: int = int(os.getenv("MAX_CONV_ROWS", "10000"))

# Read-only DSN exposed to the run_python sandbox so the AI can query the DB
# directly (e.g. via asyncpg) without ever seeing/using the writable DATABASE_URL.
# Point this at a Postgres role that only has SELECT grants.
DB_READONLY_URL: str = os.getenv("DB_READONLY_URL", "")

# ── Gemini ────────────────────────────────────────────────────────────────
GEMINI_KEYS: list[str] = [
    k.strip() for k in os.getenv("GEMINI_KEYS", "").split(",") if k.strip()
]
DEFAULT_MODEL: str = os.getenv("DEFAULT_MODEL", "gemini-3.1-flash-lite")
MODELS: list[str] = [
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.5-flash",
    "gemini-3.1-flash-lite",
    "gemini-3-flash-preview",
    "gemini-2.5-flash"
]
DEFAULT_THINKING_LEVEL: str = os.getenv("DEFAULT_THINKING_LEVEL", "medium").lower()  # low | medium | high
ENABLE_GROUNDING: bool       = os.getenv("ENABLE_GROUNDING", "false").lower() == "true"
GEMINI_TIMEOUT_SECONDS: int = int(os.getenv("GEMINI_TIMEOUT_SECONDS", "90"))

# ── Search (optional) ─────────────────────────────────────────────────────
# Tavily (https://tavily.com) — search engine ưu tiên cho web_search().
# Fallback vẫn là DuckDuckGo nếu không set hoặc Tavily lỗi.
TAVILY_API_KEY: str = os.getenv("TAVILY_API_KEY", "")

# ── Features ─────────────────────────────────────────────────────────────
ENABLE_PLUGINS: bool  = os.getenv("ENABLE_PLUGINS",  "true").lower() == "true"
ENABLE_FOLLOWUP: bool = os.getenv("ENABLE_FOLLOWUP", "true").lower() == "true"
FOLLOWUP_COUNT: int   = int(os.getenv("FOLLOWUP_COUNT", "3"))

# ── Conversation ─────────────────────────────────────────────────────────
MAX_HISTORY: int           = int(os.getenv("MAX_HISTORY", "40"))
MESSAGE_MERGE_DELAY: float = float(os.getenv("MESSAGE_MERGE_DELAY", "1.5"))

# ── Group Context Mode ────────────────────────────────────────────────────
# Khi bật: bot đọc VÀ lưu TẤT CẢ tin nhắn trong group vào conv chung
# (không chỉ tin nhắn của owner), giúp AI có context đầy đủ hơn.
GROUP_CONTEXT_ENABLED: bool = os.getenv("GROUP_CONTEXT_ENABLED", "true").lower() == "true"
TZ_OFFSET_HOURS: float      = float(os.getenv("TZ_OFFSET_HOURS", "7"))   # giờ hiển thị (VN = UTC+7)
AI_CTX_MSGS: int            = int(os.getenv("AI_CTX_MSGS", "30"))
AI_CTX_CHARS: int           = int(os.getenv("AI_CTX_CHARS", "6000"))

# ── Monitor & Proxy ───────────────────────────────────────────────────────
TARGET_GROUP_ID: int = int(os.getenv("TARGET_GROUP_ID", "0"))
MONITOR_MODE: bool   = os.getenv("MONITOR_MODE", "false").lower() == "true"
PROXY_MODE: bool     = os.getenv("PROXY_MODE", "false").lower() == "true"

# ── Cryptography (Fernet) ─────────────────────────────────────────────────
ENCRYPTION_KEY: str  = os.getenv("ENCRYPTION_KEY", "")

# ── File Cache (RAM only, NO disk/DB) ─────────────────────────────────────
# Tổng dung lượng tối đa cho file cache trong RAM. Files được evict LRU
# khi vượt giới hạn. Cache xóa hoàn toàn khi Render restart.
FILE_CACHE_MAX_MB: int = int(os.getenv("FILE_CACHE_MAX_MB", "256"))

# ── Inbound file processing (đọc nội dung file user gửi lên) ──────────────
# Kích thước tối đa (MB) bot sẽ TẢI VỀ để đọc nội dung thật (ảnh/pdf/audio/
# video/docx/text...). File lớn hơn mức này vẫn được nhận diện (tên/size/
# file_id) nhưng bot sẽ không đọc được nội dung bên trong.
#
# ⚠️ LƯU Ý QUAN TRỌNG: giá trị 15360 MB (15GB) này chỉ có tác dụng nếu bot
# chạy trên Local Bot API Server (self-hosted, hỗ trợ tới 2000MB/file theo
# tài liệu Telegram, có thể patch thêm). Với Telegram Bot API CLOUD mặc
# định (api.telegram.org — đây là chế độ code hiện đang dùng, KHÔNG chạy
# Local Bot API Server), bot.get_file() bị Telegram giới hạn cứng ở 20MB —
# đặt MAX_MEDIA_MB cao hơn 20 sẽ KHÔNG tải được file lớn hơn 20MB, dù biến
# này cho phép. Nếu cần thật sự nhận file tới 15GB, phải tự host Local Bot
# API Server (xem https://github.com/tdlib/telegram-bot-api) và trỏ
# `base_url` của `python-telegram-bot` sang server đó.
MAX_MEDIA_MB: int = int(os.getenv("MAX_MEDIA_MB", "15360"))

# ── Language ─────────────────────────────────────────────────────────────
# Default UI + AI prompt language for new conversations.
# Per-conversation lang overrides this (stored in DB via conv_cfg).
DEFAULT_LANG: str = os.getenv("DEFAULT_LANG", "en")   # "en" | "vi"

# ── Data dir ─────────────────────────────────────────────────────────────
DATA_DIR: str = "data"
