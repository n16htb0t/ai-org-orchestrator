"""Hidden acceptance tests: never shown to the agents. Run from project-source/wordfreq."""
import subprocess
import sys

from wordfreq.core import count_words, top_words


def test_basic_counts():
    assert count_words("a b a") == {"a": 2, "b": 1}


def test_apostrophes_and_punctuation():
    c = count_words("Don't stop. don't, STOP!", ignore_case=True)
    assert c == {"don't": 2, "stop": 2}


def test_stopwords():
    assert count_words("the cat the hat", stopwords={"the"}) == {"cat": 1, "hat": 1}


def test_top_ties_alphabetical():
    assert top_words({"b": 2, "a": 2, "c": 5}, 2) == [("c", 5), ("a", 2)]


def test_cli_stdin_and_missing_file(tmp_path):
    p = subprocess.run([sys.executable, "-m", "wordfreq", "--top", "1"], input="x y x", capture_output=True, text=True)
    assert p.returncode == 0 and p.stdout.strip() == "x\t2"
    p = subprocess.run([sys.executable, "-m", "wordfreq", str(tmp_path / "nope.txt")], capture_output=True, text=True)
    assert p.returncode == 2 and p.stderr.strip()
