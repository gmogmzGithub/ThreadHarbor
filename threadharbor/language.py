from __future__ import annotations

import re
from typing import Any

SUPPORTED_LANGUAGES = {"en", "ja"}
DEFAULT_LANGUAGE = "en"


def normalize_language(value: str | None) -> str:
    candidate = (value or "").strip().lower().replace("_", "-")
    if candidate.startswith("ja"):
        return "ja"
    return "en"


def language_name(language: str | None) -> str:
    return "Japanese" if normalize_language(language) == "ja" else "English"


def user_language_instruction(language: str | None) -> str:
    if normalize_language(language) == "ja":
        return "Japanese (ja). Reply to the user in Japanese."
    return "English (en). Reply to the user in English."


def dm_redirect_message(help_channel_name: str, language: str | None = None) -> str:
    channel_name = (help_channel_name or "").strip().lstrip("#")
    channel_ref = f"#{channel_name}" if channel_name else "#integration-help"
    if normalize_language(language) == "ja":
        return (
            f"こんにちは！the configured service のサポート依頼は {channel_ref} に投稿してください。"
            "そこでサポートスレッドを作成して、チームにも状況が伝わるようにします。"
            "今はそのチャンネルからの依頼だけをトリアージしています。"
        )
    return (
        f"Hi! Please post the configured service support requests in {channel_ref} "
        "so I can create a support thread and keep the team in the loop. "
        "I only triage support from that channel right now."
    )


def debug_log_request_sequence(context: str | None = None, language: str | None = None) -> list[dict[str, Any]]:
    lang = normalize_language(language)
    if lang == "ja":
        intro = (
            context.strip()
            if context and context.strip()
            else "状況を確認できるように、デバッグバンドルを取得してもらえますか？"
        )
        return [
            {
                "text": f"{intro} まず、the configured service の右上にあるバグアイコンをクリックしてください。",
                "file": "assets/bug-icon.png",
                "alt_text": "the configured service の右上にあるバグアイコン",
                "title": "Bug icon",
            },
            {
                "text": "次に、赤い Collect Debug Info ボタンをクリックしてください。",
                "file": "assets/collect-debug-info.png",
                "alt_text": "Collect Debug Info ボタン",
                "title": "Collect Debug Info",
            },
            {
                "text": "zip ファイルが生成されます。このスレッドに添付してください。",
            },
        ]

    intro = (
        context.strip()
        if context and context.strip()
        else "Could you collect a debug bundle so we can inspect what the app is doing locally?"
    )
    return [
        {
            "text": f"{intro} First, click the bug icon in the top-right of the configured service.",
            "file": "assets/bug-icon.png",
            "alt_text": "Bug icon in the top-right of the configured service",
            "title": "Bug icon",
        },
        {
            "text": "Then click the red Collect Debug Info button.",
            "file": "assets/collect-debug-info.png",
            "alt_text": "Collect Debug Info button",
            "title": "Collect Debug Info",
        },
        {
            "text": "That will generate a zip file. Please attach the zip here in this thread.",
        },
    ]


# NOTE (2026-07-23): debug_result_user_message and closeout_message were
# removed — ThreadHarbor no longer returns canned user-facing text. The debug-result
# completion and the closing line are composed by the agent (publish_debug_result
# requires a user_message; closeout posts the agent's line or closes silently).
