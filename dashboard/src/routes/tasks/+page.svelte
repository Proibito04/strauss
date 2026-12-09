<script lang="ts">
	import { goto } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import {
		ChevronDown,
		ChevronRight,
		FolderGit2,
		Inbox,
		ListChecks,
		ListFilter,
		Search
	} from '@lucide/svelte';
	import { formatDuration, formatTime, repoName, statusLabel } from '#lib/format.js';
	import { monitor } from '#lib/monitor.svelte.js';
	import StatusBadge from '#lib/StatusBadge.svelte';
	import Pager from '#lib/tasks/Pager.svelte';
	import { statuses, type TaskPage } from '#lib/tasks/types.js';
	import '#lib/tasks/tasks.css';

	const limit = 20;
	const q = $derived(page.url.searchParams.get('q') ?? '');
	const status = $derived(page.url.searchParams.get('status') ?? '');
	const repository = $derived(page.url.searchParams.get('repository') ?? '');
	const offset = $derived(
		Math.max(0, Math.trunc(Number(page.url.searchParams.get('offset')) || 0))
	);
	const tasks = monitor<TaskPage>(() => {
		const params = new URLSearchParams({ limit: String(limit), offset: String(offset) });
		if (q.trim()) params.set('q', q.trim());
		if (status) params.set('status', status);
		if (repository) params.set('repository', repository);
		return '/api/tasks?' + params;
	});
	const locations = monitor<{ repositories: { repository: string }[] }>(
		() => '/api/repositories?limit=100'
	);
	function filter(key: string, value: string) {
		const url = new URL(page.url.href);
		if (key !== 'offset') url.searchParams.delete('offset');
		if (value) url.searchParams.set(key, value);
		else url.searchParams.delete(key);
		void goto(url, { replace: key === 'q', reset: false });
	}
</script>

<svelte:head><title>Tasks · Strauss</title></svelte:head>
<div class="task-view">
	<header class="task-page-header"><h1>Tasks</h1></header>
	<section class="task-panel">
		<div class="task-panel-heading">
			<ListChecks size={17} />
			<h2>Task registry</h2>
		</div>
		<div class="task-toolbar">
			<label class="task-search">
				<Search size={16} /><input
					aria-label="Search tasks"
					placeholder="Search tasks…"
					type="search"
					value={q}
					oninput={(event) => filter('q', event.currentTarget.value)}
				/>
			</label>
			<label class="task-select">
				<ListFilter size={14} /><select
					aria-label="Filter by status"
					value={status}
					onchange={(e) => filter('status', e.currentTarget.value)}
				>
					<option value="">All statuses</option>
					<option value="waiting">All queued work</option>
					{#each statuses as s (s)}<option value={s}>
							{s === 'queued' ? 'Queued implementation' : statusLabel(s)}
						</option>{/each}
				</select><ChevronDown size={13} />
			</label>
			<label class="task-select">
				<FolderGit2 size={14} /><select
					aria-label="Filter by repository"
					value={repository}
					onchange={(e) => filter('repository', e.currentTarget.value)}
				>
					<option value="">All repositories</option>
					{#if repository && !locations.data?.repositories.some((item) => item.repository === repository)}<option
							value={repository}
						>
							{repoName(repository)}
						</option>{/if}
					{#each locations.data?.repositories ?? [] as item (item.repository)}<option
							value={item.repository}
							title={item.repository}
						>
							{item.repository}
						</option>{/each}
				</select><ChevronDown size={13} />
			</label>
		</div>
		{#if locations.error}<p class="task-notice">
				Repository filter unavailable. <button type="button" onclick={() => locations.refresh()}>
					Retry
				</button>
			</p>{/if}
		{#if tasks.error}<p class="task-notice" role="alert">
				{tasks.error} <button type="button" onclick={() => tasks.refresh()}>Retry</button>
			</p>{/if}
		{#if tasks.data}
			{#if tasks.data.tasks.length > 0}
				<div class="task-table-wrap">
					<table class="task-registry">
						<thead>
							<tr>
								<th>Task</th><th>Status</th><th>Agent / model</th><th>Repository</th><th>
									Duration
								</th><th>Reviews</th><th>Updated</th>
							</tr>
						</thead>
						<tbody>
							{#each tasks.data.tasks as task (task.task_id)}
								<tr>
									<td>
										<a class="task-row-link" href={resolve('/tasks/[id]', { id: task.task_id })}>
											<strong>{task.title}</strong><ChevronRight size={13} />
										</a>
										<code class="task-secondary" title={task.task_id}>{task.task_id}</code>
										{#if task.dependencies.length}<span class="task-secondary">
												{task.dependencies.length}
												{task.dependencies.length === 1 ? 'dependency' : 'dependencies'}
											</span>{/if}
									</td>
									<td><StatusBadge status={task.status} /></td>
									<td>
										<span class="provider-name">{task.agent}</span><code class="task-secondary">
											{task.model}
										</code>
									</td>
									<td title={task.repository}>{repoName(task.repository)}</td>
									<td class="tabular">{formatDuration(task.duration_seconds)}</td><td
										class="tabular"
									>
										{task.review_attempts}
									</td>
									<td>
										<time
											datetime={task.updated_at}
											title={new Date(task.updated_at).toLocaleString()}
										>
											{formatTime(task.updated_at)}
										</time>
									</td>
								</tr>
							{/each}
						</tbody>
					</table>
				</div>
			{:else}
				<div class="task-empty">
					<div class="empty-icon"><Inbox size={24} /></div>
					<h3>{q || status || repository || offset ? 'No matching tasks' : 'No tasks yet'}</h3>
					{#if q || status || repository || offset}<a
							class="task-inline-link"
							href={resolve('/tasks')}
						>
							Clear filters
						</a>
					{:else}<p>Delegate an implementation task in Codex to see it here.</p>{/if}
				</div>
			{/if}
			{#if tasks.data.tasks.length || offset}
				<Pager
					label={tasks.data.tasks.length
						? 'Showing ' + (offset + 1) + '–' + (offset + tasks.data.tasks.length)
						: 'End of results'}
					previous={offset > 0 ? () => filter('offset', String(Math.max(0, offset - limit))) : null}
					next={tasks.data.next_offset !== null
						? () => {
								if (tasks.data?.next_offset != null)
									filter('offset', String(tasks.data.next_offset));
							}
						: null}
				/>
			{/if}
		{:else if !tasks.error}<p class="task-quiet" role="status">Loading tasks…</p>{/if}
	</section>
</div>
