"""Integration/unit tests for M4 Lead triage, SpecialistSpec, DAG concurrency, and replans."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from pydantic import BaseModel
from sqlalchemy import select

from agentforge.config import Settings
from agentforge.jobs.queue import JobQueueService
from agentforge.llm.base import LLMRequest
from agentforge.llm.gemini import GeminiProvider, RawProviderReply
from agentforge.orchestration.dag import TaskDAGOrchestrator
from agentforge.orchestration.lead import LeadPlanner
from agentforge.orchestration.schemas import (
    DAGValidationError,
    LeadTriageResult,
    SpecialistSpec,
    TaskComplexity,
    TaskDAGPlan,
    TaskNodeSpec,
    make_task_node_db_id,
    validate_dag_plan,
)
from agentforge.orchestration.specialist import (
    SpecialistRunner,
    UnauthorizedToolError,
    invoke_specialist_tool,
)
from agentforge.storage.db import create_db_engine, create_session_factory, ensure_schema_and_seed
from agentforge.storage.enums import TaskNodeStatus
from agentforge.storage.models import JobEvent, TaskNode
from agentforge.tools.registry import CapabilityContext, create_default_registry


async def test_lead_triage_and_dynamic_specialist_generation(tmp_path: Path) -> None:
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'lead_plan.db').as_posix()}"
    engine = create_db_engine(db_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    settings = Settings(database_url=db_url, tavily_api_key=None, global_24h_budget_tokens=100_000)
    queue = JobQueueService(settings)
    registry = create_default_registry(settings)

    plan_llm_calls = 0

    async def _mock_llm(
        req: LLMRequest, _model: str, schema: type[BaseModel] | None
    ) -> RawProviderReply:
        nonlocal plan_llm_calls
        schema_name = schema.__name__ if schema is not None else ""
        if schema_name == "LeadTriageResult":
            if "2 + 2" in req.prompt:
                payload = {
                    "complexity": "TRIVIAL_DIRECT",
                    "requires_multi_agent": False,
                    "rationale": "Single arithmetic expression requires no specialist team.",
                    "suggested_roles": ["Direct Responder"],
                }
            else:
                payload = {
                    "complexity": "COMPLEX_MULTI_AGENT",
                    "requires_multi_agent": True,
                    "rationale": "Requires parallel source gathering and quantitative calculation.",
                    "suggested_roles": ["Solar Researcher", "Wind Analyst", "Quant Modeler"],
                }
            return RawProviderReply(
                text=json.dumps(payload), prompt_tokens=20, completion_tokens=20, total_tokens=40
            )

        plan_llm_calls += 1
        plan_payload = {
            "plan_summary": "Parallel LCOE research followed by weighted index synthesis.",
            "nodes": [
                {
                    "node_id": "solar_research",
                    "role_title": "Solar Market Researcher",
                    "objective": "Gather 2025 utility-scale solar LCOE benchmarks.",
                    "system_prompt": "Extract cited utility solar LCOE figures accurately.",
                    "allowed_tools": ["fetch_url", "read_stored_source"],
                    "expected_claims": ["Sourced solar LCOE range"],
                    "depends_on": [],
                    "max_steps": 3,
                },
                {
                    "node_id": "wind_research",
                    "role_title": "Wind Economics Analyst",
                    "objective": "Gather 2025 onshore wind LCOE benchmarks.",
                    "system_prompt": "Extract cited onshore wind LCOE figures accurately.",
                    "allowed_tools": ["fetch_url"],
                    "expected_claims": ["Sourced wind LCOE range"],
                    "depends_on": [],
                    "max_steps": 3,
                },
                {
                    "node_id": "quant_modeler",
                    "role_title": "Quantitative Index Modeler",
                    "objective": "Compute weighted LCOE delta using verified upstream figures.",
                    "system_prompt": "Verify all numeric deltas with evaluate_math.",
                    "allowed_tools": ["evaluate_math"],
                    "expected_claims": ["Computed weighted LCOE delta"],
                    "depends_on": ["solar_research", "wind_research"],
                    "max_steps": 3,
                },
            ],
        }
        return RawProviderReply(
            text=json.dumps(plan_payload), prompt_tokens=40, completion_tokens=60, total_tokens=100
        )

    provider = GeminiProvider(settings, invoker=_mock_llm)
    lead = LeadPlanner(settings=settings, llm=provider, registry=registry)

    try:
        async with sf() as s:
            j_triv, _ = await queue.enqueue_job(s, prompt="What is 2 + 2?")
            triv_plan = await lead.create_plan(s, job_id=j_triv.id, prompt="What is 2 + 2?")
            assert triv_plan.triage.complexity == TaskComplexity.TRIVIAL_DIRECT
            assert len(triv_plan.nodes) == 1
            assert triv_plan.nodes[0].specialist.allowed_tools == ["evaluate_math"]
            assert plan_llm_calls == 0

            j_comp, _ = await queue.enqueue_job(s, prompt="Compare 2025 solar and wind LCOE.")
            comp_plan = await lead.create_plan(
                s, job_id=j_comp.id, prompt="Compare 2025 solar and wind LCOE."
            )
            assert plan_llm_calls == 1
            assert comp_plan.triage.complexity == TaskComplexity.COMPLEX_MULTI_AGENT
            assert len(comp_plan.nodes) == 3
            assert comp_plan.nodes[2].depends_on == ["solar_research", "wind_research"]
            assert comp_plan.nodes[2].specialist.allowed_tools == ["evaluate_math"]
    finally:
        await engine.dispose()


async def test_dag_validation_and_specialist_tool_scoping_security(tmp_path: Path) -> None:
    settings = Settings(max_dag_nodes=4, max_dag_depth=2, tavily_api_key=None)
    registry = create_default_registry(settings)
    triage = LeadTriageResult(
        complexity=TaskComplexity.MODERATE_MULTI_STEP,
        requires_multi_agent=True,
        rationale="Security validation check",
    )

    def _spec(nid: str, tools: list[str] | None = None) -> SpecialistSpec:
        return SpecialistSpec(
            spec_id=f"sp_{nid}",
            role_title=f"Role {nid}",
            objective="Analyze test objective",
            system_prompt="Follow security rules strictly.",
            allowed_tools=tools or [],
        )

    # 1. Cycle detection.
    cyclic = TaskDAGPlan(
        plan_summary="Cyclic",
        triage=triage,
        nodes=[
            TaskNodeSpec(node_id="a", specialist=_spec("a"), depends_on=["b"]),
            TaskNodeSpec(node_id="b", specialist=_spec("b"), depends_on=["a"]),
        ],
    )
    with pytest.raises(DAGValidationError, match="Cycle detected"):
        validate_dag_plan(cyclic, registry=registry, settings=settings)

    # 2. Max depth exceeded (depth 3 > max_dag_depth 2).
    deep = TaskDAGPlan(
        plan_summary="Too deep",
        triage=triage,
        nodes=[
            TaskNodeSpec(node_id="n1", specialist=_spec("n1")),
            TaskNodeSpec(node_id="n2", specialist=_spec("n2"), depends_on=["n1"]),
            TaskNodeSpec(node_id="n3", specialist=_spec("n3"), depends_on=["n2"]),
        ],
    )
    with pytest.raises(DAGValidationError, match="max_dag_depth"):
        validate_dag_plan(deep, registry=registry, settings=settings)

    # 3. Forbidden / disabled tool rejected at plan validation.
    bad_tool = TaskDAGPlan(
        plan_summary="Bad tool",
        triage=triage,
        nodes=[TaskNodeSpec(node_id="n1", specialist=_spec("n1", ["bash"]))],
    )
    with pytest.raises(DAGValidationError, match="unavailable or forbidden tool"):
        validate_dag_plan(bad_tool, registry=registry, settings=settings)

    disabled_tool = TaskDAGPlan(
        plan_summary="Disabled Tavily tool",
        triage=triage,
        nodes=[TaskNodeSpec(node_id="n1", specialist=_spec("n1", ["web_search"]))],
    )
    with pytest.raises(DAGValidationError, match="unavailable or forbidden tool"):
        validate_dag_plan(disabled_tool, registry=registry, settings=settings)

    # 4. Runtime UnauthorizedToolError enforcement on direct & SpecialistRunner invocation.
    restricted = _spec("calc_only", ["evaluate_math"])
    with pytest.raises(UnauthorizedToolError):
        await invoke_specialist_tool(
            restricted,
            registry,
            "fetch_url",
            {"url": "https://example.com"},
            context=CapabilityContext(job_id="job_test"),
        )

    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'sec_runner.db').as_posix()}"
    engine = create_db_engine(db_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    queue = JobQueueService(Settings(database_url=db_url))

    async def _rogue_llm(
        _req: LLMRequest, _model: str, _schema: type[BaseModel] | None
    ) -> RawProviderReply:
        return RawProviderReply(
            text=json.dumps(
                {
                    "action": "CALL_TOOL",
                    "tool_name": "fetch_url",
                    "tool_arguments_json": '{"url": "https://example.com"}',
                }
            ),
            prompt_tokens=10,
            completion_tokens=10,
            total_tokens=20,
        )

    provider = GeminiProvider(Settings(database_url=db_url), invoker=_rogue_llm)
    runner = SpecialistRunner(settings=settings, llm=provider, registry=registry)
    try:
        async with sf() as s:
            job, _ = await queue.enqueue_job(s, prompt="Rogue tool test")
            with pytest.raises(UnauthorizedToolError):
                await runner.execute_node(
                    s,
                    job_id=job.id,
                    node_id="calc_only",
                    spec=restricted,
                    prompt="Compute 2+2",
                    upstream_outputs={},
                )
    finally:
        await engine.dispose()


async def test_dag_diamond_parallelism_semaphore_bounds_and_dependency_order(
    tmp_path: Path,
) -> None:
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'diamond.db').as_posix()}"
    engine = create_db_engine(db_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    settings = Settings(
        database_url=db_url,
        max_concurrent_specialists=2,
        global_24h_budget_tokens=100_000,
    )
    queue = JobQueueService(settings)
    registry = create_default_registry(settings)

    active_branches = 0
    max_observed_active = 0
    lock = asyncio.Lock()

    async def _diamond_llm(
        req: LLMRequest, _model: str, _schema: type[BaseModel] | None
    ) -> RawProviderReply:
        nonlocal active_branches, max_observed_active
        if "node_id='synth'" in req.prompt:
            if "Prior Tool Observations:\nNo prior" in req.prompt:
                # Step 1: call evaluate_math cleanly using upstream numbers.
                return RawProviderReply(
                    text=json.dumps(
                        {
                            "action": "CALL_TOOL",
                            "tool_name": "evaluate_math",
                            "tool_arguments_json": '{"expression": "10 + 20 + 30"}',
                        }
                    ),
                    prompt_tokens=20,
                    completion_tokens=20,
                    total_tokens=40,
                )
            return RawProviderReply(
                text=json.dumps(
                    {
                        "action": "FINISH",
                        "summary": "Synthesized combined value 60 from all 3 upstream branches.",
                        "claims": [
                            {
                                "claim_type": "COMPUTED",
                                "claim_text": "Sum equals 60.",
                                "expression": "10 + 20 + 30",
                            }
                        ],
                    }
                ),
                prompt_tokens=25,
                completion_tokens=20,
                total_tokens=45,
            )

        async with lock:
            active_branches += 1
            max_observed_active = max(max_observed_active, active_branches)
        try:
            await asyncio.sleep(0.18)
        finally:
            async with lock:
                active_branches -= 1

        return RawProviderReply(
            text=json.dumps(
                {
                    "action": "FINISH",
                    "summary": "Completed parallel branch work.",
                    "claims": [],
                }
            ),
            prompt_tokens=15,
            completion_tokens=10,
            total_tokens=25,
        )

    provider = GeminiProvider(settings, invoker=_diamond_llm)
    orchestrator = TaskDAGOrchestrator(
        settings=settings, session_factory=sf, llm=provider, registry=registry
    )

    def _root(nid: str) -> TaskNodeSpec:
        return TaskNodeSpec(
            node_id=nid,
            specialist=SpecialistSpec(
                spec_id=f"sp_{nid}",
                role_title=f"Worker {nid}",
                objective=f"Run branch {nid}",
                system_prompt="Complete branch concisely.",
                allowed_tools=[],
            ),
        )

    plan = TaskDAGPlan(
        plan_summary="3 roots -> 1 quant synth bounded to 2 concurrent",
        triage=LeadTriageResult(
            complexity=TaskComplexity.COMPLEX_MULTI_AGENT,
            requires_multi_agent=True,
            rationale="Concurrency and dependency check",
        ),
        nodes=[
            _root("r1"),
            _root("r2"),
            _root("r3"),
            TaskNodeSpec(
                node_id="synth",
                specialist=SpecialistSpec(
                    spec_id="sp_synth",
                    role_title="Quant Synthesizer",
                    objective="Combine upstream metrics with math",
                    system_prompt="Use evaluate_math before FINISH.",
                    allowed_tools=["evaluate_math"],
                ),
                depends_on=["r1", "r2", "r3"],
            ),
        ],
    )

    try:
        async with sf() as s:
            job, _ = await queue.enqueue_job(s, prompt="Diamond concurrency check")
            job_id = job.id

        result = await orchestrator.execute_plan(job_id=job_id, prompt="Diamond check", plan=plan)
        assert result.status == "COMPLETED"
        assert set(result.completed_outputs.keys()) == {"r1", "r2", "r3", "synth"}
        # Proves real parallel overlap AND strict semaphore bound (3 ready roots, cap=2)!
        assert max_observed_active == 2

        synth_timing = result.timings["synth"]
        root_timings = [result.timings[k] for k in ("r1", "r2", "r3")]
        assert synth_timing.started_at is not None
        for rt in root_timings:
            assert rt.started_at is not None and rt.completed_at is not None
            assert synth_timing.started_at >= rt.completed_at

        # Verify evaluate_math ran inside synth and produced claim.
        synth_out = result.completed_outputs["synth"]
        assert synth_out.tool_traces[0].tool_name == "evaluate_math"
        assert synth_out.claims[0].claim_text == "Sum equals 60."

        # Verify DB TaskNodes and JobEvents persisted accurately.
        async with sf() as s:
            db_nodes = (
                await s.execute(select(TaskNode).where(TaskNode.job_id == job_id))
            ).scalars().all()
            assert len(db_nodes) == 4
            assert all(n.status == TaskNodeStatus.COMPLETED.value for n in db_nodes)
            events = (
                await s.execute(select(JobEvent).where(JobEvent.job_id == job_id))
            ).scalars().all()
            assert any(e.event_type == "DAG_PLANNED" for e in events)
            assert sum(1 for e in events if e.event_type == "NODE_COMPLETED") == 4
    finally:
        await engine.dispose()


async def test_dag_replan_on_failure_and_cooperative_cancellation(tmp_path: Path) -> None:
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'replan_cancel.db').as_posix()}"
    engine = create_db_engine(db_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    settings = Settings(
        database_url=db_url,
        max_concurrent_specialists=2,
        max_replans=2,
        global_24h_budget_tokens=100_000,
    )
    queue = JobQueueService(settings)
    registry = create_default_registry(settings)

    async def _replan_llm(
        req: LLMRequest, _model: str, schema: type[BaseModel] | None
    ) -> RawProviderReply:
        sname = schema.__name__ if schema is not None else ""
        if sname == "_ReplanPatchResponse":
            patch = {
                "patch_summary": "Replace failing branch_a with resilient recovery node.",
                "handoff_node_id": "branch_a_recovery",
                "replacement_nodes": [
                    {
                        "node_id": "branch_a_recovery",
                        "role_title": "Recovery Quantitative Analyst",
                        "objective": "Recover missing metric cleanly using evaluate_math.",
                        "system_prompt": "Compute fallback value accurately.",
                        "allowed_tools": ["evaluate_math"],
                        "depends_on": [],
                        "max_steps": 2,
                    }
                ],
            }
            return RawProviderReply(
                text=json.dumps(patch), prompt_tokens=20, completion_tokens=30, total_tokens=50
            )
        if "node_id='branch_a'" in req.prompt:
            raise RuntimeError("Upstream API returned empty data cleanly caught for replanning")
        return RawProviderReply(
            text=json.dumps(
                {
                    "action": "FINISH",
                    "summary": "Node succeeded cleanly.",
                    "claims": [],
                }
            ),
            prompt_tokens=10,
            completion_tokens=10,
            total_tokens=20,
        )

    replan_provider = GeminiProvider(settings, invoker=_replan_llm)
    orchestrator = TaskDAGOrchestrator(
        settings=settings, session_factory=sf, llm=replan_provider, registry=registry
    )
    triage = LeadTriageResult(
        complexity=TaskComplexity.MODERATE_MULTI_STEP,
        requires_multi_agent=True,
        rationale="Replan & cancellation verification",
    )
    replan_plan = TaskDAGPlan(
        plan_summary="Two branches into downstream synth",
        triage=triage,
        nodes=[
            TaskNodeSpec(
                node_id="branch_a",
                specialist=SpecialistSpec(
                    spec_id="sp_a",
                    role_title="Primary Fetcher",
                    objective="Primary branch",
                    system_prompt="Fetch primary metric.",
                ),
            ),
            TaskNodeSpec(
                node_id="branch_b",
                specialist=SpecialistSpec(
                    spec_id="sp_b",
                    role_title="Secondary Researcher",
                    objective="Secondary branch",
                    system_prompt="Fetch secondary metric.",
                ),
            ),
            TaskNodeSpec(
                node_id="synth",
                specialist=SpecialistSpec(
                    spec_id="sp_synth",
                    role_title="Synthesizer",
                    objective="Synthesize branches",
                    system_prompt="Summarize outputs.",
                ),
                depends_on=["branch_a", "branch_b"],
            ),
        ],
    )

    try:
        async with sf() as s:
            job1, _ = await queue.enqueue_job(s, prompt="Replan scenario")
            j1_id = job1.id

        replan_result = await orchestrator.execute_plan(
            job_id=j1_id, prompt="Replan scenario", plan=replan_plan
        )
        assert replan_result.status == "COMPLETED"
        assert replan_result.replans_used == 1
        assert "branch_a" in replan_result.recovered_failures
        assert set(replan_result.completed_outputs.keys()) == {
            "branch_b",
            "branch_a_recovery",
            "synth",
        }
        assert replan_result.failed_nodes == {}

        async with sf() as s:
            rep_node = await s.get(TaskNode, make_task_node_db_id(j1_id, "branch_a_recovery"))
            assert rep_node is not None
            assert rep_node.status == TaskNodeStatus.COMPLETED.value
            assert rep_node.reassigned_from == make_task_node_db_id(j1_id, "branch_a")

        # Subtest B: Cooperative cancellation mid-execution cancels active & pending nodes cleanly.
        async def _slow_llm(
            _req: LLMRequest, _model: str, _schema: type[BaseModel] | None
        ) -> RawProviderReply:
            await asyncio.sleep(5.0)
            return RawProviderReply(
                text='{"action": "FINISH", "summary": "never", "claims": []}',
                prompt_tokens=5,
                completion_tokens=5,
                total_tokens=10,
            )

        slow_provider = GeminiProvider(settings, invoker=_slow_llm)
        cancel_orch = TaskDAGOrchestrator(
            settings=settings, session_factory=sf, llm=slow_provider, registry=registry
        )
        cancel_plan = TaskDAGPlan(
            plan_summary="Slow root into pending dependent",
            triage=triage,
            nodes=[
                TaskNodeSpec(
                    node_id="slow_root",
                    specialist=SpecialistSpec(
                        spec_id="sp_slow",
                        role_title="Slow Worker",
                        objective="Slow step",
                        system_prompt="Wait.",
                    ),
                ),
                TaskNodeSpec(
                    node_id="blocked_leaf",
                    specialist=SpecialistSpec(
                        spec_id="sp_leaf",
                        role_title="Leaf Worker",
                        objective="Wait for root",
                        system_prompt="Summarize.",
                    ),
                    depends_on=["slow_root"],
                ),
            ],
        )
        async with sf() as s:
            job2, _ = await queue.enqueue_job(s, prompt="Cancel scenario")
            j2_id = job2.id

        cancel_evt = asyncio.Event()

        async def _trigger_cancel() -> None:
            await asyncio.sleep(0.12)
            cancel_evt.set()

        trigger = asyncio.create_task(_trigger_cancel())
        cancel_result = await cancel_orch.execute_plan(
            job_id=j2_id, prompt="Cancel scenario", plan=cancel_plan, cancel_event=cancel_evt
        )
        await trigger

        assert cancel_result.status == "CANCELLED"
        assert set(cancel_result.cancelled_nodes) == {"slow_root", "blocked_leaf"}

        async with sf() as s:
            rows = (
                await s.execute(select(TaskNode).where(TaskNode.job_id == j2_id))
            ).scalars().all()
            assert len(rows) == 2
            assert all(r.status == TaskNodeStatus.CANCELLED.value for r in rows)

        # Subtest C: Budget exhaustion aborts downstream nodes immediately without overrun.
        tight_settings = Settings(
            database_url=db_url,
            global_24h_budget_tokens=100_000,
        )
        tight_queue = JobQueueService(tight_settings)

        async def _costly_llm(
            _req: LLMRequest, _model: str, _schema: type[BaseModel] | None
        ) -> RawProviderReply:
            return RawProviderReply(
                text='{"action": "FINISH", "summary": "expensive", "claims": []}',
                prompt_tokens=30,
                completion_tokens=40,
                total_tokens=70,
            )

        tight_provider = GeminiProvider(tight_settings, invoker=_costly_llm)
        tight_orch = TaskDAGOrchestrator(
            settings=tight_settings, session_factory=sf, llm=tight_provider, registry=registry
        )
        async with sf() as s:
            # First step estimates ~1120 tokens (fits 1180), settles actual=70;
            # second step estimates ~1140 tokens -> 70 + 1140 > 1180 -> BudgetExceededError!
            job4, _ = await tight_queue.enqueue_job(
                s, prompt="Budget two-step overflow", budget_tokens=1180
            )
            j4_id = job4.id

        budget_plan = TaskDAGPlan(
            plan_summary="Step 1 fits 1200 tok; Step 2 overflows remaining budget",
            triage=triage,
            nodes=[
                TaskNodeSpec(
                    node_id="step1",
                    specialist=SpecialistSpec(
                        spec_id="sp_1",
                        role_title="First Step",
                        objective="Step 1",
                        system_prompt="Concise.",
                    ),
                ),
                TaskNodeSpec(
                    node_id="step2",
                    specialist=SpecialistSpec(
                        spec_id="sp_2",
                        role_title="Second Step",
                        objective="Step 2",
                        system_prompt="Concise.",
                    ),
                    depends_on=["step1"],
                ),
            ],
        )
        budget_res = await tight_orch.execute_plan(
            job_id=j4_id, prompt="Budget overflow check", plan=budget_plan
        )
        assert "step1" in budget_res.completed_outputs
        assert "step2" in budget_res.failed_nodes
        assert "budget" in budget_res.failed_nodes["step2"].lower()
    finally:
        await engine.dispose()


async def test_live_gemini_lead_triage_and_plan_if_configured(tmp_path: Path) -> None:
    live_settings = Settings(
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'live_m4.db').as_posix()}"
    )
    if live_settings.gemini_api_key is None or not live_settings.gemini_api_key.get_secret_value():
        pytest.skip("AGENTFORGE_GEMINI_API_KEY not configured locally; live M4 test skipped.")

    engine = create_db_engine(live_settings.database_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    queue = JobQueueService(live_settings)
    registry = create_default_registry(live_settings)
    provider = GeminiProvider(live_settings)
    lead = LeadPlanner(settings=live_settings, llm=provider, registry=registry)
    try:
        async with sf() as s:
            job, _ = await queue.enqueue_job(s, prompt="Live M4 triage/plan check")
            prompt = (
                "Compare fixed vs tracking solar panel energy yield formulas and calculate "
                "percentage gain if baseline is 1800 kWh and tracked is 2250 kWh."
            )
            plan = await lead.create_plan(s, job_id=job.id, prompt=prompt)
            assert len(plan.nodes) >= 1
            validate_dag_plan(plan, registry=registry, settings=live_settings)
    finally:
        await engine.dispose()
