export type Channel = "stable" | "dev"
export type InputType = "APK" | "APKM" | "XAPK" | "APKS"
export type AcquisitionSource = "justapk" | "manual"
export type VersionPolicy = "latest_supported" | "force_latest"

export interface PatchSource {
  id: number
  name: string
  kind: string
  repo_url: string
  manifest_url: string
  channel: Channel | string
  enabled: boolean
  last_version: string | null
  last_checked_at: string | null
  last_error?: string | null
  pinned_pubkey: string | null
  check_interval_minutes: number
  status?: string | null
  bundle_count?: number | null
}

export interface PatchOptionDefinition {
  key: string
  title: string
  description: string
  required: boolean
  type: string
  default: unknown
  values: string[]
}

export interface CatalogPatch {
  name: string
  description: string
  category: string
  default: boolean
  package_name: string
  apk_file_type: string
  options: PatchOptionDefinition[]
  compatible_versions: string[]
  targets?: unknown[]
}

export interface CatalogSource {
  source_id: number
  source_name: string
  bundle_id: string
  bundle_version: string
  patches: CatalogPatch[]
}

export interface CatalogResponse {
  sources: CatalogSource[]
}

export interface PatchCatalogItem {
  id?: number
  bundle_id?: number
  source_id?: number
  package_name?: string
  patch_name?: string
  name?: string
  title?: string
  description?: string | null
  category?: string | null
  default_enabled?: boolean
  default?: boolean
  options_json?: unknown
  options?: PatchOptionDefinition[]
  compatible_versions?: unknown
  compatible_versions_json?: unknown
  compatiblePackages?: unknown
  targets?: unknown[]
  apk_file_type?: string | null
}

export interface AppItem {
  id: number
  package_name: string
  display_name: string
  enabled: boolean
  required_input_type: InputType | string
  acquisition_source: AcquisitionSource | string
  supported_versions_json?: unknown
  supported_versions?: unknown
  pinned_cert_sha256: string | null
  version_policy: VersionPolicy | string
  auto_patch: boolean
  last_checked_at?: string | null
  profile_count?: number | null
  original_count?: number | null
  default_profile_id?: number | null
}


export interface AppCatalogSourceEntry {
  source_id: number
  source_name: string
  bundle_version: string
  patch_count: number
}

export interface AppCatalogEntry {
  package_name: string
  display_name: string
  required_input_type: string
  patch_count: number
  sources: AppCatalogSourceEntry[]
  supported_versions: string[]
  registered: boolean
  app_id?: number | null
}

export interface AppCatalogResponse {
  apps: AppCatalogEntry[]
  count: number
}

export interface ProfileItem {
  id: number
  app_id: number
  app_package?: string | null
  app_display_name?: string | null
  name: string
  enabled_sources_json: unknown
  enabled_sources?: unknown
  options_path: string
  acknowledged_multi_source: boolean
  force: boolean
  output_package_id: string | null
  auto_apply: boolean
  multi_source?: boolean
  package_name?: string | null
  updated_at?: string | null
}

export interface OptionsBundleMeta {
  created_at?: string | null
  updated_at?: string | null
  source: string
  sha256?: string | null
}

export interface PatchSelection {
  enabled: boolean
  options: Record<string, unknown>
}

export interface OptionsBundle {
  meta: OptionsBundleMeta
  patches: Record<string, PatchSelection>
  source_id?: number
}

export interface ArtifactItem {
  id: number
  build_id?: number
  apk_path: string
  file_name?: string | null
  package_id?: string
  version_name: string | null
  version_code: number | null
  signer_sha256: string | null
  size: number | null
  published: boolean
  download_url?: string | null
}

export interface BuildItem {
  id: number
  profile_id: number
  app_id: number
  app_package?: string
  package_name?: string | null
  app_display_name?: string | null
  profile_name?: string | null
  trigger: "manual" | "scheduled" | string
  status: BuildStatus | string
  step?: string | null
  progress?: number | null
  upstream_version_name?: string | null
  upstream_version_code: number | null
  bundle_versions_json: unknown
  input_sha256: string | null
  output_sha256: string | null
  profile_hash?: string | null
  pid: number | null
  exit_code: number | null
  started_at: string | null
  finished_at: string | null
  created_at?: string | null
  error: string | null
  artifact?: ArtifactItem | null
  artifact_count?: number | null
}

export type BuildStatus =
  | "queued"
  | "running"
  | "fetching"
  | "patching"
  | "publishing"
  | "succeeded"
  | "published"
  | "failed"
  | "canceled"
  | (string & {})

export interface BuildLogItem {
  id: number
  build_id: number
  step: string
  level: string
  message: string
  created_at: string
}

export interface BuildDetail {
  build: BuildItem
  logs: BuildLogItem[]
  artifacts: ArtifactItem[]
}

export interface BuildLogsPage {
  offset: number
  next_offset?: number
  total?: number
  eof?: boolean
  lines: BuildLogItem[]
}

export interface SchedulerStatus {
  interval_minutes: number | null
  next_run_at: string | null
  last_run_at: string | null
  monitored_apps: number | null
  last_result?: unknown
  last_error?: string | null
  running?: boolean
}

export interface RepoStatus {
  initialized: boolean
  repo_url: string | null
  repo_name?: string | null
  repo_description?: string | null
  fingerprint: string | null
  index_present: boolean
  index_v1_present?: boolean
  index_v2_present?: boolean
  apk_count: number
  total_size?: number | null
  last_update: string | null
  config_present?: boolean
  config_private?: boolean
  signing_key_present?: boolean
  signing_key_fingerprint?: string | null
  keystore_present?: boolean
  repo_path?: string | null
  repo_dir?: string | null
  service_available?: boolean
  detail?: string | null
  update_running?: boolean
  last_error?: string | null
}

export interface SettingsData {
  default_check_interval_minutes?: number | null
  scheduler_interval_minutes?: number | null
  disk_used_bytes?: number | null
  disk_total_bytes?: number | null
  disk_free_bytes?: number | null
  data_dir?: string | null
  justapk_version?: string | null
  justapk_available?: boolean | null
  [key: string]: unknown
}

export interface BuildAccepted {
  ok?: boolean
  build_id: number
  profile_id: number
  status: string
  trigger: string
  queued: boolean
}

export interface BuildCancelled extends BuildItem {
  ok?: boolean
}

export interface SchedulerRunAccepted {
  ok?: boolean
  accepted: boolean
  service_available: boolean
  status: string
  started_at?: string | null
  message?: string | null
  detail?: string | null
}

export interface SourceRefreshResult {
  source_id: number
  status: string
  service_available: boolean
  message?: string | null
  checked_at?: string | null
  version?: string | null
  catalog_count?: number | null
  detail?: string | null
}

export interface RepoUpdateAccepted {
  ok?: boolean
  accepted: boolean
  service_available: boolean
  status: string
  message?: string | null
  detail?: string | null
}

export interface JustapkTestResult {
  ok: boolean
  available: boolean
  version: string | null
  returncode?: number
  detail?: string | null
  sources?: string[]
}

export interface ResolvedVersion {
  version: string
  name?: string | null
  version_code?: number | null
  experimental?: boolean
}

export interface ResolveVersionsResponse {
  app_id?: number | null
  package_name?: string | null
  service_available: boolean
  versions: ResolvedVersion[]
  detail?: string | null
}

export interface MessageResponse {
  ok: boolean
  message?: string | null
}

export interface OriginalUploadResponse {
  ok?: boolean
  id?: number
  app_id?: number
  version_name?: string | null
  version_code?: number | null
  supported?: boolean | null
  warnings?: string[]
  [key: string]: unknown
}
