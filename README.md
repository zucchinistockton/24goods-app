# 24goods

A bilingual (English / 简体中文) shop for digital goods and services: chat and quotes, automatic delivery from an
encrypted vault, several payment gateways, white-label stores for resellers.

| Path | What |
|---|---|
| `backend/` | API, delivery and procurement (Python 3.12, FastAPI, PostgreSQL 17, Redis 7) |
| `frontend/` | Buyer app and staff console (Vue 3, Vite) |
| `deploy/` | Compose stack, Caddy, backup |
| `e2e/` | Smoke test of the full stack with simulated payments |

Start it with test data: `scripts/dev.sh setup`, then `scripts/dev.sh up`.

This is a copy of the code for tests and builds. References to other documents and issue numbers point to the owner's
internal tracker. **The repository is public:** no real server, address, customer or credential belongs in code, tests
or pull requests. The code may be read, not reused: see [LICENSE](LICENSE). Security reports: [SECURITY.md](SECURITY.md).
