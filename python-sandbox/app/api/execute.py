import os
import sys
import signal
import shutil
import base64
import hashlib
import asyncio
import tempfile
from fastapi import APIRouter
from models.schemas import CodeRequest, CodeResponse

router = APIRouter()

RUNNER_SCRIPT_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "runner.py")
)
EPHEMERIS_DIR = "/app"
EPHEMERIS_FILES = ("de421.bsp", "de440.bsp")

RESERVED_FILENAMES = {
    "user_code.py",
    "runner.py",
    "stdout.log",
    "stderr.log",
    ".matplotlib",
}

MAX_OUTPUT_LENGTH = 100_000
MAX_INPUT_FILES = 50
MAX_INPUT_TOTAL_BYTES = 32 * 1024 * 1024  # 32 MB total input files
MAX_IMAGE_FILE_BYTES = 16 * 1024 * 1024   # 16 MB per output image
MAX_TOTAL_IMAGES_BYTES = 32 * 1024 * 1024 # 32 MB total output images

IMG_EXTENSIONS = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
}

MAX_CONCURRENT_EXECUTIONS = int(os.environ.get("MAX_CONCURRENT_EXECUTIONS", "4"))
_EXECUTION_SEMAPHORE = asyncio.Semaphore(MAX_CONCURRENT_EXECUTIONS)


def _build_sandbox_env(run_dir: str) -> dict[str, str]:
    """Construct a sanitized environment for the child process without leaking server env vars."""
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
        # Single-thread BLAS/OpenMP to prevent virtual memory bloat and thread contention
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
        "VECLIB_MAXIMUM_THREADS": "1",
        "NUMEXPR_NUM_THREADS": "1",
        "MALLOC_ARENA_MAX": "2",
    }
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


@router.post("/execute", response_model=CodeResponse)
async def execute_code(request: CodeRequest):
    temp_parent = "/tmp" if os.path.exists("/tmp") and os.access("/tmp", os.W_OK) else None
    run_dir = tempfile.mkdtemp(dir=temp_parent, prefix="run-")
    os.chmod(run_dir, 0o700)

    code_file_path = os.path.join(run_dir, "user_code.py")
    stdout_file_path = os.path.join(run_dir, "stdout.log")
    stderr_file_path = os.path.join(run_dir, "stderr.log")

    stdout_file = None
    stderr_file = None
    initial_image_hashes: dict[str, bytes] = {}

    try:
        if request.files:
            if len(request.files) > MAX_INPUT_FILES:
                return CodeResponse(
                    stdout="",
                    stderr=f"Too many input files (max {MAX_INPUT_FILES}).",
                    exit_code=1,
                    images={},
                )

            total_input_bytes = 0
            for filename, b64_content in request.files.items():
                clean_filename = os.path.basename(filename)
                if (
                    not clean_filename
                    or clean_filename in (".", "..")
                    or clean_filename in RESERVED_FILENAMES
                ):
                    continue
                file_path = os.path.join(run_dir, clean_filename)
                try:
                    if "," in b64_content:
                        b64_content = b64_content.split(",", 1)[1]
                    file_data = base64.b64decode(b64_content)
                    total_input_bytes += len(file_data)
                    if total_input_bytes > MAX_INPUT_TOTAL_BYTES:
                        return CodeResponse(
                            stdout="",
                            stderr=f"Total input files size exceeds limit ({MAX_INPUT_TOTAL_BYTES // (1024 * 1024)} MB).",
                            exit_code=1,
                            images={},
                        )
                    with open(file_path, "wb") as f:
                        f.write(file_data)

                    ext = os.path.splitext(clean_filename)[1].lower()
                    if ext in IMG_EXTENSIONS:
                        initial_image_hashes[clean_filename] = hashlib.sha256(file_data).digest()
                except Exception:
                    pass

        _link_ephemeris_files(run_dir)

        with open(code_file_path, "w", encoding="utf-8") as f:
            f.write(request.code)

        stdout_file = open(stdout_file_path, "w+", encoding="utf-8")
        stderr_file = open(stderr_file_path, "w+", encoding="utf-8")

        env = _build_sandbox_env(run_dir)

        async with _EXECUTION_SEMAPHORE:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                RUNNER_SCRIPT_PATH,
                code_file_path,
                str(request.timeout),
                str(request.memory_limit_mb),
                stdout=stdout_file,
                stderr=stderr_file,
                cwd=run_dir,
                env=env,
                start_new_session=(os.name != "nt"),
            )

            try:
                await asyncio.wait_for(process.wait(), timeout=request.timeout + 1)
                exit_code = process.returncode if process.returncode is not None else -1
            except asyncio.TimeoutError:
                _kill_process_group(process)
                await process.wait()
                exit_code = 137  # Standard exit code for SIGKILL
                stderr_file.write("\nExecution timed out (Wall-clock limit reached).")
                stderr_file.flush()
            finally:
                # Reap any lingering background child processes in the process group
                _kill_process_group(process)

        stdout_file.close()
        stderr_file.close()

        stdout = _read_limited_output(stdout_file_path)
        stderr = _read_limited_output(stderr_file_path)

        images = {}
        total_image_bytes = 0
        if os.path.exists(run_dir):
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
                    # Skip unmodified input images passed via request.files
                    if (
                        filename in initial_image_hashes
                        and hashlib.sha256(img_data).digest() == initial_image_hashes[filename]
                    ):
                        continue
                    total_image_bytes += len(img_data)
                    base64_data = base64.b64encode(img_data).decode("utf-8")
                    mime_type = IMG_EXTENSIONS[ext]
                    images[filename] = f"data:{mime_type};base64,{base64_data}"
                except Exception:
                    pass

        return CodeResponse(stdout=stdout, stderr=stderr, exit_code=exit_code, images=images)

    except Exception as e:
        return CodeResponse(stdout="", stderr=str(e), exit_code=-1, images={})

    finally:
        if stdout_file is not None and not stdout_file.closed:
            stdout_file.close()
        if stderr_file is not None and not stderr_file.closed:
            stderr_file.close()
        if os.path.exists(run_dir):
            shutil.rmtree(run_dir, ignore_errors=True)
