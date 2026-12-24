"""The recorded scenario: one EU checkout incident handled by all three agents.

``STEPS`` is the provider-neutral script of what the model decides at each turn. The cassettes in
tests/cassettes/llm encode the same decisions in each provider's wire format (see synthesize_cassettes.py),
so a correct pair of adapters must turn both cassettes back into ``EXPECTED_TOOL_CALLS``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from athena.samples import SAMPLE_TASK

TASK = SAMPLE_TASK

RESEARCH_INSTRUCTIONS = (
    "Find the runbook guidance and any past incidents for EU checkout payment timeouts, including the severity "
    "the policy assigns."
)
OPERATOR_INSTRUCTIONS = (
    "Open a high-severity ticket for the payments service about EU checkout payment timeouts (runbook RB-PAY-007, "
    "PSP failover recommended), and post a short summary to the incidents channel."
)
RESEARCH_REPORT = (
    "Findings: runbook RB-PAY-007 covers checkout payment timeouts. Diagnosis: compare primary and secondary PSP "
    "latency per region; mitigation: fail the region over to the secondary PSP. POL-SEV-001 and RB-PAY-007 rate "
    "this high: more than 5% of checkouts in one region failing for 10 minutes or longer. Owner: payments. "
    "Sources: rb-pay-007-checkout-payment-timeouts, pol-sev-001-severity-policy. No similar past incident found."
)
OPERATOR_REPORT = "Opened the payments ticket and posted the summary to the incidents channel."
FINAL_ANSWER = (
    "EU checkout failures come from payment timeouts at the primary PSP (runbook RB-PAY-007). A high-severity "
    "ticket is open for the payments team and the incidents channel has been notified. Recommended mitigation: "
    "fail the EU region over to the secondary PSP."
)
TICKET_ARGS = {
    "title": "EU checkout failing with payment timeouts",
    "description": (
        "Since 09:00 UTC EU checkouts fail with payment timeouts. RB-PAY-007 points to a degraded primary PSP; the "
        "recommended mitigation is failover to the secondary PSP. Severity high per POL-SEV-001."
    ),
    "severity": "high",
    "service": "payments",
}
NOTIFICATION_ARGS = {
    "channel": "incidents",
    "message": (
        "High-severity incident: EU checkout failing with payment timeouts since 09:00 UTC. Payments ticket opened; "
        "RB-PAY-007 recommends PSP failover."
    ),
}


@dataclass(frozen=True)
class Step:
    agent: str
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    text: str = ""
    reasoning: str = ""


# Keyed by (agent, number of tool calls already in that agent's conversation): unique for this scenario.
STEPS: dict[tuple[str, int], Step] = {
    ("supervisor", 0): Step(
        "supervisor",
        calls=[("delegate", {"agent": "researcher", "instructions": RESEARCH_INSTRUCTIONS})],
        reasoning="Research first: find the runbook and severity before acting.",
    ),
    ("researcher", 0): Step(
        "researcher",
        calls=[
            ("search_knowledge_base", {"query": "checkout payment timeouts EU PSP"}),
            ("search_memory", {"query": "EU checkout payment timeout incident"}),
        ],
        reasoning="Search runbooks and past incidents in parallel.",
    ),
    ("researcher", 2): Step("researcher", text=RESEARCH_REPORT, reasoning="Summarize the runbook and policy."),
    ("supervisor", 1): Step(
        "supervisor",
        calls=[("delegate", {"agent": "operator", "instructions": OPERATOR_INSTRUCTIONS})],
        reasoning="Severity is high; the operator should open the ticket and notify.",
    ),
    ("operator", 0): Step(
        "operator",
        calls=[("create_ticket", TICKET_ARGS), ("send_notification", NOTIFICATION_ARGS)],
        reasoning="Both actions are needed; propose them together for one approval.",
    ),
    ("operator", 2): Step("operator", text=OPERATOR_REPORT, reasoning="Report what was done."),
    ("supervisor", 2): Step(
        "supervisor", calls=[("finish", {"answer": FINAL_ANSWER})], reasoning="Task complete; answer the requester."
    ),
}

# The normalized tool-call sequence both providers must produce, in order.
EXPECTED_TOOL_CALLS: list[tuple[str, str, dict[str, Any]]] = [
    ("supervisor", "delegate", {"agent": "researcher", "instructions": RESEARCH_INSTRUCTIONS}),
    ("researcher", "search_knowledge_base", {"query": "checkout payment timeouts EU PSP"}),
    ("researcher", "search_memory", {"query": "EU checkout payment timeout incident"}),
    ("supervisor", "delegate", {"agent": "operator", "instructions": OPERATOR_INSTRUCTIONS}),
    ("operator", "create_ticket", TICKET_ARGS),
    ("operator", "send_notification", NOTIFICATION_ARGS),
    ("supervisor", "finish", {"answer": FINAL_ANSWER}),
]
EXPECTED_LLM_CALLS = len(STEPS)

AGENT_TAGS = {
    "ATHENA supervisor agent.": "supervisor",
    "ATHENA researcher agent.": "researcher",
    "ATHENA operator agent.": "operator",
}


class FakeSearch:
    """Stand-in for ChromaDB in in-process tests. Returns realistic results for the scenario."""

    def __init__(self, knowledge: list[dict[str, Any]] | None = None) -> None:
        self.knowledge = knowledge
        self.queries: list[tuple[str, str]] = []
        self.memory_owners: list[str | None] = []

    def search_knowledge(self, query: str) -> list[dict[str, Any]]:
        self.queries.append(("knowledge", query))
        if self.knowledge is not None:
            return self.knowledge
        return [
            {
                "doc_id": "rb-pay-007-checkout-payment-timeouts",
                "title": "RB-PAY-007 Checkout payment timeouts",
                "excerpt": "Checkout requests fail with PSP_TIMEOUT ... Fail over the affected region to the "
                "secondary PSP ... High: more than 5% of checkouts in a region fail for 10 minutes or longer.",
                "distance": 0.41,
            },
            {
                "doc_id": "pol-sev-001-severity-policy",
                "title": "POL-SEV-001 Incident severity policy",
                "excerpt": "high | A core flow (checkout, login, search) is failing for one region ...",
                "distance": 0.77,
            },
        ]

    def search_memory(self, query: str, owner: str | None = None) -> list[dict[str, Any]]:
        self.queries.append(("memory", query))
        self.memory_owners.append(owner)
        return []


class FakeMemory:
    def __init__(self) -> None:
        self.documents: dict[str, str] = {}
        self.metadata: dict[str, dict[str, Any]] = {}

    def remember_run(self, run_id: str, document: str, metadata: dict[str, Any]) -> None:
        self.documents[run_id] = document
        self.metadata[run_id] = metadata
