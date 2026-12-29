import { createClient, type SupabaseClient } from '@supabase/supabase-js'

const supabaseUrl = import.meta.env.VITE_SUPABASE_URL?.trim()
const publishableKey = (
  import.meta.env.VITE_SUPABASE_PUBLISHABLE_KEY
  || import.meta.env.VITE_SUPABASE_ANON_KEY
)?.trim()

let client: SupabaseClient | null = null
let configError: string | null = null

if (!supabaseUrl || !publishableKey) {
  configError = 'Configure VITE_SUPABASE_URL and VITE_SUPABASE_PUBLISHABLE_KEY to enable sign-in.'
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
