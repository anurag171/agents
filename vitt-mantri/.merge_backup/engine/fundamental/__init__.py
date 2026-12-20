"""fundamental package — copied from fundamental_screener_v2.

This package contains the core (non-Streamlit) screening engine:

- screener:        single-stock 6-gate + trapdoor screen
- peer_discovery:  multi-provider LLM peer discovery chain
- supabase_store:  Supabase persistence (screener + listing snapshots)
- listing:         universe screening + LLM verdict reconfirmation
- listing_job:     scheduled daily listing job
- scheduler:       long-running 09:30/15:30 IST scheduler
- init_db:         Supabase schema initialisation

NOTE: The copied modules still use top-level (absolute) imports such as
``import supabase_store`` and ``from peer_discovery import ...``. When this
package is imported (``from . import screener`` etc.) those absolute imports
will break until they are converted to relative imports (``from . import
supabase_store``, ``from .peer_discovery import ...``). See the import-issue
report produced when these files were copied.

Key public re-exports:
    from .screener import screen, ScreenResult, Gate, load_cached_screen, save_cached_screen
    from .peer_discovery import discover_peers, llm_call, configured_providers, PeerDiscoveryResult
    from .supabase_store import ensure_schema, is_configured, save_screener, get_recent_screener, \
                                list_screener_snapshots, save_listing_snapshot, get_listing_snapshot
    from .listing import screen_universe, reconfirm_verdicts, fetch_index_constituents
    from .listing_job import run_listing_job
    from .scheduler import main as scheduler_main
    from .init_db import main as init_db_main
"""

from .screener import (  # noqa: F401
    screen,
    ScreenResult,
    Gate,
    result_from_dict,
    load_cached_screen,
    save_cached_screen,
    llm_analyze,
    llm_find_peers,
    build_facts,
    fetch_facts,
    main as screener_main,
)
from .peer_discovery import (  # noqa: F401
    discover_peers,
    validate_tickers,
    validate_manual_peers,
    build_industry_map,
    llm_call,
    configured_providers,
    PeerDiscoveryResult,
)
from .supabase_store import (  # noqa: F401
    ensure_schema,
    make_screen_cache_key,
    get_recent_screener,
    save_screener,
    list_screener_snapshots,
    _screener_row_to_page,
    save_listing_snapshot,
    listing_doc_from_row,
    list_listing_snapshots,
    get_listing_snapshot,
    get_latest_listing,
    is_configured,
    has_rest_config,
    has_db_config,
    SCHEMA_STATEMENTS,
    LISTING_SLOTS,
)
from .listing import (  # noqa: F401
    screen_universe,
    reconfirm_verdicts,
    fetch_index_constituents,
    normalize_symbol,
    current_listing_slot,
    ALLOWED_VERDICTS,
    NSE_INDEX_FILES,
    IST,
)
from .listing_job import (  # noqa: F401
    run_listing_job,
    main as listing_job_main,
)
from .scheduler import (  # noqa: F401
    main as scheduler_main,
    next_scheduled_run,
)
from .init_db import (  # noqa: F401
    main as init_db_main,
)

__all__ = [
    "screen",
    "ScreenResult",
    "Gate",
    "result_from_dict",
    "load_cached_screen",
    "save_cached_screen",
    "llm_analyze",
    "llm_find_peers",
    "build_facts",
    "fetch_facts",
    "screener_main",
    "discover_peers",
    "validate_tickers",
    "validate_manual_peers",
    "build_industry_map",
    "llm_call",
    "configured_providers",
    "PeerDiscoveryResult",
    "ensure_schema",
    "make_screen_cache_key",
    "get_recent_screener",
    "save_screener",
    "list_screener_snapshots",
    "save_listing_snapshot",
    "listing_doc_from_row",
    "list_listing_snapshots",
    "get_listing_snapshot",
    "get_latest_listing",
    "is_configured",
    "has_rest_config",
    "has_db_config",
    "SCHEMA_STATEMENTS",
    "LISTING_SLOTS",
    "screen_universe",
    "reconfirm_verdicts",
    "fetch_index_constituents",
    "normalize_symbol",
    "current_listing_slot",
    "ALLOWED_VERDICTS",
    "NSE_INDEX_FILES",
    "IST",
    "run_listing_job",
    "listing_job_main",
    "scheduler_main",
    "next_scheduled_run",
    "init_db_main",
]
