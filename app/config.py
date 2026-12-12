import os

try:  # optional: lets you keep settings in a .env file when running locally
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

API_ID = int(os.environ.get("API_ID") or 0)
API_HASH = os.environ.get("API_HASH", "")
SESSION_STRING = os.environ.get("SESSION_STRING", "")
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
CHANNEL_ID = int(os.environ.get("CHANNEL_ID") or 0)
ADMIN_IDS = {
    int(x) for x in os.environ.get("ADMIN_IDS", "").split(",") if x.strip().isdigit()
}
SECRET_KEY = os.environ.get("SECRET_KEY", "")
DATABASE_URL = os.environ.get("DATABASE_URL") or "sqlite:///./local.db"

# Password for the admin panel inside the app. Use something long.
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")

# How long an app login token stays valid. The key's own expiry is checked too.
TOKEN_DAYS = 3650  # the key row in the database decides validity, the token must not expire sooner
ADMIN_TOKEN_DAYS = 3650  # the app renews it quietly anyway, so the owner is never logged out

# Phones (Device IDs from Settings) that may open the admin panel. "*" = any phone.
# Override on Render with ADMIN_DEVICE_IDS=ID1,ID2
ADMIN_DEVICE_IDS = {
    x.strip().upper() for x in os.environ.get("ADMIN_DEVICE_IDS", "GEXN-QQFF-U2VE").split(",") if x.strip()
}

# ---- Paid keys sold through a Telegram shop bot (all optional) ----
# A SEPARATE bot made in @BotFather. It runs on the server through a webhook, so it
# works while your phone is off. Do not reuse the lecture bot token.
SHOP_BOT_TOKEN = os.environ.get("SHOP_BOT_TOKEN", "")
RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID", "")
RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET", "")
RAZORPAY_WEBHOOK_SECRET = os.environ.get("RAZORPAY_WEBHOOK_SECRET", "")
# Your server address, e.g. https://itachi-backend.onrender.com (no slash at the end)
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
# Plans as name:days:price_in_rupees, separated by commas. 36500 days = lifetime.
PLANS = os.environ.get("PLANS", "Lifetime:36500:100")
SUPPORT_USERNAME = os.environ.get("SUPPORT_USERNAME", "Use_r_tg")

# ---- Website + Cloudflare Worker Encrypted Stream Proxy ----
STREAM_SECRET = os.environ.get("STREAM_SECRET", "")
CF_STREAM_WORKER_URL = os.environ.get(
    "CF_STREAM_WORKER_URL",
    "https://itachi-stream.pankajkumarsharma78084.workers.dev",
).rstrip("/")
CORS_ORIGINS = [x.strip() for x in os.environ.get("CORS_ORIGINS", "*").split(",") if x.strip()]
