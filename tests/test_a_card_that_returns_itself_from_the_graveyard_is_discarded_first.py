"""A card whose own ability returns it from the graveyard keeps its value
there, so a self-discard bins it before a card that is only good in hand
(AI; the consumer of unit GZ -- blind-spot class B8).

The decision rule: when the player chooses what to discard, a card with a
graveyard-homed ability that returns it (CR 113.6k; `AbilityEffects.
from_zone == "graveyard"` with the self-return shape) is credited the way a
flashback card is -- it still serves its plan from the graveyard -- and a
"combo" tag does not protect it, because discarding it is how it is played.

The defect: the discard ranking subtracted the combo protection from such a
card (Vengevine scored -30) and binned castable threats instead, while unit
GZ had just made the graveyard return work. Found by the GZ/OC
strategy-lens review. Card names are fixture carriers.
"""
from __future__ import annotations

import random

from engine.cards import CardInstance
from engine.game_state import GameState, Phase


def _game():
    game = GameState(rng=random.Random(0))
    game.active_player = game.priority_player = 0
    game.current_phase = Phase.MAIN1
    game.turn_number = 4
    game.players[0].deck_name = "Hollow One"
    return game


def _add(game, card_db, name, zone, idx=0):
    t = card_db.get_card(name)
    assert t is not None, name
    c = CardInstance(template=t, owner=idx, controller=idx,
                     instance_id=game.next_instance_id(), zone=zone)
    c._game_state = game
    if zone == "battlefield":
        c.enter_battlefield()
    getattr(game.players[idx], zone).append(c)
    return c


def test_a_self_discard_bins_the_card_that_returns_itself_first(card_db):
    from ai.discard_advisor import choose_discard
    game = _game()
    for _ in range(2):
        _add(game, card_db, "Mountain", "battlefield")
    hand = [_add(game, card_db, n, "hand") for n in
            ("Vengevine", "Hardened Academic", "Marauding Mako", "Mountain")]
    picked = choose_discard(game, 0, hand, self_discard=True)
    assert picked.name == "Vengevine"


def test_a_card_that_returns_itself_is_ranked_above_a_card_with_no_graveyard_role(
        card_db):
    from ai.discard_advisor import _self_discard_scorer
    game = _game()
    score, _safe = _self_discard_scorer(game, 0)
    vine = _add(game, card_db, "Vengevine", "hand")
    bear = _add(game, card_db, "Grizzly Bears", "hand")
    # The returner is credited above a vanilla card of no special role.
    assert score(vine, 0) > score(bear, 0)


def test_a_returner_is_not_credited_while_any_entry_prohibition_bars_its_return(
        card_db):
    # Grafdigger's Cage is symmetric: the owner's own Cage bars the return
    # too, so the card has no graveyard value to credit.
    from ai.discard_advisor import _self_discard_scorer
    game = _game()
    _add(game, card_db, "Grafdigger's Cage", "battlefield")      # our own
    score, _safe = _self_discard_scorer(game, 0)
    vine = _add(game, card_db, "Vengevine", "hand")
    bear = _add(game, card_db, "Grizzly Bears", "hand")
    assert score(vine, 0) <= score(bear, 0)
