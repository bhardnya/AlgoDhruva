"""Admin authentication, scrypt password hashing, TOTP 2FA (RFC 6238), and session tokens."""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import secrets
import time
from datetime import datetime, timedelta, timezone

import pyotp
import qrcode

from delta_autopilot.data.db import Database
from delta_autopilot.data.models import AdminUserRow

ISSUER_NAME = "AlgoDhruva"
MAX_FAILED_ATTEMPTS = 5
LOCKOUT_SECONDS = 300
SESSION_TTL_SECONDS = 8 * 3600


def hash_password(password: str, salt: bytes | None = None) -> str:
    """Hash password with scrypt and random 16-byte salt."""
    if len(password) < 8:
        raise ValueError("Admin password must be at least 8 characters long")
    salt_bytes = salt or secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt_bytes, n=16384, r=8, p=1, dklen=32)
    return f"scrypt${base64.b64encode(salt_bytes).decode()}${base64.b64encode(dk).decode()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify password against stored scrypt hash in constant time."""
    try:
        alg, salt_b64, dk_b64 = stored_hash.split("$", 2)
        if alg != "scrypt":
            return False
        salt_bytes = base64.b64decode(salt_b64)
        expected = base64.b64decode(dk_b64)
        actual = hashlib.scrypt(password.encode("utf-8"), salt=salt_bytes, n=16384, r=8, p=1, dklen=32)
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def generate_totp_qr_base64(username: str, secret: str) -> tuple[str, str]:
    """Return (otpauth_uri, base64_png_data_uri) for authenticator apps."""
    totp = pyotp.TOTP(secret)
    uri = totp.provisioning_uri(name=username, issuer_name=ISSUER_NAME)
    img = qrcode.make(uri)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return uri, f"data:image/png;base64,{b64}"


def verify_totp_code(secret: str, code: str) -> bool:
    """Verify 6-digit TOTP code allowing ±1 30s clock window."""
    cleaned = code.strip().replace(" ", "")
    if not cleaned.isdigit() or len(cleaned) != 6:
        return False
    return bool(pyotp.TOTP(secret).verify(cleaned, valid_window=1))


class AdminAuthManager:
    """Manages single/primary Admin enrollment, 2FA login, lockouts, and signed session tokens."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self._revoked_jti: set[str] = set()

    def bootstrap_status(self) -> dict[str, bool | str | None]:
        admin = self.db.get_admin_user()
        if admin is None:
            return {"enrolled": False, "totp_enabled": False, "username": None}
        return {
            "enrolled": True,
            "totp_enabled": bool(admin.totp_enabled),
            "username": admin.username,
        }

    def setup_admin(self, username: str, password: str) -> dict[str, str]:
        """Enroll initial Admin user and return TOTP secret + QR code for 2FA activation."""
        existing = self.db.get_admin_user()
        if existing is not None and existing.totp_enabled:
            raise ValueError("Admin account with 2FA is already enrolled")

        clean_user = username.strip()
        if len(clean_user) < 3:
            raise ValueError("Username must be at least 3 characters")

        pw_hash = hash_password(password)
        secret = pyotp.random_base32()
        signing_key = secrets.token_hex(32)
        row = AdminUserRow(
            username=clean_user,
            password_hash=pw_hash,
            totp_secret=secret,
            totp_enabled=False,
            session_signing_key=signing_key,
        )
        self.db.save_admin_user(row)
        self.db.log_audit("admin_setup_started", f"Admin enrollment initiated for '{clean_user}'")
        uri, qr_data_uri = generate_totp_qr_base64(clean_user, secret)
        return {
            "username": clean_user,
            "totp_secret": secret,
            "otpauth_uri": uri,
            "qr_data_uri": qr_data_uri,
        }

    def activate_2fa(self, username: str, totp_code: str) -> str:
        """Verify first TOTP code to lock in 2FA and return an initial session token."""
        admin = self.db.get_admin_user(username.strip())
        if admin is None:
            raise ValueError("Admin user not found")
        if not verify_totp_code(admin.totp_secret, totp_code):
            self.db.log_audit("admin_2fa_setup_failed", f"Invalid initial 2FA code for '{admin.username}'")
            raise ValueError("Invalid 6-digit authenticator code")
        admin.totp_enabled = True
        admin.failed_attempts = 0
        admin.locked_until = None
        self.db.save_admin_user(admin)
        self.db.log_audit("admin_2fa_enabled", f"2FA enabled for admin '{admin.username}'")
        return self._issue_token(admin)

    def login(self, username: str, password: str, totp_code: str) -> str:
        """Authenticate admin with password + TOTP 2FA code."""
        admin = self.db.get_admin_user(username.strip())
        if admin is None:
            raise PermissionError("Invalid credentials")

        now = datetime.now(timezone.utc)
        if admin.locked_until is not None:
            locked_dt = admin.locked_until if admin.locked_until.tzinfo else admin.locked_until.replace(tzinfo=timezone.utc)
            if locked_dt > now:
                remaining_s = int((locked_dt - now).total_seconds())
                raise PermissionError(f"Account temporarily locked due to failed attempts ({remaining_s}s left)")

        if not admin.totp_enabled:
            raise PermissionError("2FA setup is not completed yet")

        pw_ok = verify_password(password, admin.password_hash)
        totp_ok = verify_totp_code(admin.totp_secret, totp_code)

        if not (pw_ok and totp_ok):
            admin.failed_attempts += 1
            if admin.failed_attempts >= MAX_FAILED_ATTEMPTS:
                admin.locked_until = now + timedelta(seconds=LOCKOUT_SECONDS)
                self.db.log_audit("admin_lockout", f"Admin '{admin.username}' locked for {LOCKOUT_SECONDS}s after {MAX_FAILED_ATTEMPTS} failed logins")
            else:
                self.db.log_audit("admin_login_failed", f"Failed 2FA login attempt for '{admin.username}'")
            self.db.save_admin_user(admin)
            raise PermissionError("Invalid username, password, or 2FA code")

        admin.failed_attempts = 0
        admin.locked_until = None
        self.db.save_admin_user(admin)
        self.db.log_audit("admin_login_success", f"Admin '{admin.username}' logged in with 2FA")
        return self._issue_token(admin)

    def _issue_token(self, admin: AdminUserRow) -> str:
        payload = {
            "sub": admin.username,
            "jti": secrets.token_hex(12),
            "two_fa": True,
            "exp": int(time.time()) + SESSION_TTL_SECONDS,
        }
        body_b64 = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
        sig = hmac.new(admin.session_signing_key.encode("utf-8"), body_b64.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{body_b64}.{sig}"

    def verify_session_token(self, token: str) -> dict[str, object]:
        """Validate HMAC signature, expiry, 2FA flag, and revocation status."""
        if not token or "." not in token:
            raise PermissionError("Missing or malformed session token")
        body_b64, sig = token.split(".", 1)
        pad = "=" * (-len(body_b64) % 4)
        try:
            payload = json.loads(base64.urlsafe_b64decode(body_b64 + pad).decode("utf-8"))
        except Exception as exc:
            raise PermissionError("Invalid token encoding") from exc

        admin = self.db.get_admin_user(str(payload.get("sub", "")))
        if admin is None or not admin.totp_enabled:
            raise PermissionError("Admin session invalid")

        expected_sig = hmac.new(
            admin.session_signing_key.encode("utf-8"), body_b64.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            raise PermissionError("Invalid token signature")
        if int(payload.get("exp", 0)) < int(time.time()):
            raise PermissionError("Admin session expired")
        if payload.get("jti") in self._revoked_jti:
            raise PermissionError("Admin session revoked")
        if not payload.get("two_fa"):
            raise PermissionError("2FA verification required")
        return payload

    def revoke_token(self, token: str) -> None:
        try:
            payload = self.verify_session_token(token)
            jti = payload.get("jti")
            if isinstance(jti, str):
                self._revoked_jti.add(jti)
        except PermissionError:
            pass

    def verify_fresh_totp(self, username: str, totp_code: str) -> bool:
        admin = self.db.get_admin_user(username)
        if admin is None or not admin.totp_enabled:
            return False
        return verify_totp_code(admin.totp_secret, totp_code)

    def change_password(self, username: str, current_password: str, new_password: str, totp_code: str) -> None:
        admin = self.db.get_admin_user(username)
        if admin is None or not verify_password(current_password, admin.password_hash):
            raise PermissionError("Current password incorrect")
        if not verify_totp_code(admin.totp_secret, totp_code):
            raise PermissionError("Invalid 2FA code")
        admin.password_hash = hash_password(new_password)
        admin.session_signing_key = secrets.token_hex(32)
        self.db.save_admin_user(admin)
        self.db.log_audit("admin_password_changed", f"Password changed for admin '{username}'")
