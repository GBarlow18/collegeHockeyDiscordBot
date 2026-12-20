import os
import asyncio
import aiohttp
import discord
from datetime import datetime, timedelta, timezone

DISCORD_TOKEN = os.environ["DISCORD_TOKEN"]
CHANNEL_ID = int(os.environ["DISCORD_CHANNEL_ID"])

ESPN_URL = (
    "https://site.api.espn.com/apis/site/v2/sports/"
    "hockey/college-hockey/scoreboard"
)

intents = discord.Intents.default()
client = discord.Client(intents=intents)

previous_games = {}
announced_starts = set()


async def get_games():
    async with aiohttp.ClientSession() as session:
        async with session.get(ESPN_URL) as response:
            response.raise_for_status()
            data = await response.json()
            return data.get("events", [])


def parse_game(event):
    competition = event["competitions"][0]
    competitors = competition["competitors"]

    teams = {}
    for team in competitors:
        team_id = team["team"]["id"]
        teams[team_id] = {
            "name": team["team"]["displayName"],
            "abbreviation": team["team"].get("abbreviation", ""),
            "score": int(team.get("score", 0)),
            "home": team.get("homeAway") == "home",
        }

    status = competition["status"]["type"]
    situation = competition["status"].get("period", 0)

    return {
        "id": event["id"],
        "name": event["name"],
        "start_time": datetime.fromisoformat(
            event["date"].replace("Z", "+00:00")
        ),
        "state": status.get("state"),
        "description": status.get("description"),
        "period": situation,
        "teams": teams,
    }


def score_text(game):
    ordered = sorted(
        game["teams"].values(),
        key=lambda team: not team["home"]
    )

    return " - ".join(
        f'{team["abbreviation"]} {team["score"]}'
        for team in ordered
    )


async def check_games():
    channel = client.get_channel(CHANNEL_ID)
    games = [parse_game(event) for event in await get_games()]

    now = datetime.now(timezone.utc)

    for game in games:
        game_id = game["id"]
        old = previous_games.get(game_id)

        # One-hour warning
        time_until_start = game["start_time"] - now

        if (
            timedelta(minutes=59) <= time_until_start <= timedelta(minutes=61)
            and game_id not in announced_starts
        ):
            await channel.send(
                f"🏒 **Game heads up:** {game['name']} "
                f"starts in approximately one hour."
            )
            announced_starts.add(game_id)

        if old:
            # Detect a goal
            for team_id, team in game["teams"].items():
                old_score = old["teams"][team_id]["score"]

                if team["score"] > old_score:
                    await channel.send(
                        f"🥅 **GOAL:** {team['name']} scores! "
                        f"**{score_text(game)}**"
                    )

            # Detect period change
            if game["period"] > old["period"]:
                await channel.send(
                    f"⏱️ **End of period {old['period']}:** "
                    f"**{score_text(game)}**"
                )

            # Detect game completion
            if (
                old["state"] != "post"
                and game["state"] == "post"
            ):
                await channel.send(
                    f"🏁 **Final:** {game['name']} — "
                    f"**{score_text(game)}**"
                )

        previous_games[game_id] = game


async def polling_loop():
    await client.wait_until_ready()

    while not client.is_closed():
        try:
            await check_games()
        except Exception as error:
            print(f"Polling error: {error}")

        await asyncio.sleep(45)


@client.event
async def on_ready():
    print(f"Logged in as {client.user}")


async def main():
    asyncio.create_task(polling_loop())
    await client.start(DISCORD_TOKEN)


asyncio.run(main())