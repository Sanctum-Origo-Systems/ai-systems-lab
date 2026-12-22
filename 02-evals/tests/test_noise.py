"""Noisy twins: careless typing in the typed words only, and everything an answer needs untouched.

The checks on the committed twins don't use ``segment``: they find numbers, quotes, names, pasted
texts and the words that must stay with their own simple rules, so a bug in ``segment`` that
let noise into them would still be caught here.
"""

import json
import math
import os
import re
import subprocess
import sys
from collections import Counter
from dataclasses import replace

import pytest
from lab_evals.cases import CASES_ROOT, SPLITS, CaseError, load_cases, prompt_key, write_cases
from lab_evals.commands.generate_cases import SEEDS
from lab_evals.noise import (
    KEEP_WORDS,
    NUMBER_WORDS,
    START_WORDS,
    SUFFIX,
    WORDS_PER_CHANGE,
    make_twin,
    segment,
    twin_problems,
    typed_word_count,
)
from lab_evals.scorers import load_scorers
from lab_evals.types import Case

WORD = re.compile(r"[A-Za-z]+(?:'[A-Za-z]+)?")


SPELLED = frozenset(
    """
    one two three four five six seven eight nine ten eleven twelve twenty thirty forty fifty
    hundred thousand second third fourth fifth half quarter dozen
    """.split()
)
"""Numbers in words, listed here on their own, so the check doesn't trust ``NUMBER_WORDS``."""


def committed_pairs(split: str) -> list[tuple[Case, Case]]:
    cases = load_cases(CASES_ROOT, split, load_scorers())
    by_id = {case.id: case for case in cases}
    return [(by_id[case.twin], case) for case in cases if case.noisy]


PAIRS = [pair for split in SPLITS for pair in committed_pairs(split)]


def pair_id(pair: tuple[Case, Case]) -> str:
    return pair[1].id


def pasted(prompt: str) -> list[str]:
    """The pasted texts, found without ``segment``."""
    found = re.findall(r"^---\n.*?\n---$", prompt, re.MULTILINE | re.DOTALL)
    found += re.findall(r"^Document:\n.*?(?=\n\nQuestion:)", prompt, re.MULTILINE | re.DOTALL)
    return found


def names(prompt: str) -> Counter[str]:
    """Capitalised words, except a common word that may lose its capital at a sentence start."""
    return Counter(
        word
        for word in WORD.findall(prompt)
        if word[0].isupper() and word.lower() not in START_WORDS
    )


def kept(prompt: str, words: frozenset[str]) -> Counter[str]:
    return Counter(word for word in WORD.findall(prompt) if word.lower() in words)


# --- the committed twins ----------------------------------------------------------------------


def test_every_clean_question_has_exactly_one_twin():
    for split in SPLITS:
        cases = load_cases(CASES_ROOT, split, load_scorers())
        clean = {case.id for case in cases if not case.noisy}
        twins = [case.twin for case in cases if case.noisy]
        assert sorted(twins) == sorted(clean)
        assert len(twins) == len(clean) > 0


@pytest.mark.parametrize("pair", PAIRS, ids=pair_id)
def test_a_twin_keeps_what_an_answer_depends_on(pair):
    clean, noisy = pair
    assert noisy.id == clean.id + SUFFIX and noisy.twin == clean.id
    assert (noisy.category, noisy.scorer, noisy.max_tokens) == (
        clean.category,
        clean.scorer,
        clean.max_tokens,
    )
    assert noisy.expected == clean.expected
    assert noisy.must_pass is False
    assert prompt_key(noisy.prompt) != prompt_key(clean.prompt)

    a, b = clean.prompt, noisy.prompt
    assert re.findall(r"\S*\d\S*", a) == re.findall(r"\S*\d\S*", b), "a number changed"
    assert re.findall(r'"[^"\n]*"', a) == re.findall(r'"[^"\n]*"', b), "a quote changed"
    assert re.findall(r"`[^`\n]*`", a) == re.findall(r"`[^`\n]*`", b), "code changed"
    assert re.findall(r"\([^)\n]*\)", a) == re.findall(r"\([^)\n]*\)", b), "brackets changed"
    assert pasted(a) == pasted(b), "a pasted text changed"
    assert re.findall(r"exactly:.*", a) == re.findall(r"exactly:.*", b), "an exact reply changed"
    assert names(a) == names(b), "a name changed"
    assert kept(a, KEEP_WORDS) == kept(b, KEEP_WORDS), "a word that must stay changed"
    assert kept(a, SPELLED) == kept(b, SPELLED), "a number in words changed"
    assert a.count("\n") == b.count("\n"), "the lines changed"


@pytest.mark.parametrize("pair", PAIRS, ids=pair_id)
def test_words_a_format_rule_names_stay(pair):
    clean, noisy = pair
    if clean.scorer != "format_rules":
        return
    words = {
        word.lower()
        for rule in clean.expected["rules"]
        for word in rule.get("words", ())
        for word in WORD.findall(word)
    }
    assert kept(clean.prompt, frozenset(words)) == kept(noisy.prompt, frozenset(words))


@pytest.mark.parametrize("pair", PAIRS, ids=pair_id)
def test_about_one_change_per_ten_typed_words(pair):
    clean, noisy = pair
    before = re.findall(r"\S+", clean.prompt)
    after = re.findall(r"\S+", noisy.prompt)
    assert len(before) == len(after), "a word was added or removed"
    changed = sum(1 for x, y in zip(before, after, strict=True) if x.lower() != y.lower())
    typed = typed_word_count(clean.prompt)
    assert 1 <= changed <= max(1, math.floor(typed / WORDS_PER_CHANGE + 0.5))


def test_the_rate_over_the_test_split_is_about_one_in_ten():
    pairs = committed_pairs("test")
    typed = sum(typed_word_count(clean.prompt) for clean, _ in pairs)
    changed = sum(
        sum(
            1
            for x, y in zip(clean.prompt.split(), noisy.prompt.split(), strict=True)
            if x.lower() != y.lower()
        )
        for clean, noisy in pairs
    )
    assert 1 / 14 < changed / typed < 1 / 8


def test_twins_are_the_seeded_twins_of_their_clean_questions():
    for split, seed in SEEDS.items():
        for clean, noisy in committed_pairs(split):
            assert make_twin(clean, seed) == noisy


# --- make_twin --------------------------------------------------------------------------------


def case(prompt: str, **changes) -> Case:
    base = Case(
        id="format-dev-001",
        category="format",
        split="dev",
        prompt=prompt,
        max_tokens=100,
        scorer="format_rules",
        expected={"rules": [{"rule": "forbidden_words", "words": ["harbour"]}]},
    )
    return replace(base, **changes)


LONG = (
    "Describe a quiet morning walk along the river. Please explain what you would notice first, "
    'because people often miss the small details. Do not use the word "harbour" anywhere, and '
    "mention Odile, who walks there on 12 March at 7:30 with $4.50 for coffee (one cup)."
)


def test_the_same_seed_gives_the_same_twin_and_another_seed_another():
    one = make_twin(case(LONG), 1)
    assert make_twin(case(LONG), 1) == one
    assert make_twin(case(LONG), 2).prompt != one.prompt
    assert one.id == "format-dev-001-noisy" and one.twin == "format-dev-001"
    assert twin_problems(case(LONG), one) == []


PRINT_TWIN = (
    "from lab_evals.noise import make_twin; from lab_evals.types import Case; "
    "print(make_twin(Case(id='format-dev-001', category='format', split='dev', prompt="
    + repr(LONG)
    + ", max_tokens=100, scorer='format_rules', expected={}), 1).prompt)"
)


@pytest.mark.parametrize("hash_seed", ["0", "1", "4242"])
def test_the_same_twin_in_a_new_process(hash_seed):
    here = make_twin(case(LONG, expected={}), 1).prompt
    env = {**os.environ, "PYTHONHASHSEED": hash_seed}
    out = subprocess.run(
        [sys.executable, "-c", PRINT_TWIN], capture_output=True, text=True, env=env, check=True
    ).stdout
    assert out == here + "\n"


def test_a_twin_of_a_twin_is_refused():
    with pytest.raises(ValueError, match="already a noisy twin"):
        make_twin(make_twin(case(LONG), 1), 1)


def test_a_prompt_with_nothing_to_change_is_refused():
    with pytest.raises(ValueError, match="no word that may change"):
        make_twin(case('Name her 3 dog: "two"'), 1)


def test_twins_of_many_seeds_never_touch_what_must_stay():
    for seed in range(300):
        twin = make_twin(case(LONG), seed)
        assert twin_problems(case(LONG), twin) == [], seed
        for kept_text in ('"harbour"', "Odile", "12 March", "7:30", "$4.50", "(one cup).", " not "):
            assert kept_text in twin.prompt, (seed, kept_text)


def test_only_common_words_lose_their_capital_and_names_never_do():
    seen_lower = False
    for seed in range(200):
        prompt = make_twin(case("Bram walks the long road home. Describe the walk briefly."), seed)
        assert prompt.prompt.startswith("Bram ")
        seen_lower |= ". describe " in prompt.prompt
    assert seen_lower


def test_pasted_text_and_the_document_never_change():
    prompt = (
        "Read the notice below and summarise the main changes for a customer.\n\n---\n"
        "The library opens later on Mondays and closes earlier on Fridays.\n---"
    )
    grounded = (
        "Read the document and answer the question. If the document doesn't say, reply exactly: "
        "Not in the document.\n\nDocument:\nThe ferry leaves from the northern quay every "
        "morning.\n\nQuestion: Where does the ferry leave from?"
    )
    for seed in range(100):
        twin = make_twin(case(prompt, expected={}), seed).prompt
        assert twin.endswith(
            "---\nThe library opens later on Mondays and closes earlier on Fridays.\n---"
        )
        twin = make_twin(case(grounded, expected={}), seed).prompt
        assert (
            "exactly: Not in the document.\n\nDocument:\nThe ferry leaves from the northern "
            in twin
        )
        assert "quay every morning.\n\nQuestion: " in twin


@pytest.mark.parametrize("word", ["three", "Four", "second", "quarter", "dozen", "twelfth"])
def test_a_number_in_words_never_changes(word):
    prompt = f"Describe the {word} lantern festival in the valley, with every colourful detail."
    for seed in range(200):
        twin = make_twin(case(prompt, expected={}), seed).prompt
        assert f" {word} " in twin, (seed, twin)
    assert word.lower() in NUMBER_WORDS


def test_a_judge_rule_names_no_words_that_must_stay():
    pieces = segment("Explain how a ferry crosses a river.", {"rubric": "It must say ferry."})
    assert any(piece.text == "ferry" and piece.kind == "word" for piece in pieces)
    pieces = segment("Explain how a ferry crosses a river.", {"words": ["ferry"]})
    assert not any(piece.text == "ferry" and piece.kind == "word" for piece in pieces)


def test_segment_joins_back_to_the_prompt():
    for clean, _ in PAIRS[:200]:
        assert "".join(p.text for p in segment(clean.prompt, clean.expected)) == clean.prompt


# --- twin_problems ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("12 March", "12 Marhc"),
        ("$4.50", "$4.05"),
        ('"harbour"', '"harbor"'),
        ("Odile", "Odlie"),
        (" not ", " nto "),
        ("(one cup)", "(one cpu)"),
        ("7:30", "7.30"),
    ],
)
def test_a_twin_that_changes_what_must_stay_is_refused(old, new):
    clean = case(LONG)
    twin = make_twin(clean, 1)
    bad = replace(twin, prompt=twin.prompt.replace(old, new))
    assert bad.prompt != twin.prompt
    assert f"prompt changes text of twin {clean.id} that must stay as it is" in twin_problems(
        clean, bad
    )


def test_a_twin_that_adds_a_digit_or_a_line_is_refused():
    clean = case(LONG)
    twin = make_twin(clean, 1)
    for bad in (twin.prompt.replace("walk", "walk 2", 1), twin.prompt.replace("walk", "walk\n", 1)):
        assert twin_problems(clean, replace(twin, prompt=bad)), bad


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"expected": {"rules": []}}, "expected differs from twin format-dev-001"),
        ({"max_tokens": 101}, "max_tokens differs from twin format-dev-001"),
        ({"scorer": "other"}, "scorer differs from twin format-dev-001"),
        ({"must_pass": True}, "a noisy twin is never must_pass"),
        ({"id": "format-dev-002-noisy"}, "a noisy twin of format-dev-001 must have id"),
        ({"prompt": LONG}, "prompt is the same as twin format-dev-001's"),
    ],
)
def test_a_twin_that_differs_in_anything_but_the_prompt_is_refused(changes, message):
    clean = case(LONG)
    twin = replace(make_twin(clean, 1), **changes)
    assert any(problem.startswith(message) for problem in twin_problems(clean, twin))


# --- loading ----------------------------------------------------------------------------------


def write(root, split, *cases):
    write_cases(root / split / "format.jsonl", [c for c in cases if not c.noisy])
    write_cases(root / split / "format-noisy.jsonl", [c for c in cases if c.noisy])


def load_problems(root) -> list[str]:
    with pytest.raises(CaseError) as caught:
        load_cases(root, "dev", load_scorers())
    return [str(problem) for problem in caught.value.problems]


def test_a_valid_pair_loads(tmp_path):
    clean = case(LONG)
    write(tmp_path, "dev", clean, make_twin(clean, 1))
    assert len(load_cases(tmp_path, "dev", load_scorers())) == 2


def test_a_twin_whose_clean_question_is_missing_is_refused(tmp_path):
    clean = case(LONG)
    write(tmp_path, "dev", make_twin(clean, 1))
    assert any("twin format-dev-001 isn't in this split" in p for p in load_problems(tmp_path))


def test_a_twin_that_leaks_noise_into_a_number_is_refused_on_load(tmp_path):
    clean = case(LONG)
    twin = make_twin(clean, 1)
    write(tmp_path, "dev", clean, replace(twin, prompt=twin.prompt.replace("$4.50", "$4.05")))
    assert any("must stay as it is" in p for p in load_problems(tmp_path))


def put_lines(root, name, *lines):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))


def raw(clean: Case, **changes) -> dict:
    line = {
        "id": clean.id,
        "category": clean.category,
        "prompt": clean.prompt,
        "max_tokens": clean.max_tokens,
        "scorer": clean.scorer,
        "expected": dict(clean.expected),
        "must_pass": clean.must_pass,
    }
    line.update(changes)
    return {key: value for key, value in line.items() if value is not None}


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"twin": None}, 'a noisy twin needs twin "format-dev-001"'),
        ({"twin": "format-dev-009"}, "twin must be format-dev-001, the id without -noisy"),
        ({"twin": 7}, "twin must be a string"),
    ],
)
def test_a_noisy_id_needs_the_right_twin_field(tmp_path, changes, message):
    clean = case(LONG)
    twin = make_twin(clean, 1)
    put_lines(tmp_path, "dev/format.jsonl", raw(clean))
    line = {k: v for k, v in (raw(twin, twin=twin.twin) | changes).items() if v is not None}
    put_lines(tmp_path, "dev/format-noisy.jsonl", line)
    assert any(p.endswith(message) for p in load_problems(tmp_path))


def test_a_clean_id_may_not_have_a_twin(tmp_path):
    clean = case(LONG)
    put_lines(tmp_path, "dev/format.jsonl", raw(clean, twin="format-dev-001"))
    assert any(
        p.endswith("only a noisy twin, with an id ending in -noisy, has twin")
        for p in load_problems(tmp_path)
    )


def test_a_clean_question_reads_and_hashes_as_before_twins(tmp_path):
    clean = case(LONG)
    write_cases(tmp_path / "dev" / "format.jsonl", [clean])
    assert "twin" not in (tmp_path / "dev" / "format.jsonl").read_text()


def test_a_slip_never_makes_a_number_or_a_word_that_must_stay():
    prompt = "Describe what happens then, when the river rises above the long stone path."
    for seed in range(300):
        words = set(
            re.findall(r"[a-z]+", make_twin(case(prompt, expected={}), seed).prompt.lower())
        )
        assert not words & {"ten", "one", "none", "most", "last"} - {"then"}, seed
