"""A cost paid with mana is paid by the one payer (CR 601.2g-h, 605.3a,
106.1, 119.4).

Whatever the cost belongs to -- a spell, an equip, a cycling ability, a
land's animation, a granted activation -- its mana is produced by
activating mana abilities, with whatever those abilities cost (a painland's
damage, later a life payment), and its life is paid as life lost.

The engine's rule: every mana cost goes through
`ManaPayment.tap_lands_for_mana`, which drains the pool, taps the sources a
payment needs (lands, rocks, dorks, multi-mana lands), and charges each
source's own tap cost; payability is `CastManager.mana_payable`. Life paid
as a cost goes through `damage.lose_life`.

The defect: equip, cycling, land animation and three runner activations
tapped lands one per mana themselves. A painland tapped for a coloured
cycling cost dealt no damage, a mana rock could not pay an equip, a
cycled card's life payment was not life lost this turn, and a "{C}{C}"
cost was paid with any two lands.

Class: every activated ability with a mana cost outside the cast path
(equip alone is on 400+ pool cards). Card names are fixture carriers.
"""
from __future__ import annotations

import random

from engine.cards import CardInstance
from engine.game_state import GameState, Phase


def _game():
    game = GameState(rng=random.Random(0))
    game.active_player = game.priority_player = 0
    game.current_phase = Phase.MAIN1
    game.turn_number = 3
    return game


def _add(game, card_db, name, zone="battlefield", idx=0):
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


def test_a_coloured_cycling_cost_from_a_painland_deals_its_damage(card_db):
    from engine.cycling import CyclingManager
    game = _game()
    reef = _add(game, card_db, "Shivan Reef")
    cave = _add(game, card_db, "Forgotten Cave", "hand")
    assert CyclingManager.can_cycle(game, 0, cave)
    assert CyclingManager.activate_cycling(game, 0, cave)
    assert reef.tapped
    assert game.players[0].life == 19, "the painland dealt 1 for {R}"


def test_a_cycling_life_payment_is_life_lost(card_db):
    from engine.cycling import CyclingManager
    game = _game()
    wraith = _add(game, card_db, "Street Wraith", "hand")
    assert CyclingManager.activate_cycling(game, 0, wraith)
    assert game.players[0].life == 18
    assert game.players[0].life_lost_this_turn == 2


def test_a_mana_rock_pays_an_equip_cost(card_db):
    game = _game()
    stone = _add(game, card_db, "Mind Stone")
    split = _add(game, card_db, "Bonesplitter")
    bear = _add(game, card_db, "Grizzly Bears")
    assert game.equip_creature(0, split, bear)
    assert stone.tapped, "the rock paid the {1}"


def test_an_equip_with_no_mana_is_refused(card_db):
    game = _game()
    split = _add(game, card_db, "Bonesplitter")
    bear = _add(game, card_db, "Grizzly Bears")
    assert not game.equip_creature(0, split, bear)


def test_a_cycling_cost_no_source_can_colour_is_refused(card_db):
    from engine.cycling import CyclingManager
    game = _game()
    _add(game, card_db, "Island")
    cave = _add(game, card_db, "Forgotten Cave", "hand")
    assert not CyclingManager.can_cycle(game, 0, cave)


# ── The rules audit (CR 601.2h) ───────────────────────────────────────

import pytest  # noqa: E402


@pytest.fixture
def audit(monkeypatch):
    monkeypatch.setenv("MTG_RULES_AUDIT", "1")
    from engine import rules_audit
    rules_audit.reset()
    yield rules_audit
    rules_audit.reset()


def _paid_violations(audit):
    return [f for f in audit.drain()
            if f["rule"] == "601.2h/activation_cost_paid"
            and f["kind"] == "violation"]


def test_the_audit_is_silent_when_the_equip_cost_is_paid(card_db, audit):
    game = _game()
    _add(game, card_db, "Mind Stone")
    split = _add(game, card_db, "Bonesplitter")
    bear = _add(game, card_db, "Grizzly Bears")
    assert game.equip_creature(0, split, bear)
    assert not _paid_violations(audit)


def test_the_audit_fires_when_an_equip_is_paid_with_nothing(card_db, audit,
                                                            monkeypatch):
    game = _game()
    _add(game, card_db, "Mind Stone")
    split = _add(game, card_db, "Bonesplitter")
    bear = _add(game, card_db, "Grizzly Bears")
    # The defect, restored: the payer reports success without spending.
    monkeypatch.setattr(game, "tap_lands_for_mana", lambda *a, **k: True)
    assert game.equip_creature(0, split, bear)
    assert _paid_violations(audit)


# ── The payer spends generic from the least flexible source ──────────

def test_a_generic_cost_is_paid_from_a_colourless_source_before_a_coloured_one(
        card_db):
    # Paying {1} with a {C}-only source never costs a colour the player
    # may still need; paying it with a coloured land can (CR 106.1, 605.3a:
    # the payer chooses, and a free choice that keeps strictly more
    # options open dominates).
    game = _game()
    plains = _add(game, card_db, "Plains")
    wastes = _add(game, card_db, "Wastes")
    from engine.mana import ManaCost
    assert game.tap_lands_for_mana(0, ManaCost(generic=1))
    assert wastes.tapped and not plains.tapped
