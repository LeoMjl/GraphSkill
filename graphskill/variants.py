"""Ablation variants share the same execution engine, tools and model protocol."""
from dataclasses import replace
from typing import Callable
from pathlib import Path
from .engine import Engine, RunConfig, RunResult
from .graph import Graph
from .learning import Learner
from .model import Model
from .tools import ToolRegistry

VARIANTS = frozenset({"R", "E", "EF", "EV", "EFV"})

def make_engine(variant: str, model: Model, tools: ToolRegistry, *,
                graph: Graph | None = None, config: RunConfig | None = None,
                checkpoint: str | Path | None = None, evaluator: Callable | None = None,
                run_logs_dir: str | Path | None = None) -> Engine:
    """Build one ablation arm. A fresh empty graph is the default for each arm."""
    if variant not in VARIANTS:
        raise ValueError(f"Unknown ablation variant {variant!r}; expected {sorted(VARIANTS)}")
    graph = Graph() if graph is None else graph
    config = config or RunConfig()
    enabled = variant != "R"
    # For method variants the caller can explicitly disable learning (frozen
    # evaluation); R never uses or updates the graph.
    config = replace(config, enable_graph=enabled,
                     enable_learning=enabled and config.enable_learning)
    learner = Learner(graph, model, tools.names(),
                      enable_fission="F" in variant,
                      enable_virtual="V" in variant) if enabled else None
    return Engine(graph, model, tools, learner, config, checkpoint, evaluator, run_logs_dir)
