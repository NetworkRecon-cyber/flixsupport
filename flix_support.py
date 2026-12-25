"""Flix Support - Discord ticket bot (discord.py 2.4+)."""

import asyncio
import html
import io
import json
import logging
import os
import re
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

import discord
import pymysql
from discord import app_commands

BOT_TITLE = "Flix Support"
COLOR = discord.Color.blurple()
DATA_DIR = Path(os.getenv("DATA_DIR") or os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or ".")
DATA_FILE = DATA_DIR / "flix_data.json"

LOGO = Path(__file__).with_name("logo.png")

log = logging.getLogger("flix")


def brand(embed: discord.Embed) -> dict:
    """Put the logo on an embed; returns the extra kwargs for send()."""
    if not LOGO.exists():
        return {}
    embed.set_thumbnail(url="attachment://logo.png")
    return {"file": discord.File(LOGO, "logo.png")}


# ---------------------------------------------------------------- storage

def mysql_settings() -> dict | None:
    url = os.getenv("MYSQL_URL", "").strip()
    if url:
        u = urlsplit(url)
        return {"host": u.hostname, "port": u.port or 3306, "user": unquote(u.username or ""),
                "password": unquote(u.password or ""), "database": u.path.lstrip("/")}
    if os.getenv("MYSQLHOST"):
        return {"host": os.environ["MYSQLHOST"], "port": int(os.getenv("MYSQLPORT", "3306")),
                "user": os.getenv("MYSQLUSER", "root"), "password": os.getenv("MYSQLPASSWORD", ""),
                "database": os.getenv("MYSQLDATABASE", "railway")}
    return None


MYSQL = mysql_settings()


def query(sql: str, args: tuple = ()):
    """Run one statement on a fresh connection and return the first row."""
    conn = pymysql.connect(**MYSQL, autocommit=True, charset="utf8mb4", connect_timeout=5,
                           read_timeout=10, write_timeout=10)
    try:
        with conn.cursor() as cur:
            cur.execute(sql, args)
            return cur.fetchone()
    finally:
        conn.close()


def load_file() -> dict:
    if DATA_FILE.exists():
        return json.loads(DATA_FILE.read_text(encoding="utf-8"))
    return {}


def load_data() -> dict:
    if not MYSQL:
        return load_file()
    query("CREATE TABLE IF NOT EXISTS flix_data (id TINYINT PRIMARY KEY, data LONGTEXT NOT NULL) "
          "CHARACTER SET utf8mb4")
    row = query("SELECT data FROM flix_data WHERE id = 1")
    # An empty database picks up whatever the old JSON file held.
    return json.loads(row[0]) if row else load_file()


try:
    DATA = load_data()
except pymysql.MySQLError as e:
    # Stop here: starting with empty data would overwrite the saved settings.
    sys.exit(f"Couldn't connect to MySQL: {e}")


def save_data() -> None:
    if MYSQL:
        text = json.dumps(DATA)
        query("INSERT INTO flix_data (id, data) VALUES (1, %s) ON DUPLICATE KEY UPDATE data = %s", (text, text))
        return
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = DATA_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(DATA, indent=2), encoding="utf-8")
    tmp.replace(DATA_FILE)


def guild_cfg(guild_id: int) -> dict:
    cfg = DATA.setdefault(str(guild_id), {})
    cfg.setdefault("panels", {})
    cfg.setdefault("tickets", {})
    cfg.setdefault("next_panel", 1)
    for panel in cfg["panels"].values():
        panel.setdefault("roles", [])
        panel.setdefault("transcripts", None)
    return cfg


def is_staff(member: discord.Member, pid: str) -> bool:
    """Staff for one panel only."""
    if member.guild_permissions.manage_guild:
        return True
    panel = guild_cfg(member.guild.id)["panels"].get(pid)
    roles = set(panel["roles"]) if panel else set()
    return any(r.id in roles for r in member.roles)


def channel_name(ticket_name: str, username: str) -> str:
    raw = f"{ticket_name}-{username}".lower().replace(" ", "-")
    return re.sub(r"[^\w-]", "", raw)[:100] or "ticket"


async def reply(interaction: discord.Interaction, text: str) -> None:
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True)
    else:
        await interaction.response.send_message(text, ephemeral=True)


# ---------------------------------------------------------------- open

open_locks: dict[tuple[int, int], asyncio.Lock] = {}


class OpenButton(discord.ui.DynamicItem[discord.ui.Button], template=r"flix:open:(?P<pid>\d+)"):
    def __init__(self, pid: str, label: str = "Open Ticket"):
        super().__init__(discord.ui.Button(
            label=label, emoji="🎫",
            style=discord.ButtonStyle.primary, custom_id=f"flix:open:{pid}",
        ))
        self.pid = pid

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["pid"], item.label)

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        lock = open_locks.setdefault((interaction.guild_id, interaction.user.id), asyncio.Lock())
        async with lock:
            await open_ticket(interaction, self.pid)


async def open_ticket(interaction: discord.Interaction, pid: str) -> None:
    guild, user = interaction.guild, interaction.user
    cfg = guild_cfg(guild.id)
    panel = cfg["panels"].get(pid)
    if not panel:
        return await reply(interaction, "This panel no longer exists.")

    for cid, t in list(cfg["tickets"].items()):
        if t["opener"] == user.id and t["panel"] == pid:
            if guild.get_channel(int(cid)):
                return await reply(interaction, f"You already have a ticket open: <#{cid}>")
            del cfg["tickets"][cid]  # channel was deleted by hand

    category = guild.get_channel(panel["category"])
    if not isinstance(category, discord.CategoryChannel):
        return await reply(interaction, "The ticket category is missing. Please tell an admin.")

    allow = discord.PermissionOverwrite(
        view_channel=True, send_messages=True, read_message_history=True,
        attach_files=True, embed_links=True,
    )
    staff_roles = [r for r in (guild.get_role(i) for i in panel["roles"]) if r]
    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        user: allow,
        guild.me: allow,
        **{role: allow for role in staff_roles},
    }

    try:
        channel = await guild.create_text_channel(
            channel_name(panel["name"], user.name),
            category=category, overwrites=overwrites,
            reason=f"Ticket opened by {user}",
        )
    except discord.HTTPException as e:
        log.warning("Ticket create failed: %s", e)
        return await reply(interaction, "Couldn't create the ticket. Check my permissions and that the category isn't full.")

    cfg["tickets"][str(channel.id)] = {"panel": pid, "opener": user.id, "claimer": None}
    save_data()

    embed = discord.Embed(
        title=BOT_TITLE,
        description=f"{user.mention}, describe your issue and staff will be with you shortly.",
        color=COLOR,
    )
    embed.add_field(name="Claimed by", value="Unclaimed")
    await channel.send(
        content=" ".join([user.mention, *(r.mention for r in staff_roles)]),
        embed=embed, view=TicketView(), **brand(embed),
        allowed_mentions=discord.AllowedMentions(users=True, roles=True),
    )
    await reply(interaction, f"Ticket created: {channel.mention}")


class TicketMenu(discord.ui.DynamicItem[discord.ui.Select], template=r"flix:menu"):
    def __init__(self, options: list[discord.SelectOption]):
        super().__init__(discord.ui.Select(
            placeholder="Select a ticket type...", options=options, custom_id="flix:menu",
        ))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(item.options)

    async def callback(self, interaction: discord.Interaction):
        pid = self.item.values[0]
        await interaction.response.defer(ephemeral=True, thinking=True)
        lock = open_locks.setdefault((interaction.guild_id, interaction.user.id), asyncio.Lock())
        async with lock:
            await open_ticket(interaction, pid)

        # Redraw the menu so the same option can be picked again.
        for option in self.item.options:
            option.default = False
        view = discord.ui.View(timeout=None)
        view.add_item(TicketMenu(self.item.options))
        try:
            await interaction.message.edit(view=view)
        except discord.HTTPException:
            pass


# ---------------------------------------------------------------- claim / close

class TicketView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Claim", emoji="🙋", style=discord.ButtonStyle.success, custom_id="flix:claim")
    async def claim(self, interaction: discord.Interaction, _: discord.ui.Button):
        ticket = guild_cfg(interaction.guild_id)["tickets"].get(str(interaction.channel_id))
        if not ticket:
            return await reply(interaction, "This isn't a tracked ticket.")
        user = interaction.user
        if not is_staff(user, ticket["panel"]):
            return await reply(interaction, "Only support staff can claim tickets.")
        if user.id == ticket["opener"]:
            return await reply(interaction, "You can't claim your own ticket.")

        current = ticket["claimer"]
        if current and current != user.id and not user.guild_permissions.manage_guild:
            return await reply(interaction, f"Already claimed by <@{current}>.")

        releasing = current == user.id
        ticket["claimer"] = None if releasing else user.id
        save_data()

        embed = interaction.message.embeds[0]
        embed.set_field_at(0, name="Claimed by", value="Unclaimed" if releasing else user.mention)
        if LOGO.exists():
            embed.set_thumbnail(url="attachment://logo.png")
        await interaction.response.edit_message(embed=embed)
        await interaction.followup.send(
            f"{user.mention} {'released' if releasing else 'claimed'} this ticket.",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(label="Close", emoji="🔒", style=discord.ButtonStyle.danger, custom_id="flix:close")
    async def close(self, interaction: discord.Interaction, _: discord.ui.Button):
        ticket = guild_cfg(interaction.guild_id)["tickets"].get(str(interaction.channel_id))
        if not ticket:
            return await reply(interaction, "This isn't a tracked ticket.")
        if interaction.user.id != ticket["opener"] and not is_staff(interaction.user, ticket["panel"]):
            return await reply(interaction, "You can't close this ticket.")
        await interaction.response.send_message("Close this ticket?", view=ConfirmClose(), ephemeral=True)


class ConfirmClose(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=60)

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, _: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="Saving transcript...", view=None)
        await close_ticket(interaction)


closing: set[int] = set()


async def close_ticket(interaction: discord.Interaction) -> None:
    channel, guild = interaction.channel, interaction.guild
    cfg = guild_cfg(guild.id)
    ticket = cfg["tickets"].get(str(channel.id))
    if not ticket or channel.id in closing:
        return
    panel = cfg["panels"].get(ticket["panel"])
    log_channel = guild.get_channel((panel and panel["transcripts"]) or 0)
    if not log_channel:
        return await reply(interaction, "No transcript channel set for this panel. An admin needs to run `/setup transcripts`.")

    closing.add(channel.id)
    try:
        data = (await build_transcript(channel)).encode("utf-8")
        filename = f"{channel.name}.html"

        embed = discord.Embed(title=f"{BOT_TITLE} | Ticket Closed", color=COLOR, timestamp=discord.utils.utcnow())
        embed.add_field(name="Ticket", value=channel.name)
        embed.add_field(name="Opened by", value=f"<@{ticket['opener']}>")
        embed.add_field(name="Claimed by", value=f"<@{ticket['claimer']}>" if ticket["claimer"] else "Unclaimed")
        embed.add_field(name="Closed by", value=interaction.user.mention)

        # The channel is only deleted once this send succeeds.
        files = [discord.File(io.BytesIO(data), filename)]
        if logo := brand(embed).get("file"):
            files.append(logo)
        await log_channel.send(embed=embed, files=files)

        try:
            opener = await interaction.client.fetch_user(ticket["opener"])
            await opener.send(
                f"Your {BOT_TITLE} ticket `{channel.name}` was closed. Transcript attached.",
                file=discord.File(io.BytesIO(data), filename),
            )
        except discord.HTTPException:
            pass  # DMs closed

        await channel.delete(reason=f"Ticket closed by {interaction.user}")
        cfg["tickets"].pop(str(channel.id), None)
        save_data()
    except discord.HTTPException as e:
        log.warning("Close failed: %s", e)
        await reply(interaction, "Close failed. Check my permissions here and in the transcript channel.")
    finally:
        closing.discard(channel.id)


async def build_transcript(channel: discord.TextChannel) -> str:
    esc = html.escape
    rows = []
    async for m in channel.history(limit=None, oldest_first=True):
        parts = []
        if m.content:
            parts.append(f"<div class=text>{esc(m.clean_content)}</div>")
        for e in m.embeds:
            lines = [e.title or "", e.description or "", *(f"{f.name}: {f.value}" for f in e.fields)]
            parts.append(f"<div class=embed>{esc(chr(10).join(x for x in lines if x))}</div>")
        for a in m.attachments:
            parts.append(f'<div><a href="{esc(a.url)}">{esc(a.filename)}</a></div>')
        rows.append(
            f"<div class=msg><b>{esc(m.author.display_name)}</b> <small>@{esc(m.author.name)} · "
            f"{m.created_at:%Y-%m-%d %H:%M} UTC</small>{''.join(parts)}</div>"
        )
    title = esc(f"{BOT_TITLE} | #{channel.name}")
    return (
        f"<!DOCTYPE html><html><head><meta charset=utf-8><title>{title}</title><style>"
        "body{background:#313338;color:#dbdee1;font:15px system-ui,sans-serif;max-width:860px;margin:24px auto;padding:0 16px}"
        ".msg{margin:14px 0}b{color:#fff}small{color:#949ba4}a{color:#00a8fc}.text,.embed{white-space:pre-wrap;word-break:break-word}"
        ".embed{border-left:4px solid #5865f2;background:#2b2d31;padding:8px 12px;margin-top:4px;border-radius:4px}"
        f"</style></head><body><h2>{title}</h2>{''.join(rows)}</body></html>"
    )


# ---------------------------------------------------------------- verification

# Permissions a self-serve button must never hand out.
RISKY_PERMS = discord.Permissions(
    administrator=True, manage_guild=True, manage_roles=True, manage_channels=True,
    manage_messages=True, manage_webhooks=True, manage_nicknames=True, manage_threads=True,
    kick_members=True, ban_members=True, moderate_members=True, mention_everyone=True,
)


def role_problem(role: discord.Role, actor: discord.Member) -> str | None:
    if role.is_default() or role.managed:
        return f"{role.mention} can't be assigned by a bot."
    if role >= role.guild.me.top_role:
        return f"Move my role above {role.mention} in Server Settings > Roles."
    if actor.id != role.guild.owner_id and role >= actor.top_role:
        return f"{role.mention} is not below your highest role."
    return None


class VerifyButton(discord.ui.DynamicItem[discord.ui.Button],
                   template=r"flix:verify:(?P<add>\d+):(?P<remove>\d+)"):
    # Role IDs live in the button itself, so nothing needs saving to disk.
    def __init__(self, add_id: int, remove_id: int, label: str = "Verify"):
        super().__init__(discord.ui.Button(
            label=label, emoji="✅", style=discord.ButtonStyle.success,
            custom_id=f"flix:verify:{add_id}:{remove_id}",
        ))
        self.add_id, self.remove_id = add_id, remove_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["add"]), int(match["remove"]), item.label)

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild, member = interaction.guild, interaction.user
        add = guild.get_role(self.add_id)
        remove = guild.get_role(self.remove_id)  # None when no remove role was chosen

        if not add or (self.remove_id and not remove):
            return await reply(interaction, "A verification role was deleted. Please tell an admin.")
        if add.permissions.value & RISKY_PERMS.value:
            return await reply(interaction, "This role now has staff permissions. Please tell an admin.")

        has_add = member.get_role(add.id) is not None
        has_remove = remove is not None and member.get_role(remove.id) is not None
        if has_add and not has_remove:
            return await reply(interaction, "You're already verified.")

        try:
            # Add first, so a failure never leaves someone with neither role.
            if not has_add:
                await member.add_roles(add, reason="Verification")
            if has_remove:
                await member.remove_roles(remove, reason="Verification")
        except discord.HTTPException as e:
            log.warning("Verify failed: %s", e)
            return await reply(interaction, "Verification failed. Please tell an admin to check my role permissions.")
        await reply(interaction, "You're verified.")


# ---------------------------------------------------------------- admin commands

ADMIN = discord.Permissions(manage_guild=True)

panel_group = app_commands.Group(name="panel", description="Manage ticket panels", default_permissions=ADMIN, guild_only=True)
staff_group = app_commands.Group(name="staff", description="Manage support roles", default_permissions=ADMIN, guild_only=True)
setup_group = app_commands.Group(name="setup", description="Bot setup", default_permissions=ADMIN, guild_only=True)


verify_group = app_commands.Group(name="verify", description="Verification", default_permissions=ADMIN, guild_only=True)


@verify_group.command(name="panel", description="Post a verification panel")
@app_commands.describe(
    add_role="Role given on verification",
    remove_role="Role taken away on verification",
    channel="Where to post the panel (default: here)",
    message="Text shown on the panel",
    button="Button text",
)
async def verify_panel(
    interaction: discord.Interaction,
    add_role: discord.Role,
    remove_role: discord.Role | None = None,
    channel: discord.TextChannel | None = None,
    message: app_commands.Range[str, 1, 2000] = "Click the button below to verify.",
    button: app_commands.Range[str, 1, 80] = "Verify",
):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild.me.guild_permissions.manage_roles:
        return await reply(interaction, "I need the Manage Roles permission.")
    if add_role == remove_role:
        return await reply(interaction, "Pick two different roles.")
    for role in filter(None, (add_role, remove_role)):
        if problem := role_problem(role, interaction.user):
            return await reply(interaction, problem)
    if add_role.permissions.value & RISKY_PERMS.value:
        return await reply(interaction, f"{add_role.mention} has staff permissions, so anyone could get them. Pick another role.")

    target = channel or interaction.channel
    view = discord.ui.View(timeout=None)
    view.add_item(VerifyButton(add_role.id, remove_role.id if remove_role else 0, button))
    embed = discord.Embed(title=BOT_TITLE, description=message.replace("\\n", "\n"), color=COLOR)
    try:
        await target.send(embed=embed, view=view, **brand(embed))
    except discord.HTTPException:
        return await reply(interaction, f"I can't post in {target.mention}.")
    await reply(interaction, f"Verification panel posted in {target.mention}.")


async def panel_choices(interaction: discord.Interaction, current: str):
    out = []
    for pid, p in guild_cfg(interaction.guild_id)["panels"].items():
        label = f"#{pid} | {p['name']} | {p['description']}"[:100]
        if current.lower() in label.lower():
            out.append(app_commands.Choice(name=label, value=pid))
    if not guild_cfg(interaction.guild_id)["panels"]:
        return [app_commands.Choice(name="No saved panels - create one with /panel create", value="0")]
    return out[:25]


@panel_group.command(name="create", description="Post a new ticket panel")
@app_commands.describe(
    description="Text shown on the panel",
    category="Category where tickets from this panel go",
    channel="Where to post the panel (default: here)",
    button="Button text",
)
async def panel_create(
    interaction: discord.Interaction,
    description: app_commands.Range[str, 1, 2000],
    category: discord.CategoryChannel,
    channel: discord.TextChannel | None = None,
    button: app_commands.Range[str, 1, 80] = "Open Ticket",
):
    await interaction.response.defer(ephemeral=True)
    cfg = guild_cfg(interaction.guild_id)
    target = channel or interaction.channel
    pid = str(cfg["next_panel"])

    view = discord.ui.View(timeout=None)
    view.add_item(OpenButton(pid, button))
    embed = discord.Embed(title=BOT_TITLE, description=description.replace("\\n", "\n"), color=COLOR)
    try:
        message = await target.send(embed=embed, view=view, **brand(embed))
    except discord.HTTPException:
        return await reply(interaction, f"I can't post in {target.mention}.")

    cfg["next_panel"] += 1
    cfg["panels"][pid] = {
        "name": "ticket", "description": description[:60], "category": category.id,
        "channel": target.id, "message": message.id,
        "roles": [], "transcripts": None, "label": button,
    }
    save_data()
    await reply(interaction, f"Panel #{pid} posted in {target.mention}. Now run `/panel title`, `/staff add` and `/setup transcripts` for it.")


@panel_group.command(name="title", description="Set the hidden name used on this panel's ticket channels")
@app_commands.describe(panel="Which panel", title="e.g. billing -> billing-username")
@app_commands.autocomplete(panel=panel_choices)
async def panel_title(interaction: discord.Interaction, panel: str, title: app_commands.Range[str, 1, 60]):
    p = guild_cfg(interaction.guild_id)["panels"].get(panel)
    if not p:
        return await reply(interaction, "Panel not found.")
    p["name"] = title
    save_data()
    await reply(interaction, f"New tickets from panel #{panel} will be named `{channel_name(title, 'username')}`.")


@panel_group.command(name="category", description="Change where a panel's tickets go")
@app_commands.autocomplete(panel=panel_choices)
async def panel_category(interaction: discord.Interaction, panel: str, category: discord.CategoryChannel):
    p = guild_cfg(interaction.guild_id)["panels"].get(panel)
    if not p:
        return await reply(interaction, "Panel not found.")
    p["category"] = category.id
    save_data()
    await reply(interaction, f"Panel #{panel} tickets now go to **{category.name}**.")


async def option_label(guild: discord.Guild, panel: dict) -> str:
    if panel.get("label"):
        return panel["label"]
    # Panels made before labels were saved: read the text off their button.
    channel = guild.get_channel(panel["channel"])
    if channel:
        try:
            message = await channel.fetch_message(panel["message"])
            return message.components[0].children[0].label
        except (discord.HTTPException, IndexError, AttributeError):
            pass
    return "Open Ticket"


@panel_group.command(name="dropdown", description="Post all panels as one dropdown menu")
@app_commands.describe(message="Text shown above the menu", channel="Where to post it (default: here)")
async def panel_dropdown(
    interaction: discord.Interaction,
    message: app_commands.Range[str, 1, 2000] = "Select an option below to open a ticket.",
    channel: discord.TextChannel | None = None,
):
    await interaction.response.defer(ephemeral=True)
    panels = guild_cfg(interaction.guild_id)["panels"]
    if not panels:
        return await reply(interaction, "Create a panel first with `/panel create`.")

    options = []
    for pid, p in list(panels.items())[:25]:
        p["label"] = await option_label(interaction.guild, p)
        options.append(discord.SelectOption(label=p["label"][:100], value=pid, emoji="🎫"))
    save_data()

    target = channel or interaction.channel
    view = discord.ui.View(timeout=None)
    view.add_item(TicketMenu(options))
    embed = discord.Embed(title=BOT_TITLE, description=message.replace("\\n", "\n"), color=COLOR)
    try:
        await target.send(embed=embed, view=view, **brand(embed))
    except discord.HTTPException:
        return await reply(interaction, f"I can't post in {target.mention}.")
    await reply(interaction, f"Dropdown posted in {target.mention}.")


@panel_group.command(name="label", description="Change a panel's text in the dropdown")
@app_commands.describe(panel="Which panel", label="Text shown in the dropdown")
@app_commands.autocomplete(panel=panel_choices)
async def panel_label(interaction: discord.Interaction, panel: str, label: app_commands.Range[str, 1, 80]):
    p = guild_cfg(interaction.guild_id)["panels"].get(panel)
    if not p:
        return await reply(interaction, "Panel not found.")
    p["label"] = label
    save_data()
    await reply(interaction, f"Panel #{panel} will show as **{label}**. Run `/panel dropdown` again to update the menu.")


@panel_group.command(name="delete", description="Delete a panel (close its tickets first)")
@app_commands.autocomplete(panel=panel_choices)
async def panel_delete(interaction: discord.Interaction, panel: str):
    await interaction.response.defer(ephemeral=True)
    cfg = guild_cfg(interaction.guild_id)
    p = cfg["panels"].get(panel)
    if not p:
        return await reply(interaction, "Panel not found.")
    if any(t["panel"] == panel and interaction.guild.get_channel(int(cid)) for cid, t in cfg["tickets"].items()):
        return await reply(interaction, "Close this panel's open tickets first.")
    del cfg["panels"][panel]
    save_data()
    channel = interaction.guild.get_channel(p["channel"])
    if channel:
        try:
            await channel.get_partial_message(p["message"]).delete()
        except discord.HTTPException:
            pass
    await reply(interaction, f"Panel #{panel} deleted.")


@staff_group.command(name="add", description="Add a support role to one panel")
@app_commands.autocomplete(panel=panel_choices)
async def staff_add(interaction: discord.Interaction, panel: str, role: discord.Role):
    p = guild_cfg(interaction.guild_id)["panels"].get(panel)
    if not p:
        return await reply(interaction, "Panel not found.")
    if role.is_default():
        return await reply(interaction, "@everyone can't be a support role.")
    if role.id not in p["roles"]:
        p["roles"].append(role.id)
        save_data()
    await reply(interaction, f"{role.mention} is support staff for panel #{panel}. Applies to new tickets.")


@staff_group.command(name="remove", description="Remove a support role from one panel")
@app_commands.autocomplete(panel=panel_choices)
async def staff_remove(interaction: discord.Interaction, panel: str, role: discord.Role):
    p = guild_cfg(interaction.guild_id)["panels"].get(panel)
    if not p or role.id not in p["roles"]:
        return await reply(interaction, "That role isn't support staff for that panel.")
    p["roles"].remove(role.id)
    save_data()
    await reply(interaction, f"{role.mention} removed from panel #{panel}. Already-open tickets keep their access.")


@staff_group.command(name="list", description="Show each panel's support roles and transcript channel")
async def staff_list(interaction: discord.Interaction):
    lines = []
    for pid, p in guild_cfg(interaction.guild_id)["panels"].items():
        roles = " ".join(f"<@&{r}>" for r in p["roles"]) or "no roles"
        log_to = f"<#{p['transcripts']}>" if p["transcripts"] else "not set"
        lines.append(f"**#{pid} {p['name']}**: {roles} | transcripts: {log_to}")
    await reply(interaction, "\n".join(lines)[:2000] or "No panels yet.")


@setup_group.command(name="transcripts", description="Set where one panel's transcripts are sent")
@app_commands.autocomplete(panel=panel_choices)
async def setup_transcripts(interaction: discord.Interaction, panel: str, channel: discord.TextChannel):
    p = guild_cfg(interaction.guild_id)["panels"].get(panel)
    if not p:
        return await reply(interaction, "Panel not found.")
    perms = channel.permissions_for(interaction.guild.me)
    if not (perms.view_channel and perms.send_messages and perms.embed_links and perms.attach_files):
        return await reply(interaction, f"I need View, Send, Embed Links and Attach Files in {channel.mention}.")
    p["transcripts"] = channel.id
    save_data()
    await reply(interaction, f"Panel #{panel} transcripts will go to {channel.mention}.")


# ---------------------------------------------------------------- client

class FlixSupport(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True  # needed for transcripts
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        self.add_dynamic_items(OpenButton, TicketMenu, VerifyButton)
        self.add_view(TicketView())
        for group in (panel_group, staff_group, setup_group, verify_group):
            self.tree.add_command(group)
        await self.tree.sync()

    async def on_ready(self):
        print(f"{BOT_TITLE} online as {self.user} (storage: {'MySQL' if MYSQL else 'file'})")


def main():
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        sys.exit("Set the DISCORD_TOKEN environment variable.")
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    try:
        FlixSupport().run(token, log_handler=None)
    except discord.LoginFailure:
        sys.exit("Invalid DISCORD_TOKEN.")
    except discord.PrivilegedIntentsRequired:
        sys.exit("Enable Message Content Intent in the Developer Portal (Bot tab).")


if __name__ == "__main__":
    main()
