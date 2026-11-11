"""Parameters of the method, read from ``config.json`` (shipped next to this module)."""
import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

CONFIG_PATH = Path(__file__).with_name("config.json")


@dataclass(frozen=True)
class LanguageSettings:
    """Per-language parameters of the retrieval loop.

    byte_budget      size limit of an excerpt packet (header and one-line closing sentence included)
    coverage_target  stop once this share of the weighted step words is covered; None: never stop on coverage
    min_shared_words a step unit counts for a step only if they share this many words
    helper_code      how the test helpers called by a step unit are shown, in order of preference:
                     "full" (whole declaration), "signature" (head and closing line), "none"
    """
    byte_budget: int
    coverage_target: float | None
    min_shared_words: int
    helper_code: tuple


@dataclass(frozen=True)
class Settings:
    languages: dict
    gap_words: int
    max_units: int
    max_candidates_tried: int
    convention_example_units: int
    python_resource_dir: str
    python_resource_loaders: dict
    go_always_shown_imports: frozenset
    existing_answer_min_new_words: int


@lru_cache(maxsize=1)
def load_settings():
    raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    languages = {name: LanguageSettings(byte_budget=v["byte_budget"], coverage_target=v["coverage_target"],
                                        min_shared_words=v["min_shared_words"], helper_code=tuple(v["helper_code"]))
                 for name, v in raw["languages"].items()}
    retrieval = raw["retrieval"]
    return Settings(languages=languages, gap_words=retrieval["gap_words"], max_units=retrieval["max_units"],
                    max_candidates_tried=retrieval["max_candidates_tried"],
                    convention_example_units=retrieval["convention_example_units"],
                    python_resource_dir=raw["python"]["resource_dir"],
                    python_resource_loaders=dict(raw["python"]["resource_loaders"]),
                    go_always_shown_imports=frozenset(raw["go"]["always_shown_imports"]),
                    existing_answer_min_new_words=raw["existing_answer_file"]["min_new_words"])
