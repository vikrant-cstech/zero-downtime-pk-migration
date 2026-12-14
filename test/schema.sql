-- Starting point: the "before" schema from DESIGN.md §2.
-- orders has a BIGINT sequence PK, and three child tables reference it.

CREATE TABLE orders (
    id          bigserial   PRIMARY KEY,
    customer_id bigint      NOT NULL,
    status      text        NOT NULL,
    total_cents bigint      NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE order_items (
    id          bigserial PRIMARY KEY,
    order_id    bigint    NOT NULL REFERENCES orders (id),
    sku         text      NOT NULL,
    qty         int       NOT NULL,
    price_cents bigint    NOT NULL
);
CREATE INDEX order_items_order_id_idx ON order_items (order_id);

CREATE TABLE payments (
    id           bigserial PRIMARY KEY,
    order_id     bigint    NOT NULL REFERENCES orders (id),
    amount_cents bigint    NOT NULL,
    status       text      NOT NULL
);
CREATE INDEX payments_order_id_idx ON payments (order_id);

CREATE TABLE shipments (
    id       bigserial PRIMARY KEY,
    order_id bigint    NOT NULL REFERENCES orders (id),
    carrier  text      NOT NULL,
    status   text      NOT NULL
);
CREATE INDEX shipments_order_id_idx ON shipments (order_id);
