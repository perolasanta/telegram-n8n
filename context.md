# Chowlin — AI Engineering Context

## Purpose

Use this file as the working context for an AI making changes to this repository. It describes the code that is present in the repository, not an aspirational product specification. Verify behavior in the referenced files before making a non-trivial change.

## Product and boundaries

Chowlin is a multi-tenant Nigerian restaurant-ordering service. Customers order through:

- Telegram: QR/table ordering and optional restaurant-specific delivery bots.
- WhatsApp: Meta catalog cart submission, followed by delivery address and payment selection.

Restaurant data is isolated with `restaurant_id`. Supabase/PostgreSQL is the persistent system of record. Telegram kitchen groups receive operational order notifications for orders from either channel.

The application is an async Python service. It is deployed behind FastAPI webhooks rather than Telegram polling.

## Technology

| Area | Implementation |
|---|---|
| HTTP application | FastAPI in `main.py` |
| Telegram | aiogram 3 dispatcher and FSM in `bot.py` |
| WhatsApp | Meta Graph API, `httpx`, and Supabase-backed state in `whatsapp.py` / `whatsapp_state.py` |
| Database | Supabase Python client against PostgreSQL |
| Payments | Manual bank-transfer proof, cash/pay-on-delivery, and Telegram-only Paystack |
| Jobs | APScheduler using the `Africa/Lagos` timezone |
| Reporting | Text sales/inventory reports in `reports.py` |
| Receipts | ReportLab PDF generation in `receipt_generator.py` |
| Deployment | Docker + Compose; Nginx example config is in `nginx/` |

## Entry points and request flow

`main.py` owns the FastAPI app and routes:

| Route | Function |
|---|---|
| `POST /webhook` | Feeds updates from the shared Telegram bot into `dp`. Verifies `X-Telegram-Bot-Api-Secret-Token` with `hmac.compare_digest` when `TELEGRAM_WEBHOOK_SECRET` is set; otherwise 403. |
| `GET /webhook/whatsapp` | Meta webhook verification using `WHATSAPP_VERIFY_TOKEN`. Unchanged. |
| `POST /webhook/whatsapp` | Verifies Meta's `X-Hub-Signature-256` over the raw request body with `WHATSAPP_APP_SECRET` (403 on missing/invalid signature), then passes Meta events to `handle_whatsapp_webhook`. Status-only events are ignored. Without the secret the route accepts requests as before. |
| `POST /webhook/paystack` | Verifies Paystack HMAC (SHA-512, unchanged), confirms Paystack payments idempotently, handles rejected transfers, notifies the kitchen, deducts stock, and sends a receipt. Missing/invalid signature (or unset secret) returns 401; unparseable/non-object JSON returns 400; recognized but duplicate, ignored, mismatched, incomplete or already-handled events return 200; an unexpected exception after signature verification returns 500 with the safe reference logged so Paystack can retry confirmation (idempotent). |
| `GET /paystack/callback` | Simple browser confirmation page; it does not confirm a payment. The `reference`/`trxref` value is HTML-escaped before display. |
| `POST /webhook/delivery/{restaurant_id}` | Routes Telegram updates to a restaurant-specific delivery bot. Verifies the Telegram secret header when configured. |
| `POST /admin/paystack/subaccount/{restaurant_id}` | Creates a Paystack subaccount using the restaurant's `commission_percentage` (default 0) as Paystack `percentage_charge`; requires `X-Admin-Key` (missing or wrong key returns HTTP 401). Previously it used the now-unused `PAYSTACK_COMMISSION_PERCENTAGE` env value (default 0); this affects subaccounts created from now on. |
| `POST /admin/whatsapp/resync-catalog/{restaurant_id}` | Pushes mapped item availability and visibility to the tenant's Meta catalog; requires `X-Admin-Key` (401 on missing/wrong key), and returns attempted/synced/failed counts, catalog id, request shape, retry attempts, visibility support, and up to five safe Meta errors. |
| `POST /admin/reload-delivery-bots` | Loads/removes dedicated delivery bots and re-registers new ones with the Telegram secret when configured; requires `X-Admin-Key` (401 on missing/wrong key). |

All three admin routes use `hmac.compare_digest` for `X-Admin-Key` and share an in-memory limiter: a missing or wrong key returns HTTP 401, five failed attempts per client (first `X-Forwarded-For` value, otherwise `request.client.host`) per ten minutes return HTTP 429 with `Retry-After`. A correct key is never throttled and clears that client's failures.
| `GET /` | Health response. |

On startup the service creates the shared outbound HTTP clients, logs a single warning for each unset optional webhook secret, sets the shared and dedicated Telegram webhooks (including `secret_token` when configured), loads delivery bots, starts the scheduler, and starts an n8n heartbeat task. Scheduled work sends daily reports at 21:00 WAT, weekly reports Monday 08:00 WAT, expires subscriptions shortly after midnight, sends expiry warnings at 09:00 WAT, and prunes WhatsApp processed-message ids at 03:30 WAT. On shutdown the shared clients are closed.

## Repository map

| File | Responsibility |
|---|---|
| `bot.py` | Shared Supabase client, aiogram dispatcher, Telegram customer flow, kitchen actions, inventory, payment, Paystack helpers, reports, and delivery-bot support. This is the largest and most coupled module. |
| `staff_guard.py` | Cached staff-id lookup, staff-context middleware, and the staff command/callback allow lists that keep staff out of the customer ordering flow. |
| `command_menus.py` | Pure per-role command-list builders, a chat/role menu plan, and the `apply_command_menus()` calls that push those scopes to each bot token. |
| `main.py` | FastAPI lifecycle, webhook endpoints, scheduler, Paystack webhook handling. |
| `whatsapp.py` | WhatsApp webhook parsing, catalog-cart conversion, address collection, payments, proof download, and kitchen handoff. |
| `whatsapp_state.py` | `WhatsAppState`, an async-shaped FSM adapter backed by `whatsapp_sessions`. |
| `reports.py` | Daily/weekly reports and inventory summary. |
| `receipt_generator.py` | Builds a PDF file under `/tmp`; callers are responsible for sending/deleting it. |
| `migrations/` | Additive database migrations. Migration 010 creates WhatsApp-specific tables/columns. |
| `generate_qr_codes.py` | Creates QR code images for table `public_code` values. |
| `catalog_csv_generator.py` | Helper for generating catalog CSV data. |
| `docker-compose.yml`, `Dockerfile` | Container deployment configuration. |

Other Python files in the repository may be experiments or utilities. Do not assume they are runtime imports without checking the deployment files and imports.

## Data model

The base tables predate the migration folder. The following is the application-level model used in code; migrations are authoritative for later additions.

| Table | Important fields / role |
|---|---|
| `restaurants` | Tenant, manager and kitchen Telegram ids, subscription fields, bank details, kitchen-board state, optional delivery bot token, delivery fee/pickup configuration, Paystack configuration, `commission_percentage` (optional, nullable, default 0), WhatsApp credentials and entitlement (`whatsapp_addon_enabled`, `whatsapp_addon_expires_at`, `whatsapp_display_number`), `pay_on_delivery_enabled`, optional landing-page branding (`brand_color`, `logo_url`), `dispatch_group_id` (rider dispatch Telegram group), and `whatsapp_catalog_id` (Meta catalog for availability sync). |
| `restaurant_tables` | Tenant table/Qr mapping: `public_code`, `table_number`, active status, optional `menu_filter`. `NULL` or `EXTERNAL` represents external delivery/pickup ordering. |
| `menu_categories` | Tenant categories with active flag and display order. |
| `menu_items` | Tenant category items: price, availability, inventory fields, image URL, and `item_type` (`simple` or `composite`). |
| `orders` | Restaurant/table/customer/order totals, payment and fulfilment states, delivery data, inventory flag, source channel, customer contact, kitchen ticket references (`kitchen_message_id`, `kitchen_message_text`), and dispatch tracking fields (`dispatch_sent_at`, `dispatch_sent_by`). |
| `order_items` | Snapshotted menu item quantity, unit price, and subtotal. |
| `payments` | Bank-transfer/Paystack payment records and provider references. For new Paystack rows, `amount` (the expected amount used for verification) equals `charged_amount`; `order_total`, `fee` and `commission` record the pre-fee order total, Paystack fee and optional Chowlin commission. |
| `delivery_zones` | Per-restaurant active named delivery fees. |
| `modifier_groups`, `modifier_options` | Choices for composite menu items. |
| `order_item_modifiers` | Snapshots selected modifier quantities and prices for an order item. |
| `whatsapp_sessions` | Composite primary key `(phone_number, restaurant_id)`, current state, JSONB session data, timestamp. |
| `menu_item_catalog_map` | Maps Meta catalog retailer ids to Chowlin menu items and restaurants. |
| `whatsapp_processed_messages` | Idempotency table: stores processed Meta `message_id` values to prevent duplicate order creation on webhook retries. |

### Important persistence rules

- `create_order_in_db()` in `bot.py` is intentionally channel-agnostic. Both Telegram and WhatsApp call it. Preserve that interface when adding a channel feature.
- It validates tracked inventory before insertion and creates `order_items` plus modifier snapshots when present.
- Cash orders are stored as `payment_status = confirmed`; bank transfer, pay-on-delivery, and Paystack begin pending.
- Migration 015 adds `restaurants.pay_on_delivery_enabled` with default `false` for new restaurants and backfills existing restaurants to `true` once, only when the column is first created.
- Payment availability is order-type-specific: dine-in and pickup may use cash, bank transfer when bank details exist, and Paystack when enabled; they never offer pay-on-delivery. Delivery may use bank transfer when bank details exist, Paystack when enabled, and pay-on-delivery when `pay_on_delivery_enabled` is true; it never offers Cash Payment. Cash on delivery is represented by the Pay on Delivery method.
- `/set_pod <restaurant_id> on|off` is admin-only and updates `pay_on_delivery_enabled` for that restaurant.
- `/set_branding <restaurant_id> <#hex> [https-logo-url|none]` is admin-only. `brand_color` must be a six-digit hex color; `logo_url` is optional, HTTPS-only, and under 500 characters. The optional logo argument sets or clears `logo_url`, and omission leaves the current logo unchanged. Landing pages use a neutral `#1F2937` fallback for invalid stored colors and omit invalid logo URLs.
- `deduct_order_inventory(order_id)` calls the PostgreSQL function from migration 003. That function only deducts confirmed orders and is idempotent through `orders.inventory_deducted`.
- In the current implementation, cash and pay-on-delivery flows call inventory deduction immediately. For pay-on-delivery, the database function does not deduct because that payment remains pending.
- All customer-visible money is Nigerian naira (`₦`). Use `Decimal` or database numeric values for new money calculations when practical; do not introduce float rounding errors.

### Paystack fee pass-through (shared by card and Instant transfer)

- `compute_paystack_charge(order_total, channel, commission_percentage=None)` in `paystack_transfer.py` is the single money calculation — and the only source of the amount sent — for both channels and both flows (hosted checkout card and Charge API instant transfer). There are no other fee/gross-up helpers on any path. It returns a `PaystackCharge` with Decimal naira values and int kobo values. Money is `Decimal` end to end; kobo ints are created only for the Paystack request.
- Paystack fee constants are in one place there, sourced from paystack.com/pricing (Nigeria local cards and Pay with Transfer, exclusive of VAT, verified 2026-11-29): rate `0.015`, flat `₦100`, waived when the charged amount is below `₦2,500`, capped at `₦2,000`. Card and transfer use the same constants but keep separate per-channel config entries. `PAYSTACK_COMMISSION_PERCENTAGE` is unused (deployed value 1.5 has no effect).
- `paystack_fee(A)` on a charged amount `A`: `0.015 × A` when `A < 2,500`, otherwise `min(0.015 × A + 100, 2000)`, rounded up to the next kobo. Gross up as before (`order_total / 0.985`, `(order_total + 100) / 0.985`, or `order_total + 2000` at the cap), then **round A up to the next whole naira** and re-check with the real fee function that `A − fee(A) ≥ order_total`, stepping up by whole naira if needed (matters near the ₦2,500 waiver). Examples: ₦5,400 → ₦5,584; ₦2,600 → ₦2,742. The `amount` sent is always a multiple of 100 kobo.
- Chowlin takes **no commission by default**. Commission is only the optional `restaurants.commission_percentage` (missing/null/0 means exactly ₦0), computed as `order_total × commission_percentage / 100` and rounded to kobo.
- Both hosted checkout and Charge API requests send `amount = charged_amount` in integer kobo, the restaurant `subaccount`, `transaction_charge = A − order_total + commission` in kobo (the flat amount kept by the main account), and `bearer = "account"`. The subaccount receives `A − transaction_charge = order_total − commission`; with zero commission it receives exactly the order total, and the main account keeps the leftover after Paystack's fee.
- **Every payment start is guarded:** the payment row is persisted before the initialize/Charge call, and `assert_paystack_amount()` re-reads that tenant-scoped row and refuses to call Paystack unless the integer kobo about to be sent equals the stored `charged_amount` kobo. On mismatch it logs ERROR, cancels the pending order and tells the customer "We could not start this payment. Please try another payment method." One INFO line per start records order id, order total, fee, charged amount, transaction charge, kobo sent, channel and card/transfer flow (no secrets).
- `orders.total_amount` (the order total shown in receipts, kitchen tickets, reports and inventory) is unchanged: the fee is never added to the order.
- `build_payment_breakdown_text()` renders whole-naira "Order total / Payment processing fee (A − order total) / Total to pay" lines from the shared charge for both Telegram and WhatsApp; instant-transfer details and `build_order_status_text()` show the same whole-naira total as the amount to transfer.
- New Paystack payment rows store `amount` and `charged_amount` as the rounded charged amount plus `order_total`, `fee` (the computed `paystack_fee(A)`) and `commission`; the confirmation check is still an exact kobo comparison against the stored amount. `confirm_paystack_payment()` prefers `charged_amount`, falls back to legacy `amount` and finally to `orders.total_amount`. A genuine mismatch claims `needs_review` once, alerts the manager once and blocks confirmation/kitchen/inventory; if the payload reports a requested amount and the excess is roughly the Paystack fee, the alert gains one line about Paystack adding the fee on top (dashboard fee settings) and an ERROR is logged.
- After a successful confirmation, an optional `data.fees` is compared with the stored computed fee; a difference over ₦1 logs WARNING and sends one owner-only alert to `ADMIN_TELEGRAM_ID` (channel, method, order id, both fees and a pricing-constants reminder), at most once per 24 hours per method. Missing fees are skipped and confirmation is never blocked or delayed.
- Refunds default to the charged amount the customer actually paid; Paystack does not return its processing fee on refunds. The mismatch "Refund received amount" action still uses the received amount.

## Telegram functionality (implemented)

### Customer ordering

1. `/start <public_code>` resolves an active table QR code, verifies the restaurant subscription, and initializes an aiogram FSM session.
2. Table QR codes start a dine-in order. External QR codes start delivery/pickup selection. Dedicated delivery bots start a delivery session without a QR code and only offer pickup when `pickup_enabled` is true.
3. Delivery accepts typed addresses or Telegram locations. Telegram attempts reverse geocoding with Nominatim and asks the customer to confirm a shared location.
4. Customers browse active categories and available items, choose quantities, manage/clear a cart, and confirm the order.
5. Composite items use a shortened guided flow on both channels. Required groups with exactly as many available options as their minimum are auto-selected, optional groups sit behind one "Add extras?" question, quantity has 1/2/3 buttons (typed numbers still work), and one summary message ends with Add to cart / Change. A prior order of the same item for the same tenant/customer whose options are all still available offers "Same as last time". Selections are still persisted in `order_item_modifiers` in the original shape; see the composite subsections below.
6. Payment choices follow the shared order-type rule: dine-in/pickup offer cash, bank transfer when bank details exist, and enabled Paystack; delivery offers bank transfer when configured, enabled Paystack, and Pay on Delivery only when the restaurant enables it. Cash Payment is never offered for delivery.
7. Customers can use `/cancel`, `/history`, `/status`, and reorder from history after availability checks. Telegram sends PDF receipts after applicable orders and after confirmed Paystack webhooks.

### Kitchen and manager operations

- Every submitted order is sent to the restaurant kitchen Telegram group. Bank-transfer orders contain proof plus confirm/reject controls; other orders contain preparing/ready/dispatch controls.
- `build_kitchen_keyboard(order, payment)` is the single source of kitchen ticket buttons. It derives controls from current database state only: a pending/review bank transfer shows confirm/reject, a rejected transfer shows none, an unconfirmed Paystack order shows none, `pending`/`received` shows Preparing, `preparing` shows Ready, and `ready` shows Send to Rider only for delivery orders whose `dispatch_sent_at` is null. Every ticket creation, status handler, dispatch handler, and `/order` re-post uses it; callback ids are unchanged (`confirm_pay_`, `reject_pay_`, `preparing_`, `ready_`, `dispatch_`). The live board is a text-only message and has no per-order keyboard.
- Kitchen/dispatch callbacks (`confirm_pay_`, `reject_pay_`, `preparing_`, `ready_`, `dispatch_`, `delivered_`) call `callback.answer()` before database or Telegram work; stale "query is too old" answers are ignored.
- `preparing_` and `ready_` are idempotent and forward-only. A repeated `preparing_` tap leaves the status unchanged, re-renders the current keyboard, and answers "Already marked preparing"; repeated `ready_` answers "Already marked ready". `ready` can never become `preparing`. Status changes still use atomic claims (`claim_order_status`), and dispatch/delivered keep their `dispatch_sent_at`/`order_status` claims.
- Ticket edits go through `edit_kitchen_ticket()` / `_edit_message_with_retry()`: one retry on network/timeout/`TelegramRetryAfter` (wait capped at 10 seconds), "message is not modified" counts as success, and any other failure posts a fresh ticket with the current keyboard and logs a WARNING with the order id.
- `/order <id>` (accepts `9A15`, `#9a15`, case-insensitive) is available to the kitchen group and the restaurant manager. It resolves the tenant from `restaurants.kitchen_chat_id` or `manager_telegram_id`, searches only that tenant's orders by `order_short_id`, and posts a fresh ticket. Unknown ids and another tenant's ids return not-found; multiple matches show up to five `orderpick_` buttons. `/pending` mentions the command.
- The sent kitchen message id and exact text/caption are saved to `orders.kitchen_message_id` and `orders.kitchen_message_text`. When a customer cancels an eligible WhatsApp order, the bot edits that ticket to mark it cancelled; if no saved message is available or editing fails, it sends a separate cancellation notice. The kitchen board is then refreshed.
- Delivery orders show a "Send to Rider" button (`dispatch_`). An atomic claim prevents duplicate sends; the kitchen button is removed once sent and released if the dispatch message fails. The rider's `delivered_` action is likewise idempotent and removes its button.
- Kitchen status actions update the order and notify customers (Telegram or WhatsApp via `notify_order_customer()`). A pinned live board tracks pending, preparing, and recent ready orders. A manager rush alert is sent once per day above `RUSH_HOUR_PENDING_THRESHOLD`.
- Kitchen commands include `/pending`, `/board`, `/order`, `/menu`, and `/restock`; menu controls toggle item availability and composite-option availability.
- Manager/reporting commands include `/daily_report`, `/weekly_report`, `/monthly_report`, `/register_manager`, and `/set_manager`. `/activate` is restricted by `ADMIN_TELEGRAM_ID`.
- Delivery staff configuration commands include `/set_delivery_fee` and `/add_zone` in the kitchen group.

### Callback authorization

`authorize_callback(callback, restaurant, role)` in `bot.py` is the single identity check for every order/payment callback on both the shared bot and the delivery bots. The tenant is resolved from the order/payment row referenced by the callback id (then its `restaurant_id`); it is never taken from the callback text or the receiving chat. A denial answers `Not authorised` with an alert, logs a WARNING with user id, chat id and callback prefix (no secrets), and changes nothing. Roles:

| Role | Callbacks | Allowed when |
|---|---|---|
| `kitchen` | `preparing_`, `ready_`, `dispatch_`, `confirm_pay_`, `reject_pay_`, `orderpick_`, `psfulfil_` (plus any similar order-status action) | `callback.message.chat.id == restaurants.kitchen_chat_id` or `callback.from_user.id == restaurants.manager_telegram_id` |
| `manager` | `psaccept_`, `psmrefund_`, `psrefund_`, `pslaterefund_`, `pslatedismiss_`, `psfullrefund_` (money/refund/review actions) | `callback.from_user.id == restaurants.manager_telegram_id`; for a manager-less restaurant, the kitchen chat is allowed instead and a WARNING is logged |
| `rider` | `delivered_` | `callback.message.chat.id == restaurants.dispatch_group_id` |
| `customer` | `pcheck_`, `tcx_`, `tcy_`, `reorder_` (order-tied cart/payment/cancellation callbacks) | `callback.from_user.id == orders.telegram_user_id` |

Callbacks without an order or payment reference are deliberately untouched: customer browsing/cart/payment-choice callbacks (`order_type_*`, `address_*`, `main_menu`, `cat_`, `item_`, `qty_`, `custom_`, `view_cart`, `clear_cart`, `confirm_order`, `zone_`, `mod_*`, `modqty_*`, `tcn`, `pay_*`) and staff menu controls (`rsi_`, `kmc_`, `kmt_`, `kmb_`, `kmadm_`, `toggle_mod_opt:`, `noop`). The earlier generic `psrefund_` handler remains manager-authorized; see the Late payment and Stock conflict sections below for the newer single-use alerts. WhatsApp bank-transfer proof conflicts are still notification-only (`send_stock_conflict_to_kitchen()` posts the proof and shortages to the kitchen and tells the customer to keep the receipt, without creating an order); the decision buttons described below apply to confirmed Paystack orders.

### Staff guard

`staff_guard.py` keeps staff out of the customer ordering flow. Staff ids are the Telegram ids in `restaurants.kitchen_chat_id`, `restaurants.manager_telegram_id` and `restaurants.dispatch_group_id` across all tenants. One `restaurants` select collects all three columns in an `asyncio.to_thread` call and the result is cached in-process for 60 seconds; on a Supabase error the warning is logged and the last cached set (empty on a first-call failure) keeps being used. `is_staff(supabase, chat_id=None, user_id=None)` is the shared lookup, also used by the customer-message send sites.

A non-private chat (group/supergroup) is always staff context, as is a private chat from a known staff user id. `StaffGuardMiddleware` is registered as an outer middleware on both `dp.message` and `dp.callback_query` in `bot.py` right after the shared Supabase client is created. The shared bot and every dedicated delivery bot feed this same `Dispatcher` (`/webhook` and `/webhook/delivery/{restaurant_id}`), so the delivery bots need no separate registration.

In staff context everything is silently dropped unless it is: a staff command (`/pending`, `/board`, `/order`, `/menu`, `/restock`, `/daily_report`, `/weekly_report`, `/monthly_report`, `/register_manager`, `/set_manager`, `/activate`, `/set_delivery_fee`, `/add_zone`, `/set_pod`, `/set_branding`, `/set_whatsapp_addon`; the `/cmd@botname` form is accepted), a callback whose data starts with a staff prefix (`confirm_pay_`, `reject_pay_`, `preparing_`, `ready_`, `dispatch_`, `delivered_`, `orderpick_`, `psaccept_`, `psmrefund_`, `psrefund_`, `pslaterefund_`, `pslatedismiss_`, `psfulfil_`, `psfullrefund_`, `rsi_`, `kmc_`, `kmt_`, `kmadm_`, `kmb_`, `toggle_mod_opt:`, `noop`), or a message in the staff FSM state `OrderStates.waiting_for_restock_quantity`. Dropped callbacks are answered once with no text so Telegram stops the spinner; dropped messages get no reply. Customer cart/order callbacks are deliberately not allow-listed. `/register_manager` and `/set_manager` are standalone commands and do not depend on a `/start` payload.

Customer-facing Telegram messages to staff ids are suppressed at the send sites too: `notify_order_customer()` and receipt sending (`send_receipt_to_customer()` via `send_order_receipt()` and `try_send_receipt_after_order()`) log at INFO and return without raising when the target `telegram_user_id` is staff. The Paystack webhook receipt steps in `main.py` apply the same skip. Kitchen notifications and dispatch alerts are unchanged.

Drops are still silent to the user but diagnosable in the logs: every dropped Message or CallbackQuery emits one INFO line `STAFF_GUARD drop kind=<message|callback> chat_id=<id> chat_type=<type> user_id=<id> reason=<group_chat|staff_user|staff_chat_id|not_allowed_command|not_allowed_callback> data=<command name or callback data, max 40 chars>`. `reason` names the precise trigger (the staff-context condition when there is no command/callback data, otherwise the allow-list failure); message bodies are never logged. Each successful staff-id refresh logs `STAFF_GUARD refreshed count=<number of ids>` at DEBUG (the `drop` line stays at INFO) without the id values. Null, blank, whitespace-only and zero ids are ignored on both the refresh and comparison sides, and in a private chat (where `chat.id == from_user.id`) a matching id is attributed to the staff user rather than a staff chat id, so a normal customer is not misclassified.

### Command menus

`command_menus.py` gives each role its own Telegram command list; it is cosmetic only, because `staff_guard.py` still enforces who may run a command. Menus are **per bot token**: `main.on_startup()` applies them in `asyncio.create_task()` calls to the shared bot and to every dedicated delivery bot in `delivery_bots`, and `POST /admin/reload-delivery-bots` applies them to each newly loaded bot. A successful `/register_manager` or `/set_manager` triggers a targeted refresh for that restaurant on the shared bot and its delivery bot. Null, blank and zero ids are skipped. Every Telegram call goes through `call_with_retry_after()` with its own try/except: a failure logs one WARNING with chat id and exception type and is otherwise ignored, so rate limits or a manager who never started the bot cannot break startup.

- Customer: `BotCommandScopeAllPrivateChats` with only `/start`, `/cancel`, `/history`, `/status`, `/cancel_order`. The `BotCommandScopeDefault` and `BotCommandScopeAllGroupChats` lists are deleted so groups never inherit customer commands.
- Kitchen: `BotCommandScopeChat(chat_id=kitchen_chat_id)` with `/board`, `/menu`, `/order`, `/pending`, `/restock`.
- Manager: `BotCommandScopeChat(chat_id=manager_telegram_id)` with `/daily_report`, `/weekly_report`, `/monthly_report`, `/order`, `/pending`, `/register_manager`.
- Admin: `BotCommandScopeChat(chat_id=ADMIN_TELEGRAM_ID)` with `/activate`, `/add_zone`, `/set_branding`, `/set_delivery_fee`, `/set_manager`, `/set_pod`, `/set_whatsapp_addon`; when the admin id is also a manager, the menu is the union of the admin and manager lists. `/set_delivery_fee` and `/add_zone` are admin-only in their handlers (they check `ADMIN_TELEGRAM_ID`), despite older notes calling them kitchen commands.
- Dispatch group: no commands. `dispatch_group_id` gets no menu; any stale chat-scoped list there is removed with `delete_my_commands(scope=BotCommandScopeChat(...))`.

### Check payment (Telegram, shared and delivery bots)

`check_instant_transfer()` in `bot.py` is the single `pcheck_` handler. Both
`POST /webhook` and `POST /webhook/delivery/{restaurant_id}` feed the same
`dp`, so every delivery bot uses this one function. It answers the callback
with "Checking payment..." as its first await, so the Telegram spinner stops
immediately; a stale "query is too old" error is ignored. Repeat taps for the
same payment are ignored with "Still checking..." while an in-memory
`_PAYMENT_CHECK_IN_PROGRESS` set (keyed by the Paystack reference) holds the
check; the entry is always removed in a `finally` block. Verification and all
Supabase reads on this path run inside a 12-second `asyncio.wait_for`, with the
synchronous Supabase reads moved into `asyncio.to_thread` so they do not block
other updates. The handler is wrapped so every path ends visibly: on timeout
or any exception it replies "We could not check your payment right now. Try
again in a minute or send /status." and logs a WARNING containing the order id
and exception type only (no secrets). The successful answer uses the shared
`build_order_status_text()`; a final status (`confirmed`, `rejected`, `expired`,
`cancelled`) also edits the original message through `_edit_message_with_retry`
to append that status and remove the Check payment button. Tenant scoping is
preserved: delivery-bot lookups add `restaurant_id` when available and all
later reads are scoped by the order's `restaurant_id`.
`tests/test_check_payment_callback.py` covers acknowledgement order, timeout,
exceptions, repeat taps, button removal and shared/delivery registration.

### Composite ordering (both channels, shortened)

The old one-group-at-a-time walk has been compressed. Both channels now re-fetch
`modifier_groups`/`modifier_options` at the start of each unit and at every step,
auto-select any required group whose available options equal its minimum, ask
optional groups only behind one **Add extras?** question, and finish with a
single summary (**Add to cart** / **Change**) instead of adding silently. If a
required group has no available options, the customer is told the item cannot be
ordered and offered Continue/Cancel for the rest of the cart. Quantity is chosen
with 1/2/3 buttons (typed numbers still accepted) and a multi-select group's
**Done** row/button appears only after its minimum is met; the maximum still
stops selections. A previous order of the same item for the same tenant and
customer, scoped by `restaurant_id` plus `customer_contact` (WhatsApp) or
`telegram_user_id` (Telegram) and order channel, is looked up in one bounded
query; if all of its saved options are still available, **Same as last time** /
**Customise** is asked first, with the choices shown in plain text. Otherwise
the unavailable option names are shown and the customise flow continues.

`modifier_groups`, `modifier_options` and `order_item_modifiers` have no
`restaurant_id` column (migration 009). Every composite query therefore scopes
through the parent `menu_items` row: verify `menu_items.id` plus
`restaurant_id`, then read `modifier_groups` by `menu_item_id` and
`modifier_options` by `group_id`. Previous-choice lookups filter the parent
`orders` row by tenant/customer and read the nested order items; they never
filter the modifier tables. Any database error while loading groups shows
"Something went wrong loading this item. Please try again or pick another
item." with an ERROR log containing item id and restaurant id and leaves the
cart unchanged; a failed same-as-last lookup silently falls back to customising.

Each group prompt now starts with a short bold instruction built from the
group name and its min/max rules — e.g. *Choose 1 for Protein* or *Choose up to
3 Sides* — and a "Step N of M" counter when the number of groups is known.
WhatsApp uses single asterisks in the list body (1024-char body, 24-char row
titles, 72-char descriptions); Telegram uses HTML `<b>...</b>` with
`html.escape` on dynamic names and `parse_mode="HTML"` on those composite
messages only. Callback and reply ids are unchanged.

- WhatsApp states: `configuring_modifiers`, `entering_modifier_qty`,
  `confirming_repeat`, `confirming_extras`, `confirming_unavailable`,
  `confirming_composite`. Reply ids: `repeat_same`, `repeat_custom`,
  `extras_yes`, `extras_no`, `unavailable_continue`, `unavailable_cancel`,
  `composite_add`, `composite_change`, `mod_back`, `qty:1..3` alongside the old
  `mod:<group>:<option>`, `mod_done`, `mod_skip`, `mod_more`.
- Telegram states: `CompositeOrderStates.walking_groups`, `entering_quantity`,
  `confirming_repeat`, `confirming_extras`, `confirming_summary`. Callback ids:
  `crepeat_same`, `crepeat_custom`, `cextras_yes`, `cextras_no`, `cadd`,
  `cchange`, `mod_back` alongside the old `mod_pick:<id>`, `modqty_*`,
  `mod_skip`, `mod_group_done`, which are still handled in their original state;
  from any other state those old buttons get "Please start again". All callbacks
  are well under Telegram's 64-byte limit.
- Final `build_authoritative_cart()` validation, `MAX_COMPOSITE_UNITS`, the
  `cart[item].modifiers` shape and `create_order_in_db()` are unchanged.
  `tests/test_composite_fast_flow.py` covers the shortened counts, auto-select,
  extras gating, same-as-last availability, pagination limits, Back/Done/max,
  reply-id validation, summary length, unchanged shape and old Telegram ids.
  `tests/test_composite_schema_scope.py` uses a strict schema-derived fake client
  to verify tenant scoping, friendly DB failures, bold instructions, step
  counters and Meta limits.

### Late payments (charge.success after expiry or cancellation)

`_claim_late_payment_and_alert()` in `main.py` runs inside
`confirm_paystack_payment()` after amount verification. When the stored payment
status is `expired` or the order is already `cancelled`, an atomic
`update ... where status = <current>` with a selected row claims the case once
and moves the payment to the review status `late_payment`; repeat webhooks and
repeat taps find no row to claim and produce no second alert or kitchen order.
One alert goes to `manager_telegram_id`, or the kitchen group when no manager is
configured, through `get_bot_for_order()`. It carries the short order id,
amount, method, channel and `_alert_customer_text()` output (WhatsApp contacts
stay plain text; Telegram uses a `tg://user?id` link, never as a phone number),
plus single-use **Refund** (`pslaterefund_`) and **Dismiss** (`pslatedismiss_`)
buttons; the buttons are stripped on any tap. Refund is `manager`-authorized and
hands its claim directly to `refund_paystack_payment(expected_status="late_payment")`
with the customer text "Your payment arrived after your order expired. A refund
of ₦X has been initiated. It can take a few business days." — it never claims
the money has arrived. A provider failure releases the claim and tells the
manager to refund from the Paystack dashboard. Dismiss is `manager`-authorized,
sets status `reviewed` only and sends no messages.

### Stock conflicts on confirmed Paystack orders

After the payment is confirmed, `_find_stock_conflicts()` first verifies that
the order belongs to the restaurant (`orders.id` plus `orders.restaurant_id`),
then reads `order_items` by `order_id` only — `order_items` has no
`restaurant_id` column. A tracked item that is unavailable or short, or a
failed inventory deduction, triggers
`_claim_stock_conflict()` (atomic `confirmed -> needs_review` claim with
`refund_reference = "stock_conflict"`). The payment stays confirmed at the
order level, but the normal kitchen order, receipt and customer confirmation are
skipped. The kitchen group receives one **Stock conflict** alert with the
shortages, order summary and single-use **Fulfil anyway** (`psfulfil_`,
`kitchen` role) and **Full refund** (`psfullrefund_`, `manager` role) buttons;
the customer gets one "An item in your order just ran out. The restaurant is
reviewing and will contact you shortly." notice via `notify_order_customer()`
on the originating bot. Fulfil anyway claims once and calls
`run_post_confirmation_flow()` exactly once (kitchen, channel-correct customer
notification, receipt, board refresh) without re-running inventory deduction.
Full refund claims once through the shared refund helper with
`expected_status="needs_review"` and `expected_marker="stock_conflict"`, then
cancels the order with `cancel_pending_order(..., allow_confirmed_online=True)`
— which restores inventory only when `orders.inventory_deducted` is true — and
sends channel-correct "item ran out / refund initiated / few business days"
wording. The normal path uses the same `run_post_confirmation_flow()`.

Every step after the atomic payment claim is isolated by `_post_confirm_step()`:
stock check, stock-conflict claim/alert/notice, inventory deduction, restock
alert, kitchen notification, customer notice, receipt, board refresh and the
fee-drift task each run in their own `try`/`except`, logging an ERROR with the
step name, order id and reference. A failing step never prevents the others;
the kitchen notification is always attempted before receipt and board refresh,
and the webhook returns 200 once the claim succeeded and the steps were
attempted. `tests/test_payment_alerts.py` covers both flows, duplicate webhooks,
single-use buttons, role denials, the refund-failure release, originating-bot
routing, a strict-schema `order_items` fake, a failing stock check and a failing
receipt. No CHECK constraint on `payments.status` appears in `migrations/`; the
review status values used (`late_payment`, `reviewed`, `needs_review`) are
therefore handled in application code with no schema change.

## WhatsApp functionality (implemented)

WhatsApp is not a Telegram UI clone. It begins when Meta sends an `order` message after a customer adds catalog items and sends the catalog cart.

1. `handle_whatsapp_webhook()` identifies the restaurant by the receiving `whatsapp_phone_number_id`. Incoming messages are deduplicated via `whatsapp_processed_messages` (`already_processed()`).
2. Catalog `product_retailer_id` values are resolved through `menu_item_catalog_map`; mapped items form the cart.
3. When `pickup_enabled` is true, the customer is offered delivery or pickup via an interactive list. Delivery proceeds to address collection; pickup skips directly to payment.
4. Delivery fee is applied based on `delivery_fee_type`: flat fee is applied automatically; zone-based fee presents an interactive zone picker (capped at `MAX_WHATSAPP_LIST_ROWS`). `handle_unusable_zone_config()` falls back to flat fee or pickup when zone config is broken.
5. The customer provides a typed delivery address or WhatsApp location pin. Coordinates are stored; no reverse geocoding or confirmation screen is implemented.
6. Interactive payment choices use the shared order-type rule: dine-in/pickup offer cash, configured bank transfer, and enabled Paystack; delivery offers configured bank transfer, enabled Paystack, and Pay on Delivery only when `pay_on_delivery_enabled` is true. Delivery never offers Cash Payment. A submitted payment reply is checked against the current session order type and restaurant settings.
7. Cash/pay-on-delivery create `order_channel = whatsapp`, carry the phone number in `customer_contact`, send a Telegram kitchen notification, attempt inventory deduction, and send a WhatsApp PDF receipt.
8. Bank transfer sends bank details, accepts an image proof, downloads it from Meta, creates the order/payment record, and forwards the proof to the Telegram kitchen for manual confirmation.
9. Paystack: hosted card checkout remains available. Both channels additionally offer Instant transfer: `paystack_transfer.py` creates a Charge API bank-transfer account using the restaurant subaccount, Decimal-safe kobo conversion, the same fee/commission split as hosted checkout (`bearer = "account"`, flat `transaction_charge`), and a 30-minute UTC expiry. WhatsApp always uses an interactive list for payment options and shows Instant transfer only when both `paystack_enabled` and a subaccount code exist. The temporary account is shown in chat and the pending Paystack order stays hidden from the kitchen until `confirm_paystack_payment()` confirms it. `transfer_customer_wording()` keeps WhatsApp prompts (`STATUS`/`MENU`) distinct from Telegram prompts (`Check payment`, `/status`, `/cancel`). Pay with Transfer must be enabled in the restaurant's Paystack account.

`enabled_payment_option_ids()` is the shared WhatsApp selector/reply eligibility check; it prevents a shown payment row from being rejected later. To test a signed webhook only against test data, run `docker compose exec <service> python scripts/simulate_paystack_webhook.py --reference <ref> --amount <naira>`. It signs the exact JSON bytes with `PAYSTACK_SECRET_KEY`; never point it at production orders.

All Paystack confirmation paths compare `data.amount` (kobo) and `data.currency` against the charged amount persisted on the `payments` row (`charged_amount`, with a legacy fallback to `amount` and the order total) before releasing an order to the kitchen. A difference is marked `needs_review`, alerts the manager (or kitchen when no manager is configured) once, and does not deduct stock. The alert shows under/overpayment and the difference, then has single-use Accept & prepare and Refund received amount actions. Acceptance releases the normal kitchen/inventory/receipt workflow once; a refund cancels the pending order and restores stock only when it was deducted. Transfer notifications select the order's delivery bot through `get_bot_for_order()` so dedicated delivery-bot customers are never messaged by the shared bot. The simulator prints the test amount in kobo before posting it.

Payment selectors use one shared enabled-method order: Instant transfer, Card payment, Cash, Pay on delivery, then manual bank transfer. Manual transfer is `Transfer + screenshot` in WhatsApp (with the screenshot-proof description) and `Bank transfer (needs screenshot)` in Telegram. After selecting it, WhatsApp asks for an image in this chat and Telegram asks for a photo in this chat; both explain that manual confirmation can take a few minutes.

`build_order_status_text()` in `paystack_transfer.py` is the shared customer-facing status renderer for Telegram Check payment, Telegram `/status`, and WhatsApp `STATUS`. Each handler re-reads the tenant-scoped current order before rendering. Non-confirmed payments retain their payment-specific wording; confirmed and cash/pay-on-delivery orders report the live fulfilment state: received/pending — “We've received your order and the restaurant will start soon.”; preparing — “Your order is being prepared.”; ready delivery before dispatch — “Your order is ready and will be sent out shortly.”; ready pickup — “Your order is ready for pickup.”; dispatched delivery — “Your order is on its way.”; delivered and cancelled use their explicit completed wording.
10. Status notifications (payment confirmed/rejected, preparing, ready, delivered) are sent to the customer's WhatsApp number via `notify_order_customer()`.
11. State lives in Supabase, so it survives service restarts. `WhatsAppState` offers `get_data`, `update_data`, `set_state`, and `clear` so it can be passed to shared persistence/kitchen functions.
12. `sync_catalog_item_availability()` in `whatsapp.py` pushes availability and visibility (`published`/`staging`) changes to the Meta Catalog Batch API using `restaurants.whatsapp_catalog_id`. `items_batch` sends form-encoded `item_type=PRODUCT_ITEM`, `allow_upsert=false`, and a JSON-string `requests` field; each request uses the mapped `catalog_retailer_id` as `data.id`. Resync reports submission separately from the optional asynchronous handle status: a status-check failure is informational and never changes a successful submit into a failure. Code 100 gets one availability-only submit retry; authentication/permission errors do not retry.

### WhatsApp dine-in

- `GET /t/{public_code}` in `main.py` is the table landing route. It offers Telegram and, when the WhatsApp number, add-on entitlement, and `TABLE_LINK_SECRET` are available, WhatsApp. Without the signing secret the route logs an error and hides WhatsApp; Telegram-only restaurants still redirect to Telegram. QR codes can encode this route with `generate_qr_codes.py --landing`.
- The WhatsApp landing message includes `ref:<public_code>.<expiry_unix_base36>.<signature>`, an HMAC-SHA256 token that expires after `LANDING_TOKEN_TTL_MINUTES` (15 minutes by default). The bot verifies the signature and expiry before looking up an active table belonging to the receiving restaurant. Unsigned raw refs are rejected unless `ALLOW_RAW_TABLE_REF=true`. After a valid tenant-scoped lookup while idle, the bot stores `table_id`, `table_number`, `menu_filter`, and the original UTC `table_bound_at` in `whatsapp_sessions` data.
- The binding expires after 3 hours. A fresh binding makes checkout dine-in and is preserved across successful order rounds without refreshing its timestamp.
- When `menu_filter` is set, cart and reorder lines are accepted only when their category name starts with `{menu_filter} —` (case-insensitive). A mismatched line is rejected while other valid lines can continue.

### WhatsApp add-on entitlement

- `restaurants.whatsapp_addon_enabled` controls entitlement; `whatsapp_addon_expires_at` is an optional UTC expiry, with `NULL` meaning no separate expiry. Migration 012 defaults new tenants to disabled and grandfathers tenants already configured with both `whatsapp_phone_number_id` and `whatsapp_access_token`. `whatsapp_display_number` stores the dialable international number (digits only) used for `wa.me` links; `whatsapp_phone_number_id` is Meta's internal id.
- An admin can grant or revoke the add-on with `/set_whatsapp_addon <restaurant_id> on|off [days]`. `on` defaults to 30 days; `off` clears the expiry.
- Inbound WhatsApp webhook handling checks the add-on before creating or loading session state. The `/t/{public_code}` page only displays its WhatsApp choice when the display number is valid, the Meta phone-number id exists, and the add-on is active; otherwise it redirects to Telegram.
- Outbound order-status notifications, receipts, the Paystack webhook, and catalog-availability synchronization are not gated by the add-on, so existing orders continue to receive updates after expiry.

## Telegram-to-WhatsApp parity backlog

Use this as the implementation order. It reflects the feature delta observed in the code, not a promise that every Telegram interaction can be copied literally to WhatsApp.

1. ~~**Fix channel-aware status notifications.**~~ ✅ Done. `notify_order_customer()` is channel-aware: WhatsApp orders receive status updates via `send_text`; Telegram orders use `bot.send_message`.
2. ~~**Send WhatsApp receipts.**~~ ✅ Done. `send_whatsapp_receipt()` in `whatsapp.py` uploads and sends a PDF receipt document via the Meta Graph API. `send_order_receipt()` in `bot.py` dispatches to the correct channel.
3. ~~**Add WhatsApp Paystack.**~~ ✅ Done. `start_paystack_payment()` in `whatsapp.py` creates a pending order, generates a Paystack link using a deterministic `<digits>@chowlin.ng` email, and sends the checkout URL. The Paystack webhook in `main.py` handles confirmation for both channels.
4. ~~**Support pickup and delivery configuration.**~~ ✅ Done. WhatsApp presents delivery/pickup choice when `pickup_enabled` is true. Flat fee and zone-based delivery fees are applied before payment. `handle_unusable_zone_config()` falls back to flat fee or pickup.
5. ~~**Support delivery zones and totals.**~~ ✅ Done. Zone selection uses a WhatsApp interactive list (capped at `MAX_WHATSAPP_LIST_ROWS`). Zone fee is saved to state and added to `total_price` before order creation.
6. ~~**Add catalog validation before order creation.**~~ ✅ Done. `build_authoritative_cart()` validates mapped items and inventory in batched queries, aggregates duplicate catalog lines, and reports invalid lines. Valid lines can proceed after a partial-cart confirmation in state `confirming_partial_cart`. Before bank-transfer order creation, stock conflicts are sent to the kitchen with the payment proof; the customer is told to keep the receipt while the restaurant resolves the issue.
7. ~~**Add customer commands/menu actions that fit WhatsApp.**~~ ✅ Done except reorder (remaining). Exact whole-message commands are `MENU`, `HELP`, `STATUS`, `CANCEL`, and `ORDERS`; address/modifier text honors only exact `MENU` and `CANCEL`. MENU opens status, cancellation, recent-orders, and help actions. HELP explains shop icon → add items → View cart → Send. Pending cash, pay-on-delivery, and unconfirmed online orders can be cancelled after confirmation; confirmed online payments create a kitchen cancellation request, and orders already being prepared cannot be cancelled. Welcome, confirmation, and WhatsApp status messages include the MENU hint.
8. ~~**Handle composite items.**~~ ✅ Done when `WHATSAPP_COMPOSITES_ENABLED=true`. Composite catalog items use the shortened flow described under Telegram/WhatsApp composite sections: `configuring_modifiers`, `entering_modifier_qty`, `confirming_repeat`, `confirming_extras`, `confirming_unavailable` and `confirming_composite`. Groups/options are re-fetched at every step, `MAX_COMPOSITE_UNITS = 5` and all selection limits still apply, and the saved `cart[item].modifiers` shape is unchanged. With the flag unset or false, composite catalog items are rejected with an explanation.
9. **Add a WhatsApp operations layer only if required.** Telegram kitchen controls, reports, inventory, subscription alerts, and kitchen board are deliberately Telegram-oriented. If staff must use WhatsApp, build explicit staff authorization and commands rather than exposing those controls to every customer number.

### WhatsApp message limits

`send_list()` and `send_buttons()` bound their payloads before sending; `send_text()` caps text bodies. Keep within Meta's limits: list rows 10 total, row title 24 characters, row description 72 characters, list button label 20 characters, reply button title 20 characters, interactive body 1024 characters, and text body 4096 characters. Interactive reply IDs are validated rather than truncated.

## Safe implementation guidance

- Check subscription activity for WhatsApp before accepting a cart, matching Telegram behavior.
- Treat all Meta webhooks as untrusted input: avoid direct indexing of optional arrays/objects, handle duplicate delivery, and log a safe event id/message id for idempotency.
- Validate that any interactive reply belongs to the expected `whatsapp_sessions.state`; do not create an order merely because a reply id matches a payment option.
- Keep state and order writes tenant-scoped by restaurant id and avoid selecting all tenants when a scoped query is possible.
- Use one notification abstraction for customer messages (`telegram_user_id` versus `customer_contact` / WhatsApp) before adding more cross-channel states.
- Preserve kitchen notifications as Telegram unless a new explicit channel is requested. `send_order_to_kitchen()` already accepts channel-neutral order data and an optional proof.
- Do not store, print, commit, or place secrets in `context.md`. Credentials belong in `.env` and are accessed through environment variables.
- Add or update tests for any changed payment/order state transition. The repository currently has only lightweight test scripts, so prioritize pure helper tests and webhook-payload fixtures when extending it.

## Environment configuration

Set application variables in the repository-root `.env` file for Docker Compose (`docker-compose.yml` loads it into the container). For a non-Compose deployment, set the same variables in the application service's environment configuration. Keep secret values out of this file and out of source control. `CHOWLIN_HOST_PORT` is read by Compose for the host-side port mapping only.

Runtime environment variables:

| Variable | Needed / default | Purpose |
|---|---|---|
| `TOKEN` | Required | Shared Telegram bot token. |
| `SUPABASE_URL` | Required | Supabase project URL. |
| `SUPABASE_SERVICE_KEY` | Required, secret | Supabase service-role key. |
| `WHATSAPP_VERIFY_TOKEN` | Required to verify Meta's webhook | Must match the verification token configured in Meta. |
| `WHATSAPP_APP_SECRET` | Optional, secret | Meta app secret from the Meta app dashboard. Used to verify `X-Hub-Signature-256` on `POST /webhook/whatsapp`, so the value must match the secret Meta signs with. When unset, verification is skipped, a single startup WARNING is logged, and webhooks are accepted exactly as before. |
| `TELEGRAM_WEBHOOK_SECRET` | Optional, secret | Arbitrary secret chosen by the owner and supplied both to Telegram (as `secret_token` on every webhook registration) and in the `X-Telegram-Bot-Api-Secret-Token` header that Telegram sends. When unset, verification is skipped, a single startup WARNING is logged, and webhooks are accepted as before. |
| `FASTAPI_WEBHOOK_URL` | Optional; defaults to `https://telegram-n8n-restaurant-bot.onrender.com` | Public application base URL, used for webhook/payment callback URLs. |
| `TELEGRAM_BOT_USERNAME` | Required for the `/t/{public_code}` landing route; no `@` | Username used to build the table's Telegram deep link. |
| `PUBLIC_BASE_URL` | Optional | Public base URL used by `generate_qr_codes.py --landing`; falls back to `FASTAPI_WEBHOOK_URL`. |
| `TABLE_LINK_SECRET` | Required for WhatsApp table landing links | Secret used to sign expiring table-reference tokens. If unset, the WhatsApp choice is hidden on the landing page. |
| `LANDING_TOKEN_TTL_MINUTES` | Optional; defaults to `15` | Lifetime of a signed WhatsApp table-reference token. The separate WhatsApp table binding remains valid for up to 3 hours. |
| `ALLOW_RAW_TABLE_REF` | Optional; defaults to `false` | Set to `true` to accept unsigned raw table refs from WhatsApp messages; keep disabled for signed-link-only binding. |
| `N8N_WEBHOOK_URL` | Optional; defaults to the configured Chowlin n8n new-order URL | Sends new-order events to n8n. |
| `N8N_UPDATE_WEBHOOK_URL` | Optional; defaults to the configured Chowlin n8n update URL | Sends order updates to n8n. |
| `N8N_HEARTBEAT_URL` | Optional; defaults to the configured Chowlin n8n heartbeat URL | Sends service heartbeat events. |
| `ADMIN_TELEGRAM_ID` | Optional for restricted admin commands | Telegram ID authorized for admin-only actions. |
| `ADMIN_API_KEY` | Required to use the protected admin HTTP endpoints | Secret sent in the `X-Admin-Key` header. |
| `RUSH_HOUR_PENDING_THRESHOLD` | Optional; defaults to `5` | Pending-order threshold for kitchen rush alerts. |
| `PAYSTACK_SECRET_KEY` | Required to use Paystack | Paystack API/webhook secret. |
| `PAYSTACK_COMMISSION_PERCENTAGE` | Unused / deprecated | Previously the default 0% commission on payments and subaccount creation. Commission now comes only from `restaurants.commission_percentage` (default 0), so this variable has no effect and needs no new deployment value. |
| `WHATSAPP_COMPOSITES_ENABLED` | Optional; defaults to `false` | Set to `true` to enable WhatsApp composite modifier selection; false/unset rejects composite catalog items. |
| `CHOWLIN_HOST_PORT` | Optional; defaults to `8001` | Host port published by Docker Compose; container port remains `8001`. |

The old standalone `boted.py` and helper scripts mention `BOT_TOKEN` and `KITCHEN_CHAT_ID`; they are not part of the current Docker Compose runtime. Do not add them unless deploying those scripts separately.

## CI

`.github/workflows/deploy.yml` contains the `test` and `deploy` jobs in the same file; `deploy` has `needs: test`, so no push deploys unless every test step passes. The `test` job uses Python 3.11 (the Dockerfile version), installs `requirements.txt` plus `pytest` and `pyflakes`, and runs in order, stopping at the first failure: `compileall -q` on the runtime modules and `scripts/`, a pyflakes check that **only** fails on messages containing `undefined name` (unused imports and other style messages are reported but do not block), then `pytest -q tests`. The test job receives only fake `TOKEN`, `SUPABASE_URL`, `SUPABASE_SERVICE_KEY`, `PAYSTACK_SECRET_KEY` and `WHATSAPP_VERIFY_TOKEN` values; it never receives `CHOWLIN_ENV` or any repository secret, and no job uses `set -x` or echoes environment values. Importing `main.py` without a `.env` needs at least `TOKEN`, `SUPABASE_URL` and `SUPABASE_SERVICE_KEY`; the other two fakes keep tests and optional config deterministic.

After the container is up, the `deploy` job also runs `docker compose -p chowlin exec -T chowlin python scripts/check_schema_contract.py` over the existing SSH connection. That step is `continue-on-error`: a mismatch or fetch failure writes a `::warning::` and a clear section in `$GITHUB_STEP_SUMMARY` but does not roll back or fail the deployment. It is the only check that is warning-only.

To run the same blocking checks locally (use the installed runtime dependencies plus `pytest` and `pyflakes`; CI uses 3.11):

```bash
export TOKEN=123456:TEST_TOKEN SUPABASE_URL=https://example.supabase.co \
  SUPABASE_SERVICE_KEY=test-service-key PAYSTACK_SECRET_KEY=test-paystack-secret \
  WHATSAPP_VERIFY_TOKEN=test-verify-token
python -m compileall -q main.py bot.py staff_guard.py command_menus.py reports.py receipt_generator.py whatsapp.py whatsapp_state.py paystack_transfer.py http_clients.py scripts
output=$(python -m pyflakes main.py bot.py staff_guard.py command_menus.py reports.py receipt_generator.py whatsapp.py whatsapp_state.py paystack_transfer.py http_clients.py scripts 2>&1 || true)
printf '%s\n' "$output"
printf '%s\n' "$output" | grep -q 'undefined name' && exit 1
python -m pytest -q tests
```

Run the live schema contract check on the VPS with `cd /opt/chowlin && python scripts/check_schema_contract.py` (or the `docker compose exec` form above); it needs the real `SUPABASE_URL` and `SUPABASE_SERVICE_KEY` and is not part of the blocking test job.

## Hardening operations

- `http_clients.py` owns three process-wide `httpx.AsyncClient` instances: Meta Graph, Paystack, and n8n. They are created in `main.on_startup()` and closed in `main.on_shutdown()`, with connect/read/write/pool timeouts of 5/15/10/5 seconds and bounded connection pools. Meta media downloads and PDF uploads use a longer per-request timeout. Tests can inject fakes with `set_meta_client()`, `set_paystack_client()` and `set_n8n_client()`; the n8n heartbeat uses a 5-second total timeout and is best-effort. `call_with_retry_after()` in `bot.py` is the shared Telegram flood-control helper for kitchen tickets, the kitchen board send/edit, and rush alerts: it waits the requested `retry_after` (capped at 10 seconds), retries once, then logs and continues without changing board behaviour otherwise.
- All HTML pages served by `main.py` (`/paystack/callback` and the `/t/{public_code}` landing responses) send `Content-Security-Policy` (`default-src 'none'; style-src 'unsafe-inline'`, with `img-src https: data:; base-uri 'none'; form-action 'none'` added on landing pages for tenant logos), `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer`. The Paystack callback escapes `reference`/`trxref` before display.
- `tg_escape()` in `bot.py` is the single `html.escape` wrapper for user-supplied data interpolated into Telegram HTML messages: customer names/contacts, delivery addresses, notes and instructions, item and modifier names, category and restaurant names, zone names and bank details. Formatting tags are written by the caller; button labels remain plain text.
- `prune_whatsapp_processed_messages()` runs daily at 03:30 WAT. It selects 1,000 rows at a time where `processed_at` (the timestamp column from migration 011) is older than 30 days, deletes them in chunks of 100 to stay within PostgREST URL limits, caps a run at 20,000 rows, and logs the number removed.
- Migration 018 (`018_Add_Performance_Indexes.sql`) is additive and idempotent: only non-unique `CREATE INDEX IF NOT EXISTS` statements for the hot lookup predicates in the audit. It adds no data changes and does not use `CONCURRENTLY`.
- Migration 019 (`019_Add_Paystack_Charge_Split.sql`) is additive and idempotent: adds `charged_amount`, `order_total`, `fee` and `commission` to `payments`, and `commission_percentage numeric DEFAULT 0` to `restaurants`, with `ADD COLUMN IF NOT EXISTS` and no data changes. It is required for full fee/commission reporting, but checkout no longer puts `commission_percentage` in any hot multi-column select; see Schema tolerance below.
- `scripts/check_schema_contract.py` is a standalone checker (never imported by the app). Run it manually on the VPS with the real `.env`, or automatically as the warning-only post-deploy step in CI (see CI above). It fetches `SUPABASE_URL/rest/v1/` with `apikey`/`Authorization` headers built from `SUPABASE_SERVICE_KEY` (the key is never printed), builds a table-to-columns map from the OpenAPI `definitions`, then AST-scans `bot.py`, `main.py`, `whatsapp.py`, `whatsapp_state.py`, `paystack_transfer.py` and `reports.py`. It collects string-literal columns from `.select()`, filter methods (`.eq/.neq/.in_/.gt/.gte/.lt/.lte/.is_/.like/.order`) and `.insert()/.update()/.upsert()` dict keys, checks top-level select columns and columns of known embeds, skips unresolvable syntax, prints `file:line table=.. column=..` for each mismatch and exits 1 (or prints `OK` and exits 0). It caught the `order_items.restaurant_id` bug; `tests/test_schema_contract.py` unit-tests the parser with fixture schemas only and never calls the live endpoint.

## Schema tolerance (a deploy may precede its migration)

- `get_restaurant_commission_percentage(restaurant_id)` in `bot.py` is the only reader of `restaurants.commission_percentage`. It selects that one column, returns `Decimal(0)` on any error, and logs one WARNING per process lifetime ("commission_percentage column unavailable, defaulting to 0"). The column was removed from the WhatsApp restaurant lookup in `handle_whatsapp_webhook()`, from `create_paystack_subaccount()`, and from the Telegram `pay_paystack` / `pay_transfer` handlers. `whatsapp.py` imports the same helper for its card and transfer starts. Charge computation is unchanged: all callers pass the Decimal result to the shared `compute_paystack_charge()`.
- New `payments` columns written at charge time go through `insert_payment_with_schema_fallback()` in `paystack_transfer.py`. A missing-column failure (error code `42703` or a message containing "does not exist") retries once with `legacy_payment_amount_fields()` (just `amount`), logging one WARNING per process. `payment_insert_rows()` builds both variants from the same order id, tenant, references, subaccount and charged amount, so orders and amounts stay correct in the fallback; `_stored_charged_amount_kobo()` likewise falls back to `amount` only (and drops the `channel` filter if needed) so the amount assertion still holds. All other errors are re-raised for the existing call-site handling.
- `RECENT_MIGRATION_COLUMNS` in `bot.py` lists every column added by migrations 016 (`last_daily_report_cutoff`), 017 (Paystack transfer fields), and 019 (fee/commission split), paired with its migration file. `check_recent_migration_columns()` probes each with a single-column `limit(1)` select, caps the full scan at five seconds, never raises, and logs one WARNING naming all missing columns and the migration that adds each. `main.on_startup()` runs it with `asyncio.create_task()`, so it never delays startup.
- `tests/test_schema_fallback.py` covers the zero/default warning, the WhatsApp select string, the legacy payment insert retry, unrelated-error re-raise, and the startup probe. `tests/test_check_payment_callback.py` covers the shared Check payment handler.

WhatsApp restaurant credentials are stored per tenant in `restaurants`: `whatsapp_phone_number_id`, `whatsapp_business_account_id`, and `whatsapp_access_token`.

Paystack requires an email address. For WhatsApp orders, use the documented deterministic placeholder `<digits-only WhatsApp number>@chowlin.ng`; do not derive an email from a customer name or invent a new pattern per call site.

## Known implementation notes for future work

- Instant transfer setup now isolates stock/order creation, Paystack charge, payment persistence, and account-detail delivery failures. A persistence failure cancels the unconfirmed order through `cancel_pending_order()` and uses a setup-error message; a details-send failure keeps the saved pending transfer available for a later Telegram Check payment or WhatsApp STATUS request. Each transfer failure log includes stage, channel, tenant, and order id; post-charge failures include only the safe Paystack reference.
- Telegram Check payment and WhatsApp STATUS verify pending Paystack references before rendering the stored transfer status. Both render status-specific customer messages and pending account details; Telegram removes the inline control for final statuses. The `tests/test_runtime_undefined_names.py` AST/symbol-table check covers deployed runtime modules as an F821 guard, and `tests/test_instant_transfer_setup.py` covers WhatsApp transfer creation failures and success.

- Paystack orders remain pending in the database but are hidden from the kitchen board, `/pending`, and rush-hour counts until payment is confirmed. The verified Paystack webhook is the notification path after confirmation.
- The WhatsApp welcome uses Meta `catalog_message` with action `{"name": "catalog_message"}`, an optional footer limited to 60 characters, explicitly points customers to the shop icon, adapts its delivery/pickup wording from `pickup_enabled`, and has a plain-text fallback if the interactive message fails.

- `Dockerfile` copies only the runtime modules it currently imports. If a new runtime module/asset is added, include it in the image build.
- Migration 010 has no `.sql` extension but contains SQL and is the WhatsApp schema migration. Keep migration execution/documentation aware of that filename.
- Migration 017 adds transfer account details, expiry, channel, and refund bookkeeping to `payments`. Transfer accounts expire after 30 minutes; operational cleanup verifies payment before cancelling a pending order. `refund_paystack_payment()` atomically claims a payment before submitting a Paystack refund and releases its claim on provider failure. With no explicit amount it refunds the stored `charged_amount` (what the customer actually paid); Paystack does not return its processing fee on refunds. Its safe warning includes the failure stage (`api_error`, `network_error`, or `claim_failed`) plus Paystack HTTP status, message, and code where available; it never logs authorization credentials.
- Current WhatsApp text responses use Markdown-like asterisks but the Graph API text payload does not specify formatting. Prefer plain text or supported WhatsApp formatting intentionally.
- Bank-transfer proof tickets are photo messages; when a ticket edit fails, the fallback is a text ticket (the original proof is not re-uploaded). `edit_kitchen_ticket()` updates the stored `kitchen_message_id` through `send_fresh_kitchen_ticket()`, so later status edits target the newest ticket.
- `whatsapp_sessions` state updates and data updates are separate upserts. If extending concurrent webhook behavior, consider a single atomic state/data update or optimistic versioning.
- `orders.order_status` may have a CHECK constraint that does not include `'delivered'`. Verify and update the constraint before deploying the rider delivery flow to production (see migration 011 note).
- `whatsapp_processed_messages` rows are safe to prune after ~30 days. No automatic cleanup job is implemented; add one if message volume warrants it.
- `restaurants.dispatch_group_id` must be set manually per tenant to enable the rider dispatch flow. There is no admin command to set it; update the column directly in Supabase.
- Staff phone numbers on WhatsApp are not blocked: WhatsApp messages use phone numbers rather than Telegram ids and that behaviour is unchanged. When adding a new staff command or callback prefix, add it to the allow lists in `staff_guard.py` (`STAFF_COMMANDS` / `STAFF_CALLBACK_PREFIXES`), otherwise staff-context updates that use it will be dropped. A new command must be added both to `staff_guard.STAFF_COMMANDS` and to the right menu builder in `command_menus.py` (or the customer list for a customer command), or it will be hidden from the role that uses it.

## Change checklist

1. Read the handlers and migration that own the affected flow.
2. Keep tenant, channel, payment, order-status, and inventory semantics intact.
3. Apply additive migrations for schema changes; do not edit already-applied migrations to retrofit production state.
4. Run at least syntax/import checks and focused tests or payload simulations.
5. Document any new endpoint, environment variable, state value, and operational setup step in the README/context as appropriate.
