"""A cast that sets off a graveyard return projects the returned creature
onto the board (AI; the consumer of units GZ and OC -- blind-spot class B8).

The decision rule: the board a spell projects (`ai.ev_evaluator.
_project_spell`) includes what the cast triggers the engine will perform for
that cast put onto the battlefield (`engine.effect_carrier.
performed_cast_triggers`, read before the cast) -- so the Nth creature spell
that returns a card from the graveyard is worth that card's body, and an
(N+1)th, which returns nothing, is not.

The defect: the cast EV read only draw triggers. Hollow One cycled where
casting its second creature spell returned two Vengevines for exact lethal.
Found by the GZ/OC strategy-lens review. Card names are fixture carriers.
"""
from __future__ import annotations

import random

from engine.cards import CardInstance
from engine.game_state import GameState, Phase


def _game():
    game = GameState(rng=random.Random(0))
    game.active_player = game.priority_player = 0
    game.current_phase = Phase.MAIN1
    game.turn_number = 5
    return game


def _add(game, card_db, name, zone, idx=0):
    t = card_db.get_card(name)
    c = CardInstance(template=t, owner=idx, controller=idx,
                     instance_id=game.next_instance_id(), zone=zone)
    c._game_state = game
    if zone == "battlefield":
        c.enter_battlefield()
        c.summoning_sick = False
    getattr(game.players[idx], zone).append(c)
    return c


def _projected_power(game, card):
    from ai.ev_evaluator import _project_spell, snapshot_from_game
    snap = snapshot_from_game(game, 0)
    return _project_spell(card, snap, game=game, player_idx=0).my_power \
        - snap.my_power


def _cast_one_creature_earlier(game, card_db):
    from engine.rules_query import spell_kind
    bear = card_db.get_card("Grizzly Bears")
    game.players[0].spells_cast_this_turn += 1
    game.players[0].spells_cast_this_turn_kinds.append(spell_kind(bear))


def test_the_second_creature_spell_projects_the_returned_creature(card_db):
    game = _game()
    for _ in range(4):
        _add(game, card_db, "Mountain", "battlefield")
    _add(game, card_db, "Vengevine", "graveyard")
    _cast_one_creature_earlier(game, card_db)
    bear = _add(game, card_db, "Grizzly Bears", "hand")
    # The bear's own 2 power, plus Vengevine's 4.
    assert _projected_power(game, bear) == 2 + 4


def test_the_first_creature_spell_projects_only_its_own_body(card_db):
    game = _game()
    for _ in range(4):
        _add(game, card_db, "Mountain", "battlefield")
    _add(game, card_db, "Vengevine", "graveyard")
    bear = _add(game, card_db, "Grizzly Bears", "hand")
    assert _projected_power(game, bear) == 2


def test_a_returner_in_an_opponents_graveyard_is_not_mine(card_db):
    game = _game()
    for _ in range(4):
        _add(game, card_db, "Mountain", "battlefield")
    _add(game, card_db, "Vengevine", "graveyard", idx=1)
    _cast_one_creature_earlier(game, card_db)
    bear = _add(game, card_db, "Grizzly Bears", "hand")
    assert _projected_power(game, bear) == 2


def test_a_return_an_entry_prohibition_refuses_is_not_projected(card_db):
    # The engine refuses the return under "creature cards in graveyards
    # can't enter the battlefield" (CR 101.2), so the projection must not
    # count it (the AI asks the same owner: ZoneManager.entry_prohibited).
    game = _game()
    for _ in range(4):
        _add(game, card_db, "Mountain", "battlefield")
    _add(game, card_db, "Grafdigger's Cage", "battlefield", idx=1)
    _add(game, card_db, "Vengevine", "graveyard")
    _cast_one_creature_earlier(game, card_db)
    bear = _add(game, card_db, "Grizzly Bears", "hand")
    assert _projected_power(game, bear) == 2


def test_a_reanimation_spell_projects_no_creature_an_entry_prohibition_keeps(
        card_db):
    game = _game()
    for _ in range(4):
        _add(game, card_db, "Swamp", "battlefield")
    _add(game, card_db, "Griselbrand", "graveyard")
    persist = _add(game, card_db, "Persist", "hand")
    assert _projected_power(game, persist) > 0, "control: it projects"
    _add(game, card_db, "Grafdigger's Cage", "battlefield", idx=1)
    assert _projected_power(game, persist) == 0
