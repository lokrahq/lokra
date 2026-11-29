CREATE TABLE accounts (
    id    int PRIMARY KEY,
    name  text NOT NULL,
    city  text NOT NULL
);

CREATE TABLE customers (
    id           int GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    account_id   int NOT NULL REFERENCES accounts(id),
    full_name    text NOT NULL,
    dob          date NOT NULL,
    card_number  text NOT NULL,
    iban         text NOT NULL,
    phone        text NOT NULL,
    email        text NOT NULL
);

CREATE TABLE orders (
    id           int GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    account_id   int NOT NULL REFERENCES accounts(id),
    customer_id  int NOT NULL REFERENCES customers(id),
    placed_at    timestamptz NOT NULL,
    note         text NOT NULL,
    status       text NOT NULL DEFAULT 'placed'
);

CREATE TABLE notes (
    id           int GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    account_id   int NOT NULL REFERENCES accounts(id),
    customer_id  int NOT NULL REFERENCES customers(id),
    created_at   timestamptz NOT NULL,
    note         text NOT NULL
);

REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
