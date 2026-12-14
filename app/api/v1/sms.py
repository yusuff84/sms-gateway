import re
from datetime import datetime, timezone, timedelta
from typing import Optional, List
from fastapi import APIRouter, Depends, HTTPException, status, Query, Request
import logging
from sqlalchemy import select, func, or_
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import get_db
from app.models.api_key import ApiKey
from app.models.sms_task import SmsTask, SmsStatus
from app.models.sms_template import SmsTemplate
from app.models.blacklisted_phone import BlacklistedPhone
from app.schemas.sms import (
    SmsSendRequest,
    SmsSendResponse,
    SmsStatusResponse,
    SmsListResponse,
    TemplateCreate,
    TemplateUpdate,
    TemplateOut,
    TemplatePreviewRequest,
)
from app.auth.security import get_current_api_key
from app.config import settings
from app.core.timezone import to_msk
from app.ws.manager import manager
from app.core.limiter import limiter
from app.services.anti_fraud import missing_template_variables, template_variables, validate_template_text
from app.services.anti_fraud import (
    render_template_string,
    get_random_template_for_category,
    parse_spintax
)

router = APIRouter(tags=["SMS"])
logger = logging.getLogger("sms_gateway.sms")


def clean_phone_number(raw_phone: str) -> str:
    cleaned = re.sub(r"[^\d+]", "", raw_phone.strip())
    if not cleaned:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Номер телефона не может быть пустым."
        )

    # Normalize Russian national format (89XXXXXXXXX -> +79XXXXXXXXX, 79XXXXXXXXX -> +79XXXXXXXXX)
    if re.match(r"^89\d{9}$", cleaned):
        cleaned = "+7" + cleaned[1:]
    elif re.match(r"^79\d{9}$", cleaned):
        cleaned = "+" + cleaned
    elif not cleaned.startswith("+"):
        cleaned = "+" + cleaned

    # Balance protection: only allow genuine Russian mobile numbers (+79XXXXXXXXX)
    if settings.ONLY_RU_MOBILE:
        if not re.match(r"^\+79\d{9}$", cleaned):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Отправка отклонена: номер {cleaned} не является мобильным номером РФ (+79XXXXXXXXX). Международные направления и городские номера отключены для защиты от списаний."
            )

        # Block special non-RU / high-tariff zones using the +79XX range
        # +7940: Abkhazia (A-Mobile / Aquafon) - international rates
        # +7997, +7998: South Ossetia - international rates
        if cleaned.startswith("+7940"):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Отправка отклонена: номер {cleaned} относится к Абхазии (+7940). Международные направления отключены для защиты баланса."
            )
        if cleaned.startswith("+7997") or cleaned.startswith("+7998"):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Отправка отклонена: номер {cleaned} относится к Южной Осетии (+7997/+7998). Международные направления отключены для защиты баланса."
            )

    return cleaned


@router.post("/sms/send", response_model=SmsSendResponse, status_code=status.HTTP_201_CREATED)
@limiter.limit("120/minute")
async def send_sms(
    request: Request,
    payload: SmsSendRequest,
    api_key: ApiKey = Depends(get_current_api_key),
    db: AsyncSession = Depends(get_db)
):
    """
    Отправить SMS на указанный номер телефона с продвинутой защитой от антифрод-систем сотовых операторов.
    
    Поддерживает:
    - **Антифрод-рандомизация**: передайте только `code: "1234"` — бэкенд автоматически выберет шаблон и создаст уникальный текст через Spintax.
    - **Прямой Spintax**: передайте `message: "{Ваш|Твой} код: 1234"` — сервер развернет случайную вариацию.
    - **Идемпотентность (`idempotency_key`)**: предотвращение дублирования SMS.
    - **TTL (`ttl_seconds`)**: исключение отправки устаревших кодов.
    - **Webhooks (`webhook_url`)**: асинхронные уведомления о доставке.
    - **SIM слот (`sim_slot`)**: выбор физической SIM-карты.
    """
    cleaned_phone = clean_phone_number(payload.phone_number)

    # 1. Validate payload: text, code, or an explicitly chosen template (own templates may not need a code)
    explicit_template = payload.template_id is not None or "template_category" in payload.model_fields_set
    if not payload.message and not payload.code and not explicit_template:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Either 'message', 'code' or 'template_id' / 'template_category' must be provided."
        )

    # 2. Idempotency check: prevent duplicate SMS delivery
    if payload.idempotency_key:
        stmt = select(SmsTask).where(
            SmsTask.idempotency_key == payload.idempotency_key,
            SmsTask.api_key_id == api_key.id
        )
        res = await db.execute(stmt)
        existing_task = res.scalar_one_or_none()
        if existing_task:
            return SmsSendResponse(
                task_id=existing_task.id,
                phone_number=existing_task.phone_number,
                message=existing_task.message,
                status=existing_task.status,
                created_at=to_msk(existing_task.created_at),
                expires_at=to_msk(existing_task.expires_at),
                is_duplicate=True
            )

    # 3. Gateway availability check: immediately return 503 if phone is offline (unless allow_queue is True)
    if not payload.allow_queue and not manager.is_device_online():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="SMS-шлюз сейчас недоступен: телефон для отправки SMS не в сети. Попробуйте позже или используйте альтернативный способ."
        )

    # 4. Blacklist Check: block abusers and fraud numbers
    bl_stmt = select(BlacklistedPhone).where(
        BlacklistedPhone.phone_number == cleaned_phone,
        BlacklistedPhone.is_active == True
    )
    bl_res = await db.execute(bl_stmt)
    blocked_entry = bl_res.scalar_one_or_none()
    if blocked_entry:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Отправка заблокирована: номер {cleaned_phone} находится в черном списке ({blocked_entry.reason})."
        )

    # 5. Recipient Anti-Flood Cooldown (protect single SIM from burning quota on the same number)
    if settings.PHONE_NUMBER_COOLDOWN_SECONDS > 0:
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=settings.PHONE_NUMBER_COOLDOWN_SECONDS)
        flood_stmt = select(SmsTask).where(
            SmsTask.phone_number == cleaned_phone,
            SmsTask.created_at >= cutoff
        ).order_by(SmsTask.created_at.desc()).limit(1)
        flood_res = await db.execute(flood_stmt)
        recent = flood_res.scalar_one_or_none()
        if recent:
            recent_time = recent.created_at
            if recent_time.tzinfo is None:
                recent_time = recent_time.replace(tzinfo=timezone.utc)
            elapsed = (datetime.now(timezone.utc) - recent_time).total_seconds()
            remaining = max(1, int(settings.PHONE_NUMBER_COOLDOWN_SECONDS - elapsed))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Повторная отправка на номер {cleaned_phone} возможна через {remaining} сек."
            )

    # 4. Resolve final SMS message with anti-fraud Spintax
    variables = dict(payload.variables or {})
    if payload.code:
        variables["code"] = payload.code

    final_message: str
    if payload.message:
        # User provided custom text (possibly with Spintax like "{Код|Пароль}: 1234")
        final_message = render_template_string(
            payload.message,
            variables,
            add_noise=payload.anti_fraud_noise,
            use_homoglyphs=payload.use_homoglyphs,
            homoglyph_rate=payload.homoglyph_rate
        )
    else:
        # Automatically select an anti-fraud template from the database
        template: Optional[SmsTemplate] = None
        if payload.template_id:
            # Global templates or this client's own; other clients' templates are invisible
            stmt = select(SmsTemplate).where(
                SmsTemplate.id == payload.template_id,
                SmsTemplate.is_active == True,
                or_(SmsTemplate.api_key_id.is_(None), SmsTemplate.api_key_id == api_key.id)
            )
            res = await db.execute(stmt)
            template = res.scalar_one_or_none()
            if template:
                template.usage_count = (template.usage_count or 0) + 1
            else:
                logger.warning(f"template_id={payload.template_id} not available for key {api_key.id}, using category rotation")

        if not template:
            category = payload.template_category or "auth"
            template = await get_random_template_for_category(db, category, api_key_id=api_key.id)

        if template:
            missing = missing_template_variables(template.template_text, variables)
            if missing:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Шаблон категории '{template.category}' требует переменные: {', '.join(missing)}. "
                           f"Передайте их в поле variables, например {{\"{missing[0]}\": \"...\"}}."
                )
            final_message = render_template_string(
                template.template_text,
                variables,
                add_noise=payload.anti_fraud_noise,
                use_homoglyphs=payload.use_homoglyphs,
                homoglyph_rate=payload.homoglyph_rate
            )
        else:
            # Fallback default spintax if no templates seeded
            if "code" not in variables:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Нет активных шаблонов в категории '{payload.template_category or 'auth'}'. "
                           f"Передайте 'message' или 'code'."
                )
            fallback = "{Ваш|Твой|Одноразовый} {код подтверждения|пароль для входа}: {code}. {Никому не сообщайте|Действует 5 мин}."
            final_message = render_template_string(
                fallback,
                variables,
                add_noise=payload.anti_fraud_noise,
                use_homoglyphs=payload.use_homoglyphs,
                homoglyph_rate=payload.homoglyph_rate
            )

    # 4. Calculate expiration time (TTL)
    ttl = payload.ttl_seconds if payload.ttl_seconds is not None else 300
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl)

    task = SmsTask(
        api_key_id=api_key.id,
        phone_number=cleaned_phone,
        message=final_message,
        status=SmsStatus.QUEUED,
        idempotency_key=payload.idempotency_key,
        expires_at=expires_at,
        webhook_url=payload.webhook_url,
        sim_slot=payload.sim_slot or 0
    )
    db.add(task)
    await db.commit()
    await db.refresh(task)

    # 5. Attempt immediate dispatch to active connected Android device
    await manager.dispatch_task_to_available_device(task)
    await db.refresh(task)

    return SmsSendResponse(
        task_id=task.id,
        phone_number=task.phone_number,
        message=task.message,
        status=task.status,
        created_at=to_msk(task.created_at),
        expires_at=to_msk(task.expires_at),
        is_duplicate=False
    )


@router.get("/sms/{task_id}", response_model=SmsStatusResponse)
async def get_sms_status(
    task_id: str,
    api_key: ApiKey = Depends(get_current_api_key),
    db: AsyncSession = Depends(get_db)
):
    """
    Получить актуальный статус отправки конкретного SMS по его task_id.
    Время возвращается в Московском часовом поясе (MSK, UTC+3).
    """
    stmt = select(SmsTask).where(SmsTask.id == task_id)
    result = await db.execute(stmt)
    task = result.scalar_one_or_none()

    if not task:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"SMS task with id '{task_id}' not found."
        )

    if task.status == SmsStatus.QUEUED and task.is_expired:
        task.status = SmsStatus.EXPIRED
        task.error_message = "Task expired while queued"
        await db.commit()
        await db.refresh(task)

    return SmsStatusResponse(
        task_id=task.id,
        phone_number=task.phone_number,
        message=task.message,
        status=task.status,
        error_message=task.error_message,
        created_at=to_msk(task.created_at),
        expires_at=to_msk(task.expires_at),
        sent_at=to_msk(task.sent_at),
        delivered_at=to_msk(task.delivered_at),
        webhook_url=task.webhook_url,
        sim_slot=task.sim_slot
    )


@router.get("/sms", response_model=SmsListResponse)
async def list_sms_tasks(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    status_filter: Optional[str] = Query(None, alias="status"),
    api_key: ApiKey = Depends(get_current_api_key),
    db: AsyncSession = Depends(get_db)
):
    """
    Список отправленных SMS с пагинацией и фильтрацией по статусу.
    Время возвращается в Московском часовом поясе (MSK, UTC+3).
    """
    base_query = select(SmsTask)
    count_query = select(func.count(SmsTask.id))

    if status_filter:
        base_query = base_query.where(SmsTask.status == status_filter.upper())
        count_query = count_query.where(SmsTask.status == status_filter.upper())

    total_result = await db.execute(count_query)
    total = total_result.scalar_one()

    stmt = base_query.order_by(SmsTask.created_at.desc()).offset(offset).limit(limit)
    result = await db.execute(stmt)
    tasks = result.scalars().all()

    items = [
        SmsStatusResponse(
            task_id=t.id,
            phone_number=t.phone_number,
            message=t.message,
            status=t.status,
            error_message=t.error_message,
            created_at=to_msk(t.created_at),
            expires_at=to_msk(t.expires_at),
            sent_at=to_msk(t.sent_at),
            delivered_at=to_msk(t.delivered_at),
            webhook_url=t.webhook_url,
            sim_slot=t.sim_slot
        )
        for t in tasks
    ]

    return SmsListResponse(total=total, items=items)


# === Anti-fraud Templates API ===

def _template_out(t: SmsTemplate, api_key: ApiKey) -> TemplateOut:
    out = TemplateOut.model_validate(t)
    out.scope = "global" if t.api_key_id is None else "own"
    out.variables = template_variables(t.template_text)
    return out


async def _own_template(db: AsyncSession, template_id: int, api_key: ApiKey) -> SmsTemplate:
    t = (await db.execute(select(SmsTemplate).where(SmsTemplate.id == template_id))).scalar_one_or_none()
    if t is None or (t.api_key_id is not None and t.api_key_id != api_key.id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Шаблон не найден")
    if t.api_key_id is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Это общий шаблон шлюза — его можно только использовать. Создайте свой через POST /api/v1/templates")
    return t


def _check_text(text: str) -> None:
    err = validate_template_text(text)
    if err:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"Ошибка в шаблоне: {err}")


@router.get("/templates", response_model=List[TemplateOut], tags=["Anti-Fraud Templates"])
async def list_templates(
    category: Optional[str] = None,
    scope: str = Query("all", pattern="^(all|own|global)$", description="all — общие + ваши, own — только ваши, global — только общие"),
    api_key: ApiKey = Depends(get_current_api_key),
    db: AsyncSession = Depends(get_db)
):
    """Список шаблонов, доступных вашему API-ключу: общие шаблоны шлюза и ваши собственные."""
    query = select(SmsTemplate).order_by(SmsTemplate.id.asc())
    if scope == "own":
        query = query.where(SmsTemplate.api_key_id == api_key.id)
    elif scope == "global":
        query = query.where(SmsTemplate.api_key_id.is_(None))
    else:
        query = query.where(or_(SmsTemplate.api_key_id.is_(None), SmsTemplate.api_key_id == api_key.id))
    if category:
        query = query.where(SmsTemplate.category == category)
    result = await db.execute(query)
    return [_template_out(t, api_key) for t in result.scalars().all()]


@router.post("/templates", response_model=TemplateOut, status_code=status.HTTP_201_CREATED, tags=["Anti-Fraud Templates"])
async def create_template(
    payload: TemplateCreate,
    api_key: ApiKey = Depends(get_current_api_key),
    db: AsyncSession = Depends(get_db)
):
    """
    Создать свой шаблон. Он виден и используется **только вашим API-ключом**, другие клиенты шлюза его не получат.

    Использование при отправке (`POST /api/v1/sms/send`):
    - `template_id` — конкретный шаблон;
    - `template_category` — ротация: если у вас есть свои активные шаблоны в этой категории, берутся только они, иначе общие.
    """
    _check_text(payload.template_text)
    template = SmsTemplate(
        name=payload.name.strip(),
        category=payload.category,
        template_text=payload.template_text.strip(),
        is_active=payload.is_active,
        api_key_id=api_key.id,
    )
    db.add(template)
    await db.commit()
    await db.refresh(template)
    return _template_out(template, api_key)


@router.post("/templates/preview", tags=["Anti-Fraud Templates"])
async def preview_template(
    payload: TemplatePreviewRequest,
    api_key: ApiKey = Depends(get_current_api_key),
    db: AsyncSession = Depends(get_db)
):
    """Показать, как будет выглядеть SMS по шаблону (по ID или по тексту до сохранения). SMS не отправляется."""
    text = payload.template_text
    if not text and payload.template_id:
        t = (await db.execute(select(SmsTemplate).where(
            SmsTemplate.id == payload.template_id,
            or_(SmsTemplate.api_key_id.is_(None), SmsTemplate.api_key_id == api_key.id)
        ))).scalar_one_or_none()
        if t is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Шаблон не найден")
        text = t.template_text
    if not text:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Передайте template_id или template_text")
    _check_text(text)
    variables = dict(payload.variables or {})
    if payload.code:
        variables["code"] = payload.code
    return {
        "template_text": text,
        "variables": template_variables(text),
        "missing_variables": missing_template_variables(text, variables),
        "variations": [
            render_template_string(text, variables, use_homoglyphs=payload.use_homoglyphs,
                                   homoglyph_rate=payload.homoglyph_rate)
            for _ in range(payload.count)
        ],
    }


@router.get("/templates/preview", tags=["Anti-Fraud Templates"])
async def preview_template_variations(
    template_id: Optional[int] = None,
    spintax: Optional[str] = None,
    code: str = "4921",
    use_homoglyphs: bool = True,
    homoglyph_rate: float = Query(0.30, ge=0.0, le=1.0),
    count: int = Query(5, ge=1, le=20),
    api_key: ApiKey = Depends(get_current_api_key),
    db: AsyncSession = Depends(get_db)
):
    """
    Генерирует N случайных вариаций текста для проверки работы Spintax и визуальных английских букв-омоглифов.
    """
    raw_text = spintax
    if not raw_text and template_id:
        stmt = select(SmsTemplate).where(
            SmsTemplate.id == template_id,
            or_(SmsTemplate.api_key_id.is_(None), SmsTemplate.api_key_id == api_key.id)
        )
        res = await db.execute(stmt)
        tmpl = res.scalar_one_or_none()
        if tmpl:
            raw_text = tmpl.template_text

    if not raw_text:
        raw_text = "{Ваш|Твой|Одноразовый} {код подтверждения|пароль для входа|проверочный код}: {code}. {Никому не сообщайте|Действителен 5 минут|Не передавайте третьим лицам}."

    samples = [
        render_template_string(
            raw_text,
            {"code": code},
            add_noise=False,
            use_homoglyphs=use_homoglyphs,
            homoglyph_rate=homoglyph_rate
        )
        for _ in range(count)
    ]
    return {
        "original_template": raw_text,
        "sample_count": count,
        "use_homoglyphs": use_homoglyphs,
        "homoglyph_rate": homoglyph_rate,
        "variations": samples
    }


@router.get("/templates/{template_id}", response_model=TemplateOut, tags=["Anti-Fraud Templates"])
async def get_template(template_id: int, api_key: ApiKey = Depends(get_current_api_key), db: AsyncSession = Depends(get_db)):
    """Получить шаблон (общий или ваш)."""
    t = (await db.execute(select(SmsTemplate).where(
        SmsTemplate.id == template_id,
        or_(SmsTemplate.api_key_id.is_(None), SmsTemplate.api_key_id == api_key.id)
    ))).scalar_one_or_none()
    if t is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Шаблон не найден")
    return _template_out(t, api_key)


@router.patch("/templates/{template_id}", response_model=TemplateOut, tags=["Anti-Fraud Templates"])
async def update_template(
    template_id: int,
    payload: TemplateUpdate,
    api_key: ApiKey = Depends(get_current_api_key),
    db: AsyncSession = Depends(get_db)
):
    """Изменить свой шаблон (текст, название, категорию, включить/выключить). Общие шаблоны менять нельзя."""
    t = await _own_template(db, template_id, api_key)
    data = payload.model_dump(exclude_unset=True)
    if "template_text" in data and data["template_text"] is not None:
        _check_text(data["template_text"])
        data["template_text"] = data["template_text"].strip()
    for k, v in data.items():
        if v is not None:
            setattr(t, k, v)
    t.updated_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(t)
    return _template_out(t, api_key)


@router.delete("/templates/{template_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["Anti-Fraud Templates"])
async def delete_template(template_id: int, api_key: ApiKey = Depends(get_current_api_key), db: AsyncSession = Depends(get_db)):
    """Удалить свой шаблон. Общие шаблоны удалить нельзя."""
    t = await _own_template(db, template_id, api_key)
    await db.delete(t)
    await db.commit()
