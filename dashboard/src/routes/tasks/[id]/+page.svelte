<script lang="ts">
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import {
		AlignLeft,
		ChartColumn,
		FileDiff,
		FolderGit2,
		GitBranch,
		ListTree,
		ScrollText,
		Terminal
	} from '@lucide/svelte';
	import { formatDuration, formatTime, repoName, statusLabel } from '#lib/format.js';
	import { monitor } from '#lib/monitor.svelte.js';
	import StatusBadge from '#lib/StatusBadge.svelte';
	import Logs from '#lib/tasks/Logs.svelte';
	import Diff from '#lib/tasks/Diff.svelte';
	import CancelTask from '#lib/tasks/CancelTask.svelte';
	import Usage from '#lib/tasks/Usage.svelte';
	import LogText from '#lib/tasks/LogText.svelte';
	import { waitingStatuses, type Task } from '#lib/tasks/types.js';
	import '#lib/tasks/tasks.css';

	const id = $derived(page.params.id ?? '');
	const record = monitor<Task>(() => (id ? '/api/tasks/' + encodeURIComponent(id) : null));
	const tabs = [
		{ key: 'overview', label: 'Overview', icon: AlignLeft },
		{ key: 'logs', label: 'Logs', icon: ScrollText },
		{ key: 'diff', label: 'Diff', icon: FileDiff },
		{ key: 'usage', label: 'Usage', icon: ChartColumn }
	];
	const tab = $derived(
		tabs.find((item) => item.key === page.url.searchParams.get('tab'))?.key ?? 'overview'
	);
</script>

<svelte:head><title>{record.data?.title ?? 'Task details'} · Strauss</title></svelte:head>
<div class="task-view">
	{#if record.error}<p class="task-notice" role="alert">
			{record.error} <button type="button" onclick={() => record.refresh()}>Retry</button>
			<a href={resolve('/tasks')}>All tasks</a>
		</p>{/if}
	{#if record.data}
		{@const task = record.data}
		{@const waitingOn = waitingStatuses.includes(task.status) ? (task.blocked_by ?? {}) : {}}
		{@const dependencies = task.dependencies.filter((dep) => !Object.hasOwn(waitingOn, dep))}
		<header class="task-page-header detail-header">
			<div>
				<div class="task-ident"><code>{task.task_id}</code></div>
				<h1>{task.title}</h1>
				<div class="task-subhead">
					<span title={task.repository}><FolderGit2 size={14} />{repoName(task.repository)}</span>
					<span>
						Updated <time
							datetime={task.updated_at}
							title={new Date(task.updated_at).toLocaleString()}
						>
							{formatTime(task.updated_at)}
						</time>
					</span>
				</div>
			</div>
			<div class="task-actions">
				<StatusBadge status={task.status} />
				{#if (waitingStatuses.includes(task.status) || task.status === 'running') && !task.cancellation_requested}
					{#key id}<CancelTask {task} refresh={record.refresh} />{/key}
				{/if}
			</div>
		</header>
		<nav class="task-tabs" aria-label="Task detail sections">
			{#each tabs as item (item.key)}
				<a href={'?tab=' + item.key} aria-current={tab === item.key ? 'page' : undefined}>
					<item.icon size={15} />{item.label}
				</a>
			{/each}
		</nav>
		{#key id}
			{#if tab === 'logs'}<Logs taskId={id} running={task.status === 'running'} />
			{:else if tab === 'diff'}<Diff taskId={id} />
			{:else if tab === 'usage'}<Usage taskId={id} />
			{:else}
				<div class="task-detail-grid">
					<div class="task-column">
						<section class="task-panel">
							<div class="task-panel-heading">
								<AlignLeft size={16} />
								<h2>Task description</h2>
							</div>
							<div class="task-prose">{task.description}</div>
						</section>
						{#if task.error || task.output}
							<section class="task-panel">
								<div class="task-panel-heading">
									<Terminal size={16} />
									<h2>Latest result</h2>
								</div>
								<div class="task-panel-body">
									{#if task.error}<p class="task-issue">{task.error}</p>{/if}
									{#if task.output}<LogText text={task.output} />{/if}
									<div class="task-footnote">
										{#if task.exit_code !== null}<span>Exit {task.exit_code}</span>{/if}
										{#if task.timed_out}<span>Timed out</span>{/if}
									</div>
								</div>
							</section>
						{/if}
						<Logs taskId={id} compact />
					</div>
					<div class="task-column">
						<section class="task-panel">
							<div class="task-panel-heading">
								<ListTree size={16} />
								<h2>Execution</h2>
							</div>
							<dl class="task-metadata">
								{#if task.cancellation_requested}
									<dt>Cancellation</dt>
									<dd>Requested</dd>
								{/if}
								<dt>Agent</dt>
								<dd class="provider-name">{task.agent}</dd>
								<dt>Model</dt>
								<dd><code>{task.model}</code></dd>
								<dt>Profile</dt>
								<dd>{task.profile}</dd>
								<dt>Claude session</dt>
								<dd><code>{task.claude_session_id ?? 'Unavailable'}</code></dd>
								<dt>Lead session</dt>
								<dd><code>{task.chat_id}</code></dd>
								<dt>Created</dt>
								<dd>
									<time datetime={task.created_at}>
										{new Date(task.created_at).toLocaleString()}
									</time>
								</dd>
								<dt>Duration</dt>
								<dd>{formatDuration(task.duration_seconds)}</dd>
								<dt>Review attempts</dt>
								<dd>{task.review_attempts}</dd>
								{#if task.parent_task_id}<dt>Parent task</dt>
									<dd>
										<a
											class="task-inline-link"
											href={resolve('/tasks/[id]', { id: task.parent_task_id })}
										>
											{task.parent_task_id}
										</a>
									</dd>{/if}
								{#if Object.keys(waitingOn).length}
									<dt>Waiting on</dt>
									<dd>
										{#each Object.entries(waitingOn) as [dep, state] (dep)}
											<span class="task-dependency">
												<a class="task-inline-link" href={resolve('/tasks/[id]', { id: dep })}>
													{dep}
												</a>
												· {statusLabel(state)}
											</span>
										{/each}
									</dd>
								{/if}
								{#if dependencies.length}<dt>Dependencies</dt>
									<dd>
										{#each dependencies as dep (dep)}<a
												class="task-inline-link task-dependency"
												href={resolve('/tasks/[id]', { id: dep })}
											>
												{dep}
											</a>{/each}
									</dd>{/if}
							</dl>
						</section>
						<section class="task-panel">
							<div class="task-panel-heading">
								<GitBranch size={16} />
								<h2>Git workspace</h2>
							</div>
							<dl class="task-metadata">
								<dt>Repository</dt>
								<dd><code>{task.repository}</code></dd>
								<dt>Branch</dt>
								<dd><code>{task.branch}</code></dd>
								<dt>Base commit</dt>
								<dd><code>{task.base_commit}</code></dd>
								<dt>Worktree</dt>
								<dd><code>{task.worktree}</code></dd>
								<dt>Working directory</dt>
								<dd><code>{task.relative_cwd}</code></dd>
								<dt>Source at launch</dt>
								<dd>{task.source_dirty ? 'Uncommitted changes' : 'Clean'}</dd>
								{#if task.approved_review_id}<dt>Approved review</dt>
									<dd><code>{task.approved_review_id}</code></dd>{/if}
								{#if task.integration_branch}
									<dt>{task.integrated_at ? 'Integrated into' : 'Prepared for'}</dt>
									<dd><code>{task.integration_branch}</code></dd>
									<dt>Integration commit</dt>
									<dd><code>{task.integration_commit}</code></dd>
								{/if}
								{#if task.cleaned_at}
									<dt>Worktree removed</dt>
									<dd>
										<time datetime={task.cleaned_at}>
											{new Date(task.cleaned_at).toLocaleString()}
										</time>
									</dd>
								{/if}
							</dl>
						</section>
					</div>
				</div>
			{/if}
		{/key}
	{:else if !record.error}<p class="task-quiet" role="status">Loading task…</p>{/if}
</div>
