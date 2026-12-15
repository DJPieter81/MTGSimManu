"""A spell countered as it is cast has still been cast: every cast trigger
it names triggers (CR 601.2i, 603.2, 603.3).

A cast-triggered counter (Chalice of the Void, Vexing Bauble) triggers on
the same event as every other cast trigger; it counters the spell when it
resolves, which does not undo the cast. So prowess pumps, a watcher's cast
trigger fires, and the cast is the Nth spell of its kind for an ordinal
head ("if it's the second creature spell you cast this turn").

The engine's rule: `CastManager.cast_spell` runs one cast-trigger pass
(`_cast_trigger_pass`: prowess-like watchers, the cast carrier and the
legacy branches, the spell's own cast trigger) for every cast, the countered
one included.

The defect: the counter branch returned before that pass, so a countered
spell set off only storm and cascade. It still counted in the turn's cast
tally, so an ordinal head missed the whole turn. Found by the GZ/OC
rules-lens review. Class: every cast-trigger watcher in the pool (hundreds)
against every cast-triggered counter (Chalice, Bauble, Boromir ...).
Card names are fixture carriers.
"""
from __future__ import annotations

import random

from engine.cards import CardInstance
from engine.game_state import GameState, Phase


def _add(game, card_db, name, controller, zone="battlefield"):
    card = CardInstance(template=card_db.get_card(name), owner=controller,
                        controller=controller,
                        instance_id=game.next_instance_id(), zone=zone)
    card._game_state = game
    if zone == "battlefield":
        card.enter_battlefield()
        card.summoning_sick = False
    getattr(game.players[controller], zone).append(card)
    return card


def _board(card_db):
    game = GameState(rng=random.Random(0))
    game.active_player = game.priority_player = 0
    game.current_phase = Phase.MAIN1
    game.turn_number = 5
    for _ in range(4):
        _add(game, card_db, "Forest", 0)
        _add(game, card_db, "Mountain", 0)
    chalice = _add(game, card_db, "Chalice of the Void", 1)
    chalice.other_counters["charge"] = 2
    return game


def _cast(game, card_db, name, targets=()):
    spell = _add(game, card_db, name, 0, "hand")
    assert game.cast_spell(0, spell, list(targets))
    while not game.stack.is_empty:
        game.resolve_stack()
    return spell


def test_a_countered_creature_spell_still_counts_for_a_graveyard_return(
        card_db):
    game = _board(card_db)
    vine = _add(game, card_db, "Vengevine", 0, "graveyard")
    game.callbacks.choose_optional_effect = lambda *a, **k: True
    first = _cast(game, card_db, "Grizzly Bears")
    assert first.zone == "graveyard", "Chalice countered it"
    _cast(game, card_db, "Grizzly Bears")
    assert vine.zone == "battlefield"


def test_a_countered_noncreature_spell_still_pumps_a_prowess_creature(
        card_db):
    game = _board(card_db)
    chalice = next(c for c in game.players[1].battlefield
                   if c.name == "Chalice of the Void")
    chalice.other_counters["charge"] = 1          # counters mana value 1
    monk = _add(game, card_db, "Monastery Swiftspear", 0)
    before = monk.power
    bolt = _cast(game, card_db, "Lightning Bolt", [-2])
    assert bolt.zone == "graveyard" and game.players[1].life == 20, \
        "Chalice countered the Bolt"
    assert monk.power == before + 1, "prowess triggered on the cast"


# ── The rules audit (CR 603.3) ────────────────────────────────────────

import pytest  # noqa: E402


@pytest.fixture
def audit(monkeypatch):
    monkeypatch.setenv("MTG_RULES_AUDIT", "1")
    from engine import rules_audit
    rules_audit.reset()
    yield rules_audit
    rules_audit.reset()


def _pass_violations(audit):
    return [f for f in audit.drain()
            if f["rule"] == "603.3/cast_triggers_on_every_cast"
            and f["kind"] == "violation"]


def test_the_audit_is_silent_when_a_countered_cast_runs_its_triggers(
        card_db, audit):
    game = _board(card_db)
    _cast(game, card_db, "Grizzly Bears")
    assert not _pass_violations(audit)


def test_the_audit_fires_when_a_countered_cast_skips_its_triggers(
        card_db, audit, monkeypatch):
    from engine.cast_manager import CastManager
    # The defect, restored: the counter branch runs no pass.
    monkeypatch.setattr(CastManager, "_cast_trigger_pass",
                        staticmethod(lambda game, idx, card: None))
    game = _board(card_db)
    _cast(game, card_db, "Grizzly Bears")
    assert _pass_violations(audit)


def test_a_spell_countered_as_it_is_cast_does_not_trigger_its_own_graveyard_ability(
        card_db):
    # The cast triggers trigger at the cast event (CR 601.2i, 603.2), while
    # the spell is on the stack -- where its graveyard-only ability does not
    # function (CR 113.6k). Being countered afterwards puts it into the
    # graveyard too late to see its own cast.
    game = _board(card_db)
    chalice = next(c for c in game.players[1].battlefield
                   if c.name == "Chalice of the Void")
    chalice.other_counters["charge"] = 4
    game.callbacks.choose_optional_effect = lambda *a, **k: True
    _cast(game, card_db, "Grizzly Bears")
    vine = _cast(game, card_db, "Vengevine")
    assert vine.zone == "graveyard", "countered, and it did not return itself"
