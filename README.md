# image.gorani.me

`image.gorani.me`의 업로드 전용 서비스입니다.

이 프로젝트는 다음 역할을 담당합니다.
- 이미지 업로드 받기
- 원본 이미지를 공유폴더에 저장하기
- 선택적으로 썸네일 만들기
- PostgreSQL에 메타데이터 저장하기
- 삭제 요청 시 원본과 썸네일 정리하기

이 프로젝트는 다음 역할을 하지 않습니다.
- 공개 이미지 직접 서빙
- 요청 시점 실시간 리사이즈
- CDN 또는 엣지 캐시 제어

실제 이미지 딜리버리는 별도 Windows 11 + Nginx 서버가 담당합니다.

## 동작 구조

구성은 아래처럼 나뉩니다.

- 업로드 서비스: 업로드, 삭제, 썸네일 생성, 메타데이터 저장
- 공유폴더: 실제 이미지 파일 저장소
- PostgreSQL: 원본/썸네일 메타데이터 저장
- Nginx: 공유폴더의 파일을 정적으로 바로 서빙

즉, 업로드 서비스는 "쓰기"를 담당하고, Nginx는 "읽기와 캐시"를 담당합니다.

### 구성 요소별 역할

조금 더 구체적으로 보면 각 구성 요소는 아래 역할을 맡습니다.

- 업로드 서비스
  업로드 요청을 받고 이미지 유효성을 검사합니다. 원본 파일을 공유폴더에 저장하고, 설정된 크기만큼 썸네일을 만든 뒤 PostgreSQL에 메타데이터를 기록합니다.
- 공유폴더
  원본 이미지와 썸네일 파일이 실제로 저장되는 장소입니다. 업로드 서비스는 여기에 파일을 쓰고, Nginx는 같은 파일을 읽어 사용자에게 전달합니다.
- PostgreSQL
  이미지 자체를 저장하지 않고, 해시값, 파일 경로, 크기, 상태, 썸네일 정보 같은 메타데이터만 관리합니다.
- Nginx
  업로드 서비스를 거치지 않고 공유폴더의 이미지를 직접 읽어 빠르게 응답합니다. 브라우저 캐시와 장기 캐시 헤더도 여기에서 관리합니다.

### 업로드 요청 흐름

이미지 1장을 업로드하면 흐름은 대략 아래 순서로 진행됩니다.

1. 글쓰기·어드민 화면이 자사 백엔드에 파일을 보내면 백엔드가 로그인 및 해당 작업 권한을 검사한 뒤 내부 `POST /upload`를 호출합니다.
2. 업로드 서비스가 파일을 임시 파일로 먼저 받습니다.
3. 촬영 위치·시각·기기 같은 부가 정보를 빼고, MIME 타입과 이미지 크기를 검사해 SHA-256 해시를 계산합니다. 정보를 뺄 수 없는 파일은 저장하지 않고 400으로 거부합니다.
4. 해시 기반 경로로 원본 파일을 공유폴더에 저장합니다.
5. 썸네일 옵션이 켜져 있으면 작은 크기 이미지들을 생성해 같은 공유폴더에 저장합니다.
6. 원본과 썸네일 경로, 크기, 상태를 PostgreSQL에 저장합니다.
7. 응답으로 원본 URL과 썸네일 URL 정보를 반환합니다.

즉, 최종 사용자는 나중에 Nginx URL로 이미지를 보게 되고, 업로드 서비스는 업로드 시점에만 개입합니다.

### 삭제 요청 흐름

삭제 요청은 아래 순서로 동작합니다.

1. 클라이언트가 `DELETE /assets/<sha256>`를 호출합니다.
2. 업로드 서비스가 PostgreSQL에서 원본/썸네일 경로를 조회합니다.
3. DB 상태를 `deleting`으로 바꿔 중간 실패 시 재시도할 수 있게 합니다.
4. 썸네일 파일을 먼저 제거합니다.
5. 원본 파일을 제거합니다.
6. DB 상태를 `deleted`로 바꾸고 삭제 시각을 기록합니다.

이 구조 덕분에 Nginx는 파일 생명주기를 직접 관리하지 않아도 됩니다.

## 현재 기준 운영 전제

현재 이 저장소는 아래 환경을 기준으로 맞춰져 있습니다.

- 업로드 실행 환경: macOS
- 공유폴더: `\\DESKTOP-0217PLD\gorani-images`
- macOS 마운트 예시: `/Volumes/gorani-images`
- 실제 저장 루트 예시: `/Volumes/gorani-images/image-store`
- PostgreSQL: 로컬 설치 사용
- 썸네일 기본 포맷: `webp`

중요한 점:
- 이 macOS 환경의 `sips`는 `webp` 출력을 안정적으로 못 해서, `webp` 썸네일은 Pillow 인코더로 생성합니다.
- 원본은 해시 기반 경로에 저장됩니다.
- 파일명은 사용자 업로드 이름이 아니라 내부 해시 기반 이름을 사용합니다.

## 요구 사항

실행 전에 아래 항목이 준비되어 있어야 합니다.

- Python 3.11 이상 (CI 검증: 3.11 / 3.12)
- `Pillow`
- `python-multipart`
- `psql`
- macOS 기본 `sips`
- macOS 기본 `file`
- 접근 가능한 PostgreSQL 서버
- 쓰기 가능한 SMB 공유폴더

최초 실행 전에는 Python 의존성을 한 번 설치해야 합니다.

## 설치

### 1. 저장소 받기

```bash
git clone https://github.com/gorani-inc/image.gorani.me.git
cd image.gorani.me
python3.11 -m venv .venv
.venv/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements-deploy.txt
.venv/bin/python -m pip install --no-build-isolation --no-deps .
.venv/bin/python -m pip check
```

0.4.0부터 Python 3.9/3.10을 지원하지 않습니다. 기존 운영 가상환경을 실행 중에 덮어쓰지 말고
[배포 보완 및 전환 절차](docs/deployment-hardening.md)에 따라 별도 환경에서 먼저 검증하세요.

### 2. 공유폴더 마운트

macOS에서 SMB 공유폴더를 먼저 마운트해야 합니다.

```bash
mkdir -p /Volumes/gorani-images
mount_smbfs //ksj@DESKTOP-0217PLD/gorani-images /Volumes/gorani-images
```

마운트 후 아래가 되어야 합니다.

```bash
ls -la /Volumes/gorani-images
touch /Volumes/gorani-images/.write-test && rm /Volumes/gorani-images/.write-test
```

위 `touch`가 실패하면 업로드 서비스도 공유폴더에 저장할 수 없습니다.

### 3. 저장 디렉터리 준비

서비스는 아래 두 디렉터리를 사용합니다.

- `image-store/original`
- `image-store/variants`

자동 준비 스크립트:

```bash
IMAGE_STORAGE_ROOT=/Volumes/gorani-images/image-store ./scripts/prepare-storage.sh
```

직접 만들어도 됩니다.

```bash
mkdir -p /Volumes/gorani-images/image-store/original
mkdir -p /Volumes/gorani-images/image-store/variants
```

### 4. PostgreSQL 준비

앱 시작 시 [sql/schema.sql](sql/schema.sql)가 자동 적용됩니다.

즉, 최소한 아래 조건만 만족하면 됩니다.

- PostgreSQL 서버가 실행 중일 것
- 현재 사용자 또는 지정 계정이 접속 가능할 것
- `PGDATABASE` 또는 `DATABASE_URL`이 올바를 것

예시:

```bash
export PGDATABASE=postgres
```

메타데이터 표는 `public` 스키마에 둡니다. 서비스가 보내는 모든 SQL과 `sql/schema.sql`은 첫 문장에서 `search_path`를 `pg_catalog, pg_temp`로 고정하고 표를 `public.`으로 씁니다. `public`에 함수·연산자를 만들 수 있는 다른 역할이 심은 오버로드가 서비스의 DB 권한으로 실행되지 않게 하기 위해서입니다.

기존 DB에 잘못된 경로가 이미 저장되어 있다면 아래 스크립트로 한 번에 정리할 수 있습니다.
이 명령은 프로젝트 `.env`를 읽으며, `DATABASE_URL` 또는 `PGDATABASE`로 대상을 명시해야 실행됩니다.

```bash
OLD_STORAGE_ROOT="$HOME/mnt/gorani-images/image-store" \
NEW_STORAGE_ROOT=/Volumes/gorani-images/image-store \
./scripts/fix-storage-root.sh
```

### 5. 환경변수 준비

예시 파일은 [.env.example](.env.example)에 있습니다.

```bash
cp .env.example .env
```

프로젝트 루트의 `.env`는 서비스 시작 시 자동으로 읽습니다. 같은 이름의 환경변수가 셸에 이미 설정되어 있으면 셸 값을 우선 사용합니다.
복사 후 `IMAGE_API_KEYS`에는 반드시 직접 생성한 긴 임의 토큰을 입력하세요. 예시 파일은 안전을 위해 빈 값으로 둡니다.

중요 환경변수:

- `IMAGE_STORAGE_ROOT`: 실제 공유폴더 저장 루트
- `IMAGE_REQUIRE_STORAGE_MOUNT`: 공유폴더 마운트 확인 여부. 운영 기본값은 `1`이며 로컬 저장소 개발 시에만 `0` 사용
- `IMAGE_PUBLIC_PREFIX`: Nginx가 사용할 공개 URL prefix
- `IMAGE_MAX_UPLOAD_BYTES`: 최대 업로드 크기
- `IMAGE_MAX_IMAGE_PIXELS`: 디코딩할 이미지의 최대 픽셀 수. 기본값은 `40000000`
- `IMAGE_MAX_WORKERS`: 동시에 처리할 HTTP 요청 수. 기본값은 `8`
- `IMAGE_HTTP_TIMEOUT_SECONDS`: HTTP 헤더·본문 소켓 제한시간. 기본값은 `30`
- `IMAGE_CLEANUP_BATCH_SIZE`: 백그라운드 파일 정리 1회 처리량. 기본값은 `10`
- `IMAGE_COMMAND_TIMEOUT_SECONDS`: `file`, `sips`, Pillow 이미지 처리 제한시간. 기본값은 `30`
- `IMAGE_DB_TIMEOUT_SECONDS`: PostgreSQL 연결·잠금·쿼리 제한시간. 기본값은 `10`
- `IMAGE_ENABLE_THUMBNAILS`: 썸네일 생성 여부
- `IMAGE_THUMBNAIL_WIDTHS`: 생성할 썸네일 폭 목록
- `IMAGE_THUMBNAIL_FORMAT`: `jpeg`, `png`, `webp`
- `IMAGE_API_KEYS`: 업로드/삭제에 허용할 API 키 목록
- `PGDATABASE` 또는 `DATABASE_URL`: PostgreSQL 접속 대상

`DATABASE_URL`을 사용하면 서비스가 URL을 libpq 환경변수로 분해해 `psql` 명령행에 비밀번호를 노출하지 않습니다.

공개 저장소 주의:
- 실제 API 키, 비밀번호, 연결 문자열은 커밋하면 안 됩니다.
- `.env` 파일은 `.gitignore`에 포함되어 있습니다.
- `.env.example`에는 예시 값만 넣어두고, 실제 값은 로컬에서만 관리하세요.
- `IMAGE_API_KEYS`가 비어 있으면 쓰기 API를 열지 않고 서비스 시작이 실패합니다.
- 공유폴더가 마운트되지 않았거나 쓰기 권한이 없으면 서비스 시작이 실패합니다.

## 실행 방법

main 병합 후 자동 배포와 로그인 시 최신 버전 복구를 원하면
[자동 배포 설치/운영 안내](docs/auto-deployment.md)를 참고하세요. 별도 설치형이며 기존
LaunchAgent 자동 실행과는 구분됩니다. 공개 PR 검사는 GitHub-hosted, 내부 배포는 비공개 runner를 사용합니다.

### macOS 자동 실행 설정

운영용 Mac에서는 직접 Python 프로세스를 반복 실행하지 않고 LaunchAgent가 SMB 연결과 서비스를 함께 관리하도록 설정하는 것을 권장합니다.

LaunchAgent는 시스템 부팅 자체가 아니라 `m4_26` 사용자가 macOS에 로그인한 직후 시작됩니다. 키체인과 Finder SMB 연결이 사용자 세션에 속하므로 로그인 전에는 업로드 서비스가 실행되지 않습니다.

최초 한 번 Finder에서 `이동 > 서버에 연결`을 열고 아래 주소로 접속합니다.

```text
smb://ksj@DESKTOP-0217PLD/gorani-images
```

비밀번호 입력 화면에서 키체인 저장을 선택해야 재부팅 후 비밀번호를 파일에 기록하지 않고 자동으로 연결할 수 있습니다. 그다음 LaunchAgent를 설치합니다.

SMB 주소에는 비밀번호를 포함하지 마세요. `smb://사용자:비밀번호@서버/공유` 형식은 plist에 자격 증명이 남는 것을 막기 위해 설치 단계에서 거부하며, 비밀번호는 macOS 키체인으로만 관리합니다.

```bash
./scripts/install-launch-agent.sh
```

설치 과정은 `~/Applications/GoraniImageUpload.app`도 생성합니다. 이 앱은 백그라운드 셸에 네트워크 권한을 무단 부여하지 않고 macOS가 권한 주체를 식별하도록 하는 작은 네이티브 런처입니다. 최초 실행 시 로컬 네트워크 및 네트워크 볼륨 접근 확인 창이 나타나면 모두 **허용**을 선택하세요.

설치 스크립트는 현재 `psql` 위치도 감지해 LaunchAgent 전용 `PATH`에 기록합니다. 앱 런처 코드가 바뀌지 않은 재설치에서는 기존 앱 서명을 유지하므로 승인한 네트워크 권한도 유지됩니다.

설치 후에는 다음 명령을 사용합니다.

```bash
# SMB, LaunchAgent, HTTP 상태 확인
./scripts/service-status.sh

# 설정 또는 코드 변경 후 안전하게 재시작
./scripts/restart-service.sh

# 자동 실행 제거
./scripts/uninstall-launch-agent.sh
```

별도 자동 배포까지 설치했다면 제거 전에 [updater와 runner 중지/복구 절차](docs/auto-deployment.md)를
먼저 따르세요. `uninstall-launch-agent.sh`는 서비스와 네이티브 앱만 제거하며 배포 updater는 제거하지 않습니다.

`restart-service.sh`는 재시작 요청만 보내고 끝나지 않습니다. 최대 30초 동안 `/healthz` 성공을 기다린 뒤 SMB, LaunchAgent, HTTP 상태와 최근 서비스 로그를 출력합니다. 제한시간 안에 복구되지 않으면 최근 오류 로그를 보여주고 종료 코드 `1`을 반환합니다.

LaunchAgent 설치 시 저장소는 `.env`의 `IMAGE_STORAGE_ROOT`를 사용합니다. 해당 Mac에서만 다른 경로가 필요하면 설치 명령에 `GORANI_LAUNCHD_STORAGE_ROOT`를 지정할 수 있습니다. 공유가 끊기면 Finder 연결을 한 번 요청하고 저장소가 준비될 때까지 기다립니다. 창을 취소했다면 Finder에서 공유 폴더에 직접 연결하세요.

LaunchAgent는 다음 순서로 동작합니다.

1. Windows의 `DESKTOP-0217PLD:445`가 열릴 때까지 기다립니다.
2. Finder와 macOS 키체인으로 `gorani-images` 공유를 연결합니다.
3. `/Volumes/gorani-images`가 실제 SMB 마운트인지 확인합니다.
4. 업로드 서비스를 시작합니다.
5. Windows 재부팅이나 네트워크 단절을 감지하면 서비스를 중지하고 연결 복구 후 다시 시작합니다.

로그는 아래 파일에서 확인할 수 있습니다.

```text
~/Library/Logs/gorani-image-upload/service.log
~/Library/Logs/gorani-image-upload/service-error.log
```

LaunchAgent가 설치된 상태에서 `.venv/bin/python -m upload_service`를 직접 실행하면 이미 실행 중인 서비스와 포트가 겹쳐 `Address already in use`가 발생합니다. 이때는 새 프로세스를 실행하지 말고 `./scripts/restart-service.sh`를 사용하세요.

### 수동 실행

LaunchAgent를 설치하지 않은 개발 환경에서만 사용합니다.

```bash
cd image.gorani.me

IMAGE_STORAGE_ROOT=/Volumes/gorani-images/image-store \
IMAGE_THUMBNAIL_FORMAT=webp \
IMAGE_API_KEYS='replace-me-with-a-real-secret' \
PGDATABASE=postgres \
./scripts/run-service.sh
```

정상 실행되면 아래처럼 출력됩니다.

```text
Listening on http://127.0.0.1:8080
```

### 테스트 실행

```bash
python3 -m unittest discover -s tests -v
```

`tests/test_db_search_path.py`는 `initdb`·`pg_ctl`·`psql`이 있으면 `/tmp` 아래에 임시 PostgreSQL 클러스터를 띄워 실제 SQL을 실행합니다. TCP를 열지 않고 전용 소켓 디렉터리와 포트로만 접속하며, 세 실행 파일이 없으면 건너뜁니다. CI에서는 PostgreSQL이 들어 있는 Ubuntu 작업(`db`)이 이 시험을 실행합니다.

### 기본 포트 변경

```bash
IMAGE_UPLOAD_PORT=8090 \
IMAGE_STORAGE_ROOT=/Volumes/gorani-images/image-store \
IMAGE_API_KEYS='replace-me-with-a-real-secret' \
PGDATABASE=postgres \
./scripts/run-service.sh
```

## API 사용 방법

### 1. 헬스체크

```bash
curl http://127.0.0.1:8080/healthz
```

예상 응답:

```json
{"status": "ok"}
```

응답에는 `X-Image-Release`, `X-Image-Pid`, `Cache-Control: no-store`도 포함됩니다.
일반 실행의 release 값은 `unmanaged`이며, 이 응답 자체는 DB/SMB readiness 검사가 아닙니다.

### 2. 업로드

업로드는 `multipart/form-data`로 `image` 필드를 보내야 합니다.

```bash
curl -X POST \
  -H "X-API-Key: replace-me-with-a-real-secret" \
  -F "image=@/path/to/photo.png" \
  http://127.0.0.1:8080/upload
```

예상 응답 예시:

```json
{
  "id": 1,
  "sha256": "....",
  "original": {
    "url": "/i/original/ab/cd/<sha256>.png",
    "content_type": "image/png",
    "width": 400,
    "height": 400,
    "bytes": 4889
  },
  "variants": [
    {
      "kind": "thumb_160",
      "url": "/i/variants/ab/cd/<sha256>__thumb_160.webp",
      "width": 160,
      "height": 160,
      "bytes": 5364
    }
  ]
}
```

### 3. 메타데이터 조회

```bash
curl http://127.0.0.1:8080/assets/<sha256>
```

조회는 현재 인증 없이 가능합니다.

### 4. 삭제

```bash
curl -X DELETE \
  -H "X-API-Key: replace-me-with-a-real-secret" \
  http://127.0.0.1:8080/assets/<sha256>
```

예상 응답:

```json
{"status": "deleted", "sha256": "<sha256>"}
```

## 저장 구조

실제 파일은 해시 기반 경로에 저장됩니다.

예시:

- 원본: `original/43/b7/<sha256>.png`
- 썸네일: `variants/43/b7/<sha256>__thumb_160.webp`
- 종목 로고 namespace 예시 원본: `symbols/original/43/b7/<sha256>.png`
- 종목 로고 namespace 예시 썸네일: `symbols/variants/43/b7/<sha256>__thumb_160.webp`

이 구조의 장점:

- 디렉터리 편중 방지
- 동일 파일 중복 관리 용이
- 캐시 가능한 불변 URL 구성 쉬움

### 디렉터리 구조 예시

저장 루트 아래 구조는 대략 아래처럼 됩니다.

```text
image-store/
├── original/
│   └── 43/
│       └── b7/
│           └── 43b78bfe96a88f7f2b500ee07b389d9838d8c10b698d96223513b865415b967a.png
└── variants/
    └── 43/
        └── b7/
            ├── 43b78bfe96a88f7f2b500ee07b389d9838d8c10b698d96223513b865415b967a__thumb_160.webp
            └── 43b78bfe96a88f7f2b500ee07b389d9838d8c10b698d96223513b865415b967a__thumb_320.webp
```

첫 두 단계 폴더인 `43/b7` 같은 값은 SHA-256 앞부분을 잘라서 만든 것입니다. 이렇게 하면 한 디렉터리에 파일이 과도하게 몰리는 것을 줄일 수 있습니다.

### DB와 파일의 관계

파일은 공유폴더에 있고, DB에는 그 파일을 가리키는 정보만 있습니다.

- `assets`
  원본 이미지 1건을 나타냅니다.
- `asset_variants`
  원본 이미지에 연결된 썸네일들을 나타냅니다.

즉, 원본 1개와 썸네일 여러 개를 DB에서 연결해 관리하는 구조입니다.

## 캐시

캐시는 이 업로드 서비스가 아니라 Nginx가 주로 담당합니다.

권장 방식:

- 해시 기반 불변 URL 사용
- Nginx에서 긴 `Cache-Control` 부여
- 브라우저와 OS 캐시 활용

권장 Nginx 응답 헤더 예시:

```nginx
expires 1y;
add_header Cache-Control "public, max-age=31536000, immutable";
```

## Nginx 연동

업로드는 **우리 서비스의 글쓰기·어드민 기능만 지원**합니다. [업로드 접근 정책](docs/external-upload-security.md)에
따라 자사 백엔드에서 권한을 검사하고, 공개 Nginx 업로드 경로는 차단합니다. 외부용 API, 브라우저 직접
업로드, 티켓 발급은 지원하지 않으며 API key를 브라우저/Swift 앱에 배포하지 않습니다.

Nginx 프로젝트에 전달할 상세 계약은 [docs/nginx-integration.md](docs/nginx-integration.md)에 정리되어 있습니다.

핵심만 요약하면:

- 업로드 서비스는 공유폴더에 저장만 함
- Nginx는 그 파일을 직접 읽어 서빙함
- 앱을 거치지 않고 정적 파일로 바로 응답함
- 공개 URL 규칙은 업로드 서비스와 Nginx가 동일하게 맞춰야 함
- 종목 로고처럼 별도 namespace가 필요한 경우 `/i/symbols/...`와 `symbols/...` 경로를 같은 방식으로 맞춰야 함

## 현재 구현 제약

- MIME 타입과 기본 이미지 크기 검사는 `file`과 macOS `sips`를 사용합니다.
- JPEG/PNG/TIFF/WebP의 EXIF 방향 검사와 기본 `webp` 썸네일 생성은 제한시간이 적용된 Pillow 자식 프로세스에서 수행합니다.
- `jpeg` 또는 `png` 썸네일 포맷을 명시하면 `sips`로 생성합니다.
- 읽기 API는 공개 상태이고, 쓰기 API만 API key로 보호합니다.
- PostgreSQL 연결은 현재 Python 드라이버가 아니라 `psql` CLI를 사용합니다.

## 추천 운영 순서

운영할 때는 아래 순서가 가장 안전합니다.

1. SMB 공유폴더 마운트 확인
2. 공유폴더 쓰기 테스트
3. PostgreSQL 접속 확인
4. API 키 설정
5. 업로드 서비스 실행
6. 테스트 업로드
7. Nginx에서 생성된 파일 URL 확인

## 관련 문서

- [AGENTS.md](AGENTS.md)
- [docs/setup.md](docs/setup.md)
- [docs/auto-deployment.md](docs/auto-deployment.md)
- [docs/external-upload-security.md](docs/external-upload-security.md)
- [docs/frontend-image-upload.md](docs/frontend-image-upload.md)
- [docs/nginx-integration.md](docs/nginx-integration.md)
- [sql/schema.sql](sql/schema.sql)

## 앞으로 보강하면 좋은 항목

- `README`의 `.env` 예시 추가
- 서비스 데몬 등록 방법 정리
- 구조화 로그 추가
- 백그라운드 썸네일 작업 분리
- native PostgreSQL 드라이버로 교체
