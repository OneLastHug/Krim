window.KRIM_ENV_RECORDS = {
  "schema_version": "execution-capabilities/1",
  "records": {
    "development": {
      "schema_version": "execution-capabilities/1",
      "session_id": "93078fe6-4042-4d21-9dcc-bbf8fd5f8327",
      "project_id": "e60d4048-a985-4bfb-9649-a774fd7a36dc",
      "environment": {
        "kind": "development",
        "target_key": "target-development",
        "mode": "development",
        "selection_source": "project",
        "project_id": "e60d4048-a985-4bfb-9649-a774fd7a36dc",
        "requested": null,
        "revision": 1,
        "identity": {
          "project_environment": "613dd62e-427c-4904-8fc7-8bacbbc3e88e",
          "project_owner": "04027de8-7d48-4167-a4d0-47ba8f2922e4",
          "workspace_id": "a06b5d2d-23ae-417c-8fdf-dd7fe8fd8f26",
          "environment_id": "dev-e60d4048-a985-4bfb-9649-a774fd7a36dc",
          "generation": 1,
          "binding_revision": 2,
          "runtime": {
            "adapter": "DevelopmentSDKLoop",
            "sandbox": null,
            "development": {
              "configuration": "2485a6692e9a5ff832619a2b2c62737ba25809ae9c62e5c2fa270f52ac9526fb",
              "contract": "c0-v1.1",
              "image_id": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
              "runtime": "docker-runsc",
              "version": "development/1"
            },
            "tools_fingerprint": "73f1737c3502c70eed14626a64600bd8d73006e70317dddff37bb6524fde7cad",
            "binding_fingerprint": "1a696afa39b48d24adbf638e3f7674cb4fa3a620fe7841f99f2195e4e465b6a7",
            "prompt_fingerprint": "afb5109a6a62a9ac4753a0fc1fdb9f01bd637a51360c6483e21e50c6ebbab45f",
            "settings_fingerprint": "6f54755560891523761626341e8b7ae7684c29c589549b4d3292ccefe0b26681"
          }
        },
        "unavailable": null,
        "reason": "开发工作区"
      },
      "environment_label": "开发工作区",
      "environment_unavailable_reason": null,
      "binding_error": null,
      "source_error": null,
      "role": {
        "agent": {
          "agent_id": "alpha",
          "version": 1
        },
        "name": "alpha",
        "role_prompt": "Role alpha",
        "model_selection": null,
        "tools": null,
        "may_delegate": false
      },
      "configured_role": {
        "agent": {
          "agent_id": "alpha",
          "version": 1
        },
        "name": "alpha",
        "role_prompt": "Role alpha",
        "model_selection": null,
        "tools": null,
        "may_delegate": false
      },
      "model_catalog": {
        "revision": 0,
        "default_selection": null,
        "gateways": []
      },
      "configured_model": null,
      "model_source": "host",
      "session_frozen_model": {},
      "run_frozen_model": {},
      "run_id": "6d743c5a-2222-459f-acb5-596ed2591dd2",
      "run_status": "completed",
      "context": {
        "source": "session.context_policy",
        "policy": {
          "max_bytes": null,
          "max_messages": null,
          "reserved_output_tokens": 2048,
          "max_tokens": 1000000,
          "compaction_trigger_tokens": 900000,
          "counter_version": "token-window/1"
        }
      },
      "environment_tools": [
        "edit",
        "find",
        "list",
        "process_status",
        "read",
        "read_output",
        "search",
        "shell",
        "stop_process",
        "write",
        "write_stdin"
      ],
      "role_tool_ceiling": null,
      "source_tool_ceiling": null,
      "policy_eligible_tools": [
        "ask_user",
        "collab_read",
        "collab_send",
        "collab_status",
        "collab_stop",
        "compact_context",
        "edit",
        "enter_plan_mode",
        "exit_plan_mode",
        "find",
        "goal_status",
        "goal_update",
        "list",
        "plan_read",
        "plan_update",
        "process_status",
        "read",
        "read_output",
        "search",
        "shell",
        "stop_process",
        "tool_search",
        "write",
        "write_stdin"
      ],
      "tools": [
        {
          "name": "shell",
          "fingerprint": "7d00f169b44a41cae5015a87bd79253e3d8c5240825570d96e8771329bd5aa0c",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "policy_evaluated_at_call",
          "last_model_fingerprint": "7d00f169b44a41cae5015a87bd79253e3d8c5240825570d96e8771329bd5aa0c"
        },
        {
          "name": "process_status",
          "fingerprint": "2d437c4ebce5c29802f41f185ffc8c8726c43025e89452973c5a757a22f26a11",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "2d437c4ebce5c29802f41f185ffc8c8726c43025e89452973c5a757a22f26a11"
        },
        {
          "name": "read_output",
          "fingerprint": "0245fd5306757f5e6b58d92a1d22fabaedaa81afa15925fc92437d48c7a33cc7",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "0245fd5306757f5e6b58d92a1d22fabaedaa81afa15925fc92437d48c7a33cc7"
        },
        {
          "name": "write_stdin",
          "fingerprint": "cb4516f94d145b3b0e13e6961d6958a6c8723a582ecb52bde7c2c694f8afe7dc",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "policy_evaluated_at_call",
          "last_model_fingerprint": "cb4516f94d145b3b0e13e6961d6958a6c8723a582ecb52bde7c2c694f8afe7dc"
        },
        {
          "name": "stop_process",
          "fingerprint": "bbaaf5ea1f3722d0a478ed3e73b080d1180d341d7cdc460c4a80b718fa789941",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "policy_evaluated_at_call",
          "last_model_fingerprint": "bbaaf5ea1f3722d0a478ed3e73b080d1180d341d7cdc460c4a80b718fa789941"
        },
        {
          "name": "read",
          "fingerprint": "ac03459c3a4896f98b3b2913eda9179c6d030137f0fa790994b28e85a47d0177",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "ac03459c3a4896f98b3b2913eda9179c6d030137f0fa790994b28e85a47d0177"
        },
        {
          "name": "list",
          "fingerprint": "9d350285abfc1ad6f4a9a07f4828853240f16b40465c16e3a93a88b24048a06f",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "9d350285abfc1ad6f4a9a07f4828853240f16b40465c16e3a93a88b24048a06f"
        },
        {
          "name": "find",
          "fingerprint": "93d29d818fcb3922255c14994c82066ef18f4d7bc65f768f0cc9bde07bdf72a4",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "93d29d818fcb3922255c14994c82066ef18f4d7bc65f768f0cc9bde07bdf72a4"
        },
        {
          "name": "search",
          "fingerprint": "43305dcb20543716ab0c079a9cf0b0697eacd1af89665f65f753523d704ad918",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "43305dcb20543716ab0c079a9cf0b0697eacd1af89665f65f753523d704ad918"
        },
        {
          "name": "write",
          "fingerprint": "a075544cb624aa70e00405ae4fc01a0aecf22d9c019c783a30559083bc225adf",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "policy_evaluated_at_call",
          "last_model_fingerprint": "a075544cb624aa70e00405ae4fc01a0aecf22d9c019c783a30559083bc225adf"
        },
        {
          "name": "edit",
          "fingerprint": "9da60212edb113f7dd2ba1db73292dc0646ae6e7584b33698034390a594eb83b",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "policy_evaluated_at_call",
          "last_model_fingerprint": "9da60212edb113f7dd2ba1db73292dc0646ae6e7584b33698034390a594eb83b"
        },
        {
          "name": "plan_read",
          "fingerprint": "b2e9d33befdd1fc6c0b5331a97c46cd18161ae596ced171fe896c46250813bf8",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "b2e9d33befdd1fc6c0b5331a97c46cd18161ae596ced171fe896c46250813bf8"
        },
        {
          "name": "plan_update",
          "fingerprint": "e93a7301e2fa501713a7bd48d0c73397979c30d0be783019af11927cb308d574",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "e93a7301e2fa501713a7bd48d0c73397979c30d0be783019af11927cb308d574"
        },
        {
          "name": "ask_user",
          "fingerprint": "990e6e4c5dac1094ca9e1803e3daec0fa3dd40f47ae9e1b3bbd677d40562254d",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "990e6e4c5dac1094ca9e1803e3daec0fa3dd40f47ae9e1b3bbd677d40562254d"
        },
        {
          "name": "enter_plan_mode",
          "fingerprint": "9430e28d964578ffe4359f9334c222be6da63fcd62fbaadb3dd80d0a53187355",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "9430e28d964578ffe4359f9334c222be6da63fcd62fbaadb3dd80d0a53187355"
        },
        {
          "name": "exit_plan_mode",
          "fingerprint": "1d446850df94f8e0a0cbac70bec85addea707ecc8281cdb273220fe2708622d0",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "1d446850df94f8e0a0cbac70bec85addea707ecc8281cdb273220fe2708622d0"
        },
        {
          "name": "memory_search",
          "fingerprint": "729bf55477078eee11d28a05fd8e14bc64bc12fc5382dcc5fefe7b8bbf43d4be",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled",
          "approval": "not_required",
          "last_model_fingerprint": "729bf55477078eee11d28a05fd8e14bc64bc12fc5382dcc5fefe7b8bbf43d4be"
        },
        {
          "name": "memory_read",
          "fingerprint": "724b3122cc742847c03e1b724d8b1f59b8e1fa34d7509d5afd89d55b63dec881",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled",
          "approval": "not_required",
          "last_model_fingerprint": "724b3122cc742847c03e1b724d8b1f59b8e1fa34d7509d5afd89d55b63dec881"
        },
        {
          "name": "memory_write",
          "fingerprint": "19482d1834868cc66999cd9b7ca42d8754ad990052001a6baf5371f9f46b23d9",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled",
          "approval": "policy_evaluated_at_call",
          "last_model_fingerprint": "19482d1834868cc66999cd9b7ca42d8754ad990052001a6baf5371f9f46b23d9"
        },
        {
          "name": "memory_delete",
          "fingerprint": "f659bef62f9366514fd3f2237b4fce632ac9a2290d2d686da16e35c7cdcd1baa",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled",
          "approval": "policy_evaluated_at_call",
          "last_model_fingerprint": "f659bef62f9366514fd3f2237b4fce632ac9a2290d2d686da16e35c7cdcd1baa"
        },
        {
          "name": "compact_context",
          "fingerprint": "0a09cd89044efc383855af6b46f6e8e9ab3d7df98937ee81c4b1760143a80832",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "0a09cd89044efc383855af6b46f6e8e9ab3d7df98937ee81c4b1760143a80832"
        },
        {
          "name": "goal_update",
          "fingerprint": "edd4c4bf971cc2860c55df44ec38f61d9ddc1a174d6ac50815fa29f40e94b246",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "edd4c4bf971cc2860c55df44ec38f61d9ddc1a174d6ac50815fa29f40e94b246"
        },
        {
          "name": "goal_status",
          "fingerprint": "e7f2c1e99cfe76c7362bde14726dc9adc498b63c5f3bf6945a7627dbd41f3fee",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "e7f2c1e99cfe76c7362bde14726dc9adc498b63c5f3bf6945a7627dbd41f3fee"
        },
        {
          "name": "view_image",
          "fingerprint": "d2461489b5b8695229848f49273ea693f1f71b3ad04990d623969f1292f7ee53",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "model_images_unavailable",
          "approval": "not_required",
          "last_model_fingerprint": "d2461489b5b8695229848f49273ea693f1f71b3ad04990d623969f1292f7ee53"
        },
        {
          "name": "collab_create_agent",
          "fingerprint": "cf7349e3341f2a48d6da22e147ae2508f37538f0cf6a2b55201cb8aaccb4d7e1",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "peer_management_not_delegated",
          "approval": "not_required"
        },
        {
          "name": "collab_create_conversation",
          "fingerprint": "5b5be029d43e2bbcfeb802a1681ef8065ca0bbfeadc8061cb539136cb498c644",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "peer_management_not_delegated",
          "approval": "not_required"
        },
        {
          "name": "collab_invite",
          "fingerprint": "7afd39ae8db6559c12ae4bf5ffd6bb85e25d6b147dc2315fc1f8866f40553e1e",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "peer_management_not_delegated",
          "approval": "not_required"
        },
        {
          "name": "collab_read",
          "fingerprint": "519e46501bf8b3fa77aacd9dc2cba366aa380c1447634fd9a058869c21daeded",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "519e46501bf8b3fa77aacd9dc2cba366aa380c1447634fd9a058869c21daeded"
        },
        {
          "name": "collab_send",
          "fingerprint": "98994a3d649cb3b11d963ba87ad175c0cbcdd7be2fcf910eaf6577efd11c5482",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "98994a3d649cb3b11d963ba87ad175c0cbcdd7be2fcf910eaf6577efd11c5482"
        },
        {
          "name": "collab_status",
          "fingerprint": "ee66f5971d7093e56a3db27285958d6fc0e4ccdd7050ca00338c234f56155c2f",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "ee66f5971d7093e56a3db27285958d6fc0e4ccdd7050ca00338c234f56155c2f"
        },
        {
          "name": "collab_stop",
          "fingerprint": "693745ad9d150f0a8d4f1cd95444a7bdd46fe40421c61fc3162a097f875f22f5",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "693745ad9d150f0a8d4f1cd95444a7bdd46fe40421c61fc3162a097f875f22f5"
        },
        {
          "name": "list_mcp_resources",
          "fingerprint": "48bb08b9383a80bcd8921974cd2a00592166009cd45ec1c365e38b456e8fef21",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "requires_mcp_resource_source",
          "approval": "not_required",
          "last_model_fingerprint": "48bb08b9383a80bcd8921974cd2a00592166009cd45ec1c365e38b456e8fef21"
        },
        {
          "name": "list_mcp_resource_templates",
          "fingerprint": "f9a5b9eba63e07b2f1e40c3a192bac122600edcf98194a9afce139053893ce51",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "requires_mcp_resource_source",
          "approval": "not_required",
          "last_model_fingerprint": "f9a5b9eba63e07b2f1e40c3a192bac122600edcf98194a9afce139053893ce51"
        },
        {
          "name": "read_mcp_resource",
          "fingerprint": "e1e11028bd6c9f1fea3ba28ddc8b5df4c78f9de8fb49774312d09eabe899d2ad",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "requires_mcp_resource_source",
          "approval": "not_required",
          "last_model_fingerprint": "e1e11028bd6c9f1fea3ba28ddc8b5df4c78f9de8fb49774312d09eabe899d2ad"
        },
        {
          "name": "tool_search",
          "fingerprint": "19f5e5fa84ec6bc64d0de9fdd811bb04753929db7a9554100182f52450a74dea",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "8b8b5366d55feca19f5a45e03a0ae2948e4a68664c8b72f91a15f743c4d6fc78"
        },
        {
          "name": "browser_action",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "browser_close",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "browser_open",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "browser_screenshot",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "browser_upload",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "close_agent",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "git_clone",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "git_commit",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "git_diff",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "git_push",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "git_tree",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "interrupt_agent",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "list_agents",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "preview_register",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "preview_status",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "preview_stop",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "send_message",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "spawn_agent",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "team_claim_task",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "team_create_task",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "team_list_tasks",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "team_reassign_task",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "team_update_task",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "wait_agent",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "web_fetch",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "web_service_not_configured"
        },
        {
          "name": "web_search",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "web_service_not_configured"
        },
        {
          "name": "workspace_diff",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "workspace_integrate",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        }
      ],
      "last_model_request_tools": {
        "fingerprint": "a656997aa139de8e67a8dabd1ea0ac321f6c0e0f2a3d485d3d3a46b6a3715432",
        "tools": [
          {
            "fingerprint": "7d00f169b44a41cae5015a87bd79253e3d8c5240825570d96e8771329bd5aa0c",
            "name": "shell"
          },
          {
            "fingerprint": "2d437c4ebce5c29802f41f185ffc8c8726c43025e89452973c5a757a22f26a11",
            "name": "process_status"
          },
          {
            "fingerprint": "0245fd5306757f5e6b58d92a1d22fabaedaa81afa15925fc92437d48c7a33cc7",
            "name": "read_output"
          },
          {
            "fingerprint": "cb4516f94d145b3b0e13e6961d6958a6c8723a582ecb52bde7c2c694f8afe7dc",
            "name": "write_stdin"
          },
          {
            "fingerprint": "bbaaf5ea1f3722d0a478ed3e73b080d1180d341d7cdc460c4a80b718fa789941",
            "name": "stop_process"
          },
          {
            "fingerprint": "ac03459c3a4896f98b3b2913eda9179c6d030137f0fa790994b28e85a47d0177",
            "name": "read"
          },
          {
            "fingerprint": "9d350285abfc1ad6f4a9a07f4828853240f16b40465c16e3a93a88b24048a06f",
            "name": "list"
          },
          {
            "fingerprint": "93d29d818fcb3922255c14994c82066ef18f4d7bc65f768f0cc9bde07bdf72a4",
            "name": "find"
          },
          {
            "fingerprint": "43305dcb20543716ab0c079a9cf0b0697eacd1af89665f65f753523d704ad918",
            "name": "search"
          },
          {
            "fingerprint": "a075544cb624aa70e00405ae4fc01a0aecf22d9c019c783a30559083bc225adf",
            "name": "write"
          },
          {
            "fingerprint": "9da60212edb113f7dd2ba1db73292dc0646ae6e7584b33698034390a594eb83b",
            "name": "edit"
          },
          {
            "fingerprint": "b2e9d33befdd1fc6c0b5331a97c46cd18161ae596ced171fe896c46250813bf8",
            "name": "plan_read"
          },
          {
            "fingerprint": "e93a7301e2fa501713a7bd48d0c73397979c30d0be783019af11927cb308d574",
            "name": "plan_update"
          },
          {
            "fingerprint": "990e6e4c5dac1094ca9e1803e3daec0fa3dd40f47ae9e1b3bbd677d40562254d",
            "name": "ask_user"
          },
          {
            "fingerprint": "9430e28d964578ffe4359f9334c222be6da63fcd62fbaadb3dd80d0a53187355",
            "name": "enter_plan_mode"
          },
          {
            "fingerprint": "1d446850df94f8e0a0cbac70bec85addea707ecc8281cdb273220fe2708622d0",
            "name": "exit_plan_mode"
          },
          {
            "fingerprint": "729bf55477078eee11d28a05fd8e14bc64bc12fc5382dcc5fefe7b8bbf43d4be",
            "name": "memory_search"
          },
          {
            "fingerprint": "724b3122cc742847c03e1b724d8b1f59b8e1fa34d7509d5afd89d55b63dec881",
            "name": "memory_read"
          },
          {
            "fingerprint": "19482d1834868cc66999cd9b7ca42d8754ad990052001a6baf5371f9f46b23d9",
            "name": "memory_write"
          },
          {
            "fingerprint": "f659bef62f9366514fd3f2237b4fce632ac9a2290d2d686da16e35c7cdcd1baa",
            "name": "memory_delete"
          },
          {
            "fingerprint": "0a09cd89044efc383855af6b46f6e8e9ab3d7df98937ee81c4b1760143a80832",
            "name": "compact_context"
          },
          {
            "fingerprint": "edd4c4bf971cc2860c55df44ec38f61d9ddc1a174d6ac50815fa29f40e94b246",
            "name": "goal_update"
          },
          {
            "fingerprint": "e7f2c1e99cfe76c7362bde14726dc9adc498b63c5f3bf6945a7627dbd41f3fee",
            "name": "goal_status"
          },
          {
            "fingerprint": "d2461489b5b8695229848f49273ea693f1f71b3ad04990d623969f1292f7ee53",
            "name": "view_image"
          },
          {
            "fingerprint": "519e46501bf8b3fa77aacd9dc2cba366aa380c1447634fd9a058869c21daeded",
            "name": "collab_read"
          },
          {
            "fingerprint": "98994a3d649cb3b11d963ba87ad175c0cbcdd7be2fcf910eaf6577efd11c5482",
            "name": "collab_send"
          },
          {
            "fingerprint": "ee66f5971d7093e56a3db27285958d6fc0e4ccdd7050ca00338c234f56155c2f",
            "name": "collab_status"
          },
          {
            "fingerprint": "693745ad9d150f0a8d4f1cd95444a7bdd46fe40421c61fc3162a097f875f22f5",
            "name": "collab_stop"
          },
          {
            "fingerprint": "48bb08b9383a80bcd8921974cd2a00592166009cd45ec1c365e38b456e8fef21",
            "name": "list_mcp_resources"
          },
          {
            "fingerprint": "f9a5b9eba63e07b2f1e40c3a192bac122600edcf98194a9afce139053893ce51",
            "name": "list_mcp_resource_templates"
          },
          {
            "fingerprint": "e1e11028bd6c9f1fea3ba28ddc8b5df4c78f9de8fb49774312d09eabe899d2ad",
            "name": "read_mcp_resource"
          },
          {
            "fingerprint": "8b8b5366d55feca19f5a45e03a0ae2948e4a68664c8b72f91a15f743c4d6fc78",
            "name": "tool_search"
          }
        ]
      },
      "pending_approvals": [],
      "execution_policy": "bypass"
    },
    "sandbox": {
      "schema_version": "execution-capabilities/1",
      "session_id": "baba0511-549f-4623-b56d-fe12a385e48b",
      "project_id": "8b794638-f181-4aa2-8bb2-ac0f362d4844",
      "environment": {
        "kind": "sandbox",
        "target_key": "target-http",
        "mode": "sandbox",
        "selection_source": "host",
        "project_id": "8b794638-f181-4aa2-8bb2-ac0f362d4844",
        "requested": null,
        "revision": 0,
        "identity": {
          "project_environment": "bd0246e1-ae29-493e-8f5b-c2c92cf59b50",
          "project_owner": "c36b8c60-a169-4b39-87ff-f814c2b1d207",
          "workspace_id": "bc03d527-acd6-47bd-9b7e-7a657166c051",
          "configuration": "b5025adc24de41d57ca2d91cf2e53cba374215b50920e4297df3eaab1ff258ed",
          "runtime": {
            "adapter": "AgentLoop",
            "sandbox": {
              "completion": "sandbox-completion/1-when-declared-otherwise-receipt-only",
              "image": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
              "implementation": {
                "digest": "580f5d3bccd2064e3218653ff7d64c2632bc94befaf93942f01fc2a15fd47ef0",
                "id": "krim_agent.sandbox.operations.SandboxOperations",
                "version": "1"
              },
              "version": "sandbox/1"
            },
            "development": null,
            "tools_fingerprint": "891514502730da0a8f7d937e1a9b1a055b9c519b0be66f75d2ab9182c69f1bbb",
            "binding_fingerprint": "92b71fda91c9b94d465a9f4a593f3e074e0aecf529189be7a7c0a5a47e4d475f",
            "prompt_fingerprint": "2f9ea0eafa08e06bd901bcec8027727f93157fee010cd4d4d3cce53b27b59e13",
            "settings_fingerprint": "6f54755560891523761626341e8b7ae7684c29c589549b4d3292ccefe0b26681"
          }
        },
        "unavailable": null,
        "reason": "脚本沙箱"
      },
      "environment_label": "脚本沙箱",
      "environment_unavailable_reason": null,
      "binding_error": null,
      "source_error": null,
      "role": null,
      "configured_role": null,
      "model_catalog": {
        "revision": 0,
        "default_selection": null,
        "gateways": []
      },
      "configured_model": null,
      "model_source": "host",
      "session_frozen_model": {},
      "run_frozen_model": null,
      "run_id": null,
      "run_status": null,
      "context": {
        "source": "session.context_policy",
        "policy": {
          "max_bytes": null,
          "max_messages": null,
          "reserved_output_tokens": 2048,
          "max_tokens": 1000000,
          "compaction_trigger_tokens": 900000,
          "counter_version": "token-window/1"
        }
      },
      "environment_tools": [
        "sandbox_command_run",
        "sandbox_find",
        "sandbox_list",
        "sandbox_mkdir",
        "sandbox_patch",
        "sandbox_preview_replace",
        "sandbox_project",
        "sandbox_read",
        "sandbox_remove",
        "sandbox_rename",
        "sandbox_search",
        "sandbox_task_cancel",
        "sandbox_task_log",
        "sandbox_task_start",
        "sandbox_task_status",
        "sandbox_task_wait",
        "sandbox_write"
      ],
      "role_tool_ceiling": null,
      "source_tool_ceiling": null,
      "policy_eligible_tools": [
        "ask_user",
        "collab_create_agent",
        "collab_create_conversation",
        "collab_invite",
        "collab_read",
        "collab_send",
        "collab_status",
        "collab_stop",
        "compact_context",
        "enter_plan_mode",
        "exit_plan_mode",
        "goal_status",
        "goal_update",
        "plan_read",
        "plan_update",
        "sandbox_command_run",
        "sandbox_find",
        "sandbox_list",
        "sandbox_mkdir",
        "sandbox_patch",
        "sandbox_preview_replace",
        "sandbox_project",
        "sandbox_read",
        "sandbox_remove",
        "sandbox_rename",
        "sandbox_search",
        "sandbox_task_cancel",
        "sandbox_task_log",
        "sandbox_task_start",
        "sandbox_task_status",
        "sandbox_task_wait",
        "sandbox_write",
        "tool_search"
      ],
      "tools": [
        {
          "name": "sandbox_project",
          "fingerprint": "47121081f0c7f2c1122e9b1de5ec78d9750a9b2397b3daa6449f3a85950c7dd4",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "sandbox_command_run",
          "fingerprint": "8199b7f8530df125acc830e9af9aee346892da9622e3dba2e4ce441176228318",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "sandbox_task_start",
          "fingerprint": "1836bb9a5755bff12affcb7999e3e2faf92e54f70db3f8806016fe893c0e10cf",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "sandbox_task_status",
          "fingerprint": "fac3e003df73886253435e91edd052c469a5efe6e7cc2debd26f8c881a9a2974",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "sandbox_task_log",
          "fingerprint": "0a6db6c20e18ee621be6a03e85416762f83dbd4d44ff1a4339443b0810221eb8",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "sandbox_task_wait",
          "fingerprint": "1532bd2ec58645426b29d80dfbe857b5bce60940ddd222b6a88427daafe9e50e",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "sandbox_task_cancel",
          "fingerprint": "659230b1c6468f996c59c044613b8c995b629c79db4ce965914389f379ba8c45",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "sandbox_read",
          "fingerprint": "cc884d7f7218ad4c498f37c64b2060c18218766344081322f283a0ad0b1a4b26",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "sandbox_list",
          "fingerprint": "9cff0c242f81c069b23b56cb1c77fe0bff3734eaa3f34779f859a79a25f47442",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "sandbox_find",
          "fingerprint": "a473281adfb9a74801de9b8cc635d04d35c388fd13ab86f7450b06c7468b0ab4",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "sandbox_search",
          "fingerprint": "a1e3dfd7fe2a77d5be056c5c52f31f257108a6e002c253862329b9478ef248f0",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "sandbox_preview_replace",
          "fingerprint": "8bc0f76081228cabd10571acb464ca3281cd4854f4a5b451312e0ea4b6fc1431",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "sandbox_write",
          "fingerprint": "ca9f3d8a8b91bdee6d4eff71dc9a5ee004cbaf9ce72f2d63c07486e1d9c30c2f",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "sandbox_mkdir",
          "fingerprint": "1f9b56bda3aa062f2c8b3e54b544c46fdebe53945b121ce1ccc55e78521c5a36",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "sandbox_remove",
          "fingerprint": "9145171a3028c852bc1323bce8fc5a7b23318ad3e2f4b7c98f53e7417a610f8c",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "sandbox_patch",
          "fingerprint": "d4cef8b16acfcf5aa9ccdb32b6458a63d185f00791dec4a6b75eb0b536e682c9",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "sandbox_rename",
          "fingerprint": "9ccaa71ace690313379c5f871d3704438391a5465406cfbc3b733fa42f10ee7a",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "plan_read",
          "fingerprint": "b2e9d33befdd1fc6c0b5331a97c46cd18161ae596ced171fe896c46250813bf8",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "plan_update",
          "fingerprint": "e93a7301e2fa501713a7bd48d0c73397979c30d0be783019af11927cb308d574",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "ask_user",
          "fingerprint": "990e6e4c5dac1094ca9e1803e3daec0fa3dd40f47ae9e1b3bbd677d40562254d",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "enter_plan_mode",
          "fingerprint": "9430e28d964578ffe4359f9334c222be6da63fcd62fbaadb3dd80d0a53187355",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "exit_plan_mode",
          "fingerprint": "1d446850df94f8e0a0cbac70bec85addea707ecc8281cdb273220fe2708622d0",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "memory_search",
          "fingerprint": "729bf55477078eee11d28a05fd8e14bc64bc12fc5382dcc5fefe7b8bbf43d4be",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled",
          "approval": "not_required"
        },
        {
          "name": "memory_read",
          "fingerprint": "724b3122cc742847c03e1b724d8b1f59b8e1fa34d7509d5afd89d55b63dec881",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled",
          "approval": "not_required"
        },
        {
          "name": "memory_write",
          "fingerprint": "19482d1834868cc66999cd9b7ca42d8754ad990052001a6baf5371f9f46b23d9",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled",
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "memory_delete",
          "fingerprint": "f659bef62f9366514fd3f2237b4fce632ac9a2290d2d686da16e35c7cdcd1baa",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled",
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "compact_context",
          "fingerprint": "0a09cd89044efc383855af6b46f6e8e9ab3d7df98937ee81c4b1760143a80832",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "goal_update",
          "fingerprint": "edd4c4bf971cc2860c55df44ec38f61d9ddc1a174d6ac50815fa29f40e94b246",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "goal_status",
          "fingerprint": "e7f2c1e99cfe76c7362bde14726dc9adc498b63c5f3bf6945a7627dbd41f3fee",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "view_image",
          "fingerprint": "d2461489b5b8695229848f49273ea693f1f71b3ad04990d623969f1292f7ee53",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "model_images_unavailable",
          "approval": "not_required"
        },
        {
          "name": "collab_create_agent",
          "fingerprint": "cf7349e3341f2a48d6da22e147ae2508f37538f0cf6a2b55201cb8aaccb4d7e1",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "collab_create_conversation",
          "fingerprint": "5b5be029d43e2bbcfeb802a1681ef8065ca0bbfeadc8061cb539136cb498c644",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "collab_invite",
          "fingerprint": "7afd39ae8db6559c12ae4bf5ffd6bb85e25d6b147dc2315fc1f8866f40553e1e",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "collab_read",
          "fingerprint": "519e46501bf8b3fa77aacd9dc2cba366aa380c1447634fd9a058869c21daeded",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "collab_send",
          "fingerprint": "98994a3d649cb3b11d963ba87ad175c0cbcdd7be2fcf910eaf6577efd11c5482",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "collab_status",
          "fingerprint": "ee66f5971d7093e56a3db27285958d6fc0e4ccdd7050ca00338c234f56155c2f",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "collab_stop",
          "fingerprint": "693745ad9d150f0a8d4f1cd95444a7bdd46fe40421c61fc3162a097f875f22f5",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "list_mcp_resources",
          "fingerprint": "48bb08b9383a80bcd8921974cd2a00592166009cd45ec1c365e38b456e8fef21",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "requires_mcp_resource_source",
          "approval": "not_required"
        },
        {
          "name": "list_mcp_resource_templates",
          "fingerprint": "f9a5b9eba63e07b2f1e40c3a192bac122600edcf98194a9afce139053893ce51",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "requires_mcp_resource_source",
          "approval": "not_required"
        },
        {
          "name": "read_mcp_resource",
          "fingerprint": "e1e11028bd6c9f1fea3ba28ddc8b5df4c78f9de8fb49774312d09eabe899d2ad",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "requires_mcp_resource_source",
          "approval": "not_required"
        },
        {
          "name": "tool_search",
          "fingerprint": "f6a77197607cbc05f161b6f640d0a329b8f203e41a4afdff56ff4ae4f52aa1e0",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "browser_action",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "browser_close",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "browser_open",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "browser_screenshot",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "browser_upload",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "close_agent",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "edit",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "find",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "git_clone",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "git_commit",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "git_diff",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "git_push",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "git_tree",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "interrupt_agent",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "list",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "list_agents",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "preview_register",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "preview_status",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "preview_stop",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "process_status",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "read",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "read_output",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "search",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "send_message",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "shell",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "spawn_agent",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "stop_process",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "team_claim_task",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "team_create_task",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "team_list_tasks",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "team_reassign_task",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "team_update_task",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "wait_agent",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "web_fetch",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "web_service_not_configured"
        },
        {
          "name": "web_search",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "web_service_not_configured"
        },
        {
          "name": "workspace_diff",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "workspace_integrate",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "write",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "write_stdin",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        }
      ],
      "last_model_request_tools": null,
      "pending_approvals": [],
      "execution_policy": "bypass"
    },
    "none": {
      "schema_version": "execution-capabilities/1",
      "session_id": "c36ad770-c494-4330-9b36-abae03dc15f7",
      "project_id": null,
      "environment": {
        "kind": "none",
        "target_key": "target-http",
        "mode": "auto",
        "selection_source": "host",
        "project_id": null,
        "requested": null,
        "revision": 0,
        "identity": {
          "runtime": {
            "adapter": "AgentLoop",
            "sandbox": {
              "completion": "sandbox-completion/1-when-declared-otherwise-receipt-only",
              "image": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
              "implementation": {
                "digest": "580f5d3bccd2064e3218653ff7d64c2632bc94befaf93942f01fc2a15fd47ef0",
                "id": "krim_agent.sandbox.operations.SandboxOperations",
                "version": "1"
              },
              "version": "sandbox/1"
            },
            "development": null,
            "tools_fingerprint": "891514502730da0a8f7d937e1a9b1a055b9c519b0be66f75d2ab9182c69f1bbb",
            "binding_fingerprint": "92b71fda91c9b94d465a9f4a593f3e074e0aecf529189be7a7c0a5a47e4d475f",
            "prompt_fingerprint": "2f9ea0eafa08e06bd901bcec8027727f93157fee010cd4d4d3cce53b27b59e13",
            "settings_fingerprint": "6f54755560891523761626341e8b7ae7684c29c589549b4d3292ccefe0b26681"
          }
        },
        "unavailable": null,
        "reason": "未关联项目：通用会话与已启用的非项目能力"
      },
      "environment_label": "未关联项目",
      "environment_unavailable_reason": null,
      "binding_error": null,
      "source_error": null,
      "role": null,
      "configured_role": null,
      "model_catalog": {
        "revision": 0,
        "default_selection": null,
        "gateways": []
      },
      "configured_model": null,
      "model_source": "host",
      "session_frozen_model": {},
      "run_frozen_model": null,
      "run_id": null,
      "run_status": null,
      "context": {
        "source": "session.context_policy",
        "policy": {
          "max_bytes": null,
          "max_messages": null,
          "reserved_output_tokens": 2048,
          "max_tokens": 1000000,
          "compaction_trigger_tokens": 900000,
          "counter_version": "token-window/1"
        }
      },
      "environment_tools": [],
      "role_tool_ceiling": null,
      "source_tool_ceiling": null,
      "policy_eligible_tools": [
        "ask_user",
        "collab_create_agent",
        "collab_create_conversation",
        "collab_invite",
        "collab_read",
        "collab_send",
        "collab_status",
        "collab_stop",
        "compact_context",
        "enter_plan_mode",
        "exit_plan_mode",
        "goal_status",
        "goal_update",
        "plan_read",
        "plan_update",
        "tool_search"
      ],
      "tools": [
        {
          "name": "sandbox_project",
          "fingerprint": "47121081f0c7f2c1122e9b1de5ec78d9750a9b2397b3daa6449f3a85950c7dd4",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "project_not_associated",
          "approval": "not_required"
        },
        {
          "name": "sandbox_command_run",
          "fingerprint": "8199b7f8530df125acc830e9af9aee346892da9622e3dba2e4ce441176228318",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "project_not_associated",
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "sandbox_task_start",
          "fingerprint": "1836bb9a5755bff12affcb7999e3e2faf92e54f70db3f8806016fe893c0e10cf",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "project_not_associated",
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "sandbox_task_status",
          "fingerprint": "fac3e003df73886253435e91edd052c469a5efe6e7cc2debd26f8c881a9a2974",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "project_not_associated",
          "approval": "not_required"
        },
        {
          "name": "sandbox_task_log",
          "fingerprint": "0a6db6c20e18ee621be6a03e85416762f83dbd4d44ff1a4339443b0810221eb8",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "project_not_associated",
          "approval": "not_required"
        },
        {
          "name": "sandbox_task_wait",
          "fingerprint": "1532bd2ec58645426b29d80dfbe857b5bce60940ddd222b6a88427daafe9e50e",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "project_not_associated",
          "approval": "not_required"
        },
        {
          "name": "sandbox_task_cancel",
          "fingerprint": "659230b1c6468f996c59c044613b8c995b629c79db4ce965914389f379ba8c45",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "project_not_associated",
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "sandbox_read",
          "fingerprint": "cc884d7f7218ad4c498f37c64b2060c18218766344081322f283a0ad0b1a4b26",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "project_not_associated",
          "approval": "not_required"
        },
        {
          "name": "sandbox_list",
          "fingerprint": "9cff0c242f81c069b23b56cb1c77fe0bff3734eaa3f34779f859a79a25f47442",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "project_not_associated",
          "approval": "not_required"
        },
        {
          "name": "sandbox_find",
          "fingerprint": "a473281adfb9a74801de9b8cc635d04d35c388fd13ab86f7450b06c7468b0ab4",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "project_not_associated",
          "approval": "not_required"
        },
        {
          "name": "sandbox_search",
          "fingerprint": "a1e3dfd7fe2a77d5be056c5c52f31f257108a6e002c253862329b9478ef248f0",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "project_not_associated",
          "approval": "not_required"
        },
        {
          "name": "sandbox_preview_replace",
          "fingerprint": "8bc0f76081228cabd10571acb464ca3281cd4854f4a5b451312e0ea4b6fc1431",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "project_not_associated",
          "approval": "not_required"
        },
        {
          "name": "sandbox_write",
          "fingerprint": "ca9f3d8a8b91bdee6d4eff71dc9a5ee004cbaf9ce72f2d63c07486e1d9c30c2f",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "project_not_associated",
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "sandbox_mkdir",
          "fingerprint": "1f9b56bda3aa062f2c8b3e54b544c46fdebe53945b121ce1ccc55e78521c5a36",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "project_not_associated",
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "sandbox_remove",
          "fingerprint": "9145171a3028c852bc1323bce8fc5a7b23318ad3e2f4b7c98f53e7417a610f8c",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "project_not_associated",
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "sandbox_patch",
          "fingerprint": "d4cef8b16acfcf5aa9ccdb32b6458a63d185f00791dec4a6b75eb0b536e682c9",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "project_not_associated",
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "sandbox_rename",
          "fingerprint": "9ccaa71ace690313379c5f871d3704438391a5465406cfbc3b733fa42f10ee7a",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "project_not_associated",
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "plan_read",
          "fingerprint": "b2e9d33befdd1fc6c0b5331a97c46cd18161ae596ced171fe896c46250813bf8",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "plan_update",
          "fingerprint": "e93a7301e2fa501713a7bd48d0c73397979c30d0be783019af11927cb308d574",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "ask_user",
          "fingerprint": "990e6e4c5dac1094ca9e1803e3daec0fa3dd40f47ae9e1b3bbd677d40562254d",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "enter_plan_mode",
          "fingerprint": "9430e28d964578ffe4359f9334c222be6da63fcd62fbaadb3dd80d0a53187355",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "exit_plan_mode",
          "fingerprint": "1d446850df94f8e0a0cbac70bec85addea707ecc8281cdb273220fe2708622d0",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "memory_search",
          "fingerprint": "729bf55477078eee11d28a05fd8e14bc64bc12fc5382dcc5fefe7b8bbf43d4be",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled",
          "approval": "not_required"
        },
        {
          "name": "memory_read",
          "fingerprint": "724b3122cc742847c03e1b724d8b1f59b8e1fa34d7509d5afd89d55b63dec881",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled",
          "approval": "not_required"
        },
        {
          "name": "memory_write",
          "fingerprint": "19482d1834868cc66999cd9b7ca42d8754ad990052001a6baf5371f9f46b23d9",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled",
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "memory_delete",
          "fingerprint": "f659bef62f9366514fd3f2237b4fce632ac9a2290d2d686da16e35c7cdcd1baa",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled",
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "compact_context",
          "fingerprint": "0a09cd89044efc383855af6b46f6e8e9ab3d7df98937ee81c4b1760143a80832",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "goal_update",
          "fingerprint": "edd4c4bf971cc2860c55df44ec38f61d9ddc1a174d6ac50815fa29f40e94b246",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "goal_status",
          "fingerprint": "e7f2c1e99cfe76c7362bde14726dc9adc498b63c5f3bf6945a7627dbd41f3fee",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "view_image",
          "fingerprint": "d2461489b5b8695229848f49273ea693f1f71b3ad04990d623969f1292f7ee53",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "model_images_unavailable",
          "approval": "not_required"
        },
        {
          "name": "collab_create_agent",
          "fingerprint": "cf7349e3341f2a48d6da22e147ae2508f37538f0cf6a2b55201cb8aaccb4d7e1",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "collab_create_conversation",
          "fingerprint": "5b5be029d43e2bbcfeb802a1681ef8065ca0bbfeadc8061cb539136cb498c644",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "collab_invite",
          "fingerprint": "7afd39ae8db6559c12ae4bf5ffd6bb85e25d6b147dc2315fc1f8866f40553e1e",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "collab_read",
          "fingerprint": "519e46501bf8b3fa77aacd9dc2cba366aa380c1447634fd9a058869c21daeded",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "collab_send",
          "fingerprint": "98994a3d649cb3b11d963ba87ad175c0cbcdd7be2fcf910eaf6577efd11c5482",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "collab_status",
          "fingerprint": "ee66f5971d7093e56a3db27285958d6fc0e4ccdd7050ca00338c234f56155c2f",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "collab_stop",
          "fingerprint": "693745ad9d150f0a8d4f1cd95444a7bdd46fe40421c61fc3162a097f875f22f5",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "list_mcp_resources",
          "fingerprint": "48bb08b9383a80bcd8921974cd2a00592166009cd45ec1c365e38b456e8fef21",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "requires_mcp_resource_source",
          "approval": "not_required"
        },
        {
          "name": "list_mcp_resource_templates",
          "fingerprint": "f9a5b9eba63e07b2f1e40c3a192bac122600edcf98194a9afce139053893ce51",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "requires_mcp_resource_source",
          "approval": "not_required"
        },
        {
          "name": "read_mcp_resource",
          "fingerprint": "e1e11028bd6c9f1fea3ba28ddc8b5df4c78f9de8fb49774312d09eabe899d2ad",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "requires_mcp_resource_source",
          "approval": "not_required"
        },
        {
          "name": "tool_search",
          "fingerprint": "f6a77197607cbc05f161b6f640d0a329b8f203e41a4afdff56ff4ae4f52aa1e0",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "browser_action",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "project_not_associated"
        },
        {
          "name": "browser_close",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "project_not_associated"
        },
        {
          "name": "browser_open",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "project_not_associated"
        },
        {
          "name": "browser_screenshot",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "project_not_associated"
        },
        {
          "name": "browser_upload",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "project_not_associated"
        },
        {
          "name": "close_agent",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "edit",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "project_not_associated"
        },
        {
          "name": "find",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "project_not_associated"
        },
        {
          "name": "git_clone",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "project_not_associated"
        },
        {
          "name": "git_commit",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "project_not_associated"
        },
        {
          "name": "git_diff",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "project_not_associated"
        },
        {
          "name": "git_push",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "project_not_associated"
        },
        {
          "name": "git_tree",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "project_not_associated"
        },
        {
          "name": "interrupt_agent",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "list",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "project_not_associated"
        },
        {
          "name": "list_agents",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "preview_register",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "project_not_associated"
        },
        {
          "name": "preview_status",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "project_not_associated"
        },
        {
          "name": "preview_stop",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "project_not_associated"
        },
        {
          "name": "process_status",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "project_not_associated"
        },
        {
          "name": "read",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "project_not_associated"
        },
        {
          "name": "read_output",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "project_not_associated"
        },
        {
          "name": "search",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "project_not_associated"
        },
        {
          "name": "send_message",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "shell",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "project_not_associated"
        },
        {
          "name": "spawn_agent",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "stop_process",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "project_not_associated"
        },
        {
          "name": "team_claim_task",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "team_create_task",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "team_list_tasks",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "team_reassign_task",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "team_update_task",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "wait_agent",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "web_fetch",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "web_service_not_configured"
        },
        {
          "name": "web_search",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "web_service_not_configured"
        },
        {
          "name": "workspace_diff",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "workspace_integrate",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "write",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "project_not_associated"
        },
        {
          "name": "write_stdin",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "project_not_associated"
        }
      ],
      "last_model_request_tools": null,
      "pending_approvals": [],
      "execution_policy": "manual"
    },
    "gateway": {
      "schema_version": "execution-capabilities/1",
      "session_id": "caa47493-9577-4a94-a2ea-1b6ce6e69989",
      "project_id": "4211859a-db06-4735-a277-9c251b529b5a",
      "environment": {
        "kind": "development",
        "target_key": "target-development",
        "mode": "development",
        "selection_source": "project",
        "project_id": "4211859a-db06-4735-a277-9c251b529b5a",
        "requested": null,
        "revision": 1,
        "identity": {
          "project_environment": "a3917832-ab6f-4465-98fc-eb1da87cd997",
          "project_owner": "1c23a6d0-ba7f-46d4-8f4b-79760c7f2221",
          "workspace_id": "c5b0f274-a0a7-47d0-9c3d-35643a4f9c05",
          "environment_id": "dev-4211859a-db06-4735-a277-9c251b529b5a",
          "generation": 1,
          "binding_revision": 2,
          "runtime": {
            "adapter": "DevelopmentSDKLoop",
            "sandbox": null,
            "development": {
              "configuration": "81b30c401709382b8d12c184eaab2496e7a14210ba22973e1bb745365bbf5245",
              "contract": "c0-v1.1",
              "image_id": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
              "runtime": "docker-runsc",
              "version": "development/1"
            },
            "tools_fingerprint": "73f1737c3502c70eed14626a64600bd8d73006e70317dddff37bb6524fde7cad",
            "binding_fingerprint": "4046da900d25381afe38ee56d0fae418559e727ccaac30eccff71eebe1befcc2",
            "prompt_fingerprint": "afb5109a6a62a9ac4753a0fc1fdb9f01bd637a51360c6483e21e50c6ebbab45f",
            "settings_fingerprint": "6f54755560891523761626341e8b7ae7684c29c589549b4d3292ccefe0b26681"
          }
        },
        "unavailable": null,
        "reason": "开发工作区"
      },
      "environment_label": "开发工作区",
      "environment_unavailable_reason": null,
      "binding_error": null,
      "source_error": null,
      "role": null,
      "configured_role": null,
      "model_catalog": {
        "revision": 1,
        "default_selection": {
          "gateway_id": "local-fixture",
          "model_id": "model-a",
          "reasoning_level": "low"
        },
        "gateways": [
          {
            "gateway_id": "local-fixture",
            "name": "Local fixture",
            "models": [
              {
                "id": "model-a",
                "display_name": "model-a",
                "allow_images": false,
                "max_output_tokens": 512,
                "reasoning_levels": {
                  "high": {
                    "effort": "high",
                    "thinking": null,
                    "display_name": null
                  },
                  "low": {
                    "effort": "low",
                    "thinking": null,
                    "display_name": null
                  }
                }
              },
              {
                "id": "model-b",
                "display_name": "model-b",
                "allow_images": false,
                "max_output_tokens": 512,
                "reasoning_levels": {
                  "high": {
                    "effort": "high",
                    "thinking": null,
                    "display_name": null
                  },
                  "low": {
                    "effort": "low",
                    "thinking": null,
                    "display_name": null
                  }
                }
              }
            ]
          }
        ]
      },
      "configured_model": {
        "gateway_id": "local-fixture",
        "model_id": "model-b",
        "reasoning_level": "high"
      },
      "model_source": "session",
      "session_frozen_model": {
        "model": "model-b",
        "reasoning_effort": "high",
        "selection": {
          "gateway_id": "local-fixture",
          "model_id": "model-b",
          "reasoning_level": "high"
        },
        "gateway_revision": 1
      },
      "run_frozen_model": null,
      "run_id": null,
      "run_status": null,
      "context": {
        "source": "session.context_policy",
        "policy": {
          "max_bytes": null,
          "max_messages": null,
          "reserved_output_tokens": 512,
          "max_tokens": 1000000,
          "compaction_trigger_tokens": 900000,
          "counter_version": "token-window/1"
        }
      },
      "environment_tools": [
        "edit",
        "find",
        "list",
        "process_status",
        "read",
        "read_output",
        "search",
        "shell",
        "stop_process",
        "write",
        "write_stdin"
      ],
      "role_tool_ceiling": null,
      "source_tool_ceiling": null,
      "policy_eligible_tools": [
        "ask_user",
        "collab_create_agent",
        "collab_create_conversation",
        "collab_invite",
        "collab_read",
        "collab_send",
        "collab_status",
        "collab_stop",
        "compact_context",
        "edit",
        "enter_plan_mode",
        "exit_plan_mode",
        "find",
        "goal_status",
        "goal_update",
        "list",
        "plan_read",
        "plan_update",
        "process_status",
        "read",
        "read_output",
        "search",
        "shell",
        "stop_process",
        "tool_search",
        "write",
        "write_stdin"
      ],
      "tools": [
        {
          "name": "shell",
          "fingerprint": "7d00f169b44a41cae5015a87bd79253e3d8c5240825570d96e8771329bd5aa0c",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "process_status",
          "fingerprint": "2d437c4ebce5c29802f41f185ffc8c8726c43025e89452973c5a757a22f26a11",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "read_output",
          "fingerprint": "0245fd5306757f5e6b58d92a1d22fabaedaa81afa15925fc92437d48c7a33cc7",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "write_stdin",
          "fingerprint": "cb4516f94d145b3b0e13e6961d6958a6c8723a582ecb52bde7c2c694f8afe7dc",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "stop_process",
          "fingerprint": "bbaaf5ea1f3722d0a478ed3e73b080d1180d341d7cdc460c4a80b718fa789941",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "read",
          "fingerprint": "ac03459c3a4896f98b3b2913eda9179c6d030137f0fa790994b28e85a47d0177",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "list",
          "fingerprint": "9d350285abfc1ad6f4a9a07f4828853240f16b40465c16e3a93a88b24048a06f",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "find",
          "fingerprint": "93d29d818fcb3922255c14994c82066ef18f4d7bc65f768f0cc9bde07bdf72a4",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "search",
          "fingerprint": "43305dcb20543716ab0c079a9cf0b0697eacd1af89665f65f753523d704ad918",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "write",
          "fingerprint": "a075544cb624aa70e00405ae4fc01a0aecf22d9c019c783a30559083bc225adf",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "edit",
          "fingerprint": "9da60212edb113f7dd2ba1db73292dc0646ae6e7584b33698034390a594eb83b",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "plan_read",
          "fingerprint": "b2e9d33befdd1fc6c0b5331a97c46cd18161ae596ced171fe896c46250813bf8",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "plan_update",
          "fingerprint": "e93a7301e2fa501713a7bd48d0c73397979c30d0be783019af11927cb308d574",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "ask_user",
          "fingerprint": "990e6e4c5dac1094ca9e1803e3daec0fa3dd40f47ae9e1b3bbd677d40562254d",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "enter_plan_mode",
          "fingerprint": "9430e28d964578ffe4359f9334c222be6da63fcd62fbaadb3dd80d0a53187355",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "exit_plan_mode",
          "fingerprint": "1d446850df94f8e0a0cbac70bec85addea707ecc8281cdb273220fe2708622d0",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "memory_search",
          "fingerprint": "729bf55477078eee11d28a05fd8e14bc64bc12fc5382dcc5fefe7b8bbf43d4be",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled",
          "approval": "not_required"
        },
        {
          "name": "memory_read",
          "fingerprint": "724b3122cc742847c03e1b724d8b1f59b8e1fa34d7509d5afd89d55b63dec881",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled",
          "approval": "not_required"
        },
        {
          "name": "memory_write",
          "fingerprint": "19482d1834868cc66999cd9b7ca42d8754ad990052001a6baf5371f9f46b23d9",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled",
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "memory_delete",
          "fingerprint": "f659bef62f9366514fd3f2237b4fce632ac9a2290d2d686da16e35c7cdcd1baa",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled",
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "compact_context",
          "fingerprint": "0a09cd89044efc383855af6b46f6e8e9ab3d7df98937ee81c4b1760143a80832",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "goal_update",
          "fingerprint": "edd4c4bf971cc2860c55df44ec38f61d9ddc1a174d6ac50815fa29f40e94b246",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "goal_status",
          "fingerprint": "e7f2c1e99cfe76c7362bde14726dc9adc498b63c5f3bf6945a7627dbd41f3fee",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "view_image",
          "fingerprint": "d2461489b5b8695229848f49273ea693f1f71b3ad04990d623969f1292f7ee53",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "model_images_unavailable",
          "approval": "not_required"
        },
        {
          "name": "collab_create_agent",
          "fingerprint": "cf7349e3341f2a48d6da22e147ae2508f37538f0cf6a2b55201cb8aaccb4d7e1",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "collab_create_conversation",
          "fingerprint": "5b5be029d43e2bbcfeb802a1681ef8065ca0bbfeadc8061cb539136cb498c644",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "collab_invite",
          "fingerprint": "7afd39ae8db6559c12ae4bf5ffd6bb85e25d6b147dc2315fc1f8866f40553e1e",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "collab_read",
          "fingerprint": "519e46501bf8b3fa77aacd9dc2cba366aa380c1447634fd9a058869c21daeded",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "collab_send",
          "fingerprint": "98994a3d649cb3b11d963ba87ad175c0cbcdd7be2fcf910eaf6577efd11c5482",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "collab_status",
          "fingerprint": "ee66f5971d7093e56a3db27285958d6fc0e4ccdd7050ca00338c234f56155c2f",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "collab_stop",
          "fingerprint": "693745ad9d150f0a8d4f1cd95444a7bdd46fe40421c61fc3162a097f875f22f5",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "list_mcp_resources",
          "fingerprint": "48bb08b9383a80bcd8921974cd2a00592166009cd45ec1c365e38b456e8fef21",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "requires_mcp_resource_source",
          "approval": "not_required"
        },
        {
          "name": "list_mcp_resource_templates",
          "fingerprint": "f9a5b9eba63e07b2f1e40c3a192bac122600edcf98194a9afce139053893ce51",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "requires_mcp_resource_source",
          "approval": "not_required"
        },
        {
          "name": "read_mcp_resource",
          "fingerprint": "e1e11028bd6c9f1fea3ba28ddc8b5df4c78f9de8fb49774312d09eabe899d2ad",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "requires_mcp_resource_source",
          "approval": "not_required"
        },
        {
          "name": "tool_search",
          "fingerprint": "19f5e5fa84ec6bc64d0de9fdd811bb04753929db7a9554100182f52450a74dea",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required"
        },
        {
          "name": "browser_action",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "browser_close",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "browser_open",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "browser_screenshot",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "browser_upload",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "close_agent",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "git_clone",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "git_commit",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "git_diff",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "git_push",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "git_tree",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "interrupt_agent",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "list_agents",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "preview_register",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "preview_status",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "preview_stop",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "send_message",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "spawn_agent",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "team_claim_task",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "team_create_task",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "team_list_tasks",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "team_reassign_task",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "team_update_task",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "wait_agent",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "web_fetch",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "web_service_not_configured"
        },
        {
          "name": "web_search",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "web_service_not_configured"
        },
        {
          "name": "workspace_diff",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "workspace_integrate",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        }
      ],
      "last_model_request_tools": null,
      "pending_approvals": [],
      "execution_policy": "bypass"
    },
    "unavailable": {
      "schema_version": "execution-capabilities/1",
      "session_id": "42e1ad21-ca67-4e56-aaf9-fe0247404100",
      "project_id": "f6c8fd95-ec6f-4c74-b742-48273a80e3d3",
      "environment": {
        "kind": "development",
        "target_key": "target-development",
        "mode": "development",
        "selection_source": "project",
        "project_id": "f6c8fd95-ec6f-4c74-b742-48273a80e3d3",
        "requested": null,
        "revision": 1,
        "identity": {
          "project_environment": "64b682cf-891c-460b-b90b-18845090d302",
          "project_owner": "0865c0c6-e79c-410c-9a55-2e984427c8b9",
          "workspace_id": "c3a12e4b-6923-4bb6-a258-38c8f70e2237",
          "environment_id": "dev-f6c8fd95-ec6f-4c74-b742-48273a80e3d3",
          "generation": 1,
          "binding_revision": 2,
          "runtime": {
            "adapter": "DevelopmentSDKLoop",
            "sandbox": null,
            "development": {
              "configuration": "e5cc6a36bd1f412e53761b962e79720bf149252b442dd7d971eb698f8cefa9b4",
              "contract": "c0-v1.1",
              "image_id": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
              "runtime": "docker-runsc",
              "version": "development/1"
            },
            "tools_fingerprint": "73f1737c3502c70eed14626a64600bd8d73006e70317dddff37bb6524fde7cad",
            "binding_fingerprint": "aae0e103752b89dff367a9b972ffb1c588fd926766aea0ed4d67e27f4dca200a",
            "prompt_fingerprint": "afb5109a6a62a9ac4753a0fc1fdb9f01bd637a51360c6483e21e50c6ebbab45f",
            "settings_fingerprint": "6f54755560891523761626341e8b7ae7684c29c589549b4d3292ccefe0b26681"
          }
        },
        "unavailable": null,
        "reason": "开发工作区"
      },
      "environment_label": "开发工作区",
      "environment_unavailable_reason": null,
      "binding_error": "environment_not_ready",
      "source_error": null,
      "role": null,
      "configured_role": null,
      "model_catalog": {
        "revision": 0,
        "default_selection": null,
        "gateways": []
      },
      "configured_model": null,
      "model_source": "host",
      "session_frozen_model": {},
      "run_frozen_model": null,
      "run_id": null,
      "run_status": null,
      "context": {
        "source": "session.context_policy",
        "policy": {
          "max_bytes": null,
          "max_messages": null,
          "reserved_output_tokens": 2048,
          "max_tokens": 1000000,
          "compaction_trigger_tokens": 900000,
          "counter_version": "token-window/1"
        }
      },
      "environment_tools": [
        "edit",
        "find",
        "list",
        "process_status",
        "read",
        "read_output",
        "search",
        "shell",
        "stop_process",
        "write",
        "write_stdin"
      ],
      "role_tool_ceiling": null,
      "source_tool_ceiling": null,
      "policy_eligible_tools": [],
      "tools": [
        {
          "name": "shell",
          "fingerprint": "7d00f169b44a41cae5015a87bd79253e3d8c5240825570d96e8771329bd5aa0c",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "process_status",
          "fingerprint": "2d437c4ebce5c29802f41f185ffc8c8726c43025e89452973c5a757a22f26a11",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "read_output",
          "fingerprint": "0245fd5306757f5e6b58d92a1d22fabaedaa81afa15925fc92437d48c7a33cc7",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "write_stdin",
          "fingerprint": "cb4516f94d145b3b0e13e6961d6958a6c8723a582ecb52bde7c2c694f8afe7dc",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "stop_process",
          "fingerprint": "bbaaf5ea1f3722d0a478ed3e73b080d1180d341d7cdc460c4a80b718fa789941",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "read",
          "fingerprint": "ac03459c3a4896f98b3b2913eda9179c6d030137f0fa790994b28e85a47d0177",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "list",
          "fingerprint": "9d350285abfc1ad6f4a9a07f4828853240f16b40465c16e3a93a88b24048a06f",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "find",
          "fingerprint": "93d29d818fcb3922255c14994c82066ef18f4d7bc65f768f0cc9bde07bdf72a4",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "search",
          "fingerprint": "43305dcb20543716ab0c079a9cf0b0697eacd1af89665f65f753523d704ad918",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "write",
          "fingerprint": "a075544cb624aa70e00405ae4fc01a0aecf22d9c019c783a30559083bc225adf",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "edit",
          "fingerprint": "9da60212edb113f7dd2ba1db73292dc0646ae6e7584b33698034390a594eb83b",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "plan_read",
          "fingerprint": "b2e9d33befdd1fc6c0b5331a97c46cd18161ae596ced171fe896c46250813bf8",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "plan_update",
          "fingerprint": "e93a7301e2fa501713a7bd48d0c73397979c30d0be783019af11927cb308d574",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "ask_user",
          "fingerprint": "990e6e4c5dac1094ca9e1803e3daec0fa3dd40f47ae9e1b3bbd677d40562254d",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "enter_plan_mode",
          "fingerprint": "9430e28d964578ffe4359f9334c222be6da63fcd62fbaadb3dd80d0a53187355",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "exit_plan_mode",
          "fingerprint": "1d446850df94f8e0a0cbac70bec85addea707ecc8281cdb273220fe2708622d0",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "memory_search",
          "fingerprint": "729bf55477078eee11d28a05fd8e14bc64bc12fc5382dcc5fefe7b8bbf43d4be",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "memory_read",
          "fingerprint": "724b3122cc742847c03e1b724d8b1f59b8e1fa34d7509d5afd89d55b63dec881",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "memory_write",
          "fingerprint": "19482d1834868cc66999cd9b7ca42d8754ad990052001a6baf5371f9f46b23d9",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "memory_delete",
          "fingerprint": "f659bef62f9366514fd3f2237b4fce632ac9a2290d2d686da16e35c7cdcd1baa",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "policy_evaluated_at_call"
        },
        {
          "name": "compact_context",
          "fingerprint": "0a09cd89044efc383855af6b46f6e8e9ab3d7df98937ee81c4b1760143a80832",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "goal_update",
          "fingerprint": "edd4c4bf971cc2860c55df44ec38f61d9ddc1a174d6ac50815fa29f40e94b246",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "goal_status",
          "fingerprint": "e7f2c1e99cfe76c7362bde14726dc9adc498b63c5f3bf6945a7627dbd41f3fee",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "view_image",
          "fingerprint": "d2461489b5b8695229848f49273ea693f1f71b3ad04990d623969f1292f7ee53",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "collab_create_agent",
          "fingerprint": "cf7349e3341f2a48d6da22e147ae2508f37538f0cf6a2b55201cb8aaccb4d7e1",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "collab_create_conversation",
          "fingerprint": "5b5be029d43e2bbcfeb802a1681ef8065ca0bbfeadc8061cb539136cb498c644",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "collab_invite",
          "fingerprint": "7afd39ae8db6559c12ae4bf5ffd6bb85e25d6b147dc2315fc1f8866f40553e1e",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "collab_read",
          "fingerprint": "519e46501bf8b3fa77aacd9dc2cba366aa380c1447634fd9a058869c21daeded",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "collab_send",
          "fingerprint": "98994a3d649cb3b11d963ba87ad175c0cbcdd7be2fcf910eaf6577efd11c5482",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "collab_status",
          "fingerprint": "ee66f5971d7093e56a3db27285958d6fc0e4ccdd7050ca00338c234f56155c2f",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "collab_stop",
          "fingerprint": "693745ad9d150f0a8d4f1cd95444a7bdd46fe40421c61fc3162a097f875f22f5",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "list_mcp_resources",
          "fingerprint": "48bb08b9383a80bcd8921974cd2a00592166009cd45ec1c365e38b456e8fef21",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "list_mcp_resource_templates",
          "fingerprint": "f9a5b9eba63e07b2f1e40c3a192bac122600edcf98194a9afce139053893ce51",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "read_mcp_resource",
          "fingerprint": "e1e11028bd6c9f1fea3ba28ddc8b5df4c78f9de8fb49774312d09eabe899d2ad",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "tool_search",
          "fingerprint": "19f5e5fa84ec6bc64d0de9fdd811bb04753929db7a9554100182f52450a74dea",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "environment_not_ready",
          "approval": "not_required"
        },
        {
          "name": "browser_action",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        },
        {
          "name": "browser_close",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        },
        {
          "name": "browser_open",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        },
        {
          "name": "browser_screenshot",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        },
        {
          "name": "browser_upload",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        },
        {
          "name": "close_agent",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        },
        {
          "name": "git_clone",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        },
        {
          "name": "git_commit",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        },
        {
          "name": "git_diff",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        },
        {
          "name": "git_push",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        },
        {
          "name": "git_tree",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        },
        {
          "name": "interrupt_agent",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        },
        {
          "name": "list_agents",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        },
        {
          "name": "preview_register",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        },
        {
          "name": "preview_status",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        },
        {
          "name": "preview_stop",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        },
        {
          "name": "send_message",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        },
        {
          "name": "spawn_agent",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        },
        {
          "name": "team_claim_task",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        },
        {
          "name": "team_create_task",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        },
        {
          "name": "team_list_tasks",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        },
        {
          "name": "team_reassign_task",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        },
        {
          "name": "team_update_task",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        },
        {
          "name": "wait_agent",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        },
        {
          "name": "web_fetch",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        },
        {
          "name": "web_search",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        },
        {
          "name": "workspace_diff",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        },
        {
          "name": "workspace_integrate",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "environment_not_ready"
        }
      ],
      "last_model_request_tools": null,
      "pending_approvals": [],
      "execution_policy": "bypass"
    },
    "approval": {
      "schema_version": "execution-capabilities/1",
      "session_id": "37de1ea0-b924-4595-a707-f6d12b236ca3",
      "project_id": "cc715667-9f5f-414c-9d0f-a3bdf6b4a353",
      "environment": {
        "kind": "development",
        "target_key": "target-development",
        "mode": "development",
        "selection_source": "project",
        "project_id": "cc715667-9f5f-414c-9d0f-a3bdf6b4a353",
        "requested": null,
        "revision": 1,
        "identity": {
          "project_environment": "1ecd3109-5a78-4df0-9f62-e7de03b5dac1",
          "project_owner": "c6cbe942-13e9-4d07-b5fc-57d21d002425",
          "workspace_id": "c85b3a4f-cc87-475e-953d-29b908d3e5f3",
          "environment_id": "dev-cc715667-9f5f-414c-9d0f-a3bdf6b4a353",
          "generation": 1,
          "binding_revision": 2,
          "runtime": {
            "adapter": "DevelopmentSDKLoop",
            "sandbox": null,
            "development": {
              "configuration": "cadd863b615a453133d02834376fc68b891ce68821a506516dd289efe78541a2",
              "contract": "c0-v1.1",
              "image_id": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
              "runtime": "docker-runsc",
              "version": "development/1"
            },
            "tools_fingerprint": "73f1737c3502c70eed14626a64600bd8d73006e70317dddff37bb6524fde7cad",
            "binding_fingerprint": "ea73c4e9297696b52fc2070d631a80bf89f5da23e0747bf542d21bb6d1b76be1",
            "prompt_fingerprint": "afb5109a6a62a9ac4753a0fc1fdb9f01bd637a51360c6483e21e50c6ebbab45f",
            "settings_fingerprint": "6f54755560891523761626341e8b7ae7684c29c589549b4d3292ccefe0b26681"
          }
        },
        "unavailable": null,
        "reason": "开发工作区"
      },
      "environment_label": "开发工作区",
      "environment_unavailable_reason": null,
      "binding_error": null,
      "source_error": null,
      "role": null,
      "configured_role": null,
      "model_catalog": {
        "revision": 0,
        "default_selection": null,
        "gateways": []
      },
      "configured_model": null,
      "model_source": "host",
      "session_frozen_model": {},
      "run_frozen_model": {},
      "run_id": "bbc8bfde-f267-4f81-b3ff-231691eae48d",
      "run_status": "awaiting",
      "context": {
        "source": "session.context_policy",
        "policy": {
          "max_bytes": null,
          "max_messages": null,
          "reserved_output_tokens": 2048,
          "max_tokens": 1000000,
          "compaction_trigger_tokens": 900000,
          "counter_version": "token-window/1"
        }
      },
      "environment_tools": [
        "edit",
        "find",
        "list",
        "process_status",
        "read",
        "read_output",
        "search",
        "shell",
        "stop_process",
        "write",
        "write_stdin"
      ],
      "role_tool_ceiling": null,
      "source_tool_ceiling": null,
      "policy_eligible_tools": [
        "ask_user",
        "collab_create_agent",
        "collab_create_conversation",
        "collab_invite",
        "collab_read",
        "collab_send",
        "collab_status",
        "collab_stop",
        "compact_context",
        "edit",
        "enter_plan_mode",
        "exit_plan_mode",
        "find",
        "goal_status",
        "goal_update",
        "list",
        "plan_read",
        "plan_update",
        "process_status",
        "read",
        "read_output",
        "search",
        "shell",
        "stop_process",
        "tool_search",
        "write",
        "write_stdin"
      ],
      "tools": [
        {
          "name": "shell",
          "fingerprint": "7d00f169b44a41cae5015a87bd79253e3d8c5240825570d96e8771329bd5aa0c",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "policy_evaluated_at_call",
          "last_model_fingerprint": "7d00f169b44a41cae5015a87bd79253e3d8c5240825570d96e8771329bd5aa0c"
        },
        {
          "name": "process_status",
          "fingerprint": "2d437c4ebce5c29802f41f185ffc8c8726c43025e89452973c5a757a22f26a11",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "2d437c4ebce5c29802f41f185ffc8c8726c43025e89452973c5a757a22f26a11"
        },
        {
          "name": "read_output",
          "fingerprint": "0245fd5306757f5e6b58d92a1d22fabaedaa81afa15925fc92437d48c7a33cc7",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "0245fd5306757f5e6b58d92a1d22fabaedaa81afa15925fc92437d48c7a33cc7"
        },
        {
          "name": "write_stdin",
          "fingerprint": "cb4516f94d145b3b0e13e6961d6958a6c8723a582ecb52bde7c2c694f8afe7dc",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "policy_evaluated_at_call",
          "last_model_fingerprint": "cb4516f94d145b3b0e13e6961d6958a6c8723a582ecb52bde7c2c694f8afe7dc"
        },
        {
          "name": "stop_process",
          "fingerprint": "bbaaf5ea1f3722d0a478ed3e73b080d1180d341d7cdc460c4a80b718fa789941",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "policy_evaluated_at_call",
          "last_model_fingerprint": "bbaaf5ea1f3722d0a478ed3e73b080d1180d341d7cdc460c4a80b718fa789941"
        },
        {
          "name": "read",
          "fingerprint": "ac03459c3a4896f98b3b2913eda9179c6d030137f0fa790994b28e85a47d0177",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "ac03459c3a4896f98b3b2913eda9179c6d030137f0fa790994b28e85a47d0177"
        },
        {
          "name": "list",
          "fingerprint": "9d350285abfc1ad6f4a9a07f4828853240f16b40465c16e3a93a88b24048a06f",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "9d350285abfc1ad6f4a9a07f4828853240f16b40465c16e3a93a88b24048a06f"
        },
        {
          "name": "find",
          "fingerprint": "93d29d818fcb3922255c14994c82066ef18f4d7bc65f768f0cc9bde07bdf72a4",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "93d29d818fcb3922255c14994c82066ef18f4d7bc65f768f0cc9bde07bdf72a4"
        },
        {
          "name": "search",
          "fingerprint": "43305dcb20543716ab0c079a9cf0b0697eacd1af89665f65f753523d704ad918",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "43305dcb20543716ab0c079a9cf0b0697eacd1af89665f65f753523d704ad918"
        },
        {
          "name": "write",
          "fingerprint": "a075544cb624aa70e00405ae4fc01a0aecf22d9c019c783a30559083bc225adf",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "policy_evaluated_at_call",
          "last_model_fingerprint": "a075544cb624aa70e00405ae4fc01a0aecf22d9c019c783a30559083bc225adf"
        },
        {
          "name": "edit",
          "fingerprint": "9da60212edb113f7dd2ba1db73292dc0646ae6e7584b33698034390a594eb83b",
          "definition_source": "configured_assembly",
          "kind": "environment",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "policy_evaluated_at_call",
          "last_model_fingerprint": "9da60212edb113f7dd2ba1db73292dc0646ae6e7584b33698034390a594eb83b"
        },
        {
          "name": "plan_read",
          "fingerprint": "b2e9d33befdd1fc6c0b5331a97c46cd18161ae596ced171fe896c46250813bf8",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "b2e9d33befdd1fc6c0b5331a97c46cd18161ae596ced171fe896c46250813bf8"
        },
        {
          "name": "plan_update",
          "fingerprint": "e93a7301e2fa501713a7bd48d0c73397979c30d0be783019af11927cb308d574",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "e93a7301e2fa501713a7bd48d0c73397979c30d0be783019af11927cb308d574"
        },
        {
          "name": "ask_user",
          "fingerprint": "990e6e4c5dac1094ca9e1803e3daec0fa3dd40f47ae9e1b3bbd677d40562254d",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "990e6e4c5dac1094ca9e1803e3daec0fa3dd40f47ae9e1b3bbd677d40562254d"
        },
        {
          "name": "enter_plan_mode",
          "fingerprint": "9430e28d964578ffe4359f9334c222be6da63fcd62fbaadb3dd80d0a53187355",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "9430e28d964578ffe4359f9334c222be6da63fcd62fbaadb3dd80d0a53187355"
        },
        {
          "name": "exit_plan_mode",
          "fingerprint": "1d446850df94f8e0a0cbac70bec85addea707ecc8281cdb273220fe2708622d0",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "1d446850df94f8e0a0cbac70bec85addea707ecc8281cdb273220fe2708622d0"
        },
        {
          "name": "memory_search",
          "fingerprint": "729bf55477078eee11d28a05fd8e14bc64bc12fc5382dcc5fefe7b8bbf43d4be",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled",
          "approval": "not_required",
          "last_model_fingerprint": "729bf55477078eee11d28a05fd8e14bc64bc12fc5382dcc5fefe7b8bbf43d4be"
        },
        {
          "name": "memory_read",
          "fingerprint": "724b3122cc742847c03e1b724d8b1f59b8e1fa34d7509d5afd89d55b63dec881",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled",
          "approval": "not_required",
          "last_model_fingerprint": "724b3122cc742847c03e1b724d8b1f59b8e1fa34d7509d5afd89d55b63dec881"
        },
        {
          "name": "memory_write",
          "fingerprint": "19482d1834868cc66999cd9b7ca42d8754ad990052001a6baf5371f9f46b23d9",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled",
          "approval": "policy_evaluated_at_call",
          "last_model_fingerprint": "19482d1834868cc66999cd9b7ca42d8754ad990052001a6baf5371f9f46b23d9"
        },
        {
          "name": "memory_delete",
          "fingerprint": "f659bef62f9366514fd3f2237b4fce632ac9a2290d2d686da16e35c7cdcd1baa",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled",
          "approval": "policy_evaluated_at_call",
          "last_model_fingerprint": "f659bef62f9366514fd3f2237b4fce632ac9a2290d2d686da16e35c7cdcd1baa"
        },
        {
          "name": "compact_context",
          "fingerprint": "0a09cd89044efc383855af6b46f6e8e9ab3d7df98937ee81c4b1760143a80832",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "0a09cd89044efc383855af6b46f6e8e9ab3d7df98937ee81c4b1760143a80832"
        },
        {
          "name": "goal_update",
          "fingerprint": "edd4c4bf971cc2860c55df44ec38f61d9ddc1a174d6ac50815fa29f40e94b246",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "edd4c4bf971cc2860c55df44ec38f61d9ddc1a174d6ac50815fa29f40e94b246"
        },
        {
          "name": "goal_status",
          "fingerprint": "e7f2c1e99cfe76c7362bde14726dc9adc498b63c5f3bf6945a7627dbd41f3fee",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "e7f2c1e99cfe76c7362bde14726dc9adc498b63c5f3bf6945a7627dbd41f3fee"
        },
        {
          "name": "view_image",
          "fingerprint": "d2461489b5b8695229848f49273ea693f1f71b3ad04990d623969f1292f7ee53",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "model_images_unavailable",
          "approval": "not_required",
          "last_model_fingerprint": "d2461489b5b8695229848f49273ea693f1f71b3ad04990d623969f1292f7ee53"
        },
        {
          "name": "collab_create_agent",
          "fingerprint": "cf7349e3341f2a48d6da22e147ae2508f37538f0cf6a2b55201cb8aaccb4d7e1",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "cf7349e3341f2a48d6da22e147ae2508f37538f0cf6a2b55201cb8aaccb4d7e1"
        },
        {
          "name": "collab_create_conversation",
          "fingerprint": "5b5be029d43e2bbcfeb802a1681ef8065ca0bbfeadc8061cb539136cb498c644",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "5b5be029d43e2bbcfeb802a1681ef8065ca0bbfeadc8061cb539136cb498c644"
        },
        {
          "name": "collab_invite",
          "fingerprint": "7afd39ae8db6559c12ae4bf5ffd6bb85e25d6b147dc2315fc1f8866f40553e1e",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "7afd39ae8db6559c12ae4bf5ffd6bb85e25d6b147dc2315fc1f8866f40553e1e"
        },
        {
          "name": "collab_read",
          "fingerprint": "519e46501bf8b3fa77aacd9dc2cba366aa380c1447634fd9a058869c21daeded",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "519e46501bf8b3fa77aacd9dc2cba366aa380c1447634fd9a058869c21daeded"
        },
        {
          "name": "collab_send",
          "fingerprint": "98994a3d649cb3b11d963ba87ad175c0cbcdd7be2fcf910eaf6577efd11c5482",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "98994a3d649cb3b11d963ba87ad175c0cbcdd7be2fcf910eaf6577efd11c5482"
        },
        {
          "name": "collab_status",
          "fingerprint": "ee66f5971d7093e56a3db27285958d6fc0e4ccdd7050ca00338c234f56155c2f",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "ee66f5971d7093e56a3db27285958d6fc0e4ccdd7050ca00338c234f56155c2f"
        },
        {
          "name": "collab_stop",
          "fingerprint": "693745ad9d150f0a8d4f1cd95444a7bdd46fe40421c61fc3162a097f875f22f5",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "693745ad9d150f0a8d4f1cd95444a7bdd46fe40421c61fc3162a097f875f22f5"
        },
        {
          "name": "list_mcp_resources",
          "fingerprint": "48bb08b9383a80bcd8921974cd2a00592166009cd45ec1c365e38b456e8fef21",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "requires_mcp_resource_source",
          "approval": "not_required",
          "last_model_fingerprint": "48bb08b9383a80bcd8921974cd2a00592166009cd45ec1c365e38b456e8fef21"
        },
        {
          "name": "list_mcp_resource_templates",
          "fingerprint": "f9a5b9eba63e07b2f1e40c3a192bac122600edcf98194a9afce139053893ce51",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "requires_mcp_resource_source",
          "approval": "not_required",
          "last_model_fingerprint": "f9a5b9eba63e07b2f1e40c3a192bac122600edcf98194a9afce139053893ce51"
        },
        {
          "name": "read_mcp_resource",
          "fingerprint": "e1e11028bd6c9f1fea3ba28ddc8b5df4c78f9de8fb49774312d09eabe899d2ad",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": false,
          "unavailable_reason": "requires_mcp_resource_source",
          "approval": "not_required",
          "last_model_fingerprint": "e1e11028bd6c9f1fea3ba28ddc8b5df4c78f9de8fb49774312d09eabe899d2ad"
        },
        {
          "name": "tool_search",
          "fingerprint": "19f5e5fa84ec6bc64d0de9fdd811bb04753929db7a9554100182f52450a74dea",
          "definition_source": "configured_assembly",
          "kind": "shared",
          "eligible": true,
          "unavailable_reason": null,
          "approval": "not_required",
          "last_model_fingerprint": "0da2f22fff7762cbda3b0b6632b04a10bc3d52df3caf28857ca76caa39fbf283"
        },
        {
          "name": "browser_action",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "browser_close",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "browser_open",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "browser_screenshot",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "browser_upload",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "close_agent",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "git_clone",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "git_commit",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "git_diff",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "git_push",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "git_tree",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "interrupt_agent",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "list_agents",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "preview_register",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "preview_status",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "preview_stop",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "not_provided_by_environment"
        },
        {
          "name": "send_message",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "spawn_agent",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "team_claim_task",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "team_create_task",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "team_list_tasks",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "team_reassign_task",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "team_update_task",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "wait_agent",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "web_fetch",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "web_service_not_configured"
        },
        {
          "name": "web_search",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "web_service_not_configured"
        },
        {
          "name": "workspace_diff",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        },
        {
          "name": "workspace_integrate",
          "kind": "unavailable",
          "eligible": false,
          "unavailable_reason": "feature_not_enabled"
        }
      ],
      "last_model_request_tools": {
        "fingerprint": "921311cf15ebc0f654b47f3b59bc8252bdb054da1009b3c0d7d3e219b3533185",
        "tools": [
          {
            "fingerprint": "7d00f169b44a41cae5015a87bd79253e3d8c5240825570d96e8771329bd5aa0c",
            "name": "shell"
          },
          {
            "fingerprint": "2d437c4ebce5c29802f41f185ffc8c8726c43025e89452973c5a757a22f26a11",
            "name": "process_status"
          },
          {
            "fingerprint": "0245fd5306757f5e6b58d92a1d22fabaedaa81afa15925fc92437d48c7a33cc7",
            "name": "read_output"
          },
          {
            "fingerprint": "cb4516f94d145b3b0e13e6961d6958a6c8723a582ecb52bde7c2c694f8afe7dc",
            "name": "write_stdin"
          },
          {
            "fingerprint": "bbaaf5ea1f3722d0a478ed3e73b080d1180d341d7cdc460c4a80b718fa789941",
            "name": "stop_process"
          },
          {
            "fingerprint": "ac03459c3a4896f98b3b2913eda9179c6d030137f0fa790994b28e85a47d0177",
            "name": "read"
          },
          {
            "fingerprint": "9d350285abfc1ad6f4a9a07f4828853240f16b40465c16e3a93a88b24048a06f",
            "name": "list"
          },
          {
            "fingerprint": "93d29d818fcb3922255c14994c82066ef18f4d7bc65f768f0cc9bde07bdf72a4",
            "name": "find"
          },
          {
            "fingerprint": "43305dcb20543716ab0c079a9cf0b0697eacd1af89665f65f753523d704ad918",
            "name": "search"
          },
          {
            "fingerprint": "a075544cb624aa70e00405ae4fc01a0aecf22d9c019c783a30559083bc225adf",
            "name": "write"
          },
          {
            "fingerprint": "9da60212edb113f7dd2ba1db73292dc0646ae6e7584b33698034390a594eb83b",
            "name": "edit"
          },
          {
            "fingerprint": "b2e9d33befdd1fc6c0b5331a97c46cd18161ae596ced171fe896c46250813bf8",
            "name": "plan_read"
          },
          {
            "fingerprint": "e93a7301e2fa501713a7bd48d0c73397979c30d0be783019af11927cb308d574",
            "name": "plan_update"
          },
          {
            "fingerprint": "990e6e4c5dac1094ca9e1803e3daec0fa3dd40f47ae9e1b3bbd677d40562254d",
            "name": "ask_user"
          },
          {
            "fingerprint": "9430e28d964578ffe4359f9334c222be6da63fcd62fbaadb3dd80d0a53187355",
            "name": "enter_plan_mode"
          },
          {
            "fingerprint": "1d446850df94f8e0a0cbac70bec85addea707ecc8281cdb273220fe2708622d0",
            "name": "exit_plan_mode"
          },
          {
            "fingerprint": "729bf55477078eee11d28a05fd8e14bc64bc12fc5382dcc5fefe7b8bbf43d4be",
            "name": "memory_search"
          },
          {
            "fingerprint": "724b3122cc742847c03e1b724d8b1f59b8e1fa34d7509d5afd89d55b63dec881",
            "name": "memory_read"
          },
          {
            "fingerprint": "19482d1834868cc66999cd9b7ca42d8754ad990052001a6baf5371f9f46b23d9",
            "name": "memory_write"
          },
          {
            "fingerprint": "f659bef62f9366514fd3f2237b4fce632ac9a2290d2d686da16e35c7cdcd1baa",
            "name": "memory_delete"
          },
          {
            "fingerprint": "0a09cd89044efc383855af6b46f6e8e9ab3d7df98937ee81c4b1760143a80832",
            "name": "compact_context"
          },
          {
            "fingerprint": "edd4c4bf971cc2860c55df44ec38f61d9ddc1a174d6ac50815fa29f40e94b246",
            "name": "goal_update"
          },
          {
            "fingerprint": "e7f2c1e99cfe76c7362bde14726dc9adc498b63c5f3bf6945a7627dbd41f3fee",
            "name": "goal_status"
          },
          {
            "fingerprint": "d2461489b5b8695229848f49273ea693f1f71b3ad04990d623969f1292f7ee53",
            "name": "view_image"
          },
          {
            "fingerprint": "cf7349e3341f2a48d6da22e147ae2508f37538f0cf6a2b55201cb8aaccb4d7e1",
            "name": "collab_create_agent"
          },
          {
            "fingerprint": "5b5be029d43e2bbcfeb802a1681ef8065ca0bbfeadc8061cb539136cb498c644",
            "name": "collab_create_conversation"
          },
          {
            "fingerprint": "7afd39ae8db6559c12ae4bf5ffd6bb85e25d6b147dc2315fc1f8866f40553e1e",
            "name": "collab_invite"
          },
          {
            "fingerprint": "519e46501bf8b3fa77aacd9dc2cba366aa380c1447634fd9a058869c21daeded",
            "name": "collab_read"
          },
          {
            "fingerprint": "98994a3d649cb3b11d963ba87ad175c0cbcdd7be2fcf910eaf6577efd11c5482",
            "name": "collab_send"
          },
          {
            "fingerprint": "ee66f5971d7093e56a3db27285958d6fc0e4ccdd7050ca00338c234f56155c2f",
            "name": "collab_status"
          },
          {
            "fingerprint": "693745ad9d150f0a8d4f1cd95444a7bdd46fe40421c61fc3162a097f875f22f5",
            "name": "collab_stop"
          },
          {
            "fingerprint": "48bb08b9383a80bcd8921974cd2a00592166009cd45ec1c365e38b456e8fef21",
            "name": "list_mcp_resources"
          },
          {
            "fingerprint": "f9a5b9eba63e07b2f1e40c3a192bac122600edcf98194a9afce139053893ce51",
            "name": "list_mcp_resource_templates"
          },
          {
            "fingerprint": "e1e11028bd6c9f1fea3ba28ddc8b5df4c78f9de8fb49774312d09eabe899d2ad",
            "name": "read_mcp_resource"
          },
          {
            "fingerprint": "0da2f22fff7762cbda3b0b6632b04a10bc3d52df3caf28857ca76caa39fbf283",
            "name": "tool_search"
          }
        ]
      },
      "pending_approvals": [
        {
          "call_id": "call-2b133e0c4199400693d012f83f460486",
          "name": "shell",
          "request_id": "674f39da0940d5fd8e96986c132fde8d",
          "arguments": {
            "command": "printf confirm"
          },
          "arguments_hash": "98d063b6c267642b6a29b3f55208b697542b5512a8254c79273d216b3b4d65c0",
          "tool_hash": "7d00f169b44a41cae5015a87bd79253e3d8c5240825570d96e8771329bd5aa0c",
          "expires_at": null
        }
      ],
      "execution_policy": "manual"
    }
  },
  "inputs": [
    {
      "record": "development",
      "path": "docs/architecture/execution-environment-unification/repair/revision-2/checks/captures-final-r7/captures/development-capabilities.json",
      "sha256": "6bc6d80118df12f7c9e9dc9d1139be5cd465f75a8de0c3c70abc9d7515474dd6",
      "bytes": 26364
    },
    {
      "record": "sandbox",
      "path": "docs/architecture/execution-environment-unification/repair/revision-2/checks/captures-final-r7/captures/sandbox-capabilities.json",
      "sha256": "e1b1ae10b342bdf472ce20a44ef6584e2d9dcd29718f8b7a173ea89ced79f494",
      "bytes": 22359
    },
    {
      "record": "none",
      "path": "docs/architecture/execution-environment-unification/repair/revision-2/checks/captures-final-r7/captures/none-capabilities.json",
      "sha256": "a10fbbe4de2f6e21e33e627f2a9ad52684381cf225f345ae22189837722a81c6",
      "bytes": 21488
    },
    {
      "record": "gateway",
      "path": "docs/architecture/execution-environment-unification/repair/revision-2/checks/captures-final-r7/captures/gateway-capabilities.json",
      "sha256": "4fc7f65dc1a7da37ff2f6fa9ad8a324e48733542d82ab3fa9801251a77d04221",
      "bytes": 19737
    },
    {
      "record": "unavailable",
      "path": "docs/architecture/execution-environment-unification/repair/revision-2/checks/captures-final-r7/captures/unavailable-capabilities.json",
      "sha256": "be357cbedc22233277f703419d801435d17f752407724b9d722b1d56be56c1a1",
      "bytes": 18179
    },
    {
      "record": "approval",
      "path": "docs/architecture/execution-environment-unification/repair/revision-2/checks/captures-final-r7/captures/approval-capabilities.json",
      "sha256": "ec552e54a75bc9eec1707a99b6af53b35b46aa73f6177f0895242d156bd92cd5",
      "bytes": 27128
    }
  ]
};
