export const statuses = [
	'queued',
	'running',
	'awaiting_review',
	'changes_requested',
	'approved',
	'integrated',
	'failed',
	'cancelled'
];
export const waitingStatuses = ['queued', 'changes_requested'];

export interface TaskSummary {
	task_id: string;
	title: string;
	status: string;
	agent: string;
	model: string;
	repository: string;
	branch: string;
	worktree: string;
	parent_task_id: string | null;
	dependencies: string[];
	duration_seconds: number;
	review_attempts: number;
	created_at: string;
	updated_at: string;
}

export interface Task extends TaskSummary {
	blocked_by: Record<string, string>;
	cancellation_requested: boolean;
	description: string;
	chat_id: string;
	claude_session_id: string | null;
	profile: string;
	base_commit: string;
	relative_cwd: string;
	source_dirty: boolean;
	approved_review_id: string | null;
	integration_branch?: string;
	integration_commit?: string;
	integrated_at?: string | null;
	cleaned_at?: string | null;
	output: string;
	error: string | null;
	exit_code: number | null;
	timed_out: boolean;
}

export interface PageSlice {
	offset: number;
	next_offset: number | null;
}

export interface TaskPage extends PageSlice {
	tasks: TaskSummary[];
}

export interface LogEvent {
	id: number;
	status: string;
	created_at: string;
	output: string;
	error: string | null;
	exit_code: number | null;
	timed_out: boolean;
	duration_seconds: number;
}

export interface LogPage extends PageSlice {
	events: LogEvent[];
}

export interface DiffPage extends PageSlice {
	archived?: boolean;
	diff: string;
	changed_files: string[];
	file_offset: number;
	next_file_offset: number | null;
	review_id: string;
	worker_head: string;
}

export interface UsageCall {
	id: number;
	created_at: string;
	agent: string;
	model: string;
	mode: string;
	exit_code: number;
	timed_out: boolean;
	duration_seconds: number;
	usage: Record<string, number> | null;
}

export interface UsagePage extends PageSlice {
	total_calls: number;
	calls: UsageCall[];
	budget: { calls_used: number; max_calls: number; peers_used: number; max_peers: number };
}
