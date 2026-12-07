"""Offline tests for core/community.py.

Run: bash dev/wsl.sh "python3 -m pytest tests/test_community.py -q"

No internet is used. The remote adapter is exercised against an in-memory fake of the REST contract in
docs/dev/community.md and, once, against a real HTTP server on 127.0.0.1 through core.net.
"""
import base64
import hashlib
import http.server
import json
import sqlite3
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import community, storage  # noqa: E402
from core.community import (  # noqa: E402
    CommunityError, Conflict, Drafts, IntegrityError, LocalBackend, NotConfigured, NotFound,
    NotSignedIn, PermissionDenied, RemoteBackend, ServiceUnavailable, SessionExpired, ValidationError,
)

DAY = 86400.0


def utc(*args) -> float:
    return datetime(*args, tzinfo=timezone.utc).timestamp()


class Clock:
    def __init__(self, start: float):
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class FakeSettings:
    """Stands in for a core.storage SettingsNamespace."""

    def __init__(self, **values):
        self.values = dict(values)

    def get_str(self, key, default=""):
        value = self.values.get(key, default)
        return value if isinstance(value, str) else default

    def set(self, key, value):
        self.values[key] = value
        return True


class MemorySecrets:
    def __init__(self):
        self.values = {}

    def get(self, name):
        return self.values.get(name)

    def set(self, name, value):
        self.values[name] = value

    def delete(self, name):
        return self.values.pop(name, None) is not None


class MemoryKV:
    def __init__(self):
        self.values = {}

    def get(self, key, default=None):
        return self.values.get(key, default)

    def set(self, key, value):
        self.values[key] = json.loads(json.dumps(value))

    def delete(self, key):
        return self.values.pop(key, None) is not None


# A hideout export with the structure seen in published exports (JSON: version, language, hideout_name,
# hideout_hash, environment, doodads). Synthetic: the names, hash and coordinates are placeholders, not
# game data; the module treats the content as opaque bytes anyway.
HIDEOUT_JSON = json.dumps({
    "version": 1, "language": "English", "hideout_name": "Test Hideout", "hideout_hash": 12345,
    "environment": "", "doodads": {"Placeholder A": {"hash": 1, "x": 10, "y": 20, "r": 0, "fv": 0},
                                   "Placeholder B": {"hash": 2, "x": 30, "y": 40, "r": 0, "fv": 0}},
}, indent=2).encode()

LISTING = {"title": "Boss carry", "category": "Boss Carry", "league": "Standard", "price": 2,
           "currency": "divine", "contact": "AliceChar", "description": "Two kills per run."}

CRAFT = {"title": "Spear of tests", "game_version": "0.0.test", "league": "Standard", "category": "Weapon",
         "base_item": {"base": "Test Spear"}, "notes": "notes",
         "steps": [{"op": "a"}, {"op": "b"}, {"op": "c"}], "material_costs": [{"name": "orb", "qty": 1}]}


@pytest.fixture
def clock():
    return Clock(utc(2026, 11, 29, 12, 0))


def make_backend(clock, name=None, **kw):
    db = sqlite3.connect(":memory:")
    backend = LocalBackend(db, clock=clock, **kw)
    if name:
        backend.sign_in(name=name)
    return backend


@pytest.fixture
def alice(clock):
    return make_backend(clock, "Alice")


@pytest.fixture
def bob(clock):
    return make_backend(clock, "Bob")


def share(src, dest, kind, object_id=None):
    """Move a bundle from one installation to another through the paste form."""
    return dest.import_bundle(src.export_text(kind, object_id))


# =========================================================================================== identity

def test_schema_is_versioned_and_idempotent(clock):
    db = sqlite3.connect(":memory:")
    community.ensure_schema(db)
    community.ensure_schema(db)
    assert storage.schema_version(db, "community") == len(community.MIGRATIONS)
    names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"community_listings", "community_drafts"} <= names
    assert not {"community_vouchers", "community_redemptions", "community_grants"} & names


def test_sign_in_creates_one_local_profile(clock):
    backend = make_backend(clock)
    assert backend.session() is None
    assert "No local profile" in backend.status().detail
    with pytest.raises(NotSignedIn):
        backend.identity()
    with pytest.raises(ValidationError):
        backend.sign_in()
    session = backend.sign_in(name="  Exile  ")
    assert session.identity.name == "Exile" and session.backend == "local" and session.expires_at is None
    first_id = session.identity.id
    backend.sign_out()
    assert backend.session() is None
    assert "Signed out" in backend.status().detail
    with pytest.raises(NotSignedIn):
        backend.create_listing(LISTING)
    again = backend.sign_in(name="Renamed")
    assert again.identity.id == first_id and again.identity.name == "Renamed"
    assert backend.status().signed_in


def test_expired_local_session(clock):
    backend = make_backend(clock, session_ttl=3600)
    session = backend.sign_in(name="Exile")
    assert session.expires_at == clock.t + 3600
    listing = backend.create_listing(LISTING)
    clock.advance(3601)
    assert backend.session() is None
    assert "expired" in backend.status().detail
    with pytest.raises(SessionExpired):
        backend.identity()
    with pytest.raises(SessionExpired):
        backend.create_listing(LISTING)
    with pytest.raises(NotSignedIn):                     # SessionExpired is a NotSignedIn
        backend.claim_daily()
    backend.get_listing(listing.id)                      # public reads still work
    backend.sign_in()
    assert backend.get_listing(listing.id).is_owner      # nothing was lost


# ====================================================================================== service board

def test_create_listing_is_idempotent(alice):
    rid = community.new_request_id()
    first = alice.create_listing(LISTING, request_id=rid)
    second = alice.create_listing(LISTING, request_id=rid)
    assert first.id == second.id
    assert len(alice.list_listings(mine=True)) == 1
    assert alice.player_card().coins == 1.0              # rewarded once
    with pytest.raises(Conflict):                        # same id, different action
        alice.publish_craft(CRAFT, request_id=rid)
    assert first.is_owner and first.status == "open" and first.revision == 1


def test_listing_validation(alice):
    with pytest.raises(ValidationError) as info:
        alice.create_listing({"title": "", "category": "Boss Carry", "league": "Standard", "price": 5})
    assert {"title", "currency"} <= set(info.value.fields)
    with pytest.raises(ValidationError):
        alice.create_listing({**LISTING, "kind": "barter"})
    with pytest.raises(ValidationError):
        alice.create_listing({**LISTING, "price": float("nan")})


def test_listing_coin_reward_is_capped_per_day(alice, clock):
    for _ in range(community.LISTING_REWARDS_PER_DAY + 2):
        alice.create_listing(LISTING)
    assert alice.player_card().coins == community.LISTING_REWARDS_PER_DAY * community.LISTING_COINS
    clock.advance(DAY)
    alice.create_listing(LISTING)
    assert alice.player_card().coins == (community.LISTING_REWARDS_PER_DAY + 1) * community.LISTING_COINS


def test_join_by_bundle_round_trip_and_duplicate_join(alice, bob):
    listing = alice.create_listing(LISTING)
    result = share(alice, bob, "listing", listing.id)
    assert result.created and result.kind == "listing"
    copy = bob.get_listing(listing.id)
    assert copy.origin == "import" and not copy.is_owner and copy.owner_name == "Alice"
    assert community.join_terms(copy)["direction"] == "pay"
    assert community.contact_text(copy).startswith("@AliceChar ")

    rid = community.new_request_id()
    joined = bob.join_listing(listing.id, note="ready", request_id=rid)
    assert joined.my_status == "joined"
    bob.join_listing(listing.id, request_id=rid)          # replay
    bob.join_listing(listing.id)                          # different id, already joined: no change
    assert len(bob.get_listing(listing.id).participants) == 1
    assert bob.player_card().xp == community.XP_RULES["listing_joined"]

    # Bob sends his copy back: Alice's listing gains him as a participant, once.
    back = share(bob, alice, "listing", listing.id)
    assert back.updated and "Bob joined" in back.detail
    again = share(bob, alice, "listing", listing.id)
    assert not again.updated and "already joined" in again.detail
    mine = alice.get_listing(listing.id)
    assert [p.name for p in mine.active_participants] == ["Bob"]
    assert mine.revision == 2


def test_owner_only_edits(alice, bob):
    listing = alice.create_listing(LISTING)
    share(alice, bob, "listing", listing.id)
    with pytest.raises(PermissionDenied):
        bob.update_listing(listing.id, {"title": "mine now"})
    with pytest.raises(PermissionDenied):
        bob.close_listing(listing.id)
    with pytest.raises(PermissionDenied):
        bob.set_participant_status(listing.id, bob.identity().id, "confirmed")
    with pytest.raises(ValidationError):
        alice.join_listing(listing.id)                    # cannot join your own
    updated = alice.update_listing(listing.id, {"title": "Better carry", "status": "in_progress"})
    assert updated.title == "Better carry" and updated.status == "in_progress" and updated.revision == 2
    with pytest.raises(ValidationError):
        alice.update_listing(listing.id, {"owner_id": "x"})
    with pytest.raises(ValidationError):
        alice.update_listing(listing.id, {"status": "completed"})

    craft = alice.publish_craft(CRAFT)
    share(alice, bob, "craft", craft.id)
    with pytest.raises(PermissionDenied):
        bob.update_craft(craft.id, {"title": "stolen"})
    with pytest.raises(PermissionDenied):
        bob.delete_craft(craft.id)
    assert alice.update_craft(craft.id, {"notes": "edited"}).notes == "edited"


def test_participants_close_and_history(alice, bob, clock):
    listing = alice.create_listing({**LISTING, "capacity": 3})
    share(alice, bob, "listing", listing.id)
    bob.join_listing(listing.id)
    share(bob, alice, "listing", listing.id)
    bob_id = bob.identity().id
    assert alice.set_participant_status(listing.id, bob_id, "confirmed").participants[0].status == "confirmed"
    with pytest.raises(ValidationError):
        alice.update_listing(listing.id, {"capacity": 0})
    assert alice.update_listing(listing.id, {"capacity": 1}).capacity == 1   # == participants: fine
    with pytest.raises(ValidationError):
        alice.close_listing(listing.id, outcome="abandoned")
    closed = alice.close_listing(listing.id)
    assert closed.status == "completed" and closed.closed_at == clock.t
    assert alice.close_listing(listing.id).status == "completed"      # same way twice: no-op
    with pytest.raises(Conflict):
        alice.close_listing(listing.id, outcome="cancelled")
    with pytest.raises(Conflict):
        alice.update_listing(listing.id, {"title": "late"})
    card = alice.player_card()
    assert card.trust == community.TRUST_COMPLETED
    actions = [e.action for e in alice.listing_history(listing.id)]
    assert actions == ["completed", "updated", "confirmed", "joined", "created"]
    assert alice.listing_history(listing.id)[1].detail == {"fields": ["capacity"]}
    assert alice.list_listings() == []                    # default view: active only
    assert [x.id for x in alice.list_listings(status="completed")] == [listing.id]
    assert alice.listing_history()[0].title == LISTING["title"]


def test_late_cancel_costs_trust(alice, bob):
    alice.claim_daily()
    listing = alice.create_listing(LISTING)
    share(alice, bob, "listing", listing.id)
    bob.join_listing(listing.id)
    share(bob, alice, "listing", listing.id)
    alice.update_listing(listing.id, {"status": "in_progress"})
    alice.close_listing(listing.id, outcome="cancelled")
    assert alice.player_card().trust == 0                 # floored at zero


def test_leave_and_removed_player_cannot_rejoin(alice, bob):
    listing = alice.create_listing(LISTING)
    share(alice, bob, "listing", listing.id)
    with pytest.raises(NotFound):
        bob.leave_listing(listing.id)
    bob.join_listing(listing.id)
    assert bob.leave_listing(listing.id).my_status == "left"
    assert bob.join_listing(listing.id).my_status == "joined"
    share(bob, alice, "listing", listing.id)
    alice.set_participant_status(listing.id, bob.identity().id, "removed")
    share(alice, bob, "listing", listing.id)              # the owner's copy updates Bob's status
    assert bob.get_listing(listing.id).my_status == "removed"
    with pytest.raises(PermissionDenied):
        bob.join_listing(listing.id)


def test_blocking(alice, bob):
    listing = alice.create_listing(LISTING)
    share(alice, bob, "listing", listing.id)
    bob.join_listing(listing.id)
    share(bob, alice, "listing", listing.id)
    bob_id = bob.identity().id
    with pytest.raises(ValidationError):
        alice.block(alice.identity().id)
    block = alice.block(bob_id, reason="spam")
    assert block.name == "Bob" and block.reason == "spam"
    assert alice.get_listing(listing.id).participants[0].status == "removed"
    assert [b.profile_id for b in alice.blocked()] == [bob_id]
    with pytest.raises(PermissionDenied):                 # nothing from Bob comes in any more
        share(bob, alice, "player_card")
    # Bob blocks Alice: her listing disappears from his board and he cannot join it.
    bob.block(alice.identity().id)
    assert bob.list_listings() == []
    with pytest.raises(PermissionDenied):
        bob.join_listing(listing.id)
    assert bob.unblock(alice.identity().id) is True
    assert bob.unblock(alice.identity().id) is False
    assert [x.id for x in bob.list_listings()] == [listing.id]


def test_listing_search_filters(alice):
    alice.create_listing(LISTING)
    alice.create_listing({**LISTING, "title": "Trial run", "category": "Trial Carry", "league": "Hardcore"})
    assert len(alice.list_listings()) == 2
    assert [x.title for x in alice.list_listings(league="Hardcore")] == ["Trial run"]
    assert [x.title for x in alice.list_listings(category="Boss Carry")] == ["Boss carry"]
    assert [x.title for x in alice.list_listings(query="trial")] == ["Trial run"]
    assert alice.list_listings(query="100%_") == []       # LIKE wildcards are literal
    assert alice.list_listings(joined=True) == []
    with pytest.raises(ValidationError):
        alice.list_listings(status="bogus")


# ======================================================================== player card, daily, shop

def test_daily_reward_streak_date_maths(clock):
    clock.t = utc(2026, 11, 29, 23, 59, 30)
    backend = make_backend(clock, "Exile")
    first = backend.claim_daily()
    assert (first.claimed, first.day, first.streak, first.coins, first.xp) == (True, "2026-11-29", 1, 1.0, 10)
    assert first.next_claim_at == utc(2026, 11, 30)
    again = backend.claim_daily()
    assert not again.claimed and again.streak == 1 and again.coins == 0
    assert not backend.player_card().can_claim

    clock.t = utc(2026, 11, 30, 0, 0, 5)                  # 35 s later, but a new UTC day
    assert backend.player_card().can_claim
    assert backend.claim_daily().streak == 2

    clock.t = utc(2026, 12, 2, 8)                         # Dec 1 skipped
    assert backend.player_card().streak == 0              # the card shows the broken streak at once
    restart = backend.claim_daily()
    assert restart.streak == 1
    card = backend.player_card()
    assert card.best_streak == 2 and card.last_claim_day == "2026-12-02"

    for day in range(3, 9):                               # Dec 3..8: six more days -> streak 7
        clock.t = utc(2026, 12, day, 12)
        reward = backend.claim_daily()
    assert reward.streak == community.STREAK_BONUS_EVERY
    assert reward.bonus_coins == community.STREAK_BONUS_COINS
    assert reward.coins == community.DAILY_COINS + community.STREAK_BONUS_COINS
    card = backend.player_card()
    assert card.best_streak == 7
    assert card.coins == 9 * community.DAILY_COINS + community.STREAK_BONUS_COINS
    assert card.xp == 9 * community.DAILY_XP


def test_year_boundary_counts_as_consecutive(clock):
    clock.t = utc(2026, 12, 31, 23, 0)
    backend = make_backend(clock, "Exile")
    backend.claim_daily()
    clock.t = utc(2027, 1, 1, 1, 0)
    assert backend.claim_daily().streak == 2


def test_levels_and_trust_ranks():
    assert [community.xp_for_level(n) for n in (1, 2, 3, 4)] == [0, 100, 400, 900]
    assert [community.level_for_xp(x) for x in (0, 99, 100, 399, 400, 900)] == [1, 1, 2, 2, 3, 4]
    assert community.trust_rank(0) == "Newcomer" and community.trust_rank(5) == "Known"
    assert community.trust_rank(20) == "Trusted" and community.trust_rank(999) == "Veteran"
    assert community.utc_day(utc(2026, 11, 29, 23, 59, 59)) == "2026-11-29"


def test_shop_purchase_and_cosmetics(alice, clock):
    with pytest.raises(Conflict):
        alice.purchase("title-artisan")
    for _ in range(community.STREAK_BONUS_EVERY):          # a week of daily claims: 7 + 5 bonus coins
        alice.claim_daily()
        clock.advance(DAY)
    assert alice.player_card().coins == 12.0
    rid = community.new_request_id()
    card = alice.purchase("title-artisan", request_id=rid)
    assert card.coins == 9.0 and card.owned == ["title-artisan"]
    alice.purchase("title-artisan", request_id=rid)
    alice.purchase("title-artisan")                       # owned already: free
    assert alice.player_card().coins == 9.0
    with pytest.raises(NotFound):
        alice.purchase("no-such-item")
    with pytest.raises(PermissionDenied):
        alice.update_profile(cosmetics={"banner": "banner-bronze"})
    with pytest.raises(ValidationError):
        alice.update_profile(cosmetics={"banner": "title-artisan"})
    card = alice.update_profile(cosmetics={"title": "title-artisan"})
    assert card.cosmetics == {"title": "title-artisan"}
    items = {i.id: i for i in alice.shop_items()}
    assert items["title-artisan"].owned and items["title-artisan"].equipped
    assert alice.update_profile(cosmetics={"title": None}).cosmetics == {}
    ledger = alice.ledger()
    assert [e["kind"] for e in ledger] == ["purchase"] + ["daily"] * 7 and ledger[0]["coins"] == -3.0


def test_leaderboard_with_imported_cards(alice, bob):
    bob.claim_daily()
    alice.create_listing(LISTING)
    share(bob, alice, "player_card")
    board = alice.leaderboard("xp")
    assert [(e.rank, e.name, e.is_self) for e in board] == [(1, "Alice", True), (2, "Bob", False)]
    assert alice.player_card(bob.identity().id).xp == community.DAILY_XP
    assert alice.leaderboard("coins")[0].value == 1.0
    alice.block(bob.identity().id)
    assert [e.name for e in alice.leaderboard("xp")] == ["Alice"]
    with pytest.raises(ValidationError):
        alice.leaderboard("karma")
    assert share(alice, alice, "player_card").detail == "This is your own card."


# ========================================================================================= hideouts

def test_hideout_publish_download_and_integrity(alice, tmp_path):
    template = alice.publish_hideout({"content": HIDEOUT_JSON, "tags": ["cozy"], "hideout_type": "Base"})
    assert template.name == "Test Hideout"                # read from the export
    assert template.sha256 == hashlib.sha256(HIDEOUT_JSON).hexdigest() and template.is_owner
    first = alice.download_hideout(template.id, tmp_path)
    assert Path(first.path).name == "Test Hideout.hideout"
    assert Path(first.path).read_bytes() == HIDEOUT_JSON
    second = alice.download_hideout(template.id, tmp_path)
    assert Path(second.path).name == "Test Hideout (2).hideout"
    assert second.template.downloads == 2
    assert [t.id for t in alice.list_hideouts(tag="COZY")] == [template.id]
    assert alice.list_hideouts(query="nothing-like-this") == []

    alice._s.db.execute("UPDATE community_hideouts SET content=? WHERE id=?",
                        (HIDEOUT_JSON.replace(b"Test", b"Tset"), template.id))
    alice._s.db.commit()
    out = tmp_path / "after"
    with pytest.raises(IntegrityError):
        alice.download_hideout(template.id, out)
    assert not out.exists() or list(out.iterdir()) == []

    with pytest.raises(IntegrityError):
        alice.publish_hideout({"name": "x", "content": b"abc", "sha256": "0" * 64})
    with pytest.raises(ValidationError):
        alice.publish_hideout({"name": "x", "content": b""})
    with pytest.raises(ValidationError):
        alice.publish_hideout({"name": "x", "content": b"x" * (community.MAX_HIDEOUT_BYTES + 1)})


def test_hideout_sharing_and_delete(alice, bob, tmp_path):
    template = alice.publish_hideout({"name": "Shared", "content": HIDEOUT_JSON})
    assert share(alice, bob, "hideout", template.id).created
    copy = bob.get_hideout(template.id)
    assert copy.origin == "import" and copy.owner_name == "Alice" and not copy.is_owner
    assert bob.hideout_content(template.id) == HIDEOUT_JSON
    assert not share(alice, bob, "hideout", template.id).created       # same content: no-op
    bob.delete_hideout(template.id)                                      # a local copy can be dropped
    with pytest.raises(NotFound):
        bob.get_hideout(template.id)
    mine = bob.publish_hideout({"name": "Bob's", "content": b"plain"})
    share(bob, alice, "hideout", mine.id)
    with pytest.raises(PermissionDenied):
        alice._s.db.execute("UPDATE community_hideouts SET origin='local' WHERE id=?", (mine.id,))
        alice._s.db.commit()
        alice.delete_hideout(mine.id)


def test_tampered_hideout_bundle_is_refused(alice, bob):
    template = alice.publish_hideout({"name": "Shared", "content": HIDEOUT_JSON})
    bundle = alice.export_bundle("hideout", template.id)
    payload = dict(bundle["payload"])
    payload["content_base64"] = base64.b64encode(b"evil").decode()
    forged = community.make_bundle("hideout", payload)     # outer checksum recomputed, inner one stale
    with pytest.raises(IntegrityError):
        bob.import_bundle(forged)
    bundle["payload"]["name"] = "changed"                  # outer checksum stale
    with pytest.raises(IntegrityError):
        bob.import_bundle(bundle)
    with pytest.raises(NotFound):
        bob.get_hideout(template.id)


def test_sniff_hideout():
    assert community.sniff_hideout(HIDEOUT_JSON) == {"format": "json", "name": "Test Hideout", "hash": 12345,
                                                     "doodads": 2}
    text = b'version = 1\nhideout_name = "Old Style"\nhideout_hash = 61953\n'
    assert community.sniff_hideout(text)["name"] == "Old Style"
    assert community.sniff_hideout(text)["hash"] == 61953
    assert community.sniff_hideout(b"\xff\xfe\x00")["format"] == "binary"


# =========================================================================================== crafts

def test_craft_publish_search_rate_branch(alice, bob):
    rid = community.new_request_id()
    craft = alice.publish_craft(CRAFT, request_id=rid)
    assert alice.publish_craft(CRAFT, request_id=rid).id == craft.id
    assert craft.base_name == "Test Spear" and craft.is_author and len(craft.steps) == 3
    with pytest.raises(ValidationError):
        alice.rate_craft(craft.id, 5)                       # own craft
    share(alice, bob, "craft", craft.id)
    with pytest.raises(ValidationError):
        bob.rate_craft(craft.id, 6)
    assert bob.rate_craft(craft.id, 4).rating == 4.0
    rated = bob.rate_craft(craft.id, 5)                    # replaces the rating
    assert (rated.rating, rated.rating_count, rated.my_rating) == (5.0, 1, 5)

    assert [c.id for c in bob.search_crafts("spear")] == [craft.id]
    assert [c.id for c in bob.search_crafts(base="Test Spear")] == [craft.id]
    assert [c.id for c in bob.search_crafts(author="alice")] == [craft.id]
    assert bob.search_crafts(category="Armour") == []
    with pytest.raises(ValidationError):
        bob.search_crafts(sort="random")

    draft = bob.branch_craft(craft.id, from_step=2)
    assert draft["parent_craft_id"] == craft.id and len(draft["steps"]) == 2
    draft["steps"].append({"op": "bob"})
    branch = bob.publish_craft(draft)
    assert branch.credits == [{"id": alice.identity().id, "name": "Alice", "craft_id": craft.id}]
    assert branch.branched_from_step == 2
    assert len(bob.get_craft(craft.id).steps) == 3        # original untouched
    with pytest.raises(ValidationError):
        bob.branch_craft(craft.id, from_step=9)

    # ratings travel back with the craft bundle
    share(bob, alice, "craft", craft.id)
    assert alice.get_craft(craft.id).rating_count == 1
    share(bob, alice, "craft", branch.id)
    alice.delete_craft(craft.id)
    with pytest.raises(NotFound):
        alice.get_craft(craft.id)
    assert alice.get_craft(branch.id).credits[0]["craft_id"] == craft.id
    assert [c.id for c in alice.search_crafts(sort="rating")] == [branch.id]


def test_craft_validation(alice):
    with pytest.raises(ValidationError) as info:
        alice.publish_craft({"title": "t", "steps": [], "base_item": None})
    assert {"steps", "base_item"} <= set(info.value.fields)
    with pytest.raises(ValidationError):
        alice.publish_craft({**CRAFT, "parent_craft_id": "unknown"})


# =========================================================================================== drafts

def test_failed_publish_keeps_draft(clock):
    backend = make_backend(clock)
    drafts = Drafts(backend._s.db, clock=clock)
    with pytest.raises(NotSignedIn) as info:
        community.publish(backend, drafts, "listing", LISTING)
    draft_id = info.value.draft_id
    kept = drafts.get(draft_id)
    assert kept.payload == LISTING and kept.attempts == 1 and "Sign in" in kept.last_error
    request_id = kept.request_id

    backend.sign_in(name="Exile")
    with pytest.raises(ValidationError):
        community.publish(backend, drafts, "listing", {**LISTING, "title": ""}, draft_id=draft_id)
    kept = drafts.get(draft_id)
    assert kept.attempts == 2 and kept.request_id == request_id and kept.payload["title"] == ""

    listing = community.publish(backend, drafts, "listing", LISTING, draft_id=draft_id)
    assert listing.title == LISTING["title"]
    assert drafts.list() == []
    # the retry used the draft's request id: replaying it gives the same listing
    assert backend.create_listing(LISTING, request_id=request_id).id == listing.id


def test_drafts_store_hideout_bytes_and_order(clock):
    backend = make_backend(clock, "Exile")
    drafts = Drafts(backend._s.db, clock=clock)
    first = drafts.save("hideout", {"name": "H", "content": HIDEOUT_JSON})
    assert "content" not in first.payload and base64.b64decode(first.payload["content_base64"]) == HIDEOUT_JSON
    clock.advance(1)
    drafts.save("craft", CRAFT)
    assert [d.kind for d in drafts.list()] == ["craft", "hideout"]
    assert [d.kind for d in drafts.list("hideout")] == ["hideout"]
    with pytest.raises(ValidationError):
        drafts.save("craft", CRAFT, draft_id=first.id)
    with pytest.raises(ValidationError):
        drafts.save("poem", {})
    template = drafts.publish(backend, first.id)
    assert template.sha256 == hashlib.sha256(HIDEOUT_JSON).hexdigest()
    assert drafts.delete(first.id) is False


# =========================================================================================== speedrun

def test_speedrun_board(alice, bob):
    with pytest.raises(ValidationError, match="Practice"):
        alice.submit_run({"league": "Standard", "time_ms": 1000, "practice": True})
    with pytest.raises(ValidationError):
        alice.submit_run({"league": "Standard", "time_ms": 1000,
                          "splits": [{"name": "Act 1", "time_ms": 600}, {"name": "Act 2", "time_ms": 500}]})
    with pytest.raises(ValidationError):
        alice.submit_run({"league": "Standard", "time_ms": 1000, "video_url": "javascript:alert(1)"})
    rid = community.new_request_id()
    slow = alice.submit_run({"league": "Standard", "time_ms": 3_600_000,
                             "splits": [{"name": "Act 1", "time_ms": 1_000_000}]}, request_id=rid)
    assert alice.submit_run({"league": "Standard", "time_ms": 1}, request_id=rid).id == slow.id
    fast = alice.submit_run({"league": "Standard", "time_ms": 3_000_000, "video_url": "https://v.example/1"})
    assert fast.status == "pending" and fast.rank == 1
    with pytest.raises(Conflict):
        alice.submit_run({"league": "Standard", "time_ms": 2_000_000, "video_url": "https://v.example/2"})
    bob_run = bob.submit_run({"league": "Standard", "time_ms": 3_300_000})
    share(bob, alice, "run", bob_run.id)
    board = alice.list_runs(league="Standard")
    assert [(r.rank, r.runner_name, r.is_self) for r in board] == [
        (1, "Alice", True), (2, "Bob", False), (3, "Alice", True)]
    assert len(alice.list_runs(mine=True)) == 2
    alice.withdraw_run(bob_run.id)                          # imported copy may be dropped
    assert len(alice.list_runs()) == 2


# ========================================================================================== bundles

def test_bundle_encoding(alice, tmp_path):
    listing = alice.create_listing(LISTING)
    text = alice.export_text("listing", listing.id)
    assert text.startswith(community.BUNDLE_PREFIX) and "\n" not in text
    bundle = community.decode_bundle(text)
    assert bundle["kind"] == "listing" and bundle["exported_by"]["name"] == "Alice"
    assert "is_owner" not in bundle["payload"]
    wrapped = text[:40] + "\n" + text[40:]                  # chat clients wrap long lines
    assert community.decode_bundle(wrapped)["sha256"] == bundle["sha256"]
    with pytest.raises(ValidationError, match="damaged"):
        community.decode_bundle(text[:-10])
    with pytest.raises(ValidationError):
        community.decode_bundle("hello")
    with pytest.raises(ValidationError, match="newer"):
        community.decode_bundle({**bundle, "version": community.BUNDLE_VERSION + 1})
    path = alice.export_file("listing", listing.id, tmp_path / "listing.json")
    assert community.decode_bundle(path.read_bytes())["payload"]["id"] == listing.id
    with pytest.raises(ValidationError):
        alice.export_bundle("listing")


def test_import_never_overwrites_own_or_newer(alice, bob):
    listing = alice.create_listing(LISTING)
    share(alice, bob, "listing", listing.id)
    old = bob.export_bundle("listing", listing.id)
    alice.update_listing(listing.id, {"title": "v2"})
    share(alice, bob, "listing", listing.id)
    assert bob.get_listing(listing.id).title == "v2"
    stale = bob.import_bundle(old)
    assert not stale.updated and bob.get_listing(listing.id).title == "v2"
    craft = alice.publish_craft(CRAFT)
    assert not share(alice, alice, "craft", craft.id).updated


# =========================================================================================== remote

def reply(status, obj=None, headers=None):
    body = b"" if obj is None else (obj if isinstance(obj, bytes) else json.dumps(obj).encode())
    return status, dict(headers or {}), body


class FakeService:
    """In-memory transport: routes map (METHOD, path-after-/v1) to queued replies or callables."""

    def __init__(self):
        self.routes = {}
        self.calls = []

    def on(self, method, path, *replies):
        self.routes[(method, path)] = list(replies)

    def __call__(self, method, url, body, headers, timeout):
        parts = urlsplit(url)
        path = parts.path[len("/v1"):]
        self.calls.append({"method": method, "path": path, "query": parse_qs(parts.query),
                           "body": json.loads(body) if body else None, "headers": dict(headers)})
        queue = self.routes.get((method, path))
        if not queue:
            return reply(404, {"error": {"code": "not_found", "message": f"no route {method} {path}"}})
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        return answer(method, path, body, headers) if callable(answer) else answer


IDENTITY = {"id": "u1", "name": "Remote Exile", "provider": "discord", "created_at": 1.0}


@pytest.fixture
def remote(clock):
    service = FakeService()
    sleeps = []
    backend = RemoteBackend("https://svc.example/", secrets=MemorySecrets(), transport=service, clock=clock,
                            sleep=sleeps.append)
    backend.sleeps = sleeps
    return backend, service


def signed_in(backend, service, clock, expires_in=3600):
    service.on("POST", "/auth/exchange", reply(200, {"token": "t1", "refresh_token": "r1",
                                                     "expires_in": expires_in, "identity": IDENTITY}))
    return backend.sign_in(code=" ABC123 ")


def test_remote_not_configured_by_default(monkeypatch, clock):
    monkeypatch.delenv(community.ENV_REMOTE_URL, raising=False)
    backend = RemoteBackend(settings=FakeSettings(), secrets=MemorySecrets())
    assert not backend.configured
    status = backend.status()
    assert status.name == "remote" and not status.configured and "Not configured" in status.detail
    assert backend.session() is None
    for call in (lambda: backend.list_listings(), lambda: backend.sign_in(code="x"),
                 lambda: backend.create_listing(LISTING), backend.sign_in_url):
        with pytest.raises(NotConfigured):
            call()
    backend.sign_out()                                      # always works

    db = sqlite3.connect(":memory:")
    assert isinstance(community.get_backend(db, settings=FakeSettings(backend="local")), LocalBackend)
    chosen = community.get_backend(db, settings=FakeSettings(backend="remote"), secrets=MemorySecrets())
    assert isinstance(chosen, RemoteBackend) and not chosen.status().configured
    monkeypatch.setenv(community.ENV_REMOTE_URL, "https://env.example")
    assert RemoteBackend(settings=FakeSettings(), secrets=MemorySecrets()).base_url == "https://env.example"


def test_remote_sign_in_stores_session_in_secret_store(remote, clock):
    backend, service = remote
    session = signed_in(backend, service, clock)
    assert session.identity.name == "Remote Exile" and session.expires_at == clock.t + 3600
    assert service.calls[0]["body"] == {"code": "ABC123"}
    assert "Authorization" not in service.calls[0]["headers"]
    stored = json.loads(backend._secrets.get(backend.session_key))
    assert stored["token"] == "t1" and stored["refresh_token"] == "r1"
    assert "Signed in as Remote Exile" in backend.status().detail
    assert backend.sign_in_url().startswith("https://svc.example/v1/auth/start?")

    service.on("GET", "/listings", reply(200, {"items": [{"id": "l1", "owner_id": "u1", "title": "x",
                                                          "participants": [{"profile_id": "u2"}]}]}))
    listings = backend.list_listings(league="Standard", query="boss")
    assert listings[0].is_owner and listings[0].origin == "remote"
    call = service.calls[-1]
    assert call["headers"]["Authorization"] == "Bearer t1"
    assert call["query"] == {"league": ["Standard"], "status": ["active"], "q": ["boss"], "limit": ["100"]}

    service.on("POST", "/auth/logout", reply(204))
    backend.sign_out()
    assert backend.session() is None and backend.session_key not in backend._secrets.values
    # a fresh adapter on the same secret store resumes a stored session
    signed_in(backend, service, clock)
    resumed = RemoteBackend("https://svc.example", secrets=backend._secrets, transport=service, clock=clock)
    assert resumed.session().identity.id == "u1"


def test_remote_sign_in_with_token_is_verified(remote, clock):
    backend, service = remote
    service.on("GET", "/me", reply(401, {"error": {"code": "unauthorized", "message": "bad token"}}))
    with pytest.raises(SessionExpired):
        backend.sign_in(token="wrong")
    assert backend.session() is None
    service.on("GET", "/me", reply(200, {"identity": IDENTITY}))
    assert backend.sign_in(token="good").identity.id == "u1"
    assert service.calls[-1]["headers"]["Authorization"] == "Bearer good"
    with pytest.raises(ValidationError):
        backend.sign_in()


def test_remote_token_expiry_refresh_and_failure(remote, clock):
    backend, service = remote
    signed_in(backend, service, clock, expires_in=600)
    clock.advance(590)                                      # inside the renewal margin
    service.on("POST", "/auth/refresh", reply(200, {"token": "t2", "expires_in": 600}))
    service.on("GET", "/players/me", reply(200, {"profile_id": "u1", "name": "Remote Exile"}))
    assert backend.player_card().name == "Remote Exile"
    assert [c["path"] for c in service.calls[-2:]] == ["/auth/refresh", "/players/me"]
    assert service.calls[-2]["body"] == {"refresh_token": "r1"}
    assert service.calls[-1]["headers"]["Authorization"] == "Bearer t2"
    stored = json.loads(backend._secrets.get(backend.session_key))
    assert stored["token"] == "t2" and stored["refresh_token"] == "r1" and stored["identity"]["id"] == "u1"

    clock.advance(700)                                      # expired, refresh now refused
    service.on("POST", "/auth/refresh", reply(401, {"error": "refresh token revoked"}))
    with pytest.raises(SessionExpired):
        backend.player_card()
    assert backend.session() is None
    assert "expired" in backend.status().detail
    with pytest.raises(SessionExpired):
        backend.create_listing(LISTING)
    assert "token" not in json.loads(backend._secrets.get(backend.session_key))


def test_remote_401_mid_call_refreshes_once(remote, clock):
    backend, service = remote
    signed_in(backend, service, clock)
    service.on("GET", "/players/me", reply(401), reply(200, {"profile_id": "u1", "name": "Remote Exile"}))
    service.on("POST", "/auth/refresh", reply(200, {"token": "t2", "expires_in": 3600}))
    card = backend.player_card()
    assert card.is_self and card.name == "Remote Exile"
    assert [c["path"] for c in service.calls[-3:]] == ["/players/me", "/auth/refresh", "/players/me"]
    service.on("GET", "/players/me", reply(401))           # revoked server side: refresh works, call doesn't
    with pytest.raises(SessionExpired):
        backend.player_card()


def test_remote_retries_rejected_writes_with_same_idempotency_key(remote, clock):
    backend, service = remote
    signed_in(backend, service, clock)
    created = {"id": "l9", "owner_id": "u1", "title": LISTING["title"], "status": "open"}
    service.on("POST", "/listings", reply(503, {"error": "maintenance"}, {"retry-after": "2"}),
               reply(429, None, {"retry-after": "1"}), reply(201, created))
    listing = backend.create_listing(LISTING, request_id="req-1")
    assert listing.id == "l9" and listing.is_owner
    posts = [c for c in service.calls if c["path"] == "/listings"]
    assert len(posts) == 3 and {c["headers"]["Idempotency-Key"] for c in posts} == {"req-1"}
    assert posts[0]["body"]["title"] == LISTING["title"] and posts[0]["body"]["price"] == 2.0
    assert backend.sleeps == [2.0, 1.0]

    service.on("POST", "/listings/l9/join", reply(503), reply(503), reply(503), reply(200, created))
    with pytest.raises(ServiceUnavailable) as info:
        backend.join_listing("l9", request_id="join-1")
    assert info.value.status == 503 and info.value.request_id == "join-1"
    joins = [c for c in service.calls if c["path"] == "/listings/l9/join"]
    assert len(joins) == 3                                  # first try + max_retries
    assert backend.join_listing("l9", request_id="join-1").id == "l9"   # caller's retry, same key

    service.on("POST", "/listings/l9/leave", reply(429, None, {"retry-after": "120"}))
    with pytest.raises(ServiceUnavailable) as info:         # too long to wait inside the call
        backend.leave_listing("l9")
    assert info.value.retry_after == 120.0
    assert service.calls[-1]["path"] == "/listings/l9/leave"
    assert service.calls[-1]["headers"]["Idempotency-Key"]  # a key is generated when none is given

    service.on("POST", "/crafts", ServiceUnavailable("no route to host"))
    with pytest.raises(ServiceUnavailable):
        backend.publish_craft(CRAFT, request_id="c-1")
    assert len([c for c in service.calls if c["path"] == "/crafts"]) == 3


def test_remote_error_mapping(remote, clock):
    backend, service = remote
    signed_in(backend, service, clock)
    service.on("GET", "/listings/a", reply(404, {"error": {"code": "not_found", "message": "gone"}}))
    service.on("PATCH", "/listings/a", reply(403, {"error": {"code": "forbidden", "message": "owner only"}}))
    service.on("POST", "/listings/a/join", reply(409, {"error": {"code": "conflict", "message": "listing full"}}))
    service.on("POST", "/hideouts", reply(422, {"error": {"code": "invalid", "message": "bad",
                                                          "fields": {"name": "too long"}}}))
    service.on("GET", "/shop", reply(200, b"<html>"))
    with pytest.raises(NotFound, match="gone"):
        backend.get_listing("a")
    with pytest.raises(PermissionDenied, match="owner only"):
        backend.update_listing("a", {"title": "x"})
    with pytest.raises(Conflict, match="listing full"):
        backend.join_listing("a")
    with pytest.raises(ValidationError) as info:
        backend.publish_hideout({"name": "n", "content": b"c"})
    assert info.value.fields == {"name": "too long"}
    with pytest.raises(CommunityError, match="unreadable"):
        backend.shop_items()
    with pytest.raises(ValidationError):                    # validated before anything is sent
        backend.create_listing({"title": ""})
    assert backend.unblock("nobody") is False


def test_remote_hideout_download_integrity(remote, clock, tmp_path):
    backend, service = remote
    signed_in(backend, service, clock)
    digest = hashlib.sha256(HIDEOUT_JSON).hexdigest()
    meta = {"id": "h1", "owner_id": "u2", "name": "Remote Hideout", "sha256": digest, "size": len(HIDEOUT_JSON)}
    service.on("GET", "/hideouts/h1", reply(200, meta))
    service.on("GET", "/hideouts/h1/content", reply(200, HIDEOUT_JSON[:-5]))
    with pytest.raises(IntegrityError):
        backend.download_hideout("h1", tmp_path / "dl")
    assert not (tmp_path / "dl").exists() or list((tmp_path / "dl").iterdir()) == []
    service.on("GET", "/hideouts/h1/content", reply(200, HIDEOUT_JSON))
    done = backend.download_hideout("h1", tmp_path / "dl")
    assert Path(done.path).read_bytes() == HIDEOUT_JSON and done.sha256 == digest
    service.on("GET", "/hideouts/h1", reply(200, {**meta, "sha256": ""}))
    with pytest.raises(IntegrityError, match="no checksum"):
        backend.hideout_content("h1")

    service.on("POST", "/hideouts", reply(201, {**meta, "owner_id": "u1"}))
    published = backend.publish_hideout({"name": "Mine", "content": HIDEOUT_JSON}, request_id="h-1")
    assert published.is_owner
    body = service.calls[-1]["body"]
    assert body["sha256"] == digest and base64.b64decode(body["content_base64"]) == HIDEOUT_JSON


class MemoryCache:
    def __init__(self):
        self.values = {}

    def put_json(self, key, obj, ttl=None, meta=None):
        self.values[key] = json.loads(json.dumps(obj))
        return True

    def get_json(self, key, default=None, *, allow_stale=False, max_age=None):
        return self.values.get(key, default)


def test_remote_reads_fall_back_to_last_good_copy(clock):
    service = FakeService()
    backend = RemoteBackend("https://svc.example", secrets=MemorySecrets(), transport=service, clock=clock,
                            sleep=lambda s: None, cache=MemoryCache())
    service.on("GET", "/crafts", reply(200, {"items": [{"id": "c1", "title": "Old", "author_id": "u3"}]}))
    assert backend.search_crafts()[0].title == "Old" and not backend.last_read.stale
    fetched = clock.t
    clock.advance(300)
    service.on("GET", "/crafts", reply(503))
    crafts = backend.search_crafts()
    assert crafts[0].title == "Old"
    assert backend.last_read.stale and backend.last_read.fetched_at == fetched and "HTTP 503" in backend.last_read.error
    with pytest.raises(ServiceUnavailable):                 # nothing cached for this query
        backend.search_crafts("other")


def test_remote_unsupported_import(remote):
    backend, _service = remote
    with pytest.raises(community.Unsupported):
        backend.import_bundle("{}")


def test_remote_through_core_net_against_local_http_server(tmp_path, clock, monkeypatch):
    """The default transport (core.net) speaks the contract to a real HTTP server on 127.0.0.1."""
    from core import net

    for var in ("POE2MT_OFFLINE", "POE2MT_FIXTURES", "POE2MT_RECORD"):
        monkeypatch.delenv(var, raising=False)
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def _answer(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if length else None
            seen.append({"method": self.command, "path": self.path, "body": body,
                         "auth": self.headers.get("Authorization"), "key": self.headers.get("Idempotency-Key"),
                         "agent": self.headers.get("User-Agent")})
            if self.path == "/v1/auth/exchange":
                status, doc = 200, {"token": "tok", "expires_in": 3600, "identity": IDENTITY}
            elif self.path == "/v1/listings" and self.command == "POST":
                status, doc = 201, {"id": "l1", "owner_id": "u1", **body}
            elif self.path.startswith("/v1/listings/l1") and self.command == "PATCH":
                status, doc = 403, {"error": {"code": "forbidden", "message": "owner only"}}
            else:
                status, doc = 404, {"error": {"code": "not_found", "message": "nope"}}
            data = json.dumps(doc).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _answer

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = net.Client(cache_dir=tmp_path / "http")
        backend = RemoteBackend(f"http://127.0.0.1:{server.server_port}", secrets=MemorySecrets(), clock=clock,
                                transport=community._net_transport(client))
        assert backend.sign_in(code="c").identity.id == "u1"
        listing = backend.create_listing(LISTING, request_id="net-1")
        assert listing.id == "l1" and listing.is_owner
        with pytest.raises(PermissionDenied, match="owner only"):
            backend.update_listing("l1", {"title": "x"})
        with pytest.raises(NotFound):
            backend.get_hideout("zzz")
    finally:
        server.shutdown()
        server.server_close()
    post = next(s for s in seen if s["path"] == "/v1/listings")
    assert post["auth"] == "Bearer tok" and post["key"] == "net-1"
    assert post["agent"].startswith("OpenExile/")
    assert [s["method"] for s in seen] == ["POST", "POST", "PATCH", "GET"]


def test_remote_unreachable_through_core_net(tmp_path, clock, monkeypatch):
    from core import net
    monkeypatch.setenv("POE2MT_OFFLINE", "1")
    backend = RemoteBackend("https://svc.example", secrets=MemorySecrets(), clock=clock, sleep=lambda s: None,
                            transport=community._net_transport(net.Client(cache_dir=tmp_path / "http")))
    with pytest.raises(ServiceUnavailable, match="cannot be reached"):
        backend.list_listings()


def test_remote_session_isolated_by_server():
    secrets = MemorySecrets()
    first = RemoteBackend("https://first.example", secrets=secrets)
    second = RemoteBackend("https://second.example", secrets=secrets)
    secrets.set(community.SECRET_SESSION, '{"token":"legacy"}')
    first._save({"token": "first"})
    assert second._load() is None
    assert secrets.get(community.SECRET_SESSION) is None
    assert not RemoteBackend("http://remote.example").configured
