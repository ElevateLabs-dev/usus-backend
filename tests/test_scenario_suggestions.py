# ruff: noqa: F811  (pytest fixtures shared with other tests)
"""AI-suggested scenarios from the knowledge base."""

import json

import pytest

from src.domains.knowledge import service as knowledge
from src.domains.scenarios import suggestions
from tests.test_knowledge_base import _upload, kb, make_docx  # noqa: F401
from tests.test_training_flow import (  # noqa: F401  (fixtures)
    _auth,
    _make_org,
    client,
    llm,
    session_factory,
)


def draft(name, situation, **extra):
    return {
        "name": name,
        "description": f"A customer asks about {name.lower()}.",
        "category": "policy_compliance",
        "difficulty": "beginner",
        "persona": "frustrated",
        "skills": ["policy", "not-a-skill"],
        "metrics": ["policy", "made_up"],
        "estimated_minutes": 10,
        "situation": situation,
        "trainee_objective": "Explain the policy and help the customer.",
        "important_information": [{"label": "Rule", "content": "30 days"}, "junk"],
        **extra,
    }


class FakeWriter:
    def __init__(self, scenarios):
        self.reply = json.dumps({"scenarios": scenarios})
        self.topics = None  # the AI picks no topics unless set
        self.prompts = []
        self.topic_prompts = []
        self.temperatures = []

    async def generate_response(self, system_prompt, messages, **kwargs):
        if system_prompt == suggestions._TOPICS_SYSTEM:
            self.topic_prompts.append(messages[0]["content"])
            return json.dumps({"topics": self.topics or []})
        self.prompts.append(messages[0]["content"])
        self.temperatures.append(kwargs.get("temperature"))
        return self.reply


@pytest.fixture
def writer(monkeypatch):
    fake = FakeWriter(
        [
            draft(
                "Late refund request",
                "The customer wants a refund 40 days after buying a kettle.",
            ),
            draft(
                "Late refund request again",
                "The customer wants a refund 40 days after buying a kettle.",
            ),
            draft(
                "Password reset by phone",
                "A caller asks the agent to read out the account password.",
            ),
            {"name": "x"},  # invalid, dropped
        ]
    )
    monkeypatch.setattr(suggestions, "_llm_provider", fake)
    return fake


async def test_needs_a_knowledge_base(client, session_factory, writer):
    await _make_org(session_factory)
    manager = await _auth(client, "manager@acme.com")
    response = await client.post(
        "/api/v1/scenarios/suggestions", json={"count": 2}, headers=manager
    )
    assert response.status_code == 400
    assert "knowledge base" in response.json()["detail"]


async def test_suggestions_are_valid_and_not_duplicates(
    client, session_factory, writer
):
    await _make_org(session_factory)
    manager = await _auth(client, "manager@acme.com")
    trainee = await _auth(client, "trainee@acme.com")
    await _upload(
        client,
        manager,
        "policy.docx",
        make_docx("Refunds within 30 days only.", "Never read out passwords."),
    )

    assert (
        await client.post("/api/v1/scenarios/suggestions", json={}, headers=trainee)
    ).status_code == 403

    response = await client.post(
        "/api/v1/scenarios/suggestions", json={"count": 3}, headers=manager
    )
    assert response.status_code == 200, response.text
    result = response.json()
    names = [s["name"] for s in result["suggestions"]]
    assert names == ["Late refund request", "Password reset by phone"]
    assert result["skipped_similar"] == 1
    first = result["suggestions"][0]
    assert first["skills"] == ["policy"]
    assert first["metrics"] == ["policy"]
    assert first["important_information"] == [{"label": "Rule", "content": "30 days"}]

    prompt = writer.prompts[-1]
    assert "Never read out passwords." in prompt
    assert "SaaS Subscription Cancellation" in prompt  # existing scenarios listed

    # A draft can be saved as is
    created = await client.post("/api/v1/scenarios/", json=first, headers=manager)
    assert created.status_code == 201, created.text

    # Now the saved one counts as existing
    again = (
        await client.post(
            "/api/v1/scenarios/suggestions", json={"count": 3}, headers=manager
        )
    ).json()
    assert [s["name"] for s in again["suggestions"]] == ["Password reset by phone"]


async def test_requested_category_and_metrics_win(client, session_factory, writer):
    await _make_org(session_factory)
    manager = await _auth(client, "manager@acme.com")
    await _upload(client, manager, "p.docx", make_docx("Refunds within 30 days."))

    response = await client.post(
        "/api/v1/scenarios/suggestions",
        json={"count": 1, "category": "empathy", "metrics": ["empathy", "clarity"]},
        headers=manager,
    )
    [only] = response.json()["suggestions"]
    assert only["category"] == "empathy"
    assert only["metrics"] == ["empathy", "clarity"]

    unknown = await client.post(
        "/api/v1/scenarios/suggestions", json={"metrics": ["nope"]}, headers=manager
    )
    assert unknown.status_code == 422


CONTENTS = "\n".join(
    ["Contents"] + [f"{n}. Section {n} ........ {n * 3}" for n in range(1, 41)]
)


def section(n, rule):
    return (
        f"Section {n}. {rule} Our agents follow this rule on every call and "
        "explain it to the customer in plain words, with the reason behind it, "
        "and they note the call in the customer record before they hang up."
    )


def handbook(*rules):
    return make_docx(
        CONTENTS, *(section(n, rule) for n, rule in enumerate(rules, start=1))
    )


def test_filler_passages_are_recognised():
    assert knowledge.is_filler(CONTENTS)
    assert knowledge.is_filler("Page 4")
    assert knowledge.is_filler("12 | 13 | 14 | 15 | 16 | 17 | 18 | 19 | 20 | 21 | 22")
    assert not knowledge.is_filler(section(1, "Refunds are given within 30 days."))


async def test_passages_cover_the_whole_document(client, session_factory, writer):
    tenant_id = await _make_org(session_factory)
    manager = await _auth(client, "manager@acme.com")
    rules = [f"Rule number {n} applies to orders." for n in range(1, 40)]
    rules[-1] = "Damaged parcels are replaced free of charge."
    await _upload(client, manager, "handbook.docx", handbook(*rules))

    async with session_factory() as db:
        passages = await knowledge.sample_passages(db, tenant_id, 4)
    assert len(passages) == 4
    assert "Contents" not in passages[0]
    assert "Damaged parcels" in passages[-1]  # the end, not just the start


async def test_scenarios_are_written_from_the_passages_of_each_topic(
    client, session_factory, writer
):
    await _make_org(session_factory)
    manager = await _auth(client, "manager@acme.com")
    rules = [f"Rule number {n} applies to orders." for n in range(1, 40)]
    rules[25] = "Refunds after 30 days need a manager's approval."
    rules[33] = "Agents never read out passwords over the phone."
    await _upload(client, manager, "handbook.docx", handbook(*rules))
    writer.topics = ["refunds after 30 days", "passwords over the phone"]

    response = await client.post(
        "/api/v1/scenarios/suggestions", json={"count": 2}, headers=manager
    )
    assert response.status_code == 200, response.text
    # Topics are picked from passages across the whole document
    overview = writer.topic_prompts[-1]
    assert "Contents" not in overview
    assert "Section 1." in overview and "Rule number 39" in overview
    prompt = writer.prompts[-1]
    assert "One scenario per topic: refunds after 30 days; passwords" in prompt
    assert "Refunds after 30 days need a manager's approval." in prompt
    assert "Agents never read out passwords over the phone." in prompt
    assert writer.temperatures[-1] == 0.4
