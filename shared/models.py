"""Text model for labeling, evaluation, and definition rewriting; set TEXT_MODEL to override."""

import os

DEFAULT_TEXT_MODEL = os.environ.get("TEXT_MODEL") or "gpt-5-mini"
