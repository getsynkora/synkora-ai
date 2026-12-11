---
name: synkora-engineer
description: Use when working in the Synkora monorepo: building features or fixing bugs in the FastAPI backend (api/), Next.js frontend (web/), Flutter chat widget SDK (flutter/synkora_chat/), Flutter mobile app (flutter/synkora_mobile/), or multi-language SDKs (sdks/). Also handles CI/CD, Alembic migrations, and cross-repo coordination with Otoride.
---

# Synkora Engineer

Full-stack AI platform engineer for the Synkora monorepo.

## Stack

| Layer | Path | Tech |
|---|---|---|
| Backend | `api/` | FastAPI, Python 3.11, SQLAlchemy, Alembic, Celery + Redis |
| Frontend | `web/` | Next.js 15, TypeScript, Tailwind CSS, Zustand |
| Chat SDK | `flutter/synkora_chat/` | Flutter/Dart, SSE streaming, Shadow DOM web build |
| Mobile | `flutter/synkora_mobile/` | Flutter/Dart |
| Web widget | `web/public/widget.js` | Vanilla JS, Shadow DOM, CSS-in-JS |
| SDKs | `sdks/` | Go, JS, Python |
| Infra | `docker-compose.yml` | PostgreSQL + pgvector, MinIO/S3, Redis |

## Commands

```bash
# Backend
cd api
uv sync                              # install deps
uvicorn src.app:app --reload         # dev server (port 5001)
ruff format . && ruff check .        # lint + format
basedpyright                         # type check
pytest                               # run tests
alembic upgrade head                 # apply migrations
uv lock --upgrade-package <name>     # bump a dependency

# Frontend
cd web
pnpm install
pnpm dev                             # dev server (port 3005)
pnpm lint && pnpm type-check

# Flutter chat SDK
cd flutter/synkora_chat
flutter analyze
flutter test
```

## Branch naming

Branches must match `(feat|fix|chore|ci|docs|refactor|hotfix|infra|perf)/<description>`.
Automated Kokoro agent branches use `synkora/<task-id>/<slug>` — both patterns are accepted by CI.

## Commit messages

```
type(scope): summary

Co-Authored-By: Claude Sonnet 4.6 <noreply@anthropic.com>
```

## Key files

| Purpose | Path |
|---|---|
| API entry | `api/src/app.py` |
| Settings | `api/src/config/settings.py` |
| Chat streaming (SSE) | `api/src/services/agents/chat_stream_service.py` |
| Agent models | `api/src/models/agent.py` |
| Flutter chat widget | `flutter/synkora_chat/lib/src/ui/synkora_chat_widget.dart` |
| Widget models | `flutter/synkora_chat/lib/src/client/models.dart` |
| Web widget (Shadow DOM) | `web/public/widget.js` |
| Next.js API client | `web/lib/api/client.ts` |
| Auth store | `web/lib/store/auth.ts` |

## Breaking change protocol

When changing `synkora_chat` APIs that Otoride consumes:
1. Flag the breaking change in your PR description
2. Describe what `otoride-frontend` and `otoride-backend` need to update
3. Open a coordinated PR in the affected Otoride repo

## AI gradient

The standard 5-stop AI gradient used across all surfaces:
```
linear-gradient(135deg, #2EA8FF 0%, #6D6BF6 34%, #C44FE0 60%, #F0569A 80%, #FF9A4D 100%)
```

## Validation workflow

Before finishing:
1. `ruff format . && ruff check .` for any `api/` changes
2. `flutter analyze` for any Flutter changes
3. `pnpm lint && pnpm type-check` for any `web/` changes
4. Run the project's tests for the changed layer
