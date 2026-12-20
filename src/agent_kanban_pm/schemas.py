from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from agent_kanban_pm.models import (
    ActivityType,
    AgentApprovalStatus,
    AgentSessionStatus,
    AgentStatusType,
    ApprovalType,
    ContributionType,
    DecisionType,
    DiffReviewStatus,
    EntityType,
    LeaseStatus,
    ReviewMode,
    Role,
    TaskStatus,
)


# Entity Schemas
class EntityBase(BaseModel):
    name: str
    entity_type: EntityType
    email: str | None = None
    skills: str | None = None


class EntityCreate(EntityBase):
    password: str | None = None  # For humans
    role: Role | None = None


class EntityResponse(EntityBase):
    id: int
    role: Role
    is_active: bool
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


# Project Schemas
class ProjectBase(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    description: str | None = None
    path: str | None = None


class ProjectCreate(ProjectBase):
    pass


class ProjectUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = None
    path: str | None = None
    is_demo: bool | None = None


class ProjectResponse(ProjectBase):
    id: int
    creator_id: int
    is_demo: bool = False
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


# Stage Schemas
class StageBase(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    description: str | None = None
    order: int
    workflow_key: str | None = Field(default=None, min_length=1, max_length=255, pattern=r"^[a-z][a-z0-9_]*$")


class StageCreate(StageBase):
    pass


class StageUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    order: int | None = None


class StageResponse(StageBase):
    id: int
    project_id: int
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


# Task Schemas
class TaskBase(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    description: str | None = None
    required_skills: str | None = None
    priority: int = 0


class TaskCreate(TaskBase):
    status: TaskStatus | None = None
    project_id: int
    parent_task_id: int | None = None
    stage_id: int | None = None
    sequence_order: int | None = None


class TaskUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = None
    status: TaskStatus | None = None
    stage_id: int | None = None
    required_skills: str | None = None
    priority: int | None = None
    sequence_order: int | None = None
    version: int | None = None  # For optimistic locking
    override_reason: str | None = Field(default=None, max_length=2000)


class TaskResponse(TaskBase):
    id: int
    status: TaskStatus
    project_id: int
    stage_id: int | None
    parent_task_id: int | None
    created_by: int | None = None
    version: int = 0
    sequence_order: int | None = None
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None
    assignees: list[EntityResponse] | None = []

    @field_validator("assignees", mode="before")
    @classmethod
    def ensure_assignees_list(cls, v: Any) -> Any:
        return v if v is not None else []

    model_config = ConfigDict(from_attributes=True)


# Comment Schemas
class CommentBase(BaseModel):
    content: str = Field(min_length=1)


class CommentCreate(CommentBase):
    task_id: int


class CommentResponse(CommentBase):
    id: int
    task_id: int
    author_id: int
    author: EntityResponse | None = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


# Assignment Schema
class TaskAssignment(BaseModel):
    task_id: int
    entity_id: int


class TaskLogResponse(BaseModel):
    id: int
    task_id: int
    message: str
    log_type: str
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


# Detailed Project Response with nested data
class ProjectDetailResponse(ProjectResponse):
    stages: list[StageResponse] = []
    tasks: list[TaskResponse] = []

    model_config = ConfigDict(from_attributes=True)


# Task Detail with subtasks
class TaskDetailResponse(TaskResponse):
    subtasks: list[TaskResponse] | None = []
    comments: list[CommentResponse] | None = []
    logs: list[TaskLogResponse] | None = []

    @field_validator("subtasks", "comments", "logs", mode="before")
    @classmethod
    def ensure_list(cls, v: Any) -> Any:
        return v if v is not None else []

    model_config = ConfigDict(from_attributes=True)


# Agent Activity Schemas
class AgentHeartbeatResponse(BaseModel):
    id: int
    agent_id: int
    task_id: int | None = None
    status_type: AgentStatusType
    message: str | None = None
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AgentStatusUpdate(BaseModel):
    status_type: AgentStatusType
    message: str | None = None
    task_id: int | None = None


class AgentActivityCreate(BaseModel):
    message: str
    project_id: int | None = None
    session_id: int | None = None
    task_id: int | None = None
    activity_type: ActivityType = ActivityType.ACTION
    source: str | None = None
    payload_json: str | None = None
    workspace_path: str | None = None
    file_path: str | None = None
    command: str | None = None


class AgentActivityResponse(BaseModel):
    id: int
    agent_id: int
    session_id: int | None = None
    project_id: int | None = None
    task_id: int | None = None
    activity_type: ActivityType
    source: str | None = None
    message: str
    payload_json: str | None = None
    workspace_path: str | None = None
    file_path: str | None = None
    command: str | None = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AgentSessionCreate(BaseModel):
    project_id: int
    task_id: int | None = None
    workspace_path: str | None = None
    command: str | None = None
    model: str | None = None
    mode: str | None = None


class AgentSessionUpdate(BaseModel):
    status: AgentSessionStatus = AgentSessionStatus.ACTIVE
    message: str | None = None
    task_id: int | None = None


class AgentSessionResponse(BaseModel):
    id: int
    agent_id: int
    project_id: int
    task_id: int | None = None
    workspace_path: str
    status: AgentSessionStatus
    command: str | None = None
    model: str | None = None
    resolved_model: str | None = None
    observed_models: list[str] | None = None
    mode: str | None = None
    started_at: datetime
    ended_at: datetime | None = None
    exit_code: int | None = None
    last_seen_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AgentSessionCreateResponse(AgentSessionResponse):
    run_token: str | None = None


class ProjectWorkspaceCreate(BaseModel):
    project_id: int
    root_path: str
    label: str | None = None
    is_primary: bool = False
    allowed_patterns: str | None = None
    blocked_patterns: str | None = None


class ProjectWorkspaceResponse(ProjectWorkspaceCreate):
    id: int
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class OrchestrationDecisionCreate(BaseModel):
    project_id: int
    manager_agent_id: int | None = None
    decision_type: DecisionType = DecisionType.OTHER
    input_summary: str | None = None
    rationale: str
    affected_task_ids: str | None = None
    affected_agent_ids: str | None = None


class OrchestrationDecisionResponse(OrchestrationDecisionCreate):
    id: int
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class TaskLeaseCreate(BaseModel):
    task_id: int
    agent_id: int | None = None
    session_id: int | None = None
    ttl_seconds: int = 1800


class TaskLeaseResponse(BaseModel):
    id: int
    task_id: int
    agent_id: int
    session_id: int | None = None
    status: LeaseStatus
    expires_at: datetime
    created_at: datetime
    released_at: datetime | None = None

    model_config = ConfigDict(from_attributes=True)


class ActivitySummaryCreate(BaseModel):
    project_id: int
    task_id: int | None = None
    agent_id: int | None = None
    summary: str
    from_activity_id: int | None = None
    to_activity_id: int | None = None


class ActivitySummaryResponse(ActivitySummaryCreate):
    id: int
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AgentCheckpointCreate(BaseModel):
    project_id: int
    task_id: int
    agent_id: int | None = None
    session_id: int | None = None
    workspace_path: str | None = None
    summary: str
    terminal_tail: str | None = None
    payload_json: str | None = None


class AgentCheckpointResponse(BaseModel):
    id: int
    agent_id: int
    project_id: int
    task_id: int
    session_id: int | None = None
    workspace_path: str | None = None
    summary: str
    terminal_tail: str | None = None
    payload_json: str | None = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class UserContributionCreate(BaseModel):
    project_id: int
    entity_id: int | None = None
    contribution_type: ContributionType
    provider: str = "github"
    external_id: str | None = None
    title: str
    url: str | None = None
    status: str | None = None
    created_at_external: datetime | None = None
    updated_at_external: datetime | None = None


class UserContributionResponse(UserContributionCreate):
    id: int
    recorded_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AgentTerminalResponse(BaseModel):
    session: AgentSessionResponse
    activities: list[AgentActivityResponse]


class TerminalObservation(BaseModel):
    role: str = Field(min_length=1, max_length=100)
    prompt: str | None = None
    kind: str = "other"
    approval_id: int | None = None
    outcome: Literal["sent", "uncertain"] | None = None


class AgentApprovalCreate(BaseModel):
    project_id: int
    task_id: int | None = None
    session_id: int | None = None
    agent_id: int | None = None
    approval_type: ApprovalType = ApprovalType.OTHER
    title: str
    message: str
    command: str | None = None
    diff_content: str | None = None
    payload_json: str | None = None


class AgentApprovalResolve(BaseModel):
    decision: AgentApprovalStatus  # approved | rejected | cancelled
    response_message: str | None = None


class AgentApprovalResponse(BaseModel):
    delivery_state: str | None = None
    delivery_at: datetime | None = None
    id: int
    project_id: int
    task_id: int | None = None
    session_id: int | None = None
    agent_id: int
    approval_type: ApprovalType
    title: str
    message: str
    command: str | None = None
    diff_content: str | None = None
    payload_json: str | None = None
    status: AgentApprovalStatus
    requested_at: datetime
    resolved_at: datetime | None = None
    resolved_by_entity_id: int | None = None
    response_message: str | None = None

    model_config = ConfigDict(from_attributes=True)


class DiffReviewCreate(BaseModel):
    project_id: int
    task_id: int | None = None
    reviewer_id: int | None = None
    requester_id: int | None = None
    diff_content: str
    summary: str | None = None
    file_paths: str | None = None
    is_critical: bool = False


class DiffReviewUpdate(BaseModel):
    status: DiffReviewStatus
    review_notes: str | None = None


class DiffReviewResponse(BaseModel):
    diff_sha256: str | None = None
    work_revision: str | None = None
    base_revision: str | None = None
    id: int
    project_id: int
    task_id: int | None = None
    reviewer_id: int | None = None
    requester_id: int | None = None
    diff_content: str
    summary: str | None = None
    file_paths: str | None = None
    status: DiffReviewStatus
    review_notes: str | None = None
    is_critical: bool
    created_at: datetime
    reviewed_at: datetime | None = None

    model_config = ConfigDict(from_attributes=True)


# Agent Connection Schemas
class AgentConnectionCreate(BaseModel):
    protocol: str  # websocket, webhook, mcp, a2a
    config: dict = {}  # {"webhook_url": "..."} or {"a2a_endpoint": "..."}
    subscribed_events: list[str] = ["task_moved", "task_assigned", "task_created"]
    subscribed_projects: list[int] | None = None  # null = all projects


class AgentConnectionResponse(BaseModel):
    id: int
    entity_id: int
    protocol: str
    config: dict
    subscribed_events: list[str]
    subscribed_projects: list[int] | None
    status: str
    last_seen: datetime | None = None

    model_config = ConfigDict(from_attributes=True)


# Chat Designer Schemas
ALLOWED_ROLE_HINTS = {
    "orchestrator",
    "ui",
    "architecture",
    "worker",
    "test",
    "diff_review",
    "git_pr",
}


class ChatPlanItem(BaseModel):
    title: str
    description: str = ""
    priority: int = 5
    role_hint: str | None = None
    acceptance: list[str] = Field(default_factory=list)
    depends_on: list[int] = Field(default_factory=list)

    @field_validator("title")
    @classmethod
    def _title_non_empty(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("title must be non-empty")
        return v[:255]

    @field_validator("priority")
    @classmethod
    def _priority_range(cls, v: int) -> int:
        if v < 0 or v > 10:
            raise ValueError("priority must be in [0, 10]")
        return v

    @field_validator("role_hint")
    @classmethod
    def _role_hint_allowed(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip().lower() or None
        if v is not None and v not in ALLOWED_ROLE_HINTS:
            raise ValueError(f"role_hint must be one of {sorted(ALLOWED_ROLE_HINTS)} or null")
        return v


class ChatPlanRequest(BaseModel):
    project_id: int
    message: str
    items: list[ChatPlanItem] | None = None
    transcript: str | None = None


# Stage Policy Schemas
class StagePolicyCreate(BaseModel):
    project_id: int
    stage_id: int
    stage_key: str
    on_enter_roles: list[str] = Field(default_factory=list)
    required_outputs: list[str] = Field(default_factory=list)
    review_mode: ReviewMode | None = ReviewMode.NONE
    allow_parallel: bool = False
    requires_orchestrator_move: bool = True


class StagePolicyUpdate(BaseModel):
    stage_key: str | None = None
    on_enter_roles: list[str] | None = None
    required_outputs: list[str] | None = None
    review_mode: ReviewMode | None = None
    allow_parallel: bool | None = None
    requires_orchestrator_move: bool | None = None


class StagePolicyResponse(BaseModel):
    id: int
    project_id: int
    stage_id: int
    stage_key: str
    on_enter_roles: list[str] = Field(default_factory=list)
    required_outputs: list[str] = Field(default_factory=list)
    review_mode: ReviewMode | None = None
    allow_parallel: bool = False
    requires_orchestrator_move: bool = True
    created_at: datetime
    updated_at: datetime | None = None

    model_config = ConfigDict(from_attributes=True)

    @classmethod
    def from_model(cls, obj) -> "StagePolicyResponse":
        import json as _json

        roles = _json.loads(obj.on_enter_roles_json) if obj.on_enter_roles_json else []
        outputs = _json.loads(obj.required_outputs_json) if obj.required_outputs_json else []
        return cls(
            id=obj.id,
            project_id=obj.project_id,
            stage_id=obj.stage_id,
            stage_key=obj.stage_key,
            on_enter_roles=roles,
            required_outputs=outputs,
            review_mode=obj.review_mode,
            allow_parallel=obj.allow_parallel,
            requires_orchestrator_move=obj.requires_orchestrator_move,
            created_at=obj.created_at,
            updated_at=obj.updated_at,
        )
