import type { Decision } from "./utils";

export interface AgentOutput {
  agent: "behavioral" | "context" | "rag" | "network";
  score: number;
  confidence: number;
  reason: string;
  evidence: Record<string, unknown> & {
    policy?: PolicySnippet[];
    similar_cases?: SimilarCase[];
  };
  duration_ms: number;
  timed_out: boolean;
}

export interface PolicySnippet {
  title: string;
  section: string;
  source: string;
  url?: string | null;
  text: string;
  red_flag: boolean;
}

export interface SimilarCase {
  label: string;
  typology: string;
  amount_band: string;
  similarity: number;
  summary: string;
}

export interface ShapItem {
  feature: string;
  label: string;
  value: number;
  contribution: number;
}

export interface Breakdown {
  ml: number;
  anomaly: number;
  behavioral: number | null;
  context: number | null;
  rag: number | null;
  network: number | null;
  stacker_v1: number;
  final: number;
}

export interface TxnDetail {
  txn_id: string;
  ts: string;
  decision: Decision;
  // null for customers: scores and model internals are staff-only (anti model-extraction)
  final_score: number | null;
  status: string;
  failure_reason?: string | null;
  breakdown: Breakdown | null;
  latency_ms: Record<string, number>;
  degraded: string[];
  path: string | null;
  model_version: string;
  shap_top: ShapItem[]; // customers receive only `label`
  agents: AgentOutput[];
  rules: { name?: string; action: string; reason: string }[];
  transaction: {
    amount: number;
    type: string;
    sender_acct: string;
    receiver_acct: string;
    location?: string | null;
    device_id?: string | null;
  };
  explanation?: { text: string; source: string } | null;
  persisted?: boolean;
  write_path?: string;
}

export interface QueueItem {
  case_id: string;
  txn_id: string;
  status: string;
  score: number;
  amount: number;
  type: string;
  sender_acct: string;
  receiver_acct: string;
  ts: string;
  txn_status: string;
}

export interface ServiceStatus {
  service: string;
  provider: string;
  status: "up" | "down" | "unknown";
  latency_ms: number | null;
  breaker: string | null;
  degraded: boolean;
  note?: string | null;
}

export interface Rule {
  id: number;
  name: string;
  kind: string;
  params: Record<string, unknown>;
  action: Decision;
  enabled: boolean;
}

export interface ModelVersion {
  id: number;
  name: string;
  version: string;
  hf_repo: string | null;
  metrics: Record<string, unknown>;
  stage: "staging" | "production" | "archived";
  created_at: string;
  promoted_at: string | null;
}
