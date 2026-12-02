"""
Expression-capable numeric field types for the job-schema models

Purpose
-------
Every numeric job parameter accepts a math-expression string --
``width: 5/16``, ``margin: 1/4 + 1/8``, ``count: 3*8`` -- while the models keep
declaring plain ``float``/``int``. These annotations are how that reaches a
pydantic field: the coercion runs immediately before the field's own
validator, so the model, every downstream phase, and every report see a
resolved number.

The evaluation grammar itself lives in :mod:`plt_optimizer.core.expression`
(stdlib-only, import-light, markup-safe); this module is only the pydantic
binding, which is why it is in ``generate/`` and not in ``core/``.

Contract
--------
* ``ExprFloat`` -- ``float`` plus expression strings. ``"5/16"`` validates as
  ``0.3125``.
* ``ExprInt`` -- ``int`` plus expression strings, rounded to the nearest
  integer, halves away from zero (``"5/2"`` -> ``3``). Rounding applies to
  strings only, so a literal ``count: 2.5`` keeps its existing behaviour.
* Non-string input passes through untouched, so every existing spec validates
  exactly as before and pydantic keeps reporting type errors in its own words.
* A bad expression is a field validation error naming the expression and the
  reason, which pydantic prefixes with the field path:
  ``plates.0.width — Value error, "1/0" is not a valid math expression
  (division by zero)``.

The JSON Schema these models generate is widened for editors by
:func:`plt_optimizer.core.expression.widen_numeric_schema`, applied in
``docs/schema/generate_ai_docs.py``; publishing a schema that still says
``number`` only would make ``$schema`` hover validation disagree with what the
pipeline accepts.

Key types:
    ExprFloat: float field annotation accepting math expressions.
    ExprInt: int field annotation accepting math expressions.

Author: PLT-Optimizer Team
"""

from __future__ import annotations

from typing import Annotated

from pydantic import BeforeValidator

from plt_optimizer.core.expression import coerce_number, coerce_to_int

__all__ = ["ExprFloat", "ExprInt"]

#: ``float`` field that also accepts a math-expression string.
ExprFloat = Annotated[float, BeforeValidator(coerce_number)]

#: ``int`` field that also accepts a math-expression string (rounded).
ExprInt = Annotated[int, BeforeValidator(coerce_to_int)]
