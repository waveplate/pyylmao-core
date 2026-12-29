import logging
from pyylmao.adapters import irc as irc_adapter
from pyylmao.utils import pyylmao_init

logger = logging.getLogger(__name__)

IRCAdapter = irc_adapter.IRCAdapter

def __getattr__(name):
    if name == 'bot':
        return irc_adapter.bot
    raise AttributeError(name)

def run():
    """Main entry point for starting the bot with the IRC adapter."""
    pyylmao_init()
    adapter = IRCAdapter()
    
    # Standard blocking start
    adapter.start()
