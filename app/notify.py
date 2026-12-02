"""Sends one-time codes by email (Brevo) or WhatsApp (Meta Cloud API). Both are optional and read their settings from
environment variables; when a channel is not configured the app is told it is not available."""
import json
import os
import urllib.request


def email_ready() -> bool:
    return bool(os.getenv("BREVO_API_KEY") and os.getenv("MAIL_FROM"))


def whatsapp_ready() -> bool:
    return bool(os.getenv("WHATSAPP_TOKEN") and os.getenv("WHATSAPP_PHONE_ID") and os.getenv("WHATSAPP_TEMPLATE"))


def _post(url: str, payload: dict, headers: dict) -> None:
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json", **headers})
    with urllib.request.urlopen(req, timeout=15) as r:
        r.read()


def send_email(to: str, code: str) -> None:
    _post("https://api.brevo.com/v3/smtp/email", {
        "sender": {"name": "Itachi Universe", "email": os.environ["MAIL_FROM"]},
        "to": [{"email": to}],
        "subject": "Your Itachi Universe code",
        "htmlContent": f"<p>Your password reset code is <b style='font-size:22px;letter-spacing:3px'>{code}</b>.</p>"
                       "<p>It is valid for 10 minutes. If you did not ask for it, ignore this email.</p>",
    }, {"api-key": os.environ["BREVO_API_KEY"]})


def send_whatsapp(phone_digits: str, code: str) -> None:
    to = phone_digits if len(phone_digits) > 10 else "91" + phone_digits
    _post(f"https://graph.facebook.com/v20.0/{os.environ['WHATSAPP_PHONE_ID']}/messages", {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "template",
        "template": {
            "name": os.environ["WHATSAPP_TEMPLATE"],
            "language": {"code": os.getenv("WHATSAPP_LANG", "en")},
            "components": [
                {"type": "body", "parameters": [{"type": "text", "text": code}]},
                {"type": "button", "sub_type": "url", "index": "0", "parameters": [{"type": "text", "text": code}]},
            ],
        },
    }, {"Authorization": "Bearer " + os.environ["WHATSAPP_TOKEN"]})
