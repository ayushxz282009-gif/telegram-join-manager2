# Telegram Join Manager v2

A Telegram join-request bot using aiogram 3, aiohttp webhooks and SQLite.

## Files
- `bot.py` — bot, admin commands, webhook server
- `requirements.txt` — Python dependencies
- `render.yaml` — Render Free Web Service Blueprint

## Deploy on Render
Create a Render **Web Service** from this GitHub repository (or use the Blueprint).
- Build command: `pip install -r requirements.txt`
- Start command: `python bot.py`
- Runtime: Python

Set environment variables:
- `BOT_TOKEN`: token from @BotFather
- `ADMIN_ID`: your numeric Telegram user ID
- `WEBHOOK_SECRET`: private random value, 1–256 characters, only A-Z/a-z/0-9/_/-
- `WELCOME_MESSAGE`: optional initial welcome text

Render provides `PORT` and `RENDER_EXTERNAL_URL`. If deploying somewhere else, set `WEBHOOK_BASE_URL` to the public HTTPS base URL.

## Telegram setup
1. Add the bot as administrator to each channel.
2. Give it permission to invite users/manage join requests (`can_invite_users`).
3. Create an invite link with join-request approval enabled.
4. Open a private chat with the bot as the administrator and send `/start`.
5. Send `/panel`; add channels with `/addchannel -100...`.

If no channel is added, the bot processes join requests from any chat where it is an administrator.

## Admin commands
- `/panel`
- `/setwelcome Your welcome text`
- Reply to a photo or video with `/setmedia`
- `/clearmedia`
- `/addbutton Label | https://example.com`
- `/buttons`
- `/removebutton ID`
- `/addchannel -1001234567890`
- `/removechannel -1001234567890`
- `/channels`
- `/stats`
- `/broadcast Your text` (or reply to a message with `/broadcast`)

Welcome placeholders:
`{first_name}`, `{last_name}`, `{full_name}`, `{username}`, `{user_id}`, `{chat_title}`, `{chat_id}`.

## Important limitations
- Telegram only permits a temporary private-chat route through a join request's `user_chat_id` for a limited time. The bot attempts the welcome immediately, but a DM can still fail.
- A join-request user is NOT automatically eligible for future broadcasts. Telegram bots generally cannot start a normal private conversation with a user who has not pressed `/start`. Broadcasts therefore target only users who have started the bot.
- Render Free Web Services can spin down when idle; webhook handling may be delayed while the service wakes.
- The default SQLite file is `/tmp/join_manager.sqlite3`. Render Free local storage is ephemeral, so the database/settings/users may be lost after restart or redeploy. Use a persistent disk or external database for durable storage.
- Test with a private test channel before using a live channel.
