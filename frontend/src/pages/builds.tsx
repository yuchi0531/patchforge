import {
  DownloadIcon,
  ExternalLinkIcon,
  HammerIcon,
  Loader2Icon,
  RefreshCwIcon,
  RotateCcwIcon,
  TerminalIcon,
  XCircleIcon,
} from "lucide-react"
import { useEffect, useRef, useState } from "react"
import { Link, useSearchParams } from "react-router-dom"
import { toast } from "sonner"

import { EmptyState, LoadingBlock } from "@/components/empty-state"
import { PageHeader } from "@/components/page-header"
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
import { StatusBadge, TriggerBadge } from "@/components/status-badge"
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
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { api, ApiError } from "@/lib/api"
import {
  buildPackageName,
  fmtDate,
  fmtDuration,
  fmtRelative,
  repoDownloadUrl,
  shortHash,
  statusLabel,
} from "@/lib/format"
import type {
  AppItem,
  ArtifactItem,
  BuildDetail,
  BuildItem,
  BuildLogItem,
} from "@/lib/types"

function normalizeDetail(raw: unknown): BuildDetail {
  if (raw && typeof raw === "object") {
    const record = raw as Record<string, unknown>
    if (record.build && typeof record.build === "object") {
      return {
        build: record.build as BuildItem,
        logs: Array.isArray(record.logs) ? (record.logs as BuildLogItem[]) : [],
        artifacts: Array.isArray(record.artifacts) ? (record.artifacts as ArtifactItem[]) : [],
      }
    }
    return {
      build: raw as BuildItem,
      logs: Array.isArray(record.logs) ? (record.logs as BuildLogItem[]) : [],
      artifacts: Array.isArray(record.artifacts)
        ? (record.artifacts as ArtifactItem[])
        : record.artifact
          ? [record.artifact as ArtifactItem]
          : [],
    }
  }
  return { build: {} as BuildItem, logs: [], artifacts: [] }
}

export function BuildsPage() {
  const [searchParams] = useSearchParams()
  const statusParam = searchParams.get("status")
  const buildIdParam = searchParams.get("build_id")
  const openedQueryBuild = useRef<number | null>(null)
  const [builds, setBuilds] = useState<BuildItem[]>([])
  const [apps, setApps] = useState<AppItem[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [statusFilter, setStatusFilter] = useState(statusParam ?? "all")
  const [triggerFilter, setTriggerFilter] = useState("all")
  const [selectedId, setSelectedId] = useState<number | null>(null)
  const [detail, setDetail] = useState<BuildDetail | null>(null)
  const [logs, setLogs] = useState<BuildLogItem[]>([])
  const [logLoading, setLogLoading] = useState(false)
  const [dialogOpen, setDialogOpen] = useState(false)
  const [busyId, setBusyId] = useState<number | null>(null)
  const [cancelTarget, setCancelTarget] = useState<BuildItem | null>(null)
  const [canceling, setCanceling] = useState(false)
  const logOffset = useRef(0)
  const logViewport = useRef<HTMLDivElement | null>(null)

  async function load(showToast = false) {
    try {
      const [listResult, appsResult] = await Promise.allSettled([
        api.builds.list({ limit: 100 }),
        api.apps.list(),
      ])
      if (listResult.status === "rejected") throw listResult.reason
      setBuilds(listResult.value)
      if (appsResult.status === "fulfilled") setApps(appsResult.value)
      setError(null)
    } catch (err) {
      const message = err instanceof ApiError ? err.message : "ビルド履歴を取得できませんでした"
      setError(message)
      if (showToast) toast.error(message)
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void load()
    const timer = window.setInterval(() => void load(), 5000)
    return () => window.clearInterval(timer)
  }, [])

  useEffect(() => {
    if (statusParam) setStatusFilter(statusParam)
  }, [statusParam])

  useEffect(() => {
    const id = Number(buildIdParam)
    if (!id || openedQueryBuild.current === id) return
    openedQueryBuild.current = id
    void openDetailById(id)
  }, [buildIdParam])

  async function openDetail(build: BuildItem) {
    setSelectedId(build.id)
    setDetail(null)
    setLogs([])
    logOffset.current = 0
    setDialogOpen(true)
    setLogLoading(true)
    try {
      const raw = await api.builds.get(build.id)
      const normalized = normalizeDetail(raw)
      setDetail(normalized)
      if (normalized.logs.length) setLogs(normalized.logs)
      await fetchLogs(build.id, true)
    } catch (error) {
      toast.error(error instanceof ApiError ? error.message : "ビルド詳細を取得できませんでした")
    } finally {
      setLogLoading(false)
    }
  }

  async function openDetailById(id: number) {
    setSelectedId(id)
    setDetail(null)
    setLogs([])
    logOffset.current = 0
    setDialogOpen(true)
    setLogLoading(true)
    try {
      const raw = await api.builds.get(id)
      const normalized = normalizeDetail(raw)
      setDetail(normalized)
      if (normalized.logs.length) setLogs(normalized.logs)
      await fetchLogs(id, true)
    } catch (error) {
      toast.error(error instanceof ApiError ? error.message : "ビルド詳細を取得できませんでした")
    } finally {
      setLogLoading(false)
    }
  }

  async function fetchLogs(id: number, reset = false) {
    try {
      if (reset) {
        logOffset.current = 0
        setLogs([])
      }
      const page = await api.builds.logs(id, { offset: logOffset.current, limit: 1000 })
      setLogs((current) => {
        const known = new Set(current.map((line) => `${line.id}:${line.created_at}`))
        const next = page.lines.filter((line) => !known.has(`${line.id}:${line.created_at}`))
        return [...current, ...next]
      })
      const nextOffset =
        typeof page.next_offset === "number"
          ? page.next_offset
          : typeof page.offset === "number"
            ? page.offset + page.lines.length
            : logOffset.current + page.lines.length
      logOffset.current = Math.max(logOffset.current, nextOffset)
      window.setTimeout(() => {
        if (logViewport.current) logViewport.current.scrollTop = logViewport.current.scrollHeight
      }, 50)
    } catch {
      // Polling failures are non-fatal; the dialog keeps the last known log.
    }
  }

  useEffect(() => {
    if (!dialogOpen || !selectedId || !detail) return
    const active = !["published", "succeeded", "failed", "canceled"].includes(detail.build.status)
    if (!active) return
    const timer = window.setInterval(() => {
      void api.builds
        .get(selectedId)
        .then((raw) => {
          const normalized = normalizeDetail(raw)
          setDetail(normalized)
          if (["published", "succeeded", "failed", "canceled"].includes(normalized.build.status)) {
            void load()
          }
        })
        .catch(() => undefined)
      void fetchLogs(selectedId)
    }, 2000)
    return () => window.clearInterval(timer)
  }, [dialogOpen, selectedId, detail?.build.status])

  async function cancelBuild() {
    if (!cancelTarget) return
    setCanceling(true)
    setBusyId(cancelTarget.id)
    try {
      await api.builds.cancel(cancelTarget.id)
      toast.success(`ビルド #${cancelTarget.id} のキャンセルを要求しました`)
      setCancelTarget(null)
      await load()
    } catch (error) {
      toast.error(error instanceof ApiError ? error.message : "キャンセルできませんでした")
    } finally {
      setCanceling(false)
      setBusyId(null)
    }
  }

  async function retryBuild(build: BuildItem) {
    setBusyId(build.id)
    try {
      const result = await api.builds.retry(build.id)
      toast.success(`ビルド #${result.build_id} を再実行キューに投入しました`)
      await load()
    } catch (error) {
      toast.error(error instanceof ApiError ? error.message : "再実行できませんでした")
    } finally {
      setBusyId(null)
    }
  }

  function buildAppName(build: BuildItem): string {
    const app = apps.find((item) => item.id === build.app_id)
    return app?.display_name || build.app_display_name || buildPackageName(build)
  }

  const filtered = builds.filter((build) => {
    const statusMatch = statusFilter === "all" || build.status === statusFilter
    const triggerMatch = triggerFilter === "all" || build.trigger === triggerFilter
    return statusMatch && triggerMatch
  })

  const activeCount = builds.filter((build) =>
    ["queued", "running", "fetching", "patching", "publishing"].includes(build.status),
  ).length
  const publishedCount = builds.filter((build) => ["published", "succeeded"].includes(build.status)).length
  const failedCount = builds.filter((build) => build.status === "failed").length

  return (
    <div className="space-y-6">
      <PageHeader
        eyebrow="Builds"
        title="ビルド"
        description="手動 / 自動ビルドの履歴、詳細ログ、キャンセル、再実行、成果物ダウンロード。実行中は 2 秒間隔でログを追従します。"
        actions={
          <Button variant="outline" onClick={() => void load(true)}>
            <RefreshCwIcon />
            更新
          </Button>
        }
      />

      {error ? (
        <div className="rounded-lg border border-red-500/20 bg-red-500/10 px-3 py-2 text-sm text-red-700 dark:text-red-300">
          {error}
        </div>
      ) : null}

      <div className="grid gap-3 sm:grid-cols-3">
        {[
          ["実行中 / 待機", activeCount, "キューを含む"],
          ["公開済み", publishedCount, "成果物あり"],
          ["失敗", failedCount, "要確認"],
        ].map(([label, value, hint]) => (
          <Card key={String(label)}>
            <CardContent>
              <p className="text-xs text-muted-foreground">{label}</p>
              <p className="font-heading text-2xl font-semibold">{value}</p>
              <p className="text-[11px] text-muted-foreground">{hint}</p>
            </CardContent>
          </Card>
        ))}
      </div>

      <Card>
        <CardHeader className="gap-3">
          <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
            <div>
              <CardTitle>履歴</CardTitle>
              <CardDescription>最新 100 件を 5 秒間隔で更新</CardDescription>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <Select value={statusFilter} onValueChange={(value) => setStatusFilter(value ?? "all")}>
                <SelectTrigger className="w-[150px]">
                  <SelectValue>
                    {(value) => value === "all" ? "すべての状態" : statusLabel(String(value))}
                  </SelectValue>
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="all">すべての状態</SelectItem>
                  {["queued", "running", "fetching", "patching", "publishing", "published", "failed", "canceled"].map((status) => (
                    <SelectItem key={status} value={status}>{statusLabel(status)}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
              <Select value={triggerFilter} onValueChange={(value) => setTriggerFilter(value ?? "all")}>
                <SelectTrigger className="w-[130px]">
                  <SelectValue>
                    {(value) => value === "all" ? "全トリガー" : statusLabel(String(value))}
                  </SelectValue>
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="all">全トリガー</SelectItem>
                  <SelectItem value="manual">手動</SelectItem>
                  <SelectItem value="scheduled">自動</SelectItem>
                </SelectContent>
              </Select>
            </div>
          </div>
        </CardHeader>
        <CardContent className="px-0 pb-0">
          {loading ? (
            <LoadingBlock />
          ) : filtered.length === 0 ? (
            <EmptyState
              icon={HammerIcon}
              title="ビルド履歴がありません"
              description="アプリを選び、パッチ設定からビルドを実行してください。"
            />
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead className="pl-4">ビルド</TableHead>
                  <TableHead>対象</TableHead>
                  <TableHead>トリガー</TableHead>
                  <TableHead>状態</TableHead>
                  <TableHead>バージョン</TableHead>
                  <TableHead>所要</TableHead>
                  <TableHead className="pr-4 text-right">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {filtered.map((build) => {
                  const active = ["queued", "running", "fetching", "patching", "publishing"].includes(build.status)
                  const artifact = detail?.artifacts?.[0] && detail.build.id === build.id ? detail.artifacts[0] : build.artifact
                  return (
                    <TableRow key={build.id}>
                      <TableCell className="pl-4">
                        <button
                          type="button"
                          className="text-left font-mono text-xs font-medium hover:underline"
                          onClick={() => void openDetail(build)}
                        >
                          #{build.id}
                        </button>
                        <div className="text-[11px] text-muted-foreground">{fmtRelative(build.created_at ?? build.started_at)}</div>
                      </TableCell>
                      <TableCell className="max-w-[280px]">
                        <div className="truncate font-medium">{buildAppName(build)}</div>
                        <div className="truncate font-mono text-[10px] text-muted-foreground">{buildPackageName(build)}</div>
                        <div className="truncate text-xs text-muted-foreground">{build.step || build.error || "—"}</div>
                        {active ? (
                          <div className="mt-1 h-1 w-32 overflow-hidden rounded-full bg-muted">
                            <div className="h-full bg-amber-500" style={{ width: `${build.progress ?? 15}%` }} />
                          </div>
                        ) : null}
                      </TableCell>
                      <TableCell><TriggerBadge trigger={build.trigger} /></TableCell>
                      <TableCell><StatusBadge status={build.status} /></TableCell>
                      <TableCell className="font-mono text-xs">
                        {build.upstream_version_name ?? build.upstream_version_code ?? "—"}
                        {build.upstream_version_name && build.upstream_version_code ? (
                          <div className="text-[10px] text-muted-foreground">{build.upstream_version_code}</div>
                        ) : null}
                      </TableCell>
                      <TableCell className="text-xs">{fmtDuration(build.started_at, build.finished_at)}</TableCell>
                      <TableCell className="pr-4 text-right">
                        <div className="flex items-center justify-end gap-1">
                          <Button variant="ghost" size="icon-sm" title="ログ" onClick={() => void openDetail(build)}>
                            <TerminalIcon />
                          </Button>
                          {active ? (
                            <Button
                              variant="ghost"
                              size="icon-sm"
                              title="キャンセル"
                              disabled={busyId === build.id}
                              onClick={() => setCancelTarget(build)}
                            >
                              {busyId === build.id ? <Loader2Icon className="animate-spin" /> : <XCircleIcon />}
                            </Button>
                          ) : (
                            <Button
                              variant="ghost"
                              size="icon-sm"
                              title="再実行"
                              disabled={busyId === build.id}
                              onClick={() => void retryBuild(build)}
                            >
                              {busyId === build.id ? <Loader2Icon className="animate-spin" /> : <RotateCcwIcon />}
                            </Button>
                          )}
                          {artifact || (build.artifact_count ?? 0) > 0 ? (
                            <Button
                              variant="ghost"
                              size="icon-sm"
                              title="成果物をダウンロード"
                              render={<a href={api.builds.artifactUrl(build.id)} target="_blank" rel="noreferrer" />}
                            >
                              <DownloadIcon />
                            </Button>
                          ) : null}
                        </div>
                      </TableCell>
                    </TableRow>
                  )
                })}
              </TableBody>
            </Table>
          )}
        </CardContent>
      </Card>

      <Dialog open={dialogOpen} onOpenChange={setDialogOpen}>
        <DialogContent className="max-h-[88vh] overflow-hidden p-0 sm:max-w-3xl">
          <DialogHeader className="border-b px-5 py-4">
            <DialogTitle className="flex items-center gap-2">
              <TerminalIcon className="size-4" />
              ビルド #{selectedId}
              {detail ? <StatusBadge status={detail.build.status} /> : null}
            </DialogTitle>
            <DialogDescription>
              {detail ? buildAppName(detail.build) : "—"} / {detail?.build.upstream_version_name ?? detail?.build.upstream_version_code ?? "version unknown"}
            </DialogDescription>
          </DialogHeader>

          <div className="space-y-4 overflow-y-auto px-5 py-4">
            {logLoading && !detail ? (
              <LoadingBlock label="ビルド詳細を読み込み中..." />
            ) : detail ? (
              <>
                <div className="grid gap-3 text-xs sm:grid-cols-3">
                  <div className="rounded-lg border bg-muted/20 p-3">
                    <p className="text-muted-foreground">トリガー</p>
                    <div className="mt-1"><TriggerBadge trigger={detail.build.trigger} /></div>
                  </div>
                  <div className="rounded-lg border bg-muted/20 p-3">
                    <p className="text-muted-foreground">開始 / 完了</p>
                    <p className="mt-1">{fmtDate(detail.build.started_at)}</p>
                    <p className="text-muted-foreground">{fmtDate(detail.build.finished_at)}</p>
                  </div>
                  <div className="rounded-lg border bg-muted/20 p-3">
                    <p className="text-muted-foreground">所要時間</p>
                    <p className="mt-1">{fmtDuration(detail.build.started_at, detail.build.finished_at)}</p>
                           <p className="font-mono text-[10px] text-muted-foreground">
                      in {shortHash(detail.build.input_sha256, 6)} → out {shortHash(detail.build.output_sha256, 6)}
                    </p>
                  </div>
                </div>

                {detail.build.error ? (
                  <div className="space-y-2 rounded-lg border border-red-500/20 bg-red-500/10 px-3 py-2">
                    <p className="text-sm text-red-700 dark:text-red-300">{detail.build.error}</p>
                    <div className="flex flex-wrap gap-2">
                      <Button size="sm" variant="outline" render={<Link to="/apps" />}>
                        アプリ設定 / 手動アップロード
                      </Button>
                      <Button size="sm" variant="outline" render={<Link to={detail.build.app_id ? `/patches?app_id=${detail.build.app_id}` : "/patches"} />}>
                        パッチ設定を確認
                      </Button>
                    </div>
                  </div>
                ) : null}

                {detail.artifacts.length ? (
                  <div className="space-y-2">
                    <p className="text-xs font-medium text-muted-foreground">成果物</p>
                    {detail.artifacts.map((artifact) => {
                      const repoUrl = repoDownloadUrl(artifact.apk_path)
                      return (
                        <div key={`${artifact.id}-${artifact.apk_path}`} className="flex flex-wrap items-center gap-2 rounded-lg border bg-muted/20 px-3 py-2 text-xs">
                          <DownloadIcon className="size-4" />
                          <span className="font-medium">{artifact.version_name ?? "artifact"}</span>
                          <span className="text-muted-foreground">{artifact.size ? `${(artifact.size / 1024 / 1024).toFixed(1)} MB` : ""}</span>
                          <span className="font-mono text-[10px] text-muted-foreground">{shortHash(artifact.signer_sha256, 6)}</span>
                          <div className="ml-auto flex gap-1">
                            <Button variant="ghost" size="sm" render={<a href={artifact.download_url ?? api.builds.artifactUrl(detail.build.id)} target="_blank" rel="noreferrer" />}>
                              <DownloadIcon />
                              API
                            </Button>
                            {repoUrl ? (
                              <Button variant="ghost" size="sm" render={<a href={repoUrl} target="_blank" rel="noreferrer" />}>
                                <ExternalLinkIcon />
                                Repo
                              </Button>
                            ) : null}
                          </div>
                        </div>
                      )
                    })}
                  </div>
                ) : null}

                <div className="space-y-2">
                  <div className="flex items-center justify-between">
                    <p className="text-xs font-medium text-muted-foreground">ログ</p>
                    <div className="flex items-center gap-2">
                      <span className="text-[11px] text-muted-foreground">{logs.length} entries</span>
                      <Button variant="outline" size="sm" onClick={() => void fetchLogs(detail.build.id, true)}>
                        <RefreshCwIcon />
                        再読込
                      </Button>
                    </div>
                  </div>
                  <div
                    ref={logViewport}
                    className="max-h-[42vh] overflow-y-auto rounded-lg border bg-zinc-950 p-3 font-mono text-[11px] leading-5 text-zinc-200"
                  >
                    {logs.length === 0 ? (
                      <p className="text-zinc-500">ログはまだありません。</p>
                    ) : (
                      logs.map((line) => (
                        <div key={`${line.id}-${line.created_at}`} className="grid grid-cols-[auto_1fr] gap-2">
                          <span className="text-zinc-500">{new Date(line.created_at).toLocaleTimeString("ja-JP", { hour: "2-digit", minute: "2-digit", second: "2-digit" })}</span>
                          <span>
                            <span className={line.level === "error" ? "text-red-400" : line.level === "warn" ? "text-amber-300" : "text-sky-400"}>
                              [{line.step || line.level}]
                            </span>{" "}
                            {line.message}
                          </span>
                        </div>
                      ))
                    )}
                  </div>
                </div>
              </>
            ) : null}
          </div>
        </DialogContent>
      </Dialog>

      <AlertDialog open={Boolean(cancelTarget)} onOpenChange={(open) => { if (!open) setCancelTarget(null) }}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogMedia className="bg-amber-500/10 text-amber-600">
              <XCircleIcon />
            </AlertDialogMedia>
            <AlertDialogTitle>ビルドをキャンセル</AlertDialogTitle>
            <AlertDialogDescription>
              ビルド #{cancelTarget?.id} をキャンセルします。実行中のパッチ処理はプロセスグループごと停止されます。
              続行しますか？
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>戻る</AlertDialogCancel>
            <AlertDialogAction onClick={() => void cancelBuild()} disabled={canceling}>
              {canceling ? <Loader2Icon className="animate-spin" /> : null}
              キャンセルする
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}
