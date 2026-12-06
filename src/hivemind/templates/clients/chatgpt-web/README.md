# ChatGPT web (read-only, over the internet)

ChatGPT on the web can only reach **remote** MCP servers through developer mode, and supports OAuth or no
auth, so it can't send a bearer header. Hivemind therefore puts a long random token in the URL path and
serves **read-only**.

1. `hivemind remote setup`: creates the token (OS keychain) and prints the connector URL.
2. `hivemind schedule install --remote`: keeps `hivemind --agent chatgpt-web serve --http --path-token
   --read-only --port 8765` running on 127.0.0.1 (starts at login, restarts if it stops).
3. Publish it with Tailscale Funnel (stable `https://<laptop>.<tailnet>.ts.net` name, free plan):
   install Tailscale, sign in, then `tailscale funnel --bg 8765`. `hivemind remote url` reprints the URL.
   (Cloudflare Tunnel or ngrok also work: point them at http://127.0.0.1:8765.)
4. ChatGPT → Settings → Apps & Connectors → Developer mode → add server: paste the URL, auth none.

Risks: anyone with the URL can read your memory, so it stays read-only. Rotate with
`hivemind remote setup --rotate` and stop sharing with `tailscale funnel reset`. When the laptop is
asleep or off, ChatGPT web simply can't reach it. Use the ChatGPT **desktop** app (local stdio via
`~/.codex/config.toml`) for writes.
