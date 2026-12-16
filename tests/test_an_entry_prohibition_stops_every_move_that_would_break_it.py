"""A static that forbids creature cards from entering the battlefield from
graveyards and libraries stops every move that would break it, whichever
effect makes the move (CR 101.2, 400.1, 614).

"Creature cards in graveyards and libraries can't enter the battlefield"
(Grafdigger's Cage) is a "can't": it beats every "can" -- a reanimation
spell, a card's own graveyard trigger, a library put, Living End.

The engine's rule: the one zone funnel (`ZoneManager.move_card`) refuses a
creature card's move to the battlefield from a graveyard or a library while
such a static is on the battlefield (`GameState._gy_reanimation_hate_source`,
the typed `prevents_graveyard_etb`). `PermanentEffects.reanimate` moves
through the funnel.

The defect: only two handlers asked the question (Goryo's Vengeance and
Living End), so a card's own graveyard trigger (unit GZ: Vengevine,
Silversmote Ghoul) and the generic reanimate path returned creatures
under the Cage. Found by the GZ rules-lens review.

Class: every effect that moves a creature card from a graveyard or library
to the battlefield (hundreds of pool cards); the prohibition is typed on
the static's side. Card names are fixture carriers.
"""
from __future__ import annotations

import random

import pytest

from engine.cards import CardInstance
from engine.game_state import GameState, Phase


def _game():
    game = GameState(rng=random.Random(0))
    game.active_player = game.priority_player = 0
    game.current_phase = Phase.MAIN1
    game.turn_number = 5
    return game


def _put(game, card_db, name, zone, idx=0):
    t = card_db.get_card(name)
    assert t is not None, name
    c = CardInstance(template=t, owner=idx, controller=idx,
                     instance_id=game.next_instance_id(), zone=zone)
    c._game_state = game
    if zone == "battlefield":
        c.enter_battlefield()
        c.summoning_sick = False
    getattr(game.players[idx], zone).append(c)
    return c


def _step(game, step, active=0):
    from engine.turn_clock import Clock, ClockEvent, emit
    game.active_player = game.priority_player = active
    game.current_phase = Phase(step)
    emit(game, ClockEvent(Clock.STEP_BEGINS, active, step=step))


def test_a_creature_card_cannot_enter_from_a_graveyard_under_the_static(
        card_db):
    game = _game()
    _put(game, card_db, "Grafdigger's Cage", "battlefield", idx=1)
    bear = _put(game, card_db, "Grizzly Bears", "graveyard")
    assert not game.zone_mgr.move_card(game, bear, "graveyard", "battlefield")
    assert bear.zone == "graveyard" and bear in game.players[0].graveyard


def test_a_creature_card_cannot_enter_from_a_library_under_the_static(
        card_db):
    game = _game()
    _put(game, card_db, "Grafdigger's Cage", "battlefield", idx=1)
    bear = _put(game, card_db, "Grizzly Bears", "library")
    assert not game.zone_mgr.move_card(game, bear, "library", "battlefield")
    assert bear.zone == "library"


def test_a_noncreature_card_is_not_stopped(card_db):
    game = _game()
    _put(game, card_db, "Grafdigger's Cage", "battlefield", idx=1)
    land = _put(game, card_db, "Forest", "graveyard")
    assert game.zone_mgr.move_card(game, land, "graveyard", "battlefield")
    assert land.zone == "battlefield"


def test_a_creature_card_from_the_hand_is_not_stopped(card_db):
    game = _game()
    _put(game, card_db, "Grafdigger's Cage", "battlefield", idx=1)
    bear = _put(game, card_db, "Grizzly Bears", "hand")
    assert game.zone_mgr.move_card(game, bear, "hand", "battlefield")


def test_a_cards_own_graveyard_trigger_does_not_return_it_under_the_static(
        card_db):
    game = _game()
    _put(game, card_db, "Grafdigger's Cage", "battlefield", idx=1)
    ghoul = _put(game, card_db, "Silversmote Ghoul", "graveyard")
    game.players[0].life_gained_this_turn = 3
    _step(game, "end_step")
    assert ghoul.zone == "graveyard"


def test_the_generic_reanimate_path_is_stopped(card_db):
    game = _game()
    _put(game, card_db, "Grafdigger's Cage", "battlefield", idx=1)
    bear = _put(game, card_db, "Grizzly Bears", "graveyard")
    game.reanimate(0, bear)
    assert bear.zone == "graveyard" and bear not in game.players[0].battlefield


def test_without_the_static_the_moves_happen(card_db):
    game = _game()
    bear = _put(game, card_db, "Grizzly Bears", "graveyard")
    game.reanimate(0, bear)
    assert bear.zone == "battlefield"


# ── The rules audit (CR 101.2) ────────────────────────────────────────

@pytest.fixture
def audit(monkeypatch):
    monkeypatch.setenv("MTG_RULES_AUDIT", "1")
    from engine import rules_audit
    rules_audit.reset()
    yield rules_audit
    rules_audit.reset()


def _entry_violations(audit):
    return [f for f in audit.drain()
            if f["rule"] == "101.2/entry_prohibited"
            and f["kind"] == "violation"]


def test_the_audit_is_silent_when_the_prohibition_holds(card_db, audit):
    game = _game()
    _put(game, card_db, "Grafdigger's Cage", "battlefield", idx=1)
    bear = _put(game, card_db, "Grizzly Bears", "graveyard")
    game.zone_mgr.move_card(game, bear, "graveyard", "battlefield")
    assert not _entry_violations(audit)


def test_the_audit_fires_when_a_move_breaks_the_prohibition(card_db, audit,
                                                            monkeypatch):
    from engine.zone_manager import ZoneManager
    # The defect, restored: the funnel asks no one.
    monkeypatch.setattr(ZoneManager, "entry_prohibited",
                        staticmethod(lambda game, card, from_zone: None))
    game = _game()
    _put(game, card_db, "Grafdigger's Cage", "battlefield", idx=1)
    bear = _put(game, card_db, "Grizzly Bears", "graveyard")
    game.zone_mgr.move_card(game, bear, "graveyard", "battlefield")
    assert _entry_violations(audit)


@pytest.mark.parametrize("name", ["Kitchen Finks", "Young Wolf"])
def test_a_dies_return_keyword_cannot_return_a_card_under_the_static(
        card_db, name):
    # Persist and undying are dies triggers that return the card from the
    # graveyard (CR 702.79a, 702.93a): the prohibition stops that return.
    game = _game()
    _put(game, card_db, "Grafdigger's Cage", "battlefield", idx=1)
    creature = _put(game, card_db, name, "battlefield")
    game._creature_dies(creature)
    assert creature.zone == "graveyard"
    assert creature not in game.players[0].battlefield


def test_a_refused_tutor_put_sets_off_no_enter_effects(card_db):
    # Green Sun's Zenith-style: the found creature card can't enter, so
    # its enter ability (Elvish Visionary draws) does not happen.
    from engine.activated_effects import put_tutor_target
    game = _game()
    _put(game, card_db, "Grafdigger's Cage", "battlefield", idx=1)
    _put(game, card_db, "Island", "library")
    elf = _put(game, card_db, "Elvish Visionary", "library")
    hand_before = len(game.players[0].hand)
    put_tutor_target(game, elf, 0, {"dest": "battlefield"}, cause="test")
    assert elf.zone == "library"
    assert len(game.players[0].hand) == hand_before


def test_a_refused_fetch_sets_off_no_landfall(card_db):
    from engine.land_manager import LandManager
    game = _game()
    _put(game, card_db, "Grafdigger's Cage", "battlefield", idx=1)
    arbor = _put(game, card_db, "Dryad Arbor", "library")
    entered = LandManager.put_land_from_library(game, arbor, 0, False, "test")
    assert entered is False and arbor.zone == "library"
