import uuid
from dataclasses import dataclass, field
from typing import Optional
from enum import Enum


class PipelineState(Enum):
    TRIGGERED   = "triggered"
    ANALYSING   = "analysing"
    FIXING      = "fixing"
    VALIDATING  = "validating"
    COMMITTING  = "committing"
    DONE        = "done"
    FAILED      = "failed"


class TriggerType(Enum):
    USER_PROMPT = "user_prompt"
    FILE_WATCH  = "file_watch"


class IssueType(Enum):
    BUG        = "bug"
    COMPLEXITY = "complexity"
    BOTH       = "both"


@dataclass
class IssueReport:
    goal: str
    description: str
    issue_type: IssueType
    entities_involved: list
    affected_file: str
    line_start: int
    line_end: int
    complexity_before: Optional[str] = None


@dataclass
class ValidationResult:
    passed: bool
    sandbox_output: str
    error_message: Optional[str] = None
    tests_run: int = 0
    tests_passed: int = 0


@dataclass
class AgentState:
    trigger_type: TriggerType
    trigger_file: str
    user_prompt: Optional[str] = None
    # functions whose semantic body changed in this save (None = not known,
    # e.g. a user prompt or a full scan — analyse the whole file)
    changed_entities: Optional[list] = None
    issue_report: Optional[IssueReport] = None
    fix: Optional[str] = None
    complexity_after: Optional[str] = None
    validation_result: Optional[ValidationResult] = None
    retry_count: int = 0
    state: PipelineState = PipelineState.TRIGGERED
    # who caused this run: the repo's git user.email for watch triggers, the
    # X-Actor header for API calls; never empty
    triggered_by: Optional[str] = "unknown"
    # content hash of the file the Architect read; approval refuses if the
    # file on disk no longer matches it
    base_hash: Optional[str] = None
    # id in proposed_fixes when the fix was queued for review
    proposal_id: Optional[int] = None
    # groups this run's rows in stage_timings
    run_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    # set when the run failed on an LLM provider error (auth, rate limit, network)
    error: Optional[str] = None

    def __post_init__(self):
        self.triggered_by = (self.triggered_by or "").strip() or "unknown"
