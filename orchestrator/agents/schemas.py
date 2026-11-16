"""Structured output contracts for every agent interaction."""

_proposal = {"type": "object", "properties": {
    "title": {"type": "string"}, "problem": {"type": "string"}, "recommendation": {"type": "string"},
    "evidence": {"type": "string"}, "impact": {"type": "string"}, "cost": {"type": "string"},
    "risks": {"type": "string"}, "dependencies": {"type": "string"}},
    "required": ["title", "problem", "recommendation"]}

_request = {"type": "object", "properties": {
    "to_department": {"type": "string"}, "title": {"type": "string"}, "description": {"type": "string"},
    "blocking": {"type": "boolean"}},
    "required": ["to_department", "title", "description"]}

WORK = {"type": "object", "properties": {
    "status": {"type": "string", "enum": ["done", "blocked"]},
    "summary": {"type": "string", "description": "<=1200 chars handoff summary: what was built, where, how to use it"},
    "files_changed": {"type": "array", "items": {"type": "string"}},
    "tests_run": {"type": "array", "items": {"type": "string"}},
    "test_results": {"type": "string"},
    "proposals": {"type": "array", "items": _proposal},
    "requests": {"type": "array", "items": _request},
    "blockers": {"type": "array", "items": {"type": "string"}}},
    "required": ["status", "summary", "files_changed"]}

_issue = {"type": "object", "properties": {
    "severity": {"type": "string", "enum": ["P0", "P1", "P2", "P3", "P4"]},
    "title": {"type": "string"}, "detail": {"type": "string"}, "steps": {"type": "string"},
    "expected": {"type": "string"}, "actual": {"type": "string"}, "evidence": {"type": "string"},
    "requirement": {"type": "string"}, "file": {"type": "string"}},
    "required": ["severity", "title", "detail"]}

QA_GATE = {"type": "object", "properties": {
    "decision": {"type": "string", "enum": ["PASS", "FAIL"]},
    "summary": {"type": "string"},
    "tests_run": {"type": "array", "items": {"type": "string"}},
    "acceptance_verified": {"type": "array", "items": {"type": "object", "properties": {
        "criterion": {"type": "string"}, "verified": {"type": "boolean"}, "evidence": {"type": "string"}},
        "required": ["criterion", "verified"]}},
    "issues": {"type": "array", "items": _issue}},
    "required": ["decision", "summary", "issues"]}

REVIEW_GATE = {"type": "object", "properties": {
    "decision": {"type": "string", "enum": ["APPROVED", "APPROVED_WITH_CHANGES", "REJECTED"]},
    "summary": {"type": "string"},
    "issues": {"type": "array", "items": _issue}},
    "required": ["decision", "summary", "issues"]}

DECOMPOSE = {"type": "object", "properties": {
    "summary": {"type": "string"},
    "subtasks": {"type": "array", "items": {"type": "object", "properties": {
        "ref": {"type": "string"}, "title": {"type": "string"}, "description": {"type": "string"},
        "agent": {"type": "string", "description": "specialist id from your roster"},
        "acceptance": {"type": "array", "items": {"type": "string"}},
        "depends_on": {"type": "array", "items": {"type": "string"}, "description": "refs of sibling subtasks"},
        "complexity": {"type": "integer", "minimum": 1, "maximum": 5}},
        "required": ["ref", "title", "description", "agent", "acceptance"]}},
    "requests": {"type": "array", "items": _request}},
    "required": ["summary", "subtasks"]}

PLAN = {"type": "object", "properties": {
    "summary": {"type": "string"},
    "milestones": {"type": "array", "items": {"type": "object", "properties": {
        "id": {"type": "string"}, "title": {"type": "string"},
        "tasks": {"type": "array", "items": {"type": "object", "properties": {
            "ref": {"type": "string"}, "title": {"type": "string"}, "description": {"type": "string"},
            "department": {"type": "string"}, "agent": {"type": "string"},
            "stage": {"type": "string"}, "risk": {"type": "string", "enum": ["low", "medium", "high", "critical"]},
            "complexity": {"type": "integer", "minimum": 1, "maximum": 5},
            "acceptance": {"type": "array", "items": {"type": "string"}},
            "requirements": {"type": "array", "items": {"type": "string"}},
            "depends_on": {"type": "array", "items": {"type": "string"}}},
            "required": ["ref", "title", "description", "department", "acceptance", "risk", "complexity"]}}},
        "required": ["id", "title", "tasks"]}}},
    "required": ["summary", "milestones"]}
