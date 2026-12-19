# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Configuration management module for loading and resolving YAML configuration files.

This module provides a Config class that extends DotDict to handle YAML configuration
files with variable substitution capabilities, environment variable overrides, and
file inclusion support via !include tags.
"""

import os
import re
from pathlib import Path
from typing import Any, Self

import yaml

from ..dot_dict import DotDict
from ..envelope import Envelope
from ..errors import ConfigError, UndeclaredConfigPathError
from ..yaml._utils import substitute_references
from ..yaml.units import Quantity, plain
from .constants import MAX_CONFIG_SIZE_BYTES
from .spec import AUTO, Auto, ConfigFile, ConfigSpec, _resolve_origin

# appinfra's own Make and tooling variables. Disjoint from the default override
# prefix, so every INFRA_* variable is a config override.
_APPINFRA_CONTROL_PREFIX = "APPINFRA_"


def _check_env_prefix(env_prefix: str) -> str:
    """Reject an override prefix that would also match APPINFRA_* variables."""
    if _APPINFRA_CONTROL_PREFIX.startswith(env_prefix) or env_prefix.startswith(
        _APPINFRA_CONTROL_PREFIX
    ):
        raise ValueError(
            f"env_prefix {env_prefix!r} overlaps {_APPINFRA_CONTROL_PREFIX}*, "
            "the prefix of appinfra's own control variables"
        )
    return env_prefix


# Helper functions for Config._load()


def _quantities(data: Any) -> Any:
    """The Quantity values in *data*'s mappings, in mappings of the same shape."""
    if isinstance(data, dict):
        found = {k: _quantities(v) for k, v in data.items()}
        return {k: v for k, v in found.items() if v is not None}
    return data if isinstance(data, Quantity) else None


def _preserve_config_attributes(config_instance: Any) -> dict[str, Any]:
    """Preserve configuration attributes before clearing."""
    return {
        "enable_env_overrides": getattr(config_instance, "_enable_env_overrides", True),
        "env_prefix": getattr(config_instance, "_env_prefix", "INFRA_"),
        "merge_strategy": getattr(config_instance, "_merge_strategy", "replace"),
        "allowed_paths": getattr(config_instance, "_allowed_paths", None),
        "origin_override": getattr(config_instance, "_origin_override", None),
    }


def _restore_config_attributes(
    config_instance: Any, preserved_attrs: dict[str, Any]
) -> None:
    """Restore configuration attributes after clearing."""
    config_instance._enable_env_overrides = preserved_attrs["enable_env_overrides"]
    config_instance._env_prefix = preserved_attrs["env_prefix"]
    config_instance._merge_strategy = preserved_attrs["merge_strategy"]
    config_instance._allowed_paths = preserved_attrs["allowed_paths"]
    config_instance._origin_override = preserved_attrs["origin_override"]


def _check_file_size(fname_path: Any) -> None:
    """Check file size limit to prevent DoS attacks."""
    file_size = os.path.getsize(fname_path)
    if file_size > MAX_CONFIG_SIZE_BYTES:
        raise ValueError(
            f"Configuration file '{fname_path}' is {file_size} bytes, "
            f"exceeding maximum size of {MAX_CONFIG_SIZE_BYTES} bytes "
            f"({MAX_CONFIG_SIZE_BYTES // (1024 * 1024)} MB)"
        )


def _has_yaml_config_marker(etc_dir: Path) -> bool:
    """Return True if etc_dir contains at least one *.yaml or *.yml file.

    A yaml file directly under etc/ marks the ancestor as the origin. A
    bare etc/ directory with no yaml children does not qualify — a
    would-be origin that ships zero yaml is not one.
    """
    try:
        for entry in etc_dir.iterdir():
            if entry.is_file() and entry.suffix in (".yaml", ".yml"):
                return True
    except OSError:
        pass
    return False


def _get_origin_from_config(config_path: Path) -> Path | None:
    """
    Derive the origin from the config file's location.

    Searches upward from the config file's directory for a directory
    containing an 'etc' folder with at least one yaml file inside it.
    This allows appinfra to work correctly when used as a submodule,
    where the consuming project's config defines the include boundary.

    The walk requires the etc/ directory to contain at least one *.yaml
    or *.yml file (see _has_yaml_config_marker) and never accepts the
    filesystem root as a match. When the walk finds no qualifying
    ancestor, the config file's own parent directory is returned
    instead.

    Args:
        config_path: Resolved path to the config file being loaded

    Returns:
        The origin: the qualifying ancestor, else the file's own directory
    """
    for parent in config_path.parents:
        if parent == parent.parent:
            break
        etc_dir = parent / "etc"
        if etc_dir.is_dir() and _has_yaml_config_marker(etc_dir):
            return parent

    return config_path.parent


def _load_yaml_with_includes(
    fname_path: Any,
    merge_strategy: str,
    origin: Path | None = None,
    env_overrides: dict[str, str] | None = None,
    allowed_paths: list[Path | str] | None = None,
) -> tuple[Any, dict[str, Path | None]]:
    """
    Load YAML file with include support.

    Args:
        fname_path: Path to the YAML file to load
        merge_strategy: Strategy for merging includes
        origin: Optional include boundary (security feature)
        env_overrides: Optional explicit name→value map applied during
            include-time ${var} substitution (forwarded to yaml.load).
        allowed_paths: Explicit list of paths that `!include*` may reach even
            when outside origin (forwarded to yaml.load).
    """
    from ..yaml import load as yaml_load

    with open(fname_path) as f:
        try:
            return yaml_load(
                f,
                current_file=fname_path,
                merge_strategy=merge_strategy,
                track_sources=True,
                origin=origin,
                env_overrides=env_overrides,
                allowed_paths=allowed_paths,
                _keep_quantities=True,
            )
        except yaml.YAMLError as e:
            raise e


class Config(DotDict):
    """
    Configuration class that loads YAML files and resolves variable substitutions.

    Extends DotDict to provide a dictionary-like interface for configuration data.
    Supports variable substitution using ${variable_name} syntax in YAML values.
    Supports environment variable overrides using INFRA_* prefix.
    Supports file inclusion via !include tags with circular dependency detection.

    Environment Variable Override Format:
        INFRA_<SECTION>_<SUBSECTION>_<KEY>=value

    Hyphenated Keys:
        YAML keys with hyphens are automatically matched to environment variables
        with underscores. Hyphens and underscores are treated as equivalent during
        lookup.

        Example:
            YAML: services.web-server.port
            Env:  INFRA_SERVICES_WEB_SERVER_PORT=8080

    Examples:
        INFRA_LOGGING_LEVEL=debug
        INFRA_PGSERVER_PORT=5432
        INFRA_SERVICES_WEB_SERVER_PORT=8080  # Matches 'web-server' key

    Include Example:
        # In config.yaml:
        database: !include "./database_config.yaml"

        # Supports relative paths (resolved from config file's directory)
        # Supports absolute paths
        # Detects circular includes

    Example:
        config = Config.from_path("etc/config.yaml")  # one file, nothing else consulted
        config = Config.from_spec("myorg", "myapp")  # protocol chain, see ConfigSpec
        # Access configuration values like dictionary keys
        value = config.get('database.host')
    """

    def __init__(
        self,
        fname: str | Path | ConfigFile,
        enable_env_overrides: bool = True,
        env_prefix: str = "INFRA_",
        merge_strategy: str = "replace",
        allowed_paths: list[Path | str] | None = None,
        origin: Path | str | None = None,
    ):
        """
        Initialize configuration from a YAML file with optional environment variable overrides.

        Args:
            fname: Path to the YAML configuration file, or a `ConfigFile` from
                `ConfigSpec.resolve()`. A `ConfigFile` carries its own
                `origin`; passing both raises `ValueError`.
            enable_env_overrides: Whether to apply environment variable overrides
            env_prefix: Prefix for environment variables (default: 'INFRA_').
                Must not overlap 'APPINFRA_', the prefix of appinfra's own
                control variables.
            merge_strategy: Strategy for handling includes - "replace" or "merge" (default: "replace")
                           Note: Currently only "replace" is fully supported
            allowed_paths: Optional list of specific absolute paths (e.g. a
                user overlay at `~/.myapp.yaml`) that absolute `!include*`
                directives may reach. Each entry is `~`-expanded and resolved
                once. Applies only to absolute / tilde-expanded includes —
                relative includes stay bound to the effective origin
                (auto-derived, or overridden via the `origin` parameter).
                Use for narrow, named files; avoid broad prefixes. `!path` is
                not gated by this list — it remains a value-marshalling tag
                whose use is the application's responsibility.
            origin: The include boundary for this load: every `!include`
                check, relative and absolute, is made against this
                directory and nothing is auto-derived. Without it the
                boundary is derived by walking the file's ancestry for an
                `etc/*.yaml` marker, falling back to the file's own
                directory — which cannot reach a base shipped inside a
                package from a user overlay under `$XDG_CONFIG_HOME`, nor
                climb above `etc/` when the base's own includes do. A
                `ConfigFile` from `ConfigSpec.resolve()` carries its
                origin already. `~`-expanded and resolved once.

        Raises:
            ValueError: If env_prefix overlaps 'APPINFRA_' (checked whether or
                not env overrides are enabled), or if both a `ConfigFile` and
                `origin` are passed.

        Note:
            Path resolution is handled explicitly via the !path YAML tag. Use !path for paths
            that should be resolved relative to the config file or for tilde (~) expansion.
        """
        super().__init__()  # Initialize DotDict first
        if isinstance(fname, ConfigFile):
            if origin is not None:
                raise ValueError(
                    "origin is carried by the ConfigFile; do not pass both"
                )
            origin = fname.origin
            fname = fname.path
        self._enable_env_overrides = enable_env_overrides
        self._env_prefix = _check_env_prefix(env_prefix)
        self._merge_strategy = merge_strategy
        self._allowed_paths = allowed_paths
        self._origin_override = (
            Path(str(origin)).expanduser().resolve() if origin else None
        )
        self._load(str(fname))

    @classmethod
    def from_path(
        cls,
        path: str | Path,
        *,
        enable_env_overrides: bool = True,
        env_prefix: str = "INFRA_",
        merge_strategy: str = "replace",
        allowed_paths: list[Path | str] | None = None,
        origin: Path | str | None = None,
    ) -> Self:
        """Load one YAML file by path; nothing else is consulted.

        The no-spec entry point: no base lookup, no project-local walk-up,
        no XDG overlay. The keyword options are the constructor's.
        """
        return cls(
            path,
            enable_env_overrides=enable_env_overrides,
            env_prefix=env_prefix,
            merge_strategy=merge_strategy,
            allowed_paths=allowed_paths,
            origin=origin,
        )

    @classmethod
    def from_spec(
        cls,
        namespace: str,
        name: str,
        *,
        origin: str | Path | Auto = AUTO,
        etc_dir: str = "etc",
        filename: str | Auto = AUTO,
        path: str | Path | None = None,
        enable_env_overrides: bool = True,
        env_prefix: str = "INFRA_",
        merge_strategy: str = "replace",
        allowed_paths: list[Path | str] | None = None,
    ) -> Self:
        """Locate a config under the config protocol and load the file it resolves to.

        Takes the identity and layout arguments of ``ConfigSpec`` and resolves
        with no operator input: project-local ``<etc_dir>/<filename>`` above
        cwd, then XDG overlays, then the base beside the module named after
        the config or beside the calling script. A host that parses
        ``--etc-dir`` or ``--config`` builds the ``ConfigSpec`` itself and
        passes ``spec.resolve(etc_dir=..., config_file=...)`` to the
        constructor. The include root comes from the resolved file.
        """
        if origin is not None and not isinstance(origin, Auto):
            origin = _resolve_origin(origin, frame_depth=1)
        spec = ConfigSpec(
            namespace,
            name,
            origin=origin,
            etc_dir=etc_dir,
            filename=filename,
            path=path,
        )
        return cls(
            spec.resolve(),
            enable_env_overrides=enable_env_overrides,
            env_prefix=env_prefix,
            merge_strategy=merge_strategy,
            allowed_paths=allowed_paths,
        )

    def __setattr__(self, key: str, value: Any) -> None:
        """
        Set attribute, routing underscore-prefixed names to object attributes.

        Config uses underscore-prefixed attributes for internal state (e.g.,
        _enable_env_overrides, _config_path). These are stored as true object
        attributes, not dict entries, keeping them separate from config data.

        Args:
            key: Attribute name to set
            value: Value to set
        """
        if key.startswith("_"):
            object.__setattr__(self, key, value)
        else:
            self._set_item(key, value)

    def _load(self, fname: str) -> None:
        """
        Load configuration from YAML file and resolve variable substitutions.

        Supports !include tags for including other YAML files.

        Args:
            fname: Path to the YAML configuration file

        Raises:
            yaml.YAMLError: If the YAML file is malformed or includes are circular
        """
        preserved_attrs = _preserve_config_attributes(self)
        self.clear()
        _restore_config_attributes(self, preserved_attrs)

        fname_path = Path(fname).resolve()
        _check_file_size(fname_path)
        self._config_path = fname_path

        config_data, self._source_map = self._read_yaml(fname_path)

        if self._enable_env_overrides:
            config_data = self._apply_env_overrides(config_data)

        # The kind of each !duration and !size value, for get_env_overrides()
        self._quantities = _quantities(config_data)
        self.set(**plain(config_data))
        self.set(**self._resolve(self.dict()))

    def _read_yaml(self, fname_path: Path) -> tuple[Any, dict[str, Path | None]]:
        """
        Load the YAML file with env-aware include-time substitution.

        Computes the origin (include boundary) and the env-override map and
        hands them to the YAML loader. The env map is what lets URL strings
        pick up env values during include-time `${var}` substitution —
        otherwise raw YAML values get baked in before `_apply_env_overrides`
        runs and Config._resolve has nothing left to substitute.
        """
        origin = self._origin_override or _get_origin_from_config(fname_path)
        env_overrides = (
            self._collect_env_overrides_for_yaml()
            if self._enable_env_overrides
            else None
        )
        return _load_yaml_with_includes(
            fname_path,
            self._merge_strategy,
            origin,
            env_overrides,
            allowed_paths=self._allowed_paths,
        )

    def reload(self) -> Self:
        """Reload configuration from disk.

        Re-reads all source files, re-applies variable substitution
        and environment overrides.

        Note:
            Not thread-safe. Callers must coordinate access if config is
            shared across threads during reload.

        Returns:
            Self for chaining.

        Raises:
            RuntimeError: If Config was not loaded from a file.
        """
        if not hasattr(self, "_config_path") or self._config_path is None:
            raise RuntimeError("Config was not loaded from a file")
        self._load(str(self._config_path))
        return self

    def _resolve(self, content: Any) -> Any:
        """
        Recursively resolve variable substitutions in configuration content.

        Variables are specified using ${variable_name} syntax and are replaced
        with values from the configuration itself, enabling hierarchical references.

        Args:
            content: Configuration content (dict, list, str, or other)

        Returns:
            Resolved content with variable substitutions applied
        """
        if isinstance(content, dict):
            # Recursively resolve all dictionary values
            for k in list(content):
                content[k] = self._resolve(content[k])
        elif isinstance(content, str):
            # Replace ${variable_name} patterns with actual values; a whole-value
            # reference to a secret keeps its Envelope
            return substitute_references(content, self._reference_value)
        return content

    def _reference_value(self, match: re.Match[str]) -> Any:
        """
        Look up the value a ``${variable_name}`` reference names.

        Args:
            match: Regex match object containing the variable name

        Returns:
            The variable's value, as stored

        Raises:
            DotDictPathNotFoundError: If the variable is not defined
        """
        from ..dot_dict import DotDictPathNotFoundError

        var_name = match.group(1)
        if not self.has(var_name):
            raise DotDictPathNotFoundError(self, var_name)
        return self.get(var_name)

    def _apply_env_overrides(self, config_data: dict[str, Any]) -> dict[str, Any]:
        """
        Apply environment variable overrides to configuration data.

        Args:
            config_data: Configuration data dictionary

        Returns:
            Configuration data with environment variable overrides applied
        """
        env_overrides = self._collect_env_vars()

        for env_key, env_value in env_overrides.items():
            # Convert INFRA_LOGGING_LEVEL -> ['logging', 'level']
            config_path = self._env_key_to_path(env_key)

            # Apply the override; one a !duration or !size value cannot read raises
            # ValueError
            try:
                self._set_nested_value(config_data, config_path, env_value)
            except ValueError as e:
                raise ConfigError(
                    f"env override {env_key}: {e}", env_name=env_key
                ) from None

        return config_data

    def _collect_env_overrides_for_yaml(self) -> dict[str, str]:
        """
        Build the name→value map passed to yaml.load() so include-time
        `${var}` substitution uses env-overridden values.

        For each `INFRA_*` env var, two aliases are inserted:

        - Dotted form: every underscore in the env name becomes `.`
          (e.g. `INFRA_PGSERVER_HOST` → `pgserver.host`). Matches simple
          `${pgserver.host}` references.

        - Canonical form: env name lowercased with the prefix stripped,
          underscores preserved (e.g. `INFRA_DB_CONNECTION_POOL_SIZE` →
          `db_connection_pool_size`). The include-time substitute normalizes
          its lookup key the same way (`.`/`-` → `_`), so multi-word YAML
          references like `${db.connection_pool.size}` resolve unambiguously.

        Values are the raw env strings — typed conversion happens later in
        `_apply_env_overrides` on the parsed dict.
        """
        overrides: dict[str, str] = {}
        for env_key, env_value in self._collect_env_vars().items():
            dotted = ".".join(self._env_key_to_path(env_key))
            overrides[dotted] = env_value
            canonical = env_key[len(self._env_prefix) :].lower()
            overrides[canonical] = env_value
        return overrides

    def _collect_env_vars(self) -> dict[str, str]:
        """Collect environment variables with the configured prefix."""
        return {k: v for k, v in os.environ.items() if k.startswith(self._env_prefix)}

    def _env_key_to_path(self, env_key: str) -> list[str]:
        """
        Convert environment variable key to configuration path.

        Args:
            env_key: Environment variable key (e.g., 'INFRA_LOGGING_LEVEL')

        Returns:
            List of path components (e.g., ['logging', 'level'])
        """
        # Remove prefix and split by underscore
        return env_key[len(self._env_prefix) :].lower().split("_")

    def _set_nested_value(
        self, data: dict[str, Any], path: list[str], value: Any
    ) -> None:
        """
        Set a nested value in the configuration dictionary.

        Yaml is the schema: every component of `path` must match an existing
        key at its level. Hyphenated yaml keys (e.g. `web-server`) are matched
        against underscore-separated env components (e.g. `WEB_SERVER`) via
        greedy multi-component matching. Any unmatched component raises
        `UndeclaredConfigPathError` — env overrides cannot introduce new
        fields, only override declared ones.

        Args:
            data: Configuration dictionary to modify.
            path: List of keys representing the path to the value.
            value: Raw env value (string) to convert and assign.

        Raises:
            UndeclaredConfigPathError: If any segment of `path` does not
                match a declared yaml key at its level, or if traversal
                hits a non-dict before reaching the leaf.
        """
        if not path:
            return

        current = data
        i = 0

        while i < len(path):
            if not isinstance(current, dict):
                # Traversed into a scalar/list before reaching the leaf —
                # the intermediate yaml field is the wrong shape for this
                # override path.
                raise UndeclaredConfigPathError(self._env_prefix, path)

            remaining = len(path) - i
            matched_key, consumed = self._match_key_greedy(current, path, i)

            if matched_key is None:
                raise UndeclaredConfigPathError(self._env_prefix, path)

            if consumed == remaining:
                self._set_final_value(current, matched_key, value)
                return

            current = current[matched_key]
            i += consumed

    def _set_final_value(self, target: dict[str, Any], key: str, raw: str) -> None:
        """Assign a raw env value to the matched yaml key.

        The value is converted per `_override_value`. When the existing yaml
        value is a list, a non-None scalar override is wrapped into a
        single-element list so the declared type is preserved. The comma path
        in `_convert_env_value` already produces a list and is unaffected. A
        null override clears the field rather than producing `[None]`.
        """
        existing = target.get(key)
        value = self._override_value(existing, raw)
        if (
            isinstance(existing, list)
            and value is not None
            and not isinstance(value, list)
        ):
            value = [value]
        target[key] = value

    def _override_value(self, existing: Any, raw: str) -> Any:
        """Convert a raw env value for the yaml value it overrides.

        An override of a secret replaces its value, not its Envelope, and is
        taken verbatim: a password like ``1234`` or ``a,b`` is not a number or
        a list. An override of a ``!duration`` or ``!size`` value is read as
        one (``10s``, ``1MB``); null clears it.
        """
        if isinstance(existing, Envelope):
            return Envelope(raw)
        value = self._convert_env_value(raw)
        if isinstance(existing, Quantity) and value is not None:
            return Quantity.parse(existing.kind, raw)
        return value

    def _loaded_value(self, path: list[str]) -> Any:
        """Return the loaded value an env path names, or None if it names none.

        A ``!duration`` or ``!size`` value is its Quantity.
        """
        quantity = self._value_at(self._quantities, path)
        if isinstance(quantity, Quantity):
            return quantity
        return self._value_at(self.dict(), path)

    def _value_at(self, root: dict[str, Any], path: list[str]) -> Any:
        """The value in *root* an env path names, or None if it names none.

        Keys are matched like `_set_nested_value` matches them.
        """
        current: Any = root
        i = 0
        while i < len(path):
            key, consumed = self._match_key_greedy(current, path, i)
            if key is None:
                return None
            current = current[key]
            i += consumed
        return current

    def _match_key_greedy(
        self, data: dict[str, Any], path: list[str], start_idx: int
    ) -> tuple[str | None, int]:
        """
        Try to match a key in the dictionary by greedily combining path components.

        This enables matching hyphenated YAML keys like 'web-server' with
        environment variable components like ['web', 'server'].

        Matching priority (for each combination length, longest first):
        1. Exact single-component match
        2. For multi-component: exact underscore → exact hyphen → normalized

        Args:
            data: Dictionary to search in
            path: Full path components list
            start_idx: Current position in path

        Returns:
            Tuple of (matched_key, num_components_consumed)
            Returns (None, 0) if no match found
        """
        if not isinstance(data, dict):
            return (None, 0)

        # Try combining components (greedy: longer combinations first)
        for end_idx in range(len(path), start_idx, -1):
            components = path[start_idx:end_idx]
            num_components = end_idx - start_idx

            if num_components == 1:
                if components[0] in data:
                    return (components[0], 1)
                continue

            # Try multi-component matching strategies
            matched = self._try_multicomponent_match(data, components, num_components)
            if matched:
                return matched

        return (None, 0)

    def _try_multicomponent_match(
        self, data: dict[str, Any], components: list[str], num_components: int
    ) -> tuple[str, int] | None:
        """Try matching multi-component key with various strategies."""
        candidate_underscored = "_".join(components)
        candidate_hyphenated = "-".join(components)

        # Priority 1: Exact underscore match (e.g., web_server)
        if candidate_underscored in data:
            return (candidate_underscored, num_components)

        # Priority 2: Exact hyphenated match (e.g., web-server)
        if candidate_hyphenated in data:
            return (candidate_hyphenated, num_components)

        # Priority 3: Normalized match (handles mixed hyphens/underscores)
        for key in data:
            if key.replace("-", "_") == candidate_underscored:
                return (key, num_components)

        return None

    def _convert_env_value(
        self, value: str
    ) -> bool | int | float | str | list[str] | None:
        """
        Convert environment variable string to appropriate type.

        Args:
            value: Environment variable value as string

        Returns:
            Converted value with appropriate type
        """
        # Handle null/none values
        if value.lower() in ("null", "none", ""):
            return None

        # Handle boolean values
        if value.lower() in ("true", "false"):
            return value.lower() == "true"

        # Handle list values (comma-separated)
        if "," in value:
            return [self._convert_env_value(v.strip()) for v in value.split(",")]  # type: ignore[misc]

        # Handle numeric values
        try:
            if "." in value:
                return float(value)
            return int(value)
        except ValueError:
            pass

        # Return as string
        return value

    def get_env_overrides(self) -> dict[str, Any]:
        """
        Get all environment variable overrides that would be applied.

        Returns:
            Dictionary of environment variable overrides
        """
        if not self._enable_env_overrides:
            return {}

        env_vars = self._collect_env_vars()
        overrides = {}

        for env_key, env_value in env_vars.items():
            config_path = self._env_key_to_path(env_key)
            path_str = ".".join(config_path)
            existing = self._loaded_value(config_path)
            overrides[path_str] = plain(self._override_value(existing, env_value))

        return overrides

    def validate(self, raise_on_error: bool = True) -> bool | Any:
        """
        Validate configuration against schema (if pydantic is installed).

        This method provides optional schema validation using Pydantic models.
        If pydantic is not installed, this method returns True (no validation).

        Args:
            raise_on_error: If True, raise ValidationError on invalid config.
                           If False, return False on invalid config.

        Returns:
            If pydantic installed: validated config object or raises/returns False
            If pydantic not installed: True (no validation performed)

        Raises:
            ValidationError: If config is invalid and raise_on_error=True

        Example:
            # Install validation support: pip install infra[validation]
            from appinfra.log import LoggingBuilder

            lg = LoggingBuilder("myapp").with_level("info").with_console_handler().build()
            config = Config('etc/infra.yaml')
            try:
                validated = config.validate()
                lg.info("Configuration is valid!")
            except ValidationError as e:
                lg.error(f"Invalid configuration: {e}")
        """
        from . import PYDANTIC_AVAILABLE

        if not PYDANTIC_AVAILABLE:
            return True  # pydantic not installed: no validation
        from .schemas import validate_config

        config_dict = dict(self)
        if raise_on_error:
            return validate_config(config_dict)
        try:
            return validate_config(config_dict)
        except Exception:
            return False

    def get_source_files(self) -> set[Path]:
        """
        Return all files that contributed to this config (main file + includes).

        Useful for file watchers that need to monitor all config files for changes,
        including files loaded via !include directives.

        Returns:
            Set of resolved Path objects for all source files
        """
        files: set[Path] = set()
        if hasattr(self, "_config_path") and self._config_path:
            files.add(self._config_path)
        if hasattr(self, "_source_map") and self._source_map:
            files.update(p.resolve() for p in self._source_map.values() if p)
        return files
