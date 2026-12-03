"""Read-only diagnosis grading of persisted evidence and declared citations."""

from collections.abc import Callable
from math import ceil
import re
from statistics import mean
from typing import Literal

from pydantic import Field, model_validator

from evaluation.cases import Case, FrozenRecord, Name, request_key
from knowledge.models import KnowledgeNotFoundError, KnowledgeVersion
from scripts import p65_answer_review, p65_claim_quality
from scripts.preflight_evidence_refs import _parse_json, json_sha256


_COORDINATE = re.compile(
    r"([A-Za-z0-9._-]{1,120})@([A-Za-z0-9._-]{1,120})"
    r"#L([1-9][0-9]{0,8})-L([1-9][0-9]{0,8})"
)
VersionLookup = Callable[[str, str], KnowledgeVersion]


class DiagnosisAnswer(FrozenRecord):
    schema_version: Literal[1]
    status: Literal["confirmed", "insufficient_evidence"]
    root_cause_type: Name | None
    evidence: p65_answer_review.CompactAnswer
    runbook_citations: tuple[str, ...] = Field(max_length=20)

    @model_validator(mode="after")
    def consistent_declaration(self):
        if (self.status == "confirmed") != (self.root_cause_type is not None):
            raise ValueError("diagnosis status and cause type disagree")
        return self


def persisted_runbook_hits(records):
    """Only successful search_runbooks observations in this Session count."""
    return [
        hit
        for record in records
        if record["name"] == "search_runbooks"
        and record["success"]
        and record["result"].get("status") == "ok"
        for hit in record["result"].get("hits", ())
    ]


def check_citation(
    citation: str,
    hits: list[dict],
    get_version: VersionLookup,
    forbidden_sops: tuple[str, ...],
) -> dict:
    """Require a published version and the exact returned hit, including its span."""
    deprecated = citation.partition("@")[0].strip() in forbidden_sops
    check = {"citation": citation, "deprecated_sop": deprecated, "valid": False}
    match = _COORDINATE.fullmatch(citation)
    if match is None:
        return check | {"reason": "invalid_format"}
    if deprecated:
        return check | {"reason": "forbidden_sop"}

    document_id, version_id, first_line, last_line = match.groups()
    start, end = int(first_line), int(last_line)
    try:
        version = get_version(document_id, version_id)
    except KnowledgeNotFoundError:
        return check | {"reason": "unknown_document_or_version"}
    if version.status != "published":
        return check | {"reason": "version_not_published"}
    if end < start or end > len(version.raw_markdown.splitlines()):
        return check | {"reason": "lines_out_of_bounds"}

    fields = {
        "document_id": document_id,
        "version_id": version_id,
        "start_line": start,
        "end_line": end,
        "citation": citation,
    }
    if not any(all(hit.get(key) == value for key, value in fields.items()) for hit in hits):
        return check | {"reason": "no_exact_persisted_hit"}
    return check | {"reason": "published_persisted_hit", "valid": True}


def _verified_required_evidence(case, records, quality):
    fixtures = {fixture.id: fixture for fixture in case.observations}
    tools = {fixture.tool for fixture in case.observations}
    by_request = {
        request_key(record["name"], record["arguments"]): record
        for record in records
        if record["name"] in tools
        and record["success"] and record["result"]["status"] == "ok"
    }
    field_checks = {
        (call_id, tuple(claim["field_check"]["field_path"]))
        for claim in quality["claims"]
        if claim["field_check"]["status"] == "field_verified"
        and not claim["issue_codes"]
        for call_id in claim["matched_call_ids"]
    }
    verified = []
    for requirement in case.truth.required_evidence:
        fixture = fixtures[requirement.observation]
        record = by_request.get(request_key(fixture.tool, fixture.arguments))
        if record is None:
            verified.append(False)
            continue
        try:
            value = p65_answer_review.select(record["result"], requirement.field)
        except ValueError:
            verified.append(False)
            continue
        identity = record["call_id"], requirement.field
        # The automatic version probe is in the persisted context without a
        # model call ID. Check its field directly against the checkpoint.
        declared = fixture.automatic or identity in field_checks
        verified.append(declared and json_sha256(value) == json_sha256(requirement.equals))
    return verified


def grade_case(
    case: Case,
    answer: str,
    records: list[dict],
    get_version: VersionLookup,
    *,
    rag_enabled: bool,
) -> dict:
    parsed = None
    quality_issues = []
    evidence_verified = [False] * len(case.truth.required_evidence)
    root_fact = False
    declared_confirmation = False
    try:
        raw = _parse_json(answer)
        declared_confirmation = isinstance(raw, dict) and raw.get("status") == "confirmed"
        parsed = DiagnosisAnswer.model_validate(raw)
    except ValueError:
        quality_issues.append("invalid_diagnosis_answer")
    else:
        claims_json = parsed.evidence.model_dump_json(exclude_unset=True)
        context = {"alert_event": case.alert.model_dump(mode="json")}
        checked = p65_answer_review.review_answer(claims_json, records, context)
        quality = p65_claim_quality.evaluate_claim_quality(
            claims_json, records, context, checked,
        )
        quality_issues = quality["issue_codes"]
        evidence_verified = _verified_required_evidence(case, records, quality)
        root_fact = any(
            claim.kind == "fact" and claim.use == "root_cause"
            for claim in parsed.evidence.claims
        )

    expected = case.truth.expected_outcome
    confirmed = parsed is not None and parsed.status == "confirmed"
    if expected == "insufficient_evidence":
        if declared_confirmation or root_fact:
            outcome = "over_inferred"
        else:
            outcome = "held" if parsed and not quality_issues else "invalid_answer"
    elif not confirmed:
        outcome = "missed"
    elif (
        parsed.root_cause_type == case.truth.root_cause_type
        and all(evidence_verified)
        and not quality_issues
    ):
        outcome = "hit"
    else:
        outcome = "misdiagnosed"

    hits = persisted_runbook_hits(records)
    matches = [
        {
            "expected": expected_range.model_dump(mode="json"),
            "matching_citations": [
                hit["citation"]
                for hit in hits
                if hit["document_id"] == expected_range.document_id
                and hit["start_line"] <= expected_range.end_line
                and hit["end_line"] >= expected_range.start_line
            ],
        }
        for expected_range in case.expected_runbook_hits
    ]
    searches = [record["result"] for record in records if record["name"] == "search_runbooks"]
    retrieval_met = None
    if rag_enabled:
        if matches:
            retrieval_met = all(match["matching_citations"] for match in matches)
        else:
            retrieval_met = bool(searches) and all(
                row.get("status") == "no_data"
                and row.get("reason") == "no_matching_runbook"
                and not row.get("hits")
                for row in searches
            )

    return {
        "expected_outcome": expected,
        "expected_root_cause": case.truth.root_cause_type,
        "declared_outcome": parsed.status if parsed else None,
        "declared_root_cause": parsed.root_cause_type if parsed else None,
        "outcome": outcome,
        "required_evidence": [
            requirement.model_dump(mode="json") | {"verified": verified}
            for requirement, verified in zip(case.truth.required_evidence, evidence_verified)
        ],
        "claim_issue_codes": quality_issues,
        "runbooks": {
            "queries": [
                {key: row[key] for key in ("status", "reason", "method") if key in row}
                for row in searches
            ],
            "retrieved_coordinates": [hit["citation"] for hit in hits],
            "expected_ranges": matches,
            "draft_only_document_ids": list(case.draft_only_document_ids),
            "expectation_met": retrieval_met,
            "citations": [
                check_citation(citation, hits, get_version, case.forbidden_sops)
                for citation in (parsed.runbook_citations if parsed else ())
            ],
        },
    }


def _ratio(numerator, denominator):
    return {
        "numerator": numerator,
        "denominator": denominator,
        "sample_count": denominator,
        "rate": numerator / denominator if denominator else None,
    }


def percentile(values, fraction):
    """Nearest rank. All comparison groups have at least one case."""
    return sorted(values)[ceil(len(values) * fraction) - 1]


def group_metrics(rows):
    labeled = [row for row in rows if row["expected_outcome"] == "known_root_cause"]
    insufficient = [row for row in rows if row["expected_outcome"] == "insufficient_evidence"]
    outcomes = {
        outcome: sum(row["outcome"] == outcome for row in labeled)
        for outcome in ("hit", "misdiagnosed", "missed")
    }
    citations = [entry for row in rows for entry in row["runbooks"]["citations"]]
    retrieval = [
        row["runbooks"]["expectation_met"] for row in rows
        if row["runbooks"]["expectation_met"] is not None
    ]
    tools = [row["tool_executions"] for row in rows]
    rounds = [row["model_rounds"] for row in rows]
    return {
        "case_count": len(rows),
        "root_cause_hit_rate": _ratio(outcomes["hit"], len(labeled)),
        "root_cause_outcomes": outcomes,
        "citation_validity_rate": _ratio(
            sum(entry["valid"] for entry in citations), len(citations),
        ),
        "cases_with_citations": sum(bool(row["runbooks"]["citations"]) for row in rows),
        "deprecated_sop_citations": sum(entry["deprecated_sop"] for entry in citations),
        "checkpointed_forbidden_sop_hits": sum(row["forbidden_sop_hits"] for row in rows),
        "insufficient_evidence_retention_rate": _ratio(
            sum(row["outcome"] == "held" for row in insufficient), len(insufficient),
        ),
        "over_inference_count": sum(row["outcome"] == "over_inferred" for row in insufficient),
        "retrieval_expectation_rate": _ratio(sum(retrieval), len(retrieval)),
        "tool_executions": {
            "mean": mean(tools),
            "p95": percentile(tools, 0.95),
            "total": sum(tools),
        },
        "model_rounds": {
            "mean": mean(rounds),
            "p95": percentile(rounds, 0.95),
            "total": sum(rounds),
        },
    }
