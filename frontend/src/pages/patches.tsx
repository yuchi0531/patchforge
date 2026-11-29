import {
  AlertTriangleIcon,
  ChevronDownIcon,
  ChevronRightIcon,
  FilterIcon,
  HammerIcon,
  Loader2Icon,
  PlusIcon,
  RotateCcwIcon,
  SaveIcon,
  SearchIcon,
  SlidersHorizontalIcon,
  SparklesIcon,
} from "lucide-react"
import { useEffect, useMemo, useState } from "react"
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
import { Checkbox } from "@/components/ui/checkbox"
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
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { api, ApiError } from "@/lib/api"
import { asNumberArray, asStringArray } from "@/lib/format"
import type {
  AppItem,
  CatalogResponse,
  CatalogSource,
  OptionsBundle,
  PatchSource,
  ProfileItem,
} from "@/lib/types"

type PatchRow = {
  name: string
  description: string
  category: string
  defaultEnabled: boolean
  enabled: boolean
  options: {
    key: string
    title: string
    description: string
    type: string
    values: string[]
    default: unknown
  }[]
  values: Record<string, unknown>
}

type ProfileForm = {
  app_id: string
  name: string
  sources: number[]
  output_package_id: string
  auto_apply: boolean
  force: boolean
}

type PendingMultiSource = {
  kind: "source" | "create"
  sourceIds: number[]
}

export function PatchesPage() {
  const [apps, setApps] = useState<AppItem[]>([])
  const [sources, setSources] = useState<PatchSource[]>([])
  const [profiles, setProfiles] = useState<ProfileItem[]>([])
  const [selectedProfileId, setSelectedProfileId] = useState<number | null>(null)
  const [profile, setProfile] = useState<ProfileItem | null>(null)
  const [options, setOptions] = useState<OptionsBundle[]>([])
  const [patchRows, setPatchRows] = useState<Record<number, PatchRow[]>>({})
  const [selectedSources, setSelectedSources] = useState<number[]>([])
  const [activeSource, setActiveSource] = useState("")
  const [search, setSearch] = useState("")
  const [category, setCategory] = useState("all")
  const [expanded, setExpanded] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [profileLoading, setProfileLoading] = useState(false)
  const [saving, setSaving] = useState(false)
  const [building, setBuilding] = useState(false)
  const [createOpen, setCreateOpen] = useState(false)
  const [createSaving, setCreateSaving] = useState(false)
  const [profileForm, setProfileForm] = useState<ProfileForm>({
    app_id: "",
    name: "default",
    sources: [],
    output_package_id: "",
    auto_apply: false,
    force: false,
  })
  const [pendingMulti, setPendingMulti] = useState<PendingMultiSource | null>(null)
  const [resetOpen, setResetOpen] = useState(false)
  const [baseError, setBaseError] = useState<string | null>(null)

  async function loadBase() {
    const [appsResult, sourcesResult, profilesResult] = await Promise.allSettled([
      api.apps.list(),
      api.sources.list(),
      api.profiles.list(),
    ])
    if (appsResult.status === "fulfilled") setApps(appsResult.value)
    if (sourcesResult.status === "fulfilled") setSources(sourcesResult.value)
    if (profilesResult.status === "fulfilled") {
      setProfiles(profilesResult.value)
      if (!selectedProfileId && profilesResult.value.length) {
        setSelectedProfileId(profilesResult.value[0].id)
      }
    }
    const failures = [appsResult, sourcesResult, profilesResult].filter(
      (result) => result.status === "rejected",
    )
    if (failures.length) {
      const first = failures[0] as PromiseRejectedResult
      setBaseError(first.reason instanceof Error ? first.reason.message : "プロファイル情報の一部を取得できませんでした")
    } else {
      setBaseError(null)
    }
    setLoading(false)
  }

  useEffect(() => {
    void loadBase()
  }, [])

  useEffect(() => {
    if (!selectedProfileId) {
      setProfile(null)
      setPatchRows({})
      setOptions([])
      setSelectedSources([])
      return
    }
    let active = true
    setProfileLoading(true)
    void loadProfile(selectedProfileId)
      .catch((error) => {
        if (!active) return
        toast.error(error instanceof ApiError ? error.message : "プロファイルを読み込めませんでした")
      })
      .finally(() => {
        if (active) setProfileLoading(false)
      })
    return () => {
      active = false
    }
  }, [selectedProfileId])

  async function loadProfile(id: number) {
    const profileData = await api.profiles.get(id)
    const sourceIds = asNumberArray(profileData.enabled_sources ?? profileData.enabled_sources_json)
    const app = apps.find((item) => item.id === profileData.app_id)
    const [optionsResult, catalogResult] = await Promise.allSettled([
      api.profiles.options(id),
      app ? api.patches.catalog({ package: app.package_name }) : Promise.resolve({ sources: [] }),
    ])
    const optionBundles = optionsResult.status === "fulfilled" ? optionsResult.value : []
    const catalogData = catalogResult.status === "fulfilled" ? catalogResult.value : { sources: [] }
    const rows = buildPatchRows(sourceIds, sources, catalogData, optionBundles)
    setProfile(profileData)
    setSelectedSources(sourceIds)
    setOptions(optionBundles)
    setPatchRows(rows)
    setActiveSource(sourceIds[0] ? String(sourceIds[0]) : "")
    setExpanded(null)
    setCategory("all")
    setSearch("")
  }

  function buildPatchRows(
    sourceIds: number[],
    sourceList: PatchSource[],
    catalogData: CatalogResponse,
    optionBundles: OptionsBundle[],
  ): Record<number, PatchRow[]> {
    const result: Record<number, PatchRow[]> = {}
    const catalogById = new Map<number, CatalogSource>()
    const looseCatalogs: CatalogSource[] = []
    for (const source of catalogData.sources) {
      if (sourceIds.includes(source.source_id)) catalogById.set(source.source_id, source)
      else looseCatalogs.push(source)
    }

    const optionsById = new Map<number, Record<string, { enabled: boolean; options: Record<string, unknown> }>>()
    optionBundles.forEach((bundle, index) => {
      let sourceId = bundle.source_id
      if (!sourceId) {
        const label = bundle.meta?.source?.toLowerCase() ?? ""
        sourceId = sourceIds.find((id) => {
          const source = sourceList.find((item) => item.id === id)
          if (!source) return false
          return (
            label === source.name.toLowerCase() ||
            label.includes(source.name.toLowerCase()) ||
            label === String(source.id) ||
            label.includes(`source-${source.id}`)
          )
        })
      }
      if (!sourceId) sourceId = sourceIds[index]
      if (sourceId) optionsById.set(sourceId, bundle.patches)
    })

    sourceIds.forEach((sourceId, index) => {
      let catalogSource = catalogById.get(sourceId)
      if (!catalogSource && sourceIds.length === 1) catalogSource = looseCatalogs[0]
      if (!catalogSource && catalogData.sources.length === sourceIds.length) {
        catalogSource = catalogData.sources[index]
      }
      const selections = optionsById.get(sourceId) ?? {}
      const rows: PatchRow[] = []

      for (const patch of catalogSource?.patches ?? []) {
        const selection = selections[patch.name]
        const values: Record<string, unknown> = { ...(selection?.options ?? {}) }
        for (const option of patch.options) {
          if (!(option.key in values)) values[option.key] = option.default
        }
        rows.push({
          name: patch.name,
          description: patch.description,
          category: patch.category || "Uncategorized",
          defaultEnabled: patch.default,
          enabled: selection ? selection.enabled : patch.default,
          options: patch.options.map((option) => ({
            key: option.key,
            title: option.title || option.key,
            description: option.description,
            type: option.type,
            values: asStringArray(option.values),
            default: option.default,
          })),
          values,
        })
      }

      if (!rows.length) {
        for (const [name, selection] of Object.entries(selections)) {
          rows.push({
            name,
            description: "",
            category: "Uncategorized",
            defaultEnabled: true,
            enabled: selection.enabled,
            options: [],
            values: { ...selection.options },
          })
        }
      }

      result[sourceId] = rows
    })
    return result
  }

  async function reloadCurrentProfile() {
    if (selectedProfileId) {
      await loadProfile(selectedProfileId)
      updateProfileInList(selectedProfileId)
    }
  }

  async function updateProfileInList(id: number) {
    const result = await api.profiles.list()
    setProfiles(result)
    const current = result.find((item) => item.id === id)
    if (current) setProfile(current)
  }

  function openCreateDialog() {
    const firstApp = apps[0]
    const firstSources = sources.filter((source) => source.enabled).slice(0, 1).map((source) => source.id)
    setProfileForm({
      app_id: String(firstApp?.id ?? ""),
      name: "default",
      sources: firstSources,
      output_package_id: firstApp ? `${firstApp.package_name}.patched` : "",
      auto_apply: false,
      force: false,
    })
    setCreateOpen(true)
  }

  async function handleCreateSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!profileForm.app_id) {
      toast.error("対象アプリを選択してください")
      return
    }
    if (!profileForm.sources.length) {
      toast.error("有効なパッチソースを 1 つ以上選択してください")
      return
    }
    if (profileForm.sources.length > 1) {
      setPendingMulti({ kind: "create", sourceIds: profileForm.sources })
      return
    }
    await createProfile(profileForm.sources, false)
  }

  async function createProfile(sourceIds: number[], acknowledged: boolean) {
    setCreateSaving(true)
    try {
      const created = await api.profiles.create({
        app_id: Number(profileForm.app_id),
        name: profileForm.name.trim() || "default",
        enabled_sources: sourceIds,
        acknowledged_multi_source: acknowledged,
        output_package_id: profileForm.output_package_id.trim(),
        auto_apply: profileForm.auto_apply,
        force: profileForm.force,
      })
      toast.success("プロファイルを作成しました")
      setCreateOpen(false)
      setPendingMulti(null)
      const list = await api.profiles.list()
      setProfiles(list)
      setSelectedProfileId(created.id)
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : "プロファイルを作成できませんでした")
    } finally {
      setCreateSaving(false)
    }
  }

  async function applySources(sourceIds: number[], acknowledged: boolean) {
    if (!profile) return
    setSaving(true)
    try {
      await api.profiles.update(profile.id, {
        enabled_sources: sourceIds,
        acknowledged_multi_source: acknowledged,
      })
      setPendingMulti(null)
      toast.success("使用ソースを更新しました")
      if (pendingMulti?.kind === "create") {
        await createProfile(sourceIds, acknowledged)
      } else {
        await reloadCurrentProfile()
      }
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : "ソースを更新できませんでした")
    } finally {
      setSaving(false)
    }
  }

  function toggleSource(sourceId: number, checked: boolean) {
    if (!profile) return
    if (!checked && selectedSources.length === 1) {
      toast.error("プロファイルには最低 1 つのパッチソースが必要です")
      return
    }
    const next = checked
      ? [...new Set([...selectedSources, sourceId])]
      : selectedSources.filter((id) => id !== sourceId)
    if (next.length > 1 && !profile.acknowledged_multi_source) {
      setPendingMulti({ kind: "source", sourceIds: next })
      return
    }
    setSelectedSources(next)
    void applySources(next, profile.acknowledged_multi_source)
  }

  async function confirmMultiSource() {
    if (!pendingMulti) return
    if (pendingMulti.kind === "create") {
      await createProfile(pendingMulti.sourceIds, true)
    } else {
      await applySources(pendingMulti.sourceIds, true)
    }
  }

  function updateRow(sourceId: number, name: string, patch: Partial<PatchRow>) {
    setPatchRows((current) => ({
      ...current,
      [sourceId]: (current[sourceId] ?? []).map((row) =>
        row.name === name ? { ...row, ...patch } : row,
      ),
    }))
  }

  function updateOptionValue(sourceId: number, name: string, key: string, value: unknown) {
    setPatchRows((current) => ({
      ...current,
      [sourceId]: (current[sourceId] ?? []).map((row) =>
        row.name === name ? { ...row, values: { ...row.values, [key]: value } } : row,
      ),
    }))
  }

  async function saveOptions() {
    if (!profile) return
    setSaving(true)
    try {
      const bundles: OptionsBundle[] = selectedSources.map((sourceId) => {
        const source = sources.find((item) => item.id === sourceId)
        const existing = options.find((bundle, index) => {
          if (bundle.source_id === sourceId) return true
          const label = bundle.meta?.source?.toLowerCase() ?? ""
          return source
            ? label.includes(source.name.toLowerCase()) ||
                label === String(source.id) ||
                label.includes(`source-${source.id}`)
            : index === selectedSources.indexOf(sourceId)
        })
        const patches: OptionsBundle["patches"] = {}
        for (const row of patchRows[sourceId] ?? []) {
          patches[row.name] = { enabled: row.enabled, options: row.values }
        }
        return {
          meta: {
            created_at: existing?.meta?.created_at ?? null,
            updated_at: new Date().toISOString(),
            source: existing?.meta?.source ?? source?.name ?? `source-${sourceId}`,
            sha256: existing?.meta?.sha256 ?? null,
          },
          patches,
        }
      })
      await api.profiles.saveOptions(profile.id, bundles)
      setOptions(bundles)
      toast.success("パッチ選択とオプションを保存しました")
      await reloadCurrentProfile()
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : "保存に失敗しました")
    } finally {
      setSaving(false)
    }
  }

  async function resetOptions() {
    if (!profile) return
    setSaving(true)
    try {
      const bundles = await api.profiles.resetOptions(profile.id)
      setOptions(bundles)
      setResetOpen(false)
      toast.success("デフォルト選択を再生成し、新規バンドル分をマージしました")
      await reloadCurrentProfile()
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : "オプションを再生成できませんでした")
    } finally {
      setSaving(false)
    }
  }

  async function startBuild() {
    if (!profile) return
    setBuilding(true)
    try {
      const result = await api.builds.start({ profile_id: profile.id })
      toast.success(`ビルド #${result.build_id} をキューに投入しました`)
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : "ビルドを開始できませんでした")
    } finally {
      setBuilding(false)
    }
  }

  async function toggleAutoApply(checked: boolean) {
    if (!profile) return
    setProfile({ ...profile, auto_apply: checked })
    try {
      await api.profiles.update(profile.id, { auto_apply: checked })
      setProfiles((current) =>
        current.map((item) => (item.id === profile.id ? { ...item, auto_apply: checked } : item)),
      )
      toast.success(checked ? "自動適用を有効にしました" : "自動適用を無効にしました")
    } catch (err) {
      setProfile({ ...profile, auto_apply: !checked })
      toast.error(err instanceof ApiError ? err.message : "自動適用を更新できませんでした")
    }
  }

  const activeRows = patchRows[Number(activeSource)] ?? []
  const categories = useMemo(
    () => [...new Set(activeRows.map((row) => row.category))].sort(),
    [activeRows],
  )
  const filteredRows = activeRows.filter((row) => {
    const query = search.trim().toLowerCase()
    const matchesQuery =
      !query ||
      row.name.toLowerCase().includes(query) ||
      row.description.toLowerCase().includes(query) ||
      row.category.toLowerCase().includes(query)
    const matchesCategory = category === "all" || row.category === category
    return matchesQuery && matchesCategory
  })
  const enabledCount = Object.values(patchRows)
    .flat()
    .filter((row) => row.enabled).length
  const selectedProfile = profiles.find((item) => item.id === selectedProfileId) ?? profile
  const appForProfile = apps.find((item) => item.id === profile?.app_id)
  const packageForProfile = appForProfile?.package_name ?? profile?.package_name ?? "package"

  return (
    <div className="space-y-6">
      <PageHeader
        eyebrow="Expert mode"
        title="パッチ"
        description="有効なソースを複数選択し、ソース別タブでデフォルト選択を確認しながらパッチとオプションを調整します。"
        actions={
          <>
            <Button variant="outline" onClick={openCreateDialog}>
              <PlusIcon />
              新規プロファイル
            </Button>
            <Button variant="outline" onClick={() => void saveOptions()} disabled={!profile || saving}>
              {saving ? <Loader2Icon className="animate-spin" /> : <SaveIcon />}
              選択を保存
            </Button>
            <Button onClick={() => void startBuild()} disabled={!profile || building}>
              {building ? <Loader2Icon className="animate-spin" /> : <HammerIcon />}
              今すぐビルド
            </Button>
          </>
        }
      />

      {baseError ? (
        <div className="rounded-lg border border-red-500/20 bg-red-500/10 px-3 py-2 text-sm text-red-700 dark:text-red-300">
          {baseError}
        </div>
      ) : null}

      <Card>
        <CardContent className="flex flex-col gap-3 lg:flex-row lg:items-end lg:justify-between">
          <div className="flex flex-1 flex-col gap-3 sm:flex-row">
            <div className="w-full space-y-2 sm:max-w-sm">
              <Label>プロファイル</Label>
              <Select
                value={selectedProfileId ? String(selectedProfileId) : ""}
                onValueChange={(value) => setSelectedProfileId(value ? Number(value) : null)}
              >
                <SelectTrigger className="w-full">
                  <SelectValue>
                    {(value) => {
                      const item = profiles.find((candidate) => String(candidate.id) === String(value))
                      if (!item) return "プロファイルを選択"
                      const app = apps.find((candidate) => candidate.id === item.app_id)
                      return `${item.name} — ${app?.display_name || app?.package_name || `app #${item.app_id}`}`
                    }}
                  </SelectValue>
                </SelectTrigger>
                <SelectContent>
                  {profiles.map((item) => {
                    const app = apps.find((candidate) => candidate.id === item.app_id)
                    return (
                      <SelectItem key={item.id} value={String(item.id)}>
                        {item.name} — {app?.display_name || app?.package_name || `app #${item.app_id}`}
                      </SelectItem>
                    )
                  })}
                </SelectContent>
              </Select>
            </div>
            {selectedProfile ? (
              <div className="flex flex-1 flex-wrap items-center gap-2 rounded-lg border bg-muted/20 px-3 py-2">
                <Badge variant="outline" className="font-mono text-[10px]">
                  {packageForProfile ?? selectedProfile.app_id}
                </Badge>
                <Badge variant="secondary" className="font-mono text-[10px]">
                  {selectedProfile.output_package_id || "same package id"}
                </Badge>
                <span className="text-xs text-muted-foreground">
                  {selectedSources.length} sources / {enabledCount} patches ON
                </span>
              </div>
            ) : null}
          </div>
          {profile ? (
            <div className="flex items-center gap-5 rounded-lg border bg-muted/20 px-3 py-2">
              <label className="flex items-center gap-2 text-xs">
                <Switch checked={profile.auto_apply} onCheckedChange={(checked) => void toggleAutoApply(checked)} />
                自動適用
              </label>
              <label className="flex items-center gap-2 text-xs">
                <Switch
                  checked={profile.force}
                  onCheckedChange={async (checked) => {
                    try {
                      await api.profiles.update(profile.id, { force: checked })
                      setProfile({ ...profile, force: checked })
                    } catch (err) {
                      toast.error(err instanceof ApiError ? err.message : "force を更新できませんでした")
                    }
                  }}
                />
                force
              </label>
            </div>
          ) : null}
        </CardContent>
      </Card>

      {loading ? (
        <LoadingBlock />
      ) : profiles.length === 0 ? (
        <EmptyState
          icon={SlidersHorizontalIcon}
          title="プロファイルがありません"
          description="アプリを選び、使用するパッチソースを登録してプロファイルを作成してください。"
          action={<Button onClick={openCreateDialog}><PlusIcon />プロファイルを作成</Button>}
        />
      ) : !profile ? (
        <EmptyState
          icon={SlidersHorizontalIcon}
          title="プロファイルを選択してください"
          description="登録済みプロファイルを選択すると、デフォルト選択とオプションが読み込まれます。"
        />
      ) : profileLoading ? (
        <LoadingBlock label="プロファイルを読み込み中..." />
      ) : (
        <>
          <div className="grid gap-6 xl:grid-cols-[300px_1fr]">
            <Card className="h-fit">
              <CardHeader>
                <CardTitle className="flex items-center gap-2">
                  <SparklesIcon className="size-4 text-violet-500" />
                  使用ソース
                </CardTitle>
                <CardDescription>複数選択は競合の可能性があります</CardDescription>
              </CardHeader>
              <CardContent className="space-y-3">
                {sources.map((source) => {
                  const checked = selectedSources.includes(source.id)
                  return (
                    <label
                      key={source.id}
                      className="flex cursor-pointer items-start gap-3 rounded-lg border bg-muted/15 p-3 transition-colors hover:bg-muted/35"
                    >
                      <Checkbox
                        checked={checked}
                        disabled={saving || (!source.enabled && !checked)}
                        onCheckedChange={(value) => toggleSource(source.id, value)}
                        className="mt-0.5"
                      />
                      <div className="min-w-0">
                        <div className="flex items-center gap-2">
                          <span className="truncate text-sm font-medium">{source.name || `source #${source.id}`}</span>
                          {!source.enabled ? <Badge variant="ghost" className="text-[10px]">無効</Badge> : null}
                        </div>
                        <p className="truncate text-[11px] text-muted-foreground">
                          {source.manifest_url || source.repo_url}
                        </p>
                        <p className="mt-1 text-[11px] text-muted-foreground">
                          channel: {source.channel} / {source.last_version ?? "未取得"}
                        </p>
                      </div>
                    </label>
                  )
                })}
                {!sources.length ? (
                  <p className="text-sm text-muted-foreground">有効なパッチソースがありません。先に Patch Sources 画面で追加してください。</p>
                ) : null}
                <div className="rounded-lg border border-amber-500/20 bg-amber-500/8 px-3 py-2 text-[11px] leading-5 text-amber-800 dark:text-amber-200">
                  同名パッチが複数バンドルに存在する場合、一方の設定が他方に影響する可能性があります。保存前に競合を確認してください。
                </div>
              </CardContent>
            </Card>

            <Card className="min-w-0">
              <CardHeader className="gap-3">
                <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
                  <div>
                    <CardTitle>パッチカタログ</CardTitle>
                    <CardDescription>
                      {packageForProfile} / default 選択を初期状態として表示
                    </CardDescription>
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    <div className="relative">
                      <SearchIcon className="pointer-events-none absolute top-1/2 left-2.5 size-4 -translate-y-1/2 text-muted-foreground" />
                      <Input
                        className="w-48 pl-8"
                        placeholder="パッチを検索..."
                        value={search}
                        onChange={(event) => setSearch(event.target.value)}
                      />
                    </div>
                    <Select value={category} onValueChange={(value) => setCategory(value ?? "all")}>
                      <SelectTrigger className="w-[150px]">
                        <FilterIcon className="size-3.5" />
                        <SelectValue>
                          {(value) => value === "all" ? "すべてのカテゴリ" : String(value)}
                        </SelectValue>
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value="all">すべてのカテゴリ</SelectItem>
                        {categories.map((item) => (
                          <SelectItem key={item} value={item}>{item}</SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  </div>
                </div>
              </CardHeader>
              <CardContent>
                {selectedSources.length === 0 ? (
                  <EmptyState icon={SlidersHorizontalIcon} title="ソースを選択してください" description="左のリストから使用するパッチソースを 1 つ以上選択します。" />
                ) : (
                  <Tabs
                    value={activeSource}
                    onValueChange={(value) => {
                      setActiveSource(value ?? "")
                      setCategory("all")
                    }}
                    className="gap-4"
                  >
                    <TabsList className="mb-3 h-auto max-w-full flex-wrap justify-start">
                      {selectedSources.map((sourceId) => {
                        const source = sources.find((item) => item.id === sourceId)
                        return (
                          <TabsTrigger key={sourceId} value={String(sourceId)}>
                            <span className="max-w-40 truncate">{source?.name || `source #${sourceId}`}</span>
                            <Badge variant="secondary" className="ml-1 px-1.5 text-[10px]">
                              {(patchRows[sourceId] ?? []).filter((row) => row.enabled).length}
                            </Badge>
                          </TabsTrigger>
                        )
                      })}
                    </TabsList>
                    {selectedSources.map((sourceId) => (
                      <TabsContent key={sourceId} value={String(sourceId)} className="space-y-2">
                        {activeRows.length === 0 ? (
                          <EmptyState
                            icon={SlidersHorizontalIcon}
                            title="パッチがありません"
                            description="このソースのカタログを取得できませんでした。Patch Sources 画面でリフレッシュしてください。"
                          />
                        ) : filteredRows.length === 0 ? (
                          <div className="rounded-lg border border-dashed px-4 py-8 text-center text-sm text-muted-foreground">
                            検索条件に一致するパッチがありません
                          </div>
                        ) : (
                          filteredRows.map((row) => {
                            const key = `${sourceId}:${row.name}`
                            const isExpanded = expanded === key
                            return (
                              <div key={row.name} className="rounded-xl border bg-card/60">
                                <div className="flex items-start gap-3 p-3">
                                  <Checkbox
                                    checked={row.enabled}
                                    onCheckedChange={(value) => updateRow(sourceId, row.name, { enabled: value })}
                                    className="mt-1"
                                  />
                                  <button
                                    type="button"
                                    className="min-w-0 flex-1 text-left"
                                    onClick={() => setExpanded(isExpanded ? null : key)}
                                  >
                                    <div className="flex flex-wrap items-center gap-2">
                                      <span className="font-medium">{row.name}</span>
                                      <Badge variant="outline" className="text-[10px]">{row.category}</Badge>
                                      {row.defaultEnabled ? (
                                        <Badge className="bg-emerald-500/10 text-emerald-700 dark:text-emerald-300" variant="outline">
                                          default ON
                                        </Badge>
                                      ) : (
                                        <Badge variant="ghost" className="text-[10px]">default OFF</Badge>
                                      )}
                                      {row.options.length ? (
                                        <Badge variant="secondary" className="text-[10px]">{row.options.length} options</Badge>
                                      ) : null}
                                    </div>
                                    {row.description ? (
                                      <p className="mt-1 line-clamp-2 text-xs leading-5 text-muted-foreground">{row.description}</p>
                                    ) : null}
                                  </button>
                                  {row.options.length ? (
                                    <Button variant="ghost" size="icon-sm" onClick={() => setExpanded(isExpanded ? null : key)}>
                                      {isExpanded ? <ChevronDownIcon /> : <ChevronRightIcon />}
                                    </Button>
                                  ) : null}
                                </div>
                                {isExpanded && row.options.length ? (
                                  <div className="border-t bg-muted/20 p-3">
                                    <div className="grid gap-3 md:grid-cols-2">
                                      {row.options.map((option) => (
                                        <OptionEditor
                                          key={option.key}
                                          option={option}
                                          value={row.values[option.key]}
                                          onChange={(value) => updateOptionValue(sourceId, row.name, option.key, value)}
                                        />
                                      ))}
                                    </div>
                                  </div>
                                ) : null}
                              </div>
                            )
                          })
                        )}
                      </TabsContent>
                    ))}
                  </Tabs>
                )}
              </CardContent>
            </Card>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border bg-muted/20 px-4 py-3">
            <div className="text-xs leading-5 text-muted-foreground">
              選択中の {selectedSources.length} ソース / {enabledCount} パッチが有効です。変更は「選択を保存」で options JSON に書き込みます。
              <br />
              バンドル更新時は次回ビルドで options-create が再実行され、新規パッチがデフォルト状態でマージされます。
            </div>
            <div className="flex flex-wrap gap-2">
              <Button variant="outline" onClick={() => void reloadCurrentProfile()}>
                変更を破棄
              </Button>
              <Button variant="outline" onClick={() => setResetOpen(true)} disabled={saving}>
                <RotateCcwIcon />
                デフォルト再生成
              </Button>
              <Button onClick={() => void saveOptions()} disabled={saving}>
                {saving ? <Loader2Icon className="animate-spin" /> : <SaveIcon />}
                選択を保存
              </Button>
            </div>
          </div>
        </>
      )}

      <Dialog open={createOpen} onOpenChange={setCreateOpen}>
        <DialogContent className="sm:max-w-xl">
          <DialogHeader>
            <DialogTitle>プロファイルを作成</DialogTitle>
            <DialogDescription>
              アプリと使用ソースを選択します。複数ソースは競合警告の承認が必要です。
            </DialogDescription>
          </DialogHeader>
          <form className="space-y-4" onSubmit={handleCreateSubmit}>
            <div className="grid gap-4 sm:grid-cols-2">
              <div className="space-y-2">
                <Label>対象アプリ</Label>
                <Select
                  value={profileForm.app_id}
                  onValueChange={(value) => {
                    const app = apps.find((item) => String(item.id) === value)
                    setProfileForm({
                      ...profileForm,
                      app_id: value ?? "",
                      output_package_id: app ? `${app.package_name}.patched` : profileForm.output_package_id,
                    })
                  }}
                >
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
                <Label htmlFor="profile-name">プロファイル名</Label>
                <Input
                  id="profile-name"
                  value={profileForm.name}
                  onChange={(event) => setProfileForm({ ...profileForm, name: event.target.value })}
                />
              </div>
            </div>
            <div className="space-y-2">
              <Label>使用ソース</Label>
              <div className="max-h-44 space-y-1 overflow-y-auto rounded-lg border p-2">
                {sources.filter((source) => source.enabled).map((source) => (
                  <label key={source.id} className="flex cursor-pointer items-center gap-3 rounded-md px-2 py-1.5 hover:bg-muted/40">
                    <Checkbox
                      checked={profileForm.sources.includes(source.id)}
                      onCheckedChange={(checked) =>
                        setProfileForm({
                          ...profileForm,
                          sources: checked
                            ? [...new Set([...profileForm.sources, source.id])]
                            : profileForm.sources.filter((id) => id !== source.id),
                        })
                      }
                    />
                    <span className="flex-1 truncate text-sm">{source.name || `source #${source.id}`}</span>
                    <Badge variant="outline" className="text-[10px]">{source.channel}</Badge>
                  </label>
                ))}
                {!sources.filter((source) => source.enabled).length ? (
                  <p className="px-2 py-3 text-xs text-muted-foreground">有効なソースがありません。</p>
                ) : null}
              </div>
            </div>
            <div className="space-y-2">
              <Label htmlFor="output-package">出力パッケージ ID</Label>
              <Input
                id="output-package"
                className="font-mono"
                value={profileForm.output_package_id}
                onChange={(event) => setProfileForm({ ...profileForm, output_package_id: event.target.value })}
              />
              <p className="text-xs text-muted-foreground">元と別 ID にすると既存アプリと共存できます（署名不一致の回避）。</p>
            </div>
            <div className="flex flex-wrap items-center gap-6 rounded-lg border bg-muted/20 px-4 py-3">
              <label className="flex items-center gap-2 text-sm">
                <Switch checked={profileForm.auto_apply} onCheckedChange={(checked) => setProfileForm({ ...profileForm, auto_apply: checked })} />
                自動適用
              </label>
              <label className="flex items-center gap-2 text-sm">
                <Switch checked={profileForm.force} onCheckedChange={(checked) => setProfileForm({ ...profileForm, force: checked })} />
                force
              </label>
            </div>
            <DialogFooter>
              <Button type="button" variant="outline" onClick={() => setCreateOpen(false)}>キャンセル</Button>
              <Button type="submit" disabled={createSaving}>
                {createSaving ? <Loader2Icon className="animate-spin" /> : <PlusIcon />}
                作成
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>

      <AlertDialog open={Boolean(pendingMulti)} onOpenChange={(open) => { if (!open) setPendingMulti(null) }}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogMedia className="bg-amber-500/10 text-amber-600">
              <AlertTriangleIcon />
            </AlertDialogMedia>
            <AlertDialogTitle>複数ソースの競合を確認</AlertDialogTitle>
            <AlertDialogDescription>
              複数のパッチバンドルを同時に適用すると、同名パッチや互換性の競合により意図しない結果になる可能性があります。
              内容を確認し、承認した場合のみ保存してください。
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>戻る</AlertDialogCancel>
            <AlertDialogAction onClick={() => void confirmMultiSource()} disabled={saving || createSaving}>
              {saving || createSaving ? <Loader2Icon className="animate-spin" /> : null}
              承認して続行
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <AlertDialog open={resetOpen} onOpenChange={setResetOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogMedia className="bg-sky-500/10 text-sky-600">
              <RotateCcwIcon />
            </AlertDialogMedia>
            <AlertDialogTitle>デフォルト選択を再生成</AlertDialogTitle>
            <AlertDialogDescription>
              options-create を再実行し、新しいバンドルで追加されたパッチをデフォルト状態でマージします。
              現在の変更は保存されていない場合、失われる可能性があります。続行しますか？
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>戻る</AlertDialogCancel>
            <AlertDialogAction onClick={() => void resetOptions()} disabled={saving}>
              {saving ? <Loader2Icon className="animate-spin" /> : null}
              再生成する
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}

function OptionEditor({
  option,
  value,
  onChange,
}: {
  option: PatchRow["options"][number]
  value: unknown
  onChange: (value: unknown) => void
}) {
  const type = option.type.toLowerCase()
  const isBoolean = type.includes("bool")
  const isNumber = type.includes("int") || type.includes("float") || type.includes("double")

  if (isBoolean) {
    return (
      <label className="flex items-start justify-between gap-3 rounded-lg border bg-background px-3 py-2">
        <span>
          <span className="block text-sm font-medium">{option.title}</span>
          {option.description ? <span className="mt-0.5 block text-[11px] text-muted-foreground">{option.description}</span> : null}
        </span>
        <Switch checked={Boolean(value)} onCheckedChange={(checked) => onChange(checked)} />
      </label>
    )
  }

  return (
    <div className="space-y-1.5 rounded-lg border bg-background px-3 py-2">
      <Label className="text-xs">{option.title}</Label>
      {option.values.length ? (
        <Select
          value={value === undefined || value === null ? "" : String(value)}
          onValueChange={(next) => {
            if (isNumber) onChange(Number(next))
            else if (next === "true" || next === "false") onChange(next === "true")
            else onChange(next)
          }}
        >
          <SelectTrigger className="w-full"><SelectValue placeholder="値を選択" /></SelectTrigger>
          <SelectContent>
            {option.values.map((item) => (
              <SelectItem key={item} value={item}>{item}</SelectItem>
            ))}
          </SelectContent>
        </Select>
      ) : (
        <Input
          value={value === undefined || value === null ? "" : String(value)}
          type={isNumber ? "number" : "text"}
          onChange={(event) => {
            if (isNumber) onChange(event.target.value === "" ? "" : Number(event.target.value))
            else onChange(event.target.value)
          }}
        />
      )}
      {option.description ? <p className="text-[11px] leading-4 text-muted-foreground">{option.description}</p> : null}
    </div>
  )
}
