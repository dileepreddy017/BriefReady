import { createClient, type Session, type SupabaseClient } from '@supabase/supabase-js'

const supabaseUrl = import.meta.env.VITE_SUPABASE_URL?.trim()
const publishableKey = (
  import.meta.env.VITE_SUPABASE_PUBLISHABLE_KEY
  || import.meta.env.VITE_SUPABASE_ANON_KEY
)?.trim()

let client: SupabaseClient | null = null
let configError: string | null = null

if (!supabaseUrl || !publishableKey) {
  configError = 'Configure VITE_SUPABASE_URL and VITE_SUPABASE_PUBLISHABLE_KEY to connect BriefReady to Supabase.'
} else {
  try {
    new URL(supabaseUrl)
    client = createClient(supabaseUrl, publishableKey)
  } catch {
    configError = 'VITE_SUPABASE_URL is not a valid URL.'
  }
}

export const supabase = client
export const supabaseConfigError = configError

let anonymousSessionPromise: Promise<Session> | null = null

export async function ensureSupabaseSession(): Promise<Session> {
  if (!client) {
    throw new Error(configError || 'Supabase is not configured.')
  }

  const { data, error } = await client.auth.getSession()
  if (error) throw error
  if (data.session) return data.session

  if (!anonymousSessionPromise) {
    anonymousSessionPromise = client.auth.signInAnonymously()
      .then(({ data: signInData, error: signInError }) => {
        if (signInError) throw signInError
        if (!signInData.session) {
          throw new Error('Supabase did not return a session.')
        }
        return signInData.session
      })
      .finally(() => {
        anonymousSessionPromise = null
      })
  }

  return anonymousSessionPromise
}
