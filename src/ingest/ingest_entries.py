"""
Tournament + entries + deck cards ingestion.

Parses JSON entries with fields like:
- Tournament (name), Date, AnchorUri, Player, Archetype{Archetype, Color, Companion}
- Mainboard/Sideboard [{Count, CardName}]
Creates/links:
- tournaments
- tournament_entries (wins/losses/draws left at defaults)
- deck_cards
"""

from datetime import datetime
from typing import Dict, List, Any, Optional, Tuple
from sqlalchemy.orm import Session

# Local imports (path manipulation handled by caller script)
from ingest.ingest_matches import (
    process_rounds_for_tournament,
    process_matchups_from_entries,
    process_embedded_rounds_data,
)
from models import (
    Tournament,
    TournamentEntry,
    DeckCard,
    Card,
    Player,
    Archetype,
    Format,
    BoardType,
    TournamentSource,
)
from ingest.ingest_players import normalize_player_handle
from ingest.ingest_archetypes import normalize_archetype_name
from ingest.ingest_cards import normalize_card_name, CardCache, fetch_scryfall_data
from ingest.rounds_finder import find_rounds_file, TournamentSearchCriteria


def parse_iso_datetime(dt_str: str) -> datetime:
    """Parse ISO 8601 datetime string without timezone."""
    return datetime.fromisoformat(dt_str)


def detect_source(anchor_uri: Optional[str]) -> TournamentSource:
    """Infer tournament source from URL."""
    if not anchor_uri:
        return TournamentSource.OTHER
    lowered = anchor_uri.lower()
    if "mtgo.com" in lowered:
        return TournamentSource.MTGO
    if "melee" in lowered or "mtgmelee" in lowered:
        return TournamentSource.MELEE
    if "cardsrealm" in lowered:
        return TournamentSource.CARDSREALM
    return TournamentSource.OTHER


def clean_mtgo_url(url: Optional[str]) -> Optional[str]:
    """Remove fragment (hash) from mtgo.com URLs."""
    if not url:
        return url
    if "mtgo.com" in url.lower() and "#" in url:
        return url.split("#")[0]
    return url


def get_or_create_tournament(
    session: Session,
    cache: Dict[str, Tournament],
    name: str,
    date: datetime,
    format_id: str,
    link: Optional[str],
    source: TournamentSource,
) -> Tuple[Tournament, bool]:
    """
    Returns: (tournament, created)
    created=True if a new Tournament was inserted this run.
    """
    key = f"{name}|{date.isoformat()}|{format_id}"
    if key in cache:
        return cache[key], False

    existing = (
        session.query(Tournament)
        .filter(
            Tournament.name == name,
            Tournament.date == date,
            Tournament.format_id == format_id,
        )
        .first()
    )
    if existing:
        cache[key] = existing
        return existing, False

    t = Tournament(
        name=name,
        date=date,
        format_id=format_id,
        source=source,
        link=clean_mtgo_url(link),
    )
    session.add(t)
    session.flush()
    cache[key] = t
    return t, True


def get_player(
    session: Session, cache: Dict[str, Player], handle: str
) -> Optional[Player]:
    norm = normalize_player_handle(handle)
    if norm in cache:
        return cache[norm]
    p = session.query(Player).filter(Player.normalized_handle == norm).first()
    if p:
        cache[norm] = p
    return p


def get_archetype(
    session: Session, cache: Dict[str, Archetype], format_id: str, name: str
) -> Optional[Archetype]:
    norm = normalize_archetype_name(name)
    key = f"{format_id}|{norm}"
    if key in cache:
        return cache[key]
    a = (
        session.query(Archetype)
        .filter(Archetype.format_id == format_id, Archetype.name == norm)
        .first()
    )
    if a:
        cache[key] = a
    return a


def get_card(session: Session, card_cache: CardCache, name: str) -> Optional[Card]:
    """
    Get card from database using Scryfall-powered lookup.
    First checks simple name match, then uses Scryfall API if needed.
    """
    norm = normalize_card_name(name)

    # 1) Check CardCache (from ingest_cards.py logic)
    card = card_cache.get(norm)
    if card:
        return card

    # 2) Check database by stored (canonical) name
    card = session.query(Card).filter(Card.name == norm).first()
    if card:
        card_cache.add(norm, card)
        return card

    # 3) Resolve via Scryfall, then lookup by oracle_id
    scryfall_data = fetch_scryfall_data(name, card_cache)
    if not scryfall_data:
        print(f"  ⚠️ Card not found in DB and Scryfall lookup failed: {name}")
        return None

    oracle_id = scryfall_data.get("oracle_id")
    if not oracle_id:
        print(f"  ⚠️ Missing oracle_id from Scryfall for: {name}")
        return None

    # Try to find existing card by oracle_id
    existing = session.query(Card).filter(Card.scryfall_oracle_id == oracle_id).first()
    if existing:
        card_cache.add(norm, existing)
        return existing

    print(f"  ⚠️ Card not found in DB (skipping): {name}")
    return None


def upsert_entry(
    session: Session,
    tournament_id: str,
    player_id: str,
    archetype_id: str,
    decklist_url: Optional[str],
) -> Tuple[TournamentEntry, bool, bool]:
    """
    Ensure a TournamentEntry exists for (tournament_id, player_id).
    If it exists, update archetype/decklist when changed.

    Returns:
        (entry, created, archetype_changed)
    """
    entry = (
        session.query(TournamentEntry)
        .filter(
            TournamentEntry.tournament_id == tournament_id,
            TournamentEntry.player_id == player_id,
        )
        .first()
    )
    if entry:
        archetype_changed = entry.archetype_id != archetype_id
        decklist_changed = entry.decklist_url != decklist_url
        if archetype_changed or decklist_changed:
            entry.archetype_id = archetype_id
            entry.decklist_url = decklist_url
            session.flush()
        return entry, False, archetype_changed

    entry = TournamentEntry(
        tournament_id=tournament_id,
        player_id=player_id,
        archetype_id=archetype_id,
        decklist_url=decklist_url,
    )
    session.add(entry)
    session.flush()
    return entry, True, False


def upsert_deck_cards_for_entry(
    session: Session,
    entry: TournamentEntry,
    mainboard: List[Dict[str, Any]],
    sideboard: List[Dict[str, Any]],
    card_cache: CardCache,
) -> Tuple[int, int, int]:
    """
    Create deck_cards for the entry from mainboard/sideboard lists if none exist yet.
    If deck_cards already exist for the entry, skip and return (0, 0, 0).
    Returns tuple: (inserted, skipped_missing_cards, total_expected)
    """
    inserted = 0
    skipped = 0
    total_expected = 0

    # If this entry already has deck cards, skip rebuilding to keep ingest idempotent
    existing_count = (
        session.query(DeckCard).filter(DeckCard.entry_id == entry.id).count()
    )
    if existing_count > 0:
        return 0, 0, 0

    # Aggregate cards by (card_id, board) to handle duplicates
    card_aggregates = {}  # key: (card_id, board), value: total_count

    def handle_section(items: List[Dict[str, Any]], board: BoardType):
        nonlocal skipped, total_expected
        if not isinstance(items, list):
            return
        for itm in items:
            if not isinstance(itm, dict):
                continue
            count = itm.get("Count")
            name = itm.get("CardName")
            if not name or not isinstance(count, int):
                # Some JSON have numeric counts as numbers; if strings, try to coerce
                try:
                    count = int(count)
                except Exception:
                    continue
            total_expected += 1
            card = get_card(session, card_cache, name)
            if not card:
                print(f"  ⚠️ Card not found in DB (skipping): {name}")
                skipped += 1
                continue

            # Aggregate duplicate cards
            key = (card.id, board)
            if key in card_aggregates:
                card_aggregates[key] += count
            else:
                card_aggregates[key] = count

    handle_section(mainboard, BoardType.MAIN)
    handle_section(sideboard, BoardType.SIDE)

    # Insert aggregated cards. These rows are terminal (nothing reads them back
    # in this session before commit), so bulk_save_objects avoids a per-card
    # network round-trip — the dominant cost when writing to remote Postgres.
    new_cards = [
        DeckCard(entry_id=entry.id, card_id=card_id, count=total_count, board=board)
        for (card_id, board), total_count in card_aggregates.items()
    ]
    if new_cards:
        session.bulk_save_objects(new_cards)
    inserted = len(new_cards)

    return inserted, skipped, total_expected


# 60-card constructed formats. Any entry whose maindeck is far larger than 60
# (e.g. a 100-card Highlander/Canadian-Highlander list, or a 99/100-card
# Commander pile) that gets pulled into one of these formats by an upstream
# Melee query is a wrong-format event, not a real entry. duel-commander is a
# singleton format and is intentionally excluded from this guard.
SIXTY_CARD_FORMATS = {
    "standard",
    "pioneer",
    "modern",
    "legacy",
    "vintage",
    "pauper",
}
# Singleton formats (Commander, Canadian/European Highlander) require a 100-card
# maindeck, so that is where the wrong-format pollution lives. A legal 60-card
# maindeck runs 60-75 (big-mana piles), and a Yorion, Sky Nomad companion deck
# *requires* a minimum 80-card maindeck (legal in Legacy/Modern/Pioneer), with
# real lists landing at 80-86. A threshold of 100 drops the singleton piles
# without ever touching a legal Yorion deck.
WRONG_FORMAT_MAIN_THRESHOLD = 100

# Some Highlander variants (e.g. Australian/NZ "Highlander Open Series",
# "Sydney Showdown", "7pt Highlander") play a *60-card* singleton maindeck, so
# they slip past WRONG_FORMAT_MAIN_THRESHOLD (they are exactly 60 cards). Their
# tell is singleton-ness: a near-1-of maindeck. A real 60-card constructed deck
# reuses cards (playsets, or restricted 1-ofs in Vintage) and tops out well
# below 55 distinct maindeck cards (observed MTGO Vintage max ~52); a singleton
# list has ~55-60 distinct cards. We detect these at the *event* level: if a
# majority of an event's decks are singleton, the whole event is a wrong-format
# (Highlander) event and every one of its entries is dropped — this also catches
# the few Highlander decks in the event that ran extra basics and dipped below
# the per-deck cutoff.
SINGLETON_DISTINCT_MAIN_THRESHOLD = 55
SINGLETON_EVENT_FRACTION = 0.5
SINGLETON_EVENT_MIN_DECKS = 5


def _maindeck_card_count(mainboard: List[Dict[str, Any]]) -> int:
    """Total number of maindeck cards (sum of Count) for a parsed entry."""
    if not isinstance(mainboard, list):
        return 0
    total = 0
    for itm in mainboard:
        if not isinstance(itm, dict):
            continue
        try:
            total += int(itm.get("Count") or 0)
        except (TypeError, ValueError):
            continue
    return total


def _distinct_maindeck_count(mainboard: List[Dict[str, Any]]) -> int:
    """Number of distinct maindeck cards (by name) for a parsed entry."""
    if not isinstance(mainboard, list):
        return 0
    names = set()
    for itm in mainboard:
        if not isinstance(itm, dict):
            continue
        name = itm.get("CardName") or itm.get("Name")
        if name:
            names.add(str(name).strip().lower())
    return len(names)


def _is_brew_off(tournament_name: str) -> bool:
    """True for 'brew off' style events (players must bring off-meta decks)."""
    n = tournament_name.lower()
    return "brew off" in n or "brew-off" in n or "brewoff" in n


# Events that are tagged with a constructed format upstream but are played
# under different deck-building rules. Matched as lowercase name fragments
# (apostrophes normalized to ').
EXCLUDED_EVENT_NAME_FRAGMENTS = (
    # Italian "Pradisan" community series on Melee: 60+15 decks built only from
    # the commons and uncommons of one expansion. Normally tagged FreeForm, but
    # "Prada's Cup: Reality Fracture" (2026-11-03) was tagged Standard and
    # ingested as 40/40 unknown.
    "prada's cup",
)


def _is_excluded_event(tournament_name: str) -> bool:
    """True for blocklisted wrong-format event series."""
    n = (tournament_name or "").lower().replace("\u2019", "'")
    return any(fragment in n for fragment in EXCLUDED_EVENT_NAME_FRAGMENTS)


def _is_premodern(tournament_name: str, tournament_file: str = "") -> bool:
    """True for Premodern events, which the parser's `filter=Modern` substring
    match pulls into Modern (e.g. GetPaird 'PREMODERN SAMEDI')."""
    for text in (tournament_name, tournament_file):
        n = (text or "").lower()
        if "premodern" in n or "pre-modern" in n or "pre modern" in n:
            return True
    return False


def _find_wrong_format_events(
    entries: List[Dict[str, Any]],
) -> set:
    """Identify singleton (Highlander) events among 60-card-format entries.

    Returns a set of (tournament_name, date) keys whose decks are majority
    singleton — these are wrong-format events whose entries must all be dropped.
    """
    from collections import defaultdict

    ev_total: Dict[Tuple[str, str], int] = defaultdict(int)
    ev_singleton: Dict[Tuple[str, str], int] = defaultdict(int)
    for e in entries:
        t_name = e.get("Tournament")
        date_str = e.get("Date")
        if not t_name or not date_str:
            continue
        key = (t_name, date_str)
        ev_total[key] += 1
        if (
            _distinct_maindeck_count(e.get("Mainboard", []))
            >= SINGLETON_DISTINCT_MAIN_THRESHOLD
        ):
            ev_singleton[key] += 1

    wrong: set = set()
    for key, total in ev_total.items():
        if (
            total >= SINGLETON_EVENT_MIN_DECKS
            and ev_singleton[key] >= total * SINGLETON_EVENT_FRACTION
        ):
            wrong.add(key)
    return wrong


def ingest_entries(session: Session, entries: List[Dict[str, Any]], format_id: str):
    """
    Ingest tournaments, tournament entries, and deck cards based on JSON data.
    - Does not ingest matches.
    - Leaves wins/losses/draws at their default values.
    """
    print("🧾 Processing tournaments, entries, deck cards and matches...")

    t_cache: Dict[str, Tournament] = {}
    p_cache: Dict[str, Player] = {}
    a_cache: Dict[str, Archetype] = {}
    card_cache = CardCache()  # For Scryfall-powered lookups

    stats = {
        "entries_seen": 0,
        "entries_filtered": 0,
        "tournaments_created": 0,
        "tournaments_existing": 0,
        "entries_created": 0,
        "entries_existing": 0,
        "entries_updated_archetype": 0,
        "deck_card_rows_written": 0,
        "deck_cards_missing_cards": 0,
        "skipped_missing_player": 0,
        "skipped_missing_archetype": 0,
        "tournaments_missing_rounds": 0,
        "league_entries_skipped": 0,
        "pairings_seen": 0,
        "pairings_created": 0,
        "pairings_skipped_missing_entry": 0,
        "pairings_skipped_existing": 0,
        "matches_rows_inserted": 0,
        "ranks_updated": 0,
    }

    # Resolve format name for file matching
    format_obj = session.query(Format).filter(Format.id == format_id).first()
    if not format_obj:
        raise ValueError(f"Format id not found: {format_id}")
    format_name = str(format_obj.name).strip().lower()

    # Pre-load existing tournaments for this format to enable filtering
    print("🔍 Pre-loading existing tournaments for filtering...")
    existing_tournaments = (
        session.query(Tournament).filter(Tournament.format_id == format_id).all()
    )
    for t in existing_tournaments:
        cache_key = f"{t.name}|{t.date.isoformat()}|{format_id}"
        t_cache[cache_key] = t
    print(f"  📊 Found {len(existing_tournaments)} existing tournaments")

    # Pre-processing: do not skip entries from tournaments already in DB anymore
    filtered_entries = entries

    # Event-level singleton (Highlander) detection for 60-card formats. Computed
    # up front so every entry of a wrong-format event is dropped in the loop.
    wrong_format_events: set = set()
    if format_name in SIXTY_CARD_FORMATS:
        wrong_format_events = _find_wrong_format_events(filtered_entries)
        if wrong_format_events:
            print(
                f"  🚫 Detected {len(wrong_format_events)} singleton "
                f"(Highlander) event(s) in {format_name}; dropping their entries:"
            )
            for ev_name, ev_date in sorted(wrong_format_events):
                print(f"       • {ev_name} ({ev_date})")

    print(
        f"  🚮 Filtered out {stats['entries_filtered']} entries during pre-processing"
    )
    print(f"  📝 Processing {len(filtered_entries)} new entries")

    # Track tournaments we touched to finalize matches/standings after entries
    # Store both tournament and its original tournament_id for rounds file lookup
    touched_tournaments: Dict[str, Tuple[Tournament, Optional[str]]] = {}

    # Track tournaments already warned about missing rounds files
    warned_missing_rounds: set = set()

    # Track multiple rounds files warnings
    warned_multiple_rounds: set = set()

    # Track entries with Matchups data for tournaments without rounds files
    # Key: tournament_id, Value: list of (entry_id, matchups_data, player_handle)
    entries_with_matchups: Dict[str, List[Tuple[str, List[Dict[str, Any]], str]]] = {}

    # Track tournaments with embedded rounds data (e.g., Melee.gg)
    # Key: tournament_id, Value: rounds_data
    tournaments_with_embedded_rounds: Dict[str, Any] = {}

    for i, e in enumerate(filtered_entries, start=1):
        stats["entries_seen"] += 1

        # Testing guard: only process specific tournament file
        # tournament_file = e.get("TournamentFile", "")
        # if tournament_file != "modern-challenge-32-2025-08-0412806330":
        #     continue

        # Check for embedded rounds data (e.g., from Melee.gg)
        embedded_rounds = e.get("_rounds_data")

        t_name = e.get("Tournament")
        date_str = e.get("Date")
        anchor = e.get("AnchorUri")
        player_handle = e.get("Player")
        arch_obj = e.get("Archetype") or {}

        if not t_name or not date_str or not player_handle or not arch_obj:
            print(f"  ⚠️ Missing required fields in entry #{i}; skipping")
            continue

        # Brew-off events require novel decks by design; they are ~90% unknown
        # and only pollute the meta. Drop them silently.
        if _is_brew_off(t_name) or _is_excluded_event(t_name):
            stats["entries_filtered"] += 1
            continue

        # Premodern is a separate format; its events only reach Modern through
        # the parser's substring filter and are mostly unknown.
        if format_name == "modern" and _is_premodern(
            t_name, e.get("TournamentFile", "")
        ):
            stats["entries_filtered"] += 1
            continue

        # Wrong-format guard: drop Highlander/Commander-shaped lists (~100 cards)
        # that an upstream Melee query pulled into a 60-card constructed format.
        # These otherwise land in the "unknown" bucket and pollute the metagame
        # (e.g. "European Highlander Cup", "Joe King Open" tagged as Vintage).
        if format_name in SIXTY_CARD_FORMATS:
            main_count = _maindeck_card_count(e.get("Mainboard", []))
            if main_count >= WRONG_FORMAT_MAIN_THRESHOLD:
                print(
                    f"  🚫 Skipping wrong-format entry: '{t_name}' "
                    f"({main_count}-card maindeck in {format_name}); "
                    f"player='{player_handle}'"
                )
                stats["entries_filtered"] += 1
                continue
            # Drop entries belonging to a singleton (Highlander) event, even the
            # ones that ran extra basics and dipped below the per-deck cutoff.
            if (t_name, date_str) in wrong_format_events:
                stats["entries_filtered"] += 1
                continue

        try:
            t_date = parse_iso_datetime(date_str)
        except Exception:
            print(f"  ⚠️ Invalid date '{date_str}' in entry #{i}; skipping")
            continue

        # Tournament
        source = detect_source(anchor)

        # Extract tournament ID from TournamentFile for disambiguation (needed for rounds file lookup)
        tournament_file = e.get("TournamentFile", "")

        # MTGO Leagues have no pairings (players queue individually), so they
        # can never be matched to a rounds file. Drop them silently here so the
        # "Rounds file NOT found" warning below only fires for real gaps
        # (Challenges / Showcases the recorder missed).
        if source == TournamentSource.MTGO and "-league-" in tournament_file.lower():
            stats["league_entries_skipped"] += 1
            continue

        tournament_id = None
        if tournament_file:
            # Extract ID from end of filename (e.g., "modern-challenge-32-2025-08-0912807470" -> "12807470")
            import re

            # Extract just the tournament ID (after the final date pattern)
            # Pattern: format-name-YYYY-MM-DDID -> extract just ID part
            match = re.search(r"-(\d{4})-(\d{2})-(\d{2})(\d+)$", tournament_file)
            if match:
                tournament_id = match.group(4)  # Get just the tournament ID part

        # 1) Check cache/DB for existing tournament
        cache_key = f"{t_name}|{t_date.isoformat()}|{format_id}"
        tournament = t_cache.get(cache_key)
        is_new_tournament = False
        if not tournament:
            tournament = (
                session.query(Tournament)
                .filter(
                    Tournament.name == t_name,
                    Tournament.date == t_date,
                    Tournament.format_id == format_id,
                )
                .first()
            )
            if tournament:
                t_cache[cache_key] = tournament
            else:
                # 2) Only create if rounds data is available (embedded, file, or Matchups)

                # Check if we have embedded rounds data (already extracted at the beginning)
                if embedded_rounds is not None:
                    # We have embedded rounds, proceed with tournament creation
                    pass
                else:
                    # Decision logic based on source type:
                    # - MELEE: Check Matchups first (primary), rounds file second (fallback)
                    # - MTGO/CARDSREALM/OTHER: Check rounds file first (primary), Matchups second (fallback)

                    should_skip = False

                    if source == TournamentSource.MELEE:
                        # For MELEE tournaments: Matchups is the primary source
                        entry_matchups = e.get("Matchups", [])
                        has_matchups = entry_matchups and len(entry_matchups) > 0

                        if not has_matchups:
                            # Fallback: try external rounds file (rare for MELEE)
                            criteria = TournamentSearchCriteria(
                                date=t_date,
                                format_name=format_name,
                                source=source,
                                tournament_name=t_name,
                                tournament_id=tournament_id,
                                warned_multiple=warned_multiple_rounds,
                            )
                            rounds_path = find_rounds_file(criteria)

                            if not rounds_path:
                                # No Matchups AND no rounds file
                                warn_key = f"{t_name}|{t_date.date()}"
                                nov_1_2024 = datetime(2024, 11, 1).date()
                                if (
                                    warn_key not in warned_missing_rounds
                                    and t_date.date() > nov_1_2024
                                ):
                                    tournament_file = e.get("TournamentFile", "unknown")
                                    entry_player = e.get("Player", "unknown")
                                    print(
                                        f"  ⚠️ No Matchups data and no rounds file for MELEE tournament '{t_name}' on {t_date.date()} (format '{format_name}') | Entry: player='{entry_player}' file='{tournament_file}'; skipping entry"
                                    )
                                    warned_missing_rounds.add(warn_key)
                                stats["tournaments_missing_rounds"] += 1
                                should_skip = True
                    else:
                        # For MTGO/OTHER tournaments: External rounds file is the primary source
                        criteria = TournamentSearchCriteria(
                            date=t_date,
                            format_name=format_name,
                            source=source,
                            tournament_name=t_name,
                            tournament_id=tournament_id,
                            warned_multiple=warned_multiple_rounds,
                        )
                        rounds_path = find_rounds_file(criteria)

                        if not rounds_path:
                            # Fallback: check if this entry has Matchups data
                            entry_matchups = e.get("Matchups", [])
                            has_matchups = entry_matchups and len(entry_matchups) > 0

                            if not has_matchups:
                                # No rounds file AND no Matchups
                                warn_key = f"{t_name}|{t_date.date()}"
                                nov_1_2024 = datetime(2024, 11, 1).date()
                                if (
                                    warn_key not in warned_missing_rounds
                                    and t_date.date() > nov_1_2024
                                ):
                                    tournament_file = e.get("TournamentFile", "unknown")
                                    entry_player = e.get("Player", "unknown")
                                    print(
                                        f"  ⚠️ Rounds file NOT found and no Matchups data for tournament '{t_name}' on {t_date.date()} [{source.name}] (format '{format_name}') | Entry: player='{entry_player}' file='{tournament_file}'; skipping entry"
                                    )
                                    warned_missing_rounds.add(warn_key)
                                stats["tournaments_missing_rounds"] += 1
                                should_skip = True

                    if should_skip:
                        continue
                    # If we reach here, we have either Matchups or rounds file available
                tournament, is_new_tournament = get_or_create_tournament(
                    session=session,
                    cache=t_cache,
                    name=t_name,
                    date=t_date,
                    format_id=format_id,
                    link=anchor,
                    source=source,
                )
        if is_new_tournament:
            stats["tournaments_created"] += 1
        else:
            stats["tournaments_existing"] += 1

        # Track embedded rounds data for this tournament if present
        if embedded_rounds and tournament.id not in tournaments_with_embedded_rounds:
            tournaments_with_embedded_rounds[tournament.id] = embedded_rounds

        # Player
        player = get_player(session, p_cache, player_handle)
        if not player:
            print(
                f"  ⚠️ Player not found (did you ingest players first?): {player_handle}"
            )
            stats["skipped_missing_player"] += 1
            continue

        # Archetype
        arch_name = arch_obj.get("Archetype")
        if not arch_name:
            print(f"  ⚠️ Missing archetype name in entry #{i}; skipping")
            stats["skipped_missing_archetype"] += 1
            continue

        # Skip Unknown archetype with colorless (C) color
        arch_color = arch_obj.get("Color", "")
        if arch_name.lower() == "unknown" and arch_color == "C":
            stats["skipped_missing_archetype"] += 1
            continue

        archetype = get_archetype(session, a_cache, format_id, arch_name)
        if not archetype:
            print(
                f"  ⚠️ Archetype not found (did you ingest archetypes first?): {arch_name}"
            )
            stats["skipped_missing_archetype"] += 1
            continue

        # Entry (unique per tournament + player) - upsert and update if archetype changed
        entry, created, archetype_changed = upsert_entry(
            session=session,
            tournament_id=tournament.id,
            player_id=player.id,
            archetype_id=archetype.id,
            decklist_url=anchor,
        )
        if created:
            stats["entries_created"] += 1
            # Mark tournament for matches/standings finalization
            touched_tournaments[tournament.id] = (tournament, tournament_id)

            # Track Matchups data if present (for tournaments without rounds files)
            entry_matchups = e.get("Matchups", [])
            if entry_matchups and len(entry_matchups) > 0:
                if tournament.id not in entries_with_matchups:
                    entries_with_matchups[tournament.id] = []
                entries_with_matchups[tournament.id].append(
                    (entry.id, entry_matchups, player_handle)
                )
        else:
            stats["entries_existing"] += 1
            if archetype_changed:
                stats["entries_updated_archetype"] = (
                    stats.get("entries_updated_archetype", 0) + 1
                )
            continue

        # Deck cards: rebuild
        mb = e.get("Mainboard", [])
        sb = e.get("Sideboard", [])
        inserted, skipped_missing, _ = upsert_deck_cards_for_entry(
            session, entry, mb, sb, card_cache
        )
        stats["deck_card_rows_written"] += inserted
        stats["deck_cards_missing_cards"] += skipped_missing

        if (i % 500) == 0:
            session.flush()
            print(f"  📊 Processed {i}/{len(filtered_entries)} entries...")

    # After processing all entries, finalize matches + standings per tournament
    for tournament, tournament_id in touched_tournaments.values():
        # First check if this tournament has embedded rounds data (e.g., Melee.gg)
        if tournament.id in tournaments_with_embedded_rounds:
            # Process embedded rounds data
            mstats = process_embedded_rounds_data(
                session, tournament, tournaments_with_embedded_rounds[tournament.id]
            )
        elif tournament.source == TournamentSource.MTGO:
            # MTGORecorder is authoritative for MTGO Swiss data. Per-entry Matchups,
            # when present, only cover the published Top 8 bracket since the upstream
            # source regressed (~2026-04-22). Always prefer the rounds file; fall
            # back to Matchups only if the rounds file is unavailable.
            mstats = process_rounds_for_tournament(
                session, tournament, format_name, tournament_id
            )
            if mstats.get("file_missing") and tournament.id in entries_with_matchups:
                mstats = process_matchups_from_entries(
                    session, tournament.id, entries_with_matchups[tournament.id]
                )
        # Then check if this tournament has entries with Matchups data
        elif tournament.id in entries_with_matchups:
            # Process matches from Matchups field in entry JSON
            mstats = process_matchups_from_entries(
                session, tournament.id, entries_with_matchups[tournament.id]
            )
        else:
            # Try to process from rounds file (traditional approach)
            mstats = process_rounds_for_tournament(
                session, tournament, format_name, tournament_id
            )

        stats["pairings_seen"] += mstats["pairings_seen"]
        stats["pairings_created"] += mstats["pairings_created"]
        stats["pairings_skipped_missing_entry"] += mstats[
            "pairings_skipped_missing_entry"
        ]
        stats["pairings_skipped_existing"] += mstats["pairings_skipped_existing"]
        stats["matches_rows_inserted"] += mstats["matches_rows_inserted"]
        stats["ranks_updated"] += mstats["ranks_updated"]
        stats["tournaments_missing_rounds"] += mstats.get(
            "file_missing", 0
        ) + mstats.get("file_ambiguous", 0)

    print("\n📊 Entries Ingestion Summary:")
    print(f"  🧾 Entries seen: {stats['entries_seen']}")
    print(f"  🚮 Entries filtered (existing tournaments): {stats['entries_filtered']}")
    print(
        f"  🏟️ Tournaments created: {stats['tournaments_created']}, existing: {stats['tournaments_existing']}"
    )
    print(
        f"  📁 Tournaments skipped (no rounds file found): {stats['tournaments_missing_rounds']}"
    )
    print(
        f"  🏆 League entries skipped (MTGO, no pairings): {stats['league_entries_skipped']}"
    )
    print(
        f"  👤 Entries created: {stats['entries_created']}, existing: {stats['entries_existing']}"
    )
    print(
        f"  🔄 Entries updated (archetype changed): {stats['entries_updated_archetype']}"
    )
    print(f"  ⚔️ Pairings seen: {stats['pairings_seen']}")
    print(f"  ➕ Pairings created: {stats['pairings_created']}")
    print(f"  🔁 Pairings skipped (existing): {stats['pairings_skipped_existing']}")
    print(
        f"  ⚠️ Pairings skipped (missing entry): {stats['pairings_skipped_missing_entry']}"
    )
    print(f"  🧾 Match rows inserted: {stats['matches_rows_inserted']}")
    print(f"  🏁 Ranks updated: {stats['ranks_updated']}")
    print(f"  🧩 Deck card rows written (rebuilt): {stats['deck_card_rows_written']}")
    print(f"  ⚠️ Deck cards skipped (missing card): {stats['deck_cards_missing_cards']}")
