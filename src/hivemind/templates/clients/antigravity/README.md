# Antigravity

1. Merge `mcp_config.json` into `~/.gemini/config/mcp_config.json` (global) or `.agents/mcp_config.json`
   (one workspace). Restart the agent panel.
2. `hivemind install-rules --target antigravity` adds the protocol to `~/.gemini/AGENTS.md` (always-on
   global rules).
3. Allow the read tools without prompts and keep writes on ask, e.g. permission rule `mcp(hivemind/*)`
   scoped to `memory_context`, `memory_search`, `memory_get`, `handoff_list`.
4. Gemini models do the main work here. Routing to Haiku/Sonnet/Opus applies to the Claude-side
   clients and to Hivemind's own optional server-side LLM features.
