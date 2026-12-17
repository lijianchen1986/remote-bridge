export interface User {
  id: number;
  username: string;
}

export interface Conversation {
  id: string;
  title: string;
  cwd: string;
  mode: "chat" | "terminal";
  status: "running" | "closed";
  close_reason: string | null;
  created_at: string;
  updated_at: string;
  last_seq: number;
}

export interface ConversationEvent {
  seq: number;
  type:
    | "user_message"
    | "output_append"
    | "output_replace"
    | "prompt"
    | "state"
    | "closed";
  ts: string;
  data: Record<string, unknown>;
}

export type TimelineItem =
  | {
      kind: "user";
      key: string;
      text: string;
      clientMessageId?: string;
      seq?: number;
      failed?: boolean;
      delivered?: boolean;
    }
  | {
      kind: "output";
      key: string;
      text: string;
      tail: string;
      seq?: number;
    }
  | {
      kind: "system";
      key: string;
      text: string;
      tone: "info" | "warning" | "closed";
      seq?: number;
    };

export type ConnectionState = "offline" | "connecting" | "connected" | "closed";

