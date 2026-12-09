from core.tool_registry import ToolSpec
from llm.schema import (
    tool_spec_to_openai_function,
    tool_spec_to_responses_function,
)


def _edit_spec() -> ToolSpec:
    return ToolSpec(
        name="propose_file_edit",
        function=lambda: None,
        description="Propose edits.",
        parameters={
            "path": "File path.",
            "edits": {
                "type": "array",
                "description": "Exact-match edits.",
                "items": {
                    "type": "object",
                    "properties": {
                        "find": {"type": "string"},
                        "replace": {"type": "string"},
                    },
                    "required": ["find", "replace"],
                    "additionalProperties": False,
                },
            },
        },
    )


def test_explicit_parameter_schema_is_preserved_for_chat_completions():
    tool = tool_spec_to_openai_function(_edit_spec())
    properties = tool["function"]["parameters"]["properties"]

    assert properties["path"] == {"type": "string", "description": "File path."}
    assert properties["edits"]["type"] == "array"
    assert properties["edits"]["items"]["properties"]["find"]["type"] == "string"


def test_explicit_parameter_schema_is_preserved_for_responses():
    tool = tool_spec_to_responses_function(_edit_spec())
    edits = tool["parameters"]["properties"]["edits"]

    assert edits["type"] == "array"
    assert edits["items"]["required"] == ["find", "replace"]


def test_parameter_with_default_is_typed_and_optional():
    spec = ToolSpec(
        name="optional_flag",
        function=lambda: None,
        description="Test an optional flag.",
        parameters={
            "path": "File path.",
            "include_diff": {
                "type": "boolean",
                "description": "Include the diff.",
                "default": False,
            },
        },
    )

    parameters = tool_spec_to_openai_function(spec)["function"]["parameters"]

    assert parameters["properties"]["include_diff"] == {
        "type": "boolean",
        "description": "Include the diff.",
        "default": False,
    }
    assert parameters["required"] == ["path"]


def test_parameter_with_none_default_is_optional_without_null_default():
    spec = ToolSpec(
        name="read_range",
        function=lambda: None,
        description="Read lines.",
        parameters={
            "path": "File path.",
            "start_line": {
                "type": "integer",
                "description": "First line.",
                "minimum": 1,
                "default": None,
            },
        },
    )

    parameters = tool_spec_to_openai_function(spec)["function"]["parameters"]

    assert parameters["properties"]["start_line"] == {
        "type": "integer",
        "description": "First line.",
        "minimum": 1,
    }
    assert parameters["required"] == ["path"]


def test_builtin_tool_optional_parameters_are_typed_and_not_required():
    import importlib

    from core.tool_registry import registry

    for module in (
        "tools.fs.analyze",
        "tools.fs.edit",
        "tools.fs.ops",
        "tools.fs.read",
        "tools.fs.search",
        "tools.knowledge.tool",
        "tools.system.http",
    ):
        importlib.import_module(module)

    expected_required = {
        "ls": [],
        "find_files": ["pattern"],
        "search_text": ["query"],
        "analyze_python_files": [],
        "propose_file_replace": ["path", "content"],
        "move_file": ["source", "destination"],
        "delete_path": ["path"],
        "copy_file": ["source", "destination"],
        "create_folder": ["path"],
        "knowledge_search": ["query"],
        "http_get": ["url"],
    }
    expected_types = {
        ("ls", "path"): "string",
        ("find_files", "max_results"): "integer",
        ("search_text", "max_results"): "integer",
        ("analyze_python_files", "max_files"): "integer",
        ("propose_file_replace", "create_if_missing"): "boolean",
        ("move_file", "force"): "boolean",
        ("delete_path", "recursive"): "boolean",
        ("delete_path", "force"): "boolean",
        ("copy_file", "recursive"): "boolean",
        ("copy_file", "force"): "boolean",
        ("create_folder", "parents"): "boolean",
        ("create_folder", "exist_ok"): "boolean",
        ("knowledge_search", "max_results"): "integer",
        ("knowledge_search", "max_capabilities"): "integer",
        ("knowledge_search", "include_trace"): "boolean",
        ("knowledge_search", "allow_network"): "boolean",
        ("knowledge_search", "response_mode"): "string",
        ("http_get", "include_body"): "boolean",
        ("http_get", "headers"): "string",
    }

    for name, req in expected_required.items():
        spec = registry.get(name)
        assert spec is not None, f"missing tool {name}"
        schema = tool_spec_to_openai_function(spec)["function"]["parameters"]
        assert schema["required"] == req, f"{name} required mismatch: {schema['required']}"

    for (name, param), expected_type in expected_types.items():
        spec = registry.get(name)
        assert spec is not None
        props = tool_spec_to_openai_function(spec)["function"]["parameters"]["properties"]
        assert props[param]["type"] == expected_type, f"{name}.{param} type mismatch"
