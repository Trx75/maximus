# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller recipe for the sidecar: one executable named ``maximus-backend.exe``.

The name is not a choice. ``app/src-tauri/src/sidecar.rs`` looks for ``maximus-backend.exe``
next to the shell executable and prefers it over any venv it can find, and Tauri's
``externalBin`` installs ``binaries/maximus-backend-<target-triple>.exe`` under exactly that
name. A recipe that produced ``maximus_sidecar.exe`` would build cleanly and be ignored at
runtime — the shell would fall back to a venv that a packaged machine does not have.

Four things here exist because they were looked up rather than assumed:

* ``datas`` carries ``maximus/voice/hosts/*.ps1`` and ``maximus/assets/approval-quack.wav``
  (ADR-175: the shipped approval cue, the person's own recording). Both are resolved through
  the owning module's own ``__file__`` — ``HOST_DIR = Path(__file__).parent / "hosts"`` in
  ``maximus/voice/hostproc.py``, and the same parent-walk in ``permissions/sounds.py`` — and
  those are the package's only non-Python files. Frozen without them the sidecar starts,
  answers a turn, and fails only when someone presses the microphone — or stays mute at an
  approval card, logged as ``the shipped cue is missing at …`` — the worst possible places
  to discover it.
* ``console`` stays on. The shell spawns with ``CREATE_NO_WINDOW`` (``sidecar.rs``), so no
  window flashes, and stdout is the channel the handshake token travels on: a windowed build
  would put that token at risk for the sake of a window that never appears anyway.
* the ``msvcp140*.dll`` the bundle carries is the one Windows carries, not the one PyInstaller
  finds by walking ``PATH``. The copy it found belongs to a JDK, and ctranslate2 dies loading a
  model against it — measured, and the reason is written out where the retargeting happens.
* the optional recogniser is **excluded** from a default build rather than left to the import
  graph. PyInstaller follows an import wherever it appears, including inside a function, and
  ``maximus/voice/whisper.py`` imports ``faster_whisper`` inside the method that loads a model —
  lazily, so that a machine without the extra still starts. That lazy import is still a static
  edge: once the extra was installed in the build venv, the *default* bundle measured **253.4 MB
  staged instead of 44.2 MB**, carrying 61.6 MB of ctranslate2 and 39.3 MB of onnxruntime that
  nothing in that bundle can reach.

``MAXIMUS_WHISPER=1`` adds the optional speech recogniser to the bundle. It is opt-in because it
is large — 245 MB of distributions before PyInstaller lays them out — and because the default
bundle answers the same question with the recogniser Windows already installed. When it is on,
this recipe fails the build rather than producing a quieter bundle if the extra is not in the
build environment: a ``-Whisper`` build that silently omitted Whisper would be a bundle whose
microphone works differently from the one the person asked for, and they would find out by
speaking into it.

``MAXIMUS_PIPER=1`` adds the local neural speech output (``piper``, onnxruntime, numpy). Every run
of ``scripts/package.ps1`` sets it unless the person building asked for ``-NoPiper``, because the
engine the shipped configuration names is Piper and an engine with no voice does not quietly fall
back to the Windows one: a recipe that left the voice out unless asked would ship a silent product
and call it a bundle. It is a separate flag rather than part of ``-Whisper`` because the two
features are chosen independently — the recogniser Windows ships is usually good enough, and the
voice Windows ships is usually not — and because they share onnxruntime, which decides what a
``-NoPiper`` build without ``-Whisper`` may exclude. ``piper`` is collected by name rather than by
``collect_all``, for reasons measured and written at the point where it happens: the wheel carries
26 MB of model data for languages this product does not speak.

``MAXIMUS_RAG=1`` adds the retrieval payload (ADR-164): ``fastembed`` and the eight distributions
its own metadata asks for. Like ``MAXIMUS_PIPER`` it is on for every build unless someone typed
``-NoRag``, and for the same reason one step sharper: ``[rag].enabled`` ships *off*, so this is not
a feature the shipped configuration names — but an installed machine has no ``uv``, no venv and no
route to ``uv sync --extra rag``, so a bundle without it has a settings switch whose only honest
sentence is "not installed, and you cannot install it". A ``-NoRag`` build still carries ``pypdf``,
because ``pypdf`` is not part of the extra: it is a **core** dependency since ADR-161, and the
extractor imports it at module scope. (The 2026-11-08 bundle carried neither — that build was frozen
from a tree before the dependency landed, which is the honest explanation rather than a rule.)

The weight file itself — 138 MB of quantized ONNX — is not this recipe's business: ``package.ps1``
stages it beside the executable, where ``rag/embedder.py`` looks after its own data directory, and
the build then runs ``maximus-backend.exe documents --self-test`` against an empty data directory so
that a success can only mean the staged weights were found and used.
"""

import os
from importlib.util import find_spec
from pathlib import Path

block_cipher = None
# SPECPATH is the directory holding *this file*, which is `backend/packaging`, so the project
# root is its parent. Measured, not guessed: the first build of this recipe asked PyInstaller
# for `packaging/packaging/sidecar_entry.py` and stopped.
here = Path(SPECPATH).resolve().parent  # noqa: F821  (PyInstaller defines this)

#: Is the optional speech recogniser part of this bundle? Opt-in, and read from the environment
#: rather than from a flag because a .spec file is not a script: `scripts/package.ps1 -Whisper`
#: sets this and nothing else does.
WHISPER = os.environ.get("MAXIMUS_WHISPER", "").strip().lower() in {"1", "true", "yes", "on"}
#: Is the local neural voice part of this bundle? Read from the environment for the same reason
#: ``WHISPER`` is: a .spec file is not a script. ``scripts/package.ps1`` sets it on every build
#: except the ones that asked for ``-NoPiper``.
PIPER = os.environ.get("MAXIMUS_PIPER", "").strip().lower() in {"1", "true", "yes", "on"}
#: Is the retrieval payload part of this bundle? Read from the environment for the same reason the
#: other two are. ``scripts/package.ps1`` sets it on every build except the ones that asked for
#: ``-NoRag``, and the reason it is a default rather than an opt-in is written at the top of this
#: file: an installed machine has no way to install the extra afterwards.
RAG = os.environ.get("MAXIMUS_RAG", "").strip().lower() in {"1", "true", "yes", "on"}

datas = [(str(here / "maximus" / "voice" / "hosts"), "maximus/voice/hosts")]
# The approval cue (ADR-153's card sound; ADR-175 made it a shipped recording, not a
# synthesis). ``permissions/sounds.py`` resolves CUE_PATH through its own ``__file__``, which
# in a frozen build lands under ``_MEIPASS`` — exactly where this line stages the directory.
datas += [(str(here / "maximus" / "assets"), "maximus/assets")]
binaries: list = []
hiddenimports = [
    # uvicorn picks these by string at runtime, from the settings it is handed.
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan.on",
    # Not an extra: ``pypdf`` is a core dependency since ADR-161 and ``rag/extract.py`` imports it
    # at module scope, so the import graph reaches it through the ``documents`` command today. Named
    # anyway, because the alternative is a bundle that loses its PDF reader the day a refactor makes
    # one import conditional — and because the 2026-11-08 bundle proved how quietly that happens: it
    # carried no ``pypdf`` at all, and nothing in that build said so.
    "pypdf",
]

#: Everything the optional recogniser owns, compiled or not. `tokenizers` is here because
#: faster-whisper imports it and it is a Rust extension of its own. `numpy` is here because the
#: product's own `voice/whisper.py` imports it inside a function — measured: excluding the other
#: four left 26.3 MB of `numpy` and `numpy.libs` in a default bundle whose only importer of it
#: was that function. Nothing else in the shipped graph touches numpy (checked against fastapi,
#: starlette, uvicorn, watchfiles, mcp, httpx, httpcore, pydantic, jsonschema, yaml, certifi,
#: httptools and websockets), and the protocol smoke run against the frozen bundle is what proves
#: that rather than the grep.
_OPTIONAL_ASR = ("faster_whisper", "ctranslate2", "onnxruntime", "av", "tokenizers", "numpy")
#: What the local neural voice owns. ``onnxruntime`` and ``numpy`` are in both sets, because the
#: recogniser and the voice are separate features that happen to run on the same inference library:
#: what a build excludes is therefore decided per name rather than per feature. A build carrying the
#: voice and not ``-Whisper`` still needs numpy, and ``-NoPiper`` without ``-Whisper`` needs
#: neither.
_OPTIONAL_TTS = ("piper", "onnxruntime", "numpy")
#: What the retrieval payload owns. ``onnxruntime`` and ``numpy`` are in all three sets, because the
#: recogniser, the voice and the embedder are separate features running on the same inference
#: library: what a build excludes is still decided per name, so a ``-NoRag`` build that carries the
#: voice keeps both. The rest are ``fastembed``'s own declared dependencies, read out of its 0.9.1
#: ``METADATA`` rather than guessed.
#:
#: ``PIL`` deserves saying out loud rather than burying: it is 15 MB of the payload's cost and
#: ``maximus/rag/`` never reaches an image model. It arrives because ``fastembed/__init__.py`` is
#: the door the import graph walks, and that module imports the image and sparse families. Getting
#: rid of it means patching a third party's package layout, which this recipe does not do; the
#: honest accounting is in ``docs/LICENSES.md`` and in the size lines ``package.ps1`` prints.
#: ``pypdf`` is deliberately **not** on this list: it is a core dependency, not part of the extra,
#: and a ``-NoRag`` bundle still has to be able to read a PDF the moment ADR-162's panel offers one.
_OPTIONAL_RAG = (
    "fastembed",
    "huggingface_hub",
    "loguru",
    "mmh3",
    "py_rust_stemmers",
    "PIL",
    "tqdm",
    "flatbuffers",
    "requests",
    "onnxruntime",
    "numpy",
)

# ``tkinter`` sat on this list from before ADR-172 gave the sidecar its folder door, and
# PyInstaller obeyed it: every installed bundle since answered the person's browse press with
# the door's own refusal sentence, while every gate stayed green because the dev venv has Tk
# and no tier ever opened a dialog on a build machine (ADR-195, the person's fresh VM,
# 2026-11-16; the same line also killed ADR-191's save dialog on installed machines). It is
# OFF the list now, and what keeps it off is not the import graph — an ``excludes`` line
# outvotes the graph, which is the measured lesson of this very line — it is
# ``maximus-backend.exe picker --self-test``, run by ``scripts/package.ps1`` and the portable
# probe against the frozen executable itself.
excludes = ["pytest", "mypy", "ruff", "respx", "test"]

_needed: set = set()
if WHISPER:
    _needed.update(_OPTIONAL_ASR)
if PIPER:
    _needed.update(_OPTIONAL_TTS)
if RAG:
    _needed.update(_OPTIONAL_RAG)
# `dict.fromkeys` rather than a set difference: the list arrives in PyInstaller's own output, and a
# set would shuffle it differently on every run.
excludes += [
    name
    for name in dict.fromkeys(_OPTIONAL_ASR + _OPTIONAL_TTS + _OPTIONAL_RAG)
    if name not in _needed
]

if WHISPER or PIPER or RAG:
    from PyInstaller.utils.hooks import collect_all  # noqa: PLC0415

if WHISPER:
    # Checked before anything is collected, because the failure this prevents is a bundle that
    # builds cleanly and answers differently from the one that was asked for.
    _extra = ("faster_whisper", "ctranslate2", "onnxruntime", "av", "numpy")
    _missing = [name for name in _extra if find_spec(name) is None]
    if _missing:
        raise SystemExit(
            "MAXIMUS_WHISPER is set and this build environment has no "
            + ", ".join(_missing)
            + " — run `uv sync --extra whisper` in backend/ before packaging with -Whisper"
        )
    # `collect_all` rather than hidden imports: ctranslate2 is a compiled extension with its own
    # DLLs next to it, onnxruntime carries its providers, and a recipe that only named the
    # modules would produce an executable that imports cleanly and dies on the first inference.
    # numpy is deliberately not collected by hand — PyInstaller's own hook knows it, and
    # collect_all would drag its test suite in with it.
    for _name in ("faster_whisper", "ctranslate2", "onnxruntime", "av"):
        _d, _b, _h = collect_all(_name)
        datas += _d
        binaries += _b
        hiddenimports += _h
else:
    # The other half of the flag: a default bundle must not carry the extra it was not asked to
    # have. Left to itself, PyInstaller reaches `faster_whisper` through the function-level
    # import in `voice/whisper.py` and takes its compiled dependencies with it — measured at
    # 253.4 MB staged against 44.2 MB, on a bundle whose only recogniser is the one Windows
    # already provides. Excluding them is also what makes `find_spec("faster_whisper")` answer
    # `None` inside the frozen sidecar, which is the answer the product was written to handle:
    # the recogniser is reported as not installed, exactly as on a machine that never had it.
    # (The names themselves are excluded above, where the two features' sets are compared.)
    print("speech recogniser: excluded from this bundle (MAXIMUS_WHISPER not set)")

if PIPER:
    # Checked before anything is collected, for the same reason the recogniser check is: the failure
    # this prevents is a bundle that builds cleanly and speaks differently from the one asked for.
    _tts_missing = [name for name in ("piper", "onnxruntime", "numpy") if find_spec(name) is None]
    if _tts_missing:
        raise SystemExit(
            "MAXIMUS_PIPER is set and this build environment has no "
            + ", ".join(_tts_missing)
            + " — run `uv sync --extra piper` in backend/ first, or build with -NoPiper"
        )
    if not WHISPER:
        # The same distribution the recogniser would have carried. Collected rather than named:
        # onnxruntime ships its execution providers as DLLs, and an executable that imports cleanly
        # and dies when a session is created is the failure mode this recipe keeps running into.
        _d, _b, _h = collect_all("onnxruntime")
        datas += _d
        binaries += _b
        hiddenimports += _h
    # `piper` by hand, and deliberately not `collect_all("piper")`. Measured 2026-10-29 against the
    # 1.8.0 wheel: 45 MB on disk, of which 21 MB is `piper/hebrew/nakdimon.onnx` and 4.8 MB is
    # `piper/tashkeel/model.onnx` — model data for Hebrew and Arabic, neither of which this product
    # can speak: `voice.py` constructs a `TashkeelDiacritizer` only for an Arabic voice and the
    # Hebrew path only for a Hebrew one. `collect_all` would take `piper/train/` (torch export
    # code) and `piper/http_server.py` (flask) as well. What the product's two calls actually reach
    # was measured by importing them and reading `sys.modules`: piper, piper.config, piper.const,
    # piper.phoneme_ids, piper.phonemize_espeak, piper.tashkeel, piper.voice — plus
    # `piper.espeakbridge`, the compiled extension that `phonemize_espeak.py` imports *inside two
    # methods* ("avoid circular import"). That one is worth naming out loud: it is the only edge in
    # the graph a static read could be argued about, and a bundle missing it survives `import piper`
    # and survives `PiperVoice.load` and dies on the first sentence. Which is why the build below
    # runs `maximus-backend.exe voice --synthesise` instead of trusting the import.
    _piper_dir = Path(find_spec("piper").submodule_search_locations[0]).resolve()
    # The espeak-ng data, all of it (19 MB): `espeakbridge.initialize` is handed the whole
    # directory, and which of its files a given language reads is espeak's choice, not this
    # recipe's. Trimming it to fr+en would save a few MB and make the bundle depend on a guess.
    datas += [(str(_piper_dir / "espeak-ng-data"), "piper/espeak-ng-data")]
    hiddenimports += ["piper", "piper.espeakbridge"]
    print("local voice: piper collected with its espeak-ng data; the hebrew and tashkeel "
          "models are left out")

if RAG:
    # Checked before anything is collected, for the same reason the other two are: the failure this
    # prevents is a bundle that builds cleanly and answers differently from the one that was asked
    # for. `requests` is not on this list because PyInstaller's huggingface_hub hook and the import
    # graph both reach it; the nine named here are the ones whose *absence* would mean the person
    # built without `--extra rag` and got a quieter bundle than they asked for.
    _rag_missing = [
        name
        for name in (
            "fastembed",
            "huggingface_hub",
            "loguru",
            "mmh3",
            "py_rust_stemmers",
            "PIL",
            "tqdm",
            "onnxruntime",
            "numpy",
        )
        if find_spec(name) is None
    ]
    if _rag_missing:
        raise SystemExit(
            "MAXIMUS_RAG is set and this build environment has no "
            + ", ".join(_rag_missing)
            + " — run `uv sync --extra rag` in backend/ first, or build with -NoRag"
        )
    if not (WHISPER or PIPER):
        # The inference library the embedder runs on, collected rather than named for the reason
        # written in the Piper block above: execution providers are DLLs, and an executable that
        # imports cleanly and dies when a session is created is the failure mode of this recipe.
        _d, _b, _h = collect_all("onnxruntime")
        datas += _d
        binaries += _b
        hiddenimports += _h
    # `fastembed` by collect_all rather than by name. Its `TextEmbedding` constructor picks a class
    # out of its own registry at runtime — the pooled, late-interaction and sparse families are
    # reached that way — and a recipe that named only `fastembed.embedding` would produce a bundle
    # that imports and then dies on the model this build pins. It is 0.9 MB of pure Python, so
    # taking all of it is cheaper than being clever about which half a registry entry might ask for.
    _d, _b, _h = collect_all("fastembed")
    datas += _d
    binaries += _b
    hiddenimports += _h
    print(
        "retrieval payload: fastembed collected with its registry; the weights are staged beside "
        "the executable by package.ps1, not collected here"
    )
else:
    print("retrieval payload: excluded from this bundle (MAXIMUS_RAG not set)")

a = Analysis(  # noqa: F821
    [str(here / "packaging" / "sidecar_entry.py")],
    pathex=[str(here)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    cipher=block_cipher,
)

# ------------------------------------------------------- the C++ runtime, retargeted to the OS copy
# PyInstaller resolves a dependency it cannot find next to an extension module by searching PATH,
# and on this machine PATH reaches a JDK before anything else. The `MSVCP140.dll` this recipe used
# to collect came from `C:\Program Files\Eclipse Adoptium\jdk-21.0.2.13-hotspot\bin\` — version
# **14.36.32532.0** — while Windows itself carries **14.50.35719.0**. Only one copy of that name
# can load into a process, and in a bundle it is the copy the bundle carries.
#
# Measured on the `-Whisper` bundle with every other byte identical:
#
#   _internal\msvcp140.dll = the JDK's 14.36  -> `ctranslate2.models.Whisper(path)` dies with an
#                                                access violation (0xC0000005): no log line, no
#                                                Python exception, no output at all
#   _internal\msvcp140.dll = System32's 14.50 -> the model loads, and the float16→float32
#                                                conversion warning ctranslate2 prints in a venv
#                                                appears in the frozen run too
#
# The bundle still ships a copy — it stays self-contained on a machine with no VC++ redist — it
# ships the one the C++ library was verified against. This is not limited to `-Whisper`: the
# default bundle carries the same JDK copy today and nothing in it happens to need a newer
# runtime, which is a fact about today's dependencies rather than a property of this recipe.
_MSVC_PREFIX = "msvcp140"
_system32 = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
for _index, _entry in enumerate(list(a.binaries)):
    _name, _source, _kind = _entry
    if not _name.lower().startswith(_MSVC_PREFIX):
        continue
    _wanted = os.path.join(_system32, _name)
    if os.path.normcase(_source) == os.path.normcase(_wanted):
        continue
    if not os.path.isfile(_wanted):
        print(f"warning: keeping {_name} from {_source}; no copy in {_system32} to prefer")
        continue
    a.binaries[_index] = (_name, _wanted, _kind)
    print(f"C++ runtime retargeted: {_name} {_source} -> {_wanted}")

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)  # noqa: F821

# `MAXIMUS_SIDECAR_MODE=onefile` builds the single-file form; the default is a directory.
# The default was chosen by measurement, not taste. Both were built on this machine and run
# the same way the shell runs them (`serve --port 0`, throwaway data dir):
#
#   onefile  21.5 MB one file · handshake in 3479 ms · 2 processes · killing the pid the shell
#            holds left 1 alive, still listening on the loopback port
#   onedir   37 MB folder   · handshake in 1822 ms · 1 process  · killing it left nothing
#
# `node scripts/smoke.mjs --backend <onefile exe>` said the same thing in its own words: 40/42,
# the two failures both in its shutdown section — "killing the backend left nothing holding a
# port and a token" and "the port is released after the kill". The same probe against the
# onedir build is 43/43.
ONEFILE = os.environ.get("MAXIMUS_SIDECAR_MODE", "onedir").strip().lower() == "onefile"

if ONEFILE:
    # One file, and one *extra process*: the bootloader extracts the archive to a temp
    # directory and re-execs itself, so the pid the shell holds is not the pid that binds the
    # loopback port. Measured on this machine: `node scripts/smoke.mjs --backend …` passed
    # 40/42 and failed exactly two checks, both in its shutdown section — "killing the backend
    # left nothing holding a port and a token" and "the port is released after the kill", with
    # a surviving pid still listening. That is the failure mode `sidecar.rs` already documents
    # twice about `uv run` and the venv redirector, arriving again through the packaging.
    exe = EXE(  # noqa: F821
        pyz,
        a.scripts,
        a.binaries,
        a.zipfiles,
        a.datas,
        [],
        name="maximus-backend",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        upx_exclude=[],
        runtime_tmpdir=None,
        console=True,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
    )
else:
    # A directory, and one process: the executable the shell spawns is the one holding the
    # socket, so `stop()` and a killed window release the port and the token without the shell
    # having to walk a process tree. It also starts without unpacking 21 MB first.
    exe = EXE(  # noqa: F821
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="maximus-backend",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=True,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
    )
    coll = COLLECT(  # noqa: F821
        exe,
        a.binaries,
        a.zipfiles,
        a.datas,
        strip=False,
        upx=False,
        name="maximus-backend",
    )
