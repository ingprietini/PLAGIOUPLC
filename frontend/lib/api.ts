import { cache } from "react"
import type { AnalysisResponse, AnalysisResult, LiveProgress, QueueStatus } from "@/types"

export const API_BASE = process.env.NEXT_PUBLIC_API_URL ?? (
  process.env.NODE_ENV === "development" ? "http://localhost:8000" : ""
)

interface ApiFetchOptions extends RequestInit {
  timeoutMs?: number
}

async function apiFetch<T>(url: string, options?: ApiFetchOptions): Promise<T> {
  const { timeoutMs = 30000, ...requestOptions } = options ?? {}

  let res: Response
  try {
    res = await fetch(url, {
      ...requestOptions,
      signal: requestOptions.signal ?? AbortSignal.timeout(timeoutMs),
    })
  } catch (err) {
    if (err instanceof DOMException && err.name === "TimeoutError") {
      throw new Error("La solicitud tardó demasiado. Intenta con un archivo más pequeño o vuelve a intentar.")
    }
    if (err instanceof Error) {
      throw new Error(err.message || "Error de conexión")
    }
    throw new Error("Error de conexión")
  }

  if (!res.ok) {
    const err = await res.json().catch(() => ({
      detail: `No se pudo conectar con el servidor de análisis (HTTP ${res.status} en ${url}). Verifica que el backend esté desplegado y que NEXT_PUBLIC_API_URL esté configurada.`,
    }))
    throw new Error(err.detail || `HTTP ${res.status}`)
  }

  return res.json()
}

/** scanSites: sitios (dominios o URLs) que se escanean además de la búsqueda, separados por comas o líneas. */
export async function submitAnalysis(text: string, title?: string, scanSites?: string): Promise<AnalysisResponse> {
  const formData = new FormData()
  formData.append("text", text)
  if (title) formData.append("title", title)
  if (scanSites?.trim()) formData.append("scan_sites", scanSites.trim())

  return apiFetch(`${API_BASE}/api/analyze`, {
    method: "POST",
    body: formData,
  })
}

export async function uploadFile(file: File, scanSites?: string): Promise<AnalysisResponse & { filename: string }> {
  const formData = new FormData()
  formData.append("file", file)
  if (scanSites?.trim()) formData.append("scan_sites", scanSites.trim())

  return apiFetch(`${API_BASE}/api/upload`, {
    method: "POST",
    body: formData,
    timeoutMs: 180000,
  })
}

export const getAnalysis = cache(async (id: string): Promise<AnalysisResult> => {
  return apiFetch(`${API_BASE}/api/analyze/${id}`)
})

export async function getAnalysisProgress(id: string): Promise<LiveProgress> {
  return apiFetch(`${API_BASE}/api/analyze/${id}/progress`, { timeoutMs: 15000 })
}

export async function getQueueStatus(mine?: string | null): Promise<QueueStatus> {
  const query = mine ? `?analysis_id=${encodeURIComponent(mine)}` : ""
  return apiFetch(`${API_BASE}/api/queue${query}`, { timeoutMs: 15000 })
}

export function connectWebSocket(analysisId: string): WebSocket {
  const baseUrl = process.env.NEXT_PUBLIC_WS_URL ?? API_BASE
  const origin = baseUrl || (typeof window !== "undefined" ? window.location.origin : "")
  const wsUrl = origin.replace(/^http/, "ws")
  return new WebSocket(`${wsUrl}/ws/analyze/${analysisId}`)
}

export function getAnalysisReportDocxUrl(analysisId: string): string {
  return `${API_BASE}/api/analyze/${analysisId}/report/docx`
}

export function getAnalysisReportPdfUrl(analysisId: string): string {
  return `${API_BASE}/api/analyze/${analysisId}/report/pdf`
}

function filenameFromDisposition(header: string | null): string | null {
  if (!header) return null
  const utf8 = header.match(/filename\*=UTF-8''([^;]+)/i)
  if (utf8) {
    try {
      return decodeURIComponent(utf8[1].trim())
    } catch {
      /* usa el nombre simple */
    }
  }
  const plain = header.match(/filename="?([^";]+)"?/i)
  return plain ? plain[1].trim() : null
}

/**
 * Descarga el informe en la misma página (sin abrir pestañas, que los bloqueadores de
 * ventanas emergentes pueden impedir). Espera hasta 3 minutos: el servidor gratuito puede
 * tardar en despertar y en generar informes de textos largos.
 */
export async function downloadAnalysisReport(analysisId: string, format: "pdf" | "docx"): Promise<void> {
  const url = format === "pdf" ? getAnalysisReportPdfUrl(analysisId) : getAnalysisReportDocxUrl(analysisId)

  let res: Response
  try {
    res = await fetch(url, { signal: AbortSignal.timeout(180000) })
  } catch (err) {
    if (err instanceof DOMException && err.name === "TimeoutError") {
      throw new Error("El servidor tardó demasiado en generar el informe. Vuelve a intentarlo en un momento.")
    }
    throw new Error("No se pudo conectar con el servidor para descargar el informe.")
  }

  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: `HTTP ${res.status}` }))
    throw new Error(`No se pudo generar el informe: ${err.detail || `HTTP ${res.status}`}`)
  }

  const blob = await res.blob()
  const filename =
    filenameFromDisposition(res.headers.get("Content-Disposition")) || `informe_${analysisId}.${format}`

  const objectUrl = URL.createObjectURL(blob)
  const link = document.createElement("a")
  link.href = objectUrl
  link.download = filename
  document.body.appendChild(link)
  link.click()
  link.remove()
  setTimeout(() => URL.revokeObjectURL(objectUrl), 60000)
}
