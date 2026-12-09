<script lang="ts">
	import { ListTree, ScrollText } from '@lucide/svelte';
	import { monitor } from '#lib/monitor.svelte.js';
	import { formatDuration, formatTime, statusLabel } from '#lib/format.js';
	import type { LogPage } from './types';
	import LogText from './LogText.svelte';
	import Pager from './Pager.svelte';

	let {
		taskId,
		compact = false,
		running = false
	}: { taskId: string; compact?: boolean; running?: boolean } = $props();
	let offsets = $state([0]);
	const offset = $derived(offsets[offsets.length - 1]);
	const logs = monitor<LogPage>(
		() =>
			'/api/tasks/' +
			encodeURIComponent(taskId) +
			'/logs?limit=' +
			(compact ? 6 : 20) +
			'&desc=true&offset=' +
			offset
	);
</script>

<section class="task-panel">
	<div class="task-panel-heading">
		{#if compact}<ListTree size={16} />{:else}<ScrollText size={16} />{/if}
		<h2>{compact ? 'Execution timeline' : 'Execution logs'}</h2>
	</div>
	{#if running && !compact}<p class="task-quiet">
			The worker is running. Its output will appear when the attempt finishes.
		</p>{/if}
	{#if logs.error}<p class="task-notice" role="alert">
			{logs.error} <button type="button" onclick={() => logs.refresh()}>Retry</button>
		</p>{/if}
	{#if logs.data}
		{#if !logs.data.events.length}<p class="task-quiet">No events recorded.</p>{:else}
			<ol class="task-timeline">
				{#each logs.data.events as event (event.id)}
					<li>
						<i class="event-node" data-status={event.status} aria-hidden="true"></i>
						<div class="event-body">
							<div class="event-line">
								<strong>{statusLabel(event.status)}</strong>
								<time
									datetime={event.created_at}
									title={new Date(event.created_at).toLocaleString()}
								>
									{formatTime(event.created_at)}
								</time>
							</div>
							{#if !compact}
								{#if event.error}<div class="task-issue">{event.error}</div>{/if}
								{#if event.output}<LogText text={event.output} />{/if}
								{#if event.exit_code !== null || event.timed_out || event.duration_seconds > 0}
									<div class="task-footnote">
										{#if event.exit_code !== null}<span>Exit {event.exit_code}</span>{/if}
										{#if event.duration_seconds > 0}<span>
												{formatDuration(event.duration_seconds)}
											</span>{/if}
										{#if event.timed_out}<span>Timed out</span>{/if}
									</div>
								{/if}
							{/if}
						</div>
					</li>
				{/each}
			</ol>
			{#if !compact && (offset || logs.data.next_offset !== null)}
				<Pager
					label={'Events ' + (offset + 1) + '–' + (offset + logs.data.events.length)}
					previousLabel="Newer"
					nextLabel="Older"
					previous={offsets.length > 1
						? () => {
								offsets = offsets.slice(0, -1);
							}
						: null}
					next={logs.data.next_offset !== null
						? () => {
								if (logs.data?.next_offset != null) offsets = [...offsets, logs.data.next_offset];
							}
						: null}
				/>
			{:else if compact && logs.data.next_offset !== null}
				<a class="task-inline-link panel-link" href="?tab=logs">View all events</a>
			{/if}
		{/if}
	{:else if !logs.error}
		<p class="task-quiet" role="status">Loading events…</p>
	{/if}
</section>
