import json
import logging
from collections import Counter
from pathlib import Path
from config import BASIC_TOOLS, MAX_STEPS, SYSTEM_PROMPT, TOOLS, redact_secrets
from llm import LLMRouter
from tg_tools import TG_TOOL_NAMES, TelegramToolContext, exec_tg_tool
from tools import encode_image_data_url, exec_bash, safe_resolve_in_workdir

log = logging.getLogger("tds-agent")


async def solve_task(
    router: LLMRouter,
    prompt: str,
    workdir: str,
    initial_image: Path | None = None,
    history: list[dict] | None = None,
    from_bot: bool = False,
    tg_ctx: TelegramToolContext | None = None,
) -> tuple[str, list[tuple[Path, str]]]:
    prefix = "[Message from @tdsiitmbot]\n" if from_bot else ""
    user_content: list[dict] = [
        {"type": "text", "text": f"{prefix}<task_input>\n{prompt}\n</task_input>"}
    ]
    if initial_image and initial_image.exists():
        try:
            user_content.append(
                {"type": "image_url", "image_url": {"url": encode_image_data_url(initial_image)}}
            )
        except ValueError as e:
            user_content[0]["text"] += f"\n[Note: initial image skipped: {e}]"

    messages: list[dict] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        *(history or []),
        {"role": "user", "content": user_content},
    ]
    files_to_send: list[tuple[Path, str]] = []
    call_counts: Counter[str] = Counter()
    active_tools = TOOLS if tg_ctx is not None else BASIC_TOOLS

    for step in range(1, MAX_STEPS + 1):
        if step == MAX_STEPS - 1:
            messages.append(
                {
                    "role": "user",
                    "content": "[SYSTEM: Only 2 steps left. Finalize and return your answer now.]",
                }
            )

        resp, _ = await router.complete(
            messages,
            use_tools=True,
            reasoning_effort="high",
            tools=active_tools,
        )
        msg = resp.choices[0].message
        messages.append(msg.model_dump(exclude_none=True))

        if not msg.tool_calls:
            if tg_ctx is not None and tg_ctx.parked_task:
                return "NO_REPLY", files_to_send
            return redact_secrets((msg.content or "").strip()), files_to_send

        pending_images: list[tuple[str, Path]] = []
        repeated_loop = False

        for tc in msg.tool_calls:
            name = tc.function.name
            try:
                args = json.loads(tc.function.arguments or "{}")
                if not isinstance(args, dict):
                    args = {}
            except json.JSONDecodeError:
                args = {}

            sig = f"{name}:{json.dumps(args, sort_keys=True)}"
            call_counts[sig] += 1
            if call_counts[sig] >= 2:
                repeated_loop = True

            if name == "run_bash":
                cmd = args.get("command", "")
                log.info(f"[step {step} bash] {cmd[:140]}")
                output = await exec_bash(cmd, workdir)
            elif name == "view_image":
                p = safe_resolve_in_workdir(args.get("path", ""), workdir)
                if p:
                    pending_images.append((p.name, p))
                    output = f"Loaded image {p.name} for visual inspection."
                else:
                    output = "ERROR: Image not found or outside the task working directory."
            elif name == "send_file":
                p = safe_resolve_in_workdir(args.get("path", ""), workdir)
                if p:
                    files_to_send.append((p, args.get("caption", "")))
                    output = f"Queued {p.name} to be sent with your final reply."
                else:
                    output = "ERROR: Can only send existing files inside the task working directory."
            elif name in TG_TOOL_NAMES:
                log.info(f"[step {step} {name}] {json.dumps(args)[:140]}")
                output = await exec_tg_tool(name, args, tg_ctx)
            else:
                output = f"ERROR: Unknown tool {name}"

            messages.append({"role": "tool", "tool_call_id": tc.id, "content": output})

        if tg_ctx is not None and tg_ctx.parked_task:
            return "NO_REPLY", files_to_send

        if pending_images:
            img_blocks: list[dict] = [{"type": "text", "text": "Here are the requested image(s):"}]
            for name, fpath in pending_images:
                try:
                    img_blocks.append(
                        {"type": "image_url", "image_url": {"url": encode_image_data_url(fpath)}}
                    )
                except ValueError as e:
                    img_blocks.append({"type": "text", "text": f"[Skipped {name}: {e}]"})
            messages.append({"role": "user", "content": img_blocks})

        if repeated_loop:
            messages.append(
                {
                    "role": "user",
                    "content": "[SYSTEM: You repeated an identical tool call. Do not repeat failing or redundant commands—diagnose the root cause and try a different approach.]",
                }
            )

    if tg_ctx is not None and tg_ctx.parked_task:
        return "NO_REPLY", files_to_send
    return "Hit max steps without a final answer.", files_to_send
