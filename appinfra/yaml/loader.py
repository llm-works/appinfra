# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Custom YAML Loader with enhanced key handling and include support.

This module provides the Loader class that extends yaml.SafeLoader to:
1. Automatically convert date and numeric keys to strings
2. Support file inclusion via !include tag
3. Detect circular includes
4. Support configurable merge strategies (replace or merge)
5. Validate secrets via !secret tag
6. Resolve paths via !path tag
7. Read durations and sizes via !duration and !size tags
"""

from __future__ import annotations

import datetime
import os
import re
from collections.abc import Callable, Hashable
from io import StringIO
from pathlib import Path
from typing import Any

import yaml

from ..envelope import Envelope
from ._include import _extract_section_data
from ._utils import _file_exists, _normalize_allowed_paths
from .types import (
    DeepMergeDict,
    DeepMergeWrapper,
    ErrorContext,
    IncludeContext,
    ResetValue,
)
from .units import Kind, Quantity

# Pattern to match !deep *anchor and transform to !deep anchor
# YAML anchors allow alphanumeric, underscore, and hyphen (e.g., &my-defaults)
_DEEP_ANCHOR_PATTERN = re.compile(r"!deep\s+\*([a-zA-Z0-9_-]+)")

# --- Tag chain preprocessing ---
#
# YAML doesn't allow chaining tags on the same node (!secret !env FOO is a
# syntax error). We work around that by rewriting recognized chains to a
# synthetic !chain:source+policy1+policy2 tag before YAML parsing, then
# dispatching via a registry of composer functions.
#
# Both orderings are equivalent — the source is always the tag adjacent to
# the scalar arg, regardless of whether it's written prefix or postfix:
#
#   !secret !env FOO    (prefix)  ─┐
#                                  ├─► !chain:env+secret FOO
#   !env FOO !secret    (postfix) ─┘
#
# Policies are sorted alphabetically in the canonical form for stability.

# Bare tag token, excluding the synthetic !chain: tag itself so that mixed
# ordering (partial re-preprocessing) doesn't nest.
_TAG_TOKEN = r"!(?!chain:)[A-Za-z_][A-Za-z0-9_?-]*"
_QUOTED_OR_BARE = r'(?:"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'|\S+)'

# Chains are single-line — [ \t] avoids gobbling across line boundaries where
# a following ``!include`` on the next line is a separate document-level tag,
# not a chain policy.
_HWS = r"[ \t]"

# Prefix form: 2+ tags, then scalar arg.
_CHAIN_PREFIX_PATTERN = re.compile(
    rf"({_TAG_TOKEN}(?:{_HWS}+{_TAG_TOKEN})+){_HWS}+({_QUOTED_OR_BARE})"
)
# Postfix form: 1 tag, scalar arg, 1+ trailing tags.
_CHAIN_POSTFIX_PATTERN = re.compile(
    rf"({_TAG_TOKEN}){_HWS}+({_QUOTED_OR_BARE})((?:{_HWS}+{_TAG_TOKEN})+)"
)
_TAG_TOKEN_RE = re.compile(_TAG_TOKEN)


TagChainComposer = Callable[["Loader", yaml.Node], Any]
_TAG_CHAINS: dict[tuple[str, frozenset[str]], TagChainComposer] = {}


def register_chain(
    source: str, *policies: str
) -> Callable[[TagChainComposer], TagChainComposer]:
    """Register a composer for a specific (source, policies) tag chain.

    Only registered chains are legal; unknown chains raise at parse time with
    a listing of supported chains.
    """

    def decorator(fn: TagChainComposer) -> TagChainComposer:
        key = (source, frozenset(policies))
        if key in _TAG_CHAINS:
            raise ValueError(f"Tag chain already registered: {key}")
        _TAG_CHAINS[key] = fn
        return fn

    return decorator


def _canonical_chain_suffix(source: str, policies: list[str]) -> str:
    """Encode (source, policies) as the canonical !chain: suffix."""
    return "+".join([source] + sorted(policies))


def _sub_prefix(m: re.Match[str]) -> str:
    """Substitution callback for prefix-form chains."""
    tags = [t[1:] for t in _TAG_TOKEN_RE.findall(m.group(1))]
    arg = m.group(2)
    source, policies = tags[-1], tags[:-1]
    return f"!chain:{_canonical_chain_suffix(source, policies)} {arg}"


def _sub_postfix(m: re.Match[str]) -> str:
    """Substitution callback for postfix-form chains."""
    source = m.group(1)[1:]
    arg = m.group(2)
    policies = [t[1:] for t in _TAG_TOKEN_RE.findall(m.group(3))]
    return f"!chain:{_canonical_chain_suffix(source, policies)} {arg}"


# Pattern to detect a YAML value that starts with a quote (scalar value is quoted).
# Matches: colon, optional space, then opening quote. The entire value is literal.
_QUOTED_VALUE_LINE = re.compile(r'^([^:]*:[ \t]*)(["\'])(.*)$')


def _rewrite_line(line: str) -> str:
    """Rewrite tag chains in a single line, protecting fully-quoted values."""
    m = _QUOTED_VALUE_LINE.match(line)
    if m:
        prefix, quote, rest = m.groups()
        close_idx = _find_closing_quote(rest, quote)
        if close_idx is not None:
            return line
    line = _CHAIN_PREFIX_PATTERN.sub(_sub_prefix, line)
    return _CHAIN_POSTFIX_PATTERN.sub(_sub_postfix, line)


def _find_closing_quote(s: str, quote: str) -> int | None:
    """Find the index of the closing quote, handling escapes."""
    i = 0
    while i < len(s):
        if s[i] == "\\":
            i += 2
        elif s[i] == quote:
            return i
        else:
            i += 1
    return None


def preprocess_tag_chains(content: str) -> str:
    """Rewrite prefix- and postfix-form tag chains to canonical !chain: form.

    Prefix runs first so that ``!P !SOURCE ARG`` isn't mis-parsed by the
    postfix regex when adjacent to unrelated content. The ``!chain:`` synthetic
    tag is excluded from ``_TAG_TOKEN``, so a second pass over already-rewritten
    input is a no-op.

    Lines where the YAML value starts with a quote are protected — the entire
    scalar is literal, so any tag-like patterns inside are not rewritten.
    """
    lines = content.split("\n")
    return "\n".join(_rewrite_line(line) for line in lines)


def preprocess_deep_tags(content: str) -> str:
    """
    Preprocess !deep syntax and tag chains to valid YAML.

    Transforms:
    - !deep *anchor -> !deep anchor  (tag before alias not valid YAML)
    - Tag chains (!P !SOURCE ARG or !SOURCE ARG !P) -> !chain:source+policies ARG
    """
    content = _DEEP_ANCHOR_PATTERN.sub(r"!deep \1", content)
    return preprocess_tag_chains(content)


class Loader(yaml.SafeLoader):
    """
    Custom YAML loader with automatic key type conversion and include support.

    Extends the safe YAML loader to:
    1. Automatically convert date and numeric keys to strings
    2. Support file inclusion via !include tag
    3. Detect circular includes
    4. Support configurable merge strategies (replace or merge)
    5. Support deep merging via !deep tag with anchors

    Example:
        # In your YAML file:
        database:
          connection: !include "./db_config.yaml"

        # Deep merge with anchors:
        templates:
          defaults: &defaults
            nested: {a: 1, b: 2}

        config:
          <<: !deep *defaults
          nested: {c: 3}   # Results in nested: {a: 1, b: 2, c: 3}

        # Load with the appinfra yaml module:
        from . import load
        with open('config.yaml') as f:
            config = load(f, current_file=Path('config.yaml'))
    """

    def __init__(
        self,
        stream: Any,
        current_file: Path | None = None,
        include_chain: set[Path] | None = None,
        merge_strategy: str = "replace",
        track_sources: bool = False,
        origin: Path | None = None,
        max_include_depth: int = 10,
        env_overrides: dict[str, str] | None = None,
        allowed_paths: list[Path | str] | None = None,
        keep_quantities: bool = False,
    ) -> None:
        """
        Initialize the loader with include support.

        Args:
            stream: YAML stream to load
            current_file: Path to the current file being loaded (for relative includes)
            include_chain: Set of files in the current include chain (for circular detection)
            merge_strategy: Strategy for merging includes - "replace" or "merge"
            track_sources: If True, track source file for each value (for path resolution)
            origin: Optional include boundary. Relative `!include*` paths
                are bounded to this directory; absolute (or tilde-expanded)
                `!include*` paths are permitted only when they resolve
                inside it (or match `allowed_paths` below).
            max_include_depth: Maximum allowed depth for nested includes (default: 10)
            env_overrides: Optional explicit name→value map applied during
                include-time `${var}` substitution. Used by Config to inject
                its INFRA_* overrides so URL strings pick up env values.
                Standalone callers leave this None.
            allowed_paths: Optional list of specific absolute paths that
                `!include*` may reach. Each entry is expanded (~) and
                resolved once at loader init. Applies only to absolute /
                tilde-expanded includes — relative includes stay bound to
                `origin`. Use for narrow user-overlay patterns (e.g.
                `["~/.myapp.yaml"]`). Absolute includes that are neither in
                this list nor inside `origin` are denied. `!path` is
                untouched — it remains a value-marshalling tag, not a load-
                time resource read.
            keep_quantities: If True, a `!duration` or `!size` value loads as a
                `Quantity` that keeps its kind, not as its number.
        """
        super().__init__(stream)
        self.current_file = current_file
        self.include_chain = include_chain if include_chain is not None else set()
        self.merge_strategy = merge_strategy
        self.track_sources = track_sources
        self.origin = origin.resolve() if origin else None
        self.max_include_depth = max_include_depth
        self.env_overrides = env_overrides
        self.allowed_paths = _normalize_allowed_paths(allowed_paths)
        self.keep_quantities = keep_quantities
        self.source_map: dict[str, Path | None] = {}
        # Stack to track current config path during construction
        self._path_stack: list[Any] = []
        self._pending_include_maps: dict[
            int, dict[str, Path | None]
        ] = {}  # Temp storage for include source maps
        self._anchor_nodes: dict[str, yaml.Node] = {}  # Track anchors for !deep lookup
        # Intern table for Python values whose str() is not a round-trippable
        # form (Envelope masks to "***"). _value_to_node parks the object here
        # under a token and emits a !__literal__ ScalarNode; literal_constructor
        # resolves the token back to the original instance.
        self._literal_values: dict[str, Any] = {}
        self._literal_node_ids: set[int] = set()

    # At runtime anchor is str | None. types-PyYAML before 6.0.12.20261229 defines
    # it as dict[Any, Node]; unused-ignore is for the versions that have it right.
    def compose_mapping_node(  # type: ignore[override, unused-ignore]
        self, anchor: str | None
    ) -> yaml.MappingNode:
        """Compose a mapping node, tracking anchors for !deep tag support."""
        node = super().compose_mapping_node(anchor)  # type: ignore[arg-type, unused-ignore]
        if anchor:
            self._anchor_nodes[anchor] = node
        return node

    def compose_sequence_node(  # type: ignore[override, unused-ignore]
        self, anchor: str | None
    ) -> yaml.SequenceNode:
        """Compose a sequence node, tracking anchors for !deep tag support."""
        node = super().compose_sequence_node(anchor)  # type: ignore[arg-type, unused-ignore]
        if anchor:
            self._anchor_nodes[anchor] = node
        return node

    def compose_scalar_node(  # type: ignore[override, unused-ignore]
        self, anchor: str | None
    ) -> yaml.ScalarNode:
        """Compose a scalar node, tracking anchors for !deep tag support."""
        node = super().compose_scalar_node(anchor)  # type: ignore[arg-type, unused-ignore]
        if anchor:
            self._anchor_nodes[anchor] = node
        return node

    def _convert_key_to_string(self, key: Any) -> Any:
        """
        Convert date and numeric keys to strings.

        Args:
            key: Key to convert

        Returns:
            Converted key (string if date/numeric, otherwise unchanged)
        """
        if (
            isinstance(key, datetime.date)
            or not isinstance(key, bool)
            and isinstance(key, (int, float))
        ):
            return str(key)
        return key

    def _convert_mapping_keys(self, mapping: dict[Any, Any]) -> dict[Any, Any]:
        """
        Convert all date and numeric keys in a mapping to strings.

        Args:
            mapping: Mapping to process

        Returns:
            Mapping with converted keys
        """
        for key in list(mapping.keys()):
            converted_key = self._convert_key_to_string(key)
            if converted_key != key:
                mapping[converted_key] = mapping.pop(key)
        return mapping

    def _build_config_path(self, key: str) -> str:
        """
        Build full config path from current stack and key.

        Args:
            key: Current key

        Returns:
            Full dotted path (e.g., "section.subsection.key")
        """
        if self._path_stack:
            return ".".join(self._path_stack + [str(key)])
        return str(key)

    def _construct_value_with_tracking(
        self, value_node: yaml.Node, full_path: str
    ) -> Any:
        """
        Construct value from node and track sources for lists.

        Args:
            value_node: YAML node to construct
            full_path: Full config path for this value

        Returns:
            Constructed value
        """
        if isinstance(value_node, yaml.MappingNode):
            # Push key onto stack for nested mappings
            key = full_path.split(".")[-1]
            self._path_stack.append(key)
            value = self.construct_object(value_node, deep=True)
            self._path_stack.pop()
            return value

        if isinstance(value_node, yaml.SequenceNode):
            # Track list items with indexed paths
            value = self.construct_sequence(value_node, deep=True)
            for idx in range(len(value)):
                item_path = f"{full_path}[{idx}]"
                self.source_map[item_path] = self.current_file
            return value

        # Scalar or !include tag
        return self.construct_object(value_node, deep=True)

    def _merge_include_source_maps(self, value: Any, full_path: str) -> None:
        """
        Merge pending include source maps into main source map.

        Args:
            value: Value that might have come from an include
            full_path: Full config path where this value is located
        """
        value_id = id(value)
        if value_id in self._pending_include_maps:
            included_map = self._pending_include_maps.pop(value_id)
            for inc_key, inc_source in included_map.items():
                prefixed_key = f"{full_path}.{inc_key}"
                self.source_map[prefixed_key] = inc_source

    def _should_use_simple_construction(self, node: Any) -> bool:
        """Check if simple construction should be used (non-tracking mode or test data)."""
        # Non-tracking mode or missing node value
        if not self.track_sources or not hasattr(node, "value") or not node.value:
            return True

        # Test data check (not real YAML nodes)
        first_item = node.value[0] if node.value else None
        return bool(first_item and not isinstance(first_item[0], yaml.Node))

    def _process_mapping_key_value(
        self, key_node: Any, value_node: Any
    ) -> tuple[Any, Any]:
        """Process a single key-value pair with source tracking."""
        # Construct and convert key
        key = self.construct_object(key_node, deep=False)
        key = self._convert_key_to_string(key)

        # Build full path and record source
        full_path = self._build_config_path(key)
        self.source_map[full_path] = self.current_file

        # Construct value with proper tracking
        value = self._construct_value_with_tracking(value_node, full_path)

        # Merge any included source maps
        self._merge_include_source_maps(value, full_path)

        return key, value

    def construct_mapping(self, node: Any, deep: bool = False) -> dict[Hashable, Any]:
        """
        Construct a mapping with automatic key conversion and source tracking.

        Converts date and numeric keys to strings to ensure consistent
        key types in the resulting mapping. Optionally tracks source file
        for each key-value pair.

        Args:
            node: YAML node to construct
            deep: Whether to construct nested structures deeply

        Returns:
            dict: Mapping with converted keys
        """
        # Use simple construction for non-tracking mode or test data
        if self._should_use_simple_construction(node):
            mapping = super().construct_mapping(node, deep=deep)
            return self._convert_mapping_keys(mapping)

        # Handle YAML merge keys (<<: *anchor) before processing.
        # flatten_mapping expands merge keys into regular key-value pairs.
        if isinstance(node, yaml.MappingNode):
            self.flatten_mapping(node)

        # Real YAML parsing with source tracking
        mapping = {}
        for key_node, value_node in node.value:
            key, value = self._process_mapping_key_value(key_node, value_node)
            mapping[key] = value

        return mapping

    def _resolve_include_path(
        self, include_path_str: str, ctx: IncludeContext
    ) -> tuple[Path, bool]:
        """
        Resolve include path to absolute path.

        Tilde is expanded unconditionally (parity with !path). This is a UX
        affordance — the expanded path still has to satisfy the origin
        guard or match an entry in `allowed_paths`.

        Args:
            include_path_str: Path string from !include tag
            ctx: Include context for error reporting

        Returns:
            Tuple of (resolved absolute path, was_absolute) where was_absolute
            is True when the original include string was absolute (either a
            leading `/` or a `~` that tilde-expanded to one). The flag drives
            the two-shape authorization contract in
            `_check_origin_security`.

        Raises:
            yaml.YAMLError: If relative path cannot be resolved
        """
        include_path = Path(os.path.expanduser(include_path_str))
        was_absolute = include_path.is_absolute()

        if not was_absolute:
            # Relative path - resolve from current file's directory
            if ctx.current_file is None:
                raise yaml.YAMLError(
                    f"Cannot resolve relative include path '{include_path_str}' "
                    f"without a current file context ({ctx.format_location()})"
                )
            return (ctx.current_file.parent / include_path).resolve(), False

        return include_path.resolve(), True

    def _check_origin_security(
        self, include_path: Path, ctx: IncludeContext, was_absolute: bool
    ) -> None:
        """Enforce the include-authorization contract.

        Relative includes are bounded to origin when it is set and
        unbounded otherwise (the YAML author owns the file's layout).
        Absolute or tilde-expanded includes follow stricter rules: when
        `allowed_paths` is set they must appear in it or resolve inside
        origin; when only origin is set they must resolve
        inside it; when neither is set no boundary is enforced.
        """
        if not was_absolute:
            self._authorize_relative_include(include_path, ctx)
            return
        self._authorize_absolute_include(include_path, ctx)

    def _authorize_relative_include(
        self, include_path: Path, ctx: IncludeContext
    ) -> None:
        if ctx.origin is None:
            return
        try:
            include_path.relative_to(ctx.origin)
        except (ValueError, TypeError):
            location = ctx.format_location()
            raise yaml.YAMLError(
                f"Security: Include path '{include_path}' is outside origin "
                f"'{ctx.origin}'. This could be a path traversal "
                f"attack. ({location})"
            )

    def _authorize_absolute_include(
        self, include_path: Path, ctx: IncludeContext
    ) -> None:
        if include_path in ctx.allowed_paths:
            return
        inside_root = self._include_inside_origin(include_path, ctx)
        if inside_root:
            return
        if ctx.origin is None and not ctx.allowed_paths:
            return
        self._raise_absolute_not_authorized(include_path, ctx)

    def _include_inside_origin(self, include_path: Path, ctx: IncludeContext) -> bool:
        if ctx.origin is None:
            return False
        try:
            include_path.relative_to(ctx.origin)
        except (ValueError, TypeError):
            return False
        return True

    def _raise_absolute_not_authorized(
        self, include_path: Path, ctx: IncludeContext
    ) -> None:
        location = ctx.format_location()
        if ctx.allowed_paths:
            raise yaml.YAMLError(
                f"Security: Absolute include path '{include_path}' is not "
                f"authorized. Add it to allowed_paths, or place it inside "
                f"origin. ({location})"
            )
        raise yaml.YAMLError(
            f"Security: Include path '{include_path}' is outside origin "
            f"'{ctx.origin}'. This could be a path traversal attack. "
            f"({location})"
        )

    def _validate_include(
        self,
        include_path: Path,
        ctx: IncludeContext,
        was_absolute: bool,
        optional: bool = False,
    ) -> bool:
        """
        Validate include path for circular dependencies, existence, and security.

        Returns:
            True if file exists and passes validation, False if optional and missing.
        """
        location = ctx.format_location()

        # Check for circular includes
        if include_path in ctx.include_chain:
            chain_str = " -> ".join(str(f) for f in ctx.include_chain)
            raise yaml.YAMLError(
                f"Circular include detected: {chain_str} -> {include_path} ({location})"
            )

        # Authorization check must happen before existence check to avoid
        # leaking file existence info for paths outside the authorized surface
        self._check_origin_security(include_path, ctx, was_absolute)

        if optional and not _file_exists(include_path):
            return False
        if not optional and not _file_exists(include_path):
            raise yaml.YAMLError(f"Include file not found: {include_path} ({location})")
        return True

    def _store_include_source_map(self, data: Any, loader: Loader) -> None:
        """Store source map from included file for later merging (complex types only)."""
        if not self.track_sources or not hasattr(loader, "source_map"):
            return
        # Only store for complex types to avoid id() collisions on interned scalars
        if isinstance(data, (dict, list)):
            self._pending_include_maps[id(data)] = loader.source_map

    def _load_included_file(self, include_path: Path, ctx: IncludeContext) -> Any:
        """
        Load and parse included YAML file.

        Args:
            include_path: Path to the included file
            ctx: Include context for error reporting

        Returns:
            Parsed data from included file

        Raises:
            yaml.YAMLError: If include depth exceeds max_include_depth
        """
        new_chain = ctx.include_chain | {include_path}
        self._check_include_depth(new_chain, ctx)

        with open(include_path, encoding="utf-8") as f:
            content = preprocess_deep_tags(f.read())
            included_loader = Loader(
                StringIO(content),
                current_file=include_path,
                include_chain=set(new_chain),
                merge_strategy=self.merge_strategy,
                track_sources=self.track_sources,
                origin=ctx.origin,
                max_include_depth=ctx.max_include_depth,
                env_overrides=self.env_overrides,
                allowed_paths=list(ctx.allowed_paths),
                keep_quantities=self.keep_quantities,
            )
            try:
                included_data = included_loader.get_single_data()
                self._store_include_source_map(included_data, included_loader)
            finally:
                included_loader.dispose()

        return included_data

    def _check_include_depth(self, chain: frozenset[Path], ctx: IncludeContext) -> None:
        """Raise yaml.YAMLError if *chain* is longer than max_include_depth."""
        if len(chain) > ctx.max_include_depth:
            chain_str = " -> ".join(str(p) for p in chain)
            raise yaml.YAMLError(
                f"Include depth exceeds maximum of {ctx.max_include_depth}. "
                f"This could indicate deeply nested or recursive includes. "
                f"Include chain: {chain_str} ({ctx.format_location()})"
            )

    def _extract_section_from_data(
        self, data: Any, section_path: str, ctx: IncludeContext
    ) -> Any:
        """
        Extract a specific section from loaded data using dot notation.

        Delegates to the shared _extract_section_data helper.

        Args:
            data: Loaded YAML data (typically a dict)
            section_path: Dot-separated path to section (e.g., "pgserver" or "database.postgres")
            ctx: Include context for error reporting

        Returns:
            Data at the specified section path

        Raises:
            yaml.YAMLError: If section path is invalid or not found
        """
        return _extract_section_data(
            data,
            section_path,
            ctx.format_location(),
            env_overrides=self.env_overrides,
        )

    def _create_error_context(self, node: Any) -> ErrorContext:
        """Create an ErrorContext from the current loader state and node position."""
        line = node.start_mark.line if node.start_mark else None
        column = node.start_mark.column if node.start_mark else None
        return ErrorContext(
            current_file=self.current_file,
            line=line,
            column=column,
        )

    def _create_include_context(self, node: Any) -> IncludeContext:
        """Create an IncludeContext from the current loader state and node position."""
        line = node.start_mark.line if node.start_mark else None
        column = node.start_mark.column if node.start_mark else None
        return IncludeContext(
            current_file=self.current_file,
            line=line,
            column=column,
            include_chain=frozenset(self.include_chain),
            origin=self.origin,
            max_include_depth=self.max_include_depth,
            allowed_paths=self.allowed_paths,
        )

    def _construct_include(self, node: Any, optional: bool = False) -> Any:
        """
        Core include logic shared by !include and !include? constructors.

        Args:
            node: YAML node containing the include path
            optional: If True, return DeepMergeDict({}) for missing files

        Returns:
            Content from the included file wrapped in DeepMergeDict,
            or DeepMergeDict({}) if optional and missing
        """
        # Create context for error reporting
        ctx = self._create_include_context(node)

        # Parse include path and optional section anchor
        include_spec = self.construct_scalar(node)

        # Split on '#' to separate file path from section path
        if "#" in include_spec:
            include_path_str, section_path = include_spec.split("#", 1)
        else:
            include_path_str = include_spec
            section_path = ""

        # Simple pipeline: resolve → validate → load → extract section
        include_path, was_absolute = self._resolve_include_path(include_path_str, ctx)

        # Validation returns False for optional missing files
        file_exists = self._validate_include(
            include_path, ctx, was_absolute, optional=optional
        )
        if not file_exists:
            return DeepMergeDict({})  # Consistent wrapping for missing optional

        data = self._load_included_file(include_path, ctx)

        # Extract specific section if requested
        if section_path:
            data = self._extract_section_from_data(data, section_path, ctx)

        return self._wrap_include_for_deep_merge(data)

    def include_constructor(self, node: Any) -> Any:
        """
        Construct included content from !include tag.

        Supports:
        - Relative paths (resolved from current file's directory)
        - Absolute paths
        - Circular dependency detection
        - Recursive includes
        - Section anchors (e.g., "config.yaml#database.postgres")

        Args:
            node: YAML node containing the include path

        Returns:
            Content from the included file (or specific section if anchor specified)

        Raises:
            yaml.YAMLError: If circular include detected, file not found, or section not found

        Examples:
            !include "database.yaml"              # Include entire file
            !include "config.yaml#database"       # Include only 'database' section
            !include "config.yaml#app.settings"   # Include nested 'app.settings' section
        """
        return self._construct_include(node, optional=False)

    def include_optional_constructor(self, node: Any) -> Any:
        """
        Construct included content from !include? tag (optional include).

        Same as !include, but returns {} if the file is missing instead of raising.
        Syntax errors in existing files still raise.

        Args:
            node: YAML node containing the include path

        Returns:
            Content from the included file, or {} if file is missing

        Raises:
            yaml.YAMLError: If circular include detected, syntax error, or section not found

        Examples:
            !include? ".env.yaml"                  # Returns {} if missing
            !include? "local.yaml#overrides"       # Returns {} if file missing
        """
        return self._construct_include(node, optional=True)

    def _wrap_include_for_deep_merge(self, data: Any) -> Any:
        """Wrap dict data in DeepMergeDict and update source map tracking."""
        if not isinstance(data, dict):
            return data
        original_id = id(data)
        wrapped = DeepMergeDict(data)
        # Update source map key to use wrapped object's id
        if original_id in self._pending_include_maps:
            self._pending_include_maps[id(wrapped)] = self._pending_include_maps.pop(
                original_id
            )
        return wrapped

    def _construct_deep_include(
        self, node: Any, optional: bool = False
    ) -> DeepMergeWrapper:
        """
        Core logic for !deep-include and !deep-include? constructors.

        Loads include and wraps in DeepMergeWrapper with override=True,
        so included values win over document values.
        """
        ctx = self._create_include_context(node)
        include_spec = self.construct_scalar(node)

        if "#" in include_spec:
            include_path_str, section_path = include_spec.split("#", 1)
        else:
            include_path_str = include_spec
            section_path = ""

        include_path, was_absolute = self._resolve_include_path(include_path_str, ctx)
        file_exists = self._validate_include(
            include_path, ctx, was_absolute, optional=optional
        )
        if not file_exists:
            return DeepMergeWrapper({}, override=True)

        data = self._load_included_file(include_path, ctx)
        if section_path:
            data = self._extract_section_from_data(data, section_path, ctx)

        if not isinstance(data, dict):
            raise yaml.YAMLError(
                f"!deep !include requires a mapping, got {type(data).__name__} "
                f"({ctx.format_location()})"
            )
        return DeepMergeWrapper(data, override=True)

    def chain_constructor(self, tag_suffix: str, node: Any) -> Any:
        """Dispatch a !chain: tag to the composer registered for its (source, policies).

        The ``tag_suffix`` is ``source+policy1+policy2...`` with policies sorted
        alphabetically, matching the canonical form emitted by preprocessing.
        """
        parts = tag_suffix.split("+")
        source, policies = parts[0], frozenset(parts[1:])
        composer = _TAG_CHAINS.get((source, policies))
        if composer is None:
            ctx = self._create_error_context(node)
            supported = sorted(
                "!" + s + "".join(f" !{p}" for p in sorted(ps)) for s, ps in _TAG_CHAINS
            )
            raise yaml.YAMLError(
                f"Unsupported tag chain: source=!{source}, "
                f"policies={{{', '.join(f'!{p}' for p in sorted(policies))}}} "
                f"({ctx.format_location()}). "
                f"Supported chains: {supported}"
            )
        return composer(self, node)

    def secret_constructor(self, node: Any) -> str:
        """
        Reject solo ``!secret`` — always raises.

        ``!secret`` only carries meaning inside a chain: ``!env VAR !secret``
        (or the reversed ``!secret !env VAR``) resolves the variable and
        returns an ``Envelope`` that stays masked in logs. Solo ``!secret X``
        would silently return a plain ``str`` that leaks unmasked, so it's
        rejected at parse time.
        """
        ctx = self._create_error_context(node)
        raise yaml.YAMLError(
            f"Solo `!secret` is not supported ({ctx.format_location()}). "
            "Use `!env VAR !secret` (or `!secret !env VAR`) to resolve VAR "
            "and wrap the result in an Envelope."
        )

    def path_constructor(self, node: Any) -> str:
        """
        Construct resolved path from !path tag.

        Expands ~ to home directory and resolves relative paths from the
        current file's directory. Returns the resolved path as a string.

        Args:
            node: YAML node containing the path

        Returns:
            Resolved absolute path as string

        Raises:
            yaml.YAMLError: If relative path cannot be resolved without file context

        Example:
            models_dir: !path ../.models          # Resolves relative to config file
            data_dir: !path /absolute/path        # Absolute paths unchanged
            home_dir: !path ~/data                # Expands ~ to home directory
        """
        path_str: str = self.construct_scalar(node)
        path = Path(path_str).expanduser()

        if not path.is_absolute():
            if self.current_file is None:
                ctx = self._create_error_context(node)
                raise yaml.YAMLError(
                    f"Cannot resolve relative path '{path_str}' without a current file context "
                    f"({ctx.format_location()})"
                )
            path = (self.current_file.parent / path).resolve()
        else:
            path = path.resolve()

        return str(path)

    def duration_constructor(self, node: Any) -> Quantity | float | int:
        """``!duration 1.5h``: float seconds; a number is seconds already."""
        return self._quantity("duration", self.construct_scalar(node), node)

    def size_constructor(self, node: Any) -> Quantity | float | int:
        """``!size 256KB``: int bytes, KB being 1024; a number is bytes already."""
        return self._quantity("size", self.construct_scalar(node), node)

    def _quantity(self, kind: Kind, text: str, node: Any) -> Quantity | float | int:
        """The *kind* of quantity *text* gives, as its number unless the loader
        keeps quantities; YAMLError at *node* if none."""
        try:
            quantity = Quantity.parse(kind, text)
        except ValueError as e:
            ctx = self._create_error_context(node)
            raise yaml.YAMLError(f"!{kind}: {e} ({ctx.format_location()})") from None
        assert quantity.value is not None  # parsed from text: always a number
        return quantity if self.keep_quantities else quantity.value

    def reset_constructor(self, node: Any) -> Any:
        """
        Construct value from !reset tag to bypass deep merging.

        When deep merge is active (via !include or !deep), marks this value
        to completely replace inherited values instead of merging.

        Note: Returns the raw value, not wrapped. The !reset tag is detected
        by checking node.tag in _process_deep_merge_pairs.

        Args:
            node: YAML node containing the value to use as replacement

        Returns:
            The replacement value (unwrapped)

        Example:
            # base.yaml: options: {a: 1, b: 2}
            config:
              <<: !include "base.yaml"
              options: !reset {c: 3}     # Replaces entirely: {c: 3}
              # Without !reset: {a: 1, b: 2, c: 3}
        """
        # Construct the value directly without the !reset tag
        # Temporarily clear the tag so we use default constructors
        original_tag = node.tag
        node.tag = None
        try:
            return self._construct_node_directly(node)
        finally:
            node.tag = original_tag

    def deep_constructor(self, node: Any) -> DeepMergeWrapper:
        """
        Construct a DeepMergeWrapper from !deep tag for deep merging.

        When used with YAML merge keys (<<), signals that the referenced
        data should be deep-merged instead of shallow-merged.

        Supports two syntaxes:
        1. !deep *anchor  - Reference an anchor (preprocessed to !deep anchor)
        2. !deep {inline: mapping} - Inline mapping

        Args:
            node: YAML node (scalar with anchor name, or a mapping node)

        Returns:
            DeepMergeWrapper containing the resolved data

        Raises:
            yaml.YAMLError: If the resolved data is not a mapping or anchor not found

        Example:
            templates:
              defaults: &defaults
                nested:
                  a: 1
                  b: 2

            config:
              <<: !deep *defaults
              nested:
                c: 3   # Results in nested: {a: 1, b: 2, c: 3}
        """
        ctx = self._create_error_context(node)

        # Handle scalar node: anchor name lookup (from preprocessed !deep *anchor)
        if isinstance(node, yaml.ScalarNode):
            anchor_name = self.construct_scalar(node)

            if anchor_name not in self._anchor_nodes:
                raise yaml.YAMLError(
                    f"!deep references unknown anchor '{anchor_name}'. "
                    f"Available anchors: {list(self._anchor_nodes.keys())} "
                    f"({ctx.format_location()})"
                )

            anchor_node = self._anchor_nodes[anchor_name]
            # Construct directly to bypass cache (anchor may be mid-construction)
            data = self._construct_node_directly(anchor_node)
        else:
            # Handle mapping or other nodes directly
            data = self._construct_node_directly(node)

        # Wrap in DeepMergeWrapper - it validates that data is a dict
        try:
            return DeepMergeWrapper(data)
        except TypeError as e:
            raise yaml.YAMLError(f"{e} ({ctx.format_location()})")

    def _construct_node_directly(self, node: yaml.Node) -> Any:
        """
        Construct a node directly, bypassing the constructed_objects cache.

        This is needed for !deep tag when referencing anchors that may be
        mid-construction (cached with empty dict due to circular ref handling).

        Args:
            node: YAML node to construct

        Returns:
            Constructed Python value (wrapped in ResetValue if !reset tag)
        """
        # Handle !reset tag - wrap result in ResetValue for deep_merge to handle
        if node.tag == "!reset":
            # For scalars, resolve implicit tag (e.g., "0" -> int, "true" -> bool)
            # For mappings/sequences, None works fine (uses default map/seq constructor)
            if isinstance(node, yaml.ScalarNode):
                node.tag = self.resolve(yaml.ScalarNode, node.value, (True, False))
            else:
                node.tag = None  # type: ignore[assignment]  # PyYAML accepts None at runtime
            try:
                value = self._construct_node_inner(node)
            finally:
                node.tag = "!reset"
            return ResetValue(value)

        return self._construct_node_inner(node)

    def _construct_node_inner(self, node: yaml.Node) -> Any:
        """Inner construction logic for _construct_node_directly."""
        if isinstance(node, yaml.MappingNode):
            # Don't call flatten_mapping here - we want raw data
            pairs = []
            for key_node, value_node in node.value:
                key = self.construct_object(key_node, deep=False)
                value = self._construct_node_directly(value_node)
                pairs.append((key, value))
            return dict(pairs)
        if isinstance(node, yaml.SequenceNode):
            return [self._construct_node_directly(item) for item in node.value]
        # Scalar - use normal construction
        return self.construct_object(node, deep=False)

    def flatten_mapping(self, node: yaml.MappingNode) -> None:
        """
        Flatten merge keys (<<) with support for deep merging via !deep tag.

        Extends the default YAML merge key behavior to support deep merging
        when the merge value is wrapped in a DeepMergeWrapper (via !deep tag).

        Standard YAML merge (<<: *anchor) does shallow merge - nested dicts
        are completely replaced. With !deep tag (<<: !deep *anchor), nested
        dicts are recursively merged.

        Override mode (!deep !include): included values win over document values.

        Algorithm flow (distributed across helper methods):
          1. _extract_merge_keys: Scan pairs, separate merge keys from regular keys.
             Build merge_base (document wins) and override_base (include wins).
          2. _process_deep_merge_pairs: For keys in both regular pairs and bases,
             perform deep merge. Document keys merge with merge_base, then override_base
             applies on top.
          3. _build_final_pairs: Assemble final node.value from bases + merged + remaining.

        Args:
            node: YAML MappingNode to process
        """
        # Import here to avoid circular import
        from . import deep_merge as deep_merge_func

        merge_base, override_base, has_deep_merge, regular_pairs = (
            self._extract_merge_keys(node, deep_merge_func)
        )

        regular_dict, new_regular_pairs = self._process_deep_merge_pairs(
            regular_pairs, merge_base, override_base, has_deep_merge, deep_merge_func
        )

        node.value = self._build_final_pairs(
            merge_base, override_base, regular_dict, new_regular_pairs, regular_pairs
        )

    def _extract_merge_keys(
        self, node: yaml.MappingNode, deep_merge_func: Any
    ) -> tuple[dict[str, Any], dict[str, Any], bool, list[tuple[yaml.Node, yaml.Node]]]:
        """Extract merge key values and separate regular pairs.

        Returns:
            Tuple of (merge_base, override_base, has_deep_merge, regular_pairs).
            merge_base: values from regular merge keys (document wins)
            override_base: values from override merge keys (include wins)
        """
        merge_base: dict[str, Any] = {}
        override_base: dict[str, Any] = {}
        has_deep_merge = False
        regular_pairs: list[tuple[yaml.Node, yaml.Node]] = []

        for key_node, value_node in node.value:
            if self._is_merge_key(key_node):
                is_deep = self._process_merge_value(
                    value_node, merge_base, override_base, deep_merge_func
                )
                if is_deep:
                    has_deep_merge = True
            else:
                regular_pairs.append((key_node, value_node))

        return merge_base, override_base, has_deep_merge, regular_pairs

    def _process_merge_value(
        self,
        value_node: yaml.Node,
        merge_base: dict[str, Any],
        override_base: dict[str, Any],
        deep_merge_func: Any,
    ) -> bool:
        """Process a merge key value, returning True if deep merge was used."""
        has_deep = False

        # <<: !deep [*a, *b] - apply deep merge to all items
        if isinstance(value_node, yaml.SequenceNode) and value_node.tag == "!deep":
            for subnode in value_node.value:
                data = self._construct_node_directly(subnode)
                if isinstance(data, dict):
                    self._apply_merge_value(
                        DeepMergeWrapper(data),
                        merge_base,
                        override_base,
                        deep_merge_func,
                    )
            return True

        # <<: [*a, *b] or <<: [*a, !deep *b]
        if isinstance(value_node, yaml.SequenceNode):
            for subnode in value_node.value:
                merge_value = self._construct_merge_item(subnode)
                self._apply_merge_value(
                    merge_value, merge_base, override_base, deep_merge_func
                )
                if isinstance(merge_value, (DeepMergeWrapper, DeepMergeDict)):
                    has_deep = True
            return has_deep

        # Single value: <<: *anchor or <<: !deep *anchor or <<: !include
        merge_value = self._construct_merge_item(value_node)
        self._apply_merge_value(merge_value, merge_base, override_base, deep_merge_func)
        return isinstance(merge_value, (DeepMergeWrapper, DeepMergeDict))

    def _construct_merge_item(self, node: yaml.Node) -> Any:
        """Construct a merge item, handling !deep tag specially."""
        if node.tag == "!deep":
            # !deep anchor_name - look up anchor and wrap in DeepMergeWrapper
            if isinstance(node, yaml.ScalarNode):
                anchor_name = self.construct_scalar(node)
                if anchor_name in self._anchor_nodes:
                    data = self._construct_node_directly(
                        self._anchor_nodes[anchor_name]
                    )
                    return self._wrap_deep_merge(data, node)
            # !deep on inline mapping
            data = self._construct_node_directly(node)
            return self._wrap_deep_merge(data, node)
        # Regular merge - use _construct_node_directly to bypass cache
        return self._construct_node_directly(node)

    def _wrap_deep_merge(self, data: Any, node: yaml.Node) -> DeepMergeWrapper:
        """Wrap data in DeepMergeWrapper, converting TypeError to YAMLError."""
        try:
            return DeepMergeWrapper(data)
        except TypeError as e:
            ctx = self._create_error_context(node)
            raise yaml.YAMLError(f"{e} ({ctx.format_location()})")

    def _is_merge_key(self, key_node: yaml.Node) -> bool:
        """Check if a key node is a YAML merge key (<<)."""
        return (
            isinstance(key_node, yaml.ScalarNode)
            and key_node.tag == "tag:yaml.org,2002:merge"
        )

    def _process_deep_merge_pairs(
        self,
        regular_pairs: list[tuple[yaml.Node, yaml.Node]],
        merge_base: dict[str, Any],
        override_base: dict[str, Any],
        has_deep_merge: bool,
        deep_merge_func: Any,
    ) -> tuple[dict[str, Any], list[tuple[yaml.Node, yaml.Node]]]:
        """Process regular pairs, applying deep merge where keys conflict.

        For merge_base keys: deep_merge(base, doc) - document wins.
        For override_base keys: deep_merge(doc, override) - override wins.
        """
        regular_dict: dict[str, Any] = {}
        new_regular_pairs: list[tuple[yaml.Node, yaml.Node]] = []

        for key_node, value_node in regular_pairs:
            key = self.construct_object(key_node, deep=False)
            key = self._convert_key_to_string(key)

            in_merge = key in merge_base
            in_override = key in override_base

            if has_deep_merge and (in_merge or in_override):
                # Check for !reset tag - bypasses deep merge entirely
                if value_node.tag == "!reset":
                    reset_val = self._construct_node_directly(value_node)
                    regular_dict[key] = (
                        reset_val.value
                        if isinstance(reset_val, ResetValue)
                        else reset_val
                    )
                else:
                    doc_value = self._construct_node_directly(value_node)
                    regular_dict[key] = self._merge_with_bases(
                        key, doc_value, merge_base, override_base, deep_merge_func
                    )
            else:
                new_regular_pairs.append((key_node, value_node))

        return regular_dict, new_regular_pairs

    def _merge_with_bases(
        self,
        key: str,
        doc_value: Any,
        merge_base: dict[str, Any],
        override_base: dict[str, Any],
        deep_merge_func: Any,
    ) -> Any:
        """Merge document value with base and override values for a key."""
        result = doc_value

        # First, merge with base (document wins over base)
        if (
            key in merge_base
            and isinstance(merge_base[key], dict)
            and isinstance(result, dict)
        ):
            result = deep_merge_func(merge_base[key], result)

        # Then, merge with override (override wins over document)
        if key in override_base and isinstance(override_base[key], dict):
            if isinstance(result, dict):
                result = deep_merge_func(result, override_base[key])
            else:
                result = override_base[key]

        return result

    def _add_dict_as_pairs(
        self,
        data: dict[str, Any],
        pairs: list[tuple[yaml.Node, yaml.Node]],
        skip_keys: set[str],
    ) -> None:
        """Add dict entries as YAML pairs, skipping keys in skip_keys."""
        for key, value in data.items():
            if key not in skip_keys:
                key_node = yaml.ScalarNode(tag="tag:yaml.org,2002:str", value=str(key))
                pairs.append((key_node, self._value_to_node(value)))

    def _build_final_pairs(
        self,
        merge_base: dict[str, Any],
        override_base: dict[str, Any],
        regular_dict: dict[str, Any],
        new_regular_pairs: list[tuple[yaml.Node, yaml.Node]],
        original_regular_pairs: list[tuple[yaml.Node, yaml.Node]],
    ) -> list[tuple[yaml.Node, yaml.Node]]:
        """Build final node pairs from merge base, override, and regular pairs."""
        if not merge_base and not override_base and not regular_dict:
            return original_regular_pairs

        new_pairs: list[tuple[yaml.Node, yaml.Node]] = []
        regular_keys = set(regular_dict.keys())

        # merge_base: skip keys in regular_dict or override_base (those take precedence)
        self._add_dict_as_pairs(
            merge_base,
            new_pairs,
            regular_keys | set(override_base.keys()),
        )
        # override_base: skip keys in regular_dict (regular_dict has the merged result)
        self._add_dict_as_pairs(override_base, new_pairs, regular_keys)
        # regular_dict: add all (these are the deep-merged results)
        self._add_dict_as_pairs(regular_dict, new_pairs, set())
        new_pairs.extend(new_regular_pairs)
        return new_pairs

    def _apply_merge_value(
        self,
        merge_value: Any,
        merge_base: dict[str, Any],
        override_base: dict[str, Any],
        deep_merge_func: Any,
    ) -> None:
        """
        Apply a merge value to the appropriate base dict.

        Args:
            merge_value: Value to merge (dict or DeepMergeWrapper)
            merge_base: Dict for non-override values (document wins)
            override_base: Dict for override values (include wins)
            deep_merge_func: The deep_merge function for nested merging
        """
        is_override = False
        data = None

        if isinstance(merge_value, DeepMergeWrapper):
            data = merge_value.data
            is_override = merge_value.override
        elif isinstance(merge_value, DeepMergeDict):
            data = merge_value

        # Choose target based on override flag
        target = override_base if is_override else merge_base

        if data is not None:
            # Deep merge: recursively merge nested dicts
            for key, value in data.items():
                if (
                    key in target
                    and isinstance(target[key], dict)
                    and isinstance(value, dict)
                ):
                    target[key] = deep_merge_func(target[key], value)
                else:
                    target[key] = value
        elif isinstance(merge_value, dict):
            # Shallow merge: later values override
            target.update(merge_value)

    def _lookup_env(self, name: str) -> str | None:
        """Resolve ``name`` via ``env_overrides`` first, then ``os.environ``.

        The overrides map is checked before the process environment so callers
        that construct a ``Loader`` with an explicit ``env_overrides={...}``
        get deterministic values regardless of ambient env.
        """
        if self.env_overrides is not None and name in self.env_overrides:
            return self.env_overrides[name]
        return os.environ.get(name)

    def _construct_env(self, node: Any, optional: bool = False) -> str | None:
        """
        Core logic for !env and !env? constructors.

        Resolves environment variable references with optional default values.
        Consults ``self.env_overrides`` before ``os.environ``.

        Args:
            node: YAML node containing the env var spec
            optional: If True, return None for missing vars (instead of raising)

        Returns:
            Environment variable value, default value, or None (if optional and missing)

        Raises:
            yaml.YAMLError: If required env var is not set and no default provided
        """
        value: str = self.construct_scalar(node)

        if ":" in value:
            var_name, default = value.split(":", 1)
            if not var_name:
                ctx = self._create_error_context(node)
                raise yaml.YAMLError(
                    f"Empty environment variable name ({ctx.format_location()})"
                )
            resolved = self._lookup_env(var_name)
            return resolved if resolved is not None else default

        result = self._lookup_env(value)
        if result is None and not optional:
            ctx = self._create_error_context(node)
            raise yaml.YAMLError(
                f"Environment variable '{value}' is not set ({ctx.format_location()})"
            )
        return result

    def env_constructor(self, node: Any) -> str:
        """
        Construct value from !env tag with environment variable resolution.

        Supports two syntaxes:
        - !env VAR_NAME - raises if VAR_NAME is not set
        - !env VAR_NAME:default - returns 'default' if VAR_NAME is not set

        Args:
            node: YAML node containing the env var spec

        Returns:
            Environment variable value or default

        Raises:
            yaml.YAMLError: If env var is not set and no default provided

        Example:
            api_key: !env GOOGLE_API_KEY           # Required
            timeout: !env TIMEOUT:30               # With default
        """
        result = self._construct_env(node, optional=False)
        assert result is not None  # _construct_env raises if None and not optional
        return result

    def env_optional_constructor(self, node: Any) -> str | None:
        """
        Construct value from !env? tag (optional environment variable).

        Returns None if the environment variable is not set.
        Also supports default values like !env.

        Args:
            node: YAML node containing the env var spec

        Returns:
            Environment variable value, default value, or None if not set

        Example:
            debug_key: !env? DEBUG_API_KEY         # None if not set
            log_level: !env? LOG_LEVEL:INFO        # 'INFO' if not set
        """
        return self._construct_env(node, optional=True)

    def _value_to_node(self, value: Any) -> yaml.Node:
        """
        Convert a Python value to a YAML node for reconstruction.

        Args:
            value: Python value to convert

        Returns:
            Appropriate YAML node
        """
        if isinstance(value, dict):
            pairs = []
            for k, v in value.items():
                key_node = yaml.ScalarNode(tag="tag:yaml.org,2002:str", value=str(k))
                value_node = self._value_to_node(v)
                pairs.append((key_node, value_node))
            return yaml.MappingNode(tag="tag:yaml.org,2002:map", value=pairs)
        if isinstance(value, list):
            items = [self._value_to_node(item) for item in value]
            return yaml.SequenceNode(tag="tag:yaml.org,2002:seq", value=items)
        if isinstance(value, bool):
            return yaml.ScalarNode(
                tag="tag:yaml.org,2002:bool", value=str(value).lower()
            )
        if isinstance(value, int):
            return yaml.ScalarNode(tag="tag:yaml.org,2002:int", value=str(value))
        if isinstance(value, float):
            return yaml.ScalarNode(tag="tag:yaml.org,2002:float", value=str(value))
        if value is None:
            return yaml.ScalarNode(tag="tag:yaml.org,2002:null", value="null")
        if isinstance(value, Envelope | Quantity):
            # Intern what str() loses (an Envelope masks to "***", a Quantity drops
            # its kind) and emit a !__literal__ placeholder.
            token = f"lit-{len(self._literal_values)}"
            self._literal_values[token] = value
            node = yaml.ScalarNode(tag="!__literal__", value=token)
            self._literal_node_ids.add(id(node))
            return node
        return yaml.ScalarNode(tag="tag:yaml.org,2002:str", value=str(value))

    def literal_constructor(self, node: Any) -> Any:
        """
        Resolve a ``!__literal__`` placeholder back to the interned Python value.

        Placeholders are emitted by ``_value_to_node`` for Python objects whose
        ``str()`` is not a lossless representation (Envelope today). The tag
        is internal — it is never written by users and never leaves the loader.
        """
        if id(node) not in self._literal_node_ids:
            ctx = self._create_error_context(node)
            raise yaml.YAMLError(
                f"!__literal__ is an internal tag and should not be written "
                f"directly ({ctx.format_location()})"
            )
        token: str = self.construct_scalar(node)
        return self._literal_values[token]


# Register tag constructors with the Loader class
Loader.add_constructor("!include", Loader.include_constructor)
Loader.add_constructor("!include?", Loader.include_optional_constructor)
Loader.add_constructor("!secret", Loader.secret_constructor)
Loader.add_constructor("!path", Loader.path_constructor)
Loader.add_constructor("!duration", Loader.duration_constructor)
Loader.add_constructor("!size", Loader.size_constructor)
Loader.add_constructor("!reset", Loader.reset_constructor)
Loader.add_constructor("!deep", Loader.deep_constructor)
Loader.add_constructor("!env", Loader.env_constructor)
Loader.add_constructor("!env?", Loader.env_optional_constructor)
Loader.add_constructor("!__literal__", Loader.literal_constructor)
Loader.add_multi_constructor("!chain:", Loader.chain_constructor)


# Chain composers — the registry that declares which tag chains are legal.
# Adding a new chain is a single decorator registration here.


@register_chain("include", "deep")
def _compose_include_deep(  # cq: keep registered by @register_chain
    loader: Loader, node: yaml.Node
) -> DeepMergeWrapper:
    """!deep !include "x.yaml" or !include "x.yaml" !deep — deep-merged include."""
    return loader._construct_deep_include(node, optional=False)


@register_chain("include?", "deep")
def _compose_include_optional_deep(  # cq: keep registered by @register_chain
    loader: Loader, node: yaml.Node
) -> DeepMergeWrapper:
    """!deep !include? "x.yaml" or !include? "x.yaml" !deep — optional deep include."""
    return loader._construct_deep_include(node, optional=True)


@register_chain("env", "secret")
def _compose_env_secret(  # cq: keep registered by @register_chain
    loader: Loader, node: yaml.Node
) -> Envelope:
    """!secret !env VAR or !env VAR !secret — resolve VAR, wrap masked."""
    value = loader._construct_env(node, optional=False)
    assert value is not None  # non-optional path raises otherwise
    return Envelope(value)


@register_chain("env?", "secret")
def _compose_env_optional_secret(  # cq: keep registered by @register_chain
    loader: Loader, node: yaml.Node
) -> Envelope | None:
    """!secret !env? VAR or !env? VAR !secret — resolve VAR, wrap masked, None if missing."""
    value = loader._construct_env(node, optional=True)
    return Envelope(value) if value is not None else None


def _register_env_quantity(kind: Kind) -> None:
    """Register ``!env VAR !<kind>`` and ``!env? VAR !<kind>`` (either order)."""

    @register_chain("env", kind)
    def _required(loader: Loader, node: yaml.Node) -> Quantity | float | int:
        text = loader._construct_env(node, optional=False)
        assert text is not None  # non-optional path raises otherwise
        return loader._quantity(kind, text, node)

    @register_chain("env?", kind)
    def _optional(loader: Loader, node: yaml.Node) -> Quantity | float | int | None:
        text = loader._construct_env(node, optional=True)
        if text is not None:
            return loader._quantity(kind, text, node)
        # Unset: no value, but the kind stays for Config's INFRA_* overrides
        return Quantity(kind, None) if loader.keep_quantities else None


_register_env_quantity("duration")
_register_env_quantity("size")
