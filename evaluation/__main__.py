"""Run M4.1 diagnosis comparisons locally against an isolated MySQL 8.4 schema."""

import argparse
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from evaluation import PROFILES


def _live_admission(args, parser):
    per_call_input = args.max_request_input_tokens
    per_call_output = args.max_request_output_tokens
    total = args.max_total_tokens
    calls = args.max_real_requests
    caps = (per_call_input, per_call_output, total, calls)
    if not args.allow_real_model:
        if any(cap is not None for cap in caps):
            parser.error("real model budget flags require --allow-real-model")
        return
    if any(cap is None or cap <= 0 for cap in caps):
        parser.error(
            "--allow-real-model requires positive per-request input/output, "
            "total token and total request caps"
        )
    if per_call_input + per_call_output > total:
        parser.error("the sum of per-request token caps cannot exceed the total cap")
    parser.error("real model mode is reserved for a future budget-enforcing provider")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="new summary JSON file")
    parser.add_argument(
        "--profile", choices=tuple(PROFILES), action="append",
        help="repeat to compare prompt variants over both RAG arms (default: default)",
    )
    parser.add_argument("--dataset", type=Path, help="frozen diagnosis dataset JSON")
    parser.add_argument(
        "--compare", type=Path,
        help="verify the v1 digests and compare replay content excluding Git and timings",
    )
    parser.add_argument(
        "--allow-real-model", action="store_true",
        help="reserved opt-in; this release has no real model provider",
    )
    parser.add_argument("--max-request-input-tokens", type=int)
    parser.add_argument("--max-request-output-tokens", type=int)
    parser.add_argument("--max-total-tokens", type=int)
    parser.add_argument("--max-real-requests", type=int)
    args = parser.parse_args(argv)
    _live_admission(args, parser)

    database_url = os.environ.get("INCIDENT_AGENT_DATABASE_URL", "")
    if not database_url:
        parser.error("set INCIDENT_AGENT_DATABASE_URL to a freshly migrated evaluation schema")
    if args.output.exists() or not args.output.parent.is_dir():
        parser.error("--output must be a new file in an existing directory")

    selection = args.profile or ["default"]
    with TemporaryDirectory(prefix="incident-diagnosis-eval-") as scratch:
        log_path = str(Path(scratch) / "replay.log")
        # Configure the existing logger before importing the runtime entry points.
        with patch.dict(os.environ, {"INCIDENT_AGENT_LOG_PATH": log_path}):
            from agent_logger.logger_config import logger
            from db.config import dispose_engines
            from evaluation.cases import DEFAULT_DATASET
            from evaluation.runner import replay_content_sha256, run_evaluation

            try:
                if args.compare:
                    baseline = json.loads(args.compare.read_text(encoding="utf-8"))
                    expected = replay_content_sha256(baseline)
                summary = run_evaluation(
                    database_url,
                    profiles=tuple(PROFILES[name] for name in selection),
                    dataset_path=args.dataset or DEFAULT_DATASET,
                )
            finally:
                dispose_engines()
                # The isolated log is temporary even on Windows.
                for handler in list(logger.handlers):
                    if getattr(handler, "baseFilename", None) == log_path:
                        logger.removeHandler(handler)
                        handler.close()

    with args.output.open("x", encoding="utf-8", newline="\n") as handle:
        json.dump(summary, handle, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
        handle.write("\n")
    print(
        f"{len(summary['groups'])} groups, real_model_requests=0, "
        f"replay_sha256={summary['replay_sha256']}"
    )
    if args.compare:
        actual = replay_content_sha256(summary)
        print(f"content_sha256={actual}, baseline_content_sha256={expected}")
        if actual != expected:
            parser.error("replay content differs from baseline")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
