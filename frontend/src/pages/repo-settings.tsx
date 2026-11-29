import {
  ExternalLinkIcon,
  FileJsonIcon,
  FolderSyncIcon,
  KeyRoundIcon,
  Loader2Icon,
  RefreshCwIcon,
  SaveIcon,
  ServerIcon,
  ShieldCheckIcon,
} from "lucide-react"
import { useEffect, useState } from "react"
import { QRCodeSVG } from "qrcode.react"
import { toast } from "sonner"

import { CopyButton } from "@/components/copy-button"
import { PageHeader } from "@/components/page-header"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Separator } from "@/components/ui/separator"
import { Textarea } from "@/components/ui/textarea"
import { api, ApiError } from "@/lib/api"
import { fmtDate, fmtRelative, isLocalhostUrl, shortHash } from "@/lib/format"
import type { RepoStatus, SettingsData } from "@/lib/types"

export function RepoSettingsPage() {
  const [repo, setRepo] = useState<RepoStatus | null>(null)
  const [settings, setSettings] = useState<SettingsData>({})
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)
  const [updating, setUpdating] = useState(false)
  const [updateLog, setUpdateLog] = useState<string | null>(null)
  const [configChanged, setConfigChanged] = useState(false)
  const [form, setForm] = useState({
    repo_name: "",
    repo_description: "",
    repo_url: "",
  })

  async function load(showToast = false) {
    const [repoResult, settingsResult] = await Promise.allSettled([
      api.repo.status(),
      api.settings.get(),
    ])
    const repoData = repoResult.status === "fulfilled" ? repoResult.value : null
    const settingsData = settingsResult.status === "fulfilled" ? settingsResult.value : null
    if (repoData) setRepo(repoData)
    if (settingsData) setSettings(settingsData)
    if (repoData || settingsData) {
      setForm({
        repo_name: String(settingsData?.repo_name ?? repoData?.repo_name ?? ""),
        repo_description: String(settingsData?.repo_description ?? repoData?.repo_description ?? ""),
        repo_url: String(repoData?.repo_url ?? settingsData?.repo_url ?? ""),
      })
    }
    const failures = [repoResult, settingsResult].filter((result) => result.status === "rejected")
    if (failures.length === 2) {
      const first = failures[0] as PromiseRejectedResult
      setError(first.reason instanceof Error ? first.reason.message : "リポジトリ状態を取得できませんでした")
    } else {
      setError(null)
    }
    if (repoResult.status === "rejected") {
      toast.error(repoResult.reason instanceof Error ? repoResult.reason.message : "リポジトリ状態を取得できませんでした")
    } else if (showToast) {
      toast.success("リポジトリ状態を更新しました")
    }
    setLoading(false)
  }

  useEffect(() => {
    void load()
  }, [])

  async function saveConfig(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setSaving(true)
    try {
      await api.settings.update({
        repo_name: form.repo_name.trim(),
        repo_description: form.repo_description.trim(),
        repo_url: form.repo_url.trim(),
      })
      toast.success("リポジトリ設定を保存しました")
      setConfigChanged(true)
      await load()
    } catch (error) {
      toast.error(error instanceof ApiError ? error.message : "設定を保存できませんでした")
    } finally {
      setSaving(false)
    }
  }

  async function runUpdate() {
    setUpdating(true)
    setUpdateLog(null)
    try {
      const result = await api.repo.update()
      const message = result.message ?? result.detail ?? `fdroid update: ${result.status}`
      setUpdateLog(message)
      if (
        result.service_available === false ||
        result.status === "error" ||
        result.status === "unavailable"
      ) {
        toast.warning(message)
      } else {
        toast.success("fdroid update を実行しました")
        setConfigChanged(false)
      }
      await load()
    } catch (error) {
      const message = error instanceof ApiError ? error.message : "fdroid update に失敗しました"
      setUpdateLog(message)
      toast.error(message)
    } finally {
      setUpdating(false)
    }
  }

  const fingerprint = repo?.fingerprint ?? repo?.signing_key_fingerprint ?? ""
  const registrationUrl = repo?.repo_url
    ? fingerprint
      ? `${repo.repo_url}${repo.repo_url.includes("?") ? "&" : "?"}fingerprint=${fingerprint}`
      : repo.repo_url
    : ""
  const signingKeyPresent = repo?.keystore_present ?? repo?.signing_key_present ?? false
  const localhostWarning = isLocalhostUrl(repo?.repo_url ?? form.repo_url)

  return (
    <div className="space-y-6">
      <PageHeader
        eyebrow="Repository"
        title="リポジトリ設定"
        description="F-Droid 互換の index-v1 / index-v2 を配信するリポジトリ名、説明、公開 URL、署名鍵の状態を管理します。"
        actions={
          <>
            <Button variant="outline" onClick={() => void load(true)} disabled={loading}>
              <RefreshCwIcon className={loading ? "animate-spin" : undefined} />
              状態を再取得
            </Button>
            <Button onClick={() => void runUpdate()} disabled={updating}>
              {updating ? <Loader2Icon className="animate-spin" /> : <FolderSyncIcon />}
              fdroid update
            </Button>
          </>
        }
      />

      {error ? (
        <div className="rounded-lg border border-red-500/20 bg-red-500/10 px-3 py-2 text-sm text-red-700 dark:text-red-300">
          {error}
        </div>
      ) : null}

      {localhostWarning ? (
        <div className="rounded-lg border border-amber-500/25 bg-amber-500/10 px-3 py-2 text-sm text-amber-800 dark:text-amber-200">
          repo URL が localhost / 127.0.0.1 を指しています。LAN 内の端末から接続できないため、サーバーの LAN IP またはホスト名に変更してください。
        </div>
      ) : null}

      {configChanged ? (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-sky-500/25 bg-sky-500/10 px-3 py-2 text-sm text-sky-800 dark:text-sky-200">
          <span>設定変更を F-Droid の index に反映するには <code>fdroid update</code> を実行してください。</span>
          <Button size="sm" onClick={() => void runUpdate()} disabled={updating}>
            {updating ? <Loader2Icon className="animate-spin" /> : <FolderSyncIcon />}
            今すぐ実行
          </Button>
        </div>
      ) : null}

      <div className="grid gap-4 lg:grid-cols-3">
        <Card className="lg:col-span-2">
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <ServerIcon className="size-4" />
              リポジトリ情報
            </CardTitle>
            <CardDescription>repo_url は /repo で終わる公開 URL を指定します。</CardDescription>
          </CardHeader>
          <CardContent>
            <form className="space-y-4" onSubmit={saveConfig}>
              <div className="grid gap-4 sm:grid-cols-2">
                <div className="space-y-2">
                  <Label htmlFor="repo-name">リポジトリ名</Label>
                  <Input
                    id="repo-name"
                    value={form.repo_name}
                    onChange={(event) => setForm({ ...form, repo_name: event.target.value })}
                    placeholder="PatchForge"
                  />
                </div>
                <div className="space-y-2">
                  <Label htmlFor="repo-url">公開 base URL</Label>
                  <Input
                    id="repo-url"
                    value={form.repo_url}
                    onChange={(event) => setForm({ ...form, repo_url: event.target.value })}
                    placeholder="https://patchforge.lan/repo"
                  />
                </div>
              </div>
              <div className="space-y-2">
                <Label htmlFor="repo-description">説明</Label>
                <Textarea
                  id="repo-description"
                  rows={3}
                  value={form.repo_description}
                  onChange={(event) => setForm({ ...form, repo_description: event.target.value })}
                  placeholder="LAN 内のパッチ済み APK を配布するプライベートリポジトリ"
                />
              </div>
              <div className="flex justify-end">
                <Button type="submit" disabled={saving}>
                  {saving ? <Loader2Icon className="animate-spin" /> : <SaveIcon />}
                  設定を保存
                </Button>
              </div>
            </form>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <ShieldCheckIcon className="size-4 text-emerald-500" />
              署名 / index 状態
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-3 text-sm">
            <div className="flex items-center justify-between rounded-lg border px-3 py-2">
              <span className="text-muted-foreground">初期化</span>
              <span className={repo?.initialized ? "font-medium text-emerald-600 dark:text-emerald-400" : "text-amber-600"}>
                {repo?.initialized ? "済み" : "未初期化"}
              </span>
            </div>
            <div className="flex items-center justify-between rounded-lg border px-3 py-2">
              <span className="text-muted-foreground">署名鍵</span>
              <span className="flex items-center gap-1.5 text-xs font-medium">
                <KeyRoundIcon className="size-3.5" />
                {signingKeyPresent ? "検出" : "未検出"}
              </span>
            </div>
            <div className="flex items-center justify-between rounded-lg border px-3 py-2">
              <span className="text-muted-foreground">index-v2</span>
              <span className="flex items-center gap-1.5 text-xs font-medium">
                <FileJsonIcon className="size-3.5" />
                {repo?.index_present ? "公開済み" : "未生成"}
              </span>
            </div>
            <div className="flex items-center justify-between rounded-lg border px-3 py-2">
              <span className="text-muted-foreground">APK 数</span>
              <span className="font-heading text-lg font-semibold">{repo?.apk_count ?? 0}</span>
            </div>
            <Separator />
            <div>
              <p className="text-xs text-muted-foreground">最終更新</p>
              <p className="mt-1 text-sm">{fmtDate(repo?.last_update)}</p>
              <p className="text-[11px] text-muted-foreground">{fmtRelative(repo?.last_update)}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Fingerprint</p>
              <p className="mt-1 break-all font-mono text-[11px]">{fingerprint || "—"}</p>
              <div className="mt-2 flex gap-2">
                <CopyButton value={fingerprint} label="指紋" />
                <CopyButton value={registrationUrl} label="登録 URL" />
              </div>
            </div>
          </CardContent>
        </Card>
      </div>

      <Card>
        <CardHeader>
          <CardTitle>クライアント登録 URL</CardTitle>
          <CardDescription>F-Droid クライアントに追加する URL（fingerprint 付き）</CardDescription>
        </CardHeader>
        <CardContent>
          <div className="flex flex-col gap-3 rounded-xl border bg-muted/25 p-4 sm:flex-row sm:items-center">
            <code className="min-w-0 flex-1 break-all rounded-lg bg-background px-3 py-2 font-mono text-xs">
              {registrationUrl || "リポジトリ初期化後に生成されます"}
            </code>
            <div className="flex shrink-0 gap-2">
              <CopyButton value={registrationUrl} label="コピー" />
              {registrationUrl ? (
                <Button variant="outline" size="sm" render={<a href={registrationUrl} target="_blank" rel="noreferrer" />}>
                  <ExternalLinkIcon />
                  開く
                </Button>
              ) : null}
            </div>
          </div>
          {registrationUrl ? (
            <div className="mt-4 flex justify-center rounded-xl border bg-white p-4">
              <QRCodeSVG value={registrationUrl} size={176} level="M" fgColor="#111827" bgColor="#ffffff" />
            </div>
          ) : null}
          <p className="mt-3 text-xs leading-5 text-muted-foreground">
            クライアント側では <code>/repo</code> 配下を SPA fallback なしで静的配信する必要があります。HEAD / Range / ETag が維持されることを確認してください。
          </p>
        </CardContent>
      </Card>

      {updateLog ? (
        <Card>
          <CardHeader>
            <CardTitle>fdroid update 出力</CardTitle>
            <CardDescription>手動実行の結果</CardDescription>
          </CardHeader>
          <CardContent>
            <pre className="max-h-64 overflow-auto rounded-lg bg-zinc-950 p-3 font-mono text-[11px] leading-5 whitespace-pre-wrap text-zinc-200">
              {updateLog}
            </pre>
          </CardContent>
        </Card>
      ) : null}

      <div className="grid gap-4 md:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <KeyRoundIcon className="size-4" />
              鍵のバックアップ
            </CardTitle>
          </CardHeader>
          <CardContent className="text-sm leading-6 text-muted-foreground">
            署名鍵を失うと既存クライアントへの更新インストールが不可能になります。repo 鍵、keystore、設定ファイルを暗号化してバックアップしてください。
            <p className="mt-2 font-mono text-[11px]">{shortHash(repo?.repo_dir ?? repo?.repo_url, 12)}</p>
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle>設定ソース</CardTitle>
          </CardHeader>
          <CardContent className="text-xs leading-5 text-muted-foreground">
            <p>現在の設定は settings API と repo status の両方から取得しています。</p>
            <p className="mt-2 font-mono">repo_url={String(settings.repo_url ?? repo?.repo_url ?? "—")}</p>
            <p className="font-mono">repo_name={String(settings.repo_name ?? repo?.repo_name ?? "—")}</p>
          </CardContent>
        </Card>
      </div>
    </div>
  )
}
