# PatchForge

LAN 内専用のパッチバンドル・ビルドサーバー。複数の Morphe 互換パッチソース
(`patches-bundle.json` / `.mpp`) を取り込み、WebUI で選んだアプリ・パッチだけを
ビルドし、**F-Droid 互換リポジトリ (`index-v1` / `index-v2`)** として配布する。

- 設計仕様: [`docs/SPEC.md`](docs/SPEC.md)
- 製品名: **PatchForge**（SPEC §2.1/§10 の名称・ブランド制限により "Morphe" の
  名称・ロゴは UI / repo 名 / 成果物名に使わない）
- スコープ: LAN 専用・単一ユーザー・単一ワーカー（並列ビルドなし）
- **APKM 必須アプリ（X / Reddit / Instagram 等）も自動取得・自動ビルド**:
  `justapk download <pkg> --no-convert` を既定経路とし、`.xapk` / `.apkm` / `.apks`
  の分割バンドルは Morphe CLI の内蔵マージにそのまま渡す。単一 `.apk` しか返さない
  ソースでは `-s` を切り替えて別ソースへ自動リトライし、手動アップロードは全ソース
  障害・対象 version 不一致時の任意フォールバック（SPEC §2.2 / §5-6）

> `backend/app/services/`, `backend/app/worker/`, `frontend/` は並行実装の担当範囲。
> 本 README の API/DB 契約はその実装と接続する前提で書かれている。

---

## 1. アーキテクチャ

```
LANクライアント
   ├── /repo/*  ──► FastAPI 静的ハンドラ（認証なし・SPA fallback 禁止・Range/HEAD/ETag）
   └── / , /api/* ─► Caddy(tls internal) ─► FastAPI（認証なし・LAN限定）
                                              │
                                    SQLite (WAL) ── DBキュー
                                              │
                                    Worker（concurrency=1）
                                    resolve → acquire(justapk --no-convert)
                                    → verify → patch(Morphe CLI) → resign(apksigner v1+v2+v3) → verify → fdroid update
```

- 進捗は `GET /api/builds/{id}` のポーリング、ログは
  `GET /api/builds/{id}/logs?offset=` で末尾取得。
- 状態: `queued / running / fetching / patching / publishing / published / failed / canceled`。

## 2. ディレクトリ

```
backend/
  app/
    main.py            # FastAPI + app.frontend() + /repo 静的配信
    core/              # config(pydantic-settings), db(WAL), security(0600/0700 と セキュリティヘッダ), bridge
    models/            # tables.py(SPEC §4 の10テーブル), schemas.py(API入出力)
    api/               # sources/apps/patches/profiles/builds/originals/repo/scheduler/settings/static_repo
    services/          # (並行担当) sources/acquisition/patcher/publisher/scheduler
    worker/            # (並行担当) DBキュー消費, healthcheck
  tests/test_api.py    # API 単体・結合テスト
  pyproject.toml       # [tool.fastapi] entrypoint = "app.main:app"
frontend/              # (並行担当) Vite + React + shadcn/ui
data/                  # Git管理外・バックアップ対象
  app.db (+ -wal/-shm)
  originals/<pkg>/<versionCode>.<ext>
  bundles/<source>/<version>.mpp
  builds/<id>/{in,out,scratch,result.json,log.txt}
  profiles/<profileId>/options.json
  fdroid/{config.yml,metadata/,repo/}
  keys/{app.keystore,repo.keystore}
bin/                   # morphe-desktop-*-all.jar など（Git管理外）
Caddyfile              # tls internal・認証なし（/repo/* は公開）
```

## 3. 必要環境

| ツール | バージョン | 用途 |
|---|---|---|
| Python | 3.11+（検証は 3.13.5） | API / ワーカー |
| Java | **21 以上** | Morphe CLI（必須） |
| Node | 22+（検証は 24.x） | フロントエンドのビルド |
| `apksigner` | Android build-tools v30+ | `fdroid update` の index 署名（**必須**） |
| `fdroid` | `pip install fdroidserver` (2.4.x) | repo index 生成 |
| Caddy | 2.x | TLS（認証なし。LAN 直結なら API 単体でも可） |

`androguard==4.1.4` / `justapk 0.1.1` は Python 依存として `backend/pyproject.toml`
に固定済み。androguard が無い環境でもアップロード検証は
XAPK/APKM の `manifest.json` によるフォールバックで動作する（base APK の
マニフェストが読める場合はそちらが真実）。

## 4. セットアップ

```bash
# 1) backend venv（uv 推奨。ensurepip の無い環境では uv を使う）
cd backend
curl -LsSf https://astral.sh/uv/install.sh | sh    # 未導入なら
~/.local/bin/uv venv --python 3.13 .venv
~/.local/bin/uv pip install -p .venv/bin/python -e ".[dev]"

# 2) CLI jar を bin/ に置く（SPEC §2.3 の実測どおり JRE21 で動く）
#    bin/morphe-desktop-2.4.0-all.jar  (resolve_cli_jar() が自動検出)

# 3) 環境変数 / secrets（後述）を設定して起動
cd backend
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 \
  --proxy-headers --forwarded-allow-ips=127.0.0.1

# 4) ワーカー（別プロセス・単一 concurrency）
cd backend
.venv/bin/python -m app.worker.main

# 5) フロントエンド（並行担当の実装後）
cd frontend && npm ci && npm run build     # -> frontend/dist（自動でマウントされる）

# 6) Caddy（TLS のみ・認証なし）。管理UIは https://patchforge.lan/
caddy run --config Caddyfile
```

アクセス（認証なし）:

- **ログインはありません。** LAN 内のブラウザから `https://patchforge.lan/` を開くと
  そのまま管理UIが使えます（`/api/*` も全てオープン）。
- 認証エンドポイントはありません（`/api/auth/*` も削除済み）。
- 信頼境界は **ネットワーク** です。API ポートは `127.0.0.1:8000` に固定し、
  LAN 外へ公開しないでください。鍵ファイルの 0600/0700 保護は維持しています。

## 5. 環境変数（`MORPHE_*` はエイリアス、`PATCHBAY_*` が主系）

> 環境変数の接頭辞は既存の `PATCHBAY_` をそのまま使います（`MORPHE_*` を別名で受理）。
> `PATCHFORGE_*` 接頭辞は実装していません（services/worker も `PATCHBAY_*` を直接読むため）。

| 変数 | 既定 | 説明 |
|---|---|---|
| `MORPHE_DATA_DIR` / `PATCHBAY_DATA_DIR` | `<repo>/data` | SQLite・originals・builds・fdroid・keys（相対値は repo ルート基準。worker と揃えるため**絶対パス推奨**） |
| `PATCHBAY_ENVIRONMENT` | `production` | `production`/`development`/`test` |
| `PATCHBAY_FRONTEND_ENABLED` / `PATCHBAY_FRONTEND_DIST` | `true` / `frontend/dist` | SPA マウント制御 |
| `MORPHE_KEYSTORE_STORE_PASSWORD` / `MORPHE_KEYSTORE_KEY_PASSWORD` | なし | 出力APK署名 keystore（`data/keys/app.keystore`） |
| `MORPHE_CLI_JAR` / `PATCHBAY_MORPHE_CLI_JAR` | `bin/morphe.jar` 等 | Morphe CLI jar |
| `PATCHBAY_FDROID_BIN` | `fdroid` | fdroidserver 実行ファイル |
| `PATCHBAY_APKSIGNER` | PATH / SDK 自動探索 | `fdroid update` に必須 |
| `PATCHBAY_REPO_KEYSTOREPASS`（別名 `PATCHFORGE_REPO_KEYSTOREPASS`） / `PATCHBAY_REPO_KEYPASS` | なし | `data/fdroid/config.yml` の `{env: ...}` 参照（repo index 署名鍵）。status の keytool 指紋算出にも使用 |
| `PATCHBAY_REPO_URL` | `https://patchforge.lan/repo` | クライアント登録 URL |
| `PATCHBAY_WORKER_*` | ワーカー既定 | ワーカーのポーリング等（services/worker 担当） |

Compose secrets: `/run/secrets/<field>` を `pydantic-settings(secrets_dir="/run/secrets")`
が読む（`keystore_pass`, `key_pass` 等）。WebUI / API には **指紋と設定済みフラグだけ** を返す
（`GET /api/settings` の `paths.secrets` / `GET /api/repo/settings`）。

## 6. パーミッションと秘密情報

- `data/` と `data/keys/`: `0700`（`Settings.ensure_dirs()`）。
- `data/keys/*.keystore`, 生成した `options.json`: `0600`
  （`app.core.security.write_private_file`）。
- `data/fdroid/config.yml`: `0600`、webroot 外。パスワードは `{env: VAR}` 参照。
- 起動時（`lifespan`）に `app.services.patcher.ensure_app_keystore` を best-effort 呼び出し、
  `data/keys/app.keystore` を初回自動生成します（`keytool` 不在・services 未接続ならログのみで API は起動継続）。
- `GET /api/repo/status` は `config_private`（0600 判定）を返す。

## 7. データモデル（SPEC §4 の 10 テーブル）

`patch_source` / `patch_bundle` / `patch_catalog` / `app` / `original_apk` /
`profile` / `build` / `build_log` / `artifact` / `setting`

- JSON 系カラム（`*_json`）は TEXT（`json.dumps`）。
  例: `profile.enabled_sources_json = "[1,2]"`,
  `app.supported_versions_json = "[{\"version\":\"21.47.483\",...}]"`。
- `profile.options_path` が **パッチ選択の唯一の真実**（`options-create` 形式の配列）。
  CLI フラグ `-e/-d/-O/--exclusive` は API からは一切出さない。
- `original_apk.version_code/version_name` は base APK マニフェストから読んだ値
  （justapk のファイル名・JSON の version は信頼しない）。
- 時刻は timezone-aware UTC（SQLModel 0.0.50 の `UTCDateTime`）。

## 8. API

認証: **なし**。`/api/*` は全てオープンで、cookie セッション・CSRF ヘッダは不要
（LAN 内専用の割り切り）。`/repo/*` も同様に認証なし。ログイン・セッション・
パスワード管理・CSRF のエンドポイントは持たない。

| Method | Path | 備考 |
|---|---|---|
| GET/POST | `/api/sources` | URL 正規化（`github.com/o/r` → raw manifest） |
| GET/PATCH/DELETE | `/api/sources/{id}` | `channel` 変更時は manifest_url を `main` ↔ `dev` に自動追従し `last_version` をクリア（明示 manifest_url は保持） |
| POST | `/api/sources/{id}/refresh` | サービス未実装時は 200 `{service_available:false}` |
| GET/POST | `/api/apps` | パッケージ重複は 409。`display_name` / `supported_versions` / `required_input_type` はカタログから自動補完（明示指定が優先）。**登録時に既定プロファイル（`Default`, `auto_apply=true`）と `options.json` を自動作成**し、`default_profile_id` を返す |
| POST | `/api/apps/{id}/ensure-profile` | 既定プロファイルが無ければ作成し、あればそのまま返す（冪等。既存DBのアプリ用） |
| GET | `/api/apps/catalog?source_id=&include_registered=` | パッチソースの最新バンドルから登録候補アプリ一覧（`{apps:[{package_name,display_name,required_input_type,patch_count,sources[],supported_versions[],registered,app_id}], count}`） |
| GET/PATCH/DELETE | `/api/apps/{id}` | |
| POST | `/api/apps/{id}/resolve-versions` | `{versions:[{version,version_code,experimental}]}` |
| POST | `/api/apps/{id}/verify-cert` | 原本の証明書を `pinned_cert_sha256` に固定 |
| GET | `/api/patches?source_id=&package=` | `{sources:[...]}`（既定で有効ソースのみ。`package` 指定時は Universal(`*`) も含む。`include_disabled=true` / `include_universal=false` で制御） |
| GET | `/api/patches/packages` | カタログ内パッケージ一覧 |
| GET/POST | `/api/profiles` | 複数ソースは `acknowledged_multi_source=true` 必須（409） |
| GET/PATCH/DELETE | `/api/profiles/{id}` | |
| GET/PUT | `/api/profiles/{id}/options` | **配列**。PUT はソース競合 ack を再確認 |
| POST | `/api/profiles/{id}/options/reset` | `options-create` を再実行（マージ） |
| POST | `/api/builds` | `202 {build_id}`。同一プロファイルの実行中ビルドは 409 |
| GET | `/api/builds?status=&profile_id=&limit=&offset=` | |
| GET | `/api/builds/{id}` | build + `logs`(末尾200) + `log_count` + `artifacts` |
| GET | `/api/builds/{id}/logs?offset=&limit=&source=auto\|db\|file` | |
| POST | `/api/builds/{id}/retry` / `/cancel` | cancel は `killpg` |
| GET/HEAD | `/api/builds/{id}/artifact` | `application/vnd.android.package-archive` |
| POST | `/api/originals` | multipart `app_id` + `file`（package/versionCode/証明書を検証） |
| GET | `/api/originals?app_id=` / `/api/originals/{id}` | 原本一覧・単体取得 |
| GET | `/api/repo/status` / `POST /api/repo/update` | status は `initialized,repo_url,fingerprint,index_present,apk_count,last_update,...` |
| GET | `/api/repo/settings` | repo 設定の実効値 + サービス有無 + 秘密フラグ（値は返さない） |
| GET | `/api/scheduler/status` / `POST /api/scheduler/run` | run は `202` |
| GET | `/api/scheduler/heartbeat` | worker の `worker-heartbeat.json` から `alive/status/pid/current_build_id` |
| GET/PATCH | `/api/settings` | 許可キーのみ（未知キーは 422）。`default_check_interval_minutes` 更新時は `scheduler.interval_minutes` も同時更新 |
| GET | `/api/settings/schema` | 編集可能キーの一覧 |
| POST | `/api/settings/justapk-test` | `justapk --version` の疎通確認 |
| GET | `/api/health` | 死活・DB 疎通（認証なし） |
| GET/HEAD | `/repo/{path}` | SPA fallback 禁止・Range/ETag/304 |

> `channel=dev` のパッチソースはリポジトリの **`dev` ブランチ**を参照します
> （例: `crimera/piko` の `dev` ブランチの `patches-bundle.json`）。`channel=stable`（既定）は **`main`** ブランチを参照します。

サービス層（並行実装）が未接続のとき、API は
`app.core.bridge` 経由の遅延 import で **フォールバック応答**
（`service_available:false` / ローカル既定値）を返す。これにより
`pytest backend/tests/test_api.py` はサービス未実装でも通る。

## 9. 自動化（Scheduler / Worker）

- 監視対象は `app.enabled=true` のアプリのみ。自動キュー投入は
  `app.auto_patch=true` かつ `profile.auto_apply=true`。
- 差分は (a) バンドル version、(b) 対象 version、(c) プロファイル内容
  （`options.json` ハッシュ）のいずれか。差分が無ければ再ビルドしない。
- 失敗時は**公開せず**、直前の `published` 成果物を repo に残す。
- ワーカーは起動時に `running` を `failed (interrupted)` に回収し、
  ハートビートを `data/worker-heartbeat.json` に書く
  （`GET /api/scheduler/heartbeat` で確認）。

## 10. リポジトリ公開手順（SPEC §2.4）

1. 署名済み APK を `data/fdroid/repo/<package>_<versionCode>.apk` に配置（**APK 先**）。
2. `data/fdroid/metadata/<package>.yml` を生成
   （`AllowedAPKSigningKeys` に**出力署名**の小文字 SHA-256, `UpdateCheckMode: Static`）。
3. `fdroid update`（初回のみ `fdroid update -c`）。`fdroid publish` は使わない。
4. index 更新後にクライアントへ反映。**index-v2 公開後に v1-only へ戻さない**。

クライアント登録 URL:

```
https://patchforge.lan/repo?fingerprint=<64HEX>
```

`fingerprint` は `GET /api/repo/status` か `fdroid update` の出力から取得。未キャッシュ時は repo keystore から
`keytool` で証明書 SHA-256 を算出してキャッシュし、そのまま `?fingerprint=` 付き登録 URL を生成できます。

> patch 後・verify 前に固定keystoreで `apksigner sign`（v1+v2+v3）を実行する（`RESIGNING`）。
> Morphe CLI 2.4.0 は v2 のみ署名するため、`minSdkVersion < 24` の APK で `Missing META-INF/MANIFEST.MF` を避けるための再署名。
>
> パッチ済み APK は元と署名が異なるため、同一 `applicationId` のままでは
> Android/F-Droid が更新を拒否する。プロファイルの `output_package_id`
> （既定は元と別 ID）で共存させるか、アンインストールを利用者に説明する。

## 11. テスト

```bash
# backend だけ（サービス層が未接続でも通る）
cd backend && .venv/bin/python -m pytest tests/test_api.py -q

# リポジトリルートから
backend/.venv/bin/python -m pytest backend/tests/test_api.py -q
```

テストは毎回 `MORPHE_DATA_DIR` を一時ディレクトリに向け、
`app.core.bridge.resolve` を無効化して**オフライン**で実行する
（外部 HTTP / Java / fdroid を呼ばない）。各テストで DB を作り直し、
TestClient も新規（cookie は使わない）。

## 12. セキュリティ / 運用メモ

- **信頼境界は LAN**: 認証はありません。API ポートを `127.0.0.1` に固定し、
  Caddy の `tls internal` で通信を保護する。LAN 外へ公開しないこと
  （`/api/*` は誰でもビルド投入・削除ができる前提で運用する）。
- 取得 APK の検証: 外部から取得した APK は必ず package / versionCode / 証明書 SHA-256 を
  検証してからパッチに渡す（APKPure/APKMirror は改ざんリスク前提）。
- ソースは TOFU で公開鍵/指紋を `patch_source.pinned_pubkey` に固定。
  鍵変更は拒否（`allow_key_change` を明示しない限り）。
- 署名鍵を失うと更新 install が不可能。`data/keys/` と
  `data/fdroid/config.yml` は暗号化してバックアップする。
- バックアップ対象: `data/fdroid/repo/`, `data/fdroid/config.yml`,
  `data/keys/`, `data/app.db`。
- ライセンス: パッチバンドルは GPLv3（Morphe は §7 追加条件）、名称・ロゴは
  使わない。`matlink/gplaycli`（AGPLv3）は組み込まない。
- `/repo/*` は **SPA fallback 禁止**（index.html を返すとクライアントの署名検証が
  失敗する）。`static_repo.py` は 404 を plain text で返し、`HEAD`/`Range`/`ETag`
  を維持する。UI の `/repository`（React Router）は通常の SPA fallback 対象で、
  `/repo` ツリーとは完全に別扱い（`main.py` の catch-all は `/repo*` を除外）。

## 13. 既知の制約

- `apksigner`（Android build-tools v30+）が無いと `fdroid update` の
  `entry.jar` 署名が失敗する（SPEC §2.6 実測）。
- `justapk` の `-v/--app-version` は実際のバージョンを指定できない
  （取得後に base APK から真の versionCode を読む）。
- APKM 必須アプリ（X / Instagram / Reddit 等）も自動取得が既定。分割バンドルを返す
  ソースが無い場合のみ手動アップロード（任意フォールバック）を使う。APKMirror は
  Cloudflare 制約があるため、自動リトライは `apk20` → `apkpure` → `apkcombo` →
  `uptodown` → `apkmirror` の順で他ソースを先に試す。
- 単一ワーカー・直列ビルドのみ（並列実行は非目標）。
