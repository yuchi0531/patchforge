import {
  GitBranchIcon,
  GlobeIcon,
  Loader2Icon,
  PencilIcon,
  PlusIcon,
  RadioTowerIcon,
  RefreshCwIcon,
  ShieldCheckIcon,
  Trash2Icon,
} from "lucide-react"
import { useEffect, useState } from "react"
import { toast } from "sonner"

import { EmptyState, LoadingBlock } from "@/components/empty-state"
import { PageHeader } from "@/components/page-header"
import { StatusBadge } from "@/components/status-badge"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogMedia,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Switch } from "@/components/ui/switch"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { api, ApiError } from "@/lib/api"
import { fmtDate, fmtRelative, shortHash } from "@/lib/format"
import type { PatchSource } from "@/lib/types"

type SourceFormState = {
  name: string
  url: string
  kind: string
  channel: "stable" | "dev"
  check_interval_minutes: string
}

const emptyForm: SourceFormState = {
  name: "",
  url: "",
  kind: "github",
  channel: "stable",
  check_interval_minutes: "360",
}

function deriveSourceName(rawUrl: string): string {
  const withScheme = rawUrl.includes("://") ? rawUrl : `https://${rawUrl}`
  try {
    const url = new URL(withScheme)
    const parts = url.pathname.split("/").filter(Boolean)
    if (parts.length >= 2) return `${parts[0]}/${parts[1].replace(/\.git$/, "")}`
    return url.hostname || "Patch source"
  } catch {
    return "Patch source"
  }
}

function isManifestUrl(rawUrl: string, kind: string): boolean {
  if (kind === "manifest") return true
  try {
    return new URL(rawUrl.includes("://") ? rawUrl : `https://${rawUrl}`).pathname.endsWith(".json")
  } catch {
    return rawUrl.endsWith(".json")
  }
}

export function SourcesPage() {
  const [sources, setSources] = useState<PatchSource[]>([])
  const [loading, setLoading] = useState(true)
  const [dialogOpen, setDialogOpen] = useState(false)
  const [editing, setEditing] = useState<PatchSource | null>(null)
  const [form, setForm] = useState<SourceFormState>(emptyForm)
  const [saving, setSaving] = useState(false)
  const [busyId, setBusyId] = useState<number | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [deleteTarget, setDeleteTarget] = useState<PatchSource | null>(null)
  const [deleting, setDeleting] = useState(false)

  async function load() {
    try {
      setSources(await api.sources.list())
      setError(null)
    } catch (err) {
      setError(err instanceof Error ? err.message : "ソースを読み込めませんでした")
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void load()
  }, [])

  function openCreate() {
    setEditing(null)
    setForm(emptyForm)
    setDialogOpen(true)
  }

  function openEdit(source: PatchSource) {
    setEditing(source)
    setForm({
      name: source.name,
      url: source.manifest_url || source.repo_url,
      kind: source.kind || "github",
      channel: source.channel === "dev" ? "dev" : "stable",
      check_interval_minutes: String(source.check_interval_minutes ?? 360),
    })
    setDialogOpen(true)
  }

  async function saveSource(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!form.url.trim()) {
      toast.error("ソース URL を入力してください")
      return
    }
    setSaving(true)
    try {
      const interval = Number(form.check_interval_minutes)
      if (!Number.isFinite(interval) || interval < 5) {
        toast.error("チェック間隔は 5 分以上で指定してください")
        setSaving(false)
        return
      }
      if (editing) {
        await api.sources.update(editing.id, {
          name: form.name.trim() || editing.name || deriveSourceName(form.url),
          channel: form.channel,
          check_interval_minutes: Number.isFinite(interval) ? interval : 360,
        })
        toast.success("ソース設定を更新しました")
      } else {
        const sourceUrl = form.url.trim()
        const manifestOnly = isManifestUrl(sourceUrl, form.kind)
        const created = await api.sources.create({
          name: form.name.trim() || deriveSourceName(sourceUrl),
          kind: form.kind,
          repo_url: manifestOnly ? null : sourceUrl,
          manifest_url: manifestOnly ? sourceUrl : null,
          channel: form.channel,
          check_interval_minutes: Number.isFinite(interval) ? interval : 360,
          enabled: true,
        })
        toast.success("パッチソースを追加しました。カタログを取得します...")
        setDialogOpen(false)
        await load()
        await refresh(created)
        return
      }
      setDialogOpen(false)
      await load()
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : "保存に失敗しました")
    } finally {
      setSaving(false)
    }
  }

  async function toggleEnabled(source: PatchSource, enabled: boolean) {
    setBusyId(source.id)
    try {
      await api.sources.update(source.id, { enabled })
      setSources((current) =>
        current.map((item) => (item.id === source.id ? { ...item, enabled } : item)),
      )
      toast.success(enabled ? "監視を有効にしました" : "監視を無効にしました")
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : "更新に失敗しました")
    } finally {
      setBusyId(null)
    }
  }

  async function changeChannel(source: PatchSource, channel: string) {
    setBusyId(source.id)
    try {
      const updated = await api.sources.update(source.id, { channel })
      setSources((current) =>
        current.map((item) => (item.id === source.id ? { ...item, ...updated } : item)),
      )
      toast.success(`チャネルを ${channel} に変更しました。バンドルとカタログを再取得します...`)
      await refresh(updated)
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : "チャネルを更新できませんでした")
    } finally {
      setBusyId(null)
    }
  }

  async function refresh(source: PatchSource) {
    setBusyId(source.id)
    try {
      const result = await api.sources.refresh(source.id)
      if (
        result.service_available === false ||
        result.status === "error" ||
        result.status === "unavailable"
      ) {
        toast.warning(result.detail ?? result.message ?? "ソース更新サービスを利用できません")
      } else {
        const detail = [
          result.version ? `v${result.version}` : null,
          result.catalog_count !== null && result.catalog_count !== undefined
            ? `${result.catalog_count} patches`
            : null,
        ]
          .filter(Boolean)
          .join(" / ")
        toast.success(`${source.name || "ソース"} を再取得しました${detail ? ` (${detail})` : ""}`)
      }
      await load()
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : "接続テスト / リフレッシュに失敗しました")
    } finally {
      setBusyId(null)
    }
  }

  async function deleteSource() {
    if (!deleteTarget) return
    setDeleting(true)
    try {
      await api.sources.delete(deleteTarget.id)
      toast.success(`${deleteTarget.name || `source #${deleteTarget.id}`} を削除しました`)
      setDeleteTarget(null)
      await load()
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : "ソースを削除できませんでした")
    } finally {
      setDeleting(false)
    }
  }

  return (
    <div className="space-y-6">
      <PageHeader
        eyebrow="Patch sources"
        title="パッチソース"
        description="GitHub / GitLab / manifest URL を登録し、stable または dev チャネルを選択します。有効なソースだけがビルドと定期チェックに使われます。"
        actions={
          <>
            <Button variant="outline" onClick={() => void load()}>
              <RefreshCwIcon />
              再読込
            </Button>
            <Button onClick={openCreate}>
              <PlusIcon />
              ソースを追加
            </Button>
          </>
        }
      />

      <div className="grid gap-4 lg:grid-cols-3">
        <Card className="lg:col-span-2">
          <CardHeader>
            <CardTitle>登録済みソース</CardTitle>
            <CardDescription>
              TOFU で固定した公開鍵と最終取得状態。stable は main、dev は dev ブランチ（例: Piko dev）を参照します。
            </CardDescription>
          </CardHeader>
          <CardContent className="px-0 pb-0">
            {loading ? (
              <LoadingBlock />
            ) : error ? (
              <div className="px-4 pb-5 text-sm text-red-600 dark:text-red-400">{error}</div>
            ) : sources.length === 0 ? (
              <EmptyState
                icon={GitBranchIcon}
                title="パッチソースがありません"
                description="まずは patches-bundle.json を公開している GitHub / GitLab リポジトリ、または manifest URL を追加してください。"
                action={<Button onClick={openCreate}><PlusIcon />最初のソースを追加</Button>}
              />
            ) : (
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead className="pl-4">ソース</TableHead>
                    <TableHead>チャネル</TableHead>
                    <TableHead>最終取得</TableHead>
                    <TableHead>TOFU 鍵</TableHead>
                    <TableHead>有効</TableHead>
                    <TableHead className="pr-4 text-right">操作</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {sources.map((source) => (
                    <TableRow key={source.id}>
                      <TableCell className="max-w-[340px] pl-4">
                        <div className="flex items-start gap-2">
                          <GitBranchIcon className="mt-0.5 size-4 text-muted-foreground" />
                          <div className="min-w-0">
                            <div className="truncate font-medium">{source.name || "Unnamed source"}</div>
                            <div className="truncate text-xs text-muted-foreground">
                              {source.manifest_url || source.repo_url || "URL 未設定"}
                            </div>
                            <div className="mt-1 flex items-center gap-2">
                              <StatusBadge status={source.enabled ? "stable" : "canceled"} label={source.enabled ? "監視中" : "停止"} />
                              {source.last_version ? (
                                <span className="font-mono text-[11px] text-muted-foreground">{source.last_version}</span>
                              ) : null}
                            </div>
                          </div>
                        </div>
                      </TableCell>
                      <TableCell>
                        <Select value={source.channel} onValueChange={(value) => { if (value) void changeChannel(source, value) }}>
                          <SelectTrigger className="h-7 w-[100px]">
                            <SelectValue>
                              {(value) => value === "dev" ? "dev（開発版）" : "stable（安定版）"}
                            </SelectValue>
                          </SelectTrigger>
                          <SelectContent>
                            <SelectItem value="stable">stable</SelectItem>
                            <SelectItem value="dev">dev</SelectItem>
                          </SelectContent>
                        </Select>
                      </TableCell>
                      <TableCell>
                        <div className="text-xs">{fmtDate(source.last_checked_at)}</div>
                        <div className="text-[11px] text-muted-foreground">{fmtRelative(source.last_checked_at)}</div>
                      </TableCell>
                      <TableCell>
                        {source.pinned_pubkey ? (
                          <div className="flex items-center gap-2">
                            <ShieldCheckIcon className="size-3.5 text-emerald-500" />
                            <span className="font-mono text-[11px]" title={source.pinned_pubkey}>
                              {shortHash(source.pinned_pubkey, 6)}
                            </span>
                          </div>
                        ) : (
                          <span className="text-xs text-muted-foreground">初回取得時にピン</span>
                        )}
                      </TableCell>
                      <TableCell>
                        <Switch
                          checked={source.enabled}
                          disabled={busyId === source.id}
                          onCheckedChange={(checked) => void toggleEnabled(source, checked)}
                        />
                      </TableCell>
                      <TableCell className="pr-4 text-right">
                        <div className="flex items-center justify-end gap-1">
                          <Button
                            variant="ghost"
                            size="icon-sm"
                            title="接続テスト / リフレッシュ"
                            disabled={busyId === source.id}
                            onClick={() => void refresh(source)}
                          >
                            {busyId === source.id ? <Loader2Icon className="animate-spin" /> : <RefreshCwIcon />}
                          </Button>
                          <Button variant="ghost" size="icon-sm" title="編集" onClick={() => openEdit(source)}>
                            <PencilIcon />
                          </Button>
                          <Button variant="ghost" size="icon-sm" title="削除" onClick={() => setDeleteTarget(source)}>
                            <Trash2Icon />
                          </Button>
                        </div>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            )}
          </CardContent>
        </Card>

        <div className="space-y-4">
          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2">
                <RadioTowerIcon className="size-4" />
                対応 URL
              </CardTitle>
            </CardHeader>
            <CardContent className="space-y-3 text-sm">
              {[
                ["GitHub", "github.com/owner/repo"],
                ["GitLab", "gitlab.com/owner/repo"],
                ["Manifest", ".../patches-bundle.json"],
                ["Add source", ".../add-source?github=owner/repo"],
              ].map(([label, sample]) => (
                <div key={label} className="rounded-lg border bg-muted/25 px-3 py-2">
                  <p className="text-xs font-medium text-muted-foreground">{label}</p>
                  <p className="mt-0.5 break-all font-mono text-[11px]">{sample}</p>
                </div>
              ))}
            </CardContent>
          </Card>

          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2">
                <ShieldCheckIcon className="size-4 text-emerald-500" />
                TOFU ピン留め
              </CardTitle>
            </CardHeader>
            <CardContent className="space-y-2 text-sm leading-6 text-muted-foreground">
              <p>初回取得時の公開鍵 / TLS 指紋を保存し、以降の変更を拒否します。</p>
              <p>鍵が変わった場合は、ソースを無効化して再登録し、新しい指紋を確認してください。</p>
            </CardContent>
          </Card>
        </div>
      </div>

      <Dialog open={dialogOpen} onOpenChange={setDialogOpen}>
        <DialogContent className="sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>{editing ? "パッチソースを編集" : "パッチソースを追加"}</DialogTitle>
            <DialogDescription>
              manifest の URL からバンドルとカタログを取得します。初回は接続テストも兼ねてリフレッシュしてください。
            </DialogDescription>
          </DialogHeader>
          <form className="space-y-4" onSubmit={saveSource}>
            <div className="space-y-2">
              <Label htmlFor="source-name">表示名</Label>
              <Input
                id="source-name"
                placeholder="例: Community patches"
                value={form.name}
                onChange={(event) => setForm({ ...form, name: event.target.value })}
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="source-url">URL</Label>
              <div className="relative">
                <GlobeIcon className="pointer-events-none absolute top-1/2 left-3 size-4 -translate-y-1/2 text-muted-foreground" />
                <Input
                  id="source-url"
                  className="pl-9"
                  placeholder="github.com/owner/repo または https://.../patches-bundle.json"
                  value={form.url}
                  onChange={(event) => setForm({ ...form, url: event.target.value })}
                  disabled={Boolean(editing)}
                  required
                />
              </div>
              {editing ? (
                <p className="text-xs text-muted-foreground">URL を変更する場合は新規ソースとして追加してください。</p>
              ) : (
                <div className="space-y-2">
                  <p className="text-xs text-muted-foreground">プリセット:</p>
                  <div className="flex flex-wrap gap-2">
                    {[
                      { label: "MorpheApp/morphe-patches", url: "MorpheApp/morphe-patches", kind: "github", channel: "stable" as const },
                      { label: "crimera/piko", url: "crimera/piko", kind: "github", channel: "stable" as const },
                    ].map((preset) => (
                      <Button
                        key={preset.url}
                        type="button"
                        variant="outline"
                        size="sm"
                        onClick={() =>
                          setForm({
                            ...form,
                            name: preset.label,
                            url: preset.url,
                            kind: preset.kind,
                            channel: preset.channel,
                          })
                        }
                      >
                        <GitBranchIcon />
                        {preset.label}
                      </Button>
                    ))}
                  </div>
                </div>
              )}
            </div>
            <div className="grid gap-4 sm:grid-cols-3">
              <div className="space-y-2">
                <Label>種別</Label>
                <Select value={form.kind} onValueChange={(value) => setForm({ ...form, kind: value ?? form.kind })} disabled={Boolean(editing)}>
                  <SelectTrigger className="w-full">
                    <SelectValue>
                      {(value) => ({ github: "GitHub", gitlab: "GitLab", codeberg: "Codeberg", manifest: "Manifest" }[String(value)] ?? String(value))}
                    </SelectValue>
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="github">GitHub</SelectItem>
                    <SelectItem value="gitlab">GitLab</SelectItem>
                    <SelectItem value="codeberg">Codeberg</SelectItem>
                    <SelectItem value="manifest">Manifest</SelectItem>
                  </SelectContent>
                </Select>
              </div>
              <div className="space-y-2">
                <Label>チャネル</Label>
                <Select value={form.channel} onValueChange={(value) => setForm({ ...form, channel: value === "dev" ? "dev" : "stable" })}>
                  <SelectTrigger className="w-full">
                    <SelectValue>
                      {(value) => value === "dev" ? "dev（開発版）" : "stable（安定版）"}
                    </SelectValue>
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="stable">stable（安定版）</SelectItem>
                    <SelectItem value="dev">dev（開発版）</SelectItem>
                  </SelectContent>
                </Select>
                <p className="text-[11px] leading-4 text-muted-foreground">
                  <code>stable</code> は <code>main</code> ブランチ、<code>dev</code> は{" "}
                  <code>dev</code> ブランチ（例: Piko dev）を参照します。
                </p>
              </div>
              <div className="space-y-2">
                <Label htmlFor="source-interval">間隔 (分)</Label>
                <Input
                  id="source-interval"
                  type="number"
                  min={5}
                  value={form.check_interval_minutes}
                  onChange={(event) => setForm({ ...form, check_interval_minutes: event.target.value })}
                />
              </div>
            </div>
            <DialogFooter>
              <Button type="button" variant="outline" onClick={() => setDialogOpen(false)}>
                キャンセル
              </Button>
              <Button type="submit" disabled={saving}>
                {saving ? <Loader2Icon className="animate-spin" /> : null}
                {editing ? "更新" : "追加"}
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>

      <AlertDialog open={Boolean(deleteTarget)} onOpenChange={(open) => { if (!open) setDeleteTarget(null) }}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogMedia className="bg-red-500/10 text-red-600">
              <Trash2Icon />
            </AlertDialogMedia>
            <AlertDialogTitle>パッチソースを削除</AlertDialogTitle>
            <AlertDialogDescription>
              {deleteTarget?.name || deleteTarget?.manifest_url} を削除します。取得済みバンドル・カタログも削除され、
              このソースを使うアプリのパッチ設定はビルドできなくなります。
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>キャンセル</AlertDialogCancel>
            <AlertDialogAction onClick={() => void deleteSource()} disabled={deleting}>
              {deleting ? <Loader2Icon className="animate-spin" /> : null}
              削除する
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}
