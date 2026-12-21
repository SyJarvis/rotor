"""Request semantics that must survive channel selection."""

from rotor.schemas.request import AnthropicMessageRequest, ChatCompletionRequest, Role


def chat_required_capabilities(request: ChatCompletionRequest) -> set[str]:
    required = {"stream"} if request.stream else set()
    if request.tools or request.tool_choice not in (None, "none", "auto"):
        required.add("function_call")
    if request.response_format is not None:
        response_format = request.response_format
        kind = response_format.get("type") if isinstance(response_format, dict) else None
        if kind == "json_object":
            required.add("structured_output")
        elif kind == "json_schema" and isinstance(response_format.get("json_schema"), dict):
            required.add("structured_output")
    if request.reasoning_effort is not None:
        required.add("reasoning_effort")
    for message in request.messages:
        if message.tool_calls or message.tool_call_id or message.role == Role.TOOL:
            required.add("function_call")
        if isinstance(message.content, list):
            for block in message.content:
                if isinstance(block, dict) and block.get("type") == "image_url":
                    required.add("vision")
    return required


def anthropic_required_capabilities(request: AnthropicMessageRequest) -> set[str]:
    required = {"stream"} if request.stream else set()
    if request.stop_sequences:
        required.add("stop_sequences")
    if request.tools or (request.tool_choice or {}).get("type") in {"any", "tool"}:
        required.add("function_call")

    def inspect_blocks(content) -> None:
        if not isinstance(content, list):
            return
        for block in content:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "image":
                required.add("vision")
            elif kind in {"tool_use", "tool_result"}:
                required.add("function_call")
                if kind == "tool_result":
                    inspect_blocks(block.get("content"))

    inspect_blocks(request.system)
    for message in request.messages:
        inspect_blocks(message.content)
    return required
