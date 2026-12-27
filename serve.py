# Copyright 2026 PE-Guard Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""WebSocket Serve-Protocol v1 entrypoint for PE-Guard."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys

# Ensure sibling modules resolve cleanly regardless of working directory.
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
  sys.path.insert(0, _HERE)

import harness  # noqa: E402
import taskbridge  # noqa: E402


def main() -> None:
  port = int(os.environ.get("PORT", "8765"))
  with contextlib.suppress(KeyboardInterrupt):
    asyncio.run(taskbridge.serve_forever(harness.solve, port=port))


if __name__ == "__main__":
  main()
