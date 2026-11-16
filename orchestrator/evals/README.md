# evals
`orch eval`: builds the reference plans in `suites/<name>/PLAN.md` end to end in a throwaway org and scores the result with `hidden_tests/` the agents never see. Results append to `evals/results.jsonl` at the repo root.
