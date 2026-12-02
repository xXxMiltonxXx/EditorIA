"""Narration templates for the studio's script style picker."""

PRESETS = {
    "auto": "",
    "short_video": (
        "Write in a conversational TikTok or Reels style for young viewers. "
        "Open with an intriguing question or concrete surprise, then build interest with "
        "short spoken phrases and specific examples. End with a memorable payoff."
    ),
    "story": (
        "Tell the story through a protagonist with a clear goal. Open inside a concrete "
        "moment, build through a decision and its consequences, and close with the outcome. "
        "Use first person only when it fits the source and the requested point of view."
    ),
    "suspense": (
        "Open with an unsettling detail. Reveal clues gradually, building toward a discovery "
        "or twist at the end. Preserve the distinction between sourced facts and fiction."
    ),
    "comedy": (
        "Use an observational, playful voice. Set up one recognizable situation, "
        "heighten it with specific details, and land a concise punchline or callback."
    ),
    "explainer": (
        "Open with the question the viewer wants answered. Explain one idea at a time "
        "in plain language, give a concrete example, and end with a practical takeaway."
    ),
    "news": (
        "Lead with what happened and why it matters. Give the essential facts and context "
        "in a neutral tone. Attribute claims when a source is provided and state uncertainty "
        "plainly. Never invent quotes, dates, figures, or sources."
    ),
    "custom": "",
}


def from_prompt(prompt: str) -> str:
    """Recover a style choice from the instructions stored with a video."""
    if not prompt:
        return "auto"
    return next((key for key, instructions in PRESETS.items() if instructions == prompt), "custom")
