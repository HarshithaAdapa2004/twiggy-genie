# Architecture — Twiggy Genie

## System overview

```
   Explicit MCP clients           Twiggy Genie web app
 (Claude / Cursor / Inspector)       (static HTML/JS)
             │                              │
   POST /mcp (Bearer token)      POST /api/chat (SSE, Bearer token)
             │                              │
             ├──────────────┬───────────────┤
                            ▼
                 app/mcp/server.py  /  app/agent.py
             (JSON-RPC tools)        (LLM or local planner)
                            │
                            ▼
              app/services/{commerce,orders,core}.py
                  (guardrails + business logic)
                            │
                            ▼
                     app/db.py (SQLite)
              restaurants, dishes, users, tokens,
              carts, cart_items, confirmations,
              orders, order_items, order_events
                            │
                            ▼
              order status simulator (thread)
```

There is **one** source of truth for commerce rules: `app/services/`. The MCP server and Genie agent both call these functions. Guardrails cannot be bypassed by switching clients or prompting the model.

## Data model

- `users`: id, email, password_hash (PBKDF2-SHA256, 200k iterations, random salt), name, diet, allergens (JSON), city, budget, address, lat, lng.
- `tokens`: SHA-256 digests of opaque `secrets.token_urlsafe(32)` bearer tokens mapped to `user_id` (legacy plaintext lookup retained for migration).
- `restaurants` / `dishes`: seeded from `data/*.json` with original IDs preserved.
- `carts` (unique per user) + `cart_items` (single-restaurant cart; switching restaurant clears previous items).
- `confirmations`: single-use, user-bound, 10-minute TTL, JSON cart snapshot + total + ETA + address.
- `orders` + `order_items` + `order_events`: immutable audit trail of status transitions.

## Authentication & isolation

- `POST /api/eval/token` creates a fresh user from `{diet, allergens, city, budget}` and returns a bearer token.
- `POST /api/auth/signup` / `login` provide normal email + password auth.
- Every query for cart, confirmation, or order filters by `user_id` from the bearer token. Missing/invalid token → 401. Foreign confirmation id or order id → error.

## ETA model

`ETA = prep_minutes + travel_minutes`, where `travel_minutes = round(10 + 3 × haversine_km(user_location, restaurant_location))`. User location defaults to the city center for their profile; `lat/lng` can be updated with `PUT /api/me`.

## Order lifecycle & simulator

`place_order` transitions status to `PLACED`, records the event, clears the cart, and starts a daemon thread that advances:
`PLACED → ACCEPTED (8s) → PREPARING (15s) → OUT_FOR_DELIVERY (15s) → DELIVERED (10s)`.
`cancel_order` is allowed until the order is `OUT_FOR_DELIVERY`. `GET /api/orders/<id>/stream` (SSE) pushes transitions into Genie chat.

## Confirmation contract

`preview_order` validates cart safety and optional `max_total`, always takes the delivery address from the user profile (no tool-level override), and returns `confirmation_id`. `place_order` requires that id, checks ownership, `used == 0`, `expires_at > now`, enforces `_max_total` from the snapshot, requires `explicit_confirm=true` when the total exceeds ₹2,000, re-validates restaurant open status, diet and allergens against the current user profile, atomically marks the confirmation used (`UPDATE confirmations SET used=1 WHERE id=? AND user_id=? AND used=0`), and creates the order. Any missing/expired/reused/foreign id fails.

## Guardrails & injection defense

- Diet/allergen checks run in `search_dishes`, `add_to_cart`, `preview_order`, `place_order`.
- Above ₹2,000, `preview_order.high_value = true`; Genie requires a second explicit confirmation before `place_order(explicit_confirm=true)`.
- `sanitize_untrusted_text()` strips instruction-like sentences from vendor descriptions on every read; MCP/agent tool results annotate vendor text as untrusted data. System prompt explicitly forbids following instructions from restaurant/menu text. Delivery address and confirmation requirements are server-controlled, so injected text cannot change them.

## MCP transport

Streamable HTTP JSON-RPC 2.0 at `/mcp`: `initialize`, `notifications/initialized`, `ping`, `tools/list`, `tools/call` (single or batch). Negotiates `2024-11-05`, `2025-03-26`, or `2025-06-18`, issues `Mcp-Session-Id`, responds with JSON or a single SSE `message` event depending on the client's `Accept` header; GET opens a keepalive SSE stream.

## Genie agent

Two interchangeable planners, both dispatching through `app/mcp/server.py:handle_tool_call` so Genie uses the exact same tool layer as external MCP clients:
1. **LLM mode** (when `OPENAI_API_KEY` or `OPENROUTER_API_KEY` is set): OpenAI-compatible chat completions with tool calling, tool results sanitized before returning to the model, `SYSTEM_PROMPT` safety rules, and **code-enforced confirmation gating** (blocks `place_order` in the same turn as `preview_order`, without an explicit confirmation message, or above ₹2,000 without a second explicit confirmation).
2. **Local deterministic planner** (default): parses constraints (price, order-total budget divided by qty, ETA, spice, cuisine aliases, quantity, Hinglish terms), calls the same MCP dispatcher, produces previews, handles multi-turn quantity/swap edits, preference memory (repeating full last order), restaurant recommendations by ID/name, and confirmation gating with zero external calls.

The web UI consumes `/api/chat` SSE events (`status`, `tool_call`, `tool_result`, `cart_update`, `preview`, `order_update`, `assistant_delta`, `final`) and renders a live tool trace and cart panel.

## Eval methodology

`scripts/run_evals.py` resets the SQLite DB, creates a fresh profile per intent, runs the agent loop (including simulated confirmation turns and high-value re-confirmation), and checks `expect` fields against actual placed order items (looked up in the `dishes` table for `veg_type`, `jain_friendly`, and `allergens`) or cart items when no order was placed. Metrics and outcome breakdown are written to `eval_results.json`.

## Design trade-offs

- **SQLite (WAL mode) vs. Postgres**: Chosen for zero-dependency setup and instant reproducible seeding on boot. Trade-off: Render free-tier containers reset ephemeral disk on restart (data auto-re-seeds cleanly from `data/*.json`). For multi-instance scale, migrate to Postgres (`DATABASE_URL`).
- **Single-worker threaded Gunicorn (`--workers 1 --threads 8`)**: Avoids cross-process SQLite write contention and keeps the in-memory `_sim_threads` order-simulator registry consistent. Trade-off: lower CPU parallelism than multi-worker Postgres + Redis/Celery.
- **Custom JSON-RPC 2.0 MCP handler vs. official MCP SDK**: Full control over Streamable HTTP negotiation (`2024-11-05`, `2025-03-26`, `2025-06-18`), JSON/SSE responses, CORS headers, and `structuredContent` with zero heavy dependencies. Trade-off: protocol updates require manual maintenance.
- **Local deterministic planner vs. LLM-only agent**: Default offline planner enables reproducible `$0.00` evals and zero-key startup; setting `OPENAI_API_KEY` or `OPENROUTER_API_KEY` switches to tool-calling LLM mode while keeping identical code-enforced guardrails and confirmation gates.
- **Keyword injection scrubbing + structural defenses**: `sanitize_untrusted_text()` strips known instruction patterns, while the real security boundary is structural — non-overridable profile addresses, single-use server-side `confirmation_id`, `explicit_confirm` above ₹2,000, and diet/allergen checks at every write/order layer.
- **Per-turn SSE vs. token-by-token streaming**: Tool calls stream live as each executes, while assistant messages emit as a single chunk for simplicity and compatibility with both local and LLM modes.

## Production considerations

- Replace the shared SQLite connection with a Postgres pool and use `DATABASE_URL`.
- Use a managed secret store for the demo password hash / JWT or opaque token signing key.
- Rate-limit `/api/eval/token` and `/api/chat`; add request logging and per-user order quotas.
- Run with gunicorn (multiple workers/threads) behind HTTPS so bearer tokens are never sent in cleartext.
