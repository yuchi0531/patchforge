import {
  FileUpIcon,
  Loader2Icon,
  PackageIcon,
  PencilIcon,
  PlusIcon,
  RefreshCwIcon,
  ShieldCheckIcon,
  SmartphoneIcon,
  UploadIcon,
} from "lucide-react"
import { useEffect, useState } from "react"
import { toast } from "sonner"

import { EmptyState, LoadingBlock } from "@/components/empty-state"
import { PageHeader } from "@/components/page-header"
import { Badge } from "@/components/ui/badge"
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
import { Textarea } from "@/components/ui/textarea"
import { api, ApiError } from "@/lib/api"
import { appVersions, asStringArray, shortHash } from "@/lib/format"
import type { AppItem } from "@/lib/types"

type AppFormState = {
  package_name: string
  display_name: string
  required_input_type: string
  acquisition_source: string
  version_policy: string
  supported_versions: string
  pinned_cert_sha256: string
  enabled: boolean
  auto_patch: boolean
}

const emptyForm: AppFormState = {
  package_name: "",
  display_name: "",
  required_input_type: "APK",
  acquisition_source: "justapk",
  version_policy: "latest_supported",
  supported_versions: "",
  pinned_cert_sha256: "",
  enabled: true,
  auto_patch: true,
}

export function AppsPage() {
  const [apps, setApps] = useState<AppItem[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [dialogOpen, setDialogOpen] = useState(false)
  const [editing, setEditing] = useState<AppItem | null>(null)
  const [form, setForm] = useState<AppFormState>(emptyForm)
  const [saving, setSaving] = useState(false)
  const [busyId, setBusyId] = useState<number | null>(null)
  const [uploadOpen, setUploadOpen] = useState(false)
  const [uploadAppId, setUploadAppId] = useState("")
  const [uploadFile, setUploadFile] = useState<File | null>(null)
  const [uploadVersion, setUploadVersion] = useState("")
  const [uploading, setUploading] = useState(false)

  async function load() {
    const results = await Promise.allSettled([api.apps.list(), api.sources.list()])
    if (results[0].status === "fulfilled") setApps(results[0].value)
    if (results[0].status === "rejected") {
      setError(results[0].reason instanceof Error ? results[0].reason.message : "アプリを読み込めませんでした")
    } else {
      setError(null)
    }
    setLoading(false)
  }

  useEffect(() => {
    void load()
  }, [])

  function openCreate() {
    setEditing(null)
    setForm(emptyForm)
    setDialogOpen(true)
  }

  function openEdit(app: AppItem) {
    setEditing(app)
    setForm({
      package_name: app.package_name,
      display_name: app.display_name ?? "",
      required_input_type: (app.required_input_type || "apk").toUpperCase(),
      acquisition_source: app.acquisition_source || "justapk",
      version_policy: app.version_policy || "latest_supported",
      supported_versions: appVersions(app).join("\n"),
      pinned_cert_sha256: app.pinned_cert_sha256 ?? "",
      enabled: app.enabled,
      auto_patch: app.auto_patch,
    })
    setDialogOpen(true)
  }

  async function saveApp(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!form.package_name.trim()) {
      toast.error("パッケージ ID を入力してください")
      return
    }
    setSaving(true)
    try {
      const payload: Record<string, unknown> = {
        package_name: form.package_name.trim(),
        display_name: form.display_name.trim(),
        required_input_type: form.required_input_type.toLowerCase(),
        acquisition_source: form.acquisition_source,
        version_policy: form.version_policy,
        supported_versions: asStringArray(form.supported_versions),
        pinned_cert_sha256: form.pinned_cert_sha256.trim() || null,
        enabled: form.enabled,
        auto_patch: form.auto_patch,
      }
      if (editing) {
        await api.apps.update(editing.id, payload)
        toast.success("アプリ設定を更新しました")
      } else {
        await api.apps.create(payload)
        toast.success("アプリを追加しました")
      }
      setDialogOpen(false)
      await load()
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : "保存に失敗しました")
    } finally {
      setSaving(false)
    }
  }

  async function toggleApp(app: AppItem, patch: Record<string, unknown>) {
    setBusyId(app.id)
    try {
      await api.apps.update(app.id, patch)
      setApps((current) =>
        current.map((item) => (item.id === app.id ? { ...item, ...patch } : item)),
      )
      toast.success("アプリ設定を更新しました")
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : "更新に失敗しました")
    } finally {
      setBusyId(null)
    }
  }

  function openUpload(app?: AppItem) {
    setUploadAppId(String(app?.id ?? apps[0]?.id ?? ""))
    setUploadFile(null)
    setUploadVersion("")
    setUploadOpen(true)
  }

  async function uploadOriginal(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const appId = Number(uploadAppId)
    if (!appId || !uploadFile) {
      toast.error("アプリと APK / APKM ファイルを選択してください")
      return
    }
    setUploading(true)
    try {
      await api.originals.upload({
        app_id: appId,
        file: uploadFile,
        version_name: uploadVersion.trim() || undefined,
      })
      toast.success("元 APK をアップロードしました。マニフェスト検証後に利用できます。")
      setUploadOpen(false)
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : "アップロードに失敗しました")
    } finally {
      setUploading(false)
    }
  }

  const monitored = apps.filter((app) => app.enabled).length
  const autoPatch = apps.filter((app) => app.auto_patch && app.enabled).length

  return (
    <div className="space-y-6">
      <PageHeader
        eyebrow="Applications"
        title="アプリ"
        description="パッチ対象を登録します。有効なアプリだけが定期監視され、auto_patch と auto_apply が両方有効な場合に自動ビルドされます。"
        actions={
          <>
            <Button variant="outline" onClick={() => void load()}>
              <RefreshCwIcon />
              再読込
            </Button>
            <Button variant="outline" onClick={() => openUpload()}>
              <FileUpIcon />
              APK をアップロード
            </Button>
            <Button onClick={openCreate}>
              <PlusIcon />
              アプリを追加
            </Button>
          </>
        }
      />

      <div className="grid gap-3 sm:grid-cols-3">
        {[
          ["登録アプリ", apps.length, "すべての対象アプリ"],
          ["定期監視", monitored, "enabled = true"],
          ["自動パッチ", autoPatch, "auto_patch = true"],
        ].map(([label, value, hint]) => (
          <Card key={String(label)}>
            <CardContent className="flex items-center gap-3">
              <span className="flex size-9 items-center justify-center rounded-lg bg-muted text-muted-foreground">
                <SmartphoneIcon className="size-4" />
              </span>
              <div>
                <p className="text-xs text-muted-foreground">{label}</p>
                <p className="font-heading text-xl font-semibold">{value}</p>
                <p className="text-[11px] text-muted-foreground">{hint}</p>
              </div>
            </CardContent>
          </Card>
        ))}
      </div>

      <Card>
        <CardHeader>
          <CardTitle>対象アプリ一覧</CardTitle>
          <CardDescription>バージョン方針、入力形式、証明書ピン、自動化スイッチ</CardDescription>
        </CardHeader>
        <CardContent className="px-0 pb-0">
          {loading ? (
            <LoadingBlock />
          ) : error ? (
            <div className="px-4 pb-5 text-sm text-red-600 dark:text-red-400">{error}</div>
          ) : apps.length === 0 ? (
            <EmptyState
              icon={PackageIcon}
              title="アプリが登録されていません"
              description="YouTube などのパッケージ ID を追加し、使用するパッチソースを選択してください。"
              action={<Button onClick={openCreate}><PlusIcon />最初のアプリを追加</Button>}
            />
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead className="pl-4">アプリ</TableHead>
                  <TableHead>入力</TableHead>
                  <TableHead>取得</TableHead>
                  <TableHead>対象バージョン</TableHead>
                  <TableHead>証明書ピン</TableHead>
                  <TableHead>監視</TableHead>
                  <TableHead>自動パッチ</TableHead>
                  <TableHead className="pr-4 text-right">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {apps.map((app) => {
                  const versions = appVersions(app)
                  return (
                    <TableRow key={app.id}>
                      <TableCell className="max-w-[260px] pl-4">
                        <div className="font-medium">{app.display_name || app.package_name}</div>
                        <div className="truncate font-mono text-[11px] text-muted-foreground">{app.package_name}</div>
                        <div className="mt-1">
                          <Badge variant="outline" className="font-mono text-[10px]">{app.version_policy}</Badge>
                        </div>
                      </TableCell>
                      <TableCell><Badge variant="secondary">{(app.required_input_type || "APK").toUpperCase()}</Badge></TableCell>
                      <TableCell className="text-xs">{app.acquisition_source}</TableCell>
                      <TableCell className="max-w-[200px]">
                        {versions.length ? (
                          <div className="flex flex-wrap gap-1">
                            {versions.slice(0, 2).map((version) => (
                              <Badge key={version} variant="outline" className="font-mono text-[10px]">{version}</Badge>
                            ))}
                            {versions.length > 2 ? (
                              <Badge variant="ghost" className="text-[10px]">+{versions.length - 2}</Badge>
                            ) : null}
                          </div>
                        ) : (
                          <span className="text-xs text-muted-foreground">未解決</span>
                        )}
                      </TableCell>
                      <TableCell>
                        {app.pinned_cert_sha256 ? (
                          <div className="flex items-center gap-1.5 text-xs">
                            <ShieldCheckIcon className="size-3.5 text-emerald-500" />
                            <span className="font-mono" title={app.pinned_cert_sha256}>
                              {shortHash(app.pinned_cert_sha256, 6)}
                            </span>
                          </div>
                        ) : (
                          <span className="text-xs text-muted-foreground">未設定</span>
                        )}
                      </TableCell>
                      <TableCell>
                        <Switch
                          checked={app.enabled}
                          disabled={busyId === app.id}
                          onCheckedChange={(checked) => void toggleApp(app, { enabled: checked })}
                        />
                      </TableCell>
                      <TableCell>
                        <Switch
                          checked={app.auto_patch}
                          disabled={busyId === app.id || !app.enabled}
                          onCheckedChange={(checked) => void toggleApp(app, { auto_patch: checked })}
                        />
                      </TableCell>
                      <TableCell className="pr-4 text-right">
                        <div className="flex items-center justify-end gap-1">
                          <Button variant="ghost" size="icon-sm" title="APK アップロード" onClick={() => openUpload(app)}>
                            <UploadIcon />
                          </Button>
                          <Button variant="ghost" size="icon-sm" title="編集" onClick={() => openEdit(app)}>
                            <PencilIcon />
                          </Button>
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

      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            <ShieldCheckIcon className="size-4 text-emerald-500" />
            取得と検証の方針
          </CardTitle>
        </CardHeader>
        <CardContent className="grid gap-3 text-sm leading-6 text-muted-foreground md:grid-cols-3">
          <div className="rounded-lg border bg-muted/20 p-3">
            <p className="font-medium text-foreground">justapk は最新版のみ</p>
            <p className="mt-1">バージョン指定は取得に反映されないため、取得後に base APK のマニフェストで実バージョンを検証します。</p>
          </div>
          <div className="rounded-lg border bg-muted/20 p-3">
            <p className="font-medium text-foreground">APKM / XAPK は手動が確実</p>
            <p className="mt-1">Cloudflare 等で自動取得が失敗する場合は、APK / APKM をアップロードしてビルドに利用します。</p>
          </div>
          <div className="rounded-lg border bg-muted/20 p-3">
            <p className="font-medium text-foreground">証明書ピン</p>
            <p className="mt-1">developer certificate の SHA-256 を固定し、改ざんされた APK をパッチ前に拒否します。</p>
          </div>
        </CardContent>
      </Card>

      <Dialog open={dialogOpen} onOpenChange={setDialogOpen}>
        <DialogContent className="sm:max-w-2xl">
          <DialogHeader>
            <DialogTitle>{editing ? "アプリを編集" : "アプリを追加"}</DialogTitle>
            <DialogDescription>パッケージ ID と入力形式はパッチの互換性判定に使われます。</DialogDescription>
          </DialogHeader>
          <form className="space-y-4" onSubmit={saveApp}>
            <div className="grid gap-4 sm:grid-cols-2">
              <div className="space-y-2">
                <Label htmlFor="app-package">パッケージ ID</Label>
                <Input
                  id="app-package"
                  className="font-mono"
                  placeholder="com.google.android.youtube"
                  value={form.package_name}
                  onChange={(event) => setForm({ ...form, package_name: event.target.value })}
                  disabled={Boolean(editing)}
                  required
                />
              </div>
              <div className="space-y-2">
                <Label htmlFor="app-display">表示名</Label>
                <Input
                  id="app-display"
                  placeholder="YouTube"
                  value={form.display_name}
                  onChange={(event) => setForm({ ...form, display_name: event.target.value })}
                />
              </div>
            </div>
            <div className="grid gap-4 sm:grid-cols-3">
              <div className="space-y-2">
                <Label>入力形式</Label>
                <Select value={form.required_input_type} onValueChange={(value) => setForm({ ...form, required_input_type: value ?? "" })}>
                  <SelectTrigger className="w-full"><SelectValue /></SelectTrigger>
                  <SelectContent>
                    {["APK", "APKM", "XAPK", "APKS"].map((type) => (
                      <SelectItem key={type} value={type}>{type}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              <div className="space-y-2">
                <Label>取得手段</Label>
                <Select value={form.acquisition_source} onValueChange={(value) => setForm({ ...form, acquisition_source: value ?? "" })}>
                  <SelectTrigger className="w-full"><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value="justapk">justapk</SelectItem>
                    <SelectItem value="manual">manual</SelectItem>
                    <SelectItem value="apkeep">apkeep</SelectItem>
                  </SelectContent>
                </Select>
              </div>
              <div className="space-y-2">
                <Label>バージョン方針</Label>
                <Select value={form.version_policy} onValueChange={(value) => setForm({ ...form, version_policy: value ?? "" })}>
                  <SelectTrigger className="w-full"><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value="latest_supported">latest_supported</SelectItem>
                    <SelectItem value="force_latest">force_latest</SelectItem>
                  </SelectContent>
                </Select>
              </div>
            </div>
            <div className="space-y-2">
              <Label htmlFor="app-versions">対象バージョン</Label>
              <Textarea
                id="app-versions"
                rows={3}
                placeholder={"21.47.483\n21.30.216"}
                value={form.supported_versions}
                onChange={(event) => setForm({ ...form, supported_versions: event.target.value })}
              />
              <p className="text-xs text-muted-foreground">改行またはカンマ区切り。list-versions -x の解決結果を上書きできます。</p>
            </div>
            <div className="space-y-2">
              <Label htmlFor="app-cert">証明書 SHA-256 ピン</Label>
              <Input
                id="app-cert"
                className="font-mono"
                placeholder="開発者証明書の SHA-256 (64 hex)"
                value={form.pinned_cert_sha256}
                onChange={(event) => setForm({ ...form, pinned_cert_sha256: event.target.value })}
              />
            </div>
            <div className="flex flex-wrap gap-6 rounded-lg border bg-muted/20 px-4 py-3">
              <label className="flex items-center gap-2 text-sm">
                <Switch checked={form.enabled} onCheckedChange={(checked) => setForm({ ...form, enabled: checked })} />
                定期監視を有効化
              </label>
              <label className="flex items-center gap-2 text-sm">
                <Switch checked={form.auto_patch} onCheckedChange={(checked) => setForm({ ...form, auto_patch: checked })} />
                自動パッチ
              </label>
            </div>
            <DialogFooter>
              <Button type="button" variant="outline" onClick={() => setDialogOpen(false)}>キャンセル</Button>
              <Button type="submit" disabled={saving}>
                {saving ? <Loader2Icon className="animate-spin" /> : null}
                {editing ? "更新" : "追加"}
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>

      <Dialog open={uploadOpen} onOpenChange={setUploadOpen}>
        <DialogContent className="sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>元 APK / APKM をアップロード</DialogTitle>
            <DialogDescription>
              justapk で取得できない場合の保険経路です。アップロード後にマニフェストと証明書を検証します。
            </DialogDescription>
          </DialogHeader>
          <form className="space-y-4" onSubmit={uploadOriginal}>
            <div className="space-y-2">
              <Label>対象アプリ</Label>
              <Select value={uploadAppId} onValueChange={(value) => setUploadAppId(value ?? "")}>
                <SelectTrigger className="w-full">
                  <SelectValue>
                    {(value) => {
                      const app = apps.find((item) => String(item.id) === String(value))
                      return app ? (app.display_name || app.package_name) : "アプリを選択"
                    }}
                  </SelectValue>
                </SelectTrigger>
                <SelectContent>
                  {apps.map((app) => (
                    <SelectItem key={app.id} value={String(app.id)}>
                      {app.display_name || app.package_name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            <div className="space-y-2">
              <Label htmlFor="apk-file">ファイル</Label>
              <Input
                id="apk-file"
                type="file"
                accept=".apk,.apkm,.xapk,.apks"
                onChange={(event) => setUploadFile(event.target.files?.[0] ?? null)}
                required
              />
              {uploadFile ? (
                <p className="text-xs text-muted-foreground">
                  {uploadFile.name} / {(uploadFile.size / 1024 / 1024).toFixed(1)} MB
                </p>
              ) : null}
            </div>
            <div className="space-y-2">
              <Label htmlFor="apk-version">バージョン名（任意）</Label>
              <Input
                id="apk-version"
                placeholder="例: 21.47.483"
                value={uploadVersion}
                onChange={(event) => setUploadVersion(event.target.value)}
              />
            </div>
            <DialogFooter>
              <Button type="button" variant="outline" onClick={() => setUploadOpen(false)}>キャンセル</Button>
              <Button type="submit" disabled={uploading || !apps.length}>
                {uploading ? <Loader2Icon className="animate-spin" /> : <UploadIcon />}
                アップロード
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
    </div>
  )
}
