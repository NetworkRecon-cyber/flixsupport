# Flix Support

Discord ticket and verification bot.

## Run
    pip install -r requirements.txt
    set DISCORD_TOKEN=your-token   (PowerShell: $env:DISCORD_TOKEN="your-token")
    python flix_support.py

Enable **Message Content Intent**. Bot permissions: View Channels, Send Messages,
Read Message History, Embed Links, Attach Files, Manage Channels, Manage Roles.
Keep the bot's role above the verification roles.

## Commands
- `/staff add|remove|list` - support roles, set per panel
- `/setup transcripts` - transcript channel, set per panel
- `/panel create|title|category|delete` - ticket panels
- `/panel dropdown|label` - all panels in one dropdown menu
- `/verify panel` - verification panel

## Storage
Set `MYSQL_URL` to keep settings in MySQL. On Railway, add this variable to the
bot's service: `MYSQL_URL=${{MySQL.MYSQL_URL}}` (use your database service's name).
Without it, settings go to `flix_data.json`.
