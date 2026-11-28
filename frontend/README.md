# PatchForge Frontend

PatchForge の管理 WebUI。Vite + React + TypeScript + Tailwind CSS v4 + shadcn/ui (Base UI / Nova) で構成しています。

## セットアップ

```bash
npm install
npm run dev
```

開発サーバーは `http://127.0.0.1:5173`。`/api` と `/repo/*` は `http://127.0.0.1:8000` にプロキシされます。

## ビルド

```bash
npx tsc --noEmit
npm run build
```

成果物は `dist/` に出力されます。FastAPI の `app.frontend("/", directory="dist")` から配信する前提です。

## 主な構成

```
src/
├── App.tsx                 ルーティング
├── main.tsx                ThemeProvider / BrowserRouter / Toaster
├── components/
│   ├── app-shell.tsx       サイドバー + レスポンシブシェル
│   ├── theme-provider.tsx  next-themes, localStorage `vite-ui-theme`
│   ├── status-badge.tsx    ビルド状態 / トリガーバッジ
│   └── ui/                 shadcn/ui 生成コンポーネント
├── lib/
│   ├── api.ts              API クライアント
│   ├── format.ts           日時 / バイト / バージョン表示
│   └── types.ts            画面で使う API 型
└── pages/
    ├── dashboard.tsx
    ├── sources.tsx
    ├── apps.tsx
    ├── patches.tsx         エキスパートモード（ソース別タブ）
    ├── builds.tsx          履歴 + ログポーリング
    ├── repo-settings.tsx
    └── settings.tsx
```

## API

- すべての API 呼び出しに `X-Requested-With: XMLHttpRequest` を付与します。
- 認証 UI / 認証ガードは持たず、起動直後から Dashboard を表示します。
- リポジトリ設定画面のパスは、F-Droid の静的配信 `/repo/*` と衝突しないよう `/repository` です。

## 画面

1. **Dashboard** — 直近ビルド、次回チェック、失敗数、自動適用履歴、repo URL + fingerprint。
2. **Patch Sources** — GitHub / GitLab / Codeberg / manifest URL 登録、stable/dev、有効化、TOFU 鍵、リフレッシュ。
3. **Apps** — パッケージ、入力形式、取得手段、対象バージョン、証明書ピン、監視 / 自動パッチ、APK アップロード。
4. **Patches** — 複数ソース選択、競合警告、ソース別タブ、検索 / カテゴリ、パッチ ON/OFF、オプション編集、保存、即時ビルド。
5. **Builds** — 履歴、詳細ログ（2 秒ポーリング）、キャンセル / 再実行、成果物取得。
6. **Repo Settings** — repo 名 / 説明 / URL、署名鍵状態、`fdroid update`、fingerprint。
7. **Settings** — 既定チェック間隔、ディスク使用量、acquisition（justapk）疎通状態。
