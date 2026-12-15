"""LE-E1: Grafdigger's Cage continuous-effect gate.

Oracle text:
    "Creature cards in graveyards and libraries can't enter the
     battlefield. Players can't cast spells from graveyards or
     libraries."

1. Cage stops a creature card entering the battlefield FROM a graveyard
   or a library. It does not stop Living End: Living End exiles the
   graveyard creatures first and puts them onto the battlefield from
   EXILE (CR 101.2: the prohibition names its zones; unit LE-C1 corrected
   the earlier reading, which this file used to endorse).
2. ``can_cast`` must reject casting a spell whose zone is ``graveyard``
   or ``library`` (flashback/escape/etc.) while Cage is active.

Diagnostic: docs/diagnostics/2026-04-24_living_end_consolidated_findings.md
(LE-E1).

The gate is oracle-driven -- it matches the continuous-effect oracle
pattern "creature cards in graveyards" + "can't enter the battlefield",
so any functional reprint also gets gated without code changes.
"""
from __future__ import annotations

import random

import pytest

from engine.cards import CardInstance
from engine.game_state import GameState
from engine.stack import StackItem, StackItemType


def _put_in_graveyard(game, card_db, name, controller):
    tmpl = card_db.get_card(name)
    assert tmpl is not None, f"missing card: {name}"
    card = CardInstance(
        template=tmpl,
        owner=controller,
        controller=controller,
        instance_id=game.next_instance_id(),
        zone="graveyard",
    )
    card._game_state = game
    game.players[controller].graveyard.append(card)
    return card


def _put_on_battlefield(game, card_db, name, controller):
    tmpl = card_db.get_card(name)
    assert tmpl is not None, f"missing card: {name}"
    card = CardInstance(
        template=tmpl,
        owner=controller,
        controller=controller,
        instance_id=game.next_instance_id(),
        zone="battlefield",
    )
    card._game_state = game
    card.enter_battlefield()
    game.players[controller].battlefield.append(card)
    return card


def _resolve_living_end(game, card_db, controller):
    spell = CardInstance(template=card_db.get_card("Living End"),
                         owner=controller, controller=controller,
                         instance_id=game.next_instance_id(), zone="stack")
    spell._game_state = game
    game.stack.items.append(StackItem(item_type=StackItemType.SPELL,
                                      source=spell, controller=controller,
                                      targets=[]))
    game.resolve_stack()


class TestLivingEndUnderGrafdiggersCage:
    """Living End returns its cards from exile, which Cage does not
    cover."""

    def test_cards_living_end_exiled_return_despite_the_cage(self, card_db):
        game = GameState(rng=random.Random(0))
        _put_on_battlefield(game, card_db, "Grafdigger's Cage", 1)
        gy_creatures = [
            _put_in_graveyard(game, card_db, "Striped Riverwinder", 0),
            _put_in_graveyard(game, card_db, "Architects of Will", 0),
            _put_in_graveyard(game, card_db, "Curator of Mysteries", 0),
        ]
        _resolve_living_end(game, card_db, 0)
        for creature in gy_creatures:
            assert creature in game.players[0].battlefield, (
                f"{creature.name} entered from exile; Cage names only "
                f"graveyards and libraries")

    def test_no_cage_allows_living_end(self, card_db):
        game = GameState(rng=random.Random(0))
        gy_creatures = [
            _put_in_graveyard(game, card_db, "Striped Riverwinder", 0),
            _put_in_graveyard(game, card_db, "Architects of Will", 0),
            _put_in_graveyard(game, card_db, "Curator of Mysteries", 0),
        ]
        _resolve_living_end(game, card_db, 0)
        for creature in gy_creatures:
            assert creature in game.players[0].battlefield
            assert creature not in game.players[0].graveyard

    def test_cage_still_stops_a_creature_entering_from_a_graveyard(
            self, card_db):
        """The prohibition itself is untouched: a creature card moved from
        a graveyard straight to the battlefield is refused."""
        game = GameState(rng=random.Random(0))
        _put_on_battlefield(game, card_db, "Grafdigger's Cage", 0)
        wraith = _put_in_graveyard(game, card_db, "Striped Riverwinder", 0)
        assert not game.zone_mgr.move_card(game, wraith, "graveyard",
                                           "battlefield")
        assert wraith in game.players[0].graveyard


class TestCastFromGraveyardGatedByGrafdiggersCage:
    """Cage's second clause: players can't cast spells from graveyards
    or libraries. can_cast must reject such casts while Cage is in
    play."""

    def test_cant_cast_from_graveyard_with_cage(self, card_db):
        """Any card with zone=='graveyard' must fail can_cast when Cage
        is in play. We exercise the flashback path (has_flashback on the
        instance, as granted by Past in Flames in gameplay) since no
        creature with intrinsic flashback exists in the current DB; the
        Cage gate is the same for any graveyard-cast route."""
        game = GameState(rng=random.Random(0))

        # P2 controls Cage
        _put_on_battlefield(game, card_db, "Grafdigger's Cage", 1)

        card = _put_in_graveyard(game, card_db, "Faithful Mending", 0)
        card.has_flashback = True

        # Faithful Mending flashback cost = 1WU. Mix of Islands and
        # Plains covers the colour requirement with plenty of generic.
        for land_name in ("Island", "Island", "Island",
                          "Plains", "Plains", "Plains"):
            land_tmpl = card_db.get_card(land_name)
            land = CardInstance(
                template=land_tmpl,
                owner=0,
                controller=0,
                instance_id=game.next_instance_id(),
                zone="battlefield",
            )
            land._game_state = game
            land.enter_battlefield()
            game.players[0].battlefield.append(land)

        # can_cast from graveyard with Cage → False
        assert game.can_cast(0, card) is False, (
            f"can_cast returned True for {card.name} from GY with "
            f"Grafdigger's Cage in play on opponent."
        )

    def test_can_cast_from_graveyard_without_cage(self, card_db):
        """Regression: same setup without Cage → can_cast returns True
        (flashback spell is legal)."""
        game = GameState(rng=random.Random(0))

        card = _put_in_graveyard(game, card_db, "Faithful Mending", 0)
        card.has_flashback = True

        for land_name in ("Island", "Island", "Island",
                          "Plains", "Plains", "Plains"):
            land_tmpl = card_db.get_card(land_name)
            land = CardInstance(
                template=land_tmpl,
                owner=0,
                controller=0,
                instance_id=game.next_instance_id(),
                zone="battlefield",
            )
            land._game_state = game
            land.enter_battlefield()
            game.players[0].battlefield.append(land)

        assert game.can_cast(0, card) is True, (
            f"can_cast returned False for {card.name} from GY without "
            f"Cage — flashback should be legal."
        )
