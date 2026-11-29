/**
 * Typed API client for PatchForge.
 *
 * All requests go through `/api`. JSON bodies carry
 * `Content-Type: application/json`; multipart uploads let the browser set it.
 */

import type {
  AppCatalogEntry,
  AppCatalogResponse,
  AppItem,
  BuildAccepted,
  BuildCancelled,
  BuildDetail,
  BuildItem,
  BuildLogsPage,
  CatalogPatch,
  CatalogResponse,
  OptionsBundle,
  PatchCatalogItem,
  PatchOptionDefinition,
  JustapkTestResult,
  MessageResponse,
  OriginalUploadResponse,
  PatchSource,
  ProfileItem,
  RepoStatus,
  RepoUpdateAccepted,
  ResolveVersionsResponse,
  SchedulerRunAccepted,
  SchedulerStatus,
  SettingsData,
  SourceRefreshResult,
} from "@/lib/types"

export const API_BASE = import.meta.env.VITE_API_BASE ?? "/api"

export class ApiError extends Error {
  readonly status: number
  readonly detail: unknown

  constructor(status: number, message: string, detail?: unknown) {
    super(message)
    this.name = "ApiError"
    this.status = status
    this.detail = detail
  }
}

export type RequestMethod = "GET" | "POST" | "PATCH" | "PUT" | "DELETE"

export interface RequestOptions {
  method?: RequestMethod
  body?: unknown
  formData?: FormData
  signal?: AbortSignal
}

type QueryValue = string | number | boolean | null | undefined

function withQuery(path: string, query?: Record<string, QueryValue>): string {
  if (!query) return path
  const params = new URLSearchParams()
  for (const [key, value] of Object.entries(query)) {
    if (value === undefined || value === null || value === "") continue
    params.set(key, String(value))
  }
  const qs = params.toString()
  return qs ? `${path}?${qs}` : path
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function extractMessage(payload: unknown, fallback: string): string {
  if (typeof payload === "string" && payload.trim()) return payload
  if (!isRecord(payload)) return fallback
  const detail = payload.detail ?? payload.message ?? payload.error
  if (typeof detail === "string" && detail.trim()) return detail
  if (Array.isArray(detail)) {
    const messages = detail
      .map((entry) => {
        if (typeof entry === "string") return entry
        if (isRecord(entry) && typeof entry.msg === "string") return entry.msg
        return ""
      })
      .filter(Boolean)
    if (messages.length) return messages.join(" / ")
  }
  return fallback
}

async function readPayload(response: Response): Promise<unknown> {
  const text = await response.text()
  if (!text) return undefined
  try {
    return JSON.parse(text) as unknown
  } catch {
    return text
  }
}

export async function request<T>(
  path: string,
  options: RequestOptions = {},
): Promise<T> {
  const method = options.method ?? "GET"
  const headers = new Headers()
  headers.set("Accept", "application/json")

  let body: BodyInit | undefined
  if (options.formData) {
    body = options.formData
  } else if (options.body !== undefined) {
    headers.set("Content-Type", "application/json")
    body = JSON.stringify(options.body)
  }

  let response: Response
  try {
    response = await fetch(`${API_BASE}${path}`, {
      method,
      headers,
      body,
      signal: options.signal,
    })
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") throw error
    throw new ApiError(0, "サーバーに接続できませんでした")
  }

  const payload = await readPayload(response)

  if (!response.ok) {
    throw new ApiError(
      response.status,
      extractMessage(payload, response.statusText || `HTTP ${response.status}`),
      payload,
    )
  }

  return payload as T
}

function get<T>(
  path: string,
  query?: Record<string, QueryValue>,
  signal?: AbortSignal,
): Promise<T> {
  return request<T>(withQuery(path, query), { signal })
}

export function unwrapList<T>(payload: unknown): T[] {
  if (Array.isArray(payload)) return payload as T[]
  if (!isRecord(payload)) return []
  for (const key of ["items", "results", "data", "rows", "sources", "apps", "profiles", "builds"]) {
    const value = payload[key]
    if (Array.isArray(value)) return value as T[]
    if (isRecord(value)) {
      const nested = unwrapList<T>(value)
      if (nested.length) return nested
    }
  }
  return []
}

function maybeJson(value: unknown): unknown {
  if (typeof value !== "string") return value
  try {
    return JSON.parse(value) as unknown
  } catch {
    return value
  }
}

function normalizeOptionDefinitions(value: unknown): PatchOptionDefinition[] {
  const parsed = maybeJson(value)
  if (!Array.isArray(parsed)) return []
  return parsed
    .filter(isRecord)
    .map((option) => ({
      key: String(option.key ?? option.name ?? ""),
      title: String(option.title ?? option.key ?? ""),
      description: String(option.description ?? ""),
      required: Boolean(option.required),
      type: String(option.type ?? "kotlin.String"),
      default: option.default,
      values: Array.isArray(option.values)
        ? option.values.map((item) => String(item))
        : [],
    }))
    .filter((option) => option.key)
}

export function normalizeCatalogPatch(patch: PatchCatalogItem | CatalogPatch): CatalogPatch {
  if ("patch_name" in patch || "default_enabled" in patch) {
    const item = patch as PatchCatalogItem
    return {
      name: String(item.patch_name ?? item.name ?? item.title ?? ""),
      description: String(item.description ?? ""),
      category: String(item.category ?? "Uncategorized"),
      default: Boolean(item.default_enabled ?? item.default ?? true),
      package_name: String(item.package_name ?? ""),
      apk_file_type: String(item.apk_file_type ?? "APK"),
      options: item.options ?? normalizeOptionDefinitions(item.options_json),
      compatible_versions: Array.isArray(item.compatible_versions)
        ? item.compatible_versions.map(String)
        : Array.isArray(item.compatible_versions_json)
          ? item.compatible_versions_json.map(String)
          : [],
      targets: Array.isArray(item.targets) ? item.targets : [],
    }
  }
  const item = patch as CatalogPatch
  return {
    ...item,
    name: String(item.name ?? ""),
    description: String(item.description ?? ""),
    category: String(item.category ?? "Uncategorized"),
    default: Boolean(item.default),
    package_name: String(item.package_name ?? ""),
    apk_file_type: String(item.apk_file_type ?? "APK"),
    options: item.options ?? [],
    compatible_versions: item.compatible_versions ?? [],
  }
}

export function normalizeCatalog(raw: unknown): CatalogResponse {
  if (isRecord(raw) && Array.isArray(raw.sources)) {
    return {
      sources: raw.sources.map((entry) => {
        const source = entry as Record<string, unknown>
        return {
          source_id: Number(source.source_id ?? source.id ?? 0),
          source_name: String(source.source_name ?? source.name ?? ""),
          bundle_id: String(source.bundle_id ?? ""),
          bundle_version: String(source.bundle_version ?? source.version ?? ""),
          patches: Array.isArray(source.patches)
            ? source.patches.map((patch) => normalizeCatalogPatch(patch as PatchCatalogItem))
            : [],
        }
      }),
    }
  }
  const patches = unwrapList<PatchCatalogItem>(raw).map(normalizeCatalogPatch)
  return {
    sources: [
      {
        source_id: 0,
        source_name: "catalog",
        bundle_id: "",
        bundle_version: "",
        patches,
      },
    ],
  }
}

export function normalizeOptions(raw: unknown): OptionsBundle[] {
  const parsed = maybeJson(raw)
  if (Array.isArray(parsed)) {
    return parsed.filter(isRecord).map((bundle) => {
      const patchesValue = bundle.patches
      const patches: Record<string, { enabled: boolean; options: Record<string, unknown> }> = {}
      if (isRecord(patchesValue)) {
        for (const [name, selection] of Object.entries(patchesValue)) {
          if (isRecord(selection)) {
            patches[name] = {
              enabled: Boolean(selection.enabled),
              options: isRecord(selection.options) ? selection.options : {},
            }
          } else {
            patches[name] = { enabled: Boolean(selection), options: {} }
          }
        }
      } else if (Array.isArray(patchesValue)) {
        for (const selection of patchesValue) {
          if (!isRecord(selection)) continue
          const name = String(selection.name ?? selection.patch_name ?? "")
          if (!name) continue
          patches[name] = {
            enabled: Boolean(selection.enabled),
            options: isRecord(selection.options) ? selection.options : {},
          }
        }
      }
      return {
        meta: isRecord(bundle.meta) ? (bundle.meta as unknown as OptionsBundle["meta"]) : { source: "" },
        patches,
        source_id: typeof bundle.source_id === "number" ? bundle.source_id : undefined,
      }
    })
  }
  if (isRecord(parsed)) {
    if (Array.isArray(parsed.options)) return normalizeOptions(parsed.options)
    if (Array.isArray(parsed.bundles)) return normalizeOptions(parsed.bundles)
    if (isRecord(parsed.patches)) return normalizeOptions([parsed])
  }
  return []
}

function normalizeSettings(raw: unknown): SettingsData {
  if (!isRecord(raw)) return {}
  const settings = isRecord(raw.settings) ? raw.settings : {}
  const editable = isRecord(raw.editable) ? raw.editable : {}
  const paths = isRecord(raw.paths) ? raw.paths : {}
  const services = isRecord(raw.services) ? raw.services : {}
  const merged: SettingsData = { ...(raw as Record<string, unknown>), ...settings, ...editable }

  if (typeof merged.data_dir !== "string" && typeof paths.data_dir === "string") {
    merged.data_dir = paths.data_dir
  }
  if (typeof merged.disk_total_bytes !== "number") {
    const total = Number(paths.disk_total ?? NaN)
    if (Number.isFinite(total)) merged.disk_total_bytes = total
  }
  if (typeof merged.disk_free_bytes !== "number") {
    const free = Number(paths.disk_free ?? NaN)
    if (Number.isFinite(free)) merged.disk_free_bytes = free
  }
  if (typeof merged.disk_used_bytes !== "number") {
    const total = Number(merged.disk_total_bytes ?? NaN)
    const free = Number(merged.disk_free_bytes ?? NaN)
    if (Number.isFinite(total) && Number.isFinite(free)) {
      merged.disk_used_bytes = Math.max(0, total - free)
    } else if (typeof paths.db_size === "number") {
      merged.disk_used_bytes = paths.db_size
    }
  }
  if (typeof merged.justapk_available !== "boolean" && typeof services.acquisition === "boolean") {
    merged.justapk_available = services.acquisition
  }
  merged.app_name = settings.app_name
  merged.app_version = settings.app_version
  return merged
}

export const api = {
  sources: {
    list: async (signal?: AbortSignal) =>
      unwrapList<PatchSource>(await get<unknown>("/sources", undefined, signal)),
    create: (input: Record<string, unknown>) =>
      request<PatchSource>("/sources", { method: "POST", body: input }),
    update: (id: number, input: Record<string, unknown>) =>
      request<PatchSource>(`/sources/${id}`, { method: "PATCH", body: input }),
    refresh: (id: number) =>
      request<SourceRefreshResult>(`/sources/${id}/refresh`, { method: "POST" }),
    delete: (id: number) =>
      request<MessageResponse>(`/sources/${id}`, { method: "DELETE" }),
  },

  apps: {
    catalog: async (
      params: { source_id?: number; include_registered?: boolean } = {},
      signal?: AbortSignal,
    ): Promise<AppCatalogEntry[]> => {
      const raw = await get<unknown>("/apps/catalog", params, signal)
      if (Array.isArray(raw)) return raw as AppCatalogEntry[]
      const response = raw as AppCatalogResponse
      return Array.isArray(response.apps) ? response.apps : []
    },
    list: async (signal?: AbortSignal) =>
      unwrapList<AppItem>(await get<unknown>("/apps", undefined, signal)),
    get: (id: number, signal?: AbortSignal) => get<AppItem>(`/apps/${id}`, undefined, signal),
    create: (input: Record<string, unknown>) =>
      request<AppItem>("/apps", { method: "POST", body: input }),
    update: (id: number, input: Record<string, unknown>) =>
      request<AppItem>(`/apps/${id}`, { method: "PATCH", body: input }),
    resolveVersions: (id: number) =>
      request<ResolveVersionsResponse>(`/apps/${id}/resolve-versions`, { method: "POST" }),
    verifyCert: (id: number) =>
      request<MessageResponse>(`/apps/${id}/verify-cert`, { method: "POST" }),
    ensureProfile: async (appId: number): Promise<ProfileItem> => {
      const withSource = async (candidate: ProfileItem): Promise<ProfileItem> => {
        const rawSources = candidate.enabled_sources ?? candidate.enabled_sources_json
        const enabled = Array.isArray(rawSources)
          ? rawSources.map((value) => Number(value)).filter((value) => Number.isFinite(value))
          : []
        if (enabled.length) return candidate
        const sources = await api.sources.list()
        const source = sources.find((item) => item.enabled)
        if (!source) {
          throw new ApiError(400, "先にパッチソースを追加・有効化してください")
        }
        return api.profiles.update(candidate.id, {
          enabled_sources: [source.id],
          acknowledged_multi_source: false,
        })
      }

      let response: unknown = null
      try {
        response = await request<unknown>(`/apps/${appId}/ensure-profile`, { method: "POST" })
      } catch (error) {
        if (!(error instanceof ApiError && (error.status === 404 || error.status === 405))) {
          throw error
        }
      }
      if (isRecord(response)) {
        if (isRecord(response.profile)) {
          return withSource(response.profile as unknown as ProfileItem)
        }
        if (typeof response.id === "number") {
          return withSource(response as unknown as ProfileItem)
        }
        const profileId = response.profile_id
        if (typeof profileId === "number") {
          return withSource(await api.profiles.get(profileId))
        }
      }
      const existing = await api.profiles.list(appId)
      if (existing.length) return withSource(existing[0])
      const app = await api.apps.get(appId)
      const sources = await api.sources.list()
      const source = sources.find((item) => item.enabled)
      if (!source) {
        throw new ApiError(400, "先にパッチソースを追加・有効化してください")
      }
      return api.profiles.create({
        app_id: appId,
        name: "default",
        enabled_sources: [source.id],
        acknowledged_multi_source: false,
        output_package_id: `${app.package_name}.patched`,
        auto_apply: false,
        force: false,
      })
    },
    delete: (id: number) =>
      request<MessageResponse>(`/apps/${id}`, { method: "DELETE" }),
  },

  patches: {
    catalog: async (
      params: { source_id?: number; package?: string } = {},
      signal?: AbortSignal,
    ) => normalizeCatalog(await get<unknown>("/patches", params, signal)),
    list: async (
      params: { source_id?: number; package?: string } = {},
      signal?: AbortSignal,
    ) => {
      const catalog = await api.patches.catalog(params, signal)
      return catalog.sources.flatMap((source) => source.patches)
    },
  },

  profiles: {
    list: async (appId?: number, signal?: AbortSignal) =>
      unwrapList<ProfileItem>(
        await get<unknown>("/profiles", { app_id: appId }, signal),
      ),
    get: (id: number, signal?: AbortSignal) =>
      get<ProfileItem>(`/profiles/${id}`, undefined, signal),
    create: (input: Record<string, unknown>) =>
      request<ProfileItem>("/profiles", { method: "POST", body: input }),
    update: (id: number, input: Record<string, unknown>) =>
      request<ProfileItem>(`/profiles/${id}`, { method: "PATCH", body: input }),
    options: async (id: number, signal?: AbortSignal) =>
      normalizeOptions(await get<unknown>(`/profiles/${id}/options`, undefined, signal)),
    saveOptions: (id: number, bundles: OptionsBundle[]) =>
      request<OptionsBundle[]>(`/profiles/${id}/options`, {
        method: "PUT",
        body: bundles,
      }),
    resetOptions: async (id: number) =>
      normalizeOptions(
        await request<unknown>(`/profiles/${id}/options/reset`, { method: "POST" }),
      ),
    delete: (id: number) =>
      request<MessageResponse>(`/profiles/${id}`, { method: "DELETE" }),
  },

  builds: {
    start: (input: { profile_id: number; force?: boolean }) =>
      request<BuildAccepted>("/builds", { method: "POST", body: input }),
    list: async (
      params: { limit?: number; status?: string; trigger?: string } = {},
      signal?: AbortSignal,
    ) =>
      unwrapList<BuildItem>(
        await get<unknown>("/builds", params, signal),
      ),
    get: (id: number, signal?: AbortSignal) =>
      get<BuildDetail>(`/builds/${id}`, undefined, signal),
    logs: (
      id: number,
      params: { offset?: number; limit?: number } = {},
      signal?: AbortSignal,
    ) => get<BuildLogsPage>(`/builds/${id}/logs`, params, signal),
    retry: (id: number) =>
      request<BuildAccepted>(`/builds/${id}/retry`, { method: "POST" }),
    cancel: (id: number) =>
      request<BuildCancelled>(`/builds/${id}/cancel`, { method: "POST" }),
    artifactUrl: (id: number) => `${API_BASE}/builds/${id}/artifact`,
  },

  originals: {
    upload: (input: { app_id: number; file: File; version_name?: string }) => {
      const form = new FormData()
      form.set("app_id", String(input.app_id))
      form.set("file", input.file)
      if (input.version_name) form.set("version_name", input.version_name)
      return request<OriginalUploadResponse>("/originals", {
        method: "POST",
        formData: form,
      })
    },
  },

  repo: {
    status: (signal?: AbortSignal) => get<RepoStatus>("/repo/status", undefined, signal),
    update: () =>
      request<RepoUpdateAccepted>("/repo/update", { method: "POST" }),
  },

  scheduler: {
    status: (signal?: AbortSignal) =>
      get<SchedulerStatus>("/scheduler/status", undefined, signal),
    run: () => request<SchedulerRunAccepted>("/scheduler/run", { method: "POST" }),
  },

  settings: {
    get: async (signal?: AbortSignal) =>
      normalizeSettings(await get<unknown>("/settings", undefined, signal)),
    update: async (patch: Record<string, unknown>) => {
      const raw = await request<unknown>("/settings", {
        method: "PATCH",
        body: { settings: patch },
      })
      return normalizeSettings(raw)
    },
    testJustapk: () =>
      request<JustapkTestResult>("/settings/justapk-test", { method: "POST" }),
  },
}


export type { PatchCatalogItem, PatchOptionDefinition }
