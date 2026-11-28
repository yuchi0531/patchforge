import { cn } from "@/lib/utils"
import { Badge } from "@/components/ui/badge"
import { statusLabel, statusTone } from "@/lib/format"

const toneClasses = {
  neutral: "border-border bg-muted/60 text-muted-foreground",
  good: "border-emerald-500/20 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300",
  warn: "border-amber-500/20 bg-amber-500/10 text-amber-700 dark:text-amber-300",
  bad: "border-red-500/20 bg-red-500/10 text-red-700 dark:text-red-300",
  info: "border-sky-500/20 bg-sky-500/10 text-sky-700 dark:text-sky-300",
} as const

export function StatusBadge({
  status,
  label,
  className,
}: {
  status?: string | null
  label?: string
  className?: string
}) {
  const tone = statusTone(status)
  const isActive = ["running", "fetching", "patching", "publishing", "queued"].includes(
    status ?? "",
  )

  return (
    <Badge
      variant="outline"
      className={cn("gap-1.5 border font-medium", toneClasses[tone], className)}
    >
      <span
        className={cn(
          "size-1.5 rounded-full",
          tone === "good" && "bg-emerald-500",
          tone === "warn" && "bg-amber-500",
          tone === "bad" && "bg-red-500",
          tone === "info" && "bg-sky-500",
          tone === "neutral" && "bg-muted-foreground",
          isActive && "animate-pulse",
        )}
      />
      {label ?? statusLabel(status)}
    </Badge>
  )
}

export function TriggerBadge({ trigger }: { trigger?: string | null }) {
  const scheduled = trigger === "scheduled"
  return (
    <Badge
      variant="outline"
      className={cn(
        "border font-medium",
        scheduled
          ? "border-violet-500/20 bg-violet-500/10 text-violet-700 dark:text-violet-300"
          : "border-border bg-muted/60 text-muted-foreground",
      )}
    >
      {scheduled ? "自動" : "手動"}
    </Badge>
  )
}
