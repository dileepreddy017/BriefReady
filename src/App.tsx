import { useCallback, useEffect, useRef, useState } from 'react'
import { BrowserRouter, Navigate, NavLink, Route, Routes, useLocation, useNavigate, useParams } from 'react-router-dom'
import type { Session } from '@supabase/supabase-js'
import {
  ArrowLeft, ArrowRight, Bookmark, Check, ChevronRight, Clipboard, Download,
  ExternalLink, FileText, FolderKanban, Home as HomeIcon, Menu,
  Mic, Plus, Search, Share2, Trash2, Upload, Volume2, X
} from 'lucide-react'
import { supabase, supabaseConfigError } from './supabase'
import './App.css'

const configuredApi = import.meta.env.VITE_API_URL?.trim().replace(/\/$/, '')
const API = configuredApi || (import.meta.env.DEV ? 'http://127.0.0.1:8000' : '')

function getApiBase(): string {
  if (!API) {
    throw new Error('VITE_API_URL is required in production. Configure it in the Vercel environment.')
  }
  return API
}

type Finding = { category: string; status: 'CONFIRMED' | 'UNCLEAR' | 'MISSING'; evidence: string; explanation: string }
type Analysis = { overview: string; findings: Finding[]; vague_expressions: string[]; questions: { category: string; question: string; priority: number }[]; completeness: number; ai_status?: string }
type Brief = Record<string, string | string[]>
type ClarificationQuestion = { id: string; category: string; question: string; answer?: string | null; priority?: number }
type SavedBrief = { id: string; project_id: string; title: string; content: Brief; share_id: string }
type SharedBrief = { title: string; content: Brief; review: { client_reviewed_at: string | null } }
function getErrorMessage(error: unknown, fallback = 'Request failed'): string {
  return error instanceof Error ? error.message : fallback
}
type SpeechRecognitionResultLike = { isFinal: boolean; 0: { transcript: string } }
type SpeechRecognitionEventLike = { resultIndex: number; results: ArrayLike<SpeechRecognitionResultLike> }
type SpeechRecognitionErrorLike = { error: string }
type BrowserSpeechRecognition = {
  continuous: boolean
  interimResults: boolean
  lang: string
  onstart: (() => void) | null
  onend: (() => void) | null
  onerror: ((event: SpeechRecognitionErrorLike) => void) | null
  onresult: ((event: SpeechRecognitionEventLike) => void) | null
  start: () => void
  stop: () => void
}
type BrowserWindow = Window & {
  SpeechRecognition?: new () => BrowserSpeechRecognition
  webkitSpeechRecognition?: new () => BrowserSpeechRecognition
}
type Project = {
  id: string; title: string; raw_request: string; status: string; completeness: number
  analysis: Analysis | string; brief: Brief | string; questions?: ClarificationQuestion[]
  deliverables?: { id: string; title: string; complete: number }[]
  history?: { id: string; event: string; created_at: string; snapshot: { analysis: Analysis; brief: Brief } }[]
  review?: { client_reviewed_at: string | null; developer_reviewed_at: string | null }
  updated_at: string
}

async function requestHeaders(options: RequestInit | undefined, authenticated: boolean): Promise<Headers> {
  const headers = new Headers(options?.headers)
  if (authenticated) {
    if (!supabase) throw new Error(supabaseConfigError || 'Supabase Auth is not configured.')
    const { data, error } = await supabase.auth.getSession()
    if (error) throw error
    if (!data.session?.access_token) throw new Error('Sign in to continue.')
    headers.set('Authorization', `Bearer ${data.session.access_token}`)
  }
  if (options?.body && !(options.body instanceof FormData) && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json')
  }
  return headers
}

async function fetchApi(path: string, options: RequestInit | undefined, authenticated: boolean): Promise<Response> {
  const headers = await requestHeaders(options, authenticated)
  const response = await fetch(`${getApiBase()}${path}`, { ...options, headers })
  if (!response.ok) {
    const body = await response.json().catch(() => ({ detail: 'Request failed' }))
    throw new Error(body.detail || 'Request failed')
  }
  return response
}

async function api<T>(path: string, options?: RequestInit): Promise<T> {
  const response = await fetchApi(path, options, true)
  return response.json()
}

async function publicApi<T>(path: string, options?: RequestInit): Promise<T> {
  const response = await fetchApi(path, options, false)
  return response.json()
}

async function downloadPdf(path: string, filename: string): Promise<void> {
  const response = await fetchApi(path, undefined, true)
  const objectUrl = URL.createObjectURL(await response.blob())
  const link = document.createElement('a')
  link.href = objectUrl
  link.download = filename
  link.click()
  window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000)
}

function Logo() {
  return (
    <NavLink to="/" className="logo" aria-label="BriefReady home">
      <img src="/briefready-logo.png" alt="BriefReady" />
    </NavLink>
  )
}

function Header({ session, onSignOut }: { session: Session | null; onSignOut: () => Promise<void> }) {
  const [open, setOpen] = useState(false)
  const [error, setError] = useState('')
  const signOut = async () => {
    try {
      await onSignOut()
      setError('')
    } catch (err: unknown) {
      setError(getErrorMessage(err))
    }
  }
  return (
    <>
    <header className="topbar">
      <div className="nav-shell">
        <Logo />
        <button className="mobile-menu" onClick={() => setOpen(!open)} aria-label="Toggle menu">
          {open ? <X size={20} /> : <Menu size={20} />}
        </button>
        <nav className={open ? 'nav-links open' : 'nav-links'}>
          <NavLink to="/" onClick={() => setOpen(false)}><HomeIcon size={15} /> Home</NavLink>
          <NavLink to="/how-it-works" onClick={() => setOpen(false)}>How it works</NavLink>
          <NavLink to="/projects" onClick={() => setOpen(false)}>My projects</NavLink>
          <NavLink to="/briefs" onClick={() => setOpen(false)}><Bookmark size={15} /> Saved briefs</NavLink>
          {session
            ? <button className="auth-button" onClick={signOut}>Sign out</button>
            : <NavLink to="/auth" onClick={() => setOpen(false)}>Sign in</NavLink>}
        </nav>
      </div>
    </header>
    {error && <div className="auth-header-error">{error}</div>}
    </>
  )
}

function Wave() {
  return (
    <div className="wave-wrap" aria-hidden="true">
      <svg className="wave-art" viewBox="0 0 1440 1000" preserveAspectRatio="none" fill="none" xmlns="http://www.w3.org/2000/svg">
        <defs>
          <linearGradient id="waveOuter" x1="258" y1="0" x2="564" y2="1000" gradientUnits="userSpaceOnUse">
            <stop stopColor="#E4F6EA" stopOpacity=".4" />
            <stop offset=".52" stopColor="#A8DDB8" stopOpacity=".43" />
            <stop offset="1" stopColor="#7DC993" stopOpacity=".32" />
          </linearGradient>
          <linearGradient id="waveInner" x1="330" y1="0" x2="520" y2="1000" gradientUnits="userSpaceOnUse">
            <stop stopColor="#B9E8C7" stopOpacity=".28" />
            <stop offset=".5" stopColor="#75C68D" stopOpacity=".32" />
            <stop offset="1" stopColor="#4FB575" stopOpacity=".23" />
          </linearGradient>
        </defs>
        <path className="wave-layer wave-layer-back" d="M278 -30C366 88 261 181 329 296C399 416 283 505 356 627C428 750 303 850 379 1030H591C510 849 637 750 560 626C483 503 604 415 528 296C453 179 560 88 470 -30H278Z" fill="url(#waveOuter)" />
        <path className="wave-layer wave-layer-front" d="M333 -30C401 91 319 187 371 301C426 419 336 513 393 630C451 750 356 857 414 1030H533C469 852 571 750 509 629C447 509 544 419 482 301C420 184 511 91 443 -30H333Z" fill="url(#waveInner)" />
        <path className="foam-line" d="M278 -30C366 88 261 181 329 296C399 416 283 505 356 627C428 750 303 850 379 1030" stroke="white" strokeOpacity=".7" strokeWidth="4" />
        <path className="foam-line foam-line-inner" d="M470 -30C560 88 453 179 528 296C604 415 483 503 560 626C637 750 510 849 591 1030" stroke="white" strokeOpacity=".48" strokeWidth="3" />
      </svg>
    </div>
  )
}

const samples = {
  web: `Hi team! We want to redesign our bakery website before the holiday season (ideally live by mid-November). The current site is slow on mobile and customers keep asking where to order custom cakes. We need a fresh homepage, an online menu with dietary filters, a custom cake inquiry form, and a store locator map. Budget is around $4,500-$6,000. We'd like to keep our existing logo and warm colors.`,
  app: `We are building HabitFlow, a daily habit tracker for remote workers. For the v1 MVP we need email and Google login, daily check-ins with streak counters, smart morning reminders, and a weekly progress summary. Beta is needed in 6 weeks for 50 early testers. Budget is capped at $10k. Social challenges can wait for Phase 2.`,
  brand: `We need a complete visual identity for our sustainable coffee company, Forest & Co. We sell locally roasted coffee and want a modern, attractive brand for packaging and our social channels. The final identity is needed within 8 weeks and the budget is $3,500-$5,000.`,
}

function Home() {
  const navigate = useNavigate()
  const [text, setText] = useState('')
  const [fileName, setFileName] = useState('')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [listening, setListening] = useState(false)
  const recognitionRef = useRef<BrowserSpeechRecognition | null>(null)

  useEffect(() => () => {
    recognitionRef.current?.stop()
  }, [])

  const stopListening = () => {
    recognitionRef.current?.stop()
  }

  const startListening = async () => {
    if (listening) {
      stopListening()
      return
    }
    const speechWindow = window as BrowserWindow
    const SpeechRecognition = speechWindow.SpeechRecognition || speechWindow.webkitSpeechRecognition
    if (!SpeechRecognition) {
      setError('Voice input is not supported by this browser. You can still paste or import text.')
      return
    }
    try {
      if (!navigator.mediaDevices?.getUserMedia) {
        throw new Error('Microphone access is unavailable in this browser.')
      }
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true })
      stream.getTracks().forEach((track) => track.stop())
    } catch (err: unknown) {
      if (err instanceof DOMException && err.name === 'NotAllowedError') {
        setError('Microphone permission was denied. Allow microphone access in your browser and try again.')
      } else {
        setError(getErrorMessage(err, 'Microphone access is unavailable.'))
      }
      return
    }

    const recognition = new SpeechRecognition()
    recognitionRef.current = recognition
    recognition.continuous = true
    recognition.interimResults = false
    recognition.lang = 'en-US'
    recognition.onstart = () => setListening(true)
    recognition.onend = () => {
      setListening(false)
      recognitionRef.current = null
    }
    recognition.onerror = (event) => {
      setListening(false)
      const messages: Record<string, string> = {
        notallowed: 'Microphone permission was denied.',
        servicenotallowed: 'Speech recognition is blocked by this browser.',
        audio_capture: 'No microphone was detected.',
        network: 'Speech recognition network service is unavailable.',
        no_speech: 'No speech was detected. Try again.',
      }
      setError(messages[event.error] || `Voice recognition error: ${event.error}`)
    }
    recognition.onresult = (event) => {
      let transcript = ''
      for (let index = event.resultIndex; index < event.results.length; index += 1) {
        if (event.results[index].isFinal) transcript += event.results[index][0].transcript
      }
      if (transcript) {
        setText((value) => `${value}${value && !value.endsWith(' ') ? ' ' : ''}${transcript.trim()}`)
      }
    }
    try {
      recognition.start()
    } catch {
      setError('Voice recognition could not start. Check microphone permissions and try again.')
    }
  }

  const importFile = async (file?: File) => {
    if (!file) return
    setError('')
    setLoading(true)
    try {
      const form = new FormData()
      form.append('file', file)
      const data = await api<{ filename: string; text: string }>('/api/import', {
        method: 'POST',
        body: form,
      })
      setText(data.text)
      setFileName(data.filename)
    } catch (err: unknown) {
      setError(getErrorMessage(err))
    } finally {
      setLoading(false)
    }
  }

  const generate = async () => {
    if (!text.trim()) {
      setError('Paste client notes or choose an example first.')
      return
    }
    setLoading(true)
    setError('')
    try {
      const result = await api<{ id: string; ai_status: string }>('/api/analyse', {
        method: 'POST',
        body: JSON.stringify({ title: 'Untitled Project', raw_request: text.trim() }),
      })
      navigate(`/workspace/${result.id}`, { state: { aiStatus: result.ai_status } })
    } catch (err: unknown) {
      setError(getErrorMessage(err))
    } finally {
      setLoading(false)
    }
  }

  return (
    <main className="home-main">
      <section className="hero-banner"><h1>Turn raw client notes into clear,<br /><em>ready-to-build briefs.</em></h1></section>
      <section className="input-section">
        <div className="field-heading">
          <label><span className="edit-icon"><Clipboard size={16} /></span> Client text</label>
          {fileName && <span className="file-chip">{fileName}</span>}
        </div>
        <div className="input-card">
          <textarea value={text} maxLength={12000} onChange={(e) => setText(e.target.value)}
            placeholder="Drop your client's message, requirements, or rough meeting notes here..." />
          <div className="input-toolbar">
            <div className="toolbar-left">
              <label className="mini-button"><Upload size={15} /> Import file
                <input type="file" accept=".txt,.md,.pdf,.docx" onChange={(e) => importFile(e.target.files?.[0])} />
              </label>
              <button className={listening ? 'mini-button listening' : 'mini-button'} onClick={startListening}><Mic size={15} /> {listening ? 'Stop recording' : 'Voice'}</button>
              <div className="samples">
                <span>Try:</span>
                <button onClick={() => setText(samples.web)}>Web Redesign</button>
                <button onClick={() => setText(samples.app)}>App MVP</button>
                <button onClick={() => setText(samples.brand)}>Branding</button>
              </div>
            </div>
            <span className="counter">{text.length.toLocaleString()} / 12,000</span>
          </div>
        </div>
        {error && <div className="error-banner"><X size={16} /> {error}</div>}
        <button className="generate-button" onClick={generate} disabled={loading}>
          {loading ? <><span className="spinner" /> Structuring brief...</> : <>Generate Brief <ArrowRight size={18} /></>}
        </button>
      </section>
    </main>
  )
}

function Workspace() {
  const { id } = useParams()
  const navigate = useNavigate()
  const location = useLocation()
  const [aiStatus, setAiStatus] = useState((location.state as { aiStatus?: string } | null)?.aiStatus)
  const [project, setProject] = useState<Project | null>(null)
  const [answers, setAnswers] = useState<Record<string, string>>({})
  const [briefEdit, setBriefEdit] = useState<Brief>({})
  const [saving, setSaving] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')
  const [toast, setToast] = useState('')

  const load = useCallback(async () => {
    if (!id) return
    try {
      const data = await api<Project>(`/api/projects/${id}`)
      data.analysis = typeof data.analysis === 'string' ? JSON.parse(data.analysis) as Analysis : data.analysis
      data.brief = typeof data.brief === 'string' ? JSON.parse(data.brief) as Brief : data.brief
      setProject(data)
      setAiStatus((data.analysis as Analysis).ai_status)
      setBriefEdit(data.brief as Brief)
    } catch (err: unknown) { setError(getErrorMessage(err)) }
  }, [id])
  useEffect(() => {
    let cancelled = false
    if (!id) return
    api<Project>(`/api/projects/${id}`)
      .then((data) => {
        if (cancelled) return
        data.analysis = typeof data.analysis === 'string' ? JSON.parse(data.analysis) as Analysis : data.analysis
        data.brief = typeof data.brief === 'string' ? JSON.parse(data.brief) as Brief : data.brief
        setProject(data)
        setAiStatus((data.analysis as Analysis).ai_status)
        setBriefEdit(data.brief as Brief)
      })
      .catch((err: unknown) => {
        if (!cancelled) setError(getErrorMessage(err))
      })
    return () => { cancelled = true }
  }, [id])

  if (!project) return <main className="page-main"><div className="loading-card">{error || 'Loading workspace...'}</div></main>
  const analysis = project.analysis as Analysis

  const submitAnswers = async () => {
    const payload = Object.fromEntries(Object.entries(answers).filter(([, value]) => value.trim()))
    if (!Object.keys(payload).length) return setError('Add at least one answer.')
    setSubmitting(true)
    setError('')
    try {
      const result = await api<{ ai_status: string }>(`/api/projects/${id}/answers`, {
        method: 'POST',
        body: JSON.stringify({ answers: payload }),
      })
      setAiStatus(result.ai_status)
      setToast('Analysis updated')
      await load()
    } catch (err: unknown) {
      setError(getErrorMessage(err))
    } finally {
      setSubmitting(false)
    }
  }

  const saveBrief = async () => {
    setSaving(true)
    setError('')
    try {
      await api(`/api/projects/${id}/brief`, { method: 'PUT', body: JSON.stringify({ title: project.title, content: briefEdit }) })
      setToast('Brief saved')
    } catch (err: unknown) { setError(getErrorMessage(err)) }
    finally { setSaving(false) }
  }

  const setReview = async (reviewer: 'client' | 'developer', reviewed: boolean) => {
    setError('')
    try {
      await api(`/api/projects/${id}/review`, {
        method: 'PATCH',
        body: JSON.stringify({ reviewer, reviewed }),
      })
      await load()
      setToast(`${reviewer === 'client' ? 'Client' : 'Developer'} review updated`)
    } catch (err: unknown) {
      setError(getErrorMessage(err))
    }
  }

  const toggleDeliverable = async (deliverableId: string) => {
    try {
      const result = await api<{ complete: boolean }>(
        `/api/projects/${id}/deliverables/${deliverableId}`,
        { method: 'PATCH' },
      )
      setProject((current) => current ? {
        ...current,
        deliverables: current.deliverables?.map((item) =>
          item.id === deliverableId ? { ...item, complete: Number(result.complete) } : item,
        ),
      } : current)
    } catch (err: unknown) {
      setError(getErrorMessage(err))
    }
  }

  const exportPdf = async () => {
    try {
      await downloadPdf(
        `/api/projects/${id}/pdf`,
        `${project.title.slice(0, 30).replace(/\s/g, '-') || 'brief'}.pdf`,
      )
    } catch (err: unknown) {
      setError(getErrorMessage(err))
    }
  }

  return (
    <main className="workspace-main">
      <div className="workspace-top">
        <button className="back-button" onClick={() => navigate('/projects')}><ArrowLeft size={16} /> Projects</button>
        <div>
          <input className="title-input" value={project.title} onChange={(e) => setProject({ ...project, title: e.target.value })} />
          <p>Original request retained for evidence</p>
        </div>
        <button className="outline-button" onClick={async () => {
          setError('')
          try {
            await api(`/api/projects/${id}`, { method: 'PATCH', body: JSON.stringify({ title: project.title }) })
            setToast('Project saved')
          } catch (err: unknown) {
            setError(getErrorMessage(err))
          }
        }}><Check size={16} /> Save project</button>
      </div>
      {error && <div className="error-banner">{error}</div>}
      {toast && <button className="toast" onClick={() => setToast('')}>{toast} <X size={14} /></button>}
      {aiStatus && aiStatus !== 'connected' && (
        <div className="ai-warning">
          AI provider unavailable: {aiStatus}. Requirement analysis is shown as a clearly labeled fallback and must be reviewed.
        </div>
      )}

      <section className="clarity-grid">
        <div className="score-card">
          <div className="score-ring" style={{ '--score': `${analysis.completeness * 3.6}deg` } as React.CSSProperties}>
            <strong>{analysis.completeness}%</strong>
          </div>
          <div><span>Requirement clarity</span><h3>{project.status === 'Ready for planning' || analysis.completeness >= 75 ? 'Ready for planning' : 'Needs clarification'}</h3></div>
        </div>
        <details className="source-card">
          <summary>How this score is calculated</summary>
          <p>Confirmed categories contribute fully, unclear categories contribute 50%, and missing categories contribute 0%. The score is the average across all six proposal categories.</p>
          <p><b>Original evidence:</b> {project.raw_request}</p>
        </details>
      </section>

      <section className="section-block">
        <div className="section-heading"><div><span className="eyebrow">Requirement analysis</span><h2>Six proposal categories</h2></div></div>
        <div className="findings-grid">
          {analysis.findings.map((finding) => (
            <article className="finding-card" key={finding.category}>
              <div className="finding-head"><h3>{finding.category}</h3><span className={`status ${finding.status.toLowerCase()}`}>{finding.status}</span></div>
              <p><b>Evidence:</b> {finding.evidence || 'No supporting client statement was provided.'}</p>
              <small>{finding.explanation}</small>
            </article>
          ))}
        </div>
      </section>

      <section className="section-block question-layout">
        <div className="question-panel">
          <span className="eyebrow">Clarify the gaps</span><h2>Questions to ask</h2>
          {project.questions?.map((question) => (
            <ClarificationItem
              key={question.id}
              question={question}
              value={answers[question.id] ?? question.answer ?? ''}
              onChange={(value) => setAnswers({ ...answers, [question.id]: value })}
              onError={setError}
            />
          ))}
          {!project.questions?.length && <p className="muted">No open clarification questions.</p>}
          <button className="primary-button" onClick={submitAnswers} disabled={submitting}>{submitting ? 'Updating...' : 'Update analysis'} {!submitting && <ArrowRight size={16} />}</button>
        </div>
      </section>

      <section className="section-block proposal-tools">
        <div className="section-heading"><div><span className="eyebrow">Delivery and review</span><h2>Project follow-through</h2></div></div>
        <div className="proposal-tools-grid">
          <div className="tracker-card">
            <h3>Deliverables tracker</h3>
            {project.deliverables?.length ? project.deliverables.map((item) => (
              <label className="deliverable-row" key={item.id}>
                <input type="checkbox" checked={Boolean(item.complete)} onChange={() => toggleDeliverable(item.id)} />
                <span>{item.title}</span>
              </label>
            )) : <p className="muted">No deliverables were identified yet. Add them in the editable brief.</p>}
          </div>
          <div className="tracker-card">
            <h3>Client–developer review</h3>
            <p className="muted">Record when each side has reviewed this saved project brief.</p>
            <div className="review-actions">
              <button className="outline-button" onClick={() => setReview('client', !project.review?.client_reviewed_at)}>
                <Check size={15} /> {project.review?.client_reviewed_at ? 'Client reviewed' : 'Mark client reviewed'}
              </button>
              <button className="outline-button" onClick={() => setReview('developer', !project.review?.developer_reviewed_at)}>
                <Check size={15} /> {project.review?.developer_reviewed_at ? 'Developer reviewed' : 'Mark developer reviewed'}
              </button>
            </div>
          </div>
        </div>
      </section>

      <section className="section-block history-panel">
        <div className="section-heading"><div><span className="eyebrow">Project record</span><h2>Requirement change history</h2></div></div>
        {project.history?.length ? project.history.map((item) => (
          <details className="history-entry" key={item.id}>
            <summary><b>{item.event}</b><time>{new Date(item.created_at).toLocaleString()}</time></summary>
            <ul>{item.snapshot.analysis.findings.map((finding) => (
              <li key={finding.category}><b>{finding.category}</b> · {finding.status} — {finding.evidence || finding.explanation}</li>
            ))}</ul>
          </details>
        )) : <p className="muted">Requirement changes will appear here.</p>}
      </section>

      <section className="section-block brief-editor">
        <div className="section-heading"><div><span className="eyebrow">Generated brief</span><h2>Edit and finalize</h2></div>
          <div className="action-row">
            <button className="outline-button" onClick={saveBrief} disabled={saving}><Bookmark size={16} /> {saving ? 'Saving...' : 'Save brief'}</button>
            <button className="outline-button" onClick={exportPdf}><Download size={16} /> Export PDF</button>
          </div>
        </div>
        <div className="brief-grid">
          {[
            ['overview', 'Project overview'],
            ['project_objective', 'Project objective'],
            ['users_and_audience', 'Users and audience'],
            ['functionality', 'Functionality'],
            ['design_requirements', 'Design requirements'],
            ['project_constraints', 'Project constraints'],
            ['project_expectations', 'Project expectations'],
            ['deliverables', 'Deliverables'],
            ['assumptions', 'Unresolved assumptions'],
          ].map(([key, label]) => (
            <label className="brief-field" key={key}><span>{label}</span>
              <textarea value={Array.isArray(briefEdit[key]) ? (briefEdit[key] as string[]).join('\n') : String(briefEdit[key] ?? '')}
                onChange={(e) => setBriefEdit({ ...briefEdit, [key]: e.target.value.includes('\n') ? e.target.value.split('\n') : e.target.value })} />
            </label>
          ))}
        </div>
      </section>
    </main>
  )
}

function Projects() {
  const navigate = useNavigate()
  const [projects, setProjects] = useState<Project[]>([])
  const [search, setSearch] = useState('')
  const [filter, setFilter] = useState('All')
  const [error, setError] = useState('')
  const load = useCallback(async () => {
    try {
      setProjects(await api<Project[]>('/api/projects'))
      setError('')
    } catch (err: unknown) {
      setError(getErrorMessage(err))
    }
  }, [])
  useEffect(() => {
    let cancelled = false
    api<Project[]>('/api/projects')
      .then((data) => { if (!cancelled) { setProjects(data); setError('') } })
      .catch((err: unknown) => { if (!cancelled) setError(getErrorMessage(err)) })
    return () => { cancelled = true }
  }, [])
  const visible = projects.filter((p) => p.title.toLowerCase().includes(search.toLowerCase()) && (filter === 'All' || p.status === filter))

  return (
    <main className="page-main">
      <div className="page-heading"><div><span className="eyebrow">Workspace</span><h1>My projects</h1></div><NavLink className="primary-button" to="/"><Plus size={16} /> New project</NavLink></div>
      <div className="list-toolbar">
        <label className="search-box"><Search size={16} /><input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search projects" /></label>
        <select value={filter} onChange={(e) => setFilter(e.target.value)}>
          <option value="All">All statuses</option>
          <option value="Needs clarification">Needs clarification</option>
          <option value="Ready for planning">Ready for planning</option>
          <option value="In review">In review</option>
          <option value="Archived">Archived</option>
        </select>
      </div>
      {error && <div className="error-banner">{error}</div>}
      {visible.length ? <div className="project-list">{visible.map((project) => (
        <article className="project-card" key={project.id}>
          <button className="project-main" onClick={() => navigate(`/workspace/${project.id}`)}>
            <div className="project-icon"><FolderKanban size={20} /></div>
            <div><h3>{project.title}</h3><p>{project.status} · Updated {new Date(project.updated_at).toLocaleDateString()}</p></div>
            <div className="mini-progress"><span>{project.completeness}%</span><div><i style={{ width: `${project.completeness}%` }} /></div></div>
            <ChevronRight size={18} />
          </button>
          <button className="delete-button" aria-label={`Delete ${project.title}`} onClick={async () => {
            if (confirm(`Delete "${project.title}"?`)) { await api(`/api/projects/${project.id}`, { method: 'DELETE' }); load() }
          }}><Trash2 size={16} /></button>
        </article>
      ))}</div> : <EmptyState title="No projects found" copy="Create a project to turn rough client notes into a clear brief." action="Create project" to="/" />}
    </main>
  )
}

function ClarificationItem({ question, value, onChange, onError }: {
  question: { id: string; category: string; question: string }
  value: string
  onChange: (value: string) => void
  onError: (message: string) => void
}) {
  const [listening, setListening] = useState(false)
  const recognitionRef = useRef<BrowserSpeechRecognition | null>(null)

  useEffect(() => () => {
    recognitionRef.current?.stop()
    window.speechSynthesis?.cancel()
  }, [])

  const speakQuestion = () => {
    if (!window.speechSynthesis || typeof SpeechSynthesisUtterance === 'undefined') {
      onError('Spoken questions are not supported by this browser.')
      return
    }
    window.speechSynthesis.cancel()
    const utterance = new SpeechSynthesisUtterance(question.question)
    utterance.lang = 'en-US'
    window.speechSynthesis.speak(utterance)
  }

  const toggleRecording = () => {
    if (listening) {
      recognitionRef.current?.stop()
      return
    }
    const speechWindow = window as BrowserWindow
    const SpeechRecognition = speechWindow.SpeechRecognition || speechWindow.webkitSpeechRecognition
    if (!SpeechRecognition) {
      onError('Spoken answers are not supported by this browser. Type the response instead.')
      return
    }
    const recognition = new SpeechRecognition()
    recognitionRef.current = recognition
    recognition.continuous = false
    recognition.interimResults = false
    recognition.lang = 'en-US'
    recognition.onstart = () => setListening(true)
    recognition.onend = () => {
      setListening(false)
      recognitionRef.current = null
    }
    recognition.onerror = (event) => {
      setListening(false)
      onError(`Voice recognition error: ${event.error}`)
    }
    recognition.onresult = (event) => {
      let transcript = ''
      for (let index = event.resultIndex; index < event.results.length; index += 1) {
        if (event.results[index].isFinal) transcript += event.results[index][0].transcript.trim()
      }
      if (transcript) onChange(`${value}${value && !value.endsWith(' ') ? ' ' : ''}${transcript}`)
    }
    try {
      recognition.start()
    } catch {
      onError('Voice recognition could not start. Check microphone permissions and try again.')
    }
  }

  return (
    <label className="question-item" key={question.id}>
      <span><b>{question.category}</b>{question.question}
        <span className="voice-actions">
          <button type="button" className="voice-button" onClick={speakQuestion}><Volume2 size={14} /> Read question</button>
          <button type="button" className={listening ? 'voice-button listening' : 'voice-button'} onClick={toggleRecording}>
            <Mic size={14} /> {listening ? 'Stop answer' : 'Speak answer'}
          </button>
        </span>
      </span>
      <textarea value={value} onChange={(e) => onChange(e.target.value)} placeholder="Type or speak the client's answer..." />
    </label>
  )
}

function Briefs() {
  const [briefs, setBriefs] = useState<SavedBrief[]>([])
  const [error, setError] = useState('')
  const load = useCallback(async () => {
    try {
      setBriefs(await api<SavedBrief[]>('/api/briefs'))
      setError('')
    } catch (err: unknown) {
      setError(getErrorMessage(err))
    }
  }, [])
  useEffect(() => {
    let cancelled = false
    api<SavedBrief[]>('/api/briefs')
      .then((data) => { if (!cancelled) { setBriefs(data); setError('') } })
      .catch((err: unknown) => { if (!cancelled) setError(getErrorMessage(err)) })
    return () => { cancelled = true }
  }, [])
  return (
    <main className="page-main">
      <div className="page-heading"><div><span className="eyebrow">Library</span><h1>Saved briefs</h1></div></div>
      {error && <div className="error-banner">{error}</div>}
      {briefs.length ? <div className="brief-list">{briefs.map((brief) => (
        <article className="brief-card" key={brief.id}>
          <div className="brief-card-icon"><FileText size={20} /></div>
          <div><h3>{brief.title}</h3><p>{brief.content.overview}</p></div>
          <div className="card-actions">
            <NavLink className="icon-button" to={`/workspace/${brief.project_id}`} aria-label="Open brief"><ExternalLink size={16} /></NavLink>
            <button className="icon-button" onClick={async () => {
              try {
                await downloadPdf(
                  `/api/projects/${brief.project_id}/pdf`,
                  `${brief.title.slice(0, 30).replace(/\s/g, '-') || 'brief'}.pdf`,
                )
              } catch (err: unknown) {
                setError(getErrorMessage(err))
              }
            }} aria-label="Export PDF"><Download size={16} /></button>
            <button className="icon-button" aria-label="Copy share link" onClick={async () => { await navigator.clipboard.writeText(`${location.origin}/share/${brief.share_id}`) }}><Share2 size={16} /></button>
            <button className="icon-button danger" aria-label="Delete brief" onClick={async () => { if (confirm('Delete this brief?')) { await api(`/api/briefs/${brief.id}`, { method: 'DELETE' }); load() } }}><Trash2 size={16} /></button>
          </div>
        </article>
      ))}</div> : <EmptyState title="No saved briefs" copy="Open a project, edit the generated brief, and save it to this library." action="Create brief" to="/" />}
    </main>
  )
}

function HowItWorks() {
  const steps = [
    ['1', 'Share the rough brief', 'Paste an email, meeting note, Slack message, or import a TXT, PDF, or DOCX file.'],
    ['2', 'See exactly what is missing', 'BriefReady classifies Project Objective, Users & Audience, Functionality, Design, Project Constraints, and Project Expectations.'],
    ['3', 'Answer focused questions', 'Submit clarification answers and recalculate the project clarity score.'],
    ['4', 'Review, save, and share', 'Edit the structured brief, track deliverables, export PDF, or copy a share link.'],
  ]
  return <main className="page-main narrow"><div className="page-heading centered"><span className="eyebrow">Simple by design</span><h1>From rough notes to ready-to-build</h1></div>
    <div className="steps-grid">{steps.map(([number, title, copy]) => <article className="step-card" key={number}><span>{number}</span><h3>{title}</h3><p>{copy}</p></article>)}</div>
  </main>
}

function SharePage() {
  const { shareId } = useParams()
  const [brief, setBrief] = useState<SharedBrief | null>(null)
  const [error, setError] = useState('')
  useEffect(() => {
    let cancelled = false
    publicApi<SharedBrief>(`/api/share/${shareId ?? ''}`)
      .then((data) => { if (!cancelled) setBrief(data) })
      .catch(() => { if (!cancelled) setBrief(null) })
    return () => { cancelled = true }
  }, [shareId])
  if (!brief) return <main className="page-main"><EmptyState title="Brief unavailable" copy="This share link may be invalid or the brief may have been deleted." action="Go to BriefReady" to="/" /></main>
  const markClientReview = async () => {
    try {
      const review = await publicApi<SharedBrief['review']>(`/api/share/${shareId ?? ''}/review`, {
        method: 'PATCH',
        body: JSON.stringify({ reviewed: !brief.review?.client_reviewed_at }),
      })
      setBrief({ ...brief, review })
      setError('')
    } catch (err: unknown) {
      setError(getErrorMessage(err))
    }
  }
  return <main className="share-main"><article className="share-card"><Logo /><h1>{brief.title}</h1>
    {error && <div className="error-banner">{error}</div>}
    {Object.entries(brief.content).map(([key, value]) => <section key={key}><h2>{key.replace(/_/g, ' ')}</h2>{Array.isArray(value) ? <ul>{value.map((item, i) => <li key={i}>{item}</li>)}</ul> : <p>{String(value)}</p>}</section>)}
    <button className="outline-button" onClick={markClientReview}><Check size={15} /> {brief.review?.client_reviewed_at ? 'Client review recorded' : 'Mark as reviewed by client'}</button>
  </article></main>
}

function EmptyState({ title, copy, action, to }: { title: string; copy: string; action: string; to: string }) {
  return <section className="empty-state"><div><FolderKanban size={24} /></div><h2>{title}</h2><p>{copy}</p><NavLink className="primary-button" to={to}><Plus size={16} /> {action}</NavLink></section>
}

function RequireAuth({
  session,
  loading,
  children,
}: {
  session: Session | null
  loading: boolean
  children: React.ReactNode
}) {
  const location = useLocation()
  if (loading) return <main className="page-main"><div className="loading-card">Checking your session...</div></main>
  if (!session) return <Navigate to="/auth" state={{ from: location }} replace />
  return <>{children}</>
}

function AuthPage({
  session,
  loading,
  initializationError,
}: {
  session: Session | null
  loading: boolean
  initializationError: string
}) {
  const navigate = useNavigate()
  const location = useLocation()
  const [mode, setMode] = useState<'signin' | 'signup'>('signin')
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [error, setError] = useState('')
  const [message, setMessage] = useState('')
  const [submitting, setSubmitting] = useState(false)

  useEffect(() => {
    if (!session) return
    const from = (location.state as { from?: { pathname?: string } } | null)?.from?.pathname
    navigate(from?.startsWith('/') && from !== '/auth' ? from : '/', { replace: true })
  }, [location.state, navigate, session])

  const submit = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (!supabase) {
      setError(supabaseConfigError || 'Supabase Auth is not configured.')
      return
    }
    setSubmitting(true)
    setError('')
    setMessage('')
    try {
      if (mode === 'signup') {
        const { data, error: authError } = await supabase.auth.signUp({ email, password })
        if (authError) throw authError
        if (!data.session) {
          setMessage('Check your email to confirm your account, then sign in.')
        } else {
          const from = (location.state as { from?: { pathname?: string } } | null)?.from?.pathname
          navigate(from?.startsWith('/') && from !== '/auth' ? from : '/', { replace: true })
        }
      } else {
        const { error: authError } = await supabase.auth.signInWithPassword({ email, password })
        if (authError) throw authError
      }
    } catch (authError: unknown) {
      setError(getErrorMessage(authError, 'Authentication failed.'))
    } finally {
      setSubmitting(false)
    }
  }

  if (loading) return <main className="page-main"><div className="loading-card">Checking your session...</div></main>
  return (
    <main className="page-main narrow auth-main">
      <section className="auth-card">
        <span className="eyebrow">BriefReady account</span>
        <h1>{mode === 'signin' ? 'Welcome back' : 'Create your account'}</h1>
        <p className="muted">Sign in to keep your projects and briefs private.</p>
        {(supabaseConfigError || initializationError) && (
          <div className="error-banner">{supabaseConfigError || initializationError}</div>
        )}
        {error && <div className="error-banner">{error}</div>}
        {message && <div className="auth-success">{message}</div>}
        <form className="auth-form" onSubmit={submit}>
          <label>Email
            <input type="email" autoComplete="email" required value={email} onChange={(event) => setEmail(event.target.value)} />
          </label>
          <label>Password
            <input
              type="password"
              autoComplete={mode === 'signup' ? 'new-password' : 'current-password'}
              minLength={6}
              required
              value={password}
              onChange={(event) => setPassword(event.target.value)}
            />
          </label>
          <button className="primary-button" type="submit" disabled={submitting || !supabase}>
            {submitting ? 'Please wait...' : mode === 'signin' ? 'Sign in' : 'Sign up'}
          </button>
        </form>
        <p className="auth-switch">
          {mode === 'signin' ? 'New to BriefReady?' : 'Already have an account?'}{' '}
          <button type="button" onClick={() => {
            setMode(mode === 'signin' ? 'signup' : 'signin')
            setError('')
            setMessage('')
          }}>
            {mode === 'signin' ? 'Create account' : 'Sign in'}
          </button>
        </p>
      </section>
    </main>
  )
}

function App() {
  const [session, setSession] = useState<Session | null>(null)
  const [authLoading, setAuthLoading] = useState(Boolean(supabase))
  const [authError, setAuthError] = useState('')

  useEffect(() => {
    if (!supabase) return
    let active = true
    const { data: { subscription } } = supabase.auth.onAuthStateChange((_event, nextSession) => {
      if (active) {
        setSession(nextSession)
        setAuthError('')
        setAuthLoading(false)
      }
    })
    supabase.auth.getSession()
      .then(({ data, error }) => {
        if (!active) return
        if (error) setAuthError(error.message)
        else setSession(data.session)
        setAuthLoading(false)
      })
      .catch((error: unknown) => {
        if (!active) return
        setAuthError(getErrorMessage(error, 'Could not load your sign-in session.'))
        setAuthLoading(false)
      })
    return () => {
      active = false
      subscription.unsubscribe()
    }
  }, [])

  const signOut = async () => {
    if (!supabase) throw new Error(supabaseConfigError || 'Supabase Auth is not configured.')
    const { error } = await supabase.auth.signOut()
    if (error) throw error
  }

  return (
    <BrowserRouter>
      <div className="app-shell"><Wave /><Header session={session} onSignOut={signOut} />
        <Routes>
          <Route path="/auth" element={<AuthPage session={session} loading={authLoading} initializationError={authError} />} />
          <Route path="/" element={<RequireAuth session={session} loading={authLoading}><Home /></RequireAuth>} />
          <Route path="/workspace/:id" element={<RequireAuth session={session} loading={authLoading}><Workspace /></RequireAuth>} />
          <Route path="/projects" element={<RequireAuth session={session} loading={authLoading}><Projects /></RequireAuth>} />
          <Route path="/briefs" element={<RequireAuth session={session} loading={authLoading}><Briefs /></RequireAuth>} />
          <Route path="/how-it-works" element={<RequireAuth session={session} loading={authLoading}><HowItWorks /></RequireAuth>} />
          <Route path="/share/:shareId" element={<SharePage />} />
        </Routes>
      </div>
    </BrowserRouter>
  )
}

export default App
