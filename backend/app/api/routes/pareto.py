"""API routes for Pareto Frontier analysis, multi-objective ranking, and decision support."""

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.api.deps import get_job_slot
from app.evaluation.config import EvaluationConfig
from app.models.problem import FacilityLayoutProblem
from app.optimization.pareto import (
    ObjectiveDefinition,
    ParetoAnalysisResult,
    ParetoCandidate,
    ParetoFrontierService,
    TradeOffComparison,
    get_default_pareto_objectives,
)
from app.services.problem_service import problem_service

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/pareto", tags=["pareto"])

DATA_EXAMPLES_DIR = Path(__file__).resolve().parents[4] / "data" / "examples"


class ParetoAnalyzeRequest(BaseModel):
    """Payload for Pareto Frontier multi-objective analysis."""

    problem_id: str = Field(default="FLP_INDUSTRIAL_10", description="ID of problem to analyze")
    problem: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Optional full inline problem payload (used when problem is dynamically edited or active problem is not on disk)",
    )
    candidates: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        description="Optional explicit candidate layout payloads to include in portfolio",
    )
    include_saved_baselines: bool = Field(
        default=True,
        description="Include saved manual, guillotine, and GA benchmark baselines if available",
    )
    objectives: Optional[List[ObjectiveDefinition]] = Field(
        default=None,
        description="Optional custom objective definitions (defaults to MHC, Rel Satisfaction, Soft Penalty)",
    )
    priority_weights: Optional[Dict[str, float]] = Field(
        default=None,
        description="Optional custom decision weights for multi-criteria utility recommendation",
    )


class ParetoCompareRequest(BaseModel):
    """Payload for pairwise trade-off comparison."""

    candidate_a: ParetoCandidate
    candidate_b: ParetoCandidate
    objectives: Optional[List[ObjectiveDefinition]] = None


@router.get("/objectives", response_model=List[ObjectiveDefinition], summary="List Default Pareto Objectives")
def get_objectives():
    """Retrieve the standard 3-objective configuration for Pareto analysis."""
    return get_default_pareto_objectives()


@router.post("/analyze", response_model=ParetoAnalysisResult, summary="Execute Pareto Frontier Analysis")
def analyze_pareto(
    payload: ParetoAnalyzeRequest,
    _slot: Any = Depends(get_job_slot),
):
    """Analyze a candidate layout portfolio, filter invalid designs, assign Pareto ranks, and generate recommendations."""
    # 1. Resolve problem
    if payload.problem:
        try:
            problem = FacilityLayoutProblem.model_validate(payload.problem)
        except Exception as p_err:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid inline problem definition: {str(p_err)}",
            )
    else:
        try:
            problem = problem_service.get_example_problem(payload.problem_id)
        except Exception:
            raise HTTPException(
                status_code=404,
                detail=f"Problem '{payload.problem_id}' not found in registered problems",
            )

    portfolio: List[Any] = []

    # 2. Add saved baselines if requested
    if payload.include_saved_baselines:
        saved_files = [
            ("Manual Baseline", "sample_layout.json"),
            ("Guillotine Baseline", "generated_industrial_10.json"),
            ("GA Best Solution (Seed 2024)", "ga_optimized_industrial_10.json"),
        ]

        for label, fname in saved_files:
            fpath = DATA_EXAMPLES_DIR / fname
            if fpath.exists():
                try:
                    with open(fpath, "r", encoding="utf-8") as f:
                        d = json.load(f)
                    if d.get("problem_id") == problem.id:
                        d["id"] = label
                        d["algorithm_name"] = label
                        portfolio.append(d)
                except Exception:
                    pass

        # Also load additional multi-seed GA runs if available
        seeds_path = DATA_EXAMPLES_DIR / "pareto_additional_seeds.json"
        if seeds_path.exists():
            try:
                with open(seeds_path, "r", encoding="utf-8") as f:
                    seeds_data = json.load(f)
                for item in seeds_data:
                    if item.get("problem_id") == problem.id:
                        portfolio.append(item)
            except Exception:
                pass

    # 3. Add caller-provided candidate layouts
    if payload.candidates:
        portfolio.extend(payload.candidates)

    # 4. If portfolio has fewer than 2 candidates (e.g. problems without saved baselines),
    # auto-solve real baseline & multi-seed GA candidates without altering any algorithm logic.
    if len(portfolio) < 2:
        from app.algorithms.aldep.config import ALDEPConfig
        from app.algorithms.aldep.solver import ALDEPAlgorithm
        from app.algorithms.corelap.solver import CORELAPAlgorithm
        from app.algorithms.generator.models import GeneratorConfig
        from app.algorithms.generator.search_guillotine_packing import GuillotineRowPackingEngine
        from app.algorithms.ga.models import GAConfig
        from app.algorithms.ga.solver import GeneticLayoutAlgorithm

        def _continuous_to_candidate(cid: str, algo_label: str, layout_obj: Any) -> Dict[str, Any]:
            return {
                "id": cid,
                "algorithm_name": algo_label,
                "problem_id": problem.id,
                "placements": {
                    did: {
                        "department_id": did,
                        "x": p.x,
                        "y": p.y,
                        "width": p.width,
                        "height": p.height,
                        "orientation_degrees": p.orientation_degrees,
                    }
                    for did, p in layout_obj.placements.items()
                },
            }

        # A. CORELAP baseline
        try:
            corelap_sol = CORELAPAlgorithm().solve(problem)
            if corelap_sol and corelap_sol.placements:
                portfolio.append({
                    "id": "CORELAP Baseline",
                    "algorithm_name": "CORELAP Baseline",
                    "problem_id": problem.id,
                    "placements": {
                        did: {
                            "department_id": did,
                            "x": p.origin.x,
                            "y": p.origin.y,
                            "width": p.dimensions.width,
                            "height": p.dimensions.height,
                            "orientation_degrees": p.orientation_degrees,
                        }
                        for did, p in corelap_sol.placements.items()
                    },
                })
        except Exception as ex:
            logger.warning("Pareto auto-solve CORELAP failed for %s: %s", problem.id, ex)

        # B. ALDEP baseline
        try:
            aldep_sol = ALDEPAlgorithm().solve(
                problem,
                config=ALDEPConfig(random_seed=42, num_candidates=5),
            )
            if aldep_sol and aldep_sol.placements:
                portfolio.append({
                    "id": "ALDEP Baseline",
                    "algorithm_name": "ALDEP Baseline",
                    "problem_id": problem.id,
                    "placements": {
                        did: {
                            "department_id": did,
                            "x": p.origin.x,
                            "y": p.origin.y,
                            "width": p.dimensions.width,
                            "height": p.dimensions.height,
                            "orientation_degrees": p.orientation_degrees,
                        }
                        for did, p in aldep_sol.placements.items()
                    },
                })
        except Exception as ex:
            logger.warning("Pareto auto-solve ALDEP failed for %s: %s", problem.id, ex)

        # C. Guillotine constructive pre-solver candidate
        try:
            g_res = GuillotineRowPackingEngine.search(
                problem,
                GeneratorConfig(max_nodes=1000, max_backtracks=500, max_runtime_seconds=1.5),
            )
            if g_res.feasible and g_res.layout:
                portfolio.append(_continuous_to_candidate("Guillotine Baseline", "Guillotine Packing", g_res.layout))
        except Exception as ex:
            logger.warning("Pareto auto-solve Guillotine failed for %s: %s", problem.id, ex)

        # D. Multi-seed Genetic Algorithm (GA-FBS) candidates + diverse candidate pool
        ga_solver = GeneticLayoutAlgorithm()
        for seed in (42, 101, 2024):
            try:
                ga_res = ga_solver.solve_with_result(
                    problem,
                    config=GAConfig(
                        population_size=18,
                        generations=12,
                        max_runtime_seconds=2.5,
                        random_seed=seed,
                    ),
                )
                if ga_res.is_feasible and ga_res.best_layout:
                    portfolio.append(
                        _continuous_to_candidate(
                            f"GA_SEED_{seed}",
                            f"Genetic Algorithm (Seed {seed})",
                            ga_res.best_layout,
                        )
                    )
                if ga_res.candidate_pool:
                    for pool_idx, pool_layout in enumerate(ga_res.candidate_pool[1:3], start=1):
                        if pool_layout and pool_layout.placements:
                            portfolio.append(
                                _continuous_to_candidate(
                                    f"GA_SEED_{seed}_ALT_{pool_idx}",
                                    f"Genetic Algorithm (Seed {seed})",
                                    pool_layout,
                                )
                            )
            except Exception as ex:
                logger.warning("Pareto auto-solve GA (seed=%s) failed for %s: %s", seed, problem.id, ex)

        # E. Extra ALDEP seed if GA + Guillotine produced no candidates (e.g. tight fixed/shape cases)
        ga_or_guil_added = any(
            isinstance(c, dict) and (str(c.get("id", "")).startswith("GA_") or c.get("id") == "Guillotine Baseline")
            for c in portfolio
        )
        if not ga_or_guil_added:
            for extra_seed in (101, 2024):
                try:
                    aldep_extra = ALDEPAlgorithm().solve(
                        problem,
                        config=ALDEPConfig(random_seed=extra_seed, num_candidates=5),
                    )
                    if aldep_extra and aldep_extra.placements:
                        portfolio.append({
                            "id": f"ALDEP (Seed {extra_seed})",
                            "algorithm_name": f"ALDEP (Seed {extra_seed})",
                            "problem_id": problem.id,
                            "placements": {
                                did: {
                                    "department_id": did,
                                    "x": p.origin.x,
                                    "y": p.origin.y,
                                    "width": p.dimensions.width,
                                    "height": p.dimensions.height,
                                    "orientation_degrees": p.orientation_degrees,
                                }
                                for did, p in aldep_extra.placements.items()
                            },
                        })
                except Exception as ex:
                    logger.warning("Pareto auto-solve ALDEP (seed=%s) failed for %s: %s", extra_seed, problem.id, ex)

    if not portfolio:
        raise HTTPException(
            status_code=400,
            detail=f"No candidate layouts found or solvable for problem '{problem.id}'",
        )

    # 4. Execute Pareto Analysis
    try:
        result = ParetoFrontierService.analyze(
            problem=problem,
            raw_candidates=portfolio,
            objectives=payload.objectives,
            config=EvaluationConfig(),
            custom_weights=payload.priority_weights,
        )
        return result
    except Exception as ex:
        raise HTTPException(
            status_code=500,
            detail=f"Pareto analysis failed: {str(ex)}",
        )


@router.post("/compare", response_model=TradeOffComparison, summary="Compare Two Pareto Candidates")
def compare_candidates(payload: ParetoCompareRequest):
    """Compute explicit pairwise trade-off analysis between two candidates."""
    eff_objectives = payload.objectives or get_default_pareto_objectives()
    return ParetoFrontierService.compare_pair(
        payload.candidate_a,
        payload.candidate_b,
        eff_objectives,
    )
