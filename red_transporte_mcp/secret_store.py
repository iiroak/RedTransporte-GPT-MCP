"""Compatibility shim: the store lives in the shared admin kit."""

from .admin_kit import SecretStore, SecretStoreError

__all__ = ["SecretStore", "SecretStoreError"]
