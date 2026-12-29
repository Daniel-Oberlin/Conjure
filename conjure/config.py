"""Configuration & secrets loading.

Reads a git-ignored `.env` (see `.env.example`) and exposes a `Settings` object. Provider
selection (STT/TTS/LLM) is config-driven so models stay swappable (decision #1, docs/providers.md).
"""

from __future__ import annotations

import json
import os
import dataclasses
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent

# The in-project cache — now only a MIGRATION INPUT (docs/specs/config.md §7): on startup its
# contents are relocated into the resolved user home. Kept as a constant so the migration can find it.
PROJECT_CACHE = ROOT / ".cache"

# Control → ACTION bindings for XR interaction. ONE definition: the dataclass default and get_settings()
# both read this. They used to carry the literal separately, and adding an action to one silently left the
# other behind — the running server kept serving the old scheme.
# A binding may name SEVERAL controls and the largest wins, which is how one action means one thing on
# a controller and on a tracked hand at the same time: a controller's `pinch` is 0 and a hand's
# `trigger` is 0, so the two vocabularies are disjoint and no device test is needed anywhere.
#
# Only `select`, `grab` and `resize` gain hand controls. The stick-driven actions deliberately do not:
# a hand has no analog axis and faking one from a wrist angle would be a gesture pretending to be a
# stick, which is the sort of thing that feels broken rather than missing.
DEFAULT_BINDINGS = ('{"select":["trigger","pinch"],"grab":["grip","grasp"],'
                    '"resize":["trigger","pinch"],"reel":"right.stickY",'
                    '"yaw":"right.stickX","pitch":"left.stickY","bank":"left.stickX","mark":"b",'
                    '"surfaces":"a","talk":"stickPress"}')

# The default logged-in user when none is specified (--user / the /tunnel/<user> route).
# No security — users are identity only (docs/specs/spaces.md).
DEFAULT_USER = "daniel"

# ---------------------------------------------------------------------------
# User home resolution (docs/specs/config.md §1/§2).
#
# Locations resolve highest-wins:  env var  >  settings.json  >  XDG default.
# By default the three roots follow the XDG Base Directory spec; if $CONJURE_HOME is set they
# consolidate under it ($CONJURE_HOME/{config,data,cache}) — a portable single-dir install and the
# handle tests use to relocate the whole home onto a tmpdir. Agent *definitions* resolve to a search
# PATH (user config dir first, then the bundled repo set), so a user can add or shadow agents.
# ---------------------------------------------------------------------------

BUNDLED_AGENTS_DIR = ROOT / "agents"    # example/bundled agent defs shipped with the repo (never moved)
BUNDLED_DYNAMICS_DIR = ROOT / "dynamics"  # bundled dynamic-module defs, sibling to agents/ (never moved)
BUNDLED_PARTS_DIR = ROOT / "parts"      # bundled figure-parts vocabulary (which mesh is clothing)
BUNDLED_CAPTURES_DIR = ROOT / "captures"   # which entity in a captured scene is a THING worth having


def _home(env: Mapping[str, str]) -> Path | None:
    """The `$CONJURE_HOME` consolidation root, if set — else None (→ XDG roots)."""
    h = env.get("CONJURE_HOME", "").strip()
    return Path(h).expanduser() if h else None


def _xdg_root(env: Mapping[str, str], xdg_var: str, home_fallback: str) -> Path:
    """The base dir for one XDG category: `$<xdg_var>` if set, else `~/<home_fallback>`."""
    base = env.get(xdg_var, "").strip()
    return Path(base).expanduser() if base else Path.home() / home_fallback


def resolve_config_dir(env: Mapping[str, str] | None = None) -> Path:
    """Where `settings.json` + the user's own agent defs live. Config can't itself be set *by*
    settings.json (chicken/egg), so only env + XDG feed it: env `CONJURE_CONFIG_DIR` > `$CONJURE_HOME/
    config` > `$XDG_CONFIG_HOME/conjure` (~/.config/conjure)."""
    env = os.environ if env is None else env
    explicit = env.get("CONJURE_CONFIG_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    home = _home(env)
    return (home / "config") if home else _xdg_root(env, "XDG_CONFIG_HOME", ".config") / "conjure"


def _read_settings_file(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


#: This machine's own overrides, beside settings.json and never synced (docs/specs/install.md §5): the
#: config folder is often a git repo shared between machines, and a data_dir or a Poly Pizza folder is a
#: path on ONE machine. `python -m conjure.install` adds it to that repo's .gitignore.
LOCAL_SETTINGS = "settings.local.json"


def load_settings(config_dir: Path) -> dict:
    """Read `<config_dir>/settings.json`, then lay `settings.local.json` over it (each top-level key it has
    wins; `preferences` merges key by key) → dict; `{}` if absent or unreadable (never raises — a broken
    settings file must not stop the app from booting on defaults)."""
    data = _read_settings_file(config_dir / "settings.json")
    local = _read_settings_file(config_dir / LOCAL_SETTINGS)
    if not local:
        return data
    prefs = {**(data.get("preferences") or {}), **(local.get("preferences") or {})} \
        if isinstance(data.get("preferences") or {}, dict) and isinstance(local.get("preferences") or {}, dict) else None
    out = {**data, **local}
    if prefs is not None and ("preferences" in data or "preferences" in local):
        out["preferences"] = prefs
    return out


# The template written on first run. `null` for a path key means "use the resolved default" — the
# resolver treats a falsy value as absent (docs/specs/config.md §3), so a fresh file changes nothing;
# it exists purely so the keys are discoverable and a user can fill one in.
DEFAULT_SETTINGS: dict = {
    "preferences": {},       # runtime knobs set by the shell's `set --save` (§ runtime settings). NOT
                             #   secrets — those stay in .env, whose only writer is the ops Keys card
                             #   (conjure/ops/keys.py: one key's line at a time, owner-only).
    "data_dir": None,        # override the precious data root (sessions/worlds/assets/library.db)
    "cache_dir": None,       # override the disposable cache root
    "agents_path": None,     # list of dirs; user-first search path for agent definitions
    "dynamics_path": None,   # list of dirs; user-first search path for dynamic-module definitions
    "parts_path": None,      # list of dirs; user-first search path for the figure-parts vocabulary
    "wake_words": None,      # list; the shell wake word + STT mis-hearings (null = DEFAULT_WAKE_WORDS)
    "voice_wake_words": None,  # list; the voice mic-activation word — must NOT overlap wake_words
    "default_user": DEFAULT_USER,
}


def ensure_settings_file(config_dir: Path) -> Path:
    """Create `<config_dir>/settings.json` with the default template on first run; leave an existing
    one untouched. Idempotent. Returns the path. Called at app startup (not import) — it's the one
    place this module writes to the real home."""
    path = config_dir / "settings.json"
    if not path.exists():
        config_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(DEFAULT_SETTINGS, indent=2) + "\n")
    return path


def _resolve_dir(env: Mapping[str, str], settings: Mapping, *, env_var: str, settings_key: str,
                 home: Path | None, home_sub: str, xdg_var: str, home_fallback: str) -> Path:
    """One data/cache root, highest-wins: env `<env_var>` > settings[`<settings_key>`] >
    `$CONJURE_HOME/<home_sub>` > `$<xdg_var>/conjure`."""
    explicit = env.get(env_var, "").strip()
    if explicit:
        return Path(explicit).expanduser()
    from_settings = settings.get(settings_key)
    if from_settings:
        return Path(str(from_settings)).expanduser()
    return (home / home_sub) if home else _xdg_root(env, xdg_var, home_fallback) / "conjure"


def resolve_agents_path(env: Mapping[str, str], settings: Mapping, config_dir: Path) -> list[Path]:
    """The ordered agent-definition search path (docs/specs/config.md §4): env
    `CONJURE_AGENTS_PATH` (os-sep-separated) > settings["agents_path"] > [<config>/agents, bundled].
    User entries come first so a user agent shadows a bundled one of the same name."""
    explicit = env.get("CONJURE_AGENTS_PATH", "").strip()
    if explicit:
        return [Path(p).expanduser() for p in explicit.split(os.pathsep) if p]
    from_settings = settings.get("agents_path")
    if from_settings:
        return [Path(str(p)).expanduser() for p in from_settings]
    return [config_dir / "agents", BUNDLED_AGENTS_DIR]


# The wake word, plus the ways speech-to-text commonly gets it wrong. "conjure" is not in most STT
# vocabularies, so Whisper guesses at something phonetically near — and a mis-heard wake word doesn't
# fail loudly, it silently sends a *command* to the agent as if it were content. Every entry must be a
# non-word: a real word here would swallow ordinary speech that happened to start with it, which is a
# worse failure than the one it fixes.
#
# Amend by observation, not imagination — add what you actually hear go wrong (`grep '\\[ws\\]recv'
# temp/conjure.log`), via `CONJURE_WAKE_WORDS` or settings.json rather than by editing this list.
DEFAULT_WAKE_WORDS: tuple[str, ...] = (
    "conjure",      # the real one
    "coinjure",     # observed
    "conjur",
    "conjour",
    "konjure",
    "coinure",
    "connure",
    "conure"
)


# The VOICE mic-activation gate's word — deliberately a DIFFERENT word from the shell's.
#
# They do different jobs and they compose: the mic gate decides whether you are talking to Conjure at
# all, and the shell wake word decides whether what you said is a command. The gate CONSUMES its word
# before anything else sees the line, so sharing one makes shell commands unreachable by voice —
# "conjure where am I" arrives at the shell as "where am I", which is content, and you would have to say
# "conjure conjure where am I". Distinct words, and `wake_word_conflict` enforces it.
#
# **There is deliberately no shipped word.** The gate is opt-in — with none set, every utterance passes
# through — and which word suits a room is the user's call, not ours. Naming one is what `--wake-word`
# is for; the list form exists so its STT mis-hearings can ride along.
DEFAULT_VOICE_WAKE_WORDS: tuple[str, ...] = ()


def _clean_words(raw, fallback: tuple[str, ...]) -> list[str]:
    """Lowercase, strip, de-duplicate, keep order; fall back if nothing usable survives."""
    out: list[str] = []
    for w in raw:
        w = str(w).strip().lower()
        if w and w not in out:
            out.append(w)
    return out or list(fallback)


def resolve_voice_wake_words(env: Mapping[str, str], settings: Mapping) -> list[str]:
    """The mic gate's word and its aliases: env `CONJURE_VOICE_WAKE_WORDS` (comma-separated) >
    settings["voice_wake_words"] > `DEFAULT_VOICE_WAKE_WORDS`."""
    explicit = env.get("CONJURE_VOICE_WAKE_WORDS", "").strip()
    if explicit:
        return _clean_words(explicit.split(","), DEFAULT_VOICE_WAKE_WORDS)
    if settings.get("voice_wake_words"):
        return _clean_words(settings["voice_wake_words"], DEFAULT_VOICE_WAKE_WORDS)
    return list(DEFAULT_VOICE_WAKE_WORDS)


def wake_word_conflict(shell_words, voice_words) -> list[str]:
    """Words claimed by BOTH gates, which is always a misconfiguration — see `DEFAULT_VOICE_WAKE_WORDS`
    for why. Returned rather than raised so each caller can decide how loudly to complain."""
    return [w for w in voice_words if w in set(shell_words)]


def resolve_wake_words(env: Mapping[str, str], settings: Mapping) -> list[str]:
    """The wake word and its aliases: env `CONJURE_WAKE_WORDS` (comma-separated) > settings["wake_words"]
    (a list) > `DEFAULT_WAKE_WORDS`. Lowercased and de-duplicated, order preserved — the FIRST entry is
    the canonical one a user is told to say."""
    raw: list[str] = []
    explicit = env.get("CONJURE_WAKE_WORDS", "").strip()
    if explicit:
        raw = explicit.split(",")
    elif settings.get("wake_words"):
        raw = [str(w) for w in settings["wake_words"]]
    else:
        raw = list(DEFAULT_WAKE_WORDS)
    return _clean_words(raw, DEFAULT_WAKE_WORDS)


def resolve_dynamics_path(env: Mapping[str, str], settings: Mapping, config_dir: Path) -> list[Path]:
    """The ordered dynamic-module search path — mirrors `resolve_agents_path` (docs/specs/config.md §4,
    docs/specs/dynamics.md §3): env `CONJURE_DYNAMICS_PATH` (os-sep-separated) >
    settings["dynamics_path"] > [<config>/dynamics, bundled]. User entries come first so a user module
    shadows a bundled one of the same name."""
    explicit = env.get("CONJURE_DYNAMICS_PATH", "").strip()
    if explicit:
        return [Path(p).expanduser() for p in explicit.split(os.pathsep) if p]
    from_settings = settings.get("dynamics_path")
    if from_settings:
        return [Path(str(p)).expanduser() for p in from_settings]
    return [config_dir / "dynamics", BUNDLED_DYNAMICS_DIR]


def resolve_parts_path(env: Mapping[str, str], settings: Mapping, config_dir: Path) -> list[Path]:
    """The ordered search path for the FIGURE PARTS vocabulary — which mesh names are clothing, hair,
    shoes, a body. Mirrors `resolve_dynamics_path`: env `CONJURE_PARTS_PATH` >
    settings["parts_path"] > [<config>/parts, bundled].

    Data rather than code because the vocabulary is never finished: a capture arrives with `Kimono`,
    `Strap_Top` or `clothes_maiddress` and adding the word should be an edit, not a release."""
    explicit = env.get("CONJURE_PARTS_PATH", "").strip()
    if explicit:
        return [Path(p).expanduser() for p in explicit.split(os.pathsep) if p]
    from_settings = settings.get("parts_path")
    if from_settings:
        return [Path(str(p)).expanduser() for p in from_settings]
    return [config_dir / "parts", BUNDLED_PARTS_DIR]


def resolve_paths(env: Mapping[str, str] | None = None, settings: Mapping | None = None) -> dict:
    """Resolve the whole user home in one shot → {config_dir, data_dir, cache_dir, agents_path,
    dynamics_path}. Pure over its `env`/`settings` inputs (defaults: process env + the on-disk settings
    file), so tests can drive it without touching the real home."""
    env = os.environ if env is None else env
    config_dir = resolve_config_dir(env)
    settings = load_settings(config_dir) if settings is None else settings
    home = _home(env)
    data_dir = _resolve_dir(env, settings, env_var="CONJURE_DATA_DIR", settings_key="data_dir",
                            home=home, home_sub="data", xdg_var="XDG_DATA_HOME", home_fallback=".local/share")
    cache_dir = _resolve_dir(env, settings, env_var="CONJURE_CACHE_DIR", settings_key="cache_dir",
                             home=home, home_sub="cache", xdg_var="XDG_CACHE_HOME", home_fallback=".cache")
    return {
        "config_dir": config_dir,
        "data_dir": data_dir,
        "cache_dir": cache_dir,
        "agents_path": resolve_agents_path(env, settings, config_dir),
        "dynamics_path": resolve_dynamics_path(env, settings, config_dir),
        "parts_path": resolve_parts_path(env, settings, config_dir),
        "wake_words": resolve_wake_words(env, settings),
        "voice_wake_words": resolve_voice_wake_words(env, settings),
    }


# Import-time snapshot of the resolved home. Module-level constants (not just a resolver behind a
# function) so tests can monkeypatch them exactly like the legacy paths (docs/specs/config.md §6).
_RESOLVED = resolve_paths()
CONFIG_DIR = _RESOLVED["config_dir"]
DATA_DIR = _RESOLVED["data_dir"]
CACHE_ROOT = _RESOLVED["cache_dir"]      # genuinely-disposable cache (NOT the precious data tree)
AGENTS_PATH: list[Path] = _RESOLVED["agents_path"]
DYNAMICS_PATH: list[Path] = _RESOLVED["dynamics_path"]
PARTS_PATH: list[Path] = _RESOLVED["parts_path"]
WAKE_WORDS: list[str] = _RESOLVED["wake_words"]      # [0] is canonical; the rest are STT mis-hearings
VOICE_WAKE_WORDS: list[str] = _RESOLVED["voice_wake_words"]   # the mic gate — MUST be disjoint from above

# The precious data tree now lives in the resolved home (post-migration). These names are kept because
# other modules import them (e.g. agent_server → USERS_DIR); they alias into DATA_DIR. `CACHE_DIR` is a
# historical alias for the DATA root (it is NOT the disposable cache — that's CACHE_ROOT).
CACHE_DIR = DATA_DIR
USERS_DIR = DATA_DIR / "users"
SESSION_PTR = DATA_DIR / "_session.txt"

VOID = "<void>"      # sentinel space for an OUTDOOR/void world — not tied to a captured space; it shows a
                     # skybox + placed objects, and the client derives its frame on the fly from live walls
                     # (SpaceSnap.canonicalFrame) instead of a space. Lives HERE, not in server.py, because
                     # it travels in `/state` (`_live_state`) and so is read by peripherals that must not
                     # import the world server.


def scope_for(user: str, agent: str) -> str:
    """The capability scope a (user, agent) pair operates under: `<user>/agents/<agent>`
    (docs/specs/spaces.md §3). Injected by the runtime, never an LLM argument."""
    return f"{user}/agents/{agent}"


def agent_of(scope: str) -> str:
    """The agent segment of a capability scope `<user>/agents/<agent>` — the HARD asset boundary: an
    agent only ever accesses assets whose scope has the SAME agent segment, regardless of
    public/private (a `builder` never sees `outdoor` assets, and vice-versa). Falls back to the whole
    scope when there's no `/agents/` segment (legacy), so it can only match itself."""
    return scope.split("/agents/", 1)[1] if scope and "/agents/" in scope else (scope or "")


def load_env() -> None:
    """Load `.env` from the repo root into the process environment, if present."""
    env_path = ROOT / ".env"
    if env_path.exists():
        load_dotenv(env_path)


@dataclass(frozen=True)
class Settings:
    # provider selection (see docs/providers.md)
    stt: str
    tts: str
    llm: str
    llm_model: str
    image_provider: str
    image_model: str
    skybox_model: str
    skybox_size: str
    poly_pizza_dir: str             # hand-downloaded Poly Pizza models, used in place (docs/specs/library.md §3a)
    # secrets
    anthropic_api_key: str | None
    poly_pizza_api_key: str | None
    openai_api_key: str | None
    google_api_key: str | None
    # server / connectivity
    host: str
    port: int
    world_url: str
    # Per-vendor director/image models for the roster members beyond Claude. Trailing + defaulted so
    # existing Settings(...) constructions stay valid. (Wired in conjure.llm's ROSTER table.)
    agent_url: str = "http://localhost:8770"         # the agent server thin clients (cli/voice) talk to
                                                     # (docs/specs/agents.md §11); mirrors world_url one hop up
    voice_url: str = "http://localhost:8771"         # the voice SERVER (`conjure.voice --serve`); the world
                                                     # server relays a headset's /audio socket here
                                                     # (docs/specs/voice.md §11). Boot-tier on both.
    voice_activation: str = "ptt"                    # how a headset's mic reaches the voice server: ptt (hold
                                                     # the `talk` action — decision #5's shared-mode default)
                                                     # | open (streams in AR; echo-gated; solo mode) | off
    gemini_model: str = "gemini-2.5-flash"           # Gemini director model
    openai_director_model: str = "gpt-4.1"           # OpenAI ("Chat") director model
    openai_image_model: str = "gpt-image-1"          # OpenAI image generator model
    # xAI ("Grok") — OpenAI-compatible, so it reuses the same SDK against api.x.ai (conjure.llm).
    xai_api_key: str | None = None                   # kept defaulted (unlike the older secrets above) so
    #                                                  positional Settings(...) in tests stay valid
    xai_director_model: str = "grok-4"               # Grok director model (grok-4.x / grok-3 also valid)
    xai_image_model: str = "grok-imagine-image-2.0"  # Grok image generator (generate-only)
    xai_tts_voice: str = "eve"                       # Grok TTS voice when CONJURE_TTS=grok (conjure.tts):
    #                                                  eve (energetic) · ara (warm) · rex (confident) ·
    #                                                  sal (smooth) · leo (authoritative). Boot-tier: the
    #                                                  voice client reads it once, when its pipeline starts.
    debug_log: bool = True                           # append client diagnostics to temp/conjure.log
    debug_registration: bool = False                 # co-location registration HUD + per-capture log (opt-in)
    debug_jitter: bool = False                        # frame-pacing/jitter probes only (clean cost measurement)
    # Surface debug overlay (client/surface-overlay.js): draws the persisted SEED, the live device
    # rectangles and the device's raw POLYGONS as three wireframes in the viewer's own frame, so the
    # shared model can be compared against what the headset is reporting right now — the seed is never
    # rendered otherwise (docs/specs/spaces-geometry.md §5.4), so that gap has only ever been visible as a
    # solver residual. Off by default; the `surfaces` binding cycles the layers in-headset.
    debug_surface_overlay: bool = False              # seed / device-rect / device-polygon wireframes (opt-in)
    # Which basis a VOID/outdoor world's canonical frame takes its ORIGIN from (docs/specs/spaces-geometry.md
    # §4.1.3). "centres" = the mean of every vertical plane's centre; "corners" = the mean of wall-plane
    # intersections. Corners are EXACTLY invariant to scan extent (0.0000 m) and ~2.6x worse against the
    # non-rigid plane drift that actually differs between sessions (2.1 vs 0.8 cm) — and since
    # detectedPlanes is the PERSISTED Room Setup, extents only change on a re-scan, so drift dominates and
    # centres is the default. All 1-3 cm; the metre-scale fault was re-deriving the frame (§4.1.2).
    void_origin: str = "centres"                     # "centres" | "corners"
    # Geometry EVENT log (docs/backlogs/spaces-geometry.md — "Instrumentation"). Always-on and
    # CHANGE-gated: a settled room emits nothing, so this is affordable to leave on for weeks. Its whole
    # purpose is that the two field symptoms — a surface dropping out and returning uncoloured, and one
    # room's floor sitting a few inches high — are noticed DAYS later, by which time a per-capture opt-in
    # probe like --debug-registration was (correctly) off. Writes temp/geometry-YYYY-MM-DD.jsonl, kept
    # separate from conjure.log because that file is unrotated and pytest also appends to it.
    geometry_log: bool = True                        # record surface-churn / height-census events
    geometry_log_days: int = 21                      # retention: delete rotated files older than this (0 = keep all)
    # Co-location robustness (two-headset GUEST tuning). Injected into the client as window.CONJURE_REG /
    # CONJURE_CAPTURE_MS; they govern how tolerantly a guest registers its own capture against the
    # authority's shared room. See conjure/__main__.py for the terminology + per-knob meaning.
    reg_min_cov: int = 4                             # min DISTINCT reference surfaces covered to accept a lock
    reg_min_cov_frac: float = 0.3                    # min fraction of the reference covered (0..1)
    reg_size_tol: float = 0.5                        # how much LARGER (m) a detected plane may be than a reference
    reg_inlier_m: float = 0.4                        # max distance (m) a plane may sit from a same-kind reference
    reg_yaw_peaks: int = 5                           # candidate room rotations tried when solving orientation
    # Piecewise-rigid identity (docs/plans/rooms.md step 4). One rigid transform cannot reconcile a map the
    # Quest draws non-rigidly, and the unit that moves is the ROOM — so each room may be matched against the
    # reference with a small delta of its own. OFF by default and deliberately: it changes surface IDENTITY,
    # and identity is what carries a user's styling, so the downside is their data and the upside is margin.
    # Only a room's DEVIATION from the common offset is ever applied; a whole-space settle is the global
    # fit's business. Two device days put the median room-to-room disagreement at 3.2 mm — under the floor
    # below — and one session in sixteen at 78.6 mm, which is the raised-floor fault's shape.
    # Settling (docs/specs/spaces-geometry.md §4.0c). How still the HEADSET'S OWN model has to be before
    # the client will do work it cannot undo — minting a surface id, or letting one go absent. Measured as
    # the RMS the device moved its own planes since the last capture, which asks "has it stopped revising?"
    # rather than "does it agree with us?" — the second stays large when the room genuinely changed.
    # A pose pair must span a REAL interval before it says anything: during loading the capture retries
    # every ~300 ms and the device does not republish plane poses that fast, so a shorter comparison reads
    # zero and means "no new data" rather than "converged". That read opened this gate at 906 ms on
    # 2026-09-30 and cost two styled surfaces. Defaults to the capture interval.
    settle_gap_ms: int = 0                           # 0 = use capture_interval
    settle_rms: float = 0.004                        # m of per-capture self-movement counted as quiet
    settle_run: int = 3                              # consecutive quiet captures before it counts as settled
    # Fit health, read beside `settle_*` before the client does anything irreversible (§4.0c). Settling
    # asks whether the DEVICE stopped moving; these ask whether our transform actually explains the room.
    # 2026-10-08 showed the two come apart: plane movement of 0.3-2.8 mm while mints missed by 0.42 m.
    fit_min_cov: float = 0.6                         # fraction of the reference `register` must cover
    fit_max_resid: float = 0.08                      # m, mean residual over the covered planes
    # How many surfaces make a space — ONE definition for both sides of the wire (injected into the client
    # as window.CONJURE_SPACE_MIN_*). `surfaces`: an ESTABLISHED space, below which the client's load gate
    # has nothing to compare against and the server's >50% prune guard stands down; a room's structural
    # shell alone is six, and this sits two above it because a space holding exactly its shell is still
    # mid-capture. `walls`: enough verticals to pin a frame or vote on a space — at 4 of 30 the golden
    # room's frame was 180° out, at 16 it was right. Before this the answer was 3, 6, 6, 8 and 8 in five
    # places; a copy that drifts makes the client post a removal the server then refuses, or vice versa.
    space_min_surfaces: int = 8                      # stored surfaces before a space counts as established
    space_min_walls: int = 6                         # vertical planes before a capture can pin a frame / vote
    # What counts as a STRUCTURAL move, as opposed to per-capture drift (spec §8). The server applies these
    # to decide whether a posted surface rewrites the seed; the client applies the same two numbers to
    # decide whether to post at all — they used to be separate copies of 0.5 m / 20°.
    struct_move_m: float = 0.5                       # m a surface must move or resize to count as relocated
    struct_rot_deg: float = 20.0                     # degrees it must rotate to count as re-oriented
    room_refine: bool = False                        # apply per-room deltas when matching identity
    room_refine_min_spread: float = 0.02             # m of room-to-room disagreement below which nothing moves
    capture_interval: float = 2.0                    # seconds between recaptures/re-registrations
    # Render apply-gate (docs/specs/spaces-geometry.md §9.1): a locally-rendered surface is only re-laid when
    # it moves past ONE of these tolerances — otherwise sub-tolerance re-derivation is skipped so the mesh
    # doesn't rebuild (the "pop"). Bigger = calmer (fewer updates, more lag to real change); smaller = snappier.
    apply_tol_pos: float = 0.02                      # metres a surface must move to re-lay it
    apply_tol_rot_deg: float = 1.0                   # degrees it must rotate to re-lay it
    apply_tol_ext: float = 0.02                      # metres its size/opening must change to re-lay it
    inset_standoff: float = 0.02                     # m a door/window/wall-art surface sits in front of its wall
    on_surface_standoff: float = 0.02                # m an on-surface image sits in front of its host surface
    surface_weld: float = 0.002                      # m added to a surface's FILL w/h (split per side) so
    #                                                  abutting fills overlap instead of leaving a float-rounding
    #                                                  crack ("noisy static" see-through). Edges/outline stay
    #                                                  true. Injected as window.CONJURE_SURFACE_WELD; 0 disables.
    wall_seal_tol: float = 0.15                      # m: seal a wall's top→ceiling / bottom→floor when the edge
    #                                                  is already within this of the plane (docs §9.1). The Quest
    #                                                  fits walls a few mm-cm short of the ceiling → an open slit
    #                                                  once fills are solid; this snaps the shell closed. Vertical
    #                                                  only (plane/width untouched). 0 disables. Injected as
    #                                                  window.CONJURE_WALL_SEAL_TOL.
    foveation: float = 0.0                           # 0..1 fixed-foveated-rendering level, applied at runtime over
    #                                                  index.html's foveationLevel. Higher = periphery drawn at
    #                                                  lower res = less GPU (fewer dropped frames while walking)
    #                                                  at the cost of peripheral sharpness; 0 = full-res (today's
    #                                                  default). Injected as window.CONJURE_FOVEATION.
    history_cap: int = 40                            # max transcript TURNS (user/assistant entries) sent to the
    #                                                  LLM each turn; older turns are dropped from the MODEL's
    #                                                  view (still persisted + replayed to clients) to keep
    #                                                  tool-calling reliable as a session grows — context bloat
    #                                                  degrades tool use well before the window fills. 0 =
    #                                                  unlimited. Agent-server side; --history-cap / CONJURE_HISTORY_CAP.
    occlusion: str = "off"                           # real-world depth occlusion: "off" | "hands" | "hands-solid"
    #                                                  (docs/specs/occlusion.md). A depth pre-pass
    #                                                  writes real-world depth (color-write off) so virtual content is
    #                                                  hidden where a nearer real surface is — e.g. your hand covers a
    #                                                  virtual wall. off = today (virtual always over passthrough);
    #                                                  hands = tracked-hand occluders only (sharp, cheap); full =
    #                                                  environment depth (walls/furniture/people, coarse). Injected as
    #                                                  window.CONJURE_OCCLUSION.
    pose_tau: float = 0.0                            # s: pose-smoothing time constant (docs/specs/spaces-geometry.md §9.2).
    #                                                  Per-surface SLEW eases each surface toward its newly-captured
    #                                                  pose over ~3·tau instead of snapping, turning the ~2 s drift
    #                                                  STEP into a short settle. 0 (default) disables → snap as today.
    #                                                  Injected as window.CONJURE_POSE_TAU; A/B like --geo-slice-ms.
    geo_slice_ms: float = 3.0                        # per-frame budget (ms) for the time-sliced mesh-rebuild
    #                                                  pump (docs/specs/spaces-geometry.md §9): a whole-room
    #                                                  re-triangulation is spread across frames so it never
    #                                                  drops one. Injected as window.CONJURE_GEO_SLICE_MS;
    #                                                  <=0 disables slicing (rebuild all inline each frame).
    # Wall identity by plane (docs/specs/spaces-geometry.md §4.2/§4.3) — how tolerantly matchWall calls two
    # captures the SAME wall. Injected as window.CONJURE_WALL. Loosen for two headsets that scan a wall
    # differently; tighten to demand a stronger match (a wrong wall merge puts content on the wrong wall).
    wall_perp_tol: float = 0.15                      # max plane-offset gap (m) to call two walls one plane
    wall_yaw_tol_deg: float = 30.0                   # max normal-yaw difference (°) for a wall match
    wall_overlap_slop: float = 0.3                   # max along-line gap (m) between spans and still one wall
    group_surface_relay: bool = True                 # re-lay ALL real surfaces together when any crosses
    #                                                  tolerance, so wall↔floor/ceiling junctions and
    #                                                  inset↔cutout share one render epoch and don't drift
    #                                                  apart (the seam bug); off = per-surface (independent)
    # TEST override for the client's reported geolocation (--force-geo). "zero" pins you at (0,0) — a
    # convenient "somewhere else"; "/<user>/spaces/<name>" pins you at that space's stored location.
    # Empty (default) ⇒ use the real browser/headset location. See server._forced_geo.
    force_geo: str | None = None
    # TEST override (--drop-surface): the client pretends it DIDN'T capture surfaces matching this
    # semantic ("wall art") or id substring — kept in the posted seed, omitted from the local render — so
    # the missing-surface recovery (docs/specs/spaces-geometry.md §6) can be exercised with one headset.
    drop_surface: str | None = None
    # TEST override for space occupancy (--force-occupied): treat the active space as already CLAIMED by a
    # phantom AR holder, so the admission gate engages for a SINGLE headset (match the active space ⇒
    # admitted; anything else ⇒ refused). See server._occupied.
    force_occupied: bool = False
    # Asset-library embeddings (docs/specs/library.md §6). "auto" uses local SigLIP when the
    # optional torch/transformers are installed, else stays off; "fake"/"none" for tests/disable.
    embed_backend: str = "auto"
    embed_model: str = "google/siglip2-so400m-patch14-384"
    # What a director turn costs (docs/plans/local-llms.md §5a). Prompt caching is ON — it changes
    # what a request COSTS, not what the model sees, so it needs none of the behavioural testing that
    # gates tool search. Tool search is OFF: it changes what the model sees on every turn, and
    # measured worse than caching on this workload. `tool_search_always` names the tools that stay in
    # the request regardless — the ones a turn nearly always reaches for, where a search hop is a loss.
    # A director running on this machine (docs/plans/local-llms.md §6). Naming a model opts in —
    # there is no key to gate on. The URL suits Ollama; LM Studio is :1234/v1, mlx_lm.server :8080/v1.
    local_model: str = ""
    local_llm_url: str = "http://localhost:11434/v1"
    # An agent's mind running OUTSIDE this process — Claude Code via `conjure.mind_mcp` (conjure/mind.py,
    # docs/specs/agents.md §8.6). Off by default: on, it adds `External` to the roster, gated like `Local`.
    external_mind: bool = False
    prompt_cache: bool = True
    tool_search: bool = False
    tool_search_kind: str = "regex"
    tool_search_always: str = "query_world,query_space"

    # Caption backfill for assets with no label (docs/backlogs/library.md). Gemini multimodal by
    # default; "none"/"fake" to disable/test, "local" for an on-device VLM.
    caption_provider: str = "gemini"
    caption_model: str = "gemini-2.5-flash"
    caption_device: str = ""   # local captioner only; empty = mps when available, else cpu
    # The visual judge behind the pose eval harness (docs/backlogs/figures.md, slice 2): who looks at a
    # render and answers a multiple-choice question about it. "none"/"fake" to disable/test. An empty
    # model means the backend's own default, so switching provider needs one setting, not two.
    judge_provider: str = "gemini"
    judge_model: str = ""
    # Local-judge only (judge_provider=local). Empty device = MPS when available, else CPU. The floor
    # is the probability below which the local judge declines rather than answers; 0.0 = never, which
    # is the default because the real decline path is offering "none of these" as an option.
    judge_device: str = ""
    judge_floor: float = 0.0
    # Controller pointer beams (see docs/specs/dynamics.md §6): a laser from each controller,
    # shown while you're pointing/interacting (e.g. rippling a Water Picture) and hidden otherwise. The beam
    # arms when the trigger is pulled past `beam_trigger` (analog 0..1) and LINGERS for `beam_timeout`
    # seconds after the most recent pull, so a momentary release mid-interaction doesn't flicker it off.
    # Injected as window.CONJURE_BEAM_MS (ms) / CONJURE_BEAM_TRIGGER. beam_timeout=0 disables the linger
    # (beam shows only while the trigger is held past threshold); the config is the single source of truth
    # for the duration — it is never hard-coded in the client.
    beam_timeout: float = 10.0
    beam_trigger: float = 0.05
    # Control → ACTION bindings for XR interaction (client/conjure-pointers.js). Modules declare which
    # ACTIONS they use (module.json `actions`) and never name a button, so the control scheme lives here in
    # one place instead of being hard-coded across modules. Controls: trigger | grip | a | b | stickPress |
    # stickX | stickY. Injected as window.CONJURE_BINDINGS; override with CONJURE_BINDINGS as JSON.
    #   select — primary "interact with content" (e.g. rippling a Water Picture)
    #   grab   — pick up / move an object          resize — scale it by a corner handle
    #   reel   — axis: push/pull a held object along the beam
    #   yaw/pitch/bank — axes: turn a held MODEL. A control may name a hand ("left.stickY"),
    #            so one hand can hold an object while the other shapes it. Pitch and bank are
    #            VIEWER-relative (tip away from you / roll as you see it): nothing in a glTF
    #            records which way a model faces, so its own axes can't define them.
    #   mark   — the GEOMETRY MARKER (docs/backlogs/spaces-geometry.md). Press it and the client writes a
    #            full height census + registration state + the recent churn ring to the geometry log,
    #            stamped with the CONTROLLER's own height. Resting the controller on the real floor and
    #            pressing is the only ground truth the system has: nothing else can tell it that the
    #            rendered floor is four inches above the physical one.
    bindings: str = DEFAULT_BINDINGS


# Env vars this process seeded from `settings.json`, so `source_of` can tell a saved preference from a
# real environment override — they look identical once both are in `os.environ`.
_seeded: dict[str, str] = {}


def seed_preferences(config_dir: Path | None = None) -> None:
    """Load the `preferences` block of `settings.json` into the environment, **without overriding**
    anything already there.

    That single rule IS the precedence ladder of spec §2 — env > settings.json > default — expressed
    the same way `load_dotenv` already expresses it for `.env`. It also puts the machine-managed file
    BELOW the hand-authored one, which is the right way round: a value saved by `set --save` stays
    overridable by a one-off `CONJURE_FOVEATION=0`, and `--save` can never fight something you typed."""
    prefs = (load_settings(config_dir or CONFIG_DIR) or {}).get("preferences") or {}
    if not isinstance(prefs, dict):
        return
    for key, value in prefs.items():
        if value is None or tier_of(key) in ("secret", "unknown"):
            continue                                    # a secret in settings.json is never honoured
        var = env_var(key)
        if var not in os.environ:
            os.environ[var] = _seeded[var] = as_env(value)


def save_preference(key: str, value, config_dir: Path | None = None) -> Path:
    """Persist one preference to `settings.json`, in its own `preferences` block.

    Never `.env`: its one writer is the ops Keys card (`conjure/ops/keys.py`), which edits only an API key's
    own line and nothing else — preferences never go there. It is
    line-oriented text whose comments and ordering a machine editor would flatten, every value in it is
    an untyped string, and it holds every API key — so pointing a writer at it puts credentials in the
    blast radius of a bad save. JSON has the types, has a writer, and has no secrets in it."""
    if tier_of(key) == "secret":
        raise ValueError("secrets are never saved to settings.json — keep them in .env")
    path = (config_dir or CONFIG_DIR) / "settings.json"
    data = _read_settings_file(path)          # the shared file alone: a local override must not leak into it
    prefs = data.get("preferences")
    prefs = {} if not isinstance(prefs, dict) else prefs
    # Strip any secret already sitting in the block — hand-edited in, or written by an older build. This
    # file is meant to be syncable with dotfiles, so every write is a chance to get one back out of it.
    prefs = {k: v for k, v in prefs.items() if k not in SECRET_KEYS}
    data["preferences"] = prefs | {key: value}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")                  # atomic: a half-written settings.json boots on {}
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)
    return path


def get_settings() -> Settings:
    load_env()
    seed_preferences()
    return Settings(
        stt=os.environ.get("CONJURE_STT", "whisper"),
        tts=os.environ.get("CONJURE_TTS", "kokoro"),
        llm=os.environ.get("CONJURE_LLM", "claude"),
        llm_model=os.environ.get("CONJURE_LLM_MODEL", "claude-sonnet-4-6"),
        local_model=os.environ.get("CONJURE_LOCAL_MODEL", ""),
        local_llm_url=os.environ.get("CONJURE_LOCAL_LLM_URL", "http://localhost:11434/v1"),
        external_mind=os.environ.get("CONJURE_EXTERNAL_MIND", "").strip().lower() in ("1", "true", "yes", "on"),
        prompt_cache=os.environ.get("CONJURE_PROMPT_CACHE", "1").strip().lower()
                     not in ("0", "false", "no", "off"),
        tool_search=os.environ.get("CONJURE_TOOL_SEARCH", "").strip().lower() in ("1", "true", "yes", "on"),
        tool_search_kind=os.environ.get("CONJURE_TOOL_SEARCH_KIND", "regex"),
        tool_search_always=os.environ.get("CONJURE_TOOL_SEARCH_ALWAYS", "query_world,query_space"),
        image_provider=os.environ.get("CONJURE_IMAGE_PROVIDER", "gemini"),
        image_model=os.environ.get("CONJURE_IMAGE_MODEL", "gemini-2.5-flash-image"),
        # Skyboxes wrap the whole view, so they use a higher-res model (Nano Banana Pro @ 4K).
        skybox_model=os.environ.get("CONJURE_SKYBOX_MODEL", "gemini-3-pro-image"),
        skybox_size=os.environ.get("CONJURE_SKYBOX_SIZE", "4K"),
        # Default: an `assets/polypizza` folder beside the checkout, where Daniel keeps his collection.
        poly_pizza_dir=os.environ.get("CONJURE_POLY_PIZZA_DIR", str(ROOT.parent / "assets" / "polypizza")),
        anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY") or None,
        poly_pizza_api_key=os.environ.get("POLY_PIZZA_API_KEY") or None,
        openai_api_key=os.environ.get("OPENAI_API_KEY") or None,
        google_api_key=os.environ.get("GOOGLE_API_KEY") or None,
        host=os.environ.get("CONJURE_HOST", "0.0.0.0"),
        port=int(os.environ.get("CONJURE_PORT", "8080")),
        world_url=os.environ.get("CONJURE_URL", "http://localhost:8080"),
        agent_url=os.environ.get("CONJURE_AGENT_URL", "http://localhost:8770"),
        voice_url=os.environ.get("CONJURE_VOICE_URL", "http://localhost:8771"),
        voice_activation=(os.environ.get("CONJURE_VOICE_ACTIVATION", "ptt").strip().lower() or "ptt"),
        gemini_model=os.environ.get("CONJURE_GEMINI_MODEL", "gemini-2.5-flash"),
        openai_director_model=os.environ.get("CONJURE_OPENAI_DIRECTOR_MODEL", "gpt-4.1"),
        openai_image_model=os.environ.get("CONJURE_OPENAI_IMAGE_MODEL", "gpt-image-1"),
        xai_api_key=os.environ.get("XAI_API_KEY") or None,
        xai_director_model=os.environ.get("CONJURE_XAI_DIRECTOR_MODEL", "grok-4"),
        xai_image_model=os.environ.get("CONJURE_XAI_IMAGE_MODEL", "grok-imagine-image-2.0"),
        xai_tts_voice=(os.environ.get("CONJURE_XAI_TTS_VOICE", "eve").strip().lower() or "eve"),
        debug_log=os.environ.get("CONJURE_DEBUG_LOG", "1").strip().lower() not in ("0", "false", "no", "off"),
        debug_registration=os.environ.get("CONJURE_DEBUG_REGISTRATION", "").strip().lower() in ("1", "true", "yes", "on"),
        debug_jitter=os.environ.get("CONJURE_DEBUG_JITTER", "").strip().lower() in ("1", "true", "yes", "on"),
        debug_surface_overlay=os.environ.get("CONJURE_DEBUG_SURFACE_OVERLAY", "").strip().lower()
        in ("1", "true", "yes", "on"),
        void_origin=(os.environ.get("CONJURE_VOID_ORIGIN", "centres").strip().lower() or "centres"),
        geometry_log=os.environ.get("CONJURE_GEOMETRY_LOG", "1").strip().lower() not in ("0", "false", "no", "off"),
        geometry_log_days=int(os.environ.get("CONJURE_GEOMETRY_LOG_DAYS", "21") or 21),
        reg_min_cov=int(os.environ.get("CONJURE_REG_MIN_COV", "4")),
        reg_min_cov_frac=float(os.environ.get("CONJURE_REG_MIN_COV_FRAC", "0.3")),
        reg_size_tol=float(os.environ.get("CONJURE_REG_SIZE_TOL", "0.5")),
        reg_inlier_m=float(os.environ.get("CONJURE_REG_INLIER_M", "0.4")),
        reg_yaw_peaks=int(os.environ.get("CONJURE_REG_YAW_PEAKS", "5")),
        fit_min_cov=float(os.environ.get("CONJURE_FIT_MIN_COV", "0.6")),
        fit_max_resid=float(os.environ.get("CONJURE_FIT_MAX_RESID", "0.08")),
        space_min_surfaces=int(os.environ.get("CONJURE_SPACE_MIN_SURFACES", "8")),
        space_min_walls=int(os.environ.get("CONJURE_SPACE_MIN_WALLS", "6")),
        struct_move_m=float(os.environ.get("CONJURE_STRUCT_MOVE_M", "0.5")),
        struct_rot_deg=float(os.environ.get("CONJURE_STRUCT_ROT_DEG", "20")),
        settle_gap_ms=int(os.environ.get("CONJURE_SETTLE_GAP_MS", "0")),
        settle_rms=float(os.environ.get("CONJURE_SETTLE_RMS", "0.004")),
        settle_run=int(os.environ.get("CONJURE_SETTLE_RUN", "3")),
        room_refine=os.environ.get("CONJURE_ROOM_REFINE", "0").strip().lower() not in ("0", "false", "no", "off", ""),
        room_refine_min_spread=float(os.environ.get("CONJURE_ROOM_REFINE_MIN_SPREAD", "0.02")),
        capture_interval=float(os.environ.get("CONJURE_CAPTURE_INTERVAL", "2.0")),
        apply_tol_pos=float(os.environ.get("CONJURE_APPLY_TOL_POS", "0.02")),
        apply_tol_rot_deg=float(os.environ.get("CONJURE_APPLY_TOL_ROT_DEG", "1.0")),
        apply_tol_ext=float(os.environ.get("CONJURE_APPLY_TOL_EXT", "0.02")),
        inset_standoff=float(os.environ.get("CONJURE_INSET_STANDOFF", "0.02")),
        foveation=float(os.environ.get("CONJURE_FOVEATION", "0.0")),
        occlusion=(os.environ.get("CONJURE_OCCLUSION", "off").strip().lower() or "off"),
        history_cap=int(os.environ.get("CONJURE_HISTORY_CAP", "40")),
        pose_tau=float(os.environ.get("CONJURE_POSE_TAU", "0.0")),
        geo_slice_ms=float(os.environ.get("CONJURE_GEO_SLICE_MS", "3.0")),
        on_surface_standoff=float(os.environ.get("CONJURE_ON_SURFACE_STANDOFF", "0.02")),
        surface_weld=float(os.environ.get("CONJURE_SURFACE_WELD", "0.002")),
        wall_seal_tol=float(os.environ.get("CONJURE_WALL_SEAL_TOL", "0.15")),
        wall_perp_tol=float(os.environ.get("CONJURE_WALL_PERP_TOL", "0.15")),
        wall_yaw_tol_deg=float(os.environ.get("CONJURE_WALL_YAW_TOL_DEG", "30.0")),
        wall_overlap_slop=float(os.environ.get("CONJURE_WALL_OVERLAP_SLOP", "0.3")),
        group_surface_relay=(os.environ.get("CONJURE_GROUP_SURFACE_RELAY", "1") != "0"),
        force_geo=(os.environ.get("CONJURE_FORCE_GEO", "").strip() or None),
        drop_surface=(os.environ.get("CONJURE_DROP_SURFACE", "").strip() or None),
        force_occupied=os.environ.get("CONJURE_FORCE_OCCUPIED", "").strip().lower() in ("1", "true", "yes", "on"),
        embed_backend=os.environ.get("CONJURE_EMBED_BACKEND", "auto"),
        embed_model=os.environ.get("CONJURE_EMBED_MODEL", "google/siglip2-so400m-patch14-384"),
        caption_provider=os.environ.get("CONJURE_CAPTION_PROVIDER", "gemini"),
        caption_model=os.environ.get("CONJURE_CAPTION_MODEL", "gemini-2.5-flash"),
        caption_device=os.environ.get("CONJURE_CAPTION_DEVICE", ""),
        judge_provider=os.environ.get("CONJURE_JUDGE_PROVIDER", "gemini"),
        judge_model=os.environ.get("CONJURE_JUDGE_MODEL", ""),
        judge_device=os.environ.get("CONJURE_JUDGE_DEVICE", ""),
        judge_floor=float(os.environ.get("CONJURE_JUDGE_FLOOR", "0") or 0),
        beam_timeout=float(os.environ.get("CONJURE_BEAM_TIMEOUT", "10.0")),
        beam_trigger=float(os.environ.get("CONJURE_BEAM_TRIGGER", "0.05")),
        bindings=os.environ.get("CONJURE_BINDINGS", DEFAULT_BINDINGS),
    )


def _aliases_for(spec: Optional[str], configured: list[str]) -> list[str]:
    """The alias set to match on.

    `spec` may name **several** words, comma-separated (`--wake-word hey,hay,hei`) — the flag looked like
    it took a list and instead matched the literal string "hey,hay,hei", which is the silent-wrong kind
    of failure. Nothing, or a single word already in `configured`, expands to the whole configured list;
    anything else is taken literally, so `--wake-word banana` means banana and nothing else."""
    if not spec or not spec.strip():
        return list(configured)
    words = _clean_words(spec.split(","), ())
    if len(words) == 1 and words[0] in configured:
        return list(configured)
    return words


def wake_aliases(word: Optional[str] = None) -> list[str]:
    """Aliases for the SHELL wake word (the command escape)."""
    return _aliases_for(word, WAKE_WORDS)


def voice_wake_aliases(word: Optional[str] = None) -> list[str]:
    """Aliases for the VOICE mic gate. Deliberately a separate list from `wake_aliases`: the gate strips
    its word before the shell ever sees the line, so any overlap makes shell commands unreachable by
    voice (`DEFAULT_VOICE_WAKE_WORDS`)."""
    return _aliases_for(word, VOICE_WAKE_WORDS)


# --------------------------------------------------------------------------- runtime settings (`set`)
#
# What the shell may change while the app runs, and what it must refuse. Three tiers, because a `set`
# that pretends every knob behaves alike is a `set` that lies:
#
#   live    — read per turn / per request. Effective immediately.
#   client  — baked into index.html when a headset loads (`server._page`). Stored now, applied on the
#             next load; a live push over the world WS is a later job.
#   boot    — read once while wiring up processes, ports, roots and model loads. REFUSED, by name and
#             with the reason, rather than silently accepted and ignored.
#
# Secrets are in none of them: never settable, never printed. `.env` keeps them, and `settings.json` —
# which `--save` writes and which people sync with their dotfiles — must never carry one.
SECRET_KEYS = frozenset({
    "anthropic_api_key", "poly_pizza_api_key", "openai_api_key", "google_api_key", "xai_api_key",
})

# key → (tier, one line of what it does). Anything absent is `boot`.
SETTABLE: dict[str, tuple[str, str]] = {
    # -- live: the next turn sees it
    "llm_model":             ("live", "Claude model the director runs on"),
    "local_model":           ("live", "a local director's model name (empty = no local director)"),
    "local_llm_url":         ("live", "local OpenAI-compatible endpoint"),
    "prompt_cache":          ("live", "cache the tools+system prefix across hops (on by default)"),
    "tool_search":           ("live", "defer tool schemas and let Claude search for them"),
    "tool_search_kind":      ("live", "tool search implementation: regex | bm25"),
    "tool_search_always":    ("live", "tools that stay loaded when tool_search is on"),
    "gemini_model":          ("live", "Gemini director model"),
    "openai_director_model": ("live", "OpenAI director model"),
    "xai_director_model":    ("live", "Grok director model"),
    "image_provider":        ("live", "who generates images"),
    "image_model":           ("live", "image generation model"),
    "openai_image_model":    ("live", "OpenAI image model"),
    "xai_image_model":       ("live", "Grok image model"),
    "skybox_model":          ("live", "skybox generation model (higher-res than images)"),
    "skybox_size":           ("live", "skybox resolution, e.g. 4K"),
    "caption_provider":      ("live", "who writes labels for unlabelled assets"),
    "caption_model":         ("live", "caption model"),
    "caption_device":        ("live", "local captioner device (empty = mps if available, else cpu)"),
    "judge_provider":        ("live", "who judges pose renders in the eval harness"),
    "judge_model":           ("live", "judge model (empty = the provider's default)"),
    "judge_device":          ("live", "local judge device (empty = mps if available, else cpu)"),
    "judge_floor":           ("live", "local judge declines below this confidence (0 = never)"),
    "history_cap":           ("live", "transcript turns sent to the LLM each turn (0 = no limit)"),
    "geometry_log_days":     ("live", "days of geometry logs to keep (0 = keep all)"),
    "on_surface_standoff":   ("live", "metres an on-surface image floats off its host"),
    "force_occupied":        ("live", "TEST: treat the active space as already claimed"),
    # -- client: stored now, applied when the headset next loads
    "foveation":             ("client", "0..1 peripheral render reduction; higher = cheaper, blurrier edges"),
    "occlusion":             ("client", "real-world depth occlusion: off | hands | hands-solid"),
    "voice_activation":      ("client", "headset mic: ptt (hold `talk`) | open (always on in AR; talking over a reply interrupts) | off"),
    "pose_tau":              ("client", "seconds of pose smoothing; 0 snaps"),
    "geo_slice_ms":          ("client", "per-frame budget for mesh rebuilds"),
    "capture_interval":      ("client", "seconds between room recaptures"),
    "apply_tol_pos":         ("client", "metres a surface must move before it is re-laid"),
    "apply_tol_rot_deg":     ("client", "degrees it must rotate before it is re-laid"),
    "apply_tol_ext":         ("client", "metres its size must change before it is re-laid"),
    "inset_standoff":        ("client", "metres a door/window sits in front of its wall"),
    "surface_weld":          ("client", "metres of overlap between abutting surfaces (0 disables)"),
    "wall_seal_tol":         ("client", "metres of gap to seal between a wall and the ceiling/floor"),
    "wall_perp_tol":         ("client", "metres of plane offset still counted as one wall"),
    "wall_yaw_tol_deg":      ("client", "degrees of normal difference still counted as one wall"),
    "wall_overlap_slop":     ("client", "metres of along-line gap still counted as one wall"),
    "group_surface_relay":   ("client", "re-lay all real surfaces together, so junctions stay sealed"),
    "reg_min_cov":           ("client", "distinct reference surfaces a guest must cover to lock on"),
    "reg_min_cov_frac":      ("client", "fraction of the reference a guest must cover"),
    "reg_size_tol":          ("client", "metres a detected plane may exceed its reference"),
    "reg_inlier_m":          ("client", "metres a plane may sit from a same-kind reference"),
    "reg_yaw_peaks":         ("client", "candidate room rotations tried when solving orientation"),
    "fit_min_cov":           ("client", "fraction of the reference register must cover before a mint or prune"),
    "fit_max_resid":         ("client", "m of mean fit residual above which identity work waits"),
    "space_min_surfaces":    ("client", "stored surfaces before a space counts as established (load gate, prune guard)"),
    "space_min_walls":       ("client", "vertical planes before a capture can pin a frame or vote on a space"),
    "struct_move_m":         ("client", "m a surface must move or resize to count as a structural change"),
    "struct_rot_deg":        ("client", "degrees a surface must rotate to count as a structural change"),
    "settle_gap_ms":         ("client", "ms a pose pair must span to count; 0 = the capture interval"),
    "settle_rms":            ("client", "m of per-capture self-movement below which the device model counts as quiet"),
    "settle_run":            ("client", "consecutive quiet captures before the model counts as settled"),
    "room_refine":           ("client", "match identity with a per-room delta (piecewise-rigid); OFF by default"),
    "room_refine_min_spread": ("client", "m of room-to-room disagreement below which no room is moved"),
    "beam_timeout":          ("client", "seconds a controller beam lingers after the trigger"),
    "beam_trigger":          ("client", "0..1 trigger pull that arms the beam"),
    "void_origin":           ("client", "origin basis for an outdoor world: centres | corners"),
    "debug_log":             ("client", "append client diagnostics to the dev log"),
    "debug_registration":    ("client", "co-location registration HUD"),
    "debug_jitter":          ("client", "frame-pacing probes"),
    "debug_surface_overlay": ("client", "seed / device-rect / polygon wireframes"),
    "geometry_log":          ("client", "record surface-churn and height-census events"),
    "force_geo":             ("client", "TEST: pin the reported geolocation"),
    "drop_surface":          ("client", "TEST: pretend a surface was never captured"),
}

# Where a value is bounded, say so — a rejected value beats a silently wrong one, and it is the only
# check standing between a typo and a knob nobody remembers changing.
LIMITS: dict[str, tuple[float, float]] = {
    "foveation": (0.0, 1.0), "beam_trigger": (0.0, 1.0), "reg_min_cov_frac": (0.0, 1.0),
    "pose_tau": (0.0, 10.0), "geo_slice_ms": (0.0, 16.0), "capture_interval": (0.1, 60.0),
    "history_cap": (0, 10_000), "geometry_log_days": (0, 3650), "reg_min_cov": (0, 100),
    "reg_yaw_peaks": (1, 64), "beam_timeout": (0.0, 600.0), "room_refine_min_spread": (0.0, 1.0), "settle_rms": (0.0, 1.0), "fit_min_cov": (0.0, 1.0), "fit_max_resid": (0.0, 2.0), "settle_run": (1, 60),
    "space_min_surfaces": (1, 1000), "space_min_walls": (1, 1000), "struct_move_m": (0.0, 10.0), "struct_rot_deg": (0.0, 180.0),
}
CHOICES: dict[str, tuple[str, ...]] = {
    "occlusion": ("off", "hands", "hands-solid"),
    "voice_activation": ("ptt", "open", "off"),
    "void_origin": ("centres", "corners"),
}
# The six env names that don't follow `CONJURE_<FIELD>`. All are secrets or boot-tier, so none is
# settable — they are here so `set <key>` still REPORTS the right variable when it refuses.
_ENV_ALIASES = {"anthropic_api_key": "ANTHROPIC_API_KEY", "poly_pizza_api_key": "POLY_PIZZA_API_KEY",
                "openai_api_key": "OPENAI_API_KEY", "google_api_key": "GOOGLE_API_KEY",
                "xai_api_key": "XAI_API_KEY", "world_url": "CONJURE_URL"}


def env_var(key: str) -> str:
    """The environment variable a settings key reads from."""
    return _ENV_ALIASES.get(key) or "CONJURE_" + key.upper()


def tier_of(key: str) -> str:
    """`live` | `client` | `boot` | `secret` | `unknown`."""
    if key in SECRET_KEYS:
        return "secret"
    if key in SETTABLE:
        return SETTABLE[key][0]
    return "boot" if key in {f.name for f in dataclasses.fields(Settings)} else "unknown"


def parse_value(key: str, raw: str):
    """A typed value for `key` from what someone typed, or ValueError naming what would have been ok.

    The type comes from the `Settings` field itself, so the table can never drift from the dataclass."""
    field = next((f for f in dataclasses.fields(Settings) if f.name == key), None)
    if field is None:
        raise ValueError(f"no setting {key!r}")
    raw = (raw or "").strip()
    kind = str(field.type)
    if key in CHOICES:
        if raw.lower() not in CHOICES[key]:
            raise ValueError(f"{key} must be one of: {', '.join(CHOICES[key])}")
        return raw.lower()
    if "bool" in kind:
        if raw.lower() in ("1", "true", "yes", "on"):
            return True
        if raw.lower() in ("0", "false", "no", "off"):
            return False
        raise ValueError(f"{key} is on/off — say true or false")
    if "int" in kind or "float" in kind:
        try:
            value = int(raw) if "int" in kind and "float" not in kind else float(raw)
        except ValueError:
            raise ValueError(f"{key} is a number") from None
        lo, hi = LIMITS.get(key, (None, None))
        if lo is not None and not (lo <= value <= hi):
            raise ValueError(f"{key} must be between {lo} and {hi} — {value} is outside it")
        return value
    return raw


def as_env(value) -> str:
    """A parsed value written the way its env var would carry it."""
    return ("1" if value else "0") if isinstance(value, bool) else str(value)


def apply_override(key: str, value) -> None:
    """Put `value` in the environment, where every reader of this setting looks.

    Both reader styles are covered by this one write: modules that call `get_settings()` per use see it
    immediately, and modules holding a snapshot see it once they rebuild — which is why the caller
    rebinds its own `settings` right after. `Settings` is frozen, so a snapshot is REPLACED, never
    mutated (`dataclasses.replace`, as `agent_server` already does for --history-cap)."""
    os.environ[env_var(key)] = as_env(value)


def clear_override(key: str) -> None:
    """Drop a run-time override so the key falls back to `settings.json`, then to its default."""
    var = env_var(key)
    os.environ.pop(var, None)
    if var in _seeded:                                   # a saved preference is the rung below, not gone
        os.environ[var] = _seeded[var]


def source_of(key: str) -> str:
    """Where the value in force came from: `env` | `settings.json` | `default`.

    A saved preference is seeded INTO the environment, so the two are indistinguishable by then — hence
    `_seeded`, which remembers what this process put there and what it put."""
    var = env_var(key)
    if var not in os.environ:
        return "default"
    return "settings.json" if _seeded.get(var) == os.environ[var] else "env"
