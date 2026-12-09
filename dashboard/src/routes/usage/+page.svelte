<script lang="ts">
	import { page } from '$app/state';
	import { goto } from '$app/navigation';
	import {
		ArrowRight,
		ChartColumnIncreasing,
		Clock3,
		Filter,
		History,
		ReceiptText
	} from '@lucide/svelte';
	import { Button } from '#lib/components/ui/button/index.js';
	import { monitor } from '#lib/monitor.svelte.js';
	import { formatCount, formatDuration, formatTime } from '#lib/format.js';
	import Pager from '#lib/overview/Pager.svelte';
	import '#lib/overview/views.css';

	type Counters = Record<string, number | null>;
	type Provider = {
		agent: string;
		model: string;
		calls: number;
		duration_seconds: number;
		input_tokens: number | null;
		output_tokens: number | null;
		input_reported: number;
		output_reported: number;
	};
	type Group = {
		agent: string;
		model: string;
		calls: number;
		reported: number;
		duration_seconds: number;
		present: Record<string, number>;
		sums: Counters;
	};
	type Call = {
		id: number;
		created_at: string;
		agent: string;
		model: string;
		duration_seconds: number;
		exit_code: number;
		timed_out: boolean;
		usage: Counters | null;
	};
	type Task = {
		task_id: string;
		first_seen: string;
		calls: number;
		reported: number;
		groups: Group[];
		next_group_offset: number | null;
	};
	type Usage = {
		tasks?: Task[];
		groups?: Group[];
		calls?: Call[];
		total_calls?: number;
		task_id?: string;
		next_offset: number | null;
		offset: number;
		limit: number;
	};
	const filters = [
		{ key: 'agent', label: 'Agent', hint: 'Any agent' },
		{ key: 'model', label: 'Model', hint: 'Any model' },
		{ key: 'repository', label: 'Repository', hint: 'Repository path' },
		{ key: 'task_id', label: 'Task ID', hint: 'Any task' }
	];
	let period = $state(7);
	const summary = monitor<{ usage: Provider[]; usage_truncated: boolean }>(
		() => '/api/overview?days=' + period
	);
	let current = $derived(page.url.searchParams);
	let offset = $derived(Math.max(0, Number.parseInt(current.get('offset') || '0', 10) || 0));
	const usage = monitor<Usage>(() => {
		const params = new URLSearchParams({ limit: '15', offset: String(offset) });
		for (const { key } of filters) if (current.get(key)) params.set(key, current.get(key)!);
		return '/api/usage?' + params;
	});
	function navigate(params: URLSearchParams) {
		const query = params.toString();
		void goto('/usage' + (query ? '?' + query : ''), { reset: false });
	}
	function submit(event: SubmitEvent & { currentTarget: HTMLFormElement }) {
		event.preventDefault();
		const data = new FormData(event.currentTarget);
		const params = new URLSearchParams();
		for (const { key } of filters) {
			const value = String(data.get(key) ?? '').trim();
			if (value) params.set(key, value);
		}
		navigate(params);
	}
	function move(value: number) {
		const params = new URLSearchParams(current.toString());
		params.set('offset', String(value));
		navigate(params);
	}
	function taskUrl(id: string) {
		const params = new URLSearchParams(current.toString());
		params.set('task_id', id);
		params.delete('offset');
		return '/usage?' + params;
	}
</script>

<svelte:head><title>Usage · Strauss</title></svelte:head>
<div class="mon-view">
	<header class="mon-heading"><h1>Usage</h1></header>
	{#if summary.error || usage.error}<div class="mon-error" role="alert">
			{summary.error || usage.error}<button
				type="button"
				onclick={() => {
					summary.refresh();
					usage.refresh();
				}}
			>
				Retry
			</button>
		</div>{/if}
	<section class="mon-panel">
		<div class="mon-panel-head">
			<h2><ChartColumnIncreasing />Usage by agent and model</h2>
			<select class="mon-field period-select" aria-label="Usage time range" bind:value={period}>
				{#each [7, 14, 30] as value (value)}<option {value}>Last {value} days</option>{/each}
			</select>
		</div>
		{#if summary.data?.usage.length}
			<div class="mon-table-wrap">
				<table class="mon-table">
					<thead>
						<tr>
							<th>Agent / model</th><th>Calls</th><th>Input tokens</th><th>Output tokens</th><th>
								Run time
							</th>
						</tr>
					</thead>
					<tbody>
						{#each summary.data.usage as row (row.agent + '/' + row.model)}
							<tr>
								<td>{row.agent}<small class="mon-mono">{row.model}</small></td><td>
									{formatCount(row.calls)}
								</td>
								<td>
									{formatCount(row.input_tokens)}<small>
										{row.input_reported}/{row.calls} reported
									</small>
								</td>
								<td>
									{formatCount(row.output_tokens)}<small>
										{row.output_reported}/{row.calls} reported
									</small>
								</td>
								<td>{formatDuration(row.duration_seconds)}</td>
							</tr>
						{/each}
					</tbody>
				</table>
			</div>
			{#if summary.data.usage_truncated}<p class="notice">
					Showing the first 20 agent and model groups.
				</p>{/if}
		{:else}<div class="mon-empty">
				<ReceiptText /><strong>
					{summary.loading && !summary.data
						? 'Loading usage…'
						: summary.error
							? 'Usage unavailable'
							: 'No calls in this period'}
				</strong>
			</div>{/if}
	</section>
	<section class="mon-panel">
		<div class="mon-panel-head">
			<h2><History />Usage history</h2>
			<span class="all-time"><Clock3 size={12} />All time</span>
		</div>
		{#key current.toString()}
			<form class="filters" onsubmit={submit}>
				{#each filters as field (field.key)}
					<label class="mon-field-label">
						{field.label}<input
							class="mon-field"
							name={field.key}
							value={current.get(field.key) || ''}
							placeholder={field.hint}
						/>
					</label>
				{/each}
				<Button type="submit" variant="outline" size="sm"><Filter size={12} />Filter</Button>
				{#if filters.some((f) => current.get(f.key))}<a href="/usage" class="mon-link">
						Clear
					</a>{/if}
			</form>
		{/key}
		{#if usage.data?.tasks?.length}
			<div class="mon-table-wrap">
				<table class="mon-table">
					<thead>
						<tr>
							<th>Task ID</th><th>First call</th><th>Calls</th><th>Usage reported</th><th>
								<span class="sr-only">Inspect task usage</span>
							</th>
						</tr>
					</thead>
					<tbody>
						{#each usage.data.tasks as task (task.task_id)}
							<tr>
								<td><a class="mon-mono" href={taskUrl(task.task_id)}>{task.task_id}</a></td><td>
									{formatTime(task.first_seen)}
								</td><td>{task.calls}</td><td>{task.reported}/{task.calls}</td><td>
									<a
										class="mon-link"
										href={taskUrl(task.task_id)}
										aria-label={'Inspect usage for ' + task.task_id}
									>
										<ArrowRight size={13} />
									</a>
								</td>
							</tr>
						{/each}
					</tbody>
				</table>
			</div>
		{:else if usage.data?.calls?.length}
			<div class="mon-table-wrap">
				<table class="mon-table">
					<thead>
						<tr>
							<th>Call</th><th>Agent / model</th><th>Input tokens</th><th>Output tokens</th><th>
								Run time
							</th><th>Result</th>
						</tr>
					</thead>
					<tbody>
						{#each usage.data.calls as call (call.id)}
							<tr>
								<td>{formatTime(call.created_at)}</td><td>
									{call.agent}<small class="mon-mono">{call.model}</small>
								</td>
								<td>{formatCount(call.usage?.input_tokens)}</td><td>
									{formatCount(call.usage?.output_tokens)}
								</td>
								<td>{formatDuration(call.duration_seconds)}</td><td>
									{call.timed_out ? 'Timed out' : 'Exit ' + call.exit_code}
								</td>
							</tr>
						{/each}
					</tbody>
				</table>
			</div>
		{:else}<div class="mon-empty">
				<History /><strong>
					{usage.loading && !usage.data
						? 'Loading history…'
						: usage.error
							? 'History unavailable'
							: 'No matching usage records'}
				</strong>
			</div>{/if}
		{#if usage.data}<Pager
				offset={usage.data.offset}
				next={usage.data.next_offset}
				limit={15}
				change={move}
			/>{/if}
	</section>
</div>

<style>
	.period-select {
		width: auto;
		padding: 6px 26px 6px 10px;
	}
	.filters {
		display: flex;
		flex-wrap: wrap;
		align-items: flex-end;
		padding: 12px 18px 17px;
		gap: 9px;
	}
	.filters label {
		flex: 1 1 98px;
		max-width: 245px;
		min-width: 85px;
	}
	.filters :global([data-slot='button']),
	.filters > a {
		align-self: flex-end;
		margin-bottom: 2px;
	}
	.all-time {
		display: inline-flex;
		align-items: center;
		gap: 5px;
		font-size: 11px;
		color: var(--quiet);
	}
	td small {
		display: block;
		color: var(--quiet);
		margin-top: 3px;
		font-size: 11px;
	}
	.notice {
		font-size: 12px;
		padding: 9px 18px;
		color: var(--quiet);
	}
</style>
