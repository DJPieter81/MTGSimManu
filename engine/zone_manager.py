"""
MTG Zone Manager
Centralized zone transition handling.

ALL card movements between zones MUST go through this manager.
This ensures:
  1. Replacement effects are checked (CR 614)
  2. Zone-change triggers fire (CR 603)
  3. State cleanup happens consistently (flags, counters, combat state)
  4. The game log is updated

Replaces the scattered pattern of:
    player.hand.remove(card)
    card.zone = "graveyard"
    player.graveyard.append(card)
"""
from __future__ import annotations
from contextlib import contextmanager
from typing import Iterator, List, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from .cards import CardInstance
    from .game_state import GameState


class ZoneManager:
    """Handles all card movement between zones."""

    def __init__(self):
        # CR 610.3: the cards exiled until a source leaves the battlefield,
        # keyed by that source's object -- (instance id, battlefield entry),
        # CR 400.7 -- each with the zone it returns to and its source's name.
        self._until_leaves: dict = {}

    # ── Public API ──────────────────────────────────────────────────

    @staticmethod
    def entry_prohibited(game: "GameState", card: "CardInstance",
                         from_zone: str):
        """The static that forbids `card` entering the battlefield from
        `from_zone` (CR 101.2), or None: a creature card from a graveyard or
        a library while a permanent with the typed
        `prevents_graveyard_etb` static is on the battlefield."""
        if from_zone not in ("graveyard", "library"):
            return None
        if not getattr(card.template, "is_creature", False):
            return None
        return game._gy_reanimation_hate_source()

    @staticmethod
    def _audit_entry(game: "GameState", card: "CardInstance",
                     from_zone: str) -> None:
        """CR 101.2, restated from the raw battlefield (not the gate under
        test): a creature card arrived from a graveyard or library while no
        permanent's typed static forbids it. Observation only."""
        from . import rules_audit
        if not rules_audit.enabled() or from_zone not in ("graveyard",
                                                          "library"):
            return
        if not getattr(card.template, "is_creature", False):
            return
        forbidding = [p.name for pl in game.players for p in pl.battlefield
                      if getattr(p.template, "prevents_graveyard_etb", False)]
        rules_audit.check("101.2/entry_prohibited", not forbidding,
                          f"{card.name} entered from the {from_zone} under "
                          f"{forbidding}", game=game)

    def move_card(
        self,
        game: "GameState",
        card: "CardInstance",
        from_zone: str,
        to_zone: str,
        cause: str = "",
        controller_override: Optional[int] = None,
        transformed: bool = False,
        dying: bool = False,
        face_down: bool = False,
    ) -> bool:
        """Move a card from one zone to another.

        This is the ONLY sanctioned way to change a card's zone.

        Args:
            game: The current game state.
            card: The card instance to move.
            from_zone: The zone the card is currently in.
            to_zone: The destination zone.
            cause: Human-readable reason for the move (for logging).
            controller_override: If set, change the card's controller on ETB.
            transformed: Put a double-faced card onto the battlefield with
                its back face up ("return it to the battlefield
                transformed", CR 712).
            dying: The death owner (`PermanentEffects._creature_dies`) is
                performing a creature's death; any other battlefield ->
                graveyard move of a creature is handed to it (CR 700.4).
            face_down: Put the card onto the battlefield face down, as a 2/2
                creature with no other characteristic (CR 701.40a, 708.2a;
                `engine.face_down`). It is the card itself again once it
                leaves (CR 708.9).

        Returns:
            True if the move was performed, False if prevented.
        """
        owner = card.owner

        # A card physically sits in its OWNER's zone for every zone EXCEPT
        # the battlefield, where a stolen / opponent-cast permanent sits
        # under its CONTROLLER (CR 108.4 — control differs from ownership
        # only on the battlefield/stack). The SOURCE list must be located
        # where the card actually is; the DESTINATION still routes to the
        # owner (CR 400.3, handled below).
        source_owner = card.controller if from_zone == "battlefield" else owner

        # Validate: card should be in from_zone
        source_list = self._get_zone_list(game, source_owner, from_zone)
        if card not in source_list:
            # Card is not where we expect — find where it actually is,
            # across ALL players (not just the owner), so an owner!=
            # controller permanent on the controller's battlefield is found.
            located = self._find_card_location(game, card)
            if located is None:
                return False
            source_owner, from_zone = located
            source_list = self._get_zone_list(game, source_owner, from_zone)

        # ── An entry prohibition beats every "can" (CR 101.2) ───────
        # "Creature cards in graveyards and libraries can't enter the
        # battlefield": refused here, at the one funnel, so every effect
        # that would move such a card -- a reanimation spell, a card's own
        # graveyard trigger, a library put -- obeys it.
        if to_zone == "battlefield":
            barrier = ZoneManager.entry_prohibited(game, card, from_zone)
            if barrier is not None:
                game.log.append(
                    f"T{game.display_turn}: {card.name} can't enter the "
                    f"battlefield from the {from_zone} "
                    f"({barrier.template.name})")
                return False

        # ── A creature dies, whatever moves it (CR 700.4) ───────────
        # "Dies" means put into a graveyard from the battlefield: a
        # sacrifice paid as a cost or demanded by an effect is a death like
        # any other, so the death owner performs the move and its effects
        # (undying, persist, modular, the death count, dies triggers,
        # observers).
        if not dying and self._dies(card, from_zone, to_zone):
            game._creature_dies(card, cause=cause)
            return True
        was_creature = self._creature_on_battlefield(card, from_zone)
        # The object leaving the battlefield, read before it leaves: what
        # it exiled until it left returns once it has (CR 610.3).
        leaving = ((card.instance_id, card.battlefield_entry_seq)
                   if from_zone == "battlefield" else None)

        # ── Graveyard-to-exile replacement (CR 614.1a, 614.6) ───────
        # Decided before the card leaves its zone: a replacement that
        # modifies how a permanent leaves the battlefield applies from
        # the game state before the event (CR 614.12, 603.10), so a
        # destroyed Rest in Peace exiles itself.
        actual_to = to_zone
        replaced_by = None
        if to_zone == "graveyard":
            replaced_by = self.graveyard_exile_source(game, card, from_zone)
            if replaced_by is not None:
                actual_to = "exile"

        # ── Remove from source zone ────────────────────────────────
        if card in source_list:
            source_list.remove(card)
        if from_zone == "exile":
            # CR 400.7: a card leaving exile is a new object; an effect
            # that named the exiled object (a permission to play it, a
            # return when its exiler leaves) no longer names it.
            game.continuous_effects.forget_object(card.instance_id)
            self._forget_linked(card)
        # CR 400.7: a card that changes zones is a new object; a flashback
        # granted to the old one does not follow it.
        from .cast_manager import end_flashback_grant
        end_flashback_grant(card)

        # ── Clean up state when leaving battlefield ─────────────────
        if from_zone == "battlefield":
            # CR 702.139 revolt: "a permanent left the battlefield under your
            # control this turn". This is the ONE funnel every battlefield
            # departure passes through — fetch cracks, sacrifice, bounce,
            # exile, creature deaths — so the per-turn revolt tally advances
            # here exactly once and no caller counts per card. Credit the
            # permanent's controller (control, not ownership: CR 108.4).
            game.players[card.controller].permanents_left_battlefield_this_turn += 1
            self._cleanup_leaving_battlefield(card)

        # ── Per-turn discard accounting (CR 701.8a) ─────────────────
        # Every hand -> graveyard transition is a discard by definition
        # (cycling included, CR 702.29a); this is the ONE place the
        # per-turn counter advances, so no caller counts per card.  The
        # OWNER is credited — "cards you've discarded" is about whose
        # hand the card left, not who forced it.
        if from_zone == "hand" and to_zone == "graveyard":
            game.players[owner].cards_discarded_or_cycled_this_turn += 1

        # ── Add to destination zone ─────────────────────────────────
        # A permanent sits on its controller's battlefield (CR 108.4): one
        # put onto the battlefield under a player's control goes there.
        card.zone = actual_to
        dest_owner = (controller_override if actual_to == "battlefield"
                      and controller_override is not None else owner)
        dest_list = self._get_zone_list(game, dest_owner, actual_to)
        dest_list.append(card)

        self._after_graveyard_bound_move(game, card, actual_to, replaced_by)
        if was_creature and actual_to == "graveyard":
            self._audit_death(game, card, dying)

        # ── Handle entering battlefield ─────────────────────────────
        if actual_to == "battlefield":
            if controller_override is not None:
                card.controller = controller_override
            if transformed:
                card.is_transformed = True     # back face up (CR 712)
            if face_down:
                # CR 708.2a: face down it shows the face-down
                # characteristics, before it enters, so no ability of its
                # card sees it enter.
                from .face_down import face_down_template
                card._front_template = card.template
                card.template = face_down_template(card)
                card.face_down = True
            # The game it enters is known as it enters: an entry count
            # "for each" of something is counted in it (CR 614.1c).
            card._game_state = game
            card.enter_battlefield()
            self._audit_entry_loyalty(game, card)
            self._audit_entry_counters(game, card)
            self._audit_new_object(game, card)
            ZoneManager._audit_entry(game, card, from_zone)
            if face_down:
                self._audit_face_down(game, card)
        else:
            self._audit_front_face(game, card)

        # Log the move: a face-down permanent has no name (CR 708.2a).
        if cause:
            from .face_down import shown_name
            game.log.append(
                f"T{game.display_turn}: {shown_name(card)} "
                f"moved {from_zone} -> {actual_to} ({cause})"
            )

        if leaving is not None:
            self._source_left(game, leaving)
        # CR 603.2, 603.6: the card changed zones -- an event (or part of
        # the open one) the zone-change triggers see.
        from .zone_events import record
        record(game, card, from_zone, source_owner, actual_to, dest_owner)
        return True

    # ── "Until ~ leaves the battlefield" (CR 610.3) ─────────────────

    def exile_until_leaves(self, game: "GameState", card: "CardInstance",
                           source: "CardInstance", cause: str = "") -> bool:
        """CR 610.3: exile `card` until `source` leaves the battlefield --
        the one-shot exile, and the link from which the second one-shot
        effect, the return to the zone `card` left, is made once the
        object `source` is now (its battlefield entry, CR 400.7) leaves
        (`_return_linked`). CR 610.3a: a source no longer on the
        battlefield moves nothing. Returns whether `card` was exiled."""
        if source is None or source.zone != "battlefield":
            return False
        key = (source.instance_id, source.battlefield_entry_seq)
        from_zone = card.zone
        if not self.move_card(game, card, from_zone, "exile", cause=cause):
            return False
        if card.zone == "exile" and source.zone == "battlefield" \
                and source.battlefield_entry_seq == key[1]:
            self._until_leaves.setdefault(key, []).append(
                (card, from_zone, source.name))
        return True

    def linked_to(self, source: "CardInstance") -> list:
        """The cards `source` -- the object it is now -- has exiled until it
        leaves the battlefield, each with the zone it returns to:
        ``[(card, zone)]``. A read for the AI's projections; the return is
        `_return_linked`'s."""
        key = (source.instance_id, source.battlefield_entry_seq)
        return [(card, zone) for card, zone, _ in self._until_leaves.get(key, ())
                if card.zone == "exile" and not getattr(card, "is_token", False)]

    def _forget_linked(self, card: "CardInstance") -> None:
        """CR 400.7: a card that leaves exile is a new object that no
        return names."""
        for key, linked in list(self._until_leaves.items()):
            kept = [e for e in linked if e[0] is not card]
            if not kept:
                del self._until_leaves[key]
            elif len(kept) != len(linked):
                self._until_leaves[key] = kept

    def _source_left(self, game: "GameState", key: tuple) -> None:
        """The object `key` names has left the battlefield: what it exiled
        until then returns (CR 610.3). Auditor `610.3/linked_return`."""
        from .rules_audit import enabled as _audit_on
        linked = tuple(self._until_leaves.get(key, ())) if _audit_on() else ()
        self._return_linked(game, key)
        if linked:
            self._audit_linked_return(game, linked)

    def _return_linked(self, game: "GameState", key: tuple) -> None:
        """CR 610.3, 610.3c: each card the departed source `key` exiled
        until it left, still in exile as the same object (`_forget_linked`,
        CR 400.7), returns to the zone it left -- to the battlefield under
        its owner's control, a new object whose enter triggers trigger as
        any entry's (CR 603.6a). A token that left the battlefield has
        ceased to exist and does not return (CR 111.8)."""
        for card, zone, source_name in self._until_leaves.pop(key, ()):
            if card.zone != "exile" or getattr(card, "is_token", False):
                continue
            cause = f"{source_name} left the battlefield"
            if zone != "battlefield":
                self.move_card(game, card, "exile", zone, cause=cause)
            elif self.move_card(game, card, "exile", "battlefield",
                                cause=cause, controller_override=card.owner):
                game._handle_permanent_etb(card, card.owner)

    @staticmethod
    def _audit_linked_return(game: "GameState", linked: tuple) -> None:
        """Rules audit (CR 610.3), restated from the cards' zones: once its
        source has left the battlefield, no card it exiled until then that
        was still in exile -- a card, not a token (CR 111.8) -- is left
        there. Observes only."""
        from .rules_audit import check as _audit_check
        left = [card.name for card, _, _ in linked
                if card.zone == "exile" and not getattr(card, "is_token",
                                                        False)]
        _audit_check("610.3/linked_return", not left,
                     f"{linked[0][2]} left the battlefield; {left} stayed "
                     f"in exile", game=game)

    def move_card_to_graveyard(
        self, game: "GameState", card: "CardInstance", cause: str = ""
    ) -> bool:
        """Convenience: move a card from its current zone to graveyard."""
        return self.move_card(game, card, card.zone, "graveyard", cause=cause)

    def move_card_to_exile(
        self, game: "GameState", card: "CardInstance", cause: str = ""
    ) -> bool:
        """Convenience: move a card from its current zone to exile."""
        return self.move_card(game, card, card.zone, "exile", cause=cause)

    def move_card_to_hand(
        self, game: "GameState", card: "CardInstance", cause: str = ""
    ) -> bool:
        """Convenience: move a card from its current zone to hand."""
        return self.move_card(game, card, card.zone, "hand", cause=cause)

    def move_card_to_battlefield(
        self, game: "GameState", card: "CardInstance",
        from_zone: str = "stack", cause: str = "",
        controller: Optional[int] = None,
    ) -> bool:
        """Convenience: move a card to the battlefield."""
        return self.move_card(
            game, card, from_zone, "battlefield",
            cause=cause, controller_override=controller,
        )

    def move_card_from_stack(
        self,
        game: "GameState",
        card: "CardInstance",
        to_zone: str,
        cause: str = "",
    ) -> bool:
        """Move a card that has already been popped from the stack.

        Spell resolution and counterspell targeting both pop the
        StackItem *before* moving the source card to its new home —
        so the card is not in any zone list at this point, even though
        ``card.zone`` is still ``"stack"``.  This method is the
        sanctioned exit path for those transitions:

        * Fires a ZONE_CHANGE event so CR 614 replacement effects
          (e.g. Rest in Peace → exile instead of graveyard) can
          redirect the destination.
        * Sets ``card.zone`` to the (possibly redirected) destination.
        * Appends the card to the destination zone list on the card's
          owner.

        Special case — ``to_zone == "expired_copy"`` (CR 707.10a):
        a resolved or countered spell *copy* ceases to exist; it never
        enters any zone list.  ``card.zone`` is set to ``"expired_copy"``
        and True is returned with no list mutation.

        Does NOT fire ETB or LTB events — those belong to
        ``move_card()``.  Stack-exit transitions are instant/sorcery
        resolution paths where neither ETB nor LTB applies.
        """
        owner = card.owner

        if to_zone == "expired_copy":
            # CR 707.10a: spell copies cease to exist on resolution or counter.
            # They don't enter any zone — mark as expired so callers can
            # detect this state and take no further list action.
            card.zone = to_zone
            return True

        actual_to = to_zone
        replaced_by = None
        if to_zone == "graveyard":
            replaced_by = self.graveyard_exile_source(game, card, "stack")
            if replaced_by is not None:
                actual_to = "exile"

        card.zone = actual_to
        dest_list = self._get_zone_list(game, owner, actual_to)
        dest_list.append(card)
        self._after_graveyard_bound_move(game, card, actual_to, replaced_by)

        if cause:
            game.log.append(
                f"T{game.display_turn}: {card.name} moved "
                f"stack -> {actual_to} ({cause})"
            )
        return True

    # ── Graveyard-to-exile replacement (CR 614.1a, 614.6, 700.4) ────

    def graveyard_exile_source(
        self, game: "GameState", card: "CardInstance", from_zone: str,
    ) -> Optional["CardInstance"]:
        """The battlefield permanent whose static graveyard-to-exile
        replacement covers `card` as it would be put into its owner's
        graveyard from `from_zone`, or None. The one matcher: both funnel
        exits and the death owner ask it.

        A rule (`CardTemplate.graveyard_exile_replacements`) covers an
        object by event scope (from anywhere; from the battlefield; a
        creature dying), by whose graveyard receives it (CR 404.2: its
        owner's), by colour, card type, token-ness and, for a death, by
        who controls the creature. A transformed permanent has only its
        back face's abilities (CR 712.8e)."""
        # Leaving the battlefield together with others (CR 614.6, 101.4): the
        # answer was decided from the board before any of them left.
        decided = getattr(game, "_replacements_before_event", None)
        if decided and from_zone == "battlefield":
            key = (card.instance_id, card.battlefield_entry_seq)
            if key in decided:
                return decided[key]
        for player in game.players:
            for perm in player.battlefield:
                t = perm.template
                rules = getattr(t, "graveyard_exile_replacements", None)
                if not rules or perm.zone != "battlefield":
                    continue
                if getattr(perm, "is_transformed", False) and t.back_face_oracle:
                    continue
                for rule in rules:
                    if self._rule_covers(rule, card, from_zone,
                                         perm.controller):
                        return perm
        return None

    @contextmanager
    def simultaneous(self, game: "GameState", leaving) -> Iterator[None]:
        """Permanents leaving the battlefield in one event (CR 101.4: an
        instruction several players perform at once): a replacement that
        modifies how one of them leaves applies from the game state before
        the event (CR 614.6, 101.4), so it is decided for every one of them
        before the first leaves -- a replacement whose source leaves in the
        same event still applies to the others, whatever order the moves
        are made in."""
        prior = getattr(game, "_replacements_before_event", None)
        before = ZoneManager._exiling_rules_before(game, leaving)
        decided = dict(prior or {})
        for perm in leaving:
            if perm.zone == "battlefield":
                decided[(perm.instance_id, perm.battlefield_entry_seq)] = \
                    self.graveyard_exile_source(game, perm, "battlefield")
        game._replacements_before_event = decided
        try:
            yield
        finally:
            game._replacements_before_event = prior
        ZoneManager._audit_simultaneous(game, leaving, before)

    @staticmethod
    def _exiling_rules_before(game: "GameState", leaving) -> dict:
        """Observation only: for each permanent about to leave, a permanent
        on the battlefield now whose raw graveyard-to-exile rule covers it
        (the snapshot the audit compares with, taken independently of the
        one the funnel reads); empty while the rules audit is off."""
        from . import rules_audit
        if not rules_audit.enabled():
            return {}
        out = {}
        for perm in leaving:
            for player in game.players:
                for src in player.battlefield:
                    if getattr(src, "is_transformed", False) and \
                            src.template.back_face_oracle:
                        continue        # only its back face (CR 712.8e)
                    for rule in (getattr(src.template,
                                         "graveyard_exile_replacements",
                                         None) or ()):
                        if ZoneManager._rule_covers(rule, perm,
                                                    "battlefield",
                                                    src.controller):
                            out[id(perm)] = src
        return out

    @staticmethod
    def _audit_simultaneous(game: "GameState", leaving, before) -> None:
        """CR 614.6 / 101.4, restated from the raw replacement rules of the board
        before the event: a permanent that left in it while some permanent
        then on the battlefield carried a graveyard-to-exile rule covering
        it is not in a graveyard. Observation only."""
        from . import rules_audit
        if not rules_audit.enabled():
            return
        for perm in leaving:
            src = before.get(id(perm))
            if src is None or perm.zone == "battlefield":
                continue
            rules_audit.check(
                "614.6/replacement_applies_to_whole_event",
                perm.zone != "graveyard",
                f"{perm.name} went to a graveyard although "
                f"{src.name}, on the battlefield as it left, exiles it "
                f"instead", game=game)

    @staticmethod
    def _rule_covers(rule: dict, card: "CardInstance", from_zone: str,
                     ctrl: int) -> bool:
        on_battlefield = from_zone == "battlefield"
        types = (card.effective_card_types if on_battlefield
                 else card.template.card_types)
        type_names = {ct.value for ct in types}
        scope = rule["scope"]
        if scope == "dies" and not (on_battlefield
                                    and "creature" in type_names):
            return False
        if scope == "battlefield" and not on_battlefield:
            return False
        is_token = getattr(card, "is_token", False)
        if is_token and not rule["tokens"]:
            return False
        if rule["nontoken"] and is_token:
            return False
        whose = rule["whose"]
        if whose == "opponents" and card.owner == ctrl:
            return False
        if whose == "you" and card.owner != ctrl:
            return False
        by = rule["controlled_by"]
        if by == "opponents" and card.controller == ctrl:
            return False
        if by == "you" and card.controller != ctrl:
            return False
        if rule["colors"] is not None and not (
                {c.value for c in card.colors} & rule["colors"]):
            return False
        if rule["types"] is not None and not (type_names & rule["types"]):
            return False
        return True

    def _after_graveyard_bound_move(self, game: "GameState",
                                    card: "CardInstance", actual_to: str,
                                    replaced_by) -> None:
        """Log a replaced move; record a graveyard-to-exile static the
        engine refused to type (an unusual variant: "with a void counter
        on it", "and you gain 2 life") that saw a card arrive; and audit
        the arrival (CR 614.6)."""
        if replaced_by is not None:
            game.log.append(
                f"T{game.display_turn}: {card.name} is exiled instead of "
                f"going to a graveyard ({replaced_by.name}, CR 614.6)")
            return
        if actual_to != "graveyard":
            return
        for _p in game.players:
            for _perm in _p.battlefield:
                if (getattr(_perm.template,
                            "exiles_cards_bound_for_graveyard", False)
                        and not getattr(_perm.template,
                                        "graveyard_exile_replacements", None)):
                    from .effect_diagnostics import record_unhandled_effect
                    record_unhandled_effect(_perm.template.name, "replacement")
        self._audit_graveyard_arrival(game, card)

    @staticmethod
    def _audit_graveyard_arrival(game: "GameState",
                                 card: "CardInstance") -> None:
        """Rules audit (CR 614.6): no card reaches a graveyard while a
        static "if a card [or token] would be put into a / an opponent's
        graveyard from anywhere, exile it instead" covers it. Restated
        from the raw typed rules with no colour, type or controller
        filter, not through the matcher. Observes only."""
        from .rules_audit import enabled as _audit_on, check as _audit_check
        if not _audit_on():
            return
        token = getattr(card, "is_token", False)

        def _covers(rule, ctrl) -> bool:
            if (rule["scope"] != "anywhere" or rule["colors"]
                    or rule["types"] or rule["controlled_by"]
                    or rule["nontoken"] or (token and not rule["tokens"])):
                return False
            return {"any": True, "opponents": card.owner != ctrl,
                    "you": card.owner == ctrl}[rule["whose"]]

        source = next((perm for p in game.players for perm in p.battlefield
                       if any(_covers(r, perm.controller) for r in
                              getattr(perm.template,
                                      "graveyard_exile_replacements", None)
                              or ())), None)
        _audit_check("614.6/graveyard_exile_replacement", source is None,
                     f"{card.name} reached a graveyard while "
                     f"{getattr(source, 'name', '')} exiles it instead",
                     game=game)

    @staticmethod
    def _dies(card: "CardInstance", from_zone: str, to_zone: str) -> bool:
        """CR 700.4: is this move a creature dying -- a creature put into
        a graveyard from the battlefield?"""
        return (from_zone == "battlefield" and to_zone == "graveyard"
                and (card.effective_is_creature
                     or getattr(card, "is_animated", False)))

    @staticmethod
    def _creature_on_battlefield(card: "CardInstance", from_zone: str) -> bool:
        """Restated from the raw face fields for the audit: the object is
        a creature on the face it shows, or an animated land."""
        if from_zone != "battlefield":
            return False
        t = card.template
        back = bool(getattr(card, "is_transformed", False) and t.back_face_types)
        types = t.back_face_types if back else t.card_types
        return (any(getattr(ct, "name", "") == "CREATURE" for ct in types)
                or bool(getattr(card, "is_animated", False)))

    @staticmethod
    def _audit_death(game: "GameState", card: "CardInstance",
                     dying: bool) -> None:
        """Rules audit (CR 700.4): a creature that reached a graveyard from
        the battlefield died -- the death owner moved it. Observes only."""
        from .rules_audit import enabled as _audit_on, check as _audit_check
        if not _audit_on():
            return
        _audit_check("700.4/dies", dying,
                     f"{card.name} reached a graveyard from the battlefield "
                     f"without dying", game=game)

    @staticmethod
    def _audit_new_object(game: "GameState", card: "CardInstance") -> None:
        """Rules audit (CR 400.7, 611.2c): an object entering the
        battlefield is a new object that no earlier type-adding effect
        names -- it carries no added type or subtype. Observes only."""
        from .rules_audit import enabled as _audit_on, check as _audit_check
        if not _audit_on():
            return
        _audit_check("400.7/new_object_added_types",
                     not (getattr(card, "cem_types_added", None)
                          or getattr(card, "cem_subtypes_added", None)),
                     f"{card.name} entered carrying added types from an "
                     f"earlier object", game=game)

    @staticmethod
    def _audit_entry_loyalty(game: "GameState", card: "CardInstance") -> None:
        """Rules audit (CR 306.5b): a planeswalker enters with the loyalty
        printed on the face it shows -- its back face when it entered
        transformed -- plus the additional loyalty counters that face
        says it enters with (CR 614.1c). Restated from the raw face fields
        and the raw cast tally. Observes only."""
        from .rules_audit import enabled as _audit_on, check as _audit_check
        if not _audit_on():
            return
        t = card.template
        back = bool(card.is_transformed and t.back_face_types)
        types = t.back_face_types if back else t.card_types
        if not any(getattr(ct, "name", "") == "PLANESWALKER" for ct in types):
            return
        printed = (t.back_face_loyalty if back else t.loyalty) or 0
        due = printed + ZoneManager._entry_loyalty_restated(game, card)
        _audit_check("306.5b/entry_loyalty", card.loyalty_counters == due,
                     f"{card.name} entered with {card.loyalty_counters} loyalty "
                     f"(printed {printed}, due {due})", game=game)

    @staticmethod
    def _entry_loyalty_restated(game: "GameState", card: "CardInstance") -> int:
        """The additional loyalty counters the face it shows says it enters
        with, its "for each" counts restated from the controller's raw cast
        tally (`spells_cast_this_turn_kinds`, CR 601.2)."""
        from .effect_carrier import entry_counters, scaled_entry_counters
        from .cards import COUNTER_KIND_LOYALTY
        effects = getattr(card.template, "effects", None)
        if effects is None:
            return 0
        face = 1 if card.is_transformed and len(effects.faces) > 1 else 0
        extra = sum(n for kind, n in entry_counters(effects, face)
                    if kind == COUNTER_KIND_LOYALTY)
        cast = game.players[card.controller].spells_cast_this_turn_kinds
        for kind, n, q in scaled_entry_counters(effects, face):
            if kind != COUNTER_KIND_LOYALTY:
                continue
            types = set(q.filter.types) if q.filter is not None else set()
            extra += n * sum(1 for k in cast if not types or set(k[0]) & types)
        return extra

    @staticmethod
    def _audit_entry_counters(game: "GameState", card: "CardInstance") -> None:
        """Rules audit (CR 614.1c, 122.6): a permanent whose text says it
        enters with counters carries them as it enters -- as many as the
        counter rules let land (`replaced_counter_amount`). Read from the
        typed host, not from the code that places them. Observes only."""
        from .rules_audit import enabled as _audit_on, check as _audit_check
        if not _audit_on():
            return
        from .effect_carrier import entry_counters
        effects = getattr(card.template, "effects", None)
        if effects is None:
            return
        face = 1 if card.is_transformed and len(effects.faces) > 1 else 0
        for kind, n in entry_counters(effects, face):
            due = card.replaced_counter_amount(kind, n, game)
            _audit_check("614.1c/entry_counters", card.counter_count(kind) >= due,
                         f"{card.name} entered with {card.counter_count(kind)} "
                         f"{kind} counter(s), printed {n}", game=game)

    @staticmethod
    def _audit_front_face(game: "GameState", card: "CardInstance") -> None:
        """Rules audit (CR 712.8a): a double-faced card that arrives in a
        zone other than the battlefield has only its front face. Observes
        only."""
        from .rules_audit import enabled as _audit_on, check as _audit_check
        if not _audit_on():
            return
        _audit_check("712.8a/front_face_off_battlefield",
                     not getattr(card, "is_transformed", False)
                     and getattr(card, "_front_template", None) is None,
                     f"{card.name} arrived in {card.zone} showing its back "
                     f"face", game=game)

    @staticmethod
    def _audit_face_down(game: "GameState", card: "CardInstance") -> None:
        """Rules audit (CR 708.2a), restated from the permanent's raw
        characteristics: a permanent put onto the battlefield face down has
        no name, is a 2/2, has the card type creature alone, and has no
        subtype, supertype, colour, mana value or text. Observes only."""
        from .rules_audit import enabled as _audit_on, check as _audit_check
        if not _audit_on():
            return
        from .cards import CardType
        t = card.template
        shown = [what for what, has in (
            ("a name", bool(t.name)),
            ("a power and toughness other than 2/2",
             (t.power, t.toughness) != (2, 2)),
            ("a card type other than creature",
             set(t.card_types) != {CardType.CREATURE}),
            ("a subtype or supertype", bool(t.subtypes or t.supertypes)),
            ("a colour", bool(card.colors)),
            ("a mana value", bool(t.cmc)),
            ("rules text", bool(t.oracle_text)),
        ) if has]
        _audit_check("708.2a/face_down", not shown,
                     f"a face-down permanent shows {', '.join(shown)}",
                     game=game)

    def _blink_zone_transition(
        self,
        game: "GameState",
        card: "CardInstance",
        to_controller: int,
    ) -> None:
        """Perform the zone bookkeeping for a blink effect (battlefield →
        exile → battlefield) as a single atomic operation.

        The caller is responsible for:
        - Calling ``game._handle_permanent_etb(card, to_controller)``
          to fire ETB effects after this returns.
        - Logging the blink event.

        Rules notes:
        - The card briefly "passes through" exile but never truly
          occupies it long enough for any player to receive priority —
          Ephemerate-style blinks are simultaneous leave-and-return.
          We therefore do *not* add the card to the exile list.
        - We call ``_cleanup_leaving_battlefield`` so all combat flags,
          counters, and temporary effects are reset before re-entry.
        - We call ``card.enter_battlefield()`` to re-apply summoning
          sickness and similar entry-state setup.
        - ``card.zone`` is updated to reflect the transit through
          ``"exile"`` and then ``"battlefield"``; both assignments live
          here inside zone_manager.py which is excluded from the
          zone-mutation ratchet (as the sanctioned funnel
          implementation).
        """
        from_controller = card.controller
        leaving = (card.instance_id, card.battlefield_entry_seq)

        # ── Leave battlefield ───────────────────────────────────────
        if card in game.players[from_controller].battlefield:
            game.players[from_controller].battlefield.remove(card)
        self._cleanup_leaving_battlefield(card)
        # Transit through exile — no list entry (simultaneous return).
        card.zone = "exile"

        # ── Re-enter battlefield under new controller ───────────────
        card.controller = to_controller
        card.enter_battlefield()
        card._game_state = game
        card.zone = "battlefield"
        game.players[to_controller].battlefield.append(card)

        # The object that left is not the one that entered (CR 400.7):
        # what it exiled until it left returns (CR 610.3).
        self._source_left(game, leaving)

    # ── Internal Helpers ────────────────────────────────────────────

    def _get_zone_list(
        self, game: "GameState", player_idx: int, zone_name: str
    ) -> List["CardInstance"]:
        """Get the list representing a player's zone. Only the zone named
        is read."""
        if zone_name not in self._ZONE_LISTS:
            return []
        return getattr(game.players[player_idx], zone_name)

    # Outside the game is not a zone (CR 400.11); the cards a player owns
    # outside it are its sideboard (CR 400.11a), from where an effect brings
    # one into the game (CR 400.11b).
    _ZONE_LISTS = frozenset(("library", "hand", "battlefield", "graveyard",
                             "exile", "sideboard"))

    def _find_card_zone(
        self, game: "GameState", card: "CardInstance"
    ) -> Optional[str]:
        """Find which zone a card is actually in (owner's zones only).

        Retained for callers that only need the zone name; prefer
        ``_find_card_location`` when the card may be controlled by a
        non-owner (its battlefield presence is under the controller).
        """
        located = self._find_card_location(game, card)
        return located[1] if located is not None else None

    def _find_card_location(
        self, game: "GameState", card: "CardInstance"
    ) -> Optional[tuple]:
        """Find (player_idx, zone_name) for where a card actually sits.

        Searches every player's zones, not just the owner's, so a
        permanent controlled by a non-owner (stolen / opponent-cast) is
        found on the CONTROLLER's battlefield rather than reported missing
        (CR 108.4). The owner's own zones are checked first as the common
        case.
        """
        order = [card.owner] + [
            i for i in range(len(game.players)) if i != card.owner
        ]
        for player_idx in order:
            player = game.players[player_idx]
            for zone_name in ["library", "hand", "battlefield",
                              "graveyard", "exile"]:
                if card in getattr(player, zone_name):
                    return (player_idx, zone_name)
        return None

    def _cleanup_leaving_battlefield(self, card: "CardInstance"):
        """Reset all battlefield-specific state when a card leaves."""
        # Combat state
        card.attacking = False
        card.blocking = None
        card.blocked_by = []

        # Damage
        card.damage_marked = 0

        # Temporary effects (until end of turn effects end when leaving)
        card.temp_power_mod = 0
        card.temp_toughness_mod = 0
        card.temp_keywords.clear()

        # Summoning sickness
        card.summoning_sick = False
        card.entered_battlefield_this_turn = False
        card.attacked_this_turn = False

        # Tapped state
        card.tapped = False

        # Alternative cast flags
        card._dashed = False
        card._evoked = False
        card._escaped = False

        # Instance tags (equipment, etc.)
        card.instance_tags.clear()

        # Note: continuous effects from this source are cleaned up
        # by ContinuousEffectsManager._cleanup_stale_effects() on next recalculate()

        # Counters are removed when leaving battlefield
        card.plus_counters = 0
        card.minus_counters = 0
        card.loyalty_counters = 0
        card.other_counters.clear()

        # Off the battlefield a double-faced card has only its front face
        # (CR 712.8a); a later entry shows the face that entry names.
        card.is_transformed = False

        # Every characteristic a continuous effect gave the permanent named
        # the object that left (CR 400.7, 611.3a): the layer writes them on
        # battlefield objects only, so nothing else clears them -- power and
        # toughness changes, keywords, a colour or land type set, land types
        # and types added.
        card.cem_power_mod = 0
        card.cem_toughness_mod = 0
        card.cem_keywords = set()
        card.cem_colors_set = None
        card.cem_land_type_set = None
        card.cem_land_types_added = set()
        card.cem_types_added = set()
        card.cem_subtypes_added = set()
        card.cem_types_set = None
        card.cem_subtypes_set = None
        card.cem_types_removed = set()
        card.cem_base_pt = None

        # A modal double-faced card played as its back face is its front
        # face again off the battlefield (CR 712.8a).
        front = getattr(card, "_front_template", None)
        if front is not None:
            card.template = front
            card._front_template = None
        # A face-down permanent is the card itself once it leaves (CR
        # 708.9): its own template is the one just put back.
        card.face_down = False

        # Clear game state reference
        card._game_state = None
