import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.limiter import limiter
from app.database import get_db
from app.models.device import Device, generate_device_token
from app.models.enrollment_code import EnrollmentCode, normalize_enrollment_code
from app.schemas.provision import EnrollRequest, EnrollResponse
from app.services.provisioning import app_info

logger = logging.getLogger("sms_gateway.provision")
router = APIRouter(prefix="/provision", tags=["Provisioning (auto-setup)"])


async def _unique_device_name(db: AsyncSession, base: str) -> str:
    base = (base or "Android").strip()[:90] or "Android"
    res = await db.execute(select(Device.name).where(Device.name.like(f"{base}%")))
    taken = set(res.scalars().all())
    if base not in taken:
        return base
    n = 2
    while f"{base} #{n}" in taken:
        n += 1
    return f"{base} #{n}"


@router.post("/enroll", response_model=EnrollResponse)
@limiter.limit("20/minute")
async def enroll_device(request: Request, payload: EnrollRequest, db: AsyncSession = Depends(get_db)):
    """Самостоятельная регистрация телефона по коду подключения.

    Телефон отправляет код (из QR, из .exe-установщика или введённый вручную) и данные о себе,
    сервер создаёт устройство (или возвращает уже существующее для этого телефона) и отдаёт токен.
    """
    code_value = normalize_enrollment_code(payload.code)
    res = await db.execute(select(EnrollmentCode).where(EnrollmentCode.code == code_value))
    code = res.scalar_one_or_none()

    if code is None or not code.is_active:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Код подключения не найден или отозван")
    if code.is_expired:
        raise HTTPException(status.HTTP_410_GONE, "Срок действия кода подключения истёк. Создайте новый в админке")

    hw = (payload.hardware_id or "").strip() or None
    device = None
    if hw:
        res = await db.execute(select(Device).where(Device.hardware_id == hw).order_by(Device.id.desc()))
        device = res.scalars().first()

    is_new = device is None
    if device is not None and not device.is_active:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            f"Устройство «{device.name}» отключено администратором. Включите его в админке или удалите и подключите заново",
        )

    if is_new and code.is_exhausted:
        raise HTTPException(status.HTTP_410_GONE, "Код подключения уже использован максимальное число раз")

    manufacturer = (payload.manufacturer or "").strip()
    model = (payload.model or "").strip()
    model_full = model if (not manufacturer or model.lower().startswith(manufacturer.lower())) else f"{manufacturer} {model}"

    if is_new:
        if payload.name and payload.name.strip():
            base_name = payload.name.strip()
        elif code.name_prefix:
            res = await db.execute(select(func.count(Device.id)).where(Device.name.like(f"{code.name_prefix} %")))
            base_name = f"{code.name_prefix} {(res.scalar() or 0) + 1}"
        else:
            base_name = model_full or "Android"
        device = Device(
            name=await _unique_device_name(db, base_name),
            token=generate_device_token(),
            is_active=True,
            is_online=False,
            sim_count=payload.sim_count if payload.sim_count else 1,
            max_hourly_per_sim=code.max_hourly_per_sim or 30,
        )
        db.add(device)
        code.uses = (code.uses or 0) + 1
    elif payload.name and payload.name.strip() and payload.name.strip() != device.name:
        device.name = await _unique_device_name(db, payload.name.strip())

    device.hardware_id = hw or device.hardware_id
    device.model = model_full or device.model
    device.android_version = payload.android_version or device.android_version
    device.app_version = payload.app_version or device.app_version
    if payload.sim_count:
        device.sim_count = payload.sim_count
    device.enrolled_via = (payload.via or code.source or "code")[:16]
    code.last_used_at = datetime.now(timezone.utc)

    await db.commit()
    await db.refresh(device)
    logger.info(f"Device enrolled: id={device.id} name={device.name!r} new={is_new} via={device.enrolled_via} code={code.code}")

    return EnrollResponse(
        device_id=device.id,
        name=device.name,
        token=device.token,
        sim_count=device.sim_count,
        max_hourly_per_sim=device.max_hourly_per_sim,
        is_new=is_new,
    )


@router.get("/check-code")
@limiter.limit("30/minute")
async def check_code(request: Request, code: str, db: AsyncSession = Depends(get_db)):
    """Проверить код подключения (используется .exe-установщиком перед настройкой телефонов)."""
    res = await db.execute(select(EnrollmentCode).where(EnrollmentCode.code == normalize_enrollment_code(code)))
    ec = res.scalar_one_or_none()
    if ec is None or not ec.is_active:
        return {"valid": False, "reason": "Код не найден или отозван"}
    if ec.is_expired:
        return {"valid": False, "reason": "Срок действия кода истёк"}
    if ec.is_exhausted:
        return {"valid": False, "reason": "Код уже использован максимальное число раз"}
    return {
        "valid": True,
        "label": ec.label,
        "uses": ec.uses,
        "max_uses": ec.max_uses,
        "expires_at": ec.expires_at.isoformat() if ec.expires_at else None,
    }


@router.get("/app-info")
async def get_app_info():
    """Актуальная версия Android-приложения (для автообновления через .exe)."""
    return app_info()

