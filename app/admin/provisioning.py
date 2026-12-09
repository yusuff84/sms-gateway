"""Admin page «Подключение телефонов»: QR quick setup, USB installer (.exe) and full manual setup."""
import os
import re
from datetime import datetime, timezone, timedelta
from typing import Optional

from markupsafe import Markup
from sqlalchemy import select, desc
from sqladmin import BaseView, expose
from starlette.requests import Request
from starlette.responses import Response, RedirectResponse, JSONResponse

from app.config import settings
from app.core.timezone import format_datetime_msk
from app.database import AsyncSessionLocal
from app.models.device import Device, generate_device_token
from app.models.enrollment_code import EnrollmentCode
from app.services import provisioning as prov
from app.ws.manager import manager

SESSION_URL_KEY = "provision_public_url"


def _base_url(request: Request) -> str:
    return prov.public_base_url(request, override=request.session.get(SESSION_URL_KEY))


def _int(value, default: Optional[int] = None, lo: int = 0, hi: int = 10**6) -> Optional[int]:
    try:
        v = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def _code_view(ec: EnrollmentCode) -> dict:
    return {
        "id": ec.id,
        "code": ec.code,
        "label": ec.label,
        "source": ec.source,
        "uses": ec.uses,
        "max_uses": ec.max_uses,
        "expires_msk": format_datetime_msk(ec.expires_at, "%d.%m.%Y %H:%M") if ec.expires_at else "бессрочно",
        "created_msk": format_datetime_msk(ec.created_at, "%d.%m %H:%M"),
        "is_usable": ec.is_usable,
        "state": "revoked" if not ec.is_active else ("expired" if ec.is_expired else ("exhausted" if ec.is_exhausted else "active")),
        "name_prefix": ec.name_prefix,
        "max_hourly_per_sim": ec.max_hourly_per_sim,
    }


def _device_view(d: Device) -> dict:
    return {
        "id": d.id,
        "name": d.name,
        "token": d.token,
        "model": d.model,
        "android_version": d.android_version,
        "enrolled_via": d.enrolled_via,
        "is_active": d.is_active,
        "is_online": d.id in manager.active_connections,
        "battery_level": d.battery_level,
        "created_msk": format_datetime_msk(d.created_at, "%d.%m %H:%M:%S"),
    }


class ProvisioningView(BaseView):
    name = "Подключение телефонов"
    icon = "fa-solid fa-qrcode"

    @expose("/provisioning", methods=["GET"])
    async def page(self, request: Request) -> Response:
        tab = request.query_params.get("tab", "qr")
        show_code_id = _int(request.query_params.get("code"))
        show_device_id = _int(request.query_params.get("device"))
        base_url = _base_url(request)

        async with AsyncSessionLocal() as session:
            codes = (await session.execute(
                select(EnrollmentCode).order_by(desc(EnrollmentCode.created_at)).limit(30)
            )).scalars().all()
            devices = (await session.execute(select(Device).order_by(Device.id.asc()))).scalars().all()

            shown_code = None
            if show_code_id:
                shown_code = next((c for c in codes if c.id == show_code_id), None)
                if shown_code is None:
                    shown_code = await session.get(EnrollmentCode, show_code_id)
            elif tab == "qr":
                # show the newest still-usable QR code, so the page is immediately useful
                shown_code = next((c for c in codes if c.is_usable and c.source == "qr"), None)

            shown_device = None
            if show_device_id:
                shown_device = next((d for d in devices if d.id == show_device_id), None)

        qr_code_ctx = None
        if shown_code is not None:
            link = prov.build_enroll_link(base_url, shown_code.code)
            qr_code_ctx = {**_code_view(shown_code), "link": link, "svg": Markup(prov.qr_svg(link))}

        device_ctx = None
        if shown_device is not None:
            link = prov.build_connect_link(base_url, shown_device.token, shown_device.name)
            device_ctx = {**_device_view(shown_device), "link": link, "svg": Markup(prov.qr_svg(link))}

        context = {
            "request": request,
            "tab": tab,
            "base_url": base_url,
            "base_url_is_override": bool(request.session.get(SESSION_URL_KEY)),
            "base_url_env": settings.PUBLIC_URL,
            "codes": [_code_view(c) for c in codes],
            "qr": qr_code_ctx,
            "device": device_ctx,
            "devices": [_device_view(d) for d in devices],
            "app_info": prov.app_info(),
            "exe_available": prov.exe_template_available(),
            "exe_ttl_days": settings.EXE_CODE_TTL_DAYS,
            "qr_ttl_minutes": settings.ENROLL_CODE_TTL_MINUTES,
            "flash": request.session.pop("provision_flash", None),
            "new_device_token": request.session.pop("provision_new_token", None),
        }
        return await self.templates.TemplateResponse(request, "sqladmin/provisioning.html", context)

    @expose("/provisioning/server-url", methods=["POST"])
    async def set_server_url(self, request: Request) -> Response:
        form = await request.form()
        url = str(form.get("server_url", "")).strip()
        if url:
            request.session[SESSION_URL_KEY] = prov.public_base_url(override=url)
        else:
            request.session.pop(SESSION_URL_KEY, None)
        tab = str(form.get("tab", "qr"))
        return RedirectResponse(f"/admin/provisioning?tab={tab}", status_code=303)

    @expose("/provisioning/codes", methods=["POST"])
    async def create_code(self, request: Request) -> Response:
        form = await request.form()
        source = str(form.get("source", "qr"))
        if source not in ("qr", "exe", "manual"):
            source = "qr"
        ttl_minutes = _int(form.get("ttl_minutes"), settings.ENROLL_CODE_TTL_MINUTES, 0, 60 * 24 * 365)
        max_uses = _int(form.get("max_uses"), None, 0, 100000) or None  # 0 / empty = unlimited
        prefix = str(form.get("name_prefix", "")).strip()[:60] or None
        hourly = _int(form.get("max_hourly_per_sim"), 30, 1, 1000)
        label = str(form.get("label", "")).strip()[:100] or ("QR-подключение" if source == "qr" else "Код подключения")

        async with AsyncSessionLocal() as session:
            ec = EnrollmentCode(
                label=label,
                source=source,
                max_uses=max_uses,
                expires_at=(datetime.now(timezone.utc) + timedelta(minutes=ttl_minutes)) if ttl_minutes else None,
                name_prefix=prefix,
                max_hourly_per_sim=hourly,
            )
            session.add(ec)
            await session.commit()
            await session.refresh(ec)
        return RedirectResponse(f"/admin/provisioning?tab=qr&code={ec.id}", status_code=303)

    @expose("/provisioning/codes/{code_id}/revoke", methods=["POST"])
    async def revoke_code(self, request: Request) -> Response:
        code_id = _int(request.path_params.get("code_id"))
        async with AsyncSessionLocal() as session:
            ec = await session.get(EnrollmentCode, code_id) if code_id else None
            if ec:
                ec.is_active = False
                await session.commit()
        return RedirectResponse(request.headers.get("referer", "/admin/provisioning"), status_code=303)

    @expose("/provisioning/exe", methods=["POST"])
    async def download_exe(self, request: Request) -> Response:
        """Download the Windows USB installer with server URL + a fresh enrollment code embedded."""
        if not prov.exe_template_available():
            request.session["provision_flash"] = {"type": "danger", "text": "Файл установщика SMSGateway-Setup.exe не найден на сервере. Загрузите его во вкладке «Файлы»."}
            return RedirectResponse("/admin/provisioning?tab=exe", status_code=303)

        form = await request.form()
        ttl_days = _int(form.get("ttl_days"), settings.EXE_CODE_TTL_DAYS, 0, 3650)
        max_uses = _int(form.get("max_uses"), None, 0, 100000) or None
        prefix = str(form.get("name_prefix", "")).strip()[:60] or None
        hourly = _int(form.get("max_hourly_per_sim"), 30, 1, 1000)
        base_url = _base_url(request)

        async with AsyncSessionLocal() as session:
            ec = EnrollmentCode(
                label=f"USB-установщик (.exe) {datetime.now(timezone.utc).strftime('%d.%m.%Y')}",
                source="exe",
                max_uses=max_uses,
                expires_at=(datetime.now(timezone.utc) + timedelta(days=ttl_days)) if ttl_days else None,
                name_prefix=prefix,
                max_hourly_per_sim=hourly,
            )
            session.add(ec)
            await session.commit()
            await session.refresh(ec)

        data = prov.build_configured_exe(base_url, ec.code, ec.label)
        host = re.sub(r"[^A-Za-z0-9.-]+", "_", base_url.split("://", 1)[-1])[:40]
        filename = f"SMSGateway-Setup_{host}_{ec.code}.exe"
        return Response(
            content=data,
            media_type="application/vnd.microsoft.portable-executable",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @expose("/provisioning/devices", methods=["POST"])
    async def create_device(self, request: Request) -> Response:
        """Full manual setup: admin creates a device with explicit parameters."""
        form = await request.form()
        name = str(form.get("name", "")).strip()[:100] or "Android Device"
        token = str(form.get("token", "")).strip()[:64] or generate_device_token()
        sim_count = _int(form.get("sim_count"), 1, 1, 4)
        hourly = _int(form.get("max_hourly_per_sim"), 30, 1, 1000)

        async with AsyncSessionLocal() as session:
            exists = (await session.execute(select(Device).where(Device.token == token))).scalar_one_or_none()
            if exists:
                request.session["provision_flash"] = {"type": "danger", "text": f"Токен уже используется устройством «{exists.name}»"}
                return RedirectResponse("/admin/provisioning?tab=manual", status_code=303)
            d = Device(name=name, token=token, sim_count=sim_count, max_hourly_per_sim=hourly,
                       is_active=True, is_online=False, enrolled_via="manual")
            session.add(d)
            await session.commit()
            await session.refresh(d)
        request.session["provision_flash"] = {"type": "success", "text": f"Устройство «{d.name}» создано. Отсканируйте QR телефоном или введите данные вручную."}
        return RedirectResponse(f"/admin/provisioning?tab=manual&device={d.id}", status_code=303)

    @expose("/provisioning/upload", methods=["POST"])
    async def upload_file(self, request: Request) -> Response:
        form = await request.form()
        kind = str(form.get("kind", ""))
        upload = form.get("file")
        if kind not in ("apk", "exe") or upload is None or not getattr(upload, "filename", ""):
            request.session["provision_flash"] = {"type": "danger", "text": "Выберите файл для загрузки"}
            return RedirectResponse("/admin/provisioning?tab=files", status_code=303)

        data = await upload.read()
        if kind == "apk" and not data.startswith(b"PK"):
            request.session["provision_flash"] = {"type": "danger", "text": "Это не APK-файл"}
            return RedirectResponse("/admin/provisioning?tab=files", status_code=303)
        if kind == "exe" and not data.startswith(b"MZ"):
            request.session["provision_flash"] = {"type": "danger", "text": "Это не .exe-файл Windows"}
            return RedirectResponse("/admin/provisioning?tab=files", status_code=303)

        os.makedirs(prov.downloads_dir(), exist_ok=True)
        target = prov.APK_FILENAME if kind == "apk" else prov.EXE_TEMPLATE_FILENAME
        tmp = prov.upload_path(target + ".tmp")
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, prov.upload_path(target))

        if kind == "apk":
            vc = _int(form.get("version_code"))
            vn = str(form.get("version_name", "")).strip() or None
            prov.save_app_info(vc, vn)
        request.session["provision_flash"] = {"type": "success", "text": f"Файл {target} загружен ({len(data) // 1024} КБ)"}
        return RedirectResponse("/admin/provisioning?tab=files", status_code=303)

    @expose("/provisioning/recent.json", methods=["GET"])
    async def recent_devices(self, request: Request) -> Response:
        """Live list for the QR page: newest devices with online state (polled by JS)."""
        async with AsyncSessionLocal() as session:
            devices = (await session.execute(
                select(Device).order_by(desc(Device.created_at)).limit(8)
            )).scalars().all()
        return JSONResponse([
            {k: v for k, v in _device_view(d).items() if k != "token"} for d in devices
        ])
