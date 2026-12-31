import asyncio
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord import app_commands
from dotenv import load_dotenv


load_dotenv()

DISCORD_TOKEN = os.environ["DISCORD_TOKEN"]
DISCORD_CHANNEL_ID = int(os.environ["DISCORD_CHANNEL_ID"])

SCOREBOARD_URL = os.getenv(
    "SCOREBOARD_URL",
    "http://discordbotpi.local:3000/scoreboard/icehockey-men/d1",
)
GAME_URL_BASE = os.getenv("GAME_URL_BASE", "http://discordbotpi.local:3000")
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "45"))
LOCAL_TIMEZONE = ZoneInfo("America/New_York")

# Comma-separated values can be overridden in .env.
# These defaults match the current behavior.
TRACKED_TEAMS = tuple(
    team.strip().lower()
    for team in os.getenv(
        "TRACKED_TEAMS",
        "bu,boston u,boston-u,boston university,"
        "umassl,umass lowell,umass-lowell",
    ).split(",")
    if team.strip()
)

MORNING_CONFERENCES = tuple(
    conference.strip().lower()
    for conference in os.getenv(
        "MORNING_CONFERENCES",
        "hockey-east,hockey east",
    ).split(",")
    if conference.strip()
)

intents = discord.Intents.default()
client = discord.Client(intents=intents)
command_tree = app_commands.CommandTree(client)
commands_synced = False

# The bot remembers the last state while it is running. If you want these
# values to survive a reboot, they can later be stored in SQLite or JSON.
previous_games = {}
announced_starts = set()


async def get_games(scoreboard_url=None):
    """Retrieve and normalize games from the local scoreboard API."""
    timeout = aiohttp.ClientTimeout(total=15)
    if scoreboard_url is None:
        today = datetime.now(LOCAL_TIMEZONE).date()
        scoreboard_url = dated_scoreboard_url(today)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(scoreboard_url) as response:
            response.raise_for_status()
            data = await response.json()

    games = []

    for item in data.get("games", []):
        raw = item.get("game", item)
        away = raw.get("away", {})
        home = raw.get("home", {})

        games.append(
            {
                "id": str(raw.get("gameID")),
                "title": raw.get("title", "Unknown game"),
                "url": raw.get("url", ""),
                "state": raw.get("gameState", ""),
                "period": raw.get("currentPeriod", ""),
                "final_message": raw.get("finalMessage", ""),
                "clock": raw.get("contestClock", ""),
                "start_epoch": int(raw.get("startTimeEpoch", 0) or 0),
                "start_time": raw.get("startTime", ""),
                "start_date": raw.get("startDate", ""),
                "location": get_location(raw),
                "away": {
                    "name": away.get("names", {}).get("short", "Away"),
                    "char6": away.get("names", {}).get("char6", ""),
                    "seo": away.get("names", {}).get("seo", ""),
                    "conferences": away.get("conferences", []),
                    "score": parse_score(away.get("score")),
                },
                "home": {
                    "name": home.get("names", {}).get("short", "Home"),
                    "char6": home.get("names", {}).get("char6", ""),
                    "seo": home.get("names", {}).get("seo", ""),
                    "conferences": home.get("conferences", []),
                    "score": parse_score(home.get("score")),
                },
            }
        )

    return games


def dated_scoreboard_url(date):
    """Build the API URL for all conferences on a specific date."""
    return (
        f"{SCOREBOARD_URL.rstrip('/')}/{date.year:04d}/"
        f"{date.month:02d}/{date.day:02d}/all-conf"
    )


def get_location(raw):
    """Extract a venue when the scoreboard API provides one."""
    for key in ("venue", "location", "venueName"):
        value = raw.get(key)
        if isinstance(value, str) and value:
            return value
        if isinstance(value, dict):
            for name_key in ("fullName", "name", "displayName"):
                if value.get(name_key):
                    return value[name_key]

    return "Location not provided"


async def get_scoring_summary(game_id):
    """Retrieve scoring events for one game from the local API."""
    url = f"{GAME_URL_BASE}/game/{game_id}/scoring-summary"
    timeout = aiohttp.ClientTimeout(total=15)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url) as response:
            response.raise_for_status()
            data = await response.json()

    events = []
    for period in data.get("periods", []):
        period_title = period.get("title", "")

        for summary in period.get("summary", []):
            event = {
                "period": period_title,
                "time": summary.get("time", ""),
                "team_id": str(summary.get("teamId", "")),
                "score_type": summary.get("scoreType", ""),
                "text": summary.get("scoreText", ""),
                "visit_score": summary.get("visitScore", ""),
                "home_score": summary.get("homeScore", ""),
            }
            event["key"] = (
                event["period"],
                event["time"],
                event["team_id"],
                event["text"],
            )
            events.append(event)

    return events


def parse_score(value):
    """Convert blank, None, or numeric score values to an integer."""
    if value in (None, ""):
        return 0

    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def score_text(game):
    return (
        f"{game['away']['name']} {game['away']['score']} - "
        f"{game['home']['score']} {game['home']['name']}"
    )


def status_text(game):
    state = (game.get("state") or "").lower()

    if state in {"live", "in", "mid"} or game.get("clock", "0:00") != "0:00":
        period = game.get("period") or "Live"
        clock = game.get("clock") or "0:00"
        return f"{period} — {clock} remaining"

    if is_game_final(game):
        return final_result_text(game)

    return "Scheduled"


def final_result_text(game):
    """Return the final designation, including overtime or shootout."""
    period = (game.get("period") or "").strip()
    final_message = (game.get("final_message") or "").strip()

    if period.upper().startswith("FINAL"):
        return period
    if final_message.upper().startswith("FINAL"):
        return final_message
    return "FINAL"


def format_goal_details(event):
    """Format scorer, assists, and special goal classifications."""
    labels = {
        "PP": "power play",
        "SH": "short-handed",
        "EN": "empty net",
    }
    score_type = event["score_type"].upper()
    special_types = [
        label for code, label in labels.items() if code in score_type
    ]
    situation = f" ({', '.join(special_types)})" if special_types else ""

    return (
        f"{event['text']} — {event['period']} at {event['time']}"
        f"{situation}"
    )


def is_tracked_game(game):
    """Return True when either team is UMass Lowell or Boston University."""
    team_names = []
    for side in ("away", "home"):
        team_names.extend(
            game[side][field].lower()
            for field in ("name", "char6", "seo")
            if game[side].get(field)
        )
    return any(
        target in team_name
        for target in TRACKED_TEAMS
        for team_name in team_names
    )


def is_hockey_east_game(game):
    """Return True when either team is identified as Hockey East."""
    for side in ("away", "home"):
        for conference in game[side].get("conferences", []):
            values = (
                conference.get("conferenceName", ""),
                conference.get("conferenceSeo", ""),
            )
            if any(
                conference in value.lower()
                for conference in MORNING_CONFERENCES
                for value in values
            ):
                return True
    return False


def is_game_final(game):
    """Return True when the scoreboard marks a game as completed."""
    return game["state"].lower() in {"final", "post"}


def game_link(game):
    if game["url"]:
        return f"http://discordbotpi.local:3000{game['url']}"
    return ""


async def check_games(games=None):
    channel = client.get_channel(DISCORD_CHANNEL_ID)
    if channel is None:
        print(f"Could not find Discord channel {DISCORD_CHANNEL_ID}")
        return

    if games is None:
        games = await get_games()
    now = datetime.now(timezone.utc).timestamp()

    for game in games:
        if not is_tracked_game(game):
            continue

        game_id = game["id"]
        old = previous_games.get(game_id)
        start_epoch = game["start_epoch"]

        # Announce once during the hour before the scheduled start. This is
        # intentionally a range rather than an exact minute so a poll delay
        # does not cause the reminder to be missed.
        if (
            game["state"] == "pre"
            and start_epoch
            and start_epoch - 3600 <= now < start_epoch
            and game_id not in announced_starts
        ):
            await channel.send(
                f"🏒 **Game heads up:** {game['title']} starts in approximately "
                f"one hour ({game['start_time']})."
            )
            announced_starts.add(game_id)

        # Read the detailed scoring summary so goal notifications can include
        # the scorer, assists, and power-play/short-handed/empty-net status.
        scoring_events = []
        try:
            if game["state"] != "pre":
                scoring_events = await get_scoring_summary(game_id)
        except Exception as error:
            print(f"Scoring-summary error for game {game_id}: {error}")

        if old is not None:
            old_event_keys = set(old.get("scoring_event_keys", []))

            if scoring_events:
                for event in scoring_events:
                    if event["key"] not in old_event_keys:
                        await channel.send(
                            f"🥅 **GOAL:** {format_goal_details(event)}\n"
                            f"**{score_text(game)}**"
                        )
            else:
                # Fallback if the scoring-summary endpoint is temporarily
                # unavailable: still announce a score increase.
                for side in ("away", "home"):
                    if game[side]["score"] > old[side]["score"]:
                        await channel.send(
                            f"🥅 **GOAL:** {game[side]['name']} scores! "
                            f"**{score_text(game)}**"
                        )

            # Detect a period change. The API supplies currentPeriod as a
            # string, so this works for values such as 1, 2, 3, or OT.
            if game["period"] and game["period"] != old["period"]:
                await channel.send(
                    f"⏱️ **Period update:** {game['title']} — "
                    f"now in **{game['period']}**. **{score_text(game)}**"
                )

            # A gameState of post indicates that the final result is available.
            if not is_game_final(old) and is_game_final(game):
                await channel.send(
                    f"🏁 **{final_result_text(game)}:** "
                    f"**{score_text(game)}**"
                )

        game["scoring_event_keys"] = [event["key"] for event in scoring_events]
        previous_games[game_id] = game


def next_930_am():
    now = datetime.now(LOCAL_TIMEZONE)
    target = now.replace(hour=9, minute=30, second=0, microsecond=0)

    if now >= target:
        target += timedelta(days=1)

    return target


async def daily_monitor_loop():
    await client.wait_until_ready()

    while not client.is_closed():
        target = next_930_am()
        wait_seconds = (target - datetime.now(LOCAL_TIMEZONE)).total_seconds()
        print(f"No game check until {target.isoformat()}")
        await asyncio.sleep(max(1, wait_seconds))

        try:
            games = await get_games()
            tracked_games = [game for game in games if is_tracked_game(game)]

            yesterday = (
                datetime.now(LOCAL_TIMEZONE).date() - timedelta(days=1)
            )
            yesterday_games = await get_games(dated_scoreboard_url(yesterday))
            hockey_east_results = [
                game for game in yesterday_games
                if (
                    is_hockey_east_game(game)
                    and is_game_final(game)
                )
            ]

            channel = client.get_channel(DISCORD_CHANNEL_ID)

            if channel is not None and hockey_east_results:
                results = "\n".join(
                    f"• **{score_text(game)}** "
                    f"— **{final_result_text(game)}**"
                    for game in hockey_east_results
                )
                await channel.send(
                    f"📋 **Hockey East results:**\n{results}"
                )

            if not tracked_games:
                print("No UMass Lowell or Boston University games found")
                continue

            if channel is not None:
                for game in tracked_games:
                    await channel.send(
                        f"🏒 **Game reminder:** {game['title']}\n"
                        f"📅 {game['start_date']} at {game['start_time']}"
                    )

            # Do not poll continuously after the morning check. Wait until
            # 30 minutes before the earliest tracked game begins.
            upcoming_start_times = [
                game["start_epoch"]
                for game in tracked_games
                if game["start_epoch"] and not is_game_final(game)
            ]

            if upcoming_start_times:
                poll_start = min(upcoming_start_times) - 30 * 60
                wait_seconds = poll_start - datetime.now(timezone.utc).timestamp()

                if wait_seconds > 0:
                    print(
                        "Waiting until 30 minutes before puck drop "
                        f"({wait_seconds / 60:.0f} minutes)"
                    )
                    await asyncio.sleep(wait_seconds)

            # Continue checking only while at least one tracked game is not
            # complete. Once all tracked games are final, wait for tomorrow.
            while any(not is_game_final(game) for game in tracked_games):
                await check_games(tracked_games)
                await asyncio.sleep(POLL_SECONDS)
                tracked_games = [
                    game for game in await get_games() if is_tracked_game(game)
                ]
        except Exception as error:
            print(f"Daily monitoring error: {error}")


def format_scoreboard_games(games):
    lines = []
    for game in games:
        lines.append(
            f"🏒 **{score_text(game)}** — **{status_text(game)}**\n"
            f"📅 {game['start_date']} at {game['start_time']}"
        )
    return "\n\n".join(lines)


@command_tree.command(
    name="gamestoday",
    description="Show today's games involving tracked teams",
)
async def games_today(interaction: discord.Interaction):
    """Respond with today's games involving one of the tracked teams."""
    await interaction.response.defer()

    try:
        games = await get_games()
        tracked_games = [
            game for game in games if is_tracked_game(game)
        ]

        if not tracked_games:
            await interaction.followup.send(
                "There are no tracked-team games today."
            )
            return

        game_lines = []
        for game in tracked_games:
            game_lines.append(
                f"🏒 **{score_text(game)}** — **{status_text(game)}**\n"
                f"📅 {game['start_date']} at {game['start_time']}"
            )

        await interaction.followup.send(
            "**Tracked-team games today:**\n\n" + "\n\n".join(game_lines)
        )
    except Exception as error:
        print(f"/gamestoday error: {error}")
        await interaction.followup.send(
            "I could not retrieve today's games right now."
        )


@command_tree.command(
    name="scoreboard",
    description="Show today's games involving Hockey East teams",
)
async def scoreboard(interaction: discord.Interaction):
    """Show today's scoreboard for games involving Hockey East teams."""
    await interaction.response.defer()

    try:
        games = await get_games()
        hockey_east_games = [
            game for game in games if is_hockey_east_game(game)
        ]

        if not hockey_east_games:
            await interaction.followup.send(
                "There are no scheduled Hockey East games today."
            )
            return

        await interaction.followup.send(
            "**Hockey East scoreboard:**\n\n"
            + format_scoreboard_games(hockey_east_games)
        )
    except Exception as error:
        print(f"/scoreboard error: {error}")
        await interaction.followup.send(
            "I could not retrieve the Hockey East scoreboard right now."
        )


@command_tree.command(
    name="scoreboardall",
    description="Show all of today's college hockey games",
)
async def scoreboard_all(interaction: discord.Interaction):
    """Show today's scoreboard for all games."""
    await interaction.response.defer()

    try:
        games = await get_games()

        if not games:
            await interaction.followup.send(
                "There are no scheduled college hockey games today."
            )
            return

        await interaction.followup.send(
            "**Today's college hockey scoreboard:**\n\n"
            + format_scoreboard_games(games)
        )
    except Exception as error:
        print(f"/scoreboardall error: {error}")
        await interaction.followup.send(
            "I could not retrieve today's full scoreboard right now."
        )


@client.event
async def on_ready():
    global commands_synced
    print(f"Logged in as {client.user}")
    print(f"Polling {SCOREBOARD_URL} every {POLL_SECONDS} seconds")
    if not commands_synced:
        await command_tree.sync()
        commands_synced = True
        print("Slash commands synchronized")


async def main():
    asyncio.create_task(daily_monitor_loop())
    await client.start(DISCORD_TOKEN)


if __name__ == "__main__":
    asyncio.run(main())
