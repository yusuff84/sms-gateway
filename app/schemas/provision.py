from typing import Optional
from pydantic import BaseModel, Field


class EnrollRequest(BaseModel):
    code: str = Field(..., min_length=4, max_length=32, description="Код подключения (QR / .exe / ручной ввод)")
    hardware_id: Optional[str] = Field(None, max_length=64, description="Стабильный ID телефона (ANDROID_ID)")
    name: Optional[str] = Field(None, max_length=100, description="Желаемое имя устройства")
    manufacturer: Optional[str] = Field(None, max_length=50)
    model: Optional[str] = Field(None, max_length=100)
    android_version: Optional[str] = Field(None, max_length=20)
    app_version: Optional[str] = Field(None, max_length=20)
    sim_count: Optional[int] = Field(None, ge=0, le=4)
    via: Optional[str] = Field(None, max_length=16, description="qr | code | exe")


class EnrollResponse(BaseModel):
    device_id: int
    name: str
    token: str
    sim_count: int
    max_hourly_per_sim: int
    is_new: bool
