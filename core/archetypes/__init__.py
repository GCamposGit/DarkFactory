"""Dark Factory Archetypes Subsystem (HF-20)."""

from .models import (
    ArchetypeKind,
    ArchetypeManifest,
    ContentSchemaDescriptor,
    ContentSchemaField,
    ScaffoldRequest,
    ScaffoldResult,
    StackDescriptor,
)
from .registry import ArchetypeRegistry, get_registry

__all__ = [
    "ArchetypeKind",
    "ArchetypeManifest",
    "ArchetypeRegistry",
    "ContentSchemaDescriptor",
    "ContentSchemaField",
    "ScaffoldRequest",
    "ScaffoldResult",
    "StackDescriptor",
    "get_registry",
]
