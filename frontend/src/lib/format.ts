export type Tone = "neutral" | "good" | "warn" | "bad" | "info"

const BYTE_UNITS = ["B", "KB", "MB", "GB", "TB"]

export function fmtBytes(value?: number | null): string {
  if (value === null || value === undefined || Number.isNaN(value)) return "—"
  if (value <= 0) return "0 B"
  const exponent = Math.min(Math.floor(Math.log(value) / Math.log(1024)), BYTE_UNITS.length - 1)
  const scaled = value / 1024 ** exponent
  const digits = exponent === 0 || scaled >= 100 ? 0 : scaled >= 10 ? 1 : 2
  return `${scaled.toFixed(digits)} ${BYTE_UNITS[exponent]}`
}

export function parseDate(value?: string | null): Date | null {
  if (!value) return null
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? null : date
}

export function fmtDate(value?: string | null): string {
  const date = parseDate(value)
  if (!date) return "—"
  return date.toLocaleString("ja-JP", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  })
}

export function fmtTime(value?: string | null): string {
  const date = parseDate(value)
  if (!date) return "—"
  return date.toLocaleTimeString("ja-JP", { hour: "2-digit", minute: "2-digit" })
}

export function fmtRelative(value?: string | null): string {
  const date = parseDate(value)
  if (!date) return "—"
  const diff = date.getTime() - Date.now()
  const abs = Math.abs(diff)
  const minutes = Math.round(abs / 60_000)
  if (minutes < 1) return diff >= 0 ? "まもなく" : "たった今"
  if (minutes < 60) return diff >= 0 ? `${minutes}分後` : `${minutes}分前`
  const hours = Math.round(minutes / 60)
  if (hours < 48) return diff >= 0 ? `${hours}時間後` : `${hours}時間前`
  const days = Math.round(hours / 24)
  return diff >= 0 ? `${days}日後` : `${days}日前`
}

export function fmtDuration(start?: string | null, end?: string | null): string {
  const started = parseDate(start)
  if (!started) return "—"
  const finished = parseDate(end)
  const ms = (finished ? finished.getTime() : Date.now()) - started.getTime()
  if (ms < 0) return "—"
  const seconds = Math.floor(ms / 1000)
  if (seconds < 60) return `${seconds}秒`
  const minutes = Math.floor(seconds / 60)
  const rest = seconds % 60
  if (minutes < 60) return `${minutes}分 ${rest}秒`
  const hours = Math.floor(minutes / 60)
  return `${hours}時間 ${minutes % 60}分`
}

export function shortHash(value?: string | null, size = 8): string {
  if (!value) return "—"
  if (value.length <= size * 2 + 1) return value
  return `${value.slice(0, size)}…${value.slice(-size)}`
}

export function basename(path?: string | null): string {
  if (!path) return ""
  const trimmed = path.replace(/\/+$/, "")
  const index = trimmed.lastIndexOf("/")
  return index === -1 ? trimmed : trimmed.slice(index + 1)
}

export function repoDownloadUrl(apkPath?: string | null): string | null {
  const name = basename(apkPath)
  return name ? `/repo/${name}` : null
}

export function asStringArray(value: unknown): string[] {
  if (Array.isArray(value)) {
    return value
      .map((item) => {
        if (typeof item === "string" || typeof item === "number") return String(item)
        if (typeof item === "object" && item !== null) {
          const record = item as Record<string, unknown>
          return String(
            record.version ??
              record.version_name ??
              record.versionName ??
              record.value ??
              record.name ??
              "",
          )
        }
        return ""
      })
      .filter(Boolean)
  }
  if (typeof value === "string") {
    const trimmed = value.trim()
    if (!trimmed) return []
    try {
      return asStringArray(JSON.parse(trimmed))
    } catch {
      return trimmed.split(/[\n,]/).map((item) => item.trim()).filter(Boolean)
    }
  }
  return []
}

export function asNumberArray(value: unknown): number[] {
  if (Array.isArray(value)) {
    return value.map((item) => Number(item)).filter((item) => Number.isFinite(item))
  }
  if (typeof value === "string") {
    const trimmed = value.trim()
    if (!trimmed) return []
    try {
      return asNumberArray(JSON.parse(trimmed))
    } catch {
      return trimmed.split(/[\n,]/).map((item) => Number(item.trim())).filter((item) => Number.isFinite(item))
    }
  }
  return []
}

export function statusLabel(status?: string | null): string {
  const labels: Record<string, string> = {
    queued: "キュー待ち",
    running: "実行中",
    fetching: "取得中",
    patching: "パッチ適用中",
    publishing: "公開中",
    succeeded: "成功",
    published: "公開済み",
    failed: "失敗",
    canceled: "キャンセル",
    manual: "手動",
    scheduled: "自動",
    success: "成功",
    ok: "OK",
    error: "エラー",
    stable: "Stable",
    dev: "Dev",
  }
  return status ? (labels[status] ?? status) : "—"
}

export function statusTone(status?: string | null): Tone {
  switch (status) {
    case "published":
    case "succeeded":
    case "success":
    case "ok":
    case "stable":
      return "good"
    case "running":
    case "fetching":
    case "patching":
    case "publishing":
    case "queued":
    case "dev":
      return "warn"
    case "failed":
    case "error":
      return "bad"
    case "manual":
    case "scheduled":
      return "info"
    default:
      return "neutral"
  }
}

export function clampPercent(value: number): number {
  if (!Number.isFinite(value)) return 0
  return Math.max(0, Math.min(100, value))
}


export function appVersions(app: {
  supported_versions?: unknown
  supported_versions_json?: unknown
}): string[] {
  return asStringArray(app.supported_versions ?? app.supported_versions_json)
}

export function buildPackageName(build: {
  package_name?: string | null
  app_package?: string | null
  app_id?: number | null
}): string {
  return build.package_name || build.app_package || (build.app_id ? `app #${build.app_id}` : "—")
}


export function isLocalhostUrl(value?: string | null): boolean {
  if (!value) return false
  return /localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\]/i.test(value)
}
