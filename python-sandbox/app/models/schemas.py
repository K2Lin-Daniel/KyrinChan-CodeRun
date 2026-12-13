from pydantic import BaseModel, Field, field_validator

MAX_INPUT_FILES = 50
MAX_FILENAME_LENGTH = 128
MAX_INPUT_TOTAL_BYTES = 32 * 1024 * 1024
MAX_TOTAL_BASE64_CHARS = (MAX_INPUT_TOTAL_BYTES * 4) // 3 + 4096


class CodeRequest(BaseModel):
    code: str = Field(..., min_length=1, max_length=500_000, description="Python code to execute")
    timeout: int = Field(default=5, ge=1, le=60, description="Execution timeout in CPU seconds (1-60)")
    memory_limit_mb: int = Field(default=256, ge=64, le=1024, description="Virtual memory limit in MB (64-1024)")
    files: dict[str, str] = Field(default_factory=dict, description="filename -> base64-encoded file content")

    @field_validator("files")
    @classmethod
    def validate_files(cls, files: dict[str, str]) -> dict[str, str]:
        if len(files) > MAX_INPUT_FILES:
            raise ValueError(f"At most {MAX_INPUT_FILES} input files are allowed")
        total_chars = 0
        for filename, value in files.items():
            if not filename or len(filename) > MAX_FILENAME_LENGTH:
                raise ValueError("Input filenames must be non-empty and at most 128 characters")
            if not isinstance(value, str):
                raise ValueError("Input file contents must be strings")
            payload = value.split(",", 1)[1] if value.startswith("data:") and ";base64," in value else value
            total_chars += len(payload)
        if total_chars > MAX_TOTAL_BASE64_CHARS:
            raise ValueError("Total encoded input files exceed the size limit")
        return files


class CodeResponse(BaseModel):
    stdout: str
    stderr: str
    exit_code: int
    images: dict[str, str] = Field(default_factory=dict)  # filename -> base64-encoded image data URL
    error_type: str | None = Field(default=None)
    rejected_files: dict[str, str] = Field(default_factory=dict)


