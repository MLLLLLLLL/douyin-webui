export type PageKey = 'live' | 'collect' | 'transcribe' | 'progress' | 'history' | 'downloads' | 'dashboard' | 'settings'

export type ModelOption = {
  label: string
  profile_id: string
  model_id: string
}

export type Monitor = {
  id: string
  watch_id?: string
  room_name?: string
  room_url?: string
  status?: string
  chat_status?: string
  uptime?: string
  viewer_count?: number
  enable_transcribe?: boolean
  enable_product?: boolean
  transcribe_status?: string
  product_status?: string
  asr_engine?: string
  asr_mode?: string
  sherpa_streaming?: boolean
  transcript_files?: string[]
  asr_diag?: {
    last_error?: string
    incomplete?: boolean
    engine_mode?: string
    [key: string]: unknown
  }
  [key: string]: unknown
}

export type Watch = {
  id: string
  monitor_id?: string
  last_monitor_id?: string
  room_name?: string
  room_url?: string
  enabled?: boolean
  status?: string
  interval_seconds?: number
  last_checked_at?: number
  next_check_at?: number
  last_error?: string
  chat_status?: string
  transcribe_status?: string
  [key: string]: unknown
}

export type LiveLog = {
  cursor?: string
  timestamp?: string
  line?: string
  monitor_id?: string
  room_name?: string
  message_time?: string
  message_action?: string
  message_content?: string
  viewer_nickname?: string
  viewer_display_id?: string
  viewer_user_id?: string
  confidence?: string | number
  draft_flag?: boolean
  product_title?: string
  product_price_string?: string
  [key: string]: unknown
}

export type ApiProfile = {
  profile_id: string
  name: string
  provider: string
  protocol: string
  base_url?: string
  enabled: boolean
  preset_id?: string
  default_model_id?: string
  capabilities?: string[]
  models: Array<{
    model_id: string
    display_name?: string
    source?: string
    enabled?: boolean
    capabilities?: string[]
  }>
}
