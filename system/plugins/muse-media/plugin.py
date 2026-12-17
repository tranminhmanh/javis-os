"""Bundled plugin: generate images and short MP4 videos through Muse Gateway.

Registers `muse_generate_image` and `muse_generate_video` (min_mode=safe) whenever Muse Gateway has a configured key
(from the Muse card, MUSE_ADMIN_KEY, local MuseGateway/config.json, or an OpenAI-Compatible card pointing at the
gateway). Downloaded media is stored under `<vault>/attachments/muse/` so every chat channel renders it inline.
"""
from __future__ import annotations

import localefmt
import muse


def _check_muse():
    if muse.gateway_bearer():
        return None
    return localefmt.chu(
        "Chưa kết nối Muse Gateway. Cài và chạy Muse Gateway rồi kết nối thẻ Muse trên trang Models.",
        "Muse Gateway is not configured yet. Start Muse Gateway and connect the Muse card on the Models page.",
    )


def register(ctx):
    async def _gen_image(args, cctx):
        args = args or {}
        prompt = str(args.get("prompt") or "").strip()
        if not prompt:
            return "ERROR: missing 'prompt' (description of the image to generate)."
        res = await muse.generate_media(
            "image",
            prompt,
            aspect_ratio=str(args.get("aspect_ratio") or "1:1"),
            reference_image=str(args.get("reference_image") or ""),
            vault_root=cctx.vault_root,
        )
        if not res.get("ok"):
            return "ERROR: " + str(res.get("error") or "Muse image generation failed")
        return (f"Generated image with Muse (aspect {res['aspect_ratio']}), saved at {res['rel_path']}. "
                f"Embed it directly in your reply with markdown: {res['markdown']}")

    async def _gen_video(args, cctx):
        args = args or {}
        prompt = str(args.get("prompt") or "").strip()
        if not prompt:
            return "ERROR: missing 'prompt' (description of the video to generate)."
        try:
            duration = int(args.get("duration") or 5)
        except (TypeError, ValueError):
            duration = 5
        res = await muse.generate_media(
            "video",
            prompt,
            aspect_ratio=str(args.get("aspect_ratio") or "16:9"),
            duration=duration,
            reference_image=str(args.get("reference_image") or ""),
            vault_root=cctx.vault_root,
        )
        if not res.get("ok"):
            return "ERROR: " + str(res.get("error") or "Muse video generation failed")
        return (f"Generated video with Muse (aspect {res['aspect_ratio']}, {max(3, min(10, duration))}s), "
                f"saved at {res['rel_path']}. Embed it directly in your reply with markdown: {res['markdown']}")

    ctx.register_tool(
        name="muse_generate_image",
        description=("Generate or edit an image using Muse (Meta AI Imagine) via Muse Gateway and save it into the "
                     "brain's attachments/muse/ folder. Parameters: prompt (required), aspect_ratio "
                     "(1:1|16:9|9:16|4:3|3:4|3:2|2:3), reference_image (optional image path inside the brain). "
                     "Embed the returned ![](attachments/muse/...) markdown in your reply."),
        handler=_gen_image,
        min_mode="safe",
        check_fn=_check_muse,
        schema={
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Detailed description of the image to generate"},
                "aspect_ratio": {"type": "string", "enum": list(muse.IMAGE_RATIOS),
                                 "description": "Aspect ratio, default 1:1"},
                "reference_image": {"type": "string",
                                    "description": "Optional reference image path inside the brain"},
            },
            "required": ["prompt"],
        },
    )

    ctx.register_tool(
        name="muse_generate_video",
        description=("Generate a short MP4 video (3 to 10 seconds) using Muse via Muse Gateway and save it into the "
                     "brain's attachments/muse/ folder for inline playback in chat. Parameters: prompt (required), "
                     "aspect_ratio (16:9|9:16|1:1, default 16:9), duration (3..10 seconds, default 5), "
                     "reference_image (optional starting/reference image path inside the brain). "
                     "Embed the returned [name.mp4](attachments/muse/...) markdown in your reply."),
        handler=_gen_video,
        min_mode="safe",
        check_fn=_check_muse,
        schema={
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Detailed description of the video scene and motion"},
                "aspect_ratio": {"type": "string", "enum": list(muse.VIDEO_RATIOS),
                                 "description": "Aspect ratio, default 16:9"},
                "duration": {"type": "integer", "minimum": 3, "maximum": 10,
                             "description": "Duration in seconds (3 to 10, default 5)"},
                "reference_image": {"type": "string",
                                    "description": "Optional reference image path inside the brain (image-to-video)"},
            },
            "required": ["prompt"],
        },
    )
