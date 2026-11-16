# agents
Prompts and structured-output schemas for every agent interaction.
- `prompts.py`: system prompt (role, org rules, owner directives, skills index) and task tails (work, decompose, plan, discovery, QA, review, security, supervisor, conflict, scout).
- `schemas.py`: JSON schemas the agents must return (WORK, QA_GATE, REVIEW_GATE, DECOMPOSE, PLAN, SUPERVISOR, CONFLICT).
