# image.gorani.me Upload Service

This repository is the upload-side service for `image.gorani.me`.

It is responsible for:
- accepting image uploads
- validating image files and metadata
- storing original files in a shared folder
- optionally generating thumbnails or other derived variants
- deleting assets and their managed variants
- storing metadata in PostgreSQL
- enforcing API key authentication for write operations

It is not responsible for:
- public image delivery
- image resizing on request
- edge caching or CDN behavior
- runtime image transformation for end users

## System Role

Upload access policy:
- support only uploads initiated by this service's writing/editor and admin features through its authenticated backend
- the backend must check writing/admin permissions; never expose the image API key to browsers or shipped clients
- do not add third-party/public upload access, browser-direct upload tickets, presigned upload URLs, or upload CORS as an alternative
- public Nginx must deny upload/API routes; keep the upload listener reachable only by the designated backend/internal management network
- document network enforcement as pending until the Nginx/firewall project has actually applied and verified it

The delivery path is handled by an Nginx server running on a separate Windows 11 machine.

The upload service writes image files into a shared folder that is also accessible to the Nginx server. Nginx serves those files directly as static assets from NTFS storage.

Known shared folder:
- Windows share: `\\\\DESKTOP-0217PLD\\gorani-images`
- macOS mount target should typically look like `/Volumes/gorani-images`

This means:
- this project owns writes, deletes, metadata, and variant generation
- Nginx owns public delivery and cache headers
- PostgreSQL owns metadata, variant relationships, and lifecycle state

## Storage Model

Use shared-folder storage as the source of truth for image binaries.

Recommended layout:
- `original/<aa>/<bb>/<sha256>.<ext>`
- `variants/<aa>/<bb>/<sha256>__thumb_<width>.webp`

Rules:
- never use the user-provided filename as the internal storage filename
- prefer hash-based immutable paths
- write to a temporary file first, then atomically rename into place
- avoid overwriting existing files
- treat generated variants as managed children of the original asset

## Database Model

PostgreSQL stores metadata only, not original binary image data.

Expected metadata areas:
- asset identity
- hash and deduplication
- original file path
- content type
- byte size
- image width and height
- creation timestamp
- deletion state
- variant records and their dimensions, format, and path

SQL rules:
- every statement sent to PostgreSQL starts with `SET search_path = pg_catalog, pg_temp;` (`Database.run_sql` adds it, `sql/schema.sql` starts with it) and names tables as `public.<table>`
- otherwise a role that can create objects in `public` can plant an exact-type overload (for example `public.=(character, text)` for the `char(64) = text` hash lookup, or `public.convert_from(bytea, text)` for every string literal) that runs with the service's database role, which may be a superuser
- use plain `SET`, not `SET LOCAL`; `run_sql` passes `-q` so the `SET` tag does not appear in query output
- when SQL adds a call that needs an implicit cast or matches a polymorphic or `"any"` signature, add an overload aimed at it to the control in `tests/test_db_search_path.py`

## Cache Expectations

Caching is primarily owned by the Nginx delivery server and downstream clients.

This service should support that model by:
- generating immutable file paths
- avoiding in-place file replacement
- creating new variant files instead of mutating old ones
- treating deletes carefully because previously issued URLs may remain cached

## Deletion Rules

Deletion should be metadata-aware and storage-aware.

Recommended behavior:
- remove or mark the database record as deleted
- remove managed variants first
- remove the original file last
- handle partial failure safely and log any orphaned files

When cache longevity matters, soft-delete in metadata may be safer than immediate hard deletion.

## Thumbnail Rules

Thumbnail generation is optional but first-class.

Recommended defaults:
- generate only a small, fixed set of sizes
- store variants as separate files
- prefer WebP for derived thumbnails unless compatibility requirements say otherwise
- keep original upload format for originals

Avoid on-demand thumbnail generation in this service unless explicitly designed later.

## Operational Principles

- validate the file contents, not just the extension
- store a strong content hash such as SHA-256
- make upload idempotency possible through hash lookup
- keep file writes and database writes consistent as much as possible
- design for orphan cleanup and retry after partial failure
- keep public delivery concerns out of this codebase unless needed for coordination

## Agent Response Rules

- 코드가 변경되었다면 최종 응답에 재실행 명령어를 함께 안내한다.
- LaunchAgent 설치 환경의 재실행 명령어는 `./scripts/restart-service.sh`를 우선 안내한다.
- LaunchAgent를 설치하지 않은 개발 환경에서는 `./scripts/run-service.sh`를 안내하고, 필요한 환경변수가 있으면 같이 적는다.
- 코드가 아닌 문서만 변경했다면 재실행이 필요 없다고 명확히 말한다.

## PR Review Rules

- PR 리뷰를 수행할 때 라인 코멘트를 남길 수 있는 도구나 권한이 있다면, 가능한 한 PR comment 또는 inline review comment로 남긴다.
- PR comment를 남길 수 없는 환경이라면, 최종 응답에 파일과 라인 기준으로 리뷰 코멘트를 정리한다.

## Coordination With Nginx Project

Anything that affects public URLs, static path layout, variant naming, or cache headers must be documented in `docs/nginx-integration.md` and treated as a contract with the Nginx project.

## 코드리뷰 검토 및 직접 머지

- 사용자가 “코드리뷰 검토”를 요청하면 이 저장소의 열린 PR을 확인합니다. PR 생성이나 단순 상태 조회만으로는 머지하지 않습니다.
- 리뷰 본문, 일반 댓글, 인라인 댓글과 대댓글을 모두 읽고 최신 변경과 대조합니다. 실제 결함, 오탐, 후속 개선을 구분하고 판단 근거와 처리 결과를 해당 PR에 중복 없이 남깁니다.
- 수정이 필요하면 수정·검증 후 해당 브랜치에 push하고 머지하지 않습니다. 새 커밋에 대한 재리뷰를 기다립니다.
- **이슈가 없으면 사용자 확인을 기다리지 않고 직접 머지합니다.** 최신 변경에 대한 리뷰가 완료되고 차단 이슈와 충돌이 없으며 필수 승인과 필수 CI가 모두 통과한 Ready PR만 대상입니다. 검사가 생략되거나 대기 중이면 통과로 간주하지 않습니다. 필수 CI가 없다면 저장소의 검증 절차를 실행하고, 검증할 수 없으면 보류합니다.
- 머지 직전에 새 리뷰·댓글, 대상 브랜치와 최신 커밋을 다시 확인하고 검토한 head SHA를 고정해 머지합니다. 변경이 있으면 다시 검토합니다. 저장소 보호 규칙, 별도 배포 승인 조건 및 사용자의 명시적인 대기 요청을 우회하지 않습니다.
- 의존 PR은 선행 PR부터 처리합니다. 후속 PR이 닫히지 않도록 대상 브랜치와 자동 삭제 설정을 확인하고, 대상 변경 후에는 새 기준으로 리뷰와 검증을 다시 확인합니다. 안전한 순서를 보장할 수 없으면 보류합니다.
- 완료 후 PR별 머지 결과, 보류 사유, 의미 있는 후속 개선을 보고합니다.
