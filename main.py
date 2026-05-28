# --- START OF FILE main.py ---
import asyncio
import time
import traceback
import html
import re
from datetime import datetime
from urllib.parse import urlparse, parse_qs
from typing import Optional, List
import os
import logging

from utils.json_store import JsonFileStore

from core.settings_loader import (
    LOG, IS_TEST_MODE, FEED_URL, TEST_LAST_ENTRY_LINK, YOUTUBE_API_KEY,
    last_entry_file_path, current_directory, close_clients
)
from parsers.feed_handler import (
    read_last_entry_link, write_last_entry_link, get_new_feed_entries
)
from parsers.tracker_parser import parse_tracker_entry, ParsedTrackerEntry
from services.youtube_search import search_trailer_on_youtube
from services.ai_validator import validate_yt_title_with_gpt
from services.manual_releases import process_manual_releases
from services.titledb_manager import TitleDBManager, DEFAULT_TMP_SCREENSHOT_DIR
from services.telegram_sender import send_to_telegram, send_error_to_telegram, notify_mismatched_trailer, send_message_to_admin, send_document_to_admin
from digest.daily import digest_manager

logger = logging.getLogger(__name__)

# --- Posted links deduplication ---
# In-memory cache to avoid reading/writing the JSON file on every entry.
# Loaded once per main_loop() invocation, written incrementally on each post.
POSTED_LINKS_FILE = os.path.join("data", "posted_links.json")
_posted_links_store = JsonFileStore(POSTED_LINKS_FILE, default_factory=dict, name="posted_links")
_posted_links_cache: Optional[dict] = None


def load_posted_links() -> dict:
    """Load posted-links cache (lazy, in-memory)."""
    global _posted_links_cache
    if _posted_links_cache is None:
        _posted_links_cache = _posted_links_store.load() or {}
    return _posted_links_cache


def save_posted_link(url: str):
    """Add URL to the posted-links cache and persist to disk."""
    links = load_posted_links()
    links[url] = datetime.now().isoformat()
    # Clean entries older than 30 days
    cutoff = datetime.now().timestamp() - 30 * 86400
    pruned = {u: t for u, t in links.items()
              if datetime.fromisoformat(t).timestamp() > cutoff}
    # Mutate cache in place so callers keep a consistent view
    links.clear()
    links.update(pruned)
    _posted_links_store.save(links)

# Initialize TitleDB Manager
titledb_json_dir_relative = "titledb"
titledb_json_dir_absolute = os.path.join(current_directory, titledb_json_dir_relative)
db_manager: Optional[TitleDBManager] = None
try:
    db_manager = TitleDBManager(titledb_json_path=titledb_json_dir_relative)
except FileNotFoundError as e:
    logger.error(f"Error initializing TitleDBManager: {e}")
    logger.warning("Screenshots from titledb will be unavailable.")

def get_youtube_video_id(url: Optional[str]) -> Optional[str]:
    """Extracts YouTube video ID from various URL formats."""
    if not url: return None
    try:
        parsed_url = urlparse(url)
        if "youtube.com" in parsed_url.netloc:
            if parsed_url.path == "/watch": return parse_qs(parsed_url.query).get("v", [None])[0]
            if parsed_url.path.startswith(("/embed/", "/v/")): return parsed_url.path.split("/")[2]
        elif "youtu.be" in parsed_url.netloc: return parsed_url.path[1:]
    except Exception as e: logger.error(f"Error parsing YouTube URL {url}: {e}")
    return None


async def _search_validated_trailer(title_text: str) -> tuple:
    """Search YouTube + validate via GPT.

    Returns ``(trailer_url, video_id, found_yt_title)`` where the first two
    are ``None`` if no candidate passed validation. The third is provided so
    the caller can report a "best-but-rejected" mismatch.
    """
    try:
        candidates = await search_trailer_on_youtube(title_text, YOUTUBE_API_KEY)
    except Exception as yt_err:
        logger.warning(f"YouTube search failed for '{title_text}': {yt_err}")
        return None, None, None

    for candidate_url, candidate_title in candidates:
        try:
            is_relevant = await validate_yt_title_with_gpt(title_text, candidate_title)
        except Exception as gpt_err:
            logger.warning(f"GPT validation failed for '{candidate_title}': {gpt_err}")
            continue
        if is_relevant:
            video_id = get_youtube_video_id(candidate_url)
            if video_id:
                logger.info(f"Trailer validated: '{candidate_title}' — {candidate_url}")
            return candidate_url, video_id, candidate_title

    if candidates:
        best_url, best_title = candidates[0]
        logger.warning(f"No candidate passed validation. Best: '{best_title}'")
        try:
            await notify_mismatched_trailer(title_text, best_title, best_url)
        except Exception as notify_err:
            logger.warning(f"Failed to notify about mismatched trailer: {notify_err}")

    return None, None, None


async def _fetch_screenshots(title_text: str) -> List[str]:
    """Look up the game in TitleDB and download its screenshots, if any."""
    if not db_manager:
        return []
    game_db_data = await asyncio.to_thread(db_manager.find_game_data, title_text)
    if not game_db_data:
        return []
    nsuid_from_db = game_db_data.get('nsuId')
    screenshot_urls_from_db = game_db_data.get('screenshots', [])
    if not (screenshot_urls_from_db and isinstance(screenshot_urls_from_db, list)):
        return []
    logger.debug(f"Found {len(screenshot_urls_from_db)} screenshot URLs in titledb.")
    return await db_manager.download_screenshots(
        screenshot_urls_from_db, nsuid=nsuid_from_db, game_title=title_text
    )


def _build_digest_update_description(raw_update_text: Optional[str], is_updated: bool) -> Optional[str]:
    """Strip the "Updated:" prefix and clean HTML from raw update text for the digest."""
    if not (is_updated and raw_update_text):
        return None

    # Strip the "<b>Оновлено:</b>" / "<b>Обновлено:</b>" prefix (keep <a> link if present)
    text = re.sub(r'^<b>(<a[^>]+>(?:Оновлено|Обновлено)</a>):</b>\s*\n*', r'\1:\n', raw_update_text)
    text = re.sub(r'^<b>(?:Оновлено|Обновлено):</b>\s*\n*', '', text)
    # Remove HTML tags EXCEPT <a> tags (keep links)
    text = re.sub(r'<(?!/?a\b)[^>]+>', '', text)

    # Escape HTML entities but preserve <a> tags
    parts = re.split(r'(<a\s+[^>]*>.*?</a>)', text)
    escaped_parts = []
    for part in parts:
        if part.startswith('<a '):
            escaped_parts.append(part)
        else:
            escaped_parts.append(html.escape(part))
    text = ''.join(escaped_parts)

    description = text[:200]
    # Fix broken HTML tags from truncation
    description = re.sub(r'<a\s+[^>]*$', '', description)
    open_tags = len(re.findall(r'<a\s', description))
    close_tags = len(re.findall(r'</a>', description))
    if open_tags > close_tags:
        description = re.sub(r'<a\s+[^>]*>[^<]*$', '', description)
    return description.strip() or None


async def _process_single_entry(
    entry: dict,
    *,
    entries_to_process: list,
    last_entry_file_path: str,
    cycle_log_file: str,
) -> bool:
    """Parse, build, send, and digest-record one feed entry.

    Returns True if the entry was successfully sent to Telegram (counts
    toward processed_count). Returns False if it was skipped (dedup,
    missing fields, parse failure) or if sending failed; the caller
    keeps iterating in those cases.

    Raises :class:`StopIteration`-style sentinel via ``return None`` (None)
    when the caller should ``break`` instead of ``continue`` — currently
    that means a hard fetch failure on the tracker page.
    """
    entry_link = entry.get('link')
    entry_title_feed_or_placeholder = entry.get('title', 'TEST_MODE_FETCH_TITLE')
    if not entry_link:
        logger.warning("Skipping entry with missing link.")
        return False

    logger.info("\n--- Processing Entry ---")
    logger.info(f"Link: {entry_link}")

    # Deduplication: skip if already posted (but allow updates through)
    is_updated_entry = ("[Обновлено]" in entry_title_feed_or_placeholder
                        or "[Updated]" in entry_title_feed_or_placeholder)
    posted_links = load_posted_links()  # cached in memory
    if entry_link in posted_links and not IS_TEST_MODE and not is_updated_entry:
        logger.info(f"SKIP: Already posted {entry_link} on {posted_links[entry_link]}")
        return False

    try:
        parsed_data: Optional[ParsedTrackerEntry] = await parse_tracker_entry(
            entry_link, entry_title_feed_or_placeholder
        )
    except ValueError as parse_err:
        err_msg = str(parse_err)
        logger.warning(f"Parse failed for {entry_link}: {err_msg}")
        await send_error_to_telegram(
            f"Failed to parse tracker page.\n\n<b>Reason</b>: {html.escape(err_msg)}",
            entry_url=entry_link,
        )
        # Any fetch failure: signal caller to break out of the entries loop
        if "fetch page content" in err_msg.lower():
            logger.warning("Stopping entry processing due to fetch error. Remaining entries will be retried next run.")
            raise _StopProcessing
        return False
    except Exception as parse_err:
        logger.error(f"Unexpected error parsing {entry_link}: {parse_err}")
        await send_error_to_telegram(
            f"Unexpected parse error.\n\n<b>Error</b>: {html.escape(type(parse_err).__name__)}: {html.escape(str(parse_err))}",
            entry_url=entry_link,
        )
        return False

    if not parsed_data:
        logger.warning(f"Failed to parse data for entry: {entry_link}. Skipping.")
        await send_error_to_telegram(
            "Parser returned empty data (no exception raised).\n\n<b>Reason</b>: Unknown — check bot.log for details",
            entry_url=entry_link,
        )
        return False

    parsed = parsed_data  # named: avoids the old 9-tuple unpacking

    if not parsed.page_display_title or parsed.page_display_title == "Unknown Title":
        logger.error(f"Parser failed to extract display title for {entry_link}. Skipping.")
        await send_error_to_telegram(
            f"Parser failed to extract display title for link: {entry_link}",
            entry_url=entry_link,
        )
        return False

    title_text_for_youtube = parsed.title_text_for_youtube
    if not title_text_for_youtube:
        logger.warning(
            f"Parser failed to extract title block for YT search. "
            f"Using display title '{parsed.page_display_title}' as fallback."
        )
        title_text_for_youtube = parsed.page_display_title

    logger.info(f"Display Title: '{parsed.page_display_title}'")
    logger.info(f"Title for Search/Lookup: '{title_text_for_youtube}'")

    is_updated = is_updated_entry
    update_prefix = "<b>[Обновлено]</b> " if is_updated else ""
    title_link_html = f'<a href="{entry_link}">{html.escape(parsed.page_display_title)}</a>'
    final_title_for_telegram = f"{update_prefix}{title_link_html}"

    # Search for Trailer & Prepare Thumbnail
    current_trailer_url, video_id_for_thumbnail, _ = await _search_validated_trailer(title_text_for_youtube)
    if current_trailer_url and 'Trailer</a>' not in final_title_for_telegram:
        final_title_for_telegram += f' | <a href="{current_trailer_url}">Trailer</a>'

    # Get and Download Screenshots from TitleDB
    local_screenshot_paths: List[str] = await _fetch_screenshots(title_text_for_youtube)

    # Send to Telegram
    try:
        await send_to_telegram(
            final_title_for_telegram,
            parsed.cover_image_url,
            parsed.magnet_link,
            parsed.cleaned_description,
            entry_link,
            video_id_for_thumbnail,
            local_screenshot_paths,
            cycle_log_file=cycle_log_file,
            torrent_size=parsed.torrent_size,
        )
    except TypeError as te:
        logger.error(f"TypeError calling send_to_telegram: {te}. Check function signature.")
        logger.error(traceback.format_exc())
        await send_error_to_telegram(
            f"TypeError calling send_to_telegram for {entry_link}.",
            entry_url=entry_link,
        )
        return False
    except Exception as tg_err:
        logger.error(f"Error sending entry {entry_link} to Telegram: {tg_err}")
        # Don't write last entry link if sending failed
        return False

    # Add to daily digest after successful send
    try:
        update_description = _build_digest_update_description(parsed.raw_update_text, is_updated)
        if not IS_TEST_MODE:
            digest_manager.add_entry(
                title=parsed.page_display_title,
                entry_url=entry_link,
                size=parsed.torrent_size,
                language=parsed.torrent_language,
                is_updated=is_updated,
                update_description=update_description,
                genres=parsed.genres,
                trailer_url=current_trailer_url,
            )
            logger.info(f"Added to daily digest: {parsed.page_display_title}")
        else:
            logger.debug(f"TEST MODE: Skipped adding to digest: {parsed.page_display_title}")
    except Exception as digest_err:
        logger.warning(f"Failed to add entry to digest: {digest_err}")

    if not IS_TEST_MODE:
        await asyncio.to_thread(write_last_entry_link, last_entry_file_path, entry_link)
        save_posted_link(entry_link)

    return True


class _StopProcessing(Exception):
    """Sentinel raised inside :func:`_process_single_entry` to ask the main
    loop to break out of its iteration (used on hard fetch errors)."""

async def main_loop():
    logger.info("-------------------------------------")
    logger.info("Starting RuTracker Feed Checker...")
    logger.info(f"Mode: {'Test' if IS_TEST_MODE else 'Production'}")
    logger.info(f"Log enabled: {LOG}")
    logger.info("-------------------------------------")

    # Process any manual releases before checking the feed
    try:
        manual_count = process_manual_releases()
        if manual_count > 0:
            logger.info(f"Processed {manual_count} manual releases")
            await send_message_to_admin(f"✅ Processed {manual_count} manual releases")
    except Exception as e:
        logger.error(f"Error processing manual releases: {e}")

    entry_link_in_progress = "N/A"; processed_count = 0

    try:
        if IS_TEST_MODE:
            specific_entry_link_for_test = TEST_LAST_ENTRY_LINK
            if not specific_entry_link_for_test or not specific_entry_link_for_test.startswith('http'):
                logger.error("Test mode enabled, but 'test_last_entry_link' is invalid or not set."); return
            # Use the actual title from the feed if available, otherwise a placeholder
            entries_to_process = [{'link': specific_entry_link_for_test, 'title': 'TEST_MODE_FETCH_TITLE'}]
            logger.info(f"TEST MODE: Processing single link: {specific_entry_link_for_test}")
        else:
            last_processed_link = await asyncio.to_thread(read_last_entry_link, last_entry_file_path)
            new_entries = await get_new_feed_entries(FEED_URL, last_processed_link)
            if new_entries is None: await send_error_to_telegram("Failed to fetch or parse feed."); return
            if not new_entries: logger.info("No new feed entries found."); await send_message_to_admin("No new feed entries found."); return
            logger.info(f"Processing {len(new_entries)} new entries...")
            entries_to_process = new_entries

        # Create a single per-cycle log file for all entries
        cycle_log_file = os.path.join("log", "log_tg_send.txt")
        with open(cycle_log_file, "w", encoding="utf-8") as f:
            f.write(f"=== BOT RUN CYCLE {datetime.now().isoformat()} ===\n")
            f.write(f"Entries to process: {len(entries_to_process)}\n\n")

        for entry in entries_to_process:
            entry_link_in_progress = entry.get('link') or entry_link_in_progress
            try:
                success = await _process_single_entry(
                    entry,
                    entries_to_process=entries_to_process,
                    last_entry_file_path=last_entry_file_path,
                    cycle_log_file=cycle_log_file,
                )
            except _StopProcessing:
                break
            if success:
                processed_count += 1
            # Delay between entries (60s preserved intentionally per project owner)
            if (not IS_TEST_MODE
                and len(entries_to_process) > 1
                and entry is not entries_to_process[-1]
                and success):
                logger.info("Waiting 60 seconds before processing next entry...")
                await asyncio.sleep(60)

        # Loop Finished
        if processed_count > 0: logger.info(f"Successfully processed {processed_count} entries.")
        elif IS_TEST_MODE and processed_count == 0: logger.info("Test run finished, but the test entry failed processing.")
        elif not IS_TEST_MODE and 'entries_to_process' in locals() and not entries_to_process: pass # Normal case: no new entries
        elif not IS_TEST_MODE and 'entries_to_process' in locals() and entries_to_process and processed_count == 0:
             logger.info("Finished processing feed, but no entries were successfully parsed and sent.")
             
        # Send log file to admin if any entries were processed to check formatting
        if processed_count > 0 and os.path.exists(cycle_log_file):
             await send_document_to_admin(cycle_log_file, caption=f"Cycle Log: Processed {processed_count} entries")




        entry_link_in_progress = "N/A"

    except Exception as e:
        error_type = type(e).__name__; error_message = str(e); stack_trace = traceback.format_exc()
        error_details = (f"Unhandled error in main loop.\n"
                         f"Last Link Attempted: {entry_link_in_progress}\n\n"
                         f"<b>Error type</b>: {error_type}\n"
                         f"<b>Error message</b>: {html.escape(error_message)}\n\n"
                         f"<b>Stack Trace</b>:\n<pre>{html.escape(stack_trace)}</pre>")
        logger.error(f"FATAL ERROR in main_loop: {stack_trace}")
        await send_error_to_telegram(error_details)
    finally:
        await close_clients()

if __name__ == "__main__":
    asyncio.run(main_loop())
# --- END OF FILE main.py ---
