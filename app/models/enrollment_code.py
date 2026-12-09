import secrets
from datetime import datetime, timezone
from sqlalchemy import Column, Integer, String, Boolean, DateTime
from app.database import Base

# Alphabet without look-alike characters (0/O, 1/I/L) so codes are easy to type from screen
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


def generate_enrollment_code() -> str:
    raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
    return f"{raw[:4]}-{raw[4:]}"


def normalize_enrollment_code(code: str) -> str:
    """Accepts 'abcd1234', 'ABCD-1234', ' abcd 1234 ' → 'ABCD-1234'."""
    raw = "".join(ch for ch in (code or "").upper() if ch.isalnum())
    if len(raw) != 8:
        return raw
    return f"{raw[:4]}-{raw[4:]}"


class EnrollmentCode(Base):
    """Short-lived (or long-lived) code that lets a phone register itself and receive a device token.

    Used by QR quick setup in the Android app, by manual code entry and by the Windows USB installer (.exe).
    """
    __tablename__ = "enrollment_codes"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    code = Column(String(16), unique=True, index=True, nullable=False, default=generate_enrollment_code)
    label = Column(String(100), nullable=False, default="Быстрое подключение")
    source = Column(String(16), nullable=False, default="qr", server_default="qr")  # qr | exe | manual
    max_uses = Column(Integer, nullable=True)  # None = unlimited
    uses = Column(Integer, nullable=False, default=0, server_default="0")
    expires_at = Column(DateTime(timezone=True), nullable=True)  # None = never
    is_active = Column(Boolean, nullable=False, default=True, server_default="1")

    # Defaults applied to devices registered with this code
    name_prefix = Column(String(60), nullable=True)
    max_hourly_per_sim = Column(Integer, nullable=False, default=30, server_default="30")

    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    last_used_at = Column(DateTime(timezone=True), nullable=True)

    @property
    def is_expired(self) -> bool:
        if not self.expires_at:
            return False
        exp = self.expires_at if self.expires_at.tzinfo else self.expires_at.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) >= exp

    @property
    def is_exhausted(self) -> bool:
        return self.max_uses is not None and self.uses >= self.max_uses

    @property
    def is_usable(self) -> bool:
        return self.is_active and not self.is_expired and not self.is_exhausted

    def __str__(self) -> str:
        return f"{self.code} ({self.label})"
