"""CLI entrypoint for reproducible Milestone 9 evaluation & calibration runs."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

from agentforge.config import Settings
from agentforge.evaluation.calibration import make_deterministic_calibration_provider
from agentforge.evaluation.dataset import EVAL_PROMPTS
from agentforge.evaluation.runner import (
    PacedLLMProvider,
    render_evaluation_markdown,
    run_full_evaluation,
)
from agentforge.llm import create_llm_provider
from agentforge.llm.base import LLMProvider
from agentforge.llm.gemini import GeminiProvider


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run AgentForge M9 evaluation benchmark, Reviewer calibration & sealed probes."
    )
    parser.add_argument(
        "--provider",
        choices=("gemini", "openai_compatible", "deterministic_mock"),
        default="gemini",
        help="LLM backend for benchmark run.",
    )
    parser.add_argument(
        "--pace-seconds",
        type=float,
        default=4.3,
        help="Minimum interval between live LLM requests (default 4.3s <= 14 RPM Free Tier).",
    )
    parser.add_argument(
        "--workdir",
        type=Path,
        default=Path("docs/.eval_scratch"),
        help="Temporary SQLite scratch directory cleaned/overwritten per run.",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=Path("docs/eval_live_results.json"),
        help="Destination path for full JSON evaluation report.",
    )
    parser.add_argument(
        "--md-out",
        type=Path,
        default=Path("docs/EVALUATION_REPORT.md"),
        help="Destination path for human-readable Markdown report.",
    )
    parser.add_argument(
        "--checkpoint-path",
        type=Path,
        default=Path("docs/.eval_checkpoint.json"),
        help="Resumable per-prompt checkpoint JSON path.",
    )
    parser.add_argument(
        "--no-blind-judge",
        action="store_true",
        help="Disable LLM blind judge scoring to conserve RPD quota (keeps deterministic score).",
    )
    return parser


async def _async_main(args: argparse.Namespace) -> None:
    settings = Settings()
    llm: LLMProvider
    judge: LLMProvider | None = None
    model_label = settings.gemini_model

    settings_overrides: dict[str, Any] | None = None
    if args.provider == "deterministic_mock":
        llm = make_deterministic_calibration_provider(settings)
        llm.provider_name = "deterministic_mock"
        model_label = "deterministic-mock"
    elif args.provider == "openai_compatible":
        oss_settings = Settings(llm_provider="openai_compatible")
        raw = create_llm_provider(oss_settings)
        llm = PacedLLMProvider(raw, min_interval_seconds=max(0.0, args.pace_seconds))
        model_label = oss_settings.oss_model
        judge = None if args.no_blind_judge else llm
    else:
        settings_overrides = {"gemini_max_retries": 3, "gemini_retry_base_delay_seconds": 3.0}
        tuned = Settings(
            gemini_max_retries=3,
            gemini_retry_base_delay_seconds=3.0,
        )
        raw = GeminiProvider(tuned)
        llm = PacedLLMProvider(raw, min_interval_seconds=max(0.0, args.pace_seconds))
        model_label = tuned.gemini_model
        judge = None if args.no_blind_judge else llm

    report = await run_full_evaluation(
        llm=llm,
        model_label=model_label,
        base_dir=args.workdir,
        checkpoint_path=args.checkpoint_path,
        judge_llm=judge,
        settings_overrides=settings_overrides,
        run_calibration=True,
        run_sealed=True,
    )

    args.json_out.parent.mkdir(parents=True, exist_ok=True)
    args.json_out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    args.md_out.parent.mkdir(parents=True, exist_ok=True)
    args.md_out.write_text(render_evaluation_markdown(report), encoding="utf-8")
    total_n = len(EVAL_PROMPTS)
    print(
        f"M9 evaluation complete: model={model_label}, "
        f"team={report['summary']['multi_agent']['pass_count']}/{total_n}, "
        f"single={report['summary']['single_agent']['pass_count']}/{total_n}"
    )


def main() -> None:
    parser = _build_parser()
    args = parser.parse_args()
    asyncio.run(_async_main(args))


if __name__ == "__main__":
    main()
