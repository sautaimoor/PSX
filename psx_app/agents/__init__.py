"""Registry of optional agents. To add one: write a class in this package that derives from base.Agent and list it below."""
from . import base
from .base import AgentError
from .pybroker_agent import PyBrokerAgent

REGISTRY = {a.id: a() for a in (PyBrokerAgent,)}


def list_agents():
    return [a.info() for a in REGISTRY.values()]


def get(agent_id):
    if agent_id not in REGISTRY:
        raise AgentError("Unknown agent")
    return REGISTRY[agent_id]


def run(agent_id, symbol, **params):
    return get(agent_id).evaluate(symbol, **params)


def gate(agent_id, symbol, min_score):
    """Extra check before a buy. Returns (ok, reason, result). If the agent cannot answer, the answer is no: the stock is skipped."""
    try:
        r = run(agent_id, symbol)
    except AgentError as e:
        return False, f"{get(agent_id).name} could not check it: {e}", None
    if r["verdict"] in ("BUY", "HOLD") and r["score"] >= min_score:
        return True, f"{r['strategy_label']}: {r['verdict']}, track-record score {r['score']:g}", r
    why = r["meaning"] if r["verdict"] not in ("BUY", "HOLD") else f"track-record score {r['score']:g} is below {min_score:g}"
    return False, f"{get(agent_id).name}: {r['verdict']} - {why}", r
