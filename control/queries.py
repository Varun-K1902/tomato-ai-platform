"""Every SQL question the admin site and the MCP server ask."""

OVERVIEW = """
    SELECT count(*) AS requests,
           count(*) FILTER (WHERE status >= 500) AS errors,
           count(*) FILTER (WHERE status BETWEEN 400 AND 498) AS refused,
           count(*) FILTER (WHERE fallback) AS fallbacks,
           count(*) FILTER (WHERE repaired) AS repairs,
           count(*) FILTER (WHERE pii_found <> '{}') AS with_pii,
           count(*) FILTER (WHERE cache_status IN ('hit', 'semantic_hit')) AS cache_hits,
           count(*) FILTER (WHERE cache_status IN ('hit', 'semantic_hit', 'miss')) AS cache_lookups,
           COALESCE(sum(cost_nano), 0)::bigint AS cost_nano,
           COALESCE(sum(prompt_tokens + completion_tokens), 0)::bigint AS tokens,
           percentile_cont(0.50) WITHIN GROUP (ORDER BY latency_ms) FILTER (WHERE status = 200) AS p50_ms,
           percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) FILTER (WHERE status = 200) AS p95_ms,
           percentile_cont(0.95) WITHIN GROUP (ORDER BY overhead_ms) FILTER (WHERE status = 200) AS overhead_p95_ms
    FROM traces WHERE created_at > now() - make_interval(hours => $1) AND ($2::bigint IS NULL OR team_id = $2)"""

BY_TEAM = """
    SELECT t.id AS team_id, t.name, t.source, count(*) AS requests, sum(r.cost_nano)::bigint AS cost_nano,
           sum(r.prompt_tokens + r.completion_tokens)::bigint AS tokens,
           count(*) FILTER (WHERE r.status >= 500) AS errors,
           count(*) FILTER (WHERE r.cache_status IN ('hit', 'semantic_hit')) AS cache_hits,
           count(*) FILTER (WHERE r.cache_status IN ('hit', 'semantic_hit', 'miss')) AS cache_lookups,
           percentile_cont(0.50) WITHIN GROUP (ORDER BY r.latency_ms) FILTER (WHERE r.status = 200) AS p50_ms,
           percentile_cont(0.95) WITHIN GROUP (ORDER BY r.latency_ms) FILTER (WHERE r.status = 200) AS p95_ms
    FROM traces r JOIN teams t ON t.id = r.team_id
    WHERE r.created_at > now() - make_interval(hours => $1)
    GROUP BY t.id ORDER BY cost_nano DESC, requests DESC LIMIT 25"""

BY_MODEL = """
    SELECT provider, model, count(*) AS requests, sum(cost_nano)::bigint AS cost_nano,
           percentile_cont(0.50) WITHIN GROUP (ORDER BY latency_ms) AS p50_ms,
           percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95_ms
    FROM traces WHERE created_at > now() - make_interval(hours => $1) AND status = 200 AND provider <> 'cache'
      AND ($2::bigint IS NULL OR team_id = $2)
    GROUP BY provider, model ORDER BY requests DESC"""

OVER_TIME = """
    SELECT date_bin(make_interval(secs => $3), created_at, TIMESTAMPTZ '2026-01-01 00:00+05:30') AS bucket,
           count(*) AS requests, count(*) FILTER (WHERE status >= 500) AS errors, sum(cost_nano)::bigint AS cost_nano,
           percentile_cont(0.50) WITHIN GROUP (ORDER BY latency_ms) FILTER (WHERE status = 200) AS p50_ms,
           percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) FILTER (WHERE status = 200) AS p95_ms
    FROM traces WHERE created_at > now() - make_interval(hours => $1) AND ($2::bigint IS NULL OR team_id = $2)
    GROUP BY bucket ORDER BY bucket"""

TRACES = """
    SELECT r.id, r.created_at, t.name AS team, r.route, r.provider, r.model, r.status, r.error_code, r.stream,
           r.prompt_tokens + r.completion_tokens AS tokens, r.cost_nano, r.latency_ms, r.cache_status, r.fallback,
           r.repaired, r.pii_found, r.prompt_name, r.prompt_version, r.session_id, r.ab_variant
    FROM traces r JOIN teams t ON t.id = r.team_id
    WHERE ($1::bigint IS NULL OR r.team_id = $1) AND ($2::text IS NULL OR r.session_id = $2)
      AND ($3::text IS NULL OR ($3 = 'errors' AND r.status >= 500) OR ($3 = 'refused' AND r.status BETWEEN 400 AND 498)
           OR ($3 = 'fallback' AND r.fallback) OR ($3 = 'cache' AND r.cache_status IN ('hit', 'semantic_hit'))
           OR ($3 = 'pii' AND r.pii_found <> '{}') OR ($3 = 'repaired' AND r.repaired))
    ORDER BY r.created_at DESC LIMIT 100"""

TRACE = "SELECT r.*, t.name AS team FROM traces r JOIN teams t ON t.id = r.team_id WHERE r.id = $1"

TEAMS = """
    SELECT t.*, COALESCE(u.cost_nano, 0)::bigint AS spent_nano, COALESCE(u.tokens, 0)::bigint AS spent_tokens,
           (SELECT COALESCE(jsonb_agg(jsonb_build_object('id', k.id, 'prefix', k.prefix, 'rpm', k.rpm, 'active', k.active)
                    ORDER BY k.id), '[]') FROM api_keys k WHERE k.team_id = t.id) AS keys
    FROM teams t LEFT JOIN (
        SELECT team_id, sum(cost_nano) AS cost_nano, sum(tokens) AS tokens FROM usage_daily
        WHERE day >= date_trunc('month', $1::date) GROUP BY team_id) u ON u.team_id = t.id
    WHERE t.source <> 'eval_hook' OR t.created_at > now() - interval '2 days'
    ORDER BY (t.source = 'eval_hook'), t.id DESC LIMIT 200"""

EVAL_SUMMARY = """
    SELECT version, model, count(*) AS answered, count(*) FILTER (WHERE correct) AS correct,
           count(*) FILTER (WHERE error IS NOT NULL) AS errors,
           percentile_cont(0.50) WITHIN GROUP (ORDER BY latency_ms) AS p50_ms,
           percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95_ms,
           sum(cost_nano)::bigint AS cost_nano
    FROM eval_results WHERE run_id = $1 GROUP BY version, model ORDER BY version, model"""

EVAL_ANSWERS = """
    SELECT i.id, i.variables, i.expected, r.version, r.model, r.output, r.correct, r.error
    FROM eval_results r JOIN dataset_items i ON i.id = r.item_id WHERE r.run_id = $1 ORDER BY i.id, r.version, r.model"""

AB_RESULTS = """
    SELECT r.ab_variant AS variant, r.model, count(*) AS requests,
           count(*) FILTER (WHERE r.status >= 500) AS errors, avg(r.cost_nano)::bigint AS average_cost_nano,
           percentile_cont(0.50) WITHIN GROUP (ORDER BY r.latency_ms) FILTER (WHERE r.status = 200) AS p50_ms,
           percentile_cont(0.95) WITHIN GROUP (ORDER BY r.latency_ms) FILTER (WHERE r.status = 200) AS p95_ms,
           count(*) FILTER (WHERE f.score = 1) AS thumbs_up, count(*) FILTER (WHERE f.score = -1) AS thumbs_down
    FROM traces r LEFT JOIN feedback f ON f.trace_id = r.id
    WHERE r.route = $1 AND r.ab_variant IS NOT NULL GROUP BY r.ab_variant, r.model ORDER BY r.ab_variant, requests DESC"""

SHADOW_SUMMARY = """
    SELECT route, primary_model, candidate_model, count(*) AS compared, count(*) FILTER (WHERE error IS NOT NULL) AS errors,
           count(*) FILTER (WHERE agree) AS agreed, count(agree) AS judged,
           percentile_cont(0.50) WITHIN GROUP (ORDER BY primary_ms) AS primary_p50_ms,
           percentile_cont(0.50) WITHIN GROUP (ORDER BY candidate_ms) AS candidate_p50_ms,
           avg(primary_cost_nano)::bigint AS primary_cost_nano, avg(candidate_cost_nano)::bigint AS candidate_cost_nano
    FROM shadow_results GROUP BY route, primary_model, candidate_model ORDER BY compared DESC"""

SPEND_BETWEEN = """
    SELECT t.name AS team, sum(u.cost_nano)::bigint AS cost_nano, sum(u.tokens)::bigint AS tokens,
           sum(u.requests)::bigint AS requests
    FROM usage_daily u JOIN teams t ON t.id = u.team_id WHERE u.day BETWEEN $1 AND $2
    GROUP BY t.name ORDER BY cost_nano DESC LIMIT $3"""
