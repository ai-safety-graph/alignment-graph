import type {
  TagsLegend,
  GraphCursor,
  GraphDataCompact,
  NodeCompact,
} from './types'

const BASE_URL = (import.meta.env.VITE_API_URL ?? '').replace(/\/$/, '')

async function apiFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const url = BASE_URL ? `${BASE_URL}${path}` : path
  const res = await fetch(url, init)
  if (res.status === 429) throw new Error('Too many requests — please wait a moment and try again.')
  if (!res.ok) throw new Error(`API ${res.status}: ${res.statusText}`)
  return res.json() as Promise<T>
}

// Guards against a node-shaped payload missing `tags` -- e.g. an old API
// pod still serving a pre-tags schema during a rolling deploy. Every
// downstream consumer (canvas rendering, TagChips, tag filtering) assumes
// `tags` is always an array, so this is enforced once at the fetch boundary.
function withTags<T extends { tags?: string[] }>(n: T): T & { tags: string[] } {
  return { ...n, tags: n.tags ?? [] }
}

export type PaperDetail = NodeCompact & { sm: string }

export type SearchResult = NodeCompact & { sim: number | null }

export type SearchResponse = { query: string; results: SearchResult[] }

export type PaginatedPapers = {
  total: number
  page: number
  limit: number
  items: NodeCompact[]
}

export async function fetchSubgraph(
  paperIds: string[],
): Promise<GraphDataCompact> {
  const data = await apiFetch<GraphDataCompact>('/api/graph/subset', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ids: paperIds }),
  })
  return { ...data, nodes: data.nodes.map(withTags) }
}

// One page of the relevant papers matching the filters (any of `tags`, any of
// `domains`, any of `keywords` in the title/abstract, any of `authors`,
// published in [from, to] as YYYY-MM-DD, not in `exclude`, known
// peer-reviewed when `peerReviewed`; every bound optional), newest first. `meta.total` is the full match count and
// `meta.next` the cursor for the following page, passed back as `before`.
export async function fetchGraphRange(
  params: {
    from?: string
    to?: string
    tags?: string[]
    domains?: string[]
    exclude?: string[]
    before?: GraphCursor | null
    peerReviewed?: boolean
    keywords?: string[]
    authors?: string[]
  } = {},
): Promise<GraphDataCompact> {
  const qs = new URLSearchParams()
  if (params.from) qs.set('from', params.from)
  if (params.to) qs.set('to', params.to)
  params.tags?.forEach((t) => qs.append('tags', t))
  params.domains?.forEach((d) => qs.append('domain', d))
  appendTerms(qs, params)
  params.exclude?.forEach((aid) => qs.append('exclude', aid))
  if (params.peerReviewed) qs.set('peer_reviewed', 'true')
  if (params.before) {
    qs.set('before_date', params.before.before_date)
    qs.set('before_id', params.before.before_id)
  }
  const data = await apiFetch<GraphDataCompact>(`/api/graph/range?${qs}`)
  return { ...data, nodes: data.nodes.map(withTags) }
}

export async function fetchPaper(
  arxivUrl: string,
): Promise<PaperDetail | null> {
  try {
    const id = new URL(arxivUrl).pathname.replace(/^\/abs\//, '')
    const paper = await apiFetch<PaperDetail>(
      `/api/papers/${encodeURIComponent(id)}`,
    )
    return withTags(paper)
  } catch {
    return null
  }
}

export async function searchPapers(
  query: string,
  opts: {
    limit?: number
    domain?: string
    tag?: string
    peerReviewed?: boolean
  } = {},
): Promise<SearchResponse> {
  const { peerReviewed, ...rest } = opts
  const res = await apiFetch<SearchResponse>('/api/search', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      query,
      limit: opts.limit ?? 20,
      ...rest,
      ...(peerReviewed ? { peer_reviewed: true } : {}),
    }),
  })
  return { ...res, results: res.results.map(withTags) }
}

export async function fetchPapers(
  params: {
    page?: number
    limit?: number
    tags?: string[]
    domains?: string[]
    from?: string
    to?: string
    q?: string
    peerReviewed?: boolean
    keywords?: string[]
    authors?: string[]
  } = {},
): Promise<PaginatedPapers> {
  const qs = new URLSearchParams()
  if (params.page != null) qs.set('page', String(params.page))
  if (params.limit != null) qs.set('limit', String(params.limit))
  params.tags?.forEach((t) => qs.append('tags', t))
  params.domains?.forEach((d) => qs.append('domain', d))
  if (params.from) qs.set('from', params.from)
  if (params.to) qs.set('to', params.to)
  if (params.q) qs.set('q', params.q)
  appendTerms(qs, params)
  if (params.peerReviewed) qs.set('peer_reviewed', 'true')
  const data = await apiFetch<PaginatedPapers>(`/api/papers?${qs}`)
  return { ...data, items: data.items.map(withTags) }
}

// The recipe's keyword / author facets, as /api/graph/range and /api/papers
// take them
function appendTerms(
  qs: URLSearchParams,
  params: { keywords?: string[]; authors?: string[] },
) {
  params.keywords?.forEach((k) => qs.append('kw', k))
  params.authors?.forEach((a) => qs.append('author', a))
}

export type AuthorSuggestion = { name: string; n: number }

// Author names with a word starting with `q` (≥ 3 characters), most papers
// first, for the recipe's author facet
export async function fetchAuthors(
  q: string,
  limit = 8,
): Promise<AuthorSuggestion[]> {
  const qs = new URLSearchParams({ q, limit: String(limit) })
  return apiFetch<AuthorSuggestion[]>(`/api/authors?${qs}`)
}

export async function fetchTags(): Promise<TagsLegend> {
  return apiFetch<TagsLegend>('/api/tags')
}

export type RelatedPaper = NodeCompact & {
  sim: number
  rx: number | null
  ry: number | null
}

export async function fetchRelated(
  arxivId: string,
  limit = 10,
): Promise<RelatedPaper[]> {
  const results = await apiFetch<RelatedPaper[]>(
    `/api/papers/related?id=${encodeURIComponent(arxivId)}&limit=${limit}`,
  )
  return results.map(withTags)
}

export type HealthResponse = {
  status: string
  db: string
  semantic_search: boolean
  release: string | null
}

export async function fetchHealth(): Promise<HealthResponse> {
  return apiFetch<HealthResponse>('/health')
}

// Most recent pipeline run that added papers; null before the first one.
export type LatestBatch = { date: string; added: number }

export async function fetchLatestBatch(): Promise<LatestBatch | null> {
  return apiFetch<LatestBatch | null>('/api/batch/latest')
}

// Size and publication-date span of the collection (relevant papers only).
export type Coverage = {
  total: number
  earliest: string | null
  latest: string | null
}

export async function fetchCoverage(): Promise<Coverage> {
  return apiFetch<Coverage>('/api/batch/coverage')
}
