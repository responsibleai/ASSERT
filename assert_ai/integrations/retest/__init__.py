# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Offline, transcript-free matched evidence comparisons."""

from .reducer import reduce
from .schema import validate

__all__ = ["reduce", "validate"]
