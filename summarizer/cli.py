"""CLI definition for the application."""

import logging
import os
from collections.abc import Callable
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

import typer
from dotenv import load_dotenv

from summarizer.common.logging import setup_logging
from summarizer.common.models import ChangeType, Message
from summarizer.common.persistence import DB_PATH, ActivityStore
from summarizer.github.config import GithubConfig
from summarizer.github.runner import GithubRunner
from summarizer.webex.config import WebexConfig
from summarizer.webex.oauth import WebexOAuthApp, WebexOAuthClient
from summarizer.webex.runner import WebexRunner

# Load environment variables from .env before initializing the Typer app
load_dotenv()

# Set up logging
setup_logging()
logger = logging.getLogger(__name__)

app = typer.Typer(pretty_exceptions_enable=False)

# Create subcommand for OAuth management
webex_app = typer.Typer(help="Webex OAuth authentication management")
app.add_typer(webex_app, name="webex")


class TimeDisplayFormat(str, Enum):
    """Time display format."""

    h12 = "12h"
    h24 = "24h"


#
# Date argument parsing and validation helpers
#


def _handle_date_range(start_date: str, end_date: str) -> tuple[datetime, datetime]:
    """Parse and validate the date range."""
    try:
        start_dt = datetime.strptime(start_date, "%Y-%m-%d")
        end_dt = datetime.strptime(end_date, "%Y-%m-%d")
    except ValueError as exc:
        typer.echo("[red]Invalid date format for range. Please use YYYY-MM-DD.[/red]")
        raise typer.Exit(1) from exc
    if end_dt < start_dt:
        typer.echo("[red]End date must not be before start date.[/red]")
        raise typer.Exit(1)
    return start_dt, end_dt


def _handle_single_date(target_date: str | None) -> datetime:
    """Prompt for and parse a single date if needed."""
    if target_date is None:
        current_date = datetime.now().strftime("%Y-%m-%d")
        target_date = typer.prompt(
            "Enter the date to summarize (YYYY-MM-DD)",
            default=current_date,
        )
    # This check is for safety, as prompt should handle it.
    if target_date is None:
        typer.echo("[red]No date provided.[/red]")
        raise typer.Exit(1)
    try:
        return datetime.strptime(target_date, "%Y-%m-%d")
    except ValueError as exc:
        typer.echo("[red]Invalid date format. Please use YYYY-MM-DD.[/red]")
        raise typer.Exit(1) from exc


def _validate_room_parameters(
    room_id: str | None,
    room_name: str | None,
    person_name: str | None,
) -> str | None:
    """Validate room-specific parameters and return the search mode.

    Returns:
        Search mode: 'room_id', 'room_name', 'person_name', or None if no room params.

    Raises:
        typer.Exit on validation error.
    """
    room_params = [room_id, room_name, person_name]
    active_params = [p for p in room_params if p is not None]

    if len(active_params) > 1:
        typer.echo(
            "[red]Cannot use multiple room identification options simultaneously. "
            "Please choose only one of --room-id, --room-name, or --person-name.[/red]"
        )
        raise typer.Exit(1)

    if room_id:
        return "room_id"
    elif room_name:
        return "room_name"
    elif person_name:
        return "person_name"
    else:
        return None


def _validate_and_parse_dates(
    target_date: str | None,
    start_date: str | None,
    end_date: str | None,
) -> tuple[datetime | None, datetime | None, datetime | None, str]:
    """Validate mutually exclusive date/range args and parse to datetime objects.

    Returns:
        (parsed_target_date, parsed_start_date, parsed_end_date, mode)
        mode is 'single' or 'range'.

    Raises:
        typer.Exit on error.
    """
    # Mutually exclusive validation: either a single date OR a date range
    if target_date and (start_date or end_date):
        typer.echo(
            "[red]Cannot use --target-date with --start-date or --end-date. "
            "Please choose one mode.[/red]"
        )
        raise typer.Exit(1)
    if (start_date and not end_date) or (end_date and not start_date):
        typer.echo(
            "[red]Both --start-date and --end-date must be provided for a range.[/red]"
        )
        raise typer.Exit(1)

    # Date range mode
    if start_date and end_date:
        start_dt, end_dt = _handle_date_range(start_date, end_date)
        return None, start_dt, end_dt, "range"

    # Single date mode
    parsed_date = _handle_single_date(target_date)
    return parsed_date, None, None, "single"


def _handle_room_search_dates(
    room_search_mode: str | None,
    target_date: str | None,
    start_date: str | None,
    end_date: str | None,
) -> tuple[datetime | None, datetime | None, datetime | None, str | None]:
    """Handle date parsing for room-based searches.

    Returns:
        (parsed_target_date, parsed_start_date, parsed_end_date, date_mode)
    """
    if room_search_mode:
        # Room-based search - dates are optional for filtering
        if target_date or start_date or end_date:
            return _validate_and_parse_dates(target_date, start_date, end_date)
        else:
            # No date filtering - retrieve all messages from room
            return None, None, None, None
    else:
        # Traditional date-based search - validate dates
        parsed_target_date, parsed_start_date, parsed_end_date, date_mode = (
            _validate_and_parse_dates(target_date, start_date, end_date)
        )

        # If no explicit date provided, prompt for one
        if date_mode == "single" and target_date is None:
            parsed_target_date = _handle_single_date(None)
            date_mode = "single"
        elif parsed_target_date is None and parsed_start_date is None:
            typer.echo(
                "[red]Please specify either date-based options (--target-date, "
                "--start-date/--end-date) or room-based options (--room-id, "
                "--room-name, --person-name).[/red]"
            )
            raise typer.Exit(1)

        return parsed_target_date, parsed_start_date, parsed_end_date, date_mode


def _run_webex_for_date(
    config: WebexConfig,
    date_header: bool,
    room_search_mode: str | None = None,
    room_search_value: str | None = None,
    apply_date_filter: bool = True,
    force_refresh: bool = False,
) -> None:
    """Run Webex summarizer for a specific date or room search."""
    logger.info("Attempting to log into Webex API as user %s", config.user_email)
    if room_search_mode:
        logger.info(
            "Room search mode: %s with value: %s",
            room_search_mode,
            room_search_value,
        )
        logger.info("Max messages to retrieve: %d", config.max_messages)
    else:
        logger.info("Targeted date for summarization: %s", config.target_date)
    logger.info("Context window size: %d minutes", config.context_window_minutes)
    logger.info("Passive participation: %s", config.passive_participation)
    logger.info("Time display format: %s", config.time_display_format)
    logger.info("Room fetch chunk size: %d", config.room_chunk_size)
    logger.info("All messages mode: %s", config.all_messages)
    logger.info("Include meetings: %s", config.include_meetings)

    runner = WebexRunner(config)
    runner.run(
        date_header=date_header,
        room_search_mode=room_search_mode,
        room_search_value=room_search_value,
        apply_date_filter=apply_date_filter,
        include_meetings=config.include_meetings,
        force_refresh=force_refresh,
    )


def _run_github_for_date(
    config: GithubConfig, date_header: bool, force_refresh: bool = False
) -> None:
    """Run GitHub summarizer for a specific date."""
    logger.info("Attempting to access GitHub as user %s", config.user)
    logger.info("Targeted date for summarization: %s", config.target_date)
    runner = GithubRunner(config)
    runner.run(date_header=date_header, force_refresh=force_refresh)


_INCLUDE_SYNONYMS: dict[str, ChangeType] = {
    "commit": ChangeType.COMMIT,
    "commits": ChangeType.COMMIT,
    "issue": ChangeType.ISSUE,
    "issues": ChangeType.ISSUE,
    "pr": ChangeType.PULL_REQUEST,
    "prs": ChangeType.PULL_REQUEST,
    "pull_request": ChangeType.PULL_REQUEST,
    "pull_requests": ChangeType.PULL_REQUEST,
    "issue_comment": ChangeType.ISSUE_COMMENT,
    "issue_comments": ChangeType.ISSUE_COMMENT,
    "pr_comment": ChangeType.PR_COMMENT,
    "pr_comments": ChangeType.PR_COMMENT,
    "pull_request_comment": ChangeType.PR_COMMENT,
    "pull_request_comments": ChangeType.PR_COMMENT,
    "review": ChangeType.REVIEW,
    "reviews": ChangeType.REVIEW,
}


def _parse_change_types(values: list[str] | None) -> set[ChangeType]:
    """Parse change type values from CLI arguments."""
    if not values:
        return set(ChangeType)
    result: set[ChangeType] = set()
    for v in values:
        key = (v or "").strip().lower()
        if not key:
            continue
        ct = _INCLUDE_SYNONYMS.get(key)
        if ct is not None:
            result.add(ct)
            continue
        try:
            result.add(ChangeType[key.upper()])
        except (KeyError, ValueError) as e:
            # Log unknown change type values for debugging
            logging.debug(f"Unknown change type '{key}': {e}")
            continue
    return result or set(ChangeType)


def _split_csv(value: str | None) -> list[str] | None:
    """Split comma-separated values into a list."""
    if value is None:
        return None
    parts = [p.strip() for p in value.replace("\n", ",").split(",")]
    return [p for p in parts if p]


def _build_webex_args(
    *,
    webex_token: str | None,
    user_email: str | None,
    webex_oauth_client_id: str | None,
    webex_oauth_client_secret: str | None,
    context_window_minutes: int,
    passive_participation: bool,
    time_display_format: TimeDisplayFormat,
    room_chunk_size: int,
    max_messages: int,
    all_messages: bool,
    include_meetings: bool,
) -> dict:
    """Build Webex arguments dictionary for _execute_for_date."""
    return dict(
        webex_token=webex_token,
        user_email=user_email,
        oauth_client_id=webex_oauth_client_id,
        oauth_client_secret=webex_oauth_client_secret,
        context_window_minutes=context_window_minutes,
        passive_participation=passive_participation,
        time_display_format=time_display_format,
        room_chunk_size=room_chunk_size,
        max_messages=max_messages,
        all_messages=all_messages,
        include_meetings=include_meetings,
    )


def _build_github_args(
    *,
    github_token: str | None,
    github_api_url: str,
    github_graphql_url: str | None,
    github_user: str | None,
    org: list[str] | None,
    repo: list[str] | None,
    include_types: set[ChangeType],
    safe_rate: bool,
) -> dict:
    """Build GitHub arguments dictionary for _execute_for_date."""
    return dict(
        github_token=github_token,
        github_api_url=github_api_url,
        github_graphql_url=github_graphql_url,
        github_user=github_user,
        org=org,
        repo=repo,
        include_types=include_types,
        safe_rate=safe_rate,
    )


def _process_change_types(include: str | None, exclude: str | None) -> set[ChangeType]:
    """Process include/exclude change type filters."""
    include_types = _parse_change_types(_split_csv(include))
    exclude_types = _parse_change_types(_split_csv(exclude))
    return include_types - exclude_types


def _build_webex_config(
    *,
    date: datetime,
    webex_token: str | None,
    user_email: str | None,
    oauth_client_id: str | None,
    oauth_client_secret: str | None,
    context_window_minutes: int,
    passive_participation: bool,
    time_display_format: TimeDisplayFormat,
    room_chunk_size: int,
    max_messages: int,
    all_messages: bool,
    include_meetings: bool,
) -> WebexConfig:
    """Build WebexConfig for a specific date."""
    return WebexConfig(
        user_email=user_email or "",
        target_date=date,
        webex_token=webex_token,
        oauth_client_id=oauth_client_id,
        oauth_client_secret=oauth_client_secret,
        context_window_minutes=context_window_minutes,
        passive_participation=passive_participation,
        time_display_format=time_display_format.value,
        room_chunk_size=room_chunk_size,
        max_messages=max_messages,
        all_messages=all_messages,
        include_meetings=include_meetings,
    )


def _build_github_config(
    *,
    date: datetime,
    github_token: str | None,
    github_api_url: str,
    github_graphql_url: str | None,
    github_user: str | None,
    org: list[str] | None,
    repo: list[str] | None,
    include_types: set[ChangeType],
    safe_rate: bool,
) -> GithubConfig:
    """Build GithubConfig for a specific date."""
    return GithubConfig(
        github_token=github_token,
        target_date=date,
        api_url=github_api_url,
        graphql_url=github_graphql_url,
        user=github_user,
        org_filters=org or [],
        repo_filters=repo or [],
        include_types=include_types,
        safe_rate=safe_rate,
    )


def _setup_debug_logging(debug: bool) -> None:
    """Configure debug logging when requested."""
    if not debug:
        return

    # Set debug level for all relevant loggers
    logging.getLogger().setLevel(logging.DEBUG)
    logging.getLogger("summarizer.github.client").setLevel(logging.DEBUG)
    logging.getLogger("summarizer.github.runner").setLevel(logging.DEBUG)
    logger.setLevel(logging.DEBUG)

    # Add console handler for debug output
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.DEBUG)
    console_formatter = logging.Formatter("%(name)s: %(levelname)s: %(message)s")
    console_handler.setFormatter(console_formatter)
    logging.getLogger().addHandler(console_handler)

    logger.debug("Debug logging enabled")


def _determine_active_platforms(
    webex_token: str | None,
    user_email: str | None,
    webex_oauth_client_id: str | None,
    webex_oauth_client_secret: str | None,
    github_token: str | None,
    no_webex: bool,
    no_github: bool,
) -> tuple[bool, bool]:
    """Determine which platforms are active based on credentials and flags."""
    # Webex is active if user_email is provided AND either:
    # 1. Manual token is provided, OR
    # 2. OAuth credentials are provided, OR
    # 3. OAuth credentials are stored from previous authentication
    webex_has_auth = False
    if user_email:
        if webex_token:
            webex_has_auth = True
        elif webex_oauth_client_id and webex_oauth_client_secret:
            # Check if we have valid OAuth config or stored credentials
            try:
                app_config = WebexOAuthApp(
                    client_id=webex_oauth_client_id,
                    client_secret=webex_oauth_client_secret,
                )
                oauth_client = WebexOAuthClient(app_config)
                # Check if we can get a valid token (either stored or can be refreshed)
                webex_has_auth = bool(oauth_client.get_valid_access_token())
            except Exception:
                webex_has_auth = False

    webex_active = webex_has_auth and not no_webex
    github_active = bool(github_token) and not no_github

    if not webex_active and not github_active:
        typer.echo(
            "[red]No platforms are active. For Webex, provide either:\\n"
            "  1. --webex-token and --user-email, OR\\n"
            "  2. --webex-oauth-client-id, --webex-oauth-client-secret, --user-email, "
            "and run 'summarizer webex login'\\n"
            "For GitHub, provide --github-token.[/red]"
        )
        raise typer.Exit(1)

    return webex_active, github_active


def _execute_range_mode(
    parsed_start_date: datetime,
    parsed_end_date: datetime,
    webex_active: bool,
    github_active: bool,
    webex_args: dict,
    github_args: dict,
    room_search_mode: str | None = None,
    room_search_value: str | None = None,
    force_refresh: bool = False,
) -> None:
    """Execute processing for a date range."""
    if parsed_start_date is None or parsed_end_date is None:
        raise ValueError("Both start_date and end_date must be provided for range mode")

    current = parsed_start_date
    failed_dates: list[str] = []
    while current <= parsed_end_date:
        try:
            _execute_for_date(
                date=current,
                webex_active=webex_active,
                github_active=github_active,
                webex_args=webex_args,
                github_args=github_args,
                room_search_mode=room_search_mode,
                room_search_value=room_search_value,
                apply_date_filter=True,
                force_refresh=force_refresh,
            )
        except Exception as exc:  # noqa: BLE001
            date_str = current.strftime("%Y-%m-%d")
            failed_dates.append(date_str)
            logger.warning(
                "Failed to process %s, continuing to next date: %s",
                date_str,
                exc,
            )
        current += timedelta(days=1)

    if failed_dates:
        typer.echo(f"\n⚠ {len(failed_dates)} date(s) failed: {', '.join(failed_dates)}")
        typer.echo("Re-run with those dates to retry.")


def _execute_single_date_mode(
    parsed_target_date: datetime,
    webex_active: bool,
    github_active: bool,
    webex_args: dict,
    github_args: dict,
    room_search_mode: str | None = None,
    room_search_value: str | None = None,
    apply_date_filter: bool = True,
    force_refresh: bool = False,
) -> None:
    """Execute processing for a single date."""
    if parsed_target_date is None and not room_search_mode:
        raise ValueError("Target date must be provided for single date mode")

    _execute_for_date(
        date=parsed_target_date,
        webex_active=webex_active,
        github_active=github_active,
        webex_args=webex_args,
        github_args=github_args,
        room_search_mode=room_search_mode,
        room_search_value=room_search_value,
        apply_date_filter=apply_date_filter,
        force_refresh=force_refresh,
    )


def _execute_for_date(
    *,
    date: datetime,
    webex_active: bool,
    github_active: bool,
    webex_args: dict,
    github_args: dict,
    room_search_mode: str | None = None,
    room_search_value: str | None = None,
    apply_date_filter: bool = True,
    force_refresh: bool = False,
) -> None:
    """Execute processing for a specific date with optional room search."""
    from summarizer.common.console_ui import print_date_header

    if date:
        print_date_header(date)

    if webex_active:
        wcfg = _build_webex_config(date=date, **webex_args)
        _run_webex_for_date(
            wcfg,
            date_header=False,
            room_search_mode=room_search_mode,
            room_search_value=room_search_value,
            apply_date_filter=apply_date_filter,
            force_refresh=force_refresh,
        )
    if github_active:
        gcfg = _build_github_config(date=date, **github_args)
        _run_github_for_date(gcfg, date_header=False, force_refresh=force_refresh)


@webex_app.command("login")
def webex_oauth_login(
    client_id: Annotated[
        str | None,
        typer.Option(
            envvar="WEBEX_OAUTH_CLIENT_ID", help="Webex OAuth application client ID"
        ),
    ] = None,
    client_secret: Annotated[
        str | None,
        typer.Option(
            envvar="WEBEX_OAUTH_CLIENT_SECRET",
            help="Webex OAuth application client secret",
            hide_input=True,
        ),
    ] = None,
    redirect_uri: Annotated[
        str, typer.Option(help="OAuth redirect URI")
    ] = "http://localhost:8080/callback",
) -> None:
    """Authenticate with Webex using OAuth 2.0 flow."""
    if not client_id:
        client_id = typer.prompt("Webex OAuth Client ID")
    if not client_secret:
        client_secret = typer.prompt("Webex OAuth Client Secret", hide_input=True)

    try:
        app_config = WebexOAuthApp(
            client_id=client_id, client_secret=client_secret, redirect_uri=redirect_uri
        )
        oauth_client = WebexOAuthClient(app_config)

        # Start interactive authentication
        credentials = oauth_client.start_interactive_auth()

        typer.echo("✅ Successfully authenticated with Webex!")
        typer.echo(f"Access token expires: {credentials.expires_at}")
        typer.echo(f"Credentials saved to: {oauth_client.credentials_file}")

    except Exception as e:
        typer.echo(f"❌ Authentication failed: {e}", err=True)
        raise typer.Exit(1) from e


@webex_app.command("logout")
def webex_oauth_logout(
    client_id: Annotated[
        str | None,
        typer.Option(
            envvar="WEBEX_OAUTH_CLIENT_ID", help="Webex OAuth application client ID"
        ),
    ] = None,
    client_secret: Annotated[
        str | None,
        typer.Option(
            envvar="WEBEX_OAUTH_CLIENT_SECRET",
            help="Webex OAuth application client secret",
            hide_input=True,
        ),
    ] = None,
) -> None:
    """Remove stored Webex OAuth credentials."""
    if not client_id:
        client_id = typer.prompt("Webex OAuth Client ID")
    if not client_secret:
        client_secret = typer.prompt("Webex OAuth Client Secret", hide_input=True)

    try:
        app_config = WebexOAuthApp(client_id=client_id, client_secret=client_secret)
        oauth_client = WebexOAuthClient(app_config)

        if oauth_client.credentials_file.exists():
            oauth_client.revoke_credentials()
            typer.echo("✅ Successfully logged out of Webex")
        else:
            typer.echo("ℹ️  No stored credentials found")

    except Exception as e:
        typer.echo(f"❌ Logout failed: {e}", err=True)
        raise typer.Exit(1) from e


@webex_app.command("status")
def webex_oauth_status(
    client_id: Annotated[
        str | None,
        typer.Option(
            envvar="WEBEX_OAUTH_CLIENT_ID", help="Webex OAuth application client ID"
        ),
    ] = None,
    client_secret: Annotated[
        str | None,
        typer.Option(
            envvar="WEBEX_OAUTH_CLIENT_SECRET",
            help="Webex OAuth application client secret",
            hide_input=True,
        ),
    ] = None,
) -> None:
    """Check Webex OAuth authentication status."""
    if not client_id:
        client_id = typer.prompt("Webex OAuth Client ID")
    if not client_secret:
        client_secret = typer.prompt("Webex OAuth Client Secret", hide_input=True)

    try:
        app_config = WebexOAuthApp(client_id=client_id, client_secret=client_secret)
        oauth_client = WebexOAuthClient(app_config)

        credentials = oauth_client.load_credentials()
        if not credentials:
            typer.echo("❌ Not authenticated with Webex OAuth")
            typer.echo("Run 'summarizer webex login' to authenticate")
            return

        if credentials.is_expired():
            typer.echo("⚠️  Access token is expired")
            try:
                oauth_client.refresh_access_token(credentials)
                typer.echo("✅ Token refreshed successfully")
                credentials = oauth_client.load_credentials()
            except Exception as e:
                typer.echo(f"❌ Token refresh failed: {e}")
                typer.echo("Run 'summarizer webex login' to re-authenticate")
                return

        typer.echo("✅ Authenticated with Webex OAuth")
        typer.echo(f"Access token expires: {credentials.expires_at}")
        typer.echo(f"Scopes: {credentials.scope}")

    except Exception as e:
        typer.echo(f"❌ Status check failed: {e}", err=True)
        raise typer.Exit(1) from e


def _day_runner(
    date: str,
    user_email: str,
    webex_token: str | None,
    client_id: str | None,
    client_secret: str | None,
    include_meetings: bool,
    db_path: Path | None = None,
) -> WebexRunner:
    """Build a runner for one date, with the same settings the other commands use."""
    config = WebexConfig(
        user_email=user_email,
        target_date=datetime.strptime(date, "%Y-%m-%d"),
        webex_token=webex_token,
        oauth_client_id=client_id,
        oauth_client_secret=client_secret,
        all_messages=True,
        include_meetings=include_meetings,
    )
    return WebexRunner(config, db_path=db_path)


def _api_messages(
    date: str,
    zone: ZoneInfo,
    user_email: str | None,
    webex_token: str | None,
    client_id: str | None,
    client_secret: str | None,
) -> list[Message]:
    """Fetch every message the API returns for one day, writing nothing."""
    runner = _day_runner(
        date, user_email or "", webex_token, client_id, client_secret, False
    )
    runner.connect()
    return runner.get_activity(runner.config.target_date, zone, True)


@webex_app.command("update")
def webex_update(
    since: Annotated[
        str | None,
        typer.Option(help="First date, YYYY-MM-DD (default: first synced date)"),
    ] = None,
    until: Annotated[
        str | None, typer.Option(help="Last date, YYYY-MM-DD (default: today)")
    ] = None,
    day_timezone: Annotated[
        str | None,
        typer.Option(
            help="IANA zone days are cut in, e.g. America/New_York. Pinned in the "
            "database; later runs use it."
        ),
    ] = None,
    dry_run: Annotated[
        bool, typer.Option(help="Show what would change; write nothing")
    ] = False,
    rebucket: Annotated[
        bool,
        typer.Option(help="Re-date stored messages that were cut in another zone"),
    ] = True,
    include_final: Annotated[
        bool,
        typer.Option(
            help="Also fetch days that are already final, to repair them. Safe: "
            "fetches are merged."
        ),
    ] = False,
    window_days: Annotated[
        int,
        typer.Option(
            min=1,
            help="Days swept together; each window reads every space once. "
            "Smaller windows save progress more often.",
        ),
    ] = 60,
    meetings: Annotated[
        bool, typer.Option(help="Also add meetings not stored yet")
    ] = True,
    stop_on_error: Annotated[
        bool, typer.Option(help="Stop at the first failed date")
    ] = False,
    user_email: Annotated[
        str | None, typer.Option(envvar="USER_EMAIL", help="Webex user email")
    ] = None,
    webex_token: Annotated[
        str | None, typer.Option(envvar="WEBEX_TOKEN", help="Webex token")
    ] = None,
    client_id: Annotated[
        str | None, typer.Option(envvar="WEBEX_OAUTH_CLIENT_ID", help="OAuth client ID")
    ] = None,
    client_secret: Annotated[
        str | None,
        typer.Option(
            envvar="WEBEX_OAUTH_CLIENT_SECRET",
            help="OAuth client secret",
            hide_input=True,
        ),
    ] = None,
    db_path: Annotated[Path, typer.Option(help="Activity database")] = DB_PATH,
) -> None:
    """Bring the database up to date: fill gaps and re-fetch unfinished days.

    Covers every date from the first synced one (or --since) to today whose
    fetch is missing or happened before the day was over. Chats are merged, so
    nothing already stored is lost; stored meetings are never replaced.
    """
    from summarizer.common.dayzone import (
        DAY_ZONE_ENV,
        DAY_ZONE_META_KEY,
        detect_system_zone,
        resolve_day_zone,
    )
    from summarizer.webex.sweep import split_windows
    from summarizer.webex.updater import dates_to_update

    store = ActivityStore(db_path=db_path)
    try:
        explicit = bool(day_timezone or os.environ.get(DAY_ZONE_ENV))
        had_pin = store.get_meta(DAY_ZONE_META_KEY) is not None
        zone = resolve_day_zone(
            store,
            override=day_timezone,
            pin_override=bool(day_timezone) and not dry_run,
            pin_detected=False,
        )
        typer.echo(f"Day zone: {zone.key}")
        moves = store.plan_rebucket(zone, since, until) if rebucket else []
        touched = {d for _, old, new in moves for d in (old, new)}
        if moves and not (explicit or had_pin):
            typer.echo(
                f"{len(moves)} messages would move to another date in {zone.key}, "
                "a zone guessed from this computer. Pass --day-timezone Region/City "
                "to say which zone your days are cut in.",
                err=True,
            )
            raise typer.Exit(2)
        if not (dry_run or had_pin or explicit) and detect_system_zone() is not None:
            store.set_meta(DAY_ZONE_META_KEY, zone.key)
        if rebucket:
            verb = "would move" if dry_run else "moving"
            typer.echo(
                f"Re-dating: {verb} {len(moves)} messages "
                f"({len(touched)} dates touched)"
            )
        today = datetime.now(zone).date().isoformat()
        dates = dates_to_update(
            store,
            zone,
            since,
            until,
            today,
            refetch=touched,
            include_final=include_final,
        )
        typer.echo(f"{len(dates)} dates to fetch")
        windows = split_windows(dates, window_days)
        if dry_run:
            unlinked = store.dates_with_unlinked_messages()
            if unlinked:
                typer.echo(
                    f"{len(unlinked)} dates hold messages with no conversation; "
                    "they would be regrouped from the stored messages"
                )
            for window in windows:
                typer.echo(
                    f"  window {window.start} .. {window.end}: "
                    f"{len(window.planned)} dates"
                )
            return
        if not (dates or moves or store.dates_with_unlinked_messages()):
            typer.echo("Nothing to do")
            return
        _run_update(
            store=store,
            zone=zone,
            windows=windows,
            moves=bool(moves),
            since=since,
            until=until,
            meetings=meetings,
            stop_on_error=stop_on_error,
            runner=_day_runner(
                dates[0] if dates else today,
                user_email or "",
                webex_token,
                client_id,
                client_secret,
                meetings,
                db_path,
            ),
        )
    finally:
        store.close()


def _run_update(
    *,
    store: ActivityStore,
    zone: ZoneInfo,
    windows: list,
    moves: bool,
    since: str | None,
    until: str | None,
    meetings: bool,
    stop_on_error: bool,
    runner: WebexRunner,
) -> None:
    """Connect, repair and re-date offline, then sweep each window and add meetings."""
    from summarizer.webex.retry import with_retries
    from summarizer.webex.updater import quiet_console

    runner.connect()
    user_id = runner.get_user_id()
    window = timedelta(minutes=runner.config.context_window_minutes)

    def group_fn(messages: list[Message]) -> list:
        return runner._group_conversations(messages, window, user_id)

    typer.echo(
        "Checking stored days for unlinked messages (minutes on a big database)..."
    )
    repaired = store.regroup_unlinked(group_fn)
    if repaired:
        typer.echo(f"Regrouped {len(repaired)} dates that held unlinked messages")
    if moves:
        result = store.rebucket_messages(
            zone, since=since, until=until, group_fn=group_fn
        )
        typer.echo(
            f"Moved {result['moved']} messages ({result['dates_touched']} dates)"
        )

    failed_meetings = 0
    try:
        with quiet_console():
            marked, failed_windows = _sweep_all(
                store, zone, windows, runner, group_fn, stop_on_error
            )
            if meetings and marked:
                failed_meetings = _add_meetings(
                    store, runner, zone, marked, with_retries
                )
    except KeyboardInterrupt:
        typer.echo("\nInterrupted. Finished windows are saved; run update again.")
        raise typer.Exit(130) from None
    if failed_windows:
        typer.echo(f"{failed_windows} windows had failed rooms", err=True)
    if failed_windows or failed_meetings:
        raise typer.Exit(1)


def _sweep_all(
    store: ActivityStore,
    zone: ZoneInfo,
    windows: list,
    runner: WebexRunner,
    group_fn: Callable[[list[Message]], list],
    stop_on_error: bool,
) -> tuple[list[str], int]:
    """Sweep each window; return the dates marked fetched and the failed windows."""
    from summarizer.webex.sweep import sweep_window

    marked: list[str] = []
    failed_windows = 0
    for number, win in enumerate(windows, 1):
        typer.echo(
            f"[{number}/{len(windows)}] {win.start} .. {win.end} "
            f"({len(win.planned)} dates)...",
            nl=False,
        )
        try:
            report = sweep_window(store, runner.client, zone, win, group_fn)
        except Exception as exc:
            failed_windows += 1
            typer.echo(f" FAILED: {exc}; dates left unfinished", err=True)
            if stop_on_error:
                break
            continue
        marked.extend(report.marked)
        if not report.failed_rooms:
            typer.echo(f" {report.messages} messages in {report.rooms_read} rooms")
            continue
        failed_windows += 1
        typer.echo(
            f" {report.messages} messages, {len(report.failed_rooms)} rooms FAILED; "
            "dates left unfinished"
        )
        for room_id, error in list(report.failed_rooms.items())[:3]:
            typer.echo(f"    {room_id}: {error}", err=True)
        if stop_on_error:
            break
    return marked, failed_windows


def _add_meetings(
    store: ActivityStore,
    runner: WebexRunner,
    zone: ZoneInfo,
    dates: list[str],
    with_retries: object,
) -> int:
    """Add meetings not stored yet for each fetched date.

    A failure is reported and counted, and the chats already saved stay saved.
    """
    failed: list[str] = []
    for date in sorted(dates):
        try:
            found = with_retries(  # type: ignore[operator]
                lambda d=date: runner.client.get_meetings_with_details(
                    datetime.strptime(d, "%Y-%m-%d"), zone
                )
            )
            store.add_missing_webex_meetings(date, found)
        except Exception as exc:
            failed.append(f"{date}: {exc}")
    if failed:
        typer.echo(f"Meetings could not be fetched for {len(failed)} dates", err=True)
        for line in failed[:3]:
            typer.echo(f"    {line}", err=True)
    return len(failed)


@webex_app.command("verify")
def webex_verify(
    since: Annotated[
        str | None, typer.Option(help="First date, YYYY-MM-DD (default: 14 days ago)")
    ] = None,
    until: Annotated[
        str | None, typer.Option(help="Last date, YYYY-MM-DD (default: today)")
    ] = None,
    user_email: Annotated[
        str | None, typer.Option(envvar="USER_EMAIL", help="Webex user email")
    ] = None,
    webex_token: Annotated[
        str | None, typer.Option(envvar="WEBEX_TOKEN", help="Webex token")
    ] = None,
    client_id: Annotated[
        str | None, typer.Option(envvar="WEBEX_OAUTH_CLIENT_ID", help="OAuth client ID")
    ] = None,
    client_secret: Annotated[
        str | None,
        typer.Option(
            envvar="WEBEX_OAUTH_CLIENT_SECRET",
            help="OAuth client secret",
            hide_input=True,
        ),
    ] = None,
    db_path: Annotated[Path, typer.Option(help="Activity database")] = DB_PATH,
) -> None:
    """Compare what the Webex API returns with the database; write nothing.

    Exits with code 1 when any day has a message the database lacks or holds
    under another date.
    """
    from datetime import date as date_cls

    from summarizer.common.dayzone import resolve_day_zone
    from summarizer.webex.updater import quiet_console, verify_day, with_retries

    store = ActivityStore(db_path=db_path)
    try:
        zone = resolve_day_zone(store, pin_detected=False)
        today = datetime.now(zone).date()
        first = date_cls.fromisoformat(since) if since else today - timedelta(days=14)
        last = date_cls.fromisoformat(until) if until else today
        differing = 0
        day = first
        with quiet_console():
            while day <= last:
                iso = day.isoformat()
                try:
                    api_messages = with_retries(
                        lambda d=iso: _api_messages(
                            d, zone, user_email, webex_token, client_id, client_secret
                        )
                    )
                    diff = verify_day(store, zone, iso, api_messages)
                except Exception as exc:
                    typer.echo(f"{iso}  ERROR: {exc}")
                    differing += 1
                    day += timedelta(days=1)
                    continue
                status = "ok" if diff.clean else "DIFFERS"
                typer.echo(
                    f"{iso}  api={diff.api_count} db={diff.db_count} "
                    f"missing={len(diff.missing_ids)} "
                    f"misdated={len(diff.misdated_ids)} "
                    f"unlinked={len(diff.unlinked_ids)}  {status}"
                )
                differing += 0 if diff.clean else 1
                day += timedelta(days=1)
        if differing:
            typer.echo(f"{differing} days differ or failed", err=True)
            raise typer.Exit(1)
    finally:
        store.close()


@app.command()
def add_users(
    webex_token: Annotated[
        str | None,
        typer.Option(
            envvar="WEBEX_TOKEN",
            help="Webex access token (legacy - prefer OAuth)",
            hide_input=True,
        ),
    ] = None,
    webex_oauth_client_id: Annotated[
        str | None,
        typer.Option(
            envvar="WEBEX_OAUTH_CLIENT_ID", help="Webex OAuth application client ID"
        ),
    ] = None,
    webex_oauth_client_secret: Annotated[
        str | None,
        typer.Option(
            envvar="WEBEX_OAUTH_CLIENT_SECRET",
            help="Webex OAuth application client secret",
            hide_input=True,
        ),
    ] = None,
    room_id: Annotated[
        str,
        typer.Option(..., help="Room ID to add users to"),
    ] = "",
    users_file: Annotated[
        Path,
        typer.Option(..., help="Path to YAML file containing user list"),
    ] = Path(""),
    debug: Annotated[bool, typer.Option(help="Enable debug logging")] = False,
) -> None:
    """Add users from a YAML file to a Webex room.

    This command reads a YAML file containing team member information (with cec_id
    fields) and adds each user to the specified Webex room. Users are added with
    email addresses in the format {cec_id}@cisco.com.

    The YAML file should follow the team structure with a 'members' list where each
    member has a 'cec_id' field.

    Example YAML structure:
        name: team-name
        members:
          - username: jsmith
            cec_id: jsmith
            full_name: John Smith

    Users who are already members of the room are counted as successful additions.
    A report of failed additions (if any) will be written to failed_additions.yaml.
    """
    from summarizer.common.console_ui import console
    from summarizer.webex.client import WebexClient
    from summarizer.yaml_utils import load_users_from_yaml

    if debug is True:
        logger.setLevel(logging.DEBUG)
        logger.debug("Debug logging enabled")

    # Determine authentication method
    if not webex_token and not (webex_oauth_client_id and webex_oauth_client_secret):
        typer.echo(
            "[red]Authentication required. Provide either:\\n"
            "  1. --webex-token, OR\\n"
            "  2. --webex-oauth-client-id and --webex-oauth-client-secret[/red]"
        )
        raise typer.Exit(1)

    # Load user emails from YAML file
    try:
        user_emails = load_users_from_yaml(users_file)
    except (FileNotFoundError, ValueError, Exception) as e:
        console.print(f"[red]Error loading users from YAML file: {e}[/red]")
        raise typer.Exit(1) from e

    if not user_emails:
        console.print("[yellow]No users found in YAML file. Exiting.[/yellow]")
        raise typer.Exit(0)

    console.print(f"[blue]Loaded {len(user_emails)} users from {users_file}[/blue]")

    # Initialize Webex client with dummy config for add_users
    from datetime import datetime

    config = WebexConfig(
        webex_token=webex_token,
        oauth_client_id=webex_oauth_client_id,
        oauth_client_secret=webex_oauth_client_secret,
        user_email="",  # Not needed for this operation
        target_date=datetime.now(),
        context_window_minutes=0,
        passive_participation=False,
        time_display_format="12h",
        room_chunk_size=50,
        max_messages=1000,
        all_messages=False,
    )
    client = WebexClient(config)

    # Add users to room
    try:
        successful, failed = client.add_users_to_room(room_id, user_emails)
    except Exception as e:
        console.print(f"[red]Error adding users to room: {e}[/red]")
        raise typer.Exit(1) from e

    # Display results
    console.print(
        f"\n[bold green]Successfully added {len(successful)} users "
        f"to the room[/bold green]"
    )

    if failed:
        console.print(f"[bold yellow]Failed to add {len(failed)} users[/bold yellow]")

        # Write failed additions to a report file
        failed_report_path = Path("failed_additions.yaml")
        try:
            import yaml

            failed_data = {
                "room_id": room_id,
                "timestamp": datetime.now().isoformat(),
                "failed_users": [
                    {"email": email, "error": error} for email, error in failed
                ],
            }

            with failed_report_path.open("w") as f:
                yaml.dump(failed_data, f, default_flow_style=False)

            console.print(
                f"[yellow]Failed additions written to {failed_report_path}[/yellow]"
            )
        except Exception as e:
            logger.error("Failed to write error report: %s", e)
            console.print(
                f"[red]Warning: Could not write failed additions report: {e}[/red]"
            )

        # Also print failed users to console for immediate visibility
        console.print("\n[yellow]Failed additions:[/yellow]")
        for email, error in failed:
            console.print(f"  - {email}: {error}")
    else:
        console.print("[bold green]All users added successfully![/bold green]")


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    # Webex (optional)
    user_email: Annotated[
        str | None,
        typer.Option(envvar="USER_EMAIL", help="Webex user email"),
    ] = None,
    webex_token: Annotated[
        str | None,
        typer.Option(
            envvar="WEBEX_TOKEN",
            help="Webex access token (legacy - prefer OAuth)",
            hide_input=True,
        ),
    ] = None,
    webex_oauth_client_id: Annotated[
        str | None,
        typer.Option(
            envvar="WEBEX_OAUTH_CLIENT_ID", help="Webex OAuth application client ID"
        ),
    ] = None,
    webex_oauth_client_secret: Annotated[
        str | None,
        typer.Option(
            envvar="WEBEX_OAUTH_CLIENT_SECRET",
            help="Webex OAuth application client secret",
            hide_input=True,
        ),
    ] = None,
    debug: Annotated[bool, typer.Option(help="Enable debug logging")] = False,
    target_date: Annotated[
        str | None,
        typer.Option(
            help=(
                "Date in YYYY-MM-DD format "
                "(mutually exclusive with --start-date/--end-date)"
            ),
            metavar="YYYY-MM-DD",
        ),
    ] = None,
    start_date: Annotated[
        str | None,
        typer.Option(
            help=(
                "Start date for range in YYYY-MM-DD format "
                "(mutually exclusive with --target-date)"
            ),
            metavar="YYYY-MM-DD",
        ),
    ] = None,
    end_date: Annotated[
        str | None,
        typer.Option(
            help=(
                "End date for range in YYYY-MM-DD format "
                "(mutually exclusive with --target-date)"
            ),
            metavar="YYYY-MM-DD",
        ),
    ] = None,
    context_window_minutes: Annotated[
        int, typer.Option(help="Context window in minutes")
    ] = 15,
    passive_participation: Annotated[
        bool,
        typer.Option(help="Include conversations where you only received messages?"),
    ] = False,
    time_display_format: Annotated[
        TimeDisplayFormat, typer.Option(help="Time display format ('12h' or '24h')")
    ] = TimeDisplayFormat.h12,
    room_chunk_size: Annotated[int, typer.Option(help="Room fetch chunk size")] = 50,
    room_id: Annotated[
        str | None,
        typer.Option(
            help="Specific room ID to retrieve all messages from (exact match)"
        ),
    ] = None,
    room_name: Annotated[
        str | None,
        typer.Option(
            help="Specific room name to retrieve all messages from (exact match)"
        ),
    ] = None,
    person_name: Annotated[
        str | None,
        typer.Option(help="Person name to find DM room with (exact match)"),
    ] = None,
    max_messages: Annotated[
        int, typer.Option(help="Maximum number of messages to retrieve from room")
    ] = 1000,
    all_messages: Annotated[
        bool,
        typer.Option(
            help="Retrieve ALL messages in active rooms (default). Use --no-all-messages to restore legacy behavior (room's messages kept only on dates you personally posted)."
        ),
    ] = True,
    # GitHub (all optional; presence of token activates)
    github_token: Annotated[
        str | None,
        typer.Option(envvar="GITHUB_TOKEN", help="GitHub token"),
    ] = None,
    github_api_url: Annotated[
        str,
        typer.Option(
            envvar="GITHUB_API_URL",
            help="GitHub REST API base URL",
        ),
    ] = "https://api.github.com",
    github_graphql_url: Annotated[
        str | None,
        typer.Option(
            envvar="GITHUB_GRAPHQL_URL",
            help="GitHub GraphQL URL",
        ),
    ] = None,
    github_user: Annotated[
        str | None,
        typer.Option(
            envvar="GITHUB_USER",
            help="GitHub login (optional)",
        ),
    ] = None,
    org: Annotated[
        str | None,
        typer.Option(
            "--org",
            help="Restrict GitHub to these orgs (comma-separated)",
        ),
    ] = None,
    repo: Annotated[
        str | None,
        typer.Option(
            "--repo",
            help="Restrict GitHub to these repos (owner/name, comma-separated)",
        ),
    ] = None,
    include: Annotated[
        str | None,
        typer.Option(
            "--include",
            help="Which change types to include (csv)",
        ),
    ] = None,
    exclude: Annotated[
        str | None,
        typer.Option(
            "--exclude",
            help="Which change types to exclude (csv)",
        ),
    ] = None,
    safe_rate: Annotated[
        bool, typer.Option(help="Back off when GitHub rate is low")
    ] = False,
    # Platform control flags
    no_webex: Annotated[
        bool, typer.Option("--no-webex", help="Disable Webex processing")
    ] = False,
    no_github: Annotated[
        bool, typer.Option("--no-github", help="Disable GitHub processing")
    ] = False,
    no_meetings: Annotated[
        bool,
        typer.Option(
            "--no-meetings", help="Disable Webex meeting transcripts and summaries"
        ),
    ] = False,
    force_refresh: Annotated[
        bool,
        typer.Option(
            "--force-refresh",
            help="Bypass cache and re-fetch from APIs",
        ),
    ] = False,
) -> None:
    """Summarizer CLI (unified Webex + GitHub)."""
    # If a subcommand was invoked, don't run the main logic
    if ctx.invoked_subcommand is not None:
        return

    # Setup debug logging if requested
    _setup_debug_logging(debug)

    # Validate room parameters and get search mode
    room_search_mode = _validate_room_parameters(room_id, room_name, person_name)
    room_search_value = room_id or room_name or person_name

    # Handle date parameters based on whether room search is specified
    parsed_target_date, parsed_start_date, parsed_end_date, date_mode = (
        _handle_room_search_dates(room_search_mode, target_date, start_date, end_date)
    )

    # Determine which platforms are active
    webex_active, github_active = _determine_active_platforms(
        webex_token,
        user_email,
        webex_oauth_client_id,
        webex_oauth_client_secret,
        github_token,
        no_webex,
        no_github,
    )

    # Build platform arguments
    active_types = _process_change_types(include, exclude)
    webex_args = _build_webex_args(
        webex_token=webex_token,
        user_email=user_email,
        webex_oauth_client_id=webex_oauth_client_id,
        webex_oauth_client_secret=webex_oauth_client_secret,
        context_window_minutes=context_window_minutes,
        passive_participation=passive_participation,
        time_display_format=time_display_format,
        room_chunk_size=room_chunk_size,
        max_messages=max_messages,
        all_messages=all_messages,
        include_meetings=not no_meetings,
    )
    github_args = _build_github_args(
        github_token=github_token,
        github_api_url=github_api_url,
        github_graphql_url=github_graphql_url,
        github_user=github_user,
        org=_split_csv(org),
        repo=_split_csv(repo),
        include_types=active_types,
        safe_rate=safe_rate,
    )

    # Determine if we should apply date filtering
    should_apply_date_filter = not (room_search_mode and parsed_target_date is None)

    # Execute based on mode
    if date_mode == "range":
        _execute_range_mode(
            parsed_start_date,
            parsed_end_date,
            webex_active,
            github_active,
            webex_args,
            github_args,
            room_search_mode=room_search_mode,
            room_search_value=room_search_value,
            force_refresh=force_refresh,
        )
    else:
        _execute_single_date_mode(
            parsed_target_date,
            webex_active,
            github_active,
            webex_args,
            github_args,
            room_search_mode=room_search_mode,
            room_search_value=room_search_value,
            apply_date_filter=should_apply_date_filter,
            force_refresh=force_refresh,
        )


if __name__ == "__main__":
    setup_logging()
    app()
