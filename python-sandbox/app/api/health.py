import os
import tempfile
import uuid
from fastapi import APIRouter
from fastapi.responses import JSONResponse

router = APIRouter()

@router.get("/health")
def health_check():
    return {"status": "ok"}


@router.get("/ready")
def readiness_check():
    checks = {}
    runner_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "runner.py"))
    runner_ok = os.path.isfile(runner_path) and os.access(runner_path, os.R_OK)
    checks["runner"] = runner_ok

    temp_dir = "/tmp" if os.path.isdir("/tmp") else tempfile.gettempdir()
    temp_ok = False
    try:
        probe = os.path.join(temp_dir, f".ready-{uuid.uuid4().hex}")
        with open(probe, "wb") as f:
            f.write(b"ready")
        os.remove(probe)
        temp_ok = True
    except OSError:
        temp_ok = False
    checks["temp_dir"] = temp_ok

    font_dir = os.environ.get("SANDBOX_FONT_DIR") or "/usr/share/fonts/truetype/custom"
    font_family = os.environ.get("SANDBOX_FONT_FAMILY") or "SandboxFont"
    font_path = os.environ.get("SANDBOX_FONT_PATH") or os.path.join(font_dir, f"{font_family}.ttf")
    font_exists = os.path.isfile(font_path)
    checks["font"] = font_exists
    explicitly_configured_missing_font = bool(os.environ.get("SANDBOX_FONT_PATH")) and not font_exists

    if not runner_ok or not temp_ok or explicitly_configured_missing_font:
        return JSONResponse(status_code=503, content={"status": "not_ready", "checks": checks})
    return {"status": "ok", "checks": checks}
