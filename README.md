# Telegram Reply Guard

نسخهٔ آزمایشی: برای چت خصوصی مشخص، از اولین پیام بی‌جواب ۱۰ دقیقه صبر می‌کند و پیش از ارسال دوباره پیام‌های تازه را می‌گیرد. اگر صاحب حساب جواب داده باشد، کار لغو می‌شود. در حالت پیش‌فرض چیزی ارسال نمی‌شود.

## In this package

- A private ChatGPT/Codex companion skill for setup and testing.
- A standalone Telegram Business Bot API worker. It needs a machine that stays online; installing the skill does not deploy the worker or connect Telegram.
- Python 3.11+ standard library only, SQLite state, plus offline tests using a simulated Bot API. Nothing here includes an account, API key, credential, real chat ID, or message history.
- Version 0.1 sends exactly the approved, per-chat preset in live mode, not free-form AI replies. It does not store or forward message text or use an LLM. Group chats, ordinary Bot API chats, old messages and unlisted senders are ignored. SQLite stores only numeric IDs, timing, connection identity, offsets, and delivery status.

## Test locally without a Telegram account

```sh
cd skills/telegram-reply-guard/scripts
python3 -m unittest -v
```

## Set up one consenting test conversation

1. Create a dedicated bot using Telegram's official BotFather. Enable the Business connection support for the bot if Telegram asks for it. In Telegram's Business/Chat Automation settings, connect only that bot and only the specific test private chat. Keep any unrelated bot rights disabled.
2. Keep the bot token in a secret manager or environment variable on the machine that runs the worker. Do not send it to an assistant or put it into the plugin/archive. Obtain your Telegram numeric account ID and the connection ID from your dedicated bot's own business_connection update. Obtain the numeric chat ID from the selected test chat's business_message update. These identifiers are different; do not guess them. Review logs privately and never copy full updates or token-bearing URLs to chat. Do not run any other getUpdates consumer or webhook against this bot; the worker does not overwrite existing webhooks.
3. Copy config.example.json to config.json locally, replace the placeholders, and list exactly the permitted private chat IDs and the allowed message for each. Set TELEGRAM_BOT_TOKEN outside the shell history, then run `python3 guard.py` (dry run). Test both cases from a consenting second account: leave a message unanswered for 10 minutes and observe would_reply; then send another message and answer it yourself before 10 minutes, observing no reply decision. Also test a chat not on the allowlist. If owner-side replies are not visible through your account's actual Bot API connection, keep the bot off.
4. Only after approving the final allowlist and reply text, and after the test above succeeds, set arm_from in config.json to the current Unix timestamp, set TELEGRAM_ENABLE_LIVE=YES_I_APPROVED in the worker's environment, and run `python3 guard.py --live`. Dry and live use separate databases by default. Keep the process online and use a supervisor with restart limits for long-running use. Stop the worker or disable the Telegram Business bot connection to pause it. No restart automatically retries a send whose delivery was uncertain.
5. The 10 minutes start at the first unanswered incoming message in a burst, and the worker targets the newest eligible text in that burst. There is a last-minute update check, but Telegram does not provide an atomic check-and-send operation, so a reply at the exact same instant can race. Polling, sleep and outages can make a response later; this is not a guaranteed delivery deadline. Stale jobs are discarded. The worker rechecks that its business connection can reply before it sends and does not send if the checks are unavailable.

Telegram references: [connected business bots](https://core.telegram.org/api/bots/connected-business-bots), [Bot API](https://core.telegram.org/bots/api).

## Unread and follow-up (v0.2)

The Telegram Business Bot API does not expose a mark-unread method. This worker never calls readBusinessMessage, but cannot promise Telegram's unread badge stays unchanged after an outgoing message. It does not open a user session as a workaround.

After any confirmed live auto-reply, the worker records a local follow-up. Run `python3 guard.py --followups` to see chat aliases and send times without connecting to Telegram. A later manual reply observed from the owner clears the follow-up. If a custom live database path was used, pass it with --state.

Optional: set notify_owner to true only if the owner wants a separate notification. First open the bot's own private Telegram chat and press Start; then configure a short alias for each selected chat under labels. Only after a confirmed live auto-reply, the bot DMs the verified owner ID with that alias and a request to check the original chat. No message content is copied. Dry run sends no notices. If Telegram rejects the owner notice or the result is uncertain, it is not retried automatically; the follow-up remains in SQLite. Review the exact customer-facing text and the notice preference before going live. The sample text avoids promising a response in a few minutes unless you actually want to make that commitment.
