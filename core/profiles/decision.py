"""Decision profile v1 engine for reusable low-code track automapping."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, is_dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from core.lang_tags import Rfc5646LanguageTags
from core.profile_store import ProfileLoadError, ProfileStore
from core.profiles import keywords as keyword_registry
from core.profiles.expressions import (
    CriteriaExpressionError,
    compile_criteria_expression,
    parse_criteria_expression,
)
from core.workflows.remux_models import RemuxConfig, TrackEntry, clone_track_entry


DECISION_PROFILE_KIND = "decision-profile"
DECISION_PROFILE_VERSION = 1

FLAG_NAMES = keyword_registry.FLAG_NAMES
VIDEO_FLAG_RES_SD = keyword_registry.VIDEO_FLAG_RES_SD
VIDEO_FLAG_RES_HD = keyword_registry.VIDEO_FLAG_RES_HD
VIDEO_FLAG_RES_FHD = keyword_registry.VIDEO_FLAG_RES_FHD
VIDEO_FLAG_RES_UHD = keyword_registry.VIDEO_FLAG_RES_UHD
VIDEO_FLAG_HDR = keyword_registry.VIDEO_FLAG_HDR
VIDEO_FLAG_HDR10 = keyword_registry.VIDEO_FLAG_HDR10
VIDEO_FLAG_HDR10PLUS = keyword_registry.VIDEO_FLAG_HDR10PLUS
VIDEO_FLAG_HDR10PLUS_ADVANCED = keyword_registry.VIDEO_FLAG_HDR10PLUS_ADVANCED
VIDEO_FLAG_DOLBY_VISION = keyword_registry.VIDEO_FLAG_DOLBY_VISION
VIDEO_FLAG_HLG = keyword_registry.VIDEO_FLAG_HLG
VIDEO_FLAG_SDR = keyword_registry.VIDEO_FLAG_SDR
VIDEO_FLAG_BIT_DEPTH_8 = keyword_registry.VIDEO_FLAG_BIT_DEPTH_8
VIDEO_FLAG_BIT_DEPTH_10 = keyword_registry.VIDEO_FLAG_BIT_DEPTH_10
VIDEO_FLAG_BIT_DEPTH_12 = keyword_registry.VIDEO_FLAG_BIT_DEPTH_12
VIDEO_RESOLUTION_MASK = keyword_registry.VIDEO_RESOLUTION_MASK
VIDEO_HDR_MASK = keyword_registry.VIDEO_HDR_MASK
VIDEO_BIT_DEPTH_MASK = keyword_registry.VIDEO_BIT_DEPTH_MASK
DECISION_KEYWORDS = keyword_registry.DECISION_KEYWORDS
TITLE_KEYWORDS = keyword_registry.TITLE_KEYWORDS

_FIELD_WEIGHTS = {
    "type": 40,
    "language": 18,
    "lang": 18,
    "file_language": 18,
    "codec": 8,
    "codec_raw": 8,
    "codec_name": 8,
    "channels": 8,
    "channel_layout": 8,
    "audio_object": 10,
    "atmos": 10,
    "dtsx": 10,
    "codec_atmos": 10,
    "codec_dtsx": 10,
    "title": 4,
    "source_title": 4,
    "file_title": 4,
    "flags": 6,
    "flag_enabled": 4,
    "flag_default": 4,
    "flag_forced": 8,
    "flag_hearing_impaired": 6,
    "flag_visual_impaired": 6,
    "flag_original": 4,
    "flag_commentary": 8,
    "resolution": 16,
    "width": 8,
    "height": 8,
    "video_flags_hex": 18,
    "hdr": 12,
    "video_hdr": 12,
    "video_hdr10": 10,
    "video_hdr10plus": 12,
    "video_hdr10plus_advanced": 12,
    "video_dolby_vision": 12,
    "video_hlg": 10,
    "video_sdr": 8,
    "track_tags": 14,
}


class DecisionProfileError(ValueError):
    """Raised when a decision profile is structurally invalid."""


@dataclass
class ConditionResult:
    eligible: bool
    matched: bool
    score: int = 0


@dataclass
class DecisionProfileResult:
    tracks: list[TrackEntry]
    report: dict[str, Any]
    profile: dict[str, Any] | None = None


def _json_default(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _safe_profile_filename(name: str) -> str:
    safe = re.sub(r"[^\w\-]+", "_", str(name or "").strip())
    return safe.strip("_") or "profile"


def _profile_name(data: Mapping[str, Any]) -> str | None:
    name = str(data.get("name") or "").strip()
    return name or None


class DecisionProfileManager:
    """JSON persistence for decision profile v1 files.

    Identité = nom exact (champ ``name``) ; deux noms que la normalisation de
    fichier rend identiques ont chacun leur fichier. Écriture atomique ;
    profils illisibles conservés et listés dans :attr:`load_errors`.
    """

    def __init__(self, profiles_dir: Path) -> None:
        self._dir = Path(profiles_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._store = ProfileStore(self._dir, _safe_profile_filename, _profile_name)

    @property
    def directory(self) -> Path:
        return self._dir

    @property
    def load_errors(self) -> list[ProfileLoadError]:
        return list(self._store.load_errors)

    def path_for_name(self, name: str) -> Path:
        """Fichier du profil de nom exact ``name`` (existant, sinon à créer)."""
        return self._store.path_for_name(str(name or "").strip())

    def save(self, profile: Mapping[str, Any], *, replace: bool = True) -> Path:
        """Enregistre ``profile`` ; ``replace=False`` : ``FileExistsError`` si le nom est déjà pris."""
        data = dict(profile)
        data.pop("sources", None)
        data.pop("output", None)
        data["version"] = DECISION_PROFILE_VERSION
        data["kind"] = DECISION_PROFILE_KIND
        name = str(data.get("name") or "").strip()
        if not name:
            raise ValueError("Decision profile requires a non-empty name.")
        validate_decision_profile(data)
        return self._store.write(
            name,
            json.dumps(data, ensure_ascii=False, indent=2, default=_json_default) + "\n",
            replace=replace,
        )

    def load(self, name: str) -> dict[str, Any] | None:
        wanted = str(name or "").strip()
        for _path, data in self._store.scan():
            if _profile_name(data) == wanted:
                return data
        return None

    def load_all(self) -> list[dict[str, Any]]:
        return [data for _path, data in self._store.scan()]

    def names(self) -> list[str]:
        names: list[str] = []
        for profile in self.load_all():
            name = str(profile.get("name") or "").strip()
            if name:
                names.append(name)
        return names

    def delete(self, name: str) -> None:
        self._store.delete(str(name or "").strip())


def validate_decision_profile(profile: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    if int(profile.get("version", 0) or 0) != DECISION_PROFILE_VERSION:
        errors.append("version: expected 1")
    if profile.get("kind") != DECISION_PROFILE_KIND:
        errors.append("kind: expected decision-profile")
    if not str(profile.get("name") or "").strip():
        errors.append("name: required")
    if not isinstance(profile.get("output_template", ""), str):
        errors.append("output_template: expected string")
    rules = profile.get("rules", [])
    if rules is not None and not isinstance(rules, list):
        errors.append("rules: expected array")
    if isinstance(rules, list):
        seen: set[str] = set()
        for index, rule in enumerate(rules):
            if not isinstance(rule, Mapping):
                errors.append(f"rules[{index}]: expected object")
                continue
            rule_id = str(rule.get("id") or "").strip()
            if not rule_id:
                errors.append(f"rules[{index}].id: required")
            elif rule_id in seen:
                errors.append(f"rules[{index}].id: duplicate {rule_id}")
            seen.add(rule_id)
            if "match" not in rule:
                errors.append(f"rules[{index}].match: required")
            elif isinstance(rule.get("match"), Mapping):
                _validate_condition(rule["match"], f"rules[{index}].match", errors)
            if "actions" in rule and not isinstance(rule["actions"], list):
                errors.append(f"rules[{index}].actions: expected array")
    if errors:
        raise DecisionProfileError("; ".join(errors))
    return errors


def profile_variables(profile: Mapping[str, Any]) -> dict[str, Any]:
    """Variables de nommage d'un profil, isolées au premier niveau pour l'appelant."""
    variables = profile.get("variables")
    return dict(variables) if isinstance(variables, dict) else {}


def profile_output_template(profile: Mapping[str, Any]) -> str:
    """Template du nom de sortie porté par le profil (vide si absent)."""
    value = profile.get("output_template")
    return value.strip() if isinstance(value, str) else ""


def _validate_condition(condition: Any, path: str, errors: list[str]) -> None:
    if not isinstance(condition, Mapping):
        errors.append(f"{path}: expected object")
        return
    for key in ("all", "any"):
        if key not in condition:
            continue
        items = condition.get(key)
        if not isinstance(items, list):
            errors.append(f"{path}.{key}: expected array")
            continue
        for index, item in enumerate(items):
            _validate_condition(item, f"{path}.{key}[{index}]", errors)
    if "not" in condition:
        _validate_condition(condition["not"], f"{path}.not", errors)
    if "expr" not in condition:
        return
    if "value" in condition:
        errors.append(f"{path}: value and expr are mutually exclusive")
    expression = str(condition.get("expr") or "").strip()
    if not expression:
        errors.append(f"{path}.expr: required")
        return
    try:
        ast = parse_criteria_expression(expression)
    except CriteriaExpressionError as exc:
        errors.append(f"{path}.expr: {exc}")
        return
    field = str(condition.get("field") or "").strip()
    if not field and not _expr_ast_contains_only_keywords(ast):
        errors.append(f"{path}.field: required when expr atoms are literal values")


def _expr_ast_contains_only_keywords(ast: tuple[str, Any]) -> bool:
    kind, value = ast
    if kind == "leaf":
        return bool(keyword_registry.keyword_to_match_field(str(value)))
    if kind in {"all", "any"}:
        return all(_expr_ast_contains_only_keywords(child) for child in value)
    if kind == "not":
        return _expr_ast_contains_only_keywords(value)
    return False


def normalize_lang(tag: str | None, title: str | None = None) -> str:
    return keyword_registry.normalize_lang(tag, title)


def _lang_name(tag: str) -> str:
    return keyword_registry.lang_name(tag)


def _channels_from_display(display_info: str) -> str:
    return keyword_registry.channels_from_display(display_info)


def _audio_object_from_display(display_info: str) -> str:
    return keyword_registry.audio_object_from_display(display_info)


def _flag_value(track: TrackEntry, name: str, *, original: bool = False) -> bool:
    return keyword_registry.flag_value(track, name, original=original)


def _source_index_for_track(
    track: TrackEntry,
    source_index_by_file_id: Mapping[str, int] | None = None,
) -> int | None:
    return keyword_registry.source_index_for_track(track, source_index_by_file_id)


def _track_sort_key(
    track: TrackEntry,
    source_index_by_file_id: Mapping[str, int] | None = None,
) -> tuple[int, int, str]:
    source_index = _source_index_for_track(track, source_index_by_file_id)
    return (
        source_index if source_index is not None else 1_000_000,
        int(track.mkv_tid),
        str(track.entry_id or ""),
    )


def _video_text(track: TrackEntry) -> str:
    return keyword_registry.video_text(track)


def _video_resolution(track: TrackEntry) -> tuple[int, int] | None:
    return keyword_registry.video_resolution(track)


def _resolution_bucket(width: int, height: int) -> str:
    return keyword_registry.resolution_bucket(width, height)


def _resolution_flag(width: int, height: int) -> int:
    return keyword_registry.resolution_flag(width, height)


def build_video_flags_hex(
    *,
    width: int = 0,
    height: int = 0,
    hdr: bool = False,
    hdr10: bool = False,
    hdr10plus: bool = False,
    hdr10plus_advanced: bool = False,
    dolby_vision: bool = False,
    hlg: bool = False,
    sdr: bool = False,
    bit_depth: int = 0,
) -> str:
    return keyword_registry.build_video_flags_hex(
        width=width,
        height=height,
        hdr=hdr,
        hdr10=hdr10,
        hdr10plus=hdr10plus,
        hdr10plus_advanced=hdr10plus_advanced,
        dolby_vision=dolby_vision,
        hlg=hlg,
        sdr=sdr,
        bit_depth=bit_depth,
    )


def _video_characteristic_flags(track: TrackEntry) -> int:
    return keyword_registry.video_characteristic_flags(track)


def video_flags_hex(track: TrackEntry) -> str:
    return keyword_registry.video_flags_hex(track)


def _parse_video_flags(raw: Any) -> int:
    return keyword_registry.parse_video_flags(raw)


def _video_hdr_label(track: TrackEntry) -> str:
    return keyword_registry.video_hdr_label(track)


def _profile_variables(variables: Mapping[str, Any] | None) -> Mapping[str, Any]:
    return keyword_registry.profile_variables(variables)


def _codec_alias_key(codec: Any) -> str:
    return keyword_registry.codec_alias_key(codec)


def _codec_name(codec: str, variables: Mapping[str, Any] | None = None) -> str:
    return keyword_registry.codec_name(codec, variables)


_track_field_values = keyword_registry.track_field_values


def _flags_label(track: TrackEntry) -> str:
    return keyword_registry.flags_label(track)


def _clean_rendered_title(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", text).strip()
    cleaned = re.sub(r"\s+([,.;:/)\]])", r"\1", cleaned)
    cleaned = re.sub(r"([(\[])\s+", r"\1", cleaned)
    cleaned = re.sub(r"\(\s*\)|\[\s*\]|\{\s*\}", "", cleaned)
    cleaned = re.sub(r"(?:\s*[-/|]\s*){2,}", " - ", cleaned)
    cleaned = re.sub(r"\s+-\s+$", "", cleaned).strip(" -/|")
    return re.sub(r"\s+", " ", cleaned).strip()


def render_title_pattern(
    pattern: str,
    track: TrackEntry,
    *,
    temporary_tags: set[str] | None = None,
    source_index_by_file_id: Mapping[str, int] | None = None,
    variables: Mapping[str, Any] | None = None,
) -> str:
    values = _track_field_values(
        track,
        temporary_tags=temporary_tags,
        source_index_by_file_id=source_index_by_file_id,
        variables=variables,
    )

    def repl(match: re.Match[str]) -> str:
        key = match.group(1).strip()
        if key == "codec":
            raw_codec = values.get("codec_raw") or values.get("codec")
            raw_text = str(raw_codec or "")
            aliased = keyword_registry.render_alias(key, raw_text, variables)
            if aliased != raw_text.strip():
                return aliased
            legacy = _codec_name(raw_text, variables)
            return keyword_registry.render_alias(key, legacy, variables)
        value = values.get(key, "")
        if isinstance(value, bool):
            rendered = key.removeprefix("flag_").replace("_", " ").title() if value else ""
            return keyword_registry.render_alias(key, rendered, variables)
        if isinstance(value, list):
            rendered = " ".join(str(item) for item in value if str(item).strip())
            return keyword_registry.render_alias(key, rendered, variables)
        return keyword_registry.render_alias(key, value, variables)

    return _clean_rendered_title(re.sub(r"\{([^{}]+)\}", repl, str(pattern or "")))


def _compile_expression_condition(condition: Mapping[str, Any]) -> dict[str, Any]:
    required = bool(condition.get("required", True))
    weight = condition.get("weight")
    base_field = str(condition.get("field") or "").strip()
    base_op = str(condition.get("op") or "is").strip().lower()

    def atom_builder(atom: str) -> Mapping[str, Any] | None:
        if keyword_registry.is_none_keyword(atom):
            if not base_field:
                raise CriteriaExpressionError(f"champ requis pour la valeur : {atom}")
            leaf: dict[str, Any] = {
                "field": base_field,
                "op": "missing",
                "required": required,
            }
            if weight is not None:
                leaf["weight"] = weight
            return leaf
        keyword_field = keyword_registry.keyword_to_match_field(atom)
        if keyword_field:
            leaf = {
                "field": keyword_field,
                "op": "is",
                "value": True,
                "required": required,
            }
        else:
            if not base_field:
                raise CriteriaExpressionError(f"champ requis pour la valeur : {atom}")
            leaf = {
                "field": base_field,
                "op": base_op,
                "value": str(atom or "").strip(),
                "required": required,
            }
        if weight is not None:
            leaf["weight"] = weight
        return leaf

    return compile_criteria_expression(str(condition.get("expr") or ""), atom_builder)


def _any_candidate_matches(candidates: set[Any], op: str, expected: Any) -> bool:
    """Une des formes connues de la valeur convient ; opérateur négatif : toutes doivent convenir."""
    results = [_compare_value(candidate, op, expected) for candidate in candidates]
    return all(results) if op in {"not_is", "ne", "!=", "not_in", "not_contains"} else any(results)


def _condition_leaf_result(
    condition: Mapping[str, Any],
    track: TrackEntry,
    *,
    temporary_tags: set[str],
    source_index_by_file_id: Mapping[str, int] | None,
    variables: Mapping[str, Any] | None,
) -> ConditionResult:
    if "expr" in condition:
        try:
            compiled = _compile_expression_condition(condition)
        except CriteriaExpressionError:
            return ConditionResult(False, False, 0)
        return _condition_result(
            compiled,
            track,
            temporary_tags=temporary_tags,
            source_index_by_file_id=source_index_by_file_id,
            variables=variables,
        )
    field = str(condition.get("field") or "").strip()
    if not field:
        return ConditionResult(True, True, 0)
    op = str(condition.get("op") or "is").strip().lower()
    expected = condition.get("value")
    required = bool(condition.get("required", True))
    values = _track_field_values(
        track,
        temporary_tags=temporary_tags,
        source_index_by_file_id=source_index_by_file_id,
        variables=variables,
    )
    actual = values.get(field)
    if field == "resolution":
        similarity = _resolution_similarity_bonus(track, expected)
        matched = similarity > 0 and op not in {"not_is", "ne", "!=", "not_contains", "not_in"}
    elif field in {"width", "height"}:
        similarity = _dimension_similarity_bonus(track, field, expected)
        matched = _compare_value(actual, op, expected) or (
            similarity > 0 and op not in {"not_is", "ne", "!=", "not_contains", "not_in"}
        )
    elif field == "video_flags_hex":
        similarity = _video_flag_similarity_bonus(track, expected)
        # Masque enregistré avant l'identification du HDR10+ Advanced : la piste garde aussi son ancienne signature.
        legacy = f"0x{_parse_video_flags(actual) & ~VIDEO_FLAG_HDR10PLUS_ADVANCED:08X}"
        matched = _any_candidate_matches({actual, legacy}, op, expected) or (
            similarity > 0 and op not in {"not_is", "ne", "!=", "not_contains", "not_in"}
        )
    elif field == "file_title" and op in {"is", "eq", "=="}:
        # Titre textuel : comparaison exacte, jamais la normalisation de langue (titres à tirets).
        similarity = 0
        matched = str(actual or "").strip().casefold() == str(expected or "").strip().casefold()
    elif field == "language":
        similarity = 0
        # Forme d'avant la détection de « VFQ » (fr-FR) : une règle déjà enregistrée
        # (« fr-FR » + titre VFQ) s'applique toujours ; « fr-CA » ne vise que les VFQ.
        candidates = {actual, *Rfc5646LanguageTags.legacy_track_languages(track.language, track.title)}
        matched = _any_candidate_matches(candidates, op, expected)
    elif field in keyword_registry.HDR_LABEL_FIELDS:
        similarity = 0
        # Une règle « HDR10+ » déjà enregistrée retient toujours une piste reconnue HDR10+ Advanced.
        matched = _any_candidate_matches({actual, keyword_registry.legacy_hdr_label(actual)}, op, expected)
    else:
        similarity = 0
        matched = _compare_value(actual, op, expected)
    if not matched and required:
        return ConditionResult(False, False, 0)
    if not matched:
        return ConditionResult(True, False, 0)
    weight = int(condition.get("weight") or _FIELD_WEIGHTS.get(field, 3))
    if field == "resolution":
        weight += similarity
    elif field in {"width", "height"}:
        weight += similarity
    elif field == "video_flags_hex":
        weight += similarity
    return ConditionResult(True, True, weight)


def _condition_result(
    condition: Any,
    track: TrackEntry,
    *,
    temporary_tags: set[str],
    source_index_by_file_id: Mapping[str, int] | None,
    variables: Mapping[str, Any] | None,
) -> ConditionResult:
    if not isinstance(condition, Mapping):
        return ConditionResult(True, True, 0)
    if "all" in condition:
        items = condition.get("all")
        if not isinstance(items, list):
            return ConditionResult(False, False, 0)
        score = 0
        matched = True
        for item in items:
            result = _condition_result(
                item,
                track,
                temporary_tags=temporary_tags,
                source_index_by_file_id=source_index_by_file_id,
                variables=variables,
            )
            if not result.eligible:
                return ConditionResult(False, False, score)
            score += result.score
            matched = matched and result.matched
        return ConditionResult(True, matched, score)
    if "any" in condition:
        items = condition.get("any")
        if not isinstance(items, list):
            return ConditionResult(False, False, 0)
        results = [
            _condition_result(
                item,
                track,
                temporary_tags=temporary_tags,
                source_index_by_file_id=source_index_by_file_id,
                variables=variables,
            )
            for item in items
        ]
        eligible = [result for result in results if result.eligible]
        any_matched = [result for result in eligible if result.matched]
        if any_matched:
            return ConditionResult(True, True, max(result.score for result in any_matched))
        return ConditionResult(bool(eligible), False, 0)
    if "not" in condition:
        result = _condition_result(
            condition["not"],
            track,
            temporary_tags=temporary_tags,
            source_index_by_file_id=source_index_by_file_id,
            variables=variables,
        )
        return ConditionResult(not result.matched, not result.matched, 0)
    return _condition_leaf_result(
        condition,
        track,
        temporary_tags=temporary_tags,
        source_index_by_file_id=source_index_by_file_id,
        variables=variables,
    )


def _compare_value(actual: Any, op: str, expected: Any) -> bool:
    if op in {"exists", "present"}:
        return actual not in (None, "", [], {})
    if op in {"missing", "not_exists"}:
        return actual in (None, "", [], {})
    if op in {"in", "not_in"}:
        if not isinstance(expected, list):
            expected_values = [expected]
        else:
            expected_values = expected
        if isinstance(actual, list):
            matched = any(_scalar_equals(item, expected_item) for item in actual for expected_item in expected_values)
        else:
            matched = any(_scalar_equals(actual, expected_item) for expected_item in expected_values)
        return not matched if op == "not_in" else matched
    if op in {"contains", "not_contains"}:
        needle = str(expected or "").lower()
        if isinstance(actual, list):
            haystack = " ".join(str(item) for item in actual).lower()
        else:
            haystack = str(actual or "").lower()
        matched = bool(needle and needle in haystack)
        return not matched if op == "not_contains" else matched
    if op in {"regex", "matches"}:
        try:
            return re.search(str(expected or ""), str(actual or ""), flags=re.IGNORECASE) is not None
        except re.error:
            return False
    if op in {"not_is", "ne", "!="}:
        return not _scalar_equals(actual, expected)
    return _scalar_equals(actual, expected)


def _scalar_equals(actual: Any, expected: Any) -> bool:
    if isinstance(actual, bool) or isinstance(expected, bool):
        return bool(actual) == bool(expected)
    if actual is None:
        actual = ""
    if expected is None:
        expected = ""
    actual_text = str(actual).strip()
    expected_text = str(expected).strip()
    if "-" in actual_text or "-" in expected_text:
        return normalize_lang(actual_text) == normalize_lang(expected_text)
    return actual_text.lower() == expected_text.lower()


def _resolution_similarity_bonus(track: TrackEntry, expected: Any) -> int:
    actual_resolution = _video_resolution(track)
    if not actual_resolution:
        return 0
    if isinstance(expected, Mapping):
        try:
            expected_resolution = (int(expected.get("width") or 0), int(expected.get("height") or 0))
        except (TypeError, ValueError):
            return 0
    else:
        fake = TrackEntry(0, "video", "", str(expected or ""), "", "")
        expected_resolution = _video_resolution(fake) or (0, 0)
    if expected_resolution == actual_resolution:
        return 12
    if not all(expected_resolution):
        return 0
    if _resolution_bucket(*actual_resolution) == _resolution_bucket(*expected_resolution):
        return 8
    expected_pixels = expected_resolution[0] * expected_resolution[1]
    actual_pixels = actual_resolution[0] * actual_resolution[1]
    if expected_pixels <= 0:
        return 0
    relative_delta = abs(actual_pixels - expected_pixels) / expected_pixels
    return max(0, 6 - int(relative_delta * 6))


def _dimension_similarity_bonus(track: TrackEntry, field: str, expected: Any) -> int:
    actual_resolution = _video_resolution(track)
    if not actual_resolution:
        return 0
    actual = actual_resolution[0] if field == "width" else actual_resolution[1]
    try:
        expected_value = int(expected or 0)
    except (TypeError, ValueError):
        return 0
    if expected_value <= 0 or actual <= 0:
        return 0
    if actual == expected_value:
        return 8
    relative_delta = abs(actual - expected_value) / expected_value
    return max(0, 5 - int(relative_delta * 5))


def _video_flag_similarity_bonus(track: TrackEntry, expected: Any) -> int:
    expected_flags = _parse_video_flags(expected)
    if expected_flags <= 0:
        return 0
    actual = _video_characteristic_flags(track)
    score = 0
    if actual & (expected_flags & VIDEO_RESOLUTION_MASK):
        score += 4
    expected_hdr = expected_flags & VIDEO_HDR_MASK
    if expected_hdr and actual & expected_hdr:
        score += 6
    if (expected_flags & VIDEO_FLAG_DOLBY_VISION) and (actual & VIDEO_FLAG_DOLBY_VISION):
        score += 5
    if (expected_flags & VIDEO_FLAG_HDR10PLUS) and (actual & VIDEO_FLAG_HDR10PLUS):
        score += 4
    if (expected_flags & VIDEO_FLAG_HDR10PLUS_ADVANCED) and (actual & VIDEO_FLAG_HDR10PLUS_ADVANCED):
        score += 4
    if (expected_flags & VIDEO_BIT_DEPTH_MASK) and (actual & (expected_flags & VIDEO_BIT_DEPTH_MASK)):
        score += 3
    return score


def _rule_matches(
    rule: Mapping[str, Any],
    tracks: list[TrackEntry],
    *,
    temporary_tags_by_entry_id: Mapping[str, set[str]],
    source_index_by_file_id: Mapping[str, int] | None,
    variables: Mapping[str, Any] | None,
) -> tuple[list[tuple[int, TrackEntry]], list[TrackEntry]]:
    scored: list[tuple[int, TrackEntry, bool]] = []
    for track in tracks:
        tags = temporary_tags_by_entry_id.get(track.entry_id, set())
        result = _condition_result(
            rule.get("match", {}),
            track,
            temporary_tags=tags,
            source_index_by_file_id=source_index_by_file_id,
            variables=variables,
        )
        if result.eligible:
            scored.append((result.score, track, result.matched))
    if not scored:
        return [], []
    scope = str(rule.get("scope") or "best").strip().lower()
    if scope == "all":
        return [(score, track) for score, track, matched in scored if matched], []
    eligible = [(score, track) for score, track, _matched in scored]
    if scope == "first":
        return [min(eligible, key=lambda item: _track_sort_key(item[1], source_index_by_file_id))], []
    best_score = max(score for score, _track in eligible)
    best = [(score, track) for score, track in eligible if score == best_score]
    if len(best) == 1:
        return best, []
    tie_break = str(rule.get("tie_break") or "").strip()
    if tie_break == "first_source_index" or (_candidate_type(best) == "video" and tie_break != "ambiguous"):
        return [min(best, key=lambda item: _track_sort_key(item[1], source_index_by_file_id))], []
    return [], [track for _score, track in best]


def _candidate_type(scored: list[tuple[int, TrackEntry]]) -> str:
    types = {track.track_type for _score, track in scored}
    return next(iter(types)) if len(types) == 1 else ""


def _action_type(action: Mapping[str, Any]) -> str:
    return str(action.get("type") or action.get("action") or "").strip()


def _action_value(action: Mapping[str, Any], key: str = "value", default: Any = None) -> Any:
    return action.get(key, action.get("pattern", default))


def _render_track_tag_action_values(
    values: Any,
    track: TrackEntry,
    *,
    tags: set[str],
    source_index_by_file_id: Mapping[str, int] | None,
    variables: Mapping[str, Any] | None,
) -> list[str]:
    if isinstance(values, str):
        values = [values]
    rendered: list[str] = []
    if not isinstance(values, Sequence):
        return rendered
    for value in values:
        text = str(value or "").strip()
        if "{" in text and "}" in text:
            text = render_title_pattern(
                text,
                track,
                temporary_tags=tags,
                source_index_by_file_id=source_index_by_file_id,
                variables=variables,
            )
        if text:
            rendered.append(text)
    return rendered


def _rule_actions_for_application(rule: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    actions = rule.get("actions", [])
    if not isinstance(actions, list):
        return []
    mappings = [action for action in actions if isinstance(action, Mapping)]
    removals = [action for action in mappings if _action_type(action) == "remove_track_tags"]
    others = [action for action in mappings if _action_type(action) != "remove_track_tags"]
    return removals + others


def _rule_write_mode(rule: Mapping[str, Any], action: Mapping[str, Any] | None = None) -> str:
    raw = ""
    if action is not None:
        raw = str(action.get("write_mode") or action.get("mode") or "").strip().lower()
    if not raw:
        raw = str(rule.get("write_mode") or rule.get("mode") or "priority").strip().lower()
    aliases = {
        "replace": "override",
        "overwrite": "override",
        "force": "override",
        "fill": "add",
        "merge": "add",
        "append": "add",
        "complement": "add",
        "complementary": "add",
    }
    return aliases.get(raw, raw if raw in {"priority", "override", "add"} else "priority")


def _rule_resolution_key(rule: Mapping[str, Any], group_priority: int = 0) -> tuple[int, int]:
    return (int(group_priority or 0), int(rule.get("priority") or 0))


def _append_clean_value(left: Any, right: Any) -> str:
    left_text = str(left or "").strip()
    right_text = str(right or "").strip()
    if not left_text:
        return right_text
    if not right_text:
        return left_text
    if right_text.lower() in left_text.lower().split(" | "):
        return left_text
    return _clean_rendered_title(f"{left_text} {right_text}")


def _field_change(
    track: TrackEntry,
    field: str,
    value: Any,
    *,
    rule: Mapping[str, Any],
    mode: str,
    priority_key: tuple[int, int],
    proposed: dict[tuple[str, str], dict[str, Any]],
    conflicts: list[dict[str, Any]],
    resolved_writes: list[dict[str, Any]],
    skipped_writes: list[dict[str, Any]],
    conflict_choices: Mapping[str, str] | None,
) -> bool:
    key = (track.entry_id, field)
    rule_id = str(rule.get("id") or "")
    previous = proposed.get(key)
    if (mode == "priority" and previous is not None and previous.get("value") == value
            and previous.get("rule_id") != rule_id
            and priority_key < tuple(previous.get("priority_key") or (0, 0))):
        # Mode priorité, même valeur, priorité plus basse : la priorité retenue reste la plus haute (sinon une règle
        # plus basse réécrivant la même valeur l'abaissait, et une règle suivante de son niveau entrait en conflit).
        # « Remplacer » / « Ajouter » gardent le comportement historique (l'écriture passe à la règle).
        _assign_track_field(track, field, value)
        return True
    if previous is None or previous.get("value") == value or previous.get("rule_id") == rule_id:
        proposed[key] = {"rule_id": rule_id, "value": value, "priority_key": priority_key}
        _assign_track_field(track, field, value)
        return True

    conflict_id = f"{track.entry_id}:{field}:{previous.get('rule_id')}:{rule_id}"

    if mode == "add":
        if field == "title":
            merged = _append_clean_value(previous.get("value"), value)
            proposed[key] = {
                "rule_id": f"{previous.get('rule_id')}+{rule_id}",
                "value": merged,
                "priority_key": max(tuple(previous.get("priority_key") or (0, 0)), priority_key),
            }
            _assign_track_field(track, field, merged)
            resolved_writes.append(
                {
                    "id": conflict_id,
                    "track": track_summary(track),
                    "field": field,
                    "mode": "add",
                    "kept_rule_id": previous.get("rule_id"),
                    "added_rule_id": rule_id,
                    "value": merged,
                }
            )
            return True
        skipped_writes.append(
            {
                "id": conflict_id,
                "track": track_summary(track),
                "field": field,
                "mode": "add",
                "kept_rule_id": previous.get("rule_id"),
                "skipped_rule_id": rule_id,
                "kept_value": previous.get("value"),
                "skipped_value": value,
            }
        )
        return False

    if mode == "override":
        proposed[key] = {"rule_id": rule_id, "value": value, "priority_key": priority_key}
        _assign_track_field(track, field, value)
        resolved_writes.append(
            {
                "id": conflict_id,
                "track": track_summary(track),
                "field": field,
                "mode": "override",
                "previous_rule_id": previous.get("rule_id"),
                "previous_value": previous.get("value"),
                "new_rule_id": rule_id,
                "new_value": value,
            }
        )
        return True

    previous_priority = tuple(previous.get("priority_key") or (0, 0))
    if priority_key > previous_priority:
        proposed[key] = {"rule_id": rule_id, "value": value, "priority_key": priority_key}
        _assign_track_field(track, field, value)
        resolved_writes.append(
            {
                "id": conflict_id,
                "track": track_summary(track),
                "field": field,
                "mode": "priority",
                "previous_rule_id": previous.get("rule_id"),
                "previous_value": previous.get("value"),
                "winner_rule_id": rule_id,
                "winner_value": value,
            }
        )
        return True
    if priority_key < previous_priority:
        skipped_writes.append(
            {
                "id": conflict_id,
                "track": track_summary(track),
                "field": field,
                "mode": "priority",
                "kept_rule_id": previous.get("rule_id"),
                "kept_value": previous.get("value"),
                "skipped_rule_id": rule_id,
                "skipped_value": value,
            }
        )
        return False

    conflict_id = f"{track.entry_id}:{field}:{previous.get('rule_id')}:{rule_id}"
    choice = str((conflict_choices or {}).get(conflict_id) or "")
    conflict = {
        "id": conflict_id,
        "track": track_summary(track),
        "field": field,
        "current_rule_id": previous.get("rule_id"),
        "current_value": previous.get("value"),
        "new_rule_id": rule_id,
        "new_value": value,
    }
    conflicts.append(conflict)
    if choice == rule_id:
        proposed[key] = {"rule_id": rule_id, "value": value, "priority_key": priority_key}
        _assign_track_field(track, field, value)
        return True
    return False


def _assign_track_field(track: TrackEntry, field: str, value: Any) -> None:
    if field == "enabled":
        track.enabled = bool(value)
    elif field == "language":
        track.language = normalize_lang(str(value or ""), track.title)
    elif field == "title":
        track.title = str(value or "")
    elif field == "time_shift_ms":
        track.time_shift_ms = int(value or 0)
    elif field.startswith("flag_"):
        name = field.removeprefix("flag_")
        if name in FLAG_NAMES:
            setattr(track, f"flag_{name}", bool(value))


def _apply_rule_action(
    action: Mapping[str, Any],
    track: TrackEntry,
    *,
    rule: Mapping[str, Any],
    priority_key: tuple[int, int],
    tracks: list[TrackEntry],
    temporary_tags_by_entry_id: dict[str, set[str]],
    order_priorities: dict[str, int],
    proposed: dict[tuple[str, str], dict[str, Any]],
    conflicts: list[dict[str, Any]],
    resolved_writes: list[dict[str, Any]],
    skipped_writes: list[dict[str, Any]],
    report: dict[str, Any],
    conflict_choices: Mapping[str, str] | None,
    source_index_by_file_id: Mapping[str, int] | None,
    variables: Mapping[str, Any] | None,
    variant_requests: list[_VariantRequest],
) -> None:
    action_name = _action_type(action)
    tags = temporary_tags_by_entry_id.setdefault(track.entry_id, set())
    write_mode = _rule_write_mode(rule, action)
    if action_name == "set_enabled":
        _field_change(
            track,
            "enabled",
            bool(action.get("value", True)),
            rule=rule,
            mode=write_mode,
            priority_key=priority_key,
            proposed=proposed,
            conflicts=conflicts,
            resolved_writes=resolved_writes,
            skipped_writes=skipped_writes,
            conflict_choices=conflict_choices,
        )
    elif action_name == "set_language":
        value = str(action.get("value") or "")
        if "{" in value and "}" in value:
            value = render_title_pattern(
                value,
                track,
                temporary_tags=tags,
                source_index_by_file_id=source_index_by_file_id,
                variables=variables,
            )
        _field_change(
            track,
            "language",
            value,
            rule=rule,
            mode=write_mode,
            priority_key=priority_key,
            proposed=proposed,
            conflicts=conflicts,
            resolved_writes=resolved_writes,
            skipped_writes=skipped_writes,
            conflict_choices=conflict_choices,
        )
    elif action_name == "set_title":
        if "pattern" in action:
            value = render_title_pattern(
                str(action.get("pattern") or ""),
                track,
                temporary_tags=tags,
                source_index_by_file_id=source_index_by_file_id,
                variables=variables,
            )
        else:
            value = str(action.get("value") or "")
        _field_change(
            track,
            "title",
            value,
            rule=rule,
            mode=write_mode,
            priority_key=priority_key,
            proposed=proposed,
            conflicts=conflicts,
            resolved_writes=resolved_writes,
            skipped_writes=skipped_writes,
            conflict_choices=conflict_choices,
        )
    elif action_name == "set_time_shift_ms":
        _field_change(
            track,
            "time_shift_ms",
            int(action.get("value") or 0),
            rule=rule,
            mode=write_mode,
            priority_key=priority_key,
            proposed=proposed,
            conflicts=conflicts,
            resolved_writes=resolved_writes,
            skipped_writes=skipped_writes,
            conflict_choices=conflict_choices,
        )
    elif action_name == "set_flags":
        flags = action.get("value", action.get("flags", {}))
        if isinstance(flags, Mapping):
            for name, value in flags.items():
                if name in FLAG_NAMES:
                    _field_change(
                        track,
                        f"flag_{name}",
                        bool(value),
                        rule=rule,
                        mode=write_mode,
                        priority_key=priority_key,
                        proposed=proposed,
                        conflicts=conflicts,
                        resolved_writes=resolved_writes,
                        skipped_writes=skipped_writes,
                        conflict_choices=conflict_choices,
                    )
    elif action_name == "remove_track_tags":
        for text in _render_track_tag_action_values(
            action.get("value", []),
            track,
            tags=tags,
            source_index_by_file_id=source_index_by_file_id,
            variables=variables,
        ):
            tags.discard(text)
    elif action_name == "add_track_tags":
        for text in _render_track_tag_action_values(
            action.get("value", []),
            track,
            tags=tags,
            source_index_by_file_id=source_index_by_file_id,
            variables=variables,
        ):
            tags.add(text)
    elif action_name == "set_order_priority":
        priority_value = int(action.get("value") or 0)
        if priority_value > 0 and _field_change(
            track,
            "order_priority",
            priority_value,
            rule=rule,
            mode=write_mode,
            priority_key=priority_key,
            proposed=proposed,
            conflicts=conflicts,
            resolved_writes=resolved_writes,
            skipped_writes=skipped_writes,
            conflict_choices=conflict_choices,
        ):
            order_priorities[track.entry_id] = priority_value
    elif action_name == "create_audio_variant" and track.track_type == "audio":
        _apply_audio_variant_action(
            action,
            track,
            rule=rule,
            temporary_tags_by_entry_id=temporary_tags_by_entry_id,
            source_index_by_file_id=source_index_by_file_id,
            variables=variables,
            variant_requests=variant_requests,
        )


@dataclass
class _VariantRequest:
    """Demande ``create_audio_variant`` relevée pendant les règles, affectée après elles (ordre indifférent)."""

    action: Mapping[str, Any]
    rule_id: str
    source_track: TrackEntry
    prepared: TrackEntry  # clone de la piste source à l'instant de l'action (création seulement)
    codec: str  # codec demandé (« copy » : codec source)
    target_codec: str  # codec de la variante, normalisé
    title: str
    clear_title: bool
    language: str
    clear_language: bool
    inherited_title: str  # titre de la piste source à l'instant de l'action
    display_info: str | None
    match_bitrate: bool = False  # capture : variantes jumelles distinguées par leur débit
    twin: int | None = None  # capture : rang d'une variante jumelle (variante propre, jamais partagée)
    bitrate_kbps: int = 0  # débit demandé (0 : aucun) — population du rang de jumelle

    def bitrate_matches(self, track: TrackEntry) -> bool:
        """Critère de débit (``match_bitrate``) : variante au débit demandé seulement."""
        if not self.match_bitrate or self.display_info is None:
            return True
        return _bitrate_from_display(track.display_info) == _bitrate_from_display(self.display_info)

    @property
    def group(self) -> tuple[str, str]:
        return (self.source_track.entry_id, self.target_codec.upper())

    @property
    def target(self) -> tuple[Any, ...]:
        """Cible : intention de titre (valeur / effacement / héritage), de langue (valeur / effacement) et, avec
        ``match_bitrate``, débit (variantes jumelles distinctes)."""
        title = ("value", self.title) if self.title else ("clear",) if self.clear_title else ("inherit",)
        language = ("clear",) if self.clear_language else ("value", self.language)
        bitrate = _bitrate_from_display(self.display_info) if self.match_bitrate and self.display_info else None
        return (*self.group, title, language, bitrate, self.twin)

    def accepts(self, track: TrackEntry) -> bool:
        """Variante existante compatible avec la cible (titre puis langue)."""
        if self.title and track.title != self.title:
            return False
        if self.clear_title and track.title:
            return False
        if not self.bitrate_matches(track):
            return False
        if self.clear_language:
            return not track.language
        return not self.language or normalize_lang(track.language, track.title) == self.language


def _apply_audio_variant_action(
    action: Mapping[str, Any],
    source_track: TrackEntry,
    *,
    rule: Mapping[str, Any],
    temporary_tags_by_entry_id: dict[str, set[str]],
    source_index_by_file_id: Mapping[str, int] | None,
    variables: Mapping[str, Any] | None,
    variant_requests: list[_VariantRequest],
) -> None:
    """Relève la demande (valeurs résolues sur l'état de la piste source à cet instant)."""
    codec = str(action.get("codec") or action.get("target_codec") or "copy").strip()
    title_pattern = str(action.get("title_pattern") or action.get("pattern") or "")
    title = (
        render_title_pattern(
            title_pattern,
            source_track,
            temporary_tags=temporary_tags_by_entry_id.get(source_track.entry_id, set()),
            source_index_by_file_id=source_index_by_file_id,
            variables=variables,
        )
        if title_pattern
        else str(action.get("title") or "")
    )
    # « clear » : effacement explicite (titre, langue) ; une valeur vide seule hérite de la source
    # (profils antérieurs inchangés).
    clear = action.get("clear")
    clear_fields = {str(item) for item in clear} if isinstance(clear, list) else set()
    clear_title = "title" in clear_fields and not title
    clear_language = "language" in clear_fields and not str(action.get("language") or "")
    raw_language = "" if clear_language else str(action.get("language") or source_track.language)
    if "{" in raw_language and "}" in raw_language:
        raw_language = render_title_pattern(
            raw_language,
            source_track,
            temporary_tags=temporary_tags_by_entry_id.get(source_track.entry_id, set()),
            source_index_by_file_id=source_index_by_file_id,
            variables=variables,
        )
    display_info: str | None = None
    if codec and codec.lower() != "copy":
        bitrate = int(action.get("bitrate_kbps") or 0)
        parts = [
            part.strip()
            for part in str(source_track.orig_display_info or source_track.display_info or "").replace("·", "  ").split("  ")
            if part.strip() and "kbps" not in part.lower()
        ]
        if bitrate > 0:
            parts.append(f"{bitrate} kbps")
        display_info = "  ".join(parts)
    variant_requests.append(_VariantRequest(
        action=action,
        rule_id=str(rule.get("id") or "variant"),
        source_track=source_track,
        prepared=clone_track_entry(source_track),
        codec=codec,
        target_codec=source_track.codec if not codec or codec.lower() == "copy" else codec.upper(),
        title=title,
        clear_title=clear_title,
        language=normalize_lang(raw_language, title),
        clear_language=clear_language,
        inherited_title=source_track.title or "",
        display_info=display_info,
        match_bitrate=bool(action.get("match_bitrate")),
        twin=(int(action["twin"]) if isinstance(action.get("twin"), int) and not isinstance(action.get("twin"), bool)
              else None),
        bitrate_kbps=int(action.get("bitrate_kbps") or 0),
    ))


def _write_variant(
    request: _VariantRequest,
    variant: TrackEntry,
    temporary_tags_by_entry_id: dict[str, set[str]],
    order_priorities: dict[str, int] | None = None,
    written_fields: set[tuple[str, str]] | None = None,
) -> None:
    """Écritures d'une demande sur sa variante (sélection, drapeau par drapeau, titre, langue, débit, rang,
    décalage propre de la variante ; `written_fields` reçoit les champs écrits hors règles)."""
    if "time_shift_ms" in request.action:
        variant.time_shift_ms = int(request.action.get("time_shift_ms") or 0)
        if written_fields is not None:
            written_fields.add((variant.entry_id, "time_shift_ms"))
    order = request.action.get("order_priority")
    if order_priorities is not None and isinstance(order, int) and not isinstance(order, bool) and order > 0:
        order_priorities[variant.entry_id] = order
    if request.display_info is not None:
        variant.codec = request.codec.upper()
        variant.display_info = request.display_info
    if request.title or request.clear_title:
        variant.title = request.title
    if request.language or request.clear_language:
        variant.language = request.language
    variant.enabled = bool(request.action.get("enabled", True))
    flags = request.action.get("flags")
    if isinstance(flags, Mapping):
        for name, value in flags.items():
            if name in FLAG_NAMES:  # flags.enabled = drapeau Matroska ; sélection : clé « enabled »
                setattr(variant, f"flag_{name}", bool(value))
    temporary_tags_by_entry_id.setdefault(variant.entry_id, set()).add(request.rule_id)


def _variant_is_fixed_point(requests: list[_VariantRequest], track: TrackEntry) -> bool:
    """Variante déjà produite par ces demandes : leurs écritures n'y changent rien (deuxième application)."""
    probe = copy.deepcopy(track)
    for request in requests:
        _write_variant(request, probe, {})
    fields = ("codec", "display_info", "title", "language", "enabled", "time_shift_ms",
              *(f"flag_{name}" for name in FLAG_NAMES))
    return all(getattr(probe, name) == getattr(track, name) for name in fields)


def _variant_preference(requests: list[_VariantRequest], track: TrackEntry, group: list[TrackEntry]) -> int:
    """Préférence d'une variante pour une cible : 2 = déjà à son image et au rang de jumelle capturé (ordre du
    tableau parmi ``group``), 1 = déjà à son image, 0 = simplement compatible. Jumelles identiques : chacune
    retrouve la sienne à chaque réapplication (identifiants et ordre stables)."""
    if not _variant_is_fixed_point(requests, track):
        return 0
    twin = requests[0].twin
    if twin is not None:
        # Même population qu'à la capture : jumelles de même débit (rang compté parmi elles).
        group = [item for item in group if _bitrate_from_display(item.display_info) == requests[0].bitrate_kbps]
        if 0 < twin <= len(group) and group[twin - 1] is track:
            return 2
    return 1


def _max_matching(
    keys: list[tuple[Any, ...]],
    candidates: list[TrackEntry],
    accepts: Callable[[tuple[Any, ...], TrackEntry], bool],
    prefers: Callable[[tuple[Any, ...], TrackEntry], int] = lambda _key, _track: 0,
) -> dict[tuple[Any, ...], TrackEntry]:
    """Appariement maximal cibles → variantes, stable : chaque cible prend d'abord la variante libre qui est déjà
    la sienne (``prefers`` : ses écritures n'y changent rien), sinon la première variante libre compatible (ordre
    du tableau) ; une cible déjà servie n'est déplacée que si une cible suivante n'a sinon aucune variante (chemin
    augmentant). Cibles dans l'ordre des demandes."""
    owner: dict[str, tuple[Any, ...]] = {}
    by_id = {track.entry_id: track for track in candidates}

    def assign(key: tuple[Any, ...], seen: set[str]) -> bool:
        free_tracks = [track for track in candidates
                       if track.entry_id not in owner and track.entry_id not in seen and accepts(key, track)]
        # Plus haute préférence d'abord (``prefers`` : 2 = déjà à son image et à son rang, 1 = à son image), puis ordre
        # du tableau.
        free = max(free_tracks, key=lambda track: prefers(key, track), default=None)
        if free is not None:
            owner[free.entry_id] = key
            return True
        for track in candidates:
            if track.entry_id in seen or not accepts(key, track):
                continue
            seen.add(track.entry_id)
            if assign(owner[track.entry_id], seen):
                owner[track.entry_id] = key
                return True
        return False

    for key in keys:
        assign(key, set())
    return {key: by_id[entry_id] for entry_id, key in owner.items()}


def _materialize_variant_requests(
    requests: list[_VariantRequest],
    tracks: list[TrackEntry],
    *,
    temporary_tags_by_entry_id: dict[str, set[str]],
    report: dict[str, Any],
    source_index_by_file_id: Mapping[str, int] | None,
    order_priorities: dict[str, int] | None = None,
    written_fields: set[tuple[str, str]] | None = None,
) -> None:
    """Affecte les demandes de variantes après les règles.

    1. Demandes d'effacement effectif (``clear``) : par piste source et codec, appariement maximal et stable entre
       cibles (identiques → même variante ; ordre des demandes) et variantes libres compatibles ; cible sans variante
       → création depuis son clone (ordre des demandes : une deuxième application retrouve les mêmes). Ces variantes
       leur sont réservées.
    2. Autres demandes : affectation historique à l'identique, dans l'ordre (première variante du codec dont le
       titre explicite et la langue résolue correspondent, joker sinon ; création sinon ; écritures aussitôt
       visibles des demandes suivantes), hors variantes réservées.
    """
    entries: list[tuple[int, str, dict[str, Any]]] = []
    reserved: set[str] = set()
    clearing: dict[tuple[Any, ...], list[int]] = {}
    for index, request in enumerate(requests):
        if request.clear_title or request.clear_language:
            clearing.setdefault(request.target, []).append(index)
    groups: dict[tuple[str, str], list[tuple[Any, ...]]] = {}
    for target, indexes in clearing.items():
        groups.setdefault(requests[indexes[0]].group, []).append(target)
    for (source_id, target_codec), keys in groups.items():
        candidates = [
            track for track in tracks
            if track.is_new and track.source_entry_id == source_id and track.entry_id not in reserved
            and (not target_codec or str(track.codec or "").upper() == target_codec)
        ]
        keys.sort(key=lambda key: clearing[key][0])
        matched = _max_matching(
            keys, candidates, lambda key, track: requests[clearing[key][0]].accepts(track),
            lambda key, track: _variant_preference(
                [requests[index] for index in clearing[key]], track,
                [item for item in candidates if requests[clearing[key][0]].accepts(item)]),
        )
        for key in sorted(keys, key=lambda key: clearing[key][0]):
            variant = matched.get(key)
            created = variant is None
            if variant is None:
                variant = requests[clearing[key][0]].prepared
                tracks.append(variant)
            reserved.add(variant.entry_id)
            for position, index in enumerate(clearing[key]):
                kind = "created_variants" if created and position == 0 else "reused_variants"
                entries.append((index, kind, track_summary(variant, source_index_by_file_id=source_index_by_file_id)))
                _write_variant(requests[index], variant, temporary_tags_by_entry_id, order_priorities, written_fields)
    twin_claimed: set[str] = set()  # variantes servies par une jumelle capturée (``twin``) : propres à elle
    for index, request in enumerate(requests):
        if request.clear_title or request.clear_language:
            continue
        compatible = [
            track for track in tracks
            if track.is_new and track.source_entry_id == request.source_track.entry_id
            and track.entry_id not in reserved
            and (request.twin is None or track.entry_id not in twin_claimed)
            and (not request.target_codec or str(track.codec or "").upper() == request.target_codec.upper())
            and (not request.title or track.title == request.title)
            and (not request.language or normalize_lang(track.language, track.title) == request.language)
            and request.bitrate_matches(track)
        ]
        if request.twin is not None and compatible:
            group = [
                track for track in tracks
                if track.is_new and track.source_entry_id == request.source_track.entry_id
                and (not request.target_codec or str(track.codec or "").upper() == request.target_codec.upper())
                and (not request.title or track.title == request.title)
                and (not request.language or normalize_lang(track.language, track.title) == request.language)
                and request.bitrate_matches(track)
            ]
            variant = max(compatible, key=lambda track: _variant_preference([request], track, group))
        else:
            variant = compatible[0] if compatible else None
        kind = "reused_variants"
        if variant is None:
            variant = request.prepared
            tracks.append(variant)
            kind = "created_variants"
        if request.twin is not None:
            twin_claimed.add(variant.entry_id)
        entries.append((index, kind, track_summary(variant, source_index_by_file_id=source_index_by_file_id)))
        _write_variant(request, variant, temporary_tags_by_entry_id, order_priorities, written_fields)
    for _index, kind, summary in sorted(entries, key=lambda entry: entry[0]):
        report[kind].append(summary)


def apply_decision_profile(
    profile: Mapping[str, Any],
    tracks: list[TrackEntry],
    *,
    source_index_by_file_id: Mapping[str, int] | None = None,
    conflict_choices: Mapping[str, str] | None = None,
    from_current_state: bool = False,
) -> DecisionProfileResult:
    """Apply a decision profile v1 to an in-memory track list.

    ``from_current_state`` : l'état courant des pistes (éditions du panneau Conteneur, profil
    déjà appliqué) est la source de travail du profil, y compris pour les critères « source »
    (titre, langue), figés au départ : les écritures des règles ne les modifient pas.
    """
    if not from_current_state:
        return _apply_decision_profile_rules(
            profile, tracks, source_index_by_file_id=source_index_by_file_id, conflict_choices=conflict_choices,
        )
    for track in tracks:
        if not track.is_new:
            track.working_source = (track.language, track.title)
    try:
        result = _apply_decision_profile_rules(
            profile, tracks, source_index_by_file_id=source_index_by_file_id, conflict_choices=conflict_choices,
        )
    finally:
        for track in tracks:
            track.working_source = None
    # Variantes clonées pendant l'application.
    for track in result.tracks:
        track.working_source = None
    return result


def _apply_decision_profile_rules(
    profile: Mapping[str, Any],
    tracks: list[TrackEntry],
    *,
    source_index_by_file_id: Mapping[str, int] | None,
    conflict_choices: Mapping[str, str] | None,
) -> DecisionProfileResult:
    validate_decision_profile(profile)
    working = list(tracks)
    original_tracks = [track for track in working if not track.is_new]
    variables = _profile_variables(profile.get("variables"))
    temporary_tags_by_entry_id: dict[str, set[str]] = {track.entry_id: set() for track in working}
    variant_requests: list[_VariantRequest] = []
    order_priorities: dict[str, int] = {}
    proposed: dict[tuple[str, str], dict[str, Any]] = {}
    conflicts: list[dict[str, Any]] = []
    resolved_writes: list[dict[str, Any]] = []
    skipped_writes: list[dict[str, Any]] = []
    report: dict[str, Any] = {
        "valid": True,
        "profile": profile.get("name", ""),
        "applied_rules": 0,
        "missing_rules": [],
        "ambiguous_matches": [],
        "conflicts": conflicts,
        "resolved_writes": resolved_writes,
        "skipped_writes": skipped_writes,
        "created_variants": [],
        "reused_variants": [],
        "track_tags": {},
        "order_changed": False,
    }

    groups = profile.get("groups", [])
    group_enabled: dict[str, bool] = {}
    group_priority: dict[str, int] = {}
    if isinstance(groups, list):
        for group in groups:
            if not isinstance(group, Mapping):
                continue
            group_id = str(group.get("id") or "").strip()
            if not group_id:
                continue
            group_enabled[group_id] = bool(group.get("enabled", True))
            group_priority[group_id] = int(group.get("priority") or 0)

    rules = [rule for rule in profile.get("rules", []) if isinstance(rule, Mapping)]
    rules.sort(
        key=lambda rule: (
            group_priority.get(str(rule.get("group_id") or ""), 0),
            int(rule.get("priority") or 0),
        ),
        reverse=True,
    )

    for rule in rules:
        group_id = str(rule.get("group_id") or "").strip()
        if group_id and group_enabled.get(group_id) is False:
            continue
        if not bool(rule.get("enabled", True)):
            continue
        matches, ambiguous = _rule_matches(
            rule,
            original_tracks,
            temporary_tags_by_entry_id=temporary_tags_by_entry_id,
            source_index_by_file_id=source_index_by_file_id,
            variables=variables,
        )
        if ambiguous:
            report["ambiguous_matches"].append(
                {
                    "rule_id": rule.get("id", ""),
                    "rule_label": rule.get("label", ""),
                    "candidates": [track_summary(track, source_index_by_file_id=source_index_by_file_id) for track in ambiguous],
                }
            )
            continue
        if not matches:
            report["missing_rules"].append({"rule_id": rule.get("id", ""), "rule_label": rule.get("label", "")})
            continue
        priority_key = _rule_resolution_key(rule, group_priority.get(group_id, 0))
        for _score, track in matches:
            for action in _rule_actions_for_application(rule):
                _apply_rule_action(
                    action,
                    track,
                    rule=rule,
                    priority_key=priority_key,
                    tracks=working,
                    temporary_tags_by_entry_id=temporary_tags_by_entry_id,
                    order_priorities=order_priorities,
                    proposed=proposed,
                    conflicts=conflicts,
                    resolved_writes=resolved_writes,
                    skipped_writes=skipped_writes,
                    report=report,
                    conflict_choices=conflict_choices,
                    source_index_by_file_id=source_index_by_file_id,
                    variables=variables,
                    variant_requests=variant_requests,
                )
            report["applied_rules"] += 1

    variant_written: set[tuple[str, str]] = set()
    _materialize_variant_requests(
        variant_requests,
        working,
        temporary_tags_by_entry_id=temporary_tags_by_entry_id,
        report=report,
        source_index_by_file_id=source_index_by_file_id,
        order_priorities=order_priorities,
        written_fields=variant_written,
    )

    selection_policy = profile.get("selection_policy", {})
    disable_types: set[str] = set()
    if isinstance(selection_policy, Mapping):
        raw_disable = selection_policy.get("disable_unmatched_types", [])
        if isinstance(raw_disable, list):
            disable_types = {str(item) for item in raw_disable}
    if disable_types:
        for track in working:
            if not track.is_new and track.track_type in disable_types and (track.entry_id, "enabled") not in proposed:
                track.enabled = False

    if order_priorities:
        before_order = [track.entry_id for track in working]
        stable_index = {track.entry_id: index for index, track in enumerate(working)}
        working.sort(
            key=lambda track: (
                order_priorities.get(track.entry_id, 1_000_000),
                stable_index.get(track.entry_id, 0),
            )
        )
        report["order_changed"] = before_order != [track.entry_id for track in working]

    report["track_tags"] = {
        entry_id: sorted(tags)
        for entry_id, tags in temporary_tags_by_entry_id.items()
        if tags
    }
    # Champs écrits par une règle, même à valeur inchangée (piste → champs).
    written: dict[str, list[str]] = {}
    for entry_id, field in [*proposed, *sorted(variant_written - set(proposed))]:
        written.setdefault(entry_id, []).append(field)
    report["written_fields"] = {entry_id: sorted(fields) for entry_id, fields in written.items()}
    # Décalages propres rejoués par create_audio_variant (variante créée ou reprise) : piste → ms.
    report["variant_time_shifts"] = {
        track.entry_id: int(track.time_shift_ms or 0)
        for track in working if (track.entry_id, "time_shift_ms") in variant_written
    }
    report["valid"] = not report["conflicts"] and not report["ambiguous_matches"]
    return DecisionProfileResult(tracks=working, report=report, profile=dict(profile))


def track_summary(
    track: TrackEntry,
    *,
    source_index_by_file_id: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "source": _source_index_for_track(track, source_index_by_file_id),
        "id": track.mkv_tid,
        "entry_id": track.entry_id,
        "type": track.track_type,
        "codec": track.codec,
        "language": normalize_lang(track.language, track.title),
        "title": track.title,
        "display_info": track.display_info,
        "enabled": track.enabled,
        "flags": {name: _flag_value(track, name, original=False) for name in FLAG_NAMES},
    }
    if track.track_type == "video":
        resolution = _video_resolution(track)
        if resolution:
            payload["resolution"] = {"width": resolution[0], "height": resolution[1], "bucket": _resolution_bucket(*resolution)}
        payload["video_flags_hex"] = video_flags_hex(track)
    return payload


def _condition(field: str, op: str, value: Any, *, required: bool = True, weight: int | None = None) -> dict[str, Any]:
    item: dict[str, Any] = {"field": field, "op": op, "value": value, "required": required}
    if weight is not None:
        item["weight"] = weight
    return item


def _match_for_track(track: TrackEntry) -> dict[str, Any]:
    items: list[dict[str, Any]] = [_condition("type", "is", track.track_type, required=True)]
    # Langue lue dans le fichier (``file_language``) : stable face aux éditions, aux règles déjà appliquées et à
    # l'application depuis l'état courant du panneau ; jamais la valeur courante.
    lang = normalize_lang(track.physical_language, track.physical_title)
    # Titre lu dans le fichier : départage préféré (jamais obligatoire) de pistes de même langue et codec,
    # stable quand le titre courant est vidé ou modifié.
    file_title = (
        [_condition("file_title", "is", track.physical_title, required=False)] if track.physical_title else []
    )
    file_language = (
        _condition("file_language", "is", lang, required=True)
        if lang else _condition("file_language", "missing", "", required=True)
    )
    codec = str(track.orig_codec or track.codec or "").strip().upper()
    if track.track_type == "video":
        if codec:
            items.append(_condition("codec", "is", codec, required=False))
        resolution = _video_resolution(track)
        if resolution:
            items.append(
                _condition(
                    "resolution",
                    "is",
                    {"width": resolution[0], "height": resolution[1], "bucket": _resolution_bucket(*resolution)},
                    required=False,
                )
            )
        items.append(_condition("video_flags_hex", "is", video_flags_hex(track), required=False))
    elif track.track_type == "audio":
        items.append(file_language)
        if codec:
            items.append(_condition("codec", "is", codec, required=False))
        items.extend(file_title)
        channels = _channels_from_display(track.orig_display_info or track.display_info)
        if channels:
            items.append(_condition("channels", "is", channels, required=False))
        audio_object = _audio_object_from_display(track.orig_display_info or track.display_info)
        if audio_object:
            items.append(_condition("audio_object", "is", audio_object, required=False))
    elif track.track_type == "subtitle":
        items.append(file_language)
        if codec:
            items.append(_condition("codec", "is", codec, required=False))
        items.extend(file_title)
    return {"all": items}


def _flag_action_payload(track: TrackEntry) -> dict[str, bool]:
    return {
        name: _flag_value(track, name, original=False)
        for name in FLAG_NAMES
    }


def remux_config_to_decision_profile(
    config: RemuxConfig,
    *,
    name: str = "",
    include_selection: bool = True,
    include_metadata: bool = True,
    include_flags: bool = True,
    include_order: bool = True,
    include_audio_variants: bool = True,
) -> dict[str, Any]:
    """Capture the current remux table as an editable decision-profile v1."""
    all_tracks = [track for source in config.sources for track in source.tracks]
    original_tracks = [track for track in all_tracks if not track.is_new]
    # Ordre du tableau (``track_order``, sources mêlées et variantes comprises) : rang de sortie de chaque piste.
    file_index_by_entry = {track.entry_id: source.file_index for source in config.sources for track in source.tracks}
    positions: dict[str, int] = {}
    for position, item in enumerate(config.track_order or ()):
        entry_id = item[2] if len(item) > 2 else next(
            (track.entry_id for track in original_tracks
             if file_index_by_entry.get(track.entry_id) == item[0] and int(track.mkv_tid) == int(item[1])), "")
        if entry_id and entry_id not in positions:
            positions[entry_id] = position + 1
    groups = [
        {"id": "video", "label": "Video", "enabled": True, "priority": 300},
        {"id": "audio", "label": "Audio", "enabled": True, "priority": 200},
        {"id": "subtitle", "label": "Subtitles", "enabled": True, "priority": 100},
        {"id": "order", "label": "Order", "enabled": True, "priority": 10},
    ]
    rules: list[dict[str, Any]] = []
    for index, track in enumerate(original_tracks):
        actions: list[dict[str, Any]] = []
        if include_selection:
            actions.append({"type": "set_enabled", "value": bool(track.enabled)})
        if include_metadata:
            # Valeur vidée (origine renseignée) : effacement rejoué ; jamais renseignée : aucune action.
            if track.language:
                actions.append({"type": "set_language", "value": normalize_lang(track.language, track.title)})
            elif (track.orig_language or "").strip():
                actions.append({"type": "set_language", "value": ""})
            if track.title:
                actions.append({"type": "set_title", "value": track.title})
            elif (track.orig_title or "").strip():
                actions.append({"type": "set_title", "value": ""})
            if int(track.time_shift_ms or 0) != 0:
                actions.append({"type": "set_time_shift_ms", "value": int(track.time_shift_ms or 0)})
        if include_flags:
            actions.append({"type": "set_flags", "value": _flag_action_payload(track)})
        if include_order and track.enabled:
            actions.append({"type": "set_order_priority", "value": positions.get(track.entry_id, index + 1)})
        if not actions:
            continue
        rule_id = f"{track.track_type}_{index + 1}"
        rules.append(
            {
                "id": rule_id,
                "label": f"{track.type_long} {track.codec} {track.language}".strip(),
                "group_id": track.track_type if track.track_type in {"video", "audio", "subtitle"} else "",
                "tags": [track.track_type],
                "enabled": True,
                "priority": 1000 - index,
                "scope": "best",
                "tie_break": "first_source_index" if track.track_type == "video" else "ambiguous",
                "match": _match_for_track(track),
                "actions": actions,
            }
        )

    if include_audio_variants:
        by_entry_id = {track.entry_id: track for track in original_tracks}
        twins: dict[tuple[str, str, str, str], int] = {}
        twin_rank: dict[str, int] = {}
        twin_members: dict[tuple[str, str, str, str, str], list[tuple[int, int, str]]] = {}
        for order, track in enumerate(all_tracks):
            if track.is_new and track.track_type == "audio":
                # Rang compté parmi les jumelles de même débit (population relue à l'application).
                member_key = (track.source_entry_id, track.codec.upper(), track.title,
                              normalize_lang(track.language, ""), str(_bitrate_from_display(track.display_info)))
                twin_members.setdefault(member_key, []).append((positions.get(track.entry_id, 1_000_000), order,
                                                                track.entry_id))
        for members in twin_members.values():
            for rank, (_position, _order, entry_id) in enumerate(sorted(members), start=1):
                twin_rank[entry_id] = rank
        # Variantes sœurs (même source, même codec) portant un titre / une langue : une variante vide à côté doit
        # être effacée explicitement, sinon sa demande (joker) pourrait reprendre la sœur nommée.
        titled_siblings: set[tuple[str, str]] = set()
        languaged_siblings: set[tuple[str, str]] = set()
        for track in all_tracks:
            if track.is_new and track.track_type == "audio":
                if (track.title or "").strip():
                    titled_siblings.add((track.source_entry_id, track.codec.upper()))
                if (track.language or "").strip():
                    languaged_siblings.add((track.source_entry_id, track.codec.upper()))
        for track in all_tracks:
            if track.is_new and track.track_type == "audio":
                key = (track.source_entry_id, track.codec.upper(), track.title, normalize_lang(track.language, ""))
                twins[key] = twins.get(key, 0) + 1
        for index, track in enumerate(track for track in all_tracks if track.is_new and track.track_type == "audio"):
            source_track = by_entry_id.get(track.source_entry_id)
            if source_track is None:
                continue
            bitrate = _bitrate_from_display(track.display_info)
            # « copy » seulement pour une copie réelle (même codec, même débit) : sinon codec explicite, pour que le
            # débit soit appliqué à la recréation (le moteur l'ignore avec « copy »).
            same_bitrate = not bitrate or bitrate == _bitrate_from_display(
                source_track.orig_display_info or source_track.display_info)
            codec = ("copy" if track.codec.upper() == source_track.codec.upper() and same_bitrate
                     else track.codec.lower())
            action: dict[str, Any] = {
                "type": "create_audio_variant",
                "codec": codec,
                "enabled": bool(track.enabled),
                "language": normalize_lang(track.language, track.title),
                "title": track.title,
                "flags": _flag_action_payload(track),
            }
            # Titre / langue vidés alors que le clone hériterait d'une valeur (celle de l'original, rétablie par sa
            # règle, ou celle du fichier) : effacement explicite.
            sibling_key = (track.source_entry_id, track.codec.upper())
            clear = [
                name for name, value, current, physical, siblings in (
                    ("title", track.title, source_track.title, source_track.physical_title, titled_siblings),
                    ("language", track.language, source_track.language, source_track.physical_language,
                     languaged_siblings),
                )
                if not (value or "").strip()
                and ((current or "").strip() or (physical or "").strip() or sibling_key in siblings)
            ]
            if clear:
                action["clear"] = clear
            if int(track.time_shift_ms or 0) != int(source_track.time_shift_ms or 0):
                # Décalage propre à la variante (recalage, saisie) : rejoué sur la variante créée ou reprise.
                action["time_shift_ms"] = int(track.time_shift_ms or 0)
            twin_key = (track.source_entry_id, track.codec.upper(), track.title, normalize_lang(track.language, ""))
            if bitrate:
                action["bitrate_kbps"] = bitrate
                if twins.get(twin_key, 0) > 1:
                    # Variantes jumelles (même codec, titre, langue) : distinguées par leur débit à la reprise.
                    action["match_bitrate"] = True
                    action["codec"] = track.codec.lower()
            if twins.get(twin_key, 0) > 1:
                # Jumelles (même débit compris) : chacune sa variante, jamais partagée (sélection, drapeaux) ; rang
                # = position dans le tableau parmi ses jumelles (reprise stable de la même variante).
                action["twin"] = twin_rank[track.entry_id]
            if include_order and track.enabled and track.entry_id in positions:
                action["order_priority"] = positions[track.entry_id]
            rules.append(
                {
                    "id": f"audio_variant_{index + 1}",
                    "label": f"Variante audio {track.codec}",
                    "group_id": "audio",
                    "tags": ["audio", "variant"],
                    "enabled": True,
                    "priority": 500 - index,
                    "scope": "best",
                    "match": _match_for_track(source_track),
                    "actions": [action],
                }
            )

    profile: dict[str, Any] = {
        "version": DECISION_PROFILE_VERSION,
        "kind": DECISION_PROFILE_KIND,
        "name": name or "Profil decisionnel",
        "description": "",
        "tags": [],
        "variables": {"aliases": {}},
        "groups": groups,
        "selection_policy": {
            "disable_unmatched_types": ["video", "audio", "subtitle"] if include_selection else []
        },
        "rules": rules,
        "save_options": {
            "selection": include_selection,
            "metadata": include_metadata,
            "flags": include_flags,
            "order": include_order,
            "audio_variants": include_audio_variants,
        },
    }
    return profile


def _bitrate_from_display(display_info: str) -> int:
    match = re.search(r"\b(\d+)\s*kbps\b", str(display_info or ""), flags=re.IGNORECASE)
    if not match:
        return 0
    try:
        return int(match.group(1))
    except ValueError:
        return 0
