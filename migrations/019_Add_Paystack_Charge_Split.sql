-- Paystack fee-pass-through: persist the charged amount, order total, fee and
-- commission on each payment, and allow an optional per-restaurant commission.
-- Additive and idempotent: no data changes.

ALTER TABLE public.payments
  ADD COLUMN IF NOT EXISTS charged_amount numeric,
  ADD COLUMN IF NOT EXISTS order_total numeric,
  ADD COLUMN IF NOT EXISTS fee numeric,
  ADD COLUMN IF NOT EXISTS commission numeric;

ALTER TABLE public.restaurants
  ADD COLUMN IF NOT EXISTS commission_percentage numeric DEFAULT 0;
