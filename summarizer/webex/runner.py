"""Webex-specific runner implementation."""

import logging
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path

from webexpythonsdk.exceptions import ApiError

from summarizer.common.console_ui import (
    console,
    display_conversations,
    display_conversations_summary,
    display_meetings,
    display_meetings_summary,
    print_cache_indicator,
)
from summarizer.common.dayzone import detect_system_zone, resolve_day_zone
from summarizer.common.grouping import group_all_conversations
from summarizer.common.models import Conversation, Meeting, Message
from summarizer.common.persistence import ActivityStore, merge_messages
from summarizer.common.runner import BaseRunner
from summarizer.webex.client import WebexClient
from summarizer.webex.config import WebexConfig

logger = logging.getLogger(__name__)


class WebexRunner(BaseRunner):
    """Webex-specific runner implementation."""

    def __init__(self, config: WebexConfig, db_path: Path | None = None) -> None:
        """Initialize with Webex configuration.

        Args:
            config: Webex configuration.
            db_path: Activity database to use instead of the default one.
        """
        super().__init__(config)
        self.db_path = db_path
        self.config: WebexConfig = config  # Type hint for better IDE support
        self.client: WebexClient | None = None

    def connect(self) -> None:
        """Connect to the Webex API and authenticate."""
        self.client = WebexClient(self.config)
        try:
            me = self.client.get_me()
        except ApiError as e:
            if "401" in str(e):
                console.print(
                    "\n[bold red]Error: The provided Webex API token is invalid.[/]"
                )
                console.print(
                    "[yellow]This may be because your token has expired or was copied "
                    "incorrectly from the Webex website.[/]"
                )
                console.print(
                    "[yellow]Please visit "
                    "[link=https://developer.webex.com/docs/getting-started]"
                    "https://developer.webex.com/docs/getting-started[/link] "
                    "to obtain a new token and try again.[/]"
                )
                logger.error("Invalid Webex API token caused API error: %s", e)
                raise
            else:
                logger.error(
                    "Webex API error when getting authenticated user information: %s", e
                )
                raise
        console.log(f"Connected as [bold green]{me.display_name}[/]")
        logger.info("Successfully connected to Webex API as %s", me.display_name)

    def get_activity(
        self, date: datetime, local_tz: tzinfo, all_messages: bool = False
    ) -> list[Message]:
        """Get all activity for the specified date as a list of Message objects."""
        if not self.client:
            raise RuntimeError("Must call connect() before get_activity()")

        return self.client.get_activity(
            date, local_tz, self.config.room_chunk_size, all_messages
        )

    def get_room_messages(
        self,
        room_search_mode: str,
        room_search_value: str,
        local_tz: tzinfo,
        apply_date_filter: bool = True,
    ) -> list[Message] | None:
        """Get messages from a specific room.

        Args:
            room_search_mode: Type of room search (room_id, room_name, person_name)
            room_search_value: Value to search for
            local_tz: Local timezone
            apply_date_filter: Whether to filter messages by target date

        Returns:
            List of messages or None if room not found
        """
        if not self.client:
            raise RuntimeError("Must call connect() before get_room_messages()")

        # Find the room
        room = self._find_room_by_search_mode(room_search_mode, room_search_value)

        if room is None:
            console.print(f"[red]Could not find room/person: {room_search_value}[/]")
            self._display_room_not_found_help(room_search_mode)
            return None

        console.print(f"Found room: [bold green]{room.title}[/] (ID: {room.id})")

        # Get all messages from the room
        message_data = self.client.get_all_messages_from_room(
            room, self.config.max_messages, local_tz
        )

        # Apply date filtering if specified
        if apply_date_filter and self.config.target_date:
            original_count = len(message_data)
            message_data = [
                msg
                for msg in message_data
                if msg.timestamp.date() == self.config.target_date.date()
            ]
            console.print(
                f"Filtered to [bold]{len(message_data)}[/] messages from "
                f"[bold]{self.config.target_date.date()}[/] "
                f"(out of {original_count} total)"
            )
        return message_data

    def _find_room_by_search_mode(
        self, room_search_mode: str, room_search_value: str
    ) -> object | None:
        """Find a room based on search mode and value."""
        if not self.client:
            raise RuntimeError("Must call connect() before _find_room_by_search_mode()")

        if room_search_mode == "room_id":
            console.print(f"Looking for room with ID [bold]{room_search_value}[/]...")
            return self.client.find_room_by_id(room_search_value)
        elif room_search_mode == "room_name":
            console.print(f"Looking for room named [bold]{room_search_value}[/]...")
            return self.client.find_room_by_name(room_search_value)
        elif room_search_mode == "person_name":
            console.print(f"Looking for DM with [bold]{room_search_value}[/]...")
            return self.client.find_dm_room_by_person_name(room_search_value)
        return None

    def _display_room_not_found_help(self, room_search_mode: str) -> None:
        """Display helpful error messages when room is not found."""
        if room_search_mode == "room_id":
            console.print(
                "[yellow]Please verify the room ID is correct and you "
                "have access to it.[/]"
            )
        elif room_search_mode == "room_name":
            console.print(
                "[yellow]Please verify the room name is exactly "
                "correct (case-sensitive).[/]"
            )
        elif room_search_mode == "person_name":
            console.print(
                "[yellow]Please verify the person's name is exactly "
                "correct and you have a DM with them.[/]"
            )

    def get_user_id(self) -> str:
        """Get the authenticated user's ID."""
        if not self.client:
            raise RuntimeError("Must call connect() before get_user_id()")

        return self.client.get_me().id

    def _group_conversations(
        self,
        messages: list[Message],
        context_window: timedelta,
        user_id: str,
    ) -> list[Conversation]:
        """Group messages into conversations using Webex-specific logic."""
        if not self.client:
            raise RuntimeError("Must call connect() before _group_conversations()")

        return group_all_conversations(
            messages,
            context_window,
            user_id,
            include_passive=self.config.passive_participation,
            client=self.client.client,  # Pass the underlying WebexAPI client
            all_messages=self.config.all_messages,
        )

    def run(
        self,
        date_header: bool = False,
        room_search_mode: str | None = None,
        room_search_value: str | None = None,
        apply_date_filter: bool = True,
        include_meetings: bool = True,
        force_refresh: bool = False,
    ) -> None:
        """Run the Webex application with optional room search support."""
        if date_header and self.config.target_date:
            from summarizer.common.console_ui import print_date_header

            print_date_header(self.config.target_date)

        # Room-search mode always bypasses cache (not date-keyed activity)
        if room_search_mode and room_search_value:
            self._run_room_search(
                room_search_mode,
                room_search_value,
                detect_system_zone() or UTC,
                apply_date_filter,
                include_meetings,
            )
            return

        # Date-based workflow — use cache
        if self.config.target_date is None:
            raise ValueError(
                "Target date is required for traditional date-based workflow"
            )

        date_str = self.config.target_date.strftime("%Y-%m-%d")
        store = ActivityStore(db_path=self.db_path) if self.db_path else ActivityStore()
        # Days are cut in one pinned, named zone, never the laptop's current offset.
        local_tz = resolve_day_zone(store)
        logger.info("Day zone is %s", local_tz)
        conversations: list[Conversation]
        meetings: list[Meeting] = []

        # A date is served from the database only once its fetch is final, that is
        # taken after the day ended. A mid-day fetch is otherwise frozen forever.
        if not force_refresh and store.webex_fetch_is_final(date_str, local_tz):
            # CACHE HIT
            print_cache_indicator("Webex", store.get_fetch_timestamp(date_str, "webex"))
            conversations = store.load_webex_conversations(date_str)
            if include_meetings:
                meetings = store.load_webex_meetings(date_str)
        else:
            # CACHE MISS — run the full API flow
            with console.status("[bold green]Connecting to APIs...[/]"):
                self.connect()

            console.print(
                f"Looking for activity on [bold]{self.config.target_date.date()}[/]..."
            )
            message_data = self.get_activity(
                self.config.target_date, local_tz, self.config.all_messages
            )
            # Merge, never replace: messages the API no longer returns (aged out,
            # deleted) stay in the database, and the whole day is grouped again.
            stored_messages = store.load_webex_messages(date_str)
            message_data = merge_messages(stored_messages, message_data)

            context_window = timedelta(minutes=self.config.context_window_minutes)
            user_id = self.get_user_id()
            conversations = self._group_conversations(
                message_data, context_window, user_id
            )

            # Chats first: saving them is what records the date as fetched, so a
            # failure here must not leave a day looking fetched with nothing in it.
            store.store_webex_conversations(date_str, conversations)

            if include_meetings and self.config.target_date:
                # Webex ages meetings and transcripts out of its API, so stored
                # meetings are never replaced; only meetings not stored yet are
                # added (a mid-day fetch misses the later ones).
                fetched_meetings = self._fetch_meetings(local_tz)
                store.add_missing_webex_meetings(date_str, fetched_meetings)
                meetings = store.load_webex_meetings(date_str)

        # Display results (same whether from cache or API)
        display_conversations(
            conversations, time_display_format=self.config.time_display_format
        )
        display_conversations_summary(
            conversations, time_display_format=self.config.time_display_format
        )

        if include_meetings and meetings:
            display_meetings(
                meetings,
                time_display_format=self.config.time_display_format,
            )
            display_meetings_summary(
                meetings,
                time_display_format=self.config.time_display_format,
            )

        # Always export JSON
        store.export_json(
            date_str,
            conversations=conversations,
            meetings=meetings if include_meetings else None,
        )

    def _run_room_search(
        self,
        room_search_mode: str,
        room_search_value: str,
        local_tz: tzinfo,
        apply_date_filter: bool,
        include_meetings: bool,
    ) -> None:
        """Execute the room-search workflow (bypasses cache)."""
        with console.status("[bold green]Connecting to APIs...[/]"):
            self.connect()

        message_data = self.get_room_messages(
            room_search_mode,
            room_search_value,
            local_tz,
            apply_date_filter,
        )
        if message_data is None:
            return

        context_window = timedelta(minutes=self.config.context_window_minutes)
        user_id = self.get_user_id()
        conversations = self._group_conversations(message_data, context_window, user_id)

        display_conversations(
            conversations, time_display_format=self.config.time_display_format
        )
        display_conversations_summary(
            conversations, time_display_format=self.config.time_display_format
        )

        if include_meetings and self.config.target_date:
            meetings = self._fetch_meetings(local_tz)
            if meetings:
                display_meetings(
                    meetings,
                    time_display_format=self.config.time_display_format,
                )
                display_meetings_summary(
                    meetings,
                    time_display_format=self.config.time_display_format,
                )

    def _fetch_meetings(self, local_tz: tzinfo) -> list:
        """Fetch Webex meetings for the target date.

        Isolated in a try/except so meeting API failures never break
        the conversation output. Returns an empty list on failure.

        Args:
            local_tz: User's local timezone

        Returns:
            List of Meeting objects, or empty list on failure.
        """
        if not self.client:
            raise RuntimeError("Must call connect() before _fetch_meetings()")

        try:
            return self.client.get_meetings_with_details(
                self.config.target_date, local_tz
            )
        except Exception as exc:
            logger.warning("Failed to fetch meetings: %s", exc)
            console.print(
                "\n[yellow]Could not fetch meeting data. "
                "This may be due to missing OAuth scopes.[/]"
            )
            console.print(
                "[yellow]Ensure your Webex integration includes: "
                "meeting:schedules_read, meeting:transcripts_read, "
                "meeting:summaries_read[/]"
            )
            console.print(
                "[yellow]Then re-authenticate with: summarizer webex login[/]"
            )
            return []
