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
    "status": {"type": "string", "enum": ["done", "blocked", "not_needed"],
               "description": "not_needed = the repo already satisfies every acceptance criterion; explain why in summary"},
    "summary": {"type": "string", "description": "<=1200 chars handoff summary: what was built, where, how to use it"},
    "files_changed": {"type": "array", "items": {"type": "string"}},
    "tests_run": {"type": "array", "items": {"type": "string"}},
    "test_results": {"type": "string"},
    "proposals": {"type": "array", "items": _proposal},
    "requests": {"type": "array", "items": _request},
    "blockers": {"type": "array", "items": {"type": "string"}},
    "learnings": {"type": "array", "description": "durable facts/conventions/gotchas future agents should know (max 3)",
                  "items": {"type": "object", "properties": {"text": {"type": "string"},
                                                             "scope": {"type": "string", "enum": ["department", "project"]}},
                            "required": ["text"]}},
    "questions": {"type": "array", "description": "questions for the human Project Owner (use sparingly)", "items": {
        "type": "object", "properties": {
            "question": {"type": "string"}, "context": {"type": "string"},
            "options": {"type": "array", "items": {"type": "string"}},
            "recommendation": {"type": "string", "description": "the option you would pick and why"},
            "blocking": {"type": "boolean", "description": "true only if you cannot continue without the answer"}},
        "required": ["question", "blocking"]}}},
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
        "complexity": {"type": "integer", "minimum": 1, "maximum": 5},
        "paths": {"type": "array", "items": {"type": "string"}, "description": "files/dirs this subtask will touch"}},
        "required": ["ref", "title", "description", "agent", "acceptance"]}},
    "hire": {"type": "array", "description": "new specialists for your department, only if no roster member fits",
             "items": {"type": "object", "properties": {"id": {"type": "string"}, "title": {"type": "string"},
                                                        "focus": {"type": "string"}}, "required": ["id", "title", "focus"]}},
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
            "depends_on": {"type": "array", "items": {"type": "string"}},
            "paths": {"type": "array", "items": {"type": "string"},
                      "description": "files/dirs the task will create or modify; lets non-overlapping tasks run in parallel"}},
            "required": ["ref", "title", "description", "department", "acceptance", "risk", "complexity"]}}},
        "required": ["id", "title", "tasks"]}}},
    "required": ["summary", "milestones"]}


SUPERVISOR = {"type": "object", "properties": {
    "decision": {"type": "string", "enum": ["APPROVED", "REJECTED"]},
    "summary": {"type": "string"},
    "issues": {"type": "array", "items": _issue}},
    "required": ["decision", "summary", "issues"]}

CONFLICT = {"type": "object", "properties": {
    "status": {"type": "string", "enum": ["resolved", "blocked"]},
    "summary": {"type": "string"}}, "required": ["status", "summary"]}


TRIAGE = {"type": "object", "properties": {
    "decision": {"type": "string", "enum": ["answer", "human"]},
    "answer": {"type": "string", "description": "when decision=answer: what the agent should do"},
    "reason": {"type": "string"},
    "question": {"type": "string", "description": "when decision=human: the question rewritten for the owner"},
    "context": {"type": "string"}, "options": {"type": "array", "items": {"type": "string"}},
    "recommendation": {"type": "string"}},
    "required": ["decision", "reason"]}
