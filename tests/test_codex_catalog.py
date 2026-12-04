from __future__ import annotations

from kiro_acp.cli.codex_catalog import build_catalog, reference_entry


def test_build_catalog_clones_reference_in_direct_mode() -> None:
    catalog = {
        "models": [
            {
                "slug": "gpt-5.4",
                "display_name": "x",
                "base_instructions": "You are Codex",
                "tool_mode": "direct",
                "use_responses_lite": False,
                "shell_type": "unified_exec",
                "priority": 9,
            },
            {
                "slug": "gpt-5.6-luna",
                "display_name": "luna",
                "base_instructions": "You are Codex (luna)",
                "tool_mode": "code_mode_only",
                "use_responses_lite": True,
                "prefer_websockets": True,
                "shell_type": "unified_exec",
                "priority": 1,
                "context_window": 272000,
            },
        ]
    }
    ref = reference_entry({"models": [catalog["models"][1]]})
    assert ref["slug"] == "gpt-5.6-luna"
    out = build_catalog(
        [
            {
                "id": "claude-sonnet-4.6",
                "description": "Claude Sonnet 4.6 model with 1M context window",
                "context_length": 1_000_000,
            },
            {"id": "gpt-5.6-luna", "description": None, "context_length": 200_000},
        ],
        ref,
    )
    assert [m["slug"] for m in out["models"]] == ["claude-sonnet-4.6", "gpt-5.6-luna"]
    for entry in out["models"]:
        assert entry["tool_mode"] == "direct" and entry["use_responses_lite"] is False
        assert entry["base_instructions"] == "You are Codex (luna)"
        assert entry["prefer_websockets"] is False
    assert out["models"][0]["context_window"] == 1_000_000
    assert out["models"][0]["display_name"] == "claude-sonnet-4.6 (Kiro)"


def test_reference_entry_is_chosen_by_fields_not_names() -> None:
    """No model name is hardcoded: a renamed Codex line-up still yields a template."""
    catalog = {
        "models": [
            {
                "slug": "flagship-9",
                "visibility": "list",
                "priority": 1,
                "model_messages": {"instructions_template": "You are Codex"},
                "experimental_supported_tools": ["clock", "multi_agent_v2_in_code_mode"],
            },
            {
                "slug": "steady-8",
                "visibility": "list",
                "priority": 7,
                "model_messages": {"instructions_template": "You are Codex"},
                "experimental_supported_tools": [],
                "upgrade": {"model": "flagship-9"},
            },
            {"slug": "hidden-review", "visibility": "hide", "priority": 43},
            {"slug": "no-prompt", "visibility": "list", "priority": 99},
            "not-a-model",
        ]
    }
    ref = reference_entry(catalog)
    assert ref["slug"] == "steady-8"
    out = build_catalog([{"id": "claude-opus-5.5", "context_length": 1_000_000}], ref)
    (entry,) = out["models"]
    assert entry["upgrade"] is None and entry["experimental_supported_tools"] == []
    assert entry["model_messages"] == {"instructions_template": "You are Codex"}
    # The gateway's "code" setting is Codex's code_mode_only.
    code = build_catalog([{"id": "x"}], ref, tool_mode="code")["models"][0]
    assert code["tool_mode"] == "code_mode_only"
    # Old catalogues (base_instructions, no visibility field) still work.
    old = {"models": [{"slug": "a", "base_instructions": "x", "priority": 2}, {"slug": "b"}]}
    assert reference_entry(old)["slug"] == "a"
    import pytest

    with pytest.raises(RuntimeError):
        reference_entry({"models": []})
