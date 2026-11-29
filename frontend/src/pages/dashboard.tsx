import {
  ActivityIcon,
  ArrowUpRightIcon,
  CalendarClockIcon,
  CircleAlertIcon,
  ExternalLinkIcon,
  PackageCheckIcon,
  PlayIcon,
  RefreshCwIcon,
  ServerIcon,
  ShieldCheckIcon,
  SparklesIcon,
} from "lucide-react"
import { useEffect, useState } from "react"
import { Link, useNavigate } from "react-router-dom"
import { QRCodeSVG } from "qrcode.react"

import { CopyButton } from "@/components/copy-button"
import { EmptyState } from "@/components/empty-state"
import { PageHeader } from "@/components/page-header"
import { StatCard } from "@/components/stat-card"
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
  fmtRelative,
  isLocalhostUrl,
  statusLabel,
} from "@/lib/format"
import type {
  AppItem,
  BuildItem,
  RepoStatus,
  SchedulerStatus,
} from "@/lib/types"
import { toast } from "sonner"

export function DashboardPage() {
  const navigate = useNavigate()
  const [builds, setBuilds] = useState<BuildItem[]>([])
  const [scheduledBuilds, setScheduledBuilds] = useState<BuildItem[]>([])
  const [failedBuilds, setFailedBuilds] = useState<BuildItem[]>([])
  const [scheduler, setScheduler] = useState<SchedulerStatus | null>(null)
  const [repo, setRepo] = useState<RepoStatus | null>(null)
  const [apps, setApps] = useState<AppItem[]>([])
  const [sourceCount, setSourceCount] = useState(0)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [refreshing, setRefreshing] = useState(false)
  const [runningCheck, setRunningCheck] = useState(false)

  async function load(showToast = false) {
    if (showToast) setRefreshing(true)
    const results = await Promise.allSettled([
      api.builds.list({ limit: 40 }),
      api.builds.list({ trigger: "scheduled", limit: 20 }),
      api.builds.list({ status: "failed", limit: 100 }),
      api.scheduler.status(),
      api.repo.status(),
      api.apps.list(),
      api.sources.list(),
    ])
    if (results[0].status === "fulfilled") setBuilds(results[0].value)
    if (results[1].status === "fulfilled") {
      setScheduledBuilds(results[1].value)
    } else if (results[0].status === "fulfilled") {
      setScheduledBuilds(results[0].value.filter((build) => build.trigger === "scheduled"))
    }
    if (results[2].status === "fulfilled") {
      setFailedBuilds(results[2].value)
    } else if (results[0].status === "fulfilled") {
      setFailedBuilds(results[0].value.filter((build) => build.status === "failed"))
    }
    if (results[3].status === "fulfilled") setScheduler(results[3].value)
    if (results[4].status === "fulfilled") setRepo(results[4].value)
    if (results[5].status === "fulfilled") setApps(results[5].value)
    if (results[6].status === "fulfilled") setSourceCount(results[6].value.length)

    const failures = results.filter((result) => result.status === "rejected")
    if (failures.length === results.length) {
      const first = failures[0] as PromiseRejectedResult
      setError(first.reason instanceof Error ? first.reason.message : "ダッシュボード情報を取得できませんでした")
    } else {
      setError(null)
    }
    if (showToast && failures.length) {
      const first = failures[0] as PromiseRejectedResult
      toast.error(first.reason instanceof Error ? first.reason.message : "一部のデータを取得できませんでした")
    }
    setLoading(false)
    setRefreshing(false)
  }

  useEffect(() => {
    let active = true
    void load().finally(() => {
      if (!active) return
    })
    const timer = window.setInterval(() => {
      void load()
    }, 15_000)
    return () => {
      active = false
      window.clearInterval(timer)
    }
  }, [])

  async function runCheck() {
    setRunningCheck(true)
    try {
      const result = await api.scheduler.run()
      if (
        result.service_available === false ||
        result.status === "error" ||
        result.status === "unavailable"
      ) {
        toast.warning(result.message ?? result.detail ?? "スケジューラサービスを利用できません")
      } else {
        toast.success("更新チェックをキューに投入しました")
      }
      await load()
    } catch (error) {
      toast.error(error instanceof ApiError ? error.message : "チェックを開始できませんでした")
    } finally {
      setRunningCheck(false)
    }
  }

  const latest = builds[0]
  const activeBuilds = builds.filter((build) =>
    ["queued", "running", "fetching", "patching", "publishing"].includes(build.status),
  )
  const monitoredApps = apps.filter((app) => app.enabled).length
  const repoBase = repo?.repo_url ?? ""
  const fingerprint = repo?.fingerprint ?? ""
  const registrationUrl = repoBase
    ? fingerprint
      ? `${repoBase}${repoBase.includes("?") ? "&" : "?"}fingerprint=${fingerprint}`
      : repoBase
    : ""
  const localhostWarning = isLocalhostUrl(repoBase)
  const setupSteps = [
    { label: "1. ソース追加", detail: "GitHub / manifest URL を登録", done: sourceCount > 0, to: "/sources" },
    { label: "2. アプリ登録", detail: "カタログから選択", done: apps.length > 0, to: "/apps" },
    { label: "3. パッチ選択 & ビルド", detail: "プロファイルを保存して実行", done: builds.length > 0, to: "/patches" },
    { label: "4. F-Droid 登録", detail: "fingerprint 付き URL を配布", done: Boolean(fingerprint && repo?.initialized), to: "/repository" },
  ]
  const setupComplete = setupSteps.every((step) => step.done)

  return (
    <div className="space-y-6">
      <PageHeader
        eyebrow="Overview"
        title="ダッシュボード"
        description="監視対象の状態、直近ビルド、自動適用履歴、F-Droid クライアント登録情報を一覧します。"
        actions={
          <>
            <Button variant="outline" onClick={() => void load(true)} disabled={refreshing}>
              <RefreshCwIcon className={refreshing ? "animate-spin" : undefined} />
              更新
            </Button>
            <Button onClick={() => void runCheck()} disabled={runningCheck}>
              <PlayIcon className={runningCheck ? "animate-pulse" : undefined} />
              今すぐチェック
            </Button>
          </>
        }
      />

      {error ? (
        <div className="rounded-lg border border-red-500/20 bg-red-500/10 px-3 py-2 text-sm text-red-700 dark:text-red-300">
          {error}
        </div>
      ) : null}

      {!loading && !setupComplete ? (
        <Card className="border-primary/15 bg-primary/[0.03]">
          <CardHeader>
            <CardTitle className="flex items-center gap-2 text-base">
              <SparklesIcon className="size-4 text-primary" />
              PatchForge セットアップ
            </CardTitle>
            <CardDescription>上から順に進めると、パッチ済み APK を F-Droid で配布できます。</CardDescription>
          </CardHeader>
          <CardContent>
            <div className="grid gap-2 sm:grid-cols-2 xl:grid-cols-4">
              {setupSteps.map((step) => (
                <Link
                  key={step.label}
                  to={step.to}
                  className={`rounded-xl border px-3 py-3 transition-colors hover:bg-muted/40 ${
                    step.done
                      ? "border-emerald-500/25 bg-emerald-500/5"
                      : "border-border bg-background"
                  }`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-xs font-medium">{step.label}</span>
                    {
                      step.done ? (
                        <span className="text-[11px] font-medium text-emerald-600 dark:text-emerald-400">完了</span>
                      ) : (
                        <span className="text-[11px] text-muted-foreground">未完了</span>
                      )
                    }
                  </div>
                  <p className="mt-1 text-[11px] leading-5 text-muted-foreground">{step.detail}</p>
                </Link>
              ))}
            </div>
          </CardContent>
        </Card>
      ) : null}

      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
        {latest ? (
          <Link to={`/builds?build_id=${latest.id}`} className="block">
            <StatCard
              icon={ActivityIcon}
              label="直近ビルド"
              value={statusLabel(latest.status)}
              hint={`#${latest.id} / ${fmtRelative(latest.created_at ?? latest.started_at)}`}
              tone={latest.status === "failed" ? "bad" : latest.status === "published" ? "good" : "neutral"}
              footer={<StatusBadge status={latest.status} />}
            />
          </Link>
        ) : (
          <StatCard
            icon={ActivityIcon}
            label="直近ビルド"
            value="—"
            hint="ビルド履歴はまだありません"
            tone="neutral"
          />
        )}
        <StatCard
          icon={CalendarClockIcon}
          label="次回自動チェック"
          value={fmtRelative(scheduler?.next_run_at)}
          hint={scheduler?.interval_minutes ? `${scheduler.interval_minutes} 分間隔 / ${monitoredApps} アプリ監視中` : "スケジューラ状態を取得できません"}
          tone="info"
        />
        {failedBuilds.length ? (
          <Link to="/builds?status=failed" className="block">
            <StatCard
              icon={CircleAlertIcon}
              label="失敗ビルド"
              value={failedBuilds.length}
              hint={`最新: #${failedBuilds[0].id}`}
              tone="bad"
              footer={<p className="line-clamp-2 text-xs leading-5 text-red-700 dark:text-red-300">{failedBuilds[0].error || "詳細を確認してください"}</p>}
            />
          </Link>
        ) : (
          <StatCard icon={CircleAlertIcon} label="失敗ビルド" value={0} hint="失敗はありません" tone="good" />
        )}
        <StatCard
          icon={PackageCheckIcon}
          label="監視中アプリ"
          value={monitoredApps}
          hint={`登録 ${apps.length} 件 / 自動ビルド ${activeBuilds.length} 件実行中`}
          tone="neutral"
        />
      </div>

      <div className="grid gap-6 xl:grid-cols-[1.5fr_1fr]">
        <Card>
          <CardHeader className="flex-row items-center justify-between">
            <div>
              <CardTitle>最近のビルド</CardTitle>
              <CardDescription>手動・自動を含む直近の実行履歴</CardDescription>
            </div>
            <Button variant="ghost" size="sm" render={<Link to="/builds" />}>
              すべて表示
              <ArrowUpRightIcon />
            </Button>
          </CardHeader>
          <CardContent className="px-0 pb-0">
            {loading ? (
              <div className="px-4 py-8 text-center text-sm text-muted-foreground">読み込み中...</div>
            ) : builds.length === 0 ? (
              <EmptyState
                icon={ActivityIcon}
                title="ビルド履歴がありません"
                description="プロファイルを保存し、パッチ画面から最初のビルドを実行してください。"
              />
            ) : (
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead className="pl-4">ビルド</TableHead>
                    <TableHead>対象</TableHead>
                    <TableHead>トリガー</TableHead>
                    <TableHead>状態</TableHead>
                    <TableHead className="pr-4 text-right">開始</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {builds.slice(0, 7).map((build) => (
                    <TableRow
                      key={build.id}
                      className="cursor-pointer"
                      onClick={() => navigate(`/builds?build_id=${build.id}`)}
                    >
                      <TableCell className="pl-4 font-mono text-xs">#{build.id}</TableCell>
                      <TableCell>
                        <div className="font-medium">{buildPackageName(build)}</div>
                        <div className="text-xs text-muted-foreground">
                          {build.upstream_version_name ?? "version unknown"}
                        </div>
                      </TableCell>
                      <TableCell><TriggerBadge trigger={build.trigger} /></TableCell>
                      <TableCell><StatusBadge status={build.status} /></TableCell>
                      <TableCell className="pr-4 text-right text-xs text-muted-foreground">
                        {fmtRelative(build.created_at ?? build.started_at)}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            )}
          </CardContent>
        </Card>

        <Card className="overflow-hidden">
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <ServerIcon className="size-4" />
              F-Droid クライアント登録
            </CardTitle>
            <CardDescription>LAN 内の端末にこの URL を追加します</CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            <div className="rounded-xl border bg-muted/30 p-4">
              <div className="flex items-center gap-2 text-xs font-medium text-muted-foreground">
                <ShieldCheckIcon className="size-3.5" />
                Repo URL + fingerprint
              </div>
              <p className="mt-2 break-all font-mono text-xs leading-5">
                {registrationUrl || "リポジトリがまだ初期化されていません"}
              </p>
              <div className="mt-3 flex flex-wrap gap-2">
                <CopyButton value={registrationUrl} label="登録 URL" />
                <CopyButton value={fingerprint} label="指紋" />
              </div>
            </div>

            {localhostWarning ? (
              <div className="rounded-lg border border-amber-500/25 bg-amber-500/10 px-3 py-2 text-[11px] leading-5 text-amber-800 dark:text-amber-200">
                repo URL が localhost / 127.0.0.1 を指しています。LAN 内の端末から接続できないため、サーバーの LAN IP またはホスト名に変更してください。
              </div>
            ) : null}

            {registrationUrl ? (
              <div className="flex justify-center rounded-xl border bg-white p-4">
                <QRCodeSVG value={registrationUrl} size={148} level="M" fgColor="#111827" bgColor="#ffffff" />
              </div>
            ) : null}

            <div className="grid grid-cols-2 gap-3 text-sm">
              <div className="rounded-lg border p-3">
                <p className="text-xs text-muted-foreground">Fingerprint</p>
                <p className="mt-1 break-all font-mono text-[11px]">{fingerprint || "—"}</p>
              </div>
              <div className="rounded-lg border p-3">
                <p className="text-xs text-muted-foreground">公開 APK</p>
                <p className="mt-1 font-heading text-lg font-semibold">{repo?.apk_count ?? 0}</p>
                <p className="text-[11px] text-muted-foreground">{fmtDate(repo?.last_update)}</p>
              </div>
            </div>

            <div className="flex items-center justify-between rounded-lg bg-muted/40 px-3 py-2 text-xs">
              <span className="text-muted-foreground">最終 index 更新</span>
              <span className="font-medium">{fmtRelative(repo?.last_update)}</span>
            </div>

            <Button
              variant="outline"
              className="w-full"
              render={<Link to="/repository" />}
            >
              <ExternalLinkIcon />
              リポジトリ設定を開く
            </Button>
          </CardContent>
        </Card>
      </div>

      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            <SparklesIcon className="size-4 text-violet-500" />
            自動適用の履歴
          </CardTitle>
          <CardDescription>スケジューラが差分を検知して実行したビルド</CardDescription>
        </CardHeader>
        <CardContent className="px-0 pb-0">
          {scheduledBuilds.length === 0 ? (
            <div className="px-4 pb-5 text-sm text-muted-foreground">
              自動適用はまだありません。監視対象アプリと auto_apply プロファイルを有効にすると、差分検知時にここへ記録されます。
            </div>
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead className="pl-4">ビルド</TableHead>
                  <TableHead>アプリ</TableHead>
                  <TableHead>バージョン</TableHead>
                  <TableHead>状態</TableHead>
                  <TableHead className="pr-4 text-right">完了</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {scheduledBuilds.slice(0, 5).map((build) => (
                  <TableRow
                    key={build.id}
                    className="cursor-pointer"
                    onClick={() => navigate(`/builds?build_id=${build.id}`)}
                  >
                    <TableCell className="pl-4 font-mono text-xs">#{build.id}</TableCell>
                    <TableCell>{buildPackageName(build)}</TableCell>
                    <TableCell className="text-xs">{build.upstream_version_name ?? "—"}</TableCell>
                    <TableCell><StatusBadge status={build.status} /></TableCell>
                    <TableCell className="pr-4 text-right text-xs text-muted-foreground">
                      {fmtDate(build.finished_at)}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </CardContent>
      </Card>
    </div>
  )
}
