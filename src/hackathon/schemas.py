from enum import Enum

from pydantic import BaseModel, Field


class Severity(str, Enum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class Category(str, Enum):
    BUG = "bug"
    SECURITY = "security"
    PERFORMANCE = "performance"
    CODE_QUALITY = "code_quality"


class Finding(BaseModel):
    file_path: str
    line_number: int = Field(gt=0)
    severity: Severity
    category: Category
    description: str
    suggestion: str


class ReviewResult(BaseModel):
    findings: list[Finding]
