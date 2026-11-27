export interface User { id: string; username: string; is_admin: boolean; knowledge_provider: 'milvus' | string }
export interface Auth { access_token: string; expires_at: string; user: User }
export interface Options { registration_enabled: boolean; chat_max_input_chars: number; chat_total_timeout?: number; jd_max_input_chars: number; max_upload_size_mb: number; knowledge_provider: string }
export interface Conversation { id: string; title: string; pinned: boolean; message_count: number }
export interface ChatSource { citation_id:string; document_id:string; title:string; source:string; url?:string; fetched_at?:string; visibility?:'private'|'public'; excerpt:string; cited?:boolean; excerpt_truncated?:boolean; section?:string; page_start?:number; page_end?:number; location?:string }
export interface ChatToolCall { id:string; name:string; label:string; query?:string; status:string; result_count?:number|null; duration_ms?:number|null; statusText?:string; error_label?:string; reused?:boolean; filtered_count?:number; web_results?:{title:string;url:string}[] }
export interface ResearchPlan { id:string; status:string; statusText?:string; version:number; gaps:string[]; steps:{id:string;label:string;status:string;statusText?:string}[]; sources?:{url:string;title:string;fetched_at:string;fetched_content_sha256:string}[] }
export interface ToolExecution { id:string; tool:string; provider:string; status:string; duration_ms:number; statusText?:string; error_code?:string }
export interface ChatProgress { stage:string; label:string; elapsed_ms?:number }
export interface ReplyStats { duration_ms:number; credits_used:number|null; billing_status:'settled'|'pending'|'unavailable' }
export interface KnowledgeSearchState { status:string; paused:boolean; can_rewrite:boolean; rewrite_used:boolean; notice?:string }
export interface Message { id?: string; role: string; content: string; html?: string; incomplete?: boolean; finish_reason?:string; sources?:ChatSource[]; tool_calls?:ChatToolCall[]; toolsOpen?:boolean; sourcesOpen?:boolean; research_plan?:ResearchPlan|null; tool_execution?:ToolExecution[]; progress?:ChatProgress; processing_steps?:ChatProgress[]; reply_stats?:ReplyStats|null; statsText?:string; knowledge_search?:KnowledgeSearchState|null; knowledgeNotice?:string }
export interface DocumentItem { id: string; filename: string; document_type: string; status: string; visibility?:'private'|'public'; published_at?:string; processing_stage?:string; processing_attempts?:number; chunk_count: number; created_at?: string; error_message?: string; label?: string; statusLabel?: string }
export interface DocumentPage { items:DocumentItem[]; total:number; page:number; page_size:number; pages:number }
export interface SearchResult { document_id: string; content: string; source: string; score: number; chunk_metadata?: {title?:string;visibility?:string} }
export interface MatchReport { total_score: number; match_level: string; scores: Record<string, number>; matched_skills: string[]; missing_skills: string[]; strengths: string[]; risks: string[]; suggestions: string[]; verification?: { summary: string; status: string; failure_code?: string }; job_analysis?: { job_title: string } }
export interface Run { run_id: string; task_type: string; status: string; result: Record<string, unknown> | null; error_message?: string; created_at?: string; label?: string }
export interface Job { job_id: string; kind: string; status: string; run_id?: string; message: string; error: string; result: Record<string, unknown> | null }
export interface Wallet { balance: number; available: number; reserved: number; checked_in_today: boolean; rules: { initial_points: number; daily_checkin_points: number; points_per_1000_tokens: number } }
export interface CreditEntry { id: string; kind: string; operation?: string; status: string; points: number; input_tokens: number; output_tokens: number; created_at: string; note?: string; actor_username?: string; label?: string; pointsText?: string; timeText?: string }
export interface CreditAdminUser { id:string; username:string; is_active:boolean; is_admin:boolean; balance:number; reserved:number; available:number; balanceText?:string }
export interface CreditGrantResult { user_id:string; username:string; replayed:boolean; entry:CreditEntry; wallet:Wallet }
