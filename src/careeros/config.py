from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

CONFIG_FILES = ("targets", "categories", "companies", "qa", "pipeline")
ATS_WITH_SLUG = ("greenhouse", "lever", "ashby", "handshake", "simplify")  # adapters that fetch by board slug (custom uses url)
# Nested keys the code reads as mappings; a list or scalar there is a config typo -> ConfigError.
MAPPING_KEYS = {
    "pipeline": ("paths", "outreach", "credentials", "match"),
    "targets": ("candidate", "location", "seniority", "categories", "volume", "safety", "thresholds", "goal"),
    "companies": ("blocklist", "prestige_scoring", "prestige_tiers", "company_caps"),
}
# targets.yaml `volume` keys read by careeros.company_policy: key -> (default, minimum).
VOLUME_INTS = {
    "max_per_company_per_90_days": (2, 1),
    "same_company_cooldown_days": (30, 0),
    "deadline_cluster_days": (7, 0),
}
COMPANY_CAP_KEYS = ("max", "window_days", "cooldown_days", "aliases")

_SUFFIX_RE = re.compile(
    r"\b(inc|llc|ltd|corp|corporation|co|plc|lp|l\.p\.|limited|holdings|group|technologies)\b\.?",
    re.I,
)
_NON_ALNUM = re.compile(r"[^a-z0-9 ]+")


# Package checkout root (src/careeros/config.py -> repo). Holds examples/ for `careeros init`.
PKG_ROOT = Path(__file__).resolve().parents[2]
PERSONAL_DIRS = ("config", "profile")


class ConfigError(ValueError):
    """A config/ or profile/ YAML file is malformed or unusable. Fail closed: never run on an empty config."""


class SetupError(FileNotFoundError):
    """config/ or profile/ is missing: the candidate has not run `careeros init` yet."""


def _is_root(p: Path) -> bool:
    return (p / "config" / "pipeline.yaml").exists() or (p / "examples" / "config" / "pipeline.yaml").exists()


def find_repo_root(start: Path | None = None) -> Path:
    """CAREEROS_ROOT, else the nearest ancestor with config/ (or examples/config/ before init), else the checkout."""
    env = os.environ.get("CAREEROS_ROOT")
    if env:
        return Path(env).resolve()
    here = (start or Path.cwd()).resolve()
    for p in (here, *here.parents):
        if _is_root(p):
            return p
    if _is_root(PKG_ROOT):
        return PKG_ROOT
    raise FileNotFoundError("repo root not found (no config/pipeline.yaml or examples/config/pipeline.yaml upwards)")


def require_setup(root: Path) -> None:
    """Raise SetupError naming what is missing when config/ or profile/ does not exist under `root`."""
    missing = [d for d in PERSONAL_DIRS if not (root / d).is_dir()]
    if missing:
        raise SetupError(
            f"{' and '.join(d + '/' for d in missing)} missing under {root}. "
            "Run `careeros init` (copies examples/) or `careeros init --link <your-private-dir>`."
        )


def normalize_company(name: str) -> str:
    s = name.lower().replace("&", " and ")
    s = _SUFFIX_RE.sub(" ", s)
    s = _NON_ALNUM.sub(" ", s)
    return " ".join(s.split())


# libyaml's C parser when installed: same SafeLoader rules, ~10x faster; config is re-read on every load.
_YamlLoader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as f:
            data = yaml.load(f, Loader=_YamlLoader)
    except yaml.YAMLError as e:
        raise ConfigError(f"could not parse {path}: {str(e).splitlines()[0]}; fix the YAML and re-run") from None
    return data if isinstance(data, dict) else {"_items": data} if data else {}


URL_PATH_KEYS = {"apply_cdp"}  # paths.* keys holding URLs: kept as strings, never root-joined


@dataclass
class Settings:
    root: Path
    targets: dict[str, Any] = field(default_factory=dict)
    categories: dict[str, Any] = field(default_factory=dict)
    companies: dict[str, Any] = field(default_factory=dict)
    qa: dict[str, Any] = field(default_factory=dict)
    pipeline: dict[str, Any] = field(default_factory=dict)
    profile: dict[str, Any] = field(default_factory=dict)
    standard_answers: dict[str, Any] = field(default_factory=dict)
    paths: dict[str, Path | str] = field(default_factory=dict)

    @classmethod
    def load(cls, root: Path | None = None) -> "Settings":
        root = (root or find_repo_root()).resolve()
        require_setup(root)
        cfg = {name: _load_yaml(root / "config" / f"{name}.yaml") for name in CONFIG_FILES}
        _check_shapes(cfg)
        s = cls(root=root, **cfg)
        raw_paths = s.pipeline.get("paths", {}) or {}
        for key, val in raw_paths.items():
            if isinstance(val, str) and key in URL_PATH_KEYS:  # a CDP address (http://127.0.0.1:9333), not a file
                s.paths[key] = val
            elif isinstance(val, str):
                try:
                    p = Path(val).expanduser()
                except RuntimeError as e:  # ~unknownuser/...: a field error, not a crash
                    raise ConfigError(f"config/pipeline.yaml: paths.{key} could not expand "
                                      f"{val!r} (unknown user?): {e}") from None
                s.paths[key] = p if p.is_absolute() else (root / p).resolve()
        tracker = raw_paths.get("tracker_xlsx")  # null/absent = the default below
        if tracker is not None and (not isinstance(tracker, str) or not tracker.strip()
                                    or Path(s.paths["tracker_xlsx"]).is_dir()):
            raise ConfigError("config/pipeline.yaml: paths.tracker_xlsx must be a file path like "
                              f"data/JobTracker.xlsx, got {raw_paths['tracker_xlsx']!r}")
        s.paths.setdefault("jobs_dir", root / "data" / "jobs")
        s.paths.setdefault("seen_file", root / "data" / "seen.json")
        s.paths.setdefault("tracker_xlsx", root / "data" / "JobTracker.xlsx")
        s.paths.setdefault("profile", root / "profile" / "master.yaml")
        s.paths.setdefault("standard_answers", root / "profile" / "standard_answers.yaml")
        s.profile = _load_yaml(s.paths["profile"])
        s.standard_answers = _load_yaml(s.paths["standard_answers"])
        return s

    # --- companies helpers -------------------------------------------------

    @property
    def boards(self) -> list[dict[str, Any]]:
        return list(self.companies.get("boards") or [])

    @property
    def prestige_tiers(self) -> dict[str, list[str]]:
        return {k: list(v or []) for k, v in (self.companies.get("prestige_tiers") or {}).items()}

    def merged_dream_list(self) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()

        def add(name: str) -> None:
            key = normalize_company(name)
            if key and key not in seen:
                seen.add(key)
                out.append(name)

        for n in self.companies.get("dream_list") or []:
            add(str(n))
        auto = (self.companies.get("prestige_scoring") or {}).get("auto_dream") or []
        tiers = self.prestige_tiers
        for tier in auto:
            for n in tiers.get(tier, []):
                add(str(n))
        return out

    def is_dream(self, company: str) -> bool:
        key = normalize_company(company)
        return any(_fuzzy_eq(key, normalize_company(d)) for d in self.merged_dream_list())

    def prestige_tier(self, company: str) -> str | None:
        key = normalize_company(company)
        if not key:
            return None
        for tier, names in self.prestige_tiers.items():
            for n in names:
                if _fuzzy_eq(key, normalize_company(str(n))):
                    return tier
        return None

    def prestige_bonus(self, company: str) -> int:
        tier = self.prestige_tier(company)
        if tier is None:
            return 0
        bonus = (self.companies.get("prestige_scoring") or {}).get("bonus") or {}
        return int(bonus.get(tier, 0))

    def is_blocklisted(self, company: str) -> bool:
        key = normalize_company(company)
        if not key:
            return False
        bl = self.companies.get("blocklist") or {}
        for n in bl.get("companies") or []:
            if _fuzzy_eq(key, normalize_company(str(n))):
                return True
        for pat in bl.get("name_patterns") or []:
            p = normalize_company(str(pat))
            if p and p in key:
                return True
        return False

    # --- categories / targets helpers ------------------------------------

    def active_categories(self) -> dict[str, dict[str, Any]]:
        excluded = set((self.targets.get("categories") or {}).get("excluded") or [])
        return {
            k: v
            for k, v in self.categories.items()
            if isinstance(v, dict) and not v.get("excluded") and k not in excluded
        }

    def title_keywords(self) -> dict[str, list[str]]:
        return {k: [str(w).lower() for w in v.get("title_keywords") or []] for k, v in self.active_categories().items()}

    def excluded_title_keywords(self) -> list[str]:
        out: list[str] = []
        for k, v in self.categories.items():
            if isinstance(v, dict) and v.get("excluded"):
                out.extend(str(w).lower() for w in v.get("title_keywords") or [])
        return out

    def seniority_exclude_keywords(self) -> list[str]:
        return [str(w).lower() for w in (self.targets.get("seniority") or {}).get("exclude_title_keywords") or []]

    def blocked_countries(self) -> list[str]:
        return [str(c).upper() for c in (self.targets.get("location") or {}).get("blocked_countries") or []]

    def country_aliases(self) -> dict[str, list[str]]:
        """`targets.yaml: location.country_aliases` ({CODE: [words]}), codes upper-cased, words lower-cased."""
        raw = (self.targets.get("location") or {}).get("country_aliases") or {}
        if not isinstance(raw, dict):
            return {}
        return {str(k).upper(): [str(w).lower() for w in (v or [])] for k, v in raw.items()}

    @property
    def lifecycle_statuses(self) -> list[str]:
        from careeros.models import STATUSES

        return list(STATUSES)


def _check_shapes(cfg: dict[str, dict[str, Any]]) -> None:
    for name, data in cfg.items():
        if "_items" in data:
            raise ConfigError(f"config/{name}.yaml: top level must be a mapping (key: value), got a list")
        for key in MAPPING_KEYS.get(name, ()):
            if data.get(key) is not None and not isinstance(data[key], dict):
                raise ConfigError(f"config/{name}.yaml: {key} must be a mapping, got {type(data[key]).__name__}")
    _check_volume(cfg.get("targets", {}).get("volume"))
    _check_match(cfg.get("pipeline", {}).get("match"), cfg.get("targets", {}).get("thresholds"))
    _check_safety(cfg.get("targets", {}).get("safety"))
    _check_goal(cfg.get("targets", {}).get("goal"))
    _check_company_caps(cfg.get("companies", {}).get("company_caps"))
    from types import SimpleNamespace

    from careeros.yield_model import priors

    priors(SimpleNamespace(pipeline=cfg.get("pipeline") or {}))  # pipeline.yaml: yield_priors shape
    rs = cfg.get("companies", {}).get("referral_strength")
    if rs is not None and not (isinstance(rs, dict) and all(isinstance(k, str) and k.strip() and v in ("weak", "normal", "strong")
                                                             for k, v in rs.items())):
        raise ConfigError(f"config/companies.yaml: referral_strength must map company -> weak|normal|strong, got {rs!r}")
    boards = cfg.get("companies", {}).get("boards")
    if boards is not None:
        if not isinstance(boards, list):
            raise ConfigError(f"config/companies.yaml: boards must be a list of {{company, ats, slug}}, got {type(boards).__name__}")
        for i, b in enumerate(boards):
            if not isinstance(b, dict):
                raise ConfigError(f"config/companies.yaml: boards[{i}] must be a mapping, got {type(b).__name__}")
            if not b.get("company") or not b.get("ats"):
                raise ConfigError(f"config/companies.yaml: boards[{i}] needs company and ats")
            ats = str(b["ats"]).lower()
            if ats in ATS_WITH_SLUG and not str(b.get("slug") or "").strip():
                raise ConfigError(f"config/companies.yaml: boards[{i}] ({ats}) needs a slug")


def _whole(v: Any, minimum: int) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= minimum


def _check_match(match: Any, thresholds: Any) -> None:
    syn = (match or {}).get("synonyms")
    if syn is not None:
        if not isinstance(syn, dict):
            raise ConfigError(f"config/pipeline.yaml: match.synonyms must be a mapping, got {type(syn).__name__}")
        for k, v in syn.items():
            if v is not None and not (isinstance(v, list) and all(isinstance(x, str) for x in v)):
                raise ConfigError(f"config/pipeline.yaml: match.synonyms.{k} must be a list of strings, got {v!r}")
    imp = (match or {}).get("implies")
    if imp is not None:
        if not isinstance(imp, dict):
            raise ConfigError(f"config/pipeline.yaml: match.implies must be a mapping, got {type(imp).__name__}")
        for k, v in imp.items():
            if v is not None and not (isinstance(v, list) and all(isinstance(x, str) for x in v)):
                raise ConfigError(f"config/pipeline.yaml: match.implies.{k} must be a list of strings, got {v!r}")
    for key in ("min_match", "min_tweak_gain"):
        mm = (thresholds or {}).get(key)
        if mm is not None and not (_whole(mm, 0) and mm <= 100):
            raise ConfigError(f"config/targets.yaml: thresholds.{key} must be a whole number 0-100, got {mm!r}")


def _check_volume(volume: Any) -> None:
    if volume is None:
        return
    if not isinstance(volume, dict):
        raise ConfigError(f"config/targets.yaml: volume must be a mapping, got {type(volume).__name__}")
    for key, (_, minimum) in VOLUME_INTS.items():
        if key in volume and not _whole(volume[key], minimum):
            raise ConfigError(f"config/targets.yaml: volume.{key} must be a whole number >= {minimum}, "
                              f"got {volume[key]!r}")


def _check_goal(goal: Any) -> None:
    """targets.yaml `goal: {pay_bar, minutes_per_week, locations, flex_for_prestige}` (yield model). pay_bar may be
    null (not chosen yet)."""
    if goal is None:
        return
    if not isinstance(goal, dict):
        raise ConfigError(f"config/targets.yaml: goal must be a mapping, got {type(goal).__name__}")
    g = "config/targets.yaml: goal."
    if goal.get("pay_bar") is not None and not _whole(goal["pay_bar"], 0):
        raise ConfigError(f"{g}pay_bar must be a whole number >= 0 (USD base) or null, got {goal['pay_bar']!r}")
    if "minutes_per_week" in goal and not _whole(goal["minutes_per_week"], 1):
        raise ConfigError(f"{g}minutes_per_week must be a whole number >= 1, got {goal['minutes_per_week']!r}")
    loc = goal.get("locations")
    if "locations" in goal and not (isinstance(loc, list) and all(isinstance(x, str) and x.strip() for x in loc)):
        raise ConfigError(f"{g}locations must be a list of place names, got {loc!r}")
    if "flex_for_prestige" in goal and not isinstance(goal["flex_for_prestige"], bool):
        raise ConfigError(f"{g}flex_for_prestige must be true or false, got {goal['flex_for_prestige']!r}")


def _check_safety(safety: Any) -> None:
    """targets.yaml `safety.pause_auto_submit` (read by careeros.safety.scam.auto_submit_allowed). The rest of
    `safety` is checked by the code that reads it (ghost_settings, apply_levels)."""
    if not isinstance(safety, dict) or "pause_auto_submit" not in safety:
        return
    if not isinstance(safety["pause_auto_submit"], bool):
        raise ConfigError("config/targets.yaml: safety.pause_auto_submit must be true or false, "
                          f"got {safety['pause_auto_submit']!r}")


def _check_company_caps(caps: Any) -> None:
    """companies.yaml `company_caps: {<Company>: {max: 3, window_days: 30, aliases: [..]}}`."""
    if caps is None:
        return
    where = "config/companies.yaml: company_caps"
    if not isinstance(caps, dict):
        raise ConfigError(f"{where} must be a mapping of company -> {{max, window_days}}, got {type(caps).__name__}")
    for name, cap in caps.items():
        if not isinstance(cap, dict):
            raise ConfigError(f"{where}.{name} must be a mapping like {{max: 3, window_days: 30}}, "
                              f"got {type(cap).__name__}")
        for k in cap:
            if k not in COMPANY_CAP_KEYS:
                raise ConfigError(f"{where}.{name}: unknown key {k!r}; valid: {', '.join(COMPANY_CAP_KEYS)}")
        if "max" in cap and not _whole(cap["max"], 1):
            raise ConfigError(f"{where}.{name}.max must be a whole number >= 1, got {cap['max']!r}")
        if "window_days" in cap and not _whole(cap["window_days"], 1):
            raise ConfigError(f"{where}.{name}.window_days must be a whole number >= 1, got {cap['window_days']!r}")
        if "cooldown_days" in cap and not _whole(cap["cooldown_days"], 0):
            raise ConfigError(f"{where}.{name}.cooldown_days must be a whole number >= 0, got {cap['cooldown_days']!r}")
        aliases = cap.get("aliases")
        if aliases is not None and not (isinstance(aliases, list) and all(isinstance(a, str) for a in aliases)):
            raise ConfigError(f"{where}.{name}.aliases must be a list of company names")


def _fuzzy_eq(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    at, bt = a.split(), b.split()
    if len(at) >= 2 and len(bt) >= 2 and (a.startswith(b + " ") or b.startswith(a + " ")):
        return True
    return False


_settings: Settings | None = None


def get_settings(root: Path | None = None) -> Settings:
    global _settings
    if _settings is None or root is not None:
        _settings = Settings.load(root)
    return _settings
