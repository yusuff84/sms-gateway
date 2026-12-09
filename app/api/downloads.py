import os

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from app.services.provisioning import APK_FILENAME, downloads_path

router = APIRouter(tags=["Downloads"])


@router.get("/download/sms-gateway.apk", include_in_schema=False)
async def download_apk():
    path = downloads_path(APK_FILENAME)
    if not os.path.isfile(path):
        raise HTTPException(404, "APK ещё не загружен на сервер (Админка → Подключение телефонов → Файлы)")
    return FileResponse(path, media_type="application/vnd.android.package-archive", filename=APK_FILENAME)
