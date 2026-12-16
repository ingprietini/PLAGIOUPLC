export interface AnalysisResponse {
  id: string
  status: string
  word_count: number
}

export interface ReadabilityStats {
  word_count: number
  sentence_count: number
  avg_words_per_sentence: number
  avg_chars_per_word: number
  total_syllables: number
  flesch_reading_ease: number
  flesch_kincaid_grade: number
  coleman_liau_index: number
  readability_level: string
}

export interface ModelMatch {
  model: string
  confidence: number
  evidence: string[]
  marker_count: number
}

export interface AiDetectionResult {
  ai_probability: number
  raw_probability: number
  verdict: string
  confidence: string
  flags: string[]
  scan_time_ms: number
  sentence_count: number
  model_attribution: ModelMatch[]
  features?: Record<string, number>
}

export interface AnalysisStats {
  overall_similarity: number
  max_similarity: number
  avg_similarity: number
  total_sources: number
  sources_above_threshold: number
  unique_sources: number
  readability: ReadabilityStats
  ai_detection: AiDetectionResult | null
  word_count: number
  sources_checked: number
  exact_similarity?: number
  paraphrase_similarity?: number
  quoted_similarity?: number
  originality?: number
  similarity_by_type?: Record<string, { label: string; similarity: number }>
  reliability?: "alta" | "media" | "baja"
  reliability_note?: string
  /** ningún buscador web respondió: el texto no se comparó con páginas web */
  web_search_failed?: boolean
  evasion?: { invisible_chars: number; homoglyph_words: number }
  search_health?: {
    web_queries: number
    web_queries_ok: number
    engines: Record<string, { ok: number; fail: number }>
    /** APIs web con clave (Serper, Brave, Google CSE, SearXNG) */
    keyed?: Record<string, { ok: number; fail: number; skipped?: number }>
    apis: Record<string, { ok: number; fail: number; skipped?: number }>
    candidates: number
    /** fuentes sugeridas por el índice local de la plataforma */
    local_index?: number
    remembered?: number
    /** consultas omitidas por alta demanda */
    busy_skipped?: number
    /** búsqueda dirigida a tiendas, sitios de tareas y foros (operador site:) */
    site_queries?: { queries: number; answered: number; with_results: number }
  }
  bibliography_excluded?: boolean
  search_passes?: Array<Record<string, number>>
  /** fuentes comparadas por tipo (web, academico, tienda...) */
  checked_by_type?: Record<string, number>
  /** escaneo sin buscadores: enlaces citados en el documento y sitios escaneados a fondo */
  web_scan?: WebScanStats
  /** sitios que el usuario pidió escanear */
  scan_sites?: string[]
}

export interface WebScanStats {
  /** sitios que piden iniciar sesión (se comparó lo que muestran los buscadores de sus páginas) */
  login_sites?: string[]
  cited_links: number
  cited_checked: number
  cited_matched: number
  sites: Array<{
    site: string
    by_user: boolean
    /** por qué se escaneó: lo indicó el usuario, tenía coincidencias o aparece a menudo en los resultados */
    reason?: "usuario" | "coincidencias" | "frecuente"
    methods: string[]
    pages_found: number
    pages_checked: number
    pages_matched: number
    note?: string
  }>
}

export interface SourceResult {
  id: string
  url: string
  title: string
  similarity: number
  matched_text: Array<{
    match_type?: "exact" | "paraphrase" | "quote"
    matched_words?: number
    similarity?: number
    matched_phrase?: string
    source_excerpt?: string
    text_excerpt?: string
    /** [inicio, fin) del tramo copiado dentro de text_excerpt / source_excerpt, para resaltarlo */
    text_mark?: [number, number]
    source_mark?: [number, number]
    text_pos_start?: number
    text_pos_end?: number
    source_pos_start?: number
    source_pos_end?: number
  } | string>
  source_snippet: string
  exact_similarity?: number | null
  paraphrase_similarity?: number | null
  matched_words?: number | null
  verified_full_text?: boolean | null
  /** el sitio pide iniciar sesión: se comparó lo que muestran los buscadores de la página */
  login_required?: boolean | null
  quoted_similarity?: number | null
  exclusive_similarity?: number | null
  source_type?: "web" | "academico" | "wikipedia" | "repositorio" | "tienda" | "tareas" | "foro" | "educativo" | "noticias" | "gobierno" | null
  providers?: string[] | null
}

export interface SuggestionResult {
  id: string
  type: string
  severity: string
  suggestion: string
  explanation: string
  improved_example?: string
  original_text?: string
  position_start?: number
  position_end?: number
}

export interface AnalysisResult {
  id: string
  title: string
  word_count: number
  status: string
  progress: number
  error?: string
  stats: AnalysisStats
  sources: SourceResult[]
  suggestions: SuggestionResult[]
  created_at: string
  completed_at: string
}

export interface AnalysisActivity {
  stage?: string
  pass?: number | null
  provider?: string
  fragment?: string
  position?: {
    start: number
    end: number
    percent: number
    sentence: number
    sentences: number
    text: string
  } | null
  url?: string
  title?: string
  /** sitios a los que se limita la búsqueda en curso (búsqueda dirigida), separados por comas */
  sites?: string
  done?: number
  total?: number
  similarity?: number
  found_sources?: number
  /** posición en la cola de análisis (1 = el siguiente) */
  queue_position?: number
  running?: number
}

export interface LiveProgress {
  status: string
  progress: number
  message: string
  stage?: string
  activity?: AnalysisActivity | null
  log?: Array<{ t: number; text: string }>
  found_sources?: number
  elapsed_seconds?: number
  seconds_since_update?: number
  error?: string | null
}

export interface WSMessage extends Partial<Omit<LiveProgress, "status" | "progress" | "message">> {
  type: "status" | "progress" | "source_checking" | "complete" | "error"
  status?: string
  progress?: number
  message?: string
  source?: {
    index: number
    total: number
    url: string
    title: string
  }
  stats?: AnalysisStats
  sources_count?: number
  suggestions_count?: number
}


export interface QueueItem {
  status: "running" | "waiting"
  word_count: number
  progress?: number
  position?: number
  elapsed_seconds?: number
  starts_in_seconds?: number
  remaining_seconds: number
  mine: boolean
}

export interface QueueStatus {
  running: number
  waiting: number
  max_concurrent: number
  estimated_wait_seconds: number
  seconds_per_1000_words: number
  items: QueueItem[]
}
