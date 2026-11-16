# WordFreq — Plan

A tiny command-line tool and library that reports the most frequent words in text.

## Requirements
- Python 3.11+, standard library only. Package at `project-source/wordfreq/` with `wordfreq/core.py`
  and a CLI `python -m wordfreq [--top N] [--ignore-case] [--stopwords FILE] [FILE ...]` (stdin when no FILE).
- `count_words(text: str, ignore_case: bool = False, stopwords: set[str] | None = None) -> dict[str, int]`:
  words are runs of letters, digits and apostrophes inside words (`don't` is one word); punctuation splits words.
- `top_words(counts: dict[str, int], n: int) -> list[tuple[str, int]]`: highest count first, ties alphabetical.
- CLI prints one `word<TAB>count` per line; exit code 2 with a clear message on a missing file.
- Tests with pytest under `project-source/wordfreq/tests/`.

## Milestones
1. M1 Core library + CLI + tests.
