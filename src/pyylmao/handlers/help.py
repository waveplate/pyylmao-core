from pyylmao.loader import handlers

metadata = {
    "pattern": r"!handlers",
    "description": "Display help information for all available handlers.",
    "usage": "!handlers"
}

async def handle(args, connection, channel, nickname, username, hostname):
    help_message = "Available handlers:\n"
    for name, module in handlers.items():
        if hasattr(module.module, 'metadata'):
            meta = module.module.metadata
            usage = meta.get('usage', f"!{name}")
            desc = meta.get('description', 'No description available.')
            help_message += f"{usage} - {desc}\n"
    return help_message
