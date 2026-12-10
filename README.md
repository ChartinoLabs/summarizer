# Webex Conversation Summarizer

Summarizes the work a person has done within a given day across multiple applications, or retrieves the complete message history from specific Webex rooms/conversations. All activity data is persisted to a local SQLite database (`~/.config/summarizer/activity.db`) for offline access, historical analysis, and RAG knowledge base construction.

This is useful for asynchronous scrum check-ins, work reporting systems, analyzing conversation history, or building a searchable archive of your professional activity.

## TLDR

```bash
# One-time: authenticate with Webex OAuth
uv run summarizer webex login

# Fetch Webex + GitHub activity for a date range (results cached in SQLite)
uv run summarizer --start-date=2026-03-20 --end-date=2026-03-29

# Webex only, no GitHub
uv run summarizer --start-date=2026-03-20 --end-date=2026-03-29 --no-github

# Re-fetch from live APIs (bypass cache)
uv run summarizer --target-date=2026-03-29 --force-refresh

# Retrieve all messages from a specific person's DM
uv run summarizer --person-name="Andrea Testino"
```

**What it does:** Connects to the Webex API, fetches your chat messages, meeting transcripts, and (optionally) GitHub activity for the specified date(s). Everything is stored in a local SQLite database. Re-running for the same date loads from cache instead of hitting the API again.

**Requirements:** Python 3.12+, `uv`, Webex OAuth credentials (or legacy token), optionally a GitHub token.

## Supported Applications

### Webex

Leverages the Webex API to provide three main capabilities:

**Date-Based Activity Summary:**

- Identifies what conversations the authenticated user participated in on specific dates
- Shows who the conversation was with (direct message or group conversation)
- Displays when conversations started and ended, plus duration
- Groups messages into logical conversation windows

**Meeting Transcripts and Summaries:**

- Fetches all Webex meetings for the target date with full participant lists
- Downloads AI-generated meeting summaries (overview, notes, action items)
- Downloads full WebVTT transcripts and speaker-attributed transcript snippets
- Paginates through all transcript snippets (no cap on snippet count)
- Stores complete API response JSON for summaries to preserve all metadata

**Room-Specific Message History:**

- Retrieves complete message history from specific Webex rooms or DMs
- Find rooms by exact Room ID, room name, or person name for DMs
- Optional date filtering to narrow down results
- Configurable message limits (default: 1000 messages)

### GitHub

Tracks GitHub activity including commits, pull requests, issues, reviews, and comments. Supports both GitHub.com and GitHub Enterprise. Information includes:

- Commits pushed to repositories
- Pull requests created and reviewed
- Issues created and commented on
- Code review activity
- Repository and organization filtering

## Installation

This script requires Python 3.10 or later and uses [uv](https://github.com/astral-sh/uv) for dependency management. Once uv is installed correctly, execute the following command:

```bash
uv sync
```

Or, to install in editable mode with development dependencies:

```bash
uv sync --all-extras
```

## Authentication Setup

### Webex OAuth 2.0 (Recommended)

The recommended authentication method uses OAuth 2.0, which provides secure, long-lived tokens that automatically refresh.

#### 1. Create a Webex Integration

1. Visit the [Webex for Developers](https://developer.webex.com/) site
2. Sign in with your Webex account
3. Go to **My Apps** → **Create a New App** → **Create an Integration**
4. Fill in the integration details:
   - **Integration Name**: e.g., "Work Summarizer"
   - **Description**: Brief description of your usage
   - **Redirect URI**: `http://localhost:8080/callback` (the app will use available ports 8080-8089)
   - **Scopes**: Select the following required scopes:
     - `spark:all` - Full access to Webex messaging
     - `meeting:schedules_read` - Read meeting schedules
     - `meeting:participants_read` - Read meeting participant lists
     - `meeting:transcripts_read` - Read and download meeting transcripts
     - `meeting:summaries_read` - Read AI-generated meeting summaries
5. Click **Add Integration**
6. Save your **Client ID** and **Client Secret** (keep these secure!)

#### 2. Configure OAuth Credentials

Set up your OAuth credentials using environment variables:

```bash
export USER_EMAIL=you@example.com
export WEBEX_OAUTH_CLIENT_ID=your_client_id_here
export WEBEX_OAUTH_CLIENT_SECRET=your_client_secret_here
```

#### 3. Authenticate with Webex

Run the OAuth authentication flow (one-time setup):

```bash
uv run summarizer webex login
```

This will:
- Start a temporary local web server to handle the OAuth callback
- Open your browser to Webex's authorization page
- Automatically capture the authorization code after you approve
- Exchange the code for access and refresh tokens
- Save your credentials securely and shut down the temporary server

#### 4. Verify Authentication

Check your authentication status:

```bash
uv run summarizer webex status
```

Your tokens will automatically refresh when needed (access tokens last 14 days, refresh tokens last 90 days).

### Legacy Manual Token (Not Recommended)

You can still use manual tokens, but they expire every 12 hours and require manual renewal:

```bash
export USER_EMAIL=you@example.com
export WEBEX_TOKEN=your_manual_token
```

To get a manual token:
1. Visit https://developer.webex.com/docs/getting-started
2. Sign in and copy your personal access token
3. Note: This method is deprecated and will require frequent re-authentication

## Usage

Run the application through the following command:

```bash
uv run summarizer --help
```

### Basic Usage

Once authenticated, run the summarizer for any date:

```bash
uv run summarizer --target-date=2024-06-01
```

Or specify credentials via CLI options:

```bash
uv run summarizer --user-email=you@example.com --webex-oauth-client-id=CLIENT_ID --webex-oauth-client-secret=CLIENT_SECRET --target-date=2024-06-01
```

### Date Range

You can also specify a date range to summarize activity over multiple days. The `--start-date` and `--end-date` options are mutually exclusive with `--target-date`.

```bash
uv run summarizer --start-date=2024-06-01 --end-date=2024-06-03
```

When processing a date range, the summarizer handles each date independently. If a transient API error occurs (e.g., a 502 from Webex), that date is skipped and processing continues. Failed dates are reported at the end so you can re-run them individually.

### Caching and Force Refresh

All API results are automatically cached in a local SQLite database. Re-running for a date that has already been fetched will load from the cache instead of making live API calls.

A date is served from the cache only once its fetch is **final**: it happened at least 6 hours after the day ended, in the *day zone*. A date fetched earlier (for example mid-afternoon) is fetched again on the next run.

The day zone is one named zone, chosen in this order: `SUMMARIZER_DAY_TIMEZONE`, the zone remembered in the database (`meta.day_timezone`), your system's named zone (remembered on first use), then UTC for that run. Days are cut at local midnight in that zone, so a 23 or 25 hour day around a clock change is cut correctly and travelling does not move your days.

A fetch is **merged** into the stored day, never substituted for it: a message the API no longer returns stays in the database, and the day's conversations are grouped again from everything stored. Stored meetings, transcripts and participants are never replaced; only meetings not stored yet are added.

### Keeping the Database Complete

```bash
# List what would change (re-dated messages, dates to fetch); write nothing
uv run summarizer webex update --dry-run

# Re-date messages cut in another zone, then fetch every gap and unfinished day
uv run summarizer webex update --day-timezone America/New_York

# Compare the API with the database for a window (default: last 14 days)
uv run summarizer webex verify --since 2026-12-01
```

`update` covers every date from the first date with a fetch record or stored messages (or `--since`) to today whose fetch is missing, not final, or flagged after a re-dating. Webex has no call for "all messages on a date", so per-date fetching costs a request per space per date. `update` therefore sweeps windows of days (`--window-days`, default 60, newest first): it lists the spaces once, reads each space once per window, sorts messages into days in the day zone, merges them into each day, and saves the window when it finishes, so an interrupted run resumes. A window in which a space keeps failing leaves its dates unfinished and the command exits with code 1. Transient 5xx errors and dropped connections are retried three times. Re-dating regroups the touched days from the stored messages immediately and flags them `needs_refetch`; a run that finds days holding messages with no conversation regroups them first. `--include-final` also fetches days that are already final (to repair them). If no zone is remembered yet and messages would move, `update` exits with code 2 until you pass `--day-timezone`; `--dry-run` and `verify` never remember a zone.

`verify` writes nothing and exits with code 1 when a day has messages the database lacks (`missing`) or holds under another date (`misdated`).

Webex ages old data out of its API, so a message the API no longer returns and the database never stored cannot be recovered.

To bypass the cache and re-fetch from the live APIs (e.g., after adding full transcript support):

```bash
# Re-fetch a single date
uv run summarizer --target-date=2024-06-01 --force-refresh

# Re-fetch a date range
uv run summarizer --start-date=2024-06-01 --end-date=2024-06-30 --force-refresh
```

### Disabling Meetings

If you only need chat messages and want to skip meeting transcript/summary fetching:

```bash
uv run summarizer --target-date=2024-06-01 --no-meetings
```

### OAuth Management Commands

The following commands help manage your Webex OAuth authentication:

```bash
# Authenticate with Webex (opens browser)
uv run summarizer webex login

# Check authentication status and refresh tokens if needed
uv run summarizer webex status

# Remove stored credentials (logout)
uv run summarizer webex logout
```

### GitHub Authentication

For GitHub integration, set your personal access token:

```bash
export GITHUB_TOKEN=your_github_token
```

You can create a GitHub token at: https://github.com/settings/tokens

### Multi-Platform Usage

You can run with both Webex and GitHub, or disable specific platforms:

```bash
# Both platforms (default)
uv run summarizer --target-date=2024-06-01

# Only Webex
uv run summarizer --no-github --target-date=2024-06-01

# Only GitHub
uv run summarizer --no-webex --target-date=2024-06-01
```

### Room-Specific Message History

Retrieve complete message history from specific Webex rooms or DMs.

#### Find Room by ID

Use exact Webex Room ID (most precise method):

```bash
uv run summarizer --room-id=Y2lzY29zcGFyazovL3VzL1JPT00vYmJjZWEwN2QtOTU4...

# With custom message limit
uv run summarizer --room-id=Y2lzY29zcGFyazovL3VzL1JPT00vYmJjZWEwN2QtOTU4... --max-messages=500
```

#### Find Room by Name

Use exact room name (case-sensitive):

```bash
uv run summarizer --room-name="AskCX Test Automation"

# With environment variables
export USER_EMAIL=you@example.com
uv run summarizer --room-name="Daily Standup"
```

#### Find DM by Person Name

Use exact person display name to find direct message conversation:

```bash
uv run summarizer --person-name="Andrea Testino"

# With environment variables
uv run summarizer --person-name="John Smith"
```

#### Combine Room Search with Date Filtering

Retrieve messages from a specific room, filtered by date:

```bash
# Get messages from Andrea's DM for a specific date
uv run summarizer --person-name="Andrea Testino" --target-date=2024-06-01

# Get messages from team room for date range
uv run summarizer --room-name="Team Meeting" --start-date=2024-06-01 --end-date=2024-06-03

# With environment variables and custom message limit
uv run summarizer --person-name="Andrea Testino" --target-date=2024-06-01 --max-messages=2000
```

### Other Options

Other options (with defaults):

- `--target-date`: The specific date to summarize (e.g., `2024-06-01`).
- `--start-date`: The start date for a range summary.
- `--end-date`: The end date for a range summary.
- `--context-window-minutes`: Context window in minutes (default: 15)
- `--passive-participation`: Include conversations where you only received messages (default: False)
- `--time-display-format`: Time display format ('12h' or '24h', default: '12h')
- `--room-chunk-size`: Room fetch chunk size (default: 50)
- `--max-messages`: Maximum number of messages to retrieve from room (default: 1000)
- `--all-messages`: Retrieve ALL messages from room regardless of user participation (default: False)
- `--force-refresh`: Bypass the local cache and re-fetch all data from live APIs.
- `--no-meetings`: Skip Webex meeting transcript and summary fetching.
- `--no-webex`: Disable Webex processing entirely.
- `--no-github`: Disable GitHub processing entirely.
- `--debug`: Enable debug logging.

## Data Persistence

All fetched activity data is automatically persisted to a local SQLite database at `~/.config/summarizer/activity.db`. This serves as both a cache (avoiding redundant API calls) and a knowledge base for downstream analysis or RAG applications.

### Database Schema

```
┌─────────────────────┐     ┌──────────────────────────┐
│     fetch_log       │     │         users            │
├─────────────────────┤     ├──────────────────────────┤
│ date (PK)           │     │ id (PK)                  │
│ platform (PK)       │     │ display_name             │
│ fetched_at          │     └──────────┬───────────────┘
└─────────────────────┘                │
                                       │ referenced by
        ┌──────────────────────────────┼──────────────────────────┐
        │                              │                          │
        ▼                              ▼                          ▼
┌───────────────────┐   ┌─────────────────────────┐   ┌──────────────────────┐
│   conversations   │   │       messages          │   │      meetings        │
├───────────────────┤   ├─────────────────────────┤   ├──────────────────────┤
│ id (PK)           │   │ id (PK)                 │   │ id (PK)              │
│ date              │   │ date                    │   │ date                 │
│ space_id          │   │ space_id                │   │ title                │
│ space_type        │   │ space_type              │   │ start_time           │
│ start_time        │   │ space_name              │   │ end_time             │
│ end_time          │   │ sender_id → users       │   │ duration_seconds     │
│ duration_seconds  │   │ timestamp               │   │ host_id → users      │
│ is_threaded       │   │ content                 │   │ meeting_series_id    │
└───────┬───────────┘   │ thread_id               │   │ site_url             │
        │               │ conversation_id         │   │ transcript_id        │
        │               └─────────────────────────┘   │ transcript_vtt       │
        │                                             │ summary_overview     │
        ▼                                             │ summary_notes        │
┌────────────────────────────┐                        │ summary_action_items │
│ conversation_participants  │                        │ summary_raw_json     │
├────────────────────────────┤                        └───────┬──────────────┘
│ conversation_id (PK)       │                                │
│ user_id (PK) → users       │                                ▼
└────────────────────────────┘                   ┌──────────────────────────┐
                                                 │  transcript_snippets    │
┌────────────────────────────┐                   ├──────────────────────────┤
│ conversation_messages      │                   │ id (PK, autoincrement)   │
├────────────────────────────┤                   │ meeting_id → meetings    │
│ conversation_id (PK)       │                   │ speaker_id → users       │
│ message_id (PK) → messages │                   │ text                     │
│ position                   │                   │ start_time               │
└────────────────────────────┘                   │ position                 │
                                                 └──────────────────────────┘
┌────────────────────────────┐
│   meeting_participants     │   ┌──────────────────────┐
├────────────────────────────┤   │      changes         │
│ meeting_id (PK) → meetings │   ├──────────────────────┤
│ user_id (PK) → users       │   │ id (PK)              │
└────────────────────────────┘   │ date                 │
                                 │ type                 │
┌────────────────────────────┐   │ timestamp            │
│   message_recipients       │   │ repo_full_name       │
├────────────────────────────┤   │ title                │
│ message_id (PK) → messages │   │ url                  │
│ user_id (PK) → users       │   │ summary              │
└────────────────────────────┘   │ metadata (JSON)      │
                                 └──────────────────────┘
```

### Key Fields

| Table | Field | Description |
|-------|-------|-------------|
| `meetings` | `transcript_vtt` | Full WebVTT transcript text downloaded from the Webex Meetings API |
| `meetings` | `summary_raw_json` | Complete JSON response from the AI summary API, preserving all metadata |
| `meetings` | `summary_overview` | Extracted meeting overview text |
| `meetings` | `summary_notes` | JSON array of meeting notes |
| `meetings` | `summary_action_items` | JSON array of action items |
| `transcript_snippets` | `text` | Speaker-attributed transcript segments with timestamps |
| `changes` | `type` | GitHub change type: `commit`, `issue`, `pull_request`, `comment`, `review` |
| `changes` | `metadata` | JSON blob with platform-specific details (PR state, labels, etc.) |

### JSON Exports

Each run also exports a JSON file to `~/.config/summarizer/exports/` alongside the database. These files contain the same data in a portable format suitable for RAG pipelines or external tools.

### Querying the Database

The database uses SQLite WAL mode for concurrent read access. You can query it directly:

```bash
# Count meetings with full transcripts
sqlite3 ~/.config/summarizer/activity.db \
  "SELECT COUNT(*) FROM meetings WHERE transcript_vtt IS NOT NULL"

# Find meetings with action items
sqlite3 ~/.config/summarizer/activity.db \
  "SELECT date, title, summary_action_items FROM meetings
   WHERE summary_action_items IS NOT NULL AND summary_action_items != '[]'
   ORDER BY date DESC LIMIT 10"

# Search message content
sqlite3 ~/.config/summarizer/activity.db \
  "SELECT m.date, u.display_name, m.content
   FROM messages m JOIN users u ON m.sender_id = u.id
   WHERE m.content LIKE '%kubernetes%'
   ORDER BY m.timestamp DESC LIMIT 20"

# Get all participants for a meeting
sqlite3 ~/.config/summarizer/activity.db \
  "SELECT m.title, m.date, GROUP_CONCAT(u.display_name, ', ') as participants
   FROM meetings m
   JOIN meeting_participants mp ON m.id = mp.meeting_id
   JOIN users u ON mp.user_id = u.id
   GROUP BY m.id
   ORDER BY m.date DESC LIMIT 10"
```

## Python API (Library Usage)

The Summarizer can be imported and called programmatically from other Python projects, without using the CLI:

```python
from datetime import datetime
from summarizer.webex.config import WebexConfig
from summarizer.webex.runner import WebexRunner
from summarizer.common.persistence import ActivityStore

# Fetch and cache Webex data for a date
config = WebexConfig(
    user_email="you@example.com",
    target_date=datetime(2026, 3, 29),
    oauth_client_id="your_client_id",
    oauth_client_secret="your_client_secret",
    include_meetings=True,
)
runner = WebexRunner(config)
runner.run(include_meetings=True, force_refresh=False)  # uses cache if available

# Read from the database directly
store = ActivityStore()  # uses default path ~/.config/summarizer/activity.db
conversations = store.load_webex_conversations("2026-03-29")
meetings = store.load_webex_meetings("2026-03-29")
has_data = store.has_webex_data("2026-03-29")  # check cache
```

To add as a dependency in another project's `pyproject.toml`:

```toml
# From git (specific branch)
dependencies = [
    "summarizer @ git+https://github.com/ChartinoLabs/summarizer.git@main",
]

# From local path (development)
dependencies = [
    "summarizer @ file:///path/to/Webex-Conv-Summarizer",
]
```

## Troubleshooting

### Webex OAuth Issues

**"No platforms are active" error:**
- Ensure you have set `USER_EMAIL` and either `WEBEX_TOKEN` or both `WEBEX_OAUTH_CLIENT_ID` and `WEBEX_OAUTH_CLIENT_SECRET`
- Run `uv run summarizer webex status` to check your authentication status
- If using OAuth, run `uv run summarizer webex login` to re-authenticate

**Browser doesn't open during login:**
- The authorization URL will be displayed in the terminal
- Manually copy and paste the URL into your browser
- Complete the authorization - the callback will be handled automatically
- If you see a "connection refused" error, the callback server may have failed to start

**"Invalid redirect URI" error:**
- Ensure your Webex integration is configured with redirect URI: `http://localhost:8080/callback`
- The redirect URI in your integration settings must match exactly
- The app automatically tries ports 8080-8089 if 8080 is busy

**"Cannot start callback server" error:**
- Ensure ports 8080-8089 are not blocked by firewall
- Check that no other applications are using all these ports
- Try running from a different network location if corporate firewall blocks local servers

**Token refresh failures:**
- If refresh tokens expire (after 90 days), re-authenticate with `uv run summarizer webex login`
- Check network connectivity and firewall settings

### GitHub Issues

**"Unauthorized" error:**
- Verify your `GITHUB_TOKEN` is valid and has the required scopes
- For GitHub Enterprise, set `GITHUB_API_URL` environment variable

### General Issues

**Empty results:**
- Check that the target date has actual activity
- Verify your timezone settings
- Use `--debug` flag for detailed logging
- Ensure you have access to the rooms/repositories in question

### Getting Help

For additional support:
1. Run with `--debug` flag to see detailed logs
2. Check the [Issues](https://github.com/ChartinoLabs/summarizer/issues) page
3. Verify your authentication status with `uv run summarizer webex status`

### Security Notes

- OAuth credentials are stored securely in `~/.config/summarizer/`
- Activity database is stored at `~/.config/summarizer/activity.db`
- JSON exports are written to `~/.config/summarizer/exports/`
- Never share your Client Secret or access tokens
- Use environment variables or secure credential storage
- Regularly review and rotate your API tokens
- The database may contain sensitive meeting transcripts and message content
