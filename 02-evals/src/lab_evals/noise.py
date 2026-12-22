"""Noisy twins: each question again, as a person might type it in a hurry.

A noisy twin asks the same thing as its clean question, with the same expected answer and
scorer. Only the words a person would type are changed: the instructions and the question.
Typos, a lower-case sentence start, a dropped or doubled mark, a missing apostrophe and a few
common shortenings. Everything an answer depends on stays byte for byte as it was:

- pasted texts: the lines between two ``---`` lines, and the document after ``Document:`` up to
  the ``Question:`` line;
- anything with a digit in it, such as numbers, dates, times, prices and codes, and numbers
  written as words, such as ``three``, ``second`` and ``quarter``;
- capitalised words that don't start a sentence, such as names and places, and capitalised
  sentence starts that aren't common words, such as a name opening a sentence;
- anything in double quotes, backticks or parentheses, such as JSON field names, types and the
  ``Answer: <number>`` line;
- the rest of a line after ``exactly:``, such as the reply ``Not in the document.``;
- every word in the question's ``expected``, such as a banned or required word, except in a
  judge's rule, which describes the content and names no exact words;
- words of three letters or fewer, and words whose change could flip the meaning, such as
  ``not``, ``only``, ``most`` and ``least``.

``segment`` cuts a prompt into pieces that may change and pieces that may not. ``make_twin``
changes some of the first kind, and ``twin_problems`` checks a pair: it fails unless every
piece that may not change is in the noisy prompt, unchanged and in order. A twin is drawn from
its own seed, the split's seed and the clean question's id, so editing one question changes only
its own twin.
"""

import random
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal

from lab_evals.types import Case

SUFFIX = "-noisy"
"""A noisy twin's id is its clean question's id with this suffix."""

WORDS_PER_CHANGE = 10
"""One change per this many typed words, rounded, and at least one per prompt.

About one slip in ten words is what a fast typist leaves in a chat message that isn't read back:
enough that every noisy prompt is visibly careless, few enough that a person still reads it
without stopping. A higher rate tests reading garbage, not reading careless text.
"""

LOWER_STARTS = 0.5
"""The share of noisy prompts whose sentences all start in lower case. A person who doesn't
press shift does it everywhere, so it is one choice per prompt."""

KindName = Literal["fixed", "word", "start", "mark"]

START_WORDS = frozenset(
    """
    a an and answer at but by can could describe do does explain for from give how if imagine
    in is it list make name on please read reply return suggest summarize summarise tell that the
    then there this use what when where which who why work would write you your
    """.split()
)
"""Common words a sentence may start with. Only these may be lower-cased at a sentence start:
any other capitalised word may be a name."""

KEEP_WORDS = frozenset(
    """
    not no nor never none nothing nobody only exactly each every all any both either neither
    most least more less fewer than same different without except including included excluding
    before after first last total whole above below under over new old once twice
    """.split()
)
"""Words whose slip could change what is asked. They are never changed."""

NUMBER_WORDS = frozenset(
    """
    zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen
    fifteen sixteen seventeen eighteen nineteen twenty thirty forty fifty sixty seventy eighty
    ninety hundred thousand million billion second third fourth fifth sixth seventh eighth ninth
    tenth eleventh twelfth twentieth hundredth half halves quarter quarters dozen dozens double
    triple single pair couple
    """.split()
)
"""Numbers written as words, and ordinals: values, like numbers in digits. Never changed.

``first`` and ``once`` and ``twice`` are already in ``KEEP_WORDS``."""

SHORTENINGS: Mapping[str, str] = {
    "you": "u",
    "your": "ur",
    "please": "pls",
    "because": "bc",
    "people": "ppl",
    "though": "tho",
    "thanks": "thx",
}
"""Common chat shortenings, all lower case."""

_NEIGHBOURS: Mapping[str, str] = {
    "q": "wa", "w": "qes", "e": "wrd", "r": "etf", "t": "ryg", "y": "tuh", "u": "yij",
    "i": "uok", "o": "ipl", "p": "ol", "a": "qsz", "s": "awdz", "d": "sefx", "f": "drgc",
    "g": "fthv", "h": "gyjb", "j": "hukn", "k": "jilm", "l": "kop", "z": "asx", "x": "zsdc",
    "c": "xdfv", "v": "cfgb", "b": "vghn", "n": "bhjm", "m": "njk",
}  # fmt: skip
"""Keys next to each other on a QWERTY keyboard, for the typo that hits the wrong key."""

_TOKEN = re.compile(
    r'"[^"\n]*"'  # a quoted string
    r"|`[^`\n]*`"  # code
    r"|\([^)\n]*\)"  # anything in parentheses
    r"|\S*[0-9]\S*"  # anything with a digit, with what is attached to it
    r"|[A-Za-z]+(?:'[A-Za-z]+)?"  # a word, with an apostrophe inside
    r"|[ \t]+|\n"
    r"|."
)
_WORD = re.compile(r"[A-Za-z]+(?:'[A-Za-z]+)?")
_MARKS = frozenset(".,?")
_ENDS = frozenset(".?!:")
_EXACTLY = "exactly:"


@dataclass(frozen=True)
class Piece:
    text: str
    kind: KindName
    """``fixed`` never changes. ``word`` may get a typo, lose its apostrophe or be shortened.
    ``start`` is a capitalised common word that starts a sentence and may be lower-cased.
    ``mark`` is a full stop, comma or question mark after a word, which may be dropped or
    doubled."""


def keep_words(expected: Mapping[str, Any]) -> frozenset[str]:
    """Every word in ``expected``, lower-cased: an answer may have to hold or avoid them."""
    found: set[str] = set()

    def walk(value: Any) -> None:
        if isinstance(value, str):
            found.update(word.lower() for word in re.findall(r"[A-Za-z]+", value))
        elif isinstance(value, Mapping):
            for key, item in value.items():
                walk(key)
                walk(item)
        elif isinstance(value, list | tuple):
            for item in value:
                walk(item)

    if set(expected) == {"rubric"}:
        return frozenset()  # the judge's rule describes the content, it names no exact words
    walk(expected)
    return frozenset(found)


def _pasted_lines(lines: list[str]) -> set[int]:
    """The indices of the lines of pasted text, which never change."""
    pasted: set[int] = set()
    index = 0
    while index < len(lines):
        if lines[index] == "---":
            end = index + 1
            while end < len(lines) and lines[end] != "---":
                end += 1
            pasted.update(range(index, min(end, len(lines) - 1) + 1))
            index = end + 1
        elif lines[index] == "Document:":
            end = index + 1
            while end < len(lines) and not lines[end].startswith("Question:"):
                end += 1
            # The blank line before "Question:" belongs to the document.
            pasted.update(range(index, end))
            index = end
        else:
            index += 1
    return pasted


def typed_word_count(prompt: str) -> int:
    """How many words of ``prompt`` a person typed: those outside the pasted texts."""
    lines = prompt.split("\n")
    pasted = _pasted_lines(lines)
    return sum(
        len(_WORD.findall(line)) for number, line in enumerate(lines) if number not in pasted
    )


def segment(prompt: str, expected: Mapping[str, Any]) -> list[Piece]:
    """``prompt`` cut into pieces whose texts join back to it exactly."""
    keep = keep_words(expected)
    lines = prompt.split("\n")
    pasted = _pasted_lines(lines)
    pieces: list[Piece] = []
    at_start = True
    for number, line in enumerate(lines):
        if number:
            pieces.append(Piece("\n", "fixed"))
            at_start = True
        if number in pasted:
            if line:
                pieces.append(Piece(line, "fixed"))
            continue
        typed, cut, rest = line.partition(_EXACTLY)
        previous_word = False
        for match in _TOKEN.finditer(typed):
            text = match.group()
            kind: KindName = "fixed"
            is_word = text[0].isalpha() and text[0].isascii()
            if is_word:
                lower = text.lower()
                if text[0].isupper():
                    if (
                        at_start
                        and lower in START_WORDS
                        and lower not in keep
                        and text[1:] == text[1:].lower()
                    ):
                        kind = "start"
                elif lower in keep or lower in KEEP_WORDS or lower in NUMBER_WORDS:
                    kind = "fixed"
                elif lower in SHORTENINGS or "'" in text or (len(text) >= 4 and text.isalpha()):
                    kind = "word"
            elif text in _MARKS and previous_word:
                kind = "mark"
            pieces.append(Piece(text, kind))
            if not text.isspace():
                at_start = text[-1] in _ENDS and not is_word
                if text.startswith(("-", "*")) and len(text) == 1:
                    at_start = True  # a list item starts a sentence
            previous_word = is_word
        if cut:
            pieces.append(Piece(cut + rest, "fixed"))
            at_start = False
    return _merge_fixed(pieces)


def _merge_fixed(pieces: Iterable[Piece]) -> list[Piece]:
    merged: list[Piece] = []
    for piece in pieces:
        if piece.kind == "fixed" and merged and merged[-1].kind == "fixed":
            merged[-1] = Piece(merged[-1].text + piece.text, "fixed")
        else:
            merged.append(piece)
    return merged


def _typo(word: str, rng: random.Random) -> str:
    """One slip of the fingers inside ``word``, never on its first letter."""
    swaps = [i for i in range(1, len(word) - 1) if word[i] != word[i + 1]]
    kinds = ["neighbour", "drop", "double"] + (["swap"] if swaps else [])
    kind = rng.choice(kinds)
    if kind == "swap":
        i = rng.choice(swaps)
        return word[:i] + word[i + 1] + word[i] + word[i + 2 :]
    i = rng.randrange(1, len(word))
    if kind == "drop":
        return word[:i] + word[i + 1 :]
    if kind == "double":
        return word[: i + 1] + word[i] + word[i + 1 :]
    key = rng.choice(_NEIGHBOURS[word[i].lower()])
    return word[:i] + (key.upper() if word[i].isupper() else key) + word[i + 1 :]


def _change_word(word: str, rng: random.Random) -> str:
    if "'" in word:
        return word.replace("'", "")
    if word.lower() in SHORTENINGS and (len(word) < 4 or rng.random() < 0.5):
        return SHORTENINGS[word.lower()]
    # A slip must not make a word that changes what is asked, such as "then" into "ten".
    for _ in range(MAX_TYPO_DRAWS):
        changed = _typo(word, rng)
        if changed.lower() not in KEEP_WORDS | NUMBER_WORDS:
            return changed
    return word[:2] + word[1:]  # a doubled second letter can't be any of them


MAX_TYPO_DRAWS = 20
"""How many typos ``_change_word`` draws before it doubles the second letter instead."""


def _change_mark(mark: str, rng: random.Random) -> str:
    if mark == "?" and rng.random() < 0.5:
        return "??"
    return ""


def _seed(split_seed: int, case_id: str) -> str:
    return f"noise:{split_seed}:{case_id}"


def make_twin(case: Case, split_seed: int) -> Case:
    """The noisy twin of the clean question ``case``.

    Raises ValueError if ``case`` is itself noisy, or has no word that may change.
    """
    if case.noisy:
        raise ValueError(f"{case.id} is already a noisy twin")
    rng = random.Random(_seed(split_seed, case.id))
    pieces = segment(case.prompt, case.expected)
    typed_words = typed_word_count(case.prompt)
    changeable = [index for index, piece in enumerate(pieces) if piece.kind in ("word", "mark")]
    if not changeable:
        raise ValueError(f"{case.id} has no word that may change")
    count = min(len(changeable), max(1, round(typed_words / WORDS_PER_CHANGE)))
    chosen = set(rng.sample(changeable, count))
    lower_starts = rng.random() < LOWER_STARTS
    texts: list[str] = []
    for index, piece in enumerate(pieces):
        text = piece.text
        if index in chosen:
            text = _change_word(text, rng) if piece.kind == "word" else _change_mark(text, rng)
        elif piece.kind == "start" and lower_starts:
            text = text[0].lower() + text[1:]
        texts.append(text)
    return replace(
        case,
        id=case.id + SUFFIX,
        prompt="".join(texts),
        must_pass=False,
        twin=case.id,
    )


_GAP = r'[^\n0-9"`()]*?'
"""What a changeable piece may become: no line break, digit, quote, backtick or parenthesis."""


def twin_problems(clean: Case, noisy: Case) -> list[str]:
    """What is wrong with ``noisy`` as the noisy twin of ``clean``. Empty if nothing is."""
    wrong: list[str] = []
    if clean.noisy:
        wrong.append(f"twin {clean.id} is itself noisy")
    if noisy.id != clean.id + SUFFIX or noisy.twin != clean.id:
        wrong.append(f"a noisy twin of {clean.id} must have id {clean.id}{SUFFIX}")
    for name in ("category", "split", "scorer", "max_tokens", "expected"):
        if getattr(clean, name) != getattr(noisy, name):
            wrong.append(f"{name} differs from twin {clean.id}")
    if noisy.must_pass:
        wrong.append("a noisy twin is never must_pass")
    if noisy.prompt == clean.prompt:
        wrong.append(f"prompt is the same as twin {clean.id}'s")
    pattern = "".join(
        re.escape(piece.text) if piece.kind == "fixed" else _GAP
        for piece in segment(clean.prompt, clean.expected)
    )
    if re.fullmatch(pattern, noisy.prompt) is None:
        wrong.append(f"prompt changes text of twin {clean.id} that must stay as it is")
    return wrong
