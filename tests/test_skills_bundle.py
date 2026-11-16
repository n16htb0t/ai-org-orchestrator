"""The default skills bundle: parses, is assigned consistently, ships into new org repos, reaches agents."""
import tomllib
from pathlib import Path

import pytest

from orchestrator.registry.registry import PKG_CONFIG, Registry
from orchestrator.scaffold.scaffold import scaffold
from orchestrator.skills.skills import Skills, parse

BUNDLE = PKG_CONFIG / "skills"
SKILL_FILES = sorted(BUNDLE.glob("*/SKILL.md"))
CODE_DEPTS = ["backend", "frontend", "api", "ai-engineering", "data-engineering", "devops", "merger-integration"]


def bundled_names():
    return {parse(p, PKG_CONFIG).name for p in SKILL_FILES}


def dept_skills():
    return {d["id"]: d.get("skills", []) for d in tomllib.loads((PKG_CONFIG / "departments.toml").read_text())["department"]}


@pytest.mark.parametrize("path", SKILL_FILES, ids=lambda p: p.parent.name)
def test_every_bundled_skill_parses_with_name_and_description(path):
    s = parse(path, PKG_CONFIG)
    assert s is not None
    assert s.name == path.parent.name
    assert len(s.description) > 20 and not s.description.startswith((">", "|"))   # no unparsed YAML block scalars


def test_expected_skills_are_bundled_with_notices():
    assert {"test-driven-development", "systematic-debugging", "verification-before-completion", "writing-plans",
            "requesting-code-review", "receiving-code-review", "brainstorming", "impeccable",
            "ponytail", "ponytail-review"} <= bundled_names()
    notices = (BUNDLE / "THIRD_PARTY_NOTICES.md").read_text()
    for needle in ("MIT License", "Apache License", "github.com/obra/superpowers", "github.com/pbakaus/impeccable",
                   "github.com/DietrichGebert/ponytail"):
        assert needle in notices


def test_department_skills_all_exist_in_bundle():
    have = bundled_names()
    assigned = {s for skills in dept_skills().values() for s in skills}
    assert assigned and assigned <= have, assigned - have


def test_assignments():
    ds = dept_skills()
    for d in CODE_DEPTS:
        assert {"test-driven-development", "systematic-debugging", "verification-before-completion",
                "receiving-code-review", "ponytail"} <= set(ds[d]), d
    assert "ponytail" in ds["maintenance"]
    assert "impeccable" in ds["frontend"] and "impeccable" in ds["ux-design"]
    assert {"systematic-debugging", "verification-before-completion", "ponytail-review"} <= set(ds["qa"])
    assert {"requesting-code-review", "ponytail-review"} <= set(ds["reviewer"])
    assert "writing-plans" in ds["project-management"]
    assert "brainstorming" in ds["product"]


def test_no_bundled_file_references_impeccable_launcher():
    assert not (BUNDLE / "impeccable" / "scripts").exists()
    offenders = [str(p) for p in BUNDLE.rglob("*") if p.is_file() and "scripts/impeccable" in p.read_text(errors="ignore")]
    assert offenders == []


def _org(tmp_path):
    plan = tmp_path / "PLAN.md"
    plan.write_text("# P\n\nplan\n")
    repo = tmp_path / "org"
    reg = scaffold(repo, plan, "P")
    return repo, plan, reg


def test_scaffold_copies_skills_and_keeps_existing(tmp_path):
    repo, plan, _ = _org(tmp_path)
    sk = repo / ".ai-org" / "config" / "skills"
    for p in SKILL_FILES:
        assert (sk / p.parent.name / "SKILL.md").read_text() == p.read_text()
    assert (sk / "THIRD_PARTY_NOTICES.md").exists()
    assert (sk / "systematic-debugging" / "root-cause-tracing.md").exists()
    assert (sk / "impeccable" / "reference" / "craft-floor.md").exists()
    # a project's own edits survive a second scaffold run
    (sk / "ponytail" / "SKILL.md").write_text("---\nname: ponytail\ndescription: customised by the project\n---\n")
    scaffold(repo, plan, "P")
    assert "customised by the project" in (sk / "ponytail" / "SKILL.md").read_text()


def test_backend_agent_sees_tdd_in_skill_index(tmp_path):
    repo, _, _ = _org(tmp_path)
    reg = Registry.load(repo / ".ai-org" / "config" / "departments.toml")
    policy = tomllib.loads((repo / ".ai-org" / "config" / "policy.toml").read_text())
    dept = reg.departments["backend"]
    text = Skills(repo, policy, reg).render(dept.specialists[0], dept)
    assert "test-driven-development" in text
    assert ".ai-org/config/skills/test-driven-development/SKILL.md" in text
    assert "ponytail" in text
    # the index must fit the per-prompt skills budget (prompts.system_prompt truncates at 1500 chars)
    for d in reg.departments.values():
        assert len(Skills(repo, policy, reg).render(d.lead, d)) <= 1500, d.id
