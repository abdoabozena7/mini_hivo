"""Run one scoped v2 task using only an installed local Ollama model."""

from __future__ import annotations

import argparse
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import re
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hivo.hybrid.local import run_local_task
from hivo.providers import DEFAULT_OLLAMA_BASE_URL


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--prompt-file", type=Path, required=True)
    parser.add_argument("--target", required=True, help="One caller-authorized file, relative to the workspace.")
    parser.add_argument("--model", required=True, help="Explicit installed Ollama model tag.")
    parser.add_argument("--base-url", default=DEFAULT_OLLAMA_BASE_URL)
    parser.add_argument("--protocol", choices=("auto", "source_draft", "native", "grammar_json", "xml_tags"), default="auto")
    parser.add_argument("--num-ctx", type=int, default=4096)
    parser.add_argument("--max-tokens", type=int, default=2048)
    parser.add_argument("--max-turns", type=int, default=6)
    parser.add_argument("--max-elapsed-sec", type=float, default=120.0)
    parser.add_argument("--json-report", type=Path, required=True, help="New external report file.")
    parser.add_argument("--expected-sha256", help="Optional trusted exact-content oracle (not sent to the model).")
    args = parser.parse_args(argv)
    expected = args.expected_sha256
    if expected is not None and not re.fullmatch(r"[a-fA-F0-9]{64}", expected):
        parser.error("--expected-sha256 must be a 64-digit hexadecimal SHA-256.")

    def check_digest(candidate: bytes) -> str | None:
        if hashlib.sha256(candidate).hexdigest() != expected.lower():
            return "The persisted bytes do not match the authorized digest."
        return None

    try:
        workspace = args.workspace.resolve(strict=True)
        report_path = args.json_report.resolve()
        if report_path.is_relative_to(workspace):
            raise ValueError("Place the report outside the model workspace.")
        prompt = args.prompt_file.read_bytes().decode("utf-8-sig")
        with report_path.open("x", encoding="utf-8", newline="\n") as report:
            result = run_local_task(
                workspace, prompt,
                target_file=args.target,
                model=args.model,
                base_url=args.base_url,
                protocol=args.protocol,
                num_ctx=args.num_ctx,
                max_tokens=args.max_tokens,
                max_turns=args.max_turns,
                max_elapsed_sec=args.max_elapsed_sec,
                check=check_digest if expected is not None else None,
            )
            json.dump(asdict(result), report, indent=2, ensure_ascii=False)
            report.write("\n")
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"Local task setup failed: {exc}", file=sys.stderr)
        return 2
    print(f"{result.status}: {result.target_file}", flush=True)
    if result.error:
        print(result.error, file=sys.stderr)
    if result.status == "verified":
        return 0
    return 3 if result.status == "unverified" else 1


if __name__ == "__main__":
    raise SystemExit(main())
