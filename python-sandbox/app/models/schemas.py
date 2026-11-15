from pydantic import BaseModel, Field


class CodeRequest(BaseModel):
    code: str = Field(..., min_length=1, max_length=500_000, description="Python code to execute")
    timeout: int = Field(default=5, ge=1, le=60, description="Execution timeout in CPU seconds (1-60)")
    memory_limit_mb: int = Field(default=256, ge=64, le=2048, description="Virtual memory limit in MB (64-2048)")
    files: dict[str, str] = Field(default_factory=dict, description="filename -> base64-encoded file content")


class CodeResponse(BaseModel):
    stdout: str
    stderr: str
    exit_code: int
    images: dict[str, str] = Field(default_factory=dict)  # filename -> base64-encoded image data URL


