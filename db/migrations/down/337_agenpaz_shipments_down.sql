-- @part 1-down transaction
DO $down$
BEGIN
    PERFORM pg_catalog.set_config('search_path', 'pg_catalog, pg_temp', true);
    PERFORM pg_catalog.set_config('lock_timeout', '3s', true);
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION '337 down requires READ COMMITTED';
    END IF;
    LOCK TABLE public.agenpaz_shipment_bindings, public.agenpaz_shipment_events,
        public.agenpaz_tracking_outbox IN ACCESS EXCLUSIVE MODE;
    IF EXISTS (SELECT FROM public.agenpaz_shipment_bindings)
       OR EXISTS (SELECT FROM public.agenpaz_shipment_events)
       OR EXISTS (SELECT FROM public.agenpaz_tracking_outbox) THEN
        RAISE EXCEPTION '337 down refused while shipment evidence exists';
    END IF;
    DROP TABLE public.agenpaz_tracking_outbox, public.agenpaz_shipment_events, public.agenpaz_shipment_bindings;
END
$down$;
