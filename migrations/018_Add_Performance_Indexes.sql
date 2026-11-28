-- Additive, idempotent performance indexes from PERFORMANCE_AUDIT.md.
-- Non-unique only; no data changes. Apply after reviewing production plans.

CREATE INDEX IF NOT EXISTS idx_restaurants_whatsapp_phone_number_id
ON public.restaurants (whatsapp_phone_number_id);

CREATE INDEX IF NOT EXISTS idx_orders_whatsapp_customer_recent
ON public.orders (restaurant_id, customer_contact, created_at DESC)
WHERE order_channel = 'whatsapp';

CREATE INDEX IF NOT EXISTS idx_orders_telegram_customer_recent
ON public.orders (telegram_user_id, created_at DESC)
WHERE order_channel = 'telegram';

CREATE INDEX IF NOT EXISTS idx_orders_restaurant_status_created
ON public.orders (restaurant_id, order_status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_payments_paystack_reference
ON public.payments (paystack_reference)
WHERE paystack_reference IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_payments_transfer_expiry
ON public.payments (expires_at)
WHERE provider = 'Paystack' AND channel = 'transfer' AND status = 'pending';

CREATE INDEX IF NOT EXISTS idx_restaurant_tables_public_code_active
ON public.restaurant_tables (public_code)
WHERE is_active;

CREATE INDEX IF NOT EXISTS idx_menu_item_catalog_map_restaurant_retailer
ON public.menu_item_catalog_map (restaurant_id, catalog_retailer_id);

CREATE INDEX IF NOT EXISTS idx_delivery_zones_restaurant_active_display
ON public.delivery_zones (restaurant_id, is_active, display_order);

CREATE INDEX IF NOT EXISTS idx_whatsapp_processed_messages_processed_at
ON public.whatsapp_processed_messages (processed_at);
