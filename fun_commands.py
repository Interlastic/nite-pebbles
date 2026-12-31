import discord
from discord import app_commands, ui
from discord.ext import commands
from typing import Literal, Optional
import random
from ui_templates import template
import os
import aiohttp
import asyncio
import io
import json
import math
import pyfiglet
from pathlib import Path
from jinja2 import Environment, FileSystemLoader
from locales import get_string, get_list, resolve_locale, get_localized

# Local Pebble Utilities
from pebble_utils import make_loading_bar
from image_renderer import html_to_png

try:
    from PIL import Image, ImageOps, ImageEnhance
except ImportError:
    Image = None

# --- Persistence Helpers (SQL primary via core.db_manager; JSON strictly read-only legacy fallback) ---
DATA_DIR = Path(__file__).parent.parent
PEBBLE_DIR = Path(__file__).parent
JOKE_STATS_FILE = DATA_DIR / "joke_stats.json"
RPS_STATS_FILE = DATA_DIR / "rps_stats.json"
FONTS_INDEX_FILE = PEBBLE_DIR / "ASCII" / "taag-fonts-indexed.json"

EMOJI_CHECK = "<:ch:1481722599590334565>"
EMOJI_CROSS = "<:cr:1481722596327297177>"


def _read_legacy_json(path: Path) -> dict:
    """Read-only one-time fallback for legacy JSON stats files."""
    if path.exists():
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            pass
    return {}


async def _load_global_stats(db_key: str, legacy_path: Path) -> dict:
    """Load stats from SQL global_data, falling back read-only to legacy JSON if DB is empty."""
    try:
        from core.db_manager import db
        data = await db.get_global_data(db_key)
        if isinstance(data, dict) and data:
            return data
    except (ImportError, OSError):
        pass
    return _read_legacy_json(legacy_path)


async def _save_global_stats(db_key: str, data: dict) -> None:
    """Persist stats to SQL global_data via core.db_manager."""
    try:
        from core.db_manager import db
        await db.save_global_data(db_key, data)
    except (ImportError, OSError):
        pass


def load_joke_stats() -> dict:
    return _read_legacy_json(JOKE_STATS_FILE)


def save_joke_stats(data: dict) -> None:
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(_save_global_stats("joke_stats", data))
    except RuntimeError:
        pass


def load_rps_stats() -> dict:
    return _read_legacy_json(RPS_STATS_FILE)


def save_rps_stats(data: dict) -> None:
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(_save_global_stats("rps_stats", data))
    except RuntimeError:
        pass


def _wrap_layout_container(text: Optional[str], row: Optional[discord.ui.ActionRow] = None) -> discord.ui.Container:
    """Build a compact Components V2 container holding optional text and an action row."""
    children = []
    if text:
        children.append(discord.ui.TextDisplay(content=text))
    if row is not None:
        if children:
            children.append(discord.ui.Separator())
        children.append(row)
    return discord.ui.Container(*children, accent_colour=discord.Color.from_str("#2b2d31"))


# --- RPS Challenge Views (Components V2 LayoutView) ---
class RPSChallengeView(discord.ui.LayoutView):
    """Components V2 LayoutView for accepting/declining RPS challenges."""

    def __init__(
        self, cog, challenger: discord.User, opponent: discord.User, lang: str = "en", body_text: str = ""
    ):
        super().__init__(timeout=60)
        self.cog = cog
        self.challenger = challenger
        self.opponent = opponent
        self.challenger_choice = None
        self.opponent_choice = None
        self.accepted = False
        self.lang = lang

        accept_btn = discord.ui.Button(
            label=get_string("ui.buttons.accept_challenge", self.lang),
            style=discord.ButtonStyle.green,
            custom_id="rps_accept",
        )
        accept_btn.callback = self._on_accept

        decline_btn = discord.ui.Button(
            label=get_string("ui.buttons.decline", self.lang),
            style=discord.ButtonStyle.red,
            custom_id="rps_decline",
        )
        decline_btn.callback = self._on_decline

        row = discord.ui.ActionRow(accept_btn, decline_btn)
        self.add_item(_wrap_layout_container(body_text, row))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id not in [self.challenger.id, self.opponent.id]:
            await interaction.response.send_message(
                get_string("errors.not_in_game", self.lang), ephemeral=True
            )
            return False
        return True

    async def _on_accept(self, interaction: discord.Interaction):
        if interaction.user.id != self.opponent.id:
            await interaction.response.send_message(
                get_string("errors.not_challenger", self.lang), ephemeral=True
            )
            return

        self.accepted = True
        body = (
            get_string("games.rps.battle_title", self.lang)
            + "\n"
            + get_string(
                "games.rps.battle_message",
                self.lang,
                challenger=self.challenger.mention,
                opponent=self.opponent.mention,
            )
        )
        choice_view = RPSChoiceView(self, self.lang, body_text=body)
        await interaction.response.edit_message(view=choice_view)

    async def _on_decline(self, interaction: discord.Interaction):
        if interaction.user.id != self.opponent.id:
            await interaction.response.send_message(
                get_string("errors.not_challenger_decline", self.lang), ephemeral=True
            )
            return

        self.stop()
        declined_view = discord.ui.LayoutView()
        declined_view.add_item(
            _wrap_layout_container(
                get_string(
                    "ui.status.challenge_declined",
                    self.lang,
                    user=self.opponent.display_name,
                )
            )
        )
        await interaction.response.edit_message(view=declined_view)

    async def on_timeout(self):
        pass


class RPSChoiceView(discord.ui.LayoutView):
    """Components V2 LayoutView for selecting RPS choice in multiplayer."""

    def __init__(self, parent_view: RPSChallengeView, lang: str = "en", body_text: str = ""):
        super().__init__(timeout=60)
        self.parent = parent_view
        self.choices = {}
        self.lang = lang

        rock_btn = discord.ui.Button(
            label=get_string("fun.rps.rock", self.lang),
            style=discord.ButtonStyle.secondary,
            custom_id="rps_rock",
        )
        rock_btn.callback = lambda i: self.handle_choice(i, "Rock")

        paper_btn = discord.ui.Button(
            label=get_string("fun.rps.paper", self.lang),
            style=discord.ButtonStyle.secondary,
            custom_id="rps_paper",
        )
        paper_btn.callback = lambda i: self.handle_choice(i, "Paper")

        scissors_btn = discord.ui.Button(
            label=get_string("fun.rps.scissors", self.lang),
            style=discord.ButtonStyle.secondary,
            custom_id="rps_scissors",
        )
        scissors_btn.callback = lambda i: self.handle_choice(i, "Scissors")

        row = discord.ui.ActionRow(rock_btn, paper_btn, scissors_btn)
        self.add_item(_wrap_layout_container(body_text, row))

    async def check_and_resolve(self, interaction: discord.Interaction):
        """Check if both players have chosen and resolve the game."""
        if len(self.choices) == 2:
            c1 = self.choices[self.parent.challenger.id]
            c2 = self.choices[self.parent.opponent.id]

            if c1 == c2:
                result = get_string("games.rps.tie", self.lang)
                winner = None
            elif (
                (c1 == "Rock" and c2 == "Scissors")
                or (c1 == "Paper" and c2 == "Rock")
                or (c1 == "Scissors" and c2 == "Paper")
            ):
                result = get_string(
                    "games.rps.winner",
                    self.lang,
                    user=self.parent.challenger.display_name,
                )
                winner = self.parent.challenger
                loser = self.parent.opponent
            else:
                result = get_string(
                    "games.rps.winner",
                    self.lang,
                    user=self.parent.opponent.display_name,
                )
                winner = self.parent.opponent
                loser = self.parent.challenger

            if interaction.guild and winner:
                self.parent.cog.update_rps_stats(
                    str(interaction.guild.id), str(winner.id), won=True
                )
                self.parent.cog.update_rps_stats(
                    str(interaction.guild.id), str(loser.id), won=False
                )

            body = (
                get_string("games.rps.results_title", self.lang)
                + "\n"
                + get_string(
                    "games.rps.chose",
                    self.lang,
                    user=self.parent.challenger.mention,
                    choice=c1,
                )
                + "\n"
                + get_string(
                    "games.rps.chose",
                    self.lang,
                    user=self.parent.opponent.mention,
                    choice=c2,
                )
                + "\n\n"
                + result
            )
            view = RPSPlayAgainView(
                self.parent.cog, self.parent.challenger, self.parent.opponent, self.lang, body_text=body
            )
            await interaction.message.edit(view=view)
            self.stop()

    async def handle_choice(self, interaction: discord.Interaction, choice: str):
        user_id = interaction.user.id

        if user_id not in [self.parent.challenger.id, self.parent.opponent.id]:
            await interaction.response.send_message(
                get_string("errors.not_in_game", self.lang), ephemeral=True
            )
            return

        if user_id in self.choices:
            await interaction.response.send_message(
                get_string(
                    "errors.already_chose", self.lang, choice=self.choices[user_id]
                ),
                ephemeral=True,
            )
            return

        self.choices[user_id] = choice
        await interaction.response.send_message(
            get_string("ui.status.waiting_opponent", self.lang, choice=choice),
            ephemeral=True,
        )

        await self.check_and_resolve(interaction)


class RPSSingleChoiceView(discord.ui.LayoutView):
    """Components V2 LayoutView for selecting RPS choice in single player."""

    def __init__(self, cog, lang: str = "en", body_text: str = ""):
        super().__init__(timeout=60)
        self.cog = cog
        self.lang = lang

        rock_btn = discord.ui.Button(
            label=get_string("fun.rps.rock", self.lang),
            style=discord.ButtonStyle.secondary,
            custom_id="rps_single_rock",
        )
        rock_btn.callback = lambda i: self.cog.resolve_single_rps(i, "Rock", self.lang)

        paper_btn = discord.ui.Button(
            label=get_string("fun.rps.paper", self.lang),
            style=discord.ButtonStyle.secondary,
            custom_id="rps_single_paper",
        )
        paper_btn.callback = lambda i: self.cog.resolve_single_rps(i, "Paper", self.lang)

        scissors_btn = discord.ui.Button(
            label=get_string("fun.rps.scissors", self.lang),
            style=discord.ButtonStyle.secondary,
            custom_id="rps_single_scissors",
        )
        scissors_btn.callback = lambda i: self.cog.resolve_single_rps(i, "Scissors", self.lang)

        row = discord.ui.ActionRow(rock_btn, paper_btn, scissors_btn)
        self.add_item(_wrap_layout_container(body_text, row))


class RPSPlayAgainView(discord.ui.LayoutView):
    """Components V2 LayoutView with a 'Play Again' button for RPS."""

    def __init__(self, cog, challenger, opponent=None, lang: str = "en", body_text: str = ""):
        super().__init__(timeout=60)
        self.cog = cog
        self.challenger = challenger
        self.opponent = opponent
        self.lang = lang

        again_btn = discord.ui.Button(
            label=get_string("fun.rps.play_again", self.lang),
            style=discord.ButtonStyle.blurple,
            custom_id="rps_play_again",
        )
        again_btn.callback = self._on_play_again

        row = discord.ui.ActionRow(again_btn)
        self.add_item(_wrap_layout_container(body_text, row))

    async def _on_play_again(self, interaction: discord.Interaction):
        if interaction.user.id != self.challenger.id and (
            self.opponent and interaction.user.id != self.opponent.id
        ):
            await interaction.response.send_message(
                get_string("errors.not_in_game_play_again", self.lang), ephemeral=True
            )
            return

        if self.opponent is None:
            body = get_string("ui.status.choose_move", self.lang)
            view = RPSSingleChoiceView(self.cog, self.lang, body_text=body)
            await interaction.response.send_message(view=view, ephemeral=False)
        else:
            new_challenger = interaction.user
            new_opponent = (
                self.opponent
                if interaction.user.id == self.challenger.id
                else self.challenger
            )
            body = (
                get_string("games.rps.challenge_title", self.lang)
                + "\n"
                + get_string(
                    "games.rps.challenge_message",
                    self.lang,
                    challenger=new_challenger.mention,
                    opponent=new_opponent.mention,
                    opponent_name=new_opponent.display_name,
                )
            )
            view = RPSChallengeView(self.cog, new_challenger, new_opponent, self.lang, body_text=body)
            await interaction.response.send_message(view=view)


# --- Joke View with Voting (Components V2 LayoutView) ---
class JokeView(discord.ui.LayoutView):
    def __init__(self, cog, joke_id: str, joke_text: str, lang: str = "en", body_text: str = ""):
        super().__init__(timeout=None)
        self.cog = cog
        self.joke_id = joke_id
        self.joke_text = joke_text
        self.lang = lang
        self.voted_users = set()

        up_btn = discord.ui.Button(
            label=get_string("fun.joke.upvote_btn", self.lang),
            emoji=EMOJI_CHECK,
            style=discord.ButtonStyle.gray,
            custom_id="joke_upvote",
        )
        up_btn.callback = self._on_upvote

        down_btn = discord.ui.Button(
            label=get_string("fun.joke.downvote_btn", self.lang),
            emoji=EMOJI_CROSS,
            style=discord.ButtonStyle.gray,
            custom_id="joke_downvote",
        )
        down_btn.callback = self._on_downvote

        img_btn = discord.ui.Button(
            label=get_string("fun.joke.image_btn", self.lang),
            style=discord.ButtonStyle.gray,
            custom_id="joke_image",
        )
        img_btn.callback = self._on_image

        another_btn = discord.ui.Button(
            label=get_string("fun.joke.another_btn", self.lang),
            style=discord.ButtonStyle.blurple,
            custom_id="joke_another",
        )
        another_btn.callback = self._on_another

        row = discord.ui.ActionRow(up_btn, down_btn, img_btn, another_btn)
        self.add_item(_wrap_layout_container(body_text or joke_text, row))

    async def _on_upvote(self, interaction: discord.Interaction):
        if interaction.user.id in self.voted_users:
            await interaction.response.send_message(
                get_string("fun.joke.already_voted", self.lang), ephemeral=True
            )
            return
        self.voted_users.add(interaction.user.id)
        self.cog.track_joke_vote(self.joke_id, self.joke_text, upvote=True)
        stats = self.cog.joke_stats.get(self.joke_id, {})
        await interaction.response.send_message(
            get_string(
                "fun.joke.upvoted",
                self.lang,
                upvotes=stats.get("upvotes", 0),
                downvotes=stats.get("downvotes", 0),
            ),
            ephemeral=True,
        )

    async def _on_downvote(self, interaction: discord.Interaction):
        if interaction.user.id in self.voted_users:
            await interaction.response.send_message(
                get_string("fun.joke.already_voted", self.lang), ephemeral=True
            )
            return
        self.voted_users.add(interaction.user.id)
        self.cog.track_joke_vote(self.joke_id, self.joke_text, upvote=False)
        stats = self.cog.joke_stats.get(self.joke_id, {})
        await interaction.response.send_message(
            get_string(
                "fun.joke.downvoted",
                self.lang,
                upvotes=stats.get("upvotes", 0),
                downvotes=stats.get("downvotes", 0),
            ),
            ephemeral=True,
        )

    async def _on_image(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        await self.cog.get_joke_as_image(
            interaction, self.joke_id, self.joke_text, font="Pacifico"
        )

    async def _on_another(self, interaction: discord.Interaction):
        await self.cog.send_random_joke(interaction, edit_original=True)


class JokeImageView(discord.ui.LayoutView):
    def __init__(
        self,
        cog,
        joke_id: str,
        joke_text: str,
        current_font: str = "Pacifico",
        lang: str = "en",
        body_text: str = "",
    ):
        super().__init__(timeout=None)
        self.cog = cog
        self.joke_id = joke_id
        self.joke_text = joke_text
        self.current_font = current_font
        self.lang = lang

        label_key = "fun.joke.readable_btn" if self.current_font == "Pacifico" else "fun.joke.stylized_btn"
        toggle_btn = discord.ui.Button(
            label=get_string(label_key, self.lang),
            style=discord.ButtonStyle.gray,
            custom_id="joke_toggle_font",
        )
        toggle_btn.callback = self._on_toggle_font

        row = discord.ui.ActionRow(toggle_btn)
        self.add_item(_wrap_layout_container(body_text, row))

    async def _on_toggle_font(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        new_font = "Inter" if self.current_font == "Pacifico" else "Pacifico"
        await self.cog.get_joke_as_image(
            interaction, self.joke_id, self.joke_text, font=new_font, edit_original=True
        )


class ASCIIView(ui.LayoutView):
    """View for displaying ASCII art using Components V2 TextDisplay."""

    def __init__(self, ascii_text: str):
        super().__init__()
        # Discord Components V2 allows up to 4k chars in TextDisplay
        self.add_item(ui.TextDisplay(content=f"```\n{ascii_text}```"))



class GuessGameState:
    def __init__(self, cog, user, secret_number, lang, max_num, total_attempts):
        self.cog = cog
        self.user = user
        self.secret_number = secret_number
        self.lang = lang
        self.max_num = max_num
        self.total_attempts = total_attempts
        self.attempts_left = total_attempts

class GuessButton(discord.ui.Button):
    def __init__(self, state: GuessGameState):
        super().__init__(label=get_string("games.guess.button_label", state.lang), style=discord.ButtonStyle.blurple, custom_id="make_guess")
        self.state = state

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.state.user.id:
            await interaction.response.send_message(get_string("errors.not_in_game", self.state.lang), ephemeral=True)
            return
        await interaction.response.send_modal(GuessModal(self.state, self.state.lang))

class GuessModal(discord.ui.Modal):
    def __init__(self, state: GuessGameState, lang: str):
        super().__init__(title=get_string("games.guess.modal_title", lang))
        self.state = state
        self.lang = lang
        self.guess_input = discord.ui.TextInput(
            label=get_string("games.guess.modal_input_label", lang, max=self.state.max_num),
            placeholder=f"1-{self.state.max_num}",
            required=True,
            min_length=1,
            max_length=len(str(self.state.max_num))
        )
        self.add_item(self.guess_input)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            guess = int(self.guess_input.value)
            if guess < 1 or guess > self.state.max_num:
                raise ValueError
        except ValueError:
            await interaction.response.send_message(
                get_string("games.guess.invalid_input", self.lang, max=self.state.max_num), ephemeral=True
            )
            return

        from core.db_manager import db

        self.state.attempts_left -= 1

        if guess == self.state.secret_number:
            # Win
            stats = await db.get_user_info(self.state.user.id, ["guess_wins", "guess_played"]) or {}
            wins = (stats.get("guess_wins") or 0) + 1
            played = (stats.get("guess_played") or 0) + 1
            await db.save_user_info(self.state.user.id, {"guess_wins": wins, "guess_played": played})

            view = template.success(
                title=get_string("games.guess.win_title", self.lang),
                message=get_string("games.guess.win_message", self.lang, attempts=self.state.total_attempts-self.state.attempts_left, number=self.state.secret_number)
            )
            await interaction.response.edit_message(view=view)
        elif self.state.attempts_left == 0:
            # Lose
            stats = await db.get_user_info(self.state.user.id, ["guess_played"]) or {}
            played = (stats.get("guess_played") or 0) + 1
            await db.save_user_info(self.state.user.id, {"guess_played": played})

            view = template.error(
                title=get_string("games.guess.lose_title", self.lang),
                message=get_string("games.guess.lose_message", self.lang, number=self.state.secret_number)
            )
            await interaction.response.edit_message(view=view)
        else:
            # Higher / Lower
            hint = get_string("games.guess.higher", self.lang) if guess < self.state.secret_number else get_string("games.guess.lower", self.lang)
            view = template.message(
                title=get_string("games.guess.title", self.lang),
                message=get_string("games.guess.progress_message", self.lang, guess=guess, hint=hint, attempts=self.state.attempts_left)
            )
            view.add_item(ui.ActionRow(GuessButton(self.state)))
            await interaction.response.edit_message(view=view)


# --- Main Cog ---
class FunCommands(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.joke_stats = {}
        self.rps_stats = {}
        self.all_fonts = []
        self._load_all_fonts()

    async def cog_load(self):
        """Load joke & RPS stats from SQL global_data (read-only JSON fallback if DB empty)."""
        self.joke_stats = await _load_global_stats("joke_stats", JOKE_STATS_FILE)
        self.rps_stats = await _load_global_stats("rps_stats", RPS_STATS_FILE)

    def _load_all_fonts(self):
        """Loads all fonts from TAAG fonts index file."""
        if FONTS_INDEX_FILE.exists():
            try:
                with open(FONTS_INDEX_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    for category in data.get("byCategory", {}).values():
                        self.all_fonts.extend(category)
                # Remove duplicates and sort
                self.all_fonts = sorted(list(set(self.all_fonts)))
            except Exception as e:
                print(f"[Error] Failed to load fonts: {e}")
        
        if not self.all_fonts:
            # Fallback to pyfiglet's own fonts if file fails
            self.all_fonts = sorted(pyfiglet.FigletFont.getFonts())

    # --- Joke Helpers ---
    def track_joke_vote(self, joke_id: str, joke_text: str, upvote: bool):
        """Track a joke vote globally."""
        if joke_id not in self.joke_stats:
            self.joke_stats[joke_id] = {"text": joke_text, "upvotes": 0, "downvotes": 0}
        if upvote:
            self.joke_stats[joke_id]["upvotes"] += 1
        else:
            self.joke_stats[joke_id]["downvotes"] += 1
        save_joke_stats(self.joke_stats)

    async def get_joke_as_image(
        self,
        interaction: discord.Interaction,
        joke_id: str,
        joke_text: str = "",
        font: str = "Pacifico",
        edit_original: bool = False,
    ):
        """Renders the joke as an image using our custom browser renderer."""
        # Clean joke text (remove code blocks if present)
        clean_joke = (
            joke_text.strip("`").strip() if joke_text else f"Joke ID: {joke_id}"
        )

        # Correct path for nite-pebbles location - use our own templates folder
        template_dir = PEBBLE_DIR / "templates"
        env = Environment(loader=FileSystemLoader(str(template_dir)))
        template = env.get_template("joke_template.html")

        html_content = template.render(joke_text=clean_joke, font_family=font)

        try:
            # Generate Image using our custom html_to_png (Playwright)
            img_bytes = await html_to_png(html_content, width=800, height=400, selector=".joke-card")
            lang = await resolve_locale(interaction)

            # Use specific view for font toggling
            view = JokeImageView(self, joke_id, joke_text, current_font=font, lang=lang)

            if edit_original:
                await interaction.edit_original_response(
                    attachments=[
                        discord.File(io.BytesIO(img_bytes), filename="joke.png")
                    ],
                    view=view,
                )
            else:
                await interaction.followup.send(
                    file=discord.File(io.BytesIO(img_bytes), filename="joke.png"),
                    view=view,
                    ephemeral=True,
                )
        except Exception as e:
            lang = await resolve_locale(interaction)
            msg = get_string("fun.joke.render_error", lang, error=e)
            if msg.startswith("[") and msg.endswith("]"):
                msg = f"Error rendering image: {e}"
            await interaction.followup.send(msg, ephemeral=True)

    async def send_random_joke(
        self, interaction: discord.Interaction, edit_original: bool = False
    ):
        url = "https://icanhazdadjoke.com/"
        headers = {
            "Accept": "application/json",
            "User-Agent": "NiteBot/1.0 (https://nitebot.dev)",
        }

        try:
            if not interaction.response.is_done():
                await interaction.response.defer(ephemeral=False)

            async with aiohttp.ClientSession() as session:
                async with session.get(url, headers=headers) as response:
                    lang = await resolve_locale(interaction)
                    if response.status == 200:
                        data = await response.json()
                        joke_text = data.get("joke", "I couldn't find a joke :(")
                        joke_text = f"```{joke_text}```"
                        joke_id = data.get("id")

                        view = JokeView(self, joke_id, joke_text, lang=lang, body_text=joke_text)

                        if edit_original:
                            await interaction.edit_original_response(view=view)
                        else:
                            await interaction.followup.send(view=view)
                    else:
                        msg = get_string("fun.joke.fetch_failed", lang, status=response.status)
                        if msg.startswith("[") and msg.endswith("]"):
                            msg = f"Failed to fetch joke (Status: {response.status})"
                        await interaction.followup.send(msg, ephemeral=True)
        except Exception as e:
            lang = await resolve_locale(interaction)
            msg = get_string("fun.joke.fetch_error", lang, error=e)
            if msg.startswith("[") and msg.endswith("]"):
                msg = f"Error fetching joke: {e}"
            await interaction.followup.send(msg, ephemeral=True)

    # --- RPS Helpers ---
    def update_rps_stats(self, server_id: str, user_id: str, won: bool):
        """Update RPS statistics for a user."""
        if server_id not in self.rps_stats:
            self.rps_stats[server_id] = {}

        if user_id not in self.rps_stats[server_id]:
            self.rps_stats[server_id][user_id] = {
                "wins": 0,
                "losses": 0,
                "current_streak": 0,
                "best_streak": 0,
            }

        stats = self.rps_stats[server_id][user_id]

        if won:
            stats["wins"] += 1
            stats["current_streak"] += 1
            if stats["current_streak"] > stats["best_streak"]:
                stats["best_streak"] = stats["current_streak"]
        else:
            stats["losses"] += 1
            stats["current_streak"] = 0

        save_rps_stats(self.rps_stats)

    async def resolve_single_rps(
        self, interaction: discord.Interaction, choice: str, lang: str = "en"
    ):
        """Logic for resolving RPS vs bot."""
        bot_choice = random.choice(["Rock", "Paper", "Scissors"])

        if choice == bot_choice:
            result = get_string("games.rps.tie", lang)
            won = None
        elif (
            (choice == "Rock" and bot_choice == "Scissors")
            or (choice == "Paper" and bot_choice == "Rock")
            or (choice == "Scissors" and bot_choice == "Paper")
        ):
            result = get_string("games.rps.you_win", lang)
            won = True
        else:
            result = get_string("games.rps.bot_wins", lang)
            won = False

        # Update stats if in a guild
        if interaction.guild and won is not None:
            self.update_rps_stats(
                str(interaction.guild.id), str(interaction.user.id), won=won
            )

        body = get_string(
            "games.rps.your_choice",
            lang,
            choice=choice,
            bot_choice=bot_choice,
            result=result,
        )
        view = RPSPlayAgainView(self, interaction.user, lang=lang, body_text=body)
        await interaction.response.send_message(
            view=view,
            ephemeral=False,
        )

    # --- Commands ---

    # Joke command group
    joke_group = app_commands.Group(name="joke", description="Dad joke commands")

    @joke_group.command(name="random", description="Get a random dad joke")
    @app_commands.allowed_installs(users=True, guilds=True)
    @app_commands.allowed_contexts(dms=True, private_channels=True, guilds=True)
    async def joke_random(self, interaction: discord.Interaction):
        await self.send_random_joke(interaction)

    @joke_group.command(
        name="leaderboard", description="See the best rated jokes worldwide"
    )
    @app_commands.allowed_installs(users=True, guilds=True)
    @app_commands.allowed_contexts(dms=True, private_channels=True, guilds=True)
    async def joke_leaderboard(self, interaction: discord.Interaction):
        lang = await resolve_locale(interaction)

        if not self.joke_stats:
            await interaction.response.send_message(
                get_string("games.joke.no_jokes_voted", lang), ephemeral=True
            )
            return

        # Sort by score (upvotes - downvotes)
        sorted_jokes = sorted(
            self.joke_stats.items(),
            key=lambda x: x[1].get("upvotes", 0) - x[1].get("downvotes", 0),
            reverse=True,
        )[:10]

        title = get_string("games.joke.leaderboard_title", lang)
        message = ""
        
        for i, (joke_id, data) in enumerate(sorted_jokes, 1):
            joke_preview = data["text"][:400]
            upvotes = data.get("upvotes", 0)
            downvotes = data.get("downvotes", 0)
            total_joke_votes = upvotes + downvotes
            score = upvotes - downvotes

            value_text = joke_preview
            if interaction.guild:  # Emojis break in DMs
                percentage = (
                    (upvotes / total_joke_votes) * 100 if total_joke_votes > 0 else 0
                )
                bar = make_loading_bar(percentage)
                value_text += f"\n{bar}"

            message += get_string("fun.joke.leaderboard_entry", lang, rank=i, upvotes=upvotes, downvotes=downvotes, score=score, text=value_text)

        total_votes = sum(
            j.get("upvotes", 0) + j.get("downvotes", 0)
            for j in self.joke_stats.values()
        )
        footer = get_string("games.joke.leaderboard_footer", lang, total=total_votes)
        
        view = template.message(title=title, message=message, footer=footer)
        await interaction.response.send_message(view=view)

    @app_commands.command(name="coinflip", description="Flip one or more coins!")
    @app_commands.describe(count="Number of coins to flip (1-20)")
    @app_commands.allowed_installs(users=True, guilds=True)
    @app_commands.allowed_contexts(dms=True, private_channels=True, guilds=True)
    async def coinflip(self, interaction: discord.Interaction, count: int = 1):
        lang = await resolve_locale(interaction)

        if count < 1:
            await interaction.response.send_message(
                get_string("errors.min_coins", lang), ephemeral=True
            )
            return
        if count > 20:
            await interaction.response.send_message(
                get_string("errors.max_coins", lang), ephemeral=True
            )
            return

        results = [random.choice(["H", "T"]) for _ in range(count)]
        heads = results.count("H")
        tails = results.count("T")

        if count == 1:
            result_text = (
                get_string("games.coinflip.heads", lang)
                if results[0] == "H"
                else get_string("games.coinflip.tails", lang)
            )
            await interaction.response.send_message(
                get_string("fun.coinflip.result", lang, result=result_text), ephemeral=False
            )
        else:
            results_str = ", ".join(results)
            await interaction.response.send_message(
                get_string(
                    "games.coinflip.results",
                    lang,
                    results=results_str,
                    heads=heads,
                    tails=tails,
                ),
                ephemeral=False,
            )

    # RPS command group
    rps_group = app_commands.Group(
        name="rps", description="Rock Paper Scissors commands"
    )

    # Message command group
    message_group = app_commands.Group(
        name="message", description="Message editing commands"
    )

    @rps_group.command(
        name="play", description="Play Rock, Paper, Scissors against the bot"
    )
    @app_commands.describe(choice="Your move")
    @app_commands.allowed_installs(users=True, guilds=True)
    @app_commands.allowed_contexts(dms=True, private_channels=True, guilds=True)
    async def rps_play(
        self,
        interaction: discord.Interaction,
        choice: Literal["Rock", "Paper", "Scissors"],
    ):
        lang = await resolve_locale(interaction)
        await self.resolve_single_rps(interaction, choice, lang)

    @rps_group.command(
        name="challenge", description="Challenge another user to Rock Paper Scissors"
    )
    @app_commands.describe(opponent="The user to challenge")
    @app_commands.allowed_installs(users=True, guilds=True)
    @app_commands.allowed_contexts(dms=True, private_channels=True, guilds=True)
    async def rps_challenge(
        self, interaction: discord.Interaction, opponent: discord.User
    ):
        lang = await resolve_locale(interaction)

        if opponent.id == interaction.user.id:
            await interaction.response.send_message(
                get_string("errors.cant_challenge_self", lang), ephemeral=True
            )
            return

        if opponent.bot:
            await interaction.response.send_message(
                get_string("errors.cant_challenge_bot", lang), ephemeral=True
            )
            return

        body = (
            get_string("games.rps.challenge_title", lang)
            + "\n"
            + get_string(
                "games.rps.challenge_message",
                lang,
                challenger=interaction.user.mention,
                opponent=opponent.mention,
                opponent_name=opponent.display_name,
            )
        )
        view = RPSChallengeView(self, interaction.user, opponent, lang, body_text=body)
        await interaction.response.send_message(view=view)

    @rps_group.command(
        name="leaderboard",
        description="See the RPS win streak leaderboard for this server",
    )
    @app_commands.allowed_installs(users=True, guilds=True)
    @app_commands.allowed_contexts(dms=False, private_channels=False, guilds=True)
    async def rps_leaderboard(self, interaction: discord.Interaction):
        lang = await resolve_locale(interaction)

        if not interaction.guild:
            await interaction.response.send_message(
                get_string("games.rps_leaderboard.server_only", lang), ephemeral=True
            )
            return

        server_id = str(interaction.guild.id)

        if server_id not in self.rps_stats or not self.rps_stats[server_id]:
            await interaction.response.send_message(
                get_string("games.joke.no_rps_games", lang), ephemeral=True
            )
            return

        # Sort by best streak
        sorted_users = sorted(
            self.rps_stats[server_id].items(),
            key=lambda x: (x[1]["best_streak"], x[1]["wins"]),
            reverse=True,
        )[:10]

        title = get_string(
            "games.rps_leaderboard.title", lang, server=interaction.guild.name
        )
        message = ""

        for i, (user_id, stats) in enumerate(sorted_users, 1):
            mention = f"<@{user_id}>"

            value_text = (
                f"{mention}\n"
                + get_string("fun.rps.best_streak", lang, streak=stats['best_streak'])
                + f"Current: {stats['current_streak']} | W: {stats['wins']} L: {stats['losses']}"
            )

            if (
                interaction.guild
            ):  # Emojis break in DMs, though RPS leaderboard is guild-only anyway
                win_pct = (
                    (stats["wins"] / (stats["wins"] + stats["losses"])) * 100
                    if (stats["wins"] + stats["losses"]) > 0
                    else 0
                )
                value_text += f"\n{make_loading_bar(win_pct)}"

            message += f"**Rank #{i}**\n{value_text}\n\n"

        view = template.message(title=title, message=message)
        await interaction.response.send_message(view=view, allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(name="8ball", description="Ask the magic 8-ball a question")
    @app_commands.describe(question="The question you want to ask")
    @app_commands.allowed_installs(users=True, guilds=True)
    @app_commands.allowed_contexts(dms=True, private_channels=True, guilds=True)
    async def eightball(self, interaction: discord.Interaction, question: str):
        lang = await resolve_locale(interaction)

        responses = get_list("games.eightball.responses", lang)
        answer = random.choice(responses)
        content = get_string(
            "games.eightball.format", lang, question=question, answer=answer
        )
        try:
            from core.announcements import (
                maybe_get_announcement_command_hint,
                user_can_manage_announcements,
            )
            hint = await maybe_get_announcement_command_hint(
                guild_id=interaction.guild_id,
                user_id=interaction.user.id,
                can_manage_announcements=user_can_manage_announcements(
                    interaction.user, interaction.channel
                ),
                lang=lang,
                command_name="8ball",
                channel_id=getattr(interaction.channel, "id", None),
            )
            if hint:
                content = f"{content}\n-# {hint}"
        except ImportError:
            pass
        await interaction.response.send_message(
            content,
            ephemeral=False,
        )

    @app_commands.command(name="dice", description="Roll a die")
    @app_commands.describe(sides="Number of sides (default 6)")
    @app_commands.allowed_installs(users=True, guilds=True)
    @app_commands.allowed_contexts(dms=True, private_channels=True, guilds=True)
    async def dice(self, interaction: discord.Interaction, sides: int = 6):
        lang = await resolve_locale(interaction)

        if sides < 2:
            await interaction.response.send_message(
                get_string("errors.dice_min_sides", lang), ephemeral=True
            )
            return
        result = random.randint(1, sides)
        await interaction.response.send_message(
            get_string("games.dice.result", lang, result=result, sides=sides),
            ephemeral=False,
        )

    @message_group.command(name="mock", description="CoNvErT tExT tO sPoNgEbOb CaSe")
    @app_commands.describe(text="The text to mock")
    @app_commands.allowed_installs(users=True, guilds=True)
    @app_commands.allowed_contexts(dms=True, private_channels=True, guilds=True)
    async def mock(self, interaction: discord.Interaction, text: str):
        mocked_text = "".join(
            [c.upper() if i % 2 == 0 else c.lower() for i, c in enumerate(text)]
        )
        await interaction.response.send_message(mocked_text, ephemeral=False)

    @message_group.command(name="reverse", description="esreveR txet ruoY")
    @app_commands.describe(text="The text to reverse")
    @app_commands.allowed_installs(users=True, guilds=True)
    @app_commands.allowed_contexts(dms=True, private_channels=True, guilds=True)
    async def reverse(self, interaction: discord.Interaction, text: str):
        await interaction.response.send_message(text[::-1], ephemeral=False)

    @message_group.command(name="redact", description="⬛almost⬛⬛⬛files⬛")
    @app_commands.describe(text="The ⬛⬛⬛ into ⬛⬛")
    @app_commands.describe(chance="Chance for a word to be replaced with ⬛")
    @app_commands.allowed_installs(users=True, guilds=True)
    @app_commands.allowed_contexts(dms=True, private_channels=True, guilds=True)
    async def redact(
        self, interaction: discord.Interaction, text: str, chance: int = 15
    ):
        chunks = text.split(" ")
        full_text = ""
        for chunk in chunks:
            if random.randint(1, 100) > chance:
                word = "⬛"
            else:
                word = chunk
            full_text += word + " "
        await interaction.response.send_message(full_text[:2000], ephemeral=False)

    @message_group.command(
        name="ascii", description="Convert text to ASCII art"
    )
    @app_commands.describe(
        text="The text to convert",
        search="Search for a font (default: Standard)",
    )
    @app_commands.allowed_installs(users=True, guilds=True)
    @app_commands.allowed_contexts(dms=True, private_channels=True, guilds=True)
    async def ascii(
        self,
        interaction: discord.Interaction,
        text: str,
        search: str = "Standard",
    ):
        try:
            # We use pyfiglet as requested
            # Normalize common names that might have spaces to what pyfiglet expects if needed
            font_name = search.lower().replace(" ", "_")
            try:
                f = pyfiglet.Figlet(font=font_name)
            except pyfiglet.FontNotFound:
                # Try the literal name too
                try:
                    f = pyfiglet.Figlet(font=search)
                except pyfiglet.FontNotFound:
                    # Fallback
                    f = pyfiglet.Figlet(font="standard")
            
            result = f.renderText(text)
        except Exception:
            lang = await resolve_locale(interaction)
            await interaction.response.send_message(get_string("fun.ascii.error_generating", lang), ephemeral=True)
            return

        # Discord TextDisplay in V2 allows for 4k chars.
        # If it exceeds, we truncate to keep it within limit.
        if len(result) > 3900:
            result = result[:3897] + "..."

        view = ASCIIView(result)
        await interaction.response.send_message(view=view)

    @ascii.autocomplete("search")
    async def ascii_autocomplete_handler(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Autocomplete for ASCII fonts."""
        choices = [
            app_commands.Choice(name=font, value=font)
            for font in self.all_fonts
            if current.lower() in font.lower()
        ]
        return choices[:25]

    @app_commands.command(
        name="ship", description="Calculate compatibility between two users"
    )
    @app_commands.describe(user1="First user", user2="Second user")
    @app_commands.allowed_installs(users=True, guilds=True)
    @app_commands.allowed_contexts(dms=True, private_channels=True, guilds=True)
    async def ship(
        self, interaction: discord.Interaction, user1: discord.User, user2: discord.User
    ):
        lang = await resolve_locale(interaction)
        percentage = random.randint(0, 100)
        emoji = get_string("fun.love.tier_0", lang)
        if percentage > 20:
            emoji = get_string("fun.love.tier_1", lang)
        if percentage > 50:
            emoji = get_string("fun.love.tier_2", lang)
        if percentage > 80:
            emoji = get_string("fun.love.tier_3", lang)
        if percentage == 100:
            emoji = get_string("fun.love.tier_4", lang)
        await interaction.response.send_message(
            f"{get_string('fun.ship.title', lang)}\n"
            f"{user1.mention} x {user2.mention}\n"
            f"{get_string('fun.ship.compatibility', lang, percentage=percentage, emoji=emoji)}",
            ephemeral=False,
        )

    @app_commands.command(name="choose", description="Pick a random option from a list")
    @app_commands.describe(options="Options using commas (e.g. Pizza, Burger, Sushi)")
    @app_commands.allowed_installs(users=True, guilds=True)
    @app_commands.allowed_contexts(dms=True, private_channels=True, guilds=True)
    async def choose(self, interaction: discord.Interaction, options: str):
        if "," in options:
            choices_list = [opt.strip() for opt in options.split(",") if opt.strip()]
        else:
            choices_list = options.split()
        lang = await resolve_locale(interaction)
        if not choices_list:
            await interaction.response.send_message(
                get_string("fun.choose.no_options", lang), ephemeral=True
            )
            return

        choice = random.choice(choices_list)
        content = get_string("fun.choose.response", lang, choice=choice)
        try:
            from core.announcements import (
                maybe_get_announcement_command_hint,
                user_can_manage_announcements,
            )
            hint = await maybe_get_announcement_command_hint(
                guild_id=interaction.guild_id,
                user_id=interaction.user.id,
                can_manage_announcements=user_can_manage_announcements(
                    interaction.user, interaction.channel
                ),
                lang=lang,
                command_name="choose",
                channel_id=getattr(interaction.channel, "id", None),
            )
            if hint:
                content = f"{content}\n-# {hint}"
        except ImportError:
            pass
        await interaction.response.send_message(
            content,
            ephemeral=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )



    @app_commands.command(name="guess", description="Play a number guessing minigame!")
    @app_commands.allowed_installs(users=True, guilds=True)
    @app_commands.allowed_contexts(dms=True, private_channels=True, guilds=True)
    @app_commands.rename(max_val="max")
    async def guess(self, interaction: discord.Interaction, max_val: app_commands.Range[int, 2, 100000] = 100, attempts: app_commands.Range[int, 1, 100] = 7):
        lang = await resolve_locale(interaction)
        secret_number = random.randint(1, max_val)
        state = GuessGameState(self, interaction.user, secret_number, lang, max_val, attempts)

        view = template.message(
            title=get_string("games.guess.title", lang),
            message=get_string("games.guess.start_message", lang, max=max_val, attempts=attempts)
        )
        view.add_item(ui.ActionRow(GuessButton(state)))
        await interaction.response.send_message(view=view)


async def setup(bot: commands.Bot):
    await bot.add_cog(FunCommands(bot))
