"""Tool option (HPGL header command) generation and bounds clamping.

This module handles:
- Extracting tool option values from a JobSpec
- Applying job-config defaults (with dual text/borders_holes support)
- Clamping int/float values to configured ranges
- Generating HPGL header command strings with proper formatting
- Normalizing job/plate/label declarations to per-cutter-class form, so an
  override can target ``text`` or ``borders_holes`` the way a dual default does
- The derived views the layout and the proof sheet need: :func:`tool_options_key`
  (the hashable signature that partitions plates the way material does) and
  :func:`format_tool_option_note` (the reason a plate exists, in its title)

Resolution order for one ``(option, cutter class)`` pair: the plate/label block
being emitted, the job spec, the job-config default, omit.
"""

from __future__ import annotations

import logging
import math
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    List,
    Literal,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

from plt_optimizer.core.expression import coerce_number, coerce_to_int
from plt_optimizer.core.units import Z_UNITS_PER_INCH

if TYPE_CHECKING:
    from plt_optimizer.generate.job_config import JobConfig
    from plt_optimizer.generate.schema import JobSpec

logger = logging.getLogger(__name__)

#: Cutter classes a tool-option override can target. These are the very strings
#: the ``job-config.json`` dual ``default`` block uses
#: (``{"text": ..., "borders_holes": ...}``), so a job-spec override spells a
#: class exactly the way the shop-level default does.
#: The text-pen class: every ``(cutter diameter, text color)`` text layer
#: engraves with the ``text`` value of each option.
TEXT_CLASS = "text"
#: The structural class: the label's borders and drill holes (one layer per
#: cutter diameter) engrave with the ``borders_holes`` value of each option.
BORDERS_HOLES_CLASS = "borders_holes"
CUTTER_CLASSES: Tuple[str, ...] = (TEXT_CLASS, BORDERS_HOLES_CLASS)

#: A tool-option difference as sorted ``(option name, value)`` pairs: hashable,
#: stable, and readable, so it can key a pen allocation and a file name.
ToolSignature = Tuple[Tuple[str, Any], ...]

#: Which strokes a tool-option split owns: ``(label id, content index,
#: (cutter diameter, text color))`` to the pen those strokes must use. The
#: renderer looks a line's strokes up by this key, so a line's tool options
#: travel to the pen without any of the renderer's cascade machinery.
ToolPenKey = Tuple[str, int, Tuple[float, str]]

CutterClass = Literal["text", "borders_holes"]

#: Operator-facing spelling of a cutter class, used in proof-plot titles.
CUTTER_CLASS_LABELS: Dict[str, str] = {"text": "text", "borders_holes": "borders/holes"}

#: A normalized tool-option block: option key -> {cutter class: value}.
ToolOptionBlock = Dict[str, Dict[str, Any]]

#: Hashable signature of a :data:`ToolOptionBlock`, the packing-group key
#: (:func:`tool_options_key`).
ToolOptionKey = Tuple[Tuple[str, str, Any], ...]


def _registry_of(job_config: Optional[JobConfig]) -> Dict[str, Any]:
    """Return the loaded ``tool_options`` metadata registry.

    Args:
        job_config: The loaded job-config, which may be ``None`` for library
            callers that resolved a spec without a config.

    Returns:
        Mapping of option key to option metadata; empty when unavailable.
    """
    if job_config is None or job_config.defaults.tool_options is None:
        return {}
    return job_config.defaults.tool_options


def validate_tool_options_shape(
    value: Any,
    *,
    source: str = "tool_options",
    classes: Sequence[str] = CUTTER_CLASSES,
) -> Any:
    """Validate the shape of a declared ``tool_options`` mapping.

    Accepted per option key: a scalar (``int`` / ``float`` / ``bool``) that
    applies to both cutter classes — the shape specs have always used — or a
    mapping keyed by cutter class (``text`` and/or ``borders_holes``) whose
    values apply to those classes only. Range clamping is :func:`normalize_tool_options`'
    job, which is config-aware; this validator is not.

    Args:
        value: The raw mapping from a job, plate, or label (``None`` and empty
            mappings pass through).
        source: Field name quoted in the raised message.
        classes: Cutter classes the mapping may name. Job, plate and label
            blocks accept every class; a content line's strokes always engrave
            on a text pen, so a line block passes ``("text",)`` and naming
            ``borders_holes`` is rejected as a silent no-op.

    Returns:
        The mapping unchanged, for Pydantic to keep validating.

    Raises:
        ValueError: The mapping, one of its values, or one of its class keys is
            not well formed.
    """
    if value is None:
        return value
    if not isinstance(value, Mapping):
        raise ValueError(f"{source} must be a mapping of option name to value")

    allowed = ", ".join(classes)
    line_only = len(classes) == 1
    for option_key, raw in value.items():
        if isinstance(raw, Mapping):
            if not raw:
                raise ValueError(
                    f"{source}.{option_key}: a per-cutter-class mapping needs at "
                    f"least one of {allowed}"
                )
            unknown = sorted(str(key) for key in raw if key not in classes)
            if unknown:
                detail = (
                    " - a content line's strokes engrave on a text pen, so a line "
                    "can only set the text speed of its own cutter; borders and "
                    "holes are set at the label, plate, or job level"
                    if line_only
                    else ""
                )
                raise ValueError(
                    f"{source}.{option_key}: unknown cutter class(es) "
                    f"{', '.join(unknown)}; expected any of {allowed}{detail}"
                )
            for cutter_class, class_value in raw.items():
                if isinstance(class_value, (Mapping, list, tuple, set)):
                    raise ValueError(
                        f"{source}.{option_key}.{cutter_class}: expected a number or a boolean"
                    )
        elif isinstance(raw, (list, tuple, set)):
            raise ValueError(
                f"{source}.{option_key}: expected a number, a boolean, or a mapping of {allowed}"
            )
    return value


def declared_class_values(
    declared: Optional[Mapping[str, Any]], cutter_class: str
) -> Dict[str, Any]:
    """Read the values a declared block sets for one cutter class.

    Args:
        declared: A declared ``tool_options`` mapping (a scalar per option, a
            class-keyed mapping, or ``None`` when nothing was declared).
        cutter_class: ``"text"`` or ``"borders_holes"``.

    Returns:
        Option name to the value that block sets for this class, in the
        declaration's own (unclamped, uncascaded) spelling. A class-keyed
        mapping that names only the other class contributes nothing, and
        neither does a mapping that omits an option — the cascade and the
        job-config default stay in charge for it.
    """
    if not declared:
        return {}
    values: Dict[str, Any] = {}
    for name, raw in declared.items():
        stated, value = _class_value(raw, cutter_class)
        if stated:
            values[str(name)] = value
    return values


def tool_delta_signature(
    declared: Mapping[str, Any],
    base_values: Mapping[str, Any],
) -> ToolSignature:
    """The declared values that differ from the values the run would use anyway.

    A line that restates its label's speed changes nothing, so it engraves on
    the shared pen; a line that changes one engraves on its own. Comparison is
    on the normalized value, so ``1`` and ``1.0`` are the same speed.

    Args:
        declared: The line's declared values for its class
            (:func:`declared_class_values`).
        base_values: The values the run resolves for that class without the
            line's own declaration (label -> plate -> job -> job-config).

    Returns:
        Sorted ``(name, value)`` pairs of the declared options whose value
        differs from ``base_values``. Empty when the declaration is a no-op.
    """
    delta: List[Tuple[str, Any]] = []
    for name, value in declared.items():
        base = base_values.get(name)
        if isinstance(value, bool) or isinstance(base, bool):
            differs = value is not base
        elif isinstance(value, (int, float)) and isinstance(base, (int, float)):
            differs = not math.isclose(float(value), float(base), rel_tol=1e-9, abs_tol=1e-12)
        else:
            differs = value != base
        if differs:
            delta.append((name, value))
    return tuple(sorted(delta))


def _class_value(raw: Any, cutter_class: str) -> Tuple[bool, Any]:
    """Read one cutter class out of a declared tool-option value.

    Args:
        raw: The declared value — a scalar (both classes) or a class-keyed mapping.
        cutter_class: ``"text"`` or ``"borders_holes"``.

    Returns:
        ``(declared_for_this_class, value)``. A class-keyed mapping that does
        not name this class declares nothing for it, so the cascade continues to
        the next tier and on to the job-config dual default.
    """
    if isinstance(raw, Mapping):
        if cutter_class in raw:
            return True, raw[cutter_class]
        return False, None
    return True, raw


def _normalize_value(value: Any, option_key: str, metadata: Mapping[str, Any]) -> Any:
    """Coerce and clamp one declared tool-option value to its configured type.

    Mirrors the coercion :func:`resolve_tool_option_values` applies, so a value
    normalized here passes through the resolver's own clamping untouched (one
    warning per out-of-range declaration, never two).

    Args:
        value: The declared value.
        option_key: The option key, quoted in clamping warnings.
        metadata: The option's job-config metadata (``type``/``min``/``max``).

    Returns:
        The coerced value; floats and ints clamped to the configured range.
    """
    param_type = metadata.get("type", "bool")
    if param_type == "float":
        return _clamp_float(value, option_key, dict(metadata))
    if param_type == "int":
        return _clamp_int(value, option_key, dict(metadata))
    return value


def _coerce_declared_value(
    value: Any, path: str, metadata: Mapping[str, Any], source: str
) -> Optional[Any]:
    """Coerce one declared value, reporting (and dropping) a value of bad type.

    Args:
        value: The declared value.
        path: The declaration path quoted in the report (``cutting_velocity`` or
            ``cutting_velocity.text``).
        metadata: The option's job-config metadata.
        source: The declaring field, quoted in the report.

    Returns:
        The coerced value, or ``None`` when the value is unusable (a bool that
        is ``False`` is a value, not a missing one).
    """
    try:
        return _normalize_value(value, path, metadata)
    except (ValueError, TypeError):
        logger.error(
            f"{source}.{path}: value {value!r} is not a valid "
            f"{metadata.get('type', 'bool')}; ignoring it"
        )
        return None


def normalize_tool_options(
    raw: Optional[Mapping[str, Any]],
    *,
    metadata: Optional[Mapping[str, Any]] = None,
    source: str = "tool_options",
) -> ToolOptionBlock:
    """Normalize a declared ``tool_options`` mapping to per-cutter-class form.

    Every declared value becomes ``option key -> {cutter class: value}``: a
    scalar fills both classes, a class-keyed mapping fills only the classes it
    names. Numeric values are clamped here, which makes this the single place a
    declaration's clamping WARNING is logged, and makes a plate signature
    comparable to the job-config defaults.

    Args:
        raw: The declared mapping; ``None`` / empty yield ``{}``.
        metadata: The job-config ``tool_options`` registry supplying ``type``
            and ``min``/``max``. Without it (no config, or an unregistered
            option) values pass through unclamped.
        source: Field name quoted in clamping warnings.

    Returns:
        ``{option_key: {cutter_class: value}}`` with classes in canonical order.

    Raises:
        ValueError: ``raw`` is not a well-formed tool-options mapping.
    """
    validate_tool_options_shape(raw, source=source)
    if not raw:
        return {}

    registry = metadata if isinstance(metadata, Mapping) else {}
    block: ToolOptionBlock = {}
    for option_key in sorted(raw):
        key = str(option_key)
        declared = raw[option_key]
        option_metadata = registry.get(key)
        if not isinstance(option_metadata, Mapping):
            option_metadata = {}
        per_class: Dict[str, Any] = {}
        if isinstance(declared, Mapping):
            # A class-keyed declaration clamps per class, so each class quotes
            # its own path and warns once for its own value.
            for cutter_class in CUTTER_CLASSES:
                declared_for_class, value = _class_value(declared, cutter_class)
                if not declared_for_class:
                    continue
                coerced = _coerce_declared_value(
                    value, f"{key}.{cutter_class}", option_metadata, source
                )
                if coerced is not None:
                    per_class[cutter_class] = coerced
        else:
            # One scalar fills both cutter classes, so it is coerced ONCE: an
            # out-of-range declaration warns once, never once per class.
            coerced = _coerce_declared_value(declared, key, option_metadata, source)
            if coerced is not None:
                for cutter_class in CUTTER_CLASSES:
                    per_class[cutter_class] = coerced
        if per_class:
            block[key] = per_class
    return block


def _signature_value(value: Any) -> Any:
    """Canonicalize one tool-option value for a plate signature.

    Args:
        value: The normalized value.

    Returns:
        ``bool`` for booleans, ``float`` for numbers (so a ``1`` and a ``1.0``
        spelling of the same speed agree), and the string for anything else.
    """
    if isinstance(value, bool):
        return bool(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return str(value)


def tool_options_key(
    block: Optional[Mapping[str, Mapping[str, Any]]],
) -> ToolOptionKey:
    """Hashable signature of a normalized tool-option block.

    Labels that engrave with the same header commands get the same signature and
    so share a plate: key order is canonical, ``1`` and ``1.0`` are one value,
    and a label that declares nothing has the empty signature.

    Args:
        block: A block from :func:`normalize_tool_options`; ``None`` is allowed.

    Returns:
        Tuple of ``(option key, cutter class, canonical value)`` triples, safe
        to use as a dict key.
    """
    if not block:
        return ()

    signature: List[Tuple[str, str, Any]] = []
    for option_key in sorted(block):
        per_class = block[option_key] or {}
        for cutter_class in CUTTER_CLASSES:
            if cutter_class in per_class:
                signature.append(
                    (option_key, cutter_class, _signature_value(per_class[cutter_class]))
                )
    return tuple(signature)


def merge_tool_option_blocks(
    *blocks: Optional[Mapping[str, Mapping[str, Any]]],
) -> ToolOptionBlock:
    """Layer normalized blocks, earlier blocks winning per option and class.

    Args:
        *blocks: Blocks from :func:`normalize_tool_options`, highest priority
            first (a label's block over the plate's, for example).

    Returns:
        New block with the union of the declared ``(option, class)`` values, the
        earliest declaration of each winning.
    """
    merged: ToolOptionBlock = {}
    for block in blocks:
        if not block:
            continue
        for option_key in sorted(block):
            target = merged.setdefault(option_key, {})
            for cutter_class, value in (block[option_key] or {}).items():
                target.setdefault(cutter_class, value)
    return merged


def _format_note_value(value: Any) -> str:
    """Format one tool-option value for a proof-plot title.

    Args:
        value: The normalized value.

    Returns:
        ``on``/``off`` for booleans, a compact form for floats (``0.5``, not
        ``0.500000``), and the plain string for anything else.
    """
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


def _same_note_value(left: Any, right: Any) -> bool:
    """Compare two tool-option values for title rendering.

    Args:
        left: One normalized value.
        right: The other normalized value.

    Returns:
        ``True`` when both render as one value. Numbers compare with a
        tolerance, never with ``==``.
    """
    left_value, right_value = _signature_value(left), _signature_value(right)
    if isinstance(left_value, float) and isinstance(right_value, float):
        return math.isclose(left_value, right_value, rel_tol=1e-9, abs_tol=1e-12)
    return bool(left_value == right_value)


def format_tool_option_note(
    block: Optional[Mapping[str, Mapping[str, Any]]],
    job_config: Optional[JobConfig],
) -> str:
    """Render a declared tool-option block for a proof-plot title.

    Shows the device command the operator reads on the plotter panel with the
    cutter classes it applies to — ``VS 0.5 (borders/holes)`` — which is what
    explains a plate that exists only because of a tool-option split.

    Args:
        block: The plate's declared block; ``None`` / empty render ``""``.
        job_config: The loaded job-config, for each option's ``command``. An
            option with no metadata is named by its key.

    Returns:
        The note, changes joined by ``", "``; ``""`` when nothing is declared.
    """
    if not block:
        return ""

    registry = _registry_of(job_config)
    parts: List[str] = []
    for option_key in sorted(block):
        per_class = block[option_key] or {}
        values = {c: per_class[c] for c in CUTTER_CLASSES if c in per_class}
        if not values:
            continue
        metadata = registry.get(option_key)
        command = (
            str(metadata.get("command") or option_key)
            if isinstance(metadata, Mapping)
            else option_key
        )
        if len(values) == len(CUTTER_CLASSES):
            text_value = values["text"]
            borders_value = values["borders_holes"]
            if _same_note_value(text_value, borders_value):
                parts.append(f"{command} {_format_note_value(text_value)}")
                continue
            parts.append(
                f"{command} {_format_note_value(text_value)} text / "
                f"{_format_note_value(borders_value)} borders/holes"
            )
            continue
        cutter_class = next(iter(values))
        label = CUTTER_CLASS_LABELS.get(cutter_class, cutter_class)
        parts.append(f"{command} {_format_note_value(values[cutter_class])} ({label})")
    return ", ".join(parts)


def resolve_tool_option_values(
    job_spec: Optional[JobSpec],
    job_config: Optional[JobConfig],
    plt_type: str,
    overrides: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Resolve the final value of every configured tool option for one layer.

    This is the single source of truth shared by the HPGL header emitter and
    the usage time estimate, so the reported run time can never disagree with
    the commands actually written into the plot file.

    Priority for this cutter class: the ``overrides`` block (the plate/label
    block being emitted), the job spec, the job-config default, omit. A value
    declared as a class-keyed mapping only decides the classes it names; a class
    it does not name keeps cascading.

    Args:
        job_spec: The resolved job specification (may have tool_options dict);
            ``None`` declares nothing at the job tier, so the ``overrides``
            block and the job-config defaults decide.
        job_config: The loaded job-config (with tool_options metadata and
            defaults).
        plt_type: Either "text" or "borders_holes" to select the dual default.
        overrides: A declared ``tool_options`` mapping layered above the job
            spec — the plate's block at export time (a label's block reaches the
            header through the plate it was packed onto).

    Returns:
        Mapping of option key to its final value, clamped to the configured
        range. Options with no resolvable value are omitted, and iteration
        order is the registry's sorted key order. An empty dict means the
        config declares no options.
    """
    config_tool_options = _registry_of(job_config)
    job_declared = job_spec.tool_options if job_spec is not None else None

    if not config_tool_options and not overrides and not job_declared:
        return {}

    # Declared blocks, normalized (and clamped) once per call.
    override_block = normalize_tool_options(
        overrides,
        metadata=config_tool_options,
        source="tool_options (plate/label)",
    )
    spec_block = normalize_tool_options(
        job_declared,
        metadata=config_tool_options,
        source="job.tool_options",
    )

    values: dict[str, Any] = {}

    # Iterate tool_options metadata from config (maintains consistent order)
    for option_key in sorted(config_tool_options.keys()):
        option_metadata = config_tool_options[option_key]

        # Determine final value
        # (priority: plate/label block > job_spec > job-config default > None)
        if plt_type in override_block.get(option_key, {}):
            value = override_block[option_key][plt_type]
        elif plt_type in spec_block.get(option_key, {}):
            value = spec_block[option_key][plt_type]
        else:
            # Use job-config default for this plt_type
            default_spec = option_metadata.get("default")
            if default_spec is None:
                continue
            if isinstance(default_spec, dict):
                # Dual default: select based on plt_type
                value = default_spec.get(plt_type)
            else:
                # Legacy single default (for backwards compatibility)
                value = default_spec

        # Skip if value is None (header should be omitted)
        if value is None:
            continue

        param_type = option_metadata.get("type", "bool")

        if param_type == "float":
            values[option_key] = _clamp_float(value, option_key, option_metadata)
        elif param_type == "int":
            values[option_key] = _clamp_int(value, option_key, option_metadata)
        elif param_type == "bool":
            values[option_key] = value
        else:
            logger.warning(f"Unknown tool_option type '{param_type}' for '{option_key}'")

    return values


def generate_tool_option_headers(
    job_spec: Optional[JobSpec],
    job_config: Optional[JobConfig],
    plt_type: str,
    overrides: Optional[Mapping[str, Any]] = None,
) -> list[str]:
    """Generate HPGL header command strings from tool options.

    Resolves the values with :func:`resolve_tool_option_values` (the plate/label
    ``overrides`` block, then the job spec, then the job-config dual defaults for
    ``plt_type``, clamped to the configured ranges) and formats one header per
    option.

    Args:
        job_spec: The resolved job specification (may have tool_options dict);
            ``None`` = the overrides block and the defaults alone.
        job_config: The loaded job-config (with tool_options metadata and defaults).
        plt_type: Either "text" or "borders_holes" to select the dual default.
        overrides: A declared ``tool_options`` mapping (a plate's or label's
            block) layered above the job spec.

    Returns:
        List of HPGL header command strings (e.g., ["VS0.80;", "ZO124,50;"]).
        If job_spec has no tool_options and job_config is None, returns empty list.
    """
    if job_config is None or job_config.defaults.tool_options is None:
        config_tool_options: dict[str, Any] = {}
    else:
        config_tool_options = job_config.defaults.tool_options

    values = resolve_tool_option_values(job_spec, job_config, plt_type, overrides)

    headers = []
    for option_key, value in values.items():
        option_metadata = config_tool_options[option_key]
        param_type = option_metadata.get("type", "bool")
        command = option_metadata.get("command", "")

        if param_type == "float":
            headers.append(_format_float_header(command, value))
        elif param_type == "int":
            headers.append(_format_int_header(command, value))
        elif param_type == "bool":
            headers.append(_format_bool_header(command, value))

    return headers


def _evaluate_option_bound(value: Any, option_key: str, bound_name: str) -> Any:
    """Evaluate a configured ``min``/``max`` bound, which may be an expression.

    Bounds come from ``job-config.json`` and are hand-edited, so
    ``{"min": "1/2"}`` is as readable as ``{"min": 0.5}``. Non-strings are
    returned untouched, so numeric bounds behave exactly as before.

    Args:
        value: The configured bound (number, expression string, or ``None``).
        option_key: The option key, for logging.
        bound_name: ``"min"`` or ``"max"``, for logging.

    Returns:
        The evaluated bound, or ``value`` unchanged when it is not a string.

    Raises:
        ValueError: The bound is not a valid math expression.
    """
    if not isinstance(value, str):
        return value
    try:
        return coerce_number(value)
    except ValueError as exc:
        logger.error(
            f"Tool option '{option_key}' has an invalid {bound_name} bound {value!r}: {exc}"
        )
        raise


def _clamp_float(value: Any, option_key: str, metadata: dict[str, Any]) -> float:
    """Clamp a float value to its configured range.

    A string value is a math expression (``"3/4"`` -> ``0.75``) and a string
    bound is evaluated the same way, so ``job-config.json`` can spell its limits
    as fractions. See :mod:`plt_optimizer.core.expression`.

    Logs a WARNING if the value was out of bounds and had to be clamped.

    Args:
        value: The value to clamp; number, bool, or expression string.
        option_key: The option key (for logging).
        metadata: The option metadata dict (with 'min' and 'max' keys).

    Returns:
        The clamped float value.

    Raises:
        ValueError: The value is not a number and not a valid expression, e.g.
            ``"1/0"``.
    """
    try:
        resolved: Any = coerce_number(value)
        fvalue = float(resolved)
    except (ValueError, TypeError) as exc:
        detail = f" (expression {value!r}: {exc})" if isinstance(value, str) else ""
        logger.error(
            f"Tool option '{option_key}' expected float, got {type(value).__name__}{detail}"
        )
        raise

    min_val = _evaluate_option_bound(metadata.get("min"), option_key, "min")
    max_val = _evaluate_option_bound(metadata.get("max"), option_key, "max")

    if min_val is not None and fvalue < min_val:
        logger.warning(
            f"Tool option '{option_key}' value {fvalue} is below minimum {min_val}; "
            f"clamping to {min_val}"
        )
        return float(min_val)

    if max_val is not None and fvalue > max_val:
        logger.warning(
            f"Tool option '{option_key}' value {fvalue} is above maximum {max_val}; "
            f"clamping to {max_val}"
        )
        return float(max_val)

    return fvalue


def _clamp_int(value: Any, option_key: str, metadata: dict[str, Any]) -> int:
    """Clamp an int value to its configured range.

    A string value is a math expression, evaluated and rounded to the nearest
    integer (``"5/2"`` -> ``3``), matching the integer fields of a job spec; a
    string bound is evaluated too. A literal ``2.5`` keeps its existing
    behaviour (truncation by :func:`int`).

    Logs a WARNING if the value was out of bounds and had to be clamped.

    Args:
        value: The value to clamp; number, bool, or expression string.
        option_key: The option key (for logging).
        metadata: The option metadata dict (with 'min' and 'max' keys).

    Returns:
        The clamped int value.

    Raises:
        ValueError: The value is not a number and not a valid expression.
    """
    try:
        resolved: Any = coerce_to_int(value)
        ivalue: int = int(resolved)
    except (ValueError, TypeError) as exc:
        detail = f" (expression {value!r}: {exc})" if isinstance(value, str) else ""
        logger.error(f"Tool option '{option_key}' expected int, got {type(value).__name__}{detail}")
        raise

    min_val = _evaluate_option_bound(metadata.get("min"), option_key, "min")
    max_val = _evaluate_option_bound(metadata.get("max"), option_key, "max")

    if min_val is not None and ivalue < min_val:
        logger.warning(
            f"Tool option '{option_key}' value {ivalue} is below minimum {min_val}; "
            f"clamping to {min_val}"
        )
        return int(min_val)

    if max_val is not None and ivalue > max_val:
        logger.warning(
            f"Tool option '{option_key}' value {ivalue} is above maximum {max_val}; "
            f"clamping to {max_val}"
        )
        return int(max_val)

    return ivalue


def _format_float_header(command: str, value: float) -> str:
    """Format a float header command.

    For most commands like "VS", the format is "VS{value:.2f};". For some
    commands like "ZU" (z clearance), the value is scaled (e.g., 0.2 -> 200).
    This function uses the command as-is and formats the value with 2 decimal
    places by default (matching existing HPGL output).

    Args:
        command: The HPGL command (e.g., "VS", "VZ", "ZU").
        value: The float value to format.

    Returns:
        The formatted header string (e.g., "VS0.80;").
    """
    # Special handling for commands that need scaling
    if command == "ZU":
        # z clearance: the controller's Z axis is scaled independently of the
        # XY plotter step size. The reference headers prove it: 0.2in ->
        # `ZU200` and 0.3in -> `ZU300` (`examples/plt headers/
        # z clearance *.plt`), i.e. Z_UNITS_PER_INCH = 1000 per inch while XY
        # runs at HPGL_UNITS_PER_INCH = 1016. Do not "fix" this to 1016.
        scaled = int(value * Z_UNITS_PER_INCH)
        return f"{command}{scaled};"
    # Default: format with 2 decimal places (matching HPGL conventions)
    return f"{command}{value:.2f};"


def _format_int_header(command: str, value: int) -> str:
    """Format an int header command.

    Args:
        command: The HPGL command (e.g., "ZO124,", "ZO100,", "ZO105,").
        value: The int value to format.

    Returns:
        The formatted header string (e.g., "ZO124,50;").
    """
    return f"{command}{value};"


def _format_bool_header(command: str, value: bool) -> str:
    """Format a bool header command.

    Args:
        command: The HPGL command (e.g., "ZO123,", "ZO102,", "ZO104,").
        value: The bool value (True -> 1, False -> 0).

    Returns:
        The formatted header string (e.g., "ZO123,1;" or "ZO104,0;").
    """
    int_val = 1 if value else 0
    return f"{command}{int_val};"


def prepend_tool_option_headers(
    plt_content: str,
    job_spec: Optional[JobSpec],
    job_config: Optional[JobConfig],
    plt_type: str,
    overrides: Optional[Mapping[str, Any]] = None,
) -> str:
    """Prepend tool option headers to PLT content.

    Inserts tool option headers after the "IN;" initialization command.
    Works with both line-oriented and single-line HPGL content.

    Args:
        plt_content: The original HPGL PLT content string.
        job_spec: The resolved job specification (``None`` = the plate/label
            ``overrides`` block alone decides the headers).
        job_config: The loaded job-config (with tool_options metadata).
        plt_type: Either "text" or "borders_holes".
        overrides: A declared ``tool_options`` mapping (the plate's block) to
            layer above the job spec.

    Returns:
        The PLT content with tool option headers prepended (after IN;).
    """
    headers = generate_tool_option_headers(job_spec, job_config, plt_type, overrides)

    if not headers:
        # No headers to add; return content as-is
        return plt_content

    # Find the IN; command and insert headers after it
    # PLT content may be all on one line (IN;PA;...) or multi-line
    in_index = plt_content.find("IN;")
    if in_index == -1:
        logger.warning(
            f"Could not find 'IN;' command in {plt_type} PLT content; "
            "tool option headers will not be prepended."
        )
        return plt_content

    # Insert headers after IN;
    header_string = "".join(headers)
    return plt_content[: in_index + 3] + header_string + plt_content[in_index + 3 :]
