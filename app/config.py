from typing import List, Union
from pydantic_settings import BaseSettings
from pydantic import field_validator


class Settings(BaseSettings):
    PROJECT_NAME: str = "SMS Gateway API"
    API_V1_STR: str = "/api/v1"
    SECRET_KEY: str = "sms-gateway-secret-key-change-me-in-production-9988"
    
    # Database
    DATABASE_URL: str = "sqlite+aiosqlite:///./sms_gateway.db"
    
    # Admin Credentials
    ADMIN_USERNAME: str = "admin"
    ADMIN_PASSWORD: str = "admin123"
    
    # CORS
    CORS_ORIGINS: List[str] = ["*"]

    # Device Settings
    DEVICE_OFFLINE_THRESHOLD_SECONDS: int = 60

    # Anti-Flood Protection: Minimum interval between sending to the same phone number
    PHONE_NUMBER_COOLDOWN_SECONDS: int = 45

    # Balance Protection: Strictly allow only Russian mobile numbers (+79XXXXXXXXX)
    ONLY_RU_MOBILE: bool = True

    # Public base URL of this server as phones should reach it (e.g. https://sms.example.com).
    # Used in QR codes and in the Windows USB installer. If empty, it is taken from the admin request.
    PUBLIC_URL: str = ""

    # Folder with distributable files: Android APK (sms-gateway.apk + app-info.json)
    # and the Windows USB installer template (SMSGateway-Setup.exe)
    DOWNLOADS_DIR: str = "downloads"

    # Default lifetime of QR / short enrollment codes (minutes) and of codes baked into the .exe (days)
    ENROLL_CODE_TTL_MINUTES: int = 60
    EXE_CODE_TTL_DAYS: int = 30

    class Config:
        env_file = ".env"
        extra = "ignore"


settings = Settings()
