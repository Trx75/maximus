"""Fetch the Piper voices into the app's own model directory — by hand, never by itself.

The product refuses to download a voice while it runs: ``voice/tts_piper.py`` opens a path it was
handed and has no code path that reaches a network, for the same reason ``voice/whisper.py`` passes
``local_files_only=True``. This is the other half — a command you type, that says what it is about
to pull, where it lands and how big it is, and that refuses a file whose bytes are not the bytes it
expects.

    uv run --project backend python scripts/fetch-piper-voices.py
    uv run --project backend python scripts/fetch-piper-voices.py --list
    uv run --project backend python scripts/fetch-piper-voices.py en_US-lessac-medium --force

Two files per voice, ``<name>.onnx`` and ``<name>.onnx.json``, and both are checked: the loader
reads the config for the sample rate and the phoneme map, so weights that match beside a config
that does not is a voice that loads and says something else. The URL is pinned to a commit rather
than to a branch and the hash is pinned to the bytes measured on 2026-10-29, so "fetch this voice"
means the same file in a year — and a voice that sounds different from the one the documentation
describes is a bug nobody can bisect.

The bytes land in a temporary directory, are hashed there, and only then move into the model
directory. A half-written download is never a voice the application can find.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from maximus.config import load_config  # noqa: E402
from maximus.voice.tts_piper import (  # noqa: E402
    KNOWN_VOICES,
    VOICE_REPO,
    VOICE_REVISION,
    VoiceSpec,
    config_path,
    locale_of,
    models_dir,
    voice_path,
)

#: The chunk the file is hashed in. 1 MB keeps a 63 MB download to 63 reads without holding it.
_CHUNK = 1024 * 1024


def human(size: int) -> str:
    return f"{size / 1024 / 1024:.1f} MB"


def url_for(spec: VoiceSpec, suffix: str = "") -> str:
    """One pinned file in the voice repository. ``suffix`` is the sidecar's ``.json``."""
    return f"https://huggingface.co/{VOICE_REPO}/resolve/{VOICE_REVISION}/{spec.path}{suffix}"


def fetch(url: str, target: Path, expected: str) -> tuple[bool, str]:
    """Download one file, hashing it on the way in. ``(ok, what happened)``.

    The hash is computed from the stream rather than from the finished file, so a truncated
    transfer is caught by the same check as a substituted one and there is no second pass over
    63 MB. The file is written next to itself under a temporary name and renamed only once it has
    passed, which is what keeps an interrupted run from leaving a voice the loader would open.
    """
    partial = target.with_name(target.name + ".part")
    digest = hashlib.sha256()
    written = 0
    try:
        with urllib.request.urlopen(url, timeout=120) as response:
            status = getattr(response, "status", 200)
            if status != 200:
                return False, f"{url} answered {status}"
            with partial.open("wb") as sink:
                while True:
                    block = response.read(_CHUNK)
                    if not block:
                        break
                    digest.update(block)
                    sink.write(block)
                    written += len(block)
    except (urllib.error.URLError, OSError) as exc:
        partial.unlink(missing_ok=True)
        return False, f"{url}: {exc}"

    got = digest.hexdigest()
    if got != expected:
        partial.unlink(missing_ok=True)
        return False, (
            f"{url} produced {written} bytes with sha256 {got}, expected {expected}. "
            "Nothing was installed: the file at that address is not the file this build was "
            "measured against."
        )
    partial.replace(target)
    return True, f"{written} bytes"


def present(spec: VoiceSpec, root: Path) -> bool:
    """Both halves of one voice, and only both.

    A voice with weights and no config is a voice the loader opens and then fails on, so it counts
    as missing here rather than as installed — and the fetch that follows replaces both files, so a
    half-voice left by an earlier version cannot survive a run of this script.
    """
    onnx = voice_path(root, spec.name)
    return onnx.is_file() and config_path(onnx).is_file()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "voice",
        nargs="?",
        help=f"one of: {', '.join(KNOWN_VOICES)} (default: all of them)",
    )
    parser.add_argument("--list", action="store_true", help="show what is already on disk")
    parser.add_argument("--force", action="store_true", help="re-download voices that are present")
    args = parser.parse_args()

    config = load_config()
    root = models_dir(config.paths.data_dir)

    if args.voice and args.voice not in KNOWN_VOICES:
        print(f"unknown voice {args.voice!r}; the product knows: {', '.join(KNOWN_VOICES)}")
        return 1

    wanted = [KNOWN_VOICES[args.voice]] if args.voice else list(KNOWN_VOICES.values())

    def report() -> None:
        print(f"voice directory: {root}")
        for spec in KNOWN_VOICES.values():
            mark = "present" if present(spec, root) else "not downloaded"
            print(f"  {spec.name:<22} {spec.size:>7}  {spec.locale:<6}  {mark}")

    if args.list:
        report()
        return 0

    # With no voice named, the job is "make sure all of them are here" — and saying so without
    # spending 126 MB on a second run is the whole point of checking first.
    if args.voice is None and not args.force:
        missing = [spec for spec in wanted if not present(spec, root)]
        if not missing:
            report()
            print("\nevery voice the product names is already here — --force to fetch them again")
            return 0
        wanted = missing

    print(f"voice directory: {root}")
    print(f"source: {VOICE_REPO} at {VOICE_REVISION[:12]}")
    print(f"fetching {len(wanted)} voice(s), over the network")
    for spec in wanted:
        print(f"  {spec.name}: {spec.size} of weights, {spec.dataset_license}")

    # Staged outside the model directory and moved in only once both files have hashed clean, so a
    # run that dies halfway leaves the previous voices exactly as they were rather than a weights
    # file with no config beside it.
    with tempfile.TemporaryDirectory(prefix="maximus-piper-fetch-") as staging:
        stage = Path(staging)
        for spec in wanted:
            onnx = stage / f"{spec.name}.onnx"
            for target, url, expected in (
                (onnx, url_for(spec), spec.sha256),
                (
                    config_path(onnx),
                    url_for(spec, ".json"),
                    spec.config_sha256,
                ),
            ):
                print(f"  fetching {target.name} …", flush=True)
                ok, detail = fetch(url, target, expected)
                if not ok:
                    print(f"  failed: {detail}")
                    return 1
                print(f"    ok, {detail}")

        root.mkdir(parents=True, exist_ok=True)
        for spec in wanted:
            onnx = stage / f"{spec.name}.onnx"
            for source in (onnx, config_path(onnx)):
                source.replace(root / source.name)

    # Read back what is now on disk, rather than trusting the transfer: the locale inside the
    # config is what the language picker is built from, so a voice whose card disagrees with the
    # name it was filed under is caught here and not at the first sentence. Compared through
    # ``locale_of``, which is the same reader the availability probe uses — it folds Piper's own
    # ``fr_FR`` into the hyphenated ``fr-FR`` that ``VoiceSpec.locale`` is written in, so the two
    # sides of this comparison are the same string by construction and not by luck.
    failed = False
    for spec in wanted:
        locale = locale_of(voice_path(root, spec.name))
        if locale is None:
            print(f"  {spec.name}: installed, but its config has no language to read")
            failed = True
        elif locale != spec.locale:
            print(
                f"  {spec.name}: its own config says {locale!r}, this build expected "
                f"{spec.locale!r} — the language picker would not find it"
            )
            failed = True
    if failed:
        return 1

    for spec in wanted:
        print(f"ok: {spec.name} in {root}")
    print(
        'set it with [voice] tts_engine = "piper"; the language picks the voice, '
        "or name one with tts_voice"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
