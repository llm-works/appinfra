# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tests for the Lazy factory wrapper."""

import pickle

import pytest

from appinfra.runtime import Lazy

# Module-level factories: Lazy resolves them by qualname through importlib


def _factory_no_config():
    return "resolved-no-config"


def _factory_with_config(cfg):
    return f"resolved:{cfg}"


def _factory_accepts_none(cfg):
    """Factory that distinguishes None from no-arg call."""
    return f"config-is-none:{cfg is None}"


class TestLazy:
    """Tests for the Lazy factory wrapper."""

    def test_resolve_no_config(self):
        lazy = Lazy(f"{__name__}:_factory_no_config")
        assert lazy.resolve() == "resolved-no-config"

    def test_resolve_with_config(self):
        lazy = Lazy(f"{__name__}:_factory_with_config", "abc")
        assert lazy.resolve() == "resolved:abc"

    def test_resolve_with_explicit_none(self):
        """Explicit None must be passed through, not treated as omitted."""
        lazy = Lazy(f"{__name__}:_factory_accepts_none", None)
        assert lazy.resolve() == "config-is-none:True"

    def test_pickle_roundtrip_explicit_none(self):
        """Explicit None survives pickle and is still passed to factory."""
        original = Lazy(f"{__name__}:_factory_accepts_none", None)
        restored = pickle.loads(pickle.dumps(original))
        assert restored.resolve() == "config-is-none:True"

    def test_resolve_bad_factory_format_missing_colon(self):
        with pytest.raises(ValueError, match="module.path:attr"):
            Lazy("no_colon_here").resolve()

    def test_resolve_module_not_found(self):
        with pytest.raises(ModuleNotFoundError):
            Lazy("does_not_exist_module:foo").resolve()

    def test_resolve_attr_not_found(self):
        with pytest.raises(AttributeError):
            Lazy(f"{__name__}:not_a_real_attr").resolve()

    def test_pickle_roundtrip(self):
        """Lazy must survive the mp.Process pickle boundary intact."""
        original = Lazy(f"{__name__}:_factory_with_config", "payload")
        restored = pickle.loads(pickle.dumps(original))
        assert restored.factory == original.factory
        assert restored.config == original.config
        assert restored.resolve() == "resolved:payload"

    def test_unset_pickle_preserves_identity(self):
        """UNSET sentinel must be the same object after pickle round-trip."""
        from appinfra.runtime.lazy import UNSET

        restored = pickle.loads(pickle.dumps(UNSET))
        assert restored is UNSET
