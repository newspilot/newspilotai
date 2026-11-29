# SPDX-License-Identifier: AGPL-3.0-only
"""The pipeline steps that call an AI model, with their default models.

The defaults are the models the maintainers' own sites ran in production in November 2026, through OpenRouter.
They are only starting values: self-hosters change them with the models.<stage> operator settings, and the hosted
service picks its own through a custom ModelRouter.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

# vendor/model-name, as OpenRouter writes them (for example "anthropic/claude-haiku-5.5").
MODEL_ID = re.compile(r"^[a-z0-9][a-z0-9._-]*/[A-Za-z0-9._:-]+$")


@dataclass(frozen=True)
class Stage:
    name: str
    label: str
    purpose: str
    default: dict[str, Any] = field(default_factory=dict)


STAGES: dict[str, Stage] = {
    s.name: s
    for s in [
        Stage(
            "draft",
            "drafting",
            "Writes the article from the research pack. The largest share of cost per article.",
            {"model": "openai/gpt-6-luna-pro", "temperature": 0.6, "max_tokens": 8000},
        ),
        Stage(
            "rewrite",
            "line edit",
            "Edits the draft into the site's house style without changing facts.",
            {"model": "anthropic/claude-haiku-5.5", "temperature": 0.3, "max_tokens": 8000},
        ),
        Stage(
            "review",
            "quality review",
            "Checks the article against its sources for the quality gate. Use a different model family from drafting.",
            {"model": "anthropic/claude-haiku-5.5", "temperature": 0.0, "max_tokens": 4000},
        ),
        Stage(
            "score",
            "story-idea scoring",
            "Rates new story ideas for the site's readers and suggests a category. Runs in batches, so it is cheap.",
            {"model": "deepseek/deepseek-v4.1-flash-1017", "temperature": 0.0, "max_tokens": 4000},
        ),
        Stage(
            "seo",
            "headline and metadata",
            "Writes the headline, description and tags.",
            {"model": "deepseek/deepseek-v4.1-flash-1017", "temperature": 0.2, "max_tokens": 4000},
        ),
        Stage(
            "image_brief",
            "image search terms",
            "Picks short search terms for a licensed photo, and a scene for an illustration if none is found.",
            {"model": "deepseek/deepseek-v4.1-flash-1017", "temperature": 0.0, "max_tokens": 600},
        ),
        Stage(
            "image_check",
            "image check",
            "Looks at a candidate image and says whether it fits the story.",
            {"model": "google/gemini-2.5-flash-lite", "temperature": 0.0, "max_tokens": 300},
        ),
        Stage(
            "image",
            "illustration",
            "Generates a labelled illustration when no licensed photo is found.",
            {"model": "black-forest-labs/flux.2-klein-4b"},
        ),
    ]
}
