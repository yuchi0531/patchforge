import {
  FileUpIcon,
  Loader2Icon,
  PackageIcon,
  PackageSearchIcon,
  PlayIcon,
  PencilIcon,
  PlusIcon,
  RefreshCwIcon,
  SearchIcon,
  Settings2Icon,
  ShieldCheckIcon,
  SlidersHorizontalIcon,
  SmartphoneIcon,
  Trash2Icon,
  UploadIcon,
} from "lucide-react"
import { useEffect, useState } from "react"
import { Link, useNavigate } from "react-router-dom"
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
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { Textarea } from "@/components/ui/textarea"
import { api, ApiError } from "@/lib/api"
import { appVersions, asStringArray, shortHash } from "@/lib/format"
import type { AppCatalogEntry, AppItem } from "@/lib/types"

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

function acquisitionLabel(value: string): string {
  switch (value) {
    case "justapk":
      return "justapk（自動取得 / APK・APKM・XAPK 対応）"
    case "manual":
      return "manual（手動アップロード / フォールバック）"
    case "apkeep":
      return "apkeep（任意の補助取得）"
    default:
      return value || "justapk（自動取得）"
  }
}

function inputTypeLabel(value: string): string {
  switch (value.toUpperCase()) {
    case "APK":
      return "APK（単一 APK）"
    case "APKM":
      return "APKM（APKMirror バンドル）"
    case "XAPK":
      return "XAPK（分割バンドル）"
    case "APKS":
      return "APKS（Split APK）"
    default:
      return value
  }
}

function policyLabel(value: string): string {
  return value === "force_latest"
    ? "force_latest（常に最新を強制 / 非推奨）"
    : "latest_supported（サポート対象のみ / 推奨）"
}

export function AppsPage() {
  const navigate = useNavigate()
  const [apps, setApps] = useState<AppItem[]>([])
  const [catalog, setCatalog] = useState<AppCatalogEntry[]>([])
  const [loading, setLoading] = useState(true)
  const [catalogLoading, setCatalogLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [catalogError, setCatalogError] = useState<string | null>(null)
  const [dialogOpen, setDialogOpen] = useState(false)
  const [dialogTab, setDialogTab] = useState("catalog")
  const [catalogSearch, setCatalogSearch] = useState("")
  const [advancedOpen, setAdvancedOpen] = useState(false)
  const [registeringPackage, setRegisteringPackage] = useState<string | null>(null)
  const [editing, setEditing] = useState<AppItem | null>(null)
  const [form, setForm] = useState<AppFormState>(emptyForm)
  const [saving, setSaving] = useState(false)
  const [resolving, setResolving] = useState(false)
  const [pinning, setPinning] = useState(false)
  const [busyId, setBusyId] = useState<number | null>(null)
  const [buildingId, setBuildingId] = useState<number | null>(null)
  const [deleteTarget, setDeleteTarget] = useState<AppItem | null>(null)
  const [deleting, setDeleting] = useState(false)
  const [uploadOpen, setUploadOpen] = useState(false)
  const [uploadAppId, setUploadAppId] = useState("")
  const [uploadFile, setUploadFile] = useState<File | null>(null)
  const [uploadVersion, setUploadVersion] = useState("")
  const [uploading, setUploading] = useState(false)

  async function loadCatalog() {
    setCatalogLoading(true)
    try {
      setCatalog(await api.apps.catalog())
      setCatalogError(null)
    } catch (err) {
      setCatalogError(err instanceof Error ? err.message : "カタログを取得できませんでした")
    } finally {
      setCatalogLoading(false)
    }
  }

  async function load() {
    const [appsResult, catalogResult] = await Promise.allSettled([
      api.apps.list(),
      api.apps.catalog(),
    ])
    if (appsResult.status === "fulfilled") {
      setApps(appsResult.value)
      setError(null)
    } else {
      setError(appsResult.reason instanceof Error ? appsResult.reason.message : "アプリを読み込めませんでした")
    }
    if (catalogResult.status === "fulfilled") {
      setCatalog(catalogResult.value)
      setCatalogError(null)
    } else {
      setCatalogError(catalogResult.reason instanceof Error ? catalogResult.reason.message : "カタログを取得できませんでした")
    }
    setLoading(false)
  }

  useEffect(() => {
    void load()
  }, [])

  function openCreate() {
    setEditing(null)
    setForm(emptyForm)
    setCatalogSearch("")
    setAdvancedOpen(false)
    setDialogTab("catalog")
    setDialogOpen(true)
    void loadCatalog()
  }

  function openEdit(app: AppItem) {
    setEditing(app)
    setAdvancedOpen(true)
    setDialogTab("manual")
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

  function prefillFromCatalog(entry: AppCatalogEntry) {
    if (entry.registered && entry.app_id) {
      const registered = apps.find((app) => app.id === entry.app_id)
      if (registered) {
        openEdit(registered)
        return
      }
    }
    setEditing(null)
    setAdvancedOpen(true)
    setForm({
      ...emptyForm,
      package_name: entry.package_name,
      display_name: entry.display_name || entry.package_name,
      required_input_type: (entry.required_input_type || "APK").toUpperCase(),
      supported_versions: entry.supported_versions.join("\n"),
    })
    setDialogTab("manual")
  }

  function patchAction(appId: number) {
    return { label: "パッチを設定する", onClick: () => navigate(`/patches?app_id=${appId}`) }
  }

  async function registerCatalogApp(entry: AppCatalogEntry) {
    if (entry.registered) return
    setRegisteringPackage(entry.package_name)
    try {
      const created = await api.apps.create({
        package_name: entry.package_name,
        display_name: entry.display_name || entry.package_name,
        required_input_type: (entry.required_input_type || "APK").toLowerCase(),
        acquisition_source: "justapk",
        supported_versions: entry.supported_versions,
        pinned_cert_sha256: null,
        version_policy: "latest_supported",
        enabled: true,
        auto_patch: true,
      })
      toast.success(`${created.display_name || created.package_name} を登録しました`, {
        action: patchAction(created.id),
      })
      setDialogOpen(false)
      await load()
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : "アプリを登録できませんでした")
    } finally {
      setRegisteringPackage(null)
    }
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
        const created = await api.apps.create(payload)
        toast.success("アプリを追加しました", { action: patchAction(created.id) })
      }
      setDialogOpen(false)
      await load()
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : "保存に失敗しました")
    } finally {
      setSaving(false)
    }
  }

  async function deleteApp() {
    if (!deleteTarget) return
    setDeleting(true)
    try {
      await api.apps.delete(deleteTarget.id)
      toast.success(`${deleteTarget.display_name || deleteTarget.package_name} を削除しました`)
      setDeleteTarget(null)
      await load()
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : "アプリを削除できませんでした")
    } finally {
      setDeleting(false)
    }
  }

  async function resolveVersions() {
    if (!editing) {
      toast.info("アプリを保存した後にバージョンを解決できます")
      return
    }
    setResolving(true)
    try {
      const result = await api.apps.resolveVersions(editing.id)
      const versions = result.versions.map((item) => item.version).filter(Boolean)
      if (versions.length) {
        setForm((current) => ({ ...current, supported_versions: versions.join("\n") }))
      }
      if (result.detail) {
        toast.error(result.detail)
      } else if (result.service_available) {
        toast.success(`${versions.length} 件の対象バージョンを解決しました`)
      } else {
        toast.error("バージョン解決サービスを利用できません")
      }
      await load()
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : "バージョンを解決できませんでした")
    } finally {
      setResolving(false)
    }
  }

  async function pinCertificate() {
    if (!editing) {
      toast.info("アプリを保存した後に証明書を取得できます")
      return
    }
    setPinning(true)
    try {
      const result = await api.apps.verifyCert(editing.id)
      const refreshed = await api.apps.get(editing.id)
      setForm((current) => ({ ...current, pinned_cert_sha256: refreshed.pinned_cert_sha256 ?? "" }))
      toast.success(result.message ?? "証明書ピンを更新しました")
      await load()
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : "証明書ピンを取得できませんでした")
    } finally {
      setPinning(false)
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

  async function buildNow(app: AppItem) {
    setBuildingId(app.id)
    try {
      const appProfile = await api.apps.ensureProfile(app.id)
      const result = await api.builds.start({ profile_id: appProfile.id })
      toast.success(`${app.display_name || app.package_name} のビルドを開始しました`, {
        action: {
          label: "ログを見る",
          onClick: () => navigate(`/builds?build_id=${result.build_id}`),
        },
      })
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : "ビルドを開始できませんでした")
    } finally {
      setBuildingId(null)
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
      const result = await api.originals.upload({
        app_id: appId,
        file: uploadFile,
        version_name: uploadVersion.trim() || undefined,
      })
      toast.success("元 APK / APKM をアップロードしました。マニフェスト検証後に利用できます。")
      if (result.warnings?.length) {
        toast.warning(result.warnings.join(" / "))
      }
      setUploadOpen(false)
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : "アップロードに失敗しました")
    } finally {
      setUploading(false)
    }
  }

  const monitored = apps.filter((app) => app.enabled).length
  const autoPatch = apps.filter((app) => app.auto_patch && app.enabled).length
  const search = catalogSearch.trim().toLowerCase()
  const filteredCatalog = catalog.filter((entry) => {
    if (!search) return true
    return (
      entry.package_name.toLowerCase().includes(search) ||
      entry.display_name.toLowerCase().includes(search) ||
      entry.sources.some((source) => source.source_name.toLowerCase().includes(search))
    )
  })

  function renderManualForm() {
    return (
      <form className="space-y-4" onSubmit={saveApp}>
        <div className="grid gap-4 sm:grid-cols-2">
          <div className="space-y-2">
            <Label htmlFor="app-package">パッケージ名</Label>
            <Input
              id="app-package"
              className="font-mono"
              placeholder="com.google.android.youtube"
              value={form.package_name}
              onChange={(event) => setForm({ ...form, package_name: event.target.value })}
              disabled={Boolean(editing)}
              required
            />
            <p className="text-xs text-muted-foreground">Android の applicationId。カタログ選択なら自動入力されます。</p>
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

        <details
          className="rounded-xl border bg-muted/15"
          open={advancedOpen || Boolean(editing)}
          onToggle={(event) => setAdvancedOpen(event.currentTarget.open)}
        >
          <summary className="flex cursor-pointer items-center gap-2 px-3 py-2.5 text-sm font-medium select-none">
            <Settings2Icon className="size-4 text-muted-foreground" />
            詳細設定
            <span className="text-xs font-normal text-muted-foreground">
              入力形式・取得手段・バージョン方針・対象バージョン・証明書
            </span>
          </summary>
          <div className="space-y-4 border-t p-3">
            <div className="grid gap-4 md:grid-cols-2">
              <div className="space-y-2">
                <Label>入力形式</Label>
                <Select
                  value={form.required_input_type}
                  onValueChange={(value) =>
                    setForm((current) => ({
                      ...current,
                      required_input_type: value ?? current.required_input_type,
                      acquisition_source: current.acquisition_source || "justapk",
                    }))
                  }
                >
                  <SelectTrigger className="w-full">
                    <SelectValue>{(value) => inputTypeLabel(String(value ?? "APK"))}</SelectValue>
                  </SelectTrigger>
                  <SelectContent>
                    {["APK", "APKM", "XAPK", "APKS"].map((type) => (
                      <SelectItem key={type} value={type}>{inputTypeLabel(type)}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                <p className="text-xs text-muted-foreground">APKM 必須アプリは APKM / XAPK を選びます。取得は justapk が自動で行います。</p>
              </div>
              <div className="space-y-2">
                <Label>取得手段</Label>
                <Select value={form.acquisition_source} onValueChange={(value) => setForm({ ...form, acquisition_source: value ?? "justapk" })}>
                  <SelectTrigger className="w-full">
                    <SelectValue>{(value) => acquisitionLabel(String(value ?? "justapk"))}</SelectValue>
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="justapk">{acquisitionLabel("justapk")}</SelectItem>
                    <SelectItem value="manual">{acquisitionLabel("manual")}</SelectItem>
                    <SelectItem value="apkeep">{acquisitionLabel("apkeep")}</SelectItem>
                  </SelectContent>
                </Select>
                <p className="text-xs text-muted-foreground">APKM でも既定は justapk の自動取得。手動は取得失敗時のフォールバックです。</p>
              </div>
            </div>

            <div className="space-y-2">
              <Label>バージョン方針</Label>
              <Select value={form.version_policy} onValueChange={(value) => setForm({ ...form, version_policy: value ?? "latest_supported" })}>
                <SelectTrigger className="w-full">
                  <SelectValue>{(value) => policyLabel(String(value ?? "latest_supported"))}</SelectValue>
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="latest_supported">{policyLabel("latest_supported")}</SelectItem>
                  <SelectItem value="force_latest">{policyLabel("force_latest")}</SelectItem>
                </SelectContent>
              </Select>
              <p className="text-xs text-muted-foreground">
                latest_supported はパッチが対応するバージョンのみをビルドします。force_latest は互換性チェックを飛ばすため常用しないでください。
              </p>
            </div>

            <div className="rounded-lg border border-sky-500/20 bg-sky-500/8 px-3 py-2 text-xs leading-5 text-sky-800 dark:text-sky-200">
              入力形式を <code>APKM</code> / <code>XAPK</code> / <code>APKS</code> に切り替えても、取得手段の既定は
              <code className="mx-1">justapk</code>（自動取得）のままです。分割バンドルは自動でマージされます。
            </div>

            <div className="space-y-2">
              <div className="flex items-center justify-between gap-2">
                <Label htmlFor="app-versions">対象バージョン</Label>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  disabled={!editing || resolving}
                  onClick={() => void resolveVersions()}
                >
                  {resolving ? <Loader2Icon className="animate-spin" /> : <RefreshCwIcon />}
                  解決
                </Button>
              </div>
              <Textarea
                id="app-versions"
                rows={3}
                placeholder={"21.47.483\n21.30.216"}
                value={form.supported_versions}
                onChange={(event) => setForm({ ...form, supported_versions: event.target.value })}
              />
              <p className="text-xs text-muted-foreground">改行またはカンマ区切り。カタログ値を上書きできます。</p>
            </div>

            <div className="space-y-2">
              <div className="flex items-center justify-between gap-2">
                <Label htmlFor="app-cert">証明書 SHA-256 ピン</Label>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  disabled={!editing || pinning}
                  onClick={() => void pinCertificate()}
                >
                  {pinning ? <Loader2Icon className="animate-spin" /> : <ShieldCheckIcon />}
                  最新 original から取得
                </Button>
              </div>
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
          </div>
        </details>

        <DialogFooter>
          <Button type="button" variant="outline" onClick={() => setDialogOpen(false)}>キャンセル</Button>
          <Button type="submit" disabled={saving}>
            {saving ? <Loader2Icon className="animate-spin" /> : <PlusIcon />}
            {editing ? "更新" : "登録"}
          </Button>
        </DialogFooter>
      </form>
    )
  }

  return (
    <div className="space-y-6">
      <PageHeader
        eyebrow="Applications"
        title="アプリ"
        description="パッチソースのカタログから選ぶか、手動でパッケージを登録します。有効なアプリだけが定期監視されます。"
        actions={
          <>
            <Button variant="outline" onClick={() => void load()}>
              <RefreshCwIcon />
              再読込
            </Button>
            <Button variant="outline" onClick={() => openUpload()}>
              <FileUpIcon />
              APK / APKM をアップロード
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
          <CardDescription>対象バージョン、入力形式、証明書ピン、監視 / 自動パッチ</CardDescription>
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
              description="パッチソースのカタログから YouTube などを選ぶか、手動でパッケージ名を入力してください。"
              action={<Button onClick={openCreate}><PackageSearchIcon />カタログから登録</Button>}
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
                      <TableCell className="text-xs">
                        {app.acquisition_source === "justapk"
                          ? "justapk / 自動取得"
                          : app.acquisition_source === "manual"
                            ? "manual / 手動"
                            : app.acquisition_source === "apkeep"
                              ? "apkeep / 補助取得"
                              : app.acquisition_source}
                      </TableCell>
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
                        {!app.enabled ? (
                          <p className="mt-1 text-[10px] text-amber-600 dark:text-amber-400">監視を有効にすると変更できます</p>
                        ) : null}
                      </TableCell>
                      <TableCell className="pr-4 text-right">
                        <div className="flex items-center justify-end gap-1">
                          <Button
                            size="sm"
                            variant="outline"
                            render={<Link to={`/patches?app_id=${app.id}`} />}
                          >
                            <SlidersHorizontalIcon />
                            パッチ設定
                          </Button>
                          <Button
                            size="sm"
                            onClick={() => void buildNow(app)}
                            disabled={buildingId === app.id}
                          >
                            {buildingId === app.id ? <Loader2Icon className="animate-spin" /> : <PlayIcon />}
                            ビルド
                          </Button>
                          <Button variant="ghost" size="icon-sm" title="APK / APKM アップロード" onClick={() => openUpload(app)}>
                            <UploadIcon />
                          </Button>
                          <Button variant="ghost" size="icon-sm" title="編集" onClick={() => openEdit(app)}>
                            <PencilIcon />
                          </Button>
                          <Button variant="ghost" size="icon-sm" title="削除" onClick={() => setDeleteTarget(app)}>
                            <Trash2Icon />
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
            <p className="font-medium text-foreground">APKM 必須アプリも自動取得</p>
            <p className="mt-1">
              X / Instagram / Reddit などの APKM 必須アプリも、<code>justapk --no-convert</code> の
              複数ソース自動フォールバックで <code>.xapk</code> / <code>.apkm</code> /{" "}
              <code>.apks</code> 分割バンドルを自動取得し、パッチ CLI が自動マージします。
              手動アップロードは任意のフォールバック手段です。
            </p>
          </div>
          <div className="rounded-lg border bg-muted/20 p-3">
            <p className="font-medium text-foreground">証明書ピン</p>
            <p className="mt-1">developer certificate の SHA-256 を固定し、改ざんされた APK をパッチ前に拒否します。</p>
          </div>
        </CardContent>
      </Card>

      <Dialog open={dialogOpen} onOpenChange={setDialogOpen}>
        <DialogContent className="max-h-[88vh] overflow-y-auto sm:max-w-3xl">
          <DialogHeader>
            <DialogTitle>{editing ? "アプリを編集" : "アプリを追加"}</DialogTitle>
            <DialogDescription>
              {editing
                ? "保存済みアプリの設定を更新します。"
                : "カタログから選ぶのが推奨です。手動入力もできます。"}
            </DialogDescription>
          </DialogHeader>

          {editing ? (
            renderManualForm()
          ) : (
            <Tabs value={dialogTab} onValueChange={setDialogTab} className="gap-4">
              <TabsList className="w-full">
                <TabsTrigger value="catalog" className="flex-1">
                  <PackageSearchIcon />
                  カタログから選択（推奨）
                </TabsTrigger>
                <TabsTrigger value="manual" className="flex-1">
                  <PencilIcon />
                  手動入力
                </TabsTrigger>
              </TabsList>

              <TabsContent value="catalog" className="space-y-3">
                <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
                  <div className="relative flex-1">
                    <SearchIcon className="pointer-events-none absolute top-1/2 left-3 size-4 -translate-y-1/2 text-muted-foreground" />
                    <Input
                      className="pl-9"
                      placeholder="アプリ名・パッケージ・ソース名で検索"
                      value={catalogSearch}
                      onChange={(event) => setCatalogSearch(event.target.value)}
                    />
                  </div>
                  <Button variant="outline" size="sm" onClick={() => void loadCatalog()} disabled={catalogLoading}>
                    <RefreshCwIcon className={catalogLoading ? "animate-spin" : undefined} />
                    カタログ再取得
                  </Button>
                </div>

                {catalogLoading ? (
                  <LoadingBlock label="パッチカタログを読み込み中..." />
                ) : catalogError ? (
                  <div className="rounded-lg border border-red-500/20 bg-red-500/10 px-3 py-2 text-sm text-red-700 dark:text-red-300">
                    {catalogError}
                  </div>
                ) : filteredCatalog.length === 0 ? (
                  <EmptyState
                    icon={PackageSearchIcon}
                    title={catalog.length ? "検索条件に一致するアプリがありません" : "カタログが空です"}
                    description={
                      catalog.length
                        ? "検索キーワードを変更してください。"
                        : "先にパッチソースを追加し、リフレッシュしてカタログを取得してください。"
                    }
                    action={<Button variant="outline" render={<Link to="/sources" />}>パッチソースを開く</Button>}
                  />
                ) : (
                  <div className="max-h-[55vh] space-y-2 overflow-y-auto pr-1">
                    {filteredCatalog.map((entry) => (
                      <div key={entry.package_name} className="rounded-xl border bg-card/60 p-3">
                        <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
                          <div className="min-w-0 space-y-1">
                            <div className="flex flex-wrap items-center gap-2">
                              <span className="font-medium">{entry.display_name || entry.package_name}</span>
                              <Badge variant="outline" className="font-mono text-[10px]">{entry.package_name}</Badge>
                              <Badge variant="secondary">{entry.required_input_type}</Badge>
                              {entry.registered ? (
                                <Badge className="bg-emerald-500/10 text-emerald-700 dark:text-emerald-300" variant="outline">
                                  登録済み
                                </Badge>
                              ) : null}
                            </div>
                            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-muted-foreground">
                              <span>{entry.patch_count} patches</span>
                              {entry.supported_versions.length ? (
                                <span className="font-mono">
                                  {entry.supported_versions.slice(0, 2).join(" / ")}
                                  {entry.supported_versions.length > 2 ? ` +${entry.supported_versions.length - 2}` : ""}
                                </span>
                              ) : (
                                <span>versions 未解決</span>
                              )}
                            </div>
                            <div className="flex flex-wrap gap-1">
                              {entry.sources.map((source) => (
                                <Badge key={source.source_id} variant="ghost" className="text-[10px]">
                                  {source.source_name} {source.bundle_version ? `v${source.bundle_version}` : ""} · {source.patch_count}
                                </Badge>
                              ))}
                            </div>
                          </div>
                          <div className="flex shrink-0 flex-wrap gap-2">
                            {entry.registered && entry.app_id ? (
                              <Button size="sm" variant="outline" render={<Link to={`/patches?app_id=${entry.app_id}`} />}>
                                <SlidersHorizontalIcon />
                                パッチ設定
                              </Button>
                            ) : (
                              <Button
                                size="sm"
                                disabled={registeringPackage === entry.package_name}
                                onClick={() => void registerCatalogApp(entry)}
                              >
                                {registeringPackage === entry.package_name ? <Loader2Icon className="animate-spin" /> : <PlusIcon />}
                                登録
                              </Button>
                            )}
                            <Button size="sm" variant="ghost" onClick={() => prefillFromCatalog(entry)}>
                              <PencilIcon />
                              {entry.registered ? "編集" : "詳細を編集"}
                            </Button>
                          </div>
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </TabsContent>

              <TabsContent value="manual">
                {renderManualForm()}
              </TabsContent>
            </Tabs>
          )}
        </DialogContent>
      </Dialog>

      <Dialog open={uploadOpen} onOpenChange={setUploadOpen}>
        <DialogContent className="sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>元 APK / APKM をアップロード</DialogTitle>
            <DialogDescription>
              justapk の自動取得が失敗した場合の任意フォールバックです。アップロード後にマニフェストと証明書を検証します。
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

      <AlertDialog open={Boolean(deleteTarget)} onOpenChange={(open) => { if (!open) setDeleteTarget(null) }}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogMedia className="bg-red-500/10 text-red-600">
              <Trash2Icon />
            </AlertDialogMedia>
            <AlertDialogTitle>アプリを削除</AlertDialogTitle>
            <AlertDialogDescription>
              {deleteTarget?.display_name || deleteTarget?.package_name} を削除します。関連するパッチ設定・ビルド履歴も削除されます。
              この操作は取り消せません。
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>キャンセル</AlertDialogCancel>
            <AlertDialogAction onClick={() => void deleteApp()} disabled={deleting}>
              {deleting ? <Loader2Icon className="animate-spin" /> : null}
              削除する
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}
