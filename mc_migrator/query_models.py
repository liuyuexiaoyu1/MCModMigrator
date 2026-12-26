from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional, Protocol


APPROVAL_WARNING = "所选模组可能存在身份差异或版本兼容性问题，安装后不保证整合包能够正常运行。"


class QueryCompletionState(str, Enum):
    COMPLETED_MATCHED = "completed_matched"
    EXHAUSTED_NOT_FOUND = "exhausted_not_found"
    PARTIAL_SOURCE_FAILED = "partial_source_failed"
    BUDGET_LIMITED = "budget_limited"
    UNATTEMPTED_CHANNELS = "unattempted_channels"


class ProviderUnavailableError(RuntimeError):
    """Raised when an external platform is unreachable, rate-limited, or unauthorized."""

    def __init__(self, platform: str, detail: str, *, circuit_break: bool = False):
        super().__init__(detail)
        self.platform = platform
        self.detail = detail
        self.circuit_break = circuit_break


class IdentityLevel(str, Enum):
    VERIFIED = "verified"
    PROBABLE = "probable"
    UNCERTAIN = "uncertain"
    REJECTED = "rejected"


class CompatStatus(str, Enum):
    COMPATIBLE_EXACT = "compatible_exact"
    COMPATIBLE_RELAXED = "compatible_relaxed"
    COMPATIBILITY_UNKNOWN = "compatibility_unknown"
    INCOMPATIBLE = "incompatible"


class ProviderStatus(str, Enum):
    MATCHED = "matched"
    PROJECT_NOT_FOUND = "project_not_found"
    IDENTITY_UNCERTAIN = "identity_uncertain"
    IDENTITY_REJECTED_FORK = "identity_rejected_fork"
    VERSION_NOT_FOUND = "version_not_found"
    LOADER_INCOMPATIBLE = "loader_incompatible"
    COMPATIBILITY_UNKNOWN = "compatibility_unknown"
    BUDGET_EXHAUSTED = "budget_exhausted"
    SOURCE_UNAVAILABLE = "source_unavailable"


class DecisionAction(str, Enum):
    AUTO_ACCEPT = "auto_accept"
    NEED_CONFIRM = "need_confirm"
    UNRESOLVED = "unresolved"


class MigrationItemStatus(str, Enum):
    SUCCESS = "success"
    INSTALLED_DEPS_PENDING = "installed_deps_pending"
    SKIPPED_UNPARSEABLE = "skipped_unparseable"
    SKIPPED_LIBRARY = "skipped_library"
    DUPLICATE_MERGED = "duplicate_merged"
    PENDING_APPROVAL = "pending_approval"
    USER_REJECTED = "user_rejected"
    CANCELLED = "cancelled"
    CANCELLED_NOT_STARTED = "cancelled_not_started"
    PROJECT_NOT_FOUND = "project_not_found"
    IDENTITY_UNCERTAIN = "identity_uncertain"
    IDENTITY_REJECTED_FORK = "identity_rejected_fork"
    VERSION_NOT_FOUND = "version_not_found"
    LOADER_INCOMPATIBLE = "loader_incompatible"
    COMPATIBILITY_UNKNOWN = "compatibility_unknown"
    BUDGET_EXHAUSTED = "budget_exhausted"
    SOURCE_UNAVAILABLE = "source_unavailable"
    DOWNLOAD_FAILED = "download_failed"
    INSTALL_FAILED = "install_failed"
    DEPENDENCY_MISSING = "dependency_missing"


@dataclass
class LocalMod:
    jar_path: str
    filename: str
    meta: dict[str, Any]
    sha1: str
    sha512: Optional[str] = None
    cf_fingerprint: Optional[int] = None
    is_wrapper: bool = False
    nested_rep: Optional[dict[str, Any]] = None


@dataclass
class ProjectHint:
    platform: str
    identifier: str
    source: str
    evidence: str = ""
    confidence_hint: float = 0.0


@dataclass
class ProjectIdentity:
    platform: str
    project_id: str
    slug: str = ""
    title: str = ""
    project_url: str = ""
    source_url: str = ""
    authors: list[str] = field(default_factory=list)
    level: IdentityLevel = IdentityLevel.UNCERTAIN
    confidence: float = 0.0
    corroborated: bool = False
    repo_conflict: bool = False
    evidences: list[str] = field(default_factory=list)
    from_nested: bool = False
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def canonical_key(self) -> str:
        return f"{self.platform}:{self.project_id}"


@dataclass
class ArtifactDependency:
    platform: str
    project_id: Optional[str]
    version_id: Optional[str] = None
    required: bool = True


@dataclass
class ReleaseArtifact:
    platform: str
    project_id: str
    release_id: str
    version_number: str
    filename: str
    download_url: str
    game_versions: list[str] = field(default_factory=list)
    loaders: list[str] = field(default_factory=list)
    hashes: dict[str, str] = field(default_factory=dict)
    file_size: int = 0
    published_at: str = ""
    release_type: str = "release"
    dependencies: list[ArtifactDependency] = field(default_factory=list)
    download_headers: dict[str, str] = field(default_factory=dict)
    compat_status: CompatStatus = CompatStatus.COMPATIBILITY_UNKNOWN
    compat_note: str = ""
    staged_path: Optional[str] = None
    probe_meta: Optional[dict[str, Any]] = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class RejectedCandidate:
    platform: str
    project_id: str = ""
    release_id: str = ""
    filename: str = ""
    reason: str = ""
    status: ProviderStatus = ProviderStatus.IDENTITY_UNCERTAIN


@dataclass
class ProviderAttempt:
    platform: str
    status: ProviderStatus
    identity: Optional[ProjectIdentity] = None
    artifact: Optional[ReleaseArtifact] = None
    discovered_projects: list[ProjectIdentity] = field(default_factory=list)
    discovered_releases: list[ReleaseArtifact] = field(default_factory=list)
    rejected_candidates: list[RejectedCandidate] = field(default_factory=list)
    reason: str = ""
    error_detail: str = ""
    probed_count: int = 0
    remaining_candidates: int = 0
    budget_exhausted: bool = False


@dataclass
class MatchResult:
    action: DecisionAction
    final_status: MigrationItemStatus
    identity: Optional[ProjectIdentity] = None
    artifact: Optional[ReleaseArtifact] = None
    reason: str = ""
    warnings: list[str] = field(default_factory=list)
    attempts: list[ProviderAttempt] = field(default_factory=list)
    attempted_platforms: list[str] = field(default_factory=list)
    unattempted_platforms: dict[str, str] = field(default_factory=dict)
    discovered_projects: list[ProjectIdentity] = field(default_factory=list)
    discovered_releases: list[ReleaseArtifact] = field(default_factory=list)
    rejected_candidates: list[RejectedCandidate] = field(default_factory=list)
    unavailable_platforms: dict[str, str] = field(default_factory=dict)
    budget_exhausted: bool = False
    exhausted: bool = True
    completion_state: QueryCompletionState = QueryCompletionState.EXHAUSTED_NOT_FOUND
    approval_category: str = ""
    probe_summary: dict[str, Any] = field(default_factory=dict)
    fallback_candidates: list[tuple[ProjectIdentity, ReleaseArtifact]] = field(default_factory=list)


@dataclass
class PendingApprovalItem:
    """A concrete candidate deferred to centralized batch approval (bound to exact identity+artifact)."""
    source_filename: str
    local_mod: LocalMod
    match_result: MatchResult
    identity: ProjectIdentity
    artifact: ReleaseArtifact
    category: str  # "fork" | "version_mismatch" | "identity_uncertain" | "compatibility_unknown"
    reason: str
    warnings: list[str] = field(default_factory=list)
    kind: str = "mod"  # "mod" | "dep" | "pin" | "conflict"


@dataclass
class UnprocessedItem:
    """Structured record for any mod not auto-migrated or left unapproved (future selective retry)."""
    source_filename: str
    meta: Optional[dict[str, Any]]
    category: str  # "not_found" | "fork" | "version_mismatch" | "query_incomplete" | "identity_uncertain" | "verification_failed" | "dependency_missing" | "user_deferred"
    reason: str
    status: MigrationItemStatus
    completion_state: QueryCompletionState = QueryCompletionState.EXHAUSTED_NOT_FOUND
    match_result: Optional[MatchResult] = None
    candidate_key: str = ""
    candidate_filename: str = ""


class ArtifactProvider(Protocol):
    name: str

    def is_available(self, ctx: Any) -> bool:
        ...

    def lookup_by_hash(self, local_mod: LocalMod, ctx: Any) -> Optional[ProjectIdentity]:
        ...

    def search_candidates(self, local_mod: LocalMod, target_mc: str, target_loader: str,
                          ctx: Any) -> list[ProjectIdentity]:
        ...

    def list_releases(self, identity: ProjectIdentity, target_mc: str, target_loader: str,
                      ctx: Any) -> list[ReleaseArtifact]:
        ...

    def get_project_links(self, identity: ProjectIdentity, ctx: Any) -> dict[str, str]:
        ...


class ProjectLocator(Protocol):
    name: str

    def locate(self, local_mod: LocalMod, ctx: Any) -> list[ProjectHint]:
        ...
