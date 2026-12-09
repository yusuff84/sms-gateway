"""Helpers for zero-touch phone provisioning: QR links, enrollment, APK info and .exe config embedding."""
import io
import json
import os
import struct
from typing import Optional
from urllib.parse import urlencode

from starlette.requests import Request

from app.config import settings

APK_FILENAME = "sms-gateway.apk"
APP_INFO_FILENAME = "app-info.json"
EXE_TEMPLATE_FILENAME = "SMSGateway-Setup.exe"

# Trailer appended to the .exe: <json bytes><uint32 LE length><magic>
EXE_CONFIG_MAGIC = b"SMSGWCFG"

LINK_SCHEME = "smsgw"


def downloads_dir() -> str:
    path = settings.DOWNLOADS_DIR
    if not os.path.isabs(path):
        path = os.path.join(os.getcwd(), path)
    return path


# Files shipped inside the project folder (used when nothing was uploaded to DOWNLOADS_DIR yet)
BUNDLED_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "downloads")


def downloads_path(filename: str) -> str:
    """Path for reading a distributable file: uploaded copy first, then the one bundled with the project."""
    primary = os.path.join(downloads_dir(), filename)
    if os.path.isfile(primary):
        return primary
    bundled = os.path.join(BUNDLED_DIR, filename)
    if os.path.isfile(bundled):
        return bundled
    return primary


def upload_path(filename: str) -> str:
    return os.path.join(downloads_dir(), filename)


def public_base_url(request: Optional[Request] = None, override: Optional[str] = None) -> str:
    """Base http(s) URL phones should use to reach this server."""
    url = (override or settings.PUBLIC_URL or "").strip()
    if not url and request is not None:
        url = str(request.base_url)
        # Behind a TLS reverse proxy without forwarded headers we would get http://; respect X-Forwarded-Proto
        proto = request.headers.get("x-forwarded-proto")
        if proto and url.startswith("http://") and proto == "https":
            url = "https://" + url[len("http://"):]
    url = url.strip().rstrip("/")
    if url and "://" not in url:
        url = "https://" + url
    return url


def build_enroll_link(base_url: str, code: str) -> str:
    """QR payload: phone registers itself with an enrollment code."""
    return f"{LINK_SCHEME}://enroll?" + urlencode({"s": base_url, "c": code})


def build_connect_link(base_url: str, token: str, name: Optional[str] = None) -> str:
    """QR payload: phone binds to an already existing device (manual mode)."""
    params = {"s": base_url, "t": token}
    if name:
        params["n"] = name
    return f"{LINK_SCHEME}://connect?" + urlencode(params)


def qr_svg(data: str, scale: int = 6) -> str:
    """Inline SVG QR code (no external services, works offline)."""
    import segno

    qr = segno.make(data, error="m")
    buf = io.BytesIO()
    qr.save(buf, kind="svg", scale=scale, border=2, dark="#09090b", light="#ffffff", xmldecl=False, svgns=True)
    return buf.getvalue().decode("utf-8")


def app_info() -> dict:
    """Information about the distributable APK (version is used by the .exe to decide on updating)."""
    apk = downloads_path(APK_FILENAME)
    info = {"available": os.path.isfile(apk), "version_code": None, "version_name": None, "size": None,
            "apk_path": f"/download/{APK_FILENAME}"}
    if info["available"]:
        info["size"] = os.path.getsize(apk)
    meta = downloads_path(APP_INFO_FILENAME)
    if os.path.isfile(meta):
        try:
            with open(meta, "r", encoding="utf-8") as f:
                data = json.load(f)
            info["version_code"] = data.get("version_code")
            info["version_name"] = data.get("version_name")
        except (OSError, ValueError):
            pass
    return info


def save_app_info(version_code: Optional[int], version_name: Optional[str]) -> None:
    os.makedirs(downloads_dir(), exist_ok=True)
    with open(upload_path(APP_INFO_FILENAME), "w", encoding="utf-8") as f:
        json.dump({"version_code": version_code, "version_name": version_name}, f)


def exe_template_available() -> bool:
    return os.path.isfile(downloads_path(EXE_TEMPLATE_FILENAME))


def build_configured_exe(base_url: str, code: str, label: str = "") -> bytes:
    """Returns installer .exe bytes with server URL + enrollment code embedded at the end of the file.

    The Go installer reads this trailer on start, so the operator does not have to type anything.
    """
    with open(downloads_path(EXE_TEMPLATE_FILENAME), "rb") as f:
        data = f.read()
    # Strip an existing trailer if the template accidentally already contains one
    if data.endswith(EXE_CONFIG_MAGIC) and len(data) > 12:
        (length,) = struct.unpack("<I", data[-12:-8])
        if length < len(data):
            data = data[: -(12 + length)]
    payload = json.dumps({"server": base_url, "code": code, "label": label}, ensure_ascii=False).encode("utf-8")
    return data + payload + struct.pack("<I", len(payload)) + EXE_CONFIG_MAGIC
