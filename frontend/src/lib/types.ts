export type Row = Record<string, any>;
export interface User {
  id: string;
  username: string;
  is_admin: boolean;
  tts_voice?: string;
  knowledge_provider?: string;
}
export interface Source {
  citation_id: string;
  document_id: string;
  title: string;
  excerpt: string;
  url?: string;
  wiki_slug?: string;
  wiki_title?: string;
  section?: string;
  visibility?: string;
}
export interface Message {
  id?: string;
  role: string;
  content: string;
  sources?: Source[];
  tool_calls?: Row[];
  tool_execution?: Row[];
  reply_stats?: Row;
  created_at?: string;
  incomplete?: boolean;
  interruption_reason?: string;
  interruption_message?: string;
  configuration_changed?: boolean;
  reasoning?: string;
  progress?: Row;
  skill_acceptance?: Row;
  subagents?: Row[];
  generated_artifacts?: Row[];
  skill?: {
    id: string;
    title?: string;
    applied?: boolean;
    context_id?: string | null;
  };
}
