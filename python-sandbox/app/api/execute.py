import os
import sys
import signal
import shutil
import base64
import hashlib
import asyncio
import tempfile
import logging
import re
from fastapi import APIRouter, HTTPException
from models.schemas import CodeRequest, CodeResponse, MAX_INPUT_FILES, MAX_INPUT_TOTAL_BYTES

router = APIRouter()
logger = logging.getLogger(__name__)

RUNNER_SCRIPT_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "runner.py")
)
EPHEMERIS_DIR = "/app"
EPHEMERIS_FILES = ("de421.bsp", "de440.bsp")
DEFAULT_SANDBOX_FONT_DIR = "/usr/share/fonts/truetype/custom"
DEFAULT_SANDBOX_FONT_FAMILY = "SandboxFont"
DEFAULT_MPL_PREBUILT_DIR = "/home/sandboxuser/.matplotlib"

RESERVED_FILENAMES = {
    "user_code.py",
    "runner.py",
    "stdout.log",
    "stderr.log",
    ".matplotlib",
}

MAX_OUTPUT_LENGTH = 100_000
MAX_IMAGE_FILE_BYTES = int(os.environ.get("MAX_IMAGE_FILE_BYTES", str(8 * 1024 * 1024)))
MAX_TOTAL_IMAGES_BYTES = int(os.environ.get("MAX_TOTAL_IMAGES_BYTES", str(16 * 1024 * 1024)))

IMG_EXTENSIONS = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
}

MAX_MEMORY_LIMIT_MB = int(os.environ.get("MAX_MEMORY_LIMIT_MB", "384"))
MAX_CONCURRENT_EXECUTIONS = int(os.environ.get("MAX_CONCURRENT_EXECUTIONS", "4"))
MAX_QUEUED_EXECUTIONS = int(os.environ.get("MAX_QUEUED_EXECUTIONS", "8"))
QUEUE_WAIT_TIMEOUT = float(os.environ.get("QUEUE_WAIT_TIMEOUT", "30"))
RLIMIT_NPROC = int(os.environ.get("SANDBOX_RLIMIT_NPROC") or os.environ.get("RLIMIT_NPROC") or "32")
_EXECUTION_SEMAPHORE = asyncio.Semaphore(MAX_CONCURRENT_EXECUTIONS)
_in_flight_requests = 0
_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _resolve_font_env() -> dict[str, str]:
    """Resolve read-only font paths and family name without exposing server env vars."""
    font_dir = os.environ.get("SANDBOX_FONT_DIR") or DEFAULT_SANDBOX_FONT_DIR
    font_family = os.environ.get("SANDBOX_FONT_FAMILY") or DEFAULT_SANDBOX_FONT_FAMILY
    font_path = os.environ.get("SANDBOX_FONT_PATH") or os.path.join(
        font_dir, f"{font_family}.ttf"
    )
    font_bold_path = os.environ.get("SANDBOX_FONT_BOLD_PATH") or os.path.join(
        font_dir, f"{font_family}-Bold.ttf"
    )
    return {
        "SANDBOX_FONT_DIR": font_dir,
        "SANDBOX_FONT_FAMILY": font_family,
        "SANDBOX_FONT_PATH": font_path,
        "SANDBOX_FONT_BOLD_PATH": font_bold_path,
    }


def _prepare_mpl_config_dir(run_dir: str) -> str:
    """Copy prewarmed matplotlib config and font cache into a writable per-run directory."""
    local_mpl_dir = os.path.join(run_dir, ".matplotlib")
    os.makedirs(local_mpl_dir, mode=0o700, exist_ok=True)
    prebuilt_dir = (
        os.environ.get("SANDBOX_MPL_PREBUILT_DIR") or DEFAULT_MPL_PREBUILT_DIR
    )
    if os.path.isdir(prebuilt_dir):
        try:
            for entry in os.scandir(prebuilt_dir):
                if entry.is_file():
                    shutil.copyfile(
                        entry.path, os.path.join(local_mpl_dir, entry.name)
                    )
        except Exception as e:
            logger.warning("Could not copy prewarmed matplotlib cache into %s: %s", local_mpl_dir, e)
    return local_mpl_dir


def _build_sandbox_env(run_dir: str) -> dict[str, str]:
    """Construct a sanitized environment for the child process without leaking server env vars."""
    prebuilt_dir = (
        os.environ.get("SANDBOX_MPL_PREBUILT_DIR") or DEFAULT_MPL_PREBUILT_DIR
    )
    env = {
        "PATH": os.environ.get("PATH", "/opt/venv/bin:/usr/local/bin:/usr/bin:/bin"),
        "HOME": run_dir,
        "TMPDIR": run_dir,
        "TEMP": run_dir,
        "TMP": run_dir,
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        "MPLBACKEND": "Agg",
        "MPLCONFIGDIR": os.path.join(run_dir, ".matplotlib"),
        "_SANDBOX_MPL_PREBUILT_DIR": prebuilt_dir,
        "_SANDBOX_RLIMIT_NPROC": str(RLIMIT_NPROC),
        # Single-thread BLAS/OpenMP to prevent virtual memory bloat and thread contention
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
        "VECLIB_MAXIMUM_THREADS": "1",
        "NUMEXPR_NUM_THREADS": "1",
        "MALLOC_ARENA_MAX": "2",
    }
    env.update(_resolve_font_env())
    for win_key in ("SYSTEMROOT", "WINDIR", "COMSPEC"):
        if win_key in os.environ:
            env[win_key] = os.environ[win_key]
    return env


def _kill_process_group(process: asyncio.subprocess.Process) -> None:
    """Ensure the entire process group (including any child processes) is terminated."""
    if process.pid is None:
        return
    if hasattr(os, "killpg"):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except Exception:
            try:
                process.kill()
            except Exception:
                pass
    else:
        try:
            process.kill()
        except Exception:
            pass


def _read_limited_output(file_path: str) -> str:
    if not os.path.exists(file_path):
        return ""
    with open(file_path, "r", encoding="utf-8", errors="replace") as f:
        content = f.read(MAX_OUTPUT_LENGTH + 1)
        if len(content) > MAX_OUTPUT_LENGTH:
            return content[:MAX_OUTPUT_LENGTH] + "\n...[Output truncated due to length limit]..."
        return content


def _link_ephemeris_files(run_dir: str) -> None:
    """Symlink pre-downloaded ephemeris files into run_dir so skyfield works offline."""
    for eph_name in EPHEMERIS_FILES:
        src = os.path.join(EPHEMERIS_DIR, eph_name)
        dst = os.path.join(run_dir, eph_name)
        if os.path.isfile(src) and not os.path.exists(dst):
            try:
                os.symlink(src, dst)
            except Exception:
                pass


def _prepare_run_dir(request: CodeRequest):
    temp_parent = "/tmp" if os.path.exists("/tmp") and os.access("/tmp", os.W_OK) else None
    run_dir = tempfile.mkdtemp(dir=temp_parent, prefix="run-")
    os.chmod(run_dir, 0o700)
    rejected_files: dict[str, str] = {}
    initial_image_hashes: dict[str, bytes] = {}
    seen: set[str] = set()
    total_input_bytes = 0
    for filename, encoded in request.files.items():
        reason = None
        if not _FILENAME_RE.fullmatch(filename):
            reason = "Invalid filename"
        elif filename in RESERVED_FILENAMES:
            reason = "Reserved filename"
        elif filename in seen:
            reason = "Duplicate filename"
        else:
            seen.add(filename)
        if reason:
            rejected_files[filename] = reason
            continue
        try:
            payload = encoded
            if payload.startswith("data:") and ";base64," in payload:
                payload = payload.split(";base64,", 1)[1]
            payload = "".join(payload.split())
            file_data = base64.b64decode(payload, validate=True)
        except Exception:
            rejected_files[filename] = "Invalid Base64 content"
            continue
        total_input_bytes += len(file_data)
        if total_input_bytes > MAX_INPUT_TOTAL_BYTES:
            return run_dir, None, initial_image_hashes, rejected_files, "Total input files size exceeds the limit."
        with open(os.path.join(run_dir, filename), "wb") as f:
            f.write(file_data)
        ext = os.path.splitext(filename)[1].lower()
        if ext in IMG_EXTENSIONS:
            initial_image_hashes[filename] = hashlib.sha256(file_data).digest()

    _link_ephemeris_files(run_dir)
    try:
        _prepare_mpl_config_dir(run_dir)
    except Exception as e:
        logger.warning("Could not prepare matplotlib cache for run: %s", e)
    code_file_path = os.path.join(run_dir, "user_code.py")
    with open(code_file_path, "w", encoding="utf-8") as f:
        f.write(request.code)
    return run_dir, code_file_path, initial_image_hashes, rejected_files, None


def _collect_outputs(run_dir: str, initial_image_hashes: dict[str, bytes]):
    stdout = _read_limited_output(os.path.join(run_dir, "stdout.log"))
    stderr = _read_limited_output(os.path.join(run_dir, "stderr.log"))
    images = {}
    total_image_bytes = 0
    try:
        for filename in sorted(os.listdir(run_dir)):
            file_path = os.path.join(run_dir, filename)
            if not os.path.isfile(file_path) or os.path.islink(file_path):
                continue
            ext = os.path.splitext(filename)[1].lower()
            if ext not in IMG_EXTENSIONS:
                continue
            try:
                file_size = os.path.getsize(file_path)
                if file_size <= 0 or file_size > MAX_IMAGE_FILE_BYTES:
                    continue
                if total_image_bytes + file_size > MAX_TOTAL_IMAGES_BYTES:
                    break
                with open(file_path, "rb") as img_file:
                    img_data = img_file.read(MAX_IMAGE_FILE_BYTES + 1)
                if not img_data or len(img_data) > MAX_IMAGE_FILE_BYTES:
                    continue
                if filename in initial_image_hashes and hashlib.sha256(img_data).digest() == initial_image_hashes[filename]:
                    continue
                total_image_bytes += len(img_data)
                images[filename] = f"data:{IMG_EXTENSIONS[ext]};base64,{base64.b64encode(img_data).decode('utf-8')}"
            except Exception as e:
                logger.warning("Could not collect output image %s: %s", filename, e)
    except Exception as e:
        logger.warning("Could not enumerate output files: %s", e)
    return stdout, stderr, images


def _cleanup_run_dir(run_dir: str | None, request_id: str) -> None:
    if run_dir and os.path.exists(run_dir):
        try:
            shutil.rmtree(run_dir)
        except Exception as e:
            logger.warning("Could not clean run directory for request_id=%s: %s", request_id, e)


@router.post("/execute", response_model=CodeResponse)
async def execute_code(request: CodeRequest):
    global _in_flight_requests
    if request.memory_limit_mb > MAX_MEMORY_LIMIT_MB:
        raise HTTPException(status_code=422, detail=f"memory_limit_mb must be at most {MAX_MEMORY_LIMIT_MB}")
    if _in_flight_requests >= MAX_CONCURRENT_EXECUTIONS + MAX_QUEUED_EXECUTIONS:
        raise HTTPException(status_code=429, detail="Server busy: execution queue is full.")

    _in_flight_requests += 1
    request_id = hashlib.sha256(os.urandom(16)).hexdigest()[:12]
    queue_started = asyncio.get_running_loop().time()
    acquired = False
    run_dir = None
    stdout_file = stderr_file = None
    process = None
    rejected_files: dict[str, str] = {}
    queue_wait_ms = exec_ms = 0
    exit_code = -1
    error_type = "internal_error"
    try:
        try:
            await asyncio.wait_for(_EXECUTION_SEMAPHORE.acquire(), timeout=QUEUE_WAIT_TIMEOUT)
            acquired = True
        except asyncio.TimeoutError:
            raise HTTPException(status_code=429, detail="Server busy: timed out waiting for execution slot.")
        queue_wait_ms = round((asyncio.get_running_loop().time() - queue_started) * 1000)

        run_dir, code_file_path, initial_image_hashes, rejected_files, validation_error = await asyncio.to_thread(_prepare_run_dir, request)
        if validation_error:
            return CodeResponse(stdout="", stderr=validation_error, exit_code=1, images={}, error_type="validation_error", rejected_files=rejected_files)

        stdout_file_path = os.path.join(run_dir, "stdout.log")
        stderr_file_path = os.path.join(run_dir, "stderr.log")
        stdout_file, stderr_file = await asyncio.to_thread(lambda: (open(stdout_file_path, "w+", encoding="utf-8"), open(stderr_file_path, "w+", encoding="utf-8")))
        env = _build_sandbox_env(run_dir)
        process = await asyncio.create_subprocess_exec(
            sys.executable, RUNNER_SCRIPT_PATH, code_file_path,
            str(request.timeout), str(request.memory_limit_mb),
            stdout=stdout_file, stderr=stderr_file, cwd=run_dir, env=env,
            start_new_session=(os.name != "nt"),
        )
        exec_started = asyncio.get_running_loop().time()
        try:
            await asyncio.wait_for(process.wait(), timeout=request.timeout + 1)
            exit_code = process.returncode if process.returncode is not None else -1
        except asyncio.TimeoutError:
            _kill_process_group(process)
            await process.wait()
            exit_code = 137
            error_type = "timeout"
            await asyncio.to_thread(
                lambda: (stderr_file.write("\nExecution timed out (Wall-clock limit reached)."), stderr_file.flush())
            )
        except asyncio.CancelledError:
            _kill_process_group(process)
            await process.wait()
            logger.info("Sandbox execution cancelled request_id=%s", request_id)
            raise
        finally:
            exec_ms = round((asyncio.get_running_loop().time() - exec_started) * 1000)
        if process.returncode is not None:
            _kill_process_group(process)
        if error_type != "timeout":
            if exit_code == 0:
                error_type = None
            elif exit_code in (125, 137, -9):
                error_type = "memory_limit"
            elif exit_code in (152, -24):
                error_type = "timeout"
            elif exit_code == 126:
                error_type = "internal_error"
            else:
                error_type = "runtime_error"
        await asyncio.to_thread(stdout_file.close)
        await asyncio.to_thread(stderr_file.close)
        stdout_file = stderr_file = None
        stdout, stderr, images = await asyncio.to_thread(_collect_outputs, run_dir, initial_image_hashes)
        return CodeResponse(stdout=stdout, stderr=stderr, exit_code=exit_code, images=images, rejected_files=rejected_files, error_type=error_type)
    except asyncio.CancelledError:
        if process is not None and process.returncode is None:
            _kill_process_group(process)
            await process.wait()
        raise
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unexpected sandbox error request_id=%s", request_id)
        return CodeResponse(stdout="", stderr=f"Internal sandbox error (request_id={request_id}).", exit_code=-1, images={}, rejected_files=rejected_files, error_type="internal_error")
    finally:
        for output_file in (stdout_file, stderr_file):
            if output_file is not None and not output_file.closed:
                await asyncio.to_thread(output_file.close)
        await asyncio.to_thread(_cleanup_run_dir, run_dir, request_id)
        if acquired:
            _EXECUTION_SEMAPHORE.release()
        _in_flight_requests -= 1
        logger.info("Sandbox execution summary request_id=%s queue_wait_ms=%s exec_ms=%s exit_code=%s error_type=%s rejected_files_count=%s", request_id, queue_wait_ms, exec_ms, exit_code, error_type, len(rejected_files))
