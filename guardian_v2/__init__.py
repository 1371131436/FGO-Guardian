"""FGO Guardian v2 offline policy and lab control."""

from .config import (
    GuardianV2Config,
    default_config,
    load_config,
    enforce_bbc_redlines,
    write_sanitized_profile,
)
from .box_db import (
    BoxDB,
    BondOverlay,
    can_use_dreamfire,
    classify_bbc_slots,
    pick_backline_candidates,
)
from .bbc_ctl import BBCController, sync_settings_to_lab
from .codex_brain import (
    AllWorkspacesExhaustedError,
    BudgetExceededError,
    CodexBrain,
    CodexQuotaSwitcher,
    CodexBrainError,
    CodexCallError,
    DEFAULT_ACTIONS,
    DEFAULT_ACTION_SCHEMA,
    IncidentBudget,
    REDLINE_PREAMBLE,
    WorkspacePool,
    format_login_command,
    is_quota_error,
    parse_retry_after_seconds,
    probe_workspace,
)

from .events import RuntimeJournal, StopEvent, classify_notice
from .sell_flow import FullBoxClearer, SellSafetyError, SellSummary, GameDriver
from .sell_flow import NoMoreSelectableExpError
from .mumu_ipc import (
    MuMuIpcClient,
    MuMuIpcError,
    DragSelectResult,
    resolve_mumu_dll_path,
)
from .fast_sell import (
    FastExpSellDriver,
    TemplateBank,
    detect_full_servant_box_popup,
    is_sell_screen,
    is_servant_tab_active,
    is_filter_button_active,
    is_decide_button_enabled,
    find_kind_section_y,
    is_kind_exp_only,
    has_zero_rare_prisms_panel,
    is_sell_confirm_modal,
    verify_confirm_zero_rare_prisms,
    has_visible_cards,
    is_grid_stationary,
    is_shop_screen,
    is_terminal_screen,
    is_ordeal_call_screen,
    is_support_screen,
    is_raid_map_screen,
)
from .party_editor import (
    SlotSpec,
    PartyBlueprint,
    BacklineSwapPlan,
    SingleSlotPartyEditor,
    blueprint_from_bbc_script,
)
from .recovery import SelfHealer
from .engine import GuardianV2Engine, PillarQueueState, Tier3Provider
from .patrol import patrol_check, preflight_report
from .web_ui import create_ui_server

__version__ = "2.0"

from .config import is_stop_requested, touch_stop_files
from .chaldea_bridge import (
    ChaldeaCatalog,
    CompMember,
    WaveAction,
    ChaldeaComp,
    MatchResult,
    parse_chaldea_comp_dict,
    load_chaldea_userdata_comps,
    load_comps_from_dir,
    comp_from_bbc_script,
    extract_share_id,
    fetch_chaldea_share,
    match_comp_to_box,
    rank_comps_for_pillar,
)
from .bbc_compiler import compile_comp_to_bbc, write_compiled_comp, make_tier3_provider


# Keep both operational CLIs importable via python -m without preloading them.
def __getattr__(name):
    if name in {"CodexSupervisor", "IncidentClassification", "SupervisorConfig", "SupervisorResult"}:
        from . import codex_supervisor
        return getattr(codex_supervisor, name)
    raise AttributeError(name)
