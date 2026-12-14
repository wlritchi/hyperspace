"""The adapter types under their earlier module name. They are in
`harness_api` now. This module goes away after phase 3 of the harness
plugins plan."""

from hyperspace_client.harness_api import (
    SURRENDERED,
    Adapter,
    FileKind,
    HarnessRestore,
    LocalFile,
    LocalSession,
    Restorer,
    RestoreRefused,
    aside_path,
    decode_segment,
    encode_segment,
)

__all__ = [
    "SURRENDERED",
    "Adapter",
    "FileKind",
    "HarnessRestore",
    "LocalFile",
    "LocalSession",
    "RestoreRefused",
    "Restorer",
    "aside_path",
    "decode_segment",
    "encode_segment",
]
