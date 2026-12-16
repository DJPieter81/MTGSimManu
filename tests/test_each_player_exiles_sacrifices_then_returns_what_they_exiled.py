"""A symmetric "exile, then sacrifice, then return what was exiled" spell
performs its three instructions as printed (CR 608.2c, 701.21a, 400.7).

"Each player exiles all creature cards from their graveyard, then
sacrifices all creatures they control, then puts all cards they exiled this
way onto the battlefield":

- the sacrifice is a sacrifice: every creature dies (CR 700.4) and is in its
  owner's graveyard afterwards, not in exile;
- each player puts onto the battlefield exactly the cards THEY exiled with
  the first instruction (a per-player reference to that instruction's
  result, CR 608.2c), and those cards enter from exile, so a prohibition on
  entering from a graveyard (CR 101.2) does not stop them;
- the creatures leave together, so a replacement a sacrificed creature
  applies to the others is decided from the board before they leave (CR
  614.6, 101.4);
- a spell that merely mentions creature cards in graveyards and the
  battlefield (returning both to hand) performs ITS text: it sacrifices and
  exiles nothing.

Card names are fixture carriers; the rules are the grammar's typed
EXILE / SACRIFICE / MOVE-of-a-result instructions resolved by the one
effect dispatcher.
"""
from __future__ import annotations

import random

from engine.cards import CardInstance
from engine.game_state import GameState
from engine.stack import StackItem, StackItemType


def _mk(game, card_db, name, owner, zone):
    t = card_db.get_card(name)
    assert t is not None, f"missing {name}"
    c = CardInstance(template=t, owner=owner, controller=owner,
                     instance_id=game.next_instance_id(), zone=zone)
    c._game_state = game
    if zone == "battlefield":
        c.enter_battlefield()
        game.players[owner].battlefield.append(c)
    elif zone == "graveyard":
        game.players[owner].graveyard.append(c)
    return c


def _game():
    game = GameState(rng=random.Random(0))
    game.active_player = 0
    return game


def _resolve(game, card_db, name, controller=0):
    spell = _mk(game, card_db, name, controller, "stack")
    game.stack.items.append(StackItem(item_type=StackItemType.SPELL,
                                      source=spell, controller=controller,
                                      targets=[]))
    game.resolve_stack()
    return spell


def test_each_player_sacrifices_every_creature_so_each_one_dies(card_db):
    game = _game()
    mine = _mk(game, card_db, "Grizzly Bears", 0, "battlefield")
    theirs = _mk(game, card_db, "Memnite", 1, "battlefield")
    _resolve(game, card_db, "Living End")
    assert mine in game.players[0].graveyard
    assert theirs in game.players[1].graveyard
    assert mine not in game.players[0].exile
    assert game.players[0].creatures_died_this_turn == 1
    assert game.players[1].creatures_died_this_turn == 1


def test_each_player_returns_exactly_the_cards_they_exiled(card_db):
    game = _game()
    mine = _mk(game, card_db, "Street Wraith", 0, "graveyard")
    theirs = _mk(game, card_db, "Memnite", 1, "graveyard")
    sacrificed = _mk(game, card_db, "Grizzly Bears", 1, "battlefield")
    _resolve(game, card_db, "Living End")
    assert mine in game.players[0].battlefield and mine.controller == 0
    assert theirs in game.players[1].battlefield and theirs.controller == 1
    # The creature sacrificed by the second instruction was not exiled by
    # the first, so it stays in the graveyard it died to.
    assert sacrificed in game.players[1].graveyard
    assert not game.players[0].exile and not game.players[1].exile


def test_cards_returned_from_exile_ignore_a_graveyard_entry_prohibition(
        card_db):
    game = _game()
    _mk(game, card_db, "Grafdigger's Cage", 1, "battlefield")
    returnee = _mk(game, card_db, "Street Wraith", 0, "graveyard")
    _resolve(game, card_db, "Living End")
    assert returnee in game.players[0].battlefield, (
        "the card enters from exile; a prohibition on entering from a "
        "graveyard does not apply (CR 101.2)")


def test_a_mass_sacrifice_decides_replacements_from_the_board_before_it(
        card_db):
    game = _game()
    # The replacement's source is first in the list, so a one-at-a-time
    # move would take it away before the opponent's creatures leave.
    shadow = _mk(game, card_db, "Misery's Shadow", 0, "battlefield")
    a = _mk(game, card_db, "Grizzly Bears", 1, "battlefield")
    b = _mk(game, card_db, "Memnite", 1, "battlefield")
    _resolve(game, card_db, "Living End")
    assert shadow in game.players[0].graveyard
    assert a in game.players[1].exile and b in game.players[1].exile, (
        "both of the opponent's creatures left with the replacement's "
        "source, so it applies to both (CR 614.6, 101.4)")


def test_a_returned_creatures_enter_ability_sees_the_finished_board(card_db):
    game = _game()
    solitude = _mk(game, card_db, "Solitude", 0, "graveyard")
    original = _mk(game, card_db, "Grizzly Bears", 1, "battlefield")
    returnee = _mk(game, card_db, "Memnite", 1, "graveyard")
    _resolve(game, card_db, "Living End")
    while not game.stack.is_empty:
        game.resolve_stack()
    assert solitude in game.players[0].battlefield
    assert original in game.players[1].graveyard
    # The only other creature when Solitude's ability was put on the stack
    # is the returned one.
    assert returnee not in game.players[1].battlefield


def test_a_spell_returning_creatures_to_hand_sacrifices_and_exiles_nothing(
        card_db):
    game = _game()
    on_board = _mk(game, card_db, "Grizzly Bears", 0, "battlefield")
    in_yard = _mk(game, card_db, "Memnite", 1, "graveyard")
    _resolve(game, card_db, "Soulquake")
    assert on_board not in game.players[0].exile
    assert on_board not in game.players[0].graveyard
    assert in_yard not in game.players[1].battlefield
    assert in_yard not in game.players[1].exile


# ── Auditors (CR 614.6, 406.2, 608.2c, 701.21a), both ways ───────────

import pytest


@pytest.fixture
def audit(monkeypatch):
    from engine import rules_audit
    monkeypatch.setenv("MTG_RULES_AUDIT", "1")
    rules_audit.reset()
    yield rules_audit
    rules_audit.reset()


def _rules(audit):
    return [f["rule"] for f in audit.drain()]


def _shadow_board(game, card_db):
    _mk(game, card_db, "Misery's Shadow", 0, "battlefield")
    _mk(game, card_db, "Grizzly Bears", 1, "battlefield")
    _mk(game, card_db, "Memnite", 1, "battlefield")
    _mk(game, card_db, "Street Wraith", 0, "graveyard")
    _mk(game, card_db, "Striped Riverwinder", 1, "graveyard")


def test_the_audit_records_a_replacement_read_after_its_source_left(
        card_db, audit, monkeypatch):
    from engine.zone_manager import ZoneManager
    real = ZoneManager.graveyard_exile_source

    def reads_the_board_as_it_is_now(self, game, card, from_zone):  # defect
        game._replacements_before_event = None
        return real(self, game, card, from_zone)
    monkeypatch.setattr(ZoneManager, "graveyard_exile_source",
                        reads_the_board_as_it_is_now)
    game = _game()
    _shadow_board(game, card_db)
    _resolve(game, card_db, "Living End")
    assert "614.6/replacement_applies_to_whole_event" in _rules(audit)


def test_the_audit_records_a_graveyard_left_unexiled(
        card_db, audit, monkeypatch):
    from engine import effect_executors
    monkeypatch.setattr(effect_executors, "_graveyards_named",
                        lambda ctx, s, actors: tuple(actors)[:1])  # defect
    game = _game()
    _shadow_board(game, card_db)
    _resolve(game, card_db, "Living End")
    assert "406.2/exile_all_described" in _rules(audit)


def test_the_audit_records_an_exiled_card_left_in_exile(
        card_db, audit, monkeypatch):
    from engine import effect_executors
    real = effect_executors._exiled_parts
    monkeypatch.setattr(effect_executors, "_exiled_parts",
                        lambda ctx, s, actors: real(ctx, s, actors)[:1])
    game = _game()
    _shadow_board(game, card_db)
    _resolve(game, card_db, "Living End")
    assert "608.2c/put_what_was_exiled" in _rules(audit)


def test_the_audit_records_a_creature_a_mass_sacrifice_left(
        card_db, audit, monkeypatch):
    from engine import effect_executors
    real = effect_executors.edict_victims
    monkeypatch.setattr(effect_executors, "edict_victims",
                        lambda game, p, f: real(game, p, f)[:1])  # defect
    game = _game()
    _shadow_board(game, card_db)
    _resolve(game, card_db, "Living End")
    assert "701.21a/edict" in _rules(audit)


def test_the_audits_are_silent_when_the_rules_hold(card_db, audit):
    game = _game()
    _shadow_board(game, card_db)
    _resolve(game, card_db, "Living End")
    rules = _rules(audit)
    for rule in ("614.6/replacement_applies_to_whole_event",
                 "406.2/exile_all_described", "608.2c/put_what_was_exiled",
                 "701.21a/edict"):
        assert rule not in rules, rules


# ── AI consumer (B8): the push windows follow the player's own reset ──

def _ai(game, idx, deck="Living End"):
    from ai.ev_player import EVPlayer
    return EVPlayer(player_idx=idx, deck_name=deck, rng=random.Random(0))


def test_the_ai_opens_its_push_windows_after_its_own_board_reset_resolves(
        card_db):
    from ai.scoring_constants import (POST_BOARD_RESET_AGGRESSION_TURNS,
                                      POST_BOARD_RESET_PUSH_TURNS)
    game = _game()
    _mk(game, card_db, "Street Wraith", 0, "graveyard")
    _resolve(game, card_db, "Living End")
    me = game.players[0]
    player = _ai(game, 0)
    player._react_to_own_board_reset(game, me)
    assert me.aggression_boost_turns == POST_BOARD_RESET_AGGRESSION_TURNS
    assert me.post_combo_push_turns == POST_BOARD_RESET_PUSH_TURNS
    # Read once: the same resolution does not reopen spent windows.
    me.aggression_boost_turns = me.post_combo_push_turns = 0
    player._react_to_own_board_reset(game, me)
    assert me.aggression_boost_turns == 0 and me.post_combo_push_turns == 0


def test_the_ai_opens_no_window_for_an_opponents_board_reset(card_db):
    game = _game()
    _mk(game, card_db, "Street Wraith", 1, "graveyard")
    _resolve(game, card_db, "Living End", controller=1)
    me = game.players[0]
    _ai(game, 0)._react_to_own_board_reset(game, me)
    assert me.aggression_boost_turns == 0 and me.post_combo_push_turns == 0


# ── Sweep: the mass sacrifice is the edict owner's for every description
#    the description owner reads (a name-keyed handler retired) ─────────

def test_a_mass_sacrifice_of_coloured_permanents_leaves_colourless_ones(
        card_db):
    game = _game()
    coloured = _mk(game, card_db, "Grizzly Bears", 1, "battlefield")
    colourless = _mk(game, card_db, "Memnite", 1, "battlefield")
    land = _mk(game, card_db, "Wastes", 0, "battlefield")
    _resolve(game, card_db, "All Is Dust")
    assert coloured in game.players[1].graveyard
    assert colourless in game.players[1].battlefield
    assert land in game.players[0].battlefield


def test_the_mass_sacrifice_is_typed_not_name_keyed(card_db):
    from engine.card_effects import EFFECT_REGISTRY
    from engine.effect_carrier import spell_family
    from engine.effect_views import FAMILY_EDICT
    assert "All Is Dust" not in EFFECT_REGISTRY._handlers
    assert spell_family(card_db.get_card("All Is Dust")) == FAMILY_EDICT


def test_a_sweeper_that_resets_no_board_from_graveyards_opens_no_window(
        card_db):
    """A one-sided or symmetric sweeper is not a reset that refills the
    boards from the graveyards, whatever a text proxy says of it."""
    game = _game()
    _mk(game, card_db, "Grizzly Bears", 1, "battlefield")
    _resolve(game, card_db, "Shadows' Verdict")
    me = game.players[0]
    _ai(game, 0)._react_to_own_board_reset(game, me)
    assert me.aggression_boost_turns == 0 and me.post_combo_push_turns == 0


def test_the_ai_advances_its_goal_once_its_board_reset_has_resolved(card_db):
    game = _game()
    _mk(game, card_db, "Street Wraith", 0, "graveyard")
    player = _ai(game, 0)
    before = player.goal_engine.current_goal_idx
    _resolve(game, card_db, "Living End")
    player._react_to_own_board_reset(game, game.players[0])
    assert player.goal_engine.current_goal_idx == before + 1


def test_a_new_player_state_resets_what_the_ai_has_read(card_db):
    """A new game's player state is read from its start, even when its
    log is as long as the last game's."""
    game = _game()
    player = _ai(game, 0)
    _resolve(game, card_db, "Living End")
    player._react_to_own_board_reset(game, game.players[0])
    game2 = _game()
    _resolve(game2, card_db, "Living End")
    me2 = game2.players[0]
    player._react_to_own_board_reset(game2, me2)
    assert me2.post_combo_push_turns > 0


# ── Rules-lens review follow-ups ────────────────────────────────────────

def test_a_typed_noun_after_all_or_each_keeps_its_description():
    """"Each creature card milled this way" is the creature cards among
    the result, not the whole result (CR 608.2c)."""
    from engine.effect_grammar import parse_effects
    from engine.effect_spec import Verb
    specs = [s for h in parse_effects(
        "Mill four cards. Put each creature card milled this way onto the "
        "battlefield.") for s in getattr(h, "specs", (h,))]
    put = next(s for s in specs if s.verb is Verb.MOVE)
    assert put.filter is not None and "creature" in put.filter.types


def test_the_put_audit_is_silent_when_an_enter_effect_exiles_a_returned_card(
        card_db, audit):
    game = _game()
    _mk(game, card_db, "Solitude", 0, "graveyard")
    _mk(game, card_db, "Memnite", 1, "graveyard")
    _mk(game, card_db, "Grizzly Bears", 1, "graveyard")
    _resolve(game, card_db, "Living End")
    while not game.stack.is_empty:
        game.resolve_stack()
    assert "608.2c/put_what_was_exiled" not in _rules(audit)


def test_the_edict_audit_is_silent_when_a_persist_creature_returns(
        card_db, audit):
    game = _game()
    finks = _mk(game, card_db, "Kitchen Finks", 1, "battlefield")
    _resolve(game, card_db, "Living End")
    assert finks in game.players[1].battlefield     # a new object (CR 400.7)
    assert "701.21a/edict" not in _rules(audit)


def test_a_mass_sacrifice_of_all_other_creatures_is_refused():
    from engine.effect_executors import mass_sacrifice
    from engine.effect_grammar import parse_effects
    from engine.effect_spec import Verb
    specs = [s for h in parse_effects(
        "Each player sacrifices all other creatures they control.")
        for s in getattr(h, "specs", (h,))]
    sac = next(s for s in specs if s.verb is Verb.SACRIFICE)
    assert not mass_sacrifice(sac)
