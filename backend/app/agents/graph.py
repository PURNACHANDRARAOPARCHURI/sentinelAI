"""LangGraph orchestration (step 6): 4 parallel nodes, 800 ms timeout each, neutral fallback.

START --> behavioral --\
      --> context    ---+--> END   (state.results merged with a dict-union reducer)
      --> rag        --/
      --> network   --/
"""

from __future__ import annotations

import asyncio
import operator
import time
from typing import Annotated, Any, TypedDict

import structlog

from app.agents.base import Agent, AgentInput, AgentResult, neutral
from app.agents.behavioral import BehavioralAgent
from app.agents.context import ContextAgent
from app.agents.network import NetworkAgent
from app.agents.rag import RagAgent
from app.observability.metrics import AGENT_RUNS, AGENT_TIMEOUTS

log = structlog.get_logger()

DEFAULT_AGENTS: list[Agent] = [BehavioralAgent(), ContextAgent(), RagAgent(), NetworkAgent()]


class AgentState(TypedDict):
    inp: AgentInput
    results: Annotated[dict[str, AgentResult], operator.or_]


async def run_one(agent: Agent, inp: AgentInput, timeout_s: float) -> AgentResult:
    AGENT_RUNS.labels(agent.name).inc()
    start = time.perf_counter()
    try:
        res = await asyncio.wait_for(agent.run(inp), timeout=timeout_s)
    except TimeoutError:
        AGENT_TIMEOUTS.labels(agent.name).inc()
        inp.degraded.add(f"agent:{agent.name}")
        return neutral(
            agent.name, "agent timed out", timed_out=True, duration_ms=(time.perf_counter() - start) * 1000
        )
    except Exception as e:  # noqa: BLE001 - an agent bug must never fail the decision
        log.exception("agent_failed", agent=agent.name)
        inp.degraded.add(f"agent:{agent.name}")
        return neutral(
            agent.name, f"agent error ({type(e).__name__})", duration_ms=(time.perf_counter() - start) * 1000
        )
    res.duration_ms = (time.perf_counter() - start) * 1000
    return res


def _node(agent: Agent, timeout_s: float):
    async def fn(state: AgentState) -> dict[str, Any]:
        return {"results": {agent.name: await run_one(agent, state["inp"], timeout_s)}}

    fn.__name__ = f"{agent.name}_node"
    return fn


class AgentRunner:
    def __init__(self, agents: list[Agent] | None = None, timeout_s: float = 0.8) -> None:
        self.agents = agents or DEFAULT_AGENTS
        self.timeout_s = timeout_s
        self._graph = self._compile()

    def _compile(self) -> Any:
        try:
            from langgraph.graph import END, START, StateGraph
        except ImportError:  # pragma: no cover - langgraph is in requirements; keep a safe path
            log.warning("langgraph_missing_using_gather")
            return None
        g = StateGraph(AgentState)
        for a in self.agents:
            g.add_node(a.name, _node(a, self.timeout_s))
            g.add_edge(START, a.name)
            g.add_edge(a.name, END)
        return g.compile()

    async def run(self, inp: AgentInput) -> dict[str, AgentResult]:
        # outer guard: the whole fan-out can never exceed timeout + small scheduling slack
        guard = self.timeout_s + 0.15
        try:
            if self._graph is not None:
                out = await asyncio.wait_for(self._graph.ainvoke({"inp": inp, "results": {}}), timeout=guard)
                results: dict[str, AgentResult] = out["results"]
            else:
                rs = await asyncio.wait_for(
                    asyncio.gather(*(run_one(a, inp, self.timeout_s) for a in self.agents)), timeout=guard
                )
                results = {r.agent: r for r in rs}
        except TimeoutError:
            results = {}
        for a in self.agents:  # any missing agent => neutral, flagged
            if a.name not in results:
                inp.degraded.add(f"agent:{a.name}")
                results[a.name] = neutral(
                    a.name, "agent timed out", timed_out=True, duration_ms=self.timeout_s * 1000
                )
        return results
