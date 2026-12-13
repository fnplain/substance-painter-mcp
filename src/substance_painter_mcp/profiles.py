"""Tool profiles: every tool's description is sent to the model on every request, so a
smaller set costs less context and leaves the model fewer near-duplicates to choose from.

PAINTER_MCP_PROFILE = core | texturing | full (default full). PAINTER_MCP_TOOLS adds
comma-separated tool names on top of a profile. Anything outside the profile is still
reachable through painter_call (any bridge op by name), and workflow steps and painter-cli
can run the hidden tools themselves. painter_exec is in no profile, and with
PAINTER_MCP_EXEC=off it is not offered at all (see safety.py).
"""
from __future__ import annotations

import os

CORE = [
    "painter_status", "painter_list_ops", "painter_call", "painter_project_info",
    "painter_open_project", "painter_save_project", "painter_texture_sets",
    "painter_layer_tree", "painter_find_layers", "painter_inspect_layer",
    "painter_insert_layer", "painter_set_layer", "painter_delete_layer",
    "painter_set_fill", "painter_add_effect", "painter_add_wear",
    "painter_search_resources", "painter_insert_smart_material",
    "painter_get_parameters", "painter_set_parameters",
    "painter_screenshot", "painter_undo", "painter_history", "painter_batch",
    "painter_export_textures", "painter_export", "asset_search", "asset_apply",
    "painter_selection",
]

TEXTURING = CORE + [
    # superseded here by set_fill / add_effect / set_layer: set_fill_source,
    # insert_generator, add_mask. Rare or diagnostic: camera, pick, lookup, audit, baking
    # parameter editing (painter_bake_sets covers the usual bake).
    "painter_create_project", "painter_import_resource", "painter_apply_preset",
    "painter_export_engine", "painter_export_presets", "painter_export_mesh",
    "painter_export_layer",
    "painter_bake", "painter_baking_status", "painter_bake_sets",
    "painter_set_channel", "painter_set_resolution", "painter_texture_set_tools",
    "painter_channels",
    "painter_paint_stroke", "painter_paint_path", "painter_set_brush", "painter_get_brush",
    "painter_surface_load", "painter_surface_view", "painter_surface_readback",
    "painter_surface_reference", "painter_surface_paint", "painter_surface_build",
    "painter_surface_document",
    "painter_stack_recipe", "painter_scale_projections", "painter_id_map_colors", "painter_display", "painter_assets",
    "painter_validate", "painter_wait_idle", "painter_events", "painter_jobs", "painter_project_file",
    "asset_download", "asset_library", "painter_store_status", "painter_store_search",
    "painter_store_item", "painter_store_download",
    "painter_shader", "painter_symmetry", "painter_color_management", "painter_viewport_settings",
    # what works on this machine (read-only); the smoke test, undo check and API probe are
    # diagnostics and stay in the full set
    "painter_capabilities",
    # record / replay workflows (painter-cli runs them too)
    "painter_workflow_record", "painter_workflow_run", "painter_workflows",
]

PROFILES = {"core": CORE, "texturing": TEXTURING}

#: tools a profile took off the model's list; workflows and painter-cli can still run them
HIDDEN: dict[str, object] = {}


def apply(mcp, env: dict[str, str] | None = None) -> list[str]:
    """Remove the tools outside the chosen profile. Returns the removed names."""
    env = os.environ if env is None else env
    profile = (env.get("PAINTER_MCP_PROFILE") or "full").strip().lower()
    if profile in ("", "full", "all"):
        return []
    if profile not in PROFILES:
        raise ValueError(f"PAINTER_MCP_PROFILE={profile!r}: use core, texturing or full")
    keep = set(PROFILES[profile]) | {
        t.strip() for t in (env.get("PAINTER_MCP_TOOLS") or "").split(",") if t.strip()
    }
    removed = []
    for tool in list(mcp._tool_manager.list_tools()):
        if tool.name not in keep:
            HIDDEN[tool.name] = tool
            mcp.remove_tool(tool.name)
            removed.append(tool.name)
    return removed
