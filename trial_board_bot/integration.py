"""Opt-in loader for Stabilibot. Importing this module never reads secrets or logs in."""
import logging
import os

log=logging.getLogger(__name__)


def load_trial_board(bot):
    # Check the switch before importing the adapter or registering commands.
    if os.getenv('TRIAL_BOARD_ENABLED','false').strip().lower() != 'true':
        return None
    existing=bot.get_cog('TrialBoard')
    if existing is not None:
        return existing
    from .bot import Config, attach_to_bot
    from .client import BackendClient
    try:
        # The server is Stabilibot's own. Channels, roles and timings are staff's
        # settings on the website, which the backend hands over on every poll.
        guild=int(os.getenv('GUILD_ID','0'))
        if guild <= 0:
            raise ValueError('GUILD_ID is not set.')
        return attach_to_bot(bot,Config(guild),BackendClient(guild))
    except Exception as error:
        # A trial setup problem must not take down unrelated clan functions.
        # Do not log secrets or exception payloads.
        log.error('Trial board was not loaded (%s). Check GUILD_ID, BACKEND_URL, BACKEND_API_KEY and TRIAL_BOARD_API_KEY.',type(error).__name__)
        return None
