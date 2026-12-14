"use client"

import { useEffect, useState } from "react"
import { getQueueStatus } from "@/lib/api"
import type { QueueItem, QueueStatus as QueueStatusData } from "@/types"

const REFRESH_MS = 5000
const MAX_ROWS = 8

function formatWait(seconds: number): string {
  if (seconds <= 0) return "de inmediato"
  if (seconds < 60) return "en menos de 1 min"
  const minutes = Math.round(seconds / 60)
  if (minutes < 60) return `en ~${minutes} min`
  const hours = Math.floor(minutes / 60)
  return `en ~${hours} h ${minutes % 60} min`
}

function formatDuration(seconds: number): string {
  if (seconds < 60) return "menos de 1 min"
  const minutes = Math.round(seconds / 60)
  if (minutes < 60) return `~${minutes} min`
  return `~${Math.floor(minutes / 60)} h ${minutes % 60} min`
}

function QueueRow({ item }: { item: QueueItem }) {
  const running = item.status === "running"
  return (
    <li
      className={`rounded-lg border px-3 py-2 text-sm ${
        item.mine ? "border-primary-300 bg-primary-50" : "border-gray-200 bg-white"
      }`}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <span
            className={`rounded-full px-2 py-0.5 text-xs font-medium ${
              running ? "bg-emerald-100 text-emerald-700" : "bg-amber-100 text-amber-700"
            }`}
          >
            {running ? "Analizando" : `En espera #${item.position}`}
          </span>
          <span className="text-gray-700">
            {item.mine ? <strong>Tu análisis</strong> : "Documento"} · {item.word_count.toLocaleString()} palabras
          </span>
        </div>
        <span className="text-xs text-gray-500">
          {running
            ? `termina en ${formatDuration(item.remaining_seconds)}`
            : `empieza ${formatWait(item.starts_in_seconds ?? 0)} · termina en ${formatDuration(item.remaining_seconds)}`}
        </span>
      </div>
      {running && (
        <div className="mt-2 h-1.5 w-full rounded-full bg-gray-100">
          <div
            className="h-1.5 rounded-full bg-emerald-500 transition-all"
            style={{ width: `${Math.min(100, Math.max(2, item.progress ?? 0))}%` }}
          />
        </div>
      )}
    </li>
  )
}

/** Cola del servidor: cuántos análisis hay delante y cuánto falta, sin datos de otros usuarios. */
export function QueueStatus({ mine }: { mine?: string | null }) {
  const [data, setData] = useState<QueueStatusData | null>(null)

  useEffect(() => {
    let stopped = false
    let timer: number | undefined
    const tick = async () => {
      // Con la pestaña oculta no se consulta: evita carga inútil con muchos usuarios.
      if (document.visibilityState === "visible") {
        try {
          const next = await getQueueStatus(mine)
          if (!stopped) setData(next)
        } catch {
          // Error transitorio: se reintenta en el siguiente ciclo.
        }
      }
      if (!stopped) timer = window.setTimeout(tick, REFRESH_MS)
    }
    void tick()
    return () => {
      stopped = true
      if (timer !== undefined) window.clearTimeout(timer)
    }
  }, [mine])

  if (!data) return null

  const idle = data.running === 0 && data.waiting === 0
  const mineInQueue = data.items.some((item) => item.mine)
  const rows = data.items.slice(0, MAX_ROWS)
  const hidden = data.items.length - rows.length

  return (
    <div className="rounded-xl border border-gray-200 bg-white p-5 shadow-sm">
      <div className="mb-3 flex items-center justify-between">
        <h3 className="font-semibold text-gray-900">Cola del servidor</h3>
        <span className="text-xs text-gray-400">Se actualiza cada 5 s</span>
      </div>

      {idle ? (
        <p className="text-sm text-emerald-700">Servidor libre: un análisis nuevo empieza de inmediato.</p>
      ) : (
        <>
          <p className="text-sm text-gray-600">
            <strong>{data.running}</strong> en curso · <strong>{data.waiting}</strong> en espera · se procesan
            hasta {data.max_concurrent} a la vez.
            {!mineInQueue && (
              <>
                {" "}Si envías ahora, tu análisis empezaría{" "}
                <strong>{formatWait(data.estimated_wait_seconds)}</strong>.
              </>
            )}
          </p>
          <ul className="mt-3 space-y-2">
            {rows.map((item, i) => (
              <QueueRow key={`${item.status}-${item.position ?? i}-${i}`} item={item} />
            ))}
          </ul>
          {hidden > 0 && <p className="mt-2 text-xs text-gray-500">y {hidden} más en espera.</p>}
        </>
      )}

      <p className="mt-3 text-xs text-gray-400">
        Tiempos estimados según la duración de los últimos análisis (~{Math.round(data.seconds_per_1000_words)} s por
        cada 1.000 palabras). No se muestran títulos ni contenido de otros usuarios.
      </p>
    </div>
  )
}
