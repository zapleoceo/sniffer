"""Имена типов техники для строгого фильтра: что узнаётся и что не путается (без базы)."""

import re

import pytest

from sniffer.domain.motorbike_models import (
    BODY_ELECTRIC,
    BODY_MANUAL,
    BODY_SCOOTER,
    BODY_TYPES,
    BODY_UNDERBONE,
    FILTER_NAMES,
    MOTORBIKE_MODELS,
    body_name_pattern,
)
from sniffer.search.intake_rules import parse_query


def _bodies(text: str) -> set[str]:
    found = set()
    for body in BODY_TYPES:
        pattern = body_name_pattern(body)
        if pattern and re.search(pattern, text.lower().replace("_", " ").replace("-", " ")):
            found.add(body)
    return found


@pytest.mark.parametrize(
    ("text", "body"),
    [
        *((name, BODY_SCOOTER) for name in ("NVX155", "Honda PCX 125", "ADV 350", "air_blade")),
        *((name, BODY_SCOOTER) for name in ("airblade2009", "Yamaha Nouvo 5", "Nuovo", "Vision")),
        *((name, BODY_SCOOTER) for name in ("Vespa 300", "atilla_king", "Attila", "SH 350i")),
        *((name, BODY_SCOOTER) for name in ("Suzuki Hayate", "Impulse 125", "SYM Shark", "NMAX")),
        *((name, BODY_UNDERBONE) for name in ("Honda Wave", "Dream", "Sirius", "future_fi")),
        ("Yamaha PG-1", BODY_UNDERBONE),
        *(
            (name, BODY_MANUAL)
            for name in ("Exciter 150", "GSXR150", "Winner X", "r15v2", "fz-16_v1", "FZS")
        ),
        *((name, BODY_MANUAL) for name in ("gn125", "GZ125HS", "Rebel 125", "Djebel 250", "MT-15")),
        *((name, BODY_MANUAL) for name in ("CBF125R", "win100", "KTM Duke 200", "GPX Legend 200")),
        ("VinFast Klara", BODY_ELECTRIC),
    ],
)
def test_name_has_exactly_one_body(text: str, body: str) -> None:
    assert _bodies(text) == {body}


@pytest.mark.parametrize("text", ["bike", "motorbike 150cc", "xe máy Honda", "мотоцикл", "window"])
def test_general_words_name_no_body(text: str) -> None:
    assert _bodies(text) == set()


def test_every_table_spelling_is_known_to_the_filter() -> None:
    for model in MOTORBIKE_MODELS:
        for spelling in model.spellings:
            assert _bodies(spelling) == {model.body}, spelling


def test_filter_names_add_no_facts_to_a_parsed_text() -> None:
    assert BODY_ELECTRIC not in FILTER_NAMES
    for name in ("Suzuki Hayate", "SYM Shark", "Suzuki GN125"):
        facts = parse_query(name, default_city="nha_trang").attributes
        assert facts.keys().isdisjoint({"transmission", "body_type"}), name
