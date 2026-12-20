"""Extraction: a short made-up text, and an instruction to return named fields as one JSON object.

Each text also holds a wrong candidate of the same type for at least one field, such as the old
date next to the new one, so copying the first match fails. The instruction says which one is
meant, and states every field's JSON type. All names, streets, towns and companies are invented.

A writer draws one ``Document`` from the rng: the text, the fields with their values, and the
wrong candidates. ``expected`` is built from the same values the text is built from.
"""

import datetime
import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from lab_evals.templates import Draft, Template

SCORER = "json_match"
MAX_TOKENS = 200

FIRST_NAMES = (
    "Ada", "Bram", "Cleo", "Dov", "Elsa", "Finn", "Greta", "Hugo",
    "Ines", "Jory", "Kaia", "Lev", "Mira", "Nils", "Odile", "Pim",
)  # fmt: skip
SURNAMES = (
    "Ambermoss", "Brindlecombe", "Copperleigh", "Dunmerrow", "Fenwhistle", "Gorsebrook",
    "Larkhollow", "Marrowby", "Nettlefold", "Pennyfold", "Quillfeather", "Thistlewood",
)  # fmt: skip
COMPANIES = (
    "Fernhollow Garden Supplies", "Brackwater Tool Works", "Quillby & Sons Hardware",
    "Tidewell Home Goods", "Pellmarsh Stationers", "Corrowlane Kitchenware",
)  # fmt: skip
STREETS = (
    "Larkspur Lane", "Tidewell Road", "Gorsebrook Street", "Mallowmere Avenue",
    "Quarnwick Close", "Fennick Row", "Ambergate Way", "Pellow Crescent",
)  # fmt: skip
TOWNS = (
    "Vellmoor", "Ostlebury", "Penmarrow", "Quillby", "Fennick Cross", "Harrowmere",
    "Brackwater", "Calvet Down",
)  # fmt: skip
HOTELS = (
    "the Gorsebrook Inn", "Harrowmere Lodge", "Vellmoor House", "the Tidewell Arms",
    "Ostlebury Court",
)  # fmt: skip
GOODS = (
    "garden trowel", "watering can", "box of plant labels", "pair of work gloves",
    "ball of twine", "bag of potting soil", "seed tray", "hand rake",
)  # fmt: skip
TEAMS = ("warehouse", "front desk", "garden design", "accounts", "events", "maintenance")
TASKS = (
    "send round the new rota", "order the extra shelving", "book the van for the move",
    "draft the spring newsletter", "collect three quotes for the roof",
    "update the visitor sign-in sheet",
)  # fmt: skip
APPLIANCES = ("dishwasher", "washing machine", "boiler", "fridge", "oven", "tumble dryer")
PARTS = ("drain pump", "door seal", "heating element", "thermostat", "fan motor", "control board")
TITLES = (
    "The Lantern Keeper of Vellmoor", "A Short History of Fennick Cross",
    "Moths of the Ostlebury Marshes", "Twelve Winters at Harrowmere",
    "The Copper Kettle Mystery", "Notes on Penmarrow Pottery",
)  # fmt: skip
MONTHS = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)  # fmt: skip

_FIRST_DAY = datetime.date(2025, 1, 1)
_DAYS = 730

Kind = Literal["string", "number", "date"]
Value = str | int | float
_TYPES: dict[Kind, str] = {"string": "string", "number": "number", "date": "string, YYYY-MM-DD"}


@dataclass(frozen=True, kw_only=True)
class Field:
    """One field the answer must hold."""

    name: str
    meaning: str
    """What the instruction says the field is."""
    kind: Kind
    value: Value


@dataclass(frozen=True, kw_only=True)
class Decoy:
    """A wrong candidate in the text: what copying it into ``field`` would give."""

    field: str
    shown: str
    """How it is written in the text."""
    value: Value


@dataclass(frozen=True, kw_only=True)
class Document:
    noun: str
    """What the text is, for the instruction: ``order confirmation``."""
    text: str
    fields: tuple[Field, ...]
    decoys: tuple[Decoy, ...]


def draft(document: Document) -> Draft:
    """The question that asks for ``document``'s fields."""
    asked = "\n".join(
        f'- "{field.name}": {field.meaning} ({_TYPES[field.kind]})' for field in document.fields
    )
    prompt = (
        f"Read the {document.noun} below. Return only a JSON object with exactly these fields:\n"
        f"{asked}\n"
        "Write nothing else.\n\n"
        f"---\n{document.text}\n---"
    )
    return Draft(
        prompt=prompt,
        expected={"value": {field.name: field.value for field in document.fields}},
        scorer=SCORER,
        max_tokens=MAX_TOKENS,
    )


# --- drawing values ---------------------------------------------------------------------------


def _people(rng: random.Random, count: int) -> list[str]:
    """``count`` different full names."""
    firsts = rng.sample(FIRST_NAMES, count)
    lasts = rng.sample(SURNAMES, count)
    return [f"{first} {last}" for first, last in zip(firsts, lasts, strict=True)]


def _day(rng: random.Random) -> datetime.date:
    return _FIRST_DAY + datetime.timedelta(days=rng.randrange(_DAYS))


def _later(day: datetime.date, rng: random.Random, low: int, high: int) -> datetime.date:
    return day + datetime.timedelta(days=rng.randint(low, high))


def _prose(day: datetime.date) -> str:
    """``7 March 2025``. Written out by hand, so the locale can't change it."""
    return f"{day.day} {MONTHS[day.month - 1]} {day.year}"


def _dollars(cents: int) -> str:
    return f"${cents // 100}.{cents % 100:02d}"


def _amount(cents: int) -> int | float:
    """The JSON number for ``cents``, in dollars: an integer when it is whole."""
    return cents // 100 if cents % 100 == 0 else cents / 100


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def _pick(rng: random.Random, options: Sequence[str]) -> str:
    return options[rng.randrange(len(options))]


# --- the documents ----------------------------------------------------------------------------


def order(rng: random.Random) -> Document:
    """An order confirmation that replaces a cancelled order. Wrong: its number, the subtotal."""
    company = _pick(rng, COMPANIES)
    (customer,) = _people(rng, 1)
    placed = _day(rng)
    number, cancelled = (f"ORD-{n}" for n in rng.sample(range(10000, 100000), 2))
    goods = rng.sample(GOODS, 2)
    quantities = [rng.randint(1, 5) for _ in goods]
    prices = [rng.randrange(150, 2500) for _ in goods]
    subtotal = sum(q * p for q, p in zip(quantities, prices, strict=True))
    shipping = rng.choice((395, 450, 595, 750))
    total = subtotal + shipping
    lines = "\n".join(
        f"{q} x {item} at {_dollars(p)} each"
        for q, item, p in zip(quantities, goods, prices, strict=True)
    )
    text = (
        f"{company}: order confirmation\n"
        f"Order {number}, placed on {_prose(placed)}, for {customer}.\n"
        f"This order replaces order {cancelled}, which was cancelled.\n"
        f"{lines}\n"
        f"Subtotal: {_dollars(subtotal)}\n"
        f"Shipping: {_dollars(shipping)}\n"
        f"Total: {_dollars(total)}"
    )
    return Document(
        noun="order confirmation",
        text=text,
        fields=(
            Field(
                name="order_number",
                meaning="the number of this order, not the cancelled one",
                kind="string",
                value=number,
            ),
            Field(
                name="customer", meaning="the customer's full name", kind="string", value=customer
            ),
            Field(
                name="placed_on",
                meaning="the date the order was placed",
                kind="date",
                value=placed.isoformat(),
            ),
            Field(
                name="total",
                meaning="the total in dollars, shipping included",
                kind="number",
                value=_amount(total),
            ),
        ),
        decoys=(
            Decoy(field="order_number", shown=cancelled, value=cancelled),
            Decoy(field="total", shown=_dollars(subtotal), value=_amount(subtotal)),
        ),
    )


def booking(rng: random.Random) -> Document:
    """A booking moved to new dates. Wrong: the old arrival and leaving dates."""
    reference = f"BK{rng.randrange(100000, 1000000)}"
    (guest,) = _people(rng, 1)
    hotel = _pick(rng, HOTELS)
    old_in = _day(rng)
    old_out = _later(old_in, rng, 1, 6)
    new_in = _later(old_out, rng, 1, 60)
    new_out = _later(new_in, rng, 1, 7)
    adults = rng.randint(1, 4)
    text = (
        f"Booking {reference} at {hotel}\n"
        f"Guest: {guest}\n"
        "Your booking has been moved at your request.\n"
        f"Old dates: arriving {_prose(old_in)}, leaving {_prose(old_out)}.\n"
        f"New dates: arriving {_prose(new_in)}, leaving {_prose(new_out)}.\n"
        f"Adults: {adults}"
    )
    return Document(
        noun="booking change",
        text=text,
        fields=(
            Field(
                name="reference", meaning="the booking reference", kind="string", value=reference
            ),
            Field(name="guest", meaning="the guest's full name", kind="string", value=guest),
            Field(
                name="check_in",
                meaning="the new arrival date",
                kind="date",
                value=new_in.isoformat(),
            ),
            Field(
                name="check_out",
                meaning="the new leaving date",
                kind="date",
                value=new_out.isoformat(),
            ),
            Field(name="adults", meaning="the number of adults", kind="number", value=adults),
        ),
        decoys=(
            Decoy(field="check_in", shown=_prose(old_in), value=old_in.isoformat()),
            Decoy(field="check_out", shown=_prose(old_out), value=old_out.isoformat()),
        ),
    )


def delivery(rng: random.Random) -> Document:
    """A delivery note. Wrong: the sender's town, the dispatch date."""
    note = f"DN-{rng.randrange(1000, 10000)}"
    sender = _pick(rng, COMPANIES)
    (recipient,) = _people(rng, 1)
    from_street, to_street = rng.sample(STREETS, 2)
    from_town, to_town = rng.sample(TOWNS, 2)
    from_number, to_number = rng.randint(1, 120), rng.randint(1, 120)
    parcels = rng.randint(1, 9)
    tenths = rng.randrange(5, 400)
    weight = tenths // 10 if tenths % 10 == 0 else tenths / 10
    dispatched = _day(rng)
    arrives = _later(dispatched, rng, 1, 5)
    text = (
        f"Delivery note {note}\n"
        f"From: {sender}, {from_number} {from_street}, {from_town}\n"
        f"To: {recipient}, {to_number} {to_street}, {to_town}\n"
        f"Parcels: {parcels}\n"
        f"Total weight: {tenths // 10}.{tenths % 10} kg\n"
        f"Dispatched: {dispatched.isoformat()}\n"
        f"Expected delivery: {arrives.isoformat()}"
    )
    return Document(
        noun="delivery note",
        text=text,
        fields=(
            Field(
                name="note_number", meaning="the delivery note number", kind="string", value=note
            ),
            Field(
                name="recipient",
                meaning="the recipient's full name",
                kind="string",
                value=recipient,
            ),
            Field(
                name="town",
                meaning="the town the parcels are going to",
                kind="string",
                value=to_town,
            ),
            Field(name="parcels", meaning="the number of parcels", kind="number", value=parcels),
            Field(name="weight_kg", meaning="the total weight in kg", kind="number", value=weight),
            Field(
                name="delivery_date",
                meaning="the expected delivery date",
                kind="date",
                value=arrives.isoformat(),
            ),
        ),
        decoys=(
            Decoy(field="town", shown=from_town, value=from_town),
            Decoy(
                field="delivery_date", shown=dispatched.isoformat(), value=dispatched.isoformat()
            ),
        ),
    )


def meeting(rng: random.Random) -> Document:
    """A meeting note where the next meeting moved. Wrong: its old date and room, a due date."""
    team = _pick(rng, TEAMS)
    present = _people(rng, rng.randint(3, 6))
    taker, owner = present[0], present[-1]
    held = _day(rng)
    task = _pick(rng, TASKS)
    due = _later(held, rng, 3, 20)
    old_next = _later(held, rng, 7, 14)
    new_next = _later(old_next, rng, 1, 6)
    old_room, new_room = (
        f"{letter}{rng.randrange(1, 30)}" for letter in rng.sample(("A", "B", "C", "D"), 2)
    )
    text = (
        f"Notes from the {team} team meeting, {held.isoformat()}\n"
        f"Taken by: {taker}\n"
        f"Present: {', '.join(present)}\n"
        f"- {owner} will {task} by {due.isoformat()}.\n"
        f"- The next meeting has moved from {old_next.isoformat()} in room {old_room} "
        f"to {new_next.isoformat()} in room {new_room}."
    )
    return Document(
        noun="meeting note",
        text=text,
        fields=(
            Field(
                name="meeting_date",
                meaning="the date of this meeting",
                kind="date",
                value=held.isoformat(),
            ),
            Field(name="note_taker", meaning="who took the notes", kind="string", value=taker),
            Field(
                name="present",
                meaning="how many people were present",
                kind="number",
                value=len(present),
            ),
            Field(
                name="next_meeting",
                meaning="the new date of the next meeting",
                kind="date",
                value=new_next.isoformat(),
            ),
            Field(
                name="room",
                meaning="the new room of the next meeting, such as A7",
                kind="string",
                value=new_room,
            ),
        ),
        decoys=(
            Decoy(field="next_meeting", shown=old_next.isoformat(), value=old_next.isoformat()),
            Decoy(field="room", shown=old_room, value=old_room),
        ),
    )


def repair(rng: random.Random) -> Document:
    """A repair ticket. Wrong: the customer's name, the report date, the labour cost."""
    ticket = f"RT-{rng.randrange(10000, 100000)}"
    customer, technician = _people(rng, 2)
    street, town = _pick(rng, STREETS), _pick(rng, TOWNS)
    house = rng.randint(1, 120)
    appliance, part = _pick(rng, APPLIANCES), _pick(rng, PARTS)
    reported = _day(rng)
    visited = _later(reported, rng, 1, 6)
    part_cents = rng.randrange(1500, 15000)
    hours = rng.randint(1, 4)
    rate = rng.choice((4500, 5250, 6000, 6800))
    labour = hours * rate
    total = part_cents + labour
    text = (
        f"Repair ticket {ticket}\n"
        f"Customer: {customer}, {house} {street}, {town}\n"
        f"Appliance: {appliance}\n"
        f"Reported by the customer on {_prose(reported)}.\n"
        f"Visited on {_prose(visited)} by technician {technician}.\n"
        f"Part replaced: {part}, {_dollars(part_cents)}\n"
        f"Labour: {_plural(hours, 'hour')} at {_dollars(rate)} per hour, {_dollars(labour)}\n"
        f"Total charged: {_dollars(total)}"
    )
    return Document(
        noun="repair ticket",
        text=text,
        fields=(
            Field(name="ticket", meaning="the ticket number", kind="string", value=ticket),
            Field(
                name="technician",
                meaning="the technician's full name",
                kind="string",
                value=technician,
            ),
            Field(
                name="visit_date",
                meaning="the date the technician visited",
                kind="date",
                value=visited.isoformat(),
            ),
            Field(name="part", meaning="the part replaced", kind="string", value=part),
            Field(
                name="total",
                meaning="the total charged in dollars",
                kind="number",
                value=_amount(total),
            ),
        ),
        decoys=(
            Decoy(field="technician", shown=customer, value=customer),
            Decoy(field="visit_date", shown=_prose(reported), value=reported.isoformat()),
            Decoy(field="total", shown=_dollars(labour), value=_amount(labour)),
        ),
    )


def library(rng: random.Random) -> Document:
    """An overdue notice for a renewed book. Wrong: the first due date, the daily fine."""
    town = _pick(rng, TOWNS)
    reader, author = _people(rng, 2)
    member = f"M{rng.randrange(100000, 1000000)}"
    title = _pick(rng, TITLES)
    borrowed = _day(rng)
    first_due = borrowed + datetime.timedelta(days=21)
    due = first_due + datetime.timedelta(days=14)
    days_late = rng.randint(2, 20)
    sent = due + datetime.timedelta(days=days_late)
    per_day = rng.choice((10, 15, 20, 25))
    fine = days_late * per_day
    text = (
        f"{town} Public Library: overdue notice, {sent.isoformat()}\n"
        f"Dear {reader},\n"
        f"Member number: {member}\n"
        f'The book "{title}" by {author} was borrowed on {borrowed.isoformat()} and first due '
        f"back on {first_due.isoformat()}. It was renewed once, and the new due date was "
        f"{due.isoformat()}.\n"
        f"It is now {days_late} days late. The fine is {_dollars(per_day)} per day, "
        f"{_dollars(fine)} so far."
    )
    return Document(
        noun="library notice",
        text=text,
        fields=(
            Field(name="member_number", meaning="the member number", kind="string", value=member),
            Field(name="title", meaning="the book's title", kind="string", value=title),
            Field(
                name="due_date",
                meaning="the due date after the renewal",
                kind="date",
                value=due.isoformat(),
            ),
            Field(
                name="days_late", meaning="how many days late it is", kind="number", value=days_late
            ),
            Field(
                name="fine",
                meaning="the fine so far in dollars",
                kind="number",
                value=_amount(fine),
            ),
        ),
        decoys=(
            Decoy(field="due_date", shown=first_due.isoformat(), value=first_due.isoformat()),
            Decoy(field="fine", shown=_dollars(per_day), value=_amount(per_day)),
        ),
    )


Writer = Callable[[random.Random], Document]

WRITERS: tuple[Writer, ...] = (order, booking, delivery, meeting, repair, library)
"""What each template writes, in the order of TEMPLATES."""


def _template(writer: Writer) -> Template:
    def template(rng: random.Random) -> Draft:
        return draft(writer(rng))

    template.__name__ = writer.__name__
    template.__doc__ = writer.__doc__
    return template


TEMPLATES: tuple[Template, ...] = tuple(_template(writer) for writer in WRITERS)
