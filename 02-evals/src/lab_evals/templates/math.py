"""Arithmetic: a word problem of two to four steps, answered on a last ``Answer: <number>`` line.

Six kinds: prices with a discount, travel time, scaling a recipe, stock, sharing a bill and the
area of a floor. Each states the unit of the answer, asks for times in minutes, and holds one
number the answer doesn't need, so using every number in sight fails. All names, shops and
places are invented.

A writer draws one ``Problem`` from the rng and computes its answer in ``Decimal`` from the same
values the text is built from. ``draw`` draws again until every ``Decimal`` step was exact, the
answer is above 0 with at most two decimals, and it is not one of the numbers in the prompt.
"""

import random
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal, Inexact, localcontext

from lab_evals.templates import Draft, Template

SCORER = "number_match"
MAX_TOKENS = 1024
TOLERANCE = "0"

MAX_TRIES = 1000
"""How many problems ``draw`` draws from one writer before it gives up."""

FIRST_NAMES = (
    "Ada", "Bram", "Cleo", "Dov", "Elsa", "Finn", "Greta", "Hugo",
    "Ines", "Jory", "Kaia", "Lev", "Mira", "Nils", "Odile", "Pim",
)  # fmt: skip
SHOPS = (
    "Fernhollow Market", "Brackwater Grocers", "Tidewell Pantry", "Pellmarsh Corner Shop",
    "Quillby General Store", "Gorsebrook Emporium",
)  # fmt: skip
TOWNS = (
    "Vellmoor", "Ostlebury", "Penmarrow", "Quillby", "Fennick Cross", "Harrowmere",
    "Brackwater", "Calvet Down",
)  # fmt: skip
CAFES = (
    "the Larkhollow Café", "the Gorsebrook Diner", "the Quillby Bistro", "the Tidewell Tearoom",
    "the Marrowby Grill",
)  # fmt: skip
GOODS = (
    ("notebook", "notebooks"), ("candle", "candles"), ("tea towel", "tea towels"),
    ("flower pot", "flower pots"), ("mug", "mugs"), ("ball of wool", "balls of wool"),
)  # fmt: skip
DISHES = ("pancakes", "scones", "biscuits", "muffins", "flapjacks", "bread rolls")
STOCK = (
    ("jars", "honey"), ("tins", "beans"), ("bags", "rice"), ("boxes", "tea"),
    ("bottles", "apple juice"), ("packets", "oats"),
)  # fmt: skip
ROOMS = ("kitchen", "hallway", "study", "spare room", "workshop", "utility room")
SPEEDS = (40, 48, 60, 72, 80, 100)
"""Multiples of 4 km/h, so a whole number of quarter hours is a whole number of kilometres."""

_NUMBER = re.compile(r"[0-9]+(?:\.[0-9]+)?")
_CENT = Decimal("0.01")


@dataclass(frozen=True, kw_only=True)
class Problem:
    """One word problem and its answer."""

    story: str
    question: str
    unit: str
    """What the answer is counted in: ``euros``, ``minutes``, ``square metres``."""
    answer: Decimal
    unused: str
    """The number in the story that the answer doesn't need, as it is written there."""


def prompt(problem: Problem) -> str:
    return (
        f"{problem.story} {problem.question}\n\n"
        f"Give the answer in {problem.unit}. Work it out step by step, then end with a last "
        "line of the form `Answer: <number>`."
    )


def decimal_text(value: Decimal) -> str:
    """``value`` as ``number_match`` reads it: no exponent and no trailing zeros, ``12.5``."""
    if value == value.to_integral_value():
        return str(int(value))
    return format(value.normalize(), "f")


def numbers(text: str) -> tuple[Decimal, ...]:
    """Every number written in ``text``, in order."""
    return tuple(Decimal(found) for found in _NUMBER.findall(text))


def usable(problem: Problem) -> bool:
    """The answer is above 0, has at most two decimals, and isn't a number in the prompt."""
    answer = problem.answer
    if answer <= 0 or answer != answer.quantize(_CENT):
        return False
    return answer not in numbers(prompt(problem))


Writer = Callable[[random.Random], Problem]


def draw(writer: Writer, rng: random.Random) -> Problem:
    """The first ``usable`` problem ``writer`` draws in which every ``Decimal`` step is exact.

    Raises ValueError after MAX_TRIES problems without one.
    """
    for _ in range(MAX_TRIES):
        with localcontext() as context:
            context.traps[Inexact] = True
            try:
                problem = writer(rng)
            except Inexact:
                continue
        if usable(problem):
            return problem
    raise ValueError(f"{writer.__name__}: no usable problem in {MAX_TRIES} tries")


def draft(problem: Problem) -> Draft:
    """The question that asks for ``problem``'s answer."""
    return Draft(
        prompt=prompt(problem),
        expected={"value": decimal_text(problem.answer), "tolerance": TOLERANCE},
        scorer=SCORER,
        max_tokens=MAX_TOKENS,
    )


# --- drawing values ---------------------------------------------------------------------------


def _pick(rng: random.Random, options: Sequence[str]) -> str:
    return options[rng.randrange(len(options))]


def _tenths(rng: random.Random, low: int, high: int) -> Decimal:
    """A number from ``low / 10`` to ``(high - 1) / 10``, in steps of 0.1."""
    return Decimal(rng.randrange(low, high)) / 10


def _euros(value: Decimal) -> str:
    """``€12`` or ``€12.50``."""
    if value == value.to_integral_value():
        return f"€{int(value)}"
    return f"€{value.quantize(_CENT)}"


# --- the problems -----------------------------------------------------------------------------


def discount(rng: random.Random) -> Problem:
    """Several of one item, one of another, a percentage off the bill. Unused: the card's age."""
    name, shop = _pick(rng, FIRST_NAMES), _pick(rng, SHOPS)
    (_, many), (one, _) = rng.sample(GOODS, 2)
    count = rng.randint(2, 6)
    price, other = (_tenths(rng, 15, 200) for _ in range(2))
    percent = rng.choice((10, 15, 20, 25, 30))
    years = rng.randint(2, 12)
    story = (
        f"At {shop}, {name} buys {count} {many} at {_euros(price)} each and one {one} for "
        f"{_euros(other)}. {name} has had a loyalty card there for {years} years, and it takes "
        f"{percent}% off the whole bill."
    )
    return Problem(
        story=story,
        question=f"How much does {name} pay?",
        unit="euros",
        answer=(count * price + other) * (100 - percent) / 100,
        unused=str(years),
    )


def travel(rng: random.Random) -> Problem:
    """Two legs at two speeds and a stop in between. Unused: the size of the fuel tank."""
    name = _pick(rng, FIRST_NAMES)
    start, middle, end = rng.sample(TOWNS, 3)
    first_speed, second_speed = rng.sample(SPEEDS, 2)
    first_km = first_speed * 15 * rng.randint(2, 8) // 60
    second_km = second_speed * 15 * rng.randint(1, 6) // 60
    stop = rng.choice((10, 15, 20, 25, 30, 40))
    tank = rng.randrange(35, 70)
    story = (
        f"{name} drives {first_km} km from {start} to {middle} at an average of {first_speed} "
        f"km/h, stops in {middle} for {stop} minutes, then drives {second_km} km on to {end} at "
        f"an average of {second_speed} km/h. The car's fuel tank holds {tank} litres."
    )
    minutes = Decimal(first_km) * 60 / first_speed + stop + Decimal(second_km) * 60 / second_speed
    return Problem(
        story=story,
        question=f"How many minutes does the whole trip from {start} to {end} take, stop included?",
        unit="minutes",
        answer=minutes,
        unused=str(tank),
    )


def recipe(rng: random.Random) -> Problem:
    """Scale a recipe's flour and take off what is in the cupboard. Unused: the sugar."""
    name, dish = _pick(rng, FIRST_NAMES), _pick(rng, DISHES)
    base = rng.choice((4, 6, 8, 10, 12))
    flour = base * rng.randrange(15, 60, 5)
    sugar = rng.randrange(40, 300, 10)
    wanted = rng.randint(base + 2, base * 4)
    have = 10 * rng.randrange(1, flour * wanted // base // 10)
    story = (
        f"A recipe for {base} {dish} uses {flour} g of flour and {sugar} g of sugar. {name} "
        f"wants to make {wanted} {dish} and has {have} g of flour in the cupboard."
    )
    return Problem(
        story=story,
        question=f"How many more grams of flour does {name} need to buy?",
        unit="grams",
        answer=Decimal(flour) / base * wanted - have,
        unused=str(sugar),
    )


def stock(rng: random.Random) -> Problem:
    """A storeroom sells some each day, then a delivery comes. Unused: the shelf space."""
    shop, town = _pick(rng, SHOPS), _pick(rng, TOWNS)
    unit, goods = STOCK[rng.randrange(len(STOCK))]
    daily = rng.randint(8, 40)
    days = rng.randint(3, 7)
    start = daily * days + rng.randint(10, 200)
    crates = rng.randint(2, 9)
    per_crate = rng.choice((12, 18, 24, 30, 36, 48))
    space = rng.randrange(800, 2000, 50)
    story = (
        f"The {shop} storeroom in {town} holds {start} {unit} of {goods} on Monday morning. It "
        f"sells {daily} {unit} a day for the next {days} days. Then a delivery brings {crates} "
        f"crates of {per_crate} {unit} each. The storeroom has shelf space for {space} {unit}."
    )
    return Problem(
        story=story,
        question=f"How many {unit} of {goods} are in the storeroom after the delivery?",
        unit=unit,
        answer=Decimal(start) - daily * days + crates * per_crate,
        unused=str(space),
    )


def bill(rng: random.Random) -> Problem:
    """Food and drinks plus a tip, split evenly. Unused: the walk from the station."""
    cafe = _pick(rng, CAFES)
    people = rng.randint(3, 6)
    walk = rng.randint(4, 25)
    food = _tenths(rng, 300, 2000)
    drinks = _tenths(rng, 80, 600)
    tip = rng.choice((10, 15, 20))
    story = (
        f"{people} friends have dinner at {cafe}, a {walk}-minute walk from the station. The "
        f"food comes to {_euros(food)} and the drinks to {_euros(drinks)}. They add a {tip}% "
        "tip to the whole bill and split it evenly."
    )
    return Problem(
        story=story,
        question="How much does each friend pay?",
        unit="euros",
        answer=(food + drinks) * (100 + tip) / 100 / people,
        unused=str(walk),
    )


def area(rng: random.Random) -> Problem:
    """A floor less the part a cupboard stands on. Unused: the height of the ceiling."""
    name, room = _pick(rng, FIRST_NAMES), _pick(rng, ROOMS)
    length, width = _tenths(rng, 30, 90), _tenths(rng, 25, 60)
    deep, wide = _tenths(rng, 5, 15), _tenths(rng, 8, 20)
    height = _tenths(rng, 23, 32)
    story = (
        f"The floor of {name}'s {room} is a rectangle {length} m long and {width} m wide, under "
        f"a ceiling {height} m high. A built-in cupboard stands on a {wide} m by {deep} m part "
        f"of the floor. {name} wants to cover the rest of the floor with cork tiles."
    )
    return Problem(
        story=story,
        question="How many square metres of floor need tiles?",
        unit="square metres",
        answer=length * width - wide * deep,
        unused=str(height),
    )


WRITERS: tuple[Writer, ...] = (discount, travel, recipe, stock, bill, area)
"""What each template writes, in the order of TEMPLATES."""


def _template(writer: Writer) -> Template:
    def template(rng: random.Random) -> Draft:
        return draft(draw(writer, rng))

    template.__name__ = writer.__name__
    template.__doc__ = writer.__doc__
    return template


TEMPLATES: tuple[Template, ...] = tuple(_template(writer) for writer in WRITERS)
