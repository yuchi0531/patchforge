import { CheckIcon, CopyIcon } from "lucide-react"
import { useState } from "react"
import { toast } from "sonner"

import { Button } from "@/components/ui/button"
import { cn } from "@/lib/utils"

export function CopyButton({
  value,
  label = "コピー",
  className,
}: {
  value?: string | null
  label?: string
  className?: string
}) {
  const [copied, setCopied] = useState(false)

  async function copy() {
    if (!value) return
    try {
      await navigator.clipboard.writeText(value)
      setCopied(true)
      toast.success("クリップボードにコピーしました")
      window.setTimeout(() => setCopied(false), 1600)
    } catch {
      toast.error("コピーできませんでした")
    }
  }

  return (
    <Button
      type="button"
      variant="outline"
      size="sm"
      className={cn("shrink-0", className)}
      disabled={!value}
      onClick={copy}
    >
      {copied ? <CheckIcon className="text-emerald-500" /> : <CopyIcon />}
      {label}
    </Button>
  )
}
