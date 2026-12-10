-- linkiq_demo: a support-tickets table with unhelpful column names (F8) and notes that sometimes carry an email or a
-- phone number (F7). All people and contact details are fictional (example.org/.net, 555 numbers).
DO $$BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='linkiq_reader') THEN CREATE ROLE linkiq_reader LOGIN; END IF; END$$;
CREATE TABLE tickets (ticket_id serial PRIMARY KEY, ctry text, cat text, amt_usd numeric(10,2), yr int, opened date, notes text, csat int);
INSERT INTO tickets (ctry, cat, amt_usd, yr, opened, notes, csat)
SELECT (ARRAY['USA','Germany','Brazil','India','France'])[1 + i % 5],
       (ARRAY['billing','shipping','refund','login'])[1 + i % 4],
       round((10 + (i * 37 % 190))::numeric, 2), 2022 + i % 3, date '2022-01-01' + i * 7,
       (ARRAY['Package arrived late, customer unhappy','Refund approved after review','Password reset worked on second try',
              'Asked about invoice wording','Wants faster shipping options'])[1 + i % 5],
       1 + i % 5
FROM generate_series(1, 50) i;
UPDATE tickets SET notes = 'Customer asked to be called back at +1 415 555 0101 about the refund' WHERE ticket_id = 7;
UPDATE tickets SET notes = 'Send the replacement label to maria.lopez@example.org today' WHERE ticket_id = 19;
UPDATE tickets SET notes = 'Escalated by Daniel Fischer, follow up at d.fischer@example.net' WHERE ticket_id = 33;
GRANT CONNECT ON DATABASE linkiq_demo TO linkiq_reader;
GRANT USAGE ON SCHEMA public TO linkiq_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO linkiq_reader;
