"use client"

import { memo } from "react"
import { Card, CardContent } from "@/components/ui/card"
import { Badge } from "@/components/ui/badge"
import type { SourceResult } from "@/types"

const SOURCE_TYPE_LABEL: Record<string, string> = {
  web: "Internet",
  academico: "Académica",
  wikipedia: "Wikipedia",
  repositorio: "Documento previo",
  tienda: "Tienda en línea",
  tareas: "Sitio de tareas",
  foro: "Foro, blog o red social",
  educativo: "Sitio educativo",
  noticias: "Noticias",
  gobierno: "Gobierno u organismo público",
}

/** Fragmento con el tramo copiado resaltado (si el análisis guardó su posición). */
function Highlighted({ text, mark }: { text: string; mark?: [number, number] }) {
  if (!mark || mark[0] < 0 || mark[1] <= mark[0] || mark[1] > text.length) return <>{text}</>
  return (
    <>
      {text.slice(0, mark[0])}
      <mark className="rounded bg-amber-200/80 px-0.5 text-gray-900">{text.slice(mark[0], mark[1])}</mark>
      {text.slice(mark[1])}
    </>
  )
}

export const SourceCard = memo(function SourceCard({
  source,
  index,
}: {
  source: SourceResult
  index: number
}) {
  const matchingTexts = (source.matched_text || [])
    .map((segment) =>
      typeof segment === "string"
        ? { source_excerpt: segment, text_excerpt: "", matched_phrase: "", match_type: undefined, matched_words: undefined }
        : {
            match_type: segment.match_type,
            matched_words: segment.matched_words,
            matched_phrase: segment.matched_phrase,
            source_excerpt: segment.source_excerpt,
            text_excerpt: segment.text_excerpt,
            text_mark: segment.text_mark,
            source_mark: segment.source_mark,
          }
    )
    .filter((segment) => segment.source_excerpt && (segment.matched_phrase || segment.text_excerpt))
    .slice(0, 4)
  const providers = source.providers ?? []
  const cited = providers.includes("citado")
  const scanned = providers.includes("escaneo")

  return (
    <Card className="transition-shadow hover:shadow-md">
      <CardContent className="p-4">
        <div className="flex items-start justify-between gap-4">
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-2">
              <span className="flex h-6 w-6 items-center justify-center rounded-full bg-gray-100 text-xs font-medium text-gray-600">
                {index + 1}
              </span>
              <p className="truncate text-sm font-medium text-gray-900">
                {source.title || "Sin título"}
              </p>
              {source.source_type && (
                <span className="shrink-0 rounded bg-gray-100 px-1.5 py-0.5 text-[10px] font-medium text-gray-600">
                  {SOURCE_TYPE_LABEL[source.source_type] ?? source.source_type}
                </span>
              )}
              {cited && (
                <span
                  className="shrink-0 rounded bg-blue-50 px-1.5 py-0.5 text-[10px] font-medium text-blue-700"
                  title="Tu documento cita este enlace. Copiar su texto sin comillas cuenta igual como coincidencia."
                >
                  Citada en tu documento
                </span>
              )}
              {scanned && !cited && (
                <span
                  className="shrink-0 rounded bg-violet-50 px-1.5 py-0.5 text-[10px] font-medium text-violet-700"
                  title="Página hallada al escanear el sitio (buscador interno, mapa del sitio o enlaces), sin buscadores."
                >
                  Hallada al escanear el sitio
                </span>
              )}
            </div>
            {source.url.startsWith("http") ? (
              <a
                href={source.url}
                target="_blank"
                rel="noopener noreferrer"
                className="mt-1 block truncate text-xs text-primary-600 hover:underline"
              >
                {source.url}
              </a>
            ) : (
              <p className="mt-1 truncate text-xs text-gray-500">Repositorio interno de documentos analizados</p>
            )}
            {source.source_snippet && (
              <p className="mt-2 text-xs text-gray-600 line-clamp-2">
                {source.source_snippet}
              </p>
            )}

            {matchingTexts.length > 0 && (
              <div className="mt-3 space-y-2 rounded-md border border-amber-100 bg-amber-50/60 p-2">
                <p className="text-[11px] font-semibold uppercase tracking-wide text-amber-800">
                  Coincidencias textuales verificadas
                </p>
                {matchingTexts.map((segment, matchIndex) => (
                  <div key={`${source.id}-match-${matchIndex}`} className="rounded border border-amber-200 bg-white p-2">
                    <p className="mb-1 text-[11px] font-medium text-amber-700">
                      {segment.match_type === "paraphrase"
                        ? "Paráfrasis"
                        : segment.match_type === "quote"
                          ? "Cita entre comillas (no cuenta como plagio)"
                          : "Copia literal"}
                      {segment.matched_words ? ` · ${segment.matched_words} palabras` : ""}
                    </p>
                    {segment.text_excerpt && (
                      <p className="text-xs text-gray-700">
                        <span className="font-medium">Tu texto:</span> "
                        <Highlighted text={segment.text_excerpt} mark={segment.text_mark} />"
                      </p>
                    )}
                    <p className="mt-1 text-[11px] text-gray-500">
                      <span className="font-medium">Fuente:</span> "
                      <Highlighted text={segment.source_excerpt ?? ""} mark={segment.source_mark} />"
                    </p>
                  </div>
                ))}
              </div>
            )}

            {matchingTexts.length === 0 && (
              <p className="mt-3 text-[11px] text-gray-500">
                Sin fragmento verificable en esta fuente.
              </p>
            )}

            {(source.exact_similarity != null || source.paraphrase_similarity != null) && (
              <p className="mt-2 text-[11px] text-gray-500">
                Literal: {source.exact_similarity ?? 0}% · Paráfrasis: {source.paraphrase_similarity ?? 0}%
                {source.quoted_similarity ? ` · Citas: ${source.quoted_similarity}%` : ""}
                {source.verified_full_text === false &&
                  (source.login_required
                    ? " · el sitio pide iniciar sesión o una verificación: se comparó lo que muestran los buscadores de esta página (puede contener más texto copiado)"
                    : " · verificada solo con el fragmento del buscador")}
              </p>
            )}
          </div>
          <Badge
            variant={
              source.similarity > 50 ? "danger" : source.similarity > 20 ? "warning" : "info"
            }
          >
            {source.similarity}%
          </Badge>
        </div>
      </CardContent>
    </Card>
  )
})
