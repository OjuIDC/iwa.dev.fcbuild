-- Migration 0029: Bounded, read-only provider-attempt timing evidence for shadow forecasting.
-- Additive and idempotent.
--
-- Root cause addressed: the shadow reader role (fc27_discord_reader) cannot SELECT
-- public.fc27_provider_request_attempts. Granting broad table SELECT would expose
-- request/cycle identifiers, provider identifiers, outcomes, and other columns that the
-- forecast does not require. Instead, this bounded SECURITY DEFINER function exposes only
-- the two fields necessary for authoritative provider-budget forecasting:
--   * attempted_at       (REQUIRED_FOR_FORECAST)
--   * invocation_source  (OPTIONAL_FOR_FORECAST; distinguishes scheduled vs diagnostic)
-- No unique request identifier, provider payload, response body, credential, outcome, or
-- match/player identifier is returned. The window is strictly bounded (1..168 hours) and
-- the database clock (clock_timestamp) is authoritative.

CREATE OR REPLACE FUNCTION public.fc27_get_provider_attempt_timing_evidence(
    p_window_hours integer DEFAULT 24
)
RETURNS TABLE (
    attempted_at timestamptz,
    invocation_source text
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_window_hours integer;
    v_now timestamptz;
BEGIN
    v_window_hours := COALESCE(p_window_hours, 24);

    IF v_window_hours < 1 OR v_window_hours > 168 THEN
        RAISE EXCEPTION 'p_window_hours must be between 1 and 168 hours (got %)', p_window_hours
            USING ERRCODE = '22023';
    END IF;

    v_now := clock_timestamp();

    RETURN QUERY
    SELECT a.attempted_at,
           a.invocation_source
      FROM public.fc27_provider_request_attempts AS a
     WHERE a.attempted_at >= v_now - (v_window_hours * interval '1 hour')
       AND a.attempted_at <= v_now
     ORDER BY a.attempted_at ASC, a.invocation_source ASC;
END;
$$;

ALTER FUNCTION public.fc27_get_provider_attempt_timing_evidence(integer) OWNER TO fc27_owner;
REVOKE ALL ON FUNCTION public.fc27_get_provider_attempt_timing_evidence(integer) FROM PUBLIC;
