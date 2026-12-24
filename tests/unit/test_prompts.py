"""System prompts: the supervisor answers build and demo requests with a page the console can preview."""

from athena.graph import prompts


def test_each_prompt_still_starts_with_the_agent_name_the_replay_matcher_keys_on():
    assert prompts.SUPERVISOR.splitlines()[0] == "ATHENA supervisor agent."
    assert prompts.RESEARCHER.splitlines()[0] == "ATHENA researcher agent."
    assert prompts.OPERATOR.splitlines()[0] == "ATHENA operator agent."


def test_the_supervisor_answers_build_requests_with_one_self_contained_html_block():
    text = " ".join(prompts.SUPERVISOR.split())
    assert "one self-contained ```html block" in text
    assert "inline CSS and JavaScript" in text
    assert "no external URLs, CDNs or network calls" in text
    assert "in the finish answer" in text


def test_the_supervisor_keeps_its_two_tools_and_the_security_rules():
    assert "call exactly one tool" in " ".join(prompts.SUPERVISOR.split())
    assert prompts.SECURITY_RULES in prompts.SUPERVISOR
