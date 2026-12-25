import discord
from discord.ext import commands
from discord import app_commands, ui
import json
from ui_templates import template
import re
import traceback
from pathlib import Path
from datetime import timedelta
from discord.utils import utcnow
from locales import get_string, resolve_locale, get_localized
from rapidfuzz import fuzz

try:
    from pebble_utils import register_dashboard_button
except ImportError:
    def register_dashboard_button(button_cls):
        return button_cls

class DMMessageEditModal(ui.Modal):
    def __init__(self, cog, guild_id, lang):
        super().__init__(title=get_string("moderation.dm_modal.title", lang))
        self.cog = cog
        self.guild_id = guild_id
        self.lang = lang
        self.msg_input = ui.TextInput(
            label=get_string("moderation.dm_modal.label", lang),
            placeholder=get_string("moderation.dm_modal.placeholder", lang),
            style=discord.TextStyle.paragraph,
            min_length=0,
            max_length=500,
            required=False
        )
        self.add_item(self.msg_input)

    async def on_submit(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.manage_guild:
            return await interaction.response.send_message(get_string("errors.missing_permission", self.lang, permission="Manage Server"), ephemeral=True)

        settings = await self.cog.bot.server_settings.get_settings(self.guild_id)
        settings["moderation_dm_message"] = self.msg_input.value
        await self.cog.bot.server_settings.update_settings(self.guild_id, settings)
        await interaction.response.send_message(get_string("moderation.dm_modal.success", self.lang), ephemeral=True)

class ModerationSettingsView(ui.LayoutView):
    def __init__(self, cog, guild, user, page=0):
        super().__init__(timeout=None)
        self.cog = cog
        self.guild = guild
        self.user = user
        self.page = page
        self.files = []
        self.features = [
            {
                "id": "logging",
                "title_key": "moderation.features.logging.title",
                "desc_key": "moderation.features.logging.description",
                "btn_key": "moderation.features.logging.button",
                "emoji_key": "logging_clipboard"
            },
            {
                "id": "dm_message",
                "title_key": "moderation.features.dm_message.title",
                "desc_key": "moderation.features.dm_message.description",
                "btn_key": "moderation.features.dm_message.button",
                "emoji_key": "verification"
            }
        ]
        self.items_per_page = 5
        self.total_pages = (len(self.features) + self.items_per_page - 1) // self.items_per_page if self.features else 1

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        lang = await resolve_locale(interaction)
        if interaction.user.id != self.user.id:
            await interaction.response.send_message(get_string("errors.not_button_owner", lang), ephemeral=True)
            return False
        return True

    async def build(self):
        try:
            self.clear_items()
            self.files = []
            lang = await resolve_locale(self.user)
            
            is_community = "COMMUNITY" in self.guild.features
            is_boosted = self.guild.premium_tier > 0
            
            if is_community:
                if is_boosted:
                    title_emoji = self.cog.emojis.get("community_boosted", "")
                    title_key = "moderation.menu.title_community_boosted"
                else:
                    title_emoji = self.cog.emojis.get("community", "")
                    title_key = "moderation.menu.title_community"
            else:
                title_emoji = self.cog.emojis.get("discord_logo", "")
                title_key = "moderation.menu.title_standard"
                
            verif_emoji = self.cog.emojis.get("verification", "")
            
            guild_name = self.guild.name
            if len(guild_name) > 30:
                guild_name = guild_name[:27] + "..."
                
            header_text = get_string(title_key, lang, emoji=title_emoji, name=guild_name, verif=verif_emoji)
            
            container_children = [
                ui.TextDisplay(content=f"# {header_text}")
            ]
            
            start = self.page * self.items_per_page
            end = start + self.items_per_page
            page_features = self.features[start:end]
            
            for feat in page_features:
                btn = ui.Button(label=get_string(feat["btn_key"], lang), style=discord.ButtonStyle.blurple)
                
                async def btn_callback(interaction, fid=feat["id"]):
                    try:
                        lang_inner = await resolve_locale(interaction)
                        if not interaction.user.guild_permissions.manage_guild:
                            return await interaction.response.send_message(
                                get_string("errors.missing_permission", lang_inner, permission="Manage Server"),
                                ephemeral=True
                            )
                        
                        if fid == "logging":
                            from moderation_logs.ui import LoggingConfigView
                            view = LoggingConfigView(self.cog, self.guild, self.user)
                            await view.build()
                            return await interaction.response.send_message(view=view, ephemeral=True)
                        elif fid == "dm_message":
                            modal = DMMessageEditModal(self.cog, self.guild.id, lang_inner)
                            return await interaction.response.send_modal(modal)

                        await interaction.response.send_message(
                            get_string("moderation.features.config_coming_soon", lang_inner, feature=fid), 
                            ephemeral=True
                        )
                    except Exception as e:
                        lang_inner = await resolve_locale(interaction)
                        await interaction.response.send_message(
                            get_string("moderation.errors.generic", lang_inner, error=str(e)),
                            ephemeral=True
                        )

                btn.callback = btn_callback
                
                container_children.append(ui.Section(
                    ui.TextDisplay(content=get_string(feat["title_key"], lang)),
                    accessory=btn
                ))
                
                img_val = self.cog.emojis.get(feat["emoji_key"], "")
                if img_val.endswith(".png"):
                    base_path = Path(__file__).parent.parent
                    img_path = base_path / "moderation-icons" / img_val
                    if img_path.exists():
                        filename = f"thumb_{feat['id']}.png"
                        self.files.append(discord.File(str(img_path), filename=filename))
                        accessory = ui.Thumbnail(f"attachment://{filename}")
                    else:
                        accessory = ui.Button(label="?", style=discord.ButtonStyle.gray, disabled=True)
                elif img_val.startswith("<"):
                    accessory = ui.Button(emoji=img_val, style=discord.ButtonStyle.gray, disabled=True)
                else:
                    accessory = ui.Thumbnail(img_val) if img_val.startswith("http") else ui.Button(label="?", style=discord.ButtonStyle.gray, disabled=True)
                    
                container_children.append(ui.Section(
                    ui.TextDisplay(content=get_string(feat["desc_key"], lang)),
                    accessory=accessory
                ))

            container_children.append(ui.Separator(visible=True))
            
            prev_btn = ui.Button(label=get_string("moderation.menu.previous", lang), style=discord.ButtonStyle.gray, disabled=(self.page <= 0))
            next_btn = ui.Button(label=get_string("moderation.menu.next", lang), style=discord.ButtonStyle.gray, disabled=(self.page >= self.total_pages - 1))
            
            async def prev_callback(interaction):
                try:
                    self.page -= 1
                    await self.build()
                    await interaction.response.edit_message(view=self, attachments=self.files)
                except Exception as e:
                    lang_inner = await resolve_locale(interaction)
                    await interaction.response.send_message(
                        get_string("moderation.errors.generic", lang_inner, error=str(e)),
                        ephemeral=True
                    )
                
            async def next_callback(interaction):
                try:
                    self.page += 1
                    await self.build()
                    await interaction.response.edit_message(view=self, attachments=self.files)
                except Exception as e:
                    lang_inner = await resolve_locale(interaction)
                    await interaction.response.send_message(
                        get_string("moderation.errors.generic", lang_inner, error=str(e)),
                        ephemeral=True
                    )
                
            prev_btn.callback = prev_callback
            next_btn.callback = next_callback
            
            container_children.append(ui.ActionRow(prev_btn, next_btn))
            
            container = ui.Container(*container_children, accent_colour=discord.Colour.blue())
            self.add_item(container)
        except Exception as e:
            traceback.print_exc()

def ModerationSuccessView(cog, emoji, action_text_key, user, clean_reason, initiator, attempt=1, button_label=None, button_emoji=None, lang="en"):
    action_text = get_string(f"moderation.actions.{action_text_key}", lang)
    title = get_string("moderation.success.title", lang, emoji="", action_text=action_text).replace("#", "").strip()
    if attempt > 1:
        title += f" (Attempt {attempt})"

    message = get_string("moderation.success.description", lang, user_name=user.display_name, action_text=action_text, reason=clean_reason, initiator_name=initiator.display_name)
    if button_label:
        message += "\n\n" + get_string("moderation.success.reverse_tip", lang)

    is_error = "ban" in action_text_key or "kick" in action_text_key
    if is_error:
        view = template.error(title=title, message=message, image_url=user.display_avatar.url)
    else:
        view = template.success(title=title, message=message, image_url=user.display_avatar.url)

    if button_label:
        row = ui.ActionRow()
        btn = ui.Button(label=button_label, style=discord.ButtonStyle.gray, emoji=button_emoji)
        async def btn_callback(interaction):
            if button_label == "Unban":
                await cog.perform_unban(interaction, user, "Action reversed via button", edit=True)
            elif button_label == "Remove Timeout":
                await cog.perform_untimeout(interaction, user, "Action reversed via button", edit=True)
        btn.callback = btn_callback
        row.add_item(btn)
        view.add_item(row)

    async def interaction_check(interaction: discord.Interaction) -> bool:
        if interaction.user.id != initiator.id:
            await interaction.response.send_message(get_string("moderation.common.menu_not_for_you", lang), ephemeral=True)
            return False
        return True
    
    view.interaction_check = interaction_check
    return view

def ModerationErrorView(cog, emoji, action_type, user, error_msg, initiator, attempt=1, reason=None, extra_data=None, lang="en"):
    title = get_string("moderation.error.title", lang, emoji="").replace("#", "").strip()
    if attempt > 1:
        title += f" (Attempt {attempt})"

    action_type_text = get_string(f"moderation.actions.{action_type}", lang)
    message = get_string("moderation.error.description", lang, action_type=action_type_text, user_name=user.display_name, error_msg=error_msg)

    view = template.error(title=title, message=message)
    
    row = ui.ActionRow()
    
    retry_btn = ui.Button(label=get_string("moderation.error.retry", lang), style=discord.ButtonStyle.gray, emoji=cog.emojis.get(action_type))
    async def retry_callback(interaction):
        if action_type == "ban":
            await cog.perform_ban(interaction, user, reason, extra_data, attempt + 1, edit=True)
        elif action_type == "softban":
            await cog.perform_softban(interaction, user, reason, extra_data, attempt + 1, edit=True)
        elif action_type == "kick":
            await cog.perform_kick(interaction, user, reason, attempt + 1, edit=True)
        elif action_type == "timeout":
            await cog.perform_timeout(interaction, user, extra_data, reason, attempt + 1, edit=True)
        elif action_type == "unban":
            await cog.perform_unban(interaction, user, reason, attempt + 1, edit=True)
    retry_btn.callback = retry_callback
    row.add_item(retry_btn)

    if action_type != "ban":
        ban_btn = ui.Button(label=get_string("moderation.error.ban_instead", lang), style=discord.ButtonStyle.gray, emoji=cog.emojis.get("ban"))
        async def ban_callback(interaction):
            await cog.perform_ban(interaction, user, reason, "0", 1, edit=True)
        ban_btn.callback = ban_callback
        row.add_item(ban_btn)

    if action_type != "kick":
        kick_btn = ui.Button(label=get_string("moderation.error.kick_instead", lang), style=discord.ButtonStyle.gray, emoji=cog.emojis.get("kick"))
        async def kick_callback(interaction):
            await cog.perform_kick(interaction, user, reason, 1, edit=True)
        kick_btn.callback = kick_callback
        row.add_item(kick_btn)

    if action_type != "timeout":
        timeout_btn = ui.Button(label=get_string("moderation.error.timeout_instead", lang), style=discord.ButtonStyle.gray, emoji=cog.emojis.get("timeout"))
        async def timeout_callback(interaction):
            await cog.perform_timeout(interaction, user, 3600, reason, 1, edit=True)
        timeout_btn.callback = timeout_callback
        row.add_item(timeout_btn)

    view.add_item(row)

    async def interaction_check(interaction: discord.Interaction) -> bool:
        if interaction.user.id != initiator.id:
            await interaction.response.send_message(get_string("moderation.common.menu_not_for_you", lang), ephemeral=True)
            return False
        return True
    
    view.interaction_check = interaction_check
    return view

class Moderation(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.emojis = self._load_emojis()

    async def do_mod_response(self, interaction, view, edit=False):
        kwargs = {"view": view, "allowed_mentions": discord.AllowedMentions.none()}
        if edit:
            if isinstance(interaction, discord.Interaction) and interaction.type == discord.InteractionType.component:
                if not interaction.response.is_done():
                    await interaction.response.edit_message(**kwargs)
                else:
                    await interaction.edit_original_response(**kwargs)
            else:
                await interaction.edit_original_response(**kwargs)
        else:
            if isinstance(interaction, discord.Interaction) and not interaction.response.is_done():
                await interaction.response.defer(ephemeral=False)
            await interaction.followup.send(**kwargs)

    async def notify_user_moderation(self, interaction, user, action_type_key, reason, context_message=None):
        try:
            settings = await self.bot.server_settings.get_settings(interaction.guild.id)
            lang = settings.get("language", "en")
            custom_msg = settings.get("moderation_dm_message")

            action_type = get_string(f"moderation.actions.{action_type_key}", lang)
            server_name = interaction.guild.name
            moderator_name = interaction.user.display_name
            
            if action_type_key == "unbanned":
                title = get_string("moderation.dm.unban_title", lang, server_name=server_name)
            else:
                title = get_string("moderation.dm.title", lang, action_type=action_type, server_name=server_name)
            title = title.replace("#", "").strip()
                
            message = ""
            if action_type_key != "unbanned":
                # Fetch last 10 messages from user in this channel
                last_messages = []
                try:
                    async for msg in interaction.channel.history(limit=100):
                        if msg.author.id == user.id:
                            content = msg.clean_content
                            if len(content) > 100: content = content[:97] + "..."
                            last_messages.append(f"[`{msg.created_at.strftime('%H:%M')}`] {content}")
                        if len(last_messages) >= 10:
                            break
                except:
                    pass

                if context_message:
                    ctx_content = context_message.clean_content
                    if len(ctx_content) > 100: ctx_content = ctx_content[:97] + "..."
                    message += get_string("moderation.dm.context_title", lang, action_type=action_type) + f"\n> {ctx_content}\n\n"

                if last_messages:
                    history_text = get_string("moderation.dm.history_title", lang) + "\n" + "\n".join(reversed(last_messages))
                    message += history_text + "\n\n"

            details_text = get_string("moderation.dm.details", lang, reason=(reason or "No reason provided"), moderator_name=moderator_name)
            if custom_msg:
                details_text += f"\n\n{custom_msg}"
            message += details_text

            is_error = action_type_key in ["kicked", "banned", "softbanned"]
            if is_error:
                view = template.error(title=title, message=message, image_url=interaction.guild.icon.url if interaction.guild.icon else interaction.user.display_avatar.url)
            else:
                view = template.success(title=title, message=message, image_url=interaction.guild.icon.url if interaction.guild.icon else interaction.user.display_avatar.url)

            return await user.send(view=view)
        except Exception as e:
            # We don't care if DM fails
            return None

    def _load_emojis(self):
        base_path = Path(__file__).parent.parent
        emoji_path = base_path / "moderation-icons" / "emojis.json"
        try:
            with open(emoji_path, "r") as f:
                return json.load(f)
        except Exception as e:
            print(f"[Moderation Log] Error loading emojis: {e}")
            return {}

    def sanitize(self, text, lang="en"):
        if not text:
            return get_string("moderation.common.no_reason", lang)
        text = text.replace("\n", " ").replace("\r", "")
        return re.sub(r"([_*~\\`|])", r"\\\1", text)

    moderation_group = app_commands.Group(
        name="moderation", 
        description="Moderation related commands",
        default_permissions=discord.Permissions(moderate_members=True)
    )

    @moderation_group.command(name="settings", description="Open the moderation settings menu")
    @app_commands.default_permissions(administrator=True)
    async def moderation_settings(self, interaction: discord.Interaction):
        try:
            settings = await self.bot.server_settings.get_settings(interaction.guild.id)
            lang = settings.get("language", "en")
            
            is_enabled = True
            perms_obj = settings.get("permissions", {})
            if "moderation.settings_permissions" in perms_obj:
                is_enabled = perms_obj["moderation.settings_permissions"].get("enabled", True)
            elif "moderation.settings_enabled" in settings:
                is_enabled = settings["moderation.settings_enabled"]
                
            if not is_enabled:
                return await interaction.response.send_message(
                    get_string("errors.command_disabled", lang), 
                    ephemeral=True
                )

            if not interaction.user.guild_permissions.manage_guild:
                return await interaction.response.send_message(
                    get_string("errors.missing_permission", lang, permission="Manage Server"),
                    ephemeral=True
                )

            view = ModerationSettingsView(self, interaction.guild, interaction.user)
            await view.build()
            await interaction.response.send_message(view=view, ephemeral=True, files=view.files)
        except Exception as e:
            lang_inner = await resolve_locale(interaction)
            await interaction.response.send_message(
                get_string("moderation.errors.generic", lang_inner, error=str(e)),
                ephemeral=True
            )

    async def check_hierarchy(self, interaction, user, action_name):
        if not interaction.guild: return False, get_string("moderation.common.guild_only", lang), user
        
        # Fallback resolution if PrefixBridge failed to resolve a string
        if isinstance(user, str):
            try:
                import re
                uid_match = re.search(r'(\d{17,20})', user)
                if uid_match:
                    uid = int(uid_match.group(1))
                    try:
                        resolved = await interaction.guild.fetch_member(uid)
                    except:
                        resolved = interaction.guild.get_member(uid) or self.bot.get_user(uid)
                    if resolved:
                        user = resolved
            except: pass

        if isinstance(user, str):
            return False, f"Could not find user '{user}'. Please mention them or use their ID.", user

        # Resolve User to Member if they are in the guild
        if not isinstance(user, discord.Member) and hasattr(user, "id"):
            try:
                resolved_member = await interaction.guild.fetch_member(user.id)
                if resolved_member:
                    user = resolved_member
            except:
                resolved_member = interaction.guild.get_member(user.id)
                if resolved_member:
                    user = resolved_member

        # Check if user can be moderated in kick/timeout/untimeout/softban (must be a guild member)
        if action_name in ["kick", "timeout", "untimeout", "softban"] and not isinstance(user, discord.Member):
            return False, f"That user is not a member of this server, so you cannot {action_name} them.", user

        # Check if already banned for ban/softban
        if action_name in ["ban", "softban"]:
            try:
                ban_entry = await interaction.guild.fetch_ban(user)
                if ban_entry:
                    return False, "That user is already banned from this server.", user
            except discord.NotFound:
                pass
            except Exception:
                pass

        if user.id == interaction.user.id: return False, f"You cannot {action_name} yourself.", user
        if user.id == self.bot.user.id: return False, f"I can't {action_name} myself!", user
        if user.id == interaction.guild.owner_id: return False, f"You cannot {action_name} the server owner.", user
        
        if hasattr(user, "top_role"):
            if user.top_role >= interaction.user.top_role and interaction.user.id != interaction.guild.owner_id:
                return False, "Your highest role is not above the target user's, so you cannot moderate them.", user
            if user.top_role >= interaction.guild.me.top_role:
                return False, "The target user's highest role is equal to or higher than mine, so I cannot moderate them.", user
        
        return True, None, user

    @moderation_group.command(name="ban", description="Ban a user from the server")
    @app_commands.default_permissions(ban_members=True)
    @app_commands.describe(user="The user to ban", reason="Reason for the ban", delete_messages="How much of their message history to delete")
    @app_commands.choices(delete_messages=[
        app_commands.Choice(name="Don't delete any", value="0"),
        app_commands.Choice(name="Previous Hour", value="3600"),
        app_commands.Choice(name="Previous 6 hours", value="21600"),
        app_commands.Choice(name="Previous 12 hours", value="43200"),
        app_commands.Choice(name="Previous 24 hours", value="86400"),
        app_commands.Choice(name="Previous 3 days", value="259200"),
        app_commands.Choice(name="Previous 7 days", value="604800"),
    ])
    async def ban(self, interaction: discord.Interaction, user: discord.Member, reason: str = None, delete_messages: str = "0"):
        settings = await self.bot.server_settings.get_settings(interaction.guild.id)
        if not settings.get("ban_enabled", True):
            return await interaction.response.send_message(get_string("errors.command_disabled", settings.get("language", "en")), ephemeral=True)
        await self.perform_ban(interaction, user, reason, delete_messages)

    def _get_audit_reason(self, interaction, reason):
        suffix = f" | By {interaction.user.name}"
        max_reason_len = 512 - len(suffix)
        
        clean_reason = (reason or "No reason provided").replace("\n", " ").replace("\r", "")
        if len(clean_reason) > max_reason_len:
            clean_reason = clean_reason[:max_reason_len - 3] + "..."
            
        return f"{clean_reason}{suffix}"

    async def perform_ban(self, interaction, user, reason, delete_messages="0", attempt=1, edit=False):
        if not edit: await interaction.response.defer(ephemeral=False)
        
        lang = await resolve_locale(interaction)
        allowed, error, resolved_user = await self.check_hierarchy(interaction, user, "ban")
        if not allowed: return await self.send_mod_error(interaction, "ban", user, error, attempt, reason, delete_messages, edit, lang=lang)
        user = resolved_user
        
        if not interaction.user.guild_permissions.ban_members:
            return await self.send_mod_error(interaction, "ban", user, get_string("moderation.common.no_perm_ban", lang), attempt, reason, delete_messages, edit, lang=lang)

        if not interaction.guild.me.guild_permissions.ban_members:
            return await self.send_mod_error(interaction, "ban", user, get_string("moderation.common.bot_no_perms", lang), attempt, reason, delete_messages, edit, lang=lang)

        try:
            ctx_msg = getattr(interaction, "message_ref", None)
            dm_msg = await self.notify_user_moderation(interaction, user, "banned", reason, context_message=ctx_msg)

            try:
                audit_reason = self._get_audit_reason(interaction, reason)
                await interaction.guild.ban(user, reason=audit_reason, delete_message_seconds=int(delete_messages))
                view = ModerationSuccessView(self, self.emojis.get('ban', ''), "banned", user, self.sanitize(reason, lang=lang), interaction.user, attempt, "Unban", self.emojis.get('unban'), lang=lang)
                await self.do_mod_response(interaction, view, edit)
            except Exception as e:
                if dm_msg:
                    try:
                        await dm_msg.delete()
                    except:
                        pass
                raise e
        except (discord.Forbidden, discord.HTTPException) as e:
            await self.send_mod_error(interaction, "ban", user, str(e), attempt, reason, delete_messages, edit, lang=lang)

    @moderation_group.command(name="softban", description="Ban and instantly unban a user to clear their messages")
    @app_commands.default_permissions(ban_members=True)
    @app_commands.describe(user="The user to softban", reason="Reason for the softban", delete_messages="How much of their message history to delete")
    @app_commands.choices(delete_messages=[
        app_commands.Choice(name="Previous 24 hours", value="86400"),
        app_commands.Choice(name="Previous 7 days", value="604800"),
    ])
    async def softban(self, interaction: discord.Interaction, user: discord.Member, reason: str = None, delete_messages: str = "86400"):
        settings = await self.bot.server_settings.get_settings(interaction.guild.id)
        if not settings.get("softban_enabled", True):
            return await interaction.response.send_message(get_string("errors.command_disabled", settings.get("language", "en")), ephemeral=True)
        await self.perform_softban(interaction, user, reason, delete_messages)

    async def perform_softban(self, interaction, user, reason, delete_messages="86400", attempt=1, edit=False):
        if not edit: await interaction.response.defer(ephemeral=False)
        
        lang = await resolve_locale(interaction)
        allowed, error, resolved_user = await self.check_hierarchy(interaction, user, "softban")
        if not allowed: return await self.send_mod_error(interaction, "softban", user, error, attempt, reason, delete_messages, edit, lang=lang)
        user = resolved_user
        
        if not interaction.user.guild_permissions.ban_members:
            return await self.send_mod_error(interaction, "softban", user, get_string("moderation.common.no_perm_ban", lang), attempt, reason, delete_messages, edit, lang=lang)

        if not interaction.guild.me.guild_permissions.ban_members:
            return await self.send_mod_error(interaction, "softban", user, get_string("moderation.common.bot_no_perms", lang), attempt, reason, delete_messages, edit, lang=lang)

        try:
            ctx_msg = getattr(interaction, "message_ref", None)
            dm_msg = await self.notify_user_moderation(interaction, user, "softbanned", reason, context_message=ctx_msg)

            try:
                audit_reason = self._get_audit_reason(interaction, reason)
                # Ban
                await interaction.guild.ban(user, reason=f"[SOFTBAN] {audit_reason}", delete_message_seconds=int(delete_messages))
                # Unban
                await interaction.guild.unban(user, reason=f"[SOFTBAN] Completed")
                
                view = ModerationSuccessView(self, self.emojis.get('ban', ''), "softbanned", user, self.sanitize(reason, lang=lang), interaction.user, attempt, lang=lang)
                await self.do_mod_response(interaction, view, edit)
                
                # Log softban specifically
                try:
                    from moderation_logs.handlers.base import send_log_message
                    await send_log_message(self.bot, interaction.guild.id, "softban", f"Member softbanned: {user.mention} (`{user.id}`)\nReason: **{reason or 'No reason provided'}**", accessory_img=user.display_avatar.url, action_by=interaction.user)
                except Exception as log_err:
                    print(f"[Moderation] Error logging softban: {log_err}")
            except Exception as e:
                if dm_msg:
                    try:
                        await dm_msg.delete()
                    except:
                        pass
                raise e
        except (discord.Forbidden, discord.HTTPException) as e:
            await self.send_mod_error(interaction, "softban", user, str(e), attempt, reason, delete_messages, edit, lang=lang)

    @moderation_group.command(name="unban", description="Unban a user from the server")
    @app_commands.default_permissions(ban_members=True)
    @app_commands.describe(username="The user to unban (autocomplete)", reason="Reason for the unban")
    async def unban(self, interaction: discord.Interaction, username: str, reason: str = None):
        settings = await self.bot.server_settings.get_settings(interaction.guild.id)
        if not settings.get("unban_enabled", True):
            return await interaction.response.send_message(get_string("errors.command_disabled", settings.get("language", "en")), ephemeral=True)
        try:
            user_id = int(username)
            user = await self.bot.fetch_user(user_id)
        except ValueError:
            # Not an ID, try to find in bans
            bans = [entry async for entry in interaction.guild.bans()]
            choices = [(entry.user, fuzz.WRatio(username, entry.user.name)) for entry in bans]
            choices += [(entry.user, fuzz.WRatio(username, str(entry.user.id))) for entry in bans]
            
            if not choices:
                return await interaction.response.send_message(get_string("moderation.common.no_banned_users", settings.get("language", "en")), ephemeral=True)
            
            best_match, score = max(choices, key=lambda x: x[1])
            if score < 50:
                return await interaction.response.send_message(get_string("moderation.common.banned_user_not_found", settings.get("language", "en")), ephemeral=True)
            user = best_match

        await self.perform_unban(interaction, user, reason)

    @unban.autocomplete("username")
    async def unban_autocomplete(self, interaction: discord.Interaction, current: str):
        bans = [entry async for entry in interaction.guild.bans()]
        choices = []
        for entry in bans:
            choices.append((entry.user, fuzz.WRatio(current, entry.user.name)))
            choices.append((entry.user, fuzz.WRatio(current, str(entry.user.id))))
        
        # Sort and take top 25
        choices.sort(key=lambda x: x[1], reverse=True)
        seen = set()
        final_choices = []
        for user, score in choices:
            if user.id not in seen:
                final_choices.append(app_commands.Choice(name=f"{user.name} ({user.id})", value=str(user.id)))
                seen.add(user.id)
            if len(final_choices) >= 25: break
            
        return final_choices

    async def perform_unban(self, interaction, user, reason, attempt=1, edit=False):
        if not edit: await interaction.response.defer(ephemeral=False)

        lang = await resolve_locale(interaction)
        if not interaction.guild: return await self.send_mod_error(interaction, "unban", user, get_string("moderation.common.guild_only", lang), attempt, reason, edit=edit, lang=lang)
        
        if not interaction.user.guild_permissions.ban_members:
            return await self.send_mod_error(interaction, "unban", user, get_string("moderation.common.no_perm_ban", lang), attempt, reason, edit=edit, lang=lang)

        if not interaction.guild.me.guild_permissions.ban_members:
            return await self.send_mod_error(interaction, "unban", user, get_string("moderation.common.bot_no_perms", lang), attempt, reason, edit=edit, lang=lang)

        try:
            ctx_msg = getattr(interaction, "message_ref", None)
            dm_msg = await self.notify_user_moderation(interaction, user, "unbanned", reason, context_message=ctx_msg)

            try:
                audit_reason = self._get_audit_reason(interaction, reason)
                await interaction.guild.unban(user, reason=audit_reason)
                view = ModerationSuccessView(self, self.emojis.get('unban', ''), "unbanned", user, self.sanitize(reason, lang=lang), interaction.user, attempt, lang=lang)
                await self.do_mod_response(interaction, view, edit)
            except Exception as e:
                if dm_msg:
                    try:
                        await dm_msg.delete()
                    except:
                        pass
                raise e
        except discord.NotFound:
            await self.send_mod_error(interaction, "unban", user, get_string("moderation.common.user_not_banned", lang), attempt, reason, edit=edit, lang=lang)
        except (discord.Forbidden, discord.HTTPException) as e:
            await self.send_mod_error(interaction, "unban", user, str(e), attempt, reason, edit=edit, lang=lang)

    @moderation_group.command(name="kick", description="Kick a user from the server")
    @app_commands.default_permissions(kick_members=True)
    @app_commands.describe(user="The user to kick", reason="Reason for the kick")
    async def kick(self, interaction: discord.Interaction, user: discord.Member, reason: str = None):
        settings = await self.bot.server_settings.get_settings(interaction.guild.id)
        if not settings.get("kick_enabled", True):
            return await interaction.response.send_message(get_string("errors.command_disabled", settings.get("language", "en")), ephemeral=True)
        await self.perform_kick(interaction, user, reason)

    async def perform_kick(self, interaction, user, reason, attempt=1, edit=False):
        if not edit: await interaction.response.defer(ephemeral=False)
        
        lang = await resolve_locale(interaction)
        allowed, error, resolved_user = await self.check_hierarchy(interaction, user, "kick")
        if not allowed: return await self.send_mod_error(interaction, "kick", user, error, attempt, reason, edit=edit, lang=lang)
        user = resolved_user
        
        if not interaction.user.guild_permissions.kick_members:
            return await self.send_mod_error(interaction, "kick", user, get_string("moderation.common.no_perm_kick", lang), attempt, reason, edit=edit, lang=lang)

        if not interaction.guild.me.guild_permissions.kick_members:
            return await self.send_mod_error(interaction, "kick", user, get_string("moderation.common.bot_no_perms", lang), attempt, reason, edit=edit, lang=lang)

        try:
            ctx_msg = getattr(interaction, "message_ref", None)
            dm_msg = await self.notify_user_moderation(interaction, user, "kicked", reason, context_message=ctx_msg)

            try:
                audit_reason = self._get_audit_reason(interaction, reason)
                await interaction.guild.kick(user, reason=audit_reason)
                view = ModerationSuccessView(self, self.emojis.get('kick', ''), "kicked", user, self.sanitize(reason, lang=lang), interaction.user, attempt, lang=lang)
                await self.do_mod_response(interaction, view, edit)
            except Exception as e:
                if dm_msg:
                    try:
                        await dm_msg.delete()
                    except:
                        pass
                raise e
        except (discord.Forbidden, discord.HTTPException) as e:
            await self.send_mod_error(interaction, "kick", user, str(e), attempt, reason, edit=edit, lang=lang)

    @moderation_group.command(name="timeout", description="Timeout a user in the server")
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.describe(user="The user to timeout", duration="Duration of the timeout", reason="Reason for the timeout")
    @app_commands.choices(duration=[
        app_commands.Choice(name="60 seconds", value=60),
        app_commands.Choice(name="5 minutes", value=300),
        app_commands.Choice(name="10 minutes", value=600),
        app_commands.Choice(name="1 hour", value=3600),
        app_commands.Choice(name="1 day", value=86400),
        app_commands.Choice(name="1 week", value=604800),
    ])
    async def timeout(self, interaction: discord.Interaction, user: discord.Member, duration: int, reason: str = None):
        settings = await self.bot.server_settings.get_settings(interaction.guild.id)
        if not settings.get("timeout_enabled", True):
            return await interaction.response.send_message(get_string("errors.command_disabled", settings.get("language", "en")), ephemeral=True)
        await self.perform_timeout(interaction, user, duration, reason)

    async def perform_timeout(self, interaction, user, duration=3600, reason=None, attempt=1, edit=False):
        if not edit: await interaction.response.defer(ephemeral=False)
        
        lang = await resolve_locale(interaction)
        allowed, error, resolved_user = await self.check_hierarchy(interaction, user, "timeout")
        if not allowed: return await self.send_mod_error(interaction, "timeout", user, error, attempt, reason, duration, edit, lang=lang)
        user = resolved_user
        
        if not interaction.user.guild_permissions.moderate_members:
            return await self.send_mod_error(interaction, "timeout", user, get_string("moderation.common.no_perm_timeout", lang), attempt, reason, duration, edit, lang=lang)

        if not interaction.guild.me.guild_permissions.moderate_members:
            return await self.send_mod_error(interaction, "timeout", user, get_string("moderation.common.bot_no_perms", lang), attempt, reason, duration, edit, lang=lang)

        try:
            audit_reason = self._get_audit_reason(interaction, reason)
            until = utcnow() + timedelta(seconds=duration)
            await user.timeout(until, reason=audit_reason)
            view = ModerationSuccessView(self, self.emojis.get('timeout', ''), "timed_out", user, self.sanitize(reason, lang=lang), interaction.user, attempt, "Remove Timeout", self.emojis.get('timeout'), lang=lang)
            await self.do_mod_response(interaction, view, edit)
        except (discord.Forbidden, discord.HTTPException) as e:
            await self.send_mod_error(interaction, "timeout", user, str(e), attempt, reason, duration, edit, lang=lang)

    @moderation_group.command(name="untimeout", description="Remove timeout from a user")
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.describe(user="The user to untimeout", reason="Reason for removing timeout")
    async def untimeout(self, interaction: discord.Interaction, user: discord.Member, reason: str = None):
        settings = await self.bot.server_settings.get_settings(interaction.guild.id)
        if not settings.get("untimeout_enabled", True):
            return await interaction.response.send_message(get_string("errors.command_disabled", settings.get("language", "en")), ephemeral=True)
        await self.perform_untimeout(interaction, user, reason)

    async def perform_untimeout(self, interaction, user, reason, attempt=1, edit=False):
        if not edit: await interaction.response.defer(ephemeral=False)

        lang = await resolve_locale(interaction)
        if not interaction.guild: return await self.send_mod_error(interaction, "untimeout", user, get_string("moderation.common.guild_only", lang), attempt, reason, edit=edit, lang=lang)
        
        allowed, error, resolved_user = await self.check_hierarchy(interaction, user, "untimeout")
        if not allowed: return await self.send_mod_error(interaction, "untimeout", user, error, attempt, reason, edit=edit, lang=lang)
        user = resolved_user

        if not interaction.user.guild_permissions.moderate_members:
            return await self.send_mod_error(interaction, "untimeout", user, get_string("moderation.common.no_perm_timeout", lang), attempt, reason, edit=edit, lang=lang)

        if not interaction.guild.me.guild_permissions.moderate_members:
            return await self.send_mod_error(interaction, "untimeout", user, get_string("moderation.common.bot_no_perms", lang), attempt, reason, edit=edit, lang=lang)

        try:
            audit_reason = self._get_audit_reason(interaction, reason)
            await user.timeout(None, reason=audit_reason)
            view = ModerationSuccessView(self, self.emojis.get('timeout', ''), "un_timed_out", user, self.sanitize(reason, lang=lang), interaction.user, attempt, lang=lang)
            await self.do_mod_response(interaction, view, edit)
        except (discord.Forbidden, discord.HTTPException) as e:
            await self.send_mod_error(interaction, "untimeout", user, str(e), attempt, reason, edit=edit, lang=lang)

    async def send_mod_error(self, interaction, action_type, user, error_msg, attempt, reason, extra_data=None, edit=False, lang="en"):
        view = ModerationErrorView(self, self.emojis.get('error', ''), action_type, user, error_msg, interaction.user, attempt, reason, extra_data, lang=lang)
        await self.do_mod_response(interaction, view, edit)

class ModerationDashboardView(ui.LayoutView):
    """Components V2 dashboard panel for server moderation settings."""

    TOGGLES = (
        ("ban_enabled", "moderation.dashboard.toggle_ban"),
        ("softban_enabled", "moderation.dashboard.toggle_softban"),
        ("unban_enabled", "moderation.dashboard.toggle_unban"),
        ("kick_enabled", "moderation.dashboard.toggle_kick"),
        ("timeout_enabled", "moderation.dashboard.toggle_timeout"),
        ("untimeout_enabled", "moderation.dashboard.toggle_untimeout"),
    )

    def __init__(self, bot: commands.Bot, server_settings, guild: discord.Guild, user):
        super().__init__(timeout=300)
        self.bot = bot
        self.server_settings = server_settings
        self.guild = guild
        self.user = user

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        lang = await resolve_locale(interaction.user)
        if interaction.user.id != self.user.id:
            await interaction.response.send_message(
                get_string("moderation.dashboard.menu_not_for_you", lang),
                ephemeral=True,
            )
            return False
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message(
                get_string("moderation.dashboard.no_permission", lang),
                ephemeral=True,
            )
            return False
        return True

    async def _toggle(self, interaction: discord.Interaction, key: str):
        settings = await self.server_settings.get_settings(self.guild.id)
        settings[key] = not bool(settings.get(key, True))
        await self.server_settings.update_settings(self.guild.id, settings)
        await self.build()
        await interaction.response.edit_message(view=self)

    async def build(self):
        self.clear_items()
        settings = await self.server_settings.get_settings(self.guild.id)
        lang = settings.get("language", "en")
        on_txt = get_string("moderation.dashboard.state_enabled", lang)
        off_txt = get_string("moderation.dashboard.state_disabled", lang)
        dm_raw = (settings.get("moderation_dm_message") or "").strip()
        dm_display = dm_raw[:80] if dm_raw else get_string("moderation.dashboard.dm_not_set", lang)

        overview = get_string(
            "moderation.dashboard.overview",
            lang,
            ban=on_txt if settings.get("ban_enabled", True) else off_txt,
            softban=on_txt if settings.get("softban_enabled", True) else off_txt,
            unban=on_txt if settings.get("unban_enabled", True) else off_txt,
            kick=on_txt if settings.get("kick_enabled", True) else off_txt,
            timeout=on_txt if settings.get("timeout_enabled", True) else off_txt,
            untimeout=on_txt if settings.get("untimeout_enabled", True) else off_txt,
            dm_message=dm_display,
        )

        row1 = ui.ActionRow()
        row2 = ui.ActionRow()
        for idx, (key, label_key) in enumerate(self.TOGGLES):
            enabled = bool(settings.get(key, True))
            btn = ui.Button(
                label=get_string(label_key, lang),
                style=discord.ButtonStyle.success if enabled else discord.ButtonStyle.secondary,
                custom_id=f"mod_dash_toggle_{key}",
            )
            btn.callback = lambda i, k=key: self._toggle(i, k)
            (row1 if idx < 3 else row2).add_item(btn)

        container = ui.Container(
            ui.TextDisplay(content=f"## {get_string('moderation.dashboard.title', lang)}"),
            ui.Separator(),
            ui.TextDisplay(content=overview),
            ui.Separator(),
            row1,
            row2,
            ui.TextDisplay(content=f"-# {get_string('moderation.dashboard.footer', lang)}"),
            accent_colour=discord.Color.from_str("#2b2d31"),
        )
        self.add_item(container)


class ModerationDashButton(ui.Button):
    """Dashboard entry button for server moderation settings."""

    def __init__(self, bot_instance: commands.Bot, server_settings, lang: str = "en"):
        super().__init__(
            label=get_string("moderation.dashboard.button_label", lang),
            style=discord.ButtonStyle.secondary,
            custom_id="moderation_dash_main",
        )
        self.bot = bot_instance
        self.server_settings = server_settings
        self.lang = lang

    async def callback(self, interaction: discord.Interaction):
        lang = await resolve_locale(interaction.user)
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message(
                get_string("moderation.dashboard.no_permission", lang),
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        view = ModerationDashboardView(self.bot, self.server_settings, interaction.guild, interaction.user)
        await view.build()
        await interaction.followup.send(view=view, ephemeral=True)


register_dashboard_button(ModerationDashButton)


async def setup(bot):
    await bot.add_cog(Moderation(bot))


def _register_moderation_settings():
    try:
        from core.settings_registry import register_setting
    except ImportError:
        return

    register_setting(
        key="moderation_dm_message",
        description="Custom message appended to DMs sent to users on moderation actions (ban, kick, timeout).",
        value_type="str",
        default="",
        max_length=500,
        category="moderation",
        source="moderation",
    )
    for key, desc in (
        ("ban_enabled", "Enable or disable the /moderation ban command."),
        ("softban_enabled", "Enable or disable the /moderation softban command."),
        ("unban_enabled", "Enable or disable the /moderation unban command."),
        ("kick_enabled", "Enable or disable the /moderation kick command."),
        ("timeout_enabled", "Enable or disable the /moderation timeout command."),
        ("untimeout_enabled", "Enable or disable the /moderation untimeout command."),
    ):
        register_setting(
            key=key,
            description=desc,
            value_type="bool",
            default=True,
            category="moderation",
            source="moderation",
        )


_register_moderation_settings()
