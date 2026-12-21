from dotenv import load_dotenv
load_dotenv()
import discord
from discord.ext import commands
import os
from fastapi import APIRouter, Request, Response
from pydantic import BaseModel
from cogs.verify import search_inviters, verify_member
import logging
from typing import Optional, List
from datetime import datetime
from urllib.parse import urlparse
import aiohttp

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

class Verification(BaseModel):
    token: str
    rsn: Optional[str] = None
    mode: str = "applicant"
    friend: Optional[int] = None
    channel: Optional[int] = None


class InviterSearch(BaseModel):
    token: str
    query: str


class DiscordRoleAction(BaseModel):
    roles: list[str]
    token: str

class CreateChannelRequest(BaseModel):
    category_name: str
    channel_name: str
    view_roles: List[str]
    access_roles: List[str]
    view_users: List[int]
    access_users: List[int]
    token: str

class ChannelMessageRequest(BaseModel):
    message: str
    # Target a channel by ID, or by name within a category.
    channel_id: Optional[int] = None
    channel_name: Optional[str] = None
    category_name: Optional[str] = None
    # Role names to ping at the top of the message.
    mention_roles: List[str] = []
    # Users whose <@id> mentions in the message text should ping them.
    mention_users: List[int] = []
    # If the named channel doesn't exist it is created, visible only to these roles.
    create_roles: List[str] = []
    token: str

class DeleteChannelMessageRequest(BaseModel):
    channel_id: int
    message_id: int
    token: str

class ChannelMemberRequest(BaseModel):
    user_id: int
    # Target a channel by ID, or by name within a category.
    channel_id: Optional[int] = None
    channel_name: Optional[str] = None
    category_name: Optional[str] = None
    token: str

class CreateRoleRequest(BaseModel):
    role_name: str
    color: Optional[str] = None  # Hex color code, e.g., "FF0000" for red
    hoist: Optional[bool] = False  # Whether the role should be displayed separately
    mentionable: Optional[bool] = False  # Whether the role can be mentioned
    permissions: Optional[int] = None  # Permission integer
    token: str

class DeleteRoleRequest(BaseModel):
    role_name: str
    token: str

class SetNicknameRequest(BaseModel):
    user_id: int
    nickname: str
    token: str

class SendDMRequest(BaseModel):
    user_id: int
    message: str
    token: str

class ScheduledEventRequest(BaseModel):
    name: str
    start_time: datetime
    end_time: datetime
    # A stage or voice channel to hold the event in; otherwise it's external
    # and `location` is the text shown (default SCHEDULED_EVENT_LOCATION).
    channel_id: Optional[int] = None
    location: Optional[str] = None
    # Cover photo. On update, None removes the current one.
    image_url: Optional[str] = None
    token: str

class TokenRequest(BaseModel):
    token: str

# External events need a location and an end time, and need no voice channel.
SCHEDULED_EVENT_LOCATION = "Clan Hall"
# Cover photos are only fetched from S3, where the site uploads them.
COVER_IMAGE_HOST_SUFFIX = ".amazonaws.com"
MAX_COVER_IMAGE_BYTES = 10 * 1024 * 1024


class EventRequestError(Exception):
    """A request the bot can't act on; the message goes back to the caller."""


def _event_location(guild: discord.Guild, event_request: ScheduledEventRequest):
    if event_request.channel_id is None:
        return event_request.location or SCHEDULED_EVENT_LOCATION
    channel = guild.get_channel(event_request.channel_id)
    if not isinstance(channel, (discord.StageChannel, discord.VoiceChannel)):
        raise EventRequestError(f"Channel {event_request.channel_id} is not a stage or voice channel in this server")
    return channel


async def _fetch_cover_image(url: str) -> bytes:
    parsed = urlparse(url)
    if parsed.scheme != "https" or not (parsed.hostname or "").endswith(COVER_IMAGE_HOST_SUFFIX):
        raise EventRequestError("Cover image must be an https S3 URL")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
        async with session.get(url) as resp:
            if resp.status != 200:
                raise EventRequestError(f"Couldn't download cover image ({resp.status})")
            data = await resp.content.read(MAX_COVER_IMAGE_BYTES + 1)
    if len(data) > MAX_COVER_IMAGE_BYTES:
        raise EventRequestError("Cover image is larger than 10MB")
    return data


# Channel types offered as event locations, in the order the site lists them.
LOCATION_CHANNEL_TYPES = (
    ("stage", lambda guild: guild.stage_channels),
    ("voice", lambda guild: guild.voice_channels),
    ("text", lambda guild: guild.text_channels),
)


def _find_text_channel_by_name(category: discord.CategoryChannel, channel_name: str) -> Optional[discord.TextChannel]:
    """Discord stores text channel names lowercased with spaces as hyphens, so
    "Iron Man-application" has to be looked up as "iron-man-application"."""
    normalized = channel_name.strip().lower().replace(" ", "-")
    return discord.utils.get(category.text_channels, name=normalized)

class V1(commands.Cog):
    def __init__(self, bot: discord.Bot):
        self.bot = bot
        self.router = APIRouter()

        @self.router.get("/")
        def root(request: Request, token: str = None):
            if token != os.getenv("API_TOKEN"):
                logger.warning("Invalid token provided to root endpoint")
                return {"error": "Invalid token"}
            logger.info("Valid token provided to root endpoint")
            return {"message": "Welcome to the API!"}
        
        @self.router.post("/{user_id}/inviters")
        async def inviters(user_id: int, action: InviterSearch, response: Response):
            if not action.token or action.token != os.getenv("API_TOKEN"):
                response.status_code = 401
                return {"error": "Invalid token"}
            guild = self.bot.get_guild(int(os.environ["GUILD_ID"]))
            if guild is None:
                response.status_code = 503
                return {"error": "Discord unavailable"}
            return {"members": search_inviters(guild, user_id, action.query)}

        @self.router.post("/{user_id}/verify")
        async def verify(user_id: int, action: Verification, response: Response):
            if not action.token or action.token != os.getenv("API_TOKEN"):
                response.status_code = 401
                return {"error": "Invalid token"}
            guild = self.bot.get_guild(int(os.environ["GUILD_ID"]))
            if guild is None:
                response.status_code = 503
                return {"error": "Discord unavailable"}
            try:
                result = await verify_member(guild, user_id, action.rsn, action.mode, action.friend, action.channel)
            except discord.NotFound:
                result = "ineligible"
            except discord.HTTPException:
                result = "unavailable"
            if isinstance(result, dict):
                return result
            if result not in ("verified", "unverified", "ineligible", "invalid_friend", "pending", "kicked"):
                response.status_code = 503
            return {"status": result}

        @self.router.post("/{user_id}/roles/add")
        async def add_role(request: Request, response: Response, user_id: int, action: DiscordRoleAction):
            logger.info("Received request to add roles '%s' to user ID %d", ', '.join(action.roles), user_id)
            if action.token != os.getenv("API_TOKEN"):
                logger.warning("Invalid token provided to add_role endpoint")
                response.status_code = 401
                return {"error": "Invalid token"}
            guild = self.bot.get_guild(int(os.getenv("GUILD_ID")))
            if not guild:
                logger.error("Guild not found")
                response.status_code = 404
                return {"error": "Guild not found"}
            
            member = guild.get_member(user_id)
            if not member:
                logger.error("Member with ID %d not found", user_id)
                response.status_code = 404
                return {"error": "Member not found"}
            
            for role_name in action.roles:
                role = discord.utils.get(guild.roles, name=role_name)
                if not role:
                    logger.error("Role '%s' not found", role_name)
                    response.status_code = 404
                    return {"error": "Role not found"}
                
                await member.add_roles(role)
                logger.info("Role '%s' added to user '%s'", role.name, member.name)

            return {"message": f"Roles {', '.join(action.roles)} added to {member.name}"}
        
        @self.router.post("/{user_id}/roles/remove")
        async def remove_role(request: Request, response: Response, user_id: int, action: DiscordRoleAction):
            logger.info("Received request to remove roles '%s' from user ID %d", ', '.join(action.roles), user_id)
            if action.token != os.getenv("API_TOKEN"):
                logger.warning("Invalid token provided to remove_role endpoint")
                response.status_code = 401
                return {"error": "Invalid token"}
            guild = self.bot.get_guild(int(os.getenv("GUILD_ID")))
            if not guild:
                logger.error("Guild not found")
                response.status_code = 404
                return {"error": "Guild not found"}
            
            member = guild.get_member(user_id)
            if not member:
                logger.error("Member with ID %d not found", user_id)
                response.status_code = 404
                return {"error": "Member not found"}
            
            for role_name in action.roles:
                role = discord.utils.get(guild.roles, name=role_name)
                if not role:
                    logger.error("Role '%s' not found", role_name)
                    response.status_code = 404
                    return {"error": "Role not found"}
                
                await member.remove_roles(role)
                logger.info("Role '%s' removed from user '%s'", role.name, member.name)

            return {"message": f"Roles {', '.join(action.roles)} removed from {member.name}"}
        
        @self.router.post("/channels/create-text")
        async def create_text_channel(request: Request, response: Response, channel_request: CreateChannelRequest):
            logger.info(f"Received request to create text channel: {channel_request.channel_name} in category: {channel_request.category_name}")
            
            if channel_request.token != os.getenv("API_TOKEN"):
                logger.warning("Invalid token provided to create_text_channel endpoint")
                response.status_code = 401
                return {"error": "Invalid token"}
            
            guild = self.bot.get_guild(int(os.getenv("GUILD_ID")))
            if not guild:
                logger.error("Guild not found")
                response.status_code = 404
                return {"error": "Guild not found"}
            
            # Find the category
            category = discord.utils.get(guild.categories, name=channel_request.category_name)
            if not category:
                logger.error(f"Category '{channel_request.category_name}' not found")
                response.status_code = 404
                return {"error": f"Category '{channel_request.category_name}' not found"}
            
            # Setup permissions
            overwrites = {
                guild.default_role: discord.PermissionOverwrite(read_messages=False),
            }
            
            # Add view roles
            for role_name in channel_request.view_roles:
                role = discord.utils.get(guild.roles, name=role_name)
                if not role:
                    logger.error(f"View role '{role_name}' not found")
                    response.status_code = 404
                    return {"error": f"View role '{role_name}' not found"}
                overwrites[role] = discord.PermissionOverwrite(read_messages=True, send_messages=False)
            
            # Add access roles
            for role_name in channel_request.access_roles:
                role = discord.utils.get(guild.roles, name=role_name)
                if not role:
                    logger.error(f"Access role '{role_name}' not found")
                    response.status_code = 404
                    return {"error": f"Access role '{role_name}' not found"}
                overwrites[role] = discord.PermissionOverwrite(read_messages=True, send_messages=True)

            for user_id in channel_request.view_users:
                user = guild.get_member(user_id)
                if not user:
                    logger.error(f"View user '{user_id}' not found")
                    response.status_code = 404
                    return {"error": f"View user '{user_id}' not found"}
                overwrites[user] = discord.PermissionOverwrite(read_messages=True, send_messages=False)

            for user_id in channel_request.access_users:
                user = guild.get_member(user_id)
                if not user:
                    logger.error(f"Access user '{user_id}' not found")
                    response.status_code = 404
                    return {"error": f"Access user '{user_id}' not found"}
                overwrites[user] = discord.PermissionOverwrite(read_messages=True, send_messages=True)
            
            try:
                # Create the text channel
                channel = await guild.create_text_channel(
                    name=channel_request.channel_name,
                    category=category,
                    overwrites=overwrites
                )
                logger.info(f"Created text channel '{channel.name}' with ID {channel.id}")
                return {"message": f"Text channel '{channel.name}' created successfully", "channel_id": str(channel.id)}
            except discord.errors.Forbidden:
                logger.error("Bot doesn't have permission to create channels")
                response.status_code = 403
                return {"error": "Bot doesn't have permission to create channels"}
            except Exception as e:
                logger.error(f"Error creating text channel: {str(e)}")
                response.status_code = 500
                return {"error": f"Error creating text channel: {str(e)}"}
        
        @self.router.post("/channels/send-message")
        async def send_channel_message(request: Request, response: Response, message_request: ChannelMessageRequest):
            logger.info(f"Received request to send a message to channel: {message_request.channel_id or message_request.channel_name}")

            if message_request.token != os.getenv("API_TOKEN"):
                logger.warning("Invalid token provided to send_channel_message endpoint")
                response.status_code = 401
                return {"error": "Invalid token"}

            guild = self.bot.get_guild(int(os.getenv("GUILD_ID")))
            if not guild:
                logger.error("Guild not found")
                response.status_code = 404
                return {"error": "Guild not found"}

            try:
                if message_request.channel_id is not None:
                    channel = guild.get_channel(message_request.channel_id)
                    if not isinstance(channel, discord.TextChannel):
                        response.status_code = 404
                        return {"error": f"Text channel {message_request.channel_id} not found"}
                elif message_request.channel_name and message_request.category_name:
                    category = discord.utils.get(guild.categories, name=message_request.category_name)
                    if not category:
                        logger.error(f"Category '{message_request.category_name}' not found")
                        response.status_code = 404
                        return {"error": f"Category '{message_request.category_name}' not found"}

                    channel = _find_text_channel_by_name(category, message_request.channel_name)
                    if not channel:
                        # Private by default: only the listed roles (and the bot) can see it.
                        overwrites = {
                            guild.default_role: discord.PermissionOverwrite(read_messages=False),
                            guild.me: discord.PermissionOverwrite(read_messages=True, send_messages=True),
                        }
                        for role_name in message_request.create_roles:
                            role = discord.utils.get(guild.roles, name=role_name)
                            if not role:
                                response.status_code = 404
                                return {"error": f"Role '{role_name}' not found"}
                            overwrites[role] = discord.PermissionOverwrite(read_messages=True, send_messages=True)
                        channel = await guild.create_text_channel(
                            name=message_request.channel_name,
                            category=category,
                            overwrites=overwrites
                        )
                        logger.info(f"Created text channel '{channel.name}' with ID {channel.id}")
                else:
                    response.status_code = 400
                    return {"error": "Provide channel_id, or channel_name and category_name"}

                # A missing role shouldn't stop the message; it just isn't pinged.
                roles = []
                for role_name in message_request.mention_roles:
                    role = discord.utils.get(guild.roles, name=role_name)
                    if role:
                        roles.append(role)
                    else:
                        logger.warning(f"Mention role '{role_name}' not found")

                content = message_request.message
                if roles:
                    content = " ".join(role.mention for role in roles) + "\n" + content

                # Only the requested roles and users ping; any other mention in the text is inert.
                users = [discord.Object(id=user_id) for user_id in message_request.mention_users]
                sent = await channel.send(
                    content,
                    allowed_mentions=discord.AllowedMentions(everyone=False, users=users, roles=roles)
                )
                return {"message": f"Message sent to '{channel.name}'", "channel_id": str(channel.id),
                        "message_id": str(sent.id)}
            except discord.errors.Forbidden:
                logger.error("Bot doesn't have permission to create or post in the channel")
                response.status_code = 403
                return {"error": "Bot doesn't have permission to create or post in the channel"}
            except Exception as e:
                logger.error(f"Error sending channel message: {str(e)}")
                response.status_code = 500
                return {"error": f"Error sending channel message: {str(e)}"}

        @self.router.post("/channels/delete-message")
        async def delete_channel_message(request: Request, response: Response, delete_request: DeleteChannelMessageRequest):
            """Deletes a message from a text channel. A message that is already gone counts as deleted."""
            logger.info(f"Received request to delete message {delete_request.message_id} from channel {delete_request.channel_id}")

            if delete_request.token != os.getenv("API_TOKEN"):
                logger.warning("Invalid token provided to delete_channel_message endpoint")
                response.status_code = 401
                return {"error": "Invalid token"}

            guild = self.bot.get_guild(int(os.getenv("GUILD_ID")))
            if not guild:
                logger.error("Guild not found")
                response.status_code = 404
                return {"error": "Guild not found"}

            channel = guild.get_channel(delete_request.channel_id)
            if not isinstance(channel, discord.TextChannel):
                response.status_code = 404
                return {"error": f"Text channel {delete_request.channel_id} not found"}

            try:
                await channel.get_partial_message(delete_request.message_id).delete()
            except discord.errors.NotFound:
                logger.info(f"Message {delete_request.message_id} was already deleted")
            except discord.errors.Forbidden:
                logger.error("Bot doesn't have permission to delete the message")
                response.status_code = 403
                return {"error": "Bot doesn't have permission to delete the message"}
            except Exception as e:
                logger.error(f"Error deleting channel message: {str(e)}")
                response.status_code = 500
                return {"error": f"Error deleting channel message: {str(e)}"}
            return {"message": f"Message deleted from '{channel.name}'"}

        @self.router.post("/channels/add-member")
        async def add_channel_member(request: Request, response: Response, member_request: ChannelMemberRequest):
            """Lets a server member view and post in a private text channel."""
            logger.info(f"Received request to add user {member_request.user_id} to channel: {member_request.channel_id or member_request.channel_name}")

            if member_request.token != os.getenv("API_TOKEN"):
                logger.warning("Invalid token provided to add_channel_member endpoint")
                response.status_code = 401
                return {"error": "Invalid token"}

            guild = self.bot.get_guild(int(os.getenv("GUILD_ID")))
            if not guild:
                logger.error("Guild not found")
                response.status_code = 404
                return {"error": "Guild not found"}

            if member_request.channel_id is not None:
                channel = guild.get_channel(member_request.channel_id)
            elif member_request.channel_name and member_request.category_name:
                category = discord.utils.get(guild.categories, name=member_request.category_name)
                channel = _find_text_channel_by_name(category, member_request.channel_name) if category else None
            else:
                response.status_code = 400
                return {"error": "Provide channel_id, or channel_name and category_name"}

            if not isinstance(channel, discord.TextChannel):
                response.status_code = 404
                return {"error": "Text channel not found"}

            member = guild.get_member(member_request.user_id)
            if not member:
                logger.error(f"Member with ID {member_request.user_id} not found")
                response.status_code = 404
                return {"error": "Member not found"}

            try:
                await channel.set_permissions(member, read_messages=True, send_messages=True)
                logger.info(f"Added '{member.name}' to channel '{channel.name}'")
                return {"message": f"Added {member.name} to '{channel.name}'", "channel_id": str(channel.id)}
            except discord.errors.Forbidden:
                logger.error("Bot doesn't have permission to manage the channel")
                response.status_code = 403
                return {"error": "Bot doesn't have permission to manage the channel"}
            except Exception as e:
                logger.error(f"Error adding channel member: {str(e)}")
                response.status_code = 500
                return {"error": f"Error adding channel member: {str(e)}"}

        @self.router.post("/channels/create-voice")
        async def create_voice_channel(request: Request, response: Response, channel_request: CreateChannelRequest):
            logger.info(f"Received request to create voice channel: {channel_request.channel_name} in category: {channel_request.category_name}")
            
            if channel_request.token != os.getenv("API_TOKEN"):
                logger.warning("Invalid token provided to create_voice_channel endpoint")
                response.status_code = 401
                return {"error": "Invalid token"}
            
            guild = self.bot.get_guild(int(os.getenv("GUILD_ID")))
            if not guild:
                logger.error("Guild not found")
                response.status_code = 404
                return {"error": "Guild not found"}
            
            # Find the category
            category = discord.utils.get(guild.categories, name=channel_request.category_name)
            if not category:
                logger.error(f"Category '{channel_request.category_name}' not found")
                response.status_code = 404
                return {"error": f"Category '{channel_request.category_name}' not found"}
            
            # Setup permissions
            overwrites = {
                guild.default_role: discord.PermissionOverwrite(view_channel=False),
            }
            
            # Add view roles
            for role_id in channel_request.view_roles:
                role = discord.utils.get(guild.roles, id=role_id)
                if not role:
                    logger.error(f"View role '{role_id}' not found")
                    response.status_code = 404
                    return {"error": f"View role '{role_id}' not found"}
                overwrites[role] = discord.PermissionOverwrite(view_channel=True, connect=False)
            
            # Add access roles
            for role_id in channel_request.access_roles:
                role = discord.utils.get(guild.roles, id=role_id)
                if not role:
                    logger.error(f"Access role '{role_id}' not found")
                    response.status_code = 404
                    return {"error": f"Access role '{role_id}' not found"}
                overwrites[role] = discord.PermissionOverwrite(view_channel=True, connect=True, speak=True)

            for user_id in channel_request.view_users:
                user = guild.get_member(user_id)
                if not user:
                    logger.error(f"View user '{user_id}' not found")
                    response.status_code = 404
                    return {"error": f"View user '{user_id}' not found"}
                overwrites[user] = discord.PermissionOverwrite(view_channel=True, connect=False)

            for user_id in channel_request.access_users:
                user = guild.get_member(user_id)
                if not user:
                    logger.error(f"Access user '{user_id}' not found")
                    response.status_code = 404
                    return {"error": f"Access user '{user_id}' not found"}
                overwrites[user] = discord.PermissionOverwrite(view_channel=True, connect=True, speak=True)
            
            try:
                # Create the voice channel
                channel = await guild.create_voice_channel(
                    name=channel_request.channel_name,
                    category=category,
                    overwrites=overwrites
                )
                logger.info(f"Created voice channel '{channel.name}' with ID {channel.id}")
                return {"message": f"Voice channel '{channel.name}' created successfully", "channel_id": str(channel.id)}
            except discord.errors.Forbidden:
                logger.error("Bot doesn't have permission to create channels")
                response.status_code = 403
                return {"error": "Bot doesn't have permission to create channels"}
            except Exception as e:
                logger.error(f"Error creating voice channel: {str(e)}")
                response.status_code = 500
                return {"error": f"Error creating voice channel: {str(e)}"}
            
        @self.router.post("/roles/create")
        async def create_role(request: Request, response: Response, role_request: CreateRoleRequest):
            logger.info(f"Received request to create role: {role_request.role_name}")
            
            if role_request.token != os.getenv("API_TOKEN"):
                logger.warning("Invalid token provided to create_role endpoint")
                response.status_code = 401
                return {"error": "Invalid token"}
            
            guild = self.bot.get_guild(int(os.getenv("GUILD_ID")))
            if not guild:
                logger.error("Guild not found")
                response.status_code = 404
                return {"error": "Guild not found"}
            
            # Check if role already exists
            existing_role = discord.utils.get(guild.roles, name=role_request.role_name)
            if existing_role:
                logger.warning(f"Role '{role_request.role_name}' already exists")
                response.status_code = 409
                return {"error": f"Role '{role_request.role_name}' already exists", "role_id": str(existing_role.id)}
            
            try:
                # Set up role parameters
                role_params = {
                    "name": role_request.role_name,
                    "hoist": role_request.hoist,
                    "mentionable": role_request.mentionable,
                }
                
                # Add color if provided
                if role_request.color:
                    try:
                        # Convert hex color to discord.Color
                        color_int = int(role_request.color.strip('#'), 16)
                        role_params["color"] = discord.Color(color_int)
                    except ValueError:
                        logger.warning(f"Invalid color format: {role_request.color}")
                
                # Add permissions if provided
                if role_request.permissions is not None:
                    role_params["permissions"] = discord.Permissions(role_request.permissions)
                
                # Create the role
                new_role = await guild.create_role(**role_params)
                
                logger.info(f"Created role '{new_role.name}' with ID {new_role.id}")
                return {
                    "message": f"Role '{new_role.name}' created successfully",
                    "role_id": str(new_role.id)
                }
            except discord.errors.Forbidden:
                logger.error("Bot doesn't have permission to create roles")
                response.status_code = 403
                return {"error": "Bot doesn't have permission to create roles"}
            except Exception as e:
                logger.error(f"Error creating role: {str(e)}")
                response.status_code = 500
                return {"error": f"Error creating role: {str(e)}"}
        
        @self.router.delete("/roles/delete")
        async def delete_role(request: Request, response: Response, role_request: DeleteRoleRequest):
            logger.info(f"Received request to delete role: {role_request.role_name}")
            
            if role_request.token != os.getenv("API_TOKEN"):
                logger.warning("Invalid token provided to delete_role endpoint")
                response.status_code = 401
                return {"error": "Invalid token"}
            
            guild = self.bot.get_guild(int(os.getenv("GUILD_ID")))
            if not guild:
                logger.error("Guild not found")
                response.status_code = 404
                return {"error": "Guild not found"}
            
            # Find the role to delete
            role = discord.utils.get(guild.roles, name=role_request.role_name)
            if not role:
                logger.error(f"Role '{role_request.role_name}' not found")
                response.status_code = 404
                return {"error": f"Role '{role_request.role_name}' not found"}
            
            try:
                # Store role ID for response
                role_id = str(role.id)
                role_name = role.name
                
                # Delete the role
                await role.delete()
                
                logger.info(f"Deleted role '{role_name}' with ID {role_id}")
                return {
                    "message": f"Role '{role_name}' deleted successfully",
                    "role_id": role_id
                }
            except discord.errors.Forbidden:
                logger.error("Bot doesn't have permission to delete roles")
                response.status_code = 403
                return {"error": "Bot doesn't have permission to delete roles"}
            except Exception as e:
                logger.error(f"Error deleting role: {str(e)}")
                response.status_code = 500
                return {"error": f"Error deleting role: {str(e)}"}

        @self.router.post("/{user_id}/set-nickname")
        async def set_nickname(request: Request, response: Response, user_id: int, nickname_request: SetNicknameRequest):
            logger.info(f"Received request to set nickname for user ID {user_id} to '{nickname_request.nickname}'")
            
            if nickname_request.token != os.getenv("API_TOKEN"):
                logger.warning("Invalid token provided to set_nickname endpoint")
                response.status_code = 401
                return {"error": "Invalid token"}
            
            guild = self.bot.get_guild(int(os.getenv("GUILD_ID")))
            if not guild:
                logger.error("Guild not found")
                response.status_code = 404
                return {"error": "Guild not found"}
            
            member = guild.get_member(user_id)
            if not member:
                logger.error(f"Member with ID {user_id} not found")
                response.status_code = 404
                return {"error": "Member not found"}
            
            try:
                # Set the nickname
                await member.edit(nick=nickname_request.nickname)
                
                logger.info(f"Set nickname for user '{member.name}' to '{nickname_request.nickname}'")
                return {
                    "message": f"Nickname for user '{member.name}' set to '{nickname_request.nickname}'",
                    "user_id": str(member.id)
                }
            except discord.errors.Forbidden:
                logger.error("Bot doesn't have permission to change nicknames")
                response.status_code = 403
                return {"error": "Bot doesn't have permission to change nicknames"}
            except Exception as e:
                logger.error(f"Error setting nickname: {str(e)}")
                response.status_code = 500
                return {"error": f"Error setting nickname: {str(e)}"}
            return {"message": f"Nickname for user '{member.name}' set to '{nickname_request.nickname}'"}

        @self.router.post("/dm")
        async def send_dm(request: Request, response: Response, dm_request: SendDMRequest):
            logger.info(f"Received request to send DM to user ID {dm_request.user_id}")

            if dm_request.token != os.getenv("API_TOKEN"):
                logger.warning("Invalid token provided to send_dm endpoint")
                response.status_code = 401
                return {"error": "Invalid token"}

            user = self.bot.get_user(dm_request.user_id)
            if not user:
                try:
                    user = await self.bot.fetch_user(dm_request.user_id)
                except discord.NotFound:
                    response.status_code = 404
                    return {"error": "User not found"}

            try:
                await user.send(dm_request.message)
                logger.info(f"Sent DM to user '{user.name}'")
                return {"message": f"DM sent to {user.name}"}
            except discord.Forbidden:
                response.status_code = 403
                return {"error": "Cannot send DM to this user (DMs may be disabled)"}
            except Exception as e:
                logger.error(f"Error sending DM: {str(e)}")
                response.status_code = 500
                return {"error": f"Error sending DM: {str(e)}"}

        @self.router.get("/channels")
        async def list_channels(request: Request, response: Response, token: str = None):
            """Stage, voice and text channels, for picking an event location."""
            if token != os.getenv("API_TOKEN"):
                logger.warning("Invalid token provided to list_channels endpoint")
                response.status_code = 401
                return {"error": "Invalid token"}

            guild = self.bot.get_guild(int(os.getenv("GUILD_ID")))
            if not guild:
                logger.error("Guild not found")
                response.status_code = 500
                return {"error": "Guild not found"}

            def sort_key(channel):
                category = channel.category
                return (category.position if category else -1, channel.position)

            channels = []
            for kind, get_channels in LOCATION_CHANNEL_TYPES:
                for channel in sorted(get_channels(guild), key=sort_key):
                    channels.append({
                        "id": str(channel.id),
                        "name": channel.name,
                        "type": kind,
                        "category": channel.category.name if channel.category else None,
                    })
            return {"channels": channels}

        @self.router.get("/roles")
        async def list_roles(request: Request, response: Response, token: str = None):
            """Roles people can be given, highest first, for picking roles on the website."""
            if token != os.getenv("API_TOKEN"):
                logger.warning("Invalid token provided to list_roles endpoint")
                response.status_code = 401
                return {"error": "Invalid token"}

            guild = self.bot.get_guild(int(os.getenv("GUILD_ID")))
            if not guild:
                logger.error("Guild not found")
                response.status_code = 500
                return {"error": "Guild not found"}

            roles = [
                {"id": str(role.id), "name": role.name}
                for role in sorted(guild.roles, key=lambda role: role.position, reverse=True)
                # Not @everyone, and not the roles Discord manages for bots and boosters.
                if not role.is_default() and not role.managed
            ]
            return {"roles": roles}

        @self.router.get("/members/{user_id}")
        async def get_membership(request: Request, response: Response, user_id: int, token: str = None):
            """Whether a user is currently in the server."""
            if token != os.getenv("API_TOKEN"):
                logger.warning("Invalid token provided to get_membership endpoint")
                response.status_code = 401
                return {"error": "Invalid token"}

            guild = self.bot.get_guild(int(os.getenv("GUILD_ID")))
            if not guild:
                logger.error("Guild not found")
                response.status_code = 500
                return {"error": "Guild not found"}

            if guild.get_member(user_id) is not None:
                return {"in_guild": True}
            # The member cache can lag behind a fresh join; ask Discord before saying no.
            try:
                await guild.fetch_member(user_id)
                return {"in_guild": True}
            except discord.NotFound:
                return {"in_guild": False}
            except discord.HTTPException as e:
                logger.error(f"Error looking up member {user_id}: {str(e)}")
                response.status_code = 502
                return {"error": f"Error looking up member: {str(e)}"}

        @self.router.post("/scheduled-events")
        async def create_scheduled_event(request: Request, response: Response, event_request: ScheduledEventRequest):
            logger.info(f"Received request to create scheduled event: {event_request.name}")

            if event_request.token != os.getenv("API_TOKEN"):
                logger.warning("Invalid token provided to create_scheduled_event endpoint")
                response.status_code = 401
                return {"error": "Invalid token"}

            guild = self.bot.get_guild(int(os.getenv("GUILD_ID")))
            if not guild:
                logger.error("Guild not found")
                response.status_code = 500
                return {"error": "Guild not found"}

            try:
                options = {
                    "name": event_request.name,
                    "start_time": event_request.start_time,
                    "end_time": event_request.end_time,
                    "location": _event_location(guild, event_request),
                }
                if event_request.image_url:
                    options["image"] = await _fetch_cover_image(event_request.image_url)
                event = await guild.create_scheduled_event(**options)
                logger.info(f"Created scheduled event '{event.name}' with ID {event.id}")
                return {"id": str(event.id)}
            except EventRequestError as e:
                response.status_code = 400
                return {"error": str(e)}
            except discord.errors.Forbidden:
                logger.error("Bot doesn't have permission to manage events")
                response.status_code = 403
                return {"error": "Bot is missing the Manage Events permission"}
            except Exception as e:
                logger.error(f"Error creating scheduled event: {str(e)}")
                response.status_code = 500
                return {"error": f"Error creating scheduled event: {str(e)}"}

        @self.router.patch("/scheduled-events/{event_id}")
        async def update_scheduled_event(request: Request, response: Response, event_id: int, event_request: ScheduledEventRequest):
            logger.info(f"Received request to update scheduled event {event_id}")

            if event_request.token != os.getenv("API_TOKEN"):
                logger.warning("Invalid token provided to update_scheduled_event endpoint")
                response.status_code = 401
                return {"error": "Invalid token"}

            # 500, not 404: the backend reads 404 as "event gone, recreate it".
            guild = self.bot.get_guild(int(os.getenv("GUILD_ID")))
            if not guild:
                logger.error("Guild not found")
                response.status_code = 500
                return {"error": "Guild not found"}

            try:
                event = await guild.fetch_scheduled_event(event_id)
            except discord.errors.NotFound:
                response.status_code = 404
                return {"error": "Scheduled event not found"}

            # A finished event can't be edited; report it as gone so the backend recreates it.
            if event.status in (discord.ScheduledEventStatus.completed, discord.ScheduledEventStatus.canceled):
                response.status_code = 404
                return {"error": "Scheduled event has ended"}

            try:
                changes = {
                    "name": event_request.name,
                    "end_time": event_request.end_time,
                    "location": _event_location(guild, event_request),
                    "image": await _fetch_cover_image(event_request.image_url) if event_request.image_url else None,
                }
                # Discord rejects start-time changes once an event is live.
                if event.status == discord.ScheduledEventStatus.scheduled:
                    changes["start_time"] = event_request.start_time
                await event.edit(**changes)
                return {"message": "Scheduled event updated", "id": str(event.id)}
            except EventRequestError as e:
                response.status_code = 400
                return {"error": str(e)}
            except discord.errors.Forbidden:
                logger.error("Bot doesn't have permission to manage events")
                response.status_code = 403
                return {"error": "Bot is missing the Manage Events permission"}
            except Exception as e:
                logger.error(f"Error updating scheduled event: {str(e)}")
                response.status_code = 500
                return {"error": f"Error updating scheduled event: {str(e)}"}

        @self.router.delete("/scheduled-events/{event_id}")
        async def delete_scheduled_event(request: Request, response: Response, event_id: int, delete_request: TokenRequest):
            logger.info(f"Received request to delete scheduled event {event_id}")

            if delete_request.token != os.getenv("API_TOKEN"):
                logger.warning("Invalid token provided to delete_scheduled_event endpoint")
                response.status_code = 401
                return {"error": "Invalid token"}

            guild = self.bot.get_guild(int(os.getenv("GUILD_ID")))
            if not guild:
                logger.error("Guild not found")
                response.status_code = 500
                return {"error": "Guild not found"}

            try:
                event = await guild.fetch_scheduled_event(event_id)
                await event.delete()
            except discord.errors.NotFound:
                pass  # already gone, which is the outcome the caller wanted
            except discord.errors.Forbidden:
                logger.error("Bot doesn't have permission to manage events")
                response.status_code = 403
                return {"error": "Bot is missing the Manage Events permission"}
            except Exception as e:
                logger.error(f"Error deleting scheduled event: {str(e)}")
                response.status_code = 500
                return {"error": f"Error deleting scheduled event: {str(e)}"}
            return {"message": "Scheduled event deleted"}
