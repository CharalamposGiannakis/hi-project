"""Measure the interpretation prompt and optionally probe Nebula with synthetic inputs."""

import argparse
import json
from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from itertools import chain
from random import Random
from typing import TYPE_CHECKING

from . import nebula
from .interpretation import MAX_DESCRIPTION_LENGTH

if TYPE_CHECKING:
    from tiktoken import Encoding


TOKENIZER = "o200k_harmony"
DEFAULT_TARGETS = (12_000, 16_000, 24_000, 30_000)
MAX_TARGET = 30_000
DEFAULT_SEED = 20261130
_POSITIONS = ("full_description_start", "guided_agents", "additional_notes_end")
_NAME_SYLLABLES = (
    "bal", "cen", "dor", "fal", "gin", "hes", "jat", "kel", "len", "mor", "niv", "pen", "rin", "sen", "tor", "wen",
)
_FILLER = (
    "The background page has pale margins and lightly textured blank space.",
    "The outer cover is unmarked and has a rectangular shape.",
    "The printed border is narrow and includes several alternating gray bands.",
    "The sheets in the archive exhibit subtle differences in tone and surface texture.",
    "The blank reverse side reflects a small amount of daylight near the margin.",
    "The folder has a decorative line pattern with short parallel strokes.",
    "The archived paper has an off-white surface and a faint grid near the edge.",
    "The faded print remains visible in gentle light on the smooth surface.",
)


def _system_counts(encoding: "Encoding", system: str) -> dict[str, int]:
    _, offsets = encoding.decode_with_offsets(encoding.encode_ordinary(system))
    headings = (
        "\n\nComplete canonical Scenario JSON schema:\n",
        "\n\nComplete approved HINT vocabulary (IDs, labels, and source definitions by category):\n",
        "\n\nFinal draft check:\n",
    )
    # Attribute boundary-spanning tokens to where they start. The headings and
    # separators otherwise count as instructions rather than either JSON blob.
    schema, vocabulary, final_check = (system.index(heading) for heading in headings)
    schema_tokens = bisect_left(offsets, vocabulary) - bisect_left(offsets, schema + len(headings[0]))
    vocabulary_tokens = bisect_left(offsets, final_check) - bisect_left(offsets, vocabulary + len(headings[1]))
    final_check_tokens = len(offsets) - bisect_left(offsets, final_check + 2)
    return {
        "instructions_and_headings": len(offsets) - schema_tokens - vocabulary_tokens - final_check_tokens,
        "canonical_schema": schema_tokens,
        "hint_vocabulary": vocabulary_tokens,
        "final_draft_check": final_check_tokens,
        "system_total": len(offsets),
    }


def _description(markers: dict[str, str], before: str = "", after: str = "") -> dict[str, str]:
    first, middle, last = (markers[position] for position in _POSITIONS)
    return {
        "full_description": (
            f"A human team member named {first} takes part in an inventory study.\n{before}"
        ),
        "agents": f"A second human team member is named {middle}.",
        "additional_notes": f"{after}\nThe third team member is a human named {last}.",
    }


def _user_content(description: dict[str, str]) -> str:
    return nebula._payload(nebula.DEFAULT_MODEL, description)["messages"][1]["content"]


def _padding(rng: Random, sentences: int) -> str:
    return "\n".join(rng.choices(_FILLER, k=sentences))


def _probe(
    encoding: "Encoding", system_tokens: int, target: int | None, seed: int, *, at_app_limit: bool = False,
) -> tuple[dict[str, str], dict[str, str], dict]:
    rng = Random(seed)
    # Keep the facts fixed across lengths, and vary their names when the seed changes.
    markers = {
        position: f"{first} {''.join(rng.choices(_NAME_SYLLABLES, k=4)).title()}"
        for position, first in zip(_POSITIONS, ("Alerin", "Belva", "Cerin"), strict=True)
    }
    description = _description(markers)
    case = "short_baseline"
    if at_app_limit:
        case = "app_limit"
        padding_chars = MAX_DESCRIPTION_LENGTH - sum(map(len, description.values()))
        padding = _padding(rng, padding_chars // 50 + 1)[:padding_chars]
        cut = len(padding) // 2
        description = _description(markers, padding[:cut], padding[cut:])
    user_tokens = encoding.encode_ordinary(_user_content(description))
    if target is not None:
        case = "controlled_context"
        padding_size = target - system_tokens - len(user_tokens)
        if padding_size < 0:
            raise ValueError("The target is smaller than the unpadded synthetic interpretation.")
        padding = _padding(rng, (padding_size + 32) // 8 + 1)
        padding_tokens = encoding.encode_ordinary(padding)
        for _ in range(4):
            cut = padding_size // 2
            description = _description(
                markers, encoding.decode(padding_tokens[:cut]), encoding.decode(padding_tokens[cut:padding_size]),
            )
            user_tokens = encoding.encode_ordinary(_user_content(description))
            delta = target - system_tokens - len(user_tokens)
            if delta == 0:
                break
            padding_size = max(0, padding_size + delta)

    user_content, offsets = encoding.decode_with_offsets(user_tokens)
    positions = {
        position: bisect_right(offsets, user_content.index(name)) - 1
        for position, name in markers.items()
    }
    description_chars = sum(map(len, description.values()))
    return description, markers, {
        "case": case,
        "target_content_tokens": target,
        "description_characters": description_chars,
        "within_app_character_limit": description_chars <= MAX_DESCRIPTION_LENGTH,
        "user_content_tokens": len(user_tokens),
        "total_content_tokens": system_tokens + len(user_tokens),
        "positions": {
            position: {"user_token_offset": offset, "content_token_offset": system_tokens + offset}
            for position, offset in positions.items()
        },
    }


def _retrieval(result: object, markers: dict[str, str]) -> dict[str, bool]:
    scenario = result.get("scenario") if isinstance(result, dict) else None
    agents = scenario.get("agents") if isinstance(scenario, dict) else None
    names = {
        agent["name"] for agent in agents
        if isinstance(agent, dict) and isinstance(agent.get("name"), str)
    } if isinstance(agents, list) else set()
    return {position: name in names for position, name in markers.items()}


def _print_record(record: dict) -> None:
    print(json.dumps(record, sort_keys=True), flush=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Send synthetic requests to the configured Nebula model")
    parser.add_argument("--targets", type=int, nargs="*", default=DEFAULT_TARGETS, metavar="TOKENS",
                        help="Total message content targets after the short and application-limit controls")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="Seed for synthetic markers and padding")
    args = parser.parse_args(argv)
    try:
        import tiktoken
        encoding = tiktoken.get_encoding(TOKENIZER)
    except ImportError:
        parser.exit(2, "Install the optional diagnostic dependency tiktoken before running this command.\n")
    except (OSError, ValueError):
        parser.exit(2, "Could not load o200k_harmony. Check tokenizer cache and network access.\n")

    system = _system_counts(encoding, nebula._system_prompt())
    baseline = _probe(encoding, system["system_total"], None, args.seed)
    app_limit = _probe(encoding, system["system_total"], None, args.seed, at_app_limit=True)
    _print_record({
        "kind": "prompt_measurement",
        "tokenizer": TOKENIZER,
        "seed": args.seed,
        "prompt_version": nebula.PROMPT_VERSION,
        "prompt_sha256": nebula.system_prompt_sha256(),
        "system_tokens": system,
        "baseline_user_tokens": baseline[2]["user_content_tokens"],
        "baseline_content_tokens": baseline[2]["total_content_tokens"],
        "app_limit_user_tokens": app_limit[2]["user_content_tokens"],
        "app_limit_content_tokens": app_limit[2]["total_content_tokens"],
        "app_character_limit": MAX_DESCRIPTION_LENGTH,
        "chat_framing_counted": False,
    })
    if not args.live:
        return 0

    if any(not baseline[2]["total_content_tokens"] <= target <= MAX_TARGET for target in args.targets):
        parser.error(f"Each target must be between {baseline[2]['total_content_tokens']} and {MAX_TARGET} tokens.")
    try:
        if nebula._selected_provider() != "nebula":
            parser.exit(2, "Set HI_LLM_PROVIDER=nebula to run the Nebula-only live probes.\n")
    except nebula.NebulaError as error:
        parser.exit(2, f"{error}\n")
    api_key, model = nebula._settings()
    if not api_key:
        parser.exit(2, "Set NEBULA_API_KEY in the process environment or .env.nebula to run live probes.\n")
    if model != nebula.DEFAULT_MODEL:
        parser.exit(2, f"The live probes target {nebula.DEFAULT_MODEL}. Use that model in the diagnostic environment.\n")

    controlled_probes = (_probe(encoding, system["system_total"], target, args.seed) for target in args.targets)
    for description, markers, probe in chain((baseline, app_limit), controlled_probes):
        metadata = {}
        try:
            inference = nebula.request_interpretation(description, observe=metadata.update)
        except nebula.NebulaError as error:
            retrieval = None
            error_status = error.status_code
        else:
            retrieval = _retrieval(inference.output, markers)
            error_status = None
        _print_record({
            "kind": "live_probe", "seed": args.seed, **probe,
            "metadata": metadata, "retrieved": retrieval, "interpretation_error_status": error_status,
        })
        if metadata.get("http_status") in (401, 403, 404) or metadata.get("transport_error"):
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
