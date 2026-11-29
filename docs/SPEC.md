# morphe-server 設計仕様 (SPEC)

> ステータス: 設計確定（実装は未着手）
> 最終更新: 2026-11-29
> スコープ: **LAN内専用**。Morphe系パッチを複数ソースから取り込み、WebUIで指定したソース・パッチだけをビルドし、F-Droid互換リポジトリとして配布するサーバー。

---

## 1. 目的 / 非目的

### 目的
- 元APK / APKM を **justapk で**取得し、**実際のバージョンを読み取ってパッチ対象か検証**する（justapk はバージョン指定できない。§2.2/§2.6参照）
- Morphe 互換パッチバンドル（`.mpp`）を複数ソースから取り込み、**Morpheアプリのエキスパートモードと同じ方法**で扱う（複数ソースを同時選択、ソース別タブでパッチ選択、デフォルト選択が初期状態、ユーザーが除外/選択を上書き）
- パッチ済みAPKを固定鍵で署名し、F-Droid互換リポジトリ（`index-v1` / `index-v2`）として LAN 内に公開する
- **WebUIで有効にしたアプリについて、パッチソースの更新を定期チェックし、差分があれば自動でパッチを当ててrepoに公開する**（Morpheアプリのサーバー版）
- 手動トリガーも併用できる
- ビルド履歴・ログ・成果物を WebUI で確認できるようにする

### Morpheアプリとの対応（コンセプトマップ）

| Morphe Manager / Desktop の操作 | 本サーバーでの相当機能 |
|---|---|
| Patch Sources に remote URL を追加 | `Patch Sources` 画面で GitHub/manifest URL を登録（有効/無効トグル付き） |
| アプリを選んでパッチを選ぶ | `Apps` + `Profiles` で対象アプリ・使用ソースを保存。**Patches 画面はエキスパートモードと同じくデフォルト選択が初期状態**、ソース別タブで個別に選び直し |
| 「更新があります」バッジを見て再パッチ | Scheduler が定期チェックし、差分を検出したら自動でビルドキューに投入 |
| パッチ済みAPKを端末にinstall | `fdroid update` で repo を更新し、LAN内のF-Droidクライアントが更新を取得 |

つまり **「Morpheアプリのエキスパートモード相当の操作（複数ソース登録→アプリ選択→デフォルト選択からのパッチ調整）をサーバー側で常時実行し、成果をF-Droid repoに流す」** のが本サーバーの中核機能。UIで指定していないアプリ・ソースは監視もビルドもしない。

### 非目的（初期スコープ外）
- パッチ自体の開発・改変 / ReVanced CLI 対応
- インターネット公開 / マルチテナント / SaaS化 / Google Play への再配布
- 署名鍵のHSM化（初期はファイル権限 + Compose secrets で保護）
- 複数ビルドの並列実行（初期は単一ワーカーで直列）

---

## 2. 調査で確認した事実（2026-11-29 時点）

出典は §12。ここに記載した値は実装時の前提として扱う。

### 2.1 Morphe / Piko エコシステム

| 項目 | 確認内容 |
|---|---|
| Morphe Patches | `MorpheApp/morphe-patches`。最新安定 `v2.4.0`（2026-11-26）、266 patches。対象: YouTube(129) / YouTube Music(63) / Reddit(69) / Universal(5)。ライセンス GPLv3 + §7 の追加条件（帰属表示と**名称・ブランド制限**）。 |
| Piko | `crimera/piko`。最新安定 `v3.11.1`（2026-11-10）、141 patches。対象: Twitter/X(75) / Instagram(66)。Morphe CLI で `java -jar cli.jar patch --patches piko.mpp input.apkm`。v12.5.0-release.0 以降は X-Shim 不要。New X は別プロジェクト（`crimera/piko-newx`、開発は `x-lite` ブランチ）。 |
| リリース物 | 両者とも `patches-<version>.mpp` を GitHub Release に添付。例: `patches-2.4.0.mpp` (SHA-256 `880d559a…`), `patches-3.11.1.mpp` (SHA-256 `dde8e119…`)。`.mpp` は JAR/ZIP で、`META-INF/MANIFEST.MF` の `Name`/`Version` を CLI が読む。拡張 (`.mpe`) は `.mpp` 内に同梱され、`--integrations` のような別フラグは無い。 |
| バンドルmanifest | リポジトリ直下の `patches-bundle.json`: `created_at`, `version`, `download_url`, `signature_download_url`, `public_key`, `description`。**Morphe公式の `download_url` はスキームレス（`github.com/...`）なので `https://` を付ける**。piko は `.mpp.asc` を広告するがチャネルにより空のこともある（署名検証は best-effort、SHA-256固定を主経路に）。 |
| パッチカタログ | `patches-list.json`: `{NOTE, version, patches:[...]}`。patch は `name`, `description`, `default`, `category`, `compatiblePackages[]`, `options[]`。`compatiblePackages[i]`: `packageName`, `name`, `apkFileType` (`APK_REQUIRED`/`APKM`), `signatures`, `formFactor`, `targets[{version, versionCodes, isExperimental, minSdk, description}]`。`options[i]`: `key`, `title`, `description`, `required`, `type` (`kotlin.String` 等), `default`, `values`。 |
| **対象バージョン** | 例: YouTube `21.47.483🧪 / 21.46.522🧪 / 21.45.82🧪 / 21.30.216 / 21.28.208 / 21.23.492 / 20.51.39 / 20.26.46`、YT Music `9.47.51🧪 … 9.15.51`、Reddit `2026.48.0🧪 … 2026.10.0`、X `12.19.1-release.0`、Instagram `452.1.0.53.64`。🧪 は experimental。 |
| **入力ファイル種別** | YouTube / YT Music は `APK_REQUIRED`、**Reddit / X / Instagram は `APKM`**。Morphe Desktop CLI は `.apk/.apkm/.xapk/.apks` を自動マージしてパッチ可能（ReVanced CLI は非対応）。ただしパッチ側が APKM を要求する場合は APKM を渡す。 |
| 複数バンドル | `-p/--patches` は繰り返し指定可。**`-e/-d/-O` は直後の `-p` バンドルに属する**。インデックス指定 (`--ei/--di`) は全バンドル共通の連番（`list-patches -p a -p b` で確認）。 |
| 選択・オプション | `-e`, `--ei`, `-d`, `--di`, `--exclusive`, `-Okey=value`, **`--options-file`**, `--options-update`, `-f/--force`, `--continue-on-error`, `-r/--result-file`。**`options-create` のJSONはバンドルごとの配列**: `[{"meta":{"created_at","updated_at","source","sha256"}, "patches":{"<patch名>":{"enabled":true/false,"options":{...}}}}]`（§2.6で実測）。`default:true` のパッチは `enabled:true`、デフォルトオフのパッチは `false` で初期化される。**再実行は既存設定をマージし、新パッチをデフォルト値で追加、削除パッチを除去する**（実測で `Hide ads:false` が保持された）。CLI フラグはファイルより優先されるため、本サーバーは `-e/-d/-O` を使わず **`--options-file` を唯一の真実**にする。 |
| 署名 | 既定は共有keystore `morphe-data/morphe.keystore`（初回自動生成、PKCS12、既定 alias と各パスワードは `Morphe` → **サーバーでは必ず上書き**）。`--keystore`, `--keystore-<storepass>`, `--keystore-entry-alias`, `--keystore-entry-<keypass>`, `--signer`, `--unsigned`。piko は署名スプーフィング系パッチを含むため `--unsigned` は使わず固定keystoreで署名。`MORPHE_DATA_DIR` でキャッシュ先を変更可。 |
| 実行環境 | **JRE 21以上**必須。ローカル確認: Python 3.13.5 / Java 21.0.13 / Node 24.22.3 / Docker 無し。 |
| ライセンス注意 | 生成物・UI・repo名に "Morphe" の名称/ロゴを使わない（GPLv3 §7c/7e）。本サーバーは独自名称にする。 |
| ソース登録形式 | 有効な remote URL: `github.com/owner/repo`, `gitlab.com/owner/repo`, `.../patches-bundle.json`, `https://morphe.software/add-source?github=owner/repo[&name=...&app=...]`。**`channel=dev` のソースは `dev` ブランチ（`.../dev/patches-bundle.json`）を参照**し、channel を切り替えた際は `manifest_url` も自動で `main` ↔ `dev` に追従、`last_version` はクリアされる（明示指定した `manifest_url` は上書きしない）。Codeberg と直接 `.json` も GUI で可。Manager はソースを順序付き優先度で扱い、複数ソース同一アプリは選択UIを出す（TLS/署名鍵は TOFU ピン留め、鍵変更は拒否）。CLI は `-p` の繰り返しで同等を実現する。 |

### 2.2 元APKの入手手段（重要: 「最新版」は罠）

パッチは固定バージョン群しか支持する。**`list-versions -x` でサポート対象一覧を取得し、取得したAPKの実際のversionがその中にあるかを照合する**。ただし justapk 0.1.1 は `-v` を指定しても最新版しか取得しない（§2.6）。そのため「対象versionを指定して取得」はできず、**justapk は最新版取得ツールとして使い、対象判定は取得後に行う**。対象外なら（任意の救済手段として）手動アップロード、または `force_latest` の明示オーバーライドになる。

**APKM を要求するパッチ（X / Reddit / Instagram 等）でも取得は自動化する。** `justapk download <pkg> --no-convert` を既定経路とし、分割バンドルは Morphe CLI の内蔵マージに渡す。手動アップロードは「APKM 必須アプリの基本手段」ではなく、**全ソース障害・対象version不一致時の任意フォールバック**に位置づける（§5-6）。

| 手段 | 評価（2026-11-29） | 用途 |
|---|---|---|
| **`justapk` 0.1.1 (Python 3.11+, MIT)** | **本サーバーの主経路に採用**。6ソース（APK20 / F-Droid / APKPure / APKMirror / Uptodown / APKCombo）を自動フォールバック。ログイン不要、`-s <source>` でソース固定、`info` と `download` が JSON 出力（`path`, `package`, `version`, `source`, `size`, `sha256`）。**実地検証済み**（§2.6）。ただし **`-v` はバージョン指定として機能しない**（後述）。 | **自動取得の既定（最新版を取得）** |
| APKMirror（`apkmirror-dl`, `apkmd`, `monsivamon/twitter-apk`） | APKM の代表的な源だが Cloudflare Turnstile で自動化が脆弱。`monsivamon/twitter-apk` は自動CIを諦め手動ビルドへ移行済み。justapk の APKMirror ソースも同じ制約を受ける。 | **補助ソース**（他ソースで分割バンドルが取れない場合の自動フォールバック先） |
| `EFForg/apkeep` 1.1.0 (MIT) | 保守は良好だが Googleアカウント＋AAS token が必要。Play は最新のみでバージョン指定不可。justapk で取得できない場合の任意代替。 | 任意の補助取得 |
| `vichhka-git/gplay-cli` (Rust v0.1.0) | version指定可だが Aurora配布エンドポイントが `403`/DNS応答なしを実測。未検証。 | 任意の補助取得（失敗前提） |
| `matlink/gplaycli` (PyPI 3.29, 2020) | **使用しない**。トークン配布サーバ 404、認証情報ログイン破綻、Python 3.12+ で protobuf クラッシュ、2021年以降更新なし。**AGPLv3**。 | × |
| WebUI手動アップロード | 最も確実だが既定手段ではない。全ソース障害・対象version不一致時の救済経路。 | **任意フォールバック**（UI 導線は用意する） |

**設計判断**

- `AcquisitionAdapter` で抽象化し、アプリごとに `acquisition_source`（**`justapk`** / `manual`、任意で `apkeep`）と `required_input_type` を設定する。
- 既定は **justapk で自動取得**（`required_input_type` が APKM のアプリも含む）。検証NG・全ソース失敗時のみ、任意のフォールバックとして手動アップロードを案内する。
- justapk は**常に `--no-convert` で呼び、XAPK/APKS のマージは Morphe CLI に任せる**。既定の `convert` は APKEditor で単一APKにして**デバッグ鍵で再署名**するため、パッチ対象の署名ピンと衝突する。
- **重要（実測）: justapk の `-v/--app-version` は「指定バージョンをダウンロード」しない。** ソース実装を確認したところ `apk20` / `apkpure` / `uptodown` / `apkmirror` は `version` 引数を**ファイル名のラベルにだけ使い**、実際は常に最新を取得する。実際に `-v 21.30.216` を指定したところ、中身は `21.47.483`（versionCode `1561317016`）の XAPK が `com.google.android.youtube-21.30.216.xapk` という名前で保存された。**バージョン指定が真正に効くのは `fdroid` ソースのみ**。
- したがって取得は **「最新版を取る」を基本とし、実際のバージョンはダウンロード物から読み取る**。justapk の出力 JSON の `version` やファイル名は信頼しない。XAPKなら `manifest.json` の `version_name`/`version_code`、あるいは base APK のマニフェスト（`androguard` 等）を真実とする。パッチ後は Morphe CLI の `result.json.packageVersion` とも照合する。
- 取得した最新版が `list-versions -x` の対象に無い場合は `force_latest` を明示したときだけ `--force` でパッチし、既定では手動アップロード待ちにする（§5）。
- **APKM 必須アプリも自動取得を既定とする**: `com.twitter.android` / `com.reddit.frontpage` / `com.instagram.android` など `apkFileType=APKM` のパッチ対象は、`justapk download <pkg> --no-convert` の複数ソース自動フォールバック（`apk20` / `apkpure` / `apkcombo` / `uptodown` / `apkmirror` 等）で `.xapk` / `.apkm` / `.apks` の分割バンドルを取得し、**Morphe CLI の内蔵マージへ直接渡す**（APKEditor 等での事前マージは行わない）。YouTube の XAPK を Morphe CLI がそのままパッチできることは実測済み（§2.6）。
- **分割バンドルが取れないソースは自動で次へ**: 単一 `.apk` しか返さないソースに当たった場合、`required_input_type=apkm` のアプリでは `-s <source>` を切り替えて**別ソースへ自動リトライ**し、分割バンドルが得られるまで候補を順に試す。全ソース失敗時のみビルドを `failed` にして手動アップロードを案内する。
- **取り込み検証は必須**（改ざん防止とバージョン不一致防止）:

```bash
# バンドル内の base APK を取り出す（justapk の --no-convert 出力にも同じ手順）
# APKM/XAPK: base.apk、APKS: splits/base-master.apk
unzip -p input.apkm base.apk > /tmp/base.apk
apkanalyzer manifest application-id /tmp/base.apk
apkanalyzer manifest version-code /tmp/base.apk     # 対象 versionCode と一致するか
apkanalyzer manifest version-name /tmp/base.apk
apksigner verify --print-certs /tmp/base.apk         # 開発者証明書 SHA-256 をピン留め
sha256sum input.apkm   # justapk の出力 JSON の sha256 と照合
```

`apkanalyzer`/`aapt2`（Android SDK build-tools）が無い環境では Python の `androguard==4.1.4` で `get_package()`, `get_androidversion_code()`, `get_androidversion_name()` を取得する（将来のメジャー版でモジュールパスが変わるためバージョン固定）。バンドル内の `info.json` / `manifest.json` は参考情報扱いとし、真実は base APK のマニフェストとする。

### 2.3 確認済みコマンド

```bash
# 対象バージョンの解決（patchから。ここが取得の起点）
java -jar morphe-desktop-2.4.0-all.jar list-versions \
  --patches patches-2.4.0.mpp -f com.google.android.youtube

# justapk で最新版を取得（-v は指定バージョンを取得しないので使わない）
# --no-convert 必須。出力JSONの path/size/sha256 を DB に記録するが version は信頼しない
justapk download com.google.android.youtube --no-convert \
  -o /data/originals/com.google.android.youtube/

# 実際のバージョンを XAPK の manifest.json から読み取る（真実は base APK のマニフェスト）
unzip -p /data/originals/.../com.google.android.youtube-21.47.483.xapk manifest.json | jq '.version_name, .version_code'

# 対象かどうかを照合（experimental を含めるなら -x）
java -jar morphe.jar list-versions --patches=patches.mpp -f com.google.android.youtube -x

# 特定ソース固定 / 軽く version 照会
justapk download com.google.android.youtube -s apkpure --no-convert
justapk info com.google.android.youtube -s apkpure

# Python API から呼ぶ場合（result.path / result.size / result.sha256）
# from justapk import APKDownloader
# result = APKDownloader().download(pkg, output_dir=Path(dir), version=target, source="apkpure")

# パッチ一覧 / オプション型の確認（UIカタログ生成にも使う）
java -jar morphe-desktop-2.4.0-all.jar list-patches \
  --patches patches.mpp --with-packages --with-versions --with-options

# オプションJSONの生成（初回）
java -jar morphe-desktop-2.4.0-all.jar options-create \
  -p patches.mpp -o options.json -f com.google.android.youtube

# パッチ適用（サーバーでは固定keystore、-o を明示してログの "Saved to" パースに依存しない）
java -jar morphe-desktop-2.4.0-all.jar patch \
  -p patches.mpp \
  --options-file options.json \
  --keystore /data/keys/app.keystore --keystore-<storepass> "$KS_PASS" \
  --keystore-entry-alias server --keystore-entry-<keypass> "$KEY_PASS" \
  --temporary-files-path /data/builds/$ID/scratch \
  --continue-on-error -r /data/builds/$ID/result.json \
  -o /data/builds/$ID/out.apk \
  /data/originals/<pkg>/<versionCode>.apk

# 複数バンドル（各 -p の直後にそのバンドル向けの選択を置く）
java -jar morphe-desktop-2.4.0-all.jar patch \
  -p morphe.mpp -e "Hide ads" \
  -p piko.mpp  -e "Copy media link" \
  input.apk

# 分割APKを単一APKにマージする場合（Morphe CLI内蔵マージを使えば不要）
java -jar APKEditor.jar m -i splits/ -o merged.apk
```

`--force` は運用者の明示的オーバーライド専用（互換性チェックを飛ばし、非互換パッチが黙ってスキップされる）。常用しない。

### 2.4 F-Droid リポジトリ（fdroidserver 2.4.x）

| 項目 | 確認内容 |
|---|---|
| バージョン | PyPI 最新 **2.4.5**（`Requires-Python >=3.9`、3.14対応）。設定は **`config.yml`**（`config.py` は非推奨・未サポート）。 |
| インストール | venv + `pip install fdroidserver`（実測 2.4.6）。バイナリrepoでも index署名のため JDK（`keytool`/`jarsigner`）と **`apksigner`（build-tools v30以上）が必須**（実測: 未設定だと `fdroid update` が `KeyError: 'apksigner'` で `entry.jar` 署名失敗）。Android SDK 全体はビルドしないなら不要。 |
| 初回 | `fdroid init` → `repo/`, `config.yml`(0600), repo署名鍵（`~/.local/share/fdroidserver/keystore.jks`、実体はPKCS12）。 |
| 日次 | `cp <signed.apk> repo/<applicationId>_<versionCode>.apk` → `fdroid update -c`（メタデータ雛形、初回のみ）→ **`fdroid update`**。**`fdroid publish` はソースビルド用で実行しない**。 |
| 生成物 | `index-v1.json` + 署名済み `index-v1.jar`, `index-v2.json`, `entry.json`, `entry.jar`, `diff/<ts>.json`, `icons*/`, レガシー `index.xml`/`index.jar`。 |
| 設定 | **`repo_url` は `/repo` で終わる**。例 `https://patchforge.lan/fdroid/repo`。`repo_name`, `repo_description`, `repo_keyalias`, `keystore`, `keystorepass`, `keypass`, `keydname`。パスワードは `{env: VAR}` 参照可。**`signed_binaries` という設定は存在しない**。 |
| メタデータ | `metadata/<applicationId>.yml`: `Categories`(list), `License`, `Summary`(≤80), `Description`(≤4000), `WebSite`, `SourceCode`, `AllowedAPKSigningKeys`(小文字SHA-256), `UpdateCheckMode: Static`, `ArchivePolicy`, `CurrentVersionCode`。`repo/*.apk` を走査するためローカルAPKへのパス指定は無い。`Binaries:` はビルド検証用URLなので混同しない。 |
| 署名 | `fdroid update` が表示する SHA-256指紋（64hex）をクライアント登録URLに付ける: `https://patchforge.lan/fdroid/repo?fingerprint=<64HEX>`。`GET /api/repo/status` は未キャッシュ時に repo keystore から `keytool` で指紋を算出してキャッシュし、この `?fingerprint=` 付き URL を生成する。鍵/alias/keydname変更はrepo identity変更→全クライアント再登録必要。 |
| 配信 | `repo/` を静的配信。**SPA fallback は絶対に不可**（クライアントが index.html を掴み署名検証失敗）。`HEAD`、`Content-Length`、`Last-Modified`、`ETag` を正しく返す。APKは Range(206)。MIME: `.apk`=`application/vnd.android.package-archive`, `.jar`=`application/java-archive`, `.json`=`application/json`。indexは短期キャッシュ、APKは immutable。配置は **APK→index の順**（`fdroid deploy` と同じ2段階）。 |
| 署名の壁 | パッチ済みAPKは元と署名が異なるため同一 package id のまま更新すると Android/F-Droid ともに拒否。署名コピーは patched APK では不可。緩和策は **(a) 「Change package name」系パッチで別 applicationId にする（推奨・共存可）**、(b) アンインストール（データ消失）を利用者に説明、のいずれか。v3/v3.1 鍵ローテーションは fdroidserver 未対応。 |

### 2.5 実装スタック（2026-11-29 時点の現行版）

| 層 | 選定 | 根拠・注意 |
|---|---|---|
| Backend | **FastAPI 0.165.0** + `uvicorn` | `app.frontend("/", directory="dist")` でSPA配信（0.138以降、0.141.1以上を pin）。`BackgroundTasks` はジョブキューではないので使わない。 |
| APK取得 | **`justapk` 0.1.1** (`pip install justapk`, Python 3.11+) | 6ソース自動フォールバック、ログイン不要、`-v` で versionString 指定、JSON出力。**常に `--no-convert`**。分割のマージは Morphe CLI に任せる（§2.2）。 |
| ORM | **SQLModel 0.0.50** + SQLite (WAL) | `journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`, `foreign_keys=ON`。トランザクションは短く、subprocess待ちの間は開けない。マイグレーションは Alembic（`target_metadata = SQLModel.metadata`）。 |
| Job queue | **独自DBキュー + 単一ワーカー** | Celery/RQ/Redis は過剰。`asyncio.create_subprocess_exec` + `start_new_session=True` でプロセスグループ管理、タイムアウト、キャンセルは `os.killpg()`。ログはファイル + 進捗は2秒ごとにDB更新。再起動時は `running` を `failed (interrupted)` に回収。代替は Huey `SqliteHuey`（`-w 1`）。 |
| Scheduler | ワーカー内のループ or APScheduler 3.11 | APScheduler 4 はαのみ。cron用途なら3.11で十分。 |
| Frontend | **Vite 8 + React 19 + TypeScript 7 + Tailwind v4.3 + shadcn CLI 4.23** | `npx shadcn@latest init -t vite`。**2026-07以降 shadcn の既定プリミティブは Base UI**。`asChild` は `render` に変更。`cn` は `lib/utils.ts` から `cn` パッケージへ移動。`index.css` は `@import "tailwindcss"; @import "tw-animate-css"; @import "shadcn/tailwind.css";`。既存知識が Radix ベースなら `init -b radix` を明示。ダークモードは Vite 用 ThemeProvider（localStorage `vite-ui-theme`）。React Router 8 は Node ≥22.22（Node 24 でOK）。 |
| Proxy | **Caddy 2** | `tls internal` のみ（**認証なし・LAN限定**）、`/repo/*` は公開。Quic/H2でHEAD/Rangeも問題なし。 |
| Container | 任意（ローカル環境はDocker未インストール） | `python:3.14-slim` + JDK 21（MorpheはJRE 21で可、fdroidserverはJDK必要）、フロントは `node:24-alpine` マルチステージ、fdroidは `registry.gitlab.com/fdroid/docker-executable-fdroidserver:latest` を**1ショット**で実行。Compose secrets で鍵/パスワードを渡す。 |

> shadcn の `style` と `baseColor` は init 後イミュータブル。初期値は preset 依存なので、生成結果を確認してからコンポーネントを追加する。


### 2.6 実地検証結果（2026-11-29、本環境で実行）

仕様確定のため、一時領域に各ツールを入れて実際に動かした。

| 検証項目 | 結果 |
|---|---|
| `pip install justapk` / `justapk --version` | **0.1.1**、CLIは `download/search/info/convert/sources`。`download` のオプションは `-s {apk20,fdroid,apkpure,apkmirror,uptodown,apkcombo}`, `-o`, `-v/--app-version`, `--no-convert`。 |
| `justapk info com.google.android.youtube` | JSON 正常。`{"package","name","version":"v21.47.483","source":"apk20","size":152043520}`。`-s apkpure` では `"version":"21.47.483"`（先頭の `v` なし）。 |
| `justapk download ... -v 21.30.216 --no-convert` | **指定 version は反映されず最新版を取得**。保存文件名は `...-21.30.216.xapk` だが `manifest.json` は `version_name=21.47.483`, `version_code=1561317016`。サイズ 151MB。 |
| justapk のソース実装 | `apk20.py` は `version` 引数を無視して app page の最新 code を使用。`apkpure.py` は `ver = version or detail.version_name` を**ファイル名にだけ**使用。`fdroid.py` のみ `version` に一致する package を探す。 |
| `DownloadResult` の実フィールド | `path: Path`, `package`, `version`, `source`, `size`, `sha256` → `to_dict()` で JSON化。`APKDownloader(auto_convert_xapk=False)` で CLI の `--no-convert` と等価。フォールバック時は stderr に `Trying <source>...` を出す（ログに使える）。 |
| Morphe CLI `list-versions` | **`-p` は不可**。`--patches=patches.mpp`（スペース区切りも可）が必要。 `-f com.google.android.youtube` で stable 5件、`-x` で experimental 含む8件（先頭 `21.47.483 (128 patches)`）。 |
| **justapk の XAPK を Morphe CLI に直接渡す** | **成功**。`java -jar morphe.jar patch --patches=patches.mpp --unsigned --continue-on-error -o out.apk -r result.json <xapk>` → `result.json.success=true`, `appliedPatches` 多数, 所要 **14秒**, 出力 140MB。`packageVersion=21.47.483`（= XAPK の実バージョン）。**`--no-convert` と Morphe の内蔵マージで十分、APKEditor 不要**。 |
| fdroidserver | `pip install fdroidserver` → **2.4.6**。`fdroid init --no-prompt` は Android SDK 無しでも警告付きで成功（`config.yml` 0600 + `keystore.p12` + `repo/`）。`fdroid update -c` / `fdroid update` は index を生成するが、**`apksigner` が無いと `entry.jar` の署名で `KeyError: 'apksigner'` となり不完全**。→ **apksigner (Android build-tools v30+) が必須**。 |
| `options-create` の実構造 | `--patches=patches.mpp -o options.json -f com.google.android.youtube` で生成。**トップレベルは配列**で、要素は `{"meta":{"created_at","updated_at","source":"patches.mpp","sha256":"880d…"},"patches":{...}}`。YouTube で 134 patch。`Hide ads` 等は `enabled:true`、`Clone app` / `Spoof signature` / `Disable Play Store updates` 等は `enabled:false`（= `patches-list.json` の `default` に従う）。 |
| `options-create` のマージ | `Hide ads` を手動で `enabled:false` にしてから同じコマンドを再実行 → **`enabled:false` が保持**され、patch数も134のまま（再生成で上書きされない）。→ **「デフォルト選択を初期状態に、ユーザーが外したものは維持、バンドル更新で増えたものはデフォルトで追加」が CLI 標準挙動で実現できる**。 |
| shadcn/ui 初期化 | `npm create vite@latest -- --template react-ts` + `npm i tailwindcss @tailwindcss/vite @types/node` + `src/index.css` に `@import "tailwindcss";` + vite alias + tsconfig paths を**先に**設定してから `npx shadcn@latest init -b base -p nova -y` で非対話完了。生成物: `components.json` の `style="base-nova"`, `tailwind.config=""`, `aliases.utils="@/lib/utils"`。`src/lib/utils.ts` は `export { cn } from "cn"`。`index.css` は `@import "tailwindcss"; @import "tw-animate-css"; @import "shadcn/tailwind.css"; @import "@fontsource-variable/geist";`。依存: `@base-ui/react`, `cn`, `lucide-react`, `shadcn`, `tailwindcss@4.3.5`, `tw-animate-css`, React 19.3, Vite 8.4, TypeScript 7.0。**Tailwind/alias 未設定だと init が失敗する**（§7の手順どおり）。 |

---

## 3. 全体アーキテクチャ

```
              LANクライアント
             /            \
  管理UI(https)         F-Droidアプリ
       |                    |
   [Caddy 2] ── /repo/* ─────┘ (認証なし・静的)
       |  /api/*, / (管理UIも認証なし・LAN限定)
       v
┌──────────────────────────────────────────────┐
│ FastAPI (api process)                        │
│ - app.frontend() で dist/ を配信             │
│ - バリデーション / ジョブ投入 (202) / 認証なし│
│ - SQLite (SQLModel, WAL) 読み書き            │
└──────────────────┬───────────────────────────┘
                   │ DBキュー (jobs/builds)
       ┌───────────▼────────────────┐
       │ Scheduler / Worker         │
       │ 0. 監視中アプリを巡回(6h)  │
       │    → 差分 detection    │
       │ 1. resolve target version  │
       │ 2. acquire + verify        │
       │ 3. patch (Java 21)         │
       │ 4. fdroid update (1-shot)  │
       └──┬─────────┬──────────┬────┘
          │         │          │
  ┌───────▼──┐ ┌────▼────┐ ┌───▼────────────┐
  │ Acquire  │ │ Patcher │ │ Publisher      │
  │ justapk  │ │ Morphe  │ │ fdroidserver   │
  │ (+手動)  │ │ CLI     │ │ (index-v1/v2)  │
  │ --no-conv│ │ -p/-e/… │ │                │
  └──────────┘ └─────────┘ └────────────────┘
          │         │          │
       ┌──▼─────────▼──────────▼────┐
       │ data/ (SQLite, originals,  │
       │ builds, fdroid/repo, keys) │
       └────────────────────────────┘
```

- ビルド直列化はキュー1本で担保する（Java プロセスは高メモリなので同時1つが安全）。
- **Scheduler は WebUI で `enabled=true` のアプリだけを巡回**し、`auto_patch` / `auto_apply` が有効なプロファイルに差分があれば自動でビルドを投入する。指定外のアプリは監視しない。
- 差分が無い場合は再ビルドしない（§5 Dedupe）。
- fdroidserver はデーモンにせず、Publisher が `fdroid update` を1ショット実行する。
- 進捗は `/api/builds/{id}` ポーリング、ログは `/api/builds/{id}/logs?offset=` で末尾取得（SSEは任意）。

---

## 4. データモデル（SQLite / SQLModel）

| テーブル | 主なカラム | 備考 |
|---|---|---|
| `patch_source` | id, name, kind, repo_url, manifest_url, channel(`stable`/`dev`), enabled, last_version, last_checked_at, pinned_pubkey, **check_interval_minutes** | **有効なソースだけ**をビルドに使う。TOFUで公開鍵/指紋をピン留め。既定のチェック間隔は6h（ソース単位で上書き可） |
| `patch_bundle` | id, source_id, version, mpp_path, sha256, created_at | `download_url`（スキームレスならhttps付与）から取得・キャッシュ。`.asc` があれば検証 |
| `patch_catalog` | id, bundle_id, package_name, patch_name, description, app_display_name, category, default_enabled, options_json, compatible_versions, apk_file_type | `patches-list.json` から取り込み。UIのパッチ選択リスト。`description`/`app_display_name` は後付けカラム（`init_db()` が既存DBへ `ALTER TABLE` する） |
| `app` | id, package_name, display_name, **enabled**, required_input_type, acquisition_source(`justapk`/`manual`), supported_versions_json, pinned_cert_sha256, version_policy(`latest_supported`/`force_latest`), **auto_patch** | `supported_versions_json` は `list-versions -x` の結果をキャッシュ。**既定は latest_supported**（justapk の最新版がサポート対象ならそのまま使う）。取得は justapk `--no-convert`。**`enabled=true` のアプリだけが定期監視対象**。登録時に既定 `Profile`（`Default`）を1件自動作成し、API の `default_profile_id` で返す（UI はそのままパッチ選択・ビルドへ遷移できる） |
| `original_apk` | id, app_id, version_code, version_name, path, ext, source, source_url, sha256, cert_sha256, verified_at | **実際の** versionCode/versionName を base APK から読み取って保存。justapk の `version` やファイル名は記録しない。同一(key)は再利用 |
| `profile` | id, app_id, name, **enabled_sources_json**, **options_path**, acknowledged_multi_source, force, output_package_id, **auto_apply** | `enabled_sources_json` に有効な複数ソースID（エキスパートモードの複数選択）。`options_path` が `options-create` 形式のJSON（バンドルごとの配列）で、**デフォルト選択 + ユーザーの上書きの唯一の真実**。`acknowledged_multi_source` は競合警告を承認したフラグ。**`output_package_id` は元と別IDを既定**。`auto_apply=true` だけ自動適用 |
| `build` | id, profile_id, **trigger**(`manual`/`scheduled`), status, upstream_version_code, bundle_versions_json, input_sha256, output_sha256, pid, exit_code, started_at, finished_at, error | 状態: `queued/running/fetching/patching/resigning/publishing/published/failed/canceled`。`pid` はキャンセル用。**`trigger=scheduled` で自動適用分を識別** |
| `build_log` | id, build_id, step, level, message, created_at | DBに要約、全文は `data/builds/<id>/log.txt` |
| `artifact` | id, build_id, apk_path, version_name, version_code, signer_sha256, size, published | 公開済み成果物 |
| `setting` | key, value_json | repo名/base URL/fingerprint/スケジュール etc.（認証情報は保持しない） |

### 重要な設計点
- `profile.enabled_sources_json` に使用する `patch_source` ID 配列を保持し、**全ソースを `-p` で同時に渡す**（Morphe エキスパートモードの複数バンドル選択と同じ）。
- パッチ選択は `options_path` の JSON に保存する。配列の各要素が `meta.source` でバンドルを識別するため、**UI ではバンドル別タブ**で表示できる（エキスパートモードと同じ表示）。同名パッチが複数バンドルにあっても `meta.source` で区別される。
- 複数バンドル選択時は Morphe Manager と同じく「競合の可能性」警告を出し、ユーザーが承認（`acknowledged_multi_source=true`）してから保存する。
- 署名鍵・repo秘密は DB に置かず Compose secrets / `data/keys/` に置く（§10）。

---

## 5. ビルドパイプライン

1. **Trigger**: 手動、または Scheduler が `enabled=true` のアプリを巡回（既定6h）。`auto_patch` / `auto_apply` が両方trueのプロファイルのみ自動キュー投入
2. **Resolve bundles**: 有効ソースの `patches-bundle.json` を取得し version 比較。更新があれば `.mpp` を取得して SHA-256（+`.asc`）を検証・記録し、`patches-list.json` を再取り込み
3. **Merge options（新着パッチの自動適用）**: 全有効バンドルを `-p` で渡して `options-create -o <profile.options_path>` を**再実行**する。CLI のマージ挙動により、ユーザーが `enabled:false` にしたパッチは維持され、**バンドル更新で増えたパッチは `patches-list.json` の `default` に従って `enabled:true` で追加**される（削除されたパッチは消える）。つまり「当てないパッチを選んでおき、増えたやつは当てる」が標準動作になる（§2.6で実測）
4. **Resolve supported versions**: `list-versions --patches=<mpp> -f <pkg> -x` で対象version一覧を取得し `app.supported_versions_json` を更新（`-p` は不可）。**パッチ更新で一覧が変わった場合も再ビルド対象**
5. **Dedupe**: `(app, 実際の upstream versionCode, bundle versions, profile_hash)` が published ならスキップ。**差分が無い場合は何もしない（再公開しない）**。差分は (a) バンドルversion変更、(b) 対象version変更、(c) プロファイル内容変更 のいずれか
6. **Acquire**: `acquisition_source=justapk` なら `justapk download <pkg> --no-convert` で**最新版**を取得し、出力JSONの `sha256` を記録。**APKM を要求するアプリ（X / Reddit / Instagram 等）も同じ自動経路**で、分割バンドル（`.xapk` / `.apkm` / `.apks`）はそのまま Morphe CLI に渡す（事前マージしない）。取得物が単一 `.apk` で `required_input_type=apkm` を満たさない場合は、**別ソースへ `-s` を切り替えて自動リトライ**する。**base APK（または XAPK の `manifest.json`）から実際の versionCode/versionName を読み取り**、package・証明書SHA-256とともに検証（§2.2）。取得versionが `supported_versions_json` に無い場合は `force_latest` のときだけ `--force`、既定は対象外としてビルドを止める（手動アップロードは任意の救済）。justapk の `-v` は使わない（§2.6）
7. **Patch**: 有効ソース・選択パッチのみでCLI引数を生成して実行（§6）。タイムアウト・.process groupキャンセル・ログストリーミング
8. **Resign (`RESIGNING`)**: patch 後・verify 前に、固定keystoreで `apksigner sign --v1-signing-enabled true --v2-signing-enabled true --v3-signing-enabled true` を実行し v1+v2+v3 で再署名する。Morphe CLI 2.4.0 は v2 のみで署名するため、`minSdkVersion < 24` の APK は v1 署名が無く `apksigner verify` が `Missing META-INF/MANIFEST.MF` で失敗する
9. **Verify**: `result.json` の失敗パッチ数、出力APKの存在、`apksigner verify --print-certs` を確認（再署名済みの v1+v2+v3 を検証）
10. **Publish**: `data/fdroid/repo/<output_package_id>_<versionCode>.apk` へ配置し `metadata/<id>.yml`（`AllowedAPKSigningKeys` に出力署名のSHA-256、`UpdateCheckMode: Static`）を生成 → `fdroid update`（初回のみ `fdroid update -c`）。**配置順は APK→index**。`fdroid publish` はしない
11. **Record**: `published` にして成果物・ハッシュ・署名指紋を保存

失敗時は失敗stepを `build` と `build_log` に残し、後続を実行しない。

**自動適用時の安全装置**

- 検証失敗・パッチ失敗・index生成失敗の場合は **そのビルドを公開せず、直前の `published` 成果物を repo に残す**（自動で壊れたAPKに差し替えない）。
- 失敗は Dashboard に表示し、再試行は手動または次回定期で行う。
- 自動ビルドは複数アプリあってもキューで1つずつ直列実行する（§3）。
- 自動適用で公開された成果物は `trigger=scheduled` で履歴に残し、手動ビルドと区別する。

---

## 6. CLI 引数の組み立てルール（厳守）

```
java -jar <morphe.jar> patch \
  -p <source A の mpp> -p <source B の mpp> \
  --options-file <profile.options_path> \
  --keystore ... --keystore-entry-alias ... \
  --temporary-files-path <job scratch> \
  --continue-on-error -r <result.json> \
  -o <out.apk> \
  <input.apk|.apk|.apkm>
```

- **パッチの有効/無効は `--options-file` だけで表現する**。`-e/-d/-O/--ei/--di/--exclusive` は使わない（CLIフラグは options-file より優先され、上書きしてしまうため）。
- `options.json` はバンドルごとの配列で、`meta.source` が `-p` のどのバンドルに対応するかを示す。UI のソース別タブと1対1（エキスパートモードと同じ）。
- デフォルト選択は `patches-list.json` の `default` に従い `options-create` が初期化する。ユーザーが外したパッチは `enabled:false` として保存され、再実行・バンドル更新後も維持される（§2.6実測）。
- **バンドル更新で増えたパッチは `options-create` のマージで既定 `enabled:true` として追加され、自動で当たる**。削除されたパッチは自動で消える。
- `--force` は `version_policy=force_latest` のときだけON（常用禁止）。
- オプション値は `patches-list.json` の `type` に合わせ options.json の `options` に保存する。CLI `-O` の型変換は避ける。
- `-o` を必ず明示し、ログの `Saved to` パースに依存しない。
-出力APK署名は常にサーバー固定keystore（pikoの `--unsigned` は使わない）。
- `MORPHE_DATA_DIR` を設定し、JARの置き場所に `morphe-data/` が作られないようにする。

---

## 7. WebUI（React + Vite + TypeScript + shadcn/ui）

| 画面 | 主な操作 |
|---|---|
| Dashboard | 直近ビルド状態、**次回自動チェック時刻**、失敗件数、自動適用の履歴（`trigger=scheduled`）、**repo URL + fingerprint**（クライアント登録用） |
| Patch Sources | GitHub/GitLab/manifest URL で追加、stable/dev切替、**有効/無効トグル**、接続テスト。TOFU鍵ピン表示 |
| Apps | パッケージID、入力種別、取得手段、**対象version**（解決結果を表示・上書き可）、証明書ピン、**有効/無効（=定期監視対象）**、**自動パッチ ON/OFF** |
| Patches | **エキスパートモード相当**: 有効ソースを複数選択（チェック）、競合警告を承認、**ソース別タブ**でパッチ一覧を表示。**最初は `default` に従った選択状態（主要パッチはON、特殊パッチはOFF）**で、そこから外したり選び直したりできる。オプション値編集、プロファイル保存（**自動適用 ON/OFF** 付き） |
| Builds | 履歴テーブル、ログビューア、キャンセル/再実行、成果物ダウンロード |
| Repo Settings | repo名/説明/base URL、署名鍵状態、`fdroid update` 手動実行、fingerprint再取得 |
| Settings | **既定チェック間隔**、ディスク使用量、`justapk sources` / `justapk info` の疎通テスト（認証設定は無い） |

実装メモ:
- **実地検証済みの非対話手順**（§2.6）:
  ```bash
  npm create vite@latest . -- --template react-ts
  npm install tailwindcss @tailwindcss/vite @types/node
  # src/index.css を '@import "tailwindcss";' にする
  # vite.config.ts に react(), tailwindcss() と '@' -> ./src alias
  # tsconfig.json / tsconfig.app.json に baseUrl:"." と paths:{"@/*":["./src/*"]}
  npx shadcn@latest init -b base -p nova -y     # 非対話。Base UI + Nova preset
  npx shadcn@latest add table tabs switch checkbox dialog card sonner
  ```
  Tailwind/alias を先に設定しないと `init` が「No Tailwind CSS configuration found」「Could not find valid path aliases」で失敗する。**`-b`/`-p` を付けないと対話プロンプトで止まる**ので必ず明示する。
- プロファイル新規作成時に `options-create` を実行して「デフォルト選択」を初期化し、UI はその状態を表示する。ユーザーがパッチを外すと該当要素の `enabled` を `false` に更新するだけ（再生成ではない）。バンドル更新時は §5-3 のマージを実行する。
- 生成される `components.json`: `style:"base-nova"`, `tailwind.config:""`, `aliases.utils:"@/lib/utils"`。`src/lib/utils.ts` は `export { cn } from "cn"`。
- 使用コンポーネント: `Table`, `Tabs`, `Switch`, `Checkbox`, `Dialog`, `Form`, `Badge`, `Card`, `Sonner`。ダークモード対応。
- Base UI 既定では `asChild` ではなく `render` を使う（§2.5）。

---

## 8. API 一覧（FastAPI）

| Method | Path | 用途 |
|---|---|---|
| GET/POST | `/api/sources` | パッチソース一覧 / 追加（URL 正規化） |
| GET/PATCH/DELETE | `/api/sources/{id}` | 取得・有効切替/channel 変更・削除 |
| POST | `/api/sources/{id}/refresh` | manifest 再取得・カタログ更新 |
| GET/POST | `/api/apps` | アプリ一覧 / 追加（`display_name`・`supported_versions`・`required_input_type` はカタログから自動補完）。追加時に既定プロファイル（`Default`, `auto_apply=true`, `options.json` 初期化）を自動作成し `default_profile_id` を返す |
| POST | `/api/apps/{id}/ensure-profile` | 既定プロファイルの冪等保証（無ければ作成、あれば返す） |
| GET | `/api/apps/catalog?source_id=&include_registered=` | 有効ソースの最新バンドルから登録候補を集約（`package_name`/`display_name`/`required_input_type`/`patch_count`/`sources`/`supported_versions`/`registered`/`app_id`） |
| GET/PATCH/DELETE | `/api/apps/{id}` | アプリ取得・更新・削除 |
| POST | `/api/apps/{id}/resolve-versions` | `list-versions -x` の解決結果 |
| POST | `/api/apps/{id}/verify-cert` | 保存済み原本の証明書を `pinned_cert_sha256` に固定 |
| GET | `/api/patches?source_id=&package=` | カタログ照会（ソース別グループ。既定で有効ソースのみ、`include_disabled=true` で含む。`package` 指定時は Universal(`*`) も既定で含み、`include_universal=false` で除外） |
| GET | `/api/patches/packages` | カタログ内のパッケージ一覧 |
| GET/POST | `/api/profiles` | プロファイル管理（複数ソースは ack 必須） |
| GET/PATCH/DELETE | `/api/profiles/{id}` | |
| GET/PUT | `/api/profiles/{id}/options` | `options.json`（配列）の取得・保存 |
| POST | `/api/profiles/{id}/options/reset` | `options-create` のマージ再実行 |
| POST | `/api/builds` | ビルド投入 → `202 {build_id}` |
| GET | `/api/builds` | 履歴（`status` / `profile_id` / `trigger` / `limit` / `offset`） |
| GET | `/api/builds/{id}` | 詳細（`{build, logs, artifacts}`） |
| GET | `/api/builds/{id}/logs?offset=&limit=&source=` | ログ末尾取得（DB / `log.txt`） |
| POST | `/api/builds/{id}/retry`, `/api/builds/{id}/cancel` | 再実行 / キャンセル（`killpg`） |
| GET/HEAD | `/api/builds/{id}/artifact` | 成果物ダウンロード（HEAD/Range 対応） |
| GET/POST | `/api/originals` | 手動 APK/APKM アップロード（任意フォールバック）/ 一覧 |
| GET | `/api/originals/{id}` | 原本 1 件 |
| GET | `/api/repo/status` / `POST /api/repo/update` | repo 状態 / 手動更新（`fdroid update` 1ショット） |
| GET | `/api/repo/settings` | repo 設定の実効値・サービス有無・秘密フラグ |
| GET | `/api/scheduler/status` / `POST /api/scheduler/run` | 次回チェック・監視数・最終結果 / 今すぐ実行 |
| GET | `/api/scheduler/heartbeat` | worker ハートビート（任意の運用確認） |
| GET/PATCH | `/api/settings` | 設定（許可キーのみ、未知キーは 422） |
| GET | `/api/settings/schema` | 編集可能キーの一覧 |
| POST | `/api/settings/justapk-test` | `justapk --version` の疎通確認 |
| GET | `/api/health` | 死活・DB 疎通 |
| GET/HEAD | `/repo/{path:path}` | F-Droid repo 静的配信（Caddy 経由・SPA fallback 禁止） |

すべて**認証なし**（LAN 内専用）。未定義の `/api/*` は 404 を返し、SPA へフォールバックしない。

---

## 9. ディレクトリ構成（予定）

```
morphe-server/
├── docs/SPEC.md
├── backend/
│   ├── app/
│   │   ├── main.py               # FastAPI + app.frontend() + routers
│   │   ├── api/                  # routers
│   │   ├── core/                 # config(pydantic-settings), security, db(WAL)
│   │   ├── models/               # SQLModel
│   │   ├── services/
│   │   │   ├── sources.py        # patches-bundle.json / patches-list.json / list-versions
│   │   │   ├── acquisition.py    # justapk adapter(--no-convert) + manual + 検証
│   │   │   ├── patcher.py        # 引数生成 + subprocess 実行 + result.json
│   │   │   ├── publisher.py      # fdroid update (1-shot)
│   │   │   └── scheduler.py      # 定期チェック
│   │   └── worker/
│   │       ├── main.py           # DBキューを concurrency=1 で消費
│   │       └── healthcheck.py    # ハートビート確認
│   ├── pyproject.toml            # [tool.fastapi] entrypoint = "app.main:app"
│   ├── uv.lock
│   └── tests/
├── frontend/
│   ├── index.html
│   ├── components.json
│   ├── vite.config.ts / tsconfig*.json
│   ├── package.json
│   └── src/
│       ├── main.tsx / App.tsx / index.css
│       ├── components/ui/        # shadcn生成
│       ├── components/theme-provider.tsx
│       ├── lib/api.ts / lib/utils.ts
│       └── pages/
├── data/                         # Git管理外・バックアップ対象
│   ├── app.db (+ -wal/-shm)
│   ├── originals/<pkg>/<versionCode>.<ext>
│   ├── bundles/<source>/<version>.mpp
│   ├── builds/<id>/{in,out,scratch,result.json,log.txt}
│   ├── fdroid/
│   │   ├── config.yml            # 0600、{env: ...} で秘密参照
│   │   ├── metadata/<applicationId>.yml
│   │   └── repo/                 # 静的配信ルート
│   └── keys/                     # app.keystore / repo鍵（webroot外）
├── bin/                          # morphe-desktop-*-all.jar, APKEditor.jar
├── Caddyfile
├── docker-compose.yml            # 任意（ローカルは Docker 不要）
└── README.md
```

---

## 10. セキュリティ / 運用

- **LAN限定 + TLS・認証なし**: Caddy で `patchforge.lan { tls internal ... }`。管理UI（`/` と `/api/*`）も F-Droid クライアントが使う `/repo/*` も**認証なし**で公開する（LAN 内専用の割り切り）。内部CAルートはクライアント端末に配布（`caddy trust` はコンテナ内だけ）。APIポートは `127.0.0.1:8000` のみ公開し、`--proxy-headers --forwarded-allow-ips=<Caddy IP>`。**LAN 外へは公開しない**。
- **認証機能は持たない**: ログイン・cookie セッション（`SessionMiddleware`）・Argon2id パスワード管理・レート制限・CSRF（`X-Requested-With`）は実装しない。認証エンドポイント（ログイン/ログアウト/me）は持たない。信頼境界はネットワークそのもので、`/api/*` を操作できるのは LAN 内の利用者全員とみなす。鍵ファイル（`data/keys/` 0700、keystore/`config.yml` 0600）の保護は維持する。
- **署名鍵の自動生成**: API 起動時（`lifespan`）に `app.services.patcher.ensure_app_keystore` を `bridge` 経由で best-effort 呼び出し、`data/keys/app.keystore` が無ければ生成する（`keytool` 不在・サービス未接続時はログのみで起動継続）。
- **署名鍵**: `data/keys/` を 0600 / 実行ユーザー所有。`data/fdroid/config.yml` も 0600 で webroot外。Compose secrets で `/run/secrets/*` にマウントし `pydantic-settings(secrets_dir="/run/secrets")` + `SecretStr` で読む。WebUIには指紋と設定済みフラグだけ返す。**鍵を失うと更新installが不可能になるため、暗号化してバックアップ**。
- **信頼境界**: 外部から取得したAPKは必ず package/versionCode/証明書SHA-256 を検証してからパッチに渡す（§2.2）。APKPure/APKMirrorは改ざんリスクがある前提。
- **出力のブランド**: "Morphe" 名称/ロゴを使わない（§2.1）。アプリ名は `<AppName> (Piko)` / `<AppName> (Community)` 等。
- **ライセンス**: `matlink/gplaycli` は AGPLv3 なので本サーバーに組み込まない（§2.2）。Morphe/Pikoパッチは GPLv3（Morpheは§7条件付き）。
- **再現性**: `bundle versions + input sha256 + 実際の upstream version + options_json + CLI jar version + keystore指紋` を保存し、同一なら再ビルドしない。
- **バックアップ**: `data/fdroid/repo/`, `data/fdroid/config.yml`, `data/keys/`, `data/app.db` を対象にする（keysは暗号化）。
- **FDroid配信の落とし穴**: SPA fallback禁止、HEAD/ETag/Content-Length維持、indexは短期キャッシュ、APK→indexの順で更新、index-v2公開後はv1-onlyに戻さない（クライアントのダウングレード保護）。

---

## 11. 実装フェーズ

| Phase | 内容 | 完了条件 |
|---|---|---|
| P0 | YouTube 1アプリで手動CLI検証: `list-versions` → `justapk download --no-convert` → 検証 → パッチ → 署名 → `fdroid init/update` → 静的配信 → F-Droidクライアントで登録 | 実機でinstall成功 |
| P1 | Backend: DB、ソース取り込み、対象version解決、DBキュー+Worker、API | `/api/builds` が動く |
| P2 | WebUI: ソース/アプリ/プロファイル/ビルド画面（shadcn） | UIからビルド投入可 |
| P3 | 自動化: 定期チェック、更新検知、自動パッチ適用、失敗通知 | **パッチが更新されたアプリが、手動操作なしで再ビルド→repo公開まで完了する** |
| P4 | 運用強化: Caddy TLS（認証なし）、バックアップ、APKM 自動取得/手動アップロード救済、複数アプリ | LAN運用可能 |

---

## 12. 出典（調査元 URL）

- Morphe Patches: https://github.com/MorpheApp/morphe-patches
- Morphe CLI / documentation: https://github.com/MorpheApp/morphe-desktop/blob/main/docs/documentation.md
- Morphe ドキュメント: https://github.com/MorpheApp/morphe-documentation
- Piko: https://github.com/crimera/piko
- patches-bundle.json: https://raw.githubusercontent.com/MorpheApp/morphe-patches/main/patches-bundle.json
- patches-list.json: `https://raw.githubusercontent.com/<owner>/<repo>/main/patches-list.json`
- Jman Patch Bundle Registry: https://patch-bundles.jmancentral.com
- APK取得（主経路）: https://pypi.org/project/justapk/ , https://github.com/TheQmaks/justapk
- APK取得（任意代替・参考）: https://github.com/EFForg/apkeep , https://github.com/vichhka-git/gplay-cli , https://github.com/matlink/gplaycli , https://github.com/monsivamon/twitter-apk
- APKMirror取得の実例: https://github.com/monsivamon/twitter-apk
- fdroidserver: https://f-droid.org/en/docs/Installing_the_Server_and_Repo_Tools/ , https://gitlab.com/fdroid/fdroidserver/-/raw/master/examples/config.yml , https://f-droid.org/en/docs/Build_Metadata_Reference/ , https://f-droid.org/en/docs/Signing_Process/
- FastAPI: https://fastapi.tiangolo.com/tutorial/frontend/ , https://fastapi.tiangolo.com/tutorial/bigger-applications/
- shadcn/ui: https://ui.shadcn.com/docs/installation/vite , https://ui.shadcn.com/docs/cli , https://ui.shadcn.com/docs/changelog/2026-07-base-ui-default , https://ui.shadcn.com/docs/changelog/2026-09-cn
- Caddy: https://caddyserver.com/docs/caddyfile/directives/tls , https://caddyserver.com/docs/caddyfile/directives/reverse_proxy

---

## 13. 未確定事項 / 運用判断待ち

1. ~~justapk が返すファイル形式と piko の要求（APKM）の整合性~~ → **解決済み**: YouTube の XAPK を Morphe CLI が直接パッチできることを実測確認（§2.6）。APKM を明示要求するパッチを持つ X/Instagram/Reddit は、対象アプリで個別に同じ検証をする必要がある。
2. ~~APKM の自動取得をどこまでやるか~~ → **方針確定**: APKM 必須アプリ（X / Reddit / Instagram 等）も justapk `--no-convert` による自動取得を既定とする。複数ソース自動フォールバックで分割バンドルを取得し、単一 `.apk` しか返らないソースは別ソースへ自動リトライ、分割バンドルは Morphe CLI の内蔵マージに直接渡す。手動アップロードは全ソース障害・対象version不一致時の**任意フォールバック**。残るリスクは APKMirror の Cloudflare 制約のみで、その場合も他ソースを先に試す。
3. **package id の扱い**: 別ID（推奨）にするか、同一IDで署名不一致を利用者に説明するか。プロファイルの `output_package_id` 既定値をどのpatchで実現するか（「Change package name」系patchの有無を対象バージョンで確認）。
4. ~~experimental version を追うか~~ → **解決済み**: `list-versions -x` に含まれるversionは experimental フラグに関わらずパッチ可能（実測 21.47.483 で128パッチ成功）。`version_policy=latest_supported` を既定とする。
5. **experimental と stable の両方を同じrepoに置くか**（同名アプリの競合を避けるため applicationId を分ける案）。
6. Docker を使うか（現状ローカルにDocker無し。P0はベアメタルで進められる）。
7. **`apksigner` の導入方法**（実測で `fdroid update` の署名に必須。Android build-tools を入れるか、fdroidserver 公式Dockerイメージを使うか）。
8. **パッチ名が変更（rename）されたときの除外の扱い**。除外はパッチ名ベースなので、rename されたパッチは「増えたパッチ」として既定で当たってしまう。Morphe アプリと同じ挙動として許容するか、名前の変更履歴を追うかを決める。
