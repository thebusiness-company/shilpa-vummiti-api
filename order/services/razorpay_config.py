import os
from pathlib import Path

from django.conf import settings


class RazorpayConfigurationError(ValueError):
    """Raised when Razorpay credentials are missing, malformed, or mismatched."""


def mask_razorpay_key_id(key_id: str | None) -> str:
    if not key_id or not isinstance(key_id, str):
        return "<NOT SET>"
    cleaned = key_id.strip()
    if not cleaned:
        return "<NOT SET>"
    if cleaned.startswith("rzp_test_"):
        prefix = "rzp_test_"
    elif cleaned.startswith("rzp_live_"):
        prefix = "rzp_live_"
    else:
        prefix = ""
    suffix = cleaned[-4:] if len(cleaned) >= 4 else cleaned
    return f"{prefix}****{suffix}"


def get_razorpay_mode(key_id: str | None) -> str:
    if not key_id or not isinstance(key_id, str):
        return "missing"
    cleaned = key_id.strip()
    if not cleaned:
        return "missing"
    if cleaned.startswith("rzp_test_"):
        return "test"
    if cleaned.startswith("rzp_live_"):
        return "live"
    return "invalid"


def get_razorpay_credentials() -> tuple[str, str]:
    """
    Returns validated (RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET) from Django settings.
    Fails closed when missing, malformed, or mismatched with RAZORPAY_EXPECTED_MODE.
    Never logs or exposes secret values.
    """
    raw_key_id = getattr(settings, "RAZORPAY_KEY_ID", None)
    raw_key_secret = getattr(settings, "RAZORPAY_KEY_SECRET", None)
    key_id = raw_key_id.strip() if isinstance(raw_key_id, str) else ""
    key_secret = raw_key_secret.strip() if isinstance(raw_key_secret, str) else ""

    if not key_id or not key_secret:
        raise RazorpayConfigurationError(
            "Razorpay API credentials are not configured. Set RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET in .env and restart Django."
        )

    mode = get_razorpay_mode(key_id)
    if mode not in ("test", "live"):
        raise RazorpayConfigurationError(
            "RAZORPAY_KEY_ID must start with 'rzp_test_' or 'rzp_live_'."
        )

    expected_mode_raw = getattr(settings, "RAZORPAY_EXPECTED_MODE", None)
    if isinstance(expected_mode_raw, str) and expected_mode_raw.strip():
        expected_mode = expected_mode_raw.strip().lower()
        if expected_mode in ("test", "live") and mode != expected_mode:
            raise RazorpayConfigurationError(
                f"Razorpay key mode mismatch: expected '{expected_mode}' credentials but loaded '{mode}' key ({mask_razorpay_key_id(key_id)})."
            )

    return key_id, key_secret


def create_razorpay_client(credentials: tuple[str, str] | None = None):
    """Creates a fresh Razorpay client instance using the active validated credentials."""
    import razorpay

    key_id, key_secret = credentials if credentials is not None else get_razorpay_credentials()
    return razorpay.Client(auth=(key_id, key_secret))


def get_razorpay_diagnostics() -> dict:
    """Safe, non-secret diagnostics for local verification."""
    raw_key_id = getattr(settings, "RAZORPAY_KEY_ID", None)
    raw_key_secret = getattr(settings, "RAZORPAY_KEY_SECRET", None)
    raw_webhook_secret = getattr(settings, "RAZORPAY_WEBHOOK_SECRET", None)

    key_id = raw_key_id.strip() if isinstance(raw_key_id, str) else ""
    key_secret = raw_key_secret.strip() if isinstance(raw_key_secret, str) else ""
    webhook_secret = raw_webhook_secret.strip() if isinstance(raw_webhook_secret, str) else ""
    base_dir = Path(getattr(settings, "BASE_DIR", Path.cwd()))
    env_path = base_dir / ".env"

    return {
        "masked_key_id": mask_razorpay_key_id(key_id),
        "mode": get_razorpay_mode(key_id),
        "key_id_configured": bool(key_id),
        "key_secret_configured": bool(key_secret),
        "webhook_secret_configured": bool(webhook_secret),
        "expected_mode": getattr(settings, "RAZORPAY_EXPECTED_MODE", None),
        "settings_module": os.environ.get("DJANGO_SETTINGS_MODULE"),
        "debug": bool(getattr(settings, "DEBUG", False)),
        "env_file_path": str(env_path),
        "env_file_exists": env_path.exists(),
        "frontend_url": getattr(settings, "FRONTEND_URL", None),
    }

