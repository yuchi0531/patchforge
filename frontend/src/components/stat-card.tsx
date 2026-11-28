import type { LucideIcon } from "lucide-react"
import type { ReactNode } from "react"

import { Card, CardContent } from "@/components/ui/card"
import { cn } from "@/lib/utils"

const toneClasses = {
  neutral: "bg-muted text-muted-foreground",
  good: "bg-emerald-500/10 text-emerald-600 dark:text-emerald-400",
  warn: "bg-amber-500/10 text-amber-600 dark:text-amber-400",
  bad: "bg-red-500/10 text-red-600 dark:text-red-400",
  info: "bg-sky-500/10 text-sky-600 dark:text-sky-400",
} as const

export function StatCard({
  icon: Icon,
  label,
  value,
  hint,
  tone = "neutral",
  footer,
}: {
  icon: LucideIcon
  label: string
  value: ReactNode
  hint?: string
  tone?: keyof typeof toneClasses
  footer?: ReactNode
}) {
  return (
    <Card className="gap-3">
      <CardContent className="space-y-3">
        <div className="flex items-start justify-between gap-3">
          <div className="space-y-1">
            <p className="text-xs font-medium tracking-wide text-muted-foreground uppercase">
              {label}
            </p>
            <div className="font-heading text-2xl font-semibold tracking-tight">{value}</div>
          </div>
          <span
            className={cn(
              "flex size-9 shrink-0 items-center justify-center rounded-lg",
              toneClasses[tone],
            )}
          >
            <Icon className="size-4" />
          </span>
        </div>
        {hint ? <p className="text-xs leading-5 text-muted-foreground">{hint}</p> : null}
        {footer}
      </CardContent>
    </Card>
  )
}
