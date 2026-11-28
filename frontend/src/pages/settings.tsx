import {
  DatabaseIcon,
  HardDriveIcon,
  Loader2Icon,
  RefreshCwIcon,
  SaveIcon,
  TerminalIcon,
  TimerIcon,
  ZapIcon,
} from "lucide-react"
import { useEffect, useState } from "react"
import { toast } from "sonner"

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
import { api, ApiError } from "@/lib/api"
import { fmtBytes } from "@/lib/format"
import type { SettingsData } from "@/lib/types"

export function SettingsPage() {
  const [settings, setSettings] = useState<SettingsData>({})
  const [loading, setLoading] = useState(true)
  const [interval, setIntervalValue] = useState("360")
  const [savingInterval, setSavingInterval] = useState(false)
  const [testing, setTesting] = useState(false)
  const [testResult, setTestResult] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  async function load(showToast = false) {
    try {
      const data = await api.settings.get()
      setSettings(data)
      const configuredInterval =
        data.default_check_interval_minutes ??
        data.scheduler_interval_minutes ??
        data.check_interval_minutes ??
        360
      setIntervalValue(String(configuredInterval))
      setError(null)
      if (showToast) toast.success("設定を更新しました")
    } catch (err) {
      setError(err instanceof Error ? err.message : "設定を読み込めませんでした")
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void load()
  }, [])

  async function saveInterval(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const value = Number(interval)
    if (!Number.isFinite(value) || value < 15) {
      toast.error("チェック間隔は 15 分以上で指定してください")
      return
    }
    setSavingInterval(true)
    try {
      await api.settings.update({ default_check_interval_minutes: value })
      toast.success("既定チェック間隔を保存しました")
      await load()
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : "保存に失敗しました")
    } finally {
      setSavingInterval(false)
    }
  }

  async function testJustapk() {
    setTesting(true)
    setTestResult(null)
    try {
      const result = (await api.settings.testJustapk()) as Record<string, unknown>
      setTestResult(JSON.stringify(result, null, 2))
      if (result.ok === false) {
        toast.error("justapk CLI は未検出です。サーバー環境を確認してください")
      } else {
        toast.success("justapk の疎通確認に成功しました")
      }
    } catch (err) {
      const message = err instanceof ApiError ? err.message : "justapk の疎通確認に失敗しました"
      setTestResult(message)
      toast.error(message)
    } finally {
      setTesting(false)
    }
  }

  const used = settings.disk_used_bytes ?? null
  const total = settings.disk_total_bytes ?? null
  const usedPercent = used !== null && total ? Math.min(100, Math.round((used / total) * 100)) : null
  const justapkAvailable = settings.justapk_available

  return (
    <div className="space-y-6">
      <PageHeader
        eyebrow="Settings"
        title="設定"
        description="スケジューラの既定間隔、ディスク使用量、justapk の接続状態を管理します。"
        actions={
          <Button variant="outline" onClick={() => void load(true)} disabled={loading}>
            <RefreshCwIcon className={loading ? "animate-spin" : undefined} />
            再読込
          </Button>
        }
      />

      {error ? (
        <div className="rounded-lg border border-red-500/20 bg-red-500/10 px-3 py-2 text-sm text-red-700 dark:text-red-300">
          {error}
        </div>
      ) : null}

      <div className="grid gap-4 lg:grid-cols-3">
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <TimerIcon className="size-4" />
              既定チェック間隔
            </CardTitle>
            <CardDescription>監視対象アプリを巡回する間隔</CardDescription>
          </CardHeader>
          <CardContent>
            <form className="space-y-3" onSubmit={saveInterval}>
              <div className="space-y-2">
                <Label htmlFor="check-interval">分</Label>
                <Input
                  id="check-interval"
                  type="number"
                  min={15}
                  value={interval}
                  onChange={(event) => setIntervalValue(event.target.value)}
                />
              </div>
              <Button type="submit" className="w-full" disabled={savingInterval}>
                {savingInterval ? <Loader2Icon className="animate-spin" /> : <SaveIcon />}
                保存
              </Button>
            </form>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <HardDriveIcon className="size-4" />
              ディスク使用量
            </CardTitle>
            <CardDescription>data ディレクトリ</CardDescription>
          </CardHeader>
          <CardContent className="space-y-3">
            <p className="font-heading text-2xl font-semibold">{fmtBytes(used)}</p>
            {total ? (
              <>
                <div className="h-2 overflow-hidden rounded-full bg-muted">
                  <div className="h-full rounded-full bg-primary" style={{ width: `${usedPercent ?? 0}%` }} />
                </div>
                <p className="text-xs text-muted-foreground">
                  {usedPercent}% / {fmtBytes(total)}
                </p>
              </>
            ) : (
              <p className="text-xs text-muted-foreground">容量情報はサーバーから取得できません。</p>
            )}
            <div className="rounded-lg border bg-muted/20 px-3 py-2 text-[11px] text-muted-foreground">
              <DatabaseIcon className="mr-1 inline size-3.5" />
              {settings.data_dir ? String(settings.data_dir) : "data/"}
            </div>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <ZapIcon className="size-4" />
              ランタイム状態
            </CardTitle>
            <CardDescription>取得ツールと実行環境</CardDescription>
          </CardHeader>
          <CardContent className="space-y-2 text-sm">
            <div className="flex items-center justify-between rounded-lg border px-3 py-2">
              <span className="text-muted-foreground">justapk</span>
              <span className="flex items-center gap-1.5 text-xs font-medium">
                {justapkAvailable === false ? "未検出" : justapkAvailable === true ? "利用可能" : "未確認"}
              </span>
            </div>
            <div className="flex items-center justify-between rounded-lg border px-3 py-2">
              <span className="text-muted-foreground">バージョン</span>
              <span className="font-mono text-xs">{String(settings.justapk_version ?? "—")}</span>
            </div>
            <div className="flex items-center justify-between rounded-lg border px-3 py-2">
              <span className="text-muted-foreground">実行モード</span>
              <span className="text-xs font-medium">LAN 内 / ローカル管理</span>
            </div>
          </CardContent>
        </Card>
      </div>

      <div className="grid gap-6">
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <TerminalIcon className="size-4" />
              justapk 疎通確認
            </CardTitle>
            <CardDescription>取得元の一覧 / パッケージ情報の確認</CardDescription>
          </CardHeader>
          <CardContent className="space-y-3">
            <p className="text-sm leading-6 text-muted-foreground">
              justapk の CLI とソース接続を確認します。取得は常に <code>--no-convert</code> で行い、実際のバージョンはダウンロード後に検証します。
            </p>
            <Button variant="outline" onClick={() => void testJustapk()} disabled={testing}>
              {testing ? <Loader2Icon className="animate-spin" /> : <ZapIcon />}
              疎通テスト
            </Button>
            {testResult ? (
              <pre className="max-h-64 overflow-auto rounded-lg bg-zinc-950 p-3 font-mono text-[11px] leading-5 whitespace-pre-wrap text-zinc-200">
                {testResult}
              </pre>
            ) : null}
            <Separator />
            <div className="text-[11px] leading-5 text-muted-foreground">
              <p>justapk version: {String(settings.justapk_version ?? "—")}</p>
              <p>data dir: {String(settings.data_dir ?? "data/")}</p>
            </div>
          </CardContent>
        </Card>
      </div>
    </div>
  )
}
