import type { Metadata } from "next"
import { Inter } from "next/font/google"
import "./globals.css"

const inter = Inter({ subsets: ["latin"], variable: "--font-inter" })

const DEVELOPERS = ["Manuel Valencia de la O", "Carlos Adrian Ruiz Ocampo"]

export const metadata: Metadata = {
  title: "AntiPlagio - Detector de Plagio Inteligente",
  authors: DEVELOPERS.map((name) => ({ name })),
  description:
    "Analiza textos largos, detecta plagio en internet, bases académicas y repositorios de tesis, y obtén estadísticas, fuentes y sugerencias para mejorar tu escritura.",
  keywords: ["plagio", "detector de plagio", "antiplagio", "originalidad", "tesis", "similitud"],
  openGraph: {
    title: "AntiPlagio - Detector de Plagio Inteligente",
    description:
      "Analiza textos de hasta 100,000 palabras. Detecta plagio, encuentra fuentes, mejora tu escritura.",
    type: "website",
  },
}

const jsonLd = {
  "@context": "https://schema.org",
  "@type": "SoftwareApplication",
  name: "AntiPlagio",
  applicationCategory: "EducationalApplication",
  operatingSystem: "Web",
  description:
    "Detector de plagio inteligente con análisis de similitud, búsqueda web, repositorios académicos y sugerencias de mejora.",
  author: DEVELOPERS.map((name) => ({ "@type": "Person", name })),
}

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="es" className={inter.variable}>
      <body className="font-sans antialiased">
        <script
          type="application/ld+json"
          dangerouslySetInnerHTML={{ __html: JSON.stringify(jsonLd) }}
        />
        <nav className="border-b border-gray-200 bg-white">
          <div className="mx-auto max-w-7xl px-4 sm:px-6 lg:px-8">
            <div className="flex h-16 items-center justify-between">
              <a href="/" className="flex items-center gap-2">
                <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-primary-600 text-white text-sm font-bold">
                  AP
                </div>
                <span className="text-xl font-bold text-gray-900">AntiPlagio</span>
              </a>
              <div className="flex items-center gap-4 text-sm text-gray-600">
                <a href="/" className="hover:text-gray-900">Inicio</a>
                <a href="/analyze" className="hover:text-gray-900">Analizar</a>
              </div>
            </div>
          </div>
        </nav>
        <main>{children}</main>
        <footer className="mt-12 border-t border-gray-200 bg-white">
          <div className="mx-auto flex max-w-7xl flex-col gap-1 px-4 py-6 text-sm text-gray-500 sm:flex-row sm:items-center sm:justify-between sm:px-6 lg:px-8">
            <p>AntiPlagio · Detector de plagio inteligente</p>
            <p>
              Desarrollado por <span className="font-medium text-gray-700">{DEVELOPERS[0]}</span> y{" "}
              <span className="font-medium text-gray-700">{DEVELOPERS[1]}</span>
            </p>
          </div>
        </footer>
      </body>
    </html>
  )
}
