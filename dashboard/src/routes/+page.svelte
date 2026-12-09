<script lang="ts">
	import {
		Activity,
		ArrowRight,
		ArrowUpRight,
		CalendarDays,
		ChartColumnIncreasing,
		CircleAlert,
		Clock3,
		GitPullRequest,
		Inbox,
		Layers,
		ListTodo,
		RefreshCw,
		SquareActivity,
		Timer
	} from '@lucide/svelte';
	import { monitor } from '#lib/monitor.svelte.js';
	import { formatCount, formatDuration, formatTime, repoName, statusLabel } from '#lib/format.js';
	import { Button } from '#lib/components/ui/button/index.js';
	import StatusBadge from '#lib/StatusBadge.svelte';
	import { waitingStatuses } from '#lib/tasks/types.js';
	import ActivityChart from '#lib/overview/ActivityChart.svelte';
	import StatusDistribution from '#lib/overview/StatusDistribution.svelte';
	import '#lib/overview/views.css';

	type Day = { date: string; tasks: number; completed: number; failed: number };
	type Event = {
		task_id: string;
		title: string;
		agent: string;
		status: string;
		created_at: string;
	};
	type Overview = {
		counts: Record<string, number>;
		active_agents: number;
		avg_duration_seconds: number | null;
		days: Day[];
		activity: Event[];
		usage: { calls: number }[];
		usage_truncated: boolean;
	};
	type Task = {
		task_id: string;
		title: string;
		agent: string;
		repository: string;
		status: string;
		duration_seconds: number;
	};
	const metrics = [
		{ key: 'running', label: 'Running', icon: Activity, color: 'var(--violet)' },
		{ key: 'waiting', label: 'Queued', icon: Clock3, color: 'var(--blue)' },
		{
			key: 'awaiting_review',
			label: 'Awaiting review',
			icon: GitPullRequest,
			color: 'var(--amber)'
		},
		{ key: 'failed', label: 'Failed', icon: CircleAlert, color: 'var(--rose)' }
	];
	let period = $state(7);
	const overview = monitor<Overview>(() => '/api/overview?days=' + period);
	const recent = monitor<{ tasks: Task[] }>(() => '/api/tasks?limit=5');
	const today = new Intl.DateTimeFormat('en', {
		weekday: 'long',
		month: 'long',
		day: 'numeric',
		year: 'numeric'
	}).format(new Date());
	function refresh() {
		overview.refresh();
		recent.refresh();
	}
</script>

<svelte:head><title>Overview · Strauss</title></svelte:head>
<div class="mon-view overview">
	<header class="mon-heading">
		<div>
			<h1>Overview</h1>
			<p class="mon-caption"><CalendarDays size={13} />{today}</p>
		</div>
		<Button variant="outline" size="sm" onclick={refresh}><RefreshCw size={13} />Refresh</Button>
	</header>

	{#if overview.error || recent.error}
		<div role="alert" class="mon-error">
			{overview.error || recent.error}<button type="button" onclick={refresh}>Retry</button>
		</div>
	{/if}

	<div class="metrics">
		{#each metrics as metric (metric.key)}
			{@const keys = metric.key === 'waiting' ? waitingStatuses : [metric.key]}
			<a href={'/tasks?status=' + metric.key} class="metric mon-panel" style:--tone={metric.color}>
				<div class="metric-icon"><metric.icon size={16} strokeWidth={1.8} /></div>
				<span class="metric-label">{metric.label}</span>
				<ArrowUpRight size={13} class="metric-arrow" />
				<strong>
					{overview.data
						? formatCount(keys.reduce((n, k) => n + (overview.data?.counts[k] ?? 0), 0))
						: '—'}
				</strong>
			</a>
		{/each}
	</div>

	<div class="chart-grid">
		<ActivityChart
			days={overview.data?.days ?? []}
			{period}
			onchange={(value) => (period = value)}
			loading={overview.loading}
		/>
		<StatusDistribution counts={overview.data?.counts ?? null} />
	</div>

	<div class="lower-grid">
		<section class="mon-panel recent">
			<div class="mon-panel-head">
				<h2><ListTodo />Recent tasks</h2>
				<a class="mon-link" href="/tasks">View all <ArrowRight size={13} /></a>
			</div>
			{#if recent.data?.tasks.length}
				<div class="mon-table-wrap">
					<table class="mon-table">
						<thead><tr><th>Task</th><th>Status</th><th>Duration</th></tr></thead>
						<tbody>
							{#each recent.data.tasks as task (task.task_id)}
								<tr>
									<td>
										<a class="task-title" href={'/tasks/' + encodeURIComponent(task.task_id)}>
											{task.title}
										</a><span class="subline">{repoName(task.repository)} · {task.agent}</span>
									</td>
									<td><StatusBadge status={task.status} /></td><td class="mon-mono">
										{formatDuration(task.duration_seconds)}
									</td>
								</tr>
							{/each}
						</tbody>
					</table>
				</div>
			{:else}
				<div class="mon-empty">
					<Inbox /><strong>
						{recent.loading && !recent.data
							? 'Loading tasks…'
							: recent.error
								? 'Tasks unavailable'
								: 'No tasks yet'}
					</strong>
					{#if recent.data && !recent.error}<span>
							Delegate a task from Codex to see it here.
						</span>{/if}
				</div>
			{/if}
		</section>
		<section class="mon-panel">
			<div class="mon-panel-head"><h2><SquareActivity />Recent activity</h2></div>
			{#if overview.data?.activity.length}
				<ol class="timeline">
					{#each overview.data.activity.slice(0, 5) as event, i (event.task_id + event.created_at + event.status + i)}
						<li>
							<i
								class={{
									failed: event.status === 'failed',
									done: ['approved', 'integrated'].includes(event.status)
								}}
							></i>
							<div>
								<a href={'/tasks/' + encodeURIComponent(event.task_id)}>{event.title}</a><span>
									{statusLabel(event.status)} · {formatTime(event.created_at)}
								</span>
							</div>
						</li>
					{/each}
				</ol>
			{:else}<div class="mon-empty">
					<Activity /><strong>
						{overview.loading && !overview.data
							? 'Loading activity…'
							: overview.error
								? 'Activity unavailable'
								: 'No task events yet'}
					</strong>
				</div>{/if}
		</section>
	</div>

	<div class="summary-row">
		<span>
			<Layers size={13} />Active agents
			<strong>{overview.data ? formatCount(overview.data.active_agents) : '—'}</strong>
		</span>
		<span>
			<Timer size={13} />Average run ({period}d)
			<strong>
				{overview.data?.avg_duration_seconds == null
					? '—'
					: formatDuration(overview.data.avg_duration_seconds)}
			</strong>
		</span>
		<a href="/usage">
			<ChartColumnIncreasing size={13} />Agent calls ({period}d)
			<strong>
				{overview.data
					? (overview.data.usage_truncated ? '≥' : '') +
						formatCount(overview.data.usage.reduce((n, group) => n + group.calls, 0))
					: '—'}
			</strong>
			<ArrowUpRight size={12} />
		</a>
	</div>
</div>

<style>
	.metrics {
		display: grid;
		grid-template-columns: repeat(4, minmax(0, 1fr));
		gap: 13px;
	}
	.metric {
		position: relative;
		padding: 17px 18px;
		display: grid;
		grid-template-columns: auto 1fr 13px;
		align-items: center;
		column-gap: 9px;
		row-gap: 12px;
		text-decoration: none;
		transition:
			border-color 0.15s,
			background 0.15s;
	}
	.metric:hover {
		border-color: color-mix(in srgb, var(--tone) 55%, var(--edge));
	}
	.metric-icon {
		display: grid;
		place-items: center;
		width: 29px;
		height: 29px;
		border-radius: 7px;
		color: var(--tone);
		background: color-mix(in srgb, var(--tone) 10%, var(--surface));
		border: 1px solid color-mix(in srgb, var(--tone) 21%, var(--surface));
	}
	.metric-label {
		color: var(--quiet);
		font-size: 12px;
		font-weight: 530;
	}
	.metric :global(.metric-arrow) {
		color: var(--quiet);
		opacity: 0.65;
	}
	.metric strong {
		grid-column: 1/-1;
		font-size: 31px;
		line-height: 1.05;
		letter-spacing: -0.06em;
		font-weight: 580;
		font-variant-numeric: tabular-nums;
	}
	.chart-grid,
	.lower-grid {
		display: grid;
		grid-template-columns: minmax(0, 1.8fr) minmax(230px, 1fr);
		gap: 16px;
		align-items: stretch;
	}
	.lower-grid .mon-panel-head {
		border-bottom: 1px solid var(--edge);
	}
	.lower-grid .mon-table th {
		border-top: 0;
	}
	.lower-grid .mon-empty {
		min-height: 133px;
		gap: 8px;
	}
	.lower-grid .mon-empty > span {
		font-size: 12px;
	}
	.task-title {
		display: block;
		font-size: 13px;
		font-weight: 550;
		overflow-wrap: anywhere;
	}
	.subline {
		display: block;
		color: var(--quiet);
		font-size: 11px;
		margin-top: 3px;
	}
	.timeline {
		list-style: none;
		margin: 0;
		padding: 14px 18px 8px;
	}
	.timeline li {
		display: flex;
		position: relative;
		gap: 11px;
		padding-bottom: 12px;
		align-items: flex-start;
	}
	.timeline li:not(:last-child)::before {
		content: '';
		position: absolute;
		left: 3px;
		top: 11px;
		bottom: 0;
		border-left: 1px solid var(--edge);
	}
	.timeline i {
		flex: none;
		display: block;
		width: 7px;
		height: 7px;
		background: var(--violet);
		margin-top: 5px;
		border-radius: 50%;
	}
	.timeline i.failed {
		background: var(--rose);
	}
	.timeline i.done {
		background: var(--teal);
	}
	.timeline a {
		display: block;
		color: var(--ink);
		font-size: 12px;
		font-weight: 530;
		text-decoration: none;
		overflow-wrap: anywhere;
	}
	.timeline a:hover {
		color: var(--violet);
	}
	.timeline span {
		display: block;
		color: var(--quiet);
		font-size: 11px;
		margin-top: 3px;
	}
	.summary-row {
		display: flex;
		flex-wrap: wrap;
		gap: 20px;
		color: var(--quiet);
	}
	.summary-row span,
	.summary-row a {
		display: flex;
		align-items: center;
		gap: 6px;
		font-size: 11px;
	}
	.summary-row a:hover {
		color: var(--violet);
	}
	.summary-row strong {
		color: var(--ink);
		font-family: ui-monospace, monospace;
		font-weight: 530;
	}
	@media (max-width: 1100px) {
		.metric {
			padding: 13px;
			column-gap: 7px;
		}
		.metric-label {
			font-size: 11px;
		}
		.chart-grid,
		.lower-grid {
			grid-template-columns: minmax(0, 1.5fr) minmax(208px, 1fr);
		}
	}
	@media (max-width: 790px) {
		.metrics {
			grid-template-columns: repeat(2, minmax(0, 1fr));
		}
		.chart-grid,
		.lower-grid {
			grid-template-columns: 1fr;
		}
	}
	@media (max-width: 480px) {
		.metrics {
			gap: 8px;
		}
		.metric {
			row-gap: 8px;
		}
	}
</style>
