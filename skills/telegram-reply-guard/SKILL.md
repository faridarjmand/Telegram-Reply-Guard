---
name: telegram-reply-guard
description: Help install, test, or review the offline-first ten-minute Telegram Business reply worker packaged with this plugin.
---

The plugin is a setup and testing companion, not a hosted Telegram connector. It has no Telegram account access on installation.

Run the included Python unit tests in scripts/ before suggesting live use. Use the README in the plugin archive for deployment and limitations. Default to tests or dry run. Never use an existing Telegram user session, request Telegram login codes or bot tokens in chat, broaden the allowlist automatically, connect an account, or start a live worker on your own. The user must separately approve the specific chat IDs and exact template text before any live send. Explain which steps are local; keep message text and credentials out of debugging output. Acknowledge and stop on a request to pause or disconnect.

Do not claim unread support. The worker does not mark the original chat read; it can record a local follow-up and, if explicitly enabled, send a separate private notice only to the verified owner after a confirmed live reply. The notice never contains the message body.
