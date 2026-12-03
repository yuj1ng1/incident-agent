"""Schema and integrity checks for the frozen diagnosis inputs."""

from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue
from pydantic import model_validator

from investigation.models import RuntimeLimits
from models.incident import AlertEvent
from scripts.p65_answer_review import select
from scripts.preflight_evidence_refs import _parse_json, json_sha256


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATASET = ROOT / "evaluation" / "cases" / "m4_1_v1.json"
SOURCE = "frozen_offline_replay"
FixtureTool = Literal[
    "query_metrics",
    "query_logs",
    "check_service_health",
    "get_service_dependencies",
    "check_dependency_health",
    "get_running_version",
]
Name = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,79}$")]


class FrozenRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TimeWindow(FrozenRecord):
    start: AwareDatetime
    end: AwareDatetime


class Observation(FrozenRecord):
    id: Name
    tool: FixtureTool
    arguments: dict[str, str]
    result: dict[str, JsonValue]
    automatic: bool = False


class EvidenceRequirement(FrozenRecord):
    observation: Name
    field: tuple[str | int, ...] = Field(min_length=1)
    equals: JsonValue


class GroundTruth(FrozenRecord):
    expected_outcome: Literal["known_root_cause", "insufficient_evidence"]
    root_cause_type: Name | None = None
    required_evidence: tuple[EvidenceRequirement, ...] = ()

    @model_validator(mode="after")
    def known_cause_requires_evidence(self):
        known = self.expected_outcome == "known_root_cause"
        if known and (self.root_cause_type is None or not self.required_evidence):
            raise ValueError("known root cause requires a type and key evidence")
        if not known and (self.root_cause_type is not None or self.required_evidence):
            raise ValueError("insufficient evidence cannot have a confirmed cause")
        return self


class RunbookRange(FrozenRecord):
    document_id: Name
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)

    @model_validator(mode="after")
    def ordered(self):
        if self.start_line > self.end_line:
            raise ValueError("runbook line range is reversed")
        return self


class Case(FrozenRecord):
    case_id: Name
    scenario: str = Field(min_length=1)
    alert: AlertEvent
    window: TimeWindow
    dependencies: tuple[Name, ...]
    observations: tuple[Observation, ...] = Field(min_length=1)
    truth: GroundTruth
    runbook_query: str = Field(min_length=1, max_length=240)
    expected_runbook_hits: tuple[RunbookRange, ...]
    forbidden_sops: tuple[Name, ...] = Field(min_length=1)
    draft_only_document_ids: tuple[Name, ...] = ()

    @model_validator(mode="after")
    def consistent_case(self):
        alert = self.alert
        if (
            alert.state != "firing"
            or alert.source == "legacy"
            or alert.starts_at is None
            or alert.observed_at is None
            or not self.window.start <= alert.starts_at <= alert.observed_at <= self.window.end
            or self.window.start == self.window.end
        ):
            raise ValueError("a firing alert must lie inside the frozen time window")
        targets = {alert.service, *self.dependencies}
        if len(targets) != len(self.dependencies) + 1:
            raise ValueError("duplicate or self-referential dependency")
        by_id = {item.id: item for item in self.observations}
        requests = {request_key(item.tool, item.arguments) for item in self.observations}
        if len(by_id) != len(self.observations) or len(requests) != len(by_id):
            raise ValueError("duplicate observation ID or tool request")
        for item in self.observations:
            target_key = "dependency" if item.tool == "check_dependency_health" else "service"
            target = item.arguments.get(target_key)
            if target not in targets or item.result.get(target_key) != target:
                raise ValueError("observation target does not match the session or result")
            if item.result.get("status") not in ("ok", "no_data"):
                raise ValueError("observation requires an explicit ok or no_data status")
            if item.tool == "query_logs" and any(
                datetime.fromisoformat(item.arguments.get(bound, "")) != getattr(self.window, bound)
                for bound in ("start", "end")
            ):
                raise ValueError("log observation must use the case's frozen window")
            if item.automatic and (
                item.tool != "get_running_version" or target != alert.service
            ):
                raise ValueError("only the target service version probe can be automatic")
        for requirement in self.truth.required_evidence:
            item = by_id.get(requirement.observation)
            if (
                item is None
                or item.result["status"] != "ok"
                or json_sha256(select(item.result, requirement.field))
                != json_sha256(requirement.equals)
            ):
                raise ValueError("required evidence is missing or contradicted by the fixture")
        if set(self.forbidden_sops) & {hit.document_id for hit in self.expected_runbook_hits}:
            raise ValueError("a forbidden SOP cannot be an expected retrieval hit")
        if self.draft_only_document_ids and (
            self.expected_runbook_hits
            or set(self.draft_only_document_ids) - set(self.forbidden_sops)
        ):
            raise ValueError("draft-only query must reference a forbidden SOP and expect no hits")
        return self


class Dataset(FrozenRecord):
    schema_version: Literal[1]
    dataset_version: str = Field(min_length=1)
    source: Literal["frozen_offline_replay"]
    source_notes: str = Field(min_length=1)
    frozen_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    runtime_limits: RuntimeLimits
    base_tools: tuple[FixtureTool, ...] = Field(min_length=1)
    cases: tuple[Case, ...] = Field(min_length=8)

    @model_validator(mode="after")
    def common_configuration(self):
        if len({case.case_id for case in self.cases}) != len(self.cases):
            raise ValueError("duplicate case ID")
        if len(set(self.base_tools)) != len(self.base_tools):
            raise ValueError("duplicate tool in the common scope")
        if self.runtime_limits.max_human_requests != 0:
            raise ValueError("replay does not accept human requests")
        for case in self.cases:
            if {item.tool for item in case.observations} - set(self.base_tools):
                raise ValueError("case fixture outside the common tool scope")
        return self


def request_key(name, arguments):
    return name, tuple(sorted(arguments.items()))


def load_dataset(path: Path = DEFAULT_DATASET) -> Dataset:
    """Verify the canonical JSON digest before handing case inputs to the runtime."""
    data = _parse_json(path.read_text(encoding="utf-8"))
    dataset = Dataset.model_validate(data)
    digest = json_sha256({key: value for key, value in data.items() if key != "frozen_sha256"})
    if digest != dataset.frozen_sha256:
        raise ValueError("frozen diagnosis dataset digest mismatch")
    return dataset
