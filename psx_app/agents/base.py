"""Optional "agents": extra analysts the user can switch on. An agent only ever gives an opinion about one stock; it
never places an order. Where the user turns one on, the opinion is shown in the Agent lab and can be used as an extra
check before the auto-buy scanner buys."""


class AgentError(Exception):
    """The agent could not give an answer (not installed, not enough data...). Always safe to show to the user."""


class Agent:
    id = ""
    name = ""
    description = ""
    strategies = []          # [{"id","label","about"}] the agent can run
    limits = ""              # plain-language caveats shown next to every result

    def available(self):
        """(ok, reason). Reason is shown to the user when the agent cannot run."""
        return True, ""

    def evaluate(self, symbol, **params):
        """Return a JSON-safe dict: verdict, score, rating, reasons, plus agent-specific details. Raise AgentError."""
        raise NotImplementedError

    def info(self):
        ok, reason = self.available()
        return {"id": self.id, "name": self.name, "description": self.description, "available": ok, "reason": reason,
                "strategies": self.strategies, "limits": self.limits}
