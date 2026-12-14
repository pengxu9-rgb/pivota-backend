-- Reverses 320, ONE statement (a refusal in its own statement is printed and then passed by a plain `psql -f`).
-- Refused while any of the six tables holds a row: intents, bindings and payment facts are the only record of what
-- was measured (docs/OFFER_TRACE.md keeps that evidence until it is reconciled), and a graph grant is an operator's
-- record of a merchant's rights. Nothing else references these tables and no checkout or rail reads them. Empty: all
-- six go, and a second run is a no-op. Run in READ COMMITTED; every lock is taken, parents first as the writers
-- take them, before the look.
DO $down$
DECLARE
    t text;
    found boolean;
BEGIN
    PERFORM pg_catalog.set_config('search_path', 'pg_catalog, pg_temp', true);
    PERFORM pg_catalog.set_config('lock_timeout', '5s', true);
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION '320 down refused: run it in READ COMMITTED';
    END IF;
    FOREACH t IN ARRAY ARRAY['offer_intents', 'offer_observations', 'offer_checkout_bindings', 'offer_payment_facts',
                             'offer_payment_adjustments', 'offer_graph_grants'] LOOP
        IF pg_catalog.to_regclass('public.' || t) IS NOT NULL THEN
            EXECUTE pg_catalog.format('LOCK TABLE public.%I IN ACCESS EXCLUSIVE MODE', t);
        END IF;
    END LOOP;
    FOREACH t IN ARRAY ARRAY['offer_intents', 'offer_observations', 'offer_checkout_bindings', 'offer_payment_facts',
                             'offer_payment_adjustments', 'offer_graph_grants'] LOOP
        IF pg_catalog.to_regclass('public.' || t) IS NOT NULL THEN
            EXECUTE pg_catalog.format('SELECT EXISTS (SELECT 1 FROM public.%I)', t) INTO found;
            IF found THEN
                RAISE EXCEPTION '320 down refused: public.% holds rows', t;
            END IF;
        END IF;
    END LOOP;
    EXECUTE 'DROP TABLE IF EXISTS public.offer_payment_adjustments, public.offer_payment_facts, '
            'public.offer_checkout_bindings, public.offer_observations, public.offer_intents, public.offer_graph_grants';
END
$down$;
