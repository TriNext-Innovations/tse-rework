-- Product shots: the real cartridge, cut out of the store's supplier photo.
-- One row per product handle. The store photos show the supplier's box, logo
-- and labels, which may never appear in a TSE ad, so each photo is cleaned by
-- an image-edit model, cut out locally, and checked by vision before use.
--   pending  : edit job submitted to fal (request URLs in `job`)
--   ready    : `asset` is a transparent PNG of the bare cartridge
--   rejected : the cleaned photo failed the check (box, text, logo, damage);
--              the product is never spotlighted until the row is deleted
--   failed   : no usable store photo or the provider failed outright
CREATE TABLE IF NOT EXISTS product_shots (
    handle      text PRIMARY KEY,
    source_url  text NOT NULL DEFAULT '',
    status      text NOT NULL CHECK (status IN ('pending', 'ready', 'rejected', 'failed')),
    job         jsonb,
    asset       text,
    reason      text,
    cost_usd    numeric(10, 4) NOT NULL DEFAULT 0,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);
