""""~ deals N damage to each <description> [and each player]" deals the
damage to every permanent the description admits, and only to them (CR
120.3, 608.2b), and to the players the rider names.

The legacy path read only the substring "each creature": a description
("nonartifact", "non-Pirate", "without flying") made it refuse, so such a
spell resolved as nothing, and its "and each player" rider was dropped.
The typed host carries the description (a FILTER subject) and the rider (a
second DAMAGE in the same simultaneity group); the DAMAGE executor reads
both. Card names are fixture carriers.
"""
from __future__ import annotations

import random

import pytest

from engine.cards import CardInstance
from engine.game_state import GameState
from engine.stack import StackItem, StackItemType


def _game():
    game = GameState(rng=random.Random(0))
    game.active_player = 0
    return game


def _mk(game, card_db, name, owner, zone="battlefield"):
    t = card_db.get_card(name)
    assert t is not None, f"missing {name}"
    c = CardInstance(template=t, owner=owner, controller=owner,
                     instance_id=game.next_instance_id(), zone=zone)
    c._game_state = game
    if zone == "battlefield":
        c.enter_battlefield()
        game.players[owner].battlefield.append(c)
    return c


def _resolve(game, card_db, name, controller=0, x=0):
    spell = _mk(game, card_db, name, controller, "stack")
    item = StackItem(item_type=StackItemType.SPELL, source=spell,
                     controller=controller, targets=[])
    item.x_value = x
    game.stack.items.append(item)
    game.resolve_stack()
    return spell


def test_a_description_spares_the_permanents_it_excludes(card_db):
    game = _game()
    bears = _mk(game, card_db, "Grizzly Bears", 1)        # 2/2, nonartifact
    construct = _mk(game, card_db, "Ornithopter", 1)      # artifact creature
    _resolve(game, card_db, "Whipflare")
    assert bears in game.players[1].graveyard
    assert construct in game.players[1].battlefield
    assert construct.damage_marked == 0


def test_a_subtype_exclusion_spares_that_subtype(card_db):
    game = _game()
    bears = _mk(game, card_db, "Grizzly Bears", 1)
    _resolve(game, card_db, "Fiery Cannonade")
    assert bears in game.players[1].graveyard


def test_each_player_named_beside_the_creatures_is_dealt_the_damage(card_db):
    game = _game()
    bears = _mk(game, card_db, "Grizzly Bears", 1)
    _resolve(game, card_db, "Volcanic Fallout")
    assert bears in game.players[1].graveyard
    assert game.players[0].life == 18 and game.players[1].life == 18


def test_every_creature_is_dealt_the_damage_with_no_description(card_db):
    game = _game()
    mine = _mk(game, card_db, "Grizzly Bears", 0)
    theirs = _mk(game, card_db, "Grizzly Bears", 1)
    _resolve(game, card_db, "Pyroclasm")
    assert mine in game.players[0].graveyard
    assert theirs in game.players[1].graveyard


# ── Auditor (CR 608.2b), both ways ────────────────────────────────────

@pytest.fixture
def audit(monkeypatch):
    from engine import rules_audit
    monkeypatch.setenv("MTG_RULES_AUDIT", "1")
    rules_audit.reset()
    yield rules_audit
    rules_audit.reset()


def _rules(audit):
    return [f["rule"] for f in audit.drain()]


def test_the_audit_records_a_described_creature_left_undamaged(
        card_db, audit, monkeypatch):
    from engine import effect_executors
    real = effect_executors.damaged_by_description
    monkeypatch.setattr(effect_executors, "damaged_by_description",
                        lambda *a, **k: real(*a, **k)[1:])          # defect
    game = _game()
    _mk(game, card_db, "Grizzly Bears", 1)
    _mk(game, card_db, "Grizzly Bears", 1)
    _resolve(game, card_db, "Pyroclasm")
    assert "608.2b/each_described_permanent_dealt_damage" in _rules(audit)


def test_the_audit_is_silent_when_every_described_creature_is_dealt_it(
        card_db, audit):
    game = _game()
    _mk(game, card_db, "Grizzly Bears", 1)
    _mk(game, card_db, "Ornithopter", 1)
    _resolve(game, card_db, "Whipflare")
    assert "608.2b/each_described_permanent_dealt_damage" not in _rules(audit)


def test_a_loyalty_line_deals_its_damage_to_each_described_creature(card_db):
    """"~ deals 3 damage to each non-Elemental creature" from a loyalty
    line: every non-Elemental creature, both sides, and nothing else."""
    from engine.planeswalker_manager import PlaneswalkerManager  # noqa: F401
    game = _game()
    walker = _mk(game, card_db, "Chandra, Awakened Inferno", 0)
    walker.loyalty_counters = 6
    mine = _mk(game, card_db, "Grizzly Bears", 0)
    theirs = _mk(game, card_db, "Grizzly Bears", 1)
    assert game.activate_planeswalker(0, walker, "minus")
    game.check_state_based_actions()
    assert mine.zone == "graveyard" and theirs.zone == "graveyard"
    assert game.players[1].life == 20


# ── AI consumer (B8): the cast projection takes exactly the victims ────

def _projected(game, card_db, name):
    from ai.ev_evaluator import _project_spell, snapshot_from_game
    spell = _mk(game, card_db, name, 0, "hand")
    game.players[0].hand.append(spell)
    snap = snapshot_from_game(game, 0)
    return snap, _project_spell(spell, snap, game=game, player_idx=0)


def test_the_projection_spares_what_the_description_excludes(card_db):
    game = _game()
    _mk(game, card_db, "Ornithopter", 0)
    _mk(game, card_db, "Memnite", 0)
    _mk(game, card_db, "Grizzly Bears", 1)
    _mk(game, card_db, "Grizzly Bears", 1)
    before, after = _projected(game, card_db, "Whipflare")
    assert after.my_creature_count == before.my_creature_count == 2
    assert after.opp_creature_count == 0


def test_the_projection_takes_only_what_the_damage_kills(card_db):
    game = _game()
    _mk(game, card_db, "Grizzly Bears", 1)          # 2/2: dies to 2
    _mk(game, card_db, "Centaur Courser", 1)        # 3/3: survives 2
    before, after = _projected(game, card_db, "Pyroclasm")
    assert after.opp_creature_count == 1
    assert after.opp_power == before.opp_power - 2


def test_a_description_whose_player_is_an_unbound_anaphor_is_refused(card_db):
    """"Deals 1 damage to each creature that player controls": the
    grammar binds no rule for "that player" in a description, so the spec
    is refused (fail closed) rather than read as every creature -- which
    would deal the damage to the source's own side (CR 608.2c)."""
    from engine import effect_resolver as er
    from engine.effect_spec import HostKind
    t = card_db.get_card("Shockmaw Dragon")
    hosts = [h for h in t.effects.walk(include_sub=False)
             if h.kind is HostKind.TRIGGERED]
    dmg = [s for h in hosts for s in h.specs if s.verb.name == "DAMAGE"]
    assert dmg and all("filter.unbound_player" in s.residue for s in dmg)
    assert not any(er.can_execute(h) for h in hosts)


# ── Strategy-review follow-ups (decision rules) ─────────────────────

def test_a_sweep_that_damages_each_player_is_refused_when_it_kills_its_caster(
        card_db):
    """The player rider is projected: at 2 life, "2 damage to each creature
    and each player" is lethal to its caster, so its play value is the
    lethal-threat floor (the same rule as any self-lethal play)."""
    from ai.ev_evaluator import compute_play_ev, snapshot_from_game
    from ai.scoring_constants import LETHAL_THREAT
    game = _game()
    game.players[0].life = 2
    _mk(game, card_db, "Grizzly Bears", 1)
    spell = _mk(game, card_db, "Volcanic Fallout", 0, "hand")
    game.players[0].hand.append(spell)
    snap = snapshot_from_game(game, 0)
    assert compute_play_ev(spell, snap, "midrange", game=game,
                           player_idx=0) == -LETHAL_THREAT


def test_a_projected_sweep_takes_its_victims_evasion_and_toughness(card_db):
    from ai.ev_evaluator import _project_spell, snapshot_from_game
    game = _game()
    _mk(game, card_db, "Wind Drake", 1)            # 2/2 flier
    _mk(game, card_db, "Centaur Courser", 1)       # 3/3 survives
    spell = _mk(game, card_db, "Pyroclasm", 0, "hand")
    game.players[0].hand.append(spell)
    snap = snapshot_from_game(game, 0)
    after = _project_spell(spell, snap, game=game, player_idx=0)
    assert after.opp_evasion_power == 0
    assert after.opp_toughness == snap.opp_toughness - 2
    assert after.opp_power == 3


def test_a_one_sided_typed_sweep_pays_no_self_wipe_charge(card_db):
    """Ahead on board, a sweep whose victims are all the opponent's costs
    the caster no board: the self-wipe gate does not charge it."""
    from ai.ev_player import EVPlayer
    from ai.ev_evaluator import snapshot_from_game
    game = _game()
    _mk(game, card_db, "Centaur Courser", 0)
    _mk(game, card_db, "Centaur Courser", 0)
    _mk(game, card_db, "Grizzly Bears", 1)
    _mk(game, card_db, "Grizzly Bears", 1)
    spell = _mk(game, card_db, "Pyroclasm", 0, "hand")
    game.players[0].hand.append(spell)
    player = EVPlayer(player_idx=0, deck_name="Grixis Reanimator",
                      rng=random.Random(0))
    snap = snapshot_from_game(game, 0)
    scored = player._score_spell(spell, snap, game, game.players[0],
                                 game.players[1])
    # The same spell with the gate's tag read off: no other difference.
    spell.template.tags.discard("board_wipe")
    try:
        untagged = player._score_spell(spell, snap, game, game.players[0],
                                       game.players[1])
    finally:
        spell.template.tags.add("board_wipe")
    assert scored >= untagged


# ── Rules-review follow-ups ──────────────────────────────────────────

def _creature_planeswalker(game, card_db, owner=1, loyalty=10):
    """A planeswalker that is also a creature (a fixture template)."""
    import dataclasses
    from engine.cards import CardType
    base = card_db.get_card("Karn Liberated")
    t = dataclasses.replace(base, card_types=[CardType.CREATURE,
                                              CardType.PLANESWALKER],
                            power=20, toughness=20)
    c = CardInstance(template=t, owner=owner, controller=owner,
                     instance_id=game.next_instance_id(), zone="battlefield")
    c._game_state = game
    c.enter_battlefield()
    c.loyalty_counters = loyalty
    game.players[owner].battlefield.append(c)
    return c


def test_each_creature_and_each_planeswalker_is_one_set_of_objects(card_db):
    """"Each creature and each planeswalker" names one set: a creature
    planeswalker is dealt the damage once (CR 608.2b)."""
    game = _game()
    both = _creature_planeswalker(game, card_db)
    _resolve(game, card_db, "Storm's Wrath")
    assert both.loyalty_counters == 6
    assert both.damage_marked <= 4


def test_the_audit_records_an_object_dealt_the_damage_twice(
        card_db, audit, monkeypatch):
    from engine import effect_executors
    monkeypatch.setattr(effect_executors, "_dealt_in_group",
                        lambda ctx, s: set())                         # defect
    game = _game()
    _creature_planeswalker(game, card_db)
    _resolve(game, card_db, "Storm's Wrath")
    assert "608.2b/each_described_permanent_dealt_damage_once" in \
        _rules(audit)
