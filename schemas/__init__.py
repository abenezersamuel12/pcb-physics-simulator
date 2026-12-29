"""Passive, logic-free shared schemas package.

Per ADR-008 & AGENTS.md: ZERO eager re-exports in __init__.py to guarantee a
strictly acyclic import graph across all 6 bounded subsystems (B1-B6).
Import explicitly from submodules (e.g. `from schemas.board_ir import BoardIR`).
"""
