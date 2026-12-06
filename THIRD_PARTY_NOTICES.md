# Third-Party Notices

XYRON includes integrations with third-party software. Each component remains
subject to its own license; XYRON's MIT license does not replace those terms.

## QuotLy renderer

- Project: LyoSU/quote-api
- Source: https://github.com/LyoSU/quote-api
- Pinned revision: bdf1429964d818a274ca5cd9cd7ee24d728e44fb
- License declared by upstream package metadata: MIT
- The upstream renderer is built and run as a separate local service. Its source
  is not copied into this repository. Keep upstream notices and license files
  intact in the deployed checkout.

## Python dependencies

XYRON depends on packages declared in `pyproject.toml`. Their licenses remain
those of their respective authors. Review installed package metadata and
transitive dependency notices when redistributing a binary or container image.

| Dependency | License/notice |
| --- | --- |
| python-telegram-bot | LGPL-3.0-or-later; see upstream project |
| SQLAlchemy | MIT; see upstream project |
| aiosqlite | MIT; see upstream project |
| asyncpg | Apache-2.0; see upstream project |
| Alembic | MIT; see upstream project |
| python-dotenv | BSD-3-Clause; see upstream project |
| HTTPX | BSD-3-Clause; see upstream project |

Development-only packages (`pytest`, `pytest-asyncio`, and `ruff`) are
optional and are not required in production.

The project is distributed under the MIT License in `LICENSE`. That license
applies to XYRON-authored code only.
