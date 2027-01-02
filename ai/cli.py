"""Command-line parsing and application dispatch."""

from __future__ import annotations

import argparse
import subprocess
import sys
import json
from dataclasses import asdict
from decimal import Decimal, InvalidOperation
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from ai import orchestration


def build_parser() -> argparse.ArgumentParser:
    """Build the supported application CLI and explicit migration errors."""
    p = argparse.ArgumentParser(
        prog="bookweaver",
        description="Translate EPUB books through a subscription CLI or a metered model API.",
        epilog="List the named presets for --preset with: bookweaver presets. Start the local API with: bookweaver serve. Choose terms with a Term Panel: bookweaver terms BOOK.epub --panel NAME",
    )
    p.add_argument(
        "input_path",
        help="Source EPUB file",
    )
    p.add_argument("--output", required=True, help="Output path")
    p.add_argument("--output-lang", default="zh", help="Target language code (default: zh)")
    p.add_argument(
        "--model",
        choices=["flash", "pro"],
        default="flash",
        help="Logical model profile (default: flash)",
    )
    p.add_argument(
        "--effort",
        choices=["low", "medium"],
        default=None,
        help="Reasoning effort (default: low); `bookweaver presets` lists supported pairs",
    )
    p.add_argument(
        "--preset",
        choices=[preset.name for preset in orchestration.enabled_presets()],
        metavar="NAME",
        default=None,
        help="Named preset in place of --model, --effort and --provider; list with `bookweaver presets`",
    )
    p.add_argument("--allow-paid-api", action="store_true")
    p.add_argument(
        "--provider",
        choices=["cli", "gemini", "openai", "anthropic", "api"],
        metavar="{cli,gemini,openai,anthropic}",
        default="cli",
        help="Translation backend: cli is Antigravity unless --preset names Codex or Claude Code; gemini/openai/anthropic are metered APIs (default: cli)",
    )
    p.add_argument("-p", "--prompt", default=None, help="Additional translation instructions")
    p.add_argument(
        "--extract-glossary",
        action="store_true",
        help="Auto-extract glossary before translation (EPUB input only)",
    )
    p.add_argument("--glossary", default=None, help="Path to extracted glossary JSON")
    p.add_argument(
        "--term-panel",
        default=None,
        metavar="NAME",
        help="Choose the terms with a named Term Panel from your configuration, then translate; "
        "replaces --glossary, --extract-glossary and --extraction-model (SPEC-028)",
    )
    p.add_argument(
        "--extraction-model",
        choices=["flash", "pro"],
        default=None,
        help="Model profile for term extraction; overrides the configuration and turns "
        "extraction on",
    )
    p.add_argument(
        "--glossary-mode",
        choices=["auto", "deep-scan"],
        default=None,
        help="Term extraction mode: auto uses the book's index and stops if it has none; "
        "deep-scan sends the whole book, which can use much more quota",
    )
    p.add_argument(
        "--glossary-min-priority",
        default=None,
        choices=["critical", "high", "medium"],
        help="Minimum glossary term priority",
    )
    p.add_argument(
        "--glossary-max-terms",
        type=int,
        default=None,
        help="Max terms when auto-extracting glossary (EPUB input only)",
    )
    p.add_argument(
        "--cli-api-fallback",
        action="store_true",
        help=(
            "Removed: choose a metered --provider (gemini, openai, or anthropic) "
            "with explicit authorization instead."
        ),
    )
    p.add_argument(
        "--max-batch-chars",
        type=int,
        default=None,
        help="Max chars per batch (EPUB default: 60000)",
    )
    p.add_argument(
        "--max-batch-segments",
        type=int,
        default=None,
        help="Maximum segments per batch (EPUB default: 200)",
    )
    p.add_argument(
        "--input-format",
        choices=["auto", "epub"],
        default="auto",
        help="Kept for existing scripts; EPUB is the only input format",
    )
    p.add_argument(
        "--resume",
        action="store_true",
        default=True,
        help="Resume from checkpoint artifacts when available (EPUB workflow, default: enabled)",
    )
    p.add_argument(
        "--no-resume",
        action="store_false",
        dest="resume",
        help="Disable checkpoint resume for this run",
    )
    p.add_argument(
        "--force-resume",
        action="store_true",
        help="Resume despite model/config mismatches; input/signature mismatches still fail (EPUB workflow)",
    )
    p.add_argument(
        "--checkpoint-dir",
        default=None,
        help="Checkpoint directory path (default: <output-dir>/.bookweaver_checkpoints/<format>/<input-stem>)",
    )
    p.add_argument(
        "--no-sanity-probe",
        action="store_true",
        default=False,
        help="Disable per-batch sanity warnings (observational; never halts) and heartbeat sample output.",
    )
    return p


def _is_model_flag_explicit(argv: list[str] | None) -> bool:
    import sys

    args = argv if argv is not None else sys.argv[1:]
    return any(token == "--model" or token.startswith("--model=") for token in args)


def _format_presets(
    presets: tuple[orchestration.Preset, ...], disabled: frozenset[str] = frozenset()
) -> str:
    """Plain table: one preset per line, evidence last because it is free text.

    A preset whose runtime ``runtimes.disabled`` switches off shows STATUS ``disabled``.
    """
    # Same fields as `presets --json`, in Preset field order.
    header = (
        "PRESET",
        "RUNTIME",
        "PROVIDER",
        "TIER",
        "EFFORT",
        "MODEL",
        "STATUS",
        "LAYER",
        "VENDOR",
        "EVIDENCE",
    )
    lines = [
        (
            preset.name,
            preset.runtime,
            preset.provider,
            preset.profile,
            preset.effort or "-",
            preset.model_id,
            "disabled" if preset.runtime in disabled else preset.status,
            "-" if preset.layer is None else str(preset.layer),
            preset.vendor,
            preset.evidence,
        )
        for preset in presets
    ]
    widths = [max(len(line[i]) for line in (header, *lines)) for i in range(len(header) - 1)]
    return "\n".join(
        "  ".join(cell.ljust(width) for cell, width in zip(line, widths, strict=False))
        + "  "
        + line[-1]
        for line in (header, *lines)
    )


def presets_main(tokens: list[str]) -> None:
    """`bookweaver presets`: list the enabled named presets."""
    parser = argparse.ArgumentParser(
        prog="bookweaver presets", description="List the enabled named presets for --preset."
    )
    parser.add_argument("--json", action="store_true", help="Print presets as JSON")
    args = parser.parse_args(tokens)
    presets = orchestration.enabled_presets()
    try:
        disabled = orchestration.configured_disabled_runtimes()
    except ValueError as exc:
        # The listing marks disabled runtimes, so it now reads the configuration.
        parser.exit(2, f"bookweaver presets: {exc}\n")
    if args.json:
        listed = [
            {**asdict(p), "status": "disabled" if p.runtime in disabled else p.status}
            for p in presets
        ]
        print(json.dumps(listed, indent=2))
    else:
        print(_format_presets(presets, disabled))


def bench_main(tokens: list[str]) -> None:
    """Plan or run a checkout-local chapter benchmark."""

    def usd_amount(value: str) -> Decimal:
        try:
            return Decimal(value)
        except InvalidOperation as exc:
            raise argparse.ArgumentTypeError("Expected a decimal USD amount") from exc

    parser = argparse.ArgumentParser(prog="bookweaver bench")
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", help="Write a plan and estimate model calls")
    plan.add_argument("--trigger", choices=("model", "prompt", "runtime", "design"), required=True)
    plan.add_argument("--suite", choices=("smoke", "standard"), required=True)
    plan.add_argument("--candidate", required=True, metavar="PRESET")
    plan.add_argument("--repeat", type=int, default=3)
    plan.add_argument("--max-usd", type=usd_amount, help="Total USD budget for a metered plan")
    plan.add_argument(
        "--api-call-ceiling-usd", type=usd_amount, help="Verified maximum cost of each metered call"
    )
    run = commands.add_parser("run", help="Run a plan after approving its SHA-256 hash")
    run.add_argument("--plan", required=True, type=Path)
    run.add_argument("--approve", required=True, metavar="HASH")
    run.add_argument("--allow-paid-api", action="store_true")
    blind = commands.add_parser("blind", help="Write a blind reading page from saved translations")
    blind.add_argument("--manifest", required=True, type=Path)
    blind.add_argument("--output", required=True, type=Path, metavar="PAGE.html")
    blind.add_argument("--limit", type=int, default=3, help="Most excerpts in one sitting")
    blind.add_argument("--seed", type=int, help="Repeat an earlier order")
    blind_report = commands.add_parser("blind-report", help="Count the choices of blind readings")
    blind_report.add_argument("files", nargs="+", type=Path, metavar="KEY_OR_RESULT")
    judge = commands.add_parser("judge", help="Test a fidelity-check prompt on known errors")
    judge.add_argument("--cases", required=True, type=Path)
    judge.add_argument("--split", choices=("dev", "test"), required=True)
    judge.add_argument("--prompt", required=True, type=Path)
    judge.add_argument("--refute", required=True, type=Path)
    judge.add_argument("--preset", required=True)
    judge.add_argument("--run", required=True, help="Name of this run")
    judge.add_argument("--output", required=True, type=Path, metavar="FOLDER")
    judge.add_argument(
        "--max-calls", required=True, type=int, help="Approved calls for the whole output folder"
    )
    judge_report = commands.add_parser("judge-report", help="Count what the judge caught")
    judge_report.add_argument("files", nargs="+", type=Path, metavar="RESULT")
    judge_report.add_argument(
        "--serious",
        type=int,
        choices=(2, 3, 4, 5),
        default=4,
        help="Lowest severity that counts as serious (default: %(default)s)",
    )
    args = parser.parse_args(tokens)
    if args.command in ("blind", "blind-report", "judge", "judge-report"):
        _saved_translations_main(parser, args)
        return
    try:
        from ai.bench.inputs import checkout_root
        from ai.bench.runner import create_plan, run_plan
    except ModuleNotFoundError as exc:
        if exc.name != "jsonschema":
            raise
        parser.error("Benchmark commands need jsonschema. Run uv sync --extra bench in the repo.")
    try:
        root = checkout_root()
        if args.command == "plan":
            if args.repeat < 1:
                parser.error("--repeat must be positive")
            path, approval, calls = create_plan(
                root,
                axis=args.trigger,
                suite=args.suite,
                candidate=args.candidate,
                repeat=args.repeat,
                max_usd=args.max_usd,
                api_call_ceiling_usd=args.api_call_ceiling_usd,
            )
            print(f"Plan: {path}\nSHA-256: {approval}\nEstimated model calls: {calls}")
            return
        paths, budget = run_plan(
            root, root / args.plan, approve=args.approve, allow_paid_api=args.allow_paid_api
        )
    except (ValueError, OSError, subprocess.SubprocessError, orchestration.TranslationError) as exc:
        parser.exit(2, f"bookweaver bench: {exc}\n")
    for path in paths:
        print(f"Metrics: {path}")
    print(f"Subscription model calls: {budget.calls_used}")
    if budget.usd_reserved:
        print(f"Reserved API budget in USD: {budget.usd_reserved}")
    if budget.budget_exhausted:
        parser.exit(1, "bookweaver bench: budget_exhausted\n")


def _saved_translations_main(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    from ai.bench import judge
    from ai.bench.blind import build_page, report

    try:
        if args.command == "judge-report":
            print(judge.report(args.files, args.serious), end="")
            return
        if args.command == "judge":
            path, used = judge.run_judge(
                args.cases,
                args.output,
                split=args.split,
                prompt_path=args.prompt,
                refute_path=args.refute,
                preset=args.preset,
                run=args.run,
                max_calls=args.max_calls,
            )
            print(f"Result: {path}\nModel calls so far: {used} of {args.max_calls}")
            return
        if args.command == "blind-report":
            print(report(args.files), end="")
            return
        key, characters = build_page(args.manifest, args.output, limit=args.limit, seed=args.seed)
    except (
        ValueError,
        OSError,
        BadZipFile,
        KeyError,
        ParseError,
        orchestration.TranslationError,
    ) as exc:
        parser.exit(2, f"bookweaver bench: {exc}\n")
    print(f"Page: {args.output}\nKey: {key}\nChinese characters to read: {characters}")


def terms_main(tokens: list[str]) -> None:
    """`bookweaver terms`: run a named Term Panel and write only a tiered glossary."""
    parser = argparse.ArgumentParser(
        prog="bookweaver terms",
        description="Choose the book's terms with a named Term Panel (SPEC-028). No translation; "
        "translate afterwards with --glossary PATH.",
    )
    parser.add_argument("input_path", help="Source EPUB file")
    parser.add_argument("--panel", required=True, help="Term Panel name from your configuration")
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Book folder for the glossary cache (default: the EPUB's)",
    )
    parser.add_argument("--glossary-mode", choices=["auto", "deep-scan"], default="auto")
    parser.add_argument("--glossary-max-terms", type=int, default=None)
    parser.add_argument("--allow-paid-api", action="store_true")
    args = parser.parse_args(tokens)
    try:
        path = orchestration.run_term_panel(
            args.input_path,
            args.panel,
            output_dir=args.output_dir,
            mode=args.glossary_mode,
            max_terms=args.glossary_max_terms,
            allow_paid_api=args.allow_paid_api,
        )
    except (ValueError, orchestration.TranslationError) as exc:
        # Configuration, panel and member errors are the user's to fix, not tracebacks.
        parser.exit(2, f"bookweaver terms: {exc}\n")
    print(path)


def serve_main(tokens: list[str]) -> None:
    """`bookweaver serve`: start the local API and its /docs page on 127.0.0.1."""
    parser = argparse.ArgumentParser(
        prog="bookweaver serve",
        description="Start the local API on 127.0.0.1; open /docs in a browser.",
    )
    parser.add_argument("--port", type=int, default=8765, help="Port (default: 8765)")
    args = parser.parse_args(tokens)
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    try:
        from ai import local_api
    except ModuleNotFoundError as exc:
        parser.error(
            f"The local API needs the optional api extra ({exc.name} is missing); "
            "install it with: uv sync --extra api (in a checkout), "
            "or install the bookweaver[api] package"
        )
    try:
        # The API reads runtimes.disabled from the configuration when it is built.
        app = local_api.create_app(port=args.port)
    except ValueError as exc:
        parser.exit(2, f"bookweaver serve: {exc}\n")
    local_api.serve(args.port, app)


def _apply_preset(
    parser: argparse.ArgumentParser, args: argparse.Namespace, tokens: list[str]
) -> None:
    """Replace --model/--effort/--provider with the named preset; reject mixing them."""
    # Reparse with empty defaults so explicit flags are detected even when abbreviated.
    probe = build_parser()
    probe.set_defaults(model=None, provider=None)
    explicit = probe.parse_args(tokens)
    mixed = [
        flag
        for flag, value in (
            ("--model", explicit.model),
            ("--effort", explicit.effort),
            ("--provider", explicit.provider),
        )
        if value is not None
    ]
    if mixed:
        parser.error(f"--preset replaces {', '.join(mixed)}; pass only --preset")
    preset = orchestration.find_preset(args.preset)
    args.model, args.effort, args.provider = preset.profile, preset.effort, preset.provider


def main(argv: list[str] | None = None) -> None:
    """Parse intent and dispatch to the EPUB application boundary."""
    tokens = argv if argv is not None else sys.argv[1:]
    if tokens[:1] == ["presets"]:
        presets_main(tokens[1:])
        return
    if tokens[:1] == ["bench"]:
        bench_main(tokens[1:])
        return
    if tokens[:1] == ["serve"]:
        serve_main(tokens[1:])
        return
    if tokens[:1] == ["terms"]:
        terms_main(tokens[1:])
        return
    parser = build_parser()
    args = parser.parse_args(tokens)
    if args.preset is not None:
        _apply_preset(parser, args, tokens)
    if args.provider == "api":
        parser.error("--provider api was renamed; use --provider gemini")
    if args.cli_api_fallback:
        parser.error(
            "Automatic paid API fallback was removed; choose a metered --provider "
            "(gemini, openai, or anthropic) with explicit authorization"
        )
    path = Path(args.input_path)
    if path.is_dir() or path.suffix.lower() != ".epub":
        parser.error(orchestration.EPUB_ONLY_MESSAGE)
    spec = orchestration.TranslationSpec(args.output_lang, args.prompt)
    model = orchestration.ModelSpec(
        args.model, args.effort, _is_model_flag_explicit(tokens), args.preset
    )
    provider = orchestration.ProviderSpec(args.provider, args.allow_paid_api)
    quality = orchestration.QualityPolicy(
        not args.no_sanity_probe, args.max_batch_chars, args.max_batch_segments
    )
    options = orchestration.EpubTranslationOptions(
        spec=spec,
        model=model,
        provider=provider,
        quality=quality,
        glossary=orchestration.GlossarySpec(
            Path(args.glossary) if args.glossary else None,
            args.glossary_mode,
            args.extract_glossary or args.extraction_model is not None,
            args.glossary_min_priority,
            args.glossary_max_terms,
            args.extraction_model,
            args.term_panel,
        ),
        resume=orchestration.ResumePolicy(
            args.resume,
            args.force_resume,
            Path(args.checkpoint_dir) if args.checkpoint_dir else None,
        ),
    )
    try:
        orchestration.translate_epub(path, Path(args.output), options)
    except orchestration.PanelError as exc:
        # Panel configuration and conflicts are the user's to fix, as on `bookweaver terms`.
        parser.exit(2, f"bookweaver: {exc}\n")
    except (
        ValueError,
        OSError,
        orchestration.TranslationError,
        orchestration.CheckpointError,
    ) as exc:
        # A missing file, used-up quota or checkpoint mismatch is a message, not a
        # traceback; the local API's log tail shows this line. Progress is checkpointed.
        parser.exit(1, f"bookweaver: {type(exc).__name__}: {exc}\n")


if __name__ == "__main__":
    main()
